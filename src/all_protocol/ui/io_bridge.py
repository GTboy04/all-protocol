import asyncio
import logging
from collections.abc import Coroutine
from concurrent.futures import Future
from threading import Thread

from PySide6.QtCore import QObject, Signal

from ..application.session import Session


class IoBridge(QObject):
    """Runs one asyncio session on a dedicated thread and forwards its events."""

    event = Signal(object)
    stopped = Signal()

    def __init__(self, create_session=Session, close_session=Session.disconnect):
        super().__init__()
        self._loop = asyncio.new_event_loop()
        self.session = create_session(self._emit)
        self._close_session = close_session
        self._stopping = False
        self._submitted = 0
        self._dropped = 0
        self._thread = Thread(target=self._run, name="protocol-io")
        self._thread.start()

    @property
    def submitted_operations(self) -> int:
        return self._submitted

    @property
    def dropped_operations(self) -> int:
        """Operations that were never started because the bridge was closing."""
        return self._dropped

    def _emit(self, event):
        self.event.emit(event)

    def _cleanup(self):
        pass

    def _run(self):
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
        finally:
            self._loop.close()
            self._cleanup()
            self.stopped.emit()

    def submit(self, operation: Coroutine) -> Future | None:
        """Schedule one coroutine on the I/O loop and return a handle to it.

        Callers that care about the outcome can wait on or inspect the handle;
        callers that do not may ignore it, which is what the previous
        fire-and-forget signature forced on everyone.  Returns ``None`` when the
        coroutine was never started, so a caller can tell "dropped" from
        "queued" instead of losing the work silently.
        """
        if self._stopping or self._loop.is_closed():
            operation.close()
            self._dropped += 1
            logging.warning("Dropped %s: the I/O bridge is shutting down", operation.__qualname__)
            return None
        self._submitted += 1
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        future.add_done_callback(self._report_failure)
        return future

    def shutdown(self):
        if self._stopping:
            return
        self._stopping = True
        if self._loop.is_closed():
            return
        future = asyncio.run_coroutine_threadsafe(self._close_session(self.session), self._loop)
        future.add_done_callback(self._finish)

    def join(self):
        self.shutdown()
        self._thread.join()

    def _finish(self, future: Future):
        self._report_failure(future)
        self._loop.call_soon_threadsafe(self._loop.stop)

    @staticmethod
    def _report_failure(future: Future):
        if not future.cancelled() and (error := future.exception()) is not None:
            logging.error("Background task failed", exc_info=error)
