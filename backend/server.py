"""
Binance USDT Token Scanner — real-time trade-count engine.

Data source: data-api.binance.vision (public market data mirror, not geo-blocked).
Core idea: the 24hr ticker returns a monotonically increasing `lastId` per symbol
(= cumulative trade id). Differencing `lastId` across two points in time gives the
EXACT number of trades in that window. We keep rolling snapshot histories so trade
counts for 1s ... 10d can be computed exactly (long windows fill in as the engine runs;
until then they are scaled from the real 24h trade count).
"""
from fastapi import FastAPI, APIRouter, Query, HTTPException
from fastapi.responses import ORJSONResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.gzip import GZipMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel
import os
import asyncio
import random
import time
import math
import json
import hmac
import hashlib
import logging
from datetime import datetime, timezone
from urllib.parse import urlencode
from pathlib import Path
from collections import deque
from typing import Optional
import hyperliquid_converter as hlconv
import liq_predict as liqp
import hybrid_power as hybrid
from binance_fmt import floor_to_step as _floor_step, round_price as _round_tick
import httpx

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

BINANCE_BASE = os.environ.get('BINANCE_BASE', 'https://data-api.binance.vision')
# USD-M Perpetual-futures market data (volume, trades, 24h change, depth). www.binance.com
# serves the /fapi read endpoints and is NOT geo-blocked on this server, unlike fapi*.binance.com.
BINANCE_FAPI_DATA_BASE = os.environ.get('BINANCE_FAPI_DATA_BASE', 'https://www.binance.com')
QUOTES = [q.strip().upper() for q in os.environ.get('BINANCE_QUOTE', 'USDT,USDC').split(',') if q.strip()]
QUOTE = QUOTES[0]
ETHERSCAN_API_KEY = os.environ.get('ETHERSCAN_API_KEY', '')
BLOCKCHAIN_API_KEY = os.environ.get('BLOCKCHAIN_API_KEY', '')
COINMARKETCAP_API_KEY = os.environ.get('COINMARKETCAP_API_KEY', '')
COINGECKO_API_KEY = os.environ.get('COINGECKO_API_KEY', '')
BINANCE_API_KEY = os.environ.get('BINANCE_API_KEY', '')
BINANCE_API_SECRET = os.environ.get('BINANCE_API_SECRET', '')
BINANCE_TRADE_BASE_URL = os.environ.get('BINANCE_TRADE_BASE_URL', 'https://api.binance.com')
BINANCE_FUTURES_BASE_URL = os.environ.get('BINANCE_FUTURES_BASE_URL', 'https://fapi1.binance.com')
BINANCE_FUTURES_TESTNET_URL = 'https://testnet.binancefuture.com'
# fapi1-4 are regional mirrors of fapi.binance.com — used as fallbacks when a host returns 403
# (some datacenter IPs, e.g. Vultr, are banned on specific hosts).
BINANCE_FUTURES_HOSTS = ["https://fapi1.binance.com", "https://fapi2.binance.com",
                         "https://fapi3.binance.com", "https://fapi4.binance.com"]
BINANCE_FUTURES_UA = "Mozilla/5.0 (X11; Linux x86_64) TradePulse/1.0"
# Binance USD-M Futures user-data WebSocket (read-only monitoring stream)
BIN_FSTREAM_WS = os.environ.get('BIN_FSTREAM_WS', 'wss://fstream.binance.com/ws')
BIN_FSTREAM_WS_TESTNET = 'wss://stream.binancefuture.com/ws'
_BIN_WS_BACKOFF = [1, 2, 5]  # reconnect backoff seconds (1s -> 2s -> 5s, then hold at 5s)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger("scanner")

app = FastAPI(default_response_class=ORJSONResponse)
app.add_middleware(GZipMiddleware, minimum_size=800)
api_router = APIRouter(prefix="/api")

# ----------------------------- Timeframes -----------------------------
TIMEFRAMES = [
    ("1s", 1), ("5s", 5), ("15s", 15), ("30s", 30),
    ("1m", 60), ("5m", 300), ("15m", 900), ("30m", 1800),
    ("1h", 3600), ("2h", 7200), ("4h", 14400),
    ("1d", 86400), ("4d", 345600), ("7d", 604800), ("10d", 864000),
]
TF_SECONDS = {k: v for k, v in TIMEFRAMES}
DAY = 86400

# ----------------------------- In-memory engine state -----------------------------
STATE = {
    "latest": {},              # symbol -> {base, price, change, quoteVol, count24h, lastId}
    "fine": deque(maxlen=360),     # (ts, {symbol: lastId})  ~6 min @1s
    "coarse": deque(maxlen=3200),  # (ts, {symbol: lastId})  ~11 days @5min
    "last_coarse_ts": 0.0,
    "start_ts": time.time(),
    "last_update": 0.0,
    "connected": False,
    "poll_count": 0,
    "error": None,
}
COARSE_INTERVAL = 300  # seconds


# ============================ AUTO-TRADE BOT ============================
# Trigger: a symbol qualifies as a "volume alert" when its 24h quote volume >=
# volThresholdUsd. When the same symbol shows the SAME raw price direction
# (buy = price up vs last poll, sell = price down) for `streak` consecutive
# polls within ~1s, the bot fires: BUY opens a long spot position (quoteOrderQty),
# SELL closes an existing position early. Each position auto-exits at TP (+tpPct)
# or SL (-slPct). Realized daily PnL <= -dailyLossLimit halts the bot.
#
# SAFETY: dryRun=True by default => simulated fills at the live mark price (no real
# orders). Set dryRun=False (LIVE) + configure BINANCE_API_KEY/SECRET to place real
# spot orders on BINANCE_TRADE_BASE_URL. api.binance.com is geo-blocked from this
# preview server, so LIVE orders only execute once deployed to a reachable region.

BOT_DEFAULTS = {
    "enabled": False,
    "dryRun": True,
    "slPct": 1.0,
    "tpPct": 2.0,
    "maxPositionUsdt": 5.0,
    "dailyLossLimit": 5.0,
    "streak": 2,
    "maxOpenPositions": 3,
    "cooldownSec": 30,
    "minVolumeUsd": 5_000_000.0,
    "maxVolumeUsd": 0.0,   # 0 = no upper limit
    # --- TRADE AMOUNT BAND: gate signals by the USD trade amount the alert/log system calculates
    # (trades-in-window × avg $/trade). A signal only trades if its amount is inside [min, max].
    "tradeAmtEnabled": True,
    "tradeAmtMin": 1_000.0,           # settable 1K – 100M
    "tradeAmtMax": 100_000_000.0,     # settable 1K – 100M
    "autoExit": True,      # auto-close on TP/SL; if False, positions close only on a SELL signal
    "webhookEnabled": False,
    "webhookUrl": "https://wtalerts.com/bot/runbot",
    "webhookBuyMsg": "",   # message sent on BUY (paste your WunderTrading bot signal)
    "webhookSellMsg": "",  # message sent on SELL
    "exchange": "binance", # "binance" (spot) | "binance_futures" (USD-M perps) | "hyperliquid"
    "hlTestnet": False,    # Hyperliquid: use testnet
    # --- BINANCE USD-M FUTURES (USDT-margined perps): reuses BINANCE_API_KEY/SECRET (Futures
    # permission required). Long+short, per-trade leverage, reduce-only close, mode auto-detect.
    "futuresLeverage": 3,          # default leverage for futures trades (1-125, per-symbol)
    # FUTURES IOC / slippage system (Binance USD-M only): a slippage-priced entry that waits up
    # to 5 min then auto-cancels. LONG caps -buf% below mark, SHORT +buf% above. 0.001%-5%; 0 = off (market).
    "futLongBufferPct": 0.0,       # max slippage for LONG entries
    "futShortBufferPct": 0.0,      # max slippage for SHORT entries
    "futPendingTimeoutSec": 300,   # how long a pending slippage-trigger entry waits (1-300s)
    "futuresTestnet": False,       # use testnet.binancefuture.com instead of fapi.binance.com
    "limitSlippagePct": 0.05,      # aggressive crossing-LIMIT slippage cap % for all futures orders
    "limitSlipEnabled": False,     # OFF -> limit orders priced at the mark/trigger (no slippage cap)
    "maxLossPerTradeUsdt": 0.0002,  # hard cap: auto-close any position at this $ loss
    # --- STRADDLE SYSTEM: on a volume spike, arm a LONG stop above + SHORT stop below.
    # Whichever side price hits first fills; the other is cancelled (OCO breakout).
    "straddleEnabled": False,
    "straddleDualSide": False,  # Binance/SIM only: open BOTH legs (no OCO cancel), each on Smart Trailing TP
    # ORDER-BOOK SMART STRADDLE (Binance/SIM): continuously arm a straddle on the busiest tracked
    # symbols, placing stops at the biggest nearby order-book walls (floored by straddleEntryPct)
    # and biasing the trigger toward the heavier side so fills come fast.
    "obStraddleEnabled": False,
    "obStraddleMaxSymbols": 12,  # how many top-volume symbols it watches at once (1-50)
    "straddleEntryPct": 0.5,   # entry offset from mark (0.000001 - 5 %)
    "straddleTpPct": 1.0,      # take-profit for the filled leg (0.01 - 10 %)
    "straddleSlPct": 1.0,      # stop-loss for the filled leg (0.0001 - 5 %)
    # --- BINANCE NATIVE STRADDLE: on a bot signal, place REAL Binance USD-M Futures stop-entry
    # orders (LONG stop above + SHORT stop below). Whichever fills first keeps running; the other
    # is cancelled (OCO). The filled leg is closed by NATIVE Binance TP/SL trigger orders using
    # the dedicated levels below. Live on the Binance Futures venue; simulates in dry-run.
    "binStradEnabled": False,
    "binStradEntryPct": 0.08,  # breakout offset from mark for each stop-entry leg (0.000001 - 5 %)
    "binStradTpPct": 0.5,      # native take-profit for the filled leg (0.01 - 10 %)
    "binStradSlPct": 0.3,      # native stop-loss for the filled leg (0.0001 - 5 %)
    # When ON, a filled native-straddle leg is managed as SMART TRAILING TP/SL: the pre-placed
    # fixed TP is cancelled and the native SL is trailed up (cancel-replace) locking profit; when
    # OFF the pre-placed TP/SL stay fixed. Reuses the shared Smart Trailing TP settings.
    "binStradTrailEnabled": False,
    # --- CHECKPOINT: holds each bot signal before the Native Straddle, verifies Buy/Sell pressure
    # over a chosen window, then arms ONLY the confirmed side (Buy->long, Sell->short) or skips.
    "checkpointEnabled": False,
    "checkpointHoldSec": 20,     # hold window seconds (10 / 20 / 30 / 60)
    "checkpointBuyPct": 70,      # avg Buy% over the window >= this -> send BUY (long) to straddle
    "checkpointSellPct": 70,     # avg Sell% over the window >= this -> send SELL (short) to straddle
    # --- PREDICTED LIQUIDATION MAP: estimates where leveraged positions WILL be liquidated BEFORE
    # it happens, from FREE futures data (Open Interest, Long/Short ratio, funding, top-trader, taker)
    # of 5 exchanges (Binance, Bybit, Gate.io, Bitget, BingX). OI is distributed across leverage tiers
    # (5/10/25/50/75/100x) with a realistic non-equal base mix, tilted by funding/top-trader/taker, and
    # boosted by the History Diary (past liquidations). NOT order-book walls, NOT realised liquidations.
    # Display only (Alert History). liqRangePcts = the % price levels to evaluate. No API key needed.
    "liqEnabled": False,
    "liqRangePcts": [0.3, 0.6, 1.0, 3.0, 6.0, 9.0],
    "binStradReconcile": True, # poll Binance for live order/position state (fast monitor)
    "binStradMonitorMs": 500,  # Binance live state-check cadence in ms (200 - 5000)
    # --- AUTO TP/SL: attach a reduce-only TP/SL to EVERY open Binance position (known or unknown,
    # incl. manually opened). Reuses the straddle TP/SL levels. Leaves positions that already have
    # a protective TP/SL untouched. Live Binance Futures only.
    "autoTpSlEnabled": False,
    # Smart Trailing TP applied to EVERY open Binance position (incl. manual) — separate switch,
    # TAKES PRIORITY over the fixed Auto TP/SL above (when ON it owns every position). Reuses the
    # shared Smart Trailing TP settings, mirrors the moving stop as a real native SL on Binance,
    # and takes over (cancels) any existing TP/SL on each position. Live Binance Futures only.
    "autoTrailEnabled": False,
    # Optional signal-time guard: skip arming (and flatten) when live price is already outside the
    # entry band. Off by default — can fire a lot on a tight band in fast markets.
    "binStradBandGuard": False,
    # --- HYPERLIQUID PERPS: leverage + margin mode (applied per coin before each order)
    "hlLeverage": 1,           # target leverage (clamped to each coin's max)
    "hlCrossMargin": True,     # True = cross margin, False = isolated
    "hlNativeTpsl": True,      # place native TP/SL trigger orders on Hyperliquid at entry
    "hlSlippagePct": 0.0001,   # extra % added to the signal price for instant marketable fill
    "hlReconcile": True,       # periodically reconcile bot state vs the exchange (detect/fix desync)
    "hlReconcileSec": 10,      # reconcile cadence in seconds
    "hlFastMonitorMs": 500,    # while a live position is open, poll exchange this often (ms)
    "hlStopSyncPct": 0.05,     # re-sync native SL when the trailing stop moves this % (of entry)
    # --- HYBRID POWER SYSTEM (short-window power/flow signal engine, Isolated 3x)
    "hybrid_toggle": True,
    "sl_percent": 0.8,
    "tp_percent": 2.0,
    "min_power_1m": 0.6,
    "max_power_1m": 1.8,
    "burst_power": 0.06,
    # --- Orderbook Delta (whale wall) filter for hybrid entries
    "obDeltaFilter": True,
    "minDeltaLong": 1.5,
    "minDeltaShort": 1.5,
    "minPwr1m": 0.65,
    # --- Smart Trailing TP/SL (replaces fixed TP)
    "trailEnabled": True,
    "trailInitialSlPct": 0.30,
    "trailSecure": 0.40,
    "trailBE": 0.05,
    "trailStep": 0.5,
    "trailLock": 50,
    "trailCallback": 0.30,
}

STRADDLE_EXPIRY = 600.0  # seconds an un-filled straddle stays armed before auto-cancel
FUT_PENDING_EXPIRY = 300.0  # IOC/pending futures entry waits up to 5 min for fill, else auto-cancel

BOT = {
    "config": dict(BOT_DEFAULTS),
    "positions": {},        # symbol -> position dict
    "straddles": {},        # symbol -> pending straddle (armed long/short stop levels)
    "binStraddles": {},     # symbol -> pending Binance native straddle (real stop-entry orders)
    "checkpoints": {},      # symbol -> CHECKPOINT hold (samples Buy/Sell% before arming straddle)
    "liq": {},              # symbol -> predicted liquidation map {price, up, down, signal, ts}
    "liqMeta": {"error": None, "ts": 0.0, "symbols": 0, "exchanges": 0},
    "liqHist": {"connected": False, "count": 0, "lastTs": 0.0, "total": 0,
                "sources": {"binance": False, "bybit": False, "bitget": False, "gate": False}},
    "binWs": {"connected": False, "lastEventTs": 0.0, "reconnects": 0, "listenKey": None},
    "autoTpSl": {},         # position key -> auto TP/SL record (attached / external)
    "autoTrail": {},        # position key -> All-Positions Smart Trailing TP state (external)
    "pendingFutures": {},   # posKey -> pending slippage-limit futures entry (5-min timeout)
    "journal": deque(maxlen=300),
    "dailyPnl": 0.0,
    "dailyDate": "",
    "wins": 0,               # today's closed trades that ended in profit
    "losses": 0,             # today's closed trades that ended in loss
    "stopped": False,       # halted by daily loss limit
    "signalStreaks": {},    # symbol -> {"side","count","startTs"}
    "lastSignalTs": 0.0,    # last alert event received from dashboard
    "lastTradeTs": {},      # symbol -> ts (cooldown)
    "closeIntents": {},     # hl_coin -> ts: positions the bot tried to close but may not be flat yet
    "reconcileTs": 0.0,     # last exchange reconciliation time
}


def jlog(kind: str, **kw):
    entry = {"ts": time.time(), "kind": kind, **kw}
    BOT["journal"].appendleft(entry)
    return entry


async def send_webhook(action: str, symbol: str, price: float):
    """POST a buy/sell signal to the configured external webhook (e.g. WunderTrading)."""
    cfg = BOT["config"]
    url = cfg.get("webhookUrl") or ""
    if not cfg.get("webhookEnabled") or not url:
        return
    tmpl = cfg.get("webhookBuyMsg") if action == "buy" else cfg.get("webhookSellMsg")
    if tmpl:
        msg = (tmpl.replace("{{symbol}}", symbol).replace("{{ticker}}", symbol)
                   .replace("{{price}}", str(price)).replace("{{action}}", action)
                   .replace("{{side}}", action))
    else:
        msg = json.dumps({"action": action, "symbol": symbol, "price": price, "exchange": "BINANCE"})
    try:
        r = await app.state.http.post(url, content=msg.encode(), headers={"Content-Type": "text/plain"}, timeout=10)
        jlog("webhook", action=action, symbol=symbol, status=r.status_code, message=msg[:80])
    except Exception as e:  # noqa: BLE001
        jlog("webhook", action=action, symbol=symbol, status="error", message=str(e)[:80])


