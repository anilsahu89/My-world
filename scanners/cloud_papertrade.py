#!/usr/bin/env python3
"""Stateless GitHub Actions paper trader for NSE O=L/O=H + F3 and Gold/BTC.

The committed JSON state is the ledger. Each Actions run reads it, updates
positions once, and writes the dashboard snapshots consumed by paper.html.
No credentials, Mac, or manual steps required — this is the primary engine;
the Mac install is a retired fallback.

NSE rules = the tuned local engine (parity since 2026-09-20):
  entry cutoff 09:45 · square-off 15:00 · max 5/setup by est. volume
  O=L needs est. volume >= 3.0x avg20 (PF 8.1 backtest) · O=H >= 1.5x —
  cap RESTORED 2026-10-01: the cap-free live run 28-30 Sep confirmed the
  volume-gated picks are fewer but better (owner decision: minimise trade
  count / cut losses). Unlike the 09-20 version, a throttled 30d history
  now flags vol_known=False and the blocked picks are counted in the
  snapshot (vol_blocked) instead of silently zeroing vol_ratio.
  SL = 0.5% beyond day low/high · NIFTY-direction gate on both legs
  2026-09-28 opening-candle experiment (monitored for a week):
    entries 09:30-09:45 (v3 17 Nov; was 09:20) · primary stop is a
    5-min candle CLOSE beyond the opening low/high captured at entry
    (CANDLE-CLOSE); the buffered tick SL stays as backstop
  VWAP extreme gate: O=L only while price is still BELOW VWAP, O=H only
    while still ABOVE it — a stock that crossed VWAP has failed the OH/OL
    condition (owner fix 4 Nov; October: -1,755 -> +1,150 on the same trades)
  SL widened 0.5% -> 1.0% beyond the day extreme; TSTOP (10:45) removed —
    hold to the 15:00 square-off (NK's original hold-to-close design)
  stock-trend AUDIT only (blocks removed 4 Nov — forfeited winners);
  re-entry only after CANDLE-CLOSE exits, never after a hard SL
  F3 first-3-candle scan 12:20-13:30, NIFTY-gated, top 5 by drive
"""
from __future__ import annotations

import argparse
import io
import json
import math
import subprocess
import sys
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import yfinance as yf

import telegram_notify

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
IST = ZoneInfo("Asia/Kolkata")
NSE_STATE = DATA / "cloud_paper_ol_state.json"
GC_STATE = DATA / "cloud_paper_gc_state.json"
NSE_SNAPSHOT = DATA / "paper_ol.json"
GC_SNAPSHOT = DATA / "paper_gc.json"
VOL_AVG_CACHE = DATA / "vol_avg20.json"   # avg20 volumes, built from bhavcopies

NSE_CAPITAL = 10_000.0
NSE_TOL = 0.10
NSE_MIN_PRICE = 50.0
NSE_MIN_VOL = 1.5              # alerts-page split only (full-day-estimate scale)
NSE_MIN_VOL_OL = 3.0           # legacy value, no longer used for entries
# 15 Oct 2026 — ENTRY volume gate rebuilt. The old gate (O=L 3.0x / O=H 1.5x
# of a "full-day estimate", cumulative volume / 0.20-floor session fraction)
# needed ~60% of a whole day's average volume to trade inside the first
# 10-30 minutes — essentially never — and on the Kite/Angel feeds the ratio
# was never computed at all (vol_known unset -> every pick "no_vol_data").
# New gate: RVOL = cumulative volume so far / (avg20 x share of a normal
# day's volume expected by this time). 1.0 = a normal session. Deliberately
# LOW to start trading again; vol_audit in the snapshot logs every
# candidate's RVOL so the thresholds can be tuned from real data.
NSE_RVOL_OL = 1.5              # v3 17 Nov: raised 1.3 -> 1.5 (strategy-page backtest edge needs >=1.5x)
NSE_RVOL_OH = 1.5              # v3 17 Nov: raised 1.0 -> 1.5 (1.0 was ~no filter)
# cumulative share of a normal day's volume traded N minutes after 09:15
# IST — an ASSUMED U-shaped NSE profile (tune with vol_audit data)
VOL_PROFILE = [(0, 0.0), (5, 0.05), (10, 0.08), (15, 0.11), (30, 0.17),
               (45, 0.22), (60, 0.26), (120, 0.40), (240, 0.65), (375, 1.0)]
NSE_MAX_PER_SETUP = 3          # v3 17 Nov: top-3 by RVOL per setup (was 5)
# v3 17 Nov (ledger deep-dive, 165 O=L/O=H trades): entries before 09:30 lost
# ~-1,700 of the -2,292 total; stops (median 1.55% away) cost ~2x the avg win.
NSE_ENTRY_START = time(9, 30)  # was 09:20
NSE_MAX_STOP_PCT = 1.5         # skip setups whose candle stop is > this % from entry
RULES_VERSION = "v3-17nov"     # tagged on every new trade so before/after is separable
NSE_ENTRY_CUTOFF = time(9, 45)
NSE_TIME_STOP = time(10, 45)  # scratch ol longs not in profit by now
NSE_SQUARE_OFF = time(15, 0)
NSE_REENTRY = True             # re-entry after a stopped O=L/O=H trade
NSE_REENTRY_MAX = 1            # max re-entries (was 2)
NSE_REENTRY_OL = False         # O=L: no re-entry
NSE_MAX_LOSS = 100.0           # INR hard cap risk per name
F3_WINDOW = (time(12, 20), time(13, 30))
F3_MAX_TRADES = 3              # quality over quantity (was 5)
F3_MIN_DRIVE = 0.4             # min drive % for First-3

GC_MARKETS = {"GOLD": "GC=F", "BTC": "BTC-USD"}
GC_CAPITAL = 60.0
GC_TOL = 0.001

# 23 Dec 2026 (owner): no new O=L/O=H (NSE, Gold/BTC) entries or re-entries.
# Open trades are still managed to SL / square-off. True re-enables.
NSE_OLOH_ENABLED = False
GC_OLOH_ENABLED = False


def now() -> datetime:
    return datetime.now(IST)


def expected_volume_fraction(moment: datetime) -> float:
    """Share of a normal day's volume expected to have traded by `moment`
    (linear interpolation over VOL_PROFILE, floored so a 09:15 print can't
    divide by ~0)."""
    mins = (moment.hour * 60 + moment.minute + moment.second / 60) - 555
    if mins >= VOL_PROFILE[-1][0]:
        return 1.0
    prev_m, prev_f = VOL_PROFILE[0]
    for m, f in VOL_PROFILE[1:]:
        if mins <= m:
            span = m - prev_m
            frac = prev_f + (f - prev_f) * ((mins - prev_m) / span if span else 1.0)
            return max(0.03, frac)
        prev_m, prev_f = m, f
    return 1.0


def read_json(path: Path, fallback):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return fallback


def write_json(path: Path, value) -> None:
    path.write_text(json.dumps(value, indent=1, ensure_ascii=False) + "\n")


def empty_state() -> dict:
    return {"version": 1, "next_id": 1, "trades": [], "seeded": False}


def flatten(frame):
    if frame is None or frame.empty:
        return frame
    if getattr(frame.columns, "nlevels", 1) > 1:
        frame.columns = frame.columns.get_level_values(0)
    return frame.dropna(how="all")


def nifty_bias() -> int:
    """+1 above day open, -1 below, 0 unknown. Longs need +1, shorts -1."""
    try:
        frame = flatten(yf.download("^NSEI", period="1d", interval="15m",
                                    progress=False, threads=False,
                                    auto_adjust=False))
        if frame is None or frame.empty:
            return 0
        return 1 if float(frame["Close"].iloc[-1]) > float(frame["Open"].iloc[0]) else -1
    except Exception:
        return 0


FEED_NAME = "yahoo"            # set per run: "angel" when SmartAPI answered


def nse_symbols() -> list[str]:
    """Scan universe — NIFTY-500 (owner, 9 Oct: was NSE-200; the 3x volume
    gate and Rs50 floor stay, so the tail's illiquid names self-filter).
    Falls back to the old 200 list if the 500 file is missing."""
    f500 = DATA / "nifty500_symbols.csv"
    if f500.exists():
        syms = []
        for row in f500.read_text().splitlines()[1:]:
            f = row.split(",")
            if len(f) >= 4 and f[3].strip() == "EQ":
                syms.append(f[2].strip().upper())
        if len(syms) >= 400:
            return syms
    rows = (DATA / "nse200_symbols.csv").read_text().splitlines()
    return [row.strip().split(",")[0] for row in rows[1:] if row.strip()]


_YAHOO_FALLBACK_ALERTED = False


def _yahoo_fallback_alert(kite_cfg: bool, angel_cfg: bool) -> None:
    """Tell the owner a market-hours poll ran on the delayed feed — but
    only when it is real news: a real-time feed WAS configured and failed.
    Off-hours polls on Yahoo are normal (Angel throttles overnight), an
    unconfigured feed is never 'down', and a file stamp throttles repeats
    to one alert per 30 minutes across runs."""
    moment = now()
    if moment.weekday() >= 5 or not (time(9, 15) <= moment.time() <= time(15, 30)):
        return
    down = []
    if kite_cfg:
        down.append("Kite")
    if angel_cfg:
        down.append("Angel One")
    if not down:                      # pre-Kite normal state: angel not set up
        return
    import time as _t
    stamp = DATA / ".feed_alert_ts"
    try:
        if stamp.exists() and _t.time() - float(stamp.read_text() or 0) < 1800:
            return
        stamp.write_text(str(_t.time()))
    except Exception:
        pass
    try:
        import telegram_notify
        # owner directive 15 Oct: Telegram carries ONLY trade open/close
        # events. Feed health is a console/status matter, not an alert.
        print(f"feed fallback active (market hours): {' + '.join(down)} — "
              f"retry next poll; fills approximate meanwhile", flush=True)
    except Exception:
        pass


