import json
import os
import time
from zipfile import ZipFile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
widgets = pytest.importorskip("PyQt6.QtWidgets")
from object_healer import bambu_panel, gui


@pytest.fixture(scope="module")
def app():
    return widgets.QApplication.instance() or widgets.QApplication([])


def wait_idle(panel, app):
    until = time.monotonic() + 8
    while panel.worker is not None:
        app.processEvents()
        assert time.monotonic() < until
        time.sleep(0.005)


def test_open_check_and_prepare_from_window(tmp_path, monkeypatch, app):
    source = tmp_path / "stand.3mf"
    config = {"print_settings_id": "My process", "printer_settings_id": "H2C machine",
              "filament_settings_id": ["Red", "Blue"], "filament_map": ["2", "2"],
              "nozzle_diameter": ["0.6", "0.6"], "filament_map_mode": "Manual",
              "inherits_group": ["Process base", "", "", ""]}
    with ZipFile(source, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(config))
    monkeypatch.setattr(widgets.QFileDialog, "getOpenFileName", lambda *args: (str(source), ""))
    calls = []
    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": False, "errors": ["Missing retained override"],
        "reverts": [{"preset": "print", "key": "layer_height", "project": "0.42", "gui_will_use": "0.30"}]
    })

    def prepare(src, output, **kwargs):
        calls.append((src, output, kwargs))
        return {"output": str(output), "plate": 2, "prediction_seconds": 3905, "weight_grams": 2.5,
                "startup_checked": True, "reverting_settings": 0,
                "preset_changes": [{"previous_preset": "Earlier base", "selected_preset": "Process base",
                                    "previous_override_keys": ["wall_loops"], "slot": 0}],
                "used_nozzles": [{"head": "right", "nozzle_mm": 0.6}]}

    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", prepare)
    win = gui.App()
    panel = win.bambu_panel
    win._tabs.setCurrentWidget(panel)
    win._open_active()
    wait_idle(panel, app)
    assert "layer_height" in panel.report.toPlainText()
    assert panel.preset_fields["process"].text() == "Process base"
    assert panel.head.currentData() == "right"
    panel.process_edits.setPlainText("layer_height=0.42")
    panel.plate.setValue(2)
    panel.build_btn.click()
    assert not panel.build_btn.isEnabled()
    wait_idle(panel, app)
    assert calls[0][0:2] == (source, tmp_path / "stand_p2_sliced.3mf")
    assert bambu_panel._destination(source) == tmp_path / "stand_prepared.3mf"
    args = calls[0][2]
    assert (args["head"], args["nozzle"], args["filament"], args["plate"]) == ("right", 0.6, None, 2)
    assert args["process_overrides"] == {"layer_height": "0.42"}
    assert "1h 5m 5s" in panel.report.toPlainText()
    assert "2.5 g" in panel.report.toPlainText()
    assert "Previous overrides cleared: wall_loops" in panel.report.toPlainText()
    assert panel.open_btn.isEnabled()
    panel.process_edits.setPlainText("layer_height=0.42\nlayer_height=0.20")
    panel.build_btn.click()
    assert "unique key" in panel.report.toPlainText()
    assert not panel.open_btn.isEnabled()
    assert len(calls) == 1
    panel.process_edits.clear()
    panel.nozzle.clear()
    panel.build_btn.click()
    assert "Enter the expected nozzle diameter" in panel.report.toPlainText()
    assert len(calls) == 1
    panel.head.setCurrentIndex(panel.head.findData("both"))
    panel.build_btn.click()
    wait_idle(panel, app)
    assert len(calls) == 2
    assert calls[-1][2]["head"] == "both" and calls[-1][2]["nozzle"] is None
    win.close()


def test_failed_inspection_keeps_window_usable(tmp_path, app):
    panel = bambu_panel.BambuPanel()
    source = tmp_path / "broken.3mf"
    source.write_text("broken archive")
    panel.load(source)
    wait_idle(panel, app)
    assert "zip" in panel.report.toPlainText().lower()
    assert not panel.open_btn.isEnabled()
    assert panel.inputs.isEnabled()


