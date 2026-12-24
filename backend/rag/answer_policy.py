"""Abstain-when-unsupported answer policy: deterministic support checks of one chat answer.

Every assistant answer gets a support status, decided by deterministic rules first:

- `unsupported`: the assistant abstained. No chunk was retrieved, or no retrieved chunk is
  within `ANSWER_ABSTAIN_MAX_DISTANCE` (cosine) and no structured tool returned data: a fixed
  reply says the project documents do not support an answer; no LLM is asked for one.
- `supported`: the answer cites at least one chunk retrieved in this turn ([chunk <id>]), or it
  rests on structured tool data only (`sql_query`, `carbon_summary`, ... returned data and no
  chunk was retrieved), every citation references a retrieved chunk, and every number of the
  answer appears in a cited source.
- `partially_supported`: there is evidence, but a check failed: no citation although chunks were
  retrieved, citations of chunks not retrieved in this turn (stripped from the answer), or numbers
  found in no cited source.

The optional LLM support check (`ANSWER_LLM_SUPPORT_CHECK`) is advisory: its verdict is recorded
next to the deterministic checks and never changes the status.

The policy only reads the turn's tool results and retrieved rows; it never queries the database.
The result (`support` record) is stored in the answer's provenance (`answer_support`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.messages import ToolMessage

SupportStatus = Literal["supported", "partially_supported", "unsupported"]
ANSWER_POLICY_VERSION = "answer-policy-v1"

# Source `type` values of tool results that reference a chunk id.
CHUNK_SOURCE_TYPES = frozenset({"chunk", "corpus_chunk"})

# Abstention reasons.
NO_RETRIEVED_CHUNKS = "no_retrieved_chunks"
LOW_RELEVANCE = "low_relevance"
EMPTY_COMPLETION = "empty_completion"


@dataclass
class Evidence:
    """What the model was given in this turn: retrieved chunks and structured tool data."""

    # chunk id -> text ("" when the tool result only listed the id).
    chunks: dict[int, str] = field(default_factory=dict)
    # chunk id -> cosine distance (None: unknown, e.g. the vector search fell back to latest chunks).
    distances: dict[int, float | None] = field(default_factory=dict)
    # Structured tool name -> its sources, for tools that returned data.
    tool_sources: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # Texts whose numbers count as evidence besides chunk texts (tool payloads, structured facts).
    data_texts: list[str] = field(default_factory=list)

    def add_chunk(self, chunk_id: int, text: str, distance: float | None) -> None:
        if text or chunk_id not in self.chunks:
            self.chunks[chunk_id] = text
        if distance is not None or chunk_id not in self.distances:
            self.distances[chunk_id] = distance

    def admissible_chunk_ids(self, max_distance: float) -> list[int]:
        """Chunks within the relevance threshold (an unknown distance is admitted)."""
        return [cid for cid, d in self.distances.items() if d is None or d <= max_distance]

    def best_distance(self) -> float | None:
        known = [d for d in self.distances.values() if d is not None]
        return min(known) if known else None


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def tool_returned_data(name: str, payload: dict[str, Any]) -> bool:
    """Whether a structured tool returned data (not just an empty result).

    `carbon_summary`: a non-empty `summary`. `sql_query`: at least one metric that is neither null
    nor zero. Other tools (and payloads without these keys): a non-empty `sources` list.
    """
    if name == "carbon_summary" and "summary" in payload:
        return bool(payload.get("summary"))
    if name == "sql_query" and isinstance(payload.get("metrics"), dict):
        return any(value not in (None, 0, 0.0, "") for value in payload["metrics"].values())
    sources = payload.get("sources")
    return isinstance(sources, list) and len(sources) > 0


def collect_agent_evidence(messages: Iterable[Any]) -> Evidence:
    """Evidence returned by the agent's tool calls in this turn."""
    evidence = Evidence()
    for message in messages:
        if not isinstance(message, ToolMessage):
            continue
        try:
            payload = json.loads(str(message.content))
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        results = payload.get("results")
        sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []
        chunk_sources = [s for s in sources if isinstance(s, dict) and s.get("type") in CHUNK_SOURCE_TYPES]
        if isinstance(results, list) or chunk_sources:
            for item in results if isinstance(results, list) else []:
                if isinstance(item, dict) and (cid := _as_int(item.get("id"))) is not None:
                    evidence.add_chunk(cid, str(item.get("text") or ""), _as_float(item.get("distance")))
            for source in chunk_sources:
                if (cid := _as_int(source.get("id"))) is not None:
                    evidence.add_chunk(cid, str(source.get("text") or ""), _as_float(source.get("distance")))
            continue
        name = message.name or "unknown_tool"
        if tool_returned_data(name, payload):
            evidence.tool_sources.setdefault(name, []).extend(s for s in sources if isinstance(s, dict))
            evidence.data_texts.append(json.dumps(payload, ensure_ascii=False, default=str))
    return evidence


