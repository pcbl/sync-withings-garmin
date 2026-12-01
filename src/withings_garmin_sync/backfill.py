"""History sync: upload every Withings weigh-in that Garmin does not have yet.

Two steps on purpose. A scan compares both sides and reports what is missing;
nothing is written until the owner confirms the upload. Garmin is the source of
truth for "already there", so the job can be stopped and repeated safely.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .config import Settings
from .models import WeighIn, parse_group
from .state import State
from .sync import Syncer
from .withings import WithingsClient

log = logging.getLogger(__name__)

SAME_MEASUREMENT_SECONDS = 120   # same weigh-in if the timestamps are this close
SAME_DAY_WEIGHT_TOLERANCE_KG = 0.06  # or same day and (rounded) the same weight
GARMIN_WINDOW_DAYS = 180
UPLOAD_PAUSE_SECONDS = 1.0       # be gentle with Garmin
BUSY_PHASES = {"scanning", "uploading"}


@dataclass(frozen=True)
class GarminEntry:
    weight_kg: float
    timestamp: float | None  # UTC epoch seconds
    day: date | None         # calendar day as Garmin shows it


def parse_garmin_weigh_ins(payload: Any) -> list[GarminEntry]:
    """Collect weigh-ins from a Garmin weight-range response, wherever they are nested."""
    found: dict[tuple, GarminEntry] = {}

    def visit(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item)
            return
        if not isinstance(node, dict):
            return
        weight = node.get("weight")
        stamp = node.get("timestampGMT") or node.get("date")
        day_text = node.get("calendarDate")
        if isinstance(weight, (int, float)) and weight > 0 and (stamp or day_text):
            kg = weight / 1000 if weight > 1000 else float(weight)  # Garmin reports grams
            ts = float(stamp) / 1000 if isinstance(stamp, (int, float)) and stamp > 1e11 else (
                float(stamp) if isinstance(stamp, (int, float)) else None)
            day = None
            if isinstance(day_text, str):
                try:
                    day = date.fromisoformat(day_text[:10])
                except ValueError:
                    day = None
            entry = GarminEntry(round(kg, 3), ts, day)
            found[(node.get("samplePk"), entry.timestamp, entry.day, entry.weight_kg)] = entry
        for value in node.values():
            visit(value)

    visit(payload)
    return list(found.values())


def find_missing(weigh_ins: list[WeighIn], garmin: list[GarminEntry]) -> list[WeighIn]:
    """Return the Withings weigh-ins that have no counterpart on Garmin, oldest first."""
    stamps = sorted(e.timestamp for e in garmin if e.timestamp is not None)
    by_day: dict[date, list[float]] = {}
    for e in garmin:
        day = e.day or (datetime.fromtimestamp(e.timestamp, tz=timezone.utc).date() if e.timestamp else None)
        if day:
            by_day.setdefault(day, []).append(e.weight_kg)

    import bisect

    missing: list[WeighIn] = []
    for w in sorted(weigh_ins, key=lambda x: x.when):
        ts = w.when.timestamp()
        i = bisect.bisect_left(stamps, ts - SAME_MEASUREMENT_SECONDS)
        if i < len(stamps) and stamps[i] <= ts + SAME_MEASUREMENT_SECONDS:
            continue
        days = {w.when.date(), w.when.astimezone(timezone.utc).date()}
        if any(abs(kg - w.weight_kg) <= SAME_DAY_WEIGHT_TOLERANCE_KG for d in days for kg in by_day.get(d, [])):
            continue
        missing.append(w)
        # Two Withings readings within the tolerance window count as one.
        bisect.insort(stamps, ts)
    return missing


@dataclass
class Progress:
    phase: str = "idle"  # idle | scanning | ready | uploading | done | stopped | failed
    period: str = ""
    withings_total: int = 0
    garmin_total: int = 0
    missing: list[WeighIn] = field(default_factory=list)
    to_upload: int = 0
    uploaded: int = 0
    error: str | None = None
    first: str | None = None
    last: str | None = None


class Backfill:
    def __init__(self, settings: Settings, state: State, withings: WithingsClient, garmin: Any, syncer: Syncer) -> None:
        self._s = settings
        self._state = state
        self._withings = withings
        self._garmin = garmin
        self._syncer = syncer
        self._task: asyncio.Task | None = None
        self._stop = False
        self.progress = Progress()

    @property
    def busy(self) -> bool:
        return self.progress.phase in BUSY_PHASES

    # -- commands ------------------------------------------------------------
    def start_scan(self, days: int | None) -> bool:
        if self.busy:
            return False
        label = f"last {days} days" if days else "all time"
        self.progress = Progress(phase="scanning", period=label)
        self._task = asyncio.create_task(self._guard(self._scan(days)))
        return True

    def start_upload(self) -> bool:
        if self.progress.phase != "ready" or not self.progress.missing:
            return False
        self._stop = False
        self.progress.phase = "uploading"
        self.progress.to_upload = len(self.progress.missing)
        self._task = asyncio.create_task(self._guard(self._upload()))
        return True

    def stop(self) -> None:
        self._stop = True

    def reset(self) -> None:
        if not self.busy:
            self.progress = Progress()

    async def wait(self) -> None:
        if self._task:
            await self._task

    async def _guard(self, job) -> None:
        try:
            await job
        except Exception as exc:  # noqa: BLE001 - surface every failure in the UI
            log.error("History sync failed: %s: %s", type(exc).__name__, exc)
            log.debug("History sync failure details", exc_info=True)
            self.progress.phase = "failed"
            self.progress.error = f"{type(exc).__name__}: {str(exc).splitlines()[0][:200] if str(exc) else ''}"

    # -- scan ------------------------------------------------------------------
    async def _scan(self, days: int | None) -> None:
        now = int(time.time())
        start = now - days * 86400 if days else 0
        groups, tz_name = await self._withings.get_measure_groups_between(start, now)
        height = self._s.height_cm / 100 if self._s.height_cm else await self._withings.get_height_m()
        weigh_ins = [w for w in (parse_group(g, tz_name, height) for g in groups) if w is not None]
        self.progress.withings_total = len(weigh_ins)
        if not weigh_ins:
            self.progress.phase = "ready"
            return

        first_day = min(w.when for w in weigh_ins).date() - timedelta(days=1)
        last_day = max(w.when for w in weigh_ins).date() + timedelta(days=1)
        entries: list[GarminEntry] = []
        cursor = first_day
        while cursor <= last_day:
            window_end = min(cursor + timedelta(days=GARMIN_WINDOW_DAYS - 1), last_day)
            payload = await asyncio.to_thread(self._garmin.list_weigh_ins, cursor.isoformat(), window_end.isoformat())
            window = parse_garmin_weigh_ins(payload)
            log.info("Garmin weigh-ins %s to %s: %d", cursor, window_end, len(window))
            entries.extend(window)
            cursor = window_end + timedelta(days=1)
        self.progress.garmin_total = len(entries)

        missing = find_missing(weigh_ins, entries)
        self.progress.missing = missing
        if missing:
            self.progress.first = f"{missing[0].when:%Y-%m-%d}"
            self.progress.last = f"{missing[-1].when:%Y-%m-%d}"
        self.progress.phase = "ready"
        log.info("History scan (%s): %d on Withings, %d on Garmin, %d missing",
                 self.progress.period, len(weigh_ins), len(entries), len(missing))

    # -- upload ------------------------------------------------------------------
    async def _upload(self) -> None:
        if self._s.dry_run:
            raise RuntimeError("DRY_RUN is on, so nothing can be uploaded. Turn it off in .env and restart.")
        p = self.progress
        while p.missing:
            if self._stop:
                p.phase = "stopped"
                log.info("History sync stopped after %d uploads", p.uploaded)
                return
            weigh_in = p.missing[0]
            async with self._syncer.lock:  # never upload in parallel with the live sync
                await asyncio.to_thread(self._garmin.upload, weigh_in)
                self._state.mark_processed(weigh_in.grpid, int(weigh_in.when.timestamp()))
            p.missing.pop(0)
            p.uploaded += 1
            if p.missing:
                await asyncio.sleep(UPLOAD_PAUSE_SECONDS)
        p.phase = "done"
        log.info("History sync finished: %d weigh-ins uploaded", p.uploaded)
