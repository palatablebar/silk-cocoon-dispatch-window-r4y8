"""Three-channel heterogeneous cocoon recall (lexical, sericin cosine, inventory) with RRF fusion."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from silk_cocoon_recall.cocoon_intent_lexer.contracts import CocoonSeason, ProcurementIntent
from .contracts import (
    ChannelScore,
    CocoonBatchCandidate,
    DEFAULT_CHANNEL_WEIGHTS,
    DEFAULT_RRF_K,
    MultiHitResult,
)


def _season_term(season: CocoonSeason) -> str:
    mapping = {
        CocoonSeason.SPRING: "春茧",
        CocoonSeason.AUTUMN: "秋茧",
        CocoonSeason.LATE_AUTUMN: "晚秋茧",
        CocoonSeason.SUMMER: "夏茧",
    }
    return mapping.get(season, "")


def _build_query_terms(intent: ProcurementIntent) -> list[str]:
    terms: list[str] = []
    season_word = _season_term(intent.season)
    if season_word:
        terms.append(season_word)
    for kw in intent.process_keywords:
        if kw not in terms:
            terms.append(kw)
    for st in intent.station_codes:
        if st not in terms:
            terms.append(st)
    return terms


def _doc_tokens(batch: CocoonBatchCandidate) -> set[str]:
    tokens = {t.strip() for t in batch.craft_terms if t.strip()}
    tokens.add(batch.station_code)
    tokens.add(batch.region_code)
    season_zh = {
        "SPRING": "春茧",
        "AUTUMN": "秋茧",
        "LATE_AUTUMN": "晚秋茧",
        "SUMMER": "夏茧",
    }.get(batch.season, "")
    if season_zh:
        tokens.add(season_zh)
    return tokens


def compute_lexical_scores(
    intent: ProcurementIntent,
    candidates: Sequence[CocoonBatchCandidate],
) -> dict[str, float]:
    """Path 1: IDF-weighted process & station lexical matching score."""
    if not candidates:
        return {}
    query_terms = _build_query_terms(intent)
    doc_sets = {c.batch_id: _doc_tokens(c) for c in candidates}
    n_docs = len(candidates)
    scores: dict[str, float] = {}
    if not query_terms:
        for cand in candidates:
            base = 0.5 if (intent.season == CocoonSeason.ANY or cand.season == intent.season.value) else 0.1
            scores[cand.batch_id] = round(base, 8)
        return scores

    idf_map: dict[str, float] = {}
    for term in query_terms:
        df = sum(1 for tokens in doc_sets.values() if term in tokens)
        idf_map[term] = math.log((n_docs + 1.0) / (df + 0.5)) + 1.0

    for cand in candidates:
        tokens = doc_sets[cand.batch_id]
        raw = 0.0
        for term in query_terms:
            if term in tokens:
                raw += idf_map[term]
        if cand.station_code in intent.station_codes:
            raw += 1.5
        length_norm = 1.0 + 0.15 * max(len(tokens) - 3, 0)
        scores[cand.batch_id] = round(raw / length_norm, 8)
    return scores


def cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    """Compute safe L2 cosine similarity, returning 0.0 on zero-norm or mismatched vectors."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a_sq = 0.0
    norm_b_sq = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        if not (math.isfinite(fa) and math.isfinite(fb)):
            return 0.0
        dot += fa * fb
        norm_a_sq += fa * fa
        norm_b_sq += fb * fb
    denom = math.sqrt(norm_a_sq) * math.sqrt(norm_b_sq)
    if denom <= 1e-12:
        return 0.0
    val = dot / denom
    return max(-1.0, min(1.0, round(val, 8)))


def compute_vector_scores(
    intent: ProcurementIntent,
    candidates: Sequence[CocoonBatchCandidate],
) -> dict[str, float]:
    """Path 2: Sericin quality vector cosine similarity."""
    return {
        cand.batch_id: cosine_similarity(intent.sericin_preference, cand.sericin_vector)
        for cand in candidates
    }


def compute_inventory_scores(
    intent: ProcurementIntent,
    candidates: Sequence[CocoonBatchCandidate],
) -> dict[str, float]:
    """Path 3: Real-time cocoon station fulfillment, stock coverage, and reeling yield score."""
    target = max(int(intent.target_bales), 1)
    scores: dict[str, float] = {}
    for cand in candidates:
        coverage = min(max(cand.available_bales, 0) / target, 1.25) / 1.25
        fulfill = max(0.0, min(1.0, cand.fulfillment_ratio))
        yield_blend = 0.55 * cand.reelable_rate + 0.45 * cand.unwinding_rate
        season_bonus = 0.15 if (intent.season == CocoonSeason.ANY or cand.season == intent.season.value) else 0.0
        score = 0.35 * coverage + 0.30 * fulfill + 0.35 * yield_blend + season_bonus
        scores[cand.batch_id] = round(score, 8)
    return scores


