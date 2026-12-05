"""W65: the Stage 1 soak gate (audit R-004 / FLEET-1 / ALARM-5 / EARN-1 / GPTBLIND-9, R-117 soak half, N-004, N-005).

Offline only: FakeFleetLauncher stand-ins, a fake clock and tmp_path. No node, no network, no key is ever opened.
"""
from __future__ import annotations

import json

import apex.stage1_dry_run_soak as soak

ENV = {"PATH": "/usr/bin", "APEX_FLEET_LIVE_ARMED": "0"}


class Clock:
    def __init__(self):
        self.ms = 1_796_000_000_000

    def __call__(self):
        return self.ms

    def sleep(self, s):
        self.ms += int(s * 1000) or 1000


def _run(tmp_path, plan="eu-solana", duration_s=60, interval_s=5, fake_fleet=False, scenario=None, env=None,
         run_dir=None):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    clock = Clock()
    cfg = soak.RunConfig(root=root, plan=plan, run_dir=run_dir or tmp_path / f"run_{plan}", duration_s=duration_s,
                         interval_s=interval_s, fake_fleet=fake_fleet)
    # fake_fleet=False with the fake launcher = the audit's stand-in for the real supervisor path
    return soak.run_soak(cfg, env=dict(env or ENV), launcher=soak.FakeFleetLauncher(root, plan, scenario),
                         clock_ms=clock, sleep=clock.sleep,
                         preflight_overrides={"build": False, "free_bytes": 10 << 30}, say=lambda m: None)


def test_60s_real_run_reads_incomplete_never_pass(tmp_path):
    code, rep = _run(tmp_path, duration_s=60)
    assert rep["verdict"] == soak.V_INCOMPLETE and code == soak.EXIT_FAILED
    assert rep["thresholds"]["min_duration_s"] == 86_400
    assert rep["soak_evidence"] == soak.EVIDENCE_SHORT and rep["counts_as_soak"] is False
    assert "NOT A SOAK" in (tmp_path / "run_eu-solana" / "report.md").read_text(encoding="utf-8")
    # evaluate() itself refuses scaled thresholds for a non-fake run, and so does the evaluate CLI
    samples = soak.load_samples(tmp_path / "run_eu-solana" / "samples.jsonl")
    again = soak.evaluate(samples, "eu-solana", interval_s=5, thresholds=soak.Thresholds().scaled(60), meta={})
    assert again["verdict"] == soak.V_INCOMPLETE
    assert soak.main(["evaluate", str(tmp_path / "run_eu-solana")]) == soak.EXIT_FAILED


def test_fake_fleet_may_scale_but_is_labelled_and_never_merged(tmp_path):
    code, rep = _run(tmp_path, duration_s=60, fake_fleet=True)
    assert rep["verdict"] == soak.V_PASS and rep["soak_evidence"] == soak.EVIDENCE_SELF_TEST
    assert rep["counts_as_soak"] is False
    assert "HARNESS SELF-TEST — NOT A SOAK" in (tmp_path / "run_eu-solana" / "report.md").read_text(encoding="utf-8")
    assert soak.merge_reports([rep])["sleeves"]["sol_jito_bot"]["soaked"] is False


def test_full_24h_real_window_passes_and_counts(tmp_path):
    reps = [_run(tmp_path, plan=p, duration_s=86_400, interval_s=600)[1] for p in ("tokyo-v3", "eu-solana")]
    assert all(r["verdict"] == soak.V_PASS and r["counts_as_soak"] for r in reps)
    mx = soak.merge_reports(reps)
    assert mx["arming_paths"]["v3_path"]["ready_for_owner_arming_review"] is True
    m = reps[1]["sleeves"]["sol_jito_bot"]["metrics"]
    assert m["candidates_evaluated_sampled"] > 0 and m["plans_accepted_sampled"] > 0


def test_merge_treats_windows_under_24h_as_not_soaked():
    def rep(plan, window):
        return {"schema": soak.REPORT_SCHEMA, "plan": plan, "ended_utc": "2026-12-05T00:00:00Z", "window_s": window,
                "meta": {"fake_fleet": False}, "sleeves": {s: {"verdict": soak.V_PASS} for s in soak.PLANS[plan]["sleeves"]}}
    short = soak.merge_reports([rep("tokyo-v3", 3300), rep("eu-solana", 60)])
    assert short["arming_paths"]["v3_path"]["ready_for_owner_arming_review"] is False
    assert "sol_jito_bot" in short["arming_paths"]["v3_path"]["blocking_sleeves"]
    assert short["sleeves"]["sol_jito_bot"]["soaked"] is False
    full = soak.merge_reports([rep("tokyo-v3", 86_400), rep("eu-solana", 86_400)])
    assert full["arming_paths"]["v3_path"]["ready_for_owner_arming_review"] is True


