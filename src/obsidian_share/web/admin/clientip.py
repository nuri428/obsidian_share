"""Client address behind (optional) reverse proxies."""

from __future__ import annotations

import ipaddress
from collections.abc import Sequence


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _is_trusted(address: str, trusted: Sequence[str]) -> bool:
    for entry in trusted:
        if address == entry:
            return True
        try:
            if ipaddress.ip_address(address) in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def client_ip(peer: str | None, forwarded_for: str | None, *, trusted: Sequence[str]) -> str:
    """The address login throttling and audit use.

    ``X-Forwarded-For`` is only believed when the TCP peer is a configured trusted proxy, and then
    the RIGHTMOST address that is not itself a trusted proxy is taken: that hop was appended by
    infrastructure we trust, whereas everything to its left was supplied by the client.
    """
    if peer is None:
        return "unknown"
    if not trusted or not _is_trusted(peer, trusted):
        return peer
    hops = [hop.strip() for hop in (forwarded_for or "").split(",") if hop.strip()]
    for hop in reversed(hops):
        if not _is_ip(hop):
            return peer  # a malformed header is not evidence of anything
        if not _is_trusted(hop, trusted):
            return str(ipaddress.ip_address(hop))
    return peer
