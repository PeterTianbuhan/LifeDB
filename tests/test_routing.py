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
        self.route = Route(self.send)

    def test_one_trip_including_pagination_and_join(self):
        req = request(
            code="""p=messages(limit=1,pages=4)
m=p["items"][-1]
[m["sender"],browsing(**around(m["sent_at"]))["items"][0]["title"]]"""
        )
        req["params"]["_meta"] = {"client": "not forwarded", "lifedb/reading": True}
        data = payload(handle(self.local, req, route=self.route))
        self.assertEqual(data["result"], ["阿禾", "白鹭和苍鹭怎么分"])
        self.assertEqual([r["calls"] for r in data["reads"]], [4, 1])
        self.send.assert_called_once()
        self.assertEqual(self.send.call_args.args[0]["params"]["_meta"], {"lifedb/reading": True})

    def test_route_has_no_control_plane_or_writes(self):
        for req in (
            request("other"),
            request(code="1", host="elsewhere"),
            request("discover", url="elsewhere"),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        ):
            self.assertEqual(handle(self.local, req, route=self.route), handle(self.local, req))
        self.send.assert_not_called()

    def test_discovery_tracks_destination_and_fallback_is_explicit(self):
        req = request("discover", query="sources")
        data = payload(handle(self.local, req, route=self.route))
        self.assertTrue(data["sources"]["messages"]["available"])
        missing = Mock(side_effect=TimeoutError())
        fail = handle(self.local, req, route=Route(missing))
        self.assertTrue(fail["result"]["isError"])
        reply = handle(self.local, req, route=Route(missing, allow_local_fallback=True))
        self.assertEqual(payload(reply)["served_by"], "local-fallback")
        self.assertFalse(payload(reply)["sources"]["messages"]["available"])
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
