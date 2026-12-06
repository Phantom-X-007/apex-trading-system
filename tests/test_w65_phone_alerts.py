"""Wave 65 (audit R-063, R-065): real-money problems repeat on a timer and lead the morning summary; every ntfy publish carries the
access token. No network: every HTTP call is a fake. Only fake topics and tokens are used, never the owner's."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pandas as pd
import pytest
import requests

from apex import alert_config as AC, hl_status as H
from apex.app import daily

ROOT = Path(__file__).resolve().parents[1]
FAKE_TOKEN = "tk_fake_w65_token"
FAKE_AUTH = {"Authorization": f"Bearer {FAKE_TOKEN}"}

MONEY = ("mainnet is DISARMED with 2 position(s) open (BTC, ETH): nothing manages them and no limit closes them. Open "
         "app.hyperliquid.xyz and close them, or arm again")
OTHER = ["paper scoring is stale: 40 h old. Is the APEX fund task running?",
         "the market recorder has stopped: last write 75 min ago. Tape cannot be recovered afterwards",
         "hourly step hl_books failed at 2026-12-02 00:30 UTC (KeyError), 3 hours in a row: see logs/fund_tick.log"]


@pytest.fixture(autouse=True)
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("a real HTTP POST would have been made"))
    monkeypatch.setattr(requests, "delete", lambda *a, **k: pytest.fail("a real HTTP DELETE would have been made"))
    monkeypatch.setattr(H, "ALERT_LOG", tmp_path / "logs" / "hl_alerts.log")
    monkeypatch.setattr(H, "MAINNET", tmp_path / "no_mainnet")
    monkeypatch.setattr(AC, "FILE", tmp_path / "alerts.json")
    for v in ("APEX_ALERT_URL", "APEX_NTFY_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    return tmp_path


def _protected_topic():
    AC.save({"server": "https://ntfy.example.invalid", "topic": "fake-topic-w65", "token": FAKE_TOKEN})


class _Resp:
    def __init__(self, code):
        self.status_code = code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def _ntfy_server(seen):
    """A protected ntfy topic: 401 without the token, 200 with it. Records every request's headers."""
    def call(url, data=None, headers=None, timeout=None, **kw):
        seen.append(dict(headers or {}))
        return _Resp(200 if (headers or {}).get("Authorization") == FAKE_AUTH["Authorization"] else 401)
    return call


# ------------------------------------------------------------------------------------------------ R-065: the token on every publish
def test_popup_to_a_protected_topic_sends_the_token_and_is_delivered(monkeypatch):
    _protected_topic()
    seen = []
    monkeypatch.setattr(requests, "post", _ntfy_server(seen))
    out = H.popup("APEX test", screen=False)          # old code: no Authorization, 401, AlertFailed
    assert out == {"phone": "sent"}
    assert seen[0]["Authorization"] == FAKE_AUTH["Authorization"]
    assert seen[0]["Title"] == "APEX"


def test_popup_without_a_token_sends_no_authorization_header(monkeypatch):
    AC.save({"server": "https://ntfy.example.invalid", "topic": "fake-topic-w65"})
    seen = []
    monkeypatch.setattr(requests, "post", lambda url, **k: seen.append(k["headers"]) or _Resp(200))
    assert H.popup("x", screen=False) == {"phone": "sent"}
    assert "Authorization" not in seen[0]


