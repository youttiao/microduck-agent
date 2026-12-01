#!/usr/bin/env python3
"""The two halves, together.

Everything else in this repo tests the agent against a fake robot and a fake
site. This runs the **real** agent — the real HTTPS client, the real register
/ poll / result / heartbeat exchange — against the **real** website, and
checks that what the website recorded is what the agent did.

The robot is still fake (``tests/fixtures/fake_robotctl``), because there is
no duck here. Everything between the agent and the website is real.

    MD_PLATFORM=/path/to/microduck-platform \\
    MD_SITE_BASE=https://localhost:8791 \\
    MD_SITE_TOKEN=... \\
        python3 tools/e2e_against_site.py

or, to have it mint its own throwaway robot in the site's database:

    MD_PLATFORM=... MD_SITE_BASE=... python3 tools/e2e_against_site.py

The site's database must be the same one the server is using (``DB_PATH``),
because that is where the result lands and where the check reads it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

PLATFORM = os.environ.get("MD_PLATFORM", "")
if PLATFORM:
    sys.path.insert(0, PLATFORM)

from microduck_agent import userlayer  # noqa: E402
from microduck_agent.arming import Arming, NonceMemory  # noqa: E402
from microduck_agent.client import Client  # noqa: E402
from microduck_agent.runner import Agent  # noqa: E402
from microduck_agent.settings import Settings  # noqa: E402

BASE = os.environ.get("MD_SITE_BASE", "https://localhost:8791")
ROBOT_ID = os.environ.get("MD_ROBOT_ID", "e2e-duck")

passed = 0
failed = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    if ok:
        passed += 1
        print(f"  ✔ {name}")
    else:
        failed += 1
        print(f"  ✘ {name}  {detail}")


def _listing(writer: userlayer.ConfigWriter) -> dict:
    """What `robotctl configure --list --json` would say: the divergent keys."""
    listing = {}
    for key in userlayer.WRITABLE:
        found, value = writer.user_of(key)
        if not found:
            continue
        base_found, base_value = writer.base_of(key)
        default = base_value if base_found else userlayer.DEFAULTS.get(key)
        if value != default:
            listing[key] = value
    return listing


def main() -> int:
    if not PLATFORM:
        print("set MD_PLATFORM to the microduck-platform checkout", file=sys.stderr)
        return 2
    try:
        from app import agent as site_agent, db as site_db
    except ImportError as exc:
        print(f"cannot import the site's modules: {exc}", file=sys.stderr)
        return 2

    work = Path(tempfile.mkdtemp(prefix="microduck-e2e-"))
    try:
        return run(work, site_agent, site_db)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(work: Path, site_agent, site_db) -> int:
    # ── the fake robot, on PATH ────────────────────────────────────────────
    bindir = work / "bin"
    bindir.mkdir(parents=True)
    robotctl = bindir / "robotctl"
    robotctl.write_text((ROOT / "tests" / "fixtures" / "fake_robotctl").read_text())
    robotctl.chmod(0o755)
    os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
    os.environ["FAKE_ROBOTCTL_STATE"] = str(work / "state.json")
    (work / "state.json").write_text(json.dumps({"skills": ["polite-bow"]}))

    # ── a robot on the site, with a token ──────────────────────────────────
    token = os.environ.get("MD_SITE_TOKEN") or site_agent.new_token()
    site_db.robot_put(ROBOT_ID, site_agent.token_hash(token), name="e2e-duck")

    # ── a command waiting for it ───────────────────────────────────────────
    # The args here are **the shape the site actually sends**, not a shape we
    # invented: `owner_install` builds a class-c install as
    #   {name, repo, class, period_s, slot}
    # with the slot computed from the class. An earlier version of this test
    # left the slot out — and then it passed while the production shape was
    # broken (the agent used to refuse a class-c install for carrying a slot
    # at all, so every class-c install was refused).
    command = site_agent.queue_command(
        ROBOT_ID,
        "policy.install",
        {
            "class": "c",
            "repo": "youttiao/microduck-cmu43-pick",
            # The site requires a name on every install. The agent uses it only
            # for class a — a class-c policy goes into its slot, not under a
            # name — so this one is carried and ignored.
            "name": "cmu43-pick",
            "period_s": 13.457143,
            # The site's own `owner_install` sends this. It is the right slot
            # for a class-c policy, so the agent must accept it.
            "slot": "ground_pick",
        },
    )
    site_db.command_insert(command)
    print(f"queued command {command['command_id']} for {ROBOT_ID}")

    # ── the real agent ─────────────────────────────────────────────────────
    settings = Settings(
        server_url=BASE,
        token=token,
        robot_id=ROBOT_ID,
        robot_name="e2e-duck",
        heartbeat_interval_s=0.0,
        command_max_skew_s=60.0,
    )
    client = Client(settings)
    # The agent writes the robot's owner config layer, and on a real robot
    # that is /var/lib/robot/robotd.toml. Here it is a directory in the
    # temporary tree, because a test that wrote there would be a test that
    # changes the machine it runs on.
    base = work / "etc" / "robotd.toml"
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_text(
        "# The image's file. The agent never writes here.\n"
        "[policy]\n"
        'walk = "pollen-robotics/microduck-policies"\n',
        encoding="utf-8",
    )
    writer = userlayer.ConfigWriter(
        base_path=base,
        user_path=work / "lib" / "robotd.toml",
        lock_path=work / "lib" / "robotd.toml.lock",
    )
    agent = Agent(
        settings,
        client,
        Arming(work / "arming.json"),
        NonceMemory(work / "nonces.json"),
        config_reader=lambda: _listing(writer),
        config_writer=writer,
    )

    print("register")
    check("the agent registers", agent._register(), "the site refused the token")
    check("the site gave back an agent_id", bool(client.agent_id), "no agent_id")

    print("poll")
    response = client.poll(agent._state(), 1)
    check("the poll succeeds", response.ok, f"status {response.status}")
    commands = response.body.get("commands") or []
    check("the queued command is handed over", len(commands) == 1, str(response.body))
    if commands:
        envelope = commands[0]
        check(
            "the envelope has the fields the agent expects",
            all(k in envelope for k in ("id", "op", "args", "issued_at", "expires_at", "nonce")),
            str(envelope),
        )
        check(
            "the period keeps its exact digits",
            envelope.get("args", {}).get("period_s") == 13.457143,
            str(envelope.get("args")),
        )

        print("execute")
        agent._execute(envelope)

        print("result")
        row = site_db.command_get(envelope["id"])
        check("the site recorded the result", row is not None, "no row")
        if row is not None:
            check("the result is ok", row.get("status") == "ok", str(row))
            check("the result carries the op", row.get("op") == "policy.install", str(row))
            # There is no robotd on this machine, so the agent could not tell
            # the daemon to re-read its config — and it says so in a note
            # rather than pretending. The site must carry that note.
            check(
                "the note about the reload is kept",
                row.get("note") is not None and "robotd" in str(row.get("note")),
                str(row.get("note")),
            )
        else:
            check("the result carries the op", False, "no row")

        print("the robot's own config")
        written = (work / "lib" / "robotd.toml")
        text = written.read_text(encoding="utf-8") if written.exists() else ""
        check(
            "the phase period was written into the owner layer",
            "ground_pick_period = 13.457143" in text,
            text,
        )
        check(
            "the owner layer was the only thing written",
            "walk = " in base.read_text(encoding="utf-8") and "ground_pick_period" not in base.read_text(encoding="utf-8"),
            base.read_text(encoding="utf-8"),
        )

    print("heartbeat")
    agent._maybe_heartbeat()
    time.sleep(0.2)
    robot = site_db.robot_get(ROBOT_ID)
    check("the site saw the robot", robot is not None, "no robot row")
    if robot is not None:
        stored = robot.get("policies")
        if isinstance(stored, str):
            try:
                stored = json.loads(stored)
            except ValueError:
                stored = []
        stored = stored or []
        check(
            "the site can see what the duck has installed",
            any(
                isinstance(p, dict) and p.get("name") == "ground_pick" for p in stored
            ),
            str(stored),
        )
        check(
            "the site can see where it came from",
            any(
                isinstance(p, dict)
                and p.get("repo") == "youttiao/microduck-cmu43-pick"
                for p in stored
            ),
            str(stored),
        )

    print("cleanup")
    if hasattr(site_db, "robot_delete"):
        try:
            site_db.robot_delete(ROBOT_ID)
        except Exception:  # noqa: BLE001 - cleanup is best-effort
            pass
        check("the throwaway robot is gone", site_db.robot_get(ROBOT_ID) is None, "still there")
    else:
        print("  · this site's db has no robot_delete; the row stays in the database it was given")

    print()
    print(f"{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
