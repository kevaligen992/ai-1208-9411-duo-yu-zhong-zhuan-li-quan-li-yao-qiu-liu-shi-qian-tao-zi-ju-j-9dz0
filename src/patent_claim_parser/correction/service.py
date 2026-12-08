"""Service re-export for ``patent_claim_parser.correction.service``."""

from patent_claim_parser.amendment_publish.service import AmendmentPublicationService

CorrectionService = AmendmentPublicationService
CorrectionPublicationService = AmendmentPublicationService

__all__ = ["CorrectionService", "CorrectionPublicationService"]
