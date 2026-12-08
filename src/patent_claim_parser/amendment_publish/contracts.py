"""Data contracts, enums, and typed errors for the amendment publication workflow.

The amendment workflow keeps the same vocabulary as the rest of the system:
every adjudication result is JSON-serializable (``to_dict``) while remaining
usable with plain attribute access on the typed records.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class PublicationStrategy(str, Enum):
    """How an amendment is adjudicated against the current publication."""

    INITIAL = "INITIAL"
    """No prior publication existed; the draft becomes publication number ordinal 1."""

    KEEP_PUBLICATION_NUMBER = "KEEP_PUBLICATION_NUMBER"
    """Reference chain unchanged: the original publication number is reused."""

    FULL_REPLACE = "FULL_REPLACE"
    """Reference chain (or withdrawal closure) changed: a new publication number replaces the whole set."""


class AmendmentStatus(str, Enum):
    """Lifecycle status of one amendment submission."""

    APPLIED = "APPLIED"
    REPLAYED = "REPLAYED"
    STALE_REJECTED = "STALE_REJECTED"


class ClauseApprovalStatus(str, Enum):
    """Examination approval state carried by a clause in the publishable set."""

    APPROVED = "APPROVED"
    """Unchanged clause keeps its original 核定 (approval) across publications."""

    AMENDED = "AMENDED"
    """Clause text or reference chain was modified by the current amendment."""

    NEW = "NEW"
    """Clause introduced by the current amendment."""

    WITHDRAWN = "WITHDRAWN"
    """Parent clause explicitly withdrawn."""

    EXCLUDED = "EXCLUDED"
    """Dependent clause removed because an ancestor parent was withdrawn."""


class WithdrawalReasonCode(str, Enum):
    EXPLICIT_WITHDRAWAL = "EXPLICIT_WITHDRAWAL"
    PARENT_WITHDRAWAL_CASCADE = "PARENT_WITHDRAWAL_CASCADE"


class AmendmentErrorCode(str, Enum):
    AMENDMENT_EMPTY = "AMENDMENT_EMPTY"
    STALE_AMENDMENT = "STALE_AMENDMENT"
    AMENDMENT_IDEMPOTENCY_CONFLICT = "AMENDMENT_IDEMPOTENCY_CONFLICT"
    AMENDMENT_NOT_FOUND = "AMENDMENT_NOT_FOUND"
    INVALID_AMENDMENT_REQUEST = "INVALID_AMENDMENT_REQUEST"


class DictAccess:
    """Mixin allowing both ``obj.key`` (dataclass fields) and ``obj["key"]`` access."""

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> Any:
        # Only reached when the dataclass declares no such field/property; expose
        # flattened ``to_dict`` keys (e.g. ``result.claim_set``).
        try:
            return self.to_dict()[name]  # type: ignore[attr-defined]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def get(self, key: str, default: Any = None) -> Any:
        return self.to_dict().get(key, default)  # type: ignore[attr-defined]

    def __contains__(self, key: object) -> bool:
        return key in self.to_dict()  # type: ignore[attr-defined]


class DotDict(dict):
    """JSON-friendly mapping that also supports attribute-style access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - defensive
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


class AmendmentError(Exception):
    """Base class for amendment publication workflow failures."""

    code: AmendmentErrorCode = AmendmentErrorCode.INVALID_AMENDMENT_REQUEST

    def __init__(self, message: str, *, code: AmendmentErrorCode | str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code if isinstance(code, AmendmentErrorCode) else AmendmentErrorCode(str(code))

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.code.value if isinstance(self.code, AmendmentErrorCode) else str(self.code),
                "detail": self.message}


