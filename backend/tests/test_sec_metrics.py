"""
/metrics is for a scraper on this machine or a named network, never for a caller that came through the proxy.

The app trusts X-Real-IP from TRUSTED_PROXIES for rate limits and the sign-in guard, so a check of that address would be
fooled: behind Nginx the socket peer is the proxy and every visitor arrives from it. These requests are made at the ASGI level
so each test chooses the socket peer and the headers exactly.
"""

import asyncio
import ipaddress
import json
import logging

import pytest

from app.config import settings
from app.main import app, metrics_caller_allowed


def _get(path="/metrics", peer="127.0.0.1", headers=(), root_path=""):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": root_path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": (peer, 40000) if peer is not None else None, "server": ("testserver", 8000),
    }
    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=30))
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], body


@pytest.fixture
def networks(monkeypatch):
    def use(value):
        monkeypatch.setattr(settings, "metrics_allowed_networks", value)
    use("")
    return use


@pytest.mark.parametrize("peer", ["127.0.0.1", "127.0.0.53", "::1", "::ffff:127.0.0.1"])
def test_loopback_reads_the_metrics(networks, peer):
    status, body = _get(peer=peer)
    assert status == 200
    assert b"http_request" in body or b"python_info" in body


@pytest.mark.parametrize("peer", ["203.0.113.7", "172.29.0.1", "10.0.0.5", "192.168.1.20", "2001:db8::1", "testclient", "", None])
def test_any_other_peer_gets_a_404_in_the_standard_shape(networks, peer):
    status, body = _get(peer=peer)
    assert status == 404
    data = json.loads(body)
    assert data["code"] == "not_found" and "request_id" in data
    assert b"python_info" not in body


@pytest.mark.parametrize("header", ["X-Real-IP", "X-Forwarded-For", "Forwarded", "X-Forwarded-Proto", "X-Forwarded-Host", "Via"])
def test_a_request_that_came_through_the_proxy_is_refused_even_from_a_trusted_loopback_peer(networks, monkeypatch, header):
    # the peer is the proxy, which is loopback here and trusted to name the visitor. The visitor named is loopback too, as an
    # attacker would claim. It is still refused: the request came through the proxy
    monkeypatch.setattr(settings, "trusted_proxies", "127.0.0.1/32")
    value = {"Forwarded": "for=127.0.0.1", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "api.example.com", "Via": "1.1 proxy"}.get(header, "127.0.0.1")
    status, _ = _get(peer="127.0.0.1", headers=[(header, value)])
    assert status == 404


def test_the_production_proxy_address_is_refused_with_or_without_x_real_ip(networks, monkeypatch):
    # Nginx on the host reaches the API from the edge network's gateway, which TRUSTED_PROXIES names in production
    monkeypatch.setattr(settings, "trusted_proxies", "172.29.0.1/32")
    assert _get(peer="172.29.0.1", headers=[("X-Real-IP", "127.0.0.1")])[0] == 404
    assert _get(peer="172.29.0.1")[0] == 404


def test_a_named_network_reads_the_metrics_and_its_neighbours_do_not(networks):
    networks("172.30.5.0/24")
    assert _get(peer="172.30.5.10")[0] == 200
    assert _get(peer="172.30.6.10")[0] == 404
    # a named network does not open the route to a proxied request either
    assert _get(peer="172.30.5.10", headers=[("X-Forwarded-For", "203.0.113.7")])[0] == 404


def test_an_ipv4_mapped_peer_in_a_named_network_reads_the_metrics(networks):
    # a dual-stack socket reports an IPv4 caller in its mapped form. Outside loopback only the conversion lets it match
    networks("172.30.0.0/24")
    assert _get(peer="::ffff:172.30.0.5")[0] == 200
    assert _get(peer="::ffff:172.30.1.5")[0] == 404


def test_a_newline_after_the_name_does_not_step_round_the_check(networks):
    # uvicorn decodes /metrics%0A to this path. Starlette before 1.11.1 matched it on the /metrics route
    assert _get(path="/metrics\n", peer="203.0.113.7")[0] == 404
    assert _get(path="/metrics\n", peer="172.29.0.1", headers=[("X-Real-IP", "203.0.113.7")])[0] == 404


def test_a_root_path_does_not_step_round_the_check(networks):
    # the router strips root_path before it matches, so the check must sit on the route and not on the full path
    status, body = _get(path="/x/metrics", peer="203.0.113.7", root_path="/x")
    assert status == 404 and b"python_info" not in body
    assert _get(path="/x/metrics", peer="127.0.0.1", root_path="/x")[0] == 200


def test_the_refusal_is_the_same_404_as_a_path_that_does_not_exist(networks):
    refused = json.loads(_get(peer="203.0.113.7")[1])
    missing = json.loads(_get(path="/no-such-route", peer="203.0.113.7")[1])
    assert {k: v for k, v in refused.items() if k != "request_id"} == {k: v for k, v in missing.items() if k != "request_id"}


@pytest.mark.parametrize("path", ["/\n", "/livez\r", "/api/v1/telemetry\n", "/x\x7f", "/x\nINFO app.request GET / -> 200"])
def test_a_path_with_a_control_character_is_refused_before_anything_reads_it(path):
    seen = []
    handler = logging.Handler()
    handler.emit = seen.append
    request_log = logging.getLogger("app.request")
    request_log.addHandler(handler)
    level = request_log.level
    request_log.setLevel(logging.INFO)
    try:
        status, body = _get(path=path, peer="203.0.113.7")
        # the guard is what stops it: an ordinary path in the same set-up is logged
        _get(path="/api/v1/no-such-route", peer="203.0.113.7")
    finally:
        request_log.removeHandler(handler)
        request_log.setLevel(level)
    assert status == 404 and json.loads(body)["code"] == "not_found"
    # only the ordinary path reached the request log, so the bad path cannot start a line of its own there
    assert [r.args[1] for r in seen] == ["/api/v1/no-such-route"]


def test_an_ipv6_network_matches_only_ipv6_peers(networks):
    networks("fd00::/64")
    assert _get(peer="fd00::5")[0] == 200
    assert _get(peer="10.0.0.1")[0] == 404


def test_other_routes_are_untouched_by_the_guard(networks):
    status, body = _get(path="/", peer="203.0.113.7")
    assert status == 200 and json.loads(body)["status"] == "ok"


def test_the_decision_reads_the_socket_peer_and_not_the_header():
    scope = {"client": ("203.0.113.7", 1), "headers": []}
    assert not metrics_caller_allowed(scope)
    scope = {"client": ("127.0.0.1", 1), "headers": [(b"x-real-ip", b"127.0.0.1")]}
    assert not metrics_caller_allowed(scope)
    assert metrics_caller_allowed({"client": ("127.0.0.1", 1), "headers": [(b"user-agent", b"Prometheus/2.52.0")]})
    assert ipaddress.ip_address("::ffff:127.0.0.1").ipv4_mapped is not None
