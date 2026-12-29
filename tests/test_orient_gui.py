import json
import os
import time
from zipfile import ZipFile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
widgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import bambu_panel, gui, orient


@pytest.fixture(scope="module")
def app():
    return widgets.QApplication.instance() or widgets.QApplication([])


def wait_idle(panel, app):
    until = time.monotonic() + 8
    while panel.worker is not None:
        app.processEvents()
        assert time.monotonic() < until
        time.sleep(0.005)


def _make_sample_3mf(path, process_name="0.24mm Balanced Strength @BBL H2C 0.6 nozzle"):
    config = {
        "print_settings_id": process_name,
        "printer_settings_id": "Bambu Lab H2C 0.6 nozzle",
        "filament_settings_id": ["Generic PETG @BBL H2C"],
        "filament_map": ["1"],
        "filament_map_mode": "Manual",
        "nozzle_diameter": ["0.6", "0.6"],
        "inherits_group": [process_name, "Generic PETG @BBL H2C", "Bambu Lab H2C 0.6 nozzle"],
    }
    with ZipFile(path, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(config))
    return path


def _fake_analysis(path, *, mode="auto", prefer_bed_face="auto", process_name="", plate=1):
    resolved = "strength" if mode == "auto" else mode
    face = prefer_bed_face if prefer_bed_face != "auto" else "-x"
    return {
        "path": str(path),
        "requested_mode": mode,
        "resolved_mode": resolved,
        "selected_face": face,
        "reason": "cleat/dock keyword + Balanced Strength preset" if mode == "auto" else f"manual {mode} mode",
        "prefer_bed_face": prefer_bed_face,
        "bed_contact_mm2": 1129.5,
        "current_bed_contact_mm2": 0.0,
        "bed_contact_delta_mm2": 1129.5,
        "overhang_area_mm2": 120.0,
        "current_overhang_area_mm2": 640.0,
        "overhang_delta_mm2": -520.0,
        "rotated_objects": 6,
        "skipped_objects": 8,
        "objects": [],
        "elapsed_seconds": 0.04,
    }


def test_default_keep_and_mode_switching_updates_readout(tmp_path, monkeypatch, app):
    source = _make_sample_3mf(tmp_path / "french_cleat_wall_dock.3mf")
    monkeypatch.setattr(
        bambu_panel.bambu_checks,
        "audit_project",
        lambda *a, **kw: {"gui_parity_passed": True, "errors": [], "reverts": []},
    )
    calls = []

    def fake_analyze(path, *, mode="auto", prefer_bed_face="auto", process_name="", plate=1):
        calls.append((path, mode, prefer_bed_face, process_name, plate))
        return _fake_analysis(path, mode=mode, prefer_bed_face=prefer_bed_face, process_name=process_name, plate=plate)

    monkeypatch.setattr(orient, "analyze_project_orientation", fake_analyze)

    panel = bambu_panel.BambuPanel(system_dir=tmp_path)
    # Default is Keep so existing projects never rotate unexpectedly.
    assert panel.selected_orient_mode() == "keep"
    assert panel.selected_prefer_bed_face() == "auto"
    assert panel.orient_mode_btns["keep"].property("class") == "chipOn"
    assert "Kept as saved" in panel.orient_readout.text()

    panel.load(source)
    wait_idle(panel, app)
    assert panel.selected_orient_mode() == "keep"
    assert calls == []

    # Switching across all modes updates chip state and readout cleanly.
    for mode_key in ("auto", "strength", "resolution", "balanced"):
        panel.orient_mode_btns[mode_key].click()
        assert panel.selected_orient_mode() == mode_key
        assert panel.orient_mode_btns[mode_key].property("class") == "chipOn"
        for other_key, btn in panel.orient_mode_btns.items():
            if other_key != mode_key:
                assert btn.property("class") == "chip"
        txt = panel.orient_readout.text()
        assert "1130" in txt
        assert "-520" in txt
        if mode_key == "auto":
            assert "Auto → Strength" in txt
            assert "cleat/dock keyword" in txt
        else:
            assert mode_key.capitalize() in txt

    # Switch back to Keep -> clears readout & returns to muted default.
    panel.orient_mode_btns["keep"].click()
    assert panel.selected_orient_mode() == "keep"
    assert "Kept as saved" in panel.orient_readout.text()


