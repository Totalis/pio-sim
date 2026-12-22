import pytest

from pio_sim.pioasm import assemble, disassemble, evaluate

BLINK = """
.program blink
    pull block
    out y, 32
.wrap_target
    mov x, y
    set pins, 1   ; Turn LED on
lp1:
    jmp x-- lp1   ; Delay
    mov x, y
    set pins, 0
lp2:
    jmp x-- lp2
.wrap
"""

WS2812 = """
.program ws2812
.side_set 1
.define public T1 2
.define public T2 5
.define public T3 3
.wrap_target
bitloop:
    out x, 1       side 0 [T3 - 1]
    jmp !x do_zero side 1 [T1 - 1]
do_one:
    jmp  bitloop   side 1 [T2 - 1]
do_zero:
    nop            side 0 [T2 - 1]
.wrap
"""

UART_TX = """
.program uart_tx
.side_set 1 opt
    pull       side 1 [7]
    set x, 7   side 0 [7]
bitloop:
    out pins, 1
    jmp x-- bitloop   [6]
"""


def ops(src):
    r = assemble(src)
    assert r.ok, [d.message for d in r.errors]
    return r.program.opcodes, r.program


def test_blink_matches_sdk_header():
    o, p = ops(BLINK)
    assert o == [0x80A0, 0x6040, 0xA022, 0xE001, 0x0044, 0xA022, 0xE000, 0x0047]
    assert p.wrap_target == 2 and p.wrap_top == 7


def test_ws2812_matches_sdk_header():
    o, p = ops(WS2812)
    assert o == [0x6221, 0x1123, 0x1400, 0xA442]
    assert p.defines == {"T1": 2, "T2": 5, "T3": 3}


def test_uart_tx_optional_sideset_matches_sdk_header():
    o, p = ops(UART_TX)
    assert o == [0x9FA0, 0xF727, 0x6001, 0x0642]
    assert p.side_set.field_bits == 2 and p.side_set.delay_bits == 3


@pytest.mark.parametrize(
    "text,opcode",
    [
        ("set pins, 1", 0xE001),
        ("set pindirs, 1", 0xE081),
        ("set x, 31", 0xE03F),
        ("nop", 0xA042),
        ("mov x, !y", 0xA02A),
        ("mov x, ~y", 0xA02A),
        ("mov isr, null", 0xA0C3),
        ("mov pc, x", 0xA0A1),
        ("mov x, ::y", 0xA032),
        ("in pins, 1", 0x4001),
        ("in x, 8", 0x4028),
        ("in null, 32", 0x4060),
        ("out pins, 8", 0x6008),
        ("out pindirs, 1", 0x6081),
        ("out exec, 16", 0x60F0),
        ("push", 0x8020),
        ("push noblock", 0x8000),
        ("push iffull noblock", 0x8040),
        ("pull", 0x80A0),
        ("pull ifempty", 0x80E0),
        ("pull noblock", 0x8080),
        ("wait 1 pin 0", 0x20A0),
        ("wait 0 gpio 2", 0x2002),
        ("wait 1 irq 1", 0x20C1),
        ("wait 1 irq 1 rel", 0x20D1),
        ("irq 2", 0xC002),
        ("irq nowait 0", 0xC000),
        ("irq wait 1", 0xC021),
        ("irq clear 3", 0xC043),
        ("irq set 1 rel", 0xC011),
    ],
)
def test_single_instruction_encodings(text, opcode):
    o, _ = ops(text)
    assert o[0] == opcode, f"{text}: {o[0]:#06x} != {opcode:#06x}"


@pytest.mark.parametrize(
    "text,opcode",
    [
        ("jmp 0", 0x0000),
        ("jmp !x, 0", 0x0020),
        ("jmp x--, 0", 0x0040),
        ("jmp !y 0", 0x0060),
        ("jmp y-- 0", 0x0080),
        ("jmp x!=y 0", 0x00A0),
        ("jmp x != y, 0", 0x00A0),
        ("jmp pin 0", 0x00C0),
        ("jmp !osre 0", 0x00E0),
    ],
)
def test_jmp_conditions(text, opcode):
    o, _ = ops(text + "\nnop")
    assert o[0] == opcode


