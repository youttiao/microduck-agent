"""The HTTPS client: register, poll, result, heartbeat.

Standard library only. The agent runs on a board nobody installs packages on, so
`urllib` and `ssl` are the whole dependency list — and `urllib` verifies the
server's certificate by default, which is the property that matters here: the
agent holds a token that reaches the user's robot.

Every call returns a small result object rather than raising, because the loop
has to keep going when the site is down, and "the site is down" is the normal
state of a device on a home network.
"""

from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

from .settings import Settings


@dataclass
class Response:
    ok: bool
    status: int
    body: dict[str, Any]
    error: str | None = None

    @property
    def revoked(self) -> bool:
        """The token was revoked. The agent must stop, not retry."""
        return self.status == 410

    @property
    def unauthorized(self) -> bool:
        return self.status == 401


class SiteError(RuntimeError):
    """The site could not be reached, or answered with something unusable."""


class Client:
    def __init__(self, settings: Settings, *, timeout: float = 60.0) -> None:
        self.settings = settings
        self.timeout = timeout
        #: Set by the server at registration. Every later call carries it.
        self.agent_id: str | None = None
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ssl.create_default_context())
        )

    def _post(self, path: str, payload: dict[str, Any], *, timeout: float | None = None) -> Response:
        url = f"{self.settings.server_url.rstrip('/')}{path}"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="POST")
        request.add_header("Authorization", f"Bearer {self.settings.token}")
        request.add_header("Content-Type", "application/json")
        request.add_header("X-Agent-Version", "1")
        request.add_header("User-Agent", "microduck-agent/1")
        try:
            with self._opener.open(request, timeout=timeout or self.timeout) as response:
                raw = response.read().decode("utf-8")
                return Response(True, response.status, _decode(raw))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            body = _decode(raw)
            message = ""
            if isinstance(body, dict):
                message = str((body.get("error") or {}).get("message") or body.get("message") or "")
            return Response(False, exc.code, body if isinstance(body, dict) else {}, message or None)
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise SiteError(str(exc)) from exc

    def register(self, agent: dict[str, Any]) -> Response:
        response = self._post(
            "/api/agent/v1/register",
            {"token": self.settings.token, "agent": agent},
            timeout=30.0,
        )
        if response.ok:
            self.agent_id = str(response.body.get("agent_id") or "")
            if not self.agent_id:
                raise SiteError("the site accepted the token but sent no agent_id")
        return response

    def poll(self, state: dict[str, Any], seq: int) -> Response:
        if not self.agent_id:
            raise SiteError("not registered yet")
        return self._post(
            self.settings.poll_path,
            {"agent_id": self.agent_id, "seq": seq, "state": state},
            # The server holds the poll open; give it more than the server's
            # own hold time so a slow answer is not a timeout on our side.
            timeout=self.settings.poll_hold_s + 30.0,
        )

    def result(self, payload: dict[str, Any]) -> Response:
        return self._post("/api/agent/v1/result", payload, timeout=30.0)

    def heartbeat(self, payload: dict[str, Any]) -> Response:
        return self._post("/api/agent/v1/heartbeat", payload, timeout=30.0)


def _decode(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {"raw": raw}
    return value if isinstance(value, dict) else {"value": value}


def backoff_delay(attempt: int, *, base: float = 1.0, cap: float = 30.0) -> float:
    """1s, 2s, 4s, 8s, 16s, 30s, 30s… with a little jitter.

    The jitter matters: a fleet of ducks whose site went down would otherwise
    all come back at the same instant and knock it over again.
    """
    delay = min(cap, base * (2**attempt))
    return delay * (0.85 + 0.3 * ((attempt * 2654435761) % 1000) / 1000.0)


def sleep(seconds: float) -> None:
    time.sleep(max(0.0, seconds))
