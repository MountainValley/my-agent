// 浏览器测试只使用拦截的计划、场景与连接。
const assert = require('node:assert/strict');

module.exports = async function verifyAgenda(page) {
  const url = new URL('/scene?user_id=agenda_test', process.env.SCENE_URL || 'http://127.0.0.1:8000');
  const html = `
    <p data-answer></p><div id="target" data-landmark>before</div><span id="time"></span>
    <input data-persist="draft" id="draft">
    <script>
    scene.registerAction('chatOnly', () => { throw new Error('ordinary action'); });
    scene.on("reply", () => { document.body.dataset.replies = String(Number(document.body.dataset.replies || 0)+1); });
    scene.on("environment", data => document.getElementById("time").textContent = data.date);
    scene.on("world", data => document.getElementById("target").textContent = data.value);
    </script>`;
  // 旧地点通过对话安装的活动需在恢复时注册，不能在初始化时表演。
  const install = {op:'define',name:'install',retain:false,persist:true,code:`
    scene.registerActivity("demo", async (args,fx) => {
      document.body.dataset.result = scene.state.result = args.value;
      if (args.id === 2) document.querySelector('[data-persist]').remove();
      if (args.id === 3) document.getElementById('target').hidden = true;
      if (args.id === 4) {
        document.getElementById('target').textContent = 'unfinished';
        await fx.wait(7000);
      }
    }, "demo");
  `};
  const controls=[], receipts=[], errors=[], chatRequests=[], saves=[];
  await page.routeWebSocket('**/scene/ws', ws=>ws.onMessage(raw=>{
    chatRequests.push(JSON.parse(raw));
    ws.send(JSON.stringify({type:'done', incomplete:true, recorded:false, applied:false}));
    ws.close();
  }));
  page.on('pageerror', e => errors.push(e.message));
  await page.route('**/scene/state?*', route => {
    if (route.request().method() !== 'GET') saves.push(route.request().method());
    return route.fulfill({json:{
      revision:7, pages:[{id:'room',title:'demo',answer:'previous',scene:{html},changes:[install]}]
    }});
  });
  await page.route('**/scene/agenda?*', route => {
    if (route.request().method()==='POST') controls.push(route.request().postDataJSON());
    return route.fulfill({json:{enabled:true, plans:[], reminders:[
      {key:'one',kind:'decision',intent:'my reminder', trigger:{daily:'10:00'},at:'2026-12-24T10:00:00+08:00'}
    ]}});
  });
  let serial=0;
  await page.routeWebSocket('**/scene/events?*', socket => {
    const send = data => socket.send(JSON.stringify(data));
    socket.onMessage(async raw => {
      const info=JSON.parse(raw);
      if (info === null) return send({type:'settled'});
      if (info.activities) {
        const {revision,version,place,generation} = info;
        assert.equal(info.activities.demo,'demo');
        assert.doesNotMatch(info.summary,/chatOnly|可直接 call 的动作/);
        assert.equal(info.live_reply,true);
        assert.match(info.summary,serial === 0 ? /当前台词 previous/ : /当前台词 new line/);
        assert.equal(revision,7);
        assert.ok(info.objects.includes('target'));
        const id = ++serial;
        const action = {type:'execute',kind:'wake', id:String(id),revision,version,place,generation,
          answer:id === 1 ? 'new line' : 'discard',
          action:'demo',args:{value:'activity-'+id, id}};
        if (id === 5) await page.fill('#message','keep typing');
        send(action);
        if (id === 4) {
          await page.frameLocator('iframe').getByText('unfinished').waitFor();
          await page.fill('#message','interrupt');
          await page.fill('#message','');
        }
      } else if ('ok' in info) {
        receipts.push(info);
        send({type:'settled'});
        if (receipts.length === 5) send({type:'inbox',items:[
          {id:'note',kind:'reminder',at:'2026-12-24T09:30:00+08:00',text:'hello'}
        ]});
      } else {
        send({type:'sync',enabled:true,probe:serial<5,delay:1,
          environment:{date:'2026-12-24',datetime:'2026-12-24T09:30:00'},world:{value:'recovered'}});
      }
    });
  });
  await page.goto(url.href);
  const frame=page.frameLocator('iframe');
  await frame.locator('body[data-result="activity-1"]').waitFor();
  await page.waitForSelector('#delivery',{timeout:26000});
  assert.equal(await frame.locator('#draft').count(),1);
  assert.deepEqual(receipts.map(x=>x.ok),[true,false,false,false,false]);
  assert.equal(await frame.locator('#target').isVisible(),true);
  assert.equal(await frame.locator('body').evaluate(el=>el.ownerDocument.defaultView.scene.state.result),'activity-1');
  assert.equal(await page.inputValue('#message'),'keep typing');
  assert.equal(await frame.locator('#target').textContent(),'recovered');
  assert.equal(await frame.locator('#time').textContent(),'2026-12-24');
  assert.equal(await frame.locator('[data-answer]').textContent(),'new line');
  assert.equal(await frame.locator('body').getAttribute('data-replies'),'1');
  assert.deepEqual(chatRequests,[]);
  assert.deepEqual(saves,[]);
  assert.equal(await page.locator('iframe').count(),1);
  assert.equal(await frame.locator('body').getAttribute('data-result'),'activity-1');
  await page.click('#delivery button');
  await page.waitForSelector('#delivery',{state:'hidden'});
  await page.click('summary');
  await page.click('#toggle');
  assert.equal(await page.textContent('#text-view .transcript'),'new line');
  await page.click('summary');
  await page.click('#toggle');
  await page.click('summary');
  await page.click('#show-agenda');
  await page.getByText('my reminder').waitFor();
  await page.getByText(/到时由助手判断 · 每天/).waitFor();
  await page.getByRole('button',{name:'暂停', exact:true}).click();
  await page.getByRole('button',{name:'关闭', exact:true}).click();
  assert.deepEqual(controls.map(x=>x.op),['dismiss','pause']);
  assert.equal(await page.locator('#show-memory').count(),0);
  assert.equal(await page.getAttribute('#back-debug','href'),'/?user_id=agenda_test');
  await page.fill('#message', '继续聊聊');
  await page.press('#message','Enter');
  await page.waitForSelector('#composer[aria-busy=false]');
  assert.equal(chatRequests.length,1);
  assert.ok(!('previous' in chatRequests[0]));
  assert.equal(chatRequests[0].world.summary.split('new line').length,2);
  assert.deepEqual(errors,[]);
};
