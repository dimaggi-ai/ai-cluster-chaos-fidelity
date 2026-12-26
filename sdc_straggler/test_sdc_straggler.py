"""Unit and adversarial boundary tests for sdc_straggler."""

from __future__ import annotations

import datetime
import math
import unittest

from sdc_straggler.cli import default_coherent_fabric, main as cli_main
from sdc_straggler.engine import (
    DatedValue,
    FabricProfile,
    QuarantinePolicyGate,
    QuarantineProposal,
    compare_mitigation_profiles,
    simulate_sdc_straggler_campaign,
    validate_fabric_profile,
)

REF_DATE = datetime.date(2026, 12, 26)


class TestSdcStraggler(unittest.TestCase):
    def test_refuses_multi_site_over_ceiling_future_date_and_null_checkpoint(self) -> None:
        base = default_coherent_fabric()

        # Multi-site refused
        multi = FabricProfile(**{**base.__dict__, "single_coherent_site": False})
        with self.assertRaises(ValueError):
            validate_fabric_profile(multi, 1024, reference_date=REF_DATE)

        # Exceeding max_accelerators_per_fabric refused
        with self.assertRaises(ValueError):
            validate_fabric_profile(base, 10_000_000, reference_date=REF_DATE)

        # Future-dated provenance refused
        future = FabricProfile(
            **{**base.__dict__, "scale_out_bw_gbps": DatedValue(400.0, "spec", "2027-01-01")}
        )
        with self.assertRaises(ValueError):
            validate_fabric_profile(future, 1024, reference_date=REF_DATE)

        # Null checkpoint bandwidth refused for checkpoint-sensitive training
        no_ckpt = FabricProfile(
            **{**base.__dict__, "storage_checkpoint_gbps": None, "storage_checkpoint_note": "not measured"}
        )
        with self.assertRaises(ValueError):
            validate_fabric_profile(no_ckpt, 1024, require_checkpoint_storage=True, reference_date=REF_DATE)

    def test_mitigations_improve_goodput_and_oversubscription_degrades_goodput(self) -> None:
        fabric = default_coherent_fabric()
        cmp_res = compare_mitigation_profiles(fabric, 4096, 720.0, reference_date=REF_DATE)
        self.assertGreater(cmp_res["hardened"]["effective_goodput_ratio"], cmp_res["baseline"]["effective_goodput_ratio"])
        self.assertGreater(cmp_res["recovered_useful_accelerator_hours"], 0.0)
        self.assertLess(
            cmp_res["hardened"]["cost_per_useful_accelerator_hour"],
            cmp_res["baseline"]["cost_per_useful_accelerator_hour"],
        )

        # Worsening scale-out oversubscription lowers useful capacity
        congested = FabricProfile(
            **{**fabric.__dict__, "scale_out_oversubscription": DatedValue(4.0, "4:1 oversubscribed tree", "2026-06-01", "ASSUMPTION")}
        )
        r_nb = simulate_sdc_straggler_campaign(fabric, 4096, 720.0, reference_date=REF_DATE)
        r_ov = simulate_sdc_straggler_campaign(congested, 4096, 720.0, reference_date=REF_DATE)
        self.assertGreater(r_ov.straggler_collective_tax_hours, r_nb.straggler_collective_tax_hours)
        self.assertLess(r_ov.useful_accelerator_hours, r_nb.useful_accelerator_hours)

    def test_quarantine_gate_refuses_nan_self_approval_and_min_gang_breach(self) -> None:
        gate = QuarantinePolicyGate()

        # NaN confidence rejected
        with self.assertRaises(ValueError):
            gate.submit(QuarantineProposal("q-nan", "agent-a", "fab-1", 8, 4096, 3840, math.nan, 0.95, "bad"))

        # Small high-confidence drain within 2% allowed under bounded guardrail
        st1, _ = gate.submit(QuarantineProposal("q-ok", "agent-a", "fab-1", 16, 4096, 3840, 0.90, 0.98, "verified"))
        self.assertEqual(st1, "bounded_auto_approved")

        # Large drain breaching min_gang escalates to human; self-approval refused; authorized human succeeds
        st2, r2 = gate.submit(QuarantineProposal("q-big", "agent-a", "fab-1", 512, 4096, 3840, 0.95, 0.99, "rail fault"))
        self.assertEqual(st2, "escalated_human")
        self.assertIn("min_gang", r2)
        ok_self, _ = gate.approve_escalated("q-big", "agent-a")
        self.assertFalse(ok_self)
        ok_human, _ = gate.approve_escalated("q-big", "dimaggi-cto")
        self.assertTrue(ok_human)
        self.assertTrue(gate.verify_audit_chain())

    def test_cli_demo_exits_zero(self) -> None:
        self.assertEqual(cli_main(["demo"]), 0)


if __name__ == "__main__":
    unittest.main()
