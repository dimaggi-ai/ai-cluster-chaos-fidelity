"""Silent Data Corruption (SDC), Burn-In Escape & Collective Straggler Chaos Engine.

Models how hardware-level silent numerical corruptions and intermittent collective stragglers
degrade coherent-cluster goodput during large-scale distributed training, and evaluates
screening, online sensing, localized step-recomputation, and policy-gated node quarantine.

All fleet simulations are explicitly labelled `SIMULATED`; literature constants carry dated
`EXTERNAL` provenance; tuning parameters carry explicit `ASSUMPTION` labels and ranges.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# Dated public empirical priors (EXTERNAL) — never modified silently by callers
PUBLISHED_SDC_PRIORS: Dict[str, Dict[str, Any]] = {
    "aegis_online_sensing_overhead": {
        "value": 0.0086,
        "evidence_class": "EXTERNAL",
        "source": "AEGIS: Safeguarding LLM Training at Scale (USENIX OSDI 2026, 35M GPU-hours)",
        "as_of": "2026-06-01",
        "note": "Two-stage cSensor-cVerifier online SDC detection overhead.",
    },
    "sdchunter_synthetic_burnin_escape_floor": {
        "value": 0.60,
        "evidence_class": "EXTERNAL",
        "source": "SDCHUNTER: Characterizing and Diagnosing SDC-Defective GPUs (USENIX OSDI 2026)",
        "as_of": "2026-06-01",
        "note": "Lower bound (>60%) of SDC-defective devices missed by synthetic microbenchmark burn-in.",
    },
    "nan_inf_sdc_outcome_share": {
        "value": 0.0101,
        "evidence_class": "EXTERNAL",
        "source": "The Anatomy of Silent Data Corruption: GPU Error Pattern Study (May 2026, 3M simulator hours)",
        "as_of": "2026-05-01",
        "note": "Share of SDC outcomes manifesting as NaN/Inf; ~99% evade NaN-only watchdogs.",
    },
}

# Explicit modelling assumptions with sensitivity ranges (ASSUMPTION)
MODEL_ASSUMPTIONS: Dict[str, Dict[str, Any]] = {
    "workload_replay_escape_rate": {
        "value": 0.12,
        "range": [0.05, 0.25],
        "evidence_class": "ASSUMPTION",
        "note": "Residual defective-device escape rate after real-workload replay burn-in.",
    },
    "online_csensor_detection_recall": {
        "value": 0.92,
        "range": [0.80, 0.97],
        "evidence_class": "ASSUMPTION",
        "note": "Share of active SDC events caught online by two-stage sensing before divergence.",
    },
    "localized_recompute_hours_per_event": {
        "value": 0.05,
        "range": [0.02, 0.15],
        "evidence_class": "ASSUMPTION",
        "note": "Cluster wall-hours lost for localized step recomputation on verified SDC.",
    },
    "global_checkpoint_rollback_hours_per_event": {
        "value": 1.25,
        "range": [0.50, 4.00],
        "evidence_class": "ASSUMPTION",
        "note": "Cluster wall-hours lost for full checkpoint rollback + restart on unlocalized SDC.",
    },
    "undetected_sdc_poisoned_hours": {
        "value": 18.0,
        "range": [6.0, 48.0],
        "evidence_class": "ASSUMPTION",
        "note": "Training hours wasted before an undetected silent corruption is discovered via eval/loss divergence.",
    },
}

_ISO_DATE_LEN = 10


def _check_finite_positive(name: str, value: Any, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
    else:
        if value <= 0:
            raise ValueError(f"{name} must be > 0, got {value!r}")
    return float(value)


def _check_iso_date(label: str, as_of: str, reference_date: Optional[datetime.date] = None) -> None:
    if not isinstance(as_of, str) or len(as_of) != _ISO_DATE_LEN:
        raise ValueError(f"{label}.as_of must be YYYY-MM-DD, got {as_of!r}")
    try:
        parsed = datetime.date.fromisoformat(as_of)
    except ValueError as exc:
        raise ValueError(f"{label}.as_of is not a valid ISO calendar date: {as_of!r}") from exc
    ref = reference_date or datetime.date.today()
    if parsed > ref:
        raise ValueError(f"{label}.as_of ({as_of}) cannot be dated in the future relative to {ref.isoformat()}")


@dataclass(frozen=True)
class DatedValue:
    """Numeric parameter with mandatory dated source provenance."""

    value: float
    source: str
    as_of: str
    evidence_class: str = "EXTERNAL"


@dataclass(frozen=True)
class FabricProfile:
    """Coherent-cluster fabric profile (fabric-qualification/v1 compatible)."""

    fabric_id: str
    single_coherent_site: bool
    scale_up_domain_size: DatedValue
    scale_up_bw_gbps_unidirectional: DatedValue
    scale_out_bw_gbps: DatedValue
    scale_out_oversubscription: DatedValue
    max_accelerators_per_fabric: DatedValue
    storage_checkpoint_gbps: Optional[DatedValue]
    failure_domains: Tuple[str, ...]
    storage_checkpoint_note: Optional[str] = None


def validate_fabric_profile(
    profile: FabricProfile,
    requested_accelerators: int,
    require_checkpoint_storage: bool = True,
    reference_date: Optional[datetime.date] = None,
) -> None:
    """Fail-closed coherent-cluster fabric gate. Refuses raw-accelerator pooling across sites."""
    if not profile.fabric_id or not isinstance(profile.fabric_id, str):
        raise ValueError("fabric_id must be a non-empty string")
    if profile.single_coherent_site is not True:
        raise ValueError("Refused: multi-site inventory cannot be qualified as one coherent fabric")
    if not profile.failure_domains or any(not str(d).strip() for d in profile.failure_domains):
        raise ValueError("Refused: failure_domains must be non-empty")

    for label, dv in (
        ("scale_up_domain_size", profile.scale_up_domain_size),
        ("scale_up_bw_gbps_unidirectional", profile.scale_up_bw_gbps_unidirectional),
        ("scale_out_bw_gbps", profile.scale_out_bw_gbps),
        ("scale_out_oversubscription", profile.scale_out_oversubscription),
        ("max_accelerators_per_fabric", profile.max_accelerators_per_fabric),
    ):
        if not isinstance(dv, DatedValue):
            raise ValueError(f"Refused: {label} must be a DatedValue with provenance")
        if not dv.source or not dv.source.strip():
            raise ValueError(f"Refused: {label} is missing source provenance")
        _check_iso_date(label, dv.as_of, reference_date=reference_date)
        _check_finite_positive(label, dv.value)

    if profile.scale_out_oversubscription.value < 1.0:
        raise ValueError("scale_out_oversubscription must be >= 1.0")

    if profile.storage_checkpoint_gbps is None:
        if not profile.storage_checkpoint_note or not profile.storage_checkpoint_note.strip():
            raise ValueError("Refused: null storage_checkpoint_gbps requires an explanatory note")
        if require_checkpoint_storage:
            raise ValueError("Refused: checkpoint-sensitive training requires non-null storage_checkpoint_gbps")
    else:
        if not profile.storage_checkpoint_gbps.source.strip():
            raise ValueError("Refused: storage_checkpoint_gbps missing source provenance")
        _check_iso_date("storage_checkpoint_gbps", profile.storage_checkpoint_gbps.as_of, reference_date=reference_date)
        _check_finite_positive("storage_checkpoint_gbps", profile.storage_checkpoint_gbps.value)

    if isinstance(requested_accelerators, bool) or not isinstance(requested_accelerators, int) or requested_accelerators <= 0:
        raise ValueError(f"requested_accelerators must be a positive integer, got {requested_accelerators!r}")
    if requested_accelerators > int(profile.max_accelerators_per_fabric.value):
        raise ValueError(
            f"Refused: requested {requested_accelerators} accelerators exceeds single-fabric ceiling "
            f"{int(profile.max_accelerators_per_fabric.value)} for {profile.fabric_id}"
        )


@dataclass(frozen=True)
class SdcChaosResult:
    """Output of one coherent-cluster SDC & collective straggler chaos simulation."""

    fabric_id: str
    accelerators: int
    run_hours: float
    screening_mode: str
    detection_mode: str
    recovery_mode: str
    raw_accelerator_hours: float
    useful_accelerator_hours: float
    effective_goodput_ratio: float
    sensing_overhead_hours: float
    recovery_rollback_hours: float
    undetected_poisoned_hours: float
    straggler_collective_tax_hours: float
    expected_sdc_events: float
    detected_sdc_events: float
    undetected_sdc_events: float
    cost_per_useful_accelerator_hour: float
    evidence_class: str = "SIMULATED"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": "sdc-straggler-chaos/v1",
            "evidence_class": self.evidence_class,
            "fabric_id": self.fabric_id,
            "accelerators": self.accelerators,
            "run_hours": self.run_hours,
            "screening_mode": self.screening_mode,
            "detection_mode": self.detection_mode,
            "recovery_mode": self.recovery_mode,
            "raw_accelerator_hours": round(self.raw_accelerator_hours, 2),
            "useful_accelerator_hours": round(self.useful_accelerator_hours, 2),
            "effective_goodput_ratio": round(self.effective_goodput_ratio, 6),
            "sensing_overhead_hours": round(self.sensing_overhead_hours, 2),
            "recovery_rollback_hours": round(self.recovery_rollback_hours, 2),
            "undetected_poisoned_hours": round(self.undetected_poisoned_hours, 2),
            "straggler_collective_tax_hours": round(self.straggler_collective_tax_hours, 2),
            "expected_sdc_events": round(self.expected_sdc_events, 4),
            "detected_sdc_events": round(self.detected_sdc_events, 4),
            "undetected_sdc_events": round(self.undetected_sdc_events, 4),
            "cost_per_useful_accelerator_hour": round(self.cost_per_useful_accelerator_hour, 4),
        }


def simulate_sdc_straggler_campaign(
    profile: FabricProfile,
    accelerators: int,
    run_hours: float,
    base_sdc_events_per_10k_gpu_hours: float = 0.08,
    straggler_rate_per_10k_gpu_hours: float = 0.35,
    hourly_cost_per_accelerator_usd: float = 2.80,
    screening_mode: str = "workload_replay",  # none | synthetic_burnin | workload_replay
    detection_mode: str = "online_csensor_cverifier",  # nan_only | online_csensor_cverifier
    recovery_mode: str = "localized_step_recompute",  # global_checkpoint | localized_step_recompute
    reference_date: Optional[datetime.date] = None,
) -> SdcChaosResult:
    """Simulate coherent-cluster goodput under SDC, burn-in escapes, and collective stragglers."""
    validate_fabric_profile(profile, accelerators, require_checkpoint_storage=True, reference_date=reference_date)
    run_h = _check_finite_positive("run_hours", run_hours)
    sdc_rate = _check_finite_positive("base_sdc_events_per_10k_gpu_hours", base_sdc_events_per_10k_gpu_hours, allow_zero=True)
    strag_rate = _check_finite_positive("straggler_rate_per_10k_gpu_hours", straggler_rate_per_10k_gpu_hours, allow_zero=True)
    unit_cost = _check_finite_positive("hourly_cost_per_accelerator_usd", hourly_cost_per_accelerator_usd)

    if screening_mode == "none":
        escape_multiplier = 1.0
    elif screening_mode == "synthetic_burnin":
        escape_multiplier = PUBLISHED_SDC_PRIORS["sdchunter_synthetic_burnin_escape_floor"]["value"]
    elif screening_mode == "workload_replay":
        escape_multiplier = MODEL_ASSUMPTIONS["workload_replay_escape_rate"]["value"]
    else:
        raise ValueError(f"Unsupported screening_mode: {screening_mode!r}")

    if detection_mode == "nan_only":
        detection_recall = PUBLISHED_SDC_PRIORS["nan_inf_sdc_outcome_share"]["value"]
        sensing_overhead_frac = 0.0
    elif detection_mode == "online_csensor_cverifier":
        detection_recall = MODEL_ASSUMPTIONS["online_csensor_detection_recall"]["value"]
        sensing_overhead_frac = PUBLISHED_SDC_PRIORS["aegis_online_sensing_overhead"]["value"]
    else:
        raise ValueError(f"Unsupported detection_mode: {detection_mode!r}")

    if recovery_mode == "global_checkpoint":
        # Scales inversely with checkpoint storage bandwidth (400 GB/s baseline -> 3200 Gbps)
        ckpt_gbps = profile.storage_checkpoint_gbps.value if profile.storage_checkpoint_gbps else 3200.0
        bw_factor = max(0.5, min(4.0, 3200.0 / ckpt_gbps))
        rollback_wall_h = MODEL_ASSUMPTIONS["global_checkpoint_rollback_hours_per_event"]["value"] * bw_factor
    elif recovery_mode == "localized_step_recompute":
        rollback_wall_h = MODEL_ASSUMPTIONS["localized_recompute_hours_per_event"]["value"]
    else:
        raise ValueError(f"Unsupported recovery_mode: {recovery_mode!r}")

    raw_acc_h = float(accelerators) * run_h
    expected_sdc = (raw_acc_h / 10_000.0) * sdc_rate * escape_multiplier
    detected_sdc = expected_sdc * detection_recall
    undetected_sdc = expected_sdc * (1.0 - detection_recall)

    sensing_overhead_h = raw_acc_h * sensing_overhead_frac
    recovery_rollback_h = detected_sdc * rollback_wall_h * float(accelerators)
    poisoned_wall_h = MODEL_ASSUMPTIONS["undetected_sdc_poisoned_hours"]["value"]
    undetected_poisoned_h = min(raw_acc_h, undetected_sdc * poisoned_wall_h * float(accelerators))

    # Collective straggler tail amplification driven by scale-out oversubscription & bandwidth
    oversub = profile.scale_out_oversubscription.value
    so_bw = profile.scale_out_bw_gbps.value
    # Higher oversubscription & lower scale-out BW amplify synchronous barrier stalls
    fabric_amp = oversub * max(0.5, 400.0 / so_bw)
    # Multi-domain penalty when job spans multiple scale-up domains
    domains_spanned = max(1.0, math.ceil(accelerators / profile.scale_up_domain_size.value))
    domain_coupling = 1.0 + 0.08 * math.log2(domains_spanned)
    expected_straggler_events = (raw_acc_h / 10_000.0) * strag_rate
    # Each straggler episode stalls the synchronous collective for ~0.04 wall-hours * fabric_amp * domain_coupling
    straggler_tax_h = expected_straggler_events * 0.04 * fabric_amp * domain_coupling * float(accelerators)

    total_loss_h = min(raw_acc_h, sensing_overhead_h + recovery_rollback_h + undetected_poisoned_h + straggler_tax_h)
    useful_acc_h = max(0.0, raw_acc_h - total_loss_h)
    goodput = useful_acc_h / raw_acc_h if raw_acc_h > 0 else 0.0
    total_cost = raw_acc_h * unit_cost
    cost_per_useful = (total_cost / useful_acc_h) if useful_acc_h > 0 else math.inf

    return SdcChaosResult(
        fabric_id=profile.fabric_id,
        accelerators=accelerators,
        run_hours=run_h,
        screening_mode=screening_mode,
        detection_mode=detection_mode,
        recovery_mode=recovery_mode,
        raw_accelerator_hours=raw_acc_h,
        useful_accelerator_hours=useful_acc_h,
        effective_goodput_ratio=goodput,
        sensing_overhead_hours=sensing_overhead_h,
        recovery_rollback_hours=recovery_rollback_h,
        undetected_poisoned_hours=undetected_poisoned_h,
        straggler_collective_tax_hours=straggler_tax_h,
        expected_sdc_events=expected_sdc,
        detected_sdc_events=detected_sdc,
        undetected_sdc_events=undetected_sdc,
        cost_per_useful_accelerator_hour=cost_per_useful,
    )


def compare_mitigation_profiles(
    profile: FabricProfile,
    accelerators: int,
    run_hours: float,
    reference_date: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Compare naive synthetic burn-in + NaN-only baseline against replay + online cSensor + localized recompute."""
    baseline = simulate_sdc_straggler_campaign(
        profile=profile,
        accelerators=accelerators,
        run_hours=run_hours,
        screening_mode="synthetic_burnin",
        detection_mode="nan_only",
        recovery_mode="global_checkpoint",
        reference_date=reference_date,
    )
    hardened = simulate_sdc_straggler_campaign(
        profile=profile,
        accelerators=accelerators,
        run_hours=run_hours,
        screening_mode="workload_replay",
        detection_mode="online_csensor_cverifier",
        recovery_mode="localized_step_recompute",
        reference_date=reference_date,
    )
    return {
        "schema_version": "sdc-mitigation-comparison/v1",
        "evidence_class": "SIMULATED",
        "baseline": baseline.to_dict(),
        "hardened": hardened.to_dict(),
        "recovered_useful_accelerator_hours": round(hardened.useful_accelerator_hours - baseline.useful_accelerator_hours, 2),
        "goodput_gain_pp": round((hardened.effective_goodput_ratio - baseline.effective_goodput_ratio) * 100.0, 3),
        "priors": PUBLISHED_SDC_PRIORS,
        "assumptions": MODEL_ASSUMPTIONS,
    }


