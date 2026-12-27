"""A stand-in for the Pico, so that pico_side.py can be tried without one (compare.py --dry-run).

It models the PIO0 registers that pico_side.py uses, without using pioemu: from the RP2040 datasheet,
and from what compare.py found where a real one differs from that ("measured" below).
It shows that the test works, not that the emulator is right: only a real Pico can."""
import contextlib
import io
import sys
import types
from collections import deque

M = 0xFFFFFFFF
PIO, SIO, TIMER = 0x50200000, 0xD0000000, 0x40054028


def rotl(v, n):
    n %= 32
    return ((v << n) | (v >> (32 - n))) & M if n else v & M


class StateMachine:
    def __init__(self, hw, n):
        self.hw, self.n = hw, n
        self.clkdiv, self.execctrl, self.shiftctrl, self.pinctrl = 1 << 16, 31 << 12, 3 << 18, 5 << 26
        self.pc = self.x = self.y = self.isr = self.isrc = self.osr = self.delay = 0
        self.osrc, self.latch, self.every = 32, None, 1
        self.waiting = self.sticky = None  # flag of an IRQ WAIT; latest write to the pins
        self.delay_after, self.fresh = 0, False
        self.tx, self.rx = deque(), deque()

    push_at = property(lambda s: (s.shiftctrl >> 20 & 31) or 32)
    pull_at = property(lambda s: (s.shiftctrl >> 25 & 31) or 32)
    autopush = property(lambda s: s.shiftctrl >> 16 & 1)
    autopull = property(lambda s: s.shiftctrl >> 17 & 1)
    joined = property(lambda s: s.shiftctrl >> 30)
    tx_size = property(lambda s: (4, 8, 0, 0)[s.joined])
    rx_size = property(lambda s: (4, 0, 8, 0)[s.joined])

    def field(self, at, bits):
        return self.pinctrl >> at & ((1 << bits) - 1)

    def write(self, value, base, count, to_dirs):
        mask = rotl((1 << count) - 1, base)
        name = "oe" if to_dirs else "out"
        setattr(self.hw, name, getattr(self.hw, name) & ~mask | rotl(value & M, base) & mask)

    def write_pins(self, value, base, count, to_dirs, enable=True):
        """A write by OUT, MOV or SET, which OUT_STICKY repeats and INLINE_OUT_EN can hold back."""
        self.sticky = (value, base, count, to_dirs) if enable else None
        self.fresh = True

    def enabled_by(self, value):
        return not self.execctrl >> 18 & 1 or value >> (self.execctrl >> 19 & 31) & 1

    def finish_writes(self):
        if self.sticky and (self.fresh or self.execctrl >> 17 & 1):
            self.write(*self.sticky)
        self.fresh = False

    def restart(self):
        self.isr = self.isrc = self.delay = 0
        self.osrc = 32
        self.latch = self.waiting = self.sticky = None

    def refill(self):
        if self.autopull and self.osrc >= self.pull_at and self.tx:
            self.osr, self.osrc = self.tx.popleft(), 0

    def end_wait(self):
        """With a slow clock, an IRQ WAIT ends as soon as its flag is clear, also in between cycles (measured)."""
        if self.waiting is not None and not self.hw.irq >> self.waiting & 1:
            self.waiting = None
            self.delay = self.delay_after

    def tick(self):
        if self.waiting is not None:
            self.finish_writes()
            self.refill()
            return
        if self.delay:
            self.delay -= 1
            self.finish_writes()
            self.refill()
            return
        supplied, self.latch = self.latch, None
        self.run(self.hw.mem[self.pc] if supplied is None else supplied, supplied is not None)

    def run(self, op, supplied):
        ss = self.field(29, 3)
        f, bits = op >> 8 & 31, 5 - ss
        side, delay = f >> bits, f & ((1 << bits) - 1)
        opt = self.execctrl >> 30 & 1
        pc = self.pc
        self.jump = None
        done = self.body(op >> 13, op & 255)
        self.finish_writes()
        if ss and (not opt or side >> (ss - 1)):  # also while stalled, and over what OUT or SET wrote
            self.write(side, self.field(10, 5), ss - opt, self.execctrl >> 29 & 1)
        # Measured: no refill in the cycle of an OUT that goes past the threshold, only in the next
        if not (op >> 13 == 3 and done and self.osrc > self.pull_at):
            self.refill()
        if not done:
            if supplied:
                self.latch = op
            return
        if self.jump is not None:
            self.pc = self.jump & 31
        elif not supplied:
            self.pc = self.execctrl >> 7 & 31 if pc == self.execctrl >> 12 & 31 else (pc + 1) & 31
        self.delay = delay  # measured: also that of OUT EXEC and MOV EXEC
        if self.waiting is not None:
            self.delay, self.delay_after = 0, delay

    def shift_in(self, v, n):
        v &= (1 << n) - 1
        if self.shiftctrl >> 18 & 1:
            self.isr = (self.isr >> n | v << (32 - n)) & M
        else:
            self.isr = (self.isr << n | v) & M
        self.isrc = min(32, self.isrc + n)

    def body(self, major, low):
        a, b = low >> 5, low & 31
        # Measured: JMP PIN and WAIT GPIO see the pins a cycle sooner
        pins = self.hw.seen(3 if (major, a) == (0, 6) or (major, a & 3) == (1, 0) else 4)
        if major == 0:
            empty = self.osrc >= self.pull_at
            if [True, not self.x, self.x, not self.y, self.y, self.x != self.y,
                    pins >> (self.execctrl >> 24 & 31) & 1, not empty][a]:
                self.jump = b
            if a == 2:
                self.x = (self.x - 1) & M
            if a == 4:
                self.y = (self.y - 1) & M
        elif major == 1 and a & 3 == 2:
            met = self.hw.irq >> self.flag(b) & 1 == low >> 7
            if met and low >> 7:
                self.hw.irq_clear |= 1 << self.flag(b)
            return met
        elif major == 1:
            pin = b if a & 3 == 0 else (b + self.field(15, 5)) % 32
            return pins >> pin & 1 == low >> 7
        elif major == 2:
            n = b or 32
            if self.autopush and self.isrc + n >= self.push_at and len(self.rx) >= self.rx_size:
                return False
            self.shift_in(self.source(a, pins), n)
            if self.autopush and self.isrc >= self.push_at:
                self.rx.append(self.isr)
                self.isr = self.isrc = 0
        elif major == 3:
            n = b or 32
            if self.autopull and self.osrc >= self.pull_at:
                return False
            if self.shiftctrl >> 19 & 1:
                v, self.osr = self.osr & ((1 << n) - 1), self.osr >> n
            else:
                v, self.osr = self.osr >> (32 - n), self.osr << n & M
            self.osrc = min(32, self.osrc + n)
            if a in (0, 4):
                self.write_pins(v, self.field(0, 5), self.field(20, 6), a == 4, self.enabled_by(v))
            elif a == 6:
                self.isr, self.isrc = v, n
            else:
                self.store({1: "x", 2: "y", 3: "", 5: "pc", 7: "exec"}[a], v)
        elif major == 4 and low & 0x80:  # PULL
            if (low & 0x40 and self.osrc < self.pull_at) or (self.autopull and self.osrc == 0):
                return True
            if self.tx:
                self.osr, self.osrc = self.tx.popleft(), 0
            elif low & 0x20:
                return False
            else:
                self.osr, self.osrc = self.x, 0
        elif major == 4:
            if low & 0x40 and self.isrc < self.push_at:
                return True
            if len(self.rx) < self.rx_size:
                self.rx.append(self.isr)
            elif low & 0x20:
                return False
            self.isr = self.isrc = 0
        elif major == 5:
            v = self.source(low & 7, pins)
            v = [v, ~v & M, int(f"{v:032b}"[::-1], 2)][low >> 3 & 3]
            if a == 0:
                self.write_pins(v, self.field(0, 5), self.field(20, 6), False, self.enabled_by(v))
            elif a == 6:
                self.isr, self.isrc = v, 0
            elif a == 7:
                self.osr, self.osrc = v, 0
            else:
                self.store({1: "x", 2: "y", 4: "exec", 5: "pc"}[a], v)
        elif major == 6:
            if low & 0x40:
                self.hw.irq_clear |= 1 << self.flag(b)
            else:
                self.hw.irq_set |= 1 << self.flag(b)
                if low & 0x20:
                    self.waiting = self.flag(b)
        elif major == 7:
            if a in (0, 4):
                self.write_pins(b, self.field(5, 5), self.field(26, 3), a == 4)
            else:
                self.store({1: "x", 2: "y"}[a], b)
        else:
            raise NotImplementedError(f"instruction {major} {low:#x}")
        return True

    def flag(self, index):
        return index & 4 | (index + (self.n if index & 16 else 0)) & 3

    def source(self, a, pins):
        words = len(self.rx if self.execctrl >> 4 & 1 else self.tx)
        status = M if words < self.execctrl & 15 else 0
        return [rotl(pins, 32 - self.field(15, 5)), self.x, self.y, 0, None, status, self.isr, self.osr][a]

    def store(self, name, v):
        if name == "pc":
            self.jump = v
        elif name == "exec":
            self.latch = v & 0xFFFF
        elif name:
            setattr(self, name, v)


