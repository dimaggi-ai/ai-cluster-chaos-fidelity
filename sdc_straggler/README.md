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

## How the campaign counts losses

Start with a clean run lasting `T` hours. For a single qualified fabric with
`N` accelerators, the simulated hourly arrival rate of undetected corruption is
`λ = N × base_rate / 10,000 × escape_multiplier × (1 − recall)`.
Assume independent Poisson arrivals. Each arrival opens an 18-hour window
that ends at the campaign boundary if sooner. Overlapping windows count once.
An earlier discovery does not cancel a later window.

At hour `t`, at least one window is open with probability
`1 − exp(−λ × min(t, 18))`. Average that probability over the campaign and
multiply by `N × T` to obtain expected lost accelerator-hours. The engine
integrates the initial rise and any constant remainder separately. Zero
arrivals give zero loss. This union calculation applies to undetected
corruption only. The model adds sensing, detected-event recovery and straggler
losses separately and caps total loss at the raw hours. It assigns no time
or monetary cost to workload replay screening.

### The result depends on the base corruption rate

The default of `0.08` events per 10,000 GPU-hours is a stress case with no
published basis. AEGIS detected 18 incidents in 35 million GPU-hours, about
`0.0051` per 10,000, so the default is about 16 times higher. The AEGIS figure
counts detected incidents in one fleet. It is a lower bound there and may not
transfer to another fleet.

| Simulated example | Gain at 0.0051 (AEGIS detected) | Gain at 0.08 (default) | Gain at 0.16 (twice default) |
|---|---:|---:|---:|
| 4,096 accelerators, 720 hours | 1.286 | 27.795 | 47.858 |
| 16,384 accelerators, 1 hour | -0.615 | 2.897 | 6.464 |
| 16,384 accelerators, 24 hours | 4.440 | 51.266 | 69.759 |
| 16,384 accelerators, 720 hours | 7.440 | 71.598 | 88.068 |

