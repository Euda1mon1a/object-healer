"""Tests for Fettle's pure-NumPy auto-orientation engine, CLI, and MCP wiring."""
from __future__ import annotations

import json
import math
import struct
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np
import pytest

from object_healer import cli, mcp_server, orient

DOCK_STL = Path(__file__).resolve().parent / "local_samples" / "dock.stl"


def _box_tris(x0: float, x1: float, y0: float, y1: float, z0: float, z1: float) -> np.ndarray:
    """Outward-wound closed axis-aligned box as (12, 3, 3) float64 triangles."""
    v = np.array([
        [x0, y0, z0], [x1, y0, z0], [x1, y1, z0], [x0, y1, z0],
        [x0, y0, z1], [x1, y0, z1], [x1, y1, z1], [x0, y1, z1],
    ], dtype=np.float64)
    idx = [
        (0, 2, 1), (0, 3, 2),  # -z
        (4, 5, 6), (4, 6, 7),  # +z
        (0, 1, 5), (0, 5, 4),  # -y
        (2, 3, 7), (2, 7, 6),  # +y
        (0, 4, 7), (0, 7, 3),  # -x
        (1, 2, 6), (1, 6, 5),  # +x
    ]
    return v[np.array(idx, dtype=np.int64)]


def _cantilever_bracket_tris() -> np.ndarray:
    """Tall upright bracket with narrow vertical stem and big horizontal arm at top."""
    stem = _box_tris(-4, 4, -10, 10, 0, 50)
    top_arm = _box_tris(-4, 38, -10, 10, 42, 50)
    return np.concatenate([stem, top_arm], axis=0)


def _dome_figurine_tris(radius: float = 16.0, height: float = 40.0, segs: int = 24, rings: int = 12) -> np.ndarray:
    """Watertight-ish pedestal + tapered curved bust/dome with flat circular base at Z=0."""
    tris: list[list[list[float]]] = []
    # Flat base at z=0
    center = [0.0, 0.0, 0.0]
    ring0 = [[radius * math.cos(2 * math.pi * i / segs), radius * math.sin(2 * math.pi * i / segs), 0.0]
             for i in range(segs)]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append([center, ring0[j], ring0[i]])
    # Curved dome/torus body
    prev = ring0
    for r in range(1, rings + 1):
        t = r / rings
        z = height * t
        rad = radius * max(0.08, math.cos(t * math.pi * 0.48) * (1.0 + 0.15 * math.sin(t * math.pi * 2.0)))
        cur = [[rad * math.cos(2 * math.pi * i / segs), rad * math.sin(2 * math.pi * i / segs), z]
               for i in range(segs)]
        for i in range(segs):
            j = (i + 1) % segs
            tris.append([prev[i], prev[j], cur[j]])
            tris.append([prev[i], cur[j], cur[i]])
        prev = cur
    apex = [0.0, 0.0, height]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append([prev[i], prev[j], apex])
    return np.asarray(tris, dtype=np.float64)


