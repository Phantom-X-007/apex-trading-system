import socket

import pytest

from apex import netfix as N


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(N, "CACHE", tmp_path / "dns.json")
    monkeypatch.setattr(N, "LOG", tmp_path / "netfix.log")
    monkeypatch.setattr(N, "_mem", {})


def ok(ip):
    return lambda host, port, *a: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]


def broken(*a, **k):
    raise socket.gaierror(11001, "getaddrinfo failed")


def test_only_the_venues_names_are_handled():
    assert N.wanted("api.hyperliquid.xyz") and N.wanted("api.hyperliquid-testnet.xyz") and N.wanted("data.binance.vision")
    assert not N.wanted("example.com") and not N.wanted("evilhyperliquid.xyz") and not N.wanted(None)


def test_the_system_answer_is_used_and_remembered():
    r = N.resolve("api.hyperliquid.xyz", 443, system=ok("1.2.3.4"), doh_fn=lambda h: pytest.fail("not asked"))
    assert r[0][4] == ("1.2.3.4", 443) and N._load()["api.hyperliquid.xyz"]["ips"] == ["1.2.3.4"]


def test_a_failed_lookup_falls_back_to_dns_over_https_then_to_the_last_address():
    r = N.resolve("api.hyperliquid.xyz", 443, system=broken, doh_fn=lambda h: ["5.6.7.8"])
    assert r[0][4] == ("5.6.7.8", 443) and r[0][0] == socket.AF_INET
    N._mem.clear()                                                   # a new process: the address comes from the file
    r = N.resolve("api.hyperliquid.xyz", 443, system=broken, doh_fn=lambda h: [])
    assert r[0][4] == ("5.6.7.8", 443)


def test_other_names_and_ipv6_only_requests_still_fail_as_before():
    with pytest.raises(socket.gaierror):
        N.resolve("example.com", 443, system=broken, doh_fn=lambda h: ["9.9.9.9"])
    with pytest.raises(socket.gaierror):
        N.resolve("api.hyperliquid.xyz", 443, family=socket.AF_INET6, system=broken, doh_fn=lambda h: ["9.9.9.9"])
    with pytest.raises(socket.gaierror):
        N.resolve("api.hyperliquid.xyz", 443, system=broken, doh_fn=lambda h: [])


def test_dns_over_https_reads_a_records_and_tries_the_next_server():
    calls = []

    def fake(ip, path):
        calls.append(ip)
        if ip == "1.1.1.1":
            raise OSError("blocked")
        return '{"Status":0,"Answer":[{"type":5,"data":"x.cdn."},{"type":1,"data":"13.0.0.1"},{"type":1,"data":"13.0.0.2"}]}'
    assert N.doh("api.hyperliquid.xyz", connect=fake) == ["13.0.0.1", "13.0.0.2"] and calls == ["1.1.1.1", "8.8.8.8"]


def test_it_is_not_installed_under_tests():
    assert N.install() is False and N._orig is None


def test_a_dns_failure_is_told_apart_from_a_down_host():
    from apex.netcause import dns_caused, net_caused
    try:
        try:
            raise socket.gaierror(11001, "getaddrinfo failed")
        except socket.gaierror as e:
            raise ConnectionError("HTTPSConnectionPool(host='api.hyperliquid.xyz'): Max retries exceeded") from e
    except ConnectionError as e:
        assert dns_caused(e) and net_caused(e)
    assert not dns_caused(TimeoutError("read timed out")) and net_caused(ConnectionError("reset"))
