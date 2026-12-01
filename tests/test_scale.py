import re
import time
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from withings_garmin_sync import scale as scale_module
from withings_garmin_sync.app import create_app
from withings_garmin_sync.scale import ScaleWatcher
from withings_garmin_sync.sync import Syncer
from withings_garmin_sync.withings import WithingsClient

from .conftest import ADMIN_PASSWORD

ROUTER = ("192.168.1.1", "aa:aa:aa:00:00:01")
SCALE = ("192.168.1.50", "00:24:e4:12:34:56")
PHONE = ("192.168.1.60", "bb:bb:bb:00:00:02")


class FakeNet:
    def __init__(self) -> None:
        self.online = dict([ROUTER])
        self.stale: dict[str, str] = {}
        self.poked: list[str] = []

    def poke(self, addresses):
        self.poked.extend(addresses)

    async def neighbours(self, address=None, *, confirmed_only=True):
        found = {ip: mac for ip, mac in self.online.items() if address in (None, ip)}
        if not confirmed_only:  # the kernel also remembers devices it has not re-verified yet
            found.update({ip: mac for ip, mac in self.stale.items() if address in (None, ip)})
        return found

    async def subnet_hosts(self):
        return [f"192.168.1.{i}" for i in range(1, 255)]

    def listen_arp(self, on_frame):
        self.on_frame = on_frame
        return True

    def stop_listening(self):
        self.on_frame = None


