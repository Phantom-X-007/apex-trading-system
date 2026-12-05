"""The pair executor's I/O around the pure engine: journal, replay, venue reads, reconcile, kill switches, the pass loop, status.

Durability (docs/design/bn_hl_pair_executor.md section 5). journal.jsonl is the source of truth and is append-only:
  {"k": "baseline"} holdings before the first trade   {"k": "clip"} a clip begins      {"k": "intent"} fsync'd BEFORE the send
  {"k": "outcome"} fsync'd after an established answer {"k": "clip_end"}                {"k": "event"} BROKEN, reconcile, ...
replay() rebuilds every pair from it through the same engine.apply_* functions the live pass uses, so a crash anywhere leaves a state
the next start reconstructs exactly; an intent without an outcome is looked up by client id, never resent. status.json is a view.

Kill switches in the state folder: HALT (no openings; an unhedged clip is unwound), FLATTEN (every target 0, held while the file exists).
REBASELINE (the owner's answer to a reconcile mismatch): with nothing pending and no clip open, what the venues hold beyond the book's own
pair becomes the new baseline (foreign, never traded), the file is removed, and openings may resume.

Books between a clip's lead and its hedge (_refresh_after, the naked-leg window). Both venues' books are taken from the live WebSocket
cache (ws_book_cache.BookCache: zero round trips) when it holds a fresh, in-order book. A venue the cache misses (feed down, stale, never
seen) is read over REST: one venue alone inline, both at once in parallel on a two-thread pool, so the window costs at most one REST round
trip instead of the old Binance-then-Hyperliquid pair. The hedge venue is always asked first. A read that fails keeps the old book, which
ages out of freshness and so can price no order (engine.fresh): the hedge waits, it is never priced off a stale book.
RunConfig.ws_books / ws_orders turn the WS book feeds and the Binance WS API order path on (off by default: REST as before).
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from apex import fsutil
from apex.fund import carry_forward_book as cfb
from apex.live import host_stamp, inflight

from . import engine as E
from . import gate
from . import ws_book_cache as W

JOURNAL, STATUS, CONFIG = "journal.jsonl", "status.json", "config.json"
HALT, FLATTEN, REBASELINE, ARMED = "HALT", "FLATTEN", "REBASELINE", "ARMED"
VENUE_CLAMP = "BOOT_DRIFT_CLAMP"                 # event: after boot drift the venue's legs replace the journal's (live_runner.venue_clamp)
CLAMP_SEQ_GAP = 1_000_000_000                    # a clamp's seq jump past a lost backlog: a pass starts at most 3 x max_orders_per_pass
                                                 # clips (18 at the default), so reaching it takes ~35 years of 20 s passes journal-less
CARRY_STATE = Path("state/paper/carry_book/book_state.json")

_POOL: Dict[str, Any] = {"pool": None}
_POOL_LOCK = threading.Lock()


def refresh_pool() -> ThreadPoolExecutor:
    """The process's two-thread pool for parallel REST book reads (one per venue). Created once, reused by every executor."""
    with _POOL_LOCK:
        if _POOL["pool"] is None:
            _POOL["pool"] = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pair-book-refresh")
        return _POOL["pool"]


@dataclass(frozen=True)
class CoinSpec:
    coin: str
    bn_symbol: str
    bn_base: str


def specs_for(coins: Sequence[str]) -> Dict[str, CoinSpec]:
    return {c: CoinSpec(c, f"{c}USDT", c) for c in coins}


@dataclass(frozen=True)
class RunConfig:
    coins: Tuple[str, ...] = tuple(cfb.PARAMS["universe"]["CC_BX"])
    carry_scale: Decimal = Decimal("0.01")
    max_target_age_h: Decimal = Decimal("3")
    fx_fixed: Optional[Decimal] = None               # testnet only: a fixed USDCUSDT when the testnet lists no such pair
    fx_band: Tuple[Decimal, Decimal] = (Decimal("0.95"), Decimal("1.05"))
    fx_max_jump_bp: Decimal = Decimal("50")
    max_fx_age_ms: int = 10000
    max_clock_offset_ms: int = 2000
    time_sync_every_s: int = 300
    open_orders_every_s: int = 60
    pass_interval_s: int = 20
    inline_lookup_tries: int = 4
    inline_lookup_wait_s: Decimal = Decimal("2")
    lock_stale_ms: int = 120000
    rules_every_s: int = 3600
    ws_books: bool = False                           # Binance depth20/bookTicker + HL l2Book over WS into the book cache
    ws_orders: bool = False                          # Binance IOCs over the WS API (order.place), REST as the fallback
    parallel_refresh: bool = True                    # both venues missed by the cache: read them over REST at once

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "RunConfig":
        base, kw = cls(), {}
        for k, v in raw.items():
            if not hasattr(base, k):
                raise ValueError(f"unknown run config key {k!r}")
            cur = getattr(base, k)
            if k == "coins":
                kw[k] = tuple(str(c) for c in v)
            elif k == "fx_band":
                kw[k] = (E.D(v[0]), E.D(v[1]))
            elif isinstance(cur, Decimal) or k == "fx_fixed":
                kw[k] = None if v is None else E.D(v)
            elif isinstance(cur, bool):
                if not isinstance(v, bool):
                    raise ValueError(f"run config {k} must be true or false")
                kw[k] = v
            elif isinstance(cur, int):
                if isinstance(v, bool) or not isinstance(v, int):
                    raise ValueError(f"run config {k} must be an integer")
                kw[k] = v
        return replace(base, **kw)


# The testnets' books are thin and unrelated to each other (and to mainnet): the basis check is off and spreads are wide there, and
# sizes are small. Used when the testnet state folder has no config.json. Production has no defaults of this kind (check_caps).
TESTNET_ENGINE = {"max_entry_abs_basis_bp": None, "max_spread_bp": "200", "clip_usdc": "50", "min_clip_usdc": "15",
                  "pair_cap_usdc": "300", "total_cap_usdc": "600", "max_pairs": 2}


def load_config(path: Path, env: str = gate.TESTNET) -> Tuple[E.Config, RunConfig]:
    if not path.exists():
        return (E.Config.from_json(TESTNET_ENGINE) if env == gate.TESTNET else E.Config()), RunConfig()
    raw = json.loads(path.read_text(encoding="utf-8"))
    return E.Config.from_json(raw.get("engine") or {}), RunConfig.from_json(raw.get("run") or {})


