# APEX runbook

For the owner, in plain words. Nothing here needs a terminal: every step is a double-click on a file in the APEX folder, a button in
the Control Center ("the app"), or a setting in Windows. Technical detail for whoever helps you is in the small print under some steps.

Words used here:

- **Paper**: simulated trades at real prices. No money.
- **Testnet**: Hyperliquid's practice exchange, with demo funds. No real money.
- **Mainnet**: the real exchange, real money. Only you can arm it, and nothing ever starts it by itself.
- **The record**: the forward ledger and every book's history in the `state` folder. It is copied off the PC every day ("the evidence copy").

## 1. Setting up a PC (once)

1. Install Python 3.13 from python.org into `C:\Python313`, ticking "Add python.exe to PATH".
2. Double-click **`APEX Install Packages.bat`**. It installs the exact versions APEX was tested with and does nothing when they are already there. It needs the internet.
3. Double-click **`APEX Install Tasks.bat`** and answer **Yes** when Windows asks for administrator rights. At the end it prints a summary (also saved in `logs\install_tasks.txt`); every line should read "installed" or "kept". It sets up:
   - **APEX keepalive**: every 15 minutes and at startup, restarts anything that stopped (the testnet copy, the five-minute limit watch, the quiet-loop watcher, the outcome feeds) and makes the daily evidence copy.
   - **APEX Control Center**: the app, started at boot.
   - **APEX fund**, **APEX crypto paper book**: the hourly passes. **APEX recorder**: the market tape.
   - **APEX time sync**: the clock checked every hour.
   - Power: the PC never sleeps or hibernates while plugged in.

   All of them run **whether or not anyone is logged in**, so a restart no longer waits for you to sign in. Run it again any time (it is safe), and always after moving the APEX folder or reinstalling Python.
4. Set the BIOS to switch the PC back on after a power cut (section 4).
5. In the app, **Phones** page: phone alerts and your phone link (docs/CONTROL_CENTER.md, "Phones").

## 2. Daily check (two minutes)

1. **The morning summary** arrives on your phone around 08:00 Bali time (00:00 UTC) when phone alerts are on. No summary: the PC or its internet was down; open the app.
2. **Open the app.** The Overview should have no red lines. Each line has its own explanation and the page to act from.
3. In the Overview's status list, look for these lines:
   - `Evidence backup: pushed ... h ago`: the record was copied off the PC in the last day.
   - `Disk free: ... GB`: more than 50 GB is comfortable; the recorder stops at 20.
   - `Outside heartbeat: set`: something outside the PC notices when the PC itself stops.
4. If you run real money: the Go live page shows the loop **armed** and its last check within 5 minutes, and your positions on Hyperliquid look as expected.
5. **Weekly, if any Stage 1 bot is armed: sweep profits from hot wallets.** Proceeds that land on a hot key (Felix liquidation rewards,
   Solana proceeds) stay there; nothing moves them. Move everything above each wallet's gas floor to the cold treasury, and do it sooner
   when a hot balance passes about 3× its floor (deploy/README_VPS_FLEET.md, "Keys, executors and sweeps").

## 3. What an alert means, and what to do

Alerts reach your phone (when phone alerts are on) and the PC's screen. The app's Overview shows the same lines with an explanation.
Most of them repeat hourly until fixed. **The first group is the only urgent one.**

### Real money (urgent)

