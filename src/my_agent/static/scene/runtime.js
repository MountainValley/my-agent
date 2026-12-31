// 以函数源码注入独立来源的 iframe，不依赖宿主全局变量。
export function installRuntime(initialAnswer, createGeometry, createRenderer, observeDrawing, installWorkspace, prepareChecks, createBehaviors, saved) {
  document.currentScript?.remove();
  const channel = new MessageChannel();
  // 生成页面不接触系统通知。旧页面仍可初始化本地界面。
  Reflect.deleteProperty(window, 'Notification');
  const send = channel.port1.postMessage.bind(channel.port1);
  parent.postMessage('scene-port', '*', [channel.port2]);
  const objects = new Map(), actions = new Map(), listeners = new Map();
  const state = Object.create(null);
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  let answer = initialAnswer;
  let paused = [];
  let landmarks = [];
  let ready = false, invokedDuringTest = false;
  let restoring = saved.changes.length > 0;
  let restoringIndex;
  const temporaryNodes = new WeakSet();
  let refreshFields;
  let effects;
  // 普通动作不能被定时任务调用。只有生成页明确注册的短活动可以在空闲时运行。
  const activities = new Map();
  let environment = {}, world = {}, activityEffects;
  function registerActivity(name, fn, description = '') {
    if (typeof fn !== 'function' || !/^[\p{L}\p{N}_.:-]{1,64}$/u.test(name) ||
        (!activities.has(name) && activities.size >= 32)) throw new Error('无效的自主活动');
    activities.set(name, {fn, description:String(description).slice(0,120)});
  }
  async function activity(msg) {
    if (!msg.action && !msg.answer && msg.kind !== 'state') return;
    if (msg.requires?.some(name => getObject(name) == null)) throw new Error('活动依赖已失效');
    activityEffects?.cancel();
    const fx = activityEffects = createEffects();
    try {
      await transact(fx, 8000, async ({wait, intact}) => {
        if (msg.kind === 'state') {
          const handlers = [...(listeners.get('world') || [])];
          if (!handlers.length) throw new Error('当前场景未订阅状态');
          world = msg.world;
          for (const fn of handlers) await wait(fn(world));
        } else if (msg.action) {
          const item = activities.get(msg.action);
          if (!item) throw new Error('活动已失效');
          await wait(item.fn(msg.args || {},fx,api));
        }
        if (msg.answer) {
          // 沿用当前台词位置。自主活动不能借此触发聊天脚本或改写存档。
          answer = msg.answer;
          present(false, false);
        }
        validate();
        intact();
      });
    } finally {
      fx.cancel();
      if (activityEffects === fx) activityEffects = null;
    }
  }
  const errorText = error => String(error?.message || error).slice(0, 320);

  function on(event, fn) {
    if (!listeners.has(event)) listeners.set(event, new Set());
    const handlers = listeners.get(event);
    handlers.add(fn);
    const off = () => handlers.delete(fn);
    behaviors.own(off);
    return off;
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

  function registerAction(name, fn, description = '', code) {
    if (!name || typeof fn !== 'function') throw new Error('动作需要名字和函数');
    actions.set(name, {fn, description, code});
  }

  let issue = '', layoutFrame;
  function report(error) {
    issue = errorText(error);
    if (!ready) send({ready: false, error: issue, restoringIndex});
  }
  const geometry = createGeometry(target);
  const behaviors = createBehaviors(target, geometry, report);
  const {listen, bindings} = behaviors;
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

  function hasContent() {
    return Boolean(document.querySelector('body *:not(script,style)') || document.body?.innerText.trim());
  }

  function shown(node) {
    return node.isConnected && (node.checkVisibility?.({checkVisibilityCSS:true}) ??
      getComputedStyle(node).display !== 'none');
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
    if (action?.restricted && !restoring) {
      throw Object.assign(new Error('此动作涉及宿主权限，请使用 host'), {reason:'host_only'});
    }
    if (action?.inactive && restoring) return;
    if (!action || action.inactive) throw new Error('未注册动作 ' + name);
    return action.fn(args, effects, api);
  }

  function draft(text) {
    if (navigator.userActivation && !navigator.userActivation.isActive) return;
    if (typeof text === 'string' && text.trim()) send({draft: text.trim().slice(0, 2000)});
  }

  const calls = new Map();
  let nextCall = 0;
  // 只标记真实点击或回车事件中的调用。定时器不能借用浏览器尚未过期的用户激活。
  let interaction, interactionId = 0;
  function activate(event) {
    if (!event.isTrusted || event.repeat || event.isComposing) return;
    if (event.type === 'keydown' && event.key !== 'Enter') return;
    interaction = event;
    interactionId++;
  }
  window.addEventListener('click', activate, true);
  window.addEventListener('keydown', activate, true);
  // 同一实例初始化时只能读。按操作和参数共享一次结果，交付就清空，用户交互永不复用。
  const initialReads = new Map();
  async function invoke(name, args = {}, route) {
    if (saved.isolated && ready) invokedDuringTest = true;
    if (ready) return requestOperation(name, args, route);
    const key = JSON.stringify([route, name, args]);
    if (!initialReads.has(key)) {
      if (initialReads.size >= 32) return requestOperation(name, args, route);
      initialReads.set(key, requestOperation(name, args, route).catch(error => {
        initialReads.delete(key);
        throw error;
      }));
    }
    return structuredClone(await initialReads.get(key));
  }
  function requestOperation(name, args, route) {
    return new Promise((resolve, reject) => {
      if (typeof name !== 'string' || calls.size >= 6) throw new Error('无效调用或请求过多');
      const id = ++nextCall;
      const active = ready && !restoring && interaction?.eventPhase && navigator.userActivation?.isActive;
      send({invoke:{id, name, args, route, interaction:active ? interactionId : null}});
      const timer = setTimeout(() => {
        calls.delete(id);
        reject(new Error('工作区响应超时，请先查询当前数据'));
      }, 25000);
      calls.set(id, result => {
        clearTimeout(timer);
        calls.delete(id);
        if (result.error) reject(new Error(result.error));
        else resolve(result.payload);
      });
    });
  }

  const api = Object.freeze({
    invoke:(name,args)=>invoke(name,args),
    get answer() { return answer; },
    get environment() { return environment; },
    get world() { return world; },
    registerActivity,
    get restoring() { return restoring; },
    get bounds() { return geometry.bounds(); },
    place: geometry.place,
    fit: node => geometry.fit(target(node)),
    state, on, listen, release:behaviors.release, drag:behaviors.drag, panel:behaviors.panel,
    cleanup:behaviors.cleanup, draft, registerObject, getObject, registerAction, perform, addLayer,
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

  // 先去掉当前台词再截取可见文字，给组件内容留出摘要空间。不要改动真实 DOM。
  function sceneText() {
    let text = '\n' + document.body.innerText + '\n';
    for (const slot of document.querySelectorAll('[data-answer]')) {
      if (slot.textContent !== answer || !slot.innerText) continue;
      const line = '\n' + slot.innerText + '\n';
      text = text.includes(line) ? text.replace(line, '\n') : text.replace(slot.innerText, '');
    }
    // 自定义 reply 监听器也可能直接在普通段落里显示台词。
    if (answer) text = text.replace('\n' + answer.trim() + '\n', '\n');
    return text.trim().slice(0, 850);
  }

  // 只为只读检查建立文字索引。写操作仍按明确的对象名、ID 或选择器定位。
  function controls() {
    const result = [];
    for (const el of document.querySelectorAll('button,[role=button],a[href],[aria-label],[aria-labelledby],input,select,textarea,[data-actor]')) {
      if (!el.checkVisibility({opacityProperty:true,visibilityProperty:true})) continue;
      const refs = el.getAttribute('aria-labelledby')?.trim().split(/\s+/)
        .map(id=>document.getElementById(id)?.innerText).filter(Boolean).join(' ');
      const label = (refs || el.getAttribute('aria-label') || el.labels?.[0]?.innerText ||
        (!el.matches('input,select,textarea') && el.innerText) || el.getAttribute('title') || el.placeholder || '').trim();
      const id = el.id || el.dataset.object;
      if (label && label.length<=72) result.push({el,id,label});
      if (result.length>=96) break;
    }
    return result;
  }
  function snapshot(autonomous = false) {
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
      autonomous ? '' : '可直接 call 的动作 ' + (entries(new Map([...actions].filter(([,v])=>!v.inactive && !v.restricted).map(([k, v]) =>
        [k, (v.signature || '') + v.description]))).slice(0, 1400) || '无'),
      '状态 ' + describe(state).slice(0, 960),
      '地点持久状态 ' + describe(world).slice(0, 480),
      '自主活动 ' + ([...activities.keys()].join(', ').slice(0, 480) || '无'),
      '可见控件 ' + controls().filter(c=>c.id).slice(-20).map(c=>c.id+'='+c.label).join(', ').slice(-620),
      '对象 ' + entries(names).slice(0, 1650),
      '画面文字 ' + sceneText(),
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

  // 按字面量定位已渲染的文字。允许查收起的面板，不读取输入值、草稿、脚本或样式。
  function findText(query) {
    const needle = query.trim().toLowerCase();
    if (!needle || needle.length > 120) throw new Error('请提供简短的查找文字');
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    const matches = [];
    let node, visited = 0, partial = false;
    while ((node = walker.nextNode())) {
      if (++visited > 4000) { partial = true; break; }
      const el = node.parentElement;
      if (!el || el.isContentEditable || el.closest('script,style,template,noscript,textarea,input,select,[data-answer]')) continue;
      const value = node.data.trim();
      const i = value.toLowerCase().indexOf(needle);
      if (i < 0) continue;
      if (matches.length >= 8) { partial = true; break; }
      const owner = el.closest('[id],[data-object]');
      matches.push({target:(owner?.id || owner?.dataset.object)?.slice(0,160),
        text:value.slice(Math.max(0,i-42), i+needle.length+42)});
    }
    return JSON.stringify({matches,partial});
  }

  function inspect({kind, target: name, offset = 0}) {
    let source, resolved;
    if (['object','behavior','find'].includes(kind) && typeof name==='string' && (kind==='find'||!getObject(name))) {
      const matches = controls().filter(c=>c.label===name || (kind==='find' && c.label.includes(name)));
      if (kind==='find' || matches.length>1) {
        const candidates = matches.slice(0,12).map(({el,id,label})=>({id,label,tag:el.tagName}));
        return {candidates, ambiguous:matches.length>1};
      }
      if (matches.length===1) {
        resolved = matches[0].id;
        name = matches[0].el;
      }
    }
    if (kind === 'text') source = findText(name);
    else if (kind === 'initializer') source = behaviors.source(name);
    else if (kind === 'behavior') source = describe(behaviors.describe(target(name), true));
    else if (kind === 'action') {
      const action = actions.get(name);
      if (action?.restricted) throw new Error('此动作已停用，系统通知由宿主管理');
      source = action?.code ?? action?.fn?.toString();
    }
    else if (kind === 'drawing') source = drawing.read(name ? getObject(name) : undefined) || '尚未操作绘图区';
    else if (kind === 'world') source = document.body.innerHTML;
    else {
      const obj = getObject(name);
      if (obj instanceof Element) {
        const {x, y, width, height} = obj.getBoundingClientRect();
        const {position, transform, transformOrigin} = getComputedStyle(obj);
        const bounds = geometry.bounds(obj);
        const clipped = x < bounds.left || y < bounds.top || x + width > bounds.right || y + height > bounds.bottom;
        const managedEvents = [...(bindings.get(obj)?.keys() || [])];
        const px = value => Math.round(value*100)/100;
        source = describe({x:px(x), y:px(y), width:px(width), height:px(height), position, transform, transformOrigin, bounds, clipped,
          managedEvents, behavior:behaviors.describe(obj)}) + '\n' + obj.outerHTML;
        if (obj instanceof HTMLCanvasElement) source = drawing.read(obj) + '\n' + source;
        if (obj.shadowRoot) source += '\n' + obj.shadowRoot.textContent.trim().slice(-1500);
      } else if (obj != null) source = describe(obj);
    }
    if (source == null) throw new Error('找不到 ' + name);
    const start = Math.max(0, Number(offset) || 0);
    const format = kind === 'action' ? (actions.get(name)?.code != null ? '函数体' : '完整函数，仅供参考') : undefined;
    return {source: source.slice(start, start + 5000), length: source.length, format, resolved};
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
    // 旧存档可能只留下临时元素的清理操作。仅在重放时，目标已不存在即满足删除条件。
    if (restoring && op.op === 'remove' && op.target && getObject(op.target) == null) return;
    const node = target(op.target || (op.op === 'create' ? 'body' : ''));
    if (!restoring && op.op === 'update' && behaviors.retired.has(node)) {
      throw Object.assign(new Error('权限入口已停用，请通过宿主设置操作'), {reason:'host_only'});
    }
    for (let parent=node; parent; parent=parent.parentElement) {
      if (temporaryNodes.has(parent)) { op.persist = false; break; }
    }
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
      for (const [key, value] of Object.entries(op.style || {})) {
        if (key.includes('-')) node.style.setProperty(key, String(value));
        else node.style[key] = value;
      }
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
    if (op.persist === false) temporaryNodes.add(child);
    if (op.op === 'create') node.append(child);
    else {
      if (node.id && !child.id) child.id = node.id;
      if (node.dataset.object && !child.dataset.object) child.dataset.object = node.dataset.object;
      if (node.hasAttribute('data-landmark')) child.setAttribute('data-landmark', '');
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
      case 'call': {
        const action = actions.get(op.name);
        await perform(op.name, op.args);
        // 复用已成功运行（含读档）的调用形状，不把曾传入的用户数据带回摘要。
        const fields = Object.entries(op.args || {}).slice(0,8).map(([k,v]) =>
          k + ':' + (Array.isArray(v) ? 'array' : v === null ? 'null' : typeof v));
        if (fields.length && actions.get(op.name) === action) {
          actions.set(op.name, {...action, signature:'args{' + fields.join(',') + '} '});
        }
        return;
      }
      case 'animate': return fx.animate(op.target, op.keyframes, op.duration);
      case 'define': {
        if (!op.name) throw new Error('缺少动作名');
        if (restoring && saved.inactive?.includes(restoringIndex)) {
          if (op.retain !== false) actions.set(op.name, {inactive:true});
          return;
        }
        const body = compile(op.code);
        // 只约束新动作使用的接口。旧存档维持原调用方式，成员、版本及写权限始终由宿主和服务端校验。
        const scoped = op.uses ? Object.freeze(Object.create(api, {
          invoke: {value:(name, args) => {
            if (!op.uses.includes(name)) return Promise.reject(new Error('未声明当前应用操作'));
            if (saved.isolated && op.preview_reads?.includes(name)) {
              return Promise.resolve({rows:[],count:0,more:false});
            }
            return invoke(name, args, op.route);
          }},
        })) : api;
        const restricted = restoring && saved.restricted?.includes(restoringIndex);
        const fn = (args, fx) => behaviors.install(op, () => body(args, fx, scoped), restricted);
        if (op.run !== false) await fn(op.args || {}, fx, api);
        if (op.retain !== false && !fx.signal.aborted) {
          registerAction(op.name, fn, op.description, op.code);
          if (restricted) actions.get(op.name).restricted = true;
        }
        return;
      }
      case 'create': case 'update': case 'replace': case 'remove': return edit(op, undo);
      default: throw new Error('未知操作');
    }
  }

  // 临时表演仅撤销仍由这次操作持有的外观。不能重放整轮事务的 undo，
  // 否则会覆盖之后的对话、持久修改和用户输入。
  function visualUndo(records, cleanup) {
    const attrs = new Map(), added = new Map(), removed = new Map(), text = new Map();
    const protectedField = 'input,textarea,select,[contenteditable],[data-persist],[data-answer]';
    for (const r of records) {
      if (r.type === 'attributes') {
        if (!attrs.has(r.target)) attrs.set(r.target,new Map());
        const keys = attrs.get(r.target);
        if (!keys.has(r.attributeName)) keys.set(r.attributeName, r.oldValue);
      } else if (r.type === 'characterData') {
        if (!text.has(r.target)) text.set(r.target,r.oldValue);
      } else if (r.type === 'childList') {
        for (const node of r.removedNodes) {
          if (!removed.has(node) && !added.has(node)) removed.set(node, [r.target,r.nextSibling]);
        }
        for (const node of r.addedNodes) added.set(node, r.target);
      }
    }
    for (const [node, before] of text) {
      const after = node.data;
      cleanup.push(() => {
        if (node.isConnected && node.data === after && !node.parentElement?.closest(protectedField)) node.data = before;
      });
    }
    for (const [node, keys] of attrs) {
      if (node.closest(protectedField)) continue;
      for (const [key, before] of keys) {
        if (key === 'style' && node.style) {
          const old = document.createElement('span').style;
          old.cssText = before || '';
          const style = node.style;
          for (const prop of new Set([...old, ...style])) {
            const value = style.getPropertyValue(prop), priority = style.getPropertyPriority(prop);
            if (value === old.getPropertyValue(prop) && priority === old.getPropertyPriority(prop)) continue;
            cleanup.push(() => {
              if (style.getPropertyValue(prop) !== value || style.getPropertyPriority(prop) !== priority) return;
              style.setProperty(prop, old.getPropertyValue(prop), old.getPropertyPriority(prop));
              if (before == null && node.getAttribute('style') === '') node.removeAttribute('style');
            });
          }
        } else {
          const after = node.getAttribute(key);
          cleanup.push(() => {
            if (node.getAttribute(key) !== after) return;
            if (before == null) node.removeAttribute(key);
            else node.setAttribute(key,before);
          });
        }
      }
    }
    const safe = (node,parent) => !parent.closest?.(protectedField) && !node.matches?.(protectedField) &&
      !node.querySelector?.(protectedField);
    // 后续动作重新设置 textContent 或替换一组子节点时，不把已过期的内容插回去。
    const changed = new Set();
    for (const [node,[parent,anchor]] of removed) {
      cleanup.push(() => {
        if (!changed.has(parent) && !node.parentNode && parent.isConnected && safe(node,parent)) {
          parent.insertBefore(node,anchor?.parentNode === parent ? anchor : null);
        }
      });
    }
    for (const [node,parent] of added) {
      cleanup.push(() => {
        if (node.parentNode === parent && safe(node,parent)) node.remove();
        else changed.add(parent);
      });
    }
  }

  // 逆序还原本轮 DOM、属性和文本变更，尽量保留原节点和监听器。
  function checkpoint() {
    const undo = [];
    const oldObjects = [...objects].map(([k,v]) => [k, {...v}]);
    const oldActions = [...actions];
    const oldActivities = [...activities];
    const oldListeners = new Map([...listeners].map(([event, fns]) => [event, new Set(fns)]));
    let oldState, complete = true;
    try { oldState = structuredClone(state); } catch { complete = false; }
    let temporary;
    const record = records => {
      for (const change of records) {
        if (undo.length >= 500) { complete = false; break; }
        temporary?.push(change);
        if (change.type === 'attributes') {
          const {target, attributeName, oldValue} = change;
          undo.push(() => oldValue == null ? target.removeAttribute(attributeName) :
            target.setAttribute(attributeName, oldValue));
          continue;
        }
        if (change.type === 'characterData') {
          undo.push(() => { change.target.data = change.oldValue; });
          continue;
        }
        undo.push(() => {
          const {target, nextSibling} = change;
          for (const child of change.addedNodes) if (child.parentNode === target) child.remove();
          const anchor = nextSibling?.parentNode === target ? nextSibling : null;
          for (const child of change.removedNodes) target.insertBefore(child, anchor);
        });
      }
    };
    const observer = new MutationObserver(record);
    observer.observe(document.documentElement, {childList:true, subtree:true, characterData:true,
      characterDataOldValue:true, attributes:true, attributeOldValue:true});
    return {
      undo,
      beginEffect() { record(observer.takeRecords()); temporary = []; },
      endEffect(cleanup) {
        record(observer.takeRecords());
        if (!complete) throw new Error('临时效果过大，请简化');
        visualUndo(temporary, cleanup);
        temporary = null;
      },
      stop() { observer.disconnect(); },
      rollback() {
        record(observer.takeRecords());
        observer.disconnect();
        for (const restore of undo.reverse()) {
          try { restore(); } catch (error) { complete = false; report(error); }
        }
        objects.clear();
        for (const [k,v] of oldObjects) objects.set(k,v);
        activities.clear();
        for (const [k,v] of oldActivities) activities.set(k,v);
        actions.clear();
        for (const [k,v] of oldActions) actions.set(k,v);
        for (const event of listeners.keys()) if (!oldListeners.has(event)) listeners.delete(event);
        for (const [event, original] of oldListeners) {
          const fns = listeners.get(event) || new Set();
          fns.clear();
          for (const fn of original) fns.add(fn);
          listeners.set(event, fns);
        }
        if (oldState) {
          for (const key of Object.keys(state)) delete state[key];
          Object.assign(state, oldState);
        }
        return complete;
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
  function present(opening, notify = true) {
    const slots = document.querySelectorAll('[data-answer]');
    slots.forEach(node => {
      node.textContent = answer;
      if (node === fallback) positionCaption(node);
      if (node.scrollHeight > node.clientHeight) {
        node.style.pointerEvents = 'auto';
        node.scrollTop = 0;
      }
    });
    if ((notify && emit('reply', answer)) || opening || slots.length || !answer) return;
    // 对没有提供说话位置的自由画面，保留可读的对话出口。
    const line = document.createElement('output');
    line.setAttribute('data-answer', '');
    line.style.cssText = 'position:fixed;z-index:2147483646;bottom:var(--input-space);left:50%;transform:translateX(-50%);box-sizing:border-box;max-width:94vw;width:max-content;max-height:32vh;overflow:auto;padding:10px 18px;background:#101219db;color:white;font:16px/1.65 system-ui;border-radius:16px;white-space:pre-wrap';
    line.textContent = answer;
    document.body.append(line);
    fallback = line;
    positionCaption(line);
  }

  // 自主活动无权替换地标或移除输入。聊天仅放行本次明确指定的替换、删除。
  function protectScene(ops, undo) {
    const body = document.body, bodyShown = shown(body);
    const explicit = new Set((ops || []).filter(op => ['remove','replace'].includes(op.op))
      .map(op => getObject(op.target)));
    const landmarks = [...document.querySelectorAll('[data-landmark]')]
      .filter(node => !explicit.has(node) && shown(node));
    const protectedNodes = ops ? [] :
      [...document.querySelectorAll('[data-landmark],[data-answer],[data-persist],input,textarea,select')];
    // 保留有内容的持久字段。改版可移动或隐藏原节点，删除或替换需要逐项显式指定。
    const filled = [];
    const edited = new Set((ops || []).filter(op => op.op === 'update' &&
      (op.text != null || Object.hasOwn(op.attrs || {},'value'))).map(op => getObject(op.target)));
    if (ops?.length) {
      for (const node of document.querySelectorAll('[data-persist]')) {
        if (explicit.has(node) || node.childElementCount) continue;
        const value = 'value' in node ? node.value : node.textContent;
        if (!value) continue;
        if ('value' in node) undo.push(() => { node.value = value; });
        filled.push([node, node.dataset.persist.trim() || node.id, value]);
      }
    }
    return () => {
      if (body !== document.body || !hasContent() || (bodyShown && !shown(body))) {
        throw new Error('原地操作清空或隐藏了页面');
      }
      if (landmarks.some(node => !shown(node))) throw new Error('原地操作破坏了场景地标');
      if (protectedNodes.some(node => !node.isConnected)) throw new Error('自主活动移除了关键内容');
      const fields = filled.length ? [...document.querySelectorAll('[data-persist]')] : [];
      for (const [node, key, value] of filled) {
        if (!node.isConnected && key) {
          const matches = fields.filter(el => (el.dataset.persist.trim() || el.id) === key);
          const next = matches[0];
          if (matches.length === 1 && next.tagName === node.tagName && next.type === node.type &&
              !next.childElementCount && ('value' in next ? next.value : next.textContent) === value) continue;
        }
        const current = 'value' in node ? node.value : node.textContent;
        if (!node.isConnected || node.dataset.persist == null || (node.dataset.persist.trim() || node.id) !== key ||
            (!edited.has(node) && value !== current)) {
          const name = /^[\w.-]{1,64}$/.test(key) ? key : '';
          const error = new Error('请先移动原持久字段 ' + name + '，或用相同键、同类型和完整原值迁移。编辑内容应直接指定更新目标');
          throw Object.assign(error, {reason:'protected_content'});
        }
      }
    };
  }

  // 每个异步步骤都受同一截止时间约束，中断后不得继续下一步。
  async function transact(fx, ms, work, ops) {
    const tx = checkpoint(), oldAnswer = answer, oldWorld = world;
    let timer, interrupt;
    const stopped = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new DOMException('动作超时','TimeoutError')), ms);
      interrupt = () => reject(new DOMException('动作已中断','AbortError'));
    });
    const wait = async task => {
      fx.signal.addEventListener('abort', interrupt, {once:true});
      await Promise.race([task, stopped]);
      fx.signal.throwIfAborted();
    };
    try {
      return await work({wait, undo:tx.undo, intact:protectScene(ops, tx.undo), tx});
    } catch (error) {
      fx.cancel();
      answer = oldAnswer;
      world = oldWorld;
      let restored = false;
      try { restored = tx.rollback(); } catch (failure) { report(failure); }
      if (!restored) throw Object.assign(new Error(errorText(error)), {unconfirmed:true});
      throw error;
    } finally {
      fx.signal.removeEventListener('abort', interrupt);
      clearTimeout(timer);
      tx.stop();
    }
  }

  async function apply(payload) {
    issue = '';
    const acting = payload.ops.length > 0;
    if (!acting && !listeners.get('reply')?.size) {
      answer = payload.answer;
      present(false);
      geometry.layout();
      return {ok:true, completed:0, verified:0};
    }
    let completed = 0, checking = false, failedCheck = false;
    const fx = effects;
    try {
      return await transact(fx, 9500, async ({wait, undo, intact, tx}) => {
        behaviors.begin(undo);
        const cleanup = [];
        answer = payload.answer;
        const check = prepareChecks(payload.expected || [], getObject, state, geometry.bounds, undo, bindings);
        function verify() {
          try { return check(); }
          catch (error) { failedCheck = true; throw error; }
        }
        for (const op of payload.ops) {
          const effect = (op.persist === false && ['update','define','call'].includes(op.op)) ||
            (op.op === 'define' && !op.persist && op.retain === false);
          if (effect) tx.beginEffect();
          await wait(run(op, fx, undo));
          if (effect) tx.endEffect(cleanup);
          completed++;
        }
        if (acting) {
          await wait(new Promise(resolve => setTimeout(resolve, 45)));
          validate();
        }
        if (issue) throw new Error(issue);
        checking = true;
        intact();
        behaviors.checkGestures(payload.probes || []);
        const verified = verify();
        // 台词回调也可能改变对象，提交前复核。
        present(false);
        await Promise.resolve();
        geometry.layout();
        if (issue) throw new Error(issue);
        intact();
        verify();
        // 按实际解析的 DOM 节点判断依赖，名称和 CSS 选择器可能指向同一个元素。
        const transient = payload.ops.flatMap((op,i) => op.persist === false ? [i] : []);
        const info = placeInfo();
        refreshFields?.();
        behaviors.end(true);
        if (cleanup.length) fx.cleanup(() => {
          for (const restore of cleanup.reverse()) {
            try { restore(); } catch (error) { report(error); }
          }
        });
        return {ok:true, completed, verified, info, transient};
      }, payload.ops);
    } catch (error) {
      if (effects === fx) effects = createEffects();
      issue = errorText(error);
      if (error?.unconfirmed) return {ok:false, error:issue, completed, rolledBack:false,
        unconfirmed:true, retryable:false};
      const reason = ['protected_content', 'blocked_control', 'host_only', 'check_failed', 'gesture_conflict']
        .includes(error?.reason) ? error.reason : undefined;
      return {ok:false, error:issue, completed, reason, rolledBack:true, summary:snapshot(),
        retryable:['protected_content','gesture_conflict'].includes(reason) || failedCheck ||
          (!checking && !['AbortError','TimeoutError'].includes(error?.name))};
    } finally {
      behaviors.end(false);
    }
  }

  channel.port1.onmessage = async ({data}) => {
    const {type, id, payload} = data;
    if (type === 'invoke-result') return calls.get(id)?.(data);
    try {
      if (type === 'resize') {
        document.documentElement.style.setProperty('--input-space', payload + 'px');
        return scheduleLayout();
      }
      if (type === 'event') {
        if (payload.name === 'interrupt') return activityEffects?.cancel();
        if (payload.name === 'environment') environment = payload.value;
        if (payload.name === 'world') world = payload.value;
        if (payload.name === 'covered') return renderer.cover(payload.value);
        if (payload.name === 'suspend') {
          activityEffects?.cancel();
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
      if (type === 'observe') {
        const ids = new Set([...objects.keys()].filter(key => getObject(key) != null));
        for (const el of document.querySelectorAll('body [id],body [data-object]')) {
          ids.add(el.dataset.object || el.id);
        }
        const summary = ('地点 ' + placeInfo().title + '\n当前台词 ' + answer.slice(0,300) +
          '\n' + snapshot(true)).slice(0,6000);
        send({id, ok:true, summary, objects:[...ids].slice(0,128),
          activities:Object.fromEntries([...activities].map(([k,v])=>[k,v.description]))});
      }
      if (type === 'activity') {
        await activity(payload);
        send({id, ok:true});
      }
      if (type === 'snapshot') {
        activityEffects?.cancel();
        // 先释放上轮临时对象，避免提交刚刚过期的目标。
        effects.cancel();
        effects = createEffects();
        send({id, ok:true, summary:snapshot()});
      }
      if (type === 'inspect') send({id, ok: true, ...inspect(payload)});
      if (type === 'verify') {
        const check = prepareChecks(payload, getObject, state, geometry.bounds, [], bindings);
        send({id, ok:true, verified:check()});
      }
      if (type === 'probe' && saved.isolated) {
        const tested = await behaviors.probe(payload);
        if (invokedDuringTest || issue) throw new Error('测试期间出现业务请求或脚本异常');
        send({id,ok:true,tested});
      }
      if (type === 'apply') send({id, ...await apply(payload)});
      if (type === 'resume') {
        // 等 iframe 离开 display:none。恢复第一帧之前 getClientRects 可能暂时为空。
        await new Promise(resolve => {
          const timer = setTimeout(resolve, 100);
          requestAnimationFrame(() => { clearTimeout(timer); resolve(); });
        });
        if (!hasContent()) {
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
        // 失败可能就发生在 reply 回调中，恢复提示不能重复触发它。
        present(false, false);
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
    document.addEventListener(type, e => { if (e.isTrusted) { activityEffects?.cancel(); send({active: true}); } }, true);
  }
  document.addEventListener('DOMContentLoaded', () => setTimeout(async () => {
    try {
      // 先让原文档注册对象和动作，再恢复已确认的修改。候选页面仍在屏幕后面。
      for (const [index, edit] of saved.changes.entries()) {
        restoringIndex = index;
        await run(edit, effects, []);
      }
      restoringIndex = undefined;
      restoring = false;
      present(true);
      validate();
      ready = hasContent();
      initialReads.clear();
      send({ready, info:placeInfo()});
      if (ready) refreshFields = installWorkspace(send, saved.fields);
    } catch (error) {
      send({ready:false, error:errorText(error), restoringIndex});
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
