// 在沙箱中记录初始化来源。显式 scope 表示整组可替换，旧动作按原顺序执行。
export function createBehaviors(target, geometry, report) {
  const owners = new WeakMap(), groups = new Map(), bindings = new WeakMap();
  const sources = new Map();
  const retired = new WeakSet();
  const {addEventListener:add, removeEventListener:remove} = EventTarget.prototype;
  let owner, transaction, serial = 0;
  const capture = options => typeof options === 'boolean' ? options : !!options?.capture;
  const entries = node => {
    if (!owners.has(node)) owners.set(node, new Set());
    return owners.get(node);
  };
  function undo(fn) { transaction?.undo.push(fn); }
  function cleanup(fn) {
    if (!owner?.scope || typeof fn !== 'function') throw new Error('请在带 scope 的初始化内登记清理函数');
    owner.disposers.push(fn);
  }
  function dispose(group) {
    for (const fn of group.disposers.splice(0).reverse()) {
      try { fn(); } catch (error) { report(error); }
    }
  }
  function detach(item) {
    const {node, type, fn, options, managed} = item;
    if (!entries(node).delete(item)) return;
    remove.call(node, type, fn, options);
    if (managed && bindings.get(node)?.get(type) === item) bindings.get(node).delete(type);
  }
  function attach(item) {
    const {node,type,fn,options,managed} = item;
    if (options?.signal?.aborted) return;
    add.call(node, type, fn, options);
    entries(node).add(item);
    if (managed) bindings.get(node).set(type, item);
  }
  function forget(item) {
    detach(item);
    undo(() => attach(item));
  }
  function track(node,type,fn,options,managed=false,source=fn) {
    const item = {node,type,fn,options,managed,source,owner};
    attach(item);
    if (transaction && owner && node instanceof Element) transaction.added.add(item);
    undo(() => detach(item));
    if (owner?.scope) cleanup(() => detach(item));
    return item;
  }
  function listen(ref, type, fn) {
    const node = target(ref);
    if (!type || typeof type !== 'string' || (fn !== null && typeof fn !== 'function')) {
      throw new Error('需要事件名和处理函数，解除监听传 null');
    }
    if (!bindings.has(node)) bindings.set(node,new Map());
    const old = bindings.get(node).get(type);
    if (old) forget(old);
    if (fn) track(node,type,e => fn.call(node,e),false,true,fn);
  }
  function release(ref, types) {
    if (!Array.isArray(types) || !types.length) throw new Error('请指定要重接的事件');
    for (const item of entries(target(ref))) if (types.includes(item.type)) forget(item);
  }
  function install(op, fn, restricted) {
    const previous = owner;
    const group = {name:op.name, scope:op.scope, id:String(++serial), disposers:[], restricted};
    if (!restricted) {
      sources.set(group.id, op.code);
      while (sources.size > 256) sources.delete(sources.keys().next().value);
      undo(() => sources.delete(group.id));
    }
    owner = group;
    // 只在执行初始化的同步部分观察原生注册，避免把异步期间其他组件的事件算进来。
    const proto = EventTarget.prototype;
    const oldAdd = proto.addEventListener, oldRemove = proto.removeEventListener;
    function find(node,type,fn,options) {
      return [...entries(node)].find(i => i.type===type && i.fn===fn && capture(i.options)===capture(options));
    }
    proto.addEventListener = function(type,fn,options) {
      if (!fn || !(this instanceof Element || this===window || this===document) || options?.once) {
        return add.call(this,type,fn,options);
      }
      if (!find(this,type,fn,options)) track(this,type,fn,options);
    };
    proto.removeEventListener = function(type,fn,options) {
      const item = find(this,type,fn,options);
      if (item) forget(item);
      else remove.call(this,type,fn,options);
    };
    const commit = () => {
      if (groups.has(group.scope)) dispose(groups.get(group.scope));
      groups.set(group.scope,group);
    };
    const observer = restricted ? new MutationObserver(() => {}) : null;
    observer?.observe(document.body,{childList:true,subtree:true});
    try {
      if (group.scope && transaction) {
        transaction.commit.push(commit);
        undo(() => dispose(group));
      }
      const result = fn();
      if (group.scope && !transaction) commit();
      return result;
    } finally {
      owner = previous;
      proto.addEventListener = oldAdd;
      proto.removeEventListener = oldRemove;
      if (observer) {
        // 仅停用旧权限脚本创建、直接接管的独立入口。保留节点供后续存档修改定位或删除。
        for (const record of observer.takeRecords()) for (const el of record.addedNodes) {
          if (!(el instanceof Element) || !el.isConnected ||
              el.matches('[data-persist],[data-landmark],input,textarea,select') ||
              el.querySelector('[data-persist],[data-landmark],input,textarea,select,button,a')) continue;
          const handlers = [...entries(el)];
          if (handlers.length && handlers.every(item => item.owner === group)) {
            retired.add(el);
            for (const item of handlers) detach(item);
            el.hidden = true;
            el.inert = true;
          }
        }
        observer.disconnect();
      }
    }
  }
  function describe(node, detailed=false) {
    const items = [...entries(node)].filter(i => !i.options?.signal?.aborted && !i.owner?.restricted);
    const counts = {};
    const events = items.slice(-32).reverse().map(i => {
      if (!i.dragGuard) counts[i.type] = (counts[i.type] || 0) + 1;
      return {event:i.type, initializer:i.owner?.id, action:i.owner?.name, scope:i.owner?.scope,
        source:detailed && typeof i.source === 'function'
          ? Function.prototype.toString.call(i.source).slice(0,i.owner?.id ? 280 : 1500) : undefined};
    });
    const multiple = Object.keys(counts).filter(k=>counts[k]>1);
    if (!detailed) return retired.has(node) ? {retired:true} : events.length ? {counts} : undefined;
    const styles = getComputedStyle(node);
    return {multiple, retired:retired.has(node) || undefined,
      layout:[styles.display,styles.position,styles.transform,styles.translate,styles.touchAction], events};
  }
  function checkGestures(tests) {
    if (!transaction) return;
    const checked = new Set(tests.filter(t=>t.kind==='drag').map(t=>target(t.target)));
    const phases = ['pointerdown','pointermove','pointerup'];
    const touched = new Set([...transaction.added].filter(i=>phases.includes(i.type)).map(i=>i.node));
    for (const node of touched) {
      if (!node.isConnected || checked.has(node)) continue;
      const chains = new Map();
      for (const item of entries(node)) {
        if (!item.owner || item.options?.signal?.aborted || !phases.includes(item.type)) continue;
        const owner = item.owner.scope || item.owner;
        if (!chains.has(owner)) chains.set(owner,{types:new Set(), added:false});
        const chain = chains.get(owner);
        chain.types.add(item.type);
        if (transaction.added.has(item)) chain.added=true;
      }
      // 单个事件允许多个用途。只有新旧初始化同时接管完整指针序列才要求交互证明。
      const full = [...chains.values()].filter(c=>c.types.size===phases.length);
      if (full.length>1 && [...chains.values()].some(c=>c.added && c.types.has('pointerdown'))) {
        const label = /^[\w.-]{1,64}$/.test(node.id) ? node.id : node.tagName;
        throw Object.assign(new Error(label + ' 存在多套指针监听，请用 scene.release 重接原行为或提供拖动测试'),
          {reason:'gesture_conflict'});
      }
    }
  }
  function drag(ref) {
    const node = target(ref);
    let start, moved = false;
    node.style.touchAction = 'none';
    node.style.userSelect = 'none';
    listen(node,'pointerdown',e => {
      if (!e.isPrimary || e.button !== 0 || start) return;
      const rect = node.getBoundingClientRect();
      start = {id:e.pointerId,x:e.clientX,y:e.clientY,rect};
      moved = false;
      if (e.isTrusted) node.setPointerCapture(e.pointerId);
    });
    listen(node,'pointermove',e => {
      if (!start || e.pointerId !== start.id) return;
      const dx=e.clientX-start.x, dy=e.clientY-start.y;
      if (!moved && Math.hypot(dx,dy)<5) return;
      moved=true;
      const r=start.rect, b=geometry.bounds(node);
      geometry.place(node,(r.left+dx-b.left)/Math.max(1,b.width-r.width),
        (r.top+dy-b.top)/Math.max(1,b.height-r.height));
    });
    const end = e => { if (e.pointerId===start?.id) start=null; };
    for (const type of ['pointerup','pointercancel','lostpointercapture']) listen(node,type,end);
    // 单击处理器仍属组件。拖动松手产生的指针点击不传给它，保留键盘激活。
    for (const item of entries(node)) if (item.dragGuard) forget(item);
    const guard = e => {
      if (moved && e.detail) { moved=false; e.preventDefault(); e.stopImmediatePropagation(); }
    };
    track(node,'click',guard,true).dragGuard=true;
  }
  function panel(trigger, content, closeButton) {
    const button=target(trigger), box=target(content);
    if (!owner?.scope || button === box || box.contains(button)) {
      throw new Error('scene.panel 需要稳定 scope 和独立的入口、面板');
    }
    const display = box.style.display === 'none' ? '' : box.style.display;
    function show(open) {
      button.setAttribute('aria-expanded',String(open));
      box.hidden = !open;
      box.style.display = open ? display : 'none';
      if (!open) return;
      if (getComputedStyle(box).display==='none') box.style.display='block';
      const b=geometry.bounds(box);
      Object.assign(box.style,{position:'fixed',boxSizing:'border-box',right:'auto',bottom:'auto',
        maxWidth:b.width+'px',maxHeight:b.height+'px',overflow:'auto'});
      box.style.left = b.left+(b.width-box.offsetWidth)/2+'px';
      box.style.top = b.top+(b.height-box.offsetHeight)/2+'px';
    }
    if (box.id) button.setAttribute('aria-controls',box.id);
    show(false);
    drag(button);
    listen(button,'click',()=>show(box.hidden));
    if (closeButton) listen(closeButton,'click',()=>show(false));
    track(document,'pointerdown',e=>{
      if (!box.hidden && !box.contains(e.target) && !button.contains(e.target)) show(false);
    },true);
    track(document,'keydown',e=>{ if (!box.hidden && e.key==='Escape') show(false); },false);
    track(window,'resize',()=>{ if (!box.hidden) show(true); },false);
    return show;
  }
  async function probe(tests) {
    const settle = () => new Promise(resolve => setTimeout(resolve, 100));
    for (const test of [...tests].sort((a,b)=>Number(a.kind==='drag')-Number(b.kind==='drag'))) {
      const button = target(test.target);
      const open = () => {
        if (!test.panel) return false;
        const panel = target(test.panel);
        const box = panel.getBoundingClientRect();
        return panel.checkVisibility({opacityProperty:true,visibilityProperty:true}) &&
          box.right>0 && box.left<innerWidth && box.top<innerHeight && box.bottom>0;
      };
      const initial = open();
      const position = () => {
        const r = button.getBoundingClientRect();
        const x=r.left+r.width/2, y=r.top+r.height/2;
        if (!button.contains(document.elementFromPoint(x,y)) || button.matches(':disabled')) {
          throw new Error('交互目标无法点击');
        }
        return {x,y};
      };
      const click = ({x,y}) => button.dispatchEvent(new MouseEvent('click',
        {bubbles:true,cancelable:true,clientX:x,clientY:y,detail:1}));
      if (test.kind === 'toggle') {
        for (const expected of [!initial,initial]) {
          click(position());
          await settle();
          if (open() !== expected) throw new Error('点击未能切换并还原面板');
        }
      } else if (test.kind === 'drag') {
        const {x,y}=position();
        const dx=x>innerWidth/2 ? -32 : 32, dy=y>innerHeight/2 ? -16 : 16;
        function pointer(type, a, b) {
          button.dispatchEvent(new PointerEvent(type,{pointerId:1,pointerType:'mouse',
            bubbles:true,cancelable:true,isPrimary:true,buttons:type==='pointerup'?0:1,
            clientX:x+a,clientY:y+b,movementX:0,movementY:0}));
        }
        // 合成事件没有浏览器分配的活动指针。只在即将销毁的副本中模拟捕获。
        let captured;
        button.setPointerCapture = id => { captured=id; };
        button.hasPointerCapture = id => captured===id;
        button.releasePointerCapture = () => { captured=undefined; };
        pointer('pointerdown',0,0);
        pointer('pointermove',dx,dy);
        await settle();
        const first=position();
        pointer('pointermove',dx+.25,dy);
        pointer('pointerup',dx+.25,dy);
        click({x:x+dx,y:y+dy});
        await settle();
        const last=position();
        if (Math.hypot(first.x-x-dx,first.y-y-dy)>4 || Math.hypot(first.x-last.x,first.y-last.y)>3 ||
            open()!==initial) throw new Error('拖动偏移、松手跳动或误触面板');
      } else throw new Error('无效交互测试');
    }
    return tests.length;
  }
  return {install,bindings,listen,release,drag,panel,cleanup,describe,probe,checkGestures,retired,source:id=>sources.get(id),
    own(fn) { if (owner?.scope) cleanup(fn); },
    begin(undo) { transaction={undo,commit:[],added:new Set()}; },
    end(ok) {
      const pending=transaction;
      transaction=undefined;
      if (ok) for (const commit of pending?.commit || []) commit();
    },
  };
}