def _attach_volume(quotes: dict[str, dict]) -> None:
    """Give real-time (Kite / Angel) quotes the volume fields the entry gate
    needs. Those feeds return cumulative day volume but never set vol_known /
    vol_ratio, so since they took over every O=L/O=H pick was rejected as
    'no_vol_data'. avg20 comes from the bhavcopy-built cache (no network);
    vol_ratio is RVOL vs the time-of-day expectation. Never raises."""
    try:
        moment = now()
        frac = expected_volume_fraction(moment)
        cache = read_json(VOL_AVG_CACHE, {})
        today = moment.date()
        for symbol, q in quotes.items():
            q["vol_known"], q["vol_ratio"] = False, 0.0
            c = cache.get(symbol)
            try:
                age = (today - datetime.strptime(c.get("asof", ""), "%Y-%m-%d").date()).days
                avg = float(c.get("avg") or 0)
            except (ValueError, AttributeError, TypeError):
                continue
            if 0 <= age <= 10 and avg > 0:
                q["vol_known"], q["vol_src"] = True, "cache"
                q["vol_ratio"] = float(q.get("volume") or 0) / (avg * frac)
                # entry liquidity floor (avg_vol20 >= 500k) reads this key;
                # Kite/Angel quotes never carried it, so every O=L/O=H pick
                # was silently dropped after the RVOL gate
                q["avg_vol20"] = round(avg, 0)
    except Exception as e:
        print(f"attach volume failed: {e}", flush=True)


def nse_quotes() -> dict[str, dict]:
    """Live day-OHLC quotes for the universe, layered so the desk never
    skips a poll over auth: Kite Connect (real-time, TOTP auto-login) ->
    Angel SmartAPI (real-time) -> Yahoo (delayed). Whichever answers sets
    FEED_NAME for the portal badge. Until Kite keys arrive the layer stays
    dormant and Angel serves exactly as before."""
    global FEED_NAME, _YAHOO_FALLBACK_ALERTED
    kite_cfg = angel_cfg = False
    try:
        import kite_feed
        kite_cfg = kite_feed.available()
        if kite_cfg:
            q = kite_feed.quotes(nse_symbols())
            if len(q) >= 100:            # healthy universe coverage
                FEED_NAME = "kite"
                _attach_volume(q)
                return q
    except Exception as e:
        print(f"kite feed unavailable, falling back to angel/yahoo: {e}")
    try:
        import angel_feed
        angel_cfg = angel_feed.available()
        if angel_cfg:
            q = angel_feed.quotes(nse_symbols())
            if len(q) >= 100:
                FEED_NAME = "angel"
                _attach_volume(q)
                return q
    except Exception as e:
        print(f"angel feed unavailable, falling back to yahoo: {e}")
    FEED_NAME = "yahoo"
    if not _YAHOO_FALLBACK_ALERTED:
        _YAHOO_FALLBACK_ALERTED = True
        _yahoo_fallback_alert(kite_cfg, angel_cfg)
    return _yahoo_quotes()


def _yahoo_quotes() -> dict[str, dict]:
    symbols = nse_symbols()
    quotes: dict[str, dict] = {}
    for chunk_start in range(0, len(symbols), 150):
      symbols_c = symbols[chunk_start:chunk_start + 150]
      tickers = [f"{symbol}.NS" for symbol in symbols_c]
      try:
        bars = yf.download(tickers, period="2d", interval="1d", group_by="ticker",
                           progress=False, threads=True, auto_adjust=False)
      except Exception:
        continue
      for symbol, ticker in zip(symbols_c, tickers):
        try:
            frame = flatten(bars[ticker].copy())
            if frame is None or len(frame) < 2:
                continue
            latest, previous = frame.iloc[-1], frame.iloc[-2]
            o, h, low, ltp = (float(latest[k]) for k in ("Open", "High", "Low", "Close"))
            if not all(math.isfinite(v) and v > 0 for v in (o, h, low, ltp)):
                continue
            quotes[symbol] = {"open": o, "high": h, "low": low, "ltp": ltp,
                              "volume": float(latest.get("Volume", 0)),
                              "prev_close": float(previous["Close"])}
        except (KeyError, TypeError, ValueError):
            continue
    candidates = [s for s, q in quotes.items()
                  if abs(q["open"] - q["low"]) <= min(NSE_TOL, q["open"] * 0.0005)
                  or abs(q["high"] - q["open"]) <= min(NSE_TOL, q["open"] * 0.0005)]
    if not candidates:
        return quotes
    volume_bars = yf.download([f"{s}.NS" for s in candidates], period="30d", interval="1d",
                              group_by="ticker", progress=False, threads=True, auto_adjust=False)
    session_fraction = expected_volume_fraction(now())
    vol_cache = read_json(VOL_AVG_CACHE, {})
    cache_dirty = False
    today_iso = now().date().isoformat()
    for symbol in candidates:
        quote = quotes[symbol]
        quote["vol_known"] = False
        average, source = 0.0, ""
        try:
            frame = flatten(volume_bars[f"{symbol}.NS"].copy())
            history = frame["Volume"].iloc[:-1].tail(20)
            average = float(history.mean()) if len(history) else 0.0
            # <5 history bars = throttled/partial download, not a real
            # avg20 — fall back to the bhavcopy-built cache below
            if len(history) >= 5 and average > 0:
                source = "yahoo"
        except (KeyError, TypeError, ValueError):
            average = 0.0
        if source == "yahoo":
            vol_cache[symbol] = {"avg": round(average, 0), "asof": today_iso}
            cache_dirty = True
        else:
            # avg20 is a 20-DAY average — a copy a few days old is still a
            # genuine volume baseline; a throttle must not veto every entry
            cached = vol_cache.get(symbol)
            try:
                age = (now().date()
                       - datetime.strptime(cached.get("asof", ""), "%Y-%m-%d").date()).days
            except ValueError:
                age = 9999
            if cached and 0 <= age <= 10:
                average = float(cached["avg"])
                source = "cache"
        quote["vol_known"] = bool(average > 0 and source)
        quote["vol_src"] = source
        quote["vol_ratio"] = (quote["volume"] / (average * session_fraction)
                              if quote["vol_known"] else 0.0)
        # stock-level 20-SMA (excl. today's forming bar) for the entry
        # trend filter — owner fix 3 Nov: October's worst OH shorts (ZEEL
        # -324, ABDL -246, JSWDULUX -166) were shorts into stocks already
        # in their own uptrend
        closes_hist = frame["Close"].iloc[:-1].tail(20)
        if len(closes_hist) >= 10:
            quote["sma20"] = round(float(closes_hist.mean()), 2)
        vols_hist = frame["Volume"].iloc[:-1].tail(20)
        if len(vols_hist) >= 10:
            quote["avg_vol20"] = round(float(vols_hist.mean()), 0)
    if cache_dirty:
        write_json(VOL_AVG_CACHE, vol_cache)
    return quotes


def close(trade: dict, price: float, reason: str, stamp: str) -> None:
    sign = 1 if trade["side"] == "BUY" else -1
    trade.update({"status": "CLOSED", "exit_price": round(price, 2),
                  "exit_time": stamp, "reason": reason,
                  "pnl": round(sign * (price - trade["entry_price"]) * trade["qty"], 2)})
    desk = "Gold/BTC" if trade.get("session") else "O=L/O=H"
    emoji = "✅" if trade["pnl"] > 0 else "🛑"
    try:
        telegram_notify.notify(
            f"{emoji} CLOSE · {desk} ({reason})\n"
            f"{trade['side']} {trade['symbol']} · qty {trade['qty']}\n"
            f"entry {'$' if trade.get('session') else '₹'}"
            f"{trade['entry_price']:,.2f} → exit "
            f"{'$' if trade.get('session') else '₹'}{price:,.2f}\n"
            f"P&L {'$' if trade.get('session') else '₹'}{trade['pnl']:,.2f}")
    except Exception:
        pass


def _watch_reentry(state: dict, trade: dict, today: str, stamp: str) -> None:
    """Arm a re-entry watch after a CANDLE-CLOSE exit only. Owner fix 3 Nov:
    a hard SL no longer arms re-entry (re-entering a stopped trade doubled
    October losses). TSTOP/EOD never re-enter. The
    watch level is the stopped trade's candle_stop (the opening O=L/O=H price
    for a fresh trade). Owner-approved 2026-10-01; backtested in
    papertrade_ol/analysis (see REENTRY_TEST_NOTES.md)."""
    if not NSE_REENTRY or trade.get("setup") not in ("ol", "oh"):
        return
    if trade.get("setup") == "ol" and not NSE_REENTRY_OL:
        return
    if trade.get("reason") not in ("SL", "CANDLE-CLOSE"):
        return
    armed = {"symbol": trade["symbol"], "setup": trade["setup"],
             "side": trade["side"], "level": trade["candle_stop"],
             "stopped_at": stamp, "date": today}
    state["reentry_watch"] = [w for w in state.get("reentry_watch", [])
                              if not (w.get("symbol") == armed["symbol"]
                                      and w.get("setup") == armed["setup"])]
    state["reentry_watch"].append(armed)


