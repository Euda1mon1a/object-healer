"""ObjectHealer Maker Suite workbench: mesh repair and Bambu Studio plate assembly."""
import importlib.util
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import threading
from importlib import resources

from PyQt6.QtCore import QEvent, QSize, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QAction, QDesktopServices, QIcon, QKeySequence
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QFileDialog, QFormLayout, QFrame, QHBoxLayout, QLabel,
    QMainWindow, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QTabWidget, QVBoxLayout, QWidget,
)

from . import (
    __version__, bambu_prepare, floaters, local_model, mcp_server, mesh_preview,
    plate_fill, repair_report, stomata_workload, theme,
)
from .blender import SUPPORTED, BlenderNotFound, find_blender, heal_file
from .fill_panel import FillPanel, _file_changed, _file_signature
from .bambu_panel import BambuPanel
from .mesh_preview import MeshPreviewWidget
from .workbench_widgets import (
    CommandPaletteDialog, HealSweepBar, InstrumentBar, PaletteCommand, apply_tabular_to_widget,
)

try:
    from . import shared_attention
except ImportError:  # pragma: no cover - parallel worker fallback
    shared_attention = None

LOG = logging.getLogger("object_healer")
DEFAULT_LOG_DIR = Path.home() / "Library/Logs/Fettle"
MAKER_SUITE_APPS: dict[str, tuple[str, Path]] = {
    "bambu": ("Bambu Studio", Path("/Applications/BambuStudio.app")),
    "kerf": ("Kerf", Path("/Applications/Kerf.app")),
    "splinter": ("Splinter", Path("/Applications/Splinter.app")),
    "chromophore": ("Chromophore", Path("/Applications/Chromophore.app")),
    "zeronine": ("ZeroNine", Path("/Applications/ZeroNine.app")),
}
ZERONINE_CLI_EXTENSIONS: frozenset[str] = frozenset({".3mf", ".stl"})
FILL_CONTINUITY_SUFFIXES: frozenset[str] = frozenset({".3mf", ".stl", ".obj"})
_UI_FOCUS_FIELDS: tuple[str, ...] = (
    "active_tab",
    "selected_path",
    "output_path",
    "target_printer",
    "status",
    "revert_count",
    "defect_count",
    "view_mode",
)

ACCENT = theme.ACCENT
STYLE = theme.STYLE
PAINT_BY_POSITION = "Place paint by position if needed (.3mf)"
PAINT_BY_POSITION_NOTE = "Reprojected Bambu paint_color"  # how paint_transfer reports its use


def configure_logging(log_dir: Path | None = None) -> Path | None:
    """Configure rotating logging to ~/Library/Logs/Fettle/launcher.log, failing open if unwritable."""
    folder = Path(log_dir) if log_dir is not None else DEFAULT_LOG_DIR
    log_file = folder / "launcher.log"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        resolved = str(log_file.resolve())
        for handler in LOG.handlers:
            if getattr(handler, "baseFilename", None) == resolved:
                return log_file
        handler = RotatingFileHandler(
            log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        LOG.setLevel(logging.INFO)
        LOG.addHandler(handler)
        return log_file
    except OSError:
        return None


def _same_path(a: Path | str | None, b: Path | str | None) -> bool:
    if a is None or b is None:
        return False
    pa, pb = Path(a), Path(b)
    try:
        return pa.resolve() == pb.resolve()
    except OSError:
        return pa.absolute() == pb.absolute()


def _child_env() -> dict[str, str]:
    cleaner = getattr(stomata_workload, "clean_subprocess_env", None)
    if callable(cleaner):
        return cleaner()
    return dict(os.environ)


def find_app_bundle(app_key: str) -> Path | None:
    """Return the installed macOS .app bundle Path for a Maker Suite / slicer app, or None."""
    entry = MAKER_SUITE_APPS.get(app_key)
    if entry is None:
        return None
    bundle = entry[1]
    if bundle.is_dir():
        return bundle
    if app_key == "bambu" and bambu_prepare.BAMBU_STUDIO.is_file():
        return bambu_prepare.BAMBU_STUDIO
    return None


def reveal_in_finder(target: str | Path) -> bool:
    """Highlight a file in Finder via `open -R` on macOS, falling back to folder open."""
    tpath = Path(target)
    if not tpath.exists():
        return False
    if sys.platform == "darwin" and tpath.is_file():
        try:
            subprocess.Popen(["open", "-R", str(tpath)], env=_child_env())
            return True
        except OSError:
            pass
    folder = tpath.parent if tpath.is_file() else tpath
    return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))


def _fallback_app_supports_extension(app_path: Path, ext: str) -> bool:
    norm = str(ext or "").strip().lower().lstrip(".")
    if not norm or not app_path.exists():
        return False
    bundle = app_path
    if bundle.is_file():
        for parent in bundle.parents:
            if parent.suffix.lower() == ".app" and parent.is_dir():
                bundle = parent
                break
    plist_path = bundle / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return bundle.is_dir()
    try:
        with plist_path.open("rb") as fh:
            data = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    for dt in data.get("CFBundleDocumentTypes") or ():
        if not isinstance(dt, dict):
            continue
        for item in dt.get("CFBundleTypeExtensions") or ():
            s = str(item or "").strip().lower().lstrip(".")
            if s in ("*", "****") or s == norm:
                return True
    return False


def _app_supports_extension(app_path: Path | None, ext: str) -> bool:
    """Return True if app_path exists and accepts ext per Info.plist (allowing empty fixture dirs)."""
    if app_path is None or not ext:
        return False
    if shared_attention is not None and hasattr(shared_attention, "app_supports_extension"):
        try:
            return bool(shared_attention.app_supports_extension(app_path, ext))
        except Exception:
            LOG.debug("app_supports_extension failed for %s (%s)", app_path, ext, exc_info=True)
    return _fallback_app_supports_extension(Path(app_path), ext)


def find_zeronine_cli(app_path: Path | None = None) -> Path | None:
    """Locate the installed ZeroNine CLI (`zeronine open <target>`) for external .3mf/.stl handoffs."""
    candidates: list[Path] = [Path.home() / ".local" / "bin" / "zeronine"]
    which_path = shutil.which("zeronine")
    if which_path:
        candidates.append(Path(which_path))
    if app_path is not None:
        plist_path = Path(app_path) / "Contents" / "Info.plist"
        if plist_path.is_file():
            try:
                with plist_path.open("rb") as fh:
                    data = plistlib.load(fh)
                if isinstance(data, dict) and data.get("ZeroNineRoot"):
                    candidates.append(Path(str(data["ZeroNineRoot"])) / ".venv" / "bin" / "zeronine")
            except (OSError, plistlib.InvalidFileException, ValueError):
                pass
    for cand in candidates:
        try:
            if cand.is_file() and os.access(cand, os.X_OK):
                return cand
        except OSError:
            continue
    return None


def open_in_zeronine_cli(cli_path: Path, target: str | Path) -> bool:
    """Open an external .3mf/.stl file in ZeroNine.app via its supported `zeronine open` CLI."""
    tpath = Path(target)
    if not tpath.is_file() or tpath.suffix.lower() not in ZERONINE_CLI_EXTENSIONS:
        return False
    try:
        subprocess.Popen([str(cli_path), "open", str(tpath)], env=_child_env())
        return True
    except OSError as exc:
        LOG.warning("Failed to open %s via ZeroNine CLI %s: %s", tpath, cli_path, exc)
        return False


def _extract_defect_markers(validation) -> list[dict]:
    """Extract normalized JSON-safe 3D defect marker dicts from a HealResult.validation payload."""
    extractor = getattr(mesh_preview, "extract_defect_markers", None)
    if callable(extractor):
        try:
            raw = extractor(validation)
            if isinstance(raw, list):
                return [dict(m) for m in raw if isinstance(m, dict)]
        except Exception:
            LOG.debug("mesh_preview.extract_defect_markers failed", exc_info=True)
    if not isinstance(validation, dict):
        return []
    raw_items: list = []
    top = validation.get("defect_markers")
    if isinstance(top, list) and top:
        raw_items.extend(top)
    else:
        for res in validation.get("resources") or ():
            if isinstance(res, dict) and isinstance(res.get("defect_markers"), list):
                raw_items.extend(res["defect_markers"])
    markers: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        try:
            x = float(item["x"])
            y = float(item["y"])
            z = float(item["z"])
        except (KeyError, TypeError, ValueError):
            continue
        marker = dict(item)
        marker["x"] = x
        marker["y"] = y
        marker["z"] = z
        marker["kind"] = str(item.get("kind") or "defect")
        markers.append(marker)
    return markers


def _row_defect_count(row: "FileRow | None") -> int | None:
    if row is None:
        return None
    active = sum(
        1 for m in row.defect_markers
        if not str(m.get("kind") or "").startswith("fixed_")
    )
    if active > 0:
        return active
    if row._status.text() == "done":
        return 0
    return None


def open_in_app(app_path: Path, target: str | Path) -> bool:
    """Launch an installed macOS app bundle with target file when Info.plist accepts its extension."""
    tpath = Path(target)
    if not tpath.exists():
        return False
    ext = tpath.suffix.lower()
    if ext and not _app_supports_extension(app_path, ext):
        LOG.warning("Refused to open unsupported %s in %s", tpath, app_path)
        return False
    try:
        subprocess.Popen(["open", "-a", str(app_path), str(tpath)], env=_child_env())
        return True
    except OSError as exc:
        LOG.warning("Failed to open %s in %s: %s", tpath, app_path, exc)
        return False


def read_bundle_receipt() -> tuple[Path | None, dict]:
    """Read Contents/Resources/bundle-receipt.json when running from a bundled Fettle.app."""
    candidates: list[Path] = []
    override = os.environ.get("FETTLE_BUNDLE_RECEIPT", "").strip()
    if override:
        candidates.append(Path(override).expanduser())
    for anchor in (Path(sys.executable).resolve(), Path(__file__).resolve()):
        for parent in anchor.parents:
            if parent.name == "Contents":
                candidates.append(parent / "Resources" / "bundle-receipt.json")
            elif parent.name == "Resources":
                candidates.append(parent / "bundle-receipt.json")
    seen: set[Path] = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return path, data
            except (OSError, ValueError):
                return path, {}
    return None, {}


def _probe_stomata_safe() -> dict:
    probe = getattr(stomata_workload, "probe_status", None)
    if callable(probe):
        try:
            res = probe()
            if isinstance(res, dict):
                return res
        except Exception as exc:
            return {"reachable": False, "url": stomata_workload.DEFAULT_BRIDGE_URL,
                    "active_count": 0, "detail": str(exc)}
    return {
        "reachable": False,
        "url": getattr(stomata_workload, "DEFAULT_BRIDGE_URL", "http://127.0.0.1:7423"),
        "active_count": 0,
        "detail": "Passive probe unavailable",
    }


