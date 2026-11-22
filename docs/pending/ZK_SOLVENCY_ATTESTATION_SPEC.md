# Cryptographic Maxwell Merkle-Sum Tree Proof-of-Solvency, Proof-of-Reserves & Privacy-Preserving NAV Attestation Specification (`zk_solvency_attestor`)

> **Status:** Formal cryptographic & accounting specification in `docs/pending/` (APEX Diamond #15). Strictly offline, pure Python stdlib (`hashlib`, `hmac`, `decimal`, `secrets`, `json`, `dataclasses`, `datetime`, `math`, `typing`). Zero network I/O, zero disk I/O, zero signing or private-key material. Complies with `docs/GROUND_TRUTH.md` §0.2 (exact `Decimal` fixed-point accounting with zero binary float drift) and §6 (math spec first, pure functions separated from I/O).

---

## 1. Purpose, Stakeholders & Trust Boundaries

Institutional fund LPs, family offices, and Intafaced Exchange clients require continuous cryptographic assurance that:

1. **Complete Liability Inclusion (100% of accounts):** Every individual client account's exact balance is included in the aggregate liability commitment (`liabilities_root_hash`, `total_liabilities`).
2. **Solvency / Full Reserve Backing:** Attested read-only asset reserves strictly cover or exceed total client liabilities (`total_assets >= total_liabilities`, `reserve_ratio >= 1.0`, `surplus_usd >= 0`).
3. **Zero Cross-Client Leakage (Privacy-Preserving Verification):** Any client verifies their own $O(\log N)$ inclusion proof **without** learning any other client's identity (`account_id`), authentication nonce (`account_nonce`), blinding salt (`salt_hex`), or total balance (further obscured via deterministic balance sharding).
4. **Zero Key Exposure:** The attestation engine operates strictly on read-only liability snapshots and read-only reserve observations. It never holds, touches, derives, or emits private keys, API secrets, seed phrases, or signing payloads.

### 1.1 Exact Arithmetic, Scale & Clock Conventions

| Property | Contract | Rationale |
|---|---|---|
| Monetary & liability arithmetic | `decimal.Decimal` inside an explicit 50-digit `localcontext()` (`_WORK_PREC = 50`) | Zero binary `float` arithmetic anywhere in tree construction, sharding, reserve aggregation, or verification. Exact integer-precision additions/subtractions with `0` ULP drift across balances from $10^{-18}$ (1 wei) up to $10^{24}$ ($1 septillion). |
| Supported input scale | Finite values with `abs(adjusted()) <= 24` and fractional precision `<= 18` decimal places | Supports BTC satoshis ($10^{-8}$), `FundAdminLedger` picodollars ($10^{-12}$), and EVM wei ($10^{-18}$) losslessly while blocking memory-exhaustion exponents (e.g., `1E+1000000`). Rejects `bool`, `None`, `NaN`, `sNaN`, and `±Inf`. |
| Single-unit invariant | All liabilities and reserves inside one tree/certificate share one normalized uppercase `asset` (default `"USD"`) | Prevents nonsensical cross-unit summation (e.g., adding BTC units to USD balances). |
| Timestamps | Naive or aware UTC normalized to canonical ISO-8601 UTC (`YYYY-MM-DDTHH:MM:SSZ`) | Matches `docs/GROUND_TRUTH.md` UTC clock convention. |
| JSON serialization | Strict RFC 8259 (`json.dumps(..., allow_nan=False)`) | Zero `NaN`, `Infinity`, raw `Decimal`, or raw `datetime` objects in serialized dictionaries. |
| External I/O | None | Pure stdlib computation; zero network sockets, zero filesystem reads/writes, zero subprocesses. |

---

## 2. Canonical Encoding & Domain-Separated Hashing

### 2.1 Canonical Exact Decimal String (`canonical_decimal_str`)

In `decimal.Decimal`, numerically identical values can have distinct textual forms (`Decimal("100")`, `Decimal("100.00")`, `Decimal("1E+2")`, `Decimal("-0.00")`). To ensure that builder, verifier, and independent third-party implementations always hash the exact same byte sequence for mathematically equal quantities—while guaranteeing that even a `$0.00000001` ($10^{-8}$) or `$10^{-18}$` perturbation yields a distinct byte sequence—every `Decimal` value $x$ is mapped bijectively via $\text{canon}(x)$:

1. Reject non-finite values, `adjusted() > 24`, or fractional scale $> 18$.
2. Normalize negative zero (`-0`, `-0.00`) to `Decimal("0")`.
3. Render fixed-point non-scientific decimal string $s = \text{format}(x, \texttt{'f'})$.
4. If `.` is present in $s$, strip trailing `'0'` characters and a trailing `'.'`.

Examples:
- $\text{canon}(\text{Decimal}("100.00")) = \texttt{"100"}$
- $\text{canon}(\text{Decimal}("100.00000001")) = \texttt{"100.00000001"}$
- $\text{canon}(\text{Decimal}("-0.00")) = \texttt{"0"}$

### 2.2 Injection-Proof Length-Prefixed Domain Hashing

Naive string concatenation (`a || b`) is vulnerable to boundary ambiguity (`"ab" || "c" == "a" || "bc"`). Every cryptographic digest in this protocol uses **4-byte big-endian length-prefixed UTF-8 framing** over SHA-256:

$$H_{\text{dom}}(D;\; f_1, f_2, \dots, f_m) = \text{SHA-256}\!\left(\text{u32be}(|D|) \mathbin{\|} D \mathbin{\|} \text{u32be}(|f_1|) \mathbin{\|} f_1 \mathbin{\|} \cdots \mathbin{\|} \text{u32be}(|f_m|) \mathbin{\|} f_m\right)$$

where each string is UTF-8 encoded and $\text{u32be}(n)$ is the 4-byte unsigned big-endian byte length. Output is the lowercase 64-character hexadecimal digest.

### 2.3 Domain Separation Tags

Distinct protocol domains make cross-domain second-preimage attacks (such as substituting an internal node hash for a leaf hash or a padding leaf) computationally infeasible under SHA-256 collision resistance:

| Domain Constant | String Tag | Purpose |
|---|---|---|
| `DOMAIN_ACCOUNT` | `"APEX_ACCT_V1"` | Blinds raw `account_id` with per-shard `account_nonce` into `account_commitment`. |
| `DOMAIN_LEAF` | `"APEX_POS_LEAF_V1"` | Binds `(account_commitment, canon(balance), salt_hex)` into `leaf_hash`. |
| `DOMAIN_NODE` | `"APEX_POS_NODE_V1"` | Binds `(left_hash, canon(left_sum), right_hash, canon(right_sum))` into internal `node_hash`. |
| `DOMAIN_PAD` | `"APEX_POS_PAD_V1"` | Zero-balance padding leaves for non-power-of-two leaf counts. |
| `DOMAIN_RESERVE_ITEM` | `"APEX_RES_ITEM_V1"` | Per-venue read-only reserve snapshot commitment. |
| `DOMAIN_RESERVE_ROOT` | `"APEX_RES_ROOT_V1"` | Aggregate commitment over ordered `asset_reserves`. |
| `DOMAIN_CERTIFICATE` | `"APEX_SOLVENCY_CERT_V1"` | Tamper-evident `SolvencyCertificate` digest over all certificate fields. |
| `DOMAIN_PRF_NONCE` | `"APEX_PRF_NONCE_V1"` | Deterministic HMAC-SHA256 derivation of per-shard `account_nonce`. |
| `DOMAIN_PRF_SALT` | `"APEX_PRF_SALT_V1"` | Deterministic HMAC-SHA256 derivation of per-shard `salt_hex`. |
| `DOMAIN_PRF_PAD` | `"APEX_PRF_PAD_V1"` | Deterministic HMAC-SHA256 derivation of padding-leaf salt. |
| `DOMAIN_PRF_SPLIT` | `"APEX_PRF_SPLIT_V1"` | Deterministic HMAC-SHA256 derivation of balance-sharding weights. |
| `DOMAIN_PRF_PERM` | `"APEX_PRF_PERM_V1"` | Deterministic HMAC-SHA256 leaf permutation key. |

---

## 3. Maxwell Merkle-Sum Tree Protocol

### 3.1 Input Preconditions (Builder Side)

Given a non-empty sequence of `AccountLiability(account_id, balance, asset)` entries:

1. `len(liabilities) >= 1` (empty liability sets are rejected with `ValueError`).
2. Every `account_id` is a non-empty string (trimmed) and strictly unique across `liabilities` (duplicate unsplit IDs raise `ValueError`).
3. Every `balance` is finite and strictly non-negative: $b_i \ge 0$ (any $b_i < 0$ raises `ValueError` immediately).
4. Every entry shares the same uppercase `asset` denomination.

### 3.2 Account Commitment & Leaf Commitment

For account $i$ and shard $j \in \{0, \dots, k-1\}$ carrying exact shard balance $b_{i,j} \ge 0$, with independent 256-bit hex `account_nonce` $\nu_{i,j}$ and 256-bit hex blinding salt $r_{i,j}$:

$$\text{account\_commitment}_{i,j} = H_{\text{dom}}\!\left(\texttt{"APEX\_ACCT\_V1"};\; \text{account\_id}_i,\; \nu_{i,j}\right)$$

$$\text{leaf\_hash}_{i,j} = H_{\text{dom}}\!\left(\texttt{"APEX\_POS\_LEAF\_V1"};\; \text{account\_commitment}_{i,j},\; \text{canon}(b_{i,j}),\; r_{i,j}\right)$$

Because $\nu_{i,j}$ is independent per shard and kept confidential to account $i$, sibling proofs never expose $\text{account\_id}_i$ and cannot correlate multiple shards belonging to the same client.

### 3.3 Non-Power-of-Two Padding (Preventing Sum Doubling)

In standard Bitcoin Merkle trees, odd levels sometimes duplicate the trailing node. **Node duplication is strictly forbidden in a Merkle-Sum Tree**, because duplicating a node with balance $B > 0$ would falsely double its sum ($B + B = 2B$) and corrupt total liabilities.

Instead, let $L = \sum_i k_i \ge 1$ be the total number of real account/shard leaves:

- If $L = 1$: tree depth $d = 0$, padded leaf count $M = 1$. The root node is the single leaf itself (`root_hash = leaf_hash_0`, `root_sum = b_0`).
- If $L > 1$: tree depth $d = \lceil \log_2 L \rceil = (L - 1).\text{bit\_length}()$, padded leaf count $M = 2^d$.
- Append $M - L$ deterministic **zero-balance padding leaves** ($p = 0, \dots, M - L - 1$):
  $$\text{pad\_hash}_p = H_{\text{dom}}\!\left(\texttt{"APEX\_POS\_PAD\_V1"};\; \text{str}(p),\; \text{pad\_salt}_p\right), \qquad \text{pad\_sum}_p = 0$$
- When `shuffle_leaves = True` (default), all $M$ leaves (real + padding) are deterministically permuted by ascending `HMAC-SHA256(seed, "APEX_PRF_PERM_V1" || leaf_hash)` before building internal levels. Dispersing real shards and zero-balance padding leaves across the entire $2^d$ leaf array eliminates insertion-order leakage and improves sibling privacy.

### 3.4 Internal Node Construction & Non-Negativity Invariant

For each level $\ell = 0, \dots, d - 1$ (bottom-up), pair adjacent nodes $(2m, 2m + 1)$ into parent node $m$ at level $\ell + 1$:

1. **Strict non-negativity guard:** Verify $S_L \ge 0$ and $S_R \ge 0$ (raises `ValueError` otherwise).
2. **Exact sum conservation:**
   $$S_{\text{parent}} = S_L + S_R$$
3. **Cryptographic sum binding:**
   $$H_{\text{parent}} = H_{\text{dom}}\!\left(\texttt{"APEX\_POS\_NODE\_V1"};\; H_L,\; \text{canon}(S_L),\; H_R,\; \text{canon}(S_R)\right)$$

By induction over all $d$ levels and exact `Decimal` addition (with zero-balance padding leaves contributing `0`):

$$S_{\text{root}} = \sum_{i} \sum_{j=0}^{k_i - 1} b_{i,j} = \sum_{i} B_i = \text{total\_liabilities}$$

### 3.5 $O(\log N)$ Inclusion Proof & Independent Verification Algorithm

For each leaf shard of `account_id` positioned at `leaf_index` $\in [0, M)$, `generate_inclusion_proof` collects the $d = \lceil \log_2 L \rceil$ sibling tuples `MerkleSumProofStep(level, sibling_position, sibling_hash, sibling_sum)` along the path to the root. The proof contains **zero** other client IDs, nonces, or salts.

Given an untrusted `InclusionProof` $\pi$, `expected_root_hash` $R^*$, and `expected_total_liabilities` $T^*$, `verify_inclusion_proof` executes **all** of the following checks (returning `(False, reason)` on any violation):

1. Validate $R^*$ is a 64-char lowercase hex SHA-256 string and $T^*$ is a finite `Decimal` with $T^* \ge 0$.
2. Validate `pi.account_id`, `pi.account_nonce` (non-empty), `pi.salt_hex`, `pi.account_commitment`, `pi.leaf_hash`, `pi.root_hash` (valid 64-char lowercase hex), and `pi.shard_count >= 1`, `0 <= pi.shard_index < pi.shard_count`.
3. Parse `pi.balance` as finite `Decimal`; **reject if `pi.balance < 0`**.
4. Validate `pi.leaf_index` is an `int` (not `bool`) with $0 \le \text{leaf\_index} < 2^{|\pi.\text{steps}|}$ and `pi.tree_depth == len(pi.steps)`.
5. Recompute $\hat{c} = H_{\text{dom}}(\texttt{"APEX\_ACCT\_V1"};\; \text{account\_id},\; \text{account\_nonce})$ and verify constant-time equality $\hat{c} = \pi.\text{account\_commitment}$.
6. Recompute $\hat{h}_0 = H_{\text{dom}}(\texttt{"APEX\_POS\_LEAF\_V1"};\; \hat{c},\; \text{canon}(b),\; \text{salt\_hex})$ and verify constant-time equality $\hat{h}_0 = \pi.\text{leaf\_hash}$.
7. Initialize $(h, s) = (\hat{h}_0, b)$. For each step $\ell \in \{0, \dots, d-1\}$:
   - Verify `step.level == l`.
   - Verify `step.sibling_position` strictly equals `"right"` if `(leaf_index >> l) & 1 == 0` else `"left"` (prevents index/direction spoofing).
   - Verify `step.sibling_hash` is a valid 64-char lowercase hex digest.
   - Parse `step.sibling_sum` as finite `Decimal`; **reject immediately if `step.sibling_sum < 0`** (blocks negative-liability injection even against a rogue externally built root!).
   - Order $(H_L, S_L, H_R, S_R)$ according to `step.sibling_position`.
   - Update $s \leftarrow S_L + S_R$ and $h \leftarrow H_{\text{dom}}(\texttt{"APEX\_POS\_NODE\_V1"};\; H_L,\; \text{canon}(S_L),\; H_R,\; \text{canon}(S_R))$.
8. Verify:
   - $b \le s$ and $b \le T^*$ (exact path sum upper-bound invariant),
   - $s = T^*$ (exact root liability conservation),
   - `pi.total_liabilities == T*`,
   - constant-time equality `hmac.compare_digest(h, R*)` and `hmac.compare_digest(pi.root_hash, R*)`.

For split accounts ($k > 1$), `verify_account_inclusion_proofs` additionally verifies:
- Every shard proof passes `verify_inclusion_proof`,
- All proofs belong to `account_id`,
- All `leaf_index` values are **strictly distinct** (prevents presenting the same leaf twice to inflate apparent balance),
- `shard_index` covers $\{0, \dots, k - 1\}$ with `shard_count == k`,
- $\sum_{j=0}^{k-1} \pi_j.\text{balance} = \text{expected\_balance}$ identically.

---

## 4. Split-Balance & Privacy Blinding Algorithm

When `split_factor = k > 1`, an account with exact balance $B \ge 0$ is deterministically partitioned into $k$ non-negative shards $(b_0, \dots, b_{k-1})$ as follows:

1. Determine exact atomic grid scale $s = \max(8,\; \text{fractional\_digits}(B))$ (bounded by $s \le 18$), with quantum $q = 10^{-s}$ and exact non-negative integer units $U = \text{int}(B \cdot 10^s)$.
2. If $U = 0$, return $k$ zero shards `[0, ..., 0]`.
3. Derive $k$ strictly positive 64-bit deterministic weights from the master seed $K$:
   $$w_j = 1 + \text{u64be}\!\left(\text{HMAC-SHA256}(K,\; \texttt{"APEX\_PRF\_SPLIT\_V1"} \mathbin{\|} \text{account\_id} \mathbin{\|} j)_{[0:8]}\right), \qquad W = \sum_{j=0}^{k-1} w_j$$
4. Assign exact integer units:
   $$u_j = \left\lfloor \frac{U \cdot w_j}{W} \right\rfloor \quad (0 \le j \le k - 2), \qquad u_{k-1} = U - \sum_{j=0}^{k-2} u_j$$
5. Convert back to exact `Decimal`: $b_j = u_j \cdot q$.

**Exact Conservation Proof:** Since $w_j \ge 1$ and $\sum_{j=0}^{k-2} w_j = W - w_{k-1} < W$, we have $\sum_{j=0}^{k-2} \lfloor U w_j / W \rfloor \le U (W - w_{k-1}) / W < U$ whenever $U > 0$, hence $u_j \ge 0$ for all $j$ and $\sum_{j=0}^{k-1} u_j = U$ identically. Therefore:
$$\sum_{j=0}^{k-1} b_j = q \cdot \sum_{j=0}^{k-1} u_j = q \cdot U = B$$
with **zero** rounding residual for every valid `Decimal` balance $B$.

---

## 5. Asset-vs-Liability Solvency Certificate Protocol

### 5.1 Asset Reserve Commitments (`AssetReserveAttestation`)

Each read-only reserve observation records `(venue, wallet_or_account_ref, balance, asset, snapshot_utc, proof_method, block_or_seq)` with $a_r \ge 0$. Individual reserve records are hashed under `APEX_RES_ITEM_V1` and aggregated in deterministic order under `APEX_RES_ROOT_V1`:

$$A_{\text{total}} = \sum_{r=1}^{R} a_r, \qquad H_{\text{res}} = H_{\text{dom}}\!\left(\texttt{"APEX\_RES\_ROOT\_V1"};\; h_{\text{res},1}, \dots, h_{\text{res},R}\right)$$

### 5.2 Solvency Equations, Conservative Ratio & Verdicts

Given liability root $(H_{\text{liab}}, T_{\text{liab}})$ and reserve commitment $(H_{\text{res}}, A_{\text{total}})$:

$$\text{surplus\_usd} = A_{\text{total}} - T_{\text{liab}}$$

$$\text{reserve\_ratio} = \begin{cases} \left\lfloor \dfrac{A_{\text{total}}}{T_{\text{liab}}} \right\rfloor_{10^{-12}} & \text{if } T_{\text{liab}} > 0 \\[8pt] \texttt{None} & \text{if } T_{\text{liab}} = 0 \end{cases}$$

**Conservative Rounding Guarantee:** Solvency is decided strictly by exact comparison $A_{\text{total}} \ge T_{\text{liab}}$ (equivalently $\text{surplus\_usd} \ge 0$), and `reserve_ratio` is quantized using `ROUND_DOWN` to 12 decimal places. Consequently, an under-collateralized fund ($A_{\text{total}} < T_{\text{liab}}$) can **never** round up to `reserve_ratio == 1.000000000000`.

| Verdict Constant | Condition |
|---|---|
| `SOLVENT_VERIFIED` | Certificate digest, reserve root, exact totals, non-negativity guards, zero-secret audit, optional replay challenge/timestamp, and all provided `sample_proofs` pass AND $A_{\text{total}} \ge T_{\text{liab}}$. |
| `INSOLVENT_DEFICIT` | Certificate integrity, non-negativity guards, zero-secret audit, and all provided `sample_proofs` pass, BUT $A_{\text{total}} < T_{\text{liab}}$ ($\text{surplus\_usd} < 0$). |
| `TAMPERED_INVALID` | Any digest mismatch, negative balance/sum, total mismatch, verdict tampering, replay nonce/timestamp mismatch, failed inclusion proof, duplicate conflicting leaf index, or secret/cross-client privacy leak. |

### 5.3 Replay Resistance & Certificate Digest

Every `SolvencyCertificate` binds `as_of_utc` and a fresh `challenge_nonce` (verifier-chosen or CSPRNG 256-bit hex) together with all commitment roots, exact totals, counts, `surplus_usd`, `reserve_ratio`, and `verdict` into `certificate_digest` via `H_dom("APEX_SOLVENCY_CERT_V1", ...)`. Replaying a historical certificate against a new `expected_challenge_nonce` or tampering with any field causes immediate `TAMPERED_INVALID` rejection.

### 5.4 Zero-Secret & Cross-Client Privacy Audit

`verify_solvency_certificate` audits:
1. All certificate metadata fields and reserve descriptions for forbidden private-key / credential patterns (PEM private key headers, `xprv`/`tprv`, `nsec1`, `sk_live_`, `sk_test_`, `PRIVATE_KEY`, `API_SECRET`, `MNEMONIC`, `SEED_PHRASE`, etc.).
2. When `sample_proofs` are supplied:
   - Neither `account_id` (for non-trivial IDs) nor `account_nonce` nor `salt_hex` from any proof appears inside the serialized `SolvencyCertificate`.
   - Cross-client isolation: for every pair of distinct accounts $(A, B)$ in `sample_proofs`, $A$'s serialized proof JSON contains zero occurrences of $B$'s `account_nonce`, `salt_hex`, or `account_id`.

### 5.5 Interoperability with `FundAdminLedger`

`liabilities_from_fund_statements(statements_dict, ...)` converts the JSON-safe output of `FundAdminLedger.lp_statements()` (`apex/fund/fund_admin_accounting.py`) directly into `List[AccountLiability]` without importing `fund_admin_accounting`. Including accrued GP fees as a separate liability account preserves exact balance-sheet conservation:
$$\sum_{i \in \text{LPs}} \text{LP\_Net\_Capital}_i + \text{Accrued\_Fees} = \text{Gross\_Fund\_NAV} = T_{\text{liab}}$$

---

## 6. Adversarial Threat Model & Defenses

| Attack Vector | Mechanism | Defense in `zk_solvency_attestor` |
|---|---|---|
| Negative-liability offset (`-$1M` ghost account) | Offset deficit to inflate reserve ratio | Rejected in `AccountLiability`, `build_merkle_sum_tree`, `compute_leaf_hash`, `compute_node_hash`, AND independently at every level of `verify_inclusion_proof`. |
| Balance inflation/deflation by `$0.00000001` | Slightly alter user's stated claim or offset sibling | Exact `Decimal` canonicalization + SHA-256 leaf & internal sum binding breaks root hash immediately. |
| Single sibling hash or sum tampering | Forge or alter any intermediate path step | `verify_inclusion_proof` recomputes root hash and root sum end-to-end and checks `hmac.compare_digest`. |
| Left/right sibling swap or index spoofing | Reorder siblings or reuse one leaf under two indices | `step.sibling_position` is strictly checked against bit $\ell$ of `leaf_index`, and `H_dom("APEX_POS_NODE_V1", ...)` is non-commutative. |
| Duplicate shard replay | Present the same shard leaf twice to double-count | `verify_account_inclusion_proofs` enforces distinct `leaf_index` values and complete `0..k-1` shard indices. |
| Second-preimage leaf/node confusion | Substitute internal node hash as leaf or padding node | Distinct length-prefixed domain tags (`APEX_POS_LEAF_V1` vs `APEX_POS_NODE_V1` vs `APEX_POS_PAD_V1`). |
| Under-collateralized reserves (`$999,999` vs `$1,000,000`) | Publish deficit reserves or lie about verdict | Emits `INSOLVENT_DEFICIT` with exact `surplus_usd = "-1.00"`; altering verdict breaks `certificate_digest` (`TAMPERED_INVALID`). |
| Historical certificate replay | Resubmit yesterday's solvent certificate today | `challenge_nonce` and `as_of_utc` are bound in `certificate_digest` and checked against verifier expectation. |
| Client identity or salt leakage | Inspect Alice's proof JSON for Bob's metadata | Proofs contain only salted sibling hashes & sums; `account_commitment` hides raw IDs; audited by `verify_solvency_certificate`. |
| Non-finite / NaN / Inf injection | Break JSON or bypass `>= 0` comparisons | Strict finite `Decimal` parser rejects `NaN`/`Inf`/`bool` everywhere; all outputs pass `json.dumps(..., allow_nan=False)`. |
