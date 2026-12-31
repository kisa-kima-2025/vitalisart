/* Яндекс Метрика: включается только после согласия посетителя, без Вебвизора */
(() => {
  const ID = 115472023, KEY = 'vit-metrika';
  const live = /^(www\.)?vitalisart\.ru$/.test(location.hostname);
  const get = () => { try { return localStorage.getItem(KEY); } catch { return null; } };
  const put = v => { try { localStorage.setItem(KEY, v); } catch {} };

  let on = false;
  const start = () => {
    if (on) return;
    on = true;
    window.ym = window.ym || function () { (window.ym.a = window.ym.a || []).push(arguments); };
    window.ym.l = Date.now();
    window.ym(ID, 'init', {webvisor: false, clickmap: false, trackLinks: true, accurateTrackBounce: true});
    if (!live) return; // черновик на компьютере в статистику не попадает
    const s = document.createElement('script');
    s.async = true;
    s.src = 'https://mc.yandex.ru/metrika/tag.js?id=' + ID;
    document.head.append(s);
  };

  // Цели: идентификатор и место на странице
  const GOALS = [
    ['vau', '#vau .go a'],
    ['video', '#vids a'],
    ['support', '#extra .hot a'],
    ['contact', '#cont a'],
    ['listen', '#new-info .plats a, #links a, #lines a'],
    ['release', '#grid a, #new-covers a, #stage a']
  ];
  document.addEventListener('click', e => {
    const a = on && e.target.closest('a');
    const g = a && GOALS.find(([, s]) => a.matches(s));
    if (g) window.ym(ID, 'reachGoal', g[0], g[0] === 'vau' ? {vau: a.getAttribute('aria-label')} : undefined);
  });

  const drop = () => document.cookie.split(';').map(c => c.split('=')[0].trim()).filter(n => n.startsWith('_ym')).forEach(n =>
    ['', ';domain=' + location.hostname, ';domain=.' + location.hostname.replace(/^www\./, '')].forEach(d => { document.cookie = n + '=;path=/;max-age=0' + d; }));

  const ask = () => {
    if (document.getElementById('ck')) return;
    const st = document.createElement('style');
    st.textContent = '#ck{position:fixed;inset:auto 12px 12px;z-index:50;max-width:760px;margin:0 auto;display:flex;flex-wrap:wrap;align-items:center;gap:12px 20px;padding:16px 20px;border-radius:16px;background:#1b1020;color:#fff;border:1px solid #ffffff40;box-shadow:0 10px 40px #0007;font:15px/1.45 Manrope,system-ui,sans-serif}#ck p{flex:1 1 320px;margin:0}#ck a{color:#ffb4a3}#ck div{display:flex;gap:10px}#ck button{min-height:44px;padding:0 18px;border-radius:999px;border:2px solid #fff;background:#fff;color:#1b1020;font:700 15px Manrope,system-ui,sans-serif;cursor:pointer}#ck button:focus-visible{outline:3px solid #ff5b3a;outline-offset:3px}';
    const b = document.createElement('div');
    b.id = 'ck';
    b.setAttribute('role', 'region');
    b.setAttribute('aria-label', 'Согласие на статистику');
    b.innerHTML = '<p>Можно посчитать ваше посещение? Яндекс Метрика сохранит cookie в браузере. <a href="/privacy.html">Подробнее</a></p><div><button type="button" data-v="yes">Разрешить</button><button type="button" data-v="no">Отказаться</button></div>';
    b.onclick = e => {
      const v = e.target.dataset.v;
      if (!v) return;
      put(v);
      b.remove();
      document.dispatchEvent(new Event('vit-choice'));
      if (v === 'yes') start(); else drop();
    };
    document.head.append(st);
    document.body.append(b);
  };

  window.vitMetrika = {get, reset() { put(''); drop(); location.reload(); }};
  if (get() === 'yes') start(); else if (get() !== 'no') ask();
})();
