"""
ip-what — single-endpoint visitor geolocation.

Detects the visitor's public IP(s) and returns geolocation data + IP type.
Supports both IPv4 and IPv6.

Databases (auto-downloaded on startup):
  Primary:  IP66              — country, ASN, continent, proxy/Tor flags, RIR
  City:     GeoLite2-City     — city, lat/lon, timezone, postal, region (v4+v6)
  Classify: Umkus ip-index    — residential/datacenter classification

Enrichment API (for IPv4 proxy/mobile/hosting flags):
  ip.pn/json/{IP} — no rate limit, returns mobile/proxy/hosting booleans

Attribution:
  IP geolocation data from ip66.dev (CC BY 4.0)
  City-level data from MaxMind GeoLite2 (CC BY-SA 4.0)
  IP classification from Umkus/ip-index (GPL 3.0)
  Proxy flags from ip.pn (free API)
"""

import asyncio
import json
import ipaddress
import logging
import os
import sys
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import aiohttp
import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from utils.downloader import download_all_dbs, download_tor_exit_list, cleanup_stale_files
from utils.access import AccessLog, note
from utils.geoip import GeoIPEngine

# ── Config ──────────────────────────────────────────────────────────────────

DB_DIR = Path(os.getenv("DB_DIR", "/data/db"))
COUNTRY_DB_URL = os.getenv("COUNTRY_DB_URL", "")
ASN_DB_URL = os.getenv("ASN_DB_URL", "")
CITY_DB_URL = os.getenv("CITY_DB_URL", "")
CLASSIFICATION_DB_URL = os.getenv("CLASSIFICATION_DB_URL", "")
IPPN_API_BASE = os.getenv("IPPN_API_BASE", "https://ip.pn/json/")
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "3000"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
MAX_ENRICHMENT_BYTES = 64 * 1024

# ── Logging ─────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s  %(name)-20s %(levelname)-8s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S%z",
    stream=sys.stdout,
)
logger = logging.getLogger("ip-what")

MANILA_TIMEZONE = ZoneInfo("Asia/Manila")


def next_database_refresh(current_time: datetime) -> datetime:
    """Return the next strictly-future Monday at midnight in Manila time."""
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("current_time must be timezone-aware")

    manila_time = current_time.astimezone(MANILA_TIMEZONE)
    days_until_monday = (7 - manila_time.weekday()) % 7
    scheduled_time = manila_time.replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=days_until_monday)

    if scheduled_time <= manila_time:
        scheduled_time += timedelta(days=7)

    return scheduled_time


def _database_url_config() -> dict[str, str | None]:
    """Build the configured MMDB URL mapping used at startup and refresh."""
    return {
        "country_db_url": COUNTRY_DB_URL or None,
        "asn_db_url": ASN_DB_URL or None,
        "city_db_url": CITY_DB_URL or None,
        "classification_db_url": CLASSIFICATION_DB_URL or None,
    }


async def _refresh_database_data() -> None:
    """Force-refresh data files and replace any MMDB readers that loaded."""
    global tor_exit_ips

    logger.info("Starting scheduled database refresh")
    db_paths = await download_all_dbs(
        _database_url_config(), DB_DIR, force=True
    )
    for database_type, database_path in db_paths.items():
        if database_path is not None:
            geoip.load(database_type, database_path)

    cleanup_stale_files(DB_DIR)

    tor_exit_path = DB_DIR / "tor_exit_list.txt"
    try:
        tor_download_result = await download_tor_exit_list(
            tor_exit_path, force=True
        )
        if tor_download_result.list_is_current or tor_download_result.ip_addresses:
            tor_exit_ips = tor_download_result.ip_addresses
        logger.info("Loaded %d Tor exit IPs", len(tor_exit_ips))
    except Exception as exc:
        logger.warning("Failed to refresh Tor exit list: %s", exc)

    logger.info("Scheduled database refresh complete")


async def _weekly_database_refresh_loop() -> None:
    """Refresh geolocation databases every Monday at 00:00 Manila time."""
    while True:
        current_time = datetime.now(MANILA_TIMEZONE)
        scheduled_time = next_database_refresh(current_time)
        seconds_until_refresh = (scheduled_time - current_time).total_seconds()
        logger.info(
            "Next database refresh: %s (Asia/Manila)",
            scheduled_time.isoformat(),
        )
        await asyncio.sleep(max(seconds_until_refresh, 0))

        try:
            await _refresh_database_data()
        except Exception:
            logger.exception("Scheduled database refresh failed")

# ── Globals ─────────────────────────────────────────────────────────────────