def _make_fake_system_dir(tmp_path):
    for sub in ("machine", "process", "filament"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)
    # Non-instantiated machine_model that must NOT appear in instantiated printer lists
    (tmp_path / "machine" / "Bambu Lab A1.json").write_text(json.dumps({
        "type": "machine_model", "name": "Bambu Lab A1", "model_id": "N2S",
        "nozzle_diameter": "0.4;0.2;0.6;0.8",
    }))
    (tmp_path / "machine" / "Bambu Lab A1 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab A1 0.4 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab A1", "printer_variant": "0.4", "setting_id": "GM030",
        "nozzle_diameter": ["0.4"], "physical_extruder_map": ["0"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256",
        "default_print_profile": "0.20mm Standard @BBL A1",
        "default_filament_profile": ["Bambu PLA Basic @BBL A1"],
    }))
    (tmp_path / "machine" / "Bambu Lab A1 0.6 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab A1 0.6 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab A1", "printer_variant": "0.6", "setting_id": "GM031",
        "nozzle_diameter": ["0.6"], "physical_extruder_map": ["0"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "256",
        "default_print_profile": "0.30mm Strength @BBL A1 0.6 nozzle",
        "default_filament_profile": ["Bambu PLA Basic @BBL A1"],
    }))
    (tmp_path / "machine" / "Bambu Lab H2C 0.4 nozzle.json").write_text(json.dumps({
        "type": "machine", "name": "Bambu Lab H2C 0.4 nozzle", "instantiation": "true",
        "printer_model": "Bambu Lab H2C", "printer_variant": "0.4", "setting_id": "GM040",
        "nozzle_diameter": ["0.4", "0.4"], "physical_extruder_map": ["1", "0"],
        "printable_area": ["0x0", "330x0", "330x320", "0x320"], "printable_height": "325",
        "default_print_profile": "0.20mm Standard @BBL H2C",
        "default_filament_profile": ["Bambu PLA Basic @BBL H2C"],
    }))
    (tmp_path / "process" / "0.20mm Standard @BBL A1.json").write_text(json.dumps({
        "type": "process", "name": "0.20mm Standard @BBL A1", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle"],
    }))
    (tmp_path / "process" / "0.30mm Strength @BBL A1 0.6 nozzle.json").write_text(json.dumps({
        "type": "process", "name": "0.30mm Strength @BBL A1 0.6 nozzle", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.6 nozzle"],
    }))
    (tmp_path / "process" / "0.30mm Standard @BBL A1 0.6 nozzle.json").write_text(json.dumps({
        "type": "process", "name": "0.30mm Standard @BBL A1 0.6 nozzle", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.6 nozzle"],
    }))
    (tmp_path / "process" / "0.20mm Standard @BBL H2C.json").write_text(json.dumps({
        "type": "process", "name": "0.20mm Standard @BBL H2C", "instantiation": "true",
        "compatible_printers": ["Bambu Lab H2C 0.4 nozzle"],
    }))
    (tmp_path / "filament" / "Bambu PLA Basic @BBL A1.json").write_text(json.dumps({
        "type": "filament", "name": "Bambu PLA Basic @BBL A1", "instantiation": "true",
        "compatible_printers": ["Bambu Lab A1 0.4 nozzle", "Bambu Lab A1 0.6 nozzle"],
    }))
    (tmp_path / "filament" / "Bambu PLA Basic @BBL H2C.json").write_text(json.dumps({
        "type": "filament", "name": "Bambu PLA Basic @BBL H2C", "instantiation": "true",
        "compatible_printers": ["Bambu Lab H2C 0.4 nozzle"],
    }))
    return tmp_path


def _head_enabled_map(combo):
    model = combo.model()
    return {combo.itemData(i): model.item(i).isEnabled() for i in range(combo.count()) if combo.itemData(i) is not None}


