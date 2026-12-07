"""Feature tests for cross-county urgent harvest dispatch.

Covers the four acceptance clauses of the task spec:

1. radius search returns compliant neighboring-county machines (distance from the plot);
2. neighbor machines are adjudicated by the PLOT county's agronomic rules;
3. same-machine adjacent cross-county shifts are road-transfer verified before publish and
   infeasible later shifts never appear in retrieval;
4. the retrieval explicitly decides when a faster-arriving neighbor scope ranks ahead,
   while the local scope's ordering stays stable across radius expansion.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from harvester_slot_index.cli import HarvesterIndexRuntime, run_urgent_dispatch_workflow
from harvester_slot_index.combine_feed_parser.contracts import HarvestSlotDelta
from harvester_slot_index.county_grid_shard import CountyGridShardService
from harvester_slot_index.county_grid_shard.contracts import haversine_km
from harvester_slot_index.fleet_avail_retriever import (
    CountyDispatchPolicy,
    FleetAvailRetrieverService,
    FleetSearchRequest,
)
from harvester_slot_index.fleet_avail_retriever.fleet_ranker import (
    compute_raw_channels,
    rank_candidates_isolated,
)
from harvester_slot_index.header_width_index import HeaderWidthIndexService, WidthQuerySpec
from harvester_slot_index.road_transfer import (
    ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE,
    RoadTransferConfig,
    RoadTransferService,
    estimate_road_route,
    audit_transfer_chains,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULTS_PATH = PROJECT_ROOT / "configs" / "harvester_defaults.json"
POLICY_PATH = PROJECT_ROOT / "configs" / "harvester_policies.json"
SCENARIO_PATH = PROJECT_ROOT / "sample_data" / "urgent_cross_county_dispatch.json"


def make_delta(
    machine_id: str,
    lat: float,
    lon: float,
    *,
    county: str = "411481",
    width: float = 4.0,
    feed: float = 9.0,
    reliability: float = 0.95,
    drive: str = "wheeled",
    crops: tuple[str, ...] = ("wheat",),
    window_start: str = "2026-06-07T05:00:00+00:00",
    window_end: str = "2026-06-07T18:00:00+00:00",
    seq_no: int = 1,
) -> HarvestSlotDelta:
    return HarvestSlotDelta(
        machine_id=machine_id,
        model="Test-Harvester",
        operator_team="Test-Unit",
        drive_type=drive,
        header_width_m=width,
        feed_rate_kg_s=feed,
        crops=crops,
        county_code=county,
        lat=lat,
        lon=lon,
        reliability_score=reliability,
        seq_no=seq_no,
        window_start=window_start,
        window_end=window_end,
    )


class CrossCountyRetrieverHarness:
    """Wire a retriever over an in-memory shard segment built from the given deltas."""

    def __init__(self, deltas: list[HarvestSlotDelta], defaults: dict | None = None) -> None:
        self.defaults = defaults if defaults is not None else json.loads(DEFAULTS_PATH.read_text("utf-8"))
        self.policies = json.loads(POLICY_PATH.read_text("utf-8"))
        self.width_svc = HeaderWidthIndexService(self.policies)
        self.shard_svc = CountyGridShardService(cell_deg=0.25, initial_config_hash="hash-cc-1")
        self.retriever = FleetAvailRetrieverService(
            shard_service=self.shard_svc,
            width_service=self.width_svc,
            defaults_config=self.defaults,
            initial_config_hash="hash-cc-1",
        )
        seg = self.width_svc.build_segment("epoch-cc-1", deltas)
        self.shard_svc.stage_segment(seg, config_hash="hash-cc-1")
        self.shard_svc.activate_epoch("epoch-cc-1", config_hash="hash-cc-1")
        self.retriever.sync_epoch_state("epoch-cc-1", "hash-cc-1", circuit_open=False)

    def search(self, **kwargs) -> object:
        kwargs.setdefault("query_id", "q-cc")
        kwargs.setdefault("crop", "wheat")
        kwargs.setdefault("lat", 33.93)
        kwargs.setdefault("lon", 116.45)
        kwargs.setdefault("county_code", "411481")
        kwargs.setdefault("window_start", "2026-06-07T07:00:00+00:00")
        kwargs.setdefault("window_end", "2026-06-07T11:00:00+00:00")
        return self.retriever.search(FleetSearchRequest(**kwargs))


class TestNeighborCountiesInRadiusSearch(unittest.TestCase):
    """Clause 1: compliant neighbor-county machines are reachable by radius."""

    def test_shard_query_opt_in_includes_neighbor_county_with_plot_distance(self) -> None:
        deltas = [
            make_delta("HV-LOCAL", 33.930, 116.450, county="411481"),
            make_delta("HV-NEIGHBOR", 33.990, 116.510, county="341202"),
        ]
        harness = CrossCountyRetrieverHarness(deltas)
        strict = harness.shard_svc.query_candidates(
            lat=33.93, lon=116.45, county_code="411481", max_radius_km=50.0
        )
        self.assertEqual([e.delta.machine_id for _, e, _ in strict], ["HV-LOCAL"])

        expanded = harness.shard_svc.query_candidates(
            lat=33.93,
            lon=116.45,
            county_code="411481",
            max_radius_km=50.0,
            include_cross_county=True,
        )
        ids = [e.delta.machine_id for _, e, _ in expanded]
        self.assertIn("HV-LOCAL", ids)
        self.assertIn("HV-NEIGHBOR", ids)
        neighbor_row = next(row for row in expanded if row[1].delta.machine_id == "HV-NEIGHBOR")
        # Distance is measured from the plot (query point), not from the machine county seat.
        expected_dist = haversine_km(33.93, 116.45, 33.990, 116.510)
        self.assertAlmostEqual(neighbor_row[2], round(expected_dist, 4), places=3)

    def test_neighbor_allowlist_restricts_cross_county_shards(self) -> None:
        deltas = [
            make_delta("HV-N1", 33.990, 116.510, county="341202"),
            make_delta("HV-N2", 34.050, 116.600, county="320924"),
        ]
        harness = CrossCountyRetrieverHarness(deltas)
        hits = harness.shard_svc.query_candidates(
            lat=33.93,
            lon=116.45,
            county_code="411481",
            max_radius_km=200.0,
            include_cross_county=True,
            neighbor_county_codes=frozenset({"341202"}),
        )
        self.assertEqual([e.delta.machine_id for _, e, _ in hits], ["HV-N1"])

    def test_retriever_returns_neighbor_by_default_and_can_opt_out(self) -> None:
        deltas = [
            make_delta("HV-LOCAL", 33.930, 116.450, county="411481"),
            make_delta("HV-NEIGHBOR", 33.990, 116.510, county="341202", width=4.2),
        ]
        harness = CrossCountyRetrieverHarness(deltas)

        resp = harness.search(max_radius_km=50.0)
        self.assertFalse(resp.degraded)
        self.assertEqual(resp.total_candidates, 2)
        by_id = {c.machine_id: c for c in resp.candidates}
        self.assertIn("HV-NEIGHBOR", by_id)
        neighbor = by_id["HV-NEIGHBOR"]
        self.assertEqual(neighbor.county_code, "341202")
        self.assertEqual(neighbor.county_scope, "neighbor")
        self.assertFalse(neighbor.is_local_county)
        self.assertGreater(neighbor.eta_minutes, 0.0)
        # Plot-centric haversine distance is exposed on the candidate.
        expected_dist = haversine_km(33.93, 116.45, 33.990, 116.510)
        self.assertAlmostEqual(neighbor.distance_km, round(expected_dist, 4), places=3)

        strict_resp = harness.search(max_radius_km=50.0, include_neighbor_counties=False)
        self.assertEqual([c.machine_id for c in strict_resp.candidates], ["HV-LOCAL"])


class TestPlotCountyAgronomicAdjudication(unittest.TestCase):
    """Clause 2: neighbor machines are judged by the plot county's agronomic rules."""

    def test_wide_neighbor_rejected_by_plot_county_terrace_cap(self) -> None:
        # Plain county 411481 has no width cap (and boosts >=5m wheat headers), while
        # plot county 370983 caps headers at 4.8m via R-TERRACE-WIDTH-CAP.
        wide_neighbor = make_delta(
            "HV-WIDE-PLAIN", 36.160, 116.720, county="411481", width=5.4, feed=10.0
        )
        harness = CrossCountyRetrieverHarness(
            [wide_neighbor],
            defaults=json.loads(DEFAULTS_PATH.read_text("utf-8")),
        )

        plot_capped = harness.search(
            query_id="q-plot-370983",
            lat=36.10,
            lon=116.70,
            county_code="370983",
            max_radius_km=50.0,
        )
        self.assertTrue(plot_capped.degraded)
        self.assertEqual(plot_capped.reason, "NO_ELIGIBLE_CANDIDATES")
        self.assertEqual(plot_capped.candidates, ())

        # Same machine, same coordinates: querying under its own plain county passes the
        # cap-free regime and even earns the wheat wide-header boost.
        plain = harness.search(
            query_id="q-plot-411481",
            lat=36.10,
            lon=116.70,
            county_code="411481",
            max_radius_km=50.0,
        )
        self.assertFalse(plain.degraded)
        self.assertEqual([c.machine_id for c in plain.candidates], ["HV-WIDE-PLAIN"])
        cand = plain.candidates[0]
        self.assertIn("R-WHEAT-WIDE-BOOST", cand.applied_rules)
        self.assertNotIn("R-TERRACE-WIDTH-CAP", cand.applied_rules)