def _fire_reentries(state: dict, moment: datetime, bars, watches: list) -> None:
    """Re-enter the same side when a completed 5-min candle CLOSES back beyond
    the stopped level; fill at that candle's close (same convention as the
    CANDLE-CLOSE exit fill); candle_stop/sl recomputed from the running day
    extreme exactly like a fresh entry."""
    import pandas as pd
    today = moment.date().isoformat()
    for w in list(watches):
        used = sum(1 for t in state["trades"]
                   if t.get("date") == today and t.get("symbol") == w["symbol"]
                   and t.get("setup") == w["setup"] and t.get("reentry_seq"))
        if used >= NSE_REENTRY_MAX:
            if w in state["reentry_watch"]:
                state["reentry_watch"].remove(w)
            continue
        try:
            frame = flatten(bars[f"{w['symbol']}.NS"].copy())
        except (KeyError, TypeError, ValueError):
            continue
        if frame is None or frame.empty:
            continue
        stopped = datetime.strptime(w["stopped_at"], "%H:%M:%S").time()
        for ts, row in frame.iterrows():
            end = (ts + pd.Timedelta(minutes=5)).time()
            if end <= stopped or end >= NSE_SQUARE_OFF:
                continue                       # post-stop, pre-square-off only
            c = float(row["Close"])
            if not math.isfinite(c):
                continue
            if (w["side"] == "BUY" and c > w["level"]) or \
                    (w["side"] == "SELL" and c < w["level"]):
                through = frame[frame.index <= ts]
                candle_stop = round(float(through["Low"].min()) if w["side"] == "BUY"
                                    else float(through["High"].max()), 2)
                sl = round(candle_stop * (0.995 if w["side"] == "BUY" else 1.005), 2)
                qty = int(NSE_CAPITAL / c) if c > 0 else 0
                if w in state["reentry_watch"]:
                    state["reentry_watch"].remove(w)
                if qty < 1:
                    break
                state["trades"].append({
                    "id": state["next_id"], "date": today, "setup": w["setup"],
                    "symbol": w["symbol"], "side": w["side"], "qty": qty,
                    "entry_time": moment.strftime("%H:%M:%S"),
                    "entry_price": round(c, 2),
                    "candle_stop": candle_stop, "sl_price": sl,
                    "reentry_seq": used + 1, "reentry_level": w["level"],
                    "exit_time": None, "exit_price": None, "reason": None,
                    "pnl": None, "status": "OPEN", "feed": FEED_NAME})
                state["next_id"] += 1
                try:
                    telegram_notify.notify(
                        f"⚡ RE-ENTRY {used + 1} · O=L/O=H ({w['setup'].upper()})\n"
                        f"{w['side']} {w['symbol']} · qty {qty}\n"
                        f"entry ₹{c:,.2f} (candle close) · SL ₹{sl:,.2f}")
                except Exception:
                    pass
                break


def manage_nse(state: dict, quotes: dict, moment: datetime) -> None:
    today, stamp = moment.date().isoformat(), moment.strftime("%H:%M:%S")
    for trade in [t for t in state["trades"] if t.get("status") == "OPEN"]:
        stale = trade.get("date") != today
        quote = quotes.get(trade["symbol"])
        if not quote:
            continue
        if stale:
            # intraday trade whose square-off day was missed (relay died,
            # cron dropped) — it must never survive into later sessions;
            # close at the first price we can see, flagged EOD-LATE
            close(trade, quote["ltp"], "EOD-LATE", stamp)
            continue
        # strict-breach: SL sits 0.5% beyond the day extreme at entry, so the
        # cumulative-extreme check only fires on a genuinely NEW extreme
        sl_hit = quote["low"] <= trade["sl_price"] if trade["side"] == "BUY" \
            else quote["high"] >= trade["sl_price"]
        if sl_hit:
            # no re-entry after a hard SL (owner fix 3 Nov: re-entering a
            # stopped trade doubled October losses — ZEEL -99 then -224)
            close(trade, trade["sl_price"], "SL", stamp)
        elif moment.time() >= NSE_SQUARE_OFF:
            close(trade, quote["ltp"], "EOD", stamp)
        elif trade.get("setup") in ("ol", "oh"):
            # v3: record the price at the first tick >= 12:00/12:30/13:00 so a
            # midday exit can be replayed from real fills (observation only)
            for key, hhmm in (("mark_1200", time(12, 0)), ("mark_1230", time(12, 30)),
                              ("mark_1300", time(13, 0))):
                if moment.time() >= hhmm and key not in trade and quote.get("ltp"):
                    trade[key] = round(float(quote["ltp"]), 2)
        # TSTOP (10:45 scratch) removed — owner fix 4 Nov: it cost -135 in
        # October and scratched longs that sometimes closed positive at EOD


def candle_close_exits(state: dict, moment: datetime) -> None:
    """2026-09-28 opening-candle stop: an O=L long exits when a COMPLETED
    5-min candle CLOSES below the opening low captured at entry; an O=H
    short when one closes above the opening high. The tick-level SL in
    manage_nse stays as the disaster backstop. Candle data via Yahoo
    (delayed a few minutes); exits are stamped at the candle's close."""
    import pandas as pd
    today = moment.date().isoformat()
    live = [t for t in state["trades"]
            if t.get("status") == "OPEN" and t.get("date") == today
            and t.get("setup") in ("ol", "oh") and t.get("candle_stop")]
    watches = [w for w in state.get("reentry_watch", [])
               if w.get("date") == today] if NSE_REENTRY and NSE_OLOH_ENABLED else []
    state["reentry_watch"] = watches
    if not live and not watches:
        return
    tickers = sorted({f"{t['symbol']}.NS" for t in live}
                     | {f"{w['symbol']}.NS" for w in watches})
    try:
        bars = yf.download(tickers, period="1d",
                           interval="5m", group_by="ticker", progress=False,
                           threads=True, auto_adjust=False, prepost=False)
    except Exception as e:
        print(f"candle fetch failed: {e}")
        return
    for trade in live:
        if trade["status"] != "OPEN":
            continue
        try:
            frame = flatten(bars[f"{trade['symbol']}.NS"].copy())
            if frame is None or frame.empty:
                continue
            cut = datetime.strptime(trade["entry_time"], "%H:%M:%S").time()
            for ts, row in frame.iterrows():
                end = (ts + pd.Timedelta(minutes=5)).time()
                if end > moment.time() or end <= cut:   # complete + post-entry
                    continue
                c = float(row["Close"])
                if not math.isfinite(c):
                    continue
                if (trade["side"] == "BUY" and c < trade["candle_stop"]) or \
                        (trade["side"] == "SELL" and c > trade["candle_stop"]):
                    close(trade, c, "CANDLE-CLOSE", end.strftime("%H:%M:%S"))
                    _watch_reentry(state, trade, today, end.strftime("%H:%M:%S"))
                    break
        except (KeyError, TypeError, ValueError):
            continue
    if watches:
        _fire_reentries(state, moment, bars, watches)


def _vol_block(state: dict, today: str, setup: str, symbol: str, reason: str) -> None:
    """Record an O=L/O=H pick rejected by the volume cap (daily, deduped).
    Surfaced in the snapshot as vol_blocked so a zero-trade day is
    explainable at a glance instead of silently empty."""
    vb = state.get("vol_blocked") or {}
    if vb.get("date") != today:
        vb = {"date": today,
              "ol": {"low_vol": [], "no_vol_data": []},
              "oh": {"low_vol": [], "no_vol_data": []}}
        state["vol_blocked"] = vb
    bucket = vb.setdefault(setup, {"low_vol": [], "no_vol_data": []})
    if symbol not in bucket.setdefault(reason, []):
        bucket[reason].append(symbol)


def _vol_audit(state: dict, today: str, setup: str, symbol: str, rvol: float) -> None:
    """Keep the day's best RVOL per O=L/O=H candidate (open==low / open==high
    within tolerance) so the volume thresholds can be tuned from real
    numbers instead of guesses. Surfaced top-15 in the snapshot."""
    va = state.get("vol_audit") or {}
    if va.get("date") != today:
        va = {"date": today, "ol": {}, "oh": {}}
        state["vol_audit"] = va
    bucket = va.setdefault(setup, {})
    bucket[symbol] = round(max(float(rvol or 0), bucket.get(symbol, 0.0)), 2)


def _trend_block(state: dict, today: str, setup: str, symbol: str) -> None:
    """Record an O=L/O=H pick rejected by the stock-trend filter (owner
    fix 3 Nov: only long O=L above the stock's own 20-SMA, only short
    O=H below it). Daily, deduped; surfaced in the snapshot."""
    tb = state.get("trend_blocked") or {}
    if tb.get("date") != today:
        tb = {"date": today, "ol": [], "oh": []}
        state["trend_blocked"] = tb
    bucket = tb.setdefault(setup, [])
    if symbol not in bucket:
        bucket.append(symbol)


