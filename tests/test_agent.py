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
from microduck_agent import userlayer  # noqa: E402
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


def make_writer(tmp_path: Path) -> userlayer.ConfigWriter:
    """A writer over files in the test's own directory.

    The agent writes the robot's user config layer, and on a real robot that
    is `/var/lib/robot/robotd.toml`. A test that wrote there would be a test
    that changes the machine it runs on.
    """
    return userlayer.ConfigWriter(
        base_path=tmp_path / "base" / "robotd.toml",
        user_path=tmp_path / "user" / "robotd.toml",
        lock_path=tmp_path / "user" / "robotd.toml.lock",
    )


def listing_of(writer: userlayer.ConfigWriter) -> dict:
    """What `robotctl configure --list --json` would say about these files.

    Upstream lists only the keys that **diverge**: present in the owner layer
    and different from the base's value (or from the built-in default, where
    the base does not set one). A key that agrees with the base is not in the
    listing at all, which is why the agent has to consult the base itself
    before calling a missing key a failure.
    """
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


def make_agent(
    tmp_path: Path,
    script,
    *,
    run=None,
    clock=None,
    config=None,
    allow_config_writes=True,
    ipc_reload=None,
    writer=None,
) -> tuple[Agent, FakeClient, list]:
    settings = make_settings(allow_config_writes=allow_config_writes)
    client = FakeClient(script)
    arming = Arming(tmp_path / "arming.json")
    nonces = NonceMemory(tmp_path / "state.json")
    events: list = []
    writer = writer or make_writer(tmp_path)
    if config is None:
        config = {
            "policy.allow_community": True,
            "policy.ground_pick_period": 13.457143,
        }
    for key, value in config.items():
        writer.ensure(key, value)

    reloaded: list = []

    def _reload():
        reloaded.append(True)
        if ipc_reload is not None:
            return ipc_reload()

    agent = Agent(
        settings,
        client,
        arming,
        nonces,
        audit=events.append,
        run=run or _fake_run,
        config_reader=lambda: listing_of(writer),
        config_writer=writer,
        ipc_reload=_reload,
        clock=clock or (lambda: time.time()),
    )
    agent.reloaded = reloaded  # type: ignore[attr-defined]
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


def test_a_gait_without_a_slot_goes_to_the_walk_slot():
    # The site does not send a slot for a class-b install, and a gait's slot
    # is genuinely a choice — walk, stand, a kick, a roll. The site's own
    # fallback is "walk", which is also the slot every other slot falls back
    # to. Refusing here would refuse every gait install.
    assert build_argv("policy.install", {"class": "b", "repo": "o/n"}) == [
        "robotctl", "policy", "load", "walk", "o/n",
    ]


def test_a_gait_may_say_which_slot_it_goes_in():
    assert build_argv("policy.install", {"class": "b", "repo": "o/n", "slot": "stand"}) == [
        "robotctl", "policy", "load", "stand", "o/n",
    ]


def test_a_gait_may_not_be_put_in_a_slot_the_robot_has_not_got():
    with pytest.raises(BadRequest):
        build_argv("policy.install", {"class": "b", "repo": "o/n", "slot": "nose"})


def test_a_class_c_policy_cannot_be_put_in_another_slot():
    # The slot comes from the class for c and s; a caller cannot override it.
    with pytest.raises(BadRequest):
        build_argv("policy.install", {"class": "c", "repo": "o/n", "slot": "walk"})


def test_a_class_c_policy_may_state_its_slot():
    # The site computes the slot from the class and sends it. That is not a
    # mistake — refusing it would refuse every class-c install. Only a slot
    # that is NOT the right one is a mistake.
    assert build_argv("policy.install", {"class": "c", "repo": "o/n", "slot": "ground_pick"}) == [
        "robotctl", "policy", "load", "ground_pick", "o/n",
    ]
    assert build_argv("policy.install", {"class": "s", "repo": "o/n", "slot": "sitstand"}) == [
        "robotctl", "policy", "load", "sitstand", "o/n",
    ]