def test_every_ntfy_publisher_reachable_from_lane_a_sends_the_same_authorization(monkeypatch):
    """popup (hl_status alerts, mainnet outbox notices, the morning summary) and the dead-man's publish and cancel calls
    (apex/live/quiet_alert.py, read-only here) all carry one and the same Authorization."""
    from apex.live import quiet_alert as Q
    _protected_topic()
    seen = []
    server = _ntfy_server(seen)
    monkeypatch.setattr(requests, "post", server)
    now = pd.Timestamp("2026-12-05T03:00:00")         # quiet_alert's clock is naive UTC

    H.popup("hl_status alert", screen=False)
    daily.send_if_due(now=now.tz_localize("UTC").timestamp(), build=lambda: ({"active": "live", "live": {"ok": False, "error": "x"}}, []))
    Q._deadman({}, now, False, lambda t: True, server, server)
    Q._tick_deadman({}, now, False, lambda t: True, server, server)
    Q._cancel_tick_deadman({"sent": (now - pd.Timedelta(minutes=5)).isoformat()}, now, lambda url, headers=None, timeout=None:
                           server(url, headers=headers))
    AC.save({**AC.load(), "deadman": False})          # switched off with one waiting: the cancel (a DELETE)
    Q._deadman({"sent": (now - pd.Timedelta(minutes=5)).isoformat()}, now, False, lambda t: True, server,
               lambda url, headers=None, timeout=None: server(url, headers=headers))
    assert len(seen) == 6
    assert {h.get("Authorization") for h in seen} == {FAKE_AUTH["Authorization"]}


# Every ntfy publisher must carry the token (the Phones page test button was fixed in a W65 lane-b follow-up).
KNOWN_LANE_B_GAPS: set[str] = set()


def test_the_phones_page_test_alert_sends_the_access_token(monkeypatch):
    from apex import alert_config as AC
    from apex.app import controls as C
    import requests
    seen = []
    monkeypatch.setattr(AC, "alert_url", lambda *a, **k: "https://ntfy.invalid/apex-test-topic")
    monkeypatch.setattr(AC, "load", lambda *a, **k: {"topic": "apex-test-topic"})
    monkeypatch.setattr(AC, "ntfy_headers", lambda *a, **k: dict(FAKE_AUTH))
    monkeypatch.setattr(requests, "post", lambda url, data=None, headers=None, timeout=None: seen.append(headers) or type("R", (), {"status_code": 200})())
    assert "test sent" in C.a_alerts({"value": "test"})["note"]
    assert seen and seen[0].get("Authorization") == FAKE_AUTH["Authorization"]


def test_no_new_ntfy_publisher_forgets_the_token():
    missing = set()
    for p in list((ROOT / "apex").rglob("*.py")) + list((ROOT / "scripts").rglob("*.py")):
        try:
            src = p.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if not re.search(r"\b(?:alert_url|deadman_url)\(", src) or not re.search(r"\.(?:post|delete)\(", src):
            continue
        if "ntfy_headers(" not in src and "_ntfy_auth(" not in src:
            missing.add(p.relative_to(ROOT).as_posix())
    assert missing <= KNOWN_LANE_B_GAPS, f"ntfy publishers without the access token: {sorted(missing - KNOWN_LANE_B_GAPS)}"


def test_a_refused_topic_raises_an_urgent_local_alarm_and_a_problem(monkeypatch, here):
    _protected_topic()
    monkeypatch.setattr(AC, "ntfy_headers", lambda path=None: {"Authorization": "Bearer badvalue_zz"})
    monkeypatch.setattr(requests, "post", _ntfy_server([]))
    with pytest.raises(H.AlertFailed):
        H.popup("APEX: something", screen=False)
    log = (here / "logs" / "hl_alerts.log").read_text(encoding="utf-8")
    assert "URGENT: phone alerts are REFUSED by ntfy (HTTP 401)" in log
    assert FAKE_TOKEN not in log and "badvalue_zz" not in log and "fake-topic-w65" not in log
    p = here / "alerts_state.json"
    p.write_text(json.dumps({H.ALERT_LAST: {"at": "2026-12-05T03:00:00+00:00", "delivered": False,
                                            "channels": "phone failed: HTTPError HTTP 401"}}), encoding="utf-8")
    lines, bad = H.delivery_lines(p)
    assert "NOT DELIVERED" in lines[0]
    assert bad and bad[0].startswith("URGENT: phone alerts are REFUSED by ntfy (HTTP 401)")
    p.write_text(json.dumps({H.ALERT_LAST: {"at": "x", "delivered": False, "channels": "phone failed: ConnectionError"}}), encoding="utf-8")
    assert H.delivery_lines(p)[1] == []               # ntfy down is not a refusal: a status line only, as before


