"""Measures on a real Pico how long DMA takes to bring a word from one state machine to another.

    python pico-test/dma_latency.py            # needs a bare Pico, like compare.py

State machine 0 pushes a word, and state machine 1 looks for it a known number of cycles later. They start in
the same cycle, so trying every distance shows after how many cycles the word is there, and how often. This uses no
recorder, which would need DMA itself. A DMA channel that waits for RX FIFO 0 copies each word to TX FIFO 1.

The control replaces the word by a pin: this delay is known (4 cycles), which checks the counting.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from compare import Pico  # noqa: E402

PIN = 2  # for the control

PICO_CODE = '''
@micropython.viper
def _arrivals(prm: ptr32) -> int:
    """How often what state machine 0 did had reached state machine 1 after a number of cycles."""
    pio = ptr32(prm[0]); wait = prm[1]; times = prm[2]; kind = prm[3]; busy = prm[4]
    count = 0
    i = 0
    while i < times:
        pio[0] = 0x330  # stop, and restart both
        pio[18] = 0xA042 | (i & 31) << 8  # start later each time, to vary what else is going on by then
        pio[34] = 0xA042 | (i & 31) << 8
        pio[35] = 0xA042 | wait << 8
        word = 1 + (i % 31)
        pio[54] = 0xE040 | word  # set y
        pio[54] = 0xE000  # set pins, 0
        pio[60] = 0xE020  # set x, 0
        pio[54] = 0
        pio[60] = 16
        k = 0
        while k < 10:
            k += 1
        pio[0] = 0x303
        k = 0
        if busy:
            while k < 40:
                pio[3]; pio[3]; pio[3]; pio[3]
                k += 1
        else:
            while k < 60:
                k += 1
        got = pio[9]
        if kind == 0:
            if got == word:
                count += 1
            elif got != 0:
                return -1
        elif kind == 1:
            if got == 0:
                count += 1
        else:
            count += got & 1
        pio[0] = 0
        while pio[3] & 0xF00:  # what came too late
            pio[60] = 0x8080
        i += 1
    return count


def arrivals(kind, nth, busy, others, high, times, mhz):
    """For each distance of 0 to 31 cycles, in how many of the runs it had arrived."""
    machine.freq(mhz * 1000000)
    sender = {0: [0xA0C2, 0x8000], 1: [0xA042] + [0x4040] * nth, 2: [0xA042, 0xE001]}[kind]
    test = {0: [0x8080, 0xA0C7], 1: [0xA0C5], 2: [0xA0C0]}[kind]
    ops = [0xA042] + sender
    ops += [len(ops)] + [0xA042] * (15 - len(ops))
    ops += [0xA042, 0xA042] + test + [0x8000]
    ops += [len(ops)]
    prepare(ops + [0xA042] * (32 - len(ops)), (0, 0, 0, None), 1 << PIN if kind == 2 else 0, 0)
    for sm in (0, 1):
        select(sm)
        mem32[CLKDIV] = 1 << 16
        mem32[EXECCTRL] = 31 << 12 | nth  # STATUS: fewer than nth words in the TX FIFO
        mem32[SHIFTCTRL] = NO_AUTO | (1 << 16 if kind == 1 and sm == 0 else 0)
        mem32[PINCTRL] = 1 << 26 | PIN << 5 | PIN << 15
    select(0)
    gc.collect()
    memory = [words(1) for _ in range(2 * len(others))]
    channels = []
    try:
        for n, what in enumerate(others):  # as fast as they can
            d = rp2.DMA()
            channels.append(d)
            d.config(read=PIO + 0xC if what == "pio" else memory[2 * n], write=memory[2 * n + 1], count=0xFFFFFFFF,
                     ctrl=d.pack_ctrl(size=2, inc_read=False, inc_write=False), trigger=True)
        if kind < 2:
            d = rp2.DMA()
            channels.append(d)
            d.config(read=RXF0, write=TXF0 + 4, count=0xFFFFFFFF,
                     ctrl=d.pack_ctrl(size=2, inc_read=False, inc_write=False, treq_sel=4, high_pri=high), trigger=True)
        time.sleep_us(50)
        result = []
        for wait in range(32):
            p = array.array("I", [PIO, wait, times, kind, busy])
            irq = machine.disable_irq()
            result.append(_arrivals(p))
            machine.enable_irq(irq)
        print(result)
    finally:
        mem32[CTRL] = 0
        for d in channels:
            d.active(0)
            d.close()
'''


def summary(counts, times):
    """(first distance at which it can have arrived, first from which on it always has), or what is wrong."""
    first = next((n for n, c in enumerate(counts) if c), None)
    always = next((n for n in range(32) if all(c == times for c in counts[n:])), None)
    return first, always


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port of the Pico, if there are several")
    ap.add_argument("--times", type=int, default=3200, help="runs for each distance")
    ap.add_argument("--verbose", action="store_true", help="show the count for each distance")
    args = ap.parse_args()
    ram, pio = ["ram"], ["pio"]
    word = "word, "
    cases = [("control: a pin", 2, 1, 0, [], False)]
    cases += [
        (word + "nothing else on the bus", 0, 1, 0, [], False),
        (word + "processor reads the PIO", 0, 1, 1, [], False),
        (word + "1 other channel, memory", 0, 1, 0, ram, False),
        (word + "1 other channel, reads the PIO", 0, 1, 0, pio, False),
        (word + "3 other channels, memory", 0, 1, 0, ram * 3, False),
        (word + "3 other channels, memory, ours has priority", 0, 1, 0, ram * 3, True),
        (word + "3 other channels, 1 reads the PIO", 0, 1, 0, ram * 2 + pio, False),
        (word + "the same, ours has priority", 0, 1, 0, ram * 2 + pio, True),
    ]
    cases += [(f"{n} words, pushed in {n} cycles: from the first push to the last word", 1, n, 0, [], False) for n in (1, 2, 3, 4)]
    pico = Pico(args.port)
    try:
        held = pico.run("print(connected())").strip()
        if held != "[]":
            sys.exit(f"Something holds these pins: {held}. Use a bare Pico.")
        pico.run(f"PIN = {PIN}\n" + PICO_CODE)
        for mhz in (125, 48):
            print(f"\nAt {mhz} MHz, cycles until it has arrived:")
            for name, kind, nth, busy, others, high in cases:
                out = pico.run(f"arrivals({kind},{nth},{busy},{others},{high},{args.times},{mhz})")
                counts = eval(out, {})
                first, always = summary(counts, args.times)
                text = f"{first}" if first == always else f"{first} to {always}"
                print(f"  {name:66} {text}")
                if args.verbose:
                    print("     ", counts)
    finally:
        pico.run("idle()")
        pico.close()


if __name__ == "__main__":
    main()
