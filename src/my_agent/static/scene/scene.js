import {connectAgenda} from './agenda.js';
import {inputSpace, preparePage, testInteractions} from './frame.js';
import {createPlaces} from './places.js';

const $ = id => document.getElementById(id);
const selected = new URLSearchParams(location.search).get('user_id')?.trim();
const userId = selected?.length <= 128 ? selected : '';
const input = $('message');
const options = $('options');
const stage = $('stage');
const status = $('status');
let pending;
let transcript = {};
let world;
const places = createPlaces(userId, message => notice(message));
let parked, agenda;

async function restorePage(signal) {
  const page = places.current;
  if (!page) return false;
  try {
    await showPage(page, signal);
    if (!world.replayIncomplete) places.refresh(world.info);
    transcript = {answer:page.answer, recorded:page.recorded};
    return true;
  } catch {
    return false;
  }
}

// 软键盘可能只改变可视视口，外层输入和 iframe 必须使用同一块可见区域。
function syncViewport() {
  const view = window.visualViewport;
  if (!view || view.scale !== 1) return;
  const style = document.documentElement.style;
  style.setProperty('--view-top', view.offsetTop + 'px');
  style.setProperty('--view-height', Math.round(view.height) + 'px');
  style.setProperty('--view-bottom', Math.max(0, innerHeight - view.offsetTop - view.height) + 'px');
}
window.visualViewport?.addEventListener('resize', syncViewport);
window.visualViewport?.addEventListener('scroll', syncViewport);
syncViewport();

function notice(text = '', label, action) {
  status.hidden = !text;
  status.textContent = text;
  if (action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = label;
    button.onclick = action;
    status.append(button);
  }
}

function setDraft(value) {
  input.value = value.slice(0, input.maxLength);
  input.dispatchEvent(new Event('input'));
  input.focus();
}
input.addEventListener('input', () => {
  input.style.height = 'auto';
  input.style.height = input.scrollHeight + 'px';
});

function textView(visible) {
  $('text-view').hidden = !visible;
  $('text-view').querySelector('.transcript').textContent = visible ? transcript.answer : '';
  $('toggle').textContent = visible ? '返回互动页面' : '查看文字回答';
  stage.inert = visible;
  world?.event('covered', visible);
}

$('toggle').onclick = () => textView($('text-view').hidden);
$('restart').onclick = () => requestScene();
$('back').onclick = () => requestScene(undefined, false, places.previous);
$('home').onclick = () => requestScene(undefined, false, places.first);
$('fullscreen').hidden = !document.fullscreenEnabled;
$('fullscreen').onclick = async () => {
  try {
    if (document.fullscreenElement) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch {
    notice('浏览器未允许全屏');
  }
};
document.addEventListener('fullscreenchange', () => {
  $('fullscreen').textContent = document.fullscreenElement ? '退出全屏' : '进入全屏';
});
document.addEventListener('click', e => {
  if (!options.contains(e.target) || e.target.closest('button')) options.open = false;
});
window.addEventListener('blur', () => { options.open = false; });
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') options.open = false;
});

let idleTimer;
function watchIdle(userActivity = true) {
  if (userActivity) agenda?.interrupt();
  clearTimeout(idleTimer);
  idleTimer = setTimeout(() => {
    if (!document.hidden && !pending && !input.value) world?.event('idle', true);
  }, 40000);
}
document.addEventListener('pointerdown', watchIdle);
document.addEventListener('visibilitychange', watchIdle);
input.addEventListener('input', () => {
  world?.event('typing', !!input.value);
  watchIdle();
});

