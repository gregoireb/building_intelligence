"""JSON and Markdown report writers for evaluation runs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def build_report(dataset_path: Path, runs: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "dataset": str(dataset_path),
        "runs": list(runs),
    }


def _fmt(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(_fmt(cell) for cell in row) + " |" for row in rows]
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    runs = report["runs"]
    lines = [
        "# QA evaluation report",
        "",
        f"- Generated: {report['generated_at']}",
        f"- Dataset: `{report['dataset']}`",
        "",
    ]

    if runs:
        k = runs[0]["config"]["k"]
        lines += ["## Retrieval (answerable questions)", ""]
        headers = ["embedding model", "chunks", "recall@1", "recall@3", f"recall@{k}", f"hit@{k}", f"mrr@{k}",
                   "cross-lingual recall@k", "top-1 sim answerable", "top-1 sim unanswerable", "separation AUC"]
        rows = []
        for run in runs:
            summary = run["retrieval"]["summary"]
            signal = summary["abstention_signal"]
            rows.append([
                f"`{run['config']['embedding_model']}`",
                run["config"]["n_chunks"],
                summary["overall"].get("recall@1"),
                summary["overall"].get("recall@3"),
                summary["overall"].get(f"recall@{k}"),
                summary["overall"].get(f"hit@{k}"),
                summary["overall"].get(f"mrr@{k}"),
                summary["cross_lingual"].get(f"recall@{k}"),
                signal["mean_top1_similarity_answerable"],
                signal["mean_top1_similarity_unanswerable"],
                signal["separation_auc"],
            ])
        lines += _table(headers, rows) + [""]

    for run in runs:
        config = run["config"]
        summary = run["retrieval"]["summary"]
        k = config["k"]
        lines += [
            f"## Run: `{config['embedding_model']}`",
            "",
            f"k={k}, chunk_size={config['chunk_size']}, overlap={config['chunk_overlap']}, "
            f"{config['n_documents']} documents / {config['n_chunks']} chunks, "
            f"{config['n_questions']} questions, ingest {config['ingest_seconds']} s.",
            "",
            "### Retrieval by language",
            "",
        ]
        rows = [
            [lang, block["n"], block.get("recall@1"), block.get(f"recall@{k}"), block.get(f"mrr@{k}")]
            for lang, block in summary["by_language"].items()
        ]
        rows.append(["monolingual", summary["monolingual"]["n"], summary["monolingual"].get("recall@1"),
                     summary["monolingual"].get(f"recall@{k}"), summary["monolingual"].get(f"mrr@{k}")])
        rows.append(["cross-lingual", summary["cross_lingual"]["n"], summary["cross_lingual"].get("recall@1"),
                     summary["cross_lingual"].get(f"recall@{k}"), summary["cross_lingual"].get(f"mrr@{k}")])
        lines += _table(["slice", "n", "recall@1", f"recall@{k}", f"mrr@{k}"], rows) + [""]

        lines += ["### Retrieval per question", ""]
        rows = []
        for record in run["retrieval"]["questions"]:
            top = record["retrieved"][0] if record["retrieved"] else {}
            rows.append([
                record["id"],
                record["language"],
                "unanswerable" if record["unanswerable"] else "",
                record.get(f"recall@{k}"),
                record.get(f"mrr@{k}"),
                f"{top.get('doc')} p.{top.get('page')}" if top else "-",
                record["top1_similarity"],
            ])
        lines += _table(["id", "lang", "type", f"recall@{k}", f"mrr@{k}", "top-1 chunk", "top-1 sim"], rows) + [""]

        answers = run.get("answers")
        if answers:
            s = answers["summary"]
            llm = config.get("llm") or {}
            lines += [
                f"### Answers ({llm.get('provider')}/{llm.get('model')}, abstention via {s['abstention_source']})",
                "",
            ]
            lines += _table(
                ["metric", "value"],
                [
                    ["questions (answerable / unanswerable)", f"{s['n_answerable']} / {s['n_unanswerable']}"],
                    ["errors", s["n_errors"]],
                    ["fact coverage (lexical)", s["fact_coverage"]],
                    ["fact coverage (judge)", s["fact_coverage_judge"]],
                    ["citation precision", s["citation_precision"]],
                    ["citation recall", s["citation_recall"]],
                    ["cited chunks within retrieval top-k", s["cited_in_retrieved"]],
                    ["mean citations on unanswerable", s["mean_citations_unanswerable"]],
                    ["abstention accuracy", s["abstention_accuracy"]],
                    ["false abstention rate (answerable refused)", s["false_abstention_rate"]],
                    ["missed abstention rate (unanswerable answered)", s["missed_abstention_rate"]],
                    ["mean latency (ms)", s["mean_latency_ms"]],
                ],
            ) + [""]
            rows = [
                [
                    r["id"],
                    r["route"],
                    r["fact_coverage"],
                    r.get("fact_coverage_judge"),
                    r["citation_precision"],
                    r["n_citations"],
                    "yes" if r["abstained"] else "no",
                    "ok" if r["abstention_correct"] else "WRONG",
                    (r["answer"] or r.get("error") or "").replace("\n", " ").replace("|", "/")[:120],
                ]
                for r in answers["questions"]
            ]
            lines += _table(
                ["id", "route", "facts", "facts (judge)", "cit. precision", "#cit.", "abstained", "abstention",
                 "answer (truncated)"],
                rows,
            ) + [""]
    return "\n".join(lines)


def write_report(report: dict[str, Any], output_dir: Path, stem: str | None = None) -> tuple[Path, Path]:
    """Write `<stem>.json` and `<stem>.md` into `output_dir`; return both paths."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = stem or "eval_" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    json_path = output_dir / f"{stem}.json"
    md_path = output_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path