def _stop_block(state: dict, today: str, setup: str, symbol: str, stop_pct: float) -> None:
    """v3: O=L/O=H pick skipped because its candle stop is wider than
    NSE_MAX_STOP_PCT from the entry price. Daily, deduped; surfaced in the
    snapshot with the stop distance so the cap can be tuned."""
    sb = state.get("stop_blocked") or {}
    if sb.get("date") != today:
        sb = {"date": today, "ol": {}, "oh": {}}
        state["stop_blocked"] = sb
    sb.setdefault(setup, {})[symbol] = round(stop_pct, 2)


def _vwap_map(symbols: list) -> dict:
    """VWAP (09:15 -> now) from today's 5-min bars, per symbol. The O=L/O=H
    extreme gate needs the intraday anchor; bars come from the same source
    candle_close_exits already uses."""
    try:
        px = yf.download([f"{s}.NS" for s in symbols], period="1d",
                         interval="5m", group_by="ticker", progress=False,
                         threads=True, auto_adjust=False, prepost=False)
        out = {}
        for s in symbols:
            try:
                day = px[f"{s}.NS"].dropna(subset=["Close"]).between_time("09:15", "15:30")
                if len(day) < 2:
                    continue
                tp = (day["High"] + day["Low"] + day["Close"]) / 3
                tv = day["Volume"].sum()
                if tv and tv > 0:
                    out[s] = float((tp * tv).sum() / tv)
            except Exception:
                continue
        return out
    except Exception:
        return {}


def _vwap_block(state: dict, today: str, setup: str, symbol: str) -> None:
    """Record an O=L/O=H pick rejected by the VWAP extreme gate (owner fix
    4 Nov: the trade is only valid while the stock is still beyond VWAP —
    a stock that already crossed VWAP has failed the OH/OL condition).
    Daily, deduped; surfaced in the snapshot."""
    vb = state.get("vwap_blocked") or {}
    if vb.get("date") != today:
        vb = {"date": today, "ol": [], "oh": []}
        state["vwap_blocked"] = vb
    bucket = vb.setdefault(setup, [])
    if symbol not in bucket:
        bucket.append(symbol)


def enter_nse(state: dict, quotes: dict, moment: datetime) -> None:
    today, stamp = moment.date().isoformat(), moment.strftime("%H:%M:%S")
    # 2026-09-28 opening-candle rules: entries start once the FIRST 5-min
    # candle of the day has completed (09:20 IST) — a fresh day O=L/O=H at
    # that point is an opening-candle setup, not an intraday drift
    if not NSE_OLOH_ENABLED:
        return
    if not (NSE_ENTRY_START <= moment.time() <= NSE_ENTRY_CUTOFF):
        return
    if moment.weekday() >= 5:
        return
    bias = nifty_bias()
    # daily discipline (Oct ledger deep-dive: 70 trades lost -1586; the same
    # sequence capped at 4 entries/day lost -799, and stopping after 2 losing
    # exits saved another ~200). Data-failure blocks don't count as entries.
    day_oloh = [t for t in state["trades"] if t.get("date") == today
                and t.get("setup") in ("ol", "oh")]
    if len(day_oloh) >= 4:
        return
    if sum(1 for t in day_oloh if t.get("status") == "CLOSED"
           and float(t.get("pnl") or 0) <= 0) >= 2:
        return
    seen = {(t["symbol"], t["setup"]) for t in state["trades"] if t.get("date") == today}
    for setup, side in (("ol", "BUY"), ("oh", "SELL")):
        # NIFTY gate: longs only into a rising tape, shorts only into a
        # falling one; unknown bias blocks longs, not shorts
        if setup == "ol" and bias != 1:
            continue
        if setup == "oh" and bias != -1:
            continue
        # volume gate (rebuilt 15 Oct): RVOL vs time-of-day expectation —
        # O=L >= NSE_RVOL_OL, O=H >= NSE_RVOL_OH. Blocked picks are counted
        # and every candidate's RVOL is logged (vol_audit) for tuning.
        min_vol = NSE_RVOL_OL if setup == "ol" else NSE_RVOL_OH
        eligible = []
        for symbol, quote in quotes.items():
            edge = abs(quote["open"] - quote["low"]) if setup == "ol" else abs(quote["high"] - quote["open"])
            if (symbol, setup) in seen or quote["open"] < NSE_MIN_PRICE:
                continue
            if edge > min(NSE_TOL, quote["open"] * 0.0005):
                continue
            if not quote.get("vol_known"):
                _vol_block(state, today, setup, symbol, "no_vol_data")
                continue
            _vol_audit(state, today, setup, symbol, quote.get("vol_ratio", 0))
            if quote.get("vol_ratio", 0) < min_vol:
                _vol_block(state, today, setup, symbol, "low_vol")
                continue
            # stock-trend AUDIT (was a hard filter, added + reverted 3 Nov:
            # October data showed it forfeits more winners than it saves —
            # logged for tuning, no longer blocks)
            sma = quote.get("sma20")
            if sma:
                if setup == "ol" and quote["ltp"] <= sma:
                    _trend_block(state, today, setup, symbol)
                if setup == "oh" and quote["ltp"] >= sma:
                    _trend_block(state, today, setup, symbol)
            # absolute liquidity floor (vault rule: volume > 500k shares)
            if quote.get("avg_vol20", 0) < 500_000:
                continue
            eligible.append((quote.get("vol_ratio", 0), symbol, quote))
        # VWAP extreme gate (owner fix 4 Nov, October-tested +1,275 pts):
        # an O=L is only valid while the stock is still BELOW VWAP (the low
        # is holding); an O=H only while still ABOVE it. Stocks that already
        # crossed VWAP have FAILED the OH/OL condition — October: those
        # entries lost -2,779 while the pinned ones made +1,024.
        vw = _vwap_map([q[1] for q in eligible]) if eligible else {}
        final_eligible = []
        for vr, symbol, quote in eligible:
            v = vw.get(symbol)
            if v is not None:
                if setup == "ol" and quote["ltp"] >= v:
                    _vwap_block(state, today, setup, symbol)
                    continue
                if setup == "oh" and quote["ltp"] <= v:
                    _vwap_block(state, today, setup, symbol)
                    continue
            stop_ref = quote["low"] if side == "BUY" else quote["high"]
            stop_pct = abs(quote["ltp"] - stop_ref) / quote["ltp"] * 100 if quote["ltp"] else 99.0
            if stop_pct > NSE_MAX_STOP_PCT:
                _stop_block(state, today, setup, symbol, stop_pct)
                continue
            final_eligible.append((vr, symbol, quote))
        already = sum(1 for t in state["trades"] if t.get("date") == today and t.get("setup") == setup
                      and not t.get("reentry_seq"))   # re-entries don't consume fresh slots
        for _, symbol, quote in sorted(final_eligible, reverse=True)[:max(0, NSE_MAX_PER_SETUP - already)]:
            # don't chase >3% beyond the open
            ext = quote["ltp"] / quote["open"]
            if (setup == "ol" and ext > 1.03) or (setup == "oh" and ext < 0.97):
                continue
            entry_px = quote["ltp"]
            sl_px = (quote["low"] if side == "BUY" else quote["high"]) * (
                0.99 if side == "BUY" else 1.01)   # widened 0.5 -> 1.0% (owner fix 4 Nov: 0.5% got churned)
            qty = int(NSE_CAPITAL / entry_px) if entry_px > 0 else 0
            risk = abs(entry_px - sl_px)
            if risk > 0 and NSE_MAX_LOSS > 0:
                qty = min(qty, max(1, int(NSE_MAX_LOSS / risk)))
            if qty < 1:
                continue
            state["trades"].append({"id": state["next_id"], "date": today, "setup": setup,
                "symbol": symbol, "side": side, "qty": qty, "entry_time": stamp,
                "entry_price": round(entry_px, 2),
                "candle_stop": round(quote["low"] if side == "BUY" else quote["high"], 2),
                "sl_price": round(sl_px, 2),
                "exit_time": None, "exit_price": None, "reason": None, "pnl": None,
                "status": "OPEN", "feed": FEED_NAME,
                "rules": RULES_VERSION, "vol_ratio": round(float(quote.get("vol_ratio", 0) or 0), 2),
                "stop_pct": round(abs(entry_px - (quote["low"] if side == "BUY" else quote["high"])) / entry_px * 100, 2)
                            if entry_px else None,
                "open_px": round(quote["open"], 2)})
            state["next_id"] += 1
            try:
                telegram_notify.notify(
                    f"⚡ OPEN · O=L/O=H ({setup.upper()})\n"
                    f"{side} {symbol} · qty {qty}\n"
                    f"entry ₹{quote['ltp']:,.2f} · SL ₹"
                    f"{round((quote['low'] if side == 'BUY' else quote['high']) * (0.995 if side == 'BUY' else 1.005), 2):,.2f}")
            except Exception:
                pass


