"""Source editor: line numbers, breakpoints, syntax colouring, execution marker."""

from __future__ import annotations

import os
import re
from collections.abc import MutableSet
from typing import Dict, Iterable, List, Set

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
)
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit, QWidget

from . import theme as T
from .pioasm import CODE_BLOCK_END, CODE_BLOCK_START


def _fmt(color: str, bold=False, italic=False) -> QTextCharFormat:
    f = QTextCharFormat()
    f.setForeground(T.qc(color))
    if bold:
        f.setFontWeight(QFont.Bold)
    f.setFontItalic(italic)
    return f


class PioHighlighter(QSyntaxHighlighter):
    MNEMONICS = r"\b(jmp|wait|in|out|push|pull|mov|irq|set|nop)\b"
    OPERANDS = (
        r"\b(pins|pindirs|x|y|null|isr|osr|pc|exec|status|gpio|pin|irq|block|noblock|"
        r"iffull|ifempty|side|rel|nowait|wait|clear|set|opt)\b"
    )

    def __init__(self, doc):
        super().__init__(doc)
        ci = re.IGNORECASE
        self.rules = [
            (re.compile(r"(?:^|\s)(x--|y--|x!=y|!x|!y|!osre)(?=\s|,|$)", ci), 1, _fmt(T.VIOLET)),
            (re.compile(self.OPERANDS, ci), 0, _fmt(T.BLUE)),
            (re.compile(self.MNEMONICS, ci), 0, _fmt(T.ACCENT, bold=True)),
            (re.compile(r"\b(0x[0-9a-fA-F]+|0b[01]+|\d+)\b"), 0, _fmt(T.AMBER)),
            (re.compile(r"\[[^\]]*\]"), 0, _fmt(T.GREEN)),
            (re.compile(r"^\s*(?:public\s+)?[A-Za-z_]\w*\s*:(?!:)"), 0, _fmt(T.AMBER, bold=True)),
            (re.compile(r"\.[A-Za-z_]+"), 0, _fmt("#ff8fb1", bold=True)),
        ]
        self.comment = _fmt(T.FAINT, italic=True)
        self.sim = _fmt(T.DIM, italic=True)
        self._line_comment = re.compile(r"(;|//).*$")

    def highlightBlock(self, text: str):
        # states: 1 = inside /* ... */, 2 = inside a "% c-sdk { ... %}" code block
        prev = self.previousBlockState()
        if prev == 2 or (prev != 1 and CODE_BLOCK_START.match(text)):
            self.setFormat(0, len(text), self.comment)
            self.setCurrentBlockState(0 if prev == 2 and CODE_BLOCK_END.match(text) else 2)
            return
        in_block = prev == 1
        start = 0
        spans = []
        i = 0
        while i < len(text):
            if in_block:
                j = text.find("*/", i)
                if j < 0:
                    spans.append((start, len(text)))
                    i = len(text)
                else:
                    spans.append((start, j + 2))
                    in_block = False
                    i = j + 2
            elif text.startswith("/*", i):
                in_block, start, i = True, i, i + 2
                if i >= len(text):
                    spans.append((start, len(text)))
            elif text.startswith("//", i) or text[i] == ";":
                break
            else:
                i += 1
        self.setCurrentBlockState(1 if in_block else 0)

        masked = list(text)
        for a, b in spans:
            for k in range(a, b):
                masked[k] = " "
        code = "".join(masked)
        m = self._line_comment.search(code)
        cpos = m.start() if m else len(code)
        code_part = code[:cpos]

        for rx, grp, fmt in self.rules:
            for mm in rx.finditer(code_part):
                self.setFormat(mm.start(grp), mm.end(grp) - mm.start(grp), fmt)
        for a, b in spans:
            self.setFormat(a, b - a, self.comment)
        if m:
            is_sim = "@sim" in text[cpos:]
            self.setFormat(cpos, len(text) - cpos, self.sim if is_sim else self.comment)


class BreakpointSet(MutableSet):
    """The line numbers (1-based) that carry a breakpoint.

    Each breakpoint is held as a text cursor over its line's text, which Qt keeps up to date as
    the document changes: it follows its line when lines are added or removed above, and goes
    away when its text is deleted."""

    def __init__(self, document):
        self._doc = document
        self._marks: List[QTextCursor] = []

    @classmethod
    def _from_iterable(cls, it):
        return set(it)  # results of &, |, - are plain sets

    def _line_of(self, mark: QTextCursor) -> int:
        return self._doc.findBlock(mark.selectionStart()).blockNumber() + 1

    def _lines(self) -> Set[int]:
        self._marks = [m for m in self._marks if m.hasSelection()]
        return {self._line_of(m) for m in self._marks}

    def __contains__(self, line):
        return line in self._lines()

    def __iter__(self):
        return iter(sorted(self._lines()))

    def __len__(self):
        return len(self._lines())

    def add(self, line: int):
        if line in self:
            return
        block = self._doc.findBlockByNumber(line - 1)
        text = block.text()
        mark = QTextCursor(block)
        mark.setPosition(block.position() + len(text) - len(text.lstrip()))
        mark.movePosition(QTextCursor.EndOfBlock, QTextCursor.KeepAnchor)
        if mark.hasSelection():
            self._marks.append(mark)

    def discard(self, line: int):
        self._marks = [m for m in self._marks if self._line_of(m) != line]


