"""Reading/writing the ``; @sim key=value`` header that stores simulator setup
(pin mapping, shift options, TX words, input drivers) inside a .pio source file.

Example::

    ; @sim out_base=0 out_count=1 autopull=true pull_threshold=8
    ; @sim tx=[0x55, 0x41] drive0=clock:16 drive1=bits:0100110:8:20

These are for state machine 0, which runs the first program unless ``program=name`` says otherwise.
A line with ``sm=`` is for another one, and adds it::

    ; @sim sm=1 program=uart_rx in_base=5 autopush=true push_threshold=8
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional, Tuple

from .engine import FIFO_JOINS, MASK32, MachineSetup, Pattern, SMConfig, Wave, round_divider


@dataclass
class SimSetup:
    machines: Dict[int, MachineSetup] = field(default_factory=lambda: {0: MachineSetup()})  # always has number 0
    drivers: Dict[int, object] = field(default_factory=dict)
    static_inputs: int = 0

    @property
    def config(self) -> SMConfig:
        return self.machines[0].config

    @property
    def tx(self) -> List[int]:
        return self.machines[0].tx


def read_source(path: str) -> Tuple[str, Optional[str]]:
    """Read a source file whatever its encoding: UTF-8 or UTF-16, with or without a byte-order
    mark, else Windows-1252. Returns (text, a note for the user if it was not UTF-8)."""
    with open(path, "rb") as f:
        raw = f.read()
    note = None
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        text, note = raw.decode("utf-16", errors="replace"), "UTF-16"
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text, note = raw.decode("cp1252", errors="replace"), "Windows-1252"
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text, f"Read as {note} text; saving will convert it to UTF-8" if note else None


def _to_bool(v: str) -> bool:
    return v.strip().lower() in ("1", "true", "yes", "on")


def _to_int(v: str) -> int:
    return int(v.strip(), 0)


def parse_driver(spec: str):
    """``clock:<period>[:<phase>]`` or ``bits:<0101>:<cycles/bit>[:<start>[:repeat|once[:<idle>]]]``."""
    parts = spec.strip().split(":")
    kind = parts[0].lower()
    if kind == "clock":
        return Wave(max(2, _to_int(parts[1])), _to_int(parts[2]) if len(parts) > 2 else 0)
    if kind == "bits":
        bits = parts[1].replace("_", "").replace(" ", "")
        if set(bits) - {"0", "1"}:
            raise ValueError("bits must be 0/1")
        return Pattern(
            bits,
            max(1, _to_int(parts[2])) if len(parts) > 2 else 8,
            _to_int(parts[3]) if len(parts) > 3 else 0,
            len(parts) > 4 and parts[4].lower() == "repeat",
            _to_int(parts[5]) if len(parts) > 5 else 1,
        )
    raise ValueError(f"unknown driver '{kind}'")


def format_driver(d) -> str:
    if isinstance(d, Wave):
        return f"clock:{d.period}" + (f":{d.phase}" if d.phase else "")
    s = f"bits:{d.bits}:{d.cycles_per_bit}:{d.start}:{'repeat' if d.repeat else 'once'}"
    return s + (f":{d.idle}" if d.idle != 1 else "")


# Allowed values of the integer SMConfig settings (init_* registers take any 32-bit value).
_RANGES = {
    "in_base": (0, 31),
    "out_base": (0, 31),
    "out_count": (0, 32),
    "set_base": (0, 31),
    "set_count": (0, 5),
    "sideset_base": (0, 31),
    "jmp_pin": (0, 31),
    "push_threshold": (1, 32),
    "pull_threshold": (1, 32),
    "status_sel": (0, 1),
    "status_n": (0, 15),
    "out_en_sel": (0, 31),
    "start_pc": (0, 31),
}
_CONFIG_KEYS = {f.name for f in fields(SMConfig)}
_OLD_KEYS = {"input_delay"}  # settings of earlier versions, accepted in files but without effect
_DRIVE_KEY = re.compile(r"drive(\d+)")


def _split_key(key: str) -> Tuple[str, str]:
    """(state machine, setting) of a key as in AsmResult.sim_directives."""
    number, dot, setting = key.rpartition(".")
    return (number, setting) if dot else ("0", key)


def _is_shared(setting: str) -> bool:
    """Whether a setting is one for all of the state machines."""
    return setting in ("inputs", "sync_bypass") or bool(_DRIVE_KEY.fullmatch(setting))


def _set_key(setup: SimSetup, key: str, val: str) -> Optional[str]:
    """Apply one ``key=value``. Returns a problem message (leaving ``setup`` alone) if it is bad."""
    number, key = _split_key(key)
    where = "@sim" if number == "0" else f"@sim sm={number}"
    if number not in ("0", "1", "2", "3"):
        return f"@sim sm={number}: must be 0..3" if key == "sm" else None
    if int(number) not in setup.machines:
        setup.machines[int(number)] = MachineSetup(SMConfig(sync_bypass=setup.config.sync_bypass))
    machine = setup.machines[int(number)]
    try:
        drive = _DRIVE_KEY.fullmatch(key)
        if number != "0" and _is_shared(key):
            raise ValueError("this is for all state machines, so put it on a line without sm=")
        if key == "sm":
            pass
        elif key == "program":
            machine.program = val
        elif key == "tx":
            machine.tx = [_to_int(x) & MASK32 for x in val.strip("[]").split(",") if x.strip()]
        elif key == "inputs":
            setup.static_inputs = _to_int(val) & MASK32
        elif drive:
            pin = int(drive.group(1))
            if not 0 <= pin <= 31:
                raise ValueError("pin must be 0..31")
            setup.drivers[pin] = parse_driver(val)
        elif key in _CONFIG_KEYS:
            if isinstance(getattr(machine.config, key), bool):
                v = _to_bool(val)
            elif key == "fifo_join":
                v = val.strip().lower()
                if v not in FIFO_JOINS:
                    raise ValueError(f"must be one of {', '.join(FIFO_JOINS)}")
            elif key == "clock_divider":
                v = float(val)
                if not 1 <= v <= 65536:
                    raise ValueError("must be 1..65536")
                v = round_divider(v)
            elif key in _RANGES:
                v = _to_int(val)
                lo, hi = _RANGES[key]
                if not lo <= v <= hi:
                    raise ValueError(f"must be {lo}..{hi}")
            else:
                v = _to_int(val) & MASK32
            for m in setup.machines.values() if _is_shared(key) else [machine]:
                setattr(m.config, key, v)
        elif key not in _OLD_KEYS:
            return f"{where}: unknown key '{key}'"
    except (ValueError, IndexError) as e:
        return f"{where} {key}={val}: {e}"
    return None


def _clear_key(setup: SimSetup, key: str):
    """Put one setting back to its default, or remove a state machine."""
    number, key = _split_key(key)
    machine = setup.machines.get(int(number)) if number.isdigit() else None
    if machine is None:
        return
    drive = _DRIVE_KEY.fullmatch(key)
    if number != "0" and _is_shared(key):
        return
    if key == "sm":
        del setup.machines[int(number)]
    elif key == "program":
        machine.program = ""
    elif key == "tx":
        machine.tx = []
    elif key == "inputs":
        setup.static_inputs = 0
    elif drive:
        setup.drivers.pop(int(drive.group(1)), None)
    elif key in _CONFIG_KEYS:
        for m in setup.machines.values() if _is_shared(key) else [machine]:
            setattr(m.config, key, getattr(SMConfig(), key))


def parse(directives: Dict[str, str]) -> Tuple[SimSetup, List[str]]:
    """Build a SimSetup from assembler-collected directives; returns (setup, problems)."""
    setup = SimSetup()
    problems = [_set_key(setup, key, val) for key, val in directives.items()]
    return setup, [p for p in problems if p]


def apply_changes(setup: SimSetup, old: Dict[str, str], new: Dict[str, str]) -> List[str]:
    """Apply to ``setup`` only the settings that differ between two versions of the header, so
    that editing one ``@sim`` value does not undo others changed in the UI since. A value that
    cannot be parsed (say, half typed) leaves its setting alone. Returns problems in ``new``."""
    for key in old:
        if key not in new:
            _clear_key(setup, key)
    changed = [key for key, val in new.items() if old.get(key) != val]
    # One that was removed in the window comes back with all of its settings when its line is edited
    back = {n for n, _ in map(_split_key, changed) if n.isdigit() and int(n) not in setup.machines}
    for key, val in new.items():
        if key in changed or _split_key(key)[0] in back:
            _set_key(setup, key, val)
    return parse(new)[1]


def _format_setting(key: str, value) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if key == "sync_bypass":
        return f"0x{value:X}"
    return format_divider(value) if key == "clock_divider" else str(value)


def format_divider(value: float) -> str:
    return f"{value:.8f}".rstrip("0").rstrip(".")  # exact: 1/256 has 8 decimals


def _format_machine(machine: MachineSetup) -> List[str]:
    default = SMConfig()
    program = [f"program={machine.program}"] if machine.program else []
    return program + [
        f"{k}={_format_setting(k, v)}" for k, v in machine.config.to_dict().items() if v != getattr(default, k)
    ]


def _format_tx(machine: MachineSetup) -> List[str]:
    return ["tx=[" + ", ".join(f"0x{w:X}" for w in machine.tx) + "]"] if machine.tx else []


def format_header(setup: SimSetup) -> str:
    """Render a setup as ``; @sim`` comment lines (only non-default values)."""
    lines = []
    items = _format_machine(setup.machines[0])
    if items:
        lines.append("; @sim " + " ".join(items))
    extra = _format_tx(setup.machines[0])
    if setup.static_inputs:
        extra.append(f"inputs=0x{setup.static_inputs:X}")
    for pin in sorted(setup.drivers):
        extra.append(f"drive{pin}={format_driver(setup.drivers[pin])}")
    if extra:
        lines.append("; @sim " + " ".join(extra))
    for number, machine in sorted(setup.machines.items()):
        if number:
            items = [i for i in _format_machine(machine) if not i.startswith("sync_bypass=")]
            lines.append(" ".join([f"; @sim sm={number}", *items]))
            if machine.tx:
                lines.append(" ".join([f"; @sim sm={number}", *_format_tx(machine)]))
    return "\n".join(lines)


_SIM_LINE = re.compile(r"^[ \t]*(?:;|//)[ \t]*@sim\b.*(?:\n|\Z)", re.M)


def replace_header(source: str, header: str) -> str:
    """Remove existing ``@sim`` lines from ``source`` and put ``header`` at the top, leaving
    everything else exactly as it was."""
    body = _SIM_LINE.sub("", source)
    return (header + "\n" + body) if header else body
