"""HTTP surface: admin web UI, Withings OAuth callback and webhook, health check."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from jinja2 import Environment, FileSystemLoader

from .backfill import Backfill
from .config import Settings, resolve_secrets
from .garmin import GarminUploader
from .scale import Net, ScaleWatcher
from .security import SESSION_COOKIE, LoginThrottle, Sessions, password_matches
from .state import State
from .sync import Syncer
from .withings import WithingsClient

log = logging.getLogger(__name__)

OAUTH_STATE_TTL_SECONDS = 600
MAX_FORM_BYTES = 8192
GARMIN_LOGIN_COOLDOWN_SECONDS = 20
HISTORY_PERIODS = {"30": 30, "90": 90, "365": 365, "all": 0}
_HERE = Path(__file__).parent
_APP_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{8,200}$")
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; img-src 'self'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self' https://account.withings.com"
    ),
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _when(ts: int | None) -> str | None:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else None


def _garmin_error(exc: Exception) -> str:
    name = type(exc).__name__
    if "TooManyRequests" in name:
        return "Garmin is rate limiting logins for this account. Wait a few hours before trying again."
    if "Authentication" in name or "LoginRequired" in name:
        detail = str(exc).splitlines()[0][:200] if str(exc) else ""
        return f"Garmin rejected the login. Check email, password and code. {detail}".strip()
    return f"Could not complete the Garmin login ({name}). Try again later."


def create_app(
    settings: Settings,
    *,
    state: State | None = None,
    uploader: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
    run_background: bool = True,
    net: Net | None = None,
) -> FastAPI:
    state = state or State(settings.state_file)
    settings = resolve_secrets(settings, state)
    if not state.get("session_key"):
        state.set("session_key", secrets.token_hex(32))
    sessions = Sessions(bytes.fromhex(state.get("session_key")))
    throttle = LoginThrottle()
    garmin = uploader or GarminUploader(settings)
    templates = Environment(loader=FileSystemLoader(_HERE / "templates"), autoescape=True)
    oauth_states: dict[str, float] = {}
    ui: dict[str, Any] = {"flash": None, "garmin_last_attempt": 0.0}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(timeout=30, transport=transport) as http:
            withings = WithingsClient(settings, state, http)
            syncer = Syncer(settings, state, withings, garmin)
            app.state.withings = withings
            app.state.syncer = syncer
            app.state.backfill = Backfill(settings, state, withings, garmin, syncer)
            watcher = None
            if settings.scale_detection and (net is not None or Net.available()):
                watcher = ScaleWatcher(state, syncer, net)
            app.state.scale = watcher
            tasks = []
            if run_background:
                tasks.append(asyncio.create_task(syncer.run_forever()))
                if watcher:
                    tasks.append(asyncio.create_task(watcher.run_forever()))
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    app = FastAPI(title="withings-garmin-sync", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in _SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    # -- helpers -------------------------------------------------------------
    def render(name: str, status_code: int = 200, **context: Any) -> HTMLResponse:
        return HTMLResponse(templates.get_template(name).render(**context), status_code=status_code)

    def go(path: str = "/") -> RedirectResponse:
        return RedirectResponse(path, status_code=303)

    def flash(kind: str, text: str) -> None:
        ui["flash"] = {"kind": kind, "text": text}

    async def read_form(request: Request) -> dict[str, str]:
        raw = await request.body()
        if len(raw) > MAX_FORM_BYTES:
            return {}
        return {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True).items()}

    async def admin_form(request: Request) -> dict[str, str] | Response:
        """Authenticate and CSRF-check a state-changing request; return its form."""
        cookie = request.cookies.get(SESSION_COOKIE)
        if not sessions.valid(cookie):
            return go("/login")
        form = await read_form(request)
        if not sessions.csrf_ok(cookie, form.get("csrf")):
            return PlainTextResponse("Invalid or missing CSRF token. Reload the page and try again.", status_code=403)
        return form

    # -- public endpoints ------------------------------------------------------
    @app.api_route("/healthz", methods=["GET", "HEAD"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/assets/app.css")
    async def stylesheet() -> FileResponse:
        return FileResponse(_HERE / "static" / "app.css", media_type="text/css", headers={"Cache-Control": "max-age=300"})

    @app.get("/assets/app.js")
    async def script() -> FileResponse:
        return FileResponse(_HERE / "static" / "app.js", media_type="text/javascript", headers={"Cache-Control": "max-age=300"})

    def progress_state() -> tuple[bool, str, dict[str, str]]:
        """(busy, signature, live values). The page reloads only when the signature changes."""
        backfill: Backfill = app.state.backfill
        watcher: ScaleWatcher | None = app.state.scale
        history_progress = backfill.progress
        searching = bool(watcher and watcher.discovery.phase == "scanning")
        signature = "|".join([
            history_progress.phase,
            watcher.discovery.phase if watcher else "-",
            str(len(watcher.discovery.candidates)) if watcher else "0",
        ])
        live = {
            "history_uploaded": str(history_progress.uploaded),
            "scale_seconds": str(watcher.discovery.seconds_left) if watcher else "0",
        }
        return backfill.busy or searching, signature, live

    @app.get("/progress")
    async def progress(request: Request) -> Response:
        if not sessions.valid(request.cookies.get(SESSION_COOKIE)):
            return JSONResponse({"error": "sign in"}, status_code=401)
        busy, signature, live = progress_state()
        return JSONResponse({"busy": busy, "sig": signature, "live": live})

    # -- admin session -----------------------------------------------------------
    @app.get("/login")
    async def login_page(request: Request) -> Response:
        if sessions.valid(request.cookies.get(SESSION_COOKIE)):
            return go("/")
        return render("login.html", error=None)

    @app.post("/login")
    async def login(request: Request) -> Response:
        wait = throttle.retry_after()
        if wait:
            return render("login.html", 429, error=f"Too many failed attempts. Try again in {wait} seconds.")
        form = await read_form(request)
        if not password_matches(form.get("password", ""), settings.admin_password):
            throttle.failure()
            log.warning("Failed admin login attempt")
            await asyncio.sleep(0.5)
            return render("login.html", 401, error="Wrong password.")
        throttle.success()
        response = go("/")
        response.set_cookie(
            SESSION_COOKIE, sessions.issue(), max_age=sessions.ttl, path="/",
            httponly=True, secure=request.url.scheme == "https", samesite="lax",
        )
        return response

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        sessions.revoke(request.cookies.get(SESSION_COOKIE))
        response = go("/login")
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    # -- dashboard ----------------------------------------------------------------
    @app.get("/")
    async def dashboard(request: Request) -> Response:
        cookie = request.cookies.get(SESSION_COOKIE)
        if not sessions.valid(cookie):
            return go("/login")
        withings: WithingsClient = app.state.withings
        syncer: Syncer = app.state.syncer
        message, ui["flash"] = ui["flash"], None
        return render(
            "dashboard.html",
            csrf=sessions.csrf_token(cookie),
            flash=message,
            dry_run=settings.dry_run,
            callback_url=settings.oauth_redirect_uri,
            w=withings,
            g={"connected": garmin.has_tokens, "mfa_pending": garmin.mfa_pending, "account_name": garmin.account_name},
            status=syncer.status,
            ready=withings.authorized and garmin.has_tokens,
            last_run=_when(syncer.status["last_run"]),
            last_success=_when(syncer.status["last_success"]),
            recent=state.get("recent", []),
            webhooks=settings.webhooks,
            next_daily=(lambda t: f"{t:%Y-%m-%d %H:%M %Z}" if t else None)(syncer.next_daily()),
            scale=app.state.scale,
            scale_last_seen=_when(app.state.scale.last_seen) if app.state.scale else None,
            history=app.state.backfill.progress,
            busy=progress_state()[0],
            signature=progress_state()[1],
            history_preview=[w.summary() for w in app.state.backfill.progress.missing[:5]],
        )

    @app.post("/sync")
    async def sync_now(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        app.state.syncer.trigger()
        flash("ok", "Sync started. Reload in a few seconds to see the result.")
        return go()

    # -- scale detection ---------------------------------------------------------------
    @app.post("/scale/{action}")
    async def scale(action: str, request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        watcher: ScaleWatcher | None = app.state.scale
        if watcher is None:
            flash("bad", "Scale detection is not available on this host.")
        elif action == "find":
            watcher.start_discovery()
        elif action == "choose":
            if watcher.choose(form.get("ip", "")):
                flash("ok", "Scale saved. From now on a weigh-in triggers a sync about half a minute later.")
            else:
                flash("bad", "That device is no longer in the list. Search again.")
        elif action == "set":
            if watcher.set_mac(form.get("mac", "")):
                flash("ok", "Scale saved. The next weigh-in triggers a sync about half a minute later.")
            else:
                flash("bad", "That is not a hardware (MAC) address. It looks like a4:7e:fa:12:34:56.")
        elif action == "forget":
            watcher.forget()
            flash("ok", "Scale detection switched off. The daily sync and the Sync now button still work.")
        elif action == "cancel":
            if watcher.discovery.phase != "scanning":
                watcher.discovery.phase, watcher.discovery.candidates = "idle", []
        else:
            return PlainTextResponse("Not found", status_code=404)
        return go()

    # -- history sync ---------------------------------------------------------------
    @app.post("/history/{action}")
    async def history(action: str, request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        backfill: Backfill = app.state.backfill
        if action == "scan":
            if not (app.state.withings.authorized and garmin.has_tokens):
                flash("bad", "Connect Withings and Garmin first.")
            else:
                days = HISTORY_PERIODS.get(form.get("period", ""), 0)
                if not backfill.start_scan(days or None):
                    flash("bad", "A history sync is already running.")
        elif action == "upload":
            if not backfill.start_upload():
                flash("bad", "There is nothing to upload. Run a new check first.")
        elif action == "stop":
            backfill.stop()
        elif action == "reset":
            backfill.reset()
        else:
            return PlainTextResponse("Not found", status_code=404)
        return go()

    # -- Withings ---------------------------------------------------------------------
    @app.post("/withings/app")
    async def withings_app(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        withings: WithingsClient = app.state.withings
        client_id, client_secret = form.get("client_id", "").strip(), form.get("client_secret", "").strip()
        if withings.configured_from_env:
            flash("bad", "The Withings keys come from the .env file and cannot be changed here.")
        elif not (_APP_KEY_RE.match(client_id) and _APP_KEY_RE.match(client_secret)):
            flash("bad", "That does not look like a Withings client ID and secret. Copy both values exactly.")
        else:
            withings.set_app_credentials(client_id, client_secret)
            flash("ok", "Withings keys saved. Now connect your Withings account.")
        return go()

    @app.post("/withings/connect")
    async def withings_connect(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        withings: WithingsClient = app.state.withings
        if not withings.configured:
            flash("bad", "Save the Withings client ID and secret first.")
            return go()
        now = time.time()
        for key in [k for k, exp in oauth_states.items() if exp < now]:
            del oauth_states[key]
        token = secrets.token_urlsafe(24)
        oauth_states[token] = now + OAUTH_STATE_TTL_SECONDS
        return RedirectResponse(withings.authorize_url(token), status_code=303)

    @app.post("/withings/disconnect")
    async def withings_disconnect(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        await app.state.withings.disconnect()
        app.state.syncer.force_subscription_check()
        flash("ok", "Withings disconnected.")
        return go()

    async def finish_withings(code: str, oauth_state: str) -> None:
        """Complete the authorization with the code Withings handed to the browser."""
        # Only a flow started by the signed-in admin in the last minutes is accepted.
        if oauth_states.pop(oauth_state, 0) < time.time():
            flash("bad", "That Withings authorization attempt is unknown or expired. Press Connect and try again.")
            return
        try:
            await app.state.withings.exchange_code(code)
        except Exception as exc:  # noqa: BLE001
            log.error("Withings code exchange failed: %s", exc)
            flash("bad", f"Withings refused the authorization ({exc}). The code is only valid for 30 seconds, "
                         "so press Connect and try again, a little faster.")
            return
        log.info("Withings account connected")
        syncer: Syncer = app.state.syncer
        syncer.force_subscription_check()
        syncer.trigger()  # sets up notifications as configured and runs a first sync
        flash("ok", "Withings connected.")

    @app.api_route("/withings/callback", methods=["GET", "HEAD", "POST"])
    async def withings_callback(request: Request) -> Response:
        code = request.query_params.get("code")
        if request.query_params.get("error"):
            flash("bad", "Withings did not grant access. Try connecting again.")
            return go()
        if not code:
            return PlainTextResponse("ok")  # reachability probe from Withings
        await finish_withings(code, request.query_params.get("state", ""))
        return go()

    @app.post("/withings/paste")
    async def withings_paste(request: Request) -> Response:
        """Private installs: the callback address is not reachable, so the owner
        pastes the address their browser was sent to and we read the code from it."""
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        query = parse_qs(urlsplit(form.get("url", "").strip()).query)
        code, oauth_state = query.get("code", [""])[0], query.get("state", [""])[0]
        if not code or not oauth_state:
            flash("bad", "That address has no authorization code in it. Copy the complete address "
                         "from the browser tab Withings sent you to.")
        else:
            await finish_withings(code, oauth_state)
        return go()

    @app.api_route("/withings/webhook/{secret}", methods=["GET", "HEAD", "POST"])
    async def withings_webhook(secret: str, request: Request) -> Response:
        if not hmac.compare_digest(secret.encode(), settings.webhook_secret.encode()):
            return PlainTextResponse("Not found", status_code=404)
        if request.method != "POST":
            return PlainTextResponse("ok")  # Withings verifies the URL with HEAD
        form = await read_form(request)
        withings: WithingsClient = app.state.withings
        if form.get("userid") and withings.userid and form["userid"] != withings.userid:
            log.warning("Ignoring a notification for an unknown Withings user")
        elif form.get("appli", "1") != "1":
            log.debug("Ignoring notification for appli=%s", form.get("appli"))
        else:
            log.info("Withings notification received, syncing")
            app.state.syncer.trigger()
        # The payload is only a hint: data is always fetched from Withings with
        # our own token, so a forged notification cannot inject measurements.
        return PlainTextResponse("ok")

    # -- Garmin -----------------------------------------------------------------------
    async def garmin_step(action, success: str) -> None:
        try:
            result = await asyncio.to_thread(action)
        except Exception as exc:  # noqa: BLE001
            log.warning("Garmin login step failed: %s", type(exc).__name__)
            log.debug("Garmin login failure details", exc_info=True)
            flash("bad", _garmin_error(exc))
            return
        if result == "needs_mfa":
            flash("ok", "Garmin asked for a verification code.")
            return
        log.info("Garmin account connected")
        flash("ok", success)
        app.state.syncer.trigger()  # upload anything that was waiting for Garmin

    @app.post("/garmin/login")
    async def garmin_login(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        email, password = form.get("email", "").strip(), form.get("password", "")
        wait = int(ui["garmin_last_attempt"] + GARMIN_LOGIN_COOLDOWN_SECONDS - time.time())
        if not email or not password:
            flash("bad", "Enter your Garmin email and password.")
        elif wait > 0:
            flash("bad", f"Wait {wait} seconds between Garmin login attempts. Garmin blocks rapid retries.")
        else:
            ui["garmin_last_attempt"] = time.time()
            await garmin_step(lambda: garmin.begin_login(email, password), "Garmin connected.")
        return go()

    @app.post("/garmin/mfa")
    async def garmin_mfa(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        code = re.sub(r"\s+", "", form.get("code", ""))
        if not re.fullmatch(r"[A-Za-z0-9]{4,12}", code):
            flash("bad", "Enter the verification code Garmin sent you.")
        else:
            await garmin_step(lambda: garmin.finish_login(code), "Garmin connected.")
        return go()

    @app.post("/garmin/cancel")
    async def garmin_cancel(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        garmin.cancel_login()
        return go()

    @app.post("/garmin/disconnect")
    async def garmin_disconnect(request: Request) -> Response:
        form = await admin_form(request)
        if isinstance(form, Response):
            return form
        await asyncio.to_thread(garmin.logout)
        flash("ok", "Garmin disconnected. The saved session was deleted.")
        return go()

    return app
