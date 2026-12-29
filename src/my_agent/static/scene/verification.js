// 函数随页面运行时注入沙箱。只在本地读取，不把比较值或对象内容发给宿主。
export function prepareChecks(expected, getObject, state, bounds, undo) {
  const missing = Symbol();
  const resolve = name => name === '$state' ? state : getObject(name);

  function visible(node) {
    if (!(node instanceof Element) || !node.isConnected) return false;
    const area = bounds(node), box = node.getBoundingClientRect();
    if (Math.min(area.right, box.right) <= Math.max(area.left, box.left) ||
        Math.min(area.bottom, box.bottom) <= Math.max(area.top, box.top)) return false;
    for (let p = node; p; p = p.parentElement) {
      const style = getComputedStyle(p);
      if (style.display === 'none' || style.visibility !== 'visible' ||
          Number(style.opacity) === 0 || style.contentVisibility === 'hidden') return false;
    }
    return true;
  }

  function scalar(object, key) {
    if (object == null || !key) return missing;
    if (object instanceof Element) {
      if (key === 'textContent') return object.textContent;
      if (key === 'hidden') return object.hasAttribute('hidden');
      return object.getAttribute(key) ?? missing;
    }
    // 不遍历属性路径，不调用页面自定义 getter。
    const value = Object.getOwnPropertyDescriptor(object, key)?.value;
    return ['string', 'boolean', 'number'].includes(typeof value) ? value : missing;
  }

  const checks = expected.map(({target, check = 'equals', property, equals}) => {
    const original = resolve(target);
    const before = check === 'changed' ? scalar(original, property) : missing;
    if (property && original && original !== state && typeof original === 'object' &&
        !(original instanceof Element)) {
      const field = Object.getOwnPropertyDescriptor(original, property);
      if (!field || 'value' in field) undo.push(() => {
        if (field) Object.defineProperty(original, property, field);
        else delete original[property];
      });
    }
    return () => {
      const current = resolve(target);
      switch (check) {
        case 'exists': return current != null;
        case 'visible': return visible(current);
        case 'removed': return original != null && current == null;
        case 'equals': return scalar(current, property) === equals;
        case 'changed': {
          const value = scalar(current, property);
          return before !== missing && value !== missing && before !== value;
        }
        default: return false;
      }
    };
  });
  return () => {
    for (const [i, check] of checks.entries()) {
      if (!check()) throw new Error('第 ' + (i + 1) + ' 项预期结果未达成');
    }
    return checks.length;
  };
}
