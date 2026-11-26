# GoldSAR (MT5): Strategy Tester and demo only

`GoldSAR.mq5` is the stop-and-reverse trailing scalper from the owner's video brief (registration: `docs/pending/gold_sar_scalper.md`). It is the MQL5 twin of the
Python simulator `apex/gold_sar/engine.py`. The two follow the same order of operations and were checked fill for fill in the Strategy Tester (below).

**It refuses a real account.** Outside the Strategy Tester, `OnInit` returns `INIT_FAILED` when `ACCOUNT_TRADE_MODE` is real. Never attach it to a live account.
Going live needs the owner's explicit go after the research bar is passed. On this study's evidence, that bar was not passed.

## Files

| File | What |
|---|---|
| `GoldSAR.mq5` | The EA. Every input matches a field of `apex.gold_sar.params.SARParams`. |
| `sets/GoldSAR_video_default.set` | The brief's best reading of the video (0.30 / 0.30 / gap 0 / trail start 0.30 / step 0.05 / tick mode / all sessions). |
| `sets/GoldSAR_parity.set` | The parity sample: the video default, plus the tick dump (`InpDumpTicks=true`). |
| `sets/GoldSAR_<cell>.set` | The plateau setting each cell selected on development data (`docs/research/gold_sar/selection.json`). |
| `tester/parity_week.ini` | Command-line Strategy Tester run for the parity week. |

`.set` files are UTF-16 with a BOM, as the terminal writes them. `apex/gold_sar/mt5io.py` writes and reads them.

## Run it in the Strategy Tester

1. Copy `GoldSAR.mq5` to `%APPDATA%\MetaQuotes\Terminal\<id>\MQL5\Experts\APEX_GoldSAR\`, then compile it in MetaEditor (F7). From the command line:
   `metaeditor64.exe /compile:"<path>\GoldSAR.mq5" /inc:"%APPDATA%\MetaQuotes\Terminal\<id>\MQL5" /log:"<path>\compile.log"`. Expect 0 errors and 0 warnings.
2. Copy the `.set` file to `MQL5\Profiles\Tester\`.
3. Start the tester from the GUI (Ctrl+R), or run `terminal64.exe /config:"<path>\parity_week.ini"`:
   - Expert `APEX_GoldSAR\GoldSAR.ex5`, symbol `XAUUSD`, period M5.
   - **Model: "Every tick based on real ticks"** (`Model=4`). Execution delay 0 (`ExecutionMode=0`).
   - Deposit $1,000,000 for a parity run, so the margin never stops it. With $10,000 the video default ran out of margin in four days on MetaQuotes-Demo.
4. The tester needs a **logged-in** terminal to synchronise history. It stops with "history synchronization interrupted" when it cannot connect.
   - Use a demo login. An **investor (read-only) password** is enough: the tester never trades on the account.
   - No `[Common]` login section is needed in the `.ini` when the terminal already has the session.
   - Note that starting `terminal64.exe` lets MT5's LiveUpdate update the terminal. On 2026-11-26 it updated itself from build 6090 to 6230 and restarted with the same config.
5. Outputs:
   - The report: `<terminal data folder>\<Report>.htm`.
   - The EA's CSVs, in the agent's Files folder (`%APPDATA%\MetaQuotes\Tester\<id>\Agent-127.0.0.1-3000\MQL5\Files\`):
     - `GoldSAR_events.csv`: every order event (time_msc on the server clock, event, ticket, side, price, level, bid, ask, spread, slippage);
     - `GoldSAR_ticks.csv`: every tick the EA saw, when `InpDumpTicks=true`;
     - `GoldSAR_sessions.csv`: the symbol's trade sessions.

## Check parity against the simulator

```
python - <<'EOF'
import numpy as np, pandas as pd
from apex.gold_sar import engine, costs, mt5io
from apex.gold_sar.fills import FillModel
from apex.gold_sar.params import SARParams
ea = pd.read_csv("GoldSAR_events.csv"); tk = pd.read_csv("GoldSAR_ticks.csv"); ss = mt5io.read_sessions("GoldSAR_sessions.csv")
tk = tk[mt5io.trade_session_mask(tk.time_msc.to_numpy(np.int64), ss)]
r = engine.run(tk.time_msc.to_numpy(np.int64), tk.bid.to_numpy(float), tk.ask.to_numpy(float), np.ones(len(tk)),
               SARParams(double_fill="hedging").vector(costs.VENUES["gross"], FillModel.parity(0.01)), log_events=True, max_events=8_000_000)
print(mt5io.parity_compare(ea, r.events))
EOF
```

The simulator runs on the server clock here, since both sides use the same ticks. In parity mode a fill is the triggering tick's price, with no extra slippage.
That is the tester's rule.

## The parity sample (2026-11-26)

- **Setup:** MetaQuotes-Demo XAUUSD, 2026-02-02 to 2026-02-06, the video default, $1,000,000 deposit.
- **Result:** 376,049 of 376,049 EA fills matched the simulator on tick, side and price (188,025 round trips). The simulator has one more fill: it closes the
  last position at the last in-session tick, where the tester closes it at its end-of-test quote.
- **P&L reconciles.** The EA's own fills, plus the simulator's close of the last long, come to exactly the simulator's +$279,108.30. The tester's balance differs
  only by its end-of-test close at an out-of-session quote, and by swaps.
- **Three things the parity run found and both sides now handle:**
  1. **Trade sessions.** Quotes arrive outside the symbol's trade sessions (23:00-24:00 server). The server fills nothing there, so the EA ignores those
     ticks and the simulator drops them.
  2. **Double fills.** One wide-spread tick can trigger both resting stops. On a hedging account both fill, and the EA closes the leg that went less far past
     its stop.
  3. **Margin.** A $10,000 account runs out of margin with the video default.
- **Read the parity profit as an artifact, not an edge.** It exists only because the tester fills a stop at the triggering tick. With a 50 ms fill delay
  the same week loses money, on this feed and on Binance (see `docs/research/gold_sar/REPORT.md`).

## Demo forward test (only if a cell ever passes)

Run the EA on a **demo** account (VPS or this PC) with `InpLogCsv=true`, for 8 weeks. Compare it weekly with the simulator on the same ticks (tick dump on,
or the ticks from `copy_ticks_range` with the investor login), to measure live slippage and fill delay. Never on a live account.
