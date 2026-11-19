"""apex/corr_map.py groups streams that are the same bet and measures what an equal-risk book diversifies."""
import numpy as np
import pandas as pd

from apex import corr_map as CM


def test_groups_and_diversification():
    rng = np.random.default_rng(0)
    idx = pd.date_range("2022-01-01", periods=600, freq="D")
    a = rng.normal(0, 0.01, 600)
    R = pd.DataFrame({"carry": a + rng.normal(0, 0.002, 600), "carry2": a + rng.normal(0, 0.002, 600),
                      "trend": rng.normal(0, 0.01, 600), "fade": rng.normal(0, 0.01, 600)}, index=idx)
    C = CM.pair_corr(R)
    g = CM.groups(C)
    assert ["carry", "carry2"] in [sorted(x) for x in g] and any(x == ["trend"] for x in g)
    assert 1.6 < CM.diversification(R[["carry", "trend", "fade"]]) < 1.9                 # three unrelated: about sqrt(3)
    assert abs(CM.diversification(R[["carry", "carry2"]]) - 1.0) < 0.05                  # the same bet twice: none


def test_the_research_page_reads_each_study_verdict_in_its_own_words(tmp_path):
    from apex.app import data as D
    (tmp_path / "move_fade_20261119T114347Z.log").write_text("move_fade 2024: 1873 trades, Sharpe -0.93\n  fails\n", encoding="utf-8")
    (tmp_path / "factor_zoo_20261119T130000Z.log").write_text("alpha101_001 every 5d SR 1.2 PASSES development\n", encoding="utf-8")
    (tmp_path / "flow_mm_20261119T112221Z.log").write_text('"verdict": "FAILS THE BAR"\n', encoding="utf-8")
    st = {x["study"]: x for x in D.research_studies(tmp_path)}
    assert st["move_fade"]["verdict"] == "fails" and st["move_fade"]["section"] == 99 and "Sharpe -0.93" in st["move_fade"]["lines"][0]
    assert st["factor_zoo"]["verdict"] == "passes"
    assert st["flow_mm"]["verdict"] == "void" and "cfed889" in st["flow_mm"]["note"]
