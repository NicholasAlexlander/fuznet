# Generic wave profiles

These profiles intentionally avoid device-feature weighting.  They only vary:

- netlist scale (`stop_iter_lambda`)
- input/undriven-network scale
- I/O limits
- sequential module/port probability
- generic connection priorities

They contain no `[targets]`, `[max_counts]`, `[weights]` or `[structures]`.
