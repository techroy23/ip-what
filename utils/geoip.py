"""
IP geolocation lookup engine using maxminddb reader.

Safely loads MMDB files with graceful fallback:
if a DB file is missing or corrupted, we return None
for that lookup rather than crashing.
"""

import logging
from pathlib import Path

import maxminddb

logger = logging.getLogger("ip-db.geoip")


class GeoIPEngine:
    """Thread-safe MMDB reader wrapper with graceful fallback."""

    def __init__(self) -> None:
        self._readers: dict[str, maxminddb.Reader | None] = {
            "country": None,
            "asn": None,
            "city": None,
            "classification": None,
        }

    def load(self, db_type: str, db_path: Path | None) -> None:
        """Open an MMDB file into the reader slot.

        Args:
            db_type: One of 'country', 'asn', 'city'.
            db_path: Path to the .mmdb file, or None to skip.
        """
        if db_path is None or not db_path.exists():
            self._readers[db_type] = None
            if db_type in self._readers:
                logger.info("No %s DB — %s lookups will return None", db_type, db_type)
            return

        try:
            self._readers[db_type] = maxminddb.open_database(str(db_path))
            metadata = self._readers[db_type].metadata()
            logger.info(
                "Loaded %s DB: %s v%s (%d records, built %s)",
                db_type,
                metadata.database_type,
                metadata.binary_format_major_version,
                metadata.node_count,
                metadata.build_epoch,
            )
        except Exception as exc:
            logger.error("Failed to load %s DB from %s: %s", db_type, db_path, exc)
            self._readers[db_type] = None

    def lookup(self, db_type: str, ip_str: str) -> dict | None:
        """Look up an IP address in the specified database.

        Args:
            db_type: One of 'country', 'asn', 'city'.
            ip_str: IP address string (IPv4 or IPv6).

        Returns:
            Decoded record dict, or None if DB not loaded / IP not found / error.
        """
        reader = self._readers.get(db_type)
        if reader is None:
            return None
        try:
            result = reader.get(ip_str)
            return result
        except ValueError:
            # Invalid IP string
            return None
        except Exception as exc:
            logger.warning("Lookup error in %s DB for %s: %s", db_type, ip_str, exc)
            return None

    def close(self) -> None:
        """Close all open readers."""
        for db_type, reader in self._readers.items():
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass
                self._readers[db_type] = None

    @property
    def has_country(self) -> bool:
        return self._readers["country"] is not None

    @property
    def has_asn(self) -> bool:
        return self._readers["asn"] is not None

    @property
    def has_city(self) -> bool:
        return self._readers["city"] is not None

    @property
    def has_classification(self) -> bool:
        return self._readers["classification"] is not None
