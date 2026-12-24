// 在已启动的本地服务上运行。拦截全部会话连接，不使用模型及用户记忆。
const {chromium} = require('playwright');
const assert = require('node:assert/strict');

async function verify(page) {
  const url = new URL('/scene?user_id=browser_test', process.env.SCENE_URL || 'http://127.0.0.1:8000');
  const opening = `
    <title>窗边的书房</title>
    <div id="window-view" data-landmark>窗户</div>
    <div id="desk">桌子<button id="book" onclick="this.textContent='书本翻到第八页'">书本</button></div>
    <button data-draft="碰一下">点我</button><p data-answer></p>
    <div id="actor" style="transform:translateX(37px)">hello</div>
    <script>
      scene.registerObject("friend", document.querySelector("#actor"));
      scene.registerAction("wave", () => { scene.state.waved = true; });
      scene.on("typing", v => document.body.dataset.typing = v);
      scene.on("thinking", v => { if (v) scene.state.thinking = true; });
    </script>`;
  let messages = [{scene: {html: opening}, answer: '初次见面'}];
  const receipts = [], requests = [];
  let archive = {revision:0, pages:[]};
  const savedRequests = [];
  await page.route('**/scene/state*', async route => {
    const req = route.request();
    if (req.method() === 'GET') return route.fulfill({json:archive});
    const data = req.postDataJSON();
    savedRequests.push(data);
    if (data.revision !== archive.revision) return route.fulfill({status:409});
    archive = {revision:archive.revision + 1, pages:data.pages};
    await route.fulfill({json:{revision:archive.revision}});
  });
  let releaseOpening;
  const openingReady = new Promise(resolve => { releaseOpening = resolve; });
  let id = 0;
  await page.routeWebSocket('**/scene/ws', socket => {
    let version;
    socket.onMessage(async raw => {
      const data = JSON.parse(raw);
      if (data.user_id) {
        requests.push(data);
        version = data.world?.version || null;
        if (requests.length === 1) await openingReady;
      } else receipts.push(data);
      const next = messages.shift();
      if (next?.incomplete) {
        socket.send(JSON.stringify({type:'done', answer:'未完成', applied:false, incomplete:true}));
        socket.close();
      } else if (next) {
        const type = next.kind ? 'inspect' : 'apply';
        socket.send(JSON.stringify({type, payload: next, id: String(++id), version}));
      } else {
        socket.send(JSON.stringify({type: 'done', answer: '完成', applied: data.ok}));
        socket.close();
      }
    });
  });

  const idle = () => page.waitForSelector('#composer[aria-busy=false]');
  const send = async (...steps) => {
    messages = [...steps];
    await page.fill('#message', '试试');
    await page.press('#message', 'Enter');
    await idle();
    assert.equal(messages.length, 0);
    return receipts.slice(-steps.length);
  };
  const ops = (...ops) => ({answer: '完成', scene: {ops}});
  await page.goto(url.href);
  await page.waitForSelector('#arrival svg');
  assert.ok(await page.locator('#message').isEditable());
  releaseOpening();
  await idle();
  assert.equal(await page.locator('#arrival').isVisible(),false);
  const frame = await page.locator('iframe').elementHandle();
  const world = await frame.contentFrame();
  assert.equal(await world.textContent('[data-answer]'), '初次见面');
  assert.equal(await frame.getAttribute('sandbox'), 'allow-scripts');
  assert.equal(await world.evaluate(() => window.origin), 'null');
  const policy = await world.locator('meta[http-equiv="Content-Security-Policy"]').getAttribute('content');
  assert.match(policy, /img-src data: blob:;/);
  assert.match(policy, /media-src data: blob:;/);
  await world.click('[data-draft]');
  await page.waitForFunction(() => document.querySelector('#message').value === '碰一下');
  await world.waitForSelector('body[data-typing=true]');

  const [inspect, apply] = await send(
    {kind: 'object', target: 'friend'},
    ops(
      {op: 'call', name: 'wave'},
      {op: 'create', target: 'friend', name: 'prop', html: '<span>帽子</span>'},
      {op: 'replace', target: 'prop', html: '<b>新帽子</b>'},
      {op: 'update', target: 'prop', attrs: {title: '彩色'}, style: {color: 'red'}},
      {op: 'define', name: 'jump', code: `
        scene.state.n = (scene.state.n || 0) + 1;
        fx.layer('light', ctx => ctx.fillRect(0, 0, 10, 10));
        await fx.animate('friend', [{transform:'translateY(-5px)'},{transform:'translateY(0)'}], 60);
      `}
    )
  );
  assert.ok(inspect.ok, inspect.error);
  assert.match(inspect.source, /id="actor"/);
  assert.ok(apply.ok, apply.error);
  assert.equal(await world.textContent('#actor b[title=彩色]'), '新帽子');
  assert.equal(await world.locator('canvas').count(), 1);
  assert.ok(await world.evaluate(() => {
    const a = scene.addLayer('second', () => {});
    let limited = false;
    try { scene.addLayer('third', () => {}); } catch { limited = true; }
    a.remove();
    return limited && a.width*a.height <= 1500000;
  }));
  assert.equal(await world.evaluate(() => scene.getObject('friend').style.transform), 'translateX(37px)');
  const [source, replay] = await send({kind: 'action', target: 'jump'}, ops({op: 'call', name: 'jump'}));
  assert.match(source.source, /fx.animate/);
  assert.ok(replay.ok);
  assert.equal(await world.evaluate(() => scene.state.n), 2);
  assert.match(requests.at(-1).world.summary, /"waved":true/);
  assert.match(requests.at(-1).world.summary, /"thinking":true/);
  assert.match(requests.at(-1).world.summary, /jump/);
  assert.doesNotMatch(requests.at(-1).world.summary, /fx.animate/);

  const [bad, repair] = await send(
    ops({op: 'remove', target: 'prop'}, {op: 'define', name: 'bad', code: "throw Error('oops')"}),
    ops({op: 'update', target: 'friend', text: '还在'})
  );
  assert.equal(bad.completed, 1);
  assert.match(bad.error, /oops/);
  assert.equal(bad.rolledBack, true);
  assert.match(bad.summary, /prop:/);
  assert.doesNotMatch(bad.summary, /bad:/);
  assert.ok(repair.ok);
  assert.equal(await world.locator('canvas').count(), 0);
  const [failedPage, keep] = await send(
    {answer: '不会显示', scene: {html: '<script>throw Error("broken")</script>'}},
    ops()
  );
  assert.equal(failedPage.ok, false);
  assert.ok(keep.ok);
  assert.equal(await world.textContent('#actor'), '还在');
  const [broken, recovered] = await send(
    ops({op:'define',name:'break',code:`
      scene.state.broken = true;
      document.body.append(document.createElement('aside'));
      scene.on('reply', () => {throw Error('cannot render')});
    `}), ops()
  );
  assert.equal(broken.ok, false);
  assert.equal(recovered.ok, true);
  assert.equal(await world.locator('aside').count(), 0);
  assert.equal(await world.evaluate(() => scene.state.broken), undefined);
  assert.equal(await frame.evaluate(el => el.isConnected), true);
  assert.equal(new Set(requests.slice(1).map(r => r.world.version)).size, 1);
  const visible = () => page.frameLocator('iframe:visible');
  const shore = {answer:'有海风', scene:{html:'<title>海边</title><main id="sea">浪花</main><p data-answer></p>'}};
  await world.click('#book');
  await send(shore);
  assert.equal(await visible().locator('#sea').textContent(),'浪花');
  const room = requests.at(-1).world.current;
  assert.equal(room.title, '窗边的书房');
  assert.match(room.objects, /desk/);
  const [rejected] = await send({answer:'不应切换',scene:{return_to:'unknown'}});
  assert.equal(rejected.ok,false);
  assert.equal(await visible().locator('#sea').textContent(),'浪花');
  assert.equal(requests.at(-1).world.history[0].id, room.id);
  const [back] = await send({answer:'窗边坐会儿吧。',scene:{return_to:room.id}});
  assert.equal(back.restored, room.id);
  assert.equal(await frame.evaluate(el => el.isConnected && !el.hidden), true);
  assert.equal(await world.textContent('#book'), '书本翻到第八页');
  assert.equal(await world.textContent('[data-answer]'),'窗边坐会儿吧。');
  assert.equal(await world.evaluate(() => scene.state.n),2);
  assert.equal(await world.locator('#window-view, #desk, #actor, #book').count(),4);
  assert.equal(await page.locator('iframe').count(),1);
  await send(shore);
  assert.deepEqual(requests.at(-1).world.history, []);
  // 旧页面中的自定义脚本在离开后误删了窗户。恢复时应回退到原文档。
  await world.evaluate(() => document.querySelector('#window-view').remove());
  const [reloaded] = await send({answer:'回到书房',scene:{return_to:room.id}});
  assert.equal(reloaded.restored, room.id);
  assert.equal(await frame.evaluate(el => el.isConnected), false);
  assert.equal(await visible().locator('#window-view').textContent(),'窗户');
  await send(shore);
  await send({answer:'天黑了',scene:{html:'<main id="pier">码头</main>'}});
  assert.equal(await page.locator('iframe').count(),2);
  await page.locator('#options summary').click();
  await page.locator('#home').click();
  await idle();
  assert.equal(await visible().locator('#window-view, #desk, #actor, #book').count(),4);
  const secondRoom = await page.locator('iframe:visible').elementHandle();
  await page.setViewportSize({width:390, height:620});
  await send({answer:'画一画',scene:{html:`
    <canvas id="sketch" data-drawing style="position:fixed;inset:0"></canvas>
    <div data-actor id="avatar" style="position:fixed;left:95%;bottom:0;width:95px;height:84px">朋友</div>
    <p style="position:fixed;top:0;left:10px" data-answer></p>
    <script>
      const pad = document.querySelector('canvas');
      pad.width=innerWidth; pad.height=innerHeight;
      const brush=pad.getContext('2d');
      pad.onpointerdown=e=>{brush.fillRect(e.offsetX-26,e.offsetY-26,52,52)};
    </script>`}});
  assert.equal(await secondRoom.evaluate(el => el.hidden), true);
  const drawing = await (await page.locator('iframe:visible').elementHandle()).contentFrame();
  assert.deepEqual(await drawing.evaluate(() => [sketch.width,sketch.height]), [390,620]);
  const inside = () => drawing.evaluate(() => {
    const box = avatar.getBoundingClientRect(), b = scene.bounds;
    return box.left >= b.left-1 && box.right <= b.right+1 && box.top >= b.top-1 && box.bottom <= b.bottom+1;
  });
  assert.ok(await inside());
  await drawing.evaluate(() => {
    scene.registerAction('testJump', (_, fx) => fx.animate('avatar', [
      {transform:'translateY(0)',opacity:1},
      {transform:'translateY(-900px)',opacity:.9},
      {transform:'translateY(0)',opacity:1},
    ], 800));
    scene.perform('testJump');
    for (const a of avatar.getAnimations()) {
      if (a.effect.getTiming().duration === 800) {
        a.pause();
        a.currentTime = 400;
      }
    }
  });
  assert.ok(await inside(), '带透明度的跳跃动画在最高点仍应可见');
  await drawing.evaluate(() => avatar.getAnimations().filter(a => a.effect.getTiming().duration === 800).forEach(a => a.finish()));
  await page.mouse.click(145,157);
  const [look] = await send({kind:'drawing'}, ops());
  assert.match(requests.at(-1).world.summary, /即时像素缩略图/);
  assert.match(look.source, /#{3,}/);
  await drawing.evaluate(() => sketch.getContext('2d').clearRect(0,0,390,620));
  const [empty] = await send({kind:'drawing'}, ops());
  assert.match(empty.source, /看不到笔迹/);
  assert.doesNotMatch(empty.source, /指针轨迹/);
  // 运行时没有预先为组件分配名字。调用失败后，模型可以现场定义并复用动作。
  const action = 'paint-' + Date.now();
  const [unknown] = await send(ops({op:'call', name:action}));
  const [blank, created] = await send(
    ops({op:'create',html:'<canvas id="unfinished" data-require-content></canvas>'}),
    ops(
      {op:'create',html:'<details open style="position:relative;z-index:1"><summary>预览</summary><canvas id="preview" data-require-content width="90" height="60"></canvas></details>'},
      {op:'define',name:action,args:{x:8},persist:true,code:`
        const ctx = scene.getObject('preview').getContext('2d');
        ctx.clearRect(0,0,90,60);
        ctx.fillRect(args.x,10,20,30);
      `}
    )
  );
  assert.match(unknown.error, /未注册动作/);
  assert.match(blank.error, /画布空白/);
  assert.equal(await drawing.locator('#unfinished').count(),0);
  assert.ok(created.ok, created.error);
  const alpha = x => drawing.locator('#preview').evaluate((el,x) =>
    el.getContext('2d').getImageData(x,15,1,1).data[3], x);
  assert.equal(await alpha(12),255);
  const [redraw] = await send(ops({op:'call',name:action,args:{x:50},persist:true}));
  assert.ok(redraw.ok, redraw.error);
  assert.ok(requests.at(-1).world.summary.includes(action));
  assert.equal(await alpha(12),0);
  assert.equal(await alpha(54),255);
  await drawing.locator('summary').click();
  assert.equal(await drawing.locator('#preview').isVisible(),false);
  await drawing.locator('summary').click();
  assert.ok(await drawing.locator('#preview').isVisible());
  await page.setViewportSize({width:360,height:340});
  await drawing.waitForFunction(() => innerHeight === 340 && avatar.getBoundingClientRect().bottom <= scene.bounds.bottom+1);
  assert.ok(await inside());
  const callsBeforeRefresh = requests.length;
  await page.reload();
  await idle();
  assert.equal(requests.length, callsBeforeRefresh);
  assert.equal(await page.frameLocator('iframe').locator('#avatar').textContent(),'朋友');
  assert.equal(await visible().locator('#preview').evaluate(el =>
    el.getContext('2d').getImageData(54,15,1,1).data[3]),255);
  assert.equal(await visible().locator('#unfinished').count(),0);
  await page.locator('#options summary').click();
  await page.locator('#back').click();
  await idle();
  assert.equal(requests.length, callsBeforeRefresh);
  assert.equal(await visible().locator('#window-view, #desk, #actor, #book').count(),4);
  assert.equal(await visible().locator('#actor').textContent(),'还在');
  assert.equal(await visible().locator('#actor b').count(),0);
  assert.equal(await visible().locator('#actor').evaluate(() => scene.state.n),undefined);
  const [restoredAction] = await send(ops({op:'call',name:'jump'}));
  assert.equal(restoredAction.ok,true);
  assert.equal(await page.locator('#message').isEnabled(), true);

  // 工作台工具草稿随同一文档恢复，保持在当前标签页。
  await page.setViewportSize({width:1240,height:700});
  await send({answer:'这是你的工作台',scene:{html:`
    <style>body{display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px;padding:24px}
    section{height:400px;border:1px solid #863}textarea{width:90%}</style>
    <section>JSON 整理<textarea id="json" data-persist="document"></textarea><button id="format" onclick="json.value=JSON.stringify(JSON.parse(json.value),null,2)">格式化</button></section>
    <section>UUID v4<code id="uuid" data-persist="result"></code><textarea id="temporary"></textarea></section>
    <section>URL 编码<textarea data-persist="url" id="query"></textarea></section>
    <script>uuid.textContent=crypto.randomUUID()</script>`}});
  await visible().locator('#json').fill('{"test":true}');
  await visible().locator('#format').click();
  const json = await visible().locator('#json').inputValue();
  const uuid = await visible().locator('#uuid').textContent();
  await visible().locator('#temporary').fill('不应被自动保存');
  await visible().locator('#query').fill('文件.pdf');
  await page.waitForFunction(() => sessionStorage.getItem('scene:places:v3:browser_test').includes('文件.pdf'));
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#json').inputValue(),json);
  assert.equal(await visible().locator('#uuid').textContent(),uuid);
  assert.equal(await visible().locator('#temporary').inputValue(),'');
  assert.equal(await visible().locator('#query').inputValue(),'文件.pdf');
  assert.ok(!JSON.stringify(requests).includes('文件.pdf'));

  // 未收到最终提交时保留现场与输入，手动重试继续使用最后有效的回答。
  await visible().locator('#temporary').fill('保留在页面中');
  await send({incomplete:true});
  const failed = requests.at(-1);
  assert.equal(await visible().locator('#temporary').inputValue(),'保留在页面中');
  assert.equal(await page.inputValue('#message'),'试试');
  assert.equal(await page.textContent('#status button'),'重试');
  messages = [ops()];
  await page.locator('#status button').click();
  await idle();
  assert.equal(messages.length,0);
  assert.equal(requests.at(-1).message,failed.message);
  assert.equal(requests.at(-1).previous,failed.previous);
  assert.equal(requests.at(-1).world.version,failed.world.version);
  assert.equal(await page.inputValue('#message'),'');
  assert.equal(await page.locator('#status').isVisible(),false);

  // 对话修改可重建。保留长效交互，忽略临时道具、动画和失败的更改。
  await send(ops(
    {op:'create',name:'widget',html:'<aside id="widget"><button id="add">0</button><input id="note" data-persist></aside>'},
    {op:'update',target:'widget',style:{color:'teal'}},
    {op:'define',name:'install',persist:true,code:`
      const button = document.querySelector('#add');
      button.addEventListener('click',()=>button.textContent=Number(button.textContent)+1);
      button.dataset.restored=String(scene.restoring);
    `},
    {op:'create',html:'<div id="temp">一闪而过</div>',persist:false},
    {op:'animate',target:'widget',keyframes:[{opacity:.5},{opacity:1}],duration:40},
  ));
  const latest = archive.pages.at(-1);
  assert.deepEqual(latest.changes.map(op=>op.op),['create','update','define']);
  await visible().locator('#note').fill('仅在本地的草稿');
  await page.waitForFunction(() => sessionStorage.getItem('scene:places:v3:browser_test').includes('仅在本地的草稿'));
  await send(ops());
  const count = requests.length;
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#note').inputValue(),'仅在本地的草稿');
  assert.equal(await visible().locator('#add').getAttribute('data-restored'),'true');
  assert.equal(await visible().locator('#widget').evaluate(el => el.style.color),'teal');
  assert.equal(await visible().locator('#temp').count(),0);
  await visible().locator('#add').click();
  assert.equal(await visible().locator('#add').textContent(),'1');
  assert.ok(!JSON.stringify(savedRequests).includes('仅在本地的草稿'));
  assert.ok(!JSON.stringify(savedRequests).includes('文件.pdf'));
  assert.ok(savedRequests.every(r=>r.pages.every(p=>!('fields' in p))));
  // 删除隔离测试页的标签页副本，验证只靠服务端存档即可重建，且草稿不会跨标签页。
  await page.evaluate(() => sessionStorage.clear());
  await page.reload();
  await idle();
  assert.equal(requests.length,count);
  assert.equal(await visible().locator('#note').inputValue(),'');
  await visible().locator('#add').click();
  assert.equal(await visible().locator('#add').textContent(),'1');

  // 另一标签页已写入更高版本，旧标签页不能把它无提示地覆盖。
  archive.revision++;
  await send(ops({op:'update',target:'add',text:'过期修改'}));
  assert.match(await page.textContent('#status'),/其他页面已更新/);
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#add').textContent(),'0');

  // 首次升级时从旧标签页迁移原文档，草稿仍不进服务端。
  archive = {revision:0,pages:[]};
  await page.evaluate(() => {
    sessionStorage.removeItem('scene:places:v3:browser_test');
    sessionStorage.setItem('scene:places:v2:browser_test',JSON.stringify([{
      id:'old', title:'原场景', answer:'上次的回答', fields:{local:'旧草稿'},
      scene:{html:'<p data-answer></p><input data-persist id="local">'},
    }]));
  });
  const beforeMigration = requests.length;
  await page.reload();
  await idle();
  assert.equal(requests.length,beforeMigration);
  assert.equal(await visible().locator('#local').inputValue(),'旧草稿');
  assert.equal(await visible().locator('[data-answer]').textContent(),'上次的回答');
  assert.equal(archive.revision,1);
  assert.equal(archive.pages[0].id,'old');
  assert.ok(!JSON.stringify(archive).includes('旧草稿'));
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_BINARY});
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(6000);
    await verify(page);
    console.log('沉浸交互浏览器测试通过');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
