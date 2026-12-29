#!/usr/bin/env python3
"""Install a self-contained, receipt-backed Finder Quick Action; never alter a checkout."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import plistlib
import shlex
import shutil
import sys
import tempfile
import uuid


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def install(source, workflow, support):
    if sys.version_info < (3, 10):
        raise RuntimeError("install with Python 3.10 or later")
    source, workflow, support = map(lambda p: Path(p).resolve(), (source, workflow, support))
    package = source / "src" / "object_healer"
    files = {str(p.relative_to(source)): sha(p) for p in sorted(package.rglob("*"))
             if p.is_file() and (p.suffix == ".py" or p.parent.name == "icons")}
    files["scripts/install_quick_action.py"] = sha(Path(__file__))
    template = source / "quick-action" / "Heal Mesh.workflow" / "Contents" / "document.wflow"
    files[str(template.relative_to(source))] = sha(template)
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    release = support / "releases" / digest
    release.parent.mkdir(parents=True, exist_ok=True)
    if not release.exists():
        with tempfile.TemporaryDirectory(prefix=".stage-", dir=release.parent) as stage:
            staged = Path(stage) / "release"
            (staged / "src" / "object_healer").mkdir(parents=True)
            for rel in files:
                dst = staged / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source / rel, dst)
            shutil.copy2(source / "LICENSE", staged / "LICENSE")
            (staged / "launch.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))\n"
                "from object_healer.quick_action import main\nraise SystemExit(main())\n")
            (staged / "gui.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))\n"
                "from object_healer.gui import run_gui\nraise SystemExit(run_gui(sys.argv[1:]))\n")
            (staged / "cli.py").write_text(
                "import sys\nfrom pathlib import Path\n"
                "sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))\n"
                "from object_healer.cli import main\nraise SystemExit(main())\n")
            (staged / "source-receipt.json").write_text(json.dumps(
                {"source_sha256": files, "release": digest}, indent=2) + "\n")
            staged.rename(release)
    for rel, expected in files.items():
        if sha(release / rel) != expected:
            raise RuntimeError(f"installed release differs from its source receipt: {rel}")
    launchers = {name: sha(release / name) for name in ("launch.py", "gui.py", "cli.py")}

    # Keep the virtualenv entrypoint: resolving its symlink selects the base
    # interpreter and loses PyQt6 for the daily GUI using this same release.
    interpreter = str(Path(sys.executable).absolute())
    command = "exec " + shlex.join([interpreter, "-I", str(release / "launch.py")]) + ' "$@"'
    document = plistlib.loads(template.read_bytes())
    params = document["actions"][0]["action"]["ActionParameters"]
    params["COMMAND_STRING"] = params["SCRIPT_TEXT"] = command
    installed = plistlib.dumps(document)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    recovery = support / "recovery" / stamp
    recovery.mkdir(parents=True)
    if workflow.exists():
        shutil.copytree(workflow, recovery / workflow.name, symlinks=True)
    else:
        (recovery / "NO_PREVIOUS_WORKFLOW").touch()
    target = workflow / "Contents" / "document.wflow"
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".document-", delete=False) as f:
        staged_document = Path(f.name)
        f.write(installed)
    staged_document.chmod(0o644)
    staged_document.replace(target)
    receipt = {"installed_at": stamp, "workflow": str(workflow), "release": str(release),
               "python": interpreter, "recovery": str(recovery),
               "workflow_sha256": sha(target), "source_sha256": files,
               "launcher_sha256": launchers}
    (recovery / "installation-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workflow", type=Path,
                        default=Path.home() / "Library/Services/Heal Mesh.workflow")
    parser.add_argument("--support", type=Path,
                        default=Path.home() / "Library/Application Support/ObjectHealer/QuickAction")
    args = parser.parse_args()
    install(Path(__file__).resolve().parents[1], args.workflow, args.support)


if __name__ == "__main__":
    main()
