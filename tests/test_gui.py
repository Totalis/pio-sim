import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QTextCursor, QTextDocument, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from pio_sim import simfile, theme as T
from pio_sim.engine import Pattern, Wave
from pio_sim.examples import EXAMPLES
from pio_sim.main_window import MainWindow
from pio_sim.widgets import format_pins, parse_pins


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    T.apply_theme(a)
    return a


@pytest.fixture
def prompts(monkeypatch):
    """Answer "discard" to the unsaved-changes prompt (it is modal and would hang the tests)
    and count how often it was asked."""
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(a) or QMessageBox.Discard)
    return asked


@pytest.fixture
def win(app, prompts):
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


def wait_until(app, condition, seconds=20):
    """Let the window work until ``condition()`` holds, however slow the machine is."""
    import time
    end = time.time() + seconds
    while not condition():
        assert time.time() < end, "timed out"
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
    wait_until(app, lambda: win.session.clock > 100)
    win._toggle_run()
    assert not win._running and win.session.clock > 100
    assert win.trace.model_.rowCount() == len(win.session.sm.trace)


def test_breakpoint_stops_run_and_continue_passes_it(win, app):
    win._load_example("Blink (FIFO-controlled)")
    line = win.session.sm.program.instructions[3].line  # set pins, 1
    win.editor.breakpoint_lines.add(line)
    win._breakpoints_changed()
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    wait_until(app, lambda: not win._running)
    assert win.session.sm.state.program_counter == 3
    c = win.session.clock
    win._toggle_run()  # continue: must execute the bp instruction, then stop again next lap
    wait_until(app, lambda: not win._running)
    assert win.session.clock > c and win.session.sm.state.program_counter == 3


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
    assert list(win.session.sm.state.transmit_fifo) == [0x1F]
    win._flip_bit("x", 3)
    assert win.session.sm.state.x_register == 8


def test_drivers_via_ui_and_stop(win):
    win._load_example("Blink (FIFO-controlled)")
    win.session.set_driver(3, Wave(8))
    win._drive_requested(3, "none")
    assert 3 not in win.session.drivers


def test_config_change_applies_without_a_reset(win):
    win._step_once()
    win.config.autopush.setChecked(True)
    assert win.session.sm.config.autopush and win.session.clock == 1
    assert "from clock 1" in win.status_msg.text()
    win._step_back()
    assert not win.session.sm.config.autopush and not win.config.autopush.isChecked()
    assert "undid" in win.status_msg.text()


def test_startup_settings_wait_for_a_reset(win):
    win._step_once()
    win.config.init_x.setValue(7)
    assert win.session.clock == 1 and win.session.sm.state.x_register == 0
    assert "next reset" in win.status_msg.text()
    win._reset()
    assert win.session.sm.state.x_register == 7
    win.config.init_x.setValue(8)  # nothing has run, so this can apply at once
    assert win.session.sm.state.x_register == 8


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
    assert win.session.sm.config.autopush and win.session.sm.config.push_threshold == 8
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
    prog = win.session.sm.program
    assert win.editor.addr_map == {i.line: i.addr for i in prog.instructions}
    assert len(set(win.editor.addr_map.values())) == len(prog)
    win.editor.grab()  # paints the gutter without error


def test_input_toggle_updates_pin_grid_hint_and_waveform_without_stepping(win, app):
    win._load_source("wait 1 gpio 3\nin pins, 4\npush\n")
    win.config.outputs_init.setChecked(False)
    win._refresh()
    assert "not met" in win.hint_lbl.text()
    clock0, steps0 = win.session.clock, len(win.session.sm.trace)
    win._toggle_input(3)
    assert (win.session.clock, len(win.session.sm.trace)) == (clock0, steps0)  # nothing executed
    assert win.pins.values >> 3 & 1 == 1                                    # grid already shows it
    assert "satisfied" in win.hint_lbl.text()
    assert 3 in win.wave.shown_pins()                                        # row appears at once
    win.wave.canvas.grab()                                                   # pending stub paints
    win._step_once()
    win._load_source("in pins, 4\npush\n")
    win._toggle_input(1); win._toggle_input(2)
    assert "0b0110" in win.hint_lbl.text()


def test_pin_roles_wrap_past_gpio31(win):
    win._load_source("; @sim set_base=30 set_count=3\nset pins, 7\n")
    assert [p for p, r in sorted(win.pins.roles.items()) if "S" in r] == [0, 30, 31]
    win._step_once()
    assert win.pins.values == 0xC0000001


def test_exec_is_shown_against_the_line_that_supplied_it(win):
    win._load_source("nop\nout exec, 16\nnop\n")
    win.config.autopull.setChecked(True)
    win.session.sm.push_tx(0xE225)  # set x, 5 [2]
    win._step_once()
    win._step_once()
    assert "exec from 1" in win.next_lbl.text() and "set x, 5 [2]" in win.next_lbl.text()
    assert win.editor.exec_line == 2
    win._step_once()
    assert "delaying after" in win.next_lbl.text() and "set x, 5 [2]" in win.next_lbl.text()
    assert win.editor.exec_line == 2
    model = win.trace.model_
    assert model.index(model.rowCount() - 1, 4).data() == "exec: set x, 5 [2]"
    win.wave.canvas.grab()  # paints the exec label


