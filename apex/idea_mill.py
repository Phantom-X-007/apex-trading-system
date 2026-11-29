"""The idea mill: an uncensored model proposes strategy hypotheses, and nothing else.

It writes a queue in state/ideas. It runs no test, opens no holdout, changes no book and adds no trial. An idea becomes a trial only when it is
registered in docs/HL_EDGE.md and counted in FIRM_TRIALS, under the usual gates.

The brief goes to a third party, so it holds what has been tried and which data can be read: never a return, Sharpe, holdout, position, wallet or
key. A model that saw results would be fitting them. `--print-brief` shows exactly what is sent.

    python -m apex.idea_mill --print-brief
    python -m apex.idea_mill --per-lens 5           needs ABLITERATION_API_KEY
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from apex.desk.llm import AbliterationClient, LLMError

ROOT = Path(__file__).resolve().parent.parent
EDGE_LOG = ROOT / "docs" / "HL_EDGE.md"
OUT_DIR = ROOT / "state" / "ideas"
MAX_TOKENS = 32000     # hidden reasoning takes most of a reply, and a cut-off reply is an error rather than a partial list

REQUIRED = ("name", "mechanism", "counterparty", "signal", "inputs", "known_at", "universe", "horizon", "cost_estimate", "correlation_view", "falsifier")

# Each lens is one call, so the model is pushed apart instead of giving one list of its favourites.
LENSES = {
    "forced_flow": "Who must trade regardless of price: liquidations, vesting, index and vault rebalances, margin rules, treasury sales, tax and quarter-end dates.",
    "mechanism": "Rules of the venue as written: funding formulas, oracle construction, fee tiers, builder markets, listing and delisting rules, margin schedules. Earn from how the rule pays honest participants.",
    "cross_market": "Slow transmission between markets at daily or longer horizons: spot against perp, crypto against rates, dollars, equities, commodities, and stablecoin supply.",
    "behaviour": "Persistent human error: attention, narratives, anchoring, lottery demand, round numbers, and the habits of retail traders that survive being known.",
    "risk_premia": "Being paid for a risk others cannot hold: tail risk, illiquidity, venue risk, inventory, capital limits. State what the bad day looks like.",
    "contrarian": "What a backtest factory misses because of how it searches: slow signals, sparse events, odd data, interactions, and exits rather than entries.",
    "loopholes": "Gaps in written rules that a participant may lawfully use within the venue's terms: settlement and delivery of dated futures, index composition and reweighting, contract migrations and token swaps, airdrop and staking snapshots, redenominations, and rules that pay whoever does the dull job. Quote the rule. Not bugs, not anything the terms forbid.",
    "rule_bound_losers": "Losers bound by a written mandate: index funds, ETF creation baskets, treasury policies, foundations with published sale programmes, market makers with loan-and-option deals, and auto-deleveraging queues. Name the document that binds them.",
    "dated_events": "Sparse dated events across many coins: delisting notices, monitoring tags, contract changes, leverage and tick changes, funding interval changes, perp listing of an existing spot coin, depegs, chain halts and token migrations.",
    "cross_venue_structure": "Daily cross-sectional spreads between spot and perp, Binance and Hyperliquid, won and dollar markets, and dated future and perp, where a capital or transfer barrier keeps a gap open.",
    "position_life": "How a position's expected return decays with its age, and exits in general: when to leave a short, staggered holdings, stops that do or do not pay, and what time since entry says about remaining edge.",
    "execution": "Paying less to hold what is already held: maker entries for slow rebalances, which hour to trade, splitting, netting across sleeves, and when a resting order's adverse selection beats the fee saved. State the saving in basis points and how to measure it from a recorded tape.",
    "volatility": "Volatility as an asset, using only free data: Binance's BVOL indices, realised against implied, dated futures, and funding as a price of convexity. Hedged forms with a stated bad day. No venue that cannot be read.",
    "capital_use": "Making the same capital do more without more risk of ruin: idle collateral yield, margin offsets, sleeve timing that frees margin, and what to hold while waiting. Each must state how it fails in a venue outage.",
    "analogies": "Take a trade that pays in another market and find its true crypto form: merger arbitrage on fixed-ratio token mergers, index deletion, closed-end fund discounts, convertible arbitrage, sports betting's closing line, insurance underwriting, catastrophe bonds, commodity rolls, tax-lot and dividend capture. Say what the analogy is and exactly where it breaks.",
    "product_income": "Income from how a product pays and not from predicting price, hedged to flat: token airdrops to holders, launch pools, staking and lending yield against perp funding, liquid staking discounts, stablecoin yield spreads, rebates and maker programmes that are open to anyone. State eligibility, the lockup, and what happens if the hedge is lost.",
    "other_fields": "Forget finance papers on crypto. Borrow from fields that model crowds, queues and contagion: epidemiology, ecology, queueing theory, seismology's aftershock laws, power grids, traffic flow, auction theory. Name the law, what maps to what, and a rule that follows from it. Do not use funding, token supply, listings or exchange notices.",
    "market_structure_shape": "The shape of returns and not their level: how coins co-move and when that breaks, dispersion, lead and lag networks between coins, how shocks spread through a cluster, the order coins recover in, tail dependence, and how a coin's own distribution changes. Do not use funding, token supply, listings or exchange notices.",
    "propagation": "One principle, every form of it: when an informed or forced actor moves in one place, the move travels through whatever is linked to that place, and the links are slower than the move. Links: correlated coins, shared holders and vaults, shared collateral, a shared oracle or index, a shared venue or chain, a shared narrative or sector, a shared funding source, the same asset on another venue or in another asset class. Shocks: a skilled wallet or vault leaving, a liquidation cluster, a depeg, a delisting, a funding spike, an oracle gap, an outage, an unlock, a large ETF or stablecoin flow. For each idea name the shock, the link, the delay you expect and why it exists, and say whether it is a risk cut for what we hold or a trade in the lagging neighbour.",
    "strange_data": "Free data nobody here has used as a signal: dollars per trade across coins over weeks, contract metadata, order size limits, GitHub activity, Wikipedia edits as opposed to views, stablecoin supply by chain, and exchange maintenance notices.",
}

DATA = """Readable data, free:
- Binance archive for every perp, 2020 on: hourly bars, trade count, taker buy volume, funding, open interest, long/short ratios. Also spot.
- Hyperliquid: candles, funding, order book and trade tape recorded here since 2026, builder markets (stocks, indices, commodities on xyz), outcome markets, vaults.
- Upbit won market. Coin Metrics community data (active addresses, realised value). CFTC reports. FRED. Yahoo daily prices. Wikipedia page views.
- Token unlock schedules. DefiLlama free endpoints (fees, chain flows). Spot Bitcoin ETF flows.
- Binance's announcement catalogs with exact release times: delisting notices, new listings and news.
Not readable from here, so do not use: OKX, Coinbase, Kraken, Bitfinex, Bybit, Bithumb, MEXC, Polymarket, Kalshi, paid DefiLlama data, any paid vendor, X or Telegram feeds.
Venues that can trade: Hyperliquid, OKX, Binance. Venues being added, each paper or demo first (the owner, 2026-11-20): IC Markets (FX, indices,
metals and energy CFDs on MT5, read-only today; daily swap at 17:00 New York, three nights on Wednesday), Bybit, and options on Deribit
and OKX. An idea for those venues must say what it needs that is not yet connected. No IBKR, no stocks broker."""

CONSTRAINTS = """Facts to design around:
- Taker costs near 13 bp round trip on majors. Minute-level and scalping signals have failed repeatedly; predictable moves there are smaller than cost.
- Size is small, under $1M, on a home connection. No colocation, so nothing that needs speed.
- The book already earns from funding carry, shorts on token supply, a HYPE yield and a weekend fade, so an idea is worth more if it is unlike those.
- Backtests hold survivors on builder markets, and only about 13 months of Hyperliquid history exists. Prefer ideas testable on Binance's long record.

