"""
MMDB downloader — fetches IP geolocation databases on startup
and caches them locally. Supports multiple free sources.

Sources available (swap via .env):
  - IPLocate (iplocate.io) — country + ASN, daily, CC BY-SA 4.0, no auth
  - sapics/ip-location-db — aggregate of 5 sources, PDDL/CC BY/GeoLite2
  - IP66 (ip66.dev) — country + ASN, daily, CC BY 4.0, no auth
  - HostByBelle — CC0/PDDL combo MMDBs
  - DB-IP Lite — city-level, monthly, CC BY 4.0
"""

import asyncio
import hashlib
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import NamedTuple

import aiohttp

logger = logging.getLogger("ip-db.downloader")

# How long to keep a cached DB before re-downloading (seconds)
# Default: 6 hours — balances freshness against startup time
CACHE_TTL = 6 * 60 * 60


def _etag_path(db_path: Path) -> Path:
    return db_path.with_suffix(db_path.suffix + ".etag")


def _hash_path(db_path: Path) -> Path:
    return db_path.with_suffix(db_path.suffix + ".sha256")


async def download_db(url: str | None, db_path: Path, force: bool = False) -> Path | None:
    """Download an MMDB file if cached copy is stale or missing.

    Args:
        url: Download URL. If None or empty, skip.
        db_path: Where to save the file.
        force: If True, always re-download.

    Returns:
        Path to the MMDB file, or None if url was empty.
    """
    if not url:
        return None

    db_path = db_path.resolve()

    # Create parent directory if it doesn't exist
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create directory %s: %s", db_path.parent, exc)
        return None

    # Check if cached copy is fresh enough
    if not force:
        try:
            has_cached = db_path.exists()
        except OSError:
            has_cached = False
        if has_cached:
            now = time.time()
            try:
                age = now - db_path.stat().st_mtime
            except OSError:
                age = CACHE_TTL + 1  # Force re-download if we can't stat
            if age < CACHE_TTL:
                logger.info("Using cached %s (age=%.1fh)", db_path.name, age / 3600)
                return db_path

    logger.info("Downloading %s → %s", url, db_path)
    headers = {}
    etag_file = _etag_path(db_path)
    try:
        has_etag = etag_file.exists()
    except OSError:
        has_etag = False
    if has_etag:
        try:
            headers["If-None-Match"] = etag_file.read_text().strip()
        except OSError:
            pass  # Non-critical — proceed without ETag

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=120),
            headers={"User-Agent": "ip-what/1.0"},
        ) as session:
            async with session.get(url, headers=headers) as resp:
                if resp.status == 304:
                    logger.info("ETag match — %s unchanged", db_path.name)
                    # Touch the file so mtime updates
                    try:
                        db_path.touch()
                        return db_path
                    except OSError:
                        pass  # Non-critical — serve the file anyway
                    return db_path

                resp.raise_for_status()
                content = await resp.read()

                # Verify SHA-256 if provided as a separate header
                sha256_header = resp.headers.get("X-Checksum-Sha256")
                if sha256_header:
                    actual = hashlib.sha256(content).hexdigest()
                    expected = sha256_header.strip().lower()
                    if actual != expected:
                        logger.warning(
                            "SHA-256 mismatch for %s: got %s, expected %s",
                            db_path.name, actual, expected,
                        )

                # Write to a unique temp file in the destination directory,
                # then atomically replace the old database on Windows and POSIX.
                temporary_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="wb",
                        prefix=f"{db_path.name}.",
                        suffix=".tmp",
                        dir=db_path.parent,
                        delete=False,
                    ) as temporary_file:
                        temporary_file.write(content)
                        temporary_path = Path(temporary_file.name)
                    os.replace(temporary_path, db_path)
                finally:
                    if temporary_path is not None:
                        temporary_path.unlink(missing_ok=True)

                # Save ETag if present
                etag = resp.headers.get("ETag")
                if etag:
                    etag_file.write_text(etag)

                # Save expected SHA-256 from Content-Disposition or known source
                sha_file = _hash_path(db_path)
                if sha256_header:
                    sha_file.write_text(sha256_header)

                logger.info(
                    "Downloaded %s (%.1f MB)", db_path.name, len(content) / 1_048_576
                )
                return db_path

    except aiohttp.ClientResponseError as exc:
        if exc.status == 404:
            logger.error("URL not found (404): %s", url)
        else:
            logger.error("HTTP %d downloading %s: %s", exc.status, url, exc)
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.error("Failed to download %s: %s", url, exc)
    except OSError as exc:
        logger.error("File I/O error writing %s: %s", db_path, exc)

    # Fall back to cached copy even if stale
    try:
        has_cache_fallback = db_path.exists()
    except OSError:
        has_cache_fallback = False
    if has_cache_fallback:
        logger.warning("Falling back to stale cache for %s", db_path.name)
        return db_path

    return None