async def binance_signed(http: httpx.AsyncClient, method: str, path: str, params: dict):
    if not BINANCE_API_KEY or not BINANCE_API_SECRET:
        raise RuntimeError("Binance API key/secret not configured")
    p = {k: str(v) for k, v in params.items() if v is not None}
    p["timestamp"] = int(time.time() * 1000)
    p.setdefault("recvWindow", "5000")
    query = urlencode(p)
    sig = hmac.new(BINANCE_API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    url = f"{BINANCE_TRADE_BASE_URL}{path}?{query}&signature={sig}"
    r = await http.request(method, url, headers={"X-MBX-APIKEY": BINANCE_API_KEY}, timeout=15)
    if r.status_code >= 400:
        raise RuntimeError(f"binance {r.status_code}: {r.text[:200]}")
    return r.json()


async def _live_market(http, symbol, side, quote_qty=None, base_qty=None):
    params = {"symbol": symbol, "side": side, "type": "MARKET", "newOrderRespType": "FULL"}
    if quote_qty is not None:
        params["quoteOrderQty"] = round(quote_qty, 2)
    else:
        params["quantity"] = base_qty
    res = await binance_signed(http, "POST", "/api/v3/order", params)
    executed = float(res.get("executedQty", 0) or 0)
    cq = float(res.get("cummulativeQuoteQty", 0) or 0)
    fill = (cq / executed) if executed else 0.0
    return {"executedQty": executed, "quote": cq, "fillPrice": fill, "orderId": res.get("orderId")}


# ----------------------------- Binance USD-M Futures -----------------------------
_FAPI = {"mode": None, "modeTs": 0.0, "lots": {}, "ticks": {}, "lotsStr": {}, "ticksStr": {},
         "lotsTs": 0.0, "activeHost": None, "timeOffsetMs": 0, "timeSyncTs": 0.0}


def _fapi_hosts():
    """Ordered list of futures hosts to try. Testnet uses the single testnet URL; otherwise the
    configured primary first, then fapi1-4 mirrors (deduped) for 403 fallback."""
    if BOT["config"].get("futuresTestnet"):
        return [BINANCE_FUTURES_TESTNET_URL]
    hosts = []
    for h in [BINANCE_FUTURES_BASE_URL] + BINANCE_FUTURES_HOSTS:
        if h and h not in hosts:
            hosts.append(h)
    # prefer the last host that worked so we don't re-hit a banned one every call
    if _FAPI["activeHost"] in hosts:
        hosts.remove(_FAPI["activeHost"])
        hosts.insert(0, _FAPI["activeHost"])
    return hosts


def _fapi_base():
    if BOT["config"].get("futuresTestnet"):
        return BINANCE_FUTURES_TESTNET_URL
    return _FAPI["activeHost"] or BINANCE_FUTURES_BASE_URL


async def _fapi_sync_time(http):
    """Sync the local clock to Binance server time (fixes -1021 'Timestamp outside recvWindow').
    Stores a signed ms offset applied to every signed timestamp. The midpoint method removes
    one-way network-delay bias."""
    for base in _fapi_hosts():
        try:
            t0 = int(time.time() * 1000)
            r = await http.get(f"{base}/fapi/v1/time", headers={"User-Agent": BINANCE_FUTURES_UA},
                               timeout=10, follow_redirects=True)
            if r.status_code >= 400:
                continue
            srv = int((r.json() or {}).get("serverTime") or 0)
            if srv <= 0:
                continue
            t1 = int(time.time() * 1000)
            _FAPI["timeOffsetMs"] = int(srv - (t0 + t1) / 2)
            _FAPI["timeSyncTs"] = time.time()
            _FAPI["activeHost"] = base
            return _FAPI["timeOffsetMs"]
        except Exception:  # noqa: BLE001
            continue
    return _FAPI.get("timeOffsetMs", 0)


async def fapi_signed(http, method, path, params, _retry=True):
    if not BINANCE_API_KEY or not BINANCE_API_SECRET:
        raise RuntimeError("Binance API key/secret not configured (Futures permission required)")
    p = {k: (str(v).lower() if isinstance(v, bool) else str(v)) for k, v in params.items() if v is not None}
    p["timestamp"] = str(int(time.time() * 1000) + int(_FAPI.get("timeOffsetMs", 0)))
    p.setdefault("recvWindow", "10000")
    query = urlencode(p)
    sig = hmac.new(BINANCE_API_SECRET.encode(), query.encode(), hashlib.sha256).hexdigest()
    headers = {"X-MBX-APIKEY": BINANCE_API_KEY, "User-Agent": BINANCE_FUTURES_UA}
    hosts = _fapi_hosts()
    last = None
    for base in hosts:
        url = f"{base}{path}?{query}&signature={sig}"
        try:
            # follow_redirects so a legit edge redirect resolves to the real JSON response
            r = await http.request(method, url, headers=headers, timeout=15, follow_redirects=True)
        except Exception as e:  # noqa: BLE001
            last = f"{base} -> {str(e)[:80]}"
            continue
        # 403/451 = banned/geo-blocked; 3xx that didn't resolve = this mirror won't serve the
        # write (mirrors redirect order POSTs to the canonical host) -> try the next mirror
        if r.status_code in (403, 451) or 300 <= r.status_code < 400:
            last = f"{base} -> HTTP {r.status_code}"
            continue
        try:
            data = r.json()
        except Exception:  # noqa: BLE001
            # non-JSON (e.g. an nginx HTML redirect/error page) is NOT a valid order response —
            # never treat it as success; move on to the next mirror
            last = f"{base} -> non-JSON HTTP {r.status_code} ({r.text[:60].strip()})"
            continue
        if not isinstance(data, (dict, list)):
            last = f"{base} -> unexpected body"
            continue
        code = int(data.get("code", 0) or 0) if isinstance(data, dict) else 0
        if r.status_code >= 400 or code < 0:
            # clock drift -> resync Binance server time and retry ONCE with a fresh signature
            if code == -1021 and _retry:
                await _fapi_sync_time(http)
                return await fapi_signed(http, method, path, params, _retry=False)
            raise RuntimeError(f"binance-futures {r.status_code}: {str(data)[:200]}")
        _FAPI["activeHost"] = base  # remember the working mirror
        return data
    raise RuntimeError(f"binance-futures: no host returned a valid response (403/451/redirect). tried {len(hosts)} mirrors. last: {last}")


async def fapi_position_mode(http, force=False):
    """True = Hedge mode (positionSide LONG/SHORT), False = One-way (BOTH). Detected, never guessed."""
    now = time.time()
    if not force and _FAPI["mode"] is not None and now - _FAPI["modeTs"] < 300:
        return _FAPI["mode"]
    res = await fapi_signed(http, "GET", "/fapi/v1/positionSide/dual", {})
    _FAPI["mode"] = bool(res.get("dualSidePosition"))
    _FAPI["modeTs"] = now
    return _FAPI["mode"]


async def _fapi_round_qty(http, symbol, qty):
    """Round quantity down to the symbol's MARKET_LOT_SIZE stepSize (best-effort; falls back to
    the raw qty if exchangeInfo can't be fetched, e.g. geo-blocked)."""
    try:
        now = time.time()
        if not _FAPI["lots"] or now - _FAPI["lotsTs"] > 3600:
            info = None
            for base in _fapi_hosts():
                try:
                    r = await http.get(f"{base}/fapi/v1/exchangeInfo",
                                       headers={"User-Agent": BINANCE_FUTURES_UA}, timeout=15)
                    if r.status_code in (403, 451):
                        continue
                    info = r.json()
                    _FAPI["activeHost"] = base
                    break
                except Exception:  # noqa: BLE001
                    continue
            lots = {}
            ticks = {}
            lots_s = {}
            ticks_s = {}
            for s in (info or {}).get("symbols", []):
                step = None
                tick = None
                for f in s.get("filters", []):
                    if f.get("filterType") in ("MARKET_LOT_SIZE", "LOT_SIZE"):
                        step = f.get("stepSize")
                    if f.get("filterType") == "PRICE_FILTER":
                        tick = f.get("tickSize")
                if step:
                    lots[s["symbol"]] = float(step)
                    lots_s[s["symbol"]] = str(step)
                if tick:
                    ticks[s["symbol"]] = float(tick)
                    ticks_s[s["symbol"]] = str(tick)
            if lots:
                _FAPI["lots"] = lots
                _FAPI["ticks"] = ticks
                _FAPI["lotsStr"] = lots_s
                _FAPI["ticksStr"] = ticks_s
                _FAPI["lotsTs"] = now
        step = _FAPI["lots"].get(symbol.upper())
        if step and step > 0:
            return math.floor(qty / step) * step
    except Exception:  # noqa: BLE001
        pass
    return qty


async def _fapi_round_price(http, symbol, price):
    """Round a price to the symbol's PRICE_FILTER tickSize (populated alongside lots)."""
    try:
        if not _FAPI["lots"]:
            await _fapi_round_qty(http, symbol, 1.0)  # warms both lots + ticks caches
        tick = _FAPI.get("ticks", {}).get(symbol.upper())
        if tick and tick > 0:
            rounded = math.floor(price / tick) * tick
            decimals = max(0, len(f"{tick:.10f}".rstrip("0").split(".")[-1])) if tick < 1 else 0
            return round(rounded, decimals)
    except Exception:  # noqa: BLE001
        pass
    return price


async def _fapi_warm_filters(http, symbol):
    """Ensure the stepSize/tickSize string caches are populated (warms via exchangeInfo)."""
    if not _FAPI.get("lotsStr"):
        await _fapi_round_qty(http, symbol, 1.0)


async def _fapi_fmt_qty(http, symbol, qty):
    """Quantity as an exact stepSize-multiple decimal STRING, floored (fixes -1111)."""
    await _fapi_warm_filters(http, symbol)
    step = _FAPI.get("lotsStr", {}).get(symbol.upper())
    if step:
        return _floor_step(qty, step)
    return (format(float(qty), ".8f").rstrip("0").rstrip(".")) or "0"


async def _fapi_fmt_price(http, symbol, price, direction="down"):
    """Price/trigger as an exact tickSize-multiple decimal STRING (fixes -1111). direction 'up'/
    'down' controls rounding so stop triggers stay on the correct side of the mark (fixes -2021)."""
    await _fapi_warm_filters(http, symbol)
    tick = _FAPI.get("ticksStr", {}).get(symbol.upper())
    if tick:
        return _round_tick(price, tick, direction)
    return (format(float(price), ".8f").rstrip("0").rstrip(".")) or "0"


async def _fapi_book_ticker(http, symbol):
    """Best bid/ask (public market-data) used to price an aggressive crossing LIMIT order."""
    try:
        r = await http.get(f"{_fapi_base()}/fapi/v1/ticker/bookTicker",
                           params={"symbol": symbol.upper()},
                           headers={"User-Agent": BINANCE_FUTURES_UA}, timeout=10, follow_redirects=True)
        if r.status_code < 400:
            d = r.json() or {}
            bid = float(d.get("bidPrice") or 0)
            ask = float(d.get("askPrice") or 0)
            if bid > 0 and ask > 0:
                return bid, ask
    except Exception:  # noqa: BLE001
        pass
    return None, None


def _limit_slip():
    """Aggressive-limit slippage cap as a fraction. When the limit-slip system is OFF the cap is
    zero -> every order is still a LIMIT priced exactly at the book/trigger (no buffer, may rest)."""
    cfg = BOT["config"]
    if not cfg.get("limitSlipEnabled", False):
        return 0.0
    try:
        return max(0.001, min(5.0, float(cfg.get("limitSlippagePct", 0.05)))) / 100.0
    except Exception:  # noqa: BLE001
        return 0.0005


async def _fapi_set_leverage(http, symbol, lev):
    lev = max(1, min(125, int(lev or 1)))
    return await fapi_signed(http, "POST", "/fapi/v1/leverage", {"symbol": symbol.upper(), "leverage": lev})


def _extract_order_id(res):
    """Pull the order id out of a Binance Futures order response regardless of key casing,
    and never return it as None when the order actually went through (fall back to clientOrderId)."""
    if not isinstance(res, dict):
        return None
    oid = res.get("orderId")
    if oid is None:
        oid = res.get("orderID")
    if oid is None:
        oid = res.get("clientOrderId") or res.get("origClientOrderId")
    return str(oid) if oid is not None else None


async def _fapi_market_open(http, symbol, is_long, qty, lev, limit_price=None):
    # Aggressive crossing LIMIT (IOC): fills immediately against the book like a market order but
    # never worse than the slippage cap (limitSlippagePct). Replaces the old plain MARKET entry.
    hedge = await fapi_position_mode(http)
    await _fapi_set_leverage(http, symbol, lev)
    slip = _limit_slip()
    bid, ask = await _fapi_book_ticker(http, symbol)
    if is_long:
        ref = ask or await _fapi_last_price(http, symbol)
        px = await _fapi_fmt_price(http, symbol, ref * (1 + slip), "up")
    else:
        ref = bid or await _fapi_last_price(http, symbol)
        px = await _fapi_fmt_price(http, symbol, ref * (1 - slip), "down")
    qty_s = await _fapi_fmt_qty(http, symbol, qty)
    params = {"symbol": symbol.upper(), "side": "BUY" if is_long else "SELL", "type": "LIMIT",
              "timeInForce": "IOC", "quantity": qty_s, "price": px, "newOrderRespType": "RESULT",
              "positionSide": ("LONG" if is_long else "SHORT") if hedge else "BOTH"}
    res = await fapi_signed(http, "POST", "/fapi/v1/order", params)
    logger.info("FUTURES open raw response (%s %s LIMIT IOC @%s): %s", symbol, "BUY" if is_long else "SELL", px, res)
    executed = float(res.get("executedQty", 0) or 0) or float(qty_s or 0)
    ap = float(res.get("avgPrice", 0) or 0)
    return {"executedQty": executed, "fillPrice": ap, "orderId": _extract_order_id(res), "raw": res}


async def _fapi_order_status(http, symbol, order_id):
    """Query a single order's live status (used to detect pending-entry fills)."""
    return await fapi_signed(http, "GET", "/fapi/v1/order", {"symbol": symbol.upper(), "orderId": order_id})


async def _fapi_cancel_order(http, symbol, order_id):
    """Cancel a resting order (used when a pending entry times out). Best-effort."""
    return await fapi_signed(http, "DELETE", "/fapi/v1/order", {"symbol": symbol.upper(), "orderId": order_id})


async def _fapi_market_close(http, symbol, is_long, qty):
    """Close via an aggressive crossing LIMIT (IOC) in the opposite direction. One-way:
    reduceOnly=true. Hedge: positionSide leg (reduceOnly not allowed)."""
    hedge = await fapi_position_mode(http)
    slip = _limit_slip()
    bid, ask = await _fapi_book_ticker(http, symbol)
    if is_long:
        side = "SELL"
        ref = bid or await _fapi_last_price(http, symbol)
        px = await _fapi_fmt_price(http, symbol, ref * (1 - slip), "down")
    else:
        side = "BUY"
        ref = ask or await _fapi_last_price(http, symbol)
        px = await _fapi_fmt_price(http, symbol, ref * (1 + slip), "up")
    qty_s = await _fapi_fmt_qty(http, symbol, qty)
    params = {"symbol": symbol.upper(), "side": side, "type": "LIMIT", "timeInForce": "IOC",
              "quantity": qty_s, "price": px, "newOrderRespType": "RESULT"}
    if hedge:
        params["positionSide"] = "LONG" if is_long else "SHORT"
    else:
        params["positionSide"] = "BOTH"
        params["reduceOnly"] = True
    res = await fapi_signed(http, "POST", "/fapi/v1/order", params)
    logger.info("FUTURES close raw response (%s LIMIT IOC @%s): %s", symbol, px, res)
    ap = float(res.get("avgPrice", 0) or 0)
    return {"fillPrice": ap, "orderId": _extract_order_id(res), "raw": res}


async def _fapi_last_price(http, symbol):
    """Fresh public last/mark price for one symbol (market-data endpoint, not geo-blocked and
    not signed). Used by the signal-time straddle guard to compare against the entry band."""
    url = f"{_fapi_base()}/fapi/v1/ticker/price"
    r = await http.get(url, params={"symbol": symbol.upper()},
                       headers={"User-Agent": BINANCE_FUTURES_UA}, timeout=10, follow_redirects=True)
    if r.status_code >= 400:
        raise RuntimeError(f"ticker {r.status_code}")
    return float((r.json() or {}).get("price") or 0)


async def _fapi_positions(http, symbol=None):
    p = {"symbol": symbol.upper()} if symbol else {}
    rows = await fapi_signed(http, "GET", "/fapi/v2/positionRisk", p)
    if not isinstance(rows, list):
        return []
    return [x for x in rows if isinstance(x, dict) and float(x.get("positionAmt", 0) or 0) != 0]


async def _fapi_place_stop_entry(http, symbol, is_long, qty, stop_price):
    """Place a CONDITIONAL breakout entry as a STOP (stop-LIMIT) via Binance's Algo Service.
    BUY triggers when mark >= triggerPrice (LONG), SELL when mark <= triggerPrice (SHORT); on
    trigger a crossing LIMIT fills within the slippage cap. Trigger is rounded AWAY from mark
    (long up / short down) so it is never 'already triggered' (-2021); qty/price are exact
    step/tick multiples (-1111). Uses /fapi/v1/algoOrder (classic /order rejects STOP -4120)."""
    hedge = await fapi_position_mode(http)
    slip = _limit_slip()
    qty_s = await _fapi_fmt_qty(http, symbol, qty)
    trig = await _fapi_fmt_price(http, symbol, stop_price, "up" if is_long else "down")
    if is_long:
        lim = await _fapi_fmt_price(http, symbol, float(trig) * (1 + slip), "up")
    else:
        lim = await _fapi_fmt_price(http, symbol, float(trig) * (1 - slip), "down")
    params = {"symbol": symbol.upper(), "side": "BUY" if is_long else "SELL",
              "type": "STOP", "algoType": "CONDITIONAL", "triggerPrice": trig, "price": lim,
              "timeInForce": "GTC", "quantity": qty_s, "workingType": "MARK_PRICE",
              "priceProtect": "false", "newOrderRespType": "RESULT",
              "positionSide": ("LONG" if is_long else "SHORT") if hedge else "BOTH"}
    res = await fapi_signed(http, "POST", "/fapi/v1/algoOrder", params)
    logger.info("FUTURES algo STOP entry raw (%s %s trig@%s lim@%s): %s", symbol,
                "BUY" if is_long else "SELL", trig, lim, res)
    algo_id = res.get("algoId") or res.get("clientAlgoId") or _extract_order_id(res)
    return {"algoId": algo_id, "triggerPrice": float(trig), "qty": float(qty_s or 0), "raw": res}


async def _fapi_place_native_tpsl(http, symbol, is_long, qty, tp_price, sl_price, reduce_only=True):
    """Place native TP (TAKE_PROFIT limit) + SL (STOP limit) CONDITIONAL algo orders so the
    exchange closes the position with a crossing LIMIT within the slippage cap. Each leg carries
    quantity; reduce_only=True (one-way) attaches to an existing position; reduce_only=False is
    used to PRE-PLACE the straddle's TP/SL with the entry (no position yet), the OPPOSITE leg
    being cancelled on fill (OCO). Triggers rounded to the correct side of mark; qty/price exact."""
    hedge = await fapi_position_mode(http)
    exit_side = "SELL" if is_long else "BUY"
    pos_side = ("LONG" if is_long else "SHORT") if hedge else "BOTH"
    slip = _limit_slip()
    qty_s = await _fapi_fmt_qty(http, symbol, qty) if qty else None
    out = {}
    # long: TP above (round up) / SL below (round down).  short: TP below (down) / SL above (up).
    legs = (("tp", "TAKE_PROFIT", tp_price, "up" if is_long else "down"),
            ("sl", "STOP", sl_price, "down" if is_long else "up"))
    for tag, otype, px, trig_dir in legs:
        if px is None or px <= 0:
            continue
        trig = await _fapi_fmt_price(http, symbol, px, trig_dir)
        # crossing LIMIT past the trigger in the fill direction (SELL below / BUY above)
        if exit_side == "SELL":
            lim = await _fapi_fmt_price(http, symbol, float(trig) * (1 - slip), "down")
        else:
            lim = await _fapi_fmt_price(http, symbol, float(trig) * (1 + slip), "up")
        params = {"symbol": symbol.upper(), "side": exit_side, "type": otype,
                  "algoType": "CONDITIONAL", "triggerPrice": trig, "price": lim,
                  "timeInForce": "GTC", "workingType": "MARK_PRICE", "priceProtect": "false",
                  "positionSide": pos_side, "newOrderRespType": "RESULT"}
        if qty_s:
            params["quantity"] = qty_s
        if reduce_only and not hedge:
            params["reduceOnly"] = "true"
        try:
            res = await fapi_signed(http, "POST", "/fapi/v1/algoOrder", params)
            out[tag] = {"algoId": res.get("algoId") or _extract_order_id(res), "triggerPrice": float(trig)}
        except Exception as e:  # noqa: BLE001
            out[tag] = {"error": str(e)[:150]}
    return out


async def _fapi_algo_status(http, symbol, algo_id):
    """Query one CONDITIONAL algo order by algoId (/fapi/v1/algoOrder)."""
    return await fapi_signed(http, "GET", "/fapi/v1/algoOrder", {"algoId": algo_id})


async def _fapi_algo_cancel(http, symbol, algo_id):
    """Cancel one CONDITIONAL algo order by algoId (/fapi/v1/algoOrder)."""
    return await fapi_signed(http, "DELETE", "/fapi/v1/algoOrder", {"algoId": algo_id})


async def _fapi_open_algo_orders(http, symbol):
    """Currently-open conditional algo orders for a symbol (post Dec-2025 migration)."""
    rows = await fapi_signed(http, "GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol.upper(), "algoType": "CONDITIONAL"})
    return rows if isinstance(rows, list) else (rows or {}).get("orders", []) if isinstance(rows, dict) else []


async def _fapi_open_orders(http, symbol):
    """Classic open orders for a symbol (legacy reduce-only TP/SL still surface here)."""
    rows = await fapi_signed(http, "GET", "/fapi/v1/openOrders", {"symbol": symbol.upper()})
    return rows if isinstance(rows, list) else []


async def _bin_position_protected(http, sym, closing_side, position_side):
    """True if the open position already has a NEW reduce-only / close-all protective TP or SL
    (STOP_MARKET / TAKE_PROFIT_MARKET) on Binance — checks both the algo and classic collections."""
    def _is_prot(o):
        t = str(o.get("orderType") or o.get("origType") or o.get("type") or "").upper()
        if t not in ("STOP_MARKET", "TAKE_PROFIT_MARKET"):
            return False
        ro = o.get("reduceOnly") is True or str(o.get("reduceOnly")).lower() == "true"
        cp = o.get("closePosition") is True or str(o.get("closePosition")).lower() == "true"
        if not (ro or cp):
            return False
        st = str(o.get("algoStatus") or o.get("status") or "NEW").upper()
        if st not in ("NEW", "WORKING"):
            return False
        if o.get("symbol") and o.get("symbol") != sym:
            return False
        if closing_side and o.get("side") and o.get("side") != closing_side:
            return False
        ps = o.get("positionSide", "BOTH")
        if ps != "BOTH" and position_side != "BOTH" and ps != position_side:
            return False
        return True
    try:
        for o in (await _fapi_open_algo_orders(http, sym)) or []:
            if _is_prot(o):
                return True
    except Exception:  # noqa: BLE001
        pass
    try:
        for o in (await _fapi_open_orders(http, sym)) or []:
            if _is_prot(o):
                return True
    except Exception:  # noqa: BLE001
        pass
    return False





_HL = {"exchange": None, "info": None, "net": None, "agentAddr": None, "mainAddr": None}


def _get_hl_exchange():
    """Build a Hyperliquid Exchange. signer = API/agent private key; account_address = MAIN
    funded wallet that approved the agent. These are NOT the same address for agent wallets."""
    import eth_account
    from hyperliquid.exchange import Exchange
    from hyperliquid.info import Info
    from hyperliquid.utils import constants
    key = os.environ.get("HYPERLIQUID_PRIVATE_KEY", "") or os.environ.get("HYPERLIQUID_SECRET_KEY", "")
    addr = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "") or os.environ.get("HYPERLIQUID_MAIN_WALLET", "")
    if not key or not addr:
        raise RuntimeError("Hyperliquid key/address not configured")
    net = "testnet" if BOT["config"].get("hlTestnet") else "mainnet"
    base = constants.TESTNET_API_URL if net == "testnet" else constants.MAINNET_API_URL
    signer = eth_account.Account.from_key(key)
    _HL["agentAddr"] = signer.address
    _HL["mainAddr"] = addr
    # DEBUG: verify the wallet derived from the secret is the expected API/agent wallet
    logger.info("Hyperliquid init | net=%s | Main(account_address)=%s | API wallet derived from secret=%s | same=%s",
                net, addr, signer.address, signer.address.lower() == addr.lower())
    if _HL["exchange"] is None or _HL["net"] != net:
        _HL["info"] = Info(base, skip_ws=True)
        _HL["exchange"] = Exchange(signer, base, account_address=addr)
        _HL["net"] = net
    return _HL["exchange"]


async def _ensure_hl_ready():
    """Build the HL client and load the coin/szDecimals map (blocking calls off the loop)."""
    def _build():
        _get_hl_exchange()
        if not hlconv.meta_loaded():
            hlconv.load_hl_meta(_HL["info"])
    await asyncio.to_thread(_build)


async def _hl_market_open(coin, size, is_buy=True, leverage=None, is_cross=True, slippage=0.01):
    ex = _get_hl_exchange()
    if leverage:
        # perps: set leverage + margin mode per coin (clamped to the coin's max)
        lev = max(1, min(int(leverage), hlconv.max_leverage(coin)))
        try:
            await asyncio.to_thread(ex.update_leverage, lev, coin, bool(is_cross))
        except Exception as e:  # noqa: BLE001
            jlog("warn", symbol=coin, message=f"update_leverage failed: {str(e)[:120]}", live=True)
    res = await asyncio.to_thread(ex.market_open, coin, is_buy, size, None, slippage)
    if res.get("status") != "ok":
        raise RuntimeError(str(res)[:200])
    data = res.get("response", {}).get("data", {}) or {}
    statuses = data.get("statuses", []) or []
    filled = next((s["filled"] for s in statuses if isinstance(s, dict) and "filled" in s), None)
    # fill price can arrive as filled.avgPx, data.fills[0].px, or data.avgPx depending on SDK/route
    px = None
    if filled:
        px = filled.get("avgPx") or filled.get("px")
    if px in (None, ""):
        fills = data.get("fills") or []
        if fills and isinstance(fills[0], dict):
            px = fills[0].get("px") or fills[0].get("avgPx")
    if px in (None, ""):
        px = data.get("avgPx")
    fill_px = float(px) if px not in (None, "") else 0.0
    if not fill_px:
        # fallback: read the current mid price from Hyperliquid so we never store a 0/None fill
        try:
            mids = _HL["info"].all_mids()
            fill_px = float(mids.get(coin) or 0.0)
        except Exception:  # noqa: BLE001
            fill_px = 0.0
    exec_sz = filled.get("totalSz") if filled else None
    exec_sz = float(exec_sz) if exec_sz not in (None, "") else float(size)
    return {"fillPrice": fill_px, "executedQty": exec_sz}


async def _hl_market_close(base_coin):
    ex = _get_hl_exchange()
    res = await asyncio.to_thread(ex.market_close, base_coin)
    if res and res.get("status") != "ok":
        raise RuntimeError(str(res)[:200])
    statuses = (res or {}).get("response", {}).get("data", {}).get("statuses", []) or []
    # a reduce-only close can be REJECTED while top-level status is still "ok" -> surface it
    for s in statuses:
        if isinstance(s, dict) and s.get("error"):
            raise RuntimeError(str(s["error"])[:200])
    filled = next((s["filled"] for s in statuses if isinstance(s, dict) and "filled" in s), None)
    return {"fillPrice": float(filled["avgPx"]) if (filled and filled.get("avgPx")) else 0.0}


def _hl_addr():
    return os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "") or os.environ.get("HYPERLIQUID_MAIN_WALLET", "")


async def _hl_positions_map():
    """Return {COIN(upper): {'szi': signed_size, 'entryPx': float, 'upnl': float}} from the
    exchange (source of truth). Returns None if the query fails (unknown state)."""
    def _q():
        st = _HL["info"].user_state(_hl_addr())
        out = {}
        for ap in st.get("assetPositions", []) or []:
            p = ap.get("position", {}) or {}
            coin = str(p.get("coin", "")).upper()
            szi = float(p.get("szi") or 0.0)
            if not coin or szi == 0:
                continue
            out[coin] = {"szi": szi,
                         "entryPx": float(p.get("entryPx") or 0.0),
                         "upnl": float(p.get("unrealizedPnl") or 0.0)}
        return out
    try:
        return await asyncio.to_thread(_q)
    except Exception:  # noqa: BLE001
        return None


async def _hl_position_size(coin):
    m = await _hl_positions_map()
    if m is None:
        return None
    return m.get(str(coin).upper(), {}).get("szi", 0.0)


async def _hl_place_tpsl(coin, is_long, sz, tp_px, sl_px):
    """Place reduce-only TP + SL trigger orders on Hyperliquid so the EXCHANGE closes the
    position when target/stop is hit (survives server downtime, executes instantly).
    Either leg may be None (e.g. trailing positions have no fixed TP) — skip those.
    Returns [{"tag","status","oid"}] so callers can track/cancel the exact order."""
    def _place():
        ex = _get_hl_exchange()
        close_is_buy = not is_long  # close a LONG -> sell; close a SHORT -> buy
        out = []
        for tag, trig in (("tp", tp_px), ("sl", sl_px)):
            if trig is None:
                continue  # no fixed level for this leg (trailing manages it in software)
            try:
                trig_f = float(trig)
            except (TypeError, ValueError):
                continue
            if trig_f <= 0:
                continue
            trig_r = hlconv.round_price(coin, trig_f) or trig_f
            lim = trig_r * (1.08 if close_is_buy else 0.92)  # aggressive limit so market trigger fills
            lim_r = hlconv.round_price(coin, lim) or trig_r
            ot = {"trigger": {"triggerPx": trig_r, "isMarket": True, "tpsl": tag}}
            try:
                r = ex.order(coin, close_is_buy, sz, lim_r, ot, reduce_only=True)
                out.append({"tag": tag, "status": r.get("status") if isinstance(r, dict) else "ok",
                            "oid": _extract_oid(r)})
            except Exception as e:  # noqa: BLE001
                out.append({"tag": tag, "status": f"err:{str(e)[:80]}", "oid": None})
        return out
    return await asyncio.to_thread(_place)


def _extract_oid(r):
    """Pull the order id out of a Hyperliquid order response (resting or filled)."""
    try:
        st = r["response"]["data"]["statuses"][0]
        if isinstance(st, dict):
            return (st.get("resting") or st.get("filled") or {}).get("oid")
    except Exception:  # noqa: BLE001
        pass
    return None


def _order_coin(o):
    return (o.get("coin") or (o.get("order") or {}).get("coin") or "")


def _order_oid(o):
    return o.get("oid") if o.get("oid") is not None else (o.get("order") or {}).get("oid")


def _hl_list_orders(coin):
    """Return raw open orders (resting + trigger) for a coin, matching case-insensitively and
    handling both the flat and {'order': {...}} response shapes across SDK routes."""
    addr = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "") or os.environ.get("HYPERLIQUID_MAIN_WALLET", "")
    orders = []
    for getter in ("frontend_open_orders", "open_orders"):
        try:
            fn = getattr(_HL["info"], getter, None)
            if not fn:
                continue
            got = fn(addr) or []
            if got:
                orders = got
                break
        except Exception:  # noqa: BLE001
            continue
    cu = str(coin).upper()
    return [o for o in orders if str(_order_coin(o)).upper() == cu]


async def _hl_sync_stop(pos, sym, stop_price):
    """CANCEL-REPLACE the native reduce-only SL on Hyperliquid so the exchange always holds
    exactly ONE stop at the latest trailed price. Cancels the tracked SL by oid, sweeps any
    stragglers for the coin, places one fresh SL, then verifies only one remains."""
    cfg = BOT["config"]
    if cfg["dryRun"] or pos.get("dryRun") or cfg.get("exchange") != "hyperliquid" or not cfg.get("hlNativeTpsl", True):
        return
    hl_coin = hlconv.convert_binance_to_hyperliquid(pos["base"])
    if not hl_coin:
        return
    is_long = pos.get("side", "long") == "long"
    sz = hlconv.round_size(hl_coin, pos["qty"]) or pos["qty"]
    old_px = pos.get("nativeSlPrice")
    try:
        await _ensure_hl_ready()
        cancelled = await _hl_cancel_coin(hl_coin)  # kill ALL existing SL/TP triggers for this coin
        res = await _hl_place_tpsl(hl_coin, is_long, sz, tp_px=None, sl_px=stop_price)
        new_oid = next((r.get("oid") for r in res if r.get("tag") == "sl"), None)
        # verify: ensure exactly ONE SL trigger survives (cancel any extra, keep the newest)
        removed = await _hl_dedupe_sl(hl_coin, new_oid)
        pos["nativeSlPrice"] = stop_price
        pos["nativeSlOid"] = new_oid
        _op = f"{old_px:.6g}" if isinstance(old_px, (int, float)) else "none"
        jlog("tpsl", symbol=hl_coin, base=pos["base"], sl=stop_price, live=True,
             message=f"CANCELED old SL {_op} -> PLACED new SL {stop_price:.6g} (cancelled {cancelled + removed} stale, oid={new_oid})")
    except Exception as ex:  # noqa: BLE001
        jlog("warn", symbol=hl_coin, base=pos["base"], live=True,
             message=f"native SL move failed ({str(ex)[:100]}) — software monitor still active")


