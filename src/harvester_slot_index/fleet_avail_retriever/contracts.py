"""Contracts for multi-channel fleet search, score calibration, and safe fallback."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ScorerWeights:
    """Weights and hyperparameters for multi-channel score calibration."""

    spatial_proximity: float = 0.42
    agronomic_fit: float = 0.36
    slot_reliability: float = 0.22
    fusion_mode: str = "zscore"
    rrf_k: int = 60
    softmax_temperature: float = 1.0

    @classmethod
    def from_defaults(cls, cfg: dict[str, Any] | None) -> "ScorerWeights":
        if not cfg:
            return cls()
        cw = cfg.get("channel_weights") or {}
        return cls(
            spatial_proximity=float(cw.get("spatial_proximity", 0.42)),
            agronomic_fit=float(cw.get("agronomic_fit", 0.36)),
            slot_reliability=float(cw.get("slot_reliability", 0.22)),
            fusion_mode=str(cfg.get("fusion_mode", "zscore")).lower(),
            rrf_k=int(cfg.get("rrf_k", 60)),
            softmax_temperature=float(cfg.get("softmax_temperature", 1.0)),
        )


#: Ranking modes. ``county_aware`` applies the explicit local-vs-neighbor overtaking
#: policy with per-county-scope calibration; ``legacy_mixed`` reproduces the original
#: single-pool calibrated ordering (county bonus embedded in the spatial channel).
RANKING_MODE_COUNTY_AWARE = "county_aware"
RANKING_MODE_LEGACY_MIXED = "legacy_mixed"

#: Decision labels returned in FleetSearchResponse.county_order_decision.
DECISION_LOCAL_FIRST = "LOCAL_FIRST"
DECISION_NEIGHBOR_FIRST = "NEIGHBOR_FIRST"
DECISION_LOCAL_ONLY = "LOCAL_ONLY"
DECISION_NEIGHBOR_ONLY = "NEIGHBOR_ONLY"
DECISION_LEGACY_MIXED = "LEGACY_MIXED"


@dataclass(frozen=True)
class CountyDispatchPolicy:
    """Explicit policy deciding when radius-reachable neighbor counties rank ahead.

    The policy keeps county preference out of the calibrated score: candidates are split
    into the plot county (``local``) and cross-county (``neighbor``) scopes, each scope
    is calibrated/ranked independently so expanding the radius cannot reshuffle the
    local scope's order, and the scope merge is decided by a deterministic arrival-ETA
    rule. A neighbor scope leads only when its fastest road ETA beats the fastest local
    ETA by at least ``overtake_eta_advantage_minutes`` (a hysteresis margin), or when
    ``prefer_on_time_neighbor`` fires because no local candidate meets the arrival
    deadline while a neighbor does.
    """

    ranking_mode: str = RANKING_MODE_COUNTY_AWARE
    include_neighbor_counties: bool = True
    road_speed_kmh: float = 40.0
    road_detour_factor: float = 1.3
    transfer_buffer_minutes: float = 0.0
    arrival_buffer_minutes: float = 0.0
    enforce_cross_county_only: bool = True
    overtake_eta_advantage_minutes: float = 0.0
    prefer_on_time_neighbor: bool = True
    neighbor_county_codes: frozenset[str] = field(default_factory=frozenset)
    county_neighbors: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None) -> "CountyDispatchPolicy":
        """Parse the ``cross_county_dispatch`` block of harvester_defaults.json."""
        if not cfg:
            return cls()
        block = cfg.get("cross_county_dispatch")
        if not isinstance(block, dict):
            # Allow flat keys at top level as a fallback for ad-hoc configs.
            block = cfg
        neighbor_map: dict[str, tuple[str, ...]] = {}
        raw_map = block.get("county_neighbors") or {}
        if isinstance(raw_map, dict):
            for county, codes in raw_map.items():
                if isinstance(codes, (list, tuple, set)):
                    neighbor_map[str(county)] = tuple(str(c) for c in codes)
        ranking_mode = str(block.get("ranking_mode", RANKING_MODE_COUNTY_AWARE)).lower()
        if ranking_mode not in (RANKING_MODE_COUNTY_AWARE, RANKING_MODE_LEGACY_MIXED):
            raise ValueError(f"Unsupported ranking_mode: {ranking_mode}")
        advantage = float(block.get("neighbor_overtake_eta_advantage_minutes", 0.0))
        if advantage < 0 or not math.isfinite(advantage):
            raise ValueError("neighbor_overtake_eta_advantage_minutes must be finite and >= 0")
        speed = float(block.get("road_speed_kmh", 40.0))
        detour = float(block.get("road_detour_factor", 1.3))
        if speed <= 0 or not math.isfinite(speed):
            raise ValueError(f"road_speed_kmh must be positive, got {speed}")
        if detour < 1.0 or not math.isfinite(detour):
            raise ValueError(f"road_detour_factor must be >= 1, got {detour}")
        return cls(
            ranking_mode=ranking_mode,
            include_neighbor_counties=bool(block.get("include_neighbor_counties", True)),
            road_speed_kmh=speed,
            road_detour_factor=detour,
            transfer_buffer_minutes=float(block.get("transfer_buffer_minutes", 0.0)),
            arrival_buffer_minutes=float(block.get("arrival_buffer_minutes", 0.0)),
            enforce_cross_county_only=bool(block.get("enforce_cross_county_only", True)),
            overtake_eta_advantage_minutes=advantage,
            prefer_on_time_neighbor=bool(block.get("prefer_on_time_neighbor", True)),
            neighbor_county_codes=frozenset(
                str(c) for c in (block.get("neighbor_county_codes") or ())
            ),
            county_neighbors=neighbor_map,
        )

    def neighbor_allowlist_for(self, plot_county: str | None) -> frozenset[str] | None:
        """Return the explicit neighbor allow-list for a plot county, or None for radius-only."""
        if not plot_county:
            return None
        mapped = self.county_neighbors.get(str(plot_county))
        if mapped is not None:
            return frozenset(mapped)
        if self.neighbor_county_codes:
            return self.neighbor_county_codes
        return None


@dataclass(frozen=True)
class RetrieverConfigState:
    """Epoch and config_hash snapshot tracked by the retriever."""

    active_epoch: str
    config_hash: str
    circuit_open: bool = False


@dataclass(frozen=True)
class FleetSearchRequest:
    """Parcel harvest dispatch query against active county-grid slot segments."""

    query_id: str
    crop: str
    lat: float
    lon: float
    window_start: str
    window_end: str
    county_code: str | None = None
    preferred_drive: str | None = None
    min_width_m: float | None = None
    max_width_m: float | None = None
    min_feed_rate_kg_s: float | None = None
    max_radius_km: float = 180.0
    top_k: int = 5
    fusion_mode: str | None = None
    # Cross-county dispatch controls (all optional; policy config supplies defaults).
    include_neighbor_counties: bool | None = None
    ranking_mode: str | None = None
    neighbor_overtake_eta_advantage_minutes: float | None = None
    road_speed_kmh: float | None = None
    road_detour_factor: float | None = None
    arrive_by: str | None = None
    dispatch_at: str | None = None


@dataclass(frozen=True)
class FleetCandidate:
    """Ranked harvester slot candidate with calibrated channel breakdown."""

    machine_id: str
    model: str
    operator_team: str
    shard_id: str
    county_code: str
    drive_type: str
    header_width_m: float
    feed_rate_kg_s: float
    distance_km: float
    window_start: str
    window_end: str
    raw_channels: dict[str, float]
    calibrated_channels: dict[str, float]
    fused_score: float
    confidence_prob: float
    applied_rules: tuple[str, ...] = field(default_factory=tuple)
    # Cross-county dispatch features (distance_km is the plot-centric haversine distance).
    county_scope: str = "local"
    is_local_county: bool = True
    straight_distance_km: float = 0.0
    road_distance_km: float = 0.0
    eta_minutes: float = 0.0
    arrival_on_time: bool | None = None
    transfer_feasible: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine_id": self.machine_id,
            "model": self.model,
            "operator_team": self.operator_team,
            "shard_id": self.shard_id,
            "county_code": self.county_code,
            "drive_type": self.drive_type,
            "header_width_m": self.header_width_m,
            "feed_rate_kg_s": self.feed_rate_kg_s,
            "distance_km": self.distance_km,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "raw_channels": self.raw_channels,
            "calibrated_channels": self.calibrated_channels,
            "fused_score": self.fused_score,
            "confidence_prob": self.confidence_prob,
            "applied_rules": list(self.applied_rules),
            "county_scope": self.county_scope,
            "is_local_county": self.is_local_county,
            "straight_distance_km": self.straight_distance_km,
            "road_distance_km": self.road_distance_km,
            "eta_minutes": self.eta_minutes,
            "arrival_on_time": self.arrival_on_time,
            "transfer_feasible": self.transfer_feasible,
        }


@dataclass(frozen=True)
class FleetSearchResponse:
    """Structured fleet search result including safe degraded empty-candidate handling."""

    query_id: str
    active_epoch: str
    config_hash: str
    fusion_mode: str
    total_candidates: int
    candidates: tuple[FleetCandidate, ...]
    degraded: bool = False
    reason: str = "OK"
    county_order_decision: str | None = None
    dispatch_summary: dict[str, Any] = field(default_factory=dict)
    transfer_audit: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "active_epoch": self.active_epoch,
            "config_hash": self.config_hash,
            "fusion_mode": self.fusion_mode,
            "total_candidates": self.total_candidates,
            "degraded": self.degraded,
            "reason": self.reason,
            "county_order_decision": self.county_order_decision,
            "dispatch_summary": self.dispatch_summary,
            "transfer_audit": self.transfer_audit,
            "candidates": [c.to_dict() for c in self.candidates],
        }

