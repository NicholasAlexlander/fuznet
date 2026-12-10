#!/usr/bin/env python3
"""Run pure-random O/V tests in profile cohorts.

A wave is:

    fixed generic profile -> N generated netlists
    -> each netlist: original O + up to 100 random V
    -> stop that netlist at the first O/V mismatch

No v2 generator or campaign state is used here.
"""

from __future__ import annotations

import argparse
import concurrent.futures
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import random
import secrets
import shutil
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, time as dt_time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROFILES = [
    ("g_small", 18),
    ("g_medium", 16),
    ("g_large", 8),
    ("g_wide_io", 8),
    ("g_dense_connect", 15),
    ("g_sequential_mix", 15),
]
PROFILE_DIR = ROOT / "config" / "profiles" / "generic"
RUN_NAME = "pure-random-ov"


def norm_profile(name: str) -> str:
    return name.strip()


def load_profiles(profile_order: str, seed: int) -> list[tuple[str, int]]:
    items = list(DEFAULT_PROFILES)
    if profile_order == "random":
        random.Random(seed).shuffle(items)
    return items


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(cmd, cwd, log_path, timeout=None):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as log:
        try:
            proc = subprocess.run(cmd, cwd=cwd, stdout=log, stderr=subprocess.STDOUT,
                                  text=True, timeout=timeout)
            return proc.returncode
        except subprocess.TimeoutExpired:
            return 124


def make_case(wave_dir: Path, profile: Path, profile_name: str, seed: int,
              fuznet: str, settings: Path, cells: Path, model: Path,
              timeout: int) -> tuple[Path, dict] | None:
    case = wave_dir / f"case-{profile_name}-0x{seed:08x}"
    if case.exists():
        shutil.rmtree(case)
    case.mkdir(parents=True)
    (case / "logs").mkdir()
    for source, name in (
        (profile, "profile.toml"),
        (settings, "settings.toml"),
        (cells, "cells.yaml"),
        (model, "cell_sim.v"),
        (ROOT / "flows/vivado/impl.tcl", "impl.tcl"),
    ):
        shutil.copy2(source, case / name)
    case_data = {
        "seed": hex(seed),
        "top": "top",
        "clock_period": 10.0,
        "part": "xc7a35ticsg324-1L",
        "wave_profile": profile_name,
        "profile": str(profile),
    }
    (case / "case.json").write_text(json.dumps(case_data, indent=2) + "\n")
    rc = run(
        [fuznet, "generate", "--profile", str(profile),
         "-l", "cells.yaml", "-c", "settings.toml",
         "-s", str(seed), "-v", "-j", "-o", "fuzzed_netlist"],
        case, case / "logs" / "fuznet.log", timeout=max(30, timeout))
    stats = case / "fuzzed_netlist_stats.json"
    netlist = case / "fuzzed_netlist.json"
    if rc != 0 or not stats.exists() or not netlist.exists():
        return None
    data = json.loads(stats.read_text())
    ns = data.get("netlist_stats", {})
    signature = (
        ns.get("total_modules"), ns.get("input_nets"), ns.get("output_nets"),
        ns.get("comb_modules"), ns.get("seq_modules"),
    )
    p_hash = sha256(netlist)
    return case, {"p_hash": p_hash, "signature": signature, "stats": ns}


def generate_wave(wave_dir: Path, profile: Path, profile_name: str, count: int,
                  fuznet: str, settings: Path, cells: Path, model: Path,
                  rng: random.Random, seen_hashes: set[str],
                  seen_signatures: set[tuple], timeout: int) -> list[dict]:
    cases = []
    attempts = 0
    while len(cases) < count and attempts < count * 50:
        attempts += 1
        seed = rng.getrandbits(32)
        if seed == 0:
            continue
        made = make_case(wave_dir, profile, profile_name, seed, fuznet,
                         settings, cells, model, timeout)
        if made is None:
            continue
        case, meta = made
        if meta["p_hash"] in seen_hashes or meta["signature"] in seen_signatures:
            shutil.rmtree(case, ignore_errors=True)
            continue
        seen_hashes.add(meta["p_hash"])
        seen_signatures.add(meta["signature"])
        meta["case"] = str(case)
        meta["seed"] = hex(seed)
        cases.append(meta)
        print(f"{wave_dir.name}: {len(cases)}/{count} {meta['signature']}", flush=True)
    if len(cases) != count:
        raise RuntimeError(f"{wave_dir}: generated only {len(cases)}/{count} unique netlists")
    return cases


def parse_hm(value: str) -> dt_time:
    hour, minute = value.split(":", 1)
    return dt_time(int(hour), int(minute))


def worker_limit(args, now: datetime | None = None) -> int:
    if args.workers is not None:
        return args.workers
    now = now or datetime.now()
    daytime_start = parse_hm(args.day_start)
    night_start = parse_hm(args.night_start)
    current = now.time()
    if daytime_start <= current < night_start:
        return args.day_workers
    return args.night_workers


