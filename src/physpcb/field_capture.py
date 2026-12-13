"""Optional, request-local observation of solver states for the 3D workbench."""
from contextlib import contextmanager
from contextvars import ContextVar

import numpy as np
import shapely as shp

from physpcb.models import MIL_TO_MM

_active = ContextVar("field_capture", default=None)


@contextmanager
def observe():
    data = {}
    token = _active.set(data)
    try:
        yield data
    finally:
        _active.reset(token)


def bind(field, branches, locations, meshes):
    data = _active.get()
    if data is not None and not getattr(field.operating, "index", 0):
        # Discard coarse levels, previous rail passes and earlier outer iterations.
        data.clear()
        data.update(field=field, branches=branches, locations=locations, meshes=meshes,
                    steps=[], periodic=False, stride=1, count=0)


def steady(field, currents):
    data = _active.get()
    if data and data["field"] is field:
        data["steady"] = (None, field.temp, currents)


def reset(field, periodic):
    data = _active.get()
    if data and data["field"] is field:
        data["periodic"] = periodic
        if not periodic:
            data.update(steps=[], count=0, stride=1)


def step(field, time_s, temp, currents):
    data = _active.get()
    if not data or data["field"] is not field or data["periodic"]:
        return
    # Bounded decimation independent of the requested integration budget.
    samples = data["steps"]
    if data["count"] % data["stride"] == 0:
        samples.append((time_s, temp, currents))
        if len(samples) > 64:
            del samples[1::2]
            data["stride"] *= 2
    data["last"] = (time_s, temp, currents)
    data["count"] += 1


def _vectors(data, currents):
    field = data["field"]
    nodes = list(data["locations"])
    for lid, mesh, *_ in data["meshes"]:
        nodes.extend((lid, x, y) for x, y in mesh.centers)
    edges = []
    def add(i, key, lid, dest, start, end):
        x1, y1, x2, y2 = np.round(np.r_[start, end] * MIL_TO_MM, 6).tolist()
        if lid != dest or (x1, y1) != (x2, y2):
            edges.append((i, dict(id=key, layer=lid, to_layer=dest, x1=x1, y1=y1,
                                  x2=x2, y2=y2, a=round(float(currents[i]), 9))))

    for i, br in enumerate(data["branches"]):
        lid, *start = nodes[field.a[i]]
        dest, *end = nodes[field.b[i]]
        if br["kind"] == "TRACK":
            for key, a, b in br["flow_segments"]:
                add(i, key, lid, dest, a, b)
        elif br["kind"] == "VIA":
            add(i, br["element_id"], lid, dest, start, end)
    # Only sheet-to-sheet face currents. A contact stamp is an electrode,
    # not a physical trace spanning the terminal and a distant cell.
    offset = len(data["locations"])
    sheet = np.flatnonzero((field.a >= offset) & (field.b >= offset) & (abs(currents) > 1e-10))
    if len(sheet) > 2200:
        ordered = sheet[np.argsort(-np.abs(currents[sheet]), kind="stable")]
        sheet = np.r_[ordered[:1100], ordered[np.linspace(1100, len(ordered)-1, 1100, dtype=int)]]
    for i in sheet:
        lid, *start = nodes[field.a[i]]
        dest, *end = nodes[field.b[i]]
        add(i, f"FVM-{i}", lid, dest, start, end)
    return [edge for _, edge in edges], [i for i, _ in edges]


def _raster(board):
    # Project the clipped adaptive volumes to a display texture. Keep subpixel
    # hot spots by taking the hottest cell centred in each texel.
    x0, y0, x1, y1 = board.board.bounds
    nx, ny = min(112, board.nx*2), min(112, board.ny*2)
    x, y = np.linspace(x0, x1, nx+1), np.linspace(y0, y1, ny+1)
    xx, yy = np.meshgrid((x[:-1]+x[1:])/2, (y[:-1]+y[1:])/2)
    texel, cell = board.tree.query(shp.points(xx.ravel(), yy.ravel()), predicate="intersects")
    xi = np.clip(np.searchsorted(x, board.centers[:,0])-1, 0, nx-1)
    yi = np.clip(np.searchsorted(y, board.centers[:,1])-1, 0, ny-1)
    def project(t):
        raster = np.zeros(nx*ny)
        np.maximum.at(raster, texel, t[cell])
        np.maximum.at(raster, yi*nx+xi, t)
        return np.round(board.ambient+raster, 4).tolist()
    return dict(x=(x*MIL_TO_MM).tolist(), y=(y*MIL_TO_MM).tolist()), project


def export(data):
    if "steady" not in data:
        return dict(grid=None, flows=[], frames=[])
    board = data["field"].board
    grid, raster = _raster(board)
    flows, edges = _vectors(data, data["steady"][2])
    samples = list(data["steps"])
    if samples and samples[-1][0] != data["last"][0]:
        samples.append(data["last"])
    frames = []
    for t, temp, currents in [*samples, data["steady"]]:
        junctions = {dev["designator"]: round(board.ambient+float(temp[node]), 4)
                     for node, dev, _ in board.devices}
        amps = np.round(currents[edges], 9).tolist()
        if t is None:
            label = "稳态"
        else:
            label = "瞬态"
            elapsed = 0
            wave = board.cfg["waveform"]
            for _ in range(wave.get("cycles", 1)):
                for seg in wave["segments"]:
                    elapsed += seg["duration_s"]
                    if t <= elapsed + 1e-10:
                        scale = seg["current_scale"]
                        label = "冷却" if not scale else f"负载 ×{scale:g}"
                        break
                if t <= elapsed + 1e-10:
                    break
        temps = {str(lid): raster(temp[i*board.n:(i+1)*board.n]) for i, lid in enumerate(board.layers)}
        peak = int(np.argmax(temp[:board.n*len(board.layers)]))
        plane, cell = divmod(peak, board.n)
        x, y = (board.centers[cell]*MIL_TO_MM).tolist()
        hotspot = dict(layer=board.layers[plane], x=x, y=y, c=board.ambient+float(temp[peak]))
        frames.append(dict(t=t, label=label, temps=temps, junctions=junctions, amps=amps, hotspot=hotspot))
    return dict(grid=grid, frames=frames, flows=flows, ambient_c=board.ambient)
