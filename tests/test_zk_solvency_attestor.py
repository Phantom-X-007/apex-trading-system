"""Comprehensive offline deterministic tests for APEX Maxwell Merkle-Sum Proof-of-Solvency Engine."""
from __future__ import annotations

import ast
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from typing import List

import pytest

from apex.fund.fund_admin_accounting import FundAdminLedger, ShareClassTerms
from apex.fund.zk_solvency_attestor import (
    AccountLiability,
    AssetReserveAttestation,
    DOMAIN_ACCOUNT,
    DOMAIN_LEAF,
    DOMAIN_NODE,
    DOMAIN_PAD,
    InclusionProof,
    MerkleSumProofStep,
    PROTOCOL_MST_VERSION,
    SolvencyCertificate,
    VERDICT_INSOLVENT,
    VERDICT_SOLVENT,
    VERDICT_TAMPERED,
    audit_zero_secret_payload,
    build_merkle_sum_tree,
    canonical_decimal_str,
    compute_account_commitment,
    compute_certificate_digest,
    compute_leaf_hash,
    compute_node_hash,
    compute_padding_leaf_hash,
    generate_inclusion_proof,
    issue_solvency_certificate,
    liabilities_from_fund_statements,
    verify_account_inclusion_proofs,
    verify_inclusion_proof,
    verify_solvency_certificate,
)


def _assert_strict_json_safe(payload: object) -> str:
    """Assert payload serializes cleanly under strict RFC 8259 JSON (no NaN/Inf/Decimal)."""
    dumped = json.dumps(payload, allow_nan=False, sort_keys=True)
    reloaded = json.loads(dumped)
    assert reloaded == payload
    return dumped


def _raw_domain_sha256(domain: str, *fields: str) -> str:
    """Independent raw SHA-256 implementation of protocol length-prefixed framing for adversarial tests."""
    h = hashlib.sha256()
    for part in (domain, *fields):
        raw = part.encode("utf-8")
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def _make_accounts(n: int) -> List[AccountLiability]:
    """Build N deterministic accounts with realistic mixed-scale exact Decimal balances."""
    out: List[AccountLiability] = []
    for i in range(n):
        # Mix exact integers, cents, satoshi-scale (1e-8), and an occasional zero balance
        if i == 0 and n > 2:
            bal = Decimal("0")
        else:
            bal = Decimal(f"{(i + 1) * 1000}.{(i * 7919) % 100000000:08d}")
        out.append(AccountLiability(account_id=f"LP_{i:04d}", balance=bal, asset="USD"))
    return out


