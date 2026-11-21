# The Rust core (rust/apex-core)

APEX is Python. A few parts are better in a systems language: exact fixed-point arithmetic, replaying tape fast and the same way every time, the hot loops of the maker studies, and a matching engine that must never round, race or read a clock. These live in one Rust crate, `rust/apex-core`. maturin builds it into a Python module, `apex_core`. `apex/core_bridge.py` is its only caller.

The module is optional. Without it, every bridge function runs the Python it replaces. `APEX_RUST_CORE=0` forces the Python even when the module is built. Nothing in it sends an order, holds a key or opens a connection.

## Layout

| Rust module | What it is | Python original |
|---|---|---|
| `fixed.rs` | `Price` and `Qty`: i64 in units of 10^-8, plus `Dec`, an exact decimal used for rounding | none |
| `hl.rs` | Hyperliquid tick, lot and $10 minimum-notional rules | ccxt 4.5 `hyperliquid.price_to_precision` / `amount_to_precision` |
| `book.rs` | L2 book from snapshots and deltas, with sequence marks and a state hash | none |
| `tape.rs` | replay of `data/hl/tape/book` hours into one book per coin | `hl_recorder.py` writes the format |
| `pynum.rs` | Python and numpy float arithmetic, reproduced exactly | numpy pairwise sum, `round`, `min`/`max`, libm calls |
| `flow_mm.rs` | `flow_mm.simulate` and `flow_mm._depth_imbalance` (HL_EDGE 97; xyz_mm 102 uses the same code) | `apex/flow_mm.py` |
| `maker_exec.rs` | `maker_exec.simulate`, the queue-position model (policies A to D) | `apex/maker_exec.py` |
| `engine.rs` | matching-engine prototype for Intafaced's exchange | none |
| `py.rs` | the PyO3 module (cargo feature `python`) | |
| `main.rs` | `apex-core book <hours>` and `apex-core engine <spec> <log>`, to compare hashes between machines | |

## Invariants

**Rounding (`hl.rs`).**
- No `szDecimals` or `MAX_DECIMALS` appears in `apex/`. Every order path calls ccxt, so this module copies ccxt's arithmetic, and the tests compare it with ccxt itself.
- A price is rounded to max(5, its integer digits) significant figures, halves away from zero. That result is then rounded to `6 - szDecimals` decimals for perps or `8 - szDecimals` for spot. These are two rounding steps, as ccxt does them, so 0.0123449 becomes 0.01235.
- A size is rounded to `szDecimals` places, halves away from zero. A reduce-only size is cut toward zero instead, so it never grows. `reduce_only_size` also caps the size at the position.
- The minimum notional is checked exactly, in i128.
- Property tests (proptest):
  - rounding is idempotent;
  - every rounded price passes the venue's own validity rule;
  - a reduce-only size never increases.
- Floats are read through their shortest round-trip digits, with ties to even, as Python's `repr` reads them. Rust's own shortest form breaks some ties the other way.

**Book (`book.rs`, `tape.rs`).**
- **Strict feeds** carry a sequence number that must be the previous one plus 1. A gap makes the book invalid: later deltas are dropped and counted until the next snapshot.
- **The APEX tape has no sequence numbers and no deltas.** It holds a 20-level snapshot per coin every 10 s. Time is its sequence:
  - a time that does not rise is marked `out_of_order` or `duplicate`, and dropped;
  - a silence of more than 30 s is marked `gap`;
  - a message with missing or repeated level numbers, or a value that does not parse, is marked `malformed`.
- A mark is never passed over silently.
- `diff()` gives the deltas between two books. The engine's own level events feed a Strict book, and the property tests rebuild the engine's depth from them.
- The state hash is SHA-256 over a fixed binary layout of integers. It covers the levels, the sequence position, the counters, every mark and a rolling hash of everything applied. The same file gives the same hash on every machine. How the file was split into gzip members does not change it.

**Fill kernels (`flow_mm.rs`, `maker_exec.rs`).**
- These are registered research rules, so the port keeps the Python's floats, in the Python's order. The tests compare results bit for bit and fill by fill. What the port reproduces:
  - numpy's pairwise sum;
  - the C library's `pow`, `log` and `log10`, made opaque with `black_box` so the compiler cannot rewrite them;
  - `round(x, 10)` ties to even;
  - Python's `min`/`max` with NaN;
  - numpy scalar overflow, which gives inf instead of raising;
  - one more detail: Python 3.12+'s `sum()` compensates for rounding on exact floats but not on `np.float64`. So the maker kernel reports which part values are numpy scalars in the Python, and the bridge passes them to `maker_exec._row` with those types.
- Wherever the Python would raise, the kernel refuses. The bridge then restores the random generator's state and runs the Python, which raises as it always has.
- The random control's coin flips are drawn by numpy in the bridge, so both versions draw exactly the same.

