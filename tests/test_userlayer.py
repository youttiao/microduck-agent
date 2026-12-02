"""The robot's user config layer: the one file the agent may write.

Every test here is about the same thing. The agent changes ONE key in the
robot's owner layer, and nothing else in that file — not the owner's own
settings, not the skills, not the comments, and above all not the base layer,
which is the image's file and whose failure mode is a daemon that will not
start.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from microduck_agent import userlayer  # noqa: E402


def make_writer(tmp_path: Path) -> userlayer.ConfigWriter:
    return userlayer.ConfigWriter(
        base_path=tmp_path / "etc" / "robotd.toml",
        user_path=tmp_path / "lib" / "robotd.toml",
        lock_path=tmp_path / "lib" / "robotd.toml.lock",
    )


# ── editing ──────────────────────────────────────────────────────────────────


def test_a_key_is_added_to_the_section_that_is_already_there():
    text = "[policy]\nwalk = \"official\"\n\n[control]\nhz = 50\n"
    out = userlayer.set_key_text(text, "policy.ground_pick_period", 13.457143)
    assert "ground_pick_period = 13.457143" in out
    assert "walk = \"official\"" in out
    assert "hz = 50" in out


def test_a_key_is_replaced_where_it_stands():
    text = "[policy]\n# the phase rate\nground_pick_period = 4.0\nwalk = \"x\"\n"
    out = userlayer.set_key_text(text, "policy.ground_pick_period", 13.457143)
    assert "ground_pick_period = 13.457143" in out
    assert "4.0" not in out
    assert "# the phase rate" in out
    assert "walk = \"x\"" in out


def test_a_section_that_is_not_there_is_created():
    text = "[control]\nhz = 50\n"
    out = userlayer.set_key_text(text, "policy.allow_community", True)
    assert "[policy]" in out
    assert "allow_community = true" in out
    assert "hz = 50" in out


def test_a_key_never_lands_inside_an_array_of_tables():
    # After `[[policy.skill]]` a bare key belongs to that skill, not to
    # `[policy]`. A key filed under the wrong table is a setting that is
    # there and does nothing.
    text = "[[policy.skill]]\nname = \"bow\"\n"
    out = userlayer.set_key_text(text, "policy.ground_pick_period", 13.457143)
    lines = out.splitlines()
    key_line = lines.index("ground_pick_period = 13.457143")
    section_line = lines.index("[policy]")
    skill_line = lines.index("[[policy.skill]]")
    assert section_line < key_line < skill_line


def test_a_section_is_created_before_the_array_that_would_own_it():
    text = "[[policy.skill]]\nname = \"bow\"\n"
    out = userlayer.set_key_text(text, "policy.allow_community", True)
    # `[policy]` after `[[policy.skill]]` is not TOML: the array already
    # defined the table.
    assert out.index("[policy]") < out.index("[[policy.skill]]")


def test_the_owners_own_settings_survive():
    text = (
        "# Settings changed on this robot.\n"
        "[bus]\n"
        "impact_guard = true\n"
        "impact_guard_brake_ms = 50\n"
        "\n"
        "[[policy.skill]]\n"
        'name = "polite-bow"\n'
        "duration_s = 1.2\n"
    )
    out = userlayer.set_key_text(text, "policy.allow_community", True)
    for line in (
        "# Settings changed on this robot.",
        "impact_guard = true",
        "impact_guard_brake_ms = 50",
        "[[policy.skill]]",
        'name = "polite-bow"',
        "duration_s = 1.2",
    ):
        assert line in out


# ── reading ──────────────────────────────────────────────────────────────────


def test_the_user_layer_wins_over_the_base():
    base = "[policy]\nallow_community = false\n"
    user = "[policy]\nallow_community = true\n"
    found, value = userlayer.effective_value(base, user, "policy.allow_community")
    assert found is True
    assert value is True


def test_the_base_is_used_when_the_user_layer_says_nothing():
    base = "[policy]\nground_pick_period = 4.0\n"
    found, value = userlayer.effective_value(base, "", "policy.ground_pick_period")
    assert found is True
    assert value == 4.0


def test_a_key_that_is_nowhere_is_not_found():
    # Not the same as "it is unset": for a phase policy, unset means the
    # robot will drive the phase at the OFFICIAL ground pick's rate.
    found, value = userlayer.effective_value("", "", "policy.ground_pick_period")
    assert found is False
    assert value is None


def test_a_key_inside_a_skill_is_not_the_policy_key():
    base = ""
    user = "[[policy.skill]]\nground_pick_period = 4.0\n"
    found, _ = userlayer.effective_value(base, user, "policy.ground_pick_period")
    assert found is False


def test_a_table_replaced_by_a_plain_value_takes_the_base_with_it():
    # Upstream's merge: a value in the user layer replaces the base's whole
    # table. So the base's policy keys are gone with it.
    base = "[policy]\nallow_community = true\n"
    user = "policy = \"nonsense\"\n"
    found, _ = userlayer.effective_value(base, user, "policy.allow_community")
    assert found is False


# ── writing ──────────────────────────────────────────────────────────────────


def test_ensure_writes_the_key_and_leaves_everything_else(tmp_path):
    writer = make_writer(tmp_path)
    writer.user_path.parent.mkdir(parents=True, exist_ok=True)
    writer.user_path.write_text("[bus]\nimpact_guard = true\n", encoding="utf-8")

    change = writer.ensure("policy.ground_pick_period", 13.457143)
    assert change.error is None
    assert change.changed is True
    text = writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 13.457143" in text
    assert "impact_guard = true" in text


def test_ensure_leaves_the_file_alone_when_the_value_already_matches(tmp_path):
    writer = make_writer(tmp_path)
    writer.ensure("policy.allow_community", True)
    before = writer.user_path.read_text(encoding="utf-8")

    change = writer.ensure("policy.allow_community", True)
    assert change.changed is False
    assert change.wrote is False
    assert writer.user_path.read_text(encoding="utf-8") == before


def test_ensure_refuses_a_key_it_does_not_own(tmp_path):
    writer = make_writer(tmp_path)
    with pytest.raises(userlayer.ConfigError):
        writer.ensure("policy.mode", "roller")
    with pytest.raises(userlayer.ConfigError):
        writer.ensure("safety.fall_gravity_z", 9.0)
    assert not writer.user_path.exists()


def test_ensure_refuses_a_period_that_is_not_a_number_of_seconds(tmp_path):
    writer = make_writer(tmp_path)
    with pytest.raises(userlayer.ConfigError):
        writer.ensure("policy.ground_pick_period", 0.001)
    with pytest.raises(userlayer.ConfigError):
        writer.ensure("policy.ground_pick_period", 3600.0)
    assert not writer.user_path.exists()


def test_the_write_leaves_no_debris_behind(tmp_path):
    writer = make_writer(tmp_path)
    writer.ensure("policy.allow_community", True)
    leftovers = [p.name for p in writer.user_path.parent.iterdir() if p.name != writer.user_path.name]
    assert leftovers == ["robotd.toml.lock"], leftovers


def test_the_write_takes_the_lock_upstream_takes(tmp_path):
    # Four processes share this file — robotctl configure, robotctl policy,
    # robotctl pad and robotd. Upstream's editor takes a sidecar lock; so
    # does this.
    writer = make_writer(tmp_path)
    writer.ensure("policy.allow_community", True)
    assert writer.lock_path.exists()


def test_restore_puts_the_file_back(tmp_path):
    writer = make_writer(tmp_path)
    writer.user_path.parent.mkdir(parents=True, exist_ok=True)
    original = "[bus]\nimpact_guard = true\n"
    writer.user_path.write_text(original, encoding="utf-8")

    writer.ensure("policy.allow_community", True)
    assert writer.user_path.read_text(encoding="utf-8") != original

    assert writer.restore(original) is True
    assert writer.user_path.read_text(encoding="utf-8") == original


def test_the_base_layer_is_never_written(tmp_path):
    writer = make_writer(tmp_path)
    writer.base_path.parent.mkdir(parents=True, exist_ok=True)
    writer.base_path.write_text("[policy]\nwalk = \"x\"\n", encoding="utf-8")
    before = writer.base_path.read_text(encoding="utf-8")

    writer.ensure("policy.allow_community", True)
    assert writer.base_path.read_text(encoding="utf-8") == before


def test_a_period_that_arrives_as_text_is_written_as_it_arrived(tmp_path):
    # The period is the number a phase policy was trained at, and the rule
    # for it is "copy it, do not change a character". Re-rendering it from a
    # float is not copying it: repr(float(x)) is the shortest text that
    # round-trips, which is the same digits for most numbers and NOT the
    # same digits for one with more precision than a double holds.
    writer = make_writer(tmp_path)
    change = writer.ensure("policy.ground_pick_period", "2.718281828459045235")
    assert change.error is None
    written = writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 2.718281828459045235" in written


def test_a_period_that_arrives_as_text_is_still_range_checked(tmp_path):
    writer = make_writer(tmp_path)
    with pytest.raises(userlayer.ConfigError):
        writer.ensure("policy.ground_pick_period", "0.001")
    with pytest.raises(userlayer.ConfigError):
        writer.ensure("policy.ground_pick_period", "not a number")
    assert not writer.user_path.exists()


def test_a_period_that_arrives_as_a_number_is_written_from_it(tmp_path):
    writer = make_writer(tmp_path)
    writer.ensure("policy.ground_pick_period", 13.457143)
    written = writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 13.457143" in written


def test_a_period_that_is_a_whole_number_is_written_as_a_float(tmp_path):
    # A manifest can say `"period_s": 13` — an integer. Written verbatim that
    # is a TOML *integer*, in a key upstream declares as a float. Serde would
    # take it, but the literal should say what it is.
    writer = make_writer(tmp_path)
    writer.ensure("policy.ground_pick_period", "13")
    written = writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 13.0" in written
    assert "ground_pick_period = 13\n" not in written


def test_a_period_with_a_fraction_is_written_as_it_arrived(tmp_path):
    writer = make_writer(tmp_path)
    writer.ensure("policy.ground_pick_period", "13.457143")
    written = writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 13.457143" in written


def test_a_period_in_exponent_form_is_left_alone(tmp_path):
    # "1e3" is already a TOML float; an exponent is not an integer literal.
    writer = make_writer(tmp_path)
    writer.ensure("policy.ground_pick_period", "1e1")
    written = writer.user_path.read_text(encoding="utf-8")
    assert "ground_pick_period = 1e1" in written


def test_the_written_file_is_valid_toml(tmp_path):
    # The daemon parses this file with `deny_unknown_fields`. A file it
    # rejects is a robot that runs the wrong config and says it is degraded.
    import tomllib

    writer = make_writer(tmp_path)
    writer.user_path.parent.mkdir(parents=True, exist_ok=True)
    writer.user_path.write_text(
        "[[policy.skill]]\nname = \"bow\"\n", encoding="utf-8"
    )
    writer.ensure("policy.ground_pick_period", 13.457143)
    parsed = tomllib.loads(writer.user_path.read_text(encoding="utf-8"))
    assert parsed["policy"]["ground_pick_period"] == 13.457143
    assert parsed["policy"]["skill"][0]["name"] == "bow"


# ── the type ──────────────────────────────────────────────────────────────────
#
# Upstream validates every config file it writes through the daemon's own
# loader and refuses with *"refusing to write a config robotd would reject"*.
# The agent's own write is the one that does not go through that gate, so it
# checks the type itself: a value can be valid TOML and still be a setting
# the daemon will not accept.


def test_a_quoted_yes_is_valid_toml_and_not_a_setting():
    assert userlayer._check_type(
        '[policy]\nallow_community = "yes"\n', "policy.allow_community", "bool"
    ) is not None


def test_a_real_boolean_is_the_right_type():
    assert (
        userlayer._check_type(
            "[policy]\nallow_community = true\n", "policy.allow_community", "bool"
        )
        is None
    )


def test_a_whole_number_of_seconds_is_an_integer_not_a_float():
    # Upstream declares this key a float. `13` is a TOML integer, and while
    # serde would take it, the daemon's editor writes `13.0` and so does the
    # agent — a file that reads back as an integer is not the file it wrote.
    assert userlayer._check_type(
        "[policy]\nground_pick_period = 13\n", "policy.ground_pick_period", "float"
    ) is not None
    assert (
        userlayer._check_type(
            "[policy]\nground_pick_period = 13.0\n", "policy.ground_pick_period", "float"
        )
        is None
    )


def test_a_quoted_number_is_not_a_number():
    assert userlayer._check_type(
        '[policy]\nground_pick_period = "13"\n', "policy.ground_pick_period", "float"
    ) is not None


def test_a_key_that_is_not_there_is_not_a_type_problem():
    # Whether the key is set at all is decided by the merged value, not here.
    assert (
        userlayer._check_type("[policy]\n", "policy.ground_pick_period", "float")
        is None
    )


def test_a_file_that_does_not_parse_is_left_to_the_syntax_check():
    assert (
        userlayer._check_type("[policy\nbroken", "policy.allow_community", "bool")
        is None
    )


def test_the_file_the_agent_writes_would_pass_the_type_check(tmp_path):
    writer = make_writer(tmp_path)
    writer.ensure("policy.allow_community", True)
    writer.ensure("policy.ground_pick_period", "13")
    text = writer.user_path.read_text(encoding="utf-8")
    assert userlayer._check_type(text, "policy.allow_community", "bool") is None
    assert userlayer._check_type(text, "policy.ground_pick_period", "float") is None


def test_ensure_refuses_a_file_the_daemon_would_reject(tmp_path, monkeypatch):
    # The agent's write is the one write that does not pass through
    # upstream's validating writer, so it has to catch what that writer
    # would have caught.
    monkeypatch.setattr(userlayer, "format_value", lambda kind, value: '"yes"')
    writer = make_writer(tmp_path)
    change = writer.ensure("policy.allow_community", True)
    assert change.error is not None
    assert "robotd would accept" in change.error
    assert not writer.user_path.exists()

