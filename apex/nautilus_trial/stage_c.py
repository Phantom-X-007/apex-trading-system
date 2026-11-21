"""Stage C of the Nautilus trial: tiny TESTNET orders through Nautilus, to measure reconciliation, recovery after a kill and reconnects. OFF.

python -m apex.nautilus_trial.stage_c run [--soak-minutes 30]     the trial, if the switch and the keys are there; else it says OFF and exits 0
python -m apex.nautilus_trial.stage_c status                      what the gate sees (never prints a key)

It runs only when BOTH are true: the owner's switch file state/testnet/NAUTILUS_TRIAL exists, and HL_TESTNET_ADDRESS and HL_TESTNET_KEY are set
in this process, as stack_testnet reads them (keepalive puts them in its environment). It reads them from the environment and nowhere else:
never state/*/run.ps1, never a key file. The environment is Nautilus's TESTNET, checked against its URLs before any client is built.

The account is the one stack_testnet trades, and its start check REFUSES (and holds the testnet copy) if it finds an open order it did not
make or a position change its own fills do not explain. So, by design:
  - orders are post-only buys 20 % under the bid for about $15 each: they rest and never fill, so no position changes;
  - the whole order part holds the runners' lock (stack_exec.state_lock, shared with the hourly tick, the fast watch and the testnet loop),
    runs only between :25 and :45 past the hour (the testnet loop sends at :01-:20), and leaves no order behind: a sweep at the end reads the
    account's open orders (public info, no key) and cancels by id any this trial made, before the lock is let go;
  - only this trial's own orders are ever cancelled, one by one. Never Nautilus's cancel-all: in 1.231 the Hyperliquid client's cancel-all
    cancels every open order in its cache for the instrument, and reconciliation puts stack_testnet's resting closes and stops in that cache
    as EXTERNAL orders (adapters/hyperliquid/execution.py, _cancel_all_orders). No external_order_claims, no manage_stop, no close-all;
  - position reports are filtered from reconciliation (filter_position_reports, for "other nodes trading the same account"), the risk engine
    refuses any order over $50 notional, and builder attribution is off.

The trial, in three child processes (a kill has to be a real one):
  1 orders:  a fresh node reconciles (time taken, what it found against the venue's own list), then rests one order on each of BTC, ETH and
             SOL, cancels BTC and SOL, keeps ETH, and the process kills itself (os._exit) without disconnecting or cancelling.
  2 recover: a fresh node, no saved state (Nautilus's cache database needs Redis, which the PC has not): does reconciliation bring back the
             ETH order from the venue, under which ids and status? Then it cancels it.
  3 soak:    after the lock is let go, a node with no orders runs soak-minutes; its log is counted for reconnects (Nautilus keeps no counter).
Output: reports/nautilus_trial/stage_c_<UTC time>/ (report.json, the journal of every order id, Nautilus's logs).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional

import requests

from . import COINS, OUT, TESTNET_INFO, coin_of, instrument_id, provider_config, require, testnet

SWITCH = Path("state/testnet/NAUTILUS_TRIAL")
ENV_ADDR, ENV_KEY = "HL_TESTNET_ADDRESS", "HL_TESTNET_KEY"       # stack_testnet.open_venue reads the same two
WINDOW = (25, 45)               # minutes past the hour a trial may start: stack_testnet sends at :01-:20, the tick runs at :06
LOCK_WAIT_S = 60.0
NOTIONAL_USD = 15.0             # Hyperliquid's minimum order is $10 at the limit price
MAX_NOTIONAL_USD = 50           # the risk engine refuses anything larger
OFFSET = 0.20                   # under the bid: far enough never to fill, inside the venue's band from the reference price
KEEP = "ETH"                    # the order left resting through the kill
PHASE_S = 180                   # a phase that takes longer is stopped; the sweep then cancels what it left
KILL_CODE = 9


def gate(env: Mapping[str, str] = os.environ, switch: Path = SWITCH) -> Optional[str]:
    """None when the trial may run, else why it is OFF. Only these two variables and the switch file are looked at."""
    if not Path(switch).exists():
        return f"OFF: the owner's switch {switch} is not there"
    if not env.get(ENV_ADDR, "").strip() or not env.get(ENV_KEY, "").strip():
        return f"OFF: {ENV_ADDR} and {ENV_KEY} are not both set in this process"
    return None


def in_window(now: Optional[float] = None) -> bool:
    m = time.gmtime(time.time() if now is None else now).tm_min
    return WINDOW[0] <= m < WINDOW[1]


def cloid(client_order_id: str) -> str:
    """The cloid Nautilus sends for a client order id (a hash), so the sweep can find an order even if its venue id was never recorded."""
    from nautilus_trader.core import nautilus_pyo3 as p
    return p.hyperliquid_cloid_from_client_order_id(p.ClientOrderId(client_order_id))


def venue_open_orders(address: str, post: Callable = requests.post) -> List[dict]:
    """The account's open orders as the venue lists them (public info, no key): coin, oid, cloid."""
    r = post(TESTNET_INFO, json={"type": "frontendOpenOrders", "user": address}, timeout=20)
    r.raise_for_status()
    rows = r.json()
    return [{"coin": o.get("coin"), "oid": str(o.get("oid")), "cloid": o.get("cloid")} for o in rows if isinstance(o, dict)] if isinstance(rows, list) else []


