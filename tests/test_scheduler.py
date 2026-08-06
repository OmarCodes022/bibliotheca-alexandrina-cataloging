"""The sync schedule.

The interval is slept on an Event, so every test here can use a one hour
interval and still finish instantly: nothing is ever waited out.
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from ba.service.scheduler import SyncScheduler

LONG = 60  # minutes: any pass that happens must have been triggered, not timed


def wait_for(predicate, timeout: float = 2.0) -> bool:
    """Poll for an outcome instead of sleeping a fixed stretch."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


class FakeService:
    """Counts passes without touching a database, so the tests stay fast."""

    def __init__(self, *, enabled: bool = True, boom: Exception | None = None):
        self.cfg = SimpleNamespace(sync_enabled=enabled, sync_interval_minutes=15)
        self.boom = boom
        self.calls = 0

    def sync(self) -> dict:
        self.calls += 1
        if self.boom:
            raise self.boom
        return {"changes": 0}


@pytest.fixture
def fake():
    return FakeService()


def live_sync_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "ba-sync" and t.is_alive()]


# ------------------------------------------------------------- lifecycle ----
def test_start_and_stop_leave_no_thread_behind(fake):
    sched = SyncScheduler(fake, interval_minutes=LONG)
    sched.start()
    assert sched.running

    sched.stop()

    assert not sched.running
    assert live_sync_threads() == []
    assert fake.calls == 0, "the interval is waited out before the first pass"


def test_double_start_and_double_stop_are_safe(fake):
    sched = SyncScheduler(fake, interval_minutes=LONG)
    try:
        sched.start()
        sched.start()
        assert len(live_sync_threads()) == 1
    finally:
        sched.stop()
        sched.stop()
    assert not sched.running


def test_start_and_stop_can_be_repeated(fake):
    sched = SyncScheduler(fake, interval_minutes=LONG)
    for _ in range(3):
        sched.start()
        assert sched.running
        sched.trigger()
        sched.stop()
    assert live_sync_threads() == []
    assert not sched.running


def test_disabled_sync_makes_start_a_no_op():
    sched = SyncScheduler(FakeService(enabled=False), interval_minutes=LONG)
    sched.start()
    assert not sched.running
    assert live_sync_threads() == []
    sched.stop()  # still safe


def test_the_default_interval_comes_from_config(fake):
    assert SyncScheduler(fake).interval_seconds == 15 * 60


# ---------------------------------------------------------------- passes ----
def test_trigger_runs_a_pass_without_waiting_out_the_interval(fake):
    sched = SyncScheduler(fake, interval_minutes=LONG)
    try:
        sched.start()
        sched.trigger()
        assert wait_for(lambda: fake.calls == 1)
    finally:
        sched.stop()


def test_a_raising_pass_does_not_kill_the_thread(fake):
    sched = SyncScheduler(FakeService(boom=RuntimeError("share exploded")), interval_minutes=LONG)
    service = sched.service
    try:
        sched.start()
        sched.trigger()
        assert wait_for(lambda: sched.last_error() is not None)
        assert sched.last_error() == "RuntimeError: share exploded"
        assert sched.running

        sched.trigger()
        assert wait_for(lambda: service.calls == 2), "the schedule kept its appointment"
    finally:
        sched.stop()


def test_a_failed_pass_is_recorded_in_sync_runs(imported, tmp_path):
    """A real pass against a vanished share: `last_error` for the UI banner and
    a failed `sync_runs` row through run_sync's own path."""
    imported.cfg.sync_enabled = True
    imported.cfg.share_path = str(tmp_path / "vanished")
    sched = SyncScheduler(imported, interval_minutes=LONG)
    try:
        sched.start()
        sched.trigger()
        assert wait_for(lambda: sched.last_error() is not None)
        assert sched.running
    finally:
        sched.stop()  # joined, so the row below is read with no writer running

    assert "Blocked" in sched.last_error()
    row = imported.ctx.conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["ok"] == 0 and "not reachable" in row["error"]


def test_a_good_pass_clears_the_last_error(fake):
    fake.boom = RuntimeError("share offline")
    sched = SyncScheduler(fake, interval_minutes=LONG)
    try:
        sched.start()
        sched.trigger()
        assert wait_for(lambda: sched.last_error() is not None)

        fake.boom = None
        sched.trigger()
        assert wait_for(lambda: fake.calls == 2 and sched.last_error() is None)
    finally:
        sched.stop()
