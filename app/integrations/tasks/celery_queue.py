"""Celery-backed task queue.

The only place in the application, apart from the worker itself, that knows the
queue is Celery. Everything above it depends on the `TaskQueue` protocol.
"""

from celery import Celery

from app.core.logging import get_logger

logger = get_logger(__name__)


class CeleryTaskQueue:
    """Enqueues tasks on a Celery application."""

    def __init__(self, celery_app: Celery) -> None:
        self._celery = celery_app

    def enqueue(self, task_name: str, *args: object) -> None:
        """Send a task to the broker.

        `send_task` by name rather than importing the task function: the API
        process has no reason to import the worker's dependencies, and a name is
        all the broker needs.
        """
        self._celery.send_task(task_name, args=list(args))
