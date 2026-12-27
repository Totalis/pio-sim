import pytest

import random
from dataclasses import replace

from pio_sim import engine, simfile
from pio_sim.engine import MachineSetup, SMConfig, Session, Wave
from pio_sim.loader import link
from pio_sim.pioasm import AsmError, Program, assemble, assemble_instruction
from tests.test_pioasm import BLINK, UART_TX, WS2812


def make(src, **cfg):
    r = assemble(src)
    assert r.ok, [d.message for d in r.errors]
    return Session(r.program, SMConfig(**cfg))


def pin_edges(s, pin=0):
    """[(clock, level)] of changes on a pin from the trace."""
    out, last = [], None
    for t in s.sm.trace:
        bit = (t.pins >> pin) & 1
        if bit != last:
            out.append((t.clock, bit))
            last = bit
    return out


def test_blink_stalls_on_empty_fifo_then_toggles_with_period():
    s = make(BLINK, set_count=1)
    for _ in range(5):
        s.step()
    assert s.sm.state.program_counter == 0 and all(t.stalled for t in s.sm.trace)  # pull block stalls
    s.sm.push_tx(3)
    s.run_cycles(60)
    edges = pin_edges(s)
    # drop the initial level sample at the start, keep real transitions
    widths = [(b[0] - a[0], a[1]) for a, b in zip(edges[1:], edges[2:])]
    # x=3: high = set + 4 x jmp + mov = 6 cycles; low = set + 4 x jmp + wrap-around mov = 6
    assert widths[:4] == [(6, 1), (6, 0), (6, 1), (6, 0)]


def test_ws2812_pulse_widths_match_datasheet_timing():
    # bit 1 -> high T1+T2 = 7 cycles, low T3 = 3 cycles.  bit 0 -> high T1 = 2, low T2+T3 = 8.
    s = make(WS2812, set_count=1, out_count=1, sideset_base=0, autopull=True, pull_threshold=24)
    # 0b101 MSB-first from a left-shifting OSR
    s.sm.config.shift_osr_right = False
    s.reset()
    s.sm.push_tx(0b101 << 29)  # only first 3 bits matter for this check
    s.run_cycles(35)
    edges = pin_edges(s)
    widths = [(b[0] - a[0], a[1]) for a, b in zip(edges, edges[1:])]
    assert (7, 1) in widths and (3, 0) in widths  # a "1" bit
    assert (2, 1) in widths and (8, 0) in widths  # a "0" bit


def test_uart_tx_sends_8n1_frame_with_optional_sideset():
    s = make(UART_TX, out_base=0, out_count=1, sideset_base=0)
    s.sm.push_tx(0x55)  # 0b01010101, LSB first on the wire: 1 0 1 0 1 0 1 0
    s.run_cycles(8 * 10 + 8)
    edges = pin_edges(s)
    # Idle-high isn't driven until the first pull (side 1), then start bit low for 8 cycles
    start = [c for c, v in edges if v == 0][0]
    levels = []
    for bit in range(10):
        t = start + 8 * bit
        # level at clock t from the trace
        lvl = None
        for e in s.sm.trace:
            if e.clock <= t:
                lvl = e.pins & 1
        levels.append(lvl)
    assert levels[0] == 0  # start bit
    assert levels[1:9] == [1, 0, 1, 0, 1, 0, 1, 0]  # data, LSB first
    assert levels[9] == 1  # stop bit


def test_step_back_restores_everything():
    s = make("set x, 5\nset pins, 1\nmov y, x\n", set_count=1)
    snaps = []
    for _ in range(3):
        snaps.append((s.sm.state.x_register, s.sm.state.y_register, s.sm.state.pin_values, s.sm.state.program_counter, s.clock))
        s.step()
    assert s.sm.state.y_register == 5
    for expected in reversed(snaps):
        assert s.step_back()
        st = s.sm.state
        assert (st.x_register, st.y_register, st.pin_values, st.program_counter, s.clock) == expected
    assert not s.step_back()
    assert s.sm.trace == []


def test_delay_cycles_are_separate_steps():
    s = make("set pins, 1 [3]\nset pins, 0 [1]", set_count=1)
    s.step()
    assert (s.clock, s.sm.delay_left, s.sm.delay_total) == (1, 3, 3)
    assert s.sm.state.pin_values & 1 == 1                     # the instruction's effect is immediate
    assert s.sm.state.program_counter == 1                    # PC already points at the next instruction
    assert s.sm.active_instruction().addr == 0                # ...but the machine is still "in" instruction 0
    for k in (1, 2, 3):
        s.step()
        assert s.clock == 1 + k and s.sm.delay_left == 3 - k
        e = s.sm.trace[-1]
        assert (e.delay, e.delay_total, e.pc, e.pins & 1) == (k, 3, 0, 1)   # held high
    assert s.sm.delay_left == 0 and s.sm.active_instruction().addr == 1
    s.run_cycles(2)
    assert [(t.pc, t.delay) for t in s.sm.trace] == [(0, 0), (0, 1), (0, 2), (0, 3), (1, 0), (1, 1)]
    assert all(t.cycles == 1 for t in s.sm.trace) and s.clock == 6


def test_step_back_works_cycle_by_cycle_through_a_delay():
    s = make("nop [2]\nnop", set_count=1)
    s.step(); s.step()
    assert (s.clock, s.sm.delay_left) == (2, 1)
    s.step_back()
    assert (s.clock, s.sm.delay_left) == (1, 2)
    s.step_back()
    assert (s.clock, s.sm.delay_left, len(s.sm.trace)) == (0, 0, 0)


def test_in_samples_pin_as_of_its_own_cycle_not_the_delay_before_it():
    def run(toggle_clock):
        s = make("nop [5]\nin pins, 1\npush", outputs_init=False, autopush=False)
        while s.clock < toggle_clock:
            s.step()
        s.set_input(0, 1)                      # change lands on this clock
        s.run_cycles(8)
        return s.sm.rx_log[0][1] >> 31, s       # PUSH moved the sampled word into the RX log
    # nop at 0, delay cycles 1-5, IN executes at clock 6 and sees the pins of 3 cycles earlier
    assert run(2)[0] == 1
    assert run(3)[0] == 1
    assert run(4)[0] == 0
    s = run(3)[1]
    assert [t.pc for t in s.sm.trace[:8]] == [0, 0, 0, 0, 0, 0, 1, 2]


def test_inputs_wait_and_in_pins_respect_pin_directions():
    s = make("wait 1 gpio 3\nin pins, 4\npush\n", out_count=1, set_count=1)
    s.sm.config.outputs_init = False
    s.reset()
    s.step()
    s.step()
    assert s.sm.state.program_counter == 0 and s.sm.trace[-1].stalled  # still waiting
    for pin in (1, 3):
        s.set_input(pin, 1)
    s.run_cycles(2)
    assert s.sm.state.program_counter == 0  # not seen yet
    s.step()  # wait satisfied
    assert s.sm.state.program_counter == 1
    s.step()  # in pins, 4
    s.step()  # push
    # ISR shifts right by default so the 4 input bits land at the top of the register
    assert s.sm.rx_log[0][1] >> 28 == 0b1010


def test_square_wave_input_toggles():
    w = Wave(period=4)
    assert [w.level(c) for c in range(8)] == [0, 0, 1, 1, 0, 0, 1, 1]
    s = make("wait 1 gpio 5\nset x, 1", out_count=1, set_count=1)
    s.sm.config.outputs_init = False
    s.reset()
    s.set_driver(5, Wave(period=8))
    s.run_cycles(8)
    assert s.sm.state.x_register == 1  # clock rose at cycle 4, which was seen at 6


