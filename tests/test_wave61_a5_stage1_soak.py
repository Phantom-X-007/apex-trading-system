"""Wave 61 A5: Stage 1 DISARMED dry-run soak orchestrator (apex/stage1_dry_run_soak.py).

Offline only: every run uses FakeFleetLauncher or a recording stub, a fake clock and tmp_path. No node, no network.
"""
from __future__ import annotations

import ast
import json
import re
from decimal import Decimal
from pathlib import Path

import pytest

import apex.stage1_dry_run_soak as soak

ROOT = Path(__file__).resolve().parents[1]
CLEAN_ENV = {"PATH": "/usr/bin", "APEX_FLEET_LIVE_ARMED": "0", "APEX_MEV_LIVE_ARMED": "0"}


class Clock:
    def __init__(self, start_ms: int = 1_796_000_000_000):
        self.ms = start_ms

    def __call__(self) -> int:
        return self.ms

    def sleep(self, seconds: float) -> None:
        self.ms += int(seconds * 1000) or 1000


class RecordingLauncher(soak.FakeFleetLauncher):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.calls = []

    def plan(self, profile, env):
        self.calls.append(("plan", profile, dict(env)))
        return super().plan(profile, env)

    def start(self, profile, env):
        self.calls.append(("start", profile, dict(env)))
        super().start(profile, env)

    def stop(self):
        self.calls.append(("stop",))
        super().stop()


def _run(tmp_path, plan="tokyo-v3", scenario=None, env=None, duration_s=60, interval_s=5, stop_after=None,
         launcher=None, run_dir=None, resume=False, extra_files=()):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    for rel in extra_files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("1")
    launcher = launcher or RecordingLauncher(root, plan, scenario)
    clock = Clock()
    n = {"polls": 0}

    def stop_flag():
        n["polls"] += 1
        return stop_after is not None and n["polls"] >= stop_after

    cfg = soak.RunConfig(root=root, plan=plan, run_dir=run_dir or tmp_path / "run", duration_s=duration_s,
                         interval_s=interval_s, fake_fleet=True, resume=resume)
    code, report = soak.run_soak(cfg, env=dict(CLEAN_ENV if env is None else env), launcher=launcher,
                                 clock_ms=clock, sleep=clock.sleep, stop_flag=stop_flag,
                                 preflight_overrides={"build": False, "free_bytes": 10 << 30},
                                 say=lambda m: None)
    return code, report, launcher, cfg


# ----------------------------------------------------------------------------------------------- catalog & parity
def test_module_is_paper_only_and_imports_no_live_code():
    assert soak.PAPER_SHADOW_ONLY is True and soak.LIVE_ORDER_CAPABLE is False
    tree = ast.parse((ROOT / "apex" / "stage1_dry_run_soak.py").read_text(encoding="utf-8"))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m and (m.startswith("apex.live") or m.startswith("apex.carry_exec")) for m in mods)
    assert not any(m and m.split(".")[0] in ("web3", "eth_account", "requests", "urllib") for m in mods)


def test_fourteen_sleeves_three_plans_two_arming_paths():
    assert len(soak.SLEEVES) == 14
    union = {s for p in soak.PLANS.values() for s in p["sleeves"]}
    assert union == set(soak.SLEEVE_BY_ID)
    assert {p["profile"] for p in soak.PLANS.values()} == {"tokyo", "tokyo-v3", "solana"}
    assert "mev_bot" in soak.ARMING_PATHS["v25_path"] and "mev_bot_v3" not in soak.ARMING_PATHS["v25_path"]
    assert "mev_bot_v3" in soak.ARMING_PATHS["v3_path"] and "mev_bot" not in soak.ARMING_PATHS["v3_path"]
    assert len(soak.ARMING_PATHS["v3_path"]) == 13 and len(soak.ARMING_PATHS["v25_path"]) == 11


def test_catalog_matches_the_supervisor_table_statically():
    text = (ROOT / "deploy" / "fleet_supervisor.mjs").read_text(encoding="utf-8")
    for sl in soak.SLEEVES:
        line = next((ln for ln in text.splitlines() if f'id: "{sl.id}"' in ln and "Spec(" in ln), None)
        assert line is not None, sl.id
        key = re.search(r'liveArmedKey: "([A-Z0-9_]+)"', line).group(1)
        assert key == sl.arm_keys[0], sl.id
        sf = re.search(r'statusFile: (null|"([^"]+)")', line)
        expected = "keeper_status.json" if sf is None or sf.group(1) == "null" else sf.group(2)
        assert sl.status_file == expected, sl.id
        sd = re.search(r'stateDir: "([^"]+)"', line)
        assert sl.state_dir == (sd.group(1) if sd else sl.id), sl.id
    for plan in soak.PLANS.values():
        prof = re.search(r'"?%s"?: Object\.freeze\(\[(.*?)\]\)' % re.escape(plan["profile"]), text, re.S)
        ids = re.findall(r'"([a-z0-9_]+)"', prof.group(1))
        assert set(ids) == set(plan["sleeves"]), plan["profile"]


