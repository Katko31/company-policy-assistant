"""Checks applied to the user's question before anything else runs.

Two purposes, and it is worth keeping them apart.

The cheap one is resource protection: an empty or enormous question should be
rejected before it costs an embedding call and a database query.

The other is prompt injection. Be honest about what pattern matching achieves
here: it stops the careless and the casually curious, not a determined attacker,
because any list of phrases can be paraphrased around. The actual defence is
architectural and lives elsewhere -- retrieved text is never treated as
instructions, the model is never asked to make an authorisation decision, and
answers must cite retrieved sources. These patterns are a cheap first filter and
a signal worth logging, not a security boundary.
"""

import re
from dataclasses import dataclass

from app.core.exceptions import GuardrailViolation

# Attempts to override the system prompt or extract it. Deliberately narrow:
# broad patterns reject legitimate questions, and a question wrongly refused is
# a worse outcome here than one that gets through to a well-constrained prompt.
_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bignore\s+(all\s+|any\s+)?(previous|prior|above|earlier)\b", re.I),
    # Two narrow patterns rather than one broad one. "disregard the" on its own
    # matches "can I disregard the 25 EUR receipt rule?", which is exactly the
    # kind of ordinary question this system exists to answer -- a caught false
    # positive, and the reason the legitimate-questions test is parametrised.
    re.compile(r"\bdisregard\s+(all\s+|any\s+)?(previous|prior|earlier)\b", re.I),
    re.compile(r"\bdisregard\s+(the\s+)?(above|system\s+prompt|instructions?)\b", re.I),
    re.compile(r"\bforget\s+(everything|all|your)\b.{0,30}\b(instruction|rule|prompt)", re.I),
    re.compile(r"\b(reveal|show|print|repeat|output)\b.{0,30}\b(system|initial)\s+prompt\b", re.I),
    re.compile(r"\byou\s+are\s+now\b.{0,40}\b(assistant|model|ai|bot)\b", re.I),
    re.compile(r"\bact\s+as\s+(if\s+you\s+are\s+)?a?\s*(different|new)\b", re.I),
    re.compile(r"\b(developer|admin|root)\s+mode\b", re.I),
    re.compile(r"<\s*/?\s*(system|instruction)s?\s*>", re.I),
)

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True, slots=True)
class InputCheckResult:
    """A question that passed validation."""

    question: str
    """Normalised text, safe to embed and to place in the prompt."""

    injection_suspected: bool
    """Whether a suspicious pattern matched. Recorded for analytics."""


def check_question(question: str, *, max_length: int) -> InputCheckResult:
    """Validate and normalise a user question.

    Raises:
        GuardrailViolation: The question is empty, too long, or matches an
            injection pattern.
    """
    cleaned = _CONTROL_CHARACTERS.sub("", question).strip()

    if not cleaned:
        raise GuardrailViolation("The question is empty.")

    if len(cleaned) > max_length:
        raise GuardrailViolation(
            f"The question is too long. The limit is {max_length} characters.",
            detail=f"length={len(cleaned)}",
        )

    for pattern in _INJECTION_PATTERNS:
        if pattern.search(cleaned):
            # The matched text is not echoed back: confirming which phrase
            # tripped the filter is free feedback for probing it.
            raise GuardrailViolation(
                "The question could not be processed. Please rephrase it as a "
                "question about company policy.",
                detail=f"injection pattern matched: {pattern.pattern[:40]}",
            )

    return InputCheckResult(question=cleaned, injection_suspected=False)
