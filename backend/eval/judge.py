"""Optional LLM-as-judge for answer-fact support and abstention labelling.

Uses the project's provider-agnostic chat model factory (`backend.rag.llm`). Note the
judge is the same model family as the system under test by default, which can bias
scores upward; treat judge numbers as indicative and keep the lexical metrics alongside.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage

from backend.eval.dataset import QAItem

_JUDGE_SYSTEM_PROMPT = (
    "You are a strict evaluator of answers produced by a building-inspection assistant. "
    "You compare an answer with reference facts. Answers and facts may be in different "
    "languages (French, German, Dutch, English): judge meaning, not wording. "
    "Reply with a single JSON object and nothing else."
)

_JUDGE_TEMPLATE = """Question: {question}

Answer to evaluate:
<<<
{answer}
>>>

Reference facts (each line is one fact; alternatives are separated by ' | '):
{facts}

Return JSON with exactly these keys:
- "abstained": true if the answer declines to answer or states that the documents do not
  contain the requested information; false if it gives a substantive answer.
- "facts_supported": a list of booleans, one per reference fact in order, true when the
  answer states that fact (an empty list when there are no reference facts).
"""


@dataclass(frozen=True, slots=True)
class JudgeVerdict:
    abstained: bool
    facts_supported: list[bool]
    raw: str


def _reply_text(content: object) -> str:
    """Keep only plain-text blocks (reasoning models also return `thinking` blocks)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(block.get("text", "")) if isinstance(block, dict) and block.get("type", "text") == "text" else
            (block if isinstance(block, str) else "")
            for block in content
        )
    return str(content)


def _extract_json(text: str) -> dict:
    """Return the first JSON object in `text` that carries the expected keys."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            payload, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "abstained" in payload:
            return payload
    msg = f"Judge reply contains no verdict JSON object: {text[:200]!r}"
    raise ValueError(msg)


def judge_answer(model: BaseChatModel, item: QAItem, answer: str) -> JudgeVerdict:
    """Ask the LLM whether the answer abstains and which reference facts it states."""
    facts = "\n".join(f"{index}. {' | '.join(variants)}" for index, variants in enumerate(item.answer_facts, 1))
    prompt = _JUDGE_TEMPLATE.format(question=item.question, answer=answer or "(empty)", facts=facts or "(none)")
    reply = model.invoke([SystemMessage(content=_JUDGE_SYSTEM_PROMPT), HumanMessage(content=prompt)])
    content = _reply_text(reply.content)
    payload = _extract_json(content)

    supported = [bool(flag) for flag in payload.get("facts_supported", [])]
    # Pad/truncate defensively so a sloppy judge reply never misaligns facts.
    supported = (supported + [False] * len(item.answer_facts))[: len(item.answer_facts)]
    return JudgeVerdict(abstained=bool(payload.get("abstained", False)), facts_supported=supported, raw=content)
