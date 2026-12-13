import * as Icons from './vendor.js';
import { Stage } from './stage.js';
import { palette, probeTemperature } from './board.js';
import { preparePlot } from './pareto.js';
import { replay } from './agent.js';

const $ = id => document.getElementById(id);
const query = s => document.querySelector(s);
const icons = () => Icons.createIcons({icons: Icons});
const text = (id, value) => { $(id).textContent = value; };
const fmt = (v, places = 2) => Number.isFinite(v) ? Number(v.toFixed(places)).toString() : '—';
const unitTime = s => s > 0 && s < .01 ? fmt(s * 1000, 4) + ' ms' : fmt(s, 4) + ' s';
const pressed = (button, on) => button.setAttribute('aria-pressed', String(on));
const small = matchMedia('(max-width: 820px)');
const state = {hidden: new Set(), devices: true, mode: 'pcb', spread: 0, cut: 100, frame: null, highlight: true};
let stage, data, steps, steady, playing, playback, request, agent;

function icon(button, name) {
  let el = document.createElement('i');
  el.setAttribute('data-lucide', name);
  button.replaceChildren(el);
}

function panel(show) {
  $('sidebar').hidden = !show;
  $('panel').setAttribute('aria-expanded', show);
  pressed($('panel'), show);
}
function closePanel() { if (small.matches) panel(false); }
small.onchange = () => panel(!small.matches);
panel(!small.matches);
$('panel').onclick = () => panel($('sidebar').hidden);
$('workspace').addEventListener('pointerdown', closePanel);

function legend() {
  const m = state.mode;
  const bar = $('legend');
  bar.hidden = m === 'pcb';
  if (bar.hidden) return;
  const {min, max} = stage.ranges[m];
  const scale = palette[m];
  const heat = m === 'heat';
  text('legend-title', heat ? '温度' : '电流幅值');
  text('low', fmt(min, 1));
  text('high', (heat ? fmt(max, 2) : Number(max.toPrecision(3))) + (heat ? ' °C' : ' A'));
  bar.querySelector('div').style.background = 'linear-gradient(90deg,' + scale.join(',') + ')';
}

function metrics() {
  const board = data.board;
  const frame = state.frame;
  const values = [
    ['直流压降', board.drop_mv, 'mV'],
    ['稳态温升', board.rise_c, '°C'],
    ['PDN 峰值', board.peak_mohm, 'mΩ'],
    ['最高结温', Math.max(...Object.values(frame?.junctions ?? {})), '°C'],
  ];
  const section = $('metrics');
  section.replaceChildren();
  for (const [label, v, u] of values) {
    const pair = document.createElement('div');
    const dt = document.createElement('dt');
    dt.textContent = label;
    const dd = document.createElement('dd');
    dd.textContent = fmt(v) + ' ';
    const unit = document.createElement('small');
    unit.textContent = u;
    dd.append(unit);
    pair.append(dt, dd);
    section.append(pair);
  }
  $('hotspot').disabled = !frame?.hotspot;
  query('#hotspot b').textContent = fmt(frame?.hotspot?.c) + ' °C';
  const hottest = Object.entries(frame?.junctions || {}).sort((a, b) => b[1] - a[1])[0];
  const junction = $('junction');
  junction.hidden = !hottest;
  if (hottest) {
    const device = board.devices.find(d => d.ref === hottest[0]);
    junction.disabled = !device;
    junction.textContent = hottest[0] + ' · 结温 ' + fmt(hottest[1]) + ' °C';
    junction.onclick = () => locate({...device, target: device, dz: device.height * stage.current.layers.get(device.layer).dir});
  }
}

function layerList() {
  const box = $('layers');
  box.replaceChildren();
  const layers = Array.from(stage.current.layers.values());
  text('layer-count', layers.length + ' 层');
  for (const item of [...layers, {name: '器件封装', copper: '#a6afb9'}]) {
    const b = document.createElement('button');
    const {id} = item;
    const toggle = () => {
      const visible = id == null ? state.devices : !state.hidden.has(id);
      pressed(b, visible);
      icon(b, visible ? 'eye' : 'eye-off');
      b.prepend(id == null ? item.name : item.name + '  ·  ' + fmt(item.z, 3) + ' mm');
    };
    toggle();
    b.style.setProperty('--layer', item.copper);
    b.onclick = () => {
      if (id == null) state.devices = !state.devices;
      else if (state.hidden.has(id)) state.hidden.delete(id);
      else state.hidden.add(id);
      toggle();
      icons();
      update();
    };
    box.append(b);
  }
  icons();
}

