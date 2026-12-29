"""Tests for shared attention (`ui-focus.json`), Info.plist app extension guard, file watch, MCP & CLI."""
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import zipfile

import pytest

from object_healer import cli, mcp_server, plate_fill as pf, shared_attention as sa


def _make_sample_3mf(path: Path) -> Path:
    verts = [
        (0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0),
        (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3),
    ]
    v_xml = "\n".join(f'     <vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
    t_xml = "\n".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in tris)
    sub = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        f' <resources><object id="1" type="model"><mesh><vertices>\n{v_xml}\n</vertices>'
        f'<triangles>\n{t_xml}\n</triangles></mesh></object></resources></model>\n'
    )
    root = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources><object id="2" type="model"><components>'
        '<component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
        '</components></object></resources>\n'
        ' <build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 0" printable="1"/></build></model>\n'
    )
    mset = (
        '<config><object id="2"><metadata key="name" value="Cube"/><metadata key="extruder" value="1"/></object>'
        '<plate><metadata key="plater_id" value="1"/><model_instance>'
        '<metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/>'
        '<metadata key="identify_id" value="100"/></model_instance></plate></config>'
    )
    cfg = {
        "printer_model": "Bambu Lab A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "print_settings_id": "0.20mm Standard @BBL A1",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "filament_colour": ["#FFFFFF"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
        "different_settings_to_system": ["", "", ""],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root)
        z.writestr("3D/Objects/object_1.model", sub)
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))
    return path


def _make_bundle(parent: Path, name: str, plist_data: dict) -> Path:
    bundle = parent / name
    contents = bundle / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    with (contents / "Info.plist").open("wb") as fh:
        plistlib.dump(plist_data, fh)
    return bundle


def test_shared_attention_stdlib_only_no_numpy_or_pyqt6():
    src_dir = str(Path(sa.__file__).resolve().parents[1])
    env = dict(os.environ, PYTHONPATH=src_dir)
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.modules['numpy'] = None; sys.modules['PyQt6'] = None; "
            "from object_healer import shared_attention, mcp_server; "
            "assert mcp_server.slm_schema_bytes() <= mcp_server.SLM_SCHEMA_BYTE_BUDGET",
        ],
        check=True,
        env=env,
    )


def test_focus_path_env_override_and_atomic_write_read_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv(sa.FOCUS_ENV_VAR, raising=False)
    assert sa.focus_path() == sa.DEFAULT_FOCUS_PATH

    focus_file = tmp_path / "nested" / "ui-focus.json"
    monkeypatch.setenv(sa.FOCUS_ENV_VAR, str(focus_file))
    assert sa.focus_path() == focus_file

    # Missing file returns present=False, revision=0
    absent = sa.read_ui_focus()
    assert absent == {"schema": "fettle.ui_focus.v1", "present": False, "revision": 0}

    # First write creates 0600 file atomically with revision=1 and no leftover tmp files
    first = sa.write_ui_focus(
        active_tab="heal",
        selected_path=tmp_path / "raw.3mf",
        output_path=tmp_path / "raw_healed.3mf",
        target_printer="h2c",
        status="Healed in 3.8s",
        revert_count=0,
        defect_count=2,
        view_mode="3d",
    )
    assert first["schema"] == "fettle.ui_focus.v1"
    assert first["present"] is True
    assert first["revision"] == 1
    assert first["updated_at"].endswith("Z")
    assert first["active_tab"] == "heal"
    assert first["defect_count"] == 2
    assert focus_file.is_file()
    assert (focus_file.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in focus_file.parent.iterdir()] == ["ui-focus.json"]

    # Matching since_revision sets unchanged=True; stale revision sets unchanged=False
    same = sa.read_ui_focus(since_revision=1)
    assert same["unchanged"] is True and same["revision"] == 1 and same["active_tab"] == "heal"
    stale = sa.read_ui_focus(since_revision=0)
    assert stale["unchanged"] is False and stale["revision"] == 1

    # Second write monotonically increments revision (including after external disk bump)
    second = sa.write_ui_focus(active_tab="prepare", selected_path=tmp_path / "proj.3mf", revert_count=3)
    assert second["revision"] == 2
    assert sa.read_ui_focus(since_revision=1)["unchanged"] is False
    assert sa.read_ui_focus(since_revision=2)["unchanged"] is True

    raw = json.loads(focus_file.read_text(encoding="utf-8"))
    raw["revision"] = 10
    focus_file.write_text(json.dumps(raw), encoding="utf-8")
    third = sa.write_ui_focus(active_tab="fill")
    assert third["revision"] == 11