def test_tx_queue_autofeed_and_rx_autodrain():
    s = make("pull\npush\n", set_count=1)
    s.sm.tx_queue = [7, 8, 9]
    s.run_cycles(12)
    assert [v for _, v in s.sm.rx_log] == [0, 0, 0]  # the ISR is never loaded
    assert s.sm.tx_pos == 3 and s.sm.trace[-1].stalled  # the queue ran out
    s2 = make("pull\nmov isr, osr\npush\n")
    s2.sm.tx_queue = [7, 8]
    s2.run_cycles(8)
    assert [v for _, v in s2.sm.rx_log][:2] == [7, 8]


def test_manual_fifo_poking_and_rx_pop():
    s = make("pull\nmov isr, osr\npush\n")
    s.sm.auto_drain = False
    assert all(s.sm.push_tx(i) for i in range(4))
    assert not s.sm.push_tx(99)  # FIFO depth is 4
    s.run_cycles(3)
    assert list(s.sm.state.receive_fifo) == [0]
    assert s.sm.pop_rx() == 0 and not s.sm.state.receive_fifo


def test_running_into_an_address_without_an_instruction_halts_with_message():
    s = make("nop\nout pc, 5", init_osr=7)
    s.sm.tx_queue = [1]
    assert s.run_cycles(9) == "halted" and s.clock == 2
    assert s.halted == "PC 7 is outside the program (0..1)" and not s.step()
    assert s.step_back() and not s.halted and s.sm.state.program_counter == 1
    assert not Session(Program()).step()  # nothing assembled


def test_failed_step_does_not_use_up_the_feed_queue():
    s = make("nop", start_pc=5)
    s.sm.tx_queue = [1]
    assert not s.step() and s.sm.tx_pos == 0 and not s.sm.state.transmit_fifo


def test_irq_wait_shows_as_a_stall_of_its_instruction():
    s = make("irq wait 2 [1]\nset x, 1")
    s.run_cycles(3)
    assert s.sm.state.irq_flags == 1 << 2 and s.sm.current_instruction().text == "irq wait 2 [1]"
    assert not s.sm.reaches({1})  # although the PC has moved on
    s.block.clear_irq_flags(1 << 2)
    while not s.sm.state.x_register:
        assert s.step() and s.clock < 10
    assert {t.pc for t in s.sm.trace[:-1]} == {0} and [t.delay for t in s.sm.trace[-2:]] == [1, 0]
    assert [t.stalled for t in s.sm.trace[:3]] == [False, True, True] and s.sm.trace[-2].delay_total == 1


def test_reserved_instructions_run():
    s = make(".word 0xE0FF\n.word 0xA07A\nset x, 1")  # set to 7; mov to 3, as mov pindirs of the RP2350
    s.run_cycles(3)
    assert s.sm.state.x_register == 1 and s.sm.state.pin_directions == 1


def test_mov_bit_reverse():
    s = make("mov x, ::y", init_y=0xDEADBEEF)
    assert s.step() and s.sm.state.x_register == 0xF77DB57B


def test_mov_bit_reverse_to_pins_uses_the_out_mapping():
    s = make("mov pins, ::y", init_y=0xC0000000, out_base=8, out_count=3)  # reversed: 0b011
    s.step()
    assert s.sm.state.pin_values == 0x300


def test_in_base_maps_in_mov_and_wait_pin():
    s = make("in pins, 3\nmov x, pins\nwait 1 pin, 2\nnop", in_base=30, outputs_init=False)
    s.load_inputs((1 << 30) | (1 << 0), {})  # pins 30, 31, 0 read as 1, 0, 1
    s.step()
    assert s.sm.state.input_shift_register.contents == 0b101 << 29
    s.step()
    assert s.sm.state.x_register == 0b101
    s.step()
    assert s.sm.state.program_counter == 3 and not s.sm.trace[-1].stalled


def test_wait_gpio_and_jmp_pin_ignore_in_base():
    s = make("wait 1 gpio, 2\njmp pin, there\nnop\nthere: nop", in_base=5, jmp_pin=2)
    s.load_inputs(1 << 2, {})
    s.run_cycles(2)
    assert s.sm.state.program_counter == 3


def test_jmp_x_decrement_loop_counts():
    s = make("set x, 3\nlp: jmp x-- lp\nset y, 1\n")
    s.run_cycles(6)  # set x,3 + four jmp x-- (3,2,1 taken; 0 falls through) + set y,1
    assert s.sm.state.y_register == 1 and s.sm.state.x_register == 0xFFFFFFFF


def test_side_set_pindirs_and_base():
    s = make(".side_set 1 pindirs\nnop side 1\nnop side 0", sideset_base=4)
    s.sm.config.outputs_init = False
    s.reset()
    s.step()
    assert s.sm.state.pin_directions == 1 << 4
    s.step()
    assert s.sm.state.pin_directions == 0


def test_config_warnings():
    s = make("out pins, 8\nset pins, 31", out_count=1, set_count=1)
    msgs = [m for _, m in s.sm.config_warnings()]
    assert any("OUT PINS" in m for m in msgs) and any("SET value" in m for m in msgs)


def test_vcd_export_contains_changes():
    s = make("set pins, 1\nset pins, 0", set_count=1)
    s.run_cycles(2)
    vcd = s.to_vcd([0])
    assert "$var wire 1 ! GPIO0 $end" in vcd and "1!" in vcd and "0!" in vcd
    assert "$var wire 5 G SM0_PC $end" in vcd and "\nb1 G\n" in vcd and "$var wire 8 F IRQ $end" in vcd


def test_pattern_driver_uart_frame_levels():
    from pio_sim.engine import Pattern
    p = Pattern("0" + "10000010" + "1", cycles_per_bit=8, start=20)
    assert p.level(0) == 1 and p.level(19) == 1  # idle high
    assert p.level(20) == 0 and p.level(27) == 0  # start bit
    assert p.level(28) == 1 and p.level(36) == 0  # data bit 0 = 1, bit 1 = 0
    assert p.level(20 + 8 * 9) == 1 and p.level(1000) == 1  # stop bit / idle


def test_uart_rx_receives_byte_via_pattern_and_autopush():
    from pio_sim.engine import Pattern
    src = """
.program uart_rx_mini
    wait 0 pin 0
    set x, 7 [10]
bitloop:
    in pins, 1
    jmp x-- bitloop [6]
"""
    s = make(src, autopush=True, push_threshold=8, outputs_init=False)
    s.set_driver(0, Pattern("0" + "10000010" + "1", 8, start=20))
    s.run_cycles(120)
    assert s.sm.rx_log and s.sm.rx_log[0][1] >> 24 == 0x41  # 'A', ISR shifts right so byte sits in top 8 bits


def test_initial_register_values_applied():
    s = make("nop", init_x=5, init_y=6, init_isr=7)
    st = s.sm.state
    assert (st.x_register, st.y_register, st.input_shift_register.contents) == (5, 6, 7)


def test_input_change_is_immediate_and_applies_from_that_clock():
    s = make("nop\nnop\nnop\nnop\n", outputs_init=False)
    s.step(); s.step()                       # clock 2
    assert s.pin_view()[0] & 1 == 0
    s.set_input(0, 1)
    assert s.pin_view()[0] & 1 == 1          # visible without stepping
    assert s.input_edges(0, 0, 2) == [(0, 0), (2, 1)]   # edge exactly at clock 2, not earlier
    s.step()
    assert s.sm.trace[-1].pins & 1 == 1 and s.sm.trace[0].pins & 1 == 0 == s.sm.trace[1].pins & 1