def test_tie_break_selector_and_prepare_worker_args(tmp_path, monkeypatch, app):
    source = _make_sample_3mf(tmp_path / "dock_plate.3mf")
    monkeypatch.setattr(
        bambu_panel.bambu_checks,
        "audit_project",
        lambda *a, **kw: {"gui_parity_passed": True, "errors": [], "reverts": []},
    )
    monkeypatch.setattr(orient, "analyze_project_orientation", _fake_analysis)

    prep_calls = []
    qf_calls = []

    def fake_prepare(src, output, **kwargs):
        prep_calls.append((src, output, kwargs))
        return {
            "output": str(output),
            "plate": kwargs["plate"],
            "prediction_seconds": 1800,
            "weight_grams": 42.0,
            "startup_checked": True,
            "reverting_settings": 0,
            "preset_changes": [],
            "used_nozzles": [{"head": "left", "nozzle_mm": 0.6}],
            "orientation": _fake_analysis(
                src, mode=kwargs["orient_mode"], prefer_bed_face=kwargs["prefer_bed_face"],
                process_name=kwargs["process"], plate=kwargs["plate"],
            ),
        }

    def fake_quick_fix(src, output, **kwargs):
        qf_calls.append((src, output, kwargs))
        return {
            "output": str(output),
            "plate": kwargs["plate"],
            "machine": kwargs["machine"] or "",
            "process": kwargs["process"] or "",
            "reverting_settings": 0,
            "sliced_verified": False,
            "changes": [],
            "elapsed_seconds": 0.8,
            "orientation": _fake_analysis(
                src, mode=kwargs["orient_mode"], prefer_bed_face=kwargs["prefer_bed_face"],
                process_name=kwargs["process"] or "", plate=kwargs["plate"],
            ),
        }

    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", fake_prepare)
    monkeypatch.setattr(bambu_panel.bambu_prepare, "quick_fix_project", fake_quick_fix)

    win = gui.App()
    panel = win.bambu_panel
    win._tabs.setCurrentWidget(panel)
    panel.load(source)
    wait_idle(panel, app)

    # First run with default Keep & Auto tie-break.
    panel.build_btn.click()
    wait_idle(panel, app)
    assert len(prep_calls) == 1
    assert prep_calls[0][0] == source
    assert prep_calls[0][1] != source
    assert prep_calls[0][2]["orient_mode"] == "keep"
    assert prep_calls[0][2]["prefer_bed_face"] == "auto"

    # Switch to Auto + Tie-break -X (Left).
    panel.orient_mode_btns["auto"].click()
    neg_x_idx = panel.orient_face_combo.findData("-x")
    assert neg_x_idx >= 0
    panel.orient_face_combo.setCurrentIndex(neg_x_idx)
    assert panel.selected_prefer_bed_face() == "-x"
    assert "-X (Left)" in panel.orient_readout.text()
    assert panel.focus_state()["orient_mode"] == "auto"
    assert panel.focus_state()["prefer_bed_face"] == "-x"

    # Prepare & Slice receives orient_mode='auto' and prefer_bed_face='-x'.
    panel.build_btn.click()
    wait_idle(panel, app)
    assert len(prep_calls) == 2
    assert prep_calls[1][1] != source
    assert prep_calls[1][2]["orient_mode"] == "auto"
    assert prep_calls[1][2]["prefer_bed_face"] == "-x"
    assert "Orientation: auto → strength · -X (Left)" in panel.report.toPlainText()

    # Quick Fix also receives orient_mode & prefer_bed_face.
    panel.orient_mode_btns["strength"].click()
    panel.quick_fix_btn.click()
    wait_idle(panel, app)
    assert len(qf_calls) == 1
    assert qf_calls[0][1] != source
    assert qf_calls[0][2]["orient_mode"] == "strength"
    assert qf_calls[0][2]["prefer_bed_face"] == "-x"
    assert "Orientation: strength → strength · -X (Left)" in panel.report.toPlainText()

    # Loading a different source resets back to Keep + Auto tie-break.
    other = _make_sample_3mf(tmp_path / "other_part.3mf")
    panel.load(other)
    wait_idle(panel, app)
    assert panel.selected_orient_mode() == "keep"
    assert panel.selected_prefer_bed_face() == "auto"
    win.close()


