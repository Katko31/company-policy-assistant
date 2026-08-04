"""Fixtures shared by integration tests.

Integration tests run against the developer's local database, so they must
control its contents: retrieval searches everything indexed, and a document left
behind by another test — or by manual experimentation — will surface in results
and make assertions depend on run order. That is how
`test_question_is_answered_from_the_documents` passed in isolation and failed in
a full run, matching a leftover `policies.csv` instead of its own fixture.
"""

import asyncio
from collections.abc import Iterator

import pytest
from sqlalchemy import text

from app.core.config import Environment, Settings
from app.db.session import create_engine
from tests.conftest import database_port_is_open


@pytest.fixture(autouse=True)
def clean_database() -> Iterator[None]:
    """Empty the document and conversation tables before each test.

    Deletes rather than truncates so foreign-key cascades apply, and refuses to
    run outside a local or test environment: wiping tables is exactly the kind
    of convenience that must not be reachable from anywhere real.

    Sample documents removed by this are restored with `make seed`.
    """
    settings = Settings()
    if settings.environment is Environment.PRODUCTION:
        pytest.fail("Integration tests must never run against a production database")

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

    # Checked rather than attempted-and-caught: swallowing the exception would
    # also hide a genuinely broken database behind a silent no-op. When nothing
    # is listening, the tests themselves skip with an actionable message.
    if database_port_is_open():
        asyncio.run(_wipe())

    yield