# ------------------------------------------------------------------------------------------------ R-063: which problems are real money
def test_money_kinds_from_the_sources_own_words(tmp_path):
    now = pd.Timestamp("2026-12-05T03:00:00")
    mn = tmp_path / "mainnet"
    (mn / "book").mkdir(parents=True)
    (mn / "book" / "risk.json").write_text(json.dumps({"tripped": "daily loss 3%"}), encoding="utf-8")
    (mn / "ARMED.disarmed_20261204").write_text("x", encoding="utf-8")
    (mn / "readiness.json").write_text(json.dumps({"ran": now.isoformat(), "account": {"positions": {"BTC": 1, "ETH": -2}}}), encoding="utf-8")
    (mn / "liq_watch.json").write_text(json.dumps({"at": now.isoformat(), "near": ["BTC 4%"]}), encoding="utf-8")
    bad = H.mainnet_lines(now, mn)[1]
    assert len(bad) == 3 and all(H.is_money(b) for b in bad), bad
    for text in ["mainnet's state/mainnet/book/risk.json cannot be read, so it counts as TRIPPED",
                 "mainnet: the venue and the book disagree (size BTC). Report only, nothing was changed: read x",
                 "2 mainnet notice(s) have not reached the phone for over 15 min: a | b",
                 "mainnet API wallet expired on 2026-12-01: rotate on app.hyperliquid.xyz -> API before arming",
                 "ALARM: mainnet is ARMED but loop heartbeat is dead/stale (14.0 min old)",
                 "ALARM: FLATTEN incomplete at 2026-12-05T02:55:00+00:00; still open: BTC",
                 "carry_exec (production) ARMED but heartbeat stale/missing",
                 "Zero-cap fleet UNKNOWN fail-closed (3/14 unknown: a, b, c)",
                 "BTC short is in the top ADL-risk band (index 0.91: 1.20x price factor, x)"]:
        assert H.is_money(text), text
    for text in OTHER + ["mainnet API wallet expires in 10 days (2026-12-15): schedule rotation before expiry",
                         "stack_core runner's latest cycle had 2 failed orders", "disk is low: 17 GB free",
                         "telegram kill-switch poll failing: last_poll_ok=False with 3 consecutive failures",
                         "URGENT: phone alerts are REFUSED by ntfy (HTTP 401)"]:
        assert not H.is_money(text), text


# ------------------------------------------------------------------------------------------------ R-063: the morning summary
DESK = {"active": "mainnet", "mainnet": {"ok": True, "equity": 1000.0, "windows": {"1d": {}, "track": {}}, "track_since": "2026-11-01"}}


def test_a_fourth_real_money_problem_is_listed_first_and_in_full():
    long_money = MONEY + " " + "x" * 120                # longer than the 140-character cut
    t = daily.text(DESK, [], OTHER + [long_money])
    lines = t.splitlines()
    assert lines[1] == "REAL MONEY still open (1):"     # old code: "Still open (4): a | b | c | ..." and the money problem hidden
    assert lines[2] == "! " + long_money
    assert "Also still open (3): " + OTHER[0][:140] in t and " | ..." not in t
    assert lines.index("! " + long_money) < next(i for i, x in enumerate(lines) if x.startswith("Also still open"))


def test_non_money_problems_read_as_before():
    t = daily.text(DESK, [], ["a", "b", "c", "d"])
    assert "Still open (4): a | b | c | ..." in t and "REAL MONEY still open" not in t


def test_an_unreadable_account_still_lists_the_money_problems():
    t = daily.text({"active": "mainnet", "mainnet": {"ok": False, "error": "timeout"}}, [], [OTHER[0], MONEY])
    assert "the account could not be read" in t and ("! " + MONEY) in t and "Also still open (1)" in t


# ------------------------------------------------------------------------------------------------ R-063: the repeat timer
T0 = pd.Timestamp("2026-12-05T03:00:00Z")


