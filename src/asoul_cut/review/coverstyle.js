// 封面字的字体、字号、配色：审核页面「② 标题与出片」封面下面那排、封面编辑器里选中一层字时共用。
// 配色的算法和 cover.palette_style 一样（各配色由服务器给，这里只照同样的规则算描边、投影有多粗），字体列表问 /api/cover/fonts。
(() => {
  const HEX = /^#[0-9a-f]{6}$/i;
  const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const hex2 = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  const toHex = rgb => '#' + rgb.map(v => Math.max(0, Math.min(255, v | 0)).toString(16).padStart(2, '0')).join('').toUpperCase();
  function luma([r, g, b]) { const ch = v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; }; return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b); }
  // 和 cover.deepen 一样：浅的成员色和白字对比度不到 3 就按比例压暗（色相不变）
  function deepenRgb(h) {
    const rgb = HEX.test(h || '') ? hex2(h) : [41, 41, 41];
    let k = 1;
    while (1.05 / (luma(rgb.map(v => Math.trunc(v * k))) + 0.05) < 3 && k > 0.05) k -= 0.03;
    return rgb.map(v => Math.trunc(v * k));
  }
  const deepen = h => toHex(deepenRgb(h));
  const amount = (spec, size, sw) => spec === 'sw' ? sw : Array.isArray(spec) ? Math.max(spec[1], Math.floor(size / spec[0])) : (+spec || 0);
  // 配色 p 在字号 size 时图层的那几项 {fills, stroke, sw, shadow}；member 是这条的成员色（"m" "m0" "mshade" 用）
  function style(p, size, member) {
    const m = HEX.test(member || '') ? member : '#292929', edge = deepenRgb(m);
    const sub = { m: toHex(edge), m0: m.toUpperCase(), mshade: toHex(edge.map(v => Math.trunc(v * 0.35))) };
    const col = v => sub[v] || v;
    const sw = amount(p.sw, size), sh = p.shadow;
    let shadow = null;
    if (sh) { const off = amount(sh.off, size, sw); shadow = { dx: off, dy: off, color: col(sh.color), sw: sh.grow != null ? sw + amount(sh.grow, size) : 0 }; }
    return { fills: p.fills.map(col), stroke: col(p.stroke), sw, shadow };
  }
  // 这一层字是不是这种配色（和 cover.palette_of 一样：字色、描边色、投影色对得上就算，粗细不比）——编辑器里把对应的色块标出来
  function matches(L, p, member) {
    const s = style(p, Math.round(L.size), member), cs = x => JSON.stringify([x.fills || [], x.stroke, (x.shadow || {}).color]);
    return cs(s) === cs(L);
  }
  // 色块：「封面」两个字按这种配色画（几种字色一字一个，描边、投影按 60 号字的比例缩小）
  function chip(p, member) {
    const s = style(p, 60, member), k = 17 / 60, f = s.fills;
    const t = (x, fill, dx, dy, stroke, w) => `<text x="${x + dx}" y="${18 + dy}" fill="${fill}"${w > 0 ? ` stroke="${stroke}" stroke-width="${(w * 2 * k).toFixed(1)}" paint-order="stroke" stroke-linejoin="round"` : ''}>${x < 15 ? '封' : '面'}</text>`;
    const sh = s.shadow;
    const glyphs = [2, 19].map((x, i) => (sh ? t(x, sh.color, sh.dx * k, sh.dy * k, sh.color, sh.sw) : '') + t(x, f[i % f.length], 0, 0, s.stroke, s.sw)).join('');
    return `<svg viewBox="0 0 38 24" width="38" height="24" aria-hidden="true" style="font: 800 17px 'Microsoft YaHei', 'PingFang SC', sans-serif">${glyphs}</svg>`;
  }
  // 字号「−」「+」：在服务器给的几档里往小 / 往大走一档（现在不在档上的走到最近的那档）
  function stepScale(scales, cur, dir) {
    const xs = (scales || [1]).slice().sort((a, b) => a - b);
    if (dir > 0) return xs.find(x => x > cur + 1e-6) ?? cur;
    return [...xs].reverse().find(x => x < cur - 1e-6) ?? cur;
  }
  // ---------- 字体列表 ----------
  let listP = null;
  function fonts(force) {
    if (force || !listP) listP = fetch('/api/cover/fonts').then(async r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.json(); }).catch(e => { listP = null; throw e; });
    return listP;
  }
  const textColor = () => { const c = (window.AsoulTheme && AsoulTheme.color('--text')) || ''; return HEX.test(c) ? c : '#333333'; };
  // 预览用的字：封面字第一行的前 8 个字（空的就写字体名）
  const sample = text => (String(text || '').split('/').map(s => s.trim()).filter(Boolean)[0] || '').slice(0, 8);
  const previewUrl = (key, text, color) => `/api/cover/fonts/preview?key=${encodeURIComponent(key)}&text=${encodeURIComponent(text || '')}&color=${encodeURIComponent(color || textColor())}`;
  // 收藏的字体（d.favs，fonts.favs）排在最上面、下面几组不重复列；没重启的老服务不给 favs，就不显示星星
  const STAR = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="m12 3 2.7 5.6 6.1.9-4.4 4.3 1 6.1L12 17.1l-5.4 2.8 1-6.1-4.4-4.3 6.1-.9z"/></svg>';
  function listHtml(d, cur, text) {
    const col = textColor(), s = sample(text), canFav = Array.isArray(d.favs), fav = new Set(canFav ? d.favs : []);
    const row = (f, tag) => {
      const on = fav.has(f.key), star = canFav && f.key ? `<button class="fp-star${on ? ' on' : ''}" data-fav="${esc(f.key)}" title="${on ? '取消收藏' : '收藏：排在最上面，常用的字体一下就找到'}" aria-label="${on ? '取消收藏' : '收藏'}「${esc(f.name)}」">${STAR}</button>` : '';
      return `<div class="fp-item"><button class="fp-row${(f.key || '') === (cur || '') ? ' on' : ''}" data-fk="${esc(f.key)}" title="${esc(f.name)}（${esc(f.file)}）">
        <img loading="lazy" src="${esc(previewUrl(f.key, s, col))}" alt="" onerror="this.remove()"><span class="fp-n">${esc(f.name)}${tag ? `<small>${tag}</small>` : ''}</span></button>${star}</div>`;
    };
    const byKey = new Map((d.fonts || []).map(f => [f.key, f])), favs = [...fav].map(k => byKey.get(k)).filter(Boolean);
    const rest = (d.fonts || []).filter(f => !fav.has(f.key)), mine = rest.filter(f => f.src === 'lib'), sys = rest.filter(f => f.src !== 'lib');
    return `<div class="fp-list">${favs.length ? `<div class="fp-h">收藏的</div>${favs.map(f => row(f)).join('')}` : ''}
        ${d.default ? `${favs.length ? '<div class="fp-h">默认</div>' : ''}${row(d.default, '默认')}` : ''}
        ${mine.length ? `<div class="fp-h">字体文件夹里放的</div>${mine.map(f => row(f)).join('')}` : ''}
        ${sys.length ? `<div class="fp-h">这台电脑装的</div>${sys.map(f => row(f)).join('')}` : ''}</div>
      <div class="fp-foot"><button class="xs ghost" data-fp="open" title="打开字体文件夹（${esc(d.dir || '')}）">打开字体文件夹</button>
        <button class="xs ghost" data-fp="refresh" title="字体文件夹里新放了字体、新装了字体">刷新</button></div>
      <div class="fp-note">${canFav ? '点字体右边的星星收藏，收藏的排在最上面（这台电脑上审核页面和编辑器共用）。' : ''}网上下载的字体（.ttf / .otf / .ttc）放进字体文件夹、点「刷新」就能选，不用安装；免费商用的也要看清授权</div>`;
  }
  // 绑定列表里的按钮：onPick(编号, 那一项)，onRender() 重画列表（刷新以后），toast 提示
  function bindList(root, { onPick, onRender, toast }) {
    root.querySelectorAll('[data-fk]').forEach(b => b.onclick = async () => {
      const d = await fonts(), key = b.dataset.fk;
      onPick(key, key ? (d.fonts || []).find(f => f.key === key) : d.default);
    });
    root.querySelectorAll('[data-fav]').forEach(b => b.onclick = async e => {
      e.stopPropagation();
      const key = b.dataset.fav, on = !b.classList.contains('on');
      b.disabled = true;
      try {
        const r = await fetch('/api/cover/fonts/fav', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key, on }) });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(typeof j.detail === 'string' ? j.detail : `HTTP ${r.status}`);
        (await fonts()).favs = j.favs;  // 记着的列表直接改，不用重新扫字体
        toast && toast(on ? '收藏了：排在字体列表最上面' : '不收藏了');
        onRender && onRender();
      } catch (err) { b.disabled = false; toast && toast('没收藏上：' + err.message); }
    });
    const open = root.querySelector('[data-fp="open"]');
    if (open) open.onclick = async () => {
      try {
        const r = await fetch('/api/cover/fonts/open', { method: 'POST' });
        const j = await r.json().catch(() => ({}));
        if (!r.ok) throw new Error(j.detail || `HTTP ${r.status}`);
        toast && toast(`打开了字体文件夹：${j.dir}（放进字体后点「刷新」）`);
      } catch (e) { toast && toast('打不开字体文件夹：' + e.message); }
    };
    const re = root.querySelector('[data-fp="refresh"]');
    if (re) re.onclick = async () => { re.disabled = true; try { await fonts(true); onRender && onRender(); } catch (e) { toast && toast('字体列表读不出来：' + e.message); re.disabled = false; } };
  }
  // 两个页面共用的样式（颜色只用主题变量）
  const css = `.fp-list { display: flex; flex-direction: column; gap: 2px; max-height: 300px; overflow-y: auto; background: inherit; }
    .fp-h { flex-shrink: 0; font-size: 11px; color: var(--dim); padding: 6px 4px 2px; position: sticky; top: 0; z-index: 1; background: inherit; }
    .fp-item { flex-shrink: 0; display: flex; align-items: center; gap: 2px; }
    .fp-item .fp-row { flex: 1; min-width: 0; }
    .fp-star { flex-shrink: 0; width: 26px; height: 26px; min-height: 0; padding: 0; border: 0; background: transparent; color: var(--dim); opacity: .45; border-radius: var(--r-sm, 6px); }
    .fp-item:hover .fp-star, .fp-star:focus-visible { opacity: 1; }
    .fp-star:hover { background: var(--hover); color: var(--text); }
    .fp-star.on { opacity: 1; color: var(--warn-text); }
    .fp-star.on svg { fill: currentColor; }
    .fp-star svg { width: 15px; height: 15px; display: block; margin: auto; }
    .fp-row { flex-shrink: 0; display: flex; flex-direction: column; align-items: flex-start; gap: 1px; padding: 4px 6px; min-height: 0; border: 1px solid transparent; background: transparent; text-align: left; border-radius: var(--r-sm, 6px); }
    .fp-row:hover { background: var(--hover); }
    .fp-row.on { background: var(--accent-soft); border-color: var(--accent-line); }
    .fp-row img { max-width: 100%; height: 26px; object-fit: contain; object-position: left; display: block; }
    .fp-n { font-size: 11px; color: var(--dim); line-height: 1.3; }
    .fp-n small { margin-left: 6px; color: var(--accent-text); font-size: 10px; }
    .fp-foot { display: flex; gap: 6px; padding-top: 6px; border-top: 1px solid var(--line); margin-top: 4px; }
    .fp-note { font-size: 11px; color: var(--dim); line-height: 1.5; padding-top: 4px; }
    .cs-pals { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 3px; }
    .cs-pals button { padding: 1px 0; min-height: 0; line-height: 0; border: 2px solid transparent; border-radius: var(--r-sm, 6px); background: repeating-conic-gradient(#3a3d44 0 25%, #575b63 0 50%) 0 0 / 10px 10px; }
    .cs-pals button:hover { border-color: var(--line3); }
    .cs-pals button.on { border-color: var(--accent); }
    .cs-pals svg { width: 100%; height: 24px; }`;
  function ensureCss() {
    if (document.getElementById('coverstyle-css')) return;
    const st = document.createElement('style'); st.id = 'coverstyle-css'; st.textContent = css; document.head.appendChild(st);
  }
  ensureCss();
  window.CoverStyle = { style, matches, chip, deepen, stepScale, fonts, listHtml, bindList, sample, previewUrl };
})();