geoip = GeoIPEngine()
http_session: aiohttp.ClientSession | None = None
tor_exit_ips: set[str] = set()


# ── Lifespan ────────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http_session, tor_exit_ips
    logger.info("Starting ip-what")
    http_session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=5),
        headers={"User-Agent": "ip-what/1.0", "Accept-Encoding": "identity"},
        auto_decompress=False,
    )

    config = _database_url_config()

    db_paths = await download_all_dbs(config, DB_DIR)
    geoip.load("country", db_paths.get("country"))
    geoip.load("asn", db_paths.get("asn"))
    geoip.load("city", db_paths.get("city"))
    geoip.load("classification", db_paths.get("classification"))
    cleanup_stale_files(DB_DIR)

    # Download Tor exit list (non-critical — IP66 fallback if this fails)
    tor_exit_path = DB_DIR / "tor_exit_list.txt"
    try:
        tor_download_result = await download_tor_exit_list(tor_exit_path)
        tor_exit_ips = tor_download_result.ip_addresses
        logger.info("Loaded %d Tor exit IPs", len(tor_exit_ips))
    except Exception as exc:
        logger.warning("Failed to load Tor exit list: %s", exc)
        tor_exit_ips = set()

    available = []
    if geoip.has_country:
        available.append("country+ASN+proxy")
    if geoip.has_city:
        available.append("city")
    if geoip.has_classification:
        available.append("classification")
    logger.info("Available lookups: %s", ", ".join(available) or "NONE!")
    refresh_task = asyncio.create_task(
        _weekly_database_refresh_loop(),
        name="weekly-database-refresh",
    )
    try:
        yield
    finally:
        refresh_task.cancel()
        with suppress(asyncio.CancelledError):
            await refresh_task

        if http_session:
            await http_session.close()
        geoip.close()
        logger.info("Shut down")


# ── App ─────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="ip-what",
    version="3.0.0",
    description="Visitor IP geolocation — detects your IP and returns location data + IP type",
    lifespan=lifespan,
    # Hide auto-generated API docs / schema — this is an unauthenticated
    # public API; no OpenAPI surface should be exposed.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# ── Security headers middleware ─────────────────────────────────────────


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add hardening headers to every response."""

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
        return response


# Permissive CORS — this is a public API meant to be called from anywhere.
# If you need to restrict origins, set the CORS_ORIGINS env var.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET"],
    allow_headers=["*"],
)
app.add_middleware(SecurityHeadersMiddleware)


def _get_visitor_ip(request: Request) -> str:
    """Extract the visitor's real public IP from request headers.

    Priority: CF-Connecting-IP > X-Real-IP > X-Forwarded-For > client.host
    """
    cf = request.headers.get("CF-Connecting-IP")
    xri = request.headers.get("X-Real-IP")
    xff = request.headers.get("X-Forwarded-For")
    direct = request.client.host if request.client else None

    return (
        cf.split(",")[0].strip()
        if cf
        else (xri.strip()
              if xri
              else (xff.split(",")[0].strip()
                    if xff
                    else (direct if direct else "unknown")))
    )


app.add_middleware(AccessLog, resolve=_get_visitor_ip)


def _parse_public_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Normalize a globally routable unicast address, without scope IDs."""
    if "%" in value:
        raise ValueError("Scoped addresses are not supported")
    parsed = ipaddress.ip_address(value)
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
        parsed = parsed.ipv4_mapped
    if (not parsed.is_global or parsed.is_multicast or parsed.is_reserved
            or parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified
            or (isinstance(parsed, ipaddress.IPv6Address) and parsed.is_site_local)):
        raise ValueError("Non-public IP address")
    return parsed


async def _fetch_ip_pn(ip_str: str) -> dict | None:
    """Query ip.pn API for IPv4 proxy/mobile/hosting flags.

    Returns dict with mobile/proxy/hosting bools, or None on failure.
    ip.pn is IPv4-only — returns None for IPv6 addresses.
    """
    # Skip IPv6 — ip.pn doesn't support it
    try:
        ip_obj = _parse_public_ip(ip_str)
        if isinstance(ip_obj, ipaddress.IPv6Address):
            return None
    except ValueError:
        return None

    url = urljoin(IPPN_API_BASE, ip_str)
    try:
        async with http_session.get(url) as resp:
            if resp.status != 200:
                note(issue="upstream_http_error", upstream_status=resp.status)
                return None
            if resp.headers.get("Content-Encoding", "identity").lower() != "identity":
                return None
            if resp.content_type != "application/json" and not resp.content_type.endswith("+json"):
                return None
            if resp.content_length is not None and resp.content_length > MAX_ENRICHMENT_BYTES:
                return None
            body = bytearray()
            async for chunk in resp.content.iter_chunked(8192):
                if len(body) + len(chunk) > MAX_ENRICHMENT_BYTES:
                    return None
                body.extend(chunk)
            data = json.loads(body)
            if not isinstance(data, dict):
                return None
            if data.get("status") != "success":
                return None
            return {
                "mobile": bool(data.get("mobile", False)),
                "proxy": bool(data.get("proxy", False)),
                "hosting": bool(data.get("hosting", False)),
                "type": data.get("type"),
            }
    except Exception as exc:
        note(issue="upstream_timeout" if isinstance(exc, TimeoutError) else "upstream_error")
        return None


