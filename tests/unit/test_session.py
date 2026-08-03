"""Tests for engine construction.

These assert that every timeout is actually configured. The defaults they
replace are the dangerous kind: asyncpg connects with a 60 s limit and runs
statements with none at all, so an engine built without explicit bounds looks
perfectly healthy right up to the moment one slow query starts holding a
connection and the pool drains.
"""

from app.core.config import Settings
from app.db.session import build_connect_args, create_engine


def test_connect_and_command_timeouts_are_set() -> None:
    """Client-side limits must be explicit, not left to the driver."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    args = build_connect_args(settings)

    assert args["timeout"] == settings.db_connect_timeout_seconds
    assert args["command_timeout"] == settings.db_command_timeout_seconds


def test_server_side_timeouts_are_set() -> None:
    """The server must enforce its own limits.

    A client-side timeout alone only stops the client waiting: the server keeps
    executing the abandoned query and holding its resources. statement_timeout
    is what actually cancels the work.
    """
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    server_settings = build_connect_args(settings)["server_settings"]

    assert server_settings["statement_timeout"] == str(
        int(settings.db_statement_timeout_seconds * 1000)
    )
    assert server_settings["idle_in_transaction_session_timeout"] == str(
        int(settings.db_idle_in_transaction_timeout_seconds * 1000)
    )
    # Makes connections identifiable in pg_stat_activity during debugging.
    assert server_settings["application_name"] == settings.app_name


def test_pool_is_bounded_and_fails_fast() -> None:
    """A saturated pool must reject rather than queue indefinitely."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    engine = create_engine(settings)

    assert engine.pool.size() == settings.db_pool_size
    assert engine.pool._timeout == settings.db_pool_timeout_seconds  # type: ignore[attr-defined]


def test_timeouts_follow_configuration() -> None:
    """Overriding the settings must change the engine, not just the config.

    Guards against the value being hardcoded in create_engine while the setting
    silently does nothing.
    """
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        db_connect_timeout_seconds=1.5,
        db_statement_timeout_seconds=7.0,
    )
    args = build_connect_args(settings)

    assert args["timeout"] == 1.5
    assert args["server_settings"]["statement_timeout"] == "7000"


def test_sql_echo_is_disabled() -> None:
    """Echo would print statement parameters, which include document text."""
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert create_engine(settings).echo is False