async def _hl_dedupe_sl(coin, keep_oid):
    """Safety net: cancel every SL trigger for `coin` except `keep_oid`, so only one stop ever
    rests on the exchange. Returns the number cancelled."""
    def _dd():
        ex = _get_hl_exchange()
        removed = 0
        for o in _hl_list_orders(coin):
            oid = _order_oid(o)
            is_trig = o.get("isTrigger") or (o.get("order") or {}).get("isTrigger") or o.get("triggerPx") or o.get("orderType")
            if oid is None or oid == keep_oid or not is_trig:
                continue
            try:
                ex.cancel(coin, oid)
                removed += 1
            except Exception:  # noqa: BLE001
                pass
        return removed
    try:
        return await asyncio.to_thread(_dd)
    except Exception:  # noqa: BLE001
        return 0



async def _hl_cancel_coin(coin):
    """Cancel ALL resting + trigger (TP/SL) orders for a coin. Trigger orders do NOT show up
    in open_orders — they only appear in frontend_open_orders — and item shape can be flat or
    nested under 'order', so we handle both (prevents duplicate SLs stacking up). Best-effort."""
    def _cxl():
        ex = _get_hl_exchange()
        n = 0
        seen = set()
        for o in _hl_list_orders(coin):
            oid = _order_oid(o)
            if oid is None or oid in seen:
                continue
            seen.add(oid)
            try:
                ex.cancel(coin, oid)
                n += 1
            except Exception:  # noqa: BLE001
                pass
        return n
    try:
        return await asyncio.to_thread(_cxl)
    except Exception:  # noqa: BLE001
        return 0


async def _register_pending_futures(http, sym, base, is_long, qty, lev, limit_price, now,
                                    source, pos_key, tp_price, sl_price, slip_pct):
    """Slippage-triggered entry: register a pending Binance USD-M entry at the slippage level.
    When the mark reaches that level (LONG -buf% below / SHORT +buf% above) a plain MARKET order
    is fired for instant fill. Auto-cancels if it is not triggered within FUT_PENDING_EXPIRY (5 min).
    No resting order sits on the book — we monitor the mark and market-fill on trigger."""
    cfg = BOT["config"]
    pkey = pos_key or sym
    if pkey in BOT["pendingFutures"] or pkey in BOT["positions"]:
        return  # already pending or already open — don't stack duplicate entries
    sim = cfg["dryRun"]
    store_qty = qty * max(1, int(lev or 1)) if sim else qty
    BOT["pendingFutures"][pkey] = {
        "symbol": sym, "base": base, "side": "long" if is_long else "short",
        "limitPrice": limit_price, "qty": store_qty, "lev": lev, "createdTs": now,
        "source": source, "posKey": pkey, "orderId": None, "dryRun": sim,
        "tpPrice": tp_price, "slPrice": sl_price,
    }
    jlog("futures_pending", symbol=sym, base=base, side="long" if is_long else "short",
         price=limit_price, live=not sim, venue="binance_futures",
         message=f"FUTURES PENDING {'LONG' if is_long else 'SHORT'} {sym} · market-fill when mark hits {limit_price:.6g} (slip {slip_pct}%) · waits up to {int(cfg.get('futPendingTimeoutSec', 300))}s")


def _fill_pending_futures(pend, fill_price, now):
    """Turn a matched pending entry into a tracked position (shared by SIM + LIVE fill paths)."""
    cfg = BOT["config"]
    is_long = pend["side"] == "long"
    tp_price, sl_price = pend["tpPrice"], pend["slPrice"]
    # FIXED TP/SL when Smart Trailing is OFF (applies to every entry); otherwise use the
    # fixed defaults only when no explicit levels were carried on the pending entry.
    if (not cfg.get("trailEnabled", True)) or (tp_price is None and sl_price is None):
        if is_long:
            tp_price = fill_price * (1 + cfg["tpPct"] / 100)
            sl_price = fill_price * (1 - cfg["slPct"] / 100)
        else:
            tp_price = fill_price * (1 - cfg["tpPct"] / 100)
            sl_price = fill_price * (1 + cfg["slPct"] / 100)
    pos = {
        "symbol": pend["symbol"], "base": pend["base"], "side": pend["side"],
        "entryPrice": fill_price, "qty": pend["qty"], "quoteSpent": fill_price * pend["qty"],
        "tpPrice": tp_price, "slPrice": sl_price, "openedTs": now, "orderId": pend.get("orderId"),
        "dryRun": pend["dryRun"], "source": pend["source"], "posKey": pend["posKey"],
    }
    BOT["positions"][pend["posKey"]] = pos
    BOT["lastTradeTs"][pend["symbol"]] = now
    jlog("entry", symbol=pend["symbol"], base=pend["base"], side="buy" if is_long else "short",
         price=fill_price, qty=pend["qty"], spent=pos["quoteSpent"], tp=tp_price, sl=sl_price,
         source=pend["source"], mode="SIM" if pend["dryRun"] else "LIVE",
         message=f"FUTURES FILLED {'LONG' if is_long else 'SHORT'} {pend['symbol']} @ {fill_price:.6g}")


async def _open_position(http, sym, price, now, side="long", tp_price=None, sl_price=None, source="signal", leverage=None, is_cross=None, pos_key=None):
    cfg = BOT["config"]
    is_long = side == "long"
    qty = cfg["maxPositionUsdt"] / price if price > 0 else 0
    order_id = None
    if leverage is not None:
        lev = leverage
    elif cfg.get("exchange") == "binance_futures":
        lev = cfg.get("futuresLeverage", 3)
    else:
        lev = cfg.get("hlLeverage", 1)
    cross = is_cross if is_cross is not None else cfg.get("hlCrossMargin", True)
    # FUTURES entry buffer (Binance USD-M only): shapes the SIM preview fill. LONG previews at
    # -buf% below mark, SHORT at +buf% above. Live entry is always a plain MARKET order at mark.
    # 0 = off (fill at mark).
    fut_buf = 0.0
    if cfg.get("exchange") == "binance_futures":
        fut_buf = max(0.0, (cfg.get("futLongBufferPct", 0.0) if is_long else cfg.get("futShortBufferPct", 0.0)) or 0.0)
    cap_price = None
    if fut_buf > 0:
        cap_price = price * (1 - fut_buf / 100) if is_long else price * (1 + fut_buf / 100)
    # base coin, stripped of USDT/USDC (safe even if sym dropped out of the latest snapshot)
    base = (STATE["latest"].get(sym) or {}).get("base") or hlconv.strip_quote(sym)
    # IOC / slippage-limit system (Binance USD-M, buffer>0): don't fill at market now — place a
    # slippage-priced order that waits up to 5 min for a fill, else auto-cancels the entry.
    if fut_buf > 0 and cfg.get("exchange") == "binance_futures":
        await _register_pending_futures(http, sym, base, is_long, qty, lev, cap_price, now,
                                        source, pos_key, tp_price, sl_price, fut_buf)
        return
    if cfg["dryRun"]:
        # simulated fill at mark; leverage scales the simulated exposure.
        qty = qty * max(1, int(lev or 1))
        fill = price
        executed = qty
    elif cfg.get("exchange") == "hyperliquid":
        try:
            await _ensure_hl_ready()
            conv = hlconv.get_rounded_size_and_price(base, qty, price)
            if conv is None:
                # coin not listed on Hyperliquid perps, or size rounds to 0 -> skip + log once
                skipped = BOT.setdefault("hlSkipped", set())
                if base not in skipped:
                    skipped.add(base)
                    reason = "not listed on Hyperliquid perps" if hlconv.convert_binance_to_hyperliquid(base) is None else "order size rounds to 0"
                    jlog("skip", symbol=sym, base=base, message=f"{base}: {reason} — skipped", live=True, venue="hyperliquid")
                return
            hl_coin, rsize, _ = conv
            r = await _hl_market_open(hl_coin, rsize, is_buy=is_long,
                                      leverage=lev, is_cross=cross,
                                      slippage=max(0.0, cfg.get("hlSlippagePct", 0.0001)) / 100.0)
            fill = r["fillPrice"] or price
            executed = r["executedQty"] or rsize
        except Exception as e:  # noqa: BLE001
            # show the actual Hyperliquid coin sent (e.g. CRV), not the Binance pair (CRVUSDT)
            hl_coin = locals().get("hl_coin") or hlconv.convert_binance_to_hyperliquid(base) or base
            jlog("error", symbol=hl_coin, action="LONG" if is_long else "SHORT",
                 message=f"HL sent coin '{hl_coin}': {str(e)[:180]}", live=True, venue="hyperliquid")
            return
    elif cfg.get("exchange") == "binance_futures":
        try:
            r = await _fapi_market_open(http, sym, is_long, qty, lev)
            fill = r["fillPrice"] or price
            executed = r["executedQty"] or qty
            order_id = r.get("orderId")
            jlog("futures", symbol=sym, base=base, action="LONG" if is_long else "SHORT", live=True,
                 venue="binance_futures", leverage=lev, size=executed, price=fill,
                 message=f"FUTURES OPEN {'LONG' if is_long else 'SHORT'} {sym} {executed} @ {fill:.6g} · {lev}x · order {order_id}")
        except Exception as e:  # noqa: BLE001
            jlog("error", symbol=sym, action="LONG" if is_long else "SHORT", live=True, venue="binance_futures",
                 message=f"FUTURES open failed: {str(e)[:180]}")
            return
    else:
        if not is_long:
            jlog("error", symbol=sym, action="SHORT",
                 message="Short entries need Hyperliquid, Binance Futures, or simulated mode — Binance spot is long-only, short leg skipped.",
                 live=True)
            return
        try:
            r = await _live_market(http, sym, "BUY", quote_qty=cfg["maxPositionUsdt"])
            fill = r["fillPrice"] or price
            executed = r["executedQty"] or qty
            order_id = r["orderId"]
        except Exception as e:  # noqa: BLE001
            jlog("error", symbol=sym, action="BUY", message=str(e), live=True)
            return
    # FIXED TP/SL system: when Smart Trailing TP is OFF, EVERY entry — including straddle &
    # hybrid legs that would otherwise trail — uses the fixed tpPct/slPct levels set by the user.
    # When trailing is ON, straddle/hybrid keep tp_price=None (trailing manages upside); only
    # directional signals (which pass neither level) fall back to the fixed defaults.
    if not cfg.get("trailEnabled", True):
        if is_long:
            tp_price = fill * (1 + cfg["tpPct"] / 100)
            sl_price = fill * (1 - cfg["slPct"] / 100)
        else:
            tp_price = fill * (1 - cfg["tpPct"] / 100)
            sl_price = fill * (1 + cfg["slPct"] / 100)
    elif tp_price is None and sl_price is None:
        if is_long:
            tp_price = fill * (1 + cfg["tpPct"] / 100)
            sl_price = fill * (1 - cfg["slPct"] / 100)
        else:
            tp_price = fill * (1 - cfg["tpPct"] / 100)
            sl_price = fill * (1 + cfg["slPct"] / 100)
    pos = {
        "symbol": sym, "base": base, "side": side,
        "entryPrice": fill, "qty": executed, "quoteSpent": fill * executed,
        "tpPrice": tp_price, "slPrice": sl_price,
        "openedTs": now, "orderId": order_id, "dryRun": cfg["dryRun"], "source": source,
    }
    pkey = pos_key or sym
    pos["posKey"] = pkey
    BOT["positions"][pkey] = pos
    BOT["lastTradeTs"][sym] = now
    # LIVE Hyperliquid: register TP + SL as native reduce-only trigger orders on the exchange
    # so the position is closed by Hyperliquid itself when target/stop is reached.
    if not cfg["dryRun"] and cfg.get("exchange") == "hyperliquid" and cfg.get("hlNativeTpsl", True):
        hl_coin = hlconv.convert_binance_to_hyperliquid(base)
        if hl_coin:
            try:
                await _hl_cancel_coin(hl_coin)  # clear any stale triggers first
                res = await _hl_place_tpsl(hl_coin, is_long, hlconv.round_size(hl_coin, executed) or executed, tp_price, sl_price)
                pos["nativeSlOid"] = next((r.get("oid") for r in res if r.get("tag") == "sl"), None)
                if sl_price is not None:
                    pos["nativeSlPrice"] = sl_price
                _tp_s = f"{tp_price:.6g}" if tp_price is not None else "trail"
                _sl_s = f"{sl_price:.6g}" if sl_price is not None else "—"
                jlog("tpsl", symbol=hl_coin, base=base, tp=tp_price, sl=sl_price,
                     message=f"Native TP {_tp_s} / SL {_sl_s} placed on Hyperliquid: {res}", live=True)
            except Exception as e:  # noqa: BLE001
                jlog("warn", symbol=hl_coin, base=base, live=True,
                     message=f"native TP/SL failed ({str(e)[:100]}) — software monitor will close on target/stop")
    jlog("entry", symbol=sym, base=pos["base"], side="buy" if is_long else "short", price=fill, qty=executed,
         spent=pos["quoteSpent"], tp=pos["tpPrice"], sl=pos["slPrice"], source=source,
         mode="SIM" if cfg["dryRun"] else "LIVE")
    await send_webhook("buy" if is_long else "sell", sym, fill)


async def _close_position(http, pkey, price, reason):
    pos = BOT["positions"].get(pkey)
    if not pos:
        return
    sym = pos.get("symbol", pkey)
    cfg = BOT["config"]
    fill = price
    if not cfg["dryRun"] and not pos.get("dryRun"):
        if cfg.get("exchange") == "hyperliquid":
            hl_coin = hlconv.convert_binance_to_hyperliquid(pos["base"]) or pos["base"]
            try:
                await _ensure_hl_ready()
                # 1) cancel triggers FIRST — resting reduce-only SL/TP can block the market close
                await _hl_cancel_coin(hl_coin)
                # 2) send the real market close to the exchange
                r = await _hl_market_close(hl_coin)
                fill = r["fillPrice"] or price
                # 3) VERIFY the exchange is actually flat; retry once, then re-cancel stragglers
                sz = await _hl_position_size(hl_coin)
                if sz is not None and abs(sz) > 1e-12:
                    r = await _hl_market_close(hl_coin)
                    fill = r["fillPrice"] or fill
                    sz = await _hl_position_size(hl_coin)
                await _hl_cancel_coin(hl_coin)
                if sz is not None and abs(sz) > 1e-12:
                    # STILL open -> keep tracking + flag for the reconciler; do NOT emit a false exit
                    BOT["closeIntents"][hl_coin.upper()] = time.time()
                    jlog("error", symbol=sym, base=pos["base"], action="CLOSE", live=True, venue="hyperliquid",
                         message=f"CLOSE FAILED to flatten {hl_coin} — {abs(sz)} still open on exchange; kept in tracking, reconciler will retry ({reason})")
                    return
                BOT["closeIntents"].pop(hl_coin.upper(), None)
            except Exception as e:  # noqa: BLE001
                BOT["closeIntents"][hl_coin.upper()] = time.time()
                jlog("error", symbol=sym, base=pos["base"], action="CLOSE", live=True, venue="hyperliquid",
                     message=f"close error ({str(e)[:150]}) — kept in tracking, reconciler will retry")
                return  # keep position; next tick / reconciler retries (no false exit)
        elif cfg.get("exchange") == "binance_futures":
            try:
                r = await _fapi_market_close(http, sym, pos.get("side", "long") == "long", pos["qty"])
                fill = r["fillPrice"] or price
                jlog("futures", symbol=sym, base=pos["base"], action="CLOSE", live=True, venue="binance_futures",
                     size=pos["qty"], price=fill,
                     message=f"FUTURES CLOSE {pos.get('side','long').upper()} {sym} {pos['qty']} @ {fill:.6g} (reduce-only) · {reason}")
            except Exception as e:  # noqa: BLE001
                jlog("error", symbol=sym, base=pos["base"], action="CLOSE", live=True, venue="binance_futures",
                     message=f"FUTURES close error ({str(e)[:150]}) — kept in tracking, will retry")
                return
        else:
            try:
                r = await _live_market(http, sym, "SELL", base_qty=pos["qty"])
                fill = r["fillPrice"] or price
            except Exception as e:  # noqa: BLE001
                jlog("error", symbol=sym, action="SELL", message=str(e), live=True)
                return
    # confirmed closed (or SIM) -> now remove from tracking and record the exit
    BOT["positions"].pop(pkey, None)
    pnl = (fill - pos["entryPrice"]) * pos["qty"] * (1 if pos.get("side", "long") == "long" else -1)
    BOT["dailyPnl"] += pnl
    if pnl > 0:
        BOT["wins"] += 1
    elif pnl < 0:
        BOT["losses"] += 1
    BOT["lastTradeTs"][sym] = time.time()
    jlog("exit", symbol=sym, base=pos["base"], side="sell" if pos.get("side", "long") == "long" else "cover", price=fill,
         entry=pos["entryPrice"], qty=pos["qty"], pnl=pnl, reason=reason,
         mode="SIM" if pos.get("dryRun") else "LIVE")
    await send_webhook("sell" if pos.get("side", "long") == "long" else "buy", sym, fill)
    if BOT["dailyPnl"] <= -cfg["dailyLossLimit"]:
        BOT["stopped"] = True
        cfg["enabled"] = False
        jlog("halt", message=f"Daily loss limit hit ({BOT['dailyPnl']:.2f} USDT). Bot stopped.")
        await save_bot_config()


async def _reconcile_flat(ex_map, now, fast=False):
    """Book exits for LIVE positions the bot still tracks but that are already flat on the
    exchange (a native SL/TP fired, or manual close). A short grace period after entry avoids
    a false 'flat' from exchange propagation lag. Returns the number reconciled."""
    n = 0
    for sym, pos in list(BOT["positions"].items()):
        if pos.get("dryRun"):
            continue
        # grace: a freshly-opened position may not appear in user_state for a moment
        if now - pos.get("openedTs", 0) < 3.0:
            continue
        hc = (hlconv.convert_binance_to_hyperliquid(pos["base"]) or pos["base"]).upper()
        if hc in ex_map:
            continue
        fill = pos.get("nativeSlPrice") or pos.get("slPrice") or pos["entryPrice"]
        v = STATE["latest"].get(sym)
        if v:
            fill = v["price"]
        pnl = (fill - pos["entryPrice"]) * pos["qty"] * (1 if pos.get("side", "long") == "long" else -1)
        BOT["positions"].pop(sym, None)
        BOT["dailyPnl"] += pnl
        if pnl > 0:
            BOT["wins"] += 1
        elif pnl < 0:
            BOT["losses"] += 1
        BOT["lastTradeTs"][sym] = now
        BOT["closeIntents"].pop(hc, None)
        await _hl_cancel_coin(hc)  # clear any orphan triggers left behind
        jlog("exit", symbol=sym, base=pos["base"], live=True, pnl=pnl,
             side="sell" if pos.get("side", "long") == "long" else "cover", price=fill,
             entry=pos["entryPrice"], qty=pos["qty"], reason="exchange-close", mode="LIVE",
             message=f"{hc} closed on exchange (native SL/TP fired) — reconciled exit @ {fill:.6g} (pnl {pnl:+.4f})")
        n += 1
    return n


_HLWS = {"info": None, "subscribed": False, "addr": None}
APP_STATE = {}  # holds the running event loop for thread-safe wakeups from the ws thread


def _hl_ws_callback(_msg):
    """Runs on the SDK's websocket thread. Just wake the async monitor so it queries the
    authoritative position state on the loop (avoids mutating BOT state off-thread)."""
    try:
        loop = APP_STATE.get("loop")
        ev = BOT.get("fillEvent")
        if loop and ev:
            loop.call_soon_threadsafe(ev.set)
    except Exception:  # noqa: BLE001
        pass


async def _ensure_hl_ws():
    """Subscribe to the userFills websocket once (per address) so exchange fills are PUSHED
    to us instantly. The 500ms poller remains a fallback if the socket drops."""
    addr = _hl_addr()
    if not addr:
        return
    if _HLWS["subscribed"] and _HLWS["addr"] == addr:
        return

    def _sub():
        from hyperliquid.info import Info
        from hyperliquid.utils import constants
        net = "testnet" if BOT["config"].get("hlTestnet") else "mainnet"
        base = constants.TESTNET_API_URL if net == "testnet" else constants.MAINNET_API_URL
        info = Info(base, skip_ws=False)
        info.subscribe({"type": "userFills", "user": addr}, _hl_ws_callback)
        return info
    try:
        _HLWS["info"] = await asyncio.to_thread(_sub)
        _HLWS["subscribed"] = True
        _HLWS["addr"] = addr
        jlog("info", live=True, message="Hyperliquid userFills websocket connected — instant close detection ON")
    except Exception as e:  # noqa: BLE001
        logger.error("hl ws subscribe failed: %s", e)


async def fast_position_monitor():
    """Reconcile exchange-side closes with near-zero latency: a userFills websocket push wakes
    this loop instantly; otherwise it polls every hlFastMonitorMs (default 500ms) as a fallback.
    Active only while a LIVE Hyperliquid position is open."""
    while True:
        cfg = BOT["config"]
        try:
            live_hl = not cfg["dryRun"] and cfg.get("exchange") == "hyperliquid" and cfg.get("hlReconcile", True)
            has_live = any(not p.get("dryRun") for p in BOT["positions"].values())
            if live_hl:
                await _ensure_hl_ready()
                await _ensure_hl_ws()  # subscribe once so fills are pushed
            if live_hl and has_live:
                ex_map = await _hl_positions_map()
                if ex_map is not None:
                    BOT["exPositions"] = ex_map
                    await _reconcile_flat(ex_map, time.time(), fast=True)
                # wait for a PUSHED fill (instant) or fall back to the poll interval
                ev = BOT.get("fillEvent")
                timeout = max(0.2, cfg.get("hlFastMonitorMs", 500) / 1000.0)
                if ev is not None:
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        pass
                    ev.clear()
                else:
                    await asyncio.sleep(timeout)
            else:
                await asyncio.sleep(2.0)
        except Exception as e:  # noqa: BLE001
            logger.error("fast monitor error: %s", e)
            await asyncio.sleep(2.0)


async def reconcile_hl(now):
    """Compare bot's tracked positions against the Hyperliquid account (source of truth) and
    fix any DESYNC: (a) bot thinks open but exchange is flat -> record the real exit; (b) a
    close we attempted never flattened -> force-close again; (c) untracked exchange position
    -> adopt it so the bot can manage/close it; (d) orphan triggers on flat coins -> cancel."""
    cfg = BOT["config"]
    if cfg["dryRun"] or cfg.get("exchange") != "hyperliquid" or not cfg.get("hlReconcile", True):
        return
    try:
        await _ensure_hl_ready()
    except Exception:  # noqa: BLE001
        return
    ex_map = await _hl_positions_map()
    if ex_map is None:
        return  # couldn't read exchange; skip this cycle
    BOT["exPositions"] = ex_map  # cache real exchange positions for _bot_status PnL

    # (a/b) tracked but flat on exchange -> it closed externally (native SL/TP fired or manual)
    await _reconcile_flat(ex_map, now)

    # (c) open on exchange but NOT tracked -> adopt so the bot manages/closes it
    tracked = {}
    for sym, pos in list(BOT["positions"].items()):
        if pos.get("dryRun"):
            continue
        hc = (hlconv.convert_binance_to_hyperliquid(pos["base"]) or pos["base"]).upper()
        tracked[hc] = (sym, pos)
    for hc, info in ex_map.items():
        if hc in tracked:
            continue
        szi = info["szi"]
        is_long = szi > 0
        entry = info["entryPx"] or 0.0
        sym = hc + QUOTE  # best-effort Binance symbol for mark lookups
        isl = cfg.get("trailInitialSlPct", 0.30)
        sl = entry * (1 - isl / 100) if is_long else entry * (1 + isl / 100)
        BOT["positions"][sym] = {
            "symbol": sym, "base": hc, "side": "long" if is_long else "short",
            "entryPrice": entry, "qty": abs(szi), "quoteSpent": entry * abs(szi),
            "tpPrice": None, "slPrice": sl if entry else None,
            "openedTs": now, "orderId": None, "dryRun": False, "source": "adopted",
        }
        BOT["closeIntents"].pop(hc, None)
        jlog("desync", symbol=sym, base=hc, live=True,
             message=f"DESYNC DETECTED — untracked {('LONG' if is_long else 'SHORT')} {hc} ({abs(szi)}@{entry:.6g}) on exchange; adopted into tracking (Smart Trailing will manage)")


HYBRID_STATE = {"watch": [], "watch_ts": 0.0, "rows": []}


def _hybrid_watchlist(latest, now):
    """Refresh (~every 30s) the coin set fed into the hybrid engine: top-40 by 24h volume
    plus the NORMAL_AVG coins, as (base, symbol) pairs (USDT quote only)."""
    if now - HYBRID_STATE["watch_ts"] < 30 and HYBRID_STATE["watch"]:
        return HYBRID_STATE["watch"]
    usdt = [(v["base"], sym, v.get("quoteVol", 0)) for sym, v in latest.items() if v.get("quote") == "USDT"]
    usdt.sort(key=lambda x: x[2], reverse=True)
    watch = {b: (b, s) for b, s, _ in usdt[:40]}
    for b, s, _ in usdt:
        if b in hybrid.NORMAL_AVG:
            watch[b] = (b, s)
    HYBRID_STATE["watch"] = list(watch.values())
    HYBRID_STATE["watch_ts"] = now
    return HYBRID_STATE["watch"]


