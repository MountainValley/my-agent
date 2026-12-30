// 身份、应用版本和本次调用的读写范围取自宿主。页面只提供操作名和 JSON 参数。
export function createOperations(userId, canWrite) {
  const url = '/workspace/invoke?user_id=' + encodeURIComponent(userId);
  let pending = 0, current;
  async function post(body, mode) {
    pending++;
    try {
      const response = await fetch(url, {
        method:'POST', headers:{'Content-Type':'application/json','X-Scene-Request':mode},
        body, signal:AbortSignal.timeout(10000),
      });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '工作区参数无效');
      return result;
    } finally {
      pending--;
    }
  }

  return async function invoke(binding, {name, args, interaction}) {
    if (!binding) throw new Error('此页面尚未绑定应用');
    const active = Number.isSafeInteger(interaction) && interaction > 0 &&
      canWrite() && navigator.userActivation?.isActive;
    // 同一事件只分配一个写入标识。重复监听器共用结果，参数冲突由工作区回执拒绝。
    if (active && current?.id !== interaction) {
      current = {id:interaction, requestId:crypto.randomUUID(), calls:new Map()};
    }
    const event = active ? current : null;
    const body = JSON.stringify({binding, name, args, request_id:event?.requestId ?? crypto.randomUUID()});
    if (body.length > 34000) throw new Error('输入过长');
    if (event?.calls.has(body)) return event.calls.get(body);
    if (pending >= 6) throw new Error('操作过于频繁');
    const result = post(body, active ? 'action' : 'read');
    event?.calls.set(body, result);
    return result;
  };
}