def _derive_ip_type(
    country_record: dict | None,
    classification_record: dict | None,
    ippn_data: dict | None = None,
    ip_str: str | None = None,
) -> str:
    """Determine the type of IP (residential/datacenter/vpn/tor/proxy/unknown).

    Priority order (highest first):
      1. Tor exit node (dan.me.uk list)
      2. Tor exit node (IP66)
      3. Anonymous VPN
      4. Public proxy
      5. Hosting/datacenter
      6. Residential
      7. Unknown
    """
    # 0. Check dan.me.uk Tor exit list (most authoritative Tor source)
    if ip_str and tor_exit_ips and ip_str in tor_exit_ips:
        return "tor"

    # 1. Check IP66 security flags (strongest signal — works for v4+v6)
    if country_record and "anonymous_ip" in country_record:
        anon = country_record["anonymous_ip"]
        if anon.get("is_tor_exit_node"):
            return "tor"
        if anon.get("is_anonymous_vpn"):
            return "vpn"
        if anon.get("is_public_proxy"):
            return "proxy"

    # 2. Check ip.pn flags (IPv4 only)
    if ippn_data:
        if ippn_data.get("proxy"):
            return "proxy"
        if ippn_data.get("hosting"):
            return "datacenter"

    # 3. Check Umkus classification
    if classification_record:
        hosting = classification_record.get("hosting")
        if hosting == 1:
            return "datacenter"
        elif hosting == 0:
            if country_record:
                anon = country_record.get("anonymous_ip", {})
                if anon.get("is_hosting_provider"):
                    return "datacenter"
            return "residential"

    # 4. Fall back to IP66 host provider flag
    if country_record:
        anon = country_record.get("anonymous_ip", {})
        if anon.get("is_hosting_provider"):
            return "datacenter"

    return "unknown"