def test_a_name_upstream_would_accept_is_accepted():
    # A skill's name is whatever its manifest says, or the file stem of the
    # policy file — so `Alpha_Walk.onnx` arrives as `Alpha_Walk`. Upstream
    # imposes no charset of its own, and the site does not either; a rule
    # tighter than this would refuse names the real robot takes.
    assert build_argv("policy.install", {"class": "a", "repo": "o/n", "name": "Alpha_Walk"}) == [
        "robotctl", "policy", "add", "Alpha_Walk", "o/n",
    ]
    assert build_argv("policy.install", {"class": "a", "repo": "o/n", "name": "my.policy"}) == [
        "robotctl", "policy", "add", "my.policy", "o/n",
    ]


def test_a_name_that_could_not_be_a_name_is_refused():
    for bad in ("-leading-dash", "has space", "has/slash", 'has"quote', "semi;colon"):
        with pytest.raises(BadRequest):
            build_argv("policy.install", {"class": "a", "repo": "o/n", "name": bad})


def test_a_skill_the_robot_drives_itself_cannot_be_installed():
    # `ground_pick` and `sit_toggle` are the daemon's own; a table entry
    # answering to one of them is unreachable. Upstream refuses it too.
    for taken in ("ground_pick", "sit_toggle"):
        with pytest.raises(BadRequest):
            build_argv("policy.install", {"class": "a", "repo": "o/n", "name": taken})


def test_the_robots_own_skills_can_still_be_run():
    # Refusing the name for an INSTALL is not refusing to RUN it: running
    # `ground_pick` is the robot's own trick, and that is what a class-c
    # policy is for.
    assert build_argv("skill.do", {"name": "ground_pick"}) == [
        "robotctl", "robot", "do", "ground_pick",
    ]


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


def test_the_heartbeat_says_what_the_duck_has_installed(tmp_path):
    # The owner's page shows this, and the protocol has always said the
    # heartbeat carries it. It is the robot's own answer, not the agent's
    # memory of what it did: a policy installed by hand is on the duck too.
    listing = json.dumps(
        {
            "policies": {
                "slots": [
                    {
                        "slot": "ground_pick",
                        "path": "/var/lib/robot/policies/youttiao/microduck-cmu43-pick/v3/x.onnx",
                        "origin": "community",
                        "overridden": True,
                        "error": None,
                    }
                ],
                "skills": [],
            },
            "skills": {"skills": [], "built_in": []},
        }
    )

    def run(argv):
        from microduck_agent.executor import Outcome

        if argv[:3] == ["robotctl", "policy", "list"]:
            return Outcome(status="ok", exit_code=0, stdout=listing)
        return Outcome(status="ok", exit_code=0, stdout="ok\n")

    agent, client, _ = make_agent(tmp_path, [], run=run)
    agent._maybe_heartbeat()
    beat = client.heartbeats[-1]
    assert beat["policies"] == [
        {
            "name": "ground_pick",
            "repo": "youttiao/microduck-cmu43-pick",
            "class": "c",
            "origin": "community",
            "path": "/var/lib/robot/policies/youttiao/microduck-cmu43-pick/v3/x.onnx",
        }
    ]


