// 函数随页面运行时注入沙箱。只在本地读取，不把比较值或对象内容发给宿主。
export function prepareChecks(expected, getObject, state, bounds, undo, bindings) {
  const missing = Symbol();
  const resolve = name => name === '$state' ? state : getObject(name);
  const controls = 'button,a[href],[role="button"]';
  function hit(node) {
    const r = node.getBoundingClientRect();
    if (!r.width || !r.height) return null;
    return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  }
  // 只比较本来就能点到的入口。弹层、主动隐藏的控件和已经替换的旧节点不参与比较。
  const prior = expected.some(item => item.check === 'visible')
    ? [...document.querySelectorAll(controls)].slice(0, 64).filter(el => el.contains(hit(el)) && visible(el))
    : [];
  function reachable(node) {
    if (!visible(node)) return false;
    if (!node.matches(controls)) return true;
    if (!node.contains(hit(node))) {
      throw Object.assign(new Error('目标控件中心无法点击，请检查遮挡和位置'), {reason:'blocked_control'});
    }
    if (node.closest('dialog,[role="dialog"],[aria-modal="true"],[popover]')) return true;
    for (const other of prior) {
      if (other.contains(node) || node.contains(other) || !visible(other)) continue;
      if (node.contains(hit(other))) {
        const error = new Error('目标控件挡住了原入口 ' + other.id.slice(0,64) + '，请错开放置');
        throw Object.assign(error, {reason:'blocked_control'});
      }
    }
    return true;
  }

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

  function cssName(key) {
    return key.startsWith('--') ? key : key.replace(/[A-Z]/g, c => '-' + c.toLowerCase());
  }
  function matchesStyle(node, key, value) {
    if (!(node instanceof Element) || !node.style || !node.isConnected) return false;
    const name = cssName(key);
    // 让同一浏览器规范化颜色、简写和数值。无效声明不能因为两边读回空串而通过。
    const probe = document.createElement('span').style;
    probe.setProperty(name, String(value));
    const want = probe.getPropertyValue(name);
    return (want !== '' || value === '' && (key.startsWith('--') || CSS.supports(name, 'initial'))) &&
      node.style.getPropertyValue(name) === want;
  }
  function scalar(object, key) {
    if (object == null || !key) return missing;
    if (object instanceof Element) {
      if (key === 'textContent') return object.textContent;
      if (key === 'hidden') return object.hasAttribute('hidden');
      if (key === 'display') return getComputedStyle(object).display;
      return object.getAttribute(key) ?? (object.style?.getPropertyValue(cssName(key)) || missing);
    }
    // 不遍历属性路径，不调用页面自定义 getter。
    const value = Object.getOwnPropertyDescriptor(object, key)?.value;
    return ['string', 'boolean', 'number'].includes(typeof value) ? value : missing;
  }

  const checks = expected.map(({target, check = 'equals', property, equals}) => {
    const original = resolve(target);
    const before = check === 'changed' ? scalar(original, property) : missing;
    // 在同一个对象上新增自有数据字段也是变化。只核对字段的存在性，不读取子属性或调用 getter。
    const absent = check === 'changed' && original !== null && typeof original === 'object' &&
      !(original instanceof Element) && !Object.hasOwn(original, property);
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
        case 'exists': return current != null && (!property || scalar(current, property) !== missing);
        case 'absent': return current instanceof Element && current.isConnected && !current.hasAttribute(property);
        case 'style': return matchesStyle(current, property, equals);
        case 'visible': return reachable(current);
        case 'hidden': return current instanceof Element && current.isConnected &&
          !current.checkVisibility({opacityProperty:true,visibilityProperty:true});
        case 'listens': return current instanceof Element && current.isConnected &&
          bindings.get(current)?.has(property);
        case 'removed': return original != null && current == null;
        case 'equals': return scalar(current, property) === equals;
        case 'changed': {
          if (absent) {
            if (original !== current) return false;
            const field = Object.getOwnPropertyDescriptor(current, property);
            return field?.value != null && ['boolean','number','string','object'].includes(typeof field.value);
          }
          const value = scalar(current, property);
          return value !== missing && before !== value &&
            (before !== missing || original instanceof Element && original === current);
        }
        default: return false;
      }
    };
  });
  return () => {
    for (const [i, check] of checks.entries()) {
      if (!check()) throw Object.assign(new Error('第 ' + (i + 1) + ' 项预期结果未达成'), {reason:'check_failed'});
    }
    return checks.length;
  };
}