@dataclass(frozen=True)
class QuarantineProposal:
    """Immutable agent proposal to drain/quarantine suspect nodes from a coherent fabric."""

    proposal_id: str
    proposing_agent: str
    fabric_id: str
    suspect_accelerators: int
    total_fabric_accelerators: int
    min_gang_accelerators: int
    confidence_low: float
    confidence_high: float
    reason: str


class QuarantinePolicyGate:
    """Fail-closed Tool Guard gate for autonomous vs human-escalated node quarantine."""

    def __init__(
        self,
        human_approvers: Iterable[str] = ("dimaggi-cto", "site-reliability-lead"),
        max_auto_drain_fraction: float = 0.02,
    ) -> None:
        self._human_approvers = frozenset(h.strip() for h in human_approvers if h and h.strip())
        self._max_auto_drain_fraction = _check_finite_positive("max_auto_drain_fraction", max_auto_drain_fraction)
        self._proposals: Dict[str, QuarantineProposal] = {}
        self._statuses: Dict[str, str] = {}
        self._audit: List[Dict[str, Any]] = []
        self._prev_hash = "0" * 64

    def _append_audit(self, event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = {"seq": len(self._audit) + 1, "event": event, "payload": payload}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256((self._prev_hash + canonical).encode("utf-8")).hexdigest()
        rec = {**body, "prev_hash": self._prev_hash, "event_hash": digest}
        self._prev_hash = digest
        self._audit.append(rec)
        return rec

    def submit(self, proposal: QuarantineProposal) -> Tuple[str, str]:
        """Evaluate quarantine proposal fail-closed. Returns `(status, reason)`."""
        for name, val in (
            ("confidence_low", proposal.confidence_low),
            ("confidence_high", proposal.confidence_high),
        ):
            _check_finite_positive(name, val, allow_zero=True)
        if proposal.confidence_low > proposal.confidence_high or proposal.confidence_high > 1.0:
            self._append_audit("refused_invalid_bounds", {"proposal_id": proposal.proposal_id})
            return ("refused", "invalid_confidence_bounds")
        if (
            isinstance(proposal.suspect_accelerators, bool)
            or proposal.suspect_accelerators <= 0
            or proposal.total_fabric_accelerators <= 0
            or proposal.suspect_accelerators > proposal.total_fabric_accelerators
        ):
            self._append_audit("refused_invalid_counts", {"proposal_id": proposal.proposal_id})
            return ("refused", "invalid_accelerator_counts")

        remaining = proposal.total_fabric_accelerators - proposal.suspect_accelerators
        if remaining < proposal.min_gang_accelerators:
            self._proposals[proposal.proposal_id] = proposal
            self._statuses[proposal.proposal_id] = "escalated_human"
            self._append_audit("escalated_below_min_gang", {"proposal_id": proposal.proposal_id, "remaining": remaining})
            return ("escalated_human", "drain_would_breach_min_gang_accelerators")

        drain_frac = proposal.suspect_accelerators / float(proposal.total_fabric_accelerators)
        self._proposals[proposal.proposal_id] = proposal
        if drain_frac <= self._max_auto_drain_fraction and proposal.confidence_low >= 0.85:
            self._statuses[proposal.proposal_id] = "bounded_auto_approved"
            self._append_audit("bounded_auto_approved", {"proposal_id": proposal.proposal_id, "drain_frac": round(drain_frac, 4)})
            return ("bounded_auto_approved", "within_bounded_auto_drain_guardrail")

        self._statuses[proposal.proposal_id] = "escalated_human"
        self._append_audit("escalated_blast_radius", {"proposal_id": proposal.proposal_id, "drain_frac": round(drain_frac, 4)})
        return ("escalated_human", "exceeds_auto_drain_fraction_or_confidence_floor")

    def approve_escalated(self, proposal_id: str, approver: str) -> Tuple[bool, str]:
        """Approve an escalated quarantine proposal; refuses self-approval and non-human actors."""
        if proposal_id not in self._proposals:
            self._append_audit("approve_refused_unknown", {"proposal_id": proposal_id, "approver": approver})
            return (False, "unknown_proposal")
        prop = self._proposals[proposal_id]
        if self._statuses.get(proposal_id) != "escalated_human":
            self._append_audit("approve_refused_state", {"proposal_id": proposal_id, "status": self._statuses.get(proposal_id)})
            return (False, "proposal_not_escalated")
        if approver == prop.proposing_agent or approver not in self._human_approvers:
            self._append_audit("approve_refused_actor", {"proposal_id": proposal_id, "approver": approver})
            return (False, "approver_not_authorized_human")
        self._statuses[proposal_id] = "human_approved"
        self._append_audit("human_approved", {"proposal_id": proposal_id, "approver": approver})
        return (True, "approved")

    def verify_audit_chain(self) -> bool:
        prev = "0" * 64
        for rec in self._audit:
            if rec.get("prev_hash") != prev:
                return False
            body = {k: v for k, v in rec.items() if k not in ("prev_hash", "event_hash")}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
            if rec.get("event_hash") != hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest():
                return False
            prev = rec["event_hash"]
        return True