def test_a_robot_that_cannot_be_read_keeps_the_last_list_it_knew(tmp_path):
    # A heartbeat that cannot read the robot is not a heartbeat that may
    # claim the robot has nothing installed.
    listing = json.dumps(
        {
            "policies": {
                "slots": [
                    {
                        "slot": "ground_pick",
                        "path": "/var/lib/robot/policies/youttiao/pick/v3/x.onnx",
                        "origin": "community",
                        "overridden": True,
                        "error": None,
                    }
                ],
                "skills": [],
            },
            "skills": {"skills": [], "built_in": []},
        }
    )
    state = {"fail": False}

    def run(argv):
        from microduck_agent.executor import Outcome

        if argv[:3] == ["robotctl", "policy", "list"]:
            if state["fail"]:
                return Outcome(status="failed", exit_code=1, stderr="robotd is not running")
            return Outcome(status="ok", exit_code=0, stdout=listing)
        return Outcome(status="ok", exit_code=0, stdout="ok\n")

    agent, client, _ = make_agent(tmp_path, [], run=run)
    agent._maybe_heartbeat()
    assert len(client.heartbeats[-1]["policies"]) == 1

    state["fail"] = True
    agent.arming.arm(10)
    agent._execute(_command("policy.install", {"class": "a", "repo": "o/n", "name": "x"}))
    agent._maybe_heartbeat()
    assert len(client.heartbeats[-1]["policies"]) == 1, "a failed read must not empty the list"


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


# ── the install pre-flight ───────────────────────────────────────────────────


def test_an_install_turns_on_community_policies_when_it_may(tmp_path):
    # Every repo we publish is a third-party repo, and the daemon refuses
    # those unless the robot is told to accept them. The agent can write
    # that one key, and does.
    agent, client, events = make_agent(
        tmp_path, [], config={"policy.ground_pick_period": 13.457143}
    )
    agent._execute(
        _command("policy.install", {"class": "a", "repo": "o/n", "name": "x"})
    )
    assert client.results[0]["status"] == "ok"
    assert agent.config_writer.effective_of("policy.allow_community") is True
    assert any(e.get("event") == "config_written" for e in events)


def test_an_install_is_refused_when_config_writes_are_not_allowed(tmp_path):
    # The owner's choice, made when the agent was configured.
    agent, client, _ = make_agent(
        tmp_path,
        [],
        config={"policy.ground_pick_period": 13.457143},
        allow_config_writes=False,
    )
    agent._execute(
        _command("policy.install", {"class": "a", "repo": "o/n", "name": "x"})
    )
    result = client.results[0]
    assert result["status"] == "refused"
    assert "allow_community" in result["reason"]
    assert "robotctl configure" in result["reason"]


def test_an_install_is_refused_when_the_config_cannot_be_read(tmp_path):
    def unreadable():
        return None

    agent, client, _ = make_agent(tmp_path, [])
    agent.config_reader = unreadable
    agent._execute(
        _command("policy.install", {"class": "a", "repo": "o/n", "name": "x"})
    )
    assert client.results[0]["status"] == "refused"


def test_the_period_is_copied_into_the_config_as_it_arrived(tmp_path):
    # The site's own rule for the period is "copy it, do not change a
    # character". A number with more precision than a double holds would
    # lose digits on the way through a float, and the duck would then run
    # its phase at a slightly different rate than it was trained at.
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": "2.718281828459045235"},
        )
    )
    assert client.results[0]["status"] == "ok"
    written = agent.config_writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 2.718281828459045235" in written


def test_a_phase_policy_may_carry_its_period_as_a_number_too(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
        )
    )
    assert client.results[0]["status"] == "ok"
    written = agent.config_writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 13.457143" in written


def test_a_phase_policy_sets_the_period_it_was_trained_at(tmp_path):
    # The daemon discards the manifest's period_s and drives the phase at the
    # robot's own value. So the agent writes that value before installing —
    # otherwise the policy installs and the duck moves at the wrong rate.
    agent, client, _ = make_agent(
        tmp_path,
        [],
        config={"policy.allow_community": True, "policy.ground_pick_period": 4.0},
    )
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
        )
    )
    assert client.results[0]["status"] == "ok"
    assert agent.config_writer.effective_of("policy.ground_pick_period") == 13.457143