def _run(monkeypatch, path, problems, at_min, sent, fail=False):
    monkeypatch.setattr(H, "check", lambda **kw: ([], list(problems)))

    def notify(text):
        if fail:
            raise H.AlertFailed("no alert channel delivered: phone failed: ConnectionError")
        sent.append((at_min, text))
        return {"phone": "sent"}
    H.alert(path, notify=notify, now=T0 + pd.Timedelta(minutes=at_min))


def test_a_lasting_money_problem_repeats_on_a_backing_off_timer_and_others_do_not(monkeypatch, here):
    path, sent = here / "hl_alerts.json", []
    probs = [OTHER[0], MONEY]
    for m in range(0, 24 * 60 + 1, 60):               # hourly ticks for a day
        _run(monkeypatch, path, probs, m, sent)
    # R-066 / DAY2-6: URGENT real-money alerts are sent first and NEVER batched with lower-priority notes (OTHER[0])
    initial = [t for m, t in sent if m == 0]
    assert len(initial) == 2
    assert initial[0] == "APEX REAL MONEY needs attention. " + MONEY and OTHER[0] not in initial[0]
    assert initial[1] == "APEX needs attention. " + OTHER[0] and MONEY not in initial[1]
    later = [(m, t) for m, t in sent if m > 0]
    reminders = [m for m, _ in later]
    assert reminders == [60, 180, 420, 780, 1140], reminders       # gaps 60, 120, 240, 360, 360 (old code: none at all)
    assert all(t.startswith("APEX REAL MONEY needs attention. still open: " + MONEY) and OTHER[0] not in t for _, t in later)
    assert json.loads(path.read_text(encoding="utf-8"))["repeat_min"] == {H._kind(MONEY): 360.0}


def test_one_reminder_per_interval_however_often_the_check_runs(monkeypatch, here):
    path, sent = here / "hl_alerts.json", []
    for m in (0, 10, 30, 54, 60, 60, 61, 90):
        _run(monkeypatch, path, [MONEY], m, sent)
    assert [m for m, _ in sent] == [0, 60]


def test_cleared_resets_the_ladder(monkeypatch, here):
    path, sent = here / "hl_alerts.json", []
    for m in (0, 60, 180):
        _run(monkeypatch, path, [MONEY], m, sent)
    _run(monkeypatch, path, [], 200, sent)
    assert sent[-1][1].startswith("APEX: Cleared: " + MONEY[:100])
    assert "repeat_min" in json.loads(path.read_text(encoding="utf-8")) and json.loads(path.read_text(encoding="utf-8"))["repeat_min"] == {}
    for m in (300, 330, 360):
        _run(monkeypatch, path, [MONEY], m, sent)
    assert [m for m, _ in sent] == [0, 60, 180, 200, 300, 360]   # back: told, then 60 min again (not 240)


def test_an_undelivered_reminder_is_retried_without_moving_the_ladder(monkeypatch, here):
    path, sent = here / "hl_alerts.json", []
    _run(monkeypatch, path, [MONEY], 0, sent)
    with pytest.raises(H.AlertFailed):
        _run(monkeypatch, path, [MONEY], 60, sent, fail=True)
    assert json.loads(path.read_text(encoding="utf-8"))[H.ALERT_LAST]["delivered"] is False
    _run(monkeypatch, path, [MONEY], 120, sent)
    assert [m for m, _ in sent] == [0, 120]
    assert json.loads(path.read_text(encoding="utf-8"))["repeat_min"] == {H._kind(MONEY): 120.0}


def test_an_unwritable_alert_state_still_alerts_and_never_raises(monkeypatch, here):
    blocker = here / "blocker"
    blocker.write_text("a file where the state folder should be", encoding="utf-8")
    path, sent = blocker / "hl_alerts.json", []
    _run(monkeypatch, path, [MONEY], 0, sent)
    _run(monkeypatch, path, [MONEY], 60, sent)
    assert [m for m, _ in sent] == [0, 60]            # nothing remembered: it is told again, never silenced
    assert not path.exists()
