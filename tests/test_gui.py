import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
QtWidgets = pytest.importorskip("PyQt6.QtWidgets")

from object_healer import gui  # noqa: E402
from object_healer.blender import BlenderNotFound, HealResult  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def test_without_blender_the_window_says_so(qapp, monkeypatch):
    def missing():
        raise BlenderNotFound("Blender was not found. Install Blender 4.0 or later")
    monkeypatch.setattr(gui, "find_blender", missing)
    win = gui.App()
    assert not win._heal_btn.isEnabled()
    assert "Install Blender" in win._note.text()


def test_rows_and_healing(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    win = gui.App()
    assert win._heal_btn.isEnabled() and not win._note.text()
    good, bad = tmp_path / "a.stl", tmp_path / "b.stl"
    good.write_text("x")
    bad.write_text("x")
    win._add_files([str(good), str(bad), str(good), str(tmp_path / "missing.stl")])
    assert [r.path for r in win._rows] == [str(good), str(bad)]

    def fake_heal(path, *, blender, strip_floaters):
        if path == str(bad):
            return HealResult(False, path, reason="no mesh in the file")
        return HealResult(True, path, path + ".out", 8, 11)

    monkeypatch.setattr(gui, "heal_file", fake_heal)
    worker = gui.HealWorker([str(good), str(bad)], "/bin/blender", False)
    worker.progress.connect(win._on_progress)
    worker.run()  # synchronously, on this thread
    statuses = [(r._status.text(), r._detail.text()) for r in win._rows]
    assert statuses == [("done", "8v  11f"), ("error", "no mesh in the file")]
    win._clear_done()
    assert win._rows == []


def test_app_icon_loads_both_sizes(qapp):
    icon = gui.app_icon()
    assert not icon.isNull()
    sizes = {(s.width(), s.height()) for s in icon.availableSizes()}
    assert {(512, 512), (32, 32)} <= sizes
    assert not icon.pixmap(512, 512).isNull()


def test_3mf_browse_and_visible_refusal(qapp, monkeypatch, tmp_path):
    monkeypatch.setattr(gui, "find_blender", lambda: "/blender")
    project = tmp_path / "painted.3mf"
    project.write_bytes(b"placeholder")
    seen = []
    def browse(*args):
        seen.append(args[-1])
        return [str(project)], ""
    monkeypatch.setattr(gui.QFileDialog, "getOpenFileNames", browse)
    win = gui.App()
    win._browse()
    assert "*.3mf" in seen[0] and "3MF" in win._drop.text()
    reason = "Cannot change painted triangle indices; remove paint before healing this damaged project."
    win._on_progress(str(project), False, "refused", reason)
    assert reason in win._note.text() and not win._note.isHidden()
    assert win._rows[0]._status.text() == "error"


def test_main_window_menus_and_single_3mf_switch(qapp, monkeypatch, tmp_path):
    from test_plate_fill import CFG, ROOT, SETTINGS, SUB
    import json
    import zipfile
    from object_healer import plate_fill as pf

    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()

    menu_titles = [a.text() for a in win.menuBar().actions()]
    assert menu_titles == ["File", "Edit", "View"]

    view_menu = win.menuBar().actions()[2].menu()
    view_actions = {a.text(): a for a in view_menu.actions()}
    view_actions["Prepare for Bambu"].trigger()
    assert win._tabs.currentWidget() is win.bambu_panel
    view_actions["Heal Mesh"].trigger()
    assert win._tabs.currentIndex() == 0

    single_3mf = tmp_path / "single.3mf"
    with zipfile.ZipFile(single_3mf, "w") as z:
        z.writestr(pf.MODEL, ROOT)
        z.writestr("3D/Objects/object_1.model", SUB)
        z.writestr(pf.MSET, SETTINGS)
        z.writestr(pf.PSET, json.dumps(CFG))

    win._add_files([str(single_3mf)])
    assert win._tabs.currentWidget() is win.fill_panel
    assert win.fill_panel._plan is not None
    win.close()


def test_close_event_guards_running_heal_worker(qapp, monkeypatch):
    from PyQt6.QtGui import QCloseEvent
    from object_healer import plate_fill as pf

    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    win = gui.App()

    class _FakeWorker:
        def isRunning(self):
            return True

    win._worker = _FakeWorker()
    ev = QCloseEvent()
    win.closeEvent(ev)
    assert not ev.isAccepted()
    assert "mesh healing finishes" in win._note.text()
    win._worker = None
    win.close()


def test_dead_stdin_relay_removed_and_rotating_logging_configured(tmp_path):
    assert not hasattr(gui, "_StdinOpenRelay")
    assert not hasattr(gui, "_start_stdin_relay")

    before = list(gui.LOG.handlers)
    try:
        log_dir = tmp_path / "logs"
        log_file = gui.configure_logging(log_dir)
        assert log_file == log_dir / "launcher.log"
        # Calling a second time must not duplicate handlers
        count_after_first = len(gui.LOG.handlers)
        assert gui.configure_logging(log_dir) == log_file
        assert len(gui.LOG.handlers) == count_after_first
        gui.LOG.info("fettle-parity-log-check")
        for h in gui.LOG.handlers:
            h.flush()
        assert "fettle-parity-log-check" in log_file.read_text(encoding="utf-8")

        # Unwritable target (blocked by a regular file) fails open cleanly
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("file")
        assert gui.configure_logging(blocker) is None
    finally:
        for h in list(gui.LOG.handlers):
            if h not in before:
                gui.LOG.removeHandler(h)
                h.close()


def test_header_status_pills_and_diagnostics_dialog(qapp, monkeypatch, tmp_path):
    import json
    from object_healer import plate_fill as pf

    monkeypatch.setattr(gui, "find_blender", lambda: "/Applications/Blender.app/Contents/MacOS/Blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    monkeypatch.setattr(
        gui.stomata_workload,
        "probe_status",
        lambda timeout=0.5: {
            "reachable": True,
            "url": "http://127.0.0.1:7423",
            "active_count": 2,
            "detail": "Connected · local (2 active)",
            "host": "local",
            "schema": "fettle.app_workloads.v1",
        },
    )
    receipt = tmp_path / "bundle-receipt.json"
    receipt.write_text(json.dumps({
        "bundle_id": "com.aaronmontgomery.fettle",
        "version": "0.2.0",
        "built_at": "2026-12-08T00:00:00Z",
        "source_commit": "abcdef1234567890",
        "source_dirty": False,
        "python_version": "3.12.13",
        "macho_count": 42,
        "external_links_audited": True,
    }))
    monkeypatch.setenv("FETTLE_BUNDLE_RECEIPT", str(receipt))

    win = gui.App(probe_stomata=False, log_file=tmp_path / "launcher.log")
    assert win._diag_action.shortcut().toString() == "Ctrl+,"
    win.refresh_status()
    assert win._pill_stomata.property("class") == "pillOk"
    assert win._pill_stomata.text() == "● Stomata (2)"
    assert win._pill_blender.property("class") == "pillOk"

    opened_urls = []
    monkeypatch.setattr(gui.QDesktopServices, "openUrl", lambda u: opened_urls.append(u.toLocalFile()) or True)

    dlg = gui.DiagnosticsDialog(win)
    assert "0.2.0" in dlg._fields["version"].text()
    assert "abcdef1234" in dlg._fields["version"].text()
    assert "42 Mach-Os" in dlg._fields["bundle"].text()
    assert "0 external dylibs audited" in dlg._fields["bundle"].text()
    assert "Connected · local (2 active)" in dlg._fields["stomata"].text()
    assert "/Applications/Blender.app" in dlg._fields["blender"].text()
    dlg.open_logs_btn.click()
    assert opened_urls == [str(tmp_path)]

    # Verify offline Stomata state falls back to muted pill
    monkeypatch.setattr(
        gui.stomata_workload,
        "probe_status",
        lambda timeout=0.5: {
            "reachable": False, "url": "http://127.0.0.1:7423", "active_count": 0,
            "detail": "Unavailable", "host": "", "schema": "",
        },
    )
    win.refresh_status()
    assert win._pill_stomata.property("class") == "pillMuted"
    assert win._pill_stomata.text() == "● Stomata"
    dlg.close()
    win.close()


def test_heal_outbound_handoffs_and_conditional_apps(qapp, monkeypatch, tmp_path):
    from object_healer import plate_fill as pf

    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)

    kerf_dir = tmp_path / "Kerf.app"
    kerf_dir.mkdir()
    bambu_dir = tmp_path / "BambuStudio.app"
    bambu_dir.mkdir()
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "bambu", ("Bambu Studio", bambu_dir))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "kerf", ("Kerf", kerf_dir))
    monkeypatch.setitem(gui.MAKER_SUITE_APPS, "splinter", ("Splinter", tmp_path / "MissingSplinter.app"))

    win = gui.App(probe_stomata=False)
    assert not win._handoff_kerf_btn.isHidden()
    assert win._handoff_splinter_btn.isHidden()
    assert not win._handoff_fill_btn.isEnabled()

    raw_stl = tmp_path / "scan.stl"
    raw_stl.write_text("solid s\nendsolid s\n")
    healed_stl = tmp_path / "scan_healed.stl"
    healed_stl.write_text("solid s\nendsolid s\n")
    win._add_files([str(raw_stl)])
    win._on_progress(str(raw_stl), True, "12v  20f", "ok", str(healed_stl))

    assert "scan_healed.stl (healed output)" in win._handoff_label.text()
    assert win._handoff_fill_btn.isEnabled()
    assert not win._handoff_bambu_btn.isEnabled()  # STL cannot go to Prepare for Bambu
    assert win._handoff_studio_btn.isEnabled()
    assert win._handoff_kerf_btn.isEnabled()

    revealed, launched, loaded_fill, loaded_bambu = [], [], [], []
    monkeypatch.setattr(gui, "reveal_in_finder", lambda p: revealed.append(p) or True)
    monkeypatch.setattr(gui, "open_in_app", lambda app, p: launched.append((app, p)) or True)
    monkeypatch.setattr(win.fill_panel, "load", lambda p, chosen=False: loaded_fill.append(p))
    monkeypatch.setattr(win.bambu_panel, "load", lambda p: loaded_bambu.append(p))

    win._handoff_reveal_btn.click()
    assert revealed == [healed_stl]
    win._handoff_kerf_btn.click()
    assert launched == [(kerf_dir, healed_stl)]
    win._handoff_fill_btn.click()
    assert loaded_fill == [healed_stl]
    assert win._tabs.currentWidget() is win.fill_panel

    # Verify .3mf output enables Prepare for Bambu handoff too
    healed_3mf = tmp_path / "part_healed.3mf"
    healed_3mf.write_bytes(b"zip")
    src_3mf = tmp_path / "part.3mf"
    src_3mf.write_bytes(b"zip")
    win._add_files([str(src_3mf)])
    win._on_progress(str(src_3mf), True, "12v  20f", "ok", str(healed_3mf))
    assert win._handoff_bambu_btn.isEnabled()
    win._handoff_bambu_btn.click()
    assert loaded_bambu == [healed_3mf]
    assert win._tabs.currentWidget() is win.bambu_panel
    win.close()