def test_concise_orient_reason_preserves_nested_parens():
    raw = (
        "6/6 part(s) rotated; french_cleat_dock_1: strength: -X (Left) down "
        "(bed 0→1130 mm², oh 1673→858 mm²; filename indicates functional part (cleat, dock)); "
        "tie (-X/+X) broken by -X (Left)"
    )
    assert bambu_panel._concise_orient_reason(raw) == "functional part (cleat, dock)"


def test_orient_scope_toggle_wires_all_plates_and_planned_height_delta(tmp_path, monkeypatch, app):
    source = _make_sample_3mf(tmp_path / "multi_plate_whisk.3mf")
    # Append 3-plate model_settings.config so multi-plate scope shows "Plate 3 only" vs "All plates"
    mset = (
        "<config>"
        '<object id="1"><metadata key="name" value="01_housing"/></object>'
        '<object id="8"><metadata key="name" value="04_crank_input"/></object>'
        '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value="housing"/>'
        '<model_instance><metadata key="object_id" value="1"/></model_instance></plate>'
        '<plate><metadata key="plater_id" value="3"/><metadata key="plater_name" value="crank"/>'
        '<model_instance><metadata key="object_id" value="8"/></model_instance></plate>'
        "</config>"
    )
    with ZipFile(source, "a") as archive:
        archive.writestr("Metadata/model_settings.config", mset)

    monkeypatch.setattr(
        bambu_panel.bambu_checks,
        "audit_project",
        lambda *a, **kw: {"gui_parity_passed": True, "errors": [], "reverts": []},
    )
    analyze_plates = []

    def fake_analyze(path, *, mode="auto", prefer_bed_face="auto", process_name="", plate=1):
        analyze_plates.append(plate)
        return {
            **_fake_analysis(path, mode=mode, prefer_bed_face=prefer_bed_face, process_name=process_name, plate=plate),
            "rotated_objects": 1,
            "objects": [{
                "object_id": "8",
                "name": "04_crank_input",
                "skipped": False,
                "selected_face": "+y",
                "current_metrics": {"height_mm": 52.0},
                "selected_metrics": {"height_mm": 155.1},
            }],
        }

    monkeypatch.setattr(orient, "analyze_project_orientation", fake_analyze)

    qf_calls = []
    prep_calls = []
    monkeypatch.setattr(bambu_panel.bambu_prepare, "quick_fix_project", lambda s, out, **kw: (
        qf_calls.append(kw) or {
            "output": str(out), "plate": kw["plate"], "machine": kw["machine"] or "",
            "process": kw["process"] or "", "reverting_settings": 0, "changes": [], "elapsed_seconds": 0.5,
        }
    ))
    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", lambda s, out, **kw: (
        prep_calls.append(kw) or {
            "output": str(out), "plate": kw["plate"], "prediction_seconds": 1200, "weight_grams": 25.0,
            "startup_checked": True, "reverting_settings": 0, "preset_changes": [],
            "used_nozzles": [{"head": "left", "nozzle_mm": 0.6}],
        }
    ))

    panel = bambu_panel.BambuPanel(system_dir=tmp_path)
    panel.load(source)
    wait_idle(panel, app)

    assert panel.selected_orient_all_plates() is False
    assert panel.orient_scope_btns["plate"].property("class") == "chipOn"
    assert panel.orient_scope_btns["all"].property("class") == "chip"

    panel.plate.setValue(3)
    panel.orient_mode_btns["strength"].click()
    assert analyze_plates[-1] == 3
    assert "Plate 3 only" in panel.planned_label.text()
    assert "04_crank_input: 52 → 155 mm" in panel.planned_label.text()

    panel.quick_fix_btn.click()
    wait_idle(panel, app)
    assert qf_calls[-1]["orient_all_plates"] is False

    # Switch scope to All plates -> passes plate=None to analyze & orient_all_plates=True to workers
    panel.orient_scope_btns["all"].click()
    assert panel.selected_orient_all_plates() is True
    assert panel.orient_scope_btns["all"].property("class") == "chipOn"
    assert panel.orient_scope_btns["plate"].property("class") == "chip"
    assert analyze_plates[-1] is None
    assert "All plates" in panel.planned_label.text()

    panel.quick_fix_btn.click()
    wait_idle(panel, app)
    assert qf_calls[-1]["orient_all_plates"] is True

    panel.build_btn.click()
    wait_idle(panel, app)
    assert prep_calls[-1]["orient_all_plates"] is True
