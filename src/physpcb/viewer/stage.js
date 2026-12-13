import * as T from './vendor.js';
import { BoardView, bounds, colorRanges } from './board.js';

const $ = id => document.getElementById(id);
const vec = (...args) => new T.Vector3(...args);

export class Stage {
  constructor(onPick) {
    const canvas = this.canvas = $('pcb');
    const renderer = this.renderer = new T.WebGLRenderer({canvas, alpha: true, antialias: true});
    renderer.setPixelRatio(Math.min(devicePixelRatio, 2));
    this.clip = new T.Plane(vec(-1, 0, 0), 1e6);
    renderer.clippingPlanes = [this.clip];
    this.camera = new T.OrthographicCamera(-1, 1, 1, -1, .01, 1e5);
    this.camera.up.set(0, 0, 1);
    this.camera.position.set(0, -3, 4);
    const controls = this.controls = new T.OrbitControls(this.camera, canvas);
    controls.addEventListener('change', () => this.request());
    this.views = [];
    this.width = this.height = 1;
    this.fitZoom = 1;
    let start = null;
    canvas.addEventListener('pointerdown', e => start = e.isPrimary ? [e.clientX, e.clientY] : null);
    canvas.addEventListener('pointerup', e => {
      if (e.button !== 0 || !start || Math.hypot(e.clientX - start[0], e.clientY - start[1]) > 5) return;
      const idx = this.paired && e.offsetX >= this.width ? 1 : 0;
      const mouse = new T.Vector2((e.offsetX / this.width - idx) * 2 - 1, 1 - 2 * e.offsetY / this.height);
      const ray = new T.Raycaster();
      ray.setFromCamera(mouse, this.camera);
      const view = this.views[idx];
      if (view) onPick(view, view.pick(ray, this.clip.constant));
    });
    new ResizeObserver(() => this.resize()).observe(canvas);
  }

  load(data, paired) {
    const first = !this.views.length;
    this.current?.dispose();
    this.original?.dispose();
    this.data = data;
    this.box = bounds([data.original, data.board]);
    this.camera.far = this.box.size * 12;
    this.current = new BoardView(data.board, data.net, this.box.size, data.trace?.changes?.patches);
    this.original = null;
    this.pair(paired);
    if (first) this.orient();
  }

  pair(value) {
    const {original, net} = this.data;
    this.paired = value;
    if (value && !this.original) this.original = new BoardView(original, net, this.box.size);
    this.views = value ? [this.original, this.current] : [this.current];
    this.ranges = colorRanges(this.views.map(v => v.board));
    $('canvas-box').classList.toggle('paired', value);
    this.resize();
  }

  resize() {
    const w = this.canvas.clientWidth, h = this.canvas.clientHeight;
    if (!this.views.length || !w || !h) return;
    this.width = w / this.views.length;
    this.height = h;
    this.renderer.setSize(w, h, false);
    this.fit(false);
  }

  orient(top = false, bottom = false) {
    if (!this.box) return;
    const {camera, controls, box} = this;
    const direction = top ? vec(0, -.00001, 1) : vec(.47, -1, bottom ? -1.23 : 1.23);
    camera.position.copy(box.center).addScaledVector(direction.normalize(), box.size * 3);
    controls.target.copy(box.center);
    controls.update();
    this.fit();
  }

  fit(reset = true) {
    if (!this.box) return;
    const {box, controls, width, height, camera} = this;
    const factor = reset ? 1 : camera.zoom / this.fitZoom;
    if (reset) {
      camera.position.sub(controls.target).add(box.center);
      controls.target.copy(box.center);
    }
    const inv = camera.quaternion.clone().invert();
    let mx = 1, my = 1;
    const pad = (this.current.spread || 0) * box.size * .0008 * (this.current.layers.size - 1);
    for (const x of [box.minX, box.maxX]) for (const y of [box.minY, box.maxY])
      for (const z of [box.bottom - pad, box.top + pad]) {
        const p = vec(x, y, z).sub(box.center).applyQuaternion(inv);
        mx = Math.max(mx, Math.abs(p.x));
        my = Math.max(my, Math.abs(p.y));
      }
    this.fitZoom = Math.min(width * .435 / mx, height * .41 / my);
    controls.minZoom = this.fitZoom * .2;
    controls.maxZoom = this.fitZoom * 72;
    Object.assign(camera, {left: -width/2, right: width/2, top: height/2, bottom: -height/2,
      zoom: this.fitZoom * factor});
    camera.updateProjectionMatrix();
    controls.update();
    this.request();
  }