def _make_bambu_box_3mf(path, *, name="box"):
    import json
    import zipfile
    from object_healer import plate_fill as pf
    from test_plate_fill import CFG, ROOT, SETTINGS, SUB

    mset = SETTINGS.replace('value="box"', f'value="{name}"')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(pf.MODEL, ROOT)
        z.writestr("3D/Objects/object_1.model", SUB)
        z.writestr(pf.MSET, mset)
        z.writestr(pf.PSET, json.dumps(CFG))
    return path


def _wait_bambu_idle(panel, qapp):
    import time

    until = time.monotonic() + 8.0
    while panel.worker is not None:
        qapp.processEvents()
        assert time.monotonic() < until
        time.sleep(0.005)


def test_cross_tab_continuity_carries_files_and_preserves_prepare_edits(qapp, monkeypatch, tmp_path):
    from object_healer import bambu_panel, plate_fill as pf, repair_report

    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    monkeypatch.setattr(
        bambu_panel.bambu_checks,
        "audit_project",
        lambda *a, **kw: {"gui_parity_passed": True, "errors": [], "reverts": []},
    )
    published_reports = []
    monkeypatch.setattr(repair_report, "select", lambda payload: published_reports.append(dict(payload)))

    win = gui.App(probe_stomata=False)
    proj_a = _make_bambu_box_3mf(tmp_path / "proj_a.3mf", name="proj_a")
    proj_a_healed = _make_bambu_box_3mf(tmp_path / "proj_a_healed.3mf", name="proj_a_healed")
    proj_a_filled = _make_bambu_box_3mf(tmp_path / "proj_a_filled.3mf", name="proj_a_filled")

    # 1. Load .3mf in Heal mesh -> switching to Fill plate and Prepare carries it automatically
    win._add_files([str(proj_a)], switch_to_fill=False)
    assert win._tabs.currentIndex() == 0
    win._tabs.setCurrentWidget(win.fill_panel)
    assert win.fill_panel.active_file() == proj_a
    assert published_reports[-1] == {"phase": "otherTab"}

    win._tabs.setCurrentWidget(win.bambu_panel)
    _wait_bambu_idle(win.bambu_panel, qapp)
    assert win.bambu_panel.source == proj_a
    assert published_reports[-1] == {"phase": "otherTab"}

    # 2. Edit overrides in Prepare -> peek at Fill plate -> return to Prepare preserves ALL edits (no reload!)
    win.bambu_panel.process_edits.setPlainText("sparse_infill_pattern=gyroid\nwall_loops=3")
    win.bambu_panel.plate.setValue(2)
    bambu_loads = []
    orig_bambu_load = win.bambu_panel.load
    monkeypatch.setattr(
        win.bambu_panel,
        "load",
        lambda p, **kw: (bambu_loads.append(p), orig_bambu_load(p, **kw))[1],
    )
    win._tabs.setCurrentWidget(win.fill_panel)
    assert win.fill_panel.active_file() == proj_a
    win._tabs.setCurrentWidget(win.bambu_panel)
    assert bambu_loads == []
    assert "sparse_infill_pattern=gyroid" in win.bambu_panel.process_edits.toPlainText()
    assert win.bambu_panel.plate.value() == 2

    # 3. Producing a new output in Fill plate carries that new output into Prepare
    win._tabs.setCurrentWidget(win.fill_panel)
    win.fill_panel._last_output = proj_a_filled
    win.fill_panel._emit_ui_focus()
    win._tabs.setCurrentWidget(win.bambu_panel)
    _wait_bambu_idle(win.bambu_panel, qapp)
    assert bambu_loads == [proj_a_filled]
    assert win.bambu_panel.source == proj_a_filled

    # 4. Producing a healed .3mf in Heal mesh carries the healed output across to Fill and Prepare
    win._tabs.setCurrentIndex(0)
    win._on_progress(str(proj_a), True, "8v  12f", "ok", str(proj_a_healed), {"phase": "validated"})
    win._tabs.setCurrentWidget(win.fill_panel)
    assert win.fill_panel.active_file() == proj_a_healed
    win._tabs.setCurrentWidget(win.bambu_panel)
    _wait_bambu_idle(win.bambu_panel, qapp)
    assert win.bambu_panel.source == proj_a_healed
    win.close()


