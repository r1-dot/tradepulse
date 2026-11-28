"""Aggregated liquidation levels from 7 free public exchange order books.

No API key / account needed. For each coin we pull the live order book from
Binance, Bybit, Gate.io, Bitget, BingX, Coinbase and Crypto.com, combine every
resting bid/ask into one book, and expose the biggest BUY wall below price and
SELL wall above price (with USD size + % distance). The nearest of the two sets
the LONG/SHORT read.
"""
import asyncio
import time

# base (e.g. "BTC") -> (ts, bid_levels, ask_levels, sources)
_CACHE = {}
_TTL = 30.0


def _parse_rows(rows):
    """Normalise [[price, qty, ...], ...] (strings or numbers) -> [(price, qty)]."""
    out = []
    for r in rows or []:
        try:
            if isinstance(r, dict):
                p = float(r.get("p") or r.get("price") or r.get(0))
                q = float(r.get("s") or r.get("size") or r.get("v") or r.get("amount") or r.get(1))
            else:
                p = float(r[0]); q = float(r[1])
        except Exception:  # noqa: BLE001
            continue
        if p > 0 and q > 0:
            out.append((p, q))
    return out


async def _get_json(http, url, params=None):
    r = await http.get(url, params=params, timeout=6)
    return r.json()


async def _binance(http, base):
    d = await _get_json(http, "https://fapi.binance.com/fapi/v1/depth",
                        {"symbol": f"{base}USDT", "limit": 50})
    return _parse_rows(d.get("bids")), _parse_rows(d.get("asks"))


async def _bybit(http, base):
    d = await _get_json(http, "https://api.bybit.com/v5/market/orderbook",
                        {"category": "linear", "symbol": f"{base}USDT", "limit": 200})
    res = (d.get("result") or {})
    return _parse_rows(res.get("b")), _parse_rows(res.get("a"))


async def _gate(http, base):
    d = await _get_json(http, "https://api.gateio.ws/api/v4/spot/order_book",
                        {"currency_pair": f"{base}_USDT", "limit": 100})
    return _parse_rows(d.get("bids")), _parse_rows(d.get("asks"))


async def _bitget(http, base):
    d = await _get_json(http, "https://api.bitget.com/api/v2/spot/market/orderbook",
                        {"symbol": f"{base}USDT", "type": "step0", "limit": 150})
    data = (d.get("data") or {})
    return _parse_rows(data.get("bids")), _parse_rows(data.get("asks"))


async def _bingx(http, base):
    d = await _get_json(http, "https://open-api.bingx.com/openApi/spot/v1/market/depth",
                        {"symbol": f"{base}-USDT", "limit": 100})
    data = (d.get("data") or {})
    return _parse_rows(data.get("bids")), _parse_rows(data.get("asks"))


async def _coinbase(http, base):
    d = await _get_json(http, f"https://api.exchange.coinbase.com/products/{base}-USD/book",
                        {"level": 2})
    return _parse_rows(d.get("bids")), _parse_rows(d.get("asks"))


async def _cryptocom(http, base):
    d = await _get_json(http, "https://api.crypto.com/exchange/v1/public/get-book",
                        {"instrument_name": f"{base}_USDT", "depth": 50})
    book = ((d.get("result") or {}).get("data") or [{}])[0]
    return _parse_rows(book.get("bids")), _parse_rows(book.get("asks"))


EXCHANGES = [
    ("binance", _binance), ("bybit", _bybit), ("gate", _gate),
    ("bitget", _bitget), ("bingx", _bingx), ("coinbase", _coinbase),
    ("cryptocom", _cryptocom),
]


def _bucket(levels, last_price):
    """Merge near-identical prices (0.05% bins) across exchanges, summing USD."""
    if last_price <= 0:
        return []
    width = last_price * 0.0005
    agg = {}
    for p, q in levels:
        k = round(p / width)
        usd = p * q
        cur = agg.get(k)
        if cur:
            cur[0] += usd; cur[1] += q
        else:
            agg[k] = [usd, q, p]
    out = []
    for usd, qty, _ in agg.values():
        out.append((usd / qty, usd))  # vwap price of the bin, total USD
    return out


async def fetch_levels(http, base, last_price):
    """-> (bid_levels, ask_levels, sources). Levels = [(price, usd)], USD aggregated
    across every exchange that responded. Cached ~30s per base."""
    now = time.time()
    hit = _CACHE.get(base)
    if hit and (now - hit[0]) < _TTL:
        return hit[1], hit[2], hit[3]
    results = await asyncio.gather(*[fn(http, base) for _, fn in EXCHANGES],
                                   return_exceptions=True)
    all_bids, all_asks, sources = [], [], 0
    for res in results:
        if isinstance(res, Exception) or not isinstance(res, tuple):
            continue
        bids, asks = res
        if bids or asks:
            sources += 1
            all_bids.extend(bids); all_asks.extend(asks)
    bid_levels = _bucket(all_bids, last_price)
    ask_levels = _bucket(all_asks, last_price)
    _CACHE[base] = (now, bid_levels, ask_levels, sources)
    return bid_levels, ask_levels, sources
