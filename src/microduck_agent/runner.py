"""The agent's main loop.

One command at a time, in order, each one checked before it runs:

* the op is in the allowlist (else the request never became an argv);
* the arguments validated (else refused, with the reason);
* the nonce is fresh and in time (else refused — a replay is a physical event);
* the arming window is open, if the op actuates (else refused);
* the rate limit allows it (else refused, and the site is told why).

Anything that is refused is **reported**, not swallowed. A command that failed
is reported as failed. The site is the only thing that hands this process work,
and it cannot tell "nothing happened" from "something happened and nobody said
so" — so the agent always says which.
"""

from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from . import executor as executor_module
from .arming import Arming, NonceMemory
from .client import Client, Response, SiteError, backoff_delay
from .ops import ACTUATING, BadRequest, OPS, build_argv
from .settings import Settings

AuditFn = Callable[[dict[str, Any]], None]
RunFn = Callable[[list[str]], executor_module.Outcome]


@dataclass
class RateLimiter:
    """Per-tier, per-minute. The agent enforces its own copy of the server's."""

    read_per_min: int = 60
    prepare_per_min: int = 10
    actuate_per_min: int = 6
    _events: dict[str, deque[float]] = field(default_factory=dict)

    def allow(self, tier: str, *, now: float | None = None) -> bool:
        t = now if now is not None else time.time()
        limit = {
            "read": self.read_per_min,
            "prepare": self.prepare_per_min,
            "actuate": self.actuate_per_min,
        }[tier]
        bucket = self._events.setdefault(tier, deque())
        while bucket and t - bucket[0] >= 60.0:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(t)
        return True