def test_in_base_setting_moves_the_pins_in_the_hint(win):
    win._load_source("in pins, 3\n")
    win.config.outputs_init.setChecked(False)
    win.config.in_base.setValue(30)
    win._toggle_input(30); win._toggle_input(0)
    assert win.session.sm.config.in_base == 30
    assert "GPIO0…GPIO30" in win.hint_lbl.text() and "0b101" in win.hint_lbl.text()
    win._load_source("; @sim in_base=30\nwait 1 pin, 2\n")
    assert win.config.in_base.value() == 30
    assert "GPIO0 =" in win.hint_lbl.text()
    win._load_source("; @sim in_base=30\nwait 1 gpio, 2\n")
    assert "GPIO2 =" in win.hint_lbl.text()  # absolute
    win._load_source("; @sim in_base=30\nmov x, pins\n")
    assert "GPIO29…GPIO30" in win.hint_lbl.text()


def test_input_delay_and_bypass_setting(win):
    c = win.config
    win._load_source("; @sim outputs_init=false sync_bypass=0xF1\nmov x, pins\n")
    assert c.sync_bypass.text() == "0, 4-7"
    win._step_once(); win._step_once()
    win._toggle_input(1)
    assert "0x00000000" in win.hint_lbl.text() and "input delay" in win.hint_lbl.text()
    for _ in range(3):
        win._step_once()
    assert "0x00000002" in win.hint_lbl.text() and "input delay" not in win.hint_lbl.text()
    c.sync_bypass.selectAll()
    QTest.keyClicks(c.sync_bypass, "1, 30-31")
    assert win.session.sm.config.sync_bypass == 0xC0000002
    QTest.keyClicks(c.sync_bypass, ", 99")  # not a pin: keeps the last good value
    assert win.session.sm.config.sync_bypass & 0xC0000002 == 0xC0000002
    QTest.keyClick(c.sync_bypass, Qt.Key_Return)
    assert "99" not in c.sync_bypass.text()


def test_sync_bypass_is_saved(win):
    win._load_source("mov x, pins\n")
    win.config.sync_bypass.setMask(0x3)
    win.config.changed.emit()
    setup = simfile.SimSetup()
    setup.machines[0].config = win.session.sm.config
    assert "@sim sync_bypass=0x3" in simfile.format_header(setup)


@pytest.mark.parametrize("text, mask", [("", 0), ("0", 1), ("0, 4-7", 0xF1), ("31", 1 << 31), ("0-31", 0xFFFFFFFF)])
def test_pin_lists(text, mask):
    assert parse_pins(text) == mask and format_pins(mask) == text


@pytest.mark.parametrize("text", ["32", "-1", "7-4", "a", "1-", "1 2"])
def test_bad_pin_lists(text):
    with pytest.raises(ValueError):
        parse_pins(text)


def test_waiting_for_an_irq_flag_stays_on_its_line(win):
    win._load_source("irq wait 1\nset x, 1\n")
    for _ in range(3):
        win._step_once()
    assert "irq wait 1" in win.next_lbl.text() and "PC 0" in win.next_lbl.text()
    assert "STALLED" in win.status_chip.text() and win.editor.exec_line == 1


def test_loopback_example_receives_what_it_sends(win):
    win._load_example("SPI master (loopback)")
    win.session.run_cycles(80)
    assert [v for _, v in win.session.sm.rx_log] == [0xA5, 0x3C]


def test_delay_state_chip_and_marker(win):
    win._load_source("set pins, 1 [3]\nnop\n")
    win._step_once()
    assert "DELAY 0/3" in win.status_chip.text() and win.editor.exec_delay
    assert "delaying after" in win.next_lbl.text()
    assert win.editor.exec_line == win.session.sm.program.instructions[0].line   # marker stays on the delaying line
    win._step_once(); win._step_once(); win._step_once()
    assert "DELAY" not in win.status_chip.text() and not win.editor.exec_delay
    assert win.editor.exec_line == win.session.sm.program.instructions[1].line


def test_breakpoint_not_hit_during_previous_instructions_delay(win, app):
    win._load_source("nop [4]\nnop\nnop\n")
    win.editor.breakpoint_lines.add(win.session.sm.program.instructions[1].line)
    win._breakpoints_changed()
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    wait_until(app, lambda: not win._running)
    assert win.session.sm.state.program_counter == 1 and win.session.sm.delay_left == 0   # stopped after the delay finished
    assert win.session.clock == 5


def test_step_instruction_runs_through_delay(win):
    win._load_source("set pins, 1 [3]\nnop [2]\nnop\n")
    win._step_instruction()
    assert win.session.clock == 4 and win.session.sm.delay_left == 0 and win.session.sm.state.program_counter == 1
    win._step_once()                      # mid-delay of instruction 1
    assert win.session.sm.delay_left == 2
    win._step_instruction()               # finishes that delay AND runs the next instruction
    assert win.session.clock == 8 and win.session.sm.state.program_counter == 0


def test_pc_row_paints_delay_box_with_instruction_number(win):
    win._load_source("nop\nset pins, 1 [15]\n")
    win.session.run_cycles(20)
    win.wave.canvas.fit()
    win.wave.canvas.grab()  # exercises the label-fitting path without error


# -- settings stored in the file ------------------------------------------------------------ #


