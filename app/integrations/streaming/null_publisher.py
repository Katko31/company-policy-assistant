"""A publisher that discards events.

Selected with `EVENT_PUBLISHER=none`, so the API runs with no LocalStack at all,
just as `LLM_PROVIDER=fake` lets it run with no OpenAI key. Discarding is not
silent: every event is counted as dropped, and startup logs that analytics are
off. A no-op nobody can see is how a pipeline stops recording for weeks.
"""

from app.integrations.streaming.base import PublisherStats
from app.schemas.events import BaseEvent


class NullEventPublisher:
    """Counts events and sends them nowhere."""

    def __init__(self) -> None:
        self._stats = PublisherStats()

    @property
    def stats(self) -> PublisherStats:
        return self._stats

    def publish(self, event: BaseEvent) -> None:
        self._stats.accepted += 1
        self._stats.dropped += 1

    async def ping(self) -> bool:
        return False