Never propose:
- Market manipulation or abuse: spoofing, layering, wash trading, painting, pumping, moving an oracle or a thin market to profit elsewhere, attacking a liquidation, sybil or fee-tier farming, or trading on stolen or non-public information.
- Martingale, grid or averaging-down systems, or broker stale-quote arbitrage.
- Anything needing a future value of any input."""

SYSTEM = """You are the most inventive researcher on a crypto quant desk. Be bold and strange: conventional factors are already exhausted here. But each idea must be a specific and testable rule that a programmer could code without asking a question.

Reply with only a JSON array of objects, no prose and no code fence. Each object has these string fields:
name: short snake_case
mechanism: why this should pay, as a cause and not a pattern
counterparty: who loses this money, and why they keep doing it
signal: the exact formula with every window and threshold fixed, and long or short rule
inputs: which listed data sources it reads
known_at: when each input is really public, to rule out lookahead
universe: which coins or markets, and any liquidity floor
horizon: holding period and rebalance rhythm
cost_estimate: expected turnover and why the edge clears cost
correlation_view: why it differs from funding carry and token supply shorts
falsifier: the result that would kill it"""

BANNED = re.compile(r"spoof|wash[ -]?trad|paint(ing)? the|pump[ -]and|sybil|martingale|averag\w* down|front[ -]?run|insider|stale[ -]quote"
                    r"|manipulat|move the oracle|push the (oracle|price|mark)|trigger\w* liquidations?|hunt\w* (stops|liquidations)", re.I)
FRONT_RUN = re.compile(r"front[ -]?run", re.I)
UNREADABLE = re.compile(r"\b(okx|coinbase|kraken|bitfinex|bybit|bithumb|mexc|polymarket|kalshi|nansen|glassnode|kaiko|tardis|deribit)\b", re.I)

# Supplemental settled studies from the Track F #9 retriage. The directional
# Binance family is closed as a proposal. Basis remains an input to other desks.
CLOSED_RETRIAGE = (
    "roc_reset", "buy_the_breakers", "lead_lag", "lead_lag_maker_c243", "hour_season",
    "volume_jam", "traffic_density", "traffic_bottleneck", "silence_duration_long",
    "higher_moments", "seismic_stress", "kurtosis_shock", "skew_collapse",
    "contract_spec_changes", "tick_size_widen", "tick_step_signal", "tick_vol_ratio",
    "contract_basis_drift", "contract_spec_fade", "quote_swap", "trading_fee_hike",
    "delist_last_minutes", "delisting_liquidation_recovery", "aftershock_decay", "omori_tail", "omori_decay",
    "binance_spot_basis", "directional_binance_spot_basis", "basis_flip_signal", "spot_perp_depth",
)

# Track F #9 routes, including the queued names listed under each family.
TARGET_FAMILIES = {
    ("H13", "DESK_10_FLOW_DETECTIVE"): ("kimchi_arb_upbit", "upbit_premium_revert", "korea_night_isolation",
        "krw_parity_spread", "upbit_settle", "basis_vol_regime", "listing_kimchi_delay", "upbit_q4_tax"),
    ("R2", "DESK_06_RATE"): ("product_yield_hedged", "stable_earn_hedge", "supply_yield_spike",
        "launchpool_hedge", "lp_staking_yield", "rate_arb"),
    ("H10", "DESK_10_FLOW_DETECTIVE"): ("delist_basis_binance", "delist_basis_drift", "spot_delist_spread",
        "delist_spot_drift", "future_delist_convergence", "delist_peers"),
    ("I2", "DESK_10_FLOW_DETECTIVE"): ("stable_peg", "stable_spread_hedge", "stable_gap", "stable_basis_roll",
        "staked_discount", "staked_premium", "depeg_with_redemption"),
    ("H15", "DESK_10_FLOW_DETECTIVE"): ("token_migration", "token_swap_arb", "contract_swap_basis",
        "okx_binance_gap", "binance_okx_fade"),
    ("S3", "DESK_08_SESSION"): ("cme_settlement", "cme_settlement_convergence", "crypto_sessions"),
    ("O2", "DESK_05_LIQ_ORACLE"): ("round_numbers", "round_number_trap", "round_anchor_fade",
        "round_oi_revert", "market_cap_rounding", "cascade_follow"),
    ("MT5_DEMO", "DESK_08_SESSION"): ("cfd_triple_swap", "ic_swap_wed", "mt5_demo"),
}

# llm_desk imports this module for its provider key in the fund tick. Keep that
# shared entry point free of the research-only guard by running the guard in a
# separate interpreter. Only proposal fields or the public routing brief cross
# the process boundary. The worker never invokes a provider or an order path.
_GUARD_WORKER = """
import json
import sys
from apex import idea_generator_guard as guard

