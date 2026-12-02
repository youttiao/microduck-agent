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

**One install per class.** The commands are built the way the website builds
them and then handed to the website's own ``queue_command``, so they pass
through the same validation production does. That is the point: a test whose
command shape has drifted from the site's is a test that passes while the
real thing is broken — which is exactly how the class-c slot bug survived a
green test suite.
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

#: One install per class, in the shape the website sends them.
#:
#: The period for the class-c policy is a **string** here, because the site
#: sends the manifest's exact digits as text — its own instructions say to
#: copy the number without changing a character. The site's validation turns
#: it into a number on the way in, and the agent has to accept either.
#: class, args, and the line the period should end up as in the robot's
#: config — `None` for the installs that carry no period.
INSTALLS = [
    ("a", {"name": "cmu43-walk", "repo": "youttiao/microduck-cmu43-walk", "class": "a"}, None),
    ("b", {"name": "cmu43-gait", "repo": "youttiao/microduck-cmu43-gait", "class": "b"}, None),
    # A gait that says which slot it goes in. The website sends the slot a
    # gait belongs to — "walk", "stand", a kick, a roll — and the agent has
    # to honour it rather than put every gait in the walking slot.
    ("b", {"name": "cmu43-stand", "repo": "youttiao/microduck-cmu43-stand", "class": "b",
           "slot": "stand"}, None),
    (
        "c",
        {
            "name": "cmu43-pick",
            "repo": "youttiao/microduck-cmu43-pick",
            "class": "c",
            "period_s": "13.457143",
            "slot": "ground_pick",
        },
        "ground_pick_period = 13.457143",
    ),
    # A whole number of seconds. The manifest can say `"period_s": 13`, and
    # the key is declared as a float — so the literal that lands in the
    # robot's config has to read back as a float and not as an integer.
    (
        "c",
        {
            "name": "cmu43-pick-whole",
            "repo": "youttiao/microduck-cmu43-pick-whole",
            "class": "c",
            "period_s": "13",
            "slot": "ground_pick",
        },
        "ground_pick_period = 13.0",
    ),
    ("s", {"name": "cmu43-sit", "repo": "youttiao/microduck-cmu43-sit", "class": "s"}, None),
]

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
    os.environ["FAKE_ROBOTCTL_LOG"] = str(work / "calls.log")
    os.environ["FAKE_ROBOTCTL_SNAPSHOT"] = str(work / "snapshots.jsonl")
    (work / "state.json").write_text(json.dumps({"skills": ["polite-bow"]}))

    # ── a robot on the site, with a token ──────────────────────────────────
    token = os.environ.get("MD_SITE_TOKEN") or site_agent.new_token()
    site_db.robot_put(ROBOT_ID, site_agent.token_hash(token), name="e2e-duck")

    # ── the commands, built the way the site builds them ───────────────────
    #
    # One at a time, on purpose. The site's poll hands over one command per
    # poll, so queueing them all at once would depend on how the site
    # handles a queue of more than one — which is the site's business and
    # not this test's. What this test is about is the SHAPE of each command:
    # every class the site can send, built by the site's own code.
    print(f"{len(INSTALLS)} installs to try, one per class")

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
    # The fake reads the same two files the daemon reads, so its snapshot of
    # the config is the real merged view.
    os.environ["FAKE_ROBOTCTL_BASE"] = str(base)
    os.environ["FAKE_ROBOTCTL_USER"] = str(work / "lib" / "robotd.toml")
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

    print("poll and execute")
    seq = 1
    for klass, args, period_line in INSTALLS:
        command = site_agent.queue_command(ROBOT_ID, "policy.install", args)
        site_db.command_insert(command)

        response = client.poll(agent._state(), seq)
        seq += 1
        check(f"the class-{klass} poll succeeds", response.ok, f"status {response.status}")
        commands = response.body.get("commands") or []
        check(
            f"the class-{klass} install is handed over",
            len(commands) == 1,
            str(response.body),
        )
        if not commands:
            continue
        envelope = commands[0]
        check(
            f"the class-{klass} envelope has the fields the agent expects",
            all(
                k in envelope
                for k in ("id", "op", "args", "issued_at", "expires_at", "nonce")
            ),
            str(envelope),
        )
        agent._execute(envelope)

        row = site_db.command_get(command["command_id"])
        check(f"the class-{klass} install was recorded", row is not None, "no row")
        if row is None:
            continue
        check(f"the class-{klass} install is ok", row.get("status") == "ok", str(row))
        check(
            f"the class-{klass} result carries the op",
            row.get("op") == "policy.install",
            str(row),
        )
        if period_line:
            owner_layer = work / "lib" / "robotd.toml"
            text = owner_layer.read_text(encoding="utf-8") if owner_layer.exists() else ""
            check(
                f"the class-{klass} period landed as {period_line!r}",
                period_line in text,
                text,
            )

    print("what the agent ran")
    calls = [
        json.loads(line)
        for line in Path(os.environ["FAKE_ROBOTCTL_LOG"]).read_text(encoding="utf-8").splitlines()
    ]
    check(
        "a class-b gait went into the walk slot",
        ["policy", "load", "walk", "youttiao/microduck-cmu43-gait"] in calls,
        str(calls),
    )
    check(
        "a class-c phase policy went into the ground_pick slot",
        ["policy", "load", "ground_pick", "youttiao/microduck-cmu43-pick"] in calls,
        str(calls),
    )
    check(
        "a gait that named its slot went into that slot",
        ["policy", "load", "stand", "youttiao/microduck-cmu43-stand"] in calls,
        str(calls),
    )
    check(
        "a class-a policy was added as a skill",
        ["policy", "add", "cmu43-walk", "youttiao/microduck-cmu43-walk"] in calls,
        str(calls),
    )

    print("the robot's own config")
    written = work / "lib" / "robotd.toml"
    text = written.read_text(encoding="utf-8") if written.exists() else ""
    check(
        "the phase period was written into the owner layer",
        "ground_pick_period" in text,
        text,
    )
    check(
        "the owner layer was the only thing written",
        "walk = " in base.read_text(encoding="utf-8")
        and "ground_pick_period" not in base.read_text(encoding="utf-8"),
        base.read_text(encoding="utf-8"),
    )

    print("the order of the phase install")
    # The period is written **after** the policy is loaded, so an install
    # that fails leaves the robot exactly as it was. A log of commands
    # cannot show that; the fake's snapshot of the config at the moment of
    # the load can.
    snapshots = []
    snap_path = work / "snapshots.jsonl"
    if snap_path.exists():
        snapshots = [
            json.loads(line)
            for line in snap_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    loads = [s for s in snapshots if s["argv"][:2] == ["policy", "load"]]
    check("a policy was loaded", bool(loads), str(snapshots))
    ground = [s for s in loads if s["argv"][2] == "ground_pick"]
    check("the phase policy was loaded", bool(ground), str(loads))
    if ground:
        # The first one. Later phase loads see a period already in the file,
        # from the first phase install — which is the point of the order:
        # the period goes in *after* the policy, never before it.
        check(
            "the period was not in the file when the phase policy was loaded",
            "policy.ground_pick_period" not in ground[0]["config"],
            str(ground[0]["config"]),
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
        names = {p.get("name") for p in stored if isinstance(p, dict)}
        check(
            "the site can see what the duck has installed",
            {"ground_pick", "walk", "sitstand"} <= names,
            str(stored),
        )
        check(
            "the site can see where each of them came from",
            any(
                isinstance(p, dict)
                and str(p.get("repo") or "").startswith("youttiao/")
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
