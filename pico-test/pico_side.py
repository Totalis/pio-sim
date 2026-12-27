# Runs on the Pico (MicroPython, RP2040), sent there by compare.py. It is kept in RAM: nothing is
# written to the Pico's flash. It uses the PIO0 registers directly, so that nothing is hidden.
import array, binascii, gc, machine, micropython, rp2, time
from machine import mem32

PIO, SIO, TIMER = 0x50200000, 0xD0000000, 0x40054028
CTRL, FLEVEL, TXF0, RXF0, BYPASS = PIO, PIO + 0x0C, PIO + 0x10, PIO + 0x20, PIO + 0x38
CLKDIV, EXECCTRL, SHIFTCTRL, ADDR, INSTR, PINCTRL = (PIO + a for a in (0xC8, 0xCC, 0xD0, 0xD4, 0xD8, 0xDC))
USABLE = 0x1C7FFFFF  # GPIO0-22 and 26-28: the others belong to the Pico board
SM = 0  # the state machine that the functions below deal with, see select()
NO_AUTO = 3 << 18  # shift right, no autopush or autopull, thresholds of 32
MHZ = 125


def select(n):
    """Use the registers of another state machine."""
    global SM, CLKDIV, EXECCTRL, SHIFTCTRL, ADDR, INSTR, PINCTRL
    SM = n
    CLKDIV, EXECCTRL, SHIFTCTRL, ADDR, INSTR, PINCTRL = (PIO + 24 * n + a for a in (0xC8, 0xCC, 0xD0, 0xD4, 0xD8, 0xDC))


def level():
    """(words in the TX FIFO, words in the RX FIFO)"""
    v = mem32[FLEVEL] >> 8 * SM
    return v & 15, v >> 4 & 15


def ex(op):
    mem32[INSTR] = op


def pop():
    return mem32[RXF0 + 4 * SM] & 0xFFFFFFFF


def push_out():  # the ISR, through the RX FIFO
    ex(0x8000)
    return pop()


def pull(v):
    mem32[TXF0 + 4 * SM] = v
    ex(0x80A0)


def prepare(ops, regs, dirs, stim_mask):
    """Reset PIO0, then load a program, X, Y, ISR, OSR and pin directions."""
    select(0)
    mem32[0x4000C000 + 0x2000] = 1 << 10
    mem32[0x4000C000 + 0x3000] = 1 << 10
    while not mem32[0x4000C008] & (1 << 10):
        pass
    mem32[SIO + 0x10] = 0
    mem32[SIO + 0x20] = stim_mask
    for n in range(30):
        pad, ctrl = 0x4001C004 + 4 * n, 0x40014004 + 8 * n
        if USABLE >> n & 1:
            mem32[pad] = 0x56  # input on, pulled down
            mem32[ctrl] = 5 if stim_mask >> n & 1 else 6  # SIO or PIO0
        else:
            mem32[pad] &= ~0x40  # reads as 0
    for i, op in enumerate(ops):
        mem32[PIO + 0x48 + 4 * i] = op
    mem32[CLKDIV] = 1 << 16
    mem32[EXECCTRL] = 31 << 12
    mem32[SHIFTCTRL] = NO_AUTO
    for base in range(0, 30, 5):
        mem32[PINCTRL] = 5 << 26 | base << 5
        ex(0xE080 | (dirs >> base & 31))
    set_registers(regs)


def set_registers(regs):
    mem32[CLKDIV] = 1 << 16
    mem32[EXECCTRL] = 31 << 12
    mem32[SHIFTCTRL] = NO_AUTO
    mem32[PINCTRL] = 0
    x, y, isr, osr = regs
    pull(x); ex(0xA027)
    pull(y); ex(0xA047)
    pull(isr); ex(0xA0C7)
    if osr is None:
        ex(0x6060)  # out null, 32: empty
    else:
        pull(osr)


def configure(start, execctrl, shiftctrl, pinctrl, bypass):
    # OUT_STICKY would repeat the latest write of prepare(). One that INLINE_OUT_EN holds back ends that.
    mem32[EXECCTRL] = 31 << 12 | 3 << 17
    ex(0xA003)  # mov pins, null
    mem32[SHIFTCTRL], mem32[EXECCTRL], mem32[BYPASS] = shiftctrl, execctrl, bypass
    ex(start)
    mem32[PINCTRL] = pinctrl


