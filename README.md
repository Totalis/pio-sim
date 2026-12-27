# PIO Simulator

A desktop front end for `rp2040-pio-emulator` (`pioemu`), which emulates the PIO of a Raspberry Pi Pico (RP2040).
It needs the [`all-fixes` branch of this fork](https://github.com/Totalis/rp2040-pio-emulator/tree/all-fixes), which
`requirements.txt` installs. The version on PyPI lacks what the simulator uses.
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
- **GPIO**: click an input pin to toggle it (takes effect from the current clock immediately: the grid, a dashed "pending" stub on the waveform, and a hint under the PC showing what the next `IN PINS` / `WAIT` / `JMP PIN` sees, which is a few cycles behind; stepping back undoes it); right-click to drive it with a clock or a bit pattern (e.g. a UART frame).
- **IRQ flags**: see all eight, and click one to set or clear it as the host would.
- **State machine control**: *Stop SM* / *Start SM*, *Restart SM* and *Execute* do what `pio_sm_set_enabled()`, `pio_sm_restart()` and `pio_sm_exec()` do. An instruction to execute can use the program's labels and defines, and runs even when the state machine is stopped. *Restart SM* keeps PC, X and Y; use *Reset* to start over.
- **Settings**: pin mapping, shift registers, clock divider, joined FIFOs, `mov` from `status`, `OUT_STICKY`, `INLINE_OUT_EN` and input synchronizers. Changing one applies from the current cycle on, without a reset; only the start-up settings wait for the next reset.
- **Waveform** (pan/zoom/follow, Shift+wheel to scroll the pins, PC row showing stalls), **execution trace**, **assembled listing**; export **VCD** (GTKWave/PulseView) and CSV.
- **Several state machines**: up to four at once, which share the pins, the IRQ flags and the instruction memory.
- **Examples**: blink, side-set square wave, WS2812, UART TX/RX, SPI loopback, PWM; with two state machines, a UART that receives what it sends and a ping-pong with IRQ flags.

## Simulator setup lives in the file
Pin mapping, shift/autopush options, TX words and input drivers are stored in `; @sim` comment lines at the top of a `.pio`
file, e.g. `; @sim out_count=1 autopull=true pull_threshold=8 tx=[0x55] drive0=clock:16`, or
`; @sim clock_divider=15.625 fifo_join=tx status_n=4`. Edit those lines and the simulator picks
them up; change the setup in the window and *Save* writes it back to them.

### Several programs and state machines
A file can have several programs. State machine 0 runs the first one, or the one in `program=`. A line with `sm=` adds another
state machine, from 1 to 3, and has its settings and TX words:

    ; @sim out_base=0 tx=[0x55]
    ; @sim sm=1 program=uart_rx in_base=0 autopush=true push_threshold=8

- `sm=1` alone adds one that runs the first program. State machines with the same program share its instructions.
- In the window, *SM0* to *SM3* above the cards choose the state machine to look at: its state, FIFOs, settings, trace and
  program. An unused one shows *＋*, and adds it with a program of your choice. *Program* and *Remove* are in the *Machine* card.
  *Save* writes these changes to the file.
- *Step instr*, *Stop SM*, *Restart SM* and *Execute* act on the one that is shown. Breakpoints stop the run when any of them gets there.
- *All ▾* beside the buttons (also in the *Run* menu) acts on all of them in the same cycle: *Start all in step*, like
  `pio_enable_sm_mask_in_sync()`, also starts their clock dividers anew, so those with the same divider run in the same cycles.
  After a *Reset* they are in step too.
- The editor highlights the line of the one that is shown, and marks where each of them is with its number beside the address. The
  waveform has a PC row for each.
- `inputs`, `driveN` and `sync_bypass` are for all state machines, so they go on lines without `sm=`.
- The programs in use are loaded in the order of the file from address 0, or at their `.origin`. Together they have to fit in
  32 instructions. The PC is the address in memory, and `start_pc` counts from the start of the program. The Pico SDK loads
  programs at the end of memory instead, unless they have an `.origin`.
- The VCD export has the plotted pins, the IRQ flags and the PC of each state machine. The CSV export has a line for each
  state machine and clock cycle, with its number in the column `sm`.
- Errors in a program that no state machine runs are shown as warnings.

## Conventions and limits
- One of the two PIO blocks of the RP2040 is simulated, without DMA. For reference: on a Pico, DMA brings a word from one state
  machine to another in 6 cycles if nothing else uses the bus (*Help > DMA timing*, [measurements](pico-test/README.md#dma-latency)).
- Every clock cycle is its own step: an instruction takes one cycle and each `[delay]` cycle after it is shown separately (status chip `DELAY k/n`, dashed `delay [n]` box in the PC row).
- A pin written by an instruction changes at the start of that instruction's cycle and holds through its delay.
- *Step cycle* is one cycle of the system clock. With a clock divider, *Step instr* runs up to the next instruction, and the trace counts the skipped cycles as part of the row before them. The divider is rounded to 1/256, as in the hardware.
- Pins that are mapped by a change while the program runs keep their direction, as on the hardware. "Mapped pins start as outputs" is for the reset.
- Stepping back past a change of the settings, an IRQ flag, or a stop, restart or executed instruction undoes that too.
- `mov pindirs` is an error: it only exists on the RP2350. Reserved instructions (as `.word` or through `exec`) do what they do on an RP2040.
- IN, MOV from PINS and WAIT PIN count from the IN base; WAIT GPIO and JMP PIN use absolute GPIO numbers.
- Programs see the pins as late as on the hardware: outside signals 3 cycles late, and their own outputs 4 cycles after writing them. `wait gpio` and `jmp pin` see both one cycle sooner. *Bypass sync on* (`; @sim sync_bypass=0x1`, a mask of pins) takes 2 cycles off for pins whose input synchronizer the host code bypasses. The waveform shows the actual pins. The `input_delay` setting of earlier versions is ignored.
- An input that is set at clock 0 counts as having been there before the start.
- You can step back up to 100,000 cycles; the waveform and trace keep 200,000.
- A delay on `out exec` or `mov exec` comes before the instruction that it supplies, as measured on a Pico. The datasheet says that such a delay is ignored.
- An instruction run by `out exec` or `mov exec` is shown against the line that supplied it, as `exec: ...` in the trace and `n exec` in the waveform's PC row.
- A value written to a pin while it is an input is kept, and drives the pin once it becomes an output (open-drain buses rely on this).

## Layout
`pioasm.py` assembler · `engine.py` session around a `pioemu.PioBlock` (history, inputs, trace) · `simfile.py` `@sim` headers · `loader.py` which program runs where ·
`editor.py` `widgets.py` `waveform.py` `tables.py` `dialogs.py` `main_window.py` UI · `tests/` (`pytest`) ·
`pico-test/` comparison with a real Pico ([how to run it](pico-test/README.md)).

## Licence
Copyright 2026 Greg Duckworth. Licensed under the [Apache License 2.0](LICENSE). Most of the built-in examples are adapted from
Raspberry Pi's `pico-examples`, which is under the BSD 3-Clause licence: see [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES).
