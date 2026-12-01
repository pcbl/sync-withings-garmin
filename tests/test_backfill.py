import re
import time
from dataclasses import replace
from datetime import date, datetime, timezone

import httpx
import pytest

from withings_garmin_sync import app as app_module
from withings_garmin_sync import backfill as backfill_module
from withings_garmin_sync import sync as sync_module
from withings_garmin_sync.app import create_app
from withings_garmin_sync.backfill import GarminEntry, find_missing, parse_garmin_weigh_ins
from withings_garmin_sync.models import WeighIn

from .conftest import ADMIN_PASSWORD, group

DAY = 86400
T0 = 1_750_000_000  # 2025-06-15 15:06:40 UTC


def w(grpid: int, ts: float, kg: float = 80.5) -> WeighIn:
    return WeighIn(grpid=grpid, when=datetime.fromtimestamp(ts, tz=timezone.utc), weight_kg=kg)


# -- matching ---------------------------------------------------------------------
def test_same_timestamp_is_not_missing():
    assert find_missing([w(1, T0)], [GarminEntry(80.5, T0 + 30, None)]) == []


def test_manual_garmin_entry_same_day_same_weight_is_not_missing():
    # typed into Garmin hours later, so only day and weight agree
    assert find_missing([w(1, T0, 80.5)], [GarminEntry(80.5, T0 + 5 * 3600, date(2025, 6, 15))]) == []


def test_different_weight_same_day_is_missing():
    missing = find_missing([w(1, T0, 80.5)], [GarminEntry(79.0, T0 + 5 * 3600, date(2025, 6, 15))])
    assert [m.grpid for m in missing] == [1]


def test_missing_sorted_oldest_first_and_near_duplicates_collapsed():
    missing = find_missing([w(3, T0 + 2 * DAY), w(1, T0), w(2, T0 + 20, 80.6)], [])
    assert [m.grpid for m in missing] == [1, 3]


def test_parse_garmin_payload_deduplicates_nested_entries():
    metric = {"samplePk": 9, "weight": 80500.0, "timestampGMT": T0 * 1000, "calendarDate": "2025-06-15"}
    payload = {"dailyWeightSummaries": [{"latestWeight": metric, "allWeightMetrics": [metric]}], "totalAverage": {"weight": 80500}}
    assert parse_garmin_weigh_ins(payload) == [GarminEntry(80.5, float(T0), date(2025, 6, 15))]
    assert parse_garmin_weigh_ins({"dailyWeightSummaries": []}) == []
    assert parse_garmin_weigh_ins(None) == []


