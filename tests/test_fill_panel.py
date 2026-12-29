import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import fill_panel, gui  # noqa: E402
from object_healer import plate_fill as pf  # noqa: E402

from test_plate_fill import box3mf  # noqa: E402,F401  (fixture)


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_follows_bambu_then_fills_and_opens(qapp, box3mf):  # noqa: F811
    opened = []
    panel = fill_panel.FillPanel(recent=lambda: box3mf, opener=opened.append)
    assert "box.3mf" in panel._source_label.text() and "Test Printer" in panel._source_label.text()
    panel._count.setValue(500)
    assert not panel._fill_btn.isEnabled() and "not 500" in panel._info.text()
    panel._count.setValue(8)
    assert panel._fill_btn.isEnabled() and "8 placed" in panel._info.text()
    out = panel.fill()
    assert out == box3mf.with_name("box_x8.3mf") and opened == [out] and out.is_file()
    assert "opened it in Bambu Studio" in panel._note.text()


def test_without_a_project_the_button_waits(qapp):
    panel = fill_panel.FillPanel(recent=lambda: None, opener=lambda p: None)
    assert "Choose a 3MF" in panel._source_label.text()
    assert not panel._fill_btn.isEnabled() and panel.fill() is None


def test_a_bad_file_says_why(qapp, tmp_path):
    bad = tmp_path / "bad.3mf"
    bad.write_text("not a zip")
    panel = fill_panel.FillPanel(recent=lambda: bad, opener=lambda p: None)
    assert panel._note.text() and not panel._fill_btn.isEnabled()


def test_window_has_all_workflows(qapp, monkeypatch):
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()
    assert [win._tabs.tabText(i) for i in range(win._tabs.count())] == [
        "Heal mesh", "Fill plate", "Prepare for Bambu"
    ]


def test_names_from_the_file_are_shown_as_text(qapp, box3mf, tmp_path):  # noqa: F811
    from test_plate_fill import rewrite
    from object_healer import plate_fill
    evil = rewrite(box3mf, tmp_path / "evil.3mf", {plate_fill.MSET: [(
        b'value="box"', b'value="&lt;img src=x&gt;"')]})
    panel = fill_panel.FillPanel(recent=lambda: evil, opener=lambda p: None)
    assert "<img" not in panel._source_label.text() and "&lt;img" in panel._source_label.text()


def test_messages_are_plain_text(qapp):
    from PyQt6.QtCore import Qt
    panel = fill_panel.FillPanel(recent=lambda: None, opener=lambda p: None)
    assert panel._note.textFormat() == Qt.TextFormat.PlainText
    assert panel._info.textFormat() == Qt.TextFormat.PlainText


def test_plate_stage_renders_single_object_plan_in_all_modes(qapp, box3mf):  # noqa: F811
    panel = fill_panel.FillPanel(recent=lambda: box3mf, opener=lambda p: None)
    assert panel._plan is not None
    assert panel._plan.bed == (0.0, 0.0, 200.0, 100.0)
    assert panel.target_printer() == "source"
    panel._stage.resize(640, 480)
    for mode in ("3d", "2.5d", "2d"):
        panel._stage.set_view_mode(mode)
        pixmap = panel._stage.grab()
        assert not pixmap.isNull() and pixmap.width() > 0 and pixmap.height() > 0


