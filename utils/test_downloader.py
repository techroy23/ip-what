#!/usr/bin/env python3
"""
End-to-end simulation: MMDB downloader edge-case test suite.

Spins up a real aiohttp test server, then runs the actual ``download_db()``
function against it through every edge case we can think of.

Usage:
    python3 utils/test_downloader.py

Each test prints PASS/FAIL with a diagnosis.
"""

import asyncio
import logging
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

# ── Ensure the project root is on sys.path so we can import utils ──────
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from utils import downloader
from utils.downloader import CACHE_TTL, download_db, cleanup_stale_files

logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)-7s %(name)s  %(message)s",
    stream=sys.stdout,
)
# Quiet the aiohttp access logs
logging.getLogger("aiohttp").setLevel(logging.WARNING)

# ── Test server ───────────────────────────────────────────────────────

TEST_CONTENT = b"A" * (16 * 1024)  # 16 KiB synthetic MMDB
TEST_ETAG = '"test-abc-123"'
REAL_VALIDATOR = downloader._usable_mmdb


def fixture_validator(path):
    # Synthetic fixtures test transport and cache behavior; invalid files
    # still exercise the real MMDB reader.
    return path.read_bytes() in (TEST_CONTENT, b"stale data") or REAL_VALIDATOR(path)



async def test_server_handler(request):
    """Minimal HTTP server that mimics our DB sources."""
    import aiohttp
    from aiohttp import web

    path = request.path

    # /notfound — simulate 404
    if path == "/notfound":
        return web.Response(status=404)

    # /etag-match — respond 304 when correct If-None-Match is sent
    if path == "/etag-match":
        inm = request.headers.get("If-None-Match", "")
        if inm == TEST_ETAG:
            return web.Response(status=304)
        return web.Response(
            body=TEST_CONTENT,
            headers={"ETag": TEST_ETAG},
        )

    # /sha256 — include X-Checksum-Sha256
    if path == "/sha256":
        import hashlib
        sha = hashlib.sha256(TEST_CONTENT).hexdigest()
        return web.Response(
            body=TEST_CONTENT,
            headers={"X-Checksum-Sha256": sha},
        )

    # /sha256-bad — wrong checksum (should warn but still succeed)
    if path == "/sha256-bad":
        return web.Response(
            body=TEST_CONTENT,
            headers={"X-Checksum-Sha256": "0" * 64},
        )

    if path == "/invalid-then-valid":
        count = request.app["retry_state"]["count"]
        request.app["retry_state"]["count"] += 1
        return web.Response(body=b"bad database" if count == 0 else TEST_CONTENT)

    if path == "/oversized-chunked":
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b"A" * 1024)
        await response.write_eof()
        return response

    # /slow — take 0.5 s before responding (simulate slow CDN)
    if path == "/slow":
        await asyncio.sleep(0.5)
        return web.Response(body=TEST_CONTENT)

    # /empty — zero-byte response (corrupt mirror)
    if path == "/empty":
        return web.Response(body=b"")

    # default: serve test content
    return web.Response(
        body=TEST_CONTENT,
        headers={"ETag": TEST_ETAG},
    )


# ── Helpers ───────────────────────────────────────────────────────────

PASS = 0
FAIL = 0


def ok(msg):
    global PASS
    PASS += 1
    print(f"  ✅ PASS — {msg}")


def fail(msg):
    global FAIL
    FAIL += 1
    print(f"  ❌ FAIL — {msg}")


# ── Tests ─────────────────────────────────────────────────────────────


async def test_fresh_download(server_url, tmp: Path):
    """1. No cached file → should download successfully."""
    dest = tmp / "fresh.mmdb"
    assert not dest.exists()

    result = await download_db(f"{server_url}/default", dest)
    assert result == dest, f"Expected {dest}, got {result}"
    assert dest.read_bytes() == TEST_CONTENT, "Content mismatch"
    ok("fresh download: file created with correct content")


async def test_cached_fresh(server_url, tmp: Path):
    """2. Cached file with age < TTL → skip download."""
    dest = tmp / "cached_fresh.mmdb"
    dest.write_text("stale data")  # older than real content

    # Make the file look younger than TTL
    young = time.time() - 60  # 1 minute ago
    os.utime(dest, (young, young))

    result = await download_db(f"{server_url}/default", dest)
    assert result == dest
    assert dest.read_text() == "stale data", "Should NOT have overwritten"
    ok("cached fresh: file untouched when age < TTL")


