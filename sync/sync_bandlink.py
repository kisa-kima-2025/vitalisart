#!/usr/bin/env python3
"""
Синхронизация сайта VitAlis с BandLink.

Читает страницу профиля https://band.link/<alias>, все смартлинки релизов,
треклисты и длительности из открытого API Deezer, названия видео YouTube,
скачивает обложки и превью и пишет data.json рядом с index.html.

Запуск:  python3 sync_bandlink.py --site ../            (папка сайта)
         python3 sync_bandlink.py --site ../ --alias vitalis

Кроме основного профиля читаются релизы партнёрских проектов из PARTNERS (Doobrava).

Нужен только Python 3.8+. Если установлен Pillow, обложки уменьшаются до 480 px.
Релизы, которых больше нет в BandLink, остаются в разделе архива (src = "archive"),
чтобы ничего не пропадало с сайта. Скрипт ничего не удаляет.
"""
import argparse, json, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

UA = "Mozilla/5.0 (VitAlis site sync)"
S3 = "https://music-bandlink.s3.yandex.net/img/bandlinks/"
DEC = json.JSONDecoder()
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")

PLATFORMS = [  # (подстрока адреса, название)
    ("music.yandex.", "Яндекс Музыка"), ("music.mts.ru", "КИОН Музыка"),
    ("music.vk.com", "VK Музыка"), ("vk.com/music", "VK Музыка"),
    ("music.apple.com", "Apple Music"), ("deezer.com", "Deezer"),
    ("zvuk.com", "Звук"), ("spotify.com", "Spotify"),
    ("music.youtube.com", "YouTube Music"), ("youtube.com", "YouTube"),
    ("youtu.be", "YouTube"), ("soundcloud.com", "SoundCloud"),
]

# Пресейв в BandLink: вместо адреса приходит «площадка:код релиза», кнопка ведёт на смартлинк
SCHEMES = {"yandex": "Яндекс Музыка", "mts": "КИОН Музыка", "kion": "КИОН Музыка",
           "vkmusic": "VK Музыка", "vk": "VK Музыка", "apple": "Apple Music",
           "itunes": "Apple Music", "spotify": "Spotify", "deezer": "Deezer",
           "zvuk": "Звук", "youtube": "YouTube Music", "youtubemusic": "YouTube Music"}

# Партнёрские проекты, чьи релизы тоже входят в дискографию. Берётся весь профиль BandLink
# проекта, поэтому сюда можно добавлять только проекты, где все песни с участием автора.
# deezer: номер артиста, по нему ищется треклист, если в BandLink нет ссылки на Deezer.
# youtube: канал, чьи последние видео (без Shorts) встают в раздел «Видео» после видео из BandLink.
PARTNERS = [{"alias": "doobrava", "artist": "Doobrava", "line": "d", "deezer": 385838031,
             "youtube": "Doobrava"}]
CHANNEL_MAX = 6  # сколько последних видео брать с канала партнёра


def get(url, binary=False, tries=3, ua=UA):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=30) as r:
                b = r.read()
                return b if binary else b.decode("utf-8", "replace")
        except Exception as e:  # сеть иногда моргает
            if i == tries - 1:
                raise
            time.sleep(2 * (i + 1))


def rsc(html):
    """Склеивает данные Next.js (self.__next_f.push) в одну строку."""
    parts = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', html, re.S)
    return "".join(json.loads('"' + p + '"') for p in parts)


def field(t, key, default=None):
    i = t.find('"' + key + '":')
    if i < 0:
        return default
    try:
        v, _ = DEC.raw_decode(t, i + len(key) + 3)
        return v
    except ValueError:
        return default


def full_img(x):
    if not x:
        return None
    return x if x.startswith("http") else S3 + x


def platform(url):
    for k, n in PLATFORMS:
        if k in url:
            return n
    return urllib.parse.urlparse(url).netloc


def is_presave_link(u):
    return bool(u) and "://" not in u and ":" in u


def clean_links(urls, smartlink=None):
    out, seen = [], set()
    for u in urls:
        if not u or "app=itunes" in u:
            continue
        if is_presave_link(u):
            sch = u.split(":", 1)[0].lower()
            n, u, pre = SCHEMES.get(sch, sch.capitalize()), smartlink or u, True
        else:
            n, pre = platform(u), False
        if not n or n in seen:
            continue
        seen.add(n)
        out.append({"name": n, "url": u, "presave": True} if pre else {"name": n, "url": u})
    return out


