"""Tests for startup consistency checks.

These cover mistakes that per-field validation cannot: each setting is valid on
its own, and only the combination is wrong.
"""

from typing import Any

import pytest

from app.core.config import LLMProvider, Settings
from app.core.exceptions import ConfigurationError
from app.core.startup import (
    run_startup_checks,
    safe_otlp_endpoint,
    verify_embedding_dimensions,
    verify_embedding_model_width,
    verify_otlp_endpoint,
    verify_reaper_threshold,
)
from app.db.models import EMBEDDING_DIMENSIONS


def test_matching_width_passes() -> None:
    """The default configuration agrees with the schema."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    verify_embedding_dimensions(settings)


@pytest.mark.parametrize("width", [256, 512, 1024, 1999])
def test_mismatched_width_is_rejected(width: int) -> None:
    """A width that differs from the column must stop startup.

    All of these are legitimate outputs for text-embedding-3-large and pass
    every per-field check: they are under the 2000-dimension index ceiling and
    positive. Only the schema disagrees. Without this check the application
    starts, accepts an upload, pays for the embedding call, and only then fails
    with a driver-level "expected 1536 dimensions" error surfaced as a 500.
    """
    settings = Settings(_env_file=None, embedding_dimensions=width)  # type: ignore[call-arg]

    with pytest.raises(ConfigurationError) as exc_info:
        verify_embedding_dimensions(settings)

    assert "does not match the database schema" in exc_info.value.message
    # The detail must say what to do, not merely that something is wrong.
    assert exc_info.value.detail is not None
    assert "migration" in exc_info.value.detail
    assert str(EMBEDDING_DIMENSIONS) in exc_info.value.detail


def test_startup_checks_run_every_check() -> None:
    """The aggregate entry point surfaces the same failure."""
    settings = Settings(_env_file=None, embedding_dimensions=1024)  # type: ignore[call-arg]

    with pytest.raises(ConfigurationError):
        run_startup_checks(settings)


class TestReaperThreshold:
    """The sweep must not re-queue documents that are merely still processing."""

    def test_threshold_above_the_time_limit_passes(self) -> None:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            stuck_document_threshold_seconds=900,
            celery_task_time_limit_seconds=600,
        )

        verify_reaper_threshold(settings)

    @pytest.mark.parametrize("threshold", [600, 300, 60])
    def test_threshold_at_or_below_the_time_limit_is_rejected(self, threshold: int) -> None:
        """Otherwise a slow document is swept up while a worker still holds it.

        The work is then done twice and the embedding provider billed twice,
        and the status flips back and forth for anyone polling -- none of which
        looks like a misconfiguration from the outside.
        """
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            stuck_document_threshold_seconds=threshold,
            celery_task_time_limit_seconds=600,
        )

        with pytest.raises(ConfigurationError) as exc_info:
            verify_reaper_threshold(settings)

        assert exc_info.value.detail is not None
        assert "re-queue documents that are still being processed" in exc_info.value.detail

    def test_startup_checks_include_the_threshold(self) -> None:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            stuck_document_threshold_seconds=60,
            celery_task_time_limit_seconds=600,
        )

        with pytest.raises(ConfigurationError):
            run_startup_checks(settings)


class TestEmbeddingModelWidth:
    """The model and OPENAI_EMBEDDING_SEND_DIMENSIONS must agree with the column."""

    @staticmethod
    def _settings(**overrides: Any) -> Settings:
        base: dict[str, Any] = {
            "_env_file": None,
            "llm_provider": LLMProvider.OPENAI,
            "openai_api_key": "test-key",
        }
        base.update(overrides)
        return Settings(**base)

    def test_default_configuration_passes(self) -> None:
        """3-large asked for 1536: the configuration verified against the live API."""
        verify_embedding_model_width(self._settings())

    def test_ada_with_requested_width_is_rejected(self) -> None:
        """ada-002 rejects the parameter: every call would be a 400."""
        settings = self._settings(openai_embedding_model="text-embedding-ada-002")

        with pytest.raises(ConfigurationError, match="does not accept"):
            verify_embedding_model_width(settings)

    def test_ada_without_requested_width_passes(self) -> None:
        """Its native width is 1536, which is exactly the column."""
        settings = self._settings(
            openai_embedding_model="text-embedding-ada-002",
            openai_embedding_send_dimensions=False,
        )

        verify_embedding_model_width(settings)

    def test_large_model_at_native_width_is_rejected(self) -> None:
        """Without truncation 3-large returns 3072, and every batch would fail."""
        settings = self._settings(openai_embedding_send_dimensions=False)

        with pytest.raises(ConfigurationError, match="3072"):
            verify_embedding_model_width(settings)

    def test_unknown_model_is_trusted(self) -> None:
        """Nothing to check against; the adapter's size check still applies."""
        settings = self._settings(
            openai_embedding_model="some-future-embedding-model",
            openai_embedding_send_dimensions=False,
        )

        verify_embedding_model_width(settings)

    def test_fake_provider_is_not_checked(self) -> None:
        """OpenAI model settings mean nothing when they are not in use."""
        settings = self._settings(
            llm_provider=LLMProvider.FAKE,
            openai_embedding_model="text-embedding-ada-002",
        )

        verify_embedding_model_width(settings)

    def test_startup_runs_this_check(self) -> None:
        settings = self._settings(openai_embedding_send_dimensions=False)

        with pytest.raises(ConfigurationError, match="3072"):
            run_startup_checks(settings)