# ----------------------------------------------------------------------------------------------- DISARMED primitives
def test_env_arming_violations_reports_names_never_values():
    env = {"APEX_MEV_LIVE_ARMED": "1", "KEEPER_LIVE_ARMED": "0", "PGA_LIVE_ARMED": "", "DISARMED": "1",
           "APEX_CARRY_EXEC_PRODUCTION_OPT_IN": "yes", "X_ALLOW_LIVE": "true", "APEX_FLEET_LIVE_ARMED": " 0 "}
    assert soak.env_arming_violations(env) == ["APEX_CARRY_EXEC_PRODUCTION_OPT_IN", "APEX_MEV_LIVE_ARMED",
                                               "X_ALLOW_LIVE"]


def test_armed_latch_files_found_anywhere_under_state_but_not_in_soak_runs(tmp_path):
    for rel in ("state/mainnet/ARMED", "state/carry/ARMED", "state/paper/x/SOME_ARMED", "state/soak/r/ARMED"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("")
    assert soak.armed_latch_files(tmp_path) == ["state/carry/ARMED", "state/mainnet/ARMED",
                                                "state/paper/x/SOME_ARMED"]


def test_child_env_forces_zero_strips_secrets_and_sleeve_selection():
    env = {"APEX_MEV_LIVE_ARMED": "1", "APEX_OPERATOR_PRIVATE_KEY": "0x" + "ab" * 32, "SOL_KEYPAIR_PATH": "/k",
           "TELEGRAM_BOT_TOKEN": "t", "APEX_FLEET_ONLY": "mev_bot", "APEX_FLEET_PROFILE": "tokyo-mev",
           "APEX_HYPEREVM_RPC_URLS": "https://rpc.example.invalid/KEY", "PATH": "/bin"}
    child, note = soak.build_child_env(env)
    assert child["APEX_MEV_LIVE_ARMED"] == "0" and child["APEX_FLEET_LIVE_ARMED"] == "0"
    for gone in ("APEX_OPERATOR_PRIVATE_KEY", "SOL_KEYPAIR_PATH", "TELEGRAM_BOT_TOKEN", "APEX_FLEET_ONLY",
                 "APEX_FLEET_PROFILE"):
        assert gone not in child
    assert child["APEX_HYPEREVM_RPC_URLS"] and child["PATH"] == "/bin"
    assert "0x" + "ab" * 32 not in json.dumps(note)
    assert note["selection_vars_stripped"] == ["APEX_FLEET_ONLY", "APEX_FLEET_PROFILE"]


# ----------------------------------------------------------------------------------------------- preflight refusals
@pytest.mark.parametrize("env_extra,files,expect", [
    ({"APEX_MEV_V3_LIVE_ARMED": "1"}, (), "ENV_ARMED:APEX_MEV_V3_LIVE_ARMED"),
    ({"APEX_FLEET_LIVE_ARMED": "1"}, (), "ENV_ARMED:APEX_FLEET_LIVE_ARMED"),
    ({}, ("state/mainnet/ARMED",), "ARMED_FILE:state/mainnet/ARMED"),
    ({}, ("state/carry/ARMED",), "ARMED_FILE:state/carry/ARMED"),
    ({}, ("state/paper/GLOBAL_HALT",), "GLOBAL_HALT_PRESENT"),
    ({}, ("state/paper/keepers_evm/HALT",), "SLEEVE_HALT:keepers_evm"),
])
def test_run_refuses_before_starting_anything(tmp_path, env_extra, files, expect):
    code, report, launcher, cfg = _run(tmp_path, env={**CLEAN_ENV, **env_extra}, extra_files=files)
    assert code == soak.EXIT_REFUSED and report["verdict"] == "REFUSED"
    assert expect in report["refusals"]
    assert launcher.calls == []  # neither plan nor start was reached
    assert not (cfg.run_dir / "samples.jsonl").exists()
    pf = json.loads((cfg.run_dir / "preflight.json").read_text())
    assert pf["ok"] is False
    for v in env_extra.values():
        assert f"={v}" not in json.dumps(pf)


def test_preflight_disk_and_build_blockers(tmp_path):
    rep = soak.preflight(tmp_path, "tokyo-v3", CLEAN_ENV, node_major=20, free_bytes=1)
    assert "DISK_LOW" in rep["refusals"] and "BUILD:node_runtime" in rep["refusals"]
    assert "BUILD:mev_bot_node_modules" in rep["refusals"] and "BUILD:supervisor_entry" in rep["refusals"]
    eu = soak.preflight(tmp_path, "eu-solana", CLEAN_ENV, node_major=22, free_bytes=10 << 30)
    assert not any("mev_bot" in r for r in eu["refusals"])
    strict = soak.preflight(tmp_path, "eu-solana", CLEAN_ENV, node_major=22, free_bytes=10 << 30, require_build=True)
    assert "BUILD:rust_apex_napi" in strict["refusals"]


def test_secret_values_never_reach_preflight_output(tmp_path):
    secret = "suiprivkey1qqqqsecretvalue"
    rep = soak.preflight(tmp_path, "tokyo-v25", {**CLEAN_ENV, "SUI_PRIVATE_KEY": secret}, node_major=22,
                         free_bytes=10 << 30)
    text = json.dumps(rep)
    assert secret not in text and "SUI_PRIVATE_KEY" in text


def test_coverage_refuses_missing_disabled_or_armed_sleeves():
    good = soak.FakeFleetLauncher(Path("."), "eu-solana").plan("solana", {})
    assert soak.plan_coverage("eu-solana", good)["ok"]
    missing = {**good, "bots": [b for b in good["bots"] if b["id"] != "meme_jito_bot"]}
    assert soak.plan_coverage("eu-solana", missing)["missing"] == ["meme_jito_bot:absent"]
    armed = {**good, "fleet_live_armed": True}
    assert "SUPERVISOR_PLAN_FLEET_LIVE_ARMED" in soak.plan_coverage("eu-solana", armed)["problems"]
    bot_armed = {**good, "bots": [{**good["bots"][0], "live_armed_effective": "1"}, good["bots"][1]]}
    assert "SUPERVISOR_PLAN_ARMED:sol_jito_bot" in soak.plan_coverage("eu-solana", bot_armed)["problems"]
    extra = {**good, "bots": good["bots"] + [{"id": "mev_bot", "enabled": True, "deployed": True}]}
    assert "UNEXPECTED_SLEEVE:mev_bot" in soak.plan_coverage("eu-solana", extra)["problems"]


def test_coverage_failure_refuses_the_run(tmp_path):
    class Missing(RecordingLauncher):
        def plan(self, profile, env):
            p = super().plan(profile, env)
            p["bots"] = p["bots"][1:]
            return p

    root = tmp_path / "root"
    root.mkdir()
    code, report, launcher, _ = _run(tmp_path, launcher=Missing(root, "tokyo-v3"))
    assert code == soak.EXIT_REFUSED and "COVERAGE:mev_bot_v3:absent" in report["refusals"]
    assert [c[0] for c in launcher.calls] == ["plan"]


# ----------------------------------------------------------------------------------------------- full fake runs
def test_clean_fake_soak_passes_every_sleeve_and_is_durable(tmp_path):
    code, report, launcher, cfg = _run(tmp_path, env={**CLEAN_ENV, "APEX_FLEET_ONLY": "mev_bot",
                                                      "SOME_API_KEY": "k"})
    assert code == soak.EXIT_OK, report["sleeve_verdicts"]
    assert report["verdict"] == soak.V_PASS
    assert set(report["sleeve_verdicts"]) == set(soak.PLANS["tokyo-v3"]["sleeves"])
    assert all(v == soak.V_PASS for v in report["sleeve_verdicts"].values())
    start = next(c for c in launcher.calls if c[0] == "start")
    assert start[1] == "tokyo-v3" and start[2]["APEX_FLEET_LIVE_ARMED"] == "0"
    assert "APEX_FLEET_ONLY" not in start[2] and "SOME_API_KEY" not in start[2]
    assert launcher.calls[-1] == ("stop",)
    lines = (cfg.run_dir / "samples.jsonl").read_text().splitlines()
    assert len(lines) == report["samples"] >= 13
    assert json.loads((cfg.run_dir / "report.json").read_text())["verdict"] == soak.V_PASS
    md = (cfg.run_dir / "report.md").read_text()
    assert "mev_bot_atom" in md and "**PASS**" in md
    atom = report["sleeves"]["mev_bot_atom"]
    assert any(g["gate"] == "status_present" for g in atom["gates"])  # idle sleeve: presence, not freshness
    cum = report["sleeves"]["mev_bot_v3"]["metrics"]["cumulative_delta"]
    assert cum["opportunitiesSeenTotal"] > 0  # soakMetrics block was preferred


def test_armed_mid_soak_aborts_and_fails(tmp_path):
    code, report, launcher, _ = _run(tmp_path, scenario={"armed_at_poll": 3})
    assert code == soak.EXIT_FAILED and report["verdict"] == soak.V_FAIL
    assert report["meta"]["abort_reason"].startswith("ARMED_DURING_SOAK:SUPERVISOR_FLEET_LIVE_ARMED")
    gates = {g["gate"]: g["status"] for g in report["plan_gates"]}
    assert gates["fleet_disarmed"] == "FAIL" and gates["run_not_aborted"] == "FAIL"
    assert launcher.calls[-1] == ("stop",)
    assert report["samples"] == 3


def test_armed_file_appearing_mid_soak_aborts(tmp_path):
    class Arming(RecordingLauncher):
        def poll(self, now_ms):
            r = super().poll(now_ms)
            if self.polls == 2:
                p = self.root / "state" / "mainnet" / "ARMED"
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("")
            return r

    root = tmp_path / "root"
    root.mkdir()
    code, report, _, _ = _run(tmp_path, launcher=Arming(root, "eu-solana"), plan="eu-solana")
    assert code == soak.EXIT_FAILED
    assert "ARMED_FILE:state/mainnet/ARMED" in report["meta"]["abort_reason"]


def test_sleeve_reporting_live_armed_true_is_a_breach(tmp_path):
    class LiveFlag(RecordingLauncher):
        def poll(self, now_ms):
            r = super().poll(now_ms)
            p = self.root / "state" / "paper" / "sol_jito_bot" / "keeper_status.json"
            obj = json.loads(p.read_text())
            obj["liveArmed"] = True
            p.write_text(json.dumps(obj))
            return r

    root = tmp_path / "root"
    root.mkdir()
    code, report, _, _ = _run(tmp_path, launcher=LiveFlag(root, "eu-solana"), plan="eu-solana")
    assert code == soak.EXIT_FAILED
    assert report["sleeve_verdicts"]["sol_jito_bot"] == soak.V_FAIL
    assert report["sleeve_verdicts"]["meme_jito_bot"] == soak.V_INCOMPLETE  # aborted early, but not in breach


def test_crash_loop_rpc_errors_stale_quiet_and_slow_sleeves(tmp_path):
    scenario = {"crash": {"keepers_evm": 2}, "rpc_error": {"univ4_fluid_bot": 1, "oracle_rebase_bot": 30},
                "stale": ["evm_hidden_edges_bot"], "quiet": ["pga_gas_optimizer"],
                "latency_ms": {"hypercore_evm_arb": 5000, "stablecoin_depeg_bot": 4000}}
    code, report, _, cfg = _run(tmp_path, scenario=scenario, duration_s=120, interval_s=2)
    v = report["sleeve_verdicts"]
    gates = {sid: {g["gate"]: g["status"] for g in s["gates"]} for sid, s in report["sleeves"].items()}
    assert code == soak.EXIT_FAILED and report["verdict"] == soak.V_FAIL
    assert gates["keepers_evm"]["restarts"] == "FAIL" and gates["keepers_evm"]["uptime"] == "FAIL"
    assert gates["univ4_fluid_bot"]["rpc_errors"] == "FAIL"
    assert gates["oracle_rebase_bot"]["rpc_errors"] == "WARN" and v["oracle_rebase_bot"] == soak.V_WARN
    assert gates["evm_hidden_edges_bot"]["status_fresh"] == "FAIL"
    assert gates["pga_gas_optimizer"]["opportunity_visibility"] == "WARN" and v["pga_gas_optimizer"] == soak.V_WARN
    assert gates["hypercore_evm_arb"]["latency_p95"] == "FAIL"  # ceiling 2000, warn to 3000
    assert gates["stablecoin_depeg_bot"]["latency_p95"] == "WARN"  # ceiling 3000, warn to 4500
    assert v["sui_mev_bot"] == soak.V_PASS
    # RPC URLs (and their key path) never reach samples or reports
    for name in ("samples.jsonl", "report.json", "report.md"):
        assert "/KEY" not in (cfg.run_dir / name).read_text()
    assert "rpc.example.invalid/***" in (cfg.run_dir / "report.json").read_text()


def test_operator_stop_before_the_window_is_incomplete(tmp_path):
    code, report, launcher, _ = _run(tmp_path, plan="eu-solana", duration_s=3600, interval_s=30, stop_after=4)
    assert code == soak.EXIT_FAILED and report["verdict"] == soak.V_INCOMPLETE
    assert report["meta"]["abort_reason"] == "STOPPED_BY_OPERATOR"
    assert all(v == soak.V_INCOMPLETE for v in report["sleeve_verdicts"].values())
    assert launcher.calls[-1] == ("stop",)


def test_resume_continues_the_same_window_and_guards_the_run_dir(tmp_path):
    run_dir = tmp_path / "run"
    code, first, _, _ = _run(tmp_path, plan="eu-solana", duration_s=100, interval_s=10, stop_after=3,
                             run_dir=run_dir)
    assert first["verdict"] == soak.V_INCOMPLETE
    code, again, _, _ = _run(tmp_path, plan="eu-solana", duration_s=100, interval_s=10, run_dir=run_dir)
    assert code == soak.EXIT_REFUSED and again["refusals"] == ["RUN_DIR_NOT_EMPTY"]
    code, wrong, _, _ = _run(tmp_path, plan="tokyo-v25", duration_s=100, interval_s=10, run_dir=run_dir,
                             resume=True)
    assert code == soak.EXIT_REFUSED and wrong["refusals"] == ["RESUME_PLAN_MISMATCH"]
    code, resumed, _, _ = _run(tmp_path, plan="eu-solana", duration_s=100, interval_s=10, run_dir=run_dir,
                               resume=True)
    assert resumed["meta"]["resumed_from_samples"] == 3
    assert resumed["samples"] > 3 and resumed["window_s"] >= 0


def test_torn_sample_line_is_skipped(tmp_path):
    p = tmp_path / "samples.jsonl"
    p.write_text(json.dumps({"schema": soak.SAMPLE_SCHEMA, "seq": 0, "t_ms": 1, "plan": "eu-solana",
                             "sleeves": {}}) + "\n" + '{"schema": "apex.stage1_dry_r')
    assert len(soak.load_samples(p)) == 1


# ----------------------------------------------------------------------------------------------- metric extraction
def test_extract_metrics_on_real_bot_status_shapes():
    univ4 = {"liveArmed": False, "rpcError": None, "engines": {
        "univ4": {"executableCount": 1, "bestNetProfitUsd": 17.401326},
        "fluid": {"executableCount": 2, "bestNetProfitUsd": 1495.978015},
        "redstoneOev": {"biddableCount": 1, "bestNetAfterBidUsd": 97.3}}}
    m = soak.extract_metrics(soak.SLEEVE_BY_ID["univ4_fluid_bot"], univ4)
    assert m["source"] == "explicit" and m["opportunities"] == 4
    assert m["sim_profit_usd"] == Decimal("1610.679341") and m["rpc_ok"] is True and m["live_flag"] is False
    depeg = {"scanner": {"status": "OK", "error": None, "summary": {"actionable": 11, "totalNetProfitUsd": 5816.911057}}}
    m = soak.extract_metrics(soak.SLEEVE_BY_ID["stablecoin_depeg_bot"], depeg)
    assert m["opportunities"] == 11 and m["sim_profit_usd"] == Decimal("5816.911057")
    arb = {"scanner": {"error": "timeout at https://rpc.example.invalid/abc?key=1", "summary": {"track1Actionable": 7}}}
    m = soak.extract_metrics(soak.SLEEVE_BY_ID["hypercore_evm_arb"], arb)
    assert m["opportunities"] == 7 and m["rpc_ok"] is False and "abc" not in m["error"]
    mev = {"latencySamplesMs": [100, 200, 300, 400, 1000], "liveArmed": False}
    m = soak.extract_metrics(soak.SLEEVE_BY_ID["mev_bot"], mev)
    assert m["latency_ms"] == Decimal("880.0")
    generic = {"x": {"y": {"executableCount": 2}}, "z": [{"bestNetProfitUsd": "3.5"}]}
    m = soak.extract_metrics(soak.SLEEVE_BY_ID["oracle_rebase_bot"], generic)
    assert m["source"] == "generic" and m["opportunities"] == 2 and m["sim_profit_usd"] == Decimal("3.5")
    nan = soak.extract_metrics(soak.SLEEVE_BY_ID["mev_bot"], {"latencyMs": float("nan")})
    assert nan["latency_ms"] is None


def test_soak_metrics_block_is_preferred():
    obj = {"soakMetrics": {"schema": soak.SOAK_METRICS_SCHEMA, "cyclesTotal": 10, "opportunitiesSeenTotal": 4,
                           "simulatedNetProfitUsdMicroTotal": 2_500_000, "rpcCallsTotal": 100, "rpcErrorsTotal": 1,
                           "errorsTotal": 0, "scanLatencyMs": {"p50": 50, "p95": 90}},
           "engines": {"x": {"executableCount": 99}}}
    m = soak.extract_metrics(soak.SLEEVE_BY_ID["keepers_evm"], obj)
    assert m["source"] == "soakMetrics" and m["cumulative"]["opportunitiesSeenTotal"] == 4
    assert m["latency_ms"] == Decimal(90) and m["opportunities"] is None


# ----------------------------------------------------------------------------------------------- merge & CLI
def _report(plan, verdict, fake=False, ended="2026-12-05T00:00:00Z"):
    return {"schema": soak.REPORT_SCHEMA, "plan": plan, "ended_utc": ended, "window_s": 86400,
            "meta": {"fake_fleet": fake},
            "sleeves": {sid: {"verdict": verdict} for sid in soak.PLANS[plan]["sleeves"]}}


def test_merge_matrix_paths_and_fake_runs_never_count():
    mx = soak.merge_reports([_report("tokyo-v3", soak.V_PASS), _report("eu-solana", soak.V_WARN)])
    assert mx["arming_paths"]["v3_path"]["ready_for_owner_arming_review"] is True
    assert mx["arming_paths"]["v25_path"]["blocking_sleeves"] == ["mev_bot"]
    assert mx["stage1_all_14_soaked"] is False and mx["sleeves"]["mev_bot"]["verdict"] == soak.V_NOT_SOAKED
    full = soak.merge_reports([_report("tokyo-v3", soak.V_PASS), _report("eu-solana", soak.V_PASS),
                               _report("tokyo-v25", soak.V_PASS, ended="2026-12-06T00:00:00Z")])
    assert full["stage1_all_14_soaked"] is True
    fake = soak.merge_reports([_report("tokyo-v3", soak.V_PASS, fake=True), _report("eu-solana", soak.V_PASS)])
    assert fake["arming_paths"]["v3_path"]["ready_for_owner_arming_review"] is False
    later_fail = soak.merge_reports([_report("tokyo-v3", soak.V_PASS),
                                     _report("tokyo-v25", soak.V_FAIL, ended="2026-12-06T00:00:00Z")])
    assert later_fail["sleeves"]["keepers_evm"]["verdict"] == soak.V_FAIL


def test_cli_preflight_refuses_armed_env_with_exit_2(tmp_path, capsys):
    code = soak.main(["preflight", "--plan", "eu-solana", "--root", str(tmp_path), "--json"],
                     env={"SOL_JITO_LIVE_ARMED": "1"})
    out = json.loads(capsys.readouterr().out)
    assert code == soak.EXIT_REFUSED and "ENV_ARMED:SOL_JITO_LIVE_ARMED" in out["refusals"]


def test_cli_fake_fleet_run_then_evaluate(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(soak.time, "sleep", lambda s: None)
    t = {"ms": 1_796_000_000_000}

    def fake_now():
        t["ms"] += 1000
        return t["ms"]

    monkeypatch.setattr(soak, "_now_ms", fake_now)
    run_dir = tmp_path / "run"
    code = soak.main(["run", "--plan", "eu-solana", "--fake-fleet", "--duration-s", "10", "--interval-s", "1",
                      "--run-dir", str(run_dir)], env=dict(CLEAN_ENV))
    assert code == soak.EXIT_OK
    # W62 D3: the fleet writes the dedicated soak state root, never <root>/state/paper
    assert (run_dir / "fake_root" / "state" / "soak" / "stage1" / "paper_state" / "fleet_supervisor_status.json").exists()
    assert not (run_dir / "fake_root" / "state" / "paper").exists()
    code = soak.main(["evaluate", str(run_dir)])
    assert code == soak.EXIT_OK and "eu-solana" in capsys.readouterr().out
    code = soak.main(["run", "--plan", "eu-solana", "--duration-s", "5", "--interval-s", "10"], env=dict(CLEAN_ENV))
    assert code == soak.EXIT_REFUSED


# ----------------------------------------------------------------------------------------------- W61 B10 follow-up
def _gates(report, sid):
    return {g["gate"]: g for g in report["sleeves"][sid]["gates"]}


def _row(state="RUNNING", **kw):
    base = {"state": state, "total_failures": 0, "status_file": "OK", "status_fresh": True, "fingerprint": None,
            "error": None, "latency_ms": "100", "opportunities": 1, "cumulative": None}
    base.update(kw)
    return base


def _samples(sid, rows, t0=1_796_000_000_000, step_ms=60_000):
    return [{"schema": soak.SAMPLE_SCHEMA, "seq": i, "t_ms": t0 + i * step_ms, "plan": "x", "armed_violations": [],
             "sleeves": {sid: r}} for i, r in enumerate(rows)]


def test_soak_metrics_v1_and_v2_are_read_and_unknown_schemas_are_not():
    assert soak.SOAK_METRICS_SCHEMA == "apex.soak_metrics.v1"
    assert set(soak.SOAK_METRICS_SCHEMAS) == {"apex.soak_metrics.v1", "apex.soak_metrics.v2"}
    for schema in soak.SOAK_METRICS_SCHEMAS:
        obj = {"soakMetrics": {"schema": schema, "sinceMs": 1_796_000_000_000, "cyclesTotal": 3,
                               "opportunitiesSeenTotal": 2, "simulatedNetProfitUsdMicroTotal": "-1500000"}}
        m = soak.extract_metrics(soak.SLEEVE_BY_ID["sui_mev_bot"], obj)
        assert m["source"] == "soakMetrics", schema
        assert m["cumulative"]["cyclesTotal"] == 3 and m["cumulative"]["sinceMs"] == 1_796_000_000_000
        assert m["cumulative"]["simulatedNetProfitUsdMicroTotal"] == -1_500_000
    other = soak.extract_metrics(soak.SLEEVE_BY_ID["sui_mev_bot"],
                                 {"soakMetrics": {"schema": "apex.soak_metrics.v9", "cyclesTotal": 3}})
    assert other["source"] != "soakMetrics" and other["cumulative"] is None


def test_fake_run_with_v2_blocks_reads_cumulative_totals(tmp_path):
    code, report, _, _ = _run(tmp_path, scenario={"soak_schema": "apex.soak_metrics.v2"})
    assert code == soak.EXIT_OK, report["sleeve_verdicts"]
    m = report["sleeves"]["mev_bot_v3"]["metrics"]
    assert m["metric_sources"] == ["soakMetrics"] and m["cumulative_delta"]["opportunitiesSeenTotal"] > 0


def test_cumulative_totals_survive_a_bot_restart():
    # counters restart from 0 with a new sinceMs: the increase after the restart is kept, not dropped
    cums = [{"sinceMs": 1, "cyclesTotal": 10, "simulatedNetProfitUsdMicroTotal": 500},
            {"sinceMs": 1, "cyclesTotal": 15, "simulatedNetProfitUsdMicroTotal": 300},  # net profit may go down
            {"sinceMs": 2, "cyclesTotal": 4, "simulatedNetProfitUsdMicroTotal": 900},  # restarted: +4, +900
            {"sinceMs": 2, "cyclesTotal": 6, "simulatedNetProfitUsdMicroTotal": 1000}]
    delta, restarts = soak._cumulative_window(cums)
    assert delta["cyclesTotal"] == 5 + 4 + 2 and restarts == 1
    assert delta["simulatedNetProfitUsdMicroTotal"] == -200 + 900 + 100
    # rows sampled before sinceMs was recorded: a drop of a monotone counter still marks the restart
    legacy, _ = soak._cumulative_window([{"cyclesTotal": 10}, {"cyclesTotal": 3}, {"cyclesTotal": 5}])
    assert legacy["cyclesTotal"] == 3 + 2
    assert soak._counter_delta([None, None]) is None and soak._counter_delta([7]) == 0
    assert soak._counter_delta([5, 8, 2, 3]) == 3 + 2 + 1  # supervisor restart: counts again from 0


def test_fake_run_bot_restart_keeps_the_window_total(tmp_path):
    code, report, _, _ = _run(tmp_path, scenario={"bot_restart_at_poll": 5})
    m = report["sleeves"]["mev_bot_v3"]["metrics"]
    n = report["samples"]
    assert m["bot_counter_restarts"] == 1
    assert m["cumulative_delta"]["cyclesTotal"] == n - 1  # one cycle per poll, nothing lost across the restart


def test_meme_liveness_is_judged_by_the_reader_clock_never_a_persisted_flag(tmp_path):
    sl = soak.SLEEVE_BY_ID["meme_jito_bot"]
    assert sl.loop_heartbeat_max_age_s == soak.LOOP_HEARTBEAT_MAX_AGE_S == 3 * soak.MEME_HEARTBEAT_CADENCE_S == 45
    assert sl.heartbeat is False and sl.status_file == "keeper_status.json"
    now = 1_796_000_000_000
    d = tmp_path / "state" / "paper" / "meme_jito_bot"
    d.mkdir(parents=True)
    for age_ms, alive in ((0, True), (45_000, True), (45_001, False), (600_000, False), (-6_000, False)):
        (d / "keeper_status.json").write_text(json.dumps({
            "liveArmed": False, "heartbeat_ms": now - age_ms,
            "loop": {"iterations": 9, "lastLoopMs": now - age_ms, "writtenMs": now, "alive": True}}))
        row = soak.take_sample(tmp_path, "eu-solana", 0, now, soak.Thresholds())["sleeves"]["meme_jito_bot"]
        assert row["loop_heartbeat_age_ms"] == age_ms and row["loop_alive"] is alive, age_ms
    (d / "keeper_status.json").write_text(json.dumps({"liveArmed": False, "loop": {"alive": True}}))
    row = soak.take_sample(tmp_path, "eu-solana", 0, now, soak.Thresholds())["sleeves"]["meme_jito_bot"]
    assert row["loop_heartbeat_age_ms"] is None and row["loop_alive"] is False
    # other sleeves carry no loop fields
    assert "loop_alive" not in soak.take_sample(tmp_path, "eu-solana", 0, now, soak.Thresholds())["sleeves"]["sol_jito_bot"]


def test_meme_loop_heartbeat_gate_in_fake_runs(tmp_path):
    (tmp_path / "ok").mkdir()
    (tmp_path / "hung").mkdir()
    code, report, _, _ = _run(tmp_path / "ok", plan="eu-solana", duration_s=300, interval_s=10)
    g = _gates(report, "meme_jito_bot")["loop_heartbeat"]
    assert g["status"] == soak.PASS and g["measured"] == "1.0000"
    assert report["sleeve_verdicts"]["meme_jito_bot"] == soak.V_PASS
    # the loop hangs at poll 3 while the writer keeps writing (and still claims loop.alive: true)
    code, report, _, _ = _run(tmp_path / "hung", plan="eu-solana", duration_s=300, interval_s=10,
                              scenario={"hung_loop": {"meme_jito_bot": 3}})
    g = _gates(report, "meme_jito_bot")["loop_heartbeat"]
    assert g["status"] == soak.FAIL and report["sleeve_verdicts"]["meme_jito_bot"] == soak.V_FAIL
    assert report["sleeves"]["meme_jito_bot"]["metrics"]["loop_heartbeat_max_age_ms"] > 45_000
    assert report["sleeve_verdicts"]["sol_jito_bot"] == soak.V_PASS


def test_meme_without_heartbeat_ms_warns_instead_of_passing():
    rows = [_row(loop_heartbeat_age_ms=None, loop_alive=False) for _ in range(5)]
    r = soak.evaluate_sleeve("meme_jito_bot", _samples("meme_jito_bot", rows), 300, 60,
                             soak.Thresholds().scaled(300))
    g = {x["gate"]: x for x in r["gates"]}
    assert g["loop_heartbeat"]["status"] == soak.WARN and "pre-W61 B10" in g["loop_heartbeat"]["note"]
    assert r["verdict"] == soak.V_WARN


def test_uptime_and_restarts_use_supervisor_running_totals_when_published():
    # every sample happens to see RUNNING (sample ratio 1.0), but the supervisor's running total says up half the time
    rows = [_row(cumulative_uptime_ms=i * 30_000, restarts_total=i, deadman_stops_total=0) for i in range(6)]
    r = soak.evaluate_sleeve("keepers_evm", _samples("keepers_evm", rows), 300, 60, soak.Thresholds().scaled(300))
    g = {x["gate"]: x for x in r["gates"]}
    assert g["uptime"]["status"] == soak.FAIL and g["uptime"]["measured"] == "0.5000"
    assert "cumulative_uptime_ms" in g["uptime"]["note"]
    assert g["restarts"]["measured"] == 5 and g["restarts"]["status"] == soak.FAIL
    assert "supervisor_restarts_total" in g["restarts"]["note"]
    assert g["deadman_stops"]["status"] == soak.PASS
    assert r["metrics"]["uptime_source"] == "supervisor_cumulative_uptime_ms"
    # a supervisor restart resets its totals: the increase after the reset still counts
    rows = [_row(cumulative_uptime_ms=v, restarts_total=k, deadman_stops_total=d)
            for v, k, d in ((0, 0, 0), (60_000, 0, 0), (120_000, 0, 0), (50_000, 1, 1), (110_000, 1, 1),
                            (170_000, 1, 1))]
    r = soak.evaluate_sleeve("keepers_evm", _samples("keepers_evm", rows), 300, 60, soak.Thresholds().scaled(300))
    g = {x["gate"]: x for x in r["gates"]}
    assert g["uptime"]["measured"] == str((Decimal(290_000) / Decimal(300_000)).quantize(Decimal("0.0001")))
    assert g["restarts"]["measured"] == 1 and g["restarts"]["status"] == soak.PASS
    assert g["deadman_stops"]["status"] == soak.WARN and r["metrics"]["deadman_stops"] == 1


def test_idle_sleeve_and_legacy_supervisor_keep_the_sample_based_gates(tmp_path):
    rows = [_row(state="IDLE_DISARMED", cumulative_uptime_ms=0, restarts_total=0) for _ in range(5)]
    r = soak.evaluate_sleeve("mev_bot_atom", _samples("mev_bot_atom", rows), 300, 60, soak.Thresholds().scaled(300))
    g = {x["gate"]: x for x in r["gates"]}
    assert g["uptime"]["status"] == soak.PASS and r["metrics"]["uptime_source"] == "sample_states"
    code, report, _, _ = _run(tmp_path, scenario={"legacy_supervisor": True, "crash": {"keepers_evm": 2}},
                              duration_s=120, interval_s=2)
    g = _gates(report, "keepers_evm")
    m = report["sleeves"]["keepers_evm"]["metrics"]
    assert m["uptime_source"] == "sample_states" and m["restart_source"] == "supervisor_total_failures"
    assert g["uptime"]["status"] == soak.FAIL and g["restarts"]["status"] == soak.FAIL
    assert g["deadman_stops"]["status"] == soak.NA
    assert report["sleeve_verdicts"]["sui_mev_bot"] == soak.V_PASS


def test_fake_run_counts_deadman_stops_from_the_supervisor(tmp_path):
    code, report, _, _ = _run(tmp_path, scenario={"deadman": {"sui_mev_bot": 20}}, duration_s=120, interval_s=2)
    g = _gates(report, "sui_mev_bot")
    m = report["sleeves"]["sui_mev_bot"]["metrics"]
    assert g["deadman_stops"]["status"] == soak.WARN and m["deadman_stops"] >= 2
    assert m["restart_source"] == "supervisor_restarts_total" and m["restarts"] == m["deadman_stops"]
    assert m["uptime_source"] == "supervisor_cumulative_uptime_ms"


def test_simulated_profit_is_reported_as_an_upper_bound(tmp_path):
    code, report, _, cfg = _run(tmp_path)
    assert "UPPER BOUND" in report["sim_profit_note"]
    m = report["sleeves"]["mev_bot_v3"]["metrics"]
    assert m["sim_profit_is_upper_bound"] is True and "UPPER BOUND" in m["sim_profit_note"]
    md = (cfg.run_dir / "report.md").read_text(encoding="utf-8")
    assert "Sim profit USD (upper bound)" in md and "never realised PnL" in md and "≤ sum " in md
