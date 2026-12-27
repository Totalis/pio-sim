"""Main application window."""

from __future__ import annotations

import os
import sys
import time
from html import escape
from typing import Callable, Dict, List, Optional, Tuple

from PySide6.QtCore import QElapsedTimer, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QActionGroup, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import simfile, theme as T
from .dialogs import ClockDialog, PatternDialog
from .editor import CodeEditor
from .engine import STARTUP_SETTINGS, Machine, MachineSetup, Pattern, Session, SMConfig, Wave, rotate_right
from .examples import DEFAULT_EXAMPLE, EXAMPLES
from .loader import link
from .pioasm import AsmError, assemble, assemble_instruction
from .tables import ListingTable, TraceView
from .waveform import WaveformView
from .widgets import Card, ConfigPanel, FifoView, IrqFlags, MachineBar, PinGrid, RegistersCard, dim_label, mono_label

SPEEDS = [
    ("1 cycle/s", 1),
    ("4 cycles/s", 4),
    ("16 cycles/s", 16),
    ("64 cycles/s", 64),
    ("256 cycles/s", 256),
    ("1k cycles/s", 1000),
    ("4k cycles/s", 4000),
    ("16k cycles/s", 16000),
    ("Max", 0),
]
DEFAULT_SPEED_INDEX = 4
TICK_SECONDS = 0.040  # longest the simulator runs before the window is redrawn
RX_LOG_ROWS = 500  # the log list shows this many of the newest words

ABOUT = """<h3>PIO Simulator</h3>
<p>A front end for the <a href="https://pypi.org/project/rp2040-pio-emulator/">rp2040-pio-emulator</a>
library (<code>pioemu</code>). PIO assembly is assembled here and executed by <code>pioemu</code>.</p>
<p><b>Timing.</b> A pin written by an instruction changes at the start of the cycle the instruction
executes in, and holds through its delay cycles. A stalled instruction (WAIT, blocking PULL/PUSH,
autopull/autopush) shows as one stall cycle per row.</p>
<p><b>Input delay.</b> Programs see the pins as late as on the hardware: outside signals after 3 cycles
and their own outputs after 4, or 1 cycle sooner for WAIT GPIO and JMP PIN. Bypassing the input
synchronizer of a pin takes 2 cycles off.</p>
<p><b>Clock.</b> A step is one cycle of the system clock. With a clock divider, the state machine only
runs in some of them; the trace leaves out the others.</p>
<p><b>State machines.</b> Up to four run together, and share the pins, the IRQ flags and the 32
instructions of memory. The buttons SM0 to SM3 choose the one that the window shows.</p>
<p><b>Limits.</b> The RP2040 is simulated, with one of its two PIO blocks and without DMA.</p>"""

DMA_TIMING = """<h3>DMA from one state machine to another</h3>
<p>The simulator has no DMA. These numbers are for reference, measured on a Pico with pico-test/dma_latency.py: the
system clock cycles from a PUSH to the first PULL in the other state machine that finds the word.</p>
<table cellpadding="4">
<tr><th align="left">What else uses the bus</th><th align="right">Cycles</th></tr>
<tr><td>Nothing</td><td align="right"><b>6</b></td></tr>
<tr><td>The processor, reading the PIO</td><td align="right">6 to 7</td></tr>
<tr><td>1 other DMA channel, reading the PIO</td><td align="right">8 to 9</td></tr>
<tr><td>1 other DMA channel, copying in memory</td><td align="right">14 to 16</td></tr>
<tr><td>3 other DMA channels, copying in memory</td><td align="right">14 to 20</td></tr>
<tr><td>The same, with high priority for this channel</td><td align="right">11 to 14</td></tr>
</table>
<p>Of four words pushed in a row, the last arrives 11 cycles after the first push: DMA keeps up with a word every
2 cycles.</p>"""


