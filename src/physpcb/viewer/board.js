import * as T from './vendor.js';

export const palette = {
  heat: ['#283889', '#1e82be', '#23c9b2', '#dadf58', '#ffaa35', '#ee482e', '#aa153f'],
  flow: ['#4275b4', '#43dcf1', '#90f7be', '#ffe95c', '#ff7f32'],
};
const ramp = Object.fromEntries(Object.entries(palette).map(([name, colors]) =>
  [name, colors.map(s => new T.Color(s))]));
const white = new T.Color(0xffffff);
const vec = (...args) => new T.Vector3(...args);
const upright = vec(0, 1, 0);

function shade(mode, value, range, out = new T.Color()) {
  const stops = ramp[mode];
  const v = Math.min(1, Math.max(0, (value - range.min) / (range.max - range.min)));
  const p = v * (stops.length - 1), i = Math.floor(p);
  return out.copy(stops[i]).lerp(stops[Math.min(i + 1, stops.length - 1)], p - i);
}

export function colorRanges(boards) {
  let min = Infinity, max = -Infinity, peak = 0;
  for (const board of boards) {
    for (const f of board.frames) {
      min = Math.min(min, board.ambient_c ?? Infinity);
      max = Math.max(max, f.hotspot?.c ?? -Infinity);
      for (const c of Object.values(f.junctions)) {
        min = Math.min(min, c);
        max = Math.max(max, c);
      }
      for (const a of f.amps) peak = Math.max(peak, Math.abs(a));
    }
  }
  if (!Number.isFinite(min)) min = 0;
  return { heat: {min, max: Math.max(min + .01, max)}, flow: {min: 0, max: Math.max(peak, 1e-9)} };
}

function polygon(rings) {
  const [outer, ...holes] = rings.map(ring => ring.map(([x, y]) => new T.Vector2(x, y)));
  const shape = new T.Shape(outer);
  shape.holes = holes.map(h => new T.Path(h));
  return shape;
}

function setUV(g, grid) {
  if (!grid) return;
  const {x, y} = grid;
  const {position, uv} = g.attributes;
  for (let i = 0; i < uv.count; ++i)
    uv.setXY(i, (position.getX(i) - x[0]) / (x.at(-1) - x[0]),
      (position.getY(i) - y[0]) / (y.at(-1) - y[0]));
}

function makeTexture(grid) {
  if (!grid) return null;
  const w = grid.x.length - 1, h = grid.y.length - 1;
  const tex = new T.DataTexture(new Uint8Array(w * h * 4), w, h);
  tex.colorSpace = T.SRGBColorSpace;
  tex.magFilter = tex.minFilter = T.NearestFilter;
  return tex;
}

function updateTexture(tex, values, range) {
  const bytes = tex.image.data, color = new T.Color();
  values.forEach((v, i) => {
    shade('heat', v, range, color).convertLinearToSRGB();
    bytes[4 * i] = Math.round(color.r * 255);
    bytes[4 * i + 1] = Math.round(color.g * 255);
    bytes[4 * i + 2] = Math.round(color.b * 255);
    bytes[4 * i + 3] = 255;
  });
  tex.needsUpdate = true;
}

const copperColor = ['#e4a960', '#ed7859', '#61b4d6', '#c897da', '#91c48b', '#e6c278'];
const slabColor = ['#107059', '#703f36', '#264f65', '#4f4667', '#3e6453', '#665b38'];

function material(color, metalness = .08, roughness = .58) {
  return new T.MeshStandardMaterial({color, metalness, roughness, side: T.DoubleSide});
}

function itemForFace(ranges, face) {
  let a = 0, b = ranges.length - 1;
  while (a < b) {
    const i = Math.floor((a + b) / 2);
    if (ranges[i].end <= face) a = i + 1;
    else b = i;
  }
  return ranges[a].item;
}