def line_of(artist):
    a = (artist or "").lower()
    for p in PARTNERS:
        if p["artist"].lower() == a.strip():
            return p["line"]
    if "kids" in a:
        return "k"
    if "edm" in a:
        return "e"
    return "v"


def strip_artist(title, artist):
    for a in filter(None, [artist, "VitAlis EDM", "VitAlis Kids", "VitAlis", "Vitalis"]):
        if title.lower().startswith(a.lower() + " - "):
            return title[len(a) + 3:].strip()
    return title


def deezer_tracks(links):
    for l in links:
        m = re.search(r"deezer\.com/(?:[a-z]{2}/)?album/(\d+)", l["url"])
        if not m:
            continue
        try:
            d = json.loads(get("https://api.deezer.com/album/" + m.group(1)))
        except Exception:
            return None, None, None
        if d.get("error"):
            return None, None, None
        tr = [{"t": t["title"], "d": int(t.get("duration") or 0)} for t in d.get("tracks", {}).get("data", [])]
        artists = [c["name"] for c in d.get("contributors", [])]
        return tr, artists, d.get("release_date")
    return None, None, None


def norm(s):
    return re.sub(r"\s+", " ", (s or "").lower().replace("ё", "е")).strip()


def deezer_link(artist, title):
    """Ссылка на релиз партнёра в Deezer, если её нет в BandLink. Ищет только у известного артиста."""
    pid = next((p["deezer"] for p in PARTNERS if norm(p["artist"]) == norm(artist)), None)
    if not pid:
        return None
    try:
        d = json.loads(get("https://api.deezer.com/artist/%d/albums?limit=100" % pid))
    except Exception:
        return None
    for x in d.get("data", []):
        if norm(x.get("title")) == norm(title):
            return {"name": "Deezer", "url": "https://www.deezer.com/album/%d" % x["id"]}
    return None


def yandex_id(links):
    for l in links:
        m = re.search(r"music\.yandex\.[a-z]+/album/(\d+)", l["url"])
        if m:
            return m.group(1)
    return None


def channel_videos(handle):
    """Номера последних видео канала YouTube, от новых к старым. Shorts на этой вкладке нет."""
    # RSS-лента YouTube отвечает 503, поэтому читается сама страница канала
    h = get("https://www.youtube.com/@%s/videos" % handle)
    ids = re.findall(r'"(?:contentId|videoRenderer":\{"videoId)":"([\w-]{11})"', h)
    return list(dict.fromkeys(ids))[:CHANNEL_MAX]


# VK Видео без входа отдаёт разметку страницы только ботам предпросмотра ссылок,
# в ней есть список клипов канала (JSON-LD VideoGallery): адрес, длительность, дата, описание, превью
BOT_UA = "TelegramBot (like TwitterBot)"


def vk_handle(official):
    for l in official:
        m = re.match(r"https?://(?:m\.)?vk\.(?:ru|com)/([\w.]+)/?$", l.get("url", ""))
        if m:
            return m.group(1)
    return None


def secs(iso):
    m = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    return sum(int(x or 0) * k for x, k in zip(m.groups(), (3600, 60, 1))) if m else 0


def clip_text(desc):
    """Первая строка описания без ссылок: подпись карточки."""
    for line in (desc or "").splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line and not re.search(r"https?://|band\.link/|\b(vk|max)\.(ru|com)/", line):
            return line
    return None


def vk_clips(handle):
    h = get("https://vkvideo.ru/@%s/clips" % handle, ua=BOT_UA)
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', h, re.S):
        try:
            d = json.loads(m.group(1))
        except ValueError:
            continue
        if d.get("@type") == "VideoGallery":
            return d.get("video") or []
    return []