function showFeedback(info) {
  $('feedback').hidden = !info;
  if (!info) return;
  const box = $('losses');
  box.replaceChildren();
  const status = info.frequency_converged ? '频域已收敛' : '频域未验证';
  text('convergence', status + ' · ' + (info.iterations?.length ?? 0) + ' 轮');
  const table = (headers, rows) => {
    const el = document.createElement('table');
    for (const [i, values] of [headers, ...rows].entries()) {
      const tr = el.insertRow();
      for (const value of values) {
        const cell = document.createElement(i ? 'td' : 'th');
        cell.textContent = value;
        tr.append(cell);
      }
    }
    box.append(el);
  };
  const sig = value => Number.isFinite(value) ? Number(value.toPrecision(5)) : '—';
  const freq = hz => hz >= 1e6 ? sig(hz/1e6) + ' MHz' : hz >= 1e3 ? sig(hz/1e3) + ' kHz' : sig(hz) + ' Hz';
  const peak = document.createElement('div');
  peak.textContent = '阻抗峰值  ' + fmt(info.peak_mohm) + ' mΩ';
  box.append(peak);
  if (info.spectrum?.length) {
    table(['工作频率', '板上损耗 mW'], info.spectrum.map(s => [freq(s.frequency_hz), sig(s.board_w*1000)]));
  } else if (info.excitation === 'dc_only') peak.append(' · 仅直流');
  const caps = Object.entries(info.capacitor_models || {}).filter(([, c]) =>
    c.esr_temperature_supplied || c.supplied?.includes('temperature_curve'));
  if (caps.length) {
    table(['器件', '温度 °C', '容量 µF', 'ESR mΩ'], caps.map(([ref, c]) => [
      ref, fmt(c.temperature_c), sig(c.effective_f*1e6), c.esr_curve ? '频率曲线' : sig(c.esr_ohm * 1000),
    ]));
  }
}

function reasonList() {
  const box = query('#violations div');
  box.replaceChildren();
  const items = data.board.issues;
  $('violations').hidden = !items.length;
  query('#violations span').textContent = items.length;
  for (const item of items) {
    const button = document.createElement('button');
    icon(button, 'triangle-alert');
    button.append(item.id + ' · ' + item.message);
    button.onclick = () => locate({...item, target: {id: item.id}});
    box.append(button);
  }
  icons();
}

function selectProbe(view, hit) {
  stage.probe = hit ? {...hit, view} : null;
  showProbe();
  stage.request();
}

function locate(point) {
  if (!stage.current.layers.has(point.layer)) return;
  closePanel();
  state.hidden.delete(point.layer);
  if (point.target?.ref) state.devices = true;
  state.cut = 100;
  if (point.action) {
    state.mode = 'pcb';
    state.highlight = true;
    state.spread = 72;
    if (stage.current.layers.get(point.layer).dir < 0) stage.orient(false, true);
    else stage.orient();
  } else if (state.frame && state.mode === 'pcb') state.mode = 'heat';
  layerList();
  update();
  selectProbe(stage.current, point);
  stage.focus(stage.point());
}

function showProbe() {
  const hit = stage.probe;
  $('reading').hidden = !hit;
  if (!hit) return;
  const {view, layer, target, x, y} = hit;
  const {board, frame} = view;
  const l = view.layers.get(layer);
  const name = target?.action ? (target.action === 'added' ? '新增铜区' : '移除铜区') :
    target?.ref ?? target?.id ?? '板面测点';
  text('part', (stage.paired ? board.name + ' · ' : '') + name);
  text('coords', l.name + ' · (' + fmt(x, 3) + ', ' + fmt(y, 3) + ') mm');
  const note = [target?.type, target?.net];
  if (target?.action) note.push(fmt(target.area_mm2, 4) + ' mm²');
  const hotspot = hit.hotspot ? frame?.hotspot : null;
  const c = hotspot?.c ?? probeTemperature(board, frame, hit);
  if (Number.isFinite(c)) note.push('板面 ' + fmt(c) + ' °C');
  const j = frame?.junctions[target?.ref];
  if (Number.isFinite(j)) note.push('结温 ' + fmt(j) + ' °C');
  let edgeIndex = hit.flowIndex;
  if (edgeIndex == null && target?.id && frame) {
    edgeIndex = board.flows.reduce((best, e, i) => {
      if (e.id !== target.id || (e.layer !== layer && e.to_layer !== layer)) return best;
      return best == null || Math.abs(frame.amps[i]) > Math.abs(frame.amps[best]) ? i : best;
    }, null);
  }
  if (edgeIndex != null && frame) {
    const amp = frame.amps[edgeIndex];
    const flow = board.flows[edgeIndex];
    const label = hit.sampledFace ? '邻近网格面电流 ' : hit.flowIndex == null ? '本层最大支路电流 ' : '支路电流 ';
    note.push(label + Number(Math.abs(amp).toPrecision(4)) + ' A');
    const a = flow.layer === flow.to_layer ? '(' + fmt(flow.x1) + ', ' + fmt(flow.y1) + ')' : view.layers.get(flow.layer).name;
    const b = flow.layer === flow.to_layer ? '(' + fmt(flow.x2) + ', ' + fmt(flow.y2) + ')' : view.layers.get(flow.to_layer).name;
    if (amp) note.push(amp > 0 ? a + ' → ' + b : b + ' → ' + a);
  }
  text('detail', note.filter(Boolean).join(' · '));
  const issues = board.issues.filter(item => item.id === target?.id || item.id === target?.ref
    || (item.layer === layer && Math.hypot(item.x-x, item.y-y) < .4));
  text('reason', issues.map(i => i.message).join(' · '));
  query('#marker span').textContent = Number.isFinite(j ?? c) ? fmt(j ?? c) + ' °C' : name;
}

