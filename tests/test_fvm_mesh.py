"""Geometry and face-flux checks independent of the circuit solver."""

import numpy as np
import pytest
import shapely as shp
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from shapely.geometry import Point, Polygon, box

from physpcb.physics.fvm_mesh import build_mesh


def _labels(mesh):
    n = len(mesh.cells)
    i, j, width, distance = mesh.edges.T
    matrix = coo_matrix((width / distance, (i, j)), shape=(n, n))
    return connected_components(matrix, directed=False)


def test_local_refinement_preserves_exact_electrode_and_coarse_fine_flux():
    # Fitted full-width terminals occupy 0.25 mil at both ends.
    sheet = box(0, 0, 80, 20)
    pads = [box(-1, 0, 0.25, 20), box(79.75, 0, 81, 20)]
    mesh = build_mesh(sheet, pads, step_mil=10, refinement=1)
    assert _labels(mesh)[0] == 1
    assert mesh.areas.sum() == pytest.approx(1600)
    for pad in pads:
        hits = mesh.contact_weights(pad)
        assert sum(hits.values()) == pytest.approx(5.0)
        assert all(mesh.areas[i] == pytest.approx(w) for i, w in hits.items())
    assert len(mesh.cells) < 80
    i, j, face, distance = mesh.edges.T
    i, j = i.astype(int), j.astype(int)
    assert np.all(face > 0) and np.all(distance > 0)
    assert np.all(i < j) and len(set(zip(i, j))) == len(i)
    # A linear x potential gives zero net flux in every interior cell,
    # including where several fine faces share one coarse neighbour.
    dx = mesh.centers[i, 0] - mesh.centers[j, 0]
    vertical = np.isclose(shp.bounds(mesh.cells[i])[:, 2], shp.bounds(mesh.cells[j])[:, 0])
    vertical |= np.isclose(shp.bounds(mesh.cells[j])[:, 2], shp.bounds(mesh.cells[i])[:, 0])
    flux = np.where(vertical, face * dx / distance, 0.0)
    balance = np.bincount(i, flux, minlength=len(mesh.cells)) - np.bincount(j, flux, minlength=len(mesh.cells))
    active = (mesh.centers[:, 0] > 0.25) & (mesh.centers[:, 0] < 79.75)
    assert np.allclose(balance[active], 0.0, atol=1e-11)
    assert np.sum(balance[mesh.centers[:, 0] < 0.25]) == pytest.approx(-20.0)


def test_copper_neck_and_annulus_refine_without_refining_distant_cells():
    sheet = box(0, 0, 300, 100).difference(box(140, 3, 160, 101))
    annulus = Point(45, 35).buffer(3).difference(Point(45, 35).buffer(1))
    mesh = build_mesh(sheet, [annulus], step_mil=10, refinement=2)
    assert _labels(mesh)[0] == 1
    assert mesh.areas.sum() == pytest.approx(sheet.area)
    assert sum(mesh.contact_weights(annulus).values()) == pytest.approx(annulus.area)
    assert max(mesh.areas[i] for i in mesh.contact_weights(annulus)) <= 2.5 ** 2
    neck = mesh.contact_weights(box(141, 0, 159, 3))
    assert sum(neck.values()) == pytest.approx(54)
    assert max(mesh.areas[i] for i in neck) <= 2.5 ** 2
    assert min(mesh.areas[i] for i in mesh.contact_weights(box(219, 71, 231, 89))) == pytest.approx(100)
    assert mesh.contact_weights(box(141, 3, 159, 80)) == {}


def test_cut_cell_faces_preserve_holes_and_partial_width():
    hole = Point(10, 5).buffer(2)
    sheet = box(0, 0, 20, 10).difference(hole)
    mesh = build_mesh(sheet, [], step_mil=10, refinement=0)
    assert mesh.areas.sum() == pytest.approx(sheet.area)
    assert len(mesh.edges) == 1
    assert mesh.edges[0, 2] == pytest.approx(6)
    assert mesh.contact_weights(Point(10, 5).buffer(1)) == {}


@pytest.mark.parametrize("refinement", [0, 1, 2])
def test_tiny_slot_separates_two_cells_in_one_box(refinement):
    gap = box(4.11, -1, 4.12, 51)
    sheet = box(0, 0, 20, 50).difference(gap)
    mesh = build_mesh(sheet, [], step_mil=10, refinement=refinement)
    count, labels = _labels(mesh)
    assert count == 2
    assert mesh.areas.sum() == pytest.approx(sheet.area)
    assert len(set(labels[mesh.centers[:, 0] < 4.11])) == 1
    assert len(set(labels[mesh.centers[:, 0] > 4.12])) == 1
    assert mesh.contact_weights(gap) == {}


def test_degenerate_geometry_and_oversized_mesh_rejected():
    invalid = Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])
    with pytest.raises(ValueError, match="polygonal"):
        build_mesh(invalid, [], step_mil=0.5)
    sheet = box(0, 0, 10, 10)
    with pytest.raises(ValueError, match="budget"):
        build_mesh(sheet, [], step_mil=0.00001, max_cells=100)
    with pytest.raises(ValueError, match="budget"):
        build_mesh(sheet, [sheet], step_mil=2, refinement=2, max_cells=100)
    with pytest.raises(ValueError, match="controls"):
        build_mesh(sheet, [], step_mil=float("nan"))


def test_refining_a_contact_keeps_cut_siblings_distinct_and_cache_tracks_geometry():
    sheet = box(0, 0, 80, 80).difference(box(5, -1, 6, 81))
    pad = Point(2, 20).buffer(1)
    mesh = build_mesh(sheet, [pad], step_mil=40)
    assert build_mesh(sheet, [pad], step_mil=40) is mesh
    count, labels = _labels(mesh)
    assert count == 2
    assert mesh.areas.sum() == pytest.approx(sheet.area)
    assert not mesh.edges.flags.writeable
    assert not mesh.centers.flags.writeable
    assert not mesh.areas.flags.writeable
    assert not mesh.cells.flags.writeable
    assert len({labels[i] for i in mesh.contact_weights(pad)}) == 1
    assert len({labels[i] for i in mesh.contact_weights(box(9, 0, 70, 80))}) == 1
    assert build_mesh(sheet, [Point(30, 20).buffer(1)], step_mil=40) is not mesh
    joined = build_mesh(sheet.union(box(3, 2, 9, 3)), [pad], step_mil=40)
    assert _labels(joined)[0] == 1


def test_batched_overlay_matches_perforated_sheet_area_and_connectivity():
    centers = [(x + .25, y + .5) for x in range(10, 200, 20) for y in range(10, 140, 20)]
    holes = shp.buffer(shp.points(centers), 4.2)
    sheet = box(0, 0, 200, 140).difference(shp.union_all(holes))
    mesh = build_mesh(sheet, [], step_mil=6)
    assert _labels(mesh)[0] == 1
    assert len(mesh.edges) > len(mesh.cells)
    assert np.all(mesh.edges[:, 2:] > 0)
    assert mesh.areas.sum() == pytest.approx(sheet.area, rel=1e-10)
    assert not mesh.contact_weights(Point(*centers[0]).buffer(3))


def test_lost_flux_path_cannot_be_silently_accepted(monkeypatch):
    from physpcb.physics import fvm_mesh

    monkeypatch.setattr(fvm_mesh, "_faces", lambda *args: np.empty((0, 4)))
    with pytest.raises(ValueError, match="changed copper connectivity"):
        build_mesh(box(0, 0, 123, 30), [], step_mil=10)
