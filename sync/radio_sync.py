#!/usr/bin/env python3
"""Новогоднее Радио Вита: синхронизация папки Radio (Google Drive) с сайтом.

Файлы отдаёт сценарий n8n «Радио Вита. Файлы, эфир и статистика»:
  /files       список mp3 в папке Radio
  /file?id=    сам файл
  /state       порядок эфира и скрытые треки из админки

Скрипт скачивает новые и изменённые mp3, берёт из тегов исполнителя, название,
год и обложку, пережимает звук до 192 кбит/с, удаляет то, чего в папке больше нет,
и пишет radio/playlist.json. Если ничего не изменилось, файлы не трогает.

Запуск: python sync/radio_sync.py --site .
"""
import argparse, hashlib, io, json, os, re, shutil, subprocess, sys, tempfile, time
import urllib.parse, urllib.request
from datetime import datetime, timezone

N8N = os.environ.get('RADIO_API', 'https://n8n.marais.top/webhook/vitalis-radio')
BITRATE = 192
JINGLES_FOLDER = '1PDsUhdehpwZlZxoJFhloBLnebW8pgHF5'  # подпапка Jingles в папке Radio
JINGLE_EVERY = 3                                     # джингл после каждых трёх песен
UA = 'vitalisart-radio-sync/1.0'


def get(url, binary=False, tries=3, timeout=180):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            return data if binary else json.loads(data.decode('utf-8'))
        except Exception as e:  # сеть, n8n перезапускается и т. п.
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f'{url}: {last}')


def ffmpeg_bin():
    exe = shutil.which('ffmpeg')
    if exe:
        return exe
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', 'imageio-ffmpeg'], check=True)
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


TARGET_LUFS = -11.0


def loudness(ff, path):
    """Интегральная громкость трека (LUFS) и множитель громкости для выравнивания эфира."""
    r = subprocess.run([ff, '-hide_banner', '-nostats', '-i', path, '-af', 'ebur128', '-f', 'null', '-'],
                       capture_output=True, text=True)
    lufs = None
    for line in reversed(r.stderr.splitlines()):
        if line.strip().startswith('I:'):
            try:
                lufs = float(line.split()[1])
            except ValueError:
                pass
            break
    if lufs is None:
        return None, 1.0
    # только приглушаем громкие треки: браузер не умеет делать громче 100%
    return round(lufs, 1), round(min(1.0, 10 ** ((TARGET_LUFS - lufs) / 20)), 3)


VIZ_FPS = 20      # кадров спектра в секунду
VIZ_BANDS = 16    # полос от баса к верхам
VIZ_SR = 22050


