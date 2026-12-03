"""Limits where the server will send RomM requests.

Any signed-in client can set its RomM URL through the `x-romm-url` header on
/upload/finalize, and the server then calls that URL on its own (library pull,
save pushes, the auto-sync loop) with the user's RomM key. Unchecked, that let
a user make the server reach anything it can see: itself on 127.0.0.1, cloud
metadata at 169.254.169.254, or a redirect from a RomM-like server to either.

RomM normally runs on the same LAN as VaultSync, so private addresses stay
allowed. What is refused by default is the server's own host (loopback), link-
local (cloud metadata), unspecified, multicast and reserved addresses, and any
scheme other than http/https or a URL carrying credentials.

`ROMM_ALLOWED_HOSTS` (comma-separated host names or IPs) turns this into a
strict allowlist: when set, only those hosts are accepted, and they are
accepted whatever they resolve to (so a RomM on localhost can be allowed on
purpose). The host of the server-wide `ROMM_URL` is always allowed.

The check resolves the host when the request is made; httpx resolves it again
to connect, so a DNS answer that changes in between (DNS rebinding) is not
covered. The allowlist is the way to close that.
"""
import asyncio
import ipaddress
import os
import socket
from typing import Iterable, Optional, Set
from urllib.parse import urlsplit

import httpx

from ..config import ROMM_URL


class RommUrlRejected(httpx.ConnectError):
    """Raised for a RomM URL or request the server refuses to send.

    A ConnectError so every existing caller treats it as "RomM unreachable"
    (the pull endpoint answers 503) instead of crashing.
    """

    def __init__(self, message: str, request: Optional[httpx.Request] = None):
        if request is None:
            super().__init__(message)
        else:
            super().__init__(message, request=request)


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def allowed_hosts() -> Set[str]:
    """Hosts from ROMM_ALLOWED_HOSTS. Read on each call so tests and restarts
    pick up changes without reloading the module."""
    raw = os.environ.get("ROMM_ALLOWED_HOSTS", "")
    return {h.strip().lower().strip("[]") for h in raw.split(",") if h.strip()}


def _trusted_hosts() -> Set[str]:
    hosts = allowed_hosts()
    if ROMM_URL:
        hosts.add(_host_of(ROMM_URL))
    return hosts


def check_url_syntax(url: str) -> str:
    """Returns the URL's host if its form is acceptable, else raises RommUrlRejected."""
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https"):
        raise RommUrlRejected(f"RomM URL must be http or https, got {parts.scheme or 'none'!r}")
    if parts.username is not None or parts.password is not None:
        raise RommUrlRejected("RomM URL must not carry credentials")
    host = (parts.hostname or "").lower()
    if not host:
        raise RommUrlRejected("RomM URL has no host")
    return host


def _blocked_reason(ip: ipaddress._BaseAddress) -> Optional[str]:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return "loopback"
    if ip.is_link_local:
        return "link-local"
    if ip.is_unspecified:
        return "unspecified"
    if ip.is_multicast:
        return "multicast"
    if ip.is_reserved:
        return "reserved"
    return None


def check_addresses(host: str, addresses: Iterable[str]) -> None:
    """Raises RommUrlRejected unless the host is allowed to resolve to `addresses`."""
    trusted = _trusted_hosts()
    if host in trusted:
        return
    if allowed_hosts():
        raise RommUrlRejected(f"RomM host {host!r} is not in ROMM_ALLOWED_HOSTS")
    addresses = list(addresses)
    if not addresses:
        raise RommUrlRejected(f"RomM host {host!r} did not resolve")
    for addr in addresses:
        reason = _blocked_reason(ipaddress.ip_address(addr.split("%", 1)[0]))
        if reason:
            raise RommUrlRejected(f"RomM host {host!r} resolves to a {reason} address ({addr})")


def _port_of(url: str) -> int:
    parts = urlsplit(url)
    return parts.port or (443 if parts.scheme == "https" else 80)


def _addresses_from(infos) -> list:
    return [info[4][0] for info in infos]


def check_url(url: str) -> None:
    """Blocking check of a RomM URL: form, then what its host resolves to.
    Use from a worker thread (it does a DNS lookup)."""
    host = check_url_syntax(url)
    if host in _trusted_hosts():
        return
    try:
        infos = socket.getaddrinfo(host, _port_of(url), type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise RommUrlRejected(f"RomM host {host!r} did not resolve: {e}") from e
    check_addresses(host, _addresses_from(infos))


async def guard_request(request: httpx.Request) -> None:
    """httpx request hook: runs before every request, redirects included."""
    url = str(request.url)
    try:
        host = check_url_syntax(url)
        if host in _trusted_hosts():
            return
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, _port_of(url), type=socket.SOCK_STREAM)
        except socket.gaierror as e:
            raise RommUrlRejected(f"RomM host {host!r} did not resolve: {e}") from e
        check_addresses(host, _addresses_from(infos))
    except RommUrlRejected as e:
        raise RommUrlRejected(str(e), request=request) from None
