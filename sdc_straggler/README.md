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

## Configure the offline quarantine gate

Supply a trusted snapshot of active accelerator counts and minimum gang sizes independently of proposals. The synthetic example uses a 4,096-accelerator allocation on one fabric. Its minimum gang is 3,840.

```python
from sdc_straggler.engine import QuarantinePolicyGate, QuarantineProposal

gate = QuarantinePolicyGate(fabric_limits={"training-a": (4096, 3840)})
proposal = QuarantineProposal("q1", "monitor", "training-a", 80, 4096, 3840, 0.92, 0.99, "fault")
assert gate.submit(proposal)[0] == "bounded_auto_approved"
```

The gate copies this mapping at construction. Unconfigured gates, unknown fabrics and inconsistent counts raise `ValueError` on submission, including the first request. Keep a single gate for the simulation to preserve its cumulative budget. At the default 2% limit, a second distinct 80-accelerator request escalates. Constructing a fresh instance loses all prior decisions. This simulation does not discover inventory, authenticate identities or drain hardware.

Campaigns reject non-finite results and positive hour denominators that would display as zero at two decimals. The comparison CLI returns exit code 2 and a diagnostic on stderr for invalid scenarios.

## Evidence Labels & Limits

- **Strict provenance validation:** Every fabric `DatedValue` requires a canonical `YYYY-MM-DD` calendar date (not week dates or future dates), non-empty source string, and an allowed `evidence_class` (`EXTERNAL`, `ASSUMPTION`, `SIMULATED`, or `EMULATED-MEASURED`).
- **`EXTERNAL`:** Published 2026 empirical priors with explicit source revisions and population scope:
  - AEGIS (USENIX OSDI 2026): `0.86%` observed online two-stage sensing runtime overhead.
  - SDCHUNTER (USENIX OSDI 2026): `>60%` defective-device miss fraction under synthetic microbenchmark burn-in (device population, not directly a fleet event multiplier).
  - GPU Error Pattern Study (`arXiv:2605.04213v1`, submitted `2026-05-05`): `1.01%` share of simulated SDC outcomes manifesting as NaN/Inf (simulator outcome population, not directly measured production detector recall).
- **`ASSUMPTION`:** Cross-population transfer parameters (mapping the external device miss floor to `synthetic_burnin_event_escape_multiplier` and the external NaN/Inf outcome share to `nan_only_detector_recall`), workload-replay escape rate, sensing recall, and rollback wall-hours carry explicit sensitivity ranges.
- **`SIMULATED`:** All cluster goodput, wasted accelerator-hour, and cost-per-useful-hour outputs are deterministic offline simulations, not production telemetry.
- **Explicit scenario inputs (`ASSUMPTION`):** Every `SdcChaosResult.to_dict()` payload emits the actual validated `base_sdc_events_per_10k_gpu_hours`, `straggler_rate_per_10k_gpu_hours`, and `hourly_cost_per_accelerator_usd` inputs under `scenario_inputs` with units, `ASSUMPTION` evidence class, and `"default"` or `"caller-supplied scenario"` provenance so headline outputs depend on explicit inputs and are never confused with measured fleet rates.
- **Strict JSON output:** All CLI outputs enforce `allow_nan=False`. When simulated losses exhaust raw accelerator-hours (for example, the naive baseline at `16384 × 720`), `cost_per_useful_accelerator_hour` is emitted as `null` alongside an explicit `zero_useful_output_reason`.
- **Coherent-cluster & bandwidth gate:** Multi-site pooling, whitespace IDs, invalid `failure_domains`, non-integer or oversized `scale_up_domain_size` (`> max_accelerators_per_fabric`), null checkpoint bandwidth, and fabrics below the workload bandwidth floors (`min_scale_up_bw_gbps_unidirectional`, `min_scale_out_bw_gbps`) are refused fail-closed. Once above the workload floor, `scale_up_bw_gbps_unidirectional` is treated as an adequacy gate rather than linearly scaled into goodput; `scale_out_bw_gbps` is both floor-gated and used in collective straggler amplification.
- **Offline `SIMULATED` quarantine policy gate scope:** `QuarantinePolicyGate` is a single-instance, in-process, thread-safe offline gate. It binds `(total_fabric_accelerators, min_gang_accelerators)` per `fabric_id` for the life of the gate (failing closed on conflicting metadata), tracks monotonic per-fabric cumulative approved drains (both autonomous and human-approved; pending escalations do not count), compares cumulative drains against exact decimal `max_auto_drain_fraction` without float rounding, preserves human escalation for `min_gang` breaches and idempotent replay, verifies proposer identity against immutable canonical records, and rejects delayed human approvals that would overbook past `total_fabric_accelerators`. It does not model live cluster recovery, node uncordon, state reset, or cross-process distributed state.
