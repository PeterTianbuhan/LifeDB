"""Two isolated nodes with an in-memory transport. No persistent state or external hosts."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from lifedb import CodeMode, demo
from lifedb.routing import Route
from lifedb.stdio import handle


def request(name="execute", **args):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}


def payload(reply):
    return json.loads(reply["result"]["content"][0]["text"])


class RouteTest(unittest.TestCase):
    def setUp(self):
        local, remote = tempfile.TemporaryDirectory(), tempfile.TemporaryDirectory()
        self.addCleanup(local.cleanup)
        self.addCleanup(remote.cleanup)
        demo.create(Path(remote.name))
        self.local, self.remote = CodeMode(local.name), CodeMode(remote.name)
        self.send = Mock(side_effect=lambda req: handle(self.remote, req))
        self.local.route = Route(self.send)

    def test_one_trip_for_eight_sql_calls_including_join(self):
        req = request(
            code="""counts = [sql("SELECT count(*) AS n FROM messages WHERE id<>?",[str(i)])["items"][0]["n"] for i in range(7)]
joined=sql("SELECT m.sender_name,b.title FROM messages m CROSS JOIN browsing b ORDER BY m.id,b.visited_at LIMIT 1",compact=True)
[counts, joined["rows"][0]]"""
        )
        req["params"]["_meta"] = {"client": "not forwarded", "lifedb/reading": True}
        data = payload(self.local.routed(req))
        self.assertEqual(data["result"], [[4] * 7, ["阿禾", "白鹭和苍鹭怎么分"]])
        self.assertEqual(len(data["reads"]), 8)
        self.assertEqual(data["reads"][-1]["source"], "browsing, messages")
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]["params"]["_meta"], {"lifedb/reading": True})

    def test_route_has_no_control_plane_or_writes(self):
        for req in (
            request("other"),
            request(code="1", host="elsewhere"),
            request("discover", url="elsewhere"),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ):
            self.assertEqual(self.local.routed(req), handle(self.local, req))
        self.send.assert_not_called()

    def test_discovery_tracks_destination_and_fallback_is_explicit(self):
        req = request("discover", query="tables")
        data = payload(self.local.routed(req))
        self.assertTrue(data["tables"]["messages"]["available"])
        missing = Mock(side_effect=TimeoutError())
        self.local.route = Route(missing)
        fail = self.local.routed(req)
        self.assertTrue(fail["result"]["isError"])
        self.local.route = Route(missing, allow_local_fallback=True)
        reply = self.local.routed(req)
        self.assertEqual(payload(reply)["served_by"], "local-fallback")
        self.assertFalse(payload(reply)["tables"]["messages"]["available"])
        self.assertEqual(reply["result"]["_meta"]["lifedb/route"], "local-fallback")

    def test_errors_cannot_be_silently_replayed(self):
        req = request(code="1")
        local = Mock()
        for response in (
            {"id": 2, "result": {}},
            {"id": 1, "error": {"code": -32602, "message": "bad arguments"}},
            {"id": 1, "result": {"isError": True, "content": []}},
        ):
            route = Route(lambda _: response, allow_local_fallback=True)
            result = route(req, local)
            if response["id"] == 1:
                self.assertEqual(result, response)
            else:
                self.assertTrue(result["result"]["isError"])
        local.assert_not_called()