def test_a_phase_policy_is_refused_when_config_writes_are_not_allowed(tmp_path):
    agent, client, _ = make_agent(
        tmp_path,
        [],
        config={"policy.allow_community": True, "policy.ground_pick_period": 4.0},
        allow_config_writes=False,
    )
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
        )
    )
    result = client.results[0]
    assert result["status"] == "refused"
    assert "ground_pick_period" in result["reason"]
    assert "robotctl configure" in result["reason"]


def test_the_base_config_is_never_touched(tmp_path):
    # The base layer is the image's file. A bad value there stops the daemon
    # and systemd crash-loops the robot.
    writer = make_writer(tmp_path)
    writer.base_path.parent.mkdir(parents=True, exist_ok=True)
    writer.base_path.write_text("[policy]\nwalk = \"x\"\n", encoding="utf-8")
    before = writer.base_path.read_text(encoding="utf-8")

    agent, client, _ = make_agent(
        tmp_path, [], writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command("policy.install", {"class": "a", "repo": "o/n", "name": "x"})
    )
    assert client.results[0]["status"] == "ok"
    assert writer.base_path.read_text(encoding="utf-8") == before


def test_a_phase_policy_tells_the_daemon_to_re_read_its_config(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
        )
    )
    assert client.results[0]["status"] == "ok"
    assert agent.reloaded, "robotd only re-reads [policy] when it is told to"


def test_a_phase_install_says_the_duck_was_disturbed(tmp_path):
    # Upstream's rule (`change_disturbs`): a reload disturbs whatever is in
    # motion, and a seated robot is disturbed by nothing. And "goes home" is
    # the *standing* home pose, so the duck settles rather than sits down.
    # The owner should be told, rather than finding out from the duck.
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
        )
    )
    note = client.results[0].get("note") or ""
    assert "re-read its config" in note
    assert "home pose" in note
    assert "the standing one" in note
    # The slot change only disturbs when it replaces the network that is
    # driving, so the note does not claim the duck was interrupted twice.
    assert "twice" not in note


# ── the order of a phase install ─────────────────────────────────────────────
#
# The period is written **after** the policy is installed. An install that
# fails — the Hub is down, the repo does not exist, the policy does not load
# — must leave the robot exactly as it was, and a period written before a
# failed install is a robot driving its own ground pick at a rate nobody
# trained it for, with nothing on the duck saying so.


def test_the_period_is_written_after_the_policy_is_installed(tmp_path):
    writer = make_writer(tmp_path)
    at_load: list[dict] = []

    def _run(argv: list[str]):
        from microduck_agent.executor import Outcome

        if argv[1:3] == ["policy", "load"]:
            # What the config held at the moment the policy was loaded.
            at_load.append(listing_of(writer))
        return Outcome(status="ok", exit_code=0, stdout="ok\n")

    agent, client, _ = make_agent(
        tmp_path, [], run=_run, writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command("policy.install", {"class": "c", "repo": "o/n", "period_s": 13.457143})
    )
    assert client.results[0]["status"] == "ok"
    assert at_load, "the policy was never loaded"
    assert "policy.ground_pick_period" not in at_load[0], (
        "the period was in the file before the policy was loaded"
    )
    assert "policy.ground_pick_period" in listing_of(writer)


def test_an_install_that_fails_leaves_the_period_unwritten(tmp_path):
    def _run(argv: list[str]):
        from microduck_agent.executor import Outcome

        return Outcome(status="failed", exit_code=1, stdout="", stderr="the fetch failed\n")

    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], run=_run, writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command("policy.install", {"class": "c", "repo": "o/n", "period_s": 13.457143})
    )
    assert client.results[0]["status"] == "failed"
    assert "policy.ground_pick_period" not in listing_of(writer)


