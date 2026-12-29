"""Stdlib-only shared attention (`ui-focus.json`), Info.plist app extension guard, and file watch helpers.

Zero top-level NumPy or PyQt6 imports so both the standalone macOS GUI and the
fast-startup `< 40 ms` MCP / CLI tool surface can share this module safely.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import plistlib
import stat
import tempfile
import threading
from typing import Any

FOCUS_SCHEMA = "fettle.ui_focus.v1"
FOCUS_ENV_VAR = "FETTLE_UI_FOCUS_PATH"
DEFAULT_FOCUS_PATH = Path.home() / "Library/Application Support/ObjectHealer/ui-focus.json"

_MAX_FOCUS_BYTES = 64 * 1024
_REVISION_LOCK = threading.Lock()
# Maps resolved path string -> (last_revision, last_write_succeeded)
_LAST_REVISIONS: dict[str, tuple[int, bool]] = {}

# Maps (plist_path_str, mtime_ns, size) -> (extensions_frozenset, wildcard_bool)
_PLIST_CACHE_LOCK = threading.Lock()
_PLIST_CACHE: dict[tuple[str, int, int], tuple[frozenset[str], bool]] = {}

# Standard & vendor macOS UTIs mapped to lowercase extensions (without leading dot).
_UTI_TO_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "org.3mf.3mf": ("3mf",),
    "com.microsoft.3mf": ("3mf",),
    "com.bambulab.3mf": ("3mf",),
    "com.prusa3d.3mf": ("3mf",),
    "org.3mfconsortium.3mf": ("3mf",),
    "public.3mf": ("3mf",),
    "public.standard-tesselated-geometry-format": ("stl",),
    "public.stl": ("stl",),
    "com.bambulab.stl": ("stl",),
    "public.geometry-definition-format": ("obj",),
    "public.obj": ("obj",),
    "com.alias.obj": ("obj",),
    "com.wavefront.obj": ("obj",),
    "public.polygon-file-format": ("ply",),
    "public.ply": ("ply",),
    "org.khronos.glb": ("glb",),
    "com.khronos.glb": ("glb",),
    "com.bambulab.glb": ("glb",),
    "public.glb": ("glb",),
    "model.gltf-binary": ("glb",),
    "org.khronos.gltf": ("gltf",),
    "com.khronos.gltf": ("gltf",),
    "com.bambulab.gltf": ("gltf",),
    "public.gltf": ("gltf",),
    "com.bambulab.amf": ("amf",),
    "com.bambulab.step": ("step", "stp"),
    "public.step": ("step", "stp"),
    "com.bambulab.gcode": ("gcode",),
    "com.pixar.universal-scene-description-mobile": ("usdz",),
    "com.pixar.universal-scene-description": ("usd", "usda", "usdc"),
    "org.openscad.scad": ("scad",),
    "public.3d-content": ("3mf", "stl", "obj", "ply", "glb", "gltf"),
}

_WILDCARD_UTIS: frozenset[str] = frozenset({
    "public.data",
    "public.item",
    "public.content",
})


def focus_path() -> Path:
    """Return the active `ui-focus.json` path (honoring `FETTLE_UI_FOCUS_PATH`)."""
    override = os.environ.get(FOCUS_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_FOCUS_PATH


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_raw_focus(path: Path) -> dict[str, Any] | None:
    """Read and parse a regular, non-symlink JSON object from `path`, or return None."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            chunks: list[bytes] = []
            remaining = _MAX_FOCUS_BYTES
            while remaining > 0:
                chunk = os.read(fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        finally:
            os.close(fd)
        raw = b"".join(chunks)
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _coerce_path_str(value: str | Path | None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return str(Path(text).expanduser())


def _coerce_opt_int(value: int | None) -> int | None:
    if value is None:
        return None
    return int(value)


def write_ui_focus(
    *,
    active_tab: str,
    selected_path: str | Path | None = None,
    output_path: str | Path | None = None,
    target_printer: str | None = None,
    status: str = "",
    revert_count: int | None = None,
    defect_count: int | None = None,
    view_mode: str | None = None,
    orient_mode: str | None = None,
    prefer_bed_face: str | None = None,
) -> dict[str, Any]:
    """Atomically write `ui-focus.json` (0600 temp + os.replace) with monotonic revision.

    Fails open on unwritable filesystems or symlinked targets so GUI callbacks never crash.
    """
    target = focus_path()
    path_key = str(target)
    with _REVISION_LOCK:
        existing = _read_raw_focus(target)
        disk_rev = 0
        if isinstance(existing, dict):
            try:
                disk_rev = max(0, int(existing.get("revision") or 0))
            except (TypeError, ValueError):
                disk_rev = 0
        prev_rev, prev_ok = _LAST_REVISIONS.get(path_key, (0, True))
        if existing is not None:
            next_rev = max(disk_rev, prev_rev) + 1
        elif not prev_ok:
            next_rev = prev_rev + 1
        else:
            next_rev = 1

        doc: dict[str, Any] = {
            "schema": FOCUS_SCHEMA,
            "present": True,
            "revision": next_rev,
            "updated_at": _utc_now_iso(),
            "pid": os.getpid(),
            "active_tab": str(active_tab or "").strip(),
            "selected_path": _coerce_path_str(selected_path),
            "output_path": _coerce_path_str(output_path),
            "target_printer": str(target_printer).strip() if target_printer else None,
            "status": str(status or ""),
            "revert_count": _coerce_opt_int(revert_count),
            "defect_count": _coerce_opt_int(defect_count),
            "view_mode": str(view_mode).strip() if view_mode else None,
            "orient_mode": str(orient_mode).strip() if orient_mode else None,
            "prefer_bed_face": str(prefer_bed_face).strip() if prefer_bed_face else None,
        }

        persisted = False
        tmp_name: str | None = None
        try:
            parent = target.parent
            if target.is_symlink() or parent.is_symlink():
                raise OSError("Refusing to write ui-focus.json through a symlink")
            parent.mkdir(parents=True, exist_ok=True)
            if parent.is_symlink():
                raise OSError("Refusing to write ui-focus.json inside a symlinked directory")
            payload = (json.dumps(doc, indent=2) + "\n").encode("utf-8")
            fd, tmp_name = tempfile.mkstemp(prefix=".ui-focus-", suffix=".tmp", dir=str(parent))
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, payload)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp_name, target)
            tmp_name = None
            persisted = True
        except OSError:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
        _LAST_REVISIONS[path_key] = (next_rev, persisted)
        return doc


