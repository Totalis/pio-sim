"""A small PIO assembler compatible with the common subset of ``pioasm`` syntax.

The ``pioemu`` library executes machine code, so this module turns PIO assembly
text into opcodes plus the program-level settings that live in the source
(``.wrap_target`` / ``.wrap`` / ``.side_set``).

Supported: labels, ``.program``, ``.define [public]``, ``.origin``, ``.side_set N
[opt] [pindirs]``, ``.wrap_target``, ``.wrap``, ``.word``, ``.lang_opt`` (ignored),
``% c-sdk { ... %}`` code blocks (skipped), integer expressions, ``[delay]`` and ``side`` clauses and every RP2040
instruction (JMP, WAIT, IN, OUT, PUSH, PULL, MOV, IRQ, SET, NOP).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional


@dataclass
class Diagnostic:
    line: int  # 1-based source line (0 = whole program)
    message: str
    severity: str = "error"  # "error" | "warning"
    program: Optional[int] = None  # index of the program that it is about; None = the whole file


class AsmError(Exception):
    def __init__(self, message: str, line: int = 0):
        super().__init__(message)
        self.message = message
        self.line = line


@dataclass
class SideSet:
    count: int = 0
    optional: bool = False
    pindirs: bool = False

    @property
    def field_bits(self) -> int:
        """Bits of the 5-bit delay/side-set field consumed by side-set."""
        if self.count == 0:
            return 0
        return self.count + (1 if self.optional else 0)

    @property
    def delay_bits(self) -> int:
        return 5 - self.field_bits


@dataclass
class Instruction:
    addr: int
    opcode: int
    line: int  # source line (1-based)
    text: str  # statement text without comments
    delay: int = 0
    side: Optional[int] = None  # None = no side-set effect from this instruction


@dataclass
class Program:
    """A program, at the addresses from ``offset`` on. The assembler makes these from address 0, see place_programs()."""

    name: str = "program"
    instructions: List[Instruction] = field(default_factory=list)
    wrap_target: int = 0
    wrap_top: int = 0
    side_set: SideSet = field(default_factory=SideSet)
    origin: Optional[int] = None
    labels: Dict[str, int] = field(default_factory=dict)
    defines: Dict[str, int] = field(default_factory=dict)
    offset: int = 0
    line: int = 0  # of its .program directive, if any

    def at(self, addr: int) -> Optional[Instruction]:
        """Its instruction at an address, or None if that is outside of the program."""
        return self.instructions[addr - self.offset] if 0 <= addr - self.offset < len(self.instructions) else None

    @property
    def opcodes(self) -> List[int]:
        return [i.opcode for i in self.instructions]

    def __len__(self) -> int:
        return len(self.instructions)

    def line_to_addr(self) -> Dict[int, int]:
        return {i.line: i.addr for i in self.instructions}


@dataclass
class AsmResult:
    program: Optional[Program]  # the first one, if it has no errors
    diagnostics: List[Diagnostic]
    # Parsed from "; @sim key=value" comments. The keys of a line for state machine 1 start with "1.",
    # and such a line has at least the key "1.sm". Those of state machine 0 are as they are.
    sim_directives: Dict[str, str]
    programs: List[Program] = field(default_factory=list)  # all of them, also those with errors
    machines: Dict[int, Program] = field(default_factory=dict)  # what each state machine runs, see loader.link()

    @property
    def errors(self) -> List[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]

    @property
    def warnings(self) -> List[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == "warning"]

    @property
    def ok(self) -> bool:
        return self.program is not None and not self.errors


# --------------------------------------------------------------------------- #
# Expression evaluation
# --------------------------------------------------------------------------- #

_TOKEN = re.compile(
    r"\s*(0[xX][0-9a-fA-F]+|0[bB][01]+|\d+|[A-Za-z_][A-Za-z_0-9]*|<<|>>|::|[-+*/()|&^~])"
)


class _Expr:
    def __init__(self, text: str, symbols: Dict[str, int]):
        self.text = text
        self.symbols = symbols
        self.tokens: List[str] = []
        pos = 0
        text = text.strip()
        while pos < len(text):
            m = _TOKEN.match(text, pos)
            if not m:
                raise AsmError(f"Cannot parse expression '{self.text.strip()}'")
            self.tokens.append(m.group(1))
            pos = m.end()
            while pos < len(text) and text[pos].isspace():
                pos += 1
        self.i = 0

    def peek(self) -> Optional[str]:
        return self.tokens[self.i] if self.i < len(self.tokens) else None

    def take(self) -> str:
        t = self.tokens[self.i]
        self.i += 1
        return t

    def parse(self) -> int:
        if not self.tokens:
            raise AsmError("Missing value")
        v = self._or()
        if self.peek() is not None:
            raise AsmError(f"Unexpected '{self.peek()}' in expression '{self.text.strip()}'")
        return v

    def _or(self) -> int:
        v = self._xor()
        while self.peek() == "|":
            self.take()
            v |= self._xor()
        return v

    def _xor(self) -> int:
        v = self._and()
        while self.peek() == "^":
            self.take()
            v ^= self._and()
        return v

    def _and(self) -> int:
        v = self._shift()
        while self.peek() == "&":
            self.take()
            v &= self._shift()
        return v

    def _shift(self) -> int:
        v = self._sum()
        while self.peek() in ("<<", ">>"):
            op = self.take()
            r = self._sum()
            if not 0 <= r <= 63:
                raise AsmError(f"Shift count {r} out of range (0..63)")
            v = (v << r) if op == "<<" else (v >> r)
        return v

    def _sum(self) -> int:
        v = self._term()
        while self.peek() in ("+", "-"):
            op = self.take()
            r = self._term()
            v = v + r if op == "+" else v - r
        return v

    def _term(self) -> int:
        v = self._unary()
        while self.peek() in ("*", "/"):
            op = self.take()
            r = self._unary()
            if op == "*":
                v *= r
            else:
                if r == 0:
                    raise AsmError("Division by zero")
                v //= r
        return v

    def _unary(self) -> int:
        t = self.peek()
        if t == "-":
            self.take()
            return -self._unary()
        if t == "+":
            self.take()
            return self._unary()
        if t == "~":
            self.take()
            return ~self._unary()
        if t == "::":
            self.take()
            v = self._unary() & 0xFFFFFFFF
            return int(f"{v:032b}"[::-1], 2)
        return self._primary()

    def _primary(self) -> int:
        if self.peek() is None:
            raise AsmError(f"Incomplete expression '{self.text.strip()}'")
        t = self.take()
        if t == "(":
            v = self._or()
            if self.peek() != ")":
                raise AsmError("Missing ')'")
            self.take()
            return v
        if t[0].isdigit():
            # Plain digits are decimal even with leading zeros, which int(t, 0) rejects.
            return int(t, 10) if t.isdigit() else int(t, 0)
        if t in self.symbols:
            return self.symbols[t]
        raise AsmError(f"Unknown symbol '{t}'")


def evaluate(text: str, symbols: Optional[Dict[str, int]] = None) -> int:
    return _Expr(text, symbols or {}).parse()


# --------------------------------------------------------------------------- #
# Assembler
# --------------------------------------------------------------------------- #

_LABEL = re.compile(r"^\s*(?:public\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*:(?!:)", re.I)
_IDENT = r"[A-Za-z_][A-Za-z_0-9]*"

_JMP_CONDITIONS = [
    (r"!\s*osre", 7),
    (r"!\s*x", 1),
    (r"x\s*--", 2),
    (r"!\s*y", 3),
    (r"y\s*--", 4),
    (r"x\s*!=\s*y", 5),
    (r"pin", 6),
]
_JMP_COND_RE = [
    (re.compile(rf"^\s*{pat}(?![A-Za-z0-9_])\s*,?\s*(.*)$", re.I), code)
    for pat, code in _JMP_CONDITIONS
]

_IN_SOURCES = {"pins": 0, "x": 1, "y": 2, "null": 3, "isr": 6, "osr": 7}
_OUT_DESTS = {"pins": 0, "x": 1, "y": 2, "null": 3, "pindirs": 4, "pc": 5, "isr": 6, "exec": 7}
_MOV_DESTS = {"pins": 0, "x": 1, "y": 2, "exec": 4, "pc": 5, "isr": 6, "osr": 7}
_MOV_SRCS = {"pins": 0, "x": 1, "y": 2, "null": 3, "status": 5, "isr": 6, "osr": 7}
_SET_DESTS = {"pins": 0, "x": 1, "y": 2, "pindirs": 4}

# ``% c-sdk {`` ... ``%}``: host code that pioasm copies into its output. Not PIO assembly.
CODE_BLOCK_START = re.compile(r"^\s*%\s*[^\s%{]*\s*\{")
CODE_BLOCK_END = re.compile(r"^\s*%\}")

_IGNORED_DIRECTIVES = {".lang_opt", ".pio_version", ".clock_div"}


@dataclass
class _Stmt:
    line: int
    text: str
    addr: int
    is_word: bool = False


class _Assembler:
    def __init__(self, source: str):
        self.source = source
        self.diags: List[Diagnostic] = []
        self.program = Program()
        self.symbols: Dict[str, int] = {}
        self.stmts: List[_Stmt] = []
        self.sim: Dict[str, str] = {}
        self.programs: List[Program] = []  # those that have been completed
        self.globals: Dict[str, int] = {}  # defines from before the first .program
        self.seen_program = False
        self._wrap_seen = False

    # -- helpers ----------------------------------------------------------- #
    def err(self, line: int, msg: str):
        self.diags.append(Diagnostic(line, msg, "error", len(self.programs)))

    def warn(self, line: int, msg: str):
        self.diags.append(Diagnostic(line, msg, "warning", len(self.programs)))

    def ev(self, text: str, line: int, *, lo=None, hi=None, what="value") -> int:
        try:
            v = evaluate(text, self.symbols)
        except AsmError as e:
            raise AsmError(e.message, line)
        if lo is not None and v < lo or hi is not None and v > hi:
            raise AsmError(f"{what} {v} out of range ({lo}..{hi})", line)
        return v

    # -- pass 1: split into statements, directives and labels -------------- #
    def strip_comments(self):
        in_block = False
        code_block_line = 0  # line of the "% xxx {" we are inside (0 = not in a code block)
        for lineno, raw in enumerate(self.source.splitlines(), 1):
            if code_block_line:
                if CODE_BLOCK_END.match(raw):
                    code_block_line = 0
                continue
            if not in_block and CODE_BLOCK_START.match(raw):
                code_block_line = lineno
                continue
            out = []
            i = 0
            while i < len(raw):
                if in_block:
                    j = raw.find("*/", i)
                    if j < 0:
                        i = len(raw)
                    else:
                        in_block = False
                        i = j + 2
                    continue
                if raw.startswith("/*", i):
                    in_block = True
                    i += 2
                    continue
                if raw.startswith("//", i) or raw[i] == ";":
                    comment = raw[i + 2:] if raw.startswith("//", i) else raw[i + 1:]
                    self.collect_sim(comment)
                    break
                out.append(raw[i])
                i += 1
            yield lineno, "".join(out).strip()
        if code_block_line:
            self.diags.append(Diagnostic(code_block_line, "Code block is not closed with '%}'"))

    def collect_sim(self, comment: str):
        m = re.match(r"\s*@sim\b(.*)$", comment)
        if not m:
            return
        found = re.finditer(r"([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(\[[^\]]*\]|\S+)", m.group(1))
        pairs = {part.group(1).lower(): part.group(2) for part in found}
        number = pairs.pop("sm", "0")
        if number != "0":
            self.sim[f"{number}.sm"] = number
            pairs = {f"{number}.{key}": value for key, value in pairs.items()}
        self.sim.update(pairs)

    def pass1(self):
        for lineno, text in self.strip_comments():
            # peel off any labels
            while text:
                m = _LABEL.match(text)
                if not m:
                    break
                name = m.group(1)
                if name in self.program.labels:
                    self.err(lineno, f"Label '{name}' defined twice")
                else:
                    self.program.labels[name] = len(self.stmts)
                    self.symbols[name] = len(self.stmts)
                text = text[m.end():].strip()
            if not text:
                continue
            if text.startswith("."):
                try:
                    self.directive(lineno, text)
                except AsmError as e:
                    self.err(lineno, e.message)
                continue
            self.stmts.append(_Stmt(lineno, text, len(self.stmts)))

    def directive(self, lineno: int, text: str):
        m = re.match(r"(\.[A-Za-z_]+)\s*(.*)$", text)
        if not m:
            raise AsmError(f"Cannot parse directive '{text}'")
        name, arg = m.group(1).lower(), m.group(2).strip()
        p = self.program
        if name == ".program":
            if self.seen_program:
                self.finish_program()
                p = self.program = Program(defines=dict(self.globals))
                self.symbols = dict(self.globals)
                self.stmts = []
                self._wrap_seen = False
            else:
                self.globals = dict(p.defines)
            self.seen_program = True
            p.line = lineno
            if not arg:
                raise AsmError(".program needs a name")
            p.name = arg.split()[0]
            if any(q.name == p.name for q in self.programs):
                raise AsmError(f"Program '{p.name}' defined twice")
        elif name == ".origin":
            p.origin = self.ev(arg, lineno, lo=0, hi=31, what="origin")
        elif name == ".side_set":
            if self.stmts:
                raise AsmError(".side_set must come before the first instruction")
            parts = arg.split()
            if not parts:
                raise AsmError(".side_set needs a bit count")
            count = self.ev(parts[0], lineno, lo=1, hi=5, what="side-set count")
            flags = [x.lower() for x in parts[1:]]
            bad = [x for x in flags if x not in ("opt", "pindirs")]
            if bad:
                raise AsmError(f"Unknown .side_set option '{bad[0]}'")
            p.side_set = SideSet(count, "opt" in flags, "pindirs" in flags)
            if p.side_set.field_bits > 5:
                raise AsmError("side-set bits (including opt enable) exceed 5")
        elif name == ".wrap_target":
            p.wrap_target = len(self.stmts)
        elif name == ".wrap":
            if not self.stmts:
                raise AsmError(".wrap needs a preceding instruction")
            p.wrap_top = len(self.stmts) - 1
            self._wrap_seen = True
        elif name == ".define":
            m2 = re.match(rf"(?:public\s+)?({_IDENT})\s+(.+)$", arg, re.I)
            if not m2:
                raise AsmError("Usage: .define [public] NAME value")
            sym, expr = m2.group(1), m2.group(2)
            if sym in self.symbols:
                raise AsmError(f"'{sym}' already defined")
            v = self.ev(expr, lineno)
            self.symbols[sym] = v
            p.defines[sym] = v
        elif name == ".word":
            self.stmts.append(_Stmt(lineno, text, len(self.stmts), is_word=True))
        elif name in _IGNORED_DIRECTIVES:
            pass
        else:
            self.warn(lineno, f"Directive {name} is not supported and was ignored")

    # -- pass 2: encode ----------------------------------------------------- #
    def run(self) -> AsmResult:
        self.pass1()
        self.finish_program()
        first_is_bad = any(d.severity == "error" and not d.program for d in self.diags)
        return AsmResult(None if first_is_bad else self.programs[0], sorted(self.diags, key=lambda d: d.line),
                         self.sim, self.programs)

    def finish_program(self):
        """Encode the statements of the current program, now that all of its labels are known."""
        p = self.program
        n = len(self.stmts)
        if n > 32:
            self.err(self.stmts[32].line, f"Program has {n} instructions; PIO memory holds 32")
        if n == 0 and not any(d.severity == "error" and d.program in (None, len(self.programs)) for d in self.diags):
            self.err(0, "No instructions")
        for st in self.stmts[:32]:
            try:
                p.instructions.append(self.encode(st))
            except AsmError as e:
                self.err(e.line or st.line, e.message)
        if n:
            if not self._wrap_seen:
                p.wrap_top = n - 1
            if p.wrap_target >= n:
                self.err(0, ".wrap_target is after the last instruction")
            if p.wrap_top < p.wrap_target:
                self.warn(0, ".wrap is before .wrap_target")
        self.programs.append(p)

    def encode(self, st: _Stmt) -> Instruction:
        line = st.line
        p = self.program
        if st.is_word:
            v = self.ev(st.text[5:], line, lo=0, hi=0xFFFF, what=".word")
            return Instruction(st.addr, v, line, st.text)

        m = re.match(rf"^({_IDENT})\b\s*(.*)$", st.text)
        if not m:
            raise AsmError(f"Cannot parse '{st.text}'", line)
        mnem, rest = m.group(1).lower(), m.group(2)

        # [delay] -----------------------------------------------------------
        brackets = re.findall(r"\[(.*?)\]", rest)
        if len(brackets) > 1:
            raise AsmError("Only one [delay] allowed", line)
        delay_expr = brackets[0] if brackets else None
        rest = re.sub(r"\[.*?\]", " ", rest)
        # side <value> -------------------------------------------------------
        side_expr = None
        sm = re.search(r"\bside\b\s*(.*)$", rest, re.I)
        if sm:
            side_expr = sm.group(1).strip()
            rest = rest[: sm.start()]
        rest = rest.strip()

        ss = p.side_set
        delay = self.ev(delay_expr, line, what="delay") if delay_expr is not None else 0
        max_delay = (1 << ss.delay_bits) - 1
        if not 0 <= delay <= max_delay:
            raise AsmError(
                f"Delay {delay} out of range (0..{max_delay} with {ss.field_bits} side-set bit(s))",
                line,
            )
        side_val: Optional[int] = None
        if side_expr is not None:
            if ss.count == 0:
                raise AsmError("'side' used but no .side_set declared", line)
            if side_expr == "":
                raise AsmError("'side' needs a value", line)
            side_val = self.ev(side_expr, line, what="side-set value")
            if not 0 <= side_val < (1 << ss.count):
                raise AsmError(f"Side-set value {side_val} needs more than {ss.count} bit(s)", line)
        if side_val is None and ss.count and not ss.optional:
            raise AsmError("'side' is required on every instruction unless .side_set is 'opt'", line)

        if side_val is None:
            side_field = 0
        elif ss.optional:
            side_field = (1 << ss.count) | side_val
        else:
            side_field = side_val
        dfield = (side_field << ss.delay_bits) | delay

        op, arg = self.encode_body(mnem, rest, line, st)
        opcode = (op << 13) | (dfield << 8) | arg
        return Instruction(st.addr, opcode, line, st.text, delay, side_val)

    def encode_body(self, mnem: str, rest: str, line: int, st: _Stmt):
        """Return (3-bit major opcode, low 8 bits)."""
        if mnem == "nop":
            if rest:
                raise AsmError("nop takes no operands", line)
            return 5, (2 << 5) | 2  # mov y, y
        if mnem == "jmp":
            cond = 0
            target = rest
            for rx, code in _JMP_COND_RE:
                m = rx.match(rest)
                if m:
                    cond, target = code, m.group(1)
                    break
            if not target.strip():
                raise AsmError("jmp needs a target", line)
            addr = self.ev(target, line, lo=0, hi=31, what="jump target")
            if addr >= len(self.stmts):
                raise AsmError(f"Jump target {addr} is beyond the end of the program", line)
            return 0, (cond << 5) | addr
        if mnem == "wait":
            m = re.match(r"^(?:(.+?)\s+)?(gpio|pin|irq)\b\s*,?\s*(.+?)(?:\s+(rel))?$", rest, re.I)
            if not m:
                raise AsmError("Usage: wait [0|1] gpio|pin|irq <index> [rel]", line)
            pol = self.ev(m.group(1), line, lo=0, hi=1, what="polarity") if m.group(1) else 1
            src = {"gpio": 0, "pin": 1, "irq": 2}[m.group(2).lower()]
            idx = self.ev(m.group(3), line, lo=0, hi=31 if src < 2 else 7, what="index")
            if m.group(4):
                if src != 2:
                    raise AsmError("'rel' only applies to irq", line)
                idx |= 0x10
            return 1, (pol << 7) | (src << 5) | idx
        if mnem in ("in", "out"):
            m = re.match(r"^(\w+)\b\s*,?\s*(.+)$", rest)
            if not m:
                raise AsmError(f"Usage: {mnem} <target>, <bit count>", line)
            table = _IN_SOURCES if mnem == "in" else _OUT_DESTS
            key = m.group(1).lower()
            if key not in table:
                raise AsmError(f"Unknown {mnem} {'source' if mnem == 'in' else 'destination'} '{m.group(1)}'", line)
            bits = self.ev(m.group(2), line, lo=1, hi=32, what="bit count")
            return (2 if mnem == "in" else 3), (table[key] << 5) | (bits & 0x1F)
        if mnem in ("push", "pull"):
            words = rest.lower().replace(",", " ").split()
            flag_word = "iffull" if mnem == "push" else "ifempty"
            flag = block = 0
            block = 1
            for w in words:
                if w == flag_word:
                    flag = 1
                elif w == "block":
                    block = 1
                elif w == "noblock":
                    block = 0
                else:
                    raise AsmError(f"Unexpected '{w}' after {mnem}", line)
            return 4, ((1 if mnem == "pull" else 0) << 7) | (flag << 6) | (block << 5)
        if mnem == "mov":
            m = re.match(r"^(\w+)\b\s*,?\s*(.+)$", rest)
            if not m:
                raise AsmError("Usage: mov <dest>, [!|~|::]<source>", line)
            dkey = m.group(1).lower()
            if dkey == "pindirs":
                raise AsmError("mov pindirs only exists on the RP2350, and the RP2040 is simulated", line)
            if dkey not in _MOV_DESTS:
                raise AsmError(f"Unknown mov destination '{m.group(1)}'", line)
            sm = re.match(r"^(!|~|::)?\s*(\w+)$", m.group(2).strip())
            if not sm:
                raise AsmError(f"Cannot parse mov source '{m.group(2).strip()}'", line)
            skey = sm.group(2).lower()
            if skey not in _MOV_SRCS:
                raise AsmError(f"Unknown mov source '{sm.group(2)}'", line)
            opr = {None: 0, "!": 1, "~": 1, "::": 2}[sm.group(1)]
            return 5, (_MOV_DESTS[dkey] << 5) | (opr << 3) | _MOV_SRCS[skey]
        if mnem == "irq":
            m = re.match(r"^(?:(set|nowait|wait|clear)\b\s*,?\s*)?(.+?)(?:\s+(rel))?$", rest, re.I)
            if not m:
                raise AsmError("Usage: irq [set|nowait|wait|clear] <n> [rel]", line)
            mode = (m.group(1) or "set").lower()
            idx = self.ev(m.group(2), line, lo=0, hi=7, what="irq number")
            if m.group(3):
                idx |= 0x10
            clr = 1 if mode == "clear" else 0
            wt = 1 if mode == "wait" else 0
            return 6, (clr << 6) | (wt << 5) | idx
        if mnem == "set":
            m = re.match(r"^(\w+)\b\s*,?\s*(.+)$", rest)
            if not m:
                raise AsmError("Usage: set <pins|x|y|pindirs>, <0..31>", line)
            key = m.group(1).lower()
            if key not in _SET_DESTS:
                raise AsmError(f"Unknown set destination '{m.group(1)}'", line)
            v = self.ev(m.group(2), line, lo=0, hi=31, what="set value")
            return 7, (_SET_DESTS[key] << 5) | v
        raise AsmError(f"Unknown instruction '{mnem}'", line)


def _name(table: Dict[str, int], code: int) -> str:
    """The name encoded as ``code``; ValueError if there is none."""
    return next((name for name, c in table.items() if c == code), "") or _reserved()


def _reserved():
    raise ValueError("reserved encoding")


def _disassemble_body(major: int, low: int) -> str:
    dest, low5 = low >> 5, low & 0x1F
    bits = low5 or 32
    if major == 0:
        cond = ["", "!x, ", "x--, ", "!y, ", "y--, ", "x!=y, ", "pin, ", "!osre, "][dest]
        return f"jmp {cond}{low5}"
    if major == 1:
        src = dest & 3
        if src == 3 or (src == 2 and low5 & 0x08):
            _reserved()
        index = f"{low5 & 7}{' rel' if low5 & 0x10 else ''}" if src == 2 else low5
        return f"wait {low >> 7} {['gpio', 'pin', 'irq'][src]} {index}"
    if major == 2:
        return f"in {_name(_IN_SOURCES, dest)}, {bits}"
    if major == 3:
        return f"out {_name(_OUT_DESTS, dest)}, {bits}"
    if major == 4:
        if low5:
            _reserved()
        name, flag = ("pull", " ifempty") if low & 0x80 else ("push", " iffull")
        return f"{name}{flag if low & 0x40 else ''} {'block' if low & 0x20 else 'noblock'}"
    if major == 5:
        if low == 0x42:
            return "nop"
        op = (low >> 3) & 3
        if op == 3:
            _reserved()
        return f"mov {_name(_MOV_DESTS, dest)}, {['', '~', '::'][op]}{_name(_MOV_SRCS, low & 7)}"
    if major == 6:
        if low & 0x88:
            _reserved()
        mode = "clear" if low & 0x40 else "wait" if low & 0x20 else "set"
        return f"irq {mode} {low & 7}{' rel' if low & 0x10 else ''}"
    return f"set {_name(_SET_DESTS, dest)}, {low5}"


def disassemble(opcode: int, side_set: Optional[SideSet] = None) -> str:
    """Source text for an opcode, given the program's side-set; ``.word`` if it has none."""
    ss = side_set or SideSet()
    try:
        text = _disassemble_body((opcode >> 13) & 7, opcode & 0xFF)
    except ValueError:
        return f".word 0x{opcode:04X}"
    field = (opcode >> 8) & 0x1F
    side, delay = field >> ss.delay_bits, field & ((1 << ss.delay_bits) - 1)
    if ss.count and (not ss.optional or side >> ss.count):
        text += f" side {side & ((1 << ss.count) - 1)}"
    return text + (f" [{delay}]" if delay else "")