def finish():
    """[X, Y, ISR, ISR count, OSR, OSR count, number of RX words, RX words..., TX words...]"""
    mem32[CLKDIV] = 1 << 16
    mem32[CTRL] = 1 << 8 + SM  # restart the clock divider, which may be halfway a slow cycle
    time.sleep_us(100)
    mem32[PINCTRL] = 0
    mem32[EXECCTRL] = 31 << 12
    mem32[SHIFTCTRL] = NO_AUTO
    rx = [pop() for _ in range(level()[1])]
    osr_count = 32
    for t in range(1, 33):
        mem32[SHIFTCTRL] = NO_AUTO | (t & 31) << 25
        ex(0)
        ex(0x00E0 | 31)  # jmp !osre
        if mem32[ADDR] == 31:
            osr_count = t - 1
            break
    isr = None
    for t in range(32, 0, -1):
        mem32[SHIFTCTRL] = NO_AUTO | (t & 31) << 20
        ex(0x8040)  # push iffull noblock
        if level()[1]:
            isr, isr_count = pop(), t
            break
    if isr is None:
        isr, isr_count = push_out(), 0
    ex(0xA0C1); x = push_out()
    ex(0xA0C2); y = push_out()
    ex(0xA0C7); osr = push_out()
    tx = []
    for _ in range(level()[0]):
        ex(0x80A0); ex(0xA0C7)
        tx.append(push_out())
    return [x, y, isr, isr_count, osr, osr_count, len(rx)] + rx + tx


@micropython.viper
def _slow(buf: ptr32, inputs: ptr32, acts: ptr32, prm: ptr32):
    pio = ptr32(prm[0]); sio = ptr32(prm[1]); tim = ptr32(prm[2])
    n = prm[3]; first = prm[4]; period = prm[5]; ctrl = prm[6]
    t0 = 0
    base = 0
    i = 0
    k = 0
    while True:
        if i > 0:
            target = first + (i - 1 - base) * period
            while (tim[0] - t0) < target:
                pass
        buf[k] = pio[53] | (pio[59] << 8) | (pio[65] << 16) | (pio[71] << 24)
        buf[k + 1] = pio[3]
        buf[k + 2] = pio[15]
        buf[k + 3] = pio[16]
        buf[k + 4] = sio[1]
        buf[k + 5] = pio[12]
        if i == n:
            break
        sio[4] = inputs[i]
        a = acts[2 * i]
        sm = (a >> 2) & 3
        if a & 1:
            pio[4 + sm] = acts[2 * i + 1]
        if a & 2:
            buf[k + 6] = pio[8 + sm]
        if (a >> 8) & 0xFFFF:
            pio[12] = (a >> 8) & 255
            pio[13] = (a >> 16) & 255
        if a & 16:
            pio[0] = (a >> 24) & 255
        if i == 0 or a & 32:  # start all of them in step
            t0 = tim[0]
            pio[0] = ctrl
            base = i
        i += 1
        k += 7
    pio[0] = 0


@micropython.viper
def _ticks(buf: ptr32, prm: ptr32):
    pio = ptr32(prm[0]); tim = ptr32(prm[2]); n = prm[3]
    last = pio[53]  # before starting, because the first cycle may come at once
    t0 = tim[0]
    pio[0] = 0x101
    i = 0
    while i < n:
        a = pio[53]
        if a != last:
            buf[i] = tim[0] - t0
            last = a
            i += 1
    pio[0] = 0


def words(n):
    return array.array("I", bytes(4 * n))


def params(n, first, period, ctrl=0x101):
    return array.array("I", [PIO, SIO, TIMER, n, first, period, ctrl])


def ticks(period):
    """When each of the first cycles happens, in us after starting the state machine."""
    machine.freq(MHZ * 1000000)
    prepare([0xA042] * 32, (0, 0, 0, None), 0, 0)
    configure(0, 31 << 12, NO_AUTO, 0, 0)
    mem32[CLKDIV] = (MHZ * period) << 16
    buf = words(20)
    irq = machine.disable_irq()
    _ticks(buf, params(20, 0, 0))
    machine.enable_irq(irq)
    return list(buf)


def report(rows, final):
    print(binascii.hexlify(rows).decode(), ",".join("%x" % v for v in final) if final else "-")


def slow(ops, regs, dirs, start, stim_mask, ctrls, tx, inputs, acts, final, first, period):
    """One cycle at a time: note the state halfway each cycle, then change the inputs."""
    if machine.freq() != MHZ * 1000000:
        machine.freq(MHZ * 1000000)
    n = len(inputs)
    gc.collect()
    prepare(ops, regs, dirs, stim_mask)
    configure(start, *ctrls)
    for v in tx:
        mem32[TXF0] = v
    mem32[CLKDIV] = (MHZ * period) << 16
    buf, a, b, p = words(7 * (n + 1)), array.array("I", inputs), array.array("I", acts), params(n, first, period)
    irq = machine.disable_irq()
    _slow(buf, a, b, p)
    machine.enable_irq(irq)
    report(buf, finish() if final else None)