def test_a1_preset_selection_and_single_nozzle_adaptation(tmp_path, monkeypatch, app):
    sys_dir = _make_fake_system_dir(tmp_path / "bbl")
    panel = bambu_panel.BambuPanel(system_dir=sys_dir)

    machine_items = [panel.preset_combos["machine"].itemText(i) for i in range(panel.preset_combos["machine"].count())]
    assert "Bambu Lab A1" not in machine_items  # machine_model excluded
    assert "Bambu Lab A1 0.4 nozzle" in machine_items
    assert "Bambu Lab A1 0.6 nozzle" in machine_items
    assert "Bambu Lab H2C 0.4 nozzle" in machine_items

    # Click A1 0.6 quick chip -> single nozzle auto-selected, compatible processes filtered
    panel.quick_machine_btns["Bambu Lab A1 0.6 nozzle"].click()
    assert panel.preset_fields["machine"].text() == "Bambu Lab A1 0.6 nozzle"
    assert panel.preset_fields["process"].text() == "0.30mm Strength @BBL A1 0.6 nozzle"
    assert panel.head.currentData() == "single"
    assert panel.nozzle.text() == "0.6"
    assert _head_enabled_map(panel.head) == {"single": True, "right": False, "left": False, "both": False}
    assert "Bambu Lab A1" in panel.machine_badge.text()
    assert "256×256×256 mm" in panel.machine_badge.text()
    assert "Single nozzle" in panel.machine_badge.text()
    proc_items = [panel.preset_combos["process"].itemText(i) for i in range(panel.preset_combos["process"].count())]
    assert proc_items == ["0.30mm Standard @BBL A1 0.6 nozzle", "0.30mm Strength @BBL A1 0.6 nozzle"]

    # Switch to H2C 0.4 quick chip -> dual-head options re-enabled, single disabled & cleared
    panel.quick_machine_btns["Bambu Lab H2C 0.4 nozzle"].click()
    assert panel.preset_fields["machine"].text() == "Bambu Lab H2C 0.4 nozzle"
    assert panel.preset_fields["process"].text() == "0.20mm Standard @BBL H2C"
    assert panel.head.currentData() is None
    assert _head_enabled_map(panel.head) == {"single": False, "right": True, "left": True, "both": True}
    assert "Dual head" in panel.machine_badge.text()

    # Load an A1 0.4 project and prepare for A1 0.6
    source = tmp_path / "a1_part.3mf"
    cfg = {
        "print_settings_id": "0.20mm Standard @BBL A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
        "inherits_group": ["0.20mm Standard @BBL A1", "Bambu PLA Basic @BBL A1", "Bambu Lab A1 0.4 nozzle"],
    }
    with ZipFile(source, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(cfg))

    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": True, "errors": [], "reverts": []
    })
    calls = []

    def fake_prepare(src, output, **kwargs):
        calls.append((src, output, kwargs))
        return {
            "output": str(output), "plate": 1, "prediction_seconds": 1245, "weight_grams": 18.4,
            "startup_checked": True, "reverting_settings": 0, "preset_changes": [],
            "machine": kwargs["machine"],
            "used_nozzles": [{"head": "single", "nozzle_mm": kwargs["nozzle"]}],
        }

    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", fake_prepare)

    panel.load(source)
    wait_idle(panel, app)
    assert panel.preset_fields["machine"].text() == "Bambu Lab A1 0.4 nozzle"
    assert panel.head.currentData() == "single"
    assert panel.nozzle.text() == "0.4"
    assert panel.quick_machine_btns["Bambu Lab A1 0.4 nozzle"].property("class") == "chipOn"

    # Switch to A1 0.6, clear nozzle to verify single-nozzle auto-inference, and prepare
    panel.quick_machine_btns["Bambu Lab A1 0.6 nozzle"].click()
    panel.nozzle.clear()
    panel.build_btn.click()
    wait_idle(panel, app)
    assert len(calls) == 1
    args = calls[0][2]
    assert args["machine"] == "Bambu Lab A1 0.6 nozzle"
    assert args["process"] == "0.30mm Strength @BBL A1 0.6 nozzle"
    assert args["head"] == "single"
    assert args["nozzle"] == 0.6
    assert "Printer: Bambu Lab A1 0.6 nozzle" in panel.report.toPlainText()
    assert "Sliced nozzle: single · 0.6 mm" in panel.report.toPlainText()
    assert panel.open_btn.isEnabled()


