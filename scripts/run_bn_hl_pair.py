"""Run the Binance spot / Hyperliquid perp pair executor (docs/design/bn_hl_pair_executor.md). Testnet by default.

    python scripts/run_bn_hl_pair.py --check                       # connect, read both venues, print the plan, send nothing
    python scripts/run_bn_hl_pair.py --target ETH=300 --once       # one pass on the testnets toward a $300 ETH pair
    python scripts/run_bn_hl_pair.py --target ETH=300 --loop       # every pass_interval_s until stopped (Ctrl+C)
    python scripts/run_bn_hl_pair.py --carry-targets --loop        # follow the paper carry book's CC_BX selection
    python scripts/run_bn_hl_pair.py --status                      # print the last status.json
    python scripts/run_bn_hl_pair.py --production ...              # refused in this build (gate.LIVE_ORDER_CAPABLE is False)

State: state/bn_hl_pair/<testnet|production>/ (journal.jsonl, status.json, config.json, HALT, FLATTEN, ARMED for production).
Keys come from the environment (names in apex/carry_exec/gate.py ENV_KEYS) and are never printed or written.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from apex.carry_exec import engine as E  # noqa: E402
from apex.carry_exec import executor as X  # noqa: E402
from apex.carry_exec import gate  # noqa: E402


def _targets(items):
    out = {}
    for t in items or ():
        coin, _, usdc = t.partition("=")
        if not coin or not usdc:
            raise SystemExit(f"--target wants COIN=USDC, got {t!r}")
        out[coin.strip().upper()] = E.D(usdc)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--production", action="store_true", help="production venues (refused in this build)")
    ap.add_argument("--target", action="append", help="COIN=USDC; repeatable (testnet runs)")
    ap.add_argument("--carry-targets", action="store_true", help="follow state/paper/carry_book/book_state.json (CC_BX)")
    ap.add_argument("--config", help="config JSON ({engine: {...}, run: {...}}); default <state>/config.json")
    ap.add_argument("--state", help="state folder; default state/bn_hl_pair/<env>")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--passes", type=int)
    ap.add_argument("--check", action="store_true", help="read and decide, send nothing")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--user-stream", action="store_true", help="watch the Binance user-data stream for foreign orders")
    a = ap.parse_args(argv)

    env_name = gate.PRODUCTION if a.production else gate.TESTNET
    state = Path(a.state) if a.state else ROOT / "state" / "bn_hl_pair" / env_name
    if a.status:
        p = state / X.STATUS
        print(p.read_text(encoding="utf-8") if p.exists() else f"no status yet at {p}")
        return 0
    if a.production and a.target:
        raise SystemExit("production follows the carry book's selection only (--carry-targets), never a hand target")
    if not (a.target or a.carry_targets):
        raise SystemExit("give --target COIN=USDC (testnet) or --carry-targets")

    cfg, rc = X.load_config(Path(a.config) if a.config else state / X.CONFIG, env_name)
    cfg = E.Config.from_json({**cfg.to_json(), "env": env_name})
    env = os.environ
    grant = None
    try:
        if a.production:
            grant = gate.production_grant(env, state, int(time.time() * 1000), True)
        else:
            gate.testnet_check(env)
    except gate.GateRefused as e:
        print(f"[pair-exec] REFUSED: {e}")
        return 2

    from apex.carry_exec import binance_spot as B
    from apex.carry_exec import hl_perp as H
    names = gate.ENV_KEYS[env_name]
    if env.get(names["bn_ed25519"], "").strip():
        signer = B.Ed25519Signer.from_file(env[names["bn_ed25519"]].strip())
    else:
        signer = B.HmacSigner(env[names["bn_secret"]].strip())
    rest = gate.BN_PRODUCTION_REST if a.production else gate.BN_TESTNET_REST
    bn = B.BinanceSpot(rest, env[names["bn_key"]].strip(), signer)
    if a.production:
        bn.check_key_rights()
        raise SystemExit("unreachable in this build: production_grant refuses before this line")
    hl = H.HlPerp.testnet(env[names["hl_address"]].strip(), env[names["hl_key"]].strip(), meter=H.shared_meter("testnet"))
    if a.target:
        rc = X.RunConfig.from_json({**json.loads(E.dumps(rc.__dict__)), "coins": sorted(set(rc.coins) | set(_targets(a.target)))})
    listed = []
    for c in rc.coins:                                     # one symbol at a time: an unlisted one would fail the whole request
        try:
            bn.load_symbols([f"{c}USDT"])
            hl.rules(c)
            listed.append(c)
        except Exception as e:                             # not on one of the venues: left out of this run, and said so
            print(f"[pair-exec] {c}: not tradable on both venues here ({type(e).__name__}); left out")
    rc = X.RunConfig.from_json({**json.loads(E.dumps(rc.__dict__)), "coins": listed})
    if rc.fx_fixed is None:
        try:
            bn.load_symbols(["USDCUSDT"])
        except Exception as e:                             # the spot testnet may not list it; production never falls back
            if a.production:
                raise SystemExit(f"USDCUSDT unreadable ({type(e).__name__}): production values Binance legs at the live rate")
            print("[pair-exec] the spot testnet lists no USDCUSDT: valuing USDT at 1 USDC (testnet only)")
            rc = X.RunConfig.from_json({**json.loads(E.dumps(rc.__dict__)), "fx_fixed": "1"})
    stream = None
    if a.user_stream:
        ws = gate.BN_PRODUCTION_WS_API if a.production else gate.BN_TESTNET_WS_API
        stream = B.UserStream(ws, env[names["bn_key"]].strip(), signer, bn.wall_ms, offset_ms=lambda: bn.offset_ms)
        stream.start()
    if a.carry_targets:
        tfn = lambda wall: X.carry_targets(ROOT / X.CARRY_STATE, wall, rc)
    else:
        tfn = X.fixed_targets(_targets(a.target))
    ex = X.PairExecutor(state, cfg, rc, bn, hl, tfn, wall_ms=lambda: int(time.time() * 1000),
                        mono_ms=lambda: int(time.monotonic() * 1000), sleep=time.sleep, grant=grant, stream=stream)
    try:
        if a.check:
            rep = ex.run_pass(send=False)
            print(json.dumps(json.loads(E.dumps(rep)), indent=1))
            return 0
        if a.loop:
            ex.run(passes=a.passes)
        else:
            rep = ex.run_pass()
            print(json.dumps(json.loads(E.dumps(rep)), indent=1))
    except gate.GateRefused as e:
        print(f"[pair-exec] REFUSED: {e}")
        return 2
    except KeyboardInterrupt:
        print("[pair-exec] stopped by the operator")
    finally:
        ex.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
