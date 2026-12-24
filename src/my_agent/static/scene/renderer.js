// 全部托管图层共用一个时钟。使用 CSS 像素绘图，限制高分屏的像素与帧开销。
export function createRenderer(reduced, report) {
  const layers = new Map();
  let frame, last = -Infinity, covered = false, interval = 1000 / 30;

  function paint({canvas, ctx, draw}, time) {
    const scale = Math.min(devicePixelRatio || 1, Math.sqrt(1500000 / (innerWidth * innerHeight)));
    const w = Math.max(1, Math.floor(innerWidth * scale)), h = Math.max(1, Math.floor(innerHeight * scale));
    if (canvas.width !== w || canvas.height !== h) {
      canvas.width = w;
      canvas.height = h;
    }
    ctx.save();
    ctx.setTransform(w / innerWidth, 0, 0, h / innerHeight, 0, 0);
    ctx.clearRect(0, 0, innerWidth, innerHeight);
    ctx.beginPath();
    try { draw(ctx, time); } finally { ctx.restore(); }
  }

  function schedule() {
    if (!frame && layers.size && !document.hidden && !covered) frame = requestAnimationFrame(tick);
  }

  function tick(time) {
    frame = 0;
    if (covered || document.hidden) return;
    if (time - last < interval - 1) return schedule();
    last = time;
    const started = performance.now();
    for (const [name, layer] of layers) {
      if (!layer.canvas.isConnected) {
        layers.delete(name);
        continue;
      }
      try { paint(layer, time); }
      catch (error) {
        layer.canvas.remove();
        layers.delete(name);
        report(error);
      }
    }
    const cost = performance.now() - started;
    interval = cost > 12 ? 1000 / 15 : Math.max(1000 / 30, interval - 1);
    if (!reduced.matches) schedule();
  }

  function addLayer(name, draw) {
    if (!name || typeof draw !== 'function') throw new Error('图层需要名字和绘制函数');
    for (const [id, item] of layers) if (!item.canvas.isConnected) layers.delete(id);
    if (!layers.has(name) && layers.size >= 2) throw new Error('最多两个全屏画布，请复用或移除已有图层');
    const canvas = document.createElement('canvas');
    canvas.dataset.layer = name;
    canvas.style.cssText = 'position:fixed;inset:0;width:100%;height:100%;pointer-events:none';
    const layer = {canvas, ctx: canvas.getContext('2d'), draw};
    paint(layer, performance.now());
    layers.get(name)?.canvas.remove();
    layers.set(name, layer);
    document.body.append(canvas);
    if (!reduced.matches) schedule();
    return canvas;
  }

  function redraw() {
    last = -Infinity;
    schedule();
  }
  document.addEventListener('visibilitychange', redraw);
  reduced.addEventListener('change', redraw);
  window.addEventListener('resize', redraw);
  return {
    addLayer,
    cover(value) { covered = value; if (!value) redraw(); },
  };
}