def ours(rows: List[dict], journal: List[dict]) -> List[dict]:
    oids = {str(j["venue_order_id"]) for j in journal if j.get("venue_order_id")}
    cloids = {str(j["cloid"]).lower() for j in journal if j.get("cloid")}
    return [o for o in rows if o["oid"] in oids or str(o.get("cloid") or "").lower() in cloids]


def read_journal(out: Path) -> List[dict]:
    p = Path(out) / "journal.jsonl"
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()] if p.exists() else []


def _journal(out: Path, row: dict) -> None:
    with open(Path(out) / "journal.jsonl", "a", encoding="utf-8") as f:     # written before the order goes, so a kill cannot lose it
        f.write(json.dumps(row) + "\n")
        f.flush()
        os.fsync(f.fileno())


def node_config(address: str, key: str, out: Path, name: str):
    """Exec and data clients on the TESTNET for BTC, ETH and SOL only. The key goes into the config object and nowhere else (print_config is
    off, so Nautilus does not log it)."""
    require()
    from nautilus_trader.adapters.hyperliquid import HYPERLIQUID, HyperliquidDataClientConfig, HyperliquidExecClientConfig, HyperliquidProductType
    from nautilus_trader.config import LiveExecEngineConfig, LiveRiskEngineConfig, LoggingConfig, TradingNodeConfig
    from nautilus_trader.model.identifiers import InstrumentId, TraderId
    env = testnet()
    ids = [InstrumentId.from_str(instrument_id(c)) for c in COINS]
    perp = (HyperliquidProductType.PERP,)
    return TradingNodeConfig(
        trader_id=TraderId("APEXNTQ-001"),
        logging=LoggingConfig(log_level="WARNING", log_level_file="INFO", log_directory=str(out), log_file_name=f"nautilus_{name}",
                              log_colors=False, print_config=False),
        data_clients={HYPERLIQUID: HyperliquidDataClientConfig(instrument_provider=provider_config(), environment=env, product_types=perp)},
        exec_clients={HYPERLIQUID: HyperliquidExecClientConfig(private_key=key, account_address=address, instrument_provider=provider_config(),
                                                               environment=env, product_types=perp, include_builder_attribution=False)},
        exec_engine=LiveExecEngineConfig(reconciliation=True, reconciliation_instrument_ids=ids, filter_position_reports=True),
        risk_engine=LiveRiskEngineConfig(max_notional_per_order={str(i): MAX_NOTIONAL_USD for i in ids}, max_order_submit_rate="5/00:00:01"),
        timeout_post_stop=2.0)


