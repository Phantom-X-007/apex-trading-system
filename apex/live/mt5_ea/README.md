# ApexLiveBridgeEA: IC Markets MetaTrader 5 live bridge (owner setup)

`ApexLiveBridgeEA.mq5` is the MetaTrader 5 side of `Mt5BridgeTransport` in
`apex/live/deribit_mt5_pred_transports.py`. The transport writes one command file per order; the EA checks it, sends it to
IC Markets with `OrderSend`, and writes the result back. Files are the only link between the two: the EA has no
`WebRequest`, no sockets, no notifications, no DLL imports and no credentials.

**It ships disarmed.** With the default `InpLiveArmed = false` every opening is refused (`EA_DISARMED`). Only the owner
changes that, in the EA's properties on the chart. Closing risk is never blocked: `reduce_only` commands go through while
disarmed, during `GLOBAL_HALT`, outside the spread and daily-loss limits and above the lot cap, and every reduction in the
inbox runs before any opening.

Arming the EA, sending real-money orders and changing these limits need the owner's explicit approval (AGENTS.md).
Nothing in APEX sends commands to this bridge yet: no live entry point imports the transport, and wiring it into
`apex/live/mt5_gold_fx_exec.py` is a separate Lane B change with owner sign-off.

**Use a HEDGING account.** On a hedging account a close names its position ticket and the server refuses it if that
position is gone. A netting server may ignore the ticket: if a stop loss closes the position in the instant between the
EA's last check and its send, the close can open a position the other way. On a netting account, never close the same
symbol from anywhere else (by hand, another EA) while the bridge runs.

## What the EA checks

| Step | Rule | Refusal |
|---|---|---|
| File name | `inbox/<comment>.json`, comment 1..24 of `[A-Za-z0-9_-]`, extension exactly lower-case `.json` | moved to `quarantine/` (`X.JSON` included), never read |
| Order of work | every `reduce_only` command first; openings only once no reduction (and no unreadable command) is waiting; at most 16 openings per tick, and a file that cannot be read yet does not use up that budget | - |
| Already handled | `outbox/<comment>.json` exists, or `journal/<comment>.json` says it was sent | never sent again; ack rebuilt from the venue |
| Integrity | printable ASCII, at most 4096 bytes, SHA-256 of the exact bytes (`CryptEncode(CRYPT_HASH_SHA256)`) | `SHA256_MISMATCH`, `BAD_COMMAND_JSON`, `BAD_COMMAND_SIZE` |
| Shape | the transport's key order and types, schema `apex.mt5.bridge.cmd.v1`, comment = `mt5_comment(cloid)` | `BAD_COMMAND_*`, `COMMENT_*_MISMATCH` |
| Idempotency | the history order that carried the comment and only that order's deals (a stop-loss close whose comment the server rewrote is never added), then open positions and working orders (30 days of history) | ack `ALREADY_EXECUTED`, nothing sent |
| Expiry | openings must carry `expires_ms` and be unexpired on this PC's clock; reductions carry none | `COMMAND_EXPIRED`, `COMMAND_EXPIRY_MISSING` |
| Openings | armed, no `GLOBAL_HALT`, never a contest account and never an unknown trade mode (`InpRequireRealAccount`: REAL only), terminal connected and trading allowed, symbol in `InpAllowedSymbols`, spread, USD day loss, lot step (text precision too) / broker minimum / `InpMaxLotPerOrder` / broker maximum, protective SL (BUY: SL below bid, SELL: SL above ask, outside the stops level), TP on the far side, `OrderCheck` | `EA_DISARMED`, `GLOBAL_HALT`, `ACCOUNT_CONTEST_REFUSED`, `ACCOUNT_TRADE_MODE_UNKNOWN`, ... |
| Reductions, hedging account | names an open `position_ticket` on this symbol, closes from the opposite side, at most that ticket's volume | `REDUCE_ONLY_POSITION_NOT_FOUND`, `REDUCE_ONLY_WRONG_SIDE` |
| Reductions, netting account | the symbol's net position must exist and be on the other side; volume clamped to it | `REDUCE_ONLY_WOULD_OPEN_OR_FLIP` |
| Fill policy | a reduction is sent IOC (FOK where IOC is not offered) and never as a resting order; an opening FOK, then IOC | - |

Every file the EA writes (`heartbeat.json`, the ack, the journal markers) is written as `<name>.ea.tmp` and then moved
over the target with `FileMove(..., FILE_REWRITE | FILE_COMMON)`, retried up to 5 times 5 ms apart while a reader holds
the target. The ack is written before the inbox command is deleted, and the journal marker is written before `OrderSend`.
A crash between the two is reconciled by comment on restart.

