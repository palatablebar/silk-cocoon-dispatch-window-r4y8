"""Contracts for IPS debiasing, numerically stable Softmax, and batch-invariant scoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DEFAULT_MIN_PROPENSITY = 0.05
DEFAULT_MAX_IPS_WEIGHT = 8.0
DEFAULT_TEMPERATURE = 1.0


@dataclass(frozen=True)
class RankerInputItem:
    """Single cocoon batch candidate prepared for IPS debiasing and quality scoring."""

    batch_id: str
    raw_logit: float
    rrf_score: float
    exposure_count: int
    position_index: int
    quality_features: tuple[float, ...] = field(default_factory=tuple)
    valid_mask: tuple[bool, ...] | None = None
    propensity: float | None = None

    def resolved_mask(self) -> tuple[bool, ...]:
        if self.valid_mask is not None:
            if len(self.valid_mask) != len(self.quality_features):
                raise ValueError(
                    f"valid_mask length ({len(self.valid_mask)}) != quality_features length ({len(self.quality_features)})"
                )
            return self.valid_mask
        return tuple(True for _ in self.quality_features)


@dataclass(frozen=True)
class RankedBatchItem:
    """Debiased and calibrated cocoon batch ranking entry."""

    batch_id: str
    ips_weight: float
    clipped_propensity: float
    feature_score: float
    debiased_logit: float
    calibrated_prob: float
    final_rank_score: float
    rank: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "ips_weight": self.ips_weight,
            "clipped_propensity": self.clipped_propensity,
            "feature_score": self.feature_score,
            "debiased_logit": self.debiased_logit,
            "calibrated_prob": self.calibrated_prob,
            "final_rank_score": self.final_rank_score,
            "rank": self.rank,
        }


@dataclass(frozen=True)
class RankBatchResult:
    """Full ranking output bound to a policy config_hash."""

    config_hash: str
    cache_hit: bool
    temperature: float
    max_logit: float
    log_sum_exp: float
    items: tuple[RankedBatchItem, ...]