# ===========================================================================
# 1. Full O(log N) Inclusion Proofs for N = 1, 2, 7, 64, 129 (Power & Odd Trees)
# ===========================================================================
class TestMerkleSumTreeInclusion:
    @pytest.mark.parametrize("n_accounts", [1, 2, 7, 64, 129])
    @pytest.mark.parametrize("shuffle_leaves", [True, False])
    def test_100pct_accounts_pass_ologn_inclusion_verification(
        self,
        n_accounts: int,
        shuffle_leaves: bool,
    ) -> None:
        """100% of N accounts (including single-leaf, odd, and non-power-of-two trees)
        generate valid O(log N) inclusion proofs that independently verify."""
        accounts = _make_accounts(n_accounts)
        expected_total = sum((a.balance for a in accounts), Decimal("0"))
        expected_depth = 0 if n_accounts == 1 else (n_accounts - 1).bit_length()

        tree = build_merkle_sum_tree(
            accounts,
            salt_seed=f"apex-seed-{n_accounts}-{shuffle_leaves}",
            split_factor=1,
            shuffle_leaves=shuffle_leaves,
        )

        assert tree.account_count == n_accounts
        assert tree.leaf_count == n_accounts
        assert tree.tree_depth == expected_depth
        assert tree.padded_leaf_count == (1 << expected_depth)
        assert tree.total_liabilities == expected_total
        assert len(tree.root_hash) == 64
        _assert_strict_json_safe(tree.to_public_summary())

        seen_leaf_indices = set()
        for acct in accounts:
            proofs = generate_inclusion_proof(tree, acct.account_id)
            assert len(proofs) == 1
            proof = proofs[0]

            # Exact O(log N) step count
            assert len(proof.steps) == expected_depth
            assert proof.tree_depth == expected_depth
            assert proof.balance == acct.balance
            assert proof.leaf_index not in seen_leaf_indices
            seen_leaf_indices.add(proof.leaf_index)

            ok, reason = verify_inclusion_proof(proof, tree.root_hash, tree.total_liabilities)
            assert ok is True, f"proof failed for {acct.account_id}: {reason}"
            assert reason == "verified"

            # Verify tree.prove_account convenience method matches identically
            assert tree.prove_account(acct.account_id) == proofs

            # Verify JSON round-trip preserves 100% verification validity
            dumped = _assert_strict_json_safe(proof.to_dict())
            restored = InclusionProof.from_dict(json.loads(dumped))
            ok_rt, reason_rt = verify_inclusion_proof(restored, tree.root_hash, tree.total_liabilities)
            assert ok_rt is True, f"JSON round-trip proof failed: {reason_rt}"

            # Also verify via raw dict directly
            ok_dict, _ = verify_inclusion_proof(json.loads(dumped), tree.root_hash, tree.total_liabilities)
            assert ok_dict is True

            # Verify multi-shard account wrapper
            ok_acct, _ = verify_account_inclusion_proofs(
                proofs,
                acct.account_id,
                acct.balance,
                tree.root_hash,
                tree.total_liabilities,
            )
            assert ok_acct is True

    def test_determinism_and_salt_seed_sensitivity(self) -> None:
        accounts = _make_accounts(7)
        t1 = build_merkle_sum_tree(accounts, salt_seed=b"fixed-audit-seed-v1")
        t2 = build_merkle_sum_tree(accounts, salt_seed=b"fixed-audit-seed-v1")
        t3 = build_merkle_sum_tree(accounts, salt_seed=b"different-audit-seed-v2")

        assert t1.root_hash == t2.root_hash
        assert t1.total_liabilities == t2.total_liabilities
        assert generate_inclusion_proof(t1, "LP_0003") == generate_inclusion_proof(t2, "LP_0003")

        # Different seed produces distinct blinded root hash with identical total liability
        assert t3.root_hash != t1.root_hash
        assert t3.total_liabilities == t1.total_liabilities

        # Default CSPRNG seed (salt_seed=None) produces distinct roots across calls
        t_rand1 = build_merkle_sum_tree(accounts)
        t_rand2 = build_merkle_sum_tree(accounts)
        assert t_rand1.root_hash != t_rand2.root_hash
        assert t_rand1.total_liabilities == t_rand2.total_liabilities

    def test_canonical_decimal_invariance_and_domain_separation(self) -> None:
        """Equivalent Decimal forms hash identically; distinct domains never collide."""
        assert canonical_decimal_str(Decimal("100")) == "100"
        assert canonical_decimal_str(Decimal("100.00")) == "100"
        assert canonical_decimal_str(Decimal("1E+2")) == "100"
        assert canonical_decimal_str(Decimal("-0.00")) == "0"
        assert canonical_decimal_str(Decimal("100.00000001")) == "100.00000001"
        assert canonical_decimal_str(Decimal("0.000000000000000001")) == "0.000000000000000001"

        acct_c = compute_account_commitment("Alice", "nonce-1")
        salt = "a" * 64
        h_a = compute_leaf_hash(acct_c, Decimal("100"), salt)
        h_b = compute_leaf_hash(acct_c, Decimal("100.00"), salt)
        h_c = compute_leaf_hash(acct_c, Decimal("1E+2"), salt)
        assert h_a == h_b == h_c

        # Second-preimage defense: leaf, internal node, and padding domains are strictly disjoint
        h_pad = compute_padding_leaf_hash(0, salt)
        h_node = compute_node_hash(h_a, Decimal("100"), h_pad, Decimal("0"))
        assert len({acct_c, h_a, h_pad, h_node}) == 4
        assert _raw_domain_sha256(DOMAIN_LEAF, acct_c, "100", salt) == h_a
        assert _raw_domain_sha256(DOMAIN_NODE, h_a, "100", h_pad, "0") == h_node
        assert _raw_domain_sha256(DOMAIN_PAD, "0", salt) == h_pad


