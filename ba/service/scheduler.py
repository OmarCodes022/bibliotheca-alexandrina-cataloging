"""The sync schedule.

SPEC: sync "runs on a schedule (default every 15 minutes) and on demand". The
wait between passes is a `threading.Event`, not a sleep, so `stop()` and
`trigger()` take effect immediately instead of waiting the interval out. A pass
that raises is recorded and the loop continues: a scheduler that dies on the
first unreachable share would be worse than no scheduler at all.
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_MINUTES = 15


class SyncScheduler:
    """Runs `service.sync()` on an interval, on demand, and never noisily."""

    def __init__(self, service, *, interval_minutes: int | None = None):
        self.service = service
        minutes = interval_minutes if interval_minutes is not None else getattr(
            service.cfg, "sync_interval_minutes", DEFAULT_INTERVAL_MINUTES
        )
        self.interval_seconds = max(1.0, float(minutes) * 60.0)
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._error_lock = threading.Lock()
        self._last_error: str | None = None

    # ---- state -------------------------------------------------------------
    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def interval_minutes(self) -> float:
        return self.interval_seconds / 60.0

    def last_error(self) -> str | None:
        """The most recent failure, cleared by the next pass that succeeds."""
        with self._error_lock:
            return self._last_error

    # ---- control -----------------------------------------------------------
    def start(self) -> None:
        if not getattr(self.service.cfg, "sync_enabled", True) or self.running:
            return
        self._stopping.clear()
        self._wake.clear()
        self._thread = threading.Thread(target=self._loop, name="ba-sync", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        thread, self._thread = self._thread, None
        self._stopping.set()
        self._wake.set()
        if thread is not None:
            thread.join(timeout)

    def trigger(self) -> None:
        """Ask for a pass now. Returns without waiting for it to finish."""
        self._wake.set()

    # ---- the thread --------------------------------------------------------
    def _loop(self) -> None:
        # Waits first: starting the app should not fire a share-wide scan before
        # the administrator has had a chance to look at the settings screen.
        while not self._stopping.is_set():
            self._wake.wait(self.interval_seconds)
            self._wake.clear()
            if self._stopping.is_set():
                return
            self._run_once()

    def _run_once(self) -> None:
        try:
            self.service.sync()
        except Exception as exc:  # one bad pass must not end the schedule
            message = f"{type(exc).__name__}: {exc}"
            log.warning("scheduled sync failed: %s", message)
            with self._error_lock:
                self._last_error = message
        else:
            with self._error_lock:
                self._last_error = None