def test_cross_tab_continuity_stl_guard_busy_worker_and_siri_empty_heal(qapp, monkeypatch, tmp_path):
    from object_healer import bambu_panel, plate_fill as pf, repair_report

    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    monkeypatch.setattr(
        bambu_panel.bambu_checks,
        "audit_project",
        lambda *a, **kw: {"gui_parity_passed": True, "errors": [], "reverts": []},
    )
    published_reports = []
    monkeypatch.setattr(repair_report, "select", lambda payload: published_reports.append(dict(payload)))

    win = gui.App(probe_stomata=False)
    proj_a = _make_bambu_box_3mf(tmp_path / "existing.3mf", name="existing")
    proj_b = _make_bambu_box_3mf(tmp_path / "newer.3mf", name="newer")
    stl_file = tmp_path / "mesh.stl"
    stl_file.write_text("solid s\nendsolid s\n")

    # Load proj_a in Prepare -> return to empty Heal mesh: Siri stays empty (no auto-queuing into _rows!)
    win._tabs.setCurrentWidget(win.bambu_panel)
    win.bambu_panel.load(proj_a)
    _wait_bambu_idle(win.bambu_panel, qapp)
    win._tabs.setCurrentIndex(0)
    assert win._rows == []
    assert published_reports[-1] == {"phase": "empty"}
    assert win.heal_preview.canvas._status_badge == ("FROM PREPARE", "#a2a5aa")

    # Switch to Fill plate (loads proj_a), then return to empty Heal mesh -> prefers FROM FILL PLATE
    win._tabs.setCurrentWidget(win.fill_panel)
    assert win.fill_panel.active_file() == proj_a
    win.fill_panel.load(proj_b, chosen=True)
    win._tabs.setCurrentIndex(0)
    assert win._rows == []
    assert win._previewed_path == proj_b
    assert win.heal_preview.canvas._status_badge == ("FROM FILL PLATE", "#a2a5aa")

    # Non-.3mf (.stl) in Heal mesh -> switching to Prepare safely ignores it without clobbering proj_a
    win._add_files([str(stl_file)], switch_to_fill=False)
    win._tabs.setCurrentWidget(win.bambu_panel)
    assert win.bambu_panel.source == proj_a

    # Busy worker guard on bambu_panel: tab switch does not interrupt an in-flight worker
    win._tabs.setCurrentIndex(0)
    win._add_files([str(proj_b)], switch_to_fill=False)
    sentinel_worker = object()
    win.bambu_panel.worker = sentinel_worker
    loads = []
    monkeypatch.setattr(win.bambu_panel, "load", loads.append)
    win._tabs.setCurrentWidget(win.bambu_panel)
    assert loads == []
    assert win.bambu_panel.worker is sentinel_worker
    win.bambu_panel.worker = None
    win.close()


