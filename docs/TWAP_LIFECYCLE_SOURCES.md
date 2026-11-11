# Native TWAP lifecycle source review - 2026-11-11

Registered before the first public response: HL_EDGE section 51. No historical return was inspected. This adds four future statistical reads, taking the registered total from 1,196 to 1,200; the threshold remains t >= 3.9 with positive halves at days 28, 56, 112 and 182. Actual verdict reads today: zero. No performance evidence exists.

| Primary source read | Kept | Rejected / limit |
|---|---|---|
| [Hyperliquid subscription schema](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/websocket/subscriptions): userTwapHistory and TwapState | Explicit terminated/finished/error status and actual executed quantity distinguish cancelled commitments from scheduled demand | A public order's disappearance is not a confirmed cancellation. WS monitoring would require a separate runtime; this work uses the existing hourly ticks. |
| [nktkas/hyperliquid native twapHistory implementation](https://github.com/nktkas/hyperliquid/blob/main/src/api/info/_methods/twapHistory.ts) and [TwapState definition](https://github.com/nktkas/hyperliquid/blob/main/src/api/info/_methods/_base/_schemas.ts) | Public POST /info request shape; time units; intended and executed sizes; native status vocabulary | No source code executed or dependency installed. Historical records are archived but cannot be converted to pre-recorder signals. Some native history can be downloaded later; **the local first-observation time and rotating cohort coverage cannot**. |
| [OrderFlow README](https://github.com/justyaboyking/orderflow) | Explicit distinction between large prints and actual liquidations | CVD, footprint and volume-profile strategies add no independent family to the closed research record. Not ported or tested. |
| [Kulkarni and Nayar, October 2026 abstract](https://arxiv.org/abs/2610.23749), *From Alpha to Execution* | Execution delay must be assessed against signal urgency and impact together | Hurst-scaled schedules and the example's 10-17% envelope saving are mathematical/model claims, not measured savings for this tape. No schedule or parameter selected from them; no new strategy read. Only abstract read, not full paper. |

## Implemented source and separate paper book

`apex/twap_lifecycle.py` polls up to 40 known declared-flow wallets per hour, oldest successful poll first. Raw native responses, validated lifecycle events and polling coverage append separately. Events become usable only once the poll completes; pre-recorder, future, reduce-only, spot and impossible quantities are excluded. A failed/malformed or older-than-two-hours source is unavailable. Failures are aggregate operational alerts, never zero demand.

The new `twap_abort` book fades signed unfilled quantities on terminated/stopped/error events during the preceding 24 hours. It needs 24 fully recorded volume hours and 12 eligible crypto coins with nonzero observed abandoned demand. The existing desk clock, holding band, 7bp-per-dollar costs and funding apply. Existing scheduled-flow books remain unchanged. Missing lifecycle means no decision for this book; healthy sparse coverage means flat. No threshold will be relaxed if coverage proves too sparse.

Operational controls: 1.1 seconds between native history requests, stop immediately on HTTP429, once per hour, nonblocking OS file lock shared by both ticks. No process, task or persistence installer was created.

## First operational result and limitations

An initial sandbox poll failed all 40 requests with a connection error. The approved public retry reached the endpoint and confirmed the schema. While integration was being tested, the existing forward-desk test lacked a mock for the newly added recorder; simultaneous invocations consequently made extra public polls. That test has been fixed. Across those invocations, 37,575 historical lifecycle events were archived. The last poll read 2 of 195 discovered wallets and received HTTP429 for 38; it is invalid for trading. The pacing, immediate429 stop, hourly idempotence and OS lock above were added and regression tested before any further real poll. No repeated request is made this hour. Existing archived observations are not rewritten.

Historical performance changed: **0 bp**, because no scored record or immutable performance ledger was changed and the new book has no decision. Open: the next hourly poll must succeed at the paced rate; the rotating cohort is incomplete, short-lived events can be missed, and 12 qualifying coins may be rare. A TWAP may be cancelled after a price change, a limit or a risk event; interpreting it as abandoned directional demand is an unproven hypothesis.
