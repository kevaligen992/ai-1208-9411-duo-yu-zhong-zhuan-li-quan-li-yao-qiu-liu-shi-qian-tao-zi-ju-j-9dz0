"""Tests for the amendment (补正) publication workflow.

Covers: segmented-entry reuse, keep-publication vs full-replace adjudication by
reference-chain diff, withdrawal closure cascade with approval continuity, late
old-draft fencing, idempotent resubmission / restart resume, split-invariant
positions, replay throughput/memory bounds, runtime wiring, and HTTP routes.
"""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from patent_claim_parser.amendment_publish import (
    AmendmentIdempotencyConflictError,
    AmendmentPublicationService,
    PublicationStrategy,
    StaleAmendmentError,
    parse_withdrawal_directives,
)
from patent_claim_parser.amendment import AmendmentService
from patent_claim_parser.amendment_service import AmendmentService as FlatAmendmentService
from patent_claim_parser.runtime import PatentParserRuntime
from patent_claim_parser.server import create_http_server


INITIAL_ZH = (
    "1. 一种固态电池热管理装置，包括复合外壳和控制器。\n"
    "2. 如权利要求1所述的固态电池热管理装置，所述控制器调节液冷流速。\n"
    "3. 一种独立的充电系统，包括充电桩和计量模块。\n"
)

TEXT_FIX_ZH = (
    "1. 一种固态电池热管理装置，包括复合相变外壳和控制器。\n"
    "2. 如权利要求1所述的固态电池热管理装置，所述控制器调节微通道液冷流速。\n"
    "3. 一种独立的充电系统，包括充电桩和计量模块。\n"
)

CHAIN_CHANGE_ZH = (
    "1. 一种固态电池热管理装置，包括复合相变外壳和控制器。\n"
    "2. 如权利要求3所述的充电系统，所述计量模块输出计量信号。\n"
    "3. 一种独立的充电系统，包括充电桩和计量模块。\n"
)

