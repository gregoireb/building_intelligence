# EU AI Act — Article 50 transparency

Regulation (EU) 2024/1689 (the "AI Act"), Article 50, sets transparency obligations for
providers and deployers of certain AI systems. They apply from **2 August 2026**.

This page describes what Building Intelligence does to support those obligations, what
organisations deploying it (inspection and engineering firms, asset managers) remain
responsible for, and the known limits. It is engineering documentation, not legal advice:
deployers should confirm their own obligations with qualified counsel.

## Classification in short

- Building Intelligence is an AI system that **interacts directly with natural persons**
  (a chat assistant) and **generates text** (answers to questions about building data).
  Both trigger Art. 50 (paragraphs 1 and 2).
- The assistant is a decision-support tool for professionals. It is not designed or marketed
  for any Annex III high-risk use. A deployer that integrates it into a high-risk process
  (for example, as a safety component, or to decide on access to essential services) must
  carry out its own assessment under Chapter III.
- The underlying general-purpose models (Mistral, Anthropic Claude) are supplied by their
  providers, who carry the GPAI obligations of Chapter V.

## What the product does

### Art. 50(1): disclosure that the user is interacting with an AI system

- The chat panel shows a persistent banner, "You are interacting with an AI system". It
  cannot be dismissed and stays visible for the whole session
  (`frontend/src/components/Chat/AIDisclosureBanner.tsx`).
- Every assistant message written by the language model carries the visible label
  **"AI-generated — verify before use"** and the provider and the exact model version the
  provider reported (falling back to the configured model name) (`MessageBubble.tsx`).
