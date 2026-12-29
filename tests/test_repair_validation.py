"""Real Blender regressions for saved-artifact validation and bounded repairs."""
import importlib.resources
import json
import subprocess

import numpy as np
import pytest

from object_healer.blender import heal_file, heal_script

trimesh = pytest.importorskip("trimesh")


def mesh_payload(mesh):
    return {"vertices": mesh.vertices.tolist(), "triangles": mesh.faces.tolist()}


def json_repair(blender, tmp_path, payload, existing=None, provenance=False):
    source = tmp_path / "resource.json"
    target = tmp_path / "repaired.json"
    source.write_text(json.dumps(payload))
    if existing is not None:
        target.write_text(existing)
    command = [blender, "--background", "--factory-startup", "--disable-autoexec",
         "--python-exit-code", "1", "--python", heal_script(), "--",
         "--mesh-json", str(source), "--mesh-json-output", str(target)]
    if provenance:
        command.extend(["--mesh-provenance-output", str(tmp_path / "provenance.json")])
    process = subprocess.run(command,
        capture_output=True, text=True, cwd=tmp_path, timeout=60)
    records = [json.loads(line.split(" ", 1)[1]) for line in process.stdout.splitlines()
               if line.startswith("OBJECT_HEALER_RESULT ")]
    assert len(records) == 1, process.stdout + process.stderr
    return process, records[0], source, target


def test_valid_json_keeps_original_indices_and_numeric_precision(blender, tmp_path):
    box = trimesh.creation.box(extents=(10, 10, 10))
    payload = mesh_payload(box)
    payload["vertices"][0][0] += 0.000000000001
    process, record, source, target = json_repair(blender, tmp_path, payload)
    assert process.returncode == 0, record
    assert json.loads(target.read_text()) == json.loads(source.read_text())
    assert record["validation"]["saved_and_reloaded"] is True
    assert record["validation"]["self_intersections"] == 0


def test_nested_shell_preserves_negative_cavity_volume(blender, tmp_path):
    outer = trimesh.creation.box(extents=(10, 10, 10))
    inner = trimesh.creation.box(extents=(4, 4, 4))
    inner.invert()
    hollow = trimesh.util.concatenate([outer, inner])
    payload = mesh_payload(hollow)
    process, record, _, target = json_repair(blender, tmp_path, payload)
    assert process.returncode == 0, record
    assert json.loads(target.read_text()) == payload
    assert record["validation"]["signed_volume"] == pytest.approx(1000 - 64)
    assert sorted(record["validation"]["component_volumes"]) == pytest.approx([-64, 1000])
    assert sorted(record["validation"]["nesting_depths"]) == [0, 1]


def test_inverted_nested_shell_is_oriented_as_cavity(blender, tmp_path):
    outer = trimesh.creation.box(extents=(10, 10, 10))
    inner = trimesh.creation.box(extents=(4, 4, 4))
    hollow = trimesh.util.concatenate([outer, inner])
    process, record, _, _ = json_repair(blender, tmp_path, mesh_payload(hollow))
    assert process.returncode == 0, record
    assert record["validation"]["signed_volume"] == pytest.approx(936)
    assert sorted(record["validation"]["component_volumes"]) == pytest.approx([-64, 1000])


def test_intersecting_closed_solids_fail_without_replacing_destination(blender, tmp_path):
    first = trimesh.creation.box(extents=(10, 10, 10))
    second = trimesh.creation.box(extents=(10, 10, 10))
    second.apply_translation((3, 2, 1))
    payload = mesh_payload(trimesh.util.concatenate([first, second]))
    process, record, source, target = json_repair(blender, tmp_path, payload, existing="existing artifact")
    assert process.returncode != 0
    assert record["status"] == "error"
    assert "self-intersections" in record["reason"]
    assert target.read_text() == "existing artifact"
    assert json.loads(source.read_text()) == payload


def test_coplanar_disjoint_triangles_with_overlapping_boxes_are_not_intersections(blender, tmp_path):
    helper = str(importlib.resources.files("object_healer") / "_mesh_repair.py")
    script = tmp_path / "narrow_phase.py"
    script.write_text(f"""
import importlib.util, sys
sys.dont_write_bytecode = True  # This fixture imports the geometry helper directly.
spec = importlib.util.spec_from_file_location('geometry', {helper!r})
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
a = [(0.,0.,0.), (2.,0.,0.), (0.,2.,0.)]
b = [(2.,2.,0.), (2.,0.5,0.), (0.5,2.,0.)]
assert not g._intersection_outside_shared(a, b, [], 1e-8)
# Coplanar triangles sharing one vertex can still overlap in their interiors.
c = [(0.,0.,0.), (1.5,0.,0.), (0.,1.5,0.)]
assert g._intersection_outside_shared(a, c, [(0.,0.,0.)], 1e-8)
print('NARROW_PHASE_OK')
""")
    process = subprocess.run([blender, "--background", "--factory-startup", "--disable-autoexec",
                              "--python-exit-code", "1", "--python", str(script)],
                             capture_output=True, text=True, cwd=tmp_path, timeout=60)
    assert process.returncode == 0, process.stdout + process.stderr
    assert "NARROW_PHASE_OK" in process.stdout