# -- end to end through the UI ---------------------------------------------------------
@pytest.fixture
async def rig(settings, state, fake_withings, fake_garmin, monkeypatch):
    monkeypatch.setattr(sync_module, "WEBHOOK_DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(app_module, "GARMIN_LOGIN_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(backfill_module, "UPLOAD_PAUSE_SECONDS", 0)
    state.set_withings_tokens({"userid": "42", "access_token": "access-1", "refresh_token": "refresh-1",
                               "expires_at": int(time.time()) + 9999})
    fake_garmin.has_tokens = True
    app = create_app(settings, state=state, uploader=fake_garmin,
                     transport=httpx.MockTransport(fake_withings.handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.test") as c:
            await c.post("/login", data={"password": ADMIN_PASSWORD})
            csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', (await c.get("/")).text).group(1)
            yield c, csrf, app


async def test_scan_then_confirm_uploads_only_missing(rig, state, fake_withings, fake_garmin):
    client, csrf, app = rig
    now = int(time.time())
    fake_withings.groups = [group(1, now - 400 * DAY, 82000), group(2, now - 20 * DAY, 81000),
                            group(3, now - 10 * DAY, 80500), group(4, now - 5 * DAY, 80000)]
    fake_garmin.existing = [(now - 10 * DAY + 20, 80.5)]  # weigh-in 3 is already there

    await client.post("/history/scan", data={"period": "all", "csrf": csrf})
    await app.state.backfill.wait()
    page = (await client.get("/")).text
    assert "Upload 3 to Garmin" in page and "Nothing has been changed yet" in page
    assert fake_garmin.uploads == []  # the scan writes nothing
    assert len(fake_garmin.list_calls) >= 3  # 400 days are read in windows

    await client.post("/history/upload", data={"csrf": csrf})
    await app.state.backfill.wait()
    assert [u.grpid for u in fake_garmin.uploads] == [1, 2, 4]
    assert all(state.is_processed(g) for g in (1, 2, 4))  # live sync will not re-upload them
    assert "3 weigh-ins were added to Garmin" in (await client.get("/")).text

    # Running it again finds nothing: the job is idempotent.
    await client.post("/history/scan", data={"period": "all", "csrf": csrf})
    await app.state.backfill.wait()
    assert "Garmin already has every Withings weigh-in" in (await client.get("/")).text
    assert len(fake_garmin.uploads) == 3


async def test_period_limits_the_scan(rig, fake_withings, fake_garmin):
    client, csrf, app = rig
    now = int(time.time())
    fake_withings.groups = [group(1, now - 400 * DAY), group(2, now - 5 * DAY)]
    await client.post("/history/scan", data={"period": "30", "csrf": csrf})
    await app.state.backfill.wait()
    assert [m.grpid for m in app.state.backfill.progress.missing] == [2]


async def test_garmin_failure_keeps_the_rest_for_a_retry(rig, fake_withings, fake_garmin):
    client, csrf, app = rig
    now = int(time.time())
    fake_withings.groups = [group(1, now - 3 * DAY), group(2, now - 2 * DAY)]
    await client.post("/history/scan", data={"period": "30", "csrf": csrf})
    await app.state.backfill.wait()
    fake_garmin.fail = True
    await client.post("/history/upload", data={"csrf": csrf})
    await app.state.backfill.wait()
    assert app.state.backfill.progress.phase == "failed" and fake_garmin.uploads == []
    assert "garmin down" in (await client.get("/")).text


async def test_upload_refused_without_scan_and_in_dry_run(rig, settings, state, fake_withings, fake_garmin):
    client, csrf, app = rig
    await client.post("/history/upload", data={"csrf": csrf})
    assert "nothing to upload" in (await client.get("/")).text
    app.state.backfill._s = replace(settings, dry_run=True)
    fake_withings.groups = [group(1, int(time.time()) - DAY)]
    await client.post("/history/scan", data={"period": "30", "csrf": csrf})
    await app.state.backfill.wait()
    await client.post("/history/upload", data={"csrf": csrf})
    await app.state.backfill.wait()
    assert app.state.backfill.progress.phase == "failed" and fake_garmin.uploads == []


async def test_history_requires_sign_in_and_csrf(rig, fake_garmin):
    client, csrf, app = rig
    assert (await client.post("/history/scan", data={"period": "all"})).status_code == 403
    client.cookies.clear()
    r = await client.post("/history/scan", data={"period": "all", "csrf": csrf})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert app.state.backfill.progress.phase == "idle"


async def test_progress_endpoint_drives_in_place_updates(rig, fake_withings):
    client, csrf, app = rig
    page = (await client.get("/")).text
    assert 'http-equiv="refresh"' not in page and "data-busy" not in page  # idle pages never reload
    assert (await client.get("/assets/app.js")).status_code == 200
    idle = (await client.get("/progress")).json()
    assert idle["busy"] is False
    fake_withings.groups = [group(1, int(time.time()) - DAY)]
    await client.post("/history/scan", data={"period": "30", "csrf": csrf})
    await app.state.backfill.wait()
    ready = (await client.get("/progress")).json()
    assert ready["sig"] != idle["sig"] and ready["live"]["history_uploaded"] == "0"
    client.cookies.clear()
    assert (await client.get("/progress")).status_code == 401