def read_ui_focus(*, since_revision: int | None = None) -> dict[str, Any]:
    """Read `ui-focus.json`, marking `unchanged=True` when `since_revision` matches."""
    target = focus_path()
    data = _read_raw_focus(target)
    if data is None:
        return {"schema": FOCUS_SCHEMA, "present": False, "revision": 0}
    try:
        rev = max(0, int(data.get("revision") or 0))
    except (TypeError, ValueError):
        rev = 0
    doc: dict[str, Any] = dict(data)
    doc["schema"] = str(doc.get("schema") or FOCUS_SCHEMA)
    doc["present"] = True
    doc["revision"] = rev
    if since_revision is not None:
        doc["unchanged"] = (rev == int(since_revision))
    return doc


def resolve_focused_file() -> Path:
    """Return the active GUI `output_path` (preferred) or `selected_path`, or raise FileNotFoundError."""
    doc = read_ui_focus()
    if not doc.get("present"):
        raise FileNotFoundError(
            "No live Fettle GUI focus (ui-focus.json not present); call fettle_what_is_this or pass an explicit path."
        )
    candidates: list[Path] = []
    for key in ("output_path", "selected_path"):
        raw = doc.get(key)
        if isinstance(raw, str) and raw.strip():
            candidates.append(Path(raw).expanduser().resolve())
    if not candidates:
        raise FileNotFoundError(
            "Fettle GUI focus has no output_path or selected_path; pass an explicit path."
        )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Focused file not found on disk: {candidates[0]}")


def _normalize_ext(ext: str) -> str:
    raw = str(ext or "").strip().lower()
    if not raw:
        return ""
    if "/" in raw or "\\" in raw:
        raw = Path(raw).suffix.lower()
    elif "." in raw and not raw.startswith("."):
        raw = raw.rsplit(".", 1)[-1]
    return raw.lstrip(".")


def _locate_bundle_plist(app_path: str | Path) -> tuple[bool, Path | None]:
    """Return `(bundle_exists, info_plist_path_or_none)` for a `.app` bundle or executable inside one."""
    p = Path(app_path).expanduser()
    if not p.exists():
        return False, None
    bundle: Path | None = None
    if p.is_dir():
        bundle = p
    elif p.is_file():
        for parent in p.parents:
            if parent.suffix.lower() == ".app" and parent.is_dir():
                bundle = parent
                break
    if bundle is not None:
        plist = bundle / "Contents" / "Info.plist"
        if plist.is_file():
            return True, plist
    return True, None


