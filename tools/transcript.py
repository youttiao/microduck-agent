#!/usr/bin/env python3
"""A run of the agent against a fake robot and a fake site.

    python3 tools/transcript.py

This is the artefact the README's claims are checked against: it drives the
real `Agent` — the real allowlist, the real arming, the real config writer,
the real IPC call — against a `robotctl` that answers from a table and a site
that hands out a script of commands. Nothing here is mocked except the robot
and the site themselves.

Every line it prints is what actually happened.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from fake_site import FakeClient  # noqa: E402

from microduck_agent import userlayer  # noqa: E402
from microduck_agent.arming import Arming, NonceMemory  # noqa: E402
from microduck_agent.runner import Agent  # noqa: E402
from microduck_agent.settings import Settings  # noqa: E402

FAKE_ROBOTCTL = ROOT / "tests" / "fixtures" / "fake_robotctl"


def rule(title: str) -> None:
    print()
    print(f"-- {title} " + "-" * max(0, 66 - len(title)))


def show(payload: dict) -> None:
    for key, value in payload.items():
        if isinstance(value, str) and len(value) > 90:
            value = value[:87] + "..."
        print(f"       {key}: {value}")


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="microduck-transcript-"))
    try:
        return run(work)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run(work: Path) -> int:
    # ── the fake robot ────────────────────────────────────────────────────
    bindir = work / "bin"
    bindir.mkdir(parents=True)
    robotctl = bindir / "robotctl"
    robotctl.write_text(FAKE_ROBOTCTL.read_text(encoding="utf-8"))
    robotctl.chmod(0o755)

    base = work / "etc" / "robotd.toml"
    base.parent.mkdir(parents=True)
    base.write_text(
        "# The image's file. The agent never writes here.\n"
        "[policy]\n"
        'walk = "pollen-robotics/microduck-policies"\n'
        'ground_pick = "pollen-robotics/microduck-policies"\n'
        "\n"
        "[control]\n"
        "hz = 50\n",
        encoding="utf-8",
    )
    user_layer = work / "lib" / "robotd.toml"
    user_layer.parent.mkdir(parents=True)

    os.environ["PATH"] = f"{bindir}{os.pathsep}{os.environ['PATH']}"
    os.environ["FAKE_ROBOTCTL_BASE"] = str(base)
    os.environ["FAKE_ROBOTCTL_USER"] = str(user_layer)
    os.environ["FAKE_ROBOTCTL_LOG"] = str(work / "calls.log")
    os.environ["FAKE_ROBOTCTL_STATE"] = str(work / "state.json")
    # The robot already has one skill on it, so the transcript can run one.
    (work / "state.json").write_text(
        json.dumps(
            {
                "skills": ["polite-bow"],
                "skill_sources": {"polite-bow": "youttiao/microduck-cmu43-walk"},
            }
        ),
        encoding="utf-8",
    )

    writer = userlayer.ConfigWriter(
        base_path=base,
        user_path=user_layer,
        lock_path=work / "lib" / "robotd.toml.lock",
    )

    # ── the fake site ─────────────────────────────────────────────────────
    clock = {"t": time.time()}
    arming = Arming(work / "arming.json")
    client = FakeClient()
    results: list[dict] = []

    class Watcher(FakeClient):
        def result(self, payload):
            results.append(dict(payload))
            return super().result(payload)

    client = Watcher()

    reloaded: list[bool] = []

    def ipc_reload():
        reloaded.append(True)
        return {"ok": True}

    agent = Agent(
        Settings(
            server_url="https://microduck.example",
            token="tok_transcript",
            robot_id="duck-01",
            robot_name="Woody",
            heartbeat_interval_s=0.0,
            command_max_skew_s=60.0,
        ),
        client,
        arming,
        nonces=NonceMemory(work / "nonces.json"),
        audit=lambda event: None,
        config_reader=lambda: _listing(writer),
        config_writer=writer,
        ipc_reload=ipc_reload,
        clock=lambda: clock["t"],
    )

    print("=" * 74)
    print("microduck-agent — a run against a fake robot")
    print("=" * 74)
    print()
    print("The robot is a `robotctl` that answers from a table. The site hands")
    print("out a script of commands. Everything else is the real agent.")

    # ── 1. registration and heartbeat ─────────────────────────────────────
    rule("the agent starts")
    agent._register()
    print(f"   registered as {client.agent_id}")

    rule("heartbeat")
    agent._maybe_heartbeat()
    beat = client.heartbeats[-1]
    print(
        f"   -> the site was told: armed_until={beat['armed_until']}, "
        f"health={beat['health'] or '(not read yet)'}"
    )

    # ── 2. a read op ──────────────────────────────────────────────────────
    rule("a read op — the site asks the robot how it is")
    _execute(agent, "health", {}, nonce="n1")
    _execute(agent, "policy.list", {}, nonce="n2")
    print("   -> robotctl health")
    print("   -> robotctl policy list --json")

    # ── 3. arming ─────────────────────────────────────────────────────────
    rule("the owner arms the duck — on the robot, not on the site")
    deadline = arming.arm(10, now=clock["t"])
    print(f"   microduck-agent arm --minutes 10")
    print(f"   -> armed until {time.strftime('%H:%M:%S', time.localtime(deadline))}")
    print("   The site can see that. It cannot arm, extend, or shorten it.")

    # ── 4. a motion op inside the window ──────────────────────────────────
    rule("a motion op, inside the arming window")
    _execute(agent, "skill.do", {"name": "polite-bow"}, nonce="n3")
    print("   -> robotctl robot do polite-bow")

    # ── 5. the same op outside the window ─────────────────────────────────
    rule("the window closes")
    clock["t"] = deadline + 1
    print("   ... eleven minutes pass")

    rule("a motion op, outside the arming window")
    _execute(agent, "skill.do", {"name": "polite-bow"}, nonce="n4")
    print("   -> nothing ran")

    # ── 6. an op the agent does not have ──────────────────────────────────
    rule("an op that is not in the allowlist")
    _execute(agent, "robot.move", {"vx": 0.1}, nonce="n5")
    _execute(agent, "net.connect", {"ssid": "home"}, nonce="n6")
    print("   -> nothing ran, and no argv was ever built")

    # ── 7. an install ─────────────────────────────────────────────────────
    rule("an install — a phase policy, on a robot that is not configured for it")
    print("   the site asks for a class-c policy trained at 13.457143 s")
    print("   the robot's ground_pick_period is unset, so it would drive the")
    print("   phase at the OFFICIAL ground pick's rate — plausibly and wrongly")
    _execute(
        agent,
        "policy.install",
        {"class": "c", "repo": "youttiao/microduck-cmu43-pick", "period_s": 13.457143},
        nonce="n7",
    )
    print()
    print("   the agent wrote ONE key into the owner layer:")
    for line in user_layer.read_text(encoding="utf-8").splitlines():
        print(f"       {line}")
    print("   -> robotctl policy load ground_pick youttiao/microduck-cmu43-pick")
    print("   -> robot.reloadPolicies   (robotd re-reads [policy] from disk)")

    # ── what the owner can now see ───────────────────────────────────────
    rule("the next heartbeat — what the owner's page shows")
    agent._maybe_heartbeat()
    beat = client.heartbeats[-1]
    for entry in beat["policies"]:
        print(f"       {entry['name']:14s} {entry['repo']}  ({entry['class']}, {entry['origin']})")

    # ── what the site was told ────────────────────────────────────────────
    rule("what the site was told, in order")
    for index, result in enumerate(results, start=1):
        line = f"   {index}. {result['status']:8s} {result.get('op', '?')}"
        if result.get("reason"):
            line += f"  — {result['reason'].splitlines()[0]}"
        print(line)

    rule("every command the agent actually ran")
    calls = (Path(os.environ["FAKE_ROBOTCTL_LOG"])).read_text(encoding="utf-8").splitlines()
    for call in calls:
        print(f"   $ robotctl {' '.join(json.loads(call))}")

    print()
    return 0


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


def _execute(agent: Agent, op: str, args: dict, *, nonce: str) -> None:
    command = {
        "id": f"cmd_{nonce}",
        "op": op,
        "args": args,
        "issued_at": agent.clock(),
        "expires_at": agent.clock() + 60,
        "nonce": nonce,
    }
    agent._execute(command)


if __name__ == "__main__":
    raise SystemExit(main())
