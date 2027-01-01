// 切片工具各页面共用的左侧导航：审核片段 / 话题时间轴 / 处理录播 / 风格 / 运行状态 / 存储空间 / 设置，底下是常见问题、使用说明和主题切换。
// 页面里放 <nav class="rail" id="rail" data-page="review|timeline|styles|stickers|status|storage|setup|faq"></nav>，再在 <head> 里引 /ui/theme.js 和本文件。
// 「处理录播」「使用说明」是审核页面里的弹窗：链接到 /#prep、/#help，审核页面认这两个地址打开弹窗。
(function () {
  const P = {
    scissors: '<circle cx="6" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M20 4 8.12 15.88M14.47 14.48 20 20M8.12 8.12 12 12"/>',
    rows: '<path d="M3 5h8M14 5h7M3 12h4M10 12h11M3 19h11M17 19h4"/>',
    folder: '<path d="M2 9V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H20a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-1"/><path d="M2 13h10"/><path d="m9 16 3-3-3-3"/>',
    pulse: '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    sparkle: '<path d="M12 3l1.8 4.9L19 9.7l-5.2 1.8L12 16.4l-1.8-4.9L5 9.7l5.2-1.8z"/><path d="M18.5 15l.8 2.2 2.2.8-2.2.8-.8 2.2-.8-2.2-2.2-.8 2.2-.8z"/><path d="M5 16.5l.6 1.4 1.4.6-1.4.6L5 20.5l-.6-1.4-1.4-.6 1.4-.6z"/>',
    sliders: '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6"/>',
    help: '<circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><path d="M12 17h.01"/>',
    palette: '<path d="M12 2a10 10 0 0 0 0 20c1 0 1.7-.8 1.7-1.7 0-.4-.2-.8-.4-1.1-.3-.3-.5-.7-.5-1.1 0-.9.8-1.7 1.7-1.7h2a5.6 5.6 0 0 0 5.5-5.5C22 6 17.5 2 12 2z"/><circle cx="7.5" cy="11.5" r="1"/><circle cx="10.5" cy="7.5" r="1"/><circle cx="15.5" cy="7.5" r="1"/>',
    // 下面这些给页面里的按钮用：ico('play')
    play: '<path d="M7 4.5v15l13-7.5z" fill="currentColor" stroke="none"/>',
    pause: '<rect x="6" y="4.5" width="4" height="15" rx="1" fill="currentColor" stroke="none"/><rect x="14" y="4.5" width="4" height="15" rx="1" fill="currentColor" stroke="none"/>',
    top: '<path d="M5 4h14"/><path d="M12 20V9"/><path d="m7 13 5-5 5 5"/>',
    check: '<path d="M20 6 9 17l-5-5"/>',
    x: '<path d="M18 6 6 18M6 6l12 12"/>',
    refresh: '<path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/>',
    lock: '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-4.2-4.2"/>',
    keyboard: '<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01M18 10h.01M7 14h10"/>',
    chevron: '<path d="m6 9 6 6 6-6"/>',
    right: '<path d="m9 6 6 6-6 6"/>',
    left: '<path d="m15 6-6 6 6 6"/>',
    camera: '<path d="M14.5 4h-5L7.5 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3.5Z"/><circle cx="12" cy="13" r="3.5"/>',
    tv: '<rect x="2" y="7" width="20" height="14" rx="2"/><path d="m17 2-5 5-5-5"/>',
    pencil: '<path d="M12 20h9"/><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"/>',
    users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
    copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    open: '<path d="M2 9V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H20a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z"/>',
    power: '<path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.77.04"/>',
    upload: '<path d="M12 3v12"/><path d="m7 8 5-5 5 5"/><path d="M5 21h14"/>',
    film: '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M7 3v18M17 3v18M3 7.5h4M3 12h18M3 16.5h4M17 7.5h4M17 16.5h4"/>',
    merge: '<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>',
    yuan: '<path d="m6 3 6 8 6-8M12 11v10M7 12h10M7 16h10"/>',
    disk: '<path d="M22 12H2"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><path d="M6 16h.01M10 16h.01"/>',
    trash: '<path d="M3 6h18"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>',
    smile: '<circle cx="12" cy="12" r="9"/><path d="M8.5 14.5s1.3 1.8 3.5 1.8 3.5-1.8 3.5-1.8"/><path d="M9 9.5h.01M15 9.5h.01"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21"/>',
    type: '<path d="M4 7V5h16v2"/><path d="M12 5v14"/><path d="M9 19h6"/>',
    undo: '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
    redo: '<path d="m15 14 5-5-5-5"/><path d="M20 9H9.5a5.5 5.5 0 0 0 0 11H13"/>',
    eye: '<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>',
    eyeoff: '<path d="M3 3l18 18"/><path d="M10.6 5.1A10.6 10.6 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-2.6 3.4M6.6 6.6A17.4 17.4 0 0 0 2 12s3.6 7 10 7a9.7 9.7 0 0 0 5.4-1.6"/><path d="M9.9 9.9a3 3 0 0 0 4.2 4.2"/>',
    up: '<path d="m18 15-6-6-6 6"/>',
    down: '<path d="m6 9 6 6 6-6"/>',
    flip: '<path d="M12 3v18"/><path d="M8 7 3 12l5 5V7z"/><path d="M16 7l5 5-5 5V7z"/>',
    dup: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    wrench: '<path d="M14.7 6.3a4 4 0 0 0 5 5L22 13.6a7 7 0 0 1-9.3 2.4L6 22.7a2.1 2.1 0 0 1-3-3L9.7 13A7 7 0 0 1 12 3.7z"/>',
  };
  const ico = (name, size) => `<svg viewBox="0 0 24 24"${size ? ` width="${size}" height="${size}"` : ''} fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${P[name] || ''}</svg>`;
  window.ico = ico;

  const NAV = [
    ['review', '/', '审核片段', 'scissors', '审片段：剪辑、通过 / 驳回、起标题、出片'],
    ['timeline', '/timeline', '话题时间轴', 'rows', '边看回放边看 AI 分的话题，给分段打标记'],
    ['prep', '/#prep', '处理录播', 'folder', '处理一场已经录好的录播：转写 → 话题 → AI 挑片段；自己剪好的片段也在这导入，只出字幕和说话人'],
    ['styles', '/styles', '风格', 'sparkle', '选片和起标题的风格：纯良温和 / 搞笑幽默 / 凸显感情 / 吸睛引流，看完整提示词、复制了改'],
    ['stickers', '/stickers', '表情库', 'smile', '封面上贴的表情、emoji、图片：看已经导入的、批量导入、分组；成员名的组是「摞原话」封面自动贴的 Q 版表情'],
    ['watch', '/watch', '看直播', 'tv', '在这里看正在录的直播，能选最近录的文件往回看；单独一个窗口，点了才启动，关掉窗口就停'],
    ['status', '/status', '运行状态', 'pulse', '各个服务在不在跑、正在做的事、日志、模型调用费用、这台电脑的资源占用'],
    ['storage', '/storage', '存储空间', 'disk', '工作目录用了多少、每场直播占多少；清掉能重新生成的预览、成片、转写音频'],
    ['setup', '/setup', '设置', 'sliders', 'API key、录播姬、字幕、出片默认'],
  ];

  function render() {
    const el = document.getElementById('rail');
    if (!el) return;
    const page = el.dataset.page;
    // 在审核页面里只改 #，不整页刷新（不然正在看的那条片段就丢了）
    const local = href => (page === 'review' && href.startsWith('/#') ? href.slice(1) : href);
    el.setAttribute('aria-label', '主导航');
    el.innerHTML = '<a class="logo" href="/" title="切片工具">切</a>'
      + NAV.map(([id, href, label, icon, tip]) => `<a class="nav${id === page ? ' on' : ''}" href="${local(href)}" title="${tip}"${id === page ? ' aria-current="page"' : ''}>${ico(icon)}<span>${label}</span>${id === 'status' ? '<span class="badge" id="railBadge" hidden></span><span class="badge bad" id="railApi" hidden>!</span>' : ''}</a>`).join('')
      + '<div class="grow"></div>'
      + `<a class="nav${page === 'faq' ? ' on' : ''}" href="/faq" title="常见问题和修法：字幕和声音对不上、转写缺一段、弹幕越往后越晚、跟直播停了……"${page === 'faq' ? ' aria-current="page"' : ''}>${ico('wrench')}<span>常见问题</span></a>`
      + `<a class="nav" href="${local('/#help')}" title="每个页面是干什么的、怎么用">${ico('help')}<span>使用说明</span></a>`
      + `<button class="nav" data-themepick title="换界面配色：剪辑台 / 清爽 / 应援色">${ico('palette')}<span>主题</span></button>`
      + `<a class="nav" href="${page === 'status' ? '#quit' : '/status#quit'}" title="退出程序：先看还有什么在做（出片、处理录播、跟直播），可以等做完再退">${ico('power')}<span>退出</span></a>`;
    el.querySelector('[data-themepick]').onclick = e => window.AsoulTheme.picker(e.currentTarget);
  }

  // 「运行状态」上的数字：正在跑和排着队的任务（跟直播、处理录播、出片）
  async function badge() {
    try {
      const r = await fetch('/api/runtime');
      if (!r.ok) return;
      const d = await r.json();
      const b = document.getElementById('railBadge');
      if (!b) return;
      const n = d.active || 0;
      b.hidden = !n;
      b.textContent = n;
      b.parentElement.title = n ? `${n} 项在跑或排队，点开看进度和日志` : NAV.find(x => x[0] === 'status')[4];
      // 「运行状态」上的红点：火山 / 百炼没钱了或者调不通（outage），点进去看是哪家、哪些事停下了，充值后点「已充值，继续」
      const miss = (d.missed || []).length;  // 同一场之前录好、没处理的录播：等人确认补不补
      if (miss && !n) { b.hidden = false; b.textContent = '!'; }
      if (miss) b.parentElement.title = `${n ? `${n} 项在跑或排队；` : ''}同一场之前录好的 ${miss} 个文件还没处理，点开确认补不补`;
      const api = (d.alerts || {}).api || [], o = document.getElementById('railApi');
      const hb = (d.alerts || {}).health || {};  // 体检（health.py）：最近的录播有要处理的问题
      if (o) {
        o.hidden = !api.length && !hb.bad;
        if (api.length) b.parentElement.title = `API 出问题了：${api.join('；')}。点开看怎么办，弄好后点「继续」`;
        else if (hb.bad) b.parentElement.title = `最近的录播有 ${hb.bad} 个要处理的问题：点开看「可能出了什么问题」`;
      }
    } catch (e) { /* 服务停了：不显示 */ }
  }

  window.AsoulRail = { refresh: badge };  // 页面上改了会影响角标的东西后马上刷新

  // 直接播录播 FLV 用的 mpegts.js（话题时间轴、审核页面）：本机 assets/vendor/mpegts.js 优先（便携版带着），没有就挨个试 CDN；
  // 要播的时候才加载，只加载一次。播放器的公共设置在 MPEGTS_CFG：按 Range 跳转（录播姬写的关键帧索引），
  // 第一次请求也带 Range（正在录的文件一直在变长，不带的话服务器按打开时的长度发、读到后来写的会出错），只往前缓冲一分钟（别一下读几百 MB 硬盘）。
  // 不开 autoCleanupSourceBuffer：它在后台删旧缓冲时正好往回远跳，旧的那段更晚才删掉，mpegts 的卡住检测会把播放位置拽回旧的那段（卡住检测由 noStuckJump 摘掉）
  // 用 1.8.2：1.7.3 解析 HEVC 的 SPS 不给 profile，媒体信息一直「不完整」，跳转什么都不做、画面停住（H.265 的原片能从头播、一跳就卡死）。
  // 本机那份地址带上版本号、加载完核对版本：assets/vendor 里放的可能是旧版，浏览器缓存着的旧文件也要绕开
  const MPEGTS_VER = '1.8.2';
  const MPEGTS = [`/vendor/mpegts.js?v=${MPEGTS_VER}`, `https://cdn.jsdelivr.net/npm/mpegts.js@${MPEGTS_VER}/dist/mpegts.js`,
    `https://unpkg.com/mpegts.js@${MPEGTS_VER}/dist/mpegts.js`, `https://registry.npmmirror.com/mpegts.js/${MPEGTS_VER}/files/dist/mpegts.js`];
  let mpegtsP = null;
  window.loadMpegts = () => mpegtsP || (mpegtsP = (async () => {
    let stale = null;  // 本机那份版本不对：先去 CDN 拿对的，都拿不到再将就用它（H.264 的录播它也能播）
    for (const src of MPEGTS) {
      try {
        await new Promise((ok, bad) => { const s = document.createElement('script'); s.src = src; s.onload = ok; s.onerror = bad; document.head.appendChild(s); });
        if (window.mpegts && window.mpegts.version !== MPEGTS_VER) { stale ||= window.mpegts; delete window.mpegts; continue; }
        if (window.mpegts) return window.mpegts;
      } catch (e) { /* 换下一个 */ }
    }
    if (stale) { window.mpegts = stale; return stale; }
    throw new Error('加载不了播放器 mpegts.js：网络不通时把 mpegts.js 放到 assets/vendor/mpegts.js');
  })().catch(e => { mpegtsP = null; throw e; }));
  window.MPEGTS_CFG = { enableStashBuffer: false, seekType: 'range', rangeLoadZeroStart: true, lazyLoad: true,
    lazyLoadMaxDuration: 60, lazyLoadRecoverDuration: 20 };
  // 摘掉 mpegts 的「卡住了就跳到缓冲开头」（stalled / progress 时 currentTime 比 buffered.start(0) 早就跳过去）：往回远跳时旧的那段缓冲还没删掉，
  // 硬盘读得慢一点就被拽回旧的那段（审核页面「播放片段」从入点播、结果跑到好几分钟后；时间轴按 K 往回跳）。页面每次都是明确跳到某一秒，用不上它。
  // 在 attachMediaElement 之后、load() 之前调。1.7.3 挂在 mp.e 上；1.8 挪进了引擎的 StartupStallJumper，等 MediaSource 打开、真正 load 时才建，
  // 建的时候绑的是引擎实例上的 _onRequestDirectSeek（只有它和直播追延迟用，我们不开 isLive），所以先把实例上的换成空的
  window.noStuckJump = (mp, v) => {
    if (mp.e && mp.e.onvStalled) { v.removeEventListener('stalled', mp.e.onvStalled); v.removeEventListener('progress', mp.e.onvProgress); }
    const eng = mp._player_engine;
    if (eng && typeof eng._onRequestDirectSeek === 'function') eng._onRequestDirectSeek = () => {};
    const j = eng && eng._startup_stall_jumper;  // 已经建好了的（deferLoadAfterSourceOpen 关着时）
    if (j && j.e) { v.removeEventListener('stalled', j.e.onMediaStalled); v.removeEventListener('progress', j.e.onMediaProgress); }
  };

  // 播放器音量：审核页面每选一条片段都新建 <video>，浏览器默认 100%，每次打开都太响。
  // 这个浏览器里所有播放器（审核页面的预览 / 成片、话题时间轴）共用一个音量：没调过是 10%，在哪个播放器上调了，之后打开的都用这个，存 localStorage 的 asoul.volume。
  // 媒体事件不冒泡，但捕获阶段从 document 走得到，所以不用每次新建 <video> 都挂一遍。拖到 0、点静音不记：不然下一条一点声音都没有，看着像坏了。
  const VOL_KEY = 'asoul.volume';
  let volNow = 0.1;  // localStorage 用不了（无痕模式）时至少这个页面里记着
  const isPlayer = el => el instanceof HTMLMediaElement;
  document.addEventListener('loadstart', e => {
    if (!isPlayer(e.target)) return;
    try { const x = parseFloat(localStorage.getItem(VOL_KEY)); if (x > 0 && x <= 1) volNow = x; } catch (err) { /* 无痕模式 */ }
    e.target.volume = volNow;
  }, true);
  document.addEventListener('volumechange', e => {
    const v = e.target;
    if (!isPlayer(v) || v.muted || !(v.volume > 0)) return;
    volNow = v.volume;
    try { localStorage.setItem(VOL_KEY, String(v.volume)); } catch (err) { /* 无痕模式 */ }
  }, true);

  document.addEventListener('DOMContentLoaded', () => {
    render();
    badge(); setInterval(badge, 15000);
  });
})();
