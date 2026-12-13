// Shared vocabulary for live NDJSON events and verified snapshot playback.
const phases = {diagnose:'诊断', plan:'规划', trial:'试修', coarse:'粗筛', adaptive:'标称复算',
  full:'全工况复验', selection:'选优', delivery:'交付检查'};
const statuses = {started:'执行中', passed:'通过', failed:'未通过', skipped:'跳过'};
const operators = {
  widen_trace_in_corridor:'局部加宽', push_shove_corridor:'推挤走廊', add_via_array:'加过孔',
  add_parallel_layer_shunt:'异层分流', widen_and_shunt:'加宽与分流', bridge_pour_neck:'覆铜跨桥',
  decoupling:'去耦优化', relocate_decoupling_cap:'移动去耦电容',
  widen_and_bridge:'加宽与覆铜跨桥', tune_impedance_width:'阻抗调宽', reroute_and_tune:'重布线与调宽',
  fix_silkscreen_and_dfm:'丝印避让', local_astar_reroute:'局部重布线',
};
const tools = {measure_corridor:'走廊测量', via_clearance:'过孔间距检查', refine_pour:'覆铜复算',
  impedance:'阻抗检查', pdn:'PDN 检查', dfm:'制造检查', analyze_physics:'物理体检'};
const sources = {llm:'大模型', rules:'本地规划', fallback:'回退本地规划'};
const $ = id => document.getElementById(id);
const fmt = x => Number.isFinite(x) ? String(+x.toFixed(3)) : '—';

export function describeEvent(e) {
  const title = ['#' + e.seq, e.round && '第' + e.round + '轮', phases[e.phase] || e.phase,
    e.candidate !== 'original' && e.candidate, statuses[e.status] || e.status].filter(Boolean).join(' · ');
  const ops = e.strategy ? [e.strategy] : e.operators || [];
  const final = e.phase === 'selection' || e.phase === 'delivery';
  const probe = e.probe || {};
  const detail = [!final && (sources[e.source] || e.source), !final && (tools[e.tool] || e.tool),
    !final && ops.map(o => operators[o] || o).join(' / '), e.reason,
    Number.isFinite(probe.safe_width_mil) && '走廊 ' + fmt(probe.safe_width_mil) + ' mil，载流所需 ' + fmt(probe.ipc_width_mil) + ' mil',
    Number.isFinite(probe.available_sites) && '可用孔位 ' + probe.available_sites,
    Number.isFinite(probe.peak_j_a_mm2) && '峰值 ' + fmt(probe.peak_j_a_mm2) + ' A/mm²',
    Number.isFinite(e.drop_mv) && (e.phase === 'diagnose' ? '最差工况 ' : '标称 ') + fmt(e.drop_mv) + ' mV',
    Number.isFinite(e.temp_c) && '+' + fmt(e.temp_c) + ' °C'].filter(Boolean).join(' · ');
  return {title, detail};
}

export function replay({go, focus, highlight, paintPlay}) {
  let running = false, timer, events = [], position = 0;
  const play = $('play-events');
  const list = $('event-list');
  function pause() {
    clearTimeout(timer);
    running = false;
    paintPlay(false);
  }
  function visit(index) {
    pause();
    go(events[index]?.seq);
  }
  $('previous-event').onclick = () => visit(position-1);
  $('next-event').onclick = () => visit(position+1);
  list.onchange = () => visit(list.selectedIndex);
  $('event-result').onclick = () => visit(events.length);
  play.onclick = () => {
    if (running) return pause();
    running = true;
    paintPlay(true);
    go(events[position >= events.length-1 ? 0 : position+1].seq);
  };
  function show(data, state) {
    const {trace} = data;
    $('execution').hidden = $('impact').hidden = !trace;
    if (!trace) return;
    events = trace.events;
    const {decision, changes} = trace;
    position = events.findIndex(e => e.seq === trace.active);
    if (position < 0) position = events.length;
    list.replaceChildren();
    for (const event of events) {
      const item = describeEvent(event);
      const opt = new Option(item.title, event.seq);
      opt.title = item.detail;
      list.add(opt);
    }
    list.add(new Option('精修结果 · ' + data.candidate, ''));
    list.selectedIndex = position;
    $('previous-event').disabled = position === 0;
    $('next-event').disabled = position >= events.length-1;
    $('event-result').disabled = position === events.length && trace.selected === data.candidate;
    $('decision').textContent = trace.signed_off ? '已签核' :
      ({failed:'官方复验失败', unverified:'官方未验证'})[trace.official] || '未签核';
    $('decision').classList.toggle('warn', !trace.signed_off);
    const result = [decision?.reason, ...(decision?.advice || [])].filter(Boolean).join(' · ');
    $('decision-reason').textContent = '最终保留 ' + (trace.selected === 'original' ? '原板' : trace.selected) + ' · ' + result;
    const event = events[position];
    const text = event ? [describeEvent(event).detail, trace.failure].filter(Boolean).join(' · ') : result;
    const summary = $('event-summary');
    summary.textContent = (trace.no_snapshot ? '此步无落盘改版，显示原板 · ' : '') + text;
    summary.className = event?.status || '';
    summary.title = summary.textContent;
    const info = $('impact-info');
    info.replaceChildren();
    const patches = changes?.patches || [];
    $('impact-tools').hidden = !patches.length;
    if (changes) {
      const d = changes.metrics;
      const add = (value, cls = '') => {
        const span = document.createElement('span');
        span.className = cls;
        span.textContent = value;
        info.append(span);
      };
      add('保留原铜 ' + fmt(d.retained_pct) + '%');
      add('扰动 ' + fmt(d.cost));
      add('增铜 ' + fmt(d.added_copper_mm2) + ' mm²', 'added');
      add('减铜 ' + fmt(d.removed_copper_mm2) + ' mm²', 'removed');
      add('过孔变更 ' + d.via_changes);
      add('移动器件 ' + d.moved_components);
      add('位移 ' + fmt(d.displacement_mm) + ' mm');
    }
    let idx = -1;
    function link() {
      const btn = $('highlight');
      btn.setAttribute('aria-pressed', String(state.highlight && state.mode === 'pcb'));
      $('focus-edit').querySelector('span').textContent = idx < 0 ? '定位改动' : (idx+1) + ' / ' + patches.length;
    }
    $('highlight').onclick = () => { highlight(!state.highlight || state.mode !== 'pcb'); link(); };
    $('focus-edit').onclick = () => { idx = (idx+1)%patches.length; focus(patches[idx]); link(); };
    link();
    if (running && position < events.length-1) {
      timer = setTimeout(() => go(events[position+1].seq), 1280);
    } else if (running) pause();
  }
  return {show, pause};
}
