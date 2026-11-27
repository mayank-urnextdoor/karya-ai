"""Fires ``on_schedule`` workflows and flushes the quiet-hours outbox.

The scheduler is a plain async loop around :meth:`Scheduler.tick`, and ``tick`` reads
time only from the injected clock, so tests drive it deterministically::

    clock = FakeClock(datetime(2026, 12, 7, 4, 30, tzinfo=UTC))   # 10:00 IST
    scheduler = Scheduler(engine, clock=clock)
    clock.set(...18:00 IST...)
    await scheduler.tick()   # fires the 18:00 reminder workflow exactly once

Semantics:

* Cron expressions are evaluated in the business timezone.
* The last fire time per workflow is persisted, so restarts do not re-fire.
* A workflow that has never fired counts from when the scheduler was created; missed
  occurrences are *coalesced* into a single run (no burst of catch-up reminders).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime

from karya.clock import Clock
from karya.engine import Engine, EngineResult
from karya.workflows import OnSchedule

__all__ = ["Scheduler"]

log = logging.getLogger("karya.scheduler")


class Scheduler:
    def __init__(
        self, engine: Engine, *, clock: Clock | None = None, interval_seconds: float = 30.0
    ) -> None:
        self.engine = engine
        self.clock = clock or engine.clock
        self.interval_seconds = interval_seconds
        self.started_at = self.clock.now()
        self._stop = asyncio.Event()

    def next_fire_times(self) -> dict[str, datetime]:
        """Next local fire time for each scheduled workflow (for dashboards and the CLI)."""
        profile = self.engine.profile
        now_local = profile.local(self.clock.now())
        result: dict[str, datetime] = {}
        for wf in self.engine.router.scheduled():
            assert isinstance(wf.trigger, OnSchedule)
            from croniter import croniter

            result[wf.name] = croniter(wf.trigger.cron, now_local).get_next(datetime)
        return result

    async def tick(self) -> list[EngineResult]:
        now = self.clock.now()
        profile = self.engine.profile
        db = self.engine.db
        results: list[EngineResult] = []
        for wf in self.engine.router.scheduled():
            assert isinstance(wf.trigger, OnSchedule)
            last = db.schedules.last_fired(wf.name) or self.started_at
            due = wf.trigger.fire_times(profile.local(last), profile.local(now))
            if not due:
                continue
            if len(due) > 1:
                log.info("%s: coalescing %d missed runs", wf.name, len(due) - 1)
                db.audit.record(
                    "scheduler",
                    "schedule.coalesced",
                    subject=f"workflow:{wf.name}",
                    missed=len(due) - 1,
                )
            db.schedules.set_last_fired(wf.name, now)
            db.audit.record(
                "scheduler",
                "schedule.fired",
                subject=f"workflow:{wf.name}",
                scheduled_for=due[-1].isoformat(),
            )
            results.append(await self.engine.run_scheduled(wf.name, due[-1]))
        await self.engine.outbound.flush_outbox()
        return results

    async def run_forever(self) -> None:
        log.info("scheduler started (interval %ss)", self.interval_seconds)
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)

    def stop(self) -> None:
        self._stop.set()
