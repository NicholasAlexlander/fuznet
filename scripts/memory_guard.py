#!/usr/bin/env python3
"""Run a command under a memory guard and log system/process memory.

The guard never changes the command's parallelism.  It is a safety net:
- below --min-available-gib it records LOW in the sample log
- below --critical-available-gib it terminates the whole process tree

Use together with a memory gate in the command (run_trial --min-memory-gib).
"""

from __future__ import annotations

import argparse
import csv
import os
from pathlib import Path
import signal
import subprocess
import time


def meminfo():
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, rest = line.split(":", 1)
        values[key] = int(rest.split()[0])
    return values


def process_tree(pid):
    children = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text().split()
            parent = int(stat[3])
        except (OSError, ValueError, IndexError):
            continue
        children.setdefault(parent, []).append(int(entry.name))
    result, pending = set(), [pid]
    while pending:
        current = pending.pop()
        if current in result:
            continue
        result.add(current)
        pending.extend(children.get(current, ()))
    return result


def tree_rss_kib(pid):
    total = 0
    for child in process_tree(pid):
        try:
            total += int((Path("/proc") / str(child) / "statm").read_text().split()[1])
        except (OSError, ValueError, IndexError):
            pass
    # statm reports pages; use the system page size.
    return total * os.sysconf("SC_PAGE_SIZE") // 1024


def terminate_tree(pid):
    tree = process_tree(pid)
    for child in tree:
        try:
            os.kill(child, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if all(not (Path("/proc") / str(child)).exists() or
               (Path("/proc") / str(child) / "stat").read_text().split()[2] == "Z"
               for child in tree):
            return
        time.sleep(0.5)
    for child in tree:
        try:
            os.kill(child, signal.SIGKILL)
        except ProcessLookupError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--min-available-gib", type=float, default=6.0)
    parser.add_argument("--critical-available-gib", type=float, default=4.0)
    parser.add_argument("--interval", type=float, default=2.0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("provide a command after --")
    if args.critical_available_gib >= args.min_available_gib:
        parser.error("critical threshold must be below the warning threshold")

    args.log.parent.mkdir(parents=True, exist_ok=True)
    handle = args.log.open("w", newline="")
    writer = csv.writer(handle)
    writer.writerow(["timestamp", "label", "mem_available_gib", "swap_free_gib",
                     "load1", "tree_rss_gib", "state"])
    process = subprocess.Popen(command, start_new_session=True)
    killed = False
    try:
        while process.poll() is None:
            info = meminfo()
            available = info["MemAvailable"] / 1024 / 1024
            swap_free = info["SwapFree"] / 1024 / 1024
            load1 = os.getloadavg()[0]
            rss = tree_rss_kib(process.pid) / 1024 / 1024
            if available < args.critical_available_gib:
                state = "CRITICAL"
                if not killed:
                    print(f"{args.label}: CRITICAL memory {available:.2f} GiB; terminating process tree",
                          flush=True)
                    terminate_tree(process.pid)
                    killed = True
            elif available < args.min_available_gib:
                state = "LOW"
            else:
                state = "OK"
            writer.writerow([time.strftime("%Y-%m-%dT%H:%M:%S"), args.label,
                             f"{available:.3f}", f"{swap_free:.3f}",
                             f"{load1:.2f}", f"{rss:.3f}", state])
            handle.flush()
            time.sleep(args.interval)
        returncode = process.wait()
    except KeyboardInterrupt:
        terminate_tree(process.pid)
        returncode = 130
    finally:
        handle.close()
    return 0 if returncode == 0 else returncode


if __name__ == "__main__":
    raise SystemExit(main())
