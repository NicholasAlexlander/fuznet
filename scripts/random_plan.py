#!/usr/bin/env python3
"""Pure-random legal implementation-sequence sampler.

This is intentionally separate from the v2 generator.  It keeps only the
Vivado phase DAG:

    opt_design* -> place_design -> power/phys* -> route_design -> phys*

All action counts, choices, repetitions and order inside a legal window are
uniform random.  There is no coverage, feature policy, similarity filter,
known root, campaign state or feedback.
"""

from __future__ import annotations

import argparse
import json
import random
from pathlib import Path

from run_variants import (
    LOGIC_DEFAULT,
    LOGIC_EXTRA,
    PHYSICAL_PRE,
    PHYSICAL_POST,
    PLACE,
    POWER_SCOPES,
    ROUTE,
    generate_tcl,
)


PRE_LIMIT = 7
MID_LIMIT = 8
POST_LIMIT = 4


def _power_commands(rng: random.Random) -> list[str]:
    scope = rng.choice(POWER_SCOPES)
    return [
        "set_power_opt -cell_types none",
        f"set_power_opt -cell_types {{{scope}}}",
        "power_opt_design",
    ]


def _pre_actions(rng: random.Random) -> tuple[list[str], list[str]]:
    options = [None, *LOGIC_DEFAULT, *LOGIC_EXTRA]
    count = rng.randint(0, 2 * PRE_LIMIT)
    logic = []
    for _ in range(count):
        option = rng.choice(options)
        logic.append("opt_design" if option is None else f"opt_design {option}")
    rng.shuffle(logic)

    power = []
    for _ in range(rng.randint(0, 2)):
        power.extend(_power_commands(rng))
    return logic, power


def _mid_actions(rng: random.Random) -> list[str]:
    actions = []
    if rng.random() < 0.5:
        actions.append("place_design -post_place_opt")

    for _ in range(rng.randint(0, 2 * MID_LIMIT)):
        actions.append(f"phys_opt_design {rng.choice(PHYSICAL_PRE)}")
    for _ in range(rng.randint(0, 2)):
        actions.extend(_power_commands(rng))
    rng.shuffle(actions)
    return actions


def _post_actions(rng: random.Random) -> list[str]:
    actions = [f"phys_opt_design {rng.choice(PHYSICAL_POST)}"
               for _ in range(rng.randint(0, 2 * POST_LIMIT))]
    rng.shuffle(actions)
    return actions


def random_stages(rng: random.Random) -> dict[str, list[str]]:
    """Return one legal pure-random sequence in run_variants stage format."""
    logic, power_pre = _pre_actions(rng)
    return {
        "logic": logic,
        "power_pre": power_pre,
        "place": [rng.choice(PLACE)],
        "physical_pre": _mid_actions(rng),
        "route": [rng.choice(ROUTE)],
        "physical_post": _post_actions(rng),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("netlist", type=Path)
    parser.add_argument("case_json", type=Path, nargs="?")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--plan-json", type=Path)
    args = parser.parse_args()

    case_data = {}
    if args.case_json and args.case_json.is_file():
        case_data = json.loads(args.case_json.read_text())
    info = {
        "top": case_data.get("top", "top"),
        "part": case_data.get("part", "xc7a35ticsg324-1L"),
        "clock_period": float(case_data.get("clock_period", 10.0)),
    }
    rng = random.Random(args.seed)
    stages = random_stages(rng)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(generate_tcl(stages, info, args.threads, skeleton=True))
    if args.plan_json:
        args.plan_json.parent.mkdir(parents=True, exist_ok=True)
        args.plan_json.write_text(json.dumps({
            "schema": 1,
            "kind": "pure-random",
            "seed": args.seed,
            "stages": stages,
            "action_count": sum(len(v) for v in stages.values()),
        }, indent=2) + "\n")
    print(f"wrote {args.output} ({sum(len(v) for v in stages.values())} commands)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
