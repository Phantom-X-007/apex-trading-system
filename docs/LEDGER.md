# The forward ledger

The promotion rule says only a pre-registered 12-week forward paper record moves a book toward money. That record is only worth something if an outsider can trust that nobody, the owner included, chose or changed it after seeing the prices. `state/fund/hl_shadow` cannot show that: each run rebuilds past positions from cached prices and rewrites some books' whole daily files (outside audit, 2026-11-07, section 4). The ledger can.

## What it records

Each hour, after the targets and the weekend legs are set, `scripts/hl_tick.py` runs `apex/fund/ledger.py`, which appends one line to `state/ledger/ledger.jsonl` for two books:

- `hl_core`, registered 2026-11-05, as `hl_core_targets.json` says.
- `full_stack_b`, the stack fixed before its holdout was opened (`docs/HL_EDGE.md` section 25): `stack_b_targets.json` held as `stack_exec` holds a stack, carry doubled and one hedge unit, with the full_stack runner's weekend legs on top.

Each line:

1. closes the interval before it: the units held, valued at Hyperliquid's mid prices now against the last line's, less **modelled** funding and borrow. Funding is each hourly rate Hyperliquid published in between, on the units held, priced at the close of the public hourly candle ending at that settlement. The venue uses its oracle price, which has no public history, so this is a model and not the account's cash flow. Borrow is the venue's USDC rate on any cash the book is short of, with a fifth of each perp's value counted as margin;
2. sets the next interval's units: each market whose target moved by 0.3 % of equity or more is traded, at a price walked through the order book read at that moment, plus the taker fee. Other units stay as they are and let their weights drift;
3. keeps what that was computed from: the prices, the funding rows, the borrow rate, the order books, the targets files whole, a hash of the strategy code, and a hash of the unlock schedules, whose content is kept in `state/ledger/inputs` each time it changes;
4. names the hash of the line before it, so no line can be changed, removed or inserted without breaking every later one.

Its hash is then time-stamped, within seconds, by DigiCert and by Sectigo (RFC 3161, the service code signing uses, free and without an account), and sent to four OpenTimestamps calendars, which put it into a Bitcoin block within a few hours. Those proofs are in `state/ledger/anchors`. Nothing on the server is secret: the services only ever see a hash.

Each book starts at a paper 10,000 USDC when the ledger starts. Days before that are in the scored records, not here.

### The books that trade (fills lines, audit Y11; OFF until switched on)

The two books above are paper books recomputed from public prices. The books that trade (the carry book's paper runner `stack_core`, the
testnet account and the mainnet pilot) get their own record in the same chain once `state/ledger/fills.json` exists
(`python -m apex.fund.ledger fills-on 0x<testnet account address>` writes it; delete it to stop). Then, right after each hour line and under the same writer lock, the
ledger appends one `fills` line holding, for each source:

- a runner's file (`stack_core/journal.jsonl`, the testnet runner's `testnet/journal.jsonl` and `testnet_fills.jsonl`, `state/mainnet/book/journal.jsonl`;
  the testnet runner is read from `state/testnet/runner.txt` each hour, and each runner's files are their own source, `testnet_journal@<runner>`): first a pin, the sha256 of the file as it is at the switch, then each hour
  the whole lines it gained, byte for byte. The newest line waits for the next one, because the testnet runner amends the line it just wrote
  (`amend_journal`) and a torn line has no newline yet. If the runner changes its own file afterwards, the next record pins it again with
  `changed` saying so; what it said before stays in the chain. After a runner switch the new runner's files start with a pin too, so lines it
  wrote before its first hour are held by hash, not text; its fills are in the account's record either way.
- an account (testnet and mainnet, by public address; no key): its fills, funding payments and transfers as Hyperliquid lists them
  (`userFillsByTime`, `userFunding`, `userNonFundingLedgerUpdates`) for the window since its last record, ending a minute before the line, and its
  positions and value as read then. The testnet address is the one given to `fills-on` (the hourly tick has no `HL_TESTNET_ADDRESS`), the
  mainnet one is read each hour from `state/mainnet/config.json`. `python -m apex.hl_status` reports an account not recorded for 3 hours.

The line is time-stamped like every other. A source that cannot be read is named in the run's output and taken next hour, whose window then covers
both; the hour line is always written first, so nothing here can cost a registered book an hour. The writer checks each fills line with the
verifier's own rules before appending it, and leaves out a source that would fail (for example a name moved from an account to a file), so a
fills line can never stop the ledger. Fills lines are not points of any book: the scoreboard is unchanged.

