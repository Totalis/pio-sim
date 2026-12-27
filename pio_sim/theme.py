"""Colours, fonts and the application stylesheet."""

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

# Design tokens (dark, cool neutrals; teal = signal/accent, amber = "now").
BG = "#13151a"
PANEL = "#1a1d23"
PANEL_2 = "#21252d"
RAISED = "#2a2f39"
BORDER = "#2f3541"
TEXT = "#d7dbe3"
DIM = "#8892a2"
FAINT = "#566070"
ACCENT = "#46c2b0"
AMBER = "#f0b24b"
RED = "#ee6a62"
BLUE = "#6aa8ff"
GREEN = "#5ed48e"
VIOLET = "#a78bfa"
DELAY = "#e879a6"  # idle cycles of an instruction's [delay]

MONO_FAMILIES = ["JetBrains Mono", "Fira Code", "DejaVu Sans Mono", "Menlo", "Consolas", "Liberation Mono", "monospace"]


def mono(size: float = 10, bold: bool = False) -> QFont:
    f = QFont()
    f.setFamilies(MONO_FAMILIES)
    f.setStyleHint(QFont.Monospace)
    f.setPointSizeF(size)
    f.setBold(bold)
    return f


def qc(hex_: str, alpha: int = 255) -> QColor:
    c = QColor(hex_)
    c.setAlpha(alpha)
    return c


def apply_theme(app: QApplication):
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.Window, qc(BG))
    pal.setColor(QPalette.WindowText, qc(TEXT))
    pal.setColor(QPalette.Base, qc(PANEL))
    pal.setColor(QPalette.AlternateBase, qc(PANEL_2))
    pal.setColor(QPalette.Text, qc(TEXT))
    pal.setColor(QPalette.Button, qc(RAISED))
    pal.setColor(QPalette.ButtonText, qc(TEXT))
    pal.setColor(QPalette.Highlight, qc(ACCENT, 90))
    pal.setColor(QPalette.HighlightedText, qc(TEXT))
    pal.setColor(QPalette.ToolTipBase, qc(RAISED))
    pal.setColor(QPalette.ToolTipText, qc(TEXT))
    pal.setColor(QPalette.PlaceholderText, qc(FAINT))
    pal.setColor(QPalette.Disabled, QPalette.Text, qc(FAINT))
    pal.setColor(QPalette.Disabled, QPalette.ButtonText, qc(FAINT))
    pal.setColor(QPalette.Disabled, QPalette.WindowText, qc(FAINT))
    app.setPalette(pal)
    app.setStyleSheet(STYLESHEET)


STYLESHEET = f"""
* {{ outline: none; }}
QMainWindow, QDialog {{ background: {BG}; }}
QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {BORDER}; padding: 4px 6px; }}

QMenuBar {{ background: {BG}; color: {TEXT}; }}
QMenuBar::item:selected {{ background: {RAISED}; }}
QMenu {{ background: {PANEL_2}; border: 1px solid {BORDER}; padding: 4px; }}
QMenu::item {{ padding: 5px 22px 5px 14px; border-radius: 4px; }}
QMenu::item:selected {{ background: {RAISED}; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 6px; }}

QToolBar {{ background: {PANEL}; border: none; border-bottom: 1px solid {BORDER}; spacing: 4px; padding: 5px 8px; }}
QToolBar::separator {{ width: 1px; background: {BORDER}; margin: 4px 8px; }}
QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 6px; padding: 5px 10px; color: {TEXT}; }}
QToolButton:hover {{ background: {RAISED}; }}
QToolButton:pressed {{ background: {BORDER}; }}
QToolButton:checked {{ background: {RAISED}; border-color: {ACCENT}; }}
QToolButton:disabled {{ color: {FAINT}; }}
QToolButton::menu-indicator {{ image: none; width: 0; }}
QToolButton#primary {{ background: {ACCENT}; color: #0c1311; font-weight: 600; }}
QToolButton#primary:hover {{ background: #5fd2c1; }}
QToolButton#primary:disabled {{ background: {RAISED}; color: {FAINT}; }}
QToolButton#danger {{ background: {AMBER}; color: #1c1405; font-weight: 600; }}

QPushButton {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 6px; padding: 4px 12px; }}
QPushButton:hover {{ border-color: {FAINT}; }}
QPushButton:pressed {{ background: {BORDER}; }}
QPushButton:disabled {{ color: {FAINT}; }}
QPushButton#machine {{ background: {PANEL}; text-align: left; padding: 5px 10px; }}
QPushButton#machine:hover {{ border-color: {FAINT}; }}
QPushButton#machine:checked {{ background: {RAISED}; border-color: {ACCENT}; }}
QPushButton#noMachine {{ background: transparent; border: 1px dashed {BORDER}; color: {DIM}; padding: 5px 10px; }}
QPushButton#noMachine:hover {{ border-color: {FAINT}; color: {TEXT}; }}

QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QTextEdit {{
    background: {PANEL}; border: 1px solid {BORDER}; border-radius: 6px; padding: 3px 6px; selection-background-color: #2c5f58; }}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 14px; border: none; background: transparent; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{ background: {PANEL_2}; border: 1px solid {BORDER}; selection-background-color: {RAISED}; }}
QCheckBox {{ spacing: 7px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {FAINT}; border-radius: 4px; background: {PANEL}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}

QTabWidget::pane {{ border: none; border-top: 1px solid {BORDER}; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{ background: transparent; color: {DIM}; padding: 7px 16px; border: none; border-bottom: 2px solid transparent; }}
QTabBar::tab:selected {{ color: {TEXT}; border-bottom: 2px solid {ACCENT}; }}
QTabBar::tab:hover:!selected {{ color: {TEXT}; }}

QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 11px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {RAISED}; border-radius: 5px; min-height: 28px; }}
QScrollBar::handle:vertical:hover {{ background: {FAINT}; }}
QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {RAISED}; border-radius: 5px; min-width: 28px; }}
QScrollBar::handle:horizontal:hover {{ background: {FAINT}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

QSplitter::handle {{ background: {BORDER}; }}
QSplitter::handle:horizontal {{ width: 1px; }}
QSplitter::handle:vertical {{ height: 1px; }}

QTableView, QListWidget, QTableWidget {{ background: {PANEL}; alternate-background-color: {PANEL}; border: none;
    gridline-color: transparent; selection-background-color: #254a46; selection-color: {TEXT}; }}
QHeaderView::section {{ background: {PANEL_2}; color: {DIM}; border: none; border-bottom: 1px solid {BORDER};
    padding: 4px 8px; font-weight: 600; }}
QListWidget::item {{ padding: 3px 8px; }}

QFrame#card {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; }}
QLabel#cardTitle {{ color: {DIM}; font-size: 10px; font-weight: 700; letter-spacing: 1px; }}
QLabel[role="dim"] {{ color: {DIM}; }}
QLabel[role="mono"] {{ font-family: "JetBrains Mono", "DejaVu Sans Mono", monospace; }}

QStatusBar {{ background: {PANEL}; border-top: 1px solid {BORDER}; color: {DIM}; }}
QStatusBar::item {{ border: none; }}
QSlider::groove:horizontal {{ height: 4px; background: {RAISED}; border-radius: 2px; }}
QSlider::handle:horizontal {{ width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; background: {ACCENT}; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
"""
