import time

import httpx
import pytest

from withings_garmin_sync.sync import Syncer
from withings_garmin_sync.withings import WithingsAuthRequired, WithingsClient

from .conftest import group


@pytest.fixture
async def rig(settings, state, fake_withings, fake_garmin):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_withings.handler)) as http:
        withings = WithingsClient(settings, state, http)
        await withings.exchange_code("good-code")
        yield Syncer(settings, state, withings, fake_garmin), withings


async def test_first_sync_subscribes_and_skips_history(rig, settings, state, fake_withings, fake_garmin):
    syncer, _ = rig
    fake_withings.groups = [group(1, int(time.time()) - 86400 * 30)]
    assert await syncer.sync_once()
    assert fake_withings.subscriptions == [settings.webhook_url]
    assert fake_garmin.uploads == []  # INITIAL_BACKFILL_DAYS=0: history is left alone
    assert state.last_update is not None


async def test_new_weigh_in_uploaded_exactly_once(rig, state, fake_withings, fake_garmin):
    syncer, _ = rig
    await syncer.sync_once()
    fake_withings.groups = [group(7, int(time.time()) + 1)]
    state.set_last_update(int(time.time()) - 10)
    assert await syncer.sync_once()
    state.set_last_update(int(time.time()) - 10)  # Withings returns it again
    assert await syncer.sync_once()
    assert [u.grpid for u in fake_garmin.uploads] == [7]


async def test_garmin_failure_is_retried_without_loss(rig, state, fake_withings, fake_garmin):
    syncer, _ = rig
    await syncer.sync_once()
    watermark = int(time.time()) - 10
    state.set_last_update(watermark)
    fake_withings.groups = [group(8, int(time.time())), group(9, int(time.time()) + 1)]
    fake_garmin.fail = True
    assert not await syncer.sync_once()
    assert state.last_update == watermark  # not advanced past the failed weigh-in
    assert syncer._next_delay(False) == 5 * 60
    fake_garmin.fail = False
    assert await syncer.sync_once()
    assert [u.grpid for u in fake_garmin.uploads] == [8, 9]


async def test_dry_run_uploads_nothing(settings, state, fake_withings, fake_garmin):
    from dataclasses import replace

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_withings.handler)) as http:
        withings = WithingsClient(settings, state, http)
        await withings.exchange_code("good-code")
        syncer = Syncer(replace(settings, dry_run=True), state, withings, fake_garmin)
        await syncer.sync_once()
        state.set_last_update(int(time.time()) - 10)
        fake_withings.groups = [group(10, int(time.time()))]
        assert await syncer.sync_once()
        assert fake_garmin.uploads == [] and not state.is_processed(10)


async def test_expired_access_token_refreshes_and_rotates(rig, state, fake_withings):
    _, withings = rig
    fake_withings.expire_access_once = True
    assert await withings.list_subscriptions() == []
    assert fake_withings.refresh_count == 1
    assert state.withings["refresh_token"] == "refresh-r1"  # rotated token persisted


async def test_token_refreshed_before_expiry(rig, state, fake_withings):
    _, withings = rig
    state.data["withings"]["expires_at"] = int(time.time()) + 10
    await withings.list_subscriptions()
    assert fake_withings.refresh_count == 1


async def test_rejected_refresh_token_requires_reauth(rig, state, fake_withings):
    syncer, withings = rig
    state.data["withings"].update(refresh_token="revoked", expires_at=0)
    with pytest.raises(WithingsAuthRequired):
        await withings.list_subscriptions()
    assert not await syncer.sync_once()


async def test_stale_subscription_revoked_on_secret_rotation(rig, settings, fake_withings):
    _, withings = rig
    old = settings.webhook_prefix + "old-secret"
    other_app_url = "https://example.test/something-else"
    fake_withings.subscriptions = [old, other_app_url]
    assert await withings.ensure_subscription()
    assert fake_withings.subscriptions == [other_app_url, settings.webhook_url]
    assert not await withings.ensure_subscription()


async def test_no_secrets_in_state_file_permissions(rig, settings):
    assert settings.state_file.stat().st_mode & 0o777 == 0o600
