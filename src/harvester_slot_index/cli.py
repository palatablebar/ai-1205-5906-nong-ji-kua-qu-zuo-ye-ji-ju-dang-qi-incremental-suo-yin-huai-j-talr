"""CLI entrypoint and runtime orchestrator for harvester_slot_index."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from harvester_slot_index.clutch_fault_revert import (
    ClutchFaultRevertService,
    FaultReport,
    FaultTelemetry,
)
from harvester_slot_index.combine_feed_parser import CombineFeedParserService
from harvester_slot_index.core import HarvestWalDB
from harvester_slot_index.county_grid_shard import ConfigHashMismatchError, CountyGridShardService
from harvester_slot_index.fleet_avail_retriever import FleetAvailRetrieverService, FleetSearchRequest
from harvester_slot_index.harvest_epoch_swap import (
    EpochConflictError,
    EpochDescriptor,
    HarvestEpochSwapService,
)
from harvester_slot_index.harvest_sync_audit import HarvestSyncAuditService
from harvester_slot_index.header_width_index import HeaderWidthIndexService
from harvester_slot_index.road_transfer import RoadTransferService
from harvester_slot_index.road_transfer.contracts import iter_slot_deltas


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_json_file(path: str | Path) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def load_runtime_configs(config_dir: str | Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg_root = Path(config_dir or os.environ.get("HARVEST_CONFIG_DIR") or (_project_root() / "configs"))
    defaults_path = cfg_root / "harvester_defaults.json"
    policies_path = cfg_root / "harvester_policies.json"
    defaults = load_json_file(defaults_path) if defaults_path.is_file() else {}
    policies = load_json_file(policies_path) if policies_path.is_file() else {}
    return defaults, policies


class HarvesterIndexRuntime:
    """Wires M1..M7 into a single thread-safe incremental indexing and fault-revert runtime."""

    def __init__(
        self,
        db_path: str | Path,
        config_dir: str | Path | None = None,
    ) -> None:
        self.defaults_config, self.policy_config = load_runtime_configs(config_dir)
        self.wal_db = HarvestWalDB(db_path)
        state = self.wal_db.get_epoch_state()
        init_hash = str(state["config_hash"])

        self.feed_parser = CombineFeedParserService(self.defaults_config)
        self.width_index = HeaderWidthIndexService(self.policy_config)
        self.road_transfer = RoadTransferService(self.defaults_config.get("cross_county_dispatch"))
        self.grid_shard = CountyGridShardService(
            cell_deg=float(self.defaults_config.get("grid_cell_deg", 0.25)),
            initial_config_hash=init_hash,
        )
        self.grid_shard.sync_tombstones(self.wal_db.list_tombstones())

        self.retriever = FleetAvailRetrieverService(
            shard_service=self.grid_shard,
            width_service=self.width_index,
            defaults_config=self.defaults_config,
            initial_config_hash=init_hash,
            transfer_service=self.road_transfer,
        )
        self.audit = HarvestSyncAuditService(self.wal_db, initial_config_hash=init_hash)
        self.epoch_swap = HarvestEpochSwapService(
            wal_db=self.wal_db,
            shard_service=self.grid_shard,
            retriever_service=self.retriever,
            audit_service=self.audit,
        )
        self.fault_revert = ClutchFaultRevertService(
            wal_db=self.wal_db,
            shard_service=self.grid_shard,
            epoch_swap_service=self.epoch_swap,
            audit_service=self.audit,
            policy_config=self.policy_config,
        )

    def publish_feed_payload(
        self,
        payload: dict[str, Any],
        expected_revision: int | None = None,
        mark_healthy: bool = True,
    ) -> dict[str, Any]:
        """Parse feed, verify cross-county transfers, build index, and swap WAL epoch."""
        parsed = self.feed_parser.ingest_feed(payload)

        # Publish-time road gate: for same-machine adjacent shifts crossing counties,
        # verify the road transfer fits the gap before the later shift is published.
        # Chain context includes slots persisted by earlier incremental epochs so that a
        # cross-batch adjacent pair is checked too; only slots in THIS batch can be
        # quarantined here. Duplicate (machine, window) rows from re-publishing an epoch
        # are de-duplicated so identical re-ingests never look like overlapping legs.
        prior_rows = self.wal_db.list_slot_segment_rows()
        prior_deltas = iter_slot_deltas(prior_rows)
        combined_chain: list[Any] = []
        seen_slot_keys: set[tuple[str, str, str]] = set()
        for slot in [*prior_deltas, *parsed.accepted]:
            key = (slot.machine_id, slot.window_start, slot.window_end)
            if key in seen_slot_keys:
                continue
            seen_slot_keys.add(key)
            combined_chain.append(slot)

        transfer_audit = self.road_transfer.audit(combined_chain)
        transfer_report = transfer_audit.to_dict()
        current_batch_keys = {(d.machine_id, d.window_start) for d in parsed.accepted}
        blocked_current_keys = transfer_audit.blocked_slot_keys & current_batch_keys
        blocked_legs = [
            leg for leg in transfer_audit.blocked_legs if leg.blocked_slot_key in blocked_current_keys
        ]
        publishable_deltas = tuple(
            d
            for d in parsed.accepted
            if (d.machine_id, d.window_start) not in blocked_current_keys
        )
        blocked_preview = [
            {
                "machine_id": leg.machine_id,
                "window_start": leg.next_window_start,
                "window_end": leg.next_window_end,
                "from_county": leg.prev_county_code,
                "to_county": leg.next_county_code,
                "gap_minutes": leg.gap_minutes,
                "required_minutes": leg.required_minutes,
                "reason_code": leg.reason_code,
                "detail": leg.detail,
            }
            for leg in blocked_legs
        ]

        segment = self.width_index.build_segment(parsed.epoch_id, publishable_deltas)
        config_hash = self.epoch_swap.derive_config_hash(
            self.defaults_config,
            self.policy_config,
            parsed.epoch_id,
        )
        snapshot = self.grid_shard.stage_segment(segment, config_hash=config_hash)
        shard_rows = self.grid_shard.export_shard_rows(parsed.epoch_id)
        descriptor = EpochDescriptor(
            epoch_id=parsed.epoch_id,
            config_hash=config_hash,
            posting_count=snapshot.total_postings,
            shard_count=len(snapshot.shards),
            suppressed_tombstones=snapshot.suppressed_by_tombstone,
            note=(
                f"Ingested {len(parsed.accepted)} slots, rejected {len(parsed.rejected)}, "
                f"transfer-blocked {len(blocked_current_keys)}"
            ),
        )
        swap_result = self.epoch_swap.publish_epoch(
            descriptor=descriptor,
            expected_revision=expected_revision,
            shard_rows=shard_rows,
            mark_healthy=mark_healthy,
        )
        return {
            "epoch_id": parsed.epoch_id,
            "accepted_count": len(parsed.accepted),
            "published_count": len(publishable_deltas),
            "rejected_count": len(parsed.rejected),
            "deduplicated_count": parsed.deduplicated_count,
            "transfer_check": transfer_report,
            "transfer_blocked_count": len(blocked_current_keys),
            "transfer_blocked_slots": blocked_preview,
            "rejected": [
                {
                    "index": r.index,
                    "machine_id": r.machine_id,
                    "error_code": r.error_code,
                    "reason": r.reason,
                }
                for r in parsed.rejected
            ],
            "swap": swap_result.to_dict(),
        }

    def revert_fault_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Execute clutch/hydraulic fault withdrawal, permanent tombstone, and epoch rollback."""
        raw_tel = payload.get("telemetry")
        telemetry = None
        if isinstance(raw_tel, dict):
            telemetry = FaultTelemetry(
                clutch_slip_ratio=float(raw_tel.get("clutch_slip_ratio", 0.0)),
                hydraulic_pressure_mpa=float(raw_tel.get("hydraulic_pressure_mpa", 16.0)),
                gearbox_vibration_mm_s=float(raw_tel.get("gearbox_vibration_mm_s", 3.2)),
            )
        report = FaultReport(
            machine_id=str(payload["machine_id"]),
            fault_code=str(payload["fault_code"]),
            reason=str(payload.get("reason", "Field mechanical fault report")),
            telemetry=telemetry,
            trigger_epoch_rollback=bool(payload.get("trigger_epoch_rollback", True)),
        )
        order = self.fault_revert.revert_machine(report)
        return order.to_dict()

    def search_fleet_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run single or batch parcel search against active epoch shards."""
        if "requests" in payload and isinstance(payload["requests"], list):
            reqs = [self._parse_search_request(item, idx) for idx, item in enumerate(payload["requests"])]
            responses = self.retriever.search_batch(reqs)
            return {
                "batch_size": len(responses),
                "results": [resp.to_dict() for resp in responses],
            }
        req = self._parse_search_request(payload, 0)
        return self.retriever.search(req).to_dict()

    @staticmethod
    def _parse_search_request(item: dict[str, Any], idx: int) -> FleetSearchRequest:
        return FleetSearchRequest(
            query_id=str(item.get("query_id") or f"q-{idx}"),
            crop=str(item["crop"]),
            lat=float(item["lat"]),
            lon=float(item["lon"]),
            window_start=str(item["window_start"]),
            window_end=str(item["window_end"]),
            county_code=str(item["county_code"]) if item.get("county_code") else None,
            preferred_drive=str(item["preferred_drive"]) if item.get("preferred_drive") else None,
            min_width_m=float(item["min_width_m"]) if item.get("min_width_m") is not None else None,
            max_width_m=float(item["max_width_m"]) if item.get("max_width_m") is not None else None,
            min_feed_rate_kg_s=(
                float(item["min_feed_rate_kg_s"]) if item.get("min_feed_rate_kg_s") is not None else None
            ),
            max_radius_km=float(item.get("max_radius_km", 180.0)),
            top_k=int(item.get("top_k", 5)),
            fusion_mode=str(item["fusion_mode"]) if item.get("fusion_mode") else None,
            include_neighbor_counties=(
                bool(item["include_neighbor_counties"])
                if item.get("include_neighbor_counties") is not None
                else None
            ),
            ranking_mode=str(item["ranking_mode"]) if item.get("ranking_mode") else None,
            neighbor_overtake_eta_advantage_minutes=(
                float(item["neighbor_overtake_eta_advantage_minutes"])
                if item.get("neighbor_overtake_eta_advantage_minutes") is not None
                else None
            ),
            road_speed_kmh=float(item["road_speed_kmh"]) if item.get("road_speed_kmh") is not None else None,
            road_detour_factor=(
                float(item["road_detour_factor"]) if item.get("road_detour_factor") is not None else None
            ),
            arrive_by=str(item["arrive_by"]) if item.get("arrive_by") else None,
            dispatch_at=str(item["dispatch_at"]) if item.get("dispatch_at") else None,
        )


def run_demo_workflow() -> dict[str, Any]:
    """Execute end-to-end happy-path demo on sample_data fixtures."""
    sample_dir = _project_root() / "sample_data"
    with tempfile.TemporaryDirectory(prefix="harvester-demo-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        runtime = HarvesterIndexRuntime(tmp_path / "demo_wal.db")
        pool_res = runtime.publish_feed_payload(
            load_json_file(sample_dir / "harvester_fleet_pool.json"),
            mark_healthy=True,
        )
        delta_res = runtime.publish_feed_payload(
            load_json_file(sample_dir / "county_slot_deltas.json"),
            mark_healthy=False,
        )
        search_res = runtime.search_fleet_payload(
            {
                "query_id": "demo-rice-sheyang",
                "crop": "rice",
                "county_code": "320924",
                "lat": 33.78,
                "lon": 120.26,
                "window_start": "2026-06-05T08:00:00+00:00",
                "window_end": "2026-06-05T12:00:00+00:00",
                "top_k": 3,
            }
        )
        revert_res = runtime.revert_fault_payload(
            {
                "machine_id": "HV-3209-009",
                "fault_code": "CLUTCH_SLIP_CRITICAL",
                "reason": "Threshing clutch slip exceeded 0.42 during paddy harvest",
                "telemetry": {"clutch_slip_ratio": 0.44, "hydraulic_pressure_mpa": 14.2},
            }
        )
        audit_summary = runtime.audit.export_audit_snapshot(tmp_path / "audit_snapshot.json")
        return {
            "mode": "demo",
            "wal_journal_mode": runtime.wal_db.get_journal_mode(),
            "initial_publish": pool_res,
            "delta_publish": delta_res,
            "search_before_revert": search_res,
            "fault_revert": revert_res,
            "synced_config_hash": {
                "county_grid_shard": runtime.grid_shard.active_config_hash,
                "fleet_avail_retriever": runtime.retriever.active_config_hash,
                "harvest_sync_audit": runtime.audit.active_config_hash,
            },
            "audit_export": {
                "record_count": audit_summary.record_count,
                "snapshot_digest": audit_summary.snapshot_digest,
            },
        }


def run_degraded_workflow() -> dict[str, Any]:
    """Execute degraded edge-case path covering dirty feed, empty search, and WAL conflicts."""
    sample_dir = _project_root() / "sample_data"
    with tempfile.TemporaryDirectory(prefix="harvester-degraded-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        runtime = HarvesterIndexRuntime(tmp_path / "degraded_wal.db")
        dirty_res = runtime.publish_feed_payload(
            load_json_file(sample_dir / "dirty_harvester_events.json"),
            mark_healthy=True,
        )
        empty_search = runtime.search_fleet_payload(
            {
                "query_id": "degraded-empty-county",
                "crop": "soybean",
                "county_code": "999999",
                "lat": 36.2,
                "lon": 116.8,
                "window_start": "2026-06-05T08:00:00+00:00",
                "window_end": "2026-06-05T11:00:00+00:00",
            }
        )
        lock_conflict_caught = False
        try:
            runtime.publish_feed_payload(
                load_json_file(sample_dir / "county_slot_deltas.json"),
                expected_revision=0,
            )
        except EpochConflictError:
            lock_conflict_caught = True

        stale_hash_caught = False
        try:
            runtime.grid_shard.query_candidates(
                lat=36.2,
                lon=116.8,
                expected_config_hash="stale-000000",
            )
        except ConfigHashMismatchError:
            stale_hash_caught = True

        return {
            "mode": "degraded",
            "dirty_feed_result": dirty_res,
            "empty_candidate_search": empty_search,
            "optimistic_lock_conflict_caught": lock_conflict_caught,
            "stale_config_hash_caught": stale_hash_caught,
        }


def run_urgent_dispatch_workflow() -> dict[str, Any]:
    """Demonstrate cross-county radius retrieval, plot-county agronomy, transfer gate, and overtaking."""
    sample_dir = _project_root() / "sample_data"
    scenario_path = sample_dir / "urgent_cross_county_dispatch.json"
    scenario_payload = load_json_file(scenario_path)
    scenario = scenario_payload.get("scenario") or {}

    with tempfile.TemporaryDirectory(prefix="harvester-urgent-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        runtime = HarvesterIndexRuntime(tmp_path / "urgent_wal.db")
        publish_res = runtime.publish_feed_payload(scenario_payload, mark_healthy=True)

        search_reports: list[dict[str, Any]] = []
        for request_item in scenario.get("searches", []):
            report = runtime.search_fleet_payload(request_item)
            search_reports.append(
                {
                    "query_id": report.get("query_id"),
                    "degraded": report.get("degraded"),
                    "reason": report.get("reason"),
                    "total_candidates": report.get("total_candidates"),
                    "county_order_decision": report.get("county_order_decision"),
                    "dispatch_summary": report.get("dispatch_summary"),
                    "candidate_order": [
                        {
                            "rank": idx + 1,
                            "machine_id": c["machine_id"],
                            "window_start": c["window_start"],
                            "county_code": c["county_code"],
                            "county_scope": c["county_scope"],
                            "distance_km": c["distance_km"],
                            "road_distance_km": c["road_distance_km"],
                            "eta_minutes": c["eta_minutes"],
                            "fused_score": c["fused_score"],
                            "applied_rules": c["applied_rules"],
                        }
                        for idx, c in enumerate(report.get("candidates", []))
                    ],
                }
            )

        # Explicit assertions baked into the demo so the workflow self-verifies the spec.
        r180 = next(r for r in search_reports if r["query_id"] == "urgent-r180-neighbor-overtake")
        ids_r180 = [c["machine_id"] for c in r180["candidate_order"]]
        r30 = next(r for r in search_reports if r["query_id"] == "urgent-r30-neighbors-only")
        r_threshold = next(
            r for r in search_reports if r["query_id"] == "urgent-r180-high-threshold-local-first"
        )
        checks = {
            "wide_neighbor_rejected_by_plot_county_cap": all(
                c["machine_id"] != "HV-411481-WIDE-BANNED"
                for r in search_reports
                for c in r["candidate_order"]
            ),
            "infeasible_cross_county_shift_absent": all(
                not (c["machine_id"] == "HV-TRANSFER-BAD" and c["window_start"] == "2026-06-07T06:30:00+00:00")
                for r in search_reports
                for c in r["candidate_order"]
            ),
            "publish_transfer_blocked_bad_shift": publish_res["transfer_blocked_count"] >= 1
            and any(
                slot["machine_id"] == "HV-TRANSFER-BAD"
                and slot["window_start"] == "2026-06-07T06:30:00+00:00"
                for slot in publish_res["transfer_blocked_slots"]
            ),
            "fast_neighbor_leads_at_default_threshold": (
                r180["county_order_decision"] == "NEIGHBOR_FIRST"
                and ids_r180
                and r180["candidate_order"][0]["county_scope"] == "neighbor"
            ),
            "high_threshold_restores_local_first": (
                r_threshold["county_order_decision"] == "LOCAL_FIRST"
                and r_threshold["candidate_order"][0]["county_scope"] == "local"
            ),
            "radius_30_returns_only_nearby_neighbors": (
                r30["county_order_decision"] == "NEIGHBOR_ONLY"
                and all(c["county_scope"] == "neighbor" for c in r30["candidate_order"])
            ),
        }
        return {
            "mode": "urgent-dispatch",
            "scenario_title": scenario.get("title", ""),
            "publish": {
                "epoch_id": publish_res["epoch_id"],
                "accepted_count": publish_res["accepted_count"],
                "published_count": publish_res["published_count"],
                "transfer_blocked_count": publish_res["transfer_blocked_count"],
                "transfer_check": publish_res["transfer_check"],
            },
            "searches": search_reports,
            "self_checks": checks,
            "all_checks_passed": all(checks.values()),
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="harvester-slot-index",
        description="Cross-region combine harvester slot index and fault revert CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full incremental index, search, and fault-revert demo")
    sub.add_parser("degraded", help="Run degraded edge-case validation workflow")
    sub.add_parser(
        "urgent-dispatch",
        help="Run cross-county urgent harvest dispatch scenario (transfer gate + neighbor overtaking)",
    )

    pub = sub.add_parser("publish-feed", help="Ingest a harvester slot delta feed JSON file")
    pub.add_argument("--feed", required=True, help="Path to feed JSON payload")
    pub.add_argument("--db", default=os.environ.get("HARVEST_DB_PATH", "var/harvester_index.db"))
    pub.add_argument("--staging", action="store_true", help="Publish without advancing healthy_epoch")

    rev = sub.add_parser("revert-fault", help="Withdraw a faulty machine and roll back epoch")
    rev.add_argument("--machine-id", required=True, help="Target harvester machine_id")
    rev.add_argument("--fault-code", required=True, help="Fault code (e.g., CLUTCH_SLIP_CRITICAL)")
    rev.add_argument("--reason", default="CLI mechanical fault withdrawal")
    rev.add_argument("--db", default=os.environ.get("HARVEST_DB_PATH", "var/harvester_index.db"))
    rev.add_argument("--no-rollback", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.command == "demo":
        out = run_demo_workflow()
    elif args.command == "degraded":
        out = run_degraded_workflow()
    elif args.command == "urgent-dispatch":
        out = run_urgent_dispatch_workflow()
    elif args.command == "publish-feed":
        runtime = HarvesterIndexRuntime(args.db)
        out = runtime.publish_feed_payload(
            load_json_file(args.feed),
            mark_healthy=not args.staging,
        )
    elif args.command == "revert-fault":
        runtime = HarvesterIndexRuntime(args.db)
        out = runtime.revert_fault_payload(
            {
                "machine_id": args.machine_id,
                "fault_code": args.fault_code,
                "reason": args.reason,
                "trigger_epoch_rollback": not args.no_rollback,
            }
        )
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
