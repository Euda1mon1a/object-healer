"""A tetrahedron with an unused palette entry and a separately authored centered plate."""
import hashlib
import json
import sys

import numpy as np
import pytest
import trimesh

from object_healer import face_paint, maquette_colors as colors, maquette_plate as mp
from test_three_mf import VERTICES, TRIANGLES, entries, archive
from test_face_paint import SETTINGS, CHILD

MAQUETTE = pytest.mark.skipif(sys.platform != "darwin" or not (
    mp.APP/"Contents/Resources/Workbench/src/maquette/painted_h2c.py").is_file(),
    reason="live installed Maquette reader")
PALETTE = [[1., 0., 0.], [1., 1., 1.], [0., 1., 1.]]
USED = ["#FF0000", "#00FFFF"]


def saved(path, *, labels=(0, 2, 0, 2), palette=PALETTE, bad=False):
    raw = bytes(labels)
    h = hashlib.sha256()
    for array, dtype in [(VERTICES,"<f8"),(TRIANGLES,"<i8"),(palette,"<f8")]:
        h.update(np.asarray(array, dtype=dtype).tobytes())
    h.update(raw)
    record = dict(palette=palette, merged=0, sha256="bad" if bad else h.hexdigest())
    manifest = dict(format="maquette.project.v1", params=dict(colors=dict(detail_mm=0)), face_colors=record)
    data = trimesh.Trimesh(VERTICES, TRIANGLES, process=False).export(file_type="glb")
    return archive(path, {"manifest.json": json.dumps(manifest), "mesh.glb": data,
                          "face-colors.bin":raw, "mesh.stl":b"never use STL face order",
                          "source.png": b"never opened", "../unexpected": b"not extracted"})


def plate(path, *, paint=("4","8","4","8"), palette=USED, offset="164.5 159.5 0",
          winding=False, component="3", printed="1"):
    files = entries(triangle_attrs='paint_color="slot"')
    child = files.pop(CHILD)
    for code in paint:
        child = child.replace(b'paint_color="slot"', f'paint_color="{code}"'.encode(), 1)
    if winding:
        child = child.replace(b'v1="0" v2="2" v3="1"', b'v1="2" v2="0" v3="1"')
    files["3D/Objects/object_1.model"] = child
    name = "3D/3dmodel.model"
    rel = "3D/_rels/3dmodel.model.rels"
    files[rel] = files[rel].replace(b'child.model', b'object_1.model')
    files[name] = (files[name].replace(b'child.model', b'object_1.model')
                   .replace(b'unit="inch"', b'unit="millimeter"')
                   .replace(b'objectid="3"', f'objectid="{component}"'.encode())
                   .replace(b'<item ', f'<item printable="{printed}" '.encode())
                   .replace(b'10 20 30"', b'0 0 0"')
                   .replace(b'2 0 0 0 2 0 0 0 2 1 2 3', f'1 0 0 0 1 0 0 0 1 {offset}'.encode()))
    files[SETTINGS] = json.dumps(dict(filament_colour=palette, printer_settings_id="Bambu Lab H2C 0.4 nozzle",
                                      filament_settings_id=["Bambu PLA Basic @BBL H2C"]*2,
                                      curr_bed_type="Textured PEI Plate"))
    return archive(path, files)


@MAQUETTE
def test_restore_sparse_indices_and_check_placement(tmp_path):
    src = saved(tmp_path/"Tetra.maquette.zip")
    p = plate(tmp_path/"Each.3mf")
    original = src.read_bytes(), p.read_bytes()
    out, scene = colors.inspect(src, p, preview=True)
    assert out["same_painted_geometry"], out["placement_check"]
    assert out["placement_check"]["checked_vertices"] == 4
    assert out["placement_check"]["max_vertex_error_mm"] < 1e-8
    assert out["source"]["whole_faces"] == 4
    assert out["source"]["can_build"] and out["source"]["reader_memory"]["limit_mib"] == 512
    assert scene.parts[0].paint_slots == bytes([1,2,1,2])
    assert list(scene.palette) == USED
    first, second = out["source"]["resources"][0]["slots"]
    assert first["area_mm2"] == pytest.approx(.5+3**.5/2)
    assert second["area_mm2"] == pytest.approx(1)
    assert first["patches"] == second["patches"] == 1
    assert first["surface_percent"] + second["surface_percent"] == pytest.approx(100)
    assert original == (src.read_bytes(), p.read_bytes())
    assert not (tmp_path/"unexpected").exists()


@MAQUETTE
@pytest.mark.parametrize("change", [
    dict(paint=["8","4","4","8"]), dict(winding=True), dict(palette=USED[::-1]),
    dict(offset="164.501 159.5 0"), dict(paint=["4","8","04443","8"]), dict(printed="0"),
])
def test_project_and_plate_are_not_joined_by_face_count(tmp_path, change):
    src = saved(tmp_path/"source.maquette.zip")
    candidate = plate(tmp_path/"changed.3mf", **change)
    result = face_paint.check(src, candidate)
    assert not result["same_painted_geometry"]
    assert result["placement_check"]["reason"]


