"""Simulation session: a ``pioemu.PioBlock`` plus what the window needs around it.

``pioemu`` emulates the hardware. A ``Session`` adds what is outside of that:
  * the levels and signals applied to the pins from outside, as a timeline;
  * a history, for stepping back;
  * a halt with an explanation when a program runs into an address without an instruction.

Each ``Machine`` is one state machine of the block, with its own program, settings, TX feed queue,
RX log and trace. Those with the same program share its instructions in memory.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field, fields, replace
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
    StateMachineControl,
)

from .pioasm import Instruction, Program, disassemble, place_programs

MAX_TRACE = 200_000  # cycles kept for the waveform and the trace
MAX_HISTORY = 100_000  # cycles that can be stepped back; each takes over 1 KB
MASK32 = 0xFFFFFFFF

FIFO_JOINS = ("none", "tx", "rx")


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
    sync_bypass: int = 0  # mask of the pins whose input synchronizer is bypassed: the same for all state machines
    shift_isr_right: bool = True
    shift_osr_right: bool = True
    autopush: bool = False
    push_threshold: int = 32
    autopull: bool = False
    pull_threshold: int = 32
    fifo_join: str = "none"  # "tx" or "rx" gives that FIFO all 8 words, and leaves the other without any
    status_sel: int = 0  # FIFO that MOV from STATUS looks at: 0 = TX, 1 = RX
    status_n: int = 0  # STATUS is all ones while that FIFO has fewer words than this, otherwise 0
    out_sticky: bool = False  # repeat the latest OUT, MOV or SET write to the pins on every cycle
    inline_out_en: bool = False  # OUT and MOV only write to the pins if data bit out_en_sel is 1
    out_en_sel: int = 0
    clock_divider: float = 1.0
    start_pc: int = 0  # counted from the start of the program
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


# Settings that only matter when the program starts. The others can be changed while it runs.
STARTUP_SETTINGS = ("start_pc", "outputs_init", "init_x", "init_y", "init_isr", "init_osr")


@dataclass
class MachineSetup:
    """What a file says about one state machine."""

    config: SMConfig = field(default_factory=SMConfig)
    tx: List[int] = field(default_factory=list)
    program: str = ""  # name of the program that it runs; empty = the first one in the file


def round_divider(value: float) -> float:
    """The nearest clock divider that the hardware has: it counts in 1/256."""
    return round(min(65536.0, max(1.0, value)) * 256) / 256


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
    configs: Tuple[SMConfig, ...]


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
    exec_opcode: Optional[int] = None  # set if it ran an instruction supplied by EXEC at ``pc``, or by hand
    irq: int = 0  # the IRQ flags after this cycle
    idle: str = ""  # why the state machine did nothing: "divider", "stopped" or "restarting"
    manual: bool = False  # ran an instruction that was entered by hand, see Machine.execute()
    interrupted: Optional["TraceEntry"] = None  # for a manual one: what the program was doing


_IDLE = {Activity.NOT_CLOCKED: "divider", Activity.STOPPED: "stopped", Activity.RESTARTING: "restarting"}


def _is_irq_wait(opcode: int) -> bool:
    return opcode & 0xE060 == 0xC020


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
        self.program_name = ""  # as chosen in the file, see MachineSetup
        self.config = config  # use configure() to change it while the program runs
        self.tx_queue: List[int] = []
        self.auto_feed = True
        self.auto_drain = True
        self._clear_run()

    def _clear_run(self):
        self.tx_pos = 0  # how many words of the TX feed queue have been consumed
        self.rx_log: List[Tuple[int, int]] = []  # (clock, value)
        self.trace: List[TraceEntry] = []

    def setup(self) -> MachineSetup:
        return MachineSetup(replace(self.config), list(self.tx_queue), self.program_name)

    # -- what the block needs to know --------------------------------------- #
    def _block_config(self) -> StateMachineConfig:
        c, p, ss = self.config, self.program, self.program.side_set
        return StateMachineConfig(
            auto_pull=c.autopull,
            auto_push=c.autopush,
            pull_threshold=c.pull_threshold,
            push_threshold=c.push_threshold,
            fifo_join_tx=c.fifo_join == "tx",
            fifo_join_rx=c.fifo_join == "rx",
            status_sel=c.status_sel,
            status_n=c.status_n,
            out_sticky=c.out_sticky,
            inline_out_en=c.inline_out_en,
            out_en_sel=c.out_en_sel,
            clock_divider=c.clock_divider,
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
            program_counter=self.program.offset + c.start_pc,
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
    def control(self) -> StateMachineControl:
        return self.session.block.state.controls[self.number]

    @property
    def enabled(self) -> bool:
        return self.control.enabled

    @property
    def clocked_in(self) -> int:
        """Cycles that the clock divider skips before the state machine runs again."""
        return max(0, self.control.clocked_at - self.session.clock)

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
        occupant = self._occupant(self.state)
        return max(occupant.delay_total if occupant else 0, self.delay_left)

    def _occupant(self, state: State) -> Optional[TraceEntry]:
        """The latest entry of what the state machine is busy with. This leaves out instructions
        entered by hand, except for an IRQ WAIT that still waits in ``state``."""
        e = self.trace[-1] if self.trace else None
        while e and e.manual and not (state.irq_wait_opcode is not None and _is_irq_wait(e.exec_opcode)):
            e = e.interrupted
        return e

    def _instruction(self, pc: int, supplied: Optional[int]) -> Optional[Instruction]:
        """The instruction at ``pc``, or the one supplied there through EXEC or by hand."""
        own = self.program.at(pc)
        if own is None and pc in self.session.memory:  # in the program of another state machine
            other = self.session.memory[pc]
            own = replace(other, text=disassemble(other.opcode, self.program.side_set))
        if supplied is None:
            return own
        return Instruction(pc, supplied, own.line if own else 0, disassemble(supplied, self.program.side_set))

    def _occupying_instruction(self) -> Optional[Instruction]:
        e = self._occupant(self.state)
        return self._instruction(e.pc, e.exec_opcode) if e else None

    def current_instruction(self) -> Optional[Instruction]:
        """The next instruction to execute, or the IRQ WAIT that has yet to end."""
        st, manual = self.state, self.control.direct_opcode
        if manual is not None:
            return self._instruction(st.program_counter, manual)
        if st.irq_wait_opcode is not None:
            return self._occupying_instruction()
        if st.exec_opcode is not None:
            return self._instruction(self._occupant(st).pc, st.exec_opcode)
        return self._instruction(st.program_counter, None)

    def active_instruction(self) -> Optional[Instruction]:
        """The instruction occupying the machine: the one whose delay is running, otherwise
        the next one to execute (PC)."""
        delaying = self.delay_left and self.control.direct_opcode is None
        return self._occupying_instruction() if delaying else self.current_instruction()

    def entry_text(self, e: TraceEntry) -> str:
        """The instruction a trace entry belongs to."""
        ins = self._instruction(e.pc, e.exec_opcode)
        if ins is None:
            return "?"
        return ins.text if e.exec_opcode is None else ("manual: " if e.manual else "exec: ") + ins.text

    def reaches(self, addrs) -> bool:
        """Whether the next cycle executes the instruction at one of these addresses."""
        st, c = self.state, self.control
        if st.program_counter not in addrs or not c.enabled or c.restarting or c.direct_opcode is not None:
            return False
        busy = st.delay_cycles or st.exec_opcode is not None or st.irq_wait_opcode is not None
        return not busy and c.is_clocked(self.session.clock)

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

    # -- what the host can do while the program runs -------------------------- #
    def configure(self, config: SMConfig):
        """Change settings from the next cycle on, as the host would by writing to the registers.
        Those in STARTUP_SETTINGS take effect at the next reset. Before the first cycle there is
        nothing to preserve, so then this resets. Stepping back undoes a change."""
        session, old, self.config = self.session, self._block_config(), config
        for m in session.machines:
            if m.config.sync_bypass != config.sync_bypass:
                m.config = replace(m.config, sync_bypass=config.sync_bypass)
        if session.clock == 0:
            stopped = [m for m in session.machines if not m.enabled]
            session.reset()
            for m in stopped:
                m.set_running(False)
            return
        new = self._block_config()
        if new.clock_divider != old.clock_divider:
            session.block.set_clock_divider(self.number, new.clock_divider)
        changes = {
            f.name: getattr(new, f.name)
            for f in fields(new)
            if f.name != "clock_divider" and getattr(new, f.name) != getattr(old, f.name)
        }
        if changes:
            session.block.configure(self.number, **changes)
        session._update_sync_bypass()

    def set_running(self, on: bool):
        """Start or stop the state machine, like pio_sm_set_enabled()."""
        (self.session.block.start if on else self.session.block.stop)(self.number)
        self.session.halted = None

    def restart(self):
        """Clear the state that a program cannot reach, like pio_sm_restart(). PC, X and Y remain."""
        self.session.block.restart(self.number)
        self.session.halted = None

    def execute(self, opcode: int):
        """Run an instruction in the next cycle, even when stopped, like pio_sm_exec()."""
        self.session.block.execute(self.number, opcode)
        self.session.halted = None

    # -- stepping -------------------------------------------------------------- #
    def _feed(self):
        """Move words from the feed queue to the TX FIFO, as far as they fit."""
        if self.auto_feed and not self.control.clearing_fifos:
            while self.tx_pos < len(self.tx_queue) and self.push_tx(self.tx_queue[self.tx_pos]):
                self.tx_pos += 1

    def _record(self, cycle: BlockCycle):
        """Add what the state machine did during a cycle to the trace, and log what it sent."""
        done = cycle.state_machines[self.number]
        before, after = cycle.before.state_machines[self.number], cycle.after.state_machines[self.number]
        activity = done.activity
        occupant = self._occupant(before)
        direct = cycle.before.controls[self.number].direct_opcode is not None
        idle = _IDLE.get(activity, "")
        pc, supplied, manual, interrupted = before.program_counter, before.exec_opcode, False, None
        stalled = activity in (Activity.STALLED, Activity.IRQ_WAIT)
        delay, delay_total = 0, after.delay_cycles
        if direct:
            supplied, manual, interrupted, delay_total = done.opcode, True, occupant, 0
        elif idle == "restarting":
            supplied, delay_total = None, 0
        elif idle or activity in (Activity.DELAY, Activity.IRQ_WAIT):  # part of an earlier instruction
            if occupant:
                pc, supplied = occupant.pc, occupant.exec_opcode
                manual, interrupted = occupant.manual, occupant.interrupted
            if idle and occupant:
                stalled, delay, delay_total = occupant.stalled, occupant.delay, occupant.delay_total
            elif activity is Activity.DELAY:
                delay_total = max(occupant.delay_total if occupant else 0, before.delay_cycles)
                delay = delay_total - after.delay_cycles
        elif done.address is None and occupant:  # supplied by EXEC
            pc = occupant.pc
        self.trace.append(
            TraceEntry(
                cycle.before.clock,
                1,
                pc,
                after.pin_values,
                after.pin_directions,
                after.x_register,
                after.y_register,
                stalled,
                delay,
                delay_total,
                supplied,
                after.irq_flags,
                idle,
                manual,
                interrupted,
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
        if c.fifo_join == "rx" and c.autopull:
            out.append((0, "Autopull never gets a word: the FIFOs are joined for RX"))
        if c.fifo_join == "tx" and c.autopush:
            out.append((0, "Autopush always stalls: the FIFOs are joined for TX"))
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
            if major == 4 and low & 0x20:  # that blocks
                if low & 0x80 and c.fifo_join == "rx":
                    out.append((ins.line, "PULL never gets a word: the FIFOs are joined for RX"))
                if not low & 0x80 and c.fifo_join == "tx":
                    out.append((ins.line, "PUSH always stalls: the FIFOs are joined for TX"))
            if major == 5 and low & 7 == 5 and c.status_n == 0:
                out.append((ins.line, "STATUS is always 0, because its level is set to 0"))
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
        """With a single state machine; use load() for others."""
        self.machines: List[Machine] = []
        self.selected = 0  # number of the state machine that the window shows
        # External input timeline: pin -> [(clock, level 0/1 | Wave | Pattern)], ascending.
        # A change made at clock t applies from t onward, so it is visible immediately
        # (paused or running) and is undone by stepping back past t.
        self._in_events: Dict[int, List[Tuple[int, object]]] = {}
        self.load({0: MachineSetup(config or SMConfig())}, {0: place_programs([program])[0]})

    # -- lifecycle --------------------------------------------------------- #
    def load(self, setups: Dict[int, MachineSetup], programs: Dict[int, Program]):
        """Use these state machines, by their number, and reset. The programs have their place in
        memory already, see place_programs()."""
        old = {m.number: m for m in self.machines}
        sync_bypass = setups[min(setups)].config.sync_bypass
        self.machines = []
        for number, setup in sorted(setups.items()):
            setup.config.sync_bypass = sync_bypass
            m = old.get(number) or Machine(self, number, programs[number], setup.config)
            m.program, m.config = programs[number], setup.config
            m.program_name, m.tx_queue = setup.program, list(setup.tx)
            self.machines.append(m)
        if self.selected not in setups:
            self.selected = min(setups)
        self.reset()

    def same_code(self, programs: Dict[int, Program]) -> bool:
        """Whether these are the programs that are loaded, apart from their text."""

        def code(p: Program):
            return p.opcodes, p.offset, p.wrap_target, p.wrap_top, p.side_set

        return {m.number: code(m.program) for m in self.machines} == {n: code(p) for n, p in programs.items()}

    def update_text(self, programs: Dict[int, Program]):
        """Replace the programs by ones with the same code."""
        for m in self.machines:
            m.program = programs[m.number]
        self._update_memory()

    def _update_memory(self):
        self.memory: Dict[int, Instruction] = {i.addr: i for m in self.machines for i in m.program.instructions}

    def reset(self):
        self._update_memory()
        self._rebase_inputs()
        self.halted: Optional[str] = None
        self.history: List[Snapshot] = []
        self.trimmed = 0  # number of trace entries dropped from the front
        directions = 0
        for m in self.machines:
            m._clear_run()
            if m.config.outputs_init:
                directions |= m.output_pins()
        self._sync_bypass = self.sm.config.sync_bypass
        contents = [self.memory[a].opcode if a in self.memory else None for a in range(max(self.memory, default=0) + 1)]
        self.block = PioBlock(
            [opcode or 0 for opcode in contents],
            {m.number: m._block_config() for m in self.machines},
            initial_state=BlockState(
                input_values=self.effective_inputs(0),
                pin_directions=directions,
                state_machines={m.number: m._initial_state() for m in self.machines},
            ),
            input_sync_bypass=self._sync_bypass,
        )
        if None in contents:  # so that running into a gap between programs is noticed
            self.block.state = replace(self.block.state, opcodes=tuple(contents))

    def _update_sync_bypass(self):
        """Continue with another setting for the input synchronizers, which PioBlock keeps outside of its state."""
        if self.sm.config.sync_bypass != self._sync_bypass:
            self._sync_bypass = self.sm.config.sync_bypass
            st = self.block.state
            opcodes = [opcode or 0 for opcode in st.opcodes]
            self.block = PioBlock(opcodes, st.configs, initial_state=st, input_sync_bypass=self._sync_bypass)
            self.block.state = st

    # -- accessors --------------------------------------------------------- #
    @property
    def sm(self) -> Machine:
        """The state machine that the window shows."""
        return self.machine(self.selected)

    def machine(self, number: int) -> Machine:
        return next(m for m in self.machines if m.number == number)

    @property
    def clock(self) -> int:
        return self.block.state.clock

    # -- IRQ flags --------------------------------------------------------- #
    @property
    def irq_flags(self) -> int:
        return self.block.state.irq_flags

    def set_irq_flag(self, flag: int, on: bool):
        """Set or clear one of the eight flags, as the host can."""
        (self.block.set_irq_flags if on else self.block.clear_irq_flags)(1 << flag)

    # -- all state machines at once ---------------------------------------- #
    def start_all(self):
        """Start those that are stopped, and all of the clock dividers anew, so that they run in step
        with each other from the cycle after the next. Like pio_enable_sm_mask_in_sync()."""
        self.block.start()
        self.block.restart_clock_dividers()
        self.halted = None

    def stop_all(self):
        """Like pio_set_sm_mask_enabled() with false."""
        self.block.stop()
        self.halted = None

    def restart_all(self):
        """Like pio_restart_sm_mask(), see Machine.restart()."""
        self.block.restart()
        self.halted = None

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
        if not all(m.program for m in self.machines):
            self.halted = "There is no program to run"
            return False
        now = Snapshot(
            self.block.state, tuple(m.tx_pos for m in self.machines), tuple(m.config for m in self.machines)
        )
        for m in self.machines:
            m._feed()
        try:
            cycle = self.block.step()
        except EmulationError:
            self._restore(now)
            for m in self.machines:
                pc, p = m.state.program_counter, m.program
                if pc not in self.memory and m.reaches((pc,)):
                    who = f"SM{m.number}: " if len(self.machines) > 1 else ""
                    self.halted = f"{who}PC {pc} is outside the program ({p.offset}..{p.offset + len(p) - 1})"
                    break
            return False
        self.history.append(now)
        for m in self.machines:
            m._record(cycle)
        self._apply_inputs()
        self._trim()
        return True

    def _restore(self, snapshot: Snapshot):
        self.block.state = snapshot.block
        for m, tx_pos, config in zip(self.machines, snapshot.tx_pos, snapshot.configs):
            m.tx_pos = tx_pos
            if config is not m.config:
                m.config = replace(config, **{k: getattr(m.config, k) for k in STARTUP_SETTINGS})
        self._update_sync_bypass()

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

    def step_instruction(self, limit: int = 20_000) -> bool:
        """Finish what is in progress, then execute the next instruction including its delay, and the
        rest of its last period if there is a clock divider. False if that takes over ``limit`` cycles."""
        m, end = self.sm, self.clock + limit
        if not m.enabled or m.control.direct_opcode is not None:
            self.step()
            return True

        def finish() -> bool:
            while m.delay_left or m.clocked_in:
                if self.clock >= end:
                    return False
                if not self.step():
                    break
            return True

        return finish() and (not self.step() or finish())

    def run_cycles(self, n: int, breakpoints=frozenset()) -> str:
        """Run until ``n`` more cycles elapse, a breakpoint or a halt.
        Returns the reason: 'done' | 'breakpoint' | 'halted'."""
        target = self.clock + n
        first = True
        while self.clock < target:
            if breakpoints and not first and any(m.reaches(breakpoints) for m in self.machines):
                return "breakpoint"
            first = False
            if not self.step():
                return "halted"
        return "done"

    # -- export -------------------------------------------------------------- #
    def to_vcd(self, pins: Optional[List[int]] = None) -> str:
        """The levels of the pins, the IRQ flags, and the PC of each state machine as in the trace."""
        pins = pins if pins is not None else list(range(32))
        ids = {p: chr(33 + i) for i, p in enumerate(pins)}
        vectors = [("IRQ", 8, chr(70), self.sm.trace, "irq")]
        vectors += [(f"SM{m.number}_PC", 5, chr(71 + m.number), m.trace, "pc") for m in self.machines]
        lines = [
            "$timescale 1 ns $end",
            "$scope module pio $end",
            *[f"$var wire 1 {ids[p]} GPIO{p} $end" for p in pins],
            *[f"$var wire {width} {id_} {name} $end" for name, width, id_, _, _ in vectors],
            "$upscope $end",
            "$enddefinitions $end",
        ]
        last: Dict[int, Optional[int]] = {p: None for p in pins}
        shown: Dict[str, Optional[int]] = {id_: None for _, _, id_, _, _ in vectors}
        for i, t in enumerate(self.sm.trace):  # all traces have the same cycles
            changes = []
            for p in pins:
                bit = (t.pins >> p) & 1
                if last[p] != bit:
                    last[p] = bit
                    changes.append(f"{bit}{ids[p]}")
            for _, _, id_, trace, field_ in vectors:
                value = getattr(trace[i], field_)
                if shown[id_] != value:
                    shown[id_] = value
                    changes.append(f"b{value:b} {id_}")
            if changes:
                lines.append(f"#{t.clock}")
                lines.extend(changes)
        lines.append(f"#{self.clock}")
        return "\n".join(lines) + "\n"

    def to_csv(self) -> str:
        """The traces: for each clock cycle, a line for each state machine."""
        lines = ["clock,cycles,sm,pc,instruction,x,y,gpio,stalled,irq,idle"]
        for entries in zip(*(m.trace for m in self.machines)):
            for m, e in zip(self.machines, entries):
                text = m.entry_text(e).replace('"', "'")
                lines.append(
                    f'{e.clock},{e.cycles},{m.number},{e.pc},"{text}",{e.x},{e.y},0x{e.pins:08X},{int(e.stalled)},'
                    f"0x{e.irq:02X},{e.idle}"
                )
        return "\n".join(lines) + "\n"