def trial_strategy(mode: str, out: Path, stop: Callable[[], None], kept: Optional[dict] = None):
    require()
    from nautilus_trader.config import StrategyConfig
    from nautilus_trader.model.enums import OrderSide, TimeInForce
    from nautilus_trader.model.identifiers import ClientOrderId, InstrumentId
    from nautilus_trader.trading.strategy import Strategy

    class TrialStrategy(Strategy):
        """mode orders, recover or soak (module docstring). Writes <out>/<mode>.json; cancels only what it placed or what the journal names."""

        def __init__(self) -> None:
            super().__init__(StrategyConfig(strategy_id="NTQ", order_id_tag="001"))
            self.t0, self.res = time.time(), {"mode": mode, "events": []}
            self.placed: Dict[str, dict] = {}

        def _write(self) -> None:
            (Path(out) / f"{mode}.json").write_text(json.dumps(self.res, indent=1, default=str), encoding="utf-8")

        def _snapshot(self) -> dict:
            open_ = self.cache.orders_open()
            return {"seconds_from_launch": round(time.time() - self.t0, 2), "open_orders": len(open_),
                    "external": sum(1 for o in open_ if str(o.strategy_id) == "EXTERNAL"),
                    "venue_order_ids": sorted(str(o.venue_order_id) for o in open_ if o.venue_order_id)}

        def on_start(self) -> None:
            self.res["at_start"] = self._snapshot()                    # reconciliation has run when the trader starts
            self.clock.set_time_alert("ntq-timeout", self.clock.utc_now() + dt.timedelta(seconds=PHASE_S), self._timeout)
            if mode == "orders":
                for c in COINS:
                    self.subscribe_quote_ticks(InstrumentId.from_str(instrument_id(c)))
            elif mode == "recover":
                hit = [o for o in self.cache.orders() if kept and str(o.venue_order_id) == str(kept.get("venue_order_id"))]
                o = hit[0] if hit else None
                self.res["recovered"] = {"found": bool(o), "status": o.status.name if o else None, "strategy_id": str(o.strategy_id) if o else None,
                                         "client_order_id": str(o.client_order_id) if o else None,
                                         "same_client_order_id": bool(o) and str(o.client_order_id) == kept.get("client_order_id")}
                if o is not None and o.is_open:
                    self.cancel_order(o)                               # this one order, by its ids; nothing else
                else:
                    self._done()
            else:
                for c in COINS:
                    self.subscribe_quote_ticks(InstrumentId.from_str(instrument_id(c)))

        def on_quote_tick(self, t) -> None:
            if mode != "orders":
                return
            c = coin_of(t.instrument_id)
            if c in self.placed:
                return
            inst = self.cache.instrument(t.instrument_id)
            px = inst.make_price(float(t.bid_price) * (1.0 - OFFSET))
            inc = float(inst.size_increment)
            qty = inst.make_qty(math.ceil(NOTIONAL_USD / float(px) / inc) * inc)
            order = self.order_factory.limit(inst.id, OrderSide.BUY, qty, px, time_in_force=TimeInForce.GTC, post_only=True)
            row = {"coin": c, "client_order_id": str(order.client_order_id), "cloid": cloid(str(order.client_order_id)), "px": float(px),
                   "qty": float(qty), "sent": time.time()}
            _journal(out, row)
            self.placed[c] = row
            self.submit_order(order)

        def on_order_accepted(self, e) -> None:
            for row in self.placed.values():
                if row["client_order_id"] == str(e.client_order_id):
                    row.update(venue_order_id=str(e.venue_order_id), accept_s=round(time.time() - row["sent"], 3))
                    _journal(out, {**row, "event": "accepted"})
            if mode == "orders" and len(self.placed) == len(COINS) and all(r.get("venue_order_id") for r in self.placed.values()):
                for c, row in self.placed.items():
                    if c != KEEP:
                        o = self.cache.order(ClientOrderId(row["client_order_id"]))
                        row["cancel_sent"] = time.time()
                        self.cancel_order(o)

        def on_order_canceled(self, e) -> None:
            self.res["events"].append({"canceled": str(e.client_order_id), "at": time.time()})
            if mode == "recover":
                self.res["recovered"]["canceled"] = True
                self._done()
                return
            for row in self.placed.values():
                if row["client_order_id"] == str(e.client_order_id) and "cancel_sent" in row:
                    row["cancel_s"] = round(time.time() - row["cancel_sent"], 3)
            if all("cancel_s" in r for c, r in self.placed.items() if c != KEEP) and len(self.placed) == len(COINS):
                self.res["placed"] = self.placed
                self.res["kept"] = self.placed[KEEP]
                self._write()
                os._exit(KILL_CODE)                                    # the kill: no disconnect, no cancel, the ETH order still resting

        def on_order_rejected(self, e) -> None:
            self.res["events"].append({"rejected": str(e.client_order_id), "reason": str(e.reason)})
            self.res["placed"] = self.placed
            self._done()

        def _timeout(self, _e) -> None:
            if mode != "soak":
                self.res["timed_out"] = True
                self.res["placed"] = self.placed
                self._done()

        def _done(self) -> None:
            self.res["at_end"] = self._snapshot()
            self._write()
            stop()

    return TrialStrategy()


