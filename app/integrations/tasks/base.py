"""Task queue interface.

Every other outbound dependency in this project sits behind a protocol -- the
embedding provider, the chat model, the vector store -- and the queue was the
one exception: `IngestionService` imported Celery directly and called
`send_task`. Practically it worked, since tests substitute a recorder by duck
typing, but it was a hole in exactly the boundary this project cares about most,
and the import-linter contracts could not see it.

The interface is deliberately tiny. Enqueuing is all the business layer does;
everything else about Celery -- routing, retries, acknowledgement, result
backends -- belongs to the worker, which is free to use the SDK directly.
"""

from typing import Protocol, runtime_checkable


@runtime_checkable
class TaskQueue(Protocol):
    """Hands work to a background worker."""

    def enqueue(self, task_name: str, *args: object) -> None:
        """Schedule a task by name.

        Deliberately fire-and-forget: it returns nothing to wait on. Progress is
        tracked through the document's own status, which the client polls, so a
        task id would be a second source of truth that could disagree with the
        first.

        Raises:
            Exception: The broker is unreachable. Left to the caller: the row is
                already committed, so the caller decides what a failure to
                enqueue means.
        """
        ...
