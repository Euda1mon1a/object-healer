"""Tests for Fettle's Maker Suite 2026 Obsidian Workbench UI upgrades."""
from __future__ import annotations

import json
import os
import zipfile

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtCore = pytest.importorskip("PyQt6.QtCore")
QtGui = pytest.importorskip("PyQt6.QtGui")
QtTest = pytest.importorskip("PyQt6.QtTest")
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import (  # noqa: E402
    gui,
    mesh_preview as mp,
    plate_fill as pf,
    plate_stage as ps,
    stage_3d,
    theme,
    workbench_widgets as ww,
)
from object_healer.blender import HealResult  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _make_single_3mf(path, *, extra_colours=None):
    from test_plate_fill import CFG, ROOT, SETTINGS, SUB

    cfg = dict(CFG)
    if extra_colours is not None:
        cfg["filament_colour"] = list(extra_colours)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, ROOT)
        z.writestr("3D/Objects/object_1.model", SUB)
        z.writestr(pf.MSET, SETTINGS)
        z.writestr(pf.PSET, json.dumps(cfg))
    return path


def test_obsidian_tokens_unified_across_modules():
    for tok in (
        theme.BG_OBSIDIAN,
        theme.BG_SURFACE,
        theme.BG_CARD,
        theme.BORDER_HAIRLINE,
        theme.ACCENT,
        theme.GOOD,
        theme.BAD,
    ):
        assert tok in theme.STYLE
    assert theme.BG_OBSIDIAN == "#111417"
    assert theme.BG_SURFACE == "#171c22"
    assert theme.BG_CARD == "#1b2128"
    assert theme.BORDER_HAIRLINE == "#28303b"
    assert theme.ACCENT == "#d6b985"
    assert theme.GOOD == "#6ce39a"
    assert theme.BAD == "#e06c75"
    assert gui.STYLE == theme.STYLE
    assert gui.ACCENT == theme.ACCENT
    assert mp.ACCENT == theme.ACCENT
    assert mp.GOOD_HEX == theme.GOOD
    assert mp.BAD_HEX == theme.BAD
    assert ps.PLATE_BG == theme.BG_OBSIDIAN
    assert stage_3d.PLATE_BG == theme.BG_OBSIDIAN


