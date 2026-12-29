"""The small set: the table and server, one happy path per tool, and nothing left at a refused
or failed `output`. Every input is synthetic and lives under tmp_path."""
import json
import os
import struct
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pytest

from object_healer import assemble, blender as repair, local_model, shared_attention as sa
from object_healer import cli, local_tools as lt, small_set as s, stomata_workload
from object_healer.bambu_profiles import DEFAULT_SYSTEM_DIR

from test_mcp_and_local_model import _make_sample_3mf  # noqa: E402

CUBE = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0), (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10)]
FACES = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3)]
needs_presets = pytest.mark.skipif(not (DEFAULT_SYSTEM_DIR / "machine").is_dir(),
                                   reason="Bambu Studio system profiles not installed")


def cube_stl(path: Path) -> Path:
    body = b"".join(struct.pack("<12fH", 0, 0, 0, *CUBE[a], *CUBE[b], *CUBE[c], 0) for a, b, c in FACES)
    path.write_bytes(b"synthetic cube".ljust(80, b" ") + struct.pack("<I", len(FACES)) + body)
    return path


def dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


@pytest.fixture
def focus(tmp_path, monkeypatch):
    """A private focus file. Returns a function that publishes a focus as a given process."""
    target = tmp_path / "focus" / "ui-focus.json"
    target.parent.mkdir()
    monkeypatch.setenv(sa.FOCUS_ENV_VAR, str(target))

    def publish(selected: Path, pid: int) -> None:
        target.write_text(json.dumps({
            "schema": sa.FOCUS_SCHEMA, "present": True, "revision": 7, "pid": pid,
            "updated_at": "2026-01-01T00:00:00Z", "active_tab": "heal",
            "selected_path": str(selected), "output_path": None, "target_printer": "a1",
            "status": "x" * 900, "revert_count": 2, "defect_count": 0, "view_mode": "3d",
        }))
    return publish


def refused(call, *words):
    with pytest.raises(s.ToolError) as caught:
        call()
    line = str(caught.value)
    assert "\n" not in line and len(line) <= s.MAX_ERROR_CHARS, line
    for word in words:
        assert word in line, line
    return line


def test_inspect_measures_a_mesh_in_the_shape_clients_pin(tmp_path):
    part = cube_stl(tmp_path / "cube.stl")
    doc = s.inspect(str(part))
    assert doc["ok"] is True and doc["format"] == "stl"
    assert doc["path"] == str(part.resolve()) and doc["size_bytes"] == part.stat().st_size
    assert doc["geometry"]["faces"] == 12 and doc["geometry"]["vertices"] >= 3
    assert doc["geometry"]["size_mm"] == [10.0, 10.0, 10.0]


def test_inspect_reads_a_project_and_bounds_its_lists(tmp_path):
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    doc = s.inspect(str(project), 1)
    assert doc["printer"] == "Bambu Lab A1 0.4 nozzle" and doc["printer_kind"] == "a1"
    assert doc["filaments_total"] == 1 and doc["geometry"]["faces"] == 12
    assert len(doc["bambu_audit"]["reverts"]) <= s.LIST_LIMIT
    assert len(json.dumps(doc, separators=(",", ":")).encode()) < 16 * 1024


def test_inspect_refuses_what_it_cannot_read(tmp_path):
    notes = tmp_path / "notes.txt"
    notes.write_text("not a mesh")
    refused(lambda: s.inspect(str(notes)), '".txt"', ".3mf, .stl, .obj, .ply, .glb, .gltf")
    refused(lambda: s.inspect(str(tmp_path / "absent.stl")), "No file at", ".stl")
    refused(lambda: s.inspect("cube.stl"), "path must be an absolute path")
    cube = cube_stl(tmp_path / "cube.stl")
    refused(lambda: s.inspect(str(cube), 0), "plate must be a whole number from 1 to 64")
    broken = tmp_path / "broken.3mf"
    broken.write_bytes(b"this is not a zip archive")
    refused(lambda: s.inspect(str(broken)), "broken.3mf")


