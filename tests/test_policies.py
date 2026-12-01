"""What the owner's page shows: the policies on this duck.

Three things have to be worked out from `robotctl policy list --json`, and
all three are upstream's own: what kind of policy a slot holds, where it
came from, and whether it is worth showing at all.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from microduck_agent import policies  # noqa: E402

COMMUNITY = "/var/lib/robot/policies/youttiao/microduck-cmu43-pick/v3/alpha_pick.onnx"


def listing(slots: list[dict], skills: list[dict] | None = None) -> str:
    return json.dumps(
        {
            "policies": {
                "mode": "walk",
                "enabled": True,
                "slots": slots,
                "skills": [],
                "change_error": None,
            },
            "skills": {"skills": skills or [], "built_in": ["ground_pick", "sit_toggle"]},
        }
    )


def slot(name: str, path: str | None, overridden: bool = True) -> dict:
    # Upstream derives the origin FROM the path, so the listing agrees with
    # it by construction.
    return {
        "slot": name,
        "path": path,
        "origin": policies.origin_of(path),
        "overridden": overridden,
        "error": None,
    }


def test_a_slot_says_which_class_of_policy_it_holds():
    # The slot names are upstream's, and each takes one kind of thing.
    assert policies.SLOT_CLASS["ground_pick"] == "c"
    assert policies.SLOT_CLASS["sitstand"] == "s"
    assert policies.SLOT_CLASS["walk"] == "b"


def test_a_community_policy_says_which_repo_it_came_from():
    # The library is laid out to mirror the repo, so the path says where it
    # came from without anybody having to look it up.
    text = listing([slot("ground_pick", COMMUNITY)])
    entries = policies.parse_listing(text)
    assert entries == [
        {
            "name": "ground_pick",
            "repo": "youttiao/microduck-cmu43-pick",
            "class": "c",
            "origin": "community",
            "path": COMMUNITY,
        }
    ]


def test_a_stock_slot_is_not_listed():
    # A slot that is not overridden is running the policy the image shipped.
    # That is not something the owner installed, and listing it would put
    # seven rows on every duck's page.
    text = listing([slot("walk", "/opt/robot/policies/current/alpha_walking.onnx", False)])
    assert policies.parse_listing(text) == []


def test_the_official_set_is_official_and_has_no_repo():
    text = listing([slot("ground_pick", "/opt/robot/policies/current/alpha_ground_pick.onnx")])
    entry = policies.parse_listing(text)[0]
    assert entry["origin"] == "official"
    assert entry["repo"] is None


def test_a_file_somebody_put_on_the_robot_is_local():
    text = listing([slot("walk", "/home/woody/duck.onnx")])
    entry = policies.parse_listing(text)[0]
    assert entry["origin"] == "local"
    assert entry["repo"] is None


def test_a_skill_is_class_a():
    text = listing([], skills=[{"name": "polite-bow", "path": COMMUNITY, "duration": 1.2}])
    entry = policies.parse_listing(text)[0]
    assert entry["name"] == "polite-bow"
    assert entry["class"] == "a"
    assert entry["repo"] == "youttiao/microduck-cmu43-pick"


def test_a_skill_the_robot_ships_itself_has_no_path():
    text = listing([], skills=[{"name": "polite-bow", "duration": 1.2}])
    entry = policies.parse_listing(text)[0]
    assert entry["path"] is None
    assert entry["repo"] is None


def test_a_listing_that_cannot_be_read_is_empty():
    assert policies.parse_listing("not json") == []
    assert policies.parse_listing("[]") == []
    assert policies.parse_listing("") == []


def test_the_repo_is_not_read_out_of_a_path_that_is_not_in_the_library():
    assert policies.repo_of("/opt/robot/policies/current/alpha.onnx") is None
    assert policies.repo_of("/var/lib/robot/policies/only-an-org/x.onnx") is None
    assert policies.repo_of(None) is None