def test_step_back_undoes_input_changes_made_later():
    s = make("nop\nnop\nnop\n", outputs_init=False)
    s.step()
    s.set_input(4, 1)
    s.step()
    assert s.step_back() and s.step_back()
    assert s.pin_view()[0] >> 4 & 1 == 0
    assert s.input_pins() == 0 and s.input_levels == 0


def test_input_edges_for_drivers_and_stepping_matches_timeline():
    from pio_sim.engine import Pattern
    s = make("nop", outputs_init=False)
    s.set_driver(2, Wave(8))
    assert s.input_edges(2, 0, 16) == [(0, 0), (4, 1), (8, 0), (12, 1), (16, 0)]
    s.set_driver(3, Pattern("0110", 4, start=4, idle=0))
    assert s.input_edges(3, 0, 24) == [(0, 0), (8, 1), (16, 0)]
    assert s.drivers.keys() == {2, 3}
    s.clear_driver(2)
    assert 2 not in s.drivers


def test_reset_keeps_current_inputs_as_baseline():
    s = make("nop", outputs_init=False)
    s.set_input(7, 1)
    s.reset()
    assert s.pin_view()[0] >> 7 & 1 == 1 and s.input_levels == 1 << 7


# -- written values: what the program wrote to a pin survives while the pin is an input -------- #


def pin0(s):
    """[(direction, level)] of GPIO0 for every cycle so far."""
    return [(t.dirs & 1, t.pins & 1) for t in s.sm.trace]


def test_open_drain_drives_low_again_after_release():
    s = make("set pins, 0\nset pindirs, 0\nnop\nset pindirs, 1\nnop", set_count=1)
    s.set_input(0, 1)  # external pull-up
    s.run_cycles(5)
    assert pin0(s) == [(1, 0), (0, 1), (0, 1), (1, 0), (1, 0)]


def test_open_drain_with_side_set_pindirs():
    s = make(".side_set 1 pindirs\nset pins, 0 side 0\nnop side 1\nnop side 0 [1]\nnop side 1", outputs_init=False)
    s.set_input(0, 1)
    s.run_cycles(5)
    assert pin0(s) == [(0, 1), (1, 0), (0, 1), (0, 1), (1, 0)]


def test_value_written_while_input_appears_once_the_pin_is_an_output():
    for write in ("set pins, 1", "mov pins, ~null", ".word 0x6001"):  # 0x6001 = out pins, 1
        s = make(f"{write}\nnop\nset pindirs, 1\nnop", outputs_init=False, init_osr=1)
        s.run_cycles(4)
        assert pin0(s) == [(0, 0), (0, 0), (1, 1), (1, 1)], write
    s = make(".side_set 1\nnop side 1\nset pindirs, 1 side 1", outputs_init=False)
    s.run_cycles(2)
    assert pin0(s) == [(0, 0), (1, 1)]


def test_stalled_out_does_not_latch_the_input_level():
    s = make("out pins, 1\nset pindirs, 1\nnop", outputs_init=False, autopull=True)
    s.set_input(0, 1)
    s.run_cycles(3)  # stalled on an empty FIFO with the pin externally high
    s.sm.push_tx(0)
    s.run_cycles(4)
    assert pin0(s)[-1] == (1, 0)


def test_step_back_restores_the_written_value_of_an_input():
    s = make("set pins, 1\nset pins, 0\nnop", outputs_init=False)
    s.run_cycles(2)
    assert s.block.state.output_values & 1 == 0
    s.step_back()
    assert s.block.state.output_values & 1 == 1


def test_mov_pins_uses_the_out_mapping():
    s = make("set x, 31\nmov pins, x\nnop", out_base=8, out_count=2)
    s.run_cycles(3)
    assert [t.pins for t in s.sm.trace] == [0, 0x300, 0x300]


@pytest.mark.parametrize("src, cfg", [
    ("set pins, 31", dict(set_base=30, set_count=5)),
    ("out pins, 5", dict(out_base=30, out_count=5, init_osr=31)),
    ("mov pins, x", dict(out_base=30, out_count=5, init_x=0xFFFFFFFF)),
    (".side_set 5\nnop side 31", dict(sideset_base=30)),
])
def test_output_pins_wrap_past_gpio31(src, cfg):
    s = make(src, **cfg)
    assert s.sm.state.pin_directions & 0xC0000007 == 0xC0000007  # mapped pins start as outputs
    s.step()
    assert s.sm.state.pin_values == 0xC0000007


@pytest.mark.parametrize("src, cfg", [
    ("set pindirs, 21", dict(set_base=30, set_count=5)),
    ("out pindirs, 5", dict(out_base=30, out_count=5, init_osr=21)),
    (".side_set 5 pindirs\nnop side 21", dict(sideset_base=30)),
])
def test_pin_directions_wrap_past_gpio31(src, cfg):
    s = make(src, outputs_init=False, **cfg)
    s.step()
    assert s.sm.state.pin_directions == 0x40000005  # 0b10101 from GPIO30: pins 30, 0 and 2


def test_out_stalled_on_autopull_leaves_the_pins_alone():
    s = make("out pindirs, 4", out_base=30, out_count=4, autopull=True, outputs_init=False)
    s.step()
    assert s.sm.trace[-1].stalled and s.sm.state.pin_directions == 0


# -- OUT EXEC and MOV EXEC ------------------------------------------------------------------ #


@pytest.mark.parametrize("src, cfg", [
    ("out exec, 16", dict(init_osr=0xE225)),  # set x, 5 [2]
    ("mov exec, y", dict(init_y=0xE225)),
])
def test_exec_runs_the_supplied_instruction_without_moving_the_pc(src, cfg):
    s = make(f"nop\n{src}\nnop", **cfg)
    s.step()
    s.step()
    assert s.sm.state.program_counter == 2 and s.sm.exec_opcode == 0xE225 and s.sm.state.x_register == 0
    assert s.sm.current_instruction().text == "set x, 5 [2]" and s.sm.current_instruction().addr == 1
    s.step()
    assert s.sm.state.program_counter == 2 and s.sm.exec_opcode is None and s.sm.state.x_register == 5
    assert s.sm.active_instruction().text == "set x, 5 [2]" and s.sm.delay_left == 2
    s.run_cycles(3)
    assert [s.sm.entry_text(t) for t in s.sm.trace] == [
        "nop", src, "exec: set x, 5 [2]", "exec: set x, 5 [2]", "exec: set x, 5 [2]", "nop"]
    assert [(t.pc, t.delay) for t in s.sm.trace] == [(0, 0), (1, 0), (1, 0), (1, 1), (1, 2), (2, 0)]


def test_delay_on_exec_comes_before_the_supplied_instruction():  # as on an RP2040, unlike its datasheet
    s = make("mov exec, y [2]\nnop", init_y=0xE125)  # set x, 5 [1]
    s.step()
    assert s.sm.delay_left == 2 and s.sm.active_instruction().text == "mov exec, y [2]"
    s.run_cycles(5)
    assert [(s.sm.entry_text(t), t.delay, t.x) for t in s.sm.trace] == [
        ("mov exec, y [2]", 0, 0), ("mov exec, y [2]", 1, 0), ("mov exec, y [2]", 2, 0),
        ("exec: set x, 5 [1]", 0, 5), ("exec: set x, 5 [1]", 1, 5), ("nop", 0, 5)]