def run_cases_dynamic(cases: list[dict], args, wave_dir: Path) -> list[dict]:
    """Keep at most the currently allowed number of netlists running.

    A boundary that lowers the limit does not kill active netlists; it only
    stops starting new ones until the running count falls below the limit.
    """
    max_workers = max(args.workers or 0, args.day_workers, args.night_workers)
    pending = list(cases)
    running = {}
    rows = []
    last_limit = None
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        while pending or running:
            limit = worker_limit(args)
            if limit != last_limit:
                print(f"{wave_dir.name}: worker limit -> {limit}", flush=True)
                last_limit = limit
            while pending and len(running) < limit:
                meta = pending.pop(0)
                log_path = Path(meta["case"]) / "logs" / "wave-console.log"
                future = pool.submit(run_case, Path(meta["case"]), args, log_path)
                running[future] = meta
            if not running:
                time.sleep(2)
                continue
            done, _ = wait(running, timeout=5, return_when=FIRST_COMPLETED)
            for future in done:
                meta = running.pop(future)
                try:
                    row = future.result()
                except Exception as exc:
                    row = {"case": Path(meta["case"]).name, "path": meta["case"],
                           "returncode": None, "status": "runner_error",
                           "error": f"{type(exc).__name__}: {exc}"}
                rows.append(row)
                print(f"{wave_dir.name}: {row.get('status', 'unknown')} {row['case']}", flush=True)
    return rows


def run_case(case: Path, args, log_path: Path) -> dict:
    cmd = [
        sys.executable, str(ROOT / "scripts/run_variants.py"), str(case),
        "--sequence-mode", "random-plan",
        "--variants", str(args.variants),
        "--run-name", RUN_NAME,
        "--stop-on-ov",
        "--threads", str(args.threads),
        "--timeout", str(args.timeout),
        "--verify-timeout", str(args.verify_timeout),
        "--ov-cycles", str(args.ov_cycles),
        "--ov-timeout", str(args.ov_timeout),
        "--min-memory-gib", str(args.min_memory_gib),
    ]
    rc = run(cmd, ROOT, log_path, timeout=args.hard_timeout)
    status_path = case / "variants" / RUN_NAME / "netlist-status.json"
    status = {}
    if status_path.exists():
        status = json.loads(status_path.read_text())
    return {"case": case.name, "path": str(case), "returncode": rc, **status}


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--workers", type=int, default=None,
                   help="Fixed worker count; when omitted use the day/night schedule")
    p.add_argument("--day-workers", type=int, default=3)
    p.add_argument("--night-workers", type=int, default=4)
    p.add_argument("--day-start", default="09:00")
    p.add_argument("--night-start", default="23:00")
    p.add_argument("--variants", type=int, default=100)
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--timeout", type=float, default=600)
    p.add_argument("--verify-timeout", type=float, default=180)
    p.add_argument("--ov-cycles", type=int, default=1000)
    p.add_argument("--ov-timeout", type=int, default=600)
    p.add_argument("--hard-timeout", type=int, default=28800)
    p.add_argument("--min-memory-gib", type=float, default=4)
    p.add_argument("--profile-order", choices=("fixed", "random"), default="random")
    p.add_argument("--seed", type=int, default=20261209)
    p.add_argument("--generate-only", action="store_true")
    args = p.parse_args()

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    fuznet = shutil.which("fuznet")
    if fuznet is None:
        raise SystemExit("fuznet unavailable; enter nix develop first")
    settings = ROOT / "config/settings.toml"
    cells = ROOT / "hardware/xilinx/cells.yaml"
    model = ROOT / "hardware/xilinx/cell_sim.v"

    waves = load_profiles(args.profile_order, args.seed)
    manifest = {
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "profile_order": args.profile_order,
        "profiles": [{"name": n, "count": c} for n, c in waves],
        "workers": args.workers,
        "day_workers": args.day_workers,
        "night_workers": args.night_workers,
        "day_start": args.day_start,
        "night_start": args.night_start,
        "variants": args.variants,
        "run_name": RUN_NAME,
        "ov_cycles": args.ov_cycles,
    }
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")

    rng = random.Random(args.seed)
    seen_hashes: set[str] = set()
    seen_signatures: set[tuple] = set()
    all_rows = []
    for wave_index, (name, count) in enumerate(waves, 1):
        profile = PROFILE_DIR / f"{name}.toml"
        if not profile.is_file():
            raise SystemExit(f"missing profile: {profile}")
        wave_dir = output / f"round-{wave_index:02d}-{name}"
        wave_dir.mkdir()
        cases = generate_wave(wave_dir, profile, name, count, fuznet,
                              settings, cells, model, rng,
                              seen_hashes, seen_signatures, args.timeout)
        (wave_dir / "netlists.json").write_text(
            json.dumps(cases, indent=2) + "\n")
        if args.generate_only:
            continue
        print(f"running wave {wave_dir.name}: {len(cases)} netlists", flush=True)
        rows = run_cases_dynamic(cases, args, wave_dir)
        all_rows.extend(rows)
        (wave_dir / "wave-results.json").write_text(json.dumps(rows, indent=2) + "\n")
        (wave_dir / "wave-complete.json").write_text(json.dumps({
            "profile": name,
            "netlists": len(cases),
            "status_counts": dict(Counter(r.get("status", "unknown") for r in rows)),
        }, indent=2) + "\n")
        (output / "results.json").write_text(json.dumps(all_rows, indent=2) + "\n")
    if not args.generate_only:
        (output / "summary.json").write_text(json.dumps({
            "netlists": len(all_rows),
            "status_counts": dict(Counter(r.get("status", "unknown") for r in all_rows)),
            "wave_order": [n for n, _ in waves],
        }, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