DEEP_WITHDRAWAL_ZH = (
    "1. 一种母装置，包括基座。\n"
    "2. 如权利要求1所述的母装置，包括第一模块。\n"
    "3. 如权利要求2所述的母装置，包括第二模块。\n"
    "4. 一种独立的通信系统，包括收发器。\n"
)


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestAmendmentAdjudication(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="amend-test-")
        self.tmp = self._tmp.name
        self.svc = AmendmentPublicationService(data_dir=self.tmp)

    def tearDown(self) -> None:
        self.svc.close()
        self._tmp.cleanup()

    def test_alias_classes_resolve_to_same_service(self) -> None:
        self.assertIs(AmendmentService, AmendmentPublicationService)
        self.assertIs(FlatAmendmentService, AmendmentPublicationService)

    def test_initial_publication_and_keep_number_on_chain_unchanged_fix(self) -> None:
        first = self.svc.publish_initial("CASE-KEEP", text=INITIAL_ZH, jurisdiction="CNIPA")
        self.assertEqual(first.strategy, PublicationStrategy.INITIAL.value)
        pub_no = first.publication_no
        self.assertTrue(pub_no.startswith("PUB-CASE-KEEP-"))
        self.assertEqual([c["claim_number"] for c in first.claim_set], [1, 2, 3])
        self.assertTrue(all(c["approval_status"] == "APPROVED" for c in first.claim_set))

        result = self.svc.submit_amendment(
            "CASE-KEEP", text=TEXT_FIX_ZH, idempotency_key="fix-1", seq=2
        )
        self.assertEqual(result.strategy, PublicationStrategy.KEEP_PUBLICATION_NUMBER.value)
        self.assertEqual(result.publication_no, pub_no)
        self.assertEqual(result.publication.revision, 2)
        self.assertFalse(result.chain_diff.changed)
        self.assertEqual(result["decision"], "KEEP_PUBLICATION_NUMBER")

        # Unaffected independent claim keeps its original 核定 and publication provenance.
        claim3 = next(c for c in result.claim_set if c["claim_number"] == 3)
        self.assertEqual(claim3["approval_status"], "APPROVED")
        self.assertEqual(claim3["approved_publication_no"], pub_no)
        self.assertIsNotNone(claim3["approved_at"])

        # Modified clauses are marked amended.
        claim1 = next(c for c in result.claim_set if c["claim_number"] == 1)
        self.assertEqual(claim1["approval_status"], "AMENDED")
        self.assertEqual(claim1["approved_publication_no"], pub_no)

        # KEEP reuses one publication row (updated revision), no extra publication record.
        pubs = self.svc.list_publications("CASE-KEEP")
        self.assertEqual(len(pubs), 1)
        self.assertEqual(pubs[0].publication_no, pub_no)
        self.assertEqual(pubs[0].revision, 2)

        # Review side receives exactly one claim set and one withdrawal record.
        package = self.svc.get_review_package("CASE-KEEP")
        self.assertEqual(package["publication_no"], pub_no)
        self.assertEqual(package["publication_revision"], 2)
        self.assertEqual(len(package["claim_set"]), 3)
        self.assertEqual(package["claim_count"], 3)
        self.assertIsNotNone(package["withdrawal_record"])
        self.assertEqual(package["withdrawal_record"]["total"], 0)
        self.assertEqual(package["withdrawal_record"]["record_id"], "WDR-CASE-KEEP")

    def test_chain_change_forces_full_replacement_with_new_number(self) -> None:
        initial = self.svc.publish_initial("CASE-CHAIN", text=INITIAL_ZH)
        self.svc.submit_amendment("CASE-CHAIN", text=TEXT_FIX_ZH, idempotency_key="fix", seq=2)
        replaced = self.svc.submit_amendment(
            "CASE-CHAIN", text=CHAIN_CHANGE_ZH, idempotency_key="chain", seq=3
        )

        self.assertEqual(replaced.strategy, PublicationStrategy.FULL_REPLACE.value)
        self.assertNotEqual(replaced.publication_no, initial.publication_no)
        self.assertEqual(
            replaced.publication.replaces_publication_no, initial.publication_no
        )
        self.assertTrue(replaced.chain_diff.changed)
        edge_change = next(
            c for c in replaced.chain_diff.edge_changes if c.claim_number == 2
        )
        self.assertEqual(edge_change.before, (1,))
        self.assertEqual(edge_change.after, (3,))

        pubs = self.svc.list_publications("CASE-CHAIN")
        self.assertEqual([p.ordinal for p in pubs], [1, 2])
        self.assertEqual([p.publication_no for p in pubs][0], initial.publication_no)

        package = self.svc.get_review_package("CASE-CHAIN")
        self.assertEqual(package["publication_no"], replaced.publication_no)
        claim2 = next(c for c in package["claim_set"] if c["claim_number"] == 2)
        self.assertEqual(claim2["referenced_claims"], [3])
        self.assertIn("权利要求3", claim2["text"])

        # Downstream systems still referencing the old publication number can read it;
        # the KEEP revision updated that same number in place (chain still 2 -> 1).
        old = self.svc.get_publication("CASE-CHAIN", initial.publication_no)
        self.assertEqual(old.publication_no, initial.publication_no)
        self.assertEqual(old.revision, 2)
        old_claim2 = next(c for c in old.claim_set if c["claim_number"] == 2)
        self.assertEqual(old_claim2["referenced_claims"], [1])

    def test_parent_withdrawal_cascade_and_approval_continuity(self) -> None:
        initial = self.svc.publish_initial("CASE-WD", text=INITIAL_ZH)
        result = self.svc.submit_amendment(
            "CASE-WD", text=INITIAL_ZH, idempotency_key="wd-1", seq=2, withdrawals=[1]
        )
        self.assertEqual(result.strategy, PublicationStrategy.FULL_REPLACE.value)

        package = self.svc.get_review_package("CASE-WD")
        self.assertEqual([c["claim_number"] for c in package["claim_set"]], [3])
        surviving = package["claim_set"][0]
        self.assertEqual(surviving["claim_number"], 3)
        self.assertEqual(surviving["approval_status"], "APPROVED")
        self.assertEqual(surviving["approved_publication_no"], initial.publication_no)

        record = package["withdrawal_record"]
        self.assertEqual(record["total"], 2)
        items = {item["claim_number"]: item for item in record["items"]}
        self.assertEqual(items[1]["reason"], "EXPLICIT_WITHDRAWAL")
        self.assertIsNone(items[1]["withdrawn_parent"])
        self.assertEqual(items[2]["reason"], "PARENT_WITHDRAWAL_CASCADE")
        self.assertEqual(items[2]["withdrawn_parent"], 1)
        self.assertEqual(items[1]["publication_no"], package["publication_no"])

        # The persisted withdrawal view is the same single consolidated record.
        persisted = self.svc.get_withdrawal_record("CASE-WD")
        self.assertIsNotNone(persisted)
        self.assertEqual(len(persisted.items), 2)

    def test_transitive_dependent_closure_and_unaffected_independent(self) -> None:
        self.svc.publish_initial("CASE-DEEP", text=DEEP_WITHDRAWAL_ZH)
        result = self.svc.submit_amendment(
            "CASE-DEEP",
            text=DEEP_WITHDRAWAL_ZH,
            idempotency_key="deep-wd",
            seq=2,
            withdrawals=[1],
        )
        package = self.svc.get_review_package("CASE-DEEP")
        self.assertEqual([c["claim_number"] for c in package["claim_set"]], [4])
        items = {i["claim_number"]: i for i in result.withdrawal_record.items}
        self.assertEqual(items[1].reason, "EXPLICIT_WITHDRAWAL")
        self.assertEqual(items[2].reason, "PARENT_WITHDRAWAL_CASCADE")
        self.assertEqual(items[2].withdrawn_parent, 1)
        self.assertEqual(items[3].reason, "PARENT_WITHDRAWAL_CASCADE")
        self.assertEqual(items[3].withdrawn_parent, 2)
        survivor = package["claim_set"][0]
        self.assertEqual(survivor["claim_number"], 4)
        self.assertEqual(survivor["approval_status"], "APPROVED")

    def test_late_old_draft_with_old_sequence_is_fenced(self) -> None:
        self.svc.publish_initial("CASE-STALE", text=INITIAL_ZH)
        self.svc.submit_amendment("CASE-STALE", text=TEXT_FIX_ZH,
                                  idempotency_key="fix", seq=2)
        self.svc.submit_amendment("CASE-STALE", text=CHAIN_CHANGE_ZH,
                                 idempotency_key="chain", seq=3)

        with self.assertRaises(StaleAmendmentError) as ctx:
            self.svc.submit_amendment(
                "CASE-STALE", text=INITIAL_ZH, idempotency_key="late-old", seq=1
            )
        self.assertEqual(ctx.exception.case_id, "CASE-STALE")
        self.assertEqual(ctx.exception.amendment_seq, 1)
        self.assertEqual(ctx.exception.applied_seq, 3)

        package = self.svc.get_review_package("CASE-STALE")
        self.assertEqual(package["publication_no"], "PUB-CASE-STALE-0002")
        claim2 = next(c for c in package["claim_set"] if c["claim_number"] == 2)
        self.assertEqual(claim2["referenced_claims"], [3])

        audit_events = [a["event"] for a in self.svc.repository.list_amendment_audit("CASE-STALE")]
        self.assertIn("STALE_DRAFT_REJECTED", audit_events)

    def test_same_draft_resubmission_is_idempotent(self) -> None:
        self.svc.publish_initial("CASE-IDEM", text=INITIAL_ZH)
        first = self.svc.submit_amendment(
            "CASE-IDEM", text=TEXT_FIX_ZH, idempotency_key="same-key", seq=2
        )
        self.assertFalse(first.replayed)
        pubs_before = len(self.svc.list_publications("CASE-IDEM"))
        amends_before = len(self.svc.list_amendments("CASE-IDEM"))
        self.assertEqual(pubs_before, 1)
        self.assertEqual(amends_before, 2)  # initial publication + fix

        replay = self.svc.submit_amendment(
            "CASE-IDEM", text=TEXT_FIX_ZH, idempotency_key="same-key"
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.status, "REPLAYED")
        self.assertEqual(len(self.svc.list_publications("CASE-IDEM")), pubs_before)
        self.assertEqual(len(self.svc.list_amendments("CASE-IDEM")), amends_before)

        with self.assertRaises(AmendmentIdempotencyConflictError):
            self.svc.submit_amendment(
                "CASE-IDEM", text=CHAIN_CHANGE_ZH, idempotency_key="same-key"
            )

    def test_checkpoint_resume_in_new_service_adds_no_records(self) -> None:
        db_dir = tempfile.mkdtemp(prefix="amend-resume-")
        svc1 = AmendmentPublicationService(data_dir=db_dir)
        try:
            svc1.publish_initial("CASE-RESUME", text=INITIAL_ZH)
            svc1.submit_amendment(
                "CASE-RESUME", text=TEXT_FIX_ZH, idempotency_key="resume-key", seq=2
            )
        finally:
            svc1.close()

        svc2 = AmendmentPublicationService(data_dir=db_dir)
        try:
            replay = svc2.submit_amendment(
                "CASE-RESUME", text=TEXT_FIX_ZH, idempotency_key="resume-key"
            )
            self.assertTrue(replay.replayed)
            self.assertEqual(len(svc2.list_publications("CASE-RESUME")), 1)
            self.assertEqual(len(svc2.list_amendments("CASE-RESUME")), 2)
            package = svc2.get_review_package("CASE-RESUME")
            self.assertEqual(package["publication_revision"], 2)
            self.assertEqual(len(package["claim_set"]), 3)
        finally:
            svc2.close()

    def test_late_content_replay_with_new_token_does_not_write_back(self) -> None:
        self.svc.publish_initial("CASE-CONTENT", text=INITIAL_ZH)
        self.svc.submit_amendment("CASE-CONTENT", text=TEXT_FIX_ZH,
                                 idempotency_key="fix-a", seq=2)
        self.svc.submit_amendment("CASE-CONTENT", text=CHAIN_CHANGE_ZH,
                                 idempotency_key="chain-a", seq=3)

        # Same old draft bytes, fresh retry token, no sequence -> content-level replay.
        replay = self.svc.submit_amendment(
            "CASE-CONTENT", text=TEXT_FIX_ZH, idempotency_key="retry-token-xyz"
        )
        self.assertTrue(replay.replayed)

        package = self.svc.get_review_package("CASE-CONTENT")
        self.assertEqual(package["publication_no"], "PUB-CASE-CONTENT-0002")
        claim2 = next(c for c in package["claim_set"] if c["claim_number"] == 2)
        self.assertEqual(claim2["referenced_claims"], [3])
        self.assertEqual(len(self.svc.list_publications("CASE-CONTENT")), 2)
        self.assertEqual(len(self.svc.list_amendments("CASE-CONTENT")), 3)

    def test_arbitrary_splits_yield_identical_positions_and_spans(self) -> None:
        raw = INITIAL_ZH.encode("utf-8")
        rng_cuts = [0, 17, 41, 73, 110, len(raw)]
        splits = {
            "whole": [raw],
            "1-byte": [raw[i : i + 1] for i in range(len(raw))],
            "mixed": [raw[: rng_cuts[1]], raw[rng_cuts[1] : rng_cuts[3]], raw[rng_cuts[3] :]],
            "random-cut": [raw[rng_cuts[i] : rng_cuts[i + 1]] for i in range(len(rng_cuts) - 1)],
        }
        signatures: dict[str, list[tuple]] = {}
        for name, chunks in splits.items():
            result = self.svc.publish_initial(f"SPLIT-{name}", chunks=chunks)
            self.assertEqual(result.strategy, PublicationStrategy.INITIAL.value)
            package = self.svc.get_review_package(f"SPLIT-{name}")
            signatures[name] = [
                (
                    c["claim_number"],
                    c["position"],
                    c["span"]["byte_start"],
                    c["span"]["byte_end"],
                    c["span"]["char_start"],
                    c["span"]["char_end"],
                    tuple(c["referenced_claims"]),
                )
                for c in package["claim_set"]
            ]
        base = signatures["whole"]
        self.assertEqual([row[0] for row in base], [1, 2, 3])
        self.assertEqual([row[1] for row in base], [1, 2, 3])
        for name, sig in signatures.items():
            self.assertEqual(sig, base, msg=f"split mode {name} diverged")

        invariance = self.svc.verify_split_invariance(raw, seed=5, random_trials=2)
        self.assertTrue(invariance["passed"], msg=str(invariance.get("mismatches")))

    def test_streaming_chunk_entry_api_completes_adjudication(self) -> None:
        opened = self.svc.open_amendment_stream("CASE-STREAM", amendment_id="stream-1")
        stream_id = opened["stream_id"]
        raw = INITIAL_ZH.encode("utf-8")
        pieces = [raw[:20], raw[20:80], raw[80:]]
        last = len(pieces) - 1
        for index, piece in enumerate(pieces):
            ack = self.svc.feed_amendment_chunk(
                stream_id, piece, seq=index, is_eof=(index == last)
            )
            self.assertIn(ack["status"], {"OPEN", "CLOSED_EOF"})
        result = self.svc.complete_amendment_stream(
            stream_id, idempotency_key="stream-key", seq=1
        )
        self.assertEqual(result.strategy, PublicationStrategy.INITIAL.value)
        self.assertEqual(len(result.claim_set), 3)
        self.assertEqual(result.chunks_accepted, 3)
        self.assertEqual(result.bytes_accepted, len(raw))

    def test_replay_benchmark_holds_throughput_and_memory(self) -> None:
        report = self.svc.benchmark_replay("CASE-BENCH", repeats=120)
        data = report.to_dict()
        self.assertEqual(data["replays"], 120)
        self.assertTrue(data["all_replayed"])
        self.assertEqual(data["publication_records"], 1)
        self.assertEqual(data["amendment_records"], 1)
        self.assertEqual(data["unique_publication_numbers"], 1)
        self.assertGreater(data["replays_per_sec"], 100.0)
        self.assertGreater(data["peak_memory_bytes"], 0)
        self.assertLess(data["peak_memory_bytes"], 64 * 1024 * 1024)
        self.assertTrue(data["memory_within_limit"])

    def test_concurrent_same_key_submissions_create_one_record(self) -> None:
        self.svc.publish_initial("CASE-CONC", text=INITIAL_ZH)
        errors: list[Exception] = []
        results: list[bool] = []
        barrier = threading.Barrier(8)

        def _worker() -> None:
            try:
                barrier.wait(timeout=10)
                r = self.svc.submit_amendment(
                    "CASE-CONC", text=TEXT_FIX_ZH, idempotency_key="conc-key", seq=2
                )
                results.append(r.replayed)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 8)
        self.assertIn(False, results)  # exactly one applied
        self.assertEqual(results.count(False), 1)
        self.assertEqual(len(self.svc.list_publications("CASE-CONC")), 1)
        self.assertEqual(len(self.svc.list_amendments("CASE-CONC")), 2)

    def test_multilingual_withdrawal_directive_parsing(self) -> None:
        self.assertEqual(parse_withdrawal_directives("撤回权利要求1、2和3。"), [1, 2, 3])
        self.assertEqual(parse_withdrawal_directives("撤回权利要求1至3"), [1, 2, 3])
        self.assertEqual(parse_withdrawal_directives("Withdraw claims 1 and 2."), [1, 2])
        self.assertEqual(parse_withdrawal_directives("Please withdraw claim 4."), [4])
        self.assertEqual(parse_withdrawal_directives("請求項1を撤回"), [1])
        self.assertEqual(parse_withdrawal_directives("Anspruch 3 wird zurückgenommen."), [3])
        # Ordinary reference prose must not be mistaken for a withdrawal.
        self.assertEqual(parse_withdrawal_directives("如权利要求1所述的装置"), [])
        self.assertEqual(parse_withdrawal_directives("according to claim 1"), [])