function update() {
  if (!data) return;
  stage.update(state);
  const f = state.frame;
  $('spread').value = state.spread;
  $('cut').value = state.cut;
  $('spread-value').value = state.spread + '%';
  $('cut-value').value = state.cut === 100 ? '全部' : state.cut + '%';
  pressed($('separate'), !!state.spread);
  pressed($('slice'), state.cut !== 100);
  pressed($('compare'), stage.paired);
  pressed($('highlight'), state.mode === 'pcb' && state.highlight);
  $('original').hidden = $('selected').hidden = !stage.paired;
  const warnings = [];
  for (const v of stage.views) {
    const board = v.board;
    if (board.warning) warnings.push(board.name + ' · ' + board.warning);
    if (state.mode !== 'pcb' && !v.frame) warnings.push(board.name + ' · 缺少对应物理场');
    if (stage.paired) {
      const fields = [board.name, fmt(board.drop_mv) + ' mV', fmt(board.rise_c) + ' °C'];
      if (v.frame?.t != null) fields.push(unitTime(v.frame.t));
      text(v === stage.current ? 'selected' : 'original', fields.join(' · '));
    }
  }
  $('notice').hidden = !warnings.length;
  text('notice', warnings.join(' / '));
  document.querySelectorAll('[data-mode]').forEach(button => pressed(button, button.dataset.mode === state.mode));
  pressed($('steady'), f?.t == null);
  text('instant', f ? f.t == null ? '稳态' : unitTime(f.t) : '未验证');
  text('phase', f?.t == null ? (steps.length ? steps.length + ' 帧瞬态' : '') : f.label);
  $('frame').value = Math.max(0, steps.indexOf(f));
  $('frame').setAttribute('aria-valuetext', $('instant').textContent);
  if (stage.probe?.hotspot) {
    if (f?.hotspot) Object.assign(stage.probe, f.hotspot);
    else stage.probe = null;
  }
  metrics();
  legend();
  showProbe();
}

function playIcon(on) {
  icon($('play'), on ? 'pause' : 'play');
  $('play').setAttribute('aria-label', on ? '暂停' : '播放瞬态');
  icons();
}

function stop() {
  if (!playing) return;
  playing = false;
  cancelAnimationFrame(playback);
  playIcon(false);
}

function play() {
  agent.pause();
  if (playing) { stop(); return; }
  if (!steps.length) return;
  playing = true;
  playIcon(true);
  if (state.mode === 'pcb') state.mode = 'heat';
  if (state.frame?.t == null || state.frame === steps.at(-1)) state.frame = steps[0];
  update();
  let t = state.frame.t, last = performance.now();
  function tick(now) {
    if (!playing) return;
    t += (now - last) * Number($('speed').value) / 1000;
    last = now;
    let frame = steps[0];
    for (const f of steps) if (f.t <= t) frame = f;
    if (frame !== state.frame) {
      state.frame = frame;
      update();
    }
    if (frame === steps.at(-1)) stop();
    else playback = requestAnimationFrame(tick);
  }
  playback = requestAnimationFrame(tick);
}

