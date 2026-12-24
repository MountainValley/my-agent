// 文本模型也能读手绘。只观察用户实际操作过的绘图区，发送时才读取缩略像素。
export function observeDrawing() {
  let surface, current, strokes = [];
  const scratch = document.createElement('canvas');
  const width = scratch.width = 40, height = scratch.height = 20;
  const ctx = scratch.getContext('2d', {willReadFrequently: true});
  const clamp = n => Math.max(0, Math.min(100, Math.round(n)));

  function sample(event) {
    if (!current || current.id !== event.pointerId || !event.isTrusted) return;
    const {left, top, width, height} = current.box;
    const x = clamp((event.clientX-left)*100/width);
    const y = clamp((event.clientY-top)*100/height);
    const points = current.points;
    const last = points.at(-1);
    if (last && x === last[0] && y === last[1]) return;
    if (points.length >= 160) current.points = points.filter((_, i) => !(i % 2));
    current.points.push([x, y]);
  }

  document.addEventListener('pointerdown', event => {
    if (!event.isTrusted) return;
    const node = event.target.closest('canvas,[data-drawing]');
    if (!node) return;
    if (surface !== node) strokes = [];
    surface = node;
    current = {id: event.pointerId, points: [], box: node.getBoundingClientRect()};
    strokes.push(current);
    if (strokes.length > 10) strokes.shift();
    sample(event);
  }, true);
  document.addEventListener('pointermove', sample, {capture: true, passive: true});
  document.addEventListener('pointerup', event => { sample(event); current = null; }, true);
  document.addEventListener('pointercancel', () => { current = null; }, true);

  function pixels(node) {
    if (!(node instanceof HTMLCanvasElement) || !node.width || !node.height) return null;
    try {
      ctx.imageSmoothingQuality = 'high';
      ctx.clearRect(0, 0, width, height);
      ctx.drawImage(node, 0, 0, width, height);
      const rgba = ctx.getImageData(0, 0, width, height).data;
      // 以边缘的典型颜色作底色，保留透明度差异，支持在雾面上擦出图案。
      const border = [];
      const values = [];
      for (let i = 0; i < rgba.length; i += 4) {
        const a = rgba[i+3];
        const pixel = [rgba[i]*a/255, rgba[i+1]*a/255, rgba[i+2]*a/255, a];
        values.push(pixel);
        const col = (i/4)%width;
        if (col === 0 || col === width-1 || i/4 < width || i/4 >= width*(height-1)) border.push(pixel);
      }
      const base = [0,1,2,3].map(c => border.map(p => p[c]).sort((a,b) => a-b)[border.length>>1]);
      const contrast = values.map(p => Math.max(...p.map((c, i) => Math.abs(c-base[i]))));
      const threshold = Math.max(6, Math.max(...contrast)*.28);
      if (Math.max(...contrast) < 2) return '';
      const rows = [];
      for (let y = 0; y < height; y++) {
        rows.push(contrast.slice(y*width, (y+1)*width).map(v => v >= threshold ? '#' : '.').join(''));
      }
      return rows.join('\n');
    } catch {
      scratch.width = width;
      return null;
    }
  }

  function read(node = surface) {
    if (!node?.isConnected || !node.getClientRects().length) return '';
    const bitmap = pixels(node);
    if (bitmap === '') {
      if (node === surface) strokes = [];
      return '画布当前为单一底色，看不到笔迹。';
    }
    const lines = node === surface ? strokes.slice(-7).map(({points}) => {
      const count = Math.min(10, points.length);
      return Array.from({length:count}, (_, i) => points[Math.round(i*(points.length-1)/Math.max(1,count-1))].join(',')).join(' ');
    }) : [];
    return [
      '当前绘图区 ' + (node.id || node.tagName) + '，左上为原点，向右向下为正。',
      bitmap ? '即时像素缩略图（# 是与底色有差异的部分）\n' + bitmap : '无法读取像素。',
      lines.length ? '最近的指针轨迹（每笔一行，坐标 0~100，以当前像素为准）\n' + lines.join('\n') : '',
    ].join('\n');
  }
  return {read, pixels};
}
