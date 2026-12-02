"""APEX command line.

  apex backtest  -c cfg [--alpha NAME] [--meta]   ensemble (or single alpha) backtest + tear sheet
  apex wfo       -c cfg --alpha NAME              walk-forward optimisation + go-live gates
  apex meta      -c cfg                           meta-label, purged WF evaluation, fit & save model
  apex research  -c cfg                           everything: per-alpha WFO, gates, ensemble, meta
  apex paper     -c cfg [--replay]                paper trading (live feed, or offline replay)
  apex live      -c cfg                           REAL MONEY: needs live:true and APEX_LIVE_CONFIRM
  apex fetch     --source mt5|ccxt ...            download history to CSV
  apex portfolio --sleeve cfg:alpha ...           risk-parity book of sleeves, gated on the combined OOS stream
  apex breadth   --alpha trend_vt                 one fixed-param alpha across the multi-asset universe, risk-parity, gated
  apex book      --venue futures                  trend book + factor sleeves, net of financing, gated, with the vol frontier
  apex record    --symbols BTCUSDT ETHUSDT        record L2 books + trades (public streams) to parquet
  apex mm        --symbol BTCUSDT                 OFI-vs-AR(1) test, markouts and Avellaneda-Stoikov sim on recordings
  apex app       [--open] [--port 8765]           start the local APEX Control Center dashboard (alias: apex --open)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

from . import config as C
from .backtest.engine import run_backtest
from .backtest.metrics import sharpe, summarize
from .ensemble.arbiter import single
from .features.context import build_context
from .ml.meta import MetaModel, build_features, evaluate_meta, label_events, uniqueness_weights, walk_forward_meta
from .report import tear_sheet
from .research import gate_report, walk_forward


def _out(cfg, name):
    d = Path(C.resolve(cfg, cfg.get("output_dir", "reports")))
    d.mkdir(parents=True, exist_ok=True)
    return str(d / name)


def _print(d):
    print(json.dumps(d, indent=2, default=lambda x: round(x, 4) if isinstance(x, float) else str(x)))


def _signals(cfg, df, ctx, only=None):
    if only:
        a = C.alphas(cfg, only)[0]
        return single(a, df, ctx), {a.name: a.lifecycle}
    arb = C.arbiter(cfg)
    return arb.run(df, ctx), arb.lifecycles()


def cmd_backtest(cfg, args):
    df = C.data(cfg)
    ctx = build_context(df)
    sig, lcs = _signals(cfg, df, ctx, args.alpha)
    prob = None
    if args.meta:
        mp = C.resolve(cfg, cfg["meta"]["model_path"])
        prob = MetaModel.load(mp).predict(build_features(
            pd.DataFrame({"strategy": sig.loc[sig.side != 0, "strategy"]}), sig, ctx)).reindex(df.index)
    res = run_backtest(df, sig, lcs, C.spec(cfg), C.risk(cfg), cfg.get("equity", 10_000), prob, ctx)
    st = summarize(res, cfg.get("periods_per_year", 252))
    _print(st)
    p = tear_sheet(f"{cfg['symbol']} {args.alpha or 'ensemble'} backtest", res.equity, res.trades_df(), st,
                   path=_out(cfg, f"backtest_{cfg['symbol']}_{args.alpha or 'ensemble'}.html"))
    print("report:", p)


def cmd_wfo(cfg, args):
    df = C.data(cfg)
    wf_cfg = cfg.get("walk_forward", {})
    a_cfg = cfg["alphas"][args.alpha]
    cls = C.ALPHAS[args.alpha]
    rk = C.risk(cfg)
    wf = walk_forward(cls, df, C.spec(cfg), wf_cfg.get("train_months", 6), wf_cfg.get("test_months", 2),
                      args.trials or wf_cfg.get("n_trials", 40), a_cfg.get("params"), rk, cfg.get("equity", 10_000),
                      a_cfg.get("optimize"))
    rep = gate_report(wf, rk.risk_pct, cfg.get("periods_per_year", 252), max(1, sum(a.get("enabled", True) for a in cfg["alphas"].values())))
    Path(_out(cfg, f"wfo_{cfg['symbol']}_{args.alpha}.json")).write_text(json.dumps({"windows": wf.windows, **rep}, indent=2, default=str))
    _print({"windows": wf.windows, **rep})
    if len(wf.oos_equity):
        p = tear_sheet(f"{cfg['symbol']} {args.alpha} walk-forward OOS", wf.oos_equity, wf.oos_trades,
                       {k: v for k, v in rep.items() if k.startswith("oos_") or k in ("wf_efficiency", "dsr", "pbo")},
                       {"go_live": rep["go_live"], **rep["gates"]}, path=_out(cfg, f"wfo_{cfg['symbol']}_{args.alpha}.html"))
        print("report:", p)
    return rep


def cmd_meta(cfg, args):
    df = C.data(cfg)
    ctx = build_context(df)
    sig, lcs = _signals(cfg, df, ctx, args.alpha)
    spec = C.spec(cfg)
    ev = label_events(df, sig, lcs, spec)
    print(f"labelled {len(ev)} events, base win rate {ev['label'].mean():.3f}, mean R {ev['r'].mean():.3f}")
    X = build_features(ev, sig, ctx)
    oos = walk_forward_meta(ev, X, df.index, n_folds=cfg.get("meta", {}).get("folds", 5))
    rep = evaluate_meta(ev, oos)
    _print(rep)
    # economic test: backtest using ONLY out-of-sample probabilities
    rk = C.risk(cfg)
    rk.min_prob = cfg.get("meta", {}).get("min_prob", 0.5)
    first_oos = oos.first_valid_index()
    if first_oos is not None:
        m = df.index >= first_oos
        sig2 = sig.copy()
        sig2.loc[~m, "side"] = 0
        base = run_backtest(df, sig2, lcs, spec, C.risk(cfg), cfg.get("equity", 10_000), None, ctx)
        filt = run_backtest(df, sig2, lcs, spec, rk, cfg.get("equity", 10_000), oos.reindex(df.index), ctx)
        ppy = cfg.get("periods_per_year", 252)
        sb, sf = summarize(base, ppy), summarize(filt, ppy)
        keys = ("trades", "win_rate", "profit_factor", "expectancy_r", "return_pct", "max_dd", "sharpe")
        _print({"oos_without_meta": {k: sb.get(k) for k in keys}, "oos_with_meta": {k: sf.get(k) for k in keys}})
        tear_sheet(f"{cfg['symbol']} meta-filtered OOS", filt.equity[m], filt.trades_df(), sf, rep,
                   path=_out(cfg, f"meta_{cfg['symbol']}.html"))
    final = MetaModel().fit(X, ev["label"], uniqueness_weights(ev, df.index))
    final.report = rep
    mp = C.resolve(cfg, cfg.get("meta", {}).get("model_path", f"models/meta_{cfg['symbol']}.pkl"))
    Path(mp).parent.mkdir(parents=True, exist_ok=True)
    final.save(mp)
    print("model saved:", mp)


def cmd_research(cfg, args):
    results = {}
    for name, a in cfg["alphas"].items():
        if not a.get("enabled", True):
            continue
        print(f"\n=== walk-forward: {name}")
        args.alpha = name
        rep = cmd_wfo(cfg, args)
        results[name] = {k: rep.get(k) for k in ("oos_trades", "oos_profit_factor", "oos_expectancy_r", "wf_efficiency",
                                                 "oos_sharpe", "oos_max_dd", "dsr", "pbo", "mc_mdd_p95", "go_live")}
    print("\n=== summary")
    _print(results)
    Path(_out(cfg, f"research_{cfg['symbol']}.json")).write_text(json.dumps(results, indent=2, default=str))


def _live_runner(cfg, broker, replay_df=None):
    from .live.runner import LiveRunner, SymbolRunner
    from .risk.governor import RiskGovernor

    lv = cfg.get("live", {})
    meta = None
    if cfg.get("meta", {}).get("enabled"):
        mp = C.resolve(cfg, cfg["meta"]["model_path"])
        if Path(mp).exists():
            meta = MetaModel.load(mp)
    arb = C.arbiter(cfg)
    rk = C.risk(cfg)
    if meta is not None:
        rk.min_prob = cfg["meta"].get("min_prob", 0.5)
    if cfg.get("book"):
        # multi-market book: one SymbolRunner per entry, same alphas/risk/control plane across all of them
        runners = []
        for m in cfg["book"]:
            a = C.arbiter(cfg)
            runners.append(SymbolRunner(m["symbol"], m.get("timeframe", cfg.get("timeframe", "D1")), a, a.lifecycles(),
                                        meta, m.get("group", lv.get("group", "")), lv.get("window", 3000)))
    else:
        runners = [SymbolRunner(cfg.get("broker_symbol", cfg["symbol"]), cfg.get("timeframe", "M5"), arb, arb.lifecycles(),
                                meta, lv.get("group", ""), lv.get("window", 3000))]
    gov = RiskGovernor(rk, peak_equity=broker.equity())
    runner = LiveRunner(broker, runners, gov, C.resolve(cfg, lv.get("state_dir", "state")), lv.get("poll_seconds", 2.0))
    if lv.get("control_port"):
        runner.control.serve(runner.status, int(lv["control_port"]), runner.journal)
    return runner


def _book_symbols(cfg):
    return [m["symbol"] for m in cfg["book"]] if cfg.get("book") else [cfg.get("broker_symbol", cfg["symbol"])]


def cmd_paper(cfg, args):
    from .execution.brokers import PaperBroker, ReplayFeed

    spec = C.spec(cfg)
    sym = cfg.get("broker_symbol", cfg["symbol"])
    if args.replay:
        df = C.data(cfg)
        start = max(3000, len(df) - args.replay)
        feed = ReplayFeed(df, start)
        broker = PaperBroker({sym: spec}, cfg.get("equity", 10_000), feeds={sym: feed})
        runner = _live_runner(cfg, broker)
        runner.run(on_cycle=feed.advance)
        print("replay done. equity:", round(broker.equity(), 2), "journal:", runner.journal.path)
    else:
        src = _make_broker(cfg, read_only=True)
        broker = PaperBroker({x: src.spec(x) for x in _book_symbols(cfg)}, cfg.get("equity", 10_000), live_source=src)
        _live_runner(cfg, broker).run()


def _make_broker(cfg, read_only=False):
    lv = cfg.get("live", {})
    kind = lv.get("broker", "mt5")
    if kind == "mt5":
        from .execution.brokers import MT5Broker
        return MT5Broker(magic=lv.get("magic", 2340919), commission_per_lot=cfg.get("spec", {}).get("overrides", {}).get("commission_per_lot", 7.0))
    if kind == "ccxt":
        from .execution.brokers import CCXTBroker
        return CCXTBroker(lv.get("exchange", "binanceusdm"), os.environ.get("APEX_API_KEY", ""),
                          os.environ.get("APEX_API_SECRET", ""), sandbox=lv.get("sandbox", True))
    raise ValueError(kind)


def cmd_live(cfg, args):
    if not cfg.get("live", {}).get("live"):
        sys.exit("refusing: set live.live: true in the config to trade real money")
    if os.environ.get("APEX_LIVE_CONFIRM") != "I_UNDERSTAND":
        sys.exit("refusing: export APEX_LIVE_CONFIRM=I_UNDERSTAND to trade real money")
    if not cfg.get("live", {}).get("sandbox", True) and cfg.get("live", {}).get("broker") == "ccxt":
        sys.exit("refusing: no mainnet order path is approved (sandbox: false); the owner's go-live gates decide that")
    gates = Path(_out(cfg, f"research_{cfg['symbol']}.json"))
    if not gates.exists():                      # fail closed: no research record, no trading (--force no longer skips this)
        sys.exit(f"refusing: {gates} is missing; run the research gates first")
    try:
        res = json.loads(gates.read_text())
    except (OSError, ValueError) as exc:
        sys.exit(f"refusing: unreadable research gates ({type(exc).__name__})")
    enabled = [k for k, v in cfg.get("alphas", {}).items() if v.get("enabled", True)]
    if not isinstance(res, dict) or not enabled:
        sys.exit("refusing: research record or enabled alpha list is empty/invalid")
    bad = [k for k in enabled if not isinstance(res.get(k), dict) or res[k].get("go_live") is not True]
    if bad:
        sys.exit(f"refusing: alphas failed validation gates: {bad} (disable them)")
    _live_runner(cfg, _make_broker(cfg)).run()


def cmd_fetch(args):
    from .data.loaders import load_ccxt, load_mt5
    if args.source == "mt5":
        df = load_mt5(args.symbol, args.timeframe, args.bars)
    else:
        df = load_ccxt(args.exchange, args.symbol, args.timeframe, args.since)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(args.out, index_label="time")
    print(f"{len(df)} bars → {args.out}")


def cmd_portfolio(args):
    from .portfolio import combine, run_sleeve
    sleeves = []
    for sv in args.sleeve:
        path, alpha = sv.rsplit(":", 1)
        sleeves.append(run_sleeve(path, alpha, args.trials))
    for tv in [None] + ([args.target_vol] if args.target_vol else []):
        rep = combine(sleeves, args.n_trials, tv)
        rp = rep.pop("_returns")
        label = "as traded" if tv is None else f"vol-targeted {tv:.0%}"
        print(f"\n=== portfolio ({label})")
        _print(rep)
        if tv is None and args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(json.dumps(rep, indent=2, default=str))
            tear_sheet("Portfolio OOS", (1 + rp).cumprod() * 10_000, pd.concat([s.trades for s in sleeves if len(s.trades)]),
                       {k: v for k, v in rep.items() if not isinstance(v, (dict, list))}, rep["gates"],
                       path=str(Path(args.out).with_suffix(".html")))


def cmd_breadth(args):
    from .portfolio import breadth_sleeves, combine
    params = json.loads(args.params) if args.params else {}
    sleeves = breadth_sleeves(args.alpha, params, start=args.start)
    var_sr = None
    if args.variants:
        # cross-variant Sharpe variance for an honest DSR: the pre-registered variants, run on the same universe
        srs = [sharpe(combine(sleeves, 1, None, 252)["_returns"], 1)]
        for v in json.loads(args.variants):
            vb = combine(breadth_sleeves(args.alpha, {**params, **v}, start=args.start, log=lambda *_: None), 1, None, 252)
            srs.append(sharpe(vb["_returns"], 1))
            print(f"  variant {v}: sharpe={sharpe(vb['_returns'], 252):.3f} pf={vb['pooled_profit_factor']:.3f}")
        var_sr = float(np.var(srs))
    for tv in [None] + ([args.target_vol] if args.target_vol else []):
        rep = combine(sleeves, args.n_trials, tv, periods=252, var_sr=var_sr)
        rp = rep.pop("_returns")
        rep.pop("corr", None)
        label = "as traded" if tv is None else f"vol-targeted {tv:.0%}"
        print(f"\n=== breadth {args.alpha} ({label})")
        _print(rep)
        for lo, hi in (("2007", "2016-12-31"), ("2017", "2026-12-31")):
            seg = rp[lo:hi]
            if len(seg) > 50:
                eq = (1 + seg).cumprod()
                yrs = max((seg.index[-1] - seg.index[0]).days / 365.25, 1e-9)
                print(f"  {lo}..{hi[:4]}: cagr={eq.iloc[-1] ** (1 / yrs) - 1:+.2%} sharpe={sharpe(seg, 252):.2f} "
                      f"maxdd={float((1 - eq / eq.cummax()).max()):.1%}")
        if tv is None:
            out = Path(_out({"_dir": str(Path(__file__).resolve().parent.parent), "output_dir": "reports"}, f"breadth_{args.alpha}.json"))
            out.write_text(json.dumps(rep, indent=2, default=str))
            tear_sheet(f"Breadth {args.alpha}", (1 + rp).cumprod() * 1e6, pd.concat([s.trades for s in sleeves if len(s.trades)]),
                       {k: v for k, v in rep.items() if not isinstance(v, (dict, list))}, rep["gates"], path=str(out.with_suffix(".html")))


def cmd_book(args):
    from .factors import BOOK_TRIALS, BOOK_VAR_SR, VENUE_SPREAD, factor_sleeves
    from .portfolio import Sleeve, breadth_sleeves, combine, financed
    from .universe import load_rf
    names = args.sleeves.split(",")
    rf = load_rf()
    spread = VENUE_SPREAD[args.venue] if args.spread is None else args.spread
    parts = []
    if "trend" in names:
        tr = [financed(s, rf, spread) for s in
              breadth_sleeves("trend_vt", {"lb_fast": 21, "lb_mid": 63, "lb_slow": 252}, log=lambda *_: None)]
        parts.append(Sleeve("trend", combine(tr, 1, None, 252)["_returns"], pd.concat([s.trades for s in tr])))
    parts += [financed(s, rf, spread) for s in factor_sleeves([n for n in names if n != "trend"])]
    print(f"venue={args.venue} financing spread={spread:.2%}/yr over T-bills on gross notional")
    best = None
    for tv in sorted({args.target_vol, 0.04, 0.06, 0.08, 0.10, 0.15, 0.20}):
        rep = combine(parts, BOOK_TRIALS, tv, 252, var_sr=BOOK_VAR_SR, rf_daily=rf)
        rp = rep.pop("_returns")
        print(f"  vol {tv:4.0%}: cagr={rep['cagr']:6.1%} sharpe={rep['sharpe']:.2f} maxdd={rep['max_dd']:5.1%} "
              f"mc95dd={rep['mc_mdd_p95']:5.1%} dsr={rep['dsr']:.3f} {'PASS' if rep['go_live'] else 'fail'}")
        if tv == args.target_vol:
            best = (rep, rp)
    rep, rp = best
    sr = rep["sharpe"]
    print(f"  Kelly-optimal vol for Sharpe {sr:.2f} is {sr:.0%} (max growth ~{sr * sr / 2:.0%}/yr with ~90 % drawdowns); "
          f"half-Kelly {sr / 2:.0%}. Gates cap the book where MC95 drawdown < 25 %.")
    rep.pop("corr", None)
    print(f"\n=== book {args.sleeves} @ {args.target_vol:.0%} vol, {args.venue}")
    _print(rep)
    out = Path(_out({"_dir": str(Path(__file__).resolve().parent.parent), "output_dir": "reports"}, f"book_{args.venue}.json"))
    out.write_text(json.dumps(rep, indent=2, default=str))
    tear_sheet(f"Book {args.sleeves} ({args.venue})", (1 + rp).cumprod() * 1e6, pd.concat([p.trades for p in parts if len(p.trades)]),
               {k: v for k, v in rep.items() if not isinstance(v, (dict, list))}, rep["gates"], path=str(out.with_suffix(".html")))


def cmd_record(args):
    import asyncio
    from .micro.recorder import Recorder
    rec = Recorder(args.symbols, args.out, args.market, args.levels)
    print(f"recording {args.symbols} ({args.market}) -> {args.out}  {'for %ss' % args.seconds if args.seconds else 'until stopped'}")
    asyncio.run(rec.run(args.seconds))


def cmd_crypto_paper(args):
    from .live.crypto_book import CryptoBookRunner, HyperliquidFeed, PaperBook

    runner = CryptoBookRunner(HyperliquidFeed(cache_dir=args.cache), PaperBook(args.state, args.equity),
                              args.target_vol, args.max_gross)
    if args.once:
        rec = runner.cycle()
        _print({k: rec[k] for k in ("equity", "lev", "gross", "net", "sleeve_w", "last_bar", "sleeve_days") if k in rec})
        print("weights:", rec["weights"])
        print("trades:", rec["trades"])
        return
    runner.run(serve_port=args.port)


def cmd_mm(args):
    from .micro.features import markouts, ofi_vs_ar1
    from .micro.mm import ASParams, simulate
    from .micro.recorder import load_book, load_trades
    book, trades = load_book(args.dir, args.symbol), load_trades(args.dir, args.symbol)
    if book.empty or trades.empty:
        sys.exit(f"no recordings for {args.symbol} in {args.dir}; run `apex record` first")
    book = book.dropna(subset=["bid_px_0", "ask_px_0"])
    print(f"{len(book)} book updates, {len(trades)} trades, "
          f"{(book.ts.iloc[-1] - book.ts.iloc[0]) / 3.6e6:.2f} h")
    _print({"ofi_vs_ar1": ofi_vs_ar1(book)})
    mo = markouts(trades, book)
    _print({"taker_markout_bps_mean": mo.filter(like="mo_").mean().to_dict()})
    p = ASParams(order_size=args.size, max_inventory=args.size * 10, tick=args.tick, maker_fee_bps=args.maker_fee_bps)
    res = simulate(book, trades, p)
    _print({"avellaneda_stoikov": res.stats})


def main(argv=None):
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0].split("=", 1)[0] in ("--open", "--port", "--no-health"):
        from .app.server import main as app_main
        return app_main(raw_argv)
    ap = argparse.ArgumentParser("apex", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    app_p = sub.add_parser("app", help="start the local APEX Control Center dashboard")
    app_p.add_argument("--port", type=int, default=None, help="loopback HTTP port (default: APEX_APP_PORT or 8765)")
    app_p.add_argument("--open", action="store_true", help="open the dashboard in the browser")
    app_p.add_argument("--no-health", action="store_true", help="do not run the background status check")
    for name in ("backtest", "wfo", "meta", "research", "paper", "live"):
        p = sub.add_parser(name)
        p.add_argument("-c", "--config", required=True)
        p.add_argument("--alpha")
        p.add_argument("--meta", action="store_true")
        p.add_argument("--trials", type=int)
        p.add_argument("--replay", type=int, nargs="?", const=5000)
        p.add_argument("--force", action="store_true")
    f = sub.add_parser("fetch")
    f.add_argument("--source", choices=["mt5", "ccxt"], required=True)
    f.add_argument("--symbol", required=True)
    f.add_argument("--timeframe", default="M5")
    f.add_argument("--bars", type=int, default=200_000)
    f.add_argument("--exchange", default="binance")
    f.add_argument("--since", default="2024-01-01T00:00:00Z")
    f.add_argument("--out", required=True)
    pf = sub.add_parser("portfolio")
    pf.add_argument("--sleeve", action="append", required=True, help="config.yaml:alpha_name")
    pf.add_argument("--trials", type=int, default=1, help="optimisation trials per WF window (1 = fixed params)")
    pf.add_argument("--n-trials", type=int, default=1, help="total sleeve variants tried, for DSR deflation")
    pf.add_argument("--target-vol", type=float, default=0.0)
    pf.add_argument("--out", default="reports/portfolio.json")
    bd = sub.add_parser("breadth")
    bd.add_argument("--alpha", default="trend_vt")
    bd.add_argument("--params", default="", help="JSON dict of fixed params")
    bd.add_argument("--start")
    bd.add_argument("--n-trials", type=int, default=1)
    bd.add_argument("--target-vol", type=float, default=0.0)
    bd.add_argument("--variants", default="", help="JSON list of param overrides (pre-registered) for cross-variant DSR")
    bk = sub.add_parser("book")
    bk.add_argument("--sleeves", default="trend,xs_mom,risk_prem")
    bk.add_argument("--venue", choices=["futures", "ibkr_margin", "cfd"], default="futures")
    bk.add_argument("--spread", type=float, default=None, help="override the venue financing spread (annual)")
    bk.add_argument("--target-vol", type=float, default=0.06)
    r = sub.add_parser("record")
    r.add_argument("--symbols", nargs="+", default=["BTCUSDT", "ETHUSDT"])
    r.add_argument("--market", choices=["spot", "futures"], default="futures")
    r.add_argument("--levels", type=int, default=10)
    r.add_argument("--seconds", type=float, default=0.0)
    r.add_argument("--out", default="data/micro")
    m = sub.add_parser("mm")
    m.add_argument("--symbol", default="BTCUSDT")
    m.add_argument("--dir", default="data/micro")
    m.add_argument("--size", type=float, default=0.001)
    m.add_argument("--tick", type=float, default=0.1)
    m.add_argument("--maker-fee-bps", type=float, default=0.0)
    cp = sub.add_parser("crypto-paper", help="paper-trade the crypto-perp book on Hyperliquid data")
    cp.add_argument("--equity", type=float, default=100_000.0)
    cp.add_argument("--target-vol", type=float, default=0.10)
    cp.add_argument("--max-gross", type=float, default=3.0)
    cp.add_argument("--state", default="state/crypto_book")
    cp.add_argument("--cache", default="data/live_hl")
    cp.add_argument("--port", type=int, default=None, help="serve the local control API (needs APEX_CONTROL_TOKEN)")
    cp.add_argument("--once", action="store_true")
    args = ap.parse_args(raw_argv)
    if args.cmd == "app":
        from .app.server import main as app_main
        app_argv = []
        if args.port is not None:
            app_argv.extend(["--port", str(args.port)])
        if args.open:
            app_argv.append("--open")
        if args.no_health:
            app_argv.append("--no-health")
        return app_main(app_argv)
    if args.cmd == "fetch":
        return cmd_fetch(args)
    if args.cmd == "portfolio":
        return cmd_portfolio(args)
    if args.cmd == "breadth":
        return cmd_breadth(args)
    if args.cmd == "book":
        return cmd_book(args)
    if args.cmd == "record":
        return cmd_record(args)
    if args.cmd == "crypto-paper":
        return cmd_crypto_paper(args)
    if args.cmd == "mm":
        return cmd_mm(args)
    cfg = C.load(args.config)
    {"backtest": cmd_backtest, "wfo": cmd_wfo, "meta": cmd_meta, "research": cmd_research,
     "paper": cmd_paper, "live": cmd_live}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
