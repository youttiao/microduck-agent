"""The one call the agent makes to robotd itself.

`robot.reloadPolicies` has no `robotctl` subcommand, so the agent speaks the
daemon's protocol over the daemon's socket. These tests check the frame the
agent sends and how it reads the answer — the two places where being wrong
means either a reload that never happens or a reload that happens when it
should not.
"""

from __future__ import annotations

import itertools
import json
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from microduck_agent import ipc  # noqa: E402

#: A unix socket path is limited to about a hundred bytes, and pytest's
#: tmp_path is comfortably longer than that. The socket goes in the system's
#: temporary directory instead, under a name short enough to bind.
_counter = itertools.count()


def socket_path(name: str = "robotd.sock") -> Path:
    return Path(tempfile.gettempdir()) / f"md-{os.getpid()}-{next(_counter)}-{name}"


class FakeRobotd:
    """A stand-in for robotd's socket: reads one line, answers with lines."""

    def __init__(self, path: Path, reply_lines: list[str]):
        self.path = path
        self.received: list[dict] = []
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(str(path))
        self._server.listen(1)
        self._server.settimeout(5.0)
        self._reply_lines = reply_lines
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self._server.accept()
        except OSError:
            return
        with conn:
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            try:
                self.received.append(json.loads(data.decode("utf-8")))
            except ValueError:
                pass
            for line in self._reply_lines:
                conn.sendall(line.encode("utf-8") + b"\n")

    def close(self) -> None:
        try:
            self._server.close()
        except OSError:
            pass


def reply(result: dict, request_id: int = 1) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result})


def test_the_request_is_the_one_the_daemon_answers(tmp_path):
    server = FakeRobotd(socket_path(), [reply({})])
    try:
        ipc.reload_policies(socket_path=server.path)
    finally:
        server.close()

    assert server.received == [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "robot.reloadPolicies",
            "params": {},
        }
    ]


def test_the_result_comes_back(tmp_path):
    server = FakeRobotd(socket_path(), [reply({"reloaded": True})])
    try:
        assert ipc.reload_policies(socket_path=server.path) == {"reloaded": True}
    finally:
        server.close()


def test_a_refusal_is_an_error_not_a_result(tmp_path):
    error = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32000, "message": "policies are disabled on this robot"},
        }
    )
    server = FakeRobotd(socket_path(), [error])
    try:
        with pytest.raises(ipc.IpcError) as caught:
            ipc.reload_policies(socket_path=server.path)
    finally:
        server.close()
    assert "policies are disabled" in str(caught.value)


def test_a_notification_before_the_answer_is_skipped(tmp_path):
    # The daemon pushes notifications on the same connection for some
    # methods. Reading by position would take one for an answer.
    lines = [
        json.dumps({"jsonrpc": "2.0", "method": "robot.state", "params": {}}),
        reply({"ok": True}),
    ]
    server = FakeRobotd(socket_path(), lines)
    try:
        assert ipc.reload_policies(socket_path=server.path) == {"ok": True}
    finally:
        server.close()


def test_an_answer_that_is_not_json_is_an_error(tmp_path):
    server = FakeRobotd(socket_path(), ["this is not json"])
    try:
        with pytest.raises(ipc.IpcError):
            ipc.reload_policies(socket_path=server.path)
    finally:
        server.close()


def test_a_socket_that_is_not_there_is_an_error_not_a_hang(tmp_path):
    with pytest.raises(ipc.IpcError):
        ipc.reload_policies(socket_path=tmp_path / "nothing-here.sock", timeout=1.0)


def test_the_handshake_carries_the_api_version_and_our_name(tmp_path):
    server = FakeRobotd(socket_path(), [reply({"api_version": 70})])
    try:
        ipc.hello(socket_path=server.path)
    finally:
        server.close()
    assert server.received[0]["method"] == "hello"
    assert server.received[0]["params"]["api_version"] == ipc.API_VERSION
    assert server.received[0]["params"]["client"] == "microduck-agent"
