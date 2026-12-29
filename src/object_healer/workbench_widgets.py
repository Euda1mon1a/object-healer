"""Custom Obsidian Workbench Qt widgets: InstrumentBar, HealSweepBar, CommandPaletteDialog."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PyQt6.QtCore import QRectF, QSize, Qt, QTimer
from PyQt6.QtGui import (
    QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen,
)
from PyQt6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QVBoxLayout, QWidget,
)

from . import theme


def apply_tabular_font(font: QFont | None = None, *, point_size: float | None = None) -> QFont:
    """Return a QFont with OpenType tabular numerals ('tnum') enabled when supported."""
    f = QFont(font) if font is not None else QFont(".AppleSystemUIFont")
    if point_size is not None:
        f.setPointSizeF(point_size)
    tag_cls = getattr(QFont, "Tag", None)
    if tag_cls is not None and hasattr(f, "setFeature"):
        try:
            f.setFeature(tag_cls("tnum"), 1)
        except Exception:
            try:
                f.setFeature(tag_cls(b"tnum"), 1)
            except Exception:
                pass
    return f


def apply_tabular_to_widget(widget: QWidget) -> None:
    """Apply tabular numerals to a widget's font in-place."""
    widget.setFont(apply_tabular_font(widget.font()))


def _tone_colors(tone: str) -> tuple[QColor, QColor, QColor]:
    if tone == "good":
        return QColor(theme.GOOD), QColor(theme.GOOD_BG), QColor(theme.GOOD_BORDER)
    if tone == "warn":
        return QColor(theme.ACCENT_HI), QColor(theme.ACCENT_BG), QColor(theme.ACCENT_BORDER)
    if tone == "bad":
        return QColor(theme.BAD), QColor(theme.BAD_BG), QColor(theme.BAD_BORDER)
    return QColor(theme.TEXT_MUTED), QColor(theme.BG_CARD), QColor(theme.BORDER_HAIRLINE)


