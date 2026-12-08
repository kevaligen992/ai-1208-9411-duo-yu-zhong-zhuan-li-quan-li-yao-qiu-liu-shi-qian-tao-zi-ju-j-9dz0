> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# patent_claim_parser

Multilingual streaming patent claim nested-clause parser and exact UTF-8 byte/codepoint offset restorer implemented using Python 3.11 standard library modules only.

## Capabilities

- **Streaming UTF-8 & BOM Decoding (`offset_decoder`)**: Incrementally decodes split 2/3/4-byte UTF-8 sequences (CJK, Kana, German umlauts, combining marks) while maintaining exact dual byte offsets and Unicode codepoint offsets.
- **Multilingual Clause Scanning (`clause_scanner`)**: Tokenizes claim headers (`1.`, `Claim 1.`, `請求項1`, `Anspruch 1`), dependent reference clauses (`如权利要求1或2所述`, `according to claim 1 or 2`, `請求項1または2に記載`, `nach Anspruch 1 oder 2`), nested parenthetical sub-clauses `(a) ... (i) ...`, semicolons, and escaped quotes invariant to arbitrary chunk splits.
- **Nested Claim Tree State Machine (`dependency_fsm`)**: Builds independent/dependent claim trees and sub-clause hierarchies with bounded nesting depth and bounded claim sizes.
- **Antecedent & Graph Validation (`antecedent_check`)**: Supports `EARLY_EMIT` and `FULL_CLAIM_SET` modes, checks antecedent basis, blocks forward references and cycles, and enforces jurisdiction-specific multiple-dependent-on-multiple-dependent rules.
- **Quarantine & Resync Bay (`malformed_claims`)**: Isolates unclosed nested clauses, garbled UTF-8 fragments, truncated EOF claims, cyclic references, and stale rule sessions while recovering at the next valid claim boundary.
- **SQLite WAL Persistence (`patent_repo`)**: Persists versioned jurisdiction examination rules (`CNIPA`, `USPTO`, `EPO`, `JPO`) with optimistic locking, idempotent claim-tree commits, dossier checkpoints, and stale session invalidation logs.
- **Intake Backpressure (`dossier_intake`)**: Manages concurrent patent dossier streams with bounded buffers, high-watermark backpressure, and idempotent sequence tracking.
- **Boundary Verification & Benchmarks (`boundary_eval`)**: Verifies 1-byte vs random-cut vs whole-text equivalence and exact offset invariants, runs throughput/P95/`tracemalloc` benchmarks, and executes multilingual fuzzing.
- **Amendment Publication Adjudication (`amendment_publish`)**: Routes 补正 drafts through the same segmented chunk intake and parser pipeline, diffs the canonical reference chain against the current publication, and rules `KEEP_PUBLICATION_NUMBER` (chain unchanged, same 发布号 + revision bump) vs `FULL_REPLACE` (chain changed or withdrawal closure, new 发布号). Per case the review side receives exactly one current publishable claim set and one consolidated withdrawal record; late old-draft replays are sequence/content fenced and never write replaced clauses back; withdrawing a parent removes the parent and every transitive dependent while unaffected independent clauses keep their original 核定; same-draft resubmission and checkpoint resume are idempotent in SQLite; repeated replays keep throughput and peak-memory bounds.

## Quick Start

### Run Unit Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### Run CLI Commands

```bash
PYTHONPATH=src python3 -m patent_claim_parser.cli demo
PYTHONPATH=src python3 -m patent_claim_parser.cli bench --chunks 1500
PYTHONPATH=src python3 -m patent_claim_parser.cli fuzz --seed 42 --cases 40
PYTHONPATH=src python3 -m patent_claim_parser.cli amend-demo
PYTHONPATH=src python3 -m patent_claim_parser.cli amend-bench --repeats 300
PYTHONPATH=src python3 -m patent_claim_parser.cli amend --case-id CASE-1 --text "1. ..." --idempotency-key draft-1 --seq 2
PYTHONPATH=src python3 -m patent_claim_parser.cli serve --host 0.0.0.0 --port 8000
```

### Run via Docker Compose

```bash
docker compose up -d --build
curl -fsS http://127.0.0.1:18310/healthz
curl -fsS http://127.0.0.1:18310/routes
```

## HTTP API Routes

- `GET /healthz`: Service health and repository status
- `GET /routes`: Registered HTTP endpoints
- `POST /api/v1/dossiers`: Create a streaming patent dossier session pinned to an active jurisdiction rule version
- `POST /api/v1/dossiers/<id>/chunks`: Ingest a UTF-8 or base64 byte chunk (optional `is_eof: true`)
- `GET /api/v1/dossiers/<id>/claims`: Fetch parsed claim tree, validation findings, offsets, and quarantine report
- `POST /api/v1/jurisdictions`: Update a jurisdiction rule version (optimistic lock on `expected_revision`) and invalidate stale sessions
- `POST /api/v1/amendments`: Submit a segmented amendment draft (`text`, `chunks`/`chunks_b64`, or `chunk_b64`; optional `seq`, `idempotency_key`, `withdrawals`, `withdrawal_text`) and receive the keep/replace adjudication
- `GET /api/v1/amendments?case_id=<id>`: List amendment submission records for a case
- `POST /api/v1/cases/<id>/amendments`: Case-scoped amendment submission (same behavior as `POST /api/v1/amendments`)
- `GET /api/v1/cases/<id>/review`: The single publishable claim set plus the single consolidated withdrawal record for the review side
- `GET /api/v1/cases/<id>/publications`: List publication records (original number lineage and full replacements)
- `GET /api/v1/cases/<id>/withdrawals`: Fetch the consolidated withdrawal record

The amendment workflow and its adjudication rules are documented in [docs/AMENDMENT.md](docs/AMENDMENT.md).
