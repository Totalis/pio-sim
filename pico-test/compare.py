"""Compare the emulator with a real Pico (RP2040) that runs MicroPython.

    python compare.py                 slow and full-speed tests on the Pico that is plugged in
    python compare.py --dry-run       the same without a Pico, to check that this test works
    python compare.py --seed 123 --count 1 --mode slow --verbose      look at one program

Random programs run on the Pico and in the simulator (pio_sim, which uses pioemu).
  slow   the program counter, pins, directions, IRQ flags and FIFO levels are compared after every cycle
  wide   like slow, with outputs mapped to any pins, wrapping past GPIO31; no pins are read
  multi  like slow, with two to four state machines that share the pins, the IRQ flags and up to two programs
  inside like wide, but every pin stays an input: safe when something is connected
  fast   at full speed, including the input delay: what a second state machine sees on the pins
At the end, X, Y, the shift registers, their counters and the FIFOs are compared.
Nothing may be connected to the pins of the Pico, because the programs drive them.
"""
import argparse
import random
import struct
import sys
import time
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent))

from pio_sim.engine import MachineSetup, Session, SMConfig  # noqa: E402
from pio_sim.pioasm import Instruction, Program, SideSet, disassemble, place_programs  # noqa: E402

M = 0xFFFFFFFF
CHIP_PINS = 0x3FFFFFFF  # the RP2040 has no GPIO30 and 31
USABLE = 0x1C7FFFFF
PERIOD = 40  # us per cycle in the slow tests
KINDS = ("jmp", "wait", "in", "out", "push/pull", "mov", "irq", "set")
FIELDS = ("PC", "TX/RX levels", "output values", "directions", "pins", "IRQ flags", "popped word")


@dataclass
class Case:
    seed: int
    mode: str
    program: Program = None
    config: SMConfig = None
    session: Session = None  # of several state machines
    call: str = ""  # what to run on the Pico
    rows: list = field(default_factory=list)  # what the emulator expects
    masks: tuple = ()
    final: list = None
    running: list = field(default_factory=list)  # the instruction that each cycle belongs to


# -- random programs ------------------------------------------------------------------------ #
def random_op(r, length, reads_pins, stim, dirs=True, execs=True, forward_from=None, more=False):
    """One instruction without its delay and side-set bits."""
    target = r.randrange(length) if forward_from is None else r.randrange(forward_from + 1, length)
    bits = r.choice([0, 1, 1, 2, 3, 5, 8, 16, r.randrange(32)])
    sources = ([0, 0] if reads_pins else []) + [1, 2, 3, 6, 7]
    conditions = [0, 1, 2, 3, 4, 5, 7] + ([6, 6] if reads_pins else [])
    outs = [0, 0, 1, 2, 3, 6] + [4] * dirs + [7, 7] * execs + ([5] if forward_from is None else [])
    movs = [0, 1, 2, 6, 7] + [4] * execs
    movs_from = sources + [5] * more  # STATUS
    choices = [
        lambda: r.choice(conditions) << 5 | target,
        lambda: 0x4000 | r.choice(sources) << 5 | bits,
        lambda: 0x4000 | r.choice(sources) << 5 | bits,
        lambda: 0x6000 | r.choice(outs) << 5 | bits,
        lambda: 0x6000 | r.choice(outs) << 5 | bits,
        lambda: 0x8000 | r.randrange(4) << 5,
        lambda: 0x8080 | r.randrange(4) << 5,
        lambda: 0xA000 | r.choice(movs) << 5 | r.randrange(3) << 3 | r.choice(movs_from),
        lambda: 0xE000 | r.choice([0, 0, 1, 2] + [4] * dirs) << 5 | r.randrange(32),
    ]
    if more:
        flag = r.randrange(2) << 4 | r.randrange(8)
        choices.append(lambda: 0xC000 | r.choice([0, 0, 1, 2, 2]) << 5 | flag)
        choices.append(lambda: 0x2040 | r.randrange(2) << 7 | flag)
    if reads_pins:
        pin = r.choice(stim) if stim and r.random() < 0.8 else r.randrange(23)
        choices.append(lambda: 0x2000 | r.randrange(2) << 7 | r.randrange(2) << 5 | pin)
    return r.choice(choices)()