def _geoip_extract(ip_str: str) -> dict:
    """Query local MMDB databases and return enriched geo data."""
    result = {}

    # ── Country/ASN lookup (IP66) ───────────────────────────────────────
    country_record = geoip.lookup("country", ip_str)

    if country_record:
        # Country
        if "country" in country_record and isinstance(country_record["country"], dict):
            c = country_record["country"]
            if "iso_code" in c:
                result["country_code"] = c["iso_code"]
            if "names" in c and isinstance(c["names"], dict):
                result["country_name"] = c["names"].get("en")

        # Registered country (backup for country_code)
        if "registered_country" in country_record and isinstance(country_record["registered_country"], dict):
            rc = country_record["registered_country"]
            if "iso_code" in rc and "country_code" not in result:
                result["country_code"] = rc["iso_code"]
            if "names" in rc and isinstance(rc["names"], dict) and "country_name" not in result:
                result["country_name"] = rc["names"].get("en")

        # Continent
        if "continent" in country_record and isinstance(country_record["continent"], dict):
            cont = country_record["continent"]
            if "code" in cont:
                result["continent_code"] = cont["code"]
            if "names" in cont and isinstance(cont["names"], dict):
                result["continent_name"] = cont["names"].get("en")

        # ASN
        if "autonomous_system_number" in country_record:
            asn_val = country_record["autonomous_system_number"]
            if asn_val is not None:
                result["asn"] = f"AS{asn_val}"
        if "autonomous_system_organization" in country_record:
            org = country_record["autonomous_system_organization"]
            if org:
                result["as_org"] = org

        # RIR
        if "rir" in country_record:
            result["rir"] = country_record["rir"]

    # ── Separate ASN DB ─────────────────────────────────────────────────
    asn_record = geoip.lookup("asn", ip_str)
    if asn_record and "asn" not in result:
        if "asn" in asn_record and isinstance(asn_record["asn"], str):
            result["asn"] = f"AS{asn_record['asn']}"
        if "as_org" not in result:
            for key in ["org", "name", "autonomous_system_organization"]:
                if key in asn_record and asn_record[key]:
                    result["as_org"] = asn_record[key]
                    break

    # ── City lookup (GeoLite2-City — works for v4+v6) ───────────────────
    city_record = geoip.lookup("city", ip_str)
    if city_record:
        # Official GeoLite2 nested format: city.names.en
        if "city" in city_record and isinstance(city_record["city"], dict):
            city_names = city_record["city"].get("names", {})
            if city_names.get("en"):
                result["city"] = city_names["en"]

        # Location block
        if "location" in city_record and isinstance(city_record["location"], dict):
            loc = city_record["location"]
            if loc.get("latitude") is not None:
                result["latitude"] = loc["latitude"]
            if loc.get("longitude") is not None:
                result["longitude"] = loc["longitude"]
            if loc.get("time_zone"):
                result["timezone"] = loc["time_zone"]
            if loc.get("accuracy_radius") is not None:
                result["accuracy_radius"] = loc["accuracy_radius"]

        # Postal code
        if "postal" in city_record and isinstance(city_record["postal"], dict):
            if city_record["postal"].get("code"):
                result["postal_code"] = city_record["postal"]["code"]

        # Subdivisions (state/region)
        if "subdivisions" in city_record and isinstance(city_record["subdivisions"], list):
            for sub in city_record["subdivisions"]:
                if isinstance(sub, dict):
                    sub_names = sub.get("names", {})
                    if sub_names.get("en"):
                        result["region"] = sub_names["en"]
                        break

        # GeoLite2 country/continent overrides IP66 — GeoLite2 does
        # *actual* IP geolocation (physical location), while IP66's country
        # is based on registration/allocation (e.g. RIPE) which can differ
        # from physical location for VPN/proxy IPs.
        if "country" in city_record and isinstance(city_record["country"], dict):
            c = city_record["country"]
            if c.get("iso_code"):
                result["country_code"] = c["iso_code"]
            c_names = c.get("names", {})
            if c_names.get("en"):
                result["country_name"] = c_names["en"]

        if "continent" in city_record and isinstance(city_record["continent"], dict):
            cont = city_record["continent"]
            if cont.get("code"):
                result["continent_code"] = cont["code"]
            c_names = cont.get("names", {})
            if c_names.get("en"):
                result["continent_name"] = c_names["en"]

        # Registered country from GeoLite2 — this tells you the owner's
        # registry country (useful for VPNs, hosting). Store separately
        # so it doesn't interfere with physical geolocation.
        if "registered_country" in city_record and isinstance(city_record["registered_country"], dict):
            rc = city_record["registered_country"]
            if rc.get("iso_code"):
                result["registered_country"] = rc["iso_code"]

        # ASN backfill from city
        if "asn" not in result and "traits" in city_record and isinstance(city_record["traits"], dict):
            traits = city_record["traits"]
            asn_val = traits.get("autonomous_system_number")
            if asn_val is not None:
                result["asn"] = f"AS{asn_val}"
            if not result.get("as_org") and traits.get("autonomous_system_organization"):
                result["as_org"] = traits["autonomous_system_organization"]

    # ── Classification ──────────────────────────────────────────────────
    classification_record = geoip.lookup("classification", ip_str)
    if classification_record and "as_org" not in result and classification_record.get("asn_name"):
        result["as_org"] = classification_record["asn_name"]

    return result


def _derive_flags(
    country_record: dict | None,
    classification_record: dict | None,
    ippn_data: dict | None = None,
) -> tuple[bool, bool, bool]:
    """Derive mobile/proxy/hosting booleans.

    Priority:
      1. ip.pn API (IPv4 only — authoritative for mobile/proxy)
      2. IP66 anonymous_ip flags
      3. Umkus classification

    Returns: (mobile, proxy, hosting)
    """
    mobile, proxy, hosting = False, False, False

    # 1. ip.pn data if available (only for IPv4)
    if ippn_data:
        mobile = ippn_data.get("mobile", False)
        proxy = ippn_data.get("proxy", False)
        hosting = ippn_data.get("hosting", False)

        # Cross-validate with local MMDBs — ip.pn occasionally gets it wrong
        # (e.g., marks a datacenter IP as mobile, or misses hosting flag)
        if classification_record and classification_record.get("hosting") == 1:
            hosting = True  # Umkus says it's hosting → trust that
            mobile = False  # A datacenter IP cannot be mobile

        if country_record and "anonymous_ip" in country_record:
            anon = country_record["anonymous_ip"]
            if any([
                anon.get("is_tor_exit_node"),
                anon.get("is_public_proxy"),
                anon.get("is_anonymous_vpn"),
            ]):
                proxy = True
            if anon.get("is_hosting_provider"):
                hosting = True
                mobile = False

        return mobile, proxy, hosting

    # 2. Derive from local MMDBs (works for both IPv4 and IPv6)
    if country_record and "anonymous_ip" in country_record:
        anon = country_record["anonymous_ip"]
        if anon.get("is_tor_exit_node") or anon.get("is_public_proxy") or anon.get("is_anonymous_vpn"):
            proxy = True
        if anon.get("is_hosting_provider"):
            hosting = True

    if classification_record:
        if classification_record.get("hosting") == 1:
            hosting = True

    return mobile, proxy, hosting


