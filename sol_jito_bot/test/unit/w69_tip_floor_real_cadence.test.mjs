/**
 * W69 #822 review 2: the live tip-floor thresholds against REAL Jito rows. The fixture is the verbatim body of Jito's public
 * tip_floor endpoint (https://bundles.jito.wtf/api/v1/bundles/tip_floor), read-only, each with the UTC time it was read
 * (the first and the last read of each distinct body). Offline: fake fetch, injected wall and monotonic clocks, no timer.
 *
 * Measured (153 reads, 2026-12-07 18:52:05 to 19:06:10 UTC; the fixture keeps the first and the last read of each of the 29 distinct bodies):
 *   - a new row every 26-34 s, already 38.5-70.7 s old when read;
 *   - P75 down to 34x below the runner's default fixed P75; P95 steps up to 637x between two consecutive rows.
 * Replayed read by read against the runner's default fixed floors, the old rules (60 s row age, a 20x band both ways
 * around fixed, a 20x refresh-to-refresh step) used the live floors for 63 of 152 reads; these rules use them for all.
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";

import {
  DEFAULT_LIVE_TIP_FLOOR_MAX_AGE_MS,
  DEFAULT_LIVE_TIP_FLOOR_MAX_ROW_AGE_MS,
  DEFAULT_MAX_LIVE_TIP_FLOOR_RAISE_RATIO,
  DEFAULT_MAX_TIP_FLOOR_JUMP_RATIO,
  createLiveTipFloorFeed,
  parseJitoTipFloorBody,
} from "../../jito_tip_floor_feed.mjs";
import { SAMPLE_LST_CLMM_OPPORTUNITIES } from "../../lst_clmm_scanner.mjs";
import { buildRunnerTipFloorFeed, loadRunnerConfig, runScanOnce } from "../../sol_jito_runner.mjs";

/** sol_jito_runner's default fixed floors (SOL_JITO_TIP_FLOOR_P50/P75/P95_LAMPORTS unset). */
const FIXED = Object.freeze({ tipFloorP50Lamports: 15_000n, tipFloorP75Lamports: 60_000n, tipFloorP95Lamports: 250_000n });
const KEYS = ["tipFloorP50Lamports", "tipFloorP75Lamports", "tipFloorP95Lamports"];