def rows_evidence(rows: Iterable[dict[str, Any]], facts: str | None = None) -> Evidence:
    """Evidence of the grounded fallback: the retrieved rows and the structured facts."""
    evidence = Evidence()
    for row in rows:
        if (cid := _as_int(row.get("id"))) is not None:
            evidence.add_chunk(cid, str(row.get("text") or ""), _as_float(row.get("distance")))
    if facts:
        evidence.data_texts.append(facts)
    return evidence


# --------------------------------------------------------------------------- retrieval gate


def retrieval_gate(evidence: Evidence, max_distance: float) -> dict[str, Any]:
    """Deterministic pre-answer check: is there anything to answer from?

    Fails with `no_retrieved_chunks` when nothing was retrieved and no structured tool returned
    data, and with `low_relevance` when every retrieved chunk is farther than `max_distance`.
    """
    admissible = evidence.admissible_chunk_ids(max_distance)
    passed = bool(admissible) or bool(evidence.tool_sources)
    reason = None
    if not passed:
        reason = LOW_RELEVANCE if evidence.chunks else NO_RETRIEVED_CHUNKS
    return {
        "name": "retrieval_gate",
        "passed": passed,
        "reason": reason,
        "retrieved_chunks": len(evidence.chunks),
        "admissible_chunks": len(admissible),
        "best_distance": evidence.best_distance(),
        "max_distance": max_distance,
        "structured_tools_with_data": sorted(evidence.tool_sources),
    }


def abstention(gate_or_reason: dict[str, Any] | str) -> dict[str, Any]:
    """Support record of an abstention (status `unsupported`)."""
    if isinstance(gate_or_reason, dict):
        reason, checks = gate_or_reason.get("reason"), [gate_or_reason]
    else:
        reason, checks = gate_or_reason, []
    return {
        "policy_version": ANSWER_POLICY_VERSION,
        "status": "unsupported",
        "abstained": True,
        "reason": reason,
        "source_count": 0,
        "cited_chunk_ids": [],
        "checks": checks,
        "llm_check": None,
    }


# --------------------------------------------------------------------------- citations

_BRACKET = re.compile(r"\s?\[([^\[\]]{1,300})\]")
_CITATION_HEAD = re.compile(r"^\s*(?:chunks?|sources?)\b", re.IGNORECASE)


def check_citations(answer: str, retrieved_ids: Iterable[int]) -> tuple[str, list[int], list[int]]:
    """Validate `[chunk <id>]` citations against the chunks retrieved in this turn.

    Accepted forms: `[chunk 12]`, `[chunk 12 | Eurocodes ...]`, `[chunk 3, chunk 7]`, `[chunks 3, 7]`.
    Citations of chunks not retrieved are stripped from the answer. Returns the cleaned answer,
    the valid cited ids (first-citation order) and the stripped ids.
    """
    retrieved = set(retrieved_ids)
    cited: list[int] = []
    stripped: list[int] = []

    def _replace(match: re.Match[str]) -> str:
        inner = match.group(1)
        if not _CITATION_HEAD.match(inner):
            return match.group(0)
        head, _, _label = inner.partition("|")
        ids = [int(x) for x in re.findall(r"\d+", head)]
        if not ids:
            return match.group(0)
        valid = [i for i in ids if i in retrieved]
        for i in ids:
            target = cited if i in retrieved else stripped
            if i not in target:
                target.append(i)
        if len(valid) == len(ids):
            return match.group(0)
        if not valid:
            return ""
        prefix = " " if match.group(0).startswith(" ") else ""
        return prefix + "[" + ", ".join(f"chunk {i}" for i in valid) + "]"

    cleaned = _BRACKET.sub(_replace, answer)
    return cleaned.strip(), cited, stripped


def without_citations(text: str) -> str:
    """The text with its `[chunk <id>]` citation brackets removed (for the number check)."""
    return _BRACKET.sub(lambda m: "" if _CITATION_HEAD.match(m.group(1)) else m.group(0), text)


# --------------------------------------------------------------------------- numbers

# A number not glued to a letter (so `m2`, `CO2`, `C30` ... are not numbers), with `.`/`,` groups.
_NUMBER = re.compile(r"(?<![A-Za-z_\d])\d+(?:[.,]\d+)*")
_LIST_MARKER = re.compile(r"^\s*\d+[.)]\s", re.MULTILINE)


