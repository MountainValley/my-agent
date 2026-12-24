// 以函数源码注入独立来源的 iframe，不依赖宿主全局变量。
export function installRuntime(initialAnswer, createGeometry, createRenderer, observeDrawing, installWorkspace, saved) {
  const channel = new MessageChannel();
  const send = channel.port1.postMessage.bind(channel.port1);
  parent.postMessage('scene-port', '*', [channel.port2]);
  const objects = new Map(), actions = new Map(), listeners = new Map();
  const state = Object.create(null);
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let answer = initialAnswer;
  let paused = [];
  let landmarks = [];
  let ready = false;
  let restoring = saved.changes.length > 0;
  let refreshFields;
  let effects;
  const errorText = error => String(error?.message || error).slice(0, 320);

  function on(event, fn) {
    if (!listeners.has(event)) listeners.set(event, new Set());
    const handlers = listeners.get(event);
    handlers.add(fn);
    return () => handlers.delete(fn);
  }

  function emit(event, detail) {
    const handlers = listeners.get(event);
    for (const fn of handlers || []) {
      const retire = error => { handlers.delete(fn); report(error); };
      try { Promise.resolve(fn(detail)).catch(retire); }
      catch (err) { retire(err); }
    }
    return Boolean(handlers?.size);
  }

  function registerObject(name, value, description = '') {
    if (!name || value == null) throw new Error('对象需要名字和值');
    if (typeof value === 'string') value = target(value);
    objects.set(name, {value, description});
    return value;
  }

  function getObject(name) {
    if (typeof name !== 'string') return name;
    const ref = objects.get(name);
    if (ref) {
      if (!(ref.value instanceof Element) || ref.value.isConnected) return ref.value;
      objects.delete(name);
    }
    const node = document.getElementById(name) ||
      document.querySelector('[data-object="' + CSS.escape(name) + '"]');
    if (node) return node;
    try { return document.querySelector(name); } catch { return null; }
  }

  function target(name) {
    const el = getObject(name);
    if (!(el instanceof Element)) throw new Error('未找到元素 ' + name);
    return el;
  }

  function registerAction(name, fn, description = '') {
    if (!name || typeof fn !== 'function') throw new Error('动作需要名字和函数');
    actions.set(name, {fn, description});
  }

  let issue = '', layoutFrame;
  function report(error) {
    issue = errorText(error);
    if (!ready) send({ready: false, error: issue});
  }
  const geometry = createGeometry(target);
  const renderer = createRenderer(reduced, report);
  const drawing = observeDrawing();

  function addLayer(name, draw) {
    return registerObject(name, renderer.addLayer(name, draw), 'Canvas 图层');
  }

  function scheduleLayout() {
    if (layoutFrame) return;
    layoutFrame = requestAnimationFrame(() => {
      layoutFrame = 0;
      geometry.layout();
      emit('resize', geometry.bounds());
    });
  }
  window.addEventListener('resize', scheduleLayout);

  function validate() {
    if (document.getElementsByTagName('*').length > 800) throw new Error('页面节点过多，请精简到 800 个以内');
    const loops = document.getAnimations().filter(a =>
      a.playState === 'running' && a.effect?.getTiming().iterations === Infinity);
    for (const loop of loops.slice(24)) loop.pause();
    geometry.layout();
    // 仅检查页面明确要求已有内容的画布。允许空白输入区和延迟绘制。
    for (const canvas of document.querySelectorAll('canvas[data-require-content]')) {
      if (canvas.getClientRects().length && (!canvas.width || !canvas.height || drawing.pixels(canvas) === '')) {
        throw new Error('画布空白，请检查尺寸及绘制时机 ' + canvas.id);
      }
    }
  }

  // 新一轮、运行失败或超时可中断通过 fx 创建的临时效果，不重置世界本身。
  function createEffects() {
    const controller = new AbortController();
    const {signal} = controller;
    function cleanup(fn) {
      if (signal.aborted) fn();
      else signal.addEventListener('abort', fn, {once: true});
    }
    function later(fn, ms) {
      if (restoring) return;
      const timer = setTimeout(fn, ms);
      cleanup(() => clearTimeout(timer));
    }
    function wait(ms) {
      if (restoring) return Promise.resolve();
      return new Promise((resolve, reject) => {
        later(resolve, ms);
        cleanup(() => reject(new Error('动作已中断')));
      });
    }
    async function animate(node, frames, duration = 500) {
      if (restoring) return;
      signal.throwIfAborted();
      if (!Array.isArray(frames) || !frames.length) throw new Error('需要动画关键帧');
      const el = target(node);
      const ms = reduced.matches ? 0 : Math.min(8000, Math.max(0, duration));
      if (!ms) return;
      if (frames.length > 60) throw new Error('动画关键帧超过 60 个，请缩短');
      // 混合透明度与位移时也要保留原有布局变换。
      const groups = [[], []];
      for (const frame of frames) {
        const move = {}, paint = {};
        for (const [key, value] of Object.entries(frame)) {
          if (['offset', 'easing'].includes(key)) move[key] = paint[key] = value;
          else if (['transform','translate','rotate','scale'].includes(key)) move[key] = value;
          else if (key !== 'composite') paint[key] = value;
        }
        groups[0].push(move);
        groups[1].push(paint);
      }
      const animations = [];
      const cancel = () => animations.forEach(a => a.cancel());
      try {
        for (const [i, keys] of groups.entries()) {
          if (!keys.some(k => Object.keys(k).some(name => !['offset','easing'].includes(name)))) continue;
          const animation = el.animate(keys, {
            duration: ms, fill: 'both', composite: i === 0 ? 'add' : 'replace',
          });
          animations.push(animation);
          if (i === 0) {
            const limit = geometry.constrain(el, animation, ms);
            if (limit) animations.push(limit);
          }
        }
        for (const animation of animations) animation.effect.updateTiming({easing: 'ease-in-out'});
        cleanup(cancel);
        await Promise.all(animations.map(a => a.finished));
      } catch (error) {
        if (!signal.aborted) throw error;
      } finally {
        signal.removeEventListener('abort', cancel);
        cancel();
      }
    }
    return {
      signal, wait, later, animate, cleanup,
      layer(name, draw) {
        const canvas = addLayer(name, draw);
        cleanup(() => canvas.remove());
        return canvas;
      },
      listen(node, event, fn) { getObject(node).addEventListener(event, fn, {signal}); },
      cancel() { controller.abort(); },
    };
  }
  effects = createEffects();

  function perform(name, args = {}) {
    const action = actions.get(name);
    if (!action) throw new Error('未注册动作 ' + name);
    return action.fn(args, effects, api);
  }

  function draft(text) {
    if (navigator.userActivation && !navigator.userActivation.isActive) return;
    if (typeof text === 'string' && text.trim()) send({draft: text.trim().slice(0, 2000)});
  }

  const api = Object.freeze({
    get answer() { return answer; },
    get restoring() { return restoring; },
    get bounds() { return geometry.bounds(); },
    place: geometry.place,
    fit: node => geometry.fit(target(node)),
    state, on, draft, registerObject, getObject, registerAction, perform, addLayer,
  });
  Object.defineProperty(window, 'scene', {value: api});

  function describe(value) {
    const seen = new WeakSet();
    try {
      return JSON.stringify(value, (_, v) => {
        if (v instanceof Element) return v.tagName + '#' + v.id;
        if (typeof v === 'function') return '[function]';
        if (v && typeof v === 'object') {
          if (seen.has(v)) return '[…]';
          seen.add(v);
        }
        return v;
      }) || '';
    } catch { return ''; }
  }

  function snapshot() {
    const names = new Map();
    for (const [name, ref] of objects) {
      if (getObject(name) != null) names.set(name, ref.description || ref.value.tagName || 'object');
    }
    for (const node of document.querySelectorAll('body [data-object],body [id]')) {
      const name = node.dataset.object || node.id;
      if (!names.has(name)) names.set(name, node.tagName);
    }
    const entries = map => [...map].map(([name, desc]) => name + ':' + String(desc).slice(0, 120)).join(', ');
    return [
      '可用范围 ' + describe(geometry.bounds()) + (issue ? ' 最近错误 ' + issue : ''),
      drawing.read(),
      '可直接 call 的动作 ' + (entries(new Map([...actions].map(([k, v]) => [k, v.description]))).slice(0, 1400) || '无'),
      '状态 ' + describe(state).slice(0, 960),
      '对象 ' + entries(names).slice(0, 1650),
      '画面文字 ' + document.body.innerText.slice(0, 850),
      '事件 ' + [...listeners.keys()].join(', ').slice(0, 200),
    ].join('\n').slice(0, 6000);
  }

  function placeInfo() {
    const title = document.body.dataset.place || document.title || '';
    const objects = new Set();
    for (const node of document.querySelectorAll('[data-actor],[data-object],body [id]')) {
      if (node.closest('defs,script,style')) continue;
      const name = node.dataset.object || node.id || node.getAttribute('aria-label');
      if (name) objects.add(name);
      if (objects.size >= 32) break;
    }
    const appearance = document.body.dataset.appearance || '';
    return {title:title.trim().slice(0,64), objects:[...objects].join(', ').slice(0,360),
      appearance:appearance.slice(0,180)};
  }

  function inspect({kind, target: name, offset = 0}) {
    let source;
    if (kind === 'action') source = actions.get(name)?.fn.toString();
    else if (kind === 'drawing') source = drawing.read(name ? getObject(name) : undefined) || '尚未操作绘图区';
    else if (kind === 'world') source = document.body.innerHTML;
    else {
      const obj = getObject(name);
      if (obj instanceof Element) {
        const {x, y, width, height} = obj.getBoundingClientRect();
        const {position, transform, transformOrigin} = getComputedStyle(obj);
        const bounds = geometry.bounds(obj);
        const clipped = x < bounds.left || y < bounds.top || x + width > bounds.right || y + height > bounds.bottom;
        source = describe({x, y, width, height, position, transform, transformOrigin, bounds, clipped}) + '\n' + obj.outerHTML;
        if (obj instanceof HTMLCanvasElement) source = drawing.read(obj) + '\n' + source;
        if (obj.shadowRoot) source += '\n' + obj.shadowRoot.textContent.trim().slice(-1500);
      } else if (obj != null) source = describe(obj);
    }
    if (source == null) throw new Error('找不到 ' + name);
    const start = Math.max(0, Number(offset) || 0);
    return {source: source.slice(start, start + 5000), length: source.length};
  }

  // 动态实现只在本沙箱内编译，不向父页面暴露可执行函数。
  function compile(code) {
    if (!code?.trim()) throw new Error('缺少动作函数体');
    const key = '__action_' + Math.random().toString(36).slice(2);
    const script = document.createElement('script');
    script.textContent = 'window.' + key + '=async function(args,fx,scene){\n' + code + '\n}';
    document.head.append(script);
    script.remove();
    const fn = window[key];
    delete window[key];
    if (typeof fn !== 'function') throw new Error('动作代码语法错误');
    return fn;
  }

  function edit(op, undo) {
    const node = target(op.target || (op.op === 'create' ? 'body' : ''));
    if (node === document.documentElement || node === document.head ||
        (node === document.body && op.op !== 'create' && op.op !== 'update')) {
      throw new Error('不能局部替换整个页面');
    }
    if (op.op === 'remove') {
      node.remove();
      return;
    }
    if (op.op === 'update') {
      const old = new Map(['style', ...Object.keys(op.attrs || {})].map(k => [k, node.getAttribute(k)]));
      undo.push(() => {
        for (const [k,v] of old) {
          if (v == null) node.removeAttribute(k);
          else node.setAttribute(k,v);
        }
      });
      if (op.text != null && node !== document.body) node.textContent = op.text;
      Object.assign(node.style, op.style);
      for (const [key, value] of Object.entries(op.attrs || {})) {
        if (value == null) node.removeAttribute(key);
        else node.setAttribute(key, value);
      }
      return;
    }
    const range = document.createRange();
    range.selectNodeContents(op.op === 'create' ? node : node.parentElement);
    const fragment = range.createContextualFragment((op.html || '').trim());
    const child = fragment.firstElementChild;
    if (!child || fragment.childElementCount !== 1 || fragment.querySelector('script')) {
      throw new Error('局部 HTML 应为单个无 script 节点，行为请用 define');
    }
    if (child.getElementsByTagName('*').length > 300) throw new Error('单个组件节点过多，请精简');
    if (op.op === 'create') node.append(child);
    else {
      if (node.id && !child.id) child.id = node.id;
      if (node.dataset.object && !child.dataset.object) child.dataset.object = node.dataset.object;
      node.replaceWith(child);
      for (const ref of objects.values()) if (ref.value === node) ref.value = child;
    }
    if (op.name) registerObject(op.name, child, op.description);
    if (child.matches('[data-actor]') || (op.name && !child.ownerSVGElement &&
        ['fixed', 'absolute'].includes(getComputedStyle(child).position) && child.offsetHeight < innerHeight * .85)) {
      child.setAttribute('data-actor', '');
      geometry.fit(child);
    }
  }

  async function run(op, fx, undo) {
    if (op.after_ms) await fx.wait(op.after_ms);
    fx.signal.throwIfAborted();
    switch (op.op) {
      case 'call': return perform(op.name, op.args);
      case 'animate': return fx.animate(op.target, op.keyframes, op.duration);
      case 'define': {
        if (!op.name) throw new Error('缺少动作名');
        const fn = compile(op.code);
        if (op.run !== false) await fn(op.args || {}, fx, api);
        if (op.retain !== false && !fx.signal.aborted) registerAction(op.name, fn, op.description);
        return;
      }
      case 'create': case 'update': case 'replace': case 'remove': return edit(op, undo);
      default: throw new Error('未知操作');
    }
  }

  // 只记录本次 DOM 增删，失败时按相反顺序放回原节点，保留原有监听器和画布内容。
  function checkpoint() {
    const undo = [];
    const oldObjects = [...objects].map(([k,v]) => [k, {...v}]);
    const oldActions = [...actions];
    const oldListeners = new Map([...listeners].map(([event, fns]) => [event, new Set(fns)]));
    let oldState;
    try { oldState = structuredClone(state); } catch { /* 自定义对象可能含函数 */ }
    const record = records => {
      for (const change of records) {
        if (undo.length >= 500) break;
        undo.push(() => {
          const {target, nextSibling} = change;
          for (const child of change.addedNodes) if (child.parentNode === target) child.remove();
          const anchor = nextSibling?.parentNode === target ? nextSibling : null;
          for (const child of change.removedNodes) target.insertBefore(child, anchor);
        });
      }
    };
    const observer = new MutationObserver(record);
    observer.observe(document.body, {childList:true, subtree:true});
    return {
      undo,
      stop() { observer.disconnect(); },
      rollback() {
        record(observer.takeRecords());
        observer.disconnect();
        for (const restore of undo.reverse()) {
          try { restore(); } catch (error) { report(error); }
        }
        objects.clear();
        for (const [k,v] of oldObjects) objects.set(k,v);
        actions.clear();
        for (const [k,v] of oldActions) actions.set(k,v);
        for (const [event, fns] of listeners) {
          for (const fn of fns) if (!oldListeners.get(event)?.has(fn)) fns.delete(fn);
        }
        if (oldState) {
          for (const key of Object.keys(state)) delete state[key];
          Object.assign(state, oldState);
        }
      },
    };
  }

  // 旧页面可能把开场白直接画在底部，后续台词先找一块不遮住原文字的区域。
  function positionCaption(line) {
    line.style.top = '';
    line.style.bottom = 'var(--input-space)';
    const r = line.getBoundingClientRect();
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    let lower = 0, upper = 0;
    for (let i = 0; i < 100 && walker.nextNode(); i++) {
      const text = walker.currentNode;
      if (!text.data.trim() || line.contains(text) || text.parentElement.closest('script, style')) continue;
      range.selectNodeContents(text);
      const box = range.getBoundingClientRect();
      if (!box.width || box.right <= r.left || box.left >= r.right) continue;
      if (box.bottom > r.top && box.top < r.bottom) lower++;
      if (box.top < r.height + 20 && box.bottom > 16) upper++;
    }
    if (lower > upper) {
      line.style.bottom = 'auto';
      line.style.top = '16px';
    }
  }

  let fallback;
  function present(opening) {
    const slots = document.querySelectorAll('[data-answer]');
    slots.forEach(node => {
      node.textContent = answer;
      if (node === fallback) positionCaption(node);
      if (node.scrollHeight > node.clientHeight) {
        node.style.pointerEvents = 'auto';
        node.scrollTop = 0;
      }
    });
    if (emit('reply', answer) || opening || slots.length || !answer) return;
    // 对没有提供说话位置的自由画面，保留可读的对话出口。
    const line = document.createElement('output');
    line.setAttribute('data-answer', '');
    line.style.cssText = 'position:fixed;z-index:2147483646;bottom:var(--input-space);left:50%;transform:translateX(-50%);box-sizing:border-box;max-width:94vw;width:max-content;max-height:32vh;overflow:auto;padding:10px 18px;background:#101219db;color:white;font:16px/1.65 system-ui;border-radius:16px;white-space:pre-wrap';
    line.textContent = answer;
    document.body.append(line);
    fallback = line;
    positionCaption(line);
  }

  async function apply(payload) {
    issue = '';
    const old = answer;
    answer = payload.answer;
    // 纯对话不依赖先前组件的状态。异常的 reply 监听器会被自动注销。
    if (!payload.ops.length) {
      present(false);
      geometry.layout();
      return {ok:true};
    }
    let completed = 0;
    const fx = effects;
    const transaction = checkpoint();
    let timer;
    try {
      const timeout = new Promise((_, reject) => {
        timer = setTimeout(() => reject(new Error('动作超时')), 9500);
      });
      for (const op of payload.ops) {
        await Promise.race([run(op, fx, transaction.undo), timeout]);
        fx.signal.throwIfAborted();
        completed++;
      }
      present(false);
      await new Promise(resolve => setTimeout(resolve, 45));
      validate();
      if (issue) throw new Error(issue);
      refreshFields?.();
      return {ok: true, info:placeInfo()};
    } catch (error) {
      answer = old;
      fx.cancel();
      if (effects === fx) effects = createEffects();
      transaction.rollback();
      const failed = payload.ops[completed];
      if (failed?.op === 'call') actions.delete(failed.name);
      issue = errorText(error);
      return {ok:false, error:issue, completed, rolledBack:true, summary:snapshot()};
    } finally {
      transaction.stop();
      clearTimeout(timer);
    }
  }

  channel.port1.onmessage = async ({data}) => {
    const {type, id, payload} = data;
    try {
      if (type === 'resize') {
        document.documentElement.style.setProperty('--input-space', payload + 'px');
        return scheduleLayout();
      }
      if (type === 'event') {
        if (payload.name === 'covered') return renderer.cover(payload.value);
        if (payload.name === 'suspend') {
          effects.cancel();
          renderer.cover(true);
          landmarks = [...document.querySelectorAll('[data-landmark]')];
          for (const media of document.querySelectorAll('audio, video')) media.pause();
          paused = document.getAnimations().filter(a => a.playState === 'running');
          for (const animation of paused) animation.pause();
          return;
        }
        emit(payload.name, payload.value);
        return;
      }
      if (type === 'snapshot') {
        // 先释放上轮临时对象，避免提交刚刚过期的目标。
        effects.cancel();
        effects = createEffects();
        send({id, ok:true, summary:snapshot()});
      }
      if (type === 'inspect') send({id, ok: true, ...inspect(payload)});
      if (type === 'apply') send({id, ...await apply(payload)});
      if (type === 'resume') {
        // 等 iframe 离开 display:none。恢复第一帧之前 getClientRects 可能暂时为空。
        await new Promise(resolve => {
          const timer = setTimeout(resolve, 100);
          requestAnimationFrame(() => { clearTimeout(timer); resolve(); });
        });
        if (!document.body?.childElementCount && !document.body?.innerText.trim()) {
          throw new Error('场景内容已失效');
        }
        effects = createEffects();
        for (const animation of paused) if (animation.playState === 'paused') animation.play();
        paused = [];
        renderer.cover(false);
        answer = payload.answer;
        present(false);
        validate();
        if (landmarks.some(node => !node.isConnected || getComputedStyle(node).display === 'none')) {
          throw new Error('原场景的关键物件已丢失');
        }
        send({id, ok:true});
      }
      if (type === 'recover') {
        answer = payload.answer;
        present(false);
        geometry.layout();
        send({id, ok:true});
      }
    } catch (error) { send({id, ok: false, error: errorText(error)}); }
  };
  document.addEventListener('click', e => {
    const button = e.target.closest('[data-draft]');
    if (button && e.isTrusted) draft(button.dataset.draft || button.innerText);
  }, true);
  for (const type of ['pointerdown', 'keydown']) {
    document.addEventListener(type, e => { if (e.isTrusted) send({active: true}); }, true);
  }
  document.addEventListener('DOMContentLoaded', () => setTimeout(async () => {
    try {
      // 先让原文档注册对象和动作，再恢复已确认的修改。候选页面仍在屏幕后面。
      for (const edit of saved.changes) await run(edit, effects, []);
      restoring = false;
      present(true);
      validate();
      ready = Boolean(document.body?.innerText.trim() || document.querySelector('body *:not(script,style)'));
      send({ready, info:placeInfo()});
      if (ready) refreshFields = installWorkspace(send, saved.fields);
    } catch (error) {
      send({ready:false, error:errorText(error)});
    }
  }, 50));
  window.addEventListener('error', e => {
    if (e instanceof ErrorEvent) report(e.message);
    else if (e.target instanceof HTMLImageElement) report('图片加载失败，请检查内嵌内容或直接绘制');
  }, true);
  window.addEventListener('unhandledrejection', e => {
    if (e.reason?.message !== '动作已中断') report(e.reason);
  });
}
