"""Public facade for three-channel cocoon recall and RRF fusion."""

from .contracts import (
    ChannelScore,
    CocoonBatchCandidate,
    DEFAULT_CHANNEL_WEIGHTS,
    DEFAULT_RRF_K,
    MultiHitResult,
)
from .service import (
    compute_inventory_scores,
    compute_lexical_scores,
    compute_vector_scores,
    cosine_similarity,
    fuse_channels_rrf,
    recall_batches,
)

__all__ = [
    "ChannelScore",
    "CocoonBatchCandidate",
    "DEFAULT_CHANNEL_WEIGHTS",
    "DEFAULT_RRF_K",
    "MultiHitResult",
    "compute_inventory_scores",
    "compute_lexical_scores",
    "compute_vector_scores",
    "cosine_similarity",
    "fuse_channels_rrf",
    "recall_batches",
]