def test_heal_tab_repairs_a_file_again_after_a_new_save_or_a_failure(qapp, monkeypatch, tmp_path):
    """A row that had finished ignored Heal & Fix, even after the file was saved again."""
    from object_healer import plate_fill as pf
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(tmp_path / "ui-focus.json"))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    part = tmp_path / "part.stl"
    part.write_text("version one")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: part)
    results, healed = ["open edges remain"], []

    def fake_heal(path, *, blender, strip_floaters):
        healed.append((Path(path).read_text(), strip_floaters))
        if results:
            return HealResult(False, path, reason=results.pop())
        out = tmp_path / f"part_healed_{len(healed)}.stl"
        out.write_text("healed")
        return HealResult(True, path, str(out), 8, 12)

    monkeypatch.setattr(gui, "heal_file", fake_heal)
    monkeypatch.setattr(gui.HealWorker, "start", gui.HealWorker.run)  # on this thread
    win = gui.App(probe_stomata=False)
    win._header_latest()
    row = win._rows[0]
    badge = lambda: win.heal_preview.canvas._status_badge[0]

    win._heal_all()
    assert row._status.text() == "error" and "open edges remain" in win._note.text()
    win._heal_all()  # the failed file is tried again and its old message goes away
    assert row._status.text() == "done" and win._note.isHidden()
    first_output = row.output

    win._heal_all()  # nothing changed: no second copy, and the window says why
    assert len(healed) == 2 and "already healed" in win._note.text() and not win._note.isHidden()

    part.write_text("version two, saved from Bambu Studio")
    win._select_row(row)
    assert "SOURCE CHANGED" in badge()
    win._reload_active()  # same path, newer file
    assert len(win._rows) == 1 and row._status.text() == "queued" and row.output == ""
    assert win._note.isHidden(), "'already healed' no longer applies"
    assert win._active_heal_target() == part and row.repair_report == {"phase": "queued"}
    win._heal_all()
    assert healed[-1][0].startswith("version two") and row.output != first_output
    assert badge() == "CERTIFIED MANIFOLD"

    win._strip.setChecked(True)  # a different option is a new request
    win._heal_all()
    assert len(healed) == 4 and healed[-1][1] is True

    part.write_text("version three")
    win._header_latest()  # Latest from Bambu
    assert row._status.text() == "queued"
    win._heal_all()
    part.write_text("version four, dropped again")
    win._add_files([str(part)], switch_to_fill=False)
    assert row._status.text() == "queued"
    win._heal_all()
    part.unlink()  # a missing source must not read as "has not changed"
    win._heal_all()
    assert "no longer where it was" in win._note.text() and row._status.text() == "done"
    win.close()