class FakeSyncer:
    def __init__(self) -> None:
        self.status = {"uploaded": 0}
        self.triggers = 0

    def trigger(self):
        self.triggers += 1


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(scale_module, "ARP_SETTLE_SECONDS", 0)
    monkeypatch.setattr(scale_module, "PROBE_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(scale_module, "SYNC_AFTER_SEEN_SECONDS", (0.01, 0.02, 0.03))


async def test_appearing_scale_triggers_sync_once_per_visit(state):
    net, syncer = FakeNet(), FakeSyncer()
    watcher = ScaleWatcher(state, syncer, net)
    state.set("scale", {"ip": SCALE[0], "mac": SCALE[1]})

    assert not await watcher.probe_once() and syncer.triggers == 0
    net.online[SCALE[0]] = SCALE[1]
    assert await watcher.probe_once()
    assert await watcher.probe_once()  # still awake: same visit, no second burst
    await watcher._burst
    assert syncer.triggers == 3 and state.get("scale_last_seen")  # asked again until the weigh-in shows up
    assert net.poked.count(SCALE[0]) == 3 and ROUTER[0] not in net.poked  # only the scale is probed


async def test_burst_stops_once_weigh_in_uploaded(state):
    net, syncer = FakeNet(), FakeSyncer()
    watcher = ScaleWatcher(state, syncer, net)
    state.set("scale", {"ip": SCALE[0], "mac": SCALE[1]})
    net.online[SCALE[0]] = SCALE[1]
    orig = syncer.trigger
    syncer.trigger = lambda: (orig(), syncer.status.__setitem__("uploaded", 1))
    await watcher.probe_once()
    await watcher._burst
    assert syncer.triggers == 1


async def test_other_device_on_the_scales_address_is_ignored(state):
    net, syncer = FakeNet(), FakeSyncer()
    watcher = ScaleWatcher(state, syncer, net)
    state.set("scale", {"ip": SCALE[0], "mac": SCALE[1]})
    net.online[SCALE[0]] = PHONE[1]
    assert not await watcher.probe_once() and syncer.triggers == 0


async def test_no_retrigger_until_scale_was_absent_long_enough(state, monkeypatch):
    net, syncer = FakeNet(), FakeSyncer()
    watcher = ScaleWatcher(state, syncer, net)
    state.set("scale", {"ip": SCALE[0], "mac": SCALE[1]})
    net.online[SCALE[0]] = SCALE[1]
    await watcher.probe_once(); await watcher._burst
    del net.online[SCALE[0]]; await watcher.probe_once()
    net.online[SCALE[0]] = SCALE[1]; await watcher.probe_once()
    assert syncer.triggers == 3  # flapping within two minutes is one weigh-in
    watcher._last_present = time.time() - 500
    await watcher.probe_once(); await watcher._burst
    assert syncer.triggers == 6


async def test_discovery_lists_only_devices_that_joined(state, monkeypatch):
    monkeypatch.setattr(scale_module, "DISCOVERY_SECONDS", 0.3)
    net, syncer = FakeNet(), FakeSyncer()
    watcher = ScaleWatcher(state, syncer, net)
    net.online[PHONE[0]] = PHONE[1]  # already awake before the search: not a candidate
    calls = {"n": 0}
    real = net.neighbours

    net.stale["192.168.1.70"] = "cc:cc:cc:00:00:03"  # known but idle device

    async def neighbours(address=None, *, confirmed_only=True):
        calls["n"] += 1
        if calls["n"] == 5:
            net.online[SCALE[0]] = SCALE[1]  # the user steps on the scale
            net.online["192.168.1.70"] = net.stale["192.168.1.70"]  # idle device wakes: not new
        return await real(address, confirmed_only=confirmed_only)

    net.neighbours = neighbours
    assert watcher.start_discovery() and not watcher.start_discovery()
    await watcher.wait_discovery()
    assert watcher.discovery.phase == "done"
    assert watcher.discovery.candidates == [{"ip": SCALE[0], "mac": SCALE[1], "withings": True}]
    assert not watcher.choose("192.168.1.99") and watcher.choose(SCALE[0])
    assert state.get("scale") == {"ip": SCALE[0], "mac": SCALE[1]}
    await watcher.probe_once()
    assert syncer.triggers == 0  # selecting it during the same visit does not fire
    watcher.forget()
    assert state.get("scale") is None


async def test_scale_card_in_ui(settings, state, fake_withings, fake_garmin, monkeypatch):
    monkeypatch.setattr(scale_module, "DISCOVERY_SECONDS", 0.2)
    net = FakeNet()
    app = create_app(settings, state=state, uploader=fake_garmin, net=net, run_background=False,
                     transport=httpx.MockTransport(fake_withings.handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.test") as c:
            assert (await c.post("/scale/find")).headers["location"] == "/login"
            await c.post("/login", data={"password": ADMIN_PASSWORD})
            page = (await c.get("/")).text
            csrf = re.search(r'name="csrf" value="([0-9a-f]+)"', page).group(1)
            assert "Find my scale" in page
            net.online[SCALE[0]] = SCALE[1]
            await c.post("/scale/find", data={"csrf": csrf})
            assert "Step on the scale now" in (await c.get("/")).text
            net.online.pop(SCALE[0])
            await app.state.scale.wait_discovery()
            assert "No new device appeared" in (await c.get("/")).text
            app.state.scale.discovery.candidates = [{"ip": SCALE[0], "mac": SCALE[1], "withings": True}]
            await c.post("/scale/choose", data={"csrf": csrf, "ip": SCALE[0]})
            page = (await c.get("/")).text
            assert "Scale is awake" in page and SCALE[0] in page  # just selected: still awake


# -- private mode and the daily schedule --------------------------------------------------
async def test_webhooks_off_removes_subscription_and_never_subscribes(settings, state, fake_withings, fake_garmin):
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake_withings.handler)) as http:
        private = replace(settings, webhooks=False)
        withings = WithingsClient(private, state, http)
        await withings.exchange_code("good-code")
        fake_withings.subscriptions = [settings.webhook_url, "https://other.example/hook"]
        syncer = Syncer(private, state, withings, fake_garmin)
        assert await syncer.sync_once()
        assert fake_withings.subscriptions == ["https://other.example/hook"]
        assert syncer.status["webhook_subscribed"] is False


async def test_scheduled_syncs_use_the_withings_timezone(settings, state, fake_garmin):
    syncer = Syncer(replace(settings, daily_sync_times=((12, 0), (21, 0))), state, None, fake_garmin)
    state.set("timezone", "Europe/Berlin")
    berlin = ZoneInfo("Europe/Berlin")
    morning = syncer.next_daily(datetime(2026, 12, 1, 9, 30, tzinfo=berlin))
    assert (morning.hour, morning.day, morning.utcoffset().total_seconds()) == (12, 1, 3600)
    afternoon = syncer.next_daily(datetime(2026, 12, 1, 12, 0, 1, tzinfo=berlin))
    assert (afternoon.hour, afternoon.day) == (21, 1)
    night = syncer.next_daily(datetime(2026, 12, 1, 23, 0, tzinfo=berlin))
    assert (night.hour, night.day) == (12, 2)
    assert 0 < syncer.seconds_until_daily() <= 86400
    assert Syncer(replace(settings, daily_sync_times=()), state, None, fake_garmin).seconds_until_daily() is None


def test_local_install_config(monkeypatch, tmp_path):
    from withings_garmin_sync.config import ConfigError, Settings

    for key in ("WITHINGS_CALLBACK_URL", "DAILY_SYNC_TIMES", "DAILY_SYNC_TIME", "WEBHOOK_SECRET", "HEIGHT_CM"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("ADMIN_PASSWORD", "long-enough-password")
    monkeypatch.setenv("PUBLIC_URL", "http://192.168.1.10:8099")
    monkeypatch.setenv("WEBHOOKS", "true")
    with pytest.raises(ConfigError, match="WEBHOOKS=false"):
        Settings.from_env(require_admin=True)  # webhooks cannot work over a local HTTP address
    monkeypatch.setenv("WEBHOOKS", "false")
    local = Settings.from_env(require_admin=True)
    assert local.oauth_redirect_uri == "http://192.168.1.10:8099/withings/callback"
    assert local.daily_sync_times == ((8, 0), (10, 0), (16, 0), (22, 0))
    monkeypatch.setenv("WITHINGS_CALLBACK_URL", "https://registered.example/withings/callback")
    monkeypatch.setenv("DAILY_SYNC_TIMES", "07:30, 13:00,22:15")
    custom = Settings.from_env(require_admin=True)
    assert custom.oauth_redirect_uri == "https://registered.example/withings/callback"
    assert custom.daily_sync_times == ((7, 30), (13, 0), (22, 15))
    monkeypatch.setenv("DAILY_SYNC_TIMES", "25:00")
    with pytest.raises(ConfigError):
        Settings.from_env(require_admin=True)


async def test_scale_known_only_by_mac_is_detected_passively(state):
    from withings_garmin_sync.scale import normalize_mac

    assert normalize_mac("A4-7E-FA-12-34-56") == normalize_mac("a47efa123456") == "a4:7e:fa:12:34:56"
    assert normalize_mac("not a mac") is None and normalize_mac("a4:7e:fa") is None

    net, syncer = FakeNet(), FakeSyncer()
    watcher = ScaleWatcher(state, syncer, net)
    assert not watcher.set_mac("garbage") and watcher.set_mac("A4:7E:FA:12:34:56")
    assert state.get("scale") == {"mac": "a4:7e:fa:12:34:56", "ip": ""}
    assert not await watcher.probe_once() and net.poked == []  # no address: nothing to probe

    watcher.on_arp("bb:bb:bb:00:00:02", "192.168.1.60")  # someone else
    assert syncer.triggers == 0 and not watcher.present
    watcher.on_arp("a4:7e:fa:12:34:56", "0.0.0.0")       # address probe while joining
    watcher.on_arp("a4:7e:fa:12:34:56", "192.168.1.77")  # then its real address
    watcher.on_arp("a4:7e:fa:12:34:56", "192.168.1.77")
    await watcher._burst
    assert syncer.triggers == 3 and watcher.present      # one weigh-in, one burst
    assert state.get("scale") == {"mac": "a4:7e:fa:12:34:56", "ip": "192.168.1.77"}  # address learned
    assert state.get("scale_last_seen")

    watcher._last_present = time.time() - 500             # next morning
    watcher.on_arp("a4:7e:fa:12:34:56", "192.168.1.91")  # router gave it a new address
    await watcher._burst
    assert syncer.triggers == 6 and state.get("scale")["ip"] == "192.168.1.91"
