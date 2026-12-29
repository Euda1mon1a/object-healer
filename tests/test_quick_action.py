import importlib.util
from pathlib import Path
import plistlib
import shlex
import subprocess

from object_healer import quick_action as q
from object_healer.blender import HealResult


def test_batch_notifies_success_only_for_validated_outputs_and_keeps_going(monkeypatch):
    messages = []
    monkeypatch.setattr(q, "find_blender", lambda: "/blender")
    monkeypatch.setattr(q, "notify", lambda *args: messages.append(args))
    def heal(path, **kwargs):
        if path == "bad.stl":
            return HealResult(False, path, reason="Blender exited with status 1")
        return HealResult(True, path, output="good_healed.stl", vertices=8, faces=12)
    monkeypatch.setattr(q, "heal_file", heal)
    assert q.main(["bad.stl", "good.stl"]) == 1
    assert messages == [("Mesh healing failed", "bad.stl: Blender exited with status 1"),
                        ("Healed", "good_healed.stl")]


def test_quick_action_success_exit(monkeypatch):
    monkeypatch.setattr(q, "find_blender", lambda: "/blender")
    monkeypatch.setattr(q, "notify", lambda *args: None)
    monkeypatch.setattr(q, "heal_file", lambda *a, **kw: HealResult(
        True, "part.stl", output="part_healed.stl", vertices=8, faces=12))
    assert q.main(["part.stl"]) == 0
    assert q.main([]) == 2


def test_filename_is_an_osascript_argument_never_source(monkeypatch):
    calls = []
    monkeypatch.setattr(q.subprocess, "run", lambda *args, **kw: calls.append((args, kw)))
    filename = 'part "; do shell script "touch /tmp/never" & "🪵.stl'
    q.notify("Healed", filename)
    args, kwargs = calls[0]
    assert args[0] == ["/usr/bin/osascript", "-", "Healed", filename]
    assert filename not in kwargs["input"]


def test_installer_preserves_previous_workflow_and_launches_private_snapshot(tmp_path):
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("installer", root / "scripts/install_quick_action.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    workflow = tmp_path / "Services" / "Heal Mesh.workflow"
    document = workflow / "Contents" / "document.wflow"
    document.parent.mkdir(parents=True)
    document.write_bytes(b"original workflow bytes")
    support = tmp_path / "Application Support" / "ObjectHealer"
    receipt = installer.install(root, workflow, support)
    backup = Path(receipt["recovery"]) / workflow.name / "Contents" / "document.wflow"
    assert backup.read_bytes() == b"original workflow bytes"
    params = plistlib.loads(document.read_bytes())["actions"][0]["action"]["ActionParameters"]
    assert params["COMMAND_STRING"] == params["SCRIPT_TEXT"]
    assert " -I " in params["COMMAND_STRING"]
    invocation = shlex.split(params["COMMAND_STRING"])
    assert invocation[1:4] == [receipt["python"], "-I", str(Path(receipt["release"]) / "launch.py")]
    assert str(root / "src") not in params["COMMAND_STRING"]
    # The installed snapshot runs without a dependency install or checkout on sys.path.
    completed = subprocess.run([receipt["python"], "-I", str(Path(receipt["release"]) / "launch.py")],
                               capture_output=True, text=True)
    assert completed.returncode == 2
    assert "Traceback" not in completed.stderr
    assert installer.sha(document) == receipt["workflow_sha256"]


def test_daily_app_and_quick_action_share_release_and_preserve_watcher(tmp_path):
    import sys
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "scripts"))
    try:
        import install_daily_app as daily
        home = tmp_path / "home"
        plist = home / "Library/LaunchAgents/com.objecthealer.bambu-watch.plist"
        plist.parent.mkdir(parents=True)
        plist.write_bytes(b"previous launch agent")
        receipt = daily.install(root, home)
        assert receipt["python"] == str(Path(sys.executable).absolute())
        assert Path(receipt["recovery"], plist.name).read_bytes() == b"previous launch agent"
        assert receipt["release"] == receipt["quick_action_receipt"]["release"]
        watcher = Path(receipt["watcher"]).read_text()
        assert receipt["gui"] in watcher
        assert str(root / "src") not in watcher
        assert "pgrep -x BambuStudio" in watcher
        assert (Path(receipt["release"]) / "src/object_healer/icons/icon-512.png").is_file()
        command = [receipt["python"], "-I", receipt["cli"], "--version"]
        proc = subprocess.run(command, capture_output=True, text=True)
        assert proc.returncode == 0 and "object-healer" in proc.stdout
        cli = subprocess.run([receipt["command"], "prepare-bambu", "--help"],
                             capture_output=True, text=True)
        assert cli.returncode == 0 and "--nozzle" in cli.stdout
        gui_import = subprocess.run([receipt["python"], "-I", "-c", "import PyQt6.QtWidgets"],
                                    capture_output=True, text=True)
        assert gui_import.returncode == 0, gui_import.stderr
    finally:
        sys.path.pop(0)
