import socket

import pytest

from apex import netfix as N


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(N, "CACHE", tmp_path / "dns.json")
    monkeypatch.setattr(N, "LOG", tmp_path / "netfix.log")
    monkeypatch.setattr(N, "_mem", {})
    monkeypatch.setattr(N, "FILTER_OK", tmp_path / "NETFIX_FILTERED_OK")      # no owner flag unless a test writes one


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


# audit V01: the fallback must never be how APEX gets past a national filter on an exchange's trading/API names
EXCHANGES = ("api.binance.com", "fapi.binance.com", "stream.binance.com", "api.bybit.com", "stream.bybit.com", "www.okx.com", "ws.okx.com")


def test_filtered_exchanges_are_never_resolved_around_the_system_resolver():
    for host in EXCHANGES:
        assert not N.wanted(host) and N.filtered(host)
        with pytest.raises(socket.gaierror):
            N.resolve(host, 443, system=broken, doh_fn=lambda h: pytest.fail(f"DNS over HTTPS asked for {h}"))
    assert N.wanted("api.hyperliquid.xyz") and N.wanted("api.hyperliquid-testnet.xyz") and N.wanted("data.binance.vision")
    assert N.wanted("testnet.binance.vision") and not N.filtered("data.binance.vision") and not N.filtered("api.hyperliquid.xyz")


def test_a_filtered_exchange_is_not_served_from_a_remembered_address_either():
    N.CACHE.write_text('{"api.bybit.com": {"ips": ["1.2.3.4"], "at": 0}, "www.okx.com": {"ips": ["1.2.3.5"], "at": 0}}')
    for host in ("api.bybit.com", "www.okx.com"):
        with pytest.raises(socket.gaierror):
            N.resolve(host, 443, system=broken, doh_fn=lambda h: [])
    r = N.resolve("api.bybit.com", 443, system=ok("9.9.9.9"), doh_fn=lambda h: pytest.fail("not asked"))
    assert r[0][4] == ("9.9.9.9", 443) and N._load()["api.bybit.com"]["ips"] == ["1.2.3.4"]   # the PC's own answer is used, never stored


def test_hyperliquid_and_data_hosts_keep_the_fallback():
    for host in ("api.hyperliquid.xyz", "data.binance.vision"):
        assert N.resolve(host, 443, system=broken, doh_fn=lambda h: ["5.6.7.8"])[0][4] == ("5.6.7.8", 443)


def test_owner_flag_needs_a_counsel_reference_and_clears_only_the_domains_it_lists():
    flag = N.FILTER_OK
    flag.write_text("okx.com\nbybit.com\n")                                       # no counsel reference: clears nothing
    assert N.filter_ok_domains() == frozenset() and N.filtered("www.okx.com")
    flag.write_text("counsel:\nokx.com\n")                                         # an empty reference clears nothing
    assert N.filter_ok_domains() == frozenset()
    flag.write_text("# owner, 2026-12-04\ncounsel: letter ref ABC-1 (2026-12-01)\nokx.com\nexample.com\n")
    assert N.filter_ok_domains() == frozenset({"okx.com"})
    assert N.wanted("www.okx.com") and not N.filtered("www.okx.com")
    assert N.resolve("www.okx.com", 443, system=broken, doh_fn=lambda h: ["7.7.7.7"])[0][4] == ("7.7.7.7", 443)
    assert N.filtered("api.bybit.com") and N.filtered("api.binance.com") and not N.wanted("example.com")
    flag.unlink()                                                                  # removing the file takes effect at once
    assert N.filtered("www.okx.com") and not N.wanted("www.okx.com")


def test_no_environment_variable_can_clear_a_filtered_exchange(monkeypatch):
    import os
    for k in ("APEX_NETFIX_FILTERED_OK", "APEX_NETFIX", "NETFIX_FILTERED_OK", "APEX_NETFIX_ALLOW"):
        monkeypatch.setenv(k, "1")
    assert N.filtered("api.bybit.com") and not N.wanted("www.okx.com")
    src = open(N.__file__, encoding="utf-8").read()
    assert src.count("os.environ") == 1 and 'os.environ.get("APEX_NETFIX", "1") == "0"' in src     # the only env knob turns it OFF
    assert os.environ["APEX_NETFIX"] == "1"


def test_the_pc_check_never_asks_a_second_resolver_for_a_filtered_exchange():
    from apex import netfix_check as C
    asked = []
    rep = C.run(system=broken, doh_fn=lambda h: asked.append(h) or ["13.0.0.1"], tls_fn=lambda h, ip: pytest.fail("no TLS on failure"),
                log=N.LOG)
    assert asked == list(C.HL_HOSTS)
    assert all(r["verdict"] == "RESOLVER_FAIL" and r["points_to"] == "filter (name not found)" for r in rep["hyperliquid"])
    assert all(r["verdict"] == "NOT_RESOLVED" and not r["fallback_allowed"] for r in rep["filtered"])
    with pytest.raises(ValueError):
        C.check_hl("api.bybit.com", system=broken, doh_fn=lambda h: pytest.fail("never"))


def test_the_pc_check_tells_a_flaky_resolver_from_a_filter():
    from apex import netfix_check as C
    seq = iter([broken, ok("13.0.0.1"), ok("13.0.0.1")])

    def flaky(*a):
        return next(seq)(*a)
    assert C.check_hl("api.hyperliquid.xyz", system=flaky, tls_fn=lambda h, ip: True)["verdict"] == "FLAKY"
    assert C.check_hl("api.hyperliquid.xyz", system=ok("13.0.0.1"), tls_fn=lambda h, ip: True)["verdict"] == "OK"
    assert C.check_hl("api.hyperliquid.xyz", system=ok("202.3.218.137"), tls_fn=lambda h, ip: True)["verdict"] == "BLOCK_PAGE"
    assert C.check_hl("api.hyperliquid.xyz", system=ok("13.0.0.9"), tls_fn=lambda h, ip: False)["verdict"] == "MISMATCH"

    def timeout(*a, **k):
        raise socket.gaierror(11002, "temporary failure")
    r = C.check_hl("api.hyperliquid.xyz", system=timeout, doh_fn=lambda h: ["13.0.0.1"])
    assert r["verdict"] == "RESOLVER_FAIL" and r["points_to"] == "outage (timeouts)"
    assert C.check_hl("api.hyperliquid.xyz", system=timeout, doh_fn=lambda h: [])["verdict"] == "NO_NETWORK"
    assert C.check_filtered("www.okx.com", system=ok("202.3.218.137"))["verdict"] == "BLOCK_PAGE"
    N.LOG.write_text("x api.hyperliquid.xyz: system lookup failed\ny api.bybit.com: x\n")
    assert C.log_counts(N.LOG) == {"hyperliquid": 1, "binance.com": 0, "bybit": 1, "okx": 0}
    assert any("Filtered exchange domains" in ln for ln in C.render(C.run(system=ok("13.0.0.1"), tls_fn=lambda h, ip: True, log=N.LOG)))