def _write_test_3mf(path: Path, objects: list[dict], *, process_name: str = "0.20mm Standard @BBL H2C") -> None:
    """Write a minimal Bambu-style multi-file 3MF archive with optional paint_color."""
    obj_resources = []
    build_items = []
    ms_objects = []
    plate_instances = []
    with zipfile.ZipFile(path, "w") as zf:
        for idx, spec in enumerate(objects, start=1):
            oid = str(idx * 2)
            mid = str(idx * 2 - 1)
            mpath = f"3D/Objects/object_{idx}.model"
            tris = spec["tris"]
            verts = tris.reshape(-1, 3)
            # Center in object local frame
            bmin = verts.min(axis=0)
            bmax = verts.max(axis=0)
            bc = 0.5 * (bmin + bmax)
            half_h = float(0.5 * (bmax[2] - bmin[2]))
            v_local = verts - bc
            v_xml = "\n".join(
                f'     <vertex x="{x:.6g}" y="{y:.6g}" z="{z:.6g}"/>' for x, y, z in v_local
            )
            paint_attr = ' paint_color="4"' if spec.get("paint") else ""
            t_xml = "\n".join(
                f'     <triangle v1="{3*k}" v2="{3*k+1}" v3="{3*k+2}"{paint_attr if k == 0 else ""}/>'
                for k in range(len(tris))
            )
            omodel = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
                'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
                f' <resources><object id="{mid}" type="model"><mesh>\n'
                f'  <vertices>\n{v_xml}\n  </vertices>\n'
                f'  <triangles>\n{t_xml}\n  </triangles>\n'
                ' </mesh></object></resources><build/>\n</model>\n'
            )
            zf.writestr(mpath, omodel)
            obj_resources.append(
                f'  <object id="{oid}" type="model"><components>'
                f'<component p:path="/{mpath}" objectid="{mid}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
                f'</components></object>'
            )
            positions = spec.get("positions", [(60.0 * idx, 100.0)])
            for inst_i, (px, py) in enumerate(positions):
                build_items.append(
                    f'  <item objectid="{oid}" transform="1 0 0 0 1 0 0 0 1 {px} {py} {half_h:.6g}" printable="1"/>'
                )
                plate_instances.append(
                    f'    <model_instance><metadata key="object_id" value="{oid}"/>'
                    f'<metadata key="instance_id" value="{inst_i}"/></model_instance>'
                )
            ms_objects.append(
                f'  <object id="{oid}"><metadata key="name" value="{spec["name"]}"/>'
                f'<metadata key="extruder" value="1"/>'
                f'<part id="{mid}" subtype="normal_part">'
                f'<metadata key="name" value="{spec["name"]}"/>'
                f'<metadata key="source_offset_z" value="{half_h:.6g}"/>'
                '</part></object>'
            )

        main = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
            f' <resources>\n' + "\n".join(obj_resources) + "\n </resources>\n"
            ' <build>\n' + "\n".join(build_items) + "\n </build>\n</model>\n"
        )
        zf.writestr("3D/3dmodel.model", main)
        ms = (
            '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
            + "\n".join(ms_objects)
            + '\n  <plate><metadata key="plater_id" value="1"/>\n'
            + "\n".join(plate_instances)
            + "\n  </plate>\n</config>\n"
        )
        zf.writestr("Metadata/model_settings.config", ms)
        zf.writestr("Metadata/project_settings.config", json.dumps({"print_settings_id": process_name}))
        zf.writestr("Metadata/plate_1.gcode", "; stale gcode should be stripped when rotated\n")


def test_candidate_rotations_are_proper_right_handed():
    face_normals = {
        "-z": np.array([0.0, 0.0, -1.0]),
        "+z": np.array([0.0, 0.0, 1.0]),
        "-x": np.array([-1.0, 0.0, 0.0]),
        "+x": np.array([1.0, 0.0, 0.0]),
        "-y": np.array([0.0, -1.0, 0.0]),
        "+y": np.array([0.0, 1.0, 0.0]),
    }
    for face, R in orient.CANDIDATE_ROTATIONS.items():
        assert R.shape == (3, 3)
        assert np.isclose(np.linalg.det(R), 1.0, atol=1e-9), f"{face} must have det=+1"
        assert np.allclose(R.T @ R, np.eye(3), atol=1e-9), f"{face} must be orthogonal"
        mapped = R @ face_normals[face]
        assert np.allclose(mapped, [0.0, 0.0, -1.0], atol=1e-9), f"{face} must map to -Z"


