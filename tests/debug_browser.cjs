// 拦截全部记录请求。验证调试台不依赖已打开的聊天窗口。
const assert = require('node:assert/strict');
const path = require('node:path');

module.exports = async function verifyDebug(page) {
  const url = new URL('/?user_id=debug_test', process.env.SCENE_URL || 'http://127.0.0.1:8000');
  const errors = [];
  const unsafe = '<img src=x onerror="window.unsafe=1">';
  const summary = {id:4, turn_id:31, source:'scene', created_at:'2026-12-24T10:00:00', status:'ok',
    message:'沉浸消息', answer:unsafe, written:1, skipped:1, llm:2, searches:2,
    prefetches:1, active_searches:1, duration_ms:1250};
  const rows = [summary, {...summary, id:3,turn_id:null,source:'opening',message:null,answer:'欢迎',status:'degraded'}];
  const trace = [{type:'search',query:'测试',prefetch:true,top_k:1,
    hits:[{score:0.926781,text:unsafe,created_at:'2026-12-23',reCallCounter:4}]},
    {type:'llm',model:'test',messages:[],tool_calls:[{id:'query',name:'search_memory',arguments:'{}'}]},
    {type:'search',query:'补全后的查询',top_k:5,hits:[]},
    {type:'llm',model:'test',messages:[{role:'user',content:unsafe}],tool_calls:[{
      id:"reply",name:"respond_to_user",arguments:JSON.stringify({answer:"模型原话"+unsafe,memory_save:["候选"+unsafe]})
    }]},
    {type:'decision',answer:true,note:'继续交谈',blocked:'chatOnly',ignored:[]},
    {type:'workspace',op:'invoke',name:'add',kind:'write',committed:true,ok:true,count:1},
    {type:'schedule',op:'put',kind:'reminder',token:'example',ok:true},
    {type:'apply',ok:true,intent:'act',receipt:{completed:1,verified:0,persisted:true}},
    {type:'apply',ok:false,receipt:{error:'操作与回执不一致'}},
    {type:'apply',ok:true,retry:true,intent:'act',checks:2,receipt:{ok:true,completed:1,verified:2,persisted:true}},
    {type:'save',confirmed:true,facts:['历史记录','重复'],written:['历史记录'],skipped:['重复'],
      results:[{status:'written',id:'memory-1'},{status:'skipped',id:'memory-1',reason:'batch'}]}];
  let details = 0;
  page.on('pageerror', e=>errors.push(e.message));
  await page.route(u=>u.pathname==='/', route=>route.fulfill({
    path:path.resolve(__dirname,'../src/my_agent/static/index.html')
  }));
  await page.route('**/debug/runs**', route=>{
    const {pathname, searchParams:q} = new URL(route.request().url());
    const user = q.get('user_id');
    if (pathname !== '/debug/runs') {
      details++;
      if (pathname.endsWith('/3')) return route.fulfill({json:{trace:[
        {type:'warning',stage:'agenda',name:'OperationalError'}
      ]}});
      return route.fulfill({json:{trace,deliveries:[
        {id:'example',due:'2026-12-24T10:05:00',seen:null,browser:{status:'shown'}}
      ]}});
    }
    const list = user==='debug_test' ? rows.filter(r=>
      (!q.has('before') || r.id<Number(q.get('before'))) &&
      (!q.has('after') || r.id>Number(q.get('after'))) &&
      (!q.has('source') || r.source===q.get('source'))) : [];
    if (q.has('after')) list.reverse();
    return route.fulfill({json:{items:list.slice(0,1),has_more:list.length>1}});
  });
  await page.route('**/chat', route=>{
    rows.unshift({...summary,source:'chat',id:7,turn_id:34,message:route.request().postDataJSON().message,answer:'普通回复'});
    return route.fulfill({headers:{'X-Debug-Run-Id':'7'},json:{answer:'普通回复',trace,turn_id:34}});
  });
  await page.route('**/scene/memory-status?*', route=>route.fulfill({json:[
    {at:'2026-12-24T09:00:00',candidates:4,written:null,skipped:null,active:4}
  ]}));
  await page.goto(url.href);
  await page.getByText('沉浸消息').waitFor();
  assert.equal(await page.locator('[data-id="4"] .turn-header .turn-id').textContent(),'对话 ID #31');
  await page.getByText('预检索 × 1',{exact:true}).waitFor();
  await page.getByText('主动查询 × 1',{exact:true}).waitFor();
  assert.equal(await page.inputValue('#user_id'),'debug_test');
  assert.equal(details,0);
  await page.click('.execution summary');
  await page.getByText(/主动查询 · "补全后的查询"/).waitFor();
  await page.getByText('历史记录',{exact:false}).waitFor();
  await page.getByText('模型原始回答',{exact:true}).waitFor();
  await page.getByText('记忆候选 (1)',{exact:true}).waitFor();
  assert.equal(await page.locator('.answer').textContent(),unsafe);
  assert.ok((await page.locator('.model-reply').textContent()).includes('模型原话'+unsafe));
  await page.getByText('画面操作失败 · 操作与回执不一致',{exact:true}).waitFor();
  await page.getByText('画面操作已执行，效果未核验',{exact:true}).waitFor();
  await page.getByText(/操作执行 1 项.*效果已核验 2 项.*已存档/).waitFor();
  await page.getByText(/工作区已提交 1 项.*站内已投递 1 条.*浏览器报告已展示/).waitFor();
  assert.equal(await page.locator('.save .hit').getByText('memory-1').count(),2);
  await page.getByText('本批重复',{exact:true}).waitFor();
  await page.getByText(/自主决策 · 说话 · 继续交谈 · 已拦截未注册活动 chatOnly/).waitFor();
  await page.getByText('完整召回信息').click();
  await page.getByText(/"reCallCounter": 4/).waitFor();
  assert.equal(details,1);
  assert.equal(await page.locator('#turns img').count(),0);
  await page.click('#older');
  await page.getByText('欢迎').waitFor();
  assert.equal(await page.locator('[data-id="3"] .turn-id').count(),0);
  await page.click('#memory summary');
  await page.getByText(/当前有效 4/).waitFor();
  rows.unshift({...summary,id:6,turn_id:33,message:'第二条',llm:1,searches:1,active_searches:0},
    {...summary,id:5,turn_id:32,message:'第一条'});
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await page.getByText('第二条').waitFor();
  await page.getByText('主动查询 × 0',{exact:true}).waitFor();
  assert.deepEqual(await page.locator('#turns .user-msg').allTextContents(),
    ['第二条','第一条','沉浸消息','助手开场']);
  assert.equal(await page.locator('.execution[open]').count(),1);
  await page.fill('#message','普通消息');
  await page.press('#message','Enter');
  await page.locator('#turns [data-id="7"] .execution[open]').waitFor();
  assert.equal(await page.locator('#turns [data-id="7"] .turn-id').textContent(),'对话 ID #34');
  assert.equal(await page.getByText('普通回复').count(),1);
  await page.reload();
  await page.getByText('普通回复').waitFor();
  await page.getByText('对话 ID #34',{exact:true}).waitFor();
  await page.selectOption('#source','opening');
  await page.getByText('欢迎').waitFor();
  await page.getByText('后续处理未完成').waitFor();
  await page.click('.execution summary');
  await page.getByText('计划更新未完成').waitFor();
  assert.equal(await page.locator('.turn').count(),1);
  await page.getByRole('button',{name:'清空视图'}).click();
  assert.equal(await page.locator('.turn').count(),0);
  await page.click('#refresh');
  await page.getByText('欢迎').waitFor();
  await page.fill('#user_id','other');
  await page.getByText('还没有记录').waitFor();
  assert.equal(await page.locator('.turn').count(),0);
  assert.deepEqual(errors,[]);
};
