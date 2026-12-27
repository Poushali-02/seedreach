"""Websites are only read from public addresses. A local server stands in for a site: no network is used."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from seedreach import net
from seedreach.config import Settings
from seedreach.intelligence.crawlers import Budget, Firecrawl
from seedreach.intelligence.scraper import NotPublic, Scraper

NAMES = {"acme.test": ["127.0.0.1"], "inside.test": ["10.0.0.5"], "mixed.test": ["10.0.0.5", "127.0.0.1"]}


@pytest.fixture
def site(monkeypatch):
    """acme.test is a "public" site on this machine; /away redirects to inside.test, a private address."""
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(f"{self.headers['Host'].split(':')[0]}{self.path}")
            if self.path == "/away":
                self.send_response(302)
                self.send_header("Location", f"http://inside.test:{self.server.server_port}/secret")
                self.end_headers()
                return
            body = b"<html><body><p>" + b"Acme builds release tooling. " * 20 + b"</p></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(net, "getproxies", dict)
    monkeypatch.setattr(net, "_resolve", lambda host, port: NAMES.get(host, [host]))
    monkeypatch.setattr(net, "is_public", lambda address: address == "127.0.0.1")
    yield f"http://{{}}:{server.server_port}", seen
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("address, public", [
    ("93.184.216.34", True), ("2606:4700::1111", True), ("::ffff:93.184.216.34", True),
    ("127.0.0.1", False), ("10.0.0.5", False), ("172.16.0.1", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False),
    ("::1", False), ("fd00::1", False), ("fe80::1", False), ("::ffff:10.0.0.5", False),
    ("64:ff9b::a00:5", False), ("2002:a00:5::1", False), ("not an address", False),
])
def test_is_public(address, public):
    assert net.is_public(address) is public


def test_reads_a_public_site_and_refuses_a_private_one(site):
    url, seen = site
    scraper = Scraper(Settings())
    assert "release tooling" in scraper.fetch(url.format("acme.test")).text
    assert "release tooling" in scraper.fetch(url.format("mixed.test")).text  # only its public address is used
    seen.clear()
    with pytest.raises(NotPublic, match="inside.test is not a public website address"):
        scraper.fetch(url.format("inside.test"))
    assert seen == []


def test_a_redirect_to_a_private_address_is_not_followed(site):
    url, seen = site
    with pytest.raises(NotPublic):
        Scraper(Settings()).fetch(url.format("acme.test") + "/away")
    assert seen == ["acme.test/away"]  # asked once, and nothing at inside.test


def test_a_private_address_is_not_passed_to_firecrawl(site):
    url, _ = site
    calls: list[httpx.Request] = []
    crawler = Firecrawl("key", Budget(5), client=httpx.Client(
        transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(500))))
    with pytest.raises(NotPublic):
        Scraper(Settings(), firecrawl=crawler).fetch(url.format("inside.test"))
    assert calls == []


@pytest.fixture
def proxy(site, monkeypatch):
    """The same local server as this machine's web proxy; direct.test is listed in NO_PROXY."""
    url, seen = site
    monkeypatch.setattr(net, "getproxies", lambda: {"http": url.format("127.0.0.1"), "no": "direct.test"})
    monkeypatch.setattr(net, "proxy_bypass", lambda host: host == "direct.test")
    return url, seen


def test_behind_a_proxy_only_public_names_are_sent_to_it(proxy, monkeypatch):
    _, seen = proxy
    client = net.public_client()
    assert client.get("http://acme.test/").status_code == 200
    assert seen == ["acme.testhttp://acme.test/"]  # the full address: it went through the proxy
    seen.clear()
    with pytest.raises(httpx.ConnectError) as out:
        client.get("http://inside.test/")
    assert net.is_private_address(out.value)

    def unknown(host, port):
        raise OSError("name not known")
    monkeypatch.setattr(net, "_resolve", unknown)
    with pytest.raises(httpx.ConnectError):  # perhaps a name only the proxy knows, on its own network
        client.get("http://intranet.test/")
    assert seen == []


def test_a_request_that_skips_the_proxy_is_checked_where_it_connects(proxy, monkeypatch):
    url, seen = proxy
    answers = iter([["127.0.0.1"], ["10.0.0.5"]])
    monkeypatch.setattr(net, "_resolve", lambda host, port: next(answers))
    client = net.public_client(headers={"Connection": "close"})
    assert client.get(url.format("direct.test") + "/").status_code == 200
    assert seen == ["direct.test/"]
    with pytest.raises(httpx.ConnectError) as out:  # the same name, now a private address
        client.get(url.format("direct.test") + "/")
    assert net.is_private_address(out.value) and len(seen) == 1
    with pytest.raises(httpx.ConnectError) as out:  # https has no proxy here
        monkeypatch.setattr(net, "_resolve", lambda host, port: ["10.0.0.5"])
        client.get("https://inside.test/")
    assert net.is_private_address(out.value)


def test_an_unknown_host_is_an_ordinary_connection_error(monkeypatch):
    def fail(host, port):
        raise OSError("name not known")
    monkeypatch.setattr(net, "getproxies", dict)
    monkeypatch.setattr(net, "_resolve", fail)
    with pytest.raises(httpx.ConnectError) as out:
        net.public_client().get("https://nowhere.test/")
    assert not net.is_private_address(out.value)