def _clean_result(data: dict) -> dict:
    """Remove None/empty values from result dict."""
    clean = {}
    for k, v in data.items():
        if v is None or v == "" or v == {} or v == []:
            continue
        if isinstance(v, dict) and not any(v.values()):
            continue
        clean[k] = v
    return clean


# ── Single endpoint ─────────────────────────────────────────────────────────


@app.get("/")
async def geolocate_me(request: Request):
    """Returns geolocation + IP type for the visitor's IP address.

    Detects the visitor's IP (IPv4 or IPv6) and
    enriches it with local MMDB lookups + ip.pn API for proxy flags.
    """
    visitor_ip = _get_visitor_ip(request)
    try:
        parsed = _parse_public_ip(visitor_ip)
    except ValueError:
        note(invalid_visitor=True)
        return JSONResponse(
            {"error": "non_public_ip", "detail": PUBLIC_IP_HELP},
            status_code=400,
        )
    return JSONResponse(await _lookup_geo(str(parsed)))


# ── Shared lookup logic ─────────────────────────────────────────────────────


async def _lookup_geo(ip_str: str) -> dict:
    """Return full geolocation + classification for a single IP string.

    Shared by GET / (visitor IP) and GET /info/{ip} (explicit IP) so both
    produce identical, consistent responses.
    """
    # Pre-fetch MMDB records for this IP
    country_record = geoip.lookup("country", ip_str)
    classification_record = geoip.lookup("classification", ip_str)

    # Full geo + classification
    result = {"ip": ip_str}
    result.update(_geoip_extract(ip_str))

    # ip.pn enrichment for IPv4 → mobile/proxy/hosting booleans
    ippn_data = await _fetch_ip_pn(ip_str)
    mobile, proxy, hosting = _derive_flags(
        country_record, classification_record, ippn_data
    )
    result["mobile"] = mobile
    result["proxy"] = proxy
    result["hosting"] = hosting

    # IP type classification
    result["ip_type"] = _derive_ip_type(country_record, classification_record, ippn_data, ip_str=ip_str)

    # Source attribution
    sources = ["ip66.dev (CC BY 4.0)", "MaxMind GeoLite2 (CC BY-SA 4.0)", "Umkus/ip-index (GPL 3.0)", "ip.pn (free API)", "dan.me.uk Tor exit list"]
    result["source"] = ", ".join(sources)

    if result.get("country_code"):
        note(lookup_country=result["country_code"])
    return _clean_result(result)


PUBLIC_IP_HELP = (
    "Path must be a public IP address (IPv4 or IPv6). "
    "Private, loopback, link-local, reserved, and multicast ranges are rejected."
)


@app.get("/info/{ip}")
async def geolocate_ip(ip: str):
    """Returns geolocation + IP type for an explicit public IP address.

    Only accepts reachable public IPs (IPv4 or IPv6). Private/reserved
    ranges are rejected with 400 to avoid acting as an internal-range oracle.
    """
    try:
        ipaddress.ip_address(ip)
    except ValueError:
        note(invalid_target=True)
        return JSONResponse(
            {"error": "invalid_ip", "detail": f"'{ip}' is not a valid IP address."},
            status_code=400,
        )

    try:
        parsed = _parse_public_ip(ip)
    except ValueError:
        note(invalid_target=True)
        return JSONResponse(
            {"error": "non_public_ip", "detail": PUBLIC_IP_HELP},
            status_code=400,
        )

    return JSONResponse(await _lookup_geo(str(parsed)))


@app.get("/health")
async def health():
    """Health check."""
    dbs = {
        "country_asn": geoip.has_country,
        "city": geoip.has_city,
        "classification": geoip.has_classification,
    }
    loaded = [k for k, v in dbs.items() if v]
    return {
        "status": "ok",
        "databases": dbs,
        "loaded": loaded,
    }


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    uvicorn.run(
        "app:app",
        host=HOST,
        port=PORT,
        log_level=LOG_LEVEL.lower(),
        access_log=False,
        reload=False,
    )
