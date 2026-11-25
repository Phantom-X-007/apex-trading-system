"""Every Wave 22-35 offline research/paper engine ships the paper-shadow flags and stays off the live order path."""
from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

ENGINES = (
    "bubblemap_cluster_alpha",
    "cross_venue_funding_arb_engine",
    "execution_roi_monitor",
    "hyperlend_liquidation_indexer",
    "independent_multi_stack_netter",
    "live_edge_paper_trader",
    "live_edge_scanner",
    "master_all_stacks_executor",
    "max_profit_live_blueprint",
    "multi_venue_router",
    "onchain_mev_scanner",
    "pod_governance",
    "solana_jito_bubloo_extractor",
)


@pytest.mark.parametrize("name", ENGINES)
def test_engine_ships_paper_shadow_only_and_cannot_order(name):
    mod = importlib.import_module(f"apex.fund.{name}")
    assert mod.EXECUTION_MODE == "PAPER_SHADOW_ONLY"
    assert mod.LIVE_ORDER_CAPABLE is False


@pytest.mark.parametrize("name", ENGINES)
def test_engine_never_imports_the_live_order_path(name):
    src = Path(__file__).resolve().parents[1] / "apex" / "fund" / f"{name}.py"
    tree = ast.parse(src.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    live = sorted(m for m in imported if m == "apex.live" or m.startswith("apex.live.") or m == "apex.desk.execution")
    assert live == [], f"{name} imports the live order path: {live}"
