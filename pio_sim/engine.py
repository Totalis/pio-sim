"""Simulation session: a thin stateful layer over ``pioemu.emulate``.

``pioemu`` is a generator that runs a program from an initial ``State``.  The GUI
needs to pause, single-step, step *backwards*, poke FIFOs and toggle input pins
while the program is paused, so the session drives the library one instruction at
a time (a fresh generator per step, seeded with the current immutable ``State``)
and keeps a snapshot history.

Things handled here rather than by the library:
  * side-set (so ``.side_set N opt`` and ``pindirs`` work) -- the opcode handed to
    the library has its side-set bits cleared and the session applies them;
  * the OUT and SET pin mapping -- the library writes from GPIO0 up and the session moves the
    result to the mapped pins, as released versions neither wrap past GPIO31 nor map MOV PINS;
  * external pin drivers (static levels and square-wave clocks);
  * the output latch: what OUT/SET/MOV/side-set last wrote to each pin, kept apart from the
    level on the pin so that it survives while the pin is an input (open-drain buses);
  * a TX feed queue / RX drain log;
  * detection of instructions the library does not implement (IRQ, ...), which
    halt the simulation with an explanation instead of silently misbehaving.
"""

from __future__ import annotations

import inspect
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Deque, Dict, List, NamedTuple, Optional, Tuple

import pioemu

from .pioasm import Instruction, Program, disassemble

MAX_HISTORY = 200_000
FIFO_DEPTH = 4
MASK32 = 0xFFFFFFFF

# Released versions of pioemu have no in_base setting or EXEC, and execute MOV :: as a plain MOV.
HAS_IN_BASE = "in_base" in inspect.signature(pioemu.emulate).parameters
HAS_EXEC = "exec_opcode" in pioemu.State.__dataclass_fields__
HAS_BIT_REVERSE = next(
    pioemu.emulate([0xA032], stop_when=lambda *_: False, initial_state=pioemu.State(y_register=1))  # mov x, ::y
)[1].x_register == 0x80000000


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
    input_delay: bool = False  # programs see the pins as late as they do on the hardware
    sync_bypass: int = 0  # with input_delay: mask of the pins whose input synchronizer is bypassed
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


Driver = "Wave | Pattern"


class Snapshot(NamedTuple):
    state: pioemu.State
    tx_pos: int  # how many words of the TX feed queue have been consumed
    rx_len: int  # length of rx_log at this point
    delay_left: int = 0  # delay cycles still to run for the instruction just executed
    delay_total: int = 0
    latch: int = 0  # output value last written to each pin, whatever its direction
    pc: int = 0  # address of the program instruction that was last executed or used EXEC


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


# --------------------------------------------------------------------------- #
# Opcode classification
# --------------------------------------------------------------------------- #

KINDS = ["jmp", "wait", "in", "out", "push/pull", "mov", "irq", "set"]


def kind_of(opcode: int) -> str:
    return KINDS[(opcode >> 13) & 7]


def unsupported_reason(opcode: int) -> Optional[str]:
    """Why ``pioemu`` cannot execute this opcode correctly (None if it can)."""
    major = (opcode >> 13) & 7
    low = opcode & 0xFF
    if major == 6:
        return "IRQ instructions are not supported by the emulator"
    if major == 1:
        src = (low >> 5) & 3
        if src == 2:
            return "WAIT IRQ is not supported by the emulator"
        if src == 3:
            return "WAIT JMPPIN is not supported by the emulator"
    if major == 2 and ((low >> 5) & 7) in (4, 5):
        return "Reserved IN source"
    if major == 3 and ((low >> 5) & 7) == 7 and not HAS_EXEC:
        return "OUT EXEC is not supported by this version of pioemu"
    if major == 5:
        dest, op, src = (low >> 5) & 7, (low >> 3) & 3, low & 7
        if op == 2 and not HAS_BIT_REVERSE:
            return "MOV with bit-reverse (::) is not supported by this version of pioemu"
        if op == 3:
            return "Reserved MOV operation"
        if dest == 3:
            return "MOV to PINDIRS is not supported by the emulator"
        if dest == 4 and not HAS_EXEC:
            return "MOV to EXEC is not supported by this version of pioemu"
        if src in (4, 5):
            return "MOV from STATUS is not supported by the emulator"
    if major == 7 and ((low >> 5) & 7) in (3, 5, 6, 7):
        return "Invalid SET destination"
    return None


def rotate_right(value: int, count: int) -> int:
    """The 32 pins as IN, MOV and WAIT PIN see them with an IN base of ``count``."""
    return ((value >> count) | (value << (32 - count))) & MASK32