class TestRoadTransferGate(unittest.TestCase):
    """Clause 3: adjacent cross-county shifts must pass a road transfer check."""

    def test_feasible_adjacent_cross_county_pair_passes(self) -> None:
        chain = [
            make_delta(
                "HV-OK", 36.100, 116.700, county="370983", seq_no=1,
                window_start="2026-06-07T00:00:00+00:00",
                window_end="2026-06-07T04:00:00+00:00",
            ),
            make_delta(
                "HV-OK", 36.160, 116.720, county="410327", seq_no=2,
                window_start="2026-06-07T05:00:00+00:00",
                window_end="2026-06-07T13:00:00+00:00",
            ),
        ]
        audit = audit_transfer_chains(chain, RoadTransferConfig())
        self.assertEqual(audit.cross_county_pair_count, 1)
        self.assertEqual(len(audit.blocked_legs), 0)
        self.assertTrue(audit.legs[0].feasible)
        self.assertEqual(audit.legs[0].reason_code, "TRANSFER_OK")

    def test_tight_cross_county_gap_with_far_locations_blocks_later_shift(self) -> None:
        chain = [
            make_delta(
                "HV-BAD", 33.935, 116.458, county="411481", seq_no=1,
                window_start="2026-06-07T02:00:00+00:00",
                window_end="2026-06-07T06:00:00+00:00",
            ),
            make_delta(
                "HV-BAD", 36.100, 116.700, county="370983", seq_no=2, width=4.0,
                window_start="2026-06-07T06:30:00+00:00",
                window_end="2026-06-07T12:30:00+00:00",
            ),
        ]
        service = RoadTransferService(RoadTransferConfig())
        feasible, audit = service.split_feasible(chain)
        self.assertEqual(len(audit.blocked_legs), 1)
        leg = audit.blocked_legs[0]
        self.assertEqual(leg.reason_code, ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE)
        self.assertTrue(leg.cross_county)
        self.assertLess(leg.gap_minutes, leg.required_minutes)
        # Only the later shift is quarantined; the predecessor remains publishable.
        self.assertEqual([d.window_start for d in feasible], ["2026-06-07T02:00:00+00:00"])
        self.assertIn(("HV-BAD", "2026-06-07T06:30:00+00:00"), audit.blocked_slot_keys)

    def test_explicit_county_pair_route_overrides_road_time(self) -> None:
        cfg = RoadTransferConfig.from_config(
            {
                "road_speed_kmh": 40.0,
                "county_pair_routes": [
                    {"from_county": "370983", "to_county": "410327", "travel_minutes": 200.0}
                ],
            }
        )
        estimate = estimate_road_route(
            36.10, 116.70, 36.16, 116.72, cfg, county_a="370983", county_b="410327"
        )
        self.assertEqual(estimate.source, "route_override")
        self.assertAlmostEqual(estimate.travel_minutes, 200.0)

        chain = [
            make_delta(
                "HV-ROUTE", 36.100, 116.700, county="370983",
                window_start="2026-06-07T00:00:00+00:00",
                window_end="2026-06-07T04:00:00+00:00",
            ),
            make_delta(
                "HV-ROUTE", 36.160, 116.720, county="410327",
                window_start="2026-06-07T04:30:00+00:00",
                window_end="2026-06-07T10:00:00+00:00",
            ),
        ]
        audit = audit_transfer_chains(chain, cfg)
        self.assertFalse(audit.legs[0].feasible)
        self.assertEqual(audit.blocked_legs[0].reason_code, ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE)

    def test_same_county_adjacent_leg_not_gated_by_default(self) -> None:
        chain = [
            make_delta(
                "HV-SAME", 36.100, 116.700, county="370983",
                window_start="2026-06-07T00:00:00+00:00",
                window_end="2026-06-07T02:00:00+00:00",
            ),
            make_delta(
                "HV-SAME", 36.900, 117.500, county="370983",
                window_start="2026-06-07T02:01:00+00:00",
                window_end="2026-06-07T08:00:00+00:00",
            ),
        ]
        audit = audit_transfer_chains(chain, RoadTransferConfig())
        self.assertFalse(audit.legs[0].cross_county)
        self.assertTrue(audit.legs[0].feasible)

    def test_search_side_gate_suppresses_unreachable_later_shift(self) -> None:
        # The later shift sits AT the plot (so the radius query returns it) but its
        # predecessor shift is ~240 km away with only a 30-minute gap.
        chain_bad = [
            make_delta(
                "HV-CHAIN-BAD", 33.935, 116.458, county="411481", seq_no=1,
                window_start="2026-06-07T02:00:00+00:00",
                window_end="2026-06-07T06:00:00+00:00",
            ),
            make_delta(
                "HV-CHAIN-BAD", 36.100, 116.700, county="370983", seq_no=2, width=4.0,
                window_start="2026-06-07T06:30:00+00:00",
                window_end="2026-06-07T12:30:00+00:00",
            ),
        ]
        clean = make_delta(
            "HV-CLEAN", 36.105, 116.705, county="370983", width=4.4, reliability=0.96,
            window_start="2026-06-07T06:00:00+00:00",
            window_end="2026-06-07T14:00:00+00:00",
        )
        harness = CrossCountyRetrieverHarness(chain_bad + [clean])
        resp = harness.search(
            query_id="q-transfer-gate",
            lat=36.10,
            lon=116.70,
            county_code="370983",
            window_start="2026-06-07T08:00:00+00:00",
            window_end="2026-06-07T12:00:00+00:00",
            max_radius_km=180.0,
        )
        ids = [c.machine_id for c in resp.candidates]
        self.assertNotIn("HV-CHAIN-BAD", ids)
        self.assertIn("HV-CLEAN", ids)
        assert resp.transfer_audit is not None
        self.assertEqual(resp.transfer_audit["blocked_count"], 1)
        self.assertEqual(
            resp.transfer_audit["blocked_slots"][0]["reason_code"],
            ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE,
        )


