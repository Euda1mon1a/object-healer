"""Tier-1 GUI tests: Maker Suite handoffs, Info.plist guard, defect markers, shared attention, and reload."""
import json
import os
import plistlib
from pathlib import Path
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import fill_panel, gui, plate_fill as pf, shared_attention  # noqa: E402
from object_healer.blender import HealResult  # noqa: E402
from test_plate_fill import CFG, ROOT, SETTINGS, SUB  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _write_app_bundle(parent: Path, name: str, exts: list[str] | None, *, create_plist: bool = True) -> Path:
    bundle = parent / name
    if create_plist:
        contents = bundle / "Contents"
        contents.mkdir(parents=True, exist_ok=True)
        plist_data: dict = {
            "CFBundleIdentifier": f"com.test.{bundle.stem.lower()}",
            "CFBundleName": bundle.stem,
        }
        if exts is not None:
            plist_data["CFBundleDocumentTypes"] = [
                {"CFBundleTypeName": "Mesh", "CFBundleTypeExtensions": list(exts)},
            ]
        with (contents / "Info.plist").open("wb") as fh:
            plistlib.dump(plist_data, fh)
    else:
        bundle.mkdir(parents=True, exist_ok=True)
    return bundle


def _write_box_3mf(path: Path, *, name: str = "box") -> Path:
    mset = SETTINGS.replace('value="box"', f'value="{name}"')
    box_tris = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}"/>'
        for a, b, c in (
            (0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6),
            (0, 1, 4), (1, 5, 4), (2, 6, 3), (3, 6, 7),
            (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5),
        )
    )
    sub_with_tris = SUB.replace("</vertices></mesh>", f"</vertices><triangles>{box_tris}</triangles></mesh>")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(pf.MODEL, ROOT)
        zf.writestr("3D/Objects/object_1.model", sub_with_tris)
        zf.writestr(pf.MSET, mset)
        zf.writestr(pf.PSET, json.dumps(CFG))
    return path


