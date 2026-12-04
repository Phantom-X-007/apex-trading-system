"""OFAC SDN crypto-address screening for counterparty-targeting decisions (W62 A8, Pure Lane A, offline).

What it is. A loader for the OFAC Specially Designated Nationals list's digital-currency addresses from a LOCAL file the owner
provides, and a screen that paper / shadow decision points call before acting on a counterparty address (a liquidation target's
borrower, a copied wallet, a token deployer who earns creator fees). A match refuses the decision with SANCTIONED_COUNTERPARTY.

No network. This module opens no socket and imports no HTTP library: the owner downloads the list from OFAC's Sanctions List
Service (https://sanctionslist.ofac.treas.gov, SDN.CSV / SDN.XML / sdn_advanced.xml) and points APEX_OFAC_SDN_FILE (or
`path=`) at it. Refresh cadence is the owner's: `loaded_from` / `address_count` / `file_sha256` say what was screened against.

Accepted file contents (any mix, one file):
  * OFAC's own text: every "Digital Currency Address - <TICKER> <address>" occurrence (SDN.CSV remarks, SDN.XML idType/idNumber
    pairs flattened to text) is read;
  * a plain list: one address per line, optionally "<TICKER>,<address>"; blank lines and "#" comments are skipped.
EVM-style addresses (0x + 40 hex) compare case-insensitively; every other address compares exactly (base58 / bech32).

No list loaded -> status "NO_LIST_LOADED": decisions are NOT refused (screening cannot run) but every screened decision carries
that status, so a report can never show a screened result that was not screened. Wiring into the Lane B bots is proposed in
docs/pending/W62_A8_SANCTIONS_SCREEN_LANE_B.md.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.sanctions_screen.v1"
ENV_FILE = "APEX_OFAC_SDN_FILE"
MAX_FILE_BYTES = 64 * 1024 * 1024
SANCTIONED_COUNTERPARTY = "SANCTIONED_COUNTERPARTY"
NO_LIST_LOADED = "NO_LIST_LOADED"
SCREENED_CLEAR = "SCREENED_CLEAR"

_OFAC_RE = re.compile(r"Digital Currency Address\s*-\s*([A-Za-z0-9]{2,10})[\s;:,\"<>/a-zA-Z]*?([A-Za-z0-9:]{20,120})")
_EVM_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_ADDR_RE = re.compile(r"[A-Za-z0-9:]{20,120}")


class SanctionsListError(ValueError):
    """The owner's list file cannot be read or holds no address."""


def normalize_address(address: Any) -> Optional[str]:
    """Canonical comparison form, or None when the value is not address-shaped."""
    if not isinstance(address, str):
        return None
    a = address.strip()
    if _EVM_RE.fullmatch(a):
        return a.lower()
    return a if _ADDR_RE.fullmatch(a) else None


def parse_sdn_addresses(text: str) -> dict[str, str]:
    """{normalized address: ticker} from OFAC text and/or a plain list."""
    found: dict[str, str] = {}
    for m in _OFAC_RE.finditer(text):
        norm = normalize_address(m.group(2))
        if norm:
            found[norm] = m.group(1).upper()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "Digital Currency Address" in line:
            continue
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) == 2 and normalize_address(parts[1]) and re.fullmatch(r"[A-Za-z0-9]{2,10}", parts[0]):
            found.setdefault(normalize_address(parts[1]), parts[0].upper())
        elif len(parts) == 1 and normalize_address(parts[0]):
            found.setdefault(normalize_address(parts[0]), "UNSPECIFIED")
    return found


@dataclass(frozen=True)
class SanctionsScreen:
    addresses: Mapping[str, str] = field(default_factory=dict)
    loaded_from: Optional[str] = None
    file_sha256: Optional[str] = None

    @property
    def loaded(self) -> bool:
        return bool(self.addresses)

    @property
    def address_count(self) -> int:
        return len(self.addresses)

    def check(self, *addresses: Any) -> dict[str, Any]:
        """{"status": SCREENED_CLEAR | SANCTIONED_COUNTERPARTY | NO_LIST_LOADED, "hits": [(address, ticker)], "list_sha256"}."""
        if not self.loaded:
            return {"status": NO_LIST_LOADED, "hits": [], "list_sha256": None}
        hits = []
        for a in addresses:
            norm = normalize_address(a)
            if norm is not None and norm in self.addresses:
                hits.append((norm, self.addresses[norm]))
        return {"status": SANCTIONED_COUNTERPARTY if hits else SCREENED_CLEAR, "hits": hits, "list_sha256": self.file_sha256}

    def is_sanctioned(self, *addresses: Any) -> bool:
        return self.check(*addresses)["status"] == SANCTIONED_COUNTERPARTY


EMPTY_SCREEN = SanctionsScreen()


def load_sdn_screen(path: Optional[os.PathLike | str] = None, *, env: Optional[Mapping[str, str]] = None,
                    required: bool = False) -> SanctionsScreen:
    """Screen from the owner's local file (path, else env APEX_OFAC_SDN_FILE). No file configured -> EMPTY_SCREEN unless
    required=True. A configured file that is unreadable, too large or holds no address raises SanctionsListError (fail closed:
    a broken list is never silently treated as empty)."""
    env = os.environ if env is None else env
    chosen = path if path is not None else env.get(ENV_FILE)
    if not chosen:
        if required:
            raise SanctionsListError("no sanctions list configured")
        return EMPTY_SCREEN
    p = Path(chosen)
    try:
        if p.stat().st_size > MAX_FILE_BYTES:
            raise SanctionsListError("sanctions list file too large")
        raw = p.read_bytes()
    except OSError as exc:
        raise SanctionsListError(f"sanctions list unreadable: {type(exc).__name__}") from None
    addresses = parse_sdn_addresses(raw.decode("utf-8", errors="replace"))
    if not addresses:
        raise SanctionsListError("sanctions list holds no digital currency address")
    return SanctionsScreen(addresses, str(p), hashlib.sha256(raw).hexdigest())


def screen_from(addresses: Iterable[str]) -> SanctionsScreen:
    """In-memory screen (tests, fixtures)."""
    return SanctionsScreen(parse_sdn_addresses("\n".join(addresses)))
