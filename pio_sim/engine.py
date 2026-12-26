"""Simulation session: a ``pioemu.PioBlock`` plus what the window needs around it.

``pioemu`` emulates the hardware. A ``Session`` adds what is outside of that:
  * the levels and signals applied to the pins from outside, as a timeline;
  * a history, for stepping back;
  * a halt with an explanation when a program runs into an address without an instruction.

Each ``Machine`` is one state machine of the block, with its own program settings, TX feed queue,
RX log and trace.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, replace
from typing import Dict, List, NamedTuple, Optional, Tuple

from pioemu import (
    Activity,
    BlockCycle,
    BlockState,
    EmulationError,
    PioBlock,
    ShiftRegister,
    State,
    StateMachineConfig,
)

from .pioasm import Instruction, Program, disassemble

MAX_TRACE = 200_000  # cycles kept for the waveform and the trace
MAX_HISTORY = 100_000  # cycles that can be stepped back; each takes over 1 KB
MASK32 = 0xFFFFFFFF


@dataclass
class SMConfig:
    """State-machine settings that normally come from the C/MicroPython host code."""

    in_base: int = 0
    out_base: int = 0
    out_count: int = 1
    set_base: int = 0
    set_count: int = 1
    sideset_base: int = 0
    jmp_pin: int = 0
    sync_bypass: int = 0  # mask of the pins whose input synchronizer is bypassed
    shift_isr_right: bool = True
    shift_osr_right: bool = True
    autopush: bool = False
    push_threshold: int = 32
    autopull: bool = False
    pull_threshold: int = 32
    start_pc: int = 0
    outputs_init: bool = True  # pins mapped to OUT/SET/side-set start as outputs
    init_x: int = 0
    init_y: int = 0
    init_isr: int = 0
    init_osr: int = 0  # loaded into the OSR as "full" (nothing shifted out yet) when non-zero

    def to_dict(self) -> dict:
        return dict(self.__dict__)

    @classmethod
    def from_dict(cls, d: dict) -> "SMConfig":
        c = cls()
        for k, v in d.items():
            if hasattr(c, k):
                setattr(c, k, type(getattr(c, k))(v))
        return c


@dataclass
class Wave:
    """A square-wave clock driven onto an input pin."""

    period: int  # cycles; starts low, high for the second half (an odd period is low one cycle longer)
    phase: int = 0

    def _split(self) -> Tuple[int, int]:
        """(period, how many cycles of it are low)."""
        period = max(2, self.period)
        return period, period - period // 2

    def level(self, clock: int) -> int:
        period, low = self._split()
        return int((clock + self.phase) % period >= low)

    def edges(self, t0: int, t1: int) -> List[int]:
        """Clocks in (t0, t1] at which the level changes."""
        period, low = self._split()
        if (t1 - t0) // low > 20000:
            return []
        start = t0 - (t0 + self.phase) % period  # start of the period containing t0
        return [t for p in range(start, t1 + 1, period) for t in (p, p + low) if t0 < t <= t1]


@dataclass
class Pattern:
    """A bit pattern driven onto an input pin (e.g. a UART frame)."""

    bits: str  # string of 0/1, first bit first
    cycles_per_bit: int = 8
    start: int = 0  # clock at which the first bit appears
    repeat: bool = False
    idle: int = 1  # level before the pattern and after it (when not repeating)

    def level(self, clock: int) -> int:
        n = len(self.bits)
        if n == 0 or clock < self.start:
            return self.idle
        idx = (clock - self.start) // max(1, self.cycles_per_bit)
        if idx >= n:
            if not self.repeat:
                return self.idle
            idx %= n
        return 1 if self.bits[idx] == "1" else 0

    def edges(self, t0: int, t1: int) -> List[int]:
        """Clocks in (t0, t1] at which the level can change."""
        cpb, n = max(1, self.cycles_per_bit), len(self.bits)
        if n == 0 or (t1 - t0) // cpb > 20000:
            return []
        out = []
        k = max(0, (t0 - self.start) // cpb + 1)
        while True:
            t = self.start + k * cpb
            if t > t1:
                break
            if t > t0 and (self.repeat or k <= n):
                out.append(t)
            if not self.repeat and k > n:
                break
            k += 1
        return out


class Snapshot(NamedTuple):
    """The moment before a clock cycle."""

    block: BlockState
    tx_pos: Tuple[int, ...]  # of each state machine


class TraceEntry(NamedTuple):
    clock: int  # the clock cycle this entry describes
    cycles: int  # always 1: every clock cycle (instruction, stall or delay) is its own entry
    pc: int  # instruction this cycle belongs to (for delay cycles: the delaying instruction)
    pins: int  # pin values during this cycle (after the instruction, for the executing cycle)
    dirs: int
    x: int
    y: int
    stalled: bool
    delay: int = 0  # k for the k-th delay cycle of the instruction, 0 for the instruction's own cycle
    delay_total: int = 0  # the instruction's [delay] length
    exec_opcode: Optional[int] = None  # set if it ran an instruction supplied by EXEC at ``pc``


def rotate_right(value: int, count: int) -> int:
    """The 32 pins as IN, MOV and WAIT PIN see them with an IN base of ``count``."""
    return ((value >> count) | (value << (32 - count))) & MASK32


def pin_mask(base: int, count: int) -> int:
    """``count`` pins from ``base`` up, wrapping past GPIO31."""
    return rotate_right((1 << count) - 1, 32 - base)


# --------------------------------------------------------------------------- #
# State machine
# --------------------------------------------------------------------------- #


class Machine:
    """One state machine of the session's PIO block."""

    def __init__(self, session: "Session", number: int, program: Program, config: SMConfig):
        self.session = session
        self.number = number
        self.program = program
        self.config = config  # takes effect at the next reset of the session
        self.tx_queue: List[int] = []
        self.auto_feed = True
        self.auto_drain = True
        self._clear_run()

    def _clear_run(self):
        self.tx_pos = 0  # how many words of the TX feed queue have been consumed
        self.rx_log: List[Tuple[int, int]] = []  # (clock, value)
        self.trace: List[TraceEntry] = []

    # -- what the block needs to know --------------------------------------- #
    def _block_config(self) -> StateMachineConfig:
        c, p, ss = self.config, self.program, self.program.side_set
        return StateMachineConfig(
            auto_pull=c.autopull,
            auto_push=c.autopush,
            pull_threshold=c.pull_threshold,
            push_threshold=c.push_threshold,
            shift_isr_right=c.shift_isr_right,
            shift_osr_right=c.shift_osr_right,
            in_base=c.in_base,
            out_base=c.out_base,
            out_count=c.out_count,
            set_base=c.set_base,
            set_count=c.set_count,
            side_set_base=c.sideset_base,
            side_set_count=ss.count,
            side_set_opt=ss.optional,
            side_set_pindirs=ss.pindirs,
            jmp_pin=c.jmp_pin,
            wrap_target=p.wrap_target,
            wrap_top=p.wrap_top,
        )

    def _initial_state(self) -> State:
        c = self.config
        osr = {"output_shift_register": ShiftRegister(c.init_osr & MASK32, 0)} if c.init_osr else {}
        return State(
            program_counter=c.start_pc,
            x_register=c.init_x & MASK32,
            y_register=c.init_y & MASK32,
            input_shift_register=ShiftRegister(c.init_isr & MASK32, 0),
            **osr,
        )

    def output_pins(self) -> int:
        """The pins mapped to OUT, SET and side-set."""
        c = self.config
        return (
            pin_mask(c.out_base, c.out_count)
            | pin_mask(c.set_base, c.set_count)
            | pin_mask(c.sideset_base, self.program.side_set.count)
        )

    # -- accessors ----------------------------------------------------------- #
    @property
    def state(self) -> State:
        return self.session.block.state.state_machines[self.number]

    @property
    def previous_state(self) -> State:
        """The state one cycle ago, or the current one at the start."""
        history = self.session.history
        return history[-1].block.state_machines[self.number] if history else self.state

    @property
    def tx_depth(self) -> int:
        return self.session.block.state.configs[self.number].transmit_fifo_depth

    @property
    def rx_depth(self) -> int:
        return self.session.block.state.configs[self.number].receive_fifo_depth

    @property
    def exec_opcode(self) -> Optional[int]:
        """The instruction supplied by OUT EXEC or MOV EXEC that runs next, if any."""
        return self.state.exec_opcode

    @property
    def delay_left(self) -> int:
        """Delay cycles still to run for the instruction just executed."""
        return self.state.delay_cycles

    @property
    def delay_total(self) -> int:
        return self.trace[-1].delay_total if self.trace else 0

    def _instruction(self, pc: int, supplied: Optional[int]) -> Optional[Instruction]:
        """The instruction at ``pc``, or the one that it supplied through EXEC."""
        if not 0 <= pc < len(self.program):
            return None
        own = self.program.instructions[pc]
        if supplied is None:
            return own
        return Instruction(pc, supplied, own.line, disassemble(supplied, self.program.side_set))

    def _last_instruction(self) -> Optional[Instruction]:
        return self._instruction(self.trace[-1].pc, self.trace[-1].exec_opcode) if self.trace else None

    def current_instruction(self) -> Optional[Instruction]:
        """The next instruction to execute, or the IRQ WAIT that has yet to end."""
        st = self.state
        if st.irq_wait_opcode is not None:
            return self._last_instruction()
        if st.exec_opcode is not None:
            return self._instruction(self.trace[-1].pc, st.exec_opcode)
        return self._instruction(st.program_counter, None)

    def active_instruction(self) -> Optional[Instruction]:
        """The instruction occupying the machine: the one whose delay is running, otherwise
        the next one to execute (PC)."""
        return self._last_instruction() if self.delay_left else self.current_instruction()

    def entry_text(self, e: TraceEntry) -> str:
        """The instruction a trace entry belongs to."""
        ins = self._instruction(e.pc, e.exec_opcode)
        if ins is None:
            return "?"
        return ins.text if e.exec_opcode is None else "exec: " + ins.text

    def reaches(self, addrs) -> bool:
        """Whether the next cycle executes the instruction at one of these addresses."""
        st = self.state
        busy = st.delay_cycles or st.exec_opcode is not None or st.irq_wait_opcode is not None
        return not busy and st.program_counter in addrs

    def visible_pins(self, opcode: int) -> int:
        """Levels on the pins as this instruction would see them if it was executed next."""
        return self.session.block.get_visible_pins(opcode)

    # -- editing the live state (paused) -------------------------------------- #
    def _modify(self, **changes):
        block = self.session.block
        states = {**block.state.state_machines, self.number: replace(self.state, **changes)}
        block.state = replace(block.state, state_machines=states)

    def push_tx(self, value: int) -> bool:
        """False if the TX FIFO is full."""
        return self.session.block.put(self.number, value)

    def clear_tx(self):
        self._modify(transmit_fifo=deque())

    def pop_rx(self) -> Optional[int]:
        value = self.session.block.get(self.number)
        if value is not None:
            self.rx_log.append((self.session.clock, value))
        return value

    def set_register(self, name: str, value: int):
        value &= MASK32
        if name in ("x", "y"):
            self._modify(**{f"{name}_register": value})
        else:
            field = {"isr": "input_shift_register", "osr": "output_shift_register"}[name]
            self._modify(**{field: ShiftRegister(value, getattr(self.state, field).counter)})

    # -- stepping -------------------------------------------------------------- #
    def _feed(self):
        """Move words from the feed queue to the TX FIFO, as far as they fit."""
        if self.auto_feed:
            while self.tx_pos < len(self.tx_queue) and self.push_tx(self.tx_queue[self.tx_pos]):
                self.tx_pos += 1

    def _record(self, cycle: BlockCycle):
        """Add what the state machine did during a cycle to the trace, and log what it sent."""
        done = cycle.state_machines[self.number]
        before, after = cycle.before.state_machines[self.number], cycle.after.state_machines[self.number]
        last = self.trace[-1] if self.trace else None
        delay, delay_total = 0, after.delay_cycles
        if done.activity is Activity.DELAY:
            pc, supplied, delay_total = last.pc, last.exec_opcode, last.delay_total
            delay = delay_total - after.delay_cycles
        elif done.activity is Activity.IRQ_WAIT:
            pc, supplied = last.pc, last.exec_opcode
        else:
            supplied = before.exec_opcode
            pc = last.pc if done.address is None else done.address
        self.trace.append(
            TraceEntry(
                clock=cycle.before.clock,
                cycles=1,
                pc=pc,
                pins=after.pin_values,
                dirs=after.pin_directions,
                x=after.x_register,
                y=after.y_register,
                stalled=done.activity in (Activity.STALLED, Activity.IRQ_WAIT),
                delay=delay,
                delay_total=delay_total,
                exec_opcode=supplied,
            )
        )
        if self.auto_drain:
            while self.state.receive_fifo:
                self.pop_rx()

    def _undo(self):
        """Go back a cycle, with the state of the block already restored."""
        if self.trace:
            self.trace.pop()
        while self.rx_log and self.rx_log[-1][0] > self.session.clock:
            self.rx_log.pop()

    # -- diagnostics against the config ------------------------------------- #
    def config_warnings(self) -> List[Tuple[int, str]]:
        """(source line, message) for program/config mismatches."""
        c = self.config
        out: List[Tuple[int, str]] = []
        for ins in self.program.instructions:
            op, low = ins.opcode, ins.opcode & 0xFF
            major = (op >> 13) & 7
            dest = (low >> 5) & 7
            if major == 3 and dest == 0:
                bits = low & 0x1F or 32
                if bits > c.out_count:
                    out.append((ins.line, f"OUT PINS writes {bits} bit(s) but OUT pin count is {c.out_count}"))
            if major == 3 and dest == 4:
                bits = low & 0x1F or 32
                if bits > c.out_count:
                    out.append((ins.line, f"OUT PINDIRS writes {bits} bit(s) but OUT pin count is {c.out_count}"))
            if major == 7 and dest in (0, 4):
                val = low & 0x1F
                if val >> c.set_count:
                    out.append((ins.line, f"SET value {val} needs more than the {c.set_count} SET pin(s)"))
        return out