def check_caps(cfg: E.Config, grant: Optional[gate.Grant]) -> None:
    hard = gate.TESTNET_HARD_CAP_USDC if cfg.env == gate.TESTNET else gate.PRODUCTION_HARD_CAP_USDC
    if not (Decimal(0) < cfg.clip_usdc <= cfg.pair_cap_usdc <= cfg.total_cap_usdc <= hard):
        raise gate.GateRefused(f"caps must satisfy 0 < clip_usdc <= pair_cap_usdc <= total_cap_usdc <= {hard}")
    if cfg.env == gate.PRODUCTION:
        if grant is None:
            raise gate.GateRefused("production caps need the owner's grant")
        if not grant.reduce_only and (cfg.total_cap_usdc > grant.cap_usdc or cfg.pair_cap_usdc > grant.pair_cap_usdc):
            raise gate.GateRefused("config caps above the owner's ARMED caps")
        if cfg.max_entry_abs_basis_bp is None or cfg.max_spread_bp is None:
            raise gate.GateRefused("production keeps the basis and spread checks on")
        if cfg.max_venue_margin_frac is None or not Decimal(0) < cfg.max_venue_margin_frac <= gate.MAX_VENUE_MARGIN_FRAC:
            raise gate.GateRefused(f"production keeps each venue's margin at or under {gate.MAX_VENUE_MARGIN_FRAC} (max_venue_margin_frac)")
        if cfg.hl_funding_stop_h is None or not Decimal(0) < cfg.hl_funding_stop_h <= gate.HL_FUNDING_STOP_PER_H:
            raise gate.GateRefused(f"production keeps the HL funding stop at or under {gate.HL_FUNDING_STOP_PER_H} an hour (hl_funding_stop_h)")
        lev = cfg.max_portfolio_leverage
        if lev is not None and (not isinstance(lev, Decimal) or not lev.is_finite() or not Decimal(0) < lev <= gate.MAX_PORTFOLIO_LEVERAGE):
            raise gate.GateRefused(f"production keeps the book's gross at or under {gate.MAX_PORTFOLIO_LEVERAGE}x its equity "
                                   "(max_portfolio_leverage)")
        ref = E.Config()
        if (cfg.liq_amber_sigma < ref.liq_amber_sigma or cfg.liq_red_sigma < ref.liq_red_sigma or cfg.liq_black_sigma < ref.liq_black_sigma
                or not cfg.liq_black_sigma < cfg.liq_red_sigma < cfg.liq_amber_sigma):
            raise gate.GateRefused("production keeps the GREEN/AMBER/RED/BLACK margin defense at 4/3/2 sigma or tighter, in that order")