[AEGIS §7.3](https://www.usenix.org/system/files/osdi26-lei.pdf) reports that
all GPUs underwent stress testing before training. The table uses the detected
rate **after screening** as an input **before burn-in**. If the baseline's
assumed 60% event escape rate applied to that screening, an illustrative input of
`0.0051 / 0.60 = 0.0085` events per 10,000 GPU-hours would yield `SIMULATED`
goodput gains over 720 hours of 2.690 percentage points at 4,096 accelerators
and 12.570 at 16,384.

Gains are percentage points of goodput with the default fabric. A negative
gain means mitigation costs more than it saves: at the AEGIS rate, a 1-hour run
loses more to online sensing than it recovers. Do not quote the default column
without the AEGIS column.

Every comparison report repeats
these three cases for its own inputs under `base_rate_sensitivity`. Change
`--accelerators` and `--hours` in the comparison command to reproduce a row.
The other assumptions stay at their defaults, so this is not a full
uncertainty range.

At the default rate, the baseline share of hours under corruption at 16,384
accelerators is 3.79% for 1 hour, 53.50% for 24 hours and 74.64% for 720 hours.

### Bandwidth and collective assumptions

The comparison report labels the following inputs `ASSUMPTION`. The sensitivity
ranges span half to twice each reference value for scenario analysis. The
factor bounds below are fixed model limits.

- Global rollback time scales by `3200 / checkpoint_Gbps`, clipped to 0.5–4.
  There is no further penalty below 800 Gbps or benefit above 6,400 Gbps.
- Collective delay scales by `max(0.5, 400 / scale_out_Gbps)` before
  oversubscription. Speeds above 800 Gbps give no further benefit. The default
  workload refuses scale-out below 100 Gbps.
- Each straggler event costs 0.04 cluster wall-hours times that collective
  factor, oversubscription and `1 + 0.08 × log2(domains_spanned)`. Round the
  number of scale-up domains up to a whole domain.

## Configure the offline quarantine gate

Supply a trusted snapshot of active accelerator counts and minimum gang sizes independently of proposals. The synthetic example uses a 4,096-accelerator allocation on one fabric. Its minimum gang is 3,840.

```python
from sdc_straggler.engine import QuarantinePolicyGate, QuarantineProposal

gate = QuarantinePolicyGate(
    human_approvers=("demo-operator",),
    fabric_limits={"training-a": (4096, 3840)},
)
proposal = QuarantineProposal("q1", "monitor", "training-a", 80, 4096, 3840, 0.92, 0.99, "fault")
assert gate.submit(proposal)[0] == "bounded_auto_approved"
```

The gate copies the inventory and approver names at construction. Unknown
fabrics, inconsistent counts and requests larger than the remaining inventory
raise `ValueError`. By default, no name may approve an escalation. Only an
explicitly listed name distinct from the proposer can approve it. Every
approval rechecks the current minimum gang and remaining inventory under lock.
A gang breach escalates for review and cannot be approved while infeasible.

Automatic approval requires a lower confidence bound of at least 0.85 and
a cumulative drain within the limit. At the default 2% limit a second distinct
80-accelerator request escalates. Keep a single instance throughout the
simulation. A fresh instance loses prior decisions. This simulation does
not discover inventory, authenticate identities or drain hardware.

Campaigns reject non-finite results and positive hour denominators that would display as zero at two decimals. The comparison CLI returns exit code 2 and a diagnostic on stderr for invalid scenarios.

## Evidence Labels & Limits

- **Strict provenance validation:** Every fabric `DatedValue` requires a canonical `YYYY-MM-DD` calendar date (not week dates or future dates), non-empty source string, and an allowed `evidence_class` (`EXTERNAL`, `ASSUMPTION`, `SIMULATED`, or `EMULATED-MEASURED`).
- **`EXTERNAL`:** Published 2026 empirical priors with explicit source revisions and population scope:
  - AEGIS (USENIX OSDI 2026): `0.86%` observed online two-stage sensing runtime overhead.
  - AEGIS, detected incidents: 18 in 35 million GPU-hours, about `0.0051` per 10,000 (one fleet, lower bound).
  - SDCHUNTER (USENIX OSDI 2026): `>60%` defective-device miss fraction under synthetic microbenchmark burn-in (device population, not directly a fleet event multiplier).
  - GPU Error Pattern Study (`arXiv:2605.04213v1`, submitted `2026-05-05`): `1.01%` share of simulated SDC outcomes manifesting as NaN/Inf (simulator outcome population, not directly measured production detector recall).
- **`ASSUMPTION`:** Cross-population transfer parameters (mapping the external device miss floor to `synthetic_burnin_event_escape_multiplier` and the external NaN/Inf outcome share to `nan_only_detector_recall`), workload-replay escape rate, sensing recall, and rollback wall-hours carry explicit sensitivity ranges.
- **`SIMULATED`:** All cluster goodput, wasted accelerator-hour, and cost-per-useful-hour outputs are deterministic offline simulations, not production telemetry.
- **Explicit scenario inputs (`ASSUMPTION`):** Every `SdcChaosResult.to_dict()` payload emits the actual validated `base_sdc_events_per_10k_gpu_hours`, `straggler_rate_per_10k_gpu_hours`, and `hourly_cost_per_accelerator_usd` inputs under `scenario_inputs` with units, `ASSUMPTION` evidence class, and `"default"` or `"caller-supplied scenario"` provenance so headline outputs depend on explicit inputs and are never confused with measured fleet rates.
- **Strict JSON output:** All CLI outputs enforce `allow_nan=False`. When simulated losses exhaust raw accelerator-hours (for example, the baseline at `16384 × 720` with `straggler_rate_per_10k_gpu_hours=5.0` in the Python API), `cost_per_useful_accelerator_hour` is emitted as `null` alongside an explicit `zero_useful_output_reason`.
- **Coherent-cluster & bandwidth gate:** Multi-site pooling, whitespace IDs, invalid `failure_domains`, non-integer or oversized `scale_up_domain_size` (`> max_accelerators_per_fabric`), null checkpoint bandwidth, and fabrics below the workload bandwidth floors (`min_scale_up_bw_gbps_unidirectional`, `min_scale_out_bw_gbps`) are refused fail-closed. Once above the workload floor, `scale_up_bw_gbps_unidirectional` is treated as an adequacy gate rather than linearly scaled into goodput; `scale_out_bw_gbps` is both floor-gated and used in collective straggler amplification.
- **Offline `SIMULATED` quarantine policy gate scope:** `QuarantinePolicyGate` is a single-instance, in-process, thread-safe offline gate. It binds `(total_fabric_accelerators, min_gang_accelerators)` per `fabric_id` for the life of the gate (failing closed on conflicting metadata), tracks monotonic per-fabric cumulative approved drains (both autonomous and human-approved; pending escalations do not count), compares cumulative drains against exact decimal `max_auto_drain_fraction` without float rounding, preserves human escalation for `min_gang` breaches and idempotent replay, verifies proposer identity against immutable canonical records, and rejects delayed human approvals that would overbook past `total_fabric_accelerators`. It does not model live cluster recovery, node uncordon, state reset, or cross-process distributed state.
