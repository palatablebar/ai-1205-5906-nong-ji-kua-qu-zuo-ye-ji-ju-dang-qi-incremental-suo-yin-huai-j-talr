"""Service facade for calibrated fleet availability search and batch-consistent ranking."""

from __future__ import annotations

from typing import Any

from harvester_slot_index.combine_feed_parser.contracts import parse_slot_window
from harvester_slot_index.county_grid_shard.service import CountyGridShardService
from harvester_slot_index.header_width_index.contracts import WidthQuerySpec
from harvester_slot_index.header_width_index.service import HeaderWidthIndexService
from harvester_slot_index.road_transfer.contracts import RoadTransferConfig
from harvester_slot_index.road_transfer.service import RoadTransferService

from .contracts import (
    FleetSearchRequest,
    FleetSearchResponse,
    RetrieverConfigState,
    ScorerWeights,
    CountyDispatchPolicy,
)
from .dispatch_policy import build_dispatch_features, resolve_effective_policy, effective_road_config
from .fleet_ranker import RawScoredItem, compute_raw_channels, rank_dispatch_candidates


class FleetAvailRetrieverService:
    """Retrieves and calibrates cross-region combine harvester candidates across grid shards.

    The search applies four cross-county dispatch rules on top of the original calibrated
    multi-channel retrieval:

    1. radius queries include compliant neighboring-county shards (distance from the plot);
    2. agronomic rules are always evaluated with the plot county code;
    3. slots that fail an adjacent cross-county road-transfer check are suppressed;
    4. the county-aware policy decides whether a faster-arriving neighbor scope leads.
    """

    def __init__(
        self,
        shard_service: CountyGridShardService,
        width_service: HeaderWidthIndexService,
        defaults_config: dict[str, Any] | None = None,
        initial_config_hash: str = "bootstrap-000000",
        transfer_service: RoadTransferService | None = None,
        dispatch_policy: CountyDispatchPolicy | None = None,
    ) -> None:
        self._shard_service = shard_service
        self._width_service = width_service
        self._defaults_config = defaults_config or {}
        self._weights = ScorerWeights.from_defaults(defaults_config)
        self._policy = dispatch_policy or CountyDispatchPolicy.from_config(defaults_config)
        road_block = self._defaults_config.get("cross_county_dispatch")
        self._transfer_service = transfer_service or RoadTransferService(
            RoadTransferConfig.from_config(road_block if isinstance(road_block, dict) else None)
        )
        self._state = RetrieverConfigState(
            active_epoch=shard_service.active_epoch,
            config_hash=initial_config_hash,
            circuit_open=shard_service.circuit_open,
        )

    @property
    def active_epoch(self) -> str:
        return self._state.active_epoch

    @property
    def active_config_hash(self) -> str:
        return self._state.config_hash

    @property
    def circuit_open(self) -> bool:
        return self._state.circuit_open

    @property
    def dispatch_policy(self) -> CountyDispatchPolicy:
        return self._policy

    @property
    def transfer_service(self) -> RoadTransferService:
        return self._transfer_service

    def sync_epoch_state(self, epoch_id: str, config_hash: str, circuit_open: bool = False) -> str:
        """Broadcast receiver invoked by harvest_epoch_swap on publish/rollback/circuit-break."""
        self._state = RetrieverConfigState(
            active_epoch=epoch_id,
            config_hash=config_hash,
            circuit_open=circuit_open,
        )
        return self._state.config_hash

    def _transfer_audit_for_active_snapshot(self) -> Any:
        """Audit adjacent-shift road transfers across the whole active index snapshot."""
        snapshot = self._shard_service.get_active_snapshot()
        entries = [entry for shard_entries in snapshot.shards.values() for entry in shard_entries]
        return self._transfer_service.audit(entries)

    def search(self, request: FleetSearchRequest) -> FleetSearchResponse:
        """Execute single parcel search with safe empty fallback and config_hash check."""
        mode = (request.fusion_mode or self._weights.fusion_mode).lower()
        if self._state.circuit_open:
            return FleetSearchResponse(
                query_id=request.query_id,
                active_epoch=self._state.active_epoch,
                config_hash=self._state.config_hash,
                fusion_mode=mode,
                total_candidates=0,
                candidates=(),
                degraded=True,
                reason="CIRCUIT_OPEN_FALLBACK",
            )

        req_start_dt, req_end_dt = parse_slot_window(request.window_start, request.window_end)
        policy = resolve_effective_policy(self._policy, request)
        road_config = effective_road_config(policy, self._transfer_service.config)
        neighbor_allowlist = policy.neighbor_allowlist_for(request.county_code)

        shard_hits = self._shard_service.query_candidates(
            lat=request.lat,
            lon=request.lon,
            county_code=request.county_code,
            max_radius_km=request.max_radius_km,
            expected_config_hash=self._state.config_hash,
            include_cross_county=policy.include_neighbor_counties,
            neighbor_county_codes=neighbor_allowlist,
        )

        # Verify same-machine adjacent shifts across the full active snapshot so that a
        # later shift which cannot complete a cross-county road transfer never reaches the
        # candidate list, even when its predecessor does not match this particular query.
        transfer_audit = self._transfer_audit_for_active_snapshot()
        blocked_slot_keys = transfer_audit.blocked_slot_keys

        width_spec = WidthQuerySpec(
            crop=request.crop.lower(),
            county_code=request.county_code,
            preferred_drive=request.preferred_drive.lower() if request.preferred_drive else None,
            min_width_m=request.min_width_m,
            max_width_m=request.max_width_m,
            min_feed_rate_kg_s=request.min_feed_rate_kg_s,
        )

        raw_items: list[RawScoredItem] = []
        for shard_id, entry, dist_km in shard_hits:
            d = entry.delta
            if width_spec.crop not in d.crops:
                continue
            if width_spec.preferred_drive and d.drive_type != width_spec.preferred_drive:
                continue
            if width_spec.min_width_m is not None and d.header_width_m < width_spec.min_width_m:
                continue
            if width_spec.max_width_m is not None and d.header_width_m > width_spec.max_width_m:
                continue
            if width_spec.min_feed_rate_kg_s is not None and d.feed_rate_kg_s < width_spec.min_feed_rate_kg_s:
                continue

            slot_s_dt, slot_e_dt = parse_slot_window(d.window_start, d.window_end)
            if not (slot_s_dt <= req_start_dt and req_end_dt <= slot_e_dt):
                continue

            # Plot-county agronomic arbitration: _rule_applies prefers the query (plot)
            # county over the posting machine's home/operating county, so neighbor
            # machines are judged by the parcel county's safety caps and boosts.
            rule_eval = self._width_service.evaluate_posting(width_spec, entry)
            if not rule_eval.eligible:
                continue

            if (d.machine_id, d.window_start) in blocked_slot_keys:
                continue

            features = build_dispatch_features(
                delta=d,
                request=request,
                policy=policy,
                road_config=road_config,
            )
            raw_items.append(
                compute_raw_channels(
                    shard_id=shard_id,
                    entry=entry,
                    distance_km=dist_km,
                    request=request,
                    rule_result=rule_eval,
                    dispatch=features,
                )
            )

        transfer_dict = transfer_audit.to_dict()
        if not raw_items:
            return FleetSearchResponse(
                query_id=request.query_id,
                active_epoch=self._state.active_epoch,
                config_hash=self._state.config_hash,
                fusion_mode=mode,
                total_candidates=0,
                candidates=(),
                degraded=True,
                reason="NO_ELIGIBLE_CANDIDATES",
                county_order_decision=None,
                dispatch_summary={},
                transfer_audit=transfer_dict,
            )

        ranking = rank_dispatch_candidates(
            raw_items=raw_items,
            weights=self._weights,
            fusion_mode=mode,
            top_k=request.top_k,
            policy=policy,
        )
        return FleetSearchResponse(
            query_id=request.query_id,
            active_epoch=self._state.active_epoch,
            config_hash=self._state.config_hash,
            fusion_mode=mode,
            total_candidates=len(raw_items),
            candidates=ranking.candidates,
            degraded=False,
            reason="OK",
            county_order_decision=ranking.decision,
            dispatch_summary=ranking.summary,
            transfer_audit=transfer_dict,
        )

    def search_batch(self, requests: list[FleetSearchRequest]) -> list[FleetSearchResponse]:
        """Evaluate each request independently so batch=1 and batch=N agree identically."""
        return [self.search(req) for req in requests]
