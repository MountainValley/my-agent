import {createNotifications} from './notifications.js';

// 只有外壳能与调度器通信。沙箱只收到环境、当前地点状态和已注册活动。
export function connectAgenda(user, getFrame, places, available, warn, onReply) {
  const base = '/scene/agenda?user_id=' + encodeURIComponent(user);
  const $ = id => document.getElementById(id);
  const dialog = $('agenda');
  const notifications = createNotifications(user, control);
  let socket, timer, generation = 0, pending = false, pageHidden = false, failures = 0;
  let observed, active, lastSync, dueSoon = false, quietUntil = 0;

  async function control(group, key, op) {
    const response = await fetch(base, {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({group,key,op}), signal:AbortSignal.timeout(4000),
    });
    if (!response.ok) throw new Error('任务已变更，请重新查看');
    if (group !== 'notification') poke();
  }

  function button(label, handler) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.onclick = async () => {
      button.disabled = true;
      try { await handler(); }
      catch { warn('暂时无法更新，请稍后重试'); }
      finally { button.disabled = false; }
    };
    return button;
  }

  function line(parent, tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    parent.append(node);
    return node;
  }

  function inbox(items) {
    notifications.deliver(items);
    const box = $('delivery');
    box.replaceChildren();
    const entry = items[0];
    box.hidden = !entry;
    if (!entry) return;
    const time = entry.at.slice(5,16).replace('T',' ');
    const label = entry.kind === 'reminder' ? '提醒 · ' : '';
    line(box, 'small', label + time);
    line(box,'span',entry.text);
    const dismiss = button(items.length > 1 ? '下一条' : '知道了', async () => {
      await control('inbox', entry.id, 'dismiss');
      if (dismiss.isConnected) inbox(items.slice(1));
    });
    box.append(dismiss);
  }

  async function refresh() {
    const response = await fetch(base,{cache:'no-store',signal:AbortSignal.timeout(4000)});
    if (!response.ok) throw new Error();
    const data = await response.json();
    const content = $('schedule-list');
    content.replaceChildren();
    const update = (group,key,op) => async () => {
      await control(group,key,op);
      await refresh();
    };
    for (const group of ['reminders','plans']) {
      const mine = group === 'reminders';
      const title = line(content,'h3',mine ? '我的定时任务' : '助手的计划');
      if (!mine) title.append(button(data.enabled ? '暂停自主活动' : '恢复自主活动',
        update(group,'all',data.enabled ? 'disable' : 'enable')));
      if (!data[group].length) line(content,'p',mine ? '可以在聊天中告诉我想定时安排的事。' : '暂时没有安排。');
      for (const task of data[group]) {
        const row = line(content,'section','');
        line(row,'span',task.intent);
        const t = task.trigger;
        const repeat = t.daily ? (t.weekdays?.length ? '每周 ' + t.weekdays.join('、') : '每天') :
          t.every_seconds ? '每 ' + t.every_seconds + ' 秒' : '';
        const time = task.at?.slice(0,16).replace('T',' ') || t.event;
        const kind = task.kind === 'decision' ? '到时由助手判断' : mine ? '固定提醒' : '';
        const paused = task.paused || (task.kind === 'decision' && !data.enabled);
        line(row,'small',[paused ? '已暂停' : '',kind,repeat,time].filter(Boolean).join(' · '));
        row.append(button(task.paused ? '恢复' : '暂停',update(group, task.key, task.paused ? 'resume' : 'pause')),
          button('取消',update(group, task.key,'cancel')));
      }
    }
  }
  async function showSettings() {
    $('options').open = false;
    dialog.showModal();
    notifications.render();
    $('schedule-list').textContent = '正在读取…';
    try { await refresh(); } catch { $('schedule-list').textContent = '暂时无法读取，请稍后再试。'; }
  }
  $('show-agenda').onclick = showSettings;
  async function host(action) {
    if (!['settings','test_notification'].includes(action)) throw new Error('未知宿主操作');
    if (action === 'test_notification' && notifications.state() === 'enabled') {
      const status = await notifications.test();
      return {ok:status === 'shown' || status === 'requested', status};
    }
    await showSettings();
    return {ok:dialog.open, opened:dialog.open, status:notifications.state()};
  }
  dialog.onclose = () => poke();

  function schedule(ms) {
    clearTimeout(timer);
    if (!document.hidden && !pageHidden) timer = setTimeout(poll, ms);
  }

  function current() {
    const frame = getFrame();
    if (!frame || !places.revision || !places.current || document.hidden || pageHidden || !available()) return null;
    return {place:places.current.id, revision:places.revision, version:frame.version, generation};
  }
  const matches = (a,b) => a && b && ['place','revision','version','generation'].every(k => a[k] === b[k]);

  function idle() {
    return !dialog.open && !$('options').open && !$('message').value &&
      $('dictate').getAttribute('aria-pressed') !== 'true' && Date.now() >= quietUntil;
  }

  function interrupt() {
    generation++;
    quietUntil = Date.now() + 2500;
    if (active) getFrame()?.event('interrupt', true);
  }

  function poke() {
    if (pending) dueSoon = true;
    else schedule(80);
  }

  function poll() {
    if (pending || document.hidden) return;
    if (!socket || socket.readyState === WebSocket.CLOSED) return open();
    if (socket.readyState !== WebSocket.OPEN) return;
    observed = current();
    if (!observed) return schedule(3000);
    pending = true;
    socket.send(JSON.stringify({place:observed.place, revision:observed.revision}));
    timer = setTimeout(() => socket.close(), 44000);
  }

  async function handle(ws, msg) {
    const send = obj => { if (ws.readyState === WebSocket.OPEN && ws === socket) ws.send(JSON.stringify(obj)); };
    if (msg.type === 'inbox') return inbox(msg.items);
    if (msg.type === 'sync') {
      const here = matches(observed,current());
      if (here && msg.environment && idle()) {
        const frame = getFrame();
        const env = msg.environment;
        const stamp = JSON.stringify({...env,datetime:env.datetime.slice(0,16)});
        if (msg.enabled && (lastSync?.frame !== frame || lastSync.stamp !== stamp)) {
          frame.event('environment', env);
        }
        const state = JSON.stringify(msg.world);
        if (lastSync?.frame !== frame || lastSync.state !== state) frame.event('world', msg.world);
        lastSync = {frame, state, stamp:msg.enabled ? stamp : null};
      }
      if (msg.probe) {
        if (here && idle()) {
          const report = await getFrame().request('observe');
          if (report.ok && idle() && matches(observed,current())) {
            return send({...observed, live_reply:true, summary:report.summary,
              objects:report.objects, activities:report.activities});
          }
        }
        return send(null);
      }
    }
    if (msg.type === 'execute') {
      let ok = false;
      if (matches(msg,current()) && idle()) {
        const frame = getFrame();
        active = true;
        try {
          const result = await frame.request('activity', msg);
          ok = result.ok && matches(msg,current()) && idle();
          if (ok && msg.answer) onReply(msg.answer);
          if (msg.kind === 'state') lastSync = null;
        } finally { active = false; }
      }
      send({id:msg.id, ok:!!ok, ...observed});
      return;
    }
    pending = false;
    const wait = quietUntil-Date.now();
    schedule(dueSoon ? 100 : wait>0 ? wait+100 : msg.type === 'settled' ? 4000 : Math.max(1000, (msg.delay || 20)*1000));
    dueSoon = false;
  }

  function open() {
    if (pageHidden || (socket && socket.readyState < WebSocket.CLOSING)) return;
    const url = new URL(base.replace('/agenda?', '/events?'), location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = socket = new WebSocket(url);
    ws.onopen = () => { failures=0; poke(); };
    ws.onmessage = event => {
      if (ws === socket) handle(ws,JSON.parse(event.data)).catch(() => ws.close());
    };
    ws.onclose = () => {
      if (ws !== socket) return;
      pending = false;
      interrupt();
      schedule(Math.min(60000, 1000 * 2**Math.min(6,failures++)));
    };
  }
  document.addEventListener('visibilitychange', () => {
    interrupt();
    if (!document.hidden) poke();
  });
  window.addEventListener('pagehide', () => { pageHidden=true; interrupt(); socket?.close(); clearTimeout(timer); });
  window.addEventListener('pageshow', () => { pageHidden=false; poke(); });
  open();
  return {interrupt,poke,host,notificationState:notifications.state};
}
