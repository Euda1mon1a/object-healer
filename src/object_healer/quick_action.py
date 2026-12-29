"""Finder Quick Action: notify success only after the repair runner validates its output."""
import os
from pathlib import Path
import subprocess
import sys

from .blender import BlenderNotFound, find_blender, heal_file

NOTIFICATION = '''on run argv
    display notification (item 2 of argv) with title (item 1 of argv)
end run
'''


def notify(title, message):
    # Pass file names as arguments, never as AppleScript source.
    try:
        subprocess.run(["/usr/bin/osascript", "-", title, message], input=NOTIFICATION,
                       text=True, capture_output=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"ObjectHealer notification failed: {e}", file=sys.stderr)


def main(argv=None):
    paths = sys.argv[1:] if argv is None else argv
    if not paths:
        return 2
    try:
        blender = find_blender()
    except BlenderNotFound as e:
        notify("Mesh healing failed", str(e))
        print(str(e), file=sys.stderr)
        return 2
    failed = False
    for path in paths:
        try:
            result = heal_file(path, blender=blender)
            if result.ok:
                notify("Healed", os.path.basename(result.output))
                print(f"Healed: {result.output}", flush=True)
                for note in result.notes or []:
                    print(note, flush=True)
            else:
                failed = True
                detail = f"{Path(path).name}: {result.reason}"
                notify("Mesh healing failed", detail)
                print(detail, file=sys.stderr, flush=True)
        except Exception as e:
            failed = True
            detail = f"{Path(path).name}: {e}"
            notify("Mesh healing failed", detail)
            print(detail, file=sys.stderr, flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
