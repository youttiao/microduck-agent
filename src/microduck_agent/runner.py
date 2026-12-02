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
from . import ipc, policies, robotconfig, userlayer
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
        config_reader: Callable[[], dict[str, Any]] | None = None,
        config_writer: userlayer.ConfigWriter | None = None,
        ipc_reload: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.client = client
        self.arming = arming or Arming()
        self.nonces = nonces or NonceMemory()
        self.audit = audit or _default_audit
        self.run = run or executor_module.run
        self.config_reader = config_reader or robotconfig.read_config
        self.config_writer = config_writer or userlayer.ConfigWriter()
        self.ipc_reload = ipc_reload or ipc.reload_policies
        self.clock = clock
        self.limiter = RateLimiter(
            read_per_min=settings.rate_read_per_min,
            prepare_per_min=settings.rate_prepare_per_min,
            actuate_per_min=settings.rate_actuate_per_min,
        )
        self._seq = 0
        self._last_heartbeat = 0.0
        self._last_health: dict[str, Any] = {}
        #: What the robot has installed, as the owner's page shows it.
        self._policies: list[dict[str, Any]] = []
        self._policies_at = 0.0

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
            self._report(command_id, "refused", reason=str(exc), op=op_name)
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
                self._report(command_id, "refused", reason=reason, op=op_name)
                self._log({"event": "refused", "op": op_name, "reason": reason})
                return
        expires_at = command.get("expires_at")
        if isinstance(expires_at, (int, float)) and self.clock() > float(expires_at):
            reason = "command expired before it arrived"
            self._report(command_id, "refused", reason=reason, op=op_name)
            self._log({"event": "refused", "op": op_name, "reason": reason})
            return
        nonce = command.get("nonce")
        if isinstance(nonce, str) and nonce:
            if self.nonces.seen(nonce):
                reason = "this command has already run (replayed nonce)"
                self._report(command_id, "refused", reason=reason, op=op_name)
                self._log({"event": "refused", "op": op_name, "reason": reason})
                return

        # Arming. The website cannot open this window.
        if tier == "actuate" and not self.arming.is_armed(now=self.clock()):
            reason = (
                f"{op_name} needs local arming; run `microduck-agent arm --minutes 10` "
                "on the robot"
            )
            self._report(command_id, "refused", reason=reason, op=op_name)
            self._log({"event": "refused", "op": op_name, "reason": reason})
            return

        # The rate limit, before anything is written. A command turned away
        # for being too frequent must not change a file on the way to being
        # turned away.
        if not self.limiter.allow(tier, now=self.clock()):
            reason = f"too many {tier} commands in the last minute"
            self._report(command_id, "refused", reason=reason, op=op_name)
            self._log({"event": "refused", "op": op_name, "reason": reason})
            return

        # Pre-flight. One setting has to be right before a community policy
        # can be fetched at all, and it lives in the robot's user config
        # layer — the file upstream intends the owner to write, and the only
        # file of the two that a broken value does not stop the robot.
        #
        # `policy.allow_community` is the gate on the *fetch*, so it has to
        # be in place before the install runs. It is `Live` for the daemon
        # that reads it — updaterd re-reads the merged layers before every
        # fetch — so writing it needs no reload.
        #
        # The phase period is NOT written here. It is written *after* the
        # install, because an install that fails must leave the robot exactly
        # as it was: a period written before a failed install is a robot
        # driving its own ground pick at a rate nobody trained it for.
        note = None
        if op_name == "policy.install":
            refusal = self._prepare_install(args)
            if refusal:
                self._report(command_id, "refused", reason=refusal, op=op_name)
                self._log({"event": "refused", "op": op_name, "reason": refusal})
                return

        outcome = self.run(argv)
        if isinstance(nonce, str) and nonce:
            # Remember it whether it worked or not: a command that ran has had
            # its effect, and a retry of it is a second effect.
            self.nonces.remember(nonce)

        # A phase policy needs the daemon to re-read its config, because the
        # period it was trained at lives in a file the daemon only reads when
        # it is told to. And the period is written after the install, so a
        # failed install leaves the robot as it was.
        status = outcome.status
        reason = None
        if status == "ok" and op_name == "policy.install":
            status, reason, note = self._settle_phase_install(args)

        # The list of what is installed has just changed, if it changed.
        if outcome.status == "ok" and op_name in ("policy.install", "policy.remove", "pad.bind"):
            self._refresh_policies(force=True)

        self._report(command_id, status, outcome=outcome, reason=reason, note=note, op=op_name)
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

    def _prepare_install(self, args: dict) -> str | None:
        """Make the robot able to fetch this policy, or say why it cannot.

        One setting has to be right before a community policy can be fetched
        at all, and it lives in the robot's user config layer — the file
        upstream intends the owner to write, and the only file of the two
        that a broken value does not stop the robot.

        ``policy.allow_community``
            Whether the daemon will fetch a repo outside ``pollen-robotics``
            at all. Every policy we publish is one, so without this the
            install fails with a message that says nothing about which key is
            wrong. Updaterd re-reads the merged layers before every fetch, so
            writing it takes effect at once — no reload, no restart.

        The phase period is **not** set here. It is set after the install has
        succeeded, so that an install which fails leaves the robot exactly as
        it was.

        The agent writes what it is allowed to, and refuses with the owner's
        exact manual step when it is not.
        """
        config = self.config_reader()
        if config is None:
            return "could not read the robot's configuration, so the install was not attempted"

        # A phase policy that arrives without its period cannot be installed
        # *correctly*, and refusing before the install is better than
        # installing it and failing afterwards.
        if str(args.get("class")) == "c":
            raw_period = args.get("period_s")
            wanted = robotconfig.as_float(raw_period)
            if wanted is None:
                return (
                    "a class-c policy needs its period_s, because the daemon discards the "
                    "manifest's copy and drives the phase at the robot's own value"
                )
            # The period the policy was *trained* at, if the site knows it. The
            # daemon drives the phase at the period it is given and takes the
            # controls back at 70% of the cycle, so a policy trained at one
            # rate and driven at another does not play the way it was
            # trained — the move comes up short, or plays fast.
            #
            # The tolerance is **relative** — a tenth of a percent — and it is
            # the site and the publish pipeline's own, so the three can never
            # contradict each other about the same policy: one says "the
            # same", one says "not the same", and the third one refuses an
            # install the owner was told would be fine. The absolute
            # millisecond the publish script uses is stricter for a long
            # period, and strictness here is a refusal.
            trained = robotconfig.as_float(args.get("trained_period_s"))
            if trained is not None and wanted > 0 and abs(trained / wanted - 1.0) > 0.001:
                return (
                    f"this policy was trained with a phase period of {trained:g} s, but it "
                    f"would be installed at {wanted:g} s. The daemon drives the phase at the "
                    "period it is given and takes the controls back at 70% of the cycle, so "
                    "the move would not play the way it was trained. It has to be retrained "
                    "with the motion's own period (scripts/phase_recipe.py) or published with "
                    "the period it was trained at."
                )
            # The period has to be a real length of time before anything is
            # installed: the write happens after the install, and a period
            # the agent will not write should stop the install, not follow
            # it.
            if not userlayer.MIN_PERIOD_S <= wanted <= userlayer.MAX_PERIOD_S:
                return (
                    f"a phase period of {wanted:g} s is not a length of time a duck can be "
                    f"driven at — it has to be between {userlayer.MIN_PERIOD_S:g} and "
                    f"{userlayer.MAX_PERIOD_S:g} seconds, so the install was not attempted"
                )
            actual = robotconfig.ground_pick_period(config)
            if actual is None or abs(actual - wanted) > 0.0005:
                # The owner has forbidden config writes, so the period cannot
                # be set. Refuse **here**, before the install, rather than
                # install a policy the robot cannot drive correctly.
                if not self.settings.allow_config_writes:
                    return self._manual_step(
                        "policy.ground_pick_period",
                        raw_period if isinstance(raw_period, str) else wanted,
                    )

        allowed = robotconfig.allow_community(config)
        if allowed is not True:
            problem = self._ensure_config("policy.allow_community", True)
            if problem:
                return problem
            if not self._config_key_is_effective("policy.allow_community", True):
                return (
                    "this robot still refuses community policies after the agent wrote "
                    "policy.allow_community, so the install was not attempted"
                )
        return None

    def _settle_phase_install(self, args: dict) -> tuple[str, str | None, str | None]:
        """Set the phase period and re-read the config, after a phase install.

        Returns the status the result should carry, the reason for it, and
        the note.

        The period is written **after** the install, not before it. The
        install can fail — the Hub is down, the repo does not exist, the
        policy does not load — and a period written before a failed install
        is a robot left driving its own ground pick at a rate nobody trained
        it for, with nothing on the duck saying so.

        The reload is what makes the period reach the daemon: ``robotd``
        reads ``[policy]`` once at startup and then only when it is told
        to, and a *slot* change does not re-read the file — it applies the
        parameters the daemon is already holding.
        """
        if str(args.get("class")) != "c":
            return "ok", None, None

        raw_period = args.get("period_s")
        wanted = robotconfig.as_float(raw_period)
        if wanted is None:
            # `_prepare_install` refuses this before the install, so it
            # cannot normally happen. If it does, the install stands and the
            # period does not.
            return (
                "failed",
                "the policy is installed, but no period came with it, so the robot will "
                "drive the phase at its own rate — which is not the rate this policy was "
                "trained at",
                None,
            )

        # The daemon's own view of the period. What is read here is the
        # *file*, so a period that is already right still needs the reload
        # below — the file being right is not the daemon's memory being
        # right.
        config = self.config_reader()
        actual = robotconfig.ground_pick_period(config) if config is not None else None
        if actual is None or abs(actual - wanted) > 0.0005:
            problem = self._ensure_config(
                "policy.ground_pick_period",
                raw_period if isinstance(raw_period, str) else wanted,
            )
            if problem:
                # The policy is installed and the period is not set, so the
                # robot would drive the phase at the wrong rate — the one
                # failure this whole check exists for. Say so, and say what
                # to type.
                value = raw_period if isinstance(raw_period, str) else wanted
                reason = (
                    "the policy is installed, but the period it was trained at could not "
                    f"be set ({problem}), so the robot will drive the phase at its own "
                    "rate — which is not the rate this policy was trained at"
                )
                note = (
                    "the policy is installed, but the period it was trained at could not "
                    "be set, so the robot will drive the phase at its own rate. Set it by "
                    f"hand: sudo microduck-agent config --key policy.ground_pick_period "
                    f"--value {value}"
                )
                return "failed", reason, note

        return "ok", None, self._reload_after_install(args)

    def _ensure_config(self, key: str, value: Any) -> str | None:
        """Put one key in the robot's user layer, or say why it cannot.

        None means the robot is ready. A string is for the site: it says what
        went wrong and, when the owner has to do it, exactly what to type.
        """
        if not self.settings.allow_config_writes:
            return self._manual_step(key, value)

        try:
            change = self.config_writer.ensure(key, value)
        except userlayer.ConfigError as exc:
            return f"the robot's configuration could not be prepared: {exc}"
        if change.error:
            return f"the robot's configuration could not be prepared: {change.error}"
        if not change.changed:
            return None

        self._log(
            {
                "event": "config_written",
                "key": key,
                "value": value,
                "previous": change.previous,
                "path": str(self.config_writer.user_path),
            }
        )

        if self._config_key_is_effective(key, value):
            return None

        # The daemon did not take it. Put the file back the way it was — a
        # layer it rejects is a robot running something else, and the owner
        # should be left with the robot they had.
        self.config_writer.restore(change.previous_text)
        self._log({"event": "config_rolled_back", "key": key, "value": value})
        return (
            f"{key} was written to {self.config_writer.user_path} but the robot does not "
            "read it back as the value asked for, so the file was put back and the "
            "install was not attempted. `robotctl health` will say whether the daemon "
            "rejected the layer."
        )

    def _config_key_is_effective(self, key: str, value: Any) -> bool:
        """Does the robot read this key as this value?

        The check is the daemon's own listing, not the agent's arithmetic: the
        agent can compute what it wrote, but only the robot can say whether it
        accepted it. A key missing from the listing is not a failure by
        itself — the listing only shows keys that differ from the base, so a
        value the base already had is not in it.
        """
        config = self.config_reader()
        if config is None:
            return False
        listed = robotconfig.lookup(config, key)
        if listed is not None:
            if isinstance(value, bool):
                return bool(listed) is value
            number = robotconfig.as_float(listed)
            return number is not None and abs(number - float(value)) <= 0.0005
        try:
            found, base = self.config_writer.base_of(key)
        except userlayer.ConfigError:
            return False
        return bool(found and base == value)

    def _manual_step(self, key: str, value: Any) -> str:
        """What the owner has to type, when the agent will not type it."""
        if key == "policy.allow_community":
            return (
                "this robot refuses community policies (policy.allow_community is off), "
                "and every policy we publish is a third-party repo. Turn it on, on the "
                "robot:\n"
                "    sudo robotctl configure      # [policy] allow_community = true\n"
                "  (`configure` is a terminal UI; it says nothing needs restarting for "
                "this key)"
            )
        return (
            f"this robot would drive a phase at a different rate than this policy was "
            f"trained at, and the daemon discards the manifest's copy — so the robot's "
            f"own value has to be {value}. Set it, on the robot:\n"
            f"    sudo microduck-agent config --key policy.ground_pick_period "
            f"--value {value}\n"
            f"  (that writes the file and tells robotd to re-read it; "
            f"`sudo robotctl configure` and editing [policy] ground_pick_period does "
            f"the same by hand, but it is a terminal UI)"
        )

    def _reload_after_install(self, args: dict) -> str | None:
        """Tell robotd to re-read `[policy]`, and say if it could not.

        Only a class-c policy needs this. The period it was trained at lives
        in the robot's config, and ``robotd`` reads that file once at
        startup and then only when it is told to. Without the reload the
        duck keeps the rate it had, which is the exact wrong-motion this
        agent exists to prevent.
        """
        if str(args.get("class")) != "c":
            return None
        try:
            self.ipc_reload()
        except ipc.IpcError as exc:
            self._log({"event": "reload_failed", "error": str(exc)})
            return (
                f"the policy is installed, but robotd was not told to re-read its config "
                f"({exc}), so it may still drive the phase at the old rate until the "
                f"daemon restarts: sudo systemctl restart robotd"
            )
        self._log({"event": "reloaded"})
        # The duck was disturbed, and the owner should be told so rather
        # than find out from the duck. Upstream's own rule
        # (`change_disturbs`): a **reload** disturbs whatever is in motion,
        # and a seated robot is disturbed by nothing. A *slot* change
        # disturbs only when it replaces the network that is currently
        # driving — so installing a ground-pick policy while the duck is
        # standing does not, and installing one while it is mid-pick does.
        #
        # And "goes home" means the **standing** home pose — upstream says
        # so: *"The home pose is the standing one"*. The duck does not sit
        # down; it stops what it was doing and settles into a neutral
        # stance.
        return (
            "the policy is installed and robotd was told to re-read its config. "
            "The reload interrupts what the duck is doing and ramps it to the "
            "home pose — the standing one — so a walking duck stops and settles; "
            "a duck that is sitting stays sitting."
        )

    def _report(
        self,
        command_id: str,
        status: str,
        *,
        outcome=None,
        reason: str | None = None,
        note: str | None = None,
        op: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "agent_id": self.client.agent_id,
            "command_id": command_id,
            "status": status,
        }
        if op:
            payload["op"] = op
        if outcome is not None:
            payload.update(outcome.as_result())
            payload["status"] = status
        if reason:
            payload["reason"] = reason
        if note:
            payload["note"] = note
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
        self._refresh_policies()
        payload = {
            "agent_id": self.client.agent_id,
            "ts": self._last_heartbeat,
            "uptime_s": int(self._last_heartbeat),
            "armed_until": self.arming.deadline(now=self.clock()) or None,
            "health": self._last_health,
            "policies": self._policies,
        }
        try:
            self.client.heartbeat(payload)
        except SiteError as exc:
            self._log({"event": "heartbeat_failed", "error": str(exc)})

    def _refresh_policies(self, *, force: bool = False) -> None:
        """Ask the robot what it has installed, and remember it.

        This is what the owner's page shows, so it has to be the robot's own
        answer rather than the agent's memory of what it did: a policy
        installed by hand is on the duck too.

        It is read when something changes (an install, a remove, a bind) and
        otherwise every few minutes — the heartbeat is every thirty seconds
        and shelling out to ``robotctl`` that often for a list that does not
        change would be a waste of the robot's time.
        """
        now = self.clock()
        if not force and self._policies_at and now - self._policies_at < self.settings.policies_ttl_s:
            return
        argv = build_argv("policy.list", {})
        outcome = self.run(argv)
        if outcome.status != "ok":
            # Keep the last good list. A heartbeat that cannot read the robot
            # is not a heartbeat that may claim the robot has nothing.
            self._log({"event": "policy_list_failed", "status": outcome.status})
            return
        self._policies = policies.parse_listing(outcome.stdout)
        self._policies_at = now
        self._log({"event": "policy_list", "count": len(self._policies)})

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
