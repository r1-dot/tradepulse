"""PREDICTED Liquidation Map — pure prediction math + history scoring (no network).
Tests the leverage-tier distribution, funding/top-trader/taker tilts, %-level mapping, the
nearest-wins LONG/SHORT signal, and the config clamp."""
import asyncio

import server
import liq_predict as lp


def _ex(**kw):
    base = {"exchange": "x", "price": 100.0, "oi_usd": 1_000_000.0, "long_pct": 0.5,
            "short_pct": 0.5, "funding": 0.0, "top_long_pct": None, "top_short_pct": None,
            "taker_buy": None, "taker_sell": None}
    base.update(kw)
    return base


# ---- base distribution is NOT equal ----

def test_base_distribution_not_equal():
    assert lp.BASE_DIST[25] > lp.BASE_DIST[5]
    assert lp.BASE_DIST[100] < lp.BASE_DIST[10]
    assert abs(sum(lp.BASE_DIST.values()) - 1.0) < 1e-9


# ---- leverage tier -> % level mapping (100%/lev) ----

def test_tier_distance_mapping():
    pcts = [0.3, 0.6, 1.0, 3.0, 6.0, 9.0, 12.0, 15.0]
    assert lp._nearest_pct(1.0, pcts) == 1.0     # 100x -> 1%
    assert lp._nearest_pct(4.0, pcts) == 3.0     # 25x -> ~3%
    assert lp._nearest_pct(10.0, pcts) == 9.0    # 10x -> ~9%
    assert lp._nearest_pct(20.0, pcts) is None   # 5x (20%) beyond range -> dropped


def test_predict_splits_long_down_short_up():
    # balanced book -> both sides present; LONGs liquidate DOWN, SHORTs liquidate UP
    r = lp.predict([_ex()], [1.0, 3.0, 9.0])
    assert r["sources"] == 1
    assert r["down"] and r["up"]
    assert all(x["price"] < 100 for x in r["down"])   # long liquidations below price
    assert all(x["price"] > 100 for x in r["up"])     # short liquidations above price


def test_positive_funding_pushes_more_dollars_near_down():
    pcts = [1.0, 3.0, 9.0]
    calm = lp.predict([_ex(funding=0.0)], pcts)
    hot = lp.predict([_ex(funding=0.0015)], pcts)  # longs over-leveraged
    near_calm = next(x["usd"] for x in calm["down"] if x["pct"] == 1.0)
    near_hot = next(x["usd"] for x in hot["down"] if x["pct"] == 1.0)
    assert near_hot > near_calm


def test_top_trader_ratio_shifts_oi():
    # account 50/50 but top traders 80% long -> more LONG OI -> bigger DOWN liquidations
    bal = lp.predict([_ex()], [1.0, 9.0])
    tt = lp.predict([_ex(top_long_pct=0.8, top_short_pct=0.2)], [1.0, 9.0])
    down_bal = sum(x["usd"] for x in bal["down"])
    down_tt = sum(x["usd"] for x in tt["down"])
    assert down_tt > down_bal


def test_combines_across_exchanges():
    one = lp.predict([_ex()], [1.0, 9.0])
    two = lp.predict([_ex(), _ex(exchange="y")], [1.0, 9.0])
    assert two["sources"] == 2
    assert sum(x["usd"] for x in two["down"]) > sum(x["usd"] for x in one["down"]) * 1.9


def test_no_usable_data_returns_none():
    assert lp.predict([], [1.0]) is None
    assert lp.predict([_ex(oi_usd=0)], [1.0]) is None


# ---- nearest-wins signal (+ tie -> bigger $) ----

def test_signal_upper_nearer_long():
    up = [{"pct": 1.0, "usd": 10}]
    down = [{"pct": 3.0, "usd": 10}]
    assert server._liq_signal(up, down) == "long"


def test_signal_lower_nearer_short():
    up = [{"pct": 3.0, "usd": 10}]
    down = [{"pct": 1.0, "usd": 10}]
    assert server._liq_signal(up, down) == "short"


def test_signal_tie_bigger_dollar_wins():
    up = [{"pct": 1.0, "usd": 5}]
    down = [{"pct": 1.0, "usd": 9}]
    assert server._liq_signal(up, down) == "short"
    up2 = [{"pct": 1.0, "usd": 20}]
    down2 = [{"pct": 1.0, "usd": 9}]
    assert server._liq_signal(up2, down2) == "long"


# ---- history scoring + boost (uses a fake async mongo cursor) ----

def test_history_score_time_decay_and_magnet(monkeypatch):
    now = __import__("time").time()
    events = [
        {"usd": 200_000, "ts": now - 5 * 86400},    # recent big (w=1.0)
        {"usd": 200_000, "ts": now - 60 * 86400},   # 90d big (w=0.6)
        {"usd": 200_000, "ts": now - 200 * 86400},  # 1y big (w=0.3)
        {"usd": 10_000, "ts": now - 1 * 86400},     # too small -> ignored
    ]

    class _Cur:
        def limit(self, n):
            return self

        def __aiter__(self):
            async def gen():
                for e in events:
                    yield e
            return gen()

    class _Coll:
        def find(self, q):
            return _Cur()

    monkeypatch.setattr(server, "db", type("D", (), {"liquidations": _Coll()})())
    server._HIST_CACHE.clear()
    r = asyncio.run(server._history_score("BTC", 90000.0))
    assert r["hits"] == 3 and r["magnet"] is True
    # weighted big = 1.0 + 0.6 + 0.3 = 1.9 -> score = round(1.9*30)=57
    assert r["score"] == 57


def test_config_toggle_and_pct_clamp(monkeypatch):
    async def _noop():
        return None
    monkeypatch.setattr(server, "save_bot_config", _noop)
    asyncio.run(server.bot_config(server.BotConfigUpdate(liqEnabled=True, liqRangePcts=[0.3, 1, 999, 7])))
    assert server.BOT["config"]["liqEnabled"] is True
    assert server.BOT["config"]["liqRangePcts"] == [0.3, 1.0]
    asyncio.run(server.bot_config(server.BotConfigUpdate(liqRangePcts=[])))
    assert server.BOT["config"]["liqRangePcts"] == [1.0]
