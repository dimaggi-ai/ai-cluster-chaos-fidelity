"""Unit and adversarial boundary tests for sdc_straggler."""

from __future__ import annotations

import copy
import datetime
import io
import json
import math
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import Decimal

from sdc_straggler.cli import default_coherent_fabric, main as cli_main
from sdc_straggler.engine import (
    _base_rate_sensitivity,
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
    def test_inventory_is_independent_even_on_first_request(self) -> None:
        limits = {"x": (4096, 3840)}
        gate = QuarantinePolicyGate(fabric_limits=limits)
        limits["x"] = (1_000_000, 1)
        limits["new"] = (4096, 3840)
        for fid, total, gang in (("x", 1_000_000, 1), ("x", 4096, 1), ("new", 4096, 3840)):
            with self.subTest(fid=fid, total=total, gang=gang), self.assertRaises(ValueError):
                gate.submit(QuarantineProposal("q", "agent", fid, 400, total, gang, .95, .99, "fault"))
        self.assertEqual(gate.audit_log()[-1]["event"], "refused_unknown_fabric")
        real = QuarantineProposal("q", "agent", "x", 400, 4096, 3840, .95, .99, "fault")
        with self.assertRaisesRegex(ValueError, "unconfigured"):
            QuarantinePolicyGate().submit(real)
        self.assertEqual(gate.submit(real)[0], "escalated_human")
        self.assertTrue(gate.verify_audit_chain())

    def test_bad_inventory_fails_during_construction(self) -> None:
        for bad in ([], {" x": (4, 1)}, {1: (4, 1)}, {"x": [4, 1]}, {"x": (4,)},
                    {"x": (True, 1)}, {"x": (4, 1.0)}, {"x": (4, 0)}, {"x": (4, 5)}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                QuarantinePolicyGate(fabric_limits=bad)

    def test_unrepresentable_scenario_and_policy_inputs(self) -> None:
        for hours in (1e308, 1e-309, 10**500):
            with self.subTest(hours=hours), self.assertRaises(ValueError):
                simulate_sdc_straggler_campaign(default_coherent_fabric(), 4096, hours)
        for rate in (Decimal("1E-100000000"), Decimal("1e-324"), 10**500):
            with self.subTest(rate=rate), self.assertRaises(ValueError):
                QuarantinePolicyGate(max_auto_drain_fraction=rate)
        with self.assertRaises(ValueError):
            simulate_sdc_straggler_campaign(
                default_coherent_fabric(), 4096, 720, hourly_cost_per_accelerator_usd=1e308
            )
        stderr = io.StringIO()
        with redirect_stderr(stderr), redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(cli_main(["compare", "--hours", "1e308"]), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("raw_accelerator_hours", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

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
                gate = QuarantinePolicyGate(fabric_limits={"f": (100, 98)})
                with self.assertRaises(ValueError):
                    gate.submit(
                        QuarantineProposal("q", "review", "f", suspect, total, min_gang, 0.85, 0.96, "test")  # type: ignore[arg-type]
                    )
                self.assertEqual(gate.audit_log(), [])

        # Invalid ordering: suspect > total or min_gang > total
        for suspect, total, min_gang in ((101, 100, 98), (2, 100, 101)):
            with self.subTest(ordering=(suspect, total, min_gang)):
                gate = QuarantinePolicyGate(fabric_limits={"f": (100, 98)})
                with self.assertRaises(ValueError):
                    gate.submit(QuarantineProposal("q", "review", "f", suspect, total, min_gang, 0.85, 0.96, "test"))
                self.assertEqual(gate.audit_log(), [])

        # Invalid max_auto_drain_fraction: outside (0.0, 1.0], bool, NaN, inf
        for bad_frac in (True, False, 0.0, -0.1, 1.01, 5.0, math.nan, math.inf, -math.inf):
            with self.subTest(max_auto_drain_fraction=bad_frac):
                with self.assertRaises(ValueError):
                    QuarantinePolicyGate(max_auto_drain_fraction=bad_frac)  # type: ignore[arg-type]

        # Valid boundary fraction = 1.0 accepted
        gate_unit = QuarantinePolicyGate(
            max_auto_drain_fraction=1.0,
            fabric_limits={"f": (100, 98)},
        )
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
        gate_bypass = QuarantinePolicyGate(fabric_limits={"f": (100, 98)})
        with self.assertRaises(ValueError):
            gate_bypass.submit(bypassed)
        self.assertEqual(gate_bypass.audit_log(), [])

        # Invalid human_approvers configuration refused
        for bad_approvers in ("operator", None, ("",), ("  ",)):
            with self.subTest(bad_approvers=bad_approvers):
                with self.assertRaises(ValueError):
                    QuarantinePolicyGate(human_approvers=bad_approvers)  # type: ignore[arg-type]

    def test_as_sdc_2_proposal_identity_binding_and_rich_audit_entries(self) -> None:
        gate = QuarantinePolicyGate(
            max_auto_drain_fraction=0.02,
            fabric_limits={"fab-a": (100, 99)},
        )
        p_esc = QuarantineProposal("q", "review", "fab-a", 2, 100, 99, 0.85, 0.96, "test")
        st1, r1 = gate.submit(p_esc)
        self.assertEqual(st1, "escalated_human")
        self.assertIn("min_gang", r1)

        # Conflicting reuse of same proposal_id with changed min_gang MUST raise ValueError and preserve state
        p_conflict = QuarantineProposal("q", "review", "fab-a", 2, 100, 98, 0.85, 0.96, "test")
        with self.assertRaises(ValueError):
            gate.submit(p_conflict)

        # The original proposal remains escalated and the minimum gang still applies.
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
        gate_a = QuarantinePolicyGate(
            max_auto_drain_fraction=0.02,
            fabric_limits={"fabric-A": (100, 98)},
        )
        gate_b = QuarantinePolicyGate(
            max_auto_drain_fraction=0.02,
            fabric_limits={"fabric-B": (100, 98)},
        )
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

        # Extreme straggler rate exhausts the baseline. Never divide by zero.
        cmp_16k = compare_mitigation_profiles(
            fabric, 16384, 720.0, straggler_rate_per_10k_gpu_hours=5.0, reference_date=REF_DATE
        )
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

    def test_campaign_regressions_against_independent_time_integration(self) -> None:
        # Reference values from midpoint integration of pointwise coverage over the
        # campaign (120,000 intervals), with the other wall-time taxes added separately.
        for count, hours, baseline, hardened, gain_pp in (
            (16384, 1, 15039.70, 15514.42, 2.897),
            (16384, 24, 165490.34, 367077.13, 51.266),
            (16384, 720, 2470841.44, 10916910.84, 71.598),
            (4096, 24, 78517.38, 96124.11, 17.910),
            (4096, 720, 2057984.87, 2877692.77, 27.795),
        ):
            with self.subTest(count=count, hours=hours):
                out = compare_mitigation_profiles(default_coherent_fabric(), count, hours, reference_date=REF_DATE)
                self.assertEqual(out["baseline"]["useful_accelerator_hours"], baseline)
                self.assertEqual(out["hardened"]["useful_accelerator_hours"], hardened)
                self.assertEqual(out["goodput_gain_pp"], gain_pp)
                for name, modes in (
                    ("baseline", ("synthetic_burnin", "nan_only", "global_checkpoint")),
                    ("hardened", ("workload_replay", "online_csensor_cverifier", "localized_step_recompute")),
                ):
                    self.assertEqual(
                        tuple(out[name][k] for k in ("screening_mode", "detection_mode", "recovery_mode")), modes
                    )

    def test_coverage_at_zero_rare_arrivals_and_window_boundary(self) -> None:
        def poisoned(hours: float, rate: float) -> float:
            r = simulate_sdc_straggler_campaign(
                default_coherent_fabric(), 4096, hours, reference_date=REF_DATE,
                screening_mode="none", detection_mode="nan_only", base_sdc_events_per_10k_gpu_hours=rate,
            )
            return r.undetected_poisoned_hours / r.raw_accelerator_hours

        self.assertEqual(poisoned(18, 0), 0)
        # At very low rate, nearly all events are isolated. Mean duration is half
        # the run before the window limit, and 18 - 18²/(2T) in longer runs.
        tiny = 1e-18
        per_hour = 4096 * tiny / 10000 * (1 - 0.0101)
        for hours, duration in ((1, 0.5), (18, 9), (36, 13.5)):
            self.assertAlmostEqual(poisoned(hours, tiny) / per_hour, duration, places=12)
        # One expected arrival by the cutoff gives integral 1/e.
        rate = 10000 / (4096 * 18 * (1 - 0.0101))
        self.assertAlmostEqual(poisoned(18, rate), 1 / math.e, places=14)
        self.assertAlmostEqual(poisoned(36, rate), 0.5, places=14)

    def test_labeled_assumptions_and_bandwidth_saturation(self) -> None:
        fabric = default_coherent_fabric()
        report = compare_mitigation_profiles(fabric, 4096, 720, reference_date=REF_DATE)
        for key, value in (("checkpoint_reference_gbps", 3200), ("scale_out_reference_gbps", 400),
                           ("straggler_penalty_per_domain_doubling", 0.08), ("straggler_hours_per_event", 0.04)):
            assumption = report["assumptions"][key]
            self.assertEqual(assumption["value"], value)
            self.assertEqual(assumption["evidence_class"], "ASSUMPTION")
            low, high = assumption["range"]
            self.assertLess(low, value)
            self.assertGreater(high, value)
        for bw, expected_tax in ((200, 58175.33), (400, 29087.67), (800, 14543.83), (1600, 14543.83)):
            profile = replace(fabric, scale_out_bw_gbps=replace(fabric.scale_out_bw_gbps, value=bw))
            result = compare_mitigation_profiles(profile, 4096, 720, reference_date=REF_DATE)
            self.assertEqual(result["baseline"]["straggler_collective_tax_hours"], expected_tax)
        for bw, multiplier in ((400, 4), (800, 4), (1600, 2), (3200, 1), (6400, 0.5), (12800, 0.5)):
            profile = replace(fabric, storage_checkpoint_gbps=DatedValue(bw, "test", "2026-01-01", "ASSUMPTION"))
            result = simulate_sdc_straggler_campaign(
                profile, 4096, 720, recovery_mode="global_checkpoint", reference_date=REF_DATE,
            )
            self.assertAlmostEqual(result.recovery_rollback_hours, result.detected_sdc_events * 1.25 * multiplier * 4096)

    def test_both_profiles_honor_custom_workload_bandwidth_floors(self) -> None:
        fabric = default_coherent_fabric()
        for field, floor in (
            ("scale_out_bw_gbps", 325.0),
            ("scale_out_bw_gbps", 75.0),
            ("scale_up_bw_gbps_unidirectional", 2400.0),
            ("scale_up_bw_gbps_unidirectional", 1200.0),
        ):
            with self.subTest(field=field, floor=floor):
                key = f"min_{field}"
                requested = {key: floor}
                bandwidth = DatedValue(floor, "test", "2026-01-01", "ASSUMPTION")
                at_floor = replace(fabric, **{field: bandwidth})
                below = replace(fabric, **{field: replace(bandwidth, value=floor - 1)})
                with self.assertRaisesRegex(ValueError, field):
                    compare_mitigation_profiles(below, 4096, 720, reference_date=REF_DATE, **requested)

                report = compare_mitigation_profiles(at_floor, 4096, 720, reference_date=REF_DATE, **requested)
                for arm in ("baseline", "hardened"):
                    self.assertEqual(report[arm]["bandwidth_qualification"][key], floor, arm)

    def test_base_rate_is_sourced_and_reported_at_both_ends(self) -> None:
        fabric = default_coherent_fabric()
        for accelerators, hours, gains in (
            (4096, 720.0, (1.286, 27.795, 47.858)),
            (16384, 1.0, (-0.615, 2.897, 6.464)),
            (16384, 24.0, (4.440, 51.266, 69.759)),
            (16384, 720.0, (7.440, 71.598, 88.068)),
        ):
            report = compare_mitigation_profiles(fabric, accelerators, hours, reference_date=REF_DATE)
            rows = report["base_rate_sensitivity"]
            self.assertEqual([r["case"] for r in rows], ["low", "default", "high"])
            self.assertEqual([r["base_sdc_events_per_10k_gpu_hours"] for r in rows], [0.0051, 0.08, 0.16])
            for row, expected in zip(rows, gains):
                self.assertAlmostEqual(row["goodput_gain_pp"], expected, places=3)
            self.assertEqual(rows[1]["goodput_gain_pp"], report["goodput_gain_pp"])

        prior = report["priors"]["aegis_detected_sdc_incident_rate"]
        assumption = report["assumptions"]["base_sdc_events_per_10k_gpu_hours"]
        self.assertEqual(prior["evidence_class"], "EXTERNAL")
        self.assertEqual(prior["value"], round(prior["incidents"] / prior["gpu_hours"] * 10_000, 4))
        self.assertEqual(assumption["evidence_class"], "ASSUMPTION")
        self.assertEqual(assumption["range"][0], prior["value"])
        self.assertIn("no published basis", assumption["note"])

    def test_illustrative_gain_if_screening_matches_baseline_burnin(self) -> None:
        for count, gain in ((4096, 2.690), (16384, 12.570)):
            with self.subTest(accelerators=count):
                report = compare_mitigation_profiles(
                    default_coherent_fabric(), count, 720, reference_date=REF_DATE,
                    base_sdc_events_per_10k_gpu_hours=0.0051 / 0.60,
                )
                self.assertEqual(report["goodput_gain_pp"], gain)

    def test_base_rate_sensitivity_uses_scenario_inputs_but_not_the_requested_rate(self) -> None:
        fabric = default_coherent_fabric()
        default = compare_mitigation_profiles(fabric, 4096, 720.0, reference_date=REF_DATE)
        rate_only = compare_mitigation_profiles(
            fabric, 4096, 720.0, reference_date=REF_DATE, base_sdc_events_per_10k_gpu_hours=0.0051
        )
        self.assertEqual(rate_only["base_rate_sensitivity"], default["base_rate_sensitivity"])
        self.assertEqual(rate_only["goodput_gain_pp"], default["base_rate_sensitivity"][0]["goodput_gain_pp"])
        exhausted = compare_mitigation_profiles(
            fabric, 16384, 720.0, reference_date=REF_DATE, straggler_rate_per_10k_gpu_hours=5.0
        )
        self.assertNotEqual(exhausted["base_rate_sensitivity"], default["base_rate_sensitivity"])
        self.assertEqual(exhausted["base_rate_sensitivity"][1]["goodput_gain_pp"], exhausted["goodput_gain_pp"])

    def test_unrepresentable_sensitivity_case_does_not_fail_the_request(self) -> None:
        def gain(rate: float) -> float:
            if rate > 0.08:
                raise ValueError("not representable")
            return 1.0

        rows = _base_rate_sensitivity(gain)
        self.assertEqual([r["goodput_gain_pp"] for r in rows], [1.0, 1.0, None])
        self.assertEqual(rows[2]["unavailable_reason"], "not representable")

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

        for invalid in ("", 0, False, "2026-12-26", datetime.datetime(2026, 12, 26)):
            with self.subTest(reference_date=invalid), self.assertRaisesRegex(ValueError, "reference_date"):
                validate_fabric_profile(base, 4096, reference_date=invalid)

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
        gate = QuarantinePolicyGate(human_approvers=("operator", "agent-a"), fabric_limits={"fab-1": (4096, 3840)})

        # NaN confidence rejected
        with self.assertRaises(ValueError):
            gate.submit(QuarantineProposal("q-nan", "agent-a", "fab-1", 8, 4096, 3840, math.nan, 0.95, "bad"))

        # Small high-confidence drain within 2% allowed under bounded guardrail
        st1, _ = gate.submit(QuarantineProposal("q-ok", "agent-a", "fab-1", 16, 4096, 3840, 0.90, 0.98, "verified"))
        self.assertEqual(st1, "bounded_auto_approved")

        # A gang breach escalates but cannot be approved while it remains infeasible.
        st2, r2 = gate.submit(QuarantineProposal("q-big", "agent-a", "fab-1", 512, 4096, 3840, 0.95, 0.99, "rail fault"))
        self.assertEqual(st2, "escalated_human")
        self.assertIn("min_gang", r2)
        ok_self, _ = gate.approve_escalated("q-big", "agent-a")
        self.assertFalse(ok_self)
        self.assertEqual(gate.approve_escalated("q-big", "operator"), (False, r2))
        self.assertTrue(gate.verify_audit_chain())

    def test_approval_requires_explicit_list_and_one_pending_decision(self) -> None:
        limits = {"f": (100, 10)}
        # Even two approvals would fit the gang limit, so only the state
        # check prevents a second decision here.
        proposal = QuarantineProposal("a", "watcher", "f", 25, 100, 10, .95, .99, "fault")
        implicit = QuarantinePolicyGate(fabric_limits=limits)
        self.assertEqual(implicit.submit(proposal)[0], "escalated_human")
        for name in ("site-reliability-lead", "dimaggi-cto", "operator"):
            self.assertEqual(implicit.approve_escalated("a", name), (False, "approver_not_authorized_human"))
        gate = QuarantinePolicyGate(human_approvers=("operator",), fabric_limits=limits)
        self.assertEqual(gate.submit(proposal)[0], "escalated_human")
        self.assertEqual(gate.approve_escalated("a", "unlisted"), (False, "approver_not_authorized_human"))
        self.assertEqual(gate.approve_escalated("a", "operator"), (True, "approved"))
        self.assertEqual(gate.approve_escalated("a", "operator"), (False, "proposal_not_escalated"))
        self.assertEqual(gate.submit(proposal), ("human_approved", "approved"))
        self.assertEqual(gate.audit_log()[-1]["payload"]["cumulative_approved_accelerators"], 25)

    def test_auto_drains_count_toward_gang_and_respect_confidence_boundary(self) -> None:
        gate = QuarantinePolicyGate(max_auto_drain_fraction=0.2, fabric_limits={"f": (100, 90)})
        q = QuarantineProposal("a", "watcher", "f", 5, 100, 90, 0.85, .99, "fault")
        low = replace(q, proposal_id="low", confidence_low=math.nextafter(0.85, 0.0))
        self.assertEqual(gate.submit(low)[0], "escalated_human")
        self.assertEqual(gate.submit(q)[0], "bounded_auto_approved")
        self.assertEqual(gate.submit(replace(q, proposal_id="b"))[0], "bounded_auto_approved")
        self.assertEqual(gate.audit_log()[-1]["payload"]["cumulative_approved_accelerators"], 10)
        self.assertEqual(gate.submit(replace(q, proposal_id="c")), (
            "escalated_human", "drain_would_breach_min_gang_accelerators"
        ))

    def test_audit_chain_detects_broken_link_or_altered_last_event(self) -> None:
        for field in ("prev_hash", "event_hash"):
            gate = QuarantinePolicyGate(fabric_limits={"f": (100, 90)})
            for name in ("a", "b"):
                gate.submit(QuarantineProposal(name, "watcher", "f", 1, 100, 90, .95, .99, "fault"))
            self.assertTrue(gate.verify_audit_chain())
            gate._audit[-1][field] = "0" * 64
            self.assertFalse(gate.verify_audit_chain())

    def test_cli_demo_exits_zero_with_strict_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["demo"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        json.dumps(parsed, allow_nan=False)
        self.assertTrue(parsed["quarantine_demo"]["audit_chain_valid"])

    def test_additive_drains_capped_and_human_approvals_count_while_pending_does_not(self) -> None:
        # Reproduce 32 x 80 unique proposals against a 4096 fabric (min_gang=3840): only first 80 auto-approved
        gate = QuarantinePolicyGate(
            human_approvers=("approver-a", "approver-b"), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-4k": (4096, 3840)},
        )
        statuses: list[str] = []
        for idx in range(32):
            st, _ = gate.submit(
                QuarantineProposal(f"drain-{idx}", "agent-a", "fab-4k", 80, 4096, 3840, 0.92, 0.99, "sdc")
            )
            statuses.append(st)
        self.assertEqual(statuses[0], "bounded_auto_approved")
        self.assertTrue(all(st == "escalated_human" for st in statuses[1:]))
        self.assertEqual(statuses.count("bounded_auto_approved"), 1)
        log = gate.audit_log()
        self.assertEqual(log[0]["payload"]["prior_approved_accelerators"], 0)
        self.assertEqual(log[0]["payload"]["cumulative_approved_accelerators"], 80)
        self.assertEqual(log[1]["payload"]["prior_approved_accelerators"], 80)
        self.assertEqual(log[1]["payload"]["cumulative_approved_accelerators"], 80)
        self.assertEqual(log[1]["payload"]["candidate_cumulative_accelerators"], 160)
        self.assertTrue(gate.verify_audit_chain())

        # Idempotent replay does not double-count cumulative approved drains
        st_rep, r_rep = gate.submit(
            QuarantineProposal("drain-0", "agent-a", "fab-4k", 80, 4096, 3840, 0.92, 0.99, "sdc")
        )
        self.assertEqual((st_rep, r_rep), ("bounded_auto_approved", "within_bounded_auto_drain_guardrail"))
        self.assertEqual(gate.audit_log()[-1]["payload"]["cumulative_approved_accelerators"], 80)

        # Pending escalation alone does not count against cumulative auto budget
        gate_pending = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-p": (4096, 3840)},
        )
        st_p, _ = gate_pending.submit(
            QuarantineProposal("p-big", "agent-a", "fab-p", 512, 4096, 3840, 0.95, 0.99, "rail")
        )
        self.assertEqual(st_p, "escalated_human")
        st_small, _ = gate_pending.submit(
            QuarantineProposal("p-small", "agent-a", "fab-p", 80, 4096, 3840, 0.95, 0.99, "sdc")
        )
        self.assertEqual(st_small, "bounded_auto_approved")

        # Human approval counts toward per-fabric cumulative cap
        gate_human = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-h": (4096, 3840)},
        )
        st_low, _ = gate_human.submit(
            QuarantineProposal("h-1", "agent-a", "fab-h", 80, 4096, 3840, 0.50, 0.95, "low conf")
        )
        self.assertEqual(st_low, "escalated_human")
        ok_h, reason_h = gate_human.approve_escalated("h-1", "approver-a")
        self.assertEqual((ok_h, reason_h), (True, "approved"))
        self.assertEqual(gate_human.audit_log()[-1]["payload"]["cumulative_approved_accelerators"], 80)
        st_after, reason_after = gate_human.submit(
            QuarantineProposal("h-2", "agent-a", "fab-h", 2, 4096, 3840, 0.95, 0.99, "small follow-up")
        )
        self.assertEqual(st_after, "escalated_human")
        self.assertEqual(reason_after, "exceeds_auto_drain_fraction_or_confidence_floor")
        self.assertTrue(gate_human.verify_audit_chain())

    def test_exact_decimal_fraction_comparison_without_float_rounding(self) -> None:
        gate = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-exact": (10**18, 1)},
        )
        total = 10**18
        # 20_000_000_000_000_001 / 10**18 rounds to 0.02 in IEEE-754 float64 but is strictly > 0.02
        st_over, reason_over = gate.submit(
            QuarantineProposal("exact-over", "agent-a", "fab-exact", 20_000_000_000_000_001, total, 1, 0.95, 0.99, "over")
        )
        self.assertEqual(st_over, "escalated_human")
        self.assertEqual(reason_over, "exceeds_auto_drain_fraction_or_confidence_floor")

        # Exact 0.02 is auto-approved; adding 1 more exceeds exact 0.02 and escalates
        st_eq, _ = gate.submit(
            QuarantineProposal("exact-eq", "agent-a", "fab-exact", 20_000_000_000_000_000, total, 1, 0.95, 0.99, "exact")
        )
        self.assertEqual(st_eq, "bounded_auto_approved")
        st_plus_one, _ = gate.submit(
            QuarantineProposal("exact-plus-1", "agent-a", "fab-exact", 1, total, 1, 0.95, 0.99, "plus one")
        )
        self.assertEqual(st_plus_one, "escalated_human")

        # Value between exact decimal 0.02 and binary float64 representation of 0.02 also escalates
        gate_fine = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-fine": (10**19, 1)},
        )
        st_fine, _ = gate_fine.submit(
            QuarantineProposal("exact-fine", "agent-a", "fab-fine", 200_000_000_000_000_001, 10**19, 1, 0.95, 0.99, "fine")
        )
        self.assertEqual(st_fine, "escalated_human")

        # Decimal policy cap validation
        gate_dec = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=Decimal("0.02"),
            fabric_limits={"fab-dec": (10**18, 1)},
        )
        st_dec, _ = gate_dec.submit(
            QuarantineProposal("dec-over", "agent-a", "fab-dec", 20_000_000_000_000_001, total, 1, 0.95, 0.99, "over")
        )
        self.assertEqual(st_dec, "escalated_human")
        for bad_dec in (Decimal("0"), Decimal("-0.01"), Decimal("1.01"), Decimal("NaN"), Decimal("Infinity")):
            with self.subTest(bad_dec=bad_dec):
                with self.assertRaises(ValueError):
                    QuarantinePolicyGate(human_approvers=("approver-a",), max_auto_drain_fraction=bad_dec)

    def test_fabric_metadata_binding_and_independent_fabrics(self) -> None:
        gate = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-a": (4096, 3840), "fab-b": (2048, 1920)},
        )
        st_a1, _ = gate.submit(
            QuarantineProposal("a-1", "agent-a", "fab-a", 80, 4096, 3840, 0.95, 0.99, "sdc")
        )
        self.assertEqual(st_a1, "bounded_auto_approved")

        # Conflicting total_fabric_accelerators or min_gang_accelerators for bound fabric fails closed
        for pid, total, min_gang in (("a-bad-total", 8192, 3840), ("a-bad-gang", 4096, 3800)):
            with self.subTest(pid=pid, total=total, min_gang=min_gang):
                with self.assertRaises(ValueError):
                    gate.submit(QuarantineProposal(pid, "agent-a", "fab-a", 16, total, min_gang, 0.95, 0.99, "conflict"))
                self.assertEqual(gate.audit_log()[-1]["event"], "refused_conflicting_fabric_metadata")

        # Exhausted cap on fab-a does not affect independent fab-b
        st_a2, _ = gate.submit(QuarantineProposal("a-2", "agent-a", "fab-a", 80, 4096, 3840, 0.95, 0.99, "sdc"))
        self.assertEqual(st_a2, "escalated_human")
        st_b1, _ = gate.submit(QuarantineProposal("b-1", "agent-a", "fab-b", 40, 2048, 1920, 0.95, 0.99, "sdc"))
        self.assertEqual(st_b1, "bounded_auto_approved")
        st_b2, _ = gate.submit(QuarantineProposal("b-2", "agent-a", "fab-b", 10, 2048, 1920, 0.95, 0.99, "sdc"))
        self.assertEqual(st_b2, "escalated_human")
        self.assertTrue(gate.verify_audit_chain())

    def test_stale_human_approval_no_overbooking_and_immutable_proposer_check(self) -> None:
        gate = QuarantinePolicyGate(
            human_approvers=("approver-a", "approver-b"), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-ov": (4096, 1000), "fab-immut": (4096, 3840)},
        )
        first = QuarantineProposal("ov-1", "agent-a", "fab-ov", 3000, 4096, 1000, 0.95, 0.99, "rail-1")
        second = replace(first, proposal_id="ov-2", suspect_accelerators=2000)
        st1, r1 = gate.submit(first)
        st2, r2 = gate.submit(second)
        self.assertEqual(st1, "escalated_human")
        self.assertEqual(r1, "exceeds_auto_drain_fraction_or_confidence_floor")
        self.assertEqual(st2, "escalated_human")
        self.assertEqual(r2, r1)

        # First human approval succeeds; stale second human approval exceeding physical total is refused
        self.assertEqual(gate.approve_escalated("ov-1", "approver-a"), (True, "approved"))
        self.assertEqual(
            gate.approve_escalated("ov-2", "approver-a"),
            (False, "cumulative_drain_exceeds_total_fabric_accelerators"),
        )
        self.assertEqual(gate.audit_log()[-1]["event"], "approve_refused_exceeds_total")
        self.assertEqual(gate._statuses["ov-2"], "escalated_human")

        # A fresh impossible request is rejected without recording negative capacity.
        with self.assertRaisesRegex(ValueError, "remaining fabric capacity"):
            gate.submit(replace(second, proposal_id="impossible"))
        self.assertEqual(gate.audit_log()[-1]["payload"]["remaining_capacity_accelerators"], 1096)

        # Exactly the minimum may remain after human approval.
        st3, _ = gate.submit(replace(first, proposal_id="ov-3", suspect_accelerators=96))
        self.assertEqual(st3, "escalated_human")
        self.assertEqual(gate.approve_escalated("ov-3", "approver-a"), (True, "approved"))
        self.assertEqual(gate.audit_log()[-1]["payload"]["cumulative_approved_accelerators"], 3096)

        # Immutable proposer check uses canonical payload, not mutable external proposal reference
        prop = QuarantineProposal("immut-1", "approver-a", "fab-immut", 128, 4096, 3840, 0.95, 0.99, "fault")
        st_im, _ = gate.submit(prop)
        self.assertEqual(st_im, "escalated_human")
        object.__setattr__(prop, "proposing_agent", "spoofed-agent")
        self.assertEqual(gate.approve_escalated("immut-1", "approver-a"), (False, "approver_not_authorized_human"))
        self.assertEqual(gate.approve_escalated("immut-1", "approver-b"), (True, "approved"))
        self.assertTrue(gate.verify_audit_chain())

    def test_quarantine_gate_concurrency_submit_and_approve(self) -> None:
        gate = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-conc": (4096, 3840)},
        )
        n_threads = 32
        barrier = threading.Barrier(n_threads, timeout=5.0)
        results: list[tuple[str, str]] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        def submit_worker(idx: int) -> None:
            try:
                prop = QuarantineProposal(
                    f"conc-sub-{idx}", "agent-a", "fab-conc", 80, 4096, 3840, 0.92, 0.99, "concurrent sdc"
                )
                barrier.wait()
                res = gate.submit(prop)
                with res_lock:
                    results.append(res)
            except BaseException as exc:
                with res_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=submit_worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())

        self.assertEqual(errors, [])
        self.assertEqual(len(results), n_threads)
        self.assertEqual(sum(1 for st, _ in results if st == "bounded_auto_approved"), 1)
        self.assertEqual(sum(1 for st, _ in results if st == "escalated_human"), n_threads - 1)
        self.assertTrue(gate.verify_audit_chain())

        gate_ap = QuarantinePolicyGate(
            human_approvers=("approver-a",), max_auto_drain_fraction=0.02,
            fabric_limits={"fab-ap": (100, 90)},
        )
        n_approvals = 8
        for i in range(n_approvals):
            st, _ = gate_ap.submit(
                QuarantineProposal(f"conc-ap-{i}", "agent-a", "fab-ap", 8, 100, 90, 0.95, 0.99, "rail fault")
            )
            self.assertEqual(st, "escalated_human")

        ap_barrier = threading.Barrier(n_approvals, timeout=5.0)
        ap_results: list[tuple[bool, str]] = []
        ap_errors: list[BaseException] = []
        ap_lock = threading.Lock()

        def approve_worker(idx: int) -> None:
            try:
                ap_barrier.wait()
                res = gate_ap.approve_escalated(f"conc-ap-{idx}", "approver-a")
                with ap_lock:
                    ap_results.append(res)
            except BaseException as exc:
                with ap_lock:
                    ap_errors.append(exc)

        ap_threads = [threading.Thread(target=approve_worker, args=(i,)) for i in range(n_approvals)]
        for t in ap_threads:
            t.start()
        for t in ap_threads:
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())

        self.assertEqual(ap_errors, [])
        self.assertEqual(len(ap_results), n_approvals)
        self.assertEqual(sum(1 for ok, _ in ap_results if ok), 1)
        self.assertEqual(
            sum(1 for ok, r in ap_results if not ok and r == "drain_would_breach_min_gang_accelerators"),
            n_approvals - 1,
        )
        self.assertTrue(gate_ap.verify_audit_chain())
        approved_events = [r for r in gate_ap.audit_log() if r["event"] == "human_approved"]
        self.assertEqual(max(r["payload"]["cumulative_approved_accelerators"] for r in approved_events), 8)

    def test_reproducibility_scenario_rates_in_to_dict_and_override_rates(self) -> None:
        fabric = default_coherent_fabric()

        default_res = simulate_sdc_straggler_campaign(fabric, 4096, 720.0, reference_date=REF_DATE).to_dict()
        json.dumps(default_res, allow_nan=False)
        d_inputs = default_res["scenario_inputs"]
        self.assertEqual(d_inputs["base_sdc_events_per_10k_gpu_hours"]["value"], 0.08)
        self.assertEqual(d_inputs["base_sdc_events_per_10k_gpu_hours"]["units"], "events_per_10k_gpu_hours")
        self.assertEqual(d_inputs["base_sdc_events_per_10k_gpu_hours"]["evidence_class"], "ASSUMPTION")
        self.assertEqual(d_inputs["base_sdc_events_per_10k_gpu_hours"]["source"], "default")
        self.assertEqual(d_inputs["straggler_rate_per_10k_gpu_hours"]["value"], 0.35)
        self.assertEqual(d_inputs["straggler_rate_per_10k_gpu_hours"]["units"], "events_per_10k_gpu_hours")
        self.assertEqual(d_inputs["straggler_rate_per_10k_gpu_hours"]["evidence_class"], "ASSUMPTION")
        self.assertEqual(d_inputs["straggler_rate_per_10k_gpu_hours"]["source"], "default")
        self.assertEqual(d_inputs["hourly_cost_per_accelerator_usd"]["value"], 2.8)
        self.assertEqual(d_inputs["hourly_cost_per_accelerator_usd"]["units"], "usd_per_accelerator_hour")
        self.assertEqual(d_inputs["hourly_cost_per_accelerator_usd"]["evidence_class"], "ASSUMPTION")
        self.assertEqual(d_inputs["hourly_cost_per_accelerator_usd"]["source"], "default")

        override_res = simulate_sdc_straggler_campaign(
            fabric,
            4096,
            720.0,
            base_sdc_events_per_10k_gpu_hours=0.25,
            straggler_rate_per_10k_gpu_hours=0.9,
            hourly_cost_per_accelerator_usd=4.5,
            reference_date=REF_DATE,
        ).to_dict()
        json.dumps(override_res, allow_nan=False)
        o_inputs = override_res["scenario_inputs"]
        self.assertEqual(o_inputs["base_sdc_events_per_10k_gpu_hours"]["value"], 0.25)
        self.assertEqual(o_inputs["base_sdc_events_per_10k_gpu_hours"]["source"], "caller-supplied scenario")
        self.assertEqual(o_inputs["base_sdc_events_per_10k_gpu_hours"]["evidence_class"], "ASSUMPTION")
        self.assertEqual(o_inputs["straggler_rate_per_10k_gpu_hours"]["value"], 0.9)
        self.assertEqual(o_inputs["straggler_rate_per_10k_gpu_hours"]["source"], "caller-supplied scenario")
        self.assertEqual(o_inputs["hourly_cost_per_accelerator_usd"]["value"], 4.5)
        self.assertEqual(o_inputs["hourly_cost_per_accelerator_usd"]["source"], "caller-supplied scenario")
        self.assertGreater(override_res["expected_sdc_events"], default_res["expected_sdc_events"])
        self.assertGreater(override_res["straggler_collective_tax_hours"], default_res["straggler_collective_tax_hours"])
        self.assertGreater(
            override_res["cost_per_useful_accelerator_hour"],
            default_res["cost_per_useful_accelerator_hour"],
        )

        # Explicit caller override matching default numeric value is still recorded as caller-supplied
        explicit_default = simulate_sdc_straggler_campaign(
            fabric, 4096, 720.0, base_sdc_events_per_10k_gpu_hours=0.08, reference_date=REF_DATE
        ).to_dict()
        self.assertEqual(
            explicit_default["scenario_inputs"]["base_sdc_events_per_10k_gpu_hours"]["source"],
            "caller-supplied scenario",
        )
        self.assertEqual(
            explicit_default["scenario_inputs"]["straggler_rate_per_10k_gpu_hours"]["source"],
            "default",
        )

        # Comparison propagates validated override scenario rates and remains strict JSON
        cmp_override = compare_mitigation_profiles(
            fabric,
            4096,
            720.0,
            reference_date=REF_DATE,
            base_sdc_events_per_10k_gpu_hours=0.16,
            straggler_rate_per_10k_gpu_hours=0.5,
            hourly_cost_per_accelerator_usd=3.5,
        )
        json.dumps(cmp_override, allow_nan=False)
        for arm in ("baseline", "hardened"):
            arm_in = cmp_override[arm]["scenario_inputs"]
            self.assertEqual(arm_in["base_sdc_events_per_10k_gpu_hours"]["value"], 0.16)
            self.assertEqual(arm_in["straggler_rate_per_10k_gpu_hours"]["value"], 0.5)
            self.assertEqual(arm_in["hourly_cost_per_accelerator_usd"]["value"], 3.5)
            self.assertEqual(arm_in["base_sdc_events_per_10k_gpu_hours"]["evidence_class"], "ASSUMPTION")
            self.assertEqual(arm_in["base_sdc_events_per_10k_gpu_hours"]["source"], "caller-supplied scenario")


if __name__ == "__main__":
    unittest.main()
