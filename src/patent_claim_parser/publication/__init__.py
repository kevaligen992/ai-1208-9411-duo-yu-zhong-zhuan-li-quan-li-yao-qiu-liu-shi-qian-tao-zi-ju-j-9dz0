"""Alias package for the publication/adjudication side of the amendment workflow."""

from patent_claim_parser.amendment_publish.contracts import (
    AmendmentResult,
    PublicationRecord,
    PublicationStrategy,
    WithdrawalRecord,
)
from patent_claim_parser.amendment_publish.service import (
    AmendmentPublicationService,
    PublicationService,
)

PublicationManager = AmendmentPublicationService
PublicationPublisher = AmendmentPublicationService

__all__ = [
    "AmendmentPublicationService",
    "PublicationService",
    "PublicationManager",
    "PublicationPublisher",
    "PublicationRecord",
    "PublicationStrategy",
    "AmendmentResult",
    "WithdrawalRecord",
]
