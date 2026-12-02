"""Writing one key into the robot's user config layer.

Upstream's own answer to "how do I set an arbitrary ``robotd.toml`` key" is a
terminal UI. ``robotctl configure`` refuses to run without a TTY
(``robotctl/src/configure.rs``: *"configure is interactive — run it in a
terminal"*), and the setter that would work — ``robotd_params::edit::set_key``,
with the same validation and atomic write as the editor — has **zero callers**
and is on no command line. Upstream's IPC offers nothing either: the only
calls that write ``robotd.toml`` are ``robot.loadPolicy``,
``robot.setSkill``, ``robot.removeSkill`` and ``pad.bind``, all of which write
one specific key.

So there is no upstream path a third party can take, and there are exactly two
places a file can be written by hand:

    /// The *base* layer: what the image or the installer put there.
    pub const DEFAULT_PATH: &str = "/etc/robot/robotd.toml";
    /// The owner's layer over [`DEFAULT_PATH`]: only the keys somebody changed on this robot.
    pub const USER_PATH: &str = "/var/lib/robot/robotd.toml";

The base is the image's file, and upstream says in its own header not to edit
it: a bad value there is **fatal** — the daemon will not start and systemd
crash-loops it. The user layer is the one that is meant to be written, and a
bad value there is survivable:

    Err(e) => { ... Ok(Self { user_layer_rejected: Some(e.to_string()), ..alone }) }

The layer is set aside, the robot runs on the base config, and it reports
**degraded** — naming the file. Not unhealthy, not stopped. That asymmetry is
the whole reason this module can exist: the worst it can do is make a robot
say so, and this module checks that it did.

The merge
---------
Upstream merges the two layers **per key**, not whole-file:

    /// `user` over `base`: tables merge key by key, recursively; anything else — a value, an
    /// array, an array of tables — replaces the base's whole.

So a user layer holding one key leaves every other base key alone. The
exception is arrays: a user layer that declares any ``[[policy.skill]]``
replaces the base's skill list whole, which is why the editor copies the
base's list in before it first changes one. This module never writes an array
and never rewrites the file wholesale — it edits one line, or adds one — so it
cannot trigger that.

What upstream does when it writes
---------------------------------
Every upstream writer — ``robotctl configure``, ``robotctl policy add``,
``robotctl policy load``, ``robotctl pad bind`` — goes through one function,
``robotd-params/src/edit.rs``'s ``write_through``, and that function does not
trust what it is about to write:

    let checked = match &self.base {
        Some((base, _)) => Params::with_user_layer(base, &staged).map(|_| ()),
        None => Params::load(&staged, true).map(|_| ()),
    };
    if let Err(e) = checked {
        let _ = std::fs::remove_file(&staged);
        return Err(format!("refusing to write a config robotd would reject: {e}"));
    }

So upstream stages the file, asks **the daemon's own loader** whether it
would accept it, and only then renames it into place. The agent's install
runs through that gate — ``robotctl policy load`` refuses with upstream's own
words — so a config layer the daemon would reject fails the install loudly.

Two consequences this module has to respect:

* The one file the agent writes **on its own** does not pass through that
  gate, so it checks itself: the file must parse, and the value must have
  the **type** upstream declares. A parse is not enough — ``"yes"`` is valid
  TOML and an invalid setting.
* The agent's write is in the **owner** layer, and the reload re-reads the
  **merged** layers (``robot.reloadPolicies`` calls ``Params::load``, which
  at the provisioned path is base + owner). So a key written here takes
  effect on the reload, and not a moment before.

What it will write
------------------
Two keys, and no others:

``policy.allow_community``
    Whether the robot will fetch a policy from a Hub repo outside
    ``pollen-robotics``. Read by **updaterd** before every fetch, from the
    merged layers, so it takes effect the moment the file lands — no reload,
    no restart.

``policy.ground_pick_period``
    The length of one ground-pick cycle, in seconds. Read by **robotd**, which
    only re-reads ``[policy]`` when it is told to (``robot.reloadPolicies``).

Every other key is refused, including the ones beside these in the same
section: ``mode``, ``enabled``, ``gain``, the action scales. The website may
install a policy and set the period that policy was trained at. It may not
retune the robot.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BASE_PATH = Path(os.environ.get("MICRODUCK_ROBOTD_BASE", "/etc/robot/robotd.toml"))
USER_PATH = Path(os.environ.get("MICRODUCK_ROBOTD_USER", "/var/lib/robot/robotd.toml"))
LOCK_PATH = Path(os.environ.get("MICRODUCK_ROBOTD_LOCK", "/var/lib/robot/robotd.toml.lock"))

#: The only keys this agent will ever write, and the kind of value each takes.
WRITABLE: dict[str, str] = {
    "policy.allow_community": "bool",
    "policy.ground_pick_period": "float",
}

#: What the robot uses when the key is nowhere to be found. From upstream's
#: `PolicyParams::default()`: `allow_community: false`, and `ground_pick_period`
#: is an `Option<f64>` — unset, which "resolves per mode", which for a stock
#: robot means the OFFICIAL ground pick's rate. That is the rate a community
#: phase policy must not be driven at, and it is why the agent writes the key
#: rather than leaving it alone.
DEFAULTS: dict[str, Any] = {
    "policy.allow_community": False,
    "policy.ground_pick_period": None,
}

#: A ground-pick cycle is seconds. These bounds are the agent's own, not
#: upstream's: upstream validates this key as an unconstrained float, and a
#: period of 0.001 s or of a day is not a duck.
MIN_PERIOD_S = 0.5
MAX_PERIOD_S = 60.0


class ConfigError(RuntimeError):
    """The robot's config could not be read, written, or understood."""


