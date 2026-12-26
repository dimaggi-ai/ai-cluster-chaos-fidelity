"""Unit and adversarial boundary tests for sdc_straggler."""

from __future__ import annotations

import copy
import datetime
import io
import json
import math
import unittest
from contextlib import redirect_stdout

from sdc_straggler.cli import default_coherent_fabric, main as cli_main
from sdc_straggler.engine import (
    ALLOWED_EVIDENCE_CLASSES,
    MODEL_ASSUMPTIONS,
    PUBLISHED_SDC_PRIORS,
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
            **{**base.__dict__, "scale_out_bw_gbps": DatedValue(400.0, "spec", "2027-01-01", "EXTERNAL")}
        )
        with self.assertRaises(ValueError):
            validate_fabric_profile(future, 1024, reference_date=REF_DATE)

        # Null checkpoint bandwidth refused for checkpoint-sensitive training
        no_ckpt = FabricProfile(
            **{**base.__dict__, "storage_checkpoint_gbps": None, "storage_checkpoint_note": "not measured"}
        )
        with self.assertRaises(ValueError):
            validate_fabric_profile(no_ckpt, 1024, require_checkpoint_storage=True, reference_date=REF_DATE)

        # Exact capacity allowed
        validate_fabric_profile(base, 16384, reference_date=REF_DATE)

    def test_as_sdc_1_quarantine_strict_int_ordering_fraction_and_strings(self) -> None:
        # Invalid counts: float, NaN, inf, bool, <= 0
        bad_count_cases = [
            (0.5, 100, 98),
            (2, 100.5, 98),
            (2, 100, float("nan")),
            (2, 100, float("inf")),
            (True, 100, 98),
            (2, True, 1),
            (2, 100, False),
            (0, 100, 98),
            (-2, 100, 98),
            (2, 0, 1),
            (2, 100, 0),
            (2, 100, -1),
        ]
        for suspect, total, min_gang in bad_count_cases:
            with self.subTest(suspect=suspect, total=total, min_gang=min_gang):
                gate = QuarantinePolicyGate()
                with self.assertRaises(ValueError):
                    gate.submit(
                        QuarantineProposal("q", "review", "f", suspect, total, min_gang, 0.85, 0.96, "test")  # type: ignore[arg-type]
                    )
                self.assertEqual(gate.audit_log(), [])

        # Invalid ordering: suspect > total or min_gang > total
        for suspect, total, min_gang in ((101, 100, 98), (2, 100, 101)):
            with self.subTest(ordering=(suspect, total, min_gang)):
                gate = QuarantinePolicyGate()
                with self.assertRaises(ValueError):
                    gate.submit(QuarantineProposal("q", "review", "f", suspect, total, min_gang, 0.85, 0.96, "test"))
                self.assertEqual(gate.audit_log(), [])

        # Invalid max_auto_drain_fraction: outside (0.0, 1.0], bool, NaN, inf
        for bad_frac in (True, False, 0.0, -0.1, 1.01, 5.0, math.nan, math.inf, -math.inf):
            with self.subTest(max_auto_drain_fraction=bad_frac):
                with self.assertRaises(ValueError):
                    QuarantinePolicyGate(max_auto_drain_fraction=bad_frac)  # type: ignore[arg-type]

        # Valid boundary fraction = 1.0 accepted
        gate_unit = QuarantinePolicyGate(max_auto_drain_fraction=1.0)
        st, _ = gate_unit.submit(QuarantineProposal("q-unit", "review", "f", 2, 100, 98, 0.85, 0.96, "test"))
        self.assertEqual(st, "bounded_auto_approved")

        # Invalid confidence bounds: NaN, inf, bool, < 0, > 1, inverted
        for cl, ch in (
            (math.nan, 0.95),
            (0.85, math.inf),
            (True, 0.95),
            (-0.01, 0.95),
            (0.85, 1.01),
            (0.95, 0.85),
        ):
            with self.subTest(confidence=(cl, ch)):
                with self.assertRaises(ValueError):
                    QuarantineProposal("q", "review", "f", 2, 100, 98, cl, ch, "test")

        # Invalid empty / whitespace / untrimmed strings
        for kwargs in (
            {"proposal_id": ""},
            {"proposal_id": "   "},
            {"proposal_id": " q"},
            {"proposing_agent": ""},
            {"proposing_agent": "  "},
            {"fabric_id": ""},
            {"fabric_id": "   "},
            {"reason": ""},
            {"reason": "   "},
        ):
            base = dict(
                proposal_id="q",
                proposing_agent="review",
                fabric_id="f",
                suspect_accelerators=2,
                total_fabric_accelerators=100,
                min_gang_accelerators=98,
                confidence_low=0.85,
                confidence_high=0.96,
                reason="test",
            )
            base.update(kwargs)
            with self.subTest(bad_str=kwargs):
                with self.assertRaises(ValueError):
                    QuarantineProposal(**base)  # type: ignore[arg-type]

        # Defense in depth: even if __post_init__ is bypassed, gate.submit() refuses before recording approval
        bypassed = object.__new__(QuarantineProposal)
        for k, v in (
            ("proposal_id", "q-bypass"),
            ("proposing_agent", "review"),
            ("fabric_id", "f"),
            ("suspect_accelerators", 0.5),
            ("total_fabric_accelerators", 100),
            ("min_gang_accelerators", 98),
            ("confidence_low", 0.85),
            ("confidence_high", 0.96),
            ("reason", "test"),
        ):
            object.__setattr__(bypassed, k, v)
        gate_bypass = QuarantinePolicyGate()
        with self.assertRaises(ValueError):
            gate_bypass.submit(bypassed)
        self.assertEqual(gate_bypass.audit_log(), [])

        # Invalid human_approvers configuration refused
        for bad_approvers in ("dimaggi-cto", (), ("",), ("  ",)):
            with self.subTest(bad_approvers=bad_approvers):
                with self.assertRaises(ValueError):
                    QuarantinePolicyGate(human_approvers=bad_approvers)  # type: ignore[arg-type]

    def test_as_sdc_2_proposal_identity_binding_and_rich_audit_entries(self) -> None:
        gate = QuarantinePolicyGate(max_auto_drain_fraction=0.02)
        p_esc = QuarantineProposal("q", "review", "fab-a", 2, 100, 99, 0.85, 0.96, "test")
        st1, r1 = gate.submit(p_esc)
        self.assertEqual(st1, "escalated_human")
        self.assertIn("min_gang", r1)

        # Conflicting reuse of same proposal_id with changed min_gang MUST raise ValueError and preserve state
        p_conflict = QuarantineProposal("q", "review", "fab-a", 2, 100, 98, 0.85, 0.96, "test")
        with self.assertRaises(ValueError):
            gate.submit(p_conflict)

        # State remains escalated_human, not overwritten to bounded_auto_approved; authorized human can still approve
        self.assertEqual(gate._statuses["q"], "escalated_human")
        self.assertTrue(gate.verify_audit_chain())
        self.assertEqual(gate.audit_log()[-1]["event"], "refused_conflicting_proposal_id")

        # Conflicting reuse changing fabric_id, reason, or confidence also refused
        for mutated in (
            QuarantineProposal("q", "review", "fab-b", 2, 100, 99, 0.85, 0.96, "test"),
            QuarantineProposal("q", "review", "fab-a", 2, 100, 99, 0.85, 0.96, "other"),
            QuarantineProposal("q", "review", "fab-a", 2, 100, 99, 0.90, 0.96, "test"),
        ):
            with self.assertRaises(ValueError):
                gate.submit(mutated)
        self.assertEqual(gate._statuses["q"], "escalated_human")

        # Identical immutable payload replay is idempotent and preserves existing state
        st_replay, r_replay = gate.submit(p_esc)
        self.assertEqual((st_replay, r_replay), (st1, r1))
        self.assertTrue(gate.verify_audit_chain())

        # Distinct fabrics produce distinct hash-chained audit entries with full context
        gate_a = QuarantinePolicyGate(max_auto_drain_fraction=0.02)
        gate_b = QuarantinePolicyGate(max_auto_drain_fraction=0.02)
        gate_a.submit(QuarantineProposal("q", "review", "fabric-A", 2, 100, 98, 0.85, 0.96, "test"))
        gate_b.submit(QuarantineProposal("q", "review", "fabric-B", 2, 100, 98, 0.85, 0.96, "test"))
        log_a = gate_a.audit_log()
        log_b = gate_b.audit_log()
        self.assertNotEqual(log_a, log_b)
        self.assertNotEqual(log_a[0]["event_hash"], log_b[0]["event_hash"])
        for log, expected_fab in ((log_a, "fabric-A"), (log_b, "fabric-B")):
            payload = log[0]["payload"]
            self.assertEqual(payload["fabric_id"], expected_fab)
            self.assertEqual(payload["suspect_accelerators"], 2)
            self.assertEqual(payload["total_fabric_accelerators"], 100)
            self.assertEqual(payload["min_gang_accelerators"], 98)
            self.assertEqual(payload["policy_max_auto_drain_fraction"], 0.02)
            self.assertTrue(payload["decision_basis"])
            self.assertTrue(payload["canonical_request_sha256"])

        # Mutating returned audit_log snapshot does not corrupt gate chain
        log_a[0]["payload"]["fabric_id"] = "tampered"
        self.assertTrue(gate_a.verify_audit_chain())
        self.assertEqual(gate_a.audit_log()[0]["payload"]["fabric_id"], "fabric-A")

    def test_as_sdc_3_strict_json_at_4096_and_16384_limit(self) -> None:
        fabric = default_coherent_fabric()

        # 4096 x 720: both baseline and hardened have positive useful hours and finite costs
        cmp_4k = compare_mitigation_profiles(fabric, 4096, 720.0, reference_date=REF_DATE)
        raw_4k = json.dumps(cmp_4k, allow_nan=False)
        parsed_4k = json.loads(raw_4k)
        self.assertGreater(parsed_4k["baseline"]["useful_accelerator_hours"], 0.0)
        self.assertIsNotNone(parsed_4k["baseline"]["cost_per_useful_accelerator_hour"])
        self.assertIsNone(parsed_4k["baseline"]["zero_useful_output_reason"])
        self.assertLess(
            parsed_4k["hardened"]["cost_per_useful_accelerator_hour"],
            parsed_4k["baseline"]["cost_per_useful_accelerator_hour"],
        )

        # 16384 x 720: baseline hits zero useful output -> cost is None (JSON null) with explicit reason
        cmp_16k = compare_mitigation_profiles(fabric, 16384, 720.0, reference_date=REF_DATE)
        raw_16k = json.dumps(cmp_16k, allow_nan=False)
        parsed_16k = json.loads(raw_16k)
        self.assertEqual(parsed_16k["baseline"]["useful_accelerator_hours"], 0.0)
        self.assertIsNone(parsed_16k["baseline"]["cost_per_useful_accelerator_hour"])
        self.assertTrue(parsed_16k["baseline"]["zero_useful_output_reason"])
        self.assertGreater(parsed_16k["hardened"]["useful_accelerator_hours"], 0.0)
        self.assertIsNotNone(parsed_16k["hardened"]["cost_per_useful_accelerator_hour"])
        self.assertIsNone(parsed_16k["hardened"]["zero_useful_output_reason"])

        # CLI compare strict JSON at both 4096 and 16384
        for acc in ("4096", "16384"):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["compare", "--accelerators", acc, "--hours", "720"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            # Re-serialize strictly to guarantee no NaN/Infinity survived
            json.dumps(payload, allow_nan=False)
            self.assertEqual(payload["baseline"]["accelerators"], int(acc))

    def test_as_sdc_4_fabric_shape_and_bandwidth_adequacy_gate(self) -> None:
        base = default_coherent_fabric()

        invalid_profiles = [
            ("whitespace_fabric_id", FabricProfile(**{**base.__dict__, "fabric_id": "   "})),
            ("padded_fabric_id", FabricProfile(**{**base.__dict__, "fabric_id": " fab-a "})),
            ("none_failure_domain", FabricProfile(**{**base.__dict__, "failure_domains": (None,)})),  # type: ignore[arg-type]
            ("whitespace_failure_domain", FabricProfile(**{**base.__dict__, "failure_domains": (" ",)})),
            ("empty_failure_domains", FabricProfile(**{**base.__dict__, "failure_domains": ()})),
            ("string_failure_domains", FabricProfile(**{**base.__dict__, "failure_domains": "rail-0"})),  # type: ignore[arg-type]
            (
                "fractional_domain_size",
                FabricProfile(**{**base.__dict__, "scale_up_domain_size": DatedValue(0.5, "spec", "2026-01-15", "EXTERNAL")}),
            ),
            (
                "bool_domain_size",
                FabricProfile(**{**base.__dict__, "scale_up_domain_size": DatedValue(True, "spec", "2026-01-15", "EXTERNAL")}),
            ),
            (
                "float_max_accelerators",
                FabricProfile(**{**base.__dict__, "max_accelerators_per_fabric": DatedValue(4096.0, "spec", "2026-01-15", "EXTERNAL")}),
            ),
            (
                "domain_size_above_ceiling",
                FabricProfile(**{**base.__dict__, "scale_up_domain_size": DatedValue(1_000_000, "spec", "2026-01-15", "EXTERNAL")}),
            ),
            (
                "tiny_scale_up_bw_below_floor",
                FabricProfile(
                    **{**base.__dict__, "scale_up_bw_gbps_unidirectional": DatedValue(1e-9, "spec", "2026-01-15", "EXTERNAL")}
                ),
            ),
            (
                "tiny_scale_out_bw_below_floor",
                FabricProfile(**{**base.__dict__, "scale_out_bw_gbps": DatedValue(1.0, "spec", "2026-01-15", "EXTERNAL")}),
            ),
        ]
        for label, bad_profile in invalid_profiles:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    simulate_sdc_straggler_campaign(bad_profile, 4096, 720.0, reference_date=REF_DATE)

        # Result explicitly documents the bandwidth adequacy gate scope
        res = simulate_sdc_straggler_campaign(base, 4096, 720.0, reference_date=REF_DATE).to_dict()
        self.assertEqual(
            res["bandwidth_qualification"]["scale_up_bw_model"],
            "workload_adequacy_gate_only_not_linearly_scaled_above_floor",
        )

    def test_as_sdc_5_returned_report_mutation_does_not_leak_across_calls(self) -> None:
        fabric = default_coherent_fabric()
        first = compare_mitigation_profiles(fabric, 4096, 720.0, reference_date=REF_DATE)
        first_snapshot = copy.deepcopy(first)

        # Aggressively mutate returned nested dictionaries and lists
        first["assumptions"]["online_csensor_detection_recall"]["value"] = 0
        first["assumptions"]["online_csensor_detection_recall"]["range"].append(999.0)
        first["assumptions"]["synthetic_burnin_event_escape_multiplier"]["value"] = 0.0
        first["priors"]["aegis_online_sensing_overhead"]["value"] = 0.99

        # Also verify mutating module-level exported dicts does not alter simulations
        orig_model_val = MODEL_ASSUMPTIONS["online_csensor_detection_recall"]["value"]
        orig_prior_val = PUBLISHED_SDC_PRIORS["aegis_online_sensing_overhead"]["value"]
        try:
            MODEL_ASSUMPTIONS["online_csensor_detection_recall"]["value"] = 0.0
            PUBLISHED_SDC_PRIORS["aegis_online_sensing_overhead"]["value"] = 0.99
            second = compare_mitigation_profiles(fabric, 4096, 720.0, reference_date=REF_DATE)
            self.assertEqual(second, first_snapshot)
        finally:
            MODEL_ASSUMPTIONS["online_csensor_detection_recall"]["value"] = orig_model_val
            PUBLISHED_SDC_PRIORS["aegis_online_sensing_overhead"]["value"] = orig_prior_val

    def test_as_sdc_6_strict_iso_dates_evidence_classes_and_source_revisions(self) -> None:
        base = default_coherent_fabric()

        # Non-canonical dates (including Python 3.11 week-date 2026-W23-1) refused
        for bad_date in ("2026-W23-1", "20260601", "2026-6-1", "2026-02-30", "", "2026/01/15"):
            with self.subTest(bad_date=bad_date):
                bad_profile = FabricProfile(
                    **{**base.__dict__, "scale_up_domain_size": DatedValue(8, "spec", bad_date, "EXTERNAL")}
                )
                with self.assertRaises(ValueError):
                    validate_fabric_profile(bad_profile, 4096, reference_date=REF_DATE)

        # Invalid or empty evidence classes refused
        for bad_ev in ("", "   ", "MEASURED", "external", "UNVERIFIED", None):
            with self.subTest(bad_evidence_class=bad_ev):
                bad_profile = FabricProfile(
                    **{**base.__dict__, "scale_up_domain_size": DatedValue(8, "spec", "2026-01-15", bad_ev)}  # type: ignore[arg-type]
                )
                with self.assertRaises(ValueError):
                    validate_fabric_profile(bad_profile, 4096, reference_date=REF_DATE)

        # All allowed evidence classes accepted
        for ok_ev in sorted(ALLOWED_EVIDENCE_CLASSES):
            with self.subTest(ok_evidence_class=ok_ev):
                ok_profile = FabricProfile(
                    **{**base.__dict__, "scale_up_domain_size": DatedValue(8, "spec", "2026-01-15", ok_ev)}
                )
                validate_fabric_profile(ok_profile, 4096, reference_date=REF_DATE)

        # Provenance accuracy: arXiv:2605.04213v1 submitted 2026-05-05, explicit population vs transfer assumptions
        rep = compare_mitigation_profiles(base, 4096, 720.0, reference_date=REF_DATE)
        nan_prior = rep["priors"]["nan_inf_sdc_outcome_share"]
        self.assertEqual(nan_prior["as_of"], "2026-05-05")
        self.assertEqual(nan_prior["source_revision"], "v1 (submitted 2026-05-05)")
        self.assertEqual(nan_prior["evidence_class"], "EXTERNAL")
        self.assertIn("outcome", nan_prior["measured_population"].lower())

        sdch_prior = rep["priors"]["sdchunter_synthetic_burnin_escape_floor"]
        self.assertEqual(sdch_prior["evidence_class"], "EXTERNAL")
        self.assertIn("device", sdch_prior["measured_population"].lower())

        self.assertEqual(rep["assumptions"]["synthetic_burnin_event_escape_multiplier"]["evidence_class"], "ASSUMPTION")
        self.assertEqual(
            rep["assumptions"]["synthetic_burnin_event_escape_multiplier"]["derived_from_prior"],
            "sdchunter_synthetic_burnin_escape_floor",
        )
        self.assertEqual(rep["assumptions"]["nan_only_detector_recall"]["evidence_class"], "ASSUMPTION")
        self.assertEqual(
            rep["assumptions"]["nan_only_detector_recall"]["derived_from_prior"],
            "nan_inf_sdc_outcome_share",
        )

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

    def test_cli_demo_exits_zero_with_strict_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["demo"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        json.dumps(parsed, allow_nan=False)
        self.assertTrue(parsed["quarantine_demo"]["audit_chain_valid"])


if __name__ == "__main__":
    unittest.main()