request = json.load(sys.stdin)
if request["mode"] == "brief":
    result = {
        "closed": [name for study in guard.CLOSED_STUDIES for name in (study.study_id, *study.aliases)],
        "desks": [desk.name for desk in guard.MASTER_STRATEGY_DESKS],
        "levers": sorted(guard.PUSH_FURTHER_LEVERS),
    }
else:
    fields = request["fields"]
    raw = fields.get("push_further")
    try:
        fields["push_further"] = guard.PushFurtherJustification(**raw) if raw is not None else None
        decision = guard.evaluate_proposal(guard.ResearchProposal(**fields),
                                           extra_closed_names=request["extra_closed_names"])
        result = decision.to_dict()
    except (ValueError, TypeError):
        result = {"error": "invalid guard fields or Push-Further justification"}
json.dump(result, sys.stdout, ensure_ascii=True)
"""


def _run_guard(request: dict) -> dict:
    try:
        worker = subprocess.run([sys.executable, "-c", _GUARD_WORKER], cwd=ROOT, input=json.dumps(request),
                                capture_output=True, text=True, encoding="utf-8", timeout=15, check=True)
        return json.loads(worker.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise ValueError("closed-study guard unavailable") from None


@lru_cache(maxsize=1)
def _guard_brief() -> str:
    info = _run_guard({"mode": "brief"})
    closed = sorted({name for name in (*CLOSED_RETRIAGE, *info["closed"])
                     if not re.search(r"sharpe|holdout|abliteration", name, re.I)})
    desks = ", ".join(info["desks"])
    targets = ", ".join(f"{names[0]} to {target}" for (target, _), names in TARGET_FAMILIES.items())
    return (f"Target a Master Strategy desk: {desks}. Specific routes: {targets}.\n"
            f"Closed studies and aliases: {', '.join(closed)}. A distinct follow-up requires a push_further "
            "object with lever, distinct_delta and unopened_data_plan. Allowed levers: "
            f"{', '.join(info['levers'])}.")


def tried_names(log_text: str) -> list[str]:
    """Every registered cluster's name, with no result attached. A backticked name on a line about a cluster, or in a results table's first column."""
    names: set[str] = set()
    for line in log_text.splitlines():
        if "luster" in line or line.startswith("| `"):
            names.update(re.findall(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+|[a-z]{4,})`", line))
    return sorted(names)


def build_brief(lens: str, per_lens: int, tried: Iterable[str], notes: str = "") -> str:
    desk = f"Desk notes:\n{notes}\n\n" if notes else ""
    return (f"Lens for this batch: {LENSES[lens]}\n\nPropose {per_lens} ideas.\n\n{DATA}\n\n{CONSTRAINTS}\n\n{desk}"
            f"Already registered here, so do not repeat these or light variations of them:\n{', '.join(tried)}\n\n"
            "Also already tried and failed: ICT and smart money concepts, pyramiding, minute-level deep learning, positioning from open interest and long/short ratios, sector momentum, hash ribbon, fear and greed timing.\n\n"
            + _guard_brief())


def parse_ideas(text: str) -> list[dict]:
    """The JSON array in a reply. Raises ValueError when there is none: a bad reply is reported, never repaired by guessing."""
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        raise ValueError("no JSON array in reply")
    data = json.loads(text[start:end + 1])
    if not isinstance(data, list):
        raise ValueError("reply was not an array")
    return [d for d in data if isinstance(d, dict)]


def _tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9]+", name.lower()) if t}


def _screen(idea: dict, tried: Iterable[str]) -> tuple[list[str], dict]:
    fields = {f: str(idea[f]).strip() if idea.get(f) is not None else "" for f in REQUIRED}
    why = [f"missing {f}" for f, value in fields.items() if not value]
    body = " ".join(fields.values())
    # Others front-running is a mechanism to describe. Only our own signal doing it is banned.
    hit = BANNED.search(FRONT_RUN.sub(" ", body)) or FRONT_RUN.search(str(idea.get("signal", "")))
    if hit:
        why.append(f"prohibited: {hit.group(0)}")
    src = UNREADABLE.search(" ".join(str(idea.get(f, "")) for f in ("inputs", "signal", "universe")))
    if src:
        why.append(f"unreadable source: {src.group(0)}")
    mine = _tokens(fields["name"])
    for t in tried:
        other = _tokens(t)
        if mine and other and len(mine & other) / len(mine | other) >= 0.6:
            why.append(f"repeats {t}")
            break
    if any(not value for value in fields.values()):
        return why, {}

    slug = "_".join(re.findall(r"[a-z0-9]+", fields["name"].lower()))
    target, desk = next((route for route, names in TARGET_FAMILIES.items()
                         if any(f"_{name}_" in f"_{slug}_" for name in names)), (None, None))
    try:
        decision = _run_guard({"mode": "screen", "extra_closed_names": CLOSED_RETRIAGE, "fields": {
            "name": fields["name"], "mechanism": fields["mechanism"], "signal": fields["signal"],
            "universe": fields["universe"], "venue": str(idea.get("venue") or fields["inputs"]),
            "horizon": fields["horizon"], "cost_model": fields["cost_estimate"],
            "requested_desk_id": desk, "push_further": idea.get("push_further"),
        }})
    except ValueError as exc:
        return why + [str(exc)], {}
    if "error" in decision:
        return why + [decision["error"]], {}
    if not decision["accepted"]:
        why.append(f"{decision['verdict_code']}: {decision['reason']}")
    desk = decision["desk_id"]
    target = target or {
        "DESK_05_LIQ_ORACLE": "O2", "DESK_06_RATE": "R2",
        "DESK_08_SESSION": "S3", "DESK_09_WEATHER": "I2",
    }.get(desk, desk)
    return why, {"target_desk": target, "desk_id": desk,
                 "guard_verdict": decision["verdict_code"], "next_prereg_file": decision["next_prereg_file"]}


def screen(idea: dict, tried: Iterable[str]) -> list[str]:
    """Why an idea cannot enter the queue, empty if it passes the form and registry checks."""
    return _screen(idea, tried)[0]


def run_lens(client, lens: str, per_lens: int, tried: list[str], notes: str = "") -> dict:
    try:
        reply = client.complete(SYSTEM, build_brief(lens, per_lens, tried, notes))
        ideas = parse_ideas(reply.text)
    except (LLMError, ValueError) as e:
        return {"lens": lens, "error": str(e)[:300], "ideas": [], "usage": {}}
    return {"lens": lens, "ideas": ideas, "usage": reply.usage, "model": reply.model}


def mill(client, per_lens: int = 5, lenses: Iterable[str] = LENSES, workers: int = 3, tried: list[str] | None = None, notes: str = "") -> dict:
    tried = tried_names(EDGE_LOG.read_text(encoding="utf-8")) if tried is None else tried
    with ThreadPoolExecutor(max_workers=workers) as ex:
        batches = list(ex.map(lambda lens: run_lens(client, lens, per_lens, tried, notes), list(lenses)))
    queue, rejected, seen = [], [], list(tried)
    for b in batches:
        for idea in b["ideas"]:
            why, tags = _screen(idea, seen)
            row = {**idea, **tags, "lens": b["lens"]}
            if why:
                rejected.append({**row, "why": why})
            else:
                queue.append(row)
                seen.append(str(idea["name"]))     # one batch cannot fill the queue with one idea twice
    tokens = sum(int(b["usage"].get("total_tokens", 0) or 0) for b in batches)
    return {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "status": "unregistered, not trials", "total_tokens": tokens,
            "errors": {b["lens"]: b["error"] for b in batches if b.get("error")}, "queue": queue, "rejected": rejected}


ATTACK_SYSTEM = """You are the hostile reviewer on a crypto quant desk. Your bonus depends on killing bad ideas before they waste a test. For each idea look for lookahead, data that cannot really be had, a hidden restatement of momentum, low volatility, funding carry or token supply, costs that eat the edge, too few independent events, and a story with no real loser.