// [read at (UTC), verbatim response body]
const REAL = [
  ["2026-12-07T18:52:05.785Z", "[{\"time\":\"2026-12-07T18:51:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.808e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.00046074999999999583,\"landed_tips_99th_percentile\":0.0027858628599999984,\"ema_landed_tips_50th_percentile\":1.713708749935514e-6}]"],
  ["2026-12-07T18:52:15.658Z", "[{\"time\":\"2026-12-07T18:51:34+00:00\",\"landed_tips_25th_percentile\":1.054e-6,\"landed_tips_50th_percentile\":1.805e-6,\"landed_tips_75th_percentile\":3.0650000000000003e-6,\"landed_tips_95th_percentile\":0.000019642799999999866,\"landed_tips_99th_percentile\":0.0002608821199999987,\"ema_landed_tips_50th_percentile\":2.528238433337577e-6}]"],
  ["2026-12-07T18:52:37.509Z", "[{\"time\":\"2026-12-07T18:51:34+00:00\",\"landed_tips_25th_percentile\":1.054e-6,\"landed_tips_50th_percentile\":1.805e-6,\"landed_tips_75th_percentile\":3.0650000000000003e-6,\"landed_tips_95th_percentile\":0.000019642799999999866,\"landed_tips_99th_percentile\":0.0002608821199999987,\"ema_landed_tips_50th_percentile\":2.528238433337577e-6}]"],
  ["2026-12-07T18:52:42.972Z", "[{\"time\":\"2026-12-07T18:52:04+00:00\",\"landed_tips_25th_percentile\":3.71075e-6,\"landed_tips_50th_percentile\":0.00001,\"landed_tips_75th_percentile\":0.000016785,\"landed_tips_95th_percentile\":0.00011719625,\"landed_tips_99th_percentile\":0.0003034392499999999,\"ema_landed_tips_50th_percentile\":9.82537281250688e-6}]"],
  ["2026-12-07T18:53:10.402Z", "[{\"time\":\"2026-12-07T18:52:04+00:00\",\"landed_tips_25th_percentile\":3.71075e-6,\"landed_tips_50th_percentile\":0.00001,\"landed_tips_75th_percentile\":0.000016785,\"landed_tips_95th_percentile\":0.00011719625,\"landed_tips_99th_percentile\":0.0003034392499999999,\"ema_landed_tips_50th_percentile\":9.82537281250688e-6}]"],
  ["2026-12-07T18:53:15.889Z", "[{\"time\":\"2026-12-07T18:52:35+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.054e-6,\"landed_tips_75th_percentile\":2.74e-6,\"landed_tips_95th_percentile\":0.00010570479999999994,\"landed_tips_99th_percentile\":0.001195999999999998,\"ema_landed_tips_50th_percentile\":2.0212665873572985e-6}]"],
  ["2026-12-07T18:53:37.884Z", "[{\"time\":\"2026-12-07T18:52:35+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.054e-6,\"landed_tips_75th_percentile\":2.74e-6,\"landed_tips_95th_percentile\":0.00010570479999999994,\"landed_tips_99th_percentile\":0.001195999999999998,\"ema_landed_tips_50th_percentile\":2.0212665873572985e-6}]"],
  ["2026-12-07T18:53:43.353Z", "[{\"time\":\"2026-12-07T18:53:02+00:00\",\"landed_tips_25th_percentile\":1.01675e-6,\"landed_tips_50th_percentile\":5.902e-6,\"landed_tips_75th_percentile\":0.00001362025,\"landed_tips_95th_percentile\":0.00014151189999999996,\"landed_tips_99th_percentile\":0.00018832957999999995,\"ema_landed_tips_50th_percentile\":7.620197684072952e-6}]"],
  ["2026-12-07T18:54:10.629Z", "[{\"time\":\"2026-12-07T18:53:02+00:00\",\"landed_tips_25th_percentile\":1.01675e-6,\"landed_tips_50th_percentile\":5.902e-6,\"landed_tips_75th_percentile\":0.00001362025,\"landed_tips_95th_percentile\":0.00014151189999999996,\"landed_tips_99th_percentile\":0.00018832957999999995,\"ema_landed_tips_50th_percentile\":7.620197684072952e-6}]"],
  ["2026-12-07T18:54:16.053Z", "[{\"time\":\"2026-12-07T18:53:32+00:00\",\"landed_tips_25th_percentile\":1.054e-6,\"landed_tips_50th_percentile\":2.8840000000000003e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.0009264999999999998,\"landed_tips_99th_percentile\":0.0012300000000000006,\"ema_landed_tips_50th_percentile\":3.1014463178396204e-6}]"],
  ["2026-12-07T18:54:38.089Z", "[{\"time\":\"2026-12-07T18:53:32+00:00\",\"landed_tips_25th_percentile\":1.054e-6,\"landed_tips_50th_percentile\":2.8840000000000003e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.0009264999999999998,\"landed_tips_99th_percentile\":0.0012300000000000006,\"ema_landed_tips_50th_percentile\":3.1014463178396204e-6}]"],
  ["2026-12-07T18:54:43.585Z", "[{\"time\":\"2026-12-07T18:54:03+00:00\",\"landed_tips_25th_percentile\":1.064e-6,\"landed_tips_50th_percentile\":3.543e-6,\"landed_tips_75th_percentile\":9.527e-6,\"landed_tips_95th_percentile\":0.0000997786,\"landed_tips_99th_percentile\":0.0010151634,\"ema_landed_tips_50th_percentile\":3.544978349974587e-6}]"],
  ["2026-12-07T18:55:11.075Z", "[{\"time\":\"2026-12-07T18:54:03+00:00\",\"landed_tips_25th_percentile\":1.064e-6,\"landed_tips_50th_percentile\":3.543e-6,\"landed_tips_75th_percentile\":9.527e-6,\"landed_tips_95th_percentile\":0.0000997786,\"landed_tips_99th_percentile\":0.0010151634,\"ema_landed_tips_50th_percentile\":3.544978349974587e-6}]"],
  ["2026-12-07T18:55:16.523Z", "[{\"time\":\"2026-12-07T18:54:34+00:00\",\"landed_tips_25th_percentile\":1.24825e-6,\"landed_tips_50th_percentile\":3.2165e-6,\"landed_tips_75th_percentile\":0.000014371,\"landed_tips_95th_percentile\":0.00076843425,\"landed_tips_99th_percentile\":0.001000055,\"ema_landed_tips_50th_percentile\":5.003745357980098e-6}]"],
  ["2026-12-07T18:55:38.377Z", "[{\"time\":\"2026-12-07T18:54:34+00:00\",\"landed_tips_25th_percentile\":1.24825e-6,\"landed_tips_50th_percentile\":3.2165e-6,\"landed_tips_75th_percentile\":0.000014371,\"landed_tips_95th_percentile\":0.00076843425,\"landed_tips_99th_percentile\":0.001000055,\"ema_landed_tips_50th_percentile\":5.003745357980098e-6}]"],
  ["2026-12-07T18:55:43.854Z", "[{\"time\":\"2026-12-07T18:55:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":3.064e-6,\"landed_tips_75th_percentile\":8.750000000000001e-6,\"landed_tips_95th_percentile\":0.0004798673999999998,\"landed_tips_99th_percentile\":0.0008959734799999994,\"ema_landed_tips_50th_percentile\":2.994312775535745e-6}]"],
  ["2026-12-07T18:56:11.411Z", "[{\"time\":\"2026-12-07T18:55:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":3.064e-6,\"landed_tips_75th_percentile\":8.750000000000001e-6,\"landed_tips_95th_percentile\":0.0004798673999999998,\"landed_tips_99th_percentile\":0.0008959734799999994,\"ema_landed_tips_50th_percentile\":2.994312775535745e-6}]"],
  ["2026-12-07T18:56:16.900Z", "[{\"time\":\"2026-12-07T18:55:31+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":2.3885e-6,\"landed_tips_75th_percentile\":6.937000000000001e-6,\"landed_tips_95th_percentile\":0.00017657740000000027,\"landed_tips_99th_percentile\":0.0006730323000000002,\"ema_landed_tips_50th_percentile\":3.2530293819294338e-6}]"],
  ["2026-12-07T18:56:38.846Z", "[{\"time\":\"2026-12-07T18:55:31+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":2.3885e-6,\"landed_tips_75th_percentile\":6.937000000000001e-6,\"landed_tips_95th_percentile\":0.00017657740000000027,\"landed_tips_99th_percentile\":0.0006730323000000002,\"ema_landed_tips_50th_percentile\":3.2530293819294338e-6}]"],
  ["2026-12-07T18:56:44.307Z", "[{\"time\":\"2026-12-07T18:56:01+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":2.8605e-6,\"landed_tips_75th_percentile\":6.96075e-6,\"landed_tips_95th_percentile\":0.000032500000000000004,\"landed_tips_99th_percentile\":0.00008649999999999997,\"ema_landed_tips_50th_percentile\":5.316254580718609e-6}]"],
  ["2026-12-07T18:57:11.653Z", "[{\"time\":\"2026-12-07T18:56:01+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":2.8605e-6,\"landed_tips_75th_percentile\":6.96075e-6,\"landed_tips_95th_percentile\":0.000032500000000000004,\"landed_tips_99th_percentile\":0.00008649999999999997,\"ema_landed_tips_50th_percentile\":5.316254580718609e-6}]"],
  ["2026-12-07T18:57:17.104Z", "[{\"time\":\"2026-12-07T18:56:32+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.0000000000000002e-6,\"landed_tips_75th_percentile\":6.937000000000001e-6,\"landed_tips_95th_percentile\":0.00003549999999999992,\"landed_tips_99th_percentile\":0.0006990115599999997,\"ema_landed_tips_50th_percentile\":2.2574118120018845e-6}]"],
  ["2026-12-07T18:57:38.950Z", "[{\"time\":\"2026-12-07T18:56:32+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.0000000000000002e-6,\"landed_tips_75th_percentile\":6.937000000000001e-6,\"landed_tips_95th_percentile\":0.00003549999999999992,\"landed_tips_99th_percentile\":0.0006990115599999997,\"ema_landed_tips_50th_percentile\":2.2574118120018845e-6}]"],
  ["2026-12-07T18:57:44.402Z", "[{\"time\":\"2026-12-07T18:57:02+00:00\",\"landed_tips_25th_percentile\":1.064e-6,\"landed_tips_50th_percentile\":2.86e-6,\"landed_tips_75th_percentile\":5.765000000000001e-6,\"landed_tips_95th_percentile\":0.000010848599999999985,\"landed_tips_99th_percentile\":0.000016958520000000005,\"ema_landed_tips_50th_percentile\":2.0151810235061662e-6}]"],
  ["2026-12-07T18:58:11.731Z", "[{\"time\":\"2026-12-07T18:57:02+00:00\",\"landed_tips_25th_percentile\":1.064e-6,\"landed_tips_50th_percentile\":2.86e-6,\"landed_tips_75th_percentile\":5.765000000000001e-6,\"landed_tips_95th_percentile\":0.000010848599999999985,\"landed_tips_99th_percentile\":0.000016958520000000005,\"ema_landed_tips_50th_percentile\":2.0151810235061662e-6}]"],
  ["2026-12-07T18:58:17.238Z", "[{\"time\":\"2026-12-07T18:57:33+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.993e-6,\"landed_tips_75th_percentile\":3.7595e-6,\"landed_tips_95th_percentile\":0.000012127299999999998,\"landed_tips_99th_percentile\":0.00005736055999999992,\"ema_landed_tips_50th_percentile\":3.179056404356465e-6}]"],
  ["2026-12-07T18:58:39.759Z", "[{\"time\":\"2026-12-07T18:57:33+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.993e-6,\"landed_tips_75th_percentile\":3.7595e-6,\"landed_tips_95th_percentile\":0.000012127299999999998,\"landed_tips_99th_percentile\":0.00005736055999999992,\"ema_landed_tips_50th_percentile\":3.179056404356465e-6}]"],
  ["2026-12-07T18:58:45.332Z", "[{\"time\":\"2026-12-07T18:58:03+00:00\",\"landed_tips_25th_percentile\":1.1815e-6,\"landed_tips_50th_percentile\":2.007e-6,\"landed_tips_75th_percentile\":2.5925e-6,\"landed_tips_95th_percentile\":0.00007089999999999993,\"landed_tips_99th_percentile\":0.00009417999999999996,\"ema_landed_tips_50th_percentile\":3.1841463589389567e-6}]"],
  ["2026-12-07T18:59:12.707Z", "[{\"time\":\"2026-12-07T18:58:03+00:00\",\"landed_tips_25th_percentile\":1.1815e-6,\"landed_tips_50th_percentile\":2.007e-6,\"landed_tips_75th_percentile\":2.5925e-6,\"landed_tips_95th_percentile\":0.00007089999999999993,\"landed_tips_99th_percentile\":0.00009417999999999996,\"ema_landed_tips_50th_percentile\":3.1841463589389567e-6}]"],
  ["2026-12-07T18:59:18.241Z", "[{\"time\":\"2026-12-07T18:58:34+00:00\",\"landed_tips_25th_percentile\":1.1562500000000002e-6,\"landed_tips_50th_percentile\":3.0325e-6,\"landed_tips_75th_percentile\":0.0000115,\"landed_tips_95th_percentile\":0.003317050649999985,\"landed_tips_99th_percentile\":0.006216637800000001,\"ema_landed_tips_50th_percentile\":3.447046100461004e-6}]"],
  ["2026-12-07T18:59:40.504Z", "[{\"time\":\"2026-12-07T18:58:34+00:00\",\"landed_tips_25th_percentile\":1.1562500000000002e-6,\"landed_tips_50th_percentile\":3.0325e-6,\"landed_tips_75th_percentile\":0.0000115,\"landed_tips_95th_percentile\":0.003317050649999985,\"landed_tips_99th_percentile\":0.006216637800000001,\"ema_landed_tips_50th_percentile\":3.447046100461004e-6}]"],
  ["2026-12-07T18:59:46.123Z", "[{\"time\":\"2026-12-07T18:59:04+00:00\",\"landed_tips_25th_percentile\":2.007e-6,\"landed_tips_50th_percentile\":0.00001,\"landed_tips_75th_percentile\":0.0000275525,\"landed_tips_95th_percentile\":0.00020669599999999976,\"landed_tips_99th_percentile\":0.0004398609699999986,\"ema_landed_tips_50th_percentile\":6.491892831015632e-6}]"],
  ["2026-12-07T19:00:08.217Z", "[{\"time\":\"2026-12-07T18:59:04+00:00\",\"landed_tips_25th_percentile\":2.007e-6,\"landed_tips_50th_percentile\":0.00001,\"landed_tips_75th_percentile\":0.0000275525,\"landed_tips_95th_percentile\":0.00020669599999999976,\"landed_tips_99th_percentile\":0.0004398609699999986,\"ema_landed_tips_50th_percentile\":6.491892831015632e-6}]"],
  ["2026-12-07T19:00:13.733Z", "[{\"time\":\"2026-12-07T18:59:35+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":5.263e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.0003612490999999993,\"landed_tips_99th_percentile\":0.0007519146199999997,\"ema_landed_tips_50th_percentile\":3.3228293085073755e-6}]"],
  ["2026-12-07T19:00:41.639Z", "[{\"time\":\"2026-12-07T18:59:35+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":5.263e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.0003612490999999993,\"landed_tips_99th_percentile\":0.0007519146199999997,\"ema_landed_tips_50th_percentile\":3.3228293085073755e-6}]"],
  ["2026-12-07T19:00:47.219Z", "[{\"time\":\"2026-12-07T19:00:02+00:00\",\"landed_tips_25th_percentile\":1.0025e-6,\"landed_tips_50th_percentile\":1.3285e-6,\"landed_tips_75th_percentile\":1.7580000000000002e-6,\"landed_tips_95th_percentile\":0.0005187499999999995,\"landed_tips_99th_percentile\":0.0009037500000000004,\"ema_landed_tips_50th_percentile\":1.5462147795958924e-6}]"],
  ["2026-12-07T19:01:09.257Z", "[{\"time\":\"2026-12-07T19:00:02+00:00\",\"landed_tips_25th_percentile\":1.0025e-6,\"landed_tips_50th_percentile\":1.3285e-6,\"landed_tips_75th_percentile\":1.7580000000000002e-6,\"landed_tips_95th_percentile\":0.0005187499999999995,\"landed_tips_99th_percentile\":0.0009037500000000004,\"ema_landed_tips_50th_percentile\":1.5462147795958924e-6}]"],
  ["2026-12-07T19:01:14.709Z", "[{\"time\":\"2026-12-07T19:00:32+00:00\",\"landed_tips_25th_percentile\":1.064e-6,\"landed_tips_50th_percentile\":2.001e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.00001,\"landed_tips_99th_percentile\":0.00001,\"ema_landed_tips_50th_percentile\":2.4260989390588913e-6}]"],
  ["2026-12-07T19:01:42.173Z", "[{\"time\":\"2026-12-07T19:00:32+00:00\",\"landed_tips_25th_percentile\":1.064e-6,\"landed_tips_50th_percentile\":2.001e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.00001,\"landed_tips_99th_percentile\":0.00001,\"ema_landed_tips_50th_percentile\":2.4260989390588913e-6}]"],
  ["2026-12-07T19:01:47.619Z", "[{\"time\":\"2026-12-07T19:01:06+00:00\",\"landed_tips_25th_percentile\":1.015e-6,\"landed_tips_50th_percentile\":4.753e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.001368799999999998,\"landed_tips_99th_percentile\":0.0027121200000000015,\"ema_landed_tips_50th_percentile\":4.34614108918448e-6}]"],
  ["2026-12-07T19:02:09.790Z", "[{\"time\":\"2026-12-07T19:01:06+00:00\",\"landed_tips_25th_percentile\":1.015e-6,\"landed_tips_50th_percentile\":4.753e-6,\"landed_tips_75th_percentile\":0.00001,\"landed_tips_95th_percentile\":0.001368799999999998,\"landed_tips_99th_percentile\":0.0027121200000000015,\"ema_landed_tips_50th_percentile\":4.34614108918448e-6}]"],
  ["2026-12-07T19:02:15.409Z", "[{\"time\":\"2026-12-07T19:01:33+00:00\",\"landed_tips_25th_percentile\":1.337e-6,\"landed_tips_50th_percentile\":2.001e-6,\"landed_tips_75th_percentile\":2.7865000000000003e-6,\"landed_tips_95th_percentile\":0.000011367999999999995,\"landed_tips_99th_percentile\":0.000013921599999999996,\"ema_landed_tips_50th_percentile\":2.0784319646556698e-6}]"],
  ["2026-12-07T19:02:37.516Z", "[{\"time\":\"2026-12-07T19:01:33+00:00\",\"landed_tips_25th_percentile\":1.337e-6,\"landed_tips_50th_percentile\":2.001e-6,\"landed_tips_75th_percentile\":2.7865000000000003e-6,\"landed_tips_95th_percentile\":0.000011367999999999995,\"landed_tips_99th_percentile\":0.000013921599999999996,\"ema_landed_tips_50th_percentile\":2.0784319646556698e-6}]"],
  ["2026-12-07T19:02:43.048Z", "[{\"time\":\"2026-12-07T19:02:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.044e-6,\"landed_tips_75th_percentile\":1.7495e-6,\"landed_tips_95th_percentile\":0.00001,\"landed_tips_99th_percentile\":0.00016468404999999894,\"ema_landed_tips_50th_percentile\":1.150905728163408e-6}]"],
  ["2026-12-07T19:03:10.498Z", "[{\"time\":\"2026-12-07T19:02:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.044e-6,\"landed_tips_75th_percentile\":1.7495e-6,\"landed_tips_95th_percentile\":0.00001,\"landed_tips_99th_percentile\":0.00016468404999999894,\"ema_landed_tips_50th_percentile\":1.150905728163408e-6}]"],
  ["2026-12-07T19:03:15.998Z", "[{\"time\":\"2026-12-07T19:02:34+00:00\",\"landed_tips_25th_percentile\":3.367e-6,\"landed_tips_50th_percentile\":0.00001,\"landed_tips_75th_percentile\":0.00002,\"landed_tips_95th_percentile\":0.0005638303999999988,\"landed_tips_99th_percentile\":0.00095083256,\"ema_landed_tips_50th_percentile\":8.259227098338829e-6}]"],
  ["2026-12-07T19:03:38.465Z", "[{\"time\":\"2026-12-07T19:02:34+00:00\",\"landed_tips_25th_percentile\":3.367e-6,\"landed_tips_50th_percentile\":0.00001,\"landed_tips_75th_percentile\":0.00002,\"landed_tips_95th_percentile\":0.0005638303999999988,\"landed_tips_99th_percentile\":0.00095083256,\"ema_landed_tips_50th_percentile\":8.259227098338829e-6}]"],
  ["2026-12-07T19:03:43.971Z", "[{\"time\":\"2026-12-07T19:03:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.3435e-6,\"landed_tips_75th_percentile\":2.8807500000000003e-6,\"landed_tips_95th_percentile\":0.000038678249999999785,\"landed_tips_99th_percentile\":0.0005971000000000073,\"ema_landed_tips_50th_percentile\":2.7103815699888236e-6}]"],
  ["2026-12-07T19:04:11.395Z", "[{\"time\":\"2026-12-07T19:03:04+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":1.3435e-6,\"landed_tips_75th_percentile\":2.8807500000000003e-6,\"landed_tips_95th_percentile\":0.000038678249999999785,\"landed_tips_99th_percentile\":0.0005971000000000073,\"ema_landed_tips_50th_percentile\":2.7103815699888236e-6}]"],
  ["2026-12-07T19:04:16.864Z", "[{\"time\":\"2026-12-07T19:03:35+00:00\",\"landed_tips_25th_percentile\":1.024e-6,\"landed_tips_50th_percentile\":1.969e-6,\"landed_tips_75th_percentile\":8.259e-6,\"landed_tips_95th_percentile\":0.00015118499999999986,\"landed_tips_99th_percentile\":0.01496677599999998,\"ema_landed_tips_50th_percentile\":5.094436585241211e-6}]"],
  ["2026-12-07T19:04:39.014Z", "[{\"time\":\"2026-12-07T19:03:35+00:00\",\"landed_tips_25th_percentile\":1.024e-6,\"landed_tips_50th_percentile\":1.969e-6,\"landed_tips_75th_percentile\":8.259e-6,\"landed_tips_95th_percentile\":0.00015118499999999986,\"landed_tips_99th_percentile\":0.01496677599999998,\"ema_landed_tips_50th_percentile\":5.094436585241211e-6}]"],
  ["2026-12-07T19:04:44.523Z", "[{\"time\":\"2026-12-07T19:04:06+00:00\",\"landed_tips_25th_percentile\":1.5100000000000002e-6,\"landed_tips_50th_percentile\":6e-6,\"landed_tips_75th_percentile\":0.00001283,\"landed_tips_95th_percentile\":0.00003818099999999998,\"landed_tips_99th_percentile\":0.00032827284000000093,\"ema_landed_tips_50th_percentile\":4.265300046279373e-6}]"],
  ["2026-12-07T19:05:12.451Z", "[{\"time\":\"2026-12-07T19:04:06+00:00\",\"landed_tips_25th_percentile\":1.5100000000000002e-6,\"landed_tips_50th_percentile\":6e-6,\"landed_tips_75th_percentile\":0.00001283,\"landed_tips_95th_percentile\":0.00003818099999999998,\"landed_tips_99th_percentile\":0.00032827284000000093,\"ema_landed_tips_50th_percentile\":4.265300046279373e-6}]"],
  ["2026-12-07T19:05:18.506Z", "[{\"time\":\"2026-12-07T19:04:36+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":0.000025413500000000003,\"landed_tips_75th_percentile\":0.000102459,\"landed_tips_95th_percentile\":0.0243125,\"landed_tips_99th_percentile\":0.037662499999999995,\"ema_landed_tips_50th_percentile\":0.000017035961730071854}]"],
  ["2026-12-07T19:05:41.768Z", "[{\"time\":\"2026-12-07T19:04:36+00:00\",\"landed_tips_25th_percentile\":1.0000000000000002e-6,\"landed_tips_50th_percentile\":0.000025413500000000003,\"landed_tips_75th_percentile\":0.000102459,\"landed_tips_95th_percentile\":0.0243125,\"landed_tips_99th_percentile\":0.037662499999999995,\"ema_landed_tips_50th_percentile\":0.000017035961730071854}]"],
  ["2026-12-07T19:05:47.559Z", "[{\"time\":\"2026-12-07T19:05:02+00:00\",\"landed_tips_25th_percentile\":1.278e-6,\"landed_tips_50th_percentile\":2.683e-6,\"landed_tips_75th_percentile\":9.93725e-6,\"landed_tips_95th_percentile\":0.00013937500000000026,\"landed_tips_99th_percentile\":0.001,\"ema_landed_tips_50th_percentile\":5.519065698617726e-6}]"],
  ["2026-12-07T19:06:10.053Z", "[{\"time\":\"2026-12-07T19:05:02+00:00\",\"landed_tips_25th_percentile\":1.278e-6,\"landed_tips_50th_percentile\":2.683e-6,\"landed_tips_75th_percentile\":9.93725e-6,\"landed_tips_95th_percentile\":0.00013937500000000026,\"landed_tips_99th_percentile\":0.001,\"ema_landed_tips_50th_percentile\":5.519065698617726e-6}]"],
];

