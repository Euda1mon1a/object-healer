"""Maquette report binding and fail-closed publication. No app, device or network."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import zipfile

import pytest

from object_healer import face_paint, maquette_plate as mp
from test_face_paint import project, PALETTE


def _sample(folder):
    folder.mkdir()
    plate = project(folder / 'Painted.3mf', ["4", "8", "0C", "1C"])
    facts = face_paint.inspect(plate)
    info = dict(output_sha256=facts["sha256"], checked_faces=4, palette=PALETTE[:4],
                machine="Bambu Lab H2C 0.4 nozzle", sent=False, editable=True, reverting_settings=0,
                startup_checked=True, native_md5_matches=True, gui_parity_passed=True,
                live_device_verified=False, material="Bambu PLA Basic @BBL H2C", plate="Textured PEI Plate",
                used_nozzles=[dict(head=h, nozzle_mm=0.4) for h in ("left", "right")], native_warnings=[],
                weight_grams=7.5, prediction_seconds=650)
    (folder / 'report.json').write_text(json.dumps(info))
    return plate, info


def _input(tmp_path):
    path = tmp_path / 'wheel.maquette.zip'
    with zipfile.ZipFile(path, 'x') as z:
        for name in ("manifest.json", "mesh.glb", "face-colors.bin"):
            z.writestr(name, b'fixture')
    return path


@pytest.mark.parametrize("key,value", [
    ("output_sha256", "changed"), ("weight_grams", float("nan")), ("checked_faces", 5),
    ("prediction_seconds", -1), ("sent", True), ("native_md5_matches", False),
    ("palette", PALETTE[:3]), ("palette", PALETTE[3::-1]), ("startup_checked", False),
    ("machine", "A1"), ("reverting_settings", 1), ("gui_parity_passed", False),
    ("plate", "Other"), ("material", "PETG"), ("live_device_verified", True),
    ("native_warnings", None), ("used_nozzles", [dict(head="right", nozzle_mm=0.4)]),
    ("used_nozzles", [dict(head=h, nozzle_mm=0.6) for h in ("left", "right")]),
])
def test_invalid_receipts_are_never_matched(tmp_path, key, value):
    f, info = _sample(tmp_path/"checked")
    facts = face_paint.inspect(f)
    assert mp.receipt(f, facts)["weight_grams"] == 7.5
    info[key] = value
    (f.parent / "report.json").write_text(json.dumps(info))
    with pytest.raises(ValueError):
        mp.receipt(f, facts)


def test_native_warnings_are_visible_in_the_review(tmp_path):
    from object_healer.paint_review import read_plate
    f, info = _sample(tmp_path/"checked")
    info["native_warnings"] = ["Check an overhang", "See the second layer"]
    (f.parent / "report.json").write_text(json.dumps(info))
    note = read_plate(f).note
    assert "2 Studio warning" in note and "Check an overhang" in note


def test_new_project_only_and_no_partial_destination(tmp_path, monkeypatch):
    path = _input(tmp_path)
    dest = tmp_path / "plate"
    def incomplete(work, copy, stage):
        assert copy != path and copy.read_bytes() == path.read_bytes()
        stage.mkdir()
        (stage / 'Painted.3mf').write_bytes(b'partial')
    monkeypatch.setattr(mp, "_run", incomplete)
    with pytest.raises(ValueError, match="Unexpected"):
        mp.prepare(path, dest)
    assert not dest.exists() and not list(tmp_path.glob(".fettle-paint-*"))
    dest.mkdir()
    with pytest.raises(ValueError, match="new folder"):
        mp.prepare(path, dest)
    assert not list(dest.iterdir())


@pytest.mark.parametrize('change', ['source','plate','report','link'])
def test_stale_or_redirected_build_cannot_publish(tmp_path, monkeypatch, change):
    path = _input(tmp_path)
    def changed(work, copy, stage):
        f, info = _sample(stage)
        if change == 'source':
            path.write_bytes(b'new project')
        elif change == 'plate':
            project(f, ['4','8','1C','0C'])
        elif change == 'report':
            (stage/'report.json').write_text('{}')
        else:
            f.rename(work/'other')
            f.symlink_to(work/'other')
    monkeypatch.setattr(mp, "_run", changed)
    with pytest.raises(ValueError):
        mp.prepare(path, tmp_path/'new')
    assert not (tmp_path/'new').exists()


@pytest.mark.skipif(os.uname().sysname != 'Darwin', reason="macOS renamex_np")
def test_folder_publication_is_exclusive_and_preserves_the_input(tmp_path, monkeypatch):
    path = _input(tmp_path)
    original = path.read_bytes()
    dest = tmp_path / "plate"
    def racing(work, copy, stage):
        _sample(stage)
        dest.mkdir()
        (dest / "owner").write_bytes(b"keep")
    monkeypatch.setattr(mp, "_run", racing)
    with pytest.raises(OSError):
        mp.prepare(path, dest)
    assert (dest/"owner").read_bytes() == b"keep" and len(list(dest.iterdir())) == 1
    monkeypatch.setattr(mp, "_run", lambda work, copy, stage: _sample(stage))
    out = mp.prepare(path, tmp_path / 'other')
    assert Path(out['plate']).is_file() and path.read_bytes() == original
    assert out["project_sha256"] == hashlib.sha256(original).hexdigest()
    assert out["sent"] is False and out["live_device_verified"] is False
    saved = json.loads((tmp_path/"other"/"Fettle.json").read_text())
    assert saved["paint"]["complete"] and saved["plate_sha256"] == out["plate_sha256"]


def test_gui_invalidates_the_review_when_the_report_or_plate_changes(tmp_path):
    from PyQt6.QtWidgets import QApplication
    from PyQt6.QtTest import QTest
    from object_healer.paint_review import PaintReview
    app = QApplication.instance() or QApplication([])
    d = PaintReview()
    d.show()
    for i in (0,1):
        path, _ = _sample(tmp_path/str(i))
        d.start(path)
        for _ in range(500):
            if d.worker is None:
                break
            QTest.qWait(10)
        assert d.worker is None and d.open_in.isEnabled()
        assert "Matching Maquette report" in d.summary.text()
        (path if i else path.parent/"report.json").write_bytes(b'changed')
        d._use()
        assert not d.views and d.selected is None and not d.open_in.isEnabled()
        assert "changed" in d.summary.text()
        assert not d.preview.canvas._scene
    d.close()
