"""Lazy exports of the OFF-by-default P13/P16 seams: nothing here runs until a name is asked for, so no live loop imports them."""

_NETTING = frozenset({"net_pod_intents", "netting_enabled"})
_SLIPPAGE = frozenset({"record_fill_slippage", "summarize_slippage_gap", "RustHotpathBridgeConfig", "evaluate_hotpath_math"})


def __getattr__(name):
    if name in _NETTING:
        from . import center_book_netting_seam as seam
    elif name in _SLIPPAGE:
        from . import execution_slippage_meter as seam
    else:                                            # submodules (from apex.live import stack_exec) still import as before
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(seam, name)