function replayFeed(opts = {}) {
  const clock = { wall: 0, mono: 0 };
  let next = null;
  const feed = createLiveTipFloorFeed({
    fetchImpl: async () => ({ ok: true, status: 200, text: async () => next }),
    nowMs: () => clock.wall,
    monoNowMs: () => clock.mono,
    setIntervalFn: () => null,
    clearIntervalFn: () => {},
    ...opts,
  });
  return {
    feed,
    clock,
    async read(atIso, body) {
      clock.wall = Date.parse(atIso);
      clock.mono = clock.wall;
      next = body;
      await feed.refresh();
      return feed.resolve(FIXED);
    },
  };
}
const rowOf = ([, body]) => parseJitoTipFloorBody(body);
const ageAtRead = ([at, body]) => Date.parse(at) - rowOf([at, body]).rowTimeMs;
const capAtFixed = (row) => Object.fromEntries(KEYS.map((k) => [k, row[k] > FIXED[k] ? FIXED[k] : row[k]]));
const ratio = (a, b) => Number(a > b ? a : b) / Number(a > b ? b : a);

test("W69 tip floor thresholds: the defaults are the measured ones (row age 120 s, cache age 60 s, 200x above fixed, no step bound)", () => {
  assert.equal(DEFAULT_LIVE_TIP_FLOOR_MAX_ROW_AGE_MS, 120_000);
  assert.equal(DEFAULT_LIVE_TIP_FLOOR_MAX_AGE_MS, 60_000);
  assert.equal(DEFAULT_MAX_TIP_FLOOR_JUMP_RATIO, 200n);
  assert.equal(DEFAULT_MAX_LIVE_TIP_FLOOR_RAISE_RATIO, 1n, "#822 r4: a live floor is used up to the fixed one, never above");
});