class StaleAmendmentError(AmendmentError):
    """A late old draft arrived after a newer amendment already advanced the case."""

    code = AmendmentErrorCode.STALE_AMENDMENT

    def __init__(self, case_id: str, amendment_seq: int, applied_seq: int,
                 amendment_id: str | None = None) -> None:
        super().__init__(
            f"Stale amendment for case '{case_id}': draft seq {amendment_seq} is at or behind "
            f"applied high-water seq {applied_seq}; replaced clauses must not be written back",
            code=AmendmentErrorCode.STALE_AMENDMENT,
        )
        self.case_id = case_id
        self.amendment_seq = amendment_seq
        self.applied_seq = applied_seq
        self.amendment_id = amendment_id


class AmendmentIdempotencyConflictError(AmendmentError):
    """An idempotency key was reused with a different amendment payload."""

    code = AmendmentErrorCode.AMENDMENT_IDEMPOTENCY_CONFLICT

    def __init__(self, idempotency_key: str) -> None:
        super().__init__(
            f"Amendment idempotency key '{idempotency_key}' was already committed with a different payload",
            code=AmendmentErrorCode.AMENDMENT_IDEMPOTENCY_CONFLICT,
        )
        self.idempotency_key = idempotency_key


class AmendmentNotFoundError(AmendmentError):
    """No amendment case / publication exists for the requested identifier."""

    code = AmendmentErrorCode.AMENDMENT_NOT_FOUND

    def __init__(self, case_id: str) -> None:
        super().__init__(f"No amendment publication case found for '{case_id}'",
                         code=AmendmentErrorCode.AMENDMENT_NOT_FOUND)
        self.case_id = case_id