def test_label_named_like_condition_prefix():
    o, _ = ops("pin_wait:\n  jmp pin_wait\n")
    assert o == [0x0000]


def test_label_and_instruction_on_same_line_and_forward_ref():
    o, _ = ops("start: jmp end\nnop\nend: set pins, 1")
    assert o == [0x0002, 0xA042, 0xE001]


def test_comments_and_block_comments():
    o, _ = ops("/* hello\n world */ set pins, 1 // c++\n set pins, 0 ; asm\n")
    assert o == [0xE001, 0xE000]


def test_delay_and_expression_forms():
    o, _ = ops(".define N 3\nset pins, 1 [N*2+1]\nnop [(N)]")
    assert o == [0xE001 | (7 << 8), 0xA042 | (3 << 8)]


def test_delay_too_large_with_sideset():
    r = assemble(".side_set 2\nset pins, 1 [8]")
    assert not r.ok and "Delay 8" in r.errors[0].message


def test_side_without_declaration_is_error():
    r = assemble("set pins, 1 side 1")
    assert not r.ok and "side" in r.errors[0].message


def test_side_value_out_of_range():
    r = assemble(".side_set 1\nset pins, 1 side 2")
    assert not r.ok


def test_non_optional_sideset_is_required_on_every_instruction():
    r = assemble(".side_set 2\nnop side 3\nnop\nnop side 0")
    assert [d.line for d in r.errors] == [3] and "'side' is required" in r.errors[0].message
    _, p = ops(".side_set 2\nnop side 0\nnop side 3\n.word 0xA042")  # .word has no side clause to give
    assert [i.side for i in p.instructions] == [0, 3, None]


def test_optional_sideset_none_when_omitted():
    _, p = ops(".side_set 1 opt\nnop\nnop side 1")
    assert [i.side for i in p.instructions] == [None, 1]


def test_errors_report_line_numbers_and_continue():
    r = assemble("set pins, 1\nbogus x\njmp nowhere\nset x, 99")
    assert not r.ok
    assert [d.line for d in r.errors] == [2, 3, 4]


def test_too_many_instructions():
    r = assemble("nop\n" * 33)
    assert not r.ok and "32" in r.errors[0].message


def test_jump_target_beyond_program():
    r = assemble("jmp 5\nnop")
    assert not r.ok


def test_duplicate_label():
    r = assemble("a: nop\na: nop")
    assert not r.ok


def test_word_directive():
    o, _ = ops(".word 0xE001\nnop")
    assert o == [0xE001, 0xA042]


def test_default_wrap_is_whole_program():
    _, p = ops("nop\nnop\nnop")
    assert (p.wrap_target, p.wrap_top) == (0, 2)


def test_sim_directives_parsed_from_comments():
    r = assemble("; @sim set_base=2 tx=[1,2,3]\nnop")
    assert r.sim_directives == {"set_base": "2", "tx": "[1,2,3]"}


def test_expression_evaluator():
    assert evaluate("1 + 2 * 3") == 7
    assert evaluate("(1 + 2) * 3") == 9
    assert evaluate("-4 + 10") == 6
    assert evaluate("1 << 4 | 3") == 19
    assert evaluate("0x10 + 0b11") == 19
    assert evaluate("A * 2", {"A": 21}) == 42
    assert evaluate("::1") == 0x80000000


# -- input that used to raise instead of being reported ---------------------------------- #


@pytest.mark.parametrize("src", [".", ".1", "nop\n. foo", "set x, 1 << -1", "set x, 1 << 999999999", "set x, " + "(" * 5000])
def test_malformed_source_is_reported_not_raised(src):
    r = assemble(src)
    assert not r.ok and r.errors


def test_leading_zeros_are_decimal():
    o, _ = ops("set x, 08\nset x, 010")
    assert o == [0xE028, 0xE02A]