test("W69 tip floor real rows: every genuine row, read when it was really read, resolves LIVE (never the fixed fallback)", async () => {
  // the fixture really exercises what the review found: rows older than 60 s, a > 20x step, a P75 > 20x below fixed and
  // a P95 > 20x above fixed (each fell back before this fix)
  assert.ok(REAL.some((r) => ageAtRead(r) > 60_000), "a genuine row read more than 60 s after its time");
  const distinct = REAL.filter((r, i) => i === 0 || rowOf(r).rowTimeMs !== rowOf(REAL[i - 1]).rowTimeMs);
  const steps = distinct.slice(1).map((r, i) => Math.max(...KEYS.map((k) => ratio(rowOf(r)[k], rowOf(distinct[i])[k]))));
  assert.ok(Math.max(...steps) > 20, "a genuine > 20x step between consecutive rows");
  assert.ok(distinct.some((r) => FIXED.tipFloorP75Lamports > rowOf(r).tipFloorP75Lamports * 20n), "a genuine P75 > 20x below fixed");
  assert.ok(distinct.some((r) => rowOf(r).tipFloorP95Lamports > FIXED.tipFloorP95Lamports * 20n), "a genuine P95 > 20x above fixed");

  const { feed, clock, read } = replayFeed();
  for (const r of REAL) {
    const got = await read(...r);
    assert.equal(got.status.source, "live", `${r[0]}: ${got.status.reason} (row ${Math.round(ageAtRead(r) / 1000)} s old)`);
    // #822 r4: each percentile as published, capped at the owner's fixed floor
    assert.deepEqual(got.floors, capAtFixed(rowOf(r)));
    // still live until the next 10 s refresh
    clock.mono += 10_000;
    assert.equal(feed.resolve(FIXED).status.source, "live", `${r[0]} held one refresh interval`);
  }
});

