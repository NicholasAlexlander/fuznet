#!/usr/bin/env python3
"""Run the fixed / skeleton / v2 pilot with dynamic case-arm scheduling.

This is a thin orchestrator around scripts/run_variants.py.  Each task is one
(case, arm) pair; up to --jobs tasks run at once.  Results live under
<output>/cases/<case>/variants/<arm>/, and the final summary is written to
<output>/summary.json and <output>/PILOT-SUMMARY.md.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES = (
    'case-carry-0x000186a9',
    'case-carry-0x000186a8',
    'case-srl-0x000186a3',
    'case-lut-0x000186a5',
    'case-registers-0x000186ae',
    'case-registers-0x000186b8',
)
DEFAULT_ARMS = ('fixed', 'skeleton', 'v2')
MODES = {
    'fixed': 'fixed',
    'skeleton': 'skeleton-random',
    'v2': 'skeleton-random-v2',
}
COPY_FILES = (
    'fuzzed_netlist.v', 'cell_sim.v', 'case.json',
    'fuzzed_netlist.json', 'fuzzed_netlist_stats.json',
    'settings.toml', 'cells.yaml', 'seed.txt',
)


def boolean(value: str) -> bool:
    return value.lower() not in ('0', 'false', 'no', 'off')


def prepare_cases(source: Path, output: Path, names: list[str]) -> list[Path]:
    cases_dir = output / 'cases'
    cases_dir.mkdir(parents=True, exist_ok=True)
    prepared = []
    for name in names:
        src = source / name
        if not (src / 'fuzzed_netlist.v').is_file():
            raise SystemExit(f'case missing fuzzed_netlist.v: {src}')
        dst = cases_dir / name
        dst.mkdir(exist_ok=True)
        for filename in COPY_FILES:
            if (src / filename).is_file():
                shutil.copy2(src / filename, dst / filename)
        prepared.append(dst)
    return prepared


def result_count(case: Path, arm: str) -> int:
    directory = case / 'variants' / arm
    return len(list(directory.glob('*/result.json'))) if directory.exists() else 0


def task_complete(case: Path, arm: str, variants: int) -> bool:
    output = case / 'variants' / arm
    if arm == 'v2' and (output / 'v2-stop.json').exists():
        return True
    return result_count(case, arm) >= variants + 2


def task_command(case: Path, arm: str, args) -> list[str]:
    return [
        sys.executable, str(ROOT / 'scripts/run_variants.py'), str(case),
        '--sequence-mode', MODES[arm], '--variants', str(args.variants),
        '--run-name', arm, '--seed', str(args.seed), '--threads', str(args.threads),
        '--vivado-bin', str(args.vivado_bin), '--timeout', str(args.timeout),
        '--verify-timeout', str(args.verify_timeout),
    ]


def summarize(output: Path, cases: list[Path], args) -> None:
    rows = []
    for case in cases:
        for arm in args.arms:
            result_files = sorted((case / 'variants' / arm).glob('*/result.json'))
            results = [json.loads(path.read_text()) for path in result_files]
            variants = [row for row in results if str(row.get('name', '')).startswith('variant-')]
            controls = [row for row in results if not str(row.get('name', '')).startswith('variant-')]
            statuses = Counter(row.get('status') for row in variants)
            miter_hits = sum(row.get('verification', {}).get('codes', {}).get('MITER') == '1'
                             for row in variants)
            simulation_hits = sum(row.get('verification', {}).get('codes', {}).get('SIMULATION') == '1'
                                  for row in variants)
            implementation_errors = sum(str(row.get('status', '')).startswith('implementation_')
                                        for row in variants)
            crashes = sum(bool(row.get('crash',
                                      row.get('vivado', {}).get('returncode') in (134, 139)))
                          or row.get('failure_kind') == 'tool_crash'
                          for row in variants)
            routing_failures = sum(row.get('failure_kind') == 'routing_incomplete'
                                   for row in variants)
            timeouts = sum(row.get('failure_kind') == 'timeout' for row in variants)
            other_failures = sum(
                str(row.get('status', '')).startswith('implementation_')
                and row.get('failure_kind') not in ('routing_incomplete', 'timeout', 'tool_crash')
                and not row.get('crash')
                for row in variants)
            exports = {row.get('export_hash') for row in variants if row.get('export_hash')}
            seconds = sum((row.get('vivado', {}).get('seconds') or 0)
                          + ((row.get('verification', {}).get('execution') or {}).get('seconds') or 0)
                          for row in variants)
            v2_rows = [row.get('v2') for row in variants if row.get('v2')]
            coverage_at = next((index + 1 for index, info in enumerate(v2_rows)
                                if info.get('priority_complete')), None)
            full_coverage_at = next((index + 1 for index, info in enumerate(v2_rows)
                                     if info.get('coverage_complete')), None)
            similarity_rejections = max(
                (info.get('stats', {}).get('similarity_rejections', 0) for info in v2_rows),
                default=0,
            )
            v2_stats = (v2_rows[-1].get('stats', {}) if v2_rows else {})
            known_repeats = v2_stats.get('known_repeats', 0)
            new_groups = v2_stats.get('new_groups', 0)
            root_causes = sorted({row.get('root_cause') for row in variants
                                  if row.get('root_cause')})
            root_hits = dict(Counter(row.get('root_cause') for row in variants
                                     if row.get('root_cause')))
            stop_path = case / 'variants' / arm / 'v2-stop.json'
            stop = json.loads(stop_path.read_text()) if stop_path.exists() else None
            rows.append({
                'case': case.name,
                'arm': arm,
                'variants': len(variants),
                'controls': {row.get('name'): row.get('status') for row in controls},
                'statuses': dict(statuses),
                'miter_hits': miter_hits,
                'simulation_hits': simulation_hits,
                'implementation_errors': implementation_errors,
                'crashes': crashes,
                'routing_failures': routing_failures,
                'timeouts': timeouts,
                'other_failures': other_failures,
                'distinct_exports': len(exports),
                'tool_minutes': round(seconds / 60, 1),
                'coverage_at': coverage_at,
                'full_coverage_at': full_coverage_at,
                'similarity_rejections': similarity_rejections,
                'known_repeats': known_repeats,
                'new_groups': new_groups,
                'root_causes': root_causes,
                'root_hits': root_hits,
                'stop': stop,
            })

    (output / 'summary.json').write_text(json.dumps(rows, indent=2, ensure_ascii=False) + '\n')
    lines = [
        '# Pilot summary',
        '',
        'Hits are reported from the miter/Verilator verification. They still need',
        'XSim replay before being counted as confirmed unique bugs.',
        '',
        '| case | arm | variants | sim pass | miter hits | sim hits | impl errors | crashes | routing | timeout | other | exports | tool min | coverage@ | full cov@ | sim reject | known rep | new groups | stop |',
        '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|',
    ]
    for row in rows:
        stop = row['stop']['reason'] if row['stop'] else '-'
        lines.append(
            f"| {row['case']} | {row['arm']} | {row['variants']} | "
            f"{row['statuses'].get('simulation_pass', 0)} | {row['miter_hits']} | "
            f"{row['simulation_hits']} | {row['implementation_errors']} | {row['crashes']} | "
            f"{row['routing_failures']} | {row['timeouts']} | {row['other_failures']} | "
            f"{row['distinct_exports']} | {row['tool_minutes']} | "
            f"{row['coverage_at'] if row['coverage_at'] is not None else '-'} | "
            f"{row['full_coverage_at'] if row['full_coverage_at'] is not None else '-'} | "
            f"{row['similarity_rejections']} | {row['known_repeats']} | {row['new_groups']} | {stop} |"
        )
    lines += ['', '## By arm', '',
              '| arm | variants | sim pass | miter hits | sim hits | impl errors | crashes | routing | timeout | other | known rep | new groups | tool min |',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    by_arm = {}
    for row in rows:
        arm = row['arm']
        entry = by_arm.setdefault(arm, {'variants': 0, 'sim': 0, 'miter': 0,
                                        'sim_hits': 0, 'impl': 0, 'crashes': 0,
                                        'routing': 0, 'timeout': 0, 'other': 0,
                                        'known': 0, 'new': 0, 'minutes': 0.0})
        entry['variants'] += row['variants']
        entry['sim'] += row['statuses'].get('simulation_pass', 0)
        entry['miter'] += row['miter_hits']
        entry['sim_hits'] += row['simulation_hits']
        entry['impl'] += row['implementation_errors']
        entry['crashes'] += row['crashes']
        entry['routing'] += row['routing_failures']
        entry['timeout'] += row['timeouts']
        entry['other'] += row['other_failures']
        entry['known'] += row['known_repeats']
        entry['new'] += row['new_groups']
        entry['minutes'] += row['tool_minutes']
    for arm, entry in by_arm.items():
        lines.append(f"| {arm} | {entry['variants']} | {entry['sim']} | {entry['miter']} | "
                     f"{entry['sim_hits']} | {entry['impl']} | {entry['crashes']} | "
                     f"{entry['routing']} | {entry['timeout']} | {entry['other']} | "
                     f"{entry['known']} | {entry['new']} | {entry['minutes']:.1f} |")
    sys.path.insert(0, str(ROOT))
    from prototype.algo_v2.generator import action_feature_tags
    by_feature: dict[str, dict[str, set[str]]] = {}
    full_expected: set[str] = set()
    full_covered: set[str] = set()
    for case in cases:
        progress = case / 'variants' / 'v2' / 'v2-progress.json'
        if not progress.exists():
            continue
        data = json.loads(progress.read_text())
        counts = data.get('coverage_counts') or {}
        full_expected.update(data.get('full_keys') or [])
        full_covered.update(key for key, count in counts.items() if count)
        for key in data.get('priority_keys') or []:
            for tag in action_feature_tags(key):
                entry = by_feature.setdefault(tag, {'expected': set(), 'covered': set()})
                entry['expected'].add(key)
                if counts.get(key, 0):
                    entry['covered'].add(key)
    matrix = {}
    for tag, entry in sorted(by_feature.items()):
        matrix[tag] = {
            'expected': len(entry['expected']),
            'covered': len(entry['covered']),
            'missing': sorted(entry['expected'] - entry['covered']),
        }
    full_missing = sorted(full_expected - full_covered)
    root_cases: dict[str, set[str]] = {}
    root_hits_total: Counter[str] = Counter()
    for row in rows:
        for root, hits in row.get('root_hits', {}).items():
            root_cases.setdefault(root, set()).add(row['case'])
            root_hits_total[root] += hits
    coverage = {
        'features': matrix,
        'full_legal': {
            'expected': len(full_expected),
            'covered': len(full_covered),
            'missing': full_missing,
        },
        'root_causes': {
            root: {'cases': sorted(root_cases[root]), 'hits': root_hits_total[root]}
            for root in sorted(root_cases)
        },
    }
    (output / 'feature-coverage.json').write_text(
        json.dumps(coverage, indent=2, ensure_ascii=False) + '\n')
    lines += ['', '## Feature coverage', '',
              '| feature | expected | covered | missing |',
              '|---|---:|---:|---:|']
    for tag, entry in matrix.items():
        lines.append(f"| {tag} | {entry['expected']} | {entry['covered']} | {len(entry['missing'])} |")
    lines += ['', f"Full legal action coverage: {len(full_covered)}/{len(full_expected)} "
                  f"({len(full_missing)} missing)."]
    lines += ['', '## Root causes', '', '| root | cases | hit variants |',
              '|---|---|---:|']
    if root_cases:
        for root in sorted(root_cases):
            lines.append(f"| `{root}` | {', '.join(sorted(root_cases[root]))} | "
                         f"{root_hits_total[root]} |")
    else:
        lines.append('| - | - | 0 |')
    (output / 'PILOT-SUMMARY.md').write_text('\n'.join(lines) + '\n')
    print(f'wrote {output / "summary.json"}, {output / "PILOT-SUMMARY.md"} '
          f'and {output / "feature-coverage.json"}', flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-cases', type=Path,
                        default=Path('/home/zzx/fuznet/labs/ladder-32-64'))
    parser.add_argument('--output', type=Path,
                        default=Path('/home/zzx/fuznet/labs/pilot-v2-20261129'))
    parser.add_argument('--cases', default=','.join(DEFAULT_CASES),
                        help='comma-separated case directory names')
    parser.add_argument('--arms', default=','.join(DEFAULT_ARMS),
                        help='comma-separated arms: fixed, skeleton, v2')
    parser.add_argument('--variants', type=int, default=80,
                        help='plans per arm (v2 includes its coverage plans)')
    parser.add_argument('--jobs', type=int, default=3)
    parser.add_argument('--threads', type=int, default=4)
    parser.add_argument('--hours', type=float, default=9.0,
                        help='stop starting new tasks after this wall-clock budget')
    parser.add_argument('--seed', type=int, default=20261129)
    parser.add_argument('--timeout', type=float, default=600)
    parser.add_argument('--verify-timeout', type=float, default=180)
    parser.add_argument('--vivado-bin', type=Path,
                        default=Path('/home/zzx/tools/AMD/2026.2/Vivado/bin/vivado'))
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    args.cases = [name for name in args.cases.split(',') if name]
    args.arms = [arm for arm in args.arms.split(',') if arm]
    for arm in args.arms:
        if arm not in MODES:
            raise SystemExit(f'unknown arm: {arm}')
    if not args.vivado_bin.is_file():
        raise SystemExit(f'vivado not found: {args.vivado_bin}')

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    lock_path = output / 'pilot.lock'
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f'{output}: another pilot is running')
        cases = prepare_cases(args.source_cases, output, args.cases)
        tasks = [(case, arm) for case in cases for arm in args.arms
                 if not task_complete(case, arm, args.variants)]
        print(f'cases={len(cases)} arms={len(args.arms)} tasks={len(tasks)} '
              f'jobs={args.jobs} threads={args.threads} variants={args.variants}', flush=True)
        for case, arm in tasks:
            print(f'  task {case.name} {arm}', flush=True)
        if args.dry_run:
            for case, arm in tasks:
                print(' '.join(task_command(case, arm, args)), flush=True)
            return 0

        logs = output / 'logs'
        logs.mkdir(exist_ok=True)
        deadline = time.monotonic() + args.hours * 3600
        running = {}
        pending = list(tasks)
        while pending or running:
            while pending and len(running) < args.jobs and time.monotonic() < deadline:
                case, arm = pending.pop(0)
                log = (logs / f'{case.name}-{arm}.log').open('a')
                process = subprocess.Popen(
                    task_command(case, arm, args), cwd=ROOT,
                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                running[process] = (case, arm, log)
                print(f'start {case.name} {arm} pid={process.pid}', flush=True)
            if not running:
                break
            finished = [process for process in running if process.poll() is not None]
            for process in finished:
                case, arm, log = running.pop(process)
                log.close()
                print(f'finish {case.name} {arm} rc={process.returncode}', flush=True)
                if process.returncode not in (0, 130):
                    print(f'warning: {case.name} {arm} exited {process.returncode}', flush=True)
            if time.monotonic() >= deadline and not pending:
                break
            time.sleep(2)
        if pending:
            print(f'deadline reached; {len(pending)} tasks not started', flush=True)
        summarize(output, cases, args)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