def test_write_and_read_focus_fail_open_on_unwritable_corrupt_and_symlink(tmp_path, monkeypatch):
    # Unwritable parent (blocked by regular file) fails open without raising
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file")
    monkeypatch.setenv(sa.FOCUS_ENV_VAR, str(blocker / "ui-focus.json"))
    doc1 = sa.write_ui_focus(active_tab="fill", status="offline")
    doc2 = sa.write_ui_focus(active_tab="fill", status="offline2")
    assert doc1["revision"] == 1 and doc2["revision"] == 2
    assert sa.read_ui_focus() == {"schema": "fettle.ui_focus.v1", "present": False, "revision": 0}

    # Symlink target is refused on both read and write
    real_secret = tmp_path / "secret.json"
    real_secret.write_text('{"revision": 99, "active_tab": "evil"}')
    link = tmp_path / "ui-focus.json"
    link.symlink_to(real_secret)
    monkeypatch.setenv(sa.FOCUS_ENV_VAR, str(link))
    assert sa.read_ui_focus() == {"schema": "fettle.ui_focus.v1", "present": False, "revision": 0}
    sa.write_ui_focus(active_tab="heal")
    assert json.loads(real_secret.read_text())["active_tab"] == "evil"

    # Corrupt JSON returns absent doc
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json")
    monkeypatch.setenv(sa.FOCUS_ENV_VAR, str(corrupt))
    assert sa.read_ui_focus() == {"schema": "fettle.ui_focus.v1", "present": False, "revision": 0}


def test_app_supports_extension_synthetic_plists_utis_wildcards_and_fixtures(tmp_path):
    # Missing bundle always returns False
    assert sa.app_supports_extension(tmp_path / "Missing.app", ".3mf") is False
    assert sa.app_supports_extension(tmp_path / "Missing.app", "") is False

    # Empty fixture dir (like test_gui.py fake Kerf.app) allowed by default, rejected when strict
    fixture_app = tmp_path / "Fixture.app"
    fixture_app.mkdir()
    assert sa.app_supports_extension(fixture_app, ".stl") is True
    assert sa.app_supports_extension(fixture_app, ".stl", allow_missing_plist=False) is False
    assert sa.app_supports_extension(fixture_app, "") is False

    # Extension list + role=None ignored + executable path inside bundle
    ext_app = _make_bundle(tmp_path, "ExtApp.app", {
        "CFBundleDocumentTypes": [
            {"CFBundleTypeExtensions": ["3MF", "stl"], "CFBundleTypeRole": "Editor"},
            {"CFBundleTypeExtensions": ["ply"], "CFBundleTypeRole": "None"},
        ],
    })
    exe = ext_app / "Contents" / "MacOS" / "ExtApp"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"bin")
    assert sa.app_supports_extension(ext_app, ".3mf") is True
    assert sa.app_supports_extension(ext_app, "STL") is True
    assert sa.app_supports_extension(exe, ".3mf") is True
    assert sa.app_supports_extension(ext_app, ".ply") is False
    assert sa.app_supports_extension(ext_app, ".glb") is False

    # LSItemContentTypes (standard UTIs + custom UTImportedTypeDeclarations)
    uti_app = _make_bundle(tmp_path, "UtiApp.app", {
        "CFBundleDocumentTypes": [
            {"LSItemContentTypes": [
                "org.3mf.3mf", "public.standard-tesselated-geometry-format",
                "public.geometry-definition-format", "public.polygon-file-format",
                "org.khronos.glb", "com.example.custom-gltf",
            ]},
        ],
        "UTImportedTypeDeclarations": [
            {
                "UTTypeIdentifier": "com.example.custom-gltf",
                "UTTypeTagSpecification": {"public.filename-extension": ["gltf"]},
            },
            {
                # Declared as UTI only, NOT listed in CFBundleDocumentTypes -> must NOT match
                "UTTypeIdentifier": "com.example.fbx",
                "UTTypeTagSpecification": {"public.filename-extension": ["fbx"]},
            },
        ],
    })
    for ext in (".3mf", ".stl", ".obj", ".ply", ".glb", ".gltf"):
        assert sa.app_supports_extension(uti_app, ext) is True
    assert sa.app_supports_extension(uti_app, ".fbx") is False

    # Wildcard '*' and 'public.data' / 'public.item'
    wild_ext = _make_bundle(tmp_path, "WildExt.app", {"CFBundleDocumentTypes": [{"CFBundleTypeExtensions": ["*"]}]})
    wild_uti = _make_bundle(tmp_path, "WildUti.app", {"CFBundleDocumentTypes": [{"LSItemContentTypes": ["public.data"]}]})
    empty_docs = _make_bundle(tmp_path, "NoDocs.app", {"CFBundleIdentifier": "com.example.nodocs"})
    assert sa.app_supports_extension(wild_ext, ".ply") is True
    assert sa.app_supports_extension(wild_uti, ".3mf") is True
    assert sa.app_supports_extension(empty_docs, ".3mf") is False

    # Corrupt Info.plist fails closed
    corrupt_app = tmp_path / "Corrupt.app"
    (corrupt_app / "Contents").mkdir(parents=True)
    (corrupt_app / "Contents" / "Info.plist").write_bytes(b"not a plist")
    assert sa.app_supports_extension(corrupt_app, ".3mf") is False