def test_maker_suite_apps_and_info_plist_extension_guard(qapp, monkeypatch, tmp_path):
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(tmp_path / "ui-focus.json"))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)

    assert set(gui.MAKER_SUITE_APPS) >= {"bambu", "kerf", "splinter", "chromophore", "zeronine"}
    assert gui.MAKER_SUITE_APPS["chromophore"] == ("Chromophore", Path("/Applications/Chromophore.app"))
    assert gui.MAKER_SUITE_APPS["zeronine"] == ("ZeroNine", Path("/Applications/ZeroNine.app"))

    bambu_app = _write_app_bundle(tmp_path, "BambuStudio.app", ["stl", "obj", "3mf"])
    kerf_app = _write_app_bundle(tmp_path, "Kerf.app", ["stl", "obj", "ply", "glb", "gltf", "3mf"])
    splinter_app = _write_app_bundle(tmp_path, "Splinter.app", ["stl", "obj", "glb", "gltf", "3mf"])
    chromo_app = _write_app_bundle(tmp_path, "Chromophore.app", ["stl", "obj", "glb", "3mf"])
    # Mirrors real /Applications/ZeroNine.app (Info.plist present, no CFBundleDocumentTypes)
    zeronine_app = _write_app_bundle(tmp_path, "ZeroNine.app", None)
    fake_zn_cli = tmp_path / "zeronine"
    fake_zn_cli.write_text("#!/bin/sh\nexit 0\n")
    fake_zn_cli.chmod(0o755)

    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "bambu", ("Bambu Studio", bambu_app))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "kerf", ("Kerf", kerf_app))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "splinter", ("Splinter", splinter_app))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "chromophore", ("Chromophore", chromo_app))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "zeronine", ("ZeroNine", zeronine_app))
    monkeypatch.setattr(gui, "find_zeronine_cli", lambda _app=None: fake_zn_cli)

    win = gui.App(probe_stomata=False)
    assert not win._handoff_chromophore_btn.isHidden()
    assert not win._handoff_zeronine_btn.isHidden()
    assert not win._handoff_chromophore_btn.isEnabled()
    assert not win._handoff_zeronine_btn.isEnabled()

    # .3mf enables Bambu, Kerf, Splinter, Chromophore (Info.plist) and ZeroNine (CLI path)
    part_3mf = _write_box_3mf(tmp_path / "part.3mf")
    win._add_files([str(part_3mf)], switch_to_fill=False)
    assert win._handoff_studio_btn.isEnabled()
    assert win._handoff_kerf_btn.isEnabled()
    assert win._handoff_splinter_btn.isEnabled()
    assert win._handoff_chromophore_btn.isEnabled()
    assert win._handoff_zeronine_btn.isEnabled()

    app_launches: list[tuple[Path, Path]] = []
    zn_launches: list[tuple[Path, Path]] = []
    monkeypatch.setattr(gui, "open_in_app", lambda app, p: app_launches.append((app, p)) or True)
    monkeypatch.setattr(gui, "open_in_zeronine_cli", lambda cli, p: zn_launches.append((cli, p)) or True)

    win._handoff_chromophore_btn.click()
    assert app_launches == [(chromo_app, part_3mf)]
    win._handoff_zeronine_btn.click()
    assert zn_launches == [(fake_zn_cli, part_3mf)]

    # .ply is ONLY supported by Kerf; Bambu, Splinter, Chromophore, ZeroNine must be disabled
    scan_ply = tmp_path / "scan.ply"
    scan_ply.write_text("ply\nformat ascii 1.0\nend_header\n")
    win._add_files([str(scan_ply)], switch_to_fill=False)
    assert win._handoff_kerf_btn.isEnabled()
    assert not win._handoff_studio_btn.isEnabled()
    assert not win._handoff_splinter_btn.isEnabled()
    assert not win._handoff_chromophore_btn.isEnabled()
    assert not win._handoff_zeronine_btn.isEnabled()

    # Programmatic call must not launch unsupported extension either
    app_launches.clear()
    win._handoff_open_app("chromophore")
    assert app_launches == []

    # Without ZeroNine CLI and with no CFBundleDocumentTypes, ZeroNine stays disabled even on .3mf
    monkeypatch.setattr(gui, "find_zeronine_cli", lambda _app=None: None)
    win._select_row(win._rows[0])
    assert not win._handoff_zeronine_btn.isEnabled()

    # Missing Chromophore & ZeroNine bundles hide both buttons and row 3
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "chromophore", ("Chromophore", tmp_path / "MissingChromo.app"))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "zeronine", ("ZeroNine", tmp_path / "MissingZeroNine.app"))
    win._update_handoff_bar()
    assert win._handoff_chromophore_btn.isHidden()
    assert win._handoff_zeronine_btn.isHidden()
    assert win._handoff_row3.isHidden()
    win.close()


def test_open_in_app_refuses_unsupported_extension_and_allows_empty_fixture_dir(monkeypatch, tmp_path):
    popens: list[list[str]] = []
    monkeypatch.setattr(gui.subprocess, "Popen", lambda cmd, **kw: popens.append(cmd))

    chromo_app = _write_app_bundle(tmp_path, "Chromophore.app", ["3mf", "stl"])
    ply_file = tmp_path / "cloud.ply"
    ply_file.write_text("ply\n")
    assert gui.open_in_app(chromo_app, ply_file) is False
    assert popens == []

    # Empty .app fixture dir with no Info.plist remains permitted for test compatibility
    empty_app = _write_app_bundle(tmp_path, "FakeApp.app", None, create_plist=False)
    assert gui.open_in_app(empty_app, ply_file) is True
    assert popens == [["open", "-a", str(empty_app), str(ply_file)]]


