"""Configuration, read exclusively from environment variables.

Secrets never live in the repository. Locally they come from a git-ignored
``.env`` file; in Docker they are injected with ``env_file`` / ``-e``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{24,128}$")
MIN_ADMIN_PASSWORD_LENGTH = 12


class ConfigError(Exception):
    """Raised when the environment is missing or has invalid settings."""


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env loader for running outside Docker. Never overrides real env."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _number(name: str, default: float, minimum: float = 0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


@dataclass(frozen=True)
class Settings:
    withings_client_id: str
    withings_client_secret: str
    public_url: str
    webhook_secret: str  # empty until resolve_secrets() fills it from the state file
    admin_password: str
    garmin_email: str | None
    garmin_password: str | None
    data_dir: Path
    port: int
    log_level: str
    resync_interval_minutes: float
    initial_backfill_days: float
    height_cm: float | None
    dry_run: bool
    host: str = "0.0.0.0"  # noqa: S104 - right for containers; native installs use 127.0.0.1
    webhooks: bool = True
    scale_detection: bool = True
    daily_sync_times: tuple[tuple[int, int], ...] = ((8, 0), (10, 0), (16, 0), (22, 0))
    withings_callback_url: str = ""  # only when it differs from PUBLIC_URL/withings/callback

    # -- derived -----------------------------------------------------------
    @property
    def oauth_redirect_uri(self) -> str:
        """Must equal the callback URL registered in the Withings developer app."""
        return self.withings_callback_url or f"{self.public_url}/withings/callback"

    @property
    def webhook_url(self) -> str:
        return f"{self.public_url}/withings/webhook/{self.webhook_secret}"

    @property
    def webhook_prefix(self) -> str:
        return f"{self.public_url}/withings/webhook/"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def garmin_token_dir(self) -> Path:
        return self.data_dir / "garmin_tokens"

    @classmethod
    def from_env(cls, *, require_withings: bool = True, require_admin: bool = False) -> "Settings":
        env = os.environ
        problems: list[str] = []

        def get(name: str) -> str:
            return env.get(name, "").strip()

        if require_withings:
            # Everything else (Withings app keys, Garmin login) is entered in
            # the web UI; the webhook secret is generated on first start.
            if not get("PUBLIC_URL"):
                problems.append("PUBLIC_URL is not set")
        if require_admin:
            admin = env.get("ADMIN_PASSWORD", "")
            if not admin:
                problems.append("ADMIN_PASSWORD is not set (it protects the web UI)")
            elif len(admin) < MIN_ADMIN_PASSWORD_LENGTH:
                problems.append(
                    f"ADMIN_PASSWORD must be at least {MIN_ADMIN_PASSWORD_LENGTH} characters: "
                    "the UI is reachable from the internet"
                )

        public_url = get("PUBLIC_URL").rstrip("/")
        webhooks = _bool("WEBHOOKS", True)
        if public_url and not re.match(r"^https?://[^/\s]+$", public_url):
            problems.append("PUBLIC_URL must look like https://host.example.com or http://192.168.1.10:8099")
        elif public_url and webhooks and not public_url.startswith("https://"):
            problems.append(
                "PUBLIC_URL must be https:// when WEBHOOKS=true (Withings only calls HTTPS addresses). "
                "For a local-only install set WEBHOOKS=false"
            )
        callback = get("WITHINGS_CALLBACK_URL")
        if callback and not re.match(r"^https?://\S+$", callback):
            problems.append("WITHINGS_CALLBACK_URL must be the full callback address registered at Withings")

        secret = get("WEBHOOK_SECRET")
        if secret and not _SECRET_RE.match(secret):
            problems.append(
                "WEBHOOK_SECRET must be 24-128 characters of A-Z a-z 0-9 _ - "
                "(generate one with: openssl rand -hex 24)"
            )

        height = get("HEIGHT_CM")
        height_cm: float | None = None
        if height:
            try:
                height_cm = float(height)
                if not 50 <= height_cm <= 260:
                    raise ValueError
            except ValueError:
                problems.append("HEIGHT_CM must be a number of centimetres, e.g. 178")

        try:
            port = int(get("PORT") or "8080")
            interval = _number("RESYNC_INTERVAL_MINUTES", 360, minimum=10)
            backfill = _number("INITIAL_BACKFILL_DAYS", 0)
        except (ConfigError, ValueError) as exc:
            problems.append(str(exc))
            port, interval, backfill = 8080, 360, 0

        daily: tuple[tuple[int, int], ...] = ()
        daily_raw = get("DAILY_SYNC_TIMES") or get("DAILY_SYNC_TIME") or "08:00,10:00,16:00,22:00"
        if daily_raw.lower() not in {"off", "none", "false"}:
            for part in daily_raw.split(","):
                match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", part.strip())
                if not match:
                    problems.append("DAILY_SYNC_TIMES must look like 08:00,16:00 (24-hour clock) or be 'off'")
                    break
                daily += ((int(match.group(1)), int(match.group(2))),)

        if problems:
            raise ConfigError("Invalid configuration:\n  - " + "\n  - ".join(problems))

        return cls(
            withings_client_id=get("WITHINGS_CLIENT_ID"),
            withings_client_secret=get("WITHINGS_CLIENT_SECRET"),
            public_url=public_url,
            webhook_secret=secret,
            admin_password=env.get("ADMIN_PASSWORD", ""),
            garmin_email=get("GARMIN_EMAIL") or None,
            garmin_password=env.get("GARMIN_PASSWORD") or None,
            data_dir=Path(get("DATA_DIR") or "./data"),
            port=port,
            log_level=(get("LOG_LEVEL") or "INFO").upper(),
            resync_interval_minutes=interval,
            initial_backfill_days=backfill,
            height_cm=height_cm,
            dry_run=_bool("DRY_RUN"),
            host=get("HOST") or "0.0.0.0",  # noqa: S104
            webhooks=webhooks,
            scale_detection=_bool("SCALE_DETECTION", True),
            daily_sync_times=daily,
            withings_callback_url=callback,
        )


def resolve_secrets(settings: Settings, state) -> Settings:
    """Fill in the webhook secret: from the environment, else generated once and kept in state."""
    from dataclasses import replace
    import secrets as _secrets

    if settings.webhook_secret:
        return settings
    secret = state.get("webhook_secret")
    if not secret:
        secret = _secrets.token_urlsafe(32)
        state.set("webhook_secret", secret)
    return replace(settings, webhook_secret=secret)