def _relocate(program: Program, offset: int) -> Program:
    """The program at another offset. Like the SDK, this only changes the targets of JMP instructions."""
    by = offset - program.offset
    if not by:
        return program
    return replace(
        program,
        instructions=[
            replace(i, addr=i.addr + by, opcode=i.opcode + by if i.opcode >> 13 == 0 else i.opcode)
            for i in program.instructions
        ],
        wrap_target=program.wrap_target + by,
        wrap_top=program.wrap_top + by,
        labels={name: addr + by for name, addr in program.labels.items()},
        offset=offset,
    )


def place_programs(programs: List[Program]) -> List[Program]:
    """Give each program its place in the 32 instructions of memory: at its .origin if it has one, and
    the others in order at the lowest address where they fit. Raises AsmError when they do not."""
    taken = [False] * 32
    placed: List[Optional[Program]] = [None] * len(programs)
    for i in sorted(range(len(programs)), key=lambda i: programs[i].origin is None):
        p, n = programs[i], len(programs[i])
        if p.origin is None:
            offsets = [a for a in range(33 - n) if not any(taken[a:a + n])]
            if not offsets:
                total = sum(map(len, programs))
                raise AsmError(f"No room for program '{p.name}': the programs in use have {total} instructions, "
                               "and PIO memory holds 32", p.line)
            offset = offsets[0]
        else:
            offset = p.origin
            if offset + n > 32 or any(taken[offset:offset + n]):
                raise AsmError(f"No room for program '{p.name}' at its .origin {offset}", p.line)
        taken[offset:offset + n] = [True] * n
        placed[i] = _relocate(p, offset)
    return placed


def assemble_instruction(text: str, program: Program) -> int:
    """The opcode of a single instruction that uses the side-set, labels and defines of ``program``.
    A number is taken as the opcode itself. Raises AsmError."""
    asm = _Assembler("")
    asm.program = program
    asm.symbols = {**program.labels, **program.defines}
    asm.stmts = [_Stmt(0, "", n) for n in range(program.offset + len(program))]  # what a jump can go to
    text = re.split(r";|//", text)[0].strip()
    if re.match(r"\d", text):
        text = ".word " + text
    if not text:
        raise AsmError("Enter an instruction")
    if text.startswith(".") and not text.lower().startswith(".word"):
        raise AsmError("Enter an instruction, not a directive")
    return asm.encode(_Stmt(0, text, 0, is_word=text.startswith("."))).opcode


def assemble(source: str) -> AsmResult:
    """Assemble PIO source text. Never raises; inspect ``result.errors``."""
    asm = _Assembler(source)
    try:
        return asm.run()
    except Exception as e:  # a bug here must show up as an error, not leave stale code runnable
        diag = Diagnostic(0, f"Internal assembler error: {type(e).__name__}: {e}")
        return AsmResult(None, [*asm.diags, diag], asm.sim)
