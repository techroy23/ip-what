"""Run from the repository root: python -m unittest utils.test_security."""
import unittest
from unittest.mock import AsyncMock, patch

from starlette.requests import Request
from starlette.responses import JSONResponse

import app


def request_for(headers):
    return Request({"type": "http", "method": "GET", "path": "/",
                    "headers": headers, "client": ("172.17.0.1", 1234)})


class SecurityTests(unittest.IsolatedAsyncioTestCase):
    def test_public_validation(self):
        for value in ("8.8.8.8", "2606:4700:4700::1111"):
            self.assertEqual(str(app._parse_public_ip(value)), value)
        self.assertEqual(str(app._parse_public_ip("::ffff:8.8.8.8")), "8.8.8.8")
        for value in ("127.0.0.1", "10.0.0.1", "100.64.0.1", "224.0.0.1",
                      "ff02::1", "fe80::1", "::1", "::ffff:192.168.1.1",
                      "2606:4700::1%eth0", "invalid"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                app._parse_public_ip(value)

    async def test_root_validates_forwarded_ip(self):
        with patch.object(app, "_lookup_geo", new_callable=AsyncMock) as lookup:
            result = await app.geolocate_me(request_for([(b"cf-connecting-ip", b"10.0.0.1")]))
            self.assertEqual(result.status_code, 400)
            lookup.assert_not_awaited()
            lookup.return_value = {"ip": "8.8.8.8"}
            result = await app.geolocate_me(request_for([(b"cf-connecting-ip", b"8.8.8.8"),
                                                        (b"x-real-ip", b"1.1.1.1")]))
            self.assertEqual(result.status_code, 200)
            lookup.assert_awaited_once_with("8.8.8.8")

    async def test_explicit_lookup_rejects_multicast(self):
        response = await app.geolocate_ip("224.0.0.1")
        self.assertEqual(response.status_code, 400)

    async def test_cache_control(self):
        middleware = app.SecurityHeadersMiddleware(app.app)
        response = await middleware.dispatch(request_for([]), AsyncMock(
            return_value=JSONResponse({"ip": "8.8.8.8"})))
        self.assertEqual(response.headers["Cache-Control"], "no-store")


if __name__ == "__main__":
    unittest.main()
