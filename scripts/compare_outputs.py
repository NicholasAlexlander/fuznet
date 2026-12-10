#!/usr/bin/env python3
"""Capture and compare post-optimization output vectors for two netlists.

The two netlists are simulated independently with the same fuznet-style
deterministic stimulus:

  clk=0; eval; drive every input with mt19937(seed) & 1; clk=1; eval

Outputs are packed one bit per port in the order declared by the gold netlist.
Each cycle is written as a little bit-packed byte string.  The result is a
binary pair plus a JSON/CSV report, so two implementation sequences can be
compared without requiring a miter or a waveform viewer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from gen_miter import load_ports  # fuznet's existing port parser


def find_module(path: Path) -> str:
    text = path.read_text(errors="replace")
    m = re.search(r"^\s*module\s+([A-Za-z_][A-Za-z0-9_]*)", text, re.M)
    if not m:
        raise ValueError(f"no module declaration in {path}")
    return m.group(1)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_tb(path: Path, module: str, clk: str, inputs: list[str],
             outputs: list[str], output_map: list[int], seed: int,
             cycles: int, binary_name: str) -> None:
    lines = [
        "#include <verilated.h>",
        f"#include <V{module}.h>",
        "#include <random>",
        "#include <fstream>",
        "#include <vector>",
        "#include <cstdint>",
        "int main(int argc, char **argv) {",
        "    Verilated::commandArgs(argc, argv);",
        f"    V{module} *top = new V{module};",
        f"    std::mt19937 rng({seed}u);",
        f"    const uint32_t cycles = {cycles}u;",
        '    std::ofstream out("' + binary_name + '", std::ios::binary);',
        "    if (!out) return 2;",
        "    for (uint32_t i = 0; i < cycles; ++i) {",
        f"        top->{clk} = 0; top->eval();",
    ]
    for port in inputs:
        lines.append(f"        top->{port} = rng() & 1u;")
    lines += [
        f"        top->{clk} = 1; top->eval();",
        "        std::vector<unsigned char> packed((%d + 7) / 8, 0);" % len(outputs),
    ]
    for j, idx in enumerate(output_map):
        lines.append(
            f'        if ((top->{outputs[idx]} & 1) != 0) packed[{j // 8}] |= '
            f'(unsigned char)(1u << {j % 8});'
        )
    lines += [
        "        out.write(reinterpret_cast<const char *>(packed.data()),",
        "                  static_cast<std::streamsize>(packed.size()));",
        "    }",
        "    out.close();",
        "    delete top;",
        "    return 0;",
        "}",
    ]
    path.write_text("\n".join(lines) + "\n")


def build_and_run(name: str, netlist: Path, module: str, tb: Path,
                  cell_sim: Path, work: Path, verilator: str,
                  timeout: int) -> Path:
    build = work / f"build-{name}"
    log = work / f"build-{name}.log"
    build.mkdir(parents=True, exist_ok=True)
    cmd = [
        verilator, "-cc", "--exe", "--build", "-DGLBL", "-Wno-fatal",
        f"-I{work}", "--top-module", module, "-Mdir", str(build),
        str(netlist), str(cell_sim), str(tb),
    ]
    proc = subprocess.run(cmd, cwd=work, text=True, capture_output=True,
                          timeout=timeout)
    log.write_text(proc.stdout + proc.stderr)
    if proc.returncode != 0:
        raise RuntimeError(f"Verilator build failed for {name}; see {log}")
    binary = build / f"V{module}"
    if not binary.is_file():
        raise RuntimeError(f"Verilator binary not found: {binary}")
    run = subprocess.run([str(binary)], cwd=work, text=True,
                         capture_output=True, timeout=timeout)
    (work / f"run-{name}.log").write_text(run.stdout + run.stderr)
    if run.returncode != 0:
        raise RuntimeError(f"simulation failed for {name}; see {work / ('run-' + name + '.log')}")
    return work / f"{name}.bin"


def word_at(data: bytes, offset: int, n: int) -> int:
    return int.from_bytes(data[offset:offset + n], "little")


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--gold", required=True, type=Path,
                   help="reference post-optimization netlist (e.g. original sequence)")
    p.add_argument("--gate", required=True, type=Path,
                   help="variant post-optimization netlist (e.g. v2 sequence)")
    p.add_argument("--cell-sim", required=True, type=Path,
                   help="fuznet primitive simulation model")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--cycles", type=int, default=1000)
    p.add_argument("--workdir", type=Path,
                   help="directory for binaries, testbenches and logs")
    p.add_argument("--verilator", default=os.environ.get("VERILATOR_BIN", "verilator"))
    p.add_argument("--timeout", type=int, default=600)
    args = p.parse_args()

    gold = args.gold.resolve()
    gate = args.gate.resolve()
    cell_sim = args.cell_sim.resolve()
    for path in (gold, gate, cell_sim):
        if not path.is_file():
            raise SystemExit(f"missing file: {path}")

    work = (args.workdir or Path(tempfile.mkdtemp(prefix="fuznet-outputs-"))).resolve()
    work.mkdir(parents=True, exist_ok=True)

    gold_module = find_module(gold)
    gate_module = find_module(gate)
    gold_clk, gold_inputs, gold_outputs = load_ports(str(gold))
    gate_clk, gate_inputs, gate_outputs = load_ports(str(gate))
    if gold_clk != gate_clk:
        raise SystemExit(f"clock mismatch: {gold_clk} vs {gate_clk}")
    if set(gold_inputs) != set(gate_inputs):
        raise SystemExit("input port sets differ")
    if set(gold_outputs) != set(gate_outputs):
        raise SystemExit("output port sets differ")
    missing = set(gold_inputs) - set(gate_inputs)
    if missing:
        raise SystemExit(f"gate lacks inputs: {sorted(missing)}")

    # The gold ordering defines the reference bit layout.  Reorder the gate
    # outputs by name so a different declaration order cannot create a false
    # mismatch.
    gate_output_index = {name: i for i, name in enumerate(gate_outputs)}
    gate_map = [gate_output_index[name] for name in gold_outputs]

    gold_tb = work / "tb-gold.cpp"
    gate_tb = work / "tb-gate.cpp"
    write_tb(gold_tb, gold_module, gold_clk, gold_inputs, gold_outputs,
             list(range(len(gold_outputs))), args.seed, args.cycles, "gold.bin")
    write_tb(gate_tb, gate_module, gold_clk, gold_inputs, gate_outputs,
             gate_map, args.seed, args.cycles, "gate.bin")

    gold_bin = build_and_run("gold", gold, gold_module, gold_tb, cell_sim,
                             work, args.verilator, args.timeout)
    gate_bin = build_and_run("gate", gate, gate_module, gate_tb, cell_sim,
                             work, args.verilator, args.timeout)

    gold_data = gold_bin.read_bytes()
    gate_data = gate_bin.read_bytes()
    bytes_per_cycle = (len(gold_outputs) + 7) // 8
    expected = args.cycles * bytes_per_cycle
    if len(gold_data) != expected or len(gate_data) != expected:
        raise SystemExit(
            f"unexpected output size: gold={len(gold_data)}, gate={len(gate_data)}, "
            f"expected={expected}")

    mismatch_cycles = 0
    first_mismatch = None
    mismatches = []
    for cycle in range(args.cycles):
        off = cycle * bytes_per_cycle
        a = word_at(gold_data, off, bytes_per_cycle)
        b = word_at(gate_data, off, bytes_per_cycle)
        if a != b:
            mismatch_cycles += 1
            entry = {
                "cycle": cycle,
                "gold": f"0x{a:x}",
                "gate": f"0x{b:x}",
                "xor": f"0x{a ^ b:x}",
            }
            if first_mismatch is None:
                first_mismatch = entry
            if len(mismatches) < 10000:
                mismatches.append(entry)

    result = {
        "seed": args.seed,
        "cycles": args.cycles,
        "inputs": gold_inputs,
        "outputs": gold_outputs,
        "output_bits": len(gold_outputs),
        "bytes_per_cycle": bytes_per_cycle,
        "bit_order": "output port order; bit 0 = least significant bit",
        "byte_order": "little-endian when read as an integer",
        "gold": {
            "netlist": str(gold),
            "module": gold_module,
            "binary": str(gold_bin),
            "sha256": sha256(gold_bin),
        },
        "gate": {
            "netlist": str(gate),
            "module": gate_module,
            "binary": str(gate_bin),
            "sha256": sha256(gate_bin),
        },
        "same": mismatch_cycles == 0,
        "first_mismatch": first_mismatch,
        "mismatch_cycles": mismatch_cycles,
        "mismatches": mismatches,
    }
    result_path = work / "result.json"
    result_path.write_text(json.dumps(result, indent=2) + "\n")

    width = bytes_per_cycle * 2
    with (work / "outputs.csv").open("w") as f:
        f.write("cycle,gold_hex,gate_hex,xor_hex,equal\n")
        for cycle in range(args.cycles):
            off = cycle * bytes_per_cycle
            a = word_at(gold_data, off, bytes_per_cycle)
            b = word_at(gate_data, off, bytes_per_cycle)
            f.write(f"{cycle},0x{a:0{width}x},0x{b:0{width}x},0x{a ^ b:0{width}x},{int(a == b)}\n")

    with (work / "mismatches.csv").open("w") as f:
        f.write("cycle,gold,gate,xor\n")
        for row in mismatches:
            f.write(f"{row['cycle']},{row['gold']},{row['gate']},{row['xor']}\n")

    # Human-readable 0/1 view.  The leftmost character is output bit 0
    # (the first output port), not the most-significant bit of an integer.
    def bits(value: int, width: int) -> str:
        return "".join("1" if (value >> i) & 1 else "0" for i in range(width))

    bit_width = len(gold_outputs)
    # Plain 0/1-only files: no headers, no labels, one line per cycle.
    plain = {"gold": [], "gate": [], "xor": [], "combined": []}
    for cycle in range(args.cycles):
        off = cycle * bytes_per_cycle
        a = word_at(gold_data, off, bytes_per_cycle)
        b = word_at(gate_data, off, bytes_per_cycle)
        gs = bits(a, bit_width)
        vs = bits(b, bit_width)
        xs = bits(a ^ b, bit_width)
        plain["gold"].append(gs)
        plain["gate"].append(vs)
        plain["xor"].append(xs)
        plain["combined"].append(f"{gs} {vs} {xs}")
    for name, values in plain.items():
        target = work / ("outputs.plain.txt" if name == "combined" else f"{name}.bits")
        target.write_text("\n".join(values) + "\n")

    with (work / "outputs.bits.txt").open("w") as f:
        f.write("outputs (bit 0 first):\n")
        for i, name in enumerate(gold_outputs):
            f.write(f"  bit {i:2d}: {name}\n")
        f.write("\n")
        f.write("cycle  gold_bits         gate_bits         xor_bits         same\n")
        f.write("-----  ----------------  ----------------  ----------------  ----\n")
        for cycle in range(args.cycles):
            off = cycle * bytes_per_cycle
            a = word_at(gold_data, off, bytes_per_cycle)
            b = word_at(gate_data, off, bytes_per_cycle)
            f.write(f"{cycle:5d}  {bits(a, bit_width)}  {bits(b, bit_width)}  "
                    f"{bits(a ^ b, bit_width)}  {'yes' if a == b else 'no'}\n")

    print(json.dumps({k: result[k] for k in
                      ("cycles", "output_bits", "same", "first_mismatch",
                       "mismatch_cycles")}, indent=2))
    print(f"workdir={work}")
    return 0 if mismatch_cycles == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