# ===========================================================================
# 2. Adversarial Attack Tests (ALL MUST FAIL VERIFICATION!)
# ===========================================================================
class TestAdversarialAttacks:
    def test_attack_1_negative_liability_injection_rejected_by_builder_and_verifier(self) -> None:
        """Negative-liability offset attack (-$1M ghost account offsetting $1M deficit)
        MUST be rejected by BOTH builder AND independent verifier (even with matching rogue root!)."""
        # --- (A) Builder & primitive rejections ---
        with pytest.raises(ValueError, match="negative liability balance"):
            AccountLiability("GHOST_NEGATIVE", Decimal("-1000000.00"))

        # Even if an attacker mutates a frozen AccountLiability bypassing __post_init__
        forged_acct = AccountLiability("GHOST_NEGATIVE", Decimal("1"))
        object.__setattr__(forged_acct, "balance", Decimal("-1000000.00"))
        with pytest.raises(ValueError, match="negative liability balance"):
            build_merkle_sum_tree([AccountLiability("ALICE", Decimal("1000000.00")), forged_acct])

        # Hash primitives also refuse negative sums
        fake_c = compute_account_commitment("GHOST_NEGATIVE", "n1")
        with pytest.raises(ValueError, match="negative leaf balance"):
            compute_leaf_hash(fake_c, Decimal("-1000000"), "b" * 64)
        with pytest.raises(ValueError, match="negative child sum"):
            compute_node_hash("a" * 64, Decimal("1000000"), "b" * 64, Decimal("-1000000"))

        # --- (B) Verifier rejection against a cryptographically self-consistent ROGUE tree! ---
        # Rogue exchange builds tree externally via raw SHA-256:
        #   Left leaf:  ALICE = +$1,000,000
        #   Right leaf: GHOST = -$1,000,000
        #   Rogue root sum = $0, rogue root hash genuinely matches SHA-256!
        alice_nonce = "11" * 32
        alice_salt = "22" * 32
        alice_commit = _raw_domain_sha256(DOMAIN_ACCOUNT, "ALICE", alice_nonce)
        alice_leaf_hash = _raw_domain_sha256(DOMAIN_LEAF, alice_commit, "1000000", alice_salt)

        ghost_commit = _raw_domain_sha256(DOMAIN_ACCOUNT, "GHOST", "33" * 32)
        ghost_leaf_hash = _raw_domain_sha256(DOMAIN_LEAF, ghost_commit, "-1000000", "44" * 32)

        rogue_root_hash = _raw_domain_sha256(
            DOMAIN_NODE,
            alice_leaf_hash,
            "1000000",
            ghost_leaf_hash,
            "-1000000",
        )
        rogue_proof = InclusionProof(
            protocol_version=PROTOCOL_MST_VERSION,
            asset="USD",
            account_id="ALICE",
            account_nonce=alice_nonce,
            account_commitment=alice_commit,
            balance=Decimal("1000000"),
            salt_hex=alice_salt,
            leaf_hash=alice_leaf_hash,
            leaf_index=0,
            shard_index=0,
            shard_count=1,
            steps=(
                MerkleSumProofStep(
                    level=0,
                    sibling_position="right",
                    sibling_hash=ghost_leaf_hash,
                    sibling_sum=Decimal("-1000000"),
                ),
            ),
            root_hash=rogue_root_hash,
            total_liabilities=Decimal("0"),
            tree_depth=1,
        )

        ok, reason = verify_inclusion_proof(rogue_proof, rogue_root_hash, Decimal("0"))
        assert ok is False
        assert "negative sibling_sum" in reason

        # Also test rogue proof with negative leaf balance itself
        rogue_neg_leaf_proof = replace(
            rogue_proof,
            account_id="GHOST",
            account_nonce="33" * 32,
            account_commitment=ghost_commit,
            balance=Decimal("-1000000"),
            salt_hex="44" * 32,
            leaf_hash=ghost_leaf_hash,
            leaf_index=1,
            steps=(
                MerkleSumProofStep(
                    level=0,
                    sibling_position="left",
                    sibling_hash=alice_leaf_hash,
                    sibling_sum=Decimal("1000000"),
                ),
            ),
        )
        ok_neg_leaf, reason_neg_leaf = verify_inclusion_proof(rogue_neg_leaf_proof, rogue_root_hash, Decimal("0"))
        assert ok_neg_leaf is False
        assert "negative leaf balance" in reason_neg_leaf

        # Also test negative expected_total_liabilities
        ok_neg_tot, reason_neg_tot = verify_inclusion_proof(rogue_proof, rogue_root_hash, Decimal("-1"))
        assert ok_neg_tot is False
        assert "negative" in reason_neg_tot

    def test_attack_2_balance_inflation_and_deflation_by_one_satoshi_breaks_verification(self) -> None:
        """Inflating or deflating an account's claimed balance by $0.00000001 breaks verification,
        even if the attacker recomputes leaf_hash and offsets a sibling sum to keep total sum unchanged."""
        accounts = [
            AccountLiability("ALICE", Decimal("500000.00")),
            AccountLiability("BOB", Decimal("300000.00")),
            AccountLiability("CHARLIE", Decimal("200000.00")),
        ]
        tree = build_merkle_sum_tree(accounts, salt_seed="satoshi-attack-seed")
        alice_proof = generate_inclusion_proof(tree, "ALICE")[0]
        eps = Decimal("0.00000001")

        # 2a. Inflate claimed balance by +$0.00000001
        inflated = replace(alice_proof, balance=alice_proof.balance + eps)
        ok, _ = verify_inclusion_proof(inflated, tree.root_hash, tree.total_liabilities)
        assert ok is False

        # 2b. Deflate claimed balance by -$0.00000001
        deflated = replace(alice_proof, balance=alice_proof.balance - eps)
        ok, _ = verify_inclusion_proof(deflated, tree.root_hash, tree.total_liabilities)
        assert ok is False

        # 2c. Stealth attack: inflate Alice by +$0.00000001, recompute leaf_hash, AND
        #     deflate a non-zero sibling_sum by -$0.00000001 so total root sum still equals $1,000,000!
        nonzero_step_idx = next(i for i, s in enumerate(alice_proof.steps) if s.sibling_sum >= eps)
        new_bal = alice_proof.balance + eps
        new_leaf_hash = compute_leaf_hash(alice_proof.account_commitment, new_bal, alice_proof.salt_hex)
        tampered_steps = list(alice_proof.steps)
        tampered_steps[nonzero_step_idx] = replace(
            tampered_steps[nonzero_step_idx],
            sibling_sum=tampered_steps[nonzero_step_idx].sibling_sum - eps,
        )
        stealth = replace(
            alice_proof,
            balance=new_bal,
            leaf_hash=new_leaf_hash,
            steps=tuple(tampered_steps),
        )
        ok_stealth, reason_stealth = verify_inclusion_proof(stealth, tree.root_hash, tree.total_liabilities)
        assert ok_stealth is False
        assert "root hash" in reason_stealth

    def test_attack_3_tampering_sibling_sum_sibling_hash_or_position_breaks_verification(self) -> None:
        """Tampering with any single sibling sum, sibling hash, direction, or leaf_index fails."""
        tree = build_merkle_sum_tree(_make_accounts(17), salt_seed="tamper-seed")
        proof = generate_inclusion_proof(tree, "LP_0009")[0]
        assert len(proof.steps) == 5

        for lvl in range(len(proof.steps)):
            # Tamper sibling_sum by +0.00000001
            steps_sum = list(proof.steps)
            steps_sum[lvl] = replace(steps_sum[lvl], sibling_sum=steps_sum[lvl].sibling_sum + Decimal("0.00000001"))
            ok_sum, _ = verify_inclusion_proof(
                replace(proof, steps=tuple(steps_sum)), tree.root_hash, tree.total_liabilities
            )
            assert ok_sum is False

            # Flip 1 hex nibble in sibling_hash
            orig_h = proof.steps[lvl].sibling_hash
            flipped_char = "0" if orig_h[0] != "0" else "1"
            steps_hash = list(proof.steps)
            steps_hash[lvl] = replace(steps_hash[lvl], sibling_hash=flipped_char + orig_h[1:])
            ok_hash, reason_hash = verify_inclusion_proof(
                replace(proof, steps=tuple(steps_hash)), tree.root_hash, tree.total_liabilities
            )
            assert ok_hash is False
            assert "root hash" in reason_hash

            # Flip sibling_position ("left" <-> "right")
            steps_pos = list(proof.steps)
            flipped_pos = "left" if steps_pos[lvl].sibling_position == "right" else "right"
            steps_pos[lvl] = replace(steps_pos[lvl], sibling_position=flipped_pos)
            ok_pos, reason_pos = verify_inclusion_proof(
                replace(proof, steps=tuple(steps_pos)), tree.root_hash, tree.total_liabilities
            )
            assert ok_pos is False
            assert "sibling_position" in reason_pos

        # Spoof leaf_index
        bad_idx = (proof.leaf_index + 1) % tree.padded_leaf_count
        ok_idx, _ = verify_inclusion_proof(replace(proof, leaf_index=bad_idx), tree.root_hash, tree.total_liabilities)
        assert ok_idx is False

    def test_attack_4_under_collateralized_reserves_and_certificate_tampering(self) -> None:
        """$999,999 assets vs $1,000,000 liabilities emits INSOLVENT_DEFICIT with exact -$1.00 deficit;
        tampering verdict/assets/digest/nonce emits TAMPERED_INVALID."""
        liabilities = [
            AccountLiability("FAMILY_OFFICE_A", Decimal("600000.00")),
            AccountLiability("LP_INSTITUTIONAL_B", Decimal("400000.00")),
        ]
        reserves = [
            AssetReserveAttestation(
                venue="HYPERLIQUID_VAULT",
                wallet_or_account_ref="0x1111222233334444555566667777888899990000",
                balance=Decimal("599999.00"),
                snapshot_utc="2026-11-22T00:00:00Z",
                proof_method="ONCHAIN_STATE_PROOF",
                block_or_seq="hl-block-987654",
            ),
            AssetReserveAttestation(
                venue="FIREBLOCKS_CUSTODY",
                wallet_or_account_ref="vault-readonly-01",
                balance=Decimal("400000.00"),
                snapshot_utc="2026-11-22T00:00:00Z",
                proof_method="AUDITOR_BANK_CONFIRMATION",
            ),
        ]

        tree = build_merkle_sum_tree(liabilities, salt_seed="deficit-test-seed")
        cert = issue_solvency_certificate(
            tree,
            reserves,
            as_of_utc="2026-11-22T00:00:00Z",
            challenge_nonce="audit-challenge-2026-11-22-001",
        )
        _assert_strict_json_safe(cert.to_dict())

        assert cert.verdict == VERDICT_INSOLVENT
        assert cert.total_assets == Decimal("999999")
        assert cert.total_liabilities == Decimal("1000000")
        assert cert.surplus_usd == Decimal("-1")
        assert cert.reserve_ratio == Decimal("0.999999")

        sample_proofs = generate_inclusion_proof(tree, "FAMILY_OFFICE_A") + generate_inclusion_proof(
            tree, "LP_INSTITUTIONAL_B"
        )
        verdict = verify_solvency_certificate(
            cert,
            sample_proofs=sample_proofs,
            expected_challenge_nonce="audit-challenge-2026-11-22-001",
            expected_as_of_utc="2026-11-22T00:00:00Z",
        )
        _assert_strict_json_safe(verdict)

        assert verdict["verdict"] == VERDICT_INSOLVENT
        assert verdict["integrity_valid"] is True
        assert verdict["is_solvent"] is False
        assert verdict["valid"] is False
        assert verdict["surplus_usd"] == "-1.00"
        assert verdict["deficit_usd"] == "1.00"
        assert Decimal(verdict["reserve_ratio"]) == Decimal("0.999999")
        assert verdict["sample_proofs_checked"] == 2
        assert verdict["sample_proofs_valid"] == 2
        assert verdict["zero_secret_audit_passed"] is True

        # --- Sub-cent conservative ROUND_DOWN boundary check ---
        # $999,999.9999999999999 vs $1,000,000 must STILL be INSOLVENT_DEFICIT and reserve_ratio < 1!
        tiny_deficit_reserves = [
            AssetReserveAttestation("CUSTODY", "vault-01", Decimal("999999.9999999999999")),
        ]
        tiny_cert = issue_solvency_certificate(tree, tiny_deficit_reserves, "2026-11-22T00:00:00Z", "nonce-tiny")
        tiny_res = verify_solvency_certificate(tiny_cert)
        assert tiny_res["verdict"] == VERDICT_INSOLVENT
        assert Decimal(tiny_res["reserve_ratio"]) < Decimal("1")

        # --- Tampering attack A: Flip verdict to SOLVENT_VERIFIED ---
        flipped_verdict_cert = replace(cert, verdict=VERDICT_SOLVENT)
        res_flip = verify_solvency_certificate(flipped_verdict_cert)
        assert res_flip["verdict"] == VERDICT_TAMPERED
        assert res_flip["integrity_valid"] is False

        # --- Tampering attack B: Fake total_assets without changing reserves ---
        faked_assets_cert = replace(cert, total_assets=Decimal("1000000"), surplus_usd=Decimal("0"))
        res_assets = verify_solvency_certificate(faked_assets_cert)
        assert res_assets["verdict"] == VERDICT_TAMPERED

        # --- Tampering attack C: Tamper certificate_digest ---
        bad_digest = ("0" if cert.certificate_digest[0] != "0" else "1") + cert.certificate_digest[1:]
        res_digest = verify_solvency_certificate(replace(cert, certificate_digest=bad_digest))
        assert res_digest["verdict"] == VERDICT_TAMPERED

        # --- Tampering attack D: Replay old certificate against a new challenge_nonce ---
        res_replay = verify_solvency_certificate(cert, expected_challenge_nonce="audit-challenge-2026-11-23-NEW")
        assert res_replay["verdict"] == VERDICT_TAMPERED
        assert "replay" in res_replay["reason"]

        # --- Tampering attack E: Tamper one sample proof passed to verify_solvency_certificate ---
        bad_proof = replace(sample_proofs[0], balance=sample_proofs[0].balance + Decimal("0.00000001"))
        res_bad_proof = verify_solvency_certificate(cert, sample_proofs=[bad_proof])
        assert res_bad_proof["verdict"] == VERDICT_TAMPERED

        # --- Tampering attack F: Secret / private-key material detection ---
        with pytest.raises(ValueError, match="zero-secret safety boundary"):
            issue_solvency_certificate(
                tree,
                [AssetReserveAttestation("BAD_VENUE", "-----BEGIN PRIVATE KEY-----abc", Decimal("1000000"))],
                "2026-11-22T00:00:00Z",
                "nonce-sec",
            )

        # Even if a forged certificate is constructed directly with a leaked secret and matching digest:
        leaked_res = AssetReserveAttestation("BAD_VENUE", "xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2", Decimal("1000000"))
        leaked_cert_draft = replace(
            cert,
            asset_reserves=(leaked_res,),
            total_assets=Decimal("1000000"),
            surplus_usd=Decimal("0"),
            reserve_ratio=Decimal("1"),
            verdict=VERDICT_SOLVENT,
        )
        from apex.fund.zk_solvency_attestor import compute_reserves_root_hash

        leaked_cert_draft = replace(
            leaked_cert_draft,
            asset_reserves_root_hash=compute_reserves_root_hash((leaked_res,)),
        )
        leaked_cert = replace(leaked_cert_draft, certificate_digest=compute_certificate_digest(leaked_cert_draft))
        res_leaked = verify_solvency_certificate(leaked_cert)
        assert res_leaked["verdict"] == VERDICT_TAMPERED
        assert res_leaked["zero_secret_audit_passed"] is False
        assert len(res_leaked["zero_secret_audit_findings"]) >= 1

    def test_attack_5_privacy_isolation_alice_proof_contains_zero_bob_id_or_salt(self) -> None:
        """Alice's serialized InclusionProof JSON contains ZERO occurrences of Bob's account_id,
        account_nonce, salt_hex, or account_commitment — and public summary/certificate leak zero clients."""
        accounts = [
            AccountLiability("Alice_Sovereign_LP", Decimal("750000.25")),
            AccountLiability("Bob_FamilyOffice_99", Decimal("250000.75")),
            AccountLiability("Charlie_Exchange_User", Decimal("125000.50")),
        ]
        reserves = [
            AssetReserveAttestation("HYPERLIQUID_MAIN", "0xaaaa1111bbbb2222cccc3333dddd4444eeee5555", Decimal("1200000.00")),
        ]

        for split_k in (1, 4):
            tree = build_merkle_sum_tree(accounts, salt_seed=f"privacy-seed-{split_k}", split_factor=split_k)
            alice_proofs = generate_inclusion_proof(tree, "Alice_Sovereign_LP")
            bob_proofs = generate_inclusion_proof(tree, "Bob_FamilyOffice_99")
            charlie_proofs = generate_inclusion_proof(tree, "Charlie_Exchange_User")

            cert = issue_solvency_certificate(
                tree,
                reserves,
                as_of_utc="2026-11-22T12:00:00Z",
                challenge_nonce=f"privacy-nonce-{split_k}",
            )
            cert_json = _assert_strict_json_safe(cert.to_dict())
            summary_json = _assert_strict_json_safe(tree.to_public_summary())

            # Public certificate & tree summary leak ZERO client IDs, nonces, or salts
            for p in alice_proofs + bob_proofs + charlie_proofs:
                assert p.account_id not in cert_json
                assert p.account_nonce not in cert_json
                assert p.salt_hex not in cert_json
                assert p.account_id not in summary_json
                assert p.account_nonce not in summary_json
                assert p.salt_hex not in summary_json

            # Alice's proof JSON contains ZERO trace of Bob or Charlie
            for ap in alice_proofs:
                alice_json = _assert_strict_json_safe(ap.to_dict())
                for other in bob_proofs + charlie_proofs:
                    assert other.account_id not in alice_json
                    assert other.account_nonce not in alice_json
                    assert other.salt_hex not in alice_json
                    assert other.account_commitment not in alice_json

            # Certificate audit passes cleanly with all sample proofs
            ver = verify_solvency_certificate(cert, sample_proofs=alice_proofs + bob_proofs + charlie_proofs)
            assert ver["verdict"] == VERDICT_SOLVENT
            assert ver["is_solvent"] is True
            assert ver["valid"] is True
            assert ver["zero_secret_audit_passed"] is True
            assert ver["surplus_usd"] == "74998.50"

            # Verify audit_zero_secret_payload actively detects a simulated client ID leak in entity_name
            leaked_cert = replace(cert, entity_name="Fund for Bob_FamilyOffice_99")
            ok_audit, findings = audit_zero_secret_payload(leaked_cert, sample_proofs=bob_proofs)
            assert ok_audit is False
            assert any("account_id" in f for f in findings)