def test_exec_applies_side_set_and_output_mapping():
    # .side_set 1 opt: "set pins, 1 side 1" supplied by "out exec, 16 side 0"
    s = make(".side_set 1 opt\nout exec, 16 side 0\nnop", init_osr=0xF801, set_base=3, sideset_base=7)
    s.run_cycles(3)
    assert [t.pins for t in s.sm.trace] == [0, 0x88, 0x88]


def test_exec_stalls_until_the_supplied_instruction_completes_and_steps_back():
    s = make(".side_set 1\nout exec, 16 side 0\nset x, 1 side 0", init_osr=0x30A0)  # wait 1 pin, 0 side 1
    s.sm.config.outputs_init = False
    s.reset()
    s.run_cycles(4)
    assert [t.stalled for t in s.sm.trace] == [False, True, True, True]
    assert s.sm.exec_opcode == 0x30A0 and s.sm.state.program_counter == 1  # still waiting, side-set intact
    s.step_back()
    s.step_back()
    s.step_back()
    s.step_back()
    assert s.clock == 0 and s.sm.exec_opcode is None
    s.set_input(0, 1)
    s.run_cycles(3)
    assert s.sm.state.x_register == 1 and not any(t.stalled for t in s.sm.trace)


def test_exec_can_jump():
    s = make("out exec, 16\nnop\nnop", init_osr=0x0002)
    s.run_cycles(2)
    assert s.sm.state.program_counter == 2


def test_breakpoint_waits_for_the_supplied_instruction():
    s = make("out exec, 16\nnop\nnop", init_osr=0xE025)
    assert s.run_cycles(10, breakpoints={1}) == "breakpoint"
    assert s.clock == 2 and s.sm.state.x_register == 5


# -- input delay --------------------------------------------------------------------------- #


@pytest.mark.parametrize("cfg, late", [({}, 3), (dict(sync_bypass=1), 1), (dict(sync_bypass=2), 3)])
@pytest.mark.parametrize("src, done, sooner", [
    ("mov x, pins", lambda s: s.sm.state.x_register & 1, 0),
    ("in pins, 1", lambda s: s.sm.state.input_shift_register.contents, 0),
    ("wait 1 pin, 0\nnop", lambda s: s.sm.state.program_counter == 1, 0),
    ("wait 1 gpio, 0\nnop", lambda s: s.sm.state.program_counter == 1, 1),
    ("again: jmp pin, seen\njmp again\nseen: nop", lambda s: s.sm.state.program_counter == 2, 1),
])
def test_input_delay_of_outside_signals(src, done, sooner, cfg, late):
    s = make(src, outputs_init=False, **cfg)
    s.run_cycles(10)
    s.set_input(0, 1)  # from cycle 10 on
    while not done(s):
        assert s.step() and s.clock < 30
    assert s.sm.trace[-1].clock == 10 + late - sooner
    assert [t.pins & 1 for t in s.sm.trace][9:11] == [0, 1]  # the pin itself is not late


@pytest.mark.parametrize("cfg, delay", [
    ({}, 4), (dict(sync_bypass=1), 2)])
@pytest.mark.parametrize("cycles", [0, 1, 2, 3, 6])
def test_input_delay_of_own_outputs(cycles, cfg, delay):
    s = make(f"set pins, 1 [{cycles}]\n" + "mov x, pins\n" * 8, **cfg)
    while not s.sm.state.x_register:
        assert s.step() and s.clock < 30
    assert s.sm.trace[-1].clock == max(delay, cycles + 1)


@pytest.mark.parametrize("cfg, delay", [({}, 3), (dict(sync_bypass=1), 1)])
def test_wait_gpio_and_jmp_pin_see_own_outputs_a_cycle_sooner(cfg, delay):
    for src in ("set pins, 1\nwait 1 gpio, 0\nnop", "set pins, 1\nagain: jmp pin, seen\njmp again\nseen: nop"):
        s = make(src, **cfg)
        while s.sm.current_instruction().text != "nop":
            assert s.step() and s.clock < 30
        assert s.sm.trace[-1].clock == delay


def test_input_delay_of_pin_directions_and_stepping_back():
    s = make("set pindirs, 0\n" + "mov x, pins\n" * 8)  # low output, high input
    s.set_input(0, 1)
    s.run_cycles(5)
    assert s.sm.state.x_register == 1
    for _ in range(2):
        s.step_back()
    s.run_cycles(1)
    assert s.clock == 4 and s.sm.state.x_register == 0
    s.run_cycles(1)
    assert s.sm.state.x_register == 1


def test_input_delay_shows_in_the_loopback_example():
    def received(**cfg):
        s = make(""".side_set 1
            out pins, 1 side 0 [1]
            in pins, 1 side 1 [1]""", sideset_base=1, shift_osr_right=False, shift_isr_right=False, autopull=True,
                 pull_threshold=8, autopush=True, push_threshold=8, **cfg)
        s.sm.tx_queue = [0xA5000000, 0]
        s.run_cycles(80)
        return s.sm.rx_log[0][1]
    assert received(sync_bypass=1) == 0xA5
    assert received() == 0xA5 >> 1  # each bit is read one bit late


def test_an_input_set_at_the_start_has_always_been_there():
    s = make("mov x, pins", outputs_init=False)
    s.set_input(0, 1)
    s.step()
    assert s.sm.state.x_register == 1


def test_history_and_trace_have_their_own_limits(monkeypatch):
    monkeypatch.setattr(engine, "MAX_HISTORY", 40)
    monkeypatch.setattr(engine, "MAX_TRACE", 80)
    s = make("in x, 32\npush")
    s.run_cycles(200)
    assert len(s.history) <= 40 and 40 < len(s.sm.trace) <= 80
    assert s.trimmed + len(s.sm.trace) == 200 and s.sm.trace[0].clock == s.trimmed
    n = len(s.history)
    while s.step_back():
        n -= 1
        assert s.sm.trace[-1].clock == s.clock - 1
    assert n == 0 and s.clock > 0 and s.sm.rx_log[-1][0] <= s.clock


def test_input_delay_of_earlier_versions_is_accepted_and_dropped():
    from pio_sim import simfile
    setup, problems = simfile.parse({"input_delay": "true", "sync_bypass": "0x3"})
    assert not problems and simfile.format_header(setup) == "; @sim sync_bypass=0x3"


# -- @sim header ------------------------------------------------------------------------- #


def test_sim_values_out_of_range_are_reported_and_ignored():
    from pio_sim import simfile
    bad = {"in_base": "32", "set_count": "6", "pull_threshold": "0", "push_threshold": "64", "out_base": "-1",
           "jmp_pin": "32", "start_pc": "99", "to_dict": "1", "drive40": "clock:8"}
    setup, problems = simfile.parse(bad)
    assert setup == simfile.SimSetup() and len(problems) == len(bad)


def test_apply_changes_touches_only_what_was_edited():
    from pio_sim import simfile
    setup = simfile.SimSetup({0: MachineSetup(SMConfig(out_base=5, jmp_pin=9), [1])}, {3: Wave(8)})
    old = {"out_base": "2", "tx": "[1]", "drive3": "clock:8"}
    problems = simfile.apply_changes(setup, old, {"out_base": "2", "tx": "[7, 8]", "set_count": "oops"})
    assert setup.tx == [7, 8] and setup.drivers == {}  # edited; removed
    assert setup.config == SMConfig(out_base=5, jmp_pin=9)  # unedited or unparsable: left alone
    assert len(problems) == 1