def save_img(url, path):
    if not url:
        return False
    if os.path.exists(path):
        return True
    try:
        if "mzstatic.com" in url:
            url = re.sub(r"/\d+x\d+bb\.jpg$", "/480x480bb.jpg", url)
        b = get(url, binary=True)
    except Exception as e:
        print("  ! обложка не скачалась:", url, e, file=sys.stderr)
        return False
    try:
        from io import BytesIO
        from PIL import Image
        im = Image.open(BytesIO(b)).convert("RGB")
        im.thumbnail((480, 480))
        im.save(path, "JPEG", quality=82)
    except Exception:
        with open(path, "wb") as f:
            f.write(b)
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default=os.path.join(os.path.dirname(__file__), ".."))
    ap.add_argument("--alias", default="vitalis")
    a = ap.parse_args()
    site = os.path.abspath(a.site)
    os.makedirs(os.path.join(site, "covers"), exist_ok=True)
    os.makedirs(os.path.join(site, "videos"), exist_ok=True)
    os.makedirs(os.path.join(site, "clips"), exist_ok=True)
    data_path = os.path.join(site, "data.json")
    old = json.load(open(data_path, encoding="utf-8")) if os.path.exists(data_path) else {}
    old_rel = {r["key"]: r for r in old.get("releases", [])}
    # после выхода ключ пресейва меняется на номер альбома, а смартлинк остаётся прежним
    old_sl = {r["smartlink"]: r for r in old.get("releases", []) if r.get("smartlink")}

    print("Профиль https://band.link/" + a.alias)
    t = rsc(get("https://band.link/" + a.alias))
    contacts = field(t, "profile_contacts", "") or ""
    tg = re.search(r"@([A-Za-z0-9_]{4,})", contacts)
    mail = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", contacts)
    phone = re.search(r"\+?\d[\d .()-]{8,}\d", contacts)
    official = []
    for k, n in [("artist_yandex_music", "Яндекс Музыка"), ("artist_vk", "ВКонтакте"),
                 ("artist_telegram", "Telegram"), ("artist_youtube", "YouTube"),
                 ("artist_instagram", "Instagram"), ("artist_whatsapp", "MAX" )]:
        u = field(t, k)
        if u:
            official.append({"name": "MAX" if "max.ru" in u else n, "url": u})
    profile = {
        "name": field(t, "artist_name", "VitAlis"),
        "header": field(t, "text_header"),
        "text": field(t, "text"),
        "contacts": {
            "telegram": tg.group(1) if tg else None,
            "email": mail.group(0) if mail else None,
            "phone": re.sub(r"\D", "", phone.group(0)) if phone else None,
        },
        "donate": field(t, "donate_links", []) or [],
        "partners": field(t, "profile_links", []) or [],
        "official": official,
        "bandlink": "https://band.link/" + a.alias,
    }

    items = list(field(t, "release_links", []) or [])
    failed = set()  # проекты, чей профиль не открылся: их релизы остаются как были
    for p in PARTNERS:
        print("Партнёр https://band.link/" + p["alias"])
        try:
            items += field(rsc(get("https://band.link/" + p["alias"])), "release_links", []) or []
        except Exception as e:
            print("  ! профиль не открылся:", e, file=sys.stderr)
            failed.add(p["line"])

    releases, seen, seen_sl = [], set(), set()
    for r in items:
        sl = r.get("smartlink_url")
        if not sl or sl in seen_sl:  # общий релиз есть в обоих профилях
            continue
        print("  релиз", sl)
        try:
            st = rsc(get(sl))
        except Exception as e:
            print("  ! смартлинк не открылся:", e, file=sys.stderr)
            continue
        links = clean_links(r.get("urls") or [x.get("url") for x in (field(st, "links", []) or [])], sl)
        yid = yandex_id(links)
        key = yid or sl.rsplit("/", 1)[-1]
        if key in seen:
            continue
        prev = old_rel.get(key) or old_sl.get(sl) or {}
        artist = field(st, "artist_name") or prev.get("artist") or profile["name"]
        presave = any(l.get("presave") for l in links) or (field(st, "publish_date") or "") > TODAY
        if not presave and not any(l["name"] == "Deezer" for l in links):
            dl = deezer_link(artist, strip_artist(field(st, "release_name") or "", artist)) \
                or next((l for l in prev.get("links", []) if l["name"] == "Deezer"), None)
            links += [dl] if dl else []
        tracks, artists, dz_date = deezer_tracks(links)
        rel = {
            "key": key,
            "title": strip_artist(field(st, "release_name") or prev.get("title") or key, artist),
            "artist": artist,
            "feat": [x for x in (artists or prev.get("feat") or []) if x.lower() != artist.lower()],
            "line": line_of(artist if "vitalis" in artist.lower() else " ".join(artists or []) or artist),
            # дата выхода: Deezer, затем уже известная, затем дата смартлинка (у пресейва она раньше релиза)
            "date": dz_date or prev.get("date") or field(st, "publish_date"),
            "smartlink": sl,
            "yandex": "https://music.yandex.ru/album/" + yid if yid else None,
            "links": links,
            "tracks": tracks or prev.get("tracks") or [],
            "src": "bandlink",
            # будущий релиз: ссылки пресейва или дата смартлинка позже сегодняшней
            "presave": presave,
        }
        cover = os.path.join("covers", key + ".jpg")
        if save_img(full_img(r.get("image")) or full_img(field(st, "release_image")), os.path.join(site, cover)):
            rel["cover"] = cover
        elif prev.get("cover"):
            rel["cover"] = prev["cover"]
        # обложка установлена вручную: covers/manual/<конец смартлинка>.jpg важнее, чем BandLink
        own = "covers/manual/" + sl.rstrip("/").split("/")[-1] + ".jpg"
        if os.path.exists(os.path.join(site, own)):
            rel["cover"] = own
        releases.append(rel)
        seen.add(key)
        seen_sl.add(sl)

    for k, r in old_rel.items():  # то, чего нет в BandLink, уходит в архив
        if k not in seen and r.get("smartlink") not in seen_sl:
            r["line"] = line_of(r["artist"]) if r["line"] == "v" else r["line"]
            if r["line"] not in failed:
                r["src"] = "archive"
            releases.append(r)
    releases.sort(key=lambda r: (r.get("date") or "", r["key"]), reverse=True)

    vids = []  # (номер видео, канал партнёра или None)
    for u in field(t, "videos", []) or []:
        m = re.search(r"(?:youtu\.be/|v=|shorts/)([\w-]{11})", u)
        if m:
            vids.append((m.group(1), None))
    for p in PARTNERS:
        if not p.get("youtube"):
            continue
        try:
            ids = channel_videos(p["youtube"])
        except Exception as e:
            print("  ! канал YouTube не открылся:", e, file=sys.stderr)
            ids = []
        # канал не прочитался: остаются видео, найденные раньше
        ids = ids or [v["id"] for v in old.get("videos", []) if v.get("channel") == p["youtube"]]
        print("Канал YouTube @%s: %d видео" % (p["youtube"], len(ids)))
        vids += [(i, p["youtube"]) for i in ids]

    videos, seen_v = [], set()
    for vid, channel in vids:
        if vid in seen_v:  # одно видео есть и в BandLink, и на канале партнёра
            continue
        seen_v.add(vid)
        title = None
        try:
            title = json.loads(get("https://www.youtube.com/oembed?format=json&url=https://youtu.be/" + vid)).get("title")
        except Exception:
            title = next((v.get("title") for v in old.get("videos", []) if v["id"] == vid), None)
        thumb = os.path.join("videos", vid + ".jpg")
        save_img("https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid, os.path.join(site, thumb))
        title = re.sub(r"\s+", " ", title).strip() if title else None
        v = {"id": vid, "title": title, "url": "https://youtu.be/" + vid, "thumb": thumb}
        if channel:
            v["channel"] = channel
        videos.append(v)

    # Клипы VK Видео: канал берётся из ссылки на ВКонтакте в профиле BandLink
    clips, handle = [], vk_handle(profile["official"]) or "vitalismusic"
    try:
        for v in vk_clips(handle):
            m = re.search(r"clip(-?\d+_\d+)", v.get("contentUrl", ""))
            if not m:
                continue
            cid = m.group(1)
            thumb = os.path.join("clips", cid.lstrip("-") + ".jpg")
            save_img((v.get("thumbnailUrl") or "").replace("fn=vid_u", "fn=vid_w"), os.path.join(site, thumb))
            clips.append({"id": cid, "url": "https://vkvideo.ru/clip" + cid, "thumb": thumb,
                          "d": secs(v.get("duration")), "date": (v.get("datePublished") or "")[:10],
                          "text": clip_text(v.get("description"))})
        print("Клипы VK @%s: %d" % (handle, len(clips)))
    except Exception as e:
        print("  ! клипы VK не открылись:", e, file=sys.stderr)
    clips = clips or old.get("clips", [])  # VK не ответил: остаются клипы, найденные раньше

    out = {
        "updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": profile["bandlink"],
        "profile": profile,
        "releases": releases,
        "videos": videos,
        "clips": clips,
        "clips_page": "https://vkvideo.ru/@%s/clips" % handle,
        "upcoming": old.get("upcoming", []),
    }
    nb = sum(1 for r in releases if r["src"] == "bandlink")
    same = {k: v for k, v in out.items() if k != "updated"} == {k: v for k, v in old.items() if k != "updated"}
    if same:
        print("Без изменений: данные совпадают с BandLink, data.json не тронут")
        return
    with open(data_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print("Готово: %d релизов из BandLink, %d в архиве, %d видео -> %s" % (nb, len(releases) - nb, len(videos), data_path))


if __name__ == "__main__":
    main()
