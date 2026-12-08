"""Command-line entry point for patent_claim_parser (demo, bench, fuzz, serve)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import tempfile

from patent_claim_parser.runtime import PatentParserRuntime
from patent_claim_parser.server import serve_forever


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="patent_claim_parser",
        description="Multilingual streaming patent claim nested-clause parser CLI",
    )
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Optional writable directory for SQLite WAL persistence",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run end-to-end multilingual demo and rule propagation check")

    bench_cmd = sub.add_parser(
        "bench",
        help="Run streaming throughput, P95 latency, and tracemalloc memory benchmark",
    )
    bench_cmd.add_argument(
        "--chunks",
        type=int,
        default=1500,
        help="Number of streaming chunks to benchmark (default: 1500)",
    )
    bench_cmd.add_argument(
        "--items",
        type=int,
        default=None,
        help="Alias for --chunks",
    )

    fuzz_cmd = sub.add_parser(
        "fuzz",
        help="Run multilingual split-equivalence and malformed-stream fuzz suite",
    )
    fuzz_cmd.add_argument("--cases", type=int, default=36, help="Number of fuzz cases (default: 36)")
    fuzz_cmd.add_argument("--seed", type=int, default=42, help="Deterministic PRNG seed (default: 42)")

    sub.add_parser(
        "amend-demo",
        help="Run the amendment publication keep/replace/withdrawal/replay scenario",
    )

    amend_bench_cmd = sub.add_parser(
        "amend-bench",
        help="Benchmark repeated same-draft amendment replay throughput and peak memory",
    )
    amend_bench_cmd.add_argument(
        "--repeats",
        type=int,
        default=200,
        help="Number of identical replay submissions (default: 200)",
    )

    amend_cmd = sub.add_parser(
        "amend",
        help="Submit one amendment draft (text or JSON request) and print the adjudication",
    )
    amend_cmd.add_argument("--case-id", default=None, help="Patent case / dossier identifier")
    amend_cmd.add_argument("--text", default=None, help="Amendment claim-set text (UTF-8)")
    amend_cmd.add_argument(
        "--input",
        default=None,
        help="Path to a JSON request body (case_id/text/chunks/idempotency_key/withdrawals...)",
    )
    amend_cmd.add_argument("--seq", type=int, default=None, help="Monotonic amendment sequence")
    amend_cmd.add_argument("--idempotency-key", default=None, help="Idempotency key for the draft")
    amend_cmd.add_argument(
        "--withdrawals",
        default=None,
        help="Comma-separated claim numbers explicitly withdrawn (e.g. 1,2)",
    )
    amend_cmd.add_argument("--jurisdiction", default="CNIPA", help="Jurisdiction code (default CNIPA)")

    serve_cmd = sub.add_parser("serve", help="Start the standard-library HTTP API server")
    serve_cmd.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    serve_cmd.add_argument("--port", type=int, default=8000, help="Listen port (default: 8000)")

    return parser


def _print_json(data: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "serve":
        serve_forever(host=args.host, port=args.port, data_dir=args.data_dir)
        return 0

    if args.data_dir is not None:
        runtime = PatentParserRuntime(data_dir=Path(args.data_dir))
        try:
            return _dispatch_command(args, runtime)
        finally:
            runtime.close()

    with tempfile.TemporaryDirectory(prefix="patent_claim_cli_") as tmp_dir:
        runtime = PatentParserRuntime(data_dir=tmp_dir)
        try:
            return _dispatch_command(args, runtime)
        finally:
            runtime.close()


def _dispatch_command(args: argparse.Namespace, runtime: PatentParserRuntime) -> int:
    if args.command == "demo":
        payload = runtime.run_demo()
        _print_json(payload)
        return 0

    if args.command == "bench":
        chunk_count = args.items if args.items is not None else args.chunks
        payload = runtime.run_bench(chunks=chunk_count)
        _print_json(payload)
        return 0

    if args.command == "fuzz":
        payload = runtime.run_fuzz(cases=args.cases, seed=args.seed)
        _print_json(payload)
        return 0 if payload["passed_cases"] == payload["total_cases"] else 1

    if args.command == "amend-demo":
        payload = runtime.run_amendment_demo()
        _print_json(payload)
        return 0 if payload.get("passed") else 1

    if args.command == "amend":
        if args.input:
            body = json.loads(Path(args.input).read_text(encoding="utf-8"))
            case_id = str(body.pop("case_id", "") or args.case_id or "").strip()
            if not case_id:
                raise SystemExit("case_id is required (in --input JSON or --case-id)")
            payload = runtime.submit_amendment(case_id, **body)
        else:
            if not args.case_id or args.text is None:
                raise SystemExit("both --case-id and --text are required (or use --input)")
            withdrawals = None
            if args.withdrawals:
                withdrawals = [int(part) for part in args.withdrawals.split(",") if part.strip()]
            payload = runtime.submit_amendment(
                args.case_id,
                text=args.text,
                seq=args.seq,
                idempotency_key=args.idempotency_key,
                withdrawals=withdrawals,
                jurisdiction=args.jurisdiction,
            )
        _print_json(payload)
        return 0

    if args.command == "amend-bench":
        payload = runtime.run_amendment_bench(repeats=args.repeats)
        _print_json(payload)
        return 0 if payload.get("all_replayed") and payload.get("memory_within_limit") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
