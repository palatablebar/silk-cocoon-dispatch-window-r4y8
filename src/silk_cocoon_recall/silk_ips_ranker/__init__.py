"""Public facade for IPS debiasing, stable Softmax calibration, and batch-invariant scoring."""

from .contracts import (
    DEFAULT_MAX_IPS_WEIGHT,
    DEFAULT_MIN_PROPENSITY,
    DEFAULT_TEMPERATURE,
    RankBatchResult,
    RankedBatchItem,
    RankerInputItem,
)
from .service import (
    compute_ips_weight,
    decimal_logsumexp_oracle,
    estimate_exposure_propensity,
    get_cache_stats,
    invalidate_cache,
    rerank_batches,
    score_batch_sequences_invariant,
    score_single_sequence_invariant,
    shifted_logsumexp_and_softmax,
)

__all__ = [
    "DEFAULT_MAX_IPS_WEIGHT",
    "DEFAULT_MIN_PROPENSITY",
    "DEFAULT_TEMPERATURE",
    "RankBatchResult",
    "RankedBatchItem",
    "RankerInputItem",
    "compute_ips_weight",
    "decimal_logsumexp_oracle",
    "estimate_exposure_propensity",
    "get_cache_stats",
    "invalidate_cache",
    "rerank_batches",
    "score_batch_sequences_invariant",
    "score_single_sequence_invariant",
    "shifted_logsumexp_and_softmax",
]
