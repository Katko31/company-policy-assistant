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
