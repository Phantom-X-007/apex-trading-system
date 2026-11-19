"""apex/version_guard.py: the mainnet signer's wrapper on privatePostExchange holds only for a ccxt whose Hyperliquid class signs through
that attribute alone. The installed ccxt is checked for real; the refusals on stand-ins."""
import types

import pytest

from apex import version_guard as vg


def test_the_installed_ccxt_is_the_tested_one_and_passes():
    ccxt = pytest.importorskip("ccxt")
    assert vg.assert_ccxt_ok() == ccxt.__version__ in vg.TESTED_CCXT


def test_the_tested_set_is_the_locked_version():
    from pathlib import Path
    lock = Path("requirements.lock").read_text(encoding="utf-8")
    assert any(f"ccxt=={v}\n" in lock for v in vg.TESTED_CCXT)


def _module(version="4.5.45", cls=None):
    if cls is None:
        class Hyperliquid:
            def privatePostExchange(self, request):
                return request
            private_post_exchange = privatePostExchange
        cls = Hyperliquid
    return types.SimpleNamespace(__version__=version, hyperliquid=cls)


CLEAN = "def create_order(self):\n    return self.privatePostExchange(request)\n"


def test_an_untested_version_is_refused():
    with pytest.raises(vg.CcxtNotTested, match="ccxt 4.6.0 is installed"):
        vg.assert_ccxt_ok(_module("4.6.0"), source=CLEAN)
    with pytest.raises(vg.CcxtNotTested, match="unknown version"):
        vg.assert_ccxt_ok(_module(""), source=CLEAN)


def test_a_missing_signing_attribute_is_refused():
    class Hyperliquid:
        pass
    with pytest.raises(vg.CcxtNotTested, match="privatePostExchange is missing"):
        vg.assert_ccxt_ok(_module(cls=Hyperliquid), source=CLEAN)


def test_a_separate_snake_case_method_is_refused():
    class Hyperliquid:
        def privatePostExchange(self, request):
            return request

        def private_post_exchange(self, request):          # its own body: a second way to sign
            return request
    with pytest.raises(vg.CcxtNotTested, match="separate method"):
        vg.assert_ccxt_ok(_module(cls=Hyperliquid), source=CLEAN)


@pytest.mark.parametrize("line", ["        response = self.private_post_exchange(request)",
                                  "        return self.request('exchange', 'private', 'POST', request)",
                                  '        return self.fetch2("exchange", "private", "POST", request)'])
def test_an_internal_call_around_the_wrapper_is_refused(line):
    with pytest.raises(vg.CcxtNotTested, match="signs around privatePostExchange"):
        vg.assert_ccxt_ok(_module(), source=CLEAN + line + "\n")
    assert vg.bypasses(CLEAN) == []


def test_an_alias_and_a_clean_source_pass():
    assert vg.assert_ccxt_ok(_module(), source=CLEAN) == "4.5.45"
