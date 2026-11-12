from pathlib import Path

import yaml


def test_compose_supervises_every_continuous_role_and_keeps_keys_scoped():
    services = yaml.safe_load(Path('deploy/compose.yml').read_text())["services"]
    expected = {"recorder": "python -m apex.hl_recorder run", "tick": "python scripts/hl_tick.py --loop",
                "watch": "python -m apex.live.fast_watch --loop", "outcome-trades": "python -m apex.hl_outcomes trades",
                "outcome-books": "python -m apex.hl_outcomes record"}
    assert set(services) == set(expected) | {"owner"}
    for name, command in expected.items():
        config = services[name]
        assert config["command"] == command and config["restart"] == "always" and config["init"] is True
        assert config["depends_on"]["owner"]["condition"] == "service_completed_successfully"
    for name in ("recorder", "outcome-trades", "outcome-books"):
        assert "HL_TESTNET_KEY" not in services[name].get("environment", {})
    assert "APEX_STACK_TESTNET" in services["tick"]["environment"]
    assert "APEX_STACK_TESTNET" in services["watch"]["environment"]
    # The tick owns hourly testnet work; an extra independent testnet loop would duplicate it.
    assert not any("stack_testnet --loop" in str(s.get("command")) for s in services.values())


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
