"""State-display widgets: cards, register bit strips, FIFOs, GPIO grid, config."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QPainter, QPen, QValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import theme as T
from .engine import FIFO_JOINS, SMConfig, round_divider
from .simfile import format_divider


class Card(QFrame):
    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 12)
        lay.setSpacing(8)
        self.header = QHBoxLayout()
        self.title = QLabel(title.upper())
        self.title.setObjectName("cardTitle")
        self.header.addWidget(self.title)
        self.header.addStretch(1)
        lay.addLayout(self.header)
        self.body = QVBoxLayout()
        self.body.setSpacing(6)
        lay.addLayout(self.body)


class MachineBar(QFrame):
    """A button for each of the four state machines, to choose the one that the window shows. Those
    that are not in use offer to add one."""

    selected = Signal(int)
    addRequested = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"MachineBar {{ background: {T.BG}; border-bottom: 1px solid {T.BORDER}; }}")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(8)
        self.buttons: List[QPushButton] = []
        self._used = [False] * 4
        for n in range(4):
            b = QPushButton()
            b.setObjectName("noMachine")
            b.setMinimumWidth(60)
            b.setFont(T.mono(9))
            b.clicked.connect(lambda _=False, n=n: self._clicked(n))
            lay.addWidget(b, 1)
            self.buttons.append(b)
        self.all_button = QToolButton()
        self.all_button.setText("All ▾")
        self.all_button.setToolTip("Start, stop or restart all of the state machines at once")
        self.all_button.setPopupMode(QToolButton.InstantPopup)
        self.all_button.hide()
        lay.addWidget(self.all_button)

    def _clicked(self, n: int):
        if self._used[n]:
            self.buttons[n].setChecked(True)  # also when it was selected already
            self.selected.emit(n)
        else:
            self.addRequested.emit(n)

    def set_machines(self, texts: Dict[int, Tuple[str, str]], selected: int):
        """(name, what it is doing) of each state machine in use, by number."""
        self.all_button.setVisible(len(texts) > 1)
        for n, b in enumerate(self.buttons):
            used = n in texts
            if used != self._used[n]:
                self._used[n] = used
                b.setObjectName("machine" if used else "noMachine")
                b.setCheckable(used)
                b.style().unpolish(b)
                b.style().polish(b)
            text = "\n".join(texts[n]) if used else f"＋ SM{n}"
            if b.text() != text:
                b.setText(text)
                b.setToolTip(f"Show state machine {n}" if used else f"Add state machine {n}")
            if used:
                b.setChecked(n == selected)


def dim_label(text="", mono=False) -> QLabel:
    l = QLabel(text)
    l.setProperty("role", "dim")
    if mono:
        l.setFont(T.mono(9.5))
    return l


def mono_label(text="", size=10.5, color=T.TEXT, bold=False) -> QLabel:
    l = QLabel(text)
    l.setFont(T.mono(size, bold))
    l.setStyleSheet(f"color: {color};")
    l.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return l


# --------------------------------------------------------------------------- #
# Registers
# --------------------------------------------------------------------------- #


class BitStrip(QWidget):
    """32 bit cells, MSB first. Click a cell to flip that bit while paused."""

    bitClicked = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.value = 0
        self.prev = 0
        self.fill = -1  # 0..32 shift counter bar (-1 = none)
        self.setMinimumHeight(30)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(32)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("Click a bit to flip it (while paused)")

    def set_value(self, value: int, prev: Optional[int] = None, fill: int = -1):
        new = (value, value if prev is None else prev, fill)
        if new != (self.value, self.prev, self.fill):
            self.value, self.prev, self.fill = new
            self.update()

    def _geom(self):
        gap, group_gap = 1.5, 5.0
        total_gaps = gap * 28 + group_gap * 7
        w = (self.width() - total_gaps) / 32
        return w, gap, group_gap

    def _cell_x(self, i: int) -> float:  # i = display index 0..31 (MSB first)
        w, gap, group_gap = self._geom()
        groups = i // 4
        return i * w + (i - groups) * gap + groups * group_gap

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, _, _ = self._geom()
        h = 22
        p.setFont(T.mono(8))
        for i in range(32):
            bit = 31 - i
            on = (self.value >> bit) & 1
            changed = on != (self.prev >> bit) & 1
            r = QRectF(self._cell_x(i), 0, w, h)
            p.setPen(QPen(T.qc(T.AMBER if changed else T.BORDER), 1.2 if changed else 1))
            p.setBrush(T.qc(T.ACCENT, 200) if on else T.qc(T.PANEL_2))
            p.drawRoundedRect(r, 3, 3)
            p.setPen(T.qc("#0c1311") if on else T.qc(T.FAINT))
            p.drawText(r, Qt.AlignCenter, "1" if on else "0")
        if self.fill >= 0:
            full = self.width()
            p.setPen(Qt.NoPen)
            p.setBrush(T.qc(T.PANEL_2))
            p.drawRoundedRect(QRectF(0, 26, full, 3), 1.5, 1.5)
            p.setBrush(T.qc(T.VIOLET))
            p.drawRoundedRect(QRectF(0, 26, full * self.fill / 32, 3), 1.5, 1.5)

    def mousePressEvent(self, e):
        x = e.position().x()
        w, _, _ = self._geom()
        for i in range(32):
            cx = self._cell_x(i)
            if cx <= x <= cx + w + 1:
                self.bitClicked.emit(31 - i)
                return


class RegisterRow(QWidget):
    bitFlipped = Signal(str, int)

    def __init__(self, name: str, key: str, has_counter: bool = False, parent=None):
        super().__init__(parent)
        self.key, self.has_counter = key, has_counter
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(3)
        top = QHBoxLayout()
        top.setSpacing(10)
        self.name = mono_label(name, 10.5, T.ACCENT, True)
        self.name.setFixedWidth(34)
        self.hex = mono_label("0x00000000", 10.5)
        self.dec = mono_label("0", 10.5, T.DIM)
        self.counter = mono_label("", 9.5, T.VIOLET)
        top.addWidget(self.name)
        top.addWidget(self.hex)
        top.addWidget(self.dec, 1)
        top.addWidget(self.counter)
        lay.addLayout(top)
        self.strip = BitStrip()
        self.strip.bitClicked.connect(lambda b: self.bitFlipped.emit(self.key, b))
        lay.addWidget(self.strip)

    def set_value(self, value: int, prev: int, counter: Optional[int] = None):
        changed = value != prev
        col = T.AMBER if changed else T.TEXT
        style = f"color: {col};"
        if style != self.hex.styleSheet():
            self.hex.setStyleSheet(style)
        self.hex.setText(f"0x{value:08X}")
        self.dec.setText(str(value))
        if counter is not None:
            label = "shifted in" if self.key == "isr" else "shifted out"
            self.counter.setText(f"{label}: {counter}/32")
        self.strip.set_value(value, prev, counter if counter is not None else -1)


class RegistersCard(Card):
    bitFlipped = Signal(str, int)

    def __init__(self, parent=None):
        super().__init__("Registers", parent)
        self.rows: Dict[str, RegisterRow] = {}
        for name, key, ctr in [("X", "x", False), ("Y", "y", False), ("ISR", "isr", True), ("OSR", "osr", True)]:
            r = RegisterRow(name, key, ctr)
            r.bitFlipped.connect(self.bitFlipped)
            self.rows[key] = r
            self.body.addWidget(r)

    def update_from(self, state, prev):
        s, p = state, prev
        self.rows["x"].set_value(s.x_register, p.x_register)
        self.rows["y"].set_value(s.y_register, p.y_register)
        self.rows["isr"].set_value(
            s.input_shift_register.contents, p.input_shift_register.contents, s.input_shift_register.counter
        )
        self.rows["osr"].set_value(
            s.output_shift_register.contents, p.output_shift_register.contents, s.output_shift_register.counter
        )


# --------------------------------------------------------------------------- #
# FIFOs
# --------------------------------------------------------------------------- #


class FifoView(QWidget):
    COLS, ROW_H = 4, 34

    def __init__(self, color: str, parent=None):
        super().__init__(parent)
        self.color = color
        self.items: List[int] = []
        self.depth = 4
        self.setFixedHeight(self.ROW_H)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_items(self, items, depth: int):
        items = list(items)
        if (items, depth) != (self.items, self.depth):
            self.items, self.depth = items, depth
            rows = max(1, (depth + self.COLS - 1) // self.COLS)
            self.setFixedHeight(rows * (self.ROW_H + 6) - 6)
            self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        gap = 6
        w = (self.width() - gap * (self.COLS - 1)) / self.COLS
        p.setFont(T.mono(9.5))
        if not self.depth:
            p.setPen(T.qc(T.FAINT))
            p.drawText(self.rect(), Qt.AlignCenter, "none: its words are joined to the other FIFO")
        for i in range(self.depth):
            row, col = divmod(i, self.COLS)
            r = QRectF(col * (w + gap), row * (self.ROW_H + gap), w, self.ROW_H - 1)
            if i < len(self.items):
                p.setPen(QPen(T.qc(self.color), 1.2))
                p.setBrush(T.qc(self.color, 40))
                p.drawRoundedRect(r, 6, 6)
                p.setPen(T.qc(T.TEXT))
                p.drawText(r, Qt.AlignCenter, f"{self.items[i]:#x}")
            else:
                p.setPen(QPen(T.qc(T.BORDER), 1, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r, 6, 6)
                p.setPen(T.qc(T.FAINT))
                p.drawText(r, Qt.AlignCenter, "empty")


# --------------------------------------------------------------------------- #
# IRQ flags
# --------------------------------------------------------------------------- #


class IrqFlags(QWidget):
    """The eight IRQ flags of the block. Click one to set or clear it, as the host can."""

    flagClicked = Signal(int, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.buttons: List[QPushButton] = []
        for n in range(8):
            b = QPushButton(str(n))
            b.setCheckable(True)
            b.setFont(T.mono(10, True))
            b.setMinimumWidth(24)
            b.setStyleSheet(
                f"QPushButton {{ padding: 4px 0; color: {T.DIM}; }}"
                f"QPushButton:checked {{ background: {T.AMBER}; color: {T.BG}; border-color: {T.AMBER}; }}"
            )
            b.clicked.connect(lambda on, n=n: self.flagClicked.emit(n, on))
            lay.addWidget(b, 1)
            self.buttons.append(b)
        self.set_flags(0)

    def set_flags(self, flags: int):
        for n, b in enumerate(self.buttons):
            on = bool(flags >> n & 1)
            b.setChecked(on)
            b.setToolTip(f"IRQ flag {n} is {'set' if on else 'clear'}: click to {'clear' if on else 'set'} it")


# --------------------------------------------------------------------------- #
# GPIO
# --------------------------------------------------------------------------- #


class PinGrid(QWidget):
    """32 GPIO chips. Click toggles an *input* pin; right-click for drivers."""

    pinToggled = Signal(int)
    driveRequested = Signal(int, str)  # pin, "clock" | "pattern" | "none"
    waveToggled = Signal(int)

    COLS = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        self.values = 0
        self.dirs = 0
        self.roles: Dict[int, str] = {}
        self.drivers: Dict[int, str] = {}
        self.shown: set = set()
        self.hover = -1
        self.setMouseTracking(True)
        self.setFixedHeight(2 * 56 + 6)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def set_state(self, values, dirs, roles, drivers, shown):
        self.values, self.dirs, self.roles, self.drivers, self.shown = values, dirs, roles, drivers, shown
        self.update()

    def _rect(self, pin: int) -> QRectF:
        gap = 4
        w = (self.width() - gap * (self.COLS - 1)) / self.COLS
        row, col = divmod(pin, self.COLS)
        return QRectF(col * (w + gap), row * 62, w, 56)

    def _pin_at(self, pos) -> int:
        for i in range(32):
            if self._rect(i).contains(pos):
                return i
        return -1

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        for pin in range(32):
            r = self._rect(pin)
            high = (self.values >> pin) & 1
            out = (self.dirs >> pin) & 1
            if out:
                base = T.GREEN
                fill = T.qc(base, 210) if high else T.qc(base, 28)
                txt = "#0c1311" if high else T.GREEN
            else:
                base = T.BLUE
                fill = T.qc(base, 200) if high else T.qc(base, 20)
                txt = "#0c1311" if high else T.BLUE
            p.setPen(QPen(T.qc(T.AMBER) if pin == self.hover else T.qc(base, 150), 1.2))
            p.setBrush(fill)
            top = QRectF(r.x(), r.y(), r.width(), 34)
            p.drawRoundedRect(top, 6, 6)
            p.setPen(T.qc(txt))
            p.setFont(T.mono(9, True))
            p.drawText(top, Qt.AlignCenter, f"{pin}\n{high}")
            tag = self.roles.get(pin, "")
            if pin in self.drivers:
                tag = (tag + "~").strip()
            p.setFont(T.mono(7.5))
            p.setPen(T.qc(T.VIOLET if pin in self.drivers else T.DIM))
            p.drawText(QRectF(r.x(), r.y() + 36, r.width(), 12), Qt.AlignCenter, tag)
            if pin in self.shown:
                p.setPen(Qt.NoPen)
                p.setBrush(T.qc(T.ACCENT))
                p.drawEllipse(QPointF(r.center().x(), r.y() + 52), 2, 2)

    def mouseMoveEvent(self, e):
        pin = self._pin_at(e.position())
        if pin != self.hover:
            self.hover = pin
            self.update()
        if pin >= 0:
            out = (self.dirs >> pin) & 1
            self.setToolTip(
                f"GPIO{pin} — {'output (driven by PIO)' if out else 'input (click to toggle)'}"
                + (f"\nroles: {self.roles[pin]}" if pin in self.roles else "")
                + (f"\ndriver: {self.drivers[pin]}" if pin in self.drivers else "")
                + "\nRight-click for more"
            )

    def leaveEvent(self, e):
        self.hover = -1
        self.update()

    def mousePressEvent(self, e):
        pin = self._pin_at(e.position())
        if pin < 0:
            return
        if e.button() == Qt.LeftButton:
            if not (self.dirs >> pin) & 1:
                self.pinToggled.emit(pin)
        elif e.button() == Qt.RightButton:
            m = QMenu(self)
            m.addAction(f"GPIO{pin}").setEnabled(False)
            m.addSeparator()
            m.addAction("Drive with clock…", lambda: self.driveRequested.emit(pin, "clock"))
            m.addAction("Drive with bit pattern…", lambda: self.driveRequested.emit(pin, "pattern"))
            a = m.addAction("Stop driving", lambda: self.driveRequested.emit(pin, "none"))
            a.setEnabled(pin in self.drivers)
            m.addSeparator()
            a = m.addAction("Show in waveform")
            a.setCheckable(True)
            a.setChecked(pin in self.shown)
            a.triggered.connect(lambda: self.waveToggled.emit(pin))
            m.exec(e.globalPosition().toPoint())


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def _leave_wheel_to_parent(self, e):
    """Scrolling the panel must not change (and so reset the run) whatever is under the mouse."""
    e.ignore()


class ConfigSpin(QSpinBox):
    wheelEvent = _leave_wheel_to_parent


class ConfigCombo(QComboBox):
    wheelEvent = _leave_wheel_to_parent


class WordSpin(QDoubleSpinBox):
    """A 32-bit unsigned value, typed in decimal or 0x hex. (QSpinBox stops at 2**31 - 1.)"""

    wheelEvent = _leave_wheel_to_parent

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDecimals(0)
        self.setRange(0, 0xFFFFFFFF)

    @staticmethod
    def _parse(text: str) -> int:
        text = text.strip().lower()
        return int(text, 16) if text.startswith("0x") else int(text)

    def textFromValue(self, value):
        return str(int(value))

    def valueFromText(self, text):
        try:
            return float(self._parse(text))
        except ValueError:
            return self.value()

    def validate(self, text, pos):
        if text.strip().lower() in ("", "0x"):
            return QValidator.Intermediate, text, pos
        try:
            ok = 0 <= self._parse(text) <= 0xFFFFFFFF
        except ValueError:
            ok = False
        return (QValidator.Acceptable if ok else QValidator.Invalid), text, pos


class DividerSpin(QDoubleSpinBox):
    """A clock divider, which the hardware has in steps of 1/256."""

    wheelEvent = _leave_wheel_to_parent

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setDecimals(8)
        self.setRange(1, 65536)

    def textFromValue(self, value):
        return format_divider(value)

    def valueFromText(self, text):
        try:
            return round_divider(float(text))
        except ValueError:
            return self.value()


def format_pins(mask: int) -> str:
    """The pins in a mask, as in ``0, 4-7``."""
    pins = [n for n in range(32) if (mask >> n) & 1]
    runs: List[List[int]] = []
    for n in pins:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])
    return ", ".join(f"{a}" if a == b else f"{a}-{b}" for a, b in runs)


def parse_pins(text: str) -> int:
    """The mask for a list of pins such as ``0, 4-7``; ValueError if it is not one."""
    mask = 0
    for part in filter(None, (p.strip() for p in text.split(","))):
        first, dash, last = part.partition("-")
        a = int(first)
        b = int(last) if dash else a
        if not 0 <= a <= b <= 31:
            raise ValueError(f"not a range of pins within 0..31: {part}")
        mask |= ((1 << (b - a + 1)) - 1) << a
    return mask


class PinListEdit(QLineEdit):
    """A set of GPIO pins, typed as in ``0, 4-7``. Text that is not (yet) one changes nothing."""

    maskChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._mask = 0
        self.textEdited.connect(self._edited)
        self.editingFinished.connect(lambda: self.setText(format_pins(self._mask)))

    def mask(self) -> int:
        return self._mask

    def setMask(self, mask: int):
        self._mask = mask
        self.setText(format_pins(mask))

    def _edited(self, text: str):
        try:
            mask = parse_pins(text)
        except ValueError:
            return
        if mask != self._mask:
            self._mask = mask
            self.maskChanged.emit()


class ConfigPanel(QWidget):
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lock = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        def spin(lo, hi, tip=""):
            s = ConfigSpin()
            s.setRange(lo, hi)
            s.setToolTip(tip)
            s.valueChanged.connect(self._emit)
            s.setFixedWidth(70)
            return s

        def row(label, *widgets):
            h = QHBoxLayout()
            l = QLabel(label)
            l.setFixedWidth(110)
            h.addWidget(l)
            for w in widgets:
                h.addWidget(w)
            h.addStretch(1)
            return h

        note = dim_label(
            "Changes apply from the current cycle on, without a reset. As on the hardware, pins that you map then "
            "keep their direction."
        )
        note.setWordWrap(True)
        lay.addWidget(note)

        pins = Card("Pin mapping")
        self.in_base = spin(0, 31)
        self.out_base, self.out_count = spin(0, 31), spin(0, 32)
        self.set_base, self.set_count = spin(0, 31), spin(0, 5)
        self.side_base = spin(0, 31)
        self.jmp_pin = spin(0, 31)
        pins.body.addLayout(row("IN pins", dim_label("base"), self.in_base))
        pins.body.addLayout(row("OUT pins", dim_label("base"), self.out_base, dim_label("count"), self.out_count))
        pins.body.addLayout(row("SET pins", dim_label("base"), self.set_base, dim_label("count"), self.set_count))
        pins.body.addLayout(row("Side-set", dim_label("base"), self.side_base))
        pins.body.addLayout(row("JMP PIN", dim_label("gpio"), self.jmp_pin))
        self.outputs_init = QCheckBox("Mapped pins start as outputs")
        self.outputs_init.setToolTip("Like the host calling pio_sm_set_consecutive_pindirs() before the program runs")
        self.outputs_init.toggled.connect(self._emit)
        pins.body.addWidget(self.outputs_init)
        note = dim_label("IN, MOV from PINS and WAIT PIN count from the IN base. WAIT GPIO and JMP PIN use absolute GPIO numbers.")
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {T.FAINT}; font-size: 11px;")
        pins.body.addWidget(note)
        lay.addWidget(pins)

        timing = Card("Timing")
        self.divider = DividerSpin()
        self.divider.setFixedWidth(110)
        self.divider.setToolTip("Cycles of the system clock for each cycle of the state machine, in steps of 1/256")
        self.divider.valueChanged.connect(self._emit)
        timing.body.addLayout(row("Clock divider", self.divider))
        self.sync_bypass = PinListEdit()
        self.sync_bypass.setPlaceholderText("none")
        self.sync_bypass.setToolTip(
            "Pins whose input synchronizer is bypassed, such as 0, 4-7 (INPUT_SYNC_BYPASS): 2 cycles less delay"
        )
        self.sync_bypass.setFixedWidth(150)
        self.sync_bypass.maskChanged.connect(self._emit)
        timing.body.addLayout(row("Bypass sync on", dim_label("gpio"), self.sync_bypass))
        note = dim_label(
            "As on the hardware, programs see outside signals 3 cycles late, and their own outputs 4 cycles after "
            "writing them. WAIT GPIO and JMP PIN see both 1 cycle sooner."
        )
        note.setWordWrap(True)
        note.setStyleSheet(f"color: {T.FAINT}; font-size: 11px;")
        timing.body.addWidget(note)
        lay.addWidget(timing)

        shift = Card("Shift registers")
        self.isr_dir, self.osr_dir = ConfigCombo(), ConfigCombo()
        for c in (self.isr_dir, self.osr_dir):
            c.addItems(["Right (LSB first)", "Left (MSB first)"])
            c.currentIndexChanged.connect(self._emit)
        self.autopush = QCheckBox("Autopush at")
        self.push_thr = spin(1, 32)
        self.autopull = QCheckBox("Autopull at")
        self.pull_thr = spin(1, 32)
        self.autopush.toggled.connect(self._emit)
        self.autopull.toggled.connect(self._emit)
        shift.body.addLayout(row("ISR shift", self.isr_dir))
        shift.body.addLayout(row("OSR shift", self.osr_dir))
        h = QHBoxLayout()
        h.addWidget(self.autopush)
        h.addWidget(self.push_thr)
        h.addWidget(dim_label("bits"))
        h.addSpacing(14)
        h.addWidget(self.autopull)
        h.addWidget(self.pull_thr)
        h.addWidget(dim_label("bits"))
        h.addStretch(1)
        shift.body.addLayout(h)
        lay.addWidget(shift)

        fifo = Card("FIFOs and status")
        self.fifo_join = ConfigCombo()
        self.fifo_join.addItems(["TX 4, RX 4", "TX 8, no RX", "RX 8, no TX"])  # as in FIFO_JOINS
        self.fifo_join.setToolTip("FJOIN_TX and FJOIN_RX. Changing it empties both FIFOs.")
        self.fifo_join.currentIndexChanged.connect(self._emit)
        self.status_sel = ConfigCombo()
        self.status_sel.addItems(["TX", "RX"])
        self.status_sel.currentIndexChanged.connect(self._emit)
        self.status_n = spin(0, 15, "MOV from STATUS gives all ones while the FIFO has fewer words than this, otherwise 0")
        fifo.body.addLayout(row("FIFO words", self.fifo_join))
        fifo.body.addLayout(row("STATUS is ~0 if", self.status_sel, dim_label("has fewer than"), self.status_n, dim_label("words")))
        lay.addWidget(fifo)

        special = Card("Special OUT behaviour")
        self.out_sticky = QCheckBox("Repeat the latest write on every cycle")
        self.out_sticky.setToolTip("OUT_STICKY: writes the pins of the latest OUT, MOV or SET again on each cycle")
        self.inline_out_en = QCheckBox("Write only if this data bit is 1:")
        self.inline_out_en.setToolTip("INLINE_OUT_EN and OUT_EN_SEL: OUT and MOV leave the pins alone when the bit is 0")
        self.out_en_sel = spin(0, 31)
        self.out_sticky.toggled.connect(self._emit)
        self.inline_out_en.toggled.connect(self._emit)
        special.body.addWidget(self.out_sticky)
        h = QHBoxLayout()
        h.addWidget(self.inline_out_en)
        h.addWidget(self.out_en_sel)
        h.addStretch(1)
        special.body.addLayout(h)
        lay.addWidget(special)

        init = Card("Start-up (used at the next reset)")
        self.start_pc = spin(0, 31)
        self.init_x, self.init_y, self.init_isr = WordSpin(), WordSpin(), WordSpin()
        for s in (self.init_x, self.init_y, self.init_isr):
            s.setToolTip("Decimal or 0x hex")
            s.setFixedWidth(110)
            s.valueChanged.connect(self._emit)
        init.body.addLayout(row("Start PC", self.start_pc))
        init.body.addLayout(row("Initial X / Y", self.init_x, self.init_y))
        init.body.addLayout(row("Initial ISR", self.init_isr))
        lay.addWidget(init)
        lay.addStretch(1)

    def _emit(self, *_):
        if not self._lock:
            self.changed.emit()

    def load(self, c: SMConfig):
        self._lock = True
        self.in_base.setValue(c.in_base)
        self.out_base.setValue(c.out_base)
        self.out_count.setValue(c.out_count)
        self.set_base.setValue(c.set_base)
        self.set_count.setValue(c.set_count)
        self.side_base.setValue(c.sideset_base)
        self.jmp_pin.setValue(c.jmp_pin)
        self.outputs_init.setChecked(c.outputs_init)
        self.sync_bypass.setMask(c.sync_bypass)
        self.isr_dir.setCurrentIndex(0 if c.shift_isr_right else 1)
        self.osr_dir.setCurrentIndex(0 if c.shift_osr_right else 1)
        self.autopush.setChecked(c.autopush)
        self.push_thr.setValue(c.push_threshold)
        self.autopull.setChecked(c.autopull)
        self.pull_thr.setValue(c.pull_threshold)
        self.fifo_join.setCurrentIndex(FIFO_JOINS.index(c.fifo_join))
        self.status_sel.setCurrentIndex(c.status_sel)
        self.status_n.setValue(c.status_n)
        self.out_sticky.setChecked(c.out_sticky)
        self.inline_out_en.setChecked(c.inline_out_en)
        self.out_en_sel.setValue(c.out_en_sel)
        self.divider.setValue(c.clock_divider)
        self.start_pc.setValue(c.start_pc)
        self.init_x.setValue(c.init_x)
        self.init_y.setValue(c.init_y)
        self.init_isr.setValue(c.init_isr)
        self._lock = False

    def to_config(self, base: SMConfig) -> SMConfig:
        c = SMConfig.from_dict(base.to_dict())
        c.in_base = self.in_base.value()
        c.out_base, c.out_count = self.out_base.value(), self.out_count.value()
        c.set_base, c.set_count = self.set_base.value(), self.set_count.value()
        c.sideset_base, c.jmp_pin = self.side_base.value(), self.jmp_pin.value()
        c.outputs_init = self.outputs_init.isChecked()
        c.sync_bypass = self.sync_bypass.mask()
        c.shift_isr_right = self.isr_dir.currentIndex() == 0
        c.shift_osr_right = self.osr_dir.currentIndex() == 0
        c.autopush, c.push_threshold = self.autopush.isChecked(), self.push_thr.value()
        c.autopull, c.pull_threshold = self.autopull.isChecked(), self.pull_thr.value()
        c.fifo_join = FIFO_JOINS[self.fifo_join.currentIndex()]
        c.status_sel, c.status_n = self.status_sel.currentIndex(), self.status_n.value()
        c.out_sticky = self.out_sticky.isChecked()
        c.inline_out_en, c.out_en_sel = self.inline_out_en.isChecked(), self.out_en_sel.value()
        c.clock_divider = round_divider(self.divider.value())
        c.start_pc = self.start_pc.value()
        c.init_x, c.init_y, c.init_isr = (int(s.value()) for s in (self.init_x, self.init_y, self.init_isr))
        return c
