import os
from pathlib import Path
import pytest

from object_healer import blender, cli, manifold_repair, three_mf
from object_healer.blender import HealResult

CAUTION_ELF_3MF = Path(__file__).resolve().parent / "local_samples" / "repair.3mf"


def _box_mesh(x0, x1, y0, y1, z0, z1):
    verts = [
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ]
    tris = [
        [0, 2, 1], [0, 3, 2],  # bottom (-Z)
        [4, 5, 6], [4, 6, 7],  # top (+Z)
        [0, 1, 5], [0, 5, 4],  # front (-Y)
        [2, 3, 7], [2, 7, 6],  # back (+Y)
        [1, 2, 6], [1, 6, 5],  # right (+X)
        [3, 0, 4], [3, 4, 7],  # left (-X)
    ]
    return verts, tris


def _uncapped_loop_walls(ring_xy, z0, z1):
    """Build vertical wall triangles (no top/bottom caps) for a 2D closed ring."""
    n = len(ring_xy)
    verts = [[x, y, z0] for x, y in ring_xy] + [[x, y, z1] for x, y in ring_xy]
    tris = []
    for i in range(n):
        j = (i + 1) % n
        b0, b1 = i, j
        t0, t1 = n + i, n + j
        tris.append([b0, b1, t1])
        tris.append([b0, t1, t0])
    return verts, tris


def _combine_meshes(*meshes):
    verts, tris = [], []
    for mv, mt in meshes:
        offset = len(verts)
        verts.extend(mv)
        tris.extend([[a + offset, b + offset, c + offset] for a, b, c in mt])
    return {"vertices": verts, "triangles": tris}


@pytest.mark.skipif(not manifold_repair.available(), reason="manifold3d/shapely not installed")
def test_synthetic_uncapped_and_pinched_25d_extrusion_repaired():
    # Two overlapping watertight base halves spanning Z=[-2.0, 1.0]
    base_a = _box_mesh(-10.0, 1.0, -5.0, 5.0, -2.0, 1.0)
    base_b = _box_mesh(-1.0, 10.0, -5.0, 5.0, -2.0, 1.0)

    # Uncapped hollow square ring (outer + inner hole) spanning Z=[0.2, 2.2]
    outer_ring = _uncapped_loop_walls([(-6, -3), (-2, -3), (-2, 3), (-6, 3)], 0.2, 2.2)
    inner_hole = _uncapped_loop_walls([(-5, -2), (-5, 2), (-3, 2), (-3, -2)], 0.2, 2.2)

    # Pinched bowtie extruded shell with top/bottom caps + multiface non-manifold edge
    # Two squares touching at a single pinched vertical edge (4, 0)
    pinch_v, pinch_t = _box_mesh(2.0, 4.0, -2.0, 0.0, 0.2, 2.2)
    pinch_v2, pinch_t2 = _box_mesh(4.0, 6.0, 0.0, 2.0, 0.2, 2.2)
    # Remove one face so it also has open boundary edges like real SVG exports
    pinch_t = pinch_t[:-1]

    payload = _combine_meshes(base_a, base_b, outer_ring, inner_hole, (pinch_v, pinch_t), (pinch_v2, pinch_t2))
    repaired = manifold_repair.repair_mesh_payload(payload, label="synthetic-sign")

    three_mf.validate_geometry(repaired, "synthetic-sign")
    assert any("manifold3d" in note for note in repaired["notes"])

    zs = [v[2] for v in repaired["vertices"]]
    assert min(zs) == pytest.approx(-2.0, abs=1e-3)
    assert max(zs) == pytest.approx(2.2, abs=1e-3)