def test_bambu_panel_accepts_3mf_drop(tmp_path, monkeypatch, app):
    from PyQt6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PyQt6.QtGui import QDragEnterEvent, QDropEvent

    panel = bambu_panel.BambuPanel(system_dir=tmp_path)
    assert panel.acceptDrops()
    dropped = tmp_path / "drop_a1.3mf"
    dropped.write_text("not a zip")
    loaded = []
    monkeypatch.setattr(panel, "load", loaded.append)

    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(dropped))])
    enter = QDragEnterEvent(QPointF(10, 10).toPoint(), Qt.DropAction.CopyAction, mime,
                            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    panel.dragEnterEvent(enter)
    assert enter.isAccepted()
    drop = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                      Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    panel.dropEvent(drop)
    assert loaded == [dropped]


def test_bambu_panel_reveal_and_send_to_fill_handoff(tmp_path, monkeypatch, app):
    source = tmp_path / "handoff_a1.3mf"
    cfg = {
        "print_settings_id": "0.20mm Standard @BBL A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "filament_settings_id": ["Bambu PLA Basic @BBL A1"],
        "physical_extruder_map": ["0"],
        "nozzle_diameter": ["0.4"],
    }
    with ZipFile(source, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(cfg))
    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": True, "errors": [], "reverts": []
    })
    sent, popens = [], []
    monkeypatch.setattr(bambu_panel.sys, "platform", "darwin")
    monkeypatch.setattr(bambu_panel.subprocess, "Popen", lambda cmd, **kw: popens.append(cmd))

    panel = bambu_panel.BambuPanel(system_dir=tmp_path, on_send_to_fill=sent.append)
    assert not panel.reveal_btn.isEnabled()
    assert not panel.send_fill_btn.isHidden() and not panel.send_fill_btn.isEnabled()
    panel.load(source)
    wait_idle(panel, app)
    assert panel.reveal_btn.isEnabled() and panel.send_fill_btn.isEnabled()
    panel.reveal_btn.click()
    assert popens == [["open", "-R", str(source)]]
    panel.send_fill_btn.click()
    assert sent == [source]


def _make_multiplate_3mf(path):
    """Build a minimal 3-plate 3MF with custom source process overrides for GUI clarity tests."""
    cfg = {
        "print_settings_id": "0.20mm High Quality @BBL X2D",
        "printer_settings_id": "Bambu Lab X2D 0.4 nozzle",
        "filament_settings_id": [
            "Bambu PLA Matte @BBL X2D 0.4 nozzle",
            "Bambu PETG Basic @BBL X2D 0.4 nozzle",
            "Bambu PLA Basic @BBL X2D 0.4 nozzle",
        ],
        "nozzle_diameter": ["0.4", "0.4"],
        "different_settings_to_system": [
            "enable_support;support_interface_filament;support_top_z_distance;support_style",
            "", "", "", "",
        ],
    }
    mset = (
        "<config>"
        '<object id="2"><metadata key="name" value="01_housing_back"/></object>'
        '<object id="4"><metadata key="name" value="02_housing_front"/></object>'
        '<object id="6"><metadata key="name" value="03_paddle_rotor"/></object>'
        '<object id="8"><metadata key="name" value="04_crank_input"/></object>'
        '<object id="10"><metadata key="name" value="05_compound_gear"/></object>'
        '<plate><metadata key="plater_id" value="1"/><metadata key="plater_name" value=" housing halves"/>'
        '<model_instance><metadata key="object_id" value="2"/></model_instance>'
        '<model_instance><metadata key="object_id" value="4"/></model_instance></plate>'
        '<plate><metadata key="plater_id" value="2"/><metadata key="plater_name" value="paddle rotor"/>'
        '<model_instance><metadata key="object_id" value="6"/></model_instance></plate>'
        '<plate><metadata key="plater_id" value="3"/><metadata key="plater_name" value="crank and compound gear"/>'
        '<model_instance><metadata key="object_id" value="8"/></model_instance>'
        '<model_instance><metadata key="object_id" value="10"/></model_instance></plate>'
        "</config>"
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps(cfg))
        archive.writestr("Metadata/model_settings.config", mset)
    return path