async def download_all_dbs(config: dict, db_dir: Path, force: bool = False) -> dict[str, Path | None]:
    """Download all configured databases concurrently.

    Args:
        config: Dict with keys 'country_db_url', 'asn_db_url', 'city_db_url',
                'classification_db_url'.
        db_dir: Directory to store DB files.
        force: Force re-download.

    Returns:
        Dict mapping db_type -> Path or None.
    """
    tasks = {}
    results = {}

    if config.get("country_db_url"):
        tasks["country"] = download_db(
            config["country_db_url"], db_dir / "country.mmdb", force=force
        )
    if config.get("asn_db_url"):
        tasks["asn"] = download_db(
            config["asn_db_url"], db_dir / "asn.mmdb", force=force
        )
    if config.get("city_db_url"):
        tasks["city"] = download_db(
            config["city_db_url"], db_dir / "city.mmdb", force=force
        )
    if config.get("classification_db_url"):
        tasks["classification"] = download_db(
            config["classification_db_url"], db_dir / "classification.mmdb", force=force
        )

    if not tasks:
        logger.warning("No database URLs configured — API will return errors")
        return {"country": None, "asn": None, "city": None, "classification": None}

    for name, task in tasks.items():
        results[name] = await task

    return results


# ── Tor exit list ────────────────────────────────────────────────────────────


class TorExitListDownloadResult(NamedTuple):
    """Tor exit IPs and whether the list is current rather than stale fallback."""

    ip_addresses: set[str]
    list_is_current: bool


TOR_EXIT_TTL = 24 * 60 * 60  # 24-hour cache


async def download_tor_exit_list(
    file_path: Path,
    force: bool = False,
) -> TorExitListDownloadResult:
    """Download dan.me.uk Tor exit IP list and cache it for 24 hours.

    Returns parsed IPs and whether the data is current. A failed download may
    return a stale cached list with ``list_is_current=False``. This keeps a
    valid empty current list distinct from an empty result after failure.
    """
    file_path = file_path.resolve()
    file_path.parent.mkdir(parents=True, exist_ok=True)

    # Check cache freshness
    if not force and file_path.exists():
        try:
            age = time.time() - file_path.stat().st_mtime
        except OSError:
            age = TOR_EXIT_TTL + 1
        if age < TOR_EXIT_TTL:
            logger.info("Using cached Tor exit list (age=%.1fh)", age / 3600)
            return TorExitListDownloadResult(_load_tor_set(file_path), True)

    url = "https://www.dan.me.uk/torlist/?full"
    logger.info("Downloading Tor exit list from %s", url)

    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=120),
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
        ) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                text = await resp.text()
                temporary_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        mode="w",
                        encoding="utf-8",
                        prefix=f"{file_path.name}.",
                        suffix=".tmp",
                        dir=file_path.parent,
                        delete=False,
                    ) as temporary_file:
                        temporary_file.write(text)
                        temporary_path = Path(temporary_file.name)
                    os.replace(temporary_path, file_path)
                finally:
                    if temporary_path is not None:
                        temporary_path.unlink(missing_ok=True)
                count = len([l for l in text.splitlines() if l.strip() and not l.startswith("#")])
                logger.info("Downloaded %d Tor exit IPs", count)
                return TorExitListDownloadResult(_load_tor_set(file_path), True)

    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        logger.error("Failed to download Tor exit list: %s", exc)
        if file_path.exists():
            logger.warning("Falling back to stale Tor exit list")
            return TorExitListDownloadResult(_load_tor_set(file_path), False)
        return TorExitListDownloadResult(set(), False)


def _load_tor_set(file_path: Path) -> set[str]:
    """Load IPs from a saved Tor exit list file."""
    try:
        ips = set()
        for line in file_path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                # Basic IPv4 validation — skip anything that isn't a clean IP
                if line.count(".") == 3 and all(p.isdigit() for p in line.split(".")):
                    ips.add(line)
        return ips
    except (OSError, IOError) as exc:
        logger.warning("Could not read Tor exit list %s: %s", file_path, exc)
        return set()


def cleanup_stale_files(db_dir: Path, keep_exts: frozenset[str] | None = None) -> int:
    """Remove orphaned .tmp, .etag, .sha256 files from interrupted downloads.

    Returns:
        Number of files cleaned up.
    """
    if keep_exts is None:
        keep_exts = frozenset({".mmdb"})

    cleaned = 0
    for f in db_dir.iterdir():
        if f.suffix not in keep_exts and not f.name.startswith("."):
            f.unlink(missing_ok=True)
            cleaned += 1
    return cleaned
