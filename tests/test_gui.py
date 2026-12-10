import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from pio_sim import theme as T
from pio_sim.engine import Pattern, Wave
from pio_sim.examples import EXAMPLES
from pio_sim.main_window import MainWindow


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    T.apply_theme(a)
    return a


@pytest.fixture
def win(app):
    w = MainWindow()
    w.show()
    yield w
    w._stop()
    w.editor.document().setModified(False)
    w.close()


def spin_events(app, ms=150):
    import time
    end = time.time() + ms / 1000
    while time.time() < end:
        app.processEvents()


def test_every_example_loads_and_steps(win):
    for name in EXAMPLES:
        win._load_example(name)
        assert win._last_res.ok, name
        for _ in range(30):
            win._step_once()
        assert not win.session.halted, name


def test_run_pause_and_speed(win, app):
    win.speed.setCurrentIndex(win.speed.count() - 1)  # Max
    win._toggle_run()
    assert win._running
    spin_events(app, 250)
    win._toggle_run()
    assert not win._running and win.session.clock > 100
    assert len(win.trace.model_._rows.__class__.__mro__) and win.trace.model_.rowCount() == len(win.session.trace)


def test_breakpoint_stops_run_and_continue_passes_it(win, app):
    win._load_example("Blink (FIFO-controlled)")
    line = win.session.program.instructions[3].line  # set pins, 1
    win.editor.breakpoint_lines.add(line)
    win._breakpoints_changed()
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    spin_events(app, 200)
    assert not win._running and win.session.state.program_counter == 3
    c = win.session.clock
    win._toggle_run()  # continue: must execute the bp instruction, then stop again next lap
    spin_events(app, 200)
    assert win.session.clock > c and win.session.state.program_counter == 3


def test_syntax_error_disables_run_and_marks_line(win):
    win.editor.setPlainText("set pins, 1\nbogus\n")
    win._assemble()
    assert not win._last_res.ok and not win.a_run.isEnabled()
    assert win.editor.diag_lines.get(2) == "error"
    win.editor.setPlainText("set pins, 1\nnop\n")
    win._assemble()
    assert win.a_run.isEnabled() and not win.editor.diag_lines


def test_input_toggle_fifo_push_bit_flip(win):
    win._load_example("UART receiver")
    win._toggle_input(5)
    assert win.session.input_levels == 1 << 5
    win.tx_entry.setText("0x1F")
    win._push_tx()
    assert list(win.session.state.transmit_fifo) == [0x1F]
    win._flip_bit("x", 3)
    assert win.session.state.x_register == 8


def test_drivers_via_ui_and_stop(win):
    win._load_example("Blink (FIFO-controlled)")
    win.session.set_driver(3, Wave(8))
    win._drive_requested(3, "none")
    assert 3 not in win.session.drivers


def test_config_change_resets_and_applies(win):
    win._load_example("SPI master (loopback)")
    win._step_once()
    win.config.autopush.setChecked(False)
    assert win.session.config.autopush is False and len(win.session.trace) == 0


def test_save_roundtrips_sim_header(win, tmp_path):
    win._load_example("UART receiver")
    path = tmp_path / "rx.pio"
    win.path = str(path)
    win._save()
    text = path.read_text()
    assert "@sim" in text and "drive0=bits:" in text
    win._load_source(text)
    d = win.session.drivers[0]
    assert isinstance(d, Pattern) and d.bits == "0100000101" and d.start == 20
    assert win.session.config.autopush and win.session.config.push_threshold == 8
    assert text.count("@sim") == text.count("; @sim")


def test_vcd_and_csv_export(win, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog
    win._load_example("Square wave (side-set)")
    win.session.run_cycles(64)
    out = tmp_path / "a.vcd"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), ""))
    win._export_vcd()
    assert "GPIO0" in out.read_text()
    out2 = tmp_path / "t.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(out2), ""))
    win._export_csv()
    assert out2.read_text().startswith("clock,cycles")


def test_gutter_shows_instruction_addresses(win):
    win._load_example("Blink (FIFO-controlled)")
    prog = win.session.program
    assert win.editor.addr_map == {i.line: i.addr for i in prog.instructions}
    assert len(set(win.editor.addr_map.values())) == len(prog)
    win.editor.grab()  # paints the gutter without error


def test_input_toggle_updates_pin_grid_hint_and_waveform_without_stepping(win, app):
    win._load_source("wait 1 gpio 3\nin pins, 4\npush\n")
    win.config.outputs_init.setChecked(False)
    win._refresh()
    assert "not met" in win.hint_lbl.text()
    clock0, steps0 = win.session.clock, len(win.session.trace)
    win._toggle_input(3)
    assert (win.session.clock, len(win.session.trace)) == (clock0, steps0)  # nothing executed
    assert win.pins.values >> 3 & 1 == 1                                    # grid already shows it
    assert "satisfied" in win.hint_lbl.text()
    assert 3 in win.wave.shown_pins()                                        # row appears at once
    win.wave.canvas.grab()                                                   # pending stub paints
    win._step_once()
    win._load_source("in pins, 4\npush\n")
    win._toggle_input(1); win._toggle_input(2)
    assert "0b0110" in win.hint_lbl.text()


def test_delay_state_chip_and_marker(win):
    win._load_source("set pins, 1 [3]\nnop\n")
    win._step_once()
    assert "DELAY 0/3" in win.status_chip.text() and win.editor.exec_delay
    assert "delaying after" in win.next_lbl.text()
    assert win.editor.exec_line == win.session.program.instructions[0].line   # marker stays on the delaying line
    win._step_once(); win._step_once(); win._step_once()
    assert "DELAY" not in win.status_chip.text() and not win.editor.exec_delay
    assert win.editor.exec_line == win.session.program.instructions[1].line


def test_breakpoint_not_hit_during_previous_instructions_delay(win, app):
    win._load_source("nop [4]\nnop\nnop\n")
    win.editor.breakpoint_lines.add(win.session.program.instructions[1].line)
    win._breakpoints_changed()
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run(); spin_events(app, 150)
    assert win.session.state.program_counter == 1 and win.session.delay_left == 0   # stopped after the delay finished
    assert win.session.clock == 5


def test_step_instruction_runs_through_delay(win):
    win._load_source("set pins, 1 [3]\nnop [2]\nnop\n")
    win._step_instruction()
    assert win.session.clock == 4 and win.session.delay_left == 0 and win.session.state.program_counter == 1
    win._step_once()                      # mid-delay of instruction 1
    assert win.session.delay_left == 2
    win._step_instruction()               # finishes that delay AND runs the next instruction
    assert win.session.clock == 8 and win.session.state.program_counter == 0


def test_pc_row_paints_delay_box_with_instruction_number(win):
    win._load_source("nop\nset pins, 1 [15]\n")
    win.session.run_cycles(20)
    win.wave.canvas.fit()
    win.wave.canvas.grab()  # exercises the label-fitting path without error
