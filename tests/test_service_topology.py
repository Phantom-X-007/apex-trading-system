from pathlib import Path

import yaml


def test_compose_supervises_every_continuous_role_and_keeps_keys_scoped():
    every = yaml.safe_load(Path('deploy/compose.yml').read_text())["services"]
    services = {name: s for name, s in every.items() if not s.get("profiles")}     # what `up` starts with no profile: unchanged by the profiled services (tests/test_deploy_server.py)
    expected = {"recorder": "python -m apex.hl_recorder run", "tick": "python scripts/hl_tick.py --loop",
                "watch": "python -m apex.live.fast_watch --loop", "outcome-trades": "python -m apex.hl_outcomes trades",
                "outcome-books": "python -m apex.hl_outcomes record", "quiet-alert": "python -m apex.live.quiet_alert --loop"}
    assert set(services) == set(expected) | {"owner"}
    for name, command in expected.items():
        config = services[name]
        # PR #688: quiet-alert, the dead-man, restarts unless-stopped so monitoring returns after a host reboot or daemon restart
        restart = "unless-stopped" if name == "quiet-alert" else "on-failure:5"
        assert config["command"] == command and config["restart"] == restart and config["init"] is True
        assert config["depends_on"]["owner"]["condition"] == "service_completed_successfully"
    for name in ("recorder", "outcome-trades", "outcome-books", "quiet-alert"):
        assert "HL_TESTNET_KEY" not in services[name].get("environment", {})
    assert "APEX_STACK_TESTNET" in services["tick"]["environment"]
    assert "APEX_STACK_TESTNET" in services["watch"]["environment"]
    # The tick owns hourly testnet work; an extra independent testnet loop would duplicate it.
    assert not any("stack_testnet --loop" in str(s.get("command")) for s in every.values())


def test_keepalive_initializes_identity_before_spawning_watch():
    source = Path('scripts/keepalive.ps1').read_text()
    load = source.index('foreach ($name in $values.Keys)')
    watch = source.index('Launch "apex.live.fast_watch --loop"')
    trade = source.index('Launch "apex.live.stack_testnet --loop"')
    launch = source.index('Start-Process cmd.exe')
    clear = source.index('Remove-Item -LiteralPath ("Env:" + $name)')
    assert load < launch < clear < watch < trade
    assert '"state\\testnet\\fast_watch.log" $haveTestnet' in source
    assert '$values.Count -eq 3' in source


def test_keepalive_starts_the_quiet_watcher_always_and_the_two_optional_loops_only_behind_their_run_files():
    """No PowerShell in the container: the blocks are checked as text, each one launch on one condition, none given the testnet identity."""
    source = Path('scripts/keepalive.ps1').read_text(encoding='utf-8')
    quiet = 'if (-not (Running "apex.live.quiet_alert --loop" "quiet_alert")) { Launch "apex.live.quiet_alert --loop" "logs\\quiet_alert.log" }'
    assert source.count(quiet) == 1                                             # unconditional, and without $haveTestnet: it needs no key
    assert source.index('Launch "apex.live.fast_watch --loop"') < source.index(quiet) < source.index('Launch "apex.hl_outcomes trades"')
    # Security review, 2026-11-18: RESTART force-stops whichever python process each pid file names. The watcher was added to that list
    # on 2026-11-17; a stale quiet_alert.pid whose number had been reused could then stop another loop, the armed mainnet loop included.
    # The list is the two it always was. The watcher picks up new code when it next starts (a reboot, or after it is stopped by hand).
    assert 'foreach ($n in @("stack_testnet", "fast_watch"))' in source and '"quiet_alert")) {\n            $pidFile' not in source
    assert source.count('foreach ($n in @(') == 1
    full = ('if ((Test-Path (Join-Path $root "state\\fullrate\\RUN")) -and -not (Test-Path (Join-Path $root "state\\fullrate\\STOP")) '
            '-and -not (Running "apex.fullrate --loop" "fullrate")) {\n    Launch "apex.fullrate --loop" "logs\\fullrate_loop.log"\n}')
    twin = ('if ((Test-Path (Join-Path $root "state\\twin_exec\\RUN")) -and -not (Running "apex.live.twin_exec --paper --loop" "twin_exec")) {\n'
            '    Launch "apex.live.twin_exec --paper --loop" "logs\\twin_exec.log"\n}')
    assert source.count(full) == 1 and source.count(twin) == 1
    assert source.index('Launch "apex.hl_outcomes record"') < source.index(full) < source.index(twin) < source.index('Launch "apex.live.stack_testnet --loop"')
    assert source.count('Launch "apex.fullrate') == 1 and source.count('Launch "apex.live.twin_exec') == 1 and source.count('Launch "apex.live.quiet_alert') == 1
    assert 'twin_exec --loop' not in source and '--paper --loop' in source      # the executor is only ever started on paper
    assert 'apex.live.mainnet' not in source                                    # the real-money loop is the owner's launcher's, never this script's
    assert source.count('{') == source.count('}') and source.count('(') == source.count(')')
    for line in source.splitlines():                                           # only the testnet copy and the fast watch are handed the testnet identity
        if line.strip().startswith('Launch ') and line.rstrip().endswith(('$true', '$haveTestnet')):
            assert 'stack_testnet' in line or 'fast_watch' in line
