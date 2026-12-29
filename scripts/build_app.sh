#!/usr/bin/env bash
set -euo pipefail
umask 022

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

BUNDLE_ID="com.aaronmontgomery.fettle"
DEST_APP="/Applications/Fettle.app"
DO_INSTALL=0
NEXT_LAUNCH=0
PYTHON_BIN="${FETTLE_PYTHON:-}"
STAGE_DIR="${ROOT_DIR}/output"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dest)
            [[ $# -ge 2 ]] || { echo "--dest requires a path" >&2; exit 2; }
            DEST_APP="$2"
            DO_INSTALL=1
            shift 2
            ;;
        --python)
            [[ $# -ge 2 ]] || { echo "--python requires a path" >&2; exit 2; }
            PYTHON_BIN="$2"
            shift 2
            ;;
        --stage-dir)
            [[ $# -ge 2 ]] || { echo "--stage-dir requires a path" >&2; exit 2; }
            STAGE_DIR="$2"
            shift 2
            ;;
        --no-install)
            DO_INSTALL=0
            shift
            ;;
        --install)
            DO_INSTALL=1
            shift
            ;;
        --install-next-launch|--next-launch)
            DO_INSTALL=1
            NEXT_LAUNCH=1
            shift
            ;;
        --help|-h)
            echo "By default, build a local copy in output/portable. Use --install or --dest to install it."
            echo "Usage: $0 [--dest /Applications/Fettle.app] [--python /path/to/python] [--stage-dir DIR] [--no-install] [--install]"
            exit 0
            ;;
        *)
            echo "Unrecognized argument. Use --dest PATH or --install." >&2
            exit 2
            ;;
    esac
done

pick_python() {
    if [[ -n "$PYTHON_BIN" ]]; then
        printf '%s\n' "$PYTHON_BIN"
        return 0
    fi
    local candidates=(
        "${ROOT_DIR}/.venv/bin/python"
    )
    local fallback=""
    for cand in "${candidates[@]}"; do
        if [[ -x "$cand" ]] && "$cand" -I -c "import PyQt6.QtWidgets" >/dev/null 2>&1; then
            if "$cand" -I -c "import manifold3d, shapely" >/dev/null 2>&1; then
                printf '%s\n' "$cand"
                return 0
            fi
            [[ -n "$fallback" ]] || fallback="$cand"
        fi
    done
    if [[ -n "$fallback" ]]; then
        printf '%s\n' "$fallback"
        return 0
    fi
    echo "No Python runtime with PyQt6 found; pass --python /path/to/venv/bin/python" >&2
    return 1
}

PYTHON_BIN="$(pick_python)"
if ! [[ -x "$PYTHON_BIN" ]]; then
    echo "Python executable not found: $PYTHON_BIN" >&2
    exit 1
fi
"$PYTHON_BIN" -I -c "import PyQt6.QtWidgets" >/dev/null

PORTABLE_APP="${STAGE_DIR}/portable/Fettle.app"
mkdir -p "$STAGE_DIR"

"$PYTHON_BIN" "${ROOT_DIR}/scripts/build_macos_app.py" \
    --output "$PORTABLE_APP" \
    --python "$PYTHON_BIN" \
    --stage-dir "$STAGE_DIR" \
    --replace

if [[ "$DO_INSTALL" -eq 0 ]]; then
    echo "Built portable signed bundle at ${PORTABLE_APP}"
    exit 0
fi

echo "[5/5] Installing atomically to ${DEST_APP}..."
if [[ "$NEXT_LAUNCH" -eq 0 ]] && pgrep -f "${DEST_APP%/}/Contents/Resources/python" >/dev/null 2>&1; then
    echo "Fettle MCP/app processes are running at ${DEST_APP}. Quit them or pass --install-next-launch." >&2
    exit 1
fi

UUID_HEX="$(uuidgen | tr '[:upper:]' '[:lower:]' | tr -d '-')"
BACKUP_DIR="${HOME}/Library/Application Support/Fettle/Previous/${UUID_HEX}"

"$PYTHON_BIN" -IB - "$PORTABLE_APP" "$DEST_APP" "$BUNDLE_ID" "$BACKUP_DIR" "$NEXT_LAUNCH" <<'PY'
import ctypes, os, pathlib, plistlib, subprocess, sys

src = pathlib.Path(sys.argv[1]).resolve()
dst = pathlib.Path(sys.argv[2])
expected = sys.argv[3]
work = pathlib.Path(sys.argv[4])
next_launch = sys.argv[5] == "1"
if dst.suffix != ".app" or dst.is_symlink() or dst.resolve() == src:
    raise SystemExit(f"Invalid app destination: {dst}")
if not __debug__:
    raise SystemExit("Installation checks require an unoptimized interpreter")
work.mkdir(mode=0o700, parents=True, exist_ok=False)
staged = work / "swap.app"

def bundle_id(p):
    return plistlib.loads((p / "Contents/Info.plist").read_bytes())["CFBundleIdentifier"]

def swap(a, b):
    fn = ctypes.CDLL(None, use_errno=True).renamex_np
    fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(os.fsencode(a), os.fsencode(b), 2) != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))

assert bundle_id(src) == expected
subprocess.check_call(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(src)])
subprocess.check_call(["/usr/bin/ditto", str(src), str(staged)])
subprocess.check_call(["/bin/chmod", "755", str(staged)])
subprocess.check_call(["/bin/chmod", "-R", "a+rX", str(staged)])
subprocess.check_call(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(staged)])

if dst.exists():
    assert not dst.is_symlink(), "Destination is a symlink"
    assert bundle_id(dst) == expected, f"Refusing unrelated bundle: {bundle_id(dst)}"
    backup = work / "original.app"
    subprocess.check_call(["/usr/bin/ditto", str(dst), str(backup)])
    subprocess.check_call(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(backup)])
    assert dst.parent.stat().st_dev == staged.stat().st_dev, "Cross-volume swap"
    swap(staged, dst)
    try:
        assert bundle_id(dst) == expected
        subprocess.check_call(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(dst)])
        if next_launch:
            staged.rename(work / "previous-session.app")
    except BaseException:
        if (work / "previous-session.app").exists() and not staged.exists():
            (work / "previous-session.app").rename(staged)
        swap(dst, staged)
        raise
    print(f"Backed up prior Fettle.app -> {backup}")
else:
    staged.rename(dst)
    subprocess.check_call(["/usr/bin/codesign", "--verify", "--strict", "--deep", str(dst)])
print(f"Installed {dst} (next_launch={next_launch})")
PY

LSREGISTER="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [[ "$DEST_APP" == "/Applications/"* && -x "$LSREGISTER" ]]; then
    "$LSREGISTER" -u "$PORTABLE_APP" >/dev/null 2>&1 || true
    "$LSREGISTER" -f "$DEST_APP"
fi

echo "Installed and verified ${DEST_APP} (${BUNDLE_ID}, self-contained bundle)"
