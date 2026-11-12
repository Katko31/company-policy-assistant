"""Where the consumer has read up to, per shard.

Kinesis does not remember a consumer's position (the KCL keeps it in DynamoDB;
this project keeps it in a file). Without it every restart re-reads the whole
retention window -- 24 hours by default -- and relies on deduplication to throw
nearly all of it away.

The checkpoint is advanced only *after* the events it covers are on disk. The
opposite order loses data: a crash between saving the position and writing the
file skips those events for ever. This order duplicates instead, and duplicates
are what `event_id` deduplication exists to absorb. At-least-once plus
idempotent writes is the whole delivery model.

Positions are bound to one incarnation of the stream (its ARN and creation
time). A stream deleted and recreated under the same name -- which is what
LocalStack does on every restart -- has new sequence numbers, and resuming
"after" a number from the old one is rejected by the API. A mismatch therefore
discards the old positions and starts from the beginning of the new stream.
"""

import json
import os
from pathlib import Path

from app.core.logging import get_logger

logger = get_logger(__name__)


class CheckpointStore:
    """Last processed sequence number per shard, persisted as JSON."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._stream: str | None = None
        self._positions: dict[str, str] = {}

    def bind(self, stream_identity: str) -> None:
        """Load positions recorded for this stream, discarding any others."""
        stored_stream, positions = self._load()
        if stored_stream is not None and stored_stream != stream_identity:
            logger.warning(
                "Stream was recreated since the last checkpoint; starting from its beginning",
                extra={"discarded_shards": len(positions)},
            )
            positions = {}
        self._stream = stream_identity
        self._positions = positions

    def get(self, shard_id: str) -> str | None:
        """Sequence number of the last record stored from this shard."""
        return self._positions.get(shard_id)

    def save(self, positions: dict[str, str]) -> None:
        """Merge new positions and write them atomically.

        Write-then-rename: a crash mid-write leaves the previous file intact
        rather than a truncated one that fails to parse on the next start.
        """
        if self._stream is None:
            raise RuntimeError("CheckpointStore.bind must be called before save")
        if not positions:
            return
        self._positions.update(positions)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + ".tmp")
        payload = {"stream": self._stream, "positions": self._positions}
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
        os.replace(tmp, self._path)

    def _load(self) -> tuple[str | None, dict[str, str]]:
        if not self._path.exists():
            return None, {}
        data = json.loads(self._path.read_text())
        stream = data.get("stream") if isinstance(data, dict) else None
        positions = data.get("positions") if isinstance(data, dict) else None
        if (
            not isinstance(stream, str)
            or not isinstance(positions, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in positions.items())
        ):
            # Refuse rather than guess: starting from the beginning would
            # silently re-read a day of events, starting from the end would
            # silently skip some.
            raise ValueError(f"Checkpoint file {self._path} is malformed")
        return stream, positions