def test_repair_retains_small_separate_solid(blender, tmp_path):
    box = trimesh.creation.box(extents=(10, 10, 10))
    broken = trimesh.Trimesh(vertices=box.vertices, faces=box.faces[2:], process=False)
    small = trimesh.creation.box(extents=(0.00001, 0.00001, 0.00001))
    small.apply_translation((15, 0, 0))
    source = tmp_path / "mixed.ply"
    trimesh.util.concatenate([broken, small]).export(source)
    result = heal_file(str(source), str(tmp_path / "mixed-healed.stl"), blender=blender)
    assert result.ok, result.reason
    repaired = trimesh.load(result.output, force="mesh")
    assert len(repaired.split()) == 2


def test_open_sheet_refuses_a_success_artifact(blender, tmp_path):
    # An open sheet cannot become a nonzero-volume printable solid by hole fill.
    source = tmp_path / "sheet.obj"
    source.write_text("v 0 0 0\nv 10 0 0\nv 0 10 0\nf 1 2 3\n")
    target = tmp_path / "sheet.stl"
    result = heal_file(str(source), str(target), blender=blender)
    assert not result.ok
    assert "volume" in result.reason or "open edges" in result.reason
    assert not target.exists()


def test_collapsed_nonmanifold_fin_is_removed_without_remeshing(blender, tmp_path):
    cube = trimesh.creation.box(extents=(10, 10, 10))
    payload = mesh_payload(cube)
    a, b = payload["triangles"][0][:2]
    third = (np.asarray(payload["vertices"][a]) + np.asarray(payload["vertices"][b])) / 2
    third += cube.face_normals[0] * 0.00001
    payload["vertices"].append(third.tolist())
    payload["triangles"].append([a, b, len(payload["vertices"]) - 1])
    process, record, _, target = json_repair(blender, tmp_path, payload)
    assert process.returncode == 0, record
    assert len(json.loads(target.read_text())["triangles"]) == 12
    assert record["validation"]["signed_volume"] == pytest.approx(1000)
    assert any("fin triangles" in note for note in record["notes"])


def test_corrupted_export_fails_on_reload_before_destination_is_replaced(blender, tmp_path):
    source = tmp_path / "cube.obj"
    trimesh.creation.box(extents=(10, 10, 10)).export(source)
    target = tmp_path / "existing.stl"
    target.write_bytes(b"existing artifact")
    script = tmp_path / "corrupt_export.py"
    script.write_text(f"""
import importlib.util, struct, sys
sys.dont_write_bytecode = True  # This fixture imports the repair script directly.
spec = importlib.util.spec_from_file_location('heal', {heal_script()!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
exporter = module.EXPORTERS['.stl']
def corrupt(path):
    result = exporter(path)
    data = open(path, 'rb').read()
    count = struct.unpack_from('<I', data, 80)[0]
    with open(path, 'wb') as stream:
        stream.write(data[:80] + struct.pack('<I', count - 1) + data[134:])
    return result
module.EXPORTERS['.stl'] = corrupt
try:
    module.heal({str(source)!r}, {str(target)!r})
except RuntimeError as error:
    assert 'open edges' in str(error), str(error)
else:
    raise AssertionError('corrupted saved output was accepted')
assert open({str(target)!r}, 'rb').read() == b'existing artifact'
print('CORRUPTED_EXPORT_REFUSED')
""")
    process = subprocess.run([blender, "--background", "--factory-startup", "--disable-autoexec",
                              "--python-exit-code", "1", "--python", str(script)],
                             capture_output=True, text=True, cwd=tmp_path, timeout=60)
    assert process.returncode == 0, process.stdout + process.stderr
    assert "CORRUPTED_EXPORT_REFUSED" in process.stdout