# ===========================================================================
# 3. Split-Balance Sharding Exact Decimal Conservation & Double-Count Defense
# ===========================================================================
class TestSplitBalanceConservation:
    @pytest.mark.parametrize("split_factor", [1, 2, 3, 4, 7, 16])
    def test_exact_decimal_conservation_across_split_shards(self, split_factor: int) -> None:
        """sum(shards) == exact_account_balance identically across tricky scales and split factors."""
        accounts = [
            AccountLiability("LP_EXACT_100", Decimal("100.00")),
            AccountLiability("LP_ONE_SATOSHI", Decimal("0.00000001")),
            AccountLiability("LP_ZERO", Decimal("0")),
            AccountLiability("LP_PICODOLLAR", Decimal("333333.333333333333")),
            AccountLiability("LP_WHALE", Decimal("999999999.12345678")),
            AccountLiability("LP_WEI_PRECISION", Decimal("1.000000000000000007")),
        ]
        expected_total = sum((a.balance for a in accounts), Decimal("0"))

        tree = build_merkle_sum_tree(accounts, salt_seed=f"shard-seed-{split_factor}", split_factor=split_factor)
        assert tree.account_count == len(accounts)
        assert tree.leaf_count == len(accounts) * split_factor
        assert tree.total_liabilities == expected_total

        all_leaf_indices = set()
        for acct in accounts:
            proofs = generate_inclusion_proof(tree, acct.account_id)
            assert len(proofs) == split_factor

            # Exact conservation: sum(shards) == exact_account_balance with 0 residual
            shard_sum = sum((p.balance for p in proofs), Decimal("0"))
            assert shard_sum == acct.balance
            assert all(p.balance >= Decimal("0") for p in proofs)

            # Every shard has distinct leaf_index, account_nonce, account_commitment, salt_hex
            assert len({p.leaf_index for p in proofs}) == split_factor
            assert len({p.account_nonce for p in proofs}) == split_factor
            assert len({p.account_commitment for p in proofs}) == split_factor
            assert len({p.salt_hex for p in proofs}) == split_factor
            for p in proofs:
                assert p.leaf_index not in all_leaf_indices
                all_leaf_indices.add(p.leaf_index)

            ok, reason = verify_account_inclusion_proofs(
                proofs,
                acct.account_id,
                acct.balance,
                tree.root_hash,
                tree.total_liabilities,
            )
            assert ok is True, f"sharded account verification failed for {acct.account_id}: {reason}"

        # Duplicate-shard double-counting attack MUST be rejected when split_factor >= 2
        if split_factor >= 2:
            whale_proofs = generate_inclusion_proof(tree, "LP_WHALE")
            dup_proofs = [whale_proofs[0]] * split_factor
            claimed_double = whale_proofs[0].balance * split_factor
            ok_dup, reason_dup = verify_account_inclusion_proofs(
                dup_proofs,
                "LP_WHALE",
                claimed_double,
                tree.root_hash,
                tree.total_liabilities,
            )
            assert ok_dup is False
            assert "duplicate leaf_index" in reason_dup

    def test_per_account_split_factor_override(self) -> None:
        accounts = [
            AccountLiability("WHALE_LP", Decimal("5000000.00"), split_factor=8),
            AccountLiability("RETAIL_USER", Decimal("250.50"), split_factor=1),
        ]
        tree = build_merkle_sum_tree(accounts, salt_seed="mixed-split-seed", split_factor=2)
        assert tree.leaf_count == 9
        whale_proofs = generate_inclusion_proof(tree, "WHALE_LP")
        retail_proofs = generate_inclusion_proof(tree, "RETAIL_USER")
        assert len(whale_proofs) == 8
        assert len(retail_proofs) == 1
        assert sum((p.balance for p in whale_proofs), Decimal("0")) == Decimal("5000000.00")
        assert verify_account_inclusion_proofs(
            whale_proofs, "WHALE_LP", Decimal("5000000.00"), tree.root_hash, tree.total_liabilities
        )[0]
        assert verify_account_inclusion_proofs(
            retail_proofs, "RETAIL_USER", Decimal("250.50"), tree.root_hash, tree.total_liabilities
        )[0]