def viz_data(ff, path):
    """Спектр песни для эквалайзера: VIZ_FPS кадров в секунду, VIZ_BANDS полос, байт 0..255 на полосу.
    Считается заранее, поэтому эквалайзер честно танцует под музыку и на телефоне, и при любой громкости."""
    import numpy as np
    r = subprocess.run([ff, '-hide_banner', '-loglevel', 'error', '-i', path, '-ac', '1', '-ar', str(VIZ_SR),
                        '-f', 'f32le', '-'], capture_output=True, check=True)
    x = np.frombuffer(r.stdout, dtype=np.float32)
    if x.size < VIZ_SR:
        return None
    n_fft, hop = 2048, VIZ_SR / VIZ_FPS
    frames = int(x.size / hop)
    win = np.hanning(n_fft).astype(np.float32)
    xp = np.pad(x, (n_fft // 2, n_fft // 2))
    freqs = np.fft.rfftfreq(n_fft, 1 / VIZ_SR)
    edges = np.geomspace(45, 13000, VIZ_BANDS + 1)
    idx = [np.where((freqs >= edges[b]) & (freqs < edges[b + 1]))[0] for b in range(VIZ_BANDS)]
    idx = [i if i.size else np.array([int(np.argmin(np.abs(freqs - edges[b])))]) for b, i in enumerate(idx)]
    out = np.zeros((frames, VIZ_BANDS), dtype=np.float32)
    step = 512
    for s0 in range(0, frames, step):
        ks = np.arange(s0, min(frames, s0 + step))
        starts = (ks * hop).astype(np.int64)
        seg = np.stack([xp[a:a + n_fft] for a in starts]) * win
        p = np.abs(np.fft.rfft(seg, axis=1)) ** 2
        out[ks] = np.stack([p[:, i].mean(axis=1) for i in idx], axis=1)
    db = 10 * np.log10(out + 1e-12)
    loud = db.max(axis=1) > db.max() - 60           # кадры без тишины
    ref = db[loud] if loud.any() else db
    top = np.percentile(ref, 99.5)
    # тихие полосы не раздуваем до полной высоты; верхам даём запас побольше, в музыке их всегда меньше
    ceil = np.maximum(np.percentile(ref, 99, axis=0), top - np.linspace(13, 24, VIZ_BANDS))
    v = np.clip((db - (ceil - 34)) / 34, 0, 1) ** 1.7
    return (v * 255 + .5).astype(np.uint8).tobytes()


def write_viz(ff, site, t):
    """Записывает radio/viz/<id>.bin и отмечает его в треке."""
    rel = f'viz/{t["id"]}.bin'
    data = viz_data(ff, os.path.join(site, 'radio', t['src']))
    if not data:
        t.pop('viz', None)
        return
    os.makedirs(os.path.join(site, 'radio', 'viz'), exist_ok=True)
    with open(os.path.join(site, 'radio', rel), 'wb') as fh:
        fh.write(data)
    t['viz'] = rel


def text(tags, key):
    v = tags.get(key) if tags else None
    if v is None:
        return ''
    s = str(v.text[0] if hasattr(v, 'text') and v.text else v).strip()
    return re.sub(r'\s+', ' ', s)


def from_name(name):
    """«Капсула (Veranda Folk) - 13-2 m.mp3» → «Капсула (Veranda Folk)»."""
    base = re.sub(r'\.(mp3|m4a|aac|ogg|wav|flac)$', '', name, flags=re.I)
    return clean_title(base) or name


def clean_title(title):
    """Убрать служебные хвосты из названия: «Песня (стиль) - 24 m cut», «Песня 31 m», «Песня OV-BB3»."""
    t = (title or '').strip()
    for _ in range(3):
        t = re.sub(r'\s+OV-[A-Z0-9]+$', '', t)
        t = re.sub(r'\s*(?:-\s*)?\b\d{1,3}(?:-\d+)?\s*m(?:\s*cut)?$', '', t, flags=re.I)
        t = re.sub(r'\s+-\s+\d[\w-]*$', '', t)
        t = re.sub(r'\s+(?:cut|m)$', '', t, flags=re.I)
        t = re.sub(r'\)\s+\d{1,3}$', ')', t)
        t = re.sub(r'\)\s+-\s+\d.*$', ')', t)
    return t.strip(' -') or (title or '').strip()


def split_title(title, file=''):
    """«ДНК (Country Rave)» → («ДНК», «Country Rave»): название и версия."""
    m = re.match(r'^(.*?)\s*\(([^()]+)\)\s*$', title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    m = re.match(r'^(.+?)\s+-\s+(.+)$', title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    # версия только в имени файла: «УХ&Ч (Street) - 12 m.mp3»
    m = re.search(r'\(([^()]+)\)', from_name(file)) if file else None
    return title, (m.group(1).strip() if m else '')


def cover_files(img_bytes, out_big, out_small):
    from PIL import Image
    im = Image.open(io.BytesIO(img_bytes)).convert('RGB')
    w, h = im.size
    s = min(w, h)
    im = im.crop(((w - s) // 2, (h - s) // 2, (w - s) // 2 + s, (h - s) // 2 + s))
    im.resize((640, 640), Image.LANCZOS).save(out_big, 'JPEG', quality=86, optimize=True, progressive=True)
    im.resize((160, 160), Image.LANCZOS).save(out_small, 'JPEG', quality=82, optimize=True)
    # цвет обложки для подсветки плеера: средний насыщенный тон
    q = im.resize((48, 48)).quantize(colors=6, method=Image.Quantize.MEDIANCUT)
    pal = q.getpalette()
    counts = sorted(q.getcolors(), reverse=True)
    best, best_score = (120, 60, 140), -1
    for n, idx in counts:
        r, g, b = pal[idx * 3: idx * 3 + 3]
        mx, mn = max(r, g, b), min(r, g, b)
        sat = (mx - mn) / (mx or 1)
        light = (mx + mn) / 510
        score = n * (0.25 + sat) * (1 - abs(light - 0.5))
        if score > best_score:
            best, best_score = (r, g, b), score
    return '#%02x%02x%02x' % best


def process(f, site, ff):
    """Скачать трек, разобрать теги, пережать. Возвращает запись плейлиста."""
    from mutagen.mp3 import MP3
    from mutagen.id3 import ID3
    fid = f['id']
    raw = get(f'{N8N}/file?id={urllib.parse.quote(fid)}', binary=True)
    if len(raw) < 50_000:
        raise RuntimeError(f'{f["name"]}: файл не скачался ({len(raw)} байт)')
    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, 'in.mp3')
    open(src, 'wb').write(raw)
    try:
        tags = ID3(src)
    except Exception:
        tags = None
    info = MP3(src).info
    title = clean_title(text(tags, 'TIT2')) or from_name(f['name'])
    artist = text(tags, 'TPE1') or 'VitAlis'
    if artist.lower() == 'vitalis':
        artist = 'VitAlis'
    album = text(tags, 'TALB')
    year = text(tags, 'TDRC')[:4]
    genre = text(tags, 'TCON')
    name, version = split_title(title, f['name'])

    audio_dir = os.path.join(site, 'radio', 'audio')
    cov_dir = os.path.join(site, 'radio', 'covers')
    os.makedirs(audio_dir, exist_ok=True)
    os.makedirs(cov_dir, exist_ok=True)
    dst = os.path.join(audio_dir, fid + '.mp3')
    kbps = int((info.bitrate or 0) / 1000)
    if kbps > BITRATE + 16:
        subprocess.run([ff, '-v', 'error', '-y', '-i', src, '-map', '0:a:0', '-c:a', 'libmp3lame',
                        '-b:a', f'{BITRATE}k', '-map_metadata', '-1', '-id3v2_version', '3',
                        '-metadata', f'title={title}', '-metadata', f'artist={artist}', dst], check=True)
    else:
        shutil.copyfile(src, dst)

    color, cover, thumb = '#7a2d6e', '', ''
    pics = [v for k, v in (tags.items() if tags else []) if k.startswith('APIC')]
    if pics:
        pics.sort(key=lambda p: (p.type != 3, -len(p.data)))  # сначала «передняя обложка»
        try:
            big = os.path.join(cov_dir, fid + '.jpg')
            small = os.path.join(cov_dir, fid + '-s.jpg')
            color = cover_files(pics[0].data, big, small)
            cover, thumb = f'covers/{fid}.jpg', f'covers/{fid}-s.jpg'
        except Exception as e:
            print('  обложка не прочиталась:', e)
    shutil.rmtree(tmp, ignore_errors=True)
    lufs, gain = loudness(ff, dst)
    return {
        'id': fid, 'md5': f.get('md5Checksum', ''), 'file': f['name'],
        'title': title, 'name': name, 'version': version, 'artist': artist,
        'album': album, 'year': year, 'genre': genre,
        'duration': round(MP3(dst).info.length, 2),
        'src': f'audio/{fid}.mp3', 'cover': cover, 'thumb': thumb, 'color': color,
        'size': os.path.getsize(dst),
        'lufs': lufs, 'gain': gain,
    }


def process_jingle(f, site, ff):
    """Джингл из подпапки Jingles: короткая вставка между песнями, без тегов и обложки."""
    fid = f['id']
    raw = get(f'{N8N}/file?id={urllib.parse.quote(fid)}', binary=True)
    if len(raw) < 2_000:
        raise RuntimeError(f'{f["name"]}: файл не скачался ({len(raw)} байт)')
    tmp = tempfile.mkdtemp()
    src = os.path.join(tmp, 'in')
    open(src, 'wb').write(raw)
    out_dir = os.path.join(site, 'radio', 'jingles')
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, fid + '.mp3')
    subprocess.run([ff, '-v', 'error', '-y', '-i', src, '-map', '0:a:0', '-ac', '2', '-ar', '44100',
                    '-c:a', 'libmp3lame', '-b:a', f'{BITRATE}k', '-map_metadata', '-1', dst], check=True)
    shutil.rmtree(tmp, ignore_errors=True)
    from mutagen.mp3 import MP3
    name = re.sub(r'^\s*\d+[\s._-]*', '', os.path.splitext(f['name'])[0]).strip() or 'Радио Вита'
    lufs, gain = loudness(ff, dst)
    return {
        'id': fid, 'md5': f.get('md5Checksum', ''), 'file': f['name'], 'name': name,
        'duration': round(MP3(dst).info.length, 2), 'src': f'jingles/{fid}.mp3',
        'lufs': lufs, 'gain': gain,
    }


def sync_jingles(files, old, site, ff_get):
    """Джинглы: новые скачивает, удалённые убирает. Порядок по имени файла (01, 02…)."""
    known = {j['id']: j for j in old.get('jingles', [])}
    out = []
    for f in sorted(files, key=lambda x: x['name'].lower()):
        j = known.get(f['id'])
        if j and j.get('md5') == f.get('md5Checksum') and os.path.exists(os.path.join(site, 'radio', j['src'])):
            j = dict(j, file=f['name'])
        else:
            print('Новый джингл:', f['name'])
            try:
                j = process_jingle(f, site, ff_get())
            except Exception as e:
                print('  пропущен:', e)
                if not j:
                    continue
        if not j.get('viz') or not os.path.exists(os.path.join(site, 'radio', j['viz'])):
            try:
                write_viz(ff_get(), site, j)
            except Exception as e:
                print('  спектр не посчитался:', e)
        out.append(j)
    keep = {j['id'] for j in out}
    for fid, j in known.items():
        if fid not in keep:
            print('Джингл удалён из папки:', j.get('file'))
            for p in (j.get('src'), j.get('viz')):
                if p:
                    try:
                        os.remove(os.path.join(site, 'radio', p))
                    except FileNotFoundError:
                        pass
    return out


# ---------- ссылки на песни: страница с превью для мессенджеров ----------
SITE_URL = 'https://vitalisart.ru'
FONTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fonts')
TR = dict(zip('абвгдеёжзийклмнопрстуфхцчшщъыьэюя',
              ['a', 'b', 'v', 'g', 'd', 'e', 'e', 'zh', 'z', 'i', 'y', 'k', 'l', 'm', 'n', 'o', 'p', 'r', 's', 't',
               'u', 'f', 'h', 'ts', 'ch', 'sh', 'sch', '', 'y', '', 'e', 'yu', 'ya']))


def slugify(text):
    out = ''.join(TR.get(ch, ch) for ch in text.lower())
    out = re.sub(r'[^a-z0-9]+', '-', out).strip('-')
    return out[:60].strip('-') or 'pesnya'


def _font(name, size, weight):
    from PIL import ImageFont
    f = ImageFont.truetype(os.path.join(FONTS, name), size)
    try:
        f.set_variation_by_axes([weight])
    except Exception:
        pass
    return f


def _wrap(draw, text, font, width, lines):
    words, rows, cur = text.split(), [], ''
    for w in words:
        test = (cur + ' ' + w).strip()
        if draw.textlength(test, font=font) <= width or not cur:
            cur = test
        else:
            rows.append(cur)
            cur = w
    rows.append(cur)
    if len(rows) > lines:
        rows = rows[:lines]
        while rows[-1] and draw.textlength(rows[-1] + '…', font=font) > width:
            rows[-1] = rows[-1][:-1]
        rows[-1] = rows[-1].rstrip() + '…'
    return rows


def og_card(site, t, dst):
    """Карточка 1200×630 для превью: размытая обложка фоном, обложка слева, название и версия справа."""
    from PIL import Image, ImageDraw, ImageFilter
    W, H = 1200, 630
    cov = Image.open(os.path.join(site, 'radio', t['cover'])).convert('RGB')
    bg = cov.resize((W, W)).crop((0, (W - H) // 2, W, (W + H) // 2)).filter(ImageFilter.GaussianBlur(42))
    shade = Image.new('RGB', (W, H), (10, 6, 18))
    grad = Image.linear_gradient('L').rotate(90).resize((W, H))
    bg = Image.composite(shade, bg, grad.point(lambda v: 150 + v * 90 // 255))
    S, X, Y = 470, 70, 80
    sh = Image.new('L', (W, H), 0)
    ImageDraw.Draw(sh).rounded_rectangle([X + 6, Y + 18, X + S + 6, Y + S + 18], 34, fill=170)
    bg.paste((0, 0, 0), (0, 0), sh.filter(ImageFilter.GaussianBlur(22)))
    m = Image.new('L', (S, S), 0)
    ImageDraw.Draw(m).rounded_rectangle([0, 0, S - 1, S - 1], 28, fill=255)
    bg.paste(cov.resize((S, S), Image.LANCZOS), (X, Y), m)
    d = ImageDraw.Draw(bg)
    x0, wmax = 600, 540
    name = t.get('name') or t.get('title') or ''
    ver = (t.get('version') or '').strip()
    ver = ver[:1].upper() + ver[1:]
    fv = _font('Manrope.ttf', 34, 600)
    vrows = _wrap(d, ver, fv, wmax, 2) if ver else []
    # самый крупный размер, при котором название влезает в две строки по ширине
    for size in (88, 80, 72, 64, 58, 52, 46, 40):
        f = _font('Exo2.ttf', size, 800)
        rows = _wrap(d, name, f, wmax, 2)
        lh = int(size * 1.1)
        total = 40 + 18 + lh * len(rows) + (12 + 44 * len(vrows) if vrows else 0) + 14 + 40 + 40 + 74
        if all(d.textlength(r, font=f) <= wmax for r in rows) and total <= 540:
            break
    y = max(56, (H - total) // 2)
    d.ellipse([x0, y + 12, x0 + 16, y + 28], fill=(255, 59, 74))
    d.text((x0 + 28, y + 4), 'РАДИО ВИТА', font=_font('Exo2.ttf', 30, 800), fill=(255, 208, 122))
    y += 40 + 18
    for r in rows:
        d.text((x0, y - int(size * .12)), r, font=f, fill=(255, 255, 255))
        y += lh
    if vrows:
        y += 12
        for r in vrows:
            d.text((x0, y), r, font=fv, fill=(232, 220, 239))
            y += 44
    y += 14
    d.text((x0, y), t.get('artist') or 'VitAlis', font=_font('Manrope.ttf', 30, 800), fill=(255, 150, 110))
    y += 40 + 40
    # кнопка «Слушать» и адрес
    py, ph, pw = y, 74, 238
    pill = Image.new('RGB', (pw, ph))
    pd = ImageDraw.Draw(pill)
    for i in range(pw):
        k = i / pw
        pd.line([(i, 0), (i, ph)], fill=(255, int(91 - 30 * k), int(58 + 52 * k)))
    pm = Image.new('L', (pw, ph), 0)
    ImageDraw.Draw(pm).rounded_rectangle([0, 0, pw - 1, ph - 1], ph // 2, fill=255)
    bg.paste(pill, (x0, py), pm)
    d.polygon([(x0 + 34, py + 22), (x0 + 34, py + 52), (x0 + 58, py + 37)], fill=(255, 255, 255))
    d.text((x0 + 74, py + 17), 'Слушать', font=_font('Exo2.ttf', 34, 800), fill=(255, 255, 255))
    d.text((x0 + pw + 26, py + 20), 'vitalisart.ru/radio', font=_font('Manrope.ttf', 28, 600), fill=(200, 186, 208))
    bg.save(dst, quality=86, optimize=True, progressive=True)


PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} · VitAlis · Радио Вита</title>
<meta name="description" content="{desc}">
<link rel="canonical" href="{url}">
<meta property="og:type" content="music.song">
<meta property="og:site_name" content="Радио Вита · VitAlis">
<meta property="og:locale" content="ru_RU">
<meta property="og:title" content="{ogtitle}">
<meta property="og:description" content="{desc}">
<meta property="og:url" content="{url}">
<meta property="og:image" content="{img}">
<meta property="og:image:type" content="image/jpeg">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="Обложка песни «{name}»">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{ogtitle}">
<meta name="twitter:description" content="{desc}">
<meta name="twitter:image" content="{img}">
<meta name="theme-color" content="#0b0614">
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<script>location.replace('/radio/?t={id}');</script>
<style>body{{margin:0;min-height:100vh;display:grid;place-items:center;background:#0a0612;color:#f8f1fb;font:18px/1.5 system-ui,sans-serif}}a{{color:#ffd07a}}</style>
</head>
<body><p><a href="/radio/?t={id}">Слушать «{name}» на Радио Вита</a></p></body>
</html>
"""


def write_share(site, tracks):
    """Для каждой песни: страница radio/t/<slug>/ и карточка radio/og/<id>-<ключ>.jpg. Возвращает True, если что-то поменялось."""
    import hashlib, html as H
    changed = False
    used, pages, cards = set(), set(), set()
    os.makedirs(os.path.join(site, 'radio', 't'), exist_ok=True)
    os.makedirs(os.path.join(site, 'radio', 'og'), exist_ok=True)
    for t in tracks:
        name = t.get('name') or t.get('title') or ''
        ver = (t.get('version') or '').strip()
        base = slugify(f'{name} {ver}')
        slug, n = base, 2
        while slug in used:
            slug, n = f'{base}-{n}', n + 1
        used.add(slug)
        key = hashlib.md5(f"{name}|{ver}|{t.get('artist')}|{t.get('cover')}|{t.get('md5')}|v1".encode()).hexdigest()[:8]
        og = f"og/{t['id']}-{key}.jpg"
        cards.add(os.path.basename(og))
        if not os.path.exists(os.path.join(site, 'radio', og)) and t.get('cover'):
            og_card(site, t, os.path.join(site, 'radio', og))
            changed = True
        if t.get('share') != slug or t.get('og') != og:
            t['share'], t['og'] = slug, og
            changed = True
        title = f'{name} ({ver})' if ver else name
        page = PAGE.format(
            title=H.escape(title), name=H.escape(name), id=H.escape(t['id']),
            ogtitle=H.escape(f'{title} · VitAlis'),
            desc=H.escape(f'Песня VitAlis «{title}». Слушать на Радио Вита: общий эфир и свой плейлист.'),
            url=f'{SITE_URL}/radio/t/{slug}/', img=f'{SITE_URL}/radio/{og}')
        pages.add(slug)
        path = os.path.join(site, 'radio', 't', slug, 'index.html')
        old = open(path, encoding='utf-8').read() if os.path.exists(path) else None
        if old != page:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as fh:
                fh.write(page)
            changed = True
    for d in os.listdir(os.path.join(site, 'radio', 't')):
        if d not in pages:
            shutil.rmtree(os.path.join(site, 'radio', 't', d), ignore_errors=True)
            changed = True
    for f in os.listdir(os.path.join(site, 'radio', 'og')):
        if f not in cards:
            os.remove(os.path.join(site, 'radio', 'og', f))
            changed = True
    return changed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--site', default='.')
    a = ap.parse_args()
    site = a.site
    pl_path = os.path.join(site, 'radio', 'playlist.json')
    old = {}
    if os.path.exists(pl_path):
        old = json.load(open(pl_path, encoding='utf-8'))
    known = {t['id']: t for t in old.get('tracks', [])}

    files = [f for f in get(f'{N8N}/files').get('files', [])
             if str(f.get('mimeType', '')).startswith('audio') or f['name'].lower().endswith('.mp3')]
    jfiles = [f for f in files if JINGLES_FOLDER in (f.get('parents') or [])]
    files = [f for f in files if JINGLES_FOLDER not in (f.get('parents') or [])]
    try:
        state = get(f'{N8N}/state', tries=2, timeout=30)
    except Exception as e:
        print('Порядок из админки недоступен, оставляю прежний:', e)
        state = old.get('state', {'order': [], 'hidden': [], 'saved': ''})

    ff = None
    tracks, changed = {}, False
    for f in files:
        t = known.get(f['id'])
        if t and t.get('md5') == f.get('md5Checksum') and os.path.exists(os.path.join(site, 'radio', t['src'])):
            if t.get('file') != f['name']:
                t['file'] = f['name']
                changed = True
            if 'gain' not in t:
                ff = ff or ffmpeg_bin()
                t['lufs'], t['gain'] = loudness(ff, os.path.join(site, 'radio', t['src']))
                changed = True
            if not t.get('viz') or not os.path.exists(os.path.join(site, 'radio', t['viz'])):
                ff = ff or ffmpeg_bin()
                try:
                    write_viz(ff, site, t)
                    changed = True
                except Exception as e:
                    print('  спектр не посчитался:', e)
            tracks[f['id']] = t
            continue
        ff = ff or ffmpeg_bin()
        print('Новый или изменённый трек:', f['name'])
        try:
            tracks[f['id']] = process(f, site, ff)
            changed = True
            try:
                write_viz(ff, site, tracks[f['id']])
            except Exception as e:
                print('  спектр не посчитался:', e)
        except Exception as e:
            print('  пропущен:', e)
            if t:
                tracks[f['id']] = t

    for fid, t in known.items():
        if fid not in tracks:
            print('Удалён из папки:', t.get('file') or t.get('title'))
            for p in (t.get('src'), t.get('cover'), t.get('thumb'), t.get('viz')):
                if p:
                    try:
                        os.remove(os.path.join(site, 'radio', p))
                    except FileNotFoundError:
                        pass
            changed = True

    order = [i for i in state.get('order', []) if i in tracks]
    rest = sorted((i for i in tracks if i not in order), key=lambda i: tracks[i]['file'].lower())
    hidden = set(state.get('hidden', []))
    ordered = []
    for i in order + rest:
        t = dict(tracks[i])
        t['hidden'] = i in hidden
        ordered.append(t)

    new_state = {'order': state.get('order', []), 'hidden': sorted(hidden & set(tracks)), 'saved': state.get('saved', '')}
    old_view = [(t['id'], t.get('hidden', False)) for t in old.get('tracks', [])]
    new_view = [(t['id'], t['hidden']) for t in ordered]
    if old_view != new_view:
        changed = True

    def ff_get():
        nonlocal_ff[0] = nonlocal_ff[0] or ffmpeg_bin()
        return nonlocal_ff[0]
    nonlocal_ff = [ff]
    jingles = sync_jingles(jfiles, old, site, ff_get)
    if [(j['id'], j.get('md5'), j.get('file')) for j in jingles] != \
            [(j['id'], j.get('md5'), j.get('file')) for j in old.get('jingles', [])] or \
            old.get('jingleEvery') != (JINGLE_EVERY if jingles else None):
        changed = True

    try:
        if write_share(site, ordered):
            changed = True
    except Exception as e:
        print('  страницы песен не обновились:', e)

    if not changed:
        print('Без изменений')
        out = 'false'
    else:
        data = {
            'updated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
            'api': N8N,
            'state': new_state,
            'tracks': ordered,
        }
        if jingles:
            data['jingles'] = jingles
            data['jingleEvery'] = JINGLE_EVERY
        os.makedirs(os.path.dirname(pl_path), exist_ok=True)
        with open(pl_path, 'w', encoding='utf-8') as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        vis = [t for t in ordered if not t['hidden']]
        print(f'Плейлист: {len(ordered)} треков, в эфире {len(vis)}, '
              f'{sum(t["duration"] for t in vis) / 60:.0f} мин, джинглов {len(jingles)}')
        out = 'true'
    gh = os.environ.get('GITHUB_OUTPUT')
    if gh:
        with open(gh, 'a') as fh:
            fh.write(f'changed={out}\n')


if __name__ == '__main__':
    main()
