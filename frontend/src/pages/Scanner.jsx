import { useEffect, useRef, useState, useCallback, useMemo } from "react";
import axios from "axios";
import { useVirtualizer } from "@tanstack/react-virtual";
import { SiBinance } from "react-icons/si";
import { Search, ArrowDown, ArrowUp, ChevronDown, Bell, BellRing, Volume2, VolumeX, History, X, Trash2, Cpu, Download, Bot, Star, Zap } from "lucide-react";
import { toast, Toaster } from "sonner";
import jsPDF from "jspdf";
import autoTable from "jspdf-autotable";
import MarketOverview from "@/components/MarketOverview";
import BotPanel from "@/components/BotPanel";
import { HybridPanel } from "@/components/HybridPanel";
import { withCommas, compactUsd, fmtPrice, fmtPct } from "@/lib/format";

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

const TIMEFRAMES = ["1s", "5s", "15s", "30s", "1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d", "4d", "7d", "10d"];
const SORTS = [
  { key: "trades_desc", label: "Trades ↓" },
  { key: "trades_asc", label: "Trades ↑" },
  { key: "change_desc", label: "Gainers" },
  { key: "change_asc", label: "Losers" },
  { key: "volume_desc", label: "Volume" },
  { key: "symbol_asc", label: "A → Z" },
];
const THRESHOLDS = [50, 100, 200, 300, 400, 500, 600, 700, 800, 900, 1000, 1300, 1500, 2000];
const VOL_THRESHOLDS = [100, 200, 300, 400, 500, 600, 700, 1000]; // in USD millions
const fmtVol = (m) => (m >= 1000 ? `$${(m / 1000).toFixed(m % 1000 ? 1 : 0)}B` : `$${m}M`);
const TF_SECONDS = { "1s": 1, "5s": 5, "15s": 15, "30s": 30, "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200, "4h": 14400, "1d": 86400, "4d": 345600, "7d": 604800, "10d": 864000 };
// Algorithmic-trade footprint: high trade rate + small average order size + a burst
// above the token's normal 24h rate. Sensitivity loosens/tightens the thresholds.
const ALGO_SENS = {
  high: { label: "High", rate: 1, burst: 2.5, avgSize: 2000, minTrades: 3 },
  med: { label: "Med", rate: 2, burst: 4, avgSize: 1000, minTrades: 5 },
  low: { label: "Low", rate: 4, burst: 6, avgSize: 500, minTrades: 8 },
};
const ROW_H = 34;

const fmtClock = (ts) => {
  const d = new Date(ts);
  return d.toLocaleTimeString("en-US", { hour12: false });
};

let _audioCtx = null;
function beep() {
  try {
    _audioCtx = _audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    const ctx = _audioCtx;
    if (ctx.state === "suspended") ctx.resume();
    const o = ctx.createOscillator();
    const g = ctx.createGain();
    o.type = "sine";
    o.frequency.value = 880;
    g.gain.setValueAtTime(0.0001, ctx.currentTime);
    g.gain.exponentialRampToValueAtTime(0.15, ctx.currentTime + 0.01);
    g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.22);
    o.connect(g);
    g.connect(ctx.destination);
    o.start();
    o.stop(ctx.currentTime + 0.24);
  } catch (e) { /* ignore */ }
}

