"""Client of the current HTTP request (IP prefix, User-Agent), for session metadata.

`SecurityMiddleware` sets `client_var` for every request; code running in the request (also in
FastAPI's thread pool, which copies the context) reads it with `current_client()`.

Privacy: only a truncated network prefix of the IP address is kept (/24 for IPv4, /48 for
IPv6), enough to tell "same office / different country" apart without storing a personal
address. The address is the one the ASGI server reports: behind a reverse proxy, run uvicorn
with `--proxy-headers --forwarded-allow-ips <proxy>` so it is the client's, not the proxy's.
"""

from __future__ import annotations

import ipaddress
from contextvars import ContextVar
from dataclasses import dataclass

USER_AGENT_MAX_LENGTH = 256
IPV4_PREFIX = 24
IPV6_PREFIX = 48


@dataclass(frozen=True)
class ClientInfo:
    ip_prefix: str | None = None
    user_agent: str | None = None


client_var: ContextVar[ClientInfo] = ContextVar("request_client", default=ClientInfo())


def ip_prefix(address: str | None) -> str | None:
    """`203.0.113.7` -> `203.0.113.0/24`, `2001:db8:1:2::1` -> `2001:db8:1::/48`; None if invalid."""
    if not address:
        return None
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    prefix = IPV4_PREFIX if ip.version == 4 else IPV6_PREFIX
    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))


def clean_user_agent(value: str | None) -> str | None:
    """Printable, single-line, at most USER_AGENT_MAX_LENGTH characters."""
    if not value:
        return None
    printable = "".join(ch for ch in value if ch.isprintable()).strip()
    return printable[:USER_AGENT_MAX_LENGTH] or None


def client_info(address: str | None, user_agent: str | None) -> ClientInfo:
    return ClientInfo(ip_prefix=ip_prefix(address), user_agent=clean_user_agent(user_agent))


def current_client() -> ClientInfo:
    return client_var.get()