class Agent:
    def __init__(
        self,
        settings: Settings,
        client: Client,
        arming: Arming | None = None,
        nonces: NonceMemory | None = None,
        *,
        audit: AuditFn | None = None,
        run: RunFn | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.client = client
        self.arming = arming or Arming()
        self.nonces = nonces or NonceMemory()
        self.audit = audit or _default_audit
        self.run = run or executor_module.run
        self.clock = clock
        self.limiter = RateLimiter(
            read_per_min=settings.rate_read_per_min,
            prepare_per_min=settings.rate_prepare_per_min,
            actuate_per_min=settings.rate_actuate_per_min,
        )
        self._seq = 0
        self._last_heartbeat = 0.0
        self._last_health: dict[str, Any] = {}

    # ── the loop ────────────────────────────────────────────────────────────

    def run_forever(self) -> int:
        """Poll forever. Returns an exit code."""
        attempt = 0
        while True:
            try:
                if not self.client.agent_id:
                    if not self._register():
                        attempt += 1
                        time.sleep(backoff_delay(attempt))
                        continue
                    attempt = 0
                response = self.client.poll(self._state(), self._seq)
            except SiteError as exc:
                attempt += 1
                self._log({"event": "poll_failed", "error": str(exc), "attempt": attempt})
                time.sleep(backoff_delay(attempt))
                continue

            if response.revoked:
                self._log({"event": "token_revoked"})
                return 2
            if response.unauthorized:
                attempt += 1
                self._log({"event": "unauthorized", "attempt": attempt})
                if attempt >= 3:
                    return 3
                time.sleep(backoff_delay(attempt))
                continue

            attempt = 0
            commands = response.body.get("commands") or []
            if commands:
                self._seq += 1
                for command in commands:
                    self._execute(command)
            else:
                delay = response.body.get("poll_after_ms")
                if not isinstance(delay, (int, float)) or delay <= 0:
                    delay = self.settings.poll_backoff_max_s * 1000
                time.sleep(min(delay, self.settings.poll_backoff_max_s * 1000) / 1000.0)
            self._maybe_heartbeat()

    def _register(self) -> bool:
        try:
            response = self.client.register(
                {
                    "version": 1,
                    "robot_id": self.settings.robot_id,
                    "robot_name": self.settings.robot_name,
                }
            )
        except SiteError as exc:
            self._log({"event": "register_failed", "error": str(exc)})
            return False
        if not response.ok:
            self._log({"event": "register_failed", "status": response.status, "error": response.error})
            return False
        self._log({"event": "registered", "agent_id": self.client.agent_id})
        return True

    # ── one command ─────────────────────────────────────────────────────────

    def _execute(self, command: dict[str, Any]) -> None:
        command_id = str(command.get("id") or "")
        op_name = str(command.get("op") or "")
        args = command.get("args") or {}
        started = self.clock()

        try:
            argv = build_argv(op_name, args)
        except BadRequest as exc:
            self._report(command_id, "refused", reason=str(exc))
            self._log({"event": "refused", "op": op_name, "reason": str(exc)})
            return

        op = OPS[op_name]
        tier = op.tier

        # Replay and freshness. A command that arrives late, or twice, is not
        # executed: the first one may already have moved the robot.
        issued_at = command.get("issued_at")
        if isinstance(issued_at, (int, float)):
            skew = self.clock() - float(issued_at)
            if skew > self.settings.command_max_skew_s:
                reason = f"command is {skew:.0f}s old (max {self.settings.command_max_skew_s:.0f}s)"
                self._report(command_id, "refused", reason=reason)
                self._log({"event": "refused", "op": op_name, "reason": reason})
                return
        expires_at = command.get("expires_at")
        if isinstance(expires_at, (int, float)) and self.clock() > float(expires_at):
            reason = "command expired before it arrived"
            self._report(command_id, "refused", reason=reason)
            self._log({"event": "refused", "op": op_name, "reason": reason})
            return
        nonce = command.get("nonce")
        if isinstance(nonce, str) and nonce:
            if self.nonces.seen(nonce):
                reason = "this command has already run (replayed nonce)"
                self._report(command_id, "refused", reason=reason)
                self._log({"event": "refused", "op": op_name, "reason": reason})
                return

        # Arming. The website cannot open this window.
        if tier == "actuate" and not self.arming.is_armed(now=self.clock()):
            reason = (
                f"{op_name} needs local arming; run `microduck-agent arm --minutes 10` "
                "on the robot"
            )
            self._report(command_id, "refused", reason=reason)
            self._log({"event": "refused", "op": op_name, "reason": reason})
            return

        if not self.limiter.allow(tier, now=self.clock()):
            reason = f"too many {tier} commands in the last minute"
            self._report(command_id, "refused", reason=reason)
            self._log({"event": "refused", "op": op_name, "reason": reason})
            return

        outcome = self.run(argv)
        if isinstance(nonce, str) and nonce:
            # Remember it whether it worked or not: a command that ran has had
            # its effect, and a retry of it is a second effect.
            self.nonces.remember(nonce)

        self._report(command_id, outcome.status, outcome=outcome)
        self._log(
            {
                "event": "ran",
                "op": op_name,
                "argv": argv,
                "status": outcome.status,
                "exit_code": outcome.exit_code,
                "duration_ms": outcome.duration_ms,
            }
        )
        if op_name == "health" and outcome.status == "ok":
            self._last_health = {"raw": outcome.stdout[-2000:], "degraded": _looks_degraded(outcome.stdout)}

    def _report(self, command_id: str, status: str, *, outcome=None, reason: str | None = None) -> None:
        payload: dict[str, Any] = {
            "agent_id": self.client.agent_id,
            "command_id": command_id,
            "status": status,
        }
        if outcome is not None:
            payload.update(outcome.as_result())
            payload["status"] = status
        if reason:
            payload["reason"] = reason
        try:
            self.client.result(payload)
        except SiteError as exc:
            # The site is down. The command already ran; its result is recorded
            # locally and the site will see it missing. Retrying a command
            # because its *result* could not be delivered is exactly the bug
            # that runs a trick twice.
            self._log({"event": "result_undelivered", "command_id": command_id, "error": str(exc)})

    # ── heartbeat ───────────────────────────────────────────────────────────

    def _maybe_heartbeat(self) -> None:
        if self.clock() - self._last_heartbeat < self.settings.heartbeat_interval_s:
            return
        self._last_heartbeat = self.clock()
        payload = {
            "agent_id": self.client.agent_id,
            "ts": self._last_heartbeat,
            "uptime_s": int(self._last_heartbeat),
            "armed_until": self.arming.deadline(now=self.clock()) or None,
            "health": self._last_health,
        }
        try:
            self.client.heartbeat(payload)
        except SiteError as exc:
            self._log({"event": "heartbeat_failed", "error": str(exc)})

    def _state(self) -> dict[str, Any]:
        return {
            "armed": self.arming.is_armed(now=self.clock()),
            "armed_until": self.arming.deadline(now=self.clock()) or None,
        }

    def _log(self, event: dict[str, Any]) -> None:
        event.setdefault("ts", self.clock())
        self.audit(event)


def _looks_degraded(text: str) -> bool:
    """Does the health output say the robot is degraded?

    Upstream reports a rejected config layer as a "degraded" health verdict,
    with the reason in `config_error`. The exact wording is upstream's, so
    this looks for the word rather than parsing a format we do not own.
    """
    return "degraded" in text.lower()


def _default_audit(event: dict[str, Any]) -> None:
    from .settings import AUDIT_FILE

    try:
        AUDIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        with AUDIT_FILE.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass
