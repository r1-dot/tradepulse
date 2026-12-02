# TradePulse — Binance Token Scanner

## Original Problem Statement
Scan all ~669 Binance USDT tokens across 15 timeframes (1s, 5s, 15s, 30s, 1m, 5m, 15m, 30m, 1h, 2h, 4h, 1d, 4d, 7d, 10d). Dashboard always shows how many trades have been made per token. White background. Integrate Binance, Etherscan, Blockchain.com, CoinMarketCap, CoinGecko, Coinbase APIs.

## User Choices
- Metric per token: number of trades only
- Scan all USDT trading pairs (~671 live)
- Auto-refresh every 1 second
- Show all 15 timeframes (approximate where history insufficient)
- White background

## Architecture
- **Backend** (FastAPI, `/app/backend/server.py`): async background poller hits `data-api.binance.vision /api/v3/ticker/24hr` every ~1s (api.binance.com is geo-blocked from this server). Each symbol's monotonic `lastId` is snapshotted into fine (1s cadence, ~6min) + coarse (5min cadence, ~11d) rolling histories. Trade count for any window = `lastId_now − lastId_(now−window)` → **exact**. 1d uses the exact 24h `count`. Windows lacking history scale from 24h count (`approx=true`) and become exact as history accumulates.
- **Frontend** (React, `/app/frontend/src/pages/Scanner.jsx`): polls `/api/tokens?timeframe=` every 1s, renders a virtualized (@tanstack/react-virtual) high-density table of all pairs with tick-flash animation. Swiss/Bloomberg light theme, JetBrains Mono tabular numbers.
- **External APIs**: Coinbase (BTC/ETH/SOL spot), Blockchain.com (BTC tx/hashrate), CoinGecko (global mcap/dominance — needs key to avoid 429), CoinMarketCap (optional key, mcap fallback), Etherscan (optional key, ETH gas).

## Implemented (2026-06)
- **Order-book smart straddle (2026-06)**: new `obStraddleEnabled` toggle (Binance + SIM). Continuously (3s throttle) arms straddles on the top-volume tracked symbols (cap `obStraddleMaxSymbols` 1–50, respects volume band + max-open headroom) using live order-book walls: LONG stop just above the biggest ask wall, SHORT just below the biggest bid wall, floored by `straddleEntryPct`; order-book imbalance pulls the heavier side's trigger toward mark for fast fills. OCO fill via the existing straddle loop. Helpers `_orderbook_walls`/`_arm_ob_straddles`. UI card below the Straddle system. Tests: `tests/test_ob_straddle.py` (6).
- **Fixed TP/SL system (2026-06)**: when Smart Trailing TP is OFF, every filled position exits at fixed `tpPct`/`slPct` from entry. UI "Fixed TP / SL" card with ACTIVE/INACTIVE badge. Tests: `tests/test_fixed_tpsl.py` (5).
- **Futures IOC / slippage system (2026-06)**: Binance USD-M-only. A slippage box >0 (`futLongBufferPct`/`futShortBufferPct`, 0.00000001%–5%) registers a pending trigger (LONG −buf% below mark / SHORT +buf% above); on trigger a plain MARKET order fires; auto-cancels after configurable `futPendingTimeoutSec` (1–300s). Tests: `tests/test_futures_buffers.py` (9).
- **Profit/Loss trade counters (2026-06)**: daily `wins`/`losses` counters (PnL>0 = win, <0 = loss), incremented in both close paths, reset on daily rollover/manual reset, exposed in `/api/bot/status`; two cards + win-rate bar in BotPanel.
- **Dual-side straddle (2026-06)**: `straddleDualSide` toggle (Binance + SIM). Both ±offset legs open independently (no OCO cancel) under composite keys `SYM#L`/`SYM#S`, each on Smart Trailing TP. Tests `tests/test_straddle_dualside.py` (5).
- **Perp market data switch (2026-06)**: scanner data from Binance USD-M futures via `www.binance.com/fapi`; symbols shown as `ETHUSDT Perp`.
- **Trade Amount Band filter (2026-06)**: bot gate on alert-log trade amount, band $1,000–$100,000,000 (applied only when a positive amount is present). Tests `tests/test_trade_amount_band.py` (7).
- Real-time trade-count engine across all 15 timeframes for ~671 USDT pairs (exact via lastId diff)
- `/api/tokens` (timeframe, search, sort, limit), `/api/token/{symbol}`, `/api/engine/status`, `/api/timeframes`, `/api/market-overview`
- Virtualized dashboard: market-overview strip, 15 timeframe pills, sortable/searchable table, live status, 1s auto-refresh, footer aggregates
- **Trade Alerts** (client-side): thresholds 50/100/200/300/400/500/600/700/800/900/1000/1300/1500/2000; row highlight + bell flag, toast + audio beep on new crossings, "Only alerts" filter, mute toggle, live alert count in header/footer
- Tested: 22/23 backend (iter1), 100% frontend alerts (iter2)

## Known Gaps / Notes
- CoinGecko rate-limits (429) without an API key → Total Mkt Cap/Dominance/Active Coins show "—". Add COINGECKO_API_KEY or COINMARKETCAP_API_KEY.
- Etherscan/CoinMarketCap tiles need keys (graceful "—" without).
- Long timeframes (4d/7d/10d) show `approx` until enough runtime history accumulates.

## Implemented (2026-08) — Session 2
- **Delta token stream** (`GET /api/tokens/delta`): sends full ordered symbol list every tick but only the rows that changed (positional arrays `[price, change, quoteVol, trades, sideNum, trades24h]`). Keyed by `sid` + query signature; param change → full refresh. Cuts bandwidth on top of gzip. Frontend (`Scanner.jsx`) rebuilds rows from a persistent `rowMapRef`. Classic `GET /api/tokens` kept for back-compat.
- **Star-mark system**: per-row star button + `starred-only-toggle`, persisted in `localStorage`. When ≥1 token is starred, ONLY starred tokens feed the Auto-Trade Bot (`botSignals` filtered before POST /api/bot/signal).
- **Hard max-loss-per-trade cap** (`maxLossPerTradeUsdt`, default 0.0002 USDT): `process_bot` force-closes any position the instant unrealized loss hits the cap — overrides TP/SL, auto-exit and every other rule (runs even when autoExit is off). Editable in BotPanel (`bot-max-loss`). Journal reason = `max-loss-cap`.
- **Market-overview enrichment**: Etherscan key added → ETH gas (migrated to Etherscan **V2** `chainid=1` endpoint); Blockchain.com key added → new **BTC Block height** tile (`mo-block`).
- Verified: 8/8 backend pytest + full frontend flow (iteration_11.json), 100%.

## Implemented (2026-09) — Session 2b
- **Bot low volume bands**: min/max volume-band dropdowns now include sub-million bands `$50K / $100K / $300K / $600K / $900K / $1M` in addition to $5M–$900M (`BOT_VOL` in `BotPanel.jsx`, `fmtM` handles <1M as K, option values `Math.round(m*1e6)`).
- **Alert-history trade volume**: every logged alert now records `tradeVol` = estimated USD volume of the counted trades (`trades × quoteVol/trades24h`), shown as `≈$X · N tr` beside the 24h volume and added as a "Trade Vol" column in the PDF export (`Scanner.jsx`). Verified live via screenshot.
- **Alert-history Buy/Sell running totals**: two summary sections at the top of the Alert History panel — Buying·total and Selling·total — each showing Σ trades + Σ traded USD across all logged alerts, plus a net-pressure bar (`Net → BUYING/SELLING %`). Accumulates over time so dominant side/direction is visible at a glance (`alertTotals` memo in `Scanner.jsx`).
- **Alert-history per-token totals ("By token" view)**: `Log`/`By token` toggle in the panel; the By-token view keeps each token's bought vs sold totals separately (trades + USD) with a per-token net bar + BUYING/SELLING verdict, sorted by total traded volume (`tokenTotals` memo, `historyView` state). Verified live via screenshot (ETH 212/0→BUYING, BTC 60/91→SELLING).

