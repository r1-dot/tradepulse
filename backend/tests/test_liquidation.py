"""Liquidation levels (Coinglass) — pure signal logic: nearest cluster above/below within the
search window; nearest side wins (upper->long, lower->short). Coinglass 'intensity' is a model
value (not USD). No network — tests the parser only."""
import server


def test_nearest_sides_and_distance():
    pts = [[90, 2, 25, "h1"], [110, 7, 10, "h2"], [130, 4, 20, "h1"]]
    r = server._liq_compute(100.0, pts, 50.0)
    assert r["above"]["price"] == 110 and abs(r["above"]["distPct"] - 10.0) < 1e-9
    assert r["below"]["price"] == 90 and abs(r["below"]["distPct"] - 10.0) < 1e-9
    assert r["above"]["lev"] == 10 and r["below"]["lev"] == 25


def test_upper_nearer_is_long():
    # upper 0.3% away, lower 1% away -> price pulled up -> LONG
    pts = [[100.3, 50, 10, "h2"], [99.0, 10, 10, "h2"]]
    r = server._liq_compute(100.0, pts, 3.0)
    assert r["signal"] == "long"


def test_lower_nearer_is_short():
    pts = [[101.0, 50, 10, "h2"], [99.7, 10, 10, "h2"]]
    r = server._liq_compute(100.0, pts, 3.0)
    assert r["signal"] == "short"


def test_window_filters_out_far_levels():
    # both levels are outside a tight 0.3% window -> nothing qualifies
    pts = [[101.0, 50, 10, "h2"], [99.0, 10, 10, "h2"]]
    r = server._liq_compute(100.0, pts, 0.3)
    assert r["above"] is None and r["below"] is None and r["signal"] is None


def test_one_sided_level():
    pts = [[100.5, 50, 10, "h2"]]  # only an upper level within window
    r = server._liq_compute(100.0, pts, 3.0)
    assert r["signal"] == "long" and r["below"] is None


def test_empty_or_no_price():
    assert server._liq_compute(0, [[1, 2]], 1.0) is None
    assert server._liq_compute(100.0, [], 1.0) is None


def test_config_toggle_and_pct_clamp(monkeypatch):
    async def _noop():
        return None
    monkeypatch.setattr(server, "save_bot_config", _noop)
    import asyncio
    asyncio.run(server.bot_config(server.BotConfigUpdate(liqEnabled=True, liqRangePcts=[0.3, 1, 999, 7])))
    assert server.BOT["config"]["liqEnabled"] is True
    # 999 and 7 are not in the allowed set -> dropped; sorted unique kept
    assert server.BOT["config"]["liqRangePcts"] == [0.3, 1.0]
    asyncio.run(server.bot_config(server.BotConfigUpdate(liqRangePcts=[])))
    assert server.BOT["config"]["liqRangePcts"] == [1.0]  # empty -> default
