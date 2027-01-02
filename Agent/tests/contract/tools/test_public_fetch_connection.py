"""SSRF checks bind to the connected public address, even behind fake-IP DNS."""
import asyncio
import httpx
import pytest

from Agent.infrastructure.web import http as boundary
from Agent.infrastructure.web import fetch as fetch_module


def resolution(addresses):
    return [(2, 1, 6, "", (address, 443)) for address in addresses]


def test_synthetic_dns_uses_independent_public_resolution_and_never_allows_fake_ip(monkeypatch):
    called = []
    monkeypatch.setattr(boundary.socket, "getaddrinfo", lambda *args, **kwargs: resolution(["198.18.0.116"]))

    async def public_dns(host):
        called.append(host)
        return ("93.184.216.34",)

    monkeypatch.setattr(boundary, "_resolve_public_doh", public_dns)
    assert asyncio.run(boundary._assert_public_resolution("example.org")) == ("93.184.216.34",)
    assert called == ["example.org"]


@pytest.mark.parametrize("addresses", [["127.0.0.1"], ["10.0.0.1"], ["169.254.169.254"], ["93.184.216.34", "192.168.1.1"]])
def test_private_or_mixed_resolution_is_rejected_without_falling_back(monkeypatch, addresses):
    monkeypatch.setattr(boundary.socket, "getaddrinfo", lambda *args, **kwargs: resolution(addresses))

    async def forbidden(_host):
        raise AssertionError("private DNS must not be retried through another resolver")

    monkeypatch.setattr(boundary, "_resolve_public_doh", forbidden)
    with pytest.raises(ValueError):
        asyncio.run(boundary._assert_public_resolution("example.org"))


def test_actual_connection_is_pinned_and_preserves_tls_and_host_identity(monkeypatch):
    queries, requests = [], []

    async def resolve(host):
        queries.append(host)
        return ("93.184.216.34",)

    monkeypatch.setattr(fetch_module, "_assert_public_resolution", resolve)

    def handle(request):
        requests.append(request)
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "example.org"
        assert request.extensions["sni_hostname"] == "example.org"
        return httpx.Response(200, text="<main>公开正文</main>", headers={"content-type": "text/html"})

    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)

    result = asyncio.run(fetch_module.PublicPageFetcher(client_factory=factory).fetch("https://example.org/article"))
    assert queries == ["example.org"] and len(requests) == 1
    assert result["url"] == "https://example.org/article" and "公开正文" in result["text"]


def test_redirect_to_another_host_on_same_ip_gets_a_new_tls_client(monkeypatch):
    clients, hosts = [], []

    async def resolve(host):
        return ("93.184.216.34",)

    monkeypatch.setattr(fetch_module, "_assert_public_resolution", resolve)

    def handle(request):
        hosts.append(request.headers["host"])
        if len(hosts) == 1:
            return httpx.Response(302, headers={"location": "https://another.example.org/final"})
        return httpx.Response(200, text="<main>正文</main>", headers={"content-type": "text/html"})

    def factory(**kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client

    result = asyncio.run(fetch_module.PublicPageFetcher(client_factory=factory).fetch("https://example.org/start"))
    assert hosts == ["example.org", "another.example.org"] and len(clients) == 2
    assert all(client.is_closed for client in clients)
    assert result["url"] == "https://another.example.org/final"


@pytest.mark.parametrize("address", ["198.18.0.12", "127.0.0.1", "::ffff:127.0.0.1", "64:ff9b::7f00:1"])
def test_pinning_boundary_refuses_non_public_or_embedded_private_addresses(address):
    async def scenario():
        def handle(_request):
            raise AssertionError("must reject before network")
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with pytest.raises(ValueError):
                await boundary._get_limited(client, "https://example.org/", connect_ip=address)
    asyncio.run(scenario())
