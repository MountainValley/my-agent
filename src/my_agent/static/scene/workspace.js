// 仅在当前标签页为同一文档恢复工具草稿。
export function installWorkspace(send, saved) {
  const fields = new Map();
  function scan() {
    fields.clear();
    for (const node of document.querySelectorAll('[data-persist]')) {
      const key = node.dataset.persist.trim() || node.id;
      if (!key || fields.has(key)) continue;
      if (node.tagName === 'INPUT' && !['text','url','search'].includes(node.type)) continue;
      const hint = [key, node.placeholder, node.id, node.name, node.getAttribute('aria-label')].join(' ');
      if (/password|token|secret|密码|密钥/i.test(hint)) continue;
      if (node.matches('script, style') || (!('value' in node) && node.childElementCount)) continue;
      fields.set(key, node);
    }
  }
  scan();
  for (const [key,node] of fields) {
    const value = saved?.[key];
    if (typeof value !== 'string' || value.length > 65536) continue;
    if ('value' in node) node.value = value;
    else if (!node.childElementCount) node.textContent = value;
  }
  let last = JSON.stringify(saved || {});
  function capture() {
    const values = Object.create(null);
    for (const [key,node] of fields) {
      const value = 'value' in node ? node.value : node.textContent;
      if (node.isConnected && typeof value === 'string' && value.length <= 65536) values[key] = value;
    }
    const encoded = JSON.stringify(values);
    if (encoded === last || encoded.length > 131072) return;
    last = encoded;
    send({fields:values});
  }
  document.addEventListener('input',e => { if (e.isTrusted && fields.size) capture(); },true);
  document.addEventListener('click',e => { if (e.isTrusted && fields.size) setTimeout(capture,0); },true);
  capture();
  return () => { scan(); capture(); };
}
