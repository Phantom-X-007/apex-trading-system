"""Whether a failure came from the internet (the PC offline, or the exchange not answering). The hourly ticks store this yes/no beside
a failed step, so the status page can fold an outage into one line (apex/hl_status.py fold_internet). Never the error's text: it can
hold an address or a path."""
import re

NET_TYPES = {"ConnectionError", "URLError", "NameResolutionError", "Timeout", "ReadTimeout", "ConnectTimeout", "gaierror", "NetworkError",
             "RequestTimeout", "ExchangeNotAvailable", "MaxRetryError", "RemoteDisconnected", "ConnectionResetError"}
NET_TEXT = re.compile(r"NameResolutionError|getaddrinfo failed|Max retries exceeded|ConnectionError|URLError|Failed to resolve", re.I)


def net_caused(error) -> bool:
    """Any exception in the chain is a network type, or a step that gathered its faults into one RuntimeError names one."""
    seen, e = set(), error
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if type(e).__name__ in NET_TYPES or NET_TEXT.search(str(e)[:2000]):
            return True
        e = e.__cause__ or e.__context__
    return False


DNS_TEXT = re.compile(r"NameResolutionError|getaddrinfo failed|Failed to resolve|Temporary failure in name resolution", re.I)


def dns_caused(error) -> bool:
    """The failure was this PC not finding the host's address (DNS), not the host being down: the status page names it so (2026-11-20)."""
    seen, e = set(), error
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if type(e).__name__ in ("gaierror", "NameResolutionError") or DNS_TEXT.search(str(e)[:2000]):
            return True
        e = e.__cause__ or e.__context__
    return False
