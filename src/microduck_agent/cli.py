"""``microduck-agent`` — the thing that runs on the duck.

    microduck-agent run          # the loop (this is what systemd runs)
    microduck-agent arm --minutes 10
    microduck-agent disarm
    microduck-agent status
    microduck-agent doctor        # is everything in place?
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import executor as executor_module
from . import ipc, userlayer
from .arming import Arming, NonceMemory
from .client import Client
from .runner import Agent
from .settings import (
    AUDIT_FILE,
    CONFIG_FILE,
    PID_FILE,
    Settings,
    load_settings,
    write_settings,
)


def _cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    client = Client(settings)
    agent = Agent(settings, client, Arming(), NonceMemory())
    _write_pid()
    try:
        return agent.run_forever()
    finally:
        _remove_pid()


def _cmd_arm(args: argparse.Namespace) -> int:
    arming = Arming()
    if args.status:
        remaining = arming.remaining()
        print("armed" if remaining > 0 else "not armed")
        if remaining > 0:
            print(f"  {remaining / 60:.1f} minutes left")
        return 0
    if args.minutes is None:
        print("give --minutes N (or --status, or --disarm)", file=sys.stderr)
        return 2
    deadline = arming.arm(args.minutes)
    print(f"armed until {time.strftime('%H:%M:%S', time.localtime(deadline))} "
          f"({args.minutes:.0f} minutes)")
    print("The website can see that this is armed. It cannot arm it, and it cannot extend it.")
    return 0


def _cmd_disarm(_args: argparse.Namespace) -> int:
    Arming().disarm()
    print("disarmed")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    arming = Arming()
    remaining = arming.remaining()
    status = {
        "armed": remaining > 0,
        "armed_remaining_s": round(remaining, 1),
        "config_present": CONFIG_FILE.exists(),
        "audit_present": AUDIT_FILE.exists(),
        "pid_present": PID_FILE.exists(),
    }
    if args.json:
        print(json.dumps(status, indent=2))
    else:
        for key, value in status.items():
            print(f"{key:22s} {value}")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Everything that could stop this from working, in one place."""
    problems: list[str] = []
    notes: list[str] = []

    version = sys.version_info
    if version < (3, 8):
        problems.append(f"python {version.major}.{version.minor} is too old; 3.8+ is required")
    else:
        notes.append(f"python {version.major}.{version.minor}.{version.micro}")

    robotctl = executor_module.robotctl_path()
    if robotctl is None:
        problems.append("robotctl not found — is the daemon release installed on this robot?")
    else:
        notes.append(f"robotctl: {robotctl}")

    if not CONFIG_FILE.exists():
        problems.append(f"{CONFIG_FILE} is missing — the agent has not been configured")
    else:
        try:
            settings = load_settings()
            notes.append(f"site: {settings.server_url}")
            notes.append(f"robot: {settings.robot_name} ({settings.robot_id})")
        except Exception as exc:  # noqa: BLE001 - the doctor reports, it does not raise
            problems.append(f"{CONFIG_FILE} is not usable: {exc}")

    # The daemon refuses every third-party repo unless this is on. The agent
    # can turn it on itself, or it can print the owner's manual step — which
    # one it will do is the owner's decision, made at configure time.
    settings = None
    try:
        settings = load_settings()
    except Exception:  # noqa: BLE001 - the doctor reports, it does not raise
        settings = None

    try:
        outcome = executor_module.run(
            ["robotctl", "configure", "--list", "--json"], timeout=30.0
        )
        if outcome.status != "ok":
            problems.append(f"could not read the robot's config: {outcome.stderr.strip()[:200]}")
        else:
            allowed = _allow_community(outcome.stdout)
            if allowed is True:
                notes.append("policy.allow_community: true")
            elif settings is not None and settings.allow_config_writes:
                notes.append(
                    "policy.allow_community: off — the agent will turn it on when a "
                    "policy needs it"
                )
            else:
                problems.append(
                    "policy.allow_community is false — every policy we publish is a "
                    "third-party repo and the daemon refuses those. Turn it on:\n"
                    "    sudo robotctl configure      # [policy] allow_community = true\n"
                    "  (`configure` is a TUI: it needs a terminal, and it says what to "
                    "restart — nothing, for this key)\n"
                    "  or, without a terminal: "
                    "sudo microduck-agent config --key policy.allow_community --value true"
                )
    except OSError as exc:
        problems.append(f"could not run robotctl: {exc}")

    if settings is not None:
        notes.append(
            "config writes: "
            + ("allowed (policy.allow_community, policy.ground_pick_period)"
               if settings.allow_config_writes
               else "not allowed — the agent prints the step instead")
        )

    # The daemon re-reads [policy] only when it is told to, and only the agent
    # tells it to. If the socket is not there, the phase policies will not be
    # driven at the right rate.
    socket_path = ipc.SOCKET_PATH
    if socket_path.exists():
        notes.append(f"robotd socket: {socket_path}")
    else:
        problems.append(
            f"{socket_path} does not exist — robotd is not running, or is on another "
            "machine. A phase policy would install but be driven at the wrong rate."
        )

    print("microduck-agent doctor")
    for note in notes:
        print(f"  ok      {note}")
    for problem in problems:
        print(f"  PROBLEM {problem}")
    if problems:
        print(f"\n{len(problems)} problem(s).")
        return 1
    print("\nEverything is in place.")
    return 0


