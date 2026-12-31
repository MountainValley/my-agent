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
  let archive = {revision:0, pages:[]}, rejectPatch = false;
  const history = [];
  const savedRequests = [];
  await page.route('**/scene/state*', async route => {
    const req = route.request();
    if (req.method() === 'GET') return route.fulfill({json:{
      ...archive, recorded:history.slice(-6).includes(archive.pages.at(-1)?.answer),
    }});
    const data = req.postDataJSON();
    savedRequests.push(data);
    if (data.revision !== archive.revision) return route.fulfill({status:409});
    if (req.method() === 'PATCH') {
      if (rejectPatch) {
        rejectPatch = false;
        return route.fulfill({status:503});
      }
      const {revision,changes,...head} = data;
      const last = archive.pages.at(-1);
      assert.equal(head.id,last.id);
      assert.ok(!('scene' in head) && !('pages' in head) && !('fields' in head));
      Object.assign(last, head, {changes:[...(last.changes || []), ...changes]});
      archive.revision++;
    } else {
      assert.equal(req.method(),'PUT');
      archive = {revision:archive.revision + 1, pages:data.pages};
    }
    await route.fulfill({json:{revision:archive.revision}});
  });
  let releaseOpening;
  const openingReady = new Promise(resolve => { releaseOpening = resolve; });
  let id = 0;
  await page.routeWebSocket('**/scene/events?*', socket => {
    socket.onMessage(() => socket.send(JSON.stringify({type:'sync', stale:true})));
  });
  await page.routeWebSocket('**/scene/ws', socket => {
    let version, recorded;
    socket.onMessage(async raw => {
      const data = JSON.parse(raw);
      if (data.user_id) {
        assert.ok(!('previous' in data));
        recorded = !!data.message;
        requests.push(data);
        version = data.world?.version || null;
        if (requests.length === 1) await openingReady;
      } else receipts.push(data);
      const next = messages.shift();
      if (next?.disconnect) {
        socket.close();
      } else if (next?.recovered) {
        socket.send(JSON.stringify({type:'done',answer:'已提交，其他结果待确认',confirmation:'写入已提交',recorded:true,applied:false}));
        socket.close();
      } else if (next?.incomplete) {
        socket.send(JSON.stringify({type:'done', answer:'未完成', applied:false, incomplete:true}));
        socket.close();
      } else if (next) {
        const type = next.kind ? 'inspect' : 'apply';
        socket.send(JSON.stringify({type, payload: next, id: String(++id), version}));
      } else {
        if (data.ok && recorded) history.push(archive.pages.at(-1).answer);
        socket.send(JSON.stringify({type: 'done', recorded, applied: data.ok, answer:data.ok ? undefined : '完成'}));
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
  assert.equal(requests.at(-1).world.summary.split('初次见面').length, 2);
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
  assert.equal(await world.textContent('[data-answer]'), '完成');
  assert.doesNotMatch(requests.at(-1).world.summary, /完成/);
  assert.match(requests.at(-1).world.summary, /书本/);
  assert.match(source.source, /fx.animate/);
  assert.equal(source.format,'函数体');
  assert.doesNotMatch(source.source,/^async function/);
  assert.ok(replay.ok);
  assert.equal(await world.evaluate(() => scene.state.n), 2);
  assert.deepEqual(savedRequests.at(-1).changes,[]);
  assert.deepEqual(savedRequests.at(-2).changes.map(op=>op.op),['create','replace','update','define']);
  assert.match(requests.at(-1).world.summary, /"waved":true/);
  assert.match(requests.at(-1).world.summary, /"thinking":true/);
  assert.match(requests.at(-1).world.summary, /jump/);
  assert.doesNotMatch(requests.at(-1).world.summary, /fx.animate/);

  // 同一次提交内等待原地动作与本地断言，检查既不入存档也不要求模型再查询。
  const start = requests.length;
  const revision = archive.revision;
  await world.evaluate(() => {
    scene.registerObject('control', {enabled:true});
    scene.registerAction('set', async (args,fx) => {
      await fx.wait(20);
      scene.getObject('control').enabled = args.enabled;
      scene.state.changed = args.enabled;
    });
  });
  const plan = ops({op:'call',name:'set',args:{enabled:false}},
    {op:'create', html:'<button id="toggle" data-mode="ready">OK</button>', persist:false});
  plan.scene.expected = [
    {target:'control',property:'enabled',equals:false},
    {target:'$state',property:'changed',check:'equals',equals:false},
    {target:'toggle',check:'exists'}, {target:'toggle',check:'visible'},
    {target:'toggle',property:'data-mode',equals:'ready'},
  ];
  const [verified] = await send(plan);
  assert.equal(requests.length,start+1);
  assert.equal(requests.at(-1).world.revision,revision);
  assert.equal(verified.active,requests.at(-1).world.current.id);
  assert.equal(verified.revision,revision+1);
  assert.equal(verified.persisted,true);
  assert.equal(verified.completed,2);
  assert.equal(verified.verified,5,verified.error);
  assert.ok(!JSON.stringify(archive).includes('expected'));

  const failsCheck = ops({op:'call',name:'set',args:{enabled:true}},
    {op:'update',target:'toggle',text:'错误内容',attrs:{hidden:''}});
  failsCheck.scene.expected = [{target:'toggle',check:'visible'},{target:'control',property:'enabled',equals:true}];
  const [unverified] = await send(failsCheck);
  assert.equal(unverified.ok,false);
  assert.equal(unverified.rolledBack,true);
  assert.equal(unverified.retryable,true);
  assert.equal(archive.revision,revision+1);
  assert.equal(await world.textContent('#toggle'),'OK');
  assert.equal(await world.locator('#toggle').isVisible(),true);
  assert.equal(await world.evaluate(() => scene.getObject('control').enabled),false);
  assert.equal(await world.evaluate(() => scene.state.changed),false);
  const cleanup = ops({op:'call',name:'set',args:{enabled:true}},
    {op:'remove',target:'toggle',persist:false});
  cleanup.scene.expected = [{target:'toggle',check:'removed'},
    {target:'$state',property:'changed',check:'changed'}];
  const [clean] = await send(cleanup);
  assert.equal(clean.verified,2,clean.error);
  const [protectedRoom] = await send(ops({op:'define',name:'badReset',
    code:"document.querySelector('#window-view').remove(); document.querySelector('#desk').style.opacity='0'"}));
  assert.equal(protectedRoom.ok,false);
  assert.equal(protectedRoom.retryable,false);
  assert.equal(await world.textContent('#window-view'),'窗户');
  assert.equal(await world.locator('#desk').evaluate(n=>n.style.opacity),'');
  await world.evaluate(()=>{
    const el = document.createElement('section');
    el.innerHTML='<span data-persist="saved">保留这条记录</span>';
    el.id='records';
    document.body.append(el);
  });
  const [destroy] = await send(ops({op:'define',name:'changeLayout',persist:true,
    code:"document.getElementById('records').remove()"}));
  assert.equal(destroy.ok,false);
  assert.equal(destroy.rolledBack,true);
  assert.equal(destroy.reason,'protected_content');
  assert.equal(destroy.retryable,true);
  assert.equal(await world.locator('#records span').textContent(),'保留这条记录');
  const [migrated] = await send(ops({op:'define',name:'move',code:`
    const section = document.getElementById('records');
    section.replaceChildren(section.firstChild.cloneNode(true));
  `}));
  assert.equal(migrated.ok,true,migrated.error);
  assert.equal(await world.locator('#records span').textContent(),'保留这条记录');
  await world.locator('#records').evaluate(el=>el.remove());

  // 如果是页面的台词回调破坏了地标，回退后的提示不能再触发同一个回调。
  await world.evaluate(() => {
    window.replies = 0;
    window.release = scene.on('reply', () => {
      window.replies++;
      document.getElementById('window-view').remove();
    });
  });
  const [invalidReply] = await send(ops());
  assert.equal(invalidReply.ok,false);
  assert.equal(await world.evaluate(()=>window.replies),1);
  assert.equal(await world.textContent('#window-view'),'窗户');
  await world.evaluate(()=>window.release());

  // 失败的参数不能把上一轮已经可用的动作从注册表中删除。
  await world.evaluate(() => scene.registerAction('flaky', args => {
    if (args.fail) throw new Error('invalid argument');
    scene.state.reused = true;
  }));
  const [failedCall, reused] = await send(
    ops({op:'call',name:'flaky',args:{fail:true}}), ops({op:'call',name:'flaky'})
  );
  assert.equal(failedCall.ok,false);
  assert.equal(reused.ok,true,reused.error);
  assert.equal(await world.evaluate(()=>scene.state.reused),true);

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
  const [cleared] = await send(ops({op:'define',name:'clearAll',code:'document.body.replaceChildren()'}));
  assert.equal(cleared.ok,false);
  assert.equal(cleared.retryable,false);
  assert.equal(await visible().locator('#sea').textContent(),'浪花');
  const [rejected] = await send({answer:'不应切换',scene:{return_to:'unknown'}});
  assert.equal(rejected.ok,false);
  assert.equal(await visible().locator('#sea').textContent(),'浪花');
  assert.equal(requests.at(-1).world.history[0].id, room.id);
  const [back] = await send({answer:'窗边坐会儿吧。',scene:{return_to:room.id}});
  assert.equal(back.restored, room.id);
  assert.equal(back.active,room.id);
  assert.equal(back.persisted,true);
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
  const [install] = await send(ops(
    {op:'define', name:'install', retain:false, persist:true,
      code:"scene.registerActivity('rest',async(_,fx)=>{scene.state.played=true; await fx.wait(10)},'demo')"},
    {op:'define', name:'addRows', run:false, code:'args.lines.forEach(() => {});'},
    {op:'call', name:'addRows', args:{lines:['private-value']}, persist:true}
  ));
  assert.ok(install.ok);
  await page.reload();
  await idle();
  await send(ops());
  const restored = requests.at(-1).world.summary;
  assert.match(restored,/自主活动 rest/);
  assert.match(restored,/addRows:args\{lines:array\}/);
  assert.doesNotMatch(restored,/private-value|played|install:|当前台词 完成/);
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
  assert.ok(failed.submission_id);
  assert.equal(requests.at(-1).submission_id,failed.submission_id);
  assert.equal(requests.at(-1).world.version,failed.world.version);
  assert.equal(await page.inputValue('#message'),'');
  assert.equal(await page.locator('#status').isVisible(),false);

  // 画面已更新后丢失最终确认，保留画面，不回填已执行的输入或提供重复提交入口。
  await send(ops({op:'create',html:'<p id="applied-once">已添加</p>',persist:false}), {disconnect:true});
  assert.equal(await visible().locator('#applied-once').count(),1);
  assert.match(await page.textContent('#status'),/画面已更新/);
  assert.equal(await page.inputValue('#message'),'');
  assert.equal(await page.locator('#status button').count(),0);

  await send({disconnect:true});
  assert.match(await page.textContent('#status'),/可能已提交/);
  assert.equal(await page.locator('#status button').count(),0);
  await send({recovered:true});
  assert.match(await page.textContent('#status'),/写入已提交/);
  assert.equal(await page.inputValue('#message'),'');
  assert.doesNotMatch(await page.textContent('#status'),/重试/);
  assert.notEqual(requests.at(-1).submission_id,failed.submission_id);

  // 对话修改可重建。保留长效交互，忽略临时道具、动画和失败的更改。
  await send(ops(
    {op:'create',name:'widget',html:'<aside id="widget"><button id="add">0</button><input id="note" data-persist></aside>'},
    {op:'update',target:'widget',style:{color:'teal'}},
    {op:'define',name:'install',persist:true,code:`
      const button = document.querySelector('#add');
      button.addEventListener('click',()=>button.textContent=Number(button.textContent)+1);
      button.dataset.restored=String(scene.restoring);
    `},
    {op:'create',name:'temporary',html:'<div id="temp"><i>一闪而过</i></div>',persist:false},
    {op:'update',target:'#temp i',text:'更新提示'},
    {op:'remove',target:'#temp'},
    {op:'animate',target:'widget',keyframes:[{opacity:.5},{opacity:1}],duration:40},
  ));
  const latest = archive.pages.at(-1);
  assert.deepEqual(latest.changes.map(op=>op.op),['create','update','define']);
  // 旧存档可能只有临时提示的删除，没有创建。现场操作仍需严格检查目标。
  const [missing] = await send(ops({op:'remove',target:'#missing'}));
  assert.equal(missing.ok,false);
  latest.changes.push({op:'remove',target:'#temp'});
  await visible().locator('#note').fill('仅在本地的草稿');
  await page.waitForFunction(() => sessionStorage.getItem('scene:places:v3:browser_test').includes('仅在本地的草稿'));
  await send(ops());
  const count = requests.length;
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#note').inputValue(),'仅在本地的草稿');
  assert.equal(await visible().locator('#add').getAttribute('data-restored'),'true');
  assert.doesNotMatch(await page.textContent('#status'),/未能恢复/);
  assert.equal(await visible().locator('#widget').evaluate(el => el.style.color),'teal');
  assert.equal(await visible().locator('#temp').count(),0);
  await visible().locator('#add').click();
  assert.equal(await visible().locator('#add').textContent(),'1');
  assert.ok(!JSON.stringify(savedRequests).includes('仅在本地的草稿'));
  assert.ok(!JSON.stringify(savedRequests).includes('文件.pdf'));
  assert.ok(savedRequests.every(r=>(r.pages || [r]).every(p=>!('fields' in p))));
  assert.deepEqual(savedRequests.at(-1).changes,[]);
  assert.ok(!JSON.stringify(savedRequests.at(-1)).includes('install'));
  assert.equal(savedRequests.at(-1).answer,'完成');
  // 失败修改只影响后续回放，保留最后一个可用前缀，不覆盖原存档。
  latest.changes.push({op:'update',target:'#missing',text:'无法恢复'},
    {op:'remove',target:'#widget'});
  const originalArchive = structuredClone(archive);
  await page.reload();
  await idle();
  assert.match(await page.textContent('#status'),/已恢复前 4 项修改/);
  assert.equal(await visible().locator('#add').getAttribute('data-restored'),'true');
  assert.equal(await visible().locator('#note').inputValue(),'仅在本地的草稿');
  assert.deepEqual(archive,originalArchive);
  await visible().locator('#note').fill('未完整恢复的页面');
  const [temporary] = await send(ops({op:'update',target:'#add',text:'本页有效'}));
  assert.equal(temporary.persisted,false);
  assert.match(await page.textContent('#status'),/只在当前页面有效/);
  assert.deepEqual(latest.changes,originalArchive.pages.at(-1).changes);
  assert.ok((await page.evaluate(()=>sessionStorage.getItem('scene:places:v3:browser_test'))).includes('仅在本地的草稿'));
  latest.changes.splice(-2);
  // 删除隔离测试页的标签页副本，验证只靠服务端存档即可重建，且草稿不会跨标签页。
  await page.evaluate(() => sessionStorage.clear());
  await page.reload();
  await idle();
  assert.equal(requests.length,count+1);
  assert.equal(await visible().locator('#note').inputValue(),'');
  await visible().locator('#add').click();
  assert.equal(await visible().locator('#add').textContent(),'1');

  // 保存临时失败后，下一次对话一并补齐修改，不能把第二次增量单独套在旧基线上。
  rejectPatch = true;
  const beforeFailure = requests.length;
  const [failedSave] = await send(ops({op:'create',html:'<p id="recover">待同步</p>'}));
  assert.equal(failedSave.persisted,false);
  assert.equal(failedSave.revision,undefined);
  assert.equal(savedRequests.at(-1).changes.length,1);
  const [synced] = await send(ops({op:'update',target:'recover',text:'已同步'}));
  assert.equal(synced.persisted,true);
  assert.ok(savedRequests.at(-1).pages);
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#recover').textContent(),'已同步');
  assert.equal(await visible().locator('#recover').count(),1);
  assert.equal(requests.length,beforeFailure+2);

  // 另一标签页已写入更高版本，旧标签页不能把它无提示地覆盖。
  archive.revision++;
  const [stale] = await send(ops({op:'update',target:'add',text:'过期修改'}));
  assert.equal(stale.persisted,false);
  assert.equal(stale.revision,undefined);
  assert.match(await page.textContent('#status'),/其他页面已更新/);
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#add').textContent(),'0');

  // 旧地点的持久修改无法重放时，不能悄悄丢掉修改并报告返回成功。
  archive.pages[0].changes.push({op:'update',target:'missing-id',text:'无法重放'});
  const beforeReturn = archive.revision;
  await page.reload();
  await idle();
  const [unavailable] = await send({answer:'回来啦',scene:{return_to:room.id}});
  assert.equal(unavailable.ok,false);
  assert.equal(archive.revision,beforeReturn);
  assert.equal(await visible().locator('#add').textContent(),'0');
  assert.equal(await page.locator('iframe').count(),1);

  // 未同步的首份存档可在刷新后提交，草稿仍不进服务端。
  archive = {revision:0,pages:[]};
  await page.evaluate(() => {
    sessionStorage.setItem('scene:places:v3:browser_test',JSON.stringify({revision:0,dirty:true,pages:[{
      id:'old', title:'原场景', answer:'上次的回答', fields:{local:'旧草稿'},
      scene:{html:'<p data-answer></p><input data-persist id="local">'},
    }]}));
  });
  const beforeDraftRestore = requests.length;
  await page.reload();
  await idle();
  assert.equal(requests.length,beforeDraftRestore);
  assert.equal(await visible().locator('#local').inputValue(),'旧草稿');
  assert.equal(await visible().locator('[data-answer]').textContent(),'上次的回答');
  assert.equal(archive.revision,1);
  assert.equal(archive.pages[0].id,'old');
  assert.ok(!JSON.stringify(archive).includes('旧草稿'));

  // 页面决定是否弹窗。宿主只转发工作区调用，恢复、异步任务和合成事件只能读。
  const binding = {workspace:'0b46258b-b1a3-4cbc-82bb-892bd806a297', app:'example', version:1};
  const secondary = {...binding, app:'another'};
  const secondaryCalls = [];
  const calls = [];
  let value = 0, prompts = 0;
  page.on('dialog', dialog => { prompts++; dialog.dismiss(); });
  await page.route('**/workspace/invoke?*', route => {
    const request = route.request();
    assert.equal(new URL(request.url()).searchParams.get('user_id'),'browser_test');
    const mode = request.headers()['x-scene-request'];
    assert.ok(['action','read'].includes(mode));
    const call = request.postDataJSON();
    assert.deepEqual(Object.keys(call).sort(),['args','binding','name','request_id']);
    if (call.binding.app === secondary.app) {
      assert.deepEqual(call.binding,secondary);
      secondaryCalls.push({name:call.name,mode});
      return route.fulfill({json:{rows:[{value:42}],count:1,more:false}});
    }
    assert.deepEqual(call.binding,binding);
    calls.push({...call,mode});
    if (call.name !== 'read') {
      if (mode !== 'action') return route.fulfill({status:403,json:{detail:'只允许读取'}});
      value++;
    }
    return route.fulfill({json:{rows:[{value}],count:1,more:false}});
  });
  const attachApp = ops({op:'define',name:'install',persist:true,uses:['read','increase','create'],code:`
    const button=document.createElement('button');
    button.id='counter';
    document.body.append(button);
    async function load() {
      const {rows}=await scene.invoke('read');
      button.textContent='当前 '+rows[0].value;
    }
    button.onclick=async () => {
      try { await scene.invoke('increase'); await load(); }
      catch (e) { button.textContent=e.message; }
    };
    const add=document.createElement('button');
    add.id='insert';
    add.textContent='新增';
    const insert=()=>scene.invoke('create',{v:7}).then(load).catch(e=>{ button.textContent=e.message; });
    add.onclick=insert;
    add.addEventListener('click',()=>insert());
    const delayed=document.createElement('button');
    delayed.id='delayed';
    delayed.textContent='延迟';
    delayed.onclick=()=>setTimeout(insert,10);
    const field=document.createElement('input');
    field.id='submit-field';
    field.onkeydown=e=>{ if(e.key==='Enter') insert(); };
    document.body.append(add,delayed,field);
    scene.on('reply', () => load().catch(e => {button.textContent=e.message;}));
    if (scene.restoring) await scene.invoke('increase').catch(e=>{button.dataset.replay=e.message;});
    await load().catch(e => {button.textContent=e.message;});
    if (scene.restoring) {
      const r=await scene.invoke('read');
      r.rows.length=0;
      const copy=await scene.invoke('read');
      button.dataset.cloned=copy.rows.length;
      await scene.invoke('read',{page:2});
    }
  `});
  await send(attachApp);
  await visible().getByText('此页面尚未绑定应用').waitFor();
  assert.equal(calls.length,0);
  const beforeChanges = structuredClone(archive.pages[0].changes);
  const [installed] = await send({scene:{ops:[],binding},answer:'已绑定'});
  assert.deepEqual(requests.at(-1).world.unbound_operations,['read']);
  assert.ok(installed.ok,JSON.stringify(installed));
  assert.deepEqual(installed.binding,binding);
  assert.deepEqual(archive.pages[0].changes,beforeChanges);
  assert.deepEqual(archive.pages[0].binding,binding);
  const beforeClicks=requests.length;
  const counter=()=>visible().locator('#counter');
  const insert=()=>visible().locator('#insert');
  const writes=()=>calls.filter(c=>c.name!=='read' && c.mode==='action');
  await visible().getByText('当前 0').waitFor();
  assert.equal(await page.locator('#direct-add').count(),0);
  assert.equal(calls[0].mode,'read');
  await counter().click();
  await visible().getByText('当前 1').waitFor();
  assert.equal(calls.filter(c=>c.name==='increase').length,1);
  await insert().click();
  await visible().getByText('当前 2').waitFor();
  assert.equal(calls.filter(c=>c.name==='create').length,1);
  await insert().click();
  await visible().getByText('当前 3').waitFor();
  assert.notEqual(writes()[1].request_id,writes()[2].request_id);
  await visible().locator('#delayed').click();
  await visible().getByText('只允许读取').waitFor();
  await visible().locator('#submit-field').press('Control+Enter');
  await visible().getByText('当前 4').waitFor();
  await counter().evaluate(el=>el.click());
  await visible().getByText('只允许读取').waitFor();
  assert.equal(value,4);
  assert.equal(requests.length,beforeClicks);

  // 对同一个操作加上沙箱内的确认框，再通过对话移除，宿主和工作区协议不变。
  const [changed] = await send(ops({op:'define',name:'askFirst',persist:true,code:`
    const button=document.getElementById('counter');
    const save=button.onclick;
    const dialog=document.createElement('dialog');
    dialog.innerHTML='<p>是否提交？</p><button id="continue">继续</button><button id="cancel">取消</button>';
    document.body.append(dialog);
    button.onclick=()=>dialog.showModal();
    dialog.querySelector('#continue').onclick=()=>{dialog.close(); save();};
    dialog.querySelector('#cancel').onclick=()=>dialog.close();
    scene.registerAction('direct',()=>{button.onclick=save; dialog.remove();});
  `}));
  assert.ok(changed.ok,JSON.stringify(changed));
  assert.deepEqual(requests.at(-1).world.current.binding,binding);
  assert.deepEqual(requests.at(-1).world.unbound_operations,[]);
  const beforeRestore=calls.length;
  await page.reload();
  await idle();
  assert.equal(await counter().getAttribute('data-replay'),'只允许读取');
  assert.equal(await counter().getAttribute('data-cloned'),'1');
  assert.deepEqual(calls.slice(beforeRestore).filter(c=>c.name==='read').map(c=>c.args),[{}, {page:2}]);
  await visible().getByText('当前 4').waitFor();
  const beforeDialog = calls.length;
  await counter().click();
  await visible().locator('dialog[open] #cancel').click();
  assert.equal(calls.length,beforeDialog);
  await counter().click();
  await visible().locator('dialog[open] #continue').click();
  await visible().getByText('当前 5').waitFor();
  assert.equal(writes().length,5);
  const [removed] = await send(ops({op:'call',name:'direct',persist:true}));
  assert.ok(removed.ok,JSON.stringify(removed));
  await page.reload();
  await idle();
  assert.equal(await visible().locator('dialog').count(),0);
  await counter().click();
  await visible().getByText('当前 6').waitFor();
  assert.equal(writes().length,6);
  assert.equal(requests.length,beforeClicks+2);
  assert.equal(prompts,0);
  binding.version++;
  await send({scene:{ops:[],binding},answer:'升级完成'});
  assert.equal(archive.pages[0].binding.version,2);

  // 只替换指定的长期事件，验证失败恢复先前处理器。重放多次初始化只保留最后的绑定。
  const makeHandler = amount => ({op:'define', name:'bind', persist:true, uses:[], code:`
    const btn = document.getElementById('increment');
    scene.listen(btn,'click',()=>btn.textContent=Number(btn.textContent)+${amount});
  `});
  const show = ops({op:'create',html:'<section><button id="increment">0</button><aside hidden id="panel">内容</aside></section>'},
    makeHandler(1), makeHandler(2));
  show.scene.expected = [{target:'panel',check:'hidden'},{target:'increment',check:'listens',property:'click'}];
  const [shown] = await send(show);
  assert.equal(shown.verified,2,shown.error);
  const increment = () => visible().locator('#increment');
  await increment().click();
  assert.equal(await increment().textContent(),'2');
  const undoListener = ops(makeHandler(3));
  undoListener.scene.expected = [{target:'absent',check:'hidden'}];
  const [undone] = await send(undoListener);
  assert.equal(undone.rolledBack,true);
  await increment().click();
  assert.equal(await increment().textContent(),'4');
  const cover = ops({op:'define',name:'cover',code:`
    const r=scene.getObject('increment').getBoundingClientRect();
    const copy=document.createElement('button');
    copy.id='cover';
    Object.assign(copy.style,{position:'fixed',top:r.top+'px',left:r.left+'px',
      width:r.width+'px',height:r.height+'px',zIndex:'100'});
    document.body.append(copy);
  `});
  cover.scene.expected = [{target:'cover',check:'visible'}];
  const [overlap] = await send(cover);
  assert.match(overlap.error,/挡住了原入口/);
  assert.equal(overlap.reason,'blocked_control');
  assert.equal(overlap.retryable,true);
  assert.equal(await visible().locator('#cover').count(),0);
  const checkAdded = code => ({answer:'完成',scene:{
    ops:[{op:'define',name:'attachState',code}],expected:[{target:'$state',property:'opened',check:'changed'}],
  }});
  const [getter] = await send(checkAdded(`
    Object.defineProperty(scene.state,'opened',{configurable:true, enumerable:true,
      get(){document.body.dataset.getterRan='yes';return true;}});
  `));
  assert.equal(getter.rolledBack,true);
  assert.equal(await visible().locator('body').getAttribute('data-getter-ran'),null);
  const [added] = await send(checkAdded("scene.state.opened={side:'top'}"));
  assert.equal(added.verified,1);
  const [same] = await send(checkAdded("scene.state.opened=scene.state.opened"));
  assert.equal(same.rolledBack,true);
  const [blocked] = await send(ops({op:'define',name:'late',uses:[],
    code:"const {invoke}=scene; await invoke('read');"}));
  assert.match(blocked.error,/未声明/);
  const attach = (name, amount) => ({op:'define',name,scope:'floating',persist:true,retain:false,code:`
    const el = scene.getObject('floating');
    const box = scene.getObject('drawer');
    el.addEventListener('click', () => {
      box.hidden=!box.hidden;
      el.textContent = Number(el.textContent)+${amount};
    });
    const timer = setInterval(()=>{},500);
    scene.cleanup(()=>{clearInterval(timer);window.disposed=(window.disposed||0)+1});
    scene.drag(el);
  `});
  const floating = ops({op:'create',html:'<section><button style="position:fixed;left:45%;top:40%" id="floating">0</button><div id="drawer" hidden>抽屉</div></section>'},
    attach('first', 1),attach('second', 2));
  floating.scene.expected = [{target:'floating',check:'visible'},{target:'drawer',property:'display',equals:'none'}];
  floating.scene.probes = ['toggle','drag'].map(kind=>({kind,target:'floating',panel:'drawer'}));
  const [connected] = await send(floating);
  assert.equal(connected.tested,2,connected.error);
  assert.equal(await visible().locator('body').evaluate(()=>window.disposed),1);
  const trigger = () => visible().locator('#floating');
  assert.equal(await trigger().textContent(),'0');
  const [events] = await send({kind:'behavior',target:'floating'},ops());
  const eventInfo = JSON.parse(events.source);
  assert.deepEqual(eventInfo.multiple,[]);
  const event = eventInfo.events.find(e=>e.action==='second');
  const [init] = await send({kind:'initializer',target:event.initializer},ops());
  assert.match(init.source,/scene\.drag/);
  const duplicate = ops({op:'define',name:'extra',persist:true,code:`
    for (const type of ['pointerdown','pointermove','pointerup']) {
      scene.getObject('floating').addEventListener(type,()=>{});
    }
  `});
  const [collision] = await send(duplicate);
  assert.equal(collision.reason,'gesture_conflict');
  assert.equal(collision.rolledBack,true);
  assert.equal(collision.retryable,true);
  const [failedProbe] = await send({answer:'不会应用',scene:{...floating.scene,
    ops:[{op:'define',name:'break',persist:true,code:"scene.release('floating',['click'])"}]}});
  assert.equal(failedProbe.reason,'probe_failed');
  assert.equal(failedProbe.rejected,true);
  const [invokeProbe] = await send({answer:'不会应用',scene:{...floating.scene,
    ops:[{op:'define',name:'request',persist:true,uses:['read'],
      code:"scene.getObject('floating').addEventListener('click',()=>scene.invoke('read').catch(()=>{}))"}]}});
  assert.equal(invokeProbe.reason,'probe_failed');
  assert.match(invokeProbe.error,/业务请求/);
  const [failedUpdate] = await send({answer:'不会应用',scene:{ops:[attach('third',3)],
    expected:[{target:'missing',check:'visible'}]}});
  assert.equal(failedUpdate.rolledBack,true);
  assert.equal(await visible().locator('body').evaluate(()=>window.disposed),2);
  await trigger().click();
  assert.equal(await trigger().textContent(),'2');
  const dragFrom = await trigger().boundingBox();
  await page.mouse.move(dragFrom.x+5,dragFrom.y+5);
  await page.mouse.down();
  await page.mouse.move(dragFrom.x+45,dragFrom.y+25,{steps:5});
  await page.mouse.up();
  assert.equal(await trigger().textContent(),'2');
  assert.ok(Math.abs((await trigger().boundingBox()).x-dragFrom.x-40)<1);
  // 运行时把靠底的入口上移。脚本以屏幕坐标重设锚点后，旧补偿不能再次生效。
  const offset = await trigger().evaluate(async () => {
    const node = document.createElement('button');
    node.style.cssText='position:fixed;left:50%;bottom:0';
    node.textContent='位置';
    document.body.append(node);
    scene.fit(node);
    const top = node.getBoundingClientRect().top;
    node.style.top = (top-30)+'px';
    node.style.bottom = 'auto';
    await Promise.resolve();
    const delta=node.getBoundingClientRect().top-top;
    node.remove();
    return delta;
  });
  assert.ok(Math.abs(offset+30)<1);
  const savedPage = archive.pages.at(-1);
  savedPage.inactive = [savedPage.changes.length];
  savedPage.changes.push({op:'define',name:'noEffect',persist:true,code:'async () => document.body.remove()'},
    {op:'call',name:'noEffect',persist:true});
  savedPage.restricted = [savedPage.changes.length];
  savedPage.changes.push({op:'define',name:'retired',persist:true,code:`
    const node=document.createElement('button');
    node.id='old-action';document.body.append(node);
    node.addEventListener('click',()=>Notification.requestPermission());
  `},{op:'update',target:'old-action',text:'旧入口'});
  await page.reload();
  await idle();
  assert.equal(await trigger().textContent(),'0');
  assert.equal(await visible().locator('#old-action').isVisible(),false);
  const [legacy] = await send(ops({op:'update',target:'old-action',text:'无效操作'}));
  assert.equal(legacy.reason,'host_only');
  assert.doesNotMatch(requests.at(-1).world.summary,/retired/);
  await trigger().click();
  assert.equal(await trigger().textContent(),'2');
  await increment().click();
  assert.equal(await increment().textContent(),'2');
  const [detail] = await send({kind:'object',target:'increment'},ops());
  assert.match(detail.source,/"managedEvents":\["click"\]/);
  assert.doesNotMatch(requests.at(-1).world.summary,/noEffect/);
  const [inactive] = await send(ops({op:'call',name:'noEffect'}));
  assert.match(inactive.error,/未注册动作/);
  const [overflow] = await send(ops({op:'define',name:'tooMany',code:`
    for(let i=0;i<510;i++)document.body.dataset.sequence=i;
    throw new Error('测试回滚上限');
  `}));
  assert.equal(overflow.unconfirmed,true);
  assert.equal(overflow.rolledBack,false);
  assert.equal(overflow.retryable,false);
  const extra = ops({op:'define',name:'extraWidget',scope:'extraWidget',persist:true,
    binding:secondary,uses:['read','create'],preview_reads:['read'],code:`
    const part = document.createElement('section');
    part.innerHTML='<button id="launch" style="position:fixed;right:50px;top:110px;z-index:180">第二组件</button>'+
      '<section id="extra-panel" style="z-index:160;background:white"><button id="dismiss">关闭</button>'+
      '<output id="answer2"></output><button id="add-two">添加</button></section>';
    document.body.append(part);
    scene.panel('launch','extra-panel','dismiss');
    scene.listen('add-two','click',()=>scene.invoke('create',{v:9}));
    const {rows}=await scene.invoke('read');
    document.getElementById('answer2').textContent = rows[0]?.value || '';
  `});
  extra.scene.expected=[{target:'launch',check:'visible'},{target:'extra-panel',check:'hidden'}];
  extra.scene.probes=['toggle','drag'].map(kind=>({kind,target:'launch',panel:'extra-panel'}));
  const [second] = await send(extra);
  assert.equal(second.tested,2,second.error);
  assert.deepEqual(second.components,[{index:0,binding:secondary}]);
  assert.deepEqual(archive.pages.at(-1).binding,binding);
  assert.deepEqual(archive.pages.at(-1).guards,extra.scene.probes);
  assert.equal(secondaryCalls.length,1);
  const [byText,byName]=await send({kind:'object',target:'第二组件'},{kind:'find',target:'组件'},ops());
  assert.equal(byText.resolved,'launch');
  assert.ok(byName.candidates.some(c=>c.id==='launch'));
  await visible().locator('#launch').click();
  assert.equal(await visible().locator('#answer2').innerText(),'42');
  await visible().locator('#add-two').click();
  await visible().locator('#dismiss').click();
  assert.deepEqual(secondaryCalls.at(-1),{name:'create',mode:'action'});
  await page.reload();
  await idle();
  assert.equal(secondaryCalls.filter(c=>c.name==='create').length,1);
  await visible().locator('#launch').click();
  await visible().locator('#answer2').getByText('42').waitFor();
  await page.mouse.click(20,40);
  assert.equal(await visible().locator('#extra-panel').isVisible(),false);
  await send(ops());
  assert.deepEqual(requests.at(-1).world.components,[secondary]);
  assert.deepEqual(requests.at(-1).world.current.binding,binding);
  assert.deepEqual(requests.at(-1).world.current.guards,extra.scene.probes);
  assert.ok(!JSON.stringify(archive).includes('"route":'));
  const regression = ops({op:'remove',target:'launch'});
  regression.scene.probes=extra.scene.probes;
  const [failedGuard] = await send(regression);
  assert.equal(failedGuard.reason,'probe_failed');
  assert.equal(await visible().locator('#launch').count(),1);
  await send(ops({op:'define',name:'extraAction',code:'return args.value',run:false}));
  assert.deepEqual(archive.pages.at(-1).guards,extra.scene.probes);
  await send(ops({op:'create',html:'<section><span id="label2">额外操作</span>'+
    '<button id="one2" aria-labelledby="label2"></button><button id="two2" aria-label="额外操作"></button>'+
    '<button id="hidden2" aria-label="额外操作" hidden></button></section>'}));
  const [ambiguous]=await send({kind:'object',target:'额外操作'},ops());
  assert.equal(ambiguous.ambiguous,true);
  assert.deepEqual(ambiguous.candidates.map(c=>c.id),['one2','two2']);
  await send(ops({op:'create',html:'<section id="folded" hidden><p>项目分组甲</p>'+
    '<input value="项目分组乙"><textarea>项目分组丙</textarea>'+
    '<div contenteditable>项目分组丁</div></section>'}));
  const [textHit]=await send({kind:'text',target:'项目分组'},ops());
  assert.deepEqual(JSON.parse(textHit.source),{matches:[{target:'folded',text:'项目分组甲'}],partial:false});
  assert.equal(secondaryCalls.filter(c=>c.name==='create').length,1);

  // 新文档核验失败时不能提前替换正在使用的实例或存档。
  const beforeCandidate=archive.revision;
  const candidate={answer:'出发',scene:{html:'<section id="target"><b id="light">起点</b><p data-answer></p></section>',
    expected:[{target:'missing',check:'visible'}]}};
  const [badPage]=await send(candidate);
  assert.equal(badPage.ok,false);
  assert.equal(archive.revision,beforeCandidate);
  assert.equal(await visible().locator('#launch').count(),1);
  candidate.scene.expected=[{target:'target',check:'visible'},{target:'light',property:'textContent',equals:'起点'}];
  const [newPage]=await send(candidate);
  assert.equal(newPage.verified,2,newPage.error);
  assert.ok(!archive.pages.at(-1).scene.expected);
  const stylePlan=ops({op:'update',target:'light',style:{filter:'brightness(1.15)',backgroundColor:'#123456'},
    attrs:{title:null}});
  stylePlan.scene.expected=[{target:'light',property:'style',check:'changed'},
    {target:'light',property:'filter',equals:'brightness(1.15)'},
    {target:'light',property:'backgroundColor',check:'style',equals:'#123456'},
    {target:'light',property:'title',check:'absent'}];
  const [styled]=await send(stylePlan);
  assert.equal(styled.verified,4,styled.error);
  const invalid=ops({op:'update',target:'light',style:{color:'wrong-value'}});
  invalid.scene.expected=[{target:'light',property:'color',check:'style',equals:'wrong-value'}];
  assert.equal((await send(invalid))[0].rolledBack,true);
  const temporaryEffect=ops({op:'define',name:'effect',persist:false,retain:false,code:`
    document.body.style.filter='brightness(0.7)';
    document.body.style.color='blue';
    const layer=document.createElement('i');layer.id='overlay';document.body.append(layer);
  `},{op:'update',target:'body',style:{color:'red'}});
  const [effect]=await send(temporaryEffect);
  assert.equal(effect.ok,true,effect.error);
  assert.equal(await visible().locator('#overlay').count(),1);
  await send(ops());
  assert.equal(await visible().locator('#overlay').count(),0);
  assert.equal(await visible().locator('body').evaluate(n=>n.style.filter),'');
  assert.equal(await visible().locator('body').evaluate(n=>n.style.color),'red');
  assert.equal(await visible().locator('#light').evaluate(n=>n.style.filter),'brightness(1.15)');
  await page.reload();
  await idle();
  assert.equal(await visible().locator('#overlay').count(),0);
  assert.equal(await visible().locator('#light').evaluate(n=>n.style.filter),'brightness(1.15)');
}

// 可选择完全离线运行。仅提供当前项目的静态文件，并阻止未模拟的请求。
async function testPage(browser) {
  const page = await browser.newPage();
  if (process.env.SCENE_OFFLINE === '1') {
    await page.context().setOffline(true);
    const path = require('node:path');
    const dir = path.resolve(__dirname,'../src/my_agent/static');
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.pathname === '/scene') return route.fulfill({path:path.join(dir,'scene.html')});
      if (/^\/scene-assets\/[a-z]+\.(js|css)$/.test(url.pathname)) {
        return route.fulfill({path:path.join(dir,'scene',path.basename(url.pathname))});
      }
      return route.abort();
    });
    await page.routeWebSocket(url => !['/scene/ws','/scene/events'].includes(url.pathname), ws=>ws.close());
    page.on('pageerror', error => console.error(error.message));
  }
  return page;
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROME_BINARY});
  try {
    const debug = await testPage(browser);
    debug.setDefaultTimeout(6000);
    await require('./debug_browser.cjs')(debug);
    await debug.close();
    console.log('调试台浏览器测试通过');
    const page = await testPage(browser);
    page.setDefaultTimeout(6000);
    await verify(page);
    const other = await testPage(browser);
    other.setDefaultTimeout(8000);
    await require('./agenda_browser.cjs')(other);
    const notifications = await testPage(browser);
    notifications.setDefaultTimeout(6000);
    await require('./notifications_browser.cjs')(notifications);
    console.log('沉浸交互浏览器测试通过');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