def test_source_with_only_ignored_directives_is_an_error():
    assert not assemble(".fifo tx\n").ok


# -- pico-sdk files ----------------------------------------------------------------------- #

SDK_FILE = """.pio_version 0
.program demo
.side_set 1
.lang_opt python sideset_init = pico.PIO.OUT_HIGH
.wrap_target
    out x, 1       side 0 [2]
    nop            side 1
.wrap

% c-sdk {
#include "hardware/clocks.h"
/* a C comment that never closes on this line
static inline void demo_init(PIO pio, uint sm) {
    pio_gpio_init(pio, 0); // { braces } and ; semicolons
}
%}
"""


def test_sdk_code_block_is_skipped():
    o, p = ops(SDK_FILE)
    assert o == [0x6221, 0xB042] and p.name == "demo"


def test_code_after_a_code_block_keeps_its_line_number():
    r = assemble("nop\n% c-sdk {\nint x;\n%}\nbogus\n")
    assert [d.line for d in r.errors] == [5]


def test_unclosed_code_block_is_reported_where_it_starts():
    r = assemble("nop\n% c-sdk {\nint x;\n")
    assert [d.line for d in r.errors] == [2] and "not closed" in r.errors[0].message


@pytest.mark.parametrize("src", ["set x1", "out x8", "in x8", "mov xy", "mov x"])
def test_operands_must_be_separated(src):
    assert not assemble(src).ok


@pytest.mark.parametrize(
    "src,opcode",
    [("set x 1", 0xE021), ("set x,1", 0xE021), ("out x,8", 0x6028), ("mov x ~y", 0xA02A), ("mov x,!y", 0xA02A)],
)
def test_operand_separators_that_are_allowed(src, opcode):
    assert ops(src)[0] == [opcode]


@pytest.mark.parametrize(
    "src,opcode",
    [("wait pin 0", 0x20A0), ("wait gpio 3", 0x2083), ("wait irq 1 rel", 0x20D1), ("wait 0 pin 2", 0x2022)],
)
def test_wait_polarity_defaults_to_one(src, opcode):
    assert ops(src)[0] == [opcode]


@pytest.mark.parametrize("directive", ["", ".side_set 2", ".side_set 1 opt", ".side_set 3 opt pindirs"])
def test_disassembly_assembles_back_to_the_same_opcode(directive):
    side_set = assemble(f"{directive}\nnop side 0" if directive else "nop").program.side_set
    texts = {}
    for opcode in range(0, 0x10000, 3):  # every 3rd, which covers all instructions and side-set values
        text = disassemble(opcode, side_set)
        unused_side_bits = side_set.optional and not opcode >> 12 & 1 and opcode >> (8 + side_set.delay_bits) & 0x1F
        unused_wait_bit = opcode & 0xE060 == 0xC060  # irq clear ignores its wait bit
        if not (text.startswith(".word") or unused_side_bits or unused_wait_bit):
            texts[opcode] = text
    assert len(texts) > 6000
    pad = "nop side 0\n" if directive else "nop\n"
    items = list(texts.items())
    for i in range(0, len(items), 32):  # 32 instructions, so that every jump target exists
        chunk = items[i:i + 32]
        r = assemble(f"{directive}\n" + "".join(t + "\n" for _, t in chunk) + pad * (32 - len(chunk)))
        assert r.ok, (chunk, [d.message for d in r.errors])
        assert r.program.opcodes[:len(chunk)] == [op for op, _ in chunk]


def test_disassembly_of_reserved_encodings():
    for opcode in (0x4080, 0x8001, 0xA018, 0xA080 | 4, 0xE0E0):
        assert disassemble(opcode) == f".word 0x{opcode:04X}"


def test_delay_on_exec_is_reported():
    r = assemble("out exec, 16 [2]\nmov exec, x\nout x, 1 [2]")
    assert r.ok and [d.line for d in r.warnings if "ignored" in d.message] == [1]
