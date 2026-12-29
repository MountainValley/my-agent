// 身份和应用版本始终取自宿主。生成的页面只能提供操作名和 JSON 参数。
export function createOperations(userId, canWrite) {
  const url = '/workspace/invoke?user_id=' + encodeURIComponent(userId);
  let pending = 0;
  async function post(call) {
    const response = await fetch(url, {
      method:'POST', headers:{'Content-Type':'application/json','X-Scene-Request':'1'},
      body:JSON.stringify(call), signal:AbortSignal.timeout(10000),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '工作区参数无效');
    return result;
  }
  return async function invoke(binding, {name, args, gesture}) {
    if (!binding) throw new Error('此页面尚未绑定应用');
    if (pending >= 6) throw new Error('操作过于频繁');
    const clicked = gesture && canWrite() && navigator.userActivation?.isActive;
    const call = {binding, name, args, request_id:crypto.randomUUID()};
    if (JSON.stringify(call).length > 34000) throw new Error('输入过长');
    pending++;
    try {
      const result = await post(call);
      if (!result.confirmation) return result;
      if (!clicked || !canWrite()) throw new Error('请在当前页面点击后再写入');
      const prompt = ['确认写入工作区「' + result.workspace + '」？',
        binding.app + ' / ' + name, result.confirmation, JSON.stringify(args)].join('\n');
      if (!window.confirm(prompt) || !canWrite()) throw new Error('已取消写入');
      return await post({...call, confirm:true});
    } finally {
      pending--;
    }
  };
}