@pytest.mark.skipif(not manifold_repair.available(), reason="manifold3d/shapely not installed")
def test_fail_closed_on_non_25d_slanted_broken_mesh():
    # Connected open shell with slanted faces and 2 Z levels -> must refuse
    verts = [
        [0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [2.0, 2.0, 0.0], [0.0, 2.0, 0.0],
        [1.0, 1.0, 1.0],
    ]
    tris = [[0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]]
    with pytest.raises(manifold_repair.ManifoldRepairError, match="non-vertical/slanted faces"):
        manifold_repair.repair_mesh_payload({"vertices": verts, "triangles": tris}, label="pyramid")

    # Connected open shell with 3 distinct Z levels -> must refuse
    verts3 = [
        [0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [2.0, 0.0, 1.0], [0.0, 0.0, 1.0],
        [2.0, 0.0, 2.0], [0.0, 0.0, 2.0],
    ]
    tris3 = [[0, 1, 2], [0, 2, 3], [3, 2, 4], [3, 4, 5]]
    with pytest.raises(manifold_repair.ManifoldRepairError, match="not a pure 2.5D extrusion"):
        manifold_repair.repair_mesh_payload({"vertices": verts3, "triangles": tris3}, label="tiered")


def test_blender_heal_file_fails_closed_when_fallback_refuses(tmp_path, monkeypatch):
    src = tmp_path / "broken_organic.3mf"
    dst = tmp_path / "healed.3mf"
    src.write_bytes(b"placeholder")

    bv, bt = _box_mesh(0.0, 2.0, 0.0, 2.0, 0.0, 2.0)

    def fake_run_blender_mesh_json(payload, label, bl, timeout, run, *, cwd):
        raise RuntimeError(f"{label}: repair validation failed: 2 non-manifold edges")

    def fake_manifold_repair(payload, *, label="mesh"):
        raise manifold_repair.ManifoldRepairError(f"{label}: not a pure 2.5D extrusion")

    def fake_three_mf_repair(s, d, callback, **kwargs):
        callback({"vertices": bv, "triangles": bt[:-1]}, "object 1")

    monkeypatch.setattr(blender, "run_blender_mesh_json", fake_run_blender_mesh_json)
    monkeypatch.setattr(manifold_repair, "repair_mesh_payload", fake_manifold_repair)
    monkeypatch.setattr(three_mf, "repair", fake_three_mf_repair)

    res = blender.heal_file(str(src), str(dst), blender="/bin/blender")
    assert not res.ok
    assert "non-manifold edges" in res.reason
    assert "not a pure 2.5D extrusion" in res.reason


@pytest.mark.skipif(not manifold_repair.available(), reason="manifold3d/shapely not installed")
def test_fail_closed_when_no_broken_extruded_shells():
    bv, bt = _box_mesh(0.0, 2.0, 0.0, 2.0, 0.0, 2.0)
    with pytest.raises(manifold_repair.ManifoldRepairError, match="no broken 2.5D extruded shells"):
        manifold_repair.repair_mesh_payload({"vertices": bv, "triangles": bt}, label="valid-box")


def test_missing_dependencies_fail_closed_cleanly(monkeypatch):
    def fake_import():
        raise manifold_repair.ManifoldRepairError(f"{manifold_repair.MISSING_DEPS} (missing: manifold3d)")

    monkeypatch.setattr(manifold_repair, "_import_deps", fake_import)
    assert manifold_repair.available() is False
    with pytest.raises(manifold_repair.ManifoldRepairError, match="manifold3d"):
        manifold_repair.repair_mesh_payload({"vertices": [[0, 0, 0]], "triangles": [[0, 0, 0]]})


def test_cli_reproject_paint_wiring(monkeypatch):
    monkeypatch.setattr(cli, "find_blender", lambda env=None: "/bin/blender")
    recorded = []

    def fake_heal(src, dst, **kwargs):
        recorded.append((src, dst, kwargs))
        return HealResult(True, src, dst or "out.3mf", 10, 16)

    monkeypatch.setattr(cli, "heal_file", fake_heal)
    assert cli.main(["heal", "--reproject-paint", "model.3mf", "-o", "out.3mf"]) == 0
    assert recorded[-1] == ("model.3mf", "out.3mf", {
        "blender": "/bin/blender", "strip_floaters": False, "timeout": 300, "reproject_paint": True,
    })

    assert cli.main(["heal", "model.3mf", "-o", "out2.3mf"]) == 0
    assert "reproject_paint" not in recorded[-1][2]


def test_blender_heal_file_fallback_and_reproject_paint_wiring(tmp_path, monkeypatch):
    src = tmp_path / "broken.3mf"
    dst = tmp_path / "healed.3mf"
    src.write_bytes(b"placeholder")

    bv, bt = _box_mesh(0.0, 2.0, 0.0, 2.0, 0.0, 2.0)
    blender_calls = []

    def fake_run_blender_mesh_json(payload, label, bl, timeout, run, *, cwd):
        blender_calls.append(payload)
        if len(blender_calls) == 1:
            raise RuntimeError(f"{label}: repair validation failed: 4 non-manifold edges")
        return {
            "vertices": payload["vertices"],
            "triangles": payload["triangles"],
            "_triangle_provenance": {"schema": 1},
            "validation": {"closed_manifold": True},
            "notes": ["Blender re-validated."],
        }

    def fake_manifold_repair(payload, *, label="mesh"):
        return {"vertices": bv, "triangles": bt, "notes": ["Repaired via manifold3d fallback."]}

    repair_calls = []

    def fake_three_mf_repair(s, d, callback, **kwargs):
        repair_calls.append(kwargs)
        out = callback({"vertices": bv, "triangles": bt[:-1]}, "object 1")
        # Provenance must be stripped after manifold3d topology rebuild
        assert "_triangle_provenance" not in out
        return three_mf.RepairSummary(len(out["vertices"]), len(out["triangles"]), 1, 1, 5, ("millimeter",), [])

    monkeypatch.setattr(blender, "run_blender_mesh_json", fake_run_blender_mesh_json)
    monkeypatch.setattr(manifold_repair, "repair_mesh_payload", fake_manifold_repair)
    monkeypatch.setattr(three_mf, "repair", fake_three_mf_repair)

    res = blender.heal_file(str(src), str(dst), blender="/bin/blender", reproject_paint=True)
    assert res.ok
    assert len(blender_calls) == 2
    assert repair_calls == [{
        "triangle_provenance": True,
        "discard_missing_cached_toolpaths": True,
        "reproject_paint": True,
    }]
    assert any("manifold3d fallback" in note for note in res.notes)


@pytest.mark.skipif(
    not manifold_repair.available() or not CAUTION_ELF_3MF.is_file(),
    reason="requires manifold3d/shapely and read-only tests/local_samples/repair.3mf fixture",
)
def test_caution_elf_mess_real_fixture_manifold_repair_and_blender_gate(tmp_path):
    pkg = three_mf.Package(str(CAUTION_ELF_3MF), discard_missing_cached_toolpaths=True)
    mesh = pkg.meshes[0]
    repaired = manifold_repair.repair_mesh_payload(mesh.payload(), label=mesh.label)

    # Independent structural closed-manifold check
    three_mf.validate_geometry(repaired, mesh.label)

    # Full Blender saved-and-reloaded strict validation gate if Blender is installed
    try:
        bl = blender.find_blender()
    except blender.BlenderNotFound:
        pytest.skip("Blender not installed")

    validated = blender.run_blender_mesh_json(
        {"vertices": repaired["vertices"], "triangles": repaired["triangles"]},
        mesh.label, bl, 120, blender.subprocess.run, cwd=str(tmp_path),
    )
    v = validated["validation"]
    assert v["closed_manifold"] is True
    assert v["consistent_winding"] is True
    assert v["positive_volume"] is True
    assert v["boundary_edges"] == 0
    assert v["multiface_edges"] == 0
    assert v["nonmanifold_vertices"] == 0
    assert v["degenerate_faces"] == 0
    assert v["self_intersections"] == 0
    assert v["signed_volume"] > 0