_OB_CACHE = {}


async def _orderbook_delta(http, sym):
    """Fetch top-10 bids/asks; return (buy_wall_usd, sell_wall_usd). Cached ~2s per symbol."""
    now = time.time()
    c = _OB_CACHE.get(sym)
    if c and now - c[0] < 2:
        return c[1], c[2]
    try:
        r = await http.get(f"{BINANCE_FAPI_DATA_BASE}/fapi/v1/depth", params={"symbol": sym, "limit": 10}, timeout=5)
        d = r.json()
        bw = sum(float(p) * float(q) for p, q in d.get("bids", [])[:10])
        sw = sum(float(p) * float(q) for p, q in d.get("asks", [])[:10])
    except Exception:  # noqa: BLE001
        return 0.0, 0.0
    _OB_CACHE[sym] = (now, bw, sw)
    return bw, sw


async def _orderbook_walls(http, sym, mark):
    """Top-20 depth → (bid_wall_price below mark, ask_wall_price above mark, bid_usd, ask_usd).
    Walls are the single price level carrying the most USD on each side."""
    try:
        r = await http.get(f"{BINANCE_FAPI_DATA_BASE}/fapi/v1/depth", params={"symbol": sym, "limit": 20}, timeout=5)
        d = r.json()
        bids = [(float(p), float(q)) for p, q in d.get("bids", [])]
        asks = [(float(p), float(q)) for p, q in d.get("asks", [])]
    except Exception:  # noqa: BLE001
        return None, None, 0.0, 0.0
    bid_usd = sum(p * q for p, q in bids)
    ask_usd = sum(p * q for p, q in asks)
    bw = max((b for b in bids if b[0] < mark), key=lambda x: x[0] * x[1], default=None)
    aw = max((a for a in asks if a[0] > mark), key=lambda x: x[0] * x[1], default=None)
    return (bw[0] if bw else None), (aw[0] if aw else None), bid_usd, ask_usd


async def _arm_ob_straddles(http, now):
    """ORDER-BOOK SMART STRADDLE: continuously arm straddles on the busiest tracked symbols using
    live order-book walls (floored by straddleEntryPct), biased toward the heavier side. Binance/SIM."""
    cfg = BOT["config"]
    if not cfg.get("obStraddleEnabled") or not cfg["enabled"] or BOT["stopped"]:
        return
    if cfg.get("exchange") not in ("binance", "binance_futures"):
        return
    if now - BOT.get("obArmTs", 0.0) < 3.0:  # throttle the whole routine to ~3s
        return
    BOT["obArmTs"] = now
    latest = STATE["latest"]
    _minv = cfg.get("minVolumeUsd", 0) or 0
    _maxv = cfg.get("maxVolumeUsd", 0) or 0
    room = max(0, int(cfg.get("maxOpenPositions", 5) or 5) - len(BOT["positions"]))
    if room <= 0:
        return
    cap = min(max(1, min(50, int(cfg.get("obStraddleMaxSymbols", 12) or 12))), room)
    elig = []
    for sym, v in latest.items():
        if v["quoteVol"] < _minv or (_maxv > 0 and v["quoteVol"] > _maxv):
            continue
        if sym in BOT["positions"] or f"{sym}#L" in BOT["positions"] or f"{sym}#S" in BOT["positions"]:
            continue
        if sym in BOT["straddles"] or sym in BOT["pendingFutures"]:
            continue
        elig.append((v["quoteVol"], sym, v))
    elig.sort(key=lambda x: x[0], reverse=True)
    entry_pct = max(0.0, cfg.get("straddleEntryPct", 0.1) or 0.0)
    armed = 0
    for _, sym, v in elig[:cap]:
        mark = v["price"]
        if mark <= 0:
            continue
        bw, aw, bid_usd, ask_usd = await _orderbook_walls(http, sym, mark)
        long_floor = mark * (1 + entry_pct / 100)
        short_floor = mark * (1 - entry_pct / 100)
        long_entry = max(aw, long_floor) if aw else long_floor
        short_entry = min(bw, short_floor) if bw else short_floor
        # imbalance bias: pull the pressured side's trigger toward the mark so it fills sooner
        tot = bid_usd + ask_usd
        if tot > 0:
            bias = (bid_usd / tot - 0.5) * 2  # -1 (asks dominate) .. +1 (bids dominate)
            if bias > 0:
                long_entry = mark + (long_entry - mark) * (1 - min(0.8, bias))
            elif bias < 0:
                short_entry = mark - (mark - short_entry) * (1 - min(0.8, -bias))
        BOT["straddles"][sym] = {
            "symbol": sym, "base": v.get("base") or hlconv.strip_quote(sym), "mark": mark,
            "longEntry": long_entry, "shortEntry": short_entry, "createdTs": now, "source": "ob",
        }
        armed += 1
    if armed:
        logger.info("OB straddle armed %d symbol(s)", armed)


async def _process_hybrid(http, now):
    cfg = BOT["config"]
    latest = STATE["latest"]
    watch = _hybrid_watchlist(latest, now)
    trades_1s, _ = compute_trades(1)
    params = {k: cfg.get(k) for k in ("min_power_1m", "max_power_1m", "burst_power")}
    rows = []
    for base, sym in watch:
        v = latest.get(sym)
        if not v:
            continue
        cell = trades_1s.get(sym)
        tc = cell["trades"] if cell else 0
        if tc > 0 and v.get("count24h"):
            tick_usd = tc * (v["quoteVol"] / v["count24h"])
            hybrid.update(base, tick_usd, cell["side"], now, count=tc)
        sig = hybrid.get_signal(base, v["quoteVol"], params, now)
        sig["symbol"] = sym
        sig["price"] = v["price"]
        rows.append(sig)
        # execution: hybrid signals -> Isolated 3x, gated by PWR + flow + real orderbook wall
        if cfg.get("hybrid_toggle") and cfg.get("enabled") and not BOT["stopped"] and sig["signal"]:
            if sym in BOT["positions"] or (now - BOT["lastTradeTs"].get(sym, 0)) < cfg["cooldownSec"]:
                continue
            if len(BOT["positions"]) >= cfg["maxOpenPositions"]:
                continue
            long = sig["signal"] == "LONG"
            px = v["price"]
            pwr = sig["power_1m"]
            flow = sig["buy"] if long else (100 - sig["buy"])
            # orderbook delta = wall in our direction / opposite wall
            bw, sw = await _orderbook_delta(http, sym)
            delta = (bw / sw if sw else 0.0) if long else (sw / bw if bw else 0.0)
            min_delta = cfg.get("minDeltaLong", 1.5) if long else cfg.get("minDeltaShort", 1.5)
            ok_pwr = pwr >= cfg.get("minPwr1m", 0.65)
            ok_flow = flow >= 75
            ok_delta = (not cfg.get("obDeltaFilter", True)) or (delta >= min_delta)
            trade = ok_pwr and ok_flow and ok_delta
            jlog("hybrid", symbol=sym, base=base, side=sig["signal"], power=pwr, buy=sig["buy"], delta=round(delta, 2),
                 decision="TRADE" if trade else "SKIP",
                 message=f"HYBRID {sig['signal']} {base} pwr1m {pwr} buy {sig['buy']}% delta {delta:.2f} -> {'TRADE' if trade else 'SKIP'}")
            if not trade:
                jlog("skip", symbol=sym, base=base,
                     message=f"SKIP {base} pwr1m {pwr} buy {sig['buy']}% delta {delta:.2f} - WEAK WALL")
                continue
            # trailing entry: tight initial SL (-trailInitialSlPct), no fixed TP (trailing manages upside)
            isl = cfg.get("trailInitialSlPct", 0.30)
            sl = px * (1 - isl / 100) if long else px * (1 + isl / 100)
            await _open_position(http, sym, px, now, side="long" if long else "short",
                                 tp_price=None, sl_price=sl, source="hybrid", leverage=3, is_cross=False)
    rows.sort(key=lambda r: (r["signal"] is None, -r["power_1m"]))
    HYBRID_STATE["rows"] = rows[:40]


async def _update_trailing(http, sym, pos, price):
    """Smart trailing exit: tight initial stop, secure to BE+ at trailSecure, then trail the
    SL up in trailStep increments (locking >= trailLock% of profit), and exit on a
    trailCallback% drop from peak. Works for long & short."""
    cfg = BOT["config"]
    e = pos["entryPrice"]
    if e <= 0:
        return
    long = pos.get("side", "long") == "long"
    profit_pct = ((price - e) / e * 100.0) if long else ((e - price) / e * 100.0)
    peak = pos.get("peakPct", 0.0)
    if profit_pct > peak:
        peak = profit_pct
        pos["peakPct"] = peak
    secure = cfg.get("trailSecure", 0.40)
    be = cfg.get("trailBE", 0.05)
    step = cfg.get("trailStep", 0.5)
    cb = cfg.get("trailCallback", 0.30)
    base_sl_off = pos.get("slOffPct")  # locked SL offset in % from entry (None until secured)

    new_off = hybrid.trail_stop_offset(peak, secure, be, step)
    stepped = False
    if new_off is not None and (base_sl_off is None or new_off > base_sl_off + 1e-9):
        first = base_sl_off is None
        pos["slOffPct"] = new_off
        base_sl_off = new_off
        stepped = True
        if first:
            jlog("trail", symbol=sym, base=pos["base"],
                 message=f"{pos['base']} +{peak:.2f}% -> SECURED BE+{be:.2f}%")
        else:
            jlog("trail", symbol=sym, base=pos["base"],
                 message=f"{pos['base']} +{peak:.2f}% -> TRAIL SL to +{new_off:.2f}%")

    # effective stop price
    if base_sl_off is not None:
        step_sl = e * (1 + base_sl_off / 100.0) if long else e * (1 - base_sl_off / 100.0)
        peak_price = e * (1 + peak / 100.0) if long else e * (1 - peak / 100.0)
        cb_sl = peak_price * (1 - cb / 100.0) if long else peak_price * (1 + cb / 100.0)
        stop = max(step_sl, cb_sl) if long else min(step_sl, cb_sl)
        pos["slPrice"] = stop
        is_bin_live = pos.get("source") == "bin_straddle" and not pos.get("dryRun")
        hit = price <= stop if long else price >= stop
        if hit and not is_bin_live:
            await _close_position(http, sym, price, f"trail-exit +{peak:.2f}%")
            return
        # keep the EXCHANGE native SL in lockstep with the software trailing stop. For a LIVE Binance
        # native straddle the SL is a native Binance order (cancel-replace); for HL via _hl_sync_stop.
        last_native = pos.get("nativeSlPrice")
        should_sync = stepped
        if not should_sync and last_native is not None:
            favorable = (stop > last_native) if long else (stop < last_native)
            moved_pct = abs(stop - last_native) / e * 100.0
            if favorable and moved_pct >= cfg.get("hlStopSyncPct", 0.05):
                should_sync = True
        if should_sync:
            if is_bin_live:
                await _bin_trail_sync_stop(http, pos, sym, stop)
            else:
                await _hl_sync_stop(pos, sym, stop)
    else:
        # not yet secured -> initial tight stop. For a LIVE native straddle the pre-placed native SL
        # already rests on Binance and closes it; we never software-close those (exchange-native).
        stop = pos["slPrice"]
        is_bin_live = pos.get("source") == "bin_straddle" and not pos.get("dryRun")
        hit = price <= stop if long else price >= stop
        if hit and not is_bin_live:
            await _close_position(http, sym, price, "stop-loss")


async def process_bot(http: httpx.AsyncClient, now: float):
    cfg = BOT["config"]
    latest = STATE["latest"]

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if BOT["dailyDate"] != today:
        BOT["dailyDate"] = today
        BOT["dailyPnl"] = 0.0
        BOT["wins"] = 0
        BOT["losses"] = 0
        BOT["stopped"] = False
        jlog("daily_reset", date=today)

    # Periodic exchange reconciliation — detect/fix desync between bot state and Hyperliquid.
    rsec = max(5, int(cfg.get("hlReconcileSec", 10) or 10))
    if cfg.get("hlReconcile", True) and not cfg["dryRun"] and cfg.get("exchange") == "hyperliquid" \
            and now - BOT.get("reconcileTs", 0.0) >= rsec:
        BOT["reconcileTs"] = now
        try:
            await reconcile_hl(now)
        except Exception as re:  # noqa: BLE001
            logger.error("reconcile error: %s", re)

    # HARD per-trade max-loss cap — overrides autoExit and every other rule.
    # Runs every poll regardless of autoExit so a position can never bleed past it.
    hard_cap = cfg.get("maxLossPerTradeUsdt", 0) or 0
    if hard_cap > 0:
        for pkey in list(BOT["positions"].keys()):
            pos = BOT["positions"][pkey]
            v = latest.get(pos.get("symbol", pkey))
            if not v:
                continue
            sgn = 1 if pos.get("side", "long") == "long" else -1
            upnl = (v["price"] - pos["entryPrice"]) * pos["qty"] * sgn
            if upnl <= -hard_cap:
                await _close_position(http, pkey, v["price"], "max-loss-cap")

    # PENDING FUTURES (slippage-triggered MARKET entry): when the mark reaches the slippage level
    # fire a plain MARKET order (instant fill); auto-cancel the entry after FUT_PENDING_EXPIRY (5 min).
    if BOT["pendingFutures"]:
        _pend_ttl = cfg.get("futPendingTimeoutSec", FUT_PENDING_EXPIRY) or FUT_PENDING_EXPIRY
        for pkey in list(BOT["pendingFutures"].keys()):
            pend = BOT["pendingFutures"][pkey]
            if now - pend["createdTs"] > _pend_ttl:
                BOT["pendingFutures"].pop(pkey, None)
                jlog("futures_cancel", symbol=pend["symbol"], base=pend["base"],
                     message=f"{pend['symbol']} entry not triggered in {int(_pend_ttl)}s — cancelled")
                continue
            v = latest.get(pend["symbol"])
            if not v:
                continue
            price = v["price"]
            hit = (pend["side"] == "long" and price <= pend["limitPrice"]) or \
                  (pend["side"] == "short" and price >= pend["limitPrice"])
            if not hit:
                continue
            BOT["pendingFutures"].pop(pkey, None)
            fill_price = price
            if not pend["dryRun"]:
                # trigger reached -> fire a MARKET order for instant fill
                try:
                    r = await _fapi_market_open(http, pend["symbol"], pend["side"] == "long",
                                                pend["qty"], pend["lev"])
                    fill_price = r["fillPrice"] or price
                except Exception as e:  # noqa: BLE001
                    jlog("error", symbol=pend["symbol"], base=pend["base"], live=True,
                         venue="binance_futures", message=f"FUTURES trigger market open failed: {str(e)[:160]}")
                    continue
            _fill_pending_futures(pend, fill_price, now)

    # ORDER-BOOK SMART STRADDLE: continuously (re-)arm straddles from the live book (throttled).
    try:
        await _arm_ob_straddles(http, now)
    except Exception as obe:  # noqa: BLE001
        logger.error("ob-straddle arm error: %s", obe)

    # STRADDLE fills. Default (OCO): whichever stop hits first fills, the other is cancelled.
    # DUAL-SIDE (straddleDualSide, Binance/SIM only): both stops stay live — each leg opens
    # independently when its level is touched and both run under Smart Trailing TP.
    if BOT["straddles"]:
        dual = cfg.get("straddleDualSide") and cfg.get("exchange") in ("binance", "binance_futures")
        for sym in list(BOT["straddles"].keys()):
            s = BOT["straddles"][sym]
            v = latest.get(sym)
            if not v:
                continue
            price = v["price"]
            if now - s["createdTs"] > STRADDLE_EXPIRY:
                BOT["straddles"].pop(sym, None)
                jlog("straddle_cancel", symbol=sym, base=s["base"], reason="expired")
                continue
            # Filled legs use the SMART TRAILING TP system (same as Hybrid): no fixed TP,
            # just a tight initial stop; _update_trailing() then secures BE+ and trails the SL.
            isl = cfg.get("trailInitialSlPct", 0.30)
            if dual:
                # both legs can fill; keep the straddle armed until BOTH have filled
                if price >= s["longEntry"] and not s.get("longFilled"):
                    s["longFilled"] = True
                    sl = s["longEntry"] * (1 - isl / 100)
                    jlog("straddle_fill", symbol=sym, base=s["base"], side="long", entry=s["longEntry"],
                         message="LONG leg filled (dual-side) — SHORT leg still armed")
                    await _open_position(http, sym, s["longEntry"], now, side="long", tp_price=None,
                                         sl_price=sl, source="straddle", pos_key=f"{sym}#L")
                if price <= s["shortEntry"] and not s.get("shortFilled"):
                    s["shortFilled"] = True
                    sl = s["shortEntry"] * (1 + isl / 100)
                    jlog("straddle_fill", symbol=sym, base=s["base"], side="short", entry=s["shortEntry"],
                         message="SHORT leg filled (dual-side) — LONG leg still armed")
                    await _open_position(http, sym, s["shortEntry"], now, side="short", tp_price=None,
                                         sl_price=sl, source="straddle", pos_key=f"{sym}#S")
                if s.get("longFilled") and s.get("shortFilled"):
                    BOT["straddles"].pop(sym, None)
            elif price >= s["longEntry"]:
                BOT["straddles"].pop(sym, None)
                sl = s["longEntry"] * (1 - isl / 100)
                jlog("straddle_fill", symbol=sym, base=s["base"], side="long", entry=s["longEntry"],
                     message="LONG leg filled — SHORT leg cancelled")
                await _open_position(http, sym, s["longEntry"], now, side="long", tp_price=None, sl_price=sl, source="straddle")
            elif price <= s["shortEntry"]:
                BOT["straddles"].pop(sym, None)
                sl = s["shortEntry"] * (1 + isl / 100)
                jlog("straddle_fill", symbol=sym, base=s["base"], side="short", entry=s["shortEntry"],
                     message="SHORT leg filled — LONG leg cancelled")
                await _open_position(http, sym, s["shortEntry"], now, side="short", tp_price=None, sl_price=sl, source="straddle")

    # BINANCE NATIVE STRADDLE: poll real stop-entry orders (LIVE) / watch mark (SIM); OCO on fill.
    try:
        await _process_checkpoints(http, now)
    except Exception as cpe:  # noqa: BLE001
        logger.error("checkpoint error: %s", cpe)
    try:
        await _process_bin_straddles(http, now)
    except Exception as bse:  # noqa: BLE001
        logger.error("bin-straddle error: %s", bse)

    # 1) manage exits. If trailEnabled, use SMART TRAILING (dynamic SL that locks profit);
    #    else fixed TP/SL. Straddle/hybrid always managed regardless of the autoExit toggle.
    _auto = cfg.get("autoExit", True)
    _trail = cfg.get("trailEnabled", True)
    for pkey in list(BOT["positions"].keys()):
        pos = BOT["positions"][pkey]
        if not (_auto or pos.get("source") in ("straddle", "hybrid", "bin_straddle")):
            continue
        v = latest.get(pos.get("symbol", pkey))
        if not v:
            continue
        price = v["price"]
        if (_trail or pos.get("trailManaged")) and pos.get("tpPrice") is None:
            await _update_trailing(http, pkey, pos, price)
            continue
        if pos.get("side", "long") == "long":
            if pos.get("tpPrice") and price >= pos["tpPrice"]:
                await _close_position(http, pkey, price, "take-profit")
            elif price <= pos["slPrice"]:
                await _close_position(http, pkey, price, "stop-loss")
        else:
            if pos.get("tpPrice") and price <= pos["tpPrice"]:
                await _close_position(http, pkey, price, "take-profit")
            elif price >= pos["slPrice"]:
                await _close_position(http, pkey, price, "stop-loss")

    # Entries are driven ONLY by alert-history events pushed from the dashboard
    # (see handle_signal + POST /api/bot/signal). If no alerts are enabled/feeding,
    # the bot stays inactive. process_bot only handles daily reset + protective exits.

    # HYBRID POWER SYSTEM: feed per-second power metrics + fire its own LONG/SHORT entries.
    try:
        await _process_hybrid(http, now)
    except Exception as he:  # noqa: BLE001
        logger.error("hybrid error: %s", he)


async def _register_bin_straddle_fill(http, s, side, fill, qty, now, live):
    """A Binance native straddle leg filled — register the position. TP/SL are ALREADY live on
    Binance (pre-placed with the entry), so we place nothing here; we just attach the pre-placed
    oids + levels to the position. SIM derives the levels from the fill (same value as the entry)."""
    cfg = BOT["config"]
    sym = s["symbol"]
    base = s["base"]
    is_long = side == "long"
    tp = cfg["binStradTpPct"] / 100
    sl = cfg["binStradSlPct"] / 100
    if is_long:
        tp_price = s.get("longTp") or (fill * (1 + tp))
        sl_price = s.get("longSl") or (fill * (1 - sl))
        tp_oid = s.get("longTpOid")
        sl_oid = s.get("longSlOid")
    else:
        tp_price = s.get("shortTp") or (fill * (1 - tp))
        sl_price = s.get("shortSl") or (fill * (1 + sl))
        tp_oid = s.get("shortTpOid")
        sl_oid = s.get("shortSlOid")
    trail_on = bool(cfg.get("binStradTrailEnabled"))
    pos = {
        "symbol": sym, "base": base, "side": side, "entryPrice": fill,
        "qty": qty, "quoteSpent": fill * qty, "tpPrice": (None if trail_on else tp_price),
        "slPrice": sl_price, "openedTs": now, "orderId": None, "dryRun": not live,
        "source": "bin_straddle", "binTpOid": tp_oid, "binSlOid": sl_oid,
    }
    if trail_on:
        # manage as SMART TRAILING TP/SL: no fixed TP (profit runs), native SL trails up
        pos["trailManaged"] = True
        pos["peakPct"] = 0.0
        pos["slOffPct"] = None
        pos["nativeSlPrice"] = sl_price  # pre-placed SL is the initial trailing stop
        if live and tp_oid:  # cancel the pre-placed fixed TP so the trail can capture the move
            try:
                await _fapi_algo_cancel(http, sym, tp_oid)
            except Exception:  # noqa: BLE001
                pass
    pos["posKey"] = sym
    BOT["positions"][sym] = pos
    BOT["lastTradeTs"][sym] = now
    _mode = f"TRAIL · init SL {sl_price:.6g}" if trail_on else f"TP {tp_price:.6g} / SL {sl_price:.6g}"
    jlog("straddle_fill", symbol=sym, base=base, side=side, entry=fill,
         message=f"Binance {('LONG' if is_long else 'SHORT')} leg filled @ {fill:.6g} — opposite entry + TP/SL cancelled (OCO) · {('pre-placed smart trailing · ' if trail_on else 'pre-placed ')}{_mode} ({'LIVE' if live else 'SIM'})")
    jlog("entry", symbol=sym, base=base, side="buy" if is_long else "short", price=fill,
         qty=qty, spent=pos["quoteSpent"], tp=(None if trail_on else tp_price), sl=sl_price,
         source="bin_straddle", mode="LIVE" if live else "SIM")
    await send_webhook("buy" if is_long else "sell", sym, fill)


_ALGO_FIRED = ("TRIGGERED", "FINISHED", "FILLED", "PARTIALLY_FILLED")


async def _process_bin_straddles(http, now):
    """SIM path only: watch the mark price and fill the straddle legs in simulation. LIVE straddles
    are driven exclusively by bin_fast_monitor (500ms Binance polling) to avoid double-handling."""
    if not BOT["binStraddles"]:
        return
    latest = STATE["latest"]
    for sym in list(BOT["binStraddles"].keys()):
        s = BOT["binStraddles"][sym]
        if s.get("live"):
            continue  # owned by bin_fast_monitor
        if now - s["createdTs"] > STRADDLE_EXPIRY:
            BOT["binStraddles"].pop(sym, None)
            jlog("straddle_cancel", symbol=sym, base=s["base"], reason="expired")
            continue
        v = latest.get(sym)
        if not v:
            continue
        price = v["price"]
        lev = max(1, int(s.get("lev") or 1))
        armed = s.get("armedSides") or ("long", "short")
        if "long" in armed and price >= s["longStop"]:
            BOT["binStraddles"].pop(sym, None)
            sim_qty = (BOT["config"]["maxPositionUsdt"] / s["longStop"]) * lev
            await _register_bin_straddle_fill(http, s, "long", s["longStop"], sim_qty, now, live=False)
        elif "short" in armed and price <= s["shortStop"]:
            BOT["binStraddles"].pop(sym, None)
            sim_qty = (BOT["config"]["maxPositionUsdt"] / s["shortStop"]) * lev
            await _register_bin_straddle_fill(http, s, "short", s["shortStop"], sim_qty, now, live=False)


_ALGO_CANCELLED = ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED")


