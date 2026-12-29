"""Accessible shortcuts to isolate a saved filament and read its full-mesh area."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QToolButton, QVBoxLayout, QWidget


def _ink(color):
    """Choose the higher contrast ink, including on saturated greens and yellows."""
    def linear(channel):
        return channel/12.92 if channel <= .04045 else ((channel+.055)/1.055)**2.4
    level = sum(a*linear(v) for a, v in zip((.2126,.7152,.0722), QColor(color).getRgbF()[:3]))
    return "#0B0D10" if level > .18 else "#FFFFFF"


def _area(mm2):
    return f"{mm2:,.2f}" if mm2 >= 1 else f"{mm2:.3g}"


def _label(row):
    label = f"Slot {row['slot']}   ·   {row['hex']}   ·   {row['faces']:,} faces"
    if "area_mm2" in row:
        patches = row["patches"]
        label += (f"   ·   {_area(row['area_mm2'])} mm² ({row['surface_percent']:.2f}%)"
                  f"   ·   {patches:,} " + ("patch" if patches == 1 else "patches"))
        if patches > 1:
            label += f"   ·   Smallest {_area(row['smallest_patch_mm2'])} mm²"
    return label


class PaintStrip(QWidget):
    def __init__(self, preview):
        super().__init__()
        self.preview = preview
        self.slots = {}
        self.chips = {}
        self.summary = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.row = QHBoxLayout()
        self.row.setSpacing(5)
        layout.addLayout(self.row)
        self.note = QLabel()
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(True)
        layout.addWidget(self.note)
        self.preview.paint_mode_changed.connect(self._select)
        self.preview.view_mode_changed.connect(self._mode)
        self.hide()

    def clear(self):
        self.hide()
        self.slots.clear()
        self.chips.clear()
        self.summary = ""
        while self.row.count():
            entry = self.row.takeAt(0)
            if entry.widget():
                entry.widget().hide()
                entry.widget().deleteLater()

    def load(self, view):
        self.clear()
        # Combine mesh resources once. The scene can contain multiple instances.
        for resource in view.facts["resources"]:
            for raw in resource["slots"]:
                k = raw["slot"]
                if not raw["hex"]:
                    continue
                if k in self.slots:
                    self.slots[k]["faces"] += raw["faces"]
                else:
                    self.slots[k] = dict(raw)
        if not self.slots:
            return
        for k, data in sorted(self.slots.items()):
            color = data["hex"][:7]
            chip = QToolButton()
            chip.setText(str(k))
            chip.setCheckable(True)
            chip.setFixedSize(29, 27)
            chip.setAccessibleName(_label(data))
            chip.setToolTip(_label(data))
            chip.setStyleSheet("QToolButton {background:"+color+"; color:"+_ink(color)+
                               "; font-weight:700; border:1px solid #555960; border-radius:5px; padding:0px}"
                               "QToolButton:hover,QToolButton:focus {border:2px solid #FFF}"
                               "QToolButton:checked {border:3px solid #F6C86D}")
            chip.clicked.connect(lambda _, n=k: self.preview.toggle_slot(n))
            self.row.addWidget(chip)
            self.chips[k] = chip
        self.row.addStretch()
        self.summary = f"{len(self.slots)} used slots   ·   Choose a swatch to isolate faces."
        if view.facts.get("kind") == "maquette":
            total = sum(row["area_mm2"] for row in self.slots.values())
            patches = sum(row["patches"] for row in self.slots.values())
            self.summary = (f"{len(self.slots)} slots   ·   {patches:,} connected patches   ·   "
                            f"{_area(total)} mm² total surface   ·   Select a color for patch sizes.")
        self._mode(self.preview._view_mode)

    def _mode(self, mode):
        self.setVisible(mode == "3d" and bool(self.chips))
        self._select(self.preview.canvas.paint_mode)

    def _select(self, mode):
        for k, chip in self.chips.items():
            chip.setChecked(k == mode)
        self.note.setText(_label(self.slots[mode]) if mode in self.slots else self.summary)
