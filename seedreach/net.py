"""An HTTP client for addresses that come from outside (a lead's website, a link on it): public hosts only.

A website address can name, redirect to or resolve to a machine on your own network. The check is made where the
connection is opened, on the address actually connected to, so it covers every redirect and a DNS name that
changes its answer between two lookups.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.request import getproxies

import httpcore
import httpx

_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class PrivateAddress(httpcore.ConnectError):
    """The host is, or resolves only to, an address that isn't on the public internet."""


def is_public(address: str) -> bool:
    """False for loopback, private, link-local, shared, reserved and multicast addresses, also when one is
    wrapped in an IPv6 address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and ip in _NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(str(inner))
    return ip.is_global and not ip.is_multicast


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def public_addresses(host: str, port: int) -> list[str]:
    """The public addresses `host` resolves to. PrivateAddress when it has none, ConnectError when it has no
    address at all."""
    try:
        found = _resolve(host, port)
    except (OSError, UnicodeError) as exc:
        raise httpcore.ConnectError(str(exc)) from exc
    public = [address for address in found if is_public(address)]
    if not public:
        raise PrivateAddress(f"{host} is not a public website address")
    return public


class _PublicBackend(httpcore.SyncBackend):
    """Opens connections to public addresses only. TLS still checks the certificate against the host name."""

    def connect_tcp(self, host: str, port: int, timeout: Any = None, local_address: Any = None,
                    socket_options: Any = None) -> httpcore.NetworkStream:
        last: Exception = httpcore.ConnectError(f"{host} has no address")
        for address in public_addresses(host, port):
            try:
                return super().connect_tcp(address, port, timeout=timeout, local_address=local_address,
                                           socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
        raise last


class PublicTransport(httpx.HTTPTransport):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # httpx has no setting for this. If a new version moves it, stop here rather than fetch unchecked.
        pool = getattr(self, "_pool", None)
        if not hasattr(pool, "_network_backend"):
            raise RuntimeError("this httpx/httpcore version can't be limited to public addresses")
        pool._network_backend = _PublicBackend()


def _check_request(request: httpx.Request) -> None:
    try:
        public_addresses(request.url.host, request.url.port or 443)
    except PrivateAddress as exc:
        raise httpx.ConnectError(str(exc), request=request) from exc
    except httpcore.ConnectError:
        pass  # this machine can't look the name up: the proxy will


def public_client(**kwargs: Any) -> httpx.Client:
    """An httpx.Client that refuses to connect to anything but public addresses, at every redirect.

    Behind an HTTP proxy the proxy opens the connection, so each request is checked before it is sent instead.
    """
    if any(getproxies().get(kind) for kind in ("http", "https", "all")):
        return httpx.Client(event_hooks={"request": [_check_request]}, **kwargs)
    return httpx.Client(transport=PublicTransport(), **kwargs)


def is_private_address(exc: BaseException) -> bool:
    """True when a failed request was refused because its host isn't public."""
    return isinstance(exc, PrivateAddress) or isinstance(exc.__cause__, PrivateAddress)
