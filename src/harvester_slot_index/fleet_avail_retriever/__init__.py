"""M6: Multi-channel calibrated fleet availability search and ranking."""

from .contracts import (
    DECISION_LOCAL_FIRST,
    DECISION_LOCAL_ONLY,
    DECISION_NEIGHBOR_FIRST,
    DECISION_NEIGHBOR_ONLY,
    RANKING_MODE_COUNTY_AWARE,
    RANKING_MODE_LEGACY_MIXED,
    CountyDispatchPolicy,
    FleetCandidate,
    FleetSearchRequest,
    FleetSearchResponse,
    RetrieverConfigState,
    ScorerWeights,
)
from .dispatch_policy import (
    DispatchFeatures,
    build_dispatch_features,
    decide_scope_leadership,
    resolve_effective_policy,
)
from .fleet_ranker import (
    DispatchRankingResult,
    RawScoredItem,
    rank_dispatch_candidates,
)
from .service import FleetAvailRetrieverService

__all__ = [
    "FleetAvailRetrieverService",
    "FleetCandidate",
    "FleetSearchRequest",
    "FleetSearchResponse",
    "RetrieverConfigState",
    "ScorerWeights",
    "CountyDispatchPolicy",
    "RANKING_MODE_COUNTY_AWARE",
    "RANKING_MODE_LEGACY_MIXED",
    "DECISION_LOCAL_FIRST",
    "DECISION_LOCAL_ONLY",
    "DECISION_NEIGHBOR_FIRST",
    "DECISION_NEIGHBOR_ONLY",
    "DispatchFeatures",
    "DispatchRankingResult",
    "RawScoredItem",
    "build_dispatch_features",
    "decide_scope_leadership",
    "resolve_effective_policy",
    "rank_dispatch_candidates",
]
