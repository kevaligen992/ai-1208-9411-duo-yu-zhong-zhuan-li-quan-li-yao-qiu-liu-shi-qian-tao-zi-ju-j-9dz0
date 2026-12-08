"""Alias package for the 补正 (correction/amendment) publication workflow.

Canonical implementation: :mod:`patent_claim_parser.amendment_publish`.
"""

from patent_claim_parser.amendment_publish.contracts import (
    AmendmentError as CorrectionError,
    AmendmentResult as CorrectionResult,
    PublicationRecord as CorrectionPublicationRecord,
    PublicationStrategy as CorrectionStrategy,
    StaleAmendmentError as StaleCorrectionError,
    WithdrawalRecord as CorrectionWithdrawalRecord,
)
from patent_claim_parser.amendment_publish.service import (
    AmendmentPublicationService as CorrectionPublicationService,
)

CorrectionService = CorrectionPublicationService
CorrectionPublisher = CorrectionPublicationService

__all__ = [
    "CorrectionPublicationService",
    "CorrectionService",
    "CorrectionPublisher",
    "CorrectionResult",
    "CorrectionPublicationRecord",
    "CorrectionWithdrawalRecord",
    "CorrectionStrategy",
    "CorrectionError",
    "StaleCorrectionError",
]
