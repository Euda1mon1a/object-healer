"""Measurement, frame provenance, world transform and no-overwrite checks."""
import hashlib
import json
import struct
import sys
import zipfile

import numpy as np
import pytest
import trimesh

from object_healer import cli, gltf, maquette_mesh as mm, maquette_plate, maquette_static as driver
from object_healer.mesh_preview import load_preview_scene
from test_three_mf import VERTICES, TRIANGLES, archive
from test_gltf import write_glb

INSTALLED = pytest.mark.skipif(sys.platform != "darwin" or not (
    maquette_plate.APP/"Contents/Resources/Workbench/src/maquette/parts.py").is_file(),
    reason="installed Maquette parts reader")


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def placed():
    mesh = trimesh.Trimesh(np.asarray(VERTICES)*[17, 9, 3]+[-27, 11, 39], TRIANGLES, process=False)
    return mesh.export(file_type="stl")


def saved(path, raw=None, info=None):
    return archive(path, {"manifest.json": json.dumps(info or dict(format="maquette.project.v1")),
                          "mesh.glb": b"internal material geometry is not read", "mesh.stl": raw or placed(),
                          "../../unexpected": b"never extract"})


def _motion_doc():
    return dict(asset={"version": "2.0"}, animations=[{}], nodes=[{"mesh":0}])


