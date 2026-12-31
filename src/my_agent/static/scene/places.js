// 只记录已经由浏览器确认的模型操作。不要把运行时 DOM、输入值或整个脚本状态当作页面源码。
export function persistentEdits(ops) {
  const edits = [];
  for (const op of ops) {
    if (op.persist === false || op.op === 'animate') continue;
    const edit = {...op};
    delete edit.after_ms;
    if (op.op === 'define' && !op.persist) {
      if (op.retain === false) continue;
      edit.run = false; // 记住新技能，刷新时不再表演一遍。
      delete edit.args;
    } else if (op.op === 'call' && !op.persist) continue;
    edits.push(edit);
  }
  return edits;
}

// 按标签页和用户分区，只保留开场与最近几处。发给模型的目录不包含 HTML 和恢复记录。
export function createPlaces(userId, warn) {
  const url = '/scene/state?user_id=' + encodeURIComponent(userId);
  const key = 'scene:places:v3:' + userId;
  const metadata = ({id, title, objects, appearance, binding, guards}) => ({id, title, objects, appearance, binding, guards});
  const valid = p => typeof p?.scene?.html === 'string' && typeof p.answer === 'string';
  let pages = [];
  let revision = 0, pending, loaded = false;
  let saving = Promise.resolve();

  function entry(payload, info) {
    return {
      id: crypto.randomUUID().slice(0, 12),
      title: info.title || (pages.length ? '未命名场景' : '开场'),
      objects: info.objects || '',
      appearance: info.appearance || '',
      scene: {html:payload.scene.html}, answer:payload.answer, binding:payload.scene.binding,
    };
  }

  try {
    const local = JSON.parse(sessionStorage.getItem(key));
    const saved = local?.pages;
    if (Array.isArray(saved) && saved.length && saved.length <= 6 &&
        saved.every(p => valid(p) && typeof p.id === 'string' && typeof p.title === 'string')) {
      pages = saved;
      revision = local?.revision || 0;
      if (local?.dirty) pending = {};
    }
  } catch { /* 禁用存储时仍在内存中维护路线。 */ }

  function change(edits) {
    // 只有基线已确认的原地操作可以增量提交。未同步的旧修改仍包含在完整副本里。
    pending = !pending && revision && edits ? {edits} : {};
    save();
  }

  function save() {
    try {
      sessionStorage.setItem(key, JSON.stringify({revision, dirty:!!pending, pages}));
    } catch { warn('浏览器无法暂存此页面，刷新后可能丢失本地草稿'); }
  }

  async function load(signal) {
    if (loaded) return;
    try {
      const response = await fetch(url, {cache:'no-store', signal:AbortSignal.any([signal, AbortSignal.timeout(3000)])});
      if (!response.ok) throw new Error('无法读取场景存档');
      const remote = await response.json();
      if (signal.aborted) return;
      if (!pending || revision !== remote.revision) {
        const drafts = new Map(pages.map(page => [page.id, page.fields]));
        pages = remote.pages.map(page => ({...page, fields:drafts.get(page.id)}));
        if (pages.length) pages.at(-1).recorded = remote.recorded;
        revision = remote.revision;
        pending = undefined;
        save();
      }
      loaded = true;
    } catch (error) {
      if (!pages.length || signal.aborted) throw error;
      warn('未能读取服务端存档，正在使用本标签页的副本');
    }
  }

  async function upload() {
    if (!pending || !pages.length) return;
    const batch = pending;
    // 只上传重建场景所需的文档和修改。fields 来自本地交互，不能随存档发送。
    const current = pages.at(-1);
    const record = page => ({...metadata(page), answer:page.answer, full:page.full});
    const body = batch.edits
      ? {revision, ...record(current), changes:batch.edits}
      : {revision, pages:pages.map(page => ({...record(page), scene:page.scene, changes:page.changes}))};
    try {
      const response = await fetch(url, {
        method:batch.edits ? 'PATCH' : 'PUT', headers:{'Content-Type':'application/json'},
        body:JSON.stringify(body), signal:AbortSignal.timeout(3000),
      });
      if (response.status === 409) return warn('其他页面已更新存档，本页修改未同步。请刷新查看最新版本');
      if (!response.ok) throw new Error('场景保存失败');
      const result = await response.json();
      if (result.revision !== body.revision + 1) throw new Error('存档版本不匹配');
      revision = result.revision;
      if (batch === pending) pending = undefined;
      save();
    } catch {
      warn('场景尚未同步到服务端，请保留当前标签页，稍后重试');
    }
  }

  return {
    load,
    // 用户可能在开场保存中发消息。先接收前一版结果，再用新基线提交后续修改。
    commit() { return saving = saving.then(upload); },
    get revision() { return pending ? 0 : revision; },
    get current() { return pages.at(-1); },
    get previous() { return pages.at(-2); },
    get first() { return pages[0]; },
    get length() { return pages.length; },
    saveFields(values) {
      const page = pages.at(-1);
      if (!page || !values || values === page.fields) return;
      page.fields = values;
      save();
    },
    find(id) { return pages.slice(0,-1).find(p => p.id === id); },
    context() {
      const components = new Map();
      for (const {binding:b} of pages.at(-1).changes || []) {
        if (b) components.set(b.workspace+'/'+b.app,b);
      }
      return {current:metadata(pages.at(-1)), history:pages.slice(0,-1).map(metadata),
        components:[...components.values()].slice(-16)};
    },
    arrive(payload, info, opening) {
      if (opening) pages = [];
      pages.push(entry(payload, info));
      if (pages.length > 6) pages.splice(1,1);
      change();
    },
    resume(page, answer) {
      const index = pages.indexOf(page);
      if (index < 0) throw new Error('场景已过期');
      pages.length = index + 1;
      page.answer = answer;
      page.recorded = false;
      change();
    },
    update(answer, ops, info, binding, guards) {
      const page = pages.at(-1);
      if (binding) page.binding = binding;
      page.answer = answer;
      page.recorded = false;
      const edits = persistentEdits(ops);
      if (edits.length) {
        const changes = [...(page.changes || []), ...edits];
        // 不截断旧记录，后面的修改可能依赖之前创建的节点和动作。
        if (page.full || changes.length > 256 || JSON.stringify(changes).length > 180000) {
          page.full = true;
          warn('此场景的修改记录已满，新的修改仅在当前页面有效');
        } else {
          page.changes = changes;
          if (guards !== undefined) page.guards = guards;
          if (info) {
            if (info.title) page.title = info.title;
            page.objects = info.objects;
            page.appearance = info.appearance;
          }
        }
      }
      change(page.full ? [] : edits);
    },
    refresh(info) {
      const page = pages.at(-1);
      if (info.title) page.title = info.title;
      page.objects = info.objects;
      page.appearance = info.appearance;
      save();
    },
  };
}
