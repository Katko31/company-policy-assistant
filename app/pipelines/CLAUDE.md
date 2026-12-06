# RAG and retrieval conventions

Also loaded from `app/guardrails/` and `app/prompts/`.

## RAG

- **The prompt instructs; the guardrails enforce.** Rules in
  `prompts/answer_prompt.py` are requests. Anything that must hold — citations
  resolve to supplied passages, no policy claim without a source, no answer
  without context — is checked in `guardrails/output_guardrails.py`. Never move
  enforcement into the prompt.
- **The model never decides whether something is allowed.** It reports what the
  policy says; approval stays with a human or deterministic code.
- **Retrieved text is untrusted input.** Passages are marked as reference data,
  wrapped in explicit delimiters, and marker-like sequences inside them are
  neutralised so a document cannot forge the end of its block.
- **Empty retrieval must not reach the model** — nothing to ground in, and the
  call is billed for a reply that must be discarded.
- **Injection patterns are a filter, not a boundary.** Keep them narrow;
  `test_legitimate_questions_are_not_flagged` guards against refusing real
  employees, which is the worse failure.

## Retrieval

- **`build_context` is the threshold's only owner.** The pipeline searches with
  `min_similarity=-inf` — not 0.0, since cosine ranges over [-1, 1] —
  because `PgVectorStore.search` filters after the LIMIT and pre-filtering hid
  the rejections. `RagResult.rejected_by_threshold` carries the count.
- **`SIMILARITY_THRESHOLD` is provider-specific and measured.** For
  `text-embedding-3-large`@1536 over the samples: true matches 0.32–0.67,
  unrelated ≤ 0.13. Use ~0.22 for OpenAI (0.3 hides real rules), ~0.12–0.15 for
  the fake embedder. Re-measure with `scripts/check_provider.py` after changing
  model or chunking.
- **Vector width is capped at 2000** by pgvector HNSW (`column cannot have more
  than 2000 dimensions for hnsw index`). Native 3072-wide 3-large vectors can
  be stored but never indexed. `Settings` rejects larger values.
