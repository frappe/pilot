from __future__ import annotations

import ipaddress
import threading
import time


def client_key(ip: str) -> str:
    """One key per client: an IPv6 host holds a whole /64, so its addresses share a key."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 4 or address.ipv4_mapped:
        return str(getattr(address, "ipv4_mapped", None) or address)
    return str(ipaddress.ip_network((address, 64), strict=False))


class SlidingWindow:
    """In-memory sliding-window request counter, safe for a single-process server."""

    MAX_KEYS = 10_000

    def __init__(self, max_hits: int, window: int) -> None:
        self._max = max_hits
        self._window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """Whether the key is within its limit; count the hit."""
        now = time.monotonic()
        with self._lock:
            if len(self._hits) >= self.MAX_KEYS:
                self._hits = {k: hits for k, hits in self._hits.items() if now - hits[-1] < self._window}
            recent = [t for t in self._hits.get(key, []) if now - t < self._window]
            if len(recent) >= self._max:
                self._hits[key] = recent
                return False
            recent.append(now)
            self._hits[key] = recent
            return True
