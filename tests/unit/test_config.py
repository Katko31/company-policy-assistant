"""Configuration tests, focused above all on secrets not leaking."""

import logging

import pytest

from app.core.config import Environment, LLMProvider, Settings
from app.core.logging import JSONFormatter


@pytest.fixture
def settings() -> Settings:
    """Settings carrying deliberately recognisable secrets."""
    return Settings(
        environment=Environment.TEST,
        postgres_password="SUPER-SECRET-DB-PASSWORD",
        azure_openai_api_key="SUPER-SECRET-AZURE-KEY",
    )


def test_secrets_are_masked_in_repr(settings: Settings) -> None:
    """Printing the settings must not reveal secrets.

    The most common leak is logger.info("config: %s", settings), or the settings
    object being captured in a traceback. SecretStr covers both.
    """
    dumped = repr(settings)

    assert "SUPER-SECRET-DB-PASSWORD" not in dumped
    assert "SUPER-SECRET-AZURE-KEY" not in dumped
    assert "**********" in dumped


def test_secret_value_requires_explicit_call(settings: Settings) -> None:
    """The real value is only reachable through an explicit call."""
    assert settings.azure_openai_api_key.get_secret_value() == "SUPER-SECRET-AZURE-KEY"


def test_secrets_are_masked_in_model_dump(settings: Settings) -> None:
    """Serialising the settings must not reveal secrets.

    Separate from the repr test: `database_url` assembles the password into a
    string, and declaring it as a @computed_field would place it in both
    model_dump() and model_dump_json() -- that is, in any log that serialises
    the configuration.
    """
    assert "SUPER-SECRET-DB-PASSWORD" not in settings.model_dump_json()
    assert "SUPER-SECRET-AZURE-KEY" not in settings.model_dump_json()
    assert "database_url" not in settings.model_dump()


def test_no_computed_fields_are_exposed(settings: Settings) -> None:
    """No computed field may exist on Settings at all.

    A per-field test only catches the fields someone thought to test. This
    guards the rule itself: computed fields land in repr() and model_dump(),
    and every value here is either a secret or derived from one. Anything
    genuinely worth publishing should be logged explicitly at startup instead.
    """
    computed = list(type(settings).model_computed_fields)

    assert computed == [], (
        f"Computed fields found: {computed}. Use a plain @property instead - "
        "computed fields are serialised into every dump and repr."
    )


def test_database_url_is_assembled_from_parts(settings: Settings) -> None:
    """The URL is built from fields and contains the password only inside itself."""
    url = settings.database_url

    assert url.startswith("postgresql+asyncpg://")
    assert "SUPER-SECRET-DB-PASSWORD" in url
    # The settings object itself remains safe to print.
    assert "SUPER-SECRET-DB-PASSWORD" not in repr(settings)


def test_secret_is_not_written_to_json_logs(
    settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """A settings object that reaches the log must not reveal secrets."""
    formatter = JSONFormatter()
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="settings: %s",
        args=(settings,),
        exc_info=None,
    )

    output = formatter.format(record)

    assert "SUPER-SECRET-AZURE-KEY" not in output
    assert "SUPER-SECRET-DB-PASSWORD" not in output


def test_defaults_allow_running_without_env_file() -> None:
    """Without a .env file the application runs on the fake provider."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.llm_provider is LLMProvider.FAKE
    assert settings.embedding_dimensions == 1536
    assert settings.azure_openai_api_key.get_secret_value() == ""


def test_langsmith_stays_disabled_without_key() -> None:
    """The flag alone, with no key, must not activate LangSmith."""
    settings = Settings(_env_file=None, langsmith_tracing=True)  # type: ignore[call-arg]

    assert settings.is_langsmith_enabled is False
