"""PREDICTED Liquidation Map — estimates where leveraged positions WILL be liquidated BEFORE it
happens, from FREE public futures data of 5 exchanges (Binance, Bybit, Gate.io, Bitget, BingX).

For each coin we pull Open Interest, Long/Short account ratio, mark price, funding rate, top-trader
ratio and taker buy/sell (where each exchange exposes it), distribute OI across leverage tiers using
a realistic NON-equal base distribution, tilt it by funding / top-trader / taker signals, and map
each tier's liquidation distance (= 100%/leverage) onto the selected % price levels. NOT order-book
walls, NOT realised liquidations (!forceOrder) — that stream is only used to build the History Diary.
"""
import asyncio

# Realistic leverage mix (NOT equal): most traders sit at 10x-25x.
LEV_TIERS = [5, 10, 25, 50, 75, 100]
BASE_DIST = {5: 0.10, 10: 0.25, 25: 0.30, 50: 0.20, 75: 0.10, 100: 0.05}
_HIGH = (50, 75, 100)
FUNDING_HOT = 0.0005  # +/-0.05% funding => over-leveraged side


def _f(x, d=None):
    try:
        return float(x)
    except Exception:  # noqa: BLE001
        return d


async def _get(http, url, params=None):
    r = await http.get(url, params=params, timeout=6)
    return r.json()


# ---------- per-exchange FREE futures-data fetchers -> normalized dict ----------

async def fetch_binance(http, base):
    sym = f"{base}USDT"
    B = "https://www.binance.com"  # geo-friendly proxy for /fapi + /futures/data
    oi, prem, gls, tls, tk = await asyncio.gather(
        _get(http, f"{B}/fapi/v1/openInterest", {"symbol": sym}),
        _get(http, f"{B}/fapi/v1/premiumIndex", {"symbol": sym}),
        _get(http, f"{B}/futures/data/globalLongShortAccountRatio", {"symbol": sym, "period": "5m", "limit": 1}),
        _get(http, f"{B}/futures/data/topLongShortAccountRatio", {"symbol": sym, "period": "5m", "limit": 1}),
        _get(http, f"{B}/futures/data/takerlongshortRatio", {"symbol": sym, "period": "5m", "limit": 1}),
        return_exceptions=True,
    )
    price = _f((prem or {}).get("markPrice")) if isinstance(prem, dict) else None
    oiq = _f((oi or {}).get("openInterest")) if isinstance(oi, dict) else None
    if not price or not oiq:
        return None
    g = gls[0] if isinstance(gls, list) and gls else {}
    t = tls[0] if isinstance(tls, list) and tls else {}
    k = tk[0] if isinstance(tk, list) and tk else {}
    return {
        "exchange": "binance", "price": price, "oi_usd": oiq * price,
        "long_pct": _f(g.get("longAccount")), "short_pct": _f(g.get("shortAccount")),
        "funding": _f((prem or {}).get("lastFundingRate"), 0.0),
        "top_long_pct": _f(t.get("longAccount")), "top_short_pct": _f(t.get("shortAccount")),
        "taker_buy": _f(k.get("buyVol")), "taker_sell": _f(k.get("sellVol")),
    }


async def fetch_bybit(http, base):
    sym = f"{base}USDT"
    tk, ratio = await asyncio.gather(
        _get(http, "https://api.bybit.com/v5/market/tickers", {"category": "linear", "symbol": sym}),
        _get(http, "https://api.bybit.com/v5/market/account-ratio", {"category": "linear", "symbol": sym, "period": "5min", "limit": 1}),
        return_exceptions=True,
    )
    row = (((tk or {}).get("result") or {}).get("list") or [{}])[0] if isinstance(tk, dict) else {}
    price = _f(row.get("markPrice") or row.get("lastPrice"))
    oiq = _f(row.get("openInterest"))
    if not price or not oiq:
        return None
    r = (((ratio or {}).get("result") or {}).get("list") or [{}])[0] if isinstance(ratio, dict) else {}
    return {
        "exchange": "bybit", "price": price, "oi_usd": oiq * price,
        "long_pct": _f(r.get("buyRatio")), "short_pct": _f(r.get("sellRatio")),
        "funding": _f(row.get("fundingRate"), 0.0),
        "top_long_pct": None, "top_short_pct": None, "taker_buy": None, "taker_sell": None,
    }