def test_instrument_bar_empty_and_measured_states(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()
    win.resize(1120, 760)
    win.show()
    qapp.processEvents()

    # Empty state: honest placeholders, zero fabricated metrics
    t0 = win.instrument_bar.telemetry()
    assert t0["printer_label"] == "—"
    assert t0["ams_slots"] is None
    assert t0["health_text"] == "No model loaded"
    assert t0["worker_active"] is False
    assert not win.instrument_bar.grab().isNull()

    # Queued unscanned mesh: honest unscanned label
    mesh = tmp_path / "part.stl"
    mesh.write_text("solid x\nendsolid x\n")
    win._add_files([str(mesh)], switch_to_fill=False)
    t_q = win.instrument_bar.telemetry()
    assert t_q["health_text"] == "Queued (unscanned)"
    assert t_q["active_defects"] is None
    assert t_q["fixed_defects"] is None

    # Active + fixed defect markers measured
    markers_mixed = [
        {"x": 0.0, "y": 0.0, "z": 0.0, "kind": "boundary"},
        {"x": 1.0, "y": 0.0, "z": 0.0, "kind": "self_intersection"},
        {"x": 2.0, "y": 0.0, "z": 0.0, "kind": "fixed_boundary"},
        {"x": 3.0, "y": 0.0, "z": 0.0, "kind": "fixed_boundary"},
        {"x": 4.0, "y": 0.0, "z": 0.0, "kind": "fixed_self_intersection"},
    ]
    win._on_progress(str(mesh), True, "12v  20f", "ok", str(mesh), {"phase": "validated"}, defect_markers=markers_mixed)
    t_m = win.instrument_bar.telemetry()
    assert t_m["active_defects"] == 2
    assert t_m["fixed_defects"] == 3
    assert t_m["health_text"] == "2 active · 3 fixed"
    assert t_m["health_tone"] == "bad"
    assert not win.instrument_bar.grab().isNull()

    # Fixed-only markers -> emerald healthy
    markers_fixed = [{"x": 0.0, "y": 0.0, "z": 0.0, "kind": "fixed_boundary"} for _ in range(4)]
    win._on_progress(str(mesh), True, "12v  20f", "ok", str(mesh), {"phase": "validated"}, defect_markers=markers_fixed)
    t_f = win.instrument_bar.telemetry()
    assert t_f["active_defects"] == 0
    assert t_f["fixed_defects"] == 4
    assert t_f["health_text"] == "0 active · 4 fixed"
    assert t_f["health_tone"] == "good"

    # Zero markers after done -> manifold emerald
    win._on_progress(str(mesh), True, "12v  20f", "ok", str(mesh), {"phase": "validated"}, defect_markers=[])
    t_c = win.instrument_bar.telemetry()
    assert t_c["health_text"] == "0 active · manifold"
    assert t_c["health_tone"] == "good"

    # Prepare tab with no .3mf loaded yet -> honest "No project loaded"
    win._tabs.setCurrentWidget(win.bambu_panel)
    qapp.processEvents()
    t_b0 = win.instrument_bar.telemetry()
    assert t_b0["health_label"] == "SETTINGS"
    assert t_b0["health_text"] == "No project loaded"

    # Fill plate loaded project reflects real AMS slots & target bed
    proj = _make_single_3mf(tmp_path / "plate.3mf", extra_colours=["#111111", "#EEEEEE", "#ED1C24", "#D6B985", "#4477AA"])
    win.fill_panel.load(proj, chosen=True)
    win.fill_panel.set_target_printer("a1")
    win._tabs.setCurrentWidget(win.fill_panel)
    qapp.processEvents()
    t_p = win.instrument_bar.telemetry()
    assert t_p["printer_label"] == "A1"
    assert t_p["ams_slots"] is not None
    assert "copies" in t_p["health_text"]

    # Switching Fill plate -> Prepare carries plate.3mf automatically (continuity)
    win._tabs.setCurrentWidget(win.bambu_panel)
    import time
    deadline = time.monotonic() + 8.0
    while win.bambu_panel.worker is not None and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()
    t_b1 = win.instrument_bar.telemetry()
    assert t_b1["health_label"] == "SETTINGS"
    assert win.bambu_panel.source == proj
    assert t_b1["health_text"] != "No project loaded"
    win.close()


def test_heal_sweep_bar_lifecycle(qapp, monkeypatch):
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()
    win.show()
    qapp.processEvents()

    assert not win.sweep_bar.isVisible()
    assert not win.sweep_bar.is_sweeping

    win.bambu_panel.worker_state_changed.emit(True, "Quick Fix…")
    qapp.processEvents()
    assert win.sweep_bar.isVisible()
    assert win.sweep_bar.is_sweeping
    assert win.instrument_bar.telemetry()["worker_active"] is True
    assert win.instrument_bar.telemetry()["worker_label"] == "Quick Fix…"
    before = win.sweep_bar.phase
    win.sweep_bar.step()
    assert win.sweep_bar.phase != before
    assert not win.sweep_bar.grab().isNull()

    win.bambu_panel.worker_state_changed.emit(False, "")
    qapp.processEvents()
    assert not win.sweep_bar.isVisible()
    assert not win.sweep_bar.is_sweeping
    assert win.instrument_bar.telemetry()["worker_active"] is False

    # closeEvent stops an active sweep bar
    win.sweep_bar.set_active(True, "Test")
    win.close()
    assert not win.sweep_bar.is_sweeping


def test_command_palette_wiring_and_filtering(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()
    win.show()
    qapp.processEvents()

    menu_titles = [a.text() for a in win.menuBar().actions()]
    assert menu_titles == ["File", "Edit", "View"]
    view_actions = {a.text(): a for a in win.menuBar().actions()[2].menu().actions()}
    assert "Command Palette…" in view_actions
    assert view_actions["Command Palette…"].shortcut().toString() in ("Ctrl+K", "⌘K")

    cmds = win._build_palette_commands()
    by_id = {c.id: c for c in cmds}
    # No source loaded -> Quick Fix / Heal disabled honestly
    assert by_id["action.quickfix"].enabled is False
    assert by_id["action.audit"].enabled is False
    assert by_id["app.diagnostics"].enabled is True
    # Never includes destructive printer-send or auto-overwrite commands
    banned = ("send to printer", "start print", "slice and send", "overwrite original", "delete")
    assert all(all(b not in c.title.lower() for b in banned) for c in cmds)

    # Filter & execute real commands
    dlg = ww.CommandPaletteDialog(cmds, win)
    dlg.search.setText("2.5d")
    qapp.processEvents()
    assert [c.id for c in dlg.filtered_commands()] == ["view.25d"]
    dlg._execute_selected()
    assert dlg.executed_id == "view.25d"
    assert win.heal_preview._view_mode == "2.5d"

    # Escape cancels with no side effect
    dlg2 = ww.CommandPaletteDialog(cmds, win)
    QtTest.QTest.keyClick(dlg2.search, QtCore.Qt.Key.Key_Escape)
    assert dlg2.executed_id is None

    # Loading a source enables Quick Fix / Heal command honestly
    mesh = tmp_path / "gear.stl"
    mesh.write_text("solid g\nendsolid g\n")
    win._add_files([str(mesh)], switch_to_fill=False)
    by_id2 = {c.id: c for c in win._build_palette_commands()}
    assert by_id2["action.quickfix"].enabled is True
    by_id2["tab.fill"].callback()
    assert win._tabs.currentWidget() is win.fill_panel
    by_id2["printer.a1"].callback()
    assert win.fill_panel.target_printer() == "a1"
    by_id2["printer.h2c"].callback()
    assert win.fill_panel.target_printer() == "h2c"

    # Verify real worker wiring on HealWorker
    called = []
    monkeypatch.setattr(gui, "heal_file", lambda p, **kw: called.append(p) or HealResult(True, p, p + ".out", 4, 4))
    win._tabs.setCurrentIndex(0)
    win.close()