def test_negative_tx_word_round_trips():
    from pio_sim import simfile
    setup, _ = simfile.parse({"tx": "[-1]"})
    assert setup.tx == [0xFFFFFFFF] and "tx=[0xFFFFFFFF]" in simfile.format_header(setup)


def test_replace_header_leaves_the_rest_of_the_source_alone():
    from pio_sim.simfile import replace_header
    body = "\n; mine\n\n\n\nnop ; note\n\n\n\nset x, 1\n"
    once = replace_header(body, "; @sim out_base=1")
    assert once == "; @sim out_base=1\n" + body
    assert replace_header(once, "; @sim out_base=2") == "; @sim out_base=2\n" + body
    assert replace_header(once, "") == body


# -- stalls ------------------------------------------------------------------------------- #


def stalls(s):
    return [t.stalled for t in s.sm.trace]


def test_one_instruction_programs_show_stalls():
    s = make("out pins, 8", out_count=8, autopull=True, pull_threshold=8)
    s.run_cycles(3)
    assert stalls(s) == [True] * 3  # nothing to send
    s.sm.push_tx(0xAB)
    s.run_cycles(2)
    assert stalls(s)[3:] == [True, False] and s.sm.state.pin_values & 0xFF == 0xAB
    for src, late in (("pull block", 0), ("wait 1 gpio 3", 2)):
        s = make(src, outputs_init=False)
        s.run_cycles(2)
        s.sm.push_tx(1)
        s.set_input(3, 1)
        s.run_cycles(1 + late)
        assert stalls(s) == [True] * (2 + late) + [False], src
    s = make("push block")
    s.sm.auto_drain = False
    s.run_cycles(6)
    assert stalls(s) == [False] * 4 + [True] * 2


def test_jumping_to_itself_is_not_a_stall():
    s = make("out pc, 1\nnop", autopull=True, init_osr=0xFFFFFFFE)
    s.run_cycles(1)
    assert s.sm.state.program_counter == 0 and stalls(s) == [False]


def test_pull_ifempty_and_push_iffull_stall_in_one_instruction_programs():
    s = make("pull ifempty")
    s.run_cycles(2)
    s.sm.push_tx(7)
    s.run_cycles(2)
    assert stalls(s) == [True, True, False, False]  # waits for data, takes it, then has enough
    s = make("push iffull", init_isr=5)
    s.run_cycles(3)
    assert stalls(s) == [False] * 3


def test_instructions_that_can_stall_still_wrap():
    for src in ("push noblock", "pull noblock", "in x, 1", "wait 0 gpio 3"):
        s = make(f"nop\n.wrap_target\nnop\n{src}\n.wrap\nnop", outputs_init=False)
        s.run_cycles(6)
        assert [t.pc for t in s.sm.trace] == [0, 1, 2, 1, 2, 1], src


def test_autopull_refills_the_osr_during_a_delay():
    s = make("out x, 8 [3]", autopull=True, pull_threshold=8, init_osr=0x11)
    s.run_cycles(2)  # the OUT empties the OSR, with nothing to refill it, and the delay starts
    s.sm.push_tx(0x22)
    s.run_cycles(1)
    assert not s.sm.state.transmit_fifo and s.sm.state.output_shift_register.contents == 0x22
    s.run_cycles(2)
    assert stalls(s) == [False] * 5 and s.sm.state.x_register == 0x22


def test_stall_conditions_agree_with_the_emulator():
    """Away from self-loops the emulator's PC stands still exactly when an instruction stalls."""
    sources = ["pull", "pull noblock", "pull ifempty", "push", "push noblock", "push iffull", "out x, 8",
               "in x, 8", "in x, 32", "wait 1 gpio 3", "wait 0 pin 3", "set x, 1", "mov x, y"]
    seen = set()
    for src in sources:
        for auto in (False, True):
            for tx in (0, 2):
                s = make(f"nop\n{src}\n{src}\nnop", outputs_init=False, autopull=auto, autopush=auto,
                         pull_threshold=8, push_threshold=8)
                s.sm.auto_drain = False
                s.set_driver(3, Wave(6))
                for i in range(tx):
                    s.sm.push_tx(i)
                for _ in range(40):
                    pc = s.sm.state.program_counter
                    s.step()
                    stood_still = s.sm.state.program_counter == pc
                    assert s.sm.trace[-1].stalled == stood_still, (src, auto, tx, s.clock)
                    seen.add((src, stood_still))
    assert {src for src, still in seen if still} >= {"pull", "push", "out x, 8", "in x, 8", "wait 1 gpio 3", "wait 0 pin 3"}


# -- clock drivers ------------------------------------------------------------------------ #


def test_clock_driver_keeps_odd_periods():
    assert [Wave(5).level(c) for c in range(10)] == [0, 0, 0, 1, 1] * 2
    assert [Wave(3).level(c) for c in range(6)] == [0, 0, 1] * 2
    assert [Wave(4).level(c) for c in range(8)] == [0, 0, 1, 1] * 2


def test_clock_driver_edges_match_its_levels():
    for period in range(1, 10):
        for phase in range(12):
            w = Wave(period, phase)
            for t0 in range(12):
                changes = [t for t in range(t0 + 1, t0 + 30) if w.level(t) != w.level(t - 1)]
                assert w.edges(t0, t0 + 29) == changes, (period, phase, t0)


# -- settings, IRQ flags and controls ------------------------------------------------------- #


def change(s, **settings):
    s.sm.configure(replace(s.sm.config, **settings))


def test_clock_divider():
    s = make("set pins, 1 [1]\nset pins, 0\n", clock_divider=2.5)
    s.run_cycles(30)
    # The fractional part takes effect from the third period on: 2, 2, 3, 2, 3, ...
    assert [t.clock for t in s.sm.trace if not t.idle] == [0, 2, 4, 7, 9, 12, 14, 17, 19, 22, 24, 27, 29]
    assert pin_edges(s)[:4] == [(0, 1), (4, 0), (7, 1), (12, 0)]
    assert [(t.delay, t.delay_total) for t in s.sm.trace[:4]] == [(0, 1), (0, 1), (1, 1), (1, 1)]


def test_joined_fifos():
    s = make("nop", fifo_join="tx")
    assert all(s.sm.push_tx(n) for n in range(8)) and not s.sm.push_tx(8)
    assert (s.sm.tx_depth, s.sm.rx_depth) == (8, 0)
    s = make("in null, 32", fifo_join="rx", autopush=True)
    s.sm.auto_drain = False
    s.run_cycles(10)
    assert len(s.sm.state.receive_fifo) == 8 and s.sm.trace[-1].stalled


def test_mov_status():
    s = make("mov x, status\n", status_sel=0, status_n=2)
    s.step()
    assert s.sm.state.x_register == 0xFFFFFFFF
    s.sm.push_tx(1)
    s.sm.push_tx(1)
    s.step()
    assert s.sm.state.x_register == 0


def test_out_sticky_ends_the_effect_of_a_side_set():
    src = ".side_set 1 opt\nset pins, 0\nnop side 1\nnop\nnop\n"
    plain, sticky = make(src), make(src, out_sticky=True)
    for s in (plain, sticky):
        s.run_cycles(4)
    assert [t.pins & 1 for t in plain.sm.trace] == [0, 1, 1, 1]
    assert [t.pins & 1 for t in sticky.sm.trace] == [0, 1, 0, 0]