class TestCountyAwareOvertakingRanking(unittest.TestCase):
    """Clause 4: explicit neighbor-overtake decision and radius-stable local ordering."""

    def _fast_neighbor_pool(self) -> list[HarvestSlotDelta]:
        return [
            # Local machine ~52 km from the plot -> road ETA ~102 min.
            make_delta(
                "HV-LOCAL-SLOW", 34.300, 116.800, county="411481", width=4.0, feed=9.0,
                reliability=0.95,
            ),
            # Neighbor machine ~7 km from the plot -> road ETA ~14 min.
            make_delta(
                "HV-NEIGHBOR-FAST", 33.980, 116.500, county="341202", width=4.0, feed=9.0,
                reliability=0.95,
            ),
        ]

    def test_faster_neighbor_ranks_ahead_by_default_policy(self) -> None:
        harness = CrossCountyRetrieverHarness(self._fast_neighbor_pool())
        resp = harness.search(max_radius_km=180.0, top_k=5)
        self.assertEqual(resp.county_order_decision, "NEIGHBOR_FIRST")
        self.assertEqual(resp.candidates[0].machine_id, "HV-NEIGHBOR-FAST")
        self.assertEqual(resp.candidates[0].county_scope, "neighbor")
        self.assertLess(resp.candidates[0].eta_minutes, resp.candidates[1].eta_minutes)
        self.assertGreater(resp.dispatch_summary["neighbor_eta_advantage_minutes"], 50.0)
        self.assertEqual(resp.dispatch_summary["overtake_rule"], "eta_advantage_threshold")

    def test_high_eta_advantage_threshold_keeps_local_first(self) -> None:
        harness = CrossCountyRetrieverHarness(self._fast_neighbor_pool())
        resp = harness.search(
            max_radius_km=180.0,
            top_k=5,
            neighbor_overtake_eta_advantage_minutes=120.0,
        )
        self.assertEqual(resp.county_order_decision, "LOCAL_FIRST")
        self.assertEqual(resp.candidates[0].machine_id, "HV-LOCAL-SLOW")

    def test_legacy_mixed_mode_reproduces_single_pool_ranking_path(self) -> None:
        harness = CrossCountyRetrieverHarness(self._fast_neighbor_pool())
        resp = harness.search(max_radius_km=180.0, ranking_mode="legacy_mixed")
        self.assertEqual(resp.county_order_decision, "LEGACY_MIXED")

        # The legacy single-pool ranker remains directly callable and calibrates the
        # whole pool together (county bonus still lives in the spatial raw channel).
        req = FleetSearchRequest(
            query_id="q-direct-legacy", crop="wheat", lat=33.93, lon=116.45,
            county_code="411481",
            window_start="2026-06-07T07:00:00+00:00",
            window_end="2026-06-07T11:00:00+00:00",
            max_radius_km=180.0,
        )
        spec = WidthQuerySpec(crop="wheat", county_code="411481")
        raw = []
        for shard_id, entry, dist in harness.shard_svc.query_candidates(
            lat=33.93,
            lon=116.45,
            county_code="411481",
            max_radius_km=180.0,
            include_cross_county=True,
        ):
            eval_result = harness.width_svc.evaluate_posting(spec, entry)
            if eval_result.eligible:
                raw.append(
                    compute_raw_channels(
                        shard_id=shard_id,
                        entry=entry,
                        distance_km=dist,
                        request=req,
                        rule_result=eval_result,
                    )
                )
        ranked = rank_candidates_isolated(raw, harness.retriever._weights, "zscore", 5)  # noqa: SLF001
        self.assertEqual(len(ranked), 2)
        self.assertTrue(all(c.fused_score == c.fused_score for c in ranked))

    def test_local_order_is_stable_when_radius_expands_to_include_neighbors(self) -> None:
        deltas = [
            # Strong local A: closest, widest, heaviest, most reliable -> wins every channel.
            make_delta(
                "HV-LOCAL-A", 33.940, 116.460, county="411481", width=6.0, feed=12.0,
                reliability=0.98,
            ),
            # Local B: farther, narrower, lighter, less reliable.
            make_delta(
                "HV-LOCAL-B", 34.100, 116.600, county="411481", width=3.4, feed=8.0,
                reliability=0.85,
            ),
            # Far neighbor only enters at the expanded radius (~101 km from plot).
            make_delta(
                "HV-NEIGHBOR-X", 34.600, 117.200, county="341202", width=4.0, feed=9.0,
                reliability=0.95,
            ),
        ]
        harness = CrossCountyRetrieverHarness(deltas)

        small = harness.search(max_radius_km=40.0, top_k=10)
        self.assertEqual(small.county_order_decision, "LOCAL_ONLY")
        self.assertEqual([c.machine_id for c in small.candidates], ["HV-LOCAL-A", "HV-LOCAL-B"])
        local_dicts_small = [c.to_dict() for c in small.candidates]

        large = harness.search(max_radius_km=180.0, top_k=10)
        self.assertEqual(large.county_order_decision, "LOCAL_FIRST")
        local_dicts_large = [c.to_dict() for c in large.candidates if c.is_local_county]
        self.assertEqual(
            [c["machine_id"] for c in local_dicts_large],
            ["HV-LOCAL-A", "HV-LOCAL-B"],
        )
        # Scope-local calibration makes the already-known local candidates byte-identical
        # across the radius expansion (scores, calibrated channels, probabilities).
        self.assertEqual(local_dicts_large, local_dicts_small)
        self.assertEqual(
            [c.machine_id for c in large.candidates],
            ["HV-LOCAL-A", "HV-LOCAL-B", "HV-NEIGHBOR-X"],
        )

    def test_deadline_gap_can_promote_on_time_neighbor(self) -> None:
        """When ETA advantage is below the threshold, the on-time gate can still flip order."""
        harness = CrossCountyRetrieverHarness(self._fast_neighbor_pool())
        resp = harness.search(
            max_radius_km=180.0,
            top_k=5,
            neighbor_overtake_eta_advantage_minutes=120.0,
            dispatch_at="2026-06-07T06:00:00+00:00",
            arrive_by="2026-06-07T07:00:00+00:00",
        )
        self.assertEqual(resp.county_order_decision, "NEIGHBOR_FIRST")
        self.assertEqual(resp.dispatch_summary["overtake_rule"], "neighbor_on_time_vs_local_late")
        self.assertEqual(resp.candidates[0].machine_id, "HV-NEIGHBOR-FAST")
        by_id = {c.machine_id: c for c in resp.candidates}
        self.assertTrue(by_id["HV-NEIGHBOR-FAST"].arrival_on_time)
        self.assertFalse(by_id["HV-LOCAL-SLOW"].arrival_on_time)

    def test_batch_one_matches_batch_n_with_cross_county_pool(self) -> None:
        harness = CrossCountyRetrieverHarness(self._fast_neighbor_pool())
        req = FleetSearchRequest(
            query_id="q-batch-target", crop="wheat", lat=33.93, lon=116.45,
            county_code="411481",
            window_start="2026-06-07T07:00:00+00:00",
            window_end="2026-06-07T11:00:00+00:00",
            max_radius_km=180.0, top_k=5,
        )
        other = FleetSearchRequest(
            query_id="q-batch-other", crop="wheat", lat=33.93, lon=116.45,
            county_code="411481",
            window_start="2026-06-07T07:00:00+00:00",
            window_end="2026-06-07T11:00:00+00:00",
            max_radius_km=30.0, top_k=5,
        )
        single = harness.retriever.search_batch([req])[0]
        batched = harness.retriever.search_batch([other, req, other])[1]
        self.assertEqual(single.to_dict(), batched.to_dict())