Sends without a complete answer (a timeout, `TRADE_RETCODE_LOCKED`, a resting order, or a fill reported without its
deal ticket or price) keep a marker in `journal\pending\` and are looked up again every 5 seconds, 8 markers per pass in
turn, until the venue shows them; a marker older than 7 days is retired and its last ack stands.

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
| `InpRequireRealAccount` | `false` | `true`: openings only on an `ACCOUNT_TRADE_MODE_REAL` account (contest accounts and unknown modes are always refused) |
| `InpMaxLotPerOrder` | `0.01` | opening lot cap per order (micro canary) |
| `InpMaxSpreadPoints` | `50.0` | openings refused above this spread |
| `InpMaxDailyLossUsd` | `100.0` | openings stop once the P&L since UTC midnight (trade deals, commissions and charges, plus floating) reaches -100 USD |
| `InpAllowedSymbols` | `XAUUSD,EURUSD,GBPUSD,USDJPY` | openings only on these |
| `InpTimerMs` | `250` | heartbeat and inbox period |
| `InpDeviationPoints` | `20` | max slippage for openings |
| `InpMagicNumber` | `530001` | magic on every order the EA sends |

4. The **Experts** log shows `APEX bridge: started on apex_mt5_bridge (REAL / HEDGING), armed=false, ...` and the
   common folder path. One EA per bridge folder: a second copy refuses to start (`ea.lock`).

## 4. Read the heartbeat

Open `%APPDATA%\MetaQuotes\Terminal\Common\Files\apex_mt5_bridge\heartbeat.json`. It is rewritten every 250 ms and must show:

* `trade_mode` `"REAL"`, `margin_mode` `"HEDGING"`, `currency` `"USD"`, `connected` `true`, `trade_allowed` `true`,
  `live_armed` `false`, `global_halt` `false`, `inbox_unreadable` `0`;
* `account_login_masked` with only the last three digits of the login;
* `symbol_specs.XAUUSD`, read live from IC Markets: `point` `0.01`, `digits` `2`, `tick_size`, `volume_min` `0.01`,
  `volume_step` `0.01`, `volume_max`, `stops_level`, `spread_points`, `bid`, `ask`. Check EURUSD / GBPUSD (`digits` 5) and
  USDJPY (`digits` 3) against `MT5_SYMBOL_SPECS` in the transport; any difference must be fixed there before arming.

From Python (reading only, nothing is sent):

```python
from apex.live.deribit_mt5_pred_transports import Mt5BridgeTransport
t = Mt5BridgeTransport(bridge_dir=r"C:\Users\<you>\AppData\Roaming\MetaQuotes\Terminal\Common\Files\apex_mt5_bridge",
                       allow_network=True, require_real_account=True, hedging_account=True)
print(t.heartbeat_age_ms(), t.heartbeat()["trade_mode"], t.heartbeat()["symbol_specs"]["XAUUSD"])
```

`Mt5BridgeTransport` defaults to `require_real_account=True` and `require_demo_account=False` (W53-1): openings are only
allowed against a REAL heartbeat, while DEMO and CONTEST are refused (and `APEX_MT5_BRIDGE_ARMED` still ships disarmed).
Passing `require_real_account=True` explicitly keeps that posture self-documenting; never pass `require_demo_account=True`
against a REAL heartbeat (that refuses every opening with `MT5_OWNER_POLICY_DEMO_ONLY`; keep `require_demo_account=False`).

`heartbeat_age_ms()` must stay under 5000. When the EA is removed from the chart it deletes `heartbeat.json`, so the
transport refuses openings at once.

## 5. GLOBAL_HALT drill (before arming)

1. Create an empty file named exactly `GLOBAL_HALT` (no extension) in `Common\Files\apex_mt5_bridge`.
   (`GLOBAL_HALT.txt` and a folder named `GLOBAL_HALT` also count.)
2. Within one timer cycle `heartbeat.json` shows `"global_halt":true`. Pending orders with magic 530001 are cancelled;
   every opening is refused with `GLOBAL_HALT`; reductions still go.
3. Delete the file: `global_halt` returns to `false`.

## 6. Real-money micro canary (owner only)

1. EA properties > **Inputs**: `InpLiveArmed = true`, `InpRequireRealAccount = true`, keep `InpMaxLotPerOrder = 0.01`.
2. Python side, same session: the owner sets `APEX_MT5_BRIDGE_ARMED=1` and builds the transport with
   `require_real_account=True` and `hedging_account=True` (it must match the heartbeat's `margin_mode`).
3. One 0.01-lot XAUUSD opening with a protective stop below the bid, then wait for the EA's terminal outbox ack:

```python
import time
from decimal import Decimal
ack = t.send({"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": "BUY", "volume": Decimal("0.01"),
              "sl": Decimal("<bid minus your stop distance, 2 decimals>"), "cloid": "<rail cloid>", "reduce_only": False})
