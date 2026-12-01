"""Withings public API client: OAuth2, notification subscriptions, measurements."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from .config import Settings
from .state import State

log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://account.withings.com/oauth2_user/authorize2"
API_BASE = "https://wbsapi.withings.net"
SCOPE = "user.metrics"
APPLI_WEIGHT = 1

# Withings measure type codes.
MEAS_WEIGHT = 1
MEAS_HEIGHT = 4
MEAS_FAT_RATIO = 6
MEAS_MUSCLE_MASS = 76
MEAS_HYDRATION = 77
MEAS_BONE_MASS = 88
MEAS_VISCERAL_FAT = 170
MEAS_BMR = 226
MEAS_METABOLIC_AGE = 227
BODY_MEASTYPES = (
    MEAS_WEIGHT,
    MEAS_FAT_RATIO,
    MEAS_MUSCLE_MASS,
    MEAS_HYDRATION,
    MEAS_BONE_MASS,
    MEAS_VISCERAL_FAT,
    MEAS_BMR,
    MEAS_METABOLIC_AGE,
)

# API "status" values meaning the access token is missing, invalid or expired.
_TOKEN_STATUSES = {401, 343}
_REFRESH_MARGIN_SECONDS = 300


class WithingsError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Withings API error {status}: {message}")
        self.status = status


class WithingsAuthRequired(Exception):
    """No usable Withings authorization; the owner must (re)run the setup link."""


class WithingsClient:
    def __init__(self, settings: Settings, state: State, http: httpx.AsyncClient) -> None:
        self._s = settings
        self._state = state
        self._http = http
        self._token_lock = asyncio.Lock()

    # -- developer app credentials (from .env, or entered in the web UI) -----
    @property
    def client_id(self) -> str:
        return self._s.withings_client_id or (self._state.get("withings_app") or {}).get("client_id", "")

    @property
    def client_secret(self) -> str:
        return self._s.withings_client_secret or (self._state.get("withings_app") or {}).get("client_secret", "")

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def configured_from_env(self) -> bool:
        return bool(self._s.withings_client_id and self._s.withings_client_secret)

    def set_app_credentials(self, client_id: str, client_secret: str) -> None:
        self._state.set("withings_app", {"client_id": client_id, "client_secret": client_secret})

    async def disconnect(self) -> None:
        """Stop notifications (best effort) and forget the account's tokens."""
        if self.authorized:
            try:
                for url in await self.list_subscriptions():
                    if url.startswith(self._s.webhook_prefix):
                        await self._call("/notify", {"action": "revoke", "callbackurl": url, "appli": APPLI_WEIGHT})
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not revoke the Withings subscription: %s", exc)
        async with self._token_lock:
            self._state.data.pop("withings", None)
            self._state.data.pop("last_update", None)
            self._state.save()

    # -- OAuth -------------------------------------------------------------
    @property
    def authorized(self) -> bool:
        return bool(self._state.withings and self._state.withings.get("refresh_token"))

    @property
    def userid(self) -> str | None:
        tokens = self._state.withings
        return str(tokens["userid"]) if tokens and tokens.get("userid") is not None else None

    def authorize_url(self, state: str) -> str:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "scope": SCOPE,
                "redirect_uri": self._s.oauth_redirect_uri,
                "state": state,
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    async def exchange_code(self, code: str) -> None:
        """Trade the one-time authorization code (valid ~30 s) for tokens."""
        body = await self._post(
            "/v2/oauth2",
            {
                "action": "requesttoken",
                "grant_type": "authorization_code",
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "code": code,
                "redirect_uri": self._s.oauth_redirect_uri,
            },
        )
        async with self._token_lock:
            self._store_tokens(body)

    def _store_tokens(self, body: dict[str, Any]) -> None:
        # Withings rotates the refresh token on every refresh: persist at once.
        self._state.set_withings_tokens(
            {
                "userid": str(body["userid"]),
                "access_token": body["access_token"],
                "refresh_token": body["refresh_token"],
                "expires_at": int(time.time()) + int(body.get("expires_in", 10800)),
            }
        )

    async def _refresh(self) -> None:
        tokens = self._state.withings
        if not tokens or not tokens.get("refresh_token"):
            raise WithingsAuthRequired("Withings is not authorized yet")
        try:
            body = await self._post(
                "/v2/oauth2",
                {
                    "action": "requesttoken",
                    "grant_type": "refresh_token",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": tokens["refresh_token"],
                },
            )
        except WithingsError as exc:
            if exc.status in {100, 601} or exc.status >= 500:
                raise  # transient: keep the tokens and retry later
            raise WithingsAuthRequired(
                f"Withings refused the refresh token ({exc}). Open the setup link again."
            ) from exc
        self._store_tokens(body)
        log.info("Withings access token refreshed")

    async def _access_token(self, *, force_refresh: bool = False) -> str:
        async with self._token_lock:
            tokens = self._state.withings
            if not tokens:
                raise WithingsAuthRequired("Withings is not authorized yet")
            if force_refresh or tokens.get("expires_at", 0) - time.time() < _REFRESH_MARGIN_SECONDS:
                await self._refresh()
                tokens = self._state.withings
            return tokens["access_token"]

    # -- low level ---------------------------------------------------------
    async def _post(self, path: str, data: dict[str, Any], token: str | None = None) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        resp = await self._http.post(f"{API_BASE}{path}", data=data, headers=headers)
        resp.raise_for_status()
        payload = resp.json()
        status = int(payload.get("status", -1))
        if status != 0:
            raise WithingsError(status, str(payload.get("error", "unknown error")))
        return payload.get("body") or {}

    async def _call(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        token = await self._access_token()
        try:
            return await self._post(path, data, token)
        except WithingsError as exc:
            if exc.status not in _TOKEN_STATUSES:
                raise
        token = await self._access_token(force_refresh=True)
        return await self._post(path, data, token)

    # -- measurements ------------------------------------------------------
    async def get_measure_groups(self, lastupdate: int) -> tuple[list[dict[str, Any]], int, str | None]:
        """Return (groups created/modified since ``lastupdate``, new watermark, timezone)."""
        groups: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "action": "getmeas",
            "meastypes": ",".join(str(t) for t in BODY_MEASTYPES),
            "category": 1,
            "lastupdate": int(lastupdate),
        }
        updatetime = int(lastupdate)
        timezone: str | None = None
        for _ in range(50):  # hard stop against a misbehaving pagination loop
            body = await self._call("/measure", params)
            groups.extend(body.get("measuregrps") or [])
            updatetime = int(body.get("updatetime") or updatetime)
            timezone = body.get("timezone") or timezone
            if not body.get("more"):
                break
            params["offset"] = body.get("offset")
        return groups, updatetime, timezone

    async def get_measure_groups_between(self, start: int, end: int) -> tuple[list[dict[str, Any]], str | None]:
        """Return (all groups measured between two epoch times, timezone). Used for history sync."""
        groups: list[dict[str, Any]] = []
        params: dict[str, Any] = {
            "action": "getmeas",
            "meastypes": ",".join(str(t) for t in BODY_MEASTYPES),
            "category": 1,
            "startdate": int(start),
            "enddate": int(end),
        }
        timezone: str | None = None
        for _ in range(500):
            body = await self._call("/measure", params)
            groups.extend(body.get("measuregrps") or [])
            timezone = body.get("timezone") or timezone
            if not body.get("more"):
                break
            params["offset"] = body.get("offset")
        return groups, timezone

    async def get_height_m(self) -> float | None:
        body = await self._call("/measure", {"action": "getmeas", "meastype": MEAS_HEIGHT, "category": 1})
        latest: tuple[int, float] | None = None
        for grp in body.get("measuregrps") or []:
            for m in grp.get("measures") or []:
                if m.get("type") == MEAS_HEIGHT:
                    value = m["value"] * 10 ** m["unit"]
                    if latest is None or grp.get("date", 0) > latest[0]:
                        latest = (grp.get("date", 0), value)
        return latest[1] if latest else None

    # -- notifications -----------------------------------------------------
    async def list_subscriptions(self) -> list[str]:
        try:
            body = await self._call("/notify", {"action": "list", "appli": APPLI_WEIGHT})
        except WithingsError as exc:
            if exc.status == 286:  # "no such subscription"
                return []
            raise
        return [p["callbackurl"] for p in body.get("profiles") or [] if p.get("callbackurl")]

    async def remove_subscriptions(self) -> int:
        """Revoke every notification subscription that points at this service."""
        removed = 0
        for url in await self.list_subscriptions():
            if url.startswith(self._s.webhook_prefix):
                await self._call("/notify", {"action": "revoke", "callbackurl": url, "appli": APPLI_WEIGHT})
                removed += 1
        return removed

    async def ensure_subscription(self) -> bool:
        """Make sure Withings notifies our webhook. Returns True if it had to (re)subscribe."""
        target = self._s.webhook_url
        existing = await self.list_subscriptions()
        # Drop our own stale subscriptions (e.g. after rotating WEBHOOK_SECRET).
        for url in existing:
            if url != target and url.startswith(self._s.webhook_prefix):
                await self._call("/notify", {"action": "revoke", "callbackurl": url, "appli": APPLI_WEIGHT})
                log.info("Revoked a stale Withings notification subscription")
        if target in existing:
            return False
        await self._call(
            "/notify",
            {
                "action": "subscribe",
                "callbackurl": target,
                "appli": APPLI_WEIGHT,
                "comment": "withings-garmin-sync",
            },
        )
        log.info("Subscribed to Withings weight notifications")
        return True