def phase(mode: str, out: Path, env: Mapping[str, str] = os.environ, minutes: float = 0.0) -> int:
    """One child: build the node, run it to the strategy's end (or minutes, for the soak), dispose."""
    why = gate(env)
    if why:
        print(why, flush=True)
        return 0
    from nautilus_trader.adapters.hyperliquid import HYPERLIQUID, HyperliquidLiveDataClientFactory, HyperliquidLiveExecClientFactory
    from nautilus_trader.live.node import TradingNode
    out = Path(out)
    from .stage_a import fresh_loop
    node = TradingNode(config=node_config(env[ENV_ADDR].strip(), env[ENV_KEY].strip(), out, mode), loop=fresh_loop())
    node.add_data_client_factory(HYPERLIQUID, HyperliquidLiveDataClientFactory)
    node.add_exec_client_factory(HYPERLIQUID, HyperliquidLiveExecClientFactory)
    kept = json.loads((out / "orders.json").read_text(encoding="utf-8")).get("kept") if (out / "orders.json").exists() else None
    node.trader.add_strategy(trial_strategy(mode, out, node.stop, kept))
    node.build()
    if mode == "soak":
        node.get_event_loop().call_later(minutes * 60, node.stop)
    try:
        node.run()
    finally:
        node.dispose()
    return 0


def sweep(address: str, key: str, journal: List[dict], rows: List[dict]) -> List[str]:
    """Cancels, by venue id, every open order the journal says this trial made, through Nautilus's own HTTP client. Returns what it cancelled."""
    import asyncio
    from nautilus_trader.core import nautilus_pyo3 as p
    left = ours(rows, journal)
    if not left:
        return []

    async def go() -> List[str]:
        c = p.HyperliquidHttpClient(private_key=key, account_address=address, environment=testnet(), include_builder_attribution=False)
        for inst in await c.load_instrument_definitions(include_spot=False, include_perps=True):
            c.cache_instrument(inst)
        done = []
        for o in left:
            await c.cancel_order(p.InstrumentId.from_str(instrument_id(o["coin"])), venue_order_id=p.VenueOrderId(o["oid"]))
            done.append(o["oid"])
        return done
    return asyncio.run(go())


def count_reconnects(out: Path) -> Dict[str, int]:
    """Lines naming a reconnect in each phase's Nautilus log (it keeps no counter of its own)."""
    return {m: sum(1 for p in Path(out).glob(f"nautilus_{m}*.log*") for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()
                   if "reconnect" in ln.lower()) for m in ("orders", "recover", "soak")}