def _rank_channel(score_map: dict[str, float]) -> dict[str, int]:
    ordered = sorted(score_map.items(), key=lambda item: (-item[1], item[0]))
    return {batch_id: rank for rank, (batch_id, _) in enumerate(ordered, start=1)}


def fuse_channels_rrf(
    request_id: str,
    lexical_scores: dict[str, float],
    vector_scores: dict[str, float],
    inventory_scores: dict[str, float],
    rrf_k: int = DEFAULT_RRF_K,
    channel_weights: dict[str, float] | None = None,
    top_k: int | None = None,
) -> MultiHitResult:
    """Fuse three heterogeneous score maps using Reciprocal Rank Fusion (scale-invariant)."""
    if rrf_k <= 0:
        raise ValueError(f"rrf_k must be positive, got {rrf_k}")
    weights = dict(DEFAULT_CHANNEL_WEIGHTS)
    if channel_weights:
        for key, val in channel_weights.items():
            if key in weights:
                weights[key] = float(val)

    batch_ids = sorted(set(lexical_scores) | set(vector_scores) | set(inventory_scores))
    lex_filled = {bid: float(lexical_scores.get(bid, 0.0)) for bid in batch_ids}
    vec_filled = {bid: float(vector_scores.get(bid, 0.0)) for bid in batch_ids}
    inv_filled = {bid: float(inventory_scores.get(bid, 0.0)) for bid in batch_ids}

    lex_ranks = _rank_channel(lex_filled)
    vec_ranks = _rank_channel(vec_filled)
    inv_ranks = _rank_channel(inv_filled)

    fused: list[ChannelScore] = []
    for bid in batch_ids:
        rl = lex_ranks[bid]
        rv = vec_ranks[bid]
        ri = inv_ranks[bid]
        rrf = (
            weights["lexical"] / (rrf_k + rl)
            + weights["vector"] / (rrf_k + rv)
            + weights["inventory"] / (rrf_k + ri)
        )
        fused.append(
            ChannelScore(
                batch_id=bid,
                lexical_score=lex_filled[bid],
                vector_cosine=vec_filled[bid],
                inventory_score=inv_filled[bid],
                lexical_rank=rl,
                vector_rank=rv,
                inventory_rank=ri,
                rrf_score=round(rrf, 10),
            )
        )

    fused.sort(key=lambda item: (-item.rrf_score, item.batch_id))
    limited = fused[:top_k] if top_k is not None and top_k > 0 else fused
    return MultiHitResult(
        request_id=request_id,
        hits=tuple(limited),
        channel_weights=weights,
        rrf_k=rrf_k,
        total_candidates=len(batch_ids),
    )


def recall_batches(
    intent: ProcurementIntent,
    candidates: Iterable[CocoonBatchCandidate],
    rrf_k: int = DEFAULT_RRF_K,
    channel_weights: dict[str, float] | None = None,
    top_k: int | None = None,
    channel_scale_multipliers: dict[str, float] | None = None,
) -> MultiHitResult:
    """Execute three-path recall over candidate batches and return RRF-fused results."""
    cand_list = list(candidates)
    lex_scores = compute_lexical_scores(intent, cand_list)
    vec_scores = compute_vector_scores(intent, cand_list)
    inv_scores = compute_inventory_scores(intent, cand_list)

    if channel_scale_multipliers:
        for ch, target_map in (
            ("lexical", lex_scores),
            ("vector", vec_scores),
            ("inventory", inv_scores),
        ):
            mult = float(channel_scale_multipliers.get(ch, 1.0))
            if mult <= 0.0 or not math.isfinite(mult):
                raise ValueError(f"Channel multiplier for {ch} must be positive and finite")
            for bid in list(target_map):
                target_map[bid] = target_map[bid] * mult

    return fuse_channels_rrf(
        request_id=intent.request_id,
        lexical_scores=lex_scores,
        vector_scores=vec_scores,
        inventory_scores=inv_scores,
        rrf_k=rrf_k,
        channel_weights=channel_weights,
        top_k=top_k,
    )
