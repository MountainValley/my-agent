// 只使用伪造的 Notification 与站内投递。不会弹出真实系统通知。
const assert = require('node:assert/strict');

module.exports = async function verifyNotifications(page) {
  const url = new URL('/scene?user_id=notify_test', process.env.SCENE_URL || 'http://127.0.0.1:8000');
  const reports = [], errors = [], submissions = [];
  let socket;
  page.on('pageerror', e => errors.push(e.message));
  await page.addInitScript(() => {
    window.shown = [];
    window.Notification = class {
      static permission = 'default';
      static async requestPermission() {
        if (!navigator.userActivation.isActive) throw new Error('缺少用户点击');
        return this.permission = 'granted';
      }
      constructor(title, data) {
        if (window.fail) throw new Error('无法展示');
        window.shown.push(data);
        queueMicrotask(() => this.onshow());
      }
      close() { this.onclose?.(); }
    };
  });
  await page.route('**/scene/state?*', route => route.fulfill({json:{
    revision:1,pages:[{id:'room',title:'demo',answer:'text',scene:{html:'<p data-answer></p>'}}]
  }}));
  await page.route('**/scene/agenda?*', route => {
    if (route.request().method() === 'POST') reports.push(route.request().postDataJSON());
    return route.fulfill({json:{enabled:true,plans:[],reminders:[]}});
  });
  await page.routeWebSocket('**/scene/ws', ws => ws.onMessage(raw => {
    submissions.push(JSON.parse(raw));
    ws.send(JSON.stringify({type:'done',incomplete:true}));
    ws.close();
  }));
  await page.routeWebSocket('**/scene/events?*', ws => {
    socket = ws;
    ws.onMessage(() => ws.send(JSON.stringify({type:'sync'})));
  });
  const open = async () => {
    await page.goto(url.href);
    await page.waitForSelector('#composer[aria-busy=false]');
    await page.click('summary');
    await page.click('#show-agenda');
    await page.getByText('助手的计划').waitFor();
  };
  const item = id => ({id,kind:'reminder',text:'测试通知'+id,at:new Date().toISOString()});
  const deliver = async entry => {
    socket.send(JSON.stringify({type:'inbox',items:[entry]}));
    await page.locator('#delivery span').getByText(entry.text,{exact:true}).waitFor();
  };
  await open();
  await page.getByText(/尚未询问/).waitFor();
  await deliver(item('off'));
  assert.deepEqual(await page.evaluate(() => shown),[]);
  await page.click('#notify-toggle');
  await page.getByText('关闭浏览器通知').waitFor();
  const first = item('first');
  await deliver(first);
  await page.waitForFunction(() => shown.length === 1);
  await deliver(first);
  await deliver({...item('late'),at:'2020-01-01T12:00:00Z'});
  await page.getByRole('button',{name:'关闭',exact:true}).click();
  await page.fill('#message','你好');
  await page.press('#message','Enter');
  await page.waitForSelector('#composer[aria-busy=false]');
  assert.equal(submissions[0].notifications,'enabled');
  assert.equal((await page.evaluate(() => shown)).length,1);
  assert.ok(reports.some(r=>r.op==='shown' && r.key==='first'));
  await open();
  await page.evaluate(() => { Notification.permission='granted'; });
  await deliver(first);
  await page.evaluate(() => { window.fail=true; });
  const failed = page.waitForRequest(r => r.postData()?.includes('"failed"'));
  await deliver(item('error'));
  await failed;
  assert.equal((await page.evaluate(() => shown)).length,0);
  assert.ok(await page.isVisible('#delivery'));
  await page.evaluate(() => { Notification.permission='denied'; window.dispatchEvent(new Event('focus')); });
  await page.getByText(/浏览器已拒绝/).waitFor();
  assert.equal(await page.isDisabled('#notify-toggle'),true);
  assert.deepEqual(errors,[]);
};
