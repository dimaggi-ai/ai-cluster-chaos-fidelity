"""CLI for the SDC, Burn-In Escape, and Collective Straggler Chaos Engine."""

from __future__ import annotations

import argparse
import datetime
import json
import sys
from typing import Optional, Sequence

from sdc_straggler.engine import (
    DatedValue,
    FabricProfile,
    QuarantinePolicyGate,
    QuarantineProposal,
    compare_mitigation_profiles,
)


def default_coherent_fabric() -> FabricProfile:
    """Reference single-site HGX-class InfiniBand fabric with dated provenance."""
    return FabricProfile(
        fabric_id="site-a-hgx-ib-ndr-16k",
        single_coherent_site=True,
        scale_up_domain_size=DatedValue(8, "Public 8-way NVSwitch server datasheet", "2026-01-15", "EXTERNAL"),
        scale_up_bw_gbps_unidirectional=DatedValue(3600.0, "Public 900 GB/s bidirectional NVLink datasheet", "2026-01-15", "EXTERNAL"),
        scale_out_bw_gbps=DatedValue(400.0, "Public 400G InfiniBand NDR HCA spec", "2026-01-15", "EXTERNAL"),
        scale_out_oversubscription=DatedValue(1.0, "Non-blocking rail-optimized fat-tree assumption", "2026-06-01", "ASSUMPTION"),
        max_accelerators_per_fabric=DatedValue(16384, "Single-site 3-tier NDR fat-tree ceiling", "2026-06-01", "ASSUMPTION"),
        storage_checkpoint_gbps=DatedValue(3200.0, "Parallel NVMe tier-1 checkpoint bandwidth assumption", "2026-06-01", "ASSUMPTION"),
        failure_domains=("rail-0", "rail-1", "power-pod-a", "power-pod-b"),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="sdc-straggler", description="Coherent-cluster SDC & collective straggler chaos model")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_cmp = sub.add_parser("compare", help="Compare naive burn-in/NaN-only baseline vs replay + online cSensor + localized recompute")
    p_cmp.add_argument("--accelerators", type=int, default=4096)
    p_cmp.add_argument("--hours", type=float, default=720.0)

    sub.add_parser("demo", help="Run end-to-end comparison plus policy-gated quarantine check")

    args = parser.parse_args(argv)
    fabric = default_coherent_fabric()
    ref = datetime.date(2026, 12, 26)

    if args.cmd == "compare":
        try:
            out = compare_mitigation_profiles(fabric, args.accelerators, args.hours, reference_date=ref)
        except ValueError as exc:
            print(f"{parser.prog}: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(out, indent=2, allow_nan=False))
        return 0

    if args.cmd == "demo":
        cmp_res = compare_mitigation_profiles(fabric, 4096, 720.0, reference_date=ref)
        gate = QuarantinePolicyGate(
            human_approvers=("demo-operator",), fabric_limits={fabric.fabric_id: (4096, 3840)}
        )
        s_auto, r_auto = gate.submit(
            QuarantineProposal("q-small", "sdc-watcher", fabric.fabric_id, 16, 4096, 3840, 0.90, 0.98, "Verified periodic SDC on 2 nodes")
        )
        s_esc, r_esc = gate.submit(
            QuarantineProposal("q-large", "sdc-watcher", fabric.fabric_id, 512, 4096, 3840, 0.91, 0.97, "Suspect rail-wide anomaly")
        )
        out = {
            "comparison": cmp_res,
            "quarantine_demo": {
                "small_drain": {"status": s_auto, "reason": r_auto},
                "large_drain": {"status": s_esc, "reason": r_esc},
                "audit_chain_valid": gate.verify_audit_chain(),
            },
        }
        print(json.dumps(out, indent=2, allow_nan=False))
        return 0 if gate.verify_audit_chain() else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
