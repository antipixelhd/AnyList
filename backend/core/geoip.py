"""Privacy-safe local coarse location lookup for aggregate observability metrics.

Resolves an incoming request to a coarse 2-letter ISO 3166-1 alpha-2 country
code and optional coarse metro/region label + 0.1-degree (~11 km) rounded
coordinates strictly in memory. Client IP addresses are never persisted,
logged, or exported.

Supported sources (in priority order):
1. Local offline MaxMind GeoLite2 / DB-IP Lite City or Country ``.mmdb`` file
   pointed to by ``ANYLIST_GEOIP_MMDB_PATH`` (pure-Python reader, read-only
   ``mmap``).
2. ``CF-IPCountry`` header when behind Cloudflare (zero IP inspection) as
   country-level fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import mmap
import os
import re
import struct
from pathlib import Path
from typing import Any


_ISO_COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
_NON_COUNTRY_CODES = frozenset({"XX", "T1", "A1", "A2"})
_METADATA_MARKER = b"\xab\xcd\xefMaxMind.com"


@dataclass(frozen=True)
class GeoLocation:
    country: str
    location: str | None = None
    lat: float | None = None
    lon: float | None = None


def normalize_country_code(value: str | None) -> str | None:
    if not value:
        return None
    code = value.strip().upper()
    if not _ISO_COUNTRY_RE.fullmatch(code) or code in _NON_COUNTRY_CODES:
        return None
    return code


def _clean_place_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    # Strip sub-district parentheticals (e.g. "Berlin (Bezirk Mitte)" -> "Berlin")
    base = value.split("(", 1)[0]
    cleaned = " ".join(base.strip().split())
    if not cleaned:
        return None
    return cleaned[:48]


def _extract_english_name(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    names = entry.get("names")
    if isinstance(names, dict):
        for lang in ("en", "de"):
            name = _clean_place_name(names.get(lang))
            if name:
                return name
        for val in names.values():
            name = _clean_place_name(val)
            if name:
                return name
    return _clean_place_name(entry.get("name"))


def extract_client_ip(scope: dict[str, Any]) -> str | None:
    """Extract the best-effort client IP from an ASGI HTTP scope (in memory only)."""
    headers: dict[bytes, bytes] = {}
    for raw_key, raw_value in scope.get("headers") or ():
        key = raw_key.lower()
        if key not in headers:
            headers[key] = raw_value

    for header in (b"cf-connecting-ip", b"x-real-ip", b"x-forwarded-for"):
        raw = headers.get(header)
        if raw:
            candidate = raw.decode("latin1").split(",", 1)[0].strip()
            if candidate:
                return candidate

    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client and isinstance(client[0], str):
        return client[0].strip() or None
    return None


class _MMDBReader:
    """Minimal read-only MaxMind DB v2 reader for Country/City lookup."""

    def __init__(self, path: Path) -> None:
        self._file = path.open("rb")
        self._buf = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
        marker_pos = self._buf.rfind(_METADATA_MARKER)
        if marker_pos == -1:
            self.close()
            raise ValueError("Invalid MMDB file: metadata marker not found")
        meta, _ = self._decode(marker_pos + len(_METADATA_MARKER), 0)
        if not isinstance(meta, dict):
            self.close()
            raise ValueError("Invalid MMDB metadata")
        self._node_count = int(meta["node_count"])
        self._record_size = int(meta["record_size"])
        self._ip_version = int(meta.get("ip_version", 6))
        self._node_byte_size = (self._record_size * 2) // 8
        self._tree_size = self._node_count * self._node_byte_size
        self._data_base = self._tree_size + 16
        self._ipv4_start = self._find_ipv4_start() if self._ip_version == 6 else 0

    def close(self) -> None:
        try:
            self._buf.close()
        finally:
            self._file.close()

    def _find_ipv4_start(self) -> int:
        node = 0
        for _ in range(96):
            if node >= self._node_count:
                break
            node = self._read_node(node, 0)
        return node

    def _read_node(self, node_number: int, bit: int) -> int:
        offset = node_number * self._node_byte_size
        if self._record_size == 24:
            start = offset + (bit * 3)
            b = self._buf[start : start + 3]
            return (b[0] << 16) | (b[1] << 8) | b[2]
        if self._record_size == 28:
            mid = self._buf[offset + 3]
            if bit == 0:
                b = self._buf[offset : offset + 3]
                return ((mid & 0xF0) << 20) | (b[0] << 16) | (b[1] << 8) | b[2]
            b = self._buf[offset + 4 : offset + 7]
            return ((mid & 0x0F) << 24) | (b[0] << 16) | (b[1] << 8) | b[2]
        if self._record_size == 32:
            start = offset + (bit * 4)
            return struct.unpack(">I", self._buf[start : start + 4])[0]
        raise ValueError(f"Unsupported MMDB record size: {self._record_size}")

    def lookup_record(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> dict[str, Any] | None:
        if isinstance(ip, ipaddress.IPv4Address):
            packed = ip.packed
            node = self._ipv4_start
            bits = 32
        else:
            if self._ip_version == 4:
                return None
            packed = ip.packed
            node = 0
            bits = 128

        for bit_index in range(bits):
            if node >= self._node_count:
                break
            byte = packed[bit_index >> 3]
            bit = (byte >> (7 - (bit_index & 7))) & 1
            node = self._read_node(node, bit)

        if node == self._node_count or node < self._node_count:
            return None
        data_offset = (node - self._node_count) + self._tree_size
        if data_offset >= len(self._buf):
            return None
        record, _ = self._decode(data_offset, self._data_base)
        return record if isinstance(record, dict) else None

    def lookup_location(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> GeoLocation | None:
        record = self.lookup_record(ip)
        if not record:
            return None
        country: str | None = None
        for key in ("country", "registered_country"):
            entry = record.get(key)
            if isinstance(entry, dict):
                country = normalize_country_code(entry.get("iso_code"))
                if country:
                    break
        if not country:
            return None

        city = _extract_english_name(record.get("city"))
        region = None
        subdivisions = record.get("subdivisions")
        if isinstance(subdivisions, list) and subdivisions:
            region = _extract_english_name(subdivisions[0])

        place = city or region
        label = f"{place}, {country}" if place else country

        lat = None
        lon = None
        loc = record.get("location")
        if isinstance(loc, dict):
            raw_lat = loc.get("latitude")
            raw_lon = loc.get("longitude")
            if isinstance(raw_lat, (int, float)) and isinstance(raw_lon, (int, float)):
                # Round to 0.1 deg (~11 km) coarse metro grid for privacy.
                lat = round(float(raw_lat), 1)
                lon = round(float(raw_lon), 1)

        return GeoLocation(country=country, location=label, lat=lat, lon=lon)

    def lookup_country(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
        loc = self.lookup_location(ip)
        return loc.country if loc else None

    def _decode(self, offset: int, base: int) -> tuple[Any, int]:
        ctrl = self._buf[offset]
        offset += 1
        data_type = ctrl >> 5
        if data_type == 0:
            data_type = self._buf[offset] + 7
            offset += 1

        if data_type == 1:  # pointer
            size = (ctrl >> 3) & 0x03
            val = ctrl & 0x07
            if size == 0:
                ptr = (val << 8) + self._buf[offset]
                offset += 1
            elif size == 1:
                ptr = ((val << 16) + int.from_bytes(self._buf[offset : offset + 2], "big")) + 2048
                offset += 2
            elif size == 2:
                ptr = ((val << 24) + int.from_bytes(self._buf[offset : offset + 3], "big")) + 526336
                offset += 3
            else:
                ptr = int.from_bytes(self._buf[offset : offset + 4], "big")
                offset += 4
            value, _ = self._decode(base + ptr, base)
            return value, offset

        size = ctrl & 0x1F
        if size == 29:
            size = 29 + self._buf[offset]
            offset += 1
        elif size == 30:
            size = 285 + int.from_bytes(self._buf[offset : offset + 2], "big")
            offset += 2
        elif size == 31:
            size = 65821 + int.from_bytes(self._buf[offset : offset + 3], "big")
            offset += 3

        if data_type == 2:  # utf8 string
            return self._buf[offset : offset + size].decode("utf-8", errors="replace"), offset + size
        if data_type == 3:  # double
            return struct.unpack(">d", self._buf[offset : offset + 8])[0], offset + 8
        if data_type == 4:  # bytes
            return self._buf[offset : offset + size], offset + size
        if data_type in (5, 6, 9, 10):  # uint16, uint32, uint64, uint128
            return int.from_bytes(self._buf[offset : offset + size], "big"), offset + size
        if data_type == 8:  # int32
            return int.from_bytes(self._buf[offset : offset + size], "big", signed=True), offset + size
        if data_type == 7:  # map
            result: dict[Any, Any] = {}
            for _ in range(size):
                k, offset = self._decode(offset, base)
                v, offset = self._decode(offset, base)
                result[k] = v
            return result, offset
        if data_type == 11:  # array
            items: list[Any] = []
            for _ in range(size):
                v, offset = self._decode(offset, base)
                items.append(v)
            return items, offset
        if data_type == 14:  # boolean
            return bool(size), offset
        if data_type == 15:  # float
            return struct.unpack(">f", self._buf[offset : offset + 4])[0], offset + 4
        return None, offset + size


class CountryResolver:
    """Thread-safe coarse location resolver backed by local MMDB + CF header."""

    def __init__(self, mmdb_path: str | None = None) -> None:
        self._reader: _MMDBReader | None = None
        if mmdb_path:
            path = Path(mmdb_path)
            if path.is_file():
                try:
                    self._reader = _MMDBReader(path)
                except Exception:
                    self._reader = None

    @classmethod
    def from_env(cls) -> "CountryResolver":
        return cls((os.getenv("ANYLIST_GEOIP_MMDB_PATH") or "").strip() or None)

    def close(self) -> None:
        if self._reader is not None:
            self._reader.close()
            self._reader = None

    def resolve_location_scope(self, scope: dict[str, Any]) -> GeoLocation:
        """Resolve coarse location (country + optional metro/region & 0.1° coords)."""
        raw_ip = extract_client_ip(scope)
        if raw_ip:
            loc = self.resolve_location_ip(raw_ip)
            if loc.country not in ("unknown", "local"):
                return loc
            if loc.country == "local":
                # Check if CF-IPCountry is present when behind local reverse proxy
                cf = self._cf_country(scope)
                if cf:
                    return GeoLocation(country=cf, location=cf)
                return loc

        cf = self._cf_country(scope)
        if cf:
            return GeoLocation(country=cf, location=cf)
        return GeoLocation(country="unknown")

    def resolve_scope(self, scope: dict[str, Any]) -> str:
        """Return a 2-letter ISO country code, ``'local'``, or ``'unknown'``."""
        return self.resolve_location_scope(scope).country

    def _cf_country(self, scope: dict[str, Any]) -> str | None:
        for raw_key, raw_value in scope.get("headers") or ():
            if raw_key.lower() == b"cf-ipcountry":
                return normalize_country_code(raw_value.decode("latin1"))
        return None

    def resolve_location_ip(self, raw_ip: str) -> GeoLocation:
        try:
            ip = ipaddress.ip_address(raw_ip.strip())
        except ValueError:
            return GeoLocation(country="unknown")
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return GeoLocation(country="local")
        if self._reader is None:
            return GeoLocation(country="unknown")
        try:
            return self._reader.lookup_location(ip) or GeoLocation(country="unknown")
        except Exception:
            return GeoLocation(country="unknown")

    def resolve_ip(self, raw_ip: str) -> str:
        return self.resolve_location_ip(raw_ip).country