async def _reconcile_bin_arms(http, now):
    """LIVE armed straddles: poll both CONDITIONAL algo stop-entry legs on Binance. On a confirmed
    trigger, cancel the opposite leg (OCO) and register the position with the real fill price/size.
    If both legs end up cancelled/expired with no position, drop the straddle."""
    for sym in list(BOT["binStraddles"].keys()):
        s = BOT["binStraddles"].get(sym)
        if not s or not s.get("live"):
            continue
        if now - s["createdTs"] > STRADDLE_EXPIRY:
            for oid in (s.get("longOid"), s.get("shortOid"), s.get("longTpOid"),
                        s.get("longSlOid"), s.get("shortTpOid"), s.get("shortSlOid")):
                if oid:
                    try:
                        await _fapi_algo_cancel(http, sym, oid)
                    except Exception:  # noqa: BLE001
                        pass
            BOT["binStraddles"].pop(sym, None)
            jlog("straddle_cancel", symbol=sym, base=s["base"], reason="expired")
            continue
        won = None
        fill_px = None
        fill_qty = s.get("qty", 0)
        loser_oids = []
        cancelled = 0
        try:
            for leg, oid, losers, lvl in (
                ("long", s.get("longOid"),
                 (s.get("shortOid"), s.get("shortTpOid"), s.get("shortSlOid")), s["longStop"]),
                ("short", s.get("shortOid"),
                 (s.get("longOid"), s.get("longTpOid"), s.get("longSlOid")), s["shortStop"]),
            ):
                if won or not oid:
                    continue
                st = await _fapi_algo_status(http, sym, oid)
                status = str(st.get("algoStatus") or st.get("status") or "").upper()
                if status in _ALGO_FIRED:
                    won = leg
                    fill_px = float(st.get("actualPrice") or st.get("avgPrice") or 0) or lvl
                    fill_qty = float(st.get("actualQty") or st.get("executedQty") or 0) or s.get("qty", 0)
                    loser_oids = [o for o in losers if o]
                elif status in _ALGO_CANCELLED:
                    cancelled += 1
        except Exception as e:  # noqa: BLE001
            logger.error("bin arm poll %s: %s", sym, e)
            continue
        if won is None:
            legs_placed = sum(1 for o in (s.get("longOid"), s.get("shortOid")) if o)
            if legs_placed and cancelled >= legs_placed:
                for oid in (s.get("longTpOid"), s.get("longSlOid"), s.get("shortTpOid"), s.get("shortSlOid")):
                    if oid:
                        try:
                            await _fapi_algo_cancel(http, sym, oid)
                        except Exception:  # noqa: BLE001
                            pass
                BOT["binStraddles"].pop(sym, None)
                jlog("straddle_cancel", symbol=sym, base=s["base"], reason="cancelled on Binance")
            else:
                s["state"] = "resting"
            continue
        try:
            poss = await _fapi_positions(http, sym)
            if poss:
                amt = float(poss[0].get("positionAmt") or 0)
                if amt != 0:
                    fill_px = float(poss[0].get("entryPrice") or 0) or fill_px
                    fill_qty = abs(amt) or fill_qty
        except Exception:  # noqa: BLE001
            pass
        # OCO: cancel the OPPOSITE entry AND its pre-placed TP/SL (never leave the losing side's
        # TP/SL on Binance — a stray close-opposite order could otherwise mis-trigger).
        for oid in loser_oids:
            try:
                await _fapi_algo_cancel(http, sym, oid)
            except Exception:  # noqa: BLE001
                pass
        BOT["binStraddles"].pop(sym, None)
        await _register_bin_straddle_fill(http, s, won, fill_px, fill_qty, now, live=True)


async def _reconcile_bin_position(http, sym, pos, now):
    """LIVE open bin-straddle position, READ-ONLY. If still open, snapshot the live state (exchange
    uPnL/size) for the panel (HOLD). If FLAT, the native TP/SL already closed it on Binance — we
    only classify TP HIT / SL HIT, record the result and display it. We never cancel or close."""
    try:
        poss = await _fapi_positions(http, sym)
    except Exception as e:  # noqa: BLE001
        logger.error("bin recon pos %s: %s", sym, e)
        return
    amt = 0.0
    entry = pos["entryPrice"]
    upnl = 0.0
    if poss:
        p0 = poss[0]
        amt = float(p0.get("positionAmt") or 0)
        entry = float(p0.get("entryPrice") or entry) or entry
        upnl = float(p0.get("unRealizedProfit") or p0.get("unrealizedProfit") or 0)
    if amt != 0:
        pos["liveState"] = "hold"
        pos["exUpnl"] = upnl
        pos["exQty"] = abs(amt)
        pos["exEntry"] = entry
        return
    # FLAT on exchange -> the native TP/SL (resting on Binance) closed it. READ-ONLY: we never
    # cancel/close anything ourselves — just classify which level fired, record it, and display it.
    mark = STATE["latest"].get(sym, {}).get("price", entry)
    is_long = pos.get("side") == "long"
    tp = pos.get("tpPrice")
    sl = pos.get("slPrice")
    won = None
    if is_long:
        if tp and mark >= tp * 0.999:
            won = True
        elif sl and mark <= sl * 1.001:
            won = False
    else:
        if tp and mark <= tp * 1.001:
            won = True
        elif sl and mark >= sl * 0.999:
            won = False
    if won is None:
        won = (mark >= entry) if is_long else (mark <= entry)
    exit_px = (tp if won else sl) or mark
    sgn = 1 if is_long else -1
    pnl = (exit_px - entry) * pos.get("qty", 0) * sgn
    BOT["positions"].pop(sym, None)
    BOT["dailyPnl"] += pnl
    if pnl >= 0:
        BOT["wins"] += 1
    else:
        BOT["losses"] += 1
    label = ("TRAIL TP" if pnl >= 0 else "SL HIT") if pos.get("trailManaged") else ("TP HIT" if won else "SL HIT")
    jlog("exit", symbol=sym, base=pos["base"], side=pos["side"], price=exit_px, pnl=pnl,
         reason=f"Binance {label}", source="bin_straddle", mode="LIVE",
         message=f"Binance closed {pos['base']} {pos['side'].upper()} — {label} @ ~{exit_px:.6g} (pnl {pnl:+.4f})")
    await send_webhook("sell" if is_long else "buy", sym, exit_px)


def _bin_rest_interval(cfg, ws_connected):
    """REST reconcile cadence: when the read-only WebSocket is live it drives instant display and
    REST just does a slow safety sweep (2s); when the socket is DOWN, fall back to the fast
    binStradMonitorMs poll (default 500ms) so no fill / TP / SL update is ever missed."""
    if ws_connected:
        return 2.0
    return max(0.2, cfg.get("binStradMonitorMs", 500) / 1000.0)


async def _fapi_listen_key(http, method="POST", key=None):
    """Create (POST) / keepalive (PUT) / close (DELETE) a Binance futures user-data listenKey.
    Uses only the API-key header — these endpoints are not HMAC-signed."""
    headers = {"X-MBX-APIKEY": BINANCE_API_KEY, "User-Agent": BINANCE_FUTURES_UA}
    params = {"listenKey": key} if key else None
    url = f"{_fapi_base()}/fapi/v1/listenKey"
    r = await http.request(method, url, headers=headers, params=params, timeout=15, follow_redirects=True)
    if r.status_code >= 400:
        raise RuntimeError(f"listenKey {r.status_code}: {r.text[:120]}")
    try:
        return (r.json() or {}).get("listenKey", key)
    except Exception:  # noqa: BLE001
        return key


async def _bin_ws_keepalive(http, key):
    """PUT the listenKey every 30 min (Binance expires it after 60 min of no keepalive)."""
    while True:
        await asyncio.sleep(30 * 60)
        try:
            await _fapi_listen_key(http, "PUT", key)
        except Exception:  # noqa: BLE001
            return


async def _bin_ws_resync(http):
    """On (re)connect, re-sync the live state of every tracked Binance straddle position from REST
    positionRisk (read-only) so the panel is accurate even if we missed events while disconnected."""
    for psym in list(BOT["positions"].keys()):
        p = BOT["positions"].get(psym)
        if not p or p.get("dryRun") or p.get("source") != "bin_straddle":
            continue
        try:
            poss = await _fapi_positions(http, psym)
            if poss:
                amt = float(poss[0].get("positionAmt") or 0)
                p["exEntry"] = float(poss[0].get("entryPrice") or 0) or p.get("exEntry")
                p["exUpnl"] = float(poss[0].get("unRealizedProfit") or poss[0].get("unrealizedProfit") or 0)
                p["exQty"] = abs(amt)
                p["liveState"] = "hold" if amt != 0 else p.get("liveState")
        except Exception:  # noqa: BLE001
            pass


def _bin_ws_handle_event(ev):
    """READ-ONLY: translate a Binance user-data event into panel display state for tracked
    bin-straddle positions. Never places, cancels or closes anything."""
    et = ev.get("e")
    BOT["binWs"]["lastEventTs"] = time.time()
    if et == "ACCOUNT_UPDATE":
        for p in ev.get("a", {}).get("P", []):
            sym = p.get("s")
            pos = BOT["positions"].get(sym)
            if pos and not pos.get("dryRun") and pos.get("source") == "bin_straddle":
                amt = float(p.get("pa") or 0)
                pos["exEntry"] = float(p.get("ep") or 0) or pos.get("exEntry")
                pos["exUpnl"] = float(p.get("up") or 0)
                pos["exQty"] = abs(amt)
                if amt != 0:
                    pos["liveState"] = "hold"
    elif et == "ALGO_UPDATE":
        o = ev.get("o", {})
        aid = o.get("aid")
        status = str(o.get("X") or "").upper()
        if status in ("TRIGGERED", "FINISHED") and aid is not None:
            for pos in BOT["positions"].values():
                if pos.get("source") != "bin_straddle":
                    continue
                if pos.get("binTpOid") == aid:
                    pos["liveState"] = "tp_hit"
                elif pos.get("binSlOid") == aid:
                    pos["liveState"] = "sl_hit"
    elif et == "ORDER_TRADE_UPDATE":
        o = ev.get("o", {})
        sym = o.get("s")
        pos = BOT["positions"].get(sym)
        reduce_only = o.get("R") in (True, "true", "True")
        if pos and pos.get("source") == "bin_straddle" and str(o.get("X")) == "FILLED" and reduce_only:
            pos["exRealized"] = float(o.get("rp") or 0)


