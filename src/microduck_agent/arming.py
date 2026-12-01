"""The arming window, and the memory of what has already run.

Both live on the robot's disk, in files the website cannot write. That is the
whole point: arming is a local act, so the credential that authorises it never
leaves the machine.

The arming window is a wall-clock deadline rather than a counter. A robot that
loses power and comes back must not come back armed.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from .settings import ARMING_FILE, STATE_FILE

#: How many nonces to remember. The agent executes one command at a time and
#: the server retries at most twice, so this is generous; it is a backstop
#: against a replayed command, not a cache.
NONCE_MEMORY = 256


def _read_json(path: Path, default: dict) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(default)
    return raw if isinstance(raw, dict) else dict(default)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


class Arming:
    """The local arming window.

    The website can read whether the robot is armed (it is in the heartbeat).
    It cannot arm it, extend it, or shorten it. There is no op for any of
    those, and there will not be one.
    """

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or ARMING_FILE

    def arm(self, minutes: float, *, now: float | None = None) -> float:
        """Open a window. Returns the deadline."""
        if minutes <= 0 or minutes > 120:
            raise ValueError("arm for between 0 and 120 minutes")
        deadline = (now if now is not None else time.time()) + minutes * 60.0
        _write_json(self.path, {"armed_until": deadline})
        return deadline

    def disarm(self, *, now: float | None = None) -> None:
        _write_json(self.path, {"armed_until": 0.0})

    def deadline(self, *, now: float | None = None) -> float:
        return float(_read_json(self.path, {}).get("armed_until") or 0.0)

    def is_armed(self, *, now: float | None = None) -> bool:
        return self.deadline(now=now) > (now if now is not None else time.time())

    def remaining(self, *, now: float | None = None) -> float:
        t = now if now is not None else time.time()
        return max(0.0, self.deadline(now=t) - t)


class NonceMemory:
    """Which nonces have already been executed.

    A replayed "make the duck walk" is a physical event, so this is the agent's
    own backstop against the server sending the same command twice.
    """

    def __init__(self, path: Path | None = None, limit: int = NONCE_MEMORY) -> None:
        self.path = path or STATE_FILE
        self.limit = limit

    def _load(self) -> list[str]:
        return [str(n) for n in _read_json(self.path, {}).get("nonces", [])]

    def seen(self, nonce: str) -> bool:
        return nonce in self._load()

    def remember(self, nonce: str) -> None:
        seen = self._load()
        seen.append(nonce)
        # Keep the most recent; the list is a ring, not a log.
        _write_json(self.path, {"nonces": seen[-self.limit :]})


def now() -> float:
    return time.time()