export default function Scanner() {
  const [timeframe, setTimeframe] = useState("1s");
  const [sort, setSort] = useState("trades_desc");
  const [search, setSearch] = useState("");
  const [quote, setQuote] = useState("USDT");
  const [tokens, setTokens] = useState([]);
  const [meta, setMeta] = useState({});
  const [status, setStatus] = useState({});
  const [market, setMarket] = useState(null);
  const [sortOpen, setSortOpen] = useState(false);
  const [alertThreshold, setAlertThreshold] = useState(null);
  const [alertOpen, setAlertOpen] = useState(false);
  const [onlyAlerts, setOnlyAlerts] = useState(false);
  const [muted, setMuted] = useState(false);
  const [alertCount, setAlertCount] = useState(0);
  const [alertHistory, setAlertHistory] = useState([]);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [algoOn, setAlgoOn] = useState(false);
  const [algoSens, setAlgoSens] = useState("med");
  const [algoSensOpen, setAlgoSensOpen] = useState(false);
  const [onlyAlgo, setOnlyAlgo] = useState(false);
  const [algoCount, setAlgoCount] = useState(0);
  const [pressure, setPressure] = useState("all"); // all | buy | sell
  const [volThreshold, setVolThreshold] = useState(null); // USD
  const [volOpen, setVolOpen] = useState(false);
  const [volAlertCount, setVolAlertCount] = useState(0);
  const [onlyVol, setOnlyVol] = useState(false);
  const [flipOn, setFlipOn] = useState(false);
  const [flipCount, setFlipCount] = useState(0);
  const [botOpen, setBotOpen] = useState(false);
  const [hybridOpen, setHybridOpen] = useState(false);
  const [botRunning, setBotRunning] = useState(false);
  const [botLive, setBotLive] = useState(false);
  const [botPositions, setBotPositions] = useState(() => new Set());
  const [starred, setStarred] = useState(() => {
    try { return new Set(JSON.parse(localStorage.getItem("tradepulse.starred") || "[]")); }
    catch { return new Set(); }
  });
  const [onlyStarred, setOnlyStarred] = useState(false);
  const [historyView, setHistoryView] = useState("log"); // "log" | "token" | "liq"
  const [liq, setLiq] = useState({ enabled: false, meta: {}, rows: [], pcts: [] });
  const [liqSub, setLiqSub] = useState("predicted"); // "predicted" | "diary"
  const [zones, setZones] = useState({ coins: [], total: 0 });
  useEffect(() => {
    if (historyView !== "liq" || liqSub !== "diary") return;
    let active = true;
    const load = async () => { try { const { data } = await axios.get(`${API}/bot/liq-zones`); if (active) setZones(data || { coins: [] }); } catch {} };
    load();
    const id = setInterval(load, 10000);
    return () => { active = false; clearInterval(id); };
  }, [historyView, liqSub]);

  const sidRef = useRef(Math.random().toString(36).slice(2) + Date.now().toString(36));
  const rowMapRef = useRef(new Map());
  const prevTrades = useRef({});
  const parentRef = useRef(null);
  const alertingRef = useRef(new Set());
  const seedRef = useRef(false);
  const algoRef = useRef(new Set());
  const algoSeedRef = useRef(false);
  const volAlertingRef = useRef(new Set());
  const volSeedRef = useRef(false);
  const prevSideRef = useRef(new Map());
  const flipSeedRef = useRef(false);

  // stable refs for interval callback
  const cfg = useRef({ timeframe, sort, search, alertThreshold, muted, algoOn, algoSens, volThreshold, flipOn });
  cfg.current = { timeframe, sort, search, alertThreshold, muted, algoOn, algoSens, volThreshold, flipOn, botRunning, quote, starred };

  useEffect(() => {
    localStorage.setItem("tradepulse.starred", JSON.stringify([...starred]));
  }, [starred]);
  const toggleStar = useCallback((sym) => {
    setStarred((prev) => {
      const n = new Set(prev);
      n.has(sym) ? n.delete(sym) : n.add(sym);
      return n;
    });
  }, []);

  const fetchTokens = useCallback(async () => {
    const { timeframe, sort, search, quote } = cfg.current;
    try {
      const { data } = await axios.get(`${API}/tokens/delta`, {
        params: { sid: sidRef.current, timeframe, sort, search, quote, limit: 1000 },
      });
      if (data.warming) {
        setTokens([]);
        setMeta({ approx: true, total: 0, totalPairs: 0 });
        return;
      }
      // apply the delta into the persistent row map (positional arrays from server)
      const map = rowMapRef.current;
      if (data.full) {
        map.clear();
        for (const s in data.rows) map.set(s, data.rows[s]);
      } else {
        if (data.changed) for (const s in data.changed) map.set(s, data.changed[s]);
        if (data.removed) for (const s of data.removed) map.delete(s);
      }
      const order = data.order || [];
      const qc = data.quote || quote;
      const qlen = qc.length;
      const prev = prevTrades.current;
      const next = {};
      const rows = [];
      for (const sym of order) {
        const vals = map.get(sym);
        if (!vals) continue;
        const [price, change, quoteVol, trades, sideNum, trades24h] = vals;
        const before = prev[sym];
        let dir = 0;
        if (before !== undefined && trades !== before) dir = trades > before ? 1 : -1;
        next[sym] = trades;
        rows.push({
          symbol: sym, base: sym.slice(0, sym.length - qlen), quote: qc,
          price, change, quoteVol, trades, side: sideNum ? "buy" : "sell", trades24h, dir,
          tradeVol: trades24h > 0 ? trades * (quoteVol / trades24h) : 0,
        });
      }
      prevTrades.current = next;
      setTokens(rows);
      setMeta({
        approx: data.approx, total: data.matched, totalPairs: data.totalPairs,
        totalTrades: data.totalTrades, historyDepthSec: data.historyDepthSec,
      });

      // ---- trade alerts ----
      const botSignals = [];
      const th = cfg.current.alertThreshold;
      if (th) {
        const nowAlerting = new Set();
        for (const r of rows) if (r.trades >= th) nowAlerting.add(r.symbol);
        setAlertCount(nowAlerting.size);
        if (seedRef.current) {
          // first pass after enabling/changing — seed silently, no spam
          alertingRef.current = nowAlerting;
          seedRef.current = false;
        } else {
          const prevSet = alertingRef.current;
          const crossed = [...nowAlerting].filter((s) => !prevSet.has(s));
          alertingRef.current = nowAlerting;
          crossed.forEach((s) => { const r = rows.find((x) => x.symbol === s); if (r) botSignals.push({ symbol: s, side: r.side, price: r.price, volume: r.quoteVol, tradeVol: r.tradeVol }); });
          if (crossed.length) {
            if (!cfg.current.muted) beep();
            const now = Date.now();
            const entries = crossed.map((sym) => {
              const r = rows.find((x) => x.symbol === sym);
              return {
                id: `${sym}-${now}-${Math.random().toString(36).slice(2, 7)}`,
                kind: "threshold",
                symbol: sym, base: r.base, threshold: th, trades: r.trades,
                timeframe: cfg.current.timeframe, change: r.change, side: r.side,
                volume: r.quoteVol, tradeVol: r.tradeVol, ts: now,
              };
            });
            setAlertHistory((prev) => { const sset = cfg.current.starred; const keep = (sset && sset.size) ? entries.filter((e) => sset.has(e.symbol)) : entries; return keep.length ? [...keep, ...prev].slice(0, 300) : prev; });
            crossed.slice(0, 3).forEach((sym) => {
              const r = rows.find((x) => x.symbol === sym);
              toast(`${r.base}/USDT crossed ${th} trades`, {
                description: `${withCommas(r.trades)} trades in ${cfg.current.timeframe} · ${fmtPct(r.change)}`,
              });
            });
            if (crossed.length > 3) {
              toast(`+${crossed.length - 3} more tokens crossed ${th} trades`);
            }
          }
        }
      } else {
        alertingRef.current = new Set();
        setAlertCount(0);
      }

      // ---- algorithmic-trade detection ----
      if (cfg.current.algoOn) {
        const winSec = TF_SECONDS[cfg.current.timeframe] || 1;
        const s = ALGO_SENS[cfg.current.algoSens] || ALGO_SENS.med;
        for (const r of rows) {
          const rate = r.trades / winSec;                 // trades per second (window)
          const baseline = r.trades24h / 86400;            // avg trades/sec over 24h
          const burst = baseline > 0 ? rate / baseline : (rate > 0 ? 99 : 0);
          const avgSize = r.trades24h > 0 ? r.quoteVol / r.trades24h : 0; // $ per trade
          r.algo = rate >= s.rate && burst >= s.burst && avgSize > 0 && avgSize <= s.avgSize && r.trades >= s.minTrades;
          if (r.algo) { r.algoBurst = burst; r.algoAvg = avgSize; r.algoRate = rate; }
        }
        const nowAlgo = new Set();
        for (const r of rows) if (r.algo) nowAlgo.add(r.symbol);
        setAlgoCount(nowAlgo.size);
        if (algoSeedRef.current) {
          algoRef.current = nowAlgo;
          algoSeedRef.current = false;
        } else {
          const prevAlgo = algoRef.current;
          const newly = [...nowAlgo].filter((x) => !prevAlgo.has(x));
          algoRef.current = nowAlgo;
          newly.forEach((s) => { const r = rows.find((x) => x.symbol === s); if (r) botSignals.push({ symbol: s, side: r.side, price: r.price, volume: r.quoteVol, tradeVol: r.tradeVol }); });
          if (newly.length) {
            if (!cfg.current.muted) beep();
            const now = Date.now();
            const entries = newly.map((sym) => {
              const r = rows.find((x) => x.symbol === sym);
              return {
                id: `algo-${sym}-${now}-${Math.random().toString(36).slice(2, 7)}`,
                kind: "algo",
                symbol: sym, base: r.base, trades: r.trades,
                timeframe: cfg.current.timeframe, change: r.change, side: r.side,
                volume: r.quoteVol, tradeVol: r.tradeVol, ts: now,
                reason: `${r.algoBurst >= 99 ? "99+" : r.algoBurst.toFixed(1)}× normal rate · ~$${Math.round(r.algoAvg)}/trade`,
              };
            });
            setAlertHistory((prev) => { const sset = cfg.current.starred; const keep = (sset && sset.size) ? entries.filter((e) => sset.has(e.symbol)) : entries; return keep.length ? [...keep, ...prev].slice(0, 300) : prev; });
            newly.slice(0, 3).forEach((sym) => {
              const r = rows.find((x) => x.symbol === sym);
              toast(`${r.base}/USDT — algo activity`, {
                description: `${withCommas(r.trades)} trades in ${cfg.current.timeframe} · ${r.algoBurst >= 99 ? "99+" : r.algoBurst.toFixed(1)}× normal`,
              });
            });
            if (newly.length > 3) toast(`+${newly.length - 3} more tokens flagged as algo`);
          }
        }
      } else {
        algoRef.current = new Set();
        setAlgoCount(0);
      }

      // ---- volume-category alerts (24h quote volume crosses threshold) ----
      const vth = cfg.current.volThreshold;
      if (vth) {
        const nowVol = new Set();
        for (const r of rows) if (r.quoteVol >= vth) nowVol.add(r.symbol);
        setVolAlertCount(nowVol.size);
        if (volSeedRef.current) {
          volAlertingRef.current = nowVol;
          volSeedRef.current = false;
          // immediate feedback: log & announce the pairs currently above the level
          const label = fmtVol(vth / 1e6);
          const qualifiers = rows.filter((r) => r.quoteVol >= vth).sort((a, b) => b.quoteVol - a.quoteVol);
          if (qualifiers.length) {
            const now = Date.now();
            const entries = qualifiers.slice(0, 25).map((r) => ({
              id: `vol-${r.symbol}-${now}-${Math.random().toString(36).slice(2, 7)}`,
              kind: "volume", symbol: r.symbol, base: r.base, trades: r.trades,
              timeframe: cfg.current.timeframe, change: r.change, side: r.side,
              volume: r.quoteVol, tradeVol: r.tradeVol, threshold: vth, ts: now,
              reason: `above ${label} 24h volume`,
            }));
            setAlertHistory((prev) => { const sset = cfg.current.starred; const keep = (sset && sset.size) ? entries.filter((e) => sset.has(e.symbol)) : entries; return keep.length ? [...keep, ...prev].slice(0, 300) : prev; });
            if (!cfg.current.muted) beep();
            toast(`${qualifiers.length} pairs above ${label} volume`, {
              description: `Top: ${qualifiers.slice(0, 3).map((r) => r.base).join(", ")}`,
            });
          } else {
            toast(`No pairs currently above ${label} volume`);
          }
        } else {
          const newly = [...nowVol].filter((x) => !volAlertingRef.current.has(x));
          volAlertingRef.current = nowVol;
          newly.forEach((s) => { const r = rows.find((x) => x.symbol === s); if (r) botSignals.push({ symbol: s, side: r.side, price: r.price, volume: r.quoteVol, tradeVol: r.tradeVol }); });
          if (newly.length) {
            if (!cfg.current.muted) beep();
            const now = Date.now();
            const label = fmtVol(vth / 1e6);
            const entries = newly.map((sym) => {
              const r = rows.find((x) => x.symbol === sym);
              return {
                id: `vol-${sym}-${now}-${Math.random().toString(36).slice(2, 7)}`,
                kind: "volume", symbol: sym, base: r.base, trades: r.trades,
                timeframe: cfg.current.timeframe, change: r.change, side: r.side,
                volume: r.quoteVol, tradeVol: r.tradeVol, threshold: vth, ts: now,
                reason: `24h volume crossed ${label}`,
              };
            });
            setAlertHistory((prev) => { const sset = cfg.current.starred; const keep = (sset && sset.size) ? entries.filter((e) => sset.has(e.symbol)) : entries; return keep.length ? [...keep, ...prev].slice(0, 300) : prev; });
            newly.slice(0, 3).forEach((sym) => {
              const r = rows.find((x) => x.symbol === sym);
              toast(`${r.base}/USDT — volume > ${label}`, {
                description: `24h volume ${compactUsd(r.quoteVol)}`,
              });
            });
            if (newly.length > 3) toast(`+${newly.length - 3} more tokens crossed ${label} volume`);
          }
        }
      } else {
        volAlertingRef.current = new Set();
        setVolAlertCount(0);
      }

      // ---- pressure-flip alerts (buying <-> selling) ----
      if (cfg.current.flipOn) {
        const m = prevSideRef.current;
        if (flipSeedRef.current) {
          const seed = new Map();
          for (const r of rows) seed.set(r.symbol, r.side);
          prevSideRef.current = seed;
          flipSeedRef.current = false;
          setFlipCount(0);
        } else {
          const flips = [];
          for (const r of rows) {
            const before = m.get(r.symbol);
            if (before && before !== r.side && r.trades >= 5) flips.push(r);
            m.set(r.symbol, r.side);
          }
          setFlipCount(flips.length);
          flips.forEach((r) => botSignals.push({ symbol: r.symbol, side: r.side, price: r.price, volume: r.quoteVol, tradeVol: r.tradeVol }));
          if (flips.length) {
            if (!cfg.current.muted) beep();
            const now = Date.now();
            const entries = flips.slice(0, 50).map((r) => ({
              id: `flip-${r.symbol}-${now}-${Math.random().toString(36).slice(2, 7)}`,
              kind: "flip", symbol: r.symbol, base: r.base, trades: r.trades,
              timeframe: cfg.current.timeframe, change: r.change, side: r.side,
              volume: r.quoteVol, tradeVol: r.tradeVol, ts: now,
              reason: `flipped to ${r.side === "buy" ? "buying" : "selling"}`,
            }));
            setAlertHistory((prev) => { const sset = cfg.current.starred; const keep = (sset && sset.size) ? entries.filter((e) => sset.has(e.symbol)) : entries; return keep.length ? [...keep, ...prev].slice(0, 300) : prev; });
            flips.slice(0, 3).forEach((r) => {
              toast(`${r.base}/USDT flipped to ${r.side === "buy" ? "BUYING" : "SELLING"}`, {
                description: `${withCommas(r.trades)} trades in ${cfg.current.timeframe}`,
              });
            });
            if (flips.length > 3) toast(`+${flips.length - 3} more tokens flipped`);
          }
        }
      } else {
        prevSideRef.current = new Map();
        setFlipCount(0);
      }

      // feed alert events into the bot. When the user has starred any tokens the
      // bot is restricted to ONLY those (curated watchlist); otherwise all alerts feed.
      if (botSignals.length) {
        const sset = cfg.current.starred;
        let feed = botSignals;
        if (sset && sset.size) feed = botSignals.filter((s) => sset.has(s.symbol));
        if (feed.length) {
          axios.post(`${API}/bot/signal`, { events: feed.slice(0, 200) }).catch(() => {});
        }
      }
    } catch (e) {
      // keep last data on transient errors
    }
  }, []);

  // 1-second token polling
  useEffect(() => {
    fetchTokens();
    const id = setInterval(fetchTokens, 1000);
    return () => clearInterval(id);
  }, [fetchTokens]);

  // refetch immediately when controls change (and seed alerts to avoid spam)
  useEffect(() => {
    seedRef.current = true;
    algoSeedRef.current = true;
    volSeedRef.current = true;
    flipSeedRef.current = true;
    fetchTokens();
  }, [timeframe, sort, search, alertThreshold, algoOn, algoSens, volThreshold, flipOn, quote, fetchTokens]);

  // engine status + market overview
  useEffect(() => {
    const load = async () => {
      try { setStatus((await axios.get(`${API}/engine/status`)).data); } catch {}
    };
    load();
    const id = setInterval(load, 5000);
    return () => clearInterval(id);
  }, []);
  useEffect(() => {
    const load = async () => {
      try { setMarket((await axios.get(`${API}/market-overview`)).data); } catch {}
    };
    load();
    const id = setInterval(load, 30000);
    return () => clearInterval(id);
  }, []);
  useEffect(() => {
    const load = async () => {
      try {
        const { data } = await axios.get(`${API}/bot/status`);
        setBotRunning(data.config.enabled);
        setBotLive(!data.config.dryRun);
        setBotPositions(new Set((data.openPositions || []).map((p) => p.symbol)));
        setLiq({ enabled: !!data.liqEnabled, meta: { ...(data.liqMeta || {}), histConnected: !!(data.liqHist && data.liqHist.connected) },
                 histTotal: (data.liqHist && data.liqHist.total) || 0,
                 histSources: (data.liqHist && data.liqHist.sources) || {},
                 rows: data.liquidations || [], pcts: (data.config && data.config.liqRangePcts) || [] });
      } catch {}
    };
    load();
    const id = setInterval(load, 3000);
    return () => clearInterval(id);
  }, [botOpen]);

  const displayTokens = useMemo(() => {
    let list = tokens;
    if (onlyStarred) list = list.filter((t) => starred.has(t.symbol));
    if (pressure !== "all") list = list.filter((t) => t.side === pressure);
    if (onlyAlerts && alertThreshold) list = list.filter((t) => t.trades >= alertThreshold);
    if (onlyAlgo && algoOn) list = list.filter((t) => t.algo);
    if (onlyVol && volThreshold) list = list.filter((t) => t.quoteVol >= volThreshold);
    return list;
  }, [tokens, pressure, onlyAlerts, alertThreshold, onlyAlgo, algoOn, onlyVol, volThreshold, onlyStarred, starred]);

  // running buy/sell totals across every logged alert (accumulates over time)
  const alertTotals = useMemo(() => {
    let buyTr = 0, buyVol = 0, sellTr = 0, sellVol = 0;
    for (const h of alertHistory) {
      if (h.side === "buy") { buyTr += h.trades || 0; buyVol += h.tradeVol || 0; }
      else { sellTr += h.trades || 0; sellVol += h.tradeVol || 0; }
    }
    const totVol = buyVol + sellVol;
    const sellLead = sellVol >= buyVol;
    const leadPct = totVol > 0 ? Math.round((sellLead ? sellVol : buyVol) / totVol * 100) : 0;
    return { buyTr, buyVol, sellTr, sellVol, totVol, sellLead, leadPct };
  }, [alertHistory]);

  // per-token buy/sell totals kept separately (bought vs sold, trades + USD)
  const tokenTotals = useMemo(() => {
    const m = new Map();
    for (const h of alertHistory) {
      let e = m.get(h.base);
      if (!e) { e = { base: h.base, buyTr: 0, buyVol: 0, sellTr: 0, sellVol: 0 }; m.set(h.base, e); }
      if (h.side === "buy") { e.buyTr += h.trades || 0; e.buyVol += h.tradeVol || 0; }
      else { e.sellTr += h.trades || 0; e.sellVol += h.tradeVol || 0; }
    }
    const arr = [...m.values()];
    arr.forEach((e) => { e.totVol = e.buyVol + e.sellVol; e.sellLead = e.sellVol >= e.buyVol; });
    arr.sort((a, b) => b.totVol - a.totVol);
    return arr;
  }, [alertHistory]);

  const rowVirtualizer = useVirtualizer({
    count: displayTokens.length,
    getScrollElement: () => parentRef.current,
    estimateSize: () => ROW_H,
    overscan: 6,
  });

  const activeSortLabel = useMemo(
    () => SORTS.find((s) => s.key === sort)?.label || "Sort",
    [sort]
  );

  const exportPDF = useCallback(() => {
    if (!alertHistory.length) return;
    const doc = new jsPDF({ orientation: "landscape", unit: "pt", format: "a4" });
    doc.setFontSize(16);
    doc.setTextColor("#0A0A0A");
    doc.text("TradePulse — Alert History", 40, 40);
    doc.setFontSize(9);
    doc.setTextColor("#52525B");
    doc.text(`Generated ${new Date().toLocaleString()} · ${alertHistory.length} events · source binance fapi (USD-M Perp)`, 40, 56);

    const body = alertHistory.map((h) => [
      fmtClock(h.ts),
      (h.kind || "threshold").toUpperCase(),
      `${h.base}/USDT`,
      h.timeframe,
      h.side === "buy" ? "BUYING" : "SELLING",
      withCommas(h.trades),
      compactUsd(h.tradeVol),
      h.kind === "volume" ? fmtVol((h.threshold || 0) / 1e6) : (h.threshold ?? "—"),
      compactUsd(h.volume),
      fmtPct(h.change),
      h.kind === "threshold" ? `crossed >= ${h.threshold}` : (h.reason || ""),
    ]);

    autoTable(doc, {
      startY: 70,
      head: [["Time", "Type", "Symbol", "TF", "Side", "Trades", "Trade Vol", "Threshold", "24h Volume", "Change", "Reason"]],
      body,
      styles: { font: "courier", fontSize: 7.5, cellPadding: 3, textColor: "#0A0A0A" },
      headStyles: { fillColor: "#18181B", textColor: "#FFFFFF", fontStyle: "bold" },
      alternateRowStyles: { fillColor: "#FAFAFA" },
      columnStyles: { 5: { halign: "right" }, 6: { halign: "right" }, 8: { halign: "right" }, 9: { halign: "right" } },
      didParseCell: (data) => {
        if (data.section === "body" && data.column.index === 4) {
          data.cell.styles.textColor = data.cell.raw === "BUYING" ? "#00A004" : "#D32F2F";
        }
      },
    });
    doc.save(`tradepulse-alerts-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.pdf`);
  }, [alertHistory]);

  const connected = status.connected;

  return (
    <div className="flex h-screen w-full flex-col bg-white overflow-hidden">
      {/* Header */}
      <header className="flex items-center gap-4 border-b border-zinc-200 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <SiBinance size={22} color="#F0B90B" />
          <span className="font-heading text-[17px] font-800 tracking-tight text-zinc-900" style={{ fontWeight: 800 }}>
            TRADEPULSE
          </span>
          <span className="mono text-[10px] text-zinc-400 uppercase tracking-widest">Binance Scanner</span>
        </div>

        <div className="ml-2 flex items-center gap-2" data-testid="live-status">
          <span className={`h-2 w-2 rounded-full ${connected ? "bg-[#00C805] live-dot" : "bg-zinc-300"}`} />
          <span className="mono text-[11px] text-zinc-500">
            {connected ? "LIVE" : "CONNECTING"} · {status.pairsTracked || 0} pairs
          </span>
        </div>

        <div className="ml-3 flex items-center border border-zinc-200" data-testid="quote-filter">
          {["USDT", "USDC"].map((qc, i) => (
            <button
              key={qc}
              data-testid={`quote-${qc}`}
              onClick={() => setQuote(qc)}
              className={`mono px-2.5 py-1 text-[11px] font-semibold transition-colors ${i > 0 ? "border-l border-zinc-200" : ""} ${
                quote === qc ? "bg-zinc-900 text-white" : "text-zinc-500 hover:bg-zinc-50"
              }`}
            >
              {qc}
            </button>
          ))}
        </div>

        <button
          data-testid="bot-open"
          onClick={() => setBotOpen(true)}
          className={`ml-auto mono flex items-center gap-1.5 border px-3 py-1.5 text-[12px] font-medium transition-colors ${
            botRunning
              ? (botLive ? "border-[#FF3B30] bg-[#FF3B30] text-white" : "border-[#00C805] bg-[#00C805] text-white")
              : "border-zinc-200 text-zinc-700 hover:border-zinc-900"
          }`}
        >
          <Bot size={14} />
          Auto-Trade
          {botRunning && <span className="rounded-sm bg-white/25 px-1 text-[9px] uppercase">{botLive ? "live" : "sim"}</span>}
        </button>

        <button
          data-testid="hybrid-open"
          onClick={() => setHybridOpen(true)}
          className="mono flex items-center gap-1.5 border border-[#7C3AED] px-3 py-1.5 text-[12px] font-medium text-[#7C3AED] transition-colors hover:bg-[#7C3AED] hover:text-white"
        >
          <Zap size={14} />
          Hybrid Power
        </button>

        <div className="relative w-64">
          <Search size={14} className="absolute left-2 top-1/2 -translate-y-1/2 text-zinc-400" />
          <input
            data-testid="search-input"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search symbol e.g. BTC"
            className="mono w-full border-b-2 border-zinc-200 bg-transparent py-1.5 pl-7 pr-2 text-[13px] uppercase placeholder:normal-case placeholder:text-zinc-300 outline-none focus:border-zinc-900 transition-colors"
          />
        </div>
      </header>

      <MarketOverview data={market} />

      {/* Control bar */}
      <div className="flex items-center gap-3 border-b border-zinc-200 px-4 py-2">
        <div className="flex items-center gap-1 overflow-x-auto no-scrollbar" data-testid="timeframe-bar">
          {TIMEFRAMES.map((tf) => (
            <button
              key={tf}
              data-testid={`timeframe-btn-${tf}`}
              aria-label={`timeframe ${tf}`}
              onClick={() => setTimeframe(tf)}
              className={`mono shrink-0 border px-2.5 py-1 text-[12px] font-medium transition-colors ${
                timeframe === tf
                  ? "border-zinc-900 bg-zinc-900 text-white"
                  : "border-zinc-200 bg-white text-zinc-500 hover:border-zinc-400 hover:text-zinc-900"
              }`}
            >
              {tf}
            </button>
          ))}
        </div>

        <div className="ml-auto flex items-center gap-3">
          {/* Pressure filter */}
          <div className="flex items-center border border-zinc-200" data-testid="pressure-filter">
            {[
              { k: "all", label: "All", cls: "text-zinc-700" },
              { k: "buy", label: "Buying", cls: "text-[#00C805]" },
              { k: "sell", label: "Selling", cls: "text-[#FF3B30]" },
            ].map((p, idx) => (
              <button
                key={p.k}
                data-testid={`pressure-${p.k}`}
                onClick={() => setPressure(p.k)}
                className={`mono px-2.5 py-1 text-[11px] font-medium transition-colors ${idx > 0 ? "border-l border-zinc-200" : ""} ${
                  pressure === p.k ? "bg-zinc-900 text-white" : `${p.cls} hover:bg-zinc-50`
                }`}
              >
                {p.label}
              </button>
            ))}
          </div>

          {meta.approx && (
            <span data-testid="approx-badge" className="mono text-[10px] text-[#F5A623] border border-[#F5A623]/40 px-1.5 py-0.5">
              APPROX · warming history
            </span>
          )}

          {/* Alert controls */}
          <div className="flex items-center gap-1.5" data-testid="alert-controls">
            <div className="relative">
              <button
                data-testid="alert-toggle"
                onClick={() => setAlertOpen((o) => !o)}
                className={`mono flex items-center gap-1 border px-2.5 py-1 text-[12px] transition-colors ${
                  alertThreshold
                    ? "border-[#002FA7] bg-[#002FA7] text-white"
                    : "border-zinc-200 text-zinc-700 hover:border-zinc-400"
                }`}
              >
                <Bell size={12} />
                {alertThreshold ? `≥ ${alertThreshold}` : "Alerts"}
                {alertThreshold ? (
                  <span data-testid="alert-count" className="ml-1 rounded-sm bg-white/25 px-1 text-[10px]">{alertCount}</span>
                ) : (
                  <ChevronDown size={13} />
                )}
              </button>
              {alertOpen && (
                <div className="absolute right-0 z-30 mt-1 w-40 border border-zinc-200 bg-white shadow-sm">
                  <button
                    data-testid="alert-off"
                    onClick={() => { setAlertThreshold(null); setOnlyAlerts(false); setAlertOpen(false); }}
                    className={`mono block w-full px-3 py-1.5 text-left text-[12px] hover:bg-zinc-50 ${!alertThreshold ? "text-zinc-900 font-semibold" : "text-zinc-500"}`}
                  >
                    Off
                  </button>
                  <div className="max-h-56 overflow-y-auto scan-scroll">
                    {THRESHOLDS.map((th) => (
                      <button
                        key={th}
                        data-testid={`alert-threshold-${th}`}
                        onClick={() => { setAlertThreshold(th); setAlertOpen(false); }}
                        className={`mono block w-full px-3 py-1.5 text-left text-[12px] hover:bg-zinc-50 ${alertThreshold === th ? "text-[#002FA7] font-semibold" : "text-zinc-600"}`}
                      >
                        ≥ {th} trades
                      </button>
                    ))}
                  </div>
                </div>
              )}
            </div>

            {alertThreshold && (
              <>
                <button
                  data-testid="only-alerts-toggle"
                  onClick={() => setOnlyAlerts((o) => !o)}
                  className={`mono border px-2 py-1 text-[11px] transition-colors ${
                    onlyAlerts ? "border-[#002FA7] text-[#002FA7]" : "border-zinc-200 text-zinc-500 hover:border-zinc-400"
                  }`}
                >
                  Only alerts
                </button>
                <button
                  data-testid="mute-toggle"
                  aria-label="toggle alert sound"
                  onClick={() => setMuted((m) => !m)}
                  className="border border-zinc-200 p-1 text-zinc-500 hover:border-zinc-400"
                >
                  {muted ? <VolumeX size={14} /> : <Volume2 size={14} />}
                </button>
              </>
            )}
          </div>

          {/* Volume-category alerts */}
          <div className="relative" data-testid="vol-controls">
            <button
              data-testid="vol-toggle"
              onClick={() => setVolOpen((o) => !o)}
              className={`mono flex items-center gap-1 border px-2.5 py-1 text-[12px] transition-colors ${
                volThreshold ? "border-[#0E7490] bg-[#0E7490] text-white" : "border-zinc-200 text-zinc-700 hover:border-zinc-400"
              }`}
            >
              Vol {volThreshold ? `≥ ${fmtVol(volThreshold / 1e6)}` : ""}
              {volThreshold ? (
                <span data-testid="vol-count" className="ml-0.5 rounded-sm bg-white/25 px-1 text-[10px]">{volAlertCount}</span>
              ) : (
                <ChevronDown size={13} />
              )}
            </button>
            {volOpen && (
              <div className="absolute right-0 z-30 mt-1 w-36 border border-zinc-200 bg-white shadow-sm">
                <button
                  data-testid="vol-off"
                  onClick={() => { setVolThreshold(null); setOnlyVol(false); setVolOpen(false); }}
                  className={`mono block w-full px-3 py-1.5 text-left text-[12px] hover:bg-zinc-50 ${!volThreshold ? "text-zinc-900 font-semibold" : "text-zinc-500"}`}
                >
                  Off
                </button>
                {VOL_THRESHOLDS.map((m) => (
                  <button
                    key={m}
                    data-testid={`vol-threshold-${m}`}
                    onClick={() => { setVolThreshold(m * 1e6); setVolOpen(false); }}
                    className={`mono block w-full px-3 py-1.5 text-left text-[12px] hover:bg-zinc-50 ${volThreshold === m * 1e6 ? "text-[#0E7490] font-semibold" : "text-zinc-600"}`}
                  >
                    ≥ {fmtVol(m)} vol
                  </button>
                ))}
              </div>
            )}
          </div>

          {volThreshold && (
            <button
              data-testid="only-vol-toggle"
              onClick={() => setOnlyVol((o) => !o)}
              className={`mono border px-2 py-1 text-[11px] transition-colors ${
                onlyVol ? "border-[#0E7490] text-[#0E7490]" : "border-zinc-200 text-zinc-500 hover:border-zinc-400"
              }`}
            >
              Only vol
            </button>
          )}

          {/* Pressure-flip alerts */}
          <button
            data-testid="flip-toggle"
            onClick={() => setFlipOn((o) => !o)}
            className={`mono flex items-center gap-1 border px-2.5 py-1 text-[12px] transition-colors ${
              flipOn ? "border-zinc-900 bg-zinc-900 text-white" : "border-zinc-200 text-zinc-700 hover:border-zinc-400"
            }`}
            title="Alert when a token flips between buying and selling"
          >
            <ArrowUp size={11} /><ArrowDown size={11} /> Flip
            {flipOn && <span data-testid="flip-count" className="ml-0.5 rounded-sm bg-white/25 px-1 text-[10px]">{flipCount}</span>}
          </button>

          {/* Algo detection */}
          <div className="flex items-center gap-1.5" data-testid="algo-controls">
            <button
              data-testid="algo-toggle"
              onClick={() => setAlgoOn((o) => { if (o) setOnlyAlgo(false); return !o; })}
              className={`mono flex items-center gap-1 border px-2.5 py-1 text-[12px] transition-colors ${
                algoOn ? "border-[#F5A623] bg-[#F5A623] text-white" : "border-zinc-200 text-zinc-700 hover:border-zinc-400"
              }`}
            >
              <Cpu size={12} /> Algo
              {algoOn ? (
                <span data-testid="algo-count" className="ml-0.5 rounded-sm bg-white/25 px-1 text-[10px]">{algoCount}</span>
              ) : null}
            </button>
            {algoOn && (
              <>
                <div className="relative">
                  <button
                    data-testid="algo-sens-toggle"
                    onClick={() => setAlgoSensOpen((o) => !o)}
                    className="mono flex items-center gap-1 border border-zinc-200 px-2 py-1 text-[11px] text-zinc-600 hover:border-zinc-400"
                  >
                    {ALGO_SENS[algoSens].label} <ChevronDown size={12} />
                  </button>
                  {algoSensOpen && (
                    <div className="absolute right-0 z-30 mt-1 w-28 border border-zinc-200 bg-white shadow-sm">
                      {Object.entries(ALGO_SENS).map(([k, v]) => (
                        <button
                          key={k}
                          data-testid={`algo-sens-${k}`}
                          onClick={() => { setAlgoSens(k); setAlgoSensOpen(false); }}
                          className={`mono block w-full px-3 py-1.5 text-left text-[11px] hover:bg-zinc-50 ${algoSens === k ? "text-[#F5A623] font-semibold" : "text-zinc-600"}`}
                        >
                          {v.label} sensitivity
                        </button>
                      ))}
                    </div>
                  )}
                </div>
                <button
                  data-testid="only-algo-toggle"
                  onClick={() => setOnlyAlgo((o) => !o)}
                  className={`mono border px-2 py-1 text-[11px] transition-colors ${
                    onlyAlgo ? "border-[#F5A623] text-[#B26A00]" : "border-zinc-200 text-zinc-500 hover:border-zinc-400"
                  }`}
                >
                  Only algo
                </button>
              </>
            )}
          </div>

          <button
            data-testid="starred-only-toggle"
            onClick={() => setOnlyStarred((o) => !o)}
            title="Show only starred tokens. When any token is starred, ONLY starred tokens feed the Auto-Trade Bot."
            className={`mono flex items-center gap-1 border px-2.5 py-1 text-[12px] transition-colors ${
              onlyStarred ? "border-[#F5A623] bg-[#F5A623] text-white" : "border-zinc-200 text-zinc-700 hover:border-zinc-400"
            }`}
          >
            <Star size={12} className={onlyStarred ? "fill-white" : (starred.size ? "fill-[#F5A623] text-[#F5A623]" : "")} />
            {starred.size > 0 && <span data-testid="starred-count">{starred.size}</span>}
          </button>

          <button
            data-testid="history-toggle"
            onClick={() => setHistoryOpen(true)}
            className="mono flex items-center gap-1 border border-zinc-200 px-2.5 py-1 text-[12px] text-zinc-700 hover:border-zinc-400"
          >
            <History size={13} /> Log
            {alertHistory.length > 0 && (
              <span data-testid="history-badge" className="ml-0.5 rounded-sm bg-zinc-900 px-1 text-[10px] text-white">
                {alertHistory.length}
              </span>
            )}
          </button>

          <div className="relative">
            <button
              data-testid="sort-toggle"
              onClick={() => setSortOpen((o) => !o)}
              className="mono flex items-center gap-1 border border-zinc-200 px-2.5 py-1 text-[12px] text-zinc-700 hover:border-zinc-400"
            >
              {activeSortLabel} <ChevronDown size={13} />
            </button>
            {sortOpen && (
              <div className="absolute right-0 z-20 mt-1 w-36 border border-zinc-200 bg-white shadow-sm">
                {SORTS.map((s) => (
                  <button
                    key={s.key}
                    data-testid={`sort-${s.key}`}
                    onClick={() => { setSort(s.key); setSortOpen(false); }}
                    className={`mono block w-full px-3 py-1.5 text-left text-[12px] hover:bg-zinc-50 ${
                      sort === s.key ? "text-zinc-900 font-semibold" : "text-zinc-500"
                    }`}
                  >
                    {s.label}
                  </button>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Table header */}
      <div className="grid grid-cols-[44px_minmax(120px,1.4fr)_1fr_0.9fr_1.1fr_1fr_1.1fr] items-center border-b border-zinc-200 bg-white px-4 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-zinc-400">
        <div>#</div>
        <div>Symbol</div>
        <div className="text-right">Price</div>
        <div className="text-right">24h %</div>
        <div className="text-right text-zinc-900">Trades · {timeframe}</div>
        <div className="text-right">24h Trades</div>
        <div className="text-right">24h Volume</div>
      </div>

      {/* Virtualized body */}
      <div ref={parentRef} className="scan-scroll flex-1 min-h-0 overflow-y-auto" data-testid="token-table">
        {displayTokens.length === 0 ? (
          <div className="flex h-40 items-center justify-center mono text-[13px] text-zinc-400" data-testid="warming-state">
            {!connected ? "Connecting to Binance…" : (onlyAlerts && alertThreshold) ? `No tokens above ${alertThreshold} trades yet.` : "No tokens match your search."}
          </div>
        ) : (
          <div style={{ height: rowVirtualizer.getTotalSize(), position: "relative", width: "100%" }}>
            {rowVirtualizer.getVirtualItems().map((vi) => {
              const t = displayTokens[vi.index];
              const up = t.change >= 0;
              const flash = t.dir === 1 ? "flash-up" : t.dir === -1 ? "flash-down" : "";
              const isAlert = alertThreshold && t.trades >= alertThreshold;
              const isAlgo = algoOn && t.algo;
              const isVol = volThreshold && t.quoteVol >= volThreshold;
              return (
                <div
                  key={t.symbol}
                  data-testid={`token-row-${t.symbol}`}
                  className={`grid grid-cols-[44px_minmax(120px,1.4fr)_1fr_0.9fr_1.1fr_1fr_1.1fr] items-center border-b border-zinc-100 px-4 text-[13px] hover:bg-zinc-50 ${isAlert ? "bg-[#002FA7]/[0.04]" : ""}`}
                  style={{ position: "absolute", top: 0, left: 0, width: "100%", height: ROW_H, transform: `translateY(${vi.start}px)`, boxShadow: isAlert ? "inset 3px 0 0 #002FA7" : "none" }}
                >
                  <div className="mono tnum text-[11px] text-zinc-300">{vi.index + 1}</div>
                  <div className="flex items-baseline gap-1">
                    <button
                      data-testid={`star-${t.symbol}`}
                      onClick={(e) => { e.stopPropagation(); toggleStar(t.symbol); }}
                      title={starred.has(t.symbol) ? "Unstar — remove from bot watchlist" : "Star — bot will trade only starred tokens"}
                      className="mr-0.5 self-center text-zinc-300 hover:text-[#F5A623] transition-colors"
                    >
                      <Star size={11} className={starred.has(t.symbol) ? "fill-[#F5A623] text-[#F5A623]" : ""} />
                    </button>
                    {isAlert && <BellRing size={11} className="text-[#002FA7]" data-testid={`alert-flag-${t.symbol}`} />}
                    <span className="mono font-semibold text-zinc-900">{t.base}{t.quote}</span>
                    <span className="mono text-[10px] text-zinc-300"> Perp</span>
                    {isAlgo && (
                      <span
                        data-testid={`algo-flag-${t.symbol}`}
                        title={`Algo: ${t.algoBurst >= 99 ? "99+" : t.algoBurst?.toFixed(1)}× normal rate, ~$${Math.round(t.algoAvg || 0)}/trade`}
                        className="ml-1 inline-flex items-center gap-0.5 self-center rounded-sm bg-[#F5A623]/15 px-1 py-0.5 text-[8px] font-semibold uppercase tracking-wide text-[#B26A00]"
                      >
                        <Cpu size={8} /> algo
                      </span>
                    )}
                    {isVol && (
                      <span
                        data-testid={`vol-flag-${t.symbol}`}
                        title={`24h volume ${compactUsd(t.quoteVol)}`}
                        className="ml-1 inline-flex items-center self-center rounded-sm bg-[#0E7490]/15 px-1 py-0.5 text-[8px] font-semibold uppercase tracking-wide text-[#0E7490]"
                      >
                        vol
                      </span>
                    )}
                  </div>
                  <div className="mono tnum text-right text-zinc-700">{fmtPrice(t.price)}</div>
                  <div className={`mono tnum text-right ${up ? "text-[#00C805]" : "text-[#FF3B30]"}`}>
                    {fmtPct(t.change)}
                  </div>
                  <div className={`text-right px-1 ${flash}`}>
                    <div className="flex items-center justify-end gap-1.5">
                      {botPositions.has(t.symbol) && (
                        <Bot size={11} className={t.side === "buy" ? "text-[#00C805]" : "text-[#FF3B30]"} data-testid={`bot-flag-${t.symbol}`} />
                      )}
                      <span
                        data-testid={`side-${t.symbol}`}
                        className={`text-[9px] font-semibold uppercase tracking-wide ${t.side === "buy" ? "text-[#00C805]" : "text-[#FF3B30]"}`}
                      >
                        {t.side === "buy" ? "buying" : "selling"}
                      </span>
                      <span className={`mono tnum font-semibold ${isAlert ? "text-[#002FA7]" : "text-zinc-900"}`}>
                        {withCommas(t.trades)}
                      </span>
                    </div>
                  </div>
                  <div className="mono tnum text-right text-zinc-400">{withCommas(t.trades24h)}</div>
                  <div className="mono tnum text-right text-zinc-500">{compactUsd(t.quoteVol)}</div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Footer status */}
      <footer className="flex items-center gap-4 border-t border-zinc-200 bg-[#FAFAFA] px-4 py-1.5 mono text-[10px] text-zinc-400">
        <span data-testid="footer-total">
          {displayTokens.length} / {meta.totalPairs || 0} pairs
        </span>
        <span className="flex items-center gap-1">
          <ArrowUp size={10} className="text-[#00C805]" />/<ArrowDown size={10} className="text-[#FF3B30]" /> live tick
        </span>
        <span data-testid="footer-trades">
          Σ trades ({timeframe}): <b className="text-zinc-600">{withCommas(meta.totalTrades)}</b>
        </span>
        {alertThreshold && (
          <span data-testid="footer-alerts" className="flex items-center gap-1 text-[#002FA7]">
            <BellRing size={10} /> {alertCount} above {alertThreshold}
          </span>
        )}
        {algoOn && (
          <span data-testid="footer-algo" className="flex items-center gap-1 text-[#B26A00]">
            <Cpu size={10} /> {algoCount} algo
          </span>
        )}
        {volThreshold && (
          <span data-testid="footer-vol" className="flex items-center gap-1 text-[#0E7490]">
            {volAlertCount} ≥ {fmtVol(volThreshold / 1e6)}
          </span>
        )}
        {flipOn && (
          <span data-testid="footer-flip" className="flex items-center gap-1 text-zinc-600">
            <ArrowUp size={9} /><ArrowDown size={9} /> {flipCount} flips
          </span>
        )}
        <span className="ml-auto">
          history depth {meta.historyDepthSec ? Math.round(meta.historyDepthSec) + "s" : "0s"} · refresh 1s · src {meta.source || "binance fapi (USD-M Perp)"}
        </span>
      </footer>
      <Toaster position="bottom-right" toastOptions={{ className: "mono" }} />

      <BotPanel open={botOpen} onClose={() => setBotOpen(false)} />
      <HybridPanel open={hybridOpen} onClose={() => setHybridOpen(false)} />

      {/* Alert history slide-over */}
      {historyOpen && (
        <div className="fixed inset-0 z-40" data-testid="alert-history-panel">
          <div className="absolute inset-0 bg-black/20" onClick={() => setHistoryOpen(false)} />
          <div className="absolute right-0 top-0 flex h-full w-[400px] max-w-[90vw] flex-col border-l border-zinc-200 bg-white shadow-xl">
            <div className="flex items-center justify-between border-b border-zinc-200 px-4 py-3">
              <div className="flex items-center gap-2">
                <BellRing size={15} className="text-[#002FA7]" />
                <span className="font-heading text-[15px] font-bold tracking-tight text-zinc-900" style={{ fontWeight: 700 }}>
                  Alert History
                </span>
                <span className="mono text-[11px] text-zinc-400">{alertHistory.length}</span>
              </div>
              <div className="flex items-center gap-1">
                <button
                  data-testid="history-export-pdf"
                  onClick={exportPDF}
                  disabled={alertHistory.length === 0}
                  className="mono flex items-center gap-1 border border-zinc-200 px-2 py-1 text-[11px] text-zinc-600 hover:border-zinc-400 disabled:opacity-40 disabled:cursor-not-allowed"
                >
                  <Download size={12} /> PDF
                </button>
                <button
                  data-testid="history-clear"
                  onClick={() => setAlertHistory([])}
                  className="mono flex items-center gap-1 border border-zinc-200 px-2 py-1 text-[11px] text-zinc-600 hover:border-zinc-400"
                >
                  <Trash2 size={12} /> Clear
                </button>
                <button
                  data-testid="history-close"
                  onClick={() => setHistoryOpen(false)}
                  className="border border-zinc-200 p-1 text-zinc-600 hover:border-zinc-400"
                >
                  <X size={14} />
                </button>
              </div>
            </div>
            {/* Running Buy / Sell totals across all logged alerts */}
            <div className="grid grid-cols-2 border-b border-zinc-200" data-testid="alert-totals">
              <div data-testid="alert-buy-total" className="border-r border-zinc-200 px-4 py-2.5">
                <div className="mono text-[9px] uppercase tracking-wider text-[#00A004] flex items-center gap-1">
                  <ArrowUp size={10} /> Buying · total
                </div>
                <div data-testid="alert-buy-trades" className="mono tnum text-[16px] font-bold text-[#00A004] leading-tight">
                  {withCommas(alertTotals.buyTr)} <span className="text-[10px] font-normal text-zinc-400">tr</span>
                </div>
                <div data-testid="alert-buy-vol" className="mono tnum text-[11px] text-zinc-500">≈{compactUsd(alertTotals.buyVol)}</div>
              </div>
              <div data-testid="alert-sell-total" className="px-4 py-2.5">
                <div className="mono text-[9px] uppercase tracking-wider text-[#FF3B30] flex items-center gap-1">
                  <ArrowDown size={10} /> Selling · total
                </div>
                <div data-testid="alert-sell-trades" className="mono tnum text-[16px] font-bold text-[#FF3B30] leading-tight">
                  {withCommas(alertTotals.sellTr)} <span className="text-[10px] font-normal text-zinc-400">tr</span>
                </div>
                <div data-testid="alert-sell-vol" className="mono tnum text-[11px] text-zinc-500">≈{compactUsd(alertTotals.sellVol)}</div>
              </div>
            </div>
            {/* Net pressure bias */}
            <div data-testid="alert-bias" className="flex items-center gap-2 border-b border-zinc-200 bg-[#FAFAFA] px-4 py-1.5">
              {alertTotals.totVol > 0 ? (
                <>
                  <div className="flex h-1.5 flex-1 overflow-hidden rounded-full bg-zinc-200">
                    <div className="h-full bg-[#00C805]" style={{ width: `${Math.round(alertTotals.buyVol / alertTotals.totVol * 100)}%` }} />
                    <div className="h-full bg-[#FF3B30]" style={{ width: `${Math.round(alertTotals.sellVol / alertTotals.totVol * 100)}%` }} />
                  </div>
                  <span className={`mono text-[10px] font-semibold whitespace-nowrap ${alertTotals.sellLead ? "text-[#FF3B30]" : "text-[#00A004]"}`}>
                    Net → {alertTotals.sellLead ? "SELLING" : "BUYING"} {alertTotals.leadPct}%
                  </span>
                </>
              ) : (
                <span className="mono text-[10px] text-zinc-400">No alerts logged yet — arm an alert to accumulate totals</span>
              )}
            </div>
            {/* View switch: chronological log vs per-token totals */}
            <div className="flex border-b border-zinc-200 mono text-[11px]" data-testid="history-view-toggle">
              <button
                data-testid="history-view-log"
                onClick={() => setHistoryView("log")}
                className={`flex-1 py-1.5 transition-colors ${historyView === "log" ? "bg-zinc-900 text-white" : "text-zinc-600 hover:bg-zinc-100"}`}
              >
                Log
              </button>
              <button
                data-testid="history-view-token"
                onClick={() => setHistoryView("token")}
                className={`flex-1 border-l border-zinc-200 py-1.5 transition-colors ${historyView === "token" ? "bg-zinc-900 text-white" : "text-zinc-600 hover:bg-zinc-100"}`}
              >
                By token
              </button>
              <button
                data-testid="history-view-liq"
                onClick={() => setHistoryView("liq")}
                className={`flex-1 border-l border-zinc-200 py-1.5 transition-colors ${historyView === "liq" ? "bg-zinc-900 text-white" : "text-zinc-600 hover:bg-zinc-100"}`}
              >
                Liquidation
              </button>
            </div>
            <div className="scan-scroll flex-1 overflow-y-auto">
              {historyView === "liq" ? (
                <div data-testid="liq-view" className="px-3 py-3 space-y-3">
                  <div className="flex items-center justify-between">
                    <div>
                      <div className="mono text-[11px] font-semibold uppercase tracking-wider text-[#0E7490]">Predicted Liq Map</div>
                      <div className="mono text-[9px] text-zinc-400">5 exch · OI + funding + ratio · nearest wins → LONG/SHORT</div>
                    </div>
                    <button
                      data-testid="liq-toggle"
                      onClick={async () => { try { await axios.post(`${API}/bot/config`, { liqEnabled: !liq.enabled }); setLiq((p) => ({ ...p, enabled: !p.enabled })); } catch {} }}
                      className={`mono border px-2.5 py-1 text-[11px] font-semibold transition-colors ${liq.enabled ? "border-[#0E7490] bg-[#0E7490] text-white" : "border-zinc-300 text-zinc-500"}`}
                    >
                      {liq.enabled ? "ON" : "OFF"}
                    </button>
                  </div>
                  <div className="flex items-center justify-between">
                    <span className="mono text-[9px] uppercase tracking-wider text-[#0E7490] font-bold">● PREDICTED LIQ · before it happens</span>
                    <span data-testid="liq-hist-status" className="mono text-[8px] text-zinc-400">Diary {liq.histTotal != null ? liq.histTotal.toLocaleString() : 0} · {["binance", "bybit", "bitget", "gate"].filter((x) => liq.histSources && liq.histSources[x]).join(" ") || "connecting…"}</span>
                  </div>
                  <div className="flex gap-1" data-testid="liq-subtabs">
                    {[["predicted", "Predicted Map"], ["diary", "Diary Zones"]].map(([k, label]) => (
                      <button key={k} data-testid={`liq-sub-${k}`} onClick={() => setLiqSub(k)}
                        className={`mono flex-1 border py-1 text-[10px] font-bold uppercase tracking-wider transition-colors ${liqSub === k ? "border-[#0E7490] bg-[#0E7490] text-white" : "border-zinc-300 text-zinc-500 hover:border-[#0E7490]"}`}>
                        {label}
                      </button>
                    ))}
                  </div>
                  {liqSub === "diary" ? (
                    <div data-testid="liq-diary">
                      <div className="mono text-[9px] uppercase tracking-wider text-zinc-500 mb-1.5">Biggest recorded liquidation zones (per coin)</div>
                      {(!zones.coins || zones.coins.length === 0) ? (
                        <div className="mono text-[10px] text-zinc-400 p-2">No liquidations recorded yet. Zones build as real liquidations stream in from Binance, Bybit, Bitget &amp; Gate.io.</div>
                      ) : (
                        <div className="space-y-1.5" data-testid="liq-diary-rows">
                          {zones.coins.map((c) => {
                            const fi = (n) => n == null ? "—" : n >= 1e9 ? "$" + (n / 1e9).toFixed(2) + "B" : n >= 1e6 ? "$" + (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? "$" + (n / 1e3).toFixed(1) + "K" : "$" + Math.round(n);
                            const ago = (s) => s == null ? "" : s < 90 ? "just now" : s < 3600 ? Math.round(s / 60) + "m ago" : s < 86400 ? Math.round(s / 3600) + "h ago" : Math.round(s / 86400) + "d ago";
                            return (
                              <div key={c.coin} data-testid={`liq-zone-${c.coin}`} className="border border-zinc-200 p-2">
                                <div className="flex items-center justify-between">
                                  <span className="font-heading text-[12px] font-bold text-zinc-900">{c.coin}<span className="mono text-[9px] font-normal text-zinc-400">USDT</span></span>
                                  <span className="mono text-[9px] text-zinc-400">total {fi(c.coinTotal)}</span>
                                </div>
                                <div className="mt-1 space-y-0.5">
                                  {c.zones.map((z, i) => {
                                    const longLead = z.longUsd >= z.shortUsd;
                                    const pct = z.longUsd + z.shortUsd > 0 ? Math.round((longLead ? z.longUsd : z.shortUsd) / (z.longUsd + z.shortUsd) * 100) : 0;
                                    return (
                                      <div key={i} className="flex items-center justify-between leading-tight">
                                        <span className="mono text-[10px] text-zinc-800">{z.magnet ? "🔥 " : ""}{z.price} <span className="text-[8px] text-zinc-400">{z.hits}× · {ago(z.ageSec)}</span></span>
                                        <span className="mono text-[10px] font-semibold text-zinc-900">{fi(z.total)} <span className={`text-[8px] font-normal ${longLead ? "text-[#00A004]" : "text-[#FF3B30]"}`}>{pct}% {longLead ? "LONG" : "SHORT"}</span></span>
                                      </div>
                                    );
                                  })}
                                </div>
                              </div>
                            );
                          })}
                        </div>
                      )}
                      <div className="mono text-[8px] leading-relaxed text-zinc-400 mt-1.5">
                        Real liquidations recorded live from Binance, Bybit, Bitget &amp; Gate.io, grouped into ~0.5% price zones. 🔥 = a repeat magnet zone (3+ big hits). The side % shows whether longs or shorts got liquidated most in that zone.
                      </div>
                    </div>
                  ) : (<>
                  <div>
                    <div className="mono text-[9px] uppercase tracking-wider text-zinc-500 mb-1">Price levels (% from price)</div>
                    <div className="grid grid-cols-5 gap-1.5" data-testid="liq-pcts">
                      {[0.1, 0.3, 0.6, 0.9, 1, 3, 6, 9, 12, 15].map((p) => {
                        const on = (liq.pcts || []).map(Number).includes(p);
                        return (
                          <button key={p} data-testid={`liq-pct-${p}`}
                            onClick={async () => {
                              const cur = (liq.pcts || []).map(Number);
                              const next = on ? cur.filter((x) => x !== p) : [...cur, p];
                              const arr = next.length ? next : [1];
                              setLiq((pr) => ({ ...pr, pcts: arr }));
                              try { await axios.post(`${API}/bot/config`, { liqRangePcts: arr }); } catch {}
                            }}
                            className={`mono border py-1 text-[10px] font-bold transition-colors ${on ? "border-[#0E7490] bg-[#0E7490] text-white" : "border-zinc-300 text-zinc-600 hover:border-[#0E7490]"}`}>
                            {p}%
                          </button>
                        );
                      })}
                    </div>
                  </div>
                  {liq.meta && liq.meta.error ? (
                    <div data-testid="liq-error" className="mono text-[10px] leading-relaxed text-[#FF3B30] border border-red-200 bg-red-50 p-2">
                      Error: {liq.meta.error}
                    </div>
                  ) : !liq.enabled ? (
                    <div className="mono text-[10px] text-zinc-400 p-2">Turn ON to predict liquidation levels from live futures data (OI, funding, long/short ratio) across 5 exchanges.</div>
                  ) : liq.rows.length === 0 ? (
                    <div className="mono text-[10px] text-zinc-400 p-2">Computing predicted liquidations across 5 exchanges… levels appear as they load.</div>
                  ) : (
                    <div className="space-y-1.5" data-testid="liq-rows">
                      {liq.rows.map((r) => {
                        const fi = (n) => n == null ? "—" : n >= 1e9 ? "$" + (n / 1e9).toFixed(2) + "B" : n >= 1e6 ? "$" + (n / 1e6).toFixed(2) + "M" : n >= 1e3 ? "$" + (n / 1e3).toFixed(1) + "K" : "$" + Math.round(n);
                        const lvl = (x, dir) => (
                          <div key={x.pct} className="flex items-center justify-between leading-tight">
                            <span className="mono text-[10px] text-zinc-800">{x.magnet ? "🔥 " : ""}{dir === "up" ? "+" : "−"}{x.pct}% <span className="text-zinc-400">{x.price}</span></span>
                            <span className="mono text-[10px] font-semibold text-zinc-900">{fi(x.usd)}{x.histScore > 0 ? <span className="ml-1 text-[8px] font-normal text-[#0E7490]" title={`Liquidated ${x.hits}x before · ${fi(x.histTotal)} total`}>HS {x.histScore}</span> : null}</span>
                          </div>
                        );
                        return (
                          <div key={r.symbol} data-testid={`liq-row-${r.base}`} className="border border-zinc-200 p-2">
                            <div className="flex items-center justify-between">
                              <span className="font-heading text-[12px] font-bold text-zinc-900">{r.base}<span className="mono text-[9px] font-normal text-zinc-400">USDT</span></span>
                              <span className={`mono px-1.5 py-0.5 text-[10px] font-bold ${r.signal === "long" ? "bg-[#00A004] text-white" : "bg-[#FF3B30] text-white"}`}>
                                {r.signal === "long" ? "LONG ↑" : "SHORT ↓"}
                              </span>
                            </div>
                            <div className="mono text-[9px] text-zinc-400 mt-0.5">price {r.price}{r.sources ? ` · ${r.sources}/5 exch` : ""}</div>
                            <div className="mt-1.5 space-y-1">
                              <div data-testid={`liq-up-${r.base}`}>
                                <div className="mono text-[8px] uppercase tracking-wider text-[#FF3B30] mb-0.5">Liq Up · SHORTs at risk</div>
                                {r.up && r.up.length ? r.up.map((x) => lvl(x, "up")) : <div className="mono text-[9px] text-zinc-300">none in range</div>}
                              </div>
                              <div data-testid={`liq-down-${r.base}`} className="pt-1 border-t border-zinc-100">
                                <div className="mono text-[8px] uppercase tracking-wider text-[#00A004] mb-0.5">Liq Down · LONGs at risk</div>
                                {r.down && r.down.length ? r.down.map((x) => lvl(x, "down")) : <div className="mono text-[9px] text-zinc-300">none in range</div>}
                              </div>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                  <div className="mono text-[8px] leading-relaxed text-zinc-400">
                    PREDICTED liquidations (before they happen) from free futures data — Open Interest, funding, long/short &amp; top-trader ratio, taker flow — across Binance, Bybit, Gate.io, Bitget &amp; BingX. OI is spread over 5–100x leverage tiers (non-equal), tilted by funding/top-trader/taker, then boosted by the History Diary (🔥 = repeat magnet zone, HS = History Score). Nearest level wins → upper nearer LONG, lower nearer SHORT. Display only.
                  </div>
                  </>)}
                </div>
              ) : alertHistory.length === 0 ? (
                <div data-testid="history-empty" className="flex h-40 items-center justify-center px-6 text-center mono text-[12px] text-zinc-400">
                  No alerts logged yet. Arm a threshold from the Alerts menu; every token that crosses it will appear here.
                </div>
              ) : historyView === "token" ? (
                tokenTotals.map((e) => (
                  <div
                    key={e.base}
                    data-testid={`token-total-${e.base}`}
                    className="border-b border-zinc-100 px-4 py-2.5"
                  >
                    <div className="flex items-center justify-between">
                      <span className="font-heading text-[13px] font-bold text-zinc-900">
                        {e.base}USDT<span className="mono text-[10px] font-normal text-zinc-400"> Perp</span>
                      </span>
                      <span className={`mono text-[10px] font-semibold ${e.sellLead ? "text-[#FF3B30]" : "text-[#00A004]"}`}>
                        {e.sellLead ? "SELLING" : "BUYING"}
                      </span>
                    </div>
                    <div className="mt-1 grid grid-cols-2 gap-3">
                      <div data-testid={`token-buy-${e.base}`}>
                        <div className="mono text-[9px] uppercase tracking-wider text-[#00A004]">Bought</div>
                        <div className="mono tnum text-[13px] font-bold text-[#00A004] leading-tight">{withCommas(e.buyTr)} <span className="text-[9px] font-normal text-zinc-400">tr</span></div>
                        <div className="mono tnum text-[10px] text-zinc-500">≈{compactUsd(e.buyVol)}</div>
                      </div>
                      <div data-testid={`token-sell-${e.base}`}>
                        <div className="mono text-[9px] uppercase tracking-wider text-[#FF3B30]">Sold</div>
                        <div className="mono tnum text-[13px] font-bold text-[#FF3B30] leading-tight">{withCommas(e.sellTr)} <span className="text-[9px] font-normal text-zinc-400">tr</span></div>
                        <div className="mono tnum text-[10px] text-zinc-500">≈{compactUsd(e.sellVol)}</div>
                      </div>
                    </div>
                    <div className="mt-1.5 flex h-1 overflow-hidden rounded-full bg-zinc-200">
                      <div className="h-full bg-[#00C805]" style={{ width: `${e.totVol > 0 ? Math.round(e.buyVol / e.totVol * 100) : 50}%` }} />
                      <div className="h-full bg-[#FF3B30]" style={{ width: `${e.totVol > 0 ? Math.round(e.sellVol / e.totVol * 100) : 50}%` }} />
                    </div>
                  </div>
                ))
              ) : (
                alertHistory.map((h, i) => (
                  <div
                    key={h.id}
                    data-testid={`history-item-${i}`}
                    className="flex items-center gap-3 border-b border-zinc-100 px-4 py-2 hover:bg-zinc-50"
                  >
                    <div className="mono text-[10px] text-zinc-400 w-16 shrink-0">{fmtClock(h.ts)}</div>
                    <div className="flex-1 min-w-0">
                      <div className="mono text-[13px] font-semibold text-zinc-900 flex items-center gap-1">
                        {botPositions.has(h.symbol) && (
                          <Bot size={11} className="text-[#00C805]" data-testid={`history-bot-flag-${h.symbol}`} />
                        )}
                        {h.base}USDT<span className="text-[10px] text-zinc-300"> Perp</span>
                        {h.kind === "algo" && (
                          <span className="inline-flex items-center gap-0.5 rounded-sm bg-[#F5A623]/15 px-1 text-[8px] font-semibold uppercase text-[#B26A00]"><Cpu size={8} /> algo</span>
                        )}
                        {h.kind === "volume" && (
                          <span className="inline-flex items-center rounded-sm bg-[#0E7490]/15 px-1 text-[8px] font-semibold uppercase text-[#0E7490]">vol</span>
                        )}
                        {h.kind === "flip" && (
                          <span className="inline-flex items-center rounded-sm bg-zinc-900/10 px-1 text-[8px] font-semibold uppercase text-zinc-700">flip</span>
                        )}
                      </div>
                      <div className="mono text-[10px] text-zinc-400 truncate">
                        {h.kind === "threshold" ? `crossed ≥ ${h.threshold}` : h.reason} · {h.timeframe} · <span className={h.side === "buy" ? "text-[#00C805]" : "text-[#FF3B30]"}>{h.side === "buy" ? "buying" : "selling"}</span>
                      </div>
                    </div>
                    <div className="text-right">
                      <div className="mono tnum text-[13px] font-semibold text-[#002FA7]">{withCommas(h.trades)}</div>
                      <div className={`mono tnum text-[10px] ${h.change >= 0 ? "text-[#00C805]" : "text-[#FF3B30]"}`}>
                        {fmtPct(h.change)}
                      </div>
                      <div data-testid={`history-vol-${i}`} className="mono tnum text-[10px] text-zinc-400">
                        24h vol {compactUsd(h.volume)}
                      </div>
                      <div data-testid={`history-tradevol-${i}`} className="mono tnum text-[10px] text-[#0E7490]" title={`≈ USD volume of the ${withCommas(h.trades)} trades counted in ${h.timeframe}`}>
                        ≈{compactUsd(h.tradeVol)} · {withCommas(h.trades)} tr
                      </div>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