class _Gutter(QWidget):
    def __init__(self, editor: "CodeEditor"):
        super().__init__(editor)
        self.editor = editor

    def sizeHint(self):
        return QSize(self.editor.gutter_width(), 0)

    def paintEvent(self, e):
        self.editor.paint_gutter(e)

    def mousePressEvent(self, e):
        self.editor.gutter_clicked(e)


class CodeEditor(QPlainTextEdit):
    breakpointsChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFont(T.mono(11))
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * 4)
        self.setFrameShape(QPlainTextEdit.NoFrame)
        self.setStyleSheet(f"QPlainTextEdit {{ background: {T.BG}; border: none; border-radius: 0; padding: 0; }}")
        self.highlighter = PioHighlighter(self.document())
        self.gutter = _Gutter(self)
        self.gutter.setToolTip("Left: source line number.  Right (teal): instruction address = PC value.\nWith several state machines, their numbers show which instruction each one is at.\nClick to toggle a breakpoint.")
        self.breakpoint_lines = BreakpointSet(self.document())
        self.exec_line = 0
        self.exec_delay = False
        self.machine_lines: Dict[int, int] = {}  # state machine -> its line, if there are several
        self.diag_lines: Dict[int, str] = {}  # line -> "error" | "warning"
        self.valid_lines: Set[int] = set()  # lines that hold an instruction
        self.addr_map: Dict[int, int] = {}  # source line -> instruction address (PC value)

        self.blockCountChanged.connect(self._update_gutter_width)
        self.updateRequest.connect(self._update_gutter)
        self.cursorPositionChanged.connect(self._refresh_selections)
        self._update_gutter_width()
        self._refresh_selections()

    # -- gutter ---------------------------------------------------------------
    def gutter_width(self) -> int:
        adv = self.fontMetrics().horizontalAdvance("9")
        digits = max(2, len(str(self.blockCount())))
        return 22 + adv * digits + 10 + adv * 2 + self._marks_width() + 24  # dot | line no. | addr | marks | arrow

    def _marks_width(self) -> int:
        """Room for the numbers of the state machines, each in its own column."""
        return 6 + 4 * self.fontMetrics().horizontalAdvance("9") if self.machine_lines else 0

    def _update_gutter_width(self, *_):
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter(self, rect, dy):
        if dy:
            self.gutter.scroll(0, dy)
        else:
            self.gutter.update(0, rect.y(), self.gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_width()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        cr = self.contentsRect()
        self.gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def paint_gutter(self, event):
        p = QPainter(self.gutter)
        ec = T.DELAY if self.exec_delay else T.AMBER
        p.fillRect(event.rect(), T.qc(T.PANEL))
        p.setPen(T.qc(T.BORDER))
        p.drawLine(self.gutter.width() - 1, event.rect().top(), self.gutter.width() - 1, event.rect().bottom())
        block = self.firstVisibleBlock()
        num = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        fm = self.fontMetrics()
        p.setFont(self.font())
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                line = num + 1
                h = fm.height()
                cy = top + h / 2
                if line in self.breakpoint_lines:
                    p.setPen(Qt.NoPen)
                    p.setBrush(T.qc(T.RED))
                    p.drawEllipse(7, int(cy - 5), 10, 10)
                kind = self.diag_lines.get(line)
                if kind:
                    p.setPen(T.qc(T.RED if kind == "error" else T.AMBER))
                    p.drawText(QRect(4, top, 14, h), Qt.AlignCenter, "!" if line not in self.breakpoint_lines else "")
                if line == self.exec_line:
                    p.setPen(Qt.NoPen)
                    p.setBrush(T.qc(ec))
                    x = self.gutter.width() - 5
                    p.drawPolygon([_pt(x - 8, cy - 5), _pt(x, cy), _pt(x - 8, cy + 5)])
                adv = fm.horizontalAdvance("9")
                addr_w = adv * 2
                addr_right = self.gutter.width() - 24 - self._marks_width()
                for number, at in self.machine_lines.items():
                    if at == line:
                        p.setPen(T.qc(ec if line == self.exec_line else T.VIOLET))
                        p.drawText(addr_right + 8 + number * adv, top, adv + 1, h, Qt.AlignCenter, str(number))
                num_right = addr_right - addr_w - 10
                p.setPen(T.qc(ec if line == self.exec_line else T.FAINT))
                p.drawText(0, top, num_right, h, Qt.AlignRight | Qt.AlignVCenter, str(line))
                addr = self.addr_map.get(line)
                if addr is not None:
                    p.setPen(T.qc(T.BORDER))
                    p.drawLine(num_right + 5, top + 2, num_right + 5, top + h - 2)
                    p.setPen(T.qc(ec if line == self.exec_line else T.ACCENT, 255 if line == self.exec_line else 190))
                    p.drawText(addr_right - addr_w, top, addr_w, h, Qt.AlignRight | Qt.AlignVCenter, str(addr))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            num += 1

    def gutter_clicked(self, e):
        block = self.cursorForPosition(_pt(0, e.position().y())).block()
        line = block.blockNumber() + 1
        if line in self.breakpoint_lines:
            self.breakpoint_lines.discard(line)
        elif not self.valid_lines or line in self.valid_lines:
            self.breakpoint_lines.add(line)
        else:
            return
        self.gutter.update()
        self.breakpointsChanged.emit()

    # -- decorations ------------------------------------------------------------
    def set_exec_line(self, line: int, scroll: bool = True, delay: bool = False):
        self.exec_line = line
        self.exec_delay = delay
        self._refresh_selections()
        self.gutter.update()
        if scroll and line:
            blk = self.document().findBlockByNumber(line - 1)
            cur = QTextCursor(blk)
            r = self.cursorRect(cur)
            if not self.viewport().rect().adjusted(0, 10, 0, -10).contains(r.center()):
                bar = self.verticalScrollBar()
                bar.setValue(max(0, blk.blockNumber() - 4))

    def set_machine_lines(self, lines: Dict[int, int]):
        """Show where each state machine is, by its number. For when there are several."""
        if lines != self.machine_lines:
            resized = bool(lines) != bool(self.machine_lines)
            self.machine_lines = dict(lines)
            if resized:
                self._update_gutter_width()
                self.gutter.resize(self.gutter_width(), self.gutter.height())
            self._refresh_selections()
            self.gutter.update()

    def set_diagnostics(self, diags: Dict[int, str]):
        self.diag_lines = diags
        self._refresh_selections()
        self.gutter.update()

    def set_addr_map(self, mapping: Dict[int, int]):
        self.addr_map = dict(mapping)
        self.gutter.update()

    def set_valid_lines(self, lines: Iterable[int]):
        self.valid_lines = set(lines)
        self.breakpoint_lines &= self.valid_lines or self.breakpoint_lines

    def _refresh_selections(self):
        sels = []

        def line_sel(line: int, color: QColor, underline=False):
            blk = self.document().findBlockByNumber(line - 1)
            if not blk.isValid():
                return
            s = QTextEdit.ExtraSelection()
            s.format.setBackground(color)
            s.format.setProperty(QTextFormat.FullWidthSelection, True)
            if underline:
                s.format.setUnderlineStyle(QTextCharFormat.WaveUnderline)
                s.format.setUnderlineColor(T.qc(T.RED))
            s.cursor = QTextCursor(blk)
            s.cursor.clearSelection()
            sels.append(s)

        cur_line = self.textCursor().blockNumber() + 1
        line_sel(cur_line, T.qc("#ffffff", 8))
        for line, kind in self.diag_lines.items():
            line_sel(line, T.qc(T.RED if kind == "error" else T.AMBER, 28), underline=kind == "error")
        for line in self.breakpoint_lines:
            line_sel(line, T.qc(T.RED, 22))
        for line in set(self.machine_lines.values()) - {0, self.exec_line}:
            line_sel(line, T.qc(T.VIOLET, 28))
        if self.exec_line:
            line_sel(self.exec_line, T.qc(T.DELAY if self.exec_delay else T.AMBER, 48))
        self.setExtraSelections(sels)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key_Tab and not e.modifiers():
            self.insertPlainText("    ")
            return
        super().keyPressEvent(e)

    def replace_text(self, new: str):
        """Change the text to ``new`` by editing only the part that differs, which keeps undo,
        the cursor and breakpoints intact (setPlainText would lose all three)."""
        old = self.toPlainText()
        start = len(os.path.commonprefix([old, new]))
        room = min(len(old), len(new)) - start
        tail = 0
        while tail < room and old[-1 - tail] == new[-1 - tail]:
            tail += 1
        qlen = lambda s: len(s.encode("utf-16-le")) // 2  # Qt positions count UTF-16 units
        edit = QTextCursor(self.document())
        edit.setPosition(qlen(old[:start]))
        edit.setPosition(qlen(old[: len(old) - tail]), QTextCursor.KeepAnchor)
        edit.insertText(new[start : len(new) - tail])

    def goto_line(self, line: int):
        blk = self.document().findBlockByNumber(max(0, line - 1))
        cur = QTextCursor(blk)
        self.setTextCursor(cur)
        self.centerCursor()
        self.setFocus()


def _pt(x, y):
    from PySide6.QtCore import QPoint

    return QPoint(int(x), int(y))