print(ack)                      # {"accepted": True, "status": "queued", ...}
res = None
for _ in range(40):             # wait for the EA to write a terminal outbox ack (past queued/in_flight/placed/unknown)
    res = t.lookup("<rail cloid>")
    if res and res.get("status") not in ("queued", "in_flight", "placed", "unknown"):
        break
    time.sleep(0.25)
print(res)                      # status "filled"/"partially_filled", filled_amount, position_ticket
```

4. In MT5 **Toolbox > Trade**: one position matching `res["filled_amount"]` on XAUUSD, comment = the cloid's 24-character
   comment, magic 530001, stop loss set. `outbox/<comment>.json` holds the same `position_ticket` and `volume_filled`.
5. Only after the terminal ack confirms `filled_amount > 0` and a `position_ticket`, close it with a reduction using the
   actual filled volume and ticket, and wait for the close ack to reach terminal `filled`:

```python
if res and res.get("filled_amount", Decimal(0)) > 0 and res.get("position_ticket"):
    t.send({"venue": "icmarkets_mt5", "symbol": "XAUUSD", "side": "SELL", "volume": res["filled_amount"],
            "cloid": "<new rail cloid>", "reduce_only": True, "position_ticket": res["position_ticket"]})
    close_res = None
    for _ in range(40):
        close_res = t.lookup("<new rail cloid>")
        if close_res and close_res.get("status") not in ("queued", "in_flight", "placed", "unknown"):
            break
        time.sleep(0.25)
    print(close_res)            # terminal ack shows "filled"; the position is gone
```
6. Set `InpLiveArmed = false` again until the rail is wired in and approved.

## 7. Emergency stop

* `GLOBAL_HALT` file: no new risk, own pending orders cancelled, reductions still flow.
* To flatten: reduce-only commands for every position (`Mt5GoldFxRail.flatten`), or close them by hand in MT5.
* Switching **Algo Trading** off stops every send, reductions included; the EA keeps running and its heartbeat shows
  `trade_allowed` `false` (it is not deleted). Switch it back on to let queued reductions go.
* Removing the EA from the chart stops it and deletes `heartbeat.json`.

## Security: who can write to the bridge folder

The bridge folder lives in the Windows user's MetaTrader common folder. Any process running as that user, and any other
EA or script in any MetaTrader terminal on this PC, can write a command file there. The SHA-256 digest proves a command
was not damaged in transit; it does not prove who wrote it.

* Run the bridge under a dedicated Windows account, and limit the folder to that account and SYSTEM, for example:
  `icacls "%APPDATA%\MetaQuotes\Terminal\Common\Files\apex_mt5_bridge" /inheritance:r /grant:r "%USERNAME%:(OI)(CI)M" "SYSTEM:(OI)(CI)F"`.
* Run no other EA, script or indicator from an untrusted source in any terminal on that account.
* Keep `InpLiveArmed = false` whenever the folder or the PC is shared.

## Ack fields (`outbox/<comment>.json`)

`comment`, `retcode` (0 = the EA never sent it), `status` (`filled`, `partially_filled`, `placed`, `rejected`,
`unknown`, `cancelled`, `expired`), `reason` (one code from the table above, or `OK`), `volume_filled` (exact text),
`order`, `deal`, `position_ticket`, plus `cloid`, `price`, `symbol`, `side`, `reduce_only`, `idempotent`, `ts_ms`.
`unknown` means there is no definite answer yet (no reply, `TRADE_RETCODE_LOCKED`, or an order that traded but whose
deals have not synced): it is never resent and never read as a refusal, and the EA upgrades the ack once the venue
shows the deal. An IOC order that filled part and was cancelled for the rest is `partially_filled`, never `cancelled`.

## Known limits

* MT5 has no reduce-only flag. On a HEDGING account the server enforces the named ticket. On NETTING the EA checks the
  position immediately before sending and caps the volume at what was open, but a stop that fires in that instant can
  still turn the close into an opening: use HEDGING.
* `FileFlush` hands the bytes to Windows; it is not an fsync.
* `TimeGMT()` has one-second resolution; an opening is treated as expired from the start of the second it expires in.
* The day starts at UTC midnight (the server's offset is applied to its history, to the quarter hour). The daily loss
  limit counts the whole account in USD; on an account in another currency every opening is refused
  (`ACCOUNT_CURRENCY_NOT_USD`).
