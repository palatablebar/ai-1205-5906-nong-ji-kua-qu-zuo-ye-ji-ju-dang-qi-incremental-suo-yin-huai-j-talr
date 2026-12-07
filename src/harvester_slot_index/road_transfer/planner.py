"""Adjacent-shift chain construction and road-transfer feasibility arbitration."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Iterable

from harvester_slot_index.combine_feed_parser.contracts import parse_slot_window

from .contracts import (
    ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE,
    TRANSFER_OK,
    RoadTransferConfig,
    TransferAudit,
    TransferLegResult,
    estimate_road_route,
    iter_slot_deltas,
)


def group_machine_chains(deltas: Iterable[Any]) -> dict[str, list[Any]]:
    """Group slots by machine and order each chain by window start (deterministic tie-break)."""
    chains: dict[str, list[Any]] = defaultdict(list)
    for delta in deltas:
        chains[delta.machine_id].append(delta)
    for machine_id, chain in chains.items():
        chain.sort(key=lambda d: (d.window_start, d.window_end, d.seq_no))
    return dict(sorted(chains.items()))


def evaluate_adjacent_transfer(
    prev: Any,
    nxt: Any,
    config: RoadTransferConfig | None = None,
) -> TransferLegResult:
    """Check whether the later adjacent shift is reachable from the previous shift by road.

    The available transfer gap is ``next.window_start - prev.window_end`` (half-open
    windows; overlapping pairs are rejected upstream by M1). For cross-county legs the
    road model (or an explicit county-pair route override) supplies the required duration;
    same-county legs are checked with the same model unless
    ``enforce_cross_county_only`` is set.
    """
    cfg = config or RoadTransferConfig()
    prev_s, prev_e = parse_slot_window(prev.window_start, prev.window_end)
    next_s, next_e = parse_slot_window(nxt.window_start, nxt.window_end)
    gap_minutes = (next_s - prev_e).total_seconds() / 60.0
    cross_county = str(prev.county_code) != str(nxt.county_code)

    road = estimate_road_route(
        prev.lat,
        prev.lon,
        nxt.lat,
        nxt.lon,
        config=cfg,
        county_a=str(prev.county_code),
        county_b=str(nxt.county_code),
    )
    required_minutes = road.travel_minutes + cfg.transfer_buffer_minutes

    gate_applies = cross_county or not cfg.enforce_cross_county_only
    if gap_minutes < 0:
        feasible = False
        reason = "ERR_OVERLAPPING_SLOT_WINDOW"
        detail = (
            f"{nxt.machine_id}: adjacent shifts overlap by {abs(gap_minutes):.1f} min "
            f"[{prev.window_start}..{prev.window_end}) -> [{nxt.window_start}..{nxt.window_end})"
        )
    elif not gate_applies:
        feasible = True
        reason = TRANSFER_OK
        detail = (
            f"{nxt.machine_id}: same-county adjacent shift "
            f"{prev.county_code}; road check not enforced by policy"
        )
    elif gap_minutes + 1e-9 >= required_minutes:
        feasible = True
        reason = TRANSFER_OK
        scope = "cross-county" if cross_county else "same-county"
        detail = (
            f"{nxt.machine_id}: {scope} road transfer {road.travel_minutes:.1f} min "
            f"(+{cfg.transfer_buffer_minutes:.1f} buffer) fits gap {gap_minutes:.1f} min "
            f"{prev.county_code} -> {nxt.county_code}"
        )
    else:
        feasible = False
        reason = ERR_CROSS_COUNTY_TRANSFER_UNFEASIBLE if cross_county else "ERR_SAME_COUNTY_TRANSFER_UNFEASIBLE"
        detail = (
            f"{nxt.machine_id}: {('cross-county' if cross_county else 'same-county')} road transfer "
            f"requires {required_minutes:.1f} min ({road.source}, {road.road_distance_km:.1f} km) "
            f"but adjacent gap is only {gap_minutes:.1f} min "
            f"{prev.county_code} -> {nxt.county_code}"
        )

    return TransferLegResult(
        machine_id=nxt.machine_id,
        prev_window_start=prev.window_start,
        prev_window_end=prev.window_end,
        prev_county_code=str(prev.county_code),
        next_window_start=nxt.window_start,
        next_window_end=nxt.window_end,
        next_county_code=str(nxt.county_code),
        cross_county=cross_county,
        gap_minutes=round(gap_minutes, 2),
        road=road,
        required_minutes=round(required_minutes, 2),
        feasible=feasible,
        reason_code=reason,
        detail=detail,
    )


def audit_transfer_chains(
    deltas_or_entries: Iterable[Any],
    config: RoadTransferConfig | None = None,
) -> TransferAudit:
    """Verify every adjacent shift pair per machine across the supplied slots/postings."""
    cfg = config or RoadTransferConfig()
    deltas = iter_slot_deltas(deltas_or_entries)
    chains = group_machine_chains(deltas)
    legs: list[TransferLegResult] = []
    for machine_id, chain in chains.items():
        for prev, nxt in zip(chain, chain[1:]):
            legs.append(evaluate_adjacent_transfer(prev, nxt, cfg))
    return TransferAudit(legs=tuple(legs))


def split_transfer_feasible(
    deltas: Iterable[Any],
    config: RoadTransferConfig | None = None,
) -> tuple[tuple[Any, ...], TransferAudit]:
    """Return slots that survive the transfer gate plus the full audit.

    Only the LATER slot of an infeasible adjacent leg is blocked; the earlier shift
    remains publishable because it is the predecessor of the missed leg.
    """
    delta_list = list(deltas)
    audit = audit_transfer_chains(delta_list, config)
    blocked = audit.blocked_slot_keys
    feasible = tuple(
        d for d in delta_list if (d.machine_id, d.window_start) not in blocked
    )
    return feasible, audit
