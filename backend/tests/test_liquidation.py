"""Liquidation levels — aggregated order-book walls across 7 free public exchanges.
Pure logic only (no network): largest BUY wall below price + SELL wall above price within the
search window; nearest side wins (upper->long, lower->short). USD size is real (price*qty)."""
import asyncio

import server
import liq_exchanges as liqx


# ---- _liq_compute: picks the largest-USD wall per side, nearest decides the read ----

def test_picks_largest_wall_each_side():
    bids = [(99.0, 5_000), (95.0, 80_000), (90.0, 20_000)]  # 95 is the biggest buy wall
    asks = [(101.0, 3_000), (110.0, 90_000), (130.0, 40_000)]  # 110 is the biggest sell wall
    r = server._liq_compute(100.0, bids, asks, 50.0)
    assert r["above"]["price"] == "110" and abs(r["above"]["distPct"] - 10.0) < 1e-9
    assert r["below"]["price"] == "95" and abs(r["below"]["distPct"] - 5.0) < 1e-9
    assert r["above"]["usd"] == 90_000 and r["below"]["usd"] == 80_000


def test_upper_nearer_is_long():
    # biggest sell wall 0.3% up, biggest buy wall 1% down -> price pulled up -> LONG
    r = server._liq_compute(100.0, [(99.0, 50_000)], [(100.3, 50_000)], 3.0)
    assert r["signal"] == "long"


def test_lower_nearer_is_short():
    r = server._liq_compute(100.0, [(99.7, 50_000)], [(101.0, 50_000)], 3.0)
    assert r["signal"] == "short"


def test_window_filters_out_far_walls():
    r = server._liq_compute(100.0, [(99.0, 10_000)], [(101.0, 50_000)], 0.3)
    assert r["above"] is None and r["below"] is None and r["signal"] is None


def test_one_sided_level():
    r = server._liq_compute(100.0, [], [(100.5, 50_000)], 3.0)
    assert r["signal"] == "long" and r["below"] is None


def test_empty_or_no_price():
    assert server._liq_compute(0, [(1, 2)], [(3, 4)], 1.0) is None
    r = server._liq_compute(100.0, [], [], 1.0)
    assert r["above"] is None and r["below"] is None and r["signal"] is None


# ---- exchange parsing + bucketing (combines data across exchanges) ----

def test_parse_rows_handles_strings_and_dicts():
    rows = [["100.5", "2"], {"p": "99", "s": "3"}, ["bad"], [0, 5]]
    out = liqx._parse_rows(rows)
    assert (100.5, 2.0) in out and (99.0, 3.0) in out and len(out) == 2


def test_bucket_merges_near_prices_and_sums_usd():
    # three exchanges quoting ~same price -> one bucket, USD summed
    levels = [(100.00, 10), (100.02, 5), (100.01, 5)]  # within 0.05% of 100
    out = liqx._bucket(levels, 100.0)
    assert len(out) == 1
    price, usd = out[0]
    assert abs(usd - (100.00 * 10 + 100.02 * 5 + 100.01 * 5)) < 1e-6
    assert 99.9 < price < 100.1


# ---- config toggle + % clamp ----

def test_config_toggle_and_pct_clamp(monkeypatch):
    async def _noop():
        return None
    monkeypatch.setattr(server, "save_bot_config", _noop)
    asyncio.run(server.bot_config(server.BotConfigUpdate(liqEnabled=True, liqRangePcts=[0.3, 1, 999, 7])))
    assert server.BOT["config"]["liqEnabled"] is True
    assert server.BOT["config"]["liqRangePcts"] == [0.3, 1.0]
    asyncio.run(server.bot_config(server.BotConfigUpdate(liqRangePcts=[])))
    assert server.BOT["config"]["liqRangePcts"] == [1.0]