class InstrumentBar(QWidget):
    """Compact QPainter segmented telemetry bar bound strictly to measured app state."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(32)
        self.setAccessibleName("Workbench instrument telemetry bar")
        self._data: dict = {
            "printer_label": "—",
            "printer_detail": "",
            "printer_tone": "muted",
            "ams_slots": None,
            "ams_colours": [],
            "ams_warn": False,
            "health_label": "HEALTH",
            "health_text": "No model loaded",
            "health_tone": "muted",
            "active_defects": None,
            "fixed_defects": None,
            "view_mode": "3D",
            "worker_active": False,
            "worker_label": "Idle",
        }
        self._label_font = apply_tabular_font(point_size=9.5)
        self._label_font.setWeight(QFont.Weight.DemiBold)
        self._value_font = apply_tabular_font(point_size=11.5)
        self._value_font.setWeight(QFont.Weight.DemiBold)
        self._mono_font = apply_tabular_font(point_size=10.5)

    def set_telemetry(self, data: dict) -> None:
        merged = dict(self._data)
        merged.update(data)
        if merged != self._data:
            self._data = merged
            tips = [
                f"Target: {merged['printer_label']}"
                + (f" ({merged['printer_detail']})" if merged.get("printer_detail") else ""),
                f"AMS slots: {merged['ams_slots'] if merged['ams_slots'] is not None else 'none loaded'}",
                f"{merged['health_label'].title()}: {merged['health_text']}",
                f"Stage: {merged['view_mode']} · {merged['worker_label']}",
            ]
            self.setToolTip("\n".join(tips))
            self.update()

    def telemetry(self) -> dict:
        return dict(self._data)

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        p.fillRect(QRectF(0, 0, w, h), QColor(theme.BG_INSET))
        p.setPen(QPen(QColor(theme.BORDER_HAIRLINE), 1.0))
        p.drawLine(0, int(h) - 1, int(w), int(h) - 1)

        pad_x, gap, seg_y, seg_h = 16.0, 8.0, 4.0, h - 8.0
        usable = max(320.0, w - 2.0 * pad_x - 3.0 * gap)
        weights = (0.28, 0.20, 0.34, 0.18)
        x = pad_x
        rects: list[QRectF] = []
        for wt in weights:
            sw = usable * wt
            rects.append(QRectF(x, seg_y, sw, seg_h))
            x += sw + gap

        d = self._data
        self._draw_printer_seg(p, rects[0], d)
        self._draw_ams_seg(p, rects[1], d)
        self._draw_health_seg(p, rects[2], d)
        self._draw_stage_seg(p, rects[3], d)

    def _draw_frame(self, p: QPainter, r: QRectF, border: QColor, bg: QColor) -> None:
        path = QPainterPath()
        path.addRoundedRect(r, 6.0, 6.0)
        p.save()
        p.setBrush(bg)
        p.setPen(QPen(border, 1.0))
        p.drawPath(path)
        p.restore()

    def _draw_key_val(self, p: QPainter, r: QRectF, key: str, val: str, tone: str) -> float:
        fg, bg, bd = _tone_colors(tone)
        self._draw_frame(p, r, bd, bg if tone != "muted" else QColor(theme.BG_CARD))
        p.setFont(self._label_font)
        p.setPen(QColor(theme.TEXT_MUTED))
        k_rect = QRectF(r.left() + 9.0, r.top(), 68.0, r.height())
        p.drawText(k_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, key)
        kw = QFontMetricsF(self._label_font).horizontalAdvance(key)
        val_x = r.left() + 9.0 + kw + 8.0
        p.setFont(self._value_font)
        p.setPen(fg if tone != "muted" else QColor(theme.TEXT_SECONDARY))
        v_rect = QRectF(val_x, r.top(), max(20.0, r.right() - val_x - 8.0), r.height())
        elided = QFontMetricsF(self._value_font).elidedText(val, Qt.TextElideMode.ElideRight, v_rect.width())
        p.drawText(v_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)
        return val_x

    def _draw_printer_seg(self, p: QPainter, r: QRectF, d: dict) -> None:
        label = str(d.get("printer_label") or "—")
        detail = str(d.get("printer_detail") or "")
        text = f"{label} · {detail}" if detail else label
        self._draw_key_val(p, r, "TARGET", text, str(d.get("printer_tone") or "muted"))

    def _draw_ams_seg(self, p: QPainter, r: QRectF, d: dict) -> None:
        slots = d.get("ams_slots")
        colours = list(d.get("ams_colours") or [])
        warn = bool(d.get("ams_warn"))
        if slots is None:
            self._draw_key_val(p, r, "AMS", "—", "muted")
            return
        tone = "warn" if warn else "muted"
        text = f"{slots} slot{'s' if slots != 1 else ''}" + (" (>4)" if warn else "")
        fg, bg, bd = _tone_colors(tone)
        self._draw_frame(p, r, bd, bg if warn else QColor(theme.BG_CARD))
        p.setFont(self._label_font)
        p.setPen(QColor(theme.TEXT_MUTED))
        p.drawText(QRectF(r.left() + 9.0, r.top(), 40.0, r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, "AMS")
        vx = r.left() + 9.0 + QFontMetricsF(self._label_font).horizontalAdvance("AMS") + 7.0
        p.setFont(self._value_font)
        p.setPen(fg if warn else QColor(theme.TEXT_PRIMARY))
        p.drawText(QRectF(vx, r.top(), 76.0, r.height()),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        sx = r.right() - 10.0
        shown = colours[:6]
        for col_hex in reversed(shown):
            dot_x = sx - 8.0
            if dot_x < vx + QFontMetricsF(self._value_font).horizontalAdvance(text) + 6.0:
                break
            c = QColor(str(col_hex))
            if not c.isValid():
                c = QColor(theme.TEXT_MUTED)
            p.setBrush(c)
            p.setPen(QPen(QColor(theme.BORDER_STRONG), 0.9))
            p.drawEllipse(QRectF(dot_x, r.center().y() - 4.0, 8.0, 8.0))
            sx -= 11.0

    def _draw_health_seg(self, p: QPainter, r: QRectF, d: dict) -> None:
        key = str(d.get("health_label") or "HEALTH")
        val = str(d.get("health_text") or "No model loaded")
        tone = str(d.get("health_tone") or "muted")
        active = d.get("active_defects")
        fixed = d.get("fixed_defects")
        has_ratio = isinstance(active, int) and isinstance(fixed, int) and (active + fixed) > 0
        bar_w = 54.0 if has_ratio and r.width() > 210.0 else 0.0
        val_r = QRectF(r.left(), r.top(), r.width(), r.height())
        self._draw_key_val(p, val_r, key, val, tone)
        if bar_w > 0.0:
            total = active + fixed
            bx = r.right() - bar_w - 9.0
            by = r.center().y() - 3.0
            p.save()
            track = QRectF(bx, by, bar_w, 6.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(theme.BG_OBSIDIAN))
            p.drawRoundedRect(track, 3.0, 3.0)
            if fixed > 0:
                fw = bar_w * (fixed / total)
                p.setBrush(QColor(theme.GOOD))
                p.drawRoundedRect(QRectF(bx, by, max(3.0, fw), 6.0), 3.0, 3.0)
            if active > 0:
                aw = bar_w * (active / total)
                p.setBrush(QColor(theme.BAD))
                p.drawRoundedRect(QRectF(bx + bar_w - max(3.0, aw), by, max(3.0, aw), 6.0), 3.0, 3.0)
            p.restore()

    def _draw_stage_seg(self, p: QPainter, r: QRectF, d: dict) -> None:
        busy = bool(d.get("worker_active"))
        view = str(d.get("view_mode") or "3D").upper()
        wlabel = str(d.get("worker_label") or ("Working…" if busy else "Idle"))
        tone = "warn" if busy else "muted"
        fg, bg, bd = _tone_colors(tone)
        self._draw_frame(p, r, bd, bg if busy else QColor(theme.BG_CARD))
        dot_col = QColor(theme.ACCENT if busy else theme.TEXT_MUTED)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(dot_col)
        p.drawEllipse(QRectF(r.left() + 9.0, r.center().y() - 3.0, 6.0, 6.0))
        p.setFont(self._value_font)
        p.setPen(fg if busy else QColor(theme.TEXT_SECONDARY))
        text = wlabel if busy else f"{view} · Idle"
        t_rect = QRectF(r.left() + 20.0, r.top(), max(20.0, r.width() - 28.0), r.height())
        elided = QFontMetricsF(self._value_font).elidedText(text, Qt.TextElideMode.ElideRight, t_rect.width())
        p.drawText(t_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided)


class HealSweepBar(QWidget):
    """Animated hairline laser scan sweep visible strictly while an active worker runs."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setFixedHeight(4)
        self.setAccessibleName("Active worker progress sweep")
        self._active = False
        self._phase = 0.0
        self._label = ""
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self.step)
        self.setVisible(False)

    @property
    def is_sweeping(self) -> bool:
        return self._active and self._timer.isActive()

    @property
    def phase(self) -> float:
        return self._phase

    @property
    def label(self) -> str:
        return self._label

    def set_active(self, active: bool, label: str = "") -> None:
        want = bool(active)
        self._label = str(label or "")
        self.setToolTip(self._label)
        if want == self._active:
            return
        self._active = want
        if want:
            self._phase = 0.0
            self.setVisible(True)
            self._timer.start()
            self.update()
        else:
            self._timer.stop()
            self._phase = 0.0
            self.setVisible(False)
            self.update()

    def step(self) -> None:
        if not self._active:
            self._timer.stop()
            return
        self._phase = (self._phase + 0.028) % 1.0
        self.update()

    def paintEvent(self, _event) -> None:
        if not self._active:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        p.fillRect(QRectF(0.0, 0.0, w, h), QColor(theme.BG_SURFACE))
        beam_w = max(90.0, w * 0.28)
        cx = -beam_w * 0.5 + (w + beam_w) * self._phase
        grad = QLinearGradient(cx - beam_w * 0.5, 0.0, cx + beam_w * 0.5, 0.0)
        c_clear = QColor(theme.ACCENT)
        c_clear.setAlpha(0)
        c_brass = QColor(theme.ACCENT)
        c_brass.setAlpha(210)
        c_emerald = QColor(theme.GOOD)
        c_emerald.setAlpha(245)
        grad.setColorAt(0.0, c_clear)
        grad.setColorAt(0.45, c_brass)
        grad.setColorAt(0.82, c_emerald)
        grad.setColorAt(1.0, c_clear)
        p.fillRect(QRectF(cx - beam_w * 0.5, 0.0, beam_w, h), grad)
        edge_x = max(0.0, min(w - 2.0, cx + beam_w * 0.28))
        p.fillRect(QRectF(edge_x, 0.0, 2.0, h), QColor(theme.GOOD_HI))