def test_defect_markers_forwarded_from_heal_worker_and_backwards_compat(qapp, monkeypatch, tmp_path):
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(tmp_path / "ui-focus.json"))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)

    win = gui.App(probe_stomata=False)
    ok_stl = tmp_path / "good.stl"
    ok_stl.write_text("solid s\nendsolid s\n")
    ok_out = tmp_path / "good_healed.stl"
    ok_out.write_text("solid s\nendsolid s\n")
    bad_stl = tmp_path / "broken.stl"
    bad_stl.write_text("solid b\nendsolid b\n")
    part_3mf = _write_box_3mf(tmp_path / "model.3mf")
    out_3mf = _write_box_3mf(tmp_path / "model_healed.3mf")

    win._add_files([str(ok_stl), str(bad_stl), str(part_3mf)], switch_to_fill=False)

    checked = dict(
        saved_and_reloaded=True, closed_manifold=True, consistent_winding=True,
        positive_volume=True, degenerate_faces=0, duplicate_faces=0, self_intersections=0,
    )
    fixed_marker = {"x": 1.0, "y": 2.0, "z": 3.0, "kind": "fixed_self_intersection"}
    active_marker = {"x": 4.0, "y": 5.0, "z": 6.0, "kind": "self_intersection"}
    res_marker = {"x": 0.5, "y": 0.5, "z": 0.5, "kind": "fixed_self_intersection"}

    def fake_heal(path, *, blender, strip_floaters, fix_bambu=False):
        if path == str(ok_stl):
            return HealResult(True, path, str(ok_out), 12, 20, validation={**checked, "defect_markers": [fixed_marker]})
        if path == str(bad_stl):
            return HealResult(False, path, reason="self-intersections remain", validation={"defect_markers": [active_marker]})
        return HealResult(
            True, path, str(out_3mf), 24, 36,
            validation={"resources": [{**checked, "resource": "3D/Objects/object_1.model", "defect_markers": [res_marker]}]},
        )

    monkeypatch.setattr(gui, "heal_file", fake_heal)
    worker = gui.HealWorker([str(ok_stl), str(bad_stl), str(part_3mf)], "/bin/blender", False, fix_bambu=True)
    worker.progress.connect(win._on_progress)
    worker.run()

    row_ok, row_bad, row_3mf = win._rows
    assert row_ok.defect_markers == [fixed_marker]
    assert "defect_markers" not in row_ok.repair_report
    assert row_ok.repair_report["phase"] == "validated"
    assert row_bad.defect_markers == [active_marker]
    assert row_bad.repair_report == {"phase": "failed"}
    assert len(row_3mf.defect_markers) == 1 and row_3mf.defect_markers[0]["kind"] == "fixed_self_intersection"

    # Last completed ok row (3mf) is selected with model_space=True
    assert win.heal_preview.canvas._defect_markers[0]["kind"] == "fixed_self_intersection"
    assert win.heal_preview.canvas._defect_markers_model_space is True

    # Selecting STL row forwards its markers with model_space=False
    win._select_row(row_ok)
    assert win.heal_preview.canvas._defect_markers == [fixed_marker]
    assert win.heal_preview.canvas._defect_markers_model_space is False

    # Selecting failed row forwards its active red markers
    win._select_row(row_bad)
    assert win.heal_preview.canvas._defect_markers == [active_marker]

    # Legacy 5-arg and 4-arg _on_progress calls remain 100% compatible
    win._on_progress(str(ok_stl), True, "12v  20f", "ok", str(ok_out))
    assert row_ok.defect_markers == []
    win._on_progress(str(bad_stl), False, "refused", "painted mesh")
    assert row_bad._status.text() == "error"

    win._clear_done()
    assert win.heal_preview.canvas._defect_markers == []
    win.close()


