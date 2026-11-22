"""Offline unit & property tests for apex.desk.treasury_router.

Verifies:
- Zero banned signing/key/network imports in apex/desk/treasury_router.py (AST check).
- Valid & invalid EVM (incl. EIP-55 test vectors & keccak-free mode), Solana, and Bitcoin
  (Bech32 P2WPKH/P2WSH, Bech32m Taproot, P2PKH, P2SH) addresses.
- Recursive `assert_no_secrets` rejection of private_key, secret, seed, mnemonic, api_secret,
  passphrase at top-level, nested dicts, lists, and dataclasses without leaking values.
- Unified multi-currency NAV, collateral haircuts (stablecoins/majors/alts/illiquid),
  idle deployable USDC, Hyperliquid unifiedAccount safety check, and concentration/margin alerts.
- Deterministic rebalance planner: lowest-cost rail choice (CCTP vs expensive L1 native bridge,
  Solana CCTP vs Wormhole, L2 CEX rail vs ERC-20), strict destination allowlist enforcement,
  single-transfer and daily USD caps, dust floor, exact cent-level equity conservation,
  mandatory human-approval dry-run tags, and strict JSON-safe outputs.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from apex.desk import treasury_router as tr


# Canonical public test vectors (zero private keys; standard public specifications / genesis)
EVM_VALID_EIP55_VECTORS = (
    "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed",
    "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359",
    "0xdbF03B407c01E7cD3CBea99509d93f8DDDC8C6FB",
    "0xD1220A0cf47c7B9Be7A2E6BA89F429762e7b9aDb",
    "0x52908400098527886E0F7030069857D2E4169EE7",
    "0x8617E340B3D01FA5F11F306F4090FD50E238070D",
    "0xde709f2102306220921060314715629080e2fb77",
    "0x27b1fdb04752bbc536007a920d24acb045561c26",
)

EVM_WALLET_A = EVM_VALID_EIP55_VECTORS[0]
EVM_WALLET_B = EVM_VALID_EIP55_VECTORS[1]
EVM_WALLET_C = EVM_VALID_EIP55_VECTORS[2]

SOL_VALID_USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOL_VALID_WSOL = "So11111111111111111111111111111111111111112"
SOL_VALID_SYS = "11111111111111111111111111111111"

BTC_VALID_P2PKH = "1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa"
BTC_VALID_P2SH = "3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy"
BTC_VALID_BECH32_V0_WPKH = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
BTC_VALID_BECH32_V0_WSH = "bc1qrp33g0q5c5txsp9arysrx4k6zdkfs4nce4xj0gdcccefvpysxf3qccfmv3"
BTC_VALID_BECH32M_TAPROOT = "bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj0"


# ---------------------------------------------------------------------------
# 1. Security Boundary & Import Purity
# ---------------------------------------------------------------------------

def test_module_imports_pure_stdlib_and_zero_signing_or_io_libs():
    src_path = Path(tr.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    banned = {
        "eth_account", "eth_keys", "solders", "solana", "bip_utils", "mnemonic",
        "web3", "ccxt", "requests", "urllib", "http", "socket", "os", "pathlib",
        "subprocess", "shutil", "cryptography", "ecdsa",
    }
    assert imported.isdisjoint(banned), f"Banned import detected: {imported & banned}"


def test_metadata_tables_complete_and_json_safe():
    expected_chains = {
        "ethereum", "arbitrum", "base", "optimism", "hyperevm",
        "polygon", "bsc", "solana", "bitcoin",
    }
    assert expected_chains.issubset(tr.SUPPORTED_CHAINS.keys())

    expected_venues = {
        "hyperliquid", "intafaced", "binance", "bybit", "okx", "deribit", "ccxt",
    }
    assert expected_venues.issubset(tr.SUPPORTED_VENUES.keys())
    assert len(tr.TRANSFER_RAILS) >= 50

    for rail in tr.TRANSFER_RAILS.values():
        assert rail["fee_usd"] >= 0.0
        assert rail["fee_bps"] >= 0.0
        assert rail["settlement_s"] > 0
        assert len(rail["supported_assets"]) >= 1
        assert rail["bridge_risk_tier"] in tr.BRIDGE_RISK_TIER_ANNUAL_RATE

    # Ensure tables are strictly JSON-safe
    json.dumps(tr.SUPPORTED_CHAINS, allow_nan=False)
    json.dumps(tr.SUPPORTED_VENUES, allow_nan=False)
    json.dumps(tr.TRANSFER_RAILS, allow_nan=False)


# ---------------------------------------------------------------------------
# 2. Address Format Validation (EVM, Solana, Bitcoin)
# ---------------------------------------------------------------------------

def test_keccak256_empty_vector_and_eip55_official_vectors():
    assert tr._keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    for vec in EVM_VALID_EIP55_VECTORS:
        assert tr.to_eip55_checksum(vec.lower()) == vec
        ok, norm = tr.validate_wallet_address("ethereum", vec)
        assert ok is True
        assert norm == vec


@pytest.mark.parametrize("chain", ["ethereum", "arbitrum", "base", "optimism", "hyperevm", "polygon", "bsc", "eth", "arb"])
def test_valid_evm_addresses_all_chains(chain: str):
    # All-lowercase and all-uppercase unchecksummed addresses are accepted & normalized
    ok_lo, norm_lo = tr.validate_wallet_address(chain, EVM_WALLET_A.lower())
    assert ok_lo is True
    assert norm_lo == EVM_WALLET_A

    ok_hi, norm_hi = tr.validate_wallet_address(chain, "0x" + EVM_WALLET_A[2:].upper())
    assert ok_hi is True
    assert norm_hi == EVM_WALLET_A

    # Keccak-free format-only mode normalizes to lowercase
    ok_nf, norm_nf = tr.validate_wallet_address(chain, "0xAbCdEf0123456789AbCdEf0123456789AbCdEf01", verify_eip55=False)
    assert ok_nf is True
    assert norm_nf == "0xabcdef0123456789abcdef0123456789abcdef01"


@pytest.mark.parametrize(
    "bad_addr, expected_substr",
    [
        ("", "empty"),
        ("5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "prefix"),
        ("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAe", "length_39"),
        ("0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed00", "length_42"),
        ("0x" + "ab" * 32, "possible_private_key"),  # 64 hex chars rejected explicitly
        ("0xGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG", "non_hex"),
        ("0x0000000000000000000000000000000000000000", "zero_burn"),
        ("0x5aaeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "invalid_eip55_checksum"),  # flipped 'A' -> 'a'
        (" " + EVM_WALLET_A, "whitespace"),
    ],
)
def test_invalid_evm_addresses_rejected(bad_addr: str, expected_substr: str):
    ok, err = tr.validate_wallet_address("arbitrum", bad_addr)
    assert ok is False
    assert expected_substr in err


@pytest.mark.parametrize("addr", [SOL_VALID_USDC_MINT, SOL_VALID_WSOL, SOL_VALID_SYS])
def test_valid_solana_addresses(addr: str):
    ok, norm = tr.validate_wallet_address("solana", addr)
    assert ok is True
    assert norm == addr


@pytest.mark.parametrize(
    "bad_addr, expected_substr",
    [
        ("shortaddr", "length"),
        ("1" * 45, "length"),
        ("0" + SOL_VALID_USDC_MINT[1:], "base58"),  # '0' forbidden in Base58
        ("O" + SOL_VALID_USDC_MINT[1:], "base58"),  # 'O' forbidden in Base58
        ("I" + SOL_VALID_USDC_MINT[1:], "base58"),  # 'I' forbidden in Base58
        ("l" + SOL_VALID_USDC_MINT[1:], "base58"),  # 'l' forbidden in Base58
        ("z" * 44, "decoded_bytes_33"),             # 44-char overflow > 32 bytes
        ("2" * 32, "decoded_bytes"),                # 32 chars without leading 1s < 32 bytes
        (EVM_WALLET_A, "base58"),                   # EVM address on Solana rejected
    ],
)
def test_invalid_solana_addresses_rejected(bad_addr: str, expected_substr: str):
    ok, err = tr.validate_wallet_address("solana", bad_addr)
    assert ok is False
    assert expected_substr in err


@pytest.mark.parametrize(
    "addr, expected_norm",
    [
        (BTC_VALID_P2PKH, BTC_VALID_P2PKH),
        (BTC_VALID_P2SH, BTC_VALID_P2SH),
        (BTC_VALID_BECH32_V0_WPKH, BTC_VALID_BECH32_V0_WPKH),
        (BTC_VALID_BECH32_V0_WPKH.upper(), BTC_VALID_BECH32_V0_WPKH),
        (BTC_VALID_BECH32_V0_WSH, BTC_VALID_BECH32_V0_WSH),
        (BTC_VALID_BECH32M_TAPROOT, BTC_VALID_BECH32M_TAPROOT),
    ],
)
def test_valid_bitcoin_addresses(addr: str, expected_norm: str):
    ok, norm = tr.validate_wallet_address("bitcoin", addr)
    assert ok is True
    assert norm == expected_norm


@pytest.mark.parametrize(
    "bad_addr, expected_substr",
    [
        ("1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNb", "base58check_checksum"),
        ("3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLz", "base58check_checksum"),
        ("bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t5", "bech32_checksum"),
        ("bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jjq", "bech32_checksum"),
        ("bc1p0xlxvlhemja6c4dqv22uapctqupfhlxm9h8z3k2e72q4k9hcz7vqzk5jj1", "characters"),
        ("Bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4", "mixed_case"),
        ("tb1qw508d6qejxtdg4y5r3zarvary0c5xw7kxpjzsx", "testnet"),
        ("bc1qinvalidchar!@#", "characters"),
        ("2MzQwSSnBHWHqSAqtTVQ6v47XtaisrJa1Vc", "testnet"),
        (EVM_WALLET_A, "prefix"),
    ],
)
def test_invalid_bitcoin_addresses_rejected(bad_addr: str, expected_substr: str):
    ok, err = tr.validate_wallet_address("bitcoin", bad_addr)
    assert ok is False
    assert expected_substr in err


def test_unsupported_chain_rejected():
    ok, err = tr.validate_wallet_address("dogechain_fake", EVM_WALLET_A)
    assert ok is False
    assert "unsupported_chain" in err


# ---------------------------------------------------------------------------
# 3. Recursive Secret Rejection (`assert_no_secrets`)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "secret_key",
    [
        "private_key",
        "PRIVATE_KEY",
        "privateKey",
        "priv_key",
        "secret",
        "api_secret",
        "api-secret",
        "apiSecret",
        "seed",
        "SEED",
        "wallet_seed",
        "seedPhrase",
        "mnemonic",
        "mnemonic_words",
        "passphrase",
        "passPhrase",
        "signing_key",
        "keystore",
        "xprv",
    ],
)
def test_assert_no_secrets_rejects_top_level_and_nested_without_leaking_value(secret_key: str):
    sentinel = "SUPER_SENSITIVE_VALUE_NEVER_ECHO_999"

    # Top-level dict
    with pytest.raises(ValueError) as exc_top:
        tr.assert_no_secrets({secret_key: sentinel})
    assert sentinel not in str(exc_top.value)
    assert secret_key in str(exc_top.value)

    # Deeply nested inside list -> dict -> dict
    nested = {
        "wallets": [
            {
                "chain": "ethereum",
                "address": EVM_WALLET_A,
                "metadata": {"nested_cfg": {secret_key: sentinel}},
            }
        ]
    }
    with pytest.raises(ValueError) as exc_nested:
        tr.assert_no_secrets(nested)
    assert sentinel not in str(exc_nested.value)
    assert "$.wallets[0].metadata.nested_cfg." in str(exc_nested.value)


def test_secret_rejected_inside_wallet_venue_aggregator_and_planner():
    with pytest.raises(ValueError):
        tr.WalletSnapshot(
            chain="arbitrum",
            address=EVM_WALLET_A,
            balances={"USDC": 1000.0},
            metadata={"private_key": "0x" + "11" * 32},
        )

    with pytest.raises(ValueError):
        tr.VenueBalance(
            venue="binance",
            balances={"USDT": 5000.0},
            metadata={"credentials": {"api_secret": "do-not-store"}},
        )

    with pytest.raises(ValueError):
        tr.aggregate_treasury(
            wallets=[{"chain": "arbitrum", "address": EVM_WALLET_A, "balances": {"USDC": 100.0}, "seed": "bad"}],
            venue_balances=[],
            prices_usd={"USDC": 1.0},
        )

    with pytest.raises(ValueError):
        tr.plan_collateral_rebalance({"venues": {}, "wallets": [], "passphrase": "nope"})


def test_assert_no_secrets_handles_benign_payload_and_cycles():
    benign = {"chain": "ethereum", "address": EVM_WALLET_A, "balances": {"USDC": 100.0, "ETH": 2.0}}
    tr.assert_no_secrets(benign)

    cyclic: dict = {"label": "ok"}
    cyclic["self"] = cyclic
    tr.assert_no_secrets(cyclic)


# ---------------------------------------------------------------------------
# 4. Unified Multi-Currency NAV, Haircuts & Alerts
# ---------------------------------------------------------------------------

def test_aggregate_treasury_nav_haircuts_and_idle_usdc():
    prices = {
        "USDC": 1.0,
        "USDT": 1.0,
        "BTC": 100000.0,
        "ETH": 3000.0,
        "SOL": 200.0,
        "ILLIQ": 10.0,
    }
    wallets = [
        tr.WalletSnapshot(
            chain="arbitrum",
            address=EVM_WALLET_A,
            balances={"USDC": 30000.0, "ETH": 10.0, "ILLIQ": 500.0},
            locked_balances={"USDC": 5000.0},
            label="arb-treasury",
        ),
        tr.WalletSnapshot(
            chain="solana",
            address=SOL_VALID_USDC_MINT,
            balances={"USDC": 10000.0, "SOL": 50.0},
            label="sol-treasury",
        ),
        tr.WalletSnapshot(
            chain="bitcoin",
            address=BTC_VALID_BECH32_V0_WPKH,
            balances={"BTC": 0.5},
            label="btc-cold",
        ),
    ]
    venues = [
        tr.VenueBalance(
            venue="hyperliquid",
            balances={"USDC": 40000.0},
            margin_used_usd=10000.0,  # util 25%, keep_coll @45% = 22222.22, surplus = 17777.78
            account_mode="unifiedAccount",
            spot_usdc_override=40000.0,
        ),
        tr.VenueBalance(
            venue="binance",
            balances={"USDT": 20000.0, "USDC": 10000.0},
            margin_used_usd=15000.0,  # util 50% (>45% idle target -> 0 venue idle USDC)
        ),
    ]

    snap = tr.aggregate_treasury(wallets, venues, prices)

    # Expected Gross NAV:
    # arb wallet: 30000 + 30000 + 5000 = 65000
    # sol wallet: 10000 + 10000 = 20000
    # btc wallet: 50000
    # hyperliquid: 40000
    # binance: 30000
    # Total NAV = 205000.00
    assert snap["total_nav_usd"] == pytest.approx(205000.00, abs=1e-6)

    # Expected Effective Collateral (default haircuts: USDC/USDT 1.00, BTC 0.95, ETH 0.92, SOL 0.85, ILLIQ 0.00):
    # arb wallet: 30000*1.00 + 30000*0.92 + 5000*0.00 = 57600
    # sol wallet: 10000*1.00 + 10000*0.85 = 18500
    # btc wallet: 50000*0.95 = 47500
    # hyperliquid: 40000
    # binance: 30000
    # Total Effective Collateral = 193600.00
    assert snap["total_effective_collateral_usd"] == pytest.approx(193600.00, abs=1e-6)

    # Idle deployable USDC:
    # arb wallet: 30000 - 5000 locked = 25000
    # sol wallet: 10000
    # hyperliquid surplus = 40000 - (10000 / 0.45) = 17777.78
    # binance surplus = max(0, 30000 - 15000 / 0.45) = 0
    assert snap["wallet_idle_usdc_usd"] == pytest.approx(35000.00, abs=1e-6)
    assert snap["venue_idle_usdc_usd"] == pytest.approx(17777.78, abs=0.01)
    assert snap["total_idle_deployable_usdc_usd"] == pytest.approx(52777.78, abs=0.01)

    assert snap["venue_margin_utilization"]["hyperliquid"] == pytest.approx(0.25, abs=1e-6)
    assert snap["venue_margin_utilization"]["binance"] == pytest.approx(0.50, abs=1e-6)

    # Illiquid token triggers warning alert
    alert_codes = {a["code"] for a in snap["alerts"]}
    assert "ILLIQUID_COLLATERAL_ZERO_HAIRCUT" in alert_codes
    assert snap["ok"] is True  # no critical alerts

    # Strict JSON-safe serialization
    serialized = json.dumps(snap, allow_nan=False)
    assert json.loads(serialized)["total_nav_usd"] == 205000.0


def test_concentration_and_high_margin_alerts_triggered():
    prices = {"USDC": 1.0, "USDT": 1.0}
    wallets = [
        tr.WalletSnapshot(chain="arbitrum", address=EVM_WALLET_A, balances={"USDC": 20000.0}),
    ]
    venues = [
        # 42% of total NAV (100k) -> >35% warning; 80% margin util -> >75% critical!
        tr.VenueBalance(venue="hyperliquid", balances={"USDC": 42000.0}, margin_used_usd=33600.0),
        # 38% of total NAV -> >35% warning; 65% margin util -> >60% warning
        tr.VenueBalance(venue="bybit", balances={"USDT": 38000.0}, margin_used_usd=24700.0),
    ]
    snap = tr.aggregate_treasury(wallets, venues, prices)

    assert snap["venue_concentration_pct"]["hyperliquid"] == pytest.approx(42.0, abs=0.01)
    assert snap["venue_concentration_pct"]["bybit"] == pytest.approx(38.0, abs=0.01)
    assert snap["venue_margin_utilization"]["hyperliquid"] == pytest.approx(0.80, abs=1e-6)
    assert snap["ok"] is False

    by_code_target = {(a["code"], a["target"]): a for a in snap["alerts"]}
    assert by_code_target[("VENUE_CONCENTRATION_WARNING", "hyperliquid")]["severity"] == "warning"
    assert by_code_target[("VENUE_CONCENTRATION_WARNING", "bybit")]["severity"] == "warning"
    assert by_code_target[("VENUE_MARGIN_CRITICAL", "hyperliquid")]["severity"] == "critical"
    assert by_code_target[("VENUE_MARGIN_WARNING", "bybit")]["severity"] == "warning"


def test_unified_account_spot_below_margin_critical_alert():
    snap = tr.aggregate_treasury(
        wallets=[],
        venue_balances=[
            tr.VenueBalance(
                venue="hyperliquid",
                balances={"USDC": 10000.0},
                margin_used_usd=6000.0,
                account_mode="unifiedAccount",
                spot_usdc_override=4500.0,
            )
        ],
        prices_usd={"USDC": 1.0},
    )
    codes = {a["code"] for a in snap["alerts"]}
    assert "UNIFIED_ACCOUNT_SPOT_BELOW_MARGIN" in codes
    assert snap["ok"] is False


# ---------------------------------------------------------------------------
# 5. Cross-Venue Collateral Rebalance Planner Tests
# ---------------------------------------------------------------------------

def test_rebalance_prefers_cctp_over_expensive_l1_native_bridge_and_preserves_equity():
    # Surplus on Ethereum L1 wallet; stressed Hyperliquid needs collateral.
    # Route options:
    #   1) cctp_ethereum_to_arbitrum ($2.50) + hl_arbitrum_deposit ($0.50) -> $3.00 direct
    #   2) native_bridge_ethereum_to_arbitrum ($18.00) + hl_arbitrum_deposit ($0.50) -> $18.50 direct
    snap = tr.aggregate_treasury(
        wallets=[
            tr.WalletSnapshot(chain="ethereum", address=EVM_WALLET_A, balances={"USDC": 60000.0}),
        ],
        venue_balances=[
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 50000.0}, margin_used_usd=40000.0),
        ],
        prices_usd={"USDC": 1.0},
    )
    # Deficit = 40000 / 0.45 - 50000 = 38888.89 -> split into 2 legs under 25k single cap
    plan = tr.plan_collateral_rebalance(
        snap,
        target_margin_util=0.45,
        max_margin_util=0.70,
        allowlisted_destinations=["hyperliquid"],
        max_single_transfer_usd=25000.0,
        max_daily_transfer_usd=100000.0,
        min_transfer_usd=500.0,
    )

    assert plan["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert plan["requires_explicit_owner_approval"] is True
    assert len(plan["transfers"]) == 2
    assert plan["blocked_transfers"] == []
    assert plan["unmet_deficits"] == []

    for xfer in plan["transfers"]:
        assert xfer["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
        assert xfer["requires_explicit_owner_approval"] is True
        assert xfer["signed"] is False
        assert xfer["broadcast"] is False
        assert xfer["route_rails"] == ["cctp_ethereum_to_arbitrum", "hl_arbitrum_deposit"]
        assert xfer["direct_fee_usd"] == pytest.approx(3.00, abs=1e-6)
        assert xfer["gross_notional_usd"] <= 25000.0
        assert xfer["gross_notional_usd"] >= 500.0
        # Confirm expensive L1 native bridge was evaluated and rejected
        alt_rails = {alt["rail_id"] for alt in xfer["alternatives_evaluated"]}
        assert "native_bridge_ethereum_to_arbitrum->hl_arbitrum_deposit" in alt_rails

    # Post-rebalance Hyperliquid utilization reaches target 0.45
    hl_after = plan["venue_margin_before_after"]["hyperliquid"]
    assert hl_after["pre_margin_utilization"] == pytest.approx(0.80, abs=1e-6)
    assert hl_after["post_margin_utilization"] == pytest.approx(0.45, abs=1e-4)

    # Exact equity conservation: post_nav == pre_nav - total_direct_fees
    summary = plan["summary"]
    assert summary["equity_conservation_delta_usd"] == 0.0
    assert summary["post_total_nav_usd"] == pytest.approx(
        summary["pre_total_nav_usd"] - summary["total_direct_fees_usd"], abs=1e-9
    )

    # Determinism check: identical inputs -> bit-for-bit identical JSON
    plan_2 = tr.plan_collateral_rebalance(
        snap,
        target_margin_util=0.45,
        max_margin_util=0.70,
        allowlisted_destinations=["hyperliquid"],
        max_single_transfer_usd=25000.0,
        max_daily_transfer_usd=100000.0,
        min_transfer_usd=500.0,
    )
    assert json.dumps(plan, sort_keys=True, allow_nan=False) == json.dumps(plan_2, sort_keys=True, allow_nan=False)


def test_rebalance_prefers_solana_cctp_over_wormhole_and_arb_over_eth():
    # Two wallets: Solana USDC (CCTP vs Wormhole) and Ethereum USDC (more expensive than Solana CCTP).
    # Solana CCTP ($1.00) + HL deposit ($0.50) = $1.50 beats both Wormhole ($3.50 + 5bps + $0.50)
    # and Ethereum CCTP ($2.50 + $0.50 = $3.00).
    snap = tr.aggregate_treasury(
        wallets=[
            tr.WalletSnapshot(chain="solana", address=SOL_VALID_USDC_MINT, balances={"USDC": 30000.0}),
            tr.WalletSnapshot(chain="ethereum", address=EVM_WALLET_B, balances={"USDC": 30000.0}),
        ],
        venue_balances=[
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 20000.0}, margin_used_usd=16000.0),
        ],
        prices_usd={"USDC": 1.0},
    )
    plan = tr.plan_collateral_rebalance(
        snap,
        target_margin_util=0.45,
        max_margin_util=0.70,
        allowlisted_destinations=["hyperliquid"],
    )
    assert len(plan["transfers"]) == 1
    xfer = plan["transfers"][0]
    assert xfer["source_chain"] == "solana"
    assert xfer["route_rails"] == ["cctp_solana_to_arbitrum", "hl_arbitrum_deposit"]
    assert xfer["direct_fee_usd"] == pytest.approx(1.50, abs=1e-6)


def test_rebalance_prefers_l2_cex_withdrawal_over_erc20_and_never_routes_usdt_to_hl():
    # Binance has surplus USDT only; Hyperliquid accepts USDC only -> must NOT route USDT to HL.
    snap_usdt_only = tr.aggregate_treasury(
        wallets=[],
        venue_balances=[
            tr.VenueBalance(venue="binance", balances={"USDT": 50000.0}, margin_used_usd=0.0),
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 20000.0}, margin_used_usd=16000.0),
        ],
        prices_usd={"USDC": 1.0, "USDT": 1.0},
    )
    plan_blocked = tr.plan_collateral_rebalance(
        snap_usdt_only,
        allowlisted_destinations=["hyperliquid"],
    )
    assert plan_blocked["transfers"] == []
    assert len(plan_blocked["unmet_deficits"]) == 1
    assert plan_blocked["unmet_deficits"][0]["reason"] == "insufficient_surplus_or_no_valid_rail"

    # Binance -> Bybit USDT rebalance chooses cheap Arbitrum CEX rail ($0.80) over ERC-20 ($12.00)
    snap_cex = tr.aggregate_treasury(
        wallets=[],
        venue_balances=[
            tr.VenueBalance(venue="binance", balances={"USDT": 50000.0}, margin_used_usd=0.0),
            tr.VenueBalance(venue="bybit", balances={"USDT": 20000.0}, margin_used_usd=16000.0),
        ],
        prices_usd={"USDC": 1.0, "USDT": 1.0},
    )
    plan_cex = tr.plan_collateral_rebalance(
        snap_cex,
        allowlisted_destinations=["bybit"],
    )
    assert len(plan_cex["transfers"]) == 1
    assert plan_cex["transfers"][0]["rail_id"] == "cex_withdraw_arb_binance_to_bybit"
    assert plan_cex["transfers"][0]["asset"] == "USDT"
    assert plan_cex["transfers"][0]["direct_fee_usd"] == pytest.approx(0.80, abs=1e-6)


def test_rebalance_enforces_destination_allowlist_strictly():
    snap = tr.aggregate_treasury(
        wallets=[
            tr.WalletSnapshot(chain="arbitrum", address=EVM_WALLET_A, balances={"USDC": 100000.0}),
        ],
        venue_balances=[
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 20000.0}, margin_used_usd=16000.0),
            tr.VenueBalance(venue="bybit", balances={"USDC": 20000.0}, margin_used_usd=17000.0),
        ],
        prices_usd={"USDC": 1.0},
    )

    # Allowlist permits ONLY hyperliquid -> bybit MUST be refused
    plan = tr.plan_collateral_rebalance(
        snap,
        allowlisted_destinations=["hyperliquid"],
    )
    assert all(t["destination_venue"] == "hyperliquid" for t in plan["transfers"])
    assert len(plan["transfers"]) >= 1
    assert len(plan["blocked_transfers"]) == 1
    assert plan["blocked_transfers"][0]["destination_venue"] == "bybit"
    assert plan["blocked_transfers"][0]["reason"] == "destination_not_allowlisted"
    assert plan["blocked_transfers"][0]["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert plan["blocked_transfers"][0]["requires_explicit_owner_approval"] is True

    # Empty explicit allowlist refuses ALL destinations
    plan_empty = tr.plan_collateral_rebalance(snap, allowlisted_destinations=[])
    assert plan_empty["transfers"] == []
    assert len(plan_empty["blocked_transfers"]) == 2
    assert {b["destination_venue"] for b in plan_empty["blocked_transfers"]} == {"hyperliquid", "bybit"}


def test_rebalance_enforces_single_transfer_and_daily_usd_caps():
    # Deficit on Hyperliquid: 80000 / 0.45 - 100000 = 77777.78
    snap = tr.aggregate_treasury(
        wallets=[
            tr.WalletSnapshot(chain="arbitrum", address=EVM_WALLET_A, balances={"USDC": 200000.0}),
        ],
        venue_balances=[
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 100000.0}, margin_used_usd=80000.0),
        ],
        prices_usd={"USDC": 1.0},
    )
    plan = tr.plan_collateral_rebalance(
        snap,
        target_margin_util=0.45,
        max_margin_util=0.70,
        allowlisted_destinations=["hyperliquid"],
        max_single_transfer_usd=15000.0,
        max_daily_transfer_usd=40000.0,
        min_transfer_usd=500.0,
    )

    # Should produce 3 legs: 15000 + 15000 + 10000 = 40000 (exact daily cap), leaving unmet deficit
    grosses = [t["gross_notional_usd"] for t in plan["transfers"]]
    assert grosses == [15000.0, 15000.0, 10000.0]
    assert all(g <= 15000.0 for g in grosses)
    assert sum(grosses) == pytest.approx(40000.0, abs=1e-6)
    assert plan["summary"]["daily_cap_used_usd"] == pytest.approx(40000.0, abs=1e-6)
    assert plan["summary"]["daily_cap_remaining_usd"] == pytest.approx(0.0, abs=1e-6)
    assert plan["summary"]["equity_conservation_delta_usd"] == 0.0
    assert len(plan["unmet_deficits"]) == 1
    assert plan["unmet_deficits"][0]["reason"] == "daily_transfer_cap_reached"

    # Also test daily_transferred_so_far_usd reducing remaining daily headroom
    plan_partial = tr.plan_collateral_rebalance(
        snap,
        allowlisted_destinations=["hyperliquid"],
        max_single_transfer_usd=15000.0,
        max_daily_transfer_usd=40000.0,
        daily_transferred_so_far_usd=32000.0,
    )
    assert [t["gross_notional_usd"] for t in plan_partial["transfers"]] == [8000.0]
    assert plan_partial["summary"]["daily_cap_used_usd"] == pytest.approx(40000.0, abs=1e-6)
    assert plan_partial["summary"]["daily_cap_remaining_usd"] == 0.0


def test_transit_penalty_heavily_penalizes_7day_native_bridge_vs_cctp():
    cctp = tr.estimate_rail_cost(tr.TRANSFER_RAILS["cctp_arbitrum_to_ethereum"], 20000.0)
    native = tr.estimate_rail_cost(tr.TRANSFER_RAILS["native_bridge_arbitrum_to_ethereum"], 20000.0)

    assert cctp["total_cost_usd"] < 5.0
    assert native["capital_in_transit_penalty_usd"] > 400.0  # 7-day challenge lockup penalty
    assert native["total_cost_usd"] > cctp["total_cost_usd"] * 50


def test_rebalance_never_overstresses_surplus_source_venue():
    # Binance has 60k USDC and 18k margin used -> util 30%. At 45% target, keep_coll = 40k, max withdraw = 20k.
    # Hyperliquid has 40k USDC and 32k margin used -> util 80%, deficit = 31111.11.
    # Rebalance must withdraw at most 20k from Binance so Binance stays <= 45% margin utilization!
    snap = tr.aggregate_treasury(
        wallets=[],
        venue_balances=[
            tr.VenueBalance(venue="binance", balances={"USDC": 60000.0}, margin_used_usd=18000.0),
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 40000.0}, margin_used_usd=32000.0),
        ],
        prices_usd={"USDC": 1.0},
    )
    plan = tr.plan_collateral_rebalance(
        snap,
        target_margin_util=0.45,
        max_margin_util=0.70,
        allowlisted_destinations=["hyperliquid"],
    )
    assert plan["summary"]["total_gross_transferred_usd"] == pytest.approx(20000.0, abs=0.01)
    assert plan["venue_margin_before_after"]["binance"]["post_margin_utilization"] <= 0.4501
    assert plan["summary"]["equity_conservation_delta_usd"] == 0.0
    assert len(plan["unmet_deficits"]) == 1
    assert plan["unmet_deficits"][0]["reason"] == "insufficient_surplus_or_no_valid_rail"


def test_rebalance_output_strictly_json_safe_and_handles_ccxt_and_intafaced():
    snap = tr.aggregate_treasury(
        wallets=[
            tr.WalletSnapshot(chain="hyperevm", address=EVM_WALLET_C, balances={"USDC": 25000.0}),
        ],
        venue_balances=[
            tr.VenueBalance(venue="intafaced", balances={"USDC": 10000.0}, margin_used_usd=8000.0),
            tr.VenueBalance(venue="ccxt:kraken", balances={"USDC": 30000.0}, margin_used_usd=0.0),
        ],
        prices_usd={"USDC": 1.0},
    )
    plan = tr.plan_collateral_rebalance(
        snap,
        allowlisted_destinations=["intafaced"],
    )
    assert len(plan["transfers"]) == 1
    assert plan["transfers"][0]["destination_venue"] == "intafaced"
    assert plan["transfers"][0]["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert plan["transfers"][0]["requires_explicit_owner_approval"] is True
    assert plan["summary"]["equity_conservation_delta_usd"] == 0.0

    # Must round-trip through strict JSON with allow_nan=False
    raw = json.dumps(plan, allow_nan=False)
    parsed = json.loads(raw)
    assert parsed["execution_mode"] == "DRY_RUN_HUMAN_APPROVAL_REQUIRED"
    assert parsed["requires_explicit_owner_approval"] is True


def test_rebalance_blocks_halted_and_deposit_disabled_venues_and_dust_floor():
    snap = tr.aggregate_treasury(
        wallets=[
            tr.WalletSnapshot(chain="arbitrum", address=EVM_WALLET_A, balances={"USDC": 50000.0}),
        ],
        venue_balances=[
            tr.VenueBalance(venue="hyperliquid", balances={"USDC": 10000.0}, margin_used_usd=8000.0, health="halted"),
            tr.VenueBalance(venue="okx", balances={"USDC": 10000.0}, margin_used_usd=8000.0, deposits_enabled=False),
            tr.VenueBalance(venue="bybit", balances={"USDC": 1000.0}, margin_used_usd=750.0),  # deficit ~666.67
        ],
        prices_usd={"USDC": 1.0},
    )
    plan = tr.plan_collateral_rebalance(
        snap,
        allowlisted_destinations=["hyperliquid", "okx", "bybit"],
        min_transfer_usd=1000.0,  # exceeds bybit deficit (~666.67) -> below dust threshold
    )
    assert plan["transfers"] == []
    blocked_reasons = {b["destination_venue"]: b["reason"] for b in plan["blocked_transfers"]}
    assert blocked_reasons == {
        "hyperliquid": "destination_halted",
        "okx": "destination_deposits_disabled",
    }
    unmet_reasons = {u["destination_id"]: u["reason"] for u in plan["unmet_deficits"]}
    assert unmet_reasons["bybit"] == "below_min_transfer_threshold"


def test_custom_haircuts_override_and_invalid_haircut_rejected():
    snap = tr.aggregate_treasury(
        wallets=[tr.WalletSnapshot(chain="ethereum", address=EVM_WALLET_A, balances={"ETH": 10.0, "CUSTOM": 100.0})],
        venue_balances=[],
        prices_usd={"ETH": 3000.0, "CUSTOM": 50.0},
        haircuts={"ETH": 0.80, "CUSTOM": 0.50},
    )
    assert snap["total_nav_usd"] == pytest.approx(35000.0, abs=1e-6)
    assert snap["total_effective_collateral_usd"] == pytest.approx(30000.0 * 0.80 + 5000.0 * 0.50, abs=1e-6)

    with pytest.raises(ValueError):
        tr.aggregate_treasury([], [], {"USDC": 1.0}, haircuts={"USDC": 1.25})
