"""Reading the robot's configuration, without writing it.

`robotctl configure --list --json` prints what the robot changes from its
defaults. That is the only read path, and it is read-only — the same command
with `--json` but without `--list` is a usage error, because `--json` requires
`--list`.

The exact JSON shape is upstream's, so the reader is tolerant: it accepts a
list of `{key, value}` entries, a list of `{name, value}` entries, or a flat
object, and it matches a key by its last dotted component so `policy.
allow_community` and `allow_community` both resolve.
"""

from __future__ import annotations

import json
from typing import Any, Callable

from . import executor as executor_module


def read_config(run=None) -> dict[str, Any] | None:
    """The robot's config, as a flat mapping of key -> value.

    `None` means **the listing could not be read** — the command failed, or
    said something that is not JSON. That is not the same as an empty
    listing, which is what a robot that has never been configured says, and
    which is perfectly readable. A caller that treats "unreadable" as "empty"
    would refuse every install on a stock robot.
    """
    run = run or executor_module.run
    outcome = run(["robotctl", "configure", "--list", "--json"], timeout=30.0)
    if outcome.status != "ok":
        return None
    return parse_config(outcome.stdout)


def parse_config(text: str) -> dict[str, Any] | None:
    """Turn the listing into a flat mapping.

    An empty mapping means "the robot changes nothing from its defaults".
    `None` means the listing was not readable at all.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return None
    entries: list[Any]
    if isinstance(data, list):
        entries = data
    elif isinstance(data, dict):
        nested = data.get("keys") or data.get("settings") or data.get("values")
        if isinstance(nested, list):
            entries = nested
        else:
            entries = [{"key": k, "value": v} for k, v in data.items()]
    else:
        return None

    out: dict[str, Any] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or entry.get("name") or entry.get("path") or "")
        if not key:
            continue
        out[key] = entry.get("value")
        # Also index by the last component, so a caller can ask for
        # "allow_community" without knowing the section it lives in.
        out.setdefault(key.split(".")[-1], entry.get("value"))
    return out


def lookup(config: dict[str, Any], key: str) -> Any:
    """One key, by full dotted path or by its last component."""
    if key in config:
        return config[key]
    return config.get(key.split(".")[-1])


def as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def ground_pick_period(config: dict[str, Any]) -> float | None:
    """The period the robot will drive a phase at, if it has been told.

    `None` means "the robot is using its own default", which for a stock
    robot is the OFFICIAL ground pick's rate — not ours.
    """
    return as_float(lookup(config, "policy.ground_pick_period"))


def allow_community(config: dict[str, Any]) -> bool | None:
    """Whether the robot accepts policies from outside pollen-robotics.

    `None` means we could not tell. Every repo we publish is a third-party
    repo, so the daemon refuses them unless this is on.
    """
    value = lookup(config, "policy.allow_community")
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "on", "yes", "1")
    return None
