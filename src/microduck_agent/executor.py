"""Running one command on the robot, and nothing else.

Every invocation goes through :func:`run`, which executes an **argv list** —
never a string, never through a shell. That is not a style preference: the
arguments come from a website, and a shell would let a value like
`cmu43-walk; reboot` become two commands. With an argv list there is no
interpolation step for anything to escape through.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: Where `robotctl` lives on a stock robot. The daemon release directory is
#: the live one; the fallbacks cover older layouts and a bench install.
ROBOTCTL_CANDIDATES = (
    "/opt/robot/daemon/current/bin/robotctl",
    "/opt/robot/daemon/current/bin/robotctl",
    "/usr/local/bin/robotctl",
    "/usr/bin/robotctl",
)

DEFAULT_TIMEOUT_S = 120.0
#: `policy search` reaches the Hub; give it longer than a local call.
NETWORK_TIMEOUT_S = 180.0


@dataclass
class Outcome:
    """What happened when a command ran."""

    status: str  # "ok" | "failed" | "refused"
    exit_code: int = 0
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    reason: str | None = None

    def as_result(self) -> dict:
        payload: dict = {"status": self.status, "exit_code": self.exit_code}
        if self.stdout:
            payload["stdout"] = self.stdout[-8000:]
        if self.stderr:
            payload["stderr"] = self.stderr[-4000:]
        if self.duration_ms:
            payload["duration_ms"] = self.duration_ms
        if self.reason:
            payload["reason"] = self.reason
        return payload


def robotctl_path() -> str | None:
    """Find `robotctl`, preferring the release the robot is actually running."""
    found = shutil.which("robotctl")
    if found:
        return found
    for candidate in ROBOTCTL_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    return None


def run(argv: list[str], *, timeout: float = DEFAULT_TIMEOUT_S, env: dict | None = None) -> Outcome:
    """Run one command. Never raises for a non-zero exit; that is a result."""
    import time

    if not argv:
        return Outcome(status="refused", reason="empty command")
    if os.path.basename(argv[0]) == "robotctl" and robotctl_path() is None:
        return Outcome(
            status="failed",
            exit_code=127,
            stderr="robotctl not found on this robot",
        )
    started = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - argv list, shell=False
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return Outcome(
            status="failed",
            exit_code=124,
            stderr=f"timed out after {timeout:.0f}s",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    except OSError as exc:
        return Outcome(
            status="failed",
            exit_code=126,
            stderr=str(exc),
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    duration_ms = int((time.monotonic() - started) * 1000)
    status = "ok" if completed.returncode == 0 else "failed"
    return Outcome(
        status=status,
        exit_code=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
        duration_ms=duration_ms,
    )


def timeout_for(argv: list[str]) -> float:
    """How long this command may take."""
    if len(argv) > 2 and argv[1] == "policy" and argv[2] == "search":
        return NETWORK_TIMEOUT_S
    return DEFAULT_TIMEOUT_S
