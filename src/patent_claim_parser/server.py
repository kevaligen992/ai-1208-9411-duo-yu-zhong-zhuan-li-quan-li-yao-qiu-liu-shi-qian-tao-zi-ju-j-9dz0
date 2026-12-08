"""HTTP API server built exclusively with Python 3.11 http.server."""

from __future__ import annotations

import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from patent_claim_parser.amendment_publish.contracts import (
    AmendmentError,
    AmendmentIdempotencyConflictError as AmendmentIdemConflict,
    AmendmentNotFoundError,
    StaleAmendmentError,
)
from patent_claim_parser.dossier_intake.contracts import IntakeError, IntakeErrorCode
from patent_claim_parser.patent_repo.contracts import (
    IdempotencyConflictError,
    JurisdictionRuleUpdate,
    OptimisticLockError,
    RepoError,
)
from patent_claim_parser.runtime import PatentParserRuntime

REGISTERED_ROUTES: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL health check"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API routes"},
    {"method": "POST", "path": "/api/v1/dossiers", "summary": "Open a streaming patent dossier session"},
    {
        "method": "POST",
        "path": "/api/v1/dossiers/<id>/chunks",
        "summary": "Ingest a UTF-8 or base64 byte chunk into an open dossier",
    },
    {
        "method": "GET",
        "path": "/api/v1/dossiers/<id>/claims",
        "summary": "Retrieve parsed claim tree, dual offsets, validation, and quarantine report",
    },
    {
        "method": "POST",
        "path": "/api/v1/jurisdictions",
        "summary": "Update jurisdiction rules with optimistic locking and invalidate stale sessions",
    },
    {
        "method": "POST",
        "path": "/api/v1/amendments",
        "summary": "Submit a segmented amendment draft; adjudicate keep-publication vs full-replace",
    },
    {
        "method": "GET",
        "path": "/api/v1/amendments?case_id=<id>",
        "summary": "List amendment submission records for a case",
    },
    {
        "method": "POST",
        "path": "/api/v1/cases/<id>/amendments",
        "summary": "Case-scoped amendment submission (same adjudication as POST /api/v1/amendments)",
    },
    {
        "method": "GET",
        "path": "/api/v1/cases/<id>/review",
        "summary": "Fetch the single publishable claim set and single withdrawal record for review",
    },
    {
        "method": "GET",
        "path": "/api/v1/cases/<id>/publications",
        "summary": "List publication records (original number lineage and full replacements)",
    },
    {
        "method": "GET",
        "path": "/api/v1/cases/<id>/withdrawals",
        "summary": "Fetch the consolidated withdrawal record for a case",
    },
]


