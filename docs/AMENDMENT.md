# Amendment (补正) Publication Workflow

This document specifies the ninth domain module,
`patent_claim_parser.amendment_publish` (aliased as
`patent_claim_parser.amendment`, `patent_claim_parser.amendment_service`, and
`patent_claim_parser.publication`). It implements the 补正 → 发布 adjudication
described by the product requirement while reusing the existing segmented intake
and multilingual parsing pipeline.

## Invariants (acceptance criteria)

1. **Amendments use the existing segmented entry.** Each draft is delivered as
   ordered byte chunks through `DossierIntakeManager`
   (`open_amendment_stream` / `feed_amendment_chunk`) or via
   `AmendmentPublicationService.submit_amendment(chunks=[...])`, and is decoded,
   scanned, and built by the same `IncrementalOffsetDecoder` →
   `IncrementalClauseScanner` → `PatentDependencyFSM` → `AntecedentValidator`
   pipeline as ordinary dossiers. Chunk splits never change claim order, positions,
   or dual offsets (the parser is split-invariant; the test suite verifies whole /
   1-byte / mid-multibyte / random cuts).
2. **The review side receives exactly one package per case:** one current
   publishable claim set (`GET /api/v1/cases/<id>/review` → `claim_set`) and one
   consolidated withdrawal record (`withdrawal_record`, table
   `withdrawal_records`, deterministic id `WDR-<case_id>`).
3. **Immediate adjudication.** Submission is synchronous: the result (strategy,
   chain diff, publication, withdrawal record) is returned as soon as the draft
   reaches EOF.
4. **Publication-number decision is driven by the reference chain.** The canonical
   chain is `claim_number -> sorted referenced claim numbers` with a SHA-256
   fingerprint (`chain.py`).
   - No prior publication → `INITIAL`, mint `PUB-<case>-0001`.
   - Chain identical after merge and no withdrawal closure →
     `KEEP_PUBLICATION_NUMBER`: the original `publication_no` is reused and
     `revision` is incremented (the row is updated in place).
   - Chain differs (reference edge/node change) **or** a withdrawal removes clauses
     → `FULL_REPLACE`: a new `PUB-<case>-<ordinal>` is minted with
     `replaces_publication_no` pointing at the previous number; the old row remains
     readable for downstream systems still citing it.
5. **Late old drafts cannot write replaced clauses back.**
   - Same `idempotency_key` + same payload hash (including cross-process restart
     via SQLite) → the stored `AmendmentResult` is returned with `replayed=true`
     and no record is written.
   - Same content hash under a different retry token with no sequence → the prior
     adjudication is replayed and state is untouched (audit event
     `LATE_DRAFT_CONTENT_REPLAY`).
   - A genuinely new draft carrying `seq <= applied_seq` →
     `StaleAmendmentError` (`STALE_AMENDMENT`, HTTP 409) with an audit row
     `STALE_DRAFT_REJECTED`; the current publication is never mutated.
6. **Withdrawal closure and approval continuity.** Explicit withdrawal numbers come
   from structured `withdrawals=[...]`, `withdrawal_text`, or multilingual
   directive prose (`撤回权利要求1、2`, `withdraw claims 1 and 2`,
   `請求項1を撤回`, `Anspruch 1 wird zurückgenommen`; inclusive ranges expand).
   The reverse-dependency closure removes every transitive dependent of a withdrawn
   parent: explicit targets are recorded as `EXPLICIT_WITHDRAWAL`, cascade victims
   as `PARENT_WITHDRAWAL_CASCADE` with `withdrawn_parent`. Unaffected clauses keep
   `approval_status=APPROVED` and their original `approved_publication_no` /
   `approved_at` across versions; modified/new clauses are `AMENDED` / `NEW` and
   are approved in the new publication. Directive-prose reference phrases
   absorbed into a trailing claim by the lexer are stripped from the graph so they
   cannot over-trigger the cascade.
7. **Idempotent resubmission / checkpoint resume add no publication records.**
   All state is in the same SQLite WAL database (`patent_claims.db`) with new tables
   `amendment_cases`, `amendment_records`, `publication_records`,
   `withdrawal_records`, `amendment_audit`; the case pointer, publication row,
   withdrawal record, amendment record, and audit event commit in one
   `BEGIN IMMEDIATE` transaction (`PatentRepository.commit_amendment_application`).
