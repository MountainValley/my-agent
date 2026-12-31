// 仅宿主能看到投递和权限。按账号、浏览器显式开启，锁内抢占防止多标签页重复弹窗。
export function createNotifications(user, report) {
  const scope = 'scene:notifications:' + encodeURIComponent(user);
  const button = document.getElementById('notify-toggle');
  const testButton = document.getElementById('notify-test');
  const description = document.getElementById('notify-state');
  let unread = new Set();
  const active = new Map();

  function state() {
    try {
      if (!window.isSecureContext || !window.Notification || !navigator.locks ||
          !Notification.requestPermission) return 'unavailable';
      const enabled = localStorage.getItem(scope);
      if (Notification.permission !== 'granted') return Notification.permission;
      return enabled ? 'enabled' : 'disabled';
    } catch { return 'unavailable'; }
  }

  function render() {
    const current = state();
    const labels = {
      unavailable:'当前浏览器无法启用系统通知，仍可查看站内消息。',
      default:'尚未询问通知权限。开启后，本账号的新消息正文可能出现在系统通知中。',
      denied:'浏览器已拒绝通知，可在网站设置中调整。站内消息仍可用。',
      disabled:'网站已获允许，当前浏览器尚未为本账号开启通知。开启后新消息正文可能出现在系统通知中。',
      enabled:'仅此浏览器的当前账号。保持页面连接时通知新消息，关闭页面后仍可回来看站内消息。',
    };
    description.textContent = labels[current];
    button.textContent = current === 'enabled' ? '关闭浏览器通知' : '开启浏览器通知';
    button.disabled = current === 'unavailable' || current === 'denied';
    testButton.disabled = current !== 'enabled';
    if (current !== 'enabled') {
      for (const n of active.values()) n.close();
      active.clear();
    }
  }

  button.onclick = async () => {
    button.disabled = true;
    try {
      if (state() === 'enabled') localStorage.removeItem(scope);
      else {
        if (Notification.permission === 'default') await Notification.requestPermission();
        if (Notification.permission === 'granted') localStorage.setItem(scope, String(Date.now()));
      }
      render();
    } catch {
      render();
      description.textContent = '未能更新浏览器通知，站内消息仍可用。';
    }
  };

  let testing;
  function test() {
    const status = state();
    if (status !== 'enabled') return Promise.resolve(status);
    if (testing) return testing;
    testing = new Promise(resolve => {
      try {
        const n = new Notification('通知测试', {body:'这是一条测试通知。', tag:scope + ':test'});
        const timer = setTimeout(() => resolve('requested'), 2000);
        n.onshow = () => { clearTimeout(timer); resolve('shown'); };
        n.onerror = () => { clearTimeout(timer); resolve('failed'); };
      } catch { resolve('failed'); }
    }).finally(() => { testing = null; });
    return testing;
  }
  testButton.onclick = async () => {
    testButton.disabled = true;
    const result = await test();
    render();
    if (state() === 'enabled') description.textContent = {
      shown:'浏览器报告已展示测试通知。', requested:'已请求测试通知，尚未收到展示回执。',
      failed:'测试通知未能展示，请检查系统通知设置。',
    }[result] || description.textContent;
  };

  function send(entry) {
    if (state() !== 'enabled' || !unread.has(entry.id)) return;
    const since = Number(localStorage.getItem(scope));
    const due = Date.parse(entry.at);
    if (!Number.isFinite(due) || due < since || Date.now()-due > 60000) return;
    const key = scope + ':recent';
    const sent = JSON.parse(localStorage.getItem(key) || '[]').filter(item => item.until > Date.now());
    if (sent.some(item => item.id === entry.id)) return;
    // 先登记，再触发有副作用的浏览器调用。失败保留站内消息，不在重连时反复打扰。
    localStorage.setItem(key, JSON.stringify([...sent, {id:entry.id,until:due+60000}]));
    const receipt = status => report('notification',entry.id,status).catch(() => {});
    try {
      const n = new Notification(entry.kind === 'reminder' ? '提醒' : '新消息', {
        body:entry.text, tag:scope + ':' + entry.id,
      });
      active.set(entry.id,n);
      n.onshow = () => receipt('shown');
      n.onerror = () => { active.delete(entry.id); receipt('failed'); };
      n.onclose = () => active.delete(entry.id);
      n.onclick = () => { window.focus(); n.close(); };
      receipt('requested');
    } catch { receipt('failed'); }
  }

  function deliver(items) {
    unread = new Set(items.map(item => item.id));
    for (const [id,n] of active) {
      if (!unread.has(id)) { n.close(); active.delete(id); }
    }
    if (state() !== 'enabled') return;
    for (const item of items) {
      navigator.locks.request(scope, () => send(item)).catch(() => {});
    }
  }

  window.addEventListener('storage', e => { if (e.key === scope || !e.key) render(); });
  window.addEventListener('focus', render);
  render();
  return {state,render,deliver,test};
}
