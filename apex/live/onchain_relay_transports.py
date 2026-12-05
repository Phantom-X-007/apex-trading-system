"""Concrete private-relay on-chain broadcast transports (Wave 52-3, Lane B, standalone, DISARMED by default).

Three transports share one lifecycle (simulate first, check the gas floor, then send once):
  EvmPrivateRelayTransport   Ethereum / Arbitrum / Base / Optimism / HyperEVM: eth_callBundle -> eth_getBalance -> eth_sendBundle
  SolanaJitoBundleTransport  Solana through a Jito block engine:               simulateBundle -> getBalance -> sendBundle
  SuiPtbTransport            Sui programmable transaction block (atomic):     sui_dryRunTransactionBlock -> suix_getBalance
                                                                                -> sui_executeTransactionBlock

No live entry point imports this module (tests/test_live_reachability.py). LIVE_ORDER_CAPABLE stays False until an armed entry point
wires a transport in through its own Lane B review.

STATE MACHINE (one record per deterministic bundle_id)
  BUILT --simulate: venue says ok--> SIMULATED_OK --send: floor ok, claim--> SENDING --venue accepted--> SENT
    |                                                                          |--venue error---------> SEND_FAILED
    |                                                                          '--no/odd reply--------> SEND_UNCONFIRMED
    |--simulate: the venue's dry run gives a definite failing verdict --> SIMULATION_FAILED (terminal: build a new bundle)
    |--simulate: no verdict (network error, HTTP / RPC error, malformed reply) --> BUILT (result SIMULATION_UNAVAILABLE, retryable)
    '--cancel (from any state) --> CANCELLED (terminal)
  transport.halt(reason) latches HALTED: every later simulate/send is refused; halt() and cancel() never are.

INVARIANTS
  I1  No network I/O unless env[ARM_ENV] == "1" exactly AND allow_network is True AND (except for cancel) the transport is not halted.
  I2  send needs SIMULATED_OK for the SAME bundle_id (same signed bytes, same target), so the simulation gate cannot be skipped.
  I3  A bundle_id that reached SENDING, SENT, SEND_FAILED or SEND_UNCONFIRMED is never sent again (lookup first, never blindly resend).
      bundle_id is derived from the signed bytes only (plus, for EVM, the target block / time window carried in the request), so
      no caller-declared figure (tip, budget) can mint a second identity for the same bytes. Those records, and cancelled ones,
      are never evicted from the registry. After the request may have reached the venue, a 5xx or an unreadable reply is
      SEND_UNCONFIRMED; a remote cancel (EVM) is retried on every cancel() until the venue acknowledges one.
  I4  HTTPS only, port 443, exact allowlisted host, no userinfo or fragment. Literal private, loopback, link-local, site-local,
      reserved and multicast IPs, non-canonical numeric IPv4 forms ("127.1", "0177.0.0.1", "0x7f.1") and local hostnames are
      refused. The default poster re-checks EVERY DNS answer, tries them in resolver order (IPv4 first) only while nothing has
      been written, pins TLS to the checked address, and follows no proxy or redirect.
  I5  Public-mempool methods (eth_sendRawTransaction, eth_sendTransaction, sendTransaction, ...) are never built or posted.
  I6  EVM bundles always carry revertingTxHashes == []: if any transaction would revert the builder drops the whole bundle.
  I7  Wei, lamports and MIST are exact Decimal integers (up to a full uint256 word); replies are parsed with parse_float=Decimal,
      NaN/Infinity and duplicate keys are refused. Simulations must prove execution: every transaction row present, no error /
      revert value of any kind (even ""), and for EVM the simulated gasFees is added to the balance floor.
      No private key is accepted, stored or logged: only already-signed bytes, public addresses and an injected header signer.
  I8  halt() and cancel() take no arming, simulation or proof precondition, and halt() never waits for an in-flight request. A remote
      cancel (EVM) needs only allow_network: never arming.
  I9  risk_reducing=True is only a CLAIM; the reduction waiver needs PROOF (W62 C1). A PROVEN reduction (an unwind) skips arming and
      the halt latch and needs only allow_network=True; it never skips the simulation gate, the never-resend rule (I3), the preflight
      (auth signer) or the public-mempool block (I5). Proof:
        EVM            from the signed bytes (evm_reduction_problem): every tx is ours (I11 sender recovery), not a 7702 tx, value 0,
                       not a wrapper (multicall / aggregate) and each call matches a built-in rule WITH argument checks against the
                       `reduction_targets` the transport is constructed with (pools, position_managers, optional tokens):
                         Aave v3 / HyperLend repay(asset, amount, rateMode, onBehalfOf)   to in pools, onBehalfOf == sender
                         Aave v3 / HyperLend withdraw(asset, amount, to)                  to-contract in pools, to == sender
                         Morpho Blue repay(params, assets, shares, onBehalf, data)       to in pools, onBehalf == sender, data empty
                         Morpho Blue withdrawCollateral(params, assets, onBehalf, recv)  to in pools, onBehalf == recv == sender
                         Uniswap v3 NPM decreaseLiquidity(params)                       to in position_managers
                         Uniswap v3 NPM collect(params)                                 to in position_managers, recipient == sender
                         ERC-20 approve(spender, amount)   spender in pools | position_managers, amount < 2**128, a LATER call
                                                           in the same bundle goes to that spender (token in tokens when set)
                       or its (to, selector) is on the owner's optional `reduction_allowlist` EXTRA (still: ours, value 0, no 7702;
                       a wrapper or a selector with a built-in rule above is refused on the allowlist, so its argument checks
                       can never be skipped). Default: no targets and no allowlist, so nothing is proven until the owner's code
                       passes the contracts its executor uses (DefiClmmYieldLiveExecutor refuses to boot otherwise).
        Solana / Sui   bytes not decoded here: a ReductionProof minted for THIS bundle_id by the transport's one-time minter
                       (claim_reduction_minter(), handed to the risk module / executor that owns the unwind path). The proof is an
                       HMAC of the bundle_id under a per-transport secret made at construction: never valid for another bundle or
                       another transport (a fanout minter holds one key per leg).
      An unproven claim is treated as an OPENING (arming, halt latches, GLOBAL_HALT and the reserve gas floor all apply) and its
      result carries detail.reduction_unproven = True.
      EVM HEALTH (W65 N-006): a proven shape may still LOWER a loan's health factor (a full collateral withdraw with debt open walks
      it to the liquidation edge). The SEND waiver (arming, halt latches, GLOBAL_HALT, floor) needs, on top of the shape:
        (a) a HEALTH-NEUTRAL bundle: every call is rule-proven (not an allowlist extra) and is an approval, an Aave / Morpho repay,
            or an NPM decreaseLiquidity / collect (debt only falls; an NPM position our own wallet operates is not lending
            collateral); or
        (b) the owner's optional `health_reader` (OUR OWN RPC, host-allowlisted exactly like balance_rpc, never a relay host) reads,
            before the send, NO DEBT on every position the bundle withdraws from: Aave getUserAccountData(sender).totalDebtBase == 0
            on each pool withdrawn from, Morpho position(id, sender).borrowShares == 0 for each withdrawCollateral market (id =
            keccak256 of the 5 marketParams words in the calldata). Proven shapes can never borrow, so no debt before = no debt
            after. Debt open, a failed / malformed read, no health_reader, or an allowlist-extra call: the send is an OPENING.
      Nothing the RELAY says is trusted for this (a third-party builder can forge any field of its eth_callBundle reply). A refused
      send's result carries detail.reduction_health_unproven = the reason. Simulation keeps the shape waiver (a read, no broadcast).
      Not here (follow-up): proving a withdraw safe WITH debt open needs our own simulation of the after-state.
  I10 The reserve gas floor (min_gas_balance_wei / min_balance_lamports / gas_floor_mist) gates OPENINGS only: an opening below the
      floor is GAS_FLOOR_BREACH, an opening whose balance cannot be read or judged is GAS_FLOOR_UNVERIFIED. A risk reduction is never
      blocked by the reserve floor: below the floor it is sent with gas_floor.floor_waived_for_reduction = "BELOW_FLOOR"; with an
      unreadable balance it is sent with "BALANCE_UNVERIFIED" (an unfundable tx is rejected by the relay / chain anyway). It is
      refused (REDUCTION_UNFUNDABLE) only when the balance WAS read and is below the bundle's own cost, which cannot land: EVM
      simulated gasFees, Jito tip, Sui gas budget (the configured sender / fee payer pays, as the floor already assumes).
  I11 BACKRUN ORDER (hard line 1, no front-run / sandwich shape). A bundle's legs are classed from the signed bytes, never from a
      caller flag: OURS (EVM: the sender recovered from the signature is `sender_address`; Solana: `fee_payer` is one of the tx's
      required signers), FOREIGN (any other readable signer) or UNKNOWN (signer unreadable). Fail closed, in this order:
        any UNKNOWN tx                                  -> BUNDLE_SIGNER_UNRECOVERABLE (order unprovable; also when the decoders
                                                           rlp / eth_keys / eth_hash cannot be imported: every tx is UNKNOWN)
        no OURS tx                                      -> BUNDLE_HAS_NO_OURS_LEG (nothing of ours to backrun with)
        a FOREIGN tx after one of ours                  -> BUNDLE_SANDWICH_SHAPE_REFUSED when it touches a pool / contract an earlier
                                                           tx of ours touches (EVM `to` + access list + 7702 delegates; Solana
                                                           writable static accounts), otherwise BUNDLE_FOREIGN_TX_AFTER_OURS
        more than MAX_UNLISTED_FOREIGN_LEGS (1) FOREIGN -> BUNDLE_TOO_MANY_FOREIGN_LEGS: the one victim of a backrun or the one oracle
        tx whose signer is not on the allowlist            update of a liquidation / OEV bundle. A second foreign key in front is
                                                           what a front-run from a fresh key looks like. A FOREIGN tx counts as
                                                           listed only when EVERY signer it carries is on the owner-configured
                                                           `foreign_signer_allowlist` (constructor; default empty; e.g. oracle
                                                           updater keys). Listed txs must still lead.
      Backruns [victim, ours...], liquidations / OEV [oracle update, ours...], all-ours bundles, a Jito tip paid by our fee payer and
      a multi-signer Solana tx that we sign but do not pay for pass.
      RESIDUAL GAPS (hard line 1; a transport check reads only the bytes of one bundle, so these stay the strategy's and the
      reviewer's job): (a) a victim's signed intent / permit / order executed INSIDE one of our own txs (it is OURS by signer, and
      its calldata is not decoded here); (b) a front-run sent as a separate all-ours bundle (or a public tx) for the same block,
      with the backrun in a second bundle: each bundle alone is a legal shape; (c) a front-run signed by a key the owner put on the
      allowlist; (d) touched sets are the addresses a tx NAMES, not the storage it reaches (a pool reached only through a router
      with no access list is invisible), so the SANDWICH vs FOREIGN_AFTER_OURS name is advisory: both are refused.
  I12 Only a definite dry-run verdict (SIMULATION_VERDICT_CODES of each transport: the venue executed the bytes and they fail, or
      the venue's echo of the signed fields contradicts them) latches SIMULATION_FAILED. A simulate that reaches no verdict (network
      fault, non-200, JSON-RPC error, unreadable or malformed reply) returns SIMULATION_UNAVAILABLE and leaves the record BUILT
      (a SIMULATED_OK record drops back to BUILT: send needs the latest attempt to pass), counted in
      detail.simulation_unavailable_count. The id is the signed bytes, so a latch on a transient fault would strand a signed
      reduction (Sui, Jito) for good. A record that reached MAX_SIMULATION_UNAVAILABLE such results is refused without network
      (SIMULATION_UNAVAILABLE_CAP) so a persistent fault never hammers a relay at tick rate: the caller builds new bytes (next
      block / blockhash / re-signed PTB), which is a new record.

FAILURE MODES
  crash mid-send       the in-memory registry is lost. bundle_id is deterministic, so a restarted caller rebuilds the same id and
                       must look up its own journal before sending. EVM bundles are pinned to one block; Solana bytes carry a recent
                       blockhash and dedupe on signature; the same signed Sui bytes have one digest and execute at most once.
  disconnect / timeout during send  -> SEND_UNCONFIRMED, never resent automatically.
  venue error, non-200, oversized or malformed JSON -> SIMULATION_UNAVAILABLE (record stays BUILT, the caller may simulate again)
                       / SEND_FAILED or SEND_UNCONFIRMED with a code; nothing is retried here.
  stale simulation     the caller builds a new bundle for the next block / blockhash and simulates that one.

VENUE NOTES (checked 2026-12-02; re-check before arming, never guess a venue rule)
  * Flashbots relay (relay.flashbots.net) serves eth_callBundle / eth_sendBundle / eth_cancelBundle and needs an
    X-Flashbots-Signature header (an ECDSA reputation key, never the funds key): the caller injects `auth_signer`.
    BuilderNet cancels by re-sending eth_sendBundle with the same replacementUuid and no txs (cancel_style="empty_replacement").
  * Arbitrum, Base, Optimism and HyperEVM have no default relay host here: GROUND_TRUTH lists no verified bundle relay for them,
    so the owner adds a checked private endpoint with `relay_allowed_hosts`.
  * simulateBundle is served by Jito-enabled RPC providers, not by the block engine, so the Solana transport takes a separate
    simulation RPC URL (provider-specific host, owner-allowlisted). Bundles hold at most 5 transactions.
  * Jito block engines allowlisted by default: Frankfurt, Amsterdam, NY. Tokyo is refused unless allow_non_optimal_region=True and
    then carries a warning: APEX's Tokyo server is placed for Hyperliquid, while Solana leader and stake traffic sits mainly in EU/US.
  * Sui documents its JSON-RPC (sui_* / suix_*) as deprecated in favour of gRPC and GraphQL, with mainnet full-node removal during
    2026, and WaitForLocalExecution as deprecated. SuiPtbTransport therefore has NO default host: the owner must confirm a provider
    still serves JSON-RPC before allowlisting one; request_type may be set to "WaitForEffectsCert".

MULTI-BUILDER FANOUT (Wave 60 PR-B2, MultiBuilderRelayFanout)
  One pre-simulated, signed bundle raced across several allowlisted private relays of ONE venue family (EVM builders on one chain,
  Jito block-engine regions, or Sui endpoints) with a bounded ThreadPoolExecutor. Every leg is an unchanged transport above, so
  I1-I9 hold per builder; the fanout adds:
  F1  one deterministic bundle_id: every builder must derive the same id from the same signed bytes, or the build is refused.
  F2  send needs SIMULATED_OK on at least one builder. In "primary" simulation mode the primary's pass is adopted by peers whose
      record for the SAME bundle_id is still BUILT (same signed bytes, same target: I2 holds); a peer that failed is never revived.
      Send goes only to builders that passed (or adopted) the LATEST fanout simulate: when the primary's latest result is not
      SIMULATED_OK every adopted peer is revoked (BUILT; SIMULATION_FAILED on a definite verdict) and the fanout drops to BUILT.
      A definite failing verdict (I12) from ANY builder, in either mode, latches the fanout and every leg SIMULATION_FAILED: the
      bytes are identical, so a later pass elsewhere never sends them.
  F3  an opening send is refused while the fanout halt, any builder's transport halt, or the GLOBAL_HALT file is present (a stat
      error other than "not found" counts as present). A reduction PROVEN on every leg (I9) skips the halt latches; each leg applies I10.
  F4  a fanout bundle_id is dispatched once; a dispatch in which no builder reached SENDING is released (nothing left the process).
  F5  cancel(bundle_id) and halt() fan out to EVERY builder, never raise and take no arming, halt or simulation precondition.
  F6  FanoutResult reports per-builder status, code and latency_ms (exact Decimal from perf_counter_ns), the first builder that
      accepted, and the partial-failure audit (accepted / failed / unconfirmed builders).
  Builder endpoints below are taken from each builder's public docs and must be re-checked by the owner before arming. The Sui
  "shio" leg posts the same signed PTB through sui_executeTransactionBlock to an owner-allowlisted Shio-facing JSON-RPC host: Shio's
  own soft-bundle wire format is UNVERIFIED here and is not guessed (identical signed Sui bytes have one digest, execute once).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
import urllib.parse
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from decimal import (ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow,
                     Rounded)
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from . import live_status_feeds as _status_feeds

LIVE_ORDER_CAPABLE = False
MODULE_ID = "apex.live.onchain_relay_transports"

# Exact arithmetic for money: any rounding raises instead of silently losing a wei.
_EXACT = Context(prec=80, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded])
_MAX_ABS_EXPONENT = 40                       # accepted Decimal magnitudes: |adjusted exponent| and fraction digits <= 40
MAX_RESPONSE_BYTES = 2 * 1024 * 1024         # local bound on any venue reply
MAX_TRACKED_BUNDLES = 65536                  # local bound on the in-memory registry; sent/sending/cancelled records are never evicted
MAX_SIMULATION_UNAVAILABLE = 8               # I12: no-verdict simulate results per record before it is refused locally (rebuild)
MAX_JSON_DEPTH = 32                          # local bound on outgoing payload nesting
DEFAULT_TIMEOUT_S = 10
FANOUT_TIMEOUT_MIN_S = Decimal("0.01")      # hard deadline bounds for one MultiBuilderRelayFanout race
FANOUT_TIMEOUT_MAX_S = Decimal(300)
_UINT256_MAX = 2 ** 256 - 1

WEI_PER_ETH = 10 ** 18
LAMPORTS_PER_SOL = 10 ** 9
MIST_PER_SUI = 10 ** 9

# Never built, never posted (I5).
FORBIDDEN_PUBLIC_METHODS = frozenset({
    "eth_sendRawTransaction", "eth_sendTransaction", "eth_sendRawTransactionConditional",
    "sendTransaction", "sendRawTransaction",
})
PUBLIC_MEMPOOL_ALIASES = frozenset({"public_mempool", "public-mempool", "mempool", "public", "public_rpc"})

STATE_BUILT = "BUILT"
STATE_SIMULATED_OK = "SIMULATED_OK"
STATE_SIMULATION_FAILED = "SIMULATION_FAILED"
STATE_SENDING = "SENDING"
STATE_SENT = "SENT"
STATE_SEND_FAILED = "SEND_FAILED"
STATE_SEND_UNCONFIRMED = "SEND_UNCONFIRMED"
STATE_CANCELLED = "CANCELLED"
SIMULATION_UNAVAILABLE = "SIMULATION_UNAVAILABLE"      # a result status, never a record state: no verdict, record stays BUILT (I12)
_NEVER_RESEND = frozenset({STATE_SENDING, STATE_SENT, STATE_SEND_FAILED, STATE_SEND_UNCONFIRMED})
_EVICT_PROTECTED = _NEVER_RESEND | {STATE_CANCELLED}
# Refusals raised before any byte of the request can have left the process: the venue never saw it.
_PRE_WIRE_CODES = frozenset({
    "METHOD_FORBIDDEN", "PUBLIC_MEMPOOL_FORBIDDEN", "AUTH_SIGNER_ERROR", "AUTH_SIGNATURE_MALFORMED", "FLOAT_IN_PAYLOAD",
    "NON_JSON_TYPE", "NON_STRING_KEY", "PAYLOAD_TOO_DEEP", "DNS_FAILED", "DNS_EMPTY", "SSRF_DNS_PRIVATE_ADDRESS",
    "SSRF_DNS_UNPARSEABLE", "CONNECT_FAILED", "CANCELLED_BEFORE_WIRE", "HALTED_BEFORE_WIRE", "RELAY_URL_INVALID",
    "RELAY_URL_NOT_HTTPS", "RELAY_URL_USERINFO_FORBIDDEN", "RELAY_URL_FRAGMENT_FORBIDDEN", "RELAY_PORT_FORBIDDEN",
})
# Replies after the request left that do not prove acceptance or rejection: the bundle may be live.
_AMBIGUOUS_REPLY_CODES = frozenset({"REPLY_TOO_LARGE", "MALFORMED_REPLY", "NON_FINITE_JSON", "DUPLICATE_JSON_KEY"})

Poster = Callable[[str, bytes, Mapping[str, str]], Tuple[int, bytes]]


class TransportBlocked(ValueError):
    """A refusal with a stable machine code (config, validation or safety gate)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# --------------------------------------------------------------------------------------------------------- exact numbers and text
