"""Contracts for road-transfer verification of adjacent cross-county harvester shifts."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

from harvester_slot_index.county_grid_shard.contracts import haversine_km

#: Rejection/audit code emitted when an adjacent shift cannot be reached by road in time.
ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE = "ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE"
TRANSFER_OK = "TRANSFER_OK"


@dataclass(frozen=True)
class CountyPairRouteOverride:
    """Explicit measured road route between two county codes (either orientation)."""

    from_county: str
    to_county: str
    road_distance_km: float | None = None
    travel_minutes: float | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "CountyPairRouteOverride":
        return cls(
            from_county=str(raw["from_county"]).strip(),
            to_county=str(raw["to_county"]).strip(),
            road_distance_km=(
                float(raw["road_distance_km"]) if raw.get("road_distance_km") is not None else None
            ),
            travel_minutes=(
                float(raw["travel_minutes"]) if raw.get("travel_minutes") is not None else None
            ),
        )

    def matches(self, county_a: str | None, county_b: str | None) -> bool:
        if not county_a or not county_b:
            return False
        return {self.from_county, self.to_county} == {str(county_a), str(county_b)}


@dataclass(frozen=True)
class RoadTransferConfig:
    """Road-model parameters and optional measured county-pair route overrides.

    The default model estimates road distance as ``haversine * detour_factor`` and
    travel time as ``road_distance / road_speed_kmh * 60``. Buffers default to zero
    so the gate is the literal comparison ``available_gap_minutes >= road_travel_minutes``;
    callers may add a safety margin through configuration.
    """

    road_speed_kmh: float = 40.0
    road_detour_factor: float = 1.3
    transfer_buffer_minutes: float = 0.0
    arrival_buffer_minutes: float = 0.0
    enforce_cross_county_only: bool = True
    county_pair_routes: tuple[CountyPairRouteOverride, ...] = field(default_factory=tuple)

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> "RoadTransferConfig":
        if not config:
            return cls()
        routes_raw = config.get("county_pair_routes") or []
        routes = tuple(CountyPairRouteOverride.from_dict(r) for r in routes_raw if isinstance(r, dict))
        speed = float(config.get("road_speed_kmh", 40.0))
        detour = float(config.get("road_detour_factor", 1.3))
        if speed <= 0 or not math.isfinite(speed):
            raise ValueError(f"road_speed_kmh must be positive, got {speed}")
        if detour < 1.0 or not math.isfinite(detour):
            raise ValueError(f"road_detour_factor must be >= 1, got {detour}")
        return cls(
            road_speed_kmh=speed,
            road_detour_factor=detour,
            transfer_buffer_minutes=float(config.get("transfer_buffer_minutes", 0.0)),
            arrival_buffer_minutes=float(config.get("arrival_buffer_minutes", 0.0)),
            enforce_cross_county_only=bool(config.get("enforce_cross_county_only", True)),
            county_pair_routes=routes,
        )

    def route_override(
        self, county_a: str | None, county_b: str | None
    ) -> CountyPairRouteOverride | None:
        for route in self.county_pair_routes:
            if route.matches(county_a, county_b):
                return route
        return None


@dataclass(frozen=True)
class RoadRouteEstimate:
    """Estimated road leg between two WGS84 points."""

    straight_distance_km: float
    road_distance_km: float
    travel_minutes: float
    source: str  # "route_override" | "haversine_detour"

    def to_dict(self) -> dict[str, Any]:
        return {
            "straight_distance_km": round(self.straight_distance_km, 3),
            "road_distance_km": round(self.road_distance_km, 3),
            "travel_minutes": round(self.travel_minutes, 2),
            "source": self.source,
        }


def estimate_road_route(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    config: RoadTransferConfig | None = None,
    county_a: str | None = None,
    county_b: str | None = None,
) -> RoadRouteEstimate:
    """Estimate road distance and travel time, honoring explicit county-pair routes."""
    cfg = config or RoadTransferConfig()
    straight = haversine_km(lat1, lon1, lat2, lon2)
    override = cfg.route_override(county_a, county_b)
    if override is not None:
        road_km = (
            float(override.road_distance_km)
            if override.road_distance_km is not None
            else straight * cfg.road_detour_factor
        )
        minutes = (
            float(override.travel_minutes)
            if override.travel_minutes is not None
            else road_km / cfg.road_speed_kmh * 60.0
        )
        return RoadRouteEstimate(
            straight_distance_km=round(straight, 4),
            road_distance_km=round(road_km, 4),
            travel_minutes=round(max(0.0, minutes), 2),
            source="route_override",
        )
    road_km = straight * cfg.road_detour_factor
    minutes = road_km / cfg.road_speed_kmh * 60.0
    return RoadRouteEstimate(
        straight_distance_km=round(straight, 4),
        road_distance_km=round(road_km, 4),
        travel_minutes=round(minutes, 2),
        source="haversine_detour",
    )


def road_travel_minutes(
    distance_km: float,
    config: RoadTransferConfig | None = None,
) -> float:
    """Convert a (possibly road-adjusted) distance to minutes at the configured speed."""
    cfg = config or RoadTransferConfig()
    if distance_km < 0 or not math.isfinite(distance_km):
        raise ValueError(f"distance_km must be finite and non-negative, got {distance_km}")
    return round(distance_km / cfg.road_speed_kmh * 60.0, 2)


@dataclass(frozen=True)
class TransferLegResult:
    """Verdict for one adjacent pair of shifts belonging to the same machine."""

    machine_id: str
    prev_window_start: str
    prev_window_end: str
    prev_county_code: str
    next_window_start: str
    next_window_end: str
    next_county_code: str
    cross_county: bool
    gap_minutes: float
    road: RoadRouteEstimate
    required_minutes: float
    feasible: bool
    reason_code: str
    detail: str

    @property
    def blocked_slot_key(self) -> tuple[str, str]:
        """(machine_id, window_start) of the later shift that fails the transfer gate."""
        return (self.machine_id, self.next_window_start)

    @property
    def blocked_posting_id(self) -> str:
        return f"{self.machine_id}@{self.next_window_start}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine_id": self.machine_id,
            "prev_window_start": self.prev_window_start,
            "prev_window_end": self.prev_window_end,
            "prev_county_code": self.prev_county_code,
            "next_window_start": self.next_window_start,
            "next_window_end": self.next_window_end,
            "next_county_code": self.next_county_code,
            "cross_county": self.cross_county,
            "gap_minutes": round(self.gap_minutes, 2),
            "required_minutes": round(self.required_minutes, 2),
            "feasible": self.feasible,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "road": self.road.to_dict(),
        }


@dataclass(frozen=True)
class TransferAudit:
    """Aggregate transfer verification for one feed batch or active index snapshot."""

    legs: tuple[TransferLegResult, ...] = field(default_factory=tuple)

    @property
    def checked_pair_count(self) -> int:
        return len(self.legs)

    @property
    def cross_county_pair_count(self) -> int:
        return sum(1 for leg in self.legs if leg.cross_county)

    @property
    def blocked_legs(self) -> tuple[TransferLegResult, ...]:
        return tuple(leg for leg in self.legs if not leg.feasible)

    @property
    def blocked_slot_keys(self) -> frozenset[tuple[str, str]]:
        return frozenset(leg.blocked_slot_key for leg in self.blocked_legs)

    @property
    def blocked_posting_ids(self) -> frozenset[str]:
        return frozenset(leg.blocked_posting_id for leg in self.blocked_legs)

    def is_slot_blocked(self, machine_id: str, window_start: str) -> bool:
        return (machine_id, window_start) in self.blocked_slot_keys

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_pair_count": self.checked_pair_count,
            "cross_county_pair_count": self.cross_county_pair_count,
            "blocked_count": len(self.blocked_legs),
            "blocked_slots": [leg.to_dict() for leg in self.blocked_legs],
            "legs": [leg.to_dict() for leg in self.legs],
        }


def iter_slot_deltas(entries: Iterable[Any]) -> list[Any]:
    """Normalize PostingEntry / HarvestSlotDelta / dict rows into HarvestSlotDelta-like objects."""
    deltas: list[Any] = []
    for item in entries:
        if hasattr(item, "delta"):  # PostingEntry
            deltas.append(item.delta)
        elif isinstance(item, dict) and "delta" in item and isinstance(item["delta"], dict):
            # Exported shard row carrying a serialized delta.
            from harvester_slot_index.combine_feed_parser.contracts import HarvestSlotDelta

            d = item["delta"]
            deltas.append(
                HarvestSlotDelta(
                    machine_id=str(d["machine_id"]),
                    model=str(d.get("model", "")),
                    operator_team=str(d.get("operator_team", "")),
                    drive_type=str(d.get("drive_type", "wheeled")),
                    header_width_m=float(d["header_width_m"]),
                    feed_rate_kg_s=float(d["feed_rate_kg_s"]),
                    crops=tuple(d.get("crops", ())),
                    county_code=str(d["county_code"]),
                    lat=float(d["lat"]),
                    lon=float(d["lon"]),
                    reliability_score=float(d.get("reliability_score", 0.9)),
                    seq_no=int(d.get("seq_no", 0)),
                    window_start=str(d["window_start"]),
                    window_end=str(d["window_end"]),
                )
            )
        else:
            deltas.append(item)
    return deltas
