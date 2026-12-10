"""Fixtures shared by integration tests.

Integration tests run against the developer's local database, so they must
control its contents: retrieval searches everything indexed, and a document left
behind by another test — or by manual experimentation — will surface in results
and make assertions depend on run order. That is how
`test_question_is_answered_from_the_documents` passed in isolation and failed in
a full run, matching a leftover `policies.csv` instead of its own fixture.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.core.config import Environment, Settings
from app.db.session import create_engine
from app.integrations.streaming.kinesis_client import kinesis_client
from tests.conftest import (
    TEST_UPLOAD_DIRECTORY,
    database_port_is_open,
    localstack_port_is_open,
    skip_or_fail_without_localstack,
)
from tests.fixtures.kinesis import localstack_settings

if TYPE_CHECKING:
    from types_aiobotocore_kinesis import KinesisClient


class RecordingQueue:
    """A TaskQueue that records instead of dispatching.

    Integration tests must not need a broker. Pointing them at a real Redis
    would make the suite depend on another service and, worse, make assertions
    turn on whether a worker happened to be up and fast enough -- passing or
    failing on timing rather than on behaviour.

    Tests that need the work actually done call the task body directly, which
    runs the same code the worker would.
    """

    def __init__(self) -> None:
        self.queued: list[tuple[str, list[object]]] = []

    def enqueue(self, task_name: str, *args: object) -> None:
        self.queued.append((task_name, list(args)))


class BrokenQueue:
    """A TaskQueue whose broker is unreachable.

    Models the case the enqueue compensation exists for: the document row is
    already committed when the queue refuses the task.
    """

    def enqueue(self, task_name: str, *args: object) -> None:
        raise ConnectionError("broker unreachable")


def _refuse_production(settings: Settings) -> None:
    """Stop before any cleanup when the settings describe production.

    Called first, unconditionally: guarding only the database wipe once let a
    run with PostgreSQL down skip the guard and go on to delete staged files.
    """
    if settings.environment is Environment.PRODUCTION:
        pytest.fail("Integration tests must never run against a production environment")


def _wipe_tables(settings: Settings) -> None:
    """Delete every document and conversation."""
    _refuse_production(settings)

    async def _wipe() -> None:
        engine = create_engine(settings)
        try:
            async with engine.begin() as connection:
                # documents cascades to document_chunks, conversations to
                # chat_messages, so two statements clear everything.
                await connection.execute(text("DELETE FROM documents"))
                await connection.execute(text("DELETE FROM conversations"))
        finally:
            await engine.dispose()

    asyncio.run(_wipe())


@pytest.fixture(scope="session", autouse=True)
def clean_database_after_the_suite() -> Iterator[None]:
    """Leave the database empty after the last integration test, too.

    The per-test wipe runs *before* each test, so the last test's data used to
    stay behind: a PENDING `stranded.txt` from the recovery tests showed up in
    `GET /documents` and looked like a real stuck upload.
    """
    yield
    if database_port_is_open():
        _wipe_tables(Settings())


@pytest.fixture(autouse=True)
def clean_database() -> Iterator[None]:
    """Empty the document and conversation tables before each test.

    Deletes rather than truncates so foreign-key cascades apply, and refuses to
    run outside a local or test environment: wiping tables is exactly the kind
    of convenience that must not be reachable from anywhere real.

    Sample documents removed by this are restored with `make seed`.
    """
    settings = Settings()
    _refuse_production(settings)

    # Checked rather than attempted-and-caught: swallowing the exception would
    # also hide a genuinely broken database behind a silent no-op. When nothing
    # is listening, the tests themselves skip with an actionable message.
    if database_port_is_open():
        _wipe_tables(settings)

    yield

    # Tests stage real files, and before this existed they simply accumulated:
    # an audit found 63 orphans left behind by earlier runs. The suite cleans up
    # after itself for the same reason it wipes the tables -- leftovers make
    # later assertions depend on run order.
    _remove_staged_uploads(settings)


def _remove_staged_uploads(settings: Settings) -> None:
    """Delete staged uploads left by a test, only ever in the test directory."""
    directory = Path(settings.upload_storage_path)
    if directory.resolve() != Path(TEST_UPLOAD_DIRECTORY).resolve():
        pytest.fail(f"refusing to delete uploads outside the test directory: {directory}")
    if not directory.exists():
        return
    for path in directory.glob("*.upload"):
        path.unlink(missing_ok=True)


@pytest_asyncio.fixture
async def kinesis_stream(
    request: pytest.FixtureRequest,
) -> AsyncIterator[tuple["KinesisClient", str]]:
    """A throwaway LocalStack stream, deleted afterwards, and a client for it."""
    if not localstack_port_is_open():
        skip_or_fail_without_localstack(request.config, "LocalStack is not running; 'make up'")

    name = f"test-events-{uuid.uuid4().hex[:8]}"
    async with kinesis_client(localstack_settings()) as client:
        await client.create_stream(StreamName=name, ShardCount=1)
        waiter = client.get_waiter("stream_exists")
        await waiter.wait(StreamName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 30})
        try:
            yield client, name
        finally:
            await client.delete_stream(StreamName=name, EnforceConsumerDeletion=True)