def test_inline_out_en():
    s = make("out pins, 2\n", out_count=1, inline_out_en=True, out_en_sel=1, init_osr=0b10_01_11)
    s.run_cycles(3)
    assert [t.pins & 1 for t in s.sm.trace] == [1, 1, 0]


def test_settings_change_from_the_current_cycle_and_are_undone_by_stepping_back():
    s = make("set pins, 1\nset pins, 0\n", outputs_init=False)
    s.block.state = replace(s.block.state, pin_directions=3)
    s.run_cycles(2)
    change(s, set_base=1, clock_divider=2, init_x=9)
    s.run_cycles(3)
    assert [t.pins & 3 for t in s.sm.trace] == [1, 0, 2, 2, 0] and s.clock == 5
    while s.clock > 2:
        s.step_back()
    assert s.sm.config.set_base == 1  # made at clock 2, so it is still there
    s.step_back()
    c = s.sm.config
    assert (c.set_base, c.clock_divider, c.init_x) == (0, 1, 9)  # but what is for the next reset stays
    s.run_cycles(3)
    assert [t.pins & 3 for t in s.sm.trace] == [1, 0, 1, 0]


def test_sync_bypass_can_change_while_running():
    s = make("in pins, 1\n", outputs_init=False)
    s.run_cycles(5)
    s.set_input(0, 1)
    assert s.sm.visible_pins(0x4001) == 0
    s.step()
    change(s, sync_bypass=1)
    assert s.sm.visible_pins(0x4001) == 1
    s.step_back()
    assert s.sm.config.sync_bypass == 0 and s.sm.visible_pins(0x4001) == 0


def test_joining_the_fifos_empties_them():
    s = make("nop")
    s.sm.push_tx(1)
    s.step()
    change(s, fifo_join="tx")
    s.step()
    assert not s.sm.state.transmit_fifo and s.sm.tx_depth == 8


def test_irq_flags_by_hand():
    s = make("wait 1 irq 2\nirq wait 6\nset x, 1\n")
    s.run_cycles(3)
    assert s.sm.trace[-1].stalled
    s.set_irq_flag(2, True)
    s.run_cycles(3)
    assert s.irq_flags == 1 << 6 and s.sm.trace[-1].stalled and s.sm.trace[-1].irq == 1 << 6
    s.set_irq_flag(6, False)
    s.run_cycles(3)
    assert s.sm.state.x_register == 1
    while s.clock > 4:
        s.step_back()
    assert s.irq_flags == 0


def test_stop_and_start():
    s = make("set x, 1 [3]\nset x, 2\n")
    s.run_cycles(2)
    s.sm.set_running(False)
    s.run_cycles(5)
    assert s.sm.delay_left == 2 and {t.idle for t in s.sm.trace[2:]} == {"stopped"}
    s.sm.set_running(True)
    s.step()
    assert (s.sm.trace[-1].delay, s.sm.trace[-1].delay_total) == (2, 3)


def test_instruction_by_hand_leaves_the_program_as_it_was():
    s = make("set x, 1 [3]\nset x, 2\n")
    s.run_cycles(2)
    s.sm.execute(assemble_instruction("set y, 7 [5]", s.sm.program))
    assert s.sm.current_instruction().text == "set y, 7 [5]"
    s.step()
    assert s.sm.state.y_register == 7 and s.sm.entry_text(s.sm.trace[-1]) == "manual: set y, 7 [5]"
    s.step()
    assert (s.sm.trace[-1].pc, s.sm.trace[-1].delay, s.sm.trace[-1].delay_total) == (0, 2, 3)


def test_irq_wait_by_hand_is_what_the_machine_waits_for():
    s = make("set x, 1 [3]\nset x, 2\n")
    s.run_cycles(2)
    s.sm.execute(assemble_instruction("irq wait 1", s.sm.program))
    s.run_cycles(3)
    assert s.sm.trace[-1].stalled and s.sm.entry_text(s.sm.trace[-1]) == "manual: irq wait 1"
    s.set_irq_flag(1, False)
    s.run_cycles(3)
    e = s.sm.trace[-1]
    assert (e.manual, e.pc, e.delay_total) == (False, 0, 3) and e.delay


def test_jumping_by_hand_gets_a_halted_program_going():
    s = make("jmp 1\njmp 1\n")
    s.sm.set_register("y", 5)
    s.sm.execute(assemble_instruction(".word 5", s.sm.program))  # jmp 5, which is outside of the program
    s.run_cycles(3)
    assert s.halted
    s.sm.execute(assemble_instruction("jmp 0", s.sm.program))
    assert s.run_cycles(3) == "done" and s.sm.state.program_counter == 1


def test_restart_keeps_the_pc():
    s = make("in y, 4\nset x, 3 [9]\nnop\n")
    s.run_cycles(4)
    s.sm.restart()
    s.step()
    st = s.sm.state
    assert (st.program_counter, st.x_register, st.delay_cycles, st.input_shift_register.counter) == (2, 3, 0, 0)
    assert s.sm.trace[-1].idle == "restarting"


def test_step_instruction():
    s = make("set x, 1 [2]\nset x, 2\n", clock_divider=3)
    s.step()
    assert s.step_instruction() and s.sm.state.x_register == 2 and s.clock == 12
    s = make("nop [31]\n", clock_divider=60000)
    assert not s.step_instruction(1000) and s.clock == 1000
    s.sm.set_running(False)
    assert s.step_instruction() and s.clock == 1001


def test_breakpoints_wait_for_the_clock_divider():
    s = make("nop\nset x, 1\n", clock_divider=4)
    assert s.run_cycles(20, {1}) == "breakpoint" and s.clock == 4


@pytest.mark.parametrize(
    "text, opcode",
    [
        ("set x, 5 side 1", 0xF025),
        ("jmp loop side 0", 0x0001),
        ("out pins, N side 1 ; note", 0x7003),
        ("0xE021", 0xE021),
        (".word 1", 1),
    ],
)
def test_assemble_instruction(text, opcode):
    program = assemble(".side_set 1\n.define N 3\nnop side 1\nloop: nop side 1").program
    assert assemble_instruction(text, program) == opcode


@pytest.mark.parametrize("text", ["", "; x", "bogus", "jmp 9", ".wrap", "0x10000", "set x"])
def test_assemble_instruction_reports_problems(text):
    with pytest.raises(AsmError):
        assemble_instruction(text, assemble("nop").program)


def test_new_settings_in_the_header():
    text = {"clock_divider": "15.624", "fifo_join": "RX", "status_n": "4", "out_sticky": "true", "status_sel": "1"}
    setup, problems = simfile.parse(text)
    c = setup.config
    assert not problems and (c.clock_divider, c.fifo_join, c.status_n, c.out_sticky) == (15.625, "rx", 4, True)
    header = simfile.format_header(setup)
    assert "clock_divider=15.625" in header and "fifo_join=rx" in header
    assert simfile.parse(assemble(header + "\nnop").sim_directives) == (setup, [])
    bad = {"clock_divider": "0.5", "fifo_join": "both", "status_n": "16", "out_en_sel": "32"}
    setup, problems = simfile.parse(bad)
    assert len(problems) == 4 and setup.config == SMConfig()
    assert len(simfile.parse({"clock_divider": "nan"})[1]) == 1