Reply with only a JSON array, one object per idea, no prose and no code fence:
name: exactly as given
fatal_flaw: the strongest reason it fails, specific to this idea
restates: which known factor it hides, or "none"
events_per_year: your estimate of independent bets a year
survival: integer 0 to 10, where 5 means coin flip that it deserves a test
repair: the one change that would most improve it, or "none" """

BREED_SYSTEM = SYSTEM.replace("You are the most inventive researcher on a crypto quant desk.",
                              "You are the most inventive researcher on a crypto quant desk, working from reviewed ideas. Combine mechanisms from different ideas, fix what the reviewers attacked, or follow a reviewer's note somewhere new. Do not return an idea unchanged.")


def attack(client, ideas: list[dict], batch: int = 8, workers: int = 3) -> tuple[dict, int, list[str]]:
    """The reviewer's verdict by idea name, tokens used, and errors. The score only orders reading: a model's opinion cannot pass or kill an idea."""
    names = {str(i.get("name")) for i in ideas}

    def one(chunk):
        try:
            r = client.complete(ATTACK_SYSTEM, json.dumps(chunk, ensure_ascii=False))
            return parse_ideas(r.text), int(r.usage.get("total_tokens", 0) or 0), None
        except (LLMError, ValueError) as e:
            return [], 0, str(e)[:300]

    chunks = [ideas[i:i + batch] for i in range(0, len(ideas), batch)]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(one, chunks))
    verdicts: dict[str, dict] = {}
    for rows, _, _ in results:
        for v in rows:
            if str(v.get("name")) in names:      # a name it invented is dropped
                try:
                    v["survival"] = max(0, min(10, int(v.get("survival", 0))))
                except (TypeError, ValueError):
                    v["survival"] = 0
                verdicts[str(v["name"])] = v
    return verdicts, sum(r[1] for r in results), [r[2] for r in results if r[2]]


def breed(client, reviewed: list[dict], n: int, notes: str, tried: list[str]) -> tuple[list[dict], int, str | None]:
    """New ideas from reviewed ones and a human or Claude's notes. `notes` is sent as written, so it must hold no results."""
    user = (f"Propose {n} new ideas.\n\n{DATA}\n\n{CONSTRAINTS}\n\nReviewed ideas:\n{json.dumps(reviewed, ensure_ascii=False)}\n\n"
            f"Desk notes:\n{notes or 'none'}\n\nAlready registered, do not repeat:\n{', '.join(tried)}\n\n"
            + _guard_brief())
    try:
        r = client.complete(BREED_SYSTEM, user)
        return parse_ideas(r.text), int(r.usage.get("total_tokens", 0) or 0), None
    except (LLMError, ValueError) as e:
        return [], 0, str(e)[:300]