def test_single_object_a1_selection_rendering_and_write(qapp, box3mf):  # noqa: F811
    import json
    import zipfile

    opened = []
    panel = fill_panel.FillPanel(recent=lambda: box3mf, opener=opened.append)
    assert panel.target_printer() == "source"
    assert panel._plan.bed == (0.0, 0.0, 200.0, 100.0)

    panel.set_target_printer("a1")
    assert panel.target_printer() == "a1"
    assert "Bambu Lab A1 (256 × 256 mm · Single Nozzle)" in panel._stage_facts.text()
    assert "Single nozzle" in panel._printer_hint.text()
    assert "Left nozzle" not in panel._stage_facts.text()
    assert panel._stage._bed_size() == (256.0, 256.0)
    assert panel._stage.hud_printer_badge_text() == "Bambu Lab A1 · Single Nozzle"

    panel._stage.resize(640, 480)
    for mode in ("3d", "2.5d", "2d"):
        panel._set_view_mode(mode)
        pixmap = panel._stage.grab()
        assert not pixmap.isNull() and pixmap.width() > 0 and pixmap.height() > 0

    panel._count.setValue(4)
    out = panel.fill()
    assert out is not None and out.is_file() and opened == [out]
    with zipfile.ZipFile(out) as z:
        cfg = json.loads(z.read(pf.PSET))
    assert cfg["printer_model"] == "Bambu Lab A1"
    assert cfg["printer_settings_id"] == "Bambu Lab A1 0.4 nozzle"
    assert cfg["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert cfg["physical_extruder_map"] == ["0"]
    assert cfg["extruder_printable_area"] == []
    assert panel._plan.bed == (0.0, 0.0, 200.0, 100.0)


def test_multi_object_a1_hides_h2c_cues_renders_and_writes(qapp, tmp_path):
    import json
    import zipfile
    from test_assemble import _box_verts

    # Build a synthetic H2C multi-part project and verify switching to A1 adapts all UI cues.
    path = tmp_path / "stand_h2c.3mf"
    root = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources>\n'
        '  <object id="2" type="model"><components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        '  <object id="4" type="model"><components><component p:path="/3D/Objects/object_2.model" objectid="3" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        ' </resources>\n'
        ' <build>\n'
        '  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 13.5" printable="1" />\n'
        '  <item objectid="4" transform="1 0 0 0 1 0 0 0 1 200 128 12.5" printable="1" />\n'
        ' </build>\n</model>\n'
    )
    mset = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        '  <object id="2"><metadata key="name" value="White lower"/><metadata key="extruder" value="1"/>'
        '<part id="1" subtype="normal_part"><metadata key="name" value="White lower"/><metadata key="extruder" value="1"/><mesh_stat face_count="12"/></part></object>\n'
        '  <object id="4"><metadata key="name" value="Red upper"/><metadata key="extruder" value="3"/>'
        '<part id="3" subtype="normal_part"><metadata key="name" value="Red upper"/><metadata key="extruder" value="3"/><mesh_stat face_count="12"/></part></object>\n'
        '  <plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="100"/></model_instance></plate>\n'
        '</config>\n'
    )
    cfg = {
        "printer_settings_id": "Bambu Lab H2C 0.4 nozzle",
        "printable_area": ["0x0", "330x0", "330x320", "0x320"],
        "extruder_printable_area": ["0x0,325x0,325x320,0x320", "25x0,330x0,330x320,25x320"],
        "bed_exclude_area": [],
        "enable_prime_tower": "1",
        "prime_tower_width": "60",
        "wipe_tower_x": ["262"],
        "wipe_tower_y": ["257"],
        "filament_colour": ["#FFFFFF", "#000000", "#FF0000", "#FFD700"],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root)
        z.writestr("3D/Objects/object_1.model", f'<model><resources><object id="1" type="model"><mesh><vertices>{_box_verts(120, 80, 27)}</mesh></object></resources></model>')
        z.writestr("3D/Objects/object_2.model", f'<model><resources><object id="3" type="model"><mesh><vertices>{_box_verts(120, 48, 25)}</mesh></object></resources></model>')
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))

    def _swatch_texts(p):
        out = []
        for i in range(p._swatches.count()):
            w = p._swatches.itemAt(i).widget()
            if w is not None:
                out.append(w.text())
        return out

    opened = []
    panel = fill_panel.FillPanel(recent=lambda: path, opener=opened.append)
    panel.resize(1120, 720)
    assert panel.target_printer() == "h2c"
    assert panel._fil_section.text() == "FILAMENT & NOZZLE GROUPING"
    assert "Left nozzle" in panel._red_base.text()
    assert any("· L" in t for t in _swatch_texts(panel))
    assert any("· R" in t for t in _swatch_texts(panel))

    panel.set_target_printer("a1")
    assert panel.target_printer() == "a1"
    assert panel._fil_section.text() == "FILAMENT & COLOR OPTIONS"
    assert "Left nozzle" not in panel._red_base.text()
    assert "Bambu Lab A1 (256 × 256 mm · Single Nozzle)" in panel._stage_facts.text()
    assert "Left nozzle" not in panel._stage_facts.text()
    sw = _swatch_texts(panel)
    assert sw and all("· L" not in t and "· R" not in t for t in sw)
    assert panel._stage._bed_size() == (256.0, 256.0)
    assert panel._stage.hud_printer_badge_text() == "Bambu Lab A1 · Single Nozzle"

    for pmode in ("assemble", "one-plate"):
        panel._set_preview_mode(pmode)
        for vmode in ("3d", "2.5d", "2d"):
            panel._set_view_mode(vmode)
            pm = panel._stage.grab()
            assert not pm.isNull() and pm.width() > 0 and pm.height() > 0

    out_asm = panel.fill()
    assert out_asm is not None and out_asm.is_file()
    with zipfile.ZipFile(out_asm) as z:
        out_cfg = json.loads(z.read(pf.PSET))
    assert out_cfg["printer_model"] == "Bambu Lab A1"
    assert out_cfg["printable_area"] == ["0x0", "256x0", "256x256", "0x256"]
    assert out_cfg["extruder_printable_area"] == []


