"""Reading/writing the ``; @sim key=value`` header that stores simulator setup
(pin mapping, shift options, TX words, input drivers) inside a .pio source file.

Example::

    ; @sim out_base=0 out_count=1 autopull=true pull_threshold=8
    ; @sim tx=[0x55, 0x41] drive0=clock:16 drive1=bits:0100110:8:20
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional, Tuple

from .engine import FIFO_JOINS, MASK32, Pattern, SMConfig, Wave, round_divider


@dataclass
class SimSetup:
    config: SMConfig = field(default_factory=SMConfig)
    tx: List[int] = field(default_factory=list)
    drivers: Dict[int, object] = field(default_factory=dict)
    static_inputs: int = 0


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


def _set_key(setup: SimSetup, key: str, val: str) -> Optional[str]:
    """Apply one ``key=value``. Returns a problem message (leaving ``setup`` alone) if it is bad."""
    try:
        drive = _DRIVE_KEY.fullmatch(key)
        if key == "tx":
            setup.tx = [_to_int(x) & MASK32 for x in val.strip("[]").split(",") if x.strip()]
        elif key == "inputs":
            setup.static_inputs = _to_int(val) & MASK32
        elif drive:
            pin = int(drive.group(1))
            if not 0 <= pin <= 31:
                raise ValueError("pin must be 0..31")
            setup.drivers[pin] = parse_driver(val)
        elif key in _CONFIG_KEYS:
            if isinstance(getattr(setup.config, key), bool):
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
            setattr(setup.config, key, v)
        elif key not in _OLD_KEYS:
            return f"@sim: unknown key '{key}'"
    except (ValueError, IndexError) as e:
        return f"@sim {key}={val}: {e}"
    return None


def _clear_key(setup: SimSetup, key: str):
    """Put one setting back to its default."""
    drive = _DRIVE_KEY.fullmatch(key)
    if key == "tx":
        setup.tx = []
    elif key == "inputs":
        setup.static_inputs = 0
    elif drive:
        setup.drivers.pop(int(drive.group(1)), None)
    elif key in _CONFIG_KEYS:
        setattr(setup.config, key, getattr(SMConfig(), key))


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
    for key, val in new.items():
        if old.get(key) != val:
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


def format_header(setup: SimSetup) -> str:
    """Render a setup as ``; @sim`` comment lines (only non-default values)."""
    default = SMConfig()
    items = []
    for k, v in setup.config.to_dict().items():
        if v != getattr(default, k):
            items.append(f"{k}={_format_setting(k, v)}")
    lines = []
    if items:
        lines.append("; @sim " + " ".join(items))
    extra = []
    if setup.tx:
        extra.append("tx=[" + ", ".join(f"0x{w:X}" for w in setup.tx) + "]")
    if setup.static_inputs:
        extra.append(f"inputs=0x{setup.static_inputs:X}")
    for pin in sorted(setup.drivers):
        extra.append(f"drive{pin}={format_driver(setup.drivers[pin])}")
    if extra:
        lines.append("; @sim " + " ".join(extra))
    return "\n".join(lines)


_SIM_LINE = re.compile(r"^[ \t]*(?:;|//)[ \t]*@sim\b.*(?:\n|\Z)", re.M)


def replace_header(source: str, header: str) -> str:
    """Remove existing ``@sim`` lines from ``source`` and put ``header`` at the top, leaving
    everything else exactly as it was."""
    body = _SIM_LINE.sub("", source)
    return (header + "\n" + body) if header else body