@pytest.mark.skipif(not DOCK_STL.is_file(), reason="Optional tests/local_samples/dock.stl is unavailable")
def test_real_french_cleat_dock_orient(tmp_path: Path):
    rep = orient.analyze_project_orientation(DOCK_STL, mode="auto", prefer_bed_face="-x")
    assert rep["elapsed_seconds"] < 2.0
    assert rep["resolved_mode"] == "strength"
    assert rep["selected_face"] == "-x"
    assert rep["reason"]
    obj = rep["objects"][0]
    assert obj["det"] == 1.0
    assert obj["tie_break_applied"] is True
    assert "-x" in obj["tied_faces"] and "+x" in obj["tied_faces"]
    assert obj["current_metrics"]["bed_contact_mm2"] == pytest.approx(0.0, abs=0.5)
    assert obj["selected_metrics"]["bed_contact_mm2"] == pytest.approx(1129.53, abs=2.0)
    assert obj["overhang_delta_mm2"] < -500.0

    # +X tie-break chooses +X cleanly
    rep_pos = orient.analyze_project_orientation(DOCK_STL, mode="auto", prefer_bed_face="+x")
    assert rep_pos["selected_face"] == "+x"

    # keep leaves orientation untouched
    rep_keep = orient.analyze_project_orientation(DOCK_STL, mode="keep")
    assert rep_keep["resolved_mode"] == "keep"
    assert rep_keep["selected_face"] == "-z"

    # orient_stl writes a new file with z_min == 0 and ~1129.5 mm2 bed contact
    out_stl = tmp_path / "dock_left.stl"
    orig_bytes = DOCK_STL.read_bytes()
    out_rep = orient.orient_stl(DOCK_STL, out_stl, mode="auto", prefer_bed_face="-x")
    assert out_rep["selected_face"] == "-x"
    assert DOCK_STL.read_bytes() == orig_bytes
    rot_tris = orient._read_stl_triangles(out_stl)
    assert rot_tris[:, :, 2].min() == pytest.approx(0.0, abs=1e-4)
    verify = orient.analyze_project_orientation(out_stl, mode="keep")
    assert verify["bed_contact_mm2"] == pytest.approx(1129.53, abs=2.0)


def test_synthetic_cantilever_figurine_cube_and_presets():
    # Cantilever bracket -> auto detects strength and lays flat onto side (+X/-X or -Y/+Y)
    bracket = _cantilever_bracket_tris()
    b_rep = orient.score_orientations(bracket, mode="auto", filename="wall_hook_bracket.stl")
    assert b_rep["resolved_mode"] == "strength"
    assert b_rep["selected_face"] != "-z"
    assert b_rep["bed_contact_delta_mm2"] > 0.0
    assert b_rep["det"] == 1.0

    # Organic figurine -> auto detects resolution and keeps flat base (-z) down
    fig = _dome_figurine_tris()
    f_rep = orient.score_orientations(fig, mode="auto", filename="hero_figurine.stl")
    assert f_rep["resolved_mode"] == "resolution"
    assert f_rep["selected_face"] == "-z"

    # Process preset cue overrides neutral filename
    p_str = orient.score_orientations(
        bracket, mode="auto", filename="part_01.stl", process_name="0.24mm Balanced Strength @BBL H2C 0.6 nozzle"
    )
    assert p_str["resolved_mode"] == "strength"
    p_res = orient.score_orientations(
        fig, mode="auto", filename="part_02.stl", process_name="0.12mm High Quality @BBL X1C"
    )
    assert p_res["resolved_mode"] == "resolution"

    # Unit cube -> all 6 faces tie in balanced mode, prefer_bed_face breaks tie
    cube = _box_tris(-10, 10, -10, 10, 0, 20)
    c_rep = orient.score_orientations(cube, mode="balanced", prefer_bed_face="-x", filename="generic.stl")
    assert len(c_rep["tied_faces"]) == 6
    assert c_rep["selected_face"] == "-x"
    assert c_rep["tie_break_applied"] is True


