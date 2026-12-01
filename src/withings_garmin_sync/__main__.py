"""Command line entry point: ``wgsync [serve|garmin-login|sync|status]``.

Normal setup happens in the web UI; the extra commands are for troubleshooting.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from .config import ConfigError, Settings, load_dotenv, resolve_secrets


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # These log full request URLs; ours embed the webhook secret in the path.
    for noisy in ("httpx", "httpcore", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_serve(settings: Settings) -> int:
    import uvicorn

    from .app import create_app

    log = logging.getLogger("withings_garmin_sync")
    log.info("Starting on %s:%d (URL %s)", settings.host, settings.port, settings.public_url)
    log.info("Webhooks %s, scale detection %s", "on" if settings.webhooks else "off (private mode)",
             "on" if settings.scale_detection else "off")
    log.info("Finish the setup in the web UI: %s/", settings.public_url)
    if settings.dry_run:
        log.warning("DRY_RUN is on: nothing will be uploaded to Garmin")
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        access_log=False,  # request paths contain the webhook secret
        log_config=None,
        proxy_headers=True,
    )
    return 0


def cmd_garmin_login(settings: Settings) -> int:
    from .garmin import GarminLoginRequired, GarminUploader

    uploader = GarminUploader(settings)
    try:
        name = uploader.login(prompt_mfa=lambda: input("Garmin verification code: ").strip())
    except GarminLoginRequired as exc:
        print(f"Login failed: {exc}", file=sys.stderr)
        return 1
    print(f"Garmin login OK{f' ({name})' if name else ''}. Session saved in {settings.garmin_token_dir}")
    return 0


def cmd_sync(settings: Settings) -> int:
    import httpx

    from .garmin import GarminUploader
    from .state import State
    from .sync import Syncer
    from .withings import WithingsClient

    async def run() -> bool:
        async with httpx.AsyncClient(timeout=30) as http:
            state = State(settings.state_file)
            resolved = resolve_secrets(settings, state)
            withings = WithingsClient(resolved, state, http)
            syncer = Syncer(resolved, state, withings, GarminUploader(resolved))
            ok = await syncer.sync_once()
            print(json.dumps(syncer.status, indent=2))
            return ok and withings.authorized

    return 0 if asyncio.run(run()) else 1


def cmd_status(settings: Settings) -> int:
    from .garmin import GarminUploader
    from .state import State

    state = State(settings.state_file)
    tokens = state.withings or {}
    print(
        json.dumps(
            {
                "withings_connected": bool(tokens.get("refresh_token")),
                "withings_userid": tokens.get("userid"),
                "garmin_session_cached": GarminUploader(settings).has_tokens,
                "watermark": state.last_update,
                "processed_weigh_ins": len(state.get("processed", {})),
            },
            indent=2,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wgsync", description=__doc__)
    parser.add_argument(
        "command",
        nargs="?",
        default="serve",
        choices=["serve", "garmin-login", "sync", "status"],
        help="serve: run the webhook server (default). garmin-login: interactive Garmin "
        "login incl. two-step code. sync: run one sync now. status: show local state.",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    try:
        settings = Settings.from_env(
            require_withings=args.command in {"serve", "sync"}, require_admin=args.command == "serve"
        )
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    _setup_logging(settings.log_level)

    return {
        "serve": cmd_serve,
        "garmin-login": cmd_garmin_login,
        "sync": cmd_sync,
        "status": cmd_status,
    }[args.command](settings)


if __name__ == "__main__":
    sys.exit(main())
