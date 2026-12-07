"""Service facade for road-transfer verification used by publish and retrieval paths."""

from __future__ import annotations

from typing import Any, Iterable

from .contracts import RoadTransferConfig, TransferAudit
from .planner import audit_transfer_chains, split_transfer_feasible


class RoadTransferService:
    """State-free road transfer gate: verify adjacent shift chains and expose blocked slots."""

    def __init__(self, config: RoadTransferConfig | dict[str, Any] | None = None) -> None:
        if isinstance(config, RoadTransferConfig):
            self._config = config
        else:
            self._config = RoadTransferConfig.from_config(config)

    @property
    def config(self) -> RoadTransferConfig:
        return self._config

    def audit(self, deltas_or_entries: Iterable[Any]) -> TransferAudit:
        """Audit all adjacent same-machine shift pairs in the supplied slots/postings."""
        return audit_transfer_chains(deltas_or_entries, self._config)

    def split_feasible(self, deltas: Iterable[Any]) -> tuple[tuple[Any, ...], TransferAudit]:
        """Filter out later shifts that cannot complete a cross-county road transfer."""
        return split_transfer_feasible(deltas, self._config)

    def is_blocked(self, audit: TransferAudit, machine_id: str, window_start: str) -> bool:
        return audit.is_slot_blocked(machine_id, window_start)
