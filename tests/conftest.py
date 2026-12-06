"""Shared test isolation."""
import sys

import pytest


def pytest_configure(config):
    config.addinivalue_line("markers", "real_arm_defaults: run with mainnet's shipped arm_signed default (on)")


@pytest.fixture(autouse=True)
def legacy_mainnet_arm_defaults(request, monkeypatch):
    """R-001 (audit 2026-12-05) ships arm_signed ON and ARM_SIGNED_ALWAYS: only an ARMED that arm() signed counts, whatever config.json
    says. Older tests write state/mainnet/ARMED by hand to stand for an armed loop, and test other behaviour, so they keep the earlier
    rule (the config switch, off by default). A test of the shipped rule is marked real_arm_defaults. Patched only when apex.live.mainnet
    is already imported (review of #640): a test that never uses it is not made to import it."""
    M = sys.modules.get("apex.live.mainnet")
    if M is None or request.node.get_closest_marker("real_arm_defaults"):
        return
    monkeypatch.setitem(M.DEFAULTS, "arm_signed", False)
    monkeypatch.setattr(M, "ARM_SIGNED_ALWAYS", False)


@pytest.fixture(autouse=True)
def no_owner_gear(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/gear.txt must not reach a test: each one starts with no gear file unless it writes its own."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "GEAR_FILE", tmp_path_factory.mktemp("gear") / "gear.txt")


@pytest.fixture(autouse=True)
def no_owner_exch_stops(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/EXCH_STOPS must not reach a test: each one starts with the rehearsal of the exchange-side stops off
    (no trigger order passes the testnet signer, no stop is synced) unless it creates the file itself."""
    from apex.live import testnet_check as tc
    monkeypatch.setattr(tc, "STOPS_SWITCH", tmp_path_factory.mktemp("exch_stops") / "EXCH_STOPS")


@pytest.fixture(autouse=True)
def no_owner_close_switches(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/SWEEP_SPLIT and RESTING_CLOSES must not reach a test (2026-11-20: with both on the PC, a test of a
    cycle with no stop switch saw the sweep and the resting closes act). Each test starts with both off unless it creates the file."""
    from apex.live import stack_testnet as tn
    d = tmp_path_factory.mktemp("close_switches")
    monkeypatch.setattr(tn, "SWEEP_SWITCH", d / "SWEEP_SPLIT")
    monkeypatch.setattr(tn, "RESTING_SWITCH", d / "RESTING_CLOSES")


@pytest.fixture(autouse=True)
def no_owner_alerts(monkeypatch, tmp_path_factory):
    """The owner's phone-alert topic (state/app/alerts.json) must not reach a test: once it was set up, a test of the alert path
    read it and sent a real "recorder stopped" push (2026-11-17). Each test starts with no alert config unless it writes its own."""
    from apex import alert_config
    monkeypatch.setattr(alert_config, "FILE", tmp_path_factory.mktemp("alerts") / "alerts.json")
    monkeypatch.delenv("APEX_ALERT_URL", raising=False)
    monkeypatch.delenv("APEX_HEARTBEAT_URL", raising=False)


@pytest.fixture(autouse=True)
def no_carried_backfill(monkeypatch):
    """The desk's carried-curve rebuild reads mainnet candles in a thread and writes state/app/carried_backfill.json: a test that builds
    the full stack must start neither (the review of 2026-11-18 found a test run calling mainnet and clobbering the owner's record).
    Tests of the rebuild call carried_backfill directly or replace _start_backfill themselves."""
    from apex.app import trading as T
    monkeypatch.setattr(T, "_start_backfill", lambda key, *a: None)


@pytest.fixture(autouse=True)
def no_mainnet_funding_fetch(monkeypatch):
    """The desk re-prices testnet funding at mainnet's rates, fetched from mainnet in a thread: no test may start that fetch."""
    from apex.app import trading as T
    monkeypatch.setattr(T, "_start_mf_refresh", lambda coins, start_ms: None)


@pytest.fixture(autouse=True)
def no_mainnet_minutes_fetch(monkeypatch):
    """The desk re-prices the testnet's trades at mainnet's 1-minute closes, fetched in a thread: no test may start that fetch, or read mainnet's mids."""
    from apex.app import trading as T
    monkeypatch.setattr(T, "_start_m1_refresh", lambda coins, start_ms: None)
    monkeypatch.setattr(T, "mainnet_minutes", lambda coin: [])
    monkeypatch.setattr(T, "_trade_mids", lambda coins: {})


@pytest.fixture(autouse=True)
def no_owner_exit_escalation(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/EXIT_ESCALATE must not reach a test: stuck whole closes are only recorded unless a test creates it."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "EXIT_SWITCH", tmp_path_factory.mktemp("exit_escalate") / "EXIT_ESCALATE")


@pytest.fixture(autouse=True)
def no_owner_funding_shadow(monkeypatch, tmp_path_factory):
    """The owner's state/testnet/FUNDING_SHADOW must not reach a test: no testnet funding is read unless a test creates it."""
    from apex.live import stack_testnet as tn
    monkeypatch.setattr(tn, "FUNDING_SWITCH", tmp_path_factory.mktemp("funding_shadow") / "FUNDING_SHADOW")


@pytest.fixture(autouse=True)
def no_owner_targets_at_close(monkeypatch, tmp_path_factory):
    """The owner's state/fund/TARGETS_AT_CLOSE must not reach a test: the targets' 20-hour clocks hold unless a test creates the file."""
    from apex.fund import close_timing as ct
    monkeypatch.setattr(ct, "SWITCH", tmp_path_factory.mktemp("targets_at_close") / "TARGETS_AT_CLOSE")


@pytest.fixture(autouse=True)
def no_owner_rate_budget(monkeypatch, tmp_path_factory):
    """The shared Hyperliquid request budget (apex.ratelimit, state/ratelimit) must not reach a test: each one starts with a full bucket of
    its own, so a test never waits on the owner's loops and never spends their budget."""
    from apex import ratelimit
    monkeypatch.setattr(ratelimit, "DIR", tmp_path_factory.mktemp("ratelimit"))
    monkeypatch.delenv("APEX_RATELIMIT", raising=False)


@pytest.fixture(autouse=True)
def no_owner_beats_or_clock(monkeypatch, tmp_path_factory):
    """The loops' beat files (state/app/beat_<source>.json, alert_config.beat) and the clock reading http_keepalive keeps from the last
    Hyperliquid answer must not leak between tests or reach the owner's state/ (lane E1)."""
    from apex import alert_config, http_keepalive
    monkeypatch.setattr(alert_config, "BEATS", tmp_path_factory.mktemp("beats"))
    monkeypatch.setattr(http_keepalive, "_clock", None)


# ------------------------------------------------------------------------------------------------ no test writes the owner's state/
# tests/test_hl_tick.py wrote the live state/fund/health.json for months (lane E1 audit, 2026-11-18). This guard records every open
# for writing, rename and removal under the repository's own state/ while a test runs, and fails that test. A test that must write
# there (none should) adds the path to STATE_WRITE_ALLOW: monkeypatch.setattr(conftest, "STATE_WRITE_ALLOW", (str(path),)).
import os as _os
import sys as _sys
from pathlib import Path as _Path

def _norm(p: str) -> str:
    """One spelling of a path for comparing: real (links resolved), and on Windows case-folded with one kind of separator."""
    return _os.path.normcase(_os.path.realpath(p))


REAL_STATE = _norm(str(_Path(__file__).resolve().parents[1] / "state"))
STATE_WRITE_ALLOW: tuple = ()
_GUARD = {"on": False, "hits": []}
# No test may reach the network (lane G found tests/test_fast_watch.py calling api.hyperliquid.xyz through a default requests.post): a
# connection to anything but this machine is refused with OSError and fails the test. Unix sockets and loopback stay open.
_NET = {"on": False, "hits": []}
_LOCAL = {"localhost", "::1", "0.0.0.0", ""}
_WRITE_FLAGS = _os.O_WRONLY | _os.O_RDWR | _os.O_CREAT | _os.O_APPEND | _os.O_TRUNC


def _under_real_state(p) -> bool:
    if isinstance(p, int) or p is None:
        return False
    try:
        s = _os.fsdecode(p)
    except TypeError:
        return False
    if "state" not in s.lower():
        return False
    a = _norm(s)
    if not (a == REAL_STATE or a.startswith(REAL_STATE + _os.sep)):
        return False
    return not any(a == x or a.startswith(x.rstrip(_os.sep) + _os.sep) for x in (_norm(str(y)) for y in _sys.modules[__name__].STATE_WRITE_ALLOW))


_readlink = _os.readlink                             # held here: a test may monkeypatch os.readlink (tests/sim/test_dst.py does)


def _at_dir_fd(p, fd):
    """A name relative to a directory descriptor (shutil.rmtree removes os.rmdir("state") inside the folder it holds open) is read
    against that folder, not the working directory: else a temp folder's own state/ counts as the repository's. Unresolvable: unchanged."""
    if not isinstance(fd, int) or fd < 0:
        return p
    try:
        s = _os.fsdecode(p)
        if _os.path.isabs(s):
            return p
        try:
            base = _readlink(f"/proc/self/fd/{fd}")
        except OSError:
            import fcntl
            base = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()      # macOS has no /proc
        return _os.path.join(base, s)
    except Exception:
        return p


def _audit(event, args):
    if not _GUARD["on"]:
        return
    blocked = None
    try:
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (mode is None and isinstance(flags, int) and flags & _WRITE_FLAGS)
            if writes and _under_real_state(path):
                _GUARD["hits"].append(f"open {path!s} ({mode or flags})")
        elif event in ("socket.connect", "socket.getaddrinfo") and _NET["on"]:
            if event == "socket.getaddrinfo":
                host = tuple(args)[0] if args else None
                host = host.decode() if isinstance(host, bytes) else host
            else:
                addr = tuple(args)[1] if len(tuple(args)) > 1 else None
                host = addr[0] if isinstance(addr, tuple) and addr else addr
            if isinstance(host, str) and host not in _LOCAL and not host.startswith("127."):
                _NET["hits"].append(str(host))
                blocked = host                       # raised below, outside this try: inside it the except swallowed it and nothing was blocked
        elif event in ("os.rename", "os.remove", "os.rmdir", "shutil.rmtree", "shutil.move"):
            a = tuple(args) + (None, None, None, None)
            two = event in ("os.rename", "shutil.move")                          # (src, dst[, src_dir_fd, dst_dir_fd]) or (path, dir_fd)
            for p, fd in ([(a[0], a[2]), (a[1], a[3])] if two else [(a[0], a[1])]):
                if p is None or isinstance(p, int):
                    continue
                p = _at_dir_fd(p, fd)
                if _under_real_state(p):
                    _GUARD["hits"].append(f"{event} {p!s}")
    except Exception:
        pass
    if blocked is not None:
        raise OSError(f"network blocked in tests (tests/conftest.py): {blocked}")


_sys.addaudithook(_audit)


@pytest.fixture(autouse=True)
def no_writes_to_owner_state(request, monkeypatch):
    for k in [k for k in _os.environ if k.lower() in ("http_proxy", "https_proxy", "all_proxy")]:
        monkeypatch.delenv(k)                        # a proxy on this machine would carry a request out past the loopback check
    _GUARD["hits"], _NET["hits"] = [], []
    _GUARD["on"] = _NET["on"] = True
    yield
    _GUARD["on"] = _NET["on"] = False
    net, _NET["hits"] = list(dict.fromkeys(_NET["hits"])), []
    if net:
        pytest.fail(f"this test tried to reach the network: {', '.join(net[:5])}. Stub the request (requests.post, http_keepalive, the venue's post)",
                    pytrace=False)
    hits, _GUARD["hits"] = list(dict.fromkeys(_GUARD["hits"])), []
    if hits:
        pytest.fail(f"this test wrote under the repository's real state/ folder ({REAL_STATE}): {'; '.join(hits[:5])}. "
                    "Point the module's paths at tmp_path, or add the path to tests.conftest.STATE_WRITE_ALLOW", pytrace=False)


@pytest.fixture(autouse=True)
def no_owner_empty_sleeves(monkeypatch, tmp_path_factory):
    """dynamic.empty_sleeves (lane D) records sleeves with a share but no legs in state/fund/dynamic: never the owner's file in a test."""
    from apex.live import dynamic
    monkeypatch.setattr(dynamic, "EMPTY_PATH", tmp_path_factory.mktemp("dyn") / "empty_sleeves.json")


@pytest.fixture(autouse=True)
def no_owner_alerts(monkeypatch, tmp_path_factory):
    """2026-11-19: running the suite on the PC put real "could not be read" popups on the owner's screen and lines in logs/hl_alerts.log.
    No test reaches the owner's screen or alert log."""
    monkeypatch.setenv("APEX_NO_SCREEN", "1")
    from apex import hl_status
    monkeypatch.setattr(hl_status, "ALERT_LOG", tmp_path_factory.mktemp("alerts") / "hl_alerts.log")
    from apex import alert_config                                    # and never the owner's alert settings (his ntfy topic): a test saving
    monkeypatch.setattr(alert_config, "FILE", tmp_path_factory.mktemp("alertcfg") / "alerts.json")   # them wrote state/app/alerts.json


@pytest.fixture(autouse=True)
def _hl_core_net_window_reset():
    """hl_core_exec remembers a dead network for NET_DOWN_S within one process; tests must not inherit it from each other."""
    try:
        from apex.live import hl_core_exec as _hx
    except Exception:
        yield
        return
    from apex.live import mainnet as _mn                             # the same window for mainnet.info (audit E02)
    _hx._net_down_until = _mn._net_down_until = 0.0
    yield
    _hx._net_down_until = _mn._net_down_until = 0.0


@pytest.fixture(autouse=True)
def _restore_decimal_context():
    """The thread's decimal context is process-wide state: ccxt's decimal_to_precision leaves it at ROUND_HALF_UP with an Underflow
    trap, so a test that ran ccxt changed how every later test in the same worker rounds (nightly triage, #681). Each test gets back
    the context it started with, whatever it or a library it called did to it."""
    import decimal
    saved = decimal.getcontext().copy()
    try:
        yield
    finally:
        decimal.setcontext(saved)
