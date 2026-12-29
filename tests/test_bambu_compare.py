"""Unit and GUI tests for BambuPanel baseline compare, disk-watch reload banner, handoffs, and focus signal."""
import json
import os
import plistlib
import time
from pathlib import Path
from zipfile import ZipFile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
widgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import bambu_panel, shared_attention


@pytest.fixture(scope="module")
def app():
    return widgets.QApplication.instance() or widgets.QApplication([])


def wait_idle(panel, app):
    until = time.monotonic() + 8
    while panel.worker is not None:
        app.processEvents()
        assert time.monotonic() < until
        time.sleep(0.005)


def _write_project(path: Path, *, printer="Bambu Lab A1 0.6 nozzle", process="0.30mm Standard @BBL A1 0.6 nozzle",
                   nozzle="0.6", extra_bytes: bytes = b"") -> Path:
    cfg = {
        "print_settings_id": process,
        "printer_settings_id": printer,
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "physical_extruder_map": ["0"],
        "nozzle_diameter": [nozzle],
        "inherits_group": [process, "Bambu PLA Basic @BBL A1", printer],
    }
    with ZipFile(path, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(cfg))
        if extra_bytes:
            archive.writestr("Metadata/extra.bin", extra_bytes)
    return path


def _make_app_bundle(path: Path, extensions: list[str] | None) -> Path:
    contents = path / "Contents"
    contents.mkdir(parents=True, exist_ok=True)
    info = {
        "CFBundleIdentifier": f"com.test.{path.stem.lower()}",
        "CFBundleName": path.stem,
    }
    if extensions is not None:
        info["CFBundleDocumentTypes"] = [{"CFBundleTypeExtensions": extensions, "CFBundleTypeRole": "Viewer"}]
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    return path


