"""Execution trace (virtual table) and assembled program listing."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QBrush
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableView, QTableWidget, QTableWidgetItem

from . import theme as T
from .engine import Session

COLUMNS = ["#", "Clock", "Cycles", "PC", "Instruction", "X", "Y", "GPIO", "Note"]


class TraceModel(QAbstractTableModel):
    def __init__(self, get_session: Callable[[], Session]):
        super().__init__()
        self.get_session = get_session
        self._rows = 0
        self._trim = 0
        self.mono = T.mono(9.5)

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else self._rows

    def columnCount(self, parent=QModelIndex()):
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return COLUMNS[section]
        return None

    def sync(self):
        """Bring the model in line with the session's trace; returns True if rows were added."""
        s = self.get_session()
        n = len(s.trace)
        if s.trimmed != self._trim or n < self._rows:
            self.beginResetModel()
            self._rows, self._trim = n, s.trimmed
            self.endResetModel()
            return True
        if n > self._rows:
            self.beginInsertRows(QModelIndex(), self._rows, n - 1)
            self._rows = n
            self.endInsertRows()
            return True
        return False

    def data(self, index, role=Qt.DisplayRole):
        s = self.get_session()
        r = index.row()
        if r >= len(s.trace):
            return None
        e = s.trace[r]
        c = index.column()
        if role == Qt.DisplayRole:
            if c == 0:
                return s.trimmed + r + 1
            if c == 1:
                return e.clock
            if c == 2:
                return e.cycles
            if c == 3:
                return e.pc
            if c == 4:
                ins = s.program.instructions
                return ins[e.pc].text if e.pc < len(ins) else "?"
            if c == 5:
                return f"{e.x:#x}"
            if c == 6:
                return f"{e.y:#x}"
            if c == 7:
                return f"{e.pins:08X}"
            if c == 8:
                if e.delay:
                    return f"delay {e.delay}/{e.delay_total}"
                return "stalled" if e.stalled else (f"+{e.delay_total} delay" if e.delay_total else "")
        elif role == Qt.FontRole:
            return self.mono
        elif role == Qt.ForegroundRole:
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
        for i, w in enumerate([60, 70, 60, 44, 240, 90, 90, 90, 80]):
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
        if 0 <= pc < self.rowCount():
            self.selectRow(pc)
        else:
            self.clearSelection()