class TestRuntimeAmendmentWiring(unittest.TestCase):
    def test_runtime_dossier_bootstrap_then_amendment_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            try:
                rt.create_dossier("RT-CASE", jurisdiction="CNIPA")
                raw = INITIAL_ZH.encode("utf-8")
                cuts = [raw[:25], raw[25:90], raw[90:]]
                for index, piece in enumerate(cuts):
                    rt.ingest_chunk(
                        "RT-CASE", piece, seq=index, is_eof=(index == len(cuts) - 1)
                    )

                # Review package bootstraps the initial publication from the committed dossier tree.
                package = rt.get_review_package("RT-CASE")
                self.assertEqual([c["claim_number"] for c in package["claim_set"]], [1, 2, 3])
                self.assertEqual(package["strategy"], "INITIAL")
                initial_no = package["publication_no"]
                self.assertTrue(initial_no.startswith("PUB-RT-CASE-"))

                fix = rt.submit_amendment(
                    "RT-CASE", text=TEXT_FIX_ZH, idempotency_key="rt-fix", seq=2
                )
                self.assertEqual(fix["strategy"], "KEEP_PUBLICATION_NUMBER")
                self.assertEqual(fix["publication_no"], initial_no)

                chain = rt.submit_amendment(
                    "RT-CASE", text=CHAIN_CHANGE_ZH, idempotency_key="rt-chain", seq=3
                )
                self.assertEqual(chain["strategy"], "FULL_REPLACE")
                self.assertNotEqual(chain["publication_no"], initial_no)
                self.assertEqual(len(rt.list_publications("RT-CASE")), 2)

                # In the current chain claim 2 references claim 3; withdrawing claim 3
                # removes claim 3 and cascades to claim 2, while independent claim 1 stays.
                withdrawal = rt.submit_amendment(
                    "RT-CASE",
                    text=CHAIN_CHANGE_ZH,
                    idempotency_key="rt-wd",
                    seq=4,
                    withdrawals=[3],
                )
                self.assertEqual(withdrawal["strategy"], "FULL_REPLACE")
                review = rt.get_review_package("RT-CASE")
                self.assertEqual([c["claim_number"] for c in review["claim_set"]], [1])
                items = {i["claim_number"]: i for i in review["withdrawal_record"]["items"]}
                self.assertEqual(items[3]["reason"], "EXPLICIT_WITHDRAWAL")
                self.assertEqual(items[2]["reason"], "PARENT_WITHDRAWAL_CASCADE")
                self.assertEqual(items[2]["withdrawn_parent"], 3)
                survivor = review["claim_set"][0]
                self.assertEqual(survivor["claim_number"], 1)
                self.assertEqual(survivor["approval_status"], "APPROVED")
            finally:
                rt.close()