def test_app_supports_extension_real_installed_mac_apps():
    expected = {
        "/Applications/Chromophore.app": {".3mf": True, ".stl": True, ".obj": True, ".ply": False, ".glb": True, ".gltf": False},
        "/Applications/ZeroNine.app": {".obj": False, ".ply": False, ".glb": False, ".gltf": False},
        "/Applications/BambuStudio.app": {".3mf": True, ".stl": True, ".obj": True, ".ply": False, ".glb": False, ".gltf": False},
        "/Applications/Kerf.app": {".3mf": True, ".stl": True, ".obj": True, ".ply": True, ".glb": True, ".gltf": True},
        "/Applications/Splinter.app": {".3mf": True, ".stl": True, ".obj": True, ".ply": False, ".glb": True, ".gltf": True},
    }
    for app_path, matrix in expected.items():
        if not Path(app_path).is_dir():
            continue
        if Path(app_path).name == "ZeroNine.app":
            # Earlier builds only accepted these via the CLI. Check the
            # installed bundle directly before expecting a Finder handoff.
            import plistlib
            plist = plistlib.loads((Path(app_path) / "Contents/Info.plist").read_bytes())
            declared = {ext.lower() for group in plist.get("CFBundleDocumentTypes", [])
                        for ext in group.get("CFBundleTypeExtensions", [])}
            matrix.update({".3mf": "3mf" in declared, ".stl": "stl" in declared})
        for ext, want in matrix.items():
            assert sa.app_supports_extension(app_path, ext) is want, f"{app_path} {ext}"


def test_file_signature_and_file_changed(tmp_path):
    assert sa.file_signature(None) is None
    assert sa.file_signature(tmp_path) is None
    f = tmp_path / "watch.3mf"
    assert sa.file_signature(f) is None
    assert sa.file_changed(f, None) is False

    f.write_bytes(b"version-1")
    sig1 = sa.file_signature(f)
    assert sig1 is not None and sig1[1] == 9
    assert sa.file_changed(f, sig1) is False

    # Bump mtime with same size
    os.utime(f, ns=(sig1[0] + 1_000_000_000, sig1[0] + 1_000_000_000))
    assert sa.file_changed(f, sig1) is True
    sig2 = sa.file_signature(f)
    assert sa.file_changed(f, sig2) is False

    # Change content size
    f.write_bytes(b"version-2-longer")
    assert sa.file_changed(f, sig2) is True

    # Missing after deletion returns False (cannot reload non-existent file)
    f.unlink()
    assert sa.file_signature(f) is None
    assert sa.file_changed(f, sig2) is False


