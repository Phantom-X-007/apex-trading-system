"""APEX: unified research-to-live trading system."""
__version__ = "1.0.0"

from . import netfix as _netfix                      # a venue's name the PC's DNS cannot resolve is resolved another way (apex/netfix.py)

_netfix.install()
