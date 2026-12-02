# ApexLiveBridgeEA: IC Markets MetaTrader 5 live bridge (owner setup)

`ApexLiveBridgeEA.mq5` is the MetaTrader 5 side of `Mt5BridgeTransport` in
`apex/live/deribit_mt5_pred_transports.py`. The transport writes one command file per order; the EA checks it, sends it to
IC Markets with `OrderSend`, and writes the result back. Files are the only link between the two: the EA has no
`WebRequest`, no sockets, no DLL imports and no credentials.

**It ships disarmed.** With the default `InpLiveArmed = false` every opening is refused (`EA_DISARMED`). Only the owner
changes that, in the EA's properties on the chart. Closing risk is never blocked: `reduce_only` commands go through while
disarmed, during `GLOBAL_HALT`, outside the spread and daily-loss limits and above the lot cap.

Arming the EA, sending real-money orders and changing these limits need the owner's explicit approval (AGENTS.md).
Nothing in APEX sends commands to this bridge yet: no live entry point imports the transport, and wiring it into
`apex/live/mt5_gold_fx_exec.py` is a separate Lane B change with owner sign-off.

## What the EA checks

| Step | Rule | Refusal |
|---|---|---|
| File name | `inbox/<comment>.json`, comment 1..24 of `[A-Za-z0-9_-]` | moved to `quarantine/`, never read |
| Already handled | `outbox/<comment>.json` exists, or the `journal/` marker says it was sent | never sent again; ack rebuilt from the venue |
| Integrity | printable ASCII, at most 4096 bytes, SHA-256 of the exact bytes (`CryptEncode(CRYPT_HASH_SHA256)`) | `SHA256_MISMATCH`, `BAD_COMMAND_JSON`, `BAD_COMMAND_SIZE` |
| Shape | the transport's key order and types, schema `apex.mt5.bridge.cmd.v1`, comment = `mt5_comment(cloid)` | `BAD_COMMAND_*`, `COMMENT_*_MISMATCH` |
| Idempotency | the comment in open positions, working orders, history deals and orders (30 days) | ack `ALREADY_EXECUTED`, nothing sent |
| Expiry | openings must carry `expires_ms` and be unexpired on this PC's clock; reductions carry none | `COMMAND_EXPIRED`, `COMMAND_EXPIRY_MISSING` |
| Openings | armed, no `GLOBAL_HALT`, not a contest account (`InpRequireRealAccount`: REAL only), symbol in `InpAllowedSymbols`, spread, USD daily loss, lot step / broker minimum / `InpMaxLotPerOrder` / broker maximum, protective SL (BUY: SL below bid, SELL: SL above ask, outside the stops level), TP on the far side, `OrderCheck` | `EA_DISARMED`, `GLOBAL_HALT`, `ACCOUNT_CONTEST_REFUSED`, ... |
| Reductions, hedging account | names an open `position_ticket` on this symbol, closes from the opposite side, at most that ticket's volume | `REDUCE_ONLY_POSITION_NOT_FOUND`, `REDUCE_ONLY_WRONG_SIDE` |
| Reductions, netting account | the symbol's net position must exist and be on the other side; volume clamped to it, so it can never flip | `REDUCE_ONLY_WOULD_OPEN_OR_FLIP` |

Every file the EA writes (`heartbeat.json`, the ack, the journal marker) is written as `<name>.ea.tmp` and then moved over
the target with `FileMove(..., FILE_REWRITE | FILE_COMMON)`. The ack is written before the inbox command is deleted, and
the journal marker is written before `OrderSend`. A crash between the two is reconciled by comment on restart.

## 1. Check the file before installing it

From the repository root:

```powershell
python -m apex.live.mt5_ea_verifier
```

It prints `"ok": true`, every safety check, and the file's `sha256`. Do not install a copy whose report is not all `true`.

## 2. Install and compile

1. In the IC Markets MetaTrader 5 terminal: **File > Open Data Folder**. Open `MQL5\Experts` and create a folder `APEX`.
2. Copy `apex/live/mt5_ea/ApexLiveBridgeEA.mq5` into `MQL5\Experts\APEX`.
3. Open it in **MetaEditor** (F4 from the terminal) and press **Compile** (F7). The log must end with
   `0 errors, 0 warnings`. Anything else: stop and report it.
4. In the terminal: **Tools > Options > Expert Advisors**, tick **Allow algorithmic trading**. Leave
   **Allow WebRequest for listed URL** unticked (the EA never uses it). Make sure the **Algo Trading** button in the
   toolbar is on.

## 3. Attach to an XAUUSD chart, disarmed

1. Open an **XAUUSD** chart (any timeframe). Drag `APEX\ApexLiveBridgeEA` from the Navigator onto it.
2. **Common** tab: tick **Allow Algo Trading**.
3. **Inputs** tab: keep the defaults for this first start:

| Input | Default | Meaning |
|---|---|---|
| `InpBridgeSubdir` | `apex_mt5_bridge` | bridge folder in the terminal's common folder |
| `InpLiveArmed` | `false` | owner only: `true` lets openings through |
| `InpRequireRealAccount` | `false` | `true`: openings only on an `ACCOUNT_TRADE_MODE_REAL` account (contest accounts are always refused) |
| `InpMaxLotPerOrder` | `0.01` | opening lot cap per order (micro canary) |
| `InpMaxSpreadPoints` | `50.0` | openings refused above this spread |
| `InpMaxDailyLossUsd` | `100.0` | openings stop once today's realized + floating P&L reaches -100 USD |
| `InpAllowedSymbols` | `XAUUSD,EURUSD,GBPUSD,USDJPY` | openings only on these |
| `InpTimerMs` | `250` | heartbeat and inbox period |
| `InpDeviationPoints` | `20` | max slippage for openings |
| `InpMagicNumber` | `530001` | magic on every order the EA sends |