async def fetch_gate(http, base):
    c = f"{base}_USDT"
    stats, contract = await asyncio.gather(
        _get(http, "https://api.gateio.ws/api/v4/futures/usdt/contract_stats", {"contract": c, "limit": 1, "interval": "5m"}),
        _get(http, f"https://api.gateio.ws/api/v4/futures/usdt/contracts/{c}"),
        return_exceptions=True,
    )
    s = stats[0] if isinstance(stats, list) and stats else {}
    price = _f(s.get("mark_price"))
    oi_usd = _f(s.get("open_interest_usd"))
    if not price or not oi_usd:
        return None
    lsr = _f(s.get("lsr_account"))          # long/short account ratio
    tlsr = _f(s.get("top_lsr_account"))     # top trader long/short ratio
    taker = _f(s.get("lsr_taker"))          # taker buy/sell ratio
    funding = _f((contract or {}).get("funding_rate") or (contract or {}).get("funding_rate_indicative"), 0.0) if isinstance(contract, dict) else 0.0
    lp = (lsr / (1 + lsr)) if lsr else None
    tlp = (tlsr / (1 + tlsr)) if tlsr else None
    return {
        "exchange": "gate", "price": price, "oi_usd": oi_usd,
        "long_pct": lp, "short_pct": (1 - lp) if lp is not None else None,
        "funding": funding,
        "top_long_pct": tlp, "top_short_pct": (1 - tlp) if tlp is not None else None,
        "taker_buy": taker, "taker_sell": 1.0 if taker else None,
    }


async def fetch_bitget(http, base):
    sym = f"{base}USDT"
    tk = await _get(http, "https://api.bitget.com/api/v2/mix/market/ticker", {"symbol": sym, "productType": "usdt-futures"})
    row = ((tk or {}).get("data") or [{}])[0] if isinstance(tk, dict) else {}
    price = _f(row.get("lastPr") or row.get("indexPrice"))
    oiq = _f(row.get("holdingAmount"))
    if not price or not oiq:
        return None
    return {
        "exchange": "bitget", "price": price, "oi_usd": oiq * price,
        "long_pct": None, "short_pct": None, "funding": _f(row.get("fundingRate"), 0.0),
        "top_long_pct": None, "top_short_pct": None, "taker_buy": None, "taker_sell": None,
    }


async def fetch_bingx(http, base):
    sym = f"{base}-USDT"
    oi, prem = await asyncio.gather(
        _get(http, "https://open-api.bingx.com/openApi/swap/v2/quote/openInterest", {"symbol": sym}),
        _get(http, "https://open-api.bingx.com/openApi/swap/v2/quote/premiumIndex", {"symbol": sym}),
        return_exceptions=True,
    )
    od = (oi or {}).get("data") or {} if isinstance(oi, dict) else {}
    pd = (prem or {}).get("data") or {} if isinstance(prem, dict) else {}
    price = _f(pd.get("markPrice"))
    oi_usd = _f(od.get("openInterest"))  # BingX reports OI in USDT
    if not price or not oi_usd:
        return None
    return {
        "exchange": "bingx", "price": price, "oi_usd": oi_usd,
        "long_pct": None, "short_pct": None, "funding": _f(pd.get("lastFundingRate"), 0.0),
        "top_long_pct": None, "top_short_pct": None, "taker_buy": None, "taker_sell": None,
    }


_FETCHERS = [fetch_binance, fetch_bybit, fetch_gate, fetch_bitget, fetch_bingx]


async def fetch_all(http, base):
    """Pull futures data from all 5 exchanges in parallel; drop the ones that failed/geo-blocked."""
    res = await asyncio.gather(*[fn(http, base) for fn in _FETCHERS], return_exceptions=True)
    return [r for r in res if isinstance(r, dict)]


