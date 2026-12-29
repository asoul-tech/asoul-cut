// 表情库的数据整理：表情库页面 /stickers 和封面编辑器的「表情库里的」共用。
// /api/stickers 给的 groups（一个子文件夹一组）排好顺序：成员名的组在前（按设置里成员的先后），别的在后；每张图带上图层用的 src、显示的名字、缩略图版本号。
// 组：{name, label, member: 是不是成员名的组, cover, coverV, files: [{src, path, label, w, h, v, …}]}
(() => {
  const enc = p => String(p).split('/').map(encodeURIComponent).join('/');
  // emoji 组里的文件名是码点（u1f602.png、u1f469-200d-1f4bb.png）：显示成 emoji 本身
  const label = f => {
    const m = /^u([0-9a-f]+(?:-[0-9a-f]+)*)(?:_\d+)?\.png$/i.exec(f.name);
    try { return m ? String.fromCodePoint(...m[1].split('-').map(h => parseInt(h, 16))) : f.name.replace(/\.[a-z]+$/i, ''); } catch (e) { return f.name; }
  };
  // 图层的 src（lib:组/文件）→ 图片地址；w = 缩略图宽，v = 改过就换的版本号（图会改名、替换）
  function url(src, w, v) {
    src = String(src || '');
    const q = [w ? `w=${w}` : '', v ? `v=${v}` : ''].filter(Boolean).join('&');
    return src.startsWith('lib:') ? `/api/stickers/img/${enc(src.slice(4))}${q ? '?' + q : ''}` : '';
  }
  function build(d) {
    const members = d.members || [];
    const all = (d.groups || []).map(g => {
      const files = g.files.map(f => ({ ...f, src: 'lib:' + f.path, label: label(f), v: Math.round(f.mtime || 0) }));
      return { name: g.name, label: g.name || '（不在组里）', member: members.includes(g.name), cover: files[0]?.src || '', coverV: files[0]?.v || 0, files };
    });
    const groups = [...members.map(m => all.find(g => g.name === m)).filter(Boolean), ...all.filter(g => !g.member)];
    return { groups, members, colors: d.colors || {} };
  }
  window.StickerLib = { label, url, build };
})();
