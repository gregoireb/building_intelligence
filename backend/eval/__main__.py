"""Command-line entry point for the QA evaluation harness.

Examples (from `backend/`, like the other uv commands):

    PYTHONPATH=.. uv run python -m backend.eval validate
    PYTHONPATH=.. uv run python -m backend.eval run --k 5
    PYTHONPATH=.. uv run python -m backend.eval run \\
        --embedding-model sentence-transformers/all-MiniLM-L6-v2 --embedding-model BAAI/bge-m3
    PYTHONPATH=.. uv run python -m backend.eval run --with-llm --judge --limit 4
"""

from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from pathlib import Path

from backend.core.config import settings


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m backend.eval", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def add_dataset_arg(p: argparse.ArgumentParser) -> None:
        p.add_argument("--dataset", type=Path, default=settings.EVAL_DATASET_PATH, help="QA dataset YAML.")

    validate = sub.add_parser("validate", help="Check the dataset against its corpus.")
    add_dataset_arg(validate)

    build = sub.add_parser("build-corpus", help="Render the corpus PDFs to a folder for inspection.")
    add_dataset_arg(build)
    build.add_argument("--out", type=Path, required=True)

    run = sub.add_parser("run", help="Ingest the corpus into a throw-away DB and evaluate.")
    add_dataset_arg(run)
    run.add_argument(
        "--embedding-model",
        action="append",
        dest="embedding_models",
        help="sentence-transformers model; repeat to compare models (default: EMBEDDING_MODEL).",
    )
    run.add_argument("--k", type=int, default=settings.EVAL_TOP_K, help="Retrieval cut-off (default %(default)s).")
    run.add_argument("--with-llm", action="store_true", help="Also evaluate answers (needs an LLM API key).")
    run.add_argument("--judge", action="store_true", help="With --with-llm: use the LLM as judge for facts/abstention.")
    run.add_argument("--questions", help="Comma-separated question ids to evaluate.")
    run.add_argument("--limit", type=int, help="Evaluate only the first N (selected) questions.")
    run.add_argument("--output-dir", type=Path, default=settings.EVAL_OUTPUT_DIR)
    run.add_argument("--name", help="Report file stem (default: timestamped).")
    run.add_argument("--database-url", help="Server used for the throw-away eval DB (default: EVAL_DATABASE_URL, DATABASE_MIGRATION_URL, then DATABASE_URL; needs CREATEDB).")
    return parser


def _cmd_validate(args: argparse.Namespace) -> int:
    from backend.eval.dataset import load_dataset, validate_dataset

    dataset, corpus = load_dataset(args.dataset)
    errors = validate_dataset(dataset, corpus)
    for error in errors:
        print(f"ERROR {error}")
    languages = sorted({item.language for item in dataset.questions})
    unanswerable = sum(item.unanswerable for item in dataset.questions)
    print(
        f"{len(dataset.questions)} questions ({', '.join(languages)}; {unanswerable} unanswerable), "
        f"{len(corpus.documents)} documents: {'INVALID' if errors else 'OK'}"
    )
    return 1 if errors else 0


def _cmd_build_corpus(args: argparse.Namespace) -> int:
    from backend.eval.corpus import render_corpus
    from backend.eval.dataset import load_dataset

    _, corpus = load_dataset(args.dataset)
    for doc_id, path in render_corpus(corpus, args.out).items():
        print(f"{doc_id}: {path}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from backend.db.database import get_connection
    from backend.db.migrate import upgrade
    from backend.eval.dataset import load_dataset, validate_dataset
    from backend.eval.report import build_report, render_markdown, write_report
    from backend.eval.runner import run_evaluation, temporary_database, use_embedding_model

    dataset, corpus = load_dataset(args.dataset)
    errors = validate_dataset(dataset, corpus)
    if errors:
        print("Dataset is invalid:\n" + "\n".join(errors), file=sys.stderr)
        return 1
    ids = [value.strip() for value in args.questions.split(",") if value.strip()] if args.questions else None
    items = dataset.select(ids=ids, limit=args.limit)

    if args.with_llm:
        from backend.rag.llm import get_chat_model

        get_chat_model()  # fail fast with a clear message when the API key is missing

    runs = []
    for model_name in args.embedding_models or [settings.EMBEDDING_MODEL]:
        print(f"[eval] {model_name}: ingesting {len(corpus.documents)} documents, {len(items)} questions")
        with use_embedding_model(model_name), temporary_database(args.database_url) as url:
            upgrade(url)
            conn = get_connection(url)
            try:
                with tempfile.TemporaryDirectory(prefix="bi_eval_") as workdir:
                    runs.append(
                        run_evaluation(
                            conn, corpus, items, Path(workdir), k=args.k, with_llm=args.with_llm, judge=args.judge
                        )
                    )
            finally:
                conn.close()

    report = build_report(args.dataset, runs)
    json_path, md_path = write_report(report, args.output_dir, args.name)
    print(render_markdown(report))
    print(f"[eval] wrote {json_path} and {md_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    args = _parser().parse_args(argv)
    handlers = {"validate": _cmd_validate, "build-corpus": _cmd_build_corpus, "run": _cmd_run}
    return handlers[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
