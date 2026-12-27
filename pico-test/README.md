# Test against a real Pico

Runs random PIO programs on a Raspberry Pi Pico (RP2040) and in the simulator, and compares the two after every
clock cycle.

## Before you start
- **Use a bare Pico, with nothing connected to its pins.** The programs drive GPIO0-22 and 26-28 high and low, which can
  damage what is connected. The script stops if it finds a pin that something holds high or low, but it cannot see
  everything: an LED or the input of a chip can go unnoticed.
- The Pico needs [MicroPython](https://micropython.org/download/RPI_PICO/). Nothing is written to its flash memory.
- Install what talks to the Pico, next to the simulator's own requirements: `pip install mpremote`
- Close other programs that use the Pico's serial port, such as Thonny.

## Running it
From the `pio-sim` folder:

    python pico-test/compare.py                    # everything, a few minutes
    python pico-test/compare.py --count 50         # fewer programs of each kind
    python pico-test/compare.py --seed 1000        # other random programs
    python pico-test/compare.py --dry-run          # without a Pico, see below

It ends with a line for each mode, such as `slow: 400 programs, ... 0 programs differ`. The exit code is 1 if anything
differs. For the first few programs that differ, it prints the program and the first cycle that is not the same. To look at
one of them again, use its mode and seed: `--mode slow --seed 123 --count 1 --verbose`.

| `--mode` | What it compares |
|---|---|
| `slow` | PC, pins, directions, IRQ flags and FIFO levels after every cycle, at 40 us per cycle |
| `wide` | the same with outputs mapped to any pins, wrapping past GPIO31; the programs do not read pins |
| `multi` | like `slow`, for two to four state machines that share the pins, the IRQ flags and one or two programs; half of the runs also stop, start and restart them on the way |
| `fast` | what the pins do at full speed, including the input delay (`--mhz` sets the clock) |
| `inside` | like `wide`, but no pin is driven, so it can be used when something is connected |

Without `--mode`, it runs `slow`, `wide`, `multi` and `fast`. If a program has finished or stalled for good, the registers and FIFO
contents are compared as well.

## What a match tells you
`pioemu` emulates everything that is compared here, and the simulator only shows it. In the slow tests the input delay is
left out, because a cycle takes far longer than that.

All programs in `multi`, and two of every three in `slow`, `wide` and `inside`, can also use IRQ, `mov` from `status`, joined FIFOs, `OUT_STICKY`
or `INLINE_OUT_EN`, with flags that are set and cleared from outside. In these modes, the simulator runs with a clock
divider of 3 (or 6 for some state machines in `multi`), because `irq wait` and `OUT_STICKY` also act in the cycles that the divider skips.

Not tested: fractional clock dividers, changing the settings or instructions entered by hand while a program runs, and
several state machines, stopping and restarting at full speed.

## What it found
Measured in December 2026, the first on two boards and the others on one. `pioemu` now does the same:

1. **Autopull:** an `out` that shifts out more bits than needed to reach the threshold refills the OSR one cycle later.
   The datasheet has the refill in the same cycle, which only happens when the threshold is reached exactly.
2. **Delay on `out exec` and `mov exec`:** it takes place, before the supplied instruction. The datasheet says it is ignored.
3. **Input delay:** `wait gpio` and `jmp pin` see the pins one cycle sooner than `in`, `mov` and `wait pin`.

## DMA latency
The simulator has no DMA, but `python pico-test/dma_latency.py` measures how long it takes on a Pico to bring a word from one
state machine to another. This is the number of system clock cycles from a `push` to the first `pull` in the other state machine
that finds the word, with a channel that waits for the RX FIFO. Measured in December 2026 on one board, the same at 48 and 125 MHz,
with 3,200 runs for each number of cycles:

| What else uses the bus | Cycles |
|---|---|
| nothing | 6 |
| the processor reads the PIO all the time | 6 to 7 |
| 1 other channel copies non-stop, reading the PIO | 8 to 9 |
| 1 other channel copies non-stop, in memory | 14 to 16 |
| 3 other channels copy non-stop, in memory | 14 to 20 |
| the same, with high priority for the channel measured | 11 to 14 |
| 3 other channels copy non-stop, one of them reading the PIO | 12 to 17 |
| the same, with high priority for the channel measured | 9 to 11 |

Of words that are pushed one per cycle, the first four arrive 6, 7, 9 and 11 cycles after the first push: DMA keeps up with a word
every 2 cycles. As a check of the counting, the script also measures how soon a state machine sees a pin that another
one writes: 4 cycles, as in the simulator. Other traffic, such as the second processor core, can give other numbers.

## Files
- `dma_latency.py`: measures DMA, see above; it uses the other files too
- `compare.py`: makes the programs, runs them and compares the results
- `pico_side.py`: the part that runs on the Pico
- `fake_pico.py`: a stand-in for the Pico, for `--dry-run`. This checks the test itself, not the simulator: the stand-in was
  written from the datasheet and the measurements above.
