"""OpenAI chat completions.

Everything here exists to keep one slow, unreliable, metered dependency from
destabilising the service:

  - explicit timeouts, because the default is effectively "wait forever";
  - a semaphore, so a burst of requests cannot exhaust the provider quota or
    the local connection pool;
  - retries with exponential backoff and jitter, but only for failures that can
    actually succeed on a second attempt;
  - vendor errors normalised into domain exceptions, so no caller learns
    provider internals and no client sees a provider traceback.

`max_retries=0` on the SDK client is deliberate: the SDK has its own retry
logic, and leaving it on would multiply attempts (its retries inside ours) while
hiding the real count from telemetry.
"""

import asyncio
import time
from typing import cast

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    DefaultAsyncHttpxClient,
    PermissionDeniedError,
    RateLimitError,
    omit,
)
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from app.core.config import Settings
from app.core.exceptions import (
    ConfigurationError,
    LLMAuthenticationError,
    LLMError,
    LLMRateLimitError,
    LLMTimeoutError,
)
from app.core.logging import get_logger
from app.core.tracing import span
from app.integrations.llm.base import LLMResponse, PromptMessage
from app.integrations.openai_common import build_client
from app.integrations.retry import RetryTally, is_retryable

logger = get_logger(__name__)


class OpenAILLMClient:
    """Chat completions backed by the OpenAI platform API."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: DefaultAsyncHttpxClient | None = None,
    ) -> None:
        api_key = settings.openai_api_key.get_secret_value()
        model = settings.openai_chat_model

        missing = [
            name
            for name, value in (
                ("OPENAI_API_KEY", api_key),
                ("OPENAI_CHAT_MODEL", model),
            )
            if not value
        ]
        if missing:
            raise ConfigurationError(
                "OpenAI chat is selected but not configured",
                detail=f"missing settings: {', '.join(missing)}",
            )

        self._model = model
        self._max_retries = settings.llm_max_retries
        self._client = build_client(settings, api_key, http_client=http_client)
        self._semaphore = asyncio.Semaphore(settings.llm_max_concurrency)

    @property
    def model_name(self) -> str:
        return self._model

    async def generate(
        self,
        messages: list[PromptMessage],
        *,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        """Call the model, retrying transient failures."""
        payload = cast(
            "list[ChatCompletionMessageParam]",
            [{"role": message.role.value, "content": message.content} for message in messages],
        )
        started = time.perf_counter()
        tally = RetryTally()

        try:
            async for attempt in AsyncRetrying(
                stop=stop_after_attempt(self._max_retries + 1),
                # Jitter matters: without it every request rejected in the same
                # second retries in the same later second, reproducing the
                # overload at each attempt.
                wait=wait_exponential_jitter(initial=0.5, max=8.0, jitter=0.5),
                retry=retry_if_exception(is_retryable),
                before_sleep=tally.before_sleep,
                reraise=True,
            ):
                with attempt:
                    number = attempt.retry_state.attempt_number
                    tally.start_attempt(number)
                    # One span per attempt, so a retried call shows each try,
                    # its failure class and the backoff gap between them. The
                    # httpx span of the request itself nests inside.
                    with span("llm.attempt", {"retry.attempt": number}):
                        completion = await self._call(
                            payload,
                            temperature=temperature,
                            max_output_tokens=max_output_tokens,
                            json_mode=json_mode,
                        )
        except Exception as exc:
            raise tally.failed(exc, self._normalise(exc)) from exc
        finally:
            # After `failed`, which counts the final attempt's 429.
            tally.report("llm")

        latency_ms = int((time.perf_counter() - started) * 1000)
        choice = completion.choices[0]
        usage = completion.usage

        result = LLMResponse(
            text=choice.message.content or "",
            model=self._model,
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
            latency_ms=latency_ms,
            retry_count=tally.retries,
            rate_limit_count=tally.rate_limited,
            # Non-optional in the SDK's types, so no fallback is needed.
            finish_reason=choice.finish_reason,
        )

        # Safe attributes only: never the prompt or the completion itself.
        logger.info(
            "LLM call completed",
            extra={
                "llm_model": self._model,
                "llm_input_tokens": result.input_tokens,
                "llm_output_tokens": result.output_tokens,
                "llm_latency_ms": result.latency_ms,
                "llm_retry_count": result.retry_count,
                "llm_finish_reason": result.finish_reason,
            },
        )
        return result

    async def _call(
        self,
        payload: list[ChatCompletionMessageParam],
        *,
        temperature: float,
        max_output_tokens: int | None,
        json_mode: bool,
    ) -> ChatCompletion:
        """One attempt, bounded by the concurrency semaphore."""
        # Arguments are passed explicitly rather than as **kwargs: the SDK
        # method is heavily overloaded, and a dict defeats the type checker
        # precisely where a wrong parameter name would fail only at runtime.
        # `omit` leaves a parameter out of the request entirely.
        async with self._semaphore:
            return await self._client.chat.completions.create(
                model=self._model,
                messages=payload,
                temperature=temperature,
                max_completion_tokens=(
                    max_output_tokens if max_output_tokens is not None else omit
                ),
                # JSON mode guarantees syntactic validity only. The schema is
                # still checked by the output guardrail, which also has to
                # handle valid JSON of the wrong shape.
                response_format=({"type": "json_object"} if json_mode else omit),
            )

    def _normalise(self, error: Exception) -> LLMError:
        """Translate a vendor failure into a domain exception.

        Messages are written here rather than taken from the provider: vendor
        text can echo back the organisation, the model name, or part of a key.
        """
        detail = type(error).__name__

        if isinstance(error, AuthenticationError | PermissionDeniedError):
            return LLMAuthenticationError(
                "The language model rejected the credentials",
                detail=f"{detail}: check the key and the project's model access",
            )
        if isinstance(error, RateLimitError):
            return LLMRateLimitError(
                "The language model is rate limiting requests. Try again shortly.",
                detail=detail,
            )
        if isinstance(error, APITimeoutError):
            return LLMTimeoutError(
                "The language model did not respond in time",
                detail=detail,
            )
        if isinstance(error, BadRequestError):
            # Usually a prompt that exceeds the context window. Not the caller's
            # fault and not actionable by them, so the message stays generic.
            return LLMError(
                "The request could not be processed by the language model",
                detail=f"{detail}: likely context length or parameter rejection",
            )
        if isinstance(error, APIConnectionError | APIStatusError):
            status = getattr(error, "status_code", "n/a")
            return LLMError(
                "The language model is currently unavailable",
                detail=f"{detail}: status={status}",
            )

        return LLMError("The language model call failed", detail=detail)
