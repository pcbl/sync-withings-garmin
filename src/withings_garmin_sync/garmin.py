"""Garmin Connect uploader (unofficial API via python-garminconnect).

Garmin has no public API for individuals, so this logs in as the user. Session
tokens are cached in DATA_DIR so the password/MFA step happens once, not on
every weigh-in. Logins are deliberately rare: Garmin rate-limits and blocks
clients that log in repeatedly.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from .config import Settings
from .models import WeighIn

log = logging.getLogger(__name__)

PENDING_LOGIN_TTL_SECONDS = 600


class GarminLoginRequired(Exception):
    """An interactive login (password and possibly MFA) is needed."""


class GarminUploader:
    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._client: Any = None
        self._pending: tuple[Any, Any, float] | None = None
        self.account_name = ""
        self._lock = threading.Lock()

    @property
    def has_tokens(self) -> bool:
        d = self._s.garmin_token_dir
        return d.is_dir() and any(d.iterdir())

    def login(self, prompt_mfa: Callable[[], str] | None = None) -> str:
        """Log in (cached tokens first) and return the account's display name."""
        from garminconnect import Garmin, GarminConnectAuthenticationError

        if not self.has_tokens and not (self._s.garmin_email and self._s.garmin_password):
            raise GarminLoginRequired(
                "Garmin is not connected: log in to Garmin in the web UI."
            )
        client = Garmin(self._s.garmin_email, self._s.garmin_password, prompt_mfa=prompt_mfa)
        try:
            client.login(str(self._s.garmin_token_dir))
        except GarminConnectAuthenticationError as exc:
            raise GarminLoginRequired(
                f"Garmin login failed: {exc}. If your account uses two-step "
                "verification, run the interactive 'garmin-login' command once."
            ) from exc
        self._client = client
        self.account_name = str(getattr(client, "full_name", None) or getattr(client, "display_name", "") or "")
        return self.account_name

    # -- browser login (two requests when the account uses a verification code) --
    def begin_login(self, email: str, password: str) -> str:
        """Start a login. Returns "ok", or "needs_mfa" when a code must follow."""
        from garminconnect import Garmin

        with self._lock:
            self._pending = None
            client = Garmin(email, password, return_on_mfa=True)
            status, client_state = client.login()  # no token store: credentials only
            if status == "needs_mfa":
                self._pending = (client, client_state, time.time() + PENDING_LOGIN_TTL_SECONDS)
                return "needs_mfa"
            client._load_profile_and_settings()
            self._adopt(client)
            return "ok"

    @property
    def mfa_pending(self) -> bool:
        return self._pending is not None and self._pending[2] > time.time()

    def finish_login(self, code: str) -> None:
        with self._lock:
            if not self.mfa_pending:
                self._pending = None
                raise GarminLoginRequired("The verification step expired. Start the login again.")
            client, client_state, _ = self._pending
            self._pending = None
            client.resume_login(client_state, code)
            self._adopt(client)

    def cancel_login(self) -> None:
        self._pending = None

    def _adopt(self, client: Any) -> None:
        client.password = None
        # Tell the library where the session lives, so that every automatic
        # token refresh is written back to disk and survives a restart.
        client.client._tokenstore_path = str(self._s.garmin_token_dir)
        client.client.dump(str(self._s.garmin_token_dir))
        self._client = client
        self.account_name = str(getattr(client, "full_name", None) or getattr(client, "display_name", "") or "")

    def logout(self) -> None:
        from garminconnect import Garmin

        with self._lock:
            self._pending = None
            self._client = None
            self.account_name = ""
            Garmin().logout(str(self._s.garmin_token_dir))

    def list_weigh_ins(self, start_date: str, end_date: str) -> Any:
        """Raw Garmin weigh-in listing between two YYYY-MM-DD dates (inclusive)."""
        from garminconnect import GarminConnectAuthenticationError

        with self._lock:
            if self._client is None:
                self.login()
            try:
                return self._client.get_weigh_ins(start_date, end_date)
            except GarminConnectAuthenticationError:
                self._client = None
                raise

    def upload(self, weigh_in: WeighIn) -> None:
        from garminconnect import GarminConnectAuthenticationError

        with self._lock:
            if self._client is None:
                self.login()
            try:
                self._client.add_body_composition(
                    weigh_in.when.isoformat(),
                    weight=weigh_in.weight_kg,
                    percent_fat=weigh_in.fat_percent,
                    percent_hydration=weigh_in.hydration_percent,
                    bone_mass=weigh_in.bone_mass_kg,
                    muscle_mass=weigh_in.muscle_mass_kg,
                    basal_met=weigh_in.basal_met_kcal,
                    metabolic_age=weigh_in.metabolic_age,
                    visceral_fat_rating=weigh_in.visceral_fat_rating,
                    bmi=weigh_in.bmi,
                )
            except GarminConnectAuthenticationError:
                self._client = None  # force a fresh login on the next attempt
                raise
