"""Flat-module alias for the amendment publication service.

Canonical implementation: :mod:`patent_claim_parser.amendment_publish.service`.
"""

from patent_claim_parser.amendment_publish.contracts import (
    AmendmentError,
    AmendmentIdempotencyConflictError,
    AmendmentNotFoundError,
    AmendmentResult,
    AmendmentStatus,
    PublicationRecord,
    PublicationStrategy,
    ReplayBenchmarkReport,
    StaleAmendmentError,
    WithdrawalRecord,
)
from patent_claim_parser.amendment_publish.service import (
    AmendmentPublisher,
    AmendmentPublicationService,
    AmendmentPublishService,
    AmendmentService,
    PublicationService,
)

__all__ = [
    "AmendmentPublicationService",
    "AmendmentService",
    "AmendmentPublishService",
    "AmendmentPublisher",
    "PublicationService",
    "AmendmentResult",
    "PublicationRecord",
    "WithdrawalRecord",
    "PublicationStrategy",
    "AmendmentStatus",
    "ReplayBenchmarkReport",
    "AmendmentError",
    "StaleAmendmentError",
    "AmendmentIdempotencyConflictError",
    "AmendmentNotFoundError",
]
