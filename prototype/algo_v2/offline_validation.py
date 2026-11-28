#!/usr/bin/env python3
"""Offline validation of v2 plans against the current Tcl generator.

This does not start Vivado.  It checks:
- every plan converts to the stage dictionary the runner expects;
- every generated stage/command is legal for the runner's checks;
- coverage, must-item coverage, length distribution and similarity stats.

The runner path is a development dependency: the current scripts/run_variants.py
is untracked in the design branch, so pass it explicitly if needed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generator as g

ALLOWED_BASES = {
    'logic', 'power_pre', 'place', 'logic_placed', 'power_post',
    'place_post', 'physical_pre', 'route', 'logic_routed',
    'physical_post', 'reroute', 'repair', 'reroute_cleanup',
}


def load_runner(path: Path):
    spec = importlib.util.spec_from_file_location('run_variants_under_test', path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'cannot import runner from {path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def summary(values: list[int]) -> dict:
    if not values:
        return {'count': 0, 'mean': None, 'std': None, 'min': None, 'max': None}
    return {
        'count': len(values),
        'mean': round(statistics.mean(values), 3),
        'std': round(statistics.pstdev(values), 3),
        'min': min(values),
        'max': max(values),
    }


def validate_case(case_dir: Path, runner, plans: int, seed: int,
                  coverage_stop: bool) -> dict:
    data = json.loads((case_dir / 'case.json').read_text())
    features = g.features_from_case(data)
    gen = g.Generator(features, seed=seed, coverage_stop=coverage_stop)
    info = {
        'part': data.get('part', 'xc7a35ticsg324-1L'),
        'top': data.get('top', 'top'),
        'clock_period': float(data.get('clock_period', 10.0)),
    }
    errors: list[str] = []
    coverage_plans = 0
    random_lengths = {'pre': [], 'mid': [], 'post': []}
    similarities: list[float] = []

    for index in range(plans):
        if gen.should_stop():
            break
        was_complete = gen.coverage_complete()
        plan = gen.next_plan()
        if not was_complete:
            coverage_plans += 1
        else:
            random_lengths['pre'].append(len(plan.pre))
            random_lengths['mid'].append(len(plan.mid))
            random_lengths['post'].append(
                sum(not action.key.startswith('automatic:') for action in plan.post))
            similarities.append(round(gen.last_similarity, 4))

        try:
            stages = plan.to_stages()
            flat = [command for commands in stages.values() for command in commands]
            if flat != plan.commands():
                errors.append(f'{index}: stage flattening changed command order')
            keys = list(stages)
            if keys.count('place') != 1 or keys.count('route') != 1:
                errors.append(f'{index}: expected exactly one place and one route')
            if 'place' in keys and 'route' in keys and keys.index('place') > keys.index('route'):
                errors.append(f'{index}: place appears after route')
            for key, commands in stages.items():
                if not commands:
                    errors.append(f'{index}: empty stage {key}')
                base = key.split('-', 1)[0]
                if base not in ALLOWED_BASES:
                    errors.append(f'{index}: unexpected stage base {base}')
                if base == 'repair' and '-tns_cleanup' in commands[0]:
                    errors.append(f'{index}: repair contains -tns_cleanup')
                if base == 'reroute_cleanup' and '-tns_cleanup' not in commands[0]:
                    errors.append(f'{index}: cleanup lacks -tns_cleanup')
            tcl = runner.generate_tcl(stages, info, 2, skeleton=True)
            for command in plan.commands():
                if command not in tcl:
                    errors.append(f'{index}: command missing from Tcl: {command}')
        except Exception as error:  # noqa: BLE001 - report, do not abort the case
            errors.append(f'{index}: {type(error).__name__}: {error}')

    expected = {
        phase: round(sum(index * probability
                         for index, probability in enumerate(g.length_weights(limit))), 2)
        for phase, limit in g.PHASE_LIMITS.items()
    }
    return {
        'case': case_dir.name,
        'features': features.__dict__,
        'plans_requested': plans,
        'plans_generated': len(gen.archive),
        'coverage_plans': coverage_plans,
        'coverage_complete': gen.coverage_complete(),
        'coverage_remaining': gen.coverage.remaining(),
        'must_missing': sorted(key for key in gen.policy.must
                               if gen.coverage.counts[key] == 0),
        'anchor_missing': sorted(key for key in (g.PLACE_ANCHOR_KEYS | g.ROUTE_ANCHOR_KEYS)
                                 if gen.coverage.counts[key] == 0),
        'stats': dict(gen.stats),
        'random_lengths': {phase: summary(values) for phase, values in random_lengths.items()},
        'expected_length_means': expected,
        'similarity_samples': similarities,
        'tcl_errors': errors,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path,
                        default=Path('/home/zzx/fuznet/labs/ladder-32-64'),
                        help='directory containing case-*/case.json')
    parser.add_argument('--runner', type=Path,
                        default=Path('/home/zzx/fuznet/scripts/run_variants.py'),
                        help='current run_variants.py to render Tcl')
    parser.add_argument('--plans', type=int, default=32)
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--coverage-stop', action='store_true')
    parser.add_argument('--output', type=Path, help='optional JSON output path')
    args = parser.parse_args()

    if not args.runner.is_file():
        raise SystemExit(f'runner not found: {args.runner}')
    if not args.cases.is_dir():
        raise SystemExit(f'cases directory not found: {args.cases}')
    runner = load_runner(args.runner)

    results = []
    for case_dir in sorted(args.cases.glob('case-*')):
        if not (case_dir / 'case.json').is_file():
            continue
        result = validate_case(case_dir, runner, args.plans, args.seed, args.coverage_stop)
        results.append(result)
        lengths = result['random_lengths']
        print(f"{result['case']}: coverage_plans={result['coverage_plans']} "
              f"complete={result['coverage_complete']} "
              f"missing={len(result['coverage_remaining'])} "
              f"must_missing={len(result['must_missing'])} "
              f"anchors_missing={len(result['anchor_missing'])} "
              f"sim_reject={result['stats'].get('similarity_rejections', 0)} "
              f"pre/mid/post="
              f"{lengths['pre']['mean']}/{lengths['mid']['mean']}/{lengths['post']['mean']} "
              f"tcl_errors={len(result['tcl_errors'])}", flush=True)
        for error in result['tcl_errors'][:3]:
            print('   error:', error)

    if args.output:
        args.output.write_text(json.dumps(results, indent=2, ensure_ascii=False) + '\n')
        print(f'wrote {args.output}')


if __name__ == '__main__':
    main()
