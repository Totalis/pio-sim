"""Small modal dialogs."""

from __future__ import annotations

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
)

from .engine import Pattern, Wave


class ClockDialog(QDialog):
    def __init__(self, pin: int, current=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Drive GPIO{pin} with a clock")
        form = QFormLayout()
        self.period = QSpinBox()
        self.period.setRange(2, 1_000_000)
        self.period.setValue(current.period if isinstance(current, Wave) else 16)
        self.period.setSuffix(" cycles")
        self.phase = QSpinBox()
        self.phase.setRange(0, 1_000_000)
        self.phase.setValue(current.phase if isinstance(current, Wave) else 0)
        form.addRow("Period", self.period)
        form.addRow("Phase offset", self.phase)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Square wave, starting low. 50% duty; an odd period is low one cycle longer."))
        lay.addLayout(form)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

    def result_driver(self) -> Wave:
        return Wave(self.period.value(), self.phase.value())


class PatternDialog(QDialog):
    def __init__(self, pin: int, current=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Drive GPIO{pin} with a bit pattern")
        cur = current if isinstance(current, Pattern) else None
        form = QFormLayout()
        self.bits = QLineEdit(cur.bits if cur else "0100000101")
        self.bits.setPlaceholderText("e.g. 0100000101  (first bit first)")
        self.bits.textChanged.connect(self._validate)
        self.cpb = QSpinBox()
        self.cpb.setRange(1, 100000)
        self.cpb.setValue(cur.cycles_per_bit if cur else 8)
        self.cpb.setSuffix(" cycles")
        self.start = QSpinBox()
        self.start.setRange(0, 10_000_000)
        self.start.setValue(cur.start if cur else 20)
        self.start.setSuffix(" cycles")
        self.repeat = QCheckBox("Repeat forever")
        self.repeat.setChecked(bool(cur and cur.repeat))
        self.idle = QComboBox()
        self.idle.addItems(["Idle high (1)", "Idle low (0)"])
        self.idle.setCurrentIndex(0 if not cur or cur.idle else 1)
        form.addRow("Bits", self.bits)
        form.addRow("Time per bit", self.cpb)
        form.addRow("Starts at clock", self.start)
        form.addRow("Between frames", self.idle)
        form.addRow("", self.repeat)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Useful for serial inputs, e.g. a UART frame: start bit, data LSB first, stop bit."))
        lay.addLayout(form)
        self.bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.bb.accepted.connect(self.accept)
        self.bb.rejected.connect(self.reject)
        lay.addWidget(self.bb)
        self._validate()

    def _clean(self) -> str:
        return self.bits.text().replace(" ", "").replace("_", "")

    def _validate(self):
        b = self._clean()
        ok = bool(b) and set(b) <= {"0", "1"}
        self.bb.button(QDialogButtonBox.Ok).setEnabled(ok)
        self.bits.setStyleSheet("" if ok else "border-color: #ee6a62;")

    def result_driver(self) -> Pattern:
        return Pattern(
            self._clean(),
            self.cpb.value(),
            self.start.value(),
            self.repeat.isChecked(),
            1 if self.idle.currentIndex() == 0 else 0,
        )
