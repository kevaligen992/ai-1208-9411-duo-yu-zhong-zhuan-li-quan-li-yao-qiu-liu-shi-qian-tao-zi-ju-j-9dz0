"""Coordinator runtime wiring all eight patent claim parsing domain modules."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading

from patent_claim_parser.antecedent_check.contracts import EmitPolicy, ValidationReport
from patent_claim_parser.antecedent_check.service import AntecedentValidator
from patent_claim_parser.amendment_publish.service import AmendmentPublicationService
from patent_claim_parser.boundary_eval.service import BoundaryEvaluator
from patent_claim_parser.clause_scanner.service import IncrementalClauseScanner
from patent_claim_parser.dependency_fsm.contracts import ClaimTreeResult
from patent_claim_parser.dependency_fsm.service import PatentDependencyFSM
from patent_claim_parser.dossier_intake.contracts import (
    DossierIntakeConfig,
    IntakeError,
    IntakeErrorCode,
)
from patent_claim_parser.dossier_intake.service import DossierIntakeManager
from patent_claim_parser.malformed_claims.service import MalformedClaimBay
from patent_claim_parser.offset_decoder.service import IncrementalOffsetDecoder
from patent_claim_parser.patent_repo.contracts import (
    ClaimCommitRecord,
    JurisdictionRuleUpdate,
    JurisdictionRuleVersion,
)
from patent_claim_parser.patent_repo.service import PatentRepository


def _resolve_data_dir(data_dir: str | Path | None) -> Path:
    if data_dir is not None:
        return Path(data_dir)
    env_dir = os.environ.get("APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path("/tmp/patent_claim_parser_data")


def _load_fixture_dossiers() -> list[dict[str, str]]:
    candidates = [
        Path(__file__).resolve().parents[2] / "fixtures" / "sample_workload.json",
        Path("/app/fixtures/sample_workload.json"),
    ]
    for path in candidates:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return list(data.get("dossiers", []))
    return [
        {
            "dossier_id": "CN202610018842.1",
            "jurisdiction": "CNIPA",
            "language": "zh",
            "text": (
                "1. 一种固态电池热管理装置，包括：(a) 复合相变外壳和(i) 微通道液冷板。\n"
                "2. 如权利要求1所述的固态电池热管理装置，所述微通道液冷板内置流量阀。\n"
            ),
        },
        {
            "dossier_id": "US18/442910",
            "jurisdiction": "USPTO",
            "language": "en",
            "text": (
                "1. A neural accelerator comprising: (a) a tensor core and (b) a controller.\n"
                "2. The accelerator according to claim 1, wherein said controller schedules ops.\n"
            ),
        },
    ]


@dataclass
class _DossierPipeline:
    dossier_id: str
    rule: JurisdictionRuleVersion
    decoder: IncrementalOffsetDecoder
    scanner: IncrementalClauseScanner
    bay: MalformedClaimBay
    fsm: PatentDependencyFSM
    validator: AntecedentValidator
    lock: threading.Lock
    invalidated: bool = False
    completed: bool = False
    commit_record: ClaimCommitRecord | None = None
    last_validation: ValidationReport | None = None


class PatentParserRuntime:
    """Orchestrates intake, decoding, scanning, FSM, validation, quarantine, and WAL storage."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        intake_config: DossierIntakeConfig | None = None,
    ) -> None:
        self._data_dir = _resolve_data_dir(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._repo = PatentRepository(self._data_dir / "patent_claims.db")
        self._intake = DossierIntakeManager(config=intake_config)
        self._evaluator = BoundaryEvaluator()
        self._amendments = AmendmentPublicationService(
            repository=self._repo,
            intake=self._intake,
        )
        self._pipelines: dict[str, _DossierPipeline] = {}
        self._lock = threading.RLock()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def repository(self) -> PatentRepository:
        return self._repo

    @property
    def intake(self) -> DossierIntakeManager:
        return self._intake

    @property
    def amendments(self) -> AmendmentPublicationService:
        """Amendment publication adjudication service (shared repo + segmented intake)."""
        return self._amendments

    @property
    def amendment_service(self) -> AmendmentPublicationService:
        """Alias for :attr:`amendments`."""
        return self._amendments

    def close(self) -> None:
        self._amendments.close()
        self._repo.close()

    def health_status(self) -> dict[str, object]:
        rules = self._repo.list_jurisdiction_rules()
        with self._lock:
            active_count = len(self._pipelines)
        return {
            "status": "ok",
            "journal_mode": self._repo.get_journal_mode(),
            "active_dossiers": active_count,
            "jurisdictions": {r.jurisdiction: {"version": r.version, "revision": r.revision} for r in rules},
        }

    def create_dossier(
        self,
        dossier_id: str,
        jurisdiction: str = "CNIPA",
        emit_policy: str = "FULL_CLAIM_SET",
    ) -> dict[str, object]:
        """Initialize a streaming patent dossier session pinned to the active jurisdiction rule."""
        policy = EmitPolicy(emit_policy.upper())
        rule = self._repo.get_jurisdiction_rule(jurisdiction)
        self._intake.open_dossier(dossier_id, rule.jurisdiction, rule.version)

        bay = MalformedClaimBay(dossier_id=dossier_id, rule=rule)
        pipeline = _DossierPipeline(
            dossier_id=dossier_id,
            rule=rule,
            decoder=IncrementalOffsetDecoder(strip_leading_bom=True),
            scanner=IncrementalClauseScanner(),
            bay=bay,
            fsm=PatentDependencyFSM(dossier_id=dossier_id, rule=rule, quarantine_bay=bay),
            validator=AntecedentValidator(
                dossier_id=dossier_id,
                rule=rule,
                policy=policy,
                quarantine_bay=bay,
            ),
            lock=threading.Lock(),
        )
        with self._lock:
            self._pipelines[dossier_id] = pipeline

        checkpoint = self._repo.upsert_dossier_checkpoint(
            dossier_id=dossier_id,
            jurisdiction=rule.jurisdiction,
            pinned_version=rule.version,
            pinned_revision=rule.revision,
            status="OPEN",
            bytes_consumed=0,
            chars_emitted=0,
            last_chunk_seq=-1,
        )
        return {
            "dossier_id": dossier_id,
            "jurisdiction": rule.jurisdiction,
            "rule": rule.to_dict(),
            "emit_policy": policy.value,
            "checkpoint": checkpoint.to_dict(),
        }

    def ingest_chunk(
        self,
        dossier_id: str,
        payload: bytes,
        seq: int | None = None,
        is_eof: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Ingest one raw UTF-8 byte chunk into a dossier and advance the streaming pipeline."""
        pipeline = self._get_pipeline(dossier_id)
        with pipeline.lock:
            if pipeline.invalidated:
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_INVALIDATED,
                    f"Dossier '{dossier_id}' was invalidated by a jurisdiction rule update",
                    dossier_id=dossier_id,
                )

            current_rule = self._repo.get_jurisdiction_rule(pipeline.rule.jurisdiction)
            if current_rule.version != pipeline.rule.version:
                pipeline.invalidated = True
                pipeline.bay.record_stale_rule_version(
                    active_rule=current_rule,
                    byte_cursor=pipeline.decoder.total_bytes_consumed,
                    char_cursor=pipeline.decoder.total_chars_emitted,
                )
                raise IntakeError(
                    IntakeErrorCode.DOSSIER_INVALIDATED,
                    f"Dossier '{dossier_id}' rule version v{pipeline.rule.version} superseded by v{current_rule.version}",
                    dossier_id=dossier_id,
                )

            receipt = self._intake.ingest_chunk(
                dossier_id=dossier_id,
                payload=payload,
                seq=seq,
                is_eof=is_eof,
            )

            drained = self._intake.drain_chunks(dossier_id=dossier_id, max_chunks=64)
            newly_emitted_claims: list[int] = []
            for item in drained:
                step = pipeline.decoder.feed(item.payload, is_eof=item.is_eof)
                tokens = pipeline.scanner.feed(step.chars, is_eof=item.is_eof)
                claims = pipeline.fsm.feed(tokens)
                for claim in claims:
                    emit_step = pipeline.validator.submit_claim(claim)
                    for emitted in emit_step.newly_emitted:
                        newly_emitted_claims.append(emitted.claim_number)
                if item.is_eof:
                    pipeline.completed = True
                    pipeline.last_validation = pipeline.validator.finalize()

            status = "COMPLETED" if pipeline.completed else "STREAMING"
            checkpoint = self._repo.upsert_dossier_checkpoint(
                dossier_id=dossier_id,
                jurisdiction=pipeline.rule.jurisdiction,
                pinned_version=pipeline.rule.version,
                pinned_revision=pipeline.rule.revision,
                status=status,
                bytes_consumed=pipeline.decoder.total_bytes_consumed,
                chars_emitted=pipeline.decoder.total_chars_emitted,
                last_chunk_seq=receipt.seq,
            )

            commit_dict: dict[str, object] | None = None
            if pipeline.completed:
                tree = pipeline.fsm.build_tree()
                validation = pipeline.last_validation or pipeline.validator.finalize()
                quarantine = pipeline.bay.report()
                idem_key = idempotency_key or f"{dossier_id}:v{pipeline.rule.version}:commit"
                commit = self._repo.commit_claim_tree(
                    idempotency_key=idem_key,
                    dossier_id=dossier_id,
                    jurisdiction=pipeline.rule.jurisdiction,
                    rule_version=pipeline.rule.version,
                    claim_tree_payload={
                        "tree": tree.to_dict(),
                        "validation": validation.to_dict(),
                        "quarantine": quarantine.to_dict(),
                    },
                )
                pipeline.commit_record = commit
                commit_dict = commit.to_dict()

            return {
                "dossier_id": dossier_id,
                "seq": receipt.seq,
                "accepted_bytes": receipt.accepted_bytes,
                "deduplicated": receipt.deduplicated,
                "backpressure": receipt.backpressure.value,
                "status": status,
                "newly_emitted_claims": newly_emitted_claims,
                "checkpoint": checkpoint.to_dict(),
                "commit": commit_dict,
            }

    def get_dossier_claims(self, dossier_id: str) -> dict[str, object]:
        """Return parsed claim hierarchy, dual offsets, validation findings, and quarantine data."""
        pipeline = self._get_pipeline(dossier_id)
        with pipeline.lock:
            tree: ClaimTreeResult = pipeline.fsm.build_tree()
            validation = (
                pipeline.last_validation
                if pipeline.last_validation is not None
                else pipeline.validator.finalize()
                if pipeline.completed
                else None
            )
            quarantine = pipeline.bay.report()
            checkpoint = self._repo.get_dossier_checkpoint(dossier_id)
            return {
                "dossier_id": dossier_id,
                "jurisdiction": pipeline.rule.jurisdiction,
                "rule_version": pipeline.rule.version,
                "invalidated": pipeline.invalidated,
                "completed": pipeline.completed,
                "bom_detected": pipeline.decoder.bom_detected,
                "tree": tree.to_dict(),
                "validation": validation.to_dict() if validation is not None else None,
                "quarantine": quarantine.to_dict(),
                "checkpoint": checkpoint.to_dict() if checkpoint is not None else None,
                "commit": pipeline.commit_record.to_dict() if pipeline.commit_record else None,
            }

    def update_jurisdiction_rule(self, update: JurisdictionRuleUpdate) -> dict[str, object]:
        """Update jurisdiction rules with optimistic locking and invalidate stale active dossiers."""
        new_rule, repo_invalidated = self._repo.update_jurisdiction_rule(update)
        intake_invalidated = self._intake.invalidate_jurisdiction_sessions(
            jurisdiction=new_rule.jurisdiction,
            min_rule_version=new_rule.version,
        )
        all_invalidated = sorted(set(repo_invalidated) | set(intake_invalidated))

        with self._lock:
            pipelines = list(self._pipelines.values())
        for pipe in pipelines:
            with pipe.lock:
                if (
                    pipe.rule.jurisdiction == new_rule.jurisdiction
                    and pipe.rule.version < new_rule.version
                    and not pipe.completed
                    and not pipe.invalidated
                ):
                    pipe.invalidated = True
                    pipe.bay.record_stale_rule_version(
                        active_rule=new_rule,
                        byte_cursor=pipe.decoder.total_bytes_consumed,
                        char_cursor=pipe.decoder.total_chars_emitted,
                    )
                    if pipe.dossier_id not in all_invalidated:
                        all_invalidated.append(pipe.dossier_id)

        all_invalidated.sort()
        return {
            "rule": new_rule.to_dict(),
            "invalidated_dossiers": all_invalidated,
        }

    def run_demo(self) -> dict[str, object]:
        """Run end-to-end multilingual demo with split-equivalence and rule propagation."""
        dossiers = _load_fixture_dossiers()
        results: list[dict[str, object]] = []
        equivalence_checks: list[dict[str, object]] = []

        for idx, item in enumerate(dossiers):
            did = f"demo-{idx + 1}-{item['dossier_id']}"
            jur = item["jurisdiction"]
            text = item["text"]
            raw = (b"\xef\xbb\xbf" if idx == 0 else b"") + text.encode("utf-8")

            self.create_dossier(did, jurisdiction=jur, emit_policy="FULL_CLAIM_SET")
            # Deliver in deliberately small 7-byte slices to split CJK/Kana/umlaut bytes.
            step_size = 7
            seq = 0
            for pos in range(0, len(raw), step_size):
                piece = raw[pos : pos + step_size]
                is_last = (pos + step_size) >= len(raw)
                self.ingest_chunk(did, piece, seq=seq, is_eof=is_last)
                seq += 1

            claim_view = self.get_dossier_claims(did)
            rule = self._repo.get_jurisdiction_rule(jur)
            eq_report = self._evaluator.verify_split_equivalence(raw, rule=rule, seed=42 + idx)
            equivalence_checks.append(
                {
                    "dossier_id": did,
                    "jurisdiction": jur,
                    "passed": eq_report.passed,
                    "spans_verified": eq_report.spans_verified,
                }
            )
            results.append(
                {
                    "dossier_id": did,
                    "jurisdiction": jur,
                    "claims_parsed": len(claim_view["tree"]["claims"]),
                    "is_valid": claim_view["validation"]["is_valid"],
                    "quarantined": claim_view["quarantine"]["total_records"],
                    "bom_detected": claim_view["bom_detected"],
                }
            )

        # Demonstrate cross-module jurisdiction rule update invalidating an in-flight dossier.
        stale_id = "demo-stale-cnipa"
        self.create_dossier(stale_id, jurisdiction="CNIPA")
        self.ingest_chunk(stale_id, "1. 一种测试装置，包括传感器。".encode("utf-8"), seq=0, is_eof=False)
        cnipa_rule = self._repo.get_jurisdiction_rule("CNIPA")
        rule_update = self.update_jurisdiction_rule(
            JurisdictionRuleUpdate(
                jurisdiction="CNIPA",
                expected_revision=cnipa_rule.revision,
                allow_multi_dep_on_multi_dep=True,
                max_nesting_depth=7,
            )
        )
        stale_view = self.get_dossier_claims(stale_id)

        return {
            "dossiers": results,
            "equivalence_checks": equivalence_checks,
            "rule_propagation": {
                "updated_rule": rule_update["rule"],
                "invalidated_dossiers": rule_update["invalidated_dossiers"],
                "stale_quarantine_codes": stale_view["quarantine"]["counts_by_code"],
            },
        }

    def run_bench(self, chunks: int = 1500) -> dict[str, object]:
        rule = self._repo.get_jurisdiction_rule("CNIPA")
        report = self._evaluator.run_benchmark(chunks=chunks, rule=rule)
        return report.to_dict()

    def run_fuzz(self, cases: int = 36, seed: int = 42) -> dict[str, object]:
        rule = self._repo.get_jurisdiction_rule("CNIPA")
        report = self._evaluator.run_multilingual_fuzz(cases=cases, seed=seed, rule=rule)
        return report.to_dict()

    # ------------------------------------------------------------------
    # Amendment (补正) publication workflow
    # ------------------------------------------------------------------

    def submit_amendment(self, case_id: str, **kwargs: object) -> dict[str, object]:
        """Submit a segmented amendment draft and return the adjudication as JSON dict."""
        result = self._amendments.submit_amendment(case_id, **kwargs)  # type: ignore[arg-type]
        return result.to_dict()

    def publish_initial_publication(self, case_id: str, **kwargs: object) -> dict[str, object]:
        """Publish the initial claim set for a case (standalone or before amendments)."""
        result = self._amendments.publish_initial(case_id, **kwargs)  # type: ignore[arg-type]
        return result.to_dict()

    def get_review_package(self, case_id: str) -> dict[str, object]:
        """Return the single publishable claim set and single withdrawal record for review."""
        return self._amendments.get_review_package(case_id)

    def list_publications(self, case_id: str) -> list[dict[str, object]]:
        return self._amendments.list_publication_dicts(case_id)

    def get_amendment_withdrawal_record(self, case_id: str) -> dict[str, object] | None:
        record = self._amendments.get_withdrawal_record(case_id)
        return record.to_dict() if record is not None else None

    # Vocabulary aliases for alternate callers.
    submit_correction = submit_amendment
    apply_amendment = submit_amendment
    process_amendment = submit_amendment

    def amendment_review_package(self, case_id: str) -> dict[str, object]:
        return self.get_review_package(case_id)

    def run_amendment_bench(self, repeats: int = 200) -> dict[str, object]:
        """Measure repeated same-draft replay throughput and tracemalloc peak memory."""
        report = self._amendments.benchmark_replay(repeats=repeats)
        return report.to_dict()

    def run_amendment_demo(self) -> dict[str, object]:
        """Exercise keep/replace adjudication, withdrawal cascade, and replay fencing."""
        svc = self._amendments
        checks: list[dict[str, object]] = []

        def _check(name: str, passed: bool, detail: object = "") -> None:
            checks.append({"check": name, "passed": bool(passed), "detail": detail})

        case_keep = "DEMO-AMEND-KEEP"
        initial_text = (
            "1. 一种固态电池热管理装置，包括复合外壳和控制器。\n"
            "2. 如权利要求1所述的固态电池热管理装置，所述控制器调节液冷流速。\n"
            "3. 一种独立的充电系统，包括充电桩和计量模块。\n"
        )
        first = svc.publish_initial(case_keep, text=initial_text, jurisdiction="CNIPA")
        _check("initial_publication_number", first.publication_no.startswith("PUB-"),
               first.publication_no)
        _check("initial_three_claims", len(first.claim_set) == 3, len(first.claim_set))

        # Text-only correction: reference chain untouched -> keep original publication number.
        fix_text = (
            "1. 一种固态电池热管理装置，包括复合相变外壳和控制器。\n"
            "2. 如权利要求1所述的固态电池热管理装置，所述控制器调节微通道液冷流速。\n"
            "3. 一种独立的充电系统，包括充电桩和计量模块。\n"
        )
        keep = svc.submit_amendment(
            case_keep, text=fix_text, idempotency_key=f"{case_keep}:fix-1", seq=2
        )
        _check("text_fix_keeps_publication_number",
               keep.strategy == "KEEP_PUBLICATION_NUMBER"
               and keep.publication_no == first.publication_no,
               {"strategy": keep.strategy, "publication_no": keep.publication_no})
        unchanged_indep = next(c for c in keep.claim_set if c["claim_number"] == 3)
        _check("unaffected_independent_keeps_approval",
               unchanged_indep["approval_status"] == "APPROVED"
               and unchanged_indep["approved_publication_no"] == first.publication_no,
               unchanged_indep.get("approval_status"))

        # Reference-chain change: claim 2 now references claim 3 -> full replacement.
        chain_text = (
            "1. 一种固态电池热管理装置，包括复合相变外壳和控制器。\n"
            "2. 如权利要求3所述的充电系统，所述计量模块输出计量信号。\n"
            "3. 一种独立的充电系统，包括充电桩和计量模块。\n"
        )
        replace = svc.submit_amendment(
            case_keep, text=chain_text, idempotency_key=f"{case_keep}:chain-1", seq=3
        )
        _check("chain_change_full_replace",
               replace.strategy == "FULL_REPLACE"
               and replace.publication_no != first.publication_no
               and replace.publication.replaces_publication_no == first.publication_no,
               {"strategy": replace.strategy, "new": replace.publication_no,
                "replaces": replace.publication.replaces_publication_no})

        # Replaying the earlier text-fix draft with its original key adds no records
        # and never rolls the current replacement back.
        replay = svc.submit_amendment(
            case_keep, text=fix_text, idempotency_key=f"{case_keep}:fix-1"
        )
        package_after_replay = svc.get_review_package(case_keep)
        _check("same_draft_replay_is_replayed", replay.replayed is True, replay.status)
        _check("replay_does_not_write_back",
               package_after_replay["publication_no"] == replace.publication_no
               and any(c["claim_number"] == 2 and "权利要求3" in c["text"]
                       for c in package_after_replay["claim_set"]),
               package_after_replay["publication_no"])
        pub_count = len(svc.list_publications(case_keep))
        _check("publication_records_count_stable", pub_count == 2, pub_count)

        # A genuinely late old draft with an old sequence is fenced.
        stale_error: str = ""
        try:
            svc.submit_amendment(
                case_keep, text=initial_text, idempotency_key=f"{case_keep}:late-old", seq=1
            )
        except Exception as exc:  # noqa: BLE001 - demo records the typed fence
            stale_error = type(exc).__name__
        package_after_stale = svc.get_review_package(case_keep)
        _check("late_old_draft_fenced", stale_error == "StaleAmendmentError", stale_error)
        _check("stale_draft_did_not_restore_clauses",
               package_after_stale["publication_no"] == replace.publication_no
               and len(package_after_stale["claim_set"]) == 3,
               package_after_stale["publication_no"])

        # Withdrawal cascade on a fresh case: withdraw parent claim 1.
        case_wd = "DEMO-AMEND-WITHDRAW"
        svc.publish_initial(case_wd, text=initial_text, jurisdiction="CNIPA")
        wd = svc.submit_amendment(
            case_wd,
            text=initial_text,
            idempotency_key=f"{case_wd}:withdraw-1",
            seq=2,
            withdrawals=[1],
        )
        wd_package = svc.get_review_package(case_wd)
        numbers = [c["claim_number"] for c in wd_package["claim_set"]]
        claim3 = next(c for c in wd_package["claim_set"] if c["claim_number"] == 3)
        _check("parent_and_dependent_removed", numbers == [3], numbers)
        _check("unaffected_independent_retains_original_approval",
               claim3["approval_status"] == "APPROVED"
               and claim3["approved_publication_no"].startswith(f"PUB-{case_wd}-"),
               claim3.get("approval_status"))
        reasons = {(i["claim_number"], i["reason"], i.get("withdrawn_parent"))
                   for i in wd_package["withdrawal_record"]["items"]}
        _check("single_withdrawal_record_has_explicit_and_cascade",
               (1, "EXPLICIT_WITHDRAWAL", None) in reasons
               and (2, "PARENT_WITHDRAWAL_CASCADE", 1) in reasons,
               sorted(map(str, reasons)))
        _check("withdrawal_forced_full_replace",
               wd.strategy == "FULL_REPLACE", wd.strategy)

        bench = svc.benchmark_replay("DEMO-AMEND-BENCH", repeats=100)
        _check("replay_benchmark_within_bounds",
               bench.all_replayed and bench.publication_records == 1
               and bench.peak_memory_bytes < 64 * 1024 * 1024
               and bench.replays_per_sec > 50,
               bench.to_dict())

        return {
            "checks": checks,
            "passed": all(c["passed"] for c in checks),
            "keep_case": {
                "case_id": case_keep,
                "publications": svc.list_publication_dicts(case_keep),
                "review_package": svc.get_review_package(case_keep),
            },
            "withdrawal_case": wd_package,
            "replay_benchmark": bench.to_dict(),
        }

    def _get_pipeline(self, dossier_id: str) -> _DossierPipeline:
        with self._lock:
            pipeline = self._pipelines.get(dossier_id)
        if pipeline is None:
            raise IntakeError(
                IntakeErrorCode.DOSSIER_NOT_FOUND,
                f"Dossier '{dossier_id}' not found",
                dossier_id=dossier_id,
            )
        return pipeline
