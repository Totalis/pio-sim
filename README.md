# PIO Simulator

A desktop front end for [`rp2040-pio-emulator`](https://pypi.org/project/rp2040-pio-emulator/).
Write PIO assembly, then run, step (and step *back*) through it while watching registers,
FIFOs, GPIO pins and a logic-analyser style waveform.

    pip install -r requirements.txt
    python run.py               # or: python -m pio_sim   (optionally followed by a .pio file)

## What you get
- **Editor** with syntax colouring, error markers, breakpoints (click the gutter / F9) and a live execution marker. The gutter shows source line numbers and, in teal, each instruction's address (the PC value).
- **Assembler** for pioasm syntax: labels, `.define`, `.side_set N [opt] [pindirs]`, `.wrap_target/.wrap`, expressions, `[delay]`, `side`. `% c-sdk { ... %}` blocks are skipped, so Pico SDK `.pio` files open as they are.
  Verified against the Pico SDK's generated opcodes for blink, ws2812 and uart_tx.
- **Run / Pause (F5), Step cycle (F10), Step instruction (F11), Step back (Shift+F10), Reset (Ctrl+R)**, speed from 1 cycle/s to max, "Run for N cycles".
- **Registers** X, Y, ISR, OSR as bit strips (click a bit to flip it while paused), shift counters, changed values highlighted.
- **FIFOs**: push TX words by hand or via an auto-fed queue; RX drains into a log.
- **GPIO**: click an input pin to toggle it (takes effect from the current clock immediately: the grid, a dashed "pending" stub on the waveform, and a hint under the PC showing what the next `IN PINS` / `WAIT` / `JMP PIN` will see; stepping back undoes it); right-click to drive it with a clock or a bit pattern (e.g. a UART frame).
- **Waveform** (pan/zoom/follow, Shift+wheel to scroll the pins, PC row showing stalls), **execution trace**, **assembled listing**; export **VCD** (GTKWave/PulseView) and CSV.
- **Examples**: blink, side-set square wave, WS2812, UART TX/RX, SPI loopback, PWM.

## Simulator setup lives in the file
Pin mapping, shift/autopush options, TX words and input drivers are stored in `; @sim` comment lines at the top of a `.pio`
file, e.g. `; @sim out_count=1 autopull=true pull_threshold=8 tx=[0x55] drive0=clock:16`. Edit those lines and the simulator picks
them up; change the setup in the window and *Save* writes it back to them.

## Conventions and limits
- Every clock cycle is its own step: an instruction takes one cycle and each `[delay]` cycle after it is shown separately (status chip `DELAY k/n`, dashed `delay [n]` box in the PC row). An instruction samples the pins as they are during its own cycle.
- A pin written by an instruction changes at the start of that instruction's cycle and holds through its delay.
- One state machine is simulated. Unsupported by `pioemu` (the sim halts with a message): IRQ, WAIT IRQ, MOV to PINDIRS, MOV STATUS.
- IN, MOV from PINS and WAIT PIN count from the IN base; WAIT GPIO and JMP PIN use absolute GPIO numbers. Inputs are sampled once per instruction.
- Programs see pin changes at once by default. *Delay inputs like the hardware* (`; @sim input_delay=true`) adds the Pico's input latency: outside signals are seen 3 cycles late, and a program's own outputs 4 cycles after it writes them. `wait gpio` and `jmp pin` see both one cycle sooner. *Bypass on* (`sync_bypass=0x1`, a mask of pins) takes 2 cycles off for pins whose input synchronizer the host code bypasses. This is for a program at clock divider 1; the waveform keeps showing the actual pins.
- A delay on `out exec` or `mov exec` comes before the instruction that it supplies, as measured on a Pico. The datasheet says that such a delay is ignored.
- An instruction run by `out exec` or `mov exec` is shown against the line that supplied it, as `exec: ...` in the trace and `n exec` in the waveform's PC row.
- IN base, MOV `::`, `out exec` and `mov exec` need a `pioemu` that supports them (released 0.88.0 does not; the sim halts with a message).
- A value written to a pin while it is an input is kept, and drives the pin once it becomes an output (open-drain buses rely on this).
- Side-set (incl. `opt`, `pindirs`) and pin outputs are applied by this front end; everything else is executed by `pioemu`.

## Layout
`pioasm.py` assembler · `engine.py` session over `pioemu.emulate` (history, side-set, inputs) · `simfile.py` `@sim` headers ·
`editor.py` `widgets.py` `waveform.py` `tables.py` `dialogs.py` `main_window.py` UI · `tests/` (`pytest`).