# ------------------------------------------------------------------------------------------------ journal and replay
class Journal:
    def __init__(self, path: Path):
        self.path = Path(path)

    def append(self, rec: Mapping[str, Any], sync: bool = True) -> None:
        """Raises OSError when it cannot be written: the caller then sends nothing. Every row carries the machine that wrote it
        (host_stamp: host, boot_id; none on a shared or empty host id), so a journal copied to another machine is not that machine's
        to cancel (w60_wiring_providers.jsonl_ids). Replay reads named keys only, so stamped and older unstamped rows replay alike."""
        inflight.append_lines(self.path, [host_stamp.stamped(json.loads(E.dumps(rec)))], sync=sync)

    def read(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return out
        for ln in raw.split(b"\n"):
            if not ln.strip():
                continue
            try:
                j = json.loads(ln.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue                                   # a torn last line: its intent was never sent (fsync precedes the send)
            if isinstance(j, dict) and "k" in j:
                out.append(j)
        return out


def replay(recs: Sequence[Mapping[str, Any]], cfg: E.Config) -> Tuple[Dict[str, E.Pair], Dict[str, Dict[str, Decimal]], set]:
    """(pairs, baseline, every client id ever journaled) from the journal, through the engine's own apply functions."""
    pairs: Dict[str, E.Pair] = {}
    baseline: Dict[str, Dict[str, Decimal]] = {"bn": {}, "hl": {}}
    intents: Dict[str, E.Intent] = {}
    settled: set = set()
    for r in recs:
        k = r.get("k")
        if k == "baseline":
            baseline = {"bn": {a: E.D(v) for a, v in (r.get("bn") or {}).items()}, "hl": {c: E.D(v) for c, v in (r.get("hl") or {}).items()}}
        elif k == "clip":
            E.apply_clip(pairs, E.Clip.from_json(r), str(r["coin"]))
        elif k == "intent":
            it = E.Intent.from_json(r)
            intents[it.cloid] = it
            E.apply_intent(pairs, it)
        elif k == "outcome":
            cid = str(r.get("cloid"))
            it = intents.get(cid)
            if it is not None and cid not in settled:      # an outcome is terminal: a second line for the same id (a record whose
                settled.add(cid)                           # fsync failed but whose bytes landed, re-written later) never counts twice
                E.apply_outcome(pairs, it, E.Outcome.from_json(r), int(r.get("wall") or 0), cfg)
        elif k == "clip_end":
            E.end_clip(pairs, str(r["coin"]), int(r.get("cooldown_until") or 0))
        elif k == "event":
            E.apply_event(pairs, r)
            if r.get("event") == VENUE_CLAMP:
                apply_venue_clamp(pairs, str(r["coin"]), E.D(r["spot"]), E.D(r["perp"]), int(r.get("seq") or 0))
    return pairs, baseline, set(intents)


def apply_venue_clamp(pairs: Dict[str, E.Pair], coin: str, spot: Decimal, perp: Decimal, seq: int = 0) -> None:
    """A BOOT_DRIFT_CLAMP record: the pair's legs become what the venues hold (only ever closer to zero than the journal's), and the
    journal's open clip ends with them, so no hedge or unwind is ever sized off legs the venues no longer hold. Its seq (the journal's
    seq + CLAMP_SEQ_GAP) moves the pair's clip numbers past any a lost backlog could have used: no client id is derived twice."""
    p = E.ensure(pairs, coin)
    p.spot, p.perp = spot, perp
    p.seq = max(p.seq, int(seq))
    if p.clip is not None and not p.pending:
        E.end_clip(pairs, coin)


def lock_ident(st: os.stat_result) -> Tuple[int, int, int]:
    """A lock file's identity when its bytes carry no token (an empty lock created on a full volume): (st_dev, st_ino, st_mtime_ns).
    (st_dev, st_ino) alone is not an identity: ext4 hands a freed inode number to the very next file created, so the lock a takeover
    unlinks and re-creates comes back with the old holder's (st_dev, st_ino). The modification time tells them apart: every holder
    stamps it with its wall clock (metadata, so it lands on a full volume) and a takeover happens only once the old holder's stamp is
    lock_stale_ms old, so the new lock's time is later (its stamp, or its creation when even the stamp failed). A change the holder did
    not make reads as another runner's lock: the safe side (LockLost stops openings), never two holders."""
    return (st.st_dev, st.st_ino, st.st_mtime_ns)


class StateLock:
    """One executor per state folder. The holder rewrites its heartbeat every pass and stamps the lock file's modification time with
    the same wall clock; a lock whose heartbeat (the later of its beat_ms and its modification time) is older than stale_ms (a killed
    process) is taken over. A lock whose bytes cannot be read or parsed (created on a full volume, its heartbeat never written) is
    judged by its modification time alone, never as heartbeat 0: an empty lock younger than stale_ms is held. Every heartbeat first
    proves the lock is still this holder's (owner(); GateRefused otherwise, never an overwrite); a heartbeat whose bytes cannot be
    written is stamped instead, and one that cannot be stamped either stops the run before the lock goes stale. Two hosts on one
    account are not covered: the single-writer rule (ARCHITECTURE 7) is."""

    def __init__(self, path: Path, wall_ms: Callable[[], int], stale_ms: int):
        self.path, self.wall_ms, self.stale_ms, self.held = Path(path), wall_ms, int(stale_ms), False
        self.token = hashlib.sha256(os.urandom(16)).hexdigest()[:16]
        self.ident: Optional[Tuple[int, int, int]] = None  # lock_ident() of the lock file this holder last wrote, created or stamped

    def heartbeat_ms(self) -> int:
        """The holder's last heartbeat: max(beat_ms written in the file, the file's modification time). FileNotFoundError: no lock."""
        mtime = os.stat(self.path).st_mtime_ns // 1_000_000
        try:
            beat = int(json.loads(self.path.read_text(encoding="utf-8")).get("beat_ms") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            beat = 0                                       # unreadable or unparseable: the modification time is the heartbeat
        return max(beat, mtime)

    def stamp(self) -> None:
        """The lock file's modification time := wall_ms(). Metadata only, so it still lands on a volume with no free space."""
        try:
            ns = int(self.wall_ms()) * 1_000_000
            os.utime(self.path, ns=(ns, ns))
            self.ident = lock_ident(os.stat(self.path))
        except OSError:
            pass

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                self.ident = lock_ident(os.fstat(fd))
                with os.fdopen(fd, "w") as f:
                    f.write(json.dumps({"token": self.token, "pid": os.getpid(), "beat_ms": self.wall_ms()}))
                self.held = True
                self.stamp()
                return
            except FileExistsError:
                try:
                    beat = self.heartbeat_ms()
                except FileNotFoundError:                  # released between the create and the read: create again
                    continue
                if self.wall_ms() - beat < self.stale_ms:
                    raise gate.GateRefused(f"another executor holds {self.path} (heartbeat {self.wall_ms() - beat} ms ago)")
                try:
                    self.path.unlink()
                except OSError:
                    pass
        raise gate.GateRefused(f"could not take {self.path}")

    def owner(self) -> str:
        """"mine", "gone" or "other". Mine only on proof: this holder's token in the file, or (bytes unreadable or unparseable) the very
        file this holder created, last wrote or last stamped, by lock_ident (device, inode AND modification time). Reads and stat work on
        a full volume."""
        try:
            st = os.stat(self.path)
        except FileNotFoundError:
            return "gone"
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            tok = doc.get("token") if isinstance(doc, dict) else None
        except (OSError, ValueError):
            tok = None
        if tok is not None:
            return "mine" if tok == self.token else "other"
        return "mine" if self.ident is not None and lock_ident(st) == self.ident else "other"   # not (dev, ino): reused on ext4

    def _verify_mine(self) -> None:
        """GateRefused (the run stops) unless this holder still holds the lock: never overwrite another executor's (#663 review P1-3)."""
        who = self.owner()
        if who != "mine":
            self.held = False
            raise gate.GateRefused(f"state lock {self.path} {'is gone' if who == 'gone' else 'is held by another executor'}: stop")

    def _beat_unwritten(self, e: OSError) -> None:
        """The heartbeat's bytes did not land (a full volume): stamp the modification time instead (metadata), so the heartbeat stays
        alive and no other executor takes the folder while this one trades; then e is re-raised and reported (_state_fault). A stamp
        that fails too stops the run (GateRefused): an unstamped lock goes stale and a second executor would take the book."""
        try:
            ns = int(self.wall_ms()) * 1_000_000
            os.utime(self.path, ns=(ns, ns))
            self.ident = lock_ident(os.stat(self.path))
        except OSError as e2:
            raise gate.GateRefused(f"state lock {self.path}: heartbeat unwritten ({e.errno}) and unstamped ({e2.errno}); stop before "
                                   "it goes stale and another executor takes the book") from e
        self._verify_mine()

    def beat(self) -> None:
        if not self.held:
            return
        self._verify_mine()                                # before the write: never overwrite another executor's lock
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            try:
                tmp.write_text(json.dumps({"token": self.token, "pid": os.getpid(), "beat_ms": self.wall_ms()}), encoding="utf-8")
                fsutil.replace_retry(tmp, self.path)
            except OSError as e:
                self._beat_unwritten(e)
                raise
            self.stamp()
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def release(self) -> None:
        if self.held:
            try:
                if json.loads(self.path.read_text(encoding="utf-8")).get("token") == self.token:
                    self.path.unlink()
            except (OSError, ValueError):
                pass
            self.held = False


# ------------------------------------------------------------------------------------------------ targets
def carry_targets(path: Path, wall_ms: int, rc: RunConfig) -> Optional[Dict[str, Decimal]]:
    """Targets from the paper carry book's CC_BX selection (its rule, not a copy): open positions at target_spot_usdc x carry_scale,
    exiting ones at 0. None (hold) when the file is missing, unreadable or older than max_target_age_h. The book's tick time is HL
    exchange time; comparing it with the wall clock is only a staleness check on the scale of hours."""
    try:
        st = cfb.load_state(Path(path).read_bytes())
        sl = st["sleeves"]["CC_BX"]
        last = int(sl["last_tick_ms"])
    except (OSError, KeyError, TypeError, ValueError, cfb.DataError):
        return None
    if wall_ms - last > int(rc.max_target_age_h * 3_600_000):
        return None
    out: Dict[str, Decimal] = {}
    for coin, p in (sl.get("positions") or {}).items():
        if coin not in rc.coins:
            continue
        out[coin] = E.D(p["target_spot_usdc"]) * rc.carry_scale if p.get("status") == "open" else Decimal(0)
    return out


def fixed_targets(t: Mapping[str, Decimal]) -> Callable[[int], Optional[Dict[str, Decimal]]]:
    frozen = {c: E.D(v) for c, v in t.items()}
    return lambda wall_ms: dict(frozen)


# ------------------------------------------------------------------------------------------------ the executor
class PairExecutor:
    def __init__(self, state_dir: Path, cfg: E.Config, rc: RunConfig, bn, hl, targets_fn: Callable[[int], Optional[Dict[str, Decimal]]],
                 wall_ms: Callable[[], int], mono_ms: Callable[[], int], sleep: Callable[[float], None],
                 grant: Optional[gate.Grant] = None, stream=None, log: Callable[[str], None] = print,
                 hooks: Optional[Dict[str, Callable]] = None, books: Optional[W.BookCache] = None):
        check_caps(cfg, grant)
        if cfg.env == gate.PRODUCTION and rc.fx_fixed is not None:
            raise gate.GateRefused("production values Binance legs at the live USDCUSDT book, never a fixed rate")
        self.dir = Path(state_dir)
        self.cfg, self.rc, self.bn, self.hl = cfg, rc, bn, hl
        self.legs = {E.BN: bn, E.HL: hl}
        self.targets_fn = targets_fn
        self.wall_ms, self.mono_ms, self.sleep = wall_ms, mono_ms, sleep
        self.grant, self.stream, self.log = grant, stream, log
        self.hooks = hooks or {}
        self.specs = specs_for(rc.coins)
        self.journal = Journal(self.dir / JOURNAL)
        self.lock = StateLock(self.dir / ".lock", wall_ms, rc.lock_stale_ms)
        self.pairs: Dict[str, E.Pair] = {}
        self.baseline: Dict[str, Dict[str, Decimal]] = {"bn": {}, "hl": {}}
        self.cloids: set = set()
        self.rules: Dict[Tuple[str, str], E.Rules] = {}
        self.rules_at = -10**15
        self.last_fx: Optional[Decimal] = None
        self.findings: List[str] = []
        self.foreign: List[str] = []
        self.last_sync_ms = -10**15
        self.last_open_orders_ms = -10**15
        self.mk: Optional[E.Market] = None
        self.started = False
        self.books = books                               # injected (tests) or built at start when rc.ws_books
        self.feeds: List[Any] = []
        self._min_book_ts: Dict[Tuple[str, str], int] = {}    # (venue, symbol) -> min mono_ms after a fill on that venue
        self._faulted: set = set()                       # views and heartbeats whose write failed (logged once until they work again)

    # -- views and heartbeats (R-182): best effort, reported, never silent; the journal alone stays write-ahead
    def _state_fault(self, where: str, e: OSError) -> None:
        if where not in self._faulted:
            self._faulted.add(where)
            self.log(f"[pair-exec] ALERT {where} write failed ({type(e).__name__} {e.errno}); the pass goes on")

    def _state_ok(self, where: str) -> None:
        self._faulted.discard(where)

    # -- start
    def start(self) -> None:
        self.lock.acquire()
        try:
            recs = self.journal.read()
            self.pairs, self.baseline, self.cloids = replay(recs, self.cfg)
            if not any(r.get("k") == "baseline" for r in recs):
                self._take_baseline()
            for c, p in sorted(self.pairs.items()):         # a clip whose marker went down but whose order never did
                if p.clip is not None and not p.pending and E.imbalance(p) == 0:
                    self._journal({"k": "clip_end", "coin": c, "seq": p.clip.seq, "wall": self.wall_ms(), "why": "nothing open at start"})
                    E.end_clip(self.pairs, c)
            self._journal({"k": "start", "env": self.cfg.env, "wall": self.wall_ms(), "pid": os.getpid(),
                           "cfg_sha": hashlib.sha256(E.dumps({"engine": self.cfg.to_json(), "run": asdict(self.rc)}).encode()).hexdigest(),
                           "grant": None if self.grant is None else {"reduce_only": self.grant.reduce_only, "cap": self.grant.cap_usdc}})
            self._sync_time()
            self._start_ws()
            self.started = True
        except BaseException:
            self._stop_ws()
            self.lock.release()
            raise

    def _start_ws(self) -> None:
        """The opt-in WS paths. A feed or WS API that cannot start leaves REST in charge; a URL the gate refuses stops the start."""
        if self.rc.ws_books and self.books is None:
            self.books = W.BookCache(min(self.cfg.max_book_age_ms, W.MAX_BOOK_AGE_MS))
            syms = {s.bn_symbol for s in self.specs.values()} | (set() if self.rc.fx_fixed is not None else {"USDCUSDT"})
            self.feeds = W.build_feeds(self.cfg.env, sorted(syms), sorted(self.specs), self.books, self.mono_ms, log=self.log)
            for f in self.feeds:
                f.start()
        if self.rc.ws_orders:
            en = getattr(self.bn, "enable_ws_orders", None)
            if callable(en) and getattr(self.bn, "ws_api", None) is None:
                en(gate.BN_PRODUCTION_WS_API if self.cfg.env == gate.PRODUCTION else gate.BN_TESTNET_WS_API)

    def _stop_ws(self) -> None:
        for f in self.feeds:
            try:
                f.stop()
            except Exception:                              # stopping is best effort; the threads are daemons
                pass
        close = getattr(self.bn, "close_ws", None)
        if callable(close):
            try:
                close()
            except Exception:                              # a socket already gone: nothing to close
                pass

    def _take_baseline(self) -> None:
        """First start on this account: record what it already holds. A Hyperliquid position in any coin of the universe refuses the start
        (the account must be the executor's own); Binance coins already held are recorded and never sold."""
        _, total = self.bn.balances()
        pos = self.hl.positions()
        clash = {c: q for c, q in pos.items() if c in self.specs and q != 0}
        if clash:
            raise gate.GateRefused(f"the Hyperliquid account already holds {clash}: use an account of the executor's own")
        bases = {s.bn_base for s in self.specs.values()}
        self._journal({"k": "baseline", "wall": self.wall_ms(), "bn": {a: total.get(a, Decimal(0)) for a in sorted(bases)},
                       "hl": {c: Decimal(0) for c in sorted(self.specs)}})
        self.baseline = {"bn": {a: total.get(a, Decimal(0)) for a in bases}, "hl": {c: Decimal(0) for c in self.specs}}

    def stop(self) -> None:
        self._stop_ws()
        self.lock.release()

    # -- journal and hooks
    def _journal(self, rec: Mapping[str, Any], sync: bool = True) -> None:
        self.journal.append(rec, sync=sync)

    def _hook(self, name: str, *a) -> None:
        f = self.hooks.get(name)
        if f is not None:
            f(*a)

    def _event(self, ev: Mapping[str, Any], rep: Dict[str, Any]) -> None:
        rec = dict(ev)
        rec.update(k="event", wall=self.wall_ms())
        self._journal(rec)
        E.apply_event(self.pairs, ev)
        rep["events"].append(dict(ev))
        self.log(f"[pair-exec] EVENT {E.dumps(ev)}")

    # -- reads
    def _demote_reduce_only(self, reason: str, rep: Optional[Dict[str, Any]] = None) -> None:
        prev = self.grant
        if prev is None:
            self.grant = gate.Grant(gate.PRODUCTION, "", Decimal(0), Decimal(0), "", True, f"{reason}: reductions only")
        elif not prev.reduce_only:
            self.grant = replace(prev, reduce_only=True, why=f"{reason}: reductions only")
        else:
            return
        if gate._RUNTIME.get("grant") is prev:
            gate._RUNTIME["grant"] = self.grant
        ev = {"event": "ARMED_DEMOTED", "reason": reason}
        if rep is not None and self.started:
            self._event(ev, rep)
        else:
            if self.started:
                rec = dict(ev)
                rec.update(k="event", wall=self.wall_ms())
                self._journal(rec)
            self.log(f"[pair-exec] EVENT {E.dumps(ev)}")

    def _reverify_armed(self, rep: Optional[Dict[str, Any]] = None) -> None:
        """Production defense in depth: re-verify ARMED (existence, Ed25519 signature, host, 7-day expiry, and cap
        coverage) on every pass. Any failure immediately demotes the running process to reduce-only (openings blocked;
        reductions, unwinds, and FLATTEN remain allowed)."""
        if self.cfg.env != gate.PRODUCTION:
            return
        if self.grant is None:
            self._demote_reduce_only("production grant missing", rep)
            return
        if self.grant.reduce_only:
            return
        if not gate.build_promoted():
            self._demote_reduce_only("build not promoted", rep)
            return
        armed_p = self.dir / ARMED
        if not armed_p.is_file():
            self._demote_reduce_only("ARMED file missing", rep)
            return
        try:
            raw = armed_p.read_bytes()
            armed = gate.parse_armed(raw, self.grant.host, self.wall_ms())
        except Exception as e:
            why = str(e) if isinstance(e, gate.GateRefused) else f"ARMED verification failed: {type(e).__name__}"
            self._demote_reduce_only(why, rep)
            return
        if self.cfg.total_cap_usdc > armed["cap_usdc"] or self.cfg.pair_cap_usdc > armed["pair_cap_usdc"]:
            self._demote_reduce_only("config caps above current ARMED caps", rep)

    def flags(self, rep: Optional[Dict[str, Any]] = None) -> E.Flags:
        self._reverify_armed(rep)
        return E.Flags(halt=(self.dir / HALT).exists(), flatten=(self.dir / FLATTEN).exists(),
                       reduce_only=bool(self.grant is not None and self.grant.reduce_only))

    def _sync_time(self) -> None:
        try:
            self.bn.sync_time()
            self.last_sync_ms = self.wall_ms()
        except Exception as e:                             # a failed sync leaves the offset; openings check its bound
            self.log(f"[pair-exec] Binance time sync failed: {type(e).__name__}")

    def _coins_in_play(self, targets: Optional[Mapping[str, Decimal]]) -> List[str]:
        live = {c for c, p in self.pairs.items() if p.spot or p.perp or p.pending or p.clip}
        want = {c for c, v in (targets or {}).items() if v > 0}
        return sorted((live | want) & set(self.specs) | live)

    def _rules(self, venue: str, coin: str) -> E.Rules:
        key = (venue, coin)
        if key not in self.rules:
            leg = self.legs[venue]
            self.rules[key] = leg.rules(coin, self.specs[coin].bn_symbol if venue == E.BN else coin)
        return self.rules[key]

    def _cached(self, venue: str, symbol: str, need_depth: bool, min_ts_ms: Optional[int] = None) -> Optional[E.Book]:
        if self.books is None:
            return None
        floor = self._min_book_ts.get((venue, symbol))
        if floor is not None:
            min_ts_ms = floor if min_ts_ms is None else max(min_ts_ms, floor)
        return self.books.get(venue, symbol, self.mono_ms(), self.cfg.max_book_age_ms, need_depth=need_depth,
                              min_ts_ms=min_ts_ms)

    def _read_book(self, venue: str, coin: str, symbol: str, need_depth: bool = True) -> E.Book:
        """The cache's book when it is fresh and in order, else the venue's REST read."""
        b = self._cached(venue, symbol, need_depth)
        if b is not None:
            return b
        return (self.bn if venue == E.BN else self.hl).book(coin, symbol)

    def _rest_book(self, venue: str, coin: str, symbol: str) -> Tuple[Optional[E.Book], str]:
        try:
            return (self.bn if venue == E.BN else self.hl).book(coin, symbol), ""
        except Exception as e:                             # the caller keeps the old book, which ages out of freshness
            return None, f"{type(e).__name__}: {str(e)[:60]}"

    def gather(self, targets: Optional[Mapping[str, Decimal]]) -> E.Market:
        now = self.wall_ms()
        if now - self.rules_at > self.rc.rules_every_s * 1000:
            self.rules, self.rules_at = {}, now
        if now - self.last_sync_ms > self.rc.time_sync_every_s * 1000 or getattr(self.bn, "need_resync", False):
            self._sync_time()
            if hasattr(self.bn, "need_resync"):
                self.bn.need_resync = False
        warm = getattr(self.bn, "warm", None)
        if callable(warm):
            try:
                warm()                                     # the WS API connection is opened here, between clips, never inside one
            except Exception as e:                         # REST carries the orders meanwhile
                self.log(f"[pair-exec] Binance WS API warm-up failed: {type(e).__name__}")
        coins: Dict[str, E.CoinView] = {}
        ok = {E.BN: bool(self.bn.healthy()), E.HL: bool(self.hl.healthy())}
        for c in self._coins_in_play(targets):
            s = self.specs.get(c) or CoinSpec(c, f"{c}USDT", c)
            errs: List[str] = []
            parts: Dict[str, Any] = {}
            prev = self.mk.coins.get(c) if self.mk is not None else None
            for name, fn in (("bn_rules", lambda: self._rules(E.BN, c)), ("hl_rules", lambda: self._rules(E.HL, c)),
                             ("bn", lambda: self._read_book(E.BN, c, s.bn_symbol)), ("hl", lambda: self._read_book(E.HL, c, c))):
                try:
                    parts[name] = fn()
                except Exception as e:                     # a failed read keeps the last book: it values the pair, and being stale
                    errs.append(f"{name}: {type(e).__name__}: {str(e)[:80]}")     # it can price no order (engine.fresh)
                    parts[name] = getattr(prev, name, None) if prev is not None else None
            coins[c] = E.CoinView(c, s.bn_symbol, s.bn_base, parts["bn"], parts["hl"], parts["bn_rules"], parts["hl_rules"], tuple(errs))
        fx, fx_errs = self._fx()
        free = total = None
        try:
            free, total = self.bn.balances()
        except Exception as e:                             # unread balances: no spot sells, no openings
            ok[E.BN] = False
            self.log(f"[pair-exec] Binance balances unread: {type(e).__name__}")
        av = ntl = used = None
        hl_pos = None
        st = None
        hl_liqs: Dict[str, Decimal] = {}
        try:
            st = self.hl.state()
            hl_pos = self.hl.positions(st)
            av, ntl = self.hl.account(st)
            liq_fn = getattr(self.hl, "liquidation_prices", None)
            if callable(liq_fn):
                hl_liqs = liq_fn(st) or {}
        except Exception as e:                             # unread HL account: no openings
            ok[E.HL] = False
            self.log(f"[pair-exec] Hyperliquid account unread: {type(e).__name__}")
        mu_fn = getattr(self.hl, "margin_used", None)
        if callable(mu_fn) and st is not None:
            try:
                used = mu_fn(st)
            except Exception as e:                         # unread margin: production opens nothing (engine.margin_blockers)
                self.log(f"[pair-exec] Hyperliquid margin used unread: {type(e).__name__}")
        rates: Mapping[str, Decimal] = {}
        fr_fn = getattr(self.hl, "funding_rates", None)
        if callable(fr_fn) and coins:
            try:
                rates = fr_fn() or {}
            except Exception as e:                         # unread funding: no stop fires blind; production opens nothing
                self.log(f"[pair-exec] Hyperliquid funding unread: {type(e).__name__}")
        for c, cv in list(coins.items()):
            if c in hl_liqs or c in rates:
                coins[c] = replace(cv, hl_liq_px=hl_liqs.get(c, cv.hl_liq_px), hl_funding_h=rates.get(c, cv.hl_funding_h))
        if (self.dir / REBASELINE).exists() and total is not None and hl_pos is not None:
            self._rebaseline(total, hl_pos)
        blockers: List[str] = []
        off = getattr(self.bn, "offset_ms", 0)
        if abs(int(off)) > self.rc.max_clock_offset_ms:
            blockers.append(f"Binance clock offset {off} ms beyond {self.rc.max_clock_offset_ms}")
        if total is not None and hl_pos is not None:
            self._reconcile(total, hl_pos, coins, fx)
        else:
            self.findings = ["reconcile could not read both venues"]
        if self.findings:
            blockers.append("reconcile: " + "; ".join(self.findings[:3]))
        self._open_orders_check(coins)
        self._stream_check()
        if self.foreign:
            blockers.append("foreign orders: " + "; ".join(self.foreign[:3]))
        self.mk = E.Market(now_ms=self.mono_ms(), coins=coins, fx=fx, fx_errors=tuple(fx_errs), bn_free=free,
                           bn_baseline=dict(self.baseline["bn"]), hl_account_value=av, hl_total_ntl=ntl, venue_ok=ok,
                           blockers=tuple(blockers), hl_margin_used=used)
        return self.mk

    def _fx(self) -> Tuple[Optional[Decimal], List[str]]:
        if self.rc.fx_fixed is not None:
            return self.rc.fx_fixed, []
        try:
            b = self._read_book(E.BN, "USDC", "USDCUSDT", need_depth=False)
        except Exception as e:                             # no FX, no openings (docs/pending/hl_vs_cex_usdc_usdt_basis.md); the last
            return self.last_fx, [f"USDCUSDT unread: {type(e).__name__}"]     # rate only values the book
        x = b.mid
        errs = []
        lo, hi = self.rc.fx_band
        if not lo <= x <= hi:
            errs.append(f"USDCUSDT {x} outside {lo}..{hi}")
        if self.last_fx is not None and abs(x / self.last_fx - 1) * E.BP > self.rc.fx_max_jump_bp:
            errs.append(f"USDCUSDT jumped from {self.last_fx} to {x}")
        if self.mono_ms() - b.recv_ms > self.rc.max_fx_age_ms:
            errs.append("USDCUSDT book stale")
        self.last_fx = x
        return x, errs                                     # errors block openings; the rate still values the status view

    def _reconcile(self, total: Mapping[str, Decimal], hl_pos: Mapping[str, Decimal], coins: Mapping[str, E.CoinView],
                   fx: Optional[Decimal]) -> None:
        found: List[str] = []
        for c in sorted(set(self.specs) | set(self.pairs)):
            p = self.pairs.get(c) or E.Pair(c)
            if p.pending:
                continue
            s = self.specs.get(c) or CoinSpec(c, f"{c}USDT", c)
            cv = coins.get(c)
            bn_step = (cv.bn_rules.step if cv is not None and cv.bn_rules else None) or self.rules.get((E.BN, c), E.Rules(Decimal("1e-8"), 0, 0)).step
            hl_step = (cv.hl_rules.step if cv is not None and cv.hl_rules else None) or self.rules.get((E.HL, c), E.Rules(Decimal("1e-8"), 0, 0)).step
            px = E.px_usdc(cv, fx) if cv is not None else None
            tol_bn = max(bn_step, self.cfg.dust_usdc / px) if px else bn_step
            exp_bn = self.baseline["bn"].get(s.bn_base, Decimal(0)) + p.spot
            got_bn = total.get(s.bn_base, Decimal(0))
            if abs(got_bn - exp_bn) > tol_bn:
                found.append(f"{c}: Binance holds {cfb.S(got_bn)} {s.bn_base}, the book expects {cfb.S(exp_bn)}")
            exp_hl = self.baseline["hl"].get(c, Decimal(0)) + p.perp
            got_hl = hl_pos.get(c, Decimal(0))
            if abs(got_hl - exp_hl) >= hl_step:
                found.append(f"{c}: Hyperliquid holds {cfb.S(got_hl)}, the book expects {cfb.S(exp_hl)}")
        if found != self.findings and found:
            self._journal({"k": "event", "event": "RECONCILE_MISMATCH", "findings": found, "wall": self.wall_ms()})
            self.log("[pair-exec] RECONCILE " + "; ".join(found))
        self.findings = found

    def _rebaseline(self, total: Mapping[str, Decimal], hl_pos: Mapping[str, Decimal]) -> None:
        """The owner's REBASELINE: only with nothing in flight, so no fill of ours can be mistaken for a foreign one."""
        if any(p.pending or p.clip for p in self.pairs.values()):
            self.log("[pair-exec] REBASELINE waits: an order or a clip is still open")
            return
        bn = {s.bn_base: total.get(s.bn_base, Decimal(0)) - (self.pairs.get(c) or E.Pair(c)).spot for c, s in self.specs.items()}
        hl = {c: hl_pos.get(c, Decimal(0)) - (self.pairs.get(c) or E.Pair(c)).perp for c in self.specs}
        self._journal({"k": "baseline", "wall": self.wall_ms(), "bn": bn, "hl": hl, "why": "owner REBASELINE"})
        self.baseline = {"bn": bn, "hl": hl}
        self.findings = []
        (self.dir / REBASELINE).unlink()
        self.log("[pair-exec] REBASELINE: venue holdings beyond the book are now the baseline")

    def _open_orders_check(self, coins: Mapping[str, E.CoinView]) -> None:
        now = self.wall_ms()
        if now - self.last_open_orders_ms < self.rc.open_orders_every_s * 1000 or not hasattr(self.bn, "open_orders"):
            return
        self.last_open_orders_ms = now
        foreign = []
        for c in coins:
            try:
                for o in self.bn.open_orders(self.specs[c].bn_symbol if c in self.specs else f"{c}USDT"):
                    foreign.append(f"{c}: open order {o.get('clientOrderId')} rests on Binance")
            except Exception:                              # unread: the next check tries again
                continue
        self.foreign = [f for f in self.foreign if not f.endswith("rests on Binance")] + foreign

    def _stream_check(self) -> None:
        if self.stream is None:
            return
        for rep in self.stream.poll():
            cid = rep.get("orig_cloid") or rep.get("cloid") or ""
            if cid and cid not in self.cloids:
                msg = f"executionReport for {rep.get('symbol')} under a client id this executor never sent"
                if msg not in self.foreign:
                    self.foreign.append(msg)
                    self._journal({"k": "event", "event": "FOREIGN_ORDER", "symbol": rep.get("symbol"), "wall": self.wall_ms()})

    # -- orders
    def _resolve_pending(self, rep: Dict[str, Any]) -> None:
        for p in list(self.pairs.values()):
            for it in list(p.pending.values()):
                out = self.legs[it.venue].lookup(it)
                rep["lookups"].append({"cloid": it.cloid, "state": out.state, "via": out.via, "reason": out.reason[:120]})
                if out.state != E.UNKNOWN:
                    self._record(it, out)

    def _record(self, it: E.Intent, out: E.Outcome) -> None:
        wall = self.wall_ms()
        rec = out.to_json()
        rec.update(k="outcome", cloid=it.cloid, coin=it.coin, wall=wall)
        self._journal(rec)
        E.apply_outcome(self.pairs, it, out, wall, self.cfg)
        p = self.pairs[it.coin]
        cv = self.mk.coins.get(it.coin) if self.mk is not None else None
        if E.clip_done(p, cv, self.mk.fx if self.mk else None, self.cfg):
            cool = wall + self.cfg.broken_cooldown_ms if p.broken else 0          # a failing hedge venue must not churn the pair
            self._journal({"k": "clip_end", "coin": it.coin, "seq": p.clip.seq, "wall": wall, "spot": p.spot, "perp": p.perp,
                           "broken": p.broken, "cooldown_until": cool})
            E.end_clip(self.pairs, it.coin, cool)

    def _execute(self, d: E.Decision, rep: Dict[str, Any]) -> E.Outcome:
        leg = self.legs[d.intent.venue]
        if d.intent.cloid in self.cloids:                  # I6, defence in depth: an id is sent at most once, ever
            ev = {"event": "DUPLICATE_ID_REFUSED", "coin": d.coin, "cloid": d.intent.cloid}
            self._event(ev, rep)
            raise RuntimeError(f"refusing to resend {d.intent.cloid}")
        if d.new_clip is not None:
            self._journal({"k": "clip", "coin": d.coin, "wall": self.wall_ms(), **d.new_clip.to_json()})
            E.apply_clip(self.pairs, d.new_clip, d.coin)
        it = replace(d.intent, ts_ms=int(leg.stamp()))
        rec = it.to_json()
        rec.update(k="intent", wall=self.wall_ms())
        self._journal(rec)                                 # fsync'd before anything leaves this process
        self.cloids.add(it.cloid)
        E.apply_intent(self.pairs, it)
        self._hook("after_intent", it)
        out = leg.send(it)
        self._hook("after_send", it, out)
        tries = 0
        while out.state == E.UNKNOWN and tries < self.rc.inline_lookup_tries:
            self.sleep(float(self.rc.inline_lookup_wait_s))
            out = leg.lookup(it)
            tries += 1
        if out.state != E.UNKNOWN:
            self._record(it, out)
        rep["orders"].append({"cloid": it.cloid, "venue": it.venue, "coin": it.coin, "side": it.side, "qty": cfb.S(it.qty),
                              "role": it.role, "kind": it.kind, "state": out.state, "filled": cfb.S(out.filled), "reason": out.reason[:120]})
        self.log(f"[pair-exec] {it.venue} {it.side} {cfb.S(it.qty)} {it.coin} ({it.role}/{it.kind} c{it.seq}#{it.attempt}): {out.state} "
                 f"filled {cfb.S(out.filled)} {out.reason[:80]}")
        return out

    def _refresh_books(self, coin: str, symbols: Mapping[str, str], order: Sequence[str],
                       min_ts_by_venue: Optional[Mapping[str, int]] = None) -> Tuple[Dict[str, E.Book], Dict[str, str],
                                                                                     List[str], bool]:
        """Books for the venues in `order` (the hedge venue first): the cache's at zero round trips; the misses over REST, both in
        parallel when both missed. (books, source per venue: ws | rest | error, errors, parallel?)."""
        got: Dict[str, E.Book] = {}
        src: Dict[str, str] = {}
        errs: List[str] = []
        miss = []
        for v in order:
            min_ts = None if min_ts_by_venue is None else min_ts_by_venue.get(v)
            b = self._cached(v, symbols[v], need_depth=False, min_ts_ms=min_ts)
            if b is not None:
                got[v], src[v] = b, "ws"
            else:
                miss.append(v)
        res: Dict[str, Tuple[Optional[E.Book], str]] = {}
        futs: Dict[str, Any] = {}
        if len(miss) == 2 and self.rc.parallel_refresh:
            for v in miss:
                try:
                    futs[v] = refresh_pool().submit(self._rest_book, v, coin, symbols[v])
                except RuntimeError:                       # a pool shut down at interpreter exit: the rest is read inline
                    break
            res = {v: f.result() for v, f in futs.items()}  # every submitted read ends before any inline one: one thread per leg
        parallel = len(futs) == 2
        for v in miss:
            if v not in res:
                res[v] = self._rest_book(v, coin, symbols[v])
        for v in miss:
            b, e = res[v]
            if b is not None:
                got[v], src[v] = b, "rest"
            else:
                src[v] = "error"
                errs.append(f"{v} refresh: {e}")
        return got, src, errs, parallel

    def _refresh_after(self, mk: E.Market, it: E.Intent, out: E.Outcome, rep: Optional[Dict[str, Any]] = None) -> E.Market:
        """New books for the coin just traded (we consumed liquidity; the hedge prices off the other venue) and the balances moved by
        the fill, without an account read. Zero round trips when the WS cache is warm; at most one REST round trip otherwise. After a fill
        (or ambiguous outcome) on a venue, min_ts_ms = fill_done_ms ensures a stale pre-fill WS book is never served for that venue."""
        cv = mk.coins.get(it.coin)
        if cv is None:
            return mk
        s = self.specs.get(it.coin) or CoinSpec(it.coin, f"{it.coin}USDT", it.coin)
        t0 = self.mono_ms()
        min_ts_by_venue: Optional[Dict[str, int]] = None
        if (out.state == E.DONE and out.filled > 0) or out.state == E.UNKNOWN:
            filled_sym = s.bn_symbol if it.venue == E.BN else it.coin
            floor = max(self._min_book_ts.get((it.venue, filled_sym), 0), t0)
            self._min_book_ts[(it.venue, filled_sym)] = floor
            min_ts_by_venue = {it.venue: floor}
        hedge = E.HL if it.venue == E.BN else E.BN
        got, src, new_errs, parallel = self._refresh_books(it.coin, {E.BN: s.bn_symbol, E.HL: it.coin}, (hedge, it.venue),
                                                           min_ts_by_venue=min_ts_by_venue)
        bn_b, hl_b = got.get(E.BN, cv.bn), got.get(E.HL, cv.hl)  # a failed read keeps the old book: it ages out of freshness
        errs = list(cv.errors) + new_errs
        if rep is not None:
            rep.setdefault("refresh", []).append({"coin": it.coin, "after": it.cloid, "hedge_venue": hedge, E.BN: src.get(E.BN),
                                                  E.HL: src.get(E.HL), "parallel": parallel, "ms": self.mono_ms() - t0})
        free = dict(mk.bn_free) if mk.bn_free is not None else None
        ntl, used = mk.hl_total_ntl, mk.hl_margin_used
        if out.state == E.DONE and out.filled > 0:
            if it.venue == E.BN and free is not None:
                free[s.bn_base] = free.get(s.bn_base, Decimal(0)) + E.fill_delta(it, out)
                quote = out.filled * (out.avg_px or it.ref_px)
                fee_q = out.fee if out.fee_ccy == "USDT" else Decimal(0)
                free["USDT"] = free.get("USDT", Decimal(0)) + (-quote - fee_q if it.side == E.BUY else quote - fee_q)
            elif it.venue == E.HL and ntl is not None:
                d_ntl = out.filled * it.ref_px if it.side == E.SELL else -out.filled * it.ref_px
                if used is not None:                       # production openings reserve conservative 1x margin bound
                    per = E.margin_per_notional(used, ntl, env=self.cfg.env) if d_ntl > 0 else E.margin_per_notional(used, ntl)
                    used = max(Decimal(0), used + d_ntl * per)
                ntl = ntl + d_ntl
        coins = dict(mk.coins)
        coins[it.coin] = replace(cv, bn=bn_b, hl=hl_b, errors=tuple(errs))
        self.mk = replace(mk, coins=coins, bn_free=free, hl_total_ntl=ntl, hl_margin_used=used, now_ms=self.mono_ms())
        return self.mk

    # -- one pass
    def run_pass(self, send: bool = True) -> Dict[str, Any]:
        if not self.started:
            self.start()
        try:
            self.lock.beat()                               # a heartbeat, not a journal line: a full disk never ends the pass here
            self._state_ok("state lock heartbeat")
        except OSError as e:
            self._state_fault("state lock heartbeat", e)
        rep: Dict[str, Any] = {"wall_ms": self.wall_ms(), "orders": [], "events": [], "lookups": [], "decisions": []}
        fl = self.flags(rep)
        rep["flags"] = asdict(fl)
        targets = self.targets_fn(self.wall_ms())
        rep["targets"] = None if targets is None else {c: cfb.S(v) for c, v in sorted(targets.items())}
        self.gather(targets)
        self._resolve_pending(rep)
        mk = self.mk
        leads = 0
        # max_orders_per_pass caps the clips a pass STARTS; a started clip's hedges and unwinds follow at once (a pass must never end
        # between a lead and its hedge), up to a hard backstop of three times the cap for a venue that keeps answering with nothing.
        for _ in range(3 * self.cfg.max_orders_per_pass):
            fl = self.flags(rep)
            rep["flags"] = asdict(fl)
            mk = replace(mk, now_ms=self.mono_ms())
            d = E.decide(self.pairs, mk, fl, self.cfg, targets, self.wall_ms())
            if d.kind == E.SEND and d.intent.role == E.LEAD and leads >= self.cfg.max_orders_per_pass:
                rep["decisions"].append({"kind": E.IDLE, "coin": d.coin, "reason": "clip cap for this pass reached"})
                break
            rep["decisions"].append({"kind": d.kind, "coin": d.coin, "reason": d.reason[:200]})
            for ev in d.events:
                self._event(ev, rep)
            if d.kind != E.SEND or not send:
                break
            leads += d.intent.role == E.LEAD
            out = self._execute(d, rep)
            mk = self._refresh_after(mk, d.intent, out, rep)
            if out.state == E.UNKNOWN:
                break
        rep["invariants"] = E.check_invariants(self.pairs, mk, self.cfg)
        rep["open_risk"] = E.open_risk_report(self.pairs, mk, self.cfg)      # not a breach: reductions beside an unknown (W62 A-1)
        if rep["invariants"]:
            self._journal({"k": "event", "event": "INVARIANT", "breaches": rep["invariants"], "wall": self.wall_ms()})
            self.log("[pair-exec] INVARIANT " + "; ".join(rep["invariants"]))
        try:
            self.write_status(mk, fl, targets, rep)        # status.json is a view: the pass and its reductions stand without it
            self._state_ok("executor status")
        except OSError as e:
            self._state_fault("executor status", e)
        return rep

    def write_status(self, mk: E.Market, fl: E.Flags, targets: Optional[Mapping[str, Decimal]], rep: Mapping[str, Any]) -> None:
        coins = sorted(set(self.pairs) | set(targets or {}))
        want = E.desired_qty(coins, self.pairs, mk, fl, self.cfg, targets)
        pairs = {}
        for c in coins:
            p = self.pairs.get(c) or E.Pair(c)
            cv = mk.coins.get(c)
            px = E.px_usdc(cv, mk.fx) if cv is not None else None
            hl_mid = cv.hl.mid if cv is not None and cv.hl is not None else None
            sv = (p.spot * px).quantize(Decimal("0.01")) if px is not None else None
            pv = (-p.perp * hl_mid).quantize(Decimal("0.01")) if hl_mid is not None else None
            pairs[c] = {"status": E.status_of(p, want.get(c), cv, mk.fx, self.cfg), "spot": p.spot, "perp": p.perp,
                        "imbalance": E.imbalance(p), "desired": want.get(c), "spot_usdc": sv, "perp_usdc": pv,
                        "value_gap_bp": ((sv / pv - 1) * E.BP).quantize(Decimal("0.1")) if sv and pv else None,
                        "broken": p.broken, "clip": p.clip.to_json() if p.clip else None, "pending": sorted(p.pending),
                        "orders": p.orders, "fees_usdt": p.fees_usdt, "fees_usdc": p.fees_usdc}
        book_def, _ = E.book_margin_defense(self.pairs, mk, self.cfg)
        util = E.venue_utilization(self.pairs, mk)
        funding = {}
        for c in coins:
            cv = mk.coins.get(c)
            if cv is not None:
                funding[c] = {"rate_h": cv.hl_funding_h, "stop": E.funding_stop(cv, self.cfg)}
        ws_orders = getattr(self.bn, "ws_status", None)
        doc = {"env": self.cfg.env, "execution_mode": gate.EXECUTION_MODE, "live_order_capable": gate.LIVE_ORDER_CAPABLE,
               "production_gate": gate.production_readiness(),
               "venue_margin": {"cap": self.cfg.max_venue_margin_frac, "utilization": util},
               "portfolio": {"lev_cap": E.portfolio_lev_cap(self.cfg), "leverage": E.portfolio_leverage(self.pairs, mk)},
               "funding": {"stop_per_h": self.cfg.hl_funding_stop_h, "pairs": funding},
               "books": {"ws_cache": None if self.books is None else self.books.stats(), "feeds": [f.status() for f in self.feeds],
                         "last_refresh": list(rep.get("refresh", ()))[-3:]},
               "bn_ws_orders": ws_orders() if callable(ws_orders) else None,
               "wall_ms": self.wall_ms(), "flags": asdict(fl), "fx": mk.fx, "fx_errors": list(mk.fx_errors), "venue_ok": dict(mk.venue_ok),
               "margin_defense": {"state": book_def.state, "coin": book_def.coin, "d_sigma": book_def.d_sigma, "reason": book_def.reason},
               "blockers": list(mk.blockers), "findings": list(self.findings), "pairs": pairs, "invariants": list(rep.get("invariants", ())),
               "open_risk": rep.get("open_risk"),
               "last_decisions": list(rep.get("decisions", ()))[-5:], "orders_this_pass": len(rep.get("orders", ())),
               "user_stream": None if self.stream is None else {"up": self.stream.up, "reconnects": self.stream.reconnects}}
        from apex import fsutil
        fsutil.write_durable(self.dir / STATUS, json.loads(E.dumps(doc)), indent=1)

    def run(self, passes: Optional[int] = None) -> None:
        """The loop: one pass every pass_interval_s. An exception in a pass is logged and the loop goes on; a journal that cannot be
        written stops it (nothing may be sent without its intent on disk). A heartbeat or status write that fails does not (a view,
        _state_fault). The live runner (live_runner.py, R6) goes journal-less reduce-only instead of stopping."""
        n = 0
        try:
            while passes is None or n < passes:
                try:
                    self.run_pass()
                except OSError as e:
                    self.log(f"[pair-exec] STOP: state folder unwritable ({type(e).__name__}); no order goes without its journal line")
                    raise
                except gate.GateRefused:
                    raise
                except Exception as e:                     # one pass's fault; the next pass replays nothing, it starts from the book
                    self.log(f"[pair-exec] pass failed: {type(e).__name__}: {str(e)[:200]}")
                n += 1
                if passes is None or n < passes:
                    self.sleep(self.rc.pass_interval_s)
        finally:
            if self.stream is not None:
                self.stream.stop()
            self.stop()
