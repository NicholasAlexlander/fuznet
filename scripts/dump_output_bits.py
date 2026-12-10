#!/usr/bin/env python3
"""Render gold.bin/gate.bin plus result.json as 0/1 lines."""
import argparse
import json
from pathlib import Path


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--result", required=True, type=Path)
    p.add_argument("--gold", required=True, type=Path)
    p.add_argument("--gate", required=True, type=Path)
    p.add_argument("--output", type=Path, default=None)
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--limit", type=int, default=None)
    args = p.parse_args()

    result = json.loads(args.result.read_text())
    outputs = result["outputs"]
    width = result["output_bits"]
    bpc = result["bytes_per_cycle"]
    gold = args.gold.read_bytes()
    gate = args.gate.read_bytes()
    cycles = result["cycles"]
    end = cycles if args.limit is None else min(cycles, args.start + args.limit)

    def bits(value):
        return "".join("1" if (value >> i) & 1 else "0" for i in range(width))

    lines = ["outputs (bit 0 first):"]
    lines += [f"  bit {i:2d}: {name}" for i, name in enumerate(outputs)]
    lines += ["", "cycle  gold_bits         gate_bits         xor_bits         same",
              "-----  ----------------  ----------------  ----------------  ----"]
    for cycle in range(args.start, end):
        off = cycle * bpc
        a = int.from_bytes(gold[off:off + bpc], "little")
        b = int.from_bytes(gate[off:off + bpc], "little")
        lines.append(f"{cycle:5d}  {bits(a)}  {bits(b)}  {bits(a ^ b)}  {'yes' if a == b else 'no'}")
    text = "\n".join(lines) + "\n"
    if args.output:
        args.output.write_text(text)
        print(f"wrote {args.output}")
    else:
        print(text)


if __name__ == "__main__":
    main()
