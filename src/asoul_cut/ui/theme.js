// 界面主题：studio 剪辑台（深色）/ clean 清爽（浅色）/ cheer 应援色（深紫）。
// 在 <head> 里同步加载（<script src="/ui/theme.js"></script>），页面画出来之前就设好主题，不会先白后黑地闪一下。
// 选的主题存在这台电脑浏览器的 localStorage（asoul.theme）。
(function () {
  const KEY = 'asoul.theme';
  const THEMES = [
    { id: 'studio', name: '剪辑台', desc: '深色', sw: ['#0e0f11', '#1d1f24', '#3d7bf0'] },
    { id: 'clean', name: '清爽', desc: '浅色', sw: ['#f3f4f6', '#ffffff', '#2156d9'] },
    { id: 'cheer', name: '应援色', desc: '深紫', sw: ['#15111b', '#271f31', '#f07aa6'] },
  ];
  const get = () => {
    try {
      const t = localStorage.getItem(KEY);
      return THEMES.some(x => x.id === t) ? t : 'studio';
    } catch (e) { return 'studio'; } // 无痕模式读不了 localStorage
  };
  const set = t => {
    document.documentElement.dataset.theme = t;
    try { localStorage.setItem(KEY, t); } catch (e) { /* 无痕模式：只在这一页生效 */ }
    document.dispatchEvent(new CustomEvent('asoul:theme', { detail: t })); // 画布（热度条、时间轴）要按新颜色重画
  };
  document.documentElement.dataset.theme = get();
  // 地址里带 ?theme=clean 就换成那个主题（截图、给别人看效果时用）
  const asked = new URLSearchParams(location.search).get('theme');
  if (asked && THEMES.some(x => x.id === asked)) set(asked);

  let box = null;
  // 点主题按钮弹出的小菜单，挨着按钮放
  function picker(anchor) {
    if (!box) {
      box = document.createElement('div');
      box.className = 'themepick';
      box.setAttribute('role', 'dialog');
      box.setAttribute('aria-label', '界面主题');
      document.body.appendChild(box);
      document.addEventListener('click', e => {
        if (box.classList.contains('show') && !box.contains(e.target) && !e.target.closest('[data-themepick]')) box.classList.remove('show');
      });
      document.addEventListener('keydown', e => { if (e.key === 'Escape') box.classList.remove('show'); });
    }
    const cur = get();
    box.innerHTML = '<div class="k">界面主题（只改这台电脑上的样子）</div>' + THEMES.map(t =>
      `<button data-t="${t.id}" class="${t.id === cur ? 'on' : ''}"><span class="sw">${t.sw.map(c => `<i style="background:${c}"></i>`).join('')}</span>` +
      `<span>${t.name}<span class="dim" style="font-size:12px;margin-left:6px">${t.desc}</span></span></button>`).join('');
    box.querySelectorAll('button').forEach(b => { b.onclick = () => { set(b.dataset.t); box.classList.remove('show'); }; });
    // 挨着按钮放：右边放得下放右边，否则和按钮右边对齐；按钮在屏幕上半部分往下弹，下半部分往上弹
    const r = anchor.getBoundingClientRect(), W = 250;
    box.style.left = `${r.right + 8 + W < innerWidth ? r.right + 8 : Math.max(8, r.right - W)}px`;
    if (r.top < innerHeight / 2) { box.style.top = `${r.bottom + 6}px`; box.style.bottom = 'auto'; }
    else { box.style.bottom = `${Math.max(12, innerHeight - r.bottom)}px`; box.style.top = 'auto'; }
    box.classList.toggle('show');
  }
  // 读当前主题的颜色（画布用）：AsoulTheme.color('--accent')
  const color = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  window.AsoulTheme = { get, set, picker, color, THEMES };
})();