class HealWorker(QThread):
    progress = pyqtSignal(str, bool, str, str, str, object)

    def __init__(self, paths, blender, strip_floaters, fix_bambu=False, reproject_paint=False):
        super().__init__()
        self.paths = paths
        self.blender = blender
        self.strip_floaters = strip_floaters
        self.fix_bambu = bool(fix_bambu)
        self.reproject_paint = bool(reproject_paint)

    def run(self):
        # Share one Stomata lease across a multi-file batch so file #2..N pay zero extra admission wait.
        batch_lease = (
            stomata_workload.workload_lease(app="fettle", job="blender-mesh", est_ram_gb=2.5, async_release=True)
            if len(self.paths) > 1
            else None
        )
        if batch_lease is not None:
            batch_lease.__enter__()
        try:
            for path in self.paths:
                try:
                    kwargs = {"blender": self.blender, "strip_floaters": self.strip_floaters}
                    if self.fix_bambu and str(path).lower().endswith(".3mf"):
                        kwargs["fix_bambu"] = True
                    if self.reproject_paint and str(path).lower().endswith(".3mf"):
                        kwargs["reproject_paint"] = True
                    r = heal_file(path, **kwargs)
                except Exception as e:
                    LOG.exception("Mesh healing failed for %s", path)
                    self.progress.emit(path, False, "error", str(e), "", None)
                    continue
                markers = _extract_defect_markers(getattr(r, "validation", None))
                if r.ok:
                    detail = f"{r.vertices:,}v  {r.faces:,}f"
                    tip = f"Validated closed mesh: {r.output}"
                    if r.notes:
                        tip += "\n" + "\n".join(r.notes)
                    if r.floaters_removed:
                        tip += f"\nRemoved {r.floaters_removed} floating piece(s)"
                    rep = repair_report.completed(r)
                    if markers:
                        rep = dict(rep)
                        rep["defect_markers"] = markers
                    self.progress.emit(path, True, detail, tip, str(r.output or ""), rep)
                else:
                    rep = {"defect_markers": markers} if markers else None
                    self.progress.emit(path, False, (r.reason or "failed")[:30], r.reason or "", "", rep)
        finally:
            if batch_lease is not None:
                batch_lease.__exit__(None, None, None)


class FileRow(QFrame):
    removed = pyqtSignal(object)
    selected = pyqtSignal(object)

    def __init__(self, path):
        super().__init__()
        self.path = path
        self.output = ""
        self.repair_report = {"phase": "queued"}
        self.defect_markers: list[dict] = []
        self._run_sig: tuple[int, int] | None = None  # source as it was when its repair started
        self._run_opts: tuple | None = None           # repair options that run used
        self._selected = False
        self._apply_frame_style()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 10, 8)

        name = QLabel(os.path.basename(path))
        name.setStyleSheet(f"color: {theme.TEXT_PRIMARY}; border: none;")
        name.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row.addWidget(name)

        self._detail = QLabel("")
        apply_tabular_to_widget(self._detail)
        self._detail.setStyleSheet(f"color: {theme.TEXT_MUTED}; font-size: 11px; min-width: 130px; border: none;")
        self._detail.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self._detail)

        self._status = QLabel("")
        apply_tabular_to_widget(self._status)
        self._show_queued()
        self._status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(self._status)

        rm = QPushButton("×")
        rm.setObjectName("clear")
        rm.setCursor(Qt.CursorShape.PointingHandCursor)
        rm.clicked.connect(lambda: self.removed.emit(self))
        row.addWidget(rm)

    def _apply_frame_style(self):
        border = ACCENT if self._selected else theme.BORDER_HAIRLINE
        bg = theme.BG_CARD_ACTIVE if self._selected else theme.BG_CARD
        self.setStyleSheet(f"QFrame {{ background: {bg}; border: 1px solid {border}; border-radius: 6px; }}")

    def set_selected(self, flag: bool):
        self._selected = bool(flag)
        self._apply_frame_style()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self)
        super().mousePressEvent(event)

    def handoff_path(self) -> Path | None:
        for candidate in (self.output, self.path):
            if candidate and Path(candidate).is_file():
                return Path(candidate)
        return None

    def _show_queued(self):
        self._status.setText("queued")
        self._status.setStyleSheet(f"color: {theme.TEXT_MUTED}; min-width: 70px; border: none;")

    def source_changed(self) -> bool:
        """True when the source was saved again after its last repair started."""
        return _file_changed(Path(self.path), self._run_sig)

    def requeue(self):
        """Forget the last result so the next Heal & Fix reads the source again."""
        self.output = ""
        self.repair_report = {"phase": "queued"}
        self.defect_markers = []
        self._detail.setText("")
        self.setToolTip("")
        self._show_queued()

    def set_running(self, options: tuple | None = None):
        self._run_sig = _file_signature(Path(self.path))
        self._run_opts = options
        self.repair_report = {"phase": "working"}
        self.defect_markers = []
        self._status.setText("healing...")
        self._status.setStyleSheet(f"color: {theme.ACCENT}; min-width: 70px; border: none;")

    def set_done(self, detail, tip="", output="", report=None, defect_markers=None):
        markers: list[dict] = []
        clean_report = report
        if isinstance(report, dict) and "defect_markers" in report:
            raw_m = report.get("defect_markers")
            if isinstance(raw_m, list):
                markers = [dict(m) for m in raw_m if isinstance(m, dict)]
            clean_report = {k: v for k, v in report.items() if k != "defect_markers"}
        if defect_markers is not None:
            markers = [dict(m) for m in defect_markers if isinstance(m, dict)]
        self.defect_markers = markers
        self.repair_report = clean_report or {"phase": "unverified"}
        self._status.setText("done")
        self._status.setStyleSheet(f"color: {theme.GOOD}; min-width: 70px; border: none;")
        self._detail.setText(detail)
        if output:
            self.output = str(output)
        self.setToolTip(tip)

    def set_error(self, detail, tip="", defect_markers=None):
        self.repair_report = {"phase": "failed"}
        self.defect_markers = [dict(m) for m in (defect_markers or []) if isinstance(m, dict)]
        self._status.setText("error")
        self._status.setStyleSheet(f"color: {theme.BAD}; min-width: 70px; border: none;")
        self._detail.setText(detail)
        self.setToolTip(tip)

    def is_done(self):
        return self._status.text() in ("done", "error")


class DiagnosticsDialog(QDialog):
    """Maker Suite Settings & Diagnostics inspector for Fettle."""

    def __init__(self, app_window: "App", parent=None):
        super().__init__(parent or app_window)
        self._app = app_window
        self.setWindowTitle("Fettle — Settings & Diagnostics")
        self.resize(650, 520)
        self.setStyleSheet(STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(12)

        hdr = QLabel("Settings & Diagnostics")
        hdr.setStyleSheet(f"font-size: 17px; font-weight: 600; color: {theme.ACCENT_HI};")
        layout.addWidget(hdr)

        self._form_card = QFrame()
        self._form_card.setObjectName("card")
        self._form = QFormLayout(self._form_card)
        self._form.setContentsMargins(14, 12, 14, 12)
        self._form.setSpacing(7)
        self._fields: dict[str, QLabel] = {}
        for key, title in (
            ("version", "Version"),
            ("bundle", "Bundle"),
            ("python", "Python"),
            ("stomata", "Stomata (:7423)"),
            ("local_model", "Local model (CultivarBar)"),
            ("mcp", "MCP & Agent CLI"),
            ("blender", "Blender"),
            ("bambu", "Bambu Studio"),
            ("apps", "Maker Suite apps"),
            ("logs", "Log file"),
        ):
            lbl = QLabel("")
            lbl.setWordWrap(True)
            apply_tabular_to_widget(lbl)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self._fields[key] = lbl
            self._form.addRow(QLabel(title, objectName="muted"), lbl)
        layout.addWidget(self._form_card, 1)

        btns = QHBoxLayout()
        self.open_logs_btn = QPushButton("Open Log Folder")
        self.open_logs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_logs_btn.clicked.connect(self._open_log_folder)
        btns.addWidget(self.open_logs_btn)

        self.refresh_btn = QPushButton("Refresh Status")
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.clicked.connect(self._refresh)
        btns.addWidget(self.refresh_btn)

        btns.addStretch()
        close_btn = QPushButton("Close")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.accept)
        btns.addWidget(close_btn)
        layout.addLayout(btns)

        self.populate()

    def populate(self):
        receipt_path, receipt = read_bundle_receipt()
        ver = str(receipt.get("version") or __version__)
        commit = str(receipt.get("source_commit") or "")
        dirty = " (dirty)" if receipt.get("source_dirty") else ""
        ver_text = f"Fettle {ver}" + (f" · commit {commit[:10]}{dirty}" if commit else " (source checkout)")
        self._fields["version"].setText(ver_text)

        if receipt_path is not None and receipt:
            bid = receipt.get("bundle_id", "com.aaronmontgomery.fettle")
            built = receipt.get("built_at", "")
            macho = receipt.get("macho_count")
            audited = receipt.get("external_links_audited")
            bits = [str(bid)]
            if built:
                bits.append(f"built {built}")
            if macho is not None:
                bits.append(f"{macho} Mach-Os")
            if audited:
                bits.append("0 external dylibs audited")
            self._fields["bundle"].setText(" · ".join(bits))
        else:
            self._fields["bundle"].setText("Running outside bundled Fettle.app")

        py_ver = receipt.get("python_version") or platform.python_version()
        self._fields["python"].setText(f"{py_ver} ({sys.executable})")

        st = self._app._stomata_status
        detail = st.get("detail") or ("Connected" if st.get("reachable") else "Unavailable")
        url = st.get("url") or stomata_workload.resolve_bridge_url()
        self._fields["stomata"].setText(f"{detail} · {url}")

        lm = local_model.resolve_model_default(timeout=0.5)
        if lm.get("reachable") and lm.get("selection"):
            sel = lm["selection"]
            rev = str(sel.get("revision") or "")[:10]
            self._fields["local_model"].setText(
                f"{sel.get('label') or sel.get('model')} ({lm.get('source')}, rev {rev}) · {lm.get('router_url')}"
            )
        else:
            self._fields["local_model"].setText(lm.get("error") or "Unavailable (CultivarBar offline)")
        self._fields["mcp"].setText(
            f"fettle mcp --slice slm ({mcp_server.slm_schema_bytes()} B) | --slice full | fettle tool"
        )

        self._fields["blender"].setText(str(self._app._blender) if self._app._blender else "Not found")
        bambu = find_app_bundle("bambu")
        self._fields["bambu"].setText(str(bambu) if bambu else "Not found")

        found_apps = [
            f"{MAKER_SUITE_APPS[k][0]} ({p})"
            for k in ("kerf", "splinter", "chromophore", "zeronine")
            if (p := find_app_bundle(k)) is not None
        ]
        self._fields["apps"].setText(", ".join(found_apps) if found_apps else "None detected in /Applications")
        self._fields["logs"].setText(str(self._app._log_file or (DEFAULT_LOG_DIR / "launcher.log")))

    def _refresh(self):
        self._app.refresh_status()
        self.populate()

    def _open_log_folder(self):
        log_path = self._app._log_file or (DEFAULT_LOG_DIR / "launcher.log")
        folder = log_path.parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