def run(soak_minutes: float = 30.0, env: Mapping[str, str] = os.environ, post: Callable = requests.post, child: Callable = subprocess.run,
        now: Optional[float] = None, root: Path = OUT) -> dict:
    why = gate(env)
    if why:
        print(why, flush=True)
        return {"ran": False, "why": why}
    if not in_window(now):
        why = f"not started: a trial starts only between :{WINDOW[0]:02d} and :{WINDOW[1]:02d} past the hour, clear of the testnet loop's sends"
        print(why, flush=True)
        return {"ran": False, "why": why}
    require()
    testnet()
    from apex.live import stack_exec as se
    addr, key = env[ENV_ADDR].strip(), env[ENV_KEY].strip()
    out = Path(root) / f"stage_c_{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    out.mkdir(parents=True, exist_ok=True)
    rep: dict = {"ran": True, "out": str(out)}
    args = lambda m, extra=(): [sys.executable, "-m", "apex.nautilus_trial.stage_c", "phase", m, "--out", str(out), *extra]     # noqa: E731
    with se.state_lock(wait_s=LOCK_WAIT_S):
        rep["venue_before"] = venue_open_orders(addr, post)
        t = time.time()
        rc = child(args("orders"), timeout=PHASE_S + 60).returncode
        rep["orders"] = {"exit": rc, "killed": rc == KILL_CODE, "seconds": round(time.time() - t, 1)}
        rows = venue_open_orders(addr, post)
        rep["venue_after_kill"] = {"ours": ours(rows, read_journal(out)), "all": len(rows)}
        t = time.time()
        rc = child(args("recover"), timeout=PHASE_S + 60).returncode
        rep["recover"] = {"exit": rc, "seconds": round(time.time() - t, 1)}
        rows = venue_open_orders(addr, post)
        rep["swept"] = sweep(addr, key, read_journal(out), rows)
        rep["left_after_sweep"] = ours(venue_open_orders(addr, post), read_journal(out))
    for m in ("orders", "recover"):
        p = out / f"{m}.json"
        if p.exists():
            rep[m]["result"] = json.loads(p.read_text(encoding="utf-8"))
    if soak_minutes > 0:
        child(args("soak", ["--minutes", str(soak_minutes)]), timeout=soak_minutes * 60 + 120)
    rep["reconnects"] = count_reconnects(out)
    rep["checks"] = checks(rep)
    (out / "report.json").write_text(json.dumps(rep, indent=1, default=str), encoding="utf-8")
    print(json.dumps(rep["checks"]), flush=True)
    if rep["left_after_sweep"]:
        print(f"WARNING: {len(rep['left_after_sweep'])} trial order(s) still open on the testnet account: stack_testnet will refuse to start until they are gone", flush=True)
    return rep


def checks(rep: dict) -> dict:
    """The bar for Stage C (docs/NAUTILUS_TRIAL.md), from the report."""
    o, r = (rep.get("orders") or {}).get("result") or {}, (rep.get("recover") or {}).get("result") or {}
    start = o.get("at_start") or {}
    before = {x["oid"] for x in rep.get("venue_before") or [] if x.get("coin") in COINS}
    return {"reconciled_every_venue_order": before <= set(start.get("venue_order_ids") or []),
            "all_three_rested": len([x for x in (o.get("placed") or {}).values() if x.get("venue_order_id")]) == len(COINS),
            "killed_with_one_resting": bool((rep.get("orders") or {}).get("killed")) and len((rep.get("venue_after_kill") or {}).get("ours") or []) == 1,
            "recovered_after_kill": bool((r.get("recovered") or {}).get("found")),
            "recovered_order_cancelled": bool((r.get("recovered") or {}).get("canceled")),
            "nothing_left": not rep.get("left_after_sweep") and not rep.get("swept")}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("cmd", choices=["run", "status", "phase"])
    ap.add_argument("mode", nargs="?", choices=["orders", "recover", "soak"])
    ap.add_argument("--out")
    ap.add_argument("--minutes", type=float, default=0.0)
    ap.add_argument("--soak-minutes", type=float, default=30.0)
    a = ap.parse_args(argv)
    if a.cmd == "status":
        print(gate() or f"ON: the switch is there and both variables are set; a run starts between :{WINDOW[0]:02d} and :{WINDOW[1]:02d}", flush=True)
        return 0
    if a.cmd == "phase":
        return phase(a.mode, Path(a.out), minutes=a.minutes)
    run(a.soak_minutes)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ImportError as e:                                   # the optional package is missing: say how to install it, exit 2
        print(str(e), flush=True)
        raise SystemExit(2)