def open_file(win, monkeypatch, path, text):
    path.write_text(text, encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    win._open()


def edit(win, text):
    """Replace the source the way typing does: assembled after the usual pause."""
    win.editor.setPlainText(text)
    assert win.asm_timer.isActive()
    win.asm_timer.stop()
    win._assemble()


def test_file_with_a_syntax_error_still_loads_and_keeps_its_own_settings(win, tmp_path, monkeypatch):
    win._load_example("SPI master (loopback)")  # settings that must not leak into the next file
    src = "; @sim out_base=5 out_count=8 tx=[0xCAFE]\n.program mine\n    out pins, 8\n    bogus\n"
    path = tmp_path / "mine.pio"
    open_file(win, monkeypatch, path, src)
    assert not win._last_res.ok and len(win.session.sm.program) == 0
    assert win.session.sm.config.out_base == 5 and win.session.sm.tx_queue == [0xCAFE]
    edit(win, src.replace("bogus", "nop"))
    assert win._last_res.ok and len(win.session.sm.program) == 2
    win._save()
    saved = path.read_text(encoding="utf-8")
    assert "out_base=5 out_count=8" in saved and "tx=[0xCAFE]" in saved and "autopull" not in saved


def test_editing_sim_lines_takes_effect_and_survives_save(win, tmp_path):
    win._load_example("Blink (FIFO-controlled)")
    edit(win, win.editor.toPlainText().replace("tx=[4]", "tx=[9, 2] out_base=3"))
    assert win.session.sm.tx_queue == [9, 2] and win.session.sm.config.out_base == 3
    assert win.tx_queue_edit.text() == "0x9, 0x2" and win.config.out_base.value() == 3
    win.path = str(tmp_path / "b.pio")
    win._save()
    assert "out_base=3" in (tmp_path / "b.pio").read_text() and "tx=[0x9, 0x2]" in win.editor.toPlainText()


def test_editing_one_sim_value_keeps_settings_changed_in_the_ui(win):
    win._load_example("Blink (FIFO-controlled)")
    win.config.jmp_pin.setValue(7)
    edit(win, win.editor.toPlainText().replace("tx=[4]", "tx=[5]"))
    assert win.session.sm.config.jmp_pin == 7 and win.session.sm.tx_queue == [5]


def test_saving_straight_after_a_sim_edit_does_not_lose_it(win, tmp_path):
    win._load_example("Blink (FIFO-controlled)")
    win.editor.setPlainText(win.editor.toPlainText().replace("tx=[4]", "tx=[9]"))
    win.path = str(tmp_path / "b.pio")
    win._save()  # before the assemble timer fires
    assert "tx=[0x9]" in (tmp_path / "b.pio").read_text()


def test_bad_sim_value_is_listed_as_a_problem_and_does_not_break_stepping(win):
    win._load_source("; @sim set_count=6\nset pins, 1\n")
    assert any("set_count" in win.problems.item(i).text() for i in range(win.problems.count()))
    win._step_once()
    assert win.session.clock == 1


def test_editing_code_or_comments_does_not_reset_for_unchanged_settings(win):
    win._load_source("; @sim out_base=2\nnop\nnop\n")
    win._step_once()
    edit(win, "; @sim out_base=2\n; a new comment\nnop\nnop\n")
    assert win.session.clock == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.config.out_base.setValue(7),
        lambda w: w.tx_queue_edit.setText("1, 2, 3"),
        lambda w: w._toggle_input(9),
    ],
)
def test_setup_changes_count_as_unsaved(win, prompts, tmp_path, change):
    win._load_source("nop\n")
    assert not win._is_modified() and not win.windowTitle().startswith("•")
    change(win)
    assert win.windowTitle().startswith("•")
    win._load_example("PWM")
    assert len(prompts) == 1 and not win._is_modified()
    change(win)
    win.path = str(tmp_path / "p.pio")
    win._save()
    assert not win._is_modified()
    win._load_example("PWM")
    assert len(prompts) == 1


def test_source_that_crashed_the_assembler_shows_as_an_error(win):
    win._load_source("set x, 1\nnop\n")
    edit(win, "nop\n.\n")
    assert not win.a_run.isEnabled() and "error" in win.asm_chip.text() and win.editor.diag_lines.get(2) == "error"


# -- breakpoints -------------------------------------------------------------------------- #


def set_bp(win, line):
    win.editor.breakpoint_lines.add(line)
    win._breakpoints_changed()


def bp_instructions(win):
    return [win.session.sm.program.instructions[a].text for a in sorted(win._bp_addrs)]


def type_at(win, pos, text, remove=0):
    c = QTextCursor(win.editor.document())
    c.setPosition(pos)
    c.setPosition(pos + remove, QTextCursor.KeepAnchor)
    c.insertText(text)
    win._assemble()


def test_breakpoint_on_a_stalled_instruction_stops_once(win, app):
    win._load_source("nop\npull block\nset x, 5\nhere: jmp here\n")
    set_bp(win, 2)
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    wait_until(app, lambda: not win._running)
    assert win.session.clock == 1  # stopped on reaching it
    win._toggle_run()
    wait_until(app, lambda: not win._running or win.session.clock > 5)
    assert win._running  # continuing waits out the stall
    win.session.sm.push_tx(1)
    wait_until(app, lambda: win.session.sm.state.x_register == 5)
    win._stop()


def test_breakpoint_stops_again_when_a_stalling_instruction_is_reached_again(win, app):
    win._load_source("pull block\nnop\n")
    set_bp(win, 1)
    win.session.sm.push_tx(1)
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    wait_until(app, lambda: not win._running)
    assert win.session.clock == 2 and win.session.sm.state.program_counter == 0


