"""apex.live.hlp_vault_transfer: rejection before signing, reductions never blocked, idempotency and lookup-first on unknown outcomes."""
import json
from decimal import Decimal

import pytest

from apex.live import hlp_vault_transfer as V

NOW = 1_796_789_422_640


class Venue:
    def __init__(self, equity="0", lockup=None, answer=None, raise_on_post=False):
        self.equity, self.lockup, self.answer, self.raise_on_post = Decimal(equity), lockup, answer or {"status": "ok"}, raise_on_post
        self.signed, self.posted, self.journal_at_post = [], [], None
        self.journal_path = None

    def sign(self, action, nonce, vault):
        self.signed.append((dict(action), nonce, vault))
        return {"r": "0x1", "s": "0x2", "v": 27}

    def post(self, payload):
        self.journal_at_post = json.loads(self.journal_path.read_text()) if self.journal_path else None
        self.posted.append(payload)
        if self.raise_on_post:
            raise TimeoutError("socket timeout")
        return self.answer

    def follower(self):
        return self.equity, self.lockup


def run(tmp_path, venue, direction="deposit", usd="1000.5", armed=True, cap=Decimal("5000"), halt=False, now=NOW):
    armed_p, halt_p, journal = tmp_path / "ARMED", tmp_path / "GLOBAL_HALT", tmp_path / "hlp_transfers.json"
    if armed:
        armed_p.write_text("owner")
    if halt:
        halt_p.write_text("halt")
    venue.journal_path = journal
    return V.execute(direction, usd, now_ms=now, nonce=now, sign_action=venue.sign, post=venue.post, read_follower=venue.follower,
                     journal_path=journal, armed_path=armed_p, deposit_cap_usd=cap, halt_path=halt_p)


def test_action_is_exact_micro_usdc_on_the_hlp_vault_only():
    assert V.build_action(True, "1000.5") == {"type": "vaultTransfer", "vaultAddress": V.HLP_VAULT, "isDeposit": True, "usd": 1_000_500_000}
    for bad in (1000.5, float("nan"), "NaN", "Infinity", "-1", "0", "0.0000001", True, None, "abc"):
        with pytest.raises(V.Refusal):
            V.build_action(True, bad)
    assert V.equity_micro("300094.25848722") == 300_094_258_487
    for bad in ("NaN", "-1", 1.0):
        with pytest.raises(V.Refusal):
            V.equity_micro(bad)


@pytest.mark.parametrize("kw,code", [({"armed": False}, "NOT_ARMED"), ({"cap": Decimal("1000")}, "ABOVE_DEPOSIT_CAP"),
                                     ({"halt": True}, "GLOBAL_HALT_BLOCKS_DEPOSIT"), ({"direction": "transfer"}, "DIRECTION"),
                                     ({"usd": 1000.5}, "USD_NOT_EXACT")])
def test_refusals_happen_before_anything_is_signed(tmp_path, kw, code):
    v = Venue()
    with pytest.raises(V.Refusal, match=code):
        run(tmp_path, v, **kw)
    assert v.signed == [] and v.posted == []


def test_withdrawal_is_a_reduction_not_blocked_by_cap_or_halt(tmp_path):
    v = Venue(equity="9000.12345678")
    out = run(tmp_path, v, direction="withdraw", usd="8000", cap=Decimal("10"), halt=True)
    assert out["state"] == "SENT" and v.posted[0]["action"]["isDeposit"] is False


def test_withdrawal_refused_inside_lockup_or_above_equity(tmp_path):
    with pytest.raises(V.Refusal, match="INSIDE_LOCKUP"):
        run(tmp_path, Venue(equity="9000", lockup=NOW + 1), direction="withdraw", usd="10")
    with pytest.raises(V.Refusal, match="ABOVE_VAULT_EQUITY"):
        run(tmp_path, Venue(equity="9"), direction="withdraw", usd="10")


def test_journal_is_written_before_post_and_a_rerun_never_resends(tmp_path):
    v = Venue()
    first = run(tmp_path, v)
    assert first["state"] == "SENT" and len(v.posted) == 1
    assert list(v.journal_at_post.values())[0]["state"] == "PENDING"      # durable before the venue saw it
    again = run(tmp_path, v)
    assert again == {"id": first["id"], "state": "SENT", "resent": False} and len(v.posted) == 1 and len(v.signed) == 1


def test_venue_error_is_failed_and_not_retried_under_the_same_intent(tmp_path):
    v = Venue(answer={"status": "err", "response": "Insufficient balance"})
    assert run(tmp_path, v)["state"] == "FAILED"
    assert run(tmp_path, v)["state"] == "FAILED" and len(v.posted) == 1


def test_unknown_outcome_looks_up_first_and_never_blind_resends(tmp_path):
    v = Venue(equity="100", raise_on_post=True)
    with pytest.raises(TimeoutError):
        run(tmp_path, v)
    v.raise_on_post = False
    with pytest.raises(V.Refusal, match="UNRESOLVED_PRIOR_SEND"):         # equity did not move: owner reconciles, nothing resent
        run(tmp_path, v)
    v.equity = Decimal("1100.5")                                           # the deposit did land
    out = run(tmp_path, v)
    assert out["state"] == "SENT" and len(v.posted) == 1
    rec = json.loads((tmp_path / "hlp_transfers.json").read_text())[out["id"]]
    assert rec["confirmed_by"] == "equity_lookup"


def test_intent_id_is_per_direction_size_and_utc_day():
    a = V.build_action(True, "10")
    assert V.intent_id(a, NOW) == V.intent_id(a, NOW + 60_000)
    assert V.intent_id(a, NOW) != V.intent_id(a, NOW + 86_400_000)
    assert V.intent_id(a, NOW) != V.intent_id(V.build_action(False, "10"), NOW)
    assert V.LIVE_ORDER_CAPABLE is False
