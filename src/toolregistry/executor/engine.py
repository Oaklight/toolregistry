"""Shareable ownership of execution resources, independent of tool registration."""

from ._inline_backend import InlineBackend
from ._process_backend import ProcessPoolBackend
from ._thread_backend import ThreadBackend


class ExecutionEngine:
    """Own lazy execution pools shared by one or more registries.

    The creator owns shutdown. Registries borrowing an engine never shut
    down its pools. No additional scheduling or IPC is added to calls.
    """

    def __init__(
        self,
        *,
        max_threads: int | None = None,
        max_processes: int | None = None,
    ) -> None:
        self.thread_backend = ThreadBackend(max_workers=max_threads)
        self.process_backend = ProcessPoolBackend(max_workers=max_processes)
        self.inline_backend = InlineBackend()

    def shutdown(self, wait: bool = False) -> None:
        """Release pools; subsequent submissions recreate them lazily."""
        self.thread_backend.shutdown(wait=wait)
        self.process_backend.shutdown(wait=wait)
