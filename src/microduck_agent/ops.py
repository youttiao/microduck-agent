"""The operations this agent will perform on the robot, and nothing else.

This table IS the trust model. The website never sends a shell string: it sends
an ``op`` from this enumeration and typed arguments, and the agent builds the
``robotctl`` invocation itself. Everything not in this table cannot be asked
for, armed or not.

Two tiers, because upstream's own reasoning draws the line in a specific place.
Upstream justifies the more dangerous half of its BLE route table with

    "ten metres of radio range means whoever tapped it is looking at the robot"

A website does not satisfy that premise — the person pressing the button may be
thousands of kilometres away, and the robot may be on a table. So the split here
is not upstream's:

``TIER_READ``
    Answers a question. Nothing on the robot changes.

``TIER_PREPARE``
    Changes what the robot *will* do later. Installing a policy does not move
    the duck; it decides what happens the next time somebody presses a button.
    Allowed without arming, rate limited, and audited.

``TIER_ACTUATE``
    Makes the robot do something *now*. This is the tier where a 25 cm biped
    can walk off a table. Requires a local arming window that the website can
    neither create nor extend.

The tier names above are mine; the placement is the argument. Upstream's own
narrow table (``btd/src/route.rs``, shared by the BLE phone protocol and the
wifi lane 9444) permits ``robot.do``, ``robot.loadPolicy`` and
``policy.install`` — so all three are permitted here too. What it refuses
there and what we refuse here is the **intent channel** — ``robot.move`` (a
velocity twist), ``robot.head``, ``robot.look``, ``robot.pose``,
``robot.mouth`` — which is a control channel rather than a command, and
everything credential-bearing or release-changing (``account.login``,
``net.connect``, ``os.apply``, ``os.switch``, ``update.apply``,
``update.rollback``, ``pin``, ``resetToGolden``, ``system.setPairingPin``).

Upstream's wide table (``mediad/src/route.rs``, the WebRTC/rendezvous one)
permits teleop and refuses ``net.connect``. We take the narrow one.

There is a second reason for the same line, and it is structural rather than a
matter of taste: **``robotctl`` has no continuous-move command at all.** Its
``robot`` namespace is ``init``, ``enable``, ``relax``, ``reboot-motors``,
``do``, ``mode`` and ``look`` — and ``look`` points the camera at a point in
the trunk frame, which is a pose and not a channel. An agent that only shells
out to ``robotctl`` therefore **cannot drive the duck even in principle**,
whatever it is asked to do. The permission tables decide whether a remote
*transport* may drive; the tool decides what an agent sitting on the robot is
even able to ask for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Literal

Tier = Literal["read", "prepare", "actuate"]

#: Arguments are validated against these before they reach a command line, and
#: every invocation is executed as an argv list — never through a shell — so a
#: value that slipped past the pattern still could not become a second command.
#:
#: The name rule is upstream's own, not a taste: a skill's name is whatever
#: its manifest says, or — when the manifest says nothing — the **file stem**
#: of the policy file (``Alpha_Walk.onnx`` → ``Alpha_Walk``). Upstream writes
#: it into the robot's config as a TOML *string* and imposes no charset of its
#: own, so a rule tighter than this would refuse names the real robot accepts.
#: What is excluded here is what could not be a name at all: whitespace, a
#: path separator, a quote, a leading dash (which would read as a flag), and
#: the shell metacharacters.
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
BUTTONS = ("a", "b", "x", "y", "lb", "rb")
SLOTS = ("walk", "stand", "sitstand", "ground_pick", "kick_left", "kick_right", "roulade")

#: Skill names the daemon implements itself, which nothing else may take over.
#: Upstream: `DAEMON_OWNED_SKILLS` in `robotd-params`. A table entry
#: answering to one of these is unreachable — `robot.do` matches the built-in
#: first, so the entry sits in the list being offered and never runs.
#:
#: This blocks *installing* a skill under one of these names. It does not
#: block *running* them: `robot.do ground_pick` is the robot's own trick, and
#: that is exactly what a class-c policy is for.
DAEMON_OWNED_SKILLS = ("ground_pick", "sit_toggle")

#: The slots a community policy may be loaded into, by install class. A class-c
#: policy is a phase-driven move and the daemon only drives a phase for
#: ``ground_pick``; the other slots are fed a constant twist, so a phase policy
#: put in one of them runs on a command it was never trained against — it moves
#: plausibly and wrongly, which is the failure the daemon's own refusal exists
#: to prevent.
CLASS_SLOT = {"b": None, "c": "ground_pick", "s": "sitstand"}

#: Where a gait goes when the site does not say. The site's own fallback is
#: the same word, and it is the slot the walking policy lives in.
DEFAULT_GAIT_SLOT = "walk"


class BadRequest(ValueError):
    """The operation was not understood, or an argument failed validation."""


@dataclass(frozen=True)
class Op:
    """One thing the website can ask the robot to do."""

    name: str
    tier: Tier
    summary: str
    #: Builds the argv for this op from its arguments. Raises BadRequest.
    build: Callable[[dict], list[str]]
    #: Whether the op needs root. Recorded so the website can print the right
    #: `sudo` line for a human doing the same thing by hand.
    needs_root: bool = False
    #: The argument names this op accepts.
    args: tuple[str, ...] = field(default_factory=tuple)


def _require(args: dict, key: str) -> str:
    value = args.get(key)
    if not isinstance(value, str):
        raise BadRequest(f"{key} must be a string")
    return value


def _name(args: dict, key: str = "name") -> str:
    value = _require(args, key)
    if not NAME_RE.match(value):
        raise BadRequest(
            f"{key} must be a bare name ([A-Za-z0-9][A-Za-z0-9._-]{{0,63}}), got {value!r}"
        )
    return value


def _repo(args: dict) -> str:
    value = _require(args, "repo")
    if not REPO_RE.match(value):
        raise BadRequest(f"repo must look like <owner>/<name>, got {value!r}")
    return value


def _slot(args: dict) -> str:
    value = _require(args, "slot")
    if value not in SLOTS:
        raise BadRequest(f"slot must be one of {SLOTS}, got {value!r}")
    return value


def _button(args: dict) -> str:
    value = _require(args, "button")
    if value not in BUTTONS:
        raise BadRequest(f"button must be one of {BUTTONS}, got {value!r}")
    return value


def _install(args: dict) -> list[str]:
    """Build the install command for one policy.

    The install class comes from the policy's own manifest, not from the
    website: `constant` + episodic is a one-shot skill, `constant` + perpetual
    is a gait for a slot, `phase` is a ground pick, `posture_flag` is a
    sitstand. Getting this wrong is the one mistake that makes the duck move
    plausibly and wrongly, so the class is checked against the slot it implies
    rather than trusted blindly.
    """
    klass = _require(args, "class")
    repo = _repo(args)
    if klass == "a":
        name = _name(args)
        if name in DAEMON_OWNED_SKILLS:
            # Upstream refuses this too, with a message about the robot
            # driving that skill itself. Saying so here means the site
            # learns it before the download, not after.
            raise BadRequest(
                f"{name} is driven by the robot itself and cannot be a table entry — "
                "it is already a skill on every robot"
            )
        return ["robotctl", "policy", "add", name, repo]
    if klass in CLASS_SLOT:
        slot = CLASS_SLOT[klass]
        if klass == "b":
            # A gait can live in several slots. The site knows which one —
            # its plan carries it — but it does not always send it, so the
            # fallback is the site's own: ``walk``, the slot every other slot
            # falls back to, and the one upstream's documentation uses for a
            # gait. Refusing here instead would refuse every gait install
            # from a site that leaves the slot out.
            if "slot" in args:
                slot = _slot(args)
            else:
                slot = DEFAULT_GAIT_SLOT
        elif "slot" in args:
            # A class c or s policy has exactly one slot it can go in. The
            # site may say so — it computes the slot from the class and
            # sends it — and that is fine, as long as it is the right one.
            # What is refused is a slot that is NOT the right one, because
            # that is the mistake worth catching: a phase policy put in
            # another slot runs on a command it was never trained against.
            asked = args.get("slot")
            if asked != slot:
                raise BadRequest(
                    f"a class-{klass} policy always goes in the {slot} slot, "
                    f"not {asked!r}"
                )
        return ["robotctl", "policy", "load", slot, repo]
    raise BadRequest(f"class must be one of a, b, c, s — got {klass!r}")


def _search(args: dict) -> list[str]:
    # The query is free text and reaches the Hub. It is passed as one argv
    # element, so it cannot become a second command; it is also length-capped
    # so a caller cannot use it to ship a megabyte of someone else's data.
    query = _require(args, "query")
    if len(query) > 64:
        raise BadRequest("query is at most 64 characters")
    return ["robotctl", "policy", "search", query]


OPS: dict[str, Op] = {
    op.name: op
    for op in (
        Op(
            name="health",
            tier="read",
            summary="Is the robot up, and is it degraded?",
            build=lambda a: ["robotctl", "health"],
        ),
        Op(
            name="version",
            tier="read",
            summary="Which daemon release is running.",
            build=lambda a: ["robotctl", "version"],
        ),
        Op(
            name="policy.list",
            tier="read",
            summary="The slots and the skills the robot has.",
            build=lambda a: ["robotctl", "policy", "list", "--json"],
        ),
        Op(
            name="policy.search",
            tier="read",
            summary="Search the Hub for policies.",
            build=_search,
            args=("query",),
        ),
        Op(
            name="policy.check",
            tier="read",
            summary="What the robot would fetch, and whether it can.",
            build=lambda a: ["robotctl", "policy", "check", "--json"],
        ),
        Op(
            name="config.list",
            tier="read",
            summary="What the robot changes from its defaults.",
            build=lambda a: ["robotctl", "configure", "--list", "--json"],
        ),
        Op(
            name="logs.tail",
            tier="read",
            summary="The last lines of the daemon's journal.",
            build=lambda a: ["journalctl", "-u", "robotd", "-n", "200", "--no-pager"],
        ),
        Op(
            name="policy.install",
            tier="prepare",
            summary="Install a policy: as a one-shot skill, or into its slot.",
            build=_install,
            needs_root=True,
            # `period_s` is the phase policy's period, taken from its manifest.
            # The daemon discards the manifest's copy, so it is the number the
            # ROBOT has to be configured with — which is why the agent checks
            # the robot's own value against it before installing.
            args=("class", "repo", "name", "slot", "period_s"),
        ),
        Op(
            name="policy.remove",
            tier="prepare",
            summary="Remove an installed skill.",
            build=lambda a: ["robotctl", "policy", "remove", _name(a)],
            needs_root=True,
            args=("name",),
        ),
        Op(
            name="pad.bind",
            tier="prepare",
            summary="Bind a gamepad button to a skill.",
            build=lambda a: ["robotctl", "pad", "bind", _button(a), _name(a, "skill")],
            needs_root=True,
            args=("button", "skill"),
        ),
        Op(
            name="skill.do",
            tier="actuate",
            summary="Run a skill now.",
            build=lambda a: ["robotctl", "robot", "do", _name(a)],
            args=("name",),
        ),
    )
}

#: Operations that make the robot do something now. These need a local arming
#: window. Everything else answers or prepares.
ACTUATING = frozenset(op.name for op in OPS.values() if op.tier == "actuate")

#: Never, from the website, armed or not. Listed so the refusal is visible in
#: one place rather than implied by an omission.
FORBIDDEN = (
    "the intent channel (robot.move / robot.head / robot.look / robot.pose / robot.mouth)",
    "drive.move — reserved in the protocol for a future streaming path; not "
    "implemented, not enabled, and refused like any unknown op",
    "robot.stop, robot.shutdown, robot.setMode, robot.relax",
    "account.login / account.logout (credential-bearing)",
    "net.connect / net.forget (joins a network with a passphrase)",
    "os.apply / os.switch (reboots into another OS slot)",
    "update.apply / update.rollback / pin / resetToGolden (changes the daemon release)",
    "system.setPairingPin, system.reboot, duck-detector update",
)


def op_names() -> list[str]:
    return sorted(OPS)


def build_argv(op_name: str, args: dict) -> list[str]:
    """Turn a request into an argv, or refuse."""
    op = OPS.get(op_name)
    if op is None:
        raise BadRequest(f"unknown op {op_name!r}; this agent knows {op_names()}")
    if not isinstance(args, dict):
        raise BadRequest("args must be an object")
    unknown = set(args) - set(op.args) - {"class", "slot"}
    # The phase period a policy was trained at, when the site knows it. It
    # is only meaningful for a phase policy, so it is only accepted there.
    if args.get("class") == "c":
        unknown = unknown - {"trained_period_s"}
    if unknown:
        raise BadRequest(f"{op_name} does not take {sorted(unknown)}")
    return op.build(args)