@dataclass(frozen=True)
class PaletteCommand:
    """One real, non-destructive action surfaced inside the Command Palette."""

    id: str
    title: str
    subtitle: str = ""
    shortcut: str = ""
    category: str = ""
    enabled: bool = True
    callback: Callable[[], None] | None = None


class CommandPaletteDialog(QDialog):
    """Floating Obsidian ⌘K Command Palette modal wired to live workbench actions."""

    def __init__(self, commands: list[PaletteCommand], parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("commandPalette")
        self.setWindowTitle("Command Palette")
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setWindowFlag(Qt.WindowType.Dialog, True)
        self.resize(560, 410)
        self._commands = list(commands)
        self._filtered: list[PaletteCommand] = []
        self.executed_id: str | None = None

        self.setStyleSheet(
            f"QDialog#commandPalette {{ background: {theme.BG_SURFACE}; "
            f"border: 1px solid {theme.BORDER_STRONG}; border-radius: 10px; }}"
            f"QLineEdit#paletteSearch {{ background: {theme.BG_OBSIDIAN}; color: {theme.TEXT_PRIMARY}; "
            f"border: 1px solid {theme.BORDER_HAIRLINE}; border-radius: 7px; padding: 9px 12px; font-size: 14px; }}"
            f"QLineEdit#paletteSearch:focus {{ border: 1px solid {theme.ACCENT}; }}"
            f"QListWidget#paletteList {{ background: transparent; border: none; outline: 0; }}"
            f"QListWidget#paletteList::item {{ border-radius: 6px; padding: 0px; margin: 2px 0px; border: 1px solid transparent; }}"
            f"QListWidget#paletteList::item:selected {{ background: {theme.ACCENT_BG}; "
            f"border: 1px solid {theme.ACCENT_BORDER}; }}"
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 12)
        outer.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.addWidget(QLabel("COMMAND PALETTE", objectName="section"))
        hdr.addStretch()
        esc_lbl = QLabel("Esc to close · ↩ to run", objectName="muted")
        apply_tabular_to_widget(esc_lbl)
        hdr.addWidget(esc_lbl)
        outer.addLayout(hdr)

        self.search = QLineEdit()
        self.search.setObjectName("paletteSearch")
        self.search.setPlaceholderText("Type a command… (tabs, 3D/2.5D/2D, H2C/A1, Quick Fix, Diagnostics)")
        self.search.textChanged.connect(self._apply_filter)
        self.search.installEventFilter(self)
        outer.addWidget(self.search)

        self.list_widget = QListWidget()
        self.list_widget.setObjectName("paletteList")
        self.list_widget.setUniformItemSizes(False)
        self.list_widget.itemActivated.connect(lambda _item: self._execute_selected())
        self.list_widget.itemClicked.connect(lambda _item: self._execute_selected())
        outer.addWidget(self.list_widget, 1)

        self._apply_filter("")
        self.search.setFocus()

    def filtered_commands(self) -> list[PaletteCommand]:
        return list(self._filtered)

    def _row_widget(self, cmd: PaletteCommand) -> QWidget:
        w = QWidget()
        w.setStyleSheet("background: transparent;")
        w.setMinimumHeight(48)
        row = QHBoxLayout(w)
        row.setContentsMargins(12, 7, 12, 7)
        row.setSpacing(10)
        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(3)
        title = QLabel(cmd.title)
        tcol = theme.TEXT_PRIMARY if cmd.enabled else theme.TEXT_DISABLED
        title.setStyleSheet(f"color: {tcol}; font-size: 13px; font-weight: 600; background: transparent;")
        left.addWidget(title)
        if cmd.subtitle:
            sub = QLabel(cmd.subtitle)
            scol = theme.TEXT_MUTED if cmd.enabled else theme.TEXT_DISABLED
            sub.setStyleSheet(f"color: {scol}; font-size: 11px; background: transparent;")
            left.addWidget(sub)
        row.addLayout(left, 1)
        if cmd.shortcut:
            kbd = QLabel(cmd.shortcut)
            apply_tabular_to_widget(kbd)
            kbd.setStyleSheet(
                f"color: {theme.ACCENT_HI if cmd.enabled else theme.TEXT_DISABLED}; "
                f"background: {theme.BG_OBSIDIAN}; border: 1px solid {theme.BORDER_HAIRLINE}; "
                f"border-radius: 4px; padding: 3px 7px; font-size: 11px; font-weight: 600;"
            )
            row.addWidget(kbd, 0, Qt.AlignmentFlag.AlignVCenter)
        return w

    def _apply_filter(self, query: str) -> None:
        q = query.strip().lower()
        terms = [t for t in q.split() if t]
        matches: list[PaletteCommand] = []
        for cmd in self._commands:
            hay = f"{cmd.title} {cmd.subtitle} {cmd.category} {cmd.shortcut}".lower()
            if all(t in hay for t in terms):
                matches.append(cmd)
        self._filtered = matches
        self.list_widget.clear()
        for cmd in matches:
            item = QListWidgetItem(self.list_widget)
            item.setFlags(
                (Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
                if cmd.enabled
                else Qt.ItemFlag.NoItemFlags
            )
            rw = self._row_widget(cmd)
            h = max(48, rw.sizeHint().height() + 4)
            item.setSizeHint(QSize(0, h))
            self.list_widget.setItemWidget(item, rw)
        for i, cmd in enumerate(matches):
            if cmd.enabled:
                self.list_widget.setCurrentRow(i)
                break

    def _move_selection(self, delta: int) -> None:
        enabled_idxs = [i for i, c in enumerate(self._filtered) if c.enabled]
        if not enabled_idxs:
            return
        cur = self.list_widget.currentRow()
        if cur in enabled_idxs:
            pos = (enabled_idxs.index(cur) + delta) % len(enabled_idxs)
        else:
            pos = 0
        self.list_widget.setCurrentRow(enabled_idxs[pos])

    def _execute_selected(self) -> None:
        row = self.list_widget.currentRow()
        if not (0 <= row < len(self._filtered)):
            return
        cmd = self._filtered[row]
        if not cmd.enabled or cmd.callback is None:
            return
        self.executed_id = cmd.id
        self.accept()
        cmd.callback()

    def eventFilter(self, obj, event):
        if obj is self.search and event.type() == event.Type.KeyPress:
            key = event.key()
            if key == Qt.Key.Key_Down:
                self._move_selection(1)
                return True
            if key == Qt.Key.Key_Up:
                self._move_selection(-1)
                return True
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self._execute_selected()
                return True
            if key == Qt.Key.Key_Escape:
                self.reject()
                return True
        return super().eventFilter(obj, event)