def test_destination_naming_and_custom_path_preservation(tmp_path, monkeypatch, app):
    src = _make_multiplate_3mf(tmp_path / "Water_Whisk.3mf")
    # 1-arg backward compat
    assert bambu_panel._destination(src) == tmp_path / "Water_Whisk_prepared.3mf"
    # Descriptive helpers
    assert (
        bambu_panel._destination(src, machine="Bambu Lab A1 0.4 nozzle", plate=3, mode="sliced")
        == tmp_path / "Water_Whisk_a1_04_p3_sliced.3mf"
    )
    assert (
        bambu_panel._destination(src, machine="Bambu Lab A1 0.4 nozzle", mode="quickfix")
        == tmp_path / "Water_Whisk_a1_04_quickfix.3mf"
    )

    sys_dir = _make_fake_system_dir(tmp_path / "bbl")
    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": True, "errors": [], "reverts": []
    })
    panel = bambu_panel.BambuPanel(system_dir=sys_dir)
    panel.load(src)
    wait_idle(panel, app)

    # Custom path via Save as… is never clobbered by machine/plate/override edits
    custom = tmp_path / "my_custom_export.3mf"
    monkeypatch.setattr(widgets.QFileDialog, "getSaveFileName", lambda *a: (str(custom), ""))
    panel.choose_destination()
    panel.quick_machine_btns["Bambu Lab A1 0.4 nozzle"].click()
    panel.plate.setValue(3)
    panel.override_chips["Functional"].click()
    assert panel.destination.text() == str(custom)


