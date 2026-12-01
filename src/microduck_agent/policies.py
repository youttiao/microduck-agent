"""What the robot has installed, and what to call it.

``robotctl policy list --json`` is the robot's own answer to "what is on
this duck". It reports two things:

* the **slots** — the seven places a policy can run, and what is running in
  each;
* the **skills** — the one-shot policies, by name.

The site wants to show an owner "what did I put on this duck", so this module
turns that listing into the list the protocol describes. Three things have to
be worked out, and all three are upstream's own.

**What kind of policy is it.** The slot says. Upstream has seven slots and
each of them takes one kind of thing:

======================  ==========================================
slot                    class
======================  ==========================================
``ground_pick``         ``c`` — phase-driven, driven at a rate
``sitstand``            ``s`` — posture-flag
``walk``, ``stand``,    ``b`` — a perpetual gait
``kick_left``,
``kick_right``,
``roulade``
a skill (one-shot)      ``a``
======================  ==========================================

**Where did it come from.** The path says. Upstream lays fetched policies out
to mirror the repo:

    /// The layout mirrors the repo — `<org>/<name>/<revision>/` — which is what makes the
    /// path in `robotd.toml` say where a policy came from without anything having to look
    /// it up.

so ``/var/lib/robot/policies/youttiao/microduck-cmu43-walk/v3/alpha.onnx``
is the repo ``youttiao/microduck-cmu43-walk``, and nothing has to keep a
book about it. A path under ``/opt/robot/policies/current`` is the official
set, and a path anywhere else is a file somebody put on the robot by hand.

**Is it worth showing.** A slot that is *not* overridden is running the stock
policy the image shipped, which is not something the owner installed. So the
list is the overrides and the skills — everything on this duck that is not
how the duck came.
"""

from __future__ import annotations

import json
from typing import Any

#: Where the official policy set lives.
POLICY_DIR = "/opt/robot/policies/current"

#: Where a policy fetched from the Hub lives, laid out as `<org>/<name>/<rev>`.
POLICY_LIBRARY = "/var/lib/robot/policies"

#: The org whose policies are the official ones.
OFFICIAL_ORG = "pollen-robotics"

#: What kind of policy each slot holds.
SLOT_CLASS = {
    "ground_pick": "c",
    "sitstand": "s",
    "walk": "b",
    "stand": "b",
    "kick_left": "b",
    "kick_right": "b",
    "roulade": "b",
}


def repo_of(path: str | None) -> str | None:
    """The repo a policy came from, if the path says.

    The library is laid out as ``<org>/<name>/<revision>/``, so a path with
    fewer than three parts after the root is not one of ours and no repo is
    read out of it. ``None`` for the official set and for a file somebody put
    on the robot by hand: neither has a repo of its own.
    """
    if not path:
        return None
    prefix = POLICY_LIBRARY.rstrip("/") + "/"
    if not path.startswith(prefix):
        return None
    parts = path[len(prefix) :].split("/")
    if len(parts) < 3 or not parts[0] or not parts[1]:
        return None
    return f"{parts[0]}/{parts[1]}"


def origin_of(path: str | None) -> str:
    """``official``, ``community`` or ``local``, the way upstream decides it."""
    if not path:
        return "local"
    if path.startswith(POLICY_DIR):
        return "official"
    prefix = POLICY_LIBRARY.rstrip("/") + "/"
    if path.startswith(prefix):
        org = path[len(prefix) :].split("/", 1)[0]
        return "official" if org == OFFICIAL_ORG else "community"
    return "local"


def parse_listing(text: str) -> list[dict[str, Any]]:
    """The robot's installed policies, as the site shows them.

    An empty list when the listing cannot be read. The caller must treat that
    as "we do not know", not as "the robot has nothing" — the two are very
    different things to show an owner.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []

    out: list[dict[str, Any]] = []

    policies = data.get("policies")
    if isinstance(policies, dict):
        for slot in policies.get("slots") or []:
            if not isinstance(slot, dict):
                continue
            name = str(slot.get("slot") or "")
            if not name:
                continue
            # A slot that is not overridden is running the stock policy the
            # image shipped. That is not something the owner installed, and
            # listing it would put seven rows on every duck's page.
            if not slot.get("overridden"):
                continue
            path = slot.get("path")
            out.append(
                {
                    "name": name,
                    "repo": repo_of(path),
                    "class": SLOT_CLASS.get(name, "b"),
                    "origin": slot.get("origin") or origin_of(path),
                    "path": path,
                }
            )

    skills = data.get("skills")
    if isinstance(skills, dict):
        for skill in skills.get("skills") or []:
            if not isinstance(skill, dict):
                continue
            name = str(skill.get("name") or "")
            if not name:
                continue
            path = skill.get("path")
            out.append(
                {
                    "name": name,
                    "repo": repo_of(path),
                    "class": "a",
                    "origin": origin_of(path),
                    "path": path,
                }
            )
    return out
