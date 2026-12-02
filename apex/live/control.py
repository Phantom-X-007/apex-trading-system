"""Operator control plane for the live runner — the manual-override layer.

Ported from the unified platform (`engine/trading/monitor/controls.py` + `throne/circuit_breaker.py`),
re-pointed at APEX signals instead of the LSTM score.

Two ways in, same commands:
  * command inbox: drop `<state_dir>/commands/<anything>.json` = {"cmd": ..., ...}; processed once,
    moved to `commands/done/` with the result attached. Any UI (the PLUG OS / unified-platform
    frontend, a Telegram bot, a shell) can drive the runner this way with no open port.
  * optional HTTP on 127.0.0.1 with a bearer token (`APEX_CONTROL_TOKEN`): GET /status, POST /command.

Commands
  pause / resume                         stop / allow NEW entries (open trades keep being managed)
  disable_symbol / enable_symbol         {"symbol": "XAUUSD"}
  disable_strategy / enable_strategy     {"strategy": "trend_vt"}
  flatten_symbol                         {"symbol": "XAUUSD", "reason": "..."}
  flatten_all                            {"reason": "..."}
  kill                                   flatten everything and stop the runner
  set                                    {"key": "risk_pct", "value": 0.0025}  (whitelisted keys only)
  size_multiplier                        {"value": 0.5}  operator scale on every new position, 0..2
  circuit_level                          {"level": 0..5} manual override of the breaker level
  circuit_reset                          clear an automatic level (level 5 always needs this)

Circuit breaker (5 levels, from throne): level from drawdown-from-peak or today's loss, whichever is
worse. L1 size ×0.75, L2 ×0.5, L3 ×0.25, L4 no new entries, L5 flatten and halt until circuit_reset.
Levels only ratchet up automatically; they come down via circuit_reset or a new equity peak.
"""
from __future__ import annotations

import hmac
import json
import os
import threading
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set

SETTABLE = {"risk_pct": (0.0, 0.02), "max_risk_pct": (0.0, 0.03), "daily_loss_pct": (0.0, 0.10),
            "dd_throttle_start": (0.0, 0.5), "dd_kill": (0.01, 0.5), "kelly_fraction": (0.0, 1.0),
            "min_prob": (0.0, 1.0), "max_same_dir_risk_pct": (0.0, 0.1), "loss_streak": (1, 50),
            "cooldown_bars": (0, 10_000)}
LEVEL_SIZE = {0: 1.0, 1: 0.75, 2: 0.5, 3: 0.25, 4: 0.0, 5: 0.0}


@dataclass
class CircuitConfig:
    # drawdown-from-peak thresholds for levels 1..5, and daily-loss thresholds for levels 1..5
    dd_levels: List[float] = field(default_factory=lambda: [0.03, 0.05, 0.08, 0.12, 0.16])
    daily_levels: List[float] = field(default_factory=lambda: [0.01, 0.015, 0.02, 0.025, 0.035])


@dataclass
class ControlState:
    paused: bool = False
    disabled_symbols: Set[str] = field(default_factory=set)
    disabled_strategies: Set[str] = field(default_factory=set)
    size_multiplier: float = 1.0
    auto_level: int = 0
    manual_level: Optional[int] = None
    overrides: Dict[str, float] = field(default_factory=dict)

    @property
    def level(self) -> int:
        return self.manual_level if self.manual_level is not None else self.auto_level

    def to_json(self) -> dict:
        d = asdict(self)
        d["disabled_symbols"] = sorted(self.disabled_symbols)
        d["disabled_strategies"] = sorted(self.disabled_strategies)
        d["level"] = self.level
        return d

    @classmethod
    def from_json(cls, d: dict) -> "ControlState":
        s = cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        s.disabled_symbols, s.disabled_strategies = set(s.disabled_symbols), set(s.disabled_strategies)
        return s


