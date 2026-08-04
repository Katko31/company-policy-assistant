"""Deterministic local chat client.

Not a mock that returns a fixed string: it reads the context it was given and
answers from it, so the whole pipeline -- prompt construction, output parsing,
citation checking, guardrails -- is genuinely exercised offline and in tests.

What it does *not* do is reason. It picks the context passage with the most word
overlap with the question and quotes it. That is enough to verify plumbing, and
deliberately not enough to evaluate answer quality: judging whether the wording
is correct, hedged appropriately, or actually grounded needs a real model.

It also cannot be used to test guardrails against a *disobedient* model. A fake
that always cites correctly proves nothing about what happens when a model
ignores instructions, which is the case the output guardrail exists for.
"""

import json
import re
import time

from app.integrations.llm.base import LLMResponse, MessageRole, PromptMessage

_TOKEN_PATTERN = re.compile(r"[a-z0-9]+")
# Words too common to indicate topical overlap.
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "do",
        "does",
        "did",
        "can",
        "could",
        "should",
        "would",
        "will",
        "shall",
        "may",
        "might",
        "i",
        "you",
        "he",
        "she",
        "it",
        "we",
        "they",
        "my",
        "your",
        "for",
        "to",
        "of",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "and",
        "or",
        "but",
        "if",
        "what",
        "which",
        "who",
        "when",
        "where",
        "how",
        "why",
        "this",
        "that",
    }
)

# Mirrors the marker PromptBuilder writes before each passage.
_SOURCE_PATTERN = re.compile(r"\[source:\s*([^\]]+)\]")


class FakeLLMClient:
    """Answers from the supplied context, deterministically."""

    def __init__(self, model_name: str = "fake-extractive-model") -> None:
        self._model_name = model_name

    @property
    def model_name(self) -> str:
        return self._model_name

    async def generate(
        self,
        messages: list[PromptMessage],
        *,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        """Return an answer assembled from the prompt's context."""
        started = time.perf_counter()

        question = self._last_user_message(messages)
        passages = self._extract_passages(messages)
        best = self._best_passage(question, passages)

        if best is None:
            payload = {
                "answer": (
                    "The provided policy documents do not contain enough "
                    "information to answer this question."
                ),
                "sources": [],
                "sufficient_context": False,
            }
        else:
            source_id, text = best
            payload = {
                "answer": text,
                "sources": [source_id],
                "sufficient_context": True,
            }

        body = json.dumps(payload, ensure_ascii=False)
        elapsed_ms = int((time.perf_counter() - started) * 1000)

        return LLMResponse(
            text=body,
            model=self._model_name,
            # Rough word-based estimate: enough for the analytics path to have
            # non-zero numbers to aggregate, and never presented as exact.
            input_tokens=sum(len(message.content.split()) for message in messages),
            output_tokens=len(body.split()),
            latency_ms=elapsed_ms,
            retry_count=0,
        )

    def _last_user_message(self, messages: list[PromptMessage]) -> str:
        for message in reversed(messages):
            if message.role is MessageRole.USER:
                return message.content
        return ""

    def _extract_passages(self, messages: list[PromptMessage]) -> list[tuple[str, str]]:
        """Pull (source id, text) pairs out of the rendered prompt."""
        passages: list[tuple[str, str]] = []

        for message in messages:
            parts = _SOURCE_PATTERN.split(message.content)
            # split() yields [before, id, text, id, text, ...]
            for index in range(1, len(parts) - 1, 2):
                source_id = parts[index].strip()
                text = parts[index + 1].strip()
                if source_id and text:
                    passages.append((source_id, text))

        return passages

    def _best_passage(
        self, question: str, passages: list[tuple[str, str]]
    ) -> tuple[str, str] | None:
        """Pick the passage sharing the most meaningful words with the question."""
        if not passages:
            return None

        wanted = self._keywords(question)
        if not wanted:
            return None

        best: tuple[str, str] | None = None
        best_score = 0

        for source_id, text in passages:
            score = len(wanted & self._keywords(text))
            if score > best_score:
                best_score = score
                best = (source_id, text)

        return best

    def _keywords(self, text: str) -> set[str]:
        return {
            token
            for token in _TOKEN_PATTERN.findall(text.lower())
            if token not in _STOPWORDS and len(token) > 1
        }