def _cmd_configure(args: argparse.Namespace) -> int:
    write_settings(
        args.config,
        server_url=args.server_url,
        token=args.token,
        robot_id=args.robot_id,
        robot_name=args.robot_name,
        allow_config_writes=args.allow_config_writes,
    )
    print(f"wrote {args.config}")
    if args.allow_config_writes:
        print(
            "The agent may put two keys in this robot's user config when a policy "
            "needs them: policy.allow_community and policy.ground_pick_period. "
            "The base config is never touched. Turn it off with "
            "`microduck-agent configure --no-allow-config-writes ...`."
        )
    else:
        print(
            "The agent will not change this robot's config. When a policy needs a "
            "setting it does not have, it will tell you the line to add by hand."
        )
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    """Read and write the two keys the agent owns, without a terminal UI.

    `robotctl configure` is a full-screen editor that refuses to run without
    a TTY. This is the same edit, non-interactively, through the same
    validated write path — for the two keys that are safe to change.
    """
    writer = userlayer.ConfigWriter()
    if args.key is None:
        for key in sorted(userlayer.WRITABLE):
            found, value = writer.effective(key)
            shown = value if found else userlayer.DEFAULTS.get(key)
            if shown is None:
                shown = "(unset)"
            print(f"{key:32s} {shown}")
        print()
        print(f"base  {writer.base_path}")
        print(f"user  {writer.user_path}")
        print(
            "\nThe listing the daemon gives is the merged view of the two layers; "
            "the value above is the merged value too."
        )
        return 0

    if args.key not in userlayer.WRITABLE:
        print(
            f"{args.key} is not a key this agent writes.\n"
            f"It writes: {', '.join(sorted(userlayer.WRITABLE))}",
            file=sys.stderr,
        )
        return 2
    if args.value is None:
        print("give a value (or leave the key off to show the current one)", file=sys.stderr)
        return 2

    kind = userlayer.WRITABLE[args.key]
    if kind == "bool":
        value = args.value.strip().lower() in ("true", "on", "yes", "1")
    else:
        try:
            value = float(args.value)
        except ValueError:
            print(f"{args.value!r} is not a number of seconds", file=sys.stderr)
            return 2

    try:
        change = writer.ensure(args.key, value)
    except userlayer.ConfigError as exc:
        print(f"could not write {args.key}: {exc}", file=sys.stderr)
        return 1
    if change.error:
        print(f"could not write {args.key}: {change.error}", file=sys.stderr)
        return 1
    if not change.changed:
        print(f"{args.key} is already {value!r}")
        return 0
    previous = change.previous if change.previous is not None else "(unset)"
    print(f"{args.key} is now {value!r} (it was {previous})")
    print(f"written to {writer.user_path}")
    if args.key == "policy.ground_pick_period":
        # robotd reads [policy] once at startup and then only when it is told
        # to, so the file being right is not the daemon's memory being right.
        # A reload is the way to say so: a restart would cut motor control.
        print("robotd only re-reads [policy] when it is told to. Telling it to:")
        try:
            from microduck_agent import ipc

            ipc.reload_policies()
            print("  robotd re-read its config — the new period is live now.")
        except Exception as exc:  # noqa: BLE001 - any failure means the same thing here
            print(
                f"  robotd did not answer ({exc}) — it will read the file at its next "
                "start, or run:\n"
                "    sudo systemctl restart robotd\n"
                "  (a restart cuts motor control; the reload above does not)"
            )
    return 0


def _allow_community(listing: str) -> bool | None:
    """Read `policy.allow_community` out of `configure --list --json`.

    The exact JSON shape is upstream's, so this looks for the key in a couple
    of plausible places rather than assuming one.
    """
    try:
        data = json.loads(listing)
    except ValueError:
        return None
    entries = data if isinstance(data, list) else data.get("keys") or data.get("settings") or []
    if isinstance(entries, dict):
        entries = [{"key": k, "value": v} for k, v in entries.items()]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or entry.get("name") or "")
        if key.split(".")[-1] == "allow_community" or key == "policy.allow_community":
            value = entry.get("value")
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.lower() in ("true", "on", "yes", "1")
    return None


def _write_pid() -> None:
    try:
        PID_FILE.parent.mkdir(parents=True, exist_ok=True)
        PID_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass


def _remove_pid() -> None:
    try:
        PID_FILE.unlink(missing_ok=True)
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="microduck-agent", description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="the config file")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="the poll loop (systemd runs this)")
    run.set_defaults(func=_cmd_run)

    arm = sub.add_parser("arm", help="open the local arming window")
    arm.add_argument("--minutes", type=float, default=None)
    arm.add_argument("--status", action="store_true", help="how much is left")
    arm.set_defaults(func=_cmd_arm)

    disarm = sub.add_parser("disarm", help="close the arming window now")
    disarm.set_defaults(func=_cmd_disarm)

    status = sub.add_parser("status", help="what the agent knows about itself")
    status.add_argument("--json", action="store_true")
    status.set_defaults(func=_cmd_status)

    doctor = sub.add_parser("doctor", help="check everything that could stop this")
    doctor.set_defaults(func=_cmd_doctor)

    configure = sub.add_parser("configure", help="write the config file")
    configure.add_argument("--server-url", required=True)
    configure.add_argument("--token", required=True)
    configure.add_argument("--robot-id", required=True)
    configure.add_argument("--robot-name", default=None)
    configure.add_argument(
        "--allow-config-writes",
        dest="allow_config_writes",
        action="store_true",
        default=True,
        help="let the agent set the two policy keys it needs (the default)",
    )
    configure.add_argument(
        "--no-allow-config-writes",
        dest="allow_config_writes",
        action="store_false",
        help="never change the robot's config; the agent prints the step instead",
    )
    configure.set_defaults(func=_cmd_configure)

    config = sub.add_parser(
        "config", help="read or set the two policy keys the agent owns"
    )
    config.add_argument("--key", default=None, choices=sorted(userlayer.WRITABLE) + [None])
    config.add_argument("--value", default=None)
    config.set_defaults(func=_cmd_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