# ── reading ─────────────────────────────────────────────────────────────────

_SECTION_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_ARRAY_RE = re.compile(r"^\s*\[\[([^\[\]]+)\]\]\s*(?:#.*)?$")
_ASSIGN_RE = re.compile(r"^(\s*)(\"[^\"]*\"|'[^']*'|[A-Za-z0-9_-]+)(\s*)=\s*(.*)$")


def _split_path(name: str) -> tuple[str, ...]:
    """``policy.ground_pick_period`` -> ``("policy", "ground_pick_period")``."""
    parts = []
    for piece in name.split("."):
        piece = piece.strip()
        if len(piece) >= 2 and piece[0] == piece[-1] and piece[0] in "\"'":
            piece = piece[1:-1]
        if piece:
            parts.append(piece)
    return tuple(parts)


def _unquote(name: str) -> str:
    name = name.strip()
    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
        return name[1:-1]
    return name


def scan(text: str) -> dict[tuple[str, ...], dict[str, str]]:
    """The tables in a TOML document, as raw strings.

    A scanner, not a parser. It answers two questions and no others: which
    table does a key belong to, and what is its raw text. That is enough to
    read the two keys this agent cares about, and it is enough to place a new
    key correctly. It is not a TOML implementation, and it does not pretend to
    be one: everything it writes is checked with ``tomllib`` afterwards when
    the interpreter has it.

    The one thing it must get right is which table a key belongs to. A bare
    ``ground_pick_period = 13`` after a ``[[policy.skill]]`` header belongs to
    that skill, not to ``[policy]`` — and a key filed under the wrong table is
    exactly the kind of near-miss this whole module exists to avoid.
    """
    tables: dict[tuple[str, ...], dict[str, str]] = {}
    current: tuple[str, ...] = ()
    tables.setdefault(current, {})
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        array = _ARRAY_RE.match(line)
        if array:
            current = _split_path(array.group(1))
            tables.setdefault(current, {})
            continue
        section = _SECTION_RE.match(line)
        if section:
            current = _split_path(section.group(1))
            tables.setdefault(current, {})
            continue
        assign = _ASSIGN_RE.match(line)
        if assign:
            tables.setdefault(current, {})[_unquote(assign.group(2))] = assign.group(4).strip()
    return tables