Switching it on sends more off the PC: wherever `state/ledger` goes (the daily `evidence` copy, anyone handed the folder to verify) the testnet
runner's journal and fills and both accounts' public addresses go too. Today the evidence copy leaves out every testnet path on purpose
(PR #3 proposes copying the testnet records, Y08). That trade is the owner's to make, by the switch.

## Checking it

Anyone with a copy of `state/ledger` and the one file `apex/fund/ledger_verify.py` (standard Python 3.9 or later, nothing to install). `openssl` and a set of trusted roots are needed: without them no time-stamp counts as verified, and the check fails.

```
python3 ledger_verify.py ledger            # the chain, every number recomputed, every archived input, the DigiCert and Sectigo signatures
python3 ledger_verify.py ledger --online   # also the Bitcoin blocks, each funding rate, settlement price and payment, and each traded price, against Hyperliquid's public data
python3 ledger_verify.py ledger --held heads.txt   # every head someone else kept ("seq hash" lines, the "Newest line" output, or an older ledger.jsonl) is in this chain
python3 ledger_verify.py ledger --files .   # each recorded runner file, as it is now, still starts with what the ledger holds of it
```

For fills lines the check is that each source follows on from its last record with nothing left out (a file from the byte, an account from the
millisecond), that no row is outside its window or recorded twice, and, with `--online`, that each account's whole recorded span read again from
Hyperliquid has exactly the rows the ledger has (Hyperliquid serves an account's most recent 10,000 fills; older ones are left out of that comparison). A history the venue does not answer for is printed as UNCHECKED, not a failure, so a testnet outage cannot rule out a registered book's verdict. Reading stops after 5 minutes an hour (`FILLS_BUDGET_S`); what was not read is in the next window.

It prints `PASS` or `FAIL` and each problem, then the scoreboard: each book's result, the band its backtest implies for the days so far, the forward rule's verdict, and the outside audit's planning range. On the server, `python -m apex.fund.ledger board` prints the same with each book's own scored record beside it, and `python -m apex.hl_scoreboard` includes it.

A position earns from its line to the next. An interval is **proven** only when both its lines are covered by a verified time-stamp (a signature openssl accepts, or a Bitcoin block checked online) no more than 15 minutes after, or 2 minutes before, their own time. Otherwise it could have been written after seeing part of what it earned. Every figure and the verdict use proven intervals only. Unproven intervals and what they made are reported apart, and any failed check rules out a CANDIDATE verdict. A time read from a token whose signature could not be checked is shown as read but not verified, and fails the check.

## What it proves, and what it does not

- Proves: every line existed by its time-stamp, unchanged since, and the units in it were fixed before the hour they earned. Every number follows from the recorded inputs, every archived input is present and unaltered, and with `--online`, the rates, settlement prices, funding payments and traded prices match Hyperliquid's public record.
- Does not prove, alone, that this is the only ledger, or that no newest lines were cut off. Someone could run several and show the best. `--held` (audit Y10) closes it for whoever keeps a head: a ledger cut back, started again or forked fails against any head they kept. `python -m apex.fund.ledger head` prints the head as one line; a reader of the `evidence` branch who keeps their clone already holds every day's `state/ledger/ledger.jsonl` (`git show <commit>:state/ledger/ledger.jsonl > held.jsonl`). The cure costs nothing: each week, Phantom sends the newest line's hash, which the check prints as `Newest line`, to whoever will judge the record. Any ledger shown later must contain that line.
- These are paper fills. The order book is read for the paper size, but nothing is sent, so queue position, latency and a book that moves while a real order fills are not in it. Lane C's testnet fills are the measurement for that.
- Funding and borrow are modelled, not the account's cash flows: the hourly close stands in for the oracle price, and borrowing assumes each perp ties up a fifth of its value in margin. A settlement with no candle is priced at the line's mid and counted on the scoreboard.
- The band is the backtest's own return and volatility taken as true; it says how surprising a forward result is, not what to expect. `full_stack_b`'s volatility is not published, so it uses the nearest published stack's Sharpe.

## Running it

Nothing to set up: it is a step of the hourly tick, it needs no keys or accounts, and it writes only to `state/ledger`, which the server's backups already cover. `python -m apex.hl_status` reports a ledger that has stopped writing or lost its time-stamps. If the check ever fails, the ledger stops adding lines until someone looks: it never builds on a record that does not verify.

To change a registered book, start a new ledger folder. Never edit a line.
