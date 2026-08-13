"""Checks applied to the model's answer before it reaches the client.

This is the guardrail that assumes the model misbehaves, because that is the
only assumption that holds. A model can return prose instead of JSON, cite a
source that was never supplied, or answer confidently from nothing at all. None
of those is exotic; all of them look like a working system from the outside.

What is enforced:

  - the reply parses into the expected schema;
  - every cited source was actually in the context, so a citation can be
    trusted as a pointer rather than decoration;
  - an answer asserting policy facts carries at least one citation;
  - when no usable context was retrieved, the answer is replaced outright
    rather than trusted to be a refusal.

What is deliberately *not* enforced: whether the answer is correct. No automated
check can establish that, and pretending otherwise would be worse than not
claiming it.
"""

import json
import re
from dataclasses import dataclass

from pydantic import BaseModel, Field, ValidationError

from app.core.logging import get_logger
from app.guardrails.context_guardrails import ContextPassage

logger = get_logger(__name__)

INSUFFICIENT_CONTEXT_ANSWER = (
    "The policy documents available to me do not contain enough information to "
    "answer this question. Please check with your manager or upload the "
    "relevant policy document."
)

# Model output occasionally arrives wrapped in a markdown fence despite JSON
# mode; cheap to tolerate, and the alternative is discarding a valid answer.
_JSON_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)

# Numbers, currency amounts and modal obligations: the markers of a claim that
# needs backing by a source rather than a general remark.
_POLICY_CLAIM = re.compile(
    r"\d|\b(must|shall|require[sd]?|allowed|permitted|prohibited|approval|limit)\b",
    re.I,
)

# Citation markers that leaked into the prose. The prompt asks for identifiers
# in the `sources` field only, but a prompt is a request: models routinely write
# "as stated in [source: chunk-1]" anyway. Those ids are internal and positional
# -- meaningless to whoever reads the answer -- so they are stripped here rather
# than left for the reader to puzzle over.
# The leading `,?` matters: "The limit is 220 EUR, as stated in chunk-1." would
# otherwise leave "220 EUR,." -- tidier than the marker, but still visibly wrong.
_LEAKED_CITATION = re.compile(
    r",?\s*[\[(]\s*source:\s*[^\])]*[\])]"  # [source: chunk-1] / (source: chunk-1)
    r"|,?\s*\b(?:as\s+)?(?:stated|described|shown|noted|set\s+out)\s+in\s+chunk-\d+\b"
    r"|,?\s*\b(?:per|see|from)\s+chunk-\d+\b"
    r"|,?\s*\bchunk-\d+\b",
    re.I,
)
# Punctuation left stranded once a marker between words is removed.
_ORPHANED_SPACING = re.compile(r"\s+([.,;:])")


class RawAnswer(BaseModel):
    """The structure the model is asked to produce."""

    answer: str = Field(min_length=1)
    sources: list[str] = Field(default_factory=list)
    sufficient_context: bool = True


@dataclass(frozen=True, slots=True)
class ValidatedAnswer:
    """An answer cleared for the client."""

    answer: str
    cited_passages: list[ContextPassage]
    sufficient_context: bool
    invented_sources: list[str]
    """Citations the model produced that were never in the context.

    Kept rather than silently discarded: a model inventing sources is the
    clearest signal that an answer should not be trusted, and it is worth
    surfacing in analytics even though the citation itself is dropped.
    """


def validate_answer(
    raw_text: str,
    passages: list[ContextPassage],
    *,
    context_was_empty: bool,
) -> ValidatedAnswer:
    """Parse and check a model response.

    Never raises for model misbehaviour: a malformed or ungrounded answer is
    replaced with the insufficient-context response. The user gets an honest
    "I don't know" instead of an error, and instead of something invented.
    """
    if context_was_empty:
        # Nothing was retrieved, so nothing can be grounded. The model is not
        # trusted to have noticed this on its own.
        return ValidatedAnswer(
            answer=INSUFFICIENT_CONTEXT_ANSWER,
            cited_passages=[],
            sufficient_context=False,
            invented_sources=[],
        )

    parsed = _parse(raw_text)
    if parsed is None:
        logger.warning("Model output could not be parsed; answering as insufficient")
        return ValidatedAnswer(
            answer=INSUFFICIENT_CONTEXT_ANSWER,
            cited_passages=[],
            sufficient_context=False,
            invented_sources=[],
        )

    if not parsed.sufficient_context:
        return ValidatedAnswer(
            answer=parsed.answer.strip() or INSUFFICIENT_CONTEXT_ANSWER,
            cited_passages=[],
            sufficient_context=False,
            invented_sources=[],
        )

    by_id = {passage.source_id: passage for passage in passages}
    cited: list[ContextPassage] = []
    invented: list[str] = []

    for source_id in parsed.sources:
        passage = by_id.get(source_id.strip())
        if passage is None:
            invented.append(source_id)
        elif passage not in cited:
            cited.append(passage)

    if invented:
        logger.warning(
            "Model cited sources that were not supplied",
            extra={"rag_invented_source_count": len(invented)},
        )

    answer = _strip_leaked_citations(parsed.answer)

    # An answer stating a rule without pointing at one is exactly the
    # confident-and-unverifiable output this system must not produce.
    if not cited and _POLICY_CLAIM.search(answer):
        logger.warning("Answer asserts policy facts without a valid citation")
        return ValidatedAnswer(
            answer=INSUFFICIENT_CONTEXT_ANSWER,
            cited_passages=[],
            sufficient_context=False,
            invented_sources=invented,
        )

    return ValidatedAnswer(
        answer=answer,
        cited_passages=cited,
        sufficient_context=True,
        invented_sources=invented,
    )


def _strip_leaked_citations(answer: str) -> str:
    """Remove source identifiers the model wrote into the prose.

    Only the text is cleaned; the parsed `sources` list is untouched, so
    citations still resolve and are still checked. This exists because the
    identifiers are positional labels for this request only -- "chunk-1" means
    nothing to a reader, and leaving it in makes a correct answer look like a
    templating bug.
    """
    cleaned = _LEAKED_CITATION.sub("", answer)
    cleaned = _ORPHANED_SPACING.sub(r"\1", cleaned)
    return cleaned.strip()


def _parse(raw_text: str) -> RawAnswer | None:
    """Parse the model output, tolerating a markdown fence."""
    text = raw_text.strip()
    if not text:
        return None

    fenced = _JSON_FENCE.match(text)
    if fenced:
        text = fenced.group(1)

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None

    if not isinstance(payload, dict):
        return None

    try:
        return RawAnswer.model_validate(payload)
    except ValidationError:
        return None
