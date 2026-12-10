# Random wave implementation (2026-12-09)

## Profiles

`config/profiles/generic/` contains six generic profiles:

```text
g_small             18 netlists
g_medium            16
g_large              8
g_wide_io            8
g_dense_connect     15
g_sequential_mix    15
```

They vary scale, I/O and generic connection/sequential ratios only.

## Wave controller

`scripts/run_random_waves.py`

- shuffles the six profiles
- generates the configured number of unique netlists per wave
- uses P hash and generic stats signature deduplication
- launches `run_variants.py` with `--stop-on-ov`
- 4 workers by default
- one netlist = one case
- a hit stops that netlist immediately

Generation-only smoke:

```text
6 waves
80 netlists
no Vivado/Verilator run
```

## Early stop

`scripts/run_variants.py` now supports:

```text
--stop-on-ov
```

It writes:

```text
case/variants/pure-random-ov/netlist-status.json
```

with:

```text
status = hit | clean | inconclusive
first_hit_variant
random_variants_completed
ov_status_counts
```

Only `ov_mismatch` stops a netlist and counts as a hit.

## Not changed

- `prototype/algo_v2/generator.py`
- v2 parameter pools
- v2 coverage/feature/feedback policy