def f3_scan(state: dict, quotes: dict, moment: datetime) -> None:
    """First-3-candle momentum longs (Rita's rule) once a day in the window."""
    today = moment.date().isoformat()
    if state.get("f3_done_date") == today or moment.weekday() >= 5:
        return
    if not (F3_WINDOW[0] <= moment.time() <= F3_WINDOW[1]):
        return
    state["f3_done_date"] = today
    if nifty_bias() != 1:
        return
    symbols = nse_symbols()
    bars = yf.download([f"{s}.NS" for s in symbols], period="5d", interval="1h",
                       group_by="ticker", progress=False, threads=True, auto_adjust=False)
    picks = []
    for symbol in symbols:
        try:
            frame = flatten(bars[f"{symbol}.NS"].copy())
            if frame is None or len(frame) < 4:
                continue
            days = frame.index.tz_convert(IST).strftime("%Y-%m-%d")
            idx = [i for i, d in enumerate(days) if d == today]
            if len(idx) < 3 or (idx[0] > 0 and days[idx[0] - 1] == today):
                continue
            i = idx[0]
            h, l, c = frame["High"].values, frame["Low"].values, frame["Close"].values
            if c[i + 1] > h[i] and c[i + 2] > h[i + 1]:
                entry, sl = float(c[i + 2]), float(l[i])
                if entry > 0 and sl * 0.995 < entry:
                    picks.append(((entry - float(c[i])) / float(c[i]) * 100,
                                  symbol, entry, sl))
        except (KeyError, TypeError, ValueError, IndexError):
            continue
    picks.sort(reverse=True)
    stamp = moment.strftime("%H:%M:%S")
    already = {t["symbol"] for t in state["trades"]
               if t.get("date") == today and t.get("setup") == "f3"}
    ranked = [p for p in picks if p[1] not in already and p[0] >= F3_MIN_DRIVE]
    for drive, symbol, _, sl in ranked[:F3_MAX_TRADES]:
        quote = quotes.get(symbol)
        if not quote:
            continue
        entry = quote["ltp"]            # fill where the market is NOW
        qty = int(NSE_CAPITAL / entry) if entry > 0 else 0
        risk = abs(entry - sl * 0.995)
        if risk > 0 and NSE_MAX_LOSS > 0:
            qty = min(qty, max(1, int(NSE_MAX_LOSS / risk)))
        if qty < 1:
            continue
        state["trades"].append({"id": state["next_id"], "date": today, "setup": "f3",
            "symbol": symbol, "side": "BUY", "qty": qty, "entry_time": stamp,
            "entry_price": round(entry, 2), "sl_price": round(sl * 0.995, 2),
            "exit_time": None, "exit_price": None, "reason": None, "pnl": None,
            "status": "OPEN", "feed": f"{FEED_NAME}-f3", "drive_pct": round(drive, 2)})
        state["next_id"] += 1
        try:
            telegram_notify.notify(
                f"⚡ OPEN · First-3 momentum\n"
                f"BUY {symbol} · qty {qty}\n"
                f"entry ₹{entry:,.2f} · SL ₹{round(sl * 0.995, 2):,.2f} · "
                f"drive {drive:.1f}%")
        except Exception:
            pass


def export_alerts_json(quotes: dict, today: str) -> None:
    """Refresh data/alerts.json for the portal Alerts page (O=L / O=H tabs).
    Same shape the scheduled scanners wrote, fed by the live quotes — the
    page prefers this over its CORS-proxy browser scan and only shows stale
    data when this file is old (its cron-fed writers barely survive GitHub's
    schedule throttling; called from every NSE poll instead)."""
    import yfinance as _yf
    sess = max(0.20, min(1.0, (now().hour * 60 + now().minute - 555) / 375))

    def build(setup: str) -> list[dict]:
        rows = []
        for symbol, q in quotes.items():
            o, h, low, ltp, vol = (q["open"], q["high"], q["low"],
                                   q["ltp"], q["volume"])
            if o < NSE_MIN_PRICE or vol <= 0:
                continue
            edge = abs(o - low) if setup == "ol" else abs(h - o)
            if edge > min(NSE_TOL, o * 0.0005):
                continue
            avg20 = 0.0
            try:
                vb = flatten(_yf.download(f"{symbol}.NS", period="30d",
                                          interval="1d", progress=False,
                                          threads=False, auto_adjust=False))
                if vb is not None and not vb.empty:
                    avg20 = float(vb["Volume"].iloc[:-1].tail(20).mean())
            except Exception:
                pass
            vol_ratio = vol / avg20 if avg20 else 0.0
            est_full = vol_ratio / sess
            qty = int(NSE_CAPITAL / ltp) if ltp else 0
            sign = 1 if setup == "ol" else -1
            rows.append({
                "symbol": symbol,
                "yf_open": o, "yf_high": h, "yf_low": low, "yf_close": ltp,
                "yf_volume": vol, "avg_vol_20d": int(avg20),
                "ol_diff": round(edge, 2), "vol_ratio": round(vol_ratio, 2),
                "est_full_vol_ratio": round(est_full, 2),
                "shares": qty, "invested": int(qty * ltp),
                "sl_price": round(low * 0.995 if setup == "ol" else h * 1.005, 2),
                "pnl": round(sign * (ltp - o) * qty, 2),
                "pnl_pct": round(sign * (ltp - o) / o * 100, 2) if o else 0.0,
                "gap_pct": 0.0,
                "day_high_pct": round((h - o) / o * 100, 2) if setup == "ol"
                                else round((o - low) / o * 100, 2) if o else 0.0,
                "price": ltp, "date": f"{today} 00:00:00", "in_nse200": True,
                "_est": est_full,
            })
        rows.sort(key=lambda r: r["_est"], reverse=True)
        for r in rows:
            r.pop("_est", None)
        return rows

    def split(rows: list[dict]):
        return ([r for r in rows if r["est_full_vol_ratio"] >= NSE_MIN_VOL],
                [r for r in rows if r["est_full_vol_ratio"] < NSE_MIN_VOL])

    ol_rows, oh_rows = build("ol"), build("oh")
    ol_with, ol_without = split(ol_rows)
    oh_with, oh_without = split(oh_rows)
    payload = {
        "fetched_at": now().isoformat(),
        "chartink_raw_count": len(ol_rows),
        "with_volume": ol_with, "without_volume": ol_without,
        "oh": {"raw_count": len(oh_rows),
               "with_volume": oh_with, "without_volume": oh_without},
    }
    write_json(DATA / "alerts.json", payload)
    try:
        export_live_stocks(quotes, today)
    except Exception as e:
        print(f"live_stocks export failed: {e}")


def _company_names() -> dict[str, str]:
    """symbol -> company name from the NIFTY-500 CSV in the repo."""
    names: dict[str, str] = {}
    csv = DATA / "nifty500_symbols.csv"
    if not csv.exists():
        return names
    for line in csv.read_text().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) >= 4 and parts[3].strip() == "EQ":
            names[parts[2].strip()] = parts[0].strip()
    return names


def export_live_stocks(quotes: dict, today: str) -> None:
    """Live Stocks page snapshot (data/live_stocks.json) — was fed by the
    throttled refresh-stocks cron on Yahoo; now written from the live Angel
    quotes on every NSE poll."""
    import time as _time
    names = _company_names()
    stocks = []
    for symbol, q in sorted(quotes.items()):
        prev = q.get("prev_close") or q["open"]
        tol = min(NSE_TOL, q["open"] * 0.0005)
        stocks.append({
            "symbol": symbol, "name": names.get(symbol, symbol),
            "ltp": round(q["ltp"], 2), "prev_close": round(prev, 2),
            "chg": round(q["ltp"] - prev, 2),
            "pct": round((q["ltp"] - prev) / prev * 100, 2) if prev else 0.0,
            "open": round(q["open"], 2), "high": round(q["high"], 2),
            "low": round(q["low"], 2), "volume": int(q["volume"]),
            "ol": abs(q["open"] - q["low"]) <= tol,
            "market_time": int(_time.time()),
        })
    write_json(DATA / "live_stocks.json", {
        "fetched_at": now().isoformat(), "source": "angel-smartapi",
        "universe": "NSE200", "count": len(stocks), "stocks": stocks})


def export_f3_picks(state: dict, today: str) -> None:
    """3-Candle alerts tab (data/f3_picks.json) — the Mac scan that wrote it
    is retired; mirror its shape from today's cloud F3 trades so the tab
    stays current (empty list when the scan found nothing)."""
    rows = [t for t in state["trades"]
            if t.get("date") == today and t.get("setup") == "f3"]
    write_json(DATA / "f3_picks.json", {
        "date": today, "scanned_at": now().strftime("%H:%M:%S"),
        "rule": "day's first 3 hourly candles same-side, each closing above "
                "the previous HIGH -> BUY | SL = candle-1 low - 0.5% | "
                "square-off 15:00 | NIFTY-gated | cutoff 13:30",
        "max_trades": F3_MAX_TRADES,
        "signals": [{"symbol": t["symbol"], "drive_pct": t.get("drive_pct"),
                     "qty": t["qty"], "entry": t["entry_price"],
                     "sl": t["sl_price"], "status": t["status"],
                     "exit": t["exit_price"], "reason": t["reason"],
                     "pnl": t["pnl"]} for t in rows],
    })