test("W69 tip floor real rows: the bounds still refuse past the measured cadence and volatility", async () => {
  const oldest = REAL.reduce((m, r) => (ageAtRead(r) > ageAtRead(m) ? r : m));
  const rowMs = rowOf(oldest).rowTimeMs;
  const body = (p50, p75, p95, timeMs = rowMs) =>
    `[{"time":${JSON.stringify(new Date(timeMs).toISOString())},"landed_tips_50th_percentile":${p50},"landed_tips_75th_percentile":${p75},"landed_tips_95th_percentile":${p95}}]`;
  const at = (ms) => new Date(ms).toISOString();

  // row age: a row 120 s old when read is live, 120.001 s is LIVE_READ_STALE; the oldest real row held to 120 s goes stale
  let h = replayFeed();
  assert.equal((await h.read(at(rowMs + 120_000), body("2e-06", "5e-06", "1e-04"))).status.source, "live");
  h = replayFeed();
  assert.equal((await h.read(at(rowMs + 120_001), body("2e-06", "5e-06", "1e-04"))).status.reason, "LIVE_READ_STALE");
  h = replayFeed();
  assert.equal((await h.read(...oldest)).status.source, "live");
  h.clock.mono += DEFAULT_LIVE_TIP_FLOOR_MAX_ROW_AGE_MS - ageAtRead(oldest) + 1;
  assert.equal(h.feed.resolve(FIXED).status.reason, "LIVE_READ_STALE");
  // cache age (SOL_JITO_LIVE_TIP_FLOOR_MAX_AGE_MS): a fresh row whose last good fetch is > 60 s old is stale
  h = replayFeed();
  assert.equal((await h.read(at(rowMs + 1_000), body("2e-06", "5e-06", "1e-04"))).status.source, "live");
  h.clock.mono += 60_001;
  assert.equal(h.feed.resolve(FIXED).status.reason, "LIVE_READ_STALE");

  // upward band: exactly 200x the fixed P95 (0.05 SOL) is live; one lamport more falls back (LIVE_TIP_FLOOR_JUMP)
  h = replayFeed();
  assert.equal((await h.read(at(rowMs + 40_000), body("2e-06", "5e-06", "0.05"))).status.source, "live");
  h = replayFeed();
  const over = await h.read(at(rowMs + 40_000), body("2e-06", "5e-06", "0.050000001"));
  assert.equal(over.status.reason, "LIVE_TIP_FLOOR_JUMP");
  assert.deepEqual(over.floors, FIXED);
  // below fixed is never a jump: Jito's own 1000-lamport minimum (the tip engine never bids under it)
  h = replayFeed();
  assert.equal((await h.read(at(rowMs + 40_000), body("1e-06", "1e-06", "1e-06"))).status.source, "live");

  // a step is judged by the band alone: 1_000 -> 50_000_000 lamports (50000x) is live, the matrix's 0.9 SOL spike is not
  h = replayFeed();
  await h.read(at(rowMs + 40_000), body("1e-06", "1e-06", "1e-06"));
  assert.equal((await h.read(at(rowMs + 50_000), body("1e-06", "1e-06", "0.05"))).status.source, "live");
  const spike = await h.read(at(rowMs + 60_000), body("0.5", "0.6", "0.9"));
  assert.equal(spike.status.reason, "LIVE_TIP_FLOOR_JUMP");
  assert.deepEqual(spike.floors, FIXED);
});