def test_a_period_that_cannot_be_written_is_not_reported_as_a_success(tmp_path):
    # The policy is installed and the period is not set, so the robot would
    # drive the phase at the wrong rate. That must not read as a clean
    # success, and the owner has to be told what to type.
    class _RefusesThePeriod(userlayer.ConfigWriter):
        def ensure(self, key, value):
            if key == "policy.ground_pick_period":
                raise userlayer.ConfigError("the file is read-only")
            return super().ensure(key, value)

    writer = _RefusesThePeriod(
        base_path=tmp_path / "base" / "robotd.toml",
        user_path=tmp_path / "user" / "robotd.toml",
        lock_path=tmp_path / "user" / "robotd.toml.lock",
    )
    agent, client, _ = make_agent(
        tmp_path, [], writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command("policy.install", {"class": "c", "repo": "o/n", "period_s": 13.457143})
    )
    result = client.results[0]
    assert result["status"] == "failed"
    assert "own rate" in result["reason"]
    note = result.get("note") or ""
    assert "microduck-agent config --key policy.ground_pick_period" in note


def test_a_command_turned_away_for_the_rate_limit_writes_nothing(tmp_path):
    # The limiter is checked before anything is written: a command turned
    # away must not change a file on the way to being turned away.
    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], writer=writer, config={"policy.allow_community": True}
    )
    for index in range(10):
        agent._execute(
            _command(
                "policy.install",
                {"class": "a", "repo": "o/n", "name": f"x{index}"},
                nonce=f"n-{index}",
            )
        )
    assert client.results[-1]["status"] == "ok"

    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
            nonce="n-too-many",
        )
    )
    assert client.results[-1]["status"] == "refused"
    assert "policy.ground_pick_period" not in listing_of(writer)


# ── was the policy trained at the period it is installed at? ─────────────────
#
# The daemon drives the phase at the period it is given and takes the
# controls back at 70% of the cycle. A policy trained at one rate and
# driven at another does not play the way it was trained: the move comes up
# short, or plays fast. The publish pipeline warns about the same
# difference when it publishes, and the site can refuse to queue such a
# policy — this is the last gate before the duck moves.


def test_a_policy_trained_at_another_period_is_refused(tmp_path):
    ran: list[list[str]] = []

    def _run(argv: list[str]):
        from microduck_agent.executor import Outcome

        ran.append(argv)
        return Outcome(status="ok", exit_code=0, stdout="ok\n")

    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], run=_run, writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command(
            "policy.install",
            {
                "class": "c",
                "repo": "o/n",
                "period_s": 13.457143,
                "trained_period_s": 19.224,
            },
        )
    )
    result = client.results[0]
    assert result["status"] == "refused"
    assert "trained with a phase period of 19.224" in result["reason"]
    assert not ran, "the policy was installed anyway"
    assert "policy.ground_pick_period" not in listing_of(writer)


def test_a_policy_trained_at_the_same_period_is_installed(tmp_path):
    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command(
            "policy.install",
            {
                "class": "c",
                "repo": "o/n",
                "period_s": 13.457143,
                "trained_period_s": 13.457143,
            },
        )
    )
    assert client.results[0]["status"] == "ok"
    assert "policy.ground_pick_period" in listing_of(writer)


def test_a_policy_that_does_not_say_how_it_was_trained_is_installed(tmp_path):
    # Most of the catalogue does not say, and a guess would be worse than
    # quiet: the check is there when the number is there.
    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command("policy.install", {"class": "c", "repo": "o/n", "period_s": 13.457143})
    )
    assert client.results[0]["status"] == "ok"


def test_a_difference_too_small_to_matter_is_still_installed(tmp_path):
    # The tolerance is relative — a tenth of a percent — and it is the site's
    # and the publish pipeline's own. A stricter threshold here would refuse
    # an install the owner was told was fine, with nothing to look up.
    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command(
            "policy.install",
            {
                "class": "c",
                "repo": "o/n",
                "period_s": 13.457143,
                "trained_period_s": 13.46387,  # a tenth of a percent apart
            },
        )
    )
    assert client.results[0]["status"] == "ok"