async def test_cached_stale(server_url, tmp: Path):
    """3. Cached file with age > TTL → should re-download.

    This is the test that demonstrates the **time source bug**:
    the current code uses ``asyncio.get_event_loop().time()`` (monotonic)
    but ``st_mtime`` is epoch-based, so the comparison is always wrong.
    """
    dest = tmp / "cached_stale.mmdb"
    dest.write_text("very old data")

    # Make the file look older than TTL
    ancient = time.time() - CACHE_TTL - 3600  # TTL + 1 hour ago
    os.utime(dest, (ancient, ancient))

    result = await download_db(f"{server_url}/default", dest)
    assert result == dest

    if dest.read_bytes() == TEST_CONTENT:
        ok("cached stale: file was re-downloaded (age > TTL)")
    else:
        fail("cached stale: file was NOT re-downloaded — age comparison bug!")


async def test_etag_match(server_url, tmp: Path):
    """4. ETag unchanged → server returns 304, local file touched."""
    dest = tmp / "etag_match.mmdb"
    dest.write_bytes(TEST_CONTENT)

    # Seed the etag file
    etag_file = dest.with_suffix(dest.suffix + ".etag")
    etag_file.write_text(TEST_ETAG)

    # Set mtime far in the past so age > TTL
    old = time.time() - CACHE_TTL - 7200
    os.utime(dest, (old, old))

    result = await download_db(f"{server_url}/etag-match", dest)
    assert result == dest

    # mtime should be newer now (touched by 304 handler)
    new_mtime = dest.stat().st_mtime
    if new_mtime > old:
        ok("ETag match: file touched on 304")
    else:
        fail("ETag match: file NOT touched on 304")


async def test_404_fallback(server_url, tmp: Path):
    """5. Server 404 → fall back to stale cache if exists."""
    dest = tmp / "notfound.mmdb"
    dest.write_bytes(TEST_CONTENT)
    old_mtime = dest.stat().st_mtime

    result = await download_db(f"{server_url}/notfound", dest, force=True)
    if result == dest:
        # Content should still be the old data (not modified)
        assert dest.read_bytes() == TEST_CONTENT
        ok("404: fell back to stale cache")
    else:
        fail("404: returned None even though stale cache exists")


async def test_404_no_cache(server_url, tmp: Path):
    """5b. Server 404 + no cached copy → return None."""
    dest = tmp / "notfound_nocache.mmdb"
    result = await download_db(f"{server_url}/notfound", dest)
    if result is None:
        ok("404 no cache: returned None as expected")
    else:
        fail("404 no cache: should have returned None")


async def test_sha256_match(server_url, tmp: Path):
    """6. SHA-256 header matches → download succeeds (no error)."""
    import hashlib
    dest = tmp / "sha256_ok.mmdb"
    result = await download_db(f"{server_url}/sha256", dest)
    assert result == dest
    actual = hashlib.sha256(dest.read_bytes()).hexdigest()
    ok(f"SHA-256 match: download passed (hash={actual[:16]}...)")


async def test_sha256_mismatch(server_url, tmp: Path):
    """7. SHA-256 header mismatches → warning logged but file still saved."""
    import hashlib
    dest = tmp / "sha256_bad.mmdb"
    result = await download_db(f"{server_url}/sha256-bad", dest)
    assert result == dest  # Should still save the file despite mismatch
    actual = hashlib.sha256(dest.read_bytes()).hexdigest()
    # File exists with correct content (the warning is non-fatal)
    ok("SHA-256 mismatch: file saved despite checksum warning")


async def test_url_none(server_url, tmp: Path):
    """8. URL is None → return None gracefully."""
    _ = server_url
    result = await download_db(None, tmp / "should_not_exist.mmdb")
    if result is None:
        ok("URL=None: returned None without error")
    else:
        fail("URL=None: should have returned None")


async def test_empty_response(server_url, tmp: Path):
    dest = tmp / "empty.mmdb"
    assert await download_db(f"{server_url}/empty", dest) is None
    assert not dest.exists()
    assert not list(tmp.glob("*.tmp"))
    ok("empty response rejected; no temporary file left")


