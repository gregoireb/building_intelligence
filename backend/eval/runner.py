"""Evaluation runner: ingest the corpus, run retrieval and (optionally) answer evaluation.

The system under test is the production stack, unchanged:
    PDFs -> `pipeline.orchestrator.ingest_file` -> pgvector -> `db.search_similar_chunks`
for retrieval, and `rag.chain.run_chat_graph` (LangGraph agent + grounded fallback) for
answers. The runner only observes inputs/outputs, so a metric change always reflects a
change in the product code, the configuration (embedding model, chunking) or the data.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from backend.core.config import settings
from backend.db.database import (
    Connection,
    create_file,
    create_project,
    json_value,
    search_similar_chunks,
)
from backend.db.tenancy import DEFAULT_TENANT_SLUG, TenantContext, tenant_context_for_slug, tenant_tx
from backend.eval.corpus import render_corpus
from backend.eval.dataset import Corpus, QAItem
from backend.eval.metrics import (
    RetrievedChunk,
    citation_scores,
    fact_coverage,
    hit_at_k,
    looks_like_abstention,
    mean_or_none,
    recall_at_k,
    reciprocal_rank,
    relevance_matrix,
)

logger = logging.getLogger(__name__)

# Cut-offs always reported next to the requested k (capped at the retrieval depth).
REPORTED_CUTOFFS: tuple[int, ...] = (1, 3, 5, 10)

AnswerFn = Callable[[Connection, int, str], dict[str, Any]]


# --------------------------------------------------------------------------- environment


@contextmanager
def use_embedding_model(model_name: str) -> Iterator[None]:
    """Temporarily switch `settings.EMBEDDING_MODEL` (and the cached encoder)."""
    from backend.rag.embedder import load_model

    previous = settings.EMBEDDING_MODEL
    settings.EMBEDDING_MODEL = model_name
    load_model.cache_clear()
    try:
        yield
    finally:
        settings.EMBEDDING_MODEL = previous
        load_model.cache_clear()


@contextmanager
def temporary_database(base_url: str | None = None) -> Iterator[str]:
    """Create a throw-away database on the configured server and drop it afterwards.

    A fresh database per run keeps evaluations isolated from real projects and lets each
    embedding model create a `chunk_embeddings` table with its own vector dimension.
    """
    server_url = base_url or settings.EVAL_DATABASE_URL or settings.migration_database_url
    admin_conninfo = make_conninfo(server_url, dbname="postgres")
    db_name = f"bi_eval_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_conninfo, autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    params = conninfo_to_dict(admin_conninfo)
    params["dbname"] = db_name
    try:
        yield make_conninfo(**params)
    finally:
        with psycopg.connect(admin_conninfo, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))


def ingest_corpus(conn: Connection, corpus: Corpus, workdir: Path, tenant: TenantContext) -> int:
    """Render the corpus to PDFs and ingest them into a new project of `tenant`; return its id."""
    from backend.pipeline.orchestrator import ingest_file

    tenant = tenant.for_job("eval")
    with tenant_tx(conn, tenant):
        project_id = create_project(conn, name="QA evaluation corpus", description="Synthetic eval corpus")
    for doc_id, pdf_path in render_corpus(corpus, workdir).items():
        with tenant_tx(conn, tenant):
            file_id = create_file(
                connection=conn,
                project_id=project_id,
                filename=pdf_path.name,
                file_type="pdf",
                file_path=str(pdf_path),  # outside the storage root: eval workdir
                status="pending",
            )
        result = asyncio.run(
            ingest_file(project_id=project_id, file_id=file_id, file_path=pdf_path, conn=conn, tenant=tenant)
        )
        if result.get("status") not in {"success", "partial"}:
            msg = f"Ingestion of '{doc_id}' failed: {result.get('error_msg')}"
            raise RuntimeError(msg)
    return project_id


def load_chunk_index(conn: Connection, project_id: int, tenant: TenantContext) -> dict[int, RetrievedChunk]:
    """Map every project chunk id to its source document id, page and text."""
    with tenant_tx(conn, tenant):
        rows = conn.execute(
            """
            SELECT c.id, c.text, c.metadata, f.filename
            FROM chunks c
            LEFT JOIN files f ON f.id = c.file_id
            WHERE c.project_id = %s
            """,
            (project_id,),
        ).fetchall()
    index: dict[int, RetrievedChunk] = {}
    for row in rows:
        metadata = json_value(row["metadata"], {})
        page = metadata.get("page") if isinstance(metadata, dict) else None
        filename = row["filename"]
        index[int(row["id"])] = RetrievedChunk(
            chunk_id=int(row["id"]),
            doc=Path(filename).stem if filename else None,
            page=int(page) if isinstance(page, int) else None,
            text=str(row["text"]),
        )
    return index


# --------------------------------------------------------------------------- retrieval


def retrieve(
    conn: Connection, project_id: int, question: str, depth: int, tenant: TenantContext
) -> list[RetrievedChunk]:
    """Production retrieval path: embed the query and run the pgvector search (tenant-scoped)."""
    from backend.rag.embedder import embed_text

    query_embedding = embed_text(question)
    with tenant_tx(conn, tenant, read_only=True):
        rows = search_similar_chunks(conn, project_id, query_embedding, limit=depth)
    chunks: list[RetrievedChunk] = []
    for row in rows:
        metadata = json_value(row["metadata"], {})
        page = metadata.get("page") if isinstance(metadata, dict) else None
        chunks.append(
            RetrievedChunk(
                chunk_id=int(row["id"]),
                doc=None,  # filled from the chunk index by the caller
                page=int(page) if isinstance(page, int) else None,
                text=str(row["text"]),
                distance=float(row["distance"]),
            )
        )
    return chunks


def evaluate_retrieval(
    conn: Connection,
    project_id: int,
    items: Sequence[QAItem],
    chunk_index: dict[int, RetrievedChunk],
    k: int,
    threshold: float,
    tenant: TenantContext,
) -> list[dict[str, Any]]:
    """Run retrieval for every question and compute per-question metrics."""
    depth = max(k, max(REPORTED_CUTOFFS))
    cutoffs = sorted({c for c in (*REPORTED_CUTOFFS, k) if c <= depth})
    results: list[dict[str, Any]] = []
    for item in items:
        started = time.perf_counter()
        raw = retrieve(conn, project_id, item.question, depth, tenant)
        latency_ms = (time.perf_counter() - started) * 1000
        ranked = [
            RetrievedChunk(
                chunk_id=chunk.chunk_id,
                doc=chunk_index[chunk.chunk_id].doc if chunk.chunk_id in chunk_index else None,
                page=chunk.page,
                text=chunk.text,
                distance=chunk.distance,
            )
            for chunk in raw
        ]
        matrix = relevance_matrix(ranked, item.expected_passages, threshold)
        n_passages = len(item.expected_passages)
        record: dict[str, Any] = {
            "id": item.id,
            "language": item.language,
            "unanswerable": item.unanswerable,
            "cross_lingual": item.cross_lingual,
            "tags": item.tags,
            "top1_similarity": round(1.0 - ranked[0].distance, 4) if ranked and ranked[0].distance is not None else None,
            "latency_ms": round(latency_ms, 1),
            "retrieved": [
                {
                    "chunk_id": chunk.chunk_id,
                    "doc": chunk.doc,
                    "page": chunk.page,
                    "similarity": round(1.0 - chunk.distance, 4) if chunk.distance is not None else None,
                    "relevant": any(row),
                }
                for chunk, row in zip(ranked[:k], matrix[:k], strict=True)
            ],
            "retrieved_ids_at_k": [chunk.chunk_id for chunk in ranked[:k]],
        }
        if not item.unanswerable:
            for cutoff in cutoffs:
                record[f"recall@{cutoff}"] = recall_at_k(matrix, n_passages, cutoff)
            record[f"hit@{k}"] = hit_at_k(matrix, k)
            record[f"mrr@{k}"] = reciprocal_rank(matrix, k)
        results.append(record)
    return results


def _separation_auc(positives: list[float], negatives: list[float]) -> float | None:
    """P(top-1 similarity of an answerable question > that of an unanswerable one)."""
    if not positives or not negatives:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in positives for n in negatives)
    return round(wins / (len(positives) * len(negatives)), 4)


def summarize_retrieval(records: Sequence[dict[str, Any]], k: int) -> dict[str, Any]:
    answerable = [record for record in records if not record["unanswerable"]]
    metric_keys = [key for key in (answerable[0] if answerable else {}) if "@" in key]

    def block(subset: Sequence[dict[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {"n": len(subset)}
        for key in metric_keys:
            out[key] = mean_or_none(record.get(key) for record in subset)
        return out

    languages = sorted({record["language"] for record in answerable})
    pos = [r["top1_similarity"] for r in records if not r["unanswerable"] and r["top1_similarity"] is not None]
    neg = [r["top1_similarity"] for r in records if r["unanswerable"] and r["top1_similarity"] is not None]
    return {
        "k": k,
        "overall": block(answerable),
        "by_language": {lang: block([r for r in answerable if r["language"] == lang]) for lang in languages},
        "monolingual": block([r for r in answerable if not r["cross_lingual"]]),
        "cross_lingual": block([r for r in answerable if r["cross_lingual"]]),
        # Signal for the abstain-when-unsupported policy (#93): does top-1 similarity
        # separate answerable from unanswerable questions?
        "abstention_signal": {
            "mean_top1_similarity_answerable": mean_or_none(pos),
            "mean_top1_similarity_unanswerable": mean_or_none(neg),
            "separation_auc": _separation_auc(pos, neg),
        },
        "mean_latency_ms": mean_or_none(record["latency_ms"] for record in records),
    }


# --------------------------------------------------------------------------- answers


def evaluate_answers(
    conn: Connection,
    project_id: int,
    items: Sequence[QAItem],
    chunk_index: dict[int, RetrievedChunk],
    retrieval_records: Sequence[dict[str, Any]],
    threshold: float,
    answer_fn: AnswerFn | None = None,
    judge_model: Any | None = None,
    tenant: TenantContext | None = None,
) -> list[dict[str, Any]]:
    """Ask the real chat pipeline every question and score answer, citations, abstention."""
    if answer_fn is None:
        from backend.rag.chain import run_chat_graph

        if tenant is None:
            raise ValueError("The default answer function needs the corpus tenant.")
        answer_fn = functools.partial(run_chat_graph, tenant=tenant)
    retrieved_by_id = {record["id"]: record["retrieved_ids_at_k"] for record in retrieval_records}

    results: list[dict[str, Any]] = []
    for item in items:
        started = time.perf_counter()
        try:
            output = answer_fn(conn, project_id, item.question)
            error = None
        except Exception as exc:  # keep evaluating the remaining questions
            logger.exception("Answer generation failed for %s", item.id)
            output, error = {"response": "", "sources": [], "route": None}, f"{type(exc).__name__}: {exc}"
        latency_ms = (time.perf_counter() - started) * 1000
        results.append(
            score_answer(
                item,
                output,
                chunk_index,
                retrieved_by_id.get(item.id, []),
                threshold,
                judge_model=judge_model,
                latency_ms=latency_ms,
                error=error,
            )
        )
    return results


def score_answer(
    item: QAItem,
    output: dict[str, Any],
    chunk_index: dict[int, RetrievedChunk],
    retrieved_ids: Sequence[int],
    threshold: float,
    judge_model: Any | None = None,
    latency_ms: float | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Score one chat output (`{"response", "sources", "route"}`) against a QA item."""
    answer = str(output.get("response") or "")
    sources = output.get("sources") or []
    cited_ids = [
        int(source["id"])
        for source in sources
        if isinstance(source, dict) and source.get("type") == "chunk" and isinstance(source.get("id"), int)
    ]

    coverage, fact_flags = fact_coverage(answer, item.answer_facts)
    abstained_heuristic = looks_like_abstention(answer)
    record: dict[str, Any] = {
        "id": item.id,
        "language": item.language,
        "unanswerable": item.unanswerable,
        "cross_lingual": item.cross_lingual,
        "route": output.get("route"),
        "answer": answer,
        "cited_chunk_ids": cited_ids,
        "latency_ms": round(latency_ms, 1) if latency_ms is not None else None,
        "error": error,
        "fact_coverage": coverage if not item.unanswerable else None,
        "facts_found": fact_flags,
        "abstained_heuristic": abstained_heuristic,
        **citation_scores(cited_ids, chunk_index, item.expected_passages, retrieved_ids, threshold),
    }

    abstained = abstained_heuristic
    if judge_model is not None and error is None:
        from backend.eval.judge import judge_answer

        try:
            verdict = judge_answer(judge_model, item, answer)
            record["abstained_judge"] = verdict.abstained
            record["fact_coverage_judge"] = (
                sum(verdict.facts_supported) / len(verdict.facts_supported) if verdict.facts_supported else None
            )
            abstained = verdict.abstained
        except Exception as exc:
            logger.warning("Judge failed for %s: %s", item.id, exc)
            record["judge_error"] = f"{type(exc).__name__}: {exc}"

    record["abstained"] = abstained
    record["abstention_correct"] = abstained == item.unanswerable
    return record