def build_program(r, ops, side_set, wrap_target, wrap_top):
    ins = [Instruction(i, op, i + 1, disassemble(op, side_set)) for i, op in enumerate(ops)]
    return Program(instructions=ins, wrap_target=wrap_target, wrap_top=wrap_top, side_set=side_set)


def decorate(r, op, side_set):
    """Add a random delay and side-set."""
    delay = r.choice([0, 0, 0, 1, 2, 3, r.randrange(32)]) & ((1 << side_set.delay_bits) - 1)
    side = r.randrange(1 << side_set.field_bits)
    return op | (side << side_set.delay_bits | delay) << 8


def random_side_set(r):
    if r.random() < 0.4:
        return SideSet()
    opt = r.random() < 0.4
    return SideSet(r.randint(1, 4 if opt else 5) if r.random() < 0.3 else r.randint(1, 2), opt, r.random() < 0.15)


def random_word(r, op):
    return r.choice([r.getrandbits(32), r.randrange(4), op() | op() << 16])


def registers(c, side_set, wrap_target, wrap_top):
    """(EXECCTRL, SHIFTCTRL, PINCTRL, INPUT_SYNC_BYPASS) for a configuration."""
    return (
        side_set.optional << 30 | side_set.pindirs << 29 | c.jmp_pin << 24 | c.out_en_sel << 19 | c.inline_out_en << 18
        | c.out_sticky << 17 | wrap_top << 12 | wrap_target << 7 | c.status_sel << 4 | c.status_n,
        (c.fifo_join == "rx") << 31 | (c.fifo_join == "tx") << 30 | (c.pull_threshold & 31) << 25 | (c.push_threshold & 31) << 20 | c.shift_osr_right << 19
        | c.shift_isr_right << 18 | c.autopull << 17 | c.autopush << 16,
        side_set.field_bits << 29 | c.set_count << 26 | c.out_count << 20 | c.in_base << 15
        | c.sideset_base << 10 | c.set_base << 5 | c.out_base,
        c.sync_bypass,
    )


def final_state(m):
    st = m.state
    isr, osr = st.input_shift_register, st.output_shift_register
    rx, tx = list(st.receive_fifo), list(st.transmit_fifo)
    return [st.x_register, st.y_register, isr.contents, isr.counter, osr.contents, osr.counter, len(rx)] + rx + tx


def start_session(program, config, dirs, tx):
    s = Session(program, config)
    s.sm.auto_drain = s.sm.auto_feed = False
    s.block.state = replace(s.block.state, pin_directions=dirs, pin_history=())
    for v in tx:
        s.sm.push_tx(v)
    return s


def settle(s):
    """Let the program see the pins as they are now. In the slow tests, a cycle takes far longer than the input delay."""
    s.block.state = replace(s.block.state, pin_history=())


def slow_step(s):
    """A cycle of the state machine, with one before and after it that the clock divider skips. The changes from
    outside come long before, which matters to IRQ WAIT, and the state is noted long after, which matters to OUT_STICKY."""
    return s.step() and s.step() and s.step()


def common_config(r, op, low, high, any_pins):
    """Random settings whose outputs stay on the pins low..high, unless they may be on any."""
    def span(most):
        if any_pins:
            return r.randrange(32), r.randint(0, most)
        count = r.randint(0, min(most, high - low + 1))
        return r.randint(low, high + 1 - count) % 32, count

    out, sets = span(32), span(5)
    threshold = [1, 2, 4, 8, 16, 24, 31, 32, 32]
    return SMConfig(
        in_base=r.choice([0, low, r.randrange(32)]), out_base=out[0], out_count=out[1], set_base=sets[0], set_count=sets[1],
        shift_isr_right=r.random() < 0.5, shift_osr_right=r.random() < 0.5,
        autopush=r.random() < 0.5, push_threshold=r.choice(threshold),
        autopull=r.random() < 0.5, pull_threshold=r.choice(threshold),
        outputs_init=False, init_x=random_word(r, op), init_y=random_word(r, op), init_isr=random_word(r, op),
        init_osr=random_word(r, op) if r.random() < 0.6 else 0,
    )