def refresh_vol_cache_from_bhav(bhav_dir: Path | None = None) -> int:
    """Rebuild data/vol_avg20.json from the CM bhavcopy zips fetch_bhavcopies
    pulls every evening — a Yahoo-independent avg20 volume baseline so the
    restored entry cap can't be vetoed by a throttled Yahoo morning.

    Uses the last 20 available zips per symbol (EQ series only). Returns the
    number of symbols written."""
    import zipfile
    from datetime import timedelta

    bhav_dir = Path(bhav_dir) if bhav_dir else ROOT / "bhav"
    zips = sorted(bhav_dir.glob("cm_*.zip"))[-20:]
    if not zips:
        return 0
    sums: dict[str, list[float]] = {}
    for zp in zips:
        try:
            with zipfile.ZipFile(zp) as zf:
                csv_name = next(n for n in zf.namelist() if n.lower().endswith(".csv"))
                import csv as _csv
                for row in _csv.DictReader(
                        io.TextIOWrapper(zf.open(csv_name), encoding="utf-8-sig")):
                    if row.get("SctySrs") != "EQ":
                        continue
                    sym = (row.get("TckrSymb") or "").strip()
                    vol = row.get("TtlTradgVol") or ""
                    if sym and vol:
                        sums.setdefault(sym, []).append(float(vol))
        except Exception as e:
            print(f"vol cache: skip {zp.name}: {e}", flush=True)
            continue
    cache = read_json(VOL_AVG_CACHE, {})
    asof = now().date().isoformat()
    n = 0
    for sym, vols in sums.items():
        if len(vols) >= 5:
            cache[sym] = {"avg": round(sum(vols) / len(vols), 0), "asof": asof}
            n += 1
    write_json(VOL_AVG_CACHE, cache)
    print(f"vol cache rebuilt from {len(zips)} bhavcopies: {n} symbols", flush=True)
    return n


def refresh_hm_quotes() -> None:
    """Live LTP + unrealised P&L for the HM Positional desk's OPEN rows.

    The full HM scan (cloud_htf_hm.py) runs once post-close; this enriches
    the published JSON's open rows with a fresh price on every market-hours
    engine tick so the paper page's LTP / Live P&L columns move during the
    day. Display-only: the trade CSV is untouched.
    """
    path = DATA / "scanners" / "htf-hm-latest.json"
    try:
        data = read_json(path, {})
        opens = [t for t in data.get("open", []) if t.get("status") == "OPEN"]
        if not opens:
            return

        def fill(t, px):
            if not px or not math.isfinite(px) or px <= 0:
                return False
            t["ltp"] = round(px, 2)
            sgn = -1 if str(t.get("side", "BUY")).upper() == "SELL" else 1   # shorts gain when price falls
            t["live_pnl"] = round(sgn * t["qty"] * (px - t["entry"]), 2)
            t["live_pct"] = round(sgn * (px / t["entry"] - 1) * 100, 2)
            return True

        changed = False
        # 1) intraday 5-min bars (Yahoo throttles Actions runner IPs, so
        #    this alone left the LTP columns blank all morning on cloud)
        try:
            bars = yf.download([f"{t['symbol']}.NS" for t in opens], period="1d",
                               interval="5m", group_by="ticker", progress=False,
                               threads=True, auto_adjust=False)
            for t in opens:
                try:
                    frame = flatten(bars[f"{t['symbol']}.NS"].copy())
                    if frame is None or frame.empty:
                        continue
                    changed |= fill(t, float(frame["Close"].iloc[-1]))
                except (KeyError, TypeError, ValueError, IndexError):
                    continue
        except Exception as e:
            print(f"hm 5m bars failed: {e}", flush=True)

        # 2) anything still blank -> Angel live LTP (works on Actions),
        #    then the day close — max 5 symbols, one light call each
        missing = [t for t in opens if not t.get("ltp")]
        if missing:
            try:
                import angel_feed
                if angel_feed.available():
                    q = angel_feed.quotes([t["symbol"] for t in missing])
                    for t in missing:
                        changed |= fill(t, (q.get(t["symbol"]) or {}).get("ltp"))
            except Exception as e:
                print(f"hm angel fallback failed: {e}", flush=True)
            missing = [t for t in opens if not t.get("ltp")]
            if missing:
                try:
                    bars = yf.download([f"{t['symbol']}.NS" for t in missing],
                                       period="1d", interval="1d",
                                       group_by="ticker", progress=False,
                                       threads=True, auto_adjust=False)
                    for t in missing:
                        try:
                            frame = flatten(bars[f"{t['symbol']}.NS"].copy())
                            if frame is None or frame.empty:
                                continue
                            changed |= fill(t, float(frame["Close"].iloc[-1]))
                        except (KeyError, TypeError, ValueError, IndexError):
                            continue
                except Exception as e:
                    print(f"hm day-close fallback failed: {e}", flush=True)

        if changed:
            data["quote_time"] = now().strftime("%d %b %H:%M:%S IST")
            write_json(path, data)
    except Exception as e:
        print(f"hm quote refresh failed: {e}", flush=True)


def update_nse(state: dict) -> dict:
    moment = now()
    quotes = nse_quotes()
    try:
        import close_requests
        _refs = set(close_requests.consume("ol"))
        for _t in state["trades"]:
            if _t.get("status") == "OPEN" and str(_t.get("id")) in _refs:
                _q = quotes.get(_t["symbol"])
                if _q:
                    _sign = 1 if _t["side"] == "BUY" else -1
                    _t.update(status="CLOSED", exit_time=now().strftime("%H:%M:%S"),
                              exit_price=round(_q["ltp"], 2), reason="MANUAL",
                              pnl=round(_sign * (_q["ltp"] - _t["entry_price"]) * _t["qty"], 2))
                    print(f"manual close ol: {_t['symbol']} @{_q['ltp']}", flush=True)
    except Exception as e:
        print(f"close-requests ol: {e}", flush=True)
    # 15 Oct 2026: each step is isolated. A bare exception in any one of
    # them (a Yahoo hang in candle_close_exits / f3_scan, say) used to abort
    # the whole tick BEFORE the snapshot write and the relay's commit, which
    # froze the board and made every later step look dead. Errors are now
    # recorded in state["engine_errors"] and shown in the snapshot.
    errors = []
    for step_name, step in (("manage_nse", lambda: manage_nse(state, quotes, moment)),
                            ("candle_close_exits", lambda: candle_close_exits(state, moment)),
                            ("enter_nse", lambda: enter_nse(state, quotes, moment)),
                            ("f3_scan", lambda: f3_scan(state, quotes, moment))):
        try:
            step()
        except Exception as e:
            import traceback
            print(f"{step_name} failed: {e}\n{traceback.format_exc()[-600:]}", flush=True)
            errors.append(f"{moment.strftime('%H:%M')} {step_name}: {str(e)[:160]}")
    state["engine_errors"] = (state.get("engine_errors", []) + errors)[-10:]
    try:
        export_alerts_json(quotes, moment.date().isoformat())
    except Exception as e:
        print(f"alerts export failed: {e}")
    if state.get("f3_done_date") == moment.date().isoformat():
        try:
            export_f3_picks(state, moment.date().isoformat())
        except Exception as e:
            print(f"f3_picks export failed: {e}")
    return nse_snapshot(state, quotes, moment.date().isoformat())