def _number_values(token: str) -> set[tuple[float, int]]:
    """Plausible (value, decimals) readings of a number token (`.` or `,` as decimal mark)."""
    readings: set[tuple[float, int]] = set()
    if not re.search(r"[.,]", token):
        return {(float(token), 0)}
    for decimal, thousands in ((".", ","), (",", ".")):
        parts = token.split(decimal)
        if len(parts) > 2:
            continue
        integer = parts[0].replace(thousands, "")
        groups = parts[0].split(thousands)
        if len(groups) > 1 and any(len(g) != 3 for g in groups[1:]):
            continue  # `1,5` is not a thousands grouping
        if not integer.isdigit():
            continue
        if len(parts) == 2:
            if not parts[1].isdigit():
                continue
            readings.add((float(f"{integer}.{parts[1]}"), len(parts[1])))
        else:
            readings.add((float(integer), 0))
    return readings


def _numbers(text: str) -> list[str]:
    return _NUMBER.findall(_LIST_MARKER.sub(" ", text))


def unverified_numbers(answer: str, question: str, evidence_texts: Iterable[str]) -> list[str]:
    """Numbers of the answer that appear in no evidence text (documented heuristic).

    - Numbers glued to letters (`m2`, `CO2`, the 30 of `C30/37`) and list
      markers (`1.` at a line start) are not numbers; integers 0-9 are ignored (counts, ordinals
      and floor numbers are too noisy); numbers that occur in the question are ignored.
    - `.` and `,` are both read as decimal or thousands marks; an answer number matches a source
      number when the source value rounded to the answer's decimals equals it (12.46 -> 12.5).
    """
    evidence_values: list[float] = [v for text in evidence_texts for t in _numbers(text) for v, _ in _number_values(t)]
    question_tokens = set(_numbers(question))
    unverified: list[str] = []
    for token in _numbers(answer):
        readings = _number_values(token)
        if token in question_tokens or all(d == 0 and v < 10 for v, d in readings):
            continue
        if not any(
            abs(round(e, d) - v) < 1e-9 or abs(e - v) <= 1e-9 * max(1.0, abs(v))
            for v, d in readings
            for e in evidence_values
        ):
            if token not in unverified:
                unverified.append(token)
    return unverified


# --------------------------------------------------------------------------- evaluation


def evaluate_answer(
    answer: str,
    question: str,
    evidence: Evidence,
    *,
    max_distance: float,
    number_check: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Run the deterministic checks on an LLM answer; return the cleaned answer and its support record."""
    gate = retrieval_gate(evidence, max_distance)
    cleaned, cited, stripped = check_citations(answer, evidence.chunks.keys())
    chunks_retrieved = bool(evidence.chunks)
    tool_backed = bool(evidence.tool_sources)
    checks: list[dict[str, Any]] = [gate]
    checks.append(
        {
            "name": "citations_present",
            # Not needed when the answer rests on structured tool data only (no chunk retrieved).
            "passed": bool(cited) or not chunks_retrieved,
            "cited_chunk_ids": cited,
        }
    )
    checks.append({"name": "citations_retrieved", "passed": not stripped, "stripped_chunk_ids": stripped})
    if number_check:
        evidence_texts = [evidence.chunks[i] for i in cited] if cited else list(evidence.chunks.values())
        evidence_texts = [t for t in evidence_texts if t] + evidence.data_texts
        if evidence_texts:
            missing = unverified_numbers(without_citations(cleaned), question, evidence_texts)
            checks.append({"name": "numbers_in_sources", "passed": not missing, "unverified_numbers": missing})
        else:
            checks.append({"name": "numbers_in_sources", "passed": None, "detail": "no source text to compare"})
    checks.append(
        {"name": "structured_tool_data", "passed": tool_backed, "tools": sorted(evidence.tool_sources)}
    )

    tool_source_count = sum(len(v) or 1 for v in evidence.tool_sources.values())
    failed = [c["name"] for c in checks if c["passed"] is False and c["name"] != "structured_tool_data"]
    if not gate["passed"]:
        status: SupportStatus = "unsupported"
        reason = gate["reason"]
    elif not (cited or tool_backed):
        status, reason = "partially_supported", "no_citation"
    elif failed:
        status, reason = "partially_supported", failed[0]
    else:
        status, reason = "supported", None
    return cleaned, {
        "policy_version": ANSWER_POLICY_VERSION,
        "status": status,
        "abstained": False,
        "reason": reason,
        "source_count": len(cited) + tool_source_count,
        "cited_chunk_ids": cited,
        "checks": checks,
        "llm_check": None,
    }


def parse_support_verdict(text: str) -> str:
    """Verdict of the advisory LLM check: `supported`, `partial`, `unsupported` or `unparsed`."""
    match = re.search(r"\b(UNSUPPORTED|SUPPORTED|PARTIAL)\b", text.upper())
    return match.group(1).lower() if match else "unparsed"
