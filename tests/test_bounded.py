"""The memory ceiling of the small set (SPEC S14): a worker that grows is stopped with all it
started, and the call leaves one plain line and no file. The programs here grow a little at a
time and stop by themselves at 200 MB, so a broken ceiling fails the test and not the Mac."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from object_healer import blender as repair, bounded, local_tools as lt, small_set as s

from test_mcp_and_local_model import _make_sample_3mf
from test_small_set import cube_stl, scratch  # noqa: F401 - scratch is a fixture

SRC = str(Path(s.__file__).resolve().parents[1])
GROW = "import time\nheld=[]\nfor _ in range(50):\n    held.append(bytearray(b'x')*(4<<20)); time.sleep(0.01)\ntime.sleep(20)\n"
ANSWER = "import os,sys\nos.write(int(sys.argv[1]), b'{\"result\": {\"ok\": true}}')\n"


def program(text: str) -> list[str]:
    return [sys.executable, "-c", text]


def run(text: str, **limits):
    return bounded.call("none", {}, scratch=None, command=program(text),
                        **{"timeout_s": 20, "memory_mb": 80, **limits})


def gone(pid: int) -> bool:
    for _ in range(100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.02)
    return False


def test_a_worker_that_grows_is_stopped_at_the_limit():
    began = time.monotonic()
    with pytest.raises(bounded.Stopped, match="more than 80 MB of memory"):
        run(GROW)
    assert time.monotonic() - began < 10


@pytest.mark.parametrize("own_session", [False, True])
def test_memory_of_a_program_the_worker_starts_counts_and_it_is_killed_too(tmp_path, own_session):
    note = tmp_path / "pid"
    text = (f"import subprocess,sys\nchild=subprocess.Popen([sys.executable,'-c',{GROW!r}],"
            f"start_new_session={own_session})\nopen({str(note)!r},'w').write(str(child.pid))\nchild.wait()\n")
    with pytest.raises(bounded.Stopped, match="more than 80 MB of memory"):
        run(text)
    assert gone(int(note.read_text()))


def test_a_worker_that_takes_too_long_is_stopped():
    with pytest.raises(bounded.Stopped, match="longer than 0.5 seconds"):
        run("import time; time.sleep(20)", timeout_s=0.5)


def test_a_worker_whose_memory_cannot_be_read_does_not_go_on(monkeypatch):
    monkeypatch.setattr(bounded, "_usage", lambda lib, pid: (0, 0))
    with pytest.raises(bounded.Stopped, match="could not measure"):
        run("import time; time.sleep(20)")


def test_an_answer_comes_back_and_silence_is_an_error(tmp_path):
    assert run(ANSWER) == {"ok": True}
    with pytest.raises(bounded.Stopped, match="without an answer"):
        run("raise SystemExit(3)")
    left = tmp_path / "pid"  # a program still running after the answer does not outlive the call
    run(f"import subprocess\nopen({str(left)!r},'w').write(str(subprocess.Popen(['/bin/sleep','30']).pid))\n" + ANSWER)
    assert gone(int(left.read_text()))


def test_a_worker_ends_when_the_server_vanishes(tmp_path):
    """Killed outright, the server can stop nothing itself: the closed pipe has to do it."""
    server = subprocess.Popen([sys.executable, "-c", (
        "import os,time\nfrom object_healer import bounded, small_set\n"
        "small_set.WORK['none']=None\n"
        f"worker=['{sys.executable}','-c','''import os,subprocess,time\nfrom object_healer import bounded, small_set\n"
        "def job():\n"
        "    child=subprocess.Popen([\"/bin/sleep\",\"30\"])\n"
        f"    open(\"{tmp_path}/pids\",\"w\").write(f\"{{os.getpid()}} {{child.pid}}\")\n"
        "    time.sleep(30)\n"
        "small_set.WORK[\"none\"]=job\nimport sys\nbounded.work(int(sys.argv[1]))''']\n"
        "bounded.call('none', {}, scratch=None, timeout_s=30, command=worker)\n")],
        env={**os.environ, "PYTHONPATH": SRC})
    note = tmp_path / "pids"
    for _ in range(300):
        if note.is_file() and len(note.read_text().split()) == 2:
            break
        time.sleep(0.02)
    pids = [int(pid) for pid in note.read_text().split()]
    server.send_signal(signal.SIGKILL)
    server.wait()
    assert all(gone(pid) for pid in pids)


def test_the_worker_takes_no_code_from_the_current_folder_or_pythonpath(tmp_path, monkeypatch):
    decoy, ran = tmp_path / "decoy", tmp_path / "ran"
    (decoy / "object_healer").mkdir(parents=True)
    trap = f"open({str(ran)!r}, 'a').write(__name__ + chr(10))\n"
    for name in ("object_healer/__init__.py", "object_healer/bounded.py", "json.py", "numpy.py", "zipfile.py"):
        (decoy / name).write_text(trap)
    project = _make_sample_3mf(tmp_path / "sample.3mf")
    monkeypatch.chdir(decoy)
    monkeypatch.setenv("PYTHONPATH", str(decoy))
    for folder in (None, str(decoy)):  # even when the worker's own folder holds the decoys
        doc = bounded.call("count_fit", {"path": str(project)}, scratch=folder, timeout_s=30)
        assert doc["max_fit"] > 3
    assert not ran.exists()


# ---- The tools --------------------------------------------------------------------------------

def tool(name: str, **given):
    reply = lt._call(next(t for t in s.TOOLS if t.name == name), given)
    return reply["content"][0]["text"] if reply.get("isError") else reply["structuredContent"]


def test_every_tool_that_opens_a_file_works_in_a_worker_and_a_stop_leaves_nothing(tmp_path, scratch, monkeypatch):  # noqa: F811
    asked = []

    def stopped(name, arguments, *, scratch, timeout_s, **_):
        asked.append(name)
        Path(scratch, "object-healer-left").mkdir()  # what a killed engine leaves behind
        if "output" in arguments:
            Path(arguments["output"]).write_bytes(b"half a file")
        raise bounded.Stopped("Stopped: this file needed more than 1,024 MB of memory.")
    monkeypatch.setattr(bounded, "call", stopped)
    for name in s.WORK:  # the handlers must not run in the server itself
        monkeypatch.setitem(s.WORK, name, lambda **_: pytest.fail("ran in the server"))
    project = str(_make_sample_3mf(tmp_path / "sample.3mf"))
    out = str(tmp_path / "out.3mf")
    for line in (tool("fettle_inspect", path=project), tool("fettle_count_fit", path=project),
                 tool("fettle_fix", path=project, output=out), tool("fettle_fill", path=project, count=2, output=out)):
        assert line == "Stopped: this file needed more than 1,024 MB of memory."
    assert asked == ["inspect", "count_fit", "fix", "fill"] and set(asked) == set(s.WORK)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sample.3mf", "tmp"]
    assert list(scratch.iterdir()) == [] and not lt._partials


def test_the_tools_answer_through_real_workers(tmp_path, scratch):  # noqa: F811
    project = str(_make_sample_3mf(tmp_path / "sample.3mf"))
    out = tmp_path / "three.3mf"
    assert tool("fettle_inspect", path=str(cube_stl(tmp_path / "cube.stl")))["geometry"]["faces"] == 12
    assert tool("fettle_count_fit", path=project)["max_fit"] > 3
    doc = tool("fettle_fill", path=project, count=3, output=str(out))
    assert doc["output"] == str(out) and doc["copies"] == 3 and doc["size_bytes"] == out.stat().st_size
    assert "no plate 9" in tool("fettle_inspect", path=project, plate=9)  # the tool's own line, unchanged
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cube.stl", "sample.3mf", "three.3mf", "tmp"]
    assert list(scratch.iterdir()) == []


def test_a_real_repair_in_blender_fits_under_the_limit(blender, broken_cube, tmp_path, scratch, monkeypatch):  # noqa: F811
    monkeypatch.setenv("BLENDER", str(blender))
    assert repair.find_blender() == str(blender)
    out = tmp_path / "healed.stl"
    doc = tool("fettle_fix", path=str(broken_cube), output=str(out))
    assert doc["validated_closed_mesh"] is True and doc["output"] == str(out) and out.is_file()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["broken.obj", "healed.stl", "tmp"]


def test_the_manifest_states_no_other_ceiling_than_the_one_enforced():
    stated = {entry.get("memory_mb", 1024) for entry in s.manifest()["tools"]}
    assert stated == {bounded.MEMORY_MB} and json.dumps(sorted(stated)) == "[1024]"