def nse_snapshot(state: dict, quotes: dict, today: str) -> dict:
    trades = state["trades"]
    opens = []
    for trade in trades:
        if trade.get("status") != "OPEN" or trade.get("date") != today:
            continue
        quote, sign = quotes.get(trade["symbol"]), 1 if trade["side"] == "BUY" else -1
        ltp = quote["ltp"] if quote else None
        copy = {k: v for k, v in trade.items() if k != "status"}
        copy["ltp"] = round(ltp, 2) if ltp else None
        copy["pnl"] = round(sign * (ltp - trade["entry_price"]) * trade["qty"], 2) if ltp else None
        copy["pnl_pct"] = round(sign * (ltp - trade["entry_price"]) / trade["entry_price"] * 100, 2) if ltp else None
        opens.append(copy)
    closed = [{k: v for k, v in t.items() if k not in ("status", "drive_pct")} for t in trades if t.get("status") == "CLOSED"]
    closed.sort(key=lambda t: (t.get("date", ""), t.get("entry_time", "")), reverse=True)
    daily, cumulative = [], 0.0
    for day in sorted({t.get("date") for t in trades if t.get("date")}):
        rows = [t for t in trades if t.get("date") == day]
        exits = [t for t in rows if t.get("status") == "CLOSED"]
        pnl = round(sum(t.get("pnl") or 0 for t in exits), 2)
        cumulative += pnl
        daily.append({"date": day, "trades": len(rows), "ol": sum(t.get("setup") == "ol" for t in rows),
                      "oh": sum(t.get("setup") == "oh" for t in rows), "wins": sum((t.get("pnl") or 0) > 0 for t in exits),
                      "losses": sum((t.get("pnl") or 0) <= 0 for t in exits), "pnl": pnl, "cum": round(cumulative, 2)})
    wins = sum((t.get("pnl") or 0) > 0 for t in closed)
    realized = round(sum(t.get("pnl") or 0 for t in closed), 2)
    unrealized = round(sum(t.get("pnl") or 0 for t in opens), 2)
    today_row = next((row for row in daily if row["date"] == today), None)
    vb = state.get("vol_blocked") or {}
    vol_blocked = ({s: {r: len(vb.get(s, {}).get(r, [])) for r in ("low_vol", "no_vol_data")}
                    for s in ("ol", "oh")}
                   if vb.get("date") == today else {})
    tb = state.get("trend_blocked") or {}
    trend_blocked = ({s: len(tb.get(s, [])) for s in ("ol", "oh")}
                     if tb.get("date") == today else {})
    vwb = state.get("vwap_blocked") or {}
    vwap_blocked = ({s: len(vwb.get(s, [])) for s in ("ol", "oh")}
                    if vwb.get("date") == today else {})
    sbk = state.get("stop_blocked") or {}
    stop_blocked = ({s: dict(sorted((sbk.get(s) or {}).items(), key=lambda kv: -kv[1])[:15])
                     for s in ("ol", "oh")} if sbk.get("date") == today else {})
    return {"updated_at": now().strftime("%d %b %Y %H:%M:%S IST"), "feed": FEED_NAME,
            "feed_note": ("Angel SmartAPI live feed (cloud, no Mac)"
                          if FEED_NAME == "angel" else
                          "Cloud engine (GitHub Actions + Yahoo, no Mac needed)"),
            "status": "DONE" if now().time() >= time(15, 30) else "RUNNING", "today": today,
            "strategy": {"rule": "first 5-min candle O=L -> BUY / O=H -> SELL (v3 17 Nov: entries 09:30-09:45 only, RVOL >= 1.5, top-3 per setup, candle stop <= 1.5% away), ₹10,000/stock",
                         "sl": "primary: 5-min candle CLOSE below opening low (long) / above opening high (short) | backstop: 0.5% beyond day low/high",
                         "reentry": "after a candle-close/backstop stop: re-enter same side when a completed 5-min candle closes back beyond the stopped level (fill at candle close, stops recomputed) — max 2 per stock/day; TSTOP/EOD never re-enter",
                         "square_off": "15:00", "entry_cutoff": "09:45",
                         "time_stop_long": "10:45", "nifty_gate": True,
                         "min_vol_mult": NSE_RVOL_OH,
                         "min_vol_mult_by_setup": {"ol": NSE_RVOL_OL, "oh": NSE_RVOL_OH},
                         "vol_note": "RVOL gate (cumulative volume vs time-of-day expectation, 1.0 = normal day) — O=L >= "
                                     f"{NSE_RVOL_OL}, O=H >= {NSE_RVOL_OH}; rules version {RULES_VERSION}",
                         "rules_version": RULES_VERSION, "entry_start": "09:30", "max_stop_pct": NSE_MAX_STOP_PCT,
                         "max_per_setup": NSE_MAX_PER_SETUP},
            "vol_blocked": vol_blocked,
            "trend_blocked": trend_blocked,
            "vwap_blocked": vwap_blocked,
            "stop_blocked": stop_blocked,
            "vol_audit": ({s: dict(sorted(((state.get("vol_audit") or {}).get(s) or {}).items(),
                                          key=lambda kv: -kv[1])[:15])
                           for s in ("ol", "oh")}
                          if (state.get("vol_audit") or {}).get("date") == today else {}),
            "engine_errors": state.get("engine_errors", [])[-5:],
            "summary": {"open_count": len(opens), "closed_count": len(closed), "trades_today": today_row["trades"] if today_row else 0,
                        "today_pnl": today_row["pnl"] if today_row else 0, "realized_total": realized, "unrealized": unrealized,
                        "wins": wins, "losses": len(closed) - wins, "win_rate": round(wins / len(closed) * 100, 1) if closed else 0,
                        "days": len(daily)},
            "open": opens, "closed": closed, "daily": daily}


def market_quote(symbol: str) -> dict | None:
    frame = flatten(yf.download(GC_MARKETS[symbol], period="2d", interval="1m", progress=False, auto_adjust=False))
    if frame is None or frame.empty:
        return None
    latest = frame.iloc[-1]
    day = frame[frame.index.date == frame.index[-1].date()]
    if day.empty:
        return None
    return {"session": str(day.index[-1].date()), "open": float(day.iloc[0]["Open"]), "high": float(day["High"].max()),
            "low": float(day["Low"].min()), "ltp": float(latest["Close"])}


def export_gc_scan(state: dict, quotes: dict) -> None:
    """Gold/BTC Alerts tabs (data/gc_scan.json) — the Mac goldcrypto engine
    that wrote it retired 2026-09-20; mirror its shape from the cloud gc
    desk's live quotes and open positions."""
    open_by_sym = {t["symbol"]: t for t in state["trades"]
                   if t.get("status") == "OPEN"}
    moment = now()
    markets = []
    for symbol, q in quotes.items():
        tol = q["open"] * GC_TOL
        pos = open_by_sym.get(symbol)
        markets.append({
            "symbol": symbol, "yahoo": GC_MARKETS[symbol],
            "session": q["session"], "open": q["open"], "high": q["high"],
            "low": q["low"], "ltp": q["ltp"],
            "chg_pct": round((q["ltp"] - q["open"]) / q["open"] * 100, 2),
            "minutes_since_open": None,
            "entry_window_open": time(5, 30) <= moment.time() <= time(7, 30),
            "ol": abs(q["open"] - q["low"]) <= tol,
            "oh": abs(q["high"] - q["open"]) <= tol,
            "position": ({"side": pos["side"], "setup": pos["setup"],
                          "qty": pos["qty"], "entry_price": pos["entry_price"],
                          "entry_time": pos["entry_time"],
                          "sl_price": pos["sl_price"],
                          "pnl": pos.get("pnl")} if pos else None),
            "square_off": "22:30", "capital_usd": GC_CAPITAL,
        })
    write_json(DATA / "gc_scan.json", {
        "updated_at": now().strftime("%d %b %Y %H:%M:%S IST"),
        "engine": "cloud gc desk (GitHub Actions relay — no Mac needed)",
        "markets": markets})


def update_gc(state: dict) -> dict:
    moment, stamp = now(), now().strftime("%H:%M:%S")
    quotes = {symbol: quote for symbol in GC_MARKETS if (quote := market_quote(symbol))}
    try:
        import close_requests
        _gc_refs = set(close_requests.consume("gc"))
    except Exception:
        _gc_refs = set()
    for trade in state["trades"]:
        quote = quotes.get(trade["symbol"])
        if trade.get("status") != "OPEN" or not quote:
            continue
        if str(trade.get("id")) in _gc_refs:
            close(trade, quote["ltp"], "MANUAL", stamp)
            print(f"manual close gc: {trade['symbol']} @{quote['ltp']}", flush=True)
            continue
        hit = quote["low"] <= trade["sl_price"] if trade["side"] == "BUY" else quote["high"] >= trade["sl_price"]
        if hit:
            close(trade, trade["sl_price"], "SL", stamp)
        elif moment.time() >= time(22, 30):
            close(trade, quote["ltp"], "EOD", stamp)
    if GC_OLOH_ENABLED and time(5, 30) <= moment.time() <= time(7, 30):
        seen = {(t["session"], t["symbol"], t["setup"]) for t in state["trades"]}
        for symbol, quote in quotes.items():
            ol = abs(quote["open"] - quote["low"]) / quote["open"] <= GC_TOL
            oh = abs(quote["high"] - quote["open"]) / quote["open"] <= GC_TOL
            if ol == oh:
                continue
            setup, side = ("ol", "BUY") if ol else ("oh", "SELL")
            if (quote["session"], symbol, setup) in seen:
                continue
            state["trades"].append({"id": state["next_id"], "session": quote["session"], "setup": setup, "symbol": symbol,
                "side": side, "qty": round(GC_CAPITAL / quote["ltp"], 4), "entry_time": stamp, "entry_price": round(quote["ltp"], 2),
                # 0.5% buffer beyond the session extreme — the raw session
                # low/high stop went 0W/8L on sub-0.5% noise
                "sl_price": round(quote["low"] * 0.995 if side == "BUY" else quote["high"] * 1.005, 2), "exit_time": None, "exit_price": None,
                "reason": None, "pnl": None, "status": "OPEN"})
            state["next_id"] += 1
            try:
                gc_sl = round(quote["low"] * 0.995 if side == "BUY"
                              else quote["high"] * 1.005, 2)
                telegram_notify.notify(
                    f"🥇 OPEN · Gold/BTC ({setup.upper()})\n"
                    f"{side} {symbol} · qty {round(GC_CAPITAL / quote['ltp'], 4)}\n"
                    f"entry ${quote['ltp']:,.2f} · SL ${gc_sl:,.2f}")
            except Exception:
                pass
    try:
        export_gc_scan(state, quotes)
    except Exception as e:
        print(f"gc_scan export failed: {e}")
    return gc_snapshot(state, quotes)


def gc_snapshot(state: dict, quotes: dict) -> dict:
    opens, closed = [], []
    for trade in state["trades"]:
        copy = {k: v for k, v in trade.items() if k != "status"}
        quote = quotes.get(trade["symbol"])
        if trade.get("status") == "OPEN":
            ltp = quote["ltp"] if quote else None
            sign = 1 if trade["side"] == "BUY" else -1
            copy["ltp"] = round(ltp, 2) if ltp else None
            copy["pnl"] = round(sign * (ltp - trade["entry_price"]) * trade["qty"], 2) if ltp else None
            opens.append(copy)
        elif trade.get("status") == "CLOSED":
            closed.append(copy)
    closed.sort(key=lambda t: (t.get("session", ""), t.get("entry_time", "")), reverse=True)
    wins = sum((t.get("pnl") or 0) > 0 for t in closed)
    return {"updated_at": now().strftime("%d %b %Y %H:%M:%S IST"), "status": "DONE" if now().time() >= time(22, 30) else "RUNNING",
            "summary": {"open_count": len(opens), "closed_count": len(closed), "realized_total": round(sum(t.get("pnl") or 0 for t in closed), 2),
                        "unrealized": round(sum(t.get("pnl") or 0 for t in opens), 2), "wins": wins, "losses": len(closed) - wins,
                        "win_rate": round(wins / len(closed) * 100, 1) if closed else 0}, "open": opens, "closed": closed}


