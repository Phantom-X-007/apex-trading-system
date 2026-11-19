"""Portfolio: the accounts APEX runs or watches, and an allocation builder over the strategies' forward records (HL_EDGE section 86).

Accounts (state/portfolio/accounts.json): each has a venue (testnet or mainnet), an address, the stack it runs and a capital cap.
The testnet account and the mainnet pilot are always listed; others the owner adds are monitored (read from the exchange, no
orders). Trading a further account needs its own registration and the owner's approval, as the mainnet pilot did.

The builder sends each strategy's daily net returns; the page does the arithmetic so every change is instant. Nothing it shows
trades: a saved plan is a record of the owner's intent, to be registered before any account runs it.
"""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Dict, List, Optional

from . import data as D
from . import trading as T

DIR = D.STATE / "portfolio"
VARIANT_PREFIX = ("full_stack", "multi_", "pm_core", "stack_guard", "core_turbo", "carry_lever")


def _load(name: str) -> dict:
    return D.jload(DIR / name)


def _save(name: str, v: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = DIR / (name + ".tmp")
    tmp.write_text(json.dumps(v, indent=1), encoding="utf-8")
    os.replace(tmp, DIR / name)


def accounts() -> List[dict]:
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip() or None
    base = [{"id": "testnet", "name": "Testnet account", "venue": "testnet", "address": D.testnet_address(), "stack": tn, "cap_usd": None,
             "status": "live", "fixed": True, "note": "Hyperliquid's practice exchange, demo funds"}]
    try:
        from apex.live import mainnet as mn
        cfg = mn.config()
        base.append({"id": "mainnet", "name": "Mainnet pilot", "venue": "mainnet", "address": (cfg.get("address") or "").strip() or None,
                     "stack": cfg.get("runner"), "cap_usd": cfg.get("cap_usd"), "status": "armed" if mn.armed() else ("ready" if cfg.get("address") else "not connected"),
                     "fixed": True, "note": "real money, owner-approved shares"})
    except Exception:
        pass
    return base + [{**a, "fixed": False} for a in _load("accounts.json").get("accounts") or []]


def add_account(name: str, venue: str, address: str, stack: str, cap: Optional[float]) -> dict:
    name = " ".join(str(name or "").split())[:40]
    address = str(address or "").strip()
    if not name:
        raise ValueError("give the account a name")
    if venue not in ("testnet", "mainnet"):
        raise ValueError("venue is testnet or mainnet")
    if not (address.startswith("0x") and len(address) == 42):
        raise ValueError("the address is the account's 0x… address (42 characters)")
    cur = _load("accounts.json").get("accounts") or []
    if any(a.get("address", "").lower() == address.lower() and a.get("venue") == venue for a in cur):
        raise ValueError("that account is already listed")
    a = {"id": secrets.token_hex(3), "name": name, "venue": venue, "address": address, "stack": stack or None,
         "cap_usd": float(cap) if cap else None, "status": "monitored", "created": D.iso_now(),
         "note": "read from the exchange only; trading it needs its own registration and your approval"}
    _save("accounts.json", {"accounts": cur + [a]})
    return a


def remove_account(aid: str) -> dict:
    cur = _load("accounts.json").get("accounts") or []
    keep = [a for a in cur if a.get("id") != aid]
    if len(keep) == len(cur):
        raise KeyError(f"no account {aid!r}")
    _save("accounts.json", {"accounts": keep})
    return {"removed": aid}


def account_views() -> List[dict]:
    out = []
    for a in accounts():
        v = {**a, "address_short": (a["address"][:6] + "…" + a["address"][-4:]) if a.get("address") else None}
        v.pop("address", None)
        if a.get("address"):
            try:
                L = T.live_account(a["address"], testnet=a["venue"] == "testnet", label=a["name"])
                tr = L.get("stats") or {}
                v.update(ok=L.get("ok"), error=L.get("error"), equity=L.get("equity"), upnl=L.get("upnl"), open=len(L["open"]) if L.get("open") is not None else None,
                         net=tr.get("total_pnl") if tr.get("total_pnl") is not None else tr.get("net_realized"), win_rate=tr.get("win_rate"), closed=tr.get("closed"), since=L.get("track_since"),
                         history=((L.get("history") or {}).get("perpWeek" if a["venue"] == "testnet" else "week") or {}).get("value", [])[-80:])
            except Exception as e:
                v.update(ok=False, error=f"{type(e).__name__}")
        out.append(v)
    return out


def returns() -> dict:
    """Each strategy's daily net returns on a shared date axis, with what the page needs to label and group them."""
    def build():
        try:
            import pandas as pd
        except ImportError:
            return {"dates": [], "series": {}}
        cols = {}
        for folder in (D.STATE / "fund" / "hl_shadow", D.STATE / "fund" / "statarb_shadow"):
            for p in sorted(folder.glob("*_daily.parquet")):
                name = p.name[: -len("_daily.parquet")]
                try:
                    df = pd.read_parquet(p)
                    col = "net" if "net" in df.columns else df.select_dtypes("number").columns[0]
                    r = df[col].astype(float)
                    r.index = pd.to_datetime(df.index if not isinstance(df.index, pd.RangeIndex) else df.get("date", df.index)).normalize()
                    r = r[~r.index.duplicated(keep="last")].dropna()
                except Exception:
                    continue
                if len(r) >= 3 and r.abs().sum() > 0:
                    cols[name] = r
        if not cols:
            return {"dates": [], "series": {}}
        m = pd.DataFrame(cols).sort_index()
        alias = {"carry": "binance_carry", "trend": "ts_trend"}          # the scorer's file names, as the rest of the app names them
        m = m.rename(columns=alias)
        rows = D.strategies().get("rows") or {}
        meta = {}
        for n in m.columns:
            r = rows.get(n) or {}
            meta[n] = {"kind": r.get("kind") or ("Combined" if n.startswith(VARIANT_PREFIX) else "Strategy"), "tested": r.get("tested"),
                       "variant": n.startswith(VARIANT_PREFIX) or r.get("kind") == "Combined", "what": (r.get("what") or "")[:160]}
        return {"dates": [d.strftime("%Y-%m-%d") for d in m.index],
                "series": {n: [None if v != v else round(float(v), 8) for v in m[n].tolist()] for n in m.columns}, "meta": meta}
    return D.CACHE.get("portfolio:returns", 300, build)


def plans() -> List[dict]:
    return _load("plans.json").get("plans") or []


def save_plan(plan: dict) -> dict:
    name = " ".join(str(plan.get("name") or "").split())[:50] or "Plan"
    w = {str(k): float(v) for k, v in (plan.get("weights") or {}).items() if float(v) > 0}
    if not w:
        raise ValueError("a plan needs at least one strategy with a share above zero")
    p = {"id": secrets.token_hex(3), "name": name, "capital": float(plan.get("capital") or 0), "method": str(plan.get("method") or ""),
         "weights": w, "stats": plan.get("stats") or {}, "created": D.iso_now(), "status": "draft: register before any account runs it"}
    cur = plans()
    _save("plans.json", {"plans": (cur + [p])[-30:]})
    return p


def remove_plan(pid: str) -> dict:
    cur = plans()
    keep = [p for p in cur if p.get("id") != pid]
    if len(keep) == len(cur):
        raise KeyError(f"no plan {pid!r}")
    _save("plans.json", {"plans": keep})
    return {"removed": pid}


def live_stack() -> Dict[str, float]:
    """The stack the testnet runs now, as shares of the strategies that have a daily record, for the builder's "The live stack"."""
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip() or "stack_combo"
    st = next((x for x in D.strategies().get("stacks") or [] if x.get("name") == tn), None) or {}
    shares = {k: float((v or {}).get("share") or 0) for k, v in (st.get("shares") or {}).items()}
    if not shares:                                            # a fixed stack: each part at one share
        shares = {p: 1.0 for p in st.get("parts") or []}
    if "binance_carry" in shares and "hype_carry" in shares:    # the carry and its hedge trade as hl_core in the records
        shares.setdefault("hl_core", shares["binance_carry"])
    return {k: v for k, v in shares.items() if v > 0}


def page() -> dict:
    stacks = [s[0] for s in getattr(D, "STACKS", [])]
    tn = (D.text(D.TESTNET / "runner.txt") or "").strip() or "stack_combo"
    return {"accounts": account_views(), "returns": returns(), "plans": plans(), "stacks": stacks, "live_stack": live_stack(), "live_stack_name": tn}