async def bin_ws_monitor():
    """READ-ONLY Binance user-data WebSocket monitor. Streams ORDER_TRADE_UPDATE / ACCOUNT_UPDATE /
    ALGO_UPDATE to show HOLD / TP HIT / SL HIT + live uPnL in the panel. Auto-reconnects with a
    1s -> 2s -> 5s backoff and, on connect, recreates the listenKey + re-syncs all tracked positions.
    Never sends any trade/cancel/close over the socket. Only runs while a LIVE Binance straddle is
    armed or open; otherwise the 500ms REST fallback (bin_fast_monitor) covers monitoring."""
    try:
        import websockets  # noqa: PLC0415
    except Exception as e:  # noqa: BLE001
        logger.error("bin ws monitor: websockets unavailable (%s)", e)
        return
    idx = 0
    while True:
        cfg = BOT["config"]
        live_bin = (not cfg["dryRun"]) and cfg.get("exchange") == "binance_futures" and cfg.get("binStradReconcile", True) and bool(BINANCE_API_KEY)
        active = any(s.get("live") for s in BOT["binStraddles"].values()) or \
            any((not p.get("dryRun")) and p.get("source") == "bin_straddle" for p in BOT["positions"].values())
        if not (live_bin and active):
            BOT["binWs"]["connected"] = False
            idx = 0
            await asyncio.sleep(1.5)
            continue
        http = app.state.http
        ka = None
        try:
            key = await _fapi_listen_key(http, "POST")
            BOT["binWs"]["listenKey"] = key
            await _bin_ws_resync(http)  # re-subscribe/re-sync tracked orders on (re)connect
            ws_base = BIN_FSTREAM_WS_TESTNET if cfg.get("futuresTestnet") else BIN_FSTREAM_WS
            url = f"{ws_base}/{key}"
            ka = asyncio.create_task(_bin_ws_keepalive(http, key))
            async with websockets.connect(url, ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2 ** 20) as ws:
                BOT["binWs"]["connected"] = True
                idx = 0
                logger.info("bin ws monitor connected")
                async for raw in ws:
                    try:
                        ev = json.loads(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    if ev.get("e") == "listenKeyExpired":
                        break
                    _bin_ws_handle_event(ev)
        except Exception as e:  # noqa: BLE001
            logger.error("bin ws monitor: %s", str(e)[:150])
        finally:
            BOT["binWs"]["connected"] = False
            if ka:
                ka.cancel()
        BOT["binWs"]["reconnects"] = BOT["binWs"].get("reconnects", 0) + 1
        wait = _BIN_WS_BACKOFF[min(idx, len(_BIN_WS_BACKOFF) - 1)]
        idx += 1
        await asyncio.sleep(wait + random.random() * 0.3)


async def auto_tpsl_scan(http):
    """Attach a reduce-only TP/SL (reusing the straddle levels) to EVERY open Binance position that
    doesn't already have one. Leaves protected positions alone; never cancels/overrides. Skips the
    bot's own straddle positions (the straddle engine owns their TP/SL)."""
    cfg = BOT["config"]
    try:
        positions = await _fapi_positions(http)
    except Exception as e:  # noqa: BLE001
        logger.error("auto-tpsl positions: %s", e)
        return
    tp = cfg["binStradTpPct"] / 100
    sl = cfg["binStradSlPct"] / 100
    seen = set()
    for p in positions or []:
        try:
            amt = float(p.get("positionAmt") or 0)
            if amt == 0:
                continue
            sym = p.get("symbol")
            ps = p.get("positionSide", "BOTH")
            is_long = (ps == "LONG") or (ps == "BOTH" and amt > 0)
            side = "long" if is_long else "short"
            key = f"{sym}:{ps}:{side}"
            seen.add(key)
            bp = BOT["positions"].get(sym)
            if bp and bp.get("source") == "bin_straddle":
                continue  # straddle engine manages these
            if key in BOT["autoTrail"]:
                continue  # Smart Trailing TP (All Positions) takes priority and owns this one
            if key in BOT["autoTpSl"]:
                continue
            entry = float(p.get("entryPrice") or 0)
            qty = abs(amt)
            if entry <= 0 or qty <= 0:
                continue
            closing = "SELL" if is_long else "BUY"
            if await _bin_position_protected(http, sym, closing, ps):
                BOT["autoTpSl"][key] = {"external": True, "ts": time.time()}
                continue
            tp_price = entry * (1 + tp) if is_long else entry * (1 - tp)
            sl_price = entry * (1 - sl) if is_long else entry * (1 + sl)
            out = await _fapi_place_native_tpsl(http, sym, is_long, qty, tp_price, sl_price)
            BOT["autoTpSl"][key] = {"placed": True, "ts": time.time(), "entry": entry, "qty": qty,
                                    "tpOid": (out.get("tp") or {}).get("algoId"),
                                    "slOid": (out.get("sl") or {}).get("algoId")}
            base = sym[: -len(QUOTE)] if sym.endswith(QUOTE) else sym
            jlog("auto_tpsl", symbol=sym, base=base, side=side, tp=tp_price, sl=sl_price,
                 message=f"Auto TP/SL attached to {base} {side.upper()} @ entry {entry:.6g} — TP {tp_price:.6g} / SL {sl_price:.6g}")
        except Exception as e:  # noqa: BLE001
            logger.error("auto-tpsl %s: %s", p.get("symbol"), e)
    for key in list(BOT["autoTpSl"].keys()):
        if key not in seen:
            BOT["autoTpSl"].pop(key, None)


async def _bin_cancel_tpsl(http, sym, closing_side, position_side):
    """Cancel every protective conditional (STOP / TAKE_PROFIT) for this symbol+side on Binance.
    Used to TAKE OVER a position (remove any existing TP/SL) and to keep exactly one trailing SL
    resting (cancel-replace). Best-effort; returns how many were cancelled."""
    n = 0
    try:
        for o in (await _fapi_open_algo_orders(http, sym)) or []:
            t = str(o.get("orderType") or o.get("origType") or o.get("type") or "").upper()
            if "STOP" not in t and "TAKE_PROFIT" not in t:
                continue
            if closing_side and o.get("side") and o.get("side") != closing_side:
                continue
            ps = o.get("positionSide", "BOTH")
            if ps != "BOTH" and position_side != "BOTH" and ps != position_side:
                continue
            aid = o.get("algoId") or o.get("clientAlgoId")
            if aid is None:
                continue
            try:
                await _fapi_algo_cancel(http, sym, aid)
                n += 1
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return n


async def _bin_trail_sync_stop(http, rec, sym, stop_price):
    """CANCEL-REPLACE the native reduce-only SL on Binance so the exchange always holds exactly
    ONE stop at the latest trailed price (survives an app restart). Mirrors _hl_sync_stop."""
    is_long = rec["side"] == "long"
    closing = "SELL" if is_long else "BUY"
    old = rec.get("nativeSlPrice")
    cancelled = await _bin_cancel_tpsl(http, sym, closing, rec.get("ps", "BOTH"))
    out = await _fapi_place_native_tpsl(http, sym, is_long, rec["qty"], None, stop_price)
    oid = (out.get("sl") or {}).get("algoId")
    rec["nativeSlPrice"] = stop_price
    rec["slOid"] = oid
    base = sym[: -len(QUOTE)] if sym.endswith(QUOTE) else sym
    _op = f"{old:.6g}" if isinstance(old, (int, float)) else "none"
    jlog("auto_trail", symbol=sym, base=base, sl=stop_price, live=True,
         message=f"{base} trail SL {_op} -> {stop_price:.6g} (native, cancelled {cancelled}, oid={oid})")


async def _auto_trail_close(http, key, rec, sym, price, reason):
    """Market-close an All-Positions trailing position (aggressive LIMIT IOC), sweep its native
    orders, drop tracking."""
    is_long = rec["side"] == "long"
    base = sym[: -len(QUOTE)] if sym.endswith(QUOTE) else sym
    try:
        await _fapi_market_close(http, sym, is_long, rec["qty"])
    except Exception as e:  # noqa: BLE001
        jlog("warn", symbol=sym, base=base, live=True, message=f"trail close failed ({str(e)[:100]})")
    await _bin_cancel_tpsl(http, sym, "SELL" if is_long else "BUY", rec.get("ps", "BOTH"))
    BOT["autoTrail"].pop(key, None)
    jlog("auto_trail", symbol=sym, base=base, live=True,
         message=f"{base} {rec['side'].upper()} CLOSED @ {price:.6g} — {reason}")


async def auto_trail_scan(http):
    """Apply Smart Trailing TP to EVERY open Binance position (except the bot's own tracked ones,
    which the main loop already trails). Takes over each position (cancels existing TP/SL), places
    a tight initial native SL, then secures to BE+ and trails the native SL up locking profit.
    Uses the shared trailing settings. Live Binance Futures only."""
    cfg = BOT["config"]
    try:
        positions = await _fapi_positions(http)
    except Exception as e:  # noqa: BLE001
        logger.error("auto-trail positions: %s", e)
        return
    secure = cfg.get("trailSecure", 0.40)
    be = cfg.get("trailBE", 0.05)
    step = cfg.get("trailStep", 0.5)
    cb = cfg.get("trailCallback", 0.30)
    init = cfg.get("trailInitialSlPct", 0.30) / 100.0
    latest = STATE["latest"]
    seen = set()
    for p in positions or []:
        try:
            amt = float(p.get("positionAmt") or 0)
            if amt == 0:
                continue
            sym = p.get("symbol")
            if sym in BOT["positions"]:
                continue  # bot-owned (straddle/hybrid/directional) — main loop trails these
            ps = p.get("positionSide", "BOTH")
            is_long = (ps == "LONG") or (ps == "BOTH" and amt > 0)
            side = "long" if is_long else "short"
            key = f"{sym}:{ps}:{side}"
            seen.add(key)
            entry = float(p.get("entryPrice") or 0)
            qty = abs(amt)
            if entry <= 0 or qty <= 0:
                continue
            base = sym[: -len(QUOTE)] if sym.endswith(QUOTE) else sym
            v = latest.get(sym)
            price = float(v["price"]) if v else (await _fapi_last_price(http, sym))
            if price <= 0:
                continue
            rec = BOT["autoTrail"].get(key)
            if not rec:
                # ADOPT + TAKE OVER: cancel any existing TP/SL, place tight initial native SL
                closing = "SELL" if is_long else "BUY"
                cancelled = await _bin_cancel_tpsl(http, sym, closing, ps)
                stop0 = entry * (1 - init) if is_long else entry * (1 + init)
                out = await _fapi_place_native_tpsl(http, sym, is_long, qty, None, stop0)
                rec = {"entry": entry, "qty": qty, "side": side, "ps": ps, "base": base,
                       "peakPct": 0.0, "slOffPct": None, "nativeSlPrice": stop0,
                       "slOid": (out.get("sl") or {}).get("algoId"), "ts": time.time()}
                BOT["autoTrail"][key] = rec
                jlog("auto_trail", symbol=sym, base=base, side=side, sl=stop0, live=True,
                     message=f"Smart Trailing adopted {base} {side.upper()} @ {entry:.6g} — init SL {stop0:.6g} (took over {cancelled} order(s))")
                continue
            # TRAIL: update peak, secure to BE+, step the stop up, exit on callback/stop hit
            e = rec["entry"]
            profit_pct = ((price - e) / e * 100.0) if is_long else ((e - price) / e * 100.0)
            if profit_pct > rec["peakPct"]:
                rec["peakPct"] = profit_pct
            peak = rec["peakPct"]
            base_off = rec.get("slOffPct")
            new_off = hybrid.trail_stop_offset(peak, secure, be, step)
            stepped = False
            if new_off is not None and (base_off is None or new_off > base_off + 1e-9):
                first = base_off is None
                rec["slOffPct"] = new_off
                base_off = new_off
                stepped = True
                jlog("auto_trail", symbol=sym, base=base, live=True,
                     message=(f"{base} +{peak:.2f}% -> SECURED BE+{be:.2f}%" if first
                              else f"{base} +{peak:.2f}% -> TRAIL SL to +{new_off:.2f}%"))
            if base_off is not None:
                step_sl = e * (1 + base_off / 100.0) if is_long else e * (1 - base_off / 100.0)
                peak_price = e * (1 + peak / 100.0) if is_long else e * (1 - peak / 100.0)
                cb_sl = peak_price * (1 - cb / 100.0) if is_long else peak_price * (1 + cb / 100.0)
                stop = max(step_sl, cb_sl) if is_long else min(step_sl, cb_sl)
                hit = price <= stop if is_long else price >= stop
                if hit:
                    await _auto_trail_close(http, key, rec, sym, price, f"trail-exit +{peak:.2f}%")
                    continue
                last_native = rec.get("nativeSlPrice")
                should_sync = stepped
                if not should_sync and last_native is not None:
                    favorable = (stop > last_native) if is_long else (stop < last_native)
                    moved = abs(stop - last_native) / e * 100.0
                    if favorable and moved >= cfg.get("hlStopSyncPct", 0.05):
                        should_sync = True
                if should_sync:
                    await _bin_trail_sync_stop(http, rec, sym, stop)
            else:
                # not yet secured -> rely on the resting initial native SL (exchange closes it)
                stop = rec.get("nativeSlPrice")
                if stop and (price <= stop if is_long else price >= stop):
                    await _auto_trail_close(http, key, rec, sym, price, "stop-loss")
                    continue
        except Exception as e:  # noqa: BLE001
            logger.error("auto-trail %s: %s", p.get("symbol"), e)
    # position closed on the exchange -> drop tracking (native orders auto-cancel at 0 size)
    for key in list(BOT["autoTrail"].keys()):
        if key not in seen:
            BOT["autoTrail"].pop(key, None)


LIQ_PCT_OPTIONS = [0.1, 0.3, 0.6, 0.9, 1.0, 3.0, 6.0, 9.0, 12.0, 15.0]


def _fmt_px(p):
    """Human price string with sensible precision for any magnitude."""
    if p is None:
        return None
    if p >= 1000:
        return f"{p:,.1f}"
    if p >= 1:
        return f"{p:.4f}".rstrip("0").rstrip(".")
    return f"{p:.8f}".rstrip("0").rstrip(".")


# ---------------- HISTORY DIARY: learn from past liquidations (grows forever) ----------------

_HIST_CACHE = {}  # (coin, price_bin) -> (ts, dict)
_HIST_TTL = 60.0
HIST_BIG_USD = 50_000.0   # a single liquidation >= this counts as a "big" hit
HIST_ZONE_PCT = 0.5       # +/-0.5% zone tolerance for magnet detection


def _decay_weight(age_days):
    if age_days <= 30:
        return 1.0
    if age_days <= 90:
        return 0.6
    if age_days <= 365:
        return 0.3
    return 0.1


async def _history_score(coin, price):
    """History Score 0-100 for a predicted level: how often & how big past liquidations hit this
    price zone (+/-0.5%), time-decayed (recent worth more). Returns score/hits/total/magnet. Cached."""
    if price <= 0:
        return {"score": 0, "hits": 0, "total": 0.0, "magnet": False}
    pbin = round(price / (price * HIST_ZONE_PCT / 100.0))
    key = (coin, pbin)
    hit = _HIST_CACHE.get(key)
    now = time.time()
    if hit and (now - hit[0]) < _HIST_TTL:
        return hit[1]
    lo, hi = price * (1 - HIST_ZONE_PCT / 100.0), price * (1 + HIST_ZONE_PCT / 100.0)
    weighted = 0.0
    total = 0.0
    big_hits = 0
    try:
        cur = db.liquidations.find({"coin": coin, "price": {"$gte": lo, "$lte": hi}}).limit(5000)
        async for d in cur:
            usd = d.get("usd", 0) or 0
            total += usd
            if usd >= HIST_BIG_USD:
                big_hits += 1
                weighted += _decay_weight((now - d.get("ts", now)) / 86400.0)
    except Exception as e:  # noqa: BLE001
        logger.warning("history score %s: %s", coin, e)
    score = min(100, int(round(weighted * 30)))
    out = {"score": score, "hits": big_hits, "total": total, "magnet": big_hits >= 3}
    _HIST_CACHE[key] = (now, out)
    return out


_GATE_MULT = {}  # gate contract -> quanto_multiplier


async def _record_liq(coin, symbol, price, side, usd, exchange):
    """Insert one liquidation into the History Diary and bump counters."""
    if price <= 0 or usd <= 0:
        return
    doc = {"coin": coin, "symbol": symbol, "ts": time.time(),
           "date": datetime.now(timezone.utc).isoformat(),
           "price": float(price), "side": side, "usd": float(usd), "exchange": exchange}
    await db.liquidations.insert_one(doc)
    h = BOT["liqHist"]
    h["count"] += 1
    h["total"] += 1
    h["lastTs"] = time.time()


def _liq_src(name, up):
    BOT["liqHist"]["sources"][name] = up


async def _liq_runner(name, coro_factory):
    """Run one exchange recorder forever, reconnecting with backoff; never freezes."""
    idx = 0
    while True:
        try:
            await coro_factory()
        except Exception as e:  # noqa: BLE001
            logger.warning("liq diary %s: %s", name, str(e)[:120])
        finally:
            _liq_src(name, False)
        wait = _BIN_WS_BACKOFF[min(idx, len(_BIN_WS_BACKOFF) - 1)]
        idx += 1
        await asyncio.sleep(wait + random.random() * 0.5)


def _liq_top_symbols(n=40):
    ranked = sorted(STATE["latest"].items(), key=lambda kv: (kv[1] or {}).get("quoteVol", 0), reverse=True)
    return [s for s, _ in ranked[:n] if s.endswith(QUOTE)]


async def liq_history_ws():
    """Launch the History Diary recorders for ALL exchanges that expose a FREE public liquidation feed
    (Binance, Bybit, Bitget, Gate.io) in parallel, writing realised liquidations into MongoDB as they
    happen. BingX has no public liquidation stream, so it's not a source. Used ONLY to build history
    (magnet zones / History Score) — never for the live prediction. Can't backfill old data on free
    APIs, so the diary grows from first run onward."""
    try:
        import websockets  # noqa: PLC0415,F401
    except Exception as e:  # noqa: BLE001
        logger.error("liq diary: websockets unavailable (%s)", e)
        return
    try:
        BOT["liqHist"]["total"] = await db.liquidations.count_documents({})
    except Exception:  # noqa: BLE001
        pass
    await asyncio.gather(
        _liq_runner("binance", _rec_binance),
        _liq_runner("bybit", _rec_bybit),
        _liq_runner("bitget", _rec_bitget),
        _liq_runner("gate", _rec_gate),
    )


async def _rec_binance():
    import websockets  # noqa: PLC0415
    async with websockets.connect(f"{BIN_FSTREAM_WS}/!forceOrder@arr", ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2 ** 20) as ws:
        _liq_src("binance", True)
        logger.info("liq diary binance connected")
        async for raw in ws:
            try:
                o = (json.loads(raw) or {}).get("o") or {}
                sym = o.get("s")
                if not sym or not sym.endswith(QUOTE):
                    continue
                price = float(o.get("ap") or o.get("p") or 0)
                qty = float(o.get("q") or 0)
                # forceOrder side SELL = a LONG was liquidated; BUY = a SHORT was liquidated
                side = "long" if o.get("S") == "SELL" else "short"
                await _record_liq(sym[:-len(QUOTE)], sym, price, side, price * qty, "binance")
            except Exception:  # noqa: BLE001
                continue


async def _rec_bitget():
    """Bitget v3 UTA all-market liquidation (single subscription, no symbol list).
    side 'buy' = long liquidated, 'sell' = short liquidated. amount is in base."""
    import websockets  # noqa: PLC0415
    async with websockets.connect("wss://ws.bitget.com/v3/ws/public", ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2 ** 20) as ws:
        await ws.send(json.dumps({"op": "subscribe", "args": [{"instType": "usdt-futures", "topic": "liquidation"}]}))
        _liq_src("bitget", True)
        logger.info("liq diary bitget connected")
        async for raw in ws:
            try:
                m = json.loads(raw)
                if m.get("arg", {}).get("topic") != "liquidation" or not m.get("data"):
                    continue
                for d in m["data"]:
                    sym = d.get("symbol") or ""
                    if not sym.endswith(QUOTE):
                        continue
                    price = float(d.get("price") or 0)
                    amt = float(d.get("amount") or 0)  # Bitget WS 'amount' is already USDT notional
                    side = "long" if d.get("side") == "buy" else "short"
                    await _record_liq(sym[:-len(QUOTE)], sym, price, side, amt, "bitget")
            except Exception:  # noqa: BLE001
                continue


async def _rec_bybit():
    """Bybit allLiquidation.{symbol} for the top-volume coins (resubscribed on each reconnect).
    S 'Buy' = long liquidated, 'Sell' = short liquidated. v = size (base), p = bankruptcy price."""
    import websockets  # noqa: PLC0415
    for _ in range(20):
        if len(_liq_top_symbols(40)) >= 20:
            break
        await asyncio.sleep(1.0)
    syms = _liq_top_symbols(40) or ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
    async with websockets.connect("wss://stream.bybit.com/v5/public/linear", ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2 ** 20) as ws:
        for i in range(0, len(syms), 10):
            await ws.send(json.dumps({"op": "subscribe", "args": [f"allLiquidation.{s}" for s in syms[i:i + 10]]}))
        _liq_src("bybit", True)
        logger.info("liq diary bybit connected (%d syms)", len(syms))
        async for raw in ws:
            try:
                m = json.loads(raw)
                if not str(m.get("topic", "")).startswith("allLiquidation") or not m.get("data"):
                    continue
                for d in m["data"]:
                    sym = d.get("s") or ""
                    if not sym.endswith(QUOTE):
                        continue
                    price = float(d.get("p") or 0)
                    v = float(d.get("v") or 0)
                    side = "long" if d.get("S") == "Buy" else "short"
                    await _record_liq(sym[:-len(QUOTE)], sym, price, side, price * v, "bybit")
            except Exception:  # noqa: BLE001
                continue


async def _rec_gate():
    """Gate.io futures.public_liquidates for the top-volume coins. size is in CONTRACTS, so USD =
    |size| * quanto_multiplier * price (multipliers fetched once). side is inferred from size sign
    (not critical: magnet zones use price + USD only)."""
    import websockets  # noqa: PLC0415
    if not _GATE_MULT:
        try:
            r = await app.state.http.get("https://api.gateio.ws/api/v4/futures/usdt/contracts", timeout=10)
            for c in r.json():
                _GATE_MULT[c.get("name")] = float(c.get("quanto_multiplier") or 0) or None
        except Exception as e:  # noqa: BLE001
            logger.warning("gate multipliers: %s", e)
    for _ in range(20):
        if len(_liq_top_symbols(40)) >= 20:
            break
        await asyncio.sleep(1.0)
    bases = [s[:-len(QUOTE)] for s in (_liq_top_symbols(40) or ["BTCUSDT", "ETHUSDT", "SOLUSDT"])]
    contracts = [f"{b}_USDT" for b in bases]
    async with websockets.connect("wss://fx-ws.gateio.ws/v4/ws/usdt", ping_interval=20, ping_timeout=20, close_timeout=5, max_size=2 ** 20) as ws:
        await ws.send(json.dumps({"time": int(time.time()), "channel": "futures.public_liquidates",
                                  "event": "subscribe", "payload": contracts}))
        _liq_src("gate", True)
        logger.info("liq diary gate connected (%d contracts)", len(contracts))
        async for raw in ws:
            try:
                m = json.loads(raw)
                if m.get("channel") != "futures.public_liquidates" or m.get("event") != "update":
                    continue
                res = m.get("result")
                rows = res if isinstance(res, list) else [res]
                for d in rows:
                    if not isinstance(d, dict):
                        continue
                    contract = d.get("contract") or ""
                    if not contract.endswith("_USDT"):
                        continue
                    price = float(d.get("price") or d.get("fill_price") or 0)
                    size = float(d.get("size") or 0)
                    mult = _GATE_MULT.get(contract)
                    if not mult or price <= 0 or size == 0:
                        continue
                    side = "short" if size > 0 else "long"
                    base = contract[:-5]
                    await _record_liq(base, base + QUOTE, price, side, abs(size) * mult * price, "gate")
            except Exception:  # noqa: BLE001
                continue


def _liq_signal(up, down):
    """Nearest predicted liquidation wins: upper nearer -> LONG, lower nearer -> SHORT.
    Tie on distance -> the bigger $ side wins. up/down = sorted [{pct, usd, ...}]."""
    nu = up[0] if up else None
    nd = down[0] if down else None
    if nu and nd:
        if nu["pct"] < nd["pct"]:
            return "long"
        if nd["pct"] < nu["pct"]:
            return "short"
        return "long" if nu["usd"] >= nd["usd"] else "short"
    if nu:
        return "long"
    if nd:
        return "short"
    return None


async def _apply_history(coin, levels):
    """Attach History Score + magnet to each level and apply the history boost to its $."""
    out = []
    for lv in levels:
        h = await _history_score(coin, lv["price"])
        boosted = lv["usd"] * (1 + h["score"] / 200.0)
        out.append({"pct": lv["pct"], "price": _fmt_px(lv["price"]), "usd": boosted,
                    "histScore": h["score"], "hits": h["hits"], "histTotal": h["total"],
                    "magnet": h["magnet"]})
    return out


async def liquidation_monitor():
    """Round-robin build the PREDICTED liquidation map for top-volume coins from free futures data of
    5 exchanges (one coin every ~3s, each coin refreshed ~every 60s). Live prediction (OI + funding +
    top-trader + taker) is then boosted by the History Diary. Display only -> BOT['liq']. Gated by
    liqEnabled. No API key needed."""
    idx = 0
    while True:
        cfg = BOT["config"]
        try:
            if not cfg.get("liqEnabled"):
                if BOT["liq"]:
                    BOT["liq"].clear()
                await asyncio.sleep(3.0)
                continue
            pcts = [float(x) for x in (cfg.get("liqRangePcts") or [1.0])]
            ranked = sorted((STATE["latest"].items()),
                            key=lambda kv: (kv[1] or {}).get("quoteVol", 0), reverse=True)
            syms = [s for s, _ in ranked[:20]]
            BOT["liqMeta"]["symbols"] = len(syms)
            if not syms:
                await asyncio.sleep(3.0)
                continue
            sym = syms[idx % len(syms)]
            idx += 1
            v = STATE["latest"].get(sym) or {}
            base = v.get("base") or (sym[:-len(QUOTE)] if sym.endswith(QUOTE) else sym)
            try:
                exchanges = await liqp.fetch_all(app.state.http, base)
                res = liqp.predict(exchanges, pcts)
                if res:
                    up = await _apply_history(base, res["up"])
                    down = await _apply_history(base, res["down"])
                    BOT["liq"][sym] = {"price": _fmt_px(res["price"]), "up": up, "down": down,
                                       "signal": _liq_signal(up, down), "sources": res["sources"],
                                       "ts": time.time()}
                BOT["liqMeta"]["error"] = None
                BOT["liqMeta"]["exchanges"] = res["sources"] if res else 0
            except Exception as e:  # noqa: BLE001
                BOT["liqMeta"]["error"] = str(e)[:140]
                BOT["liqMeta"]["ts"] = time.time()
                logger.warning("liquidation %s: %s", sym, e)
            for s in list(BOT["liq"].keys()):
                if s not in syms:
                    BOT["liq"].pop(s, None)
            await asyncio.sleep(3.0)
        except Exception as e:  # noqa: BLE001
            logger.error("liquidation monitor: %s", e)
            await asyncio.sleep(5.0)


async def auto_tpsl_monitor():
    """Scan every open Binance position ~2s. Smart Trailing TP (All Positions) takes priority when
    ON (manages every position); otherwise the fixed Auto TP/SL attaches protection. Live Binance
    Futures only."""
    while True:
        cfg = BOT["config"]
        try:
            live = (not cfg["dryRun"]) and cfg.get("exchange") == "binance_futures" and bool(BINANCE_API_KEY)
            run_trail = bool(cfg.get("autoTrailEnabled")) and live
            run_fixed = bool(cfg.get("autoTpSlEnabled")) and live
            if run_trail:
                await auto_trail_scan(app.state.http)
            elif BOT["autoTrail"]:
                BOT["autoTrail"].clear()  # trailing off -> stop tracking (last native SL rests on)
            if run_fixed:
                await auto_tpsl_scan(app.state.http)
            elif BOT["autoTpSl"]:
                BOT["autoTpSl"].clear()
            await asyncio.sleep(2.0)
        except Exception as e:  # noqa: BLE001
            logger.error("auto-tpsl monitor: %s", e)
            await asyncio.sleep(3.0)


async def bin_fast_monitor():
    """REST monitoring + the single allowed action path (OCO opposite-leg cancel + native TP/SL
    placement on fill). Runs at 500ms while the read-only WebSocket is DOWN (so no update is
    missed); slows to a 2s safety sweep while the socket is up. Active only while a LIVE
    Binance-futures straddle is armed or open."""
    while True:
        cfg = BOT["config"]
        try:
            live_bin = (not cfg["dryRun"]) and cfg.get("exchange") == "binance_futures" and cfg.get("binStradReconcile", True)
            has_arm = any(s.get("live") for s in BOT["binStraddles"].values())
            has_pos = any((not p.get("dryRun")) and p.get("source") == "bin_straddle" for p in BOT["positions"].values())
            if live_bin and (has_arm or has_pos):
                http = app.state.http
                now = time.time()
                await _reconcile_bin_arms(http, now)
                for psym in list(BOT["positions"].keys()):
                    p = BOT["positions"].get(psym)
                    if not p or p.get("dryRun") or p.get("source") != "bin_straddle":
                        continue
                    await _reconcile_bin_position(http, psym, p, now)
                await asyncio.sleep(_bin_rest_interval(cfg, BOT["binWs"].get("connected")))
            else:
                await asyncio.sleep(1.5)
        except Exception as e:  # noqa: BLE001
            logger.error("bin fast monitor error: %s", e)
            await asyncio.sleep(1.5)


async def _bin_guard_price(http, sym, fallback):
    """Freshest live Binance price for the signal-time guard (1s cache to avoid ticker spam)."""
    now = time.time()
    cache = BOT.setdefault("_binPxCache", {})
    c = cache.get(sym)
    if c and now - c[0] < 1.0:
        return c[1]
    try:
        px = await _fapi_last_price(http, sym)
    except Exception:  # noqa: BLE001
        px = fallback
    if not px or px <= 0:
        px = fallback
    cache[sym] = (now, px)
    return px


async def _bin_straddle_abort(http, sym, base, live, px, long_entry, short_entry):
    """Signal-time guard tripped (live price already outside the entry band): do NOT arm, cancel any
    resting legs, and market-close any OPEN bin-straddle position for this symbol. This is the one
    user-approved case where the bot actively closes a position."""
    acted = []
    s = BOT["binStraddles"].pop(sym, None)
    if s:
        if s.get("live"):
            for oid in (s.get("longOid"), s.get("shortOid"), s.get("longTpOid"),
                        s.get("longSlOid"), s.get("shortTpOid"), s.get("shortSlOid")):
                if oid:
                    try:
                        await _fapi_algo_cancel(http, sym, oid)
                    except Exception:  # noqa: BLE001
                        pass
        acted.append("cancelled resting legs + pre-placed TP/SL")
    pos = BOT["positions"].get(sym)
    if pos and pos.get("source") == "bin_straddle":
        is_long = pos.get("side") == "long"
        if not pos.get("dryRun") and live:
            for oid in (pos.get("binTpOid"), pos.get("binSlOid")):
                if oid:
                    try:
                        await _fapi_algo_cancel(http, sym, oid)
                    except Exception:  # noqa: BLE001
                        pass
            try:
                await _fapi_market_close(http, sym, is_long, pos.get("qty", 0))
            except Exception as e:  # noqa: BLE001
                logger.error("bin abort close %s: %s", sym, e)
        entry = pos["entryPrice"]
        sgn = 1 if is_long else -1
        pnl = (px - entry) * pos.get("qty", 0) * sgn
        BOT["positions"].pop(sym, None)
        BOT["dailyPnl"] += pnl
        if pnl >= 0:
            BOT["wins"] += 1
        else:
            BOT["losses"] += 1
        acted.append(f"market-closed {pos['side'].upper()} @ ~{px:.6g} (pnl {pnl:+.4f})")
    BOT["lastTradeTs"][sym] = time.time()
    msg = "Binance straddle NOT armed — market already outside the entry band"
    if acted:
        msg += " · " + "; ".join(acted)
    jlog("straddle_cancel", symbol=sym, base=base, reason="price outside entry band",
         longEntry=long_entry, shortEntry=short_entry, price=px, mode="LIVE" if live else "SIM",
         message=msg)


async def _arm_bin_straddle(http, sym, now, sides):
    """Arm the Binance native straddle on `sides` ("long","short") — both for a normal arm, or a
    single confirmed side when CHECKPOINT passes. Places real stop-entry + pre-placed TP/SL (LIVE)
    or watches the mark (SIM). All level keys are always set; only armed sides place orders."""
    cfg = BOT["config"]
    info = STATE["latest"].get(sym)
    if not info or info["price"] <= 0:
        return
    price = info["price"]
    base = sym[: -len(QUOTE)]
    live = (not cfg["dryRun"]) and cfg.get("exchange") == "binance_futures"
    eo = cfg["binStradEntryPct"] / 100
    long_stop = price * (1 + eo)
    short_stop = price * (1 - eo)
    # SIGNAL-TIME GUARD (optional): if the live price already broke outside the band, setup is stale.
    if cfg.get("binStradBandGuard") and live:
        guard_px = await _bin_guard_price(http, sym, price)
        if guard_px >= long_stop or guard_px <= short_stop:
            await _bin_straddle_abort(http, sym, base, live, guard_px, long_stop, short_stop)
            return
    if sym in BOT["positions"] or sym in BOT["binStraddles"] or sym in BOT["straddles"]:
        return
    qty = cfg["maxPositionUsdt"] / price if price > 0 else 0
    lev = cfg.get("futuresLeverage", 3)
    tpf = cfg["binStradTpPct"] / 100
    slf = cfg["binStradSlPct"] / 100
    long_tp = long_stop * (1 + tpf)
    long_sl = long_stop * (1 - slf)
    short_tp = short_stop * (1 - tpf)
    short_sl = short_stop * (1 + slf)
    want_long = "long" in sides
    want_short = "short" in sides
    entry = {"symbol": sym, "base": base, "mark": price, "qty": qty, "lev": lev,
             "longStop": long_stop, "shortStop": short_stop,
             "longTp": long_tp, "longSl": long_sl, "shortTp": short_tp, "shortSl": short_sl,
             "longOid": None, "shortOid": None,
             "longTpOid": None, "longSlOid": None, "shortTpOid": None, "shortSlOid": None,
             "createdTs": now, "live": live, "lastPollTs": 0.0,
             "armedSides": [s for s in ("long", "short") if s in sides]}
    if live:
        placed = []
        try:
            await _fapi_set_leverage(http, sym, lev)
            if want_long:
                lo = await _fapi_place_stop_entry(http, sym, True, qty, long_stop)
                entry["longOid"] = lo["algoId"]
                placed.append(lo["algoId"])
                entry["qty"] = lo.get("qty", qty)
                ltp = await _fapi_place_native_tpsl(http, sym, True, entry["qty"], long_tp, long_sl, reduce_only=False)
                entry["longTpOid"] = (ltp.get("tp") or {}).get("algoId")
                entry["longSlOid"] = (ltp.get("sl") or {}).get("algoId")
                placed += [entry["longTpOid"], entry["longSlOid"]]
            if want_short:
                so = await _fapi_place_stop_entry(http, sym, False, qty, short_stop)
                entry["shortOid"] = so["algoId"]
                placed.append(so["algoId"])
                entry["qty"] = so.get("qty", entry.get("qty", qty))
                stp = await _fapi_place_native_tpsl(http, sym, False, entry["qty"], short_tp, short_sl, reduce_only=False)
                entry["shortTpOid"] = (stp.get("tp") or {}).get("algoId")
                entry["shortSlOid"] = (stp.get("sl") or {}).get("algoId")
                placed += [entry["shortTpOid"], entry["shortSlOid"]]
        except Exception as e:  # noqa: BLE001
            for oid in placed:
                if oid:
                    try:
                        await _fapi_algo_cancel(http, sym, oid)
                    except Exception:  # noqa: BLE001
                        pass
            jlog("error", symbol=sym, base=base, live=True, venue="binance_futures",
                 message=f"Binance native straddle arm failed: {str(e)[:160]}")
            return
    BOT["binStraddles"][sym] = entry
    _side_lbl = "both sides" if (want_long and want_short) else ("LONG-only" if want_long else "SHORT-only")
    jlog("bin_straddle", symbol=sym, base=base, mark=price, longEntry=long_stop, shortEntry=short_stop,
         message=f"Binance native straddle armed {_side_lbl} ±{cfg['binStradEntryPct']}% · pre-placed TP {cfg['binStradTpPct']}% / SL {cfg['binStradSlPct']}% ({'LIVE' if live else 'SIM'})")


async def _process_checkpoints(http, now):
    """CHECKPOINT engine: sample each held signal's Buy/Sell pressure (taker flow, same metric as
    the dashboard BUY/SELL signal) ~1s. At the end of the hold window, average it and arm ONLY the
    confirmed side (Buy% >= threshold -> long, Sell% >= threshold -> short) or skip with a reason.
    If the window elapses without confirmation, the signal is auto-cancelled (never left pending)."""
    cfg = BOT["config"]
    if not BOT["checkpoints"]:
        return
    if not (cfg.get("binStradEnabled") and cfg.get("checkpointEnabled") and cfg.get("enabled") and not BOT["stopped"]):
        BOT["checkpoints"].clear()  # system off -> drop all holds
        return
    latest = STATE["latest"]
    trades_1s, _ = compute_trades(1)
    params = {k: cfg.get(k) for k in ("min_power_1m", "max_power_1m", "burst_power")}
    buy_th = cfg.get("checkpointBuyPct", 70)
    sell_th = cfg.get("checkpointSellPct", 70)
    for sym in list(BOT["checkpoints"].keys()):
        cp = BOT["checkpoints"][sym]
        base = cp["base"]
        v = latest.get(sym)
        if v and (now - cp.get("lastSampleTs", 0)) >= 1.0:
            cp["lastSampleTs"] = now
            cell = trades_1s.get(sym)
            tc = cell["trades"] if cell else 0
            if tc > 0 and v.get("count24h"):
                tick_usd = tc * (v["quoteVol"] / v["count24h"])
                hybrid.update(base, tick_usd, cell["side"], now, count=tc)
            sig = hybrid.get_signal(base, v["quoteVol"], params, now)
            cp["lastBuy"] = float(sig.get("buy", 50.0))
            cp["samples"].append(cp["lastBuy"])
        if now >= cp["deadline"]:
            samples = cp["samples"]
            avg_buy = (sum(samples) / len(samples)) if samples else (cp.get("lastBuy") or 50.0)
            avg_sell = 100.0 - avg_buy
            BOT["checkpoints"].pop(sym, None)
            if avg_buy >= buy_th:
                jlog("checkpoint", symbol=sym, base=base, state="pass", side="buy", buy=round(avg_buy, 1),
                     message=f"CHECKPOINT PASS {base} — Buy {avg_buy:.0f}% ≥ {buy_th}% → BUY to straddle")
                await _arm_bin_straddle(http, sym, now, ("long",))
            elif avg_sell >= sell_th:
                jlog("checkpoint", symbol=sym, base=base, state="pass", side="sell", buy=round(avg_buy, 1),
                     message=f"CHECKPOINT PASS {base} — Sell {avg_sell:.0f}% ≥ {sell_th}% → SELL to straddle")
                await _arm_bin_straddle(http, sym, now, ("short",))
            else:
                jlog("skip", symbol=sym, base=base, state="fail", buy=round(avg_buy, 1),
                     message=f"CHECKPOINT SKIP {base} — Buy {avg_buy:.0f}% / Sell {avg_sell:.0f}% (need Buy≥{buy_th}% or Sell≥{sell_th}%)")


async def handle_signal(http: httpx.AsyncClient, sym: str, side: str, price: float, now: float, volume: float = 0.0, trade_amt: float = 0.0):
    """Consume one alert-history event; fire a trade on `streak` consecutive
    same-direction alerts for the same symbol within ~1s. BUY only on buy signals,
    SELL only on sell signals; gated by the token-volume band AND the trade-amount band."""
    cfg = BOT["config"]
    if not cfg["enabled"] or BOT["stopped"]:
        return
    info = STATE["latest"].get(sym)  # only trade tracked symbols; use authoritative server data
    if not info:
        return
    price = info["price"]
    volume = info["quoteVol"]
    _maxv = cfg.get("maxVolumeUsd", 0) or 0
    _minv = cfg.get("minVolumeUsd", 0) or 0
    if price <= 0 or volume < _minv or (_maxv > 0 and volume > _maxv):
        # volume outside the configured band -> drop. Log (throttled, LIVE only) so operators
        # can see WHY a live signal produced no order instead of it silently vanishing.
        if cfg.get("enabled") and not cfg.get("dryRun") and price > 0 and (now - BOT.get("_volSkipTs", 0)) > 15:
            BOT["_volSkipTs"] = now
            jlog("skip", symbol=sym, base=sym[: -len(QUOTE)],
                 message=f"{sym} vol ${volume:,.0f} outside band [${_minv:,.0f} – {('$'+format(_maxv, ',.0f')) if _maxv else '∞'}] — no trade")
        return

    # TRADE AMOUNT BAND: only accept signals whose calculated trade amount (from the alert log)
    # falls inside [tradeAmtMin, tradeAmtMax]. Everything else is rejected.
    if cfg.get("tradeAmtEnabled", True) and trade_amt > 0:
        tmin = cfg.get("tradeAmtMin", 1_000.0) or 0.0
        tmax = cfg.get("tradeAmtMax", 100_000_000.0) or 0.0
        if trade_amt < tmin or (tmax > 0 and trade_amt > tmax):
            if cfg.get("enabled") and not cfg.get("dryRun") and (now - BOT.get("_amtSkipTs", 0)) > 15:
                BOT["_amtSkipTs"] = now
                jlog("skip", symbol=sym, base=sym[: -len(QUOTE)],
                     message=f"{sym} trade amt ${trade_amt:,.0f} outside band [${tmin:,.0f} – ${tmax:,.0f}] — no trade")
            return

    # BINANCE NATIVE STRADDLE: on a qualifying alert, place REAL Binance USD-M Futures stop-entry
    # orders directly on the exchange (LONG stop above + SHORT stop below). OCO on fill; the filled
    # leg is closed by native Binance TP/SL trigger orders. Own measurement + TP/SL (independent).
    if cfg.get("binStradEnabled"):
        base = sym[: -len(QUOTE)]
        # SIGNAL-TIME GUARD (optional): if the freshest live price already broke outside the entry
        # band, the setup is stale -> flatten any open position for this symbol and don't arm.
        if cfg.get("binStradBandGuard") and (not cfg["dryRun"]) and cfg.get("exchange") == "binance_futures":
            eo = cfg["binStradEntryPct"] / 100
            long_stop = price * (1 + eo)
            short_stop = price * (1 - eo)
            guard_px = await _bin_guard_price(http, sym, price)
            if guard_px >= long_stop or guard_px <= short_stop:
                await _bin_straddle_abort(http, sym, base, True, guard_px, long_stop, short_stop)
                return
        # shared guards (also apply to a CHECKPOINT hold so we never hold a symbol that can't arm)
        if sym in BOT["positions"] or sym in BOT["binStraddles"] or sym in BOT["straddles"] or sym in BOT["checkpoints"]:
            return
        if (now - BOT["lastTradeTs"].get(sym, 0)) < cfg["cooldownSec"]:
            return
        if (len(BOT["positions"]) + len(BOT["binStraddles"]) + len(BOT["checkpoints"])) >= cfg["maxOpenPositions"]:
            return
        if (not cfg["dryRun"]) and cfg.get("exchange") != "binance_futures":
            if (now - BOT.get("_binStradSkipTs", 0)) > 15:
                BOT["_binStradSkipTs"] = now
                jlog("skip", symbol=sym, base=base,
                     message="Binance native straddle needs the Binance Futures venue — not armed")
            return
        # CHECKPOINT: don't arm yet — hold the signal, verify Buy/Sell pressure over the window,
        # then arm ONLY the confirmed side (handled in _process_checkpoints). Else arm now (both).
        if cfg.get("checkpointEnabled"):
            hold = int(cfg.get("checkpointHoldSec", 20) or 20)
            BOT["checkpoints"][sym] = {"base": base, "start": now, "deadline": now + hold,
                                       "holdSec": hold, "samples": [], "lastSampleTs": 0.0,
                                       "lastBuy": None, "price": price}
            jlog("checkpoint", symbol=sym, base=base, state="holding", holdSec=hold,
                 message=f"CHECKPOINT {base} holding {hold}s — verifying Buy/Sell pressure")
            return
        await _arm_bin_straddle(http, sym, now, ("long", "short"))
        return

    # STRADDLE MODE: a qualifying volume-spike alert arms a long/short breakout straddle
    # (instead of the streak-based directional entry).
    if cfg.get("straddleEnabled"):
        if sym in BOT["positions"] or f"{sym}#L" in BOT["positions"] or f"{sym}#S" in BOT["positions"] or sym in BOT["straddles"]:
            return
        if (now - BOT["lastTradeTs"].get(sym, 0)) < cfg["cooldownSec"]:
            return
        if (len(BOT["positions"]) + len(BOT["straddles"])) >= cfg["maxOpenPositions"]:
            return
        eo = cfg["straddleEntryPct"] / 100
        BOT["straddles"][sym] = {
            "symbol": sym, "base": sym[: -len(QUOTE)], "mark": price,
            "longEntry": price * (1 + eo), "shortEntry": price * (1 - eo),
            "createdTs": now,
        }
        jlog("straddle", symbol=sym, base=sym[: -len(QUOTE)], mark=price,
             longEntry=price * (1 + eo), shortEntry=price * (1 - eo),
             message=f"Straddle armed ±{cfg['straddleEntryPct']}% · Smart Trailing TP (init SL {cfg.get('trailInitialSlPct', 0.30)}%)")
        return

    st = BOT["signalStreaks"].get(sym)
    if st and st["side"] == side and (now - st["startTs"]) <= 1.5:
        st["count"] += 1
    else:
        st = {"side": side, "count": 1, "startTs": now}
        BOT["signalStreaks"][sym] = st
    if st["count"] >= cfg["streak"]:
        cd = now - BOT["lastTradeTs"].get(sym, 0) >= cfg["cooldownSec"]
        want = "long" if side == "buy" else "short"
        pos = BOT["positions"].get(sym)
        if pos is None:
            # flat: BUY opens LONG, SELL opens SHORT (perps)
            if cd and len(BOT["positions"]) < cfg["maxOpenPositions"]:
                await _open_position(http, sym, price, now, side=want)
        elif pos.get("side", "long") != want:
            # opposite signal on an open position -> close it
            await _close_position(http, sym, price, "reverse-signal")
        BOT["signalStreaks"].pop(sym, None)


async def save_bot_config():
    await db.bot_config.update_one({"_id": "config"}, {"$set": BOT["config"]}, upsert=True)


async def load_bot_config():
    doc = await db.bot_config.find_one({"_id": "config"})
    if doc:
        for k in BOT_DEFAULTS:
            if k in doc:
                BOT["config"][k] = doc[k]



async def poll_binance(http: httpx.AsyncClient):
    backoff = 1.0
    url = f"{BINANCE_FAPI_DATA_BASE}/fapi/v1/ticker/24hr"
    while True:
        t0 = time.time()
        try:
            r = await http.get(url, timeout=15)
            if r.status_code in (418, 429):
                logger.warning("Binance rate limited (%s), backing off", r.status_code)
                await asyncio.sleep(min(backoff * 2, 30))
                backoff = min(backoff * 2, 30)
                continue
            r.raise_for_status()
            data = r.json()
            backoff = 1.0
            now = time.time()
            latest = {}
            snap = {}
            for x in data:
                sym = x["symbol"]
                quote = next((q for q in QUOTES if sym.endswith(q)), None)
                if quote is None:
                    continue
                try:
                    last_id = int(x["lastId"])
                except (KeyError, ValueError, TypeError):
                    continue
                if last_id < 0:
                    continue
                latest[sym] = {
                    "base": sym[: -len(quote)],
                    "quote": quote,
                    "price": float(x["lastPrice"]),
                    "change": float(x["priceChangePercent"]),
                    "quoteVol": float(x["quoteVolume"]),
                    "count24h": int(x["count"]),
                    "lastId": last_id,
                }
                snap[sym] = (last_id, latest[sym]["price"])
            if latest:
                STATE["latest"] = latest
                STATE["fine"].append((now, snap))
                if now - STATE["last_coarse_ts"] >= COARSE_INTERVAL:
                    STATE["coarse"].append((now, snap))
                    STATE["last_coarse_ts"] = now
                STATE["last_update"] = now
                STATE["connected"] = True
                STATE["poll_count"] += 1
                STATE["error"] = None
                try:
                    await process_bot(http, now)
                except Exception as be:  # noqa: BLE001
                    logger.error("bot error: %s", be)
        except Exception as e:  # noqa: BLE001
            STATE["connected"] = False
            STATE["error"] = str(e)
            logger.error("poll error: %s", e)
        # aim for ~1s cadence
        elapsed = time.time() - t0
        await asyncio.sleep(max(0.2, 1.0 - elapsed))


def _find_ref(target_ts: float) -> Optional[dict]:
    """Snapshot with the largest ts <= target_ts across both histories, or None."""
    best, best_ts = None, -1.0
    for hist in (STATE["fine"], STATE["coarse"]):
        for ts, snap in reversed(hist):
            if ts <= target_ts:
                if ts > best_ts:
                    best_ts, best = ts, snap
                break
    return best


def _side(change: float) -> str:
    return "buy" if change >= 0 else "sell"


def compute_trades(window: int):
    """Return (dict symbol -> {"trades": int, "side": "buy"|"sell"}, is_approx).

    side = net aggressor direction over the window, derived from price movement:
    price up over the window => net buying, price down => net selling.
    """
    latest = STATE["latest"]
    if window == DAY:  # exact trade count from ticker; side from 24h change
        return ({s: {"trades": v["count24h"], "side": _side(v["change"])}
                 for s, v in latest.items()}, False)
    now = time.time()
    ref = _find_ref(now - window)
    if ref is None:
        return ({s: {"trades": round(v["count24h"] * window / DAY), "side": _side(v["change"])}
                 for s, v in latest.items()}, True)
    out = {}
    for s, v in latest.items():
        then = ref.get(s)
        if then is None:
            out[s] = {"trades": round(v["count24h"] * window / DAY), "side": _side(v["change"])}
        else:
            then_id, then_price = then
            side = "buy" if v["price"] >= then_price else "sell"
            out[s] = {"trades": max(0, v["lastId"] - then_id), "side": side}
    return out, False


def _history_depth() -> float:
    ts_list = [h[0][0] for h in (STATE["fine"], STATE["coarse"]) if len(h)]
    if not ts_list:
        return 0.0
    return time.time() - min(ts_list)


# ----------------------------- Endpoints -----------------------------
@api_router.get("/")
async def root():
    return {"message": "Binance Token Scanner API", "pairs": len(STATE["latest"])}


@api_router.get("/timeframes")
async def get_timeframes():
    return {"timeframes": [k for k, _ in TIMEFRAMES]}


@api_router.get("/engine/status")
async def engine_status():
    return {
        "connected": STATE["connected"],
        "pairsTracked": len(STATE["latest"]),
        "quote": QUOTE,
        "source": BINANCE_FAPI_DATA_BASE + "/fapi (USD-M Perp)",
        "pollCount": STATE["poll_count"],
        "lastUpdate": STATE["last_update"],
        "uptimeSec": round(time.time() - STATE["start_ts"]),
        "historyDepthSec": round(_history_depth()),
        "error": STATE["error"],
    }


def _compute_rows(timeframe: str, search: str, sort: str, quote: str, limit: int):
    """Shared row builder for /tokens and /tokens/delta."""
    trades, approx = compute_trades(TF_SECONDS[timeframe])
    latest = STATE["latest"]
    q = search.strip().upper()
    quote = quote.strip().upper()
    rows = []
    total_trades = 0
    total_pairs = 0
    for sym, v in latest.items():
        if quote != "ALL" and v.get("quote") != quote:
            continue
        total_pairs += 1
        if q and q not in sym:
            continue
        cell = trades.get(sym) or {"trades": 0, "side": "buy"}
        tc = cell["trades"]
        total_trades += tc
        rows.append({
            "symbol": sym,
            "base": v["base"],
            "quote": v.get("quote", QUOTE),
            "price": v["price"],
            "change": v["change"],
            "quoteVol": v["quoteVol"],
            "trades": tc,
            "side": cell["side"],
            "trades24h": v["count24h"],
        })

    reverse = sort.endswith("_desc")
    key = sort.rsplit("_", 1)[0]
    keymap = {
        "trades": lambda r: r["trades"],
        "change": lambda r: r["change"],
        "volume": lambda r: r["quoteVol"],
        "price": lambda r: r["price"],
        "symbol": lambda r: r["symbol"],
    }
    rows.sort(key=keymap.get(key, keymap["trades"]), reverse=reverse)
    matched = len(rows)
    rows = rows[:limit]
    meta = {
        "approx": approx, "quote": quote, "totalPairs": total_pairs,
        "totalTrades": total_trades, "matched": matched,
        "historyDepthSec": round(_history_depth()),
    }
    return rows, meta


@api_router.get("/tokens")
async def get_tokens(
    timeframe: str = Query("1s"),
    search: str = Query(""),
    sort: str = Query("trades_desc"),
    quote: str = Query("USDT"),
    limit: int = Query(1000, le=2000),
):
    if timeframe not in TF_SECONDS:
        raise HTTPException(400, f"invalid timeframe. valid: {list(TF_SECONDS)}")
    if not STATE["latest"]:
        return {"timeframe": timeframe, "approx": True, "total": 0, "tokens": [], "warming": True}

    rows, meta = _compute_rows(timeframe, search, sort, quote, limit)
    return {
        "timeframe": timeframe,
        "approx": meta["approx"],
        "quote": meta["quote"],
        "quotes": QUOTES,
        "total": meta["matched"],
        "totalPairs": meta["totalPairs"],
        "totalTrades": meta["totalTrades"],
        "historyDepthSec": meta["historyDepthSec"],
        "tokens": rows,
    }


# Delta stream: sends the full ordered symbol list every tick (cheap) but only the
# ROWS whose values actually changed since this client's last poll. Rows are encoded
# as positional arrays [price, change, quoteVol, trades, side(1=buy/0=sell), trades24h]
# which, combined with delta + gzip, cuts bandwidth dramatically vs full snapshots.
_TOKEN_SESSIONS = {}  # sid -> {"ts", "sig", "rows": {sym: [..]}}


@api_router.get("/tokens/delta")
async def get_tokens_delta(
    sid: str = Query(...),
    timeframe: str = Query("1s"),
    search: str = Query(""),
    sort: str = Query("trades_desc"),
    quote: str = Query("USDT"),
    limit: int = Query(1000, le=2000),
):
    if timeframe not in TF_SECONDS:
        raise HTTPException(400, f"invalid timeframe. valid: {list(TF_SECONDS)}")
    now = time.time()
    # prune stale sessions
    for k in [k for k, v in _TOKEN_SESSIONS.items() if now - v["ts"] > 120]:
        _TOKEN_SESSIONS.pop(k, None)
    if not STATE["latest"]:
        return {"full": True, "warming": True, "timeframe": timeframe,
                "order": [], "rows": {}, "totalPairs": 0, "totalTrades": 0, "approx": True}

    rows, meta = _compute_rows(timeframe, search, sort, quote, limit)
    sig = f"{timeframe}|{meta['quote']}|{search.strip().upper()}|{sort}|{limit}"
    order = [r["symbol"] for r in rows]
    current = {
        r["symbol"]: [r["price"], r["change"], r["quoteVol"], r["trades"],
                      1 if r["side"] == "buy" else 0, r["trades24h"]]
        for r in rows
    }
    base = {
        "timeframe": timeframe, "approx": meta["approx"], "quote": meta["quote"],
        "quotes": QUOTES, "order": order, "totalPairs": meta["totalPairs"],
        "totalTrades": meta["totalTrades"], "matched": meta["matched"],
        "historyDepthSec": meta["historyDepthSec"],
    }
    sess = _TOKEN_SESSIONS.get(sid)
    if sess is None or sess["sig"] != sig:
        _TOKEN_SESSIONS[sid] = {"ts": now, "sig": sig, "rows": current}
        return {**base, "full": True, "rows": current}
    prev = sess["rows"]
    changed = {s: vals for s, vals in current.items() if prev.get(s) != vals}
    removed = [s for s in prev if s not in current]
    sess["ts"] = now
    sess["rows"] = current
    return {**base, "full": False, "changed": changed, "removed": removed}


@api_router.get("/token/{symbol}")
async def token_detail(symbol: str):
    symbol = symbol.upper()
    v = STATE["latest"].get(symbol)
    if not v:
        raise HTTPException(404, "symbol not tracked")
    tf_counts = {}
    for name, secs in TIMEFRAMES:
        counts, approx = compute_trades(secs)
        cell = counts.get(symbol) or {"trades": 0, "side": "buy"}
        tf_counts[name] = {"trades": cell["trades"], "side": cell["side"], "approx": approx}
    return {"symbol": symbol, "base": v["base"], "price": v["price"],
            "change": v["change"], "quoteVol": v["quoteVol"],
            "trades24h": v["count24h"], "timeframes": tf_counts}


# ----------------------------- Auto-Trade Bot endpoints -----------------------------
class BotConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    dryRun: Optional[bool] = None
    slPct: Optional[float] = None
    tpPct: Optional[float] = None
    maxPositionUsdt: Optional[float] = None
    dailyLossLimit: Optional[float] = None
    streak: Optional[int] = None
    maxOpenPositions: Optional[int] = None
    cooldownSec: Optional[int] = None
    minVolumeUsd: Optional[float] = None
    maxVolumeUsd: Optional[float] = None
    tradeAmtEnabled: Optional[bool] = None
    tradeAmtMin: Optional[float] = None
    tradeAmtMax: Optional[float] = None
    autoExit: Optional[bool] = None
    webhookEnabled: Optional[bool] = None
    webhookUrl: Optional[str] = None
    webhookBuyMsg: Optional[str] = None
    webhookSellMsg: Optional[str] = None
    exchange: Optional[str] = None
    hlTestnet: Optional[bool] = None
    futuresLeverage: Optional[int] = None
    futLongBufferPct: Optional[float] = None
    futShortBufferPct: Optional[float] = None
    futPendingTimeoutSec: Optional[int] = None
    futuresTestnet: Optional[bool] = None
    limitSlippagePct: Optional[float] = None
    limitSlipEnabled: Optional[bool] = None
    maxLossPerTradeUsdt: Optional[float] = None
    straddleEnabled: Optional[bool] = None
    straddleDualSide: Optional[bool] = None
    obStraddleEnabled: Optional[bool] = None
    obStraddleMaxSymbols: Optional[int] = None
    straddleEntryPct: Optional[float] = None
    straddleTpPct: Optional[float] = None
    straddleSlPct: Optional[float] = None
    binStradEnabled: Optional[bool] = None
    binStradEntryPct: Optional[float] = None
    binStradTpPct: Optional[float] = None
    binStradSlPct: Optional[float] = None
    binStradTrailEnabled: Optional[bool] = None
    checkpointEnabled: Optional[bool] = None
    checkpointHoldSec: Optional[int] = None
    checkpointBuyPct: Optional[float] = None
    checkpointSellPct: Optional[float] = None
    liqEnabled: Optional[bool] = None
    liqRangePcts: Optional[list] = None
    binStradReconcile: Optional[bool] = None
    binStradMonitorMs: Optional[int] = None
    autoTpSlEnabled: Optional[bool] = None
    autoTrailEnabled: Optional[bool] = None
    binStradBandGuard: Optional[bool] = None
    hlLeverage: Optional[int] = None
    hlCrossMargin: Optional[bool] = None
    hlNativeTpsl: Optional[bool] = None
    hlReconcile: Optional[bool] = None
    hlReconcileSec: Optional[int] = None
    hlFastMonitorMs: Optional[int] = None
    hlStopSyncPct: Optional[float] = None
    hlSlippagePct: Optional[float] = None
    hybrid_toggle: Optional[bool] = None
    sl_percent: Optional[float] = None
    tp_percent: Optional[float] = None
    min_power_1m: Optional[float] = None
    max_power_1m: Optional[float] = None
    burst_power: Optional[float] = None
    obDeltaFilter: Optional[bool] = None
    minDeltaLong: Optional[float] = None
    minDeltaShort: Optional[float] = None
    minPwr1m: Optional[float] = None
    trailEnabled: Optional[bool] = None
    trailInitialSlPct: Optional[float] = None
    trailSecure: Optional[float] = None
    trailBE: Optional[float] = None
    trailStep: Optional[float] = None
    trailLock: Optional[float] = None
    trailCallback: Optional[float] = None


def _bot_status():
    cfg = BOT["config"]
    latest = STATE["latest"]
    positions = []
    unrealized = 0.0
    ex_map = BOT.get("exPositions") or {}
    ex_upnl_total = 0.0
    for pkey, pos in BOT["positions"].items():
        msym = pos.get("symbol", pkey)
        price = latest.get(msym, {}).get("price", pos["entryPrice"])
        sgn = 1 if pos.get("side", "long") == "long" else -1
        upnl = (price - pos["entryPrice"]) * pos["qty"] * sgn
        unrealized += upnl
        hc = (hlconv.convert_binance_to_hyperliquid(pos["base"]) or pos["base"]).upper()
        ex_upnl = ex_map.get(hc, {}).get("upnl") if not pos.get("dryRun") else None
        if ex_upnl is None and pos.get("exUpnl") is not None:
            ex_upnl = pos.get("exUpnl")
        if ex_upnl is not None:
            ex_upnl_total += ex_upnl
        positions.append({
            "symbol": msym, "posKey": pkey, "base": pos["base"], "side": pos.get("side", "long"),
            "entryPrice": pos["entryPrice"],
            "currentPrice": price, "qty": pos["qty"], "quoteSpent": pos["quoteSpent"],
            "tpPrice": pos["tpPrice"], "slPrice": pos["slPrice"], "source": pos.get("source", "signal"),
            "uPnl": upnl, "exUPnl": ex_upnl, "openedTs": pos["openedTs"],
            "liveState": pos.get("liveState"),
            "mode": "SIM" if pos.get("dryRun") else "LIVE",
        })
    straddles = [
        {"symbol": s["symbol"], "base": s["base"], "mark": s["mark"],
         "longEntry": s["longEntry"], "shortEntry": s["shortEntry"],
         "currentPrice": latest.get(sym2, {}).get("price", s["mark"]), "createdTs": s["createdTs"]}
        for sym2, s in BOT["straddles"].items()
    ]
    now = time.time()
    alerts_feeding = (now - BOT["lastSignalTs"]) < 6 and BOT["lastSignalTs"] > 0
    return {
        "config": cfg,
        "stopped": BOT["stopped"],
        "dailyPnl": BOT["dailyPnl"],
        "dailyDate": BOT["dailyDate"],
        "wins": BOT["wins"],
        "losses": BOT["losses"],
        "unrealizedPnl": unrealized,
        "exchangeUnrealizedPnl": ex_upnl_total if ex_map else None,
        "openPositions": positions,
        "pendingStraddles": straddles,
        "pendingBinStraddles": [
            {"symbol": s["symbol"], "base": s["base"], "mark": s["mark"],
             "longEntry": s["longStop"], "shortEntry": s["shortStop"],
             "currentPrice": latest.get(s["symbol"], {}).get("price", s["mark"]),
             "createdTs": s["createdTs"], "mode": "LIVE" if s.get("live") else "SIM",
             "state": s.get("state") or ("resting" if s.get("live") else "armed")}
            for s in BOT["binStraddles"].values()
        ],
        "checkpoints": [
            {"symbol": sym, "base": cp["base"], "holdSec": cp.get("holdSec", 0),
             "remainingSec": max(0, round(cp["deadline"] - time.time())),
             "avgBuy": round(sum(cp["samples"]) / len(cp["samples"]), 0) if cp["samples"] else (round(cp["lastBuy"], 0) if cp.get("lastBuy") is not None else None),
             "samples": len(cp["samples"])}
            for sym, cp in BOT["checkpoints"].items()
        ],
        "liqEnabled": BOT["config"].get("liqEnabled", False),
        "liqMeta": BOT["liqMeta"],
        "liqHist": {**BOT["liqHist"], "connected": any(BOT["liqHist"]["sources"].values())},
        "liquidations": sorted(
            [{"symbol": sym, "base": sym[: -len(QUOTE)] if sym.endswith(QUOTE) else sym,
              "price": r["price"], "up": r["up"], "down": r["down"],
              "signal": r["signal"], "sources": r.get("sources", 0),
              "ageSec": round(time.time() - r["ts"])}
             for sym, r in BOT["liq"].items() if r.get("signal")],
            key=lambda x: min(([lv["pct"] for lv in x["up"]] + [lv["pct"] for lv in x["down"]]) or [999]),
        ),
        "binWs": {
            "connected": BOT["binWs"].get("connected", False),
            "lastEventTs": BOT["binWs"].get("lastEventTs", 0.0),
            "reconnects": BOT["binWs"].get("reconnects", 0),
            "source": "ws" if BOT["binWs"].get("connected") else "rest",
        },
        "autoTpSl": {
            "enabled": BOT["config"].get("autoTpSlEnabled", False),
            "protected": len(BOT["autoTpSl"]),
        },
        "autoTrail": {
            "enabled": BOT["config"].get("autoTrailEnabled", False),
            "managed": len(BOT["autoTrail"]),
        },
        "pendingFutures": [
            {"symbol": p["symbol"], "base": p["base"], "side": p["side"], "limitPrice": p["limitPrice"],
             "posKey": p["posKey"], "ageSec": max(0, int(time.time() - p["createdTs"])), "mode": "SIM" if p["dryRun"] else "LIVE"}
            for p in BOT["pendingFutures"].values()
        ],
        "journal": list(BOT["journal"])[:100],
        "keysConfigured": bool(BINANCE_API_KEY and BINANCE_API_SECRET),
        "hlKeyConfigured": bool(os.environ.get("HYPERLIQUID_PRIVATE_KEY")),
        "hlAddress": os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", ""),
        "tradeBase": BINANCE_TRADE_BASE_URL,
        "alertsFeeding": alerts_feeding,
        "lastSignalAgo": round(now - BOT["lastSignalTs"], 1) if BOT["lastSignalTs"] else None,
        "active": bool(cfg["enabled"] and not BOT["stopped"] and alerts_feeding),
        "futuresMode": ("hedge" if _FAPI["mode"] else "one-way") if _FAPI["mode"] is not None else None,
        "futuresBase": _fapi_base(),
    }


@api_router.get("/bot/status")
async def bot_status():
    return _bot_status()


_ZONES_CACHE = {"ts": 0.0, "data": None}
_LN_ZONE = 0.0049875415  # ln(1.005) -> ~0.5% relative price buckets


@api_router.get("/bot/liq-zones")
async def bot_liq_zones():
    """Diary Dashboard: biggest recorded liquidation ZONES per coin (from db.liquidations).
    Groups realised liquidations into ~0.5% price buckets, summed by $. Cached ~20s."""
    now = time.time()
    if _ZONES_CACHE["data"] is not None and (now - _ZONES_CACHE["ts"]) < 20.0:
        return _ZONES_CACHE["data"]
    coins = []
    try:
        pipeline = [
            {"$match": {"usd": {"$gt": 0}, "price": {"$gt": 0}}},
            {"$group": {
                "_id": {"coin": "$coin", "b": {"$floor": {"$divide": [{"$ln": "$price"}, _LN_ZONE]}}},
                "total": {"$sum": "$usd"}, "hits": {"$sum": 1},
                "bigHits": {"$sum": {"$cond": [{"$gte": ["$usd", HIST_BIG_USD]}, 1, 0]}},
                "longUsd": {"$sum": {"$cond": [{"$eq": ["$side", "long"]}, "$usd", 0]}},
                "shortUsd": {"$sum": {"$cond": [{"$eq": ["$side", "short"]}, "$usd", 0]}},
                "price": {"$avg": "$price"}, "lastTs": {"$max": "$ts"},
            }},
            {"$sort": {"total": -1}},
            {"$group": {
                "_id": "$_id.coin", "coinTotal": {"$sum": "$total"},
                "zones": {"$push": {"price": "$price", "total": "$total", "hits": "$hits",
                                    "bigHits": "$bigHits", "longUsd": "$longUsd",
                                    "shortUsd": "$shortUsd", "lastTs": "$lastTs"}},
            }},
            {"$sort": {"coinTotal": -1}},
            {"$limit": 30},
        ]
        async for r in db.liquidations.aggregate(pipeline):
            zones = []
            for z in r["zones"][:3]:
                zones.append({
                    "price": _fmt_px(z["price"]), "total": z["total"], "hits": z["hits"],
                    "bigHits": z["bigHits"], "magnet": z["bigHits"] >= 3,
                    "longUsd": z["longUsd"], "shortUsd": z["shortUsd"],
                    "ageSec": round(now - z["lastTs"]),
                })
            coins.append({"coin": r["_id"], "coinTotal": r["coinTotal"], "zones": zones})
    except Exception as e:  # noqa: BLE001
        logger.warning("liq-zones: %s", e)
    out = {"total": BOT["liqHist"]["total"], "sources": BOT["liqHist"]["sources"], "coins": coins}
    _ZONES_CACHE["ts"] = now
    _ZONES_CACHE["data"] = out
    return out



@api_router.post("/bot/config")
async def bot_config(update: BotConfigUpdate):
    cfg = BOT["config"]
    data = update.model_dump(exclude_none=True)
    # basic clamps
    if "slPct" in data:
        data["slPct"] = max(0.00000001, min(1.0, data["slPct"]))
    if "tpPct" in data:
        data["tpPct"] = max(0.1, min(100.0, data["tpPct"]))
    if "maxPositionUsdt" in data:
        data["maxPositionUsdt"] = max(1.0, min(100000.0, data["maxPositionUsdt"]))
    if "dailyLossLimit" in data:
        data["dailyLossLimit"] = max(0.5, min(100000.0, data["dailyLossLimit"]))
    if "streak" in data:
        data["streak"] = max(1, min(20, int(data["streak"])))
    if "maxOpenPositions" in data:
        data["maxOpenPositions"] = max(1, min(50, int(data["maxOpenPositions"])))
    if "cooldownSec" in data:
        data["cooldownSec"] = max(0, min(3600, int(data["cooldownSec"])))
    if "minVolumeUsd" in data:
        data["minVolumeUsd"] = max(0.0, float(data["minVolumeUsd"]))
    if "exchange" in data and data["exchange"] not in ("binance", "binance_futures", "hyperliquid"):
        data.pop("exchange")
    if "maxVolumeUsd" in data:
        data["maxVolumeUsd"] = max(0.0, float(data["maxVolumeUsd"]))
    if "tradeAmtMin" in data:
        data["tradeAmtMin"] = max(1_000.0, min(100_000_000.0, float(data["tradeAmtMin"])))
    if "tradeAmtMax" in data:
        data["tradeAmtMax"] = max(1_000.0, min(100_000_000.0, float(data["tradeAmtMax"])))
    if "maxLossPerTradeUsdt" in data:
        data["maxLossPerTradeUsdt"] = max(0.0, float(data["maxLossPerTradeUsdt"]))
    for _bk in ("futLongBufferPct", "futShortBufferPct"):
        if _bk in data:
            _v = float(data[_bk])
            data[_bk] = 0.0 if _v <= 0 else max(0.00000001, min(5.0, _v))
    if "futPendingTimeoutSec" in data:
        data["futPendingTimeoutSec"] = max(1, min(300, int(float(data["futPendingTimeoutSec"]))))
    if "limitSlippagePct" in data:
        data["limitSlippagePct"] = max(0.001, min(5.0, float(data["limitSlippagePct"])))
    if "checkpointHoldSec" in data:
        data["checkpointHoldSec"] = max(1, min(43200, int(float(data["checkpointHoldSec"]))))
    if "checkpointBuyPct" in data:
        data["checkpointBuyPct"] = max(50.0, min(99.0, float(data["checkpointBuyPct"])))
    if "checkpointSellPct" in data:
        data["checkpointSellPct"] = max(50.0, min(99.0, float(data["checkpointSellPct"])))
    if "liqRangePcts" in data:
        allowed = {0.1, 0.3, 0.6, 0.9, 1.0, 3.0, 6.0, 9.0, 12.0, 15.0}
        vals = sorted({float(x) for x in (data["liqRangePcts"] or []) if float(x) in allowed})
        data["liqRangePcts"] = vals or [1.0]
    if "obStraddleMaxSymbols" in data:
        data["obStraddleMaxSymbols"] = max(1, min(50, int(float(data["obStraddleMaxSymbols"]))))
    if "straddleEntryPct" in data:
        data["straddleEntryPct"] = max(0.000001, min(5.0, float(data["straddleEntryPct"])))
    if "straddleTpPct" in data:
        data["straddleTpPct"] = max(0.01, min(10.0, float(data["straddleTpPct"])))
    if "straddleSlPct" in data:
        data["straddleSlPct"] = max(0.0001, min(5.0, float(data["straddleSlPct"])))
    if "binStradEntryPct" in data:
        data["binStradEntryPct"] = max(0.000001, min(5.0, float(data["binStradEntryPct"])))
    if "binStradTpPct" in data:
        data["binStradTpPct"] = max(0.01, min(10.0, float(data["binStradTpPct"])))
    if "binStradSlPct" in data:
        data["binStradSlPct"] = max(0.0001, min(5.0, float(data["binStradSlPct"])))
    if "binStradMonitorMs" in data:
        data["binStradMonitorMs"] = max(200, min(5000, int(data["binStradMonitorMs"])))
    if "hlLeverage" in data:
        data["hlLeverage"] = max(1, min(50, int(data["hlLeverage"])))
    if "futuresLeverage" in data:
        data["futuresLeverage"] = max(1, min(125, int(data["futuresLeverage"])))
    if "hlSlippagePct" in data:
        data["hlSlippagePct"] = max(0.0, min(5.0, float(data["hlSlippagePct"])))
    if "hlReconcileSec" in data:
        data["hlReconcileSec"] = max(5, min(300, int(data["hlReconcileSec"])))
    if "hlFastMonitorMs" in data:
        data["hlFastMonitorMs"] = max(200, min(5000, int(data["hlFastMonitorMs"])))
    if "hlStopSyncPct" in data:
        data["hlStopSyncPct"] = max(0.01, min(2.0, float(data["hlStopSyncPct"])))
    for k, lo, hi in (("sl_percent", 0.3, 1.5), ("tp_percent", 0.8, 4.0),
                      ("min_power_1m", 0.4, 1.0), ("max_power_1m", 1.2, 2.5),
                      ("burst_power", 0.03, 0.15)):
        if k in data:
            data[k] = max(lo, min(hi, float(data[k])))
    for k, lo, hi in (("minDeltaLong", 0.1, 100.0), ("minDeltaShort", 0.1, 100.0), ("minPwr1m", 0.0, 5.0),
                      ("trailInitialSlPct", 0.05, 5.0), ("trailSecure", 0.05, 5.0), ("trailBE", 0.0, 2.0),
                      ("trailStep", 0.05, 5.0), ("trailLock", 0.0, 100.0), ("trailCallback", 0.05, 5.0)):
        if k in data:
            data[k] = max(lo, min(hi, float(data[k])))
    if data.get("enabled"):
        BOT["stopped"] = False  # re-enabling clears the halt
    cfg.update(data)
    await save_bot_config()
    if "enabled" in data:
        jlog("power", message=f"Bot {'STARTED' if data['enabled'] else 'STOPPED'}",
             mode="SIM" if cfg["dryRun"] else "LIVE")
    return _bot_status()


class SignalIn(BaseModel):
    symbol: str
    side: str
    price: float
    volume: Optional[float] = 0.0
    tradeVol: Optional[float] = 0.0


class SignalBatch(BaseModel):
    events: list[SignalIn]


@api_router.post("/bot/signal")
async def bot_signal(batch: SignalBatch):
    now = time.time()
    BOT["lastSignalTs"] = now
    fired = 0
    for e in batch.events[:200]:
        if e.side in ("buy", "sell") and e.price > 0:
            await handle_signal(app.state.http, e.symbol.upper(), e.side, e.price, now, e.volume or 0.0, e.tradeVol or 0.0)
            fired += 1
    return {"ok": True, "received": fired, "openPositions": len(BOT["positions"]), "active": bool(BOT["config"]["enabled"] and not BOT["stopped"])}


@api_router.post("/bot/close-all")
async def bot_close_all():
    latest = STATE["latest"]
    closed = 0
    for pkey in list(BOT["positions"].keys()):
        pos = BOT["positions"][pkey]
        price = latest.get(pos.get("symbol", pkey), {}).get("price", pos["entryPrice"])
        await _close_position(app.state.http, pkey, price, "manual-close")
        closed += 1
    straddle_n = len(BOT["straddles"])
    BOT["straddles"].clear()
    bin_n = len(BOT["binStraddles"])
    for sym, s in list(BOT["binStraddles"].items()):
        if s.get("live"):
            for oid in (s.get("longOid"), s.get("shortOid"), s.get("longTpOid"),
                        s.get("longSlOid"), s.get("shortTpOid"), s.get("shortSlOid")):
                if oid:
                    try:
                        await _fapi_algo_cancel(app.state.http, sym, oid)
                    except Exception:  # noqa: BLE001
                        pass
    BOT["binStraddles"].clear()
    cp_n = len(BOT["checkpoints"])
    BOT["checkpoints"].clear()
    jlog("kill_switch", message=f"Manually closed {closed} position(s) · cancelled {straddle_n} straddle(s) · {bin_n} Binance native straddle(s) · {cp_n} checkpoint(s)")
    return _bot_status()


@api_router.get("/futures/diagnose")
async def futures_diagnose():
    """Report Binance USD-M Futures connectivity: detected position mode (one-way vs hedge),
    the base URL in use, and current open futures positions. Read-only — no orders."""
    out = {"base": _fapi_base(), "testnet": BOT["config"].get("futuresTestnet", False),
           "keyConfigured": bool(BINANCE_API_KEY and BINANCE_API_SECRET),
           "defaultLeverage": BOT["config"].get("futuresLeverage", 3)}
    try:
        hedge = await fapi_position_mode(app.state.http, force=True)
        out["positionMode"] = "hedge" if hedge else "one-way"
        out["hedgeMode"] = hedge
    except Exception as e:  # noqa: BLE001
        out["positionMode"] = None
        out["error"] = str(e)[:200]
    try:
        out["openPositions"] = await _fapi_positions(app.state.http)
    except Exception as e:  # noqa: BLE001
        out["openPositions"] = []
        out.setdefault("error", str(e)[:200])
    return out



@api_router.post("/bot/sync-stops")
async def bot_sync_stops():
    """Re-arm exchange-side protection: for every LIVE Hyperliquid position, cancel any
    stale native stops and place a single fresh reduce-only SL trigger at the position's
    current stop price. Guarantees exactly one native SL per open position."""
    cfg = BOT["config"]
    synced, skipped = 0, 0
    if cfg["dryRun"] or cfg.get("exchange") != "hyperliquid":
        jlog("kill_switch", message="Sync stops skipped — bot is in SIM or not on Hyperliquid")
        return {**_bot_status(), "synced": 0, "skipped": 0}
    for sym in list(BOT["positions"].keys()):
        pos = BOT["positions"][sym]
        if pos.get("dryRun"):
            skipped += 1
            continue
        stop = pos.get("slPrice")
        if not stop or stop <= 0:
            skipped += 1
            continue
        # _hl_sync_stop cancels stale triggers (cancel-replace) then places one SL at `stop`
        await _hl_sync_stop(pos, sym, stop)
        synced += 1
    jlog("kill_switch", message=f"Synced native stops on {synced} position(s) · skipped {skipped}", live=True)
    return {**_bot_status(), "synced": synced, "skipped": skipped}



@api_router.post("/bot/reset-daily")
async def bot_reset_daily():
    BOT["dailyPnl"] = 0.0
    BOT["wins"] = 0
    BOT["losses"] = 0
    BOT["stopped"] = False
    jlog("daily_reset", message="Manual daily reset")
    return _bot_status()


@api_router.post("/bot/test-webhook")
async def bot_test_webhook():
    price = STATE["latest"].get("BTCUSDT", {}).get("price", 0) or 0
    await send_webhook("buy", "BTCUSDT", price)
    return _bot_status()


@api_router.get("/hyperliquid/account")
async def hyperliquid_account():
    """Read-only Hyperliquid account state for the configured address (no private key needed)."""
    addr = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "")
    net = os.environ.get("HYPERLIQUID_NETWORK", "mainnet").lower()
    if not addr:
        raise HTTPException(400, "HYPERLIQUID_ACCOUNT_ADDRESS not configured")
    try:
        from hyperliquid.info import Info
        from hyperliquid.utils import constants
        base = constants.MAINNET_API_URL if net == "mainnet" else constants.TESTNET_API_URL
        info = Info(base, skip_ws=True)
        state = await asyncio.to_thread(info.user_state, addr)
        ms = state.get("marginSummary", {})
        positions = [
            {"coin": p["position"]["coin"], "szi": p["position"]["szi"],
             "entryPx": p["position"].get("entryPx"), "unrealizedPnl": p["position"].get("unrealizedPnl")}
            for p in state.get("assetPositions", [])
        ]
        return {
            "address": addr, "network": net,
            "accountValue": float(ms.get("accountValue", 0) or 0),
            "withdrawable": float(state.get("withdrawable", 0) or 0),
            "positions": positions,
            "keyConfigured": bool(os.environ.get("HYPERLIQUID_PRIVATE_KEY")),
        }
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Hyperliquid info failed: {e}")


