"""Reference-chain fingerprints, chain diffing, withdrawal directives, and cascade.

The "reference chain" of a claim set is the canonical numeric dependency graph
``claim_number -> sorted referenced claim numbers``.  Two amendments are adjudicated
by comparing this graph: an unchanged graph lets the case keep its publication
number; any edge/node change forces a full-version replacement.
"""

from __future__ import annotations

from collections import deque
from dataclasses import replace
import hashlib
import json
import re
import unicodedata
from typing import Iterable, Sequence

from patent_claim_parser.amendment_publish.contracts import ChainDiff, ChainEdgeChange
from patent_claim_parser.dependency_fsm.contracts import ClaimNode

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")

# A numeric list inside a withdrawal directive, e.g. "1、2和3", "1 to 3", "１，２".
_NUM_LIST = r"[0-9０-９]+(?:\s*(?:[、,，;；]|和|与|及|或|または|および|及び|und|oder|and|or|to|bis|至|到|〜|~|–|-|—)\s*[0-9０-９]+)*"

_WITHDRAWAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "zh-verb-first",
        re.compile(r"(?:撤回|撤销|撤消|取消|删除|删掉|去掉)\s*(?:权利要求|權利要求|第)?\s*(" + _NUM_LIST + r")\s*项?"),
    ),
    (
        "zh-number-first",
        re.compile(r"(?:权利要求|權利要求)\s*(" + _NUM_LIST + r")\s*(?:被)?\s*(?:撤回|撤销|撤消|取消|删除)"),
    ),
    (
        "ja-verb",
        re.compile(r"請求項\s*(" + _NUM_LIST + r")\s*(?:を)?\s*撤回"),
    ),
    (
        "ja-nominal",
        re.compile(r"請求項\s*(" + _NUM_LIST + r")\s*の\s*撤回"),
    ),
    (
        "en-verb",
        re.compile(
            r"withdraw(?:al|ing|s|n)?\s+(?:any\s+)?(?:of\s+)?claims?\s+(" + _NUM_LIST + r")",
            re.IGNORECASE,
        ),
    ),
    (
        "en-number-first",
        re.compile(
            r"claims?\s+(" + _NUM_LIST + r")\s+(?:are|is|were|was|be|have\s+been)?\s*withdrawn",
            re.IGNORECASE,
        ),
    ),
    (
        "de-verb",
        re.compile(
            r"Anspruch\s+(" + _NUM_LIST + r")\s+(?:wird|werden)?\s*(?:zurückgenommen|zurückzunehmen)",
            re.IGNORECASE,
        ),
    ),
    (
        "de-nominal",
        re.compile(r"Zurücknahme\s+(?:von\s+)?Anspruch\s+(" + _NUM_LIST + r")", re.IGNORECASE),
    ),
)

_RANGE_SEP_RE = re.compile(
    r"(\d+)\s*(?:to|bis|至|到|から|[〜~–—\-])\s*(\d+)", re.IGNORECASE
)


def normalize_number_token(token: str) -> int | None:
    """Parse one numeric token, mapping full-width digits to ASCII."""
    cleaned = unicodedata.normalize("NFKC", token).translate(_FULLWIDTH_DIGITS)
    match = re.search(r"\d+", cleaned)
    if match is None:
        return None
    return int(match.group(0))


def extract_directive_numbers(expr: str) -> list[int]:
    """Expand a directive number list, including inclusive ranges (capped at 64)."""
    numbers: list[int] = []
    seen: set[int] = set()

    def _add(value: int) -> None:
        if value > 0 and value not in seen:
            seen.add(value)
            numbers.append(value)

    remaining = expr.translate(_FULLWIDTH_DIGITS)
    for match in _RANGE_SEP_RE.finditer(remaining):
        lo, hi = int(match.group(1)), int(match.group(2))
        if 0 < lo <= hi and hi - lo <= 64:
            for value in range(lo, hi + 1):
                _add(value)
        else:
            _add(lo)
            _add(hi)
    remaining = _RANGE_SEP_RE.sub(" ", remaining)
    for raw in re.findall(r"[0-9０-９]+", remaining):
        value = normalize_number_token(raw)
        if value is not None:
            _add(value)
    return numbers


def parse_withdrawal_directives(text: str | None) -> list[int]:
    """Extract explicit withdrawn claim numbers from multilingual directive prose.

    Supports Chinese (`撤回权利要求1、2`), English (`withdraw claims 1 and 2`),
    Japanese (`請求項1を撤回`) and German (`Anspruch 1 wird zurückgenommen`).
    """
    numbers, _spans = parse_withdrawal_directives_with_spans(text)
    return numbers


def parse_withdrawal_directives_with_spans(
    text: str | None,
) -> tuple[list[int], list[tuple[int, int]]]:
    """Like :func:`parse_withdrawal_directives` but also return match char intervals."""
    if not text:
        return [], []
    found: list[int] = []
    seen: set[int] = set()
    spans: list[tuple[int, int]] = []
    for _name, pattern in _WITHDRAWAL_PATTERNS:
        for match in pattern.finditer(text):
            spans.append((match.start(), match.end()))
            for number in extract_directive_numbers(match.group(1)):
                if number not in seen:
                    seen.add(number)
                    found.append(number)
    return sorted(found), spans


def normalize_withdrawal_input(values: Iterable[int | str] | None) -> list[int]:
    """Coerce structured withdrawal numbers (ints or numeric strings) to sorted ints."""
    if not values:
        return []
    result: set[int] = set()
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            if value > 0:
                result.add(value)
        else:
            for number in extract_directive_numbers(str(value)):
                result.add(number)
    return sorted(result)


