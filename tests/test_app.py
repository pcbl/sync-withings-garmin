import asyncio
import re
import time
from dataclasses import replace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from withings_garmin_sync import app as app_module
from withings_garmin_sync import sync as sync_module
from withings_garmin_sync.app import create_app

from .conftest import ADMIN_PASSWORD, SECRET, group


@pytest.fixture
async def client(settings, state, fake_withings, fake_garmin, monkeypatch):
    monkeypatch.setattr(sync_module, "WEBHOOK_DEBOUNCE_SECONDS", 0)
    monkeypatch.setattr(app_module, "GARMIN_LOGIN_COOLDOWN_SECONDS", 0)
    # Withings keys are entered through the UI in these tests, not via .env.
    settings = replace(settings, withings_client_id="", withings_client_secret="")
    app = create_app(settings, state=state, uploader=fake_garmin,
                     transport=httpx.MockTransport(fake_withings.handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.test") as c:
            yield c


async def _wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def _sign_in(client) -> str:
    r = await client.post("/login", data={"password": ADMIN_PASSWORD})
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    return await _csrf(client)


async def _csrf(client) -> str:
    page = await client.get("/")
    assert page.status_code == 200
    return re.search(r'name="csrf" value="([0-9a-f]+)"', page.text).group(1)


# -- public surface -------------------------------------------------------------
async def test_health_is_public_and_reveals_nothing(client):
    r = await client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_everything_else_requires_sign_in(client, fake_garmin):
    r = await client.get("/")
    assert r.status_code == 303 and r.headers["location"] == "/login"
    for path in ("/sync", "/withings/app", "/withings/connect", "/withings/disconnect",
                 "/garmin/login", "/garmin/mfa", "/garmin/disconnect", "/logout"):
        r = await client.post(path, data={"email": "a@b.c", "password": "garmin-pass"})
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    assert fake_garmin.login_attempts == 0


async def test_security_headers_present(client):
    r = await client.get("/login")
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert (await client.get("/assets/app.css")).status_code == 200


# -- admin session ----------------------------------------------------------------
async def test_wrong_password_rejected_and_throttled(client):
    for _ in range(5):
        r = await client.post("/login", data={"password": "nope"})
        assert r.status_code == 401 and "set-cookie" not in r.headers
    r = await client.post("/login", data={"password": ADMIN_PASSWORD})
    assert r.status_code == 429  # locked out even with the right password


async def test_forged_or_expired_session_rejected(client):
    client.cookies.set("wgsync_session", f"{int(time.time()) + 999}.abc.{'0' * 64}")
    assert (await client.get("/")).status_code == 303


async def test_csrf_token_required(client, fake_garmin):
    await _sign_in(client)
    r = await client.post("/garmin/login", data={"email": "a@b.c", "password": "garmin-pass"})
    assert r.status_code == 403
    r = await client.post("/garmin/login", data={"email": "a@b.c", "password": "garmin-pass", "csrf": "0" * 64})
    assert r.status_code == 403 and fake_garmin.login_attempts == 0


async def test_logout_invalidates_session(client):
    csrf = await _sign_in(client)
    old_cookie = client.cookies.get("wgsync_session")
    assert (await client.post("/logout", data={"csrf": csrf})).status_code == 303
    client.cookies.set("wgsync_session", old_cookie)
    assert (await client.get("/")).status_code == 303


# -- Garmin login ------------------------------------------------------------------
async def test_garmin_login_without_mfa(client, fake_garmin):
    csrf = await _sign_in(client)
    r = await client.post("/garmin/login", data={"email": "a@b.c", "password": "wrong", "csrf": csrf})
    assert r.status_code == 303
    page = await client.get("/")
    assert "Garmin rejected the login" in page.text and "wrong" not in page.text
    await client.post("/garmin/login", data={"email": "a@b.c", "password": "garmin-pass", "csrf": csrf})
    page = await client.get("/")
    assert fake_garmin.has_tokens and "Test Runner" in page.text and "garmin-pass" not in page.text


async def test_garmin_login_with_verification_code(client, fake_garmin):
    fake_garmin.require_mfa = True
    csrf = await _sign_in(client)
    await client.post("/garmin/login", data={"email": "a@b.c", "password": "garmin-pass", "csrf": csrf})
    page = await client.get("/")
    assert 'action="/garmin/mfa"' in page.text and not fake_garmin.has_tokens
    await client.post("/garmin/mfa", data={"code": "123 456", "csrf": csrf})
    assert fake_garmin.has_tokens
    await client.post("/garmin/disconnect", data={"csrf": csrf})
    assert not fake_garmin.has_tokens


# -- Withings + end to end ------------------------------------------------------------
async def test_callback_rejects_unknown_state(client, state):
    r = await client.get("/withings/callback", params={"code": "good-code", "state": "forged"})
    assert r.status_code == 303 and state.withings is None


async def test_webhook_secret_and_head_probe(client):
    assert (await client.post("/withings/webhook/nope", content="userid=42&appli=1")).status_code == 404
    assert (await client.head(f"/withings/webhook/{SECRET}")).status_code == 200
    assert (await client.head("/withings/callback")).status_code == 200


async def test_full_setup_in_browser_then_webhook_uploads(client, settings, state, fake_withings, fake_garmin):
    csrf = await _sign_in(client)
    page = await client.get("/")
    assert "https://example.test/withings/callback" in page.text  # callback URL to register

    # Step 1: connect is refused until the app keys are saved
    r = await client.post("/withings/connect", data={"csrf": csrf})
    assert r.headers["location"] == "/"
    r = await client.post("/withings/app", data={"client_id": "cid-12345678", "client_secret": "csecret-12345678", "csrf": csrf})
    assert state.get("withings_app")["client_id"] == "cid-12345678"
    assert "csecret-12345678" not in (await client.get("/")).text  # the secret is never echoed

    # Step 2: OAuth round trip
    r = await client.post("/withings/connect", data={"csrf": csrf})
    location = urlparse(r.headers["location"])
    query = {k: v[0] for k, v in parse_qs(location.query).items()}
    assert location.netloc == "account.withings.com" and query["client_id"] == "cid-12345678"
    assert query["redirect_uri"] == "https://example.test/withings/callback"
    assert "csecret" not in r.headers["location"]
    r = await client.get("/withings/callback", params={"code": "good-code", "state": query["state"]})
    assert r.status_code == 303 and state.withings["userid"] == "42"
    assert await _wait_for(lambda: fake_withings.subscriptions == [settings.webhook_url])
    r = await client.get("/withings/callback", params={"code": "good-code", "state": query["state"]})
    assert "unknown or expired" in (await client.get("/")).text  # state is single use

    # Step 3: Garmin
    await client.post("/garmin/login", data={"email": "a@b.c", "password": "garmin-pass", "csrf": csrf})

    # Weigh-in arrives
    await _wait_for(lambda: state.last_update is not None)
    fake_withings.groups = [group(100, int(time.time()) + 2)]
    r = await client.post(f"/withings/webhook/{SECRET}", content="userid=42&appli=1&startdate=1&enddate=2")
    assert r.status_code == 200
    assert await _wait_for(lambda: len(fake_garmin.uploads) == 1)

    page = await client.get("/")
    assert "80.50 kg" in page.text and "Registered" in page.text
    for secret in ("access-1", "refresh-1", SECRET, ADMIN_PASSWORD):
        assert secret not in page.text

    # Disconnect removes tokens and the subscription
    await client.post("/withings/disconnect", data={"csrf": csrf})
    assert state.withings is None and fake_withings.subscriptions == []


async def test_webhook_for_other_user_is_ignored(client, state, fake_withings):
    state.set_withings_tokens({"userid": "42", "access_token": "access-1", "refresh_token": "refresh-1",
                               "expires_at": int(time.time()) + 9999})
    await asyncio.sleep(0.1)
    calls_before = len(fake_withings.calls)
    r = await client.post(f"/withings/webhook/{SECRET}", content="userid=666&appli=1")
    assert r.status_code == 200
    await asyncio.sleep(0.2)
    assert len(fake_withings.calls) == calls_before


async def test_webhook_secret_is_generated_when_not_configured(settings, state):
    app = create_app(replace(settings, webhook_secret=""), state=state, run_background=False)
    generated = state.get("webhook_secret")
    assert generated and len(generated) >= 32
    create_app(replace(settings, webhook_secret=""), state=state, run_background=False)
    assert state.get("webhook_secret") == generated  # stable across restarts
    assert app is not None


async def test_private_install_finishes_by_pasting_the_address(client, settings, state, fake_withings):
    csrf = await _sign_in(client)
    await client.post("/withings/app", data={"client_id": "cid-12345678", "client_secret": "csecret-12345678", "csrf": csrf})
    r = await client.post("/withings/connect", data={"csrf": csrf})
    oauth_state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]

    await client.post("/withings/paste", data={"csrf": csrf, "url": "https://example.test/withings/callback"})
    assert "no authorization code" in (await client.get("/")).text and state.withings is None
    await client.post("/withings/paste", data={"csrf": csrf, "url": "https://x/withings/callback?code=good-code&state=forged"})
    assert state.withings is None

    pasted = f"  https://example.test/withings/callback?code=good-code&state={oauth_state}  "
    assert (await client.post("/withings/paste", data={"url": pasted})).status_code == 403  # CSRF enforced
    await client.post("/withings/paste", data={"csrf": csrf, "url": pasted})
    assert state.withings["userid"] == "42"
    assert "Withings connected" in (await client.get("/")).text


async def test_plain_http_on_the_home_network_keeps_the_session(settings, state, fake_withings, fake_garmin):
    app = create_app(settings, state=state, uploader=fake_garmin, run_background=False,
                     transport=httpx.MockTransport(fake_withings.handler))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://192.168.1.10:8099") as c:
            r = await c.post("/login", data={"password": ADMIN_PASSWORD})
            cookie = r.headers["set-cookie"].lower()
            assert "httponly" in cookie and "secure" not in cookie  # a Secure cookie would be dropped over HTTP
            assert (await c.get("/")).status_code == 200