@api_router.get("/hybrid/orderbook")
async def hybrid_orderbook(symbol: str = Query("BTCUSDT")):
    bw, sw = await _orderbook_delta(app.state.http, symbol)
    return {"symbol": symbol, "buyWall": bw, "sellWall": sw,
            "deltaLong": (bw / sw if sw else 0.0), "deltaShort": (sw / bw if bw else 0.0)}


@api_router.get("/hybrid")
async def hybrid_status():
    cfg = BOT["config"]
    return {
        "config": {k: cfg.get(k) for k in ("hybrid_toggle", "sl_percent", "tp_percent",
                                           "min_power_1m", "max_power_1m", "burst_power",
                                           "obDeltaFilter", "minDeltaLong", "minDeltaShort", "minPwr1m",
                                           "trailEnabled", "trailInitialSlPct", "trailSecure", "trailBE",
                                           "trailStep", "trailLock", "trailCallback")},
        "rows": HYBRID_STATE["rows"],
        "normalAvg": hybrid.NORMAL_AVG,
    }


@api_router.get("/hyperliquid/resolve")
async def hyperliquid_resolve(symbols: str = Query("BTCUSDT,ETHUSDT,SOLUSDT")):
    """Show exactly which Hyperliquid coin each Binance symbol maps to (base only, no USDT).
    Returns None for coins not listed on Hyperliquid perps."""
    await _ensure_hl_ready()
    out = {}
    for s in [x.strip() for x in symbols.split(",") if x.strip()]:
        out[s] = hlconv.convert_binance_to_hyperliquid(s)
    return {"coinsLoaded": len(hlconv.hl_coins()), "resolved": out}


