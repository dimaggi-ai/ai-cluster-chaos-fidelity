"""Silent Data Corruption (SDC), Burn-In Escape & Collective Straggler Chaos Engine.

Models how hardware-level silent numerical corruptions and intermittent collective stragglers
degrade coherent-cluster goodput during large-scale distributed training, and evaluates
screening, online sensing, localized step-recomputation, and policy-gated node quarantine.

All fleet simulations are explicitly labelled `SIMULATED`; literature constants carry dated
`EXTERNAL` provenance; tuning and cross-population transfer parameters carry explicit
`ASSUMPTION` labels and ranges.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import math
import re
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union

ALLOWED_EVIDENCE_CLASSES = frozenset({"EXTERNAL", "ASSUMPTION", "SIMULATED", "EMULATED-MEASURED"})

DEFAULT_MIN_SCALE_UP_BW_GBPS_UNIDIRECTIONAL = 1600.0
DEFAULT_MIN_SCALE_OUT_BW_GBPS = 100.0
DEFAULT_MIN_AUTO_CONFIDENCE_LOW = 0.85
DEFAULT_BASE_SDC_EVENTS_PER_10K_GPU_HOURS = 0.08
DEFAULT_STRAGGLER_RATE_PER_10K_GPU_HOURS = 0.35
DEFAULT_HOURLY_COST_PER_ACCELERATOR_USD = 2.80

_UNSET: Any = object()

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Internal canonical empirical priors (EXTERNAL) — never returned directly without deepcopy
_PUBLISHED_SDC_PRIORS: Dict[str, Dict[str, Any]] = {
    "aegis_online_sensing_overhead": {
        "value": 0.0086,
        "evidence_class": "EXTERNAL",
        "source": "Safeguarding LLM Training at Scale: Online SDC Detection and Insights from 35 Million GPU Hours (AEGIS, USENIX OSDI 2026)",
        "source_url": "https://www.usenix.org/conference/osdi26/presentation/lei",
        "source_revision": "USENIX OSDI 2026 presentation listing",
        "as_of": "2026-06-01",
        "measured_population": "Observed runtime overhead fraction of two-stage cSensor-cVerifier online SDC detection.",
        "note": "Directly supports modeled online sensing runtime overhead.",
    },
    "aegis_detected_sdc_incident_rate": {
        "value": 0.0051,
        "units": "events_per_10k_gpu_hours",
        "incidents": 18,
        "gpu_hours": 35_000_000,
        "evidence_class": "EXTERNAL",
        "source": "Safeguarding LLM Training at Scale: Online SDC Detection and Insights from 35 Million GPU Hours (AEGIS, USENIX OSDI 2026)",
        "source_url": "https://www.usenix.org/conference/osdi26/presentation/lei",
        "source_revision": "USENIX OSDI 2026 presentation listing",
        "as_of": "2026-06-01",
        "measured_population": "SDC incidents detected in one production deployment: 18 in 35 million GPU-hours, rounded to 0.0051 per 10,000.",
        "note": "Detected incidents only, so a lower bound for that fleet. Transfer to another fleet, or to a rate before burn-in, is an ASSUMPTION.",
    },
    "sdchunter_synthetic_burnin_escape_floor": {
        "value": 0.60,
        "evidence_class": "EXTERNAL",
        "source": "SDCs in the Wild: Characterizing and Diagnosing SDC-Defective GPUs in Production LLM Training (SDCHunter, USENIX OSDI 2026)",
        "source_url": "https://www.usenix.org/conference/osdi26/presentation/zheng",
        "source_revision": "USENIX OSDI 2026 presentation listing",
        "as_of": "2026-06-01",
        "measured_population": "Defective-device miss fraction (>60% of SDC-defective GPUs missed by synthetic microbenchmark burn-in), not a fleet event-rate multiplier.",
        "note": "Lower bound on defective devices missed by synthetic burn-in; transfer to a fleet SDC event multiplier is tracked separately as an ASSUMPTION.",
    },
    "nan_inf_sdc_outcome_share": {
        "value": 0.0101,
        "evidence_class": "EXTERNAL",
        "source": "The Anatomy of Silent Data Corruption: GPU Error Pattern Study (arXiv:2605.04213v1, 3M simulator hours)",
        "source_url": "https://arxiv.org/abs/2605.04213v1",
        "source_revision": "v1 (submitted 2026-05-05)",
        "as_of": "2026-05-05",
        "measured_population": "Share of simulated GPU SDC outcomes manifesting as NaN/Inf (1.01%), not measured production fleet detector recall.",
        "note": "External simulator outcome fraction; treating this outcome share as NaN-only watchdog fleet recall is tracked separately as an ASSUMPTION.",
    },
}

# Internal canonical modelling and cross-population transfer assumptions (ASSUMPTION)
_MODEL_ASSUMPTIONS: Dict[str, Dict[str, Any]] = {
    "base_sdc_events_per_10k_gpu_hours": {
        "value": DEFAULT_BASE_SDC_EVENTS_PER_10K_GPU_HOURS,
        "range": [0.0051, 0.16],
        "evidence_class": "ASSUMPTION",
        "derived_from_prior": "aegis_detected_sdc_incident_rate",
        "note": "Stress-case default with no published basis, about 16 times the AEGIS detected rate. The range runs from that rate to twice the default.",
    },
    "synthetic_burnin_event_escape_multiplier": {
        "value": 0.60,
        "range": [0.40, 0.85],
        "evidence_class": "ASSUMPTION",
        "derived_from_prior": "sdchunter_synthetic_burnin_escape_floor",
        "note": "Assumed fleet SDC event-rate multiplier after synthetic microbenchmark burn-in, anchored to SDCHunter's >60% defective-device miss floor under an explicit uniform-event-per-defective-device transfer assumption.",
    },
    "workload_replay_escape_rate": {
        "value": 0.12,
        "range": [0.05, 0.25],
        "evidence_class": "ASSUMPTION",
        "note": "Residual fleet SDC event-rate multiplier after real-workload replay burn-in.",
    },
    "nan_only_detector_recall": {
        "value": 0.0101,
        "range": [0.005, 0.05],
        "evidence_class": "ASSUMPTION",
        "derived_from_prior": "nan_inf_sdc_outcome_share",
        "note": "Assumed production fleet recall for NaN-only watchdogs, anchored to the 1.01% simulated NaN/Inf SDC outcome share in arXiv:2605.04213v1 under an explicit transfer assumption.",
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
        "note": "Fixed window per undetected Poisson arrival. Only the union inside the campaign is charged.",
    },
    "checkpoint_reference_gbps": {
        "value": 3200.0,
        "range": [1600.0, 6400.0],
        "factor_min": 0.5,
        "factor_max": 4.0,
        "evidence_class": "ASSUMPTION",
        "note": "Rollback multiplier = reference / checkpoint Gbps, clipped to the stated factor bounds.",
    },
    "scale_out_reference_gbps": {
        "value": 400.0,
        "range": [200.0, 800.0],
        "factor_min": 0.5,
        "evidence_class": "ASSUMPTION",
        "note": "Collective multiplier = reference / scale-out Gbps with a floor before oversubscription.",
    },
    "straggler_penalty_per_domain_doubling": {
        "value": 0.08,
        "range": [0.04, 0.16],
        "evidence_class": "ASSUMPTION",
        "note": "Additive increase to the collective multiplier per doubling of scale-up domains.",
    },
    "straggler_hours_per_event": {
        "value": 0.04,
        "range": [0.02, 0.08],
        "evidence_class": "ASSUMPTION",
        "note": "Cluster wall-hours per event before bandwidth, oversubscription and domain multipliers.",
    },
}

# Public read-only-by-isolation snapshots (mutating these never affects internal calculations)
PUBLISHED_SDC_PRIORS: Dict[str, Dict[str, Any]] = copy.deepcopy(_PUBLISHED_SDC_PRIORS)
MODEL_ASSUMPTIONS: Dict[str, Dict[str, Any]] = copy.deepcopy(_MODEL_ASSUMPTIONS)


def _check_non_empty_str(name: str, value: Any, *, require_stripped: bool = False) -> str:
    if type(value) is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    if require_stripped and value != value.strip():
        raise ValueError(f"{name} must not have leading or trailing whitespace, got {value!r}")
    return value


def _check_positive_int(name: str, value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value!r}")
    if value > sys.float_info.max:
        raise ValueError(f"{name} exceeds the supported numeric range")
    return value


def _check_finite_positive(name: str, value: Any, allow_zero: bool = False) -> float:
    try:
        finite = type(value) in (int, float) and math.isfinite(value)
    except OverflowError as exc:
        raise ValueError(f"{name} exceeds the supported numeric range") from exc
    if not finite:
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {value!r}")
    else:
        if value <= 0:
            raise ValueError(f"{name} must be > 0, got {value!r}")
    return float(value)


def _check_unit_interval(name: str, value: Any, *, allow_zero: bool = True) -> float:
    val = _check_finite_positive(name, value, allow_zero=allow_zero)
    if val > 1.0:
        bound = "[0.0, 1.0]" if allow_zero else "(0.0, 1.0]"
        raise ValueError(f"{name} must be in {bound}, got {value!r}")
    return val


def _parse_exact_positive_unit_fraction(name: str, value: Any) -> Tuple[float, Fraction]:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number in (0.0, 1.0], got {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite() or value <= 0 or value > 1:
            raise ValueError(f"{name} must be in (0.0, 1.0], got {value!r}")
        # Bound conversion work before constructing the exact rational denominator.
        if value.as_tuple().exponent < -324:
            raise ValueError(f"{name} exceeds supported decimal precision")
        as_float = float(value)
        if not math.isfinite(as_float) or as_float == 0.0:
            raise ValueError(f"{name} must be a finite number, got {value!r}")
        return (as_float, Fraction(value))
    val = _check_unit_interval(name, value, allow_zero=False)
    return (val, Fraction(Decimal(str(val))))


def _check_iso_date(label: str, as_of: Any, reference_date: Optional[datetime.date] = None) -> None:
    if not isinstance(as_of, str) or _ISO_DATE_RE.fullmatch(as_of) is None:
        raise ValueError(f"{label}.as_of must be canonical YYYY-MM-DD, got {as_of!r}")
    try:
        parsed = datetime.date.fromisoformat(as_of)
    except ValueError as exc:
        raise ValueError(f"{label}.as_of is not a valid ISO calendar date: {as_of!r}") from exc
    if reference_date is not None and type(reference_date) is not datetime.date:
        raise ValueError("reference_date must be a calendar date or None")
    ref = datetime.date.today() if reference_date is None else reference_date
    if parsed > ref:
        raise ValueError(f"{label}.as_of ({as_of}) cannot be dated in the future relative to {ref.isoformat()}")


def _check_evidence_class(label: str, evidence_class: Any) -> str:
    if not isinstance(evidence_class, str) or evidence_class not in ALLOWED_EVIDENCE_CLASSES:
        allowed = ", ".join(sorted(ALLOWED_EVIDENCE_CLASSES))
        raise ValueError(f"{label}.evidence_class must be one of ({allowed}), got {evidence_class!r}")
    return evidence_class


@dataclass(frozen=True)
class DatedValue:
    """Numeric parameter with mandatory dated source provenance and evidence class."""

    value: Union[int, float]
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


def _validate_dated_value(
    label: str,
    dv: Any,
    *,
    integer_only: bool = False,
    reference_date: Optional[datetime.date] = None,
) -> Union[int, float]:
    if not isinstance(dv, DatedValue):
        raise ValueError(f"Refused: {label} must be a DatedValue with provenance")
    _check_non_empty_str(f"{label}.source", dv.source)
    _check_evidence_class(label, dv.evidence_class)
    _check_iso_date(label, dv.as_of, reference_date=reference_date)
    if integer_only:
        return _check_positive_int(label, dv.value)
    return _check_finite_positive(label, dv.value)


def validate_fabric_profile(
    profile: FabricProfile,
    requested_accelerators: int,
    require_checkpoint_storage: bool = True,
    reference_date: Optional[datetime.date] = None,
    min_scale_up_bw_gbps_unidirectional: float = DEFAULT_MIN_SCALE_UP_BW_GBPS_UNIDIRECTIONAL,
    min_scale_out_bw_gbps: float = DEFAULT_MIN_SCALE_OUT_BW_GBPS,
) -> None:
    """Fail-closed coherent-cluster fabric gate. Refuses raw-accelerator pooling across sites."""
    if not isinstance(profile, FabricProfile):
        raise ValueError(f"Refused: profile must be a FabricProfile, got {type(profile).__name__}")
    _check_non_empty_str("fabric_id", profile.fabric_id, require_stripped=True)
    if profile.single_coherent_site is not True:
        raise ValueError("Refused: multi-site inventory cannot be qualified as one coherent fabric")

    if (
        isinstance(profile.failure_domains, (str, bytes))
        or not isinstance(profile.failure_domains, Sequence)
        or len(profile.failure_domains) == 0
    ):
        raise ValueError("Refused: failure_domains must be a non-empty sequence of non-empty strings")
    for idx, dom in enumerate(profile.failure_domains):
        if not isinstance(dom, str) or not dom.strip():
            raise ValueError(f"Refused: failure_domains[{idx}] must be a non-empty string, got {dom!r}")

    domain_size = _validate_dated_value(
        "scale_up_domain_size", profile.scale_up_domain_size, integer_only=True, reference_date=reference_date
    )
    scale_up_bw = _validate_dated_value(
        "scale_up_bw_gbps_unidirectional",
        profile.scale_up_bw_gbps_unidirectional,
        integer_only=False,
        reference_date=reference_date,
    )
    scale_out_bw = _validate_dated_value(
        "scale_out_bw_gbps", profile.scale_out_bw_gbps, integer_only=False, reference_date=reference_date
    )
    oversub = _validate_dated_value(
        "scale_out_oversubscription", profile.scale_out_oversubscription, integer_only=False, reference_date=reference_date
    )
    max_acc = _validate_dated_value(
        "max_accelerators_per_fabric",
        profile.max_accelerators_per_fabric,
        integer_only=True,
        reference_date=reference_date,
    )

    if domain_size > max_acc:
        raise ValueError(
            f"Refused: scale_up_domain_size ({domain_size}) cannot exceed max_accelerators_per_fabric ({max_acc})"
        )
    if oversub < 1.0:
        raise ValueError("scale_out_oversubscription must be >= 1.0")

    min_su = _check_finite_positive("min_scale_up_bw_gbps_unidirectional", min_scale_up_bw_gbps_unidirectional)
    min_so = _check_finite_positive("min_scale_out_bw_gbps", min_scale_out_bw_gbps)
    if scale_up_bw < min_su:
        raise ValueError(
            f"Refused: scale_up_bw_gbps_unidirectional ({scale_up_bw} Gbps) is below workload qualification floor ({min_su} Gbps)"
        )
    if scale_out_bw < min_so:
        raise ValueError(
            f"Refused: scale_out_bw_gbps ({scale_out_bw} Gbps) is below workload qualification floor ({min_so} Gbps)"
        )

    if profile.storage_checkpoint_gbps is None:
        if not isinstance(profile.storage_checkpoint_note, str) or not profile.storage_checkpoint_note.strip():
            raise ValueError("Refused: null storage_checkpoint_gbps requires an explanatory note")
        if require_checkpoint_storage:
            raise ValueError("Refused: checkpoint-sensitive training requires non-null storage_checkpoint_gbps")
    else:
        _validate_dated_value(
            "storage_checkpoint_gbps", profile.storage_checkpoint_gbps, integer_only=False, reference_date=reference_date
        )

    req_acc = _check_positive_int("requested_accelerators", requested_accelerators)
    if req_acc > max_acc:
        raise ValueError(
            f"Refused: requested {req_acc} accelerators exceeds single-fabric ceiling "
            f"{max_acc} for {profile.fabric_id}"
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
    cost_per_useful_accelerator_hour: Optional[float]
    zero_useful_output_reason: Optional[str] = None
    min_scale_up_bw_gbps_unidirectional: float = DEFAULT_MIN_SCALE_UP_BW_GBPS_UNIDIRECTIONAL
    min_scale_out_bw_gbps: float = DEFAULT_MIN_SCALE_OUT_BW_GBPS
    evidence_class: str = "SIMULATED"
    base_sdc_events_per_10k_gpu_hours: float = DEFAULT_BASE_SDC_EVENTS_PER_10K_GPU_HOURS
    straggler_rate_per_10k_gpu_hours: float = DEFAULT_STRAGGLER_RATE_PER_10K_GPU_HOURS
    hourly_cost_per_accelerator_usd: float = DEFAULT_HOURLY_COST_PER_ACCELERATOR_USD
    base_sdc_rate_source: str = "default"
    straggler_rate_source: str = "default"
    hourly_cost_source: str = "default"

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
            "cost_per_useful_accelerator_hour": (
                round(self.cost_per_useful_accelerator_hour, 4)
                if self.cost_per_useful_accelerator_hour is not None
                else None
            ),
            "zero_useful_output_reason": self.zero_useful_output_reason,
            "scenario_inputs": {
                "base_sdc_events_per_10k_gpu_hours": {
                    "value": self.base_sdc_events_per_10k_gpu_hours,
                    "units": "events_per_10k_gpu_hours",
                    "evidence_class": "ASSUMPTION",
                    "source": self.base_sdc_rate_source,
                    "note": "Explicit scenario assumption input, not a measured production fleet rate.",
                },
                "straggler_rate_per_10k_gpu_hours": {
                    "value": self.straggler_rate_per_10k_gpu_hours,
                    "units": "events_per_10k_gpu_hours",
                    "evidence_class": "ASSUMPTION",
                    "source": self.straggler_rate_source,
                    "note": "Explicit scenario assumption input, not a measured production fleet rate.",
                },
                "hourly_cost_per_accelerator_usd": {
                    "value": self.hourly_cost_per_accelerator_usd,
                    "units": "usd_per_accelerator_hour",
                    "evidence_class": "ASSUMPTION",
                    "source": self.hourly_cost_source,
                    "note": "Explicit scenario assumption input, not a measured contract or billing rate.",
                },
            },
            "bandwidth_qualification": {
                "min_scale_up_bw_gbps_unidirectional": self.min_scale_up_bw_gbps_unidirectional,
                "min_scale_out_bw_gbps": self.min_scale_out_bw_gbps,
                "scale_up_bw_model": "workload_adequacy_gate_only_not_linearly_scaled_above_floor",
            },
        }


def _poisoned_share(expected_undetected: float, run_hours: float, window_hours: float) -> float:
    """Mean fraction covered by at least one loss window in a clean-start campaign.

    At time t, the probability of coverage is 1 - exp(-rate * min(t, window)).
    Average over the initial ramp and the constant remainder separately.
    """
    ramp = min(run_hours, window_hours) / run_hours
    x = expected_undetected * ramp
    covered = -math.expm1(-x)
    if x < 0.001:
        # Avoid cancellation in 1 - covered / x. This also handles zero rate.
        ramp_mean = x * (1/2 - x * (1/6 - x * (1/24 - x * (1/120 - x/720))))
    else:
        ramp_mean = 1.0 - covered / x
    return ramp * ramp_mean + (1.0 - ramp) * covered


def simulate_sdc_straggler_campaign(
    profile: FabricProfile,
    accelerators: int,
    run_hours: float,
    base_sdc_events_per_10k_gpu_hours: Any = _UNSET,
    straggler_rate_per_10k_gpu_hours: Any = _UNSET,
    hourly_cost_per_accelerator_usd: Any = _UNSET,
    screening_mode: str = "workload_replay",  # none | synthetic_burnin | workload_replay
    detection_mode: str = "online_csensor_cverifier",  # nan_only | online_csensor_cverifier
    recovery_mode: str = "localized_step_recompute",  # global_checkpoint | localized_step_recompute
    reference_date: Optional[datetime.date] = None,
    min_scale_up_bw_gbps_unidirectional: float = DEFAULT_MIN_SCALE_UP_BW_GBPS_UNIDIRECTIONAL,
    min_scale_out_bw_gbps: float = DEFAULT_MIN_SCALE_OUT_BW_GBPS,
) -> SdcChaosResult:
    """Simulate coherent-cluster goodput under SDC, burn-in escapes, and collective stragglers."""
    validate_fabric_profile(
        profile,
        accelerators,
        require_checkpoint_storage=True,
        reference_date=reference_date,
        min_scale_up_bw_gbps_unidirectional=min_scale_up_bw_gbps_unidirectional,
        min_scale_out_bw_gbps=min_scale_out_bw_gbps,
    )
    run_h = _check_finite_positive("run_hours", run_hours)
    if base_sdc_events_per_10k_gpu_hours is _UNSET:
        sdc_rate = DEFAULT_BASE_SDC_EVENTS_PER_10K_GPU_HOURS
        sdc_rate_source = "default"
    else:
        sdc_rate = _check_finite_positive(
            "base_sdc_events_per_10k_gpu_hours", base_sdc_events_per_10k_gpu_hours, allow_zero=True
        )
        sdc_rate_source = "caller-supplied scenario"
    if straggler_rate_per_10k_gpu_hours is _UNSET:
        strag_rate = DEFAULT_STRAGGLER_RATE_PER_10K_GPU_HOURS
        strag_rate_source = "default"
    else:
        strag_rate = _check_finite_positive(
            "straggler_rate_per_10k_gpu_hours", straggler_rate_per_10k_gpu_hours, allow_zero=True
        )
        strag_rate_source = "caller-supplied scenario"
    if hourly_cost_per_accelerator_usd is _UNSET:
        unit_cost = DEFAULT_HOURLY_COST_PER_ACCELERATOR_USD
        unit_cost_source = "default"
    else:
        unit_cost = _check_finite_positive("hourly_cost_per_accelerator_usd", hourly_cost_per_accelerator_usd)
        unit_cost_source = "caller-supplied scenario"

    if screening_mode == "none":
        escape_multiplier = 1.0
    elif screening_mode == "synthetic_burnin":
        escape_multiplier = float(_MODEL_ASSUMPTIONS["synthetic_burnin_event_escape_multiplier"]["value"])
    elif screening_mode == "workload_replay":
        escape_multiplier = float(_MODEL_ASSUMPTIONS["workload_replay_escape_rate"]["value"])
    else:
        raise ValueError(f"Unsupported screening_mode: {screening_mode!r}")

    if detection_mode == "nan_only":
        detection_recall = float(_MODEL_ASSUMPTIONS["nan_only_detector_recall"]["value"])
        sensing_overhead_frac = 0.0
    elif detection_mode == "online_csensor_cverifier":
        detection_recall = float(_MODEL_ASSUMPTIONS["online_csensor_detection_recall"]["value"])
        sensing_overhead_frac = float(_PUBLISHED_SDC_PRIORS["aegis_online_sensing_overhead"]["value"])
    else:
        raise ValueError(f"Unsupported detection_mode: {detection_mode!r}")

    if recovery_mode == "global_checkpoint":
        checkpoint = _MODEL_ASSUMPTIONS["checkpoint_reference_gbps"]
        assert profile.storage_checkpoint_gbps is not None  # Required by validate_fabric_profile.
        ckpt_gbps = float(profile.storage_checkpoint_gbps.value)
        bw_factor = max(checkpoint["factor_min"], min(checkpoint["factor_max"], checkpoint["value"] / ckpt_gbps))
        rollback_wall_h = float(_MODEL_ASSUMPTIONS["global_checkpoint_rollback_hours_per_event"]["value"]) * bw_factor
    elif recovery_mode == "localized_step_recompute":
        rollback_wall_h = float(_MODEL_ASSUMPTIONS["localized_recompute_hours_per_event"]["value"])
    else:
        raise ValueError(f"Unsupported recovery_mode: {recovery_mode!r}")

    raw_acc_h = float(accelerators) * run_h
    if not math.isfinite(raw_acc_h) or round(raw_acc_h, 2) <= 0.0:
        raise ValueError("raw_accelerator_hours must serialize as a finite positive value")
    expected_sdc = (raw_acc_h / 10_000.0) * sdc_rate * escape_multiplier
    if not math.isfinite(expected_sdc):
        raise ValueError("expected_sdc_events must be finite")
    detected_sdc = expected_sdc * detection_recall
    undetected_sdc = expected_sdc * (1.0 - detection_recall)

    sensing_overhead_h = raw_acc_h * sensing_overhead_frac
    recovery_rollback_h = detected_sdc * rollback_wall_h * float(accelerators)
    poisoned_wall_h = float(_MODEL_ASSUMPTIONS["undetected_sdc_poisoned_hours"]["value"])
    undetected_poisoned_h = raw_acc_h * _poisoned_share(undetected_sdc, run_h, poisoned_wall_h)

    # Collective straggler tail amplification driven by scale-out oversubscription & bandwidth.
    # Scale-up bandwidth is enforced via the workload adequacy gate above (not linearly scaled once adequate).
    oversub = float(profile.scale_out_oversubscription.value)
    so_bw = float(profile.scale_out_bw_gbps.value)
    scale_out = _MODEL_ASSUMPTIONS["scale_out_reference_gbps"]
    fabric_amp = oversub * max(scale_out["factor_min"], scale_out["value"] / so_bw)
    domains_spanned = max(1, math.ceil(accelerators / int(profile.scale_up_domain_size.value)))
    per_doubling = _MODEL_ASSUMPTIONS["straggler_penalty_per_domain_doubling"]["value"]
    domain_coupling = 1.0 + per_doubling * math.log2(float(domains_spanned))
    expected_straggler_events = (raw_acc_h / 10_000.0) * strag_rate
    event_hours = _MODEL_ASSUMPTIONS["straggler_hours_per_event"]["value"]
    straggler_tax_h = expected_straggler_events * event_hours * fabric_amp * domain_coupling * float(accelerators)

    unclipped_loss_h = sensing_overhead_h + recovery_rollback_h + undetected_poisoned_h + straggler_tax_h
    total_cost = raw_acc_h * unit_cost
    if not all(math.isfinite(x) for x in (unclipped_loss_h, total_cost)):
        raise ValueError("campaign losses and total cost must be finite")
    total_loss_h = min(raw_acc_h, unclipped_loss_h)
    useful_acc_h = max(0.0, raw_acc_h - total_loss_h)
    goodput = useful_acc_h / raw_acc_h

    if useful_acc_h > 0.0:
        cost_per_useful: Optional[float] = total_cost / useful_acc_h
        if not math.isfinite(cost_per_useful) or round(useful_acc_h, 2) <= 0.0:
            raise ValueError("cost and its positive useful-hour denominator must be representable")
        zero_reason: Optional[str] = None
    else:
        cost_per_useful = None
        zero_reason = "simulated_losses_exhausted_raw_accelerator_hours"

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
        zero_useful_output_reason=zero_reason,
        min_scale_up_bw_gbps_unidirectional=float(min_scale_up_bw_gbps_unidirectional),
        min_scale_out_bw_gbps=float(min_scale_out_bw_gbps),
        base_sdc_events_per_10k_gpu_hours=sdc_rate,
        straggler_rate_per_10k_gpu_hours=strag_rate,
        hourly_cost_per_accelerator_usd=unit_cost,
        base_sdc_rate_source=sdc_rate_source,
        straggler_rate_source=strag_rate_source,
        hourly_cost_source=unit_cost_source,
    )


def _base_rate_sensitivity(gain_at_rate: Callable[[float], float]) -> List[Dict[str, Any]]:
    """Goodput gain at the low end, default and high end of the base SDC rate range."""
    assumption = _MODEL_ASSUMPTIONS["base_sdc_events_per_10k_gpu_hours"]
    low, high = assumption["range"]
    rows: List[Dict[str, Any]] = []
    for case, rate in (("low", low), ("default", assumption["value"]), ("high", high)):
        row: Dict[str, Any] = {"case": case, "base_sdc_events_per_10k_gpu_hours": rate}
        try:
            row["goodput_gain_pp"] = gain_at_rate(rate)
        except ValueError as exc:
            # A valid requested scenario must not fail because another rate is not representable.
            row["goodput_gain_pp"] = None
            row["unavailable_reason"] = str(exc)
        rows.append(row)
    return rows


def compare_mitigation_profiles(
    profile: FabricProfile,
    accelerators: int,
    run_hours: float,
    reference_date: Optional[datetime.date] = None,
    min_scale_up_bw_gbps_unidirectional: float = DEFAULT_MIN_SCALE_UP_BW_GBPS_UNIDIRECTIONAL,
    min_scale_out_bw_gbps: float = DEFAULT_MIN_SCALE_OUT_BW_GBPS,
    base_sdc_events_per_10k_gpu_hours: Any = _UNSET,
    straggler_rate_per_10k_gpu_hours: Any = _UNSET,
    hourly_cost_per_accelerator_usd: Any = _UNSET,
) -> Dict[str, Any]:
    """Compare naive synthetic burn-in + NaN-only baseline against replay + online cSensor + localized recompute."""

    def run_both(base_rate: Any) -> Tuple[SdcChaosResult, SdcChaosResult]:
        baseline = simulate_sdc_straggler_campaign(
            profile=profile,
            accelerators=accelerators,
            run_hours=run_hours,
            base_sdc_events_per_10k_gpu_hours=base_rate,
            straggler_rate_per_10k_gpu_hours=straggler_rate_per_10k_gpu_hours,
            hourly_cost_per_accelerator_usd=hourly_cost_per_accelerator_usd,
            screening_mode="synthetic_burnin",
            detection_mode="nan_only",
            recovery_mode="global_checkpoint",
            reference_date=reference_date,
            min_scale_up_bw_gbps_unidirectional=min_scale_up_bw_gbps_unidirectional,
            min_scale_out_bw_gbps=min_scale_out_bw_gbps,
        )
        hardened = simulate_sdc_straggler_campaign(
            profile=profile,
            accelerators=accelerators,
            run_hours=run_hours,
            base_sdc_events_per_10k_gpu_hours=base_rate,
            straggler_rate_per_10k_gpu_hours=straggler_rate_per_10k_gpu_hours,
            hourly_cost_per_accelerator_usd=hourly_cost_per_accelerator_usd,
            screening_mode="workload_replay",
            detection_mode="online_csensor_cverifier",
            recovery_mode="localized_step_recompute",
            reference_date=reference_date,
            min_scale_up_bw_gbps_unidirectional=min_scale_up_bw_gbps_unidirectional,
            min_scale_out_bw_gbps=min_scale_out_bw_gbps,
        )
        return baseline, hardened

    def gain_pp(pair: Tuple[SdcChaosResult, SdcChaosResult]) -> float:
        base, hard = pair
        return round((hard.effective_goodput_ratio - base.effective_goodput_ratio) * 100.0, 3)

    baseline, hardened = run_both(base_sdc_events_per_10k_gpu_hours)
    return {
        "schema_version": "sdc-mitigation-comparison/v1",
        "evidence_class": "SIMULATED",
        "baseline": baseline.to_dict(),
        "hardened": hardened.to_dict(),
        "recovered_useful_accelerator_hours": round(hardened.useful_accelerator_hours - baseline.useful_accelerator_hours, 2),
        "goodput_gain_pp": gain_pp((baseline, hardened)),
        "base_rate_sensitivity": _base_rate_sensitivity(lambda rate: gain_pp(run_both(rate))),
        "priors": copy.deepcopy(_PUBLISHED_SDC_PRIORS),
        "assumptions": copy.deepcopy(_MODEL_ASSUMPTIONS),
    }


def _validate_quarantine_proposal(proposal: Any) -> Dict[str, Any]:
    """Validate all fields and ordering of a QuarantineProposal; return canonical immutable payload dict."""
    if not isinstance(proposal, QuarantineProposal):
        raise ValueError(f"proposal must be a QuarantineProposal, got {type(proposal).__name__}")
    proposal_id = _check_non_empty_str("proposal_id", proposal.proposal_id, require_stripped=True)
    proposing_agent = _check_non_empty_str("proposing_agent", proposal.proposing_agent, require_stripped=True)
    fabric_id = _check_non_empty_str("fabric_id", proposal.fabric_id, require_stripped=True)
    reason = _check_non_empty_str("reason", proposal.reason)

    suspect = _check_positive_int("suspect_accelerators", proposal.suspect_accelerators)
    total = _check_positive_int("total_fabric_accelerators", proposal.total_fabric_accelerators)
    min_gang = _check_positive_int("min_gang_accelerators", proposal.min_gang_accelerators)

    if suspect > total:
        raise ValueError(
            f"suspect_accelerators ({suspect}) cannot exceed total_fabric_accelerators ({total})"
        )
    if min_gang > total:
        raise ValueError(
            f"min_gang_accelerators ({min_gang}) cannot exceed total_fabric_accelerators ({total})"
        )

    conf_low = _check_unit_interval("confidence_low", proposal.confidence_low, allow_zero=True)
    conf_high = _check_unit_interval("confidence_high", proposal.confidence_high, allow_zero=True)
    if conf_low > conf_high:
        raise ValueError(f"confidence_low ({conf_low}) cannot exceed confidence_high ({conf_high})")

    return {
        "proposal_id": proposal_id,
        "proposing_agent": proposing_agent,
        "fabric_id": fabric_id,
        "suspect_accelerators": suspect,
        "total_fabric_accelerators": total,
        "min_gang_accelerators": min_gang,
        "confidence_low": conf_low,
        "confidence_high": conf_high,
        "reason": reason,
    }


def _canonical_payload_sha256(payload: Dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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

    def __post_init__(self) -> None:
        _validate_quarantine_proposal(self)


class QuarantinePolicyGate:
    """Fail-closed single-instance offline SIMULATED Tool Guard gate for node quarantine.

    Tracks monotonic per-fabric cumulative approved drains (autonomous and human-approved;
    pending escalations do not count) under an in-process lock, binding consistent fabric
    total and min_gang metadata for the lifetime of this gate instance. This offline gate
    does not model live node recovery, uncordon, or state reset.
    """

    def __init__(
        self,
        human_approvers: Iterable[str] = (),
        max_auto_drain_fraction: Union[int, float, Decimal] = 0.02,
        *,
        fabric_limits: Optional[Mapping[str, Tuple[int, int]]] = None,
    ) -> None:
        if not isinstance(human_approvers, Iterable) or isinstance(human_approvers, (str, bytes)):
            raise ValueError("human_approvers must be an iterable of approver names, not a string")
        cleaned_approvers: List[str] = []
        for h in human_approvers:
            cleaned_approvers.append(_check_non_empty_str("human_approver", h, require_stripped=True))
        self._human_approvers = frozenset(cleaned_approvers)
        max_frac_float, max_frac_exact = _parse_exact_positive_unit_fraction(
            "max_auto_drain_fraction", max_auto_drain_fraction
        )
        self._max_auto_drain_fraction = max_frac_float
        self._max_auto_drain_fraction_exact = max_frac_exact
        self._min_auto_confidence_low = DEFAULT_MIN_AUTO_CONFIDENCE_LOW
        self._lock = threading.Lock()
        self._proposals: Dict[str, QuarantineProposal] = {}
        self._canonical_payloads: Dict[str, Dict[str, Any]] = {}
        self._statuses: Dict[str, str] = {}
        self._reasons: Dict[str, str] = {}
        # Snapshot operator inventory before any proposal arrives. A proposal
        # must never create a fabric or choose its own policy denominator.
        limits: Dict[str, Tuple[int, int]] = {}
        if fabric_limits is not None:
            if not isinstance(fabric_limits, Mapping):
                raise ValueError("fabric_limits must map fabric IDs to (total, min_gang)")
            for fabric_id, pair in fabric_limits.items():
                _check_non_empty_str("fabric_id", fabric_id, require_stripped=True)
                if type(pair) is not tuple or len(pair) != 2:
                    raise ValueError("each fabric limit must be a (total, min_gang) tuple")
                total = _check_positive_int("total_fabric_accelerators", pair[0])
                minimum = _check_positive_int("min_gang_accelerators", pair[1])
                if minimum > total:
                    raise ValueError("min_gang_accelerators exceeds configured total")
                limits[fabric_id] = (total, minimum)
        self._fabric_bindings = MappingProxyType(limits)
        self._approved_accelerators: Dict[str, int] = {}
        self._audit: List[Dict[str, Any]] = []
        self._prev_hash = "0" * 64

    def audit_log(self) -> List[Dict[str, Any]]:
        """Return an isolated deep copy of the hash-chained audit trail."""
        with self._lock:
            return copy.deepcopy(self._audit)

    def _append_audit(self, event: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        body = {"seq": len(self._audit) + 1, "event": event, "payload": copy.deepcopy(payload)}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256((self._prev_hash + canonical).encode("utf-8")).hexdigest()
        rec = {**body, "prev_hash": self._prev_hash, "event_hash": digest}
        self._prev_hash = digest
        self._audit.append(rec)
        return copy.deepcopy(rec)

    def _audit_context(
        self,
        canonical_payload: Dict[str, Any],
        decision_basis: str,
        **extra: Any,
    ) -> Dict[str, Any]:
        ctx: Dict[str, Any] = {
            "proposal_id": canonical_payload["proposal_id"],
            "proposing_agent": canonical_payload["proposing_agent"],
            "fabric_id": canonical_payload["fabric_id"],
            "suspect_accelerators": canonical_payload["suspect_accelerators"],
            "total_fabric_accelerators": canonical_payload["total_fabric_accelerators"],
            "min_gang_accelerators": canonical_payload["min_gang_accelerators"],
            "confidence_low": canonical_payload["confidence_low"],
            "confidence_high": canonical_payload["confidence_high"],
            "reason": canonical_payload["reason"],
            "canonical_request_sha256": _canonical_payload_sha256(canonical_payload),
            "policy_max_auto_drain_fraction": self._max_auto_drain_fraction,
            "policy_min_auto_confidence_low": self._min_auto_confidence_low,
            "decision_basis": decision_basis,
        }
        ctx.update(extra)
        return ctx

    def submit(self, proposal: QuarantineProposal) -> Tuple[str, str]:
        """Evaluate quarantine proposal fail-closed. Returns `(status, reason)`."""
        canonical = _validate_quarantine_proposal(proposal)
        pid = canonical["proposal_id"]
        fabric_id = canonical["fabric_id"]
        suspect = canonical["suspect_accelerators"]
        total = canonical["total_fabric_accelerators"]
        min_gang = canonical["min_gang_accelerators"]

        with self._lock:
            if pid in self._canonical_payloads:
                existing = self._canonical_payloads[pid]
                if canonical != existing:
                    self._append_audit(
                        "refused_conflicting_proposal_id",
                        self._audit_context(
                            canonical,
                            decision_basis="conflicting_reuse_of_existing_proposal_id",
                            existing_status=self._statuses[pid],
                            existing_request_sha256=_canonical_payload_sha256(existing),
                        ),
                    )
                    raise ValueError(
                        f"Refused: proposal_id {pid!r} is already bound to a different immutable proposal payload"
                    )
                existing_status = self._statuses[pid]
                existing_reason = self._reasons[pid]
                self._append_audit(
                    "idempotent_resubmit",
                    self._audit_context(
                        canonical,
                        decision_basis="identical_immutable_payload_replay",
                        existing_status=existing_status,
                        cumulative_approved_accelerators=self._approved_accelerators.get(fabric_id, 0),
                    ),
                )
                return (existing_status, existing_reason)

            prior_approved = self._approved_accelerators.get(fabric_id, 0)
            bound = self._fabric_bindings.get(fabric_id)
            if bound is None:
                self._append_audit(
                    "refused_unknown_fabric",
                    self._audit_context(canonical, decision_basis="fabric_not_in_configured_inventory"),
                )
                raise ValueError(f"Refused: unconfigured fabric_id {fabric_id!r}")
            if bound != (total, min_gang):
                bound_total, bound_min_gang = bound
                self._append_audit(
                    "refused_conflicting_fabric_metadata",
                    self._audit_context(
                        canonical,
                        decision_basis="conflicting_fabric_metadata_for_existing_fabric_id",
                        bound_total_fabric_accelerators=bound_total,
                        bound_min_gang_accelerators=bound_min_gang,
                        prior_approved_accelerators=prior_approved,
                        cumulative_approved_accelerators=prior_approved,
                    ),
                )
                raise ValueError(
                    f"Refused: fabric_id {fabric_id!r} is already bound to "
                    f"total_fabric_accelerators={bound_total}, min_gang_accelerators={bound_min_gang}; "
                    f"got total_fabric_accelerators={total}, min_gang_accelerators={min_gang}"
                )

            candidate_cumulative = prior_approved + suspect
            remaining = total - candidate_cumulative
            if remaining < 0:
                self._append_audit(
                    "refused_exceeds_total",
                    self._audit_context(
                        canonical,
                        decision_basis="cumulative_drain_would_exceed_total_fabric_accelerators",
                        cumulative_approved_accelerators=prior_approved,
                        candidate_cumulative_accelerators=candidate_cumulative,
                        remaining_capacity_accelerators=total - prior_approved,
                    ),
                )
                raise ValueError("Refused: drain exceeds remaining fabric capacity")
            proposal_frac = Fraction(suspect, total)
            cumulative_frac = Fraction(candidate_cumulative, total)

            self._proposals[pid] = QuarantineProposal(**canonical)
            self._canonical_payloads[pid] = canonical

            if remaining < min_gang:
                status = "escalated_human"
                reason = "drain_would_breach_min_gang_accelerators"
                self._statuses[pid] = status
                self._reasons[pid] = reason
                self._append_audit(
                    "escalated_below_min_gang",
                    self._audit_context(
                        canonical,
                        decision_basis="remaining_accelerators_below_min_gang_accelerators",
                        prior_approved_accelerators=prior_approved,
                        cumulative_approved_accelerators=prior_approved,
                        candidate_cumulative_accelerators=candidate_cumulative,
                        remaining_accelerators=remaining,
                        drain_fraction=round(float(proposal_frac), 6),
                        cumulative_drain_fraction=round(float(cumulative_frac), 6),
                    ),
                )
                return (status, reason)

            if (
                cumulative_frac <= self._max_auto_drain_fraction_exact
                and canonical["confidence_low"] >= self._min_auto_confidence_low
            ):
                status = "bounded_auto_approved"
                reason = "within_bounded_auto_drain_guardrail"
                self._approved_accelerators[fabric_id] = candidate_cumulative
                self._statuses[pid] = status
                self._reasons[pid] = reason
                self._append_audit(
                    "bounded_auto_approved",
                    self._audit_context(
                        canonical,
                        decision_basis="within_max_auto_drain_fraction_and_confidence_floor_and_min_gang",
                        prior_approved_accelerators=prior_approved,
                        cumulative_approved_accelerators=candidate_cumulative,
                        remaining_accelerators=remaining,
                        drain_fraction=round(float(proposal_frac), 6),
                        cumulative_drain_fraction=round(float(cumulative_frac), 6),
                    ),
                )
                return (status, reason)

            status = "escalated_human"
            reason = "exceeds_auto_drain_fraction_or_confidence_floor"
            self._statuses[pid] = status
            self._reasons[pid] = reason
            self._append_audit(
                "escalated_blast_radius",
                self._audit_context(
                    canonical,
                    decision_basis="exceeds_max_auto_drain_fraction_or_below_confidence_floor",
                    prior_approved_accelerators=prior_approved,
                    cumulative_approved_accelerators=prior_approved,
                    candidate_cumulative_accelerators=candidate_cumulative,
                    remaining_accelerators=remaining,
                    drain_fraction=round(float(proposal_frac), 6),
                    cumulative_drain_fraction=round(float(cumulative_frac), 6),
                ),
            )
            return (status, reason)

    def approve_escalated(self, proposal_id: str, approver: str) -> Tuple[bool, str]:
        """Simulate approval by a distinct, explicitly listed name within the current gang limit."""
        with self._lock:
            if (
                not isinstance(proposal_id, str)
                or not proposal_id.strip()
                or proposal_id not in self._canonical_payloads
            ):
                self._append_audit(
                    "approve_refused_unknown",
                    {
                        "proposal_id": proposal_id if isinstance(proposal_id, str) else repr(proposal_id),
                        "approver": approver if isinstance(approver, str) else repr(approver),
                        "policy_max_auto_drain_fraction": self._max_auto_drain_fraction,
                        "policy_min_auto_confidence_low": self._min_auto_confidence_low,
                        "decision_basis": "unknown_proposal_id",
                    },
                )
                return (False, "unknown_proposal")

            canonical = self._canonical_payloads[proposal_id]
            fabric_id = canonical["fabric_id"]
            suspect = canonical["suspect_accelerators"]
            total = canonical["total_fabric_accelerators"]
            prior_approved = self._approved_accelerators.get(fabric_id, 0)

            current_status = self._statuses.get(proposal_id)
            if current_status != "escalated_human":
                self._append_audit(
                    "approve_refused_state",
                    self._audit_context(
                        canonical,
                        decision_basis="proposal_not_in_escalated_human_state",
                        approver=approver if isinstance(approver, str) else repr(approver),
                        current_status=current_status,
                        cumulative_approved_accelerators=prior_approved,
                    ),
                )
                return (False, "proposal_not_escalated")

            if (
                not isinstance(approver, str)
                or approver == canonical["proposing_agent"]
                or approver not in self._human_approvers
            ):
                self._append_audit(
                    "approve_refused_actor",
                    self._audit_context(
                        canonical,
                        decision_basis="approver_is_proposer_or_not_authorized_human",
                        approver=approver if isinstance(approver, str) else repr(approver),
                        cumulative_approved_accelerators=prior_approved,
                    ),
                )
                return (False, "approver_not_authorized_human")

            candidate_cumulative = prior_approved + suspect
            if candidate_cumulative > total:
                self._append_audit(
                    "approve_refused_exceeds_total",
                    self._audit_context(
                        canonical,
                        decision_basis="cumulative_drain_would_exceed_total_fabric_accelerators",
                        approver=approver,
                        prior_approved_accelerators=prior_approved,
                        cumulative_approved_accelerators=prior_approved,
                        candidate_cumulative_accelerators=candidate_cumulative,
                        remaining_capacity_accelerators=total - prior_approved,
                    ),
                )
                return (False, "cumulative_drain_exceeds_total_fabric_accelerators")

            remaining = total - candidate_cumulative
            if remaining < canonical["min_gang_accelerators"]:
                self._append_audit(
                    "approve_refused_below_min_gang",
                    self._audit_context(
                        canonical,
                        decision_basis="remaining_accelerators_below_min_gang_accelerators",
                        approver=approver,
                        cumulative_approved_accelerators=prior_approved,
                        candidate_cumulative_accelerators=candidate_cumulative,
                        remaining_accelerators=remaining,
                    ),
                )
                return (False, "drain_would_breach_min_gang_accelerators")
            proposal_frac = Fraction(suspect, total)
            cumulative_frac = Fraction(candidate_cumulative, total)

            self._approved_accelerators[fabric_id] = candidate_cumulative
            self._statuses[proposal_id] = "human_approved"
            self._reasons[proposal_id] = "approved"
            self._append_audit(
                "human_approved",
                self._audit_context(
                    canonical,
                    decision_basis="authorized_human_approved_escalated_proposal",
                    approver=approver,
                    prior_approved_accelerators=prior_approved,
                    cumulative_approved_accelerators=candidate_cumulative,
                    remaining_accelerators=remaining,
                    drain_fraction=round(float(proposal_frac), 6),
                    cumulative_drain_fraction=round(float(cumulative_frac), 6),
                ),
            )
            return (True, "approved")

    def verify_audit_chain(self) -> bool:
        with self._lock:
            prev = "0" * 64
            for rec in self._audit:
                if rec.get("prev_hash") != prev:
                    return False
                body = {k: v for k, v in rec.items() if k not in ("prev_hash", "event_hash")}
                canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
                if rec.get("event_hash") != hashlib.sha256((prev + canonical).encode("utf-8")).hexdigest():
                    return False
                prev = rec["event_hash"]
            return True
