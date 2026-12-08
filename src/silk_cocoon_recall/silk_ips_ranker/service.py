"""IPS exposure debiasing, shifted LogSumExp/Softmax, and batch-invariant feature scoring."""

from __future__ import annotations

from decimal import Decimal, localcontext
import hashlib
import json
import math
import threading
from typing import Iterable, Sequence

from .contracts import (
    DEFAULT_MAX_IPS_WEIGHT,
    DEFAULT_MIN_PROPENSITY,
    DEFAULT_TEMPERATURE,
    RankBatchResult,
    RankedBatchItem,
    RankerInputItem,
)

_RANKER_CACHE_LOCK = threading.RLock()
_RANKER_CACHE: dict[str, RankBatchResult] = {}
_RANKER_ACTIVE_CONFIG_HASH: str = ""
_RANKER_INVALIDATION_COUNT: int = 0


def invalidate_cache(new_config_hash: str | None = None) -> int:
    """Invalidate cached IPS ranking results upon quarantine policy update."""
    global _RANKER_ACTIVE_CONFIG_HASH, _RANKER_INVALIDATION_COUNT
    with _RANKER_CACHE_LOCK:
        cleared = len(_RANKER_CACHE)
        _RANKER_CACHE.clear()
        if new_config_hash is not None:
            _RANKER_ACTIVE_CONFIG_HASH = new_config_hash
        _RANKER_INVALIDATION_COUNT += 1
        return cleared


def get_cache_stats() -> dict[str, object]:
    """Return IPS ranker cache metrics."""
    with _RANKER_CACHE_LOCK:
        return {
            "entries": len(_RANKER_CACHE),
            "active_config_hash": _RANKER_ACTIVE_CONFIG_HASH,
            "invalidation_count": _RANKER_INVALIDATION_COUNT,
        }


def estimate_exposure_propensity(exposure_count: int, position_index: int) -> float:
    """Estimate station exposure propensity from historical impressions and display position."""
    pos = max(int(position_index), 1)
    exp_cnt = max(int(exposure_count), 0)
    position_bias = 1.0 / (1.0 + 0.35 * (pos - 1))
    volume_bias = 1.0 - math.exp(-exp_cnt / 400.0) if exp_cnt > 0 else 0.05
    prop = 0.55 * position_bias + 0.45 * max(0.05, volume_bias)
    return max(0.01, min(1.0, prop))


def compute_ips_weight(
    exposure_count: int,
    position_index: int,
    explicit_propensity: float | None = None,
    min_propensity: float = DEFAULT_MIN_PROPENSITY,
    max_weight: float = DEFAULT_MAX_IPS_WEIGHT,
) -> tuple[float, float]:
    """Compute clipped propensity and bounded inverse propensity weight."""
    raw_prop = (
        float(explicit_propensity)
        if explicit_propensity is not None
        else estimate_exposure_propensity(exposure_count, position_index)
    )
    if not math.isfinite(raw_prop) or raw_prop <= 0.0:
        raise ValueError(f"Propensity must be finite and positive, got {raw_prop}")
    clipped = max(min_propensity, min(1.0, raw_prop))
    weight = min(1.0 / clipped, max_weight)
    return clipped, weight


def shifted_logsumexp_and_softmax(
    logits: Sequence[float],
    temperature: float = DEFAULT_TEMPERATURE,
) -> tuple[float, float, list[float]]:
    """Compute numerically stable LogSumExp and Softmax over arbitrary logits (including +/-500)."""
    if not logits:
        return 0.0, 0.0, []
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError(f"temperature must be positive and finite, got {temperature}")
    vals = [float(x) for x in logits]
    if any(not math.isfinite(x) for x in vals):
        raise ValueError("Logits must all be finite")
    m = max(vals)
    scaled_exps = [math.exp((x - m) / temperature) for x in vals]
    sum_exp = math.fsum(scaled_exps)
    lse = m + temperature * math.log(sum_exp)
    probs = [v / sum_exp for v in scaled_exps]
    return m, lse, probs


def decimal_logsumexp_oracle(
    logits: Sequence[float],
    temperature: float = DEFAULT_TEMPERATURE,
) -> tuple[float, list[float]]:
    """High-precision Decimal reference for LogSumExp and Softmax verification."""
    if not logits:
        return 0.0, []
    with localcontext() as ctx:
        ctx.prec = 80
        ctx.Emax = 999999999
        ctx.Emin = -999999999
        d_temp = Decimal(str(temperature))
        d_vals = [Decimal(str(float(x))) for x in logits]
        d_max = max(d_vals)
        exps = [((v - d_max) / d_temp).exp() for v in d_vals]
        total = sum(exps)
        lse = float(d_max + d_temp * total.ln())
        probs = [float(e / total) for e in exps]
        return lse, probs