async function showPage(payload, signal, {returning, keepCurrent = false, expected} = {}) {
  const old = world;
  let next;
  if (returning && parked?.page === returning) {
    const saved = parked.world;
    parked = null;
    try {
      await saved.resume(payload.answer);
      next = saved;
    } catch (error) {
      console.warn('将从保存的场景恢复', error.message);
      saved.dispose();
    }
  }
  if (!next) {
    const prepare = page => preparePage(stage, page, signal, text => {
      setDraft([input.value.trim(), text].filter(Boolean).join('\n'));
    }, watchIdle, (frame, fields) => {
      if (world?.frame === frame && !world.replayIncomplete) places.saveFields(fields);
    }, userId, frame => world?.frame === frame && !pending && !stage.inert && !document.hidden);
    try {
      next = await prepare(payload);
    } catch (error) {
      if (returning || signal.aborted || !payload.changes?.length) throw error;
      // 仅在独立的候选沙箱中恢复。失败时丢弃该实例，防止展示半完成的页面。
      console.warn('恢复页面修改失败', error.message);
      const index = error.restoringIndex;
      if (Number.isInteger(index) && index > 0 && index < payload.changes.length) {
        try {
          next = await prepare({...payload, changes:payload.changes.slice(0,index)});
          notice('已恢复前 ' + index + ' 项修改，第 ' + (index+1) + ' 项未能恢复。原存档仍保留');
        } catch (retryError) {
          if (signal.aborted) throw retryError;
        }
      }
      if (!next) {
        next = await prepare({...payload, changes:[]});
        notice('未能恢复此场景的局部修改，已打开原页面');
      }
      // 后续操作不能追加到已知无法重放的记录，也不能用残缺页面的字段覆盖原草稿。
      next.replayIncomplete = true;
    }
  }
  let verified = 0;
  if (expected?.length) {
    const receipt = await next.request('verify', expected);
    if (!receipt.ok || receipt.verified !== expected.length) {
      next.dispose();
      throw new Error(receipt.error || '新地点未通过核验');
    }
    verified = receipt.verified;
  }
  if (signal.aborted) { next.dispose(); throw new Error('已取消'); }
  const source = old?.frame || $('arrival');
  if (old) {
    source.style.zIndex = '1';
    source.inert = true;
  }
  if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
    const fade = source.animate([{opacity: 1}, {opacity: 0}], {duration: 330, fill: 'forwards'});
    signal.addEventListener('abort', () => fade.cancel(), {once:true});
    await fade.finished.catch(() => {});
    fade.cancel();
  }
  if (signal.aborted) {
    next.dispose();
    source.style.zIndex = '';
    source.inert = false;
    throw new Error('已取消');
  }
  // 只有候选场景真正就绪后才移动当前位置。最多保留一个暂停的实例。
  if (keepCurrent && old && !old.replayIncomplete) {
    parked?.world.dispose();
    old.event('thinking', false);
    old.suspend();
    parked = {page:places.current, world:old};
  } else {
    old?.dispose();
    if (returning || payload !== places.current) {
      parked?.world.dispose();
      parked = null;
    }
  }
  world = next;
  $('arrival').hidden = true;
  return verified;
}

async function goBack(id, answer, signal) {
  const page = places.find(id);
  if (!page) throw new Error('没有找到要返回的场景');
  await showPage({...page, answer}, signal, {returning:page});
  places.resume(page, answer);
  transcript = {answer};
  return {ok:true, restored:page.id};
}

async function execute(command, signal) {
  const {type, payload, version} = command;
  if (version && world?.version !== version) throw new Error('世界已切换');
  if (type === 'host' && version && agenda) return agenda.host(payload.action);
  if (type === 'inspect' && version) return world.request(type, payload);
  if (type !== 'apply') throw new Error('无效操作');
  if (payload.scene.html) {
    const verified = await showPage(payload, signal, {keepCurrent:!!version, expected:payload.scene.expected});
    places.arrive(payload, world.info, !version);
    return {ok:true, verified};
  }
  if (!version) throw new Error('请先创建完整页面');
  if (payload.scene.return_to) return goBack(payload.scene.return_to, payload.answer, signal);
  const tests = payload.scene.probes;
  if (tests?.length) {
    if (world.replayIncomplete || places.current.full) return {ok:false, error:'需要完整可恢复的存档'};
    const check = await testInteractions(stage, places.current, payload, signal);
    if (signal.aborted || world?.version !== version) throw new Error('页面已中断或切换');
    if (!check.ok || check.tested !== tests.length) {
      return {ok:false, reason:'probe_failed', rejected:true, retryable:true, error:check.error};
    }
  }
  const {info, transient = [], ...result} = await world.request('apply', {
    answer:payload.answer, ops:payload.scene.ops, expected:payload.scene.expected, probes:tests, binding:payload.scene.binding,
  });
  if (result.ok) {
    if (tests) result.tested = tests.length;
    const edits = payload.scene.ops.filter((_,i) => !transient.includes(i));
    if (world.replayIncomplete && edits.length) {
      notice('场景尚未完整恢复，本次修改只在当前页面有效。原存档仍保留');
    }
    places.update(payload.answer, world.replayIncomplete ? [] : edits, info, payload.scene.binding, tests);
    const components = payload.scene.ops.flatMap((op,index) =>
      op.binding && !transient.includes(index) ? [{index,binding:op.binding}] : []);
    if (components.length) result.components = components;
  }
  return result;
}

