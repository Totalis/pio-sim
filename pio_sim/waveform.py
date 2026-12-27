"""Logic-analyser style waveform view of GPIO levels and the program counter."""

from __future__ import annotations

from bisect import bisect_right
from typing import Callable, List, Optional, Set, Tuple

from PySide6.QtCore import QLineF, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
    QMenu,
)

from . import theme as T
from .engine import Session

LABEL_W = 118
RULER_H = 26
ROW_H = 34
MAX_ROW_H = 64
MAX_SAMPLES = 6000


def _nice_step(min_cycles: float) -> float:
    mag = 1.0
    while True:
        for m in (1, 2, 5):
            if m * mag >= min_cycles:
                return m * mag
        mag *= 10


class WaveCanvas(QWidget):
    changed = Signal()  # view window changed by the user

    def __init__(self, get_session: Callable[[], Session], parent=None):
        super().__init__(parent)
        self.get_session = get_session
        self.t0 = 0.0
        self.y0 = 0.0  # pixels the rows are scrolled up by, when they do not all fit
        self.ppc = 6.0  # pixels per cycle
        self.follow = True
        self.show_pc = True
        self.manual: Optional[Set[int]] = None  # None = automatic pin selection
        self.auto_mask = 0
        self._scanned = 0
        self._prev_pins: Optional[int] = None
        self.hover_x: Optional[float] = None
        self.row_h = ROW_H
        self._drag_x: Optional[float] = None
        self._drag_t0 = 0.0
        self._drag_y = 0.0
        self._drag_y0 = 0.0
        self.setMouseTracking(True)
        self.setMinimumHeight(150)
        self.setCursor(Qt.CrossCursor)

    # -- pin selection -----------------------------------------------------------
    def reset_auto(self, initial_mask: int = 0):
        self.auto_mask = initial_mask
        self._scanned = 0
        self._prev_pins = None

    def _scan_new(self):
        s = self.get_session()
        tr = s.sm.trace
        if len(tr) < self._scanned:
            self._scanned = 0
            self._prev_pins = None
        for i in range(self._scanned, len(tr)):
            pins = tr[i].pins
            if self._prev_pins is not None:
                self.auto_mask |= pins ^ self._prev_pins
            self._prev_pins = pins
        self._scanned = len(tr)

    def pins(self) -> List[int]:
        if self.manual is not None:
            return sorted(self.manual)
        mask = self.auto_mask | self.get_session().input_pins()
        return [p for p in range(32) if (mask >> p) & 1]

    def rows(self) -> List[Tuple[str, int]]:
        """("PC", number of the state machine) and ("GPIO", number of the pin) for each row."""
        machines = self.get_session().machines if self.show_pc else []
        return [("PC", m.number) for m in machines] + [("GPIO", n) for n in self.pins()]

    # -- geometry ------------------------------------------------------------------
    def rows_view_h(self) -> int:
        """Height available for rows, below the ruler."""
        return max(0, self.height() - RULER_H)

    def max_y0(self) -> float:
        """How far the rows can scroll: 0 when they all fit."""
        return max(0.0, len(self.rows()) * ROW_H - self.rows_view_h())

    def scroll_rows(self, y0: float):
        self.y0 = min(max(0.0, y0), self.max_y0())
        self.update()

    def span(self) -> float:
        return max(1.0, (self.width() - LABEL_W - 8) / self.ppc)

    def x_of(self, t: float) -> float:
        return LABEL_W + (t - self.t0) * self.ppc

    def t_of(self, x: float) -> float:
        return self.t0 + (x - LABEL_W) / self.ppc

    def clamp(self):
        self.t0 = max(0.0, self.t0)

    def apply_follow(self):
        if self.follow:
            clock = self.get_session().clock
            self.t0 = max(0.0, clock - self.span() * 0.9)

    def fit(self):
        clock = max(8, self.get_session().clock)
        self.ppc = min(40.0, max(0.05, (self.width() - LABEL_W - 16) / clock))
        self.t0 = 0.0
        self.follow = False
        self.changed.emit()
        self.update()

    def zoom(self, factor: float, anchor_x: Optional[float] = None):
        if anchor_x is None:
            anchor_x = LABEL_W + (self.width() - LABEL_W) / 2
        t_anchor = self.t_of(anchor_x)
        self.ppc = min(60.0, max(0.03, self.ppc * factor))
        self.t0 = t_anchor - (anchor_x - LABEL_W) / self.ppc
        self.clamp()
        self.changed.emit()
        self.update()

    # -- data access --------------------------------------------------------------
    def _index_at(self, t: float) -> int:
        """Index of the trace entry covering time t (or -1)."""
        tr = self.get_session().sm.trace
        i = bisect_right(tr, t, key=lambda e: e.clock) - 1
        return i

    # -- painting ------------------------------------------------------------------
    def paintEvent(self, ev):
        self._scan_new()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.fillRect(self.rect(), T.qc(T.BG))
        s = self.get_session()
        tr = s.sm.trace
        rows = self.rows()
        w, h = self.width(), self.height()
        self.row_h = min(MAX_ROW_H, max(ROW_H, (h - RULER_H - 4) / max(1, len(rows))))
        self.y0 = min(self.y0, self.max_y0())
        t1 = self.t0 + self.span()
        plot_l = LABEL_W

        # label column
        p.fillRect(0, 0, LABEL_W, h, T.qc(T.PANEL))
        p.setPen(T.qc(T.BORDER))
        p.drawLine(LABEL_W, 0, LABEL_W, h)

        # ruler
        step = _nice_step(60 / self.ppc)
        p.setFont(T.mono(8.5))
        t = (int(self.t0 // step)) * step
        while t <= t1 + step:
            x = self.x_of(t)
            if x >= plot_l:
                p.setPen(T.qc(T.BORDER))
                p.drawLine(int(x), RULER_H - 6, int(x), h)
                p.setPen(T.qc(T.DIM))
                p.drawText(QPointF(x + 4, 15), f"{int(t)}")
            t += step
        p.setPen(T.qc(T.BORDER))
        p.drawLine(0, RULER_H, w, RULER_H)
        p.setPen(T.qc(T.FAINT))
        p.drawText(QRectF(8, 0, LABEL_W - 12, RULER_H), Qt.AlignVCenter | Qt.AlignLeft, "clock cycles")

        if not tr and not self.pins():
            p.setPen(T.qc(T.DIM))
            p.setFont(self.font())
            p.drawText(
                QRectF(plot_l, RULER_H, w - plot_l, h - RULER_H),
                Qt.AlignCenter,
                "Press Run or Step to see signals",
            )
            return

        # visible entry range
        i0 = max(0, self._index_at(self.t0))
        i1 = min(len(tr), self._index_at(t1) + 2)
        stride = max(1, (i1 - i0) // MAX_SAMPLES)

        hover_t = self.t_of(self.hover_x) if self.hover_x is not None and self.hover_x >= plot_l else None
        hover_i = self._index_at(hover_t) if hover_t is not None else len(tr) - 1
        hover_clock = int(hover_t) if hover_t is not None else s.clock

        p.save()
        p.setClipRect(QRectF(plot_l, RULER_H, w - plot_l, h - RULER_H))
        y = RULER_H - self.y0
        for row, (kind, n) in enumerate(rows):
            top = y + row * self.row_h
            if row % 2:
                p.fillRect(QRectF(plot_l, top, w - plot_l, self.row_h), T.qc("#ffffff", 6))
            if kind == "PC":
                self._draw_pc(p, s.machine(n).trace, i0, i1, stride, top)  # all traces have the same cycles
            else:
                self._draw_pin(p, s, n, i0, i1, stride, top)
        p.restore()

        # row labels
        p.setClipRect(QRectF(0, RULER_H, w, h - RULER_H))
        p.setFont(T.mono(9.5))
        several = len(s.machines) > 1
        for row, (kind, n) in enumerate(rows):
            top = y + row * self.row_h
            name = "PC" if kind == "PC" and not several else f"SM{n} PC" if kind == "PC" else f"GPIO{n}"
            cur = tr[min(max(hover_i, 0), len(tr) - 1)] if tr else None
            past = cur if hover_t is not None and 0 <= hover_i and hover_clock < s.clock else None
            if kind == "PC":
                m = s.machine(n)
                val = f"{m.trace[min(max(hover_i, 0), len(tr) - 1)].pc if tr else m.state.program_counter}"
                col = T.AMBER if m is s.sm else T.DIM
                if several and m is s.sm:
                    p.fillRect(QRectF(0, top + 6, 3, self.row_h - 12), T.qc(T.AMBER))
            else:
                is_out = ((past.dirs if past else s.sm.state.pin_directions) >> n) & 1
                if past:
                    val = str((past.pins >> n) & 1)
                elif is_out:
                    val = str((s.pin_view()[0] >> n) & 1)
                else:
                    val = str(s.input_at(n, hover_clock))
                col = T.GREEN if is_out else T.BLUE
            p.setPen(T.qc(col))
            p.drawText(QRectF(10, top, LABEL_W - 44, self.row_h), Qt.AlignVCenter | Qt.AlignLeft, name)
            p.setPen(T.qc(T.TEXT))
            p.drawText(QRectF(10, top, LABEL_W - 16, self.row_h), Qt.AlignVCenter | Qt.AlignRight, val)
            p.setPen(T.qc(T.BORDER))
            p.drawLine(0, int(top + self.row_h), w, int(top + self.row_h))

        # "now" marker and hover cursor
        p.setClipRect(QRectF(plot_l, 0, w - plot_l, h))
        xn = self.x_of(s.clock)
        if plot_l <= xn <= w:
            p.setPen(QPen(T.qc(T.AMBER), 1.4))
            p.drawLine(int(xn), RULER_H - 6, int(xn), h)
        if hover_t is not None:
            p.setPen(QPen(T.qc(T.TEXT, 120), 1, Qt.DashLine))
            p.drawLine(int(self.hover_x), RULER_H, int(self.hover_x), h)
            p.setPen(T.qc(T.TEXT))
            p.setFont(T.mono(8.5))
            p.drawText(QPointF(self.hover_x + 5, RULER_H - 10), f"t={int(hover_t)}")
        if stride > 1:
            p.setPen(T.qc(T.AMBER))
            p.setFont(T.mono(8.5))
            p.drawText(QPointF(plot_l + 8, h - 8), f"zoomed out: showing every {stride}th step (narrow pulses may be hidden)")

    @staticmethod
    def pin_runs(s: Session, pin: int, i0: int, i1: int, stride: int = 1) -> List[Tuple[int, int, list]]:
        """The pin's history over trace entries [i0, i1), split wherever its direction changes.

        Each run is (is_output, end_clock, [(clock, level), ...]): the level at the start of the
        run and at every change within it. A past run depends only on the trace, never on what
        the pin is doing now."""
        tr, runs = s.sm.trace, []
        idx = range(i0, i1, stride)
        k = 0
        while k < len(idx):
            first = tr[idx[k]]
            is_out = (first.dirs >> pin) & 1
            edges = [(first.clock, (first.pins >> pin) & 1)]
            while k < len(idx) and (tr[idx[k]].dirs >> pin) & 1 == is_out:
                e = tr[idx[k]]
                level = (e.pins >> pin) & 1
                if level != edges[-1][1]:
                    edges.append((e.clock, level))
                k += 1
            end = tr[idx[k]].clock if k < len(idx) else tr[i1 - 1].clock + 1
            if not is_out and stride > 1:  # zoomed out: the input timeline still has every edge
                edges = s.input_edges(pin, first.clock, end - 1)
            runs.append((is_out, end, edges))
        return runs

    def _draw_pin(self, p: QPainter, s: Session, pin: int, i0: int, i1: int, stride: int, top: float):
        """The pin's level, green while it was an output and blue while it was an input, plus a
        dashed 'pending' stub past the now-marker showing what the next instruction would see
        on an input."""
        hi_y, lo_y = top + 7, top + self.row_h - 7
        y_of = lambda level: hi_y if level else lo_y
        y_prev = None  # where the previous run left off
        for is_out, end, edges in self.pin_runs(s, pin, i0, i1, stride):
            # Plain lines, at most one edge per pixel: outlining thousands of edges as a single
            # path takes Qt over a second.
            x, yy = self.x_of(edges[0][0]), y_of(edges[0][1])
            lines, fills = [], []
            if y_prev is not None and y_prev != yy:
                lines.append(QLineF(x, y_prev, x, yy))
            for t, level in edges[1:] + [(end, None)]:
                xn, yn = self.x_of(t), yy if level is None else y_of(level)
                if xn - x >= 1 or level is None:
                    lines.append(QLineF(x, yy, xn, yy))
                    if yy == hi_y:
                        fills.append(QRectF(x, hi_y, xn - x, lo_y - hi_y))
                    x = xn
                if yn != yy and not (lines and lines[-1].x1() == lines[-1].x2() == x):
                    lines.append(QLineF(x, yy, x, yn))
                yy = yn
            col = T.GREEN if is_out else T.BLUE
            p.setPen(Qt.NoPen)
            p.setBrush(T.qc(col, 36))
            p.drawRects(fills)
            p.setPen(QPen(T.qc(col), 1.7, Qt.SolidLine, Qt.SquareCap))
            p.setBrush(Qt.NoBrush)
            p.drawLines(lines)
            y_prev = yy
        now = s.clock
        if not (s.sm.state.pin_directions >> pin) & 1 and now >= self.t0:
            y, xs = y_of(s.input_at(pin, now)), self.x_of(now)
            p.setPen(QPen(T.qc(T.BLUE, 210), 1.7, Qt.DashLine))
            p.drawLine(QPointF(xs, y), QPointF(xs + 36, y))

    def _draw_pc(self, p: QPainter, tr, i0: int, i1: int, stride: int, top: float):
        if stride > 1:
            return
        p.setFont(T.mono(8.5))
        i = i0
        while i < i1:
            e = tr[i]
            j = i
            if e.idle and e.idle != "divider":
                while j + 1 < i1 and tr[j + 1].idle == e.idle:
                    j += 1
                x0, x1 = self.x_of(e.clock), self.x_of(tr[j].clock + 1)
                r = QRectF(x0 + 0.5, top + 6, max(1.0, x1 - x0 - 1), self.row_h - 12)
                p.setPen(QPen(T.qc(T.FAINT), 1, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(r, 3, 3)
                if p.fontMetrics().horizontalAdvance(e.idle) + 8 <= r.width():
                    p.setPen(T.qc(T.DIM))
                    p.drawText(r, Qt.AlignCenter, e.idle)
                i = j + 1
                continue

            def goes_on():
                """Whether the next entry is part of what this one shows, or a cycle that the clock divider skips."""
                n = tr[j + 1] if j + 1 < i1 else None
                return n and n.pc == e.pc and n.manual == e.manual and n.idle in ("", "divider")

            if e.delay:  # idle cycles of an instruction's [delay]
                while goes_on() and tr[j + 1].delay:
                    j += 1
                x0, x1 = self.x_of(e.clock), self.x_of(tr[j].clock + 1)
                r = QRectF(x0 + 0.5, top + 6, max(1.0, x1 - x0 - 1), self.row_h - 12)
                p.setPen(QPen(T.qc(T.DELAY, 190), 1, Qt.DashLine))
                p.setBrush(T.qc(T.DELAY, 22))
                p.drawRoundedRect(r, 3, 3)
                n, pc = tr[j].delay_total, tr[j].pc
                fm = p.fontMetrics()
                for label in (f"{pc} delay [{n}]", f"{pc} [{n}]", f"{pc}"):  # longest that fits
                    if fm.horizontalAdvance(label) + 8 <= r.width():
                        p.setPen(T.qc(T.DELAY))
                        p.drawText(r, Qt.AlignCenter, label)
                        break
                i = j + 1
                continue
            end = e.clock + 1
            while goes_on() and not tr[j + 1].delay and (
                tr[j + 1].stalled if e.stalled else tr[j + 1].idle and not tr[j + 1].stalled
            ):
                j += 1
                end = tr[j].clock + 1
            x0, x1 = self.x_of(e.clock), self.x_of(end)
            r = QRectF(x0 + 0.5, top + 6, max(1.0, x1 - x0 - 1), self.row_h - 12)
            stalled = e.stalled
            col = T.AMBER if stalled else (T.VIOLET if e.pc % 2 else T.ACCENT)
            p.setPen(QPen(T.qc(col, 200), 1))
            p.setBrush(T.qc(col, 55 if stalled else 40))
            p.drawRoundedRect(r, 3, 3)
            if r.width() > 14:
                p.setPen(T.qc(T.TEXT))
                name = "manual" if e.manual else f"{e.pc}" if e.exec_opcode is None else f"{e.pc} exec"
                fm = p.fontMetrics()
                labels = ([f"{name} stall"] if stalled else []) + [name, "m" if e.manual else f"{e.pc}"]
                label = next((t for t in labels if fm.horizontalAdvance(t) + 6 <= r.width()), labels[-1])
                p.drawText(r, Qt.AlignCenter, label)
            i = j + 1

    # -- interaction ---------------------------------------------------------------
    def mouseMoveEvent(self, e):
        self.hover_x = e.position().x()
        if self._drag_x is not None:
            dx = e.position().x() - self._drag_x
            self.t0 = self._drag_t0 - dx / self.ppc
            self.clamp()
            self.scroll_rows(self._drag_y0 - (e.position().y() - self._drag_y))
            self.follow = False
            self.changed.emit()
        self.update()

    def leaveEvent(self, e):
        self.hover_x = None
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._drag_x = e.position().x()
            self._drag_t0 = self.t0
            self._drag_y, self._drag_y0 = e.position().y(), self.y0
            self.setCursor(Qt.ClosedHandCursor)

    def mouseReleaseEvent(self, e):
        self._drag_x = None
        self.setCursor(Qt.CrossCursor)

    def mouseDoubleClickEvent(self, e):
        self.fit()

    def wheelEvent(self, e):
        dy = e.angleDelta().y() or e.angleDelta().x()
        if e.modifiers() & Qt.ControlModifier:
            self.zoom(1.25 if dy > 0 else 0.8, e.position().x())
        elif e.modifiers() & Qt.ShiftModifier or e.position().x() < LABEL_W:
            self.scroll_rows(self.y0 - (dy / 120) * ROW_H)
            self.changed.emit()
        else:
            self.t0 -= (dy / 120) * self.span() * 0.15
            self.clamp()
            self.follow = False
            self.changed.emit()
            self.update()
        e.accept()

    def resizeEvent(self, e):
        self.apply_follow()
        super().resizeEvent(e)
        self.changed.emit()  # the scroll bars' ranges depend on the size


class WaveformView(QWidget):
    """Canvas + toolbar + scrollbar."""

    followChanged = Signal(bool)
    pinsChanged = Signal()

    def __init__(self, get_session: Callable[[], Session], parent=None):
        super().__init__(parent)
        self.canvas = WaveCanvas(get_session)
        self.get_session = get_session
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        bar = QHBoxLayout()
        bar.setContentsMargins(10, 6, 10, 6)
        bar.setSpacing(4)

        def tb(text, tip, checkable=False):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setCheckable(checkable)
            return b

        self.btn_follow = tb("Follow", "Keep the newest cycles in view", True)
        self.btn_follow.setChecked(True)
        self.btn_fit = tb("Fit", "Zoom to show the whole run (or double-click the plot)")
        self.btn_in = tb("＋", "Zoom in (Ctrl+wheel)")
        self.btn_out = tb("－", "Zoom out (Ctrl+wheel)")
        self.btn_pc = tb("PC row", "Show which instruction each state machine is executing", True)
        self.btn_pc.setChecked(True)
        self.btn_pins = tb("Pins ▾", "Choose which GPIOs are plotted")
        self.btn_pins.setPopupMode(QToolButton.InstantPopup)
        self._build_pin_menu()
        for b in (self.btn_follow, self.btn_fit, self.btn_in, self.btn_out, self.btn_pc, self.btn_pins):
            bar.addWidget(b)
        bar.addStretch(1)
        hint = QLabel("drag: pan  ·  wheel: scroll  ·  Shift+wheel: scroll pins  ·  Ctrl+wheel: zoom")
        hint.setStyleSheet(f"color: {T.FAINT};")
        bar.addWidget(hint)
        lay.addLayout(bar)
        plot = QHBoxLayout()
        plot.setSpacing(0)
        plot.addWidget(self.canvas, 1)
        self.vscroll = QScrollBar(Qt.Vertical)
        self.vscroll.setSingleStep(ROW_H)
        self.vscroll.hide()
        plot.addWidget(self.vscroll)
        lay.addLayout(plot, 1)
        self.scroll = QScrollBar(Qt.Horizontal)
        lay.addWidget(self.scroll)

        self.btn_follow.toggled.connect(self._follow_toggled)
        self.btn_fit.clicked.connect(self.canvas.fit)
        self.btn_in.clicked.connect(lambda: self.canvas.zoom(1.5))
        self.btn_out.clicked.connect(lambda: self.canvas.zoom(1 / 1.5))
        self.btn_pc.toggled.connect(self._pc_toggled)
        self.canvas.changed.connect(self._canvas_changed)
        self.scroll.valueChanged.connect(self._scrolled)
        self.vscroll.valueChanged.connect(self._vscrolled)
        self._syncing = False

    # pin menu ---------------------------------------------------------------------
    def _build_pin_menu(self):
        self.pin_menu = QMenu(self)
        wa = QWidgetAction(self.pin_menu)
        host = QWidget()
        g = QGridLayout(host)
        g.setContentsMargins(8, 8, 8, 8)
        g.setSpacing(3)
        self.auto_btn = QToolButton()
        self.auto_btn.setText("Auto (pins that change)")
        self.auto_btn.setCheckable(True)
        self.auto_btn.setChecked(True)
        self.auto_btn.toggled.connect(self._auto_toggled)
        g.addWidget(self.auto_btn, 0, 0, 1, 8)
        self.pin_btns = []
        for n in range(32):
            b = QToolButton()
            b.setText(str(n))
            b.setCheckable(True)
            b.setFixedWidth(34)
            b.toggled.connect(lambda on, n=n: self._pin_toggled(n, on))
            g.addWidget(b, 1 + n // 8, n % 8)
            self.pin_btns.append(b)
        wa.setDefaultWidget(host)
        self.pin_menu.addAction(wa)
        self.btn_pins.setMenu(self.pin_menu)
        self.pin_menu.aboutToShow.connect(self._sync_pin_buttons)

    def _sync_pin_buttons(self):
        self.auto_btn.blockSignals(True)
        self.auto_btn.setChecked(self.canvas.manual is None)
        self.auto_btn.blockSignals(False)
        shown = set(self.canvas.pins())
        for n, b in enumerate(self.pin_btns):
            b.blockSignals(True)
            b.setChecked(n in shown)
            b.blockSignals(False)

    def _auto_toggled(self, on: bool):
        self.canvas.manual = None if on else set(self.canvas.pins())
        self._sync_pin_buttons()
        self._sync_scroll()
        self.canvas.update()
        self.pinsChanged.emit()

    def _pin_toggled(self, n: int, on: bool):
        if self.canvas.manual is None:
            self.canvas.manual = set(self.canvas.pins())
        (self.canvas.manual.add if on else self.canvas.manual.discard)(n)
        self.auto_btn.blockSignals(True)
        self.auto_btn.setChecked(False)
        self.auto_btn.blockSignals(False)
        self._sync_scroll()
        self.canvas.update()
        self.pinsChanged.emit()

    def toggle_pin(self, n: int):
        self._pin_toggled(n, n not in set(self.canvas.pins()))

    # slots ---------------------------------------------------------------------------
    def _follow_toggled(self, on: bool):
        self.canvas.follow = on
        if on:
            self.canvas.apply_follow()
        self.canvas.update()
        self._sync_scroll()

    def _pc_toggled(self, on: bool):
        self.canvas.show_pc = on
        self._sync_scroll()
        self.canvas.update()

    def _canvas_changed(self):
        self.btn_follow.blockSignals(True)
        self.btn_follow.setChecked(self.canvas.follow)
        self.btn_follow.blockSignals(False)
        self._sync_scroll()

    def _scrolled(self, v: int):
        if self._syncing:
            return
        self.canvas.t0 = float(v)
        self.canvas.follow = False
        self.btn_follow.blockSignals(True)
        self.btn_follow.setChecked(False)
        self.btn_follow.blockSignals(False)
        self.canvas.update()

    def _vscrolled(self, v: int):
        if not self._syncing:
            self.canvas.scroll_rows(v)

    def _sync_scroll(self):
        self._syncing = True
        clock = self.get_session().clock
        mx = int(max(0, clock - self.canvas.span() * 0.5))
        self.scroll.setRange(0, mx)
        self.scroll.setPageStep(int(self.canvas.span()))
        self.scroll.setValue(int(min(self.canvas.t0, mx)))
        self.canvas._scan_new()
        my = int(self.canvas.max_y0())
        self.vscroll.setRange(0, my)
        self.vscroll.setPageStep(max(1, self.canvas.rows_view_h()))
        self.vscroll.setValue(int(min(self.canvas.y0, my)))
        self.vscroll.setVisible(my > 0)
        self._syncing = False

    # API ---------------------------------------------------------------------------
    def refresh(self):
        self.canvas.apply_follow()
        self._sync_scroll()
        self.canvas.update()

    def reset(self, initial_mask: int = 0):
        self.canvas.reset_auto(initial_mask)
        self.canvas.t0 = 0.0
        self.refresh()

    def shown_pins(self) -> Set[int]:
        self.canvas._scan_new()
        return set(self.canvas.pins())