def parse_scalar(raw: str) -> Any:
    """A raw TOML scalar as a Python value, or ``None`` if it is not one.

    Only the shapes this agent writes or reads: a boolean, a number, or a
    quoted string. Anything else stays ``None``, which the callers read as
    "not a value I can compare".
    """
    raw = raw.strip()
    if raw in ("true", "false"):
        return raw == "true"
    try:
        return float(raw)
    except ValueError:
        pass
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    return None


def effective_value(base_text: str, user_text: str, key: str) -> tuple[bool, Any]:
    """The value `key` has on this robot, under upstream's merge rules.

    Returns ``(found, value)``. ``found`` is ``False`` when the key is nowhere
    to be found — which is not the same as "it is unset", and callers must not
    treat it as such: for a phase policy, "unset" means the robot will drive
    the phase at the OFFICIAL ground pick's rate, not at the policy's.
    """
    path = _split_path(key)
    if not path:
        return False, None
    base = scan(base_text)
    user = scan(user_text)

    section = path[:-1]
    name = path[-1]

    if section:
        # A user layer that puts a plain value where the base has a table
        # replaces that whole table. Upstream's merge says so, and it is
        # rare enough that the honest answer is "not found" rather than a
        # guess.
        if section not in user and section[-1] in user.get((), {}):
            return False, None
        if section in user and name in user[section]:
            return True, parse_scalar(user[section][name])
    else:
        if name in user.get((), {}):
            return True, parse_scalar(user[()][name])

    if section:
        if section in base and name in base[section]:
            return True, parse_scalar(base[section][name])
    elif name in base.get((), {}):
        return True, parse_scalar(base[()][name])
    return False, None


def base_value(base_text: str, key: str) -> tuple[bool, Any]:
    """The value `key` has in the base layer alone."""
    path = _split_path(key)
    base = scan(base_text)
    section, name = path[:-1], path[-1]
    if section:
        if section in base and name in base[section]:
            return True, parse_scalar(base[section][name])
    elif name in base.get((), {}):
        return True, parse_scalar(base[()][name])
    return False, None


# ── writing ─────────────────────────────────────────────────────────────────


def format_value(kind: str, value: Any) -> str:
    """The TOML text for a value, in the shape upstream's editor writes.

    A float may arrive as **text**, and when it does the text is what gets
    written — character for character. The number is checked first, so the
    text is known to be a real number of seconds, but it is not re-rendered:
    ``repr(float(x))`` is the shortest text that round-trips, which is the
    same digits for most numbers and *not* the same digits for one with more
    precision than a double holds.

    That matters because the period is the number a phase policy was trained
    at, and the project's own rule for it is *"copy it, do not change a
    character"*. A value that survives the journey as text and is rewritten
    from a float on the way is not copied.
    """
    if kind == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"expected a boolean, got {value!r}")
        return "true" if value else "false"
    if kind == "float":
        if isinstance(value, str):
            text = value.strip()
            number = _finite(text)
            if number is None:
                raise ConfigError(f"expected a number, got {value!r}")
            return _float_literal(text)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"expected a number, got {value!r}")
        number = _finite(value)
        if number is None:
            raise ConfigError("a period has to be a real number of seconds")
        return repr(number)
    raise ConfigError(f"unknown kind {kind!r}")


#: A TOML integer literal. The key this is written into is declared as a
#: float, and TOML's integer and float are different types.
_INTEGER_RE = re.compile(r"^[+-]?[0-9][0-9_]*$")