- Fixed system messages that no model wrote (timeouts and internal errors, "no project data
  found", a canned reply shown when the model refused) are labelled **"System message — not
  AI-generated"** instead, so they are not presented as AI output. The banner explains the
  difference.
- Each assistant message has a **Provenance** action that downloads its provenance bundle
  (see below).
- Accessibility: the banner is exposed as an ARIA `note`. The conversation is a `log` region
  with `aria-live="polite"`. Each answer is labelled "AI-generated answer" (or "System
  message, not AI-generated") for screen readers, and the question input is described by the
  disclosure.

### Art. 50(2): machine-readable marking of generated content

Every assistant reply is stamped with a provenance record when it is stored
(`backend/core/provenance.py`). The record is persisted with the message
(`chat_messages.provenance`, JSONB) and returned by the API. Schema 3 (current; schema 3 added
`answer_support`):

```json
"provenance": {
  "schema_version": 2,
  "ai_generated": true,
  "reply_kind": "llm_answer",
  "generated_by": {
    "provider": "mistral",
    "model": "mistral-large-latest",
    "model_version": "mistral-large-2411"
  },
  "generated_at": "2026-08-02T09:15:00+00:00",
  "system": "Building Intelligence",
  "system_version": "0.1.0",
  "llm": {
    "provider": "mistral", "configured_model": "mistral-large-latest",
    "models_reported": ["mistral-large-2411"], "calls": 2, "finish_reason": "stop",
    "usage": { "input_tokens": 1830, "output_tokens": 142 }, "temperature": 0.0
  },
  "prompts": [{ "template": "agent_system", "version": "agent-v1", "sha256": "…" }],
  "retrieval": {
    "embedding_model": "BAAI/bge-m3", "top_k": 8, "distance_metric": "cosine",
    "hnsw_iterative_scan": "relaxed_order", "hnsw_ef_search": 100, "route": "vector_search",
    "chunks": [{ "id": 412, "sha256": "…", "distance": 0.21 }]
  },
  "tool_calls": [{ "name": "vector_search", "args": { "query": "corrosion level 2" } }],
  "answer_support": {
    "policy_version": "answer-policy-v1", "status": "supported", "abstained": false,
    "reason": null, "source_count": 1, "cited_chunk_ids": [412],
    "checks": [{ "name": "retrieval_gate", "passed": true, "best_distance": 0.21, "max_distance": 0.8 }, "…"],
    "llm_check": null
  }
}
```

- `ai_generated` is true only when a language model wrote the reply text. `reply_kind` says
  how the text was produced: `llm_answer`; `canned` (fixed text: no project data found, or an
  empty completion); `refusal` (the provider reported a refusal or content filter; a fixed
  text is shown); `error` (timeout or internal error, with `error: "timeout" |
  "internal_error"`). Non-AI replies have `generated_by: null`; `llm` still lists LLM calls
  whose output was discarded.
- `generated_by.model` is the configured `LLM_MODEL` (possibly an alias such as `*-latest`).
  `model_version` is the model id **returned by the provider** in the response (Anthropic:
  the `model` field; Mistral: the API `model` field, surfaced by a small `ChatMistralAI`
  subclass in `backend/rag/llm.py`). `llm.models_reported` lists every id seen across calls.
- `prompts` identify the templates used (`backend/rag/prompts.py`): a version to bump on
  every wording change, and the SHA-256 of the template text, which detects unversioned edits.
- `retrieval` records the retrieval parameters (`EMBEDDING_MODEL`, `AGENT_RETRIEVAL_TOP_K`,
  pgvector HNSW settings) and every retrieved chunk with the SHA-256 of its text at answer time.
- `answer_support` is the answer policy's result (abstain when unsupported, see
  [architecture.md](../architecture.md#answer-policy)): `supported`, `partially_supported` or
  `unsupported` (the assistant abstained with a fixed, non-AI reply), and the deterministic
  checks performed. The UI shows it as a badge on every answer ("Supported by N sources",
  "Partially supported", "No supporting source"), so the user can tell an answer backed by the
  project documents from one that is not. Null for refusals, errors and older records.
- Timeouts and internal errors are now stored as `error` replies in the thread (the HTTP
  status is unchanged: 504 or 500), so the history shows what the user saw.
- Records written before schema 2 keep their original shape (no `schema_version`, which reads
  as 1, and `reply_kind` defaults to `llm_answer`).

- `POST /api/v1/projects/{id}/chat` returns the record with the answer.
- `GET /api/v1/projects/{id}/chat` returns it on every assistant message (`null` on user
  messages). Assistant messages stored before this feature existed are still returned with
  `ai_generated: true`, with `generated_by` and `system_version` set to `null`.
- `GET /api/v1/projects/{id}/chat/export` downloads the conversation as JSON. The file has a
  top-level `export_metadata` block (`contains_ai_generated_content`, true when at least one
  message is AI-generated; a disclosure text, export time, system name and version), and each
  assistant message keeps its own provenance record.
- `GET /api/v1/projects/{id}/chat/{message_id}/provenance` downloads the **answer provenance
  bundle** of one assistant reply (below).
- The provider and model come from `LLM_PROVIDER` and `LLM_MODEL`. The system name and
  version come from `APP_NAME` and `APP_VERSION` (`backend/core/config.py`).

Marking follows how the text was produced: model text is marked AI-generated, fixed system
messages are explicitly marked as not AI-generated. Legacy messages and any reply without a
`reply_kind` are treated as AI-generated (safe default).

### Answer provenance bundle

So that an inspector can justify an answer, `GET /api/v1/projects/{id}/chat/{message_id}/provenance`
returns a downloadable bundle (`backend/core/provenance_bundle.py`):

- `bundle_metadata`: format `building-intelligence/answer-provenance` v2 (v2 added `answer.support`),
  `contains_ai_generated_content`, the disclosure text, export time, exporting user, system
  name and version.
- `question` and `answer`: text, SHA-256, timestamps, thread owner, and the answer's full
  provenance record; `answer.support` repeats the answer policy status and checks (also a line
  of the zip `README.txt`).
- `sources`: every cited or retrieved chunk with chunk id, file id, file name, file type, page
  or IFC storey, text, current text SHA-256, the SHA-256 recorded at answer time and
  `unchanged_since_answer` (false when the chunk was re-ingested or edited since), and the
  file's SHA-256 (`files.sha256`, recorded at upload; for files uploaded before migration
  `0013` it is computed at export time and flagged `computed_at_export`). `other_sources`
  holds non-chunk sources (SQL metrics, carbon reports).
- `?format=zip` returns a zip with `bundle.json`, `sources/chunk-<id>.txt`, a `README.txt`
  carrying the disclosure, and `SHA256SUMS` for every file.

Access: `chat.read_own` for the caller's own thread, `chat.read_all` for another user's (or a
legacy) thread. Every download is audited (`chat.provenance_export`). Bundles exist only for
assistant replies (400 for a user message). Source files themselves are not included; they are
referenced by id, name and hash.

### Not in scope

- The **embodied-carbon summary** (`/carbon`) is computed deterministically from IFC
  quantities and the emission factors the tenant imported (with the dataset, version and licence
  of each factor shown). It is not generated by the LLM, so it is not marked as
  AI-generated. It carries its own methodological disclaimer.
- The **cadastre KML export** contains public geoportail.lu data. It holds no AI-generated
  content.
- Art. 50(3) (emotion recognition, biometric categorisation) and Art. 50(4) (deep fakes,
  and text published to inform the public on matters of public interest) do not apply to
  the product as shipped.

## What deployers must do

The product's transparency features do not replace the deployer's own duties:

1. **AI literacy (Art. 4).** Make sure staff who use the assistant understand what it is, how
   it can fail (incomplete retrieval, misread scanned PDFs, plausible but wrong answers), and
   that the cited sources are the reference, not the answer text. This duty has applied
   since 2 February 2025.
2. **Human review.** A qualified professional must check AI answers before they inform an
   inspection conclusion, a safety decision, a report to a client, or a CSRD disclosure.
   Do not present AI output to third parties as human expert judgment.
3. **Keep the markers.** When answers are copied into reports, deliverables or other
   systems, keep the "AI-generated" marking (or the JSON provenance). Do not strip it.
   When an answer informs a deliverable, file its provenance bundle with the working papers.
   If AI-generated text is published to inform the public on matters of public interest,
   Art. 50(4) requires disclosure unless the text has gone through human editorial review
   and someone holds editorial responsibility.
4. **Do not remove or hide the disclosure** in forks or white-label deployments. Under the
   MIT licence anyone can modify the code, but a deployer who removes the banner or labels
   takes on the Art. 50 compliance risk.
5. **Configure the identity correctly.** Set `APP_NAME` and `APP_VERSION` to match the
   deployed build, and keep `LLM_PROVIDER` and `LLM_MODEL` accurate, so that provenance
   records stay truthful. Bump the prompt versions in `backend/rag/prompts.py` when you edit
   a template.
6. **Inform affected persons** where required by your own context, for example clients
   receiving reports that include AI-assisted content, and comply with the GDPR when
   project documents contain personal data.

## Limits and known gaps

- **No watermarking or cryptographic signing.** Markers are JSON metadata and UI labels.
  Text copied out of the UI or the JSON export loses the marking. C2PA-style signed
  manifests or text watermarking are not implemented.
- **Model version depends on the provider response.** `model_version` is what the provider
  returns; if a provider echoes the alias instead of a dated id, the alias is recorded.
  Answers stored before schema 2 only have the configured model.
- **Legacy messages** stored before this feature existed have no model or version
  information.
- **Bundles are not signed.** Hashes let a reader check consistency between the bundle and the
  stored data, but the bundle is not cryptographically signed by the system.
- **No Markdown/PDF export yet.** If one is added, it must start with a header line such as
  `> AI-generated content — Building Intelligence <version>, <provider>/<model>, <timestamp>. Verify before use.`
  and embed the same metadata (front matter or document properties).
- **Viewing is not audited.** Conversation exports and provenance bundle downloads are audited
  (`chat.export`, `chat.provenance_export`); reading the chat history in the UI is not.