| Alert says | What it means | What to do |
|---|---|---|
| `APEX MAINNET LOOP IS QUIET` | The real-money loop is armed but has not checked its limits for 12 minutes: it crashed, or the PC restarted or lost its internet. Positions are open with nothing watching them. A loop that comes back (a server restarts it by itself; on the PC when the internet returns) trades back toward its targets. | Open Hyperliquid on your phone and look at the positions. **First stop the loop from trading:** press FLATTEN (or HALT) on Go live (the phone bot's `/halt` does not reach this loop yet: use the app), or, if you cannot reach the app, revoke the APEX API wallet from another machine (next section, step 1). **Then confirm it took:** Go live shows "FLATTEN acknowledgement: flattened" or "HALT acknowledgement: acknowledged" (a revoked wallet shows as gone under More -> API on Hyperliquid). **Only then** close by hand on Hyperliquid whatever is still open. If the PC restarted: sign in and double-click `APEX Mainnet.bat` (section 4). |
| `APEX has stopped reporting` | The PC (or its watcher) went silent while mainnet is armed: power, internet or a crash. | As above: look at Hyperliquid first, then the PC. |
| `APEX MAINNET DISARMED: ...` | The loop disarmed itself for the reason given (a failed readiness check, an expired API wallet...). Nothing manages the account now. | Open Hyperliquid and check positions. Read the reason in the app's Go live page before arming again. |
| `APEX MAINNET: a limit tripped` | A loss limit was hit. The loop is closing everything and keeps the book flat. | Nothing urgent: this is the protection working. Restarting after a trip is a decision, not a fix. |
| `APEX mainnet: ... failed order(s)` / `the flatten left ... open` | Some orders did not go through. The loop retries. | Look at the positions on Hyperliquid. If it repeats for more than an hour: press FLATTEN on Go live first (unless it is already set) so the loop stops trading toward its targets, and only then close what is left there by hand. |
| `APEX MAINNET IS NOT RUNNING HERE: it was armed on ...` | The arming belongs to another machine (for example the server). This PC will not trade it. | Expected after a move. Arm only on the machine that should trade. |
| `APEX mainnet is holding (...)` | It cannot read the account or the market for a while; stops still run where they can, nothing new is traded. | Usually Hyperliquid or the internet. If it lasts over an hour, look at the account. |

### Emergency kill when the app or PC is unreachable (audit A9)

If real money is armed and your phone cannot reach the Control Center (or the PC/server is down), **do not close positions first**: if the loop is still running or comes back, its next pass would trade back toward targets unless its API wallet is revoked.

1. **Revoke the APEX API wallet first.** Open `https://app.hyperliquid.xyz` on your phone or another computer, connect your main wallet, go to **More -> API**, and **remove/revoke** the APEX API wallet. Once revoked, APEX can sign zero orders from any machine.
2. **Close open positions by hand.** On Hyperliquid, review every open perp position (and any spot hedge) and close or reduce it manually.
3. **Inspect before restarting.** Do not approve a new API wallet or re-arm APEX until you know why the app or loop stopped and have verified the account is flat.

### Something stopped (fix the same day)

| Alert says | What it means | What to do |
|---|---|---|
| `the market recorder has stopped` / `the fast watch has not run` / `testnet copy has not run` / `outcome market ... stale` | A background loop is down. Market data missed while it is down is gone for good. | In the app: Services, Jobs, **Run keepalive now**. Still red an hour later: restart the PC. Still red after that: double-click `APEX Install Tasks.bat` again and read its summary. |
| `paper scoring is stale` / `the paper runner has never run` | The hourly fund task did not run. | Same as above. |
| `... has been pending for ... h` (a RESTART, FORCE or gear file) | Something you asked for in the app has not been carried out: the keepalive task is not running. | Double-click `APEX Install Tasks.bat`. |
| `hourly step X failed ...` | One part of the hourly pass raised an error. The others still ran. | Once: ignore, it is retried next hour. Many hours in a row: send `logs\fund_tick.log` to whoever looks after APEX. |
| `the tape covers only ...% of hours` | The PC was asleep or off for many hours. | Make sure `APEX Install Tasks.bat` ran (it stops sleep on mains power) and the BIOS setting in section 4 is on. |
| `disk is low` | Under 20 GB free: the recorder stops itself. | Free space on the drive. Old compacted market data can be pruned (`scripts\prune_data.py`, ask for help the first time). |
| `memory is nearly gone` | A program is eating memory (Windows' search indexer has done it before). | Restart the PC. |

### The evidence copy (fix within a day or two)

Each try is written to `state\app\backup_status.json` and to the day's log in `reports\evidence`. The lines below are what the alerts and
that log say; the app's status shows the log's last line (`Evidence backup: ...`).

| You see | What it means | What to do |
|---|---|---|
| `PUSH FAILED` / `DID NOT RUN` | The record was not copied off the PC today. It retries every hour until it works. | Usually the internet or a GitHub sign-in. If it fails all day, open GitHub Desktop (or ask for help) and check you are signed in. |
| `over 50 MB even compressed ... not copied` (status `skipped`) | One file is too large for the copy even compressed (a file over 50 MB is otherwise copied compressed, and the log says so). Everything else was copied, but the run counts as failed. | Tell whoever looks after APEX which file; it needs a different place. |
| `REFUSED ... drop of ...%` (status `refused`) | The `state` folder now has far fewer files than the last copy. Copying it would delete the record from the backup too, so the copy stopped. | If you just restored or moved the PC: the restore is not finished (section 5). If files were removed on purpose: create an empty file named `BACKUP_FORCE` in `state\app`; the next hourly copy goes through once and removes it. |
| `REFUSED ... handed over` | This PC handed over to the server; the server makes the copy now. | Nothing. |

### Information only

`... has FAILED its forward rule` (a strategy failed its own test: it is not traded further), `funding is low`, `markets out of growth mode`,
`... was not scored today` (a gap in one strategy's record). No action is needed; they matter when you review strategies.

## 4. After a power cut or a restart

**What comes back by itself**, with nobody logged in, within about 15 minutes of Windows starting: the keepalive (and through it the
testnet copy, the limit watch, the quiet-loop watcher, the outcome feeds and the evidence copy), the market recorder, the hourly fund and
paper passes (at their next hour), the Control Center and the clock sync. You need not sign in.

**What does not, on purpose: the real-money loop.** Arming and starting it is always your own act. If it was running before:

1. Open Hyperliquid on your phone and look at the positions. The quiet-loop alert will have told you it stopped.
2. Sign in to the PC, open the app, Go live: it should still show armed. If it says disarmed, do not re-arm before reading why.
3. Double-click **`APEX Mainnet.bat`** and keep its window open. Within 5 minutes the Go live page shows a fresh limit check. (With
   `restart_on_boot` on, below, the keepalive may already have started it hidden: your window then closes at once, as a second copy.)

**Opt-in: the loop comes back by itself, under HALT (audit Y13).** With `"restart_on_boot": true` in `state\mainnet\config.json`, the
keepalive (startup + 2 minutes, then every 15) starts your launcher `state\mainnet\run.ps1` hidden whenever mainnet is armed on this PC and
its loop is not running: after a reboot, a crash or a closed window. A loop started that way writes HALT first and tells your phone
("MAINNET LOOP RESTARTED ... under HALT"): the 10 % and 3 % limits, FLATTEN and the exchange stops run, nothing new opens until you lift
HALT in the app. To stop the loop for good, disarm (closing its window is no longer enough), but only once the account is flat. Its
output goes to `logs\mainnet_loop.log`.

**Disarm with positions open stops the limits (audit R-044).** A disarmed loop no longer checks the 10 % drawdown or the 3 % day-loss
limit, so open positions are left with only the exchange stops, if any. With positions open, use HALT (nothing new opens; the limits,
FLATTEN and the exchange stops keep running) or FLATTEN (closes everything and keeps the book flat) instead. Disarm only after Go live
shows the account flat. Disarm stays your last-resort stop if the loop itself misbehaves.
Off (the default): as described above.

**The BIOS setting (once per PC).** Windows cannot switch the PC on after a power cut; the PC's own firmware can. Restart the PC and
press the setup key while it starts (usually `Del` or `F2`; or in Windows: Settings, System, Recovery, Advanced startup, Restart now,
then Troubleshoot, Advanced options, UEFI Firmware Settings). Look under Power, Advanced or Chipset for a setting called
**Restore on AC Power Loss** (also "AC Back", "AC Power Recovery", "After Power Failure" or "State after G3") and set it to
**Power On**. Save and exit (usually `F10`). Test it once: shut Windows down, switch the wall socket off and on; the PC should start.

Also worth doing: Windows Update, "Active hours" set to the hours you use the PC, so an update restart does not land mid-day; a small
UPS (battery box) rides out short cuts entirely.

## 5. Restoring onto a new PC from the evidence copy

The evidence copy holds the record (the `state` folder) as it was at the last daily copy. It does **not** hold: the market tape
(`data`, too large), the testnet key file, the app's owner token, your phones' links, the phone alert topic, or the real-money key. Those
are made again below.

1. **If real money was armed** on the old PC and it is gone: open Hyperliquid, close the positions by hand, and in the API wallet list
   remove the old PC's API wallet. Do this first.
2. Set up the new PC as in section 1, steps 1 and 2 (Python, then the packages come later, after step 3).
3. Install **GitHub Desktop** and sign in with the GitHub account that owns the APEX repository. File, Clone repository: clone the APEX
   repository into a folder such as `C:\Users\<you>\apex`. Then double-click `APEX Install Packages.bat` in it.
4. Clone **the same repository a second time** into `C:\Users\User\apex-evidence` (that exact folder; if your Windows account is not
   "User", use any folder and ask for help to set the `APEX_EVIDENCE_DIR` setting to it). In GitHub Desktop switch this second copy to the
   branch **evidence** (Current branch, evidence).
5. In File Explorer, copy the folder `state` from `apex-evidence` into the `apex` folder. Then, in the `apex` folder, run
   `python scripts/evidence_backup.py --unpack state`: a file over 50 MB (in time, the ledger) is kept in the copy compressed, as
   `<name>.evidence.gz`, and this puts it back under its own name. It says how many; none is fine only while no file in `state` ends in
   `.evidence.gz`.
6. In `apex\state\mainnet`, delete the file `ARMED` if there is one. An arming never travels to another machine.
7. Double-click `APEX Install Tasks.bat`. Then open the app (`APEX Control Center.bat`): it makes a new owner token. On the **Phones** page
   send your link to your phone again and set up phone alerts again; remake team view-only links if you use them.
8. Testnet: the testnet account's file `state\testnet\run.ps1` is not in the copy (it holds the testnet key). Until it is made again the
   testnet copy does not start and the app says so; whoever set it up the first time makes it again (the same three lines).
9. Real money, only if you want it on this PC: approve a new API wallet on Hyperliquid, then double-click `APEX Mainnet.bat`, which
   makes its launcher and opens it in Notepad for the two values; then in the app's Go live page Check readiness, Dry run, and arm.
10. The next morning, check section 2: the evidence copy should read pushed. If it reads REFUSED, step 5 was not finished: the new
    `state` holds far fewer files than the copy it came from.

Small print: the app's Services page has the job "Verify forward ledger (offline)"; the full check against the Bitcoin time-stamps is
`python -m apex.fund.ledger_verify state/ledger --online`, which keepalive also runs daily. The
evidence copy compares the file count with `manifest.json` on the evidence branch before it pushes (`scripts/evidence_backup.py`).

## 6. Moving to the server

The server is prepared, not rented (deploy/README.md). Whoever sets it up follows deploy/README.md. Your part:

1. Before: in the app, Go live, Flatten, then Disarm, if real money runs on the PC. Check on Hyperliquid that the account is flat.
2. Until the handover the server runs paper only and sends no notices or daily summary (its `deploy/.env` keeps `APEX_HL_CORE_TESTNET=0`
   and `APEX_TICK_MESSAGES=0`): the PC still runs the testnet account and sends the messages, so nothing happens twice.
3. After the server reads healthy: on the PC double-click **`deploy\pc_handover.bat`** (answer Yes to Windows, type YES). The PC stops
   running the testnet account, the recorder and the evidence copy; the app and the paper book stay. It refuses while the PC is armed,
   and changes nothing if a runner pass is busy for 15 minutes (run it again).
4. Then, on the server, whoever set it up switches it on: `APEX_HL_CORE_TESTNET=1` (with the testnet lines), `APEX_TICK_MESSAGES=1`, and
   `docker compose -f deploy/compose.yml up -d` (deploy/README.md, "After it is running").
5. From then on use the **server's** app (its link is on your phone through Tailscale). The PC's app shows the PC's old copy.
6. Arm real money only in the server's app.

**Emergency stop of the server** (for whoever has its terminal): from the `apex` folder,
`APEX_HOST_ID=stop docker compose -f deploy/compose.yml --profile mainnet --profile app down` (compose refuses every command without a host
name; any name will do for stopping), or simply `docker stop $(docker ps -q)`. Stopping the mainnet service leaves its positions open with
nothing managing them: Flatten in the server's app first when there is time (deploy/README.md, "Stopping").

To come back to the PC later: stop the server, copy its state back, then double-click `deploy\pc_handover_undo.bat`
and `APEX Install Tasks.bat`.

## 7. Changing the owner token (if a link may have leaked)

The owner token is the password inside your own link: whoever has the link can press every button, arming included. Change it if a
phone was lost or the link was sent somewhere it should not be.

**Fastest way (on this PC, while the app is running):**
1. Open the app on the PC, go to **System -> Phones** (or **Phones** in classic view), and press **Replace my link** under Step 3 ("Your phone").
2. Type `ROTATE OWNER LINK` and confirm. The server writes a new 256-bit token atomically, revokes every earlier owner link/cookie in memory at once, and refreshes your link/QR on the PC screen.
3. **On each phone:** delete the old home-screen icon, open the new link once, and add it to the home screen again.

**Manual fallback (if the app is stopped or on the server):**
1. In the app, "Stop app" in the side bar.
2. In File Explorer, open the APEX folder, then `state\app`, and delete the file `token`.
3. Double-click `APEX Control Center.bat`. The app makes a new token and opens with it on this PC.
4. **On each phone:** the old home-screen icon stops working (it carries the old token and is refused). Delete it. In the app on the PC,
   Phones page, send your own link to the phone again, open it there once, then Share, Add to Home Screen.
5. Team members' view-only links are separate and keep working. To cut one off, remove it on the Phones page.
6. If the link leaked from the server's app: the same, on the server (`state/app/token` there), then restart the `app` service.

## 8. What never happens by itself

- The real-money loop is never started, re-armed or restarted by any task, installer or script, unless you set `restart_on_boot`
  (section 4): then the keepalive restarts an armed loop, and it always comes back under HALT. Arming is always your act.
- No installer deletes data. Pruning old market data (`scripts\prune_data.py`) is a dry run unless told `--apply`.
- The evidence copy never force-pushes and never mirrors a much smaller `state` folder over the backup without `BACKUP_FORCE`.