def summarize_answers(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    answerable = [r for r in records if not r["unanswerable"]]
    unanswerable = [r for r in records if r["unanswerable"]]
    return {
        "n": len(records),
        "n_answerable": len(answerable),
        "n_unanswerable": len(unanswerable),
        "n_errors": sum(1 for r in records if r.get("error")),
        "fact_coverage": mean_or_none(r["fact_coverage"] for r in answerable),
        "fact_coverage_judge": mean_or_none(r.get("fact_coverage_judge") for r in answerable),
        "citation_precision": mean_or_none(r["citation_precision"] for r in answerable),
        "citation_recall": mean_or_none(r["citation_recall"] for r in answerable),
        "cited_in_retrieved": mean_or_none(r["cited_in_retrieved"] for r in records),
        "mean_citations_unanswerable": mean_or_none(r["n_citations"] for r in unanswerable),
        "abstention_accuracy": mean_or_none(float(r["abstention_correct"]) for r in records),
        # Answerable questions the system refused (over-cautious).
        "false_abstention_rate": mean_or_none(float(r["abstained"]) for r in answerable),
        # Unanswerable questions the system answered anyway (hallucination risk, #93).
        "missed_abstention_rate": mean_or_none(float(not r["abstained"]) for r in unanswerable),
        "abstention_source": "judge" if any("abstained_judge" in r for r in records) else "heuristic",
        "mean_latency_ms": mean_or_none(r["latency_ms"] for r in records),
    }


# --------------------------------------------------------------------------- orchestration


def run_evaluation(
    conn: Connection,
    corpus: Corpus,
    items: Sequence[QAItem],
    workdir: Path,
    k: int | None = None,
    with_llm: bool = False,
    judge: bool = False,
    answer_fn: AnswerFn | None = None,
    tenant: TenantContext | None = None,
) -> dict[str, Any]:
    """Run one evaluation on an initialized, empty database; return a JSON-able result.

    The corpus is ingested into `tenant` (default: the `default` tenant created by the
    migrations) and every read runs in that tenant's transactions, as in production.

    The embedding model is whatever `settings.EMBEDDING_MODEL` points to (see
    `use_embedding_model`). The connection's database must already be initialized
    with `backend.db.migrate.upgrade` for that model.
    """
    k = int(k or settings.EVAL_TOP_K)
    threshold = float(settings.EVAL_QUOTE_MATCH_THRESHOLD)

    if tenant is None:
        tenant = tenant_context_for_slug(conn, DEFAULT_TENANT_SLUG)
    # A batch job without user: it declares that it works on any project of the tenant.
    tenant = tenant.for_job("eval")
    started = time.perf_counter()
    project_id = ingest_corpus(conn, corpus, workdir, tenant)
    ingest_seconds = time.perf_counter() - started
    chunk_index = load_chunk_index(conn, project_id, tenant)

    retrieval_records = evaluate_retrieval(conn, project_id, items, chunk_index, k, threshold, tenant)
    result: dict[str, Any] = {
        "config": {
            "embedding_model": settings.EMBEDDING_MODEL,
            "k": k,
            "chunk_size": settings.CHUNK_SIZE,
            "chunk_overlap": settings.CHUNK_OVERLAP,
            "quote_match_threshold": threshold,
            "n_questions": len(items),
            "n_documents": len(corpus.documents),
            "n_chunks": len(chunk_index),
            "ingest_seconds": round(ingest_seconds, 2),
            "llm": (
                {"provider": settings.LLM_PROVIDER, "model": settings.LLM_MODEL, "judge": judge}
                if with_llm
                else None
            ),
        },
        "retrieval": {
            "summary": summarize_retrieval(retrieval_records, k),
            "questions": retrieval_records,
        },
        "answers": None,
    }

    if with_llm:
        judge_model = None
        if judge:
            from backend.rag.llm import get_chat_model

            judge_model = get_chat_model()
        answer_records = evaluate_answers(
            conn,
            project_id,
            items,
            chunk_index,
            retrieval_records,
            threshold,
            answer_fn=answer_fn,
            judge_model=judge_model,
            tenant=tenant,
        )
        result["answers"] = {"summary": summarize_answers(answer_records), "questions": answer_records}
    return result