def test_delta_formatting_and_compare_helpers():
    assert bambu_panel._format_delta_duration(8050, 6600) == "-24m 10s (-18%)"
    assert bambu_panel._format_delta_duration(3600, 3600) == "0s (0%)"
    assert bambu_panel._format_delta_duration(3600, 7265) == "+1h 1m 5s (+102%)"
    assert bambu_panel._format_delta_duration(0, 120) == "+2m 0s"
    assert bambu_panel._format_delta_duration(1000, 999) == "-1s (0%)"

    assert bambu_panel._format_delta_grams(38.0, 29.6) == "-8.4 g (-22%)"
    assert bambu_panel._format_delta_grams(18.4, 18.4) == "0 g (0%)"
    assert bambu_panel._format_delta_grams(20.0, 25.0) == "+5.0 g (+25%)"
    assert bambu_panel._format_delta_grams(0.0, 4.2) == "+4.2 g"

    base = {"prediction_seconds": 8050, "weight_grams": 38.0, "reverting_settings": 0,
            "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}]}
    cand = {"prediction_seconds": 6600, "weight_grams": 29.6, "reverting_settings": 0,
            "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}]}
    cmp = bambu_panel._compare_prepared(base, cand)
    assert cmp["nozzle_match"] is True
    assert "-24m 10s (-18%)" in cmp["delta_line"]
    assert "-8.4 g (-22%)" in cmp["delta_line"]
    assert "0 reverts" in cmp["delta_line"]
    assert "nozzle/head match" in cmp["delta_line"]

    mismatch = dict(cand, used_nozzles=[{"head": "right", "nozzle_mm": 0.4}])
    cmp2 = bambu_panel._compare_prepared(base, mismatch)
    assert cmp2["nozzle_match"] is False
    assert "nozzle/head changed" in cmp2["delta_line"]


def test_light_decorative_chip_and_baseline_vs_candidate_comparison(tmp_path, monkeypatch, app):
    src_a = _write_project(tmp_path / "dragon.3mf")
    src_b = _write_project(tmp_path / "helmet.3mf")
    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": True, "errors": [], "reverts": [],
    })

    runs = [
        {"prediction_seconds": 8050, "weight_grams": 38.0, "reverting_settings": 0,
         "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}]},
        {"prediction_seconds": 6600, "weight_grams": 29.6, "reverting_settings": 0,
         "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}]},
        {"prediction_seconds": 6000, "weight_grams": 25.0, "reverting_settings": 0,
         "used_nozzles": [{"head": "right", "nozzle_mm": 0.4}]},
    ]
    recorded_overrides = []

    def fake_prepare(src, output, **kwargs):
        recorded_overrides.append(dict(kwargs.get("process_overrides") or {}))
        Path(output).write_bytes(b"prepared")
        spec = runs.pop(0)
        return {
            "output": str(output), "plate": kwargs["plate"], "startup_checked": True,
            "preset_changes": [], "machine": kwargs["machine"], **spec,
        }

    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", fake_prepare)
    panel = bambu_panel.BambuPanel(system_dir=tmp_path)
    panel.load(src_a)
    wait_idle(panel, app)

    assert panel._baseline is None
    assert panel.compare_strip.isHidden()

    # Run 1 -> automatically pins baseline
    panel.build_btn.click()
    wait_idle(panel, app)
    assert panel._baseline is not None
    assert panel._baseline["prediction_seconds"] == 8050
    assert not panel.compare_strip.isHidden()
    assert "BASELINE PINNED" in panel.compare_title.text()
    assert not panel.pin_baseline_btn.isEnabled()
    assert panel.clear_baseline_btn.isEnabled()

    # Click Light Decorative chip -> applies exact 5 overrides while preserving existing ones
    panel.process_edits.setPlainText("layer_height=0.24")
    light_btn = panel.override_chips["Light Decorative"]
    assert light_btn.text() == "Light Decorative"
    light_btn.click()
    parsed = bambu_panel._overrides(panel.process_edits.toPlainText())
    assert parsed["layer_height"] == "0.24"
    for k, v in bambu_panel.LIGHT_DECORATIVE_OVERRIDES.items():
        assert parsed[k] == v

    # Run 2 -> side-by-side comparison in BOTH compare_strip and VERIFICATION RESULTS
    panel.build_btn.click()
    wait_idle(panel, app)
    assert recorded_overrides[-1]["sparse_infill_pattern"] == "lightning"
    assert recorded_overrides[-1]["wall_loops"] == "2"
    strip_text = panel.compare_label.text()
    report_text = panel.report.toPlainText()
    for expected in ("Δ time -24m 10s (-18%)", "Δ grams -8.4 g (-22%)", "0 reverts", "nozzle/head match"):
        assert expected in strip_text
        assert expected in report_text
    assert panel.pin_baseline_btn.isEnabled()

    # Re-pin candidate as new baseline, then run 3 compares against 6600s / 29.6g with nozzle change
    panel.pin_baseline_btn.click()
    assert panel._baseline["prediction_seconds"] == 6600
    assert "BASELINE PINNED" in panel.compare_title.text()
    panel.build_btn.click()
    wait_idle(panel, app)
    assert "-10m 0s (-9%)" in panel.compare_label.text()
    assert "nozzle/head changed" in panel.compare_label.text()
    assert "nozzle/head changed" in panel.report.toPlainText()

    # Clear baseline hides strip; loading different source clears baseline too
    panel.clear_baseline_btn.click()
    assert panel._baseline is None
    assert panel.compare_strip.isHidden()
    panel.pin_baseline()
    assert panel._baseline is not None
    panel.load(src_b)
    wait_idle(panel, app)
    assert panel._baseline is None
    assert panel.compare_strip.isHidden()


def test_disk_change_detection_and_non_destructive_reload(tmp_path, monkeypatch, app):
    src = _write_project(tmp_path / "live.3mf")
    audit_calls = []

    def fake_audit(path, sys_dir, plate=1):
        audit_calls.append(len(Path(path).read_bytes()))
        return {"gui_parity_passed": True, "errors": [], "reverts": []}

    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", fake_audit)
    panel = bambu_panel.BambuPanel(system_dir=tmp_path)
    panel.load(src)
    wait_idle(panel, app)

    assert panel._source_sig is not None
    assert not panel._watch_timer.isActive()  # disabled automatically in offscreen mode
    assert panel.reload_banner.isHidden()
    assert panel.check_source_changed() is False

    # User adds unsaved process & material overrides
    panel.process_edits.setPlainText("sparse_infill_pattern=lightning\nwall_loops=2")
    panel.material_edits.setPlainText("filament_bridge_speed=65")

    # Modify file on disk -> banner appears, overrides untouched
    _write_project(src, extra_bytes=b"updated-geometry-payload-1234567890")
    st = src.stat()
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert panel.check_source_changed() is True
    assert not panel.reload_banner.isHidden()
    assert "Project changed on disk — reload to inspect latest" in panel.reload_banner_label.text()
    assert panel.reload_btn.text() == "Reload (⌘R)"
    assert "sparse_infill_pattern=lightning" in panel.process_edits.toPlainText()
    assert "filament_bridge_speed=65" in panel.material_edits.toPlainText()

    # Click Reload (⌘R) -> reloads file, updates sig, hides banner, preserves unsaved overrides!
    old_sig = panel._source_sig
    panel.reload_btn.click()
    wait_idle(panel, app)
    assert panel.reload_banner.isHidden()
    assert panel._source_sig != old_sig
    assert panel.check_source_changed() is False
    assert "sparse_infill_pattern=lightning" in panel.process_edits.toPlainText()
    assert "filament_bridge_speed=65" in panel.material_edits.toPlainText()
    assert len(audit_calls) == 2 and audit_calls[1] > audit_calls[0]


def test_ui_focus_signal_and_handoff_buttons_and_ampersands(tmp_path, monkeypatch, app):
    focus_file = tmp_path / "ui-focus.json"
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(focus_file))

    src = _write_project(tmp_path / "focus_part.3mf")
    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": False, "errors": [],
        "reverts": [{"preset": "print", "key": "wall_loops", "project": "3", "gui_will_use": "2"}],
    })
    monkeypatch.setattr(bambu_panel.bambu_prepare, "quick_fix_project", lambda s, out, **kw: (
        Path(out).write_bytes(b"fixed") and None
    ) or {
        "output": str(out), "plate": 1, "machine": kw.get("machine") or "", "process": kw.get("process") or "",
        "reverting_settings": 0, "changes": ["Refreshed"], "elapsed_seconds": 0.4,
    })
    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", lambda s, out, **kw: (
        Path(out).write_bytes(b"sliced") and None
    ) or {
        "output": str(out), "plate": 1, "prediction_seconds": 900, "weight_grams": 12.0,
        "startup_checked": True, "reverting_settings": 0, "preset_changes": [],
        "machine": kw.get("machine") or "", "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}],
    })

    # 1. Missing Chromophore & ZeroNine bundles -> buttons hidden
    monkeypatch.setattr(bambu_panel, "CHROMOPHORE_APP", tmp_path / "MissingChromophore.app")
    monkeypatch.setattr(bambu_panel, "ZERONINE_APP", tmp_path / "MissingZeroNine.app")
    panel = bambu_panel.BambuPanel(system_dir=tmp_path)
    assert panel.chromophore_btn.isHidden()
    assert panel.zeronine_btn.isHidden()

    # Check zero unescaped single '&' on any QPushButton / QCheckBox in BambuPanel
    for cls in (widgets.QPushButton, widgets.QCheckBox):
        for w in panel.findChildren(cls):
            cleaned = w.text().replace("&&", "")
            assert "&" not in cleaned, f"Unescaped '&' in {cls.__name__}: {w.text()!r}"

    events = []
    panel.ui_focus_changed.connect(events.append)

    panel.load(src)
    wait_idle(panel, app)
    assert events[-1]["active_tab"] == "prepare"
    assert events[-1]["selected_path"] == str(src)
    assert events[-1]["revert_count"] == 1
    assert events[-1]["status"] == "reverts_detected"
    assert events[-1]["view_mode"] == "3d"

    # Verify payload writes cleanly through shared_attention.write_ui_focus with view_mode
    panel.preview.set_view_mode("2.5d")
    assert panel.focus_state()["view_mode"] == "2.5d"
    doc = shared_attention.write_ui_focus(**panel.focus_state())
    assert doc["active_tab"] == "prepare" and doc["revert_count"] == 1 and doc["view_mode"] == "2.5d"

    # Preset switch emits focus
    before = len(events)
    panel.select_machine("Bambu Lab A1 0.6 nozzle")
    assert len(events) > before
    assert events[-1]["target_printer"] == "Bambu Lab A1 0.6 nozzle"

    # Explicit audit emits focus
    before = len(events)
    panel.inspect()
    wait_idle(panel, app)
    assert len(events) > before and events[-1]["revert_count"] == 1

    # Quick Fix emits focus with output_path & 0 reverts
    panel.quick_fix_btn.click()
    wait_idle(panel, app)
    assert events[-1]["status"] == "quick_fixed"
    assert events[-1]["revert_count"] == 0
    assert events[-1]["output_path"] is not None

    # Prepare emits focus with output_path & 0 reverts
    panel.build_btn.click()
    wait_idle(panel, app)
    assert events[-1]["status"] == "prepared"
    assert events[-1]["revert_count"] == 0
    assert events[-1]["output_path"] is not None

    # 2. Installed Chromophore (supports .3mf) + ZeroNine (no CFBundleDocumentTypes, uses CLI fallback)
    chromo = _make_app_bundle(tmp_path / "Chromophore.app", ["stl", "3mf", "glb"])
    zn = _make_app_bundle(tmp_path / "ZeroNine.app", None)
    zn_cli = tmp_path / "zeronine"
    zn_cli.write_text("#!/bin/sh\n")
    monkeypatch.setattr(bambu_panel, "CHROMOPHORE_APP", chromo)
    monkeypatch.setattr(bambu_panel, "ZERONINE_APP", zn)
    monkeypatch.setattr(bambu_panel, "ZERONINE_CLI", zn_cli)
    monkeypatch.setattr(bambu_panel.shutil, "which", lambda _name: None)
    popens = []
    monkeypatch.setattr(bambu_panel.subprocess, "Popen", lambda cmd, **kw: popens.append(cmd))

    panel._enable_inputs()
    assert not panel.chromophore_btn.isHidden() and panel.chromophore_btn.isEnabled()
    assert not panel.zeronine_btn.isHidden() and panel.zeronine_btn.isEnabled()
    active = str(panel.active_file())
    panel.chromophore_btn.click()
    panel.zeronine_btn.click()
    assert popens == [["open", "-a", str(chromo), active], [str(zn_cli), "open", active]]

    # Without zeronine CLI and without .3mf in ZeroNine Info.plist -> disabled (safe against macOS alert)
    monkeypatch.setattr(bambu_panel, "ZERONINE_CLI", tmp_path / "missing_zeronine")
    panel._enable_inputs()
    assert not panel.zeronine_btn.isHidden()
    assert not panel.zeronine_btn.isEnabled()

    # Chromophore bundle that only declares .obj (not .3mf) -> disabled via Info.plist guard
    chromo_obj = _make_app_bundle(tmp_path / "ChromophoreObjOnly.app", ["obj"])
    monkeypatch.setattr(bambu_panel, "CHROMOPHORE_APP", chromo_obj)
    panel._enable_inputs()
    assert not panel.chromophore_btn.isHidden()
    assert not panel.chromophore_btn.isEnabled()