@api_router.get("/hyperliquid/diagnose")
async def hyperliquid_diagnose():
    """Diagnose the 'User or API Wallet' error: derive the wallet from the secret, compare to
    the configured main account, and report which address actually holds a funded HL account."""
    import eth_account
    key = os.environ.get("HYPERLIQUID_PRIVATE_KEY", "") or os.environ.get("HYPERLIQUID_SECRET_KEY", "")
    main = os.environ.get("HYPERLIQUID_ACCOUNT_ADDRESS", "") or os.environ.get("HYPERLIQUID_MAIN_WALLET", "")
    net = "testnet" if BOT["config"].get("hlTestnet") else "mainnet"
    out = {"network": net, "mainWallet": main, "secretConfigured": bool(key)}
    if not key:
        return {**out, "error": "no secret configured"}
    derived = eth_account.Account.from_key(key).address
    out["apiWalletDerivedFromSecret"] = derived
    out["mainEqualsApiWallet"] = derived.lower() == (main or "").lower()
    try:
        from hyperliquid.info import Info
        from hyperliquid.utils import constants
        base = constants.MAINNET_API_URL if net == "mainnet" else constants.TESTNET_API_URL
        info = await asyncio.to_thread(Info, base, True)
        for label, a in [("mainWallet", main), ("apiWallet", derived)]:
            try:
                st = await asyncio.to_thread(info.user_state, a)
                out[f"{label}_accountValue"] = float(st.get("marginSummary", {}).get("accountValue", 0) or 0)
            except Exception as e:  # noqa: BLE001
                out[f"{label}_accountValue"] = f"error: {str(e)[:80]}"
    except Exception as e:  # noqa: BLE001
        out["infoError"] = str(e)[:120]
    if out["mainEqualsApiWallet"]:
        out["hint"] = ("account_address equals the wallet derived from your secret. If 0x8117… is an "
                       "API/agent wallet, set HYPERLIQUID_ACCOUNT_ADDRESS to your MAIN funded wallet "
                       "(the one that approved this agent). If 0x8117… IS your main wallet, just deposit USDC into it.")
    else:
        out["hint"] = "Main wallet differs from the API wallet (correct agent setup). Ensure the agent is approved and the main wallet is funded."
    return out



# ----------------------------- Market overview (external APIs) -----------------------------
_MO_CACHE = {"ts": 0.0, "data": None}


async def _coinbase(http, sym):
    r = await http.get(f"https://api.coinbase.com/v2/prices/{sym}/spot", timeout=8)
    return float(r.json()["data"]["amount"])


async def market_overview(http: httpx.AsyncClient):
    sources = {}
    out = {"btc": None, "eth": None, "sol": None, "totalMarketCap": None,
           "totalVolume24h": None, "btcDominance": None, "ethGasGwei": None,
           "btcTxCount24h": None, "btcHashRate": None, "btcBlockHeight": None,
           "activeCryptos": None}

    async def cb():
        try:
            btc, eth, sol = await asyncio.gather(
                _coinbase(http, "BTC-USD"), _coinbase(http, "ETH-USD"), _coinbase(http, "SOL-USD"))
            out["btc"], out["eth"], out["sol"] = btc, eth, sol
            sources["coinbase"] = "ok"
        except Exception as e:  # noqa: BLE001
            sources["coinbase"] = f"error: {e}"

    async def bc():
        try:
            url = "https://api.blockchain.info/stats?cors=true"
            if BLOCKCHAIN_API_KEY:
                url += f"&key={BLOCKCHAIN_API_KEY}"
            r = await http.get(url, timeout=8)
            d = r.json()
            out["btcTxCount24h"] = int(d.get("n_tx", 0))
            out["btcHashRate"] = float(d.get("hash_rate", 0))
            out["btcBlockHeight"] = int(d.get("n_blocks_total", 0)) or None
            sources["blockchain.com"] = "ok"
        except Exception as e:  # noqa: BLE001
            sources["blockchain.com"] = f"error: {e}"

    async def cg():
        try:
            headers = {}
            if COINGECKO_API_KEY:
                headers["x-cg-demo-api-key"] = COINGECKO_API_KEY
            r = await http.get("https://api.coingecko.com/api/v3/global", headers=headers, timeout=8)
            if r.status_code == 429:
                sources["coingecko"] = "rate limited (add COINGECKO_API_KEY for higher limits)"
                return
            r.raise_for_status()
            d = r.json()["data"]
            out["totalMarketCap"] = d["total_market_cap"]["usd"]
            out["totalVolume24h"] = d["total_volume"]["usd"]
            out["btcDominance"] = d["market_cap_percentage"]["btc"]
            out["activeCryptos"] = d["active_cryptocurrencies"]
            sources["coingecko"] = "ok"
        except Exception as e:  # noqa: BLE001
            sources["coingecko"] = f"error: {e}"

    async def cmc():
        if not COINMARKETCAP_API_KEY:
            sources["coinmarketcap"] = "no api key"
            return
        try:
            r = await http.get(
                "https://pro-api.coinmarketcap.com/v1/global-metrics/quotes/latest",
                headers={"X-CMC_PRO_API_KEY": COINMARKETCAP_API_KEY}, timeout=8)
            d = r.json()["data"]
            if out["totalMarketCap"] is None:
                out["totalMarketCap"] = d["quote"]["USD"]["total_market_cap"]
                out["totalVolume24h"] = d["quote"]["USD"]["total_volume_24h"]
                out["btcDominance"] = d["btc_dominance"]
                out["activeCryptos"] = d["active_cryptocurrencies"]
            sources["coinmarketcap"] = "ok"
        except Exception as e:  # noqa: BLE001
            sources["coinmarketcap"] = f"error: {e}"

    async def eth_gas():
        if not ETHERSCAN_API_KEY:
            sources["etherscan"] = "no api key"
            return
        try:
            r = await http.get(
                f"https://api.etherscan.io/v2/api?chainid=1&module=gastracker&action=gasoracle&apikey={ETHERSCAN_API_KEY}",
                timeout=8)
            d = r.json()
            if d.get("status") == "1":
                out["ethGasGwei"] = float(d["result"]["ProposeGasPrice"])
                sources["etherscan"] = "ok"
            else:
                sources["etherscan"] = f"error: {d.get('message') or d.get('result')}"
        except Exception as e:  # noqa: BLE001
            sources["etherscan"] = f"error: {e}"

    await asyncio.gather(cb(), bc(), cg(), cmc(), eth_gas())
    return {"metrics": out, "sources": sources}


@api_router.get("/market-overview")
async def get_market_overview():
    now = time.time()
    if _MO_CACHE["data"] and now - _MO_CACHE["ts"] < 30:
        return _MO_CACHE["data"]
    data = await market_overview(app.state.http)
    _MO_CACHE["data"] = data
    _MO_CACHE["ts"] = now
    return data


# ----------------------------- lifecycle -----------------------------
app.include_router(api_router)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
async def startup():
    app.state.http = httpx.AsyncClient(headers={"User-Agent": "token-scanner/1.0"})
    APP_STATE["loop"] = asyncio.get_running_loop()
    BOT["fillEvent"] = asyncio.Event()  # set by the userFills ws thread to wake the monitor
    try:
        await load_bot_config()
    except Exception as e:  # noqa: BLE001
        logger.error("bot config load failed: %s", e)
    try:
        await _fapi_sync_time(app.state.http)  # sync Binance server clock (fixes -1021)
    except Exception as e:  # noqa: BLE001
        logger.warning("fapi time sync skipped: %s", e)
    app.state.poller = asyncio.create_task(poll_binance(app.state.http))
    app.state.monitor = asyncio.create_task(fast_position_monitor())
    app.state.bin_monitor = asyncio.create_task(bin_fast_monitor())
    app.state.bin_ws = asyncio.create_task(bin_ws_monitor())
    app.state.auto_tpsl = asyncio.create_task(auto_tpsl_monitor())
    app.state.liq_mon = asyncio.create_task(liquidation_monitor())
    try:
        await db.liquidations.create_index([("coin", 1), ("price", 1)])
        await db.liquidations.create_index([("ts", 1)])
    except Exception as e:  # noqa: BLE001
        logger.warning("liquidations index: %s", e)
    app.state.liq_hist = asyncio.create_task(liq_history_ws())
    logger.info("scanner started, source=%s quote=%s", BINANCE_BASE, QUOTE)


@app.on_event("shutdown")
async def shutdown():
    for name in ("poller", "monitor"):
        task = getattr(app.state, name, None)
        if task:
            task.cancel()
    http = getattr(app.state, "http", None)
    if http:
        await http.aclose()
    client.close()
