"""Contracts for three-channel fresh cocoon multi-path recall and RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DEFAULT_RRF_K = 60
DEFAULT_CHANNEL_WEIGHTS: dict[str, float] = {
    "lexical": 1.0,
    "vector": 1.0,
    "inventory": 1.0,
}


@dataclass(frozen=True)
class CocoonBatchCandidate:
    """Candidate fresh cocoon batch from a regional cocoon station."""

    batch_id: str
    station_code: str
    station_name: str
    region_code: str
    season: str
    grade: str
    reelable_rate: float
    unwinding_rate: float
    moisture_pct: float
    drying_hours_elapsed: float
    drying_max_hours: float
    epidemic_diseases: tuple[str, ...]
    available_bales: int
    fulfillment_ratio: float
    exposure_count: int
    position_index: int
    craft_terms: tuple[str, ...]
    sericin_vector: tuple[float, ...]
    raw_quality_logit: float = 0.0
    quality_features: tuple[float, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CocoonBatchCandidate":
        """Construct a candidate record from JSON seed or API payload."""
        return cls(
            batch_id=str(raw["batch_id"]),
            station_code=str(raw["station_code"]).upper(),
            station_name=str(raw.get("station_name", raw["station_code"])),
            region_code=str(raw["region_code"]).upper(),
            season=str(raw["season"]).upper(),
            grade=str(raw["grade"]).upper(),
            reelable_rate=float(raw["reelable_rate"]),
            unwinding_rate=float(raw["unwinding_rate"]),
            moisture_pct=float(raw["moisture_pct"]),
            drying_hours_elapsed=float(raw.get("drying_hours_elapsed", 12.0)),
            drying_max_hours=float(raw.get("drying_max_hours", 24.0)),
            epidemic_diseases=tuple(str(d).strip().upper() for d in raw.get("epidemic_diseases", []) if str(d).strip()),
            available_bales=int(raw["available_bales"]),
            fulfillment_ratio=float(raw.get("fulfillment_ratio", 0.9)),
            exposure_count=int(raw.get("exposure_count", 100)),
            position_index=int(raw.get("position_index", 1)),
            craft_terms=tuple(str(t).strip() for t in raw.get("craft_terms", []) if str(t).strip()),
            sericin_vector=tuple(float(v) for v in raw.get("sericin_vector", (0.8, 0.8, 0.8, 0.8, 0.8, 0.8))),
            raw_quality_logit=float(raw.get("raw_quality_logit", 0.0)),
            quality_features=tuple(float(v) for v in raw.get("quality_features", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert candidate batch into a JSON-serializable dict."""
        return {
            "batch_id": self.batch_id,
            "station_code": self.station_code,
            "station_name": self.station_name,
            "region_code": self.region_code,
            "season": self.season,
            "grade": self.grade,
            "reelable_rate": self.reelable_rate,
            "unwinding_rate": self.unwinding_rate,
            "moisture_pct": self.moisture_pct,
            "drying_hours_elapsed": self.drying_hours_elapsed,
            "drying_max_hours": self.drying_max_hours,
            "epidemic_diseases": list(self.epidemic_diseases),
            "available_bales": self.available_bales,
            "fulfillment_ratio": self.fulfillment_ratio,
            "exposure_count": self.exposure_count,
            "position_index": self.position_index,
            "craft_terms": list(self.craft_terms),
            "sericin_vector": list(self.sericin_vector),
            "raw_quality_logit": self.raw_quality_logit,
            "quality_features": list(self.quality_features),
        }


@dataclass(frozen=True)
class ChannelScore:
    """Per-candidate scores across three recall paths and fused RRF score."""

    batch_id: str
    lexical_score: float
    vector_cosine: float
    inventory_score: float
    lexical_rank: int
    vector_rank: int
    inventory_rank: int
    rrf_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "lexical_score": self.lexical_score,
            "vector_cosine": self.vector_cosine,
            "inventory_score": self.inventory_score,
            "lexical_rank": self.lexical_rank,
            "vector_rank": self.vector_rank,
            "inventory_rank": self.inventory_rank,
            "rrf_score": self.rrf_score,
        }


@dataclass(frozen=True)
class MultiHitResult:
    """Result container returned by reel_multi_hit."""

    request_id: str
    hits: tuple[ChannelScore, ...]
    channel_weights: dict[str, float]
    rrf_k: int
    total_candidates: int