@dataclass(frozen=True)
class ChainEdgeChange(DictAccess):
    """A single claim whose dependency parents changed between two chain snapshots."""

    claim_number: int
    before: tuple[int, ...]
    after: tuple[int, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_number": self.claim_number,
            "before": list(self.before),
            "after": list(self.after),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChainEdgeChange":
        return cls(
            claim_number=int(data["claim_number"]),
            before=tuple(int(n) for n in data.get("before", [])),
            after=tuple(int(n) for n in data.get("after", [])),
        )


@dataclass(frozen=True)
class ChainDiff(DictAccess):
    """Canonical comparison of two reference chains."""

    changed: bool
    old_chain_signature: str
    new_chain_signature: str
    added_claim_numbers: tuple[int, ...] = ()
    removed_claim_numbers: tuple[int, ...] = ()
    edge_changes: tuple[ChainEdgeChange, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed": self.changed,
            "old_chain_signature": self.old_chain_signature,
            "new_chain_signature": self.new_chain_signature,
            "added_claim_numbers": list(self.added_claim_numbers),
            "removed_claim_numbers": list(self.removed_claim_numbers),
            "edge_changes": [c.to_dict() for c in self.edge_changes],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ChainDiff":
        return cls(
            changed=bool(data["changed"]),
            old_chain_signature=str(data.get("old_chain_signature", "")),
            new_chain_signature=str(data.get("new_chain_signature", "")),
            added_claim_numbers=tuple(int(n) for n in data.get("added_claim_numbers", [])),
            removed_claim_numbers=tuple(int(n) for n in data.get("removed_claim_numbers", [])),
            edge_changes=tuple(
                ChainEdgeChange.from_dict(c) for c in data.get("edge_changes", [])
            ),
        )


@dataclass(frozen=True)
class WithdrawalItem(DictAccess):
    """One clause withdrawal (explicit or cascade) in the consolidated withdrawal record."""

    claim_number: int
    reason: str
    amendment_id: str
    amendment_seq: int
    publication_no: str
    withdrawn_at: str
    withdrawn_parent: int | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_number": self.claim_number,
            "reason": self.reason,
            "reason_code": self.reason,
            "withdrawn_parent": self.withdrawn_parent,
            "amendment_id": self.amendment_id,
            "amendment_seq": self.amendment_seq,
            "publication_no": self.publication_no,
            "withdrawn_at": self.withdrawn_at,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WithdrawalItem":
        return cls(
            claim_number=int(data["claim_number"]),
            reason=str(data.get("reason", WithdrawalReasonCode.EXPLICIT_WITHDRAWAL.value)),
            amendment_id=str(data.get("amendment_id", "")),
            amendment_seq=int(data.get("amendment_seq", 0)),
            publication_no=str(data.get("publication_no", "")),
            withdrawn_at=str(data.get("withdrawn_at", "")),
            withdrawn_parent=data.get("withdrawn_parent"),
            detail=str(data.get("detail", "")),
        )


@dataclass(frozen=True)
class WithdrawalRecord(DictAccess):
    """The single consolidated withdrawal record handed to the review side."""

    record_id: str
    case_id: str
    publication_no: str
    revision: int
    items: tuple[WithdrawalItem, ...] = ()
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "case_id": self.case_id,
            "publication_no": self.publication_no,
            "revision": self.revision,
            "total": len(self.items),
            "items": [item.to_dict() for item in self.items],
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WithdrawalRecord":
        return cls(
            record_id=str(data["record_id"]),
            case_id=str(data["case_id"]),
            publication_no=str(data["publication_no"]),
            revision=int(data.get("revision", 1)),
            items=tuple(WithdrawalItem.from_dict(i) for i in data.get("items", [])),
            updated_at=str(data.get("updated_at", "")),
        )


@dataclass(frozen=True)
class PublicationRecord(DictAccess):
    """One published claim set lineage row (a publication number plus its current revision)."""

    publication_no: str
    case_id: str
    ordinal: int
    revision: int
    strategy: str
    chain_signature: str
    claim_set: tuple[DotDict, ...] = field(default_factory=tuple)
    withdrawal_record: WithdrawalRecord | None = None
    amendment_id: str | None = None
    amendment_seq: int = 0
    replaces_publication_no: str | None = None
    payload_hash: str = ""
    idempotency_key: str | None = None
    created_at: str = ""
    updated_at: str = ""
    replayed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "publication_no": self.publication_no,
            "case_id": self.case_id,
            "ordinal": self.ordinal,
            "revision": self.revision,
            "strategy": self.strategy,
            "amendment_id": self.amendment_id,
            "amendment_seq": self.amendment_seq,
            "replaces_publication_no": self.replaces_publication_no,
            "chain_signature": self.chain_signature,
            "claim_count": len(self.claim_set),
            "claim_set": [dict(clause) for clause in self.claim_set],
            "withdrawal_record": self.withdrawal_record.to_dict()
            if self.withdrawal_record is not None
            else None,
            "payload_hash": self.payload_hash,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "replayed": self.replayed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, replayed: bool = False) -> "PublicationRecord":
        withdrawal = data.get("withdrawal_record")
        return cls(
            publication_no=str(data["publication_no"]),
            case_id=str(data["case_id"]),
            ordinal=int(data.get("ordinal", 1)),
            revision=int(data.get("revision", 1)),
            strategy=str(data.get("strategy", PublicationStrategy.INITIAL.value)),
            chain_signature=str(data.get("chain_signature", "")),
            claim_set=tuple(DotDict(c) for c in data.get("claim_set", [])),
            withdrawal_record=WithdrawalRecord.from_dict(withdrawal) if withdrawal else None,
            amendment_id=data.get("amendment_id"),
            amendment_seq=int(data.get("amendment_seq", 0) or 0),
            replaces_publication_no=data.get("replaces_publication_no"),
            payload_hash=str(data.get("payload_hash", "")),
            idempotency_key=data.get("idempotency_key"),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            replayed=replayed or bool(data.get("replayed", False)),
        )


@dataclass(frozen=True)
class AmendmentResult(DictAccess):
    """Adjudication result returned for one amendment submission (or its replay)."""

    amendment_id: str
    case_id: str
    seq: int
    idempotency_key: str
    status: str
    replayed: bool
    strategy: str
    chain_diff: ChainDiff
    publication: PublicationRecord
    withdrawal_record: WithdrawalRecord
    chunks_accepted: int = 0
    bytes_accepted: int = 0
    claim_count: int = 0
    validation_is_valid: bool = True
    quarantine_counts: dict[str, int] = field(default_factory=dict)
    unknown_withdrawals: tuple[int, ...] = ()
    message: str = ""

    @property
    def publication_no(self) -> str:
        return self.publication.publication_no

    def to_dict(self) -> dict[str, Any]:
        publication = self.publication.to_dict()
        withdrawal = self.withdrawal_record.to_dict()
        return {
            "amendment_id": self.amendment_id,
            "case_id": self.case_id,
            "seq": self.seq,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "replayed": self.replayed,
            "applied": self.status == AmendmentStatus.APPLIED.value,
            "strategy": self.strategy,
            "decision": self.strategy,
            "chain_changed": self.chain_diff.changed,
            "chain_diff": self.chain_diff.to_dict(),
            "publication": publication,
            "publication_no": publication["publication_no"],
            "publication_revision": publication["revision"],
            "ordinal": publication["ordinal"],
            "replaces_publication_no": publication["replaces_publication_no"],
            "claim_set": publication["claim_set"],
            "claim_count": publication["claim_count"],
            "withdrawal_record": withdrawal,
            "withdrawals": withdrawal["items"],
            "withdrawal_count": withdrawal["total"],
            "chunks_accepted": self.chunks_accepted,
            "bytes_accepted": self.bytes_accepted,
            "parsed_claim_count": self.claim_count,
            "validation_is_valid": self.validation_is_valid,
            "quarantine_counts": dict(self.quarantine_counts),
            "unknown_withdrawals": list(self.unknown_withdrawals),
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AmendmentResult":
        publication = PublicationRecord.from_dict(data["publication"], replayed=bool(data.get("replayed")))
        withdrawal = WithdrawalRecord.from_dict(data["withdrawal_record"])
        chain_diff = ChainDiff.from_dict(data.get("chain_diff", {}))
        return cls(
            amendment_id=str(data["amendment_id"]),
            case_id=str(data["case_id"]),
            seq=int(data.get("seq", 0)),
            idempotency_key=str(data.get("idempotency_key", "")),
            status=str(data.get("status", AmendmentStatus.REPLAYED.value)),
            replayed=bool(data.get("replayed", True)),
            strategy=str(data.get("strategy", publication.strategy)),
            chain_diff=chain_diff,
            publication=publication,
            withdrawal_record=withdrawal,
            chunks_accepted=int(data.get("chunks_accepted", 0)),
            bytes_accepted=int(data.get("bytes_accepted", 0)),
            claim_count=int(data.get("parsed_claim_count", data.get("claim_count", 0))),
            validation_is_valid=bool(data.get("validation_is_valid", True)),
            quarantine_counts=dict(data.get("quarantine_counts", {})),
            unknown_withdrawals=tuple(int(n) for n in data.get("unknown_withdrawals", [])),
            message=str(data.get("message", "")),
        )


@dataclass(frozen=True)
class ReplayBenchmarkReport(DictAccess):
    """Throughput / memory report for repeated identical amendment replays."""

    case_id: str
    replays: int
    elapsed_ms: float
    replays_per_sec: float
    peak_memory_bytes: int
    current_memory_bytes: int
    publication_records: int
    amendment_records: int
    unique_publication_numbers: int
    all_replayed: bool
    max_peak_memory_bytes: int = 64 * 1024 * 1024

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "replays": self.replays,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "replays_per_sec": round(self.replays_per_sec, 2),
            "peak_memory_bytes": self.peak_memory_bytes,
            "current_memory_bytes": self.current_memory_bytes,
            "publication_records": self.publication_records,
            "amendment_records": self.amendment_records,
            "unique_publication_numbers": self.unique_publication_numbers,
            "all_replayed": self.all_replayed,
            "memory_within_limit": self.peak_memory_bytes <= self.max_peak_memory_bytes,
            "max_peak_memory_bytes": self.max_peak_memory_bytes,
        }
