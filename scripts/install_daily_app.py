#!/usr/bin/env python3
"""Install the daily Bambu companion using the Quick Action's exact immutable engine.

Activation is separate: launchctl bootout/bootstrap the returned plist after preserving
and closing the previous idle ObjectHealer window. No Blender/Bambu project is modified.
"""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import plistlib
import shlex
import shutil
import sys
import tempfile
import uuid

from install_quick_action import install as install_quick_action, sha


def install(source, home):
    source, home = Path(source).resolve(), Path(home).resolve()
    support = home / "Library/Application Support/ObjectHealer"
    launcher = support / "DailyApp/fettle"
    shortcut = home / ".local/bin/fettle"
    if (shortcut.exists() or shortcut.is_symlink()) and not (
            shortcut.is_symlink() and shortcut.readlink() == launcher):
        raise FileExistsError(f"local command already belongs to another install: {shortcut}")
    qa = install_quick_action(source, home / "Library/Services/Heal Mesh.workflow", support / "QuickAction")
    release = Path(qa["release"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    recovery = support / "DailyApp/recovery" / stamp
    recovery.mkdir(parents=True)
    plist = home / "Library/LaunchAgents/com.objecthealer.bambu-watch.plist"
    watcher = support / "DailyApp/bambu-watch.sh"
    for existing in (plist, watcher, launcher):
        if existing.exists():
            shutil.copy2(existing, recovery / existing.name)
    watcher.parent.mkdir(parents=True, exist_ok=True)
    cli_command = shlex.join([qa["python"], "-I", str(release / "cli.py")])
    with tempfile.NamedTemporaryFile(mode="w", dir=launcher.parent, delete=False) as f:
        f.write(f'#!/bin/sh\nexec {cli_command} "$@"\n')
        staged_cli = Path(f.name)
    staged_cli.chmod(0o755)
    staged_cli.replace(launcher)
    shortcut.parent.mkdir(parents=True, exist_ok=True)
    if not shortcut.is_symlink():
        shortcut.symlink_to(launcher)
    command = shlex.join([qa["python"], "-I", str(release / "gui.py")])
    watcher.write_text(
        "#!/bin/bash\n# Installed ObjectHealer companion; shared engine with Heal Mesh Quick Action.\n"
        "HEALER_PID=\"\"\nBAMBU_WAS_UP=false\n"
        "trap '[ -z \"$HEALER_PID\" ] || kill \"$HEALER_PID\" 2>/dev/null; exit 0' TERM INT EXIT\n"
        "while true; do\n"
        "  if /usr/bin/pgrep -x BambuStudio >/dev/null 2>&1; then\n"
        "    if ! $BAMBU_WAS_UP; then\n"
        f"      {command} &\n"
        "      HEALER_PID=$!\n      BAMBU_WAS_UP=true\n    fi\n"
        "  elif $BAMBU_WAS_UP; then\n"
        "    [ -z \"$HEALER_PID\" ] || kill \"$HEALER_PID\" 2>/dev/null\n"
        "    HEALER_PID=\"\"\n    BAMBU_WAS_UP=false\n  fi\n"
        "  /bin/sleep 3\ndone\n")
    watcher.chmod(0o755)
    plist.parent.mkdir(parents=True, exist_ok=True)
    body = {"Label": "com.objecthealer.bambu-watch", "ProgramArguments": ["/bin/bash", str(watcher)],
            "RunAtLoad": True, "KeepAlive": True,
            "StandardOutPath": "/tmp/objecthealer-bambu-watch.log",
            "StandardErrorPath": "/tmp/objecthealer-bambu-watch.log"}
    staged = plist.with_suffix(".plist.new")
    staged.write_bytes(plistlib.dumps(body))
    staged.replace(plist)
    receipt = {"installed_at": stamp, "release": str(release), "python": qa["python"],
               "gui": str(release / "gui.py"), "cli": str(release / "cli.py"),
               "watcher": str(watcher), "plist": str(plist), "recovery": str(recovery),
               "command": str(shortcut), "command_sha256": sha(launcher),
               "watcher_sha256": sha(watcher), "plist_sha256": sha(plist),
               "installer_sha256": sha(Path(__file__)),
               "quick_action_receipt": qa}
    (recovery / "installation-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt, indent=2))
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, default=Path.home())
    args = parser.parse_args()
    install(Path(__file__).resolve().parents[1], args.home)


if __name__ == "__main__":
    main()