def test_breakpoint_follows_its_line_as_the_source_is_edited(win):
    src = "set x, 1\n    set x, 2\nset x, 3\nset x, 4\n"
    win._load_source(src)
    set_bp(win, 2)
    set_bp(win, 3)
    type_at(win, 0, "nop\n")                           # a line above
    assert set(win.editor.breakpoint_lines) == {3, 4} and bp_instructions(win) == ["set x, 2", "set x, 3"]
    pos = win.editor.toPlainText().index("set x, 3")
    type_at(win, pos, "nop\n")                         # Enter at the very start of the line itself
    assert bp_instructions(win) == ["set x, 2", "set x, 3"]
    pos = win.editor.toPlainText().index("set x, 3") + len("set x, 3")
    type_at(win, pos, "\nnop")                         # Enter at the end of it
    assert bp_instructions(win) == ["set x, 2", "set x, 3"]
    type_at(win, 0, "", remove=len("nop\n"))           # remove a line above
    assert bp_instructions(win) == ["set x, 2", "set x, 3"]
    pos = win.editor.toPlainText().index("    set x, 2\n")
    type_at(win, pos, "", remove=len("    set x, 2\n"))  # delete a line with a breakpoint
    assert bp_instructions(win) == ["set x, 3"]


def test_save_keeps_breakpoints_undo_and_spacing(win, tmp_path):
    src = "set x, 1\n\n\n\nset x, 2\n"
    win._load_source(src)
    set_bp(win, 5)
    type_at(win, 0, "; \U0001f600 emoji\n")
    win.config.out_base.setValue(4)
    win.path = str(tmp_path / "c.pio")
    win._save()
    assert win.editor.toPlainText() == "; @sim out_base=4\n; \U0001f600 emoji\n" + src
    assert (tmp_path / "c.pio").read_text(encoding="utf-8") == win.editor.toPlainText()
    assert bp_instructions(win) == ["set x, 2"] and win.editor.document().isUndoAvailable()


def test_breakpoint_set_behaves_like_a_set(win):
    win._load_source("nop\nnop\n\nnop\n")
    bp = win.editor.breakpoint_lines
    for line in (4, 1, 1, 3, 99):  # 3 is blank and 99 does not exist
        bp.add(line)
    assert list(bp) == [1, 4] and len(bp) == 2 and 4 in bp and 2 not in bp
    bp.discard(1)
    assert set(bp) == {4}
    bp.clear()
    assert not bp


# -- waveform ----------------------------------------------------------------------------- #


def test_waveform_history_does_not_change_when_the_pin_changes_direction(win):
    win._load_source("set pindirs, 1\nset pins, 1 [5]\nset pins, 0 [5]\nset pindirs, 0 [5]\n")
    runs = win.wave.canvas.pin_runs
    for _ in range(19):
        win._step_once()
    s = win.session
    assert not s.sm.state.pin_directions & 1  # an input now, but it was an output that pulsed high
    expected = [(1, 13, [(0, 0), (1, 1), (7, 0)]), (0, 19, [(13, 0)])]
    assert runs(s, 0, 0, len(s.sm.trace)) == expected
    win._step_once()  # back to output
    assert s.sm.state.pin_directions & 1
    assert runs(s, 0, 0, len(s.sm.trace))[:2] == expected
    win.wave.canvas.grab()


def test_waveform_shows_external_level_while_pin_is_an_input(win):
    win._load_source("set pindirs, 0 [3]\nset pindirs, 1 [3]\n")
    win._toggle_input(0)
    for _ in range(8):
        win._step_once()
    s = win.session
    # cycle 0 runs "set pindirs, 0", so the pin is an input reading the external 1 until cycle 4
    assert win.wave.canvas.pin_runs(s, 0, 0, 8) == [(0, 4, [(0, 1)]), (1, 8, [(4, 0)])]
    assert win.wave.canvas.pin_runs(s, 0, 0, 8, stride=2) == [(0, 4, [(0, 1)]), (1, 8, [(4, 0)])]


def test_breakpoint_in_a_one_instruction_program_stops_once_per_stall(win, app):
    win._load_source("pull block\n")
    set_bp(win, 1)
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    wait_until(app, lambda: not win._running or win.session.clock > 5)
    assert win._running  # waiting out the stall
    win.session.sm.push_tx(1)
    wait_until(app, lambda: not win._running)
    assert not win.session.sm.trace[-1].stalled  # wrapped round to it again
    assert "STALLED" not in win.status_chip.text()


# -- files -------------------------------------------------------------------------------- #


@pytest.fixture
def warnings(monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "warning", lambda parent, title, text: shown.append(title))
    return shown


@pytest.mark.parametrize(
    "encoding,note",
    [("utf-8", ""), ("utf-8-sig", ""), ("cp1252", "Windows-1252"), ("utf-16", "UTF-16")],
)
def test_files_open_whatever_their_encoding(win, tmp_path, warnings, encoding, note):
    path = tmp_path / "f.pio"
    path.write_bytes(".program a\r\n; 5 \u00b5s pulse\r\nnop\r\n".encode(encoding))
    win.open_path(str(path))
    assert win.editor.toPlainText() == ".program a\n; 5 \u00b5s pulse\nnop\n"
    assert win._last_res.ok and not warnings and not win._is_modified()
    assert note in win.status_msg.text() and bool(note) == bool(win.status_msg.text())
    win.config.out_base.setValue(3)
    win._save()
    assert path.read_text(encoding="utf-8") == "; @sim out_base=3\n.program a\n; 5 \u00b5s pulse\nnop\n"