def score_single_sequence_invariant(
    features: Sequence[float],
    valid_mask: Sequence[bool] | None = None,
) -> float:
    """Compute per-sample inspection feature logit strictly over valid_mask == True positions."""
    if not features:
        return 0.0
    if valid_mask is None:
        mask = [True] * len(features)
    else:
        if len(valid_mask) != len(features):
            raise ValueError("valid_mask length must match features length")
        mask = list(valid_mask)

    valid_vals: list[float] = []
    for val, keep in zip(features, mask):
        if keep:
            fv = float(val)
            if not math.isfinite(fv):
                raise ValueError("Valid quality feature must be finite")
            valid_vals.append(fv)

    if not valid_vals:
        return 0.0

    n = len(valid_vals)
    mean_val = math.fsum(valid_vals) / n
    sq_diffs = [(v - mean_val) ** 2 for v in valid_vals]
    var_val = math.fsum(sq_diffs) / n
    stability_bonus = 1.0 / (1.0 + math.sqrt(var_val + 1e-8))
    weighted_sum = math.fsum(
        v * (1.0 + 0.08 * idx / max(n, 1)) for idx, v in enumerate(valid_vals)
    )
    mean_weighted = weighted_sum / n
    return round(2.5 * mean_weighted + 0.75 * stability_bonus, 10)


def score_batch_sequences_invariant(
    items: Sequence[RankerInputItem],
) -> list[float]:
    """Score a padded batch with strict batch invariance (zero cross-sample coupling)."""
    return [
        score_single_sequence_invariant(item.quality_features, item.resolved_mask())
        for item in items
    ]


def _ranker_cache_key(
    items: Sequence[RankerInputItem],
    config_hash: str,
    temperature: float,
    min_propensity: float,
    max_weight: float,
) -> str:
    payload = {
        "config_hash": config_hash,
        "temperature": round(temperature, 8),
        "min_propensity": round(min_propensity, 8),
        "max_weight": round(max_weight, 8),
        "items": [
            [
                it.batch_id,
                it.raw_logit,
                it.rrf_score,
                it.exposure_count,
                it.position_index,
                it.propensity,
                list(it.quality_features),
                list(it.resolved_mask()),
            ]
            for it in items
        ],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def rerank_batches(
    items: Iterable[RankerInputItem],
    config_hash: str = "default-policy",
    temperature: float = DEFAULT_TEMPERATURE,
    min_propensity: float = DEFAULT_MIN_PROPENSITY,
    max_weight: float = DEFAULT_MAX_IPS_WEIGHT,
    use_cache: bool = True,
) -> RankBatchResult:
    """Debias exposure propensity with IPS and calibrate ranking scores via shifted Softmax."""
    global _RANKER_ACTIVE_CONFIG_HASH
    item_list = list(items)
    if not item_list:
        return RankBatchResult(
            config_hash=config_hash,
            cache_hit=False,
            temperature=temperature,
            max_logit=0.0,
            log_sum_exp=0.0,
            items=(),
        )

    key = _ranker_cache_key(item_list, config_hash, temperature, min_propensity, max_weight)
    if use_cache:
        with _RANKER_CACHE_LOCK:
            if _RANKER_ACTIVE_CONFIG_HASH != config_hash:
                _RANKER_CACHE.clear()
                _RANKER_ACTIVE_CONFIG_HASH = config_hash
            cached = _RANKER_CACHE.get(key)
            if cached is not None:
                return RankBatchResult(
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    temperature=cached.temperature,
                    max_logit=cached.max_logit,
                    log_sum_exp=cached.log_sum_exp,
                    items=cached.items,
                )

    feat_scores = score_batch_sequences_invariant(item_list)
    ips_pairs = [
        compute_ips_weight(
            exposure_count=it.exposure_count,
            position_index=it.position_index,
            explicit_propensity=it.propensity,
            min_propensity=min_propensity,
            max_weight=max_weight,
        )
        for it in item_list
    ]
    debiased_logits = [
        it.raw_logit + 0.65 * f_score + 0.85 * math.log1p(weight)
        for it, f_score, (_, weight) in zip(item_list, feat_scores, ips_pairs)
    ]
    max_logit, lse, probs = shifted_logsumexp_and_softmax(debiased_logits, temperature=temperature)

    unsorted_rows: list[RankedBatchItem] = []
    for it, f_score, (clipped_p, weight), d_logit, prob in zip(
        item_list, feat_scores, ips_pairs, debiased_logits, probs
    ):
        final_score = round(0.50 * prob + 0.35 * (it.rrf_score * weight) + 0.15 * f_score, 10)
        unsorted_rows.append(
            RankedBatchItem(
                batch_id=it.batch_id,
                ips_weight=round(weight, 8),
                clipped_propensity=round(clipped_p, 8),
                feature_score=round(f_score, 8),
                debiased_logit=round(d_logit, 8),
                calibrated_prob=round(prob, 10),
                final_rank_score=final_score,
                rank=0,
            )
        )

    unsorted_rows.sort(key=lambda r: (-r.final_rank_score, r.batch_id))
    ranked_rows = tuple(
        RankedBatchItem(
            batch_id=r.batch_id,
            ips_weight=r.ips_weight,
            clipped_propensity=r.clipped_propensity,
            feature_score=r.feature_score,
            debiased_logit=r.debiased_logit,
            calibrated_prob=r.calibrated_prob,
            final_rank_score=r.final_rank_score,
            rank=idx,
        )
        for idx, r in enumerate(unsorted_rows, start=1)
    )
    result = RankBatchResult(
        config_hash=config_hash,
        cache_hit=False,
        temperature=temperature,
        max_logit=round(max_logit, 10),
        log_sum_exp=round(lse, 10),
        items=ranked_rows,
    )
    if use_cache:
        with _RANKER_CACHE_LOCK:
            _RANKER_ACTIVE_CONFIG_HASH = config_hash
            _RANKER_CACHE[key] = result
    return result
