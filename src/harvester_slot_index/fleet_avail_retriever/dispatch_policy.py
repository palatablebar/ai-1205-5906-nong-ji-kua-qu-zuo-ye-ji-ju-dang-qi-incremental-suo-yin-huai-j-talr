"""County-aware dispatch policy: plot-centric road ETA and local/neighbor merge decision.

The policy replaces the implicit county bonus inside score calibration with an explicit,
auditable decision:

* candidates are partitioned into the plot county (``local``) and cross-county
  (``neighbor``) scopes;
* each scope is calibrated and ranked independently, so expanding the search radius only
  adds candidates to the neighbor scope (or new locals) and never reshuffles the order of
  an already-known local scope through cross-pool calibration;
* the scope merge is decided from plot-centric road arrival ETA: a neighbor scope leads
  only when its fastest machine can arrive materially faster than the fastest local
  machine (configured hysteresis), or when the on-time gate favors neighbors.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from harvester_slot_index.combine_feed_parser.contracts import normalize_iso_utc
from harvester_slot_index.road_transfer.contracts import (
    RoadTransferConfig,
    estimate_road_route,
)

from .contracts import (
    DECISION_LOCAL_FIRST,
    DECISION_LOCAL_ONLY,
    DECISION_NEIGHBOR_FIRST,
    DECISION_NEIGHBOR_ONLY,
    CountyDispatchPolicy,
    FleetSearchRequest,
)

SCOPE_LOCAL = "local"
SCOPE_NEIGHBOR = "neighbor"


@dataclass(frozen=True)
class DispatchFeatures:
    """Plot-centric arrival features for one candidate slot."""

    county_scope: str
    is_local: bool
    straight_distance_km: float
    road_distance_km: float
    eta_minutes: float
    arrival_on_time: bool | None
    arrival_slack_minutes: float | None


def resolve_effective_policy(
    base: CountyDispatchPolicy,
    request: FleetSearchRequest,
) -> CountyDispatchPolicy:
    """Apply per-request policy overrides on top of the configured policy."""
    return CountyDispatchPolicy(
        ranking_mode=request.ranking_mode.lower() if request.ranking_mode else base.ranking_mode,
        include_neighbor_counties=(
            request.include_neighbor_counties
            if request.include_neighbor_counties is not None
            else base.include_neighbor_counties
        ),
        road_speed_kmh=float(request.road_speed_kmh) if request.road_speed_kmh else base.road_speed_kmh,
        road_detour_factor=(
            float(request.road_detour_factor)
            if request.road_detour_factor is not None
            else base.road_detour_factor
        ),
        transfer_buffer_minutes=base.transfer_buffer_minutes,
        arrival_buffer_minutes=base.arrival_buffer_minutes,
        enforce_cross_county_only=base.enforce_cross_county_only,
        overtake_eta_advantage_minutes=(
            request.neighbor_overtake_eta_advantage_minutes
            if request.neighbor_overtake_eta_advantage_minutes is not None
            else base.overtake_eta_advantage_minutes
        ),
        prefer_on_time_neighbor=base.prefer_on_time_neighbor,
        neighbor_county_codes=base.neighbor_county_codes,
        county_neighbors=base.county_neighbors,
    )


def effective_road_config(
    policy: CountyDispatchPolicy,
    base_road_config: RoadTransferConfig | None = None,
) -> RoadTransferConfig:
    """Road model consistent with the effective policy speed/detour overrides."""
    base = base_road_config or RoadTransferConfig()
    if (
        abs(base.road_speed_kmh - policy.road_speed_kmh) < 1e-12
        and abs(base.road_detour_factor - policy.road_detour_factor) < 1e-12
        and abs(base.arrival_buffer_minutes - policy.arrival_buffer_minutes) < 1e-12
    ):
        return base
    return RoadTransferConfig(
        road_speed_kmh=policy.road_speed_kmh,
        road_detour_factor=policy.road_detour_factor,
        transfer_buffer_minutes=policy.transfer_buffer_minutes,
        arrival_buffer_minutes=policy.arrival_buffer_minutes,
        enforce_cross_county_only=policy.enforce_cross_county_only,
        county_pair_routes=base.county_pair_routes,
    )


def build_dispatch_features(
    *,
    delta: Any,
    request: FleetSearchRequest,
    policy: CountyDispatchPolicy,
    road_config: RoadTransferConfig,
) -> DispatchFeatures:
    """Compute county scope and road arrival ETA measured from the parcel coordinates."""
    plot_county = request.county_code
    is_local = bool(plot_county and str(delta.county_code) == str(plot_county))
    scope = SCOPE_LOCAL if is_local else SCOPE_NEIGHBOR

    route = estimate_road_route(
        request.lat,
        request.lon,
        delta.lat,
        delta.lon,
        config=road_config,
        county_a=str(plot_county) if plot_county else None,
        county_b=str(delta.county_code),
    )

    arrival_on_time: bool | None = None
    arrival_slack: float | None = None
    if request.dispatch_at is not None:
        deadline = normalize_iso_utc(request.arrive_by or request.window_start)
        depart = normalize_iso_utc(request.dispatch_at)
        lead_minutes = (deadline - depart).total_seconds() / 60.0
        required = route.travel_minutes + policy.arrival_buffer_minutes
        arrival_slack = round(lead_minutes - required, 2)
        arrival_on_time = lead_minutes + 1e-9 >= required

    return DispatchFeatures(
        county_scope=scope,
        is_local=is_local,
        straight_distance_km=route.straight_distance_km,
        road_distance_km=route.road_distance_km,
        eta_minutes=route.travel_minutes,
        arrival_on_time=arrival_on_time,
        arrival_slack_minutes=arrival_slack,
    )


def decide_scope_leadership(
    items: list[Any],
    policy: CountyDispatchPolicy,
) -> tuple[str, str, dict[str, Any]]:
    """Decide which county scope leads the merged ranking.

    Returns ``(leading_scope, decision_label, summary)`` where leading_scope is one of
    ``local`` / ``neighbor`` / ``none``.
    """
    local_items = [it for it in items if it.is_local_county]
    neighbor_items = [it for it in items if not it.is_local_county]

    best_local_eta = min((it.eta_minutes for it in local_items), default=None)
    best_neighbor_eta = min((it.eta_minutes for it in neighbor_items), default=None)
    advantage = (
        round(best_local_eta - best_neighbor_eta, 2)
        if best_local_eta is not None and best_neighbor_eta is not None
        else None
    )

    summary: dict[str, Any] = {
        "ranking_policy": policy.ranking_mode,
        "local_candidate_count": len(local_items),
        "neighbor_candidate_count": len(neighbor_items),
        "best_local_eta_minutes": best_local_eta,
        "best_neighbor_eta_minutes": best_neighbor_eta,
        "neighbor_eta_advantage_minutes": advantage,
        "overtake_threshold_minutes": policy.overtake_eta_advantage_minutes,
        "overtake_rule": None,
        "leading_scope": None,
    }

    if not items:
        return "none", None, summary  # type: ignore[return-value]
    if not local_items:
        summary["overtake_rule"] = "no_local_candidates"
        summary["leading_scope"] = SCOPE_NEIGHBOR
        return SCOPE_NEIGHBOR, DECISION_NEIGHBOR_ONLY, summary
    if not neighbor_items:
        summary["overtake_rule"] = "no_neighbor_candidates"
        summary["leading_scope"] = SCOPE_LOCAL
        return SCOPE_LOCAL, DECISION_LOCAL_ONLY, summary

    neighbor_on_time = any(it.arrival_on_time is True for it in neighbor_items)
    local_on_time = any(it.arrival_on_time is True for it in local_items)

    overtakes_by_eta = advantage is not None and advantage >= policy.overtake_eta_advantage_minutes
    overtakes_by_deadline = (
        policy.prefer_on_time_neighbor and neighbor_on_time and not local_on_time
    )

    if overtakes_by_eta:
        rule = "eta_advantage_threshold"
        leading = SCOPE_NEIGHBOR
        decision = DECISION_NEIGHBOR_FIRST
    elif overtakes_by_deadline:
        rule = "neighbor_on_time_vs_local_late"
        leading = SCOPE_NEIGHBOR
        decision = DECISION_NEIGHBOR_FIRST
    else:
        rule = "local_county_priority"
        leading = SCOPE_LOCAL
        decision = DECISION_LOCAL_FIRST

    summary["overtake_rule"] = rule
    summary["leading_scope"] = leading
    summary["neighbor_meets_deadline"] = neighbor_on_time
    summary["local_meets_deadline"] = local_on_time
    return leading, decision, summary
