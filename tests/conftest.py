from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from withings_garmin_sync.config import Settings
from withings_garmin_sync.state import State

SECRET = "test-secret-0123456789abcdefgh"
ADMIN_PASSWORD = "correct horse battery"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        withings_client_id="cid",
        withings_client_secret="csecret",
        public_url="https://example.test",
        webhook_secret=SECRET,
        admin_password=ADMIN_PASSWORD,
        garmin_email=None,
        garmin_password=None,
        data_dir=tmp_path,
        port=8080,
        log_level="DEBUG",
        resync_interval_minutes=360,
        initial_backfill_days=0,
        height_cm=180,
        dry_run=False,
    )


@pytest.fixture
def state(settings: Settings) -> State:
    return State(settings.state_file)


class FakeWithings:
    """In-memory stand-in for wbsapi.withings.net."""

    def __init__(self) -> None:
        self.access = "access-1"
        self.refresh = "refresh-1"
        self.refresh_count = 0
        self.subscriptions: list[str] = []
        self.groups: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.expire_access_once = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        path = request.url.path
        self.calls.append((path, form))

        def ok(body: dict) -> httpx.Response:
            return httpx.Response(200, json={"status": 0, "body": body})

        def err(status: int) -> httpx.Response:
            return httpx.Response(200, json={"status": status, "error": "boom"})

        if path == "/v2/oauth2":
            if form["grant_type"] == "refresh_token":
                if form["refresh_token"] != self.refresh:
                    return err(401)
                self.refresh_count += 1
                self.access = f"access-r{self.refresh_count}"
                self.refresh = f"refresh-r{self.refresh_count}"
            elif form.get("code") != "good-code":
                return err(304)
            return ok({"userid": 42, "access_token": self.access, "refresh_token": self.refresh, "expires_in": 10800})

        if self.expire_access_once:
            self.expire_access_once = False
            return err(401)
        if request.headers.get("authorization") != f"Bearer {self.access}":
            return err(401)

        if path == "/notify":
            if form["action"] == "list":
                return ok({"profiles": [{"callbackurl": u} for u in self.subscriptions]})
            if form["action"] == "subscribe":
                self.subscriptions.append(form["callbackurl"])
            if form["action"] == "revoke":
                self.subscriptions.remove(form["callbackurl"])
            return ok({})
        if path == "/measure":
            if form.get("meastype") == "4":
                return ok({"measuregrps": []})
            if "startdate" in form:
                grps = [g for g in self.groups if int(form["startdate"]) <= g["date"] <= int(form["enddate"])]
            else:
                since = int(form["lastupdate"])
                grps = [g for g in self.groups if g.get("modified", g["date"]) >= since]
            return ok({"updatetime": int(time.time()), "timezone": "Europe/Berlin", "measuregrps": grps})
        return httpx.Response(404)


@pytest.fixture
def fake_withings() -> FakeWithings:
    return FakeWithings()


class FakeGarmin:
    """Stands in for GarminUploader, including the browser login steps."""

    def __init__(self) -> None:
        self.uploads: list = []
        self.fail = False
        self.has_tokens = False
        self.mfa_pending = False
        self.account_name = ""
        self.require_mfa = False
        self.login_attempts = 0
        self.existing: list[tuple[float, float]] = []  # (epoch seconds, kg) already on Garmin
        self.list_calls: list[tuple[str, str]] = []

    def upload(self, weigh_in) -> None:
        if self.fail:
            raise RuntimeError("garmin down")
        self.uploads.append(weigh_in)

    def list_weigh_ins(self, start_date: str, end_date: str):
        """Mimics Garmin's weight-range payload: grams, millisecond GMT timestamps."""
        self.list_calls.append((start_date, end_date))
        metrics = [
            {"samplePk": i, "weight": kg * 1000, "timestampGMT": int(ts * 1000),
             "calendarDate": datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()}
            for i, (ts, kg) in enumerate(self.existing + [(u.when.timestamp(), u.weight_kg) for u in self.uploads])
            if start_date <= datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat() <= end_date
        ]
        return {"dailyWeightSummaries": [{"summaryDate": m["calendarDate"], "latestWeight": m,
                                          "allWeightMetrics": [m]} for m in metrics]}

    def begin_login(self, email: str, password: str) -> str:
        self.login_attempts += 1
        if password != "garmin-pass":
            raise type("GarminConnectAuthenticationError", (Exception,), {})("401 Unauthorized")
        if self.require_mfa:
            self.mfa_pending = True
            return "needs_mfa"
        self.has_tokens, self.account_name = True, "Test Runner"
        return "ok"

    def finish_login(self, code: str) -> None:
        if code != "123456":
            raise type("GarminConnectAuthenticationError", (Exception,), {})("bad code")
        self.mfa_pending, self.has_tokens, self.account_name = False, True, "Test Runner"

    def cancel_login(self) -> None:
        self.mfa_pending = False

    def logout(self) -> None:
        self.has_tokens, self.account_name = False, ""


@pytest.fixture
def fake_garmin() -> FakeGarmin:
    return FakeGarmin()


def group(grpid: int, date: int, weight_g: int = 80500, **extra) -> dict:
    return {
        "grpid": grpid,
        "attrib": 0,
        "date": date,
        "category": 1,
        "measures": [
            {"value": weight_g, "type": 1, "unit": -3},
            {"value": 2050, "type": 6, "unit": -2},
            {"value": 6100, "type": 76, "unit": -2},
            {"value": 4500, "type": 77, "unit": -2},
            {"value": 320, "type": 88, "unit": -2},
        ],
        **extra,
    }