function addCopper(layer, items, grid, net) {
  const geometries = [], ranges = [];
  let end = 0;
  for (const item of items) {
    const g = new T.ShapeGeometry(polygon(item.rings));
    if (!g.index.count) continue;
    const pad = item.type === 'PAD' || item.type === 'VIA';
    const pour = /POUR|FILL/.test(item.type);
    const z = pad ? .018 : pour ? .002 : .01;
    g.translate(0, 0, layer.dir * z);
    let tint = layer.copper;
    if (pour) tint = '#288665';
    if (pad) tint = '#ffcf82';
    if (item.net === net) tint = '#f78a39';
    const c = new T.Color(tint);
    const data = new Float32Array(g.attributes.position.count * 3);
    for (let i = 0; i < data.length; i += 3) c.toArray(data, i);
    g.setAttribute('color', new T.Float32BufferAttribute(data, 3));
    geometries.push(g);
    end += g.index.count / 3;
    ranges.push({end, item});
  }
  if (!geometries.length) return;
  // One draw call per layer, retaining triangle ranges for element-level picking.
  const geo = T.mergeGeometries(geometries);
  setUV(geo, grid);
  const mat = material(white, .16, .38);
  mat.vertexColors = true;
  const mesh = new T.Mesh(geo, mat);
  mesh.userData = {layer: layer.id, ranges};
  layer.surfaces.push({mesh, mat});
  layer.group.add(mesh);
}

function addDevices(layer, devices) {
  for (const d of devices) {
    if (!(d.w > 0 && d.h > 0 && d.height > 0)) continue;
    const small = Math.min(d.w, d.h, d.height);
    const tint = /^C\d/.test(d.ref) ? '#b8956a' : /^J\d|^P\d/.test(d.ref) ? '#c9cccb' : '#2c313a';
    const body = new T.Mesh(new T.RoundedBoxGeometry(d.w, d.h, d.height, 1, Math.min(.18, small * .12)),
      material(tint, .045, .8));
    body.rotation.z = d.angle * Math.PI / 180;
    body.position.set(d.x, d.y, layer.dir * (d.height / 2 + .024));
    body.userData = {layer: layer.id, item: d, tint};
    layer.parts.add(body);
  }
}

function addChanges(layer, patches) {
  for (const [action, color] of [['added', '#5ef6e2'], ['removed', '#ff8399']]) {
    const geometries = [], ranges = [];
    let end = 0;
    for (const patch of patches) {
      if (patch.layer !== layer.id || patch.action !== action) continue;
      const g = new T.ShapeGeometry(polygon(patch.rings));
      if (!g.index.count) continue;
      geometries.push(g);
      end += g.index.count / 3;
      ranges.push({end, item: patch});
    }
    if (!geometries.length) continue;
    const mesh = new T.Mesh(T.mergeGeometries(geometries),
      new T.MeshBasicMaterial({color, side: T.DoubleSide}));
    mesh.position.z = layer.dir * .027;
    mesh.userData = {layer: layer.id, ranges};
    layer.changes.add(mesh);
  }
  layer.group.add(layer.changes);
}

function makeLayer(board, source, i, net) {
  const layers = board.layers;
  const dir = i === layers.length - 1 && i ? -1 : 1;
  const index = i % copperColor.length;
  const layer = {...source, index: i, dir, copper: copperColor[index], group: new T.Group(),
    parts: new T.Group(), surfaces: [], tex: makeTexture(board.grid)};
  layer.heat = new T.MeshBasicMaterial({map: layer.tex, side: T.DoubleSide});
  const shape = polygon(board.outline);
  for (const via of board.vias) {
    if (via.drill <= 0) continue;
    const hole = new T.Path();
    hole.absarc(via.x, via.y, via.drill / 2, 0, Math.PI * 2, true);
    shape.holes.push(hole);
  }
  const next = layers[i + 1];
  // Keep the copper faces at the measured depths; separate the back face
  // from the last substrate by a small clearance to avoid z-fighting.
  const clearance = i === layers.length - 2 ? .035 : .001;
  const depth = next ? Math.max(.001, source.z - next.z - clearance) : .03;
  const geo = new T.ExtrudeGeometry(shape, {depth, bevelEnabled: false, curveSegments: 6});
  geo.translate(0, 0, dir < 0 ? 0 : -depth);
  setUV(geo, board.grid);
  const slab = new T.Mesh(geo, material(slabColor[index]));
  slab.userData = {layer: source.id};
  layer.surfaces.push({mesh: slab, mat: slab.material, slab: true});
  layer.group.add(slab);
  addCopper(layer, board.copper.filter(item => item.layer === source.id), board.grid, net);
  addDevices(layer, board.devices.filter(d => d.layer === source.id));
  layer.group.add(layer.parts);
  return layer;
}

function makeInstanced(geo, mat, count, type) {
  const mesh = new T.InstancedMesh(geo, mat, Math.max(count, 1));
  mesh.userData = {type, index: []};
  mesh.frustumCulled = false;
  mesh.count = 0;
  return mesh;
}

function place(mesh, tr, i, color) {
  tr.updateMatrix();
  mesh.userData.index[mesh.count] = i;
  mesh.setMatrixAt(mesh.count, tr.matrix);
  if (color) mesh.setColorAt(mesh.count, color);
  ++mesh.count;
}

