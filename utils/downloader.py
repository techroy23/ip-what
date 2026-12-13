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
import maxminddb

logger = logging.getLogger("ip-db.downloader")

# How long to keep a cached DB before re-downloading (seconds)
# Default: 6 hours — balances freshness against startup time
CACHE_TTL = 6 * 60 * 60


def _etag_path(db_path: Path) -> Path:
    return db_path.with_suffix(db_path.suffix + ".etag")


def _hash_path(db_path: Path) -> Path:
    return db_path.with_suffix(db_path.suffix + ".sha256")


MAX_MMDB_BYTES = 256 * 1024 * 1024
MAX_TOR_LIST_BYTES = 4 * 1024 * 1024
DOWNLOAD_ATTEMPTS = 2


class InvalidDownload(ValueError):
    """An upstream response is too large or cannot be used."""


def _usable_mmdb(path: Path) -> bool:
    """Check the MMDB structure and sample lookups, not its authenticity."""
    try:
        with maxminddb.open_database(str(path)) as reader:
            metadata = reader.metadata()
            if (metadata.node_count <= 0 or metadata.ip_version not in (4, 6)
                    or metadata.record_size not in (24, 28, 32)):
                return False
            tree_size = metadata.node_count * metadata.record_size // 4
            if path.stat().st_size <= tree_size + 16:
                return False
            for ip in ("1.1.1.1", "8.8.8.8", "9.9.9.9"):
                reader.get(ip)
            if metadata.ip_version == 6:
                for ip in ("2001:4860:4860::8888", "2606:4700:4700::1111"):
                    reader.get(ip)
        return True
    except Exception as exc:
        logger.warning("Unusable MMDB %s: %s", path.name, exc)
        return False


def _check_content_length(response, limit: int) -> None:
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise InvalidDownload("Unexpected compressed response")
    if response.content_length is not None and response.content_length > limit:
        raise InvalidDownload("Content-Length exceeds download limit")


async def download_db(url: str | None, db_path: Path, force: bool = False) -> Path | None:
    """Stream, validate and atomically install a usable MMDB; retry invalid data."""
    if not url:
        return None
    db_path = db_path.resolve()
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("Cannot create directory %s: %s", db_path.parent, exc)
        return None

    cached_ok = db_path.is_file() and _usable_mmdb(db_path)
    if cached_ok and not force:
        try:
            if time.time() - db_path.stat().st_mtime < CACHE_TTL:
                logger.info("Using cached %s", db_path.name)
                return db_path
        except OSError:
            pass

    headers = {}
    etag_file = _etag_path(db_path)
    if cached_ok:
        try:
            if etag_file.is_file():
                headers["If-None-Match"] = etag_file.read_text().strip()
        except OSError:
            pass

    for attempt in range(DOWNLOAD_ATTEMPTS):
        temporary_path = None
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=120),
                headers={"User-Agent": "ip-what/1.0", "Accept-Encoding": "identity"},
                auto_decompress=False,
            ) as session:
                async with session.get(url, headers=headers if attempt == 0 else {}) as resp:
                    if resp.status == 304:
                        if db_path.is_file() and _usable_mmdb(db_path):
                            db_path.touch()
                            return db_path
                        raise InvalidDownload("304 without a usable cached database")
                    resp.raise_for_status()
                    _check_content_length(resp, MAX_MMDB_BYTES)
                    digest = hashlib.sha256()
                    size = 0
                    with tempfile.NamedTemporaryFile(
                        mode="wb", prefix=f"{db_path.name}.", suffix=".tmp",
                        dir=db_path.parent, delete=False,
                    ) as temporary_file:
                        temporary_path = Path(temporary_file.name)
                        async for chunk in resp.content.iter_chunked(64 * 1024):
                            size += len(chunk)
                            if size > MAX_MMDB_BYTES:
                                raise InvalidDownload("MMDB exceeds download limit")
                            digest.update(chunk)
                            temporary_file.write(chunk)

                    if not _usable_mmdb(temporary_path):
                        raise InvalidDownload("Downloaded file failed MMDB usability checks")
                    checksum = resp.headers.get("X-Checksum-Sha256")
                    actual = digest.hexdigest()
                    if checksum and actual != checksum.strip().lower():
                        logger.warning(
                            "SHA-256 mismatch for %s (expected %s, got %s); "
                            "accepting structurally usable database per policy",
                            db_path.name, checksum, actual,
                        )
                    os.replace(temporary_path, db_path)
                    # Sidecar failures must not invalidate a successfully installed DB.
                    try:
                        etag = resp.headers.get("ETag")
                        if etag:
                            etag_file.write_text(etag)
                        else:
                            etag_file.unlink(missing_ok=True)
                        _hash_path(db_path).write_text(actual)
                    except OSError as exc:
                        logger.warning("Could not update cache metadata: %s", exc)
                    logger.info("Downloaded %s (%.1f MB)", db_path.name, size / 1_048_576)
                    return db_path
        except (InvalidDownload, aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            logger.warning("Download attempt %d/%d failed for %s: %s",
                           attempt + 1, DOWNLOAD_ATTEMPTS, db_path.name, exc)
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove temporary file %s", temporary_path)

    if db_path.is_file() and _usable_mmdb(db_path):
        logger.warning("Falling back to usable stale cache for %s", db_path.name)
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
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                     "Accept-Encoding": "identity"},
            auto_decompress=False,
        ) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                _check_content_length(resp, MAX_TOR_LIST_BYTES)
                body = bytearray()
                async for chunk in resp.content.iter_chunked(64 * 1024):
                    if len(body) + len(chunk) > MAX_TOR_LIST_BYTES:
                        raise InvalidDownload("Tor list exceeds download limit")
                    body.extend(chunk)
                text = body.decode("utf-8")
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

    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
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
