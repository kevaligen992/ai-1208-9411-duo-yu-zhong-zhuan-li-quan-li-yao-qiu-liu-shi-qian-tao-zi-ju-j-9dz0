"""Service re-export for ``patent_claim_parser.amendment.service``."""

from patent_claim_parser.amendment_publish.service import AmendmentPublicationService

AmendmentService = AmendmentPublicationService
AmendmentPublishService = AmendmentPublicationService
AmendmentPublisher = AmendmentPublicationService

__all__ = [
    "AmendmentPublicationService",
    "AmendmentService",
    "AmendmentPublishService",
    "AmendmentPublisher",
]