class TestUrgentScenarioEndToEnd(unittest.TestCase):
    """The shipped sample scenario + CLI workflow self-checks pass end to end."""

    def test_cli_urgent_dispatch_workflow_all_checks_pass(self) -> None:
        report = run_urgent_dispatch_workflow()
        self.assertEqual(report["mode"], "urgent-dispatch")
        self.assertTrue(report["all_checks_passed"], msg=json.dumps(report["self_checks"], ensure_ascii=False))
        self.assertGreaterEqual(report["publish"]["transfer_blocked_count"], 1)

    def test_runtime_publish_gate_and_search_via_payload(self) -> None:
        payload = json.loads(SCENARIO_PATH.read_text("utf-8"))
        with tempfile.TemporaryDirectory(prefix="cc-e2e-") as tmp:
            runtime = HarvesterIndexRuntime(Path(tmp) / "cc.db")
            pub = runtime.publish_feed_payload(payload, mark_healthy=True)
            self.assertEqual(pub["accepted_count"], 7)
            self.assertEqual(pub["published_count"], 6)
            self.assertEqual(pub["transfer_blocked_count"], 1)
            blocked = {(s["machine_id"], s["window_start"]) for s in pub["transfer_blocked_slots"]}
            self.assertIn(("HV-TRANSFER-BAD", "2026-06-07T06:30:00+00:00"), blocked)

            report = runtime.search_fleet_payload(payload["scenario"]["searches"][1])
            ids = [c["machine_id"] for c in report["candidates"]]
            self.assertNotIn("HV-TRANSFER-BAD", ids)
            self.assertNotIn("HV-411481-WIDE-BANNED", ids)
            self.assertEqual(report["county_order_decision"], "NEIGHBOR_FIRST")
            self.assertEqual(report["candidates"][0]["machine_id"], "HV-410327-NEIGHBOR-FAST")

            # Request-level threshold override flows through the HTTP/CLI payload parser.
            strict_report = runtime.search_fleet_payload(payload["scenario"]["searches"][2])
            self.assertEqual(strict_report["county_order_decision"], "LOCAL_FIRST")
            self.assertEqual(strict_report["candidates"][0]["machine_id"], "HV-3709-LOCAL-SLOW")

    def test_policy_config_defaults_are_county_aware(self) -> None:
        policy = CountyDispatchPolicy.from_config(json.loads(DEFAULTS_PATH.read_text("utf-8")))
        self.assertEqual(policy.ranking_mode, "county_aware")
        self.assertTrue(policy.include_neighbor_counties)
        self.assertGreater(policy.road_speed_kmh, 0.0)

    def test_cross_batch_adjacent_cross_county_shift_is_gated_at_second_publish(self) -> None:
        """Incremental publishes: the second batch's cross-county shift chains to batch 1."""

        def raw_slot(
            machine_id: str,
            county: str,
            lat: float,
            lon: float,
            start: str,
            end: str,
            seq: int,
            *,
            width: float = 4.0,
            drive: str = "wheeled",
        ) -> dict:
            return {
                "machine_id": machine_id,
                "model": "Test-Harvester",
                "operator_team": "Test-Unit",
                "drive_type": drive,
                "header_width_m": width,
                "feed_rate_kg_s": 9.0,
                "crops": ["wheat"],
                "county_code": county,
                "lat": lat,
                "lon": lon,
                "reliability_score": 0.95,
                "seq_no": seq,
                "window_start": start,
                "window_end": end,
            }

        first_payload = {
            "epoch_id": "epoch-cc-batch-1",
            "deltas": [
                raw_slot(
                    "HV-CROSS-BATCH", "370983", 36.100, 116.700,
                    "2026-06-07T02:00:00+00:00", "2026-06-07T06:00:00+00:00", 1,
                ),
                raw_slot(
                    "HV-CROSS-OK", "370983", 36.100, 116.700,
                    "2026-06-07T00:00:00+00:00", "2026-06-07T04:00:00+00:00", 2,
                    width=3.8, drive="crawler",
                ),
            ],
        }
        second_payload = {
            "epoch_id": "epoch-cc-batch-2",
            "deltas": [
                # 30-minute gap after a ~242 km cross-county leg -> unreachable.
                raw_slot(
                    "HV-CROSS-BATCH", "411481", 33.935, 116.458,
                    "2026-06-07T06:30:00+00:00", "2026-06-07T12:30:00+00:00", 3,
                ),
                # 60-minute gap over the configured 370983<->410327 route -> reachable.
                raw_slot(
                    "HV-CROSS-OK", "410327", 36.160, 116.720,
                    "2026-06-07T05:00:00+00:00", "2026-06-07T13:00:00+00:00", 4,
                    width=3.8, drive="crawler",
                ),
            ],
        }
        search_request = {
            "query_id": "q-cross-batch",
            "crop": "wheat",
            "county_code": "370983",
            "lat": 36.10,
            "lon": 116.70,
            "window_start": "2026-06-07T08:00:00+00:00",
            "window_end": "2026-06-07T12:00:00+00:00",
            "max_radius_km": 180.0,
            "top_k": 5,
        }
        with tempfile.TemporaryDirectory(prefix="cc-batch-") as tmp:
            runtime = HarvesterIndexRuntime(Path(tmp) / "batch.db")
            pub1 = runtime.publish_feed_payload(first_payload, mark_healthy=True)
            self.assertEqual(pub1["transfer_blocked_count"], 0)

            pub2 = runtime.publish_feed_payload(second_payload, mark_healthy=True)
            self.assertEqual(pub2["accepted_count"], 2)
            self.assertEqual(pub2["published_count"], 1)
            self.assertEqual(pub2["transfer_blocked_count"], 1)
            blocked = {(s["machine_id"], s["window_start"]): s for s in pub2["transfer_blocked_slots"]}
            self.assertIn(("HV-CROSS-BATCH", "2026-06-07T06:30:00+00:00"), blocked)
            self.assertEqual(
                blocked[("HV-CROSS-BATCH", "2026-06-07T06:30:00+00:00")]["reason_code"],
                ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE,
            )

            resp = runtime.search_fleet_payload(search_request)
            ids = [c["machine_id"] for c in resp["candidates"]]
            self.assertNotIn("HV-CROSS-BATCH", ids)
            self.assertIn("HV-CROSS-OK", ids)
            self.assertEqual(resp["county_order_decision"], "NEIGHBOR_ONLY")


if __name__ == "__main__":
    unittest.main()
