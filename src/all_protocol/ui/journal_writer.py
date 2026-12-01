"""Batched, off-thread writer for the client journal.

``MainWindow._append_journal`` used to call ``LocalHistory.append_entry``
directly on the GUI thread.  Every protocol reply takes that path, and a
contended SQLite write can block for the full five-second busy timeout, so a
busy database froze the interface.

Appends are now queued and drained by a worker thread.  Rotation and failure
are reported as signals, which Qt delivers on the GUI thread because the
receiver lives there.  ``flush`` blocks until the queue is empty, so shutdown
and destructive operations (clearing the log) can establish an ordering
guarantee instead of racing the writer.
"""

import logging
from collections import deque
from threading import Condition, Thread
from time import monotonic

from PySide6.QtCore import QObject, Signal


class JournalWriter(QObject):
    """Drains queued journal entries to disk without touching the GUI thread."""

    rotated = Signal(object)
    """Emitted with the entry that triggered a log rotation."""

    failed = Signal(str)
    """Emitted with a user-facing message when an append could not be saved."""

    PENDING_ENTRIES = 4096
    BATCH_SIZE = 256
    FLUSH_SECONDS = 0.05

    def __init__(self, history, parent=None):
        super().__init__(parent)
        self._history = history
        self._pending: deque = deque()
        self._condition = Condition()
        self._stopping = False
        self._busy = False
        self._written = 0
        self._failed = 0
        self._dropped = 0
        # Daemon so a writer that outlives its window (a closed event loop, a
        # test that never pumps events) cannot hang interpreter shutdown. The
        # normal path is an explicit close() once the I/O loop has stopped.
        self._thread = Thread(target=self._run, name="client-journal", daemon=True)
        self._thread.start()

    @property
    def written(self) -> int:
        return self._written

    @property
    def failed_writes(self) -> int:
        return self._failed

    @property
    def dropped(self) -> int:
        """Entries discarded because the queue was already full."""
        return self._dropped

    @property
    def pending(self) -> int:
        with self._condition:
            return len(self._pending)

    def append(self, entry) -> None:
        """Queue one entry. Never blocks on disk and never raises."""
        with self._condition:
            if self._stopping:
                self._dropped += 1
                return
            self._pending.append(entry)
            if len(self._pending) > self.PENDING_ENTRIES:
                self._pending.popleft()
                self._dropped += 1
            self._condition.notify()

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait for the queue to drain. Returns False on timeout."""
        deadline = monotonic() + timeout
        with self._condition:
            while (self._pending or self._busy) and monotonic() < deadline:
                self._condition.wait(0.01)
            return not self._pending and not self._busy

    def close(self) -> None:
        with self._condition:
            if self._stopping:
                return
            self._stopping = True
            self._condition.notify_all()
        self._thread.join()

    def _run(self):
        while (batch := self._take()) is not None:
            try:
                for entry in batch:
                    self._write(entry)
            except Exception:  # noqa: BLE001 - one bad batch must not end the writer
                self._failed += 1
                logging.exception("日志写入线程遇到未预期错误，已跳过该批次")
                self.failed.emit("无法保存本地请求日志")
            finally:
                # ``flush`` waits on ``_busy``; leaving it set on the way out
                # would turn every later flush into a guaranteed timeout.
                with self._condition:
                    self._busy = False
                    self._condition.notify_all()

    def _take(self):
        with self._condition:
            while not self._pending and not self._stopping:
                self._condition.wait(self.FLUSH_SECONDS)
            if not self._pending:
                return None
            batch = []
            while self._pending and len(batch) < self.BATCH_SIZE:
                batch.append(self._pending.popleft())
            self._busy = True
            return batch

    def _write(self, entry):
        try:
            rotated = self._history.append_entry(entry)
        except Exception:  # noqa: BLE001 - a single bad entry must not stop the rest
            # Broad on purpose: an unsupported target type or an unexpected
            # encoding failure used to end this thread, and a dead writer is
            # invisible - the queue keeps accepting entries and only starts
            # dropping them thousands later.
            self._failed += 1
            logging.exception("无法保存本地请求日志")
            self.failed.emit("无法保存本地请求日志")
            return
        self._written += 1
        if rotated:
            self.rotated.emit(entry)