def canonical_edges_from_claims(claims: Sequence[ClaimNode]) -> dict[int, tuple[int, ...]]:
    """Build the canonical ``claim_number -> sorted unique parents`` graph from ClaimNodes."""
    edges: dict[int, tuple[int, ...]] = {}
    for claim in claims:
        parents = sorted({int(ref) for ref in claim.referenced_claims if int(ref) > 0})
        edges[int(claim.claim_number)] = tuple(parents)
    return dict(sorted(edges.items()))


def canonical_edges_from_clause_dicts(clauses: Sequence[dict]) -> dict[int, tuple[int, ...]]:
    """Build the canonical graph from serialized PublishedClause/claim dictionaries."""
    edges: dict[int, tuple[int, ...]] = {}
    for clause in clauses:
        number = int(clause["claim_number"])
        parents = sorted({int(ref) for ref in clause.get("referenced_claims", []) if int(ref) > 0})
        edges[number] = tuple(parents)
    return dict(sorted(edges.items()))


def fingerprint_edges(edges: dict[int, tuple[int, ...]]) -> str:
    """Stable SHA-256 signature of a canonical reference chain."""
    canonical = json.dumps(
        {str(number): list(parents) for number, parents in edges.items()},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def diff_chains(
    old_edges: dict[int, tuple[int, ...]],
    new_edges: dict[int, tuple[int, ...]],
) -> ChainDiff:
    """Compare two canonical graphs and report node/edge changes."""
    old_fp = fingerprint_edges(old_edges)
    new_fp = fingerprint_edges(new_edges)
    added = tuple(sorted(set(new_edges) - set(old_edges)))
    removed = tuple(sorted(set(old_edges) - set(new_edges)))
    changes: list[ChainEdgeChange] = []
    for number in sorted(set(old_edges) & set(new_edges)):
        before = tuple(old_edges[number])
        after = tuple(new_edges[number])
        if before != after:
            changes.append(ChainEdgeChange(claim_number=number, before=before, after=after))
    changed = bool(added or removed or changes) or old_fp != new_fp
    return ChainDiff(
        changed=changed,
        old_chain_signature=old_fp,
        new_chain_signature=new_fp,
        added_claim_numbers=added,
        removed_claim_numbers=removed,
        edge_changes=tuple(changes),
    )


def closure_withdrawals(
    active_numbers: Iterable[int],
    edges: dict[int, tuple[int, ...]],
    explicit: Iterable[int],
) -> tuple[set[int], dict[int, int], dict[int, int]]:
    """Compute the full withdrawal closure.

    Returns ``(removed_numbers, trigger_parent, root_parent)`` where:

    - ``removed_numbers`` includes explicit targets plus every transitive dependent;
    - ``trigger_parent[c]`` is the already-withdrawn parent whose edge forces c out;
    - ``root_parent[c]`` is the original explicit withdrawal root of the cascade.
    """
    active = {int(n) for n in active_numbers}
    roots = sorted({int(n) for n in explicit if int(n) in active})

    children: dict[int, set[int]] = {number: set() for number in active}
    for child, parents in edges.items():
        if child not in active:
            continue
        for parent in parents:
            if parent in children:
                children[parent].add(child)

    removed: set[int] = set(roots)
    trigger_parent: dict[int, int] = {}
    root_parent: dict[int, int] = {root: root for root in roots}
    queue: deque[int] = deque(roots)
    while queue:
        parent = queue.popleft()
        for child in sorted(children.get(parent, ())):
            if child in removed:
                continue
            removed.add(child)
            trigger_parent[child] = parent
            root_parent[child] = root_parent.get(parent, parent)
            queue.append(child)
    return removed, trigger_parent, root_parent


def clause_content_hash(claim_data: dict) -> str:
    """Stable content identity for a clause across amendment versions/splits."""
    identity = {
        "text": str(claim_data.get("text", "")),
        "referenced_claims": sorted(int(n) for n in claim_data.get("referenced_claims", [])),
        "kind": str(claim_data.get("kind", "")),
    }
    canonical = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def clean_claims_away_from_directives(
    claims: Sequence[ClaimNode],
    decoded_text: str,
) -> tuple[ClaimNode, ...]:
    """Remove reference edges that originate inside withdrawal-directive prose.

    A standalone directive line such as ``撤回权利要求1。`` can be absorbed by the
    FSM into the preceding claim (there is no claim header on the line), which would
    otherwise add a spurious dependency on the withdrawn parent and over-trigger the
    cascade. Reference spans whose character interval lies inside a directive match
    are dropped and the claim graph is rebuilt from the remaining reference phrases.
    """
    _numbers, directive_spans = parse_withdrawal_directives_with_spans(decoded_text or "")
    if not directive_spans:
        return tuple(claims)

    cleaned: list[ClaimNode] = []
    for claim in claims:
        kept_spans: list = []
        rebuilt_refs: list[int] = []
        seen: set[int] = set()
        filtered = False
        for reference_span in claim.reference_spans:
            inside_directive = any(
                reference_span.char_start >= start and reference_span.char_end <= end
                for start, end in directive_spans
            )
            if inside_directive:
                filtered = True
                continue
            kept_spans.append(reference_span)
            phrase = decoded_text[reference_span.char_start : reference_span.char_end]
            for number in extract_directive_numbers(phrase):
                if number > 0 and number not in seen:
                    seen.add(number)
                    rebuilt_refs.append(number)
        if not filtered:
            cleaned.append(claim)
        else:
            cleaned.append(
                replace(
                    claim,
                    referenced_claims=tuple(rebuilt_refs),
                    reference_spans=tuple(kept_spans),
                )
            )
    return tuple(cleaned)