def test_shared_attention_ui_focus_wiring_across_tabs_and_signals(qapp, monkeypatch, tmp_path):
    focus_file = tmp_path / "ui-focus.json"
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(focus_file))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)

    win = gui.App(probe_stomata=False)
    doc0 = shared_attention.read_ui_focus()
    assert doc0["present"] is True and doc0["active_tab"] == "heal"
    rev = doc0["revision"]

    stl = tmp_path / "mesh.stl"
    stl.write_text("solid s\nendsolid s\n")
    healed = tmp_path / "mesh_healed.stl"
    healed.write_text("solid s\nendsolid s\n")
    win._add_files([str(stl)], switch_to_fill=False)
    doc1 = shared_attention.read_ui_focus()
    assert doc1["revision"] > rev
    assert doc1["active_tab"] == "heal" and doc1["selected_path"] == str(stl)
    rev = doc1["revision"]

    win._on_progress(
        str(stl), True, "8v  12f", "ok", str(healed),
        {"phase": "validated", "defect_markers": [{"x": 0.0, "y": 0.0, "z": 0.0, "kind": "fixed_self_intersection"}]},
    )
    doc2 = shared_attention.read_ui_focus()
    assert doc2["revision"] > rev
    assert doc2["output_path"] == str(healed) and doc2["status"] == "done" and doc2["defect_count"] == 0
    rev = doc2["revision"]

    # Switch to Fill plate, load a project, and change printer
    win._tabs.setCurrentWidget(win.fill_panel)
    doc3 = shared_attention.read_ui_focus()
    assert doc3["revision"] > rev and doc3["active_tab"] == "fill"
    rev = doc3["revision"]

    proj = _write_box_3mf(tmp_path / "plate.3mf")
    win.fill_panel.load(proj, chosen=True)
    doc4 = shared_attention.read_ui_focus()
    assert doc4["revision"] > rev and doc4["selected_path"] == str(proj)
    rev = doc4["revision"]

    win.fill_panel.set_target_printer("a1")
    doc5 = shared_attention.read_ui_focus()
    assert doc5["revision"] > rev and doc5["target_printer"] == "a1"
    rev = doc5["revision"]

    # Switch to Prepare for Bambu (carries plate.3mf), wait for inspect idle, then emit ui_focus_changed
    win._tabs.setCurrentWidget(win.bambu_panel)
    import time
    deadline = time.monotonic() + 8.0
    while win.bambu_panel.worker is not None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    doc6 = shared_attention.read_ui_focus()
    assert doc6["revision"] > rev and doc6["active_tab"] == "prepare"
    rev = doc6["revision"]

    win.bambu_panel.ui_focus_changed.emit({
        "active_tab": "prepare",
        "selected_path": str(proj),
        "output_path": str(tmp_path / "plate_prepared.3mf"),
        "target_printer": "Bambu Lab H2C 0.4 nozzle",
        "status": "prepared",
        "revert_count": 0,
    })
    doc7 = shared_attention.read_ui_focus()
    assert doc7["revision"] > rev
    assert doc7["active_tab"] == "prepare"
    assert doc7["target_printer"] == "Bambu Lab H2C 0.4 nozzle"
    assert doc7["revert_count"] == 0
    assert doc7["status"] == "prepared"
    win.close()


def test_fill_panel_disk_change_banner_and_reload_preserves_camera(qapp, tmp_path):
    proj = _write_box_3mf(tmp_path / "live.3mf", name="v1_box")
    panel = fill_panel.FillPanel(recent=lambda: None, opener=lambda p: None)
    assert not panel._watch_timer.isActive()  # disabled in offscreen mode

    panel.load(proj, chosen=True)
    assert panel._plan is not None and "v1_box" in panel._source_label.text()
    assert panel._reload_banner.isHidden()
    assert panel.check_source_changed() is False

    # Adjust camera, view mode, and printer target before disk edit
    panel.set_target_printer("a1")
    panel._set_view_mode("2.5d")
    panel._stage._yaw = 123.5
    panel._stage._pitch = 54.0
    panel._stage._zoom = 1.85

    # Rewrite file on disk with a different payload & newer mtime_ns
    _write_box_3mf(proj, name="v2_updated_box")
    st = proj.stat()
    os.utime(proj, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

    assert panel.check_source_changed() is True
    assert not panel._reload_banner.isHidden()
    assert "v1_box" in panel._source_label.text()  # non-destructive until user reloads

    assert panel.reload_source() is True
    assert panel._reload_banner.isHidden()
    assert "v2_updated_box" in panel._source_label.text()
    assert panel._stage._yaw == pytest.approx(123.5)
    assert panel._stage._pitch == pytest.approx(54.0)
    assert panel._stage._zoom == pytest.approx(1.85)
    assert panel._view_mode == "2.5d"
    assert panel.target_printer() == "a1"
    assert panel.check_source_changed() is False
    panel.close()


def test_menus_ctrl_r_reload_ctrl_shift_r_latest_and_escaped_ampersands(qapp, monkeypatch, tmp_path):
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(tmp_path / "ui-focus.json"))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)

    win = gui.App(probe_stomata=False)
    assert [a.text() for a in win.menuBar().actions()] == ["File", "Edit", "View"]

    file_actions = {a.text(): a for a in win.menuBar().actions()[0].menu().actions() if not a.isSeparator()}
    assert file_actions["Reload File"].shortcut().toString() == "Ctrl+R"
    assert file_actions["Latest from Bambu"].shortcut().toString() == "Ctrl+Shift+R"

    calls: list[str] = []
    monkeypatch.setattr(win.fill_panel, "reload_source", lambda: calls.append("fill") or True)
    monkeypatch.setattr(win.bambu_panel, "reload_source", lambda: calls.append("bambu") or True)
    orig_update = win._update_heal_preview
    monkeypatch.setattr(win, "_update_heal_preview", lambda *, force=False: calls.append(f"heal:{force}") or orig_update(force=force))

    win._tabs.setCurrentIndex(0)
    file_actions["Reload File"].trigger()
    win._tabs.setCurrentWidget(win.fill_panel)
    file_actions["Reload File"].trigger()
    win._tabs.setCurrentWidget(win.bambu_panel)
    file_actions["Reload File"].trigger()
    assert calls == ["heal:True", "fill", "bambu"]

    # Every QPushButton / QCheckBox in App must escape literal '&' as '&&'
    for widget in win.findChildren((QtWidgets.QPushButton, QtWidgets.QCheckBox)):
        text = widget.text()
        stripped = text.replace("&&", "")
        assert "&" not in stripped, f"Unescaped '&' mnemonic in {type(widget).__name__}: {text!r}"
    win.close()