def slow_case(seed, mode, cycles=48):
    """One of three programs is limited to what the first versions of this test had."""
    r = random.Random(f"{mode} {seed}")
    more = seed % 3 > 0
    case = Case(seed, mode)
    wide, drives = mode != "slow", mode != "inside"
    length = r.randint(2, 12)
    first = r.choice([0, 15]) if not wide else 0  # the outside signals are on 8 pins at one end
    stim = [] if wide else list(range(first, first + 8))
    low, high = (8, 22) if first == 0 else (0, 14)

    def op():
        return random_op(r, length, not wide, stim, dirs=drives, execs=not wide, more=more)

    side_set = random_side_set(r)
    side_set.pindirs &= drives
    ops = [decorate(r, op(), side_set) for _ in range(length)]
    wrap_top = r.randrange(1, length)
    wrap_target = r.randrange(wrap_top + 1)
    config = common_config(r, op, low, high, wide)
    config.clock_divider = 3
    if more:
        config.fifo_join = r.choice(["none", "none", "tx", "rx"])
        config.status_sel, config.status_n = r.randrange(2), r.randrange(10)
        config.out_sticky, config.inline_out_en = r.random() < 0.3, r.random() < 0.3
        config.out_en_sel = r.choice([0, 1, 2, r.randrange(32)])
    if side_set.count:
        config.sideset_base = r.randrange(32) if wide else r.randint(low, high + 1 - side_set.count)
    config.jmp_pin = r.choice(stim or [0])
    dirs = r.choice([M, M, r.getrandbits(32)]) & (CHIP_PINS if wide else ((1 << (high + 1)) - (1 << low)))
    dirs *= drives
    tx = [random_word(r, op) for _ in range(r.randint(0, 4))]
    case.program, case.config = build_program(r, ops, side_set, wrap_target, wrap_top), config
    s = start_session(case.program, config, dirs, tx)
    s.block.restart_clock_dividers()  # skip the first cycle
    stim_mask = sum(1 << n for n in stim)

    inputs, acts, level = [], [], 0
    rows, popped = [], 0

    def row():
        st, latch = s.sm.state, s.block.state.output_values
        levels = len(st.transmit_fifo) | len(st.receive_fifo) << 4
        pins = latch & st.pin_directions & USABLE & ~stim_mask
        return [st.program_counter, levels, latch & CHIP_PINS, st.pin_directions & CHIP_PINS, pins, s.irq_flags]

    for i in range(cycles):
        if s.sm.exec_opcode is not None and disassemble(s.sm.exec_opcode, side_set).startswith(".word"):
            rows.append(row() + [0])  # reserved
            break
        here = row()
        for n in stim:
            if r.random() < 0.3:
                level ^= 1 << n
            s.set_input(n, level >> n & 1)
        act = [0, 0]
        popped = 0
        if s.sm.state.receive_fifo and r.random() < 0.15:
            popped = s.sm.pop_rx()
            act[0] |= 2
        if len(s.sm.state.transmit_fifo) < s.sm.tx_depth and r.random() < 0.15:
            act = [act[0] | 1, random_word(r, op)]
            s.sm.push_tx(act[1])
        if more and r.random() < 0.2:
            flags = r.getrandbits(8) & r.getrandbits(8)
            on = r.random() < 0.4
            act[0] |= flags << (16 if on else 8)
            for n in range(8):
                if flags >> n & 1:
                    s.set_irq_flag(n, on)
        ins = s.sm.active_instruction()
        settle(s)
        if not slow_step(s):
            rows.append(here + [0])  # without what was about to be done in this cycle
            break
        rows.append(here + [popped])
        inputs.append(level)
        acts += act
        case.running.append(ins)
    else:
        rows.append(row() + [0])
    case.rows = rows
    case.masks = (31, 255, CHIP_PINS, CHIP_PINS, 0 if wide else USABLE & ~stim_mask, 255, M)
    final = not s.sm.delay_left and s.sm.exec_opcode is None and len(inputs) == cycles
    # Reading the registers needs both FIFOs, and an IRQ WAIT that has yet to end would hold it up
    final = final and config.fifo_join == "none" and s.sm.state.irq_wait_opcode is None
    case.final = final_state(s.sm) if final else None
    c = config
    regs = (c.init_x, c.init_y, c.init_isr, c.init_osr or None)
    padded = ops + [0xA042] * (32 - length)
    case.call = (
        f"slow({padded},{regs},{dirs},{c.start_pc},{stim_mask},{registers(c, side_set, wrap_target, wrap_top)},"
        f"{tx},{inputs},{acts},{final},FIRST,{PERIOD})"
    )
    return case if inputs else None