def test_focused_means_a_window_that_is_still_open(tmp_path, focus):
    part = cube_stl(tmp_path / "cube.stl")
    refused(lambda: s.inspect("focused"), "Nothing is focused", "Give the file path")
    focus(part, dead_pid())
    refused(lambda: s.inspect("focused"), "has closed", "Give the file path")
    refused(lambda: s.fix("focused", str(tmp_path / "out.stl")), "has closed")
    assert not (tmp_path / "out.stl").exists()
    focus(part, os.getpid())
    assert s.inspect()["path"] == str(part.resolve())
    focus(tmp_path / "gone.stl", os.getpid())
    refused(lambda: s.inspect("focused"), "no longer on disk")


def test_what_is_this_says_whether_the_window_is_still_open(tmp_path, focus, monkeypatch):
    monkeypatch.setattr(s, "window_running", lambda: False)
    assert s.what_is_this() == {
        "ok": True, "present": False, "live": False, "window_open": False, "revision": 0}
    part = cube_stl(tmp_path / "cube.stl")
    focus(part, dead_pid())
    stale = s.what_is_this()
    assert stale["present"] is True and stale["live"] is False and stale["window_open"] is False
    focus(part, os.getpid())
    live = s.what_is_this(7)
    assert live["live"] is True and live["window_open"] is True and live["unchanged"] is True and live["revision"] == 7
    assert live["selected_path"] == str(part) and live["target_printer"] == "a1"
    assert len(live["status"]) <= s.MAX_ERROR_CHARS  # text from a file is clipped, never trusted
    assert "pid" not in live and "schema" not in live
    assert s.what_is_this(6)["unchanged"] is False
    refused(lambda: s.what_is_this(-1), "since_revision must be a whole number of 0 or more")


def test_status_answers_fast_and_starts_nothing(focus, monkeypatch):
    monkeypatch.setattr(s, "window_running", lambda: False)
    began = time.monotonic()
    doc = s.status()
    assert time.monotonic() - began < 2.0
    assert doc["ok"] is True and doc["app"] == "Fettle" and doc["version"]
    assert doc["window_open"] is False and doc["ui_focus"] == {"present": False, "live": False, "revision": 0}
    assert doc["bundle"] is None and doc["revision"] is None  # a source checkout has no receipt
    assert isinstance(doc["bambu_presets"], bool) and doc["stomata"]["reachable"] is False
    assert len(json.dumps(doc, separators=(",", ":")).encode()) < 16 * 1024


def test_status_keeps_its_two_second_promise_when_the_bridge_stalls(focus, monkeypatch):
    monkeypatch.setattr(stomata_workload, "probe_status", lambda **_: time.sleep(6))
    monkeypatch.setattr(local_model, "resolve_model_default", lambda **_: time.sleep(6))
    began = time.monotonic()
    doc = s.status()
    assert time.monotonic() - began < 2.0
    assert doc["stomata"] == {"reachable": False, "active_count": 0, "detail": "Timed out"}
    assert doc["local_model"]["reachable"] is False and "in time" in doc["local_model"]["error"]