def test_heal_tab_offers_paint_by_position_after_an_exact_refusal(qapp, monkeypatch, tmp_path):
    """The engine option existed only as `fettle heal --reproject-paint`; the window dead-ended."""
    pytest.importorskip("numpy")
    from object_healer import plate_fill as pf, three_mf
    from test_paint_transfer import _box_mesh, _make_3mf, _read_paint_colors
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(tmp_path / "ui-focus.json"))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(pf, "recent_project", lambda conf=None: None)
    verts, tris = _box_mesh(0, 10, 0, 10, 0, 2)
    paint = ['paint_color="8"'] * 2 + ['paint_color="04443"'] + [""] * (len(tris) - 4)
    src = _make_3mf(tmp_path / "brushed.3mf", verts, tris[:-1], paint)
    options = []

    def heal_with_closed_box(path, *, blender, strip_floaters, reproject_paint=False, **kw):
        options.append(reproject_paint)
        out = tmp_path / "brushed_healed.3mf"
        try:
            done = three_mf.repair(path, str(out), lambda payload, label: {"vertices": verts, "triangles": tris},
                                   triangle_provenance=True, reproject_paint=reproject_paint)
        except three_mf.Refused as e:
            return HealResult(False, path, reason=str(e))
        return HealResult(True, path, str(out), done.vertices, done.faces, notes=done.notes)

    monkeypatch.setattr(gui, "heal_file", heal_with_closed_box)
    monkeypatch.setattr(gui.HealWorker, "start", gui.HealWorker.run)  # on this thread
    win = gui.App(probe_stomata=False)
    assert win._paint_by_position.isEnabled() and not win._paint_by_position.isChecked()

    win._add_files([str(src)], switch_to_fill=False)
    win._heal_all()
    row = win._rows[0]
    assert row._status.text() == "error" and not (tmp_path / "brushed_healed.3mf").exists()
    assert "paint subdivision" in win._note.text() and gui.PAINT_BY_POSITION in win._note.text()

    win._paint_by_position.setChecked(True)
    win._heal_all()
    assert options == [False, True] and row._status.text() == "done"
    assert _read_paint_colors(row.output)[:2] == ["8", "8"]
    assert "placed by position" in win._note.text() and not win._note.isHidden()

    # A refusal that has nothing to do with paint does not suggest the option.
    win._paint_by_position.setChecked(False)
    win._on_progress(str(src), False, "failed", "self-intersections remain")
    assert gui.PAINT_BY_POSITION not in win._note.text()
    win.close()


