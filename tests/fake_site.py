"""A fake site: the other half of the conversation, so the loop can be driven.

The real client is exercised against a local HTTP server in
``test_client_against_a_server``; this fake is for the cases where the point
is what the agent *does* with what the site says.
"""

from __future__ import annotations

from typing import Any

from microduck_agent.client import Response


class FakeClient:
    """Stands in for :class:`microduck_agent.client.Client`."""

    def __init__(self, script: list[dict[str, Any]] | None = None) -> None:
        self.agent_id: str | None = None
        self.results: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.registered = False
        #: Each entry is one poll's answer: {"commands": [...]} or {"status": N}.
        self.script = list(script or [])
        self._cursor = 0
        self.site_down = False

    def _next(self) -> dict[str, Any]:
        if self._cursor >= len(self.script):
            return {"commands": []}
        entry = self.script[self._cursor]
        self._cursor += 1
        return entry

    def register(self, agent: dict[str, Any]) -> Response:
        self.registered = True
        self.agent_id = "agt_test"
        return Response(True, 200, {"agent_id": "agt_test"})

    def poll(self, state: dict[str, Any], seq: int) -> Response:
        if self.site_down:
            from microduck_agent.client import SiteError

            raise SiteError("the site is unreachable")
        self.polls.append({"state": dict(state), "seq": seq})
        entry = self._next()
        if "status" in entry:
            return Response(False, int(entry["status"]), {}, entry.get("error"))
        return Response(True, 200, entry)

    def result(self, payload: dict[str, Any]) -> Response:
        self.results.append(dict(payload))
        return Response(True, 200, {})

    def heartbeat(self, payload: dict[str, Any]) -> Response:
        self.heartbeats.append(dict(payload))
        return Response(True, 200, {})