def strict_decimal(value: Any, name: str, *, integral: bool = False, min_value: Optional[Decimal] = None,
                   max_value: Optional[Decimal] = None) -> Decimal:
    """int / str / Decimal -> finite Decimal with bounded exponent. float and bool are refused outright (bool is an int subclass)."""
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (int, str, Decimal)):
        raise TransportBlocked("NON_DECIMAL_NUMERIC", f"{name}: {type(value).__name__} is not int, str or Decimal")
    if isinstance(value, str):
        txt = value.strip()
        if not txt or len(txt) > 96:
            raise TransportBlocked("DECIMAL_PARSE_ERROR", name)
        try:
            d = Decimal(txt)
        except InvalidOperation:
            raise TransportBlocked("DECIMAL_PARSE_ERROR", name) from None
    elif isinstance(value, int):
        if value.bit_length() > 160:
            raise TransportBlocked("DECIMAL_EXPONENT_OUT_OF_BOUNDS", name)
        d = Decimal(value)
    else:
        d = value
    if not d.is_finite():
        raise TransportBlocked("NON_FINITE_DECIMAL", name)
    if d.is_zero():
        d = Decimal(0)
    else:
        exp = d.as_tuple().exponent
        if abs(d.adjusted()) > _MAX_ABS_EXPONENT or (isinstance(exp, int) and -exp > _MAX_ABS_EXPONENT):
            raise TransportBlocked("DECIMAL_EXPONENT_OUT_OF_BOUNDS", name)
    if integral:
        if d != d.to_integral_value():
            raise TransportBlocked("NOT_INTEGRAL", name)
        d = Decimal(int(d))
    if min_value is not None and d < min_value:
        raise TransportBlocked("BELOW_MINIMUM", f"{name} < {min_value}")
    if max_value is not None and d > max_value:
        raise TransportBlocked("ABOVE_MAXIMUM", f"{name} > {max_value}")
    return d


def _uint256(value: Any, name: str) -> Decimal:
    """An exact non-negative integer amount up to 2**256 - 1 (a full EVM word), as Decimal."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise TransportBlocked("NON_DECIMAL_NUMERIC", name)
    d = Decimal(value) if isinstance(value, int) else value
    if not d.is_finite() or d != d.to_integral_value() or d < 0 or d > _UINT256_MAX:
        raise TransportBlocked("AMOUNT_OUT_OF_RANGE", name)
    return Decimal(int(d))


def _amount_from_reply(value: Any, name: str, *, allow_hex: bool = False) -> Decimal:
    """A non-negative integer amount from a venue reply: int, decimal-digit string, or (EVM) 0x-hex string, up to uint256."""
    if isinstance(value, bool):
        raise TransportBlocked("MALFORMED_AMOUNT", name)
    if isinstance(value, int):
        return _uint256(value, name)
    if isinstance(value, str):
        if allow_hex and value[:2] in ("0x", "0X"):
            body = value[2:]
            if not body or len(body) > 64 or not re.fullmatch(r"[0-9a-fA-F]+", body):
                raise TransportBlocked("MALFORMED_AMOUNT", name)
            return _uint256(int(body, 16), name)
        if re.fullmatch(r"[0-9]{1,78}", value):
            return _uint256(int(value), name)
    raise TransportBlocked("MALFORMED_AMOUNT", name)


def wei_to_eth(wei: Any) -> Decimal:
    return _EXACT.divide(_uint256(wei, "wei"), Decimal(WEI_PER_ETH))


def lamports_to_sol(lamports: Any) -> Decimal:
    return _EXACT.divide(_uint256(lamports, "lamports"), Decimal(LAMPORTS_PER_SOL))


def mist_to_sui(mist: Any) -> Decimal:
    return _EXACT.divide(_uint256(mist, "mist"), Decimal(MIST_PER_SUI))


def _clean_text(value: Any, limit: int = 160) -> str:
    txt = value if isinstance(value, str) else type(value).__name__
    out = "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in txt)
    return out[:limit]


def _assert_json_safe_walk(obj: Any, path: str = "$", depth: int = 0) -> None:
    """The reference walk: refuses floats (and non-JSON types, and nesting deeper than MAX_JSON_DEPTH) with the failing path."""
    if depth > MAX_JSON_DEPTH:
        raise TransportBlocked("PAYLOAD_TOO_DEEP", path[:64])
    if obj is None or isinstance(obj, (bool, str)):
        return
    if isinstance(obj, float):
        raise TransportBlocked("FLOAT_IN_PAYLOAD", path)
    if isinstance(obj, int):
        return
    if isinstance(obj, (list, tuple)):
        for i, item in enumerate(obj):
            _assert_json_safe_walk(item, f"{path}[{i}]", depth + 1)
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TransportBlocked("NON_STRING_KEY", path)
            _assert_json_safe_walk(v, f"{path}.{k}", depth + 1)
        return
    raise TransportBlocked("NON_JSON_TYPE", f"{path}: {type(obj).__name__}")


class _NotPlainJson(Exception):
    """Internal: the exact-type walk cannot vouch for this payload; the reference walk decides."""


_NoneType = type(None)


def _plain_json_walk(obj: Any, depth: int) -> None:
    """Returns only when `obj` is built from EXACT dict / list / tuple / str / int / bool / None (str keys) within MAX_JSON_DEPTH,
    i.e. a payload the reference walk accepts. Raises _NotPlainJson for anything else (a float, a subclass, a non-str key, too deep).
    It runs no user code (exact builtins only) and builds no path text, so falling back to the reference walk changes nothing."""
    t = type(obj)
    if t is dict:
        if depth >= MAX_JSON_DEPTH and (depth > MAX_JSON_DEPTH or obj):
            raise _NotPlainJson
        depth += 1
        for k, v in obj.items():
            if type(k) is not str:
                raise _NotPlainJson
            tv = type(v)
            if tv is str or tv is int or tv is bool or tv is _NoneType:
                continue
            if tv is dict or tv is list or tv is tuple:
                _plain_json_walk(v, depth)
                continue
            raise _NotPlainJson
    elif t is list or t is tuple:
        if depth >= MAX_JSON_DEPTH and (depth > MAX_JSON_DEPTH or obj):
            raise _NotPlainJson
        depth += 1
        for v in obj:
            tv = type(v)
            if tv is str or tv is int or tv is bool or tv is _NoneType:
                continue
            if tv is dict or tv is list or tv is tuple:
                _plain_json_walk(v, depth)
                continue
            raise _NotPlainJson
    elif t is str or t is int or t is bool or t is _NoneType:
        if depth > MAX_JSON_DEPTH:
            raise _NotPlainJson
    else:
        raise _NotPlainJson


def _assert_json_safe(obj: Any, path: str = "$", depth: int = 0) -> None:
    """Refuses floats (and non-JSON types, and nesting deeper than MAX_JSON_DEPTH) anywhere in an outgoing payload.

    Fast path (W61 B12 / P10): an exact-type walk that builds no path strings. Anything it cannot vouch for (every refusal, and
    every subclass) goes to the reference walk from the top, so acceptance, refusal code and path text are the reference's."""
    try:
        _plain_json_walk(obj, depth)
    except _NotPlainJson:
        _assert_json_safe_walk(obj, path, depth)


def canonical_json(obj: Any) -> bytes:
    _assert_json_safe(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bundle_id(kind: str, body: Dict[str, Any]) -> str:
    return _sha256_hex(canonical_json({"kind": kind, **body}))


def _reject_constant(token: str) -> Any:
    raise TransportBlocked("NON_FINITE_JSON", token)


def _no_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:                                       # two parsers could read two different values: refuse
            raise TransportBlocked("DUPLICATE_JSON_KEY", _clean_text(key, 40))
        out[key] = value
    return out


def parse_reply(raw: bytes) -> Any:
    """JSON reply -> Python, floats as Decimal, NaN/Infinity and duplicate keys refused, size and nesting bounded."""
    if not isinstance(raw, (bytes, bytearray)):
        raise TransportBlocked("MALFORMED_REPLY", "reply is not bytes")
    if len(raw) > MAX_RESPONSE_BYTES:
        raise TransportBlocked("REPLY_TOO_LARGE")
    try:
        return json.loads(bytes(raw).decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant,
                          object_pairs_hook=_no_duplicate_keys)
    except TransportBlocked:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise TransportBlocked("MALFORMED_REPLY", "not JSON or nested too deep") from None


def rpc_payload(method: str, params: List[Any]) -> Dict[str, Any]:
    if method in FORBIDDEN_PUBLIC_METHODS:
        raise TransportBlocked("PUBLIC_MEMPOOL_FORBIDDEN", method)
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


# --------------------------------------------------------------------------------------------------------- SSRF guard
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp")
# WHATWG URL parsing (browsers, many HTTP stacks) reads a host whose last label is numeric as an IPv4 address in decimal, octal
# or hex ("127.1", "0177.0.0.1", "0x7f.1", "2130706433"); only the canonical dotted quad is accepted as an IP literal here.
_NUMERIC_LABEL_RE = re.compile(r"0x[0-9a-f]*|[0-9]+")


def _ip_is_public(ip: Any) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                                       or ip.is_multicast or ip.is_unspecified or getattr(ip, "is_site_local", False))


def _https_parts(url: str) -> Tuple[urllib.parse.SplitResult, str]:
    """Scheme https, port 443 (or none), no userinfo, no fragment; returns the split URL and the lowercased host."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        raise TransportBlocked("RELAY_URL_NOT_HTTPS", parts.scheme or "(none)")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise TransportBlocked("RELAY_URL_USERINFO_FORBIDDEN")
    if parts.fragment or "#" in url:
        raise TransportBlocked("RELAY_URL_FRAGMENT_FORBIDDEN")
    try:
        port = parts.port
    except ValueError:
        raise TransportBlocked("RELAY_URL_INVALID", "bad port") from None
    if port not in (None, 443):
        raise TransportBlocked("RELAY_PORT_FORBIDDEN", str(port))
    host = (parts.hostname or "").lower()
    if not host or host.endswith("."):
        raise TransportBlocked("RELAY_URL_INVALID", "empty or trailing-dot host")
    return parts, host


@dataclass(frozen=True)
class RelayEndpoint:
    url: str
    host: str
    path: str


def validate_relay_url(url: Any, allowed_hosts: frozenset, *, allow_private_for_tests: bool = False,
                       required_path: Optional[str] = None) -> RelayEndpoint:
    """HTTPS, port 443, exact allowlisted host, no userinfo/fragment, and no private/loopback/link-local target (I4)."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise TransportBlocked("RELAY_URL_INVALID")
    if url.strip().lower() in PUBLIC_MEMPOOL_ALIASES:
        raise TransportBlocked("PUBLIC_MEMPOOL_FORBIDDEN", "public mempool broadcast is hard-blocked")
    if any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url):
        raise TransportBlocked("RELAY_URL_INVALID", "whitespace, control or non-ASCII character")
    parts, host = _https_parts(url)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is None and _NUMERIC_LABEL_RE.fullmatch(host.rsplit(".", 1)[-1]):
        raise TransportBlocked("SSRF_NONCANONICAL_IP_LITERAL", host)   # never allowed, not even for test mocks
    if literal is not None:
        if not _ip_is_public(literal) and not allow_private_for_tests:
            raise TransportBlocked("SSRF_PRIVATE_ADDRESS", host)
    elif (host == "localhost" or host.endswith(_LOCAL_SUFFIXES) or "." not in host) and not allow_private_for_tests:
        raise TransportBlocked("SSRF_PRIVATE_HOSTNAME", host)
    if host not in allowed_hosts:
        raise TransportBlocked("RELAY_HOST_NOT_ALLOWLISTED", host)
    path = parts.path or "/"
    if required_path is not None and (path.rstrip("/") != required_path.rstrip("/") or parts.query):
        raise TransportBlocked("RELAY_PATH_FORBIDDEN", path)
    return RelayEndpoint(url=url, host=host, path=path)


def _hosts(values: Optional[Sequence[str]], name: str) -> frozenset:
    if values is None:
        return frozenset()
    if isinstance(values, str):
        raise TransportBlocked("HOST_ALLOWLIST_INVALID", f"{name} must be a sequence of hostnames")
    out = set()
    for h in values:
        if not isinstance(h, str) or not re.fullmatch(r"[a-z0-9.-]{1,253}", h) or h.startswith(".") or h.endswith("."):
            raise TransportBlocked("HOST_ALLOWLIST_INVALID", _clean_text(h))
        out.add(h)
    return frozenset(out)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """TLS to `host` (certificate and hostname verified) over a socket to an address that was already checked public."""

    def __init__(self, host: str, pinned_ip: str, *, timeout: int, context: ssl.SSLContext) -> None:
        super().__init__(host, 443, timeout=timeout, context=context)
        self._apex_ip = pinned_ip
        self._apex_ctx = context

    def connect(self) -> None:
        sock = socket.create_connection((self._apex_ip, 443), self.timeout)
        try:
            self.sock = self._apex_ctx.wrap_socket(sock, server_hostname=self.host)
        except BaseException:                               # a failed TLS handshake must not leak the TCP socket
            sock.close()
            raise


def https_post_pinned(url: str, body: bytes, headers: Mapping[str, str], timeout_s: int = DEFAULT_TIMEOUT_S) -> Tuple[int, bytes]:
    """The only real network path. https/443/no userinfo/no fragment; EVERY DNS answer must be public; addresses are tried
    in resolver order with IPv4 first, moving on only when TCP connect or the TLS handshake fails (nothing written yet);
    once the request body may have been written there is no retry. No proxy, no redirect, bounded reply."""
    parts, host = _https_parts(url)
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise TransportBlocked("DNS_FAILED", type(exc).__name__) from None
    addrs: List[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in addrs:
            addrs.append(addr)
    if not addrs:
        raise TransportBlocked("DNS_EMPTY", host)
    for addr in addrs:                                      # all answers, before any connect (no rebinding through a fallback)
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            raise TransportBlocked("SSRF_DNS_UNPARSEABLE", host) from None
        if not _ip_is_public(ip):
            raise TransportBlocked("SSRF_DNS_PRIVATE_ADDRESS", host)
    ordered = [a for a in addrs if ":" not in a] + [a for a in addrs if ":" in a]
    ctx = ssl.create_default_context()
    send_headers = {k: v for k, v in dict(headers).items() if k.lower() != "host"}
    send_headers["Host"] = host
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    last_error = "none"
    for addr in ordered:
        conn = _PinnedHTTPSConnection(host, addr, timeout=timeout_s, context=ctx)
        try:
            conn.connect()                                  # TCP + TLS only: no request byte has been written
        except OSError as exc:                              # ssl.SSLError and socket.timeout are OSError too
            conn.close()
            last_error = type(exc).__name__
            continue
        try:
            conn.request("POST", target, body=body, headers=send_headers)
            resp = conn.getresponse()
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise TransportBlocked("REPLY_TOO_LARGE")
            return int(resp.status), raw
        finally:
            conn.close()
    raise TransportBlocked("CONNECT_FAILED", last_error)


# --------------------------------------------------------------------------------------------------------- results and registry
@dataclass(frozen=True)
class TransportResult:
    status: str                        # DRY_RUN | SIMULATED_OK | SIMULATION_FAILED | SENT | SEND_FAILED | SEND_UNCONFIRMED
    code: str                          # | BLOCKED | CANCELLED | HALTED
    bundle_id: Optional[str]
    method: Optional[str]
    payload: Optional[Dict[str, Any]]
    network_called: bool
    detail: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status in (STATE_SIMULATED_OK, STATE_SENT, "CANCELLED", "HALTED")

    def to_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "code": self.code, "bundle_id": self.bundle_id, "method": self.method,
                "payload": self.payload, "network_called": self.network_called, "detail": dict(self.detail)}


@dataclass
class _Record:
    bundle_id: str
    state: str
    bundle: Any
    detail: Dict[str, Any] = field(default_factory=dict)
    remote_submitted: bool = False                         # the send request may have reached the venue
    remote_cancel_acked: bool = False                      # the venue acknowledged a remote cancel
    simulation_unavailable: int = 0                        # simulate attempts that reached no verdict (I12)


_MINTER_CLAIM_LOCK = threading.Lock()


def _reduction_tag(key: bytes, bundle_id: str) -> bytes:
    return hmac.new(key, b"apex-relay-reduction-proof\x00" + bundle_id.encode("utf-8"), hashlib.sha256).digest()


class ReductionProof:
    """I9 proof that the holder of a transport's reduction minter declared ONE bundle_id a risk reduction (Solana / Sui). In-process
    capability: an HMAC tag per minting transport, bound to the bundle_id; the tags are never printed."""

    __slots__ = ("bundle_id", "_tags")

    def __init__(self, bundle_id: str, tags: Mapping[str, bytes]) -> None:
        self.bundle_id = bundle_id
        self._tags = dict(tags)

    def __repr__(self) -> str:
        return f"ReductionProof({_clean_text(self.bundle_id, 40)})"


class ReductionProofMinter:
    """Mints ReductionProof tokens; obtained once per transport through claim_reduction_minter()."""

    __slots__ = ("_keys",)

    def __init__(self, keys: Mapping[str, bytes]) -> None:
        self._keys = dict(keys)

    def __repr__(self) -> str:
        return f"ReductionProofMinter(legs={len(self._keys)})"

    def mint(self, bundle_id: str) -> ReductionProof:
        if not isinstance(bundle_id, str) or not bundle_id:
            raise TransportBlocked("UNKNOWN_BUNDLE")
        return ReductionProof(bundle_id, {k: _reduction_tag(key, bundle_id) for k, key in self._keys.items()})


