# QA evaluation harness

A citation-grounded evaluation of the question-answering stack on a small multilingual
(FR / DE / NL / EN) synthetic corpus. It measures:

- **retrieval** (no LLM, runs in CI): does the vector search surface the passages that
  support the answer? Comparable across embedding models (ticket #15);
- **answers** (opt-in, calls the LLM API): are the answer's facts right, are its citations
  pointing at the supporting passages, and does it abstain when the documents do not contain
  the answer (ticket #93)?

The system under test is the production code, unchanged: PDFs go through
`pipeline.orchestrator.ingest_file` (PDFConnector, chunking, embeddings, pgvector), retrieval
uses `db.search_similar_chunks`, answers come from `rag.chain.run_chat_graph`.

## Layout

```
backend/eval/          harness package (CLI: python -m backend.eval)
  dataset.py           YAML schemas, loading, dataset/corpus cross-validation
  corpus.py            renders corpus.yaml to native-text PDFs
  metrics.py           pure metrics: passage matching, recall@k, MRR, facts, abstention, citations
  judge.py             optional LLM-as-judge (project LLM factory)
  runner.py            throw-away DB, ingestion, retrieval + answer evaluation, summaries
  report.py            JSON + Markdown reports
data/eval/
  corpus.yaml          synthetic documents (8 PDFs, 2 pages each, all fictional)
  qa_seed.yaml         19 questions: 4 per language + 3 cross-lingual, 5 unanswerable
  results/             reports (git-ignored)
tests/eval/            pytest: dataset integrity, metrics, retrieval eval, opt-in LLM eval
```

The harness lives in `backend/` rather than `tests/` because it is a tool in its own right
(run from the CLI to compare models and answer policies) that reuses backend internals;
pytest only exercises it.

## Running

All commands from `backend/` with the database up (`docker compose up -d db`). Each `run`
creates a throw-away database `bi_eval_<random>` on the `EVAL_DATABASE_URL` server (falling back
to `DATABASE_MIGRATION_URL`, then `DATABASE_URL`; the user needs `CREATEDB` and must be able to
create the `vector` extension, i.e. the superuser locally), migrates it and drops it at the end, so
it never touches real projects.

```bash
cd backend

# Check the dataset against the corpus (quotes exist on the referenced pages, ids, ...)
PYTHONPATH=.. uv run python -m backend.eval validate

# Retrieval only, configured EMBEDDING_MODEL, k=5
PYTHONPATH=.. uv run python -m backend.eval run --k 5

# Compare embedding models (one throw-away DB per model, one comparison table)
PYTHONPATH=.. uv run python -m backend.eval run \
  --embedding-model sentence-transformers/all-MiniLM-L6-v2 --embedding-model BAAI/bge-m3

# Answers too (needs MISTRAL_API_KEY or LLM_PROVIDER=anthropic + key). Start small:
PYTHONPATH=.. uv run python -m backend.eval run --with-llm --judge --questions fr-01,nl-04

# Render the corpus PDFs to look at them
PYTHONPATH=.. uv run python -m backend.eval build-corpus --out /tmp/eval_corpus
```

Options: `--questions id,id`, `--limit N`, `--output-dir`, `--name` (report file stem),
`--database-url`. Reports are written to `data/eval/results/<name>.json` and `.md`.
Chunking follows `CHUNK_SIZE` / `CHUNK_OVERLAP`, so they can be compared via env vars too.

Cost of `--with-llm`: one agent run per question (typically 2-4 LLM calls, ~40 s per question
with `mistral-large-latest`), plus one judge call per question with `--judge`.

### In pytest

```bash
PYTHONPATH=. backend/.venv/bin/python -m pytest tests/eval            # dataset, metrics, retrieval eval
PYTHONPATH=. backend/.venv/bin/python -m pytest tests -m "not eval"   # skip the end-to-end eval runs (DB/LLM)
RUN_LLM_EVAL=1 PYTHONPATH=. backend/.venv/bin/python -m pytest tests/eval -m llm_eval  # 4 questions, live LLM
```

The retrieval eval runs in the normal suite with the test model (`all-MiniLM-L6-v2`) and is
skipped like the other DB tests when PostgreSQL is unreachable. Its floors (recall@5 >= 0.6,
MRR@5 >= 0.45) are regression guards for the pipeline, not quality targets. The LLM eval is
skipped unless `RUN_LLM_EVAL=1` and a real API key is configured.

## Dataset format

`qa_seed.yaml` (schema enforced by `backend/eval/dataset.py`):

```yaml
questions:
  - id: fr-01                    # unique, stable
    language: fr                 # language of the question: fr | de | nl | en
    question: "Quelle est l'ouverture maximale des fissures de la façade sud ... ?"
    documents: [rapport_inspection_fr]
    expected_passages:           # evidence that supports the answer
      - doc: rapport_inspection_fr   # corpus document id
        page: 1                      # 1-based PDF page
        quote: "L'ouverture maximale mesurée est de 0,4 mm."   # verbatim from that page
    answer_facts:                # each fact = list of accepted surface variants
      - ["0,4 mm", "0.4 mm"]
    tags: [crack, numeric]       # free-form; `cross_lingual` and `hard_negative` are used in reports

  - id: nl-04
    language: nl
    question: "Is er asbest aangetroffen in basisschool De Linde?"
    unanswerable: true           # no passages, no facts: the system must abstain
    tags: [abstention, hard_negative]
```

### Adding questions

1. Add or extend a document in `data/eval/corpus.yaml` if needed. **Synthetic content only,
   never real client data.** Keep a page under ~1,600 characters (rendering fails loudly if a
   page overflows) and stick to Latin-1 characters.
2. Add the question to `qa_seed.yaml`. Copy quotes verbatim from the page (one sentence or
   clause; matching ignores case and whitespace). List every passage needed for a complete
   answer, and give facts with the variants an answer could plausibly use (`85 000`, `85.000`).
3. For abstention cases, prefer **hard negatives**: ask about something the target building's
   report does not cover but a distractor document covers for another building (the seed
   set does this for energy class, elevator inspection, asbestos and sprinkler inspection).
4. Run `python -m backend.eval validate`, then `pytest tests/eval`.

## Metrics and how to read them

**Passage matching.** A retrieved (or cited) chunk supports an expected passage when it comes
from the same document and page and contains at least `EVAL_QUOTE_MATCH_THRESHOLD` (default
0.6) of the quote as one contiguous block. Partial credit is needed because a quote can
straddle two chunks.

Retrieval (answerable questions only):

| metric | meaning |
|---|---|
| `recall@k` | share of expected passages covered by the top-k chunks (reported at 1, 3, 5, 10 and k) |
| `hit@k` | 1 if any top-k chunk supports any expected passage |
| `mrr@k` | 1 / rank of the first supporting chunk (0 if none in top k) |
| sliced by | question language, monolingual vs `cross_lingual` |
| `abstention_signal` | mean top-1 cosine similarity for answerable vs unanswerable questions, and `separation_auc` = P(answerable top-1 > unanswerable top-1). 0.5 means similarity alone cannot tell them apart; it shows whether a similarity threshold is a viable abstention signal for #93. |

Answers (`--with-llm`):

| metric | meaning |
|---|---|
| `fact_coverage` | share of `answer_facts` found in the answer (lexical, accent/case-insensitive, word boundaries). Misses paraphrases and translations: check `fact_coverage_judge` too. |
| `fact_coverage_judge` | same, judged by the LLM (`--judge`); works across languages |
| `citation_precision` | share of cited chunks that support an expected passage |
| `citation_recall` | share of expected passages supported by at least one cited chunk |
| `cited_in_retrieved` | share of cited chunks that are in the evaluator's own top-k for the question (low = the agent cites results of reformulated queries) |
| `mean_citations_unanswerable` | citations attached to answers that should have abstained (ideally 0) |
| `abstention_accuracy` | abstained exactly when `unanswerable` |
| `false_abstention_rate` | answerable questions refused (over-cautious) |
| `missed_abstention_rate` | unanswerable questions answered anyway: the hallucination risk #93 targets |

Abstention is labelled by the judge with `--judge`, otherwise by a multilingual phrase
heuristic (`metrics.ABSTENTION_MARKERS`); the report says which one was used. The judge is the
configured project LLM, the same family as the system under test, so its scores may be
optimistic; keep the lexical metrics alongside.

Retrieval metrics depend on the embedding model and chunking only, so they are directly
comparable between runs. Answer metrics also depend on the LLM and are non-deterministic even
at temperature 0; compare them over several runs before drawing conclusions. With 19 questions,
one question moves a metric by 5 to 7 points: treat differences of that size as noise.

## Baseline (2026-12-13, k=5, CHUNK_SIZE=800, 8 documents / 18 chunks)

| embedding model | recall@1 | recall@5 | hit@5 | MRR@5 | cross-lingual recall@5 | separation AUC |
|---|---|---|---|---|---|---|
| `all-MiniLM-L6-v2` (test model) | 0.536 | 0.821 | 0.857 | 0.684 | 0.500 | 0.686 |
| `BAAI/bge-m3` (default) | 0.714 | 0.964 | 1.000 | 0.836 | 1.000 | 0.743 |

LLM smoke run (`mistral-large-latest`, bge-m3, 4 questions: fr-01, en-03, de-04, nl-04): both
answerable questions fully correct (fact coverage 1.0, citation recall 1.0), but citation
precision 0.09 (10 to 17 chunks cited per answer, since every `vector_search` hit becomes a
source), only 41 % of citations within the evaluator's top-5, and nl-04 answered with a
hallucination: the asbestos finding of the distractor *Sporthal De Brug* report was attributed
to *Basisschool De Linde* (missed abstention 1 of 2). Mean latency was about 41 s per question.

## Limitations and next steps

- The corpus is small (18 chunks): enough to compare models and catch regressions, too small
  for fine-grained ranking differences. Grow it with more distractors before tuning.
- Only sentence-transformers models in `backend/core/embedding_constants.py` can be compared;
  evaluating API embeddings such as Mistral `mistral-embed` (#15) first needs a pluggable
  embedder in `backend/rag/embedder.py`.
- The corpus contains native-text PDFs only; OCR (scanned) variants and IFC/Geoportail
  questions are not covered yet.