## Implemented (2026-09) — Session 2c: STRADDLE SYSTEM
- **Straddle System** in the Auto-Trade Bot: on a volume-spike alert, arms a LONG stop-entry at `+straddleEntryPct%` and a SHORT stop-entry at `−straddleEntryPct%` of the mark. Whichever price hits first fills and opens a position; the opposite leg is cancelled (OCO). Each filled leg gets its own TP (`straddleTpPct`) / SL (`straddleSlPct`). Ranges: entry 0.000001–5%, TP 0.01–10%, SL 0.0001–5%. Un-filled straddles auto-cancel after `STRADDLE_EXPIRY`=600s.
- Added full **short-side** support: `_open_position(side, tp_price, sl_price, source)`, side-aware PnL in `_close_position` (cover), side-aware TP/SL + hard max-loss in `process_bot`, `_hl_market_open(is_buy)`. Shorts run in Sim + Hyperliquid only (Binance spot logs "long-only, short leg skipped").
- Backend: `BOT['straddles']`, `handle_signal` straddle-arm branch, straddle-fill loop in `process_bot`, `pendingStraddles` + position `side`/`source` in `_bot_status`, clamps + config fields, `close-all` clears straddles.
- Frontend `BotPanel.jsx`: Straddle section (toggle + Entry±/TP/SL), position L/S side badges, "Armed straddles" block, straddle/fill/cover journal lines.
- Verified: iteration_12.json — 7/7 backend pytest + full frontend lifecycle, 100%, no bugs. Safe defaults restored.
- Note (backlog): pending straddles occupy `maxOpenPositions` slots until filled/expired; consider a separate `maxPendingStraddles` cap.

