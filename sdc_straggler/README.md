# SDC, Burn-In Escape & Collective Straggler Chaos Engine (`sdc_straggler/`)

**What it is:** A coherent-cluster-gated chaos model quantifying how Silent Data Corruption (SDC), synthetic burn-in escapes, and synchronous collective stragglers erode useful accelerator-hours—and how workload-replay screening, two-stage online sensing, localized step recomputation, and policy-gated node quarantine recover goodput.

**Who uses it:** AI infrastructure reliability engineers, cluster SREs, and capacity planners evaluating burn-in, checkpoint, and fault-isolation trade-offs on coherent clusters.

## Run in 60 seconds (clean clone, stdlib Python 3.11+)

```bash
python3 -m sdc_straggler.cli demo
python3 -m sdc_straggler.cli compare --accelerators 4096 --hours 720
python3 -m unittest discover -s sdc_straggler -p 'test_*.py' -v
```

## Evidence Labels & Limits
- **`EXTERNAL`:** Published 2026 empirical priors (`0.86%` online two-stage sensing overhead; `>60%` synthetic burn-in escape floor; `1.01%` NaN/Inf share of SDC outcomes).
- **`ASSUMPTION`:** Workload-replay escape rate, sensing recall, and rollback wall-hours carry explicit sensitivity ranges.
- **`SIMULATED`:** All cluster goodput, wasted accelerator-hour, and cost-per-useful-hour outputs are deterministic offline simulations, not production telemetry.
- Coherent-cluster rule: multi-site pooling, undated fabric parameters, null checkpoint bandwidth, and counts exceeding `max_accelerators_per_fabric` are refused fail-closed.