def test_planned_changes_chips_plates_preview_toggle_and_session_outputs(tmp_path, monkeypatch, app):
    sys_dir = _make_fake_system_dir(tmp_path / "bbl")
    src = _make_multiplate_3mf(tmp_path / "Water_Whisk.3mf")
    monkeypatch.setattr(bambu_panel.bambu_checks, "audit_project", lambda *a, **kw: {
        "gui_parity_passed": True, "errors": [], "reverts": []
    })

    plate_filter_calls = []
    preview_load_calls = []
    panel = bambu_panel.BambuPanel(system_dir=sys_dir)
    monkeypatch.setattr(
        panel.preview, "set_plate_filter",
        lambda plate, *, preserve_camera=False, sync=False: plate_filter_calls.append((plate, preserve_camera)),
    )
    orig_load_file = panel.preview.load_file

    def tracked_load(path, **kwargs):
        preview_load_calls.append((path, kwargs))
        return orig_load_file(path, **kwargs)

    monkeypatch.setattr(panel.preview, "load_file", tracked_load)

    panel.load(src)
    wait_idle(panel, app)

    # Plate dropdown populated with names & part counts, synced two-way with spinbox
    labels = [panel.plate_combo.itemText(i) for i in range(panel.plate_combo.count())]
    assert labels == [
        "Plate 1 · housing halves (2 parts)",
        "Plate 2 · paddle rotor (1 part)",
        "Plate 3 · crank and compound gear (2 parts)",
    ]
    assert not panel.planned_strip.isHidden()
    assert "No preset, override, or orientation changes queued." in panel.planned_label.text()

    # Selecting Plate 3 via dropdown updates spinbox & preview filter
    panel.plate_combo.setCurrentIndex(2)
    assert panel.plate.value() == 3
    assert plate_filter_calls[-1] == (3, False)

    # Switching to A1 0.4 shows Printer diff, Process diff, and amber warning about cleared custom source overrides
    panel.quick_machine_btns["Bambu Lab A1 0.4 nozzle"].click()
    plan_txt = panel.planned_label.text()
    warn_txt = panel.planned_warn_label.text()
    assert "X2D 0.4 → A1 0.4" in plan_txt
    assert "3 filament slots auto-remapped" in plan_txt
    assert "0.20mm High Quality → 0.20mm Standard" in plan_txt
    assert not panel.planned_warn_label.isHidden()
    assert "support_interface_filament" in warn_txt
    assert "support_top_z_distance" in warn_txt

    # Functional chip highlights chipOn, populates exact 5 overrides, updates Planned Changes
    panel.override_chips["Functional"].click()
    assert panel.override_chips["Functional"].property("class") == "chipOn"
    assert panel.override_chips["Tree Hybrid"].property("class") == "chip"
    assert panel.override_chips["Light Decorative"].property("class") == "chip"
    parsed = bambu_panel._overrides(panel.process_edits.toPlainText())
    assert parsed == bambu_panel.FUNCTIONAL_OVERRIDES
    assert "Overrides (Functional): tree_hybrid supports, gyroid infill, 3 walls" in panel.planned_label.text()

    # Light Decorative chip highlights chipOn and warns about hollow/decorative lightning infill
    panel.override_chips["Light Decorative"].click()
    assert panel.override_chips["Light Decorative"].property("class") == "chipOn"
    assert panel.override_chips["Functional"].property("class") == "chip"
    assert "lightning infill (hollow/decorative)" in panel.planned_label.text()
    assert "hollow/decorative" in panel.planned_warn_label.text()

    # Manual edit clears chip highlight; Clear resets
    panel.process_edits.setPlainText("layer_height=0.16")
    assert all(btn.property("class") == "chip" for btn in panel.override_chips.values())
    panel.override_chips["Functional"].click()
    assert panel.override_chips["Functional"].property("class") == "chipOn"
    panel.override_chips["Clear"].click()
    assert panel.process_edits.toPlainText() == ""
    assert all(btn.property("class") == "chip" for btn in panel.override_chips.values())

    # Re-apply Functional and run Quick Fix + Prepare & Slice -> distinct filenames + Session Outputs + Prepared toggle
    panel.override_chips["Functional"].click()
    qf_outputs = []
    prep_outputs = []

    def fake_qf(s, out, **kw):
        qf_outputs.append((out, kw))
        return {
            "output": str(out), "plate": kw["plate"], "machine": kw["machine"], "process": kw["process"],
            "reverting_settings": 0, "changes": ["Converted to A1 0.4"], "elapsed_seconds": 0.7,
        }

    def fake_prep(s, out, **kw):
        prep_outputs.append((out, kw))
        return {
            "output": str(out), "plate": kw["plate"], "machine": kw["machine"], "process": kw["process"],
            "prediction_seconds": 4200, "weight_grams": 54.3, "startup_checked": True,
            "reverting_settings": 0, "preset_changes": [], "used_nozzles": [{"head": "single", "nozzle_mm": 0.4}],
        }

    monkeypatch.setattr(bambu_panel.bambu_prepare, "quick_fix_project", fake_qf)
    monkeypatch.setattr(bambu_panel.bambu_prepare, "prepare_project", fake_prep)

    assert panel.preview_source_btn.property("class") == "segOn"
    assert not panel.preview_prepared_btn.isEnabled()

    panel.quick_fix_btn.click()
    wait_idle(panel, app)
    assert qf_outputs[0][0].name == "Water_Whisk_a1_04_functional_quickfix.3mf"
    assert panel.preview_prepared_btn.isEnabled()
    assert panel.preview_prepared_btn.property("class") == "segOn"
    assert "Water_Whisk_a1_04_functional_quickfix.3mf" in panel.last_output_label.text()
    assert len(panel._session_outputs) == 1

    panel.build_btn.click()
    wait_idle(panel, app)
    assert prep_outputs[0][0].name == "Water_Whisk_a1_04_functional_p3_sliced.3mf"
    assert len(panel._session_outputs) == 2
    assert not panel.session_outputs_strip.isHidden()
    assert panel.session_outputs_count.text() == "2 files"
    assert "54.3 g" in panel.report.toPlainText()

    # Clicking run #1 in Session Outputs restores its Quick Fix report & output path
    panel._session_output_btns[0].click()
    assert panel._output == qf_outputs[0][0]
    assert "Quick Fix completed" in panel.report.toPlainText()
    assert panel._session_output_btns[0].property("class") == "sessionRowOn"
    assert panel._session_output_btns[1].property("class") == "sessionRow"

    # Toggling Source <-> Prepared calls preview load with preserve_camera=True
    preview_load_calls.clear()
    panel.preview_source_btn.click()
    assert panel.preview_source_btn.property("class") == "segOn"
    assert preview_load_calls[-1][0] == src
    assert preview_load_calls[-1][1].get("preserve_camera") is True
    assert preview_load_calls[-1][1].get("plate") == 3