def test_opening_a_missing_file_warns_and_keeps_the_current_one(win, tmp_path, warnings):
    before = win.editor.toPlainText()
    win.open_path(str(tmp_path / "nope.pio"))
    assert warnings == ["Open failed"] and win.editor.toPlainText() == before and win.path is None


def test_export_to_an_unwritable_path_warns(win, tmp_path, monkeypatch, warnings):
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(tmp_path / "no" / "x"), ""))
    win._export_vcd()
    win._export_csv()
    assert warnings == ["Export failed"] * 2 and "Wrote" not in win.status_msg.text()


# -- smaller things ------------------------------------------------------------------------- #


def wheel(widget, dy, mods=Qt.NoModifier, x=None):
    pos = QPointF(widget.rect().center())
    if x is not None:
        pos.setX(x)
    ev = QWheelEvent(pos, QPointF(widget.mapToGlobal(pos)), QPoint(), QPoint(0, dy), Qt.NoButton, mods,
                     Qt.NoScrollPhase, False)
    QApplication.sendEvent(widget, ev)


def test_wheel_over_a_config_field_does_not_change_it(win):
    win._step_once()
    for field in (win.config.out_base, win.config.init_x, win.config.isr_dir):
        before = field.currentIndex() if field is win.config.isr_dir else field.value()
        wheel(field, 120)
        wheel(field, -120)
        after = field.currentIndex() if field is win.config.isr_dir else field.value()
        assert after == before
    wheel(win.config.out_base, 120)
    assert win.config.out_base.value() == 0 and win.session.clock == 1


def test_initial_registers_keep_all_32_bits(win):
    win._load_source("; @sim init_x=0xFFFFFFFF init_y=0x80000000 init_isr=0xDEADBEEF\nnop\n")
    win.config.jmp_pin.setValue(3)
    c = win.session.sm.config
    assert (c.init_x, c.init_y, c.init_isr) == (0xFFFFFFFF, 0x80000000, 0xDEADBEEF)
    assert win.config.init_x.text() == "4294967295"


def test_initial_registers_accept_hex_and_decimal(win):
    field = win.config.init_x
    for typed, value in [("0xDEADBEEF", 0xDEADBEEF), ("42", 42), ("0x1FFFFFFFF", 0x1FFFFFFF), ("4294967295", 0xFFFFFFFF)]:
        field.selectAll()
        QTest.keyClicks(field, typed)  # an overflowing digit is refused as it is typed
        QTest.keyClick(field, Qt.Key_Return)
        assert win.session.sm.config.init_x == value, typed


def test_instruction_text_containing_angle_brackets_is_shown_in_full(win):
    win._load_source("set x, (1<<2) [3]\nnop\n")
    shown = QTextDocument()
    shown.setHtml(win.next_lbl.text())
    assert "set x, (1<<2) [3]" in shown.toPlainText()
    win._step_once()
    shown.setHtml(win.next_lbl.text())
    assert "set x, (1<<2) [3]" in shown.toPlainText()


def test_rx_log_shows_only_the_newest_words(win):
    from pio_sim.main_window import RX_LOG_ROWS
    win._load_source("in x, 8\npush noblock\n")
    win.session.run_cycles(2 * (RX_LOG_ROWS + 50))
    win._refresh()
    assert win.rx_list.count() == RX_LOG_ROWS and len(win.session.sm.rx_log) == RX_LOG_ROWS + 50
    assert win.rx_list.item(RX_LOG_ROWS - 1).text().startswith(f"clk {win.session.clock}")
    win.session.run_cycles(20)
    win._refresh()
    assert win.rx_list.count() == RX_LOG_ROWS
    for _ in range(4):
        win._step_back()
    assert win.rx_list.item(win.rx_list.count() - 1).text().startswith(f"clk {win.session.sm.rx_log[-1][0]}")


def test_waveform_scrolls_vertically_when_the_pins_do_not_fit(win, app):
    win._load_source("; @sim out_count=16\nout pins, 16\n")
    spin_events(app, 50)
    canvas, bar = win.wave.canvas, win.wave.vscroll
    assert len(canvas.rows()) == 17 and bar.isVisible() and bar.maximum() == int(canvas.max_y0()) > 0
    bar.setValue(bar.maximum())
    last_row_bottom = 26 + 17 * 34 - canvas.y0
    assert last_row_bottom <= canvas.height()
    canvas.grab()
    assert canvas.y0 == bar.maximum()
    wheel(canvas, 120, Qt.ShiftModifier)
    assert canvas.y0 == bar.value() == bar.maximum() - 34
    wheel(canvas, 120, x=10)  # over the pin names
    assert canvas.y0 == bar.value() == bar.maximum() - 68
    win._load_source("nop\n")
    spin_events(app, 50)
    assert not bar.isVisible() and canvas.max_y0() == 0
    canvas.grab()
    assert canvas.y0 == 0