function refresh(mesh) {
  mesh.instanceMatrix.needsUpdate = true;
  if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
  mesh.boundingSphere = null;
}

function cylinders(board) {
  return makeInstanced(new T.CylinderGeometry(1, 1, 1, 12, 1, true),
    material('#df9e52', .28, .4), board.vias.length, 'via');
}

function projectVia(mesh, board, layers) {
  const tr = new T.Object3D();
  tr.rotation.x = Math.PI / 2;
  mesh.count = 0;
  board.vias.forEach((via, i) => {
    const a = layers.get(via.from), b = layers.get(via.to);
    if (!a || !b || !a.group.visible || !b.group.visible || via.drill <= 0) return;
    tr.position.set(via.x, via.y, (a.viewZ + b.viewZ) / 2);
    tr.scale.set(via.drill / 2, Math.abs(a.viewZ - b.viewZ) + .04, via.drill / 2);
    place(mesh, tr, i);
  });
  refresh(mesh);
}

function drawFlows(view, range) {
  const {board, arrows, lines, layers, frame} = view;
  const tr = new T.Object3D(), delta = vec(), start = vec(), tint = new T.Color();
  arrows.count = lines.count = 0;
  board.flows.forEach((edge, i) => {
    const a = layers.get(edge.layer), b = layers.get(edge.to_layer);
    const amp = frame.amps[i];
    if (!a?.group.visible || !b?.group.visible || !amp) return;
    const z1 = a.viewZ + a.dir * .07, z2 = b.viewZ + b.dir * .07;
    start.set(edge.x1, edge.y1, z1);
    delta.set(edge.x2 - edge.x1, edge.y2 - edge.y1, z2 - z1);
    const length = delta.length();
    if (length < 1e-6) return;
    if (amp < 0) {
      start.add(delta);
      delta.negate();
    }
    const weight = Math.sqrt(Math.abs(amp) / range.max);
    const barrel = a !== b && view.barrelRadius.get(edge.id);
    const radius = barrel ? Math.max(view.size * .001, barrel * 1.15) :
      Math.min(length * .14, view.size * (.0011 + weight * .0018));
    shade('flow', Math.abs(amp), range, tint);
    tr.quaternion.setFromUnitVectors(upright, delta.clone().normalize());
    tr.position.copy(start).addScaledVector(delta, .5);
    const thickness = barrel ? radius : radius * .52;
    tr.scale.set(thickness, length, thickness);
    place(lines, tr, i, tint);
    tr.scale.set(radius * 1.8, Math.min(length * .55, radius * 5), radius * 1.8);
    tr.position.copy(start).addScaledVector(delta, .67);
    place(arrows, tr, i, tint);
  });
  refresh(lines);
  refresh(arrows);
}

export function bounds(boards) {
  const xs = [], ys = [];
  let top = 0, bottom = 0;
  for (const board of boards) {
    for (const [x, y] of board.outline[0]) { xs.push(x); ys.push(y); }
    const z = board.layers[0].z;
    top = Math.max(top, z);
    for (const d of board.devices) {
      if (d.layer === board.layers[0].id) top = Math.max(top, d.height + z);
      else bottom = Math.min(bottom, -d.height);
    }
  }
  const minX = Math.min(...xs), maxX = Math.max(...xs), minY = Math.min(...ys), maxY = Math.max(...ys);
  return {minX, maxX, minY, maxY, top, bottom, size: Math.max(maxX - minX, maxY - minY),
    center: vec((maxX + minX) / 2, (maxY + minY) / 2, (top + bottom) / 2)};
}

export class BoardView {
  constructor(board, net, size, patches = []) {
    this.board = board;
    this.size = size;
    this.scene = new T.Scene();
    const key = new T.DirectionalLight(0xfff3df, 2.1);
    key.position.set(-.25, -.6, 1);
    const fill = new T.DirectionalLight(0xd6f3ff, 1.55);
    fill.position.set(.7, .3, -.7);
    this.scene.add(new T.AmbientLight(0xffffff, 1.32), key, fill);
    this.layers = new Map();
    board.layers.forEach((source, i) => {
      const layer = makeLayer(board, source, i, net);
      layer.changes = new T.Group();
      addChanges(layer, patches);
      this.layers.set(layer.id, layer);
      this.scene.add(layer.group);
    });
    this.vias = cylinders(board);
    this.barrelRadius = new Map(board.vias.map(v => [v.id, v.drill / 2]));
    const mat = new T.MeshBasicMaterial();
    this.arrows = makeInstanced(new T.ConeGeometry(1, 1, 7), mat, board.flows.length, 'flow');
    this.lines = makeInstanced(new T.CylinderGeometry(1, 1, 1, 5), mat, board.flows.length, 'flow');
    this.scene.add(this.vias, this.arrows, this.lines);
    this.flowMat = material('#245257');
    this.dimMat = material('#16373c');
  }

