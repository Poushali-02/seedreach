"""An HTTP client for addresses that come from outside (a lead's website, a link on it): public hosts only.

A website address can name, redirect to or resolve to a machine on your own network. The check is made where the
connection is opened, on the address actually connected to, so it covers every redirect and a DNS name that
changes its answer between two lookups.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.request import getproxies, proxy_bypass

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


class _BehindProxy(httpx.BaseTransport):
    """For a machine that reaches the web through a proxy. Requests the proxy isn't used for (NO_PROXY, or a scheme
    without one) are opened here and checked like any other. For the rest the proxy opens the connection, so the
    name must resolve to a public address here first; a name this machine can't look up is refused."""

    def __init__(self, proxies: dict[str, str]) -> None:
        self._direct = PublicTransport()
        self._proxied = {scheme: httpx.HTTPTransport(proxy=url if "://" in url else f"http://{url}")
                         for scheme, url in proxies.items()}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        proxied = self._proxied.get(request.url.scheme) or self._proxied.get("all")
        if proxied is None or proxy_bypass(request.url.host):
            return self._direct.handle_request(request)
        try:
            public_addresses(request.url.host, request.url.port or (443 if request.url.scheme == "https" else 80))
        except httpcore.ConnectError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        return proxied.handle_request(request)

    def close(self) -> None:
        for transport in (self._direct, *self._proxied.values()):
            transport.close()


def public_client(**kwargs: Any) -> httpx.Client:
    """An httpx.Client that refuses to connect to anything but public addresses, at every redirect.

    Behind a proxy, one case can't be checked from here: a name that resolves to a public address on this machine
    and to a private one on the proxy. Refusing that is the proxy's job.
    """
    found = getproxies()
    proxies = {scheme: found[scheme] for scheme in ("http", "https", "all") if found.get(scheme)}
    return httpx.Client(transport=_BehindProxy(proxies) if proxies else PublicTransport(), **kwargs)


def is_private_address(exc: BaseException) -> bool:
    """True when a failed request was refused because its host isn't public."""
    return isinstance(exc, PrivateAddress) or isinstance(exc.__cause__, PrivateAddress)