def _make_handler(runtime: PatentParserRuntime) -> type[BaseHTTPRequestHandler]:
    class PatentClaimRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            try:
                if path == "/healthz":
                    self._send_json(HTTPStatus.OK, runtime.health_status())
                    return
                if path == "/routes":
                    self._send_json(HTTPStatus.OK, {"routes": REGISTERED_ROUTES})
                    return
                if path == "/api/v1/amendments":
                    query = parse_qs(parsed.query)
                    case_id = str(query.get("case_id", [""])[0]).strip()
                    if not case_id:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "case_id query parameter is required"},
                        )
                        return
                    self._send_json(
                        HTTPStatus.OK,
                        {"case_id": case_id, "amendments": runtime.amendments.list_amendments(case_id)},
                    )
                    return
                if path.startswith("/api/v1/dossiers/") and path.endswith("/claims"):
                    raw_id = path[len("/api/v1/dossiers/") : -len("/claims")]
                    dossier_id = unquote(raw_id)
                    payload = runtime.get_dossier_claims(dossier_id)
                    self._send_json(HTTPStatus.OK, payload)
                    return
                if path.startswith("/api/v1/cases/") and path.endswith("/review"):
                    case_id = unquote(path[len("/api/v1/cases/") : -len("/review")])
                    self._send_json(HTTPStatus.OK, runtime.get_review_package(case_id))
                    return
                if path.startswith("/api/v1/cases/") and path.endswith("/publications"):
                    case_id = unquote(path[len("/api/v1/cases/") : -len("/publications")])
                    self._send_json(
                        HTTPStatus.OK,
                        {"case_id": case_id, "publications": runtime.list_publications(case_id)},
                    )
                    return
                if path.startswith("/api/v1/cases/") and path.endswith("/withdrawals"):
                    case_id = unquote(path[len("/api/v1/cases/") : -len("/withdrawals")])
                    record = runtime.get_amendment_withdrawal_record(case_id)
                    if record is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": "withdrawal_record_not_found", "case_id": case_id},
                        )
                        return
                    self._send_json(HTTPStatus.OK, record)
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path})
            except IntakeError as exc:
                self._handle_intake_error(exc)
            except AmendmentNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": exc.code.value, "detail": exc.message})
            except StaleAmendmentError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": exc.code.value,
                        "detail": exc.message,
                        "case_id": exc.case_id,
                        "amendment_seq": exc.amendment_seq,
                        "applied_seq": exc.applied_seq,
                    },
                )
            except AmendmentError as exc:
                status = HTTPStatus.CONFLICT if isinstance(exc, AmendmentIdemConflict) else HTTPStatus.BAD_REQUEST
                self._send_json(status, {"error": exc.code.value if hasattr(exc.code, "value") else str(exc.code),
                                         "detail": exc.message})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            try:
                body = self._read_json_body()
                if path == "/api/v1/dossiers":
                    dossier_id = str(body.get("dossier_id", "")).strip()
                    jurisdiction = str(body.get("jurisdiction", "CNIPA"))
                    emit_policy = str(body.get("emit_policy", "FULL_CLAIM_SET"))
                    if not dossier_id:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "dossier_id is required"})
                        return
                    res = runtime.create_dossier(
                        dossier_id=dossier_id,
                        jurisdiction=jurisdiction,
                        emit_policy=emit_policy,
                    )
                    self._send_json(HTTPStatus.CREATED, res)
                    return

                if path.startswith("/api/v1/dossiers/") and path.endswith("/chunks"):
                    raw_id = path[len("/api/v1/dossiers/") : -len("/chunks")]
                    dossier_id = unquote(raw_id)
                    chunk_bytes = self._extract_chunk_bytes(body)
                    seq = body.get("seq")
                    if seq is not None:
                        seq = int(seq)
                    is_eof = bool(body.get("is_eof", False))
                    idem_key = body.get("idempotency_key")
                    res = runtime.ingest_chunk(
                        dossier_id=dossier_id,
                        payload=chunk_bytes,
                        seq=seq,
                        is_eof=is_eof,
                        idempotency_key=str(idem_key) if idem_key is not None else None,
                    )
                    self._send_json(HTTPStatus.OK, res)
                    return

                if path == "/api/v1/amendments":
                    self._handle_amendment_post(runtime, body)
                    return

                if path.startswith("/api/v1/cases/") and path.endswith("/amendments"):
                    case_id = unquote(path[len("/api/v1/cases/") : -len("/amendments")])
                    body["case_id"] = case_id
                    self._handle_amendment_post(runtime, body)
                    return

                if path == "/api/v1/jurisdictions":
                    update = JurisdictionRuleUpdate(
                        jurisdiction=str(body["jurisdiction"]),
                        expected_revision=int(body["expected_revision"]),
                        allow_multi_dep_on_multi_dep=bool(body["allow_multi_dep_on_multi_dep"]),
                        allow_forward_reference=bool(body.get("allow_forward_reference", False)),
                        max_nesting_depth=int(body.get("max_nesting_depth", 6)),
                        require_antecedent_basis=bool(body.get("require_antecedent_basis", True)),
                        max_claim_bytes=int(body.get("max_claim_bytes", 32768)),
                    )
                    res = runtime.update_jurisdiction_rule(update)
                    self._send_json(HTTPStatus.OK, res)
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path})
            except (KeyError, ValueError, json.JSONDecodeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid_request: {exc}"})
            except OptimisticLockError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": "optimistic_lock_conflict",
                        "detail": str(exc),
                        "expected_revision": exc.expected_revision,
                        "actual_revision": exc.actual_revision,
                    },
                )
            except IdempotencyConflictError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "idempotency_conflict", "detail": str(exc)})
            except StaleAmendmentError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": exc.code.value,
                        "detail": exc.message,
                        "case_id": exc.case_id,
                        "amendment_seq": exc.amendment_seq,
                        "applied_seq": exc.applied_seq,
                    },
                )
            except AmendmentIdemConflict as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "amendment_idempotency_conflict", "detail": str(exc)},
                )
            except AmendmentNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": exc.code.value, "detail": exc.message})
            except AmendmentError as exc:
                code = exc.code.value if hasattr(exc.code, "value") else str(exc.code)
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": code, "detail": exc.message})
            except IntakeError as exc:
                self._handle_intake_error(exc)
            except RepoError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "repo_error", "detail": str(exc)})
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

        def _handle_intake_error(self, exc: IntakeError) -> None:
            status_map = {
                IntakeErrorCode.DOSSIER_NOT_FOUND: HTTPStatus.NOT_FOUND,
                IntakeErrorCode.DOSSIER_ALREADY_EXISTS: HTTPStatus.CONFLICT,
                IntakeErrorCode.DOSSIER_INVALIDATED: HTTPStatus.CONFLICT,
                IntakeErrorCode.DOSSIER_CLOSED: HTTPStatus.CONFLICT,
                IntakeErrorCode.BUFFER_CAPACITY_EXCEEDED: HTTPStatus.TOO_MANY_REQUESTS,
                IntakeErrorCode.CHUNK_TOO_LARGE: HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                IntakeErrorCode.OUT_OF_ORDER_SEQUENCE: HTTPStatus.BAD_REQUEST,
                IntakeErrorCode.DUPLICATE_SEQUENCE_CONFLICT: HTTPStatus.CONFLICT,
            }
            status = status_map.get(exc.code, HTTPStatus.BAD_REQUEST)
            self._send_json(status, {"error": exc.code.value, "detail": exc.message})

        def _handle_amendment_post(self, runtime: PatentParserRuntime, body: dict[str, Any]) -> None:
            case_id = str(body.get("case_id", "")).strip()
            if not case_id:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "case_id is required"})
                return
            amendment_chunks = self._extract_amendment_chunks(body)
            seq = body.get("seq")
            if seq is not None:
                seq = int(seq)
            withdrawals = body.get("withdrawals")
            withdrawal_text = body.get("withdrawal_text")
            res = runtime.submit_amendment(
                case_id,
                amendment_id=str(body["amendment_id"]) if body.get("amendment_id") else None,
                idempotency_key=str(body["idempotency_key"]) if body.get("idempotency_key") else None,
                chunks=amendment_chunks,
                seq=seq,
                withdrawals=list(withdrawals) if isinstance(withdrawals, list) else None,
                withdrawal_text=str(withdrawal_text) if withdrawal_text is not None else None,
                jurisdiction=str(body.get("jurisdiction", "CNIPA")),
            )
            self._send_json(HTTPStatus.OK, res)

        def _read_json_body(self) -> dict[str, Any]:
            content_len = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(content_len) if content_len > 0 else b"{}"
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        @staticmethod
        def _extract_chunk_bytes(body: dict[str, Any]) -> bytes:
            if "chunk_b64" in body and body["chunk_b64"] is not None:
                return base64.b64decode(str(body["chunk_b64"]).encode("ascii"))
            if "text" in body and body["text"] is not None:
                return str(body["text"]).encode("utf-8")
            if body.get("is_eof"):
                return b""
            raise ValueError("Either 'text' or 'chunk_b64' must be provided")

        @staticmethod
        def _extract_amendment_chunks(body: dict[str, Any]) -> list[bytes] | None:
            """Normalize amendment payload forms into ordered segmented byte chunks.

            Accepted forms: ``chunks`` as a list of strings or ``{text|chunk_b64}``
            objects, ``chunks_b64`` as base64 strings, or a single top-level
            ``text`` / ``chunk_b64`` / ``payload_b64`` payload.
            """
            pieces: list[bytes] = []

            def _piece_from(item: Any) -> bytes:
                if isinstance(item, str):
                    return item.encode("utf-8")
                if isinstance(item, dict):
                    if item.get("chunk_b64") is not None:
                        return base64.b64decode(str(item["chunk_b64"]).encode("ascii"))
                    if item.get("payload_b64") is not None:
                        return base64.b64decode(str(item["payload_b64"]).encode("ascii"))
                    if item.get("text") is not None:
                        return str(item["text"]).encode("utf-8")
                raise ValueError("Each amendment chunk must be a string or {text|chunk_b64}")

            if isinstance(body.get("chunks"), list):
                pieces.extend(_piece_from(item) for item in body["chunks"])
            if isinstance(body.get("chunks_b64"), list):
                pieces.extend(
                    base64.b64decode(str(item).encode("ascii")) for item in body["chunks_b64"]
                )
            if not pieces:
                if body.get("chunk_b64") is not None:
                    pieces.append(base64.b64decode(str(body["chunk_b64"]).encode("ascii")))
                elif body.get("payload_b64") is not None:
                    pieces.append(base64.b64decode(str(body["payload_b64"]).encode("ascii")))
                elif body.get("text") is not None:
                    pieces.append(str(body["text"]).encode("utf-8"))
            return pieces if pieces else None

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return PatentClaimRequestHandler


def create_http_server(
    host: str,
    port: int,
    runtime: PatentParserRuntime,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to host:port."""
    handler_cls = _make_handler(runtime)
    return ThreadingHTTPServer((host, port), handler_cls)


def serve_forever(host: str = "0.0.0.0", port: int = 8000, data_dir: str | None = None) -> None:
    """Start the HTTP server and block until interrupted."""
    runtime = PatentParserRuntime(data_dir=data_dir)
    server = create_http_server(host, port, runtime)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
