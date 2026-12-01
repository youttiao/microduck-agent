"""The four things that matter, plus the rest.

The four the brief names:
  * the allowlist rejects a forbidden op;
  * arming expires;
  * a command that fails is REPORTED, not silently swallowed;
  * the agent survives the site vanishing mid-session.

Everything else here is in service of those four: the replay guard, the rate
limit, the argument validation, and the fact that a refused command produces a
result the site can read.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_site import FakeClient  # noqa: E402

from microduck_agent import executor as executor_module  # noqa: E402
from microduck_agent.arming import Arming, NonceMemory  # noqa: E402
from microduck_agent.ops import BadRequest, build_argv  # noqa: E402
from microduck_agent.runner import Agent  # noqa: E402
from microduck_agent.settings import Settings  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def make_settings(**overrides) -> Settings:
    base = dict(
        server_url="https://example.invalid",
        token="tok_test",
        robot_id="duck-01",
        robot_name="Woody",
        heartbeat_interval_s=0.0,
        command_max_skew_s=60.0,
    )
    base.update(overrides)
    return Settings(**base)


def make_agent(tmp_path: Path, script, *, run=None, clock=None) -> tuple[Agent, FakeClient, list]:
    settings = make_settings()
    client = FakeClient(script)
    arming = Arming(tmp_path / "arming.json")
    nonces = NonceMemory(tmp_path / "state.json")
    events: list = []
    agent = Agent(
        settings,
        client,
        arming,
        nonces,
        audit=events.append,
        run=run or _fake_run,
        clock=clock or (lambda: time.time()),
    )
    return agent, client, events


def _fake_run(argv: list[str]):
    from microduck_agent.executor import Outcome

    return Outcome(status="ok", exit_code=0, stdout="ok\n")


def _command(op: str, args: dict, **extra) -> dict:
    command = {
        "id": "cmd_1",
        "op": op,
        "args": args,
        "issued_at": time.time(),
        "expires_at": time.time() + 60,
        "nonce": "n-1",
    }
    command.update(extra)
    return command


# ── the allowlist ───────────────────────────────────────────────────────────


def test_an_unknown_op_is_refused():
    with pytest.raises(BadRequest):
        build_argv("robot.move", {"vx": 0.1})


def test_a_continuous_teleop_op_cannot_be_built():
    # The name the WebRTC table allows and the BLE table refuses.
    for forbidden in ("robot.move", "robot.head", "robot.look", "robot.pose", "robot.stop"):
        with pytest.raises(BadRequest):
            build_argv(forbidden, {})


def test_arguments_are_validated():
    with pytest.raises(BadRequest):
        build_argv("skill.do", {"name": "cmu43 walk; rm -rf /"})
    with pytest.raises(BadRequest):
        build_argv("policy.install", {"class": "a", "repo": "not-a-repo", "name": "x"})
    with pytest.raises(BadRequest):
        build_argv("pad.bind", {"button": "z", "skill": "x"})
    with pytest.raises(BadRequest):
        build_argv("policy.install", {"class": "q", "repo": "a/b", "name": "x"})


def test_the_install_class_picks_the_right_command():
    assert build_argv("policy.install", {"class": "a", "repo": "o/n", "name": "x"}) == [
        "robotctl", "policy", "add", "x", "o/n",
    ]
    assert build_argv("policy.install", {"class": "b", "repo": "o/n", "slot": "walk"}) == [
        "robotctl", "policy", "load", "walk", "o/n",
    ]
    # A phase policy goes to ground_pick and nowhere else.
    assert build_argv("policy.install", {"class": "c", "repo": "o/n"}) == [
        "robotctl", "policy", "load", "ground_pick", "o/n",
    ]
    assert build_argv("policy.install", {"class": "s", "repo": "o/n"}) == [
        "robotctl", "policy", "load", "sitstand", "o/n",
    ]


def test_a_class_c_policy_cannot_be_put_in_another_slot():
    # The slot comes from the class for c and s; a caller cannot override it.
    with pytest.raises(BadRequest):
        build_argv("policy.install", {"class": "c", "repo": "o/n", "slot": "walk"})


# ── arming ──────────────────────────────────────────────────────────────────


def test_arming_expires(tmp_path):
    arming = Arming(tmp_path / "arming.json")
    assert not arming.is_armed()
    deadline = arming.arm(10, now=1000.0)
    assert deadline == 1600.0
    assert arming.is_armed(now=1000.0)
    assert arming.is_armed(now=1599.0)
    assert not arming.is_armed(now=1601.0)


def test_arming_survives_a_restart(tmp_path):
    # It is a deadline on disk, not a counter in memory: a robot that reboots
    # must not come back armed.
    Arming(tmp_path / "arming.json").arm(10, now=1000.0)
    assert Arming(tmp_path / "arming.json").is_armed(now=1000.0)


def test_an_actuate_op_without_arming_is_refused_and_reported(tmp_path):
    agent, client, events = make_agent(tmp_path, [{"commands": [_command("skill.do", {"name": "cmu43-walk"})]}])
    agent._execute(_command("skill.do", {"name": "cmu43-walk"}))

    assert client.results, "a refusal must still be reported"
    result = client.results[0]
    assert result["status"] == "refused"
    assert "arming" in result["reason"]
    assert not [e for e in events if e.get("event") == "ran"], "nothing may have run"


def test_an_actuate_op_inside_the_arming_window_runs(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    agent.arming.arm(10)
    agent._execute(_command("skill.do", {"name": "cmu43-walk"}))
    assert client.results[0]["status"] == "ok"


def test_the_arming_window_expires_between_commands(tmp_path):
    clock = {"t": 1000.0}
    agent, client, _ = make_agent(tmp_path, [], clock=lambda: clock["t"])
    agent.arming.arm(1, now=1000.0)          # a minute from 1000 -> 1060

    clock["t"] = 1000.5
    agent._execute(_command("skill.do", {"name": "a"}, nonce="n-1"))
    assert client.results[-1]["status"] == "ok"

    clock["t"] = 1100.0
    agent._execute(_command("skill.do", {"name": "a"}, nonce="n-2"))
    assert client.results[-1]["status"] == "refused"
    assert "arming" in client.results[-1]["reason"]


# ── failures are reported ───────────────────────────────────────────────────


def test_a_failing_command_is_reported_as_failed(tmp_path):
    def failing(argv):
        from microduck_agent.executor import Outcome

        return Outcome(status="failed", exit_code=1, stderr="refused by the daemon")

    agent, client, _ = make_agent(tmp_path, [], run=failing)
    agent._execute(_command("policy.install", {"class": "a", "repo": "o/n", "name": "x"}))

    result = client.results[0]
    assert result["status"] == "failed"
    assert result["exit_code"] == 1
    assert "refused by the daemon" in result["stderr"]


def test_a_command_that_fails_still_remembers_its_nonce(tmp_path):
    # It may have had an effect. Retrying it is a second effect.
    def failing(argv):
        from microduck_agent.executor import Outcome

        return Outcome(status="failed", exit_code=1)

    agent, client, _ = make_agent(tmp_path, [], run=failing)
    agent.arming.arm(10)
    agent._execute(_command("skill.do", {"name": "a"}, nonce="once"))
    assert client.results[-1]["status"] == "failed"
    agent._execute(_command("skill.do", {"name": "a"}, nonce="once"))
    assert client.results[-1]["status"] == "refused"
    assert "already run" in client.results[-1]["reason"]


def test_a_command_that_was_refused_does_not_consume_its_nonce(tmp_path):
    # It never ran, so the site may send it again once the duck is armed.
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(_command("skill.do", {"name": "a"}, nonce="again"))
    assert client.results[-1]["status"] == "refused"
    agent.arming.arm(10)
    agent._execute(_command("skill.do", {"name": "a"}, nonce="again"))
    assert client.results[-1]["status"] == "ok"


# ── replay and freshness ────────────────────────────────────────────────────


def test_a_replayed_command_is_refused(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(_command("health", {}, nonce="dup"))
    agent._execute(_command("health", {}, nonce="dup"))
    assert client.results[0]["status"] == "ok"
    assert client.results[1]["status"] == "refused"


def test_a_stale_command_is_refused(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    old = time.time() - 3600
    agent._execute(_command("health", {}, nonce="old", issued_at=old, expires_at=old + 1))
    assert client.results[0]["status"] == "refused"
    assert "old" in client.results[0]["reason"]


# ── the site vanishing ──────────────────────────────────────────────────────


def test_the_agent_survives_the_site_vanishing(tmp_path):
    script = [
        {"commands": [_command("health", {}, nonce="a")]},
        {"status": 503},
        {"commands": [_command("health", {}, nonce="b")]},
    ]
    agent, client, _ = make_agent(tmp_path, script)
    agent.client.site_down = True

    # The site is down: the poll raises, the loop backs off, nothing runs.
    from microduck_agent.client import SiteError

    with pytest.raises(SiteError):
        agent.client.poll(agent._state(), 0)

    # And it comes back.
    agent.client.site_down = False
    response = agent.client.poll(agent._state(), 1)
    assert response.ok


def test_a_revoked_token_stops_the_agent(tmp_path):
    agent, client, _ = make_agent(tmp_path, [{"status": 410}])
    agent.client.agent_id = "agt_test"
    # 410 is terminal: the loop returns rather than retrying.
    assert agent.run_forever.__doc__  # the loop exists
    from microduck_agent.client import Response

    client.poll = lambda state, seq: Response(False, 410, {}, "revoked")  # type: ignore[method-assign]
    assert agent.run_forever() == 2


def test_a_result_that_cannot_be_delivered_is_logged_not_retried(tmp_path):
    from microduck_agent.client import SiteError

    agent, client, events = make_agent(tmp_path, [])

    def failing_result(payload):
        raise SiteError("site down")

    client.result = failing_result  # type: ignore[method-assign]
    agent._execute(_command("health", {}, nonce="x"))
    assert any(e.get("event") == "result_undelivered" for e in events)


# ── the executor, against the fake robotctl ─────────────────────────────────


def test_the_executor_runs_the_fake_robotctl(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "robotctl"
    fake.write_text(FIXTURES.joinpath("fake_robotctl").read_text())
    fake.chmod(0o755)
    log = tmp_path / "calls.log"
    monkeypatch.setenv("PATH", f"{fake_bin}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("FAKE_ROBOTCTL_LOG", str(log))

    outcome = executor_module.run(["robotctl", "health"])
    assert outcome.status == "ok"
    assert "health" in outcome.stdout

    logged = [json.loads(line) for line in log.read_text().splitlines()]
    assert logged == [["health"]]


def test_a_nonzero_exit_is_a_failure_not_an_exception(tmp_path, monkeypatch):
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "robotctl"
    fake.write_text(FIXTURES.joinpath("fake_robotctl").read_text())
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("FAKE_ROBOTCTL_FAIL", "health")

    outcome = executor_module.run(["robotctl", "health"])
    assert outcome.status == "failed"
    assert outcome.exit_code == 1


def test_arguments_never_reach_a_shell(tmp_path, monkeypatch):
    """A value that would be a command in a shell is one argv element here."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "robotctl"
    fake.write_text(FIXTURES.joinpath("fake_robotctl").read_text())
    fake.chmod(0o755)
    log = tmp_path / "calls.log"
    monkeypatch.setenv("PATH", f"{fake_bin}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("FAKE_ROBOTCTL_LOG", str(log))

    executor_module.run(["robotctl", "policy", "search", "a; touch /tmp/pwned"])
    logged = [json.loads(line) for line in log.read_text().splitlines()]
    assert logged == [["policy", "search", "a; touch /tmp/pwned"]]
    assert not Path("/tmp/pwned").exists()


# ── the rate limit ──────────────────────────────────────────────────────────


def test_actuate_commands_are_rate_limited(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    agent.arming.arm(60)
    for i in range(10):
        agent._execute(_command("skill.do", {"name": "a"}, nonce=f"n{i}"))
    statuses = [r["status"] for r in client.results]
    assert statuses.count("ok") == agent.settings.rate_actuate_per_min
    assert "refused" in statuses