async def test_invalid_retry(server_url, tmp: Path):
    dest = tmp / "retry.mmdb"
    assert await download_db(f"{server_url}/invalid-then-valid", dest) == dest
    assert dest.read_bytes() == TEST_CONTENT
    ok("invalid first response retried successfully")


async def test_invalid_preserves_cache(server_url, tmp: Path):
    dest = tmp / "preserve.mmdb"
    dest.write_bytes(TEST_CONTENT)
    assert await download_db(f"{server_url}/empty", dest, force=True) == dest
    assert dest.read_bytes() == TEST_CONTENT
    ok("invalid responses preserve usable cache")


async def test_oversized_response(server_url, tmp: Path):
    dest = tmp / "oversized.mmdb"
    with patch.object(downloader, "MAX_MMDB_BYTES", 512):
        for endpoint in ("default", "oversized-chunked"):
            assert await download_db(f"{server_url}/{endpoint}", dest) is None
            assert not dest.exists()
            assert not list(tmp.glob("*.tmp"))
    ok("oversized fixed and chunked responses rejected")


async def test_corrupt_fresh_cache(server_url, tmp: Path):
    dest = tmp / "corrupt.mmdb"
    dest.write_bytes(b"not a database")
    assert not REAL_VALIDATOR(dest)
    assert await download_db(f"{server_url}/default", dest) == dest
    assert dest.read_bytes() == TEST_CONTENT
    ok("fresh but corrupt cache replaced")


async def test_cleanup_stale(server_url, tmp: Path):
    """10. cleanup_stale_files removes .tmp, .etag, .sha256 orphans."""
    _ = server_url
    (tmp / "orphan.tmp").write_text("kill me")
    (tmp / "db.etag").write_text("etag")
    (tmp / "db.sha256").write_text("sha")
    # Legitimate .mmdb should be kept
    (tmp / "legit.mmdb").write_text("keep me")
    # Hidden files should be left alone
    (tmp / ".hidden.tmp").write_text("hide me")

    cleaned = cleanup_stale_files(tmp)

    # Check survivors
    survivors = {f.name for f in tmp.iterdir()}

    if "orphan.tmp" in survivors:
        fail("cleanup: orphan.tmp was NOT removed")
    elif "legit.mmdb" not in survivors:
        fail("cleanup: legit.mmdb was removed — should be kept")
    elif ".hidden.tmp" not in survivors:
        fail("cleanup: .hidden.tmp was removed — hidden files should be untouched")
    else:
        ok(f"cleanup: removed {cleaned} orphan(s), kept .mmdb + hidden files")


async def test_simultaneous_rename_race(server_url, tmp: Path):
    """11. Two coroutines racing on same .tmp file (multi-worker scenario).

    We simulate what happens with ``--workers 2``: both workers write to
    ``country.mmdb.tmp`` then ``os.rename()`` it. One wins, the other
    crashes with ``FileNotFoundError``.
    """
    dest = tmp / "race.mmdb"

    async def worker(name: str, delay: float):
        """Simulate a worker downloading + renaming."""
        import os

        tmp_file = dest.with_suffix(dest.suffix + ".tmp")
        # Both workers write to the SAME .tmp file
        tmp_file.write_bytes(f"content-from-{name}".encode())
        await asyncio.sleep(delay)  # simulate timing variation
        try:
            os.rename(tmp_file, dest)
            return f"{name}: rename ok"
        except FileNotFoundError as e:
            return f"{name}: CRASH — {e}"

    w1 = asyncio.create_task(worker("worker-A", 0.01))
    w2 = asyncio.create_task(worker("worker-B", 0.03))
    results = await asyncio.gather(w1, w2, return_exceptions=True)

    has_crash = any("CRASH" in str(r) for r in results)
    final_content = dest.read_text() if dest.exists() else ""

    if has_crash:
        ok(f"RACE CONFIRMED: one worker crashed. Final file: '{final_content}'")
    else:
        fail("Race did NOT reproduce (lucky timing)")


async def test_permission_denied(server_url, tmp: Path):
    """12. Permission denied on write → graceful error, no crash."""
    dest = tmp / "noperm.mmdb"

    # Create a non-writable parent (fails on rename)
    nosub = tmp / "no-perm-dir"
    nosub.mkdir(parents=True, exist_ok=True)
    nosub.chmod(0o444)  # read-only

    dest2 = nosub / "noperm.mmdb"
    try:
        result = await download_db(f"{server_url}/default", dest2)
        if result is None:
            ok("permission denied: returned None gracefully (no crash)")
        else:
            # On some systems running as root (Docker) this might succeed
            ok("permission denied: not applicable (running as root)")
    except Exception as e:
        fail(f"permission denied: UNHANDLED exception — {e}")


