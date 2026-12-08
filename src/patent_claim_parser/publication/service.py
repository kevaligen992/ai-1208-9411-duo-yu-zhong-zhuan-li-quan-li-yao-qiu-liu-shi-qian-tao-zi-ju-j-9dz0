"""Service re-export for ``patent_claim_parser.publication.service``."""

from patent_claim_parser.amendment_publish.service import AmendmentPublicationService

PublicationService = AmendmentPublicationService
PublicationManager = AmendmentPublicationService

__all__ = ["AmendmentPublicationService", "PublicationService", "PublicationManager"]