def test_zoomed_out_waveform_still_shows_every_pulse(win, app):
    """Pulses narrower than a pixel share its column, but none disappears."""
    win._load_source("; @sim set_count=1\nset pins, 1\nset pins, 0 [31]\nnop [31]\nnop [31]\nnop [2]\n")
    win.session.run_cycles(100 * 10)
    win._refresh()
    canvas = win.wave.canvas
    canvas.follow, canvas.t0, canvas.ppc = False, 0.0, 0.4
    img = canvas.grab().toImage()
    ratio = img.width() / canvas.width()
    y = int((26 + canvas.row_h * 1.5) * ratio)  # halfway up the pin's row, where only edges are drawn
    for pulse in range(10):
        x = canvas.x_of(pulse * 100)
        column = [img.pixelColor(int((x + d) * ratio), y) for d in (-1, 0, 1)]
        assert any(c.green() > 100 and c.green() > c.red() + 40 for c in column), pulse
    quiet = img.pixelColor(int(canvas.x_of(50) * ratio), y)
    assert quiet.green() < 60


def test_irq_flags_are_shown_and_can_be_clicked(win):
    win._load_source("irq wait 3\nset x, 1\nwait 1 irq 5\nset x, 2\nself: jmp self\n")
    for _ in range(4):
        win._step_once()
    buttons = win.irq_flags.buttons
    assert [n for n, b in enumerate(buttons) if b.isChecked()] == [3]
    assert "waits until it is cleared" in win.hint_lbl.text()
    buttons[3].click()
    assert win.session.irq_flags == 0 and "proceeds" in win.hint_lbl.text()
    for _ in range(4):
        win._step_once()
    assert win.session.sm.state.x_register == 1 and "needs 1" in win.hint_lbl.text()
    buttons[5].click()
    assert "satisfied" in win.hint_lbl.text()
    win._step_once()
    win._step_once()
    assert win.session.sm.state.x_register == 2 and win.session.irq_flags == 0
    irq = win.trace.model_.index(1, 8)
    assert irq.data() == "3"


def test_stop_restart_and_execute(win):
    win._load_source("again: set x, 1 [3]\njmp again\n")
    win._step_once()
    win.b_enable.click()
    assert win.status_chip.text() == "STOPPED" and win.b_enable.text() == "Start SM"
    for text in ("set y, 9", "jmp again"):  # which uses a label
        win.exec_entry.setText(text)
        win.b_exec.click()
        assert text.split()[0] in win.next_lbl.text() and "by hand" in win.next_lbl.text()
        win._step_once()
    st = win.session.sm.state
    assert (st.y_register, st.program_counter, st.delay_cycles) == (9, 0, 3)
    win.b_restart.click()
    assert win.session.sm.state.delay_cycles == 0
    win.b_enable.click()
    win._step_once()
    notes = [win.trace.model_.index(r, 9).data() for r in range(win.trace.model_.rowCount())]
    assert notes == ["+3 delay", "", "", "restarting"]
    assert win.trace.model_.index(1, 4).data() == "manual: set y, 9"
    win.exec_entry.setText("jmp nowhere")
    win.b_exec.click()
    assert "nowhere" in win.status_msg.text() and win.session.sm.control.direct_opcode is None


def test_trace_leaves_out_what_the_clock_divider_skips(win, app):
    win._load_source("; @sim clock_divider=4\nset x, 1 [1]\nset x, 2\n")
    win._step_instruction()
    assert win.session.clock == 8 and win.session.sm.state.program_counter == 1
    assert win.clock_lbl.text() == "clock 8" and "clock 8 " in win.pc_status.text()
    win._step_instruction()
    assert win.session.clock == 12
    model = win.trace.model_
    assert [[model.index(r, c).data() for c in (1, 2, 9)] for r in range(model.rowCount())] == [
        [0, 4, "+1 delay"], [4, 4, "delay 1/1"], [8, 4, ""]
    ]
    win._step_back()
    assert "continues in 1 cycle<" in win.hint_lbl.text()
    for _ in range(4):
        win._step_back()
    assert model.rowCount() == 2
    app.processEvents()


def test_new_settings_round_trip_through_the_panel_and_the_file(win, tmp_path):
    win.config.fifo_join.setCurrentIndex(1)
    win.config.status_sel.setCurrentIndex(1)
    win.config.status_n.setValue(3)
    win.config.out_sticky.setChecked(True)
    win.config.inline_out_en.setChecked(True)
    win.config.out_en_sel.setValue(7)
    win.config.divider.setValue(135.6336)
    header = simfile.format_header(win._current_setup())
    assert "clock_divider=135.6328125" in header and "fifo_join=tx" in header
    win.path = str(tmp_path / "a.pio")
    win._save()
    config = win.session.sm.config
    win._load_example("Blink (FIFO-controlled)")
    win.open_path(str(tmp_path / "a.pio"))
    assert win.session.sm.config == config
    assert win.config.to_config(config) == config
    assert win.tx_view.depth == 8 and win.rx_view.depth == 0
    win.grab()  # paints both


def test_editing_a_setting_in_the_source_does_not_reset(win):
    win._load_source("; @sim out_base=1\nnop\n")
    win._step_once()
    win.editor.setPlainText("; @sim out_base=2\nnop\n")
    win._assemble()
    assert win.session.clock == 1 and win.session.sm.config.out_base == 2 == win.config.out_base.value()


TWO = "; @sim sm=1 program=b set_base=3 tx=[0x7]\n.program a\nself: jmp self\n.program b\nset pins, 1\npull\nnop\n"