def test_bot_whose_gate_accepts_zero_plans_fails_quiet_stays_warn(tmp_path):
    _, rep = _run(tmp_path, plan="tokyo-v3", duration_s=120, interval_s=2, fake_fleet=True,
                  scenario={"refuse_all": ["oracle_rebase_bot"], "quiet": ["pga_gas_optimizer"]})
    g = {x["gate"]: x for x in rep["sleeves"]["oracle_rebase_bot"]["gates"]}
    assert g["accepted_plans"]["status"] == soak.FAIL and "ZERO_ACCEPTED_PLANS" in g["accepted_plans"]["note"]
    assert rep["sleeve_verdicts"]["oracle_rebase_bot"] == soak.V_FAIL and rep["verdict"] == soak.V_FAIL
    q = {x["gate"]: x for x in rep["sleeves"]["pga_gas_optimizer"]["gates"]}
    assert q["opportunity_visibility"]["status"] == soak.WARN  # kept at WARN (quiet market)
    assert q["accepted_plans"]["status"] == soak.WARN and q["accepted_plans"]["measured"]["evaluated"] == 0
    assert rep["sleeve_verdicts"]["pga_gas_optimizer"] == soak.V_WARN


def _rows(n, **extra):
    return [{"t_ms": 1_796_000_000_000 + i * 60_000, "armed_violations": [], "sleeves": {"keepers_evm": {
        "state": "RUNNING", "status_file": "OK", "status_fresh": True, "fingerprint": str(i), **extra}}}
        for i in range(n)]


def test_negative_simulated_net_profit_and_unmeasured_gate_cannot_read_pass():
    neg = soak.evaluate_sleeve("keepers_evm", _rows(6, opportunities=2, sim_profit_usd="-4.5", candidates_evaluated=1,
                                                   plans_accepted=1), 300, 60, soak.Thresholds().scaled(300))
    g = {x["gate"]: x for x in neg["gates"]}
    assert g["sim_net_profit"]["status"] == soak.WARN and neg["verdict"] == soak.V_WARN
    blind = soak.evaluate_sleeve("keepers_evm", _rows(6, opportunities=2, sim_profit_usd="1"), 300, 60,
                                 soak.Thresholds().scaled(300))
    assert {x["gate"]: x for x in blind["gates"]}["accepted_plans"]["status"] == soak.WARN
    assert blind["verdict"] == soak.V_WARN
    assert soak.extract_metrics(soak.SLEEVE_BY_ID["keepers_evm"], {"nextgenRouter": {"plannedCount": 3,
                                "acceptedCount": 0}})["plans_accepted"] == 0


def test_run_dir_inside_go_live_state_is_refused_before_writing(tmp_path):
    root = tmp_path / "root"
    for rel in ("state/paper/soak_run", "state/mainnet/soak_run"):
        code, rep = _run(tmp_path, duration_s=60, run_dir=root / rel)
        assert code == soak.EXIT_REFUSED and rep["refusals"][0].startswith("RUN_DIR_IN_GO_LIVE_STATE")
        assert not (root / rel).exists()
    code = soak.main(["run", "--plan", "eu-solana", "--fake-fleet", "--root", str(root), "--duration-s", "10",
                      "--interval-s", "1", "--run-dir", str(root / "state" / "paper" / "x")], env=dict(ENV))
    assert code == soak.EXIT_REFUSED and not (root / "state" / "paper" / "x").exists()
    assert soak.state_root_problems(root, root / "state" / "mainnet" / "p", "eu-solana", "attach") == [
        "STATE_ROOT_IS_GO_LIVE_STATE"]


def test_key_files_checked_by_name_and_existence_only(tmp_path, capsys):
    key = tmp_path / "hot.key"
    key.write_text("NEVER-PRINTED-KEY-MATERIAL")
    env = dict(ENV, SUI_KEY_FILE=str(key), SOL_KEYPAIR_PATH=str(tmp_path / "missing.json"), KEEPER_PRIVATE_KEY_FILE="")
    pf = soak.preflight(tmp_path, "eu-solana", env, build=False, free_bytes=10 << 30)
    assert pf["ok"] is False and "KEY_FILE_PRESENT:SUI_KEY_FILE" in pf["refusals"]
    assert not any("SOL_KEYPAIR_PATH" in r or "KEEPER_PRIVATE" in r for r in pf["refusals"])
    text = json.dumps(pf)
    assert "NEVER-PRINTED" not in text and str(key) not in text
    child, note = soak.build_child_env(env)
    assert "SUI_KEY_FILE" not in child and "SOL_KEYPAIR_PATH" not in child
    assert soak.main(["preflight", "--plan", "eu-solana", "--root", str(tmp_path), "--json"], env=env) == soak.EXIT_REFUSED
    assert "NEVER-PRINTED" not in capsys.readouterr().out