# --------------------------------------------------------------------------- #
# Session
# --------------------------------------------------------------------------- #


class Session:
    def __init__(self, program: Program, config: Optional[SMConfig] = None):
        self.machines = [Machine(self, 0, program, config or SMConfig())]
        # External input timeline: pin -> [(clock, level 0/1 | Wave | Pattern)], ascending.
        # A change made at clock t applies from t onward, so it is visible immediately
        # (paused or running) and is undone by stepping back past t.
        self._in_events: Dict[int, List[Tuple[int, object]]] = {}
        self.reset()

    # -- lifecycle --------------------------------------------------------- #
    def set_program(self, program: Program):
        self.sm.program = program
        self.reset()

    def reset(self):
        self._rebase_inputs()
        self.halted: Optional[str] = None
        self.history: List[Snapshot] = []
        self.trimmed = 0  # number of trace entries dropped from the front
        directions = 0
        for m in self.machines:
            m._clear_run()
            if m.config.outputs_init:
                directions |= m.output_pins()
        self.block = PioBlock(
            self.sm.program.opcodes or [0],  # step() does not run an empty program
            {m.number: m._block_config() for m in self.machines},
            initial_state=BlockState(
                input_values=self.effective_inputs(0),
                pin_directions=directions,
                state_machines={m.number: m._initial_state() for m in self.machines},
            ),
            input_sync_bypass=self.sm.config.sync_bypass,
        )

    # -- accessors --------------------------------------------------------- #
    @property
    def sm(self) -> Machine:
        """The state machine that the window shows."""
        return self.machines[0]

    @property
    def clock(self) -> int:
        return self.block.state.clock

    # -- external inputs -------------------------------------------------- #
    def _latest(self, pin: int):
        ev = self._in_events.get(pin)
        return ev[-1][1] if ev else 0

    def _rebase_inputs(self):
        """Keep the current input settings as the baseline at clock 0 (used by reset)."""
        self._in_events = {p: [(0, v)] for p, v in ((p, self._latest(p)) for p in list(self._in_events))}

    @property
    def input_levels(self) -> int:
        """Static (non-driven) levels currently set, one bit per pin."""
        return sum(1 << p for p in self._in_events if self._latest(p) == 1)

    @property
    def drivers(self) -> Dict[int, object]:
        return {p: self._latest(p) for p in self._in_events if not isinstance(self._latest(p), int)}

    def load_inputs(self, static_mask: int, drivers: Dict[int, object]):
        self._in_events = {}
        for pin in range(32):
            if (static_mask >> pin) & 1:
                self._in_events[pin] = [(0, 1)]
        for pin, drv in drivers.items():
            self._in_events[pin] = [(0, drv)]
        self._apply_inputs()

    def _add_event(self, pin: int, value):
        t = self.clock
        ev = self._in_events.setdefault(pin, [(0, 0)])
        while len(ev) > 1 and ev[-1][0] >= t:
            ev.pop()  # a later change at the same clock replaces the earlier one
        if ev and ev[-1][0] >= t:
            ev[-1] = (t, value)
        else:
            ev.append((t, value))
        self._apply_inputs()

    def set_input(self, pin: int, level: int):
        self._add_event(pin, 1 if level else 0)

    def toggle_input(self, pin: int):
        self.set_input(pin, 0 if self.input_at(pin, self.clock) else 1)

    def set_driver(self, pin: int, driver):
        self._add_event(pin, driver)

    def clear_driver(self, pin: int):
        if pin in self.drivers:
            self._add_event(pin, self.input_at(pin, self.clock))

    def _event_at(self, pin: int, t: int):
        ev = self._in_events.get(pin)
        if not ev:
            return 0, 0
        i = bisect_right(ev, t, key=lambda e: e[0]) - 1
        return ev[max(i, 0)]

    def input_at(self, pin: int, t: int) -> int:
        v = self._event_at(pin, t)[1]
        return v if isinstance(v, int) else v.level(t)

    def input_pins(self) -> int:
        """Pins that have been set or driven (for choosing waveform rows)."""
        m = 0
        for p, ev in self._in_events.items():
            if len(ev) > 1 or ev[0][1] != 0:
                m |= 1 << p
        return m

    def input_edges(self, pin: int, t0: int, t1: int) -> List[Tuple[int, int]]:
        """[(clock, level)] describing the external level on ``pin`` over [t0, t1]:
        the level at t0, then every change after it."""
        ev = self._in_events.get(pin, [])
        times = {t for t, _ in ev if t0 < t <= t1}
        for i, (t, v) in enumerate(ev):
            if not isinstance(v, int):
                end = ev[i + 1][0] if i + 1 < len(ev) else t1
                times.update(e for e in v.edges(max(t0, t), min(t1, end)) if e < end or end == t1)
        out = [(t0, self.input_at(pin, t0))]
        for t in sorted(times):
            lvl = self.input_at(pin, t)
            if lvl != out[-1][1]:
                out.append((t, lvl))
        return out

    def effective_inputs(self, clock: Optional[int] = None) -> int:
        """External levels on all pins at ``clock`` (default: now)."""
        clock = self.clock if clock is None else clock
        v = 0
        for pin in self._in_events:
            if self.input_at(pin, clock):
                v |= 1 << pin
        return v & MASK32

    def pin_view(self) -> Tuple[int, int]:
        """(values, directions) as they are on the pins right now."""
        st = self.block.state
        return st.pin_values, st.pin_directions

    def _apply_inputs(self):
        """Put the external levels on the pins of the block. At clock 0 they have always been there."""
        st, levels = self.block.state, self.effective_inputs()
        if st.clock == 0:
            self.block.state = replace(st, input_values=levels, pin_history=())
        elif levels != st.input_values:
            self.block.set_inputs(levels)

    # -- stepping ----------------------------------------------------------- #
    def step(self) -> bool:
        """Advance exactly one clock cycle: execute an instruction, spend a stall cycle,
        or spend one of an instruction's delay cycles. False if halted."""
        if self.halted:
            return False
        if not self.sm.program:
            self.halted = "There is no program to run"
            return False
        now = Snapshot(self.block.state, tuple(m.tx_pos for m in self.machines))
        for m in self.machines:
            m._feed()
        try:
            cycle = self.block.step()
        except EmulationError:
            self._restore(now)
            pc, n = self.sm.state.program_counter, len(self.sm.program)
            self.halted = f"PC {pc} is outside the program (0..{n - 1})"
            return False
        self.history.append(now)
        for m in self.machines:
            m._record(cycle)
        self._apply_inputs()
        self._trim()
        return True

    def _restore(self, snapshot: Snapshot):
        self.block.state = snapshot.block
        for m, tx_pos in zip(self.machines, snapshot.tx_pos):
            m.tx_pos = tx_pos

    def _trim(self):
        if len(self.history) > MAX_HISTORY:
            del self.history[: MAX_HISTORY // 4]
        if len(self.sm.trace) > MAX_TRACE:
            drop = MAX_TRACE // 4
            for m in self.machines:
                del m.trace[:drop]
            self.trimmed += drop

    def step_back(self) -> bool:
        """Undo the last clock cycle. False if there is none, or if it is too long ago."""
        if not self.history:
            return False
        self._restore(self.history.pop())
        for m in self.machines:
            m._undo()
        self.halted = None
        for ev in self._in_events.values():
            while len(ev) > 1 and ev[-1][0] > self.clock:
                ev.pop()
        self._apply_inputs()
        return True

    def run_cycles(self, n: int, breakpoints=frozenset()) -> str:
        """Run until ``n`` more cycles elapse, a breakpoint or a halt.
        Returns the reason: 'done' | 'breakpoint' | 'halted'."""
        target = self.clock + n
        first = True
        while self.clock < target:
            if not first and self.sm.reaches(breakpoints):
                return "breakpoint"
            first = False
            if not self.step():
                return "halted"
        return "done"

    # -- export -------------------------------------------------------------- #
    def to_vcd(self, pins: Optional[List[int]] = None) -> str:
        pins = pins if pins is not None else list(range(32))
        ids = {p: chr(33 + i) for i, p in enumerate(pins)}
        lines = [
            "$timescale 1 ns $end",
            "$scope module pio $end",
            *[f"$var wire 1 {ids[p]} GPIO{p} $end" for p in pins],
            "$upscope $end",
            "$enddefinitions $end",
        ]
        last: Dict[int, Optional[int]] = {p: None for p in pins}
        for t in self.sm.trace:
            changes = []
            for p in pins:
                bit = (t.pins >> p) & 1
                if last[p] != bit:
                    last[p] = bit
                    changes.append(f"{bit}{ids[p]}")
            if changes:
                lines.append(f"#{t.clock}")
                lines.extend(changes)
        lines.append(f"#{self.clock}")
        return "\n".join(lines) + "\n"
