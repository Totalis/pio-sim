"""Reading/writing the ``; @sim key=value`` header that stores simulator setup
(pin mapping, shift options, TX words, input drivers) inside a .pio source file.

Example::

    ; @sim out_base=0 out_count=1 autopull=true pull_threshold=8
    ; @sim tx=[0x55, 0x41] drive0=clock:16 drive1=bits:0100110:8:20
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Tuple

from .engine import Pattern, SMConfig, Wave


@dataclass
class SimSetup:
    config: SMConfig = field(default_factory=SMConfig)
    tx: List[int] = field(default_factory=list)
    drivers: Dict[int, object] = field(default_factory=dict)
    static_inputs: int = 0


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


def parse(directives: Dict[str, str]) -> Tuple[SimSetup, List[str]]:
    """Build a SimSetup from assembler-collected directives; returns (setup, problems)."""
    setup = SimSetup()
    problems: List[str] = []
    cfg = setup.config
    for key, val in directives.items():
        try:
            if key == "tx":
                setup.tx = [_to_int(x) for x in val.strip("[]").split(",") if x.strip()]
            elif key == "inputs":
                setup.static_inputs = _to_int(val)
            elif re.fullmatch(r"drive\d+", key):
                pin = int(key[5:])
                if not 0 <= pin <= 31:
                    raise ValueError("pin must be 0..31")
                setup.drivers[pin] = parse_driver(val)
            elif hasattr(cfg, key):
                cur = getattr(cfg, key)
                setattr(cfg, key, _to_bool(val) if isinstance(cur, bool) else _to_int(val))
            else:
                problems.append(f"@sim: unknown key '{key}'")
        except (ValueError, IndexError) as e:
            problems.append(f"@sim {key}={val}: {e}")
    return setup, problems


def format_header(setup: SimSetup) -> str:
    """Render a setup as ``; @sim`` comment lines (only non-default values)."""
    default = SMConfig()
    items = []
    for k, v in setup.config.to_dict().items():
        if v != getattr(default, k):
            items.append(f"{k}={str(v).lower() if isinstance(v, bool) else v}")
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


_SIM_LINE = re.compile(r"^\s*(?:;|//)\s*@sim\b.*$", re.M)


def replace_header(source: str, header: str) -> str:
    """Remove existing ``@sim`` lines from ``source`` and put ``header`` at the top."""
    body = _SIM_LINE.sub("", source)
    body = re.sub(r"\A\n+", "", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return (header + "\n" + body) if header else body