def test_orient_3mf_skips_fastener_preserves_paint_and_positions(tmp_path: Path):
    src = tmp_path / "mixed.3mf"
    dst = tmp_path / "mixed_oriented.3mf"
    bracket = _cantilever_bracket_tris()
    pin = _box_tris(-6, 6, -6, 6, 0, 6)
    _write_test_3mf(
        src,
        [
            {"name": "french_cleat_dock_1", "tris": bracket, "paint": True, "positions": [(70.0, 120.0), (160.0, 120.0)]},
            {"name": "wall_control_lock_pin_1", "tris": pin, "positions": [(50.0, 50.0)]},
        ],
        process_name="0.24mm Balanced Strength @BBL H2C 0.6 nozzle",
    )
    orig_bytes = src.read_bytes()
    rep = orient.orient_3mf(src, dst, mode="auto", prefer_bed_face="-x")
    assert src.read_bytes() == orig_bytes
    assert rep["rotated_objects"] == 1
    assert rep["skipped_objects"] == 1

    with zipfile.ZipFile(dst) as zf:
        # Stale gcode stripped on rotation
        assert not any(n.endswith(".gcode") for n in zf.namelist())
        # Paint attribute preserved on triangle 0
        o1_xml = zf.read("3D/Objects/object_1.model").decode("utf-8")
        assert 'paint_color="4"' in o1_xml
        # Multi-instance XY positions preserved while tz matches rotated half height
        main_root = ET.fromstring(zf.read("3D/3dmodel.model"))
        items = [el for el in main_root.iter() if el.tag.rsplit("}", 1)[-1] == "item"]
        dock_items = [it for it in items if it.get("objectid") == "2"]
        assert len(dock_items) == 2
        tfs = [[float(v) for v in it.get("transform").split()] for it in dock_items]
        assert tfs[0][9:11] == pytest.approx([70.0, 120.0], abs=1e-3)
        assert tfs[1][9:11] == pytest.approx([160.0, 120.0], abs=1e-3)
        # Re-analyzing oriented 3MF shows dock world z_min=0 and high bed contact on -z
        recheck = orient.analyze_project_orientation(dst, mode="keep")
        dock_after = [o for o in recheck["objects"] if "dock" in o["name"]][0]
        assert dock_after["bed_contact_mm2"] > 100.0
        assert dock_after["current_metrics"]["height_mm"] < 50.0