# ---------- pure prediction math ----------

def _tilt(side, funding, taker_ratio):
    """Adjust the base leverage distribution for one side using funding + taker signals.
    High positive funding => longs over-leveraged (heavier high-lev LONG, closer DOWN liqs).
    High negative funding => shorts over-leveraged. Aggressive taker flow boosts that side's high-lev."""
    d = dict(BASE_DIST)
    f = funding or 0.0
    if side == "long" and f >= FUNDING_HOT:
        for lv in _HIGH:
            d[lv] *= 1.0 + min(3.0, f / FUNDING_HOT) * 0.5
    elif side == "short" and f <= -FUNDING_HOT:
        for lv in _HIGH:
            d[lv] *= 1.0 + min(3.0, abs(f) / FUNDING_HOT) * 0.5
    if taker_ratio:
        if side == "long" and taker_ratio > 1.15:
            for lv in _HIGH:
                d[lv] *= 1.0 + min(2.0, taker_ratio - 1.0) * 0.3
        elif side == "short" and taker_ratio < 0.87:
            for lv in _HIGH:
                d[lv] *= 1.0 + min(2.0, (1.0 / taker_ratio) - 1.0) * 0.3
    tot = sum(d.values())
    return {lv: w / tot for lv, w in d.items()}


def _eff_split(e):
    """Long/short OI split, giving the top-trader ratio higher weight when present."""
    lp = e.get("long_pct")
    if lp is None:
        lp, sp = 0.5, 0.5
    else:
        sp = e.get("short_pct")
        if sp is None:
            sp = 1 - lp
    tlp = e.get("top_long_pct")
    if tlp is not None:
        tsp = e.get("top_short_pct")
        if tsp is None:
            tsp = 1 - tlp
        lp = 0.6 * tlp + 0.4 * lp
        sp = 0.6 * tsp + 0.4 * sp
    tot = lp + sp or 1.0
    return lp / tot, sp / tot


def _nearest_pct(dist, pcts):
    """Map a leverage liquidation distance (%) onto the nearest selected level, or None if beyond range."""
    if not pcts or dist > max(pcts):
        return None
    return min(pcts, key=lambda p: abs(p - dist))


def predict(exchanges, selected_pcts):
    """LIVE predicted-liquidation map (no history). Returns {price, up[], down[], sources} or None.
    up   = SHORT positions at risk ABOVE price. down = LONG positions at risk BELOW price."""
    pcts = sorted({float(p) for p in (selected_pcts or [1.0])})
    usable = [e for e in exchanges if e and (e.get("oi_usd") or 0) > 0 and (e.get("price") or 0) > 0]
    if not usable or not pcts:
        return None
    tot_oi = sum(e["oi_usd"] for e in usable)
    ref = sum(e["price"] * e["oi_usd"] for e in usable) / tot_oi
    up = {p: 0.0 for p in pcts}
    down = {p: 0.0 for p in pcts}
    for e in usable:
        oi = e["oi_usd"]
        f = e.get("funding")
        lp, sp = _eff_split(e)
        tb, ts = e.get("taker_buy"), e.get("taker_sell")
        tr = (tb / ts) if (tb and ts) else None
        ld, sd = _tilt("long", f, tr), _tilt("short", f, tr)
        long_oi, short_oi = oi * lp, oi * sp
        for lv in LEV_TIERS:
            dist = 100.0 / lv
            b = _nearest_pct(dist, pcts)
            if b is None:
                continue
            down[b] += long_oi * ld[lv]
            up[b] += short_oi * sd[lv]

    def _mk(side_map, direction):
        out = []
        for p in pcts:
            usd = side_map[p]
            if usd <= 0:
                continue
            price = ref * (1 + p / 100) if direction == "up" else ref * (1 - p / 100)
            out.append({"pct": p, "price": price, "usd": usd})
        return out

    return {"price": ref, "up": _mk(up, "up"), "down": _mk(down, "down"), "sources": len(usable)}
