"""Maker Suite 2026 Obsidian Workbench palette and unified Qt stylesheet tokens."""
from __future__ import annotations

# Deep matte slate-obsidian surfaces
BG_OBSIDIAN = "#111417"
BG_SURFACE = "#171c22"
BG_INSET = "#14181e"
BG_CARD = "#1b2128"
BG_CARD_ALT = "#1f262f"
BG_CARD_ACTIVE = "#222a34"
BG_INPUT = "#111417"

# Crisp 1px hairlines
BORDER_HAIRLINE = "#28303b"
BORDER_STRONG = "#3a4656"
BORDER_DIVIDER = "#1e242c"

# Typography
TEXT_PRIMARY = "#edf1f5"
TEXT_SECONDARY = "#c2ccd6"
TEXT_MUTED = "#8f9baa"
TEXT_DISABLED = "#5f6a77"

# Semantic accents
ACCENT = "#d6b985"          # brass primary
ACCENT_HI = "#ebd3a6"       # luminous brass hover / active text
ACCENT_BG = "#282218"       # muted brass wash
ACCENT_BORDER = "#75603c"   # brass hairline
ACCENT_DIM = "#3b3428"      # disabled brass button fill
ACCENT_INK = "#14120d"      # dark ink on solid brass

GOOD = "#6ce39a"            # emerald ok / fixed
GOOD_HI = "#9df0bc"
GOOD_BG = "#14271e"
GOOD_BORDER = "#2d6b47"

BAD = "#e06c75"             # crimson error / active defect
BAD_BG = "#2c171a"
BAD_BORDER = "#74363c"

INFO = "#6cb6ff"            # subtle Z-axis / info accent