class TestAmendmentHttpApi(unittest.TestCase):
    def test_http_amendment_workflow_review_replay_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            rt = PatentParserRuntime(data_dir=tmp)
            server = create_http_server("127.0.0.1", 0, rt)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                status, created = _http_json(
                    f"{base}/api/v1/dossiers", "POST",
                    {"dossier_id": "HTTP-AM", "jurisdiction": "CNIPA"},
                )
                self.assertEqual(status, 201, created)

                raw = INITIAL_ZH.encode("utf-8")
                cuts = [raw[:40], raw[40:120], raw[120:]]
                for index, piece in enumerate(cuts):
                    status, ack = _http_json(
                        f"{base}/api/v1/dossiers/HTTP-AM/chunks", "POST",
                        {
                            "chunk_b64": base64.b64encode(piece).decode("ascii"),
                            "seq": index,
                            "is_eof": index == len(cuts) - 1,
                        },
                    )
                    self.assertEqual(status, 200, ack)

                status, review = _http_json(f"{base}/api/v1/cases/HTTP-AM/review")
                self.assertEqual(status, 200, review)
                self.assertEqual(len(review["claim_set"]), 3)
                initial_no = review["publication_no"]

                fix_raw = TEXT_FIX_ZH.encode("utf-8")
                fix_chunks = [
                    base64.b64encode(fix_raw[:50]).decode("ascii"),
                    base64.b64encode(fix_raw[50:]).decode("ascii"),
                ]
                fix_body = {
                    "case_id": "HTTP-AM",
                    "chunks_b64": fix_chunks,
                    "idempotency_key": "http-fix",
                    "seq": 2,
                }
                status, fix = _http_json(f"{base}/api/v1/amendments", "POST", fix_body)
                self.assertEqual(status, 200, fix)
                self.assertEqual(fix["strategy"], "KEEP_PUBLICATION_NUMBER")
                self.assertEqual(fix["publication_no"], initial_no)

                status, replay = _http_json(f"{base}/api/v1/amendments", "POST", fix_body)
                self.assertEqual(status, 200, replay)
                self.assertTrue(replay["replayed"])

                status, wd = _http_json(
                    f"{base}/api/v1/amendments", "POST",
                    {
                        "case_id": "HTTP-AM",
                        "text": INITIAL_ZH,
                        "idempotency_key": "http-wd",
                        "seq": 3,
                        "withdrawals": [1],
                    },
                )
                self.assertEqual(status, 200, wd)
                self.assertEqual(wd["strategy"], "FULL_REPLACE")

                status, review = _http_json(f"{base}/api/v1/cases/HTTP-AM/review")
                self.assertEqual(status, 200)
                self.assertEqual([c["claim_number"] for c in review["claim_set"]], [3])
                self.assertEqual(review["withdrawal_record"]["total"], 2)

                status, pubs = _http_json(f"{base}/api/v1/cases/HTTP-AM/publications")
                self.assertEqual(status, 200)
                self.assertGreaterEqual(len(pubs["publications"]), 2)

                status, stale_err = _http_json(
                    f"{base}/api/v1/amendments", "POST",
                    {
                        "case_id": "HTTP-AM",
                        "text": INITIAL_ZH,
                        "idempotency_key": "http-late",
                        "seq": 1,
                    },
                )
                self.assertEqual(status, 409)
                self.assertEqual(stale_err["error"], "STALE_AMENDMENT")

                status, routes = _http_json(f"{base}/routes")
                self.assertEqual(status, 200)
                self.assertGreaterEqual(len(routes["routes"]), 10)

                status, missing = _http_json(f"{base}/api/v1/cases/NO-SUCH-CASE/review")
                self.assertEqual(status, 404, missing)
            finally:
                server.shutdown()
                server.server_close()
                rt.close()


if __name__ == "__main__":
    unittest.main()
