# Offline validation — iteration 2

Date: 2026-11-29  
Branch: `design/algo-v2`  
No Vivado run; this only checks plan shape, Tcl generation, coverage and similarity statistics.

## Setup

- Cases: `labs/ladder-32-64/case-*` (8 cases from the previous ladder experiment).
- Plans per case: 128 (7 coverage + 121 random).
- Seed: 1 for every case, so length samples repeat across cases.
- Coverage stop: off.
- Tcl renderer: the current `/home/zzx/fuznet/scripts/run_variants.py`
  (`generate_tcl(..., skeleton=True)`). That file is untracked in this branch,
  so the validation script takes `--runner`.

Commands:

```bash
python3 prototype/algo_v2/offline_validation.py \
  --cases /home/zzx/fuznet/labs/ladder-32-64 \
  --runner /home/zzx/fuznet/scripts/run_variants.py \
  --plans 128 \
  --output /tmp/algo-v2-validation-128.json
```

## Results

All 8 cases:

| Check | Result |
|---|---|
| Coverage plans | 7 |
| Coverage complete | yes |
| Phase actions missing | 0 |
| Must items missing | 0 |
| Anchor items missing | 0 |
| Tcl errors | 0 / 1024 plans |
| Similarity rejections | 0 |
| Max similarity observed | 0.393–0.466 |
| Mean similarity | 0.295–0.300 |

Length means (sampled actions, random phase):

| Case | pre | mid | post |
|---|---:|---:|---:|
| carry `0x000186a8` | 5.116 | 6.033 | 2.587 |
| carry `0x000186a9` | 4.975 | 6.132 | 2.612 |
| lut `0x000186a5` | 5.116 | 6.033 | 2.587 |
| lut `0x000186b9` | 5.116 | 6.033 | 2.587 |
| registers `0x000186ae` | 4.975 | 6.132 | 2.612 |
| registers `0x000186b8` | 4.975 | 6.132 | 2.612 |
| srl `0x000186a3` | 5.116 | 6.033 | 2.587 |
| srl `0x000186c0` | 5.116 | 6.033 | 2.587 |
| Expected (sigma=0.75L) | 5.26 | 6.03 | 2.94 |

The pre/post means differ from the expected values by about one standard
error at 121 samples; they are close enough for the pilot. The mid mean matches
closely.

## What this validates

1. **Stage adapter.** `Plan.to_stages()` produces exactly the stage names and
   command order used by `generate_tcl()`. Flattened commands match
   `Plan.commands()` in all 1024 plans.
2. **Checks and repair rule.** `repair` never contains `-tns_cleanup`;
   `reroute_cleanup` contains it. Every plan has exactly one `place` and one
   `route`, in that order.
3. **Coverage.** Seven plans cover every legal phase action and every
   place/route anchor parameter item. All feature must-items are covered.
4. **Feature input.** `case.json` parsing works for CARRY4, MUXF, SRL, LUT and
   register counts. The current eight cases have no DSP or BRAM, so those must
   rules are inactive.
5. **Tcl generation.** No exceptions and no missing commands across 1024 plans.

## Caveats

- Similarity threshold 0.90 is effectively inactive on this corpus: the maximum
  observed similarity is about 0.47. Keep it as a guard for the pilot, but do
  not expect it to change results. If we later want it to have an effect, the
  threshold needs to be around 0.55–0.60.
- Length means are from the same seed across cases; the real runner will use
  case-specific seeds, so distributions will differ slightly.
- This is offline only. The next step is the small Vivado pilot.