def test_mcp_what_is_this_status_focused_paths_and_cli_focus(tmp_path, monkeypatch, capsys):
    focus_file = tmp_path / "ui-focus.json"
    monkeypatch.setenv(sa.FOCUS_ENV_VAR, str(focus_file))

    # Schema budget & presence in both slm and full slices
    assert mcp_server.slm_schema_bytes() <= mcp_server.SLM_SCHEMA_BYTE_BUDGET
    assert "fettle_what_is_this" in [t["name"] for t in mcp_server.get_mcp_tools("slm")]
    assert "fettle_what_is_this" in [t["name"] for t in mcp_server.get_mcp_tools("full")]

    # CLI `fettle tool focus` when absent, and `inspect focused` fails loudly
    assert cli.main(["tool", "focus"]) == 0
    absent_cli = json.loads(capsys.readouterr().out)
    assert absent_cli["ok"] is True and absent_cli["present"] is False and absent_cli["revision"] == 0
    assert cli.main(["tool", "inspect", "focused"]) == 1
    assert "ui-focus.json not present" in capsys.readouterr().err

    # tool_status includes ui_focus summary
    st0 = mcp_server.tool_status(verify_model=False)
    assert st0["ui_focus"] == {"present": False, "live": False, "revision": 0}

    # Write focus pointing to sample 3MF (selected_path only first -> fallback works)
    src = _make_sample_3mf(tmp_path / "source.3mf")
    out = _make_sample_3mf(tmp_path / "source_healed.3mf")
    sa.write_ui_focus(active_tab="heal", selected_path=src, output_path=None)
    assert cli.main(["tool", "inspect"]) == 0
    insp_sel = json.loads(capsys.readouterr().out)
    assert insp_sel["ok"] is True and Path(insp_sel["path"]) == src.resolve()

    # Now set both selected_path and output_path -> output_path takes precedence
    sa.write_ui_focus(
        active_tab="heal",
        selected_path=src,
        output_path=out,
        target_printer="a1",
        status="Healed",
        revert_count=0,
        defect_count=0,
        view_mode="3d",
    )

    st1 = mcp_server.tool_status(verify_model=False)
    assert st1["ui_focus"]["present"] is True
    assert st1["ui_focus"]["revision"] == 2
    assert st1["ui_focus"]["active_tab"] == "heal"
    assert st1["ui_focus"]["output_path"] == str(out)

    # CLI `fettle tool focus --since-revision 2` (match) and `--since-revision 1` (changed)
    assert cli.main(["tool", "focus", "--since-revision", "2"]) == 0
    focused_cli = json.loads(capsys.readouterr().out)
    assert focused_cli["ok"] is True and focused_cli["unchanged"] is True and focused_cli["output_path"] == str(out)
    assert cli.main(["tool", "focus", "--since-revision", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["unchanged"] is False

    # fettle_inspect resolves path="focused" (prefers output_path over selected_path)
    insp = mcp_server.call_tool("fettle_inspect", {"path": "focused"})
    assert insp["ok"] is True and Path(insp["path"]) == out.resolve() and insp["geometry"]["faces"] == 12

    # fettle_fix resolves path="focused" via quick_fix path (mocked)
    seen_fix: list[Path] = []

    def fake_qf(s, d, machine=None):
        seen_fix.append(Path(s))
        return {
            "output": str(d), "machine": "Bambu Lab A1 0.4 nozzle", "process": "0.20mm Standard @BBL A1",
            "reverting_settings": 0, "changes": [], "elapsed_seconds": 0.1,
        }

    from object_healer import bambu_prepare
    monkeypatch.setattr(bambu_prepare, "quick_fix_project", fake_qf)
    fx = mcp_server.call_tool("fettle_fix", {"path": "focused", "heal_mesh": False, "fix_bambu": True})
    assert fx["ok"] is True and seen_fix == [out.resolve()]

    # Stdio MCP `fettle_what_is_this`
    req = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "fettle_what_is_this", "arguments": {"since_revision": 2}}}
    buf = io.BytesIO()
    assert mcp_server.serve_mcp_stdio(
        in_stream=io.BytesIO((json.dumps(req) + "\n").encode("utf-8")),
        out_stream=buf,
    ) == 0
    resp = json.loads(buf.getvalue().decode("utf-8").strip())
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert resp["result"]["isError"] is False
    assert payload["ok"] is True and payload["unchanged"] is True and payload["active_tab"] == "heal"