def test_fix_checks_every_argument_before_it_touches_anything(tmp_path, monkeypatch):
    monkeypatch.setattr(repair, "heal_file", lambda *a, **k: pytest.fail("the engine was started"))
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    cube = cube_stl(tmp_path / "cube.stl")
    out = tmp_path / "fixed.3mf"
    refused(lambda: s.fix(str(project), str(tmp_path / "fixed.stl")), 'cannot end in ".stl"', ".3mf")
    refused(lambda: s.fix(str(project), str(tmp_path / "plate.gcode.3mf")), "Use one of: .3mf")
    refused(lambda: s.fix(str(cube), str(out)), 'cannot end in ".3mf"', ".stl, .obj, .ply, .glb")
    refused(lambda: s.fix(str(cube), str(tmp_path / "fixed.gltf")), ".stl, .obj, .ply, .glb")
    refused(lambda: s.fix(str(cube), str(tmp_path / "fixed.stl"), "presets"), 'mode "presets" needs a .3mf project')
    refused(lambda: s.fix(str(cube), str(tmp_path / "fixed.stl"), "heal", "a1"), 'printer "a1" needs a .3mf project')
    refused(lambda: s.fix(str(project), str(out), "heal", "h2c"), 'printer "h2c" needs', 'Use printer "source"')
    dangling = tmp_path / "dangling.3mf"
    dangling.symlink_to(tmp_path / "nowhere.3mf")
    call = {tool.name: lambda tool=tool, **given: lt._call(tool, given) for tool in s.TOOLS}["fettle_fix"]
    for taken, words in ((project, "already exists"), (dangling, "already exists"),
                         (tmp_path / "missing" / "fixed.3mf", "folder of output does not exist")):
        answer = call(path=str(project), output=str(taken))
        assert answer["isError"] is True and words in answer["content"][0]["text"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cube.stl", "dangling.3mf", "sample.3mf"]


class FakeHeal:
    """Stands in for Blender: writes where the engine was told to, then reports as asked."""

    def __init__(self, monkeypatch, *, ok=True, reason=None, explode=None):
        self.ok, self.reason, self.explode, self.calls = ok, reason, explode, []
        monkeypatch.setattr(repair, "find_blender", lambda *a, **k: "/fake/blender")
        monkeypatch.setattr(repair, "heal_file", self)

    def __call__(self, src, dst, **options):
        self.calls.append((src, dst, options))
        Path(dst).write_bytes(b"healed bytes")
        Path(dst + ".part").write_bytes(b"left behind by an engine that was cut short")
        if self.explode is not None:
            raise self.explode
        if not self.ok:
            return repair.HealResult(False, src, reason=self.reason)
        return repair.HealResult(True, src, dst, 8, 12, notes=[f"note {n}" for n in range(9)])


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """TMPDIR under tmp_path, so a test can see that staging was cleaned up."""
    (tmp_path / "tmp").mkdir()
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr("tempfile.tempdir", None)
    return tmp_path / "tmp"


def test_fix_publishes_one_new_file_and_nothing_else(tmp_path, scratch, monkeypatch):
    cube = cube_stl(tmp_path / "cube.stl")
    before = cube.read_bytes()
    fake = FakeHeal(monkeypatch)
    out = tmp_path / "healed.stl"
    doc = s.fix(str(cube), str(out))
    assert out.read_bytes() == b"healed bytes" and cube.read_bytes() == before
    assert doc["ok"] is True and doc["mode"] == "heal" and doc["output"] == str(out)
    assert doc["vertices"] == 8 and doc["faces"] == 12 and doc["size_bytes"] == 12
    assert doc["notes"] == [f"note {n}" for n in range(5)] and doc["notes_total"] == 9
    src, staged, options = fake.calls[0]
    assert Path(staged).parent.parent == tmp_path and Path(staged).name == "healed.stl"
    assert options["fix_bambu"] is False and options["timeout"] == s.HEAL_TIMEOUT_S
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cube.stl", "healed.stl", "tmp"]
    assert list(scratch.iterdir()) == []
    refused(lambda: s.fix(str(cube), str(out)), "already exists")  # a second call never overwrites
    assert out.read_bytes() == b"healed bytes"


def test_fix_on_a_project_asks_for_presets_and_the_chosen_printer(tmp_path, scratch, monkeypatch):
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    monkeypatch.setattr(assemble, "BBL_SYSTEM", tmp_path / "presets")
    (tmp_path / "presets" / "machine").mkdir(parents=True)
    (tmp_path / "presets" / "machine" / "Bambu Lab H2C 0.4 nozzle.json").write_text("{}")
    fake = FakeHeal(monkeypatch)
    doc = s.fix(str(project), str(tmp_path / "h2c.3mf"), "heal_and_presets", "h2c")
    assert doc["mode"] == "heal_and_presets" and (tmp_path / "h2c.3mf").is_file()
    assert fake.calls[0][2]["fix_bambu"] is True
    assert fake.calls[0][2]["bambu_machine"] == "Bambu Lab H2C 0.4 nozzle"
    refused(lambda: s.fix(str(project), str(tmp_path / "a1.3mf"), "presets", "a1"),
            "system presets were not found", 'Use printer "source"')
    assert not (tmp_path / "a1.3mf").exists()


@pytest.mark.parametrize("failure", ["refused", "raised", "interrupted"])
def test_a_failed_fix_leaves_nothing_at_output_or_in_staging(tmp_path, scratch, monkeypatch, failure):
    cube = cube_stl(tmp_path / "cube.stl")
    out = tmp_path / "healed.stl"
    if failure == "refused":
        FakeHeal(monkeypatch, ok=False, reason="mesh is not closed\nTraceback (most recent call last):")
        line = refused(lambda: s.fix(str(cube), str(out)), "could not heal cube.stl", "mesh is not closed")
        assert "\n" not in line
    elif failure == "raised":
        FakeHeal(monkeypatch, explode=RuntimeError("engine fell over"))
        refused(lambda: s.fix(str(cube), str(out)), "engine fell over")
    else:  # what a stop signal looks like from inside a running call
        FakeHeal(monkeypatch, explode=KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            s.fix(str(cube), str(out))
    assert not out.exists() and not Path(str(out) + ".part").exists()
    assert list(scratch.iterdir()) == []


def test_fix_says_so_when_blender_is_missing(tmp_path, monkeypatch):
    def missing(*a, **k):
        raise repair.BlenderNotFound("not here")
    monkeypatch.setattr(repair, "find_blender", missing)
    refused(lambda: s.fix(str(cube_stl(tmp_path / "cube.stl")), str(tmp_path / "out.stl")),
            "Blender is not installed", 'mode "presets" still works')


def test_a_name_that_appears_while_the_engine_works_is_kept(tmp_path, scratch, monkeypatch):
    cube = cube_stl(tmp_path / "cube.stl")
    out = tmp_path / "healed.stl"
    fake = FakeHeal(monkeypatch)

    def slow(src, dst, **options):
        out.write_bytes(b"someone else's file")
        return fake(src, dst, **options)
    monkeypatch.setattr(repair, "heal_file", slow)
    refused(lambda: s.fix(str(cube), str(out)), "already exists")
    assert out.read_bytes() == b"someone else's file"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cube.stl", "healed.stl", "tmp"]
    assert list(scratch.iterdir()) == []


@needs_presets
def test_fix_presets_writes_a_project_studio_will_not_revert(tmp_path, scratch):
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    out = tmp_path / "presets.3mf"
    doc = s.fix(str(project), str(out), "presets")
    assert doc["mode"] == "presets" and doc["reverting_settings"] == 0
    assert doc["machine"] == "Bambu Lab A1 0.4 nozzle" and doc["size_bytes"] == out.stat().st_size
    assert zipfile.is_zipfile(out) and list(scratch.iterdir()) == []


def test_fix_heals_a_real_mesh_in_blender(blender, broken_cube, tmp_path, scratch):
    out = tmp_path / "healed.stl"
    doc = s.fix(str(broken_cube), str(out), "heal")
    assert doc["ok"] is True and doc["mode"] == "heal" and doc["validated_closed_mesh"] is True
    assert doc["faces"] == 12 and out.stat().st_size == doc["size_bytes"] > 0
    assert s.inspect(str(out))["geometry"]["size_mm"] == [10.0, 10.0, 10.0]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["broken.obj", "healed.stl", "tmp"]
    assert list(scratch.iterdir()) == []


def test_count_fit_counts_and_writes_nothing(tmp_path, scratch):
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    doc = s.count_fit(str(project))
    assert doc["ok"] is True and doc["max_fit"] > 3 and doc["part_width_mm"] == 10.0
    assert doc["printer"] == "source" and doc["source_printer_preset"] == "Bambu Lab A1 0.4 nozzle"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sample.3mf", "tmp"] and list(scratch.iterdir()) == []


def test_fill_writes_the_copies_into_one_new_project(tmp_path, scratch):
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    before = project.read_bytes()
    out = tmp_path / "three.3mf"
    doc = s.fill(str(project), 3, str(out))
    assert doc["ok"] is True and doc["copies"] == 3 and doc["max_fit"] >= 3
    assert (doc["part_width_mm"], doc["part_depth_mm"], doc["gap_mm"]) == (10.0, 10.0, 4.0)
    assert doc["printer"] == "source" and doc["size_bytes"] == out.stat().st_size
    with zipfile.ZipFile(out) as made:
        assert made.read("3D/3dmodel.model").decode().count("<item ") == 3
    assert project.read_bytes() == before and list(scratch.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sample.3mf", "three.3mf", "tmp"]
    refused(lambda: s.fill(str(project), 3, str(out)), "already exists")


def test_fill_refuses_bad_arguments_with_the_choices_named(tmp_path, monkeypatch):
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    out = tmp_path / "out.3mf"
    refused(lambda: s.fill("focused", 2, str(out)), "path must be an absolute path")
    refused(lambda: s.fill(str(cube_stl(tmp_path / "cube.stl")), 2, str(out)), '".stl"', "Use one of: .3mf")
    refused(lambda: s.fill(str(project), 0, str(out)), "count must be a whole number from 1 to 500")
    refused(lambda: s.fill(str(project), 2, str(tmp_path / "out.stl")), "Use one of: .3mf")
    line = refused(lambda: s.fill(str(project), 500, str(out)), "copies fit on one plate", "or fewer")
    assert "Only " in line and " of 500 " in line
    monkeypatch.setattr(assemble, "BBL_SYSTEM", tmp_path / "no-presets")
    refused(lambda: s.fill(str(project), 2, str(out), "h2c"), "system presets were not found")
    assert not out.exists()


def ask(messages, home: Path, extra_env=None) -> list[dict]:
    """Run the real server as a client does: HOME and TMPDIR at a scratch folder."""
    env = {"HOME": str(home), "TMPDIR": str(home), "PATH": "/usr/bin:/bin",
           "PYTHONPATH": str(Path(s.__file__).resolve().parents[1]), "FETTLE_STOMATA_DISABLE": "1"}
    env.update(extra_env or {})
    lines = "".join(json.dumps({"jsonrpc": "2.0", "id": n, "method": method, "params": params}) + "\n"
                    for n, (method, params) in enumerate(messages))
    done = subprocess.run([sys.executable, "-B", "-m", "object_healer", "mcp", "--slice", "slm"],
                          input=lines, capture_output=True, text=True, timeout=30, env=env)
    assert done.returncode == 0, done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


def test_the_server_answers_with_the_pinned_names_and_refuses_bad_arguments(tmp_path):
    part = cube_stl(tmp_path / "cube.stl")
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    out = str(tmp_path / "out.3mf")

    def call(name, **arguments):
        return "tools/call", {"name": name, "arguments": arguments}
    hello, listed, measured, *bad = ask([
        ("initialize", {"protocolVersion": "2024-11-05"}), ("tools/list", {}),
        call("fettle_inspect", path=str(part)),
        call("fettle_inspect", path=42),
        call("fettle_status", verbose=True),
        call("fettle_fix", path=str(project)),
        call("fettle_fix", path=str(project), output=out, mode="polish"),
        call("fettle_fill", path=str(project), count=2, output=out, printer="ender"),
        call("fettle_fill", path=str(project), count="2", output=out),
    ], tmp_path)
    assert hello["result"]["serverInfo"]["name"] == "fettle-mcp-slm"  # pinned by installed clients
    schemas = {tool["name"]: tool["inputSchema"] for tool in listed["result"]["tools"]}
    assert schemas["fettle_inspect"]["properties"]["path"]["type"] == "string"
    assert "required" not in schemas["fettle_inspect"]
    assert set(schemas["fettle_fix"]["required"]) == {"path", "output"}
    assert len(schemas["fettle_fix"]["properties"]) == 4
    assert measured["result"]["structuredContent"]["geometry"]["faces"] == 12
    words = ["path must be text", "valid arguments: none", "missing argument output",
             "heal_and_presets, heal, presets", "source, a1, h2c", "count must be a whole number"]
    for reply, wanted in zip(bad, words, strict=True):
        assert reply["result"]["isError"] is True and wanted in reply["result"]["content"][0]["text"]
    assert not Path(out).exists()


@needs_presets
def test_a_scratch_home_does_not_hide_the_installed_presets(tmp_path):
    reply, = ask([("tools/call", {"name": "fettle_status"})], tmp_path)
    assert reply["result"]["structuredContent"]["bambu_presets"] is True


def test_the_committed_manifest_is_the_one_the_table_makes(capsys):
    assert cli.main(["mcp", "--manifest"]) == 0
    printed = json.loads(capsys.readouterr().out)
    committed = Path(s.__file__).resolve().parents[2] / "local-app.json"
    assert json.loads(committed.read_text()) == printed
    assert len(printed["summary"]) <= 120 and "not to design, cut or join" in printed["summary"]
    assert lt.problems(s.TOOLS) == []