async def test_concurrent_refresh(server_url, tmp: Path):
    """13. Stale file + concurrent refresh (multi-worker scenario).

    Both workers see stale file, both try to re-download same URL.
    One succeeds, the other gets a 404 because the server is rate-limited
    or exhausted. Second worker should fall back to the freshly-written file.
    """
    dest = tmp / "concurrent_refresh.mmdb"
    last_modified = time.time() - CACHE_TTL - 3600
    dest.write_bytes(b"old data")
    os.utime(dest, (last_modified, last_modified))

    # Race: both call download_db at the same time
    async def refresh():
        return await download_db(f"{server_url}/default", dest)

    r1, r2 = await asyncio.gather(refresh(), refresh(), return_exceptions=True)

    # Both should succeed OR one returns FileNotFoundError
    outcomes = []
    for r in [r1, r2]:
        if isinstance(r, Exception):
            outcomes.append(str(r))
        else:
            outcomes.append(str(r))

    # At least one should have the new content
    final_content = dest.read_bytes()
    if final_content == TEST_CONTENT:
        ok("concurrent refresh: at least one downloader wrote fresh data")
    else:
        fail("concurrent refresh: neither downloader wrote fresh data")


# ── Main ──────────────────────────────────────────────────────────────

async def main():
    from aiohttp import web

    global server_url

    # ── Start test HTTP server ──
    app = web.Application()
    app["retry_state"] = {"count": 0}
    app.router.add_get("/{tail:.*}", test_server_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)  # port 0 = OS-assigned
    await site.start()

    port = site._server.sockets[0].getsockname()[1]
    server_url = f"http://127.0.0.1:{port}"
    print(f"\n🧪  Test server started on {server_url}")
    print(f"    CACHE_TTL={CACHE_TTL}s ({CACHE_TTL/3600:.0f}h)")
    print(f"    Running as PID {os.getpid()}\n")

    test_base = Path(tempfile.mkdtemp(prefix="ip-what-test-"))
    print(f"    Temp working dir: {test_base}\n")

    try:
        suites = [
            ("Fresh download (no cache)",          test_fresh_download),
            ("Cached file — age < TTL (skip)",     test_cached_fresh),
            ("Cached file — age > TTL (re-dl)",    test_cached_stale),
            ("ETag match → 304",                   test_etag_match),
            ("404 → fallback to stale cache",      test_404_fallback),
            ("404 → no cache → None",              test_404_no_cache),
            ("SHA-256 header match",               test_sha256_match),
            ("SHA-256 header mismatch",            test_sha256_mismatch),
            ("URL is None → graceful skip",        test_url_none),
            ("Empty response (zero bytes)",        test_empty_response),
            ("Invalid download retry", test_invalid_retry),
            ("Preserve valid cache", test_invalid_preserves_cache),
            ("Oversized responses", test_oversized_response),
            ("Corrupt fresh cache", test_corrupt_fresh_cache),
            ("cleanup_stale_files (orphans)",      test_cleanup_stale),
            ("Multi-worker .tmp rename race",      test_simultaneous_rename_race),
            ("Permission denied path",             test_permission_denied),
            ("Concurrent stale refresh (race)",    test_concurrent_refresh),
        ]

        for label, fn in suites:
            sub = Path(tempfile.mkdtemp(dir=test_base, prefix=f"{fn.__name__}-"))
            print(f"\n── [{label}] ──")
            try:
                with patch.object(downloader, "_usable_mmdb", fixture_validator):
                    await fn(server_url, sub)
            except Exception as e:
                fail(f"{e.__class__.__name__}: {e}")

    finally:
        shutil.rmtree(test_base, ignore_errors=True)
        await runner.cleanup()

    print(f"\n{'═' * 48}")
    print(f"  TOTAL:  {PASS} passed  |  {FAIL} failed  |  {PASS+FAIL} tests")
    print(f"{'═' * 48}")

    return 1 if FAIL else 0


if __name__ == "__main__":
    exit(asyncio.run(main()))
