"""Per-process HTTP telemetry. No decision here affects the response."""
import asyncio
import ipaddress
import json
import logging
import os
import time
from contextvars import Context, ContextVar

from starlette.requests import Request

log = logging.getLogger("ip-what.access")
details = ContextVar("access_details", default=None)
HEADERS = ("cf-connecting-ip", "x-real-ip", "x-forwarded-for")
PROBES = ("/.env", "/.git", "/wp-admin", "/wp-login.php", "/phpmyadmin")
LIMITS = tuple(int(os.getenv("LOG_" + key, default)) for key, default in
               (("REQUEST_LIMIT", 120), ("ERROR_LIMIT", 20), ("PATH_LIMIT", 10)))
LIMITS = (*LIMITS[:2], min(100, LIMITS[2]))
CAP = 4096


def note(**fields):
    current = details.get()
    if current is not None:
        current.update(fields)


def address(value):
    try:
        if "%" not in value:
            return ipaddress.ip_address(value)
    except ValueError:
        pass
    return None


def rejected(value, source):
    ip = address(value)
    if ip is None:
        if source == "missing":
            return "missing_client_ip"
        return "invalid_forwarded_ip" if source in HEADERS else "invalid_ip_format"
    ip = getattr(ip, "ipv4_mapped", None) or ip
    for kind in ("loopback", "unspecified", "multicast", "link_local", "reserved", "private"):
        if getattr(ip, "is_" + kind):
            return kind + "_ip"
    return "non_public_ip"


def emit(level, fields):
    log.log(level, "%s", json.dumps(fields, ensure_ascii=True, separators=(",", ":")))


class Window:
    """One fixed minute, capped even when visitor identifiers rotate."""
    def __init__(self):
        self.clients = {}
        self.repeats = {}
        self.timer = None

    def flush(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        for fields, count in self.repeats.values():
            if count:
                emit(logging.WARNING, dict(fields, event="repeat_summary", suppressed=count))
        self.repeats.clear()
        self.clients.clear()

    def record(self, event, flags):
        if self.timer is None:
            self.timer = asyncio.get_running_loop().call_later(60, self.flush, context=Context())
        key = (event["peer"], event["ip"])
        status = event["status"]
        if key in self.clients or len(self.clients) < CAP:
            state = self.clients.setdefault(key, [0, 0, set()])
            state[0] += 1
            state[1] += int(status >= 400)
            paths = state[2]
            new_path = status == 404 and len(paths) <= min(LIMITS[2], 100) and event["path"] not in paths
            if new_path:
                paths.add(event["path"])
            for name, count, limit, changed in zip(
                ("request_burst", "repeated_errors", "path_enumeration"),
                (state[0], state[1], len(paths)), LIMITS, (True, status >= 400, new_path)
            ):
                if changed and count == limit + 1:
                    flags.append(name)
                    event.update(requests=state[0], errors=state[1], distinct_404=len(paths))
        if flags:
            event["flags"] = flags
        if status >= 500 or event["path"] == "/health" or "exception" in event:
            return emit(logging.ERROR, event)
        if status < 400 and not flags and "issue" not in event:
            return emit(logging.INFO, event)
        signature = tuple(event.get(k) for k in (
            "peer", "ip", "source", "method", "path", "status", "reason", "issue", "ua"
        )) + tuple(flags)
        if signature in self.repeats:
            self.repeats[signature][1] += 1
            return
        if len(self.repeats) < CAP:
            self.repeats[signature] = [event, 0]
        emit(logging.WARNING, event)


class AccessLog:
    def __init__(self, app, resolve):
        self.app, self.resolve = app, resolve
        self.window = Window()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            try:
                return await self.app(scope, receive, send)
            finally:
                if scope["type"] == "lifespan":
                    self.window.flush()
        started = time.perf_counter()
        fields = {}
        token = details.set(fields)
        status = 500

        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        except Exception as exc:
            fields["exception"] = type(exc).__name__
            raise
        finally:
            details.reset(token)
            if not (scope["path"] == "/health" and 200 <= status < 300 and not fields):
                try:
                    self.report(Request(scope), status, started, fields)
                except Exception:
                    log.exception("Access logging failed")

    def report(self, request, status, started, fields):
        headers = request.headers
        peer = request.client.host if request.client else "missing"
        source = next((h for h in HEADERS if headers.get(h)), "client.host" if request.client else "missing")
        value = self.resolve(request)
        ip = address(value)
        path = request.scope["path"]
        flags = []
        claims = {address(headers[h].split(",")[0].strip()) for h in HEADERS if headers.get(h)}
        if len(claims - {None}) > 1:
            flags.append("header_mismatch")
        if path.lower().startswith(PROBES):
            flags.append("sensitive_path_probe")
        if status == 400:
            if fields.pop("invalid_visitor", False):
                fields["reason"] = rejected(value, source)
            elif fields.pop("invalid_target", False):
                fields["reason"] = rejected(path[6:], "path")
            else:
                fields["reason"] = "bad_request"
        elif status >= 400:
            fields["reason"] = {404: "unknown_endpoint", 405: "method_not_allowed",
                                422: "validation_error"}.get(status, "server_error" if status >= 500 else "client_error")
        fields.update(event="http", method=request.method[:16], path=path[:160], status=status,
                      ms=round((time.perf_counter() - started) * 1000, 2), peer=peer,
                      ip=str(ip) if ip else None, source=source, ua=headers.get("user-agent", "")[:160])
        self.window.record(fields, flags)