def test_cli_orient_and_mcp_slm_budget(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # The small set stays inside its byte limit and never slices
    assert mcp_server.slm_schema_bytes() <= mcp_server.SLM_SCHEMA_BYTE_BUDGET
    slm_names = {t["name"] for t in mcp_server.get_mcp_tools("slm")}
    assert "fettle_prepare_bambu" not in slm_names
    full_tools = {t["name"]: t for t in mcp_server.get_mcp_tools("full")}
    prep_props = full_tools["fettle_prepare_bambu"]["inputSchema"]["properties"]
    assert prep_props["orient_mode"]["default"] == "keep"
    assert prep_props["prefer_bed_face"]["default"] == "auto"

    # prepare-bambu parser defaults keep / auto
    parser = cli.build_parser()
    parsed = parser.parse_args(["prepare-bambu", "in.3mf", "-o", "out.3mf", "--a1"])
    assert parsed.orient == "keep"
    assert parsed.prefer_face == "auto"

    # fettle orient CLI dry-run and write
    src = tmp_path / "dock.3mf"
    _write_test_3mf(src, [{"name": "wall_cleat_bracket", "tris": _cantilever_bracket_tris()}])
    rc = cli.main(["orient", str(src), "--mode", "auto", "--prefer-face", "-x", "--dry-run"])
    assert rc == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["resolved_mode"] == "strength"

    dst = tmp_path / "dock_rot.3mf"
    rc2 = cli.main(["orient", str(src), "-o", str(dst), "--mode", "auto", "--prefer-face", "-x"])
    assert rc2 == 0
    assert dst.is_file()


def test_orient_validation_and_overwrite_guards(tmp_path: Path):
    cube = _box_tris(-5, 5, -5, 5, 0, 10)
    with pytest.raises(ValueError):
        orient.score_orientations(cube, mode="invalid")
    with pytest.raises(ValueError):
        orient.score_orientations(cube, prefer_bed_face="diagonal")
    existing = tmp_path / "exists.3mf"
    existing.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        orient.orient_3mf(existing, existing, mode="auto")
    with pytest.raises(ValueError):
        orient.orient_3mf(existing, tmp_path / "bad.gcode.3mf", mode="auto")

    # Refuse to silently un-rotate sibling instances with differing linear transforms
    mixed = tmp_path / "mixed_rot.3mf"
    _write_test_3mf(
        mixed,
        [{"name": "wall_cleat_bracket", "tris": _cantilever_bracket_tris(), "positions": [(70.0, 100.0)]}],
    )
    with zipfile.ZipFile(mixed, "r") as zr:
        entries = {n: zr.read(n) for n in zr.namelist()}
    main_s = entries["3D/3dmodel.model"].decode("utf-8")
    extra_item = '  <item objectid="2" transform="0 -1 0 1 0 0 0 0 1 150 100 25" printable="1"/>\n </build>'
    entries["3D/3dmodel.model"] = main_s.replace(" </build>", extra_item).encode("utf-8")
    with zipfile.ZipFile(mixed, "w") as zw:
        for n, data in entries.items():
            zw.writestr(n, data)
    with pytest.raises(ValueError, match="differing rotations"):
        orient.orient_3mf(mixed, tmp_path / "mixed_rot_out.3mf", mode="auto")


def _curved_crank_with_tiny_end_cap_tris() -> np.ndarray:
    """Flat curved-underside crank (~80 x 158 x 36 mm) with only a tiny ~78 mm² +Y end face."""
    tris: list[list[list[float]]] = []
    segs = 16
    r = 18.0
    y0, y1 = -75.0, 75.0
    # Vertices aligned to axes so -Z, -X, +X are curved ridges (0 flat bed contact)
    angles = [2.0 * math.pi * i / segs for i in range(segs)]
    ring0 = [[r * math.cos(a), y0, r * math.sin(a)] for a in angles]
    ring1 = [[r * math.cos(a), y1, r * math.sin(a)] for a in angles]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append([ring0[i], ring1[i], ring1[j]])
        tris.append([ring0[i], ring1[j], ring0[j]])
    # Conical -Y end (0 flat bed contact)
    tip0 = [0.0, y0 - 8.0, 0.0]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append([ring0[i], ring0[j], tip0])
    # Tiny flat +Y end-cap (radius 5 mm -> ~76.5 mm², < 0.6% of total surface area)
    r_end = 5.0
    end_ring = [[r_end * math.cos(a), y1 + 4.0, r_end * math.sin(a)] for a in angles]
    center1 = [0.0, y1 + 4.0, 0.0]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append([ring1[i], end_ring[i], end_ring[j]])
        tris.append([ring1[i], end_ring[j], ring1[j]])
        tris.append([end_ring[i], center1, end_ring[j]])
    # Two horizontal cylindrical arms along X (no flat bottom/side faces; create huge overhangs if stood on +Y)
    arm_r = 9.0
    for yc in (-45.0, 20.0):
        ax0, ax1 = -40.0, 40.0
        ar0 = [[ax0, yc + arm_r * math.cos(a), arm_r * math.sin(a)] for a in angles]
        ar1 = [[ax1, yc + arm_r * math.cos(a), arm_r * math.sin(a)] for a in angles]
        atip0 = [ax0 - 4.0, yc, 0.0]
        atip1 = [ax1 + 4.0, yc, 0.0]
        for i in range(segs):
            j = (i + 1) % segs
            tris.append([ar0[i], ar0[j], ar1[j]])
            tris.append([ar0[i], ar1[j], ar1[i]])
            tris.append([ar0[i], atip0, ar0[j]])
            tris.append([ar1[i], ar1[j], atip1])
    return np.asarray(tris, dtype=np.float64)


def test_flat_crank_with_tiny_end_face_not_tipped_into_tower():
    """Tiny end-cap bed contact must not tip a flat curved crank into a tall unstable tower."""
    crank = _curved_crank_with_tiny_end_cap_tris()
    for mode in ("strength", "balanced", "auto"):
        rep = orient.score_orientations(crank, mode=mode, filename="04_crank_input.stl")
        assert rep["candidates"]["-z"]["bed_contact_mm2"] == pytest.approx(0.0, abs=0.5)
        assert 50.0 <= rep["candidates"]["+y"]["bed_contact_mm2"] <= 100.0
        assert rep["selected_face"] not in ("+y", "-y"), (
            f"{mode} tipped crank onto {rep['selected_face']} (height={rep['selected_metrics']['height_mm']} mm)"
        )
        assert rep["selected_metrics"]["height_mm"] < 100.0
    rep_str = orient.score_orientations(crank, mode="strength", filename="04_crank_input.stl")
    assert rep_str["selected_face"] == "-z"
    assert rep_str["selected_metrics"]["height_mm"] < 50.0


def test_orient_multi_plate_support_plate_none_vs_specific_plate(tmp_path: Path):
    """plate=None analyzes and orients all plates while plate=N scopes strictly to plate N."""
    src = tmp_path / "two_plates.3mf"
    bracket = _cantilever_bracket_tris()
    _write_test_3mf(
        src,
        [
            {"name": "p1_bracket", "tris": bracket, "positions": [(70.0, 100.0)]},
            {"name": "p2_bracket", "tris": bracket, "positions": [(410.0, -180.0)]},
        ],
    )
    # Rewrite model_settings.config to place object 2 on plate 1 and object 4 on plate 2
    with zipfile.ZipFile(src, "r") as zr:
        entries = {n: zr.read(n) for n in zr.namelist()}
    entries["Metadata/model_settings.config"] = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        '  <object id="2"><metadata key="name" value="p1_bracket"/><metadata key="extruder" value="1"/>'
        '<part id="1" subtype="normal_part"><metadata key="name" value="p1_bracket"/>'
        '<metadata key="source_offset_z" value="25"/></part></object>\n'
        '  <object id="4"><metadata key="name" value="p2_bracket"/><metadata key="extruder" value="1"/>'
        '<part id="3" subtype="normal_part"><metadata key="name" value="p2_bracket"/>'
        '<metadata key="source_offset_z" value="25"/></part></object>\n'
        '  <plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="first"/>'
        '<model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/></model_instance></plate>\n'
        '  <plate><metadata key="plater_id" value="2"/><metadata key="plater_name" value="second"/>'
        '<model_instance><metadata key="object_id" value="4"/><metadata key="instance_id" value="0"/></model_instance></plate>\n'
        '</config>\n'
    ).encode("utf-8")
    with zipfile.ZipFile(src, "w") as zw:
        for n, data in entries.items():
            zw.writestr(n, data)

    rep_p1 = orient.analyze_project_orientation(src, mode="strength", plate=1)
    assert [o["object_id"] for o in rep_p1["objects"]] == ["2"]
    rep_p2 = orient.analyze_project_orientation(src, mode="strength", plate=2)
    assert [o["object_id"] for o in rep_p2["objects"]] == ["4"]
    rep_all = orient.analyze_project_orientation(src, mode="strength", plate=None)
    assert [o["object_id"] for o in rep_all["objects"]] == ["2", "4"]
    assert [o["plate"] for o in rep_all["objects"]] == [1, 2]
    assert rep_all["rotated_objects"] == 2

    # Orienting plate=1 rotates only object 2, leaving plate 2's object 4 untouched
    out_p1 = tmp_path / "only_p1.3mf"
    orient.orient_3mf(src, out_p1, mode="strength", plate=1)
    after_p1 = orient.analyze_project_orientation(out_p1, mode="keep", plate=None)
    by_id_p1 = {o["object_id"]: o for o in after_p1["objects"]}
    assert by_id_p1["2"]["current_metrics"]["height_mm"] < 50.0
    assert by_id_p1["4"]["current_metrics"]["height_mm"] == pytest.approx(50.0, abs=0.1)

    # Orienting plate=None rotates both plates while preserving plate 2's XY offset
    out_all = tmp_path / "all_plates.3mf"
    orient.orient_3mf(src, out_all, mode="strength", plate=None)
    after_all = orient.analyze_project_orientation(out_all, mode="keep", plate=None)
    by_id_all = {o["object_id"]: o for o in after_all["objects"]}
    assert by_id_all["2"]["current_metrics"]["height_mm"] < 50.0
    assert by_id_all["4"]["current_metrics"]["height_mm"] < 50.0
    with zipfile.ZipFile(out_all) as zf:
        root = ET.fromstring(zf.read("3D/3dmodel.model"))
        items = {el.get("objectid"): [float(v) for v in el.get("transform").split()]
                 for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "item"}
    assert items["2"][9:11] == pytest.approx([70.0, 100.0], abs=1e-3)
    assert items["4"][9:11] == pytest.approx([410.0, -180.0], abs=1e-3)
