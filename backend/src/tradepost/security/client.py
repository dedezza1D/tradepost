import ipaddress

from fastapi import Request

from tradepost.config import get_settings


def client_ip(request: Request) -> str:
    """Client address. A forwarded header is trusted only when configured: in production the
    proxy that sets it is the only way in (see ``ProxyGuardMiddleware``)."""
    header = get_settings().client_ip_header
    if header:
        value = request.headers.get(header)
        if value:
            return value.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def network_key(address: str) -> str:
    """The part of an address that identifies one client for rate limiting.

    An IPv4 address is one client. An IPv6 client usually controls a whole /64 (the smallest
    prefix routed to a home or a server), so its addresses share one key; otherwise each request
    could come from a fresh address. Anything that does not parse shares a single key, so
    malformed values cannot create keys of their own."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return "invalid"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return f"{ipaddress.IPv6Address(int(ip) >> 64 << 64)}/64"
    return str(ip)


def client_network(request: Request) -> str:
    """Rate-limit key for the client's address (see ``network_key``)."""
    return network_key(client_ip(request))