def test_preview_canvas_not_clipped_with_both_banners_at_1160x780(tmp_path, app):
    from object_healer import gui

    win = gui.App(probe_stomata=False)
    win.resize(1160, 780)
    panel = win.bambu_panel
    win._tabs.setCurrentWidget(panel)
    src = _write_project(tmp_path / "layout_check.3mf")
    panel.source = src
    panel._prepared({
        "output": str(tmp_path / "layout_check_prepared.3mf"), "plate": 1,
        "prediction_seconds": 8050, "weight_grams": 38.0, "startup_checked": True,
        "reverting_settings": 0, "preset_changes": [], "machine": "Bambu Lab A1 0.6 nozzle",
        "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}],
    })
    panel._prepared({
        "output": str(tmp_path / "layout_check_prepared_2.3mf"), "plate": 1,
        "prediction_seconds": 6600, "weight_grams": 29.6, "startup_checked": True,
        "reverting_settings": 0, "preset_changes": [], "machine": "Bambu Lab A1 0.6 nozzle",
        "used_nozzles": [{"head": "single", "nozzle_mm": 0.6}],
    })
    panel.reload_banner.setVisible(True)
    win.show()
    app.processEvents()
    assert not panel.reload_banner.isHidden()
    assert not panel.compare_strip.isHidden()
    assert panel.preview.canvas.geometry().bottom() <= panel.preview.height()
    win.close()