class TestOtlpEndpoint:
    """A bad endpoint fails every export on a background thread, silently."""

    @staticmethod
    def _settings(endpoint: str, enabled: bool = True) -> Settings:
        return Settings(  # type: ignore[call-arg]
            _env_file=None, otel_enabled=enabled, otlp_endpoint=endpoint
        )

    @pytest.mark.parametrize(
        "endpoint", ["http://localhost:4317", "https://collector.internal:443"]
    )
    def test_usable_endpoints_pass(self, endpoint: str) -> None:
        verify_otlp_endpoint(self._settings(endpoint))

    @pytest.mark.parametrize(
        "endpoint",
        ["localhost:4317", "http://localhost", "grpc://localhost:4317", "http://:4317", ""],
    )
    def test_unusable_endpoints_are_rejected(self, endpoint: str) -> None:
        with pytest.raises(ConfigurationError, match="not a usable gRPC address"):
            verify_otlp_endpoint(self._settings(endpoint))

    def test_http_receiver_port_is_rejected(self) -> None:
        """4318 is OTLP/HTTP; the gRPC exporter cannot talk to it."""
        with pytest.raises(ConfigurationError, match="OTLP/HTTP port"):
            verify_otlp_endpoint(self._settings("http://localhost:4318"))

    def test_ignored_when_telemetry_is_off(self) -> None:
        verify_otlp_endpoint(self._settings("not a url", enabled=False))

    @pytest.mark.parametrize("endpoint", ["http://[::1", "http://localhost:43x7"])
    def test_malformed_address_is_a_configuration_error(self, endpoint: str) -> None:
        """Not a bare ValueError from urllib, which skips the project's handling."""
        with pytest.raises(ConfigurationError, match="not a usable gRPC address"):
            verify_otlp_endpoint(self._settings(endpoint))

    @pytest.mark.parametrize(
        "endpoint",
        ["http://user:s3cr3t-value@collector:4317", "http://s3cr3t-value@collector:4317"],
    )
    def test_credentials_are_refused_and_never_quoted(self, endpoint: str) -> None:
        """The address is logged at startup; a password in it would be too."""
        with pytest.raises(ConfigurationError, match="must not contain credentials") as raised:
            verify_otlp_endpoint(self._settings(endpoint))
        assert "s3cr3t-value" not in f"{raised.value} {raised.value.detail}"

    def test_rejection_does_not_quote_the_value(self) -> None:
        with pytest.raises(ConfigurationError) as raised:
            verify_otlp_endpoint(self._settings("grpc://s3cr3t-value:4317"))
        assert "s3cr3t-value" not in f"{raised.value} {raised.value.detail}"

    @pytest.mark.parametrize(
        ("endpoint", "shown"),
        [
            ("http://user:pass@collector:4317/x?token=t", "http://collector:4317"),
            ("http://[::1]:4317", "http://[::1]:4317"),
            ("http://[::1", "<invalid>"),
            ("collector", "<invalid>"),
        ],
    )
    def test_logged_form_keeps_only_scheme_host_and_port(self, endpoint: str, shown: str) -> None:
        assert safe_otlp_endpoint(endpoint) == shown
