// W68 PR #769 fix round 2: the reference stream reports every close of its current socket, so the runner's push gate
// goes down at once (markDown) and the poll fallback resumes on its next tick instead of after the 5 s stale window.
// Offline: fake WebSocket, injected clock.
import test from "node:test";
import assert from "node:assert/strict";

import { createLiveRefPriceStreamAdapter } from "../../oracle_lag_watcher.mjs";
import { createPushHeadGate, createPushTriggerSet } from "../../../keepers_evm/push_trigger.mjs";

const PRICE_ID = "ff".repeat(32);

class FakeWs {
  static all = [];
  constructor(url) {
    this.url = url;
    this.h = {};
    this.closed = false;
    FakeWs.all.push(this);
  }
  addEventListener(type, fn) { this.h[type] = fn; }
  send() {}
  close() { this.closed = true; }
}

test("ref stream close -> onClose -> gate.markDown(): the poll fallback is due on the next tick, clock unmoved", () => {
  FakeWs.all.length = 0;
  const t = 1_800_000_000_000;
  const gate = createPushHeadGate({ label: "ref_stream:pyth_hermes", unit: "update", expectedIntervalMs: 1_000, staleAfterMs: 5_000, gapDetection: false, now: () => t });
  const push = createPushTriggerSet({ gates: [gate], coversAllChains: true, pollMs: 1_000, now: () => t });
  let closes = 0;
  const stream = createLiveRefPriceStreamAdapter({
    url: "wss://hermes.example.invalid/ws",
    protocol: "pyth_hermes",
    priceIdToSymbol: { [`0x${PRICE_ID}`]: "ETH" },
    WebSocketImpl: FakeWs,
    reconnectDelayMs: 60_000,
    env: { ORACLE_REBASE_LIVE_ARMED: "0" },
    onClose: () => {
      closes += 1;
      gate.markDown(); // exactly what oracle_rebase_runner wires
    },
  });
  try {
    assert.equal(gate.offer({}), true);
    assert.equal(push.onPollTick(), false, "a live stream suppresses the poll");
    FakeWs.all[0].h.close?.();
    assert.equal(closes, 1);
    assert.equal(gate.health().state, "disconnected");
    assert.equal(push.onPollTick(), true, "the poll resumes on the very next tick");
  } finally {
    stream.close();
  }
  FakeWs.all[0].h.close?.(); // a close after close() (shutdown) is not reported
  assert.equal(closes, 1);
});