**Matching engine (`engine.rs`).**
- **Single writer.** A command whose `seq` is not the previous one plus 1 is refused and changes nothing.
- **Integers only.** Units are 10^-8 and fees are parts per million. There is no wall clock: time priority is arrival order in the log. A test checks the source for `f64`, `f32`, `SystemTime`, `Instant` and `HashMap`.
- **Order types:**
  - Limit;
  - Market, which never rests and, for a buy, spends only what the account has;
  - IOC;
  - FOK, whose fillability is decided before anything changes, matching exactly as it will;
  - Post-Only, which is refused if it would take.
- **Self-trade prevention**, chosen per order:
  - `cancel_resting` cancels our own resting order and keeps matching;
  - `cancel_aggressing` cancels the rest of the incoming order.
- **Ingress checks:** tick, lot, minimum and maximum size, price range. `tick * lot` must be a multiple of 10^8, so every notional is an exact integer.
- **Balances.**
  - A buy locks its notional at the limit plus the larger fee.
  - A sell locks its size.
  - Fees are in the quote asset and rounded down, at most one unit per fill in the trader's favour. Rounding down is what keeps a lock always sufficient: floor is superadditive.
- **Idempotency.** An order's `(account, client_id)` and a transfer's `(account, transfer_id)` are remembered with their result. A repeat returns that result and leaves the state hash unchanged.
- **Audit mode** (`with_audit(true)`) checks after every event:
  - per asset, the sum of balances plus fees equals deposits minus withdrawals;
  - no balance is negative;
  - each account's locked balance equals what its open orders hold;
  - every order holds at least its lock;
  - the book is not crossed;
  - the queues agree with the open orders.
- **Property tests** run 300 random streams of up to 250 commands each. Every stream mixes order types, self-trades, duplicates, cancels, bad ticks and bad lots, and withdrawals that cannot be paid. A further 20,000-command seeded stream must trade more than 1,000 times and replay to the same hash.

## Speed (one synthetic coin-day, this cloud shell, Python 3.13)

The day is 17,214 decisions, 172,800 trades and 345,600 book rows.

| | Python | Rust (including the array transfer) |
|---|---|---|
| `flow_mm.simulate`, 4 variants | 0.94 to 1.19 s | 0.027 to 0.037 s (about 30x) |
| `flow_mm._depth_imbalance` | 11.6 to 12.2 s | 0.017 s (about 700x) |
| `maker_exec.simulate`, 800 order-policies | 1.55 s | 0.53 s (the report row, still Python, dominates) |

In xyz_mm, most of each coin-day goes to `_depth_imbalance`, which `snapshots()` calls, and not to the fill loop. Both are wired through the bridge (docs/pending/rust_wiring.md). Reading the tape files is still pandas. The end-to-end time on the PC's real tape has not been measured.

## Building

On the PC, queue the research job `rust_build` (`python -m apex.rust_build`). It does the following, and writes `reports/rust_build.json`:
1. finds cargo on PATH or in `~/.cargo/bin`;
2. checks that rustc is at least 1.80;
3. on the MSVC toolchain, asks Visual Studio's `vswhere` for the C++ build tools, and says what to install if they are missing;
4. runs `cargo build --release`;
5. installs maturin with pip if it is missing;
6. runs `maturin build --release`;
7. pip-installs the wheel into the user site, or into the virtual environment if one is active;
8. checks that the module imports;
9. runs `python -m apex.core_bridge bench` and passes only if the Rust results are identical to the Python ones on that machine.

The first build downloads the crates from crates.io, so the PC needs a network connection then.

By hand, from `rust/apex-core`:
- `cargo test` runs the unit and property tests and needs no Python;
- `maturin build --release` builds the wheel into `target/wheels`;
- `python -m apex.core_bridge` shows whether the module is built and in use.

Linux check (cloud shell, 2026-11-21):
- `cargo test`: 31 passed;
- `maturin build --release` built `apex_core-0.1.0-cp313-cp313-manylinux_2_34_x86_64.whl`;
- `python -m apex.rust_build` ran every step and reported `identical: 1.0`;
- tests/test_core_bridge.py: 22 passed with the module, and 7 passed with 15 skipped under `APEX_RUST_CORE=0`.

## Not verified

- **Windows float parity.** Inside the Python process, the kernels call the same C runtime (ucrt) as Python and numpy, so the results should match there too. `rust_build` refuses to pass until the bench says they are identical on the PC.
- **The real tape.** The replay and the kernels have run only on synthetic tape. Compacted parquet hours go through `tape_io.csv_bytes`.
- **A `maker_exec` limit.** Book rows that repeat a (time, side, level) fall back to the Python, because the Python's unstable sort decides their order.
- **The engine is a prototype.** It runs one market, holds no persistence or snapshots, and has no fee rebates. Client ids are remembered for the engine's lifetime.
