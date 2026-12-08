"""Amendment publication adjudication service.

The service routes every 补正 (amendment) through the existing segmented entry
(:class:`DossierIntakeManager` chunks + the decoder/scanner/FSM/validator pipeline)
and produces, per patent case, exactly:

1. one current publishable claim set (a :class:`PublicationRecord`), and
2. one consolidated withdrawal record (a :class:`WithdrawalRecord`).

Adjudication rules implemented here:

* A chain-unchanged amendment reuses the original publication number
  (``KEEP_PUBLICATION_NUMBER``, revision bump); a chain-changing amendment or a
  withdrawal closure mints a new publication number (``FULL_REPLACE``).
* Late old drafts (unknown idempotency key with seq at/below the applied
  high-water mark, or a payload hash already applied) are fenced/replayed and can
  never write replaced clauses back.
* Withdrawing a parent removes the parent and every transitive dependent from
  the publish set; unaffected independent clauses carry their original approval.
* Same-draft resubmission and cross-process checkpoint resume return the stored
  record and never add publication records.
* Processing is streaming and replay is idempotent at the SQLite layer so repeated
  replays stay within throughput/memory bounds.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import tracemalloc
import uuid
from typing import Any, Sequence

from patent_claim_parser.amendment_publish.chain import (
    canonical_edges_from_claims,
    canonical_edges_from_clause_dicts,
    clean_claims_away_from_directives,
    clause_content_hash,
    closure_withdrawals,
    diff_chains,
    fingerprint_edges,
    normalize_withdrawal_input,
    parse_withdrawal_directives,
)
from patent_claim_parser.amendment_publish.contracts import (
    AmendmentIdempotencyConflictError,
    AmendmentNotFoundError,
    AmendmentResult,
    AmendmentStatus,
    AmendmentError,
    ChainDiff,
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
from patent_claim_parser.antecedent_check.contracts import EmitPolicy
from patent_claim_parser.antecedent_check.service import AntecedentValidator
from patent_claim_parser.boundary_eval.service import BoundaryEvaluator
from patent_claim_parser.clause_scanner.service import IncrementalClauseScanner
from patent_claim_parser.dependency_fsm.service import PatentDependencyFSM
from patent_claim_parser.dossier_intake.contracts import DossierIntakeConfig
from patent_claim_parser.dossier_intake.service import DossierIntakeManager
from patent_claim_parser.malformed_claims.service import MalformedClaimBay
from patent_claim_parser.offset_decoder.service import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo.service import PatentRepository


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    env_dir = os.environ.get("APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path("/tmp/patent_claim_parser_data")


@dataclass
class _AmendmentStream:
    stream_id: str
    intake_id: str
    case_id: str
    amendment_id: str
    jurisdiction: str
    decoder: IncrementalOffsetDecoder
    scanner: IncrementalClauseScanner
    bay: MalformedClaimBay
    fsm: PatentDependencyFSM
    validator: AntecedentValidator
    lock: threading.Lock = field(default_factory=threading.Lock)
    hasher: Any = field(default_factory=lambda: hashlib.sha256())
    decoded_parts: list[str] = field(default_factory=list)
    chunk_count: int = 0
    byte_count: int = 0
    eof_seen: bool = False


class AmendmentPublicationService:
    """Adjudicate segmented amendment drafts and maintain the single review package."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        repository: PatentRepository | None = None,
        intake: DossierIntakeManager | None = None,
        intake_config: DossierIntakeConfig | None = None,
        *,
        db_path: str | Path | None = None,
        repo: PatentRepository | None = None,
    ) -> None:
        if repository is None and repo is not None:
            repository = repo
        if repository is not None:
            self._repo = repository
            self._owns_repo = False
        elif db_path is not None:
            db_file = Path(db_path)
            if db_file.suffix:
                db_file.parent.mkdir(parents=True, exist_ok=True)
                self._repo = PatentRepository(db_file)
            else:
                db_file.mkdir(parents=True, exist_ok=True)
                self._repo = PatentRepository(db_file / "patent_claims.db")
            self._owns_repo = True
        else:
            data_path = _resolve_data_dir(data_dir)
            data_path.mkdir(parents=True, exist_ok=True)
            self._repo = PatentRepository(data_path / "patent_claims.db")
            self._owns_repo = True
        self._intake = intake or DossierIntakeManager(config=intake_config)
        self._evaluator = BoundaryEvaluator()
        self._streams: dict[str, _AmendmentStream] = {}
        self._lock = threading.RLock()

    @property
    def repository(self) -> PatentRepository:
        return self._repo

    @property
    def intake(self) -> DossierIntakeManager:
        return self._intake

    def close(self) -> None:
        if self._owns_repo:
            self._repo.close()

    # ------------------------------------------------------------------
    # Payload normalization / identity
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_pieces(
        chunks: Sequence[bytes | str] | None,
        text: str | None,
        payload: bytes | None,
    ) -> list[bytes]:
        pieces: list[bytes] = []
        if chunks is not None:
            for chunk in chunks:
                if isinstance(chunk, str):
                    pieces.append(chunk.encode("utf-8"))
                elif isinstance(chunk, (bytes, bytearray)):
                    pieces.append(bytes(chunk))
                else:
                    raise AmendmentError(
                        "chunks must be bytes or str",
                        code="INVALID_AMENDMENT_REQUEST",
                    )
        if text is not None:
            pieces.append(text.encode("utf-8"))
        if payload is not None:
            pieces.append(bytes(payload))
        if not pieces or sum(len(p) for p in pieces) == 0:
            raise AmendmentError("Amendment payload must contain at least one non-empty chunk",
                                 code="AMENDMENT_EMPTY")
        return pieces

    @staticmethod
    def _hash_pieces(pieces: Sequence[bytes]) -> str:
        hasher = hashlib.sha256()
        for piece in pieces:
            hasher.update(piece)
        return hasher.hexdigest()

    @staticmethod
    def _resolve_identity(
        case_id: str,
        amendment_id: str | None,
        idempotency_key: str | None,
        payload_hash: str,
    ) -> tuple[str, str]:
        aid = str(amendment_id).strip() if amendment_id else f"AM-{payload_hash[:16]}"
        if idempotency_key:
            key = str(idempotency_key).strip()
        elif amendment_id:
            key = f"amendment:{case_id}:{amendment_id}"
        else:
            key = f"amendment:{case_id}:draft-{payload_hash[:24]}"
        return key, aid

    def _fence_seq(self, case_id: str, seq: int | None) -> int:
        case_row = self._repo.get_amendment_case(case_id)
        applied = int(case_row["applied_seq"]) if case_row is not None else 0
        if seq is None:
            return applied + 1
        requested = int(seq)
        if requested < 0:
            raise AmendmentError("amendment seq must be >= 0", code="INVALID_AMENDMENT_REQUEST")
        if applied > 0 and requested <= applied:
            self._repo.append_amendment_audit(
                case_id, "STALE_DRAFT_REJECTED",
                f"requested_seq={requested} applied_seq={applied}",
            )
            raise StaleAmendmentError(case_id, requested, applied)
        return requested

    # ------------------------------------------------------------------
    # Parsing through the shared segmented pipeline
    # ------------------------------------------------------------------

    def _parse_pieces(
        self,
        pieces: Sequence[bytes],
        jurisdiction: str,
        label: str,
    ) -> tuple[Any, Any, Any, str, int]:
        """Run decoder -> scanner -> FSM -> validator over arbitrary chunks."""
        rule = self._repo.get_jurisdiction_rule(jurisdiction)
        decoder = IncrementalOffsetDecoder(strip_leading_bom=True)
        scanner = IncrementalClauseScanner()
        bay = MalformedClaimBay(dossier_id=label, rule=rule)
        fsm = PatentDependencyFSM(dossier_id=label, rule=rule, quarantine_bay=bay)
        validator = AntecedentValidator(
            dossier_id=label, rule=rule, policy=EmitPolicy.FULL_CLAIM_SET, quarantine_bay=bay
        )
        text_parts: list[str] = []
        for index, piece in enumerate(pieces):
            is_last = index == len(pieces) - 1
            step = decoder.feed(piece, is_eof=is_last)
            text_parts.extend(dc.char for dc in step.chars)
            tokens = scanner.feed(step.chars, is_eof=is_last)
            for claim in fsm.feed(tokens):
                validator.submit_claim(claim)
        tree = fsm.build_tree()
        validation = validator.finalize()
        quarantine = bay.report()
        return tree, validation, quarantine, "".join(text_parts), len(pieces)

    # ------------------------------------------------------------------
    # Streaming segmented entry (reuses DossierIntakeManager)
    # ------------------------------------------------------------------

    def open_amendment_stream(
        self,
        case_id: str,
        amendment_id: str | None = None,
        jurisdiction: str = "CNIPA",
    ) -> dict[str, Any]:
        """Open a segmented amendment stream on the existing chunk intake entry."""
        cid = str(case_id).strip()
        if not cid:
            raise AmendmentError("case_id is required", code="INVALID_AMENDMENT_REQUEST")
        rule = self._repo.get_jurisdiction_rule(jurisdiction)
        stream_id = f"amstream-{uuid.uuid4().hex[:16]}"
        intake_id = f"{cid}::amendment::{stream_id}"
        self._intake.open_dossier(intake_id, rule.jurisdiction, rule.version)
        bay = MalformedClaimBay(dossier_id=intake_id, rule=rule)
        stream = _AmendmentStream(
            stream_id=stream_id,
            intake_id=intake_id,
            case_id=cid,
            amendment_id=str(amendment_id or f"AM-{uuid.uuid4().hex[:12]}"),
            jurisdiction=rule.jurisdiction,
            decoder=IncrementalOffsetDecoder(strip_leading_bom=True),
            scanner=IncrementalClauseScanner(),
            bay=bay,
            fsm=PatentDependencyFSM(dossier_id=intake_id, rule=rule, quarantine_bay=bay),
            validator=AntecedentValidator(
                dossier_id=intake_id,
                rule=rule,
                policy=EmitPolicy.FULL_CLAIM_SET,
                quarantine_bay=bay,
            ),
        )
        with self._lock:
            self._streams[stream_id] = stream
        return {
            "stream_id": stream_id,
            "intake_session": intake_id,
            "case_id": cid,
            "amendment_id": stream.amendment_id,
            "jurisdiction": rule.jurisdiction,
            "rule_version": rule.version,
            "status": "OPEN",
        }

    def feed_amendment_chunk(
        self,
        stream_id: str,
        payload: bytes | str,
        seq: int | None = None,
        is_eof: bool = False,
    ) -> dict[str, Any]:
        """Ingest one chunk into an open amendment stream and advance the pipeline."""
        stream = self._get_stream(stream_id)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        with stream.lock:
            receipt = self._intake.ingest_chunk(
                stream.intake_id, payload=bytes(payload), seq=seq, is_eof=is_eof
            )
            drained = self._intake.drain_chunks(stream.intake_id, max_chunks=64)
            newly_emitted: list[int] = []
            for item in drained:
                step = stream.decoder.feed(item.payload, is_eof=item.is_eof)
                stream.decoded_parts.extend(dc.char for dc in step.chars)
                tokens = stream.scanner.feed(step.chars, is_eof=item.is_eof)
                for claim in stream.fsm.feed(tokens):
                    emit_step = stream.validator.submit_claim(claim)
                    newly_emitted.extend(c.claim_number for c in emit_step.newly_emitted)
                stream.hasher.update(item.payload)
                stream.chunk_count += 1
                stream.byte_count += len(item.payload)
                if item.is_eof:
                    stream.eof_seen = True
            return {
                "stream_id": stream_id,
                "seq": receipt.seq,
                "accepted_bytes": receipt.accepted_bytes,
                "buffered_bytes": receipt.buffered_bytes,
                "deduplicated": receipt.deduplicated,
                "backpressure": receipt.backpressure.value,
                "status": receipt.status.value,
                "newly_emitted_claims": newly_emitted,
            }

    def complete_amendment_stream(
        self,
        stream_id: str,
        *,
        idempotency_key: str | None = None,
        seq: int | None = None,
        withdrawals: Sequence[int | str] | None = None,
        withdrawal_text: str | None = None,
    ) -> AmendmentResult:
        """Finalize a streamed amendment and run the publication adjudication."""
        stream = self._get_stream(stream_id)
        with stream.lock:
            tree = stream.fsm.build_tree()
            validation = stream.validator.finalize()
            quarantine = stream.bay.report()
            decoded_text = "".join(stream.decoded_parts)
            payload_hash = stream.hasher.hexdigest()
            chunks_accepted = stream.chunk_count
            bytes_accepted = stream.byte_count
            case_id = stream.case_id
            amendment_id = stream.amendment_id
            jurisdiction = stream.jurisdiction
        return self._adjudicate(
            case_id=case_id,
            amendment_id=amendment_id,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
            seq=seq,
            tree=tree,
            validation=validation,
            quarantine=quarantine,
            decoded_text=decoded_text,
            chunks_accepted=chunks_accepted,
            bytes_accepted=bytes_accepted,
            withdrawals=withdrawals,
            withdrawal_text=withdrawal_text,
            jurisdiction=jurisdiction,
        )

    def _get_stream(self, stream_id: str) -> _AmendmentStream:
        with self._lock:
            stream = self._streams.get(stream_id)
        if stream is None:
            raise AmendmentError(f"Amendment stream '{stream_id}' not found",
                                 code="AMENDMENT_NOT_FOUND")
        return stream

    # ------------------------------------------------------------------
    # High-level entry points
    # ------------------------------------------------------------------

    def publish_initial(
        self,
        case_id: str,
        draft: str | bytes | Sequence[bytes | str] | None = None,
        *,
        text: str | None = None,
        payload: bytes | None = None,
        chunks: Sequence[bytes | str] | None = None,
        jurisdiction: str = "CNIPA",
        idempotency_key: str | None = None,
        amendment_id: str | None = None,
    ) -> AmendmentResult:
        """Publish the original claim set for a case (ordinal publication number 1)."""
        cid = str(case_id).strip()
        chunks, text, payload = self._absorb_positional_draft(draft, chunks, text, payload)
        pieces = self._normalize_pieces(chunks, text, payload)
        payload_hash = self._hash_pieces(pieces)
        key = idempotency_key or f"initial-publication:{cid}"
        aid = amendment_id or f"INITIAL-{cid}"
        return self.submit_amendment(
            cid,
            amendment_id=aid,
            idempotency_key=key,
            chunks=pieces,
            seq=1,
            jurisdiction=jurisdiction,
        )

    @staticmethod
    def _absorb_positional_draft(
        draft: str | bytes | Sequence[bytes | str] | None,
        chunks: Sequence[bytes | str] | None,
        text: str | None,
        payload: bytes | None,
    ) -> tuple[Sequence[bytes | str] | None, str | None, bytes | None]:
        """Let the draft be passed positionally as text, bytes, or a chunk sequence."""
        if draft is None:
            return chunks, text, payload
        if isinstance(draft, str):
            return chunks, text if text is not None else draft, payload
        if isinstance(draft, (bytes, bytearray)):
            return chunks, text, payload if payload is not None else bytes(draft)
        return draft, text, payload

    def submit_amendment(
        self,
        case_id: str,
        draft: str | bytes | Sequence[bytes | str] | None = None,
        *,
        amendment_id: str | None = None,
        idempotency_key: str | None = None,
        chunks: Sequence[bytes | str] | None = None,
        text: str | None = None,
        payload: bytes | None = None,
        seq: int | None = None,
        withdrawals: Sequence[int | str] | None = None,
        withdrawal_text: str | None = None,
        jurisdiction: str = "CNIPA",
    ) -> AmendmentResult:
        """Submit one amendment draft as segmented chunks and get the adjudication now.

        The draft may be passed as the positional second argument (a ``str``,
        ``bytes``, or sequence of chunks) or via ``text``/``payload``/``chunks``.
        The draft is fed through the existing chunk intake + parsing pipeline.
        Same ``idempotency_key`` (or same case+content hash) replays return the
        stored result without adding publication records.
        """
        cid = str(case_id).strip()
        if not cid:
            raise AmendmentError("case_id is required", code="INVALID_AMENDMENT_REQUEST")
        chunks, text, payload = self._absorb_positional_draft(draft, chunks, text, payload)
        pieces = self._normalize_pieces(chunks, text, payload)
        payload_hash = self._hash_pieces(pieces)
        key, aid = self._resolve_identity(cid, amendment_id, idempotency_key, payload_hash)

        # Fast idempotent replay / conflict path (also covers cross-restart resume).
        existing = self._repo.get_amendment_record(key)
        if existing is not None:
            if str(existing["payload_hash"]) != payload_hash:
                raise AmendmentIdempotencyConflictError(key)
            stored = AmendmentResult.from_dict(json.loads(str(existing["result_json"])))
            return self._mark_replayed(stored)

        # Content-level replay fence: an identical draft already applied under a
        # different retry token is a late old-draft replay and must not rewrite state.
        content_match = self._find_applied_content(cid, payload_hash, exclude_key=key)
        if content_match is not None and seq is None:
            stored = AmendmentResult.from_dict(json.loads(str(content_match["result_json"])))
            self._repo.append_amendment_audit(
                cid, "LATE_DRAFT_CONTENT_REPLAY",
                f"payload_hash={payload_hash[:12]} matched amendment {content_match['amendment_id']}",
                amendment_id=str(content_match["amendment_id"]),
            )
            return self._mark_replayed(stored)

        # Sequence fencing is performed authoritatively inside _adjudicate under the
        # service lock (after the idempotency lookup), so concurrent same-key replays
        # never trip the high-water mark race.
        # Route through the existing segmented intake entry.
        opened = self.open_amendment_stream(cid, amendment_id=aid, jurisdiction=jurisdiction)
        stream_id = opened["stream_id"]
        try:
            last_index = len(pieces) - 1
            for index, piece in enumerate(pieces):
                self.feed_amendment_chunk(
                    stream_id, piece, seq=index, is_eof=(index == last_index)
                )
            return self.complete_amendment_stream(
                stream_id,
                idempotency_key=key,
                seq=seq,
                withdrawals=withdrawals,
                withdrawal_text=withdrawal_text,
            )
        finally:
            with self._lock:
                self._streams.pop(stream_id, None)

    # Backwards/forwards-friendly aliases.
    amend = submit_amendment

    @staticmethod
    def _mark_replayed(result: AmendmentResult) -> AmendmentResult:
        return replace(
            result,
            status=AmendmentStatus.REPLAYED.value,
            replayed=True,
            publication=replace(result.publication, replayed=True),
        )

    def _find_applied_content(
        self,
        case_id: str,
        payload_hash: str,
        exclude_key: str,
    ) -> dict[str, object] | None:
        for record in self._repo.list_amendment_records(case_id):
            if str(record["idempotency_key"]) == exclude_key:
                continue
            if str(record["payload_hash"]) == payload_hash:
                return record
        return None

    # ------------------------------------------------------------------
    # Review package / queries
    # ------------------------------------------------------------------

    def ensure_case_from_dossier(self, case_id: str) -> PublicationRecord | None:
        """Bootstrap the case's first publication from a completed dossier commit."""
        with self._lock:
            current_row = self._repo.get_current_publication(case_id)
            if current_row is not None:
                return PublicationRecord.from_dict(self._publication_row_to_dict(current_row))
            return self._bootstrap_from_dossier(case_id)

    def get_review_package(self, case_id: str) -> dict[str, Any]:
        """Return the single publishable claim set and the single withdrawal record."""
        cid = str(case_id).strip()
        with self._lock:
            current_row = self._repo.get_current_publication(cid)
            if current_row is None:
                self._bootstrap_from_dossier(cid)
                current_row = self._repo.get_current_publication(cid)
            if current_row is None:
                raise AmendmentNotFoundError(cid)
            publication = PublicationRecord.from_dict(self._publication_row_to_dict(current_row))
            withdrawal_row = self._repo.get_withdrawal_record(cid)
            withdrawal = (
                WithdrawalRecord.from_dict(json.loads(str(withdrawal_row["record_json"])))
                if withdrawal_row is not None
                else publication.withdrawal_record
            )
            return {
                "case_id": cid,
                "publication_no": publication.publication_no,
                "publication_revision": publication.revision,
                "ordinal": publication.ordinal,
                "strategy": publication.strategy,
                "replaces_publication_no": publication.replaces_publication_no,
                "amendment_id": publication.amendment_id,
                "amendment_seq": publication.amendment_seq,
                "generated_at": _utc_now(),
                "claim_set": [dict(c) for c in publication.claim_set],
                "claim_count": len(publication.claim_set),
                "withdrawal_record": withdrawal.to_dict() if withdrawal is not None else None,
                "withdrawal_count": len(withdrawal.items) if withdrawal is not None else 0,
            }

    def get_publication(
        self,
        case_id: str,
        publication_no: str | None = None,
    ) -> PublicationRecord:
        if publication_no is not None:
            row = self._repo.get_publication_record(publication_no)
            if row is None or str(row["case_id"]) != str(case_id):
                raise AmendmentNotFoundError(case_id)
        else:
            row = self._repo.get_current_publication(str(case_id).strip())
            if row is None:
                raise AmendmentNotFoundError(str(case_id))
        return PublicationRecord.from_dict(self._publication_row_to_dict(row))

    def list_publications(self, case_id: str) -> list[PublicationRecord]:
        rows = self._repo.list_publication_records(str(case_id).strip())
        return [PublicationRecord.from_dict(self._publication_row_to_dict(row)) for row in rows]

    def list_publication_dicts(self, case_id: str) -> list[dict[str, Any]]:
        return [pub.to_dict() for pub in self.list_publications(case_id)]

    def get_withdrawal_record(self, case_id: str) -> WithdrawalRecord | None:
        row = self._repo.get_withdrawal_record(str(case_id).strip())
        if row is None:
            return None
        return WithdrawalRecord.from_dict(json.loads(str(row["record_json"])))

    def list_amendments(self, case_id: str) -> list[dict[str, Any]]:
        return [
            {
                "idempotency_key": str(r["idempotency_key"]),
                "amendment_id": str(r["amendment_id"]),
                "case_id": str(r["case_id"]),
                "seq": int(r["seq"]),
                "payload_hash": str(r["payload_hash"]),
                "strategy": str(r["strategy"]),
                "publication_no": str(r["publication_no"]),
                "status": str(r["status"]),
                "created_at": str(r["created_at"]),
            }
            for r in self._repo.list_amendment_records(str(case_id).strip())
        ]

    @staticmethod
    def _publication_row_to_dict(row: dict[str, object]) -> dict[str, Any]:
        data = dict(row)
        for key in ("claim_set_json", "withdrawal_record_json"):
            if key in data and isinstance(data[key], str):
                data[key.removesuffix("_json")] = json.loads(str(data[key]))
        data["claim_set"] = json.loads(str(row["claim_set_json"]))
        data["withdrawal_record"] = json.loads(str(row["withdrawal_record_json"]))
        return data

    # ------------------------------------------------------------------
    # Core adjudication + atomic persistence
    # ------------------------------------------------------------------

    def _mint_publication_no(self, case_id: str, ordinal: int) -> str:
        return f"PUB-{case_id}-{ordinal:04d}"

    def _bootstrap_from_dossier(self, case_id: str, jurisdiction: str | None = None) -> PublicationRecord | None:
        """Create ordinal-1 publication from the latest committed dossier claim tree."""
        case_row = self._repo.get_amendment_case(case_id)
        if case_row is not None and case_row.get("current_publication_no"):
            return self.get_publication(case_id)
        commit = self._repo.get_latest_commit(case_id)
        if commit is None:
            return None
        try:
            payload = json.loads(commit.claim_tree_json)
        except (json.JSONDecodeError, TypeError):
            return None
        tree_dict = payload.get("tree") if isinstance(payload, dict) else None
        claim_dicts = tree_dict.get("claims", []) if isinstance(tree_dict, dict) else []
        if not claim_dicts:
            return None

        now = _utc_now()
        pub_no = self._mint_publication_no(case_id, 1)
        clauses: list[DotDict] = []
        for index, claim_dict in enumerate(claim_dicts, start=1):
            clause = DotDict(claim_dict)
            clause["position"] = index
            clause["approval_status"] = ClauseApprovalStatus.APPROVED.value
            clause["approved_publication_no"] = pub_no
            clause["approved_at"] = commit.committed_at
            clause["content_hash"] = clause_content_hash(claim_dict)
            clause["source_amendment_seq"] = 0
            clauses.append(clause)

        edges = canonical_edges_from_clause_dicts(clauses)
        withdrawal = WithdrawalRecord(
            record_id=f"WDR-{case_id}",
            case_id=case_id,
            publication_no=pub_no,
            revision=1,
            items=(),
            updated_at=now,
        )
        publication = PublicationRecord(
            publication_no=pub_no,
            case_id=case_id,
            ordinal=1,
            revision=1,
            strategy=PublicationStrategy.INITIAL.value,
            chain_signature=fingerprint_edges(edges),
            claim_set=tuple(clauses),
            withdrawal_record=withdrawal,
            amendment_id="INITIAL_DOSSIER",
            amendment_seq=0,
            replaces_publication_no=None,
            payload_hash=commit.payload_hash,
            idempotency_key=f"initial-publication:{case_id}:{commit.idempotency_key}",
            created_at=commit.committed_at,
            updated_at=now,
        )
        jur = (jurisdiction or commit.jurisdiction or "CNIPA").strip().upper()
        case_db_row = {
            "case_id": case_id,
            "jurisdiction": jur,
            "current_publication_no": pub_no,
            "current_revision": 1,
            "applied_seq": 0,
            "last_amendment_id": "INITIAL_DOSSIER",
            "created_at": now,
            "updated_at": now,
        }
        withdrawal_db_row = {
            "record_id": withdrawal.record_id,
            "case_id": case_id,
            "publication_no": pub_no,
            "revision": 1,
            "record": withdrawal.to_dict(),
            "updated_at": now,
        }
        audit_row = {
            "case_id": case_id,
            "amendment_id": "INITIAL_DOSSIER",
            "event": "INITIAL_FROM_DOSSIER",
            "detail": f"Bootstrapped from claim commit '{commit.idempotency_key}'",
            "created_at": now,
        }
        self._repo.commit_amendment_application(
            case_row=case_db_row,
            amendment_row=None,
            publication_row=publication.to_dict(),
            withdrawal_row=withdrawal_db_row,
            audit_row=audit_row,
        )
        return publication

    def _adjudicate(
        self,
        *,
        case_id: str,
        amendment_id: str,
        idempotency_key: str | None,
        payload_hash: str,
        seq: int | None,
        tree: Any,
        validation: Any,
        quarantine: Any,
        decoded_text: str,
        chunks_accepted: int,
        bytes_accepted: int,
        withdrawals: Sequence[int | str] | None,
        withdrawal_text: str | None,
        jurisdiction: str,
    ) -> AmendmentResult:
        with self._lock:
            key = idempotency_key or f"amendment:{case_id}:{amendment_id}"

            existing = self._repo.get_amendment_record(key)
            if existing is not None:
                if str(existing["payload_hash"]) != payload_hash:
                    raise AmendmentIdempotencyConflictError(key)
                stored = AmendmentResult.from_dict(json.loads(str(existing["result_json"])))
                return self._mark_replayed(stored)

            resolved_seq = self._fence_seq(case_id, seq)

            case_row = self._repo.get_amendment_case(case_id)
            current_row = self._repo.get_current_publication(case_id) if case_row is not None else None
            if current_row is None:
                bootstrap = self._bootstrap_from_dossier(case_id, jurisdiction)
                if bootstrap is not None:
                    current_row = self._repo.get_publication_record(bootstrap.publication_no)

            withdrawal_row = self._repo.get_withdrawal_record(case_id)
            if current_row is not None:
                current_pub = PublicationRecord.from_dict(self._publication_row_to_dict(current_row))
                current_clauses = list(current_pub.claim_set)
                current_edges = canonical_edges_from_clause_dicts(current_clauses)
                existing_items = (
                    tuple(WithdrawalItem.from_dict(i)
                          for i in json.loads(str(withdrawal_row["record_json"])).get("items", []))
                    if withdrawal_row is not None
                    else ()
                )
                current_created_at = str(current_row["created_at"])
            else:
                current_pub = None
                current_clauses = []
                current_edges: dict[int, tuple[int, ...]] = {}
                existing_items = ()
                current_created_at = _utc_now()

            incoming_claims = list(
                clean_claims_away_from_directives(list(tree.claims), decoded_text or "")
            )
            incoming_edges = canonical_edges_from_claims(incoming_claims)

            directive_numbers = set(parse_withdrawal_directives(decoded_text or ""))
            directive_numbers.update(normalize_withdrawal_input(withdrawals))
            if withdrawal_text:
                directive_numbers.update(parse_withdrawal_directives(withdrawal_text))

            now = _utc_now()
            prior_by_number = {int(clause["claim_number"]): clause for clause in current_clauses}

            # Merge: untouched current clauses survive verbatim (approval continuity);
            # numbers present in the draft are replaced with freshly parsed clauses.
            merged: dict[int, DotDict] = {
                number: DotDict(clause) for number, clause in prior_by_number.items()
            }
            for claim in incoming_claims:
                claim_data = DotDict(claim.to_dict())
                content_hash = clause_content_hash(claim_data)
                prior = prior_by_number.get(int(claim.claim_number))
                if prior is not None:
                    prior_hash = str(prior.get("content_hash", ""))
                    prior_refs = tuple(
                        sorted({int(n) for n in prior.get("referenced_claims", []) if int(n) > 0})
                    )
                    incoming_refs = tuple(
                        sorted({int(n) for n in claim.referenced_claims if int(n) > 0})
                    )
                    unchanged = bool(prior_hash) and prior_hash == content_hash and prior_refs == incoming_refs
                    if unchanged:
                        claim_data["approval_status"] = ClauseApprovalStatus.APPROVED.value
                        claim_data["approved_publication_no"] = (
                            prior.get("approved_publication_no")
                            or (current_pub.publication_no if current_pub else None)
                        )
                        claim_data["approved_at"] = prior.get("approved_at") or current_created_at
                    else:
                        claim_data["approval_status"] = ClauseApprovalStatus.AMENDED.value
                else:
                    claim_data["approval_status"] = ClauseApprovalStatus.NEW.value
                claim_data["content_hash"] = content_hash
                claim_data["source_amendment_seq"] = resolved_seq
                merged[int(claim.claim_number)] = claim_data

            # Withdrawal closure: explicit parents + every transitive dependent.
            merged_edges = canonical_edges_from_clause_dicts(list(merged.values()))
            explicit_present = {n for n in directive_numbers if n in merged}
            unknown_withdrawals = tuple(sorted(directive_numbers - set(merged)))
            removed, trigger_parent, _root = closure_withdrawals(
                list(merged.keys()), merged_edges, explicit_present
            )

            new_items: list[WithdrawalItem] = []
            for number in sorted(removed):
                if number in explicit_present:
                    item = WithdrawalItem(
                        claim_number=number,
                        reason=WithdrawalReasonCode.EXPLICIT_WITHDRAWAL.value,
                        amendment_id=amendment_id,
                        amendment_seq=resolved_seq,
                        publication_no="",  # stamped after strategy decision
                        withdrawn_at=now,
                        withdrawn_parent=None,
                        detail="Explicit withdrawal directive in the amendment",
                    )
                else:
                    parent = trigger_parent.get(number)
                    item = WithdrawalItem(
                        claim_number=number,
                        reason=WithdrawalReasonCode.PARENT_WITHDRAWAL_CASCADE.value,
                        amendment_id=amendment_id,
                        amendment_seq=resolved_seq,
                        publication_no="",
                        withdrawn_at=now,
                        withdrawn_parent=parent,
                        detail=(
                            f"Dependent claim {number} excluded: its parent claim {parent} "
                            "was withdrawn"
                        ),
                    )
                new_items.append(item)
                merged.pop(number, None)

            ordered_numbers = sorted(merged.keys())
            clauses_out: list[DotDict] = []
            for position, number in enumerate(ordered_numbers, start=1):
                clause = merged[number]
                clause["position"] = position
                clauses_out.append(clause)

            effective_edges = canonical_edges_from_clause_dicts(clauses_out)
            amendment_chain_diff = diff_chains(current_edges, incoming_edges)
            effective_diff = diff_chains(current_edges, effective_edges)
            withdrawal_effect = bool(removed)

            if current_pub is None:
                strategy = PublicationStrategy.INITIAL.value
                ordinal = 1
                publication_no = self._mint_publication_no(case_id, ordinal)
                revision = 1
                replaces: str | None = None
                created_at = now
            elif effective_diff.changed or withdrawal_effect:
                strategy = PublicationStrategy.FULL_REPLACE.value
                ordinal = int(current_pub.ordinal) + 1
                publication_no = self._mint_publication_no(case_id, ordinal)
                revision = 1
                replaces = current_pub.publication_no
                created_at = now
            else:
                strategy = PublicationStrategy.KEEP_PUBLICATION_NUMBER.value
                ordinal = int(current_pub.ordinal)
                publication_no = current_pub.publication_no
                revision = int(current_pub.revision) + 1
                replaces = None
                created_at = current_pub.created_at or now

            # Stamp publication provenance on clauses approved/introduced here.
            for clause in clauses_out:
                status = str(clause.get("approval_status", ""))
                if strategy == PublicationStrategy.INITIAL.value:
                    # The first published set is the original 核定.
                    clause["approval_status"] = ClauseApprovalStatus.APPROVED.value
                    clause["approved_publication_no"] = publication_no
                    clause["approved_at"] = now
                elif status in (ClauseApprovalStatus.AMENDED.value, ClauseApprovalStatus.NEW.value):
                    clause["approved_publication_no"] = publication_no
                    clause["approved_at"] = now
                elif status == ClauseApprovalStatus.APPROVED.value and not clause.get("approved_publication_no"):
                    clause["approved_publication_no"] = publication_no
                    clause["approved_at"] = now

            stamped_items = [
                WithdrawalItem(
                    claim_number=item.claim_number,
                    reason=item.reason,
                    amendment_id=item.amendment_id,
                    amendment_seq=item.amendment_seq,
                    publication_no=publication_no,
                    withdrawn_at=item.withdrawn_at,
                    withdrawn_parent=item.withdrawn_parent,
                    detail=item.detail,
                )
                for item in new_items
            ]

            all_items = list(existing_items)
            seen_item_keys = {
                (item.claim_number, item.reason, item.amendment_id) for item in all_items
            }
            for item in stamped_items:
                key3 = (item.claim_number, item.reason, item.amendment_id)
                if key3 not in seen_item_keys:
                    all_items.append(item)
                    seen_item_keys.add(key3)
            all_items.sort(key=lambda item: (item.amendment_seq, item.claim_number, item.reason))

            if withdrawal_row is not None:
                prior_wr_revision = int(
                    json.loads(str(withdrawal_row["record_json"])).get("revision", 1)
                )
            else:
                prior_wr_revision = 0
            withdrawal_record = WithdrawalRecord(
                record_id=f"WDR-{case_id}",
                case_id=case_id,
                publication_no=publication_no,
                revision=prior_wr_revision + 1,
                items=tuple(all_items),
                updated_at=now,
            )

            publication = PublicationRecord(
                publication_no=publication_no,
                case_id=case_id,
                ordinal=ordinal,
                revision=revision,
                strategy=strategy,
                chain_signature=fingerprint_edges(effective_edges),
                claim_set=tuple(clauses_out),
                withdrawal_record=withdrawal_record,
                amendment_id=amendment_id,
                amendment_seq=resolved_seq,
                replaces_publication_no=replaces,
                payload_hash=payload_hash,
                idempotency_key=key,
                created_at=created_at,
                updated_at=now,
            )

            quarantine_counts = dict(getattr(quarantine, "counts_by_code", {}) or {})
            validation_is_valid = bool(
                validation.to_dict().get("is_valid", True) if validation is not None else True
            )
            result = AmendmentResult(
                amendment_id=amendment_id,
                case_id=case_id,
                seq=resolved_seq,
                idempotency_key=key,
                status=AmendmentStatus.APPLIED.value,
                replayed=False,
                strategy=strategy,
                chain_diff=amendment_chain_diff,
                publication=publication,
                withdrawal_record=withdrawal_record,
                chunks_accepted=chunks_accepted,
                bytes_accepted=bytes_accepted,
                claim_count=len(incoming_claims),
                validation_is_valid=validation_is_valid,
                quarantine_counts=quarantine_counts,
                unknown_withdrawals=unknown_withdrawals,
                message=self._build_message(strategy, amendment_chain_diff, removed, explicit_present),
            )

            case_db_row = {
                "case_id": case_id,
                "jurisdiction": jurisdiction,
                "current_publication_no": publication_no,
                "current_revision": revision,
                "applied_seq": max(
                    int(case_row["applied_seq"]) if case_row is not None else 0,
                    resolved_seq,
                ),
                "last_amendment_id": amendment_id,
                "created_at": (case_row or {}).get("created_at", now),
                "updated_at": now,
            }
            amendment_db_row = {
                "idempotency_key": key,
                "amendment_id": amendment_id,
                "case_id": case_id,
                "seq": resolved_seq,
                "payload_hash": payload_hash,
                "strategy": strategy,
                "publication_no": publication_no,
                "status": AmendmentStatus.APPLIED.value,
                "result_json": result.to_dict(),
                "created_at": now,
            }
            withdrawal_db_row = {
                "record_id": withdrawal_record.record_id,
                "case_id": case_id,
                "publication_no": publication_no,
                "revision": withdrawal_record.revision,
                "record": withdrawal_record.to_dict(),
                "updated_at": now,
            }
            audit_db_row = {
                "case_id": case_id,
                "amendment_id": amendment_id,
                "event": f"AMENDMENT_{strategy}",
                "detail": json.dumps(
                    {
                        "seq": resolved_seq,
                        "chain_changed": amendment_chain_diff.changed,
                        "effective_chain_changed": effective_diff.changed,
                        "withdrawn_removed": sorted(removed),
                        "publication_no": publication_no,
                        "replaces": replaces,
                    },
                    ensure_ascii=False,
                ),
                "created_at": now,
            }

            try:
                self._repo.commit_amendment_application(
                    case_row=case_db_row,
                    amendment_row=amendment_db_row,
                    publication_row=publication.to_dict(),
                    withdrawal_row=withdrawal_db_row,
                    audit_row=audit_db_row,
                )
            except sqlite3.IntegrityError:
                raced = self._repo.get_amendment_record(key)
                if raced is not None and str(raced["payload_hash"]) == payload_hash:
                    stored = AmendmentResult.from_dict(json.loads(str(raced["result_json"])))
                    return self._mark_replayed(stored)
                raise

            return result

    @staticmethod
    def _build_message(
        strategy: str,
        chain_diff: ChainDiff,
        removed: set[int],
        explicit: set[int],
    ) -> str:
        if strategy == PublicationStrategy.INITIAL.value:
            return "Initial publication created from the amendment draft"
        if strategy == PublicationStrategy.KEEP_PUBLICATION_NUMBER.value:
            return (
                "Reference chain unchanged "
                f"(signature {chain_diff.old_chain_signature[:12]}); "
                "original publication number retained with a new revision"
            )
        parts = ["Reference chain changed"]
        if chain_diff.edge_changes:
            parts.append("edge changes " + ",".join(str(c.claim_number) for c in chain_diff.edge_changes))
        if chain_diff.added_claim_numbers:
            parts.append("added nodes " + ",".join(map(str, chain_diff.added_claim_numbers)))
        if chain_diff.removed_claim_numbers:
            parts.append("removed nodes " + ",".join(map(str, chain_diff.removed_claim_numbers)))
        if removed:
            parts.append(f"withdrawal closure removed {sorted(removed)}")
        return "; ".join(parts) + "; full replacement publication minted"

    # ------------------------------------------------------------------
    # Split invariance + replay throughput/memory guard
    # ------------------------------------------------------------------

    def verify_split_invariance(
        self,
        payload: bytes | str,
        *,
        jurisdiction: str = "CNIPA",
        seed: int = 42,
        random_trials: int = 4,
    ) -> dict[str, Any]:
        """Prove arbitrary splits of an amendment draft yield identical positions/spans."""
        raw = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
        rule = self._repo.get_jurisdiction_rule(jurisdiction)
        report = self._evaluator.verify_split_equivalence(
            raw, rule=rule, seed=seed, random_trials=random_trials
        )
        return report.to_dict()

    def benchmark_replay(
        self,
        case_id: str = "AMEND-REPLAY-BENCH",
        *,
        repeats: int = 200,
        chunks: Sequence[bytes] | None = None,
        text: str | None = None,
        idempotency_key: str = "benchmark:amendment:replay",
    ) -> ReplayBenchmarkReport:
        """Replay the same amendment draft repeatedly and measure throughput + peak memory.

        Every replay after the first must be served from the idempotent record and
        must not add publication records.
        """
        repeat_count = max(1, int(repeats))
        if chunks is None:
            body = text or (
                "1. 一种重复回放验证装置，包括：(a) 第一模块和(i) 传感器。\n"
                "2. 如权利要求1所述的重复回放验证装置，所述传感器耦合至第一模块。\n"
                "3. 一种独立的校验系统，包括控制器。\n"
            )
            raw = body.encode("utf-8")
            mid = len(raw) // 2
            chunks = [raw[:mid], raw[mid:]]
        chunk_list = [bytes(c) for c in chunks]

        tracemalloc.start()
        current_mem = 0
        peak_mem = 0
        try:
            first = self.submit_amendment(
                case_id, chunks=chunk_list, idempotency_key=idempotency_key, seq=1
            )
            assert first.status == AmendmentStatus.APPLIED.value
            start = _perf_counter()
            all_replayed = True
            for _ in range(repeat_count):
                replay = self.submit_amendment(
                    case_id, chunks=chunk_list, idempotency_key=idempotency_key
                )
                if not replay.replayed:
                    all_replayed = False
            elapsed_ms = (_perf_counter() - start) * 1000.0
            current_mem, peak_mem = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        publications = self._repo.list_publication_records(case_id)
        amendments = self._repo.list_amendment_records(case_id)
        unique_numbers = {str(p["publication_no"]) for p in publications}
        elapsed_sec = max(0.001, elapsed_ms / 1000.0)
        return ReplayBenchmarkReport(
            case_id=case_id,
            replays=repeat_count,
            elapsed_ms=elapsed_ms,
            replays_per_sec=repeat_count / elapsed_sec,
            peak_memory_bytes=peak_mem,
            current_memory_bytes=current_mem,
            publication_records=len(publications),
            amendment_records=len(amendments),
            unique_publication_numbers=len(unique_numbers),
            all_replayed=all_replayed,
        )

    replay_benchmark = benchmark_replay

    # Entry-point aliases for callers using different vocabulary.
    apply_amendment = submit_amendment
    process_amendment = submit_amendment
    submit_draft = submit_amendment
    publish_claim_set = publish_initial
    fetch_review_package = get_review_package


def _perf_counter() -> float:
    import time

    return time.perf_counter()


# Naming aliases for alternative import styles used by callers/tests.
AmendmentService = AmendmentPublicationService
AmendmentPublishService = AmendmentPublicationService
AmendmentPublisher = AmendmentPublicationService
PublicationService = AmendmentPublicationService
AmendmentWorkflow = AmendmentPublicationService