function runTurn(request, signal) {
  return new Promise((resolve, reject) => {
    const url = new URL('/scene/ws', location.href);
    url.protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(url);
    let applying = false, applied = false, submitted = false;
    signal.addEventListener('abort', () => socket.close(), {once: true});
    socket.onopen = () => {
      socket.send(JSON.stringify(request));
      submitted = true;
    };
    // 断线时先等当前操作结算。已执行的动作即使丢了 done，也不能引导用户重复提交。
    function disconnected() {
      if (applying) return;
      if (applied || (submitted && request.message)) resolve({unconfirmed:true, applied});
      else reject(new Error('交互连接已关闭'));
    }
    socket.onclose = disconnected;
    socket.onmessage = async event => {
      if (signal.aborted) return;
      const command = JSON.parse(event.data);
      if (command.type === 'done') return resolve(command);
      applying = command.type === 'apply';
      let result;
      try {
        result = await execute(command, signal);
      } catch (error) {
        result = {ok: false, error: error.message};
      }
      if (result.ok && applying) {
        applied = true;
        if (!world?.replayIncomplete) places.saveFields(world?.fields);
        transcript = {answer:command.payload.answer};
        await places.commit();
        result.active = places.current?.id;
        if (command.payload.scene.binding) result.binding = world?.binding;
        result.persisted = !!places.revision && !places.current?.full && !world?.replayIncomplete;
        if (places.revision && places.current) {
          result.place = places.current.id;
          result.revision = places.revision;
        }
      }
      applying = false;
      if (signal.aborted || socket.readyState !== WebSocket.OPEN) return disconnected();
      socket.send(JSON.stringify({...result, id: command.id, version: command.version}));
    };
  });
}

