"""Where the agent keeps its files, and how it is configured.

Three directories, each with a different owner, because the agent runs as a
dedicated unprivileged user in the `robot` group and the files have different
readers:

``/etc/microduck-agent/``
    Configuration. Written by the owner, read-only to the agent.

``/var/lib/microduck-agent/``
    The agent's own state: the arming window, the nonce memory, the audit log.
    Written by the agent.

``/run/microduck-agent/``
    Runtime: the pid file.

The config is JSON rather than TOML on purpose: ``tomllib`` needs Python 3.11+
and this runs on a board we do not control, so it uses the oldest stdlib that
works. The robot's own ``robotd.toml`` is somebody else's file in somebody
else's format; nothing here has to match it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("MICRODUCK_AGENT_CONFIG_DIR", "/etc/microduck-agent"))
STATE_DIR = Path(os.environ.get("MICRODUCK_AGENT_STATE_DIR", "/var/lib/microduck-agent"))
RUN_DIR = Path(os.environ.get("MICRODUCK_AGENT_RUN_DIR", "/run/microduck-agent"))

CONFIG_FILE = CONFIG_DIR / "config.json"
ARMING_FILE = STATE_DIR / "arming.json"
STATE_FILE = STATE_DIR / "state.json"
AUDIT_FILE = STATE_DIR / "audit.log"
PID_FILE = RUN_DIR / "microduck-agent.pid"

DEFAULT_SERVER_URL = "https://microduck.20231114.xyz"
POLL_PATH = "/api/agent/v1/poll"


class ConfigError(RuntimeError):
    """The agent is not configured, or configured in a way that cannot work."""


@dataclass(frozen=True)
class Settings:
    """Everything the agent needs to talk to the site."""

    server_url: str
    token: str
    robot_id: str
    robot_name: str
    poll_path: str = POLL_PATH
    heartbeat_interval_s: float = 30.0
    #: How stale the list of installed policies may get before it is read
    #: again. It is refreshed the moment the agent changes it.
    policies_ttl_s: float = 300.0
    command_max_skew_s: float = 60.0
    poll_hold_s: float = 25.0
    poll_backoff_max_s: float = 5.0
    #: Per-robot rate limits, mirroring the server's.
    rate_read_per_min: int = 60
    rate_prepare_per_min: int = 10
    rate_actuate_per_min: int = 6
    #: Whether the agent may write to the robot's user config layer.
    #:
    #: The agent writes at most two keys — `policy.allow_community` and
    #: `policy.ground_pick_period` — and only when a policy needs them, and
    #: only into `/var/lib/robot/robotd.toml`, which is the file upstream
    #: intends the owner to write. The base config is never touched.
    #:
    #: Turn it off and the agent refuses those installs with the owner's
    #: manual step instead, which is the same thing the site's own install
    #: script does.
    allow_config_writes: bool = True

    @property
    def api_root(self) -> str:
        return f"{self.server_url.rstrip('/')}/api/agent/v1"


def load_settings(path: Path | None = None) -> Settings:
    """Read the config, or explain exactly what is missing."""
    path = path or CONFIG_FILE
    if not path.exists():
        raise ConfigError(
            f"{path} does not exist.\n"
            "The agent needs a server URL and the token the website gave you.\n"
            "Run the installer's configuration step, or write:\n"
            '  {"server_url": "...", "token": "...", "robot_id": "...", "robot_name": "..."}'
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{path} is not readable JSON: {exc}") from exc

    missing = [k for k in ("server_url", "token", "robot_id") if not raw.get(k)]
    if missing:
        raise ConfigError(f"{path} is missing {', '.join(missing)}")
    server_url = str(raw["server_url"])
    if not server_url.startswith("https://"):
        raise ConfigError(
            "server_url must be https://. The agent holds a credential for your robot; "
            "it does not send it in the clear."
        )
    known = {
        "server_url",
        "token",
        "robot_id",
        "robot_name",
        "poll_path",
        "heartbeat_interval_s",
        "policies_ttl_s",
        "command_max_skew_s",
        "poll_hold_s",
        "poll_backoff_max_s",
        "rate_read_per_min",
        "rate_prepare_per_min",
        "rate_actuate_per_min",
        "allow_config_writes",
    }
    unknown = set(raw) - known
    if unknown:
        raise ConfigError(f"{path} has unknown keys: {', '.join(sorted(unknown))}")
    return Settings(
        server_url=server_url,
        token=str(raw["token"]),
        robot_id=str(raw["robot_id"]),
        robot_name=str(raw.get("robot_name") or raw["robot_id"]),
        poll_path=str(raw.get("poll_path") or POLL_PATH),
        heartbeat_interval_s=float(raw.get("heartbeat_interval_s", 30.0)),
        policies_ttl_s=float(raw.get("policies_ttl_s", 300.0)),
        command_max_skew_s=float(raw.get("command_max_skew_s", 60.0)),
        poll_hold_s=float(raw.get("poll_hold_s", 25.0)),
        poll_backoff_max_s=float(raw.get("poll_backoff_max_s", 5.0)),
        rate_read_per_min=int(raw.get("rate_read_per_min", 60)),
        rate_prepare_per_min=int(raw.get("rate_prepare_per_min", 10)),
        rate_actuate_per_min=int(raw.get("rate_actuate_per_min", 6)),
        allow_config_writes=bool(raw.get("allow_config_writes", True)),
    )


def write_settings(
    path: Path,
    *,
    server_url: str,
    token: str,
    robot_id: str,
    robot_name: str | None = None,
    allow_config_writes: bool = True,
) -> None:
    """Write the config, with the token's file mode tight."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "server_url": server_url,
                "token": token,
                "robot_id": robot_id,
                "robot_name": robot_name or robot_id,
                "allow_config_writes": allow_config_writes,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    try:
        path.chmod(0o600)
    except OSError:
        pass
