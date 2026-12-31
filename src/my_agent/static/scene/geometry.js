// 运行在沙箱内。所有对外坐标均用视口 CSS 像素，包含父容器的矩形裁切。
export function createGeometry(target) {
  const clamp = (v, min, max) => Math.max(min, Math.min(max, v));
  const corrections = new WeakMap();
  const positions = new Map();

  function bounds(node) {
    const inset = parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--input-space')) || 0;
    const pad = Math.min(16, Math.ceil(Math.min(innerWidth, innerHeight) * .03));
    let left = pad, top = pad, right = innerWidth - pad, bottom = innerHeight - inset;
    for (let p = node?.parentElement; p && p !== document.body; p = p.parentElement) {
      const style = getComputedStyle(p);
      if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
      const box = p.getBoundingClientRect();
      if (style.overflowX !== 'visible') {
        left = Math.max(left, box.left);
        right = Math.min(right, box.right);
      }
      if (style.overflowY !== 'visible') {
        top = Math.max(top, box.top);
        bottom = Math.min(bottom, box.bottom);
      }
    }
    return {left, top, right, bottom, width: Math.max(0, right-left), height: Math.max(0, bottom-top)};
  }

  function shift(rect, area, position) {
    const w = area.width - rect.width, h = area.height - rect.height;
    const x = position ? area.left + w * position.x : rect.left;
    const y = position ? area.top + h * position.y : rect.top;
    return [
      clamp(x, area.left, area.left + w) - rect.left,
      clamp(y, area.top, area.top + h) - rect.top,
    ];
  }

  // 变换父级下的一个局部单位未必等于一个屏幕像素，尤其是 SVG viewBox。
  function localDelta(node, dx, dy) {
    const parent = node.parentElement;
    let matrix = parent?.getScreenCTM?.();
    if (!matrix) {
      matrix = new DOMMatrix();
      for (let p = parent; p; p = p.parentElement) {
        const transform = getComputedStyle(p).transform;
        if (transform !== 'none') matrix.preMultiplySelf(new DOMMatrix(transform));
      }
    }
    const {x, y} = new DOMPoint(dx, dy, 0, 0).matrixTransform(matrix.inverse());
    return Number.isFinite(x + y) ? x + 'px ' + y + 'px' : '0px 0px';
  }

  function fit(node, position) {
    if (!node.isConnected || node.closest('[data-bleed]')) return;
    corrections.get(node)?.();
    corrections.delete(node);
    let box = node.getBoundingClientRect();
    if (!box.width || !box.height) return;
    const area = bounds(node);
    if (!area.width || !area.height) return;
    // 叠加静态变换，不占用作者的 transform，不逐帧读布局。
    const animations = [];
    function adjust(frame) {
      const animation = node.animate([frame, frame], {duration: 1, composite: 'add', fill: 'both'});
      animation.pause();
      animations.push(animation);
    }
    const scale = Math.min(area.width / box.width, area.height / box.height);
    if (scale < 1) {
      adjust({scale: String(scale)});
      box = node.getBoundingClientRect();
    }
    const [dx, dy] = shift(box, area, position);
    if (Math.abs(dx) + Math.abs(dy) > .25) adjust({translate: localDelta(node, dx, dy)});
    if (animations.length) {
      // 页面脚本按屏幕位置重写锚点后，旧的边界补偿不能再叠到新坐标上。
      const anchor = () => [node.style.left,node.style.top,node.style.right,node.style.bottom].join(',');
      const baseline = anchor();
      const observer = new MutationObserver(() => {
        if (anchor() === baseline) return;
        positions.delete(node);
        fit(node);
      });
      observer.observe(node,{attributes:true,attributeFilter:['style']});
      corrections.set(node, () => {
        observer.disconnect();
        for (const animation of animations) animation.cancel();
      });
    }
  }

  function place(ref, x, y) {
    const node = target(ref);
    if (!Number.isFinite(x + y)) throw new Error('place 需要 0 到 1 的横纵坐标');
    positions.set(node, {x: clamp(x, 0, 1), y: clamp(y, 0, 1)});
    fit(node, positions.get(node));
    return node;
  }

  function layout() {
    for (const node of positions.keys()) if (!node.isConnected) positions.delete(node);
    const actors = new Set(positions.keys());
    for (const node of document.querySelectorAll('[data-actor], [data-answer], [data-object]')) {
      if (actors.size >= 24) break;
      if (node.matches('[data-actor]')) actors.add(node);
      else if (node.matches('[data-answer]') || (!node.ownerSVGElement && !node.parentElement?.closest('[data-object],[data-actor]'))) {
        const box = node.getBoundingClientRect();
        const caption = node.matches('[data-answer]');
        if (box.height < innerHeight * .85 && (caption || box.width < innerWidth * 1.1) &&
            ((caption && node.ownerSVGElement) || ['absolute','fixed'].includes(getComputedStyle(node).position))) actors.add(node);
      }
    }
    for (const node of actors) fit(node, positions.get(node));
  }

  // 只在动画启动时预检有限个关键位置，限制超出边界的位移。
  function constrain(node, motion, duration) {
    if (!duration || node.closest('[data-bleed]')) return;
    const box = node.getBoundingClientRect(), area = bounds(node);
    if (!box.width || !box.height || box.width > area.width + 1 || box.height > area.height + 1) return;
    const keys = motion.effect.getKeyframes();
    const times = new Set([0, .25, .5, .75, 1]);
    if (keys.length <= 10) for (const key of keys) times.add(key.computedOffset);
    let changed = false;
    const frames = [];
    motion.pause();
    for (const offset of [...times].sort((a,b) => a-b)) {
      motion.currentTime = offset * duration;
      const [dx, dy] = shift(node.getBoundingClientRect(), area);
      const moved = Math.abs(dx) + Math.abs(dy) > .25;
      changed ||= moved;
      frames.push({translate: moved ? localDelta(node, dx, dy) : '0px 0px', offset});
    }
    motion.currentTime = 0;
    motion.play();
    if (changed) return node.animate(frames, {duration, composite: 'add'});
  }

  return {bounds, fit, place, layout, constrain};
}