## Implemented (2026-09) — Session 2d: Hyperliquid PERPS live trading
- **Hyperliquid keys added** to backend/.env (HYPERLIQUID_ACCOUNT_ADDRESS `0x8117…1856`, HYPERLIQUID_PRIVATE_KEY, mainnet). `/api/hyperliquid/account` authenticates OK. NOTE: account balance is $0 USDC — must deposit before live orders fill (HL ~$10 min notional).
- **PERPS confirmed** (coin names via `Info.meta()` perp universe, not spot pairs).
- **`hyperliquid_converter.py`** (new): `load_hl_meta` (coin→szDecimals + maxLeverage), `convert_binance_to_hyperliquid` (filters coins not on HL, maps 1000X→kX), `round_size`/`round_price` (fixes `float_to_wire` — size→szDecimals, price→5 sig-fig & ≤6-szDecimals dp), `get_rounded_size_and_price`. 233 coins loaded; unlisted (ARKM/DIA/RED/OPEN/XAUT/NEIRO/DEXE) skipped + logged once.
- **Long/short entries**: BUY→LONG, SELL→SHORT (perps), market orders; opposite signal on an open position closes it (reverse-signal). Verified SIM (sell BTC→short, buy SOL→long).
- **Leverage + margin**: config `hlLeverage` (1–40, clamped to each coin's max) + `hlCrossMargin` (default Cross). Applied per-coin via `exchange.update_leverage` before each order. UI controls in BotPanel (Hyperliquid → Leverage input + Cross/Isolated toggle). User sets leverage manually.
- Verified: converter unit-tested, backend starts clean, SIM long/short works, UI renders. Live execution pending USDC deposit.

## Bug RCA (2026-09) — "User or API Wallet 0x8117… does not exist"
- **Not a key swap.** `_get_hl_exchange` init is correct (signer=private key, account_address=main). Verified via new `/api/hyperliquid/diagnose`: the wallet derived from HYPERLIQUID_PRIVATE_KEY == HYPERLIQUID_ACCOUNT_ADDRESS == 0x8117…1856, and that address has **no Hyperliquid account (accountValue 0.0, "does not exist")**.
- **Root cause**: the configured wallet has no funded HL account. Either 0x8117 is an API/agent wallet whose real MAIN funded wallet address is different & missing, or 0x8117 is the user's main wallet that was never funded.
- **Fixes** (verified iteration_13.json, backend 100%): (1) `/api/hyperliquid/diagnose` endpoint with actionable hint; (2) HL-init debug log (Main vs derived, net); (3) env fallbacks HYPERLIQUID_SECRET_KEY / HYPERLIQUID_MAIN_WALLET; (4) mainnet enforced; (5) graceful journal 'error' on live HL failure (bot never crashes); (6) throttled 'skip' journal log when a live signal is dropped by the volume band (observability).
- **User action required**: fund 0x8117 on Hyperliquid, OR set HYPERLIQUID_ACCOUNT_ADDRESS to the correct funded MAIN wallet if 0x8117 is an agent key. Rotate the key (shared in chat).

## Bug fix (2026-09) — Symbol format + KeyError crash
- Report: bot appeared to send Binance pairs (CRVUSDT) to Hyperliquid. Reality: base was already extracted; the journal LABEL showed the pair, and the actual error was the unchanged unfunded-wallet error. Fixes (verified iteration_14.json, 100%):
  - `hyperliquid_converter.convert_binance_to_hyperliquid` now strips trailing quote assets (USDT/USDC/BUSD/FDUSD/TUSD/USD) so a full pair maps to the base; added public `strip_quote`.
  - New `GET /api/hyperliquid/resolve?symbols=` shows the exact HL coin per Binance symbol (BTCUSDT→BTC … 1000PEPEUSDT→KPEPE, unlisted→null).
  - Fixed a real `KeyError('UNIUSDT')` crash: `_open_position` now derives base safely (`STATE.latest.get(sym).base or strip_quote(sym)`).
  - Live HL error journal now shows the base coin ('CRV') + "HL sent coin 'CRV'" instead of the Binance pair.
- Still blocked by the unfunded/incorrect wallet — real fills need the correct funded MAIN wallet.

## Feature/Fix (2026-09) — Straddle TP/SL now enforced + native HL trigger orders
- Report: straddle opened positions on Hyperliquid but TP (target) / SL never closed them. Root cause: TP/SL monitor was gated by the global `autoExit` toggle, so straddle positions with autoExit OFF were never exited.
- Fix (verified iteration_15.json, 100%):
  - `process_bot` TP/SL loop now ALWAYS runs for `source=='straddle'` positions regardless of `autoExit` (`if not (_auto or source=='straddle'): continue`). Closes via HL market-close (live) / SIM. Non-straddle positions still obey `autoExit` (regression confirmed).
  - LIVE entries now also place NATIVE reduce-only TP/SL **trigger orders** on Hyperliquid (`order(order_type={'trigger':{triggerPx,isMarket:True,tpsl}}, reduce_only=True)`) via `_hl_place_tpsl`, so the exchange itself closes at target/stop. `_hl_cancel_coin` clears orphaned triggers on close/before re-entry. New config `hlNativeTpsl` (default true).
  - Verified in SIM: DOGEUSDT straddle SHORT closed via `cover take-profit` with autoExit OFF. Native trigger orders can't be exercised until the HL wallet is funded ($0).

## Feature (2026-09) — Configurable entry price buffer (slippage)
- New `hlSlippagePct` config (percent, default 0.0001, clamped 0–5%) passed as `slippage` to Hyperliquid `market_open`, so the market order is priced aggressively enough to fill within milliseconds. Adjustable box in BotPanel → Hyperliquid ("Entry buffer %", data-testid `bot-hl-slippage`). Verified: config round-trips + clamps (99→5.0); UI box renders. Applies to LIVE entries (exits keep a safe default so they always fill).

## Feature (2026-09) — HYBRID POWER SYSTEM
- New module `backend/hybrid_power.py`: 300s per-coin trade buffer, `NORMAL_AVG={BTC:800,ETH:600,HYPE:200,PURR:80,JEFF:60}`, `update(coin,amount_usd,side,ts,count)`, `get_signal(coin,vol_24h,params)` → power_1m/power_1s/power_5s/avg_1m/buy_1m/buy_1s + LONG/SHORT/None per spec thresholds.
- Fed each second in `_process_hybrid` from scanner deltas (estimated per-second USD, dominant side, count) for a top-40-by-vol + NORMAL_AVG watchlist.
- Config (clamped): `hybrid_toggle` (default ON), `sl_percent` 0.3–1.5/0.8, `tp_percent` 0.8–4.0/2.0, `min_power_1m` 0.4–1.0/0.6, `max_power_1m` 1.2–2.5/1.8, `burst_power` 0.03–0.15/0.06. `GET /api/hybrid` returns config+rows+normalAvg.
- Execution (only when toggle ON + bot enabled): opens **Isolated 3x** via `_open_position(source='hybrid', leverage=3, is_cross=False)` with slider SL/TP; hybrid positions get always-on TP/SL enforcement.
- Dashboard: `HybridPanel.jsx` (via "Hybrid Power" header button) — header, toggle, 5 live sliders, table Coin|pwr1m|pwr1s|pwr5s|avg|buy%|SIGNAL (top 40, 1s refresh).
- Verified: iteration_16.json 13/13 backend + UI screenshot. Organic signals need a real volume burst (rare); live execution also pending HL wallet funding.

## Known Gaps / Notes (Session 2)

## Feature/Fix (2026-09) — Whale Orderbook-Delta Filter + Smart Trailing TP
- Fixed fake-trade losses on hybrid signals by adding a real orderbook confirmation + trailing exits.
- **Orderbook Delta filter** (`_orderbook_delta` via data-api.binance.vision /api/v3/depth top-10): buy_wall=Σbid$, sell_wall=Σask$; LONG needs delta_long=buy/sell ≥ `minDeltaLong`(1.5), SHORT needs delta_short=sell/buy ≥ `minDeltaShort`(1.5). Hybrid entry gated by `minPwr1m`(0.65) + buy/sell%≥75 + delta. Config `obDeltaFilter`(ON). Journal: `HYBRID LONG TRX pwr1m .. buy ..% delta 2.1 -> TRADE|SKIP`; SKIP also logs `SKIP <coin> .. - WEAK WALL` and does NOT enter. Debug: `GET /api/hybrid/orderbook?symbol=`.
- **Smart Trailing TP** (replaces fixed TP; `_update_trailing` + `hybrid_power.trail_stop_offset`): initial SL −`trailInitialSlPct`(0.30%); at peak≥`trailSecure`(0.40%) → SL=entry+`trailBE`(0.05%) ("SECURED BE+"); then trail up in `trailStep`(0.5%) increments (offset=max(be, peak−step+be)) → +0.90%→+0.45%, +1.40%→+0.95%; exit on `trailCallback`(0.30%) drop from peak → reason `trail-exit +X%`. Config `trailEnabled`(ON), `trailLock`(50, informational). Applies to all bot positions where tpPrice is None.
- UI: HybridPanel gains "Enable Orderbook Delta Filter" checkbox + Min Delta LONG/SHORT + Min PWR1m, and a Smart Trailing TP section (Initial SL/Secure/BE/Step/Lock/Callback); fixed TP slider removed.
- Verified: iteration_17.json 15/15 backend (orderbook endpoint, trailing math, config+clamps, no-crash) + UI screenshot. Organic hybrid signals are burst-dependent; live fills still pending HL wallet funding.

- User-supplied Binance/Hyperliquid values from last prompt were partial (Binance single key w/o secret; HL value was an address, not a private key). Existing working Binance key+secret in `.env` left untouched; live trading still requires deploy (api.binance.com 451 on preview) + funded HL collateral.
- `_TOKEN_SESSIONS` pruned at 120s; consider LRU cap if many idle tabs (low priority).

## Feature (2026-06) — Straddle System uses Smart Trailing TP (shared with Hybrid)
- Straddle filled legs no longer use fixed straddleTpPct/straddleSlPct. On fill they open with `tp_price=None` + a tight initial stop (`trailInitialSlPct`), then route through `_update_trailing()` — same Smart Trailing TP as Hybrid, using the SHARED global trail* config (trailInitialSlPct/trailSecure/trailBE/trailStep/trailCallback/trailEnabled). Works for both long & short legs.
- Straddle-arm journal message now says "Smart Trailing TP (init SL X%)" instead of fixed TP/SL.
- Frontend BotPanel Straddle section: removed the fixed TP/SL NumFields (kept Entry±); added read-only "Exits · Smart Trailing TP" summary (`bot-straddle-trailing-summary` / `bot-straddle-trailing-values`) showing the live shared trail params + a note pointing to the Hybrid panel's Smart Trailing controls.
- CRITICAL bug fixed (testing agent, iteration_18): `_open_position` default-TP guard was `tp_price is None OR sl_price is None` → overwrote the explicit `tp_price=None` from straddle/hybrid callers with a fixed TP, so trailing never engaged. Changed to `AND` (defaults only when neither supplied). Both straddle & hybrid now correctly trail.
- Fixed BotPanel open-positions row crash: `p.tpPrice.toPrecision(5)` → null-guarded (`tpPrice ? … : "trail"`, `slPrice ? … : "—"`) since trailing positions have null tpPrice.
- Note: straddleTpPct/straddleSlPct still declared in BOT_DEFAULTS/BotConfigUpdate but are now DEAD (unused on fill) — harmless.
- Verified: iteration_18.json — 27/27 backend pytest (5 new straddle-trailing + 22 regression) + straddle UI spec 100%.

## Bug fix (2026-06) — LIVE straddle short: native TP/SL crash ("NoneType * float")
- Report: a LIVE straddle SHORT opened but native TP/SL failed with "unsupported operand type(s) for *: 'NoneType' and 'float'", leaving the position protected only by the software monitor.
- Root cause: the Smart Trailing TP change passes `tp_price=None` (trailing manages upside). `_open_position` still called `_hl_place_tpsl(..., tp_px=None, sl_px=...)`, and inside it computed `trig_r * float` on the None TP leg → crash. Native SL never placed.
- Fixes (verified test_hl_tpsl_none.py 4/4 + regression 12/12):
  - `_hl_place_tpsl` now SKIPS any None leg — places only the provided trigger(s). Trailing positions get a native SL (initial stop) on the exchange for downtime protection; the software monitor trails tighter.
  - `_hl_market_open` fill price falls back to `_HL['info'].all_mids()` when `avgPx` is missing/0 (never stores a 0/None fill).
  - Null-safe TP/SL journal logging ("trail" / "—").
- NOTE: the position already open before this fix has no exchange-side SL — only the software monitor. Fix applies to all subsequent entries.

## Feature (2026-06) — Trailing stop mirrored ON-EXCHANGE (Hyperliquid)
- Each time the software trail steps the locked stop UP (SECURED BE+ and every TRAIL SL step), the native reduce-only SL trigger on Hyperliquid is cancelled and re-placed at the new stop via `_hl_sync_stop()`, so the exchange always holds the latest trailed stop (survives app/server downtime). Longs & shorts.
- Only fires on discrete lock step-ups (not the continuous callback drift) to avoid spamming the exchange every tick. LIVE Hyperliquid only; no-op in SIM. Stored on `pos['nativeSlPrice']`.
- Verified: tests/test_trailing_native_sync.py 2/2 + tests/test_hl_tpsl_none.py 4/4 (fully mocked exchange, NO real orders).

## Bug fix (2026-06) — BIGTIME live: duplicate SLs + NoneType fill (cancel-replace)
- Report + screenshot: BIGTIME-USDC short had 5 stacked native SL triggers on Hyperliquid, plus a "native TP/SL failed (NoneType and float)" log.
- Root causes:
  1. Duplicate SLs: `_hl_cancel_coin` used `info.open_orders()`, which does NOT return untriggered trigger/stop orders — so old SLs were never cancelled and stacked as the short trailed down.
  2. NoneType fill: fill price could resolve to None/0 in some SDK response shapes and downstream `fill * pct` / trigger math could hit a None.
- Fixes (verified tests/test_bigtime_fixes.py 3/3 + regression 9/9, fully mocked — NO real orders):
  - `_hl_cancel_coin` now queries `frontend_open_orders()` (includes trigger orders) with `open_orders()` fallback, dedupes oids, cancels ALL orders for the coin → true CANCEL-REPLACE. Called before every native SL placement (entry + trailing move + sync).
  - `_hl_market_open` fill price parsed robustly: `filled.avgPx` → `data.fills[0].px` → `data.avgPx` → `all_mids()` fallback → mark; always returns a float, never None/0-as-None.
  - `_hl_place_tpsl` casts each trigger to float and skips None/≤0 legs (no more `None * float`).
  - New `POST /api/bot/sync-stops` + BotPanel "Sync native stop" button (`bot-sync-stops`): for each LIVE HL position, cancel-replace to leave exactly ONE native SL at the current stop price. SIM/non-HL = safe no-op.
- NOTE: the fix prevents future stacking. Already-stacked SLs on the exchange can be cleared by "Close all", by "Sync native stop" (once the bot tracks the position), or manually in the Hyperliquid app.

## Bug fix (2026-06) — BABYUSD: duplicate SLs STILL stacking (bulletproof cancel-replace)
- Report + screenshot: BABYUSD short had 3 stacked native SLs (0.011705 / 0.011685 / 0.01166) despite the prior frontend_open_orders fix.
- Deeper root cause: (a) `frontend_open_orders` items can be FLAT or nested under `"order"` depending on SDK route — the coin match only checked the flat `o["coin"]`, so it silently matched nothing; (b) coin case could differ; (c) no deterministic per-order tracking and no post-place verification, so any missed cancel stacked.
- Bulletproof fix (tests/test_bigtime_fixes.py 5/5 + regression 10/10, fully mocked — NO real orders):
  - `_hl_place_tpsl` now returns `[{tag,status,oid}]`; the SL `oid` is tracked on the position (`pos['nativeSlOid']`, `pos['nativeSlPrice']`) at entry AND on every trailing move.
  - New `_hl_list_orders(coin)` matches coin CASE-INSENSITIVELY and handles BOTH flat and `{'order':{...}}` shapes; `_hl_cancel_coin` uses it to cancel all resting+trigger orders for the coin.
  - `_hl_sync_stop` = CANCEL-REPLACE: cancel all stale triggers → place ONE fresh SL → `_hl_dedupe_sl()` verifies only one SL survives (cancels any extra, keeps newest oid).
  - Logs the requested line: `CANCELED old SL {price} -> PLACED new SL {price} (cancelled N stale, oid=…)`. Works for ALL coins.

## Bug fix (2026-06) — CRITICAL desync: bot logged COVER but position still open on exchange
- Report + screenshot (METUSD): journal showed "COVER MET @ 0.23740 pnl +0.0208 trail-exit" yet the short was still LIVE on Hyperliquid with 2 SL triggers.
- Root causes in `_close_position`: (1) it popped the position from tracking BEFORE confirming the close, so a failed close left an orphan + a FALSE exit log; (2) `_hl_market_close` only checked the top-level `status`, not inner `statuses[].error` — a reduce-only close REJECTED by the exchange (blocked by the resting SL triggers) looked "ok"; (3) triggers were cancelled AFTER the close instead of before, so they blocked the reduce-only market close.
- Fixes (tests/test_desync_reconcile.py 6/6 + regression 15/15, fully mocked — NO real orders):
  - `_close_position`: cancel triggers FIRST → send real market close → VERIFY flat via `user_state` (retry once) → re-cancel stragglers. Only removes tracking + logs exit AFTER confirmed flat. If still open: keeps tracking, sets `closeIntents`, logs a clear error (no false exit).
  - `_hl_market_close` now raises on inner `statuses[].error`.
  - New `reconcile_hl()` runs every `hlReconcileSec` (default 10s, LIVE HL only): compares bot vs exchange (`user_state`) and logs `DESYNC DETECTED` while fixing — tracked-but-flat → reconciled exit; untracked-open → adopted into tracking (Smart Trailing manages); orphan triggers on flat coins → cancelled. Config: `hlReconcile` / `hlReconcileSec`.
  - Real exchange PnL: `_bot_status` now exposes per-position `exUPnl` + top-level `exchangeUnrealizedPnl` from `user_state`; BotPanel shows exchange PnL (with paper PnL secondary) and an "Unrealized (exch)" stat.

## Enhancement (2026-06) — Faster desync detection (500ms position monitor)
- Report: occasional "DESYNC DETECTED" when a native SL/TP fires on Hyperliquid but the bot only noticed at the next 10s reconcile (trade still profited).
- Changes:
  - New `fast_position_monitor()` background task: while ANY live HL position is open it polls `user_state` every `hlFastMonitorMs` (default 500ms, clamp 200-5000) and reconciles exchange-side closes near-instantly — shrinks the desync window from ~10s to ~0.5s. Idle-sleeps 2s when no live position.
  - Refactored the "tracked-but-flat" logic into shared `_reconcile_flat()` (used by both the fast monitor and the slow `reconcile_hl`), with a 3s entry GRACE period so a freshly-opened position isn't falsely reconciled due to exchange propagation lag.
  - Re-classified a clean exchange close from an alarming `DESYNC DETECTED` error into a normal `exit` log: "{coin} closed on exchange (native SL/TP fired) — reconciled exit @ px (pnl …)". True mismatches (untracked-open adoption, failed close retries) still log clearly.
  - Config keys: `hlFastMonitorMs`; task started/stopped in app lifespan.
- Verified: tests/test_desync_reconcile.py (grace-period + fast-reconcile cases) 8/8 + full mocked regression 17/17.

## Fix + Enhancement (2026-06) — native SL drift fix + userFills WebSocket (instant closes)
- Reported LIVE bug: Smart Trailing worked, but the NATIVE SL on Hyperliquid drifted away from the software trailing stop. Cause: `_hl_sync_stop` only fired on discrete lock STEP-UPS, while the callback-based stop tightens CONTINUOUSLY between steps.
  - Fix: `_update_trailing` now re-syncs the native SL whenever the effective stop moves FAVORABLY past `hlStopSyncPct` (default 0.05% of entry), in addition to every step-up. Never loosens (long: only up; short: only down). Throttled by the threshold to avoid API spam. Config `hlStopSyncPct` (0.01–2.0).
- Enhancement (userFills WebSocket, push + poll fallback):
  - New `_ensure_hl_ws()` opens a dedicated `Info(skip_ws=False)` and subscribes `{"type":"userFills","user":addr}`. The ws-thread callback does `loop.call_soon_threadsafe(fillEvent.set)` — no off-thread state mutation.
  - `fast_position_monitor` is now EVENT-DRIVEN: `await asyncio.wait_for(fillEvent.wait(), timeout=hlFastMonitorMs)`. A pushed fill wakes it instantly (~0 latency); otherwise it polls every 500ms as fallback. On wake it queries authoritative `user_state` and runs `_reconcile_flat`.
  - Startup sets `APP_STATE["loop"]` + `BOT["fillEvent"]`; ws subscribes lazily once live HL is active. Active only in LIVE HL mode (no-op in SIM).
- Verified: tests/test_trailing_native_sync.py (added callback-drift resync case) + full mocked regression 18/18. Backend healthy. NO real orders placed (bot stays DISABLED/SIM per user).

## Feature (2026-06) — Simulated long+short on Binance + Leverage box in Binance section
- Turned ON simulated mode with exchange=Binance (dryRun=true, exchange=binance). In SIM, BOTH long and short entries fire on Binance (spot's long-only restriction applies to LIVE Binance only; SIM has no such limit).
- Leverage now applies to SIMULATED sizing: in `_open_position` dryRun branch, `qty *= max(1, lev)` so the Leverage box scales simulated exposure/PnL for long & short (Binance sim + HL sim). LIVE HL sizing unchanged.
- Frontend: the Leverage `x` + Cross/Isolated box (previously Hyperliquid-only) now also shows whenever `dryRun` is true (i.e., in the Binance simulated box), with an adaptive hint ("scales simulated position size" for Binance sim vs "clamped to each coin's max" for HL). Shares the same `hlLeverage`/`hlCrossMargin` config.
- Verified: tests/test_sim_binance_leverage.py 3/3 (long entry, short-allowed, leverage-scales-size). Frontend compiles clean.

## Feature (2026-06) — Binance USD-M Futures (USDT-margined perps) venue
- New execution venue `binance_futures` alongside spot (`binance`) and `hyperliquid`, reusing BINANCE_API_KEY/SECRET (Futures permission required). Does NOT disrupt spot logic.
- Integration per verified playbook (raw REST, fapi.binance.com; testnet = testnet.binancefuture.com via `futuresTestnet`):
  - Signing: `fapi_signed()` — HMAC-SHA256 over exact URL-encoded query, `X-MBX-APIKEY`, timestamp+recvWindow.
  - `fapi_position_mode()` — reads `/fapi/v1/positionSide/dual` (cached 5min) → one-way (BOTH) vs hedge (LONG/SHORT). Detected, never guessed (req #3).
  - `_fapi_set_leverage()` (per-symbol, 1–125, default `futuresLeverage`=3), `_fapi_round_qty()` (MARKET_LOT_SIZE stepSize, graceful fallback), `_fapi_market_open()` (long+short), `_fapi_market_close()` (one-way → reduceOnly=true; hedge → opposite side + positionSide leg, NO reduceOnly), `_fapi_positions()`.
  - Env: `BINANCE_FUTURES_BASE_URL` (default fapi.binance.com). Config: `futuresLeverage`, `futuresTestnet`.
- Wired into `_open_position`/`_close_position` as a new branch → signals, straddle, hybrid, and the Smart Trailing TP/SL all route through futures automatically, same as spot (req #4).
- Dry-run (req #5/#6): in SIM, futures long+short simulate with leverage-scaled size; `_fapi_*` is never called. Every futures action logs a `futures` journal line (symbol, side, leverage, size, order result). NO real orders unless dryRun=false.
- UI: venue selector now SPOT / FUTURES / PERPS; Futures shows a Leverage box (futuresLeverage, 1–125), Testnet toggle, and a status line (key configured, detected position mode, SIM/LIVE). `GET /api/futures/diagnose` reports mode + open positions; `_bot_status` exposes `futuresMode`/`futuresBase`.
- Verified: tests/test_binance_futures.py 6/6 (signing, mode detect, one-way BOTH open, one-way reduceOnly close, hedge leg close, sim long/short no-real-orders) + full mocked regression 27/27. Live diagnose from this preview returns the expected HTTP 451 geo-block gracefully — futures execute once deployed to the Singapore VPS.

## Bug fix (2026-06) — Binance Futures 403 (Vultr IP banned) → fapi1-4 fallback
- Report: Vultr server IP gets HTTP 403 on https://fapi.binance.com.
- Fix: default futures base changed to `https://fapi1.binance.com` (env BINANCE_FUTURES_BASE_URL); `fapi_signed()` + exchangeInfo GET now rotate through fapi1→fapi2→fapi3→fapi4 on 403/451, remember the last working host (`_FAPI['activeHost']`), and send a `User-Agent` header. Raises a clear "all hosts blocked" error only if every mirror fails.
- Also hardened `_fapi_positions` to guard non-list / non-dict responses (fixed a downstream `'str' has no attribute get` surfaced in /api/futures/diagnose).
- Verified by testing_agent (iteration_19): 29/29 mocked tests + API checks; default base=fapi1, testnet toggle works, config/status correct. IMPORTANT finding: **fapi1.binance.com is reachable from the Emergent preview** (only fapi.binance.com was 451), so `/api/futures/diagnose` now returns `positionMode=one-way` successfully from here — futures can be tested live from preview too, not just the VPS.

## Bug fix (2026-06) — FUTURES OPEN order_id=None despite filled order
- Report: the "FUTURES OPEN … order {order_id}" log showed None even when the order filled.
- Cause: code read only `res.get("orderId")`, which returns None for alt-cased `orderID` or clientOrderId-only responses, and 0 (falsy) for orderId=0.
- Fix: new `_extract_order_id()` tries `orderId` → `orderID` → `clientOrderId` → `origClientOrderId`, treats 0 as a valid id (`"0"`), returns None only when truly absent. `_fapi_market_open()` AND `_fapi_market_close()` now return the id via this helper and `logger.info` the RAW order response for debugging.
- Verified by testing_agent (iteration_20): no issues; 10/10 futures tests + 31/31 full mocked regression; _extract_order_id validated for all 5 shapes; live /api/futures/diagnose healthy (fapi1, one-way).

## CRITICAL fix (2026-06) — Futures "order None" was a phantom: 302 redirect treated as success
- Report: "FUTURES OPEN LONG JSTUSDT … order None" on a LIVE straddle entry.
- TRUE root cause (from logs): POST /fapi/v1/order to fapi1-4 returns an HTTP **302 nginx redirect** (write requests get redirected to the geo-blocked canonical host from the preview). Old `fapi_signed` treated the 302 HTML as success (status<400) → `_extract_order_id` found nothing (None) AND `_open_position` registered a PHANTOM position with a fake fill (no real order existed).
- Fix: `fapi_signed` now `follow_redirects=True`, treats any 3xx / non-JSON / unexpected body as a mirror failure → tries next host → raises "no host returned a valid response" when all fail. The futures open/close therefore FAILS LOUDLY; `_open_position` catches it, logs "FUTURES open failed", and creates NO phantom position. Raw response is logged for debugging.
- Verified by testing_agent (iteration_21): 0 issues — 12/12 futures tests (incl. test_302_redirect_html_is_not_success, test_open_position_futures_failure_no_phantom) + 33/33 full mocked regression; diagnose healthy.
- OPERATIONAL NOTE: from the Emergent preview, Binance futures WRITES (order/leverage POST) are 302-redirected to the geo-blocked host, so live futures orders cannot execute here — they will work from the user's Vultr/Singapore VPS (GET/read endpoints do work from preview). "Save to GitHub" is the way to push the fix (main agent cannot push).

## Fix (2026-06) — Pre-placed straddle TP/SL (race-condition elimination)
- **Bug:** TP/SL were placed AFTER the leg filled; even sub-second placement missed when price gapped past the level. **Fix:** TP/SL are now PRE-PLACED WITH the entry so Binance holds them before the fill and triggers in 0ms.
- At arm time each side's TP/SL levels are measured from its entry stop (long: `+tp`/`−sl` of `longStop`; short: inverse of `shortStop`) and 6 orders are placed together: Long entry + Short entry + Long TP/SL + Short TP/SL. TP/SL use `TAKE_PROFIT_MARKET`/`STOP_MARKET` with **`closePosition=true`** (no qty/reduceOnly) so leftover opposite orders can NEVER open a reverse position (`_fapi_place_native_tpsl(..., close_position=True)`). Entries remain `STOP_MARKET` + quantity. All 6 oids stored on the straddle entry (`longOid/shortOid/longTpOid/longSlOid/shortTpOid/shortSlOid`).
- If arming fails partway, everything already placed is cancelled. `_register_bin_straddle_fill` no longer places anything — it inherits the winning side's pre-placed oids + levels.
- **OCO on fill:** when a leg fills, the OPPOSITE entry **and** its pre-placed TP/SL are all cancelled (`_reconcile_bin_arms` loser list) so the losing side's close orders never linger. Expiry / band-guard abort / kill-switch now cancel all 6 orders; both-cancelled → clean up leftover TP/SL too.
- `closePosition=true` here intentionally differs from the Auto-TP/SL system (which attaches to an existing position via qty+reduceOnly); pre-placement needs closePosition because no position exists yet.
- Tests: `tests/test_bin_straddle.py` updated — arm places 6 orders (2 entries + 4 closePosition TP/SL), fill cancels opposite entry+TP+SL and inherits pre-placed oids (no re-placement), expiry cancels all 6. **65/65** across all suites. Live-only verifiable on the VPS.

## Change (2026-06) — Entry-band guard made optional + turned OFF
- The signal-time entry-band guard is now gated behind `binStradBandGuard` (**default False**). On a tight 0.08% band in fast markets it was firing constantly ("straddle … cancelled (price outside entry band)"), so it's disabled by default and persisted OFF on the running config.
- Added a UI toggle ("Entry-band guard" ON/OFF) in the Binance Native Straddle card + `BotConfigUpdate.binStradBandGuard`. When OFF the bot arms straddles normally (no fresh-ticker fetch, no abort/flatten). Guard logic unchanged when toggled ON. Guard tests updated to enable the flag. Suites green.

## Feature (2026-06) — Auto TP/SL for every Binance position
- New system (`autoTpSlEnabled` toggle): a background scan (~2s, `auto_tpsl_monitor`) enumerates **every open position account-wide** via `/fapi/v2/positionRisk` and auto-attaches a **reduce-only native TP/SL** (reuses the straddle `binStradTpPct`/`binStradSlPct` levels) to any position that doesn't already have one — including positions opened manually or from another app.
- **Never duplicates / overrides:** `_bin_position_protected` checks BOTH collections per the Dec-2025 migration — `GET /fapi/v1/openAlgoOrders` (algo) + `GET /fapi/v1/openOrders` (classic) — and treats a position as protected when a NEW reduce-only/close-all `STOP_MARKET`/`TAKE_PROFIT_MARKET` matches the symbol, closing side and positionSide. If protected → left alone. Skips the bot's own `bin_straddle` positions (straddle engine owns their TP/SL). Only ADDS protection — never closes/cancels.
- In-memory dedup `BOT["autoTpSl"]` (key `sym:positionSide:side`) avoids re-placing; closed positions are forgotten each scan. Live Binance Futures only (clears + idles in SIM). `/api/bot/status` adds `autoTpSl{enabled,protected}`.
- Panel: blue "Auto TP/SL · all positions" card with ON/OFF + live protected count; journal `auto_tpsl` line.
- Tests: new `tests/test_auto_tpsl.py` (8) — attach long/short at correct levels, skip-if-protected, skip bot-straddle, no re-place on repeat scan, cleanup closed, protective-order detection (algo reduce-only true; non-reduce-only/LIMIT false), toggle. **65/65** across all straddle+futures+auto suites. Live path verifiable only on the VPS.

## Feature (2026-06) — Signal-time entry-band guard (stale-breakout protection)
- At **signal time only**, before arming a Binance native straddle, the bot measures the band (long-entry `+e%` above, short-entry `−e%` below) from the signal price and compares it to the **freshest live Binance price** (`_fapi_last_price`, public ticker, 1s-cached). If the live price has **already broken outside the band** (≥ long-entry or ≤ short-entry), the setup is stale → **do NOT arm**.
- When tripped it also **flattens the symbol** (`_bin_straddle_abort`): cancels any resting algo entry legs and — the one user-approved override of the read-only rule — **market-closes any OPEN bin-straddle position** (cancels its native TP/SL first, then reduce-only market close), records the win/loss + journal `straddle_cancel · price outside entry band`.
- Guard runs only for LIVE Binance (uses the fresh independent quote); SIM compares against the signal price (never fires). No new config — reuses `binStradEntryPct`.
- Tests: `tests/test_bin_straddle.py` → **20** (added: guard blocks arm when outside band, guard market-closes an open position + cancels TP/SL, guard allows arm when inside band). 57/57 across all straddle+futures suites.

## Feature (2026-06) — Read-only WebSocket monitor + REST fallback (Binance straddle)
- Reworked monitoring per spec: **orders still sent via REST** (`POST /fapi/v1/algoOrder`); **monitoring is a READ-ONLY Binance user-data WebSocket** that only *displays* HOLD / TP HIT / SL HIT + live P/L. The monitor never closes or cancels a position. (The native TP/SL resting on Binance close positions; the OCO opposite-**entry**-leg cancel + TP/SL placement remain — user-approved REST actions that never touch an open position.)
- `bin_ws_monitor` (new task): listenKey create (`POST /fapi/v1/listenKey`) + 30-min PUT keepalive; connects `wss://fstream.binance.com/ws/<listenKey>`; consumes `ACCOUNT_UPDATE` (uPnL/size → liveState `hold`), `ALGO_UPDATE` (aid match → `tp_hit`/`sl_hit`), `ORDER_TRADE_UPDATE` (reduce-only fill → realized). **Auto-reconnect 1s→2s→5s** (`_BIN_WS_BACKOFF`, then holds at 5s, +jitter); on (re)connect recreates the key and re-syncs all tracked positions via `positionRisk` (`_bin_ws_resync`). `listenKeyExpired` forces a fresh key. Read-only — the event handler mutates only display fields, never removes positions or sends orders.
- `bin_fast_monitor` now cadence-aware (`_bin_rest_interval`): **500ms** fast REST poll while the socket is DOWN (so no update is missed), **2s** safety sweep while it's up. It still owns the allowed actions (OCO + TP/SL placement) and the close bookkeeping; `_reconcile_bin_position` is now READ-ONLY (no cancels) and classifies TP HIT / SL HIT for the counters + journal.
- `/api/bot/status` adds `binWs` {connected, lastEventTs, reconnects, source}. Panel: Binance straddle card shows a WebSocket/REST status dot + description; positions show HOLD / TP HIT / SL HIT badges.
- Tests: `tests/test_bin_straddle.py` → **17** (added read-only close, rest-interval, backoff schedule, ACCOUNT_UPDATE/ALGO_UPDATE read-only handlers, flat-no-close, listenKey apikey-only). 54/54 across all straddle+futures suites. WS live path only verifiable on the VPS (fstream + trading endpoints geo-blocked in preview).

## Feature (2026-06) — Binance 500ms live reconciler (order/position state)
- **Fix:** once a bin-straddle position was registered, nothing verified its real Binance state, so a position closed by TP/SL (or cancelled) lingered as a ghost in the panel. Added live reconciliation.
- **New system `bin_fast_monitor`** (background task, mirrors the HL `fast_position_monitor`): polls Binance every `binStradMonitorMs` (default **500ms**, clamp 200–5000) whenever a LIVE Binance-futures straddle is armed or open. Gated by `binStradReconcile` + live + `binance_futures`.
  - `_reconcile_bin_arms`: polls both CONDITIONAL algo entry legs → on trigger cancels the opposite (OCO) + registers the position (real fill price/size from positionRisk); both-cancelled ⇒ drops the straddle ("cancelled on Binance"); still-resting ⇒ `state="resting"`. Live expiry lives here now.
  - `_reconcile_bin_position`: reads real positionRisk — if open, snapshots `liveState=open` + exchange uPnL/size for the panel; if FLAT, classifies the fired level (TP/SL vs entry), records win/loss + dailyPnl, cancels leftover algo exits, removes the position and logs `exit · Binance TP/SL`.
  - `_process_bin_straddles` is now SIM-only (live owned solely by the monitor → no double-handling).
- Panel: Binance straddle card gains a **Live State Check** control (`Every (ms)`); armed list shows a live **state badge** (resting / triggered / cancelled); open LIVE bin positions show a **live/checking** badge and use the exchange uPnL.
- Config: `binStradReconcile` (True), `binStradMonitorMs` (500) + clamp + `BotConfigUpdate` + `_bot_status` (`liveState`, straddle `state`).
- Tests: `tests/test_bin_straddle.py` grew to **11** (added exchange-close-by-TP, close-by-SL, open-snapshot; split live→`_reconcile_bin_arms`). 48/48 across all straddle+futures suites. Live path still only verifiable on the VPS (Binance writes geo-blocked in preview).

## Fix (2026-06) — Binance conditional-order migration (Algo Service / error -4120)
- Binance USD-M Futures migrated ALL conditional orders (STOP_MARKET / TAKE_PROFIT_MARKET / etc.) to a dedicated **Algo Service on 2025-12-09**; the legacy `POST /fapi/v1/order` now rejects them with **-4120**. The Binance native straddle therefore failed to place live stop-entry orders.
- Migrated ONLY the conditional paths to the Algo Service (classic market open/close stay on `/fapi/v1/order`):
  - `_fapi_place_stop_entry` → `POST /fapi/v1/algoOrder` with `algoType=CONDITIONAL`, `triggerPrice` (not `stopPrice`), `workingType=MARK_PRICE` (not `triggerType`); returns `algoId`.
  - `_fapi_place_native_tpsl` → algo TP/SL now carry `quantity` + `reduceOnly=true` (one-way) because the migration **dropped `closePosition`** for these types. Takes the real filled `qty`.
  - New `_fapi_algo_status` (`GET /fapi/v1/algoOrder`) + `_fapi_algo_cancel` (`DELETE /fapi/v1/algoOrder`) — used by the straddle OCO cancel, fill polling, expiry and close-all (the generic classic `_fapi_order_status`/`_fapi_cancel_order` are untouched for non-conditional orders).
  - Fill detection reads `algoStatus` (TRIGGERED/FINISHED/FILLED/PARTIALLY_FILLED) and refines real entry price + size from `positionRisk`.
- Tests updated in `tests/test_bin_straddle.py` (8): algo-endpoint place payload, reduce-only+quantity TP/SL (no closePosition), live trigger→OCO cancel→native TP/SL, positionRisk price/size refinement, SIM, short direction, expiry algo-cancel, clamps. 45/45 across all straddle+futures suites.
- NOT live-verified from preview (Binance order writes are geo-blocked/302 here) — user must verify on the VPS/testnet with small size.

## Feature (2026-06) — BINANCE NATIVE STRADDLE engine
- New self-contained straddle system that places orders DIRECTLY on Binance USD-M Futures (own ON/OFF toggle). On a qualifying bot signal it arms a breakout straddle at its own measurement (`binStradEntryPct`, default 0.08%): a LONG `STOP_MARKET` stop-entry `+pct%` above mark and a SHORT `STOP_MARKET` stop-entry `−pct%` below mark, placed as REAL resting orders on the exchange (`workingType=MARK_PRICE`, no `timeInForce`).
- OCO: `_process_bin_straddles` polls both legs' order status (~2s, LIVE) — the instant one leg is `FILLED` it cancels the opposite resting leg (`DELETE /fapi/v1/order`), registers the position (`source=bin_straddle`), and places NATIVE close-all exits on Binance via `_fapi_place_native_tpsl` (`TAKE_PROFIT_MARKET` + `STOP_MARKET`, `closePosition=true`, no qty/reduceOnly) at its own dedicated `binStradTpPct`/`binStradSlPct` (default 0.5%/0.3%). SIM (dry-run) simulates: watches the mark, fills on touch, no real orders. Live requires the Binance Futures venue (logs a throttled skip otherwise). Un-filled straddles auto-cancel both legs after `STRADDLE_EXPIRY` (600s).
- Independent of Smart Trailing / global Fixed TP-SL — the filled position carries explicit tpPrice/slPrice so the software monitor acts only as a backstop; native Binance triggers are the primary closer. Added to the always-managed exit sources alongside straddle/hybrid.
- New helpers `_fapi_place_stop_entry` + `_fapi_place_native_tpsl` (per integration playbook). Config fields `binStradEnabled`/`binStradEntryPct`/`binStradTpPct`/`binStradSlPct` (+ clamps + `BotConfigUpdate`). `/api/bot/status` exposes `pendingBinStraddles`; `close-all` cancels live legs. BotPanel: new "Binance Native Straddle" card (Binance-gold theme, Entry±/TP/SL + ON/OFF), armed-native list, journal lines.
- Tests: `tests/test_bin_straddle.py` (7) — live arm places 2 STOP_MARKET legs (BUY above/SELL below, no timeInForce), live fill cancels opposite + places native close-all TP/SL, native TP/SL payload shape, SIM arm+fill with NO real orders, short TP-below/SL-above, expiry cancels both legs, config clamps. 44/44 across all straddle+futures suites, no regressions. LIVE execution untestable from preview (Binance writes 302-redirected / geo-blocked) — works from the user's VPS.
- NOTE: tests calling `bot_config` persist to the shared Mongo; `test_config_clamps_bin_straddle` now monkeypatches `save_bot_config`. Safe defaults (OFF, 0.08/0.5/0.3) restored on the running server after the run.

## Fix + Feature (2026-06) — VPS 400 errors resolved + MARKET→LIMIT conversion
- Deployed to the user's VPS (http://45.77.251.215) — geo-block gone; diagnosed 4 distinct Binance `400`s from the live journal and fixed each:
  - **-1111 Precision** → new `binance_fmt.py` (Decimal) + async `_fapi_fmt_qty`/`_fapi_fmt_price`; qty floored to exact `stepSize`, price to exact `tickSize` as fixed-point strings (no float artifacts). `exchangeInfo` cache now also stores raw step/tick strings (`_FAPI["lotsStr"]`/`["ticksStr"]`).
  - **-2021 Order would immediately trigger** → directional tick rounding: long stop-entry rounds UP, short DOWN (stays strictly beyond mark); TP/SL triggers rounded to their correct side.
  - **-1021 Timestamp outside recvWindow** → `_fapi_sync_time()` syncs Binance server clock (midpoint offset) at startup; `fapi_signed` applies the offset, uses `recvWindow=10000`, and on a -1021 resyncs + retries once.
  - **-4411 TradFi-Perps agreement** → left as-is per user (user signs the agreement on Binance for XAU/SOXL/SOXS/SPCX/MU/NVDX…).
- **All bot futures orders are now aggressive crossing LIMIT (IOC)** per user request, capped by new config `limitSlippagePct` (default 0.05%, clamp 0.001–5): plain entries/closes (`_fapi_market_open`/`_fapi_market_close`) → `type=LIMIT timeInForce=IOC`, priced past best bid/ask (`_fapi_book_ticker`) by the cap; native-straddle breakout entries (`_fapi_place_stop_entry`) → `type=STOP` stop-LIMIT (triggerPrice + limit price + GTC); native TP/SL (`_fapi_place_native_tpsl`) → `TAKE_PROFIT`/`STOP` LIMIT with `quantity` (+`reduceOnly` when attaching to an existing position; pre-placed straddle legs use quantity-only, OCO-cancelled — `closePosition` dropped since LIMIT types can't use it).
- BotPanel: new "Limit slip %" input next to Leverage (`data-testid="bot-futures-limitslip"`).
- Tests: updated `test_binance_futures.py` + `test_bin_straddle.py` for the LIMIT/STOP payloads; **86/86 mocked unit tests pass**. LIVE execution still only verifiable on the VPS (preview geo-blocked).


## Feature (2026-06) — SMART TRAILING TP · ALL POSITIONS (separate from Auto TP/SL)
- New independent system under the "All Positions" umbrella with its own switch `autoTrailEnabled` (default OFF). Applies the Smart Trailing TP engine to EVERY open Binance Futures position (incl. manually opened) — not just the bot's own legs.
- **Priority**: when ON it OWNS every external position; the fixed `Auto TP/SL · All Positions` (`auto_tpsl_scan`) skips any key present in `BOT["autoTrail"]`. The two never double-manage the same position.
- Behavior (user choices): **takes over** each position (cancels any existing TP/SL via `_bin_cancel_tpsl`), places a tight **initial native SL** (`trailInitialSlPct`), secures to **BE+** then **trails the native SL up** locking profit; **mirrors the moving stop as a real native SL on Binance** (`_bin_trail_sync_stop` = cancel-replace, survives restarts); exits via aggressive LIMIT IOC (`_auto_trail_close`) when the trailed/callback stop is hit. **Reuses the shared Smart Trailing TP settings** (`trailSecure/trailBE/trailStep/trailCallback/hlStopSyncPct`). Skips bot-owned positions (main loop trails those). Live Binance Futures only.
- New helpers: `_bin_cancel_tpsl`, `_bin_trail_sync_stop`, `_auto_trail_close`, `auto_trail_scan`. `auto_tpsl_monitor` now runs trailing first (priority) then fixed; clears each dict when its switch is OFF (last native SL left resting as protection). `/api/bot/status` exposes `autoTrail {enabled, managed}`. Config `autoTrailEnabled` + `BotConfigUpdate`.
- BotPanel: new purple "SMART TRAILING TP · ALL POSITIONS" card (`bot-auto-trail-toggle`, `bot-auto-trail-count`) + `auto_trail` journal line renderer.
- Tests: `tests/test_auto_trail.py` (8) — adopt+take-over, trail-up+native-sync, trail-exit close, short init stop, skip bot-owned, cleanup, priority over fixed Auto TP/SL, config toggle. **94/94 mocked unit tests pass**, no regressions. LIVE only verifiable on the VPS.


## Feature (2026-06) — Smart Trailing TP INSIDE the Binance Native Straddle
- New switch `binStradTrailEnabled` (default OFF) in the Native Straddle card. Controls how a filled straddle leg's pre-placed TP/SL are managed:
  - **OFF** → pre-placed **fixed** TP/SL (current exchange-native behavior, unchanged).
  - **ON** → pre-placed **smart trailing** TP/SL: on fill the fixed TP is cancelled (`_fapi_algo_cancel`, LIVE only) so profit runs, `tpPrice` set to None + `trailManaged=True`, and the native SL is **trailed up on Binance** (cancel-replace via `_bin_trail_sync_stop`) as `_update_trailing` secures to BE+ and locks profit. Reuses the shared Smart Trailing TP settings.
- `_update_trailing` now branches on `is_bin_live` (source `bin_straddle` + not dryRun): syncs the native SL via `_bin_trail_sync_stop` (not `_hl_sync_stop`) and **never software-closes** a LIVE straddle — the resting/trailed native SL executes on the exchange (keeps the straddle's exchange-native, read-only guarantee). SIM straddle trailing still closes in software.
- process_bot exit loop trails when `tpPrice is None` and (`trailEnabled` OR `trailManaged`), so straddle trailing is independent of the global trail switch. `_reconcile_bin_position` labels a trail-managed close as `TRAIL TP` (pnl≥0) / `SL HIT`.
- BotPanel: `bot-bin-straddle-trail-toggle` row inside the straddle card. Config `binStradTrailEnabled` + `BotConfigUpdate`.
- Tests: `tests/test_bin_straddle_trail.py` (6) — OFF keeps fixed TP/SL; ON cancels TP + arms trailing; SIM arms trailing w/o cancel; LIVE trails native SL up w/o software close; LIVE stop-hit lets exchange close; config toggle. **100/100 mocked unit tests pass**, no regressions. LIVE only verifiable on the VPS.


## Feature (2026-06) — CHECKPOINT (signal gate before the Native Straddle)
- New on/off system `checkpointEnabled` that intercepts every bot signal in `handle_signal` BEFORE the Native Straddle arms. Holds the signal for a chosen window, measures Buy/Sell pressure (taker flow = `hybrid.get_signal(...)["buy"]`, same metric as the dashboard BUY/SELL signal), averages it over the window, then arms ONLY the confirmed side or auto-cancels.
- Config: `checkpointHoldSec` (10/20/30/60, default 20), `checkpointBuyPct` (60/70/90, default 70), `checkpointSellPct` (60/70/90, default 70). Clamps: hold 1–600s, pct 50–99.
- Flow: signal → `BOT["checkpoints"][sym]` hold (counts toward capacity). `_process_checkpoints` (run each tick in process_bot) samples Buy% ~1s. At the deadline: avg Buy% ≥ buyPct → `_arm_bin_straddle(sym, ("long",))`; else avg Sell% ≥ sellPct → `("short",)`; else SKIP with reason logged (e.g. "CHECKPOINT SKIP BTC — Buy 55% / Sell 45% (need Buy≥70% or Sell≥70%)"). Never left pending past the window.
- Native Straddle refactored into `_arm_bin_straddle(http, sym, now, sides)` — arms both sides (normal) or one confirmed side (checkpoint). Entry always sets all level keys + `armedSides`; SIM fill (`_process_bin_straddles`) and LIVE reconciler (`legs_placed` drop) honor one-sided arms. Signal-time band guard stays in `handle_signal` (flattens an existing position on a stale signal).
- Live display: `/api/bot/status` exposes `checkpoints [{base, holdSec, remainingSec, avgBuy, samples}]`. BotPanel: teal CHECKPOINT card above the straddle card — ON/OFF, Hold-time chips, Buying%/Selling% chips, live "holding Ns · Buy X%" per coin, and `checkpoint` journal renderer.
- Tests: `tests/test_checkpoint.py` (10) — hold-not-arm, off=both-sides, buy→long-only, sell→short-only, weak→skip+auto-cancel, window averaging, no-duplicate-hold, system-off clears, config toggle+clamps. **109/109 mocked unit tests pass**, no regressions. LIVE only verifiable on the VPS.


## Change (2026-06) — Limit-slip system ON/OFF switch (default OFF)
- New `limitSlipEnabled` (default False). `_limit_slip()` returns 0 when OFF, so every futures order stays a LIMIT but is priced exactly at the mark/trigger with NO slippage cap (may rest unfilled if price runs away); when ON it applies `limitSlippagePct` (aggressive crossing fill). All order builders already route through `_limit_slip()`, so no per-order changes.
- BotPanel: ON/OFF toggle (`bot-futures-limitslip-toggle`) on the Limit-slip box; the % input is disabled/dimmed when OFF and the hint switches between "aggressive LIMIT (crosses book, caps slip)" and "LIMIT at mark/trigger (no slip cap)". Config `limitSlipEnabled` + `BotConfigUpdate`.
- Verified: slip OFF→0.0 / ON→0.0005; 55 order-path unit tests pass; toggle renders OFF by default.


## Feature (2026-12-02) — Alert Log is restricted to starred coins
- Only coins the user has **starred** on the dashboard appear as alerts in the Alert History **Log** (and the By-token / PDF views that derive from it). Non-starred coins no longer log alerts.
- Scope rule (mirrors existing bot-feed logic): when ≥1 coin is starred, every `setAlertHistory` push is filtered to starred symbols; when nothing is starred, all alerts log (unchanged). Applies to all 5 alert kinds (threshold, algo, volume, volume-seed, flip).
- Impl: `/app/frontend/src/pages/Scanner.jsx` — the 5 identical log pushes now read `cfg.current.starred` and filter `entries` before prepending. `starred` = localStorage Set `tradepulse.starred`, toggled per row via `star-{symbol}`.
- Verified in browser: starred only EVAAUSDT, armed ≥$100M vol (54 qualifiers) → log had exactly 1 entry (EVAAUSDT); all non-starred excluded.
- Note: dashboard toasts/beeps still fire for all alerts (not gated) — only the Log panel is filtered, per request.


## Feature (2026-11-29) — PREDICTED Liquidation Map (replaces order-book-wall "Liquidation" tab)
- Alert History → "Predicted Liq Map" tab. Estimates where leveraged positions WILL be liquidated BEFORE it happens (NOT realised liquidations, NOT order-book walls, NOT Coinglass). Per top-volume coin shows LIQ UP (SHORTs at risk, above) and LIQ DOWN (LONGs at risk, below) at the selected % levels, each with combined $ + History Score + 🔥 magnet. Signal: nearest level wins (upper nearer → LONG, lower nearer → SHORT; tie → bigger $). Display only.
- Data (FREE, no key): `liq_predict.py` fetches from 5 futures exchanges — Binance (via www.binance.com proxy: /fapi/v1/openInterest, premiumIndex, /futures/data/globalLongShortAccountRatio + topLongShortAccountRatio + takerlongshortRatio), Bybit (v5 tickers + account-ratio), Gate.io (futures contract_stats + contracts), Bitget (v2 mix ticker), BingX (swap openInterest + premiumIndex). Coinbase & Crypto.com excluded (no free perps data). In preview Bybit is 403 → ~4/5 respond; all 5 on the VPS.
- Math (pure `liq_predict.predict`): OI→USD per exchange, split long/short by account ratio blended 0.6×top-trader+0.4×account, distributed over leverage tiers 5/10/25/50/75/100x with NON-equal base {5:.10,10:.25,25:.30,50:.20,75:.10,100:.05}, tilted by funding (±0.05% → heavier high-lev on over-leveraged side) and taker buy/sell. Each tier liquidates at 100%/lev; mapped to nearest selected % level (dropped if beyond range). Combined across exchanges by summing $ per level (fixed % grid = ±tolerance).
- History Diary (`liq_history_ws` launches 4 recorders via `_liq_runner`, all writing to db.liquidations through `_record_liq`): records realised liquidations live from every exchange with a FREE public feed — **Binance** `!forceOrder@arr`, **Bybit** `allLiquidation.{symbol}` (top-40, Buy=long/Sell=short), **Bitget** v3 UTA all-market `liquidation` (buy=long/sell=short, no symbol list), **Gate.io** `futures.public_liquidates` (top-40, USD=|size|×quanto_multiplier×price). **BingX has no public liquidation websocket → not a source.** Each reconnects forever. `_history_score(coin,price)` scores a level 0–100 from past liquidations in ±0.5% zone, time-decayed (30d=1.0/90d=0.6/1y=0.3/older=0.1); magnet if ≥3 big (≥$50k) hits; uses price+USD only (side-independent, so Gate side inference isn't critical). Final $ = live $ × (1 + score/200). Status `liqHist={connected, total, count, sources{binance,bybit,bitget,gate}}`. **No free 2-year backfill exists (Binance retired its archive); diary grows forward from first run.**
- NOTE: in preview Binance's forceOrder stream is geo-silenced (connects, 0 frames) but **Bybit + Bitget + Gate stream normally even in preview** (verified: real liquidations deposited). On the VPS all 4 stream.
- Config: `liqEnabled` (off), `liqRangePcts` (default [0.3,0.6,1,3,6,9]; validated to {0.1..15}). Status exposes `liqEnabled/liqMeta/liqHist{connected,count,total}/liquidations[{price,signal,sources,up[],down[]}]` with each level `{pct,price,usd,histScore,hits,histTotal,magnet}`.
- Frontend (Scanner.jsx liq view): two sub-views via `liqSub` toggle — **Predicted Map** (ON/OFF, % chips, per-coin LIQ UP/DOWN level lists with $ + HS badge + 🔥) and **Diary Zones** (biggest recorded liquidation zones per coin from `/api/bot/liq-zones`: price zone, hit count, recency, total $, long/short side %, 🔥 magnet). Live History Diary counter + connected sources. test-ids: liq-toggle, liq-pcts, liq-pct-*, liq-rows, liq-row-{base}, liq-up-{base}, liq-down-{base}, liq-hist-status, liq-subtabs, liq-sub-predicted, liq-sub-diary, liq-diary, liq-diary-rows, liq-zone-{coin}.
- Diary Dashboard endpoint `GET /api/bot/liq-zones` (cached 20s): MongoDB aggregation buckets db.liquidations into ~0.5% log-price zones (`floor(ln(price)/ln(1.005))`), sums $, counts hits/bigHits, long/short split; returns top-30 coins × top-3 zones with magnet flag. `_fmt_px` for prices.
- FIX (Bitget scaling): Bitget WS liquidation `amount` is QUOTE notional (USDT), not base — usd = amount directly (was price×amount, inflating BTC to $3.6B/event). Confirmed via Bitget docs; mis-scaled rows purged.
- Verified LIVE in preview (BTC: LIQ UP +1% $1.88B / LIQ DOWN −1% $2.78B across 4/5 exch, correct SHORT read) + 12 unit tests (`tests/test_liquidation.py`: distribution, tilts, %-mapping, combine, signal+tie, history decay/magnet, clamp). History events = 0 in preview (Binance closes the regional forceOrder socket); fills on the VPS.
- Backlog: optionally feed the predicted LONG/SHORT into the bot pipeline; add a min-$ level filter; record Bybit/other liquidations into the diary too.


## Backlog
- P1: Per-token detail drawer with 15-timeframe breakdown + mini sparkline
- P2: Hyperliquid size precision rounding (szDecimals) to avoid order rejections
- P2: Trade Analytics (win-rate, avg P&L, equity curve) in bot panel
- P2: Telegram alerts for bot entries/exits/daily-limit halts
- P3: Migrate 1s REST polling to WebSockets; partial exits + shorting for WunderTrading