  update({frame, mode, ranges, hidden, spread, devices, highlight}) {
    this.frame = frame;
    const gap = this.size * spread / 100 * .16;
    for (const l of this.layers.values()) {
      l.group.visible = !hidden.has(l.id);
      l.parts.visible = devices;
      l.changes.visible = highlight && mode === 'pcb';
      l.viewZ = l.z + ((this.layers.size - 1) / 2 - l.index) * gap;
      l.group.position.z = l.viewZ;
      const temps = frame?.temps[l.id], heat = mode === 'heat' && temps && l.tex;
      if (heat) updateTexture(l.tex, temps, ranges.heat);
      for (const {mesh, mat, slab} of l.surfaces) {
        mesh.material = heat ? l.heat : mode === 'flow' ? (slab ? this.dimMat : this.flowMat) : mat;
      }
      for (const m of l.parts.children) {
        const c = frame?.junctions[m.userData.item.ref];
        if (mode === 'heat' && Number.isFinite(c)) {
          shade('heat', c, ranges.heat, m.material.color);
          m.material.emissive.copy(m.material.color).multiplyScalar(.22);
        } else {
          m.material.color.set(mode === 'pcb' ? m.userData.tint : '#303a42');
          m.material.emissive.set(0);
        }
      }
    }
    projectVia(this.vias, this.board, this.layers);
    this.lines.visible = this.arrows.visible = mode === 'flow' && !!frame;
    if (this.arrows.visible) drawFlows(this, ranges.flow);
    this.scene.updateMatrixWorld();
  }

  pick(ray, limit) {
    const objects = [];
    this.scene.traverseVisible(o => { if (o.isMesh) objects.push(o); });
    const hit = ray.intersectObjects(objects, false).find(h => h.point.x <= limit);
    if (!hit) return null;
    const {item, layer, ranges, type, index} = hit.object.userData;
    let target = item ?? (ranges && itemForFace(ranges, hit.faceIndex));
    const {x, y, z} = hit.point;
    let flowIndex;
    if (type === 'flow') {
      flowIndex = index[hit.instanceId];
      target = this.board.flows[flowIndex];
    } else if (type === 'via') target = this.board.vias[index[hit.instanceId]];
    const lid = layer ?? target.layer ?? target.from;
    let sampledFace = false;
    if (this.lines.visible && flowIndex == null && /POUR|FILL/.test(target?.type)) {
      // Only sample the nearest exported face within half a cell spacing.
      // Unrelated copper, missing data and unsampled gaps stay unlabelled.
      let best = Infinity;
      this.board.flows.forEach((edge, i) => {
        if (edge.layer !== lid || !edge.id.startsWith('FVM-')) return;
        const dx = edge.x2 - edge.x1, dy = edge.y2 - edge.y1;
        const distance = Math.hypot(x - edge.x1 - dx/2, y - edge.y1 - dy/2);
        if (distance < best && distance <= Math.hypot(dx, dy) / 2) {
          flowIndex = i;
          sampledFace = true;
          best = distance;
        }
      });
    }
    return {x, y, layer: lid, dz: z - this.layers.get(lid).viewZ, target, flowIndex, sampledFace};
  }

  dispose() {
    const mats = new Set([this.dimMat, this.flowMat]);
    for (const l of this.layers.values()) {
      mats.add(l.heat);
      l.surfaces.forEach(({mat}) => mats.add(mat));
      l.tex?.dispose();
    }
    this.scene.traverse(o => {
      if (!o.isMesh) return;
      o.geometry.dispose();
      if (o.isInstancedMesh) o.dispose();
      mats.add(o.material);
    });
    mats.forEach(mat => mat.dispose());
  }
}

export function probeTemperature(board, frame, {x, y, layer}) {
  if (!frame?.temps[layer] || !board.grid) return;
  const {x: xs, y: ys} = board.grid;
  const i = xs.findIndex(v => v > x) - 1, j = ys.findIndex(v => v > y) - 1;
  if (i < 0 || j < 0) return;
  return frame.temps[layer][j * (xs.length - 1) + i];
}