def test_saved_stl_duplicate_cannot_be_hidden_by_importer_cleanup(blender, tmp_path):
    source = tmp_path / "cube.obj"
    trimesh.creation.box(extents=(10, 10, 10)).export(source)
    target = tmp_path / "existing.stl"
    target.write_bytes(b"existing artifact")
    script = tmp_path / "duplicate_export.py"
    script.write_text(f"""
import importlib.util, struct, sys
sys.dont_write_bytecode = True  # This fixture imports the repair script directly.
spec = importlib.util.spec_from_file_location('heal', {heal_script()!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
exporter = module.EXPORTERS['.stl']
def duplicate(path):
    result = exporter(path)
    data = open(path, 'rb').read()
    count = struct.unpack_from('<I', data, 80)[0]
    with open(path, 'wb') as stream:
        stream.write(data[:80] + struct.pack('<I', count + 1) + data[84:] + data[84:134])
    return result
module.EXPORTERS['.stl'] = duplicate
try:
    module.heal({str(source)!r}, {str(target)!r})
except RuntimeError as error:
    assert 'duplicate triangles' in str(error), str(error)
else:
    raise AssertionError('duplicate saved triangles were silently discarded')
assert open({str(target)!r}, 'rb').read() == b'existing artifact'
print('DUPLICATE_EXPORT_REFUSED')
""")
    process = subprocess.run([blender, "--background", "--factory-startup", "--disable-autoexec",
                              "--python-exit-code", "1", "--python", str(script)],
                             capture_output=True, text=True, cwd=tmp_path, timeout=60)
    assert process.returncode == 0, process.stdout + process.stderr
    assert "DUPLICATE_EXPORT_REFUSED" in process.stdout


def test_provenance_preserves_original_corners_after_pinched_vertex_repair(blender, tmp_path):
    first = trimesh.creation.box(extents=(10, 10, 10))
    second = trimesh.creation.box(extents=(10, 10, 10))
    second.apply_translation((10, 10, 10))
    original = mesh_payload(trimesh.util.concatenate([first, second]))
    # Give the touching fans the same actual vertex index, as in the damaged
    # source, rather than two independent indices at a coincident coordinate.
    first_touch = next(i for i, v in enumerate(original["vertices"][:8]) if v == [5.0, 5.0, 5.0])
    second_touch = next(i for i, v in enumerate(original["vertices"][8:], 8) if v == [5.0, 5.0, 5.0])
    original["triangles"] = [[first_touch if i == second_touch else i for i in triangle]
                             for triangle in original["triangles"]]
    process, record, source, target = json_repair(blender, tmp_path, original, provenance=True)
    assert process.returncode == 0, record
    repaired = json.loads(target.read_text())
    provenance = json.loads((tmp_path / "provenance.json").read_text())
    assert sorted(provenance["triangle_sources"]) == list(range(24))
    assert provenance["triangle_corner_sources"] == [[0, 1, 2]] * 24
    assert provenance["triangle_reversed"] == [False] * 24
    assert provenance["removed_source_faces"] == []
    assert record["provenance_output"] == str(tmp_path / "provenance.json")
    import hashlib
    assert record["provenance_sha256"] == hashlib.sha256((tmp_path / "provenance.json").read_bytes()).hexdigest()
    assert provenance["source_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    maximum = 0.0
    for triangle, old_face, corners in zip(repaired["triangles"], provenance["triangle_sources"],
                                          provenance["triangle_corner_sources"]):
        for index, corner in zip(triangle, corners):
            old_index = original["triangles"][old_face][corner]
            maximum = max(maximum, np.linalg.norm(np.asarray(repaired["vertices"][index])
                                                  - original["vertices"][old_index]))
            assert old_index in provenance["vertex_sources"][index]
    assert maximum > 0
    assert maximum == pytest.approx(provenance["max_vertex_displacement"])
    assert maximum <= provenance["repair_tolerance"] * 1.01


def test_provenance_flags_required_winding_reversal(blender, tmp_path):
    cube = trimesh.creation.box(extents=(10, 10, 10))
    cube.invert()
    process, record, _, _ = json_repair(blender, tmp_path, mesh_payload(cube), provenance=True)
    assert process.returncode == 0, record
    provenance = json.loads((tmp_path / "provenance.json").read_text())
    assert provenance["triangle_sources"] == list(range(12))
    assert provenance["triangle_corner_sources"] == [[0, 2, 1]] * 12
    assert provenance["triangle_reversed"] == [True] * 12


def test_provenance_distinguishes_new_hole_faces(blender, tmp_path):
    cube = trimesh.creation.box(extents=(10, 10, 10))
    payload = mesh_payload(cube)
    payload["triangles"] = payload["triangles"][2:]
    process, record, _, _ = json_repair(blender, tmp_path, payload, provenance=True)
    assert process.returncode == 0, record
    provenance = json.loads((tmp_path / "provenance.json").read_text())
    assert provenance["triangle_sources"].count(None) == 2
    for source, corners in zip(provenance["triangle_sources"], provenance["triangle_corner_sources"]):
        assert corners is None if source is None else corners == [0, 1, 2]