class _RelayTransportBase:
    """Shared gate, registry and simulate -> floor -> send template. Subclasses supply the venue requests and judges."""

    ARM_ENV = ""
    REDUCTION_PROOF_FROM_BYTES = False                     # EVM: proven from the signed bytes; others: a ReductionProof (I9)
    VENUE = ""
    ALLOWED_METHODS: frozenset = frozenset()
    SUPPORTS_REMOTE_CANCEL = False
    SIMULATION_VERDICT_CODES: frozenset = frozenset()      # judge codes that are a definite failing dry run (I12)

    def __init__(self, *, env: Optional[Mapping[str, str]], allow_network: bool, poster: Optional[Poster], timeout_s: int,
                 test_allow_private_hosts: bool) -> None:
        if not isinstance(allow_network, bool):
            raise TransportBlocked("ALLOW_NETWORK_NOT_BOOL")
        if not isinstance(test_allow_private_hosts, bool):
            raise TransportBlocked("TEST_FLAG_NOT_BOOL")
        if test_allow_private_hosts and poster is None:
            raise TransportBlocked("TEST_PRIVATE_HOSTS_REQUIRE_MOCK_POSTER")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, int) or not 1 <= timeout_s <= 60:
            raise TransportBlocked("TIMEOUT_INVALID", "integer seconds 1..60")
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._allow_network = allow_network
        self._poster = poster
        self._timeout_s = timeout_s
        self._test_private = test_allow_private_hosts
        self._halted = threading.Event()
        self._halt_reason: Optional[str] = None
        self._lock = threading.Lock()
        self._records: "OrderedDict[str, _Record]" = OrderedDict()
        self._warnings: List[str] = []
        self._reduction_key_id = secrets.token_hex(16)     # I9: per-transport proof key, never leaves this process
        self._reduction_secret = secrets.token_bytes(32)
        self._reduction_minter_claimed = False

    # ---- gates
    @property
    def armed(self) -> bool:
        return self._env.get(self.ARM_ENV) == "1"

    @property
    def halted(self) -> bool:
        return self._halted.is_set()

    @property
    def network_enabled(self) -> bool:
        return self.armed and self._allow_network is True and not self._halted.is_set()

    def _offline_code(self) -> str:
        if self._halted.is_set():
            return "HALTED"
        if not self.armed:
            return "NOT_ARMED"
        return "NETWORK_NOT_ALLOWED"

    def posture(self) -> Dict[str, Any]:
        return {"venue": self.VENUE, "arm_env": self.ARM_ENV, "armed": self.armed, "allow_network": self._allow_network,
                "network_enabled": self.network_enabled, "halted": self.halted, "halt_reason": self._halt_reason,
                "tracked_bundles": len(self._records), "warnings": list(self._warnings),
                "live_order_capable": LIVE_ORDER_CAPABLE}

    def halt(self, reason: str = "operator") -> TransportResult:
        """Latches HALTED. No precondition, no lock, never raises (I8)."""
        try:
            self._halt_reason = _clean_text(reason)
        except Exception:                                   # pragma: no cover - _clean_text does not raise on str/obj
            self._halt_reason = "halt"
        self._halted.set()
        return TransportResult("HALTED", "HALT_LATCHED", None, None, None, False, {"reason": self._halt_reason})

    def bundle_state(self, bundle_id: str) -> Optional[str]:
        with self._lock:
            rec = self._records.get(bundle_id)
            return rec.state if rec else None

    # ---- registry
    def _register(self, bundle_id: str, bundle: Any) -> Any:
        """Tracks a new bundle and returns it, or returns the bundle already tracked under the same deterministic id (its state is
        kept, never reset to BUILT). Only BUILT / SIMULATED_OK / SIMULATION_FAILED records are evicted when the registry is full;
        if every record is in flight, sent or cancelled, registration fails closed."""
        with self._lock:
            existing = self._records.get(bundle_id)
            if existing is not None:
                return existing.bundle
            if len(self._records) >= MAX_TRACKED_BUNDLES:
                victim = next((k for k, r in self._records.items() if r.state not in _EVICT_PROTECTED), None)
                if victim is None:
                    raise TransportBlocked("BUNDLE_REGISTRY_FULL", "every tracked bundle is in flight, sent or cancelled")
                del self._records[victim]
            self._records[bundle_id] = _Record(bundle_id, STATE_BUILT, bundle)
            return bundle

    def _get(self, bundle_id: Any) -> _Record:
        if not isinstance(bundle_id, str):
            raise TransportBlocked("UNKNOWN_BUNDLE")
        with self._lock:
            rec = self._records.get(bundle_id)
        if rec is None:
            raise TransportBlocked("UNKNOWN_BUNDLE", bundle_id[:16])
        return rec

    def _set_state(self, rec: _Record, new: str, *, expect: Optional[frozenset] = None) -> bool:
        with self._lock:
            if expect is not None and rec.state not in expect:
                return False
            rec.state = new
            return True

    # ---- wire
    def _auth_headers(self, endpoint: RelayEndpoint, body: bytes) -> Dict[str, str]:
        return {}

    def _post(self, endpoint: RelayEndpoint, payload: Dict[str, Any], on_wire: Optional[Callable[[], None]] = None) -> Any:
        method = payload.get("method")
        if method in FORBIDDEN_PUBLIC_METHODS or method not in self.ALLOWED_METHODS:
            raise TransportBlocked("METHOD_FORBIDDEN", _clean_text(method))
        body = canonical_json(payload)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        try:
            headers.update(self._auth_headers(endpoint, body))
        except TransportBlocked:
            raise
        except Exception as exc:                            # signer fault: nothing has left the process
            raise TransportBlocked("AUTH_SIGNER_ERROR", type(exc).__name__) from None
        if on_wire is not None:
            on_wire()                                       # last chance to refuse before bytes can leave the process
        if self._poster is not None:
            status, raw = self._poster(endpoint.url, body, headers)
        else:
            status, raw = https_post_pinned(endpoint.url, body, headers, self._timeout_s)
        if isinstance(status, bool) or not isinstance(status, int) or status != 200:
            raise TransportBlocked("HTTP_STATUS", _clean_text(str(status)))
        reply = parse_reply(raw)
        if not isinstance(reply, dict):
            raise TransportBlocked("MALFORMED_REPLY", "not an object")
        if reply.get("error") is not None:
            err = reply.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            msg = err.get("message") if isinstance(err, dict) else err
            raise TransportBlocked("RPC_ERROR", f"{_clean_text(str(code))}: {_clean_text(msg)}")
        if "result" not in reply:
            raise TransportBlocked("MALFORMED_REPLY", "no result")
        return reply["result"]

    # ---- subclass hooks
    def _simulation(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        raise NotImplementedError

    def _judge_simulation(self, rec: _Record, result: Any) -> Tuple[bool, str, Dict[str, Any]]:
        raise NotImplementedError

    def _balance(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        raise NotImplementedError

    def _judge_balance(self, rec: _Record, result: Any) -> Tuple[bool, Dict[str, Any]]:
        raise NotImplementedError

    def _send(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        raise NotImplementedError

    def _judge_send(self, rec: _Record, result: Any) -> Tuple[str, str, Dict[str, Any]]:
        raise NotImplementedError

    def _preflight(self) -> Optional[str]:
        """A code that blocks any network call for this transport (e.g. a missing auth signer), or None."""
        return None

    # ---- lifecycle
    def build_simulation_payload(self, bundle_id: str) -> Dict[str, Any]:
        return self._simulation(self._get(bundle_id))[1]

    def build_send_payload(self, bundle_id: str) -> Dict[str, Any]:
        return self._send(self._get(bundle_id))[1]

    def claim_reduction_minter(self) -> ReductionProofMinter:
        """The one ReductionProof minter of this transport, handed out ONCE (to the risk module / executor that owns the unwind)."""
        if self.REDUCTION_PROOF_FROM_BYTES:
            raise TransportBlocked("REDUCTION_PROOF_FROM_BYTES", "EVM reductions are proven from the signed bytes")
        with _MINTER_CLAIM_LOCK:                            # one lock for every claim: a fanout claims all its legs or none
            if self._reduction_minter_claimed:
                raise TransportBlocked("REDUCTION_MINTER_ALREADY_CLAIMED")
            self._reduction_minter_claimed = True
        return ReductionProofMinter({self._reduction_key_id: self._reduction_secret})

    def _bytes_prove_reduction(self, rec: _Record) -> bool:
        return False

    def _reduction_health(self, rec: _Record) -> Optional[str]:
        return None                                         # N-006 is EVM-only (lending health factor); token routes unchanged

    def reduction_health_problem(self, bundle_id: str) -> Optional[str]:
        """N-006: None when a proven reduction may skip HALT / arming at SEND, else the reason. Never raises."""
        try:
            return self._reduction_health(self._get(bundle_id))
        except Exception:
            return "HEALTH_FACTOR_UNAVAILABLE"

    def proves_reduction(self, bundle_id: str, reduction_proof: Any = None) -> bool:
        """I9: True only when this bundle is a PROVEN risk reduction on this transport. Never raises."""
        try:
            rec = self._get(bundle_id)
            if self.REDUCTION_PROOF_FROM_BYTES:
                return self._bytes_prove_reduction(rec) is True
            if type(reduction_proof) is not ReductionProof or reduction_proof.bundle_id != rec.bundle_id:
                return False
            tag = reduction_proof._tags.get(self._reduction_key_id)
            return isinstance(tag, bytes) and hmac.compare_digest(tag, _reduction_tag(self._reduction_secret, rec.bundle_id))
        except Exception:
            return False

    def _proven(self, bundle_id: str, risk_reducing: Any, reduction_proof: Any) -> bool:
        if risk_reducing is not True and risk_reducing is not False:
            raise TransportBlocked("RISK_REDUCING_NOT_BOOL")
        self._get(bundle_id)                                # UNKNOWN_BUNDLE raises as before
        return risk_reducing and self.proves_reduction(bundle_id, reduction_proof)

    @staticmethod
    def _flag_unproven(res: TransportResult, claimed: bool, proven: bool) -> TransportResult:
        if claimed and not proven:
            res.detail["reduction_unproven"] = True         # treated as an opening (I9)
        return res

    def simulate(self, bundle_id: str, *, risk_reducing: bool = False, reduction_proof: Any = None) -> TransportResult:
        proven = self._proven(bundle_id, risk_reducing, reduction_proof)
        return self._flag_unproven(self._simulate_gated(bundle_id, proven), risk_reducing, proven)

    def send(self, bundle_id: str, *, risk_reducing: bool = False, reduction_proof: Any = None) -> TransportResult:
        proven = self._proven(bundle_id, risk_reducing, reduction_proof)
        unsafe = self.reduction_health_problem(bundle_id) if proven else None
        res = self._flag_unproven(self._send_gated(bundle_id, proven and unsafe is None), risk_reducing, proven and unsafe is None)
        if unsafe is not None:                              # N-006: a shape that may lower the HF is sent only as an opening
            res.detail["reduction_health_unproven"] = unsafe
        return res

    def _may_call(self, risk_reducing: bool) -> bool:
        """I1 for an opening; for a PROVEN risk reduction only allow_network (I9)."""
        return self._allow_network is True if risk_reducing else self.network_enabled

    def _simulate_gated(self, bundle_id: str, risk_reducing: bool) -> TransportResult:
        """risk_reducing here is PROVEN (I9); simulate() decides it."""
        rec = self._get(bundle_id)
        endpoint, payload = self._simulation(rec)
        method = payload["method"]
        if self._halted.is_set() and not risk_reducing:
            return TransportResult("BLOCKED", "HALTED", rec.bundle_id, method, payload, False, {"reason": self._halt_reason})
        if rec.state in (STATE_CANCELLED, STATE_SIMULATION_FAILED) or rec.state in _NEVER_RESEND:
            return TransportResult("BLOCKED", f"STATE_{rec.state}", rec.bundle_id, method, payload, False)
        if rec.simulation_unavailable >= MAX_SIMULATION_UNAVAILABLE:  # I12 cap: no network; new bytes are a new record
            return TransportResult("BLOCKED", "SIMULATION_UNAVAILABLE_CAP", rec.bundle_id, method, payload, False,
                                   {"simulation_unavailable_count": rec.simulation_unavailable, "state": rec.state,
                                    "action": "REBUILD_BUNDLE"})
        if not self._may_call(risk_reducing):
            return TransportResult("DRY_RUN", "NETWORK_NOT_ALLOWED" if risk_reducing else self._offline_code(), rec.bundle_id, method,
                                   payload, False, {"relay_host": endpoint.host})
        pre = self._preflight()
        if pre:
            return TransportResult("BLOCKED", pre, rec.bundle_id, method, payload, False)
        try:
            result = self._post(endpoint, payload)
            ok, code, detail = self._judge_simulation(rec, result)
        except TransportBlocked as exc:                     # HTTP / RPC error, unreadable reply, malformed amount: no verdict
            ok, code, detail = False, exc.code, {"detail": _clean_text(exc.detail)}
        except Exception as exc:                            # network fault: no verdict
            ok, code, detail = False, "NETWORK_ERROR", {"error": type(exc).__name__}
        if not ok and code not in self.SIMULATION_VERDICT_CODES:
            with self._lock:                                # I12: retryable, counted; a cancel / send that won the race is kept
                rec.simulation_unavailable += 1
                count = rec.simulation_unavailable
                if rec.state == STATE_SIMULATED_OK:
                    rec.state = STATE_BUILT
                    rec.detail.pop("simulation", None)
                state = rec.state
            return TransportResult(SIMULATION_UNAVAILABLE, code, rec.bundle_id, method, payload, True,
                                   {**detail, "simulation_unavailable_count": count, "state": state})
        if ok:
            moved = self._set_state(rec, STATE_SIMULATED_OK, expect=frozenset({STATE_BUILT, STATE_SIMULATED_OK}))
            if not moved:
                return TransportResult("BLOCKED", f"STATE_{rec.state}", rec.bundle_id, method, payload, True, detail)
            rec.detail["simulation"] = detail
            return TransportResult(STATE_SIMULATED_OK, code, rec.bundle_id, method, payload, True, detail)
        self._set_state(rec, STATE_SIMULATION_FAILED, expect=frozenset({STATE_BUILT, STATE_SIMULATED_OK}))
        return TransportResult(STATE_SIMULATION_FAILED, code, rec.bundle_id, method, payload, True, detail)

    def _send_gated(self, bundle_id: str, risk_reducing: bool) -> TransportResult:
        """risk_reducing here is PROVEN (I9); send() decides it."""
        rec = self._get(bundle_id)
        endpoint, payload = self._send(rec)
        method = payload["method"]
        if self._halted.is_set() and not risk_reducing:
            return TransportResult("BLOCKED", "HALTED", rec.bundle_id, method, payload, False, {"reason": self._halt_reason})
        if rec.state in _NEVER_RESEND:
            return TransportResult("BLOCKED", "DUPLICATE_SEND_REFUSED", rec.bundle_id, method, payload, False,
                                   {"state": rec.state})
        if rec.state == STATE_CANCELLED:
            return TransportResult("BLOCKED", "CANCELLED", rec.bundle_id, method, payload, False)
        if rec.state != STATE_SIMULATED_OK:
            return TransportResult("BLOCKED", "SIMULATION_REQUIRED", rec.bundle_id, method, payload, False,
                                   {"state": rec.state})
        if not self._may_call(risk_reducing):
            return TransportResult("BLOCKED", "NETWORK_NOT_ALLOWED" if risk_reducing else self._offline_code(), rec.bundle_id, method,
                                   payload, False)
        pre = self._preflight()
        if pre:
            return TransportResult("BLOCKED", pre, rec.bundle_id, method, payload, False)
        bal_endpoint, bal_payload = self._balance(rec)
        try:
            floor_ok, floor_detail = self._judge_balance(rec, self._post(bal_endpoint, bal_payload))
        except TransportBlocked as exc:
            floor_ok, floor_detail = False, {"code": exc.code, "detail": _clean_text(exc.detail)}
        except Exception as exc:
            floor_ok, floor_detail = False, {"code": "NETWORK_ERROR", "error": type(exc).__name__}
        if not floor_ok:
            if not risk_reducing:                           # openings fail closed on the reserve floor (I10)
                return TransportResult("BLOCKED", "GAS_FLOOR_BREACH" if "code" not in floor_detail else "GAS_FLOOR_UNVERIFIED",
                                       rec.bundle_id, method, payload, True, {"gas_floor": floor_detail})
            if "code" in floor_detail:                      # reduction, balance unreadable: send, flag it (I10)
                floor_detail = {**floor_detail, "floor_waived_for_reduction": "BALANCE_UNVERIFIED"}
            elif floor_detail.get("cost_covered") is not True:  # reduction the balance provably cannot pay for
                return TransportResult("BLOCKED", "REDUCTION_UNFUNDABLE", rec.bundle_id, method, payload, True,
                                       {"gas_floor": floor_detail})
            else:                                           # reduction below the reserve floor only: send, flag it (I10)
                floor_detail = {**floor_detail, "floor_waived_for_reduction": "BELOW_FLOOR"}
        if self._halted.is_set() and not risk_reducing:     # a halt during the balance read wins (over openings)
            return TransportResult("BLOCKED", "HALTED", rec.bundle_id, method, payload, True, {"reason": self._halt_reason})
        if not self._set_state(rec, STATE_SENDING, expect=frozenset({STATE_SIMULATED_OK})):
            return TransportResult("BLOCKED", "DUPLICATE_SEND_REFUSED", rec.bundle_id, method, payload, True,
                                   {"state": rec.state})

        def on_wire() -> None:
            with self._lock:
                if rec.state != STATE_SENDING:
                    raise TransportBlocked("CANCELLED_BEFORE_WIRE")
                if self._halted.is_set() and not risk_reducing:
                    raise TransportBlocked("HALTED_BEFORE_WIRE")
                rec.remote_submitted = True

        try:
            status, code, detail = self._judge_send(rec, self._post(endpoint, payload, on_wire=on_wire))
        except TransportBlocked as exc:
            code, detail = exc.code, {"detail": _clean_text(exc.detail)}
            if exc.code in _PRE_WIRE_CODES:                 # refused before any byte left: the venue never saw it
                with self._lock:
                    rec.remote_submitted = False
                status = STATE_SEND_FAILED
            elif exc.code in _AMBIGUOUS_REPLY_CODES or (
                    exc.code == "HTTP_STATUS" and exc.detail.isdigit() and 500 <= int(exc.detail) <= 599):
                status = STATE_SEND_UNCONFIRMED             # post-wire 5xx or unreadable reply: the venue may hold it
            else:
                status = STATE_SEND_FAILED                  # explicit rejection (RPC error, 4xx)
        except Exception as exc:                            # request may have left: outcome unknown, never resent (I3)
            status, code, detail = STATE_SEND_UNCONFIRMED, "NETWORK_ERROR", {"error": type(exc).__name__}
        detail = {**detail, "gas_floor": floor_detail, "remote_submitted": rec.remote_submitted}
        with self._lock:
            cancelled_during_send = rec.state == STATE_CANCELLED
            if not cancelled_during_send:
                rec.state = status
        rec.detail["send"] = detail
        if cancelled_during_send:
            detail["cancelled_during_send"] = True
            if code == "CANCELLED_BEFORE_WIRE":
                return TransportResult("CANCELLED", code, rec.bundle_id, method, payload, False, detail)
            if self.SUPPORTS_REMOTE_CANCEL and rec.remote_submitted and not rec.remote_cancel_acked:
                try:                                        # the cancel raced the send: cancel again now it is on the wire
                    remote = self._remote_cancel(rec)
                    if remote is not None:
                        detail["remote_cancel"] = {"status": remote.status, "code": remote.code}
                except Exception as exc:
                    detail["remote_cancel_error"] = type(exc).__name__
            detail["remote_cancel_needed"] = bool(self.SUPPORTS_REMOTE_CANCEL and rec.remote_submitted
                                                  and not rec.remote_cancel_acked)
            if not self.SUPPORTS_REMOTE_CANCEL and rec.remote_submitted:
                detail["remote_cancel_unavailable"] = True  # Jito / Sui: a forwarded bundle cannot be recalled
        return TransportResult(status, code, rec.bundle_id, method, payload, True, detail)

    def _remote_cancel(self, rec: _Record) -> Optional[TransportResult]:
        return None

    def _adopt_peer_simulation(self, bundle_id: str, simulation_detail: Mapping[str, Any], source: str) -> bool:
        """Fanout only (F2): marks THIS transport's record for the same deterministic bundle_id SIMULATED_OK on the strength of a
        passing simulation of the byte-identical bundle by a peer of the same venue family. Only a BUILT record moves (a failed,
        cancelled or in-flight record is never revived); no network, no arming. Returns True when the record is SIMULATED_OK."""
        rec = self._get(bundle_id)
        with self._lock:
            if rec.state == STATE_SIMULATED_OK:
                return True
            if rec.state != STATE_BUILT:
                return False
            rec.state = STATE_SIMULATED_OK
            rec.detail["simulation"] = {**dict(simulation_detail), "adopted_from": _clean_text(source, 40)}
        return True

    def _revoke_peer_simulation(self, bundle_id: str, *, definite: bool) -> Optional[str]:
        """Fanout only (F2): the latest simulate of these bytes did not pass. A definite verdict (I12) on the identical bytes latches a
        BUILT / SIMULATED_OK record SIMULATION_FAILED; otherwise only a pass adopted from a peer is withdrawn (back to BUILT). No
        network; in-flight, sent, failed and cancelled records are never touched. Returns the record state (None if unknown)."""
        try:
            rec = self._get(bundle_id)
        except TransportBlocked:
            return None
        with self._lock:
            sim = rec.detail.get("simulation")
            if definite and rec.state in (STATE_BUILT, STATE_SIMULATED_OK):
                rec.state = STATE_SIMULATION_FAILED
                rec.detail.pop("simulation", None)
            elif rec.state == STATE_SIMULATED_OK and isinstance(sim, dict) and "adopted_from" in sim:
                rec.state = STATE_BUILT
                rec.detail.pop("simulation", None)
            return rec.state

    def _latch_local_cancel(self, bundle_id: str) -> None:
        """Synchronously latches STATE_CANCELLED on this transport before any remote cancel network I/O."""
        try:
            rec = self._get(bundle_id)
        except TransportBlocked:
            return
        with self._lock:
            rec.state = STATE_CANCELLED

    def cancel(self, bundle_id: str, reason: str = "operator") -> TransportResult:
        """Local cancel latch for the bundle; never blocked by halt, arming or simulation (I8). Where the venue has a remote cancel it
        is (re)tried on every call while the send may have reached the venue and no cancel has been acknowledged."""
        try:
            rec = self._get(bundle_id)
        except TransportBlocked:
            return TransportResult("CANCELLED", "UNKNOWN_BUNDLE_NOOP", None, None, None, False)
        with self._lock:
            previous = rec.state
            rec.state = STATE_CANCELLED
        detail: Dict[str, Any] = {"previous_state": previous, "reason": _clean_text(reason),
                                  "remote_submitted": rec.remote_submitted}
        remote = None
        if self.SUPPORTS_REMOTE_CANCEL and rec.remote_submitted and not rec.remote_cancel_acked:
            try:
                remote = self._remote_cancel(rec)
            except Exception as exc:                        # local latch already holds
                detail["remote_cancel_error"] = type(exc).__name__
        elif rec.remote_submitted and not self.SUPPORTS_REMOTE_CANCEL:
            detail["remote_cancel_unavailable"] = True
        detail["remote_cancel_acked"] = rec.remote_cancel_acked
        if remote is not None:
            detail["remote_cancel"] = {"status": remote.status, "code": remote.code}
            code = "CANCELLED_LOCAL_AND_REMOTE" if rec.remote_cancel_acked else "CANCELLED_LOCAL_REMOTE_PENDING"
            return TransportResult("CANCELLED", code, rec.bundle_id, remote.method, remote.payload, remote.network_called, detail)
        if rec.remote_submitted and self.SUPPORTS_REMOTE_CANCEL and not rec.remote_cancel_acked:
            return TransportResult("CANCELLED", "CANCELLED_LOCAL_REMOTE_PENDING", rec.bundle_id, None, None, False, detail)
        return TransportResult("CANCELLED", "CANCELLED_LOCAL", rec.bundle_id, None, None, False, detail)


# --------------------------------------------------------------------------------------------------------- EVM / HyperEVM
EVM_CHAINS: Dict[str, Dict[str, Any]] = {
    "ethereum": {"chain_id": 1, "default_relay_hosts": ("relay.flashbots.net",)},
    "arbitrum": {"chain_id": 42161, "default_relay_hosts": ()},
    "base": {"chain_id": 8453, "default_relay_hosts": ()},
    "optimism": {"chain_id": 10, "default_relay_hosts": ()},
    "hyperevm": {"chain_id": 999, "default_relay_hosts": ()},
}
FLASHBOTS_AUTH_HOSTS = frozenset({"relay.flashbots.net"})
EVM_MAX_TX_BYTES = 128 * 1024                # geth's default pool limit, used as a local bound
EVM_MAX_BUNDLE_TXS = 32                      # local bound, not a venue rule
EVM_MAX_WINDOW_S = 3600                      # local bound on maxTimestamp - minTimestamp
_EVM_TYPED_TX = frozenset({0x01, 0x02, 0x04})  # EIP-2930, EIP-1559, EIP-7702; blob (0x03) network form is refused
_HEX_RE = re.compile(r"0x(?:[0-9a-fA-F]{2})+")
_EVM_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_FLASHBOTS_SIG_RE = re.compile(r"0x[0-9a-fA-F]{40}:0x[0-9a-fA-F]{130}")


def validate_evm_raw_tx(raw: Any) -> str:
    """0x-prefixed, even-length hex of a SIGNED transaction envelope. A bare 32-byte value (a key) is refused outright."""
    if not isinstance(raw, str) or len(raw) > 2 + 2 * EVM_MAX_TX_BYTES or not _HEX_RE.fullmatch(raw):
        raise TransportBlocked("EVM_RAW_TX_INVALID", "need 0x-prefixed even-length hex")
    data = bytes.fromhex(raw[2:])
    if len(data) == 32:
        raise TransportBlocked("LOOKS_LIKE_PRIVATE_KEY", "32-byte value refused; only signed transactions are accepted")
    if len(data) < 64:
        raise TransportBlocked("EVM_RAW_TX_TOO_SHORT")
    first = data[0]
    if not (first >= 0xC0 or first in _EVM_TYPED_TX):
        raise TransportBlocked("EVM_RAW_TX_TYPE_UNSUPPORTED", hex(first))
    return raw.lower()


LEG_OURS = "OURS"
LEG_FOREIGN = "FOREIGN"
LEG_UNKNOWN = "UNKNOWN"
MAX_UNLISTED_FOREIGN_LEGS = 1            # I11: the single victim (backrun) or oracle update (liquidation / OEV)
MAX_FOREIGN_SIGNER_ALLOWLIST = 32


def check_bundle_order(legs: Sequence[Tuple[Any, ...]], *, foreign_allowlist: frozenset = frozenset()) -> Dict[str, int]:
    """I11: legs are (role, touched pools/contracts[, signers]) in bundle order. Raises TransportBlocked unless the bundle is a
    backrun: no UNKNOWN leg, at least one OURS leg, every FOREIGN leg before all of ours, and at most one FOREIGN leg whose signers
    are not all on `foreign_allowlist`."""
    roles = [leg[0] for leg in legs]
    if LEG_UNKNOWN in roles:
        raise TransportBlocked("BUNDLE_SIGNER_UNRECOVERABLE", f"tx {roles.index(LEG_UNKNOWN)}: signer unreadable (fail closed)")
    if LEG_OURS not in roles:
        raise TransportBlocked("BUNDLE_HAS_NO_OURS_LEG", "no tx is signed by the configured sender / fee payer")
    seen_ours: set = set()
    any_ours = False
    for j, (role, touched, *_) in enumerate(legs):
        if role == LEG_OURS:
            any_ours = True
            seen_ours |= touched
        elif any_ours:
            if touched & seen_ours:
                raise TransportBlocked("BUNDLE_SANDWICH_SHAPE_REFUSED",
                                       f"tx {j} (not ours) follows ours on a shared pool/contract")
            raise TransportBlocked("BUNDLE_FOREIGN_TX_AFTER_OURS",
                                   f"tx {j} (not ours) follows ours; foreign txs must lead (backrun only)")
    unlisted = [j for j, leg in enumerate(legs)
                if leg[0] == LEG_FOREIGN and not (len(leg) > 2 and leg[2] and frozenset(leg[2]) <= foreign_allowlist)]
    if len(unlisted) > MAX_UNLISTED_FOREIGN_LEGS:
        raise TransportBlocked("BUNDLE_TOO_MANY_FOREIGN_LEGS",
                               f"tx {unlisted[MAX_UNLISTED_FOREIGN_LEGS]}: {len(unlisted)} foreign txs from unlisted signers; "
                               f"at most {MAX_UNLISTED_FOREIGN_LEGS} (the victim or the oracle update)")
    return {role: roles.count(role) for role in (LEG_OURS, LEG_FOREIGN, LEG_UNKNOWN)}


def _signer_allowlist(values: Any, decode: Callable[[Any], Any]) -> frozenset:
    if values is None:
        return frozenset()
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple, set, frozenset)) \
            or len(values) > MAX_FOREIGN_SIGNER_ALLOWLIST:
        raise TransportBlocked("FOREIGN_SIGNER_ALLOWLIST_INVALID", f"a sequence of at most {MAX_FOREIGN_SIGNER_ALLOWLIST} keys")
    return frozenset(decode(v) for v in values)


def _evm_signer(value: Any) -> str:
    if not isinstance(value, str) or not _EVM_ADDR_RE.fullmatch(value):
        raise TransportBlocked("FOREIGN_SIGNER_ALLOWLIST_INVALID", "EVM entries are 0x + 40 hex addresses")
    return value.lower()


def _solana_signer(value: Any) -> bytes:
    key = b58decode(value, 64) if isinstance(value, str) else b""
    if len(key) != 32:
        raise TransportBlocked("FOREIGN_SIGNER_ALLOWLIST_INVALID", "Solana entries are base58 32-byte public keys")
    return key


# typed tx -> (field count, index of `to`, index of accessList); yParity, r, s are always the last three fields
_EVM_TYPED_FIELDS = {0x01: (11, 4, 7), 0x02: (12, 5, 8), 0x04: (13, 5, 8)}


def _addr20(value: Any) -> Optional[str]:
    return "0x" + value.hex() if isinstance(value, bytes) and len(value) == 20 else None


def evm_tx_sender_and_touched(raw: str) -> Tuple[Optional[str], frozenset]:
    """(lowercase sender recovered from the signature, or None if unreadable; addresses the tx names: to, access list, 7702)."""
    try:
        import rlp                                       # lazy: only bundle builds need it (requirements.lock pins rlp, eth-keys)
        from eth_hash.auto import keccak
        from eth_keys import keys as eth_keys
        data = bytes.fromhex(raw[2:])
        if data[0] >= 0xC0:                              # legacy: [nonce, gasPrice, gas, to, value, data, v, r, s]
            items = rlp.decode(data, strict=True)
            if not isinstance(items, list) or len(items) != 9:
                return None, frozenset()
            v = int.from_bytes(items[6], "big")
            if v in (27, 28):
                recid, unsigned = v - 27, rlp.encode(items[:6])
            elif v >= 35:
                chain = (v - 35) // 2
                recid = (v - 35) % 2
                unsigned = rlp.encode(items[:6] + [chain.to_bytes((chain.bit_length() + 7) // 8, "big"), b"", b""])
            else:
                return None, frozenset()
            to, access, auth = items[3], [], []
        else:
            spec = _EVM_TYPED_FIELDS.get(data[0])
            items = rlp.decode(data[1:], strict=True) if spec else None
            if spec is None or not isinstance(items, list) or len(items) != spec[0]:
                return None, frozenset()
            recid = int.from_bytes(items[-3], "big")
            unsigned = data[:1] + rlp.encode(items[:-3])
            to, access = items[spec[1]], items[spec[2]]
            auth = items[9] if data[0] == 0x04 else []
        sig = eth_keys.Signature(vrs=(recid, int.from_bytes(items[-2], "big"), int.from_bytes(items[-1], "big")))
        sender = "0x" + sig.recover_public_key_from_msg_hash(keccak(unsigned)).to_canonical_address().hex()
        named = [to] + [e[0] for e in access if isinstance(e, list) and e] + [a[1] for a in auth if isinstance(a, list) and len(a) > 1]
        return sender, frozenset(a for a in (_addr20(x) for x in named) if a)
    except Exception:                                    # any decode / recovery failure: the signer is unknown, never guessed
        return None, frozenset()


MAX_REDUCTION_ALLOWLIST = 64
MAX_REDUCTION_TARGETS = 64                       # per kind
REDUCTION_TARGET_KINDS = ("pools", "position_managers", "tokens")
_EVM_SELECTOR_RE = re.compile(r"0x[0-9a-fA-F]{8}")
_APPROVAL_CEILING = 2 ** 128                     # at / above: never part of a proven reduction (= live_signers' cap, N-006)
SEL_REDUCE_APPROVE = "0x095ea7b3"                # approve(address,uint256)
SEL_AAVE_REPAY = "0x573ade81"                    # repay(address,uint256,uint256,address)
SEL_AAVE_WITHDRAW = "0x69328dec"                 # withdraw(address,uint256,address)
SEL_MORPHO_REPAY = "0x20b76e81"                  # repay((address,address,address,address,uint256),uint256,uint256,address,bytes)
SEL_MORPHO_WITHDRAW_COLLATERAL = "0x8720316d"    # withdrawCollateral((address,address,address,address,uint256),uint256,address,address)
SEL_NPM_DECREASE_LIQUIDITY = "0x0c49ccbe"        # decreaseLiquidity((uint256,uint128,uint256,uint256,uint256))
SEL_NPM_COLLECT = "0xfc6f7865"                   # collect((uint256,address,uint128,uint128))
RULED_SELECTORS = frozenset({SEL_REDUCE_APPROVE, SEL_AAVE_REPAY, SEL_AAVE_WITHDRAW, SEL_MORPHO_REPAY, SEL_MORPHO_WITHDRAW_COLLATERAL,
                             SEL_NPM_DECREASE_LIQUIDITY, SEL_NPM_COLLECT})   # argument checks are mandatory: never on the allowlist
# N-006: rule-proven calls that cannot lower a lending health factor (debt only falls; an NPM position is not lending collateral)
_HEALTH_NEUTRAL_SELECTORS = frozenset({SEL_REDUCE_APPROVE, SEL_AAVE_REPAY, SEL_MORPHO_REPAY, SEL_NPM_DECREASE_LIQUIDITY,
                                       SEL_NPM_COLLECT})
SEL_AAVE_GET_USER_ACCOUNT_DATA = "0xbf92857c"    # getUserAccountData(address) -> 6 words; word 1 = totalDebtBase
SEL_MORPHO_POSITION = "0x93c52062"               # position(bytes32,address) -> (supplyShares, borrowShares, collateral)
HEALTH_READ_TTL_NS = 2 * 10 ** 9                 # one no-debt reading serves the fanout pre-check and its legs' sends, no longer
HEALTH_AAVE, HEALTH_MORPHO = "aave", "morpho"
# wrappers execute calldata this module does not read: never proven, refused on the owner allowlist too
WRAPPER_SELECTORS = frozenset({"0xac9650d8", "0x5ae401dc", "0x1f0464d1", "0x252dba42", "0x82ad56cb", "0x174dea71", "0x399542e9",
                               "0xbce38bd7", "0xc3077fa9"})


def evm_tx_fields(raw: str) -> Optional[Tuple[str, int, bytes]]:
    """(lowercase `to`, value wei, calldata) of a signed legacy / 2930 / 1559 tx, or None: a contract creation, a 7702 tx (it
    rewrites our account's code: never a proven reduction) or anything unreadable."""
    try:
        import rlp                                       # lazy, as in evm_tx_sender_and_touched
        data = bytes.fromhex(raw[2:])
        if data[0] >= 0xC0:
            items, to_i = rlp.decode(data, strict=True), 3
            if not isinstance(items, list) or len(items) != 9:
                return None
        elif data[0] in (0x01, 0x02):
            spec = _EVM_TYPED_FIELDS[data[0]]
            items, to_i = rlp.decode(data[1:], strict=True), spec[1]
            if not isinstance(items, list) or len(items) != spec[0]:
                return None
        else:
            return None
        to, value, calldata = _addr20(items[to_i]), items[to_i + 1], items[to_i + 2]   # [.., to, value, data, ..] in each type
        if to is None or not isinstance(value, bytes) or not isinstance(calldata, bytes):
            return None
        return to, int.from_bytes(value, "big"), calldata
    except Exception:
        return None


def evm_tx_call(raw: str) -> Optional[Tuple[str, str]]:
    """(lowercase `to`, 4-byte selector) of a signed legacy / 2930 / 1559 tx with calldata of at least 4 bytes, else None."""
    f = evm_tx_fields(raw)
    return (f[0], "0x" + f[2][:4].hex()) if f is not None and len(f[2]) >= 4 else None


def _abi_words(data: bytes, n: int) -> Optional[List[int]]:
    body = data[4:]
    if len(body) != 32 * n:                          # exact static length: no trailing bytes a contract might read
        return None
    return [int.from_bytes(body[i:i + 32], "big") for i in range(0, len(body), 32)]


def _abi_addr(word: int) -> Optional[str]:
    return "0x%040x" % word if 0 < word < 2 ** 160 else None


def _reduction_rule(i: int, calls: Sequence[Tuple[str, int, bytes]], sender: str, targets: Mapping[str, frozenset]) -> bool:
    to, _value, data = calls[i]
    sel = "0x" + data[:4].hex()
    pools, npms, tokens = targets["pools"], targets["position_managers"], targets["tokens"]
    if sel == SEL_AAVE_REPAY:
        w = _abi_words(data, 4)
        return w is not None and to in pools and _abi_addr(w[0]) is not None and _abi_addr(w[3]) == sender
    if sel == SEL_AAVE_WITHDRAW:
        w = _abi_words(data, 3)
        return w is not None and to in pools and _abi_addr(w[0]) is not None and _abi_addr(w[2]) == sender
    if sel == SEL_MORPHO_REPAY:                      # 5-word params, assets, shares, onBehalf, offset(data) = 9 words, len 0
        w = _abi_words(data, 10)
        return w is not None and to in pools and _abi_addr(w[7]) == sender and w[8] == 9 * 32 and w[9] == 0
    if sel == SEL_MORPHO_WITHDRAW_COLLATERAL:
        w = _abi_words(data, 8)
        return w is not None and to in pools and _abi_addr(w[6]) == sender and _abi_addr(w[7]) == sender
    if sel == SEL_NPM_DECREASE_LIQUIDITY:
        w = _abi_words(data, 5)
        return w is not None and to in npms and w[1] < 2 ** 128
    if sel == SEL_NPM_COLLECT:
        w = _abi_words(data, 4)
        return w is not None and to in npms and _abi_addr(w[1]) == sender
    if sel == SEL_REDUCE_APPROVE:
        w = _abi_words(data, 2)
        spender = _abi_addr(w[0]) if w is not None else None
        return (w is not None and spender in (pools | npms) and w[1] < _APPROVAL_CEILING and (not tokens or to in tokens)
                and any(c[0] == spender for c in calls[i + 1:]))
    return False


def evm_reduction_problem(calls: Sequence[Tuple[str, int, bytes]], sender: str, targets: Mapping[str, frozenset],
                          allowlist: frozenset = frozenset()) -> Optional[str]:
    """I9: None when every (to, value, calldata) call is a PROVEN reduction for `sender` (rules above, or the owner's allowlist extra),
    else the first reason. Pure; the caller has already checked that every tx is ours and not 7702."""
    if not calls:
        return "NO_CALLS"
    for i, (to, value, data) in enumerate(calls):
        if value != 0:
            return f"VALUE_NOT_ZERO:{i}"
        if len(data) < 4:
            return f"NO_CALLDATA:{i}"
        sel = "0x" + data[:4].hex()
        if sel in WRAPPER_SELECTORS:
            return f"WRAPPER_SELECTOR:{i}"
        if not _reduction_rule(i, calls, sender, targets) and (to, sel) not in allowlist:
            return f"NOT_A_PROVEN_REDUCTION:{i}:{sel}"
    return None


def evm_reduction_health_reads(calls: Sequence[Tuple[str, int, bytes]], sender: str,
                               targets: Mapping[str, frozenset]) -> Optional[Tuple[Tuple[str, str, str], ...]]:
    """N-006, pure: for calls that already PROVE a reduction, the no-debt reads that make the send health-safe.
    () = health-neutral (approvals, repays, NPM exits only); ((kind, contract, market_id_hex), ...) = one read per position the
    bundle withdraws from; None = not provable this way (an allowlist-extra call, or keccak unavailable). Never raises."""
    try:
        reads = []
        for i, (to, _value, data) in enumerate(calls):
            sel = "0x" + data[:4].hex()
            if not _reduction_rule(i, calls, sender, targets):
                return None                              # an owner allowlist extra: its effect on the HF is unknown
            if sel in _HEALTH_NEUTRAL_SELECTORS:
                continue
            if sel == SEL_AAVE_WITHDRAW:
                reads.append((HEALTH_AAVE, to, ""))
            elif sel == SEL_MORPHO_WITHDRAW_COLLATERAL:
                from eth_hash.auto import keccak         # lazy, as in evm_tx_sender_and_touched
                reads.append((HEALTH_MORPHO, to, keccak(data[4:4 + 5 * 32]).hex()))   # Id = keccak256(abi.encode(params))
            else:
                return None
        return tuple(sorted(set(reads)))
    except Exception:
        return None


def _reduction_targets(value: Any) -> Dict[str, frozenset]:
    if value is None:
        return {k: frozenset() for k in REDUCTION_TARGET_KINDS}
    if not isinstance(value, Mapping) or not set(value) <= set(REDUCTION_TARGET_KINDS):
        raise TransportBlocked("REDUCTION_TARGETS_INVALID", f"a mapping with keys {', '.join(REDUCTION_TARGET_KINDS)}")
    out = {}
    for kind in REDUCTION_TARGET_KINDS:
        addrs = value.get(kind, ())
        if isinstance(addrs, (str, bytes)) or not isinstance(addrs, (list, tuple, set, frozenset)) \
                or len(addrs) > MAX_REDUCTION_TARGETS:
            raise TransportBlocked("REDUCTION_TARGETS_INVALID", f"{kind}: a sequence of at most {MAX_REDUCTION_TARGETS} addresses")
        if any(not isinstance(a, str) or not _EVM_ADDR_RE.fullmatch(a) or int(a, 16) == 0 for a in addrs):
            raise TransportBlocked("REDUCTION_TARGETS_INVALID", f"{kind}: entries are non-zero 0x + 40 hex addresses")
        out[kind] = frozenset(a.lower() for a in addrs)
    return out


def _reduction_allowlist(values: Any) -> frozenset:
    if values is None:
        return frozenset()
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple, set, frozenset)) \
            or len(values) > MAX_REDUCTION_ALLOWLIST:
        raise TransportBlocked("REDUCTION_ALLOWLIST_INVALID", f"a sequence of at most {MAX_REDUCTION_ALLOWLIST} (to, selector) pairs")
    out = set()
    for v in values:
        if not isinstance(v, (tuple, list)) or len(v) != 2 or not isinstance(v[0], str) or not _EVM_ADDR_RE.fullmatch(v[0]) \
                or not isinstance(v[1], str) or not _EVM_SELECTOR_RE.fullmatch(v[1])                 or v[1].lower() in WRAPPER_SELECTORS | RULED_SELECTORS:
            raise TransportBlocked("REDUCTION_ALLOWLIST_INVALID", "entries are (0x + 40 hex address, 0x + 8 hex selector): not a "
                                   "wrapper, not a selector with a built-in rule (use reduction_targets)")
        out.add((v[0].lower(), v[1].lower()))
    return frozenset(out)


def _strict_int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise TransportBlocked("INT_OUT_OF_RANGE", f"{name} must be an int in [{lo}, {hi}]")
    return value


@dataclass(frozen=True)
class EvmBundle:
    bundle_id: str
    chain: str
    chain_id: int
    txs: Tuple[str, ...]
    target_block: int
    min_timestamp: int
    max_timestamp: int
    replacement_uuid: str
    reduction_proven: bool = False                       # I9: every tx ours, not 7702, and a proven reduction call
    # N-006: None = may lower the HF and cannot be read safe; () = health-neutral; else the no-debt reads (evm_reduction_health_reads)
    reduction_health_reads: Optional[Tuple[Tuple[str, str, str], ...]] = None


class EvmPrivateRelayTransport(_RelayTransportBase):
    """Flashbots / BuilderNet-style private bundle relay. Public mempool is hard-blocked (I5); revertingTxHashes is always []."""

    ARM_ENV = "APEX_EVM_PRIVATE_RELAY_LIVE_ARMED"
    REDUCTION_PROOF_FROM_BYTES = True
    VENUE = "evm_private_relay"
    ALLOWED_METHODS = frozenset({"eth_callBundle", "eth_sendBundle", "eth_cancelBundle", "eth_getBalance", "eth_call"})
    SUPPORTS_REMOTE_CANCEL = True
    SIMULATION_VERDICT_CODES = frozenset({"SIMULATION_ERROR", "SIMULATION_REVERTED"})

    def __init__(self, *, chain: str, relay_url: str, balance_rpc_url: str, sender_address: str,
                 min_gas_balance_wei: Any, relay_allowed_hosts: Optional[Sequence[str]] = None,
                 balance_rpc_allowed_hosts: Optional[Sequence[str]] = None,
                 auth_signer: Optional[Callable[[bytes], str]] = None, broadcast_mode: str = "private_relay",
                 cancel_style: str = "eth_cancelBundle", env: Optional[Mapping[str, str]] = None, allow_network: bool = False,
                 poster: Optional[Poster] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                 test_allow_private_hosts: bool = False, foreign_signer_allowlist: Optional[Sequence[str]] = None,
                 reduction_allowlist: Optional[Sequence[Tuple[str, str]]] = None,
                 reduction_targets: Optional[Mapping[str, Sequence[str]]] = None,
                 health_reader_url: Optional[str] = None, health_reader_allowed_hosts: Optional[Sequence[str]] = None) -> None:
        if broadcast_mode != "private_relay":
            raise TransportBlocked("PUBLIC_MEMPOOL_FORBIDDEN", f"broadcast_mode={_clean_text(broadcast_mode)}")
        super().__init__(env=env, allow_network=allow_network, poster=poster, timeout_s=timeout_s,
                         test_allow_private_hosts=test_allow_private_hosts)
        spec = EVM_CHAINS.get(chain) if isinstance(chain, str) else None
        if spec is None:
            raise TransportBlocked("EVM_CHAIN_UNKNOWN", _clean_text(chain))
        if cancel_style not in ("eth_cancelBundle", "empty_replacement"):
            raise TransportBlocked("CANCEL_STYLE_INVALID")
        if not isinstance(sender_address, str) or not _EVM_ADDR_RE.fullmatch(sender_address):
            raise TransportBlocked("EVM_ADDRESS_INVALID", "sender_address must be 0x + 40 hex (public address)")
        if auth_signer is not None and not callable(auth_signer):
            raise TransportBlocked("AUTH_SIGNER_NOT_CALLABLE")
        self.chain = chain
        self.chain_id = int(spec["chain_id"])
        relay_hosts = frozenset(spec["default_relay_hosts"]) | _hosts(relay_allowed_hosts, "relay_allowed_hosts")
        self.relay = validate_relay_url(relay_url, relay_hosts, allow_private_for_tests=self._test_private)
        self.balance_rpc = validate_relay_url(balance_rpc_url, _hosts(balance_rpc_allowed_hosts, "balance_rpc_allowed_hosts"),
                                              allow_private_for_tests=self._test_private)
        self.health_reader: Optional[RelayEndpoint] = None                                          # N-006, OUR OWN RPC
        if health_reader_url is not None:
            self.health_reader = validate_relay_url(health_reader_url, _hosts(health_reader_allowed_hosts,
                                                                              "health_reader_allowed_hosts"),
                                                    allow_private_for_tests=self._test_private)
            if self.health_reader.host == self.relay.host or self.health_reader.host in relay_hosts \
                    or self.health_reader.host in ETHEREUM_BUILDER_HOSTS:
                raise TransportBlocked("HEALTH_READER_IS_RELAY", "the no-debt read must come from our own RPC, never a builder")
        self.sender_address = sender_address.lower()
        self.foreign_signer_allowlist = _signer_allowlist(foreign_signer_allowlist, _evm_signer)     # I11, owner-configured
        self.reduction_allowlist = _reduction_allowlist(reduction_allowlist)                       # I9, owner's optional extra
        self.reduction_targets = _reduction_targets(reduction_targets)                             # I9, the executor's contracts
        self.min_gas_balance_wei = strict_decimal(min_gas_balance_wei, "min_gas_balance_wei", integral=True,
                                                  min_value=Decimal(0))
        self._auth_signer = auth_signer
        self._cancel_style = cancel_style

    def _preflight(self) -> Optional[str]:
        if self.relay.host in FLASHBOTS_AUTH_HOSTS and self._auth_signer is None:
            return "AUTH_SIGNER_REQUIRED"
        return None

    def _auth_headers(self, endpoint: RelayEndpoint, body: bytes) -> Dict[str, str]:
        if endpoint.host != self.relay.host or self._auth_signer is None:
            return {}
        value = self._auth_signer(body)
        if not isinstance(value, str) or not _FLASHBOTS_SIG_RE.fullmatch(value):
            raise TransportBlocked("AUTH_SIGNATURE_MALFORMED")
        return {"X-Flashbots-Signature": value}

    def build_bundle(self, raw_txs: Sequence[str], *, target_block: int, min_timestamp: int, max_timestamp: int) -> EvmBundle:
        if isinstance(raw_txs, (str, bytes)) or not isinstance(raw_txs, (list, tuple)):
            raise TransportBlocked("EVM_BUNDLE_TXS_INVALID", "a list of signed raw transactions")
        if not 1 <= len(raw_txs) <= EVM_MAX_BUNDLE_TXS:
            raise TransportBlocked("EVM_BUNDLE_SIZE", f"1..{EVM_MAX_BUNDLE_TXS} transactions")
        txs = tuple(validate_evm_raw_tx(t) for t in raw_txs)
        if len(set(txs)) != len(txs):
            raise TransportBlocked("EVM_BUNDLE_DUPLICATE_TX")
        legs = []
        for t in txs:
            sender, touched = evm_tx_sender_and_touched(t)
            role = LEG_UNKNOWN if sender is None else LEG_OURS if sender == self.sender_address else LEG_FOREIGN
            legs.append((role, touched, frozenset() if sender is None else frozenset({sender})))
        check_bundle_order(legs, foreign_allowlist=self.foreign_signer_allowlist)                # I11
        block = _strict_int(target_block, "target_block", 1, 2 ** 63 - 1)
        lo = _strict_int(min_timestamp, "min_timestamp", 0, 2 ** 40)
        hi = _strict_int(max_timestamp, "max_timestamp", 1, 2 ** 40)
        if hi < lo or hi - lo > EVM_MAX_WINDOW_S:
            raise TransportBlocked("EVM_TIMESTAMP_WINDOW_INVALID", f"need min <= max and window <= {EVM_MAX_WINDOW_S}s")
        bid = _bundle_id("evm_bundle", {"chain_id": self.chain_id, "txs": list(txs), "block": block, "min_ts": lo, "max_ts": hi})
        ruuid = str(uuid.UUID(bytes=hashlib.sha256(bid.encode("ascii")).digest()[:16], version=4))
        fields = [evm_tx_fields(t) for t in txs]                                                   # I9: proof from the bytes
        proven = all(leg[0] == LEG_OURS for leg in legs) and all(f is not None for f in fields) \
            and evm_reduction_problem(fields, self.sender_address, self.reduction_targets, self.reduction_allowlist) is None
        reads = evm_reduction_health_reads(fields, self.sender_address, self.reduction_targets) if proven else None   # N-006
        return self._register(bid, EvmBundle(bid, self.chain, self.chain_id, txs, block, lo, hi, ruuid, proven, reads))

    def _bytes_prove_reduction(self, rec: _Record) -> bool:
        return getattr(rec.bundle, "reduction_proven", False) is True

    def reduction_problem(self, calls: Sequence[Tuple[str, int, str]]) -> Optional[str]:
        """Boot self-check (I9): None when unsigned (to, value_wei, 0x calldata) calls signed by sender_address would be a PROVEN
        reduction here, else the reason. Never raises."""
        try:
            parsed = [(to.lower(), value, bytes.fromhex(data[2:])) for to, value, data in calls
                      if isinstance(to, str) and _EVM_ADDR_RE.fullmatch(to) and type(value) is int
                      and isinstance(data, str) and data[:2] == "0x"]
            if len(parsed) != len(calls):
                return "CALL_MALFORMED"
            return evm_reduction_problem(parsed, self.sender_address, self.reduction_targets, self.reduction_allowlist)
        except Exception as exc:
            return f"CALL_MALFORMED:{type(exc).__name__}"

    def can_prove_reduction(self, calls: Sequence[Tuple[str, int, str]]) -> bool:
        return self.reduction_problem(calls) is None

    def _simulation(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        b: EvmBundle = rec.bundle
        return self.relay, rpc_payload("eth_callBundle", [{"txs": list(b.txs), "blockNumber": hex(b.target_block),
                                                           "stateBlockNumber": "latest"}])

    def _judge_simulation(self, rec: _Record, result: Any) -> Tuple[bool, str, Dict[str, Any]]:
        b: EvmBundle = rec.bundle
        if not isinstance(result, dict):
            return False, "MALFORMED_SIMULATION", {}
        if result.get("error") is not None:                  # any error value, even "" or false, fails the gate
            return False, "SIMULATION_ERROR", {"error": _clean_text(str(result.get("error")))}
        rows = result.get("results")
        if not isinstance(rows, list) or len(rows) != len(b.txs):
            return False, "MALFORMED_SIMULATION", {"rows": len(rows) if isinstance(rows, list) else None}
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                return False, "MALFORMED_SIMULATION", {"index": i}
            if row.get("error") is not None or row.get("revert") is not None:   # catches revert: "" (empty revert data)
                why = row.get("error") if row.get("error") is not None else row.get("revert")
                return False, "SIMULATION_REVERTED", {"index": i, "error": _clean_text(str(why))}
            if "gasUsed" not in row and "txHash" not in row:   # an empty row is not proof that the tx executed
                return False, "MALFORMED_SIMULATION", {"index": i, "missing": "gasUsed/txHash"}
        if "gasFees" not in result:
            return False, "SIMULATION_GAS_FEES_MISSING", {}
        try:
            fees = _amount_from_reply(result.get("gasFees"), "gasFees", allow_hex=True)
        except TransportBlocked as exc:
            return False, "SIMULATION_GAS_FEES_MALFORMED", {"detail": exc.code}
        gas = result.get("totalGasUsed")
        detail: Dict[str, Any] = {"txs": len(rows), "gas_fees_wei": str(fees)}
        if isinstance(gas, int) and not isinstance(gas, bool):
            detail["total_gas_used"] = gas
        return True, "SIMULATION_OK", detail             # N-006: nothing in this (relay-supplied) reply opens the HALT waiver

    def _reduction_health(self, rec: _Record) -> Optional[str]:
        """N-006: None when a proven reduction cannot lower a health factor: health-neutral bytes, or our own RPC reads no debt on
        every position the bundle withdraws from. Otherwise the reason (the send is then an opening). Fails closed."""
        reads = getattr(rec.bundle, "reduction_health_reads", None)
        if reads == ():
            return None
        if reads is None:
            return "HEALTH_UNPROVABLE_CALL"
        if self.health_reader is None:
            return "HEALTH_READER_NOT_CONFIGURED"
        if self._allow_network is not True:
            return "HEALTH_READ_NOT_ALLOWED"
        if rec.state != STATE_SIMULATED_OK:                  # nothing to send yet: no read, no waiver
            return "HEALTH_READ_SKIPPED"
        with self._lock:
            cached = rec.detail.get("reduction_health")
        if isinstance(cached, tuple) and time.monotonic_ns() - cached[0] <= HEALTH_READ_TTL_NS:
            return cached[1]
        verdict: Optional[str] = None
        for kind, contract, market in reads:
            if kind == HEALTH_AAVE:
                data, words, debt_word = SEL_AAVE_GET_USER_ACCOUNT_DATA + "%064x" % int(self.sender_address, 16), 6, 1
            else:
                data, words, debt_word = SEL_MORPHO_POSITION + market + "%064x" % int(self.sender_address, 16), 3, 1
            try:
                raw = self._post(self.health_reader, rpc_payload("eth_call", [{"to": contract, "data": data}, "latest"]))
                if not isinstance(raw, str) or raw[:2] != "0x" or len(raw) != 2 + 64 * words \
                        or not re.fullmatch(r"[0-9a-fA-F]*", raw[2:]):
                    verdict = "HEALTH_READ_FAILED"
                    break
                if int(raw[2 + 64 * debt_word:2 + 64 * (debt_word + 1)], 16) != 0:
                    verdict = "DEBT_OPEN"                    # a withdraw could lower the HF: fail closed (no own-sim here)
                    break
            except Exception:
                verdict = "HEALTH_READ_FAILED"
                break
        with self._lock:
            rec.detail["reduction_health"] = (time.monotonic_ns(), verdict)
        return verdict

    def _balance(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        return self.balance_rpc, rpc_payload("eth_getBalance", [self.sender_address, "latest"])

    def _judge_balance(self, rec: _Record, result: Any) -> Tuple[bool, Dict[str, Any]]:
        wei = _amount_from_reply(result, "eth_getBalance", allow_hex=True)
        sim = rec.detail.get("simulation") or {}
        if "gas_fees_wei" not in sim:
            raise TransportBlocked("GAS_FEES_UNKNOWN", "no simulated gasFees for this bundle")
        fees = _uint256(Decimal(sim["gas_fees_wei"]), "gas_fees_wei")
        need = _EXACT.add(self.min_gas_balance_wei, fees)
        detail = {"balance_wei": str(wei), "balance_eth": str(wei_to_eth(wei)),
                  "floor_wei": str(self.min_gas_balance_wei), "floor_eth": str(wei_to_eth(self.min_gas_balance_wei)),
                  "simulated_gas_fees_wei": str(fees), "required_wei": str(need), "required_eth": str(wei_to_eth(need)),
                  "cost_covered": wei >= fees}
        return wei >= need, detail

    def _send(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        b: EvmBundle = rec.bundle
        return self.relay, rpc_payload("eth_sendBundle", [{
            "txs": list(b.txs),
            "blockNumber": hex(b.target_block),
            "minTimestamp": b.min_timestamp,
            "maxTimestamp": b.max_timestamp,
            "revertingTxHashes": [],               # I6: zero reverting txs allowed, the bundle is all-or-nothing
            "replacementUuid": b.replacement_uuid,
        }])

    def _judge_send(self, rec: _Record, result: Any) -> Tuple[str, str, Dict[str, Any]]:
        h = result.get("bundleHash") if isinstance(result, dict) else None
        if isinstance(h, str) and re.fullmatch(r"0x[0-9a-fA-F]{64}", h):
            return STATE_SENT, "RELAY_ACCEPTED", {"relay_bundle_hash": h.lower()}
        return STATE_SEND_UNCONFIRMED, "RELAY_REPLY_WITHOUT_BUNDLE_HASH", {}

    def build_cancel_payload(self, bundle_id: str) -> Dict[str, Any]:
        b: EvmBundle = self._get(bundle_id).bundle
        if self._cancel_style == "empty_replacement":
            return rpc_payload("eth_sendBundle", [{"txs": [], "blockNumber": hex(b.target_block),
                                                   "revertingTxHashes": [], "replacementUuid": b.replacement_uuid}])
        return rpc_payload("eth_cancelBundle", [{"replacementUuid": b.replacement_uuid}])

    def _remote_cancel(self, rec: _Record) -> Optional[TransportResult]:
        """Retried on every cancel() while rec.remote_submitted and not rec.remote_cancel_acked (a failed cancel is not final)."""
        if not rec.remote_submitted or rec.remote_cancel_acked:
            return None
        payload = self.build_cancel_payload(rec.bundle_id)
        # Cancel is a risk reduction: it ignores the halt latch and arming, and needs only allow_network (I8, I9; review P0-2).
        if self._allow_network is not True or self._preflight():
            return TransportResult("DRY_RUN", "REMOTE_CANCEL_NOT_SENT", rec.bundle_id, payload["method"], payload, False)
        try:
            self._post(self.relay, payload)
        except TransportBlocked as exc:
            return TransportResult("SEND_FAILED", exc.code, rec.bundle_id, payload["method"], payload, True)
        except Exception as exc:
            return TransportResult("SEND_FAILED", f"NETWORK_ERROR:{type(exc).__name__}", rec.bundle_id, payload["method"],
                                   payload, True)
        with self._lock:
            rec.remote_cancel_acked = True
        return TransportResult("CANCELLED", "REMOTE_CANCEL_ACCEPTED", rec.bundle_id, payload["method"], payload, True)


# --------------------------------------------------------------------------------------------------------- Solana / Jito
JITO_BLOCK_ENGINE_HOSTS = frozenset({
    "frankfurt.mainnet.block-engine.jito.wtf",
    "amsterdam.mainnet.block-engine.jito.wtf",
    "ny.mainnet.block-engine.jito.wtf",
})
JITO_NON_OPTIMAL_HOSTS: Dict[str, str] = {
    "tokyo.mainnet.block-engine.jito.wtf": (
        "TOKYO_NON_OPTIMAL_FOR_SOLANA_JITO: the APEX Tokyo server is placed for Hyperliquid; Solana leader and stake traffic is "
        "mainly EU/US, so use Frankfurt, Amsterdam or NY for Jito bundles"),
}
JITO_BUNDLE_PATH = "/api/v1/bundles"
JITO_MAX_TXS_PER_BUNDLE = 5
JITO_MIN_TIP_LAMPORTS = 1000
SOLANA_MAX_TX_BYTES = 1232
_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {ch: i for i, ch in enumerate(_B58_ALPHABET)}


def b58decode(text: str, max_len: int = 2048) -> bytes:
    if not isinstance(text, str) or not text or len(text) > max_len:
        raise TransportBlocked("BASE58_INVALID", "empty or too long")
    n = 0
    for ch in text:
        idx = _B58_INDEX.get(ch)
        if idx is None:
            raise TransportBlocked("BASE58_INVALID", "character outside the base58 alphabet")
        n = n * 58 + idx
    body = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    return b"\x00" * (len(text) - len(text.lstrip("1"))) + body


def _b64decode(text: Any, max_bytes: int, code: str) -> bytes:
    if not isinstance(text, str) or not text or len(text) > 4 * ((max_bytes + 2) // 3) + 4:
        raise TransportBlocked(code, "empty or too long")
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise TransportBlocked(code, "not strict base64") from None
    if not data or len(data) > max_bytes:
        raise TransportBlocked(code, "decoded size out of range")
    return data


def _compact_u16(data: bytes, offset: int) -> Tuple[int, int]:
    value = 0
    for i in range(3):
        if offset + i >= len(data):
            raise TransportBlocked("SOLANA_TX_MALFORMED", "truncated compact-u16")
        byte = data[offset + i]
        value |= (byte & 0x7F) << (7 * i)
        if not byte & 0x80:
            return value, offset + i + 1
    raise TransportBlocked("SOLANA_TX_MALFORMED", "compact-u16 too long")


def validate_solana_signed_tx(data: bytes) -> int:
    """Serialized Solana transaction with >= 1 non-zero signature and within the 1232-byte packet. Returns signature count."""
    if not 1 <= len(data) <= SOLANA_MAX_TX_BYTES:
        raise TransportBlocked("SOLANA_TX_SIZE", f"1..{SOLANA_MAX_TX_BYTES} bytes")
    count, off = _compact_u16(data, 0)
    if count < 1:
        raise TransportBlocked("SOLANA_TX_UNSIGNED", "zero signatures")
    if len(data) < off + 64 * count + 3:
        raise TransportBlocked("SOLANA_TX_MALFORMED", "shorter than its signatures and message header")
    zero = bytes(64)
    for i in range(count):
        if data[off + 64 * i: off + 64 * (i + 1)] == zero:
            raise TransportBlocked("SOLANA_TX_UNSIGNED", f"signature {i} is empty")
    return count


def solana_tx_signers_and_writable(data: bytes) -> Optional[Tuple[frozenset, frozenset]]:
    """(required signer keys, writable static account keys) from a legacy or v0 message, or None when the message is unreadable."""
    try:
        count, off = _compact_u16(data, 0)
        off += 64 * count
        if data[off] & 0x80:                             # versioned message prefix: only v0 is defined
            if data[off] & 0x7F:
                return None
            off += 1
        n_req, n_ro_signed, n_ro_unsigned = data[off], data[off + 1], data[off + 2]
        n_keys, off = _compact_u16(data, off + 3)
        if n_req != count or n_req > n_keys or n_ro_signed > n_req or n_ro_unsigned > n_keys - n_req \
                or len(data) < off + 32 * n_keys:
            return None
        keys = [data[off + 32 * i: off + 32 * (i + 1)] for i in range(n_keys)]
        return frozenset(keys[:n_req]), frozenset(keys[:n_req - n_ro_signed] + keys[n_req:n_keys - n_ro_unsigned])
    except (TransportBlocked, IndexError):
        return None


@dataclass(frozen=True)
class JitoBundle:
    bundle_id: str
    txs_base64: Tuple[str, ...]
    tip_lamports: Decimal
    input_encoding: str


class SolanaJitoBundleTransport(_RelayTransportBase):
    """Jito bundle: simulateBundle on a Jito-enabled RPC, getBalance floor, then sendBundle to an allowlisted block engine."""

    ARM_ENV = "APEX_SOLANA_JITO_LIVE_ARMED"
    VENUE = "solana_jito"
    ALLOWED_METHODS = frozenset({"simulateBundle", "sendBundle", "getBalance"})
    SIMULATION_VERDICT_CODES = frozenset({"SIMULATION_FAILED", "SIMULATION_TX_ERROR"})

    def __init__(self, *, block_engine_url: str, simulation_rpc_url: str, fee_payer: str, max_tip_lamports: Any,
                 min_balance_lamports: Any, simulation_allowed_hosts: Optional[Sequence[str]] = None,
                 allow_non_optimal_region: bool = False, env: Optional[Mapping[str, str]] = None, allow_network: bool = False,
                 poster: Optional[Poster] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                 test_allow_private_hosts: bool = False, foreign_signer_allowlist: Optional[Sequence[str]] = None) -> None:
        super().__init__(env=env, allow_network=allow_network, poster=poster, timeout_s=timeout_s,
                         test_allow_private_hosts=test_allow_private_hosts)
        if not isinstance(allow_non_optimal_region, bool):
            raise TransportBlocked("FLAG_NOT_BOOL", "allow_non_optimal_region")
        engines = JITO_BLOCK_ENGINE_HOSTS | (frozenset(JITO_NON_OPTIMAL_HOSTS) if allow_non_optimal_region else frozenset())
        try:
            self.block_engine = validate_relay_url(block_engine_url, engines, required_path=JITO_BUNDLE_PATH,
                                                   allow_private_for_tests=self._test_private)
        except TransportBlocked as exc:
            host = (urllib.parse.urlsplit(block_engine_url).hostname or "") if isinstance(block_engine_url, str) else ""
            if exc.code == "RELAY_HOST_NOT_ALLOWLISTED" and host in JITO_NON_OPTIMAL_HOSTS:
                raise TransportBlocked("JITO_REGION_NON_OPTIMAL", JITO_NON_OPTIMAL_HOSTS[host]) from None
            raise
        if self.block_engine.host in JITO_NON_OPTIMAL_HOSTS:
            self._warnings.append(JITO_NON_OPTIMAL_HOSTS[self.block_engine.host])
        self.simulation_rpc = validate_relay_url(simulation_rpc_url, _hosts(simulation_allowed_hosts, "simulation_allowed_hosts"),
                                                 allow_private_for_tests=self._test_private)
        if not isinstance(fee_payer, str) or len(b58decode(fee_payer, 64)) != 32:
            raise TransportBlocked("SOLANA_PUBKEY_INVALID", "fee_payer must be a base58 32-byte public key")
        self.fee_payer = fee_payer
        self._fee_payer_key = b58decode(fee_payer, 64)
        self.foreign_signer_allowlist = _signer_allowlist(foreign_signer_allowlist, _solana_signer)  # I11, owner-configured
        self.max_tip_lamports = strict_decimal(max_tip_lamports, "max_tip_lamports", integral=True,
                                               min_value=Decimal(JITO_MIN_TIP_LAMPORTS))
        self.min_balance_lamports = strict_decimal(min_balance_lamports, "min_balance_lamports", integral=True,
                                                   min_value=Decimal(0))

    @property
    def warnings(self) -> List[str]:
        return list(self._warnings)

    def build_bundle(self, txs: Sequence[str], *, tip_lamports: Any, encoding: str = "base64") -> JitoBundle:
        """`tip_lamports` is the tip the signer put in the bundle's own transfer to a Jito tip account (declared, then capped)."""
        if encoding not in ("base64", "base58"):
            raise TransportBlocked("SOLANA_ENCODING_INVALID", "base64 or base58")
        if isinstance(txs, (str, bytes)) or not isinstance(txs, (list, tuple)):
            raise TransportBlocked("JITO_BUNDLE_TXS_INVALID", "a list of signed serialized transactions")
        if not 1 <= len(txs) <= JITO_MAX_TXS_PER_BUNDLE:
            raise TransportBlocked("JITO_MAX_5_TXS", f"a Jito bundle holds 1..{JITO_MAX_TXS_PER_BUNDLE} transactions")
        raw: List[bytes] = []
        for t in txs:
            data = b58decode(t, 1800) if encoding == "base58" else _b64decode(t, SOLANA_MAX_TX_BYTES, "BASE64_INVALID")
            validate_solana_signed_tx(data)
            raw.append(data)
        if len(set(raw)) != len(raw):
            raise TransportBlocked("JITO_BUNDLE_DUPLICATE_TX")
        legs = []
        for data in raw:
            parsed = solana_tx_signers_and_writable(data)
            role = LEG_UNKNOWN if parsed is None else LEG_OURS if self._fee_payer_key in parsed[0] else LEG_FOREIGN
            legs.append((role, frozenset(), frozenset()) if parsed is None else (role, parsed[1], parsed[0]))
        check_bundle_order(legs, foreign_allowlist=self.foreign_signer_allowlist)                # I11
        tip = strict_decimal(tip_lamports, "tip_lamports", integral=True, min_value=Decimal(JITO_MIN_TIP_LAMPORTS))
        if tip > self.max_tip_lamports:
            raise TransportBlocked("JITO_TIP_ABOVE_CAP", f"{tip} > max_tip_lamports {self.max_tip_lamports}")
        b64 = tuple(base64.b64encode(d).decode("ascii") for d in raw)
        # The id comes from the signed bytes only: the tip is inside them, so a caller-declared figure cannot fork the identity.
        bid = _bundle_id("jito_bundle", {"txs_sha256": [_sha256_hex(d) for d in raw]})
        tracked = self._register(bid, JitoBundle(bid, b64, tip, encoding))
        if tracked.tip_lamports != tip:
            raise TransportBlocked("JITO_TIP_DECLARATION_CONFLICT",
                                   f"these signed bytes were declared with tip {tracked.tip_lamports}, not {tip}")
        return tracked

    def _simulation(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        b: JitoBundle = rec.bundle
        n = len(b.txs_base64)
        return self.simulation_rpc, rpc_payload("simulateBundle", [
            {"encodedTransactions": list(b.txs_base64)},
            {"preExecutionAccountsConfigs": [None] * n, "postExecutionAccountsConfigs": [None] * n},
        ])

    def _judge_simulation(self, rec: _Record, result: Any) -> Tuple[bool, str, Dict[str, Any]]:
        b: JitoBundle = rec.bundle
        value = result.get("value") if isinstance(result, dict) else None
        if not isinstance(value, dict) or "summary" not in value:
            return False, "MALFORMED_SIMULATION", {}
        summary = value.get("summary")
        if summary != "succeeded":
            return False, "SIMULATION_FAILED", {"summary": _clean_text(json.dumps(summary, default=str))}
        rows = value.get("transactionResults")
        if not isinstance(rows, list) or len(rows) != len(b.txs_base64):
            return False, "MALFORMED_SIMULATION", {"rows": len(rows) if isinstance(rows, list) else None}
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                return False, "MALFORMED_SIMULATION", {"index": i}
            if row.get("err") is not None:
                return False, "SIMULATION_TX_ERROR", {"index": i, "err": _clean_text(json.dumps(row.get("err"), default=str))}
        return True, "SIMULATION_OK", {"transactions": len(rows)}

    def _balance(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        return self.simulation_rpc, rpc_payload("getBalance", [self.fee_payer, {"commitment": "confirmed"}])

    def _judge_balance(self, rec: _Record, result: Any) -> Tuple[bool, Dict[str, Any]]:
        b: JitoBundle = rec.bundle
        value = result.get("value") if isinstance(result, dict) else None
        lamports = _amount_from_reply(value, "getBalance")
        need = _EXACT.add(self.min_balance_lamports, b.tip_lamports)
        detail = {"balance_lamports": str(lamports), "balance_sol": str(lamports_to_sol(lamports)),
                  "floor_lamports": str(self.min_balance_lamports), "tip_lamports": str(b.tip_lamports),
                  "required_lamports": str(need), "cost_covered": lamports >= b.tip_lamports}
        return lamports >= need, detail

    def _send(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        b: JitoBundle = rec.bundle
        return self.block_engine, rpc_payload("sendBundle", [list(b.txs_base64), {"encoding": "base64"}])

    def _judge_send(self, rec: _Record, result: Any) -> Tuple[str, str, Dict[str, Any]]:
        if isinstance(result, str) and re.fullmatch(r"[0-9a-fA-F]{64}", result):
            return STATE_SENT, "BLOCK_ENGINE_ACCEPTED", {"jito_bundle_id": result.lower()}
        return STATE_SEND_UNCONFIRMED, "BLOCK_ENGINE_REPLY_WITHOUT_BUNDLE_ID", {}


# --------------------------------------------------------------------------------------------------------- Sui PTB
SUI_MAX_TX_BYTES = 128 * 1024                # protocol max transaction size, used as a local bound
SUI_REQUEST_TYPES = ("WaitForLocalExecution", "WaitForEffectsCert")
SUI_COIN_TYPE = "0x2::sui::SUI"
_SUI_SIG_FLAGS = frozenset({0x00, 0x01, 0x02, 0x03, 0x05, 0x06})   # ed25519, secp256k1, secp256r1, multisig, zkLogin, passkey
_SUI_ADDR_RE = re.compile(r"0x[0-9a-f]{64}")


@dataclass(frozen=True)
class SuiPtb:
    bundle_id: str
    tx_bytes_b64: str
    signatures_b64: Tuple[str, ...]
    gas_budget_mist: Decimal


class SuiPtbTransport(_RelayTransportBase):
    """Sui PTB: dry-run (status == success, exact gas budget) -> balance floor -> execute. No default host (JSON-RPC deprecation)."""

    ARM_ENV = "APEX_SUI_PTB_LIVE_ARMED"
    VENUE = "sui_ptb"
    ALLOWED_METHODS = frozenset({"sui_dryRunTransactionBlock", "sui_executeTransactionBlock", "suix_getBalance"})
    SIMULATION_VERDICT_CODES = frozenset({"DRY_RUN_FAILED", "GAS_BUDGET_MISMATCH", "GAS_BUDGET_EXCEEDED", "GAS_OWNER_MISMATCH",
                                          "SENDER_MISMATCH"})

    def __init__(self, *, rpc_url: str, allowed_hosts: Optional[Sequence[str]], sender: str, max_gas_budget_mist: Any,
                 gas_floor_mist: Any, request_type: str = "WaitForLocalExecution", env: Optional[Mapping[str, str]] = None,
                 allow_network: bool = False, poster: Optional[Poster] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                 test_allow_private_hosts: bool = False) -> None:
        super().__init__(env=env, allow_network=allow_network, poster=poster, timeout_s=timeout_s,
                         test_allow_private_hosts=test_allow_private_hosts)
        if request_type not in SUI_REQUEST_TYPES:
            raise TransportBlocked("SUI_REQUEST_TYPE_INVALID", _clean_text(request_type))
        self.rpc = validate_relay_url(rpc_url, _hosts(allowed_hosts, "allowed_hosts"), allow_private_for_tests=self._test_private)
        if not isinstance(sender, str) or not _SUI_ADDR_RE.fullmatch(sender):
            raise TransportBlocked("SUI_ADDRESS_INVALID", "sender must be 0x + 64 lowercase hex (public address)")
        self.sender = sender
        self.request_type = request_type
        self.max_gas_budget_mist = strict_decimal(max_gas_budget_mist, "max_gas_budget_mist", integral=True,
                                                  min_value=Decimal(1))
        self.gas_floor_mist = strict_decimal(gas_floor_mist, "gas_floor_mist", integral=True, min_value=Decimal(0))
        self._warnings.append("SUI_JSON_RPC_DEPRECATED: confirm the provider still serves sui_* JSON-RPC before arming")

    def build_transaction(self, tx_bytes_b64: str, signatures_b64: Sequence[str], *, gas_budget_mist: Any) -> SuiPtb:
        tx = _b64decode(tx_bytes_b64, SUI_MAX_TX_BYTES, "SUI_TX_BYTES_INVALID")
        if isinstance(signatures_b64, (str, bytes)) or not isinstance(signatures_b64, (list, tuple)):
            raise TransportBlocked("SUI_SIGNATURES_INVALID", "a list of base64 serialized signatures")
        if not 1 <= len(signatures_b64) <= 10:
            raise TransportBlocked("SUI_SIGNATURES_INVALID", "1..10 signatures (explicitly signed PTB required)")
        for s in signatures_b64:
            sig = _b64decode(s, 4096, "SUI_SIGNATURE_INVALID")
            if sig[0] not in _SUI_SIG_FLAGS or len(sig) < 65:
                raise TransportBlocked("SUI_SIGNATURE_INVALID", "unknown scheme flag or too short")
        budget = strict_decimal(gas_budget_mist, "gas_budget_mist", integral=True, min_value=Decimal(1))
        if budget > self.max_gas_budget_mist:
            raise TransportBlocked("SUI_GAS_BUDGET_ABOVE_CAP", f"{budget} > {self.max_gas_budget_mist}")
        canon_tx = base64.b64encode(tx).decode("ascii")
        # The id comes from the signed transaction bytes only (they already carry the gas budget and sender).
        bid = _bundle_id("sui_ptb", {"tx_sha256": _sha256_hex(tx)})
        tracked = self._register(bid, SuiPtb(bid, canon_tx, tuple(signatures_b64), budget))
        if tracked.gas_budget_mist != budget:
            raise TransportBlocked("SUI_GAS_BUDGET_DECLARATION_CONFLICT", f"{tracked.gas_budget_mist} != {budget}")
        if tracked.signatures_b64 != tuple(signatures_b64):
            raise TransportBlocked("SUI_SIGNATURE_CONFLICT", "these transaction bytes are tracked with other signatures")
        return tracked

    def _simulation(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        return self.rpc, rpc_payload("sui_dryRunTransactionBlock", [rec.bundle.tx_bytes_b64])

    def _judge_simulation(self, rec: _Record, result: Any) -> Tuple[bool, str, Dict[str, Any]]:
        p: SuiPtb = rec.bundle
        effects = result.get("effects") if isinstance(result, dict) else None
        status = effects.get("status") if isinstance(effects, dict) else None
        if not isinstance(status, dict) or not isinstance(status.get("status"), str):
            return False, "MALFORMED_SIMULATION", {}           # no effects status: not a verdict (I12)
        if status.get("status") != "success":
            err = status.get("error")
            return False, "DRY_RUN_FAILED", {"error": _clean_text(str(err))} if err else {}
        gas_data = (result.get("input") or {}).get("gasData") if isinstance(result.get("input"), dict) else None
        if not isinstance(gas_data, dict) or "budget" not in gas_data:
            return False, "GAS_BUDGET_UNVERIFIED", {}
        declared = _amount_from_reply(gas_data.get("budget"), "gasData.budget")
        if declared != p.gas_budget_mist:
            return False, "GAS_BUDGET_MISMATCH", {"signed_budget": str(declared), "declared_budget": str(p.gas_budget_mist)}
        if gas_data.get("owner") != self.sender:             # missing / None owner fails closed too
            return False, "GAS_OWNER_MISMATCH", {}
        if result["input"].get("sender") != self.sender:
            return False, "SENDER_MISMATCH", {}
        used = effects.get("gasUsed")
        if not isinstance(used, dict):
            return False, "GAS_USED_MISSING", {}
        comp = _amount_from_reply(used.get("computationCost"), "computationCost")
        storage = _amount_from_reply(used.get("storageCost"), "storageCost")
        rebate = _amount_from_reply(used.get("storageRebate", "0"), "storageRebate")
        gross = _EXACT.add(comp, storage)
        if gross > p.gas_budget_mist:
            return False, "GAS_BUDGET_EXCEEDED", {"gross_gas_mist": str(gross), "budget_mist": str(p.gas_budget_mist)}
        return True, "DRY_RUN_OK", {"gross_gas_mist": str(gross), "net_gas_mist": str(_EXACT.subtract(gross, rebate)),
                                    "budget_mist": str(p.gas_budget_mist)}

    def _balance(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        return self.rpc, rpc_payload("suix_getBalance", [self.sender, SUI_COIN_TYPE])

    def _judge_balance(self, rec: _Record, result: Any) -> Tuple[bool, Dict[str, Any]]:
        p: SuiPtb = rec.bundle
        total = _amount_from_reply(result.get("totalBalance") if isinstance(result, dict) else None, "totalBalance")
        need = _EXACT.add(self.gas_floor_mist, p.gas_budget_mist)
        return total >= need, {"balance_mist": str(total), "balance_sui": str(mist_to_sui(total)),
                               "floor_mist": str(self.gas_floor_mist), "required_mist": str(need),
                               "cost_covered": total >= p.gas_budget_mist}

    def _send(self, rec: _Record) -> Tuple[RelayEndpoint, Dict[str, Any]]:
        p: SuiPtb = rec.bundle
        return self.rpc, rpc_payload("sui_executeTransactionBlock", [p.tx_bytes_b64, list(p.signatures_b64),
                                                                     {"showEffects": True}, self.request_type])

    def _judge_send(self, rec: _Record, result: Any) -> Tuple[str, str, Dict[str, Any]]:
        if not isinstance(result, dict):
            return STATE_SEND_UNCONFIRMED, "MALFORMED_EXECUTE_REPLY", {}
        digest = result.get("digest")
        status = (result.get("effects") or {}).get("status") if isinstance(result.get("effects"), dict) else None
        if not isinstance(digest, str) or not isinstance(status, dict):
            return STATE_SEND_UNCONFIRMED, "EXECUTE_REPLY_WITHOUT_EFFECTS", {}
        if status.get("status") == "success":
            return STATE_SENT, "EXECUTED_SUCCESS", {"digest": _clean_text(digest, 64)}
        return STATE_SEND_FAILED, "EFFECTS_FAILURE", {"digest": _clean_text(digest, 64), "error": _clean_text(str(status.get("error")))}


# --------------------------------------------------------------------------------------------------------- multi-builder fanout
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_GLOBAL_HALT_PATH = os.path.join(_REPO_ROOT, "state", "paper", "GLOBAL_HALT")
MAX_FANOUT_BUILDERS = 8
FANOUT_SIMULATION_MODES = ("primary", "all")
_BUILDER_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_NS_PER_MS = Decimal(10 ** 6)

# Public builder endpoints (each builder's docs; re-check before arming). Host allowlisting stays explicit: only these hosts plus
# the owner's `extra_allowed_hosts` are accepted by the factory.
ETHEREUM_BUILDER_RELAYS: Dict[str, str] = {
    "flashbots": "https://relay.flashbots.net",
    "titan": "https://rpc.titanbuilder.xyz",
    "beaverbuild": "https://rpc.beaverbuild.org",
    "buildernet": "https://rpc.buildernet.org",
}
ETHEREUM_BUILDER_HOSTS = frozenset(urllib.parse.urlsplit(u).hostname for u in ETHEREUM_BUILDER_RELAYS.values())
BUILDER_CANCEL_STYLES: Dict[str, str] = {"buildernet": "empty_replacement"}   # BuilderNet: empty replacement (VENUE NOTES)
JITO_REGION_URLS: Dict[str, str] = {
    "frankfurt": "https://frankfurt.mainnet.block-engine.jito.wtf/api/v1/bundles",
    "amsterdam": "https://amsterdam.mainnet.block-engine.jito.wtf/api/v1/bundles",
    "ny": "https://ny.mainnet.block-engine.jito.wtf/api/v1/bundles",
    "tokyo": "https://tokyo.mainnet.block-engine.jito.wtf/api/v1/bundles",   # refused unless allow_non_optimal_region=True
}
DEFAULT_JITO_REGIONS = ("frankfurt", "amsterdam", "ny")

FANOUT_DISPATCHED = "DISPATCHED"
_FANOUT_TERMINAL = frozenset({FANOUT_DISPATCHED, STATE_SENT, STATE_SEND_FAILED, STATE_SEND_UNCONFIRMED})


def global_halt_present(path: str) -> bool:
    """True when the GLOBAL_HALT file exists; any stat error other than "not found" also counts as present (fail closed)."""
    try:
        os.stat(path)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _elapsed_ms(t0_ns: int) -> Decimal:
    return _EXACT.divide(Decimal(time.perf_counter_ns() - t0_ns), _NS_PER_MS)


def _send_host(t: "_RelayTransportBase") -> str:
    if isinstance(t, EvmPrivateRelayTransport):
        return t.relay.host
    if isinstance(t, SolanaJitoBundleTransport):
        return t.block_engine.host
    if isinstance(t, SuiPtbTransport):
        return t.rpc.host
    raise TransportBlocked("FANOUT_TRANSPORT_UNSUPPORTED", type(t).__name__)


@dataclass(frozen=True)
class BuilderOutcome:
    builder: str
    host: str
    status: str                        # the builder transport's TransportResult.status, or ERROR / SKIPPED
    code: str
    latency_ms: Optional[Decimal]      # from the fanout dispatch to this builder's answer; None when it was not called
    network_called: bool
    completion_rank: Optional[int]     # 1 = first builder to answer
    detail: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {"builder": self.builder, "host": self.host, "status": self.status, "code": self.code,
                "latency_ms": None if self.latency_ms is None else str(self.latency_ms), "network_called": self.network_called,
                "completion_rank": self.completion_rank, "detail": dict(self.detail)}


@dataclass(frozen=True)
class FanoutResult:
    status: str                        # SENT | SEND_UNCONFIRMED | SEND_FAILED | SIMULATED_OK | SIMULATION_FAILED | DRY_RUN
    code: str                          # | BLOCKED | CANCELLED | HALTED
    bundle_id: Optional[str]
    builders: Tuple[BuilderOutcome, ...]
    first_accepted_builder: Optional[str] = None
    first_accepted_latency_ms: Optional[Decimal] = None
    accepted_builders: Tuple[str, ...] = ()
    failed_builders: Tuple[str, ...] = ()
    unconfirmed_builders: Tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status in (STATE_SIMULATED_OK, STATE_SENT, "CANCELLED", "HALTED")

    @property
    def partial_failure(self) -> bool:
        return bool(self.accepted_builders) and bool(self.failed_builders or self.unconfirmed_builders)

    @property
    def network_called(self) -> bool:
        return any(b.network_called for b in self.builders)

    def outcome(self, builder: str) -> Optional[BuilderOutcome]:
        return next((b for b in self.builders if b.builder == builder), None)

    def to_dict(self) -> Dict[str, Any]:
        return {"status": self.status, "code": self.code, "bundle_id": self.bundle_id,
                "first_accepted_builder": self.first_accepted_builder,
                "first_accepted_latency_ms": None if self.first_accepted_latency_ms is None else str(self.first_accepted_latency_ms),
                "accepted_builders": list(self.accepted_builders), "failed_builders": list(self.failed_builders),
                "unconfirmed_builders": list(self.unconfirmed_builders), "partial_failure": self.partial_failure,
                "network_called": self.network_called, "builders": [b.to_dict() for b in self.builders]}


def _publishes_fanout(fn: Callable[..., "FanoutResult"]) -> Callable[..., "FanoutResult"]:
    """Wave 61 B8: after a fanout call has returned, keep its result as the fanout's last record and touch the status board (no I/O
    here; faults counted, never raised). The board holds _status_section weakly, so the section goes when this fanout does."""
    def wrapper(self: "MultiBuilderRelayFanout", *args: Any, **kwargs: Any) -> "FanoutResult":
        out = fn(self, *args, **kwargs)
        board = getattr(self, "_status_board", None)
        if board is not None:
            try:
                self._status_record = _status_feeds.fanout_record(self.status_family, fn.__name__, out)
                board.touch()
            except Exception:
                _status_feeds.PUBLISHER.count("errors")
        return out
    wrapper.__name__, wrapper.__qualname__, wrapper.__doc__ = fn.__name__, fn.__qualname__, fn.__doc__
    wrapper.__wrapped__ = fn                                  # type: ignore[attr-defined]
    return wrapper


class MultiBuilderRelayFanout:
    """Races one simulated, signed bundle across several allowlisted private relays of one venue family (F1-F6 above)."""

    def __init__(self, builders: Any, *, simulation_mode: str = "primary", max_workers: Optional[int] = None,
                 global_halt_path: Optional[str] = None, fanout_timeout_s: Optional[Any] = None, status_path: Any = None) -> None:
        pairs = list(builders.items()) if isinstance(builders, Mapping) else list(builders) if isinstance(builders, (list, tuple)) else None
        if not pairs or not 1 <= len(pairs) <= MAX_FANOUT_BUILDERS:
            raise TransportBlocked("FANOUT_BUILDERS_INVALID", f"1..{MAX_FANOUT_BUILDERS} (name, transport) pairs")
        names: List[str] = []
        transports: List[_RelayTransportBase] = []
        for pair in pairs:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise TransportBlocked("FANOUT_BUILDERS_INVALID", "each builder is a (name, transport) pair")
            name, t = pair
            if not isinstance(name, str) or not _BUILDER_NAME_RE.fullmatch(name) or name in names:
                raise TransportBlocked("FANOUT_BUILDER_NAME_INVALID", _clean_text(name, 40))
            if not isinstance(t, _RelayTransportBase) or any(t is u for u in transports):
                raise TransportBlocked("FANOUT_TRANSPORT_INVALID", f"{name}: a distinct relay transport instance is required")
            names.append(name)
            transports.append(t)
        family = type(transports[0])
        if family not in (EvmPrivateRelayTransport, SolanaJitoBundleTransport, SuiPtbTransport):
            raise TransportBlocked("FANOUT_TRANSPORT_UNSUPPORTED", family.__name__)
        if any(type(t) is not family for t in transports):
            raise TransportBlocked("FANOUT_MIXED_VENUES", "every builder must be the same transport family")
        if family is EvmPrivateRelayTransport:
            if len({t.chain_id for t in transports}) != 1:
                raise TransportBlocked("FANOUT_MIXED_CHAINS", "every EVM builder must target the same chain")
            if len({t.sender_address.lower() for t in transports}) != 1:
                raise TransportBlocked("FANOUT_MIXED_SENDERS", "every EVM builder must share one sender_address")
            if len({(t.reduction_allowlist, tuple(sorted(t.reduction_targets.items()))) for t in transports}) != 1:
                raise TransportBlocked("FANOUT_MIXED_REDUCTION_RULES", "every builder must share one reduction_allowlist / targets (I9)")
            if len({t.health_reader for t in transports}) != 1:
                raise TransportBlocked("FANOUT_MIXED_HEALTH_READERS", "every builder must share one health_reader (N-006)")
        elif family is SolanaJitoBundleTransport:
            if len({t.fee_payer for t in transports}) != 1:
                raise TransportBlocked("FANOUT_MIXED_SENDERS", "every Jito builder must share one fee_payer")
        elif family is SuiPtbTransport:
            if len({t.sender.lower() for t in transports}) != 1:
                raise TransportBlocked("FANOUT_MIXED_SENDERS", "every Sui builder must share one sender")
        if len({getattr(t, "foreign_signer_allowlist", frozenset()) for t in transports}) != 1:
            raise TransportBlocked("FANOUT_MIXED_SENDERS", "every builder must share one foreign_signer_allowlist (I11)")
        hosts = [_send_host(t) for t in transports]
        if len(set(hosts)) != len(hosts):
            raise TransportBlocked("FANOUT_DUPLICATE_HOST", "two builders post to the same relay host")
        if simulation_mode not in FANOUT_SIMULATION_MODES:
            raise TransportBlocked("FANOUT_SIMULATION_MODE_INVALID", _clean_text(simulation_mode, 20))
        workers = len(transports) if max_workers is None else max_workers
        if isinstance(workers, bool) or not isinstance(workers, int) or not 1 <= workers <= MAX_FANOUT_BUILDERS:
            raise TransportBlocked("FANOUT_MAX_WORKERS_INVALID", f"integer 1..{MAX_FANOUT_BUILDERS}")
        if global_halt_path is not None and (not isinstance(global_halt_path, str) or not global_halt_path):
            raise TransportBlocked("GLOBAL_HALT_PATH_INVALID")
        # A send leg can make two sequential HTTP calls (balance gate, then send), each bounded by the leg's own timeout.
        max_leg_s = max(int(getattr(t, "_timeout_s", DEFAULT_TIMEOUT_S)) for t in transports)
        ft = Decimal(max(2 * max_leg_s + 5, 15)) if fanout_timeout_s is None else fanout_timeout_s
        if isinstance(ft, bool) or not isinstance(ft, (int, Decimal)):
            raise TransportBlocked("FANOUT_TIMEOUT_INVALID", "fanout_timeout_s must be an int or Decimal of seconds")
        ft = Decimal(ft)
        if not ft.is_finite() or not FANOUT_TIMEOUT_MIN_S <= ft <= FANOUT_TIMEOUT_MAX_S:
            raise TransportBlocked("FANOUT_TIMEOUT_INVALID", f"fanout_timeout_s must be in [{FANOUT_TIMEOUT_MIN_S}, {FANOUT_TIMEOUT_MAX_S}]")
        self._names: Tuple[str, ...] = tuple(names)
        self._transports: Dict[str, _RelayTransportBase] = dict(zip(names, transports))
        self._hosts: Dict[str, str] = dict(zip(names, hosts))
        self.family = family.__name__
        self.simulation_mode = simulation_mode
        self.max_workers = workers
        self.fanout_timeout_s: Decimal = ft
        self.global_halt_path = global_halt_path or DEFAULT_GLOBAL_HALT_PATH
        self._halted = threading.Event()
        self._halt_reason: Optional[str] = None
        self._lock = threading.Lock()
        self._states: "OrderedDict[str, str]" = OrderedDict()
        self._sim_passed: Dict[str, Tuple[str, ...]] = {}   # builders that passed / adopted the LATEST simulate per bundle (F2)
        # Wave 61 B8 (opt-in): the last result per bundle family on the status board; written by the publisher's thread, never here.
        chain = getattr(transports[0], "chain", None)
        self.status_family = f"{self.family}:{chain}" if isinstance(chain, str) and chain else self.family
        self.publish_status_to(status_path)

    def publish_status_to(self, status_path: Any) -> None:
        """Opt in (or out, with None) to /api/live/relay_fanout: e.g. ROOT / live_status_feeds.RELAY_FANOUT_STATUS. One process per
        status file (live_status_feeds.StatusPublisher)."""
        old = getattr(self, "_status_board", None)
        self._status_record = getattr(self, "_status_record", None)
        self._status_board = _status_feeds.board_for(status_path, _status_feeds.RELAY_FANOUT_SCHEMA)
        if old is not None and old is not self._status_board:
            old.set(self.status_family, None)
        if self._status_board is not None:
            self._status_board.set(self.status_family, self._status_section)

    def _status_section(self) -> Optional[Dict[str, Any]]:
        return self._status_record

    # ---- factories
    @classmethod
    def for_ethereum_builders(cls, *, balance_rpc_url: str, balance_rpc_allowed_hosts: Sequence[str], sender_address: str,
                              min_gas_balance_wei: Any, builders: Optional[Mapping[str, str]] = None,
                              extra_allowed_hosts: Optional[Sequence[str]] = None,
                              auth_signer: Optional[Callable[[bytes], str]] = None, env: Optional[Mapping[str, str]] = None,
                              allow_network: bool = False, poster: Optional[Poster] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                              test_allow_private_hosts: bool = False, simulation_mode: str = "primary",
                              max_workers: Optional[int] = None, global_halt_path: Optional[str] = None,
                              fanout_timeout_s: Optional[Any] = None,
                              foreign_signer_allowlist: Optional[Sequence[str]] = None,
                              reduction_allowlist: Optional[Sequence[Tuple[str, str]]] = None,
                              reduction_targets: Optional[Mapping[str, Sequence[str]]] = None,
                              health_reader_url: Optional[str] = None,
                              health_reader_allowed_hosts: Optional[Sequence[str]] = None) -> "MultiBuilderRelayFanout":
        """Flashbots + Titan + beaverbuild + BuilderNet (or a subset / owner-allowlisted custom HTTPS relays) on Ethereum mainnet."""
        chosen = dict(ETHEREUM_BUILDER_RELAYS if builders is None else builders)
        allowed = ETHEREUM_BUILDER_HOSTS | _hosts(extra_allowed_hosts, "extra_allowed_hosts")
        legs = []
        for name, url in chosen.items():
            host = (urllib.parse.urlsplit(url).hostname or "") if isinstance(url, str) else ""
            if host not in allowed:
                raise TransportBlocked("RELAY_HOST_NOT_ALLOWLISTED", f"{_clean_text(name, 32)}: {_clean_text(host, 80)}")
            legs.append((name, EvmPrivateRelayTransport(
                chain="ethereum", relay_url=url, relay_allowed_hosts=[host], balance_rpc_url=balance_rpc_url,
                balance_rpc_allowed_hosts=balance_rpc_allowed_hosts, sender_address=sender_address,
                min_gas_balance_wei=min_gas_balance_wei, auth_signer=auth_signer,
                cancel_style=BUILDER_CANCEL_STYLES.get(name, "eth_cancelBundle"), env=env, allow_network=allow_network,
                poster=poster, timeout_s=timeout_s, test_allow_private_hosts=test_allow_private_hosts,
                foreign_signer_allowlist=foreign_signer_allowlist, reduction_allowlist=reduction_allowlist,
                reduction_targets=reduction_targets, health_reader_url=health_reader_url,
                health_reader_allowed_hosts=health_reader_allowed_hosts)))
        return cls(legs, simulation_mode=simulation_mode, max_workers=max_workers, global_halt_path=global_halt_path,
                   fanout_timeout_s=fanout_timeout_s)

    @classmethod
    def for_jito_regions(cls, *, simulation_rpc_url: str, simulation_allowed_hosts: Sequence[str], fee_payer: str,
                         max_tip_lamports: Any, min_balance_lamports: Any, regions: Sequence[str] = DEFAULT_JITO_REGIONS,
                         allow_non_optimal_region: bool = False, env: Optional[Mapping[str, str]] = None,
                         allow_network: bool = False, poster: Optional[Poster] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                         test_allow_private_hosts: bool = False, simulation_mode: str = "primary",
                         max_workers: Optional[int] = None, global_halt_path: Optional[str] = None,
                         fanout_timeout_s: Optional[Any] = None,
                         foreign_signer_allowlist: Optional[Sequence[str]] = None) -> "MultiBuilderRelayFanout":
        """Jito block engines in several regions (Frankfurt + Amsterdam + NY by default). Tokyo keeps the transport's refusal unless
        allow_non_optimal_region=True, and then carries its warning."""
        if isinstance(regions, str) or not isinstance(regions, (list, tuple)):
            raise TransportBlocked("JITO_REGIONS_INVALID", "a sequence of region names")
        legs = []
        for region in regions:
            if region not in JITO_REGION_URLS:
                raise TransportBlocked("JITO_REGION_UNKNOWN", _clean_text(region, 32))
            legs.append((region, SolanaJitoBundleTransport(
                block_engine_url=JITO_REGION_URLS[region], simulation_rpc_url=simulation_rpc_url,
                simulation_allowed_hosts=simulation_allowed_hosts, fee_payer=fee_payer, max_tip_lamports=max_tip_lamports,
                min_balance_lamports=min_balance_lamports, allow_non_optimal_region=allow_non_optimal_region, env=env,
                allow_network=allow_network, poster=poster, timeout_s=timeout_s, test_allow_private_hosts=test_allow_private_hosts,
                foreign_signer_allowlist=foreign_signer_allowlist)))
        return cls(legs, simulation_mode=simulation_mode, max_workers=max_workers, global_halt_path=global_halt_path,
                   fanout_timeout_s=fanout_timeout_s)

    @classmethod
    def for_sui(cls, *, endpoints: Mapping[str, str], allowed_hosts: Sequence[str], sender: str, max_gas_budget_mist: Any,
                gas_floor_mist: Any, request_type: str = "WaitForLocalExecution", env: Optional[Mapping[str, str]] = None,
                allow_network: bool = False, poster: Optional[Poster] = None, timeout_s: int = DEFAULT_TIMEOUT_S,
                test_allow_private_hosts: bool = False, simulation_mode: str = "primary", max_workers: Optional[int] = None,
                global_halt_path: Optional[str] = None, fanout_timeout_s: Optional[Any] = None) -> "MultiBuilderRelayFanout":
        """Sui endpoints, e.g. {"shio": <Shio-facing JSON-RPC>, "mainnet_rpc": <direct full node>}; every host owner-allowlisted."""
        if not isinstance(endpoints, Mapping):
            raise TransportBlocked("SUI_ENDPOINTS_INVALID", "a name -> url mapping")
        legs = [(name, SuiPtbTransport(rpc_url=url, allowed_hosts=allowed_hosts, sender=sender,
                                       max_gas_budget_mist=max_gas_budget_mist, gas_floor_mist=gas_floor_mist,
                                       request_type=request_type, env=env, allow_network=allow_network, poster=poster,
                                       timeout_s=timeout_s, test_allow_private_hosts=test_allow_private_hosts))
                for name, url in endpoints.items()]
        return cls(legs, simulation_mode=simulation_mode, max_workers=max_workers, global_halt_path=global_halt_path,
                   fanout_timeout_s=fanout_timeout_s)

    # ---- introspection
    @property
    def builder_names(self) -> Tuple[str, ...]:
        return self._names

    @property
    def primary(self) -> str:
        return self._names[0]

    def transport(self, name: str) -> _RelayTransportBase:
        return self._transports[name]

    @property
    def halted(self) -> bool:
        return self._halted.is_set()

    def fanout_state(self, bundle_id: str) -> Optional[str]:
        with self._lock:
            return self._states.get(bundle_id)

    def posture(self) -> Dict[str, Any]:
        return {"family": self.family, "builders": list(self._names), "primary": self.primary,
                "simulation_mode": self.simulation_mode, "max_workers": self.max_workers, "halted": self.halted,
                "halt_reason": self._halt_reason, "global_halt_present": global_halt_present(self.global_halt_path),
                "builder_postures": {n: self._transports[n].posture() for n in self._names},
                "live_order_capable": LIVE_ORDER_CAPABLE}

    def claim_reduction_minter(self) -> ReductionProofMinter:
        """One minter holding every leg's proof key (Jito / Sui), handed out once per leg (I9). Claims all legs or none."""
        legs = [self._transports[n] for n in self._names]
        if any(t.REDUCTION_PROOF_FROM_BYTES for t in legs):
            raise TransportBlocked("REDUCTION_PROOF_FROM_BYTES", "EVM reductions are proven from the signed bytes")
        with _MINTER_CLAIM_LOCK:                            # atomic across legs: all or none
            if any(t._reduction_minter_claimed for t in legs):
                raise TransportBlocked("REDUCTION_MINTER_ALREADY_CLAIMED")
            for t in legs:
                t._reduction_minter_claimed = True
        return ReductionProofMinter({t._reduction_key_id: t._reduction_secret for t in legs})

    def reduction_problem(self, calls: Sequence[Tuple[str, int, str]]) -> Optional[str]:
        """EVM boot self-check (I9) on every leg: None when the calls would be a proven reduction on all of them."""
        for n in self._names:
            t = self._transports[n]
            why = t.reduction_problem(calls) if callable(getattr(t, "reduction_problem", None)) else "NO_BYTE_PROOF"
            if why is not None:
                return f"{n}:{why}"
        return None

    def can_prove_reduction(self, calls: Sequence[Tuple[str, int, str]]) -> bool:
        return self.reduction_problem(calls) is None

    def _proven(self, bundle_id: Any, risk_reducing: Any, reduction_proof: Any) -> bool:
        if risk_reducing is not True and risk_reducing is not False:
            raise TransportBlocked("RISK_REDUCING_NOT_BOOL")
        return risk_reducing and isinstance(bundle_id, str) and all(
            self._transports[n].proves_reduction(bundle_id, reduction_proof) for n in self._names)

    # ---- gates
    def _opening_block(self) -> Optional[Tuple[str, Dict[str, Any]]]:
        if self._halted.is_set():
            return "HALTED", {"reason": self._halt_reason}
        if global_halt_present(self.global_halt_path):
            return "GLOBAL_HALT", {"path": os.path.basename(self.global_halt_path)}
        halted = [n for n in self._names if self._transports[n].halted]
        if halted:
            return "TRANSPORT_HALTED", {"halted_builders": halted}
        return None

    def _blocked(self, code: str, bundle_id: Optional[str], detail: Optional[Dict[str, Any]] = None,
                 status: str = "BLOCKED") -> FanoutResult:
        outs = tuple(BuilderOutcome(n, self._hosts[n], "SKIPPED", code, None, False, None, dict(detail or {})) for n in self._names)
        return FanoutResult(status, code, bundle_id, outs)

    def _race(self, call: Callable[[str], Any], names: Sequence[str], *,
              timeout_status: str = "ERROR", timeout_code: str = "FANOUT_TIMEOUT") -> Tuple[Dict[str, BuilderOutcome], List[str]]:
        """Runs call(name) for every name on a bounded pool with a hard deadline; never hangs on a stalled leg."""
        outcomes: Dict[str, BuilderOutcome] = {}
        order: List[str] = []
        if not names:
            return outcomes, order
        t0 = time.perf_counter_ns()

        def run(name: str) -> Tuple[str, Any, Decimal]:
            try:
                res: Any = call(name)
            except TransportBlocked as exc:
                res = exc
            except Exception as exc:                        # a leg fault never takes down the other legs
                res = exc
            return name, res, _elapsed_ms(t0)

        pool = ThreadPoolExecutor(max_workers=min(self.max_workers, len(names)), thread_name_prefix="apex-fanout")
        fut_to_name = {pool.submit(run, n): n for n in names}
        timed_out = False
        try:
            for fut in as_completed(fut_to_name, timeout=float(self.fanout_timeout_s)):
                name, res, latency = fut.result()
                order.append(name)
                if isinstance(res, TransportResult):
                    out = BuilderOutcome(name, self._hosts[name], res.status, res.code, latency, res.network_called, len(order),
                                         dict(res.detail))
                elif isinstance(res, TransportBlocked):
                    out = BuilderOutcome(name, self._hosts[name], "ERROR", res.code, latency, False, len(order),
                                         {"detail": _clean_text(res.detail)})
                else:
                    out = BuilderOutcome(name, self._hosts[name], "ERROR", "LEG_EXCEPTION", latency, False, len(order),
                                         {"error": type(res).__name__})
                outcomes[name] = out
        except TimeoutError:
            timed_out = True
            elapsed = _elapsed_ms(t0)
            for fut, name in fut_to_name.items():
                if name not in outcomes:
                    fut.cancel()
                    outcomes[name] = BuilderOutcome(
                        name, self._hosts[name], timeout_status, timeout_code, elapsed,
                        timeout_status == STATE_SEND_UNCONFIRMED, None, {"timeout_s": str(self.fanout_timeout_s)},
                    )
        finally:
            pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
        return outcomes, order

    # ---- lifecycle
    def build_bundle(self, *args: Any, **kwargs: Any) -> Any:
        """Builds the bundle on every builder (EVM / Jito build_bundle, Sui build_transaction) and requires one bundle_id (F1)."""
        built = []
        for n in self._names:
            t = self._transports[n]
            built.append(t.build_transaction(*args, **kwargs) if isinstance(t, SuiPtbTransport) else t.build_bundle(*args, **kwargs))
        ids = {b.bundle_id for b in built}
        if len(ids) != 1:
            raise TransportBlocked("FANOUT_BUNDLE_ID_MISMATCH", "builders derived different ids for the same bundle")
        bid = built[0].bundle_id
        with self._lock:
            self._states.setdefault(bid, "BUILT")
            while len(self._states) > MAX_TRACKED_BUNDLES:
                victim = next((k for k, s in self._states.items() if s not in _FANOUT_TERMINAL and s != STATE_CANCELLED), None)
                if victim is None or victim == bid:
                    break
                del self._states[victim]
                self._sim_passed.pop(victim, None)
        return built[0]

    @_publishes_fanout
    def simulate(self, bundle_id: str, *, risk_reducing: bool = False, reduction_proof: Any = None) -> FanoutResult:
        risk_reducing = self._proven(bundle_id, risk_reducing, reduction_proof)    # I9: the waiver needs proof on every leg
        state = self.fanout_state(bundle_id) if isinstance(bundle_id, str) else None
        if state is None:
            return self._blocked("UNKNOWN_BUNDLE", None)
        if state in (STATE_CANCELLED, STATE_SIMULATION_FAILED) or state in _FANOUT_TERMINAL:
            return self._blocked(f"STATE_{state}", bundle_id)
        if not risk_reducing:
            block = self._opening_block()
            if block:
                return self._blocked(block[0], bundle_id, block[1])
        names = (self.primary,) if self.simulation_mode == "primary" else self._names
        outcomes, _order = self._race(lambda n: self._transports[n].simulate(bundle_id, risk_reducing=risk_reducing,
                                                                           reduction_proof=reduction_proof), names)
        passed = [n for n in names if outcomes[n].status == STATE_SIMULATED_OK]
        if self.simulation_mode == "primary" and passed:
            source = self.primary
            sim_detail = outcomes[source].detail
            for n in self._names[1:]:
                try:
                    adopted = self._transports[n]._adopt_peer_simulation(bundle_id, sim_detail, source)
                except TransportBlocked as exc:
                    adopted, code = False, exc.code
                else:
                    code = "SIMULATION_ADOPTED" if adopted else f"STATE_{self._transports[n].bundle_state(bundle_id)}"
                outcomes[n] = BuilderOutcome(n, self._hosts[n], STATE_SIMULATED_OK if adopted else "BLOCKED", code, None, False, None,
                                             {"adopted_from": source} if adopted else {})
        elif self.simulation_mode == "primary":
            for n in self._names[1:]:
                outcomes[n] = BuilderOutcome(n, self._hosts[n], "SKIPPED", "PRIMARY_SIMULATION_NOT_OK", None, False, None, {})
        definite = [n for n in names if outcomes[n].status == STATE_SIMULATION_FAILED]
        if definite or not passed:                          # F2: the latest attempt did not pass everywhere it had to
            for n in self._names:
                if n in names and outcomes[n].status == STATE_SIMULATION_FAILED:
                    continue
                st = self._transports[n]._revoke_peer_simulation(bundle_id, definite=bool(definite))
                if n not in names and st is not None:       # a primary-mode peer: report what this attempt did to it
                    outcomes[n] = BuilderOutcome(n, self._hosts[n], "SKIPPED", "PRIMARY_SIMULATION_NOT_OK", None, False, None,
                                                 {"state": st})
            with self._lock:
                self._sim_passed.pop(bundle_id, None)
                if self._states.get(bundle_id) in ("BUILT", STATE_SIMULATED_OK):
                    self._states[bundle_id] = STATE_SIMULATION_FAILED if definite else "BUILT"
            passed = []
        ordered = tuple(outcomes[n] for n in self._names)
        if passed:
            with self._lock:
                if self._states.get(bundle_id) in ("BUILT", STATE_SIMULATED_OK):
                    self._states[bundle_id] = STATE_SIMULATED_OK
                    self._sim_passed[bundle_id] = tuple(n for n in self._names if outcomes[n].status == STATE_SIMULATED_OK)
            return FanoutResult(STATE_SIMULATED_OK, "SIMULATION_OK", bundle_id, ordered,
                                accepted_builders=tuple(n for n in self._names if outcomes[n].status == STATE_SIMULATED_OK),
                                failed_builders=tuple(n for n in self._names if outcomes[n].status != STATE_SIMULATED_OK))
        first = outcomes[names[0]]
        statuses = [outcomes[n].status for n in names]
        if STATE_SIMULATION_FAILED in statuses:             # a definite verdict on these bytes from any builder wins
            status = STATE_SIMULATION_FAILED
            first = next(outcomes[n] for n in names if outcomes[n].status == STATE_SIMULATION_FAILED)
        elif SIMULATION_UNAVAILABLE in statuses:            # no verdict anywhere: every record stays BUILT, retryable (I12)
            status = SIMULATION_UNAVAILABLE
            first = next(outcomes[n] for n in names if outcomes[n].status == SIMULATION_UNAVAILABLE)
        else:
            status = first.status if first.status == "DRY_RUN" else "BLOCKED"
        return FanoutResult(status, first.code, bundle_id, ordered, failed_builders=tuple(names))

    @_publishes_fanout
    def send(self, bundle_id: str, *, risk_reducing: bool = False, reduction_proof: Any = None) -> FanoutResult:
        risk_reducing = self._proven(bundle_id, risk_reducing, reduction_proof)    # I9: the waiver needs proof on every leg
        if risk_reducing:                                   # N-006: and the health proof on every leg that passed simulation
            simmed = [n for n in self._names if self._transports[n].bundle_state(bundle_id) == STATE_SIMULATED_OK]
            risk_reducing = all(self._transports[n].reduction_health_problem(bundle_id) is None for n in simmed)
        state = self.fanout_state(bundle_id) if isinstance(bundle_id, str) else None
        if state is None:
            return self._blocked("UNKNOWN_BUNDLE", None)
        if state == STATE_CANCELLED:
            return self._blocked("CANCELLED", bundle_id)
        if state in _FANOUT_TERMINAL:
            return self._blocked("DUPLICATE_FANOUT_REFUSED", bundle_id, {"state": state})
        if state == STATE_SIMULATION_FAILED:
            return self._blocked(f"STATE_{state}", bundle_id)
        if not risk_reducing:
            block = self._opening_block()
            if block:
                return self._blocked(block[0], bundle_id, block[1])
        with self._lock:                                    # F2: only builders that passed / adopted the LATEST simulate
            latest = self._sim_passed.get(bundle_id, ()) if self._states.get(bundle_id) == STATE_SIMULATED_OK else ()
        eligible = [n for n in latest if self._transports[n].bundle_state(bundle_id) == STATE_SIMULATED_OK]
        if not eligible:
            return self._blocked("SIMULATION_REQUIRED", bundle_id)
        with self._lock:                                    # claim: one dispatch per bundle_id (F4)
            previous = self._states.get(bundle_id)
            if previous is None:
                return self._blocked("UNKNOWN_BUNDLE", None)
            if previous == STATE_CANCELLED:
                return self._blocked("CANCELLED", bundle_id)
            if previous in _FANOUT_TERMINAL:
                return self._blocked("DUPLICATE_FANOUT_REFUSED", bundle_id, {"state": previous})
            if previous != STATE_SIMULATED_OK:              # a simulate that did not pass won the race since the gate
                return self._blocked("SIMULATION_REQUIRED", bundle_id, {"state": previous})
            self._states[bundle_id] = FANOUT_DISPATCHED
        if not risk_reducing:
            block = self._opening_block()                   # a halt between the gate and the claim wins
            if block:
                with self._lock:
                    if self._states.get(bundle_id) == FANOUT_DISPATCHED:
                        self._states[bundle_id] = previous
                return self._blocked(block[0], bundle_id, block[1])
        outcomes, order = self._race(
            lambda n: self._transports[n].send(bundle_id, risk_reducing=risk_reducing, reduction_proof=reduction_proof),
            eligible,
            timeout_status=STATE_SEND_UNCONFIRMED,
            timeout_code="FANOUT_SEND_TIMEOUT",
        )
        for n in self._names:
            if n not in outcomes:
                outcomes[n] = BuilderOutcome(n, self._hosts[n], "SKIPPED", "SIMULATION_REQUIRED", None, False, None,
                                             {"state": self._transports[n].bundle_state(bundle_id)})
        accepted = tuple(n for n in order if outcomes[n].status == STATE_SENT)
        unconfirmed = tuple(n for n in self._names if outcomes[n].status == STATE_SEND_UNCONFIRMED)
        failed = tuple(n for n in self._names if n not in accepted and n not in unconfirmed)
        reached = [
            n for n in eligible
            if self._transports[n].bundle_state(bundle_id) in _NEVER_RESEND
            or outcomes[n].status in _NEVER_RESEND
            or bool(outcomes[n].detail.get("remote_submitted"))
        ]
        if accepted:
            status, code = STATE_SENT, "FANOUT_ACCEPTED" if not (unconfirmed or failed) else "FANOUT_ACCEPTED_PARTIAL"
        elif unconfirmed:
            status, code = STATE_SEND_UNCONFIRMED, "FANOUT_UNCONFIRMED"
        elif reached:
            status, code = STATE_SEND_FAILED, "FANOUT_ALL_FAILED"
        else:                                               # nobody entered SENDING: nothing left the process; release the claim
            first = outcomes[eligible[0]]
            status, code = "BLOCKED", first.code
        with self._lock:
            if self._states.get(bundle_id) == FANOUT_DISPATCHED:
                self._states[bundle_id] = status if status != "BLOCKED" else (previous or STATE_SIMULATED_OK)
        first_name = accepted[0] if accepted else None
        return FanoutResult(status, code, bundle_id, tuple(outcomes[n] for n in self._names), first_name,
                            outcomes[first_name].latency_ms if first_name else None, accepted, failed, unconfirmed)

    @_publishes_fanout
    def cancel(self, bundle_id: str, reason: str = "operator") -> FanoutResult:
        """Cancels on EVERY builder (F5): synchronously latches local STATE_CANCELLED first, then fans out remote cancels."""
        try:
            why = _clean_text(reason)
            if isinstance(bundle_id, str):
                with self._lock:
                    if bundle_id in self._states:           # unknown ids are still fanned out, but never tracked here
                        self._states[bundle_id] = STATE_CANCELLED
                for n in self._names:                       # latch EVERY builder locally before any remote cancel HTTP call
                    self._transports[n]._latch_local_cancel(bundle_id)
            outcomes, _order = self._race(
                lambda n: self._transports[n].cancel(bundle_id, why),
                self._names,
                timeout_status="CANCELLED",
                timeout_code="CANCELLED_LOCAL_REMOTE_PENDING",
            )
            ordered = tuple(outcomes[n] for n in self._names)
            pending = tuple(o.builder for o in ordered if o.code == "CANCELLED_LOCAL_REMOTE_PENDING" or o.status != "CANCELLED")
            code = "CANCELLED_ALL_BUILDERS" if not pending else "CANCELLED_REMOTE_PENDING"
            return FanoutResult("CANCELLED", code, bundle_id if isinstance(bundle_id, str) else None, ordered,
                                accepted_builders=tuple(o.builder for o in ordered if o.builder not in pending),
                                unconfirmed_builders=pending)
        except Exception as exc:                            # pragma: no cover - each leg is already guarded; never raise
            return FanoutResult("CANCELLED", f"CANCEL_FANOUT_ERROR:{type(exc).__name__}", None, ())

    @_publishes_fanout
    def halt(self, reason: str = "operator") -> FanoutResult:
        """Latches the fanout and every builder transport (F5). No precondition, never waits for an in-flight request."""
        try:
            self._halt_reason = _clean_text(reason)
        except Exception:                                   # pragma: no cover
            self._halt_reason = "halt"
        self._halted.set()
        outs = []
        for n in self._names:
            try:
                r = self._transports[n].halt(self._halt_reason)
                outs.append(BuilderOutcome(n, self._hosts[n], r.status, r.code, None, False, None, {}))
            except Exception as exc:                        # pragma: no cover - transport halt never raises
                outs.append(BuilderOutcome(n, self._hosts[n], "ERROR", type(exc).__name__, None, False, None, {}))
        return FanoutResult("HALTED", "FANOUT_HALT_LATCHED", None, tuple(outs))


__all__ = [
    "LIVE_ORDER_CAPABLE", "TransportBlocked", "TransportResult", "SIMULATION_UNAVAILABLE", "MAX_SIMULATION_UNAVAILABLE",
    "RelayEndpoint", "strict_decimal", "validate_relay_url",
    "canonical_json", "parse_reply", "rpc_payload", "https_post_pinned", "wei_to_eth", "lamports_to_sol", "mist_to_sui",
    "EvmBundle", "EvmPrivateRelayTransport", "validate_evm_raw_tx", "EVM_CHAINS",
    "JitoBundle", "SolanaJitoBundleTransport", "validate_solana_signed_tx", "b58decode", "JITO_BLOCK_ENGINE_HOSTS",
    "JITO_NON_OPTIMAL_HOSTS", "JITO_MAX_TXS_PER_BUNDLE", "JITO_MIN_TIP_LAMPORTS",
    "SuiPtb", "SuiPtbTransport", "SUI_REQUEST_TYPES",
    "MultiBuilderRelayFanout", "FanoutResult", "BuilderOutcome", "global_halt_present", "DEFAULT_GLOBAL_HALT_PATH",
    "ETHEREUM_BUILDER_RELAYS", "JITO_REGION_URLS", "MAX_FANOUT_BUILDERS",
    "evm_tx_call", "ReductionProof", "ReductionProofMinter",
]
