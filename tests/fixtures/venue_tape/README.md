# Venue tape fixtures

One websocket text frame per line, used by `tests/test_venue_tape.py` to test the parsers in
`apex/strategies/production_rescore/venue_tape.py` offline.

* `hyperliquid.jsonl`: frames rebuilt from the values the 2026-11-26 track E sampler recorded on the
  PC (`research_data/E_cross_venue/raw/E_hl_l2.jsonl`, `E_hl_bbo.jsonl`, `E_hl_trd.jsonl`: same coin,
  block times, prices and sizes), in the frame layout of the HL WebSocket docs. Hashes are zeroed.
* `binance_spot.jsonl`, `binance_usdm.jsonl`, `bybit_linear.jsonl`, `okx.jsonl`: these hosts are
  blocked from the PC, so the frames follow the payload layouts in each venue's public WebSocket
  documentation, with prices/times set near the E sample hour. They are **not** recorded from the
  venue. The first server run with `--keep-raw` should replace them with recorded frames.