def multi_case(seed, cycles=48):
    r = random.Random(f"multi {seed}")
    case = Case(seed, "multi")
    first = r.choice([0, 15])
    stim = list(range(first, first + 8))
    low, high = (8, 22) if first == 0 else (0, 14)
    programs = []
    for i in range(r.choice([1, 2, 2])):
        length = r.randint(2, 10)

        def op():
            return random_op(r, length, True, stim, more=True)

        side_set = random_side_set(r)
        ops = [decorate(r, op(), side_set) for _ in range(length)]
        wrap_top = r.randrange(1, length)
        programs.append(build_program(r, ops, side_set, r.randrange(wrap_top + 1), wrap_top))
        programs[-1].name = "ab"[i]
    programs = place_programs(programs)
    setups, runs, bypass = {}, {}, r.choice([0, 0, r.getrandbits(23)])
    for n in range(r.randint(2, 4)):
        runs[n] = programs[n] if n < len(programs) else r.choice(programs)
        c = common_config(r, op, low, high, False)
        if runs[n].side_set.count:
            c.sideset_base = r.randint(low, high + 1 - runs[n].side_set.count)
        c.jmp_pin, c.sync_bypass = r.choice(stim + [low]), bypass
        c.clock_divider = r.choice([3, 3, 6]) if n else 3
        c.fifo_join = r.choice(["none", "none", "none", "tx", "rx"])
        c.status_sel, c.status_n = r.randrange(2), r.randrange(10)
        c.out_sticky, c.inline_out_en, c.out_en_sel = r.random() < 0.2, r.random() < 0.2, r.randrange(3)
        setups[n] = MachineSetup(c, [], runs[n].name)
    dirs = r.choice([M, r.getrandbits(32)]) & ((1 << (high + 1)) - (1 << low))
    s = case.session = Session(programs[0])
    s.load(setups, runs)
    contents = [s.memory[a].opcode if a in s.memory else 0xA042 for a in range(32)]
    s.block.state = replace(s.block.state, pin_directions=dirs, pin_history=(), opcodes=tuple(contents))
    tx = []
    for m in s.machines:
        m.auto_drain = m.auto_feed = False
        tx.append([random_word(r, op) for _ in range(r.randint(0, m.tx_depth))])
        for v in tx[-1]:
            m.push_tx(v)
    s.block.restart_clock_dividers()
    stim_mask = sum(1 << n for n in stim)

    def row():
        st, latch = [m.state for m in s.machines], s.block.state.output_values
        pcs = sum(x.program_counter << 8 * n for n, x in enumerate(st))
        levels = sum((len(x.transmit_fifo) | len(x.receive_fifo) << 4) << 8 * n for n, x in enumerate(st))
        directions = st[0].pin_directions
        return [pcs, levels, latch & CHIP_PINS, directions & CHIP_PINS, latch & directions & USABLE & ~stim_mask, s.irq_flags]

    controlled = r.random() < 0.5  # stop, start and restart them on the way
    inputs, acts, level = [], [], 0
    for i in range(cycles):
        supplied = [m.exec_opcode for m in s.machines if m.exec_opcode is not None]
        if any(disassemble(o).startswith(".word") for o in supplied):
            break  # reserved
        here = row()
        for n in stim:
            if r.random() < 0.3:
                level ^= 1 << n
            s.set_input(n, level >> n & 1)
        m = r.choice(s.machines)
        act, popped = [m.number << 2, 0], 0
        if m.state.receive_fifo and r.random() < 0.4:
            popped = m.pop_rx()
            act[0] |= 2
        if len(m.state.transmit_fifo) < m.tx_depth and r.random() < 0.4:
            act = [act[0] | 1, random_word(r, op)]
            m.push_tx(act[1])
        if r.random() < 0.15:
            flags, on = r.getrandbits(8) & r.getrandbits(8), r.random() < 0.4
            act[0] |= flags << (16 if on else 8)
            for n in range(8):
                if flags >> n & 1:
                    s.set_irq_flag(n, on)
        if controlled and i and r.random() < 0.05:
            s.start_all()
            act[0] |= 32
        elif controlled and i and r.random() < 0.15:
            enabled = restarted = 0
            for x in s.machines:
                x.set_running(r.random() < 0.7)
                enabled |= x.enabled << x.number
                if r.random() < 0.25:
                    x.restart()
                    restarted |= 1 << x.number
            act[0] |= 16 | (enabled | restarted << 4) << 24
        ins = m.active_instruction()
        settle(s)
        if not slow_step(s):
            raise RuntimeError(f"seed {seed}: {s.halted}")
        case.rows.append(here + [popped])
        inputs.append(level)
        acts += act
        case.running.append(ins)
    case.rows.append(row() + [0])
    case.masks = (0x1F1F1F1F, M, CHIP_PINS, CHIP_PINS, USABLE & ~stim_mask, 255, M)
    case.final, given = [], []
    for m, words in zip(s.machines, tx):
        c, st = m.config, m.state
        final = len(inputs) == cycles and not m.delay_left and st.exec_opcode is None and st.irq_wait_opcode is None and c.fifo_join == "none"
        case.final += final_state(m) if final else []
        regs = (c.init_x, c.init_y, c.init_isr, c.init_osr or None)
        p = m.program
        ctrls = registers(c, p.side_set, p.wrap_target, p.wrap_top)[:3]
        given.append((regs, p.offset, *ctrls, words, int(c.clock_divider) // 3, final))
    case.final = case.final or None
    case.call = f"multi({contents},{dirs},{stim_mask},{bypass},{given},{inputs},{acts},FIRST,{PERIOD})"
    return case if inputs else None


def fast_case(seed, mhz, samples=64):
    """A program without loops, whose last instruction jumps to itself."""
    r = random.Random(f"fast {seed}")
    case = Case(seed, "fast")
    length = r.randint(4, 24)
    stim_base = r.choice([0, 8])
    stim = list(range(stim_base, stim_base + 8))
    low, high = (8, 15) if stim_base == 0 else (0, 7)
    side_set = random_side_set(r)
    side_set.pindirs = False
    here = [0]

    def op():
        return random_op(r, length, True, stim, dirs=False, execs=False, forward_from=here[0])

    ops = []
    for here[0] in range(length - 1):
        ops.append(decorate(r, op(), side_set))
    ops.append(length - 1 | r.randrange(1 << side_set.field_bits) << 8 + side_set.delay_bits)
    here[0] = 0
    config = common_config(r, op, low, high, False)
    if side_set.count:
        config.sideset_base = r.randint(low, high + 1 - side_set.count)
    config.jmp_pin = r.choice(stim + [low])
    config.sync_bypass = r.choice([0, 0, 0xFFFF, r.getrandbits(16)])
    dirs = (1 << (high + 1)) - (1 << low)
    tx = [random_word(r, op) for _ in range(r.randint(0, 4))]
    case.program, case.config = build_program(r, ops, side_set, 0, length - 1), config
    s = start_session(case.program, config, dirs, tx)

    levels, level = [], 0
    for i in range(samples + 16):
        if i < samples - 24:
            level ^= sum(1 << n for n in range(8) if r.random() < 0.3)
        levels.append(level)
    seen, states = [], []
    for t in range(samples):
        # What state machine 1 writes in one cycle is on the pins in the next, where it is the same
        # as a signal from outside.
        now = levels[t - 1] if t >= 1 else 0
        for n in range(8):
            s.set_input(stim_base + n, now >> n & 1)
        seen.append(s.sm.visible_pins(0) & 0xFFFF)
        case.running.append(s.sm.active_instruction())
        if not s.step():
            return None
        states.append(final_state(s.sm) + [s.sm.state.program_counter])
    if any(x != states[-1] for x in states[-10:]) or not all(t.stalled or t.pc == length - 1 for t in s.sm.trace[-10:]):
        return None  # not finished: neither stalled for good nor at the last instruction
    case.rows, case.final = [[v] for v in seen], final_state(s.sm)
    case.masks = (0xFFFF,)
    c = config
    regs = (c.init_x, c.init_y, c.init_isr, c.init_osr or None)
    packed = [sum(v << 8 * k for k, v in enumerate(levels[i:i + 4])) for i in range(0, len(levels), 4)]
    padded = ops + [0xA042] * (30 - length)
    case.call = (
        f"fast({padded},{regs},{dirs},0,{stim_base},{registers(c, side_set, 0, length - 1)},"
        f"{tx},{packed},{samples},{mhz})"
    )
    return case


# -- running and comparing -------------------------------------------------------------------- #
class Pico:
    def __init__(self, port):
        try:
            from mpremote.transport_serial import SerialTransport
            from serial.tools import list_ports
        except ImportError:
            sys.exit("This needs mpremote to talk to the Pico: pip install mpremote")

        if port is None:
            ports = [p.device for p in list_ports.comports() if p.vid == 0x2E8A]
            if len(ports) != 1:
                sys.exit(f"Found {len(ports)} boards with MicroPython{': ' + ', '.join(ports) if ports else ''}. "
                         "Plug one in, or choose with --port COMn.")
            port = ports[0]
        try:
            self.link = SerialTransport(port)
        except Exception as e:
            sys.exit(f"Cannot open {port}: {e}\nIs another program, such as Thonny, using it?")
        self.link.enter_raw_repl()
        machine = self.run("import os; print(os.uname().machine)").strip()
        print(f"{port}: {machine}, MicroPython {self.run('print(os.uname().release)').strip()}")
        if "RP2040" not in machine:
            self.close()
            sys.exit("This test is for the RP2040. A Pico 2 has different registers.")
        self.run((HERE / "pico_side.py").read_text(encoding="utf-8"))

    def run(self, code):
        out, err = self.link.exec_raw(code, timeout=20)
        if err:
            raise RuntimeError(f"The Pico reported:\n{err.decode()}\nwhile running {code[:300]}")
        return out.decode()

    def close(self):
        self.link.exit_raw_repl()
        self.link.close()


def calibrate(pico):
    """When to look at the state after the first cycle, in us after starting: halfway to the next."""
    times = eval(pico.run(f"print(ticks({PERIOD}))"))
    gaps = {b - a for a, b in zip(times, times[1:])}
    print(f"First cycle after {times[0]} us, then every {min(gaps)}-{max(gaps)} us (expected {PERIOD})")
    if min(gaps) < PERIOD - 2 or max(gaps) > PERIOD + 2:
        sys.exit("The clock is not as expected, so the slow tests cannot be trusted.")
    return times[0] + PERIOD // 2


def unpack(case, line):
    rows, final = line.split()
    values = struct.unpack(f"<{len(rows) // 8}I", bytes.fromhex(rows))
    if case.mode == "fast":
        rows = [[v >> k & 0xFFFF] for v in values for k in (0, 16)]
    else:
        rows = [list(values[i:i + 7]) for i in range(0, len(values), 7)]
    return rows, None if final == "-" else [int(v, 16) for v in final.split(",")]


def differences(case, rows, final):
    """(cycle, what, emulator, Pico) for everything that differs in the first cycle that does."""
    if len(rows) != len(case.rows):
        return [(0, "number of cycles", len(case.rows), len(rows))]
    for t, (mine, theirs) in enumerate(zip(case.rows, rows)):
        names = FIELDS if case.mode != "fast" else ("GPIO15-0 as seen",)
        bad = [(t, n, a, b & m) for n, a, b, m in zip(names, mine, theirs, case.masks) if a & m != b & m]
        if bad:
            return bad
    if case.final is None or case.final == final:
        return []
    if case.session:
        return [("end", "registers or FIFO contents", 0, 0)]
    n = case.final[6]
    names = ["X", "Y", "ISR", "ISR count", "OSR", "OSR count", "RX words"] + ["RX word"] * n + ["TX word"] * 8
    bad = [("end", name, a, b) for name, a, b in zip(names, case.final, final) if a != b]
    return bad or [("end", "FIFO contents", len(case.final), len(final))]


def describe(case, bad):
    print(f"\n--- {case.mode} --seed {case.seed}: differs at cycle {bad[0][0]}")
    if case.session:
        for m in case.session.machines:
            print(f"    SM{m.number}:", end="")
            describe_program(m.program, m.config)
    else:
        describe_program(case.program, case.config)
        if bad[0][0] != "end":
            t = bad[0][0]
            for k in range(max(0, t - 4), t):
                print(f"    cycle {k}: {case.running[k].text}   (instruction {case.running[k].addr})")
    for _, name, mine, theirs in bad:
        print(f"    {name}: emulator {mine:#x}, Pico {theirs:#x}")


def describe_program(program, c):
    ss = program.side_set
    changed = [f"{k}={v:#x}" if isinstance(v, int) and v > 32 else f"{k}={v}" for k, v in c.to_dict().items()
               if v != getattr(SMConfig(), k) and k != "outputs_init"]
    print("   ", " ".join(changed))
    if ss.count:
        print(f"    .side_set {ss.count}{' opt' * ss.optional}{' pindirs' * ss.pindirs}")
    for i in program.instructions:
        mark = " <- .wrap" if i.addr == program.wrap_top else " <- .wrap_target" if i.addr == program.wrap_target else ""
        print(f"    {i.addr:2}  {i.text}{mark}")


def cause(case, bad):
    """A label to count differences by: what differs and the instruction that ran just before."""
    t = bad[0][0]
    what = "+".join(sorted({b[1] for b in bad}))
    if case.session:
        return what
    if t == "end" or t == 0:
        return f"{what} at the {'end' if t else 'start'}"
    ins = case.running[t - 1]
    return f"{what} after {KINDS[ins.opcode >> 13]}"


def run_mode(pico, mode, seeds, args, first):
    build = {"slow": lambda n: slow_case(n, "slow"), "wide": lambda n: slow_case(n, "wide"),
             "inside": lambda n: slow_case(n, "inside"), "multi": multi_case, "fast": lambda n: fast_case(n, args.mhz)}[mode]
    cases = [c for c in map(build, seeds) if c]
    causes, cycles, ends, shown = Counter(), 0, 0, 0
    for i in range(0, len(cases), 20):
        batch = cases[i:i + 20]
        lines = pico.run("\n".join(c.call.replace("FIRST", str(first)) for c in batch)).split("\n")
        for case, line in zip(batch, (x for x in lines if x.strip())):
            rows, final = unpack(case, line)
            bad = differences(case, rows, final)
            cycles += len(case.rows)
            ends += case.final is not None
            if bad:
                causes[cause(case, bad)] += 1
            if (bad and shown < args.show) or args.verbose:
                shown += 1
                describe(case, bad or [("end", "nothing differs", 0, 0)])
    wrong = sum(causes.values())
    print(f"{mode}: {len(cases)} programs, {cycles} cycles, {ends} end states: {wrong} programs differ")
    for what, n in causes.most_common(12):
        print(f"    {n:5}  {what}")
    return wrong


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mode", choices=["slow", "wide", "multi", "inside", "fast", "all"], default="all")
    p.add_argument("--seed", type=int, default=0, help="number of the first program")
    p.add_argument("--count", type=int, default=400, help="how many programs per mode")
    p.add_argument("--mhz", type=int, default=48, help="system clock of the full-speed test")
    p.add_argument("--port", help="serial port, if more than one board is plugged in")
    p.add_argument("--show", type=int, default=3, help="how many differing programs to print per mode")
    p.add_argument("--verbose", action="store_true", help="print every program")
    p.add_argument("--dry-run", action="store_true", help="use a stand-in instead of a Pico")
    p.add_argument("--first-tick", type=float, default=1.0, help=argparse.SUPPRESS)  # of the stand-in
    args = p.parse_args()
    if args.dry_run:
        from fake_pico import FakePico

        print("Dry run: this uses a stand-in, not a real Pico")
        pico = FakePico((HERE / "pico_side.py").read_text(encoding="utf-8"), args.first_tick)
    else:
        pico = Pico(args.port)
    began = time.time()
    try:
        modes = ["slow", "wide", "multi", "fast"] if args.mode == "all" else [args.mode]
        held = eval(pico.run("print(connected())"))
        if held and modes != ["inside"]:
            sys.exit("Something is connected to GPIO " + ", ".join(map(str, held)) + ". Unplug the Pico and remove it, "
                     "because this test drives the pins. Or use --mode inside, which does not.")
        first = calibrate(pico) if set(modes) != {"fast"} else 0
        wrong = sum(run_mode(pico, m, range(args.seed, args.seed + args.count), args, first) for m in modes)
        pico.run("idle()")
    finally:
        pico.close()
    print(f"{time.time() - began:.0f} s")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
