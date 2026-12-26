# SDC, Burn-In Escape & Collective Straggler Chaos Engine (`sdc_straggler/`)

**What it is:** A coherent-cluster-gated chaos model quantifying how Silent Data Corruption (SDC), synthetic burn-in escapes, and synchronous collective stragglers erode useful accelerator-hours—and how workload-replay screening, two-stage online sensing, localized step recomputation, and policy-gated node quarantine recover goodput.

**Who uses it:** AI infrastructure reliability engineers, cluster SREs, and capacity planners evaluating burn-in, checkpoint, and fault-isolation trade-offs on coherent clusters.

## Run in 60 seconds (clean clone, stdlib Python 3.11+)

```bash
python3 -m sdc_straggler.cli demo
python3 -m sdc_straggler.cli compare --accelerators 4096 --hours 720
python3 -m sdc_straggler.cli compare --accelerators 16384 --hours 720
python3 -m unittest discover -s sdc_straggler -p 'test_*.py' -v
```

## Evidence Labels & Limits

- **Strict provenance validation:** Every fabric `DatedValue` requires a canonical `YYYY-MM-DD` calendar date (not week dates or future dates), non-empty source string, and an allowed `evidence_class` (`EXTERNAL`, `ASSUMPTION`, `SIMULATED`, or `EMULATED-MEASURED`).
- **`EXTERNAL`:** Published 2026 empirical priors with explicit source revisions and population scope:
  - AEGIS (USENIX OSDI 2026): `0.86%` observed online two-stage sensing runtime overhead.
  - SDCHUNTER (USENIX OSDI 2026): `>60%` defective-device miss fraction under synthetic microbenchmark burn-in (device population, not directly a fleet event multiplier).
  - GPU Error Pattern Study (`arXiv:2605.04213v1`, submitted `2026-05-05`): `1.01%` share of simulated SDC outcomes manifesting as NaN/Inf (simulator outcome population, not directly measured production detector recall).
- **`ASSUMPTION`:** Cross-population transfer parameters (mapping the external device miss floor to `synthetic_burnin_event_escape_multiplier` and the external NaN/Inf outcome share to `nan_only_detector_recall`), workload-replay escape rate, sensing recall, and rollback wall-hours carry explicit sensitivity ranges.
- **`SIMULATED`:** All cluster goodput, wasted accelerator-hour, and cost-per-useful-hour outputs are deterministic offline simulations, not production telemetry.
- **Strict JSON output:** All CLI outputs enforce `allow_nan=False`. When simulated losses exhaust raw accelerator-hours (for example, the naive baseline at `16384 × 720`), `cost_per_useful_accelerator_hour` is emitted as `null` alongside an explicit `zero_useful_output_reason`.
- **Coherent-cluster & bandwidth gate:** Multi-site pooling, whitespace IDs, invalid `failure_domains`, non-integer or oversized `scale_up_domain_size` (`> max_accelerators_per_fabric`), null checkpoint bandwidth, and fabrics below the workload bandwidth floors (`min_scale_up_bw_gbps_unidirectional`, `min_scale_out_bw_gbps`) are refused fail-closed. Once above the workload floor, `scale_up_bw_gbps_unidirectional` is treated as an adequacy gate rather than linearly scaled into goodput; `scale_out_bw_gbps` is both floor-gated and used in collective straggler amplification.