@MAQUETTE
def test_refuse_changed_hash_or_unknown_slot_and_show_single_color(tmp_path):
    for i, change in enumerate([dict(bad=True), dict(labels=[0,1,2,3]), dict(labels=[0,1,2])]):
        src = saved(tmp_path/f"bad-{i}.maquette.zip", **change)
        with pytest.raises(ValueError, match="Maquette"):
            colors.inspect(src)
    one = colors.inspect(saved(tmp_path/'one.maquette.zip',labels=[2]*4))
    assert not one["can_build"] and one["complete"]
    assert one["resources"][0]["slots"][0]["hex"] == "#00FFFF"


def test_snapshot_digest_precedes_reader_and_build(tmp_path, monkeypatch):
    src = saved(tmp_path/"original.maquette.zip")
    dest = tmp_path/"plate"
    def forbidden(*args, **kwargs):
        pytest.fail('The source changed before use')
    monkeypatch.setattr(mp, "_run", forbidden)
    monkeypatch.setattr(colors, "_scan", forbidden)
    with pytest.raises(ValueError, match="changed"):
        mp.prepare(src, dest, expected="wrong")
    with pytest.raises(ValueError, match="changed"):
        colors.inspect(src, expected="wrong")
    assert not dest.exists()


def test_missing_assignments_never_read_another_mesh(tmp_path, monkeypatch):
    def fail(*args):
        pytest.fail('Unexpected worker')
    monkeypatch.setattr(colors, "_scan", fail)
    for i, member in enumerate(["mesh.glb","manifest.json","face-colors.bin"]):
        values = {"mesh.glb":b"hi", "manifest.json":b"{}", "face-colors.bin":b"1234"}
        del values[member]
        src = archive(tmp_path/f"input-{i}.maquette.zip", values)
        with pytest.raises(ValueError, match="Reduce Colors"):
            face_paint.check(src)
    with pytest.raises(ValueError, match="project not found"):
        colors.inspect(tmp_path/"did-not-exist.maquette.zip")


def test_no_stale_placement_comparison(tmp_path):
    from object_healer.paint_review import Review,_stamp
    src = saved(tmp_path/"a.maquette.zip")
    record = Review(src, None, {}, "", _stamp(src), None)
    assert record.current()
    src.write_bytes(src.read_bytes()+b'changed')
    assert not record.current()


def test_large_project_uses_guarded_workload(tmp_path):
    src = tmp_path/"input.maquette.zip"
    saved(src)
    assert colors._small(tmp_path)
    archive(src, {"mesh.glb":b"small", "face-colors.bin":b"0"*180_001})
    assert not colors._small(tmp_path)


def test_disputed_source_mapping_never_leaves_an_editable_copy(tmp_path, monkeypatch):
    from test_maquette_plate import _sample
    project = saved(tmp_path/"source.maquette.zip")
    expected = hashlib.sha256(project.read_bytes()).hexdigest()
    destination = tmp_path/"new"
    def build(work, source, stage):
        _sample(stage)
    def compare(source, path, **kwargs):
        assert kwargs["expected"] == expected
        return dict(same_painted_geometry=False)
    monkeypatch.setattr(mp,"_run",build)
    monkeypatch.setattr(colors,"inspect",compare)
    with pytest.raises(ValueError, match="differs from the reviewed"):
        mp.prepare(project,destination,expected=expected)
    assert not destination.exists() and not list(tmp_path.glob(".fettle-paint-*"))


def test_metered_retry_respects_a_refused_workload(tmp_path, monkeypatch):
    from contextlib import ExitStack, nullcontext
    from types import SimpleNamespace
    import plistlib
    from object_healer import maquette_runtime
    app = tmp_path/"Maquette.app"
    src = app/"Contents/Resources/Workbench/src/maquette"
    src.mkdir(parents=True)
    (src/"painted_h2c.py").touch()
    (app/"Contents/Info.plist").write_bytes(plistlib.dumps(dict(MaquetteRoot=str(tmp_path),MaquetteRevision="build")))
    runtime = tmp_path/".venv/bin/python"
    runtime.parent.mkdir(parents=True)
    runtime.touch(mode=0o700)
    saved(tmp_path/"input.maquette.zip")
    seen = []
    def meter(cmd, **kwargs):
        if str(cmd[0]) == "/usr/bin/codesign":
            return SimpleNamespace(returncode=0)
        assert cmd[1:3] == ["-I","-B"]
        seen.append(cmd[-2])
        return SimpleNamespace(returncode=75)
    monkeypatch.setattr(colors.plate, "APP", app)
    monkeypatch.setattr(maquette_runtime.sys, "platform", "darwin")
    monkeypatch.setattr(maquette_runtime.subprocess, "run", meter)
    def reserve(job, **kwargs):
        assert kwargs["est_ram_gb"] == 6
        seen.append(job)
        return nullcontext(SimpleNamespace(response={"admitted":False}))
    monkeypatch.setattr(maquette_runtime, "workload_lease", reserve)
    with ExitStack() as stack, pytest.raises(ValueError, match="declined"):
        colors._scan(tmp_path, stack)
    assert seen == ["small","maquette-paint-review"]
