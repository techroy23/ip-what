import asyncio
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

import app
from utils import access


class LoggingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events = []
        mock = patch.object(access, "emit", lambda level, fields: self.events.append(fields.copy()))
        mock.start()
        self.addCleanup(mock.stop)
        self.stack = app.app.build_middleware_stack()

    async def get(self, path, headers=()):
        async def receive():
            await asyncio.Event().wait()
        send = AsyncMock()
        await self.stack({"type":"http", "method":"GET", "path":path, "headers":list(headers),
                          "client":("192.168.50.7", 123), "query_string":b"secret=hidden"},
                         receive, send)
        return send.await_args_list[0].args[0]["status"]

    async def test_priority(self):
        headers = [(b"cf-connecting-ip", b"8.8.8.8"), (b"x-real-ip", b"1.1.1.1"),
                   (b"x-forwarded-for", b"9.9.9.9, 10.0.0.1")]
        with patch.object(app, "_lookup_geo", AsyncMock(return_value={})):
            for i, (key, value) in enumerate(headers):
                self.assertEqual(await self.get("/", headers[i:]), 200)
                event = self.events[-1]
                self.assertEqual(event["source"], key.decode())
                self.assertEqual(event["ip"], value.decode().split(",")[0])
                self.assertEqual(event["peer"], "192.168.50.7")
                self.assertEqual("header_mismatch" in event.get("flags", []), i < 2)
            self.assertEqual(await self.get("/"), 400)
            self.assertEqual(self.events[-1]["reason"], "private_ip")

    async def test_rejections(self):
        self.assertEqual(await self.get("/health"), 200)
        self.assertFalse(self.events)
        await self.get("/", [(b"x-real-ip", b"oops")])
        self.assertEqual(self.events[-1]["reason"], "invalid_forwarded_ip")
        for value, reason in [("bad", "invalid_ip_format"), ("::1", "loopback_ip"),
                              ("::ffff:10.1.1.1", "private_ip"), ("224.0.0.1", "multicast_ip")]:
            self.assertEqual(await self.get("/info/" + value), 400)
            self.assertEqual(self.events[-1]["reason"], reason)
        self.assertEqual(await self.get("/.env"), 404)
        self.assertIn("sensitive_path_probe", self.events[-1]["flags"])
        self.assertNotIn("hidden", json.dumps(self.events))

    async def test_thresholds_and_summary(self):
        window = access.Window()
        with patch.object(access, "LIMITS", (3, 2, 1)):
            for path in ["/a", "/a", "/b", "/b"]:
                window.record(dict(peer="local", ip=None, status=404, path=path), [])
            window.flush()
        self.assertEqual(self.events[1]["flags"], ["repeated_errors", "path_enumeration"])
        self.assertEqual(self.events[2]["flags"], ["request_burst"])
        self.assertEqual(self.events[-1]["suppressed"], 1)
        self.assertFalse(window.clients)

    async def test_failed_health(self):
        logger = access.AccessLog(None, app._get_visitor_ip)
        from starlette.requests import Request
        req = Request(dict(type="http", method="GET", path="/health", headers=[]))
        for _ in range(2):
            logger.report(req, 503, time.perf_counter(), {})
        self.assertEqual(len(self.events), 2)