class Hardware:
    """The registers, as an object that is indexed by address like machine.mem32."""

    def __init__(self, first_tick=1.0):
        self.first_tick = first_tick  # when the first cycle happens after a restart, in cycles
        self.now = 0
        self.regs = {}
        self.dma = []
        self.reset()

    def reset(self):
        self.mem = [0] * 32
        self.out = self.oe = self.bypass = self.enabled = self.irq = 0
        self.irq_set = self.irq_clear = 0
        self.sms = [StateMachine(self, n) for n in range(4)]
        self.past = None
        self.period = 0  # of the fastest clock divider, 0 until it starts

    def pads(self, out, oe):
        level = 0
        for n in range(30):
            if not self.regs.get(0x4001C004 + 4 * n, 0) & 0x40:
                continue
            func = self.regs.get(0x40014004 + 8 * n)
            if func == 6 and oe >> n & 1:
                level |= out & 1 << n
            elif func == 5 and self.regs.get(SIO + 0x20, 0) >> n & 1:
                level |= self.regs.get(SIO + 0x10, 0) & 1 << n
        return level

    def seen(self, age):
        if self.past is None:  # a slow clock, or not running
            return self.pads(*self.before)
        late, early = self.past[max(0, len(self.past) - age)], self.past[max(0, len(self.past) + 2 - age)]
        return self.pads(*late) & ~self.bypass | self.pads(*early) & self.bypass

    def advance(self):
        while self.period and self.now >= self.next_tick:
            for sm in self.sms:  # the cycles that the clock divider skips do this too, and those stopped (measured)
                sm.finish_writes()
            self.before = self.out, self.oe  # what all of them see
            for sm in self.sms:
                if self.enabled >> sm.n & 1 and self.ticks % sm.every == 0:
                    sm.tick()
                else:
                    sm.finish_writes()
            self.irq = self.irq & ~self.irq_clear | self.irq_set  # setting a flag wins
            self.irq_set = self.irq_clear = 0
            for sm in self.sms:
                sm.finish_writes()
                sm.end_wait()
            self.ticks += 1
            self.next_tick += self.period

    def __getitem__(self, addr):
        if addr == TIMER:
            self.now += 1
        self.advance()
        if addr == TIMER:
            return int(self.now)
        o = addr - PIO
        if addr == 0x4000C008:
            return 1 << 10
        if addr == SIO + 4:
            return self.pads(self.out, self.oe)
        if o == 0x0C:
            return sum((len(s.tx) | len(s.rx) << 4) << 8 * s.n for s in self.sms)
        if 0x20 <= o < 0x30:
            rx = self.sms[(o - 0x20) // 4].rx
            return rx.popleft() if rx else 0
        if o == 0x30:
            return self.irq
        if o in (0x3C, 0x40):
            return (self.out if o == 0x3C else self.oe) & 0x3FFFFFFF
        if o in (0xD4, 0xEC, 0x104, 0x11C):
            self.now += 0.1  # reading takes time
            return self.sms[(o - 0xD4) // 24].pc
        return self.regs.get(addr, 0)

    def __setitem__(self, addr, v):
        v &= M
        self.advance()
        o = addr - PIO
        if addr == 0x4000E000:
            self.reset()
        elif 0x10 <= o < 0x20:
            sm = self.sms[(o - 0x10) // 4]
            if len(sm.tx) < sm.tx_size:
                sm.tx.append(v)
        elif o in (0x30, 0x34):
            self.irq = self.irq & ~v if o == 0x30 else self.irq | v & 255
            for sm in self.sms:
                sm.end_wait()
        elif o == 0x38:
            self.bypass = v
        elif 0x48 <= o < 0xC8:
            self.mem[(o - 0x48) // 4] = v
        elif 0xC8 <= o < 0x128:
            sm, reg = self.sms[(o - 0xC8) // 24], (o - 0xC8) % 24
            if reg == 16:
                self.before = self.out, self.oe
                sm.run(v & 0xFFFF, True)
                sm.delay = 0
            else:
                if reg == 8 and v >> 30 != sm.joined:
                    sm.tx.clear()
                    sm.rx.clear()
                setattr(sm, {0: "clkdiv", 4: "execctrl", 8: "shiftctrl", 20: "pinctrl"}[reg], v)
        elif o == 0:
            self.enabled = v & 15
            for sm in self.sms:
                if v >> 4 + sm.n & 1:
                    sm.restart()
            if self.enabled and self.dma:
                self.run_fast()
            elif self.enabled and v >> 8:
                dividers = [sm.clkdiv >> 16 for sm in self.sms if v >> sm.n & 1]
                self.period = min(dividers) / 125
                for sm in self.sms:
                    sm.every = (sm.clkdiv >> 16) // min(dividers)
                self.ticks = 0
                self.next_tick = self.now + self.first_tick * self.period
        else:
            self.regs[addr] = v

    def run_fast(self):
        self.past = [(self.out, self.oe)]
        while any(d.wanted() for d in self.dma if d.reads_fifo):
            before = self.past
            for d in self.dma:
                d.serve()
            for sm in self.sms[:3]:
                sm.tick()
            before.append((self.out, self.oe))
        self.past = None


class DMA:
    def __init__(self, hw):
        self.hw, self.reads_fifo = hw, False
        hw.dma.append(self)

    def pack_ctrl(self, **kw):
        return kw

    def config(self, read, write, count, ctrl, trigger):
        self.source, self.dest, self.left, self.at = read, write, count, 0
        self.reads_fifo = ctrl["inc_write"]
        self.serve()

    def wanted(self):
        return self.left > 0

    def serve(self):
        sm = self.hw.sms[2 if self.reads_fifo else 1]
        while self.left and (sm.rx if self.reads_fifo else len(sm.tx) < sm.tx_size):
            if self.reads_fifo:
                self.dest[self.at] = sm.rx.popleft()
            else:
                sm.tx.append(self.source[self.at])
            self.at += 1
            self.left -= 1

    def active(self, on=None):
        return self.left > 0

    def close(self):
        self.hw.dma.remove(self)


class Pointer:
    def __init__(self, hw, addr):
        self.hw, self.addr = hw, addr

    def __getitem__(self, i):
        return self.hw[self.addr + 4 * i]

    def __setitem__(self, i, v):
        self.hw[self.addr + 4 * i] = v


class FakePico:
    """Runs pico_side.py on the stand-in."""

    def __init__(self, source, first_tick=1.0):
        hw = Hardware(first_tick)
        clock = [125000000]

        def freq(f=None):
            clock[0] = f or clock[0]
            return clock[0]

        modules = {
            "machine": dict(mem32=hw, freq=freq, disable_irq=lambda: 0, enable_irq=lambda s: None),
            "micropython": dict(viper=lambda f: f),
            "rp2": dict(DMA=lambda: DMA(hw)),
            "time": dict(sleep_us=lambda n: None, ticks_ms=lambda: 0, ticks_diff=lambda a, b: 0),
        }
        self.names = {"ptr32": lambda addr: Pointer(hw, addr)}
        saved = {name: sys.modules.get(name) for name in modules}
        for name, contents in modules.items():
            sys.modules[name] = types.ModuleType(name)
            vars(sys.modules[name]).update(contents)
        try:
            exec(source, self.names)
            self.names["connected"] = lambda: []
        finally:
            for name, module in saved.items():
                if module is None:
                    del sys.modules[name]
                else:
                    sys.modules[name] = module

    def run(self, code):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            exec(code, self.names)
        return out.getvalue()

    def close(self):
        pass