// ---------------------------------------------------------------------------------------------------------------------
// #822 round 4 (Codex): Jito publishes one tip-floor API, so a live floor is never independently confirmed. It may only
// LOWER a bid (each percentile up to the owner's fixed floor); it can never raise one.
// ---------------------------------------------------------------------------------------------------------------------
const nowBody = (p50, p75, p95) =>
  `[{"time":${JSON.stringify(new Date().toISOString())},"landed_tips_50th_percentile":${p50},"landed_tips_75th_percentile":${p75},"landed_tips_95th_percentile":${p95}}]`;

test("#822 r4 feed: one endpoint inflating inside the 200x band never raises a floor above the fixed one", async () => {
  const at = (ms) => new Date(ms).toISOString();
  const t0 = Date.parse("2026-12-07T19:00:00Z");
  const body = (p50, p75, p95) => `[{"time":${JSON.stringify(at(t0))},"landed_tips_50th_percentile":${p50},"landed_tips_75th_percentile":${p75},"landed_tips_95th_percentile":${p95}}]`;
  // 10x / 100x / 150x the fixed floors (0.00015 / 0.006 / 0.0375 SOL): inside the band, so the old feed bid them
  for (const [p50, p75, p95] of [["0.00015", "0.006", "0.0375"], ["0.000015", "0.006", "0.006"], ["0.000001", "0.000002", "0.05"]]) {
    const got = await replayFeed().read(at(t0 + 40_000), body(p50, p75, p95));
    assert.equal(got.status.source, "live");
    for (const k of KEYS) assert.ok(got.floors[k] <= FIXED[k], `${k} ${got.floors[k]} > fixed ${FIXED[k]} (${p50}/${p75}/${p95})`);
  }
  // honest lower floors are used exactly as published (the savings the live feed exists for)
  const low = await replayFeed().read(at(t0 + 40_000), body("0.000002", "0.00001", "0.0001"));
  assert.deepEqual(low.floors, { tipFloorP50Lamports: 2_000n, tipFloorP75Lamports: 10_000n, tipFloorP95Lamports: 100_000n });
  assert.equal(low.status.reason, "FRESH");
  // a fixed floor that is not an exact integer is no ceiling: fail closed to the fixed floors
  const h = replayFeed();
  await h.read(at(t0 + 40_000), body("0.000002", "0.00001", "0.0001"));
  assert.equal(h.feed.resolve({ ...FIXED, tipFloorP75Lamports: 60_000 }).status.reason, "FIXED_TIP_FLOOR_INVALID");
});