8. **Throughput and peak memory.** Processing is streaming with bounded intake
   buffers; repeated same-key replays short-circuit at the idempotency lookup.
   `AmendmentPublicationService.benchmark_replay` /
   `PatentParserRuntime.run_amendment_bench` / `cli amend-bench` report
   replays/sec and `tracemalloc` peak; the shipped tests assert
   `> 100 replays/s` and `< 64 MiB` peak for the default workload (observed several
   thousand/s and ~0.1 MiB for the small draft; ~256/s and ~1.2 MiB for a
   120-claim / 9.5 KB draft at 400 replays).

## Data model (JSON shapes)

- `AmendmentResult` (also returned as a plain JSON dict by runtime/HTTP):
  `amendment_id, case_id, seq, idempotency_key, status (APPLIED|REPLAYED),
  replayed, strategy, chain_changed, chain_diff{changed,old_chain_signature,
  new_chain_signature,added_claim_numbers,removed_claim_numbers,edge_changes[]},
  publication{publication_no,ordinal,revision,strategy,replaces_publication_no,
  chain_signature,claim_set[],withdrawal_record,...}, claim_set (flattened),
  withdrawal_record{record_id,case_id,publication_no,revision,total,items[]},
  chunks_accepted,bytes_accepted,parsed_claim_count,validation_is_valid,
  quarantine_counts,unknown_withdrawals,message`.
- Each `claim_set[]` entry is the full parser claim dictionary (dual
  `span`/`header_span`/`reference_spans`, `text`, `referenced_claims`,
  `sub_clauses`, …) plus `position` (1-based, claim-number order),
  `approval_status`, `approved_publication_no`, `approved_at`, `content_hash`,
  `source_amendment_seq`.
- `WithdrawalItem`: `claim_number, reason, withdrawn_parent, amendment_id,
  amendment_seq, publication_no, withdrawn_at, detail`.

## Entry points

- Python: `AmendmentPublicationService(data_dir=...)` (or pass an existing
  `PatentRepository` and/or `DossierIntakeManager`); methods
  `publish_initial`, `submit_amendment` (aliases `amend`/`apply_amendment`/
  `process_amendment`), `open_amendment_stream`/`feed_amendment_chunk`/
  `complete_amendment_stream`, `get_review_package`, `get_publication`,
  `list_publications`, `get_withdrawal_record`, `list_amendments`,
  `verify_split_invariance`, `benchmark_replay`.
- Runtime: `PatentParserRuntime(...).amendments` (alias `amendment_service`) and
  delegates `submit_amendment`, `publish_initial_publication`,
  `get_review_package`, `list_publications`,
  `get_amendment_withdrawal_record`, `run_amendment_demo`, `run_amendment_bench`.
- HTTP: routes listed in `README.md`; stale drafts map to `409 STALE_AMENDMENT`,
  key/payload conflicts to `409 amendment_idempotency_conflict`, unknown cases to
  `404`.
- CLI: `amend-demo` (full scenario with pass/fail checks), `amend-bench`, and
  `amend --case-id ... --text ... [--idempotency-key ... --seq ...
  --withdrawals 1,2]` or `amend --input request.json` (respects the global
  `--data-dir` for cross-process resume).

## End-to-end scenario exercised by `cli amend-demo`

Initial 3-claim set (claim 1 independent parent, claim 2 depends on 1, claim 3
independent) → text-only correction keeps `PUB-...-0001` at revision 2 with claim 3
still `APPROVED` → claim 2 re-pointed to claim 3 forces `FULL_REPLACE`
`PUB-...-0002` → replaying the earlier fix by its key returns `REPLAYED` and does
not roll the current set back → a seq-1 late draft after seq-3 is fenced → a fresh
case withdrawing claim 1 yields review set `[3]` with withdrawal items
`(1, EXPLICIT_WITHDRAWAL)` and `(2, PARENT_WITHDRAWAL_CASCADE, parent=1)`.