def test_warnings_about_joined_fifos_and_status():
    s = make("pull\npush\nmov x, status\npull noblock\n", fifo_join="rx", autopull=True)
    assert [line for line, _ in s.sm.config_warnings()] == [0, 1, 3]
    change(s, fifo_join="tx", autopull=False, autopush=True, status_n=1)
    assert [line for line, _ in s.sm.config_warnings()] == [0, 2]


def test_stepping_back_through_anything():
    """Whatever is done in between steps, stepping back restores each cycle, and the trace agrees with the state."""
    r = random.Random(5)
    for _ in range(60):
        ops = [r.choice([0xE021, 0xE342, 0xC021, 0xC042, 0x2041, 0x80A0, 0x8020, 0x6028, 0x60F0, 0x4061, 0xA305,
                         0x0000 | r.randrange(4), r.randrange(0x10000)]) for _ in range(6)]
        ops[-1] = 0x0000
        s = make("nop\n" * 6, clock_divider=r.choice([1, 1, 2, 2.5]))
        s.sm.program = Program(
            [engine.Instruction(i, op, i + 1, engine.disassemble(op)) for i, op in enumerate(ops)], wrap_top=5)
        s.reset()
        s.sm.tx_queue = [r.getrandbits(32) for _ in range(9)]
        seen = []
        for _ in range(80):
            k = r.randrange(14)
            if k == 0:
                s.sm.set_running(not s.sm.enabled)
            elif k == 1:
                s.sm.restart()
            elif k == 2:
                s.sm.execute(r.choice([0xE043, 0xC022, 0x80A0, 0x0003, 0x60F0, 0xC042, 0xA0E1]))
            elif k == 3:
                change(s, **r.choice([dict(fifo_join=r.choice(["none", "tx", "rx"])), dict(set_base=r.randrange(9)),
                                      dict(clock_divider=r.choice([1, 2, 3.25])), dict(sync_bypass=r.randrange(9)),
                                      dict(autopull=r.random() < 0.5, out_sticky=r.random() < 0.5)]))
            elif k in (4, 5):
                s.set_irq_flag(r.randrange(4), r.random() < 0.3)
            before = (s.block.state, s.sm.config, s.sm.tx_pos, len(s.sm.trace))
            if s.halted or not s.step():
                break
            seen.append(before)
            e = s.sm.trace[-1]
            assert (e.x, e.irq, e.clock) == (s.sm.state.x_register, s.irq_flags, s.clock - 1)
            assert 0 <= e.delay <= e.delay_total
            s.sm.entry_text(e), s.sm.active_instruction(), s.sm.current_instruction(), s.sm.delay_total
        for state, config, tx_pos, length in reversed(seen):
            assert s.step_back()
            assert (s.block.state, s.sm.config, s.sm.tx_pos, len(s.sm.trace)) == (state, config, tx_pos, length)


# -- several state machines ------------------------------------------------------------------- #


def load(src):
    """A session for a source file, as the window makes it."""
    res = assemble(src)
    setup, problems = simfile.parse(res.sim_directives)
    res = link(res, setup)
    assert res.ok and not problems, (res.errors, problems)
    s = Session(res.program)
    s.load(setup.machines, res.machines)
    s.load_inputs(setup.static_inputs, setup.drivers)
    return s


UARTS = """
; @sim out_base=0 sideset_base=0 tx=[0x55, 0xC3]
; @sim sm=2 program=rx in_base=0 autopush=true push_threshold=8 outputs_init=false
.program tx
.side_set 1 opt
    pull       side 1 [7]
    set x, 7   side 0 [7]
bitloop:
    out pins, 1
    jmp x-- bitloop   [6]
.program rx
    wait 1 pin 0
    wait 0 pin 0
    set x, 7 [10]
bitloop:
    in pins, 1
    jmp x-- bitloop [6]
"""


def test_two_state_machines_with_their_own_programs():
    s = load(UARTS)
    a, b = s.machines
    assert (a.number, b.number, a.program.offset, b.program.offset) == (0, 2, 0, 4)
    s.run_cycles(200)
    assert [v >> 24 for _, v in b.rx_log] == [0x55, 0xC3] and not a.rx_log
    assert len(a.trace) == len(b.trace) == 200
    assert {t.pc for t in b.trace} == {4, 5, 6, 7, 8} and b.entry_text(b.trace[-1]) == "wait 0 pin 0"
    states = (a.state, b.state)
    s.run_cycles(20)
    for _ in range(20):
        s.step_back()
    assert (a.state, b.state) == states
    s.selected = 2
    assert s.sm is b
    while s.clock:
        s.step_back()
    assert not b.rx_log and not b.trace


def test_state_machines_share_a_program_and_the_irq_flags():
    s = load("; @sim set_base=0\n; @sim sm=1 set_base=1\n"
             "irq 4 rel\nwait 1 irq 4 rel\nset pins, 1\nself: jmp self\n")
    assert len(s.memory) == 4 and s.machines[0].program is s.machines[1].program
    s.run_cycles(6)
    assert s.pin_view()[0] == 3 and s.irq_flags == 0
    assert [t.irq for t in s.machines[0].trace[:2]] == [0x30, 0]


def test_start_pc_counts_from_the_start_of_the_program():
    s = load("; @sim start_pc=1\n.program a\n.origin 5\nset x, 1\nset x, 2\n")
    s.step()
    assert s.sm.trace[0].pc == 6 and s.sm.state.x_register == 2


def test_halts_name_the_state_machine_and_also_occur_between_programs():
    s = load("; @sim sm=1 program=b\n.program a\nself: jmp self\n.program b\n.origin 3\nset x, 2\nmov pc, x\n")
    assert s.run_cycles(10) == "halted"
    assert s.halted == "SM1: PC 2 is outside the program (3..4)" and s.clock == 2
    s = load("; @sim sm=1 program=b\n.program a\nself: jmp self\n.program b\n.origin 3\nset x, 0\nmov pc, x\n")
    assert s.run_cycles(10) == "done"  # into the other program
    assert s.machines[1].current_instruction().text == "jmp 0"


def test_settings_of_one_state_machine_and_those_for_all():
    s = load("; @sim sm=1 set_base=3\nset pins, 1\nset pins, 0\n")
    s.run_cycles(3)
    a, b = s.machines
    b.configure(replace(b.config, set_base=5, sync_bypass=2))
    assert (a.config.set_base, a.config.sync_bypass, b.config.set_base) == (0, 2, 5)
    s.step()
    s.step_back()
    s.step_back()
    assert (a.config.sync_bypass, b.config.sync_bypass, b.config.set_base) == (0, 0, 3)
    b.set_running(False)
    s.step()
    assert (a.trace[-1].idle, b.trace[-1].idle) == ("", "stopped")


def test_a_setting_at_the_start_keeps_the_others_stopped():
    s = load("; @sim sm=1\nnop\n")
    s.machines[0].set_running(False)
    s.machines[1].configure(replace(s.machines[1].config, in_base=1))
    assert [m.enabled for m in s.machines] == [False, True]


def test_breakpoint_of_any_state_machine():
    s = load("; @sim sm=1 program=b\n.program a\nself: jmp self\n.program b\nnop [3]\nnop\n")
    assert s.run_cycles(20, {2}) == "breakpoint" and s.clock == 4


