"""Construction-time tests for the OpenAI chat adapter.

Retry classification and error normalisation are covered elsewhere; these pin
what is decided when the client is built, which is where a misconfiguration
must surface -- at startup, not on the first question.
"""

from typing import Any

import pytest

from app.core.config import Environment, LLMProvider, Settings
from app.core.exceptions import ConfigurationError
from app.integrations.llm.openai_client import OpenAILLMClient


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "_env_file": None,
        "environment": Environment.TEST,
        "llm_provider": LLMProvider.OPENAI,
        "openai_api_key": "test-key",
    }
    base.update(overrides)
    return Settings(**base)


def test_missing_key_fails_at_construction() -> None:
    with pytest.raises(ConfigurationError, match="not configured") as exc_info:
        OpenAILLMClient(_settings(openai_api_key=""))

    assert exc_info.value.detail is not None
    assert "OPENAI_API_KEY" in exc_info.value.detail


def test_configured_model_is_reported() -> None:
    client = OpenAILLMClient(_settings(openai_chat_model="gpt-4.1-mini"))

    assert client.model_name == "gpt-4.1-mini"


def test_sdk_does_not_retry_on_its_own() -> None:
    """The SDK's own retries would nest inside ours and hide the real count."""
    client = OpenAILLMClient(_settings())

    assert client._client.max_retries == 0


def test_sdk_environment_variables_are_not_consulted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stray OPENAI_BASE_URL must not redirect calls, key included."""
    monkeypatch.setenv("OPENAI_BASE_URL", "https://attacker.example/v1")

    client = OpenAILLMClient(_settings())

    assert str(client._client.base_url).startswith("https://api.openai.com/")


class TestRateLimitAccounting:
    """429s are counted even when a retry absorbs them.

    Analytics report a 429 count; if only requests that finally *failed* with
    429 were counted, a provider throttling every other call would report zero
    for as long as retries kept winning.
    """

    @staticmethod
    def _rate_limit() -> Exception:
        import httpx
        from openai import RateLimitError

        request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        return RateLimitError(
            "rate limited", response=httpx.Response(429, request=request), body=None
        )

    @staticmethod
    def _completion() -> Any:
        from openai.types.chat import ChatCompletion

        return ChatCompletion.model_validate(
            {
                "id": "c",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "{}"},
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
        )

    @staticmethod
    def _client(monkeypatch: pytest.MonkeyPatch, outcomes: list[Any]) -> OpenAILLMClient:
        from tenacity import wait_none

        monkeypatch.setattr(
            "app.integrations.llm.openai_client.wait_exponential_jitter",
            lambda **kwargs: wait_none(),
        )
        client = OpenAILLMClient(_settings(llm_max_retries=3))

        async def scripted(*args: Any, **kwargs: Any) -> Any:
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(client, "_call", scripted)
        return client

    async def test_absorbed_429s_are_reported_on_the_response(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = self._client(
            monkeypatch, [self._rate_limit(), self._rate_limit(), self._completion()]
        )

        response = await client.generate([])

        assert (response.retry_count, response.rate_limit_count) == (2, 2)

    async def test_exhausted_retries_report_every_429_on_the_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.exceptions import LLMRateLimitError

        client = self._client(monkeypatch, [self._rate_limit() for _ in range(4)])

        with pytest.raises(LLMRateLimitError) as exc_info:
            await client.generate([])

        assert (exc_info.value.retry_count, exc_info.value.rate_limit_count) == (3, 4)