4. The **Experts** log shows `APEX bridge: started on apex_mt5_bridge (REAL / HEDGING), armed=false, ...` and the
   common folder path. One EA per bridge folder: a second copy refuses to start (`ea.lock`).

## 4. Read the heartbeat

Open `%APPDATA%\MetaQuotes\Terminal\Common\Files\apex_mt5_bridge\heartbeat.json`. It is rewritten every 250 ms and must show:

* `trade_mode` `"REAL"`, `margin_mode` `"HEDGING"` or `"NETTING"`, `currency` `"USD"`, `live_armed` `false`, `global_halt` `false`;
* `account_login_masked` with only the last three digits of the login;
* `symbol_specs.XAUUSD`, read live from IC Markets: `point` `0.01`, `digits` `2`, `volume_min` `0.01`, `volume_step` `0.01`,
  `volume_max`, `stops_level`, `spread_points`, `bid`, `ask`. Check EURUSD / GBPUSD (`digits` 5) and USDJPY (`digits` 3)
  against `MT5_SYMBOL_SPECS` in the transport; any difference must be fixed there before arming.

From Python (reading only, nothing is sent):

```python
from apex.live.deribit_mt5_pred_transports import Mt5BridgeTransport
t = Mt5BridgeTransport(bridge_dir=r"C:\Users\<you>\AppData\Roaming\MetaQuotes\Terminal\Common\Files\apex_mt5_bridge",
                       allow_network=True, require_demo_account=False, hedging_account=True)   # NETTING account: False
print(t.heartbeat_age_ms(), t.heartbeat()["trade_mode"], t.heartbeat()["symbol_specs"]["XAUUSD"])
```

`heartbeat_age_ms()` must stay under 5000. When the EA stops it deletes `heartbeat.json`, so the transport refuses
openings at once.

## 5. GLOBAL_HALT drill (before arming)

1. Create an empty file named exactly `GLOBAL_HALT` (no extension) in `Common\Files\apex_mt5_bridge`.
   (`GLOBAL_HALT.txt` and a folder named `GLOBAL_HALT` also count.)
2. Within one timer cycle `heartbeat.json` shows `"global_halt":true`. Pending orders with magic 530001 are cancelled;
   every opening is refused with `GLOBAL_HALT`; reductions still go.
3. Delete the file: `global_halt` returns to `false`.

## 6. Real-money micro canary (owner only)

1. EA properties > **Inputs**: `InpLiveArmed = true`, `InpRequireRealAccount = true`, keep `InpMaxLotPerOrder = 0.01`.
2. Python side, same session: the owner sets `APEX_MT5_BRIDGE_ARMED=1` and builds the transport with
   `require_demo_account=False` (the transport ships demo-only: without it a REAL heartbeat refuses every opening with
   `MT5_OWNER_POLICY_DEMO_ONLY`). `hedging_account` must match the heartbeat's `margin_mode`.
3. One 0.01-lot XAUUSD opening with a protective stop below the bid:

```python
from decimal import Decimal
ack = t.send({"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": "BUY", "volume": Decimal("0.01"),
              "sl": Decimal("<bid minus your stop distance, 2 decimals>"), "cloid": "<rail cloid>", "reduce_only": False})
print(ack)                      # {"accepted": True, "status": "queued", ...}
print(t.lookup("<rail cloid>"))  # status "filled", filled_amount Decimal("0.01"), position_ticket
```

4. In MT5 **Toolbox > Trade**: one 0.01 XAUUSD position, comment = the cloid's 24-character comment, magic 530001,
   stop loss set. `outbox/<comment>.json` holds the same ticket.
5. Close it with a reduction naming that ticket (on a netting account the ticket is optional):

```python
t.send({"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": "SELL", "volume": Decimal("0.01"),
        "cloid": "<new rail cloid>", "reduce_only": True, "position_ticket": <position_ticket from the ack>})
```

   The ack shows `filled`; the position is gone.
6. Set `InpLiveArmed = false` again until the rail is wired in and approved.

## 7. Emergency stop

* `GLOBAL_HALT` file: no new risk, own pending orders cancelled, reductions still flow.
* To flatten: reduce-only commands for every position (`Mt5GoldFxRail.flatten`), or close them by hand in MT5.
* Removing the EA from the chart, or switching **Algo Trading** off, stops everything; the heartbeat file is deleted.

## Ack fields (`outbox/<comment>.json`)

`comment`, `retcode` (0 = the EA never sent it), `status` (`filled`, `partially_filled`, `placed`, `rejected`,
`unknown`, `cancelled`, `expired`), `reason` (one code from the table above, or `OK`), `volume_filled` (exact text),
`order`, `deal`, `position_ticket`, plus `cloid`, `price`, `symbol`, `side`, `reduce_only`, `idempotent`, `ts_ms`.
`unknown` means `OrderSend` gave no definite answer and the comment was not found yet: it is never resent, and the EA
upgrades the ack once the deal appears in history.

## Known limits

* MT5 has no reduce-only flag. The EA checks the position immediately before sending and names its ticket, so the
  server refuses a close of a position that has meanwhile closed; a stop that fires in the same instant is the residual
  case, and the netting clamp still caps the volume at what was open.
* `FileFlush` hands the bytes to Windows; it is not an fsync.
* `TimeGMT()` has one-second resolution; an opening is treated as expired from the start of the second it expires in.
* The daily loss limit counts the whole account in USD; on an account in another currency every opening is refused
  (`ACCOUNT_CURRENCY_NOT_USD`).