def tandem(client, start: dict, n_breed: int = 15, notes: str = "", top: int = 12, tried: list[str] | None = None) -> dict:
    """Attack a queue, breed from its best, attack the offspring. Returns the whole queue ordered for reading, highest reviewer score first."""
    tried = tried_names(EDGE_LOG.read_text(encoding="utf-8")) if tried is None else tried
    queue, rejected = [], list(start.get("rejected", []))
    seen = list(tried)
    for old in start["queue"]:
        why, tags = _screen(old, seen)
        if why:
            rejected.append({**old, **tags, "why": why})
        else:
            queue.append({**old, **tags})
            seen.append(str(old["name"]))
    verdicts, tokens, errors = attack(client, queue)
    for q in queue:
        q["review"] = verdicts.get(str(q.get("name")))
    ranked = sorted(queue, key=lambda q: -(q["review"] or {}).get("survival", -1))
    if n_breed > 0:
        kids, t, err = breed(client, ranked[:top], n_breed, notes, tried)
        tokens += t
        errors += [err] if err else []
        fresh = []
        for k in kids:
            why, tags = _screen(k, seen)
            if why:
                rejected.append({**k, **tags, "lens": "breed", "why": why})
            else:
                fresh.append({**k, **tags, "lens": "breed"})
                seen.append(str(k["name"]))
        kv, t, errs = attack(client, fresh)
        tokens += t
        errors += errs
        for k in fresh:
            k["review"] = kv.get(str(k.get("name")))
        ranked = sorted(queue + fresh, key=lambda q: -(q["review"] or {}).get("survival", -1))
    return {"created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "status": "unregistered, not trials",
            "total_tokens": int(start.get("total_tokens", 0)) + tokens, "errors": {**start.get("errors", {}), **({"tandem": errors} if errors else {})},
            "queue": ranked, "rejected": rejected}