def test_placed_archive_without_paint_keeps_its_frame_cli(tmp_path, capsys):
    f = saved(tmp_path/"Fixture.maquette.zip")
    target = tmp_path/"copied.stl"
    assert cli.main(["maquette-mesh", str(f)]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["size_mm"] == [17, 9, 3] and data["bounds_mm"][0] == [-27, 11, 39]
    assert not data["has_assignments"] and data["frame"] is None
    assert not target.exists()
    args = ["maquette-mesh", str(f), "--source-sha256", data["source_sha256"], "-o", str(target)]
    assert cli.main(args) == 0
    copied = json.loads(capsys.readouterr().out)
    assert copied["stl_sha256"] == _hash(placed()) and target.read_bytes() == placed()
    target.write_bytes(b"preserve")
    assert cli.main(args) == 1 and "Existing files" in capsys.readouterr().err
    assert target.read_bytes() == b"preserve"
    assert sorted(tmp_path.iterdir()) == [f,target] and not (tmp_path.parent/"unexpected").exists()


def test_broken_triangle_is_deliberately_preserved(tmp_path):
    bad = bytearray(placed())
    bad[108:120] = bad[96:108]
    src = saved(tmp_path/"broken.maquette.zip", bad)
    report = mm.convert(src, tmp_path/"bad.stl")
    assert report["triangles"] == 4 and (tmp_path/"bad.stl").read_bytes() == bad


@pytest.mark.parametrize("which", ["short","count","nan","inf","version","duplicates","zip","oversized"])
def test_invalid_archive_refuses_without_output(which, tmp_path):
    f, dst = tmp_path/"A.maquette.zip", tmp_path/"B.stl"
    broken = bytearray(placed())
    if which == "short":
        broken = broken[:-1]
    if which == "count":
        struct.pack_into("<I", broken, 80, 0)
    if which == "nan":
        struct.pack_into("<f", broken, 96, float("nan"))
    if which == "inf":
        struct.pack_into("<f", broken, 84, float("inf"))
    saved(f, broken, {"format":"other.v1"} if which=="version" else None)
    if which == "duplicates":
        with pytest.warns(UserWarning), zipfile.ZipFile(f,"a") as z:
            z.writestr("mesh.stl", b"other")
    if which == "zip":
        f.write_bytes(b"unreadable")
    if which == "oversized":
        with zipfile.ZipFile(f,"a") as z:
            for j in range(256):
                z.writestr(str(j),b"")
    with pytest.raises(ValueError):
        mm.convert(f, dst)
    assert not dst.exists()


@pytest.mark.parametrize("variant", ["preview","source","link","other","race"])
def test_save_is_bound_to_checked_files_and_never_replaces(tmp_path, variant, monkeypatch):
    f, dst, work = tmp_path/"p.maquette.zip", tmp_path/"q.stl", tmp_path/"stage"
    original = saved(f).read_bytes()
    work.mkdir()
    report = mm.read(f,work)
    if variant == "preview":
        (work/"surface.stl").write_bytes(b"other")
    if variant == "source":
        f.write_bytes(original+b"changed")
    if variant == "link":
        dst.symlink_to(tmp_path/"absent.stl")
    if variant == "other":
        dst = dst.with_suffix(".glb")
    if variant == "race":
        link = mm.os.link
        def collision(src,target):
            target.write_bytes(b"already here")
            link(src,target)
        monkeypatch.setattr(mm.os,"link",collision)
    with pytest.raises((ValueError, FileExistsError)):
        mm.publish(f,work,dst,report)
    if variant == "race":
        assert dst.read_bytes() == b"already here"
    else:
        assert not dst.exists()
    assert not list(tmp_path.glob(".fettle-stl-*"))


def test_pin_and_flags_and_unpacked_mm(tmp_path):
    f = saved(tmp_path/"p.maquette.zip")
    for args in (dict(expected="0"*64), dict(frame=0), dict(maquette_mm=True)):
        with pytest.raises(ValueError):
            mm.convert(f, **args)
    raw = tmp_path/"mesh.glb"
    raw.write_bytes(b"no implicit conversion")
    (tmp_path/"manifest.json").touch()
    with pytest.raises(ValueError, match="maquette-mm"):
        mm.convert(raw)
    with pytest.raises(ValueError, match="maquette-mm"):
        mm.convert(raw.rename(tmp_path/"p-bambu.glb"))


def test_preview_measures_original_not_a_cluster_average(tmp_path):
    p = tmp_path/"model.stl"
    mesh = trimesh.creation.icosphere(subdivisions=4)
    mesh.apply_translation([-2,14,-37])
    p.write_bytes(mesh.export(file_type="stl"))
    scene = load_preview_scene(p, max_tris=40, full_surface=True)
    assert not scene.error and scene.size_mm == (2,2,2)
    assert scene.raw_bounds == (-3,-1,13,15,-38,-36)
    assert len(scene.parts[0].tris) < scene.raw_faces
    assert len(scene.paint_detail[0].tris) == scene.raw_faces
    assert np.ptp(scene.paint_detail[0].verts, axis=0).tolist() == [2,2,2]


@pytest.mark.parametrize("motion", [dict(animations=[{}]), dict(skins=[{}]), dict(nodes=[dict(skin=0)])])
def test_normal_heal_does_not_flatten_a_rig(tmp_path,motion):
    src = write_glb(tmp_path,dict(asset=dict(version="2.0"),**motion))
    assert gltf.is_clip(src)
    with pytest.raises(gltf.Refused, match="frame"):
        gltf.stage(str(src),str(tmp_path/"extract"))
    assert not (tmp_path/"extract").exists()


def test_oversize_header_does_not_bypass_the_heal_gate(tmp_path):
    src = write_glb(tmp_path,dict(**_motion_doc(),extras="a"*4_200_000))
    assert not gltf.is_clip(src)
    with pytest.raises(gltf.Refused,match="frame"):
        gltf.stage(str(src),str(tmp_path/"extract"))


def test_conversion_rejects_rounding_that_collapses_a_triangle(tmp_path):
    base = np.array([[[100.,0.,0.],[100.+1.e-8,0.,0.],[100.,1.,1.]]])
    with pytest.raises(ValueError,match="collapse"):
        driver._write(tmp_path/"a.stl",1,[base])
    base[:,1,0] = 100.000003
    with pytest.raises(ValueError,match="0.001"):
        driver._write(tmp_path/"b.stl",1,[base])


def scene(path, *, moving=False, external=False):
    # Reflected primitive with an ancestor translation, then the same primitive
    # unindexed in a second node. Include no generator-specific unit metadata.
    positions = np.array([[0,0,0],[.021,0,0],[0,.018,.026]],dtype="<f4")
    data = bytearray(positions.tobytes() + bytes([0,1,2,0]))
    node0 = dict(children=[1,2],translation=[.125, .25, .375])
    node1 = dict(mesh=0, scale=[-1,1,1])
    node2 = dict(mesh=1, translation=[.012,0,0])
    views = [dict(buffer=0,byteOffset=0,byteLength=36),dict(buffer=0,byteOffset=36,byteLength=3)]
    access = [dict(bufferView=0,componentType=5126,count=3,type="VEC3",min=[0,0,0],max=[.021,.018,.026]),
              dict(bufferView=1,componentType=5121,count=3,type="SCALAR")]
    doc = dict(asset=dict(version="2.0"), scenes=[dict(nodes=[0])], scene=0,
               nodes=[node0,node1,node2], bufferViews=views, accessors=access, buffers=[{}],
               meshes=[dict(primitives=[dict(attributes=dict(POSITION=0),indices=1)]),
                       dict(primitives=[dict(attributes=dict(POSITION=0))])])
    if moving:
        views.extend([dict(buffer=0,byteOffset=40,byteLength=8),dict(buffer=0,byteOffset=48,byteLength=24)])
        access.extend([dict(bufferView=2,componentType=5126,count=2,type="SCALAR",min=[0],max=[1]),
                       dict(bufferView=3,componentType=5126,count=2,type="VEC3")])
        doc["animations"] = [dict(channels=[dict(sampler=0,target=dict(node=2,path="translation"))],
                                  samplers=[dict(input=2,output=3,interpolation="LINEAR")])]
        data.extend(struct.pack("<8f", 0., 1., .012, 0, 0, .025, 0, 0))
    if external:
        doc["buffers"][0]["uri"] = "unknown.bin"
    doc["buffers"][0]["byteLength"] = len(data)
    body = json.dumps(doc).encode()
    body += b" "*(-len(body)%4)
    path.write_bytes(struct.pack("<4s4I", b"glTF", 2, 28+len(body)+len(data), len(body), 0x4E4F534A)
                     +body+struct.pack("<I4s", len(data), b"BIN\0")+data)
    return path


@INSTALLED
def test_actual_placed_and_gltf_conventions_world_transforms_and_reflections(tmp_path):
    f = scene(tmp_path/"parts.glb")
    target = tmp_path/"model.stl"
    result = mm.convert(f, target)
    assert result["size_mm"] == pytest.approx([54,26,18], abs=.00002)
    assert result["bounds_mm"][0] == pytest.approx([104,-401,250], abs=.00002)
    assert result["triangles"] == 2 and not result["moving"]
    payload = target.read_bytes()
    faces = np.ndarray((2,3,3),"<f4",payload,offset=96,strides=(50,12,4))
    assert np.allclose(faces[0], [[125,-375,250],[125,-401,268],[104,-375,250]], atol=.00002, rtol=0)
    assert np.allclose(faces[1], [[137,-375,250],[158,-375,250],[137,-401,268]], atol=.00002, rtol=0)
    unplaced = mm.convert(f, maquette_mm=True)
    assert unplaced["bounds_mm"][0] == pytest.approx([.104,.25,.375])
    assert unplaced["size_mm"] == pytest.approx([.054,.018,.026])
    with pytest.raises(ValueError,match="static GLB"):
        mm.convert(f, frame=1)


@INSTALLED
def test_actual_inspection_ambiguous_clip_or_external_references_never_emit_static_copy(tmp_path):
    f = scene(tmp_path/"parts.glb", moving=True)
    dst = tmp_path/"saved.stl"
    summary = mm.convert(f)
    assert summary["moving"] and summary["last_frame"] == 30 and summary["needs_frame"]
    assert "size_mm" not in summary and "stl_sha256" not in summary
    for options, message in [({}, "Choose --frame"),(dict(frame=31), "Choose a frame"),
                             (dict(frame=False), "Choose a frame"),(dict(maquette_mm=True), "standard glTF")]:
        with pytest.raises(ValueError, match=message):
            mm.convert(f, dst, **options)
    with pytest.raises(ValueError, match="Maquette"):
        mm.convert(scene(f,external=True),dst)
    assert not dst.exists()


@pytest.mark.parametrize("tampered", ["none","source","model","surface","frame","size","report","revision"])
def test_pose_requires_consistent_provenance_and_remeasured_surface(tmp_path, tampered):
    (tmp_path/"pose.glb").write_bytes(b"saved frame")
    (tmp_path/"pose.stl").write_bytes(placed())
    record = dict(source_sha256="a"*64, last_frame=30, joints=3, triangles=4, maquette_revision="abc")
    pose = dict(record,frame=27,fps=30,frozen_sha256=_hash(b"saved frame"))
    if tampered=="source":
        pose["source_sha256"]="b"*64
    if tampered=="frame":
        pose["frame"]=28
    if tampered=="revision":
        pose["maquette_revision"]="other"
    data = dict(schema="repousse.pose.v1",frame=27,pose=pose,max_rounding_mm=.00001,degenerate=0,
                pose_receipt=_hash(json.dumps(pose,sort_keys=True).encode()),**mm.measure(tmp_path/"pose.stl"))
    if tampered=="size":
        data["size_mm"][0] += 1
    if tampered=="model":
        (tmp_path/"pose.glb").write_bytes(b"replaced")
    if tampered=="surface":
        raw = bytearray(placed())
        raw[4] = 1
        (tmp_path/"pose.stl").write_bytes(raw)
    if tampered=="report":
        data["pose_receipt"]="wrong"
    (tmp_path/"report.json").write_text(json.dumps(data))
    if tampered=="none":
        assert mm._check_pose(tmp_path,record,27)["stl_sha256"]==_hash(placed())
    else:
        with pytest.raises(ValueError,match="do not agree"):
            mm._check_pose(tmp_path,record,27)
