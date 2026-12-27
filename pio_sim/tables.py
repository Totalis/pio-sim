"""Execution trace (virtual table) and assembled program listing."""

from __future__ import annotations

from typing import Callable, List

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableView, QTableWidget, QTableWidgetItem

from . import theme as T
from .engine import Session

COLUMNS = ["#", "Clock", "Cycles", "PC", "Instruction", "X", "Y", "GPIO", "IRQ", "Note"]


class TraceModel(QAbstractTableModel):
    """A row for each entry of the trace, except those that the clock divider skips: these count as
    cycles of the row before."""

    def __init__(self, get_session: Callable[[], Session]):
        super().__init__()
        self.get_session = get_session
        self._shown: List[int] = []  # the trace entry of each row
        self._seen = 0  # entries of the trace that have been looked at
        self._trim = 0
        self.mono = T.mono(9.5)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._shown)

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return COLUMNS[section]
        return None

    def reset(self):
        """Start again, for the trace of another state machine or after a reset."""
        self.beginResetModel()
        self._shown, self._seen, self._trim = [], 0, self.get_session().trimmed
        self.endResetModel()
        self.sync()

    def sync(self):
        """Bring the model in line with the session's trace; returns True if rows were added."""
        s = self.get_session()
        trace = s.sm.trace
        n = len(trace)
        if s.trimmed != self._trim or n < self._seen:
            self.beginResetModel()
            if s.trimmed != self._trim:
                self._shown = [i for i in range(n) if trace[i].idle != "divider"]
            else:
                while self._shown and self._shown[-1] >= n:
                    self._shown.pop()
            self._seen, self._trim = n, s.trimmed
            self.endResetModel()
            return True
        new = [i for i in range(self._seen, n) if trace[i].idle != "divider"]
        self._seen = n
        if new:
            self.beginInsertRows(QModelIndex(), len(self._shown), len(self._shown) + len(new) - 1)
            self._shown += new
            self.endInsertRows()
        return bool(new)

    def data(self, index, role=Qt.DisplayRole):
        s = self.get_session()
        row = index.row()
        if row >= len(self._shown) or self._shown[row] >= len(s.sm.trace):
            return None
        r = self._shown[row]
        e = s.sm.trace[r]
        c = index.column()
        if role == Qt.DisplayRole:
            if c == 0:
                return s.trimmed + r + 1
            if c == 1:
                return e.clock
            if c == 2:
                last = row + 1 == len(self._shown) or self._shown[row + 1] >= len(s.sm.trace)
                return (s.clock if last else s.sm.trace[self._shown[row + 1]].clock) - e.clock
            if c == 3:
                return e.pc
            if c == 4:
                return s.sm.entry_text(e)
            if c == 5:
                return f"{e.x:#x}"
            if c == 6:
                return f"{e.y:#x}"
            if c == 7:
                return f"{e.pins:08X}"
            if c == 8:
                return " ".join(str(n) for n in range(8) if e.irq >> n & 1)
            if c == 9:
                if e.idle:
                    return e.idle
                if e.delay:
                    return f"delay {e.delay}/{e.delay_total}"
                return "stalled" if e.stalled else (f"+{e.delay_total} delay" if e.delay_total else "")
        elif role == Qt.FontRole:
            return self.mono
        elif role == Qt.ForegroundRole:
            if e.idle:
                return QBrush(T.qc(T.FAINT))
            if e.stalled:
                return QBrush(T.qc(T.AMBER))
            if e.delay:
                return QBrush(T.qc(T.DELAY))
            if c in (0, 1, 2):
                return QBrush(T.qc(T.DIM))
            if c == 4:
                return QBrush(T.qc(T.TEXT))
        elif role == Qt.TextAlignmentRole and c in (0, 1, 2, 3, 5, 6, 7):
            return int(Qt.AlignRight | Qt.AlignVCenter)
        elif role == Qt.TextAlignmentRole and c == 8:
            return int(Qt.AlignCenter)
        return None


class TraceView(QTableView):
    def __init__(self, get_session: Callable[[], Session]):
        super().__init__()
        self.model_ = TraceModel(get_session)
        self.setModel(self.model_)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(22)
        self.setShowGrid(False)
        self.setAlternatingRowColors(False)
        hh = self.horizontalHeader()
        hh.setHighlightSections(False)
        hh.setSectionResizeMode(QHeaderView.Interactive)
        for i, w in enumerate([60, 70, 60, 44, 240, 90, 90, 90, 70, 80]):
            self.setColumnWidth(i, w)
        hh.setStretchLastSection(True)
        self.follow = True

    def refresh(self):
        grew = self.model_.sync()
        if grew and self.follow:
            self.scrollToBottom()


class ListingTable(QTableWidget):
    """Assembled program: address, opcode, delay/side-set, source."""

    HEAD = ["Addr", "Opcode", "Delay", "Side", "Instruction", ""]

    def __init__(self):
        super().__init__(0, len(self.HEAD))
        self._offset = 0  # address of the first row
        self.setHorizontalHeaderLabels(self.HEAD)
        self.verticalHeader().hide()
        self.setShowGrid(False)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.horizontalHeader().setStretchLastSection(True)
        for i, w in enumerate([50, 80, 60, 50, 260]):
            self.setColumnWidth(i, w)
        self.verticalHeader().setDefaultSectionSize(22)
        self.mono = T.mono(9.5)

    def load(self, program):
        self._offset = program.offset
        self.setRowCount(0)
        for ins in program.instructions:
            r = self.rowCount()
            self.insertRow(r)
            side = "" if ins.side is None else str(ins.side)
            marks = []
            if ins.addr == program.wrap_target:
                marks.append("wrap target ↴")
            if ins.addr == program.wrap_top:
                marks.append("wrap ↰")
            for c, text in enumerate([str(ins.addr), f"0x{ins.opcode:04X}", str(ins.delay), side, ins.text, "  ".join(marks)]):
                it = QTableWidgetItem(text)
                it.setFont(self.mono)
                if c in (0, 1, 2, 3):
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                if c in (0, 1):
                    it.setForeground(QBrush(T.qc(T.DIM)))
                if c == 5:
                    it.setForeground(QBrush(T.qc(T.VIOLET)))
                self.setItem(r, c, it)

    def highlight(self, pc: int):
        row = pc - self._offset
        if 0 <= row < self.rowCount():
            self.selectRow(row)
        else:
            self.clearSelection()