def test_heal_tab_keeps_an_earlier_failure_visible_after_a_later_file(qapp, monkeypatch, tmp_path):
    """A paint caution from the next file used to replace the failure message above the list."""
    monkeypatch.setenv("FETTLE_UI_FOCUS_PATH", str(tmp_path / "ui-focus.json"))
    monkeypatch.setattr(gui, "find_blender", lambda: "/bin/blender")
    monkeypatch.setattr(gui.HealWorker, "start", gui.HealWorker.run)  # on this thread
    names = ["broken.3mf", "painted.3mf", "torn.3mf", "holed.3mf"]
    for name in names:
        (tmp_path / name).write_bytes(b"placeholder")

    def fake_heal(path, **options):
        if "painted" not in path:
            return HealResult(False, path, reason="open edges remain")
        out = tmp_path / "painted_healed.3mf"
        out.write_bytes(b"healed")
        return HealResult(True, path, str(out), 8, 12, notes=[gui.PAINT_BY_POSITION_NOTE])

    monkeypatch.setattr(gui, "heal_file", fake_heal)
    win = gui.App(probe_stomata=False)
    win._add_files([str(tmp_path / name) for name in names[:2]], switch_to_fill=False)
    win._heal_all()
    lines = win._note.text().splitlines()
    assert lines[0].startswith("broken.3mf: open edges remain") and "placed by position" in lines[1]
    assert gui.theme.BAD in win._note.styleSheet()

    win._add_files([str(tmp_path / name) for name in names[2:]], switch_to_fill=False)
    win._heal_all()  # only the new files are queued; both fail and both are named
    assert "torn.3mf" in win._note.text() and "holed.3mf" in win._note.text()
    (tmp_path / "painted.3mf").write_bytes(b"saved again")
    win._add_files([str(tmp_path / "painted.3mf")], switch_to_fill=False)
    assert "torn.3mf" in win._note.text(), "requeuing one file keeps the other failures on screen"
    win.close()