def test_heal_mesh_3d_preview_sync_header_and_cross_tab_handoffs(qapp, monkeypatch, tmp_path):
    focus_file = tmp_path / "ui-focus.json"
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(focus_file))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")

    proj = _write_box_3mf(tmp_path / "active_box.3mf", name="active_box")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: proj)

    win = gui.App(probe_stomata=False)
    # Fill plate auto-loads recent project; switching to empty Heal mesh immediately previews it in 3D
    win._tabs.setCurrentWidget(win.fill_panel)
    assert win.fill_panel.active_file() == proj
    assert win.fill_panel._send_heal_btn.isEnabled()

    win._tabs.setCurrentIndex(0)
    assert win._rows == []
    assert win._previewed_path == proj
    assert win.heal_preview.canvas._scene is not None
    assert len(win.heal_preview.canvas._scene.parts) >= 1
    assert win.heal_preview.canvas._status_badge == ("FROM FILL PLATE", "#a2a5aa")

    doc = shared_attention.read_ui_focus()
    assert doc["active_tab"] == "heal"
    assert doc["selected_path"] == str(proj)
    assert doc["status"] == "preview"
    assert doc["view_mode"] == "3d"

    # Switching 3D -> 2.5D on Heal preview immediately updates ui-focus.json
    win.heal_preview.set_view_mode("2.5d")
    assert shared_attention.read_ui_focus()["view_mode"] == "2.5d"
    win.heal_preview.set_view_mode("3d")

    # Whole Heal tab accepts drops (not only the small left DropZone)
    assert win._tabs.widget(0).acceptDrops() is True

    # Header 'Latest from Bambu' while on Heal mesh stays on Heal mesh and queues/previews it
    win._header_latest()
    assert win._tabs.currentIndex() == 0
    assert [r.path for r in win._rows] == [str(proj)]

    # Header 'Open 3MF...' while on Heal mesh stays on Heal mesh
    proj2 = _write_box_3mf(tmp_path / "second_box.3mf", name="second_box")
    monkeypatch.setattr(gui.QFileDialog, "getOpenFileNames", lambda *a: ([str(proj2)], ""))
    win._header_choose_3mf()
    assert win._tabs.currentIndex() == 0
    assert str(proj2) in [r.path for r in win._rows]
    assert win._previewed_path == proj2

    # Switching Heal mesh (proj2 selected) -> Fill plate carries proj2 automatically; sending back selects proj2
    win._tabs.setCurrentWidget(win.fill_panel)
    assert win.fill_panel.active_file() == proj2
    win.fill_panel._send_heal_btn.click()
    assert win._tabs.currentIndex() == 0
    assert win._selected_row is not None and win._selected_row.path == str(proj2)

    # Send from Prepare for Bambu to Heal mesh works cleanly (source == proj2 preserved without reload)
    win.bambu_panel.source = proj2
    win.bambu_panel._enable_inputs()
    assert win.bambu_panel.send_heal_btn.isEnabled()
    win._tabs.setCurrentWidget(win.bambu_panel)
    win.bambu_panel.send_heal_btn.click()
    assert win._tabs.currentIndex() == 0
    assert win._selected_row is not None and win._selected_row.path == str(proj2)
    win.close()
