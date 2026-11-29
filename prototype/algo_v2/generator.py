#!/usr/bin/env python3
"""Standalone prototype of the v2 parameter-sequence generator.

This file is not imported by scripts/run_variants.py.  It mirrors the current
small-parameter pools so the generator can be reviewed and tested in isolation.

Key decisions in this version:
- Keep the place/route skeleton structure unchanged.
- Double each phase's maximum action count and sample it from a flat truncated
  normal centred on the old median (sigma = 0.75 * old maximum).
- Cover every legal phase action and every place/route anchor parameter at
  least once.  Coverage stopping is opt-in and only ends the coverage phase.
- Prefer feature-related actions during coverage, then weight them 3x.
- Reject near-duplicate plans with a 0.90 similarity threshold; after the retry
  budget accept the least-similar candidate.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

# ---------------------------------------------------------------------------
# Pools mirrored from scripts/run_variants.py
# ---------------------------------------------------------------------------

LOGIC_DEFAULT = ['-retarget', '-propconst', '-sweep', '-bufg_opt', '-shift_register_opt']
LOGIC_EXTRA = [
    '-muxf_remap', '-carry_remap', '-control_set_merge',
    '-merge_equivalent_drivers', '-remap', '-aggressive_remap',
    '-resynth_remap', '-resynth_area', '-resynth_seq_area',
    '-dsp_register_opt', '-bram_power_opt', '-memory_opt',
    '-srl_remap_modes {{min_depth_ffs_to_srl 4}}',
    '-srl_remap_modes {{max_depth_srl_to_ffs 4}}',
    '-srl_remap_modes {{target_ff_util 20 target_lutram_util 50}}',
    '-hier_fanout_limit 512', '-hier_fanout_limit 1024',
]
PHYSICAL_PRE_DEFAULT = ['-fanout_opt', '-placement_opt', '-restruct_opt', '-critical_cell_opt']
PHYSICAL_POST_DEFAULT = ['-placement_opt', '-routing_opt', '-restruct_opt', '-critical_cell_opt']
PHYSICAL_PRE = PHYSICAL_PRE_DEFAULT + [
    '-dsp_register_opt', '-bram_register_opt', '-bram_enable_opt',
    '-shift_register_opt', '-critical_pin_opt', '-hold_fix',
    '-aggressive_hold_fix', '-insert_negative_edge_ffs', '-retime']
PHYSICAL_POST = PHYSICAL_POST_DEFAULT + [
    '-clock_opt', '-critical_pin_opt', '-hold_fix', '-aggressive_hold_fix',
    '-insert_negative_edge_ffs', '-retime']
POWER_SCOPES = ('all', 'reg', 'srl', 'bram', 'reg srl', 'none')
LATE_LOGIC = ('-retarget', '-propconst', '-sweep')
REROUTE_OPTIONS = ('-no_psir', '-no_timing_driven', '-tns_cleanup', '-preserve')
PLACE_NO = ('-no_psip', '-no_bufg_opt', '-no_timing_driven')
PLACE_CLOCK = ('balanced', 'intraSLR', 'interSLR')
PLACE_NET = ('low', 'medium', 'high')
ROUTE_TIMING = (None, '-no_timing_driven', '-tns_cleanup')

PHASE_LIMITS = {'pre': 7, 'mid': 8, 'post': 4}
SIGMA_FACTOR = 0.75
SIMILARITY_THRESHOLD = 0.90
SIMILARITY_RETRIES = 20
FEATURE_WEIGHT = 3.0

PLACE_NO_KEY = {switch: 'place:no_' + switch.lstrip('-') for switch in PLACE_NO}
PLACE_CLOCK_KEY = {value: 'place:clock_vtree:' + value for value in PLACE_CLOCK}
PLACE_NET_KEY = {value: 'place:net_delay:' + value for value in PLACE_NET}
ROUTE_TIMING_KEY = {
    '-no_timing_driven': 'route:no_timing_driven',
    '-tns_cleanup': 'route:tns_cleanup',
}
PLACE_ANCHOR_KEYS = set(PLACE_NO_KEY.values()) | set(PLACE_CLOCK_KEY.values()) | set(PLACE_NET_KEY.values())
ROUTE_ANCHOR_KEYS = set(ROUTE_TIMING_KEY.values()) | {'route:no_psir'}


# ---------------------------------------------------------------------------
# Actions, anchors, and plans
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    key: str
    commands: tuple[str, ...]
    phase: str


@dataclass
class Plan:
    pre: list[Action]
    place: Action
    place_keys: frozenset[str]
    mid: list[Action]
    route: Action
    route_keys: frozenset[str]
    post: list[Action]

    def actions(self) -> list[Action]:
        return [*self.pre, self.place, *self.mid, self.route, *self.post]

    def commands(self) -> list[str]:
        return [command for action in self.actions() for command in action.commands]

    def sampled_actions(self) -> list[Action]:
        return [action for action in (*self.pre, *self.mid, *self.post)
                if not action.key.startswith('automatic:')]

    def similarity_items(self) -> list[str]:
        items = [action.key for action in self.pre]
        items.append(self.place.key)
        items.extend(action.key for action in self.mid)
        items.append(self.route.key)
        items.extend(action.key for action in self.post)
        return items

    def to_stages(self) -> dict[str, list[str]]:
        """Render this plan in the stage-dictionary shape used by run_variants."""
        stages: dict[str, list[str]] = {}
        counts: Counter[str] = Counter()

        def add(stage: str, commands: Iterable[str]) -> None:
            counts[stage] += 1
            key = stage if counts[stage] == 1 else f'{stage}-{counts[stage]}'
            stages[key] = list(commands)

        for action in self.pre:
            if action.key.startswith('pre:opt_design '):
                add('logic', action.commands)
            elif action.key.startswith('pre:power:'):
                add('power_pre', action.commands)
            else:
                raise ValueError(f'unknown pre-place action: {action.key}')
        add('place', self.place.commands)
        for action in self.mid:
            if action.key.startswith('mid:opt_design '):
                add('logic_placed', action.commands)
            elif action.key.startswith('mid:power:'):
                add('power_post', action.commands)
            elif action.key == 'mid:place_design -post_place_opt':
                add('place_post', action.commands)
            elif action.key.startswith('mid:phys_opt_design '):
                add('physical_pre', action.commands)
            else:
                raise ValueError(f'unknown post-place action: {action.key}')
        add('route', self.route.commands)
        for action in self.post:
            if action.key.startswith('post:opt_design '):
                add('logic_routed', action.commands)
            elif action.key.startswith('post:phys_opt_design '):
                add('physical_post', action.commands)
            elif action.key.startswith('post:route_design '):
                add('reroute', action.commands)
            elif action.key.startswith('automatic:repair:'):
                add('repair', action.commands)
            elif action.key.startswith('automatic:cleanup:'):
                add('reroute_cleanup', action.commands)
            else:
                raise ValueError(f'unknown post-route action: {action.key}')
        return stages


@dataclass(frozen=True)
class Outcome:
    """One verification outcome fed back into the generator."""
    status: str
    mismatch: tuple[int, tuple[str, ...]] | None = None
    export_hash: str | None = None
    crash: bool = False
    failure_kind: str | None = None
    root_cause: str | None = None


def _logic_action(phase: str, option: str) -> Action:
    return Action(f'{phase}:opt_design {option}', (f'opt_design {option}',), phase)


def _phys_action(phase: str, option: str) -> Action:
    return Action(f'{phase}:phys_opt_design {option}', (f'phys_opt_design {option}',), phase)


def _power_action(phase: str, scope: str) -> Action:
    return Action(
        f'{phase}:power:{scope}',
        ('set_power_opt -cell_types none',
         f'set_power_opt -cell_types {{{scope}}}',
         'power_opt_design'),
        phase,
    )


def build_pools() -> dict[str, list[Action]]:
    pre = [_logic_action('pre', option) for option in LOGIC_DEFAULT + LOGIC_EXTRA]
    pre += [_power_action('pre', scope) for scope in POWER_SCOPES]
    mid = [_logic_action('mid', option) for option in LATE_LOGIC]
    mid += [_power_action('mid', scope) for scope in POWER_SCOPES]
    mid.append(Action('mid:place_design -post_place_opt', ('place_design -post_place_opt',), 'mid'))
    mid += [_phys_action('mid', option) for option in PHYSICAL_PRE]
    post = [_logic_action('post', option) for option in LATE_LOGIC]
    post += [_phys_action('post', option) for option in PHYSICAL_POST]
    post += [Action(f'post:route_design {option}', (f'route_design {option}',), 'post')
             for option in REROUTE_OPTIONS]
    return {'pre': pre, 'mid': mid, 'post': post}


def make_place(*, switches: Sequence[str] = (), clock: str | None = None,
               net: str | None = None) -> tuple[Action, frozenset[str]]:
    if clock is not None:
        command = f'place_design -clock_vtree_type {clock}'
        keys = frozenset({PLACE_CLOCK_KEY[clock]})
    elif net is not None:
        command = f'place_design -net_delay_weight {net}'
        keys = frozenset({PLACE_NET_KEY[net]})
    else:
        command = ' '.join(('place_design', *switches))
        keys = frozenset(PLACE_NO_KEY[switch] for switch in switches)
    return Action(f'anchor:place:{command}', (command,), 'anchor'), keys


def make_route(*, timing: str | None = None, no_psir: bool = False) -> tuple[Action, frozenset[str]]:
    parts = ['route_design']
    keys: set[str] = set()
    if timing is not None:
        parts.append(timing)
        keys.add(ROUTE_TIMING_KEY[timing])
    if no_psir:
        parts.append('-no_psir')
        keys.add('route:no_psir')
    command = ' '.join(parts)
    return Action(f'anchor:route:{command}', (command,), 'anchor'), frozenset(keys)


# ---------------------------------------------------------------------------
# Length distribution
# ---------------------------------------------------------------------------

_LENGTH_WEIGHTS: dict[int, list[float]] = {}


def length_weights(limit: int, sigma_factor: float = SIGMA_FACTOR) -> list[float]:
    """Truncated discrete normal on [0, 2*limit], mean limit/2."""
    if limit not in _LENGTH_WEIGHTS:
        mean = limit / 2
        sigma = sigma_factor * limit
        raw = [math.exp(-0.5 * ((value - mean) / sigma) ** 2)
               for value in range(0, 2 * limit + 1)]
        total = sum(raw)
        _LENGTH_WEIGHTS[limit] = [value / total for value in raw]
    return _LENGTH_WEIGHTS[limit]


def sample_length(limit: int, rng: random.Random) -> int:
    return rng.choices(range(0, 2 * limit + 1), weights=length_weights(limit), k=1)[0]


# ---------------------------------------------------------------------------
# Features and the professional policy
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Features:
    has_carry: bool = False
    has_muxf: bool = False
    has_srl: bool = False
    has_dsp: bool = False
    has_bram: bool = False
    has_bufg: bool = False
    has_carry_ci: bool | None = None
    has_carry_observable: bool | None = None
    lut_count: int = 0
    reg_count: int = 0
    max_fanout: int = 0


def _features_from_counts(counts, feature_counts: dict | None = None,
                          max_fanout: int = 0,
                          has_carry_ci: bool | None = None,
                          has_carry_observable: bool | None = None) -> Features:
    def has_prefix(prefix: str) -> bool:
        return any(str(name).startswith(prefix) for name in counts)

    lut_count = sum(count for name, count in counts.items()
                    if str(name).startswith('LUT'))
    reg_count = sum(count for name, count in counts.items()
                    if str(name).startswith(('FD', 'LD')))
    feature_counts = feature_counts or {}
    if not lut_count:
        lut_count = int(feature_counts.get('lut', 0) or 0)
    if not reg_count:
        reg_count = int(feature_counts.get('registers', 0) or 0)
    return Features(
        has_carry=int(counts.get('CARRY4', 0)) > 0,
        has_muxf=has_prefix('MUXF'),
        has_srl=has_prefix('SRL'),
        has_dsp=int(counts.get('DSP48E1', 0)) > 0,
        has_bram=has_prefix('RAMB'),
        has_bufg=has_prefix('BUFG'),
        has_carry_ci=has_carry_ci,
        has_carry_observable=has_carry_observable,
        lut_count=lut_count,
        reg_count=reg_count,
        max_fanout=max_fanout,
    )


def features_from_netlist(path: Path) -> Features:
    """Derive features, CARRY4 CI connectivity, observability and max fanout."""
    data = json.loads(Path(path).read_text())
    modules = (data.get('new', data) or {}).get('modules') or []
    counts = Counter(module.get('name') for module in modules)
    constants: set[int] = set()
    occurrences: Counter[int] = Counter()
    for module in modules:
        for port in (module.get('ports') or {}).values():
            nets = port.get('net_ids') or []
            occurrences.update(nets)
            if module.get('name') in ('VCC', 'GND'):
                constants.update(nets)
    max_fanout = max((count - 1 for count in occurrences.values()), default=0)
    carry_seen = False
    has_ci = False
    observable = False
    for module in modules:
        if module.get('name') != 'CARRY4':
            continue
        carry_seen = True
        ports = module.get('ports') or {}
        if any(net not in constants for net in (ports.get('CI') or {}).get('net_ids', [])):
            has_ci = True
        for name in ('CO', 'O'):
            for net in (ports.get(name) or {}).get('net_ids', []):
                if occurrences[net] > 1:
                    observable = True
    return _features_from_counts(
        counts, max_fanout=max_fanout,
        has_carry_ci=has_ci if carry_seen else None,
        has_carry_observable=observable if carry_seen else None,
    )


def features_from_case(data: dict, netlist_json: Path | None = None) -> Features:
    if netlist_json is not None and Path(netlist_json).is_file():
        return features_from_netlist(netlist_json)
    counts = data.get('primitive_counts') or {}
    return _features_from_counts(
        counts, data.get('features') or {},
        max_fanout=int(data.get('max_fanout', 0) or 0))


GENERIC_PRIORITY_OPTIONS = {
    '-retarget', '-propconst', '-sweep',
    '-placement_opt', '-restruct_opt', '-critical_cell_opt',
    '-critical_pin_opt', '-routing_opt', '-clock_opt',
    '-hold_fix', '-aggressive_hold_fix', '-insert_negative_edge_ffs',
    '-retime', '-post_place_opt',
    '-no_psir', '-no_timing_driven', '-tns_cleanup', '-preserve',
}


def _action_option(key: str) -> str | None:
    for prefix in ('pre:opt_design ', 'mid:opt_design ', 'post:opt_design ',
                   'pre:phys_opt_design ', 'mid:phys_opt_design ',
                   'post:phys_opt_design '):
        if key.startswith(prefix):
            return key[len(prefix):]
    if key.startswith(('pre:power:', 'mid:power:')):
        return key.split('power:', 1)[1]
    if key.startswith('post:route_design '):
        return key[len('post:route_design '):]
    if key == 'mid:place_design -post_place_opt':
        return '-post_place_opt'
    return None


def carry_relevant(features: Features) -> bool:
    if not features.has_carry:
        return False
    if features.has_carry_ci is False:
        return False
    if features.has_carry_observable is False:
        return False
    return True


def is_priority_action(key: str, features: Features) -> bool:
    """Whether this action can act on a feature present in the netlist."""
    option = _action_option(key)
    if option is None:
        return False
    if option in GENERIC_PRIORITY_OPTIONS:
        return True
    if option.startswith('-srl_remap_modes'):
        return features.has_srl
    if option.startswith('-hier_fanout_limit') or option == '-fanout_opt':
        return features.max_fanout >= 512
    if option in ('-carry_remap',):
        return carry_relevant(features)
    if option in ('-muxf_remap',):
        return features.has_muxf
    if option in ('-shift_register_opt',):
        return features.has_srl
    if option in ('-dsp_register_opt',):
        return features.has_dsp
    if option in ('-bram_power_opt', '-bram_register_opt', '-bram_enable_opt',
                  '-memory_opt'):
        return features.has_bram
    if option in ('-bufg_opt',):
        return features.has_bufg
    if option in ('-remap', '-aggressive_remap', '-resynth_remap', '-resynth_area'):
        return features.lut_count > 0
    if option in ('-resynth_seq_area', '-control_set_merge',
                  '-merge_equivalent_drivers', '-retime'):
        return features.reg_count > 0
    if option in ('all', 'none'):
        return True
    if option == 'reg':
        return features.reg_count > 0
    if option == 'srl':
        return features.has_srl
    if option == 'bram':
        return features.has_bram
    if option == 'reg srl':
        return features.reg_count > 0 or features.has_srl
    return False


def is_generic_action(key: str) -> bool:
    option = _action_option(key)
    return option in GENERIC_PRIORITY_OPTIONS or option in ('all', 'none')


def is_feature_action(key: str, features: Features) -> bool:
    return is_priority_action(key, features) and not is_generic_action(key)


def action_feature_tags(key: str) -> set[str]:
    option = _action_option(key)
    if option is None:
        return set()
    if is_generic_action(key):
        return {'generic'}
    tags: set[str] = set()
    if option == '-carry_remap':
        tags.add('carry')
    elif option == '-muxf_remap':
        tags.add('muxf')
    elif option == '-shift_register_opt' or option.startswith('-srl_remap_modes'):
        tags.add('srl')
    elif option == '-dsp_register_opt':
        tags.add('dsp')
    elif option in ('-bram_power_opt', '-bram_register_opt', '-bram_enable_opt',
                    '-memory_opt'):
        tags.add('bram')
    elif option == '-bufg_opt':
        tags.add('bufg')
    elif option in ('-remap', '-aggressive_remap', '-resynth_remap', '-resynth_area'):
        tags.add('lut')
    elif option in ('-resynth_seq_area', '-control_set_merge',
                    '-merge_equivalent_drivers'):
        tags.add('reg')
    elif option in ('-fanout_opt',) or option.startswith('-hier_fanout_limit'):
        tags.add('fanout')
    elif option in ('reg', 'srl', 'bram', 'reg srl'):
        tags.update(option.split())
    return tags


MUST_RULES = (
    (carry_relevant, 'pre:opt_design -carry_remap'),
    (lambda f: f.has_muxf, 'pre:opt_design -muxf_remap'),
    (lambda f: f.has_srl, 'pre:opt_design -shift_register_opt'),
    (lambda f: f.has_srl, 'pre:opt_design -srl_remap_modes {{max_depth_srl_to_ffs 4}}'),
    (lambda f: f.has_dsp, 'pre:opt_design -dsp_register_opt'),
    (lambda f: f.has_bram, 'pre:opt_design -bram_power_opt'),
    (lambda f: f.has_bram, 'mid:phys_opt_design -bram_register_opt'),
    (lambda f: f.has_bram, 'mid:phys_opt_design -bram_enable_opt'),
)

WEIGHT_RULES = (
    (lambda f: f.has_srl, 'mid:phys_opt_design -shift_register_opt', 2.0),
    (lambda f: f.has_dsp, 'mid:phys_opt_design -dsp_register_opt', 2.0),
    (lambda f: f.lut_count >= 8, 'pre:opt_design -remap', 2.0),
    (lambda f: f.lut_count >= 8, 'pre:opt_design -aggressive_remap', 2.0),
    (lambda f: f.lut_count >= 8, 'pre:opt_design -resynth_remap', 2.0),
    (lambda f: f.lut_count >= 8, 'pre:opt_design -resynth_area', 2.0),
    (lambda f: f.reg_count >= 8, 'pre:opt_design -control_set_merge', 2.0),
    (lambda f: f.reg_count >= 8, 'pre:opt_design -merge_equivalent_drivers', 2.0),
    (lambda f: f.reg_count >= 8, 'mid:phys_opt_design -retime', 2.0),
    (lambda f: f.reg_count >= 8, 'post:phys_opt_design -retime', 2.0),
    (lambda f: f.max_fanout >= 512, 'pre:opt_design -hier_fanout_limit 512', 3.0),
    (lambda f: f.max_fanout >= 512, 'mid:phys_opt_design -fanout_opt', 3.0),
)


class FeaturePolicy:
    def __init__(self, features: Features):
        self.features = features
        self.must = {key for predicate, key in MUST_RULES if predicate(features)}
        self.weights: dict[str, float] = {}
        for predicate, key, weight in WEIGHT_RULES:
            if predicate(features):
                self.weights[key] = max(self.weights.get(key, 1.0), weight)
        self.penalty: dict[str, float] = {}
        self.boost: dict[str, float] = {}
        self.retired: set[str] = set()
        self.retired_weight = 0.02

    def weight(self, key: str) -> float:
        if key in self.retired:
            return self.retired_weight
        base = FEATURE_WEIGHT if key in self.must else self.weights.get(key, 1.0)
        value = base * self.penalty.get(key, 1.0) * self.boost.get(key, 1.0)
        return max(0.05, min(5.0, value))

    def retire(self, keys: Iterable[str]) -> None:
        self.retired.update(keys)

    def penalize(self, keys: Iterable[str], factor: float = 0.5) -> None:
        for key in keys:
            self.penalty[key] = max(0.1, self.penalty.get(key, 1.0) * factor)

    def boost_keys(self, keys: Iterable[str], factor: float = 1.5) -> None:
        for key in keys:
            self.boost[key] = min(3.0, self.boost.get(key, 1.0) * factor)

    def decay(self) -> None:
        for key in list(self.boost):
            self.boost[key] *= 0.5
            if self.boost[key] < 1.01:
                del self.boost[key]


# ---------------------------------------------------------------------------
# Similarity
# ---------------------------------------------------------------------------

def lcs_length(left: Sequence[str], right: Sequence[str]) -> int:
    if not left or not right:
        return 0
    previous = [0] * (len(right) + 1)
    for item in left:
        current = [0]
        for index, other in enumerate(right, start=1):
            if item == other:
                current.append(previous[index - 1] + 1)
            else:
                current.append(max(previous[index], current[-1]))
        previous = current
    return previous[-1]


def similarity(left: Plan, right: Plan) -> float:
    left_items = left.similarity_items()
    right_items = right.similarity_items()
    left_counts = Counter(left_items)
    right_counts = Counter(right_items)
    intersection = sum((left_counts & right_counts).values())
    union = sum((left_counts | right_counts).values())
    jaccard = intersection / union if union else 1.0
    order = lcs_length(left_items, right_items) / max(len(left_items), len(right_items), 1)
    length = 1 - abs(len(left_items) - len(right_items)) / max(len(left_items), len(right_items), 1)
    return 0.6 * jaccard + 0.3 * order + 0.1 * length


# ---------------------------------------------------------------------------
# Coverage
# ---------------------------------------------------------------------------

class CoverageTracker:
    def __init__(self, pools: dict[str, list[Action]], anchor_keys: set[str]):
        self.keys: set[str] = set(anchor_keys)
        for pool in pools.values():
            self.keys.update(action.key for action in pool)
        self.tier0_keys: set[str] = set()
        self.tier1_keys: set[str] = set()
        self.priority_keys: set[str] = set()
        self.counts: Counter[str] = Counter()

    def set_priority(self, tier0: Iterable[str], tier1: Iterable[str]) -> None:
        self.tier0_keys = set(tier0) & self.keys
        self.tier1_keys = set(tier1) & self.keys
        self.priority_keys = self.tier0_keys | self.tier1_keys

    def record(self, plan: Plan) -> None:
        for action in plan.sampled_actions():
            self.counts[action.key] += 1
        self.counts.update(plan.place_keys)
        self.counts.update(plan.route_keys)

    def remaining(self) -> list[str]:
        return sorted(key for key in self.keys if self.counts[key] == 0)

    def tier0_remaining(self) -> list[str]:
        return sorted(key for key in self.tier0_keys if self.counts[key] == 0)

    def tier1_remaining(self) -> list[str]:
        return sorted(key for key in self.tier1_keys if self.counts[key] == 0)

    def priority_remaining(self) -> list[str]:
        return sorted(key for key in self.priority_keys if self.counts[key] == 0)

    def complete(self) -> bool:
        return all(self.counts[key] > 0 for key in self.keys)

    def tier0_complete(self) -> bool:
        return all(self.counts[key] > 0 for key in self.tier0_keys)

    def tier1_complete(self) -> bool:
        return all(self.counts[key] > 0 for key in self.tier1_keys)

    def priority_complete(self) -> bool:
        return all(self.counts[key] > 0 for key in self.priority_keys)


# ---------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------

class Generator:
    def __init__(self, features: Features | None = None, *, seed: int = 0,
                 coverage_stop: bool = False,
                 similarity_threshold: float = SIMILARITY_THRESHOLD,
                 similarity_retries: int = SIMILARITY_RETRIES,
                 saturation_stop: bool = True,
                 saturation_window: int = 20,
                 control_saturation_window: int = 12,
                 retire_after: int = 3):
        self.rng = random.Random(seed)
        self.pools = build_pools()
        self.coverage = CoverageTracker(self.pools, PLACE_ANCHOR_KEYS | ROUTE_ANCHOR_KEYS)
        self.policy = FeaturePolicy(features or Features())
        self.policy.must &= self.coverage.keys
        tier0 = {action.key for pool in self.pools.values() for action in pool
                 if is_feature_action(action.key, self.policy.features)}
        tier0 |= self.policy.must
        tier1 = {action.key for pool in self.pools.values() for action in pool
                 if action.key not in tier0 and is_priority_action(action.key, self.policy.features)}
        self.coverage.set_priority(tier0, tier1)
        self.coverage_stop = coverage_stop
        self.similarity_threshold = similarity_threshold
        self.similarity_retries = similarity_retries
        self.saturation_stop = saturation_stop
        self.saturation_window = saturation_window
        self.control_saturation_window = control_saturation_window
        self.retire_after = retire_after
        self.controls_hit = False
        self.plans_since_new_group = 0
        self.known_action_counts: Counter[str] = Counter()
        self.retire_per_group: Counter[tuple] = Counter()
        self.retire_per_group_limit = 5
        self.last_plan_was_coverage = False
        self.archive: list[Plan] = []
        self.known_groups: set[tuple[int, tuple[str, ...]]] = set()
        self.known_root_causes: set[str] = set()
        self.root_causes: dict[tuple[int, tuple[str, ...]], str] = {}
        self.known_exports: set[str] = set()
        self.length_scale = 1.0
        self.stats: Counter[str] = Counter({
            'coverage_plans': 0,
            'random_plans': 0,
            'similarity_rejections': 0,
            'accepted_least_similar': 0,
            'known_repeats': 0,
            'known_root_repeats': 0,
            'new_groups': 0,
            'crashes': 0,
            'routing_failures': 0,
            'timeouts': 0,
            'passes': 0,
            'control_groups': 0,
            'retired_actions': 0,
        })
        self.last_similarity = 0.0

    # -- public API --------------------------------------------------------

    def next_plan(self) -> Plan:
        tier0_phase = not self.coverage.tier0_complete()
        tier1_phase = not tier0_phase and not self.coverage.tier1_complete()
        full_phase = (not tier0_phase and not tier1_phase
                      and not self.coverage.complete() and not self.known_groups)
        coverage_phase = tier0_phase or tier1_phase or full_phase
        self.last_plan_was_coverage = coverage_phase
        if tier0_phase:
            plan = self._coverage_plan(self.coverage.tier0_keys)
            self.coverage.record(plan)
            self.archive.append(plan)
            self.stats['coverage_plans'] += 1
        elif tier1_phase:
            plan = self._coverage_plan(self.coverage.tier1_keys)
            self.coverage.record(plan)
            self.archive.append(plan)
            self.stats['coverage_plans'] += 1
        elif full_phase:
            plan = self._coverage_plan(None)
            self.coverage.record(plan)
            self.archive.append(plan)
            self.stats['coverage_plans'] += 1
        else:
            plan = self._filtered_random_plan()
            self.archive.append(plan)
            self.stats['random_plans'] += 1
        self.policy.decay()
        return plan

    def record_known_group(self, outcome: Outcome) -> None:
        """Seed known groups from controls; no action penalty because there is no v2 plan."""
        if outcome.mismatch is not None:
            if outcome.mismatch not in self.known_groups:
                self.stats['control_groups'] += 1
            self.known_groups.add(outcome.mismatch)
            self.controls_hit = True
        if outcome.export_hash is not None:
            self.known_exports.add(outcome.export_hash)

    def record_outcome(self, plan: Plan, outcome: Outcome) -> None:
        """Update weights after one verification result."""
        keys = self._plan_keys(plan)
        if outcome.failure_kind == 'routing_incomplete':
            self.stats['routing_failures'] += 1
            if not self.last_plan_was_coverage:
                self.plans_since_new_group += 1
            # State failure: repair/retry should handle it; do not retire parameters.
            self.length_scale = max(0.7, self.length_scale - 0.03)
            return
        if outcome.failure_kind == 'timeout':
            self.stats['timeouts'] += 1
            if not self.last_plan_was_coverage:
                self.plans_since_new_group += 1
            self.length_scale = max(0.7, self.length_scale - 0.05)
            return
        if outcome.crash or outcome.failure_kind == 'tool_crash':
            self.stats['crashes'] += 1
            if not self.last_plan_was_coverage:
                self.plans_since_new_group += 1
            self.policy.penalize(keys, 0.5)
            self.length_scale = max(0.7, self.length_scale - 0.1)
            return
        if outcome.mismatch is None:
            self.stats['passes'] += 1
            if not self.last_plan_was_coverage:
                self.plans_since_new_group += 1
            return
        root = outcome.root_cause
        if root:
            self.root_causes.setdefault(outcome.mismatch, root)
        root_known = bool(root and root in self.known_root_causes)
        if outcome.mismatch in self.known_groups or root_known:
            self.stats['known_repeats'] += 1
            if root_known:
                self.stats['known_root_repeats'] += 1
            self.known_groups.add(outcome.mismatch)
            if not self.last_plan_was_coverage:
                self.plans_since_new_group += 1
            self.policy.penalize(keys, 0.5)
            self.length_scale = max(0.7, self.length_scale - 0.05)
            if self.retire_per_group[outcome.mismatch] < self.retire_per_group_limit:
                for action in plan.sampled_actions():
                    if action.key not in self.coverage.tier0_keys:
                        continue
                    self.known_action_counts[action.key] += 1
                    if (self.known_action_counts[action.key] >= self.retire_after
                            and action.key not in self.policy.retired):
                        self.policy.retire([action.key])
                        self.retire_per_group[outcome.mismatch] += 1
                        if self.retire_per_group[outcome.mismatch] >= self.retire_per_group_limit:
                            break
            self.stats['retired_actions'] = len(self.policy.retired)
        else:
            self.known_groups.add(outcome.mismatch)
            if root:
                self.known_root_causes.add(root)
            self.stats['new_groups'] += 1
            self.plans_since_new_group = 0
            self.policy.boost_keys(keys, 1.5)
            self.length_scale = min(1.25, self.length_scale + 0.1)
        if outcome.export_hash is not None:
            self.known_exports.add(outcome.export_hash)

    def _plan_keys(self, plan: Plan) -> list[str]:
        return [action.key for action in plan.sampled_actions()] + [plan.place.key, plan.route.key]

    def coverage_complete(self) -> bool:
        return self.coverage.complete()

    def coverage_remaining(self) -> int:
        return len(self.coverage.remaining())

    def priority_coverage_complete(self) -> bool:
        return self.coverage.priority_complete()

    def priority_coverage_remaining(self) -> int:
        return len(self.coverage.priority_remaining())

    def tier0_coverage_complete(self) -> bool:
        return self.coverage.tier0_complete()

    def tier0_coverage_remaining(self) -> int:
        return len(self.coverage.tier0_remaining())

    def tier1_coverage_complete(self) -> bool:
        return self.coverage.tier1_complete()

    def tier1_coverage_remaining(self) -> int:
        return len(self.coverage.tier1_remaining())

    def should_stop(self) -> bool:
        if self.coverage_stop and self.coverage.complete():
            return True
        if not self.saturation_stop or not self.coverage.priority_complete() or not self.known_groups:
            return False
        window = (self.control_saturation_window if self.controls_hit
                  else self.saturation_window)
        return self.plans_since_new_group >= window

    # -- coverage phase ----------------------------------------------------

    def _coverage_plan(self, keys: set[str] | None = None) -> Plan:
        pre = self._coverage_phase('pre', keys)
        mid = self._coverage_phase('mid', keys)
        post = self._expand_post(self._coverage_phase('post', keys))
        if keys is not None:
            place, place_keys = self._random_place()
            route, route_keys = self._random_route()
        else:
            place, place_keys = self._coverage_place()
            route, route_keys = self._coverage_route()
        return Plan(pre, place, place_keys, mid, route, route_keys, post)

    def _coverage_phase(self, phase: str, keys: set[str] | None = None) -> list[Action]:
        pool = self.pools[phase]
        limit = PHASE_LIMITS[phase]
        uncovered = [action for action in pool
                     if self.coverage.counts[action.key] == 0
                     and (keys is None or action.key in keys)]
        uncovered.sort(key=lambda action: (action.key not in self.policy.must, action.key))
        chunk = uncovered[:2 * limit]
        target = (len(chunk) if keys is not None
                  else max(len(chunk), self._scaled_length(limit)))
        target = min(target, 2 * limit)
        selected = list(chunk)
        while len(selected) < target:
            selected.append(self._weighted_choice(pool))
        self.rng.shuffle(selected)
        return selected

    def _coverage_place(self) -> tuple[Action, frozenset[str]]:
        uncovered_no = [switch for switch, key in PLACE_NO_KEY.items()
                        if self.coverage.counts[key] == 0]
        if uncovered_no:
            return make_place(switches=uncovered_no)
        uncovered_clock = [value for value, key in PLACE_CLOCK_KEY.items()
                          if self.coverage.counts[key] == 0]
        if uncovered_clock:
            return make_place(clock=self.rng.choice(uncovered_clock))
        uncovered_net = [value for value, key in PLACE_NET_KEY.items()
                        if self.coverage.counts[key] == 0]
        if uncovered_net:
            return make_place(net=self.rng.choice(uncovered_net))
        return self._random_place()

    def _coverage_route(self) -> tuple[Action, frozenset[str]]:
        uncovered_timing = [timing for timing in ROUTE_TIMING
                            if timing is not None
                            and self.coverage.counts[ROUTE_TIMING_KEY[timing]] == 0]
        timing = (self.rng.choice(uncovered_timing) if uncovered_timing
                  else self.rng.choice(ROUTE_TIMING))
        no_psir = (self.coverage.counts['route:no_psir'] == 0 or self.rng.random() < .5)
        return make_route(timing=timing, no_psir=no_psir)

    # -- random phase ------------------------------------------------------

    def _random_plan(self) -> Plan:
        pre = self._random_phase('pre')
        mid = self._random_phase('mid')
        post = self._expand_post(self._random_phase('post'))
        place, place_keys = self._random_place()
        route, route_keys = self._random_route()
        return Plan(pre, place, place_keys, mid, route, route_keys, post)

    def _random_phase(self, phase: str) -> list[Action]:
        limit = PHASE_LIMITS[phase]
        count = self._scaled_length(limit)
        return [self._weighted_choice(self.pools[phase]) for _ in range(count)]

    def _scaled_length(self, limit: int) -> int:
        count = sample_length(limit, self.rng)
        return max(0, min(2 * limit, int(round(count * self.length_scale))))

    def _random_place(self) -> tuple[Action, frozenset[str]]:
        branch = self.rng.random()
        if branch < .2:
            return make_place(clock=self.rng.choice(PLACE_CLOCK))
        if branch < .4:
            return make_place(net=self.rng.choice(PLACE_NET))
        switches = [switch for switch in PLACE_NO if self.rng.random() < .5]
        return make_place(switches=switches)

    def _random_route(self) -> tuple[Action, frozenset[str]]:
        return make_route(timing=self.rng.choice(ROUTE_TIMING),
                          no_psir=self.rng.random() < .5)

    def _weighted_choice(self, pool: Sequence[Action]) -> Action:
        weights = [self.policy.weight(action.key) for action in pool]
        return self.rng.choices(list(pool), weights=weights, k=1)[0]

    def _expand_post(self, actions: Iterable[Action]) -> list[Action]:
        expanded: list[Action] = []
        for action in actions:
            expanded.append(action)
            if action.key.startswith('post:opt_design '):
                expanded.append(self._repair_action())
                if self.rng.random() < .5:
                    expanded.append(self._cleanup_action())
        return expanded

    def _repair_action(self) -> Action:
        parts = ['route_design']
        timing = self.rng.choice((None, '-no_timing_driven'))
        if timing is not None:
            parts.append(timing)
        if self.rng.random() < .5:
            parts.append('-no_psir')
        command = ' '.join(parts)
        return Action(f'automatic:repair:{command}', (command,), 'post')

    def _cleanup_action(self) -> Action:
        command = 'route_design -tns_cleanup'
        if self.rng.random() < .5:
            command += ' -no_psir'
        return Action(f'automatic:cleanup:{command}', (command,), 'post')

    # -- similarity --------------------------------------------------------

    def _filtered_random_plan(self) -> Plan:
        signatures = {tuple(plan.similarity_items()) for plan in self.archive}
        best: Plan | None = None
        best_similarity = 2.0
        for _ in range(self.similarity_retries + 1):
            plan = self._random_plan()
            signature = tuple(plan.similarity_items())
            if not self.archive:
                self.last_similarity = 0.0
                return plan
            current = max(similarity(plan, old) for old in self.archive)
            if current < self.similarity_threshold and signature not in signatures:
                self.last_similarity = current
                return plan
            self.stats['similarity_rejections'] += 1
            if current < best_similarity:
                best = plan
                best_similarity = current
        self.stats['accepted_least_similar'] += 1
        self.last_similarity = best_similarity
        return best if best is not None else self._random_plan()


# ---------------------------------------------------------------------------
# Demo / CLI
# ---------------------------------------------------------------------------

def demo(features: Features, plans: int = 12, seed: int = 1) -> None:
    generator = Generator(features, seed=seed)
    for index in range(plans):
        plan = generator.next_plan()
        print(f'plan {index + 1}: place={plan.place.commands[0]!r} '
              f'route={plan.route.commands[0]!r} '
              f'pre/mid/post={len(plan.pre)}/{len(plan.mid)}/{len(plan.post)} '
              f'coverage_remaining={generator.coverage_remaining()}')
        if index < 2:
            for command in plan.commands():
                print('   ', command)
    print('stats:', dict(generator.stats))
    print('priority coverage complete:', generator.priority_coverage_complete())
    print('full coverage complete:', generator.coverage_complete())
    print('length scale:', generator.length_scale)
    print('known groups:', len(generator.known_groups))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', type=Path, help='case.json from a fuznet case')
    parser.add_argument('--plans', type=int, default=12)
    parser.add_argument('--seed', type=int, default=1)
    args = parser.parse_args()
    if args.case:
        features = features_from_case(json.loads(args.case.read_text()))
    else:
        features = Features(has_carry=True, has_srl=True, lut_count=8, reg_count=8)
    demo(features, plans=args.plans, seed=args.seed)


if __name__ == '__main__':
    main()