def test_a_period_that_is_not_a_length_of_time_stops_the_install(tmp_path):
    # The period is written after the install, so a period the agent will
    # not write has to stop the install — not follow it.
    ran: list[list[str]] = []

    def _run(argv: list[str]):
        from microduck_agent.executor import Outcome

        ran.append(argv)
        return Outcome(status="ok", exit_code=0, stdout="ok\n")

    writer = make_writer(tmp_path)
    agent, client, _ = make_agent(
        tmp_path, [], run=_run, writer=writer, config={"policy.allow_community": True}
    )
    agent._execute(
        _command("policy.install", {"class": "c", "repo": "o/n", "period_s": 0.1})
    )
    result = client.results[0]
    assert result["status"] == "refused"
    assert not ran, "the policy was installed anyway"


def test_an_install_that_is_not_a_phase_says_nothing_about_disturbances(tmp_path):
    agent, client, _ = make_agent(tmp_path, [])
    agent._execute(
        _command("policy.install", {"class": "a", "repo": "o/n", "name": "x"})
    )
    assert client.results[0]["status"] == "ok"
    assert not client.results[0].get("note")


def test_a_reload_that_fails_is_reported_but_the_install_stands(tmp_path):
    from microduck_agent import ipc

    def failing():
        raise ipc.IpcError("cannot reach robotd at /run/robotd.sock")

    agent, client, _ = make_agent(tmp_path, [], ipc_reload=failing)
    agent._execute(
        _command(
            "policy.install",
            {"class": "c", "repo": "o/n", "period_s": 13.457143},
        )
    )
    result = client.results[0]
    assert result["status"] == "ok"
    assert "restart robotd" in result["note"]


def test_a_refused_command_changes_nothing_on_the_robot(tmp_path):
    # The pre-flight can WRITE. It must not run for a command that was never
    # going to: a stale command must not change a file on its way out.
    agent, client, _ = make_agent(
        tmp_path, [], config={"policy.ground_pick_period": 13.457143}
    )
    old = time.time() - 3600
    agent._execute(
        _command(
            "policy.install",
            {"class": "a", "repo": "o/n", "name": "x"},
            issued_at=old,
            expires_at=old + 1,
        )
    )
    assert client.results[0]["status"] == "refused"
    user_layer = agent.config_writer.user_path
    written = user_layer.read_text(encoding="utf-8") if user_layer.exists() else ""
    assert "allow_community" not in written


def test_a_key_the_base_already_carries_is_not_a_failure(tmp_path):
    # The daemon's listing shows only the keys that DIVERGE from the base. A
    # value the base already had is not in it — which is not the same as the
    # write having failed.
    writer = make_writer(tmp_path)
    writer.base_path.parent.mkdir(parents=True, exist_ok=True)
    writer.base_path.write_text("[policy]\nallow_community = true\n", encoding="utf-8")
    writer.user_path.parent.mkdir(parents=True, exist_ok=True)
    writer.user_path.write_text("[policy]\nallow_community = false\n", encoding="utf-8")

    agent, client, _ = make_agent(tmp_path, [], writer=writer, config={})
    agent._execute(_command("policy.install", {"class": "a", "repo": "o/n", "name": "x"}))
    assert client.results[0]["status"] == "ok"
    assert writer.effective_of("policy.allow_community") is True


def test_the_config_reader_is_tolerant_of_the_listing_shape():
    from microduck_agent.robotconfig import allow_community, ground_pick_period, parse_config

    listing = json.dumps([{"key": "policy.allow_community", "value": True}])
    assert allow_community(parse_config(listing)) is True

    listing = json.dumps([{"name": "policy.ground_pick_period", "value": 13.457143}])
    assert ground_pick_period(parse_config(listing)) == 13.457143

    listing = json.dumps({"policy.allow_community": "true"})
    assert allow_community(parse_config(listing)) is True

    assert parse_config("not json") is None
    assert allow_community({}) is None