# ===========================================================================
# 4. FundAdminLedger Interoperability, Zero-Liability & Input Validation
# ===========================================================================
class TestFundAdminInteropAndValidation:
    def test_end_to_end_fund_admin_ledger_to_zk_solvency_certificate(self) -> None:
        """Convert FundAdminLedger.lp_statements() directly into a SOLVENT_VERIFIED proof-of-solvency."""
        ledger = FundAdminLedger(
            ShareClassTerms(
                mgmt_fee_ann=Decimal("0.02"),
                perf_fee_pct=Decimal("0.20"),
                hurdle_ann=Decimal("0.04"),
                min_subscription_usd=Decimal("10000.00"),
            )
        )
        ledger.subscribe("LP_ALPHA", Decimal("250000.00"), date(2026, 1, 1))
        ledger.subscribe("LP_BETA", Decimal("500000.00"), date(2026, 1, 1))
        ledger.apply_gross_return(Decimal("0.12"), date(2026, 4, 1))
        ledger.accrue_and_crystallize_fees(date(2026, 4, 1), crystallize=False)

        stmts = ledger.lp_statements()
        liabilities = liabilities_from_fund_statements(stmts)
        tree = build_merkle_sum_tree(liabilities, salt_seed="fund-nav-2026-04-01", split_factor=3)

        gross_nav = Decimal(stmts["fund_summary"]["gross_fund_nav_usd"])
        assert abs(tree.total_liabilities - gross_nav) <= Decimal("0.000001")

        # Attest matching venue reserves equal to Gross Fund NAV + $10,000 buffer
        reserves = [
            AssetReserveAttestation("HYPERLIQUID_UNIFIED", "0xapexvault0001", tree.total_liabilities),
            AssetReserveAttestation("TREASURY_USDC_BUFFER", "0xapextreasury0002", Decimal("10000.00")),
        ]
        cert = issue_solvency_certificate(
            tree,
            reserves,
            as_of_utc=datetime(2026, 4, 1, 8, 0, 0, tzinfo=timezone(timedelta(hours=8))),  # 00:00:00Z
            challenge_nonce="fund-q1-audit-001",
            entity_name="APEX Institutional Fund",
        )
        assert cert.as_of_utc == "2026-04-01T00:00:00Z"

        # Every LP + GP fee account verifies 100% inclusion against certificate
        all_proofs: List[InclusionProof] = []
        for acct in liabilities:
            acct_proofs = generate_inclusion_proof(tree, acct.account_id)
            ok, reason = verify_account_inclusion_proofs(
                acct_proofs, acct.account_id, acct.balance, cert.liabilities_root_hash, cert.total_liabilities
            )
            assert ok is True, reason
            all_proofs.extend(acct_proofs)

        ver = verify_solvency_certificate(cert, sample_proofs=all_proofs, expected_challenge_nonce="fund-q1-audit-001")
        _assert_strict_json_safe(ver)
        assert ver["verdict"] == VERDICT_SOLVENT
        assert ver["surplus_usd"] == "10000.00"
        assert Decimal(ver["reserve_ratio"]) > Decimal("1")
        assert ver["zero_secret_audit_passed"] is True

    def test_zero_liability_certificate_avoids_inf_and_nan(self) -> None:
        """All-zero liabilities yield reserve_ratio=None (never Infinity/NaN) and pass strict JSON."""
        tree = build_merkle_sum_tree([AccountLiability("LP_REDEEMED", Decimal("0"))], salt_seed="zero-liab")
        cert = issue_solvency_certificate(
            tree,
            [AssetReserveAttestation("TREASURY", "0x0001", Decimal("500.00"))],
            "2026-11-22T00:00:00Z",
            "nonce-zero",
        )
        _assert_strict_json_safe(cert.to_dict())
        ver = verify_solvency_certificate(cert, sample_proofs=generate_inclusion_proof(tree, "LP_REDEEMED"))
        _assert_strict_json_safe(ver)
        assert ver["verdict"] == VERDICT_SOLVENT
        assert ver["reserve_ratio"] is None
        assert ver["surplus_usd"] == "500.00"

    def test_validation_rejects_duplicates_non_finite_empty_and_mixed_assets(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            build_merkle_sum_tree([])

        with pytest.raises(ValueError, match="duplicate account_id"):
            build_merkle_sum_tree(
                [AccountLiability("DUP", Decimal("10")), AccountLiability("DUP", Decimal("20"))]
            )

        with pytest.raises(ValueError, match="mixed liability assets"):
            build_merkle_sum_tree(
                [
                    AccountLiability("A", Decimal("10"), asset="USD"),
                    AccountLiability("B", Decimal("1"), asset="BTC"),
                ]
            )

        for bad_val in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity"), True, False):
            with pytest.raises((ValueError, TypeError)):
                AccountLiability("BAD", bad_val)  # type: ignore[arg-type]

        with pytest.raises(ValueError, match="max supported"):
            AccountLiability("HUGE", Decimal("1E+30"))

        with pytest.raises(ValueError, match="fractional precision"):
            AccountLiability("TOO_FINE", Decimal("0.0000000000000000001"))  # 19 dp

        with pytest.raises(ValueError, match="split_factor"):
            build_merkle_sum_tree([AccountLiability("A", Decimal("10"))], split_factor=0)

        with pytest.raises(ValueError, match="split_factor"):
            build_merkle_sum_tree([AccountLiability("A", Decimal("10"))], split_factor=True)  # type: ignore[arg-type]

        tree = build_merkle_sum_tree([AccountLiability("A", Decimal("10"), asset="USD")], salt_seed="x")
        with pytest.raises(KeyError):
            generate_inclusion_proof(tree, "NON_EXISTENT")

        with pytest.raises(ValueError, match="does not match liability tree asset"):
            issue_solvency_certificate(
                tree,
                [AssetReserveAttestation("VAULT", "0x1", Decimal("10"), asset="BTC")],
                "2026-11-22T00:00:00Z",
                "n1",
            )

        # JSON round-trip of SolvencyCertificate verifies cleanly via dict directly
        cert = issue_solvency_certificate(
            tree,
            [AssetReserveAttestation("VAULT", "0x1", Decimal("10"), asset="USD")],
            "2026-11-22T00:00:00Z",
            "n1",
        )
        cert_dict = json.loads(_assert_strict_json_safe(cert.to_dict()))
        ver = verify_solvency_certificate(cert_dict)
        assert ver["verdict"] == VERDICT_SOLVENT


# ===========================================================================
# 5. AST Pure-Stdlib / Zero-Network / Zero-Disk-I/O Security Audit
# ===========================================================================
class TestASTPureStdlibSecurityAudit:
    def test_module_is_pure_stdlib_zero_network_zero_disk_io(self) -> None:
        """Static AST audit guaranteeing pure stdlib, zero network, zero filesystem, zero dynamic exec."""
        mod_path = Path(__file__).resolve().parents[1] / "apex" / "fund" / "zk_solvency_attestor.py"
        source = mod_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(mod_path))

        allowed_top_modules = {
            "__future__",
            "dataclasses",
            "datetime",
            "decimal",
            "hashlib",
            "hmac",
            "json",
            "math",
            "secrets",
            "typing",
        }
        forbidden_calls = {"open", "eval", "exec", "compile", "__import__", "input", "breakpoint"}

        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, f"relative import not allowed in pure stdlib module: level={node.level}"
                assert node.module is not None
                imported_modules.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id not in forbidden_calls, f"forbidden call {node.func.id}() found"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in {
                        "urlopen",
                        "request",
                        "read_text",
                        "write_text",
                        "read_bytes",
                        "write_bytes",
                        "system",
                        "popen",
                    }, f"forbidden I/O attribute .{node.func.attr}() found"

        disallowed = imported_modules - allowed_top_modules
        assert not disallowed, f"disallowed imports in zk_solvency_attestor.py: {sorted(disallowed)}"
