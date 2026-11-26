# Venue tape collectors (server use)

`scripts/collect_venue_tape.py` records public books and trades, with no keys and no orders, from:
- Hyperliquid;
- Binance spot and USDⓈ-M futures;
- Bybit (linear, spot);
- OKX.

Parsing, the record schema and the site guard are in `apex/strategies/production_rescore/venue_tape.py`. They are unit-tested offline in `tests/test_venue_tape.py` on fixture frames in `tests/fixtures/venue_tape/` (see that folder's README for their provenance).

**Never run against a blocked host from the PC.**

**Live checks so far, 2026-11-26:**
- **Hyperliquid, from the PC (allowed), one minute on BTC.** 522 records in 2 hourly files; 0 reconnects, 0 sequence gaps, 0 backwards.
- **Hyperliquid delivery delay.** Receipt minus block time was ~313 ms. This is a diagnostic only: it subtracts the receipt wall clock from the venue clock, which is the delay the PC study had to remove.
- **Bybit, from the PC: refused with exit 2** before any socket was opened.

The other venues' parsers are tested on fixtures only.

## Site rule

| Venue key | From the PC | On a server |
|---|---|---|
| `hyperliquid` | allowed | allowed |
| `binance_spot` (WS port 9443 does not connect from the PC), `binance_usdm`, `bybit_linear`, `bybit_spot`, `okx` | **refused** (exit 2) | allowed with `APEX_TAPE_SITE=server` |

Any `HTTP(S)_PROXY` / `ALL_PROXY` variable is refused on every site. Sockets and REST probes are opened with proxies disabled.

## What it records

The collector writes one JSON object per line to `data/tape/<venue>/<YYYYMMDD>/<HH>.jsonl`. That path is gitignored, and the hour is the UTC receipt hour.

| Field | Meaning |
|---|---|
| `v`, `ch`, `sym` | venue, `bbo`/`book`/`trade`/`clock`, symbol |
| `ex_ms` | venue event time. `None` on Binance spot `bookTicker`, which carries no timestamp: use `depth@100ms` (`E`) or `aggTrade` (`E`, `T`) for venue time. |
| `ex2_ms` | second venue time when sent: Binance futures `T`, Bybit `cts` (matching engine), trade time |
| `seq`, `kind` | update id / sequence; `snapshot` or `delta` |
| `b`, `a`, `t` | levels and trades **as the venue's strings** (venue precision kept) |
| `rx_ns`, `rx_wall_ms` | collector monotonic receipt clock; wall clock only for file joins |
| `gap` | `SeqTracker` verdict: `ok` / `start` / `gap` / `backwards` / `unsequenced` |
| `ch = clock` rows | REST server-time probes every 15 s: `ex_ms`, `send_ns`, `rx_ns`. They give the venue-vs-collector offset (midpoint method, as in E). |

Clock rule (GROUND_TRUTH): `ex_ms` and `rx_ns` are never subtracted without the probe offset, and venue clocks are never mixed with each other.

## Channels

| Venue | Channels |
|---|---|
| Hyperliquid | `l2Book`, `bbo`, `trades` |
| Binance spot | `@bookTicker`, `@depth@100ms`, `@aggTrade` |
| Binance USDⓈ-M | `@bookTicker`, `@depth5@100ms`, `@aggTrade`. **Re-check the 2026 fstream URL change** (`/public`, `/market`) before the first run; `VENUES` in `venue_tape.py` holds the URL. |
| Bybit | `orderbook.1`, `orderbook.50`, `publicTrade` (10 args per subscribe) |
| OKX | `bbo-tbt`, `books5`, `trades` |

## Running on a server

```bash
export APEX_TAPE_SITE=server
python scripts/collect_venue_tape.py --venue binance_usdm --symbols BTCUSDT ETHUSDT SOLUSDT HYPEUSDT ZECUSDT --hours 24
python scripts/collect_venue_tape.py --venue bybit_linear --symbols BTCUSDT ETHUSDT SOLUSDT --hours 24
python scripts/collect_venue_tape.py --venue okx --symbols BTC-USDT-SWAP ETH-USDT-SWAP BTC-USDT --hours 24
python scripts/collect_venue_tape.py --venue hyperliquid --symbols BTC ETH SOL HYPE ZEC --hours 24
```

Add `--keep-raw` on the first run so the recorded frames can replace the documentation-derived fixtures. Each venue runs as its own process: sharing one IP's WS budgets (ARCHITECTURE §4) is the only interaction.

## Measurements it enables (RESCORE §6)

1. **π_HL:** HL `bbo`/`l2Book` `time` against receipt, from the own node and from the public API.
2. **The E study on venue time**, using Binance futures `bookTicker` `E`/`T` and Bybit/OKX books.
3. **Bybit and OKX funding history.** Add the venues' public funding endpoints to the D runner on the server.
4. **AZ placement:** clock-probe round trips from instances in each Tokyo AZ.
5. **Maker fill rates:** trade prints through resting price levels.