def test_a_second_state_machine_runs_and_is_saved(win, app, tmp_path):
    win._load_source(TWO)
    assert win._last_res.ok and [m.number for m in win.session.machines] == [0, 1]
    assert not win._is_modified()
    for _ in range(3):
        win._step_once()
    one = win.session.machines[1]
    assert one.state.output_shift_register.contents == 7 and win.session.pin_view()[0] == 8
    assert 3 in win.wave.shown_pins()
    win.config.in_base.setValue(2)  # of state machine 0
    win.path = str(tmp_path / "a.pio")
    win._save()
    text = (tmp_path / "a.pio").read_text()
    assert text.startswith("; @sim in_base=2\n; @sim sm=1 program=b set_base=3\n; @sim sm=1 tx=[0x7]\n.program a")
    assert win.session.clock == 3  # saving does not reset


def test_breakpoint_in_the_program_of_another_state_machine(win, app):
    win._load_source(TWO)
    set_bp(win, 7)
    win.speed.setCurrentIndex(win.speed.count() - 1)
    win._toggle_run()
    wait_until(app, lambda: not win._running)
    assert win.session.clock == 2 and win.status_msg.text() == "Stopped: SM1: breakpoint at line 7"


def test_editing_lines_of_another_state_machine(win):
    win._load_source(TWO)
    win._step_once()
    edit(win, TWO.replace("set_base=3", "set_base=4"))
    assert win.session.clock == 1 and win.session.machines[1].config.set_base == 4
    edit(win, TWO.replace("program=b", "program=c"))
    assert not win.a_run.isEnabled() and "no program 'c'" in win.problems.item(0).text()
    assert "program=c" in simfile.format_header(win._current_setup())  # so saving does not lose it
    edit(win, TWO)
    assert win.a_run.isEnabled() and win.session.machines[1].program.name == "b"
    edit(win, TWO.replace("; @sim sm=1", "; sm=1"))
    assert len(win.session.machines) == 1 and win.a_run.isEnabled()


def test_program_with_an_origin(win):
    win._load_source(".program a\n.origin 8\nnop\nl: jmp l\n")
    win._step_once()
    assert "PC 9" in win.next_lbl.text() and win.editor.addr_map == {3: 8, 4: 9}
    assert win.listing.currentRow() == 1 and win.listing.item(1, 1).text() == "0x0009"
    win.exec_entry.setText("jmp l")
    win.b_exec.click()
    win._step_once()
    assert not win.session.halted and win.session.sm.state.program_counter == 9


def test_choosing_a_state_machine_shows_everything_of_it(win):
    win._load_source(TWO)
    buttons = win.machine_bar.buttons
    assert buttons[0].isChecked() and buttons[0].text().startswith("SM0 a") and buttons[2].text() == "＋ SM2"
    for _ in range(4):
        win._step_once()
    buttons[1].click()
    s = win.session
    assert s.selected == 1 and s.clock == 4 and buttons[1].isChecked() and not buttons[0].isChecked()
    assert win.config.set_base.value() == 3 and win.tx_queue_edit.text() == "0x7"
    assert win.listing.rowCount() == 3 and win.listing.item(0, 0).text() == "1"
    model = win.trace.model_
    assert model.rowCount() == 4 and model.data(model.index(0, 4)) == "set pins, 1"
    assert win.editor.exec_line == 6 and win.editor.machine_lines == {0: 3, 1: 6}
    buttons[1].click()
    assert buttons[1].isChecked()  # a click on the one that is shown does not turn it off
    win.config.set_base.setValue(6)
    win.auto_feed.setChecked(False)
    assert [m.config.set_base for m in s.machines] == [0, 6]
    buttons[0].click()
    assert win.config.set_base.value() == 0 and win.auto_feed.isChecked() and win.tx_queue_edit.text() == ""
    assert not s.machines[1].auto_feed and s.machines[1].tx_queue == [7]


def test_received_words_are_those_of_the_state_machine_shown(win):
    win._load_source("; @sim sm=1 program=b\n.program a\nself: jmp self\n.program b\nset x, 5\nmov isr, x\npush\n")
    for _ in range(3):
        win._step_once()
    assert win.rx_list.count() == 0
    win._select_machine(1)
    assert win.rx_list.count() == 1 and "0x00000005" in win.rx_list.item(0).text()
    win._select_machine(0)
    assert win.rx_list.count() == 0


def test_adding_and_removing_a_state_machine(win, tmp_path):
    source = ".program a\nself: jmp self\n.program b\nset pins, 1\n"
    win._load_source(source)
    win._step_once()
    assert win.problems.count() == 1 and "No state machine runs" in win.problems.item(0).text()
    win._add_machine(2, 1)
    s = win.session
    assert [m.number for m in s.machines] == [0, 2] and s.selected == 2 and s.clock == 0
    assert "No problems" in win.problems.item(0).text() and win._is_modified()
    assert win.program_box.currentText() == "b" and not win.b_remove.isHidden()
    win.config.set_base.setValue(4)
    win.path = str(tmp_path / "a.pio")
    win._save()
    header = "; @sim sm=2 program=b set_base=4\n"
    assert (tmp_path / "a.pio").read_text() == header + source and s.selected == 2 and not win._is_modified()
    win.b_remove.click()
    assert [m.number for m in s.machines] == [0] and s.selected == 0 and win.b_remove.isHidden()
    edit(win, win.editor.toPlainText() + "nop\n")  # does not bring it back
    assert len(s.machines) == 1
    edit(win, win.editor.toPlainText().replace("set_base=4", "set_base=5"))  # but this does, as in the file
    assert s.machines[1].program.name == "b" and s.machines[1].config.set_base == 5