function setup(next) {
  const {board, candidates, candidate} = next;
  const paired = stage.paired && next.original && candidate !== 'original';
  next.original ||= board;
  const currentTime = state.frame?.t;
  stage.load(next, !!paired);
  data = next;
  stage.probe = null;
  text('title', next.title);
  text('net', next.net);
  $('title').title = next.title;
  $('sha').title = board.sha256;
  text('sha', 'SHA-256  ' + board.sha256.slice(0, 24) + '…');
  const menu = $('candidate');
  menu.replaceChildren();
  if (candidates.length) {
    for (const c of candidates) {
      const label = c.id === 'original' ? '原始工程' : c.label + (c.ok ? '' : ' · 未通过');
      menu.add(new Option(label, c.id));
    }
    if (!candidates.some(c => c.id === candidate)) menu.add(new Option(candidate + ' · 试修', candidate));
    menu.value = candidate;
  } else menu.add(new Option(board.name, candidate));
  menu.disabled = menu.options.length < 2;
  $('compare').disabled = candidate === 'original' || next.original === board;
  steps = board.frames.filter(f => f.t != null);
  steady = board.frames.find(f => f.t == null);
  state.frame = currentTime != null && steps.length
    ? [...steps].sort((a,b) => Math.abs(a.t-currentTime) - Math.abs(b.t-currentTime))[0] : steady ?? steps[0];
  $('play').disabled = $('speed').disabled = $('frame').disabled = steps.length < 2;
  $('steady').disabled = !steady || !steps.length;
  $('frame').max = Math.max(steps.length - 1, 1);
  query('[data-mode=heat]').disabled = !board.grid || !state.frame;
  query('[data-mode=flow]').disabled = !board.flows.length || !state.frame;
  if (query('[data-mode=' + state.mode + ']').disabled) state.mode = 'pcb';
  layerList();
  reasonList();
  preparePlot(next, switchTo);
  showFeedback(board.feedback);
  agent.show(next, state);
  const anchor = next.trace?.anchor;
  if (anchor) stage.probe = {...anchor, target: anchor, view:stage.current};
  update();
}

async function load(url) {
  stop();
  request?.abort();
  const job = request = new AbortController();
  $('loading').hidden = query('#loading div').hidden = false;
  query('#loading span').textContent = '正在读取工程与物理场…';
  $('retry').hidden = true;
  $('retry').onclick = () => load(url);
  try {
    const response = await fetch('./data' + url.search, {signal: job.signal});
    const next = await response.json();
    if (!response.ok) throw new Error(next.error || response.statusText);
    if (job !== request) return;
    setup(next);
    $('loading').hidden = true;
    if (url.href !== location.href) history.replaceState({}, '', url);
  } catch (e) {
    if (job !== request) return;
    agent.pause();
    if (data) $('candidate').value = data.candidate;
    query('#loading div').hidden = true;
    query('#loading span').textContent = '加载失败 · ' + e.message;
    $('retry').hidden = false;
    console.error(e);
  }
}

function switchTo(id) {
  agent.pause();
  closePanel();
  const url = new URL(location.href);
  url.searchParams.delete('step');
  url.searchParams.set('candidate', id);
  load(url);
}

function init() {
  icons();
  stage = new Stage(selectProbe);
  agent = replay({
    go(seq) {
      closePanel();
      const url = new URL(location.href);
      url.searchParams.delete('candidate');
      url.searchParams.delete('step');
      if (seq != null) url.searchParams.set('step', seq);
      state.mode = 'pcb';
      state.highlight = true;
      load(url);
    },
    focus: patch => locate({...patch, target: patch}),
    highlight(value) {
      state.mode = 'pcb';
      state.highlight = value;
      if (stage.probe?.target?.action) stage.probe = null;
      update();
    },
    paintPlay(on) {
      icon($('play-events'), on ? 'pause' : 'play');
      $('play-events').setAttribute('aria-label', on ? '暂停回放' : '回放 Agent');
      icons();
    },
  });
  $('candidate').onchange = e => switchTo(e.target.value);
  $('compare').onclick = () => {
    stage.pair(!stage.paired);
    stage.probe = null;
    update();
  };
  $('separate').onclick = () => { state.spread = state.spread ? 0 : 76; update(); };
  $('slice').onclick = () => { state.cut = state.cut < 100 ? 100 : 56; update(); };
  for (const key of ['spread','cut']) $(key).oninput = e => { state[key] = +e.target.value; update(); };
  $('plus').onclick = () => stage.zoom(1.3);
  $('minus').onclick = () => stage.zoom(1/1.3);
  $('reset').onclick = () => stage.orient();
  $('fit').onclick = () => stage.fit();
  $('top').onclick = () => stage.orient(true);
  $('hotspot').onclick = () => locate({...state.frame.hotspot, hotspot: true});
  $('marker').onclick = () => stage.focus(stage.point());
  $('dismiss').onclick = () => selectProbe(null, null);
  $('play').onclick = play;
  $('steady').onclick = () => { stop(); state.frame = steady; update(); };
  $('frame').oninput = e => {
    stop();
    if (state.mode === 'pcb') state.mode = 'heat';
    state.frame = steps[e.target.value];
    update();
  };
  document.querySelectorAll('[data-mode]').forEach(button => {
    button.onclick = () => { state.mode = button.dataset.mode; update(); };
  });
  load(new URL(location.href));
}

try { init(); }
catch (error) {
  query('#loading div').hidden = true;
  query('#loading span').textContent = '三维场景初始化失败，请检查 WebGL 2 是否可用。';
  console.error(error);
}