def test_a1_source_multi_3mf_auto_selects_a1_and_surfaces_ams_lite_advisory(qapp, tmp_path):
    import json
    import zipfile
    from test_assemble import _box_verts

    path = tmp_path / "a1_six_slots.3mf"
    root = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">\n'
        ' <resources>\n'
        '  <object id="2" type="model"><components><component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        '  <object id="4" type="model"><components><component p:path="/3D/Objects/object_2.model" objectid="3" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>\n'
        ' </resources>\n'
        ' <build>\n'
        '  <item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 10" printable="1" />\n'
        '  <item objectid="4" transform="1 0 0 0 1 0 0 0 1 180 128 10" printable="1" />\n'
        ' </build>\n</model>\n'
    )
    mset = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        '  <object id="2"><metadata key="name" value="Part A"/><metadata key="extruder" value="1"/>'
        '<part id="1" subtype="normal_part"><metadata key="name" value="Part A"/><metadata key="extruder" value="1"/><mesh_stat face_count="12"/></part></object>\n'
        '  <object id="4"><metadata key="name" value="Part B"/><metadata key="extruder" value="5"/>'
        '<part id="3" subtype="normal_part"><metadata key="name" value="Part B"/><metadata key="extruder" value="5"/><mesh_stat face_count="12"/></part></object>\n'
        '  <plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="2"/><metadata key="instance_id" value="0"/><metadata key="identify_id" value="100"/></model_instance></plate>\n'
        '</config>\n'
    )
    cfg = {
        "printer_model": "Bambu Lab A1",
        "printer_settings_id": "Bambu Lab A1 0.4 nozzle",
        "printable_area": ["0x0", "256x0", "256x256", "0x256"],
        "extruder_printable_area": [],
        "bed_exclude_area": [],
        "enable_prime_tower": "1",
        "prime_tower_width": "35",
        "wipe_tower_x": ["15"],
        "wipe_tower_y": ["218"],
        "filament_colour": ["#FFFFFF", "#000000", "#FF0000", "#FFD700", "#00AA00", "#0000FF"],
    }
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, root)
        z.writestr("3D/Objects/object_1.model", f'<model><resources><object id="1" type="model"><mesh><vertices>{_box_verts(60, 60, 20)}</mesh></object></resources></model>')
        z.writestr("3D/Objects/object_2.model", f'<model><resources><object id="3" type="model"><mesh><vertices>{_box_verts(40, 40, 20)}</mesh></object></resources></model>')
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(cfg))

    panel = fill_panel.FillPanel(recent=lambda: path, opener=lambda p: None)
    assert panel.target_printer() == "a1"
    assert "AMS Lite 6/4 slots" in panel._printer_hint.text()
    assert "AMS Lite 6/4 slots" in panel._stage_facts.text()
    assert panel._stage.hud_printer_badge_text() == "Bambu Lab A1 · Single Nozzle · 6/4 AMS Lite"


def test_fill_panel_reveal_and_send_to_bambu_handoff(qapp, box3mf, monkeypatch):  # noqa: F811
    sent = []
    popens = []
    monkeypatch.setattr(fill_panel.sys, "platform", "darwin")
    monkeypatch.setattr(fill_panel.subprocess, "Popen", lambda cmd, **kw: popens.append(cmd))

    panel = fill_panel.FillPanel(recent=lambda: box3mf, opener=lambda p: None, on_send_to_bambu=sent.append)
    assert not panel._send_bambu_btn.isHidden()
    assert panel._send_bambu_btn.isEnabled()
    panel._send_bambu_btn.click()
    assert sent == [box3mf]

    panel._count.setValue(4)
    out = panel.fill()
    panel._reveal_out_btn.click()
    assert popens == [["open", "-R", str(out)]]
    panel._send_bambu_btn.click()
    assert sent[-1] == out