STYLE = f"""
QWidget {{
    background: {BG_OBSIDIAN};
    color: {TEXT_PRIMARY};
    font-family: '.AppleSystemUIFont';
    font-size: 13px;
}}
QWidget#inspector {{
    background: {BG_SURFACE};
}}
QFrame#card {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 7px;
}}
QFrame#headerBar {{
    background: {BG_SURFACE};
    border-bottom: 1px solid {BORDER_HAIRLINE};
}}
QFrame#reloadBanner {{
    background: {ACCENT_BG};
    border: 1px solid {ACCENT_BORDER};
    border-radius: 6px;
}}
QFrame#orientStrip {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
}}
QFrame#plannedStrip {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
}}
QFrame#plannedStrip[tone='active'] {{
    background: {BG_CARD_ALT};
    border: 1px solid {BORDER_STRONG};
}}
QFrame#plannedStrip[tone='warn'] {{
    background: {ACCENT_BG};
    border: 1px solid {ACCENT_BORDER};
}}
QFrame#sessionStrip {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
}}
QFrame#compareStrip {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
}}
QFrame#compareStrip[tone='good'] {{
    background: {GOOD_BG};
    border: 1px solid {GOOD_BORDER};
}}
QFrame#compareStrip[tone='warn'] {{
    background: {ACCENT_BG};
    border: 1px solid {ACCENT_BORDER};
}}
QLabel {{
    background: transparent;
}}
QLabel#muted {{
    color: {TEXT_MUTED};
    font-size: 12px;
}}
QLabel#section {{
    color: {TEXT_SECONDARY};
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.4px;
}}
QPushButton {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
    padding: 6px 12px;
    color: {TEXT_PRIMARY};
}}
QPushButton:hover {{
    background: {BG_CARD_ACTIVE};
    border-color: {BORDER_STRONG};
}}
QPushButton:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
    border: 1px solid {ACCENT};
}}
QPushButton:disabled {{
    color: {TEXT_DISABLED};
    background: {BG_INSET};
    border-color: {BORDER_DIVIDER};
}}
QPushButton#heal, QPushButton#go {{
    background: {ACCENT};
    color: {ACCENT_INK};
    font-weight: 600;
    border: 1px solid {ACCENT_HI};
    padding: 9px 16px;
    border-radius: 6px;
}}
QPushButton#heal:hover, QPushButton#go:hover {{
    background: {ACCENT_HI};
    border-color: {ACCENT_HI};
}}
QPushButton#heal:disabled, QPushButton#go:disabled {{
    background: {ACCENT_DIM};
    border-color: {BORDER_HAIRLINE};
    color: {TEXT_MUTED};
}}
QPushButton#quickFix {{
    background: {BG_CARD_ALT};
    color: {ACCENT_HI};
    font-weight: 600;
    border: 1px solid {ACCENT_BORDER};
    padding: 8px 14px;
    border-radius: 6px;
}}
QPushButton#quickFix:hover {{
    background: {ACCENT_BG};
    border-color: {ACCENT};
}}
QPushButton#quickFix:disabled {{
    color: {TEXT_DISABLED};
    background: {BG_INSET};
    border-color: {BORDER_DIVIDER};
}}
QPushButton[class='sessionRow'], QPushButton[class='sessionRowOn'] {{
    text-align: left;
    padding: 4px 8px;
    border-radius: 5px;
    font-size: 11px;
}}
QPushButton[class='sessionRow'] {{
    background: {BG_INPUT};
    border: 1px solid {BORDER_DIVIDER};
    color: {TEXT_SECONDARY};
}}
QPushButton[class='sessionRow']:hover {{
    background: {BG_CARD_ACTIVE};
    border-color: {BORDER_STRONG};
    color: {TEXT_PRIMARY};
}}
QPushButton[class='sessionRowOn'] {{
    background: {ACCENT_BG};
    border: 1px solid {ACCENT};
    color: {ACCENT_HI};
    font-weight: 600;
}}
QPushButton#clear, QPushButton#link {{
    background: transparent;
    border: none;
    color: {TEXT_MUTED};
    padding: 4px 7px;
}}
QPushButton#clear:hover, QPushButton#link:hover {{
    color: {ACCENT_HI};
}}
QPushButton[class='seg'], QPushButton[class='segOn'] {{
    padding: 5px 11px;
    border: 1px solid transparent;
    border-radius: 5px;
    background: transparent;
    color: {TEXT_MUTED};
}}
QPushButton[class='seg']:hover {{
    color: {TEXT_PRIMARY};
    background: {BG_CARD};
}}
QPushButton[class='segOn'] {{
    background: {BG_CARD_ACTIVE};
    border-color: {BORDER_STRONG};
    color: {ACCENT_HI};
    font-weight: 600;
}}
QPushButton[class='chip'], QPushButton[class='chipOn'] {{
    padding: 4px 8px;
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 5px;
    background: {BG_CARD};
    color: {TEXT_SECONDARY};
    font-size: 11px;
    font-weight: 500;
}}
QPushButton[class='chip']:hover {{
    background: {BG_CARD_ACTIVE};
    border-color: {BORDER_STRONG};
    color: {TEXT_PRIMARY};
}}
QPushButton[class='chipOn'] {{
    background: {ACCENT_BG};
    border-color: {ACCENT};
    color: {ACCENT_HI};
    font-weight: 600;
}}
QPushButton[class='pillOk'], QPushButton[class='pillWarn'],
QPushButton[class='pillBad'], QPushButton[class='pillMuted'],
QPushButton[class='kbdChip'] {{
    padding: 3px 9px;
    border-radius: 10px;
    font-size: 11px;
    font-weight: 600;
}}
QPushButton[class='pillOk'] {{
    background: {GOOD_BG};
    border: 1px solid {GOOD_BORDER};
    color: {GOOD};
}}
QPushButton[class='pillOk']:hover {{
    background: #1a3326;
    border-color: {GOOD};
}}
QPushButton[class='pillWarn'] {{
    background: {ACCENT_BG};
    border: 1px solid {ACCENT_BORDER};
    color: {ACCENT_HI};
}}
QPushButton[class='pillWarn']:hover {{
    background: #332b1e;
    border-color: {ACCENT};
}}
QPushButton[class='pillBad'] {{
    background: {BAD_BG};
    border: 1px solid {BAD_BORDER};
    color: {BAD};
}}
QPushButton[class='pillBad']:hover {{
    background: #3a1d21;
    border-color: {BAD};
}}
QPushButton[class='pillMuted'] {{
    background: {BG_CARD};
    border: 1px solid {BORDER_HAIRLINE};
    color: {TEXT_MUTED};
}}
QPushButton[class='pillMuted']:hover {{
    background: {BG_CARD_ACTIVE};
    border-color: {BORDER_STRONG};
    color: {TEXT_PRIMARY};
}}
QPushButton[class='kbdChip'] {{
    background: {BG_INPUT};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
    color: {TEXT_SECONDARY};
    padding: 4px 10px;
}}
QPushButton[class='kbdChip']:hover {{
    border-color: {ACCENT};
    color: {ACCENT_HI};
    background: {ACCENT_BG};
}}
QSpinBox, QDoubleSpinBox, QLineEdit, QComboBox {{
    background: {BG_INPUT};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 5px;
    padding: 5px 8px;
    color: {TEXT_PRIMARY};
}}
QSpinBox, QDoubleSpinBox {{
    min-width: 68px;
}}
QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {{
    border: 1px solid {ACCENT};
}}
QComboBox:hover {{
    border-color: {BORDER_STRONG};
}}
QComboBox:disabled, QLineEdit:disabled, QPlainTextEdit:disabled {{
    color: {TEXT_DISABLED};
    background: {BG_INSET};
    border-color: {BORDER_DIVIDER};
}}
QComboBox QAbstractItemView {{
    background: {BG_SURFACE};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_STRONG};
    selection-background-color: {ACCENT_BG};
    selection-color: {ACCENT_HI};
    outline: 0;
}}
QPlainTextEdit {{
    background: {BG_INPUT};
    border: 1px solid {BORDER_HAIRLINE};
    border-radius: 6px;
    padding: 6px 8px;
    color: {TEXT_PRIMARY};
}}
QMenuBar {{
    background: {BG_SURFACE};
    color: {TEXT_SECONDARY};
    border-bottom: 1px solid {BORDER_HAIRLINE};
}}
QMenuBar::item:selected {{
    background: {BG_CARD_ACTIVE};
    color: {ACCENT_HI};
}}
QMenu {{
    background: {BG_SURFACE};
    color: {TEXT_PRIMARY};
    border: 1px solid {BORDER_STRONG};
}}
QMenu::item:selected {{
    background: {ACCENT_BG};
    color: {ACCENT_HI};
}}
QCheckBox {{
    color: {TEXT_PRIMARY};
    font-size: 12px;
    background: transparent;
    spacing: 8px;
}}
QCheckBox:disabled {{
    color: {TEXT_DISABLED};
}}
QCheckBox::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {BORDER_STRONG};
    border-radius: 3px;
    background: {BG_INPUT};
}}
QCheckBox::indicator:checked {{
    background: {ACCENT};
    border-color: {ACCENT};
}}
QCheckBox::indicator:disabled {{
    border-color: {BORDER_HAIRLINE};
}}
QScrollArea {{
    border: none;
    background: transparent;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 7px;
}}
QScrollBar::handle:vertical {{
    background: {BORDER_STRONG};
    border-radius: 3px;
    min-height: 24px;
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QSplitter::handle {{
    background: {BORDER_HAIRLINE};
    width: 1px;
    height: 1px;
}}
QTabWidget::pane {{
    border: none;
    border-top: 1px solid {BORDER_HAIRLINE};
    background: {BG_OBSIDIAN};
}}
QTabBar {{
    background: {BG_SURFACE};
}}
QTabBar::tab {{
    background: transparent;
    color: {TEXT_MUTED};
    padding: 7px 16px;
    border-bottom: 2px solid transparent;
    font-weight: 500;
}}
QTabBar::tab:selected {{
    color: {ACCENT_HI};
    border-bottom: 2px solid {ACCENT};
    font-weight: 600;
}}
QTabBar::tab:hover {{
    color: {TEXT_PRIMARY};
}}
"""