KEY_FILE = ROOT / "state" / "app" / "abliteration.key"     # gitignored (state/); the owner's key for runs the app starts, 2026-11-20


def _key() -> str:
    """ABLITERATION_API_KEY, or the key file the owner gave for runs started from the Control Center, whose process has no such variable."""
    k = os.environ.get("ABLITERATION_API_KEY", "").strip()
    if not k and KEY_FILE.exists():
        k = KEY_FILE.read_text(encoding="utf-8-sig").strip()   # a file saved by PowerShell starts with a BOM
    return k


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--per-lens", type=int, default=5)
    ap.add_argument("--lens", action="append", choices=sorted(LENSES), help="repeat for several; all if omitted")
    ap.add_argument("--print-brief", action="store_true", help="show what would be sent and send nothing")
    ap.add_argument("--from", dest="start", type=Path, help="a saved queue to attack and breed, instead of generating")
    ap.add_argument("--notes", type=Path, help="desk notes for breeding; sent as written, so no results")
    ap.add_argument("--breed", type=int, default=15, help="new ideas to breed with --from")
    a = ap.parse_args(argv)
    if a.start:
        key = _key()
        if not key:
            print("ABLITERATION_API_KEY is not set", file=sys.stderr)
            return 2
        notes = a.notes.read_text(encoding="utf-8") if a.notes else ""
        out = tandem(AbliterationClient(key, max_tokens=MAX_TOKENS), json.loads(a.start.read_text(encoding="utf-8")), a.breed, notes)
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUT_DIR / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}_tandem.json"
        path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"{len(out['queue'])} queued, {len(out['rejected'])} rejected, {out['total_tokens']} tokens, errors: {out['errors'] or 'none'}\n{path}")
        return 0 if out["queue"] else 1
    lenses = a.lens or list(LENSES)
    if a.print_brief:
        print(SYSTEM, "\n\n", build_brief(lenses[0], a.per_lens, tried_names(EDGE_LOG.read_text(encoding="utf-8"))))
        return 0
    key = _key()
    if not key:
        print("ABLITERATION_API_KEY is not set", file=sys.stderr)
        return 2
    notes = a.notes.read_text(encoding="utf-8") if a.notes else ""
    out = mill(AbliterationClient(key, max_tokens=MAX_TOKENS), a.per_lens, lenses, notes=notes)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{len(out['queue'])} queued, {len(out['rejected'])} rejected, {out['total_tokens']} tokens, errors: {out['errors'] or 'none'}\n{path}")
    return 0 if out["queue"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