def rotate_left(value: int, count: int) -> int:
    return rotate_right(value & MASK32, 32 - count)


def pin_mask(base: int, count: int) -> int:
    """``count`` pins from ``base`` up, wrapping past GPIO31."""
    return rotate_left((1 << count) - 1, base)


def write_pins(value: int, new: int, base: int, count: int) -> int:
    """``value`` with the low ``count`` bits of ``new`` written to the pins from ``base`` up."""
    mask = pin_mask(base, count)
    return (value & ~mask) | (rotate_left(new, base) & mask)


def uses_gpio_number(opcode: int) -> bool:
    """Whether it is a WAIT GPIO or JMP PIN, which read a pin without the input mapping."""
    return opcode & 0xE060 == 0x2000 or opcode & 0xE0E0 == 0x00C0


def merge_pins(latch: int, dirs: int, inputs: int) -> int:
    """Levels on the pins: outputs show the latch, inputs show the external level."""
    return ((latch & dirs) | (inputs & ~dirs)) & MASK32


def _never(_opcode: int, _state: pioemu.State) -> bool:
    return False


# --------------------------------------------------------------------------- #
# Session
# --------------------------------------------------------------------------- #


class Session:
    def __init__(self, program: Program, config: Optional[SMConfig] = None):
        self.program = program
        self.config = config or SMConfig()
        # External input timeline: pin -> [(clock, level 0/1 | Wave | Pattern)], ascending.
        # A change made at clock t applies from t onward, so it is visible immediately
        # (paused or running) and is undone by stepping back past t.
        self._in_events: Dict[int, List[Tuple[int, object]]] = {}
        self.tx_queue: List[int] = []
        self.auto_feed = True
        self.auto_drain = True
        self.rx_log: List[Tuple[int, int]] = []  # (clock, value)
        self.halted: Optional[str] = None
        self.history: List[Snapshot] = []
        self.trace: List[TraceEntry] = []
        self.trimmed = 0  # number of trace entries dropped from the front
        self.reset()

    # -- lifecycle --------------------------------------------------------- #
    def set_program(self, program: Program):
        self.program = program
        self.reset()

    def reset(self):
        c = self.config
        dirs = 0
        if c.outputs_init:
            dirs = (
                pin_mask(c.out_base, c.out_count)
                | pin_mask(c.set_base, c.set_count)
                | (pin_mask(c.sideset_base, self.program.side_set.count))
            )
        state = pioemu.State(
            program_counter=c.start_pc,
            pin_directions=dirs,
            x_register=c.init_x & MASK32,
            y_register=c.init_y & MASK32,
            input_shift_register=pioemu.ShiftRegister(c.init_isr & MASK32, 0),
        )
        if c.init_osr:
            state = replace(state, output_shift_register=pioemu.ShiftRegister(c.init_osr & MASK32, 0))
        self._rebase_inputs()
        self.history = [Snapshot(state, 0, 0)]
        self.trace = []
        self.trimmed = 0
        self.rx_log = []
        self.halted = None
        self._exec_opcodes = [self._bare(op) for op in self.program.opcodes]

    @staticmethod
    def _bare(opcode: int) -> int:
        """The opcode without side-set and delay, which the session applies."""
        return opcode & ~0x1F00

    # -- accessors --------------------------------------------------------- #
    @property
    def state(self) -> pioemu.State:
        return self.history[-1].state

    @property
    def clock(self) -> int:
        return self.state.clock

    @property
    def tx_pos(self) -> int:
        return self.history[-1].tx_pos

    @property
    def exec_opcode(self) -> Optional[int]:
        """The instruction supplied by OUT EXEC or MOV EXEC that runs next, if any."""
        return getattr(self.state, "exec_opcode", None)

    def _supplied_instruction(self, opcode: int, pc: int) -> Instruction:
        """An instruction supplied by the EXEC at ``pc``, whose place in the source it takes."""
        line = self.program.instructions[pc].line
        return Instruction(pc, opcode, line, disassemble(opcode, self.program.side_set))

    def entry_text(self, e: TraceEntry) -> str:
        """The instruction a trace entry belongs to."""
        if e.exec_opcode is not None:
            return "exec: " + disassemble(e.exec_opcode, self.program.side_set)
        return self.program.instructions[e.pc].text if e.pc < len(self.program) else "?"

    def reaches(self, addrs) -> bool:
        """Whether the next instruction comes from one of these addresses."""
        return self.exec_opcode is None and self.state.program_counter in addrs

    def current_instruction(self):
        if self.exec_opcode is not None:
            return self._supplied_instruction(self.exec_opcode, self.history[-1].pc)
        pc = self.state.program_counter
        if 0 <= pc < len(self.program.instructions):
            return self.program.instructions[pc]
        return None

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

    def _add_event(self, pin: int, value):
        t = self.clock
        ev = self._in_events.setdefault(pin, [(0, 0)])
        while len(ev) > 1 and ev[-1][0] >= t:
            ev.pop()  # a later change at the same clock replaces the earlier one
        if ev and ev[-1][0] >= t:
            ev[-1] = (t, value)
        else:
            ev.append((t, value))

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
        clock = self.state.clock if clock is None else clock
        v = 0
        for pin in self._in_events:
            if self.input_at(pin, clock):
                v |= 1 << pin
        return v & MASK32

    def pin_view(self) -> Tuple[int, int]:
        """(values, directions) as the pins would read right now."""
        dirs = self.state.pin_directions
        return merge_pins(self.history[-1].latch, dirs, self.effective_inputs()), dirs

    def observed_pins(self, opcode: int = 0) -> int:
        """Levels on the pins as an instruction that is executed next sees them.

        With ``input_delay``, that is how the pins were 3 cycles ago: 2 for the synchronizer, which
        can be bypassed, and 1 for the register after the input mapping. WAIT GPIO and JMP PIN do not
        use the mapping, and were measured to see the pins 1 cycle sooner on an RP2040. A program sees
        its own outputs 1 cycle later still, as the pins change in the cycle after it writes them."""
        c = self.config
        if not c.input_delay:
            return self.pin_view()[0]
        mapped = 0 if uses_gpio_number(opcode) else 1
        seen = self._past_pins(2 + mapped)
        if c.sync_bypass:
            seen = (seen & ~c.sync_bypass) | (self._past_pins(mapped) & c.sync_bypass)
        return seen

    def _past_pins(self, cycles: int) -> int:
        """The pins as they were some cycles ago, or at the start if that is less long ago."""
        past = self.history[max(0, len(self.history) - 1 - cycles)]
        return merge_pins(past.latch, past.state.pin_directions, self.effective_inputs(max(0, self.clock - cycles)))

    # -- editing the live state (paused) ----------------------------------- #
    def _replace_top(self, **changes):
        top = self.history[-1]
        self.history[-1] = top._replace(**{k: v for k, v in changes.items() if k in top._fields})

    def _modify_state(self, **changes):
        self._replace_top(state=replace(self.state, **changes))

    def push_tx(self, value: int) -> bool:
        s = self.state
        if len(s.transmit_fifo) >= FIFO_DEPTH:
            return False
        self._modify_state(transmit_fifo=deque([*s.transmit_fifo, value & MASK32]))
        return True

    def clear_tx(self):
        self._modify_state(transmit_fifo=deque())

    def pop_rx(self) -> Optional[int]:
        s = self.state
        if not s.receive_fifo:
            return None
        fifo = deque(s.receive_fifo)
        v = fifo.popleft()
        self._modify_state(receive_fifo=fifo)
        self.rx_log.append((s.clock, v))
        self._replace_top(rx_len=len(self.rx_log))
        return v

    def clear_rx(self):
        self._modify_state(receive_fifo=deque())

    def set_register(self, name: str, value: int):
        value &= MASK32
        if name == "x":
            self._modify_state(x_register=value)
        elif name == "y":
            self._modify_state(y_register=value)
        elif name == "isr":
            cur = self.state.input_shift_register
            self._modify_state(input_shift_register=pioemu.ShiftRegister(value, cur.counter))
        elif name == "osr":
            cur = self.state.output_shift_register
            self._modify_state(output_shift_register=pioemu.ShiftRegister(value, cur.counter))

    # -- stepping ----------------------------------------------------------- #
    def _prepare(self, top: Snapshot) -> Tuple[pioemu.State, int]:
        """Feed TX queue and apply external pin levels before an instruction."""
        state, tx_pos = top.state, top.tx_pos
        if self.auto_feed and tx_pos < len(self.tx_queue) and len(state.transmit_fifo) < FIFO_DEPTH:
            fifo = deque(state.transmit_fifo)
            while tx_pos < len(self.tx_queue) and len(fifo) < FIFO_DEPTH:
                fifo.append(self.tx_queue[tx_pos] & MASK32)
                tx_pos += 1
            state = replace(state, transmit_fifo=fifo)
        values = merge_pins(top.latch, state.pin_directions, self.effective_inputs(state.clock))
        if values != state.pin_values:
            state = replace(state, pin_values=values)
        return state, tx_pos

    def _osr_empty(self, state: pioemu.State) -> bool:
        return state.output_shift_register.counter >= self.config.pull_threshold

    def _halt(self, reason: str) -> bool:
        self.halted = reason
        return False

    def step(self) -> bool:
        """Advance exactly one clock cycle: execute an instruction, spend a stall cycle,
        or spend one of an instruction's delay cycles. False if halted."""
        if self.halted:
            return False
        prog = self.program
        top = self.history[-1]
        if top.delay_left > 0:
            return self._step_delay(top)
        ins = self.current_instruction()
        if ins is None:
            return self._halt(f"PC {top.state.program_counter} is outside the program (0..{len(prog) - 1})")
        pc = ins.addr
        supplied = self.exec_opcode  # by EXEC; runs without moving the PC
        where = f"instruction {pc}: {ins.text}" if supplied is None else f"supplied by instruction {pc}: {ins.text}"
        reason = unsupported_reason(ins.opcode)
        if reason:
            return self._halt(f"{reason} ({where})")

        c = self.config
        if c.in_base and not HAS_IN_BASE:
            return self._halt("IN base is not supported by this version of pioemu")

        state, tx_pos = self._prepare(top)
        if c.input_delay:
            state = replace(state, pin_values=self.observed_pins(ins.opcode))  # the real levels go back in below
        if supplied is not None:
            state = replace(state, exec_opcode=self._bare(supplied))
        # WAIT, IN and PUSH/PULL stall by leaving the PC alone, but one that wraps to itself would do
        # so on completing, too. So they run with no wrap in reach, and the wrap is applied below.
        waits = (ins.opcode >> 13) & 7 in (1, 2, 4)
        gen = pioemu.emulate(
            self._exec_opcodes,
            stop_when=_never,
            initial_state=state,
            auto_push=c.autopush,
            auto_pull=c.autopull,
            push_threshold=c.push_threshold,
            pull_threshold=c.pull_threshold,
            shift_isr_right=c.shift_isr_right,
            shift_osr_right=c.shift_osr_right,
            out_base=0,  # _map_outputs applies the pin mapping
            out_count=32,
            set_base=0,
            set_count=5,
            jmp_pin=c.jmp_pin,
            **({"in_base": c.in_base} if HAS_IN_BASE else {}),
            wrap_target=prog.wrap_target,
            wrap_top=len(prog) if waits else prog.wrap_top,
        )
        try:
            before, after = next(gen)
        except StopIteration:
            return self._halt(f"Emulator cannot execute this ({where})")
        except IndexError:
            return self._halt("PC ran past the end of the program")

        if waits:
            stalled = after.program_counter == pc if supplied is None else after.exec_opcode is not None
            if not stalled and supplied is None and pc == prog.wrap_top:
                after = replace(after, program_counter=prog.wrap_target)
        else:  # only an OUT waiting for autopull can still stall
            stalled = kind_of(ins.opcode) == "out" and c.autopull and self._osr_empty(before)
        if stalled and supplied is not None:
            after = replace(after, exec_opcode=supplied)  # with its side-set

        latch = top.latch
        if not stalled:
            after, latch = self._map_outputs(before, after, latch, ins.opcode)
        after, latch = self._apply_side_set(after, latch, ins.opcode)
        inputs = self.effective_inputs(before.clock)
        # Each delay cycle is a step of its own, that follows the one of the instruction. This includes
        # the delay of OUT EXEC and MOV EXEC: the datasheet says that it is ignored, but an RP2040 waits.
        delay = 0 if stalled else (ins.opcode >> 8) & ((1 << prog.side_set.delay_bits) - 1)
        clock = before.clock + 1
        changes = {"clock": clock, "pin_values": merge_pins(latch, after.pin_directions, inputs)}
        if self.auto_drain and after.receive_fifo:
            self.rx_log.extend((clock, v) for v in after.receive_fifo)
            changes["receive_fifo"] = deque()
        rx_len = len(self.rx_log)
        after = replace(after, **changes)

        self.trace.append(
            TraceEntry(
                clock=before.clock,
                cycles=1,
                pc=pc,
                pins=after.pin_values,
                dirs=after.pin_directions,
                x=after.x_register,
                y=after.y_register,
                stalled=stalled,
                delay=0,
                delay_total=delay,
                exec_opcode=supplied,
            )
        )
        self.history.append(Snapshot(after, tx_pos, rx_len, delay, delay, latch, pc))
        self._trim_history()
        return True

    def _step_delay(self, top: Snapshot) -> bool:
        """One idle cycle of the previous instruction's [delay]."""
        st, tx_pos = self._prepare(top)  # inputs as they are during this cycle
        if self.config.autopull and self._osr_empty(st) and st.transmit_fifo:  # refills on any cycle
            fifo = deque(st.transmit_fifo)
            osr = pioemu.ShiftRegister(fifo.popleft(), 0)
            st = replace(st, transmit_fifo=fifo, output_shift_register=osr)
        k = top.delay_total - top.delay_left + 1
        self.trace.append(
            TraceEntry(
                clock=st.clock,
                cycles=1,
                pc=top.pc,
                pins=st.pin_values,
                dirs=st.pin_directions,
                x=st.x_register,
                y=st.y_register,
                stalled=False,
                delay=k,
                delay_total=top.delay_total,
                exec_opcode=self.trace[-1].exec_opcode if self.trace else None,
            )
        )
        self.history.append(
            Snapshot(
                replace(st, clock=st.clock + 1),
                tx_pos,
                top.rx_len,
                top.delay_left - 1,
                top.delay_total,
                top.latch,
                top.pc,
            )
        )
        self._trim_history()
        return True

    @property
    def delay_left(self) -> int:
        return self.history[-1].delay_left

    @property
    def delay_total(self) -> int:
        return self.history[-1].delay_total

    def active_instruction(self):
        """The instruction occupying the machine: the one whose delay is running, otherwise
        the next one to execute (PC)."""
        if self.delay_left and self.trace:
            pc, opcode = self.trace[-1].pc, self.trace[-1].exec_opcode
            if opcode is not None:
                return self._supplied_instruction(opcode, pc)
            if 0 <= pc < len(self.program.instructions):
                return self.program.instructions[pc]
        return self.current_instruction()

    def _trim_history(self):
        if len(self.history) > MAX_HISTORY:
            drop = MAX_HISTORY // 4
            del self.history[:drop]
            del self.trace[:drop]
            self.trimmed += drop

    def _map_outputs(
        self, before: pioemu.State, after: pioemu.State, latch: int, opcode: int
    ) -> Tuple[pioemu.State, int]:
        """Move what OUT, MOV or SET wrote from GPIO0 up to the mapped pins; returns (state, latch).

        ``pioemu`` has a single pin_values word, so its result mixes written and sampled bits;
        only the bits this instruction actually writes are taken from it."""
        major, dest, c = (opcode >> 13) & 7, (opcode >> 5) & 7, self.config
        if major in (3, 5):  # OUT, MOV
            base, count = c.out_base, c.out_count
        elif major == 7:  # SET
            base, count = c.set_base, c.set_count
        else:
            return after, latch
        if dest == 0:  # PINS
            latch = write_pins(latch, after.pin_values, base, count)
        elif dest == 4 and major != 5:  # PINDIRS
            dirs = write_pins(before.pin_directions, after.pin_directions, base, count)
            after = replace(after, pin_directions=dirs)
        return after, latch

    def _apply_side_set(self, state: pioemu.State, latch: int, opcode: int) -> Tuple[pioemu.State, int]:
        """Apply side-set to the pin directions or the output latch; returns (state, latch)."""
        ss = self.program.side_set
        if not ss.count:
            return state, latch
        fld = (opcode >> (8 + ss.delay_bits)) & ((1 << ss.field_bits) - 1)
        if ss.optional:
            if not (fld >> ss.count) & 1:
                return state, latch
            fld &= (1 << ss.count) - 1
        base = self.config.sideset_base
        if ss.pindirs:
            return replace(state, pin_directions=write_pins(state.pin_directions, fld, base, ss.count)), latch
        return state, write_pins(latch, fld, base, ss.count)

    def step_back(self) -> bool:
        if len(self.history) <= 1:
            return False
        self.history.pop()
        if self.trace:
            self.trace.pop()
        top = self.history[-1]
        del self.rx_log[top.rx_len:]
        self.halted = None
        t = top.state.clock
        for ev in self._in_events.values():
            while len(ev) > 1 and ev[-1][0] > t:
                ev.pop()
        return True

    def run_cycles(self, n: int, breakpoints=frozenset()) -> str:
        """Run until ``n`` more cycles elapse, a breakpoint or a halt.
        Returns the reason: 'done' | 'breakpoint' | 'halted'."""
        target = self.clock + n
        first = True
        while self.clock < target:
            if not first and self.reaches(breakpoints):
                return "breakpoint"
            first = False
            if not self.step():
                return "halted"
        return "done"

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
        for t in self.trace:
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