def commit_state() -> None:
    """Stage + commit exactly this engine's files. The workflow's own commit
    step has a fixed file list that lags behind new desks — files it doesn't
    list would stay unstaged and abort its `git pull --rebase` (run 118,
    20 Sep). Self-committing keeps every run's tree clean regardless."""
    import subprocess
    files = ["data/cloud_paper_ol_state.json", "data/cloud_paper_gc_state.json",
             "data/cloud_swing_state.json", "data/cloud_qm_state.json",
             "data/paper_ol.json", "data/paper_gc.json",
             "data/swing_picks.json", "data/paper_qm.json", "data/qm_picks.json",
             "data/cloud_btc_theta_state.json", "data/paper_btc_theta.json",
             "data/alerts.json", "data/live_stocks.json",
             "data/gc_scan.json", "data/f3_picks.json",
             "data/bbtrap.json", "data/market_pulse.json", "data/vault_notes.json",
             "data/.tg_state.json",   # alert dedupe state — must survive relay restarts
             "data/scanners/nifty-daily-theta-latest.json",
             "scanners/papertrades/daily_theta_trades.csv",
             "data/scanners/nifty-premium-mill-latest.json",
             "scanners/papertrades/nifty_premium_mill_trades.csv",
             "scanners/papertrades/nifty_premium_mill_log.csv",
             "data/scanners/htf-hm-latest.json",
             "scanners/papertrades/htf_hm_trades.csv",
             "data/cloud_intraday_hm_state.json",
             "data/close_requests/ol.json", "data/close_requests/gc.json",
             "data/close_requests/qm.json", "data/close_requests/swing.json",
             "data/close_requests/hm.json", "data/close_requests/theta.json",
             "data/close_requests/mill.json", "data/close_requests/btc.json",
             "data/close_requests/arb.json",
             "scanners/data/nifty_options_daily.csv",
             "scanners/papertrades/hm_btc_gold_trades.csv",
             "data/scanners/hm-btc-gold-latest.json",
             "data/vol_avg20.json",
             "data/cloud_nifty_ltp_state.json",
             "data/paper_nifty_ltp.json",
             "data/cloud_future_arb_state.json",
             "data/paper_future_arb.json",
             "data/chartink_picks.json",
             "data/cloud_chartlink_state.json",
             "data/scalp_picks.json",
             "data/cloud_scalp_state.json",
             "data/future_arb_shadow.json",
             "data/relay_status.json",
             "scanners/papertrades/future_arbitaage_open_*.csv"]
    for f in files:
        subprocess.run(["git", "add", "--", f], cwd=ROOT,
                       check=False, capture_output=True)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT,
                      capture_output=True).returncode != 0:
        stamp = now().strftime("%Y-%m-%dT%H:%MZ")
        subprocess.run(
            ["git", "-c", "user.name=papertrade-bot",
             "-c", "user.email=papertrade-bot@users.noreply.github.com",
             "commit", "-q", "-m", f"chore: paper trade state {stamp}"],
            cwd=ROOT, check=False, capture_output=True)


def maybe_start_poller() -> None:
    """Self-heal: any scheduled run that survives GitHub's cron throttling
    re-lights a dead relay. The relay commits continuously while alive, so a
    stale board heartbeat (>25 min) means it died — relight with whichever
    phase fits now (day during the session, gcwatch otherwise)."""
    try:
        import market_poller as mp
    except ImportError:
        return
    try:
        if mp.board_heartbeat_age() < mp.HEARTBEAT_STALE_S:
            return                    # relay is alive and committing
        m = now()
        if m.weekday() < 5 and mp.DAY_START <= m.time() < mp.DAY_END:
            mp.dispatch_poller("day")
        else:
            mp.dispatch_poller("gcwatch")
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("desk", choices=("nse", "gc", "swing", "chartlink", "poller", "ltp", "all"))
    args = parser.parse_args()
    DATA.mkdir(exist_ok=True)
    if args.desk == "poller":
        import os
        import market_poller as mp
        mp.main(os.environ.get("POLLER_MODE") or "day")
        return
    if args.desk in ("nse", "all"):
        state = read_json(NSE_STATE, empty_state())
        snapshot = update_nse(state)
        write_json(NSE_STATE, state)
        write_json(NSE_SNAPSHOT, snapshot)
        refresh_hm_quotes()
    if args.desk in ("gc", "all"):
        state = read_json(GC_STATE, empty_state())
        snapshot = update_gc(state)
        write_json(GC_STATE, state)
        write_json(GC_SNAPSHOT, snapshot)
    if args.desk in ("swing", "all"):
        import cloud_swing
        cloud_swing.run_day()
    if args.desk in ("chartlink", "all"):
        # module file is cloud_chartink.py (Chartink = the screener site);
        # the desk/dispatch name stays "chartlink". A wrong module name here
        # killed the desk's first-ever run (6 Nov, ModuleNotFoundError).
        import cloud_chartink
        cloud_chartink.run_day()
    if args.desk in ("ltp", "all"):
        import cloud_nifty_ltp
        cloud_nifty_ltp.run_day()
    if args.desk == "gc":
        # Scheduled gc ticks run every 15 min around the clock — piggyback
        # the other desks on them so the system needs no extra workflow
        # schedules (the PAT can't edit workflow files; this keeps the whole
        # migration inside plain code):
        #   * NSE update during the 09:15-15:45 IST window (entries, SL /
        #     time-stop / square-off management on market days)
        #   * swing scan once per weekday evening (first tick >= 17:35 IST)
        moment = now()
        if moment.weekday() < 5 and time(9, 15) <= moment.time() <= time(15, 45):
            state = read_json(NSE_STATE, empty_state())
            snapshot = update_nse(state)
            write_json(NSE_STATE, state)
            write_json(NSE_SNAPSHOT, snapshot)
            refresh_hm_quotes()
        elif moment.weekday() < 5 and time(15, 45) < moment.time() < time(22, 0):
            # post-close ticks still refresh the HM desk's LTP columns to
            # the day's closing price (cheap: ≤5 symbols)
            refresh_hm_quotes()
        if moment.weekday() < 5 and time(17, 35) <= moment.time() < time(22, 0):
            import cloud_swing
            if read_json(cloud_swing.STATE_FILE, {}).get("done_date") \
                    != moment.date().isoformat():
                try:
                    cloud_swing.run_day()
                except Exception as e:
                    # unguarded, a bad symbol once killed the whole evening
                    # tick and froze the swing desk for days (5-7 Oct)
                    print(f"swing EOD run failed: {e}", flush=True)
                    try:
                        import telegram_notify
                        telegram_notify.notify(
                            "\u26A0\uFE0F Candle Swing EOD scan failed\n"
                            + str(e)[:300]
                            + "\nDesk state unchanged; retried next tick.")
                    except Exception:
                        pass
        # BTC 0DTE theta desk (rulebook BTC_0DTE_RULES.md v2): 24/7 market,
        # piggybacks on every gc tick — marks/exits continuously, opens the
        # daily structure inside its 13:30-15:29 IST entry window
        try:
            import cloud_btc_theta
            cloud_btc_theta.tick()
        except Exception as e:
            print(f"btc theta tick failed: {e}", flush=True)
        # Scalp desk, BTC only (nse=False): BTC is 24x7 but the weekday-only
        # day poller left it unmanaged evenings/weekends. NSE scalp stays
        # with the day poller so two runners never evaluate the same bar.
        try:
            import cloud_scalp
            cloud_scalp.tick(nse=False)
        except Exception as e:
            print(f"scalp tick failed: {e}", flush=True)
        # NIFTY Long-Term Premium desk (NK video rules, 2026-10-03): EOD
        # bhavcopy cadence — first weekday tick >= 18:45 IST scans far-expiry
        # discounts, opens/manages the structures; done_date-guarded
        try:
            import cloud_nifty_ltp
            cloud_nifty_ltp.tick()
        except Exception as e:
            print(f"nifty ltp tick failed: {e}", flush=True)
        # Future Arbitrage desk (vault Arbitage 2.x, owner go 2026-10-03):
        # engine.run daily after the bhavcopy lands — exits, entries under the
        # v2.1 rules, MTM; snapshot + NSE-200 situation list published
        try:
            import cloud_future_arb
            cloud_future_arb.tick()
        except Exception as e:
            print(f"future arb tick failed: {e}", flush=True)
        try:
            import market_poller
            market_poller.theta_tick()
            market_poller.mill_tick()
        except Exception as e:
            print(f"theta/mill retry failed: {e}", flush=True)
        # HM multi-asset desk (owner setups: gap+angle both directions +
        # New Low Trick) — BTC and Gold are 24/7 markets; manages exits and
        # takes fresh entries every pass. State throttles inside the script.
        try:
            r = subprocess.run(
                [sys.executable, str(ROOT / "scanners" / "hm_btc_gold_desk.py")],
                cwd=str(ROOT), capture_output=True, text=True, timeout=1800)
            print(f"hm btc/gold: rc={r.returncode} "
                  f"{(r.stdout or '')[-160:]}", flush=True)
        except Exception as e:
            print(f"hm btc/gold tick failed: {e}", flush=True)
    commit_state()
    maybe_start_poller()


if __name__ == "__main__":
    main()
