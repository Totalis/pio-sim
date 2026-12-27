"""Connects the programs in a source file with the state machines that run them."""

from __future__ import annotations

from dataclasses import replace
from typing import Dict

from .pioasm import AsmError, AsmResult, Diagnostic, Program, place_programs
from .simfile import SimSetup


def link(res: AsmResult, setup: SimSetup) -> AsmResult:
    """Find the program of each state machine and place those in use in memory. Returns ``res`` with
    ``machines`` filled in, and with diagnostics to match: errors in programs that are not used become
    warnings. State machines without a usable program get an empty one."""
    index = {p.name: i for i, p in reversed(list(enumerate(res.programs)))}
    uses: Dict[int, int] = {}  # state machine -> index of its program
    extra = []
    for number, machine in setup.machines.items():
        if not machine.program and res.programs:
            uses[number] = 0
        elif machine.program in index:
            uses[number] = index[machine.program]
        elif res.programs:
            extra.append(Diagnostic(0, f"SM{number}: there is no program '{machine.program}'"))
    used = set(uses.values())

    for d in res.diagnostics:
        if d.severity == "error" and d.program is not None and res.programs and d.program not in used:
            d = replace(d, severity="warning", message=f"{d.message} (in program '{res.programs[d.program].name}', "
                                                       "which is not used)")
        extra.append(d)
    for i, p in enumerate(res.programs):
        if i not in used:
            extra.append(Diagnostic(p.line, f"No state machine runs program '{p.name}'", "warning", i))

    bad = {d.program for d in res.diagnostics if d.severity == "error"}
    usable = [] if None in bad else sorted(used - bad)
    try:
        placed = dict(zip(usable, place_programs([res.programs[i] for i in usable])))
    except AsmError as e:
        placed = {}
        extra.append(Diagnostic(e.line, e.message))
    machines = {number: placed.get(uses.get(number), Program()) for number in setup.machines}
    return replace(res, machines=machines, diagnostics=sorted(extra, key=lambda d: d.line), program=machines[0])
