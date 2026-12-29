"""Selected Fettle repair to native reply, without opening a window or invoking Siri."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from object_healer import repair_report
from object_healer.blender import HealResult

ROOT = Path(__file__).resolve().parents[1]
CHECKED = dict(saved_and_reloaded=True, closed_manifold=True, consistent_winding=True, positive_volume=True,
               degenerate_faces=0, duplicate_faces=0, self_intersections=0)


def test_3mf_requires_every_saved_resource_to_pass(tmp_path):
    out = tmp_path / "part.3mf"
    out.write_bytes(b"fixture")
    result = HealResult(True, "private", str(out), 6, 8, validation={"resources": [CHECKED, CHECKED]})
    report = repair_report.completed(result)
    assert report["phase"] == "validated" and report["resources"] == 2
    for bad in ([], [CHECKED, {}], [dict(CHECKED, saved_and_reloaded=False)],
                [dict(CHECKED, self_intersections=1)], [dict(CHECKED, positive_volume=False)]):
        result.validation = {"resources": bad}
        assert repair_report.completed(result) == {"phase": "unverified"}
    result.validation = CHECKED
    assert repair_report.completed(result) == {"phase": "unverified"}


def test_only_checked_geometry_and_regular_output_can_supply_counts(tmp_path):
    out = tmp_path / "part.obj"
    result = HealResult(True, "private", str(out), 6, 8, validation=CHECKED, notes=["untrusted note"])
    assert repair_report.completed(result) == {"phase": "changed"}
    out.write_bytes(b"mesh")
    assert "untrusted" not in json.dumps(repair_report.completed(result))
    link = tmp_path / "link.obj"
    link.symlink_to(out)
    result.output = str(link)
    assert repair_report.completed(result) == {"phase": "changed"}
    result.output = str(out)
    result.faces = None
    assert repair_report.completed(result) == {"phase": "unverified"}


@pytest.fixture
def native(tmp_path, monkeypatch):
    if sys.platform != "darwin":
        pytest.skip("The Swift receiver requires macOS")
    shim = tmp_path / "Inspect.swift"
    shim.write_text('''import Darwin
@_cdecl("InspectRepair")
public func inspect(_ buffer: UnsafeMutablePointer<CChar>, _ count: Int) {
    _ = SelectedRepair.shared.answer.withCString { strlcpy(buffer, $0, count) }
}
''')
    library = tmp_path / "Inspect.dylib"
    subprocess.run(["xcrun", "swiftc", "-parse-as-library", "-emit-library",
                    ROOT / "macos/RepairReport.swift", shim, "-o", library], check=True, timeout=90)
    native = ctypes.CDLL(str(library))
    native.FettleSetRepairReport.argtypes = [ctypes.c_char_p]
    native.FettleSetRepairReport.restype = None
    native.InspectRepair.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    native.InspectRepair.restype = None
    monkeypatch.setattr(repair_report, "_publish", native.FettleSetRepairReport)

    def read():
        buffer = ctypes.create_string_buffer(1024)
        native.InspectRepair(buffer, len(buffer))
        return buffer.value.decode("utf-8")

    return read


def test_native_reply_rechecks_file_and_drops_prior_selection(tmp_path, native):
    output = tmp_path / "confidential.stl"
    output.write_bytes(b"surface one")
    result = HealResult(True, "private", str(output), 8, 12, validation=CHECKED)
    repair_report.select(repair_report.completed(result))
    assert "8 vertices and 12 faces" in native() and "confidential" not in native()
    replacement = tmp_path / "replacement.stl"
    replacement.write_bytes(b"surface two")
    os.replace(replacement, output)
    assert "changed" in native() and "vertices" not in native()
    repair_report.select({"phase": "failed", "detail": "private"})
    assert "failed" in native() and "private" not in native()
    repair_report.select({"phase": "unexpected"})
    assert "Select a file" in native()


def test_actual_offscreen_worker_and_selection_changes(tmp_path, monkeypatch, blender, broken_cube, native):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication
    from object_healer import gui

    application = QApplication.instance() or QApplication([])
    assert application
    window = gui.App(probe_stomata=False)
    window._add_files([str(broken_cube)])
    assert "waiting" in native()
    record = window._rows[0]
    original = broken_cube.read_bytes()
    worker = gui.HealWorker([str(broken_cube)], blender, False)
    worker.progress.connect(window._on_progress)
    worker.run()
    assert "passed" in native() and "vertices" in native() and "broken" not in native()
    assert broken_cube.read_bytes() == original
    window._tabs.setCurrentIndex(1)
    assert "Switch to Heal" in native()
    window._tabs.setCurrentIndex(0)
    assert "passed" in native()
    other = tmp_path / "second.stl"
    other.write_bytes(b"unverified")
    window._add_files([str(other)])
    assert "waiting" in native() and "passed" not in native()
    window._on_progress(str(other), False, "failure", "secret")
    assert "failed" in native() and "secret" not in native()
    window._select_row(record)
    assert "passed" in native()
    Path(record.output).unlink()
    assert "changed" in native()
    window._clear_done()
    assert "Select a file" in native()
    window.close()
