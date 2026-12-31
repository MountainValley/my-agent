import {createOperations} from './operations.js';
import {installRuntime} from './runtime.js';
import {createGeometry} from './geometry.js';
import {createRenderer} from './renderer.js';
import {observeDrawing} from './observation.js';
import {installWorkspace} from './workspace.js';
import {createBehaviors} from './behaviors.js';
import {prepareChecks} from './verification.js';
import {persistentEdits} from './places.js';

export function inputSpace() {
  const bottom = document.getElementById('stage').getBoundingClientRect().bottom;
  return Math.max(0, Math.ceil(bottom - document.querySelector('footer').getBoundingClientRect().top + 12));
}

// 新世界在旧画面后面准备好。准备失败或用户打断时仅丢弃候选页。
export function preparePage(stage, page, signal, onDraft, onActivity, onFields, userId, canWrite, isolated=false) {
  const frame = document.createElement('iframe');
  frame.sandbox = 'allow-scripts';
  frame.title = '助手生成的互动页面';
  frame.className = 'preparing';
  frame.inert = true;
  if (isolated) frame.style.cssText = 'opacity:0;pointer-events:none';
  frame.referrerPolicy = 'no-referrer';
  frame.allow = "camera 'none'; microphone 'none'; geolocation 'none'; clipboard-read 'none'; clipboard-write 'none'; fullscreen 'none'; autoplay 'none'";
  const answer = JSON.stringify(page.answer).replaceAll('<', '\\u003c');
  // 应用标识留在宿主。每个定义只取得本实例内、限定操作名的路由。
  const routes = new Map();
  function route(op, pending) {
    const {binding,route:ignored, ...action} = op;
    if (!binding) return action;
    const key = crypto.randomUUID();
    routes.set(key,{binding,uses:new Set(action.uses || [])});
    pending?.push(key);
    return {...action,route:key};
  }
  const restored = JSON.stringify({fields:page.fields || {}, changes:(page.changes || []).map(op=>route(op)),
    inactive:page.inactive || [], restricted:page.restricted || [], isolated})
    .replaceAll('<', '\\u003c');
  const source = `<!doctype html><html><head><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline';
      style-src 'unsafe-inline'; img-src data: blob:; media-src data: blob:;
      font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'; object-src 'none'">
    <meta name="referrer" content="no-referrer">
    <style>
      :root{--input-space:${inputSpace()}px;--usable-height:calc(100dvh - var(--input-space))}
      body{margin:0;min-height:100dvh} [data-answer]{white-space:pre-wrap;overflow-wrap:anywhere}
      :where([data-answer]){max-height:22dvh;overflow-y:auto}
      :where([data-object] > svg, svg[data-object]){overflow:visible}
    </style>
    <script>(${installRuntime})(${answer}, ${createGeometry}, ${createRenderer},
      ${observeDrawing}, ${installWorkspace}, ${prepareChecks}, ${createBehaviors}, ${restored})</script>` + page.scene.html;

  return new Promise((resolve, reject) => {
    let port, ready = false, sequence = 0;
    const requests = new Map();
    let version = crypto.randomUUID();
    let fields = page.fields;
    let binding = page.binding || page.scene.binding;
    const unbound = new Set();
    const invoke = createOperations(userId,
      () => ready && frame.isConnected && !frame.inert && canWrite(frame));

    async function onInvoke(call) {
      const reply = {type:'invoke-result', id:call.id};
      if (isolated) {
        // 恢复阶段提供空读结果，测试交互期间的任何业务调用都使测试无效。
        if (ready) reply.error = '交互测试不能访问业务数据';
        else reply.payload = {rows:[],count:0,more:false};
        return port.postMessage(reply);
      }
      const selected = call.route && routes.get(call.route);
      const current = call.route ? selected?.binding : binding;
      try {
        if (call.route && !selected?.uses.has(call.name)) throw new Error('未授权的组件操作');
        if (frame.hidden) throw new Error('场景已暂停');
        if (!current && unbound.size < 6 && typeof call.name === 'string' &&
            /^[a-zA-Z][a-zA-Z0-9_]{0,62}$/.test(call.name)) unbound.add(call.name);
        reply.payload = await invoke(current, call);
        if ((call.route ? routes.get(call.route)?.binding : binding) !== current) throw new Error('应用版本已变更');
      } catch (error) {
        reply.error = error.message;
      }
      if (frame.isConnected) port.postMessage(reply);
    }
    const timer = setTimeout(() => fail('页面准备超时'), 6000);
    const resize = new ResizeObserver(() => port?.postMessage({type: 'resize', payload: inputSpace()}));

    function dispose() {
      clearTimeout(timer);
      signal.removeEventListener('abort', abort);
      window.removeEventListener('message', handshake);
      resize.disconnect();
      port?.close();
      for (const complete of requests.values()) complete({ok: false, error: '世界已关闭'});
      frame.remove();
    }
    function fail(reason, restoringIndex) {
      dispose();
      reject(Object.assign(new Error(reason), {restoringIndex}));
    }
    function abort() { fail('用户中断'); }
    function request(type, payload) {
      return new Promise(resolve => {
        const id = ++sequence;
        const previous = binding;
        const pending = [];
        if (type === 'apply') payload = {...payload, ops:payload.ops.map(op=>route(op,pending))};
        if (type === 'apply' && payload.binding) {
          const {binding:next, ...rest} = payload;
          if (previous && (next.workspace !== previous.workspace || next.app !== previous.app)) {
            for (const key of pending) routes.delete(key);
            return resolve({ok:false, error:'切换应用需要独立页面'});
          }
          binding = next;
          payload = rest;
        }
        const timer = setTimeout(() => {
          requests.get(id)?.({ok: false, retryable:false, error: '页面没有及时回应'});
        }, (type === 'apply' || type === 'activity') ? 11500 : type === 'probe' ? 4000 : 2000);
        requests.set(id, result => {
          clearTimeout(timer);
          requests.delete(id);
          if (type === 'apply' && !result.ok) {
            binding = previous;
            for (const key of pending) routes.delete(key);
          }
          resolve(result);
        });
        port.postMessage({type, id, payload});
      });
    }
    function event(name, value) {
      port.postMessage({type: 'event', payload: {name, value}});
    }
    function suspend() {
      event('suspend', true);
      frame.inert = true;
      frame.hidden = true;
      frame.style.zIndex = '';
    }
    async function resume(answer) {
      frame.classList.add('preparing');
      frame.hidden = false;
      frame.getBoundingClientRect();
      const result = await request('resume', {answer});
      if (!result.ok) throw new Error(result.error);
      version = crypto.randomUUID();
      frame.inert = false;
      frame.classList.remove('preparing');
    }
    function handshake(e) {
      if (e.source !== frame.contentWindow || e.origin !== 'null' ||
          e.data !== 'scene-port' || !e.ports.length) return;
      window.removeEventListener('message', handshake);
      port = e.ports[0];
      port.onmessage = ({data}) => {
        if (!frame.isConnected) return;
        if (data.invoke) return onInvoke(data.invoke);
        if (data.id) return requests.get(data.id)?.(data);
        if (ready && (isolated || frame.inert)) return;
        if (ready && data.fields) {
          fields = data.fields;
          return onFields(frame, fields);
        }
        if (ready && data.active) return onActivity();
        if (ready && typeof data.draft === 'string') return onDraft(data.draft);
        if (ready) return;
        if (data.ready === false) return fail(data.error || '页面没有可见内容',data.restoringIndex);
        if (!data.ready) return;
        ready = true;
        clearTimeout(timer);
        signal.removeEventListener('abort', abort);
        resize.observe(document.querySelector('footer'));
        resize.observe(stage);
        frame.inert = isolated;
        frame.classList.remove('preparing');
        resolve({get version() { return version; }, get binding() { return binding; },
          get unboundOperations() { return binding ? [] : [...unbound]; },
          frame, info:data.info, get fields() { return fields; },
          request, event, suspend, resume, dispose});
      };
    }
    if (signal.aborted) return abort();
    signal.addEventListener('abort', abort, {once: true});
    window.addEventListener('message', handshake);
    stage.append(frame);
    // 先完成父文档布局。否则 srcdoc 的首段脚本可能读到 0 × 0，产生空白 Canvas。
    frame.getBoundingClientRect();
    frame.srcdoc = source;
  });
}

// 仅在不接通宿主能力的临时文档测试刷新后交互，不能改变当前文档或触发真实业务请求。
export async function testInteractions(stage, page, payload, signal) {
  const preview = {...page, answer:payload.answer, fields:{},
    changes:[...page.changes || [], ...persistentEdits(payload.scene.ops)]};
  const ignore = () => {};
  let copy;
  try {
    copy = await preparePage(stage, preview, signal, ignore, ignore, ignore, '', () => false, true);
    if (signal.aborted) throw new Error('中断');
    signal.addEventListener('abort', copy.dispose, {once:true});
    return await copy.request('probe', payload.scene.probes);
  } catch {
    return {ok:false,error:'未能在独立副本恢复拟保存的页面'};
  } finally {
    if (copy) {
      signal.removeEventListener('abort', copy.dispose);
      copy.dispose();
    }
  }
}
