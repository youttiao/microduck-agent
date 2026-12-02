"""The one conversation the agent has with robotd itself.

``robotd`` re-reads ``[policy]`` from disk only when it is told to:

    // Re-read `[policy]` from disk, so a skill added since startup is one this robot has
    // without a restart.
    //
    // **Only `[policy]`, and the mode is kept.**

and the only thing that tells it to is ``robot.reloadPolicies``. Upstream's
``robotctl`` has no subcommand for it — it is issued internally after
``robotctl policy add`` and ``robotctl policy remove``, over the socket, by
the tool that happened to be there. So the agent speaks the daemon's own
protocol, over the daemon's own socket, for the one call it needs.

The protocol, from ``duck-ipc-proto``:

* JSON-RPC 2.0, one JSON object per line, both ways. Upstream's server reads
  with ``BufReader::lines()`` and writes with a trailing newline.
* The socket is ``/run/robotd.sock``, mode 0660, group ``robot``.
* A request is ``{"jsonrpc":"2.0","id":N,"method":"...","params":{...}}``.
* A reply is ``{"jsonrpc":"2.0","id":N,"result":{...}}`` or
  ``{"jsonrpc":"2.0","id":N,"error":{"code":N,"message":"..."}}``.

The agent does not re-implement this protocol for anything else, and it does
not get to choose which methods it may call: there is one, and it exists only
because the agent may write a key that ``robotd`` has to be told to re-read.
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

SOCKET_PATH = Path(os.environ.get("MICRODUCK_ROBOTD_SOCKET", "/run/robotd.sock"))

#: Upstream's `proto::API_VERSION`. The daemon answers a hello with its own,
#: so a mismatch is visible rather than silent.
API_VERSION = 70

#: Upstream's `proto::method::ROBOT_RELOAD_POLICIES`.
METHOD_RELOAD = "robot.reloadPolicies"
METHOD_HELLO = "hello"

#: Upstream's `MAX_LINE` in robotd. A reply longer than this is not a reply.
MAX_LINE = 64 * 1024


class IpcError(RuntimeError):
    """robotd could not be reached, or would not answer the way it should."""


def _read_reply(sock: socket.socket, request_id: int) -> dict:
    """Read lines until the reply to `request_id` arrives.

    The daemon pushes notifications on the same connection for some methods.
    This agent subscribes to nothing, so in practice the reply is the first
    line — but reading by id rather than by position means a stray
    notification cannot be mistaken for an answer.
    """
    buffer = b""
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            raise IpcError("robotd closed the connection without answering")
        buffer += chunk
        if len(buffer) > MAX_LINE:
            raise IpcError("robotd sent more than one line's worth of answer")
        while b"\n" in buffer:
            line, _, buffer = buffer.partition(b"\n")
            if not line.strip():
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except ValueError as exc:
                raise IpcError(
                    f"robotd said something that is not JSON: {line[:200]!r}"
                ) from exc
            if not isinstance(message, dict):
                continue
            if message.get("id") != request_id:
                continue
            error = message.get("error")
            if isinstance(error, dict):
                raise IpcError(
                    f"robotd refused: {error.get('message') or error!r}"
                )
            return message


def call(
    method: str,
    params: dict | None = None,
    *,
    socket_path: Path = SOCKET_PATH,
    timeout: float = 5.0,
    request_id: int = 1,
) -> dict:
    """Make one call to robotd and return its result."""
    request = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": method,
        "params": params or {},
    }
    payload = (json.dumps(request) + "\n").encode("utf-8")

    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except (AttributeError, OSError) as exc:
        raise IpcError(f"this interpreter cannot speak to a unix socket: {exc}") from exc
    with sock:
        sock.settimeout(timeout)
        try:
            sock.connect(str(socket_path))
        except OSError as exc:
            raise IpcError(f"cannot reach robotd at {socket_path}: {exc}") from exc
        try:
            sock.sendall(payload)
        except OSError as exc:
            raise IpcError(f"cannot talk to robotd: {exc}") from exc
        try:
            message = _read_reply(sock, request_id)
        except socket.timeout as exc:
            raise IpcError(f"robotd did not answer within {timeout:g}s") from exc
        except OSError as exc:
            raise IpcError(f"robotd hung up: {exc}") from exc
    result = message.get("result")
    return result if isinstance(result, dict) else {}


def hello(
    *,
    socket_path: Path = SOCKET_PATH,
    timeout: float = 5.0,
    client: str = "microduck-agent",
) -> dict:
    """Say hello, and get the daemon's version.

    Upstream's handshake carries an api version and a name for the caller.
    The name is what the daemon stamps on a twist, and this agent never
    sends one — but the handshake is how a client learns what it is talking
    to, and the answer goes into the audit log.
    """
    return call(
        METHOD_HELLO,
        {"api_version": API_VERSION, "client": client},
        socket_path=socket_path,
        timeout=timeout,
    )


def reload_policies(
    *,
    socket_path: Path = SOCKET_PATH,
    timeout: float = 10.0,
) -> dict:
    """Tell robotd to re-read `[policy]` from disk.

    This is the call that makes a `policy.ground_pick_period` the agent just
    wrote take effect. Without it the daemon keeps the copy it read at
    startup, and a phase policy would be driven at the old rate — the exact
    failure the write was meant to prevent.

    The reload is not free of consequence: upstream treats it as a change
    that disturbs the robot, so the robot goes home first — and the home pose
    is the *standing* one, so it stops what it was doing and settles rather
    than sitting down. That is why it belongs to the *prepare* tier and not
    to *actuate* — it changes what the robot will do, and the robot's
    response to it is to come to rest, which is the safe direction.
    """
    return call(
        METHOD_RELOAD,
        {},
        socket_path=socket_path,
        timeout=timeout,
    )