def _declared_uti_extensions(plist_data: dict[str, Any]) -> dict[str, set[str]]:
    """Extract UTI -> extensions declared via UTImported/ExportedTypeDeclarations in the same plist."""
    mapping: dict[str, set[str]] = {}
    for key in ("UTImportedTypeDeclarations", "UTExportedTypeDeclarations"):
        entries = plist_data.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            uti = str(entry.get("UTTypeIdentifier") or "").strip().lower()
            spec = entry.get("UTTypeTagSpecification")
            if not uti or not isinstance(spec, dict):
                continue
            raw_exts = spec.get("public.filename-extension")
            ext_items = [raw_exts] if isinstance(raw_exts, str) else (
                list(raw_exts) if isinstance(raw_exts, list) else []
            )
            bucket = mapping.setdefault(uti, set())
            for item in ext_items:
                norm = _normalize_ext(str(item))
                if norm:
                    bucket.add(norm)
    return mapping


def _parse_plist_extensions(plist_path: Path) -> tuple[frozenset[str], bool] | None:
    try:
        st = plist_path.stat()
    except OSError:
        return None
    cache_key = (str(plist_path), st.st_mtime_ns, st.st_size)
    with _PLIST_CACHE_LOCK:
        cached = _PLIST_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        with plist_path.open("rb") as fh:
            data = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    if not isinstance(data, dict):
        return None

    declared_utis = _declared_uti_extensions(data)
    exts: set[str] = set()
    wildcard = False
    doc_types = data.get("CFBundleDocumentTypes")
    if isinstance(doc_types, list):
        for dt in doc_types:
            if not isinstance(dt, dict):
                continue
            if str(dt.get("CFBundleTypeRole") or "").strip().lower() == "none":
                continue
            raw_exts = dt.get("CFBundleTypeExtensions")
            if isinstance(raw_exts, list):
                for item in raw_exts:
                    s = str(item or "").strip().lower()
                    if s in ("*", "****"):
                        wildcard = True
                    else:
                        norm = _normalize_ext(s)
                        if norm:
                            exts.add(norm)
            raw_utis = dt.get("LSItemContentTypes")
            if isinstance(raw_utis, list):
                for item in raw_utis:
                    uti = str(item or "").strip().lower()
                    if not uti:
                        continue
                    if uti in _WILDCARD_UTIS:
                        wildcard = True
                        continue
                    for mapped in _UTI_TO_EXTENSIONS.get(uti, ()):
                        exts.add(mapped)
                    for mapped in declared_utis.get(uti, ()):
                        exts.add(mapped)

    result = (frozenset(exts), wildcard)
    with _PLIST_CACHE_LOCK:
        _PLIST_CACHE[cache_key] = result
    return result


def app_supports_extension(
    app_path: str | Path,
    ext: str,
    *,
    allow_missing_plist: bool = True,
) -> bool:
    """Return True if `app_path` exists and its `Info.plist` `CFBundleDocumentTypes` accepts `ext`.

    Always returns False when `app_path` does not exist or `ext` is empty. When an app
    bundle exists with a readable `Info.plist`, checks `CFBundleDocumentTypes` strictly
    (both `CFBundleTypeExtensions` and `LSItemContentTypes`, plus `*`/`public.data`/`public.item`).
    If `app_path` exists without a `Contents/Info.plist` (e.g., a minimal test fixture dir),
    returns `allow_missing_plist`.
    """
    norm_ext = _normalize_ext(ext)
    if not norm_ext:
        return False
    exists, plist_path = _locate_bundle_plist(app_path)
    if not exists:
        return False
    if plist_path is None:
        return bool(allow_missing_plist)
    parsed = _parse_plist_extensions(plist_path)
    if parsed is None:
        return False
    supported_exts, wildcard = parsed
    return wildcard or (norm_ext in supported_exts)


def file_signature(path: str | Path | None) -> tuple[int, int] | None:
    """Return `(st_mtime_ns, st_size)` for a regular file, or None if missing/unreadable."""
    if path is None:
        return None
    text = str(path).strip()
    if not text:
        return None
    try:
        st = Path(text).expanduser().stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (int(st.st_mtime_ns), int(st.st_size))


def file_changed(path: str | Path | None, prev_sig: tuple[int, int] | None) -> bool:
    """Return True when `prev_sig` is recorded and `path` exists with a different signature."""
    if prev_sig is None:
        return False
    cur = file_signature(path)
    if cur is None:
        return False
    return cur != prev_sig
