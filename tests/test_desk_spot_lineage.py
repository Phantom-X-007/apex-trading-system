import json

from apex.app import trading as T


def _journal(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_the_spot_trades_of_the_runner_before_a_switch_are_counted_up_to_its_handover(tmp_path):
    iso = lambda h: f"2026-11-19T{h:02d}:00:00"
    ms = lambda h: T.parse_ms(iso(h))
    hype = lambda px: {"coin": "HYPE", "mid": px}
    _journal(tmp_path / "stack_combo" / "testnet" / "journal.jsonl",
             [{"ran": iso(h), "spot_orders": [{"ok": True, "side": 1, "qty": 10.0}], "orders": [hype(68.0 - h / 10)], "fills": [{}]} for h in (1, 3, 6)])
    _journal(tmp_path / "stack_max" / "testnet" / "journal.jsonl",
             [{"ran": iso(h), "spot_orders": [{"ok": True, "side": -1, "qty": 5.0}], "orders": [hype(66.0)], "fills": [{}]} for h in (6, 8)])
    (tmp_path / "stack_max" / "testnet" / "handover.json").write_text(json.dumps({"t": iso(5), "from": "stack_combo", "to": "stack_max"}))
    got = T.lineage_spot_orders(["stack_max", "stack_combo"], ms(0), root=tmp_path)
    assert [(o["t"], o["side"]) for o in got] == [(ms(1), 1), (ms(3), 1), (ms(6), -1), (ms(8), -1)]     # combo's 06:00 trade is after it handed over
    assert T.lineage_spot_orders(["stack_max"], ms(0), root=tmp_path) == [o for o in got if o["side"] < 0]
