// 只记录已经由浏览器确认的模型操作。不要把运行时 DOM、输入值或整个脚本状态当作页面源码。
function persistentEdits(ops) {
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
  const previousKey = 'scene:places:v2:' + userId;
  const legacy = 'scene:base:v1:' + userId;
  const metadata = ({id, title, objects, appearance}) => ({id, title, objects, appearance});
  const valid = p => typeof p?.scene?.html === 'string' && typeof p.answer === 'string';
  let pages = [];
  let revision = 0, dirty = false, loaded = false;

  function entry(payload, info) {
    return {
      id: crypto.randomUUID().slice(0, 12),
      title: info.title || (pages.length ? '未命名场景' : '开场'),
      objects: info.objects || '',
      appearance: info.appearance || '',
      scene: {html:payload.scene.html}, answer:payload.answer,
    };
  }

  try {
    const local = JSON.parse(sessionStorage.getItem(key));
    const saved = local?.pages || JSON.parse(sessionStorage.getItem(previousKey));
    if (Array.isArray(saved) && saved.length && saved.length <= 6 &&
        saved.every(p => valid(p) && typeof p.id === 'string' && typeof p.title === 'string')) {
      pages = saved;
      revision = local?.revision || 0;
      dirty = !!local?.dirty;
    } else {
      const page = JSON.parse(sessionStorage.getItem(legacy));
      if (valid(page)) pages = [entry(page, {})];
    }
  } catch { /* 禁用存储时仍在内存中维护路线。 */ }

  function save(changed = false) {
    if (changed) dirty = true;
    try {
      sessionStorage.setItem(key, JSON.stringify({revision, dirty, pages}));
      sessionStorage.removeItem(previousKey);
      sessionStorage.removeItem(legacy);
    } catch { warn('浏览器无法暂存此页面，刷新后可能丢失本地草稿'); }
  }

  async function load(signal) {
    if (loaded) return;
    try {
      const response = await fetch(url, {cache:'no-store', signal:AbortSignal.any([signal, AbortSignal.timeout(3000)])});
      if (!response.ok) throw new Error('无法读取场景存档');
      const remote = await response.json();
      if (signal.aborted) return;
      if (!remote.pages.length) {
        // 旧版只在标签页中存储，成功恢复后再迁移。
        revision = 0;
        dirty = !!pages.length;
      } else if (!dirty || revision !== remote.revision) {
        const drafts = new Map(pages.map(page => [page.id, page.fields]));
        pages = remote.pages.map(page => ({...page, fields:drafts.get(page.id)}));
        revision = remote.revision;
        dirty = false;
        save();
      }
      loaded = true;
    } catch (error) {
      if (!pages.length || signal.aborted) throw error;
      warn('未能读取服务端存档，正在使用本标签页的副本');
    }
  }

  async function commit() {
    if (!dirty || !pages.length) return;
    // 只上传重建场景所需的文档和修改。fields 来自本地交互，不能随存档发送。
    const records = pages.map(page => ({
      ...metadata(page), scene:page.scene, answer:page.answer, changes:page.changes, full:page.full,
    }));
    try {
      const response = await fetch(url, {
        method:'PUT', headers:{'Content-Type':'application/json'},
        body:JSON.stringify({revision, pages:records}), signal:AbortSignal.timeout(3000),
      });
      if (response.status === 409) return warn('其他页面已更新存档，本页修改未同步。请刷新查看最新版本');
      if (!response.ok) throw new Error('场景保存失败');
      revision = (await response.json()).revision;
      dirty = false;
      save();
    } catch {
      warn('场景尚未同步到服务端，请保留当前标签页，稍后重试');
    }
  }

  return {
    load, commit,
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
      return {current:metadata(pages.at(-1)), history:pages.slice(0,-1).map(metadata)};
    },
    arrive(payload, info, opening) {
      if (opening) pages = [];
      pages.push(entry(payload, info));
      if (pages.length > 6) pages.splice(1,1);
      save(true);
    },
    resume(page, answer) {
      const index = pages.indexOf(page);
      if (index < 0) throw new Error('场景已过期');
      pages.length = index + 1;
      page.answer = answer;
      save(true);
    },
    update(answer, ops, info) {
      const page = pages.at(-1);
      page.answer = answer;
      const edits = persistentEdits(ops);
      if (edits.length) {
        const changes = [...(page.changes || []), ...edits];
        // 不截断旧记录，后面的修改可能依赖之前创建的节点和动作。
        if (page.full || changes.length > 256 || JSON.stringify(changes).length > 180000) {
          page.full = true;
          warn('此场景的修改记录已满，新的修改仅在当前页面有效');
        } else {
          page.changes = changes;
          if (info) {
            if (info.title) page.title = info.title;
            page.objects = info.objects;
            page.appearance = info.appearance;
          }
        }
      }
      save(true);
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
