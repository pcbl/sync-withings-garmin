"""The sync engine: fetch new Withings weigh-ins and push them to Garmin.

Every trigger (webhook, startup, periodic safety resync) runs the same
idempotent routine, so a lost webhook only delays a weigh-in, never drops it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .config import Settings
from .models import WeighIn, parse_group
from .state import State
from .withings import WithingsAuthRequired, WithingsClient

log = logging.getLogger(__name__)

WEBHOOK_DEBOUNCE_SECONDS = 5
SUBSCRIPTION_CHECK_SECONDS = 3600
RETRY_DELAYS_MINUTES = (5, 15, 60)
RECENT_KEPT = 10
_UNSET = object()


class Uploader(Protocol):
    def upload(self, weigh_in: WeighIn) -> None: ...


class Syncer:
    def __init__(self, settings: Settings, state: State, withings: WithingsClient, garmin: Uploader) -> None:
        self._s = settings
        self._state = state
        self._withings = withings
        self._garmin = garmin
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._last_subscription_check = 0.0
        self._height: Any = _UNSET
        self._consecutive_failures = 0
        self.status: dict[str, Any] = {"last_run": None, "last_success": None, "last_error": None, "uploaded": 0,
                                       "webhook_subscribed": None, "webhook_error": None}

    @property
    def lock(self) -> asyncio.Lock:
        """Held while talking to Garmin, so other jobs never upload in parallel."""
        return self._lock

    def trigger(self) -> None:
        """Ask the background loop to sync soon (called by the webhook)."""
        self._wake.set()

    def force_subscription_check(self) -> None:
        self._last_subscription_check = 0.0
        self.status["webhook_subscribed"] = None

    # -- background loop ---------------------------------------------------
    async def run_forever(self) -> None:
        delay = 0.0
        while True:
            daily = self.seconds_until_daily()
            timeout = delay if daily is None else min(delay, daily)
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=timeout)
                # Several triggers can arrive for one weigh-in.
                await asyncio.sleep(WEBHOOK_DEBOUNCE_SECONDS)
            except TimeoutError:
                if daily is not None and daily <= delay:
                    log.info("Scheduled sync")
                    await asyncio.sleep(1)  # step past the scheduled second
            self._wake.clear()
            ok = await self.sync_once()
            delay = self._next_delay(ok)

    def _zone(self):
        """The account's Withings timezone, else the system's local time."""
        name = self._state.get("timezone")
        if name:
            try:
                return ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return None

    def next_daily(self, now: datetime | None = None) -> datetime | None:
        if not self._s.daily_sync_times:
            return None
        zone = self._zone()
        now = now or (datetime.now(zone) if zone else datetime.now().astimezone())
        upcoming = []
        for hour, minute in self._s.daily_sync_times:
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            upcoming.append(target if target > now else target + timedelta(days=1))
        return min(upcoming)

    def seconds_until_daily(self) -> float | None:
        target = self.next_daily()
        return None if target is None else max(0.0, (target - datetime.now(target.tzinfo)).total_seconds())

    def _next_delay(self, ok: bool) -> float:
        if ok:
            self._consecutive_failures = 0
            return self._s.resync_interval_minutes * 60
        self._consecutive_failures += 1
        idx = self._consecutive_failures - 1
        if idx < len(RETRY_DELAYS_MINUTES):
            minutes = RETRY_DELAYS_MINUTES[idx]
            log.info("Will retry in %d minutes", minutes)
            return minutes * 60
        return self._s.resync_interval_minutes * 60

    # -- one sync ----------------------------------------------------------
    async def sync_once(self) -> bool:
        async with self._lock:
            self.status["last_run"] = int(time.time())
            if not self._withings.authorized:
                log.info("Withings is not connected yet: finish the setup in the web UI.")
                return True  # nothing to retry until the owner runs setup
            try:
                ok = await self._sync()
            except WithingsAuthRequired as exc:
                log.error("%s", exc)
                self.status["last_error"] = str(exc)
                return False
            except Exception as exc:  # noqa: BLE001 - the loop must survive anything
                log.error("Sync failed: %s: %s", type(exc).__name__, exc)
                log.debug("Sync failure details", exc_info=True)
                self.status["last_error"] = f"{type(exc).__name__}: {exc}"
                return False
            if ok:
                self.status["last_success"] = int(time.time())
                self.status["last_error"] = None
            return ok

    async def _ensure_subscription(self) -> None:
        if time.time() - self._last_subscription_check < SUBSCRIPTION_CHECK_SECONDS:
            return
        try:
            if self._s.webhooks:
                await self._withings.ensure_subscription()
                self.status["webhook_subscribed"] = True
            else:
                # Private mode: nothing may call in from the internet.
                if await self._withings.remove_subscriptions():
                    log.info("Webhooks are off: removed the Withings notification subscription")
                self.status["webhook_subscribed"] = False
            self._last_subscription_check = time.time()
        except WithingsAuthRequired:
            raise
        except Exception as exc:  # noqa: BLE001
            # Polling below still works without the webhook, so keep going.
            log.error("Could not verify the Withings webhook subscription: %s", exc)
            self.status["webhook_subscribed"] = False
            self.status["webhook_error"] = str(exc)

    async def _height_m(self) -> float | None:
        if self._s.height_cm:
            return self._s.height_cm / 100
        if self._height is _UNSET:
            try:
                self._height = await self._withings.get_height_m()
            except WithingsAuthRequired:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not read height from Withings (BMI will be omitted): %s", exc)
                return None
        return self._height

    async def _sync(self) -> bool:
        await self._ensure_subscription()

        since = self._state.last_update
        if since is None:
            since = int(time.time() - self._s.initial_backfill_days * 86400)
            self._state.set_last_update(since)

        groups, updatetime, tz_name = await self._withings.get_measure_groups(since)
        if tz_name and tz_name != self._state.get("timezone"):
            self._state.set("timezone", tz_name)
        pending = [g for g in groups if "grpid" in g and not self._state.is_processed(g["grpid"])]
        if not pending:
            self._state.set_last_update(updatetime)
            log.debug("No new weigh-ins")
            return True

        height = await self._height_m()
        failed = False
        for grp in sorted(pending, key=lambda g: g.get("date", 0)):
            log.debug("Withings group %s: %s", grp.get("grpid"), grp.get("measures"))
            weigh_in = parse_group(grp, tz_name, height)
            if weigh_in is None:
                continue  # no usable weight (or not attributed to the user yet)
            try:
                if self._s.dry_run:
                    # Dry run changes nothing: no upload, no bookkeeping, so the
                    # same weigh-ins are uploaded for real once DRY_RUN is off.
                    log.info("[dry run] would upload %s", weigh_in.summary())
                    continue
                await asyncio.to_thread(self._garmin.upload, weigh_in)
                log.info("Uploaded to Garmin Connect: %s", weigh_in.summary())
            except Exception as exc:  # noqa: BLE001
                log.error("Garmin upload failed: %s: %s", type(exc).__name__, exc)
                log.debug("Garmin failure details", exc_info=True)
                self.status["last_error"] = f"Garmin: {type(exc).__name__}: {exc}"
                failed = True
                break  # never hammer Garmin; the retry schedule picks this up
            self._state.mark_processed(weigh_in.grpid, grp.get("date", 0))
            recent = [weigh_in.summary(), *self._state.get("recent", [])][:RECENT_KEPT]
            self._state.set("recent", recent)
            self.status["uploaded"] += 1

        if not failed and not self._s.dry_run:
            self._state.set_last_update(updatetime)
        return not failed