test("#822 r4 runner: the production feed never lets one endpoint raise the bid; honest lower floors still lower it", async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "w69-r4-tip-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const env = { SOL_JITO_LIVE_ARMED: "0", SOL_JITO_LIVE_TIP_FLOOR: "1" };
  const cfg = loadRunnerConfig(env, { stateDir: dir, useSample: true });
  const scan = async (tipFloorFeed) =>
    (await runScanOnce({ env, config: cfg, ...(tipFloorFeed ? { tipFloorFeed } : {}), lstOpportunities: [SAMPLE_LST_CLMM_OPPORTUNITIES[0]], obligations: [] })).lstSummary.results[0];
  const feedOf = async (text) => {
    const feed = buildRunnerTipFloorFeed(loadRunnerConfig(env), {}, async () => ({ ok: true, status: 200, text: async () => text }));
    await feed.refresh();
    return feed;
  };
  const fixed = await scan(null);
  assert.equal(fixed.executable, true, fixed.reason);
  // a single endpoint reports P75 = 0.006 SOL (100x the fixed 60,000): the bid is the fixed-floor bid, not raised
  const inflated = await scan(await feedOf(nowBody("0.00015", "0.006", "0.0375")));
  assert.equal(inflated.executable, true, inflated.reason);
  assert.equal(inflated.jito.tipFloorAnchorLamports, fixed.jito.tipFloorAnchorLamports);
  assert.equal(inflated.jito.optimalTipLamports, fixed.jito.optimalTipLamports);
  assert.equal(inflated.netProfitLamports, fixed.netProfitLamports);
  // honest baseline: a quiet market's real P75 (10,000 lamports) is used, so the bid never exceeds the fixed one
  const quiet = await scan(await feedOf(nowBody("0.000002", "0.00001", "0.0001")));
  assert.equal(quiet.executable, true, quiet.reason);
  assert.equal(quiet.jito.tipFloorAnchorLamports, 10_000n);
  assert.ok(quiet.jito.optimalTipLamports <= fixed.jito.optimalTipLamports);
});