class DropZone(QLabel):
    files_dropped = pyqtSignal(list)

    def __init__(self):
        super().__init__("Drop STL / 3MF / OBJ / PLY / GLB / glTF to repair, or .maquette.zip to review paint")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.setAcceptDrops(True)
        self.setMinimumHeight(96)
        self._update_style(False)

    def _update_style(self, active):
        border = ACCENT if active else theme.BORDER_STRONG
        color = theme.ACCENT_HI if active else theme.TEXT_MUTED
        bg = theme.ACCENT_BG if active else theme.BG_CARD
        self.setStyleSheet(
            f"QLabel {{ border: 1.5px dashed {border}; border-radius: 8px; "
            f"color: {color}; background: {bg}; padding: 20px; font-size: 13px; }}"
        )

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self._update_style(True)

    def dragLeaveEvent(self, event):
        self._update_style(False)

    def dropEvent(self, event):
        self._update_style(False)
        paths = [
            u.toLocalFile() for u in event.mimeData().urls()
            if u.isLocalFile()
        ]
        if paths:
            self.files_dropped.emit(paths)


class _HealTabWidget(QWidget):
    """Heal mesh tab container that accepts mesh drops anywhere on the preview or queue."""

    files_dropped = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)

    @staticmethod
    def _supported_paths(mime_data) -> list[str]:
        if not mime_data or not mime_data.hasUrls():
            return []
        out: list[str] = []
        for url in mime_data.urls():
            if not url.isLocalFile():
                continue
            local = url.toLocalFile()
            if os.path.splitext(local)[1].lower() in SUPPORTED or local.lower().endswith(".maquette.zip"):
                out.append(local)
        return out

    def dragEnterEvent(self, event):
        if self._supported_paths(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        paths = self._supported_paths(event.mimeData())
        if paths:
            self.files_dropped.emit(paths)
            event.acceptProposedAction()
            return
        super().dropEvent(event)


class App(QMainWindow):
    stomata_probed = pyqtSignal(dict)

    def __init__(self, *, probe_stomata: bool | None = None, log_file: Path | None = None):
        super().__init__()
        self.setWindowTitle("Fettle")
        self.resize(1120, 760)
        self.setMinimumSize(880, 620)
        self.setStyleSheet(STYLE)
        self._rows: list[FileRow] = []
        self._selected_row: FileRow | None = None
        self._previewed_path: Path | None = None
        self._worker = None
        self._log_file: Path | None = log_file
        self._last_bambu_focus: dict = {}
        self._bambu_worker_active = False
        self._bambu_worker_label = ""
        self._ui_ready = False
        self._last_tab_index: int = 0
        self._last_non_heal_tab: int = 0
        self._syncing_tab_continuity: bool = False
        self._active_project_path: Path | None = None
        self._active_project_origin: str = ""
        self._active_project_rev: int = 0
        self._tab_project_rev: dict[int, int] = {0: 0, 1: 0, 2: 0}
        self._stomata_status: dict = {
            "reachable": False,
            "url": stomata_workload.resolve_bridge_url(),
            "active_count": 0,
            "detail": "Checking…",
            "host": "",
            "schema": "",
        }
        try:
            self._blender, note = find_blender(), ""
        except BlenderNotFound as e:
            self._blender, note = None, str(e)
        self._build_ui()
        self._tabs.currentChanged.connect(self._on_tab_changed)
        if hasattr(self.fill_panel, "ui_focus_changed"):
            self.fill_panel.ui_focus_changed.connect(self._on_fill_focus_changed)
        if hasattr(self.bambu_panel, "ui_focus_changed"):
            self.bambu_panel.ui_focus_changed.connect(self._on_bambu_focus_changed)
        if hasattr(self.bambu_panel, "worker_state_changed"):
            self.bambu_panel.worker_state_changed.connect(self._on_bambu_worker_changed)
        self._publish_repair_status()
        self._build_menus()
        self._note.setText(note)
        self._note.setVisible(bool(note))
        self._heal_btn.setEnabled(self._blender is not None)
        self.stomata_probed.connect(self._apply_stomata_status)
        self._update_local_status_pills()
        self._update_handoff_bar()
        self._ui_ready = True
        self._publish_ui_focus()
        self._sync_instrument_and_sweep()

        self._status_timer = QTimer(self)
        self._status_timer.setInterval(30_000)
        self._status_timer.timeout.connect(self.refresh_status_async)
        auto_probe = (
            probe_stomata
            if probe_stomata is not None
            else (os.environ.get("QT_QPA_PLATFORM") != "offscreen")
        )
        if auto_probe:
            QTimer.singleShot(120, self.refresh_status_async)
            self._status_timer.start()

    def _set_pill(self, btn: QPushButton, text: str, cls: str, tip: str):
        btn.setText(text)
        btn.setToolTip(tip)
        if btn.property("class") != cls:
            btn.setProperty("class", cls)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _update_local_status_pills(self):
        if self._blender:
            self._set_pill(self._pill_blender, "● Blender", "pillOk", f"Blender ready: {self._blender}")
        else:
            self._set_pill(self._pill_blender, "● Blender", "pillWarn", "Blender not found — click for Diagnostics")
        bambu = find_app_bundle("bambu")
        if bambu:
            self._set_pill(self._pill_bambu, "● Bambu", "pillOk", f"Bambu Studio ready: {bambu}")
        else:
            self._set_pill(self._pill_bambu, "● Bambu", "pillWarn", "Bambu Studio not found — click for Diagnostics")

    def _apply_stomata_status(self, st: dict):
        self._stomata_status = dict(st)
        reachable = bool(st.get("reachable"))
        active = int(st.get("active_count", 0) or 0)
        url = st.get("url") or stomata_workload.resolve_bridge_url()
        detail = st.get("detail") or ("Connected" if reachable else "Unavailable")
        if reachable:
            label = f"● Stomata ({active})" if active else "● Stomata"
            self._set_pill(self._pill_stomata, label, "pillOk", f"Stomata: {detail} ({url})")
        else:
            self._set_pill(self._pill_stomata, "● Stomata", "pillMuted", f"Stomata: {detail} ({url})")

    def refresh_status(self):
        """Synchronously probe Stomata and local toolchain readiness, updating header pills."""
        self._update_local_status_pills()
        self._apply_stomata_status(_probe_stomata_safe())
        self._update_handoff_bar()

    def refresh_status_async(self):
        """Run passive Stomata probe off the UI thread so startup and UI never block."""
        self._update_local_status_pills()

        def _worker():
            res = _probe_stomata_safe()
            try:
                self.stomata_probed.emit(res)
            except RuntimeError:
                return

        threading.Thread(target=_worker, name="fettle-stomata-probe", daemon=True).start()

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        hdr_frame = QFrame()
        hdr_frame.setObjectName("headerBar")
        hdr = QHBoxLayout(hdr_frame)
        hdr.setContentsMargins(18, 8, 18, 8)
        hdr.setSpacing(8)
        title = QLabel("Fettle")
        title.setStyleSheet(f"font-size: 22px; font-weight: 700; color: {theme.ACCENT_HI}; letter-spacing: -0.2px;")
        sub = QLabel("Mesh repair · A1 & H2C workbench")
        sub.setObjectName("muted")
        hdr.addWidget(title)
        hdr.addSpacing(8)
        hdr.addWidget(sub)
        hdr.addSpacing(10)

        self._pill_stomata = QPushButton("● Stomata")
        self._pill_blender = QPushButton("● Blender")
        self._pill_bambu = QPushButton("● Bambu")
        for pill in (self._pill_stomata, self._pill_blender, self._pill_bambu):
            pill.setProperty("class", "pillMuted")
            apply_tabular_to_widget(pill)
            pill.setCursor(Qt.CursorShape.PointingHandCursor)
            pill.clicked.connect(self._show_diagnostics)
            hdr.addWidget(pill)
        hdr.addStretch()

        self._cmd_palette_btn = QPushButton("Commands  ⌘K")
        self._cmd_palette_btn.setProperty("class", "kbdChip")
        apply_tabular_to_widget(self._cmd_palette_btn)
        self._cmd_palette_btn.setToolTip("Open Command Palette (⌘K)")
        self._cmd_palette_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cmd_palette_btn.clicked.connect(self.open_command_palette)
        hdr.addWidget(self._cmd_palette_btn)

        btn_latest = QPushButton("Latest from Bambu")
        btn_latest.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_latest.clicked.connect(self._header_latest)
        hdr.addWidget(btn_latest)

        btn_3mf = QPushButton("Open 3MF…")
        btn_3mf.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_3mf.clicked.connect(self._header_choose_3mf)
        hdr.addWidget(btn_3mf)

        btn_mesh = QPushButton("Open meshes…")
        btn_mesh.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_mesh.clicked.connect(self._browse)
        hdr.addWidget(btn_mesh)
        outer.addWidget(hdr_frame)

        self.instrument_bar = InstrumentBar(self)
        outer.addWidget(self.instrument_bar)
        self.sweep_bar = HealSweepBar(self)
        outer.addWidget(self.sweep_bar)

        self._tabs = QTabWidget()
        heal_page = _HealTabWidget()
        heal_page.files_dropped.connect(lambda ps: self._add_files(ps, switch_to_fill=False))
        self._build_heal_tab(heal_page)
        self.fill_panel = FillPanel(on_send_to_bambu=self._send_to_bambu, on_send_to_heal=self._send_to_heal)
        self._tabs.addTab(heal_page, "Heal mesh")
        self._tabs.addTab(self.fill_panel, "Fill plate")
        self.bambu_panel = BambuPanel(on_send_to_fill=self._send_to_fill, on_send_to_heal=self._send_to_heal)
        self._tabs.addTab(self.bambu_panel, "Prepare for Bambu")
        outer.addWidget(self._tabs, 1)

    def _build_menus(self):
        bar = self.menuBar()
        file_menu = bar.addMenu("File")

        about_act = QAction("About Fettle", self)
        about_act.setMenuRole(QAction.MenuRole.AboutRole)
        about_act.triggered.connect(self._show_about)
        file_menu.addAction(about_act)

        self._diag_action = QAction("Settings & Diagnostics…", self)
        self._diag_action.setMenuRole(QAction.MenuRole.PreferencesRole)
        self._diag_action.setShortcut(QKeySequence("Ctrl+,"))
        self._diag_action.triggered.connect(self._show_diagnostics)
        file_menu.addAction(self._diag_action)

        open_act = QAction("Open…", self)
        open_act.setShortcut(QKeySequence.StandardKey.Open)
        open_act.triggered.connect(self._open_active)
        file_menu.addAction(open_act)
        self._paint_review_action = QAction("Maquette Paint Review…", self)
        self._paint_review_action.triggered.connect(self._review_paint)
        file_menu.addAction(self._paint_review_action)
        self._model_action = QAction("Import Maquette Model…", self)
        self._model_action.triggered.connect(self._import_model)
        file_menu.addAction(self._model_action)

        self._reload_action = QAction("Reload File", self)
        self._reload_action.setShortcut(QKeySequence("Ctrl+R"))
        self._reload_action.triggered.connect(self._reload_active)
        file_menu.addAction(self._reload_action)

        self._latest_action = QAction("Latest from Bambu", self)
        self._latest_action.setShortcut(QKeySequence("Ctrl+Shift+R"))
        self._latest_action.triggered.connect(self._header_latest)
        file_menu.addAction(self._latest_action)

        save_act = QAction("Run Active Action…", self)
        save_act.setShortcut(QKeySequence.StandardKey.Save)
        save_act.triggered.connect(self._run_active)
        file_menu.addAction(save_act)

        file_menu.addSeparator()
        close_act = QAction("Close Window", self)
        close_act.setShortcut(QKeySequence.StandardKey.Close)
        close_act.triggered.connect(self.close)
        file_menu.addAction(close_act)

        edit_menu = bar.addMenu("Edit")
        for label, key, slot in (
            ("Undo", QKeySequence.StandardKey.Undo, "undo"),
            ("Redo", QKeySequence.StandardKey.Redo, "redo"),
            (None, None, None),
            ("Cut", QKeySequence.StandardKey.Cut, "cut"),
            ("Copy", QKeySequence.StandardKey.Copy, "copy"),
            ("Paste", QKeySequence.StandardKey.Paste, "paste"),
            ("Select All", QKeySequence.StandardKey.SelectAll, "selectAll"),
        ):
            if label is None:
                edit_menu.addSeparator()
                continue
            act = QAction(label, self)
            act.setShortcut(key)
            act.triggered.connect(lambda _=False, s=slot: self._edit_focus(s))
            edit_menu.addAction(act)

        view_menu = bar.addMenu("View")
        for idx, (label, shortcut) in enumerate((
            ("Heal Mesh", "Ctrl+1"),
            ("Fill Plate", "Ctrl+2"),
            ("Prepare for Bambu", "Ctrl+3"),
        )):
            act = QAction(label, self)
            act.setShortcut(QKeySequence(shortcut))
            act.triggered.connect(lambda _=False, i=idx: self._tabs.setCurrentIndex(i))
            view_menu.addAction(act)
        view_menu.addSeparator()
        self._palette_action = QAction("Command Palette…", self)
        self._palette_action.setShortcut(QKeySequence("Ctrl+K"))
        self._palette_action.triggered.connect(self.open_command_palette)
        view_menu.addAction(self._palette_action)

    def _show_about(self):
        _, receipt = read_bundle_receipt()
        ver = receipt.get("version") or __version__
        QMessageBox.about(
            self,
            "About Fettle",
            f"Fettle {ver} (Maker Suite)\n\n"
            "Manifold mesh repair, build-plate filling, multi-part 3MF assembly, "
            "and Bambu Studio project preparation for Bambu Lab A1 and H2C.",
        )

    def _show_diagnostics(self):
        dlg = DiagnosticsDialog(self, self)
        dlg.exec()

    def _edit_focus(self, slot_name: str):
        focus = QApplication.focusWidget()
        fn = getattr(focus, slot_name, None) if focus is not None else None
        if callable(fn):
            fn()

    def _run_active(self):
        cur = self._tabs.currentWidget()
        if cur is self.bambu_panel:
            if self.bambu_panel.build_btn.isEnabled():
                self.bambu_panel.prepare()
        elif cur is self.fill_panel:
            if self.fill_panel._fill_btn.isEnabled():
                self.fill_panel.fill()
        elif self._heal_btn.isEnabled():
            self._heal_all()

    def _build_heal_tab(self, heal_page: QWidget):
        page_layout = QVBoxLayout(heal_page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        split = QSplitter(Qt.Orientation.Horizontal)
        page_layout.addWidget(split, 1)

        sidebar = QWidget()
        sidebar.setObjectName("inspector")
        sidebar.setMinimumWidth(338)
        sidebar.setMaximumWidth(396)
        side_col = QVBoxLayout(sidebar)
        side_col.setContentsMargins(20, 18, 20, 18)
        side_col.setSpacing(12)

        src_hdr = QHBoxLayout()
        sec_in = QLabel("MESH SOURCES")
        sec_in.setObjectName("section")
        src_hdr.addWidget(sec_in)
        src_hdr.addStretch()
        self._heal_latest_btn = QPushButton("Latest from Bambu")
        self._heal_latest_btn.setObjectName("clear")
        self._heal_latest_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._heal_latest_btn.setToolTip("Load Bambu Studio's most recent .3mf into Heal mesh for 3D preview and repair")
        self._heal_latest_btn.clicked.connect(self._heal_use_latest)
        src_hdr.addWidget(self._heal_latest_btn)
        side_col.addLayout(src_hdr)

        self._drop = DropZone()
        self._drop.files_dropped.connect(lambda ps: self._add_files(ps, switch_to_fill=False))
        side_col.addWidget(self._drop)

        browse = QPushButton("Browse mesh files…")
        browse.setCursor(Qt.CursorShape.PointingHandCursor)
        browse.clicked.connect(self._browse)
        side_col.addWidget(browse)

        from_maquette = QHBoxLayout()
        from_maquette.addWidget(QLabel("MAQUETTE", objectName="section"))
        from_maquette.addStretch()
        self._geometry_btn = QPushButton("Geometry…")
        self._geometry_btn.setToolTip("Check GLB axes, freeze a frame or open a project’s original placed STL")
        self._geometry_btn.clicked.connect(self._import_model)
        self._paint_btn = QPushButton("Paint…")
        self._paint_btn.setToolTip("Inspect saved paint or prepare an editable H2C plate")
        self._paint_btn.clicked.connect(self._review_paint)
        for button in (self._geometry_btn, self._paint_btn):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            from_maquette.addWidget(button)
        side_col.addLayout(from_maquette)

        sec_opts = QLabel("REPAIR OPTIONS")
        sec_opts.setObjectName("section")
        side_col.addWidget(sec_opts)

        self._fix_bambu = QCheckBox("Also fix Bambu presets && overhangs (.3mf)")
        self._fix_bambu.setChecked(True)
        self._fix_bambu.setToolTip(
            "For Bambu Studio .3mf projects, refresh stale templates (0 reverts) and "
            "upgrade tight tree supports to tree_hybrid in the same <5s repair pass."
        )
        side_col.addWidget(self._fix_bambu)

        self._paint_by_position = QCheckBox(PAINT_BY_POSITION)
        self._paint_by_position.setToolTip(
            "Painted projects are refused when a repair cannot carry every painted triangle over "
            "exactly. Tick this to place the colors by height band or nearest face instead. "
            "A color can cross a thin wall or an edge, so check the result before printing."
        )
        if importlib.util.find_spec("numpy") is None:
            self._paint_by_position.setEnabled(False)
            self._paint_by_position.setToolTip("This option needs NumPy (object-healer[manifold]).")
        side_col.addWidget(self._paint_by_position)

        self._strip = QCheckBox("Strip floating pieces first (raw scans)")
        if not floaters.available():
            self._strip.setEnabled(False)
            self._strip.setToolTip(floaters.MISSING_EXTRA.replace("--strip-floaters", "This option"))
        side_col.addWidget(self._strip)

        self._run_notes: dict[str, tuple[str, str]] = {}  # path: (message, color) from the last batch
        self._note = QLabel("")
        self._note.setWordWrap(True)
        self._note.setStyleSheet(f"color: {theme.BAD}; font-size: 12px;")
        side_col.addWidget(self._note)
        side_col.addStretch()

        self._heal_btn = QPushButton("Heal && Fix (<5s)")
        self._heal_btn.setObjectName("heal")
        self._heal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._heal_btn.clicked.connect(self._heal_all)
        side_col.addWidget(self._heal_btn)
        split.addWidget(sidebar)

        stage = QWidget()
        root = QVBoxLayout(stage)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(10)

        vsplit = QSplitter(Qt.Orientation.Vertical)
        self.heal_preview = MeshPreviewWidget(title="MESH PREVIEW", plate_mode=False)
        self.heal_preview.view_mode_changed.connect(self._on_heal_view_changed)
        vsplit.addWidget(self.heal_preview)

        queue_box = QWidget()
        q_col = QVBoxLayout(queue_box)
        q_col.setContentsMargins(0, 6, 0, 0)
        q_col.setSpacing(8)

        q_hdr = QHBoxLayout()
        q_title = QLabel("Repair queue")
        q_title.setStyleSheet("font-size: 17px; font-weight: 600;")
        q_hdr.addWidget(q_title)
        q_hdr.addStretch()
        clear = QPushButton("Clear done")
        clear.setObjectName("clear")
        clear.setCursor(Qt.CursorShape.PointingHandCursor)
        clear.clicked.connect(self._clear_done)
        q_hdr.addWidget(clear)
        q_col.addLayout(q_hdr)

        q_sub = QLabel("Healed copies are written beside the originals with manifold geometry verified.",
                       objectName="muted")
        q_col.addWidget(q_sub)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_widget = QWidget()
        self._list_layout = QVBoxLayout(self._list_widget)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(6)
        self._list_layout.addStretch()
        scroll.setWidget(self._list_widget)
        q_col.addWidget(scroll, 1)

        vsplit.addWidget(queue_box)
        vsplit.setSizes([310, 220])
        vsplit.setStretchFactor(0, 3)
        vsplit.setStretchFactor(1, 2)
        root.addWidget(vsplit, 1)

        # Outbound Maker Suite handoff bar for the active/healed row
        self._handoff_bar = QFrame()
        self._handoff_bar.setObjectName("card")
        hb_col = QVBoxLayout(self._handoff_bar)
        hb_col.setContentsMargins(12, 10, 12, 10)
        hb_col.setSpacing(8)
        hb_hdr = QHBoxLayout()
        hb_hdr.addWidget(QLabel("MAKER SUITE HANDOFF", objectName="section"))
        hb_hdr.addSpacing(8)
        self._handoff_label = QLabel("Select or heal a mesh to hand off", objectName="muted")
        self._handoff_label.setTextFormat(Qt.TextFormat.PlainText)
        hb_hdr.addWidget(self._handoff_label, 1)
        hb_col.addLayout(hb_hdr)

        hb_row1 = QHBoxLayout()
        hb_row1.setSpacing(6)
        self._handoff_fill_btn = QPushButton("Send to Fill plate")
        self._handoff_fill_btn.clicked.connect(self._handoff_to_fill)
        self._handoff_bambu_btn = QPushButton("Send to Prepare for Bambu")
        self._handoff_bambu_btn.clicked.connect(self._handoff_to_bambu)
        self._handoff_reveal_btn = QPushButton("Reveal in Finder")
        self._handoff_reveal_btn.clicked.connect(self._handoff_reveal)
        for btn in (self._handoff_fill_btn, self._handoff_bambu_btn, self._handoff_reveal_btn):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            hb_row1.addWidget(btn)
        hb_row1.addStretch()
        hb_col.addLayout(hb_row1)

        hb_row2 = QHBoxLayout()
        hb_row2.setSpacing(6)
        self._handoff_studio_btn = QPushButton("Open in Bambu Studio")
        self._handoff_studio_btn.clicked.connect(lambda: self._handoff_open_app("bambu"))
        self._handoff_kerf_btn = QPushButton("Open in Kerf")
        self._handoff_kerf_btn.clicked.connect(lambda: self._handoff_open_app("kerf"))
        self._handoff_splinter_btn = QPushButton("Open in Splinter")
        self._handoff_splinter_btn.clicked.connect(lambda: self._handoff_open_app("splinter"))
        for btn in (self._handoff_studio_btn, self._handoff_kerf_btn, self._handoff_splinter_btn):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            hb_row2.addWidget(btn)
        hb_row2.addStretch()
        hb_col.addLayout(hb_row2)

        self._handoff_row3 = QWidget()
        self._handoff_row3.setStyleSheet("background: transparent;")
        hb_row3 = QHBoxLayout(self._handoff_row3)
        hb_row3.setContentsMargins(0, 0, 0, 0)
        hb_row3.setSpacing(6)
        self._handoff_chromophore_btn = QPushButton("Open in Chromophore")
        self._handoff_chromophore_btn.clicked.connect(lambda: self._handoff_open_app("chromophore"))
        self._handoff_zeronine_btn = QPushButton("Compare in ZeroNine")
        self._handoff_zeronine_btn.clicked.connect(lambda: self._handoff_open_app("zeronine"))
        for btn in (self._handoff_chromophore_btn, self._handoff_zeronine_btn):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            hb_row3.addWidget(btn)
        hb_row3.addStretch()
        hb_col.addWidget(self._handoff_row3)
        root.addWidget(self._handoff_bar)

        split.addWidget(stage)
        split.setSizes([356, 704])
        split.setStretchFactor(1, 1)

    def _tab_name(self, index: int) -> str:
        return {0: "heal", 1: "fill", 2: "prepare"}.get(int(index), "heal")

    def _tab_index_for_origin(self, origin: str) -> int | None:
        return {"heal": 0, "fill": 1, "prepare": 2}.get(origin)

    def _note_active_project(self, path: Path | str | None, origin: str) -> None:
        if not self._ui_ready or self._syncing_tab_continuity or path is None:
            return
        p = Path(path).absolute()
        if not p.is_file():
            return
        if not (_same_path(self._active_project_path, p) and self._active_project_origin == origin):
            self._active_project_path = p
            self._active_project_origin = origin
            self._active_project_rev += 1
            idx = self._tab_index_for_origin(origin)
            if idx is not None:
                self._tab_project_rev[idx] = self._active_project_rev

    def _tab_active_file(self, index: int) -> Path | None:
        if index == 0:
            target = self._active_heal_target()
        elif index == 1:
            getter = getattr(self.fill_panel, "active_file", None)
            target = getter() if callable(getter) else None
        elif index == 2:
            getter = getattr(self.bambu_panel, "active_file", None)
            target = getter() if callable(getter) else None
        else:
            target = None
        if target is None:
            return None
        p = Path(target).absolute()
        return p if p.is_file() else None

    def _fill_panel_has_file(self, candidate: Path) -> bool:
        loaded = (
            getattr(self.fill_panel, "_plan", None) is not None
            or getattr(self.fill_panel, "_multi", None) is not None
        )
        if not loaded:
            return False
        src = getattr(self.fill_panel, "_source_path", None)
        if src is None:
            raw_src = getattr(self.fill_panel, "_source", None)
            src = raw_src[0] if (isinstance(raw_src, tuple) and raw_src) else None
        out = getattr(self.fill_panel, "_last_output", None)
        return _same_path(src, candidate) or _same_path(out, candidate)

    def _bambu_panel_has_file(self, candidate: Path) -> bool:
        src = getattr(self.bambu_panel, "source", None)
        out = getattr(self.bambu_panel, "_output", None)
        return _same_path(src, candidate) or _same_path(out, candidate)

    def _sync_tab_continuity(self, prev_index: int, new_index: int) -> None:
        if not self._ui_ready or self._syncing_tab_continuity or prev_index == new_index:
            return
        prev_file = self._tab_active_file(prev_index)
        prev_rev = self._tab_project_rev.get(prev_index, 0)
        if prev_file is not None and prev_rev == 0 and self._active_project_rev == 0:
            self._note_active_project(prev_file, self._tab_name(prev_index))
            prev_rev = self._tab_project_rev.get(prev_index, 0)

        candidate: Path | None = None
        candidate_rev = 0
        if (
            prev_file is not None
            and prev_rev >= self._active_project_rev
        ):
            candidate = prev_file
            candidate_rev = prev_rev
        elif self._active_project_path is not None and self._active_project_path.is_file():
            candidate = self._active_project_path
            candidate_rev = self._active_project_rev
        elif prev_file is not None:
            candidate = prev_file
            candidate_rev = prev_rev

        if candidate is None or new_index == 0:
            return

        target_has_any = self._tab_active_file(new_index) is not None
        target_rev = self._tab_project_rev.get(new_index, 0)
        if target_has_any and target_rev >= candidate_rev and candidate_rev > 0:
            return

        self._syncing_tab_continuity = True
        try:
            if new_index == 1:
                if getattr(self.fill_panel, "worker", None) is not None:
                    return
                ext = candidate.suffix.lower()
                if ext not in FILL_CONTINUITY_SUFFIXES:
                    return
                if self._fill_panel_has_file(candidate):
                    self._tab_project_rev[1] = max(self._tab_project_rev[1], candidate_rev)
                    return
                if ext == ".3mf":
                    if self.fill_panel.try_load_project(candidate):
                        self._tab_project_rev[1] = max(self._tab_project_rev[1], candidate_rev)
                else:
                    self.fill_panel.load(candidate, chosen=True)
                    self._tab_project_rev[1] = max(self._tab_project_rev[1], candidate_rev)
            elif new_index == 2:
                if getattr(self.bambu_panel, "worker", None) is not None:
                    return
                if candidate.suffix.lower() != ".3mf":
                    return
                if self._bambu_panel_has_file(candidate):
                    self._tab_project_rev[2] = max(self._tab_project_rev[2], candidate_rev)
                    return
                self.bambu_panel.load(candidate)
                self._tab_project_rev[2] = max(self._tab_project_rev[2], candidate_rev)
        finally:
            self._syncing_tab_continuity = False

    def _on_tab_changed(self, index: int = 0):
        prev_index = self._last_tab_index
        self._last_tab_index = index
        if prev_index in (1, 2):
            self._last_non_heal_tab = prev_index
        if self._ui_ready:
            self._sync_tab_continuity(prev_index, index)
        if self._tabs.currentIndex() == 0:
            self._update_heal_preview()
        self._publish_repair_status()
        self._publish_ui_focus()
        self._sync_instrument_and_sweep()

    def _on_heal_view_changed(self, _mode: str):
        self._publish_ui_focus()
        self._sync_instrument_and_sweep()

    def _on_bambu_worker_changed(self, active: bool, label: str):
        self._bambu_worker_active = bool(active)
        self._bambu_worker_label = label if active else ""
        self._sync_instrument_and_sweep()

    def _write_ui_focus_doc(self, payload: dict):
        if shared_attention is None or not hasattr(shared_attention, "write_ui_focus"):
            return
        kwargs = {k: payload[k] for k in _UI_FOCUS_FIELDS if k in payload}
        kwargs.setdefault("active_tab", "heal")
        try:
            shared_attention.write_ui_focus(**kwargs)
        except Exception:
            LOG.debug("Failed to write ui-focus.json", exc_info=True)

    def _on_fill_focus_changed(self, payload: dict):
        if not self._ui_ready or not isinstance(payload, dict):
            return
        cand = payload.get("output_path") or payload.get("selected_path")
        if cand and not self._syncing_tab_continuity:
            cand_path = Path(cand)
            if cand_path.is_file() and (
                not _same_path(cand_path, self._active_project_path)
                or self._tabs.currentWidget() is self.fill_panel
            ):
                self._note_active_project(cand_path, "fill")
        if not self._rows and self._tabs.currentIndex() == 0:
            self._update_heal_preview()
        doc = dict(payload)
        doc.setdefault("active_tab", "fill")
        self._write_ui_focus_doc(doc)
        self._sync_instrument_and_sweep()

    def _on_bambu_focus_changed(self, payload: dict):
        if not isinstance(payload, dict):
            return
        self._last_bambu_focus = dict(payload)
        if not self._ui_ready:
            return
        cand = payload.get("output_path") or payload.get("selected_path")
        if cand and not self._syncing_tab_continuity:
            cand_path = Path(cand)
            if cand_path.is_file() and (
                not _same_path(cand_path, self._active_project_path)
                or self._tabs.currentWidget() is self.bambu_panel
            ):
                self._note_active_project(cand_path, "prepare")
        if not self._rows and self._tabs.currentIndex() == 0:
            self._update_heal_preview()
        doc = dict(payload)
        doc.setdefault("active_tab", "prepare")
        self._write_ui_focus_doc(doc)
        self._sync_instrument_and_sweep()

    def _bambu_focus_payload(self) -> dict:
        getter = getattr(self.bambu_panel, "focus_state", None)
        if callable(getter):
            base = dict(getter())
        else:
            base = dict(self._last_bambu_focus)
            src = getattr(self.bambu_panel, "source", None)
            out = getattr(self.bambu_panel, "_output", None)
            fields = getattr(self.bambu_panel, "preset_fields", None)
            machine = fields["machine"].text().strip() if isinstance(fields, dict) and "machine" in fields else ""
            base["selected_path"] = str(src) if src is not None else None
            base["output_path"] = str(out) if out is not None else None
            if machine:
                base["target_printer"] = machine
            base.setdefault("status", "ready" if src else "empty")
        preview = getattr(self.bambu_panel, "preview", None)
        view_mode = getattr(preview, "_view_mode", None)
        if view_mode and "view_mode" not in base:
            base["view_mode"] = view_mode
        base["active_tab"] = "prepare"
        return base

    def _fallback_heal_preview_source(self) -> tuple[Path, str] | None:
        """Return the most recently active project from Fill or Prepare so empty Heal mesh previews it in 3D."""
        fill_entry = (self.fill_panel, "FROM FILL PLATE")
        prep_entry = (self.bambu_panel, "FROM PREPARE")
        if self._active_project_origin == "fill":
            order = (fill_entry, prep_entry)
        elif self._active_project_origin == "prepare":
            order = (prep_entry, fill_entry)
        elif self._last_non_heal_tab == 1:
            order = (fill_entry, prep_entry)
        else:
            order = (prep_entry, fill_entry)
        for panel, badge in order:
            getter = getattr(panel, "active_file", None)
            target = getter() if callable(getter) else None
            if target is not None and Path(target).is_file():
                return Path(target), badge
        return None

    def _publish_ui_focus(self):
        if not self._ui_ready:
            return
        cur = self._tabs.currentWidget()
        if cur is self.fill_panel:
            getter = getattr(self.fill_panel, "focus_state", None)
            payload = dict(getter()) if callable(getter) else {"active_tab": "fill"}
        elif cur is self.bambu_panel:
            payload = self._bambu_focus_payload()
        else:
            row = self._selected_row if (self._selected_row in self._rows) else None
            fallback = self._fallback_heal_preview_source() if row is None else None
            payload = {
                "active_tab": "heal",
                "selected_path": row.path if row is not None else (str(fallback[0]) if fallback is not None else None),
                "output_path": (row.output or None) if row is not None else None,
                "target_printer": None,
                "status": row._status.text() if row is not None else ("preview" if fallback is not None else "empty"),
                "defect_count": _row_defect_count(row),
                "view_mode": getattr(self.heal_preview, "_view_mode", None),
            }
        self._write_ui_focus_doc(payload)

    def _publish_repair_status(self):
        row = self._selected_row
        if self._tabs.currentIndex() != 0:
            repair_report.select({"phase": "otherTab"})
        elif row is not None and row in self._rows:
            repair_report.select(row.repair_report)
        else:
            repair_report.select({"phase": "empty"})

    def _update_heal_preview(self, *, force: bool = False):
        row = self._selected_row
        setter = getattr(self.heal_preview, "set_defect_markers", None)
        if row is None or row not in self._rows:
            fallback = (
                self._fallback_heal_preview_source()
                if (self._ui_ready and self._tabs.currentIndex() == 0)
                else None
            )
            if fallback is not None:
                fb_path, fb_badge = fallback
                self.heal_preview.set_status_badge(fb_badge, "#a2a5aa")
                if force or self._previewed_path != fb_path:
                    self._previewed_path = fb_path
                    self.heal_preview.load_file(fb_path)
                if callable(setter):
                    setter([])
                return
            self._previewed_path = None
            self.heal_preview.clear()
            if callable(setter):
                setter([])
            return
        target = row.handoff_path()
        if target is None:
            self._previewed_path = None
            self.heal_preview.clear()
            if callable(setter):
                setter([])
            return
        st = row._status.text()
        if st == "done" and row.source_changed():
            self.heal_preview.set_status_badge("SOURCE CHANGED · HEAL AGAIN", theme.ACCENT)
        elif st == "done":
            self.heal_preview.set_status_badge("CERTIFIED MANIFOLD", theme.GOOD)
        elif st == "healing...":
            self.heal_preview.set_status_badge("HEALING…", theme.ACCENT)
        elif st == "error":
            self.heal_preview.set_status_badge("REPAIR FAILED", theme.BAD)
        else:
            self.heal_preview.set_status_badge("QUEUED", theme.TEXT_MUTED)
        if force or self._previewed_path != target:
            self._previewed_path = target
            self.heal_preview.load_file(target)
        if callable(setter):
            use_model_space = target.suffix.lower() == ".3mf"
            try:
                setter(list(row.defect_markers), model_space=use_model_space)
            except TypeError:
                setter(list(row.defect_markers))

    def _select_row(self, row: FileRow | None, *, force_preview: bool = False):
        if row is not None and row not in self._rows:
            row = None
        self._selected_row = row
        for r in self._rows:
            r.set_selected(r is row)
        if row is not None:
            target = row.handoff_path()
            if target is not None:
                self._note_active_project(target, "heal")
        self._publish_repair_status()
        self._update_handoff_bar()
        self._update_heal_preview(force=force_preview)
        self._publish_ui_focus()
        self._sync_instrument_and_sweep()

    def _active_heal_target(self) -> Path | None:
        row = self._selected_row
        if row is None or row not in self._rows:
            row = next((r for r in reversed(self._rows) if r.output), None) or (self._rows[-1] if self._rows else None)
        return row.handoff_path() if row is not None else None

    def _update_handoff_bar(self):
        target = self._active_heal_target()
        has_target = target is not None
        ext = target.suffix.lower() if target is not None else ""
        if target is not None:
            is_healed = bool(self._selected_row and self._selected_row.output and str(target) == self._selected_row.output)
            tag = "healed output" if is_healed else "queued source"
            self._handoff_label.setText(f"{target.name} ({tag})")
        else:
            self._handoff_label.setText("Select or heal a mesh to hand off")

        self._handoff_fill_btn.setEnabled(has_target and ext in (".3mf", ".stl", ".obj"))
        self._handoff_bambu_btn.setEnabled(has_target and ext == ".3mf")
        self._handoff_reveal_btn.setEnabled(has_target)

        bambu_app = find_app_bundle("bambu")
        bambu_ok = has_target and bambu_app is not None and _app_supports_extension(bambu_app, ext)
        self._handoff_studio_btn.setEnabled(bambu_ok)
        self._handoff_studio_btn.setToolTip(
            f"Open {target.name} in Bambu Studio" if bambu_ok else (
                f"Bambu Studio does not declare {ext} support in Info.plist"
                if (has_target and bambu_app is not None) else "Open in Bambu Studio"
            )
        )

        for app_key, btn, label in (
            ("kerf", self._handoff_kerf_btn, "Kerf"),
            ("splinter", self._handoff_splinter_btn, "Splinter"),
            ("chromophore", self._handoff_chromophore_btn, "Chromophore"),
        ):
            app_bundle = find_app_bundle(app_key)
            btn.setVisible(app_bundle is not None)
            supported = has_target and app_bundle is not None and _app_supports_extension(app_bundle, ext)
            btn.setEnabled(supported)
            btn.setToolTip(
                f"Open {target.name} in {label}" if supported else (
                    f"{label} does not declare {ext} support in Info.plist"
                    if (has_target and app_bundle is not None) else f"Open in {label}"
                )
            )

        zn_app = find_app_bundle("zeronine")
        self._handoff_zeronine_btn.setVisible(zn_app is not None)
        zn_direct = has_target and zn_app is not None and _app_supports_extension(zn_app, ext)
        zn_cli = (
            has_target and zn_app is not None and not zn_direct
            and ext in ZERONINE_CLI_EXTENSIONS and find_zeronine_cli(zn_app) is not None
        )
        self._handoff_zeronine_btn.setEnabled(zn_direct or zn_cli)
        if zn_direct:
            self._handoff_zeronine_btn.setToolTip(f"Compare {target.name} in ZeroNine")
        elif zn_cli:
            self._handoff_zeronine_btn.setToolTip(f"Compare {target.name} in ZeroNine via zeronine CLI")
        elif has_target and zn_app is not None:
            self._handoff_zeronine_btn.setToolTip(
                f"ZeroNine supports .3mf and .stl files via the zeronine CLI (not {ext})"
            )
        else:
            self._handoff_zeronine_btn.setToolTip("Compare in ZeroNine")

        chromophore_app = find_app_bundle("chromophore")
        self._handoff_row3.setVisible(chromophore_app is not None or zn_app is not None)

    def _send_to_heal(self, target: Path):
        tpath = Path(target)
        LOG.info("Handoff to Heal mesh: %s", tpath)
        self._tabs.setCurrentIndex(0)
        for row in self._rows:
            if row.path == str(tpath) or (row.output and row.output == str(tpath)):
                if row.path == str(tpath):
                    self._requeue_if_stale(row)
                self._select_row(row, force_preview=True)
                return
        self._add_files([str(tpath)], switch_to_fill=False)

    def _send_to_fill(self, target: Path):
        LOG.info("Handoff to Fill plate: %s", target)
        self._syncing_tab_continuity = True
        try:
            self.fill_panel.load(target, chosen=True)
            self._tabs.setCurrentWidget(self.fill_panel)
        finally:
            self._syncing_tab_continuity = False
        self._note_active_project(target, "fill")

    def _send_to_bambu(self, target: Path):
        LOG.info("Handoff to Prepare for Bambu: %s", target)
        self._syncing_tab_continuity = True
        try:
            self.bambu_panel.load(target)
            self._tabs.setCurrentWidget(self.bambu_panel)
        finally:
            self._syncing_tab_continuity = False
        self._note_active_project(target, "prepare")

    def _handoff_to_fill(self):
        target = self._active_heal_target()
        if target is not None:
            self._send_to_fill(target)

    def _handoff_to_bambu(self):
        target = self._active_heal_target()
        if target is not None and target.suffix.lower() == ".3mf":
            self._send_to_bambu(target)

    def _handoff_reveal(self):
        target = self._active_heal_target()
        if target is not None:
            reveal_in_finder(target)

    def _handoff_open_app(self, app_key: str):
        target = self._active_heal_target()
        app_path = find_app_bundle(app_key)
        if target is None or app_path is None:
            return
        ext = target.suffix.lower()
        if _app_supports_extension(app_path, ext):
            LOG.info("Handoff %s -> %s", target, app_path)
            open_in_app(app_path, target)
            return
        if app_key == "zeronine" and ext in ZERONINE_CLI_EXTENSIONS:
            cli_path = find_zeronine_cli(app_path)
            if cli_path is not None:
                LOG.info("Handoff %s -> ZeroNine CLI (%s)", target, cli_path)
                open_in_zeronine_cli(cli_path, target)
                return
        LOG.warning("Skipped unsupported handoff %s (%s) -> %s", target, ext, app_path)

    def _reload_active(self):
        cur = self._tabs.currentWidget()
        if cur is self.fill_panel:
            self.fill_panel.reload_source()
        elif cur is self.bambu_panel:
            reloader = getattr(self.bambu_panel, "reload_source", None)
            if callable(reloader):
                reloader()
            elif getattr(self.bambu_panel, "source", None) is not None:
                self.bambu_panel.load(self.bambu_panel.source)
        else:
            row = self._selected_row
            if row is not None and self._requeue_if_stale(row):
                self._publish_repair_status()
                self._sync_instrument_and_sweep()
            self._update_heal_preview(force=True)
            self._update_handoff_bar()
            self._publish_ui_focus()

    def _import_model(self, *, source=None, expected=None):
        from .geometry_review import GeometryReview
        earlier = getattr(self, "_model_review", None)
        if earlier is not None:
            earlier.raise_()
            return
        busy, label = self._active_worker_info()
        if busy:
            self.statusBar().showMessage(f"Wait for {label} before importing a model.", 5000)
            return
        if not source:
            source, _ = QFileDialog.getOpenFileName(self, "Choose a project, model or motion clip", "",
                                                     "Maquette (*.glb *.maquette.zip)")
        if not source:
            return
        self._model_review = dialog = GeometryReview(source, self, expected=expected)
        try:
            if dialog.exec() and dialog.selected is not None:
                self._send_to_heal(dialog.selected)
        finally:
            dialog.dispose()
            self._model_review = None
            dialog.deleteLater()

    def _review_paint(self, *, project=None):
        from .paint_review import PaintReview
        earlier = getattr(self, "_paint_review", None)
        if earlier is not None:
            earlier.raise_()
            if project and earlier.worker is None:
                earlier.start(project)
            elif project:
                self.statusBar().showMessage("Wait for the current paint check before opening a project.", 5000)
            return
        busy, label = self._active_worker_info()
        if busy:
            self.statusBar().showMessage(f"Wait for {label} before opening paint review.", 5000)
            return
        self._paint_review = dialog = PaintReview(self)
        try:
            source = project or self._active_project_path
            if source and source.is_file() and source.name.lower().endswith((".3mf", ".maquette.zip")):
                dialog.start(source)
            if dialog.exec() and dialog.selected is not None:
                self._send_to_heal(dialog.selected)
        finally:
            # A forced application quit can end a modal loop without sending
            # a close event. Never destroy a live file or slicer thread.
            if dialog.worker is not None:
                dialog.worker.wait()
            self._paint_review = None
            dialog.deleteLater()
        if dialog.geometry:
            source, expected = dialog.geometry
            self._import_model(source=source, expected=expected)

    def _open_active(self):
        if self._tabs.currentWidget() is self.bambu_panel:
            self.bambu_panel.choose()
        elif self._tabs.currentWidget() is self.fill_panel:
            self.fill_panel._choose()
        else:
            self._browse()

    def _heal_use_latest(self):
        project = plate_fill.recent_project()
        if project is not None and Path(project).is_file():
            self._show_note("")
            self._send_to_heal(Path(project))
            return
        self._show_note("No recent saved Bambu project was found.")

    def _heal_choose_3mf(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select Bambu 3MF project", "",
            "Bambu 3MF (*.3mf);;All files (*.*)",
        )
        if paths:
            self._tabs.setCurrentIndex(0)
            self._add_files(paths, switch_to_fill=False)

    def _header_latest(self):
        cur = self._tabs.currentWidget()
        if cur is self.bambu_panel:
            self.bambu_panel.use_latest()
            return
        if cur is self.fill_panel:
            self.fill_panel.use_latest()
            return
        self._heal_use_latest()

    def _header_choose_3mf(self):
        cur = self._tabs.currentWidget()
        if cur is self.bambu_panel:
            self.bambu_panel.choose()
            return
        if cur is self.fill_panel:
            self.fill_panel._choose()
            return
        self._heal_choose_3mf()

    def _browse(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Select mesh files", "",
            "Meshes and paint (*.obj *.stl *.3mf *.ply *.glb *.gltf *.maquette.zip);;All files (*.*)",
        )
        if paths:
            self._tabs.setCurrentIndex(0)
            self._add_files(paths, switch_to_fill=False)

    def _add_files(self, paths, *, switch_to_fill: bool = True):
        from .gltf import is_clip
        existing = {r.path: r for r in self._rows}
        last_row = None
        projects = []
        for path in paths:
            if (str(path).lower().endswith(".maquette.zip") or
                    (str(path).lower().endswith(".glb") and os.path.isfile(path) and is_clip(path))):
                if os.path.isfile(path):
                    projects.append(Path(path))
                continue
            if path in existing:
                last_row = existing[path]
                self._requeue_if_stale(last_row)
            elif os.path.isfile(path):
                LOG.info("Queued file: %s", path)
                row = FileRow(path)
                row.removed.connect(self._remove_row)
                row.selected.connect(self._select_row)
                self._list_layout.insertWidget(self._list_layout.count() - 1, row)
                self._rows.append(row)
                last_row = row
                existing[path] = row
                if switch_to_fill and path.lower().endswith(".3mf") and self.fill_panel.try_load_project(path):
                    if self.fill_panel._multi is not None or self.fill_panel._plan is not None:
                        self._tabs.setCurrentWidget(self.fill_panel)
        if last_row is not None:
            self._select_row(last_row)
        else:
            self._update_handoff_bar()
        if projects:
            # On launch the window is not visible until the next event loop turn.
            def open_projects():
                for source in dict.fromkeys(projects):
                    if source.suffix.lower() == ".glb":
                        self._import_model(source=source)
                    else:
                        self._review_paint(project=source)
            QTimer.singleShot(0, open_projects)

    def _remove_row(self, row):
        if row in self._rows:
            self._rows.remove(row)
        if self._selected_row is row:
            self._selected_row = self._rows[-1] if self._rows else None
        row.setParent(None)
        self._select_row(self._selected_row)

    def _requeue_if_stale(self, row: FileRow) -> bool:
        """Queue a finished row again when its repair failed or its source was saved since."""
        if not row.is_done() or not (row._status.text() == "error" or row.source_changed()):
            return False
        LOG.info("Queued again: %s", row.path)
        row.requeue()
        self._run_notes.pop(row.path, None)  # it described the result that was just dropped
        self._show_run_notes()
        return True

    def _repair_options(self, path: str) -> tuple:
        """The repair options that apply to this file, to tell a repeat from a new request."""
        is_3mf = path.lower().endswith(".3mf")
        return (self._strip.isChecked(), is_3mf and self._fix_bambu.isChecked(),
                is_3mf and self._paint_by_position.isChecked())

    def _show_note(self, text: str, color: str = theme.BAD):
        self._note.setText(text)
        self._note.setStyleSheet(f"color: {color}; font-size: 12px;")
        self._note.setVisible(bool(text))

    def _show_run_notes(self):
        """Failures first, so a later file in the batch cannot hide an earlier one's message."""
        notes = sorted(self._run_notes.values(), key=lambda note: note[1] != theme.BAD)
        lines = [text for text, _ in notes[:3]]
        if len(notes) > 3:
            lines.append(f"{len(notes) - 3} more in the list. Point at a row to read its message.")
        self._show_note("\n".join(lines), notes[0][1] if notes else theme.BAD)

    def _clear_done(self):
        for row in [r for r in list(self._rows) if r.is_done()]:
            self._remove_row(row)

    def _heal_all(self):
        if not self._blender or (self._worker and self._worker.isRunning()):
            return
        queued = [r for r in self._rows if r._status.text() == "queued"]
        if not queued and not self._rows:
            fallback = self._fallback_heal_preview_source()
            if fallback is not None:
                self._add_files([str(fallback[0])], switch_to_fill=False)
                queued = [r for r in self._rows if r._status.text() == "queued"]
        if not queued:
            queued = [r for r in self._rows if self._requeue_if_stale(r)]
        if not queued:
            row = self._selected_row
            if row is None or row not in self._rows or not row.is_done():
                return
            if not os.path.isfile(row.path):
                self._show_note(f"{os.path.basename(row.path)} is no longer where it was. Add the file again to heal it.")
                return
            if row._run_opts == self._repair_options(row.path):
                self._show_note(
                    f"{os.path.basename(row.path)} is already healed and has not changed since. "
                    "Change a repair option or save a new version to heal it again.",
                    theme.TEXT_MUTED,
                )
                return
            row.requeue()
            queued = [row]
        self._run_notes = {}
        self._show_note("")
        for row in queued:
            row.set_running(self._repair_options(row.path))
        self._publish_repair_status()
        self._update_heal_preview()
        self._publish_ui_focus()
        self._heal_btn.setEnabled(False)
        self._worker = HealWorker(
            [r.path for r in queued], self._blender, self._strip.isChecked(),
            fix_bambu=self._fix_bambu.isChecked(),
            reproject_paint=self._paint_by_position.isChecked(),
        )
        self._worker.progress.connect(self._on_progress)
        self._worker.finished.connect(self._on_heal_worker_finished)
        self._sync_instrument_and_sweep()
        self._worker.start()

    def _on_heal_worker_finished(self):
        self._heal_btn.setEnabled(self._blender is not None)
        self._sync_instrument_and_sweep()

    def _active_worker_info(self) -> tuple[bool, str]:
        if self._worker is not None and self._worker.isRunning():
            return True, "Healing…"
        if self._bambu_worker_active or getattr(self.bambu_panel, "worker", None) is not None:
            return True, self._bambu_worker_label or "Processing…"
        return False, "Idle"

    def _heal_instrument_snapshot(self) -> dict:
        row = self._selected_row if (self._selected_row in self._rows) else None
        fb_snap = None
        if row is None:
            fallback = self._fallback_heal_preview_source()
            if fallback is not None:
                fb_path = fallback[0]
                if self.bambu_panel.active_file() == fb_path:
                    fb_snap = self.bambu_panel.instrument_snapshot()
                elif self.fill_panel.active_file() == fb_path:
                    fb_snap = self.fill_panel.instrument_snapshot()
        printer_label = fb_snap["printer_label"] if fb_snap else "—"
        printer_detail = fb_snap["printer_detail"] if fb_snap else ""
        printer_tone = fb_snap["printer_tone"] if fb_snap else "muted"
        ams_slots = fb_snap["ams_slots"] if fb_snap else None
        ams_colours = fb_snap["ams_colours"] if fb_snap else []
        ams_warn = fb_snap["ams_warn"] if fb_snap else False
        active_n: int | None = None
        fixed_n: int | None = None
        if row is None:
            h_text = "No model loaded" if fb_snap is None else "Preview mirrored"
            h_tone = "muted"
        else:
            st = row._status.text()
            active_n = sum(1 for m in row.defect_markers if not str(m.get("kind") or "").startswith("fixed_"))
            fixed_n = len(row.defect_markers) - active_n
            if st == "done":
                h_text = f"{active_n} active · {fixed_n} fixed" if (active_n or fixed_n) else "0 active · manifold"
                h_tone = "bad" if active_n else "good"
            elif st == "error":
                h_text = f"{active_n} active · failed" if active_n else "Repair failed"
                h_tone = "bad"
            elif st == "healing...":
                h_text = "Healing mesh…"
                h_tone = "warn"
            else:
                h_text = "Queued (unscanned)"
                h_tone = "muted"
                active_n = fixed_n = None
        return {
            "printer_label": printer_label,
            "printer_detail": printer_detail,
            "printer_tone": printer_tone,
            "ams_slots": ams_slots,
            "ams_colours": ams_colours,
            "ams_warn": ams_warn,
            "health_label": "DEFECTS",
            "health_text": h_text,
            "health_tone": h_tone,
            "active_defects": active_n,
            "fixed_defects": fixed_n,
            "view_mode": str(getattr(self.heal_preview, "_view_mode", "3d")).upper(),
        }

    def _sync_instrument_and_sweep(self):
        if not self._ui_ready:
            return
        cur = self._tabs.currentWidget()
        if cur is self.fill_panel and hasattr(self.fill_panel, "instrument_snapshot"):
            snap = dict(self.fill_panel.instrument_snapshot())
        elif cur is self.bambu_panel and hasattr(self.bambu_panel, "instrument_snapshot"):
            snap = dict(self.bambu_panel.instrument_snapshot())
        else:
            snap = self._heal_instrument_snapshot()
        busy, wlabel = self._active_worker_info()
        snap["worker_active"] = busy
        snap["worker_label"] = wlabel
        self.instrument_bar.set_telemetry(snap)
        self.sweep_bar.set_active(busy, wlabel if busy else "")

    def _set_active_view_mode(self, mode: str):
        cur = self._tabs.currentWidget()
        if cur is self.fill_panel:
            self.fill_panel.set_view_mode(mode)
        elif cur is self.bambu_panel:
            self.bambu_panel.preview.set_view_mode(mode)
        else:
            self.heal_preview.set_view_mode(mode)
        self._sync_instrument_and_sweep()

    def _toggle_target_printer(self, printer: str):
        cur = self._tabs.currentWidget()
        if cur is self.bambu_panel:
            target = "Bambu Lab H2C 0.4 nozzle" if printer == "h2c" else "Bambu Lab A1 0.4 nozzle"
            self.bambu_panel.select_machine(target)
        else:
            self.fill_panel.set_target_printer(printer)
            if cur is not self.fill_panel:
                self._tabs.setCurrentWidget(self.fill_panel)
        self._sync_instrument_and_sweep()

    def _reset_active_camera(self):
        cur = self._tabs.currentWidget()
        if cur is self.fill_panel:
            self.fill_panel._stage.reset_camera()
        elif cur is self.bambu_panel:
            self.bambu_panel.preview.canvas.reset_camera()
        else:
            self.heal_preview.canvas.reset_camera()

    def _build_palette_commands(self) -> list[PaletteCommand]:
        busy, wlabel = self._active_worker_info()
        cur = self._tabs.currentWidget()
        has_heal_target = bool(self._rows or self._fallback_heal_preview_source() is not None)
        has_prep_src = self.bambu_panel.source is not None
        if cur is self.bambu_panel:
            qf_enabled = has_prep_src and not busy
            qf_sub = "Refresh presets & overhangs on loaded project" if has_prep_src else "Load a source .3mf first"
            qf_cb = self.bambu_panel.quick_fix
            qf_title = "Run Quick Fix (<5s)"
        else:
            qf_enabled = (self._blender is not None) and has_heal_target and not busy
            if busy:
                qf_sub = f"Worker running ({wlabel})"
            elif self._blender is None:
                qf_sub = "Blender not found"
            elif has_heal_target:
                qf_sub = "Repair queued or mirrored mesh in Heal mesh tab"
            else:
                qf_sub = "Load a source mesh first"
            qf_cb = lambda: (self._tabs.setCurrentIndex(0), self._heal_all())
            qf_title = "Run Heal & Fix (<5s)"
        return [
            PaletteCommand("tab.heal", "Switch to Heal mesh", "Repair, validate manifold & inspect defects", "⌘1", "Tabs", True, lambda: self._tabs.setCurrentIndex(0)),
            PaletteCommand("tab.fill", "Switch to Fill plate", "Pack, assemble & core/veneer on build plate", "⌘2", "Tabs", True, lambda: self._tabs.setCurrentIndex(1)),
            PaletteCommand("tab.prepare", "Switch to Prepare for Bambu", "Orient, Quick Fix & slice verification", "⌘3", "Tabs", True, lambda: self._tabs.setCurrentIndex(2)),
            PaletteCommand("view.3d", "Preview: 3D Solid", "Interactive orbit preview", "", "View", True, lambda: self._set_active_view_mode("3d")),
            PaletteCommand("view.25d", "Preview: 2.5D Slice Stack", "Oblique horizontal slice contours", "", "View", True, lambda: self._set_active_view_mode("2.5d")),
            PaletteCommand("view.2d", "Preview: 2D Footprint", "Top-down build-plate footprint", "", "View", True, lambda: self._set_active_view_mode("2d")),
            PaletteCommand("view.reset", "Reset Preview Camera", "Restore default orbit & zoom", "", "View", True, self._reset_active_camera),
            PaletteCommand("printer.h2c", "Target Printer: Bambu Lab H2C", "330×320 mm dual-nozzle bed", "", "Printer", True, lambda: self._toggle_target_printer("h2c")),
            PaletteCommand("printer.a1", "Target Printer: Bambu Lab A1", "256×256 mm single-nozzle bed", "", "Printer", True, lambda: self._toggle_target_printer("a1")),
            PaletteCommand("action.latest", "Latest from Bambu", "Load most recently saved Bambu .3mf", "⇧⌘R", "File", True, self._header_latest),
            PaletteCommand("paint.review", "Maquette Paint Review…", "Check saved face colors or build an editable H2C plate", "", "File", not busy, self._review_paint),
            PaletteCommand("model.review", "Import Maquette Model…", "Save placed geometry or a motion frame as a full-size STL", "", "File", not busy, self._import_model),
            PaletteCommand("action.open3mf", "Open 3MF…", "Choose a Bambu .3mf project", "⌘O", "File", True, self._header_choose_3mf),
            PaletteCommand("action.openmesh", "Open Meshes…", "Browse STL / 3MF / OBJ / PLY / GLB / glTF", "", "File", True, self._browse),
            PaletteCommand("action.reload", "Reload File", "Re-read active file from disk", "⌘R", "File", True, self._reload_active),
            PaletteCommand("action.quickfix", qf_title, qf_sub, "", "Action", qf_enabled, qf_cb),
            PaletteCommand("action.audit", "Check Settings (Audit)", "Inspect saved settings for reversions", "", "Action", has_prep_src and not busy, lambda: (self._tabs.setCurrentWidget(self.bambu_panel), self.bambu_panel.inspect())),
            PaletteCommand("app.diagnostics", "Settings & Diagnostics…", "Runtime, Stomata, CultivarBar, MCP & logs", "⌘,", "App", True, self._show_diagnostics),
        ]

    def open_command_palette(self):
        dlg = CommandPaletteDialog(self._build_palette_commands(), self)
        dlg.exec()
        return dlg

    def closeEvent(self, event):
        if getattr(self, "_model_review", None) is not None and self._model_review.worker is not None:
            self._model_review.raise_()
            self.statusBar().showMessage("Close Fettle after the model check finishes.", 5000)
            event.ignore()
            return
        if getattr(self, "_paint_review", None) is not None and self._paint_review.worker is not None:
            self._paint_review.raise_()
            self.statusBar().showMessage("Close Fettle after the paint check finishes.", 5000)
            event.ignore()
            return
        if self.bambu_panel.worker is not None:
            self._tabs.setCurrentWidget(self.bambu_panel)
            self.bambu_panel.report.appendPlainText("Close Fettle after this operation finishes.")
            event.ignore()
            return
        if self._worker is not None and self._worker.isRunning():
            self._tabs.setCurrentIndex(0)
            self._show_note("Close Fettle after mesh healing finishes.")
            event.ignore()
            return
        self._status_timer.stop()
        self.sweep_bar.set_active(False)
        if hasattr(self.fill_panel, "_watch_timer"):
            self.fill_panel._watch_timer.stop()
        if hasattr(self.bambu_panel, "_watch_timer"):
            self.bambu_panel._watch_timer.stop()
        self.heal_preview.close()
        self.bambu_panel.preview.close()
        repair_report.select({"phase": "empty"})
        super().closeEvent(event)

    def _on_progress(self, path, ok, detail, tip, output="", report=None, defect_markers=None):
        extracted_markers = defect_markers
        if extracted_markers is None and isinstance(report, dict) and isinstance(report.get("defect_markers"), list):
            extracted_markers = report.get("defect_markers")
        for row in self._rows:
            if row.path == path:
                if ok:
                    row.set_done(detail, tip, output=output, report=report, defect_markers=extracted_markers)
                    LOG.info("Healed %s -> %s (%s)", path, output or path, detail)
                    self._select_row(row, force_preview=True)
                    if PAINT_BY_POSITION_NOTE in tip:
                        self._run_notes[path] = (
                            f"{os.path.basename(output or path)}: colors were placed by position. "
                            "Check painted edges and the reverse side in Bambu Studio before printing.",
                            theme.ACCENT_HI,
                        )
                        self._show_run_notes()
                else:
                    row.set_error(detail, tip, defect_markers=extracted_markers)
                    self._publish_repair_status()
                    LOG.warning("Heal failed for %s: %s", path, tip or detail)
                    text = f"{os.path.basename(path)}: {tip or detail}"
                    if (path.lower().endswith(".3mf") and re.search(r"\b(paint|colors?)\b", tip)
                            and self._paint_by_position.isEnabled()
                            and not self._paint_by_position.isChecked()):
                        text += f"\nTo try again, tick “{PAINT_BY_POSITION}” and press Heal & Fix."
                    self._run_notes[path] = (text, theme.BAD)
                    self._show_run_notes()
                    self._update_handoff_bar()
                    self._update_heal_preview()
                    self._publish_ui_focus()
                    self._sync_instrument_and_sweep()
                break


def app_icon():
    """The Dock and window icon, at the large size and the small one Qt uses in lists."""
    icon = QIcon()
    for size in (512, 32):
        icon.addFile(str(resources.files("object_healer") / "icons" / f"icon-{size}.png"),
                     QSize(size, size))
    return icon


class _FettleApplication(QApplication):
    file_opened = pyqtSignal(str)

    def __init__(self):
        self.main_window = None
        self.pending_files: list[str] = []
        super().__init__(["Fettle"])

    def foreground(self):
        win = self.main_window
        if win is not None and self.activeModalWidget() is None:
            if win.isMinimized() or not win.isVisible():
                win.showNormal()
            win.raise_()
            win.activateWindow()

    def event(self, event):
        if event.type() == QEvent.Type.FileOpen:
            path = event.file()
            if path:
                if self.main_window is None:
                    self.pending_files.append(path)
                else:
                    self.file_opened.emit(path)
                return True
        if event.type() == QEvent.Type.ApplicationActivate:
            self.foreground()
        return super().event(event)


def run_gui(paths=None, *, smoke_exit=False):
    raw_paths = [p for p in (paths or []) if not str(p).startswith("-psn_")]
    if "--smoke-exit" in raw_paths:
        smoke_exit = True
        raw_paths = [p for p in raw_paths if p != "--smoke-exit"]
    log_file = configure_logging()
    LOG.info("Launching Fettle %s (smoke_exit=%s)", __version__, smoke_exit)
    app = _FettleApplication()
    app.setApplicationName("Fettle")
    app.setApplicationDisplayName("Fettle")
    app.setOrganizationDomain("aaronmontgomery.com")
    app.setWindowIcon(app_icon())
    win = App(log_file=log_file)
    app.main_window = win

    def _open_incoming(incoming):
        win._add_files(incoming)
        app.foreground()

    app.file_opened.connect(lambda p: _open_incoming([p]))
    initial_paths = raw_paths + app.pending_files
    app.pending_files.clear()
    if initial_paths:
        win._add_files(initial_paths)
    elif win.fill_panel._multi is not None or win.fill_panel._plan is not None:
        win._tabs.setCurrentWidget(win.fill_panel)
    win.show()
    if smoke_exit:
        QTimer.singleShot(50, app.quit)
    return app.exec()
