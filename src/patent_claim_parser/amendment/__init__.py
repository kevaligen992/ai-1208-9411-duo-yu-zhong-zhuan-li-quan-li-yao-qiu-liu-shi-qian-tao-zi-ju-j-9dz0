"""Alias package for the amendment publication workflow.

The canonical implementation lives in :mod:`patent_claim_parser.amendment_publish`;
this package re-exports the same API so ``patent_claim_parser.amendment`` and
``patent_claim_parser.amendment.service`` import paths work as well.
"""

from patent_claim_parser.amendment_publish.contracts import (
    AmendmentError,
    AmendmentErrorCode,
    AmendmentIdempotencyConflictError,
    AmendmentNotFoundError,
    AmendmentResult,
    AmendmentStatus,
    ChainDiff,
    ChainEdgeChange,
    ClauseApprovalStatus,
    DotDict,
    PublicationRecord,
    PublicationStrategy,
    ReplayBenchmarkReport,
    StaleAmendmentError,
    WithdrawalItem,
    WithdrawalReasonCode,
    WithdrawalRecord,
)
from patent_claim_parser.amendment_publish.service import AmendmentPublicationService

AmendmentService = AmendmentPublicationService
AmendmentPublishService = AmendmentPublicationService
AmendmentPublisher = AmendmentPublicationService

__all__ = [
    "AmendmentPublicationService",
    "AmendmentService",
    "AmendmentPublishService",
    "AmendmentPublisher",
    "AmendmentResult",
    "PublicationRecord",
    "WithdrawalRecord",
    "WithdrawalItem",
    "ChainDiff",
    "ChainEdgeChange",
    "ReplayBenchmarkReport",
    "PublicationStrategy",
    "AmendmentStatus",
    "ClauseApprovalStatus",
    "WithdrawalReasonCode",
    "AmendmentErrorCode",
    "DotDict",
    "AmendmentError",
    "StaleAmendmentError",
    "AmendmentIdempotencyConflictError",
    "AmendmentNotFoundError",
]
