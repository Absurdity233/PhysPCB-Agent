const $ = id => document.getElementById(id);
const metrics = {drop_mv: '压降 mV', rise_c: '温升 °C', peak_mohm: '阻抗 mΩ', edits: '改动数',
  cost: '扰动代价', area: '变更铜区 mm²'};
let active, rows = [], select;
const colors = ['#86ecd0', '#86b5d0', '#ef9078'];

export function preparePlot(data, switchTo) {
  rows = data.candidates.map(row => ({...row, cost: row.disturbance?.cost, area: row.disturbance?.changed_copper_mm2}));
  active = data.candidate;
  select = switchTo;
  $('scatter').hidden = rows.length < 2;
  if (rows.length < 2) return;
  document.querySelectorAll('.keys span').forEach((s, i) => s.style.setProperty('--point', colors[i] || 'transparent'));
  for (const axis of ['vertical', 'horizontal']) {
    const menu = $(axis);
    const previous = menu.value;
    menu.replaceChildren();
    for (const [key, label] of Object.entries(metrics)) {
      if (rows.some(r => Number.isFinite(r[key]))) menu.add(new Option(label, key));
    }
    menu.value = previous || (axis === 'horizontal' ? data.trace ? 'cost' : 'edits' : 'drop_mv');
    if (menu.selectedIndex === -1) menu.selectedIndex = 0;
    menu.onchange = draw;
  }
  draw();
}

const number = x => Number(x.toPrecision(3));
function draw() {
  const box = $('plot');
  const w = box.clientWidth, h = box.clientHeight;
  if (!w || !h || rows.length < 2) return;
  const x = $('horizontal').value, y = $('vertical').value;
  const valid = rows.filter(r => Number.isFinite(r[x]) && Number.isFinite(r[y]));
  $('count').textContent = valid.length + ' / ' + rows.length;
  const canvas = document.createElement('canvas');
  canvas.width = w * 2;
  canvas.height = h * 2;
  box.replaceChildren(canvas);
  if (!valid.length) return;
  const ctx = canvas.getContext('2d');
  ctx.scale(2, 2);
  const mx = Math.max(1, ...valid.map(r => r[x])) * 1.04;
  const my = Math.max(1, ...valid.map(r => r[y])) * 1.05;
  const px = v => 46 + v / mx * (w - 66);
  const py = v => h - 24 - v / my * (h - 38);
  ctx.fillStyle = '#a0acb0';
  ctx.strokeStyle = '#333d42';
  ctx.font = '11px Consolas';
  for (let i = 0; i <= 3; i++) {
    const a = px(mx * i / 3), b = py(my * i / 3);
    ctx.beginPath();
    ctx.moveTo(a, py(0)); ctx.lineTo(a, py(my));
    ctx.moveTo(px(0), b); ctx.lineTo(px(mx), b);
    ctx.stroke();
    ctx.textAlign = 'right';
    ctx.fillText(number(my * i / 3), px(0) - 9, b + 3);
    ctx.textAlign = 'center';
    ctx.fillText(number(mx * i / 3), a, h - 5);
  }
  // Keep exact anchors and fan out overlapping hit targets on short leaders.
  const occupied = [];
  for (const r of valid) {
    const ax = px(r[x]), ay = py(r[y]);
    let bx = ax, by = ay;
    const crowded = (u, v) => occupied.some(([a, b]) => Math.abs(u-a) < 17 && Math.abs(v-b) < 17);
    if (crowded(ax, ay)) {
      let distance = Infinity;
      for (let i = 40; i < w-8; i += 18) for (let j = 10; j < h-16; j += 18) {
        const d = Math.hypot(i-ax, j-ay);
        if (d < distance && !crowded(i, j)) { bx = i; by = j; distance = d; }
      }
      ctx.strokeStyle = '#7c8c93';
      ctx.beginPath(); ctx.moveTo(ax, ay); ctx.lineTo(bx, by); ctx.stroke();
      ctx.fillRect(ax - 1.5, ay - 1.5, 3, 3);
    }
    occupied.push([bx, by]);
    const b = document.createElement('button');
    const details = Object.keys(metrics).filter(k => Number.isFinite(r[k]))
      .map(k => metrics[k] + ' ' + number(r[k])).join(' · ');
    b.title = r.label + ' · ' + details;
    b.setAttribute('aria-label', b.title);
    b.setAttribute('aria-pressed', r.id === active);
    b.style.setProperty('--point', colors[!r.ok ? 2 : r.pareto ? 0 : 1]);
    b.style.left = bx + 'px';
    b.style.top = by + 'px';
    b.onclick = () => select(r.id);
    box.append(b);
  }
}

new ResizeObserver(draw).observe($('plot'));