  zoom(factor) {
    const {camera, controls} = this;
    camera.zoom = Math.max(controls.minZoom, Math.min(controls.maxZoom, camera.zoom * factor));
    camera.updateProjectionMatrix();
    this.request();
  }

  focus(point) {
    const {camera, controls} = this;
    camera.position.sub(controls.target).add(point);
    controls.target.copy(point);
    controls.update();
    if (camera.zoom < this.fitZoom * 2) this.zoom(this.fitZoom * 2 / camera.zoom);
  }

  update(state) {
    const changed = state.spread !== this.current.spread;
    const {minX, maxX} = this.box;
    this.clip.constant = state.cut === 100 ? Infinity : minX + state.cut * .01 * (maxX - minX);
    for (const v of this.views) {
      let frame = state.frame;
      if (v !== this.current) {
        if (frame?.t == null) frame = v.board.frames.find(f => f.t === null);
        else {
          const time = frame.t;
          frame = v.board.frames.filter(f => f.t != null)
            .sort((a, b) => Math.abs(a.t-time) - Math.abs(b.t-time))[0];
        }
      }
      v.spread = state.spread;
      v.update({...state, frame, ranges: this.ranges});
    }
    if (changed) this.fit(false);
    this.request();
  }

  request() {
    if (this.pending) return;
    this.pending = requestAnimationFrame(() => {
      this.pending = null;
      const {renderer, camera, width, height} = this;
      renderer.setScissorTest(true);
      this.views.forEach((v, i) => {
        renderer.setViewport(i * width, 0, width, height);
        renderer.setScissor(i * width, 0, width, height);
        renderer.render(v.scene, camera);
      });
      renderer.setScissorTest(false);
      this.axes();
      this.positionMarker();
    });
  }

  axes() {
    const {camera} = this;
    const ctx = $('axes').getContext('2d');
    ctx.clearRect(0, 0, 156, 156);
    ctx.lineWidth = 3;
    ctx.font = 'bold 22px Consolas';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'center';
    const inv = camera.quaternion.clone().invert();
    ['X', 'Y', 'Z'].map((axis, i) => ({axis, p: vec().setComponent(i, 1).applyQuaternion(inv),
      color: ['#f88479', '#82dea5', '#7db9ff'][i]})).sort((a, b) => a.p.z - b.p.z)
      .forEach(({axis, p, color}) => {
        ctx.strokeStyle = ctx.fillStyle = color;
        ctx.beginPath(); ctx.moveTo(78, 78); ctx.lineTo(78 + p.x*46, 78 - p.y*46); ctx.stroke();
        ctx.fillText(axis, 78 + p.x*62, 78 - p.y*62);
      });
    const mm = (this.width < 550 ? 50 : 95) / camera.zoom;
    const base = 10 ** Math.floor(Math.log10(mm));
    const dist = [5, 2, 1].find(n => n * base <= mm) * base;
    $('scale').textContent = Number(dist.toPrecision(2)) + ' mm';
    $('scale').style.width = dist * camera.zoom + 'px';
  }

  point() {
    const {view, x, y, layer, dz = 0} = this.probe;
    return vec(x, y, view.layers.get(layer).viewZ + dz);
  }

  positionMarker() {
    const el = $('marker');
    el.hidden = true;
    if (!this.probe) return;
    const {view, x, layer} = this.probe;
    const i = this.views.indexOf(view);
    if (i < 0 || x > this.clip.constant || !view.layers.get(layer)?.group.visible) return;
    const p = this.point().project(this.camera);
    if (Math.abs(p.x) >= 1 || Math.abs(p.y) >= 1) return;
    el.style.left = ((p.x + 1) / 2 + i) * this.width + 'px';
    el.style.top = (1 - p.y) * this.height / 2 + 'px';
    el.hidden = false;
  }
}