def test_add_button(win):
    win._load_source("nop\n")
    assert win.program_row.isHidden()
    win.machine_bar.buttons[1].click()  # no choice of programs, so no menu
    assert [m.number for m in win.session.machines] == [0, 1]
    assert simfile.format_header(win._current_setup()) == "; @sim sm=1"
    win._load_source(".program a\nnop\n.program b\nnop\n")
    win.machine_bar.buttons[3].click()
    menu = [m for m in win.findChildren(QMenu) if m.isVisible()][0]
    assert [a.text() for a in menu.actions()] == ["SM3 runs a", "SM3 runs b"]
    menu.actions()[1].trigger()
    menu.close()
    assert win.session.machine(3).program.name == "b"


def test_choosing_another_program(win):
    win._load_source(TWO)
    win._step_once()
    win.program_box.activated.emit(0)  # the one that it runs already
    assert win.session.clock == 1
    win.program_box.activated.emit(1)
    s = win.session
    assert s.clock == 0 and len(s.memory) == 3 and s.machines[0].program is s.machines[1].program
    assert win.listing.rowCount() == 3 and simfile.format_header(win._current_setup()).startswith("; @sim program=b\n")
    edit(win, TWO.replace("program=b", "program=c"))
    win._select_machine(1)
    assert win.program_box.currentIndex() == -1 and "c?" in win.machine_bar.buttons[1].text()
    win.program_box.activated.emit(0)
    assert win._last_res.ok and win.a_run.isEnabled()


def test_removing_the_line_of_the_state_machine_shown(win):
    win._load_source(TWO)
    win._select_machine(1)
    win._step_once()
    edit(win, TWO.split("\n", 1)[1])
    assert win.session.selected == 0 and win.tx_queue_edit.text() == "" and win.listing.rowCount() == 1
    assert win.editor.machine_lines == {}
    win._load_source(TWO)
    win._select_machine(1)
    win._load_source(TWO)
    assert win.session.selected == 0


def test_undoing_a_change_of_another_state_machine(win):
    win._load_source(TWO)
    win._step_once()
    win._select_machine(1)
    win.config.set_base.setValue(9)
    win._select_machine(0)
    win._step_once()
    win._step_back()
    win._step_back()
    assert "undid" in win.status_msg.text()
    win._select_machine(1)
    assert win.config.set_base.value() == 3


def test_step_instruction_follows_the_state_machine_shown(win):
    win._load_source("; @sim sm=1 program=b\n.program a\nnop\n.program b\nnop [6]\n")
    win._step_instruction()
    assert win.session.clock == 1
    win._reset()
    win._select_machine(1)
    win._step_instruction()
    assert win.session.clock == 7


def test_waveform_has_a_pc_row_for_each_state_machine(win, app):
    win._load_source(TWO)
    rows = win.wave.canvas.rows
    assert [r for r in rows() if r[0] == "PC"] == [("PC", 0), ("PC", 1)] and ("GPIO", 3) in rows()
    win._step_once()
    win.wave.grab()
    win.wave.btn_pc.click()
    assert all(kind == "GPIO" for kind, _ in rows())
    win.wave.btn_pc.click()


def test_trace_of_a_state_machine_with_another_divider(win):
    win._load_source("; @sim sm=1 clock_divider=2\nnop\n")
    for _ in range(6):
        win._step_once()
    model = win.trace.model_
    counts = []
    for number in (0, 1, 0):
        win._select_machine(number)
        counts.append(model.rowCount())
    assert counts == [6, 3, 6]


def test_stepping_back_only_mentions_settings_that_it_undid(win):
    win._load_source(TWO)
    win._step_once()
    win._step_back()
    assert win.status_msg.text() == ""


def test_each_pc_row_draws_its_own_trace(win, monkeypatch):
    win._load_source(TWO)
    win._step_once()
    drawn = []
    monkeypatch.setattr(win.wave.canvas, "_draw_pc", lambda p, trace, *args: drawn.append(trace))
    win.wave.canvas.grab()
    assert [t is m.trace for t, m in zip(drawn[:2], win.session.machines)] == [True, True]


def test_controls_for_all_state_machines(win):
    win._load_source("nop\n")
    assert win.machine_bar.all_button.isHidden()
    win._load_source(TWO)
    assert not win.machine_bar.all_button.isHidden()
    win._step_once()
    win.a_stop_all.trigger()
    assert not any(m.enabled for m in win.session.machines) and win.status_chip.text() == "STOPPED"
    assert all("stopped" in b.text() for b in win.machine_bar.buttons[:2])
    win.a_start_all.trigger()
    assert all(m.enabled for m in win.session.machines) and "from clock 2 on" in win.status_msg.text()
    win._step_once()
    win.a_restart_all.trigger()
    win._step_once()
    assert [m.trace[-1].idle for m in win.session.machines] == ["restarting"] * 2
    edit(win, TWO + "bogus\n")
    assert not win.a_start_all.isEnabled()


def test_dma_timing_is_in_the_help_menu(win, monkeypatch):
    shown = []
    monkeypatch.setattr(QMessageBox, "about", lambda parent, title, text: shown.append(text))
    win.a_dma.trigger()
    assert "<b>6</b>" in shown[0]
