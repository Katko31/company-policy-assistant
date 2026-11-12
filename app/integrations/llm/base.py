"""Chat completion interface.

Business logic depends on this protocol, never on a vendor SDK. That is what
makes `LLM_PROVIDER` a real switch rather than a label, and what lets tests run
the whole pipeline without a network.
"""

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable


class MessageRole(StrEnum):
    """Who is speaking in a prompt message."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


@dataclass(frozen=True, slots=True)
class PromptMessage:
    """One message of a chat prompt."""

    role: MessageRole
    content: str


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """A completion together with what it cost to obtain.

    The metadata is not incidental: token counts, latency and retry count are
    exactly what the analytics events in step 6 report on, and collecting them
    at the boundary means no caller has to measure anything itself.
    """

    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: int = 0
    retry_count: int = 0
    # 429s absorbed by retries before this response arrived. Not derivable from
    # retry_count: a retry can follow a timeout or a 503 just as well.
    rate_limit_count: int = 0
    finish_reason: str = "stop"
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def was_truncated(self) -> bool:
        """Whether the model stopped because it ran out of room.

        Worth checking before parsing: a truncated answer is usually invalid
        JSON, and reporting "the model returned an unparseable response" would
        hide the real cause, which is a token limit set too low.
        """
        return self.finish_reason == "length"


@runtime_checkable
class LLMClient(Protocol):
    """Generates a completion from a sequence of prompt messages."""

    @property
    def model_name(self) -> str:
        """Identifier of the model or deployment, for telemetry."""
        ...

    async def generate(
        self,
        messages: list[PromptMessage],
        *,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        """Produce a completion.

        Args:
            messages: The prompt, system message first.
            temperature: 0 by default. Answers about policy must be reproducible
                and grounded; creativity here is a defect, not a feature.
            max_output_tokens: Upper bound on the reply length.
            json_mode: Ask the provider to guarantee syntactically valid JSON.
                Structural validity only -- the schema is still enforced by the
                output guardrail.
        """
        ...