class Control:
    """Owned by the LiveRunner. `actions` are callbacks the runner provides for side-effecting commands."""

    def __init__(self, state_dir: Path, risk_cfg, circuit: CircuitConfig | None = None):
        self.dir = Path(state_dir)
        self.inbox = self.dir / "commands"
        (self.inbox / "done").mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "control.json"
        self.risk_cfg = risk_cfg
        self.circuit = circuit or CircuitConfig()
        self.state = ControlState.from_json(json.loads(self.path.read_text(encoding="utf-8"))) if self.path.exists() else ControlState()
        for k, v in self.state.overrides.items():   # re-apply persisted live edits
            setattr(self.risk_cfg, k, type(getattr(self.risk_cfg, k))(v))
        self.actions: Dict[str, Callable[..., str]] = {}
        self._lock = threading.Lock()
        self._http: Optional[ThreadingHTTPServer] = None

    # ------------------------------------------------------------------ gating used by the runner
    def entry_allowed(self, symbol: str, strategy: str) -> Optional[str]:
        """None if a new entry may be placed, else the reason it may not."""
        s = self.state
        if s.paused:
            return "operator_paused"
        if symbol in s.disabled_symbols:
            return "symbol_disabled"
        if strategy in s.disabled_strategies:
            return "strategy_disabled"
        if s.level >= 4:
            return f"circuit_level_{s.level}"
        return None

    def size_scale(self) -> float:
        return LEVEL_SIZE[self.state.level] * self.state.size_multiplier

    def update_circuit(self, equity: float, peak: float, day_start: float) -> Optional[int]:
        """Ratchet the automatic level from equity. Returns the new level if it rose."""
        dd = 1 - equity / peak if peak > 0 else 0.0
        dl = 1 - equity / day_start if day_start > 0 else 0.0
        lvl = 0
        for i, (a, b) in enumerate(zip(self.circuit.dd_levels, self.circuit.daily_levels), start=1):
            if dd >= a or dl >= b:
                lvl = i
        if equity >= peak and self.state.auto_level < 5:   # new high clears automatic de-risking (not a halt)
            self.state.auto_level = 0
        if lvl > self.state.auto_level:
            self.state.auto_level = lvl
            self.save()
            return lvl
        return None

    # ------------------------------------------------------------------ commands
    def execute(self, cmd: dict) -> dict:
        with self._lock:
            try:
                out = self._execute(cmd)
                res = {"ok": True, "result": out}
            except (KeyError, ValueError, TypeError, AttributeError) as e:     # AttributeError: a runner without that setting
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            self.save()
            return res

    def _execute(self, c: dict) -> str:
        s, name = self.state, c["cmd"]
        if name == "pause":
            s.paused = True
        elif name == "resume":
            s.paused = False
        elif name == "disable_symbol":
            s.disabled_symbols.add(c["symbol"])
        elif name == "enable_symbol":
            s.disabled_symbols.discard(c["symbol"])
        elif name == "disable_strategy":
            s.disabled_strategies.add(c["strategy"])
        elif name == "enable_strategy":
            s.disabled_strategies.discard(c["strategy"])
        elif name == "size_multiplier":
            v = float(c["value"])
            if not 0.0 <= v <= 2.0:
                raise ValueError("size_multiplier must be within [0, 2]")
            s.size_multiplier = v
        elif name == "set":
            key, v = c["key"], c["value"]
            if key not in SETTABLE:
                raise KeyError(f"{key} is not live-editable; allowed: {sorted(SETTABLE)}")
            lo, hi = SETTABLE[key]
            cur = getattr(self.risk_cfg, key)
            v = type(cur)(v)
            if not lo <= v <= hi:
                raise ValueError(f"{key}={v} outside [{lo}, {hi}]")
            setattr(self.risk_cfg, key, v)
            s.overrides[key] = v
            return f"{key}: {cur} -> {v}"
        elif name == "circuit_level":
            lvl = c.get("level")
            if lvl is not None and int(lvl) not in LEVEL_SIZE:
                raise ValueError("level must be 0..5 or null")
            s.manual_level = None if lvl is None else int(lvl)
            if s.level == 5 and "flatten_all" in self.actions:
                return self.actions["flatten_all"]("circuit_level_5_manual")
        elif name == "circuit_reset":
            s.auto_level, s.manual_level = 0, None
        elif name in ("flatten_symbol", "flatten_all", "kill"):
            if name not in self.actions:
                raise KeyError(f"runner did not register action {name}")
            args = [c["symbol"]] if name == "flatten_symbol" else []
            return self.actions[name](*args, c.get("reason", f"operator_{name}"))
        else:
            raise KeyError(f"unknown command {name}")
        return "ok"

    def poll_inbox(self, journal=None) -> List[dict]:
        done = []
        for f in sorted(self.inbox.glob("*.json")):
            try:
                cmd = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as e:                  # ValueError covers bad JSON and bytes that are not UTF-8

                cmd, res = {"raw": f.name}, {"ok": False, "error": f"unreadable: {e}"}
            else:
                res = self.execute(cmd)
            if journal is not None:
                journal.log("operator_command", source="inbox", command=cmd, **res)
            (self.inbox / "done" / f.name).write_text(json.dumps({"command": cmd, **res}, default=str), encoding="utf-8")
            f.unlink(missing_ok=True)
            done.append(res)
        return done

    def save(self):
        from ..fsutil import replace_retry
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state.to_json(), indent=2), encoding="utf-8")
        replace_retry(tmp, self.path)

    # ------------------------------------------------------------------ optional local HTTP
    def serve(self, status: Callable[[], dict], port: int = 8799, journal=None):
        token = os.environ.get("APEX_CONTROL_TOKEN", "")
        if len(token) < 16:
            raise RuntimeError("set APEX_CONTROL_TOKEN (>= 16 chars) to enable the HTTP control port")
        ctl = self

        class H(BaseHTTPRequestHandler):
            def _auth(self) -> bool:
                got = self.headers.get("Authorization", "").removeprefix("Bearer ")
                if not hmac.compare_digest(got.encode(), token.encode()):
                    self._send(401, {"ok": False, "error": "unauthorized"})
                    return False
                return True

            def _send(self, code, body):
                b = json.dumps(body, default=str).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self._auth():
                    self._send(200, {"control": ctl.state.to_json(), **status()} if self.path == "/status"
                               else {"ok": False, "error": "not found"})

            def do_POST(self):
                if not self._auth():
                    return
                if self.path != "/command":
                    return self._send(404, {"ok": False, "error": "not found"})
                try:
                    n = int(self.headers.get("Content-Length", "0"))
                    cmd = json.loads(self.rfile.read(min(n, 65536)))
                except (ValueError, json.JSONDecodeError):
                    return self._send(400, {"ok": False, "error": "bad json"})
                res = ctl.execute(cmd)
                if journal is not None:
                    journal.log("operator_command", source="http", command=cmd, **res)
                self._send(200 if res["ok"] else 400, res)

            def log_message(self, *a):
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    def close(self):
        if self._http:
            self._http.shutdown()