def multi(ops, dirs, stim_mask, bypass, machines, inputs, acts, first, period):
    """Like slow, for several state machines that start together. Each one is given as
    (registers, start address, EXECCTRL, SHIFTCTRL, PINCTRL, TX words, clock divider, whether to read its end state)."""
    if machine.freq() != MHZ * 1000000:
        machine.freq(MHZ * 1000000)
    n = len(inputs)
    gc.collect()
    prepare(ops, (0, 0, 0, None), dirs, stim_mask)
    for i, (regs, start, execctrl, shiftctrl, pinctrl, tx, times, _) in enumerate(machines):
        select(i)
        set_registers(regs)
        configure(start, execctrl, shiftctrl, pinctrl, bypass)
        for v in tx:
            mem32[TXF0 + 4 * i] = v
        mem32[CLKDIV] = (MHZ * period * times) << 16
    mask = (1 << len(machines)) - 1
    buf, a, b = words(7 * (n + 1)), array.array("I", inputs), array.array("I", acts)
    p = params(n, first, period, mask << 8 | mask)
    irq = machine.disable_irq()
    _slow(buf, a, b, p)
    machine.enable_irq(irq)
    final = []
    for i, m in enumerate(machines):
        select(i)
        final += finish() if m[-1] else []
    select(0)
    report(buf, final)


def fast(ops, regs, dirs, start, stim_base, ctrls, tx, stim, samples, mhz):
    """At full speed: state machine 1 plays 8 bits per cycle, and 2 records GPIO0-15 every cycle."""
    if machine.freq() != mhz * 1000000:
        machine.freq(mhz * 1000000)
    gc.collect()
    prepare(list(ops) + [0x6008, 0x4010], regs, dirs | 0xFF << stim_base, 0)  # 30: out pins, 8  31: in pins, 16
    configure(start, *ctrls)
    for v in tx:
        mem32[TXF0] = v
    for sm, at, shift, pins in ((1, 30, 1 << 30 | 1 << 17 | NO_AUTO, 8 << 20 | stim_base), (2, 31, 1 << 31 | 1 << 16 | NO_AUTO, 0)):
        o = 0x18 * sm
        mem32[CLKDIV + o] = 1 << 16
        mem32[EXECCTRL + o] = at << 12 | at << 7
        mem32[SHIFTCTRL + o] = shift
        mem32[PINCTRL + o] = pins
        mem32[INSTR + o] = at
    out, buf = array.array("I", stim), words(samples // 2)
    d1, d2 = rp2.DMA(), rp2.DMA()
    try:
        d1.config(read=out, write=TXF0 + 4, count=len(out), ctrl=d1.pack_ctrl(size=2, inc_read=True, inc_write=False, treq_sel=1), trigger=True)
        d2.config(read=RXF0 + 8, write=buf, count=len(buf), ctrl=d2.pack_ctrl(size=2, inc_read=False, inc_write=True, treq_sel=6), trigger=True)
        time.sleep_us(50)
        mem32[INSTR + 0x18] = 0x80A0  # pull, so that the first out does not stall
        time.sleep_us(50)
        mem32[CTRL] = 0x707
        t = time.ticks_ms()
        while d2.active() and time.ticks_diff(time.ticks_ms(), t) < 100:
            pass
        done = not d2.active()
        mem32[CTRL] = 0
    finally:
        d1.active(0); d2.active(0)
        d1.close(); d2.close()
    if not done:
        raise RuntimeError("the recording did not finish")
    report(buf, finish())


def connected():
    """Pins that something outside the Pico holds high or low. Only reads, with weak pulls."""
    held = []
    for n in range(30):
        if USABLE >> n & 1:
            low = machine.Pin(n, machine.Pin.IN, machine.Pin.PULL_DOWN)
            time.sleep_ms(1)
            a = low.value()
            high = machine.Pin(n, machine.Pin.IN, machine.Pin.PULL_UP)
            time.sleep_ms(1)
            b = high.value()
            machine.Pin(n, machine.Pin.IN, None)
            if a or not b:
                held.append(n)
    return held


def idle():
    """Let go of the pins."""
    mem32[CTRL] = 0
    mem32[SIO + 0x20] = 0
    for n in range(30):
        if USABLE >> n & 1:
            mem32[0x40014004 + 8 * n] = 31
    machine.freq(MHZ * 1000000)
