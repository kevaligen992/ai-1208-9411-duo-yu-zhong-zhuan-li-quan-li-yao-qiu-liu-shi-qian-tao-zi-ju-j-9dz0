"""Amendment (补正) publication workflow: segmented intake, chain-diff adjudication,
publication-number keep/full-replace decisions, withdrawal closure, and idempotent replay."""

from patent_claim_parser.amendment_publish.chain import (
    canonical_edges_from_claims,
    canonical_edges_from_clause_dicts,
    clause_content_hash,
    closure_withdrawals,
    diff_chains,
    extract_directive_numbers,
    fingerprint_edges,
    normalize_withdrawal_input,
    parse_withdrawal_directives,
)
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
    DictAccess,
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

# Plain aliases so every import path resolves to the same service class.
AmendmentPublishService = AmendmentPublicationService
AmendmentPublisher = AmendmentPublicationService
AmendmentService = AmendmentPublicationService
PublicationService = AmendmentPublicationService


__all__ = [
    # Service / aliases
    "AmendmentPublicationService",
    "AmendmentPublishService",
    "AmendmentPublisher",
    # Contracts / enums
    "PublicationStrategy",
    "AmendmentStatus",
    "ClauseApprovalStatus",
    "WithdrawalReasonCode",
    "AmendmentErrorCode",
    "AmendmentResult",
    "PublicationRecord",
    "WithdrawalRecord",
    "WithdrawalItem",
    "ChainDiff",
    "ChainEdgeChange",
    "ReplayBenchmarkReport",
    "DotDict",
    "DictAccess",
    # Errors
    "AmendmentError",
    "StaleAmendmentError",
    "AmendmentIdempotencyConflictError",
    "AmendmentNotFoundError",
    # Chain helpers
    "canonical_edges_from_claims",
    "canonical_edges_from_clause_dicts",
    "clause_content_hash",
    "closure_withdrawals",
    "diff_chains",
    "fingerprint_edges",
    "parse_withdrawal_directives",
    "extract_directive_numbers",
    "normalize_withdrawal_input",
]