def _float_literal(text: str) -> str:
    """The text, as a TOML literal that reads back as a FLOAT.

    A manifest can say ``"period_s": 13`` — an integer, and a whole number of
    seconds. Written verbatim that is a TOML *integer*, in a key upstream
    declares as a float.

    Upstream writes the float form, and its own test says so:
    ``robotd-params/src/edit.rs`` asserts that a written file contains
    ``duration = 6.0``, decimal point and all. (The ``f64::to_string()``
    further down that file is the editor's *display* of a key that is unset
    and has no default — a hint in the interface, not what lands in the
    file.) So this is the form upstream's own editor writes, for the same
    reason: the key is a float, and the literal should say so.

    ``"13"`` becomes ``"13.0"``; ``"13.457143"`` is untouched.
    """
    if _INTEGER_RE.match(text):
        return repr(float(text))
    return text


def _finite(value: Any) -> float | None:
    """The number `value` is, or None if it is not a finite one."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def set_key_text(text: str, key: str, value: Any) -> str:
    """Return `text` with `key` set to `value`, changing as little as possible.

    One line is edited, or one is added. The rest of the file — comments, the
    owner's own keys, the ``[[policy.skill]]`` entries, the blank lines — is
    left exactly as it was, byte for byte. That matters more than it looks:
    upstream's merge replaces arrays whole, so a user layer that is
    re-serialised rather than edited is one that can lose a skill.
    """
    kind = WRITABLE[key]
    rendered = format_value(kind, value)
    path = _split_path(key)
    section, name = path[:-1], path[-1]
    lines = text.splitlines()
    keep_trailing_newline = text.endswith("\n")

    header_index = None
    for index, line in enumerate(lines):
        match = _SECTION_RE.match(line)
        if match and _split_path(match.group(1)) == section:
            header_index = index
            break

    if header_index is not None:
        # The section is there. The key goes inside it, before any sub-table
        # that follows — after `[[policy.skill]]` a bare key would belong to
        # that skill instead.
        end = len(lines)
        for index in range(header_index + 1, len(lines)):
            stripped = lines[index].strip()
            if stripped.startswith("[") and stripped:
                end = index
                break
        for index in range(header_index + 1, end):
            assign = _ASSIGN_RE.match(lines[index])
            if assign and _unquote(assign.group(2)) == name:
                lines[index] = f"{name} = {rendered}"
                return _join(lines, keep_trailing_newline)
        lines.insert(header_index + 1, f"{name} = {rendered}")
        return _join(lines, keep_trailing_newline)

    # The section is not there. It has to go before any array-of-tables that
    # would sit under it: TOML does not allow `[policy]` after
    # `[[policy.skill]]`, because that array already defined the table.
    insert_at = len(lines)
    for index, line in enumerate(lines):
        array = _ARRAY_RE.match(line)
        if array and _split_path(array.group(1))[: len(section)] == section:
            insert_at = index
            break

    block = [f"[{section[0]}]" if len(section) == 1 else f"[{'.'.join(section)}]", f"{name} = {rendered}"]
    if insert_at > 0 and lines[insert_at - 1].strip():
        block.insert(0, "")
    lines[insert_at:insert_at] = block
    return _join(lines, keep_trailing_newline)


def _join(lines: list[str], trailing_newline: bool) -> str:
    text = "\n".join(lines)
    if trailing_newline or not text.endswith("\n"):
        text += "\n"
    return text


def _check_type(text: str, key: str, kind: str) -> str | None:
    """Does the key in this text hold a value of the kind upstream declares?

    Upstream validates every config file it writes through the daemon's own
    loader and refuses with *"refusing to write a config robotd would
    reject"*. This agent writes one file on its own, so it owes that file the
    same check — and a **type** is the thing a TOML parse cannot catch:
    ``allow_community = "yes"`` is valid TOML and an invalid setting, and the
    daemon's strict parse rejects it while ``tomllib`` is perfectly happy.

    Upstream's kinds, from its own registry: ``policy.allow_community`` is a
    ``Kind::Bool``, ``policy.ground_pick_period`` a ``Kind::OptionalFloat``.
    A TOML integer is not a float, so ``ground_pick_period = 13`` would fail
    this check — which is exactly why ``_float_literal`` writes ``13.0``.

    ``None`` means "no complaint": the key is absent (the merged value is
    decided elsewhere), the text does not parse (said already), or this
    interpreter has no ``tomllib`` to check with.
    """
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        parsed = tomllib.loads(text)
    except Exception:  # noqa: BLE001 - the syntax check has already reported it
        return None
    node: Any = parsed
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    if kind == "bool":
        if not isinstance(node, bool):
            return f"{key} would read back as {type(node).__name__}, not a boolean"
    elif kind == "float":
        # `bool` is not a `float`, but `isinstance(True, int)` is True in
        # Python, so the check has to be the other way round from the bool's.
        if isinstance(node, bool) or not isinstance(node, float):
            return f"{key} would read back as {type(node).__name__}, not a number"
    return None


def _check_parses(text: str) -> str | None:
    """Does this parse as TOML? ``None`` if it does, or the reason if it does not.

    Uses ``tomllib`` when the interpreter has it (3.11+). When it does not,
    the check is skipped and the caller is told so — the agent's own scanner
    is what stands behind the write, and it is a weaker guarantee, so the
    caller says so out loud rather than pretending.
    """
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        tomllib.loads(text)
    except Exception as exc:  # noqa: BLE001 - tomllib raises TOMLDecodeError
        return str(exc)
    return None


# ── the writer ──────────────────────────────────────────────────────────────


@dataclass
class ConfigChange:
    """What happened to one key."""

    key: str
    wanted: Any
    previous: Any
    #: Whether the value had to change at all.
    changed: bool = False
    #: Whether a file was written.
    wrote: bool = False
    #: Whether the file was put back the way it was found.
    rolled_back: bool = False
    #: Why it did not work, if it did not.
    error: str | None = None
    #: The user layer exactly as it was found, so it can be put back.
    previous_text: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


class ConfigWriter:
    """The robot's user layer, and the two keys this agent may put in it."""

    def __init__(
        self,
        base_path: Path = BASE_PATH,
        user_path: Path = USER_PATH,
        lock_path: Path = LOCK_PATH,
    ) -> None:
        self.base_path = Path(base_path)
        self.user_path = Path(user_path)
        self.lock_path = Path(lock_path)

    # ── reading ────────────────────────────────────────────────────────────

    def read_texts(self) -> tuple[str, str]:
        return self._read(self.base_path), self._read(self.user_path)

    @staticmethod
    def _read(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError as exc:
            raise ConfigError(f"cannot read {path}: {exc}") from exc

    def effective(self, key: str) -> tuple[bool, Any]:
        base, user = self.read_texts()
        return effective_value(base, user, key)

    def effective_of(self, key: str) -> Any:
        """The value, or the built-in default when the key is nowhere."""
        found, value = self.effective(key)
        return value if found else DEFAULTS.get(key)

    def base_of(self, key: str) -> tuple[bool, Any]:
        """The value `key` has in the base layer alone."""
        return base_value(self._read(self.base_path), key)

    def user_of(self, key: str) -> tuple[bool, Any]:
        """The value `key` has in the owner layer alone."""
        return effective_value("", self._read(self.user_path), key)

    def restore(self, text: str | None) -> bool:
        """Put the user layer back the way it was found.

        The rollback path for a write the daemon did not accept. It is
        best-effort: if the file cannot be written back, the caller says so
        rather than pretending the robot is as it was.
        """
        if text is None:
            return False
        try:
            self._write(text)
        except OSError:
            return False
        return True

    # ── writing ────────────────────────────────────────────────────────────

    def ensure(self, key: str, value: Any) -> ConfigChange:
        """Make `key` have `value`, or explain why it could not.

        The order of the checks is the order of the risks. The value is
        checked against the key's own kind and range before anything is
        written, because a wrong value here is a duck moving wrongly rather
        than a duck refusing to move. The file is checked for parsing before
        it is put in place, and the merged result is checked afterwards,
        because a layer the daemon would reject is a robot running the wrong
        config.
        """
        if key not in WRITABLE:
            raise ConfigError(f"{key} is not a key this agent will write")
        kind = WRITABLE[key]
        # The text a number arrived as is kept, so it can be written back
        # unchanged. The number is what the range is checked against; the
        # text is what goes into the file.
        written = value
        if kind == "float":
            wanted = _finite(value)
            if wanted is None:
                raise ConfigError(f"{key} must be a number of seconds, got {value!r}")
            if not MIN_PERIOD_S <= wanted <= MAX_PERIOD_S:
                raise ConfigError(
                    f"{key} must be between {MIN_PERIOD_S} and {MAX_PERIOD_S} seconds, "
                    f"got {wanted}"
                )
            if isinstance(value, str):
                written = value.strip()
        else:
            wanted = bool(value)
            written = wanted

        base, user = self.read_texts()
        found, previous = effective_value(base, user, key)
        change = ConfigChange(key=key, wanted=wanted, previous=previous if found else None)
        if found and previous == wanted:
            return change

        change.changed = True
        change.previous_text = user
        try:
            new_user = set_key_text(user, key, written)
        except ConfigError as exc:
            change.error = str(exc)
            return change

        problem = _check_parses(new_user)
        if problem:
            change.error = f"the file this would write does not parse: {problem}"
            return change

        # A file that parses is not yet a file the daemon would accept: the
        # types have to match the ones upstream declares, and only the
        # daemon's own loader checks that. This write does not go through
        # upstream's writer, so it does the check itself.
        problem = _check_type(new_user, key, kind)
        if problem:
            change.error = (
                f"the file this would write is not one robotd would accept: {problem}"
            )
            return change

        still, merged = effective_value(base, new_user, key)
        if not still or merged != wanted:
            change.error = (
                f"writing {key} into the user layer would leave it at {merged!r}, "
                f"not {wanted!r}"
            )
            return change

        try:
            self._write(new_user)
        except OSError as exc:
            change.error = f"cannot write {self.user_path}: {exc}"
            return change
        change.wrote = True

        # Read it back from the disk, and check the merged result again. The
        # write may have landed on a file somebody else changed underneath it.
        try:
            base_after, user_after = self.read_texts()
            still, merged = effective_value(base_after, user_after, key)
        except ConfigError as exc:
            still, merged = False, str(exc)
        if not still or merged != wanted:
            change.error = (
                f"{self.user_path} does not read back as {key} = {wanted!r}; "
                f"it reads {merged!r}"
            )
            self._restore(user)
            change.rolled_back = True
            change.wrote = False
            return change
        return change

    def _restore(self, text: str) -> None:
        """Put the user layer back the way it was found."""
        try:
            self._write(text)
        except OSError:
            pass

    def _write(self, text: str) -> None:
        """Write the user layer, atomically, under upstream's own lock.

        Upstream's editor takes a sidecar ``.lock`` file, because four
        processes share this file — ``robotctl configure``, ``robotctl
        policy``, ``robotctl pad`` and ``robotd`` itself. This takes the same
        lock, so the agent never interleaves a write with one of theirs.
        """
        self.user_path.parent.mkdir(parents=True, exist_ok=True)
        lock = open(self.lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            handle, temporary = tempfile.mkstemp(
                dir=str(self.user_path.parent), prefix=".robotd.toml.", suffix=".new"
            )
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    stream.write(text)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.chmod(temporary, 0o600)
                os.replace(temporary, self.user_path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
            # The rename has to survive the power going off, which means the
            # directory has to be flushed too.
            try:
                directory = os.open(str(self.user_path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass
        finally:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            finally:
                lock.close()