class Chip(QLabel):
    COLORS = {"ok": T.GREEN, "run": T.ACCENT, "pause": T.DIM, "stall": T.AMBER, "halt": T.RED, "err": T.RED, "delay": T.DELAY}

    def __init__(self, text="", kind="pause"):
        super().__init__()
        self.set(text, kind)

    def set(self, text: str, kind: str):
        c = self.COLORS[kind]
        q = T.qc(c)
        self.setText(text)
        style = (
            f"color: {c}; background: rgba({q.red()},{q.green()},{q.blue()},0.13); border: 1px solid {c};"
            "border-radius: 9px; padding: 1px 10px; font-weight: 600; font-size: 11px;"
        )
        if style != self.styleSheet():
            self.setStyleSheet(style)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PIO Simulator")
        self.resize(1600, 960)
        self.path: Optional[str] = None
        self._loading = False
        self._running = False
        self._budget = 0.0
        self._skip_bp_once = False
        self._stop_clock: Optional[int] = None
        self._bp_addrs: set = set()
        self._rx_shown = 0
        self._assembled = None  # the source as assembled, and
        self._last_res = None  # with the programs of the state machines in use
        self._sim_directives: Dict[str, str] = {}  # the @sim settings as last read from the source
        self._sim_problems: List[str] = []
        self._saved_header = ""  # the setup as last loaded or saved, to spot unsaved changes
        self._elapsed = QElapsedTimer()

        res = assemble(EXAMPLES[DEFAULT_EXAMPLE])
        setup, _ = simfile.parse(res.sim_directives)
        self.session = Session(res.program, setup.config)

        self._build_ui()
        self._build_actions()
        self._load_source(EXAMPLES[DEFAULT_EXAMPLE])

        self.timer = QTimer(self)
        self.timer.setInterval(16)
        self.timer.timeout.connect(self._tick)
        self.asm_timer = QTimer(self)
        self.asm_timer.setSingleShot(True)
        self.asm_timer.setInterval(300)
        self.asm_timer.timeout.connect(self._assemble)

    # ------------------------------------------------------------------ UI --
    def _build_ui(self):
        self.editor = CodeEditor()
        self.editor.textChanged.connect(self._text_changed)
        self.editor.breakpointsChanged.connect(self._breakpoints_changed)

        self.problems = QListWidget()
        self.problems.setMaximumHeight(120)
        self.problems.itemDoubleClicked.connect(lambda it: it.data(Qt.UserRole) and self.editor.goto_line(it.data(Qt.UserRole)))

        # left column --------------------------------------------------------
        head = QFrame()
        head.setStyleSheet(f"background: {T.PANEL}; border-bottom: 1px solid {T.BORDER};")
        hl = QHBoxLayout(head)
        hl.setContentsMargins(14, 7, 14, 7)
        self.file_label = QLabel("untitled.pio")
        self.file_label.setStyleSheet("font-weight: 600;")
        self.asm_chip = Chip("OK", "ok")
        hl.addWidget(self.file_label)
        hl.addStretch(1)
        hl.addWidget(self.asm_chip)

        left_split = QSplitter(Qt.Vertical)
        editor_box = QWidget()
        eb = QVBoxLayout(editor_box)
        eb.setContentsMargins(0, 0, 0, 0)
        eb.setSpacing(0)
        eb.addWidget(head)
        eb.addWidget(self.editor, 1)
        left_split.addWidget(editor_box)
        left_split.addWidget(self.problems)
        left_split.setStretchFactor(0, 1)
        left_split.setSizes([620, 90])

        # right column: State / Config tabs -----------------------------------
        self.machine = Card("Machine")
        self.status_chip = Chip("PAUSED", "pause")
        self.clock_lbl = mono_label("clock 0", 11, T.TEXT, True)
        top = QHBoxLayout()
        top.addWidget(self.status_chip)
        top.addSpacing(8)
        top.addWidget(self.clock_lbl)
        top.addStretch(1)
        self.machine.body.addLayout(top)
        self.next_lbl = mono_label("", 10.5, T.TEXT)
        self.next_lbl.setWordWrap(True)
        self.machine.body.addWidget(self.next_lbl)
        self.hint_lbl = QLabel("")
        self.hint_lbl.setWordWrap(True)
        self.hint_lbl.setTextFormat(Qt.RichText)
        self.hint_lbl.hide()
        self.machine.body.addWidget(self.hint_lbl)
        self.halt_lbl = QLabel("")
        self.halt_lbl.setTextFormat(Qt.PlainText)
        self.halt_lbl.setWordWrap(True)
        self.halt_lbl.setStyleSheet(f"color: {T.RED};")
        self.halt_lbl.hide()
        self.machine.body.addWidget(self.halt_lbl)

        self.program_box = QComboBox()
        self.program_box.setToolTip("The program that this state machine runs. Changing it resets the simulation.")
        self.program_box.activated.connect(self._program_chosen)
        self.b_remove = QPushButton("Remove")
        self.b_remove.clicked.connect(self._remove_machine)
        self.program_row = QWidget()
        pr = QHBoxLayout(self.program_row)
        pr.setContentsMargins(0, 0, 0, 0)
        pr.addWidget(dim_label("Program"))
        pr.addWidget(self.program_box, 1)
        pr.addWidget(self.b_remove)
        self.machine.body.addWidget(self.program_row)

        self.b_enable = QPushButton("Stop SM")
        self.b_enable.clicked.connect(self._toggle_enabled)
        self.b_restart = QPushButton("Restart SM")
        self.b_restart.setToolTip(
            "Like pio_sm_restart(): clears the ISR, both shift counters, the delay and any wait for an IRQ flag.\n"
            "PC, X and Y stay as they are. To start over, use Reset instead."
        )
        self.b_restart.clicked.connect(self._restart_machine)
        self.exec_entry = QLineEdit()
        self.exec_entry.setFont(T.mono(9.5))
        self.exec_entry.setPlaceholderText("instruction, e.g. set x, 5")
        self.exec_entry.returnPressed.connect(self._execute)
        self.b_exec = QPushButton("Execute")
        self.b_exec.setToolTip(
            "Like pio_sm_exec(): runs it in the next cycle, also when the state machine is stopped.\n"
            "Labels and defines of the program can be used. Its [delay] is ignored."
        )
        self.b_exec.clicked.connect(self._execute)
        ctl = QHBoxLayout()
        ctl.addWidget(self.b_enable)
        ctl.addWidget(self.b_restart)
        ctl.addWidget(self.exec_entry, 1)
        ctl.addWidget(self.b_exec)
        self.machine.body.addLayout(ctl)

        self.irq = Card("IRQ flags")
        self.irq_flags = IrqFlags()
        self.irq_flags.flagClicked.connect(self._irq_clicked)
        self.irq.body.addWidget(self.irq_flags)

        self.regs = RegistersCard()
        self.regs.bitFlipped.connect(self._flip_bit)

        self.fifos = Card("FIFOs")
        self.tx_view = FifoView(T.ACCENT)
        self.rx_view = FifoView(T.VIOLET)
        self.tx_entry = QLineEdit()
        self.tx_entry.setPlaceholderText("value (dec / 0x.. / 0b..)")
        self.tx_entry.returnPressed.connect(self._push_tx)
        b_push = QPushButton("Push")
        b_push.clicked.connect(self._push_tx)
        b_txclear = QPushButton("Clear")
        b_txclear.clicked.connect(lambda: (self.session.sm.clear_tx(), self._refresh()))
        self.tx_queue_edit = QLineEdit()
        self.tx_queue_edit.setPlaceholderText("feed queue, e.g. 0x55, 0x41")
        self.tx_queue_edit.textChanged.connect(self._tx_queue_changed)
        self.tx_queue_edit.setFont(T.mono(9.5))
        self.auto_feed = QCheckBox("Auto-feed queue into TX FIFO")
        self.auto_feed.setChecked(True)
        self.auto_feed.toggled.connect(lambda on: setattr(self.session.sm, "auto_feed", on))
        self.queue_lbl = dim_label("")

        row = QHBoxLayout()
        row.addWidget(dim_label("TX FIFO  →  OSR"))
        row.addStretch(1)
        self.fifos.body.addLayout(row)
        self.fifos.body.addWidget(self.tx_view)
        r = QHBoxLayout()
        r.addWidget(self.tx_entry, 1)
        r.addWidget(b_push)
        r.addWidget(b_txclear)
        self.fifos.body.addLayout(r)
        self.fifos.body.addWidget(self.tx_queue_edit)
        qr = QHBoxLayout()
        qr.addWidget(self.auto_feed)
        qr.addStretch(1)
        qr.addWidget(self.queue_lbl)
        self.fifos.body.addLayout(qr)
        sep = QFrame()
        sep.setFixedHeight(1)
        sep.setStyleSheet(f"background: {T.BORDER};")
        self.fifos.body.addWidget(sep)
        self.fifos.body.addWidget(dim_label("RX FIFO  ←  ISR"))
        self.fifos.body.addWidget(self.rx_view)
        r2 = QHBoxLayout()
        b_pop = QPushButton("Pop")
        b_pop.clicked.connect(lambda: (self.session.sm.pop_rx(), self._refresh()))
        b_rxclear = QPushButton("Clear log")
        b_rxclear.clicked.connect(self._clear_rx_log)
        self.auto_drain = QCheckBox("Auto-drain RX into log")
        self.auto_drain.setChecked(True)
        self.auto_drain.toggled.connect(lambda on: setattr(self.session.sm, "auto_drain", on))
        r2.addWidget(self.auto_drain)
        r2.addStretch(1)
        r2.addWidget(b_pop)
        r2.addWidget(b_rxclear)
        self.fifos.body.addLayout(r2)
        self.rx_list = QListWidget()
        self.rx_list.setUniformItemSizes(True)
        self.rx_list.setToolTip(f"The last {RX_LOG_ROWS} words received")
        self.rx_list.setFont(T.mono(9.5))
        self.rx_list.setFixedHeight(84)
        self.rx_list.setStyleSheet(f"background: {T.BG}; border: 1px solid {T.BORDER}; border-radius: 6px;")
        self.fifos.body.addWidget(self.rx_list)

        self.gpio = Card("GPIO")
        self.pins = PinGrid()
        self.pins.pinToggled.connect(self._toggle_input)
        self.pins.driveRequested.connect(self._drive_requested)
        self.pins.waveToggled.connect(lambda n: self.wave.toggle_pin(n))
        self.gpio.body.addWidget(self.pins)
        legend = dim_label(
            "■ green = output   ■ blue = input (click to toggle)   ~ driven   ● plotted     "
            "O=OUT  S=SET  D=side-set  J=JMP pin"
        )
        legend.setStyleSheet(f"color: {T.FAINT}; font-size: 11px;")
        legend.setWordWrap(True)
        self.gpio.body.addWidget(legend)

        def scroller(widgets):
            page = QWidget()
            lay = QVBoxLayout(page)
            lay.setContentsMargins(12, 12, 12, 12)
            lay.setSpacing(12)
            for wdg in widgets:
                lay.addWidget(wdg)
            lay.addStretch(1)
            sc = QScrollArea()
            sc.setWidgetResizable(True)
            sc.setWidget(page)
            sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            return sc

        self.config = ConfigPanel()
        self.config.changed.connect(self._config_changed)

        mid_scroll = scroller([self.machine, self.irq, self.regs])
        self.right_tabs = QTabWidget()
        self.right_tabs.addTab(scroller([self.fifos, self.gpio]), "FIFOs && GPIO")
        self.right_tabs.addTab(scroller([self.config]), "State machine config")

        self.machine_bar = MachineBar()
        self.machine_bar.selected.connect(self._select_machine)
        self.machine_bar.addRequested.connect(self._add_requested)
        machine_split = QSplitter(Qt.Horizontal)
        machine_split.addWidget(mid_scroll)
        machine_split.addWidget(self.right_tabs)
        machine_split.setSizes([470, 490])
        machine_box = QWidget()
        mb = QVBoxLayout(machine_box)
        mb.setContentsMargins(0, 0, 0, 0)
        mb.setSpacing(0)
        mb.addWidget(self.machine_bar)
        mb.addWidget(machine_split, 1)

        top_split = QSplitter(Qt.Horizontal)
        top_split.addWidget(left_split)
        top_split.addWidget(machine_box)
        top_split.setStretchFactor(0, 4)
        top_split.setStretchFactor(1, 6)
        top_split.setSizes([640, 960])

        # bottom tabs -------------------------------------------------------------
        self.wave = WaveformView(lambda: self.session)
        self.wave.pinsChanged.connect(self._refresh_pins)
        self.trace = TraceView(lambda: self.session)
        self.listing = ListingTable()
        self.bottom_tabs = QTabWidget()
        self.bottom_tabs.addTab(self.wave, "Waveform")
        self.bottom_tabs.addTab(self.trace, "Execution trace")
        self.bottom_tabs.addTab(self.listing, "Assembled program")

        main_split = QSplitter(Qt.Vertical)
        main_split.addWidget(top_split)
        main_split.addWidget(self.bottom_tabs)
        main_split.setStretchFactor(0, 3)
        main_split.setStretchFactor(1, 2)
        main_split.setSizes([600, 340])
        self.setCentralWidget(main_split)

        self.status_msg = QLabel("")
        self.status_msg.setTextFormat(Qt.PlainText)
        self.statusBar().addWidget(self.status_msg, 1)
        self.pc_status = QLabel("")
        self.statusBar().addPermanentWidget(self.pc_status)

    def _build_actions(self):
        def act(text, slot, shortcut=None, tip=""):
            a = QAction(text, self)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            a.setToolTip(f"{tip} ({shortcut})" if shortcut and tip else tip or text)
            a.triggered.connect(slot)
            return a

        self.a_run = act("▶  Run", self._toggle_run, "F5", "Run / pause")
        self.a_step = act("Step cycle", self._step_once, "F10", "Advance one clock cycle (an instruction, a stall, or one delay cycle)")
        self.a_stepi = act("Step instr", self._step_instruction, "F11", "Execute one whole instruction of the state machine shown, including its delay cycles")
        self.a_back = act("Back", self._step_back, "Shift+F10", "Undo one clock cycle")
        self.a_reset = act("Reset", self._reset, "Ctrl+R", "Reset the simulation")
        self.a_runfor = act("Run for N cycles…", self._run_for, "Ctrl+Shift+R")
        self.a_bp = act("Toggle breakpoint on line", self._toggle_bp_at_cursor, "F9")
        self.a_start_all = act("Start all in step", self._start_all, None,
                               "Like pio_enable_sm_mask_in_sync(): also starts the clock dividers anew, "
                               "so that state machines with the same divider run in the same cycles")
        self.a_stop_all = act("Stop all", self._stop_all, None, "Like pio_set_sm_mask_enabled()")
        self.a_restart_all = act("Restart all", self._restart_all, None,
                                 "Like pio_restart_sm_mask(): see Restart SM. PC, X and Y stay as they are")
        self.all_actions = (self.a_start_all, self.a_stop_all, self.a_restart_all)
        all_menu = QMenu(self)
        all_menu.setToolTipsVisible(True)
        all_menu.addActions(self.all_actions)
        self.machine_bar.all_button.setMenu(all_menu)
        self.a_open = act("Open…", self._open, "Ctrl+O")
        self.a_save = act("Save", self._save, "Ctrl+S")
        self.a_saveas = act("Save as…", lambda: self._save(as_new=True), "Ctrl+Shift+S")
        self.a_vcd = act("Export waveform as VCD…", self._export_vcd)
        self.a_csv = act("Export trace as CSV…", self._export_csv)
        self.a_about = act("About && limitations", self._about)
        self.a_dma = act("DMA timing (measured)", lambda: QMessageBox.about(self, "DMA timing", DMA_TIMING))
        self.a_quit = act("Quit", self.close, "Ctrl+Q")
        for a in (self.a_run, self.a_step, self.a_stepi, self.a_back, self.a_reset, self.a_bp, self.a_runfor):
            self.addAction(a)

        tb = QToolBar("Run")
        tb.setMovable(False)
        tb.setIconSize(QSize(16, 16))
        tb.setToolButtonStyle(Qt.ToolButtonTextOnly)
        self.addToolBar(tb)
        tb.addAction(self.a_run)
        tb.addAction(self.a_back)
        tb.addAction(self.a_step)
        tb.addAction(self.a_stepi)
        tb.addAction(self.a_reset)
        self.run_btn = tb.widgetForAction(self.a_run)
        self.run_btn.setObjectName("primary")
        tb.addSeparator()
        tb.addWidget(QLabel("  Speed "))
        self.speed = QComboBox()
        for label, v in SPEEDS:
            self.speed.addItem(label, v)
        self.speed.setCurrentIndex(DEFAULT_SPEED_INDEX)
        tb.addWidget(self.speed)
        tb.addSeparator()
        ex = QToolButton()
        ex.setText("Examples ▾")
        ex.setPopupMode(QToolButton.InstantPopup)
        m = QMenu(ex)
        for name in EXAMPLES:
            m.addAction(name, lambda n=name: self._load_example(n))
        ex.setMenu(m)
        tb.addWidget(ex)
        tb.addAction(self.a_open)
        tb.addAction(self.a_save)

        menu = self.menuBar()
        fm = menu.addMenu("&File")
        fm.addAction(self.a_open)
        fm.addAction(self.a_save)
        fm.addAction(self.a_saveas)
        fm.addSeparator()
        exm = fm.addMenu("Load example")
        for name in EXAMPLES:
            exm.addAction(name, lambda n=name: self._load_example(n))
        fm.addSeparator()
        fm.addAction(self.a_vcd)
        fm.addAction(self.a_csv)
        fm.addSeparator()
        fm.addAction(self.a_quit)
        rm = menu.addMenu("&Run")
        for a in (self.a_run, self.a_step, self.a_stepi, self.a_back, self.a_reset, self.a_runfor):
            rm.addAction(a)
        rm.addSeparator()
        rm.addActions(self.all_actions)
        rm.addSeparator()
        rm.addAction(self.a_bp)
        hm = menu.addMenu("&Help")
        hm.addAction(self.a_dma)
        hm.addAction(self.a_about)

    # --------------------------------------------------------------- loading --
    def _load_example(self, name: str):
        if not self._confirm_discard():
            return
        self.path = None
        self._load_source(EXAMPLES[name], title=name)

    def _load_source(self, text: str, title: Optional[str] = None):
        self._stop()
        self._loading = True
        self.editor.setPlainText(text)
        self.editor.document().setModified(False)
        self._loading = False
        self.file_label.setText(title or (os.path.basename(self.path) if self.path else "untitled.pio"))
        self.editor.breakpoint_lines.clear()
        res = assemble(text)
        self._apply_result(res, load_sim=True)
        self._saved_header = simfile.format_header(self._current_setup())
        self._update_title()

    def _text_changed(self):
        if self._loading:
            return
        self._stop()
        self.asm_timer.start()
        self._update_title()

    def _assemble(self):
        self._apply_result(assemble(self.editor.toPlainText()), load_sim=False)

    def _apply_result(self, res, load_sim: bool):
        s = self.session
        if load_sim:
            # A file's settings apply even if its code has errors. Otherwise the previous file's
            # settings would still be in force and the next Save would write them into this one.
            setup, self._sim_problems = simfile.parse(res.sim_directives)
            old = None
            s.selected = 0
        else:
            # Only what was just edited, so that this does not undo changes made in the window
            old, setup = self._current_setup(), self._current_setup()
            self._sim_problems = simfile.apply_changes(setup, self._sim_directives, res.sim_directives)
        self._sim_directives = dict(res.sim_directives)
        self._assembled = res
        self._last_res = res = link(res, setup)
        shown = s.selected

        chosen = {n: m.program for n, m in setup.machines.items()}
        if old is None or chosen != {n: m.program for n, m in old.machines.items()} or (
            res.ok and not s.same_code(res.machines)
        ):
            s.load(setup.machines, res.machines)
            if old is None or not self._same_inputs(old, setup):
                s.load_inputs(setup.static_inputs, setup.drivers)
            self._reset_views()
        else:
            if res.ok:
                s.update_text(res.machines)
            if self._same_inputs(old, setup):
                for m in s.machines:
                    if setup.machines[m.number].config != m.config:
                        self._configure(setup.machines[m.number].config, m)
            else:
                for m in s.machines:
                    m.config = setup.machines[m.number].config
                s.load_inputs(setup.static_inputs, setup.drivers)
                s.reset()
                self._reset_views()
            for m in s.machines:
                m.tx_queue = setup.machines[m.number].tx
        self.config.load(s.sm.config)
        if old is None or s.sm.tx_queue != old.machines[shown].tx:
            self._lock_queue_edit(s.sm.tx_queue)
        self._program_changed(res.ok or load_sim)

    def _program_changed(self, show_code: bool):
        """Bring the window in line with what the state machines run now."""
        s, res = self.session, self._last_res
        if show_code:
            self.listing.load(s.sm.program)
            lines = {i.line: a for a, i in s.memory.items()}
            self.editor.set_valid_lines(lines.keys())
            self.editor.set_addr_map(lines)
            self._breakpoints_changed()
        self._update_programs()
        self._update_problems()
        self._set_controls_enabled(res.ok)
        self._refresh()

    @staticmethod
    def _same_inputs(a: simfile.SimSetup, b: simfile.SimSetup) -> bool:
        return (a.static_inputs, a.drivers) == (b.static_inputs, b.drivers)

    def _reset_views(self):
        self.wave.reset(self._mapped_mask())
        self._rx_shown = 0
        self.rx_list.clear()
        self.trace.model_.reset()

    # ----------------------------------------------------------- choice of state machine --
    def _select_machine(self, number: int):
        """Show another state machine. This changes nothing in the simulation."""
        s = self.session
        if number == s.selected:
            return
        s.selected = number
        self.config.load(s.sm.config)
        self._lock_queue_edit(s.sm.tx_queue)
        self._rx_shown = 0
        self.rx_list.clear()
        self.trace.model_.reset()
        self.trace.scrollToBottom()
        self.listing.load(s.sm.program)
        self._update_programs()
        self._refresh()

    def _program_of(self, name: str) -> int:
        """Index of a program by its name in a setup, or -1 if there is no such program."""
        names = [p.name for p in self._assembled.programs]
        return (0 if names else -1) if not name else names.index(name) if name in names else -1

    def _update_programs(self):
        """The choice of programs for the state machine shown."""
        programs, sm = self._assembled.programs, self.session.sm
        self.program_box.clear()
        self.program_box.addItems([p.name if p.line else "(the only program)" for p in programs])
        self.program_box.setCurrentIndex(self._program_of(sm.program_name))
        self.program_box.setPlaceholderText(f"{sm.program_name}?")
        self.b_remove.setText(f"Remove SM{sm.number}")
        self.b_remove.setVisible(sm.number != 0)
        self.program_row.setVisible(sm.number != 0 or len(programs) > 1 or self.program_box.currentIndex() < 0)

    def _change_machines(self, change: Callable[[Dict[int, MachineSetup]], None], select: int, message: str):
        """Change which state machines there are or what they run, and reset."""
        self._stop()
        if self.asm_timer.isActive():
            self.asm_timer.stop()
            self._assemble()
        s, setup = self.session, self._current_setup()
        change(setup.machines)
        self._last_res = link(self._assembled, setup)
        s.load(setup.machines, self._last_res.machines)
        s.selected = select
        self._reset_views()
        self.config.load(s.sm.config)
        self._lock_queue_edit(s.sm.tx_queue)
        self.status_msg.setText(message)
        self._program_changed(True)

    def _name_of(self, index: int) -> str:
        """What a setup calls a program; one without a .program line has no name of its own."""
        p = self._assembled.programs[index]
        return p.name if p.line else ""

    def _add_requested(self, number: int):
        programs = self._assembled.programs
        if len(programs) < 2:
            self._add_machine(number, 0)
            return
        menu = QMenu(self)
        menu.setAttribute(Qt.WA_DeleteOnClose)
        for i, p in enumerate(programs):
            menu.addAction(f"SM{number} runs {p.name}", lambda i=i: self._add_machine(number, i))
        button = self.machine_bar.buttons[number]
        menu.popup(button.mapToGlobal(button.rect().bottomLeft()))

    def _add_machine(self, number: int, program: int):
        name = self._name_of(program) if self._assembled.programs else ""
        self._change_machines(lambda machines: machines.update({number: MachineSetup(program=name)}), number,
                              f"Added SM{number} and reset")

    def _remove_machine(self):
        number = self.session.selected
        self._change_machines(lambda machines: machines.pop(number), 0, f"Removed SM{number} and reset")

    def _program_chosen(self, index: int):
        s = self.session
        if index == self._program_of(s.sm.program_name):
            return
        name, number = self._name_of(index), s.selected
        self._change_machines(lambda machines: setattr(machines[number], "program", name), number,
                              f"SM{number} now runs {name}; reset")

    def _mapped_mask(self) -> int:
        mask = 0
        for m in self.session.machines:
            mask |= m.output_pins()
        return mask

    def _update_problems(self):
        res = self._last_res
        self.problems.clear()
        diag: Dict[int, str] = {}
        items = [(d.line, d.severity, d.message) for d in res.diagnostics]
        items += [(0, "warning", m) for m in self._sim_problems]
        if res.ok:
            for m in self.session.machines:
                who = self._who(m)
                items += [(ln, "warning", who + msg) for ln, msg in m.config_warnings()]
        for line, sev, msg in items:
            if line:
                diag[line] = "error" if sev == "error" or diag.get(line) == "error" else "warning"
            it = QListWidgetItem(("✖  " if sev == "error" else "⚠  ") + (f"line {line}: " if line else "") + msg)
            it.setForeground(T.qc(T.RED if sev == "error" else T.AMBER))
            it.setData(Qt.UserRole, line)
            self.problems.addItem(it)
        if not items:
            it = QListWidgetItem("✓  No problems")
            it.setForeground(T.qc(T.GREEN))
            self.problems.addItem(it)
        self.editor.set_diagnostics(diag)
        n_err = len(res.errors)
        if res.ok:
            self.asm_chip.set(f"{len(self.session.memory)} instr · assembled", "ok")
        else:
            self.asm_chip.set(f"{n_err} error{'s' if n_err != 1 else ''}", "err")

    def _who(self, m: Machine) -> str:
        """Start of a message about a state machine, when there are several."""
        return f"SM{m.number}: " if len(self.session.machines) > 1 else ""

    def _set_controls_enabled(self, ok: bool):
        for a in (self.a_run, self.a_step, self.a_stepi, self.a_back, self.a_runfor, *self.all_actions):
            a.setEnabled(ok)
        for w in (self.b_enable, self.b_restart, self.b_exec, self.exec_entry):
            w.setEnabled(ok)

    # ---------------------------------------------------------------- running --
    def _toggle_run(self):
        if self._running:
            self._stop()
            self._refresh()
        else:
            self._start()

    def _start(self, stop_clock: Optional[int] = None):
        if self.session.halted or not (self._last_res and self._last_res.ok):
            return
        self._running = True
        self._stop_clock = stop_clock
        self._skip_bp_once = True
        self._budget = 0.0
        self._elapsed.start()
        self.timer.start()
        self._set_run_button()
        self._refresh()

    def _stop(self):
        was = self._running
        self._running = False
        if hasattr(self, "timer"):
            self.timer.stop()
        self._stop_clock = None
        self._set_run_button()
        return was

    def _set_run_button(self):
        self.a_run.setText("⏸  Pause" if self._running else "▶  Run")
        self.run_btn.setObjectName("danger" if self._running else "primary")
        self.run_btn.style().unpolish(self.run_btn)
        self.run_btn.style().polish(self.run_btn)

    def _tick(self):
        s = self.session
        dt = self._elapsed.restart() / 1000.0
        cps = self.speed.currentData()
        reason = None
        deadline = time.perf_counter() + TICK_SECONDS
        if cps == 0:
            while time.perf_counter() < deadline:
                reason = self._advance_one()
                if reason:
                    break
        else:
            self._budget = min(self._budget + cps * dt, max(cps * 0.25, 40))
            while self._budget >= 1 and time.perf_counter() < deadline:
                c0 = s.clock
                reason = self._advance_one()
                self._budget -= s.clock - c0
                if reason:
                    break
        if reason:
            self._stop()
            if reason == "halted":
                self.status_msg.setText(s.halted or "")
            elif reason == "breakpoint":
                self.status_msg.setText("Stopped: " + ",  ".join(f"{self._who(m)}breakpoint at line {line}"
                                                   for m, line in self._at_breakpoint()))
            elif reason == "done":
                self.status_msg.setText(f"Ran to clock {s.clock}")
        self._refresh()

    def _advance_one(self) -> Optional[str]:
        s = self.session
        if self._stop_clock is not None and s.clock >= self._stop_clock:
            return "done"
        if self._bp_addrs and not self._skip_bp_once and self._at_breakpoint():
            return "breakpoint"
        self._skip_bp_once = False
        if not s.step():
            return "halted"
        return None

    def _at_breakpoint(self) -> List[Tuple[Machine, int]]:
        """The state machines that have just reached a breakpoint, and its line. This leaves out those that
        are stalled there, so that a run stops on reaching an instruction and not again on every cycle."""
        reached = []
        for m in self.session.machines:
            pc = m.state.program_counter
            last = m.trace[-1] if m.trace else None
            if m.reaches(self._bp_addrs) and not (last and last.stalled and last.pc == pc):
                reached.append((m, self.session.memory[pc].line))
        return reached

    def _step_once(self):
        self._stop()
        self.session.step()
        if self.session.halted:
            self.status_msg.setText(self.session.halted)
        else:
            self.status_msg.setText("")
        self._refresh()

    def _step_instruction(self):
        """Step one whole instruction: finish any delay in progress, then execute the next
        instruction and run out its delay."""
        self._stop()
        s = self.session
        finished = s.step_instruction()
        self.status_msg.setText(s.halted or ("" if finished else "Paused before the end of this long instruction"))
        self._refresh()

    def _step_back(self):
        self._stop()
        configs = [m.config for m in self.session.machines]
        if self.session.step_back():
            undone = [m.config for m in self.session.machines] != configs
            if undone:
                self.config.load(self.session.sm.config)
                self._update_problems()
            self.status_msg.setText("Went back past a change of the settings, which undid it" if undone else "")
        else:
            at_start = self.session.clock == 0
            self.status_msg.setText("Already at the start" if at_start else "Cannot step back any further")
        self._refresh()

    def _reset(self):
        self._stop()
        self.session.reset()
        self._reset_views()
        self.status_msg.setText("Reset")
        self._refresh()

    def _run_for(self):
        n, ok = QInputDialog.getInt(self, "Run for N cycles", "Cycles:", 200, 1, 100_000_000)
        if ok:
            self._start(stop_clock=self.session.clock + n)

    # --------------------------------------------------------------- breakpoints --
    def _breakpoints_changed(self):
        l2a = {i.line: a for a, i in self.session.memory.items()}
        self._bp_addrs = {l2a[l] for l in self.editor.breakpoint_lines if l in l2a}

    def _toggle_bp_at_cursor(self):
        line = self.editor.textCursor().blockNumber() + 1
        if line in self.editor.breakpoint_lines:
            self.editor.breakpoint_lines.discard(line)
        elif line in self.editor.valid_lines:
            self.editor.breakpoint_lines.add(line)
        self.editor.gutter.update()
        self.editor._refresh_selections()
        self._breakpoints_changed()

    # ------------------------------------------------------- state-machine config --
    def _config_changed(self):
        self._stop()
        self._configure(self.config.to_config(self.session.sm.config))
        if self._last_res and self._last_res.ok:
            self._update_problems()
        self._refresh()

    def _configure(self, config: SMConfig, machine: Optional[Machine] = None):
        """Change the settings, from the current cycle on if the simulation has run."""
        s = self.session
        machine = machine or s.sm
        at_start, old = s.clock == 0, machine.config
        machine.configure(config)
        if at_start:
            self._reset_views()
            return
        self.wave.canvas.auto_mask |= self._mapped_mask()
        if any(getattr(config, k) != getattr(old, k) for k in STARTUP_SETTINGS):
            self.status_msg.setText("This takes effect at the next reset")
        elif config != old:
            self.status_msg.setText(f"Settings changed from clock {s.clock} on")

    # ---------------------------------------------------------- state machine control --
    def _toggle_enabled(self):
        self.session.sm.set_running(not self.session.sm.enabled)
        self._refresh()

    def _restart_machine(self):
        self.session.sm.restart()
        self.status_msg.setText("Restarted: the state machine is idle for the next cycle")
        self._refresh()

    def _start_all(self):
        self.session.start_all()
        self.status_msg.setText(f"All state machines run in step from clock {self.session.clock + 1} on")
        self._refresh()

    def _stop_all(self):
        self.session.stop_all()
        self.status_msg.setText("Stopped all state machines")
        self._refresh()

    def _restart_all(self):
        self.session.restart_all()
        self.status_msg.setText("Restarted: all state machines are idle for the next cycle")
        self._refresh()

    def _execute(self):
        try:
            opcode = assemble_instruction(self.exec_entry.text(), self.session.sm.program)
        except AsmError as e:
            self.status_msg.setText(e.message)
            return
        self.session.sm.execute(opcode)
        self.exec_entry.selectAll()
        self.status_msg.setText("" if self._running else "This instruction runs in the next cycle")
        self._refresh()

    def _irq_clicked(self, flag: int, on: bool):
        self.session.set_irq_flag(flag, on)
        self._refresh()

    # --------------------------------------------------------------------- FIFOs --
    def _parse_int(self, text: str) -> Optional[int]:
        try:
            return int(text.strip().replace("_", ""), 0)
        except ValueError:
            return None

    def _push_tx(self):
        v = self._parse_int(self.tx_entry.text())
        if v is None:
            self.status_msg.setText("Enter a number such as 42, 0x2A or 0b101010")
            return
        if not self.session.sm.push_tx(v):
            self.status_msg.setText(f"TX FIFO is full ({self.session.sm.tx_depth} entries)")
        else:
            self.tx_entry.clear()
        self._refresh()

    def _lock_queue_edit(self, words: List[int]):
        text = ", ".join(f"0x{w:X}" for w in words)
        self.tx_queue_edit.blockSignals(True)
        self.tx_queue_edit.setText(text)
        self.tx_queue_edit.blockSignals(False)
        self._tx_queue_changed(text)

    def _tx_queue_changed(self, text: str):
        words, ok = [], True
        for part in text.replace("[", "").replace("]", "").split(","):
            if part.strip():
                v = self._parse_int(part)
                if v is None:
                    ok = False
                else:
                    words.append(v & 0xFFFFFFFF)
        self.tx_queue_edit.setStyleSheet("" if ok else f"border-color: {T.RED};")
        if ok:
            self.session.sm.tx_queue = words
        self._refresh_queue_label()
        self._update_title()

    def _refresh_queue_label(self):
        n = len(self.session.sm.tx_queue)
        self.queue_lbl.setText(f"{min(self.session.sm.tx_pos, n)}/{n} fed" if n else "")

    def _clear_rx_log(self):
        self.session.sm.rx_log.clear()
        self.rx_list.clear()
        self._rx_shown = 0

    # ---------------------------------------------------------------- registers --
    def _flip_bit(self, key: str, bit: int):
        if self._running:
            return
        st = self.session.sm.state
        cur = {
            "x": st.x_register,
            "y": st.y_register,
            "isr": st.input_shift_register.contents,
            "osr": st.output_shift_register.contents,
        }[key]
        self.session.sm.set_register(key, cur ^ (1 << bit))
        self._refresh()

    # --------------------------------------------------------------------- GPIO --
    def _toggle_input(self, pin: int):
        if pin in self.session.drivers:
            self.status_msg.setText(f"GPIO{pin} is driven by a clock/pattern — right-click to stop driving it")
            return
        self.session.toggle_input(pin)
        self._refresh()

    def _drive_requested(self, pin: int, kind: str):
        s = self.session
        if kind == "none":
            s.clear_driver(pin)
        else:
            dlg = (ClockDialog if kind == "clock" else PatternDialog)(pin, s.drivers.get(pin), self)
            if dlg.exec():
                s.set_driver(pin, dlg.result_driver())
        self._refresh()

    # -------------------------------------------------------------------- files --
    def _is_modified(self) -> bool:
        """Unsaved changes to the source, or to the setup that Save stores in its header?"""
        return (
            self.editor.document().isModified()
            or simfile.format_header(self._current_setup()) != self._saved_header
        )

    def _confirm_discard(self) -> bool:
        if not self._is_modified():
            return True
        r = QMessageBox.question(
            self, "Unsaved changes", "Discard unsaved changes?", QMessageBox.Discard | QMessageBox.Cancel
        )
        return r == QMessageBox.Discard

    def _open(self):
        if not self._confirm_discard():
            return
        path, _ = QFileDialog.getOpenFileName(self, "Open PIO program", "", "PIO programs (*.pio *.txt *.s);;All files (*)")
        if path:
            self.open_path(path)

    def open_path(self, path: str):
        try:
            text, note = simfile.read_source(path)
        except OSError as e:
            QMessageBox.warning(self, "Open failed", str(e))
            return
        self.path = path
        self._load_source(text)
        self.status_msg.setText(note or "")

    def _current_setup(self) -> simfile.SimSetup:
        s = self.session
        return simfile.SimSetup({m.number: m.setup() for m in s.machines}, dict(s.drivers), s.input_levels)

    def _save(self, as_new: bool = False):
        path = self.path
        if as_new or not path:
            path, _ = QFileDialog.getSaveFileName(
                self, "Save PIO program", self.path or "program.pio", "PIO programs (*.pio);;All files (*)"
            )
            if not path:
                return
        if self.asm_timer.isActive():  # @sim edits not picked up yet: don't overwrite them
            self.asm_timer.stop()
            self._assemble()
        header = simfile.format_header(self._current_setup())
        text = simfile.replace_header(self.editor.toPlainText(), header)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as e:
            QMessageBox.warning(self, "Save failed", str(e))
            return
        if text != self.editor.toPlainText():
            self._loading = True
            self.editor.replace_text(text)
            self._loading = False
            self._assemble()
        self.editor.document().setModified(False)
        self._saved_header = header
        self.path = path
        self.file_label.setText(os.path.basename(path))
        self._update_title()
        self.status_msg.setText(f"Saved {path}")

    def _export_vcd(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export VCD", "pio.vcd", "Value change dump (*.vcd)")
        if path:
            pins = sorted(self.wave.shown_pins()) or list(range(32))
            if self._write_export(path, self.session.to_vcd(pins)):
                self.status_msg.setText(f"Wrote {path} (open with GTKWave or PulseView)")

    def _export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export trace", "trace.csv", "CSV (*.csv)")
        if path:
            if self._write_export(path, self.session.to_csv()):
                self.status_msg.setText(f"Wrote {path}")

    def _write_export(self, path: str, text: str) -> bool:
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as e:  # e.g. the file is open in Excel
            QMessageBox.warning(self, "Export failed", str(e))
            return False
        return True

    def _about(self):
        QMessageBox.about(self, "About PIO Simulator", ABOUT)

    def _update_title(self):
        name = os.path.basename(self.path) if self.path else self.file_label.text()
        mod = "•" if self._is_modified() else ""
        self.setWindowTitle(f"{mod}{name} — PIO Simulator")

    def closeEvent(self, e):
        if self._confirm_discard():
            self._stop()
            e.accept()
        else:
            e.ignore()

    # ------------------------------------------------------------------ refresh --
    def _hint(self, ins) -> Optional[str]:
        """What the next instruction would find on the pins, the IRQ flags or the FIFO levels."""
        s, st = self.session, self.session.sm.state
        major, low = ins.opcode >> 13, ins.opcode & 0xFF
        dim, hi, flags = T.DIM, T.ACCENT, s.irq_flags
        flag = low & 7
        if low & 0x10:  # REL adds the number of the state machine to the lower two bits
            flag = flag & 4 | (flag + s.sm.number) & 3
        if st.irq_wait_opcode is not None and s.sm.control.direct_opcode is None:
            what = "is set, waits until it is cleared" if flags >> flag & 1 else "has been cleared, proceeds"
            col = T.AMBER if flags >> flag & 1 else T.GREEN
            return f"<span style='color:{dim}'>IRQ WAIT: flag {flag}</span> <b style='color:{col}'>{what}</b>"
        if major == 1 and low >> 5 & 3 == 2:
            level, pol = flags >> flag & 1, low >> 7
            col, what = (T.GREEN, "satisfied, proceeds") if level == pol else (T.AMBER, "not met, stalls")
            return (f"<span style='color:{dim}'>WAIT: IRQ flag {flag} = {level}, needs {pol} →</span> "
                    f"<b style='color:{col}'>{what}</b>")
        if major == 5 and low & 7 == 5:
            c = s.sm.config
            words = len(st.receive_fifo if c.status_sel else st.transmit_fifo)
            value = "0xFFFFFFFF" if words < c.status_n else "0"
            return (f"<span style='color:{dim}'>STATUS: {'RX' if c.status_sel else 'TX'} FIFO has {words} "
                    f"word{'s' if words != 1 else ''}, compared with {c.status_n} →</span> <b style='color:{hi}'>{value}</b>")
        return self._pin_hint(ins)

    def _pin_hint(self, ins) -> Optional[str]:
        """What the next instruction would read from the pins, and whether that is out of date."""
        s = self.session
        values = s.sm.visible_pins(ins.opcode)
        hint = self._pin_reading(ins, values)
        if hint and hint != self._pin_reading(ins, s.pin_view()[0]):
            hint += f" <span style='color:{T.AMBER}'>· the pins have changed since (input delay)</span>"
        return hint

    def _pin_reading(self, ins, values: int) -> Optional[str]:
        """What an instruction would read from pins at these levels."""
        s = self.session
        op = ins.opcode
        major, low = (op >> 13) & 7, op & 0xFF
        base = s.sm.config.in_base
        dim, hi = T.DIM, T.ACCENT

        def b(v, n):
            return f"0b{v & ((1 << n) - 1):0{n}b}"

        if major == 2 and (low >> 5) & 7 == 0:  # IN PINS
            n = (low & 0x1F) or 32
            v = rotate_right(values, base) & ((1 << n) - 1)
            span = f"GPIO{base}" if n == 1 else f"GPIO{(base + n - 1) % 32}…GPIO{base}"
            return (f"<span style='color:{dim}'>IN PINS would sample {span} =</span> "
                    f"<b style='color:{hi}'>{b(v, n)}</b> <span style='color:{dim}'>(0x{v:X})</span>")
        if major == 1 and ((low >> 5) & 3) < 2:  # WAIT GPIO / PIN
            idx, pol = low & 0x1F, (low >> 7) & 1
            if (low >> 5) & 3 == 1:  # PIN counts from the IN base; GPIO does not
                idx = (idx + base) % 32
            lvl = (values >> idx) & 1
            ok = lvl == pol
            verdict = f"<b style='color:{T.GREEN}'>satisfied, proceeds</b>" if ok else f"<b style='color:{T.AMBER}'>not met, stalls</b>"
            return f"<span style='color:{dim}'>WAIT: GPIO{idx} = {lvl}, needs {pol} →</span> {verdict}"
        if major == 0 and (low >> 5) & 7 == 6:  # JMP PIN
            pin = s.sm.config.jmp_pin
            lvl = (values >> pin) & 1
            verdict = f"<b style='color:{hi}'>jump taken</b>" if lvl else "<b>not taken</b>"
            return f"<span style='color:{dim}'>JMP PIN: GPIO{pin} = {lvl} →</span> {verdict}"
        if major == 5 and (low & 7) == 0:  # MOV x, PINS
            return (f"<span style='color:{dim}'>MOV reads GPIO{(base + 31) % 32}…GPIO{base} =</span> "
                    f"<b style='color:{hi}'>0x{rotate_right(values, base):08X}</b>")
        return None

    def _refresh_pins(self):
        s = self.session
        values, dirs = s.pin_view()
        c = s.sm.config
        roles: Dict[int, str] = {}

        def add(base, count, tag):
            for p in range(base, base + count):
                roles[p % 32] = roles.get(p % 32, "") + tag

        add(c.out_base, c.out_count, "O")
        add(c.set_base, c.set_count, "S")
        add(c.sideset_base, s.sm.program.side_set.count, "D")
        add(c.jmp_pin, 1, "J")
        drivers = {}
        for p, d in s.drivers.items():
            drivers[p] = f"clock, period {d.period}" if isinstance(d, Wave) else f"pattern {d.bits}"
        self.pins.set_state(values, dirs, roles, drivers, self.wave.shown_pins())

    def _later(self) -> Optional[str]:
        """When the next instruction executes, or None if that is in the next cycle."""
        m = self.session.sm
        if not m.enabled:
            return "once the state machine is started"
        if m.delay_left and m.config.clock_divider != 1:
            return "after the delay"
        cycles = m.delay_left or m.clocked_in
        return f"in {cycles} cycle{'s' if cycles != 1 else ''}" if cycles else None

    def _machine_texts(self) -> Dict[int, Tuple[str, str]]:
        """Name and activity of each state machine, for its button."""
        s, texts = self.session, {}
        for m in s.machines:
            i = self._program_of(m.program_name)
            name = self._name_of(i) if i >= 0 else m.program_name + "?"
            last = m.trace[-1] if m.trace else None
            what = "stopped" if not m.enabled else "delay" if m.delay_left else "stalled" if last and last.stalled else ""
            pc = f"PC {m.state.program_counter}"
            texts[m.number] = (f"SM{m.number} {name}".rstrip(), f"{pc} {what}".rstrip())
        return texts

    def _refresh(self):
        s = self.session
        self.machine_bar.set_machines(self._machine_texts(), s.selected)
        st = s.sm.state
        prev = s.sm.previous_state
        ins = s.sm.current_instruction()
        stalled = bool(s.sm.trace and s.sm.trace[-1].stalled)

        if s.halted:
            self.status_chip.set("HALTED", "halt")
        elif not s.sm.enabled:
            self.status_chip.set("STOPPED", "pause")
        elif s.sm.delay_left:
            k = s.sm.delay_total - s.sm.delay_left
            self.status_chip.set(f"DELAY {k}/{s.sm.delay_total}", "delay")
        elif self._running:
            self.status_chip.set("STALLED" if stalled else "RUNNING", "stall" if stalled else "run")
        else:
            self.status_chip.set("STALLED" if stalled else "PAUSED", "stall" if stalled else "pause")
        self.clock_lbl.setText(f"clock {s.clock}")
        if s.halted:
            self.halt_lbl.setText(s.halted)
            self.halt_lbl.show()
        else:
            self.halt_lbl.hide()
        act = s.sm.active_instruction()
        manual = s.sm.control.direct_opcode is not None
        if manual:
            self.next_lbl.setText(
                f"<span style='color:{T.DIM}'>by hand →</span> <b>{escape(ins.text)}</b>  "
                f"<span style='color:{T.FAINT}'>0x{ins.opcode:04X}</span>"
            )
        elif s.sm.delay_left and act:
            done = s.sm.delay_total - s.sm.delay_left
            nxt = (f"<b>{escape(ins.text)}</b>" if ins else "outside program")
            self.next_lbl.setText(
                f"<span style='color:{T.DELAY}'>delaying after</span> <b>{escape(act.text)}</b> "
                f"<span style='color:{T.DELAY}'>— delay cycle {done} of {s.sm.delay_total}, "
                f"{s.sm.delay_left} left</span><br>"
                f"<span style='color:{T.DIM}'>next: PC {st.program_counter} →</span> {nxt}"
            )
        elif ins:
            source = f"PC {ins.addr}" if s.sm.exec_opcode is None else f"exec from {ins.addr}"
            self.next_lbl.setText(
                f"<span style='color:{T.DIM}'>{source} →</span> "
                f"<b>{escape(ins.text)}</b>  <span style='color:{T.FAINT}'>0x{ins.opcode:04X}</span>"
            )
        else:
            self.next_lbl.setText(f"PC {st.program_counter} (outside program)")
        hint = self._hint(ins) if ins else None
        later = self._later() if not manual else None
        if hint and later:
            hint = f"<span style='color:{T.FAINT}'>executes {later}; if it ran now:</span><br>" + hint
        elif later and s.sm.clocked_in and not s.sm.delay_left:
            hint = f"<span style='color:{T.FAINT}'>continues {later}</span>"
        self.hint_lbl.setVisible(bool(hint))
        self.hint_lbl.setText(hint or "")
        self.auto_feed.setChecked(s.sm.auto_feed)
        self.auto_drain.setChecked(s.sm.auto_drain)
        self.pc_status.setText(f"{self._who(s.sm)}clock {s.clock}   PC {st.program_counter}   steps {len(s.sm.trace)}   ")

        self.b_enable.setText("Stop SM" if s.sm.enabled else "Start SM")
        self.b_enable.setToolTip(
            "Like pio_sm_set_enabled(). The clock, the inputs and instructions entered by hand continue without it."
        )
        self.irq_flags.set_flags(s.irq_flags)
        self.regs.update_from(st, prev)
        self.tx_view.set_items(st.transmit_fifo, s.sm.tx_depth)
        self.rx_view.set_items(st.receive_fifo, s.sm.rx_depth)
        self._refresh_queue_label()
        if len(s.sm.rx_log) != self._rx_shown:
            if len(s.sm.rx_log) < self._rx_shown:
                self.rx_list.clear()
                self._rx_shown = 0
            first = max(self._rx_shown, len(s.sm.rx_log) - RX_LOG_ROWS)
            self.rx_list.addItems([f"clk {clk:<8} 0x{v:08X}   {v}" for clk, v in s.sm.rx_log[first:]])
            for _ in range(self.rx_list.count() - RX_LOG_ROWS):
                self.rx_list.takeItem(0)
            self._rx_shown = len(s.sm.rx_log)
            self.rx_list.scrollToBottom()

        places = {m.number: m.active_instruction() for m in s.machines} if len(s.machines) > 1 else {}
        self.editor.set_machine_lines({n: i.line if i else 0 for n, i in places.items()})
        self.editor.set_exec_line(act.line if act else 0, delay=bool(s.sm.delay_left))
        self.listing.highlight(act.addr if act else st.program_counter)
        self.wave.refresh()
        self.trace.refresh()
        self._refresh_pins()
        self._update_title()


def main(argv: Optional[List[str]] = None):
    argv = list(sys.argv if argv is None else argv)
    app = QApplication(argv)
    app.setApplicationName("PIO Simulator")
    T.apply_theme(app)
    w = MainWindow()
    w.show()
    if len(argv) > 1:
        w.open_path(argv[1])
    sys.exit(app.exec())