async function requestScene(text, restore = false, returning = null, submissionId = crypto.randomUUID()) {
  const opening = text === undefined && !returning;
  if (pending && !pending.opening) return;
  agenda?.interrupt();
  pending?.controller.abort();
  const controller = new AbortController();
  const {signal} = controller;
  pending = {controller, opening};
  const timeout = setTimeout(() => controller.abort(), 60000);
  notice();
  textView(false);
  $('arrival').hidden = !!world;
  $('toggle').hidden = true;
  $('restart').disabled = true;
  $('back').hidden = $('home').hidden = true;
  $('submit').disabled = !opening;
  $('composer').setAttribute('aria-busy', 'true');
  function offerRetry() {
    if (text && !input.value) setDraft(text);
    notice(opening ? '未能生成开场' : '这次没收到完整回复', '重试', () => {
      if (input.value === text) setDraft('');
      requestScene(text, restore, null, submissionId);
    });
  }
  try {
    if (returning) {
      await goBack(returning.id, returning.answer, signal);
      await places.commit();
      return;
    }
    if (!world) await places.load(signal);
    if (signal.aborted) return;
    if ((restore || (!world && !opening)) && places.current) {
      if (!await restorePage(signal)) {
        if (!signal.aborted) {
          if (text && !input.value) setDraft(text);
          notice('存档暂时无法打开，已保留原记录', '重新开场', () => requestScene());
        }
        return;
      }
      await places.commit();
      if (opening || signal.aborted) return;
    }
    // 窗口变化后可能在 resize 事件到达前发送下一条消息。
    syncViewport();
    const viewport = {
      width: stage.clientWidth, height: stage.clientHeight, input_space: inputSpace(),
      reduced_motion: matchMedia('(prefers-reduced-motion: reduce)').matches,
    };
    let snapshot;
    if (world && !opening) {
      let report = await world.request('snapshot');
      if (!report.ok && !signal.aborted && await restorePage(signal)) {
        report = await world.request('snapshot');
      }
      if (signal.aborted) throw new Error('已取消');
      if (!report.ok) throw new Error('场景没有及时响应');
      // 开场、自主发言和未写入历史的台词只在当前画面补充一次。
      const caption = !transcript.recorded && transcript.answer
        ? '当前台词 ' + transcript.answer.slice(0, 1600) + '\n' : '';
      snapshot = {version:world.version, revision:places.revision,
        summary:(caption + report.summary).slice(0, 6000), ...places.context(),
        unbound_operations:world.unboundOperations};
      world.event('thinking', true);
    }
    const result = await runTurn({
      user_id: userId, message: text, submission_id:submissionId,
      viewport, world: snapshot, notifications:agenda?.notificationState(),
    }, signal);
    if (pending?.controller !== controller) return;
    if (result.unconfirmed) {
      if (status.hidden) notice(result.applied ? '画面已更新，未收到服务端的最终确认' :
        '连接中断，操作可能已提交。请先查询结果，避免重复写入。');
      return;
    }
    if (result.incomplete) return offerRetry();
    if (result.confirmation && status.hidden) notice(result.confirmation);
    transcript = {answer:result.answer ?? transcript.answer, recorded:result.recorded};
    if (result.applied) places.current.recorded = result.recorded;
    if (!result.applied) {
      const recovered = world && await world.request('recover', {answer: result.answer});
      if (!recovered?.ok) textView(true);
      notice(result.confirmation || '画面未更新，已保留文字回答', '恢复场景', () => requestScene(undefined, true));
    }
  } catch {
    if (pending?.controller !== controller) return;
    if (returning) return notice('没能恢复那处场景，已保留当前画面');
    offerRetry();
  } finally {
    clearTimeout(timeout);
    if (pending?.controller === controller) {
      pending = null;
      if (!world?.replayIncomplete) places.saveFields(world?.fields);
      world?.event('thinking', false);
      $('arrival').hidden = true;
      $('toggle').hidden = !world;
      $('back').hidden = !world || !places.previous;
      $('home').hidden = !world || places.length < 3;
      $('restart').disabled = $('submit').disabled = false;
      $('composer').setAttribute('aria-busy', 'false');
      watchIdle(false);
      agenda?.poke();
    }
  }
}

$('composer').onsubmit = event => {
  event.preventDefault();
  const text = input.value.trim();
  if (!text) return input.focus();
  if (!userId) return location.assign('/scene?user_id=' + encodeURIComponent(text));
  if (pending && !pending.opening) return;
  setDraft('');
  requestScene(text);
};
input.onkeydown = e => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    $('composer').requestSubmit();
  }
};

function enableDictation() {
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!Recognition) return;
  const button = $('dictate');
  button.hidden = false;
  const recognition = new Recognition();
  recognition.lang = 'zh-CN';
  recognition.onresult = e => setDraft(input.value + e.results[0][0].transcript);
  recognition.onerror = e => {
    notice(e.error === 'not-allowed' ? '需要麦克风权限才能使用语音输入' : '没有听清，请再试一次');
  };
  recognition.onend = () => button.setAttribute('aria-pressed', 'false');
  recognition.onspeechend = () => recognition.stop();
  button.onclick = () => {
    if (button.getAttribute('aria-pressed') === 'true') return recognition.stop();
    recognition.start();
    button.setAttribute('aria-pressed', 'true');
  };
}

if (userId) {
  $('identity').textContent = userId;
  $('back-debug').href = '/?user_id=' + encodeURIComponent(userId);
  options.hidden = false;
  enableDictation();
  agenda = connectAgenda(userId, () => world, places,
    () => !pending && !stage.inert && !world?.frame.inert,
    text => notice(text), answer => { transcript = {answer}; });
  requestScene(undefined, true);
} else {
  document.body.classList.add('choose');
  input.maxLength = 128;
  input.placeholder = '输入用户 ID，开始对话';
  input.setAttribute('aria-label', '用户 ID');
  input.focus();
}