def test_loading_keeps_what_a_state_machine_was_told():
    s = load("; @sim sm=1\nnop\n")
    s.machines[1].auto_feed = False
    one = s.machines[1]
    s.selected = 1
    s.load({n: m.setup() for n, m in ((m.number, m) for m in s.machines)}, {m.number: m.program for m in s.machines})
    assert s.machines[1] is one and not one.auto_feed and s.sm is one
    s.load({0: MachineSetup()}, {0: one.program})
    assert len(s.machines) == 1 and s.selected == 0


def test_link_reports_what_is_missing_or_unused():
    def diagnostics(src):
        res = assemble(src)
        res = link(res, simfile.parse(res.sim_directives)[0])
        return res, [(d.severity, d.line) for d in res.diagnostics]

    src = ".program a\nnop\n.program b\nbogus\n"
    res, found = diagnostics(src)
    assert res.ok and found == [("warning", 3), ("warning", 4)] and len(res.program) == 1
    res, found = diagnostics("; @sim sm=1 program=b\n" + src)
    assert not res.ok and found == [("error", 5)] and [len(p) for p in res.machines.values()] == [1, 0]
    res, found = diagnostics("; @sim sm=1 program=c\n.program a\nnop\n")
    assert not res.ok and "no program 'c'" in res.errors[0].message
    res, found = diagnostics("; @sim program=b\n.program a\nbogus\n.program b\nnop\nnop\n")
    assert res.ok and len(res.program) == 2
    many = "nop\n" * 17
    res, found = diagnostics(f"; @sim sm=1 program=b\n.program a\n{many}.program b\n{many}")
    assert not res.ok and "34 instructions" in res.errors[0].message
    assert diagnostics("% c {\nnop")[0].errors


def test_header_with_several_state_machines_round_trips():
    header = ("; @sim out_base=2 sync_bypass=0x3\n; @sim tx=[0x1] inputs=0x8 drive4=clock:8\n"
              "; @sim sm=1 program=b in_base=4\n; @sim sm=1 tx=[0x5, 0x6]\n; @sim sm=3")
    setup, problems = simfile.parse(assemble(header + "\nnop").sim_directives)
    assert not problems and simfile.format_header(setup) == header
    assert setup.machines[1].tx == [5, 6] and setup.machines[3].config.sync_bypass == 3
    assert simfile.replace_header(header + "\nnop\n", "") == "nop\n"


def test_problems_in_lines_for_other_state_machines():
    problems = simfile.parse({"4.sm": "4", "4.tx": "[1]", "1.sm": "1", "1.inputs": "1", "1.status_n": "99", "1.x": "1"})[1]
    assert [p.split(":")[0] for p in problems] == [
        "@sim sm=4", "@sim sm=1 inputs=1", "@sim sm=1 status_n=99", "@sim sm=1"
    ]


def test_apply_changes_adds_and_removes_state_machines():
    setup = simfile.SimSetup()
    simfile.apply_changes(setup, {}, {"1.sm": "1", "1.program": "b", "sync_bypass": "4"})
    assert setup.machines[1].program == "b" and setup.machines[1].config.sync_bypass == 4
    simfile.apply_changes(setup, {"1.sm": "1", "1.program": "b", "sync_bypass": "4"}, {"1.sm": "1"})
    assert setup.machines[1] == MachineSetup()
    simfile.apply_changes(setup, {"1.sm": "1", "1.tx": "[1]"}, {})
    assert list(setup.machines) == [0]


def test_controls_reach_the_state_machine_they_are_for():
    s = load("; @sim sm=1 tx=[5]\npull\nset x, 1\nself: jmp self\n")
    a, b = s.machines
    s.run_cycles(4)
    assert (a.state.program_counter, b.state.program_counter) == (0, 2)
    assert b.state.output_shift_register.contents == 5
    b.execute(assemble_instruction("set y, 3", b.program))
    s.step()
    assert (a.state.y_register, b.state.y_register) == (0, 3)
    b.set_running(False)
    assert (a.enabled, b.enabled) == (True, False)
    a.push_tx(9)
    s.step()
    assert a.state.output_shift_register.contents == 9 and b.state.output_shift_register.contents == 5


def test_a_setting_changed_in_a_run_is_for_one_state_machine():
    s = load("; @sim set_base=0\n; @sim sm=1 set_base=3\nset pins, 0\nset pins, 1\n")
    s.run_cycles(3)
    b = s.machines[1]
    b.configure(replace(b.config, set_base=5))
    s.step()
    assert s.block.state.output_values == 1 << 0 | 1 << 5


def test_starting_all_puts_them_in_step():
    s = load("; @sim clock_divider=3\n; @sim sm=1 clock_divider=3\nset x, 1\nset x, 2\n")
    a, b = s.machines
    s.run_cycles(1)
    b.set_running(False)
    b.configure(replace(b.config, clock_divider=2))
    s.run_cycles(3)
    b.configure(replace(b.config, clock_divider=3))
    s.run_cycles(4)
    s.start_all()
    at = s.clock
    s.run_cycles(10)
    ran = [[t.clock - at for t in m.trace[at:] if not t.idle] for m in (a, b)]
    assert ran == [[1, 4, 7], [1, 4, 7]]


def test_stopping_and_restarting_all():
    s = load("; @sim sm=2\nset x, 1 [5]\nset x, 2\n")
    s.run_cycles(3)
    s.stop_all()
    s.run_cycles(2)
    assert [m.trace[-1].idle for m in s.machines] == ["stopped"] * 2
    s.restart_all()
    s.start_all()
    assert [m.delay_left for m in s.machines] == [0, 0]
    for _ in range(3):
        s.step_back()
    assert [m.enabled for m in s.machines] == [True, True] and [m.delay_left for m in s.machines] == [4, 4]


def test_exports_have_every_state_machine():
    s = load("; @sim sm=2 program=b\n.program a\nirq set 3\nself: jmp self\n.program b\nset x, 5\nset pins, 1\n")
    s.run_cycles(3)
    vcd = s.to_vcd([0])
    assert "SM0_PC" in vcd and "$var wire 5 I SM2_PC $end" in vcd
    assert vcd.split("#0\n")[1].split("#3")[0].splitlines() == [
        "0!", "b1000 F", "b0 G", "b10 I", "#1", "1!", "b1 G", "b11 I", "#2", "b10 I"
    ]
    lines = s.to_csv().splitlines()
    assert len(lines) == 7 and lines[0] == "clock,cycles,sm,pc,instruction,x,y,gpio,stalled,irq,idle"
    assert lines[1] == '0,1,0,0,"irq set 3",0,0,0x00000000,0,0x08,'
    assert lines[2].startswith('0,1,2,2,"set x, 5",5,')


def test_identifiers_in_the_vcd_export_are_unique():
    s = load("; @sim sm=1\n; @sim sm=2\n; @sim sm=3\nnop\n")
    ids = [line.split()[3] for line in s.to_vcd().splitlines() if line.startswith("$var")]
    assert len(ids) == 37 == len(set(ids))


def test_examples_with_two_state_machines():
    from pio_sim.examples import EXAMPLES
    s = load(EXAMPLES["UART loopback (two state machines)"])
    s.run_cycles(300)
    assert [v >> 24 for _, v in s.machines[1].rx_log] == [0x55, 0x41]
    s = load(EXAMPLES["Ping-pong (IRQ flags)"])
    s.run_cycles(100)
    levels = [t.pins & 3 for t in s.sm.trace]
    turns = [v for i, v in enumerate(levels) if v and (i == 0 or levels[i - 1] != v)]
    assert turns[:6] == [1, 2, 1, 2, 1, 2] and 3 not in levels
