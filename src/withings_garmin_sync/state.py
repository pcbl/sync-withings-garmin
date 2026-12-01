"""Small JSON state store (OAuth tokens, sync watermark, processed weigh-ins).

Lives in DATA_DIR, which is git-ignored and mounted as a Docker volume.
The file holds Withings tokens, so it is written 0600 and replaced atomically.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
from pathlib import Path
from typing import Any

MAX_PROCESSED = 1000


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {}
        if path.is_file():
            self.data = json.loads(path.read_text(encoding="utf-8"))

    # -- persistence -------------------------------------------------------
    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(6)}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self.data, fh, indent=2, sort_keys=True)
                tmp.replace(self.path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

    # -- Withings tokens ---------------------------------------------------
    @property
    def withings(self) -> dict[str, Any] | None:
        return self.data.get("withings")

    def set_withings_tokens(self, tokens: dict[str, Any]) -> None:
        self.data["withings"] = tokens
        self.save()

    # -- sync watermark ----------------------------------------------------
    @property
    def last_update(self) -> int | None:
        return self.data.get("last_update")

    def set_last_update(self, value: int) -> None:
        self.data["last_update"] = int(value)
        self.save()

    # -- processed measurement groups --------------------------------------
    def is_processed(self, grpid: int) -> bool:
        return str(grpid) in self.data.get("processed", {})

    def mark_processed(self, grpid: int, measured_at: int) -> None:
        processed: dict[str, int] = self.data.setdefault("processed", {})
        processed[str(grpid)] = int(measured_at)
        if len(processed) > MAX_PROCESSED:
            keep = sorted(processed.items(), key=lambda kv: kv[1])[-MAX_PROCESSED:]
            self.data["processed"] = dict(keep)
        self.save()

    # -- misc --------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value
        self.save()
