#!/usr/bin/env python3
"""NIFTY Long-Term Premium desk (paper) — NK sir's rules, video SMky9fADQZw.

Owner-approved 2026-10-03. The idea from the video (t≈723-1250s): far-expiry
(~quarterly-to-yearly) NIFTY options periodically trade at a DISCOUNT to the
value implied by current near-month volatility ("option worth 2500 available
at 1500"). The desk buys that discounted far option and harvests premium
against it with nearer-expiry shorts — buyer at a discount, seller at price,
both edges in one position:

  CALL side (ratio — the video's all-weather structure, profits whether the
  market falls or drifts; only a fast rally beyond the shorts hurts):
     BUY 3 lots of the discounted far CALL
     SELL 6 lots (1:2) of the nearest-weekly CALL just above spot
  PUT side (spread):
     BUY 3 lots of the discounted far PUT
     SELL 3 lots of the nearest-weekly PUT just below spot
  Which side trades = wherever the discount is (video: both a put spread and
  a call ratio were taken the SAME day in a falling market). The 20-week SMA
  is context on the board, not a side gate.

Trade management (video rules, EOD cadence — bhavcopy marks, honest
limitation: his intraday fills are approximated by EOD closes):
  * target +70 NIFTY points (per 225 qty) -> exit          ("70 se 150")
  * time-stop (v2.1, 16 Dec): hold 6-8 sessions - from session 6 exit at the first
    short-roll day, never later than session 8 (was 4 days, "do chaar din")
  * momentum: close beyond short strike +/-150 -> exit     ("fast momentum = cost exit")
  * shorts that expire while the trade is open are rolled to the next
    weekly at the current rule strike                      ("niche ka sell karte rahenge")
  * max 10 new trades per calendar month (owner raised from 4 on 6 Oct —
    trade-frequency-first; was "mahine me chaar baar")
  * max 1 open structure
Sizing: 3 lots (225 qty) per Rs 5L model book — the video's capital story.

Discount detector:
  * spot via put-call parity of the nearest weekly ATM strike (self-contained)
  * near IV = mean BS-implied vol of nearest-expiry strikes within +/-1% spot
  * far legs (DTE >= 45): BS fair at near IV; discount = 1 - close/fair
  * board >= 12%, trade signal >= 20% (his example was ~40%), premium >= Rs 100,
    moneyness calls 0.90-1.15S / puts 0.85-1.10S, volume >= 5

v2 RULES (15 Dec 2026, after the ledger audit - see trade-reviews): 65-qty lot
(NSE cut Nifty to 65), 1 lot default; every short weekly is HEDGED with a long
wing 200 pts further out (same expiry) so the short side has a hard cap; short
premium floor Rs 40 and net credit floor Rs 25; no short is carried into its
expiry day (closed/rolled the session before); monthly realized-loss limit
blocks new entries; every trade is reported NET of estimated brokerage, STT
(0.15% of sell premium), exchange/GST/stamp and slippage; a ledger-gap check
flags any missing trade id (trades must never be deleted - v1 history kept).

State:  data/cloud_nifty_ltp_state.json   (done_date, trades, month caps)
Output: data/paper_nifty_ltp.json         (board + book, portal-shaped)
Runs:   piggybacked on gc ticks, weekdays, first tick >= 18:45 IST (bhavcopy).
"""
from __future__ import annotations

import csv
import io
import math
import urllib.request
import zipfile
import json
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).parent
RAW_DIR = BASE / "data" / "raw"
STATE_FILE = BASE.parent / "data" / "cloud_nifty_ltp_state.json"
SNAPSHOT_FILE = BASE.parent / "data" / "paper_nifty_ltp.json"

FAR_MIN_DTE = 45          # "long term": beyond current + next month
BOARD_DISCOUNT = 0.04     # show on the board
TRADE_DISCOUNT = 0.05     # owner directive 6 Oct: frequency first (was 20% —
                          # a week of scans showed best 7.4-15.4%, zero trades);
                          # raise the gate back once the book has mileage
MIN_PREMIUM = 100.0       # Rs — points worth harvesting
MIN_VOL = 5               # contracts traded — price must be real
TARGET_PTS = 70.0         # per 225 qty
TIME_STOP_DAYS = 8        # v2.1 (16 Dec): MAX hold in sessions (was 4)
TIME_STOP_MIN = 6         # v2.1: from this session on, exit at the first short-roll
                          # day (short expiring tomorrow) instead of rolling again -
                          # so the hold is 6-8 sessions and never rides an expiry
FAR_MIN_EXIT_DTE = 30     # v2.1: close if the far leg is ever this close to expiry
MOMENTUM_PTS = 0.0        # close through the short strike = exit at cost
                          # (14-month replay: +150 buffer let the 1:2 ratio
                          # lose up to -873 pts — NK's spec is a COST exit)
MOMENTUM_BUFFER = 25.0    # small buffer past the strike to avoid same-day noise
REGIME_TREND_RET = 0.015  # S4 (replay 7 Nov): NIFTY spot 3-day return above this =
                          # trending rally -> enter FAR-ONLY (no short leg). Calendars
                          # in this regime caused the -75k Nov 2-6 losses.
HARD_STOP_PTS = 70.0      # risk = target ("risk defined before entry");
                          # replay: one-day gaps blow through any EOD exit
SHORT_MULT = 1            # 1:1 spread both sides. The video's call side was a
                          # 1:2 ratio, but that needs the intraday adjustments
                          # this EOD paper desk can't do — one gap = -873 pts.
                          # 1:1 keeps every structure defined-risk.
FAR_MONEYNESS_MAX = 1.05  # far strike within 5% of spot (replay: every
                          # disaster had the far leg 10-13% OTM — a delta-poor
                          # long leg cannot hedge the shorts through a gap)
MAX_TRADES_MONTH = 10
LOT_SIZE = 65             # NSE Nifty lot since 30 Dec 2025 (was 75)
# ---- position sizing (v2.2, 27 Dec 2026): capital Rs 5 lakh -> 1 to 3 lots ----
CAPITAL = 500000.0        # paper capital allocated to this desk
MAX_LOTS = 3              # hard ceiling
RISK_PER_TRADE = 0.03     # nominal stop-out loss per trade <= 3% of capital (Rs 15,000)
MAX_OUTLAY = 0.40         # far-leg premium outlay <= 40% of capital
SIZE_DISCOUNT_MIN = 0.10  # +1 lot when the far option's discount is >= 10%
SIZE_CREDIT_MIN = 40.0    # +1 lot when the hedged short earns >= 40 pts net credit
SLIP_PER_EXTRA_LOT = 1.5  # ASSUMPTION: extra far-leg slippage (pts/order) per extra lot
LOTS = 1                  # base size (and the size used after a loss / in drawdown)
QTY = LOT_SIZE * LOTS
WING_WIDTH = 200.0        # v2: long wing this many pts beyond the short, same expiry
MIN_SHORT_PREMIUM = 40.0  # v2: Rs - below this the short earns nothing for its gap risk
MIN_NET_CREDIT = 25.0     # v2: short minus wing, pts
MIN_SHORT_DTE = 2         # v2: never sell a weekly that expires tomorrow/today
MONTH_LOSS_LIMIT = -0.025 * 500000.0   # -Rs 12,500 (2.5% of capital): realized NET Rs in a month -> no new entries
# cost model (paper P&L is reported net of these)
BROKERAGE = 20.0          # per executed order
EXCH_FEE = 0.0003553      # NSE options turnover charge on premium
STT_SELL = 0.0015         # 0.15% of premium on the sell side (from 1 Apr 2026)
GST = 0.18
STAMP_BUY = 0.00003
SLIP_FAR = 4.0            # pts per order on the far option (wide, thin book)
SLIP_NEAR = 1.0           # pts per order on short/wing weeklies
R_FREE = 0.065
IST_WEEKEND = (5, 6)


# ------------------------------------------------------------------ data ----

def _now_ist() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Kolkata"))
    except Exception:
        return datetime.now()


def read_zip_csv(path: Path):
    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if not names:
            return
        with zf.open(names[0]) as raw:
            yield from csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig"))


def load_bhav(day) -> dict:
    """NIFTY IDO rows for a date -> {(expiry, strike, opt): {close, vol}}.
    Downloads the FO bhavcopy when missing (same source as the theta desk).
    A saved response must start with the PK zip magic — NSE sometimes returns
    200 with an HTML error page, which would crash read_zip_csv later."""
    ymd = day.strftime("%Y%m%d")
    path = RAW_DIR / f"fo_{ymd}.zip"
    if not path.exists():
        url = ("https://nsearchives.nseindia.com/content/fo/"
               f"BhavCopy_NSE_FO_0_0_0_{ymd}_F_0000.csv.zip")
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://www.nseindia.com/"})
            with urllib.request.urlopen(req, timeout=25) as resp:
                body = resp.read()
            if not body.startswith(b"PK"):
                print(f"bhavcopy {ymd}: not a zip (NSE error page)",
                      flush=True)
                return {}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        except Exception as e:
            print(f"bhavcopy {ymd} unavailable: {e}", flush=True)
            return {}
    opts = {}
    for row in read_zip_csv(path):
        if row.get("TckrSymb") != "NIFTY" or row.get("FinInstrmTp") != "IDO":
            continue
        try:
            close = float(row.get("ClsPric") or 0)
            vol = int(float(row.get("TtlTradgVol") or 0))
            strike = float(row.get("StrkPric") or 0)
        except ValueError:
            continue
        if close <= 0 or strike <= 0:
            continue
        key = (row.get("XpryDt", "")[:10], strike, row.get("OptnTp", ""))
        opts[key] = {"close": close, "vol": vol}
    return opts


def read_json(p: Path, default):
    try:
        import json
        return json.loads(p.read_text())
    except Exception:
        return default


def write_json(p: Path, payload) -> None:
    import json
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=1) + "\n")


# ------------------------------------------------------- option math (BS) ----

def _ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot, strike, years, vol, r=R_FREE, kind="CE"):
    if years <= 0 or vol <= 0:
        return max(0.0, (spot - strike) if kind == "CE" else (strike - spot))
    sq = vol * math.sqrt(years)
    d1 = (math.log(spot / strike) + (r + vol * vol / 2) * years) / sq
    d2 = d1 - sq
    if kind == "CE":
        return spot * _ncdf(d1) - strike * math.exp(-r * years) * _ncdf(d2)
    return strike * math.exp(-r * years) * _ncdf(-d2) - spot * _ncdf(-d1)


def bs_implied_vol(price, spot, strike, years, kind, r=R_FREE):
    lo, hi = 0.01, 3.0
    for _ in range(60):
        mid = (lo + hi) / 2
        p = bs_price(spot, strike, years, mid, r, kind)
        if p > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


# ------------------------------------------------------------- analytics ----

def _dte(expiry: str, day) -> int:
    return (datetime.strptime(expiry, "%Y-%m-%d").date() - day).days


def parity_spot(opts: dict, day):
    """Spot from put-call parity at the nearest expiry's busiest strike."""
    expiries = sorted({k[0] for k in opts if _dte(k[0], day) >= 1})
    if not expiries:
        return None
    near = expiries[0]
    strikes = {k[1] for k in opts if k[0] == near}
    if not strikes:
        return None
    # busiest strike = max combined volume
    best, best_v = None, -1
    for s in strikes:
        v = sum(opts.get((near, s, t), {}).get("vol", 0) for t in ("CE", "PE"))
        if v > best_v:
            best, best_v = s, v
    c = opts.get((near, best, "CE"), {}).get("close")
    p = opts.get((near, best, "PE"), {}).get("close")
    if not c or not p:
        return None
    return best + c - p            # parity: S = K + C - P (r*T tiny at weekly)


def near_iv(opts: dict, day, spot):
    """Mean implied vol of nearest-expiry strikes within +/-1% of spot."""
    expiries = sorted({k[0] for k in opts if _dte(k[0], day) >= 1})
    if not expiries or not spot:
        return None
    near = expiries[0]
    years = max(_dte(near, day), 1) / 365.0
    ivs = []
    for (e, k, t), row in opts.items():
        if e != near or not (0.99 * spot <= k <= 1.01 * spot):
            continue
        if row["close"] < 5 or row["vol"] < 50:
            continue
        intrinsic = max(0.0, (spot - k) if t == "CE" else (k - spot))
        if row["close"] <= intrinsic + 0.5:
            continue
        try:
            ivs.append(bs_implied_vol(row["close"], spot, k, years, t))
        except Exception:
            continue
    if not ivs:
        return None
    iv = sum(ivs) / len(ivs)
    return iv if 0.05 < iv < 1.5 else None


def weekly_20sma():
    """NIFTY 20-week SMA from yfinance dailies (the engine's usual feed)."""
    try:
        import warnings
        warnings.filterwarnings("ignore")
        import yfinance as yf
        import pandas as pd
        df = yf.download("^NSEI", period="400d", interval="1d",
                         progress=False, threads=False, auto_adjust=False)
        if isinstance(df.columns, __import__("pandas").MultiIndex):
            df.columns = df.columns.get_level_values(0)
        if df is None or len(df) < 120:
            return None, None
        wk = df["Close"].resample("W-FRI").last().dropna()
        if len(wk) < 21:
            return None, None
        last = float(df["Close"].iloc[-1])
        return last, float(wk.rolling(20).mean().iloc[-1])
    except Exception as e:
        print(f"weekly sma unavailable: {e}", flush=True)
        return None, None


def discount_board(opts: dict, day, spot, iv):
    """Far-expiry legs trading below their near-IV fair value."""
    board = []
    if not spot or not iv:
        return board
    for (exp, k, t), row in opts.items():
        dte = _dte(exp, day)
        if dte < FAR_MIN_DTE or row["vol"] < MIN_VOL:
            continue
        if t == "CE" and not (0.97 * spot <= k <= FAR_MONEYNESS_MAX * spot):
            continue          # OTM-ish only: ITM "discounts" are rate/arb noise,
        if t == "PE" and not ((2 - FAR_MONEYNESS_MAX) * spot <= k <= 1.03 * spot):
            continue          # and the far leg must be delta-rich (<=5% OTM)
        if row["close"] < MIN_PREMIUM:
            continue
        fair = bs_price(spot, k, dte / 365.0, iv, R_FREE, t)
        if fair <= row["close"]:
            continue                      # no discount
        disc = 1 - row["close"] / fair
        if disc < BOARD_DISCOUNT:
            continue
        try:
            own_iv = bs_implied_vol(row["close"], spot, k, dte / 365.0, t)
        except Exception:
            own_iv = None
        board.append(dict(expiry=exp, strike=k, opt=t, dte=dte,
                          price=round(row["close"], 2), vol=row["vol"],
                          fair=round(fair, 1), discount=round(disc, 3),
                          edge_pts=round(fair - row["close"], 1),
                          own_iv=round(own_iv, 3) if own_iv else None))
    board.sort(key=lambda b: -b["discount"])
    return board[:10]


# ------------------------------------------------------------- desk core ----

def _near_leg(opts, day, spot, side):
    """Nearest-weekly hedged short per v2 rules. Short call just above spot
    (put just below), stepping toward ATM only to reach the premium floor;
    long wing WING_WIDTH further out, same expiry. Returns
    (expiry, short_k, short_px, wing_k, wing_px) or None."""
    t = "CE" if side == "call" else "PE"
    expiries = sorted({k[0] for k in opts if MIN_SHORT_DTE <= _dte(k[0], day) <= 8})
    for exp in expiries:
        strikes = sorted({k[1] for k in opts
                          if k[0] == exp and k[2] == t and opts[k]["vol"] >= 50})
        if not strikes:
            continue
        if side == "call":
            far_side = [x for x in strikes if x >= spot * 1.01]
            near_side = sorted((x for x in strikes if spot * 1.003 <= x < spot * 1.01),
                               reverse=True)
            order = ([min(far_side)] if far_side else []) + near_side
        else:
            far_side = [x for x in strikes if x <= spot * 0.99]
            near_side = sorted(x for x in strikes if spot * 0.99 < x <= spot * 0.997)
            order = ([max(far_side)] if far_side else []) + near_side
        for k in order:
            row = opts.get((exp, k, t))
            if not row or row["close"] < MIN_SHORT_PREMIUM:
                continue
            wk = k + WING_WIDTH if side == "call" else k - WING_WIDTH
            wrow = opts.get((exp, wk, t))
            if not wrow or wrow["vol"] < 10 or wrow["close"] <= 0:
                continue
            if row["close"] - wrow["close"] < MIN_NET_CREDIT:
                continue
            return exp, k, row["close"], wk, wrow["close"]
    return None


def _month_count(trades, month):
    return sum(1 for t in trades if str(t.get("entry_date", ""))[:7] == month)


def open_trade(trades):
    for t in trades:
        if t.get("status") == "OPEN":
            return t
    return None


def _trade_points(tr) -> float:
    """Realized + unrealized P&L expressed in NIFTY points per 225 qty."""
    pnl = 0.0
    far = tr["far"]
    ref = far["exit"] if far.get("exit") is not None else far.get("mark", far["entry"])
    pnl += (ref - far["entry"]) * far["qty"]
    for s in tr["shorts"]:
        ref = s["exit"] if s.get("exit") is not None else s.get("mark", s["entry"])
        pnl += (s["entry"] - ref) * s["qty"]
    for w in tr.get("wings", []):
        ref = w["exit"] if w.get("exit") is not None else w.get("mark", w["entry"])
        pnl += (ref - w["entry"]) * w["qty"]
    return pnl / far["qty"]          # per-trade qty: v1 trades are 225, v2 are 65


def _mark(tr, opts, day):
    """Refresh mark prices on all open legs from today's bhavcopy."""
    far = tr["far"]
    key = (far["expiry"], far["strike"], "CE" if tr["side"] == "call" else "PE")
    if key in opts:
        far["mark"] = opts[key]["close"]
    for s in tr["shorts"] + tr.get("wings", []):
        if s.get("exit") is None:
            k2 = (s["expiry"], s["strike"], "CE" if tr["side"] == "call" else "PE")
            if k2 in opts:
                s["mark"] = opts[k2]["close"]


def choose_lots(trades, month_net, discount, far_price, credit):
    """v2.2 sizing. Base 1 lot; +1 if the discount is >= 10%; +1 if the hedged
    short earns a real net credit. Back to 1 lot after a stop / two losses in a
    row / a losing month. Then clipped by a risk budget and an outlay cap.
    Returns (lots, reasons)."""
    closed = [t for t in trades if t.get("status") == "CLOSED" and t.get("rules") == "v2"]
    last = closed[-2:]
    healthy = month_net >= 0 and not (
        (last and last[-1].get("exit_reason") == "STOP")
        or (len(last) == 2 and all((t.get("pnl") or 0) <= 0 for t in last)))
    lots, why = 1, ["base 1"]
    if not healthy:
        return 1, ["1 lot: throttled (losing month, stop or 2 losses in a row)"]
    if discount >= SIZE_DISCOUNT_MIN:
        lots += 1
        why.append(f"+1 discount {discount:.0%} >= {SIZE_DISCOUNT_MIN:.0%}")
    if credit is not None and credit >= SIZE_CREDIT_MIN:
        lots += 1
        why.append(f"+1 hedged credit {credit:.0f} pts >= {SIZE_CREDIT_MIN:.0f}")
    lots = min(lots, MAX_LOTS)
    while lots > 1 and lots * LOT_SIZE * HARD_STOP_PTS > RISK_PER_TRADE * CAPITAL:
        lots -= 1
        why.append("-1 risk budget")
    while lots > 1 and lots * LOT_SIZE * far_price > MAX_OUTLAY * CAPITAL:
        lots -= 1
        why.append("-1 outlay cap")
    return lots, why


def _leg_cost(entry, exit_, qty, long_leg, slip):
    """Estimated frictions for one closed leg (entry + exit orders)."""
    if exit_ is None:
        return 0.0
    buy, sell = (entry, exit_) if long_leg else (exit_, entry)
    orders = 2 if exit_ > 1 else 1            # a leg that expires ~0 has no exit order
    turnover = (buy + sell) * qty
    brk = BROKERAGE * orders
    exch = EXCH_FEE * turnover
    return (brk + exch + STT_SELL * sell * qty + GST * (brk + exch)
            + STAMP_BUY * buy * qty + slip * qty * orders)


def est_costs(tr) -> float:
    """Brokerage + exchange + STT + GST + stamp + slippage for a closed trade.
    Estimated the same way for v1 and v2 trades so the book is comparable."""
    far = tr["far"]
    lots = tr.get("lots", 1) if tr.get("rules") == "v2" else 1
    c = _leg_cost(far["entry"], far.get("exit"), far["qty"], True,
                  SLIP_FAR + SLIP_PER_EXTRA_LOT * (lots - 1))
    for s in tr["shorts"]:
        c += _leg_cost(s["entry"], s.get("exit"), s["qty"], False, SLIP_NEAR)
    for w in tr.get("wings", []):
        c += _leg_cost(w["entry"], w.get("exit"), w["qty"], True, SLIP_NEAR)
    return round(c, 2)


def net_pnl(tr) -> float:
    return round((tr.get("pnl") or 0) - est_costs(tr), 2)


def _close_trade(state, tr, reason, day_iso, spot):
    far = tr["far"]
    mark = far.get("mark", far["entry"])
    far["exit"] = mark
    far["exit_date"] = day_iso
    pnl = (mark - far["entry"]) * far["qty"]
    for s in tr["shorts"]:
        if s.get("exit") is None:
            s["exit"] = s.get("mark", s["entry"])
            s["exit_date"] = day_iso
        pnl += (s["entry"] - s["exit"]) * s["qty"]
    for w in tr.get("wings", []):
        if w.get("exit") is None:
            w["exit"] = w.get("mark", w["entry"])
            w["exit_date"] = day_iso
        pnl += (w["exit"] - w["entry"]) * w["qty"]
    tr.update(status="CLOSED", exit_date=day_iso, exit_reason=reason,
              exit_spot=spot, pnl=round(pnl, 2),          # GROSS, as always
              points=round(pnl / far["qty"], 1))
    tr["costs"] = est_costs(tr)
    tr["pnl_net"] = round(pnl - tr["costs"], 2)
    _notify(state, tr, reason)


def _notify(state, tr, event):
    try:
        import telegram_notify
        emoji = {"OPEN": "⚡", "TARGET": "✅", "TIME": "⏱", "MOMENTUM": "🛑"}.get(event, "•")
        structure = tr.get("structure", "calendar")
        side = ("CALL RATIO" if tr["side"] == "call" else "PUT SPREAD") \
            if structure == "calendar" else \
            (f"FAR-ONLY {'CALL' if tr['side'] == 'call' else 'PUT'} (trend regime)")
        if event == "OPEN":
            far = tr["far"]
            msg = (f"{emoji} OPEN · NIFTY Long-Term Premium ({side})\n"
                   f"BUY {far['qty']} {far['expiry']} {far['strike']}{'CE' if tr['side']=='call' else 'PE'} @ ₹{far['entry']:.1f}"
                   f" (discount {tr['discount_at_entry']*100:.0f}%)\n")
            if tr.get("shorts"):
                s0 = tr["shorts"][0]
                msg += (f"SELL {s0['qty']}×{len(tr['shorts'])} {s0['expiry']} {s0['strike']} @ ₹{s0['entry']:.1f}\n")
            if tr.get("wings"):
                w0 = tr["wings"][0]
                msg += (f"BUY wing {w0['qty']} {w0['expiry']} {w0['strike']} @ ₹{w0['entry']:.1f}\n")
            msg += f"target +{TARGET_PTS:.0f} pts · hold {TIME_STOP_MIN}-{TIME_STOP_DAYS}d · trade #{tr['id']}"
            telegram_notify.notify(msg)
        else:
            telegram_notify.notify(
                f"{emoji} CLOSE · NIFTY LTP {side} ({event})\n"
                f"P&L ₹{tr['pnl']:+,.0f} gross / ₹{tr.get('pnl_net', tr['pnl']):+,.0f} net "
                f"({tr['points']:+.0f} pts) · trade #{tr['id']}")
    except Exception:
        pass


def ledger_gaps(state) -> list:
    """Trade ids 1..next_id-1 that are absent from the ledger (deleted trades)."""
    have = {t["id"] for t in state["trades"]}
    return sorted(set(range(1, state.get("next_id", 1))) - have)


def publish_blocked(now, state, reason: str) -> None:
    """Keep the portal JSON alive even when no bhavcopy loads — stale-silent
    days read as a dead desk (Oct 5-7: cloud JSON frozen for 2 days)."""
    p = SNAPSHOT_FILE
    try:
        payload = json.loads(p.read_text()) if p.exists() else {}
    except Exception:
        payload = {}
    payload["updated_at"] = now.strftime("%d %b %Y %H:%M IST")
    payload["bhav_date"] = state.get("done_date") or ""
    payload["desk"] = "NIFTY Long-Term Premium"
    payload["status"] = "DEGRADED"
    payload["blocked"] = [reason]
    try:
        write_json(p, payload)
    except Exception as e:
        print(f"publish_blocked failed: {e}", flush=True)


def run_day() -> dict:
    """One EOD update: mark/exit opens, then scan for a new entry."""
    now = _now_ist()
    state = read_json(STATE_FILE, {"done_date": "", "trades": [], "next_id": 1})
    trades = state["trades"]

    day = now.date()
    if now.weekday() in IST_WEEKEND:
        return {"skipped": "weekend"}
    # the bhavcopy being processed: today if published, else walk back over
    # recent days (runners could not fetch some days — never go silent, the
    # 7-day walk mirrors the future-arb desk's proven self-fetch pattern)
    opts, bhav_date, day = None, None, None
    probe = now.date()
    for _ in range(7):
        if probe.weekday() not in IST_WEEKEND:
            cand = load_bhav(probe)
            if cand:
                opts = cand
                bhav_date = probe.isoformat()
                day = probe
                break
            if state.get("done_date") == probe.isoformat():
                break          # nothing newer than what we already processed
        probe -= timedelta(days=1)
    if not opts:
        publish_blocked(now, state,
                        "no bhavcopy available (downloads failing)")
        return {"skipped": "no bhavcopy"}
    if state.get("done_date") == bhav_date:
        return {"skipped": "already done"}

    spot = parity_spot(opts, day)
    iv = near_iv(opts, day, spot)
    # S4 regime memory: 3-trading-day NIFTY spot return (spot_history persisted
    # across runs; needs 4 points before the trend flag is trusted)
    hist = [h for h in state.get("spot_history", []) if h[0] != bhav_date]
    hist.append([bhav_date, spot])
    hist = hist[-15:]
    state["spot_history"] = hist
    trending = len(hist) >= 4 and spot / hist[-4][1] - 1 > REGIME_TREND_RET
    wk_spot, wk20 = weekly_20sma()
    bias = 0
    if wk_spot and wk20:
        bias = 1 if wk_spot > wk20 else -1
    board = discount_board(opts, day, spot, iv)

    # ---- manage the open structure first ----
    tr = open_trade(trades)
    if tr:
        tr["days_seen"] = tr.get("days_seen", 0) + 1
        _mark(tr, opts, day)
        pts = _trade_points(tr)
        # shorts that expired today: realize at today's mark
        # v2: never carry a short (or its wing) into its expiry day - close and
        # roll when expiry is today or tomorrow
        for s in tr["shorts"] + tr.get("wings", []):
            if s.get("exit") is None and _dte(s["expiry"], day) <= 1:
                s["exit"] = s.get("mark", s["entry"])
                s["exit_date"] = bhav_date
        live_short = next((s for s in reversed(tr.get("shorts", []))
                           if s.get("exit") is None), None)
        far_dte = _dte(tr["far"]["expiry"], day)
        short_expiring = any(s.get("exit_date") == bhav_date for s in tr["shorts"])
        if tr["days_seen"] >= TIME_STOP_DAYS:
            _close_trade(state, tr, "TIME", bhav_date, spot)
        elif far_dte < FAR_MIN_EXIT_DTE:
            _close_trade(state, tr, "FAR_EXPIRY", bhav_date, spot)
        elif tr["days_seen"] >= TIME_STOP_MIN and short_expiring:
            _close_trade(state, tr, "TIME_EXPIRY", bhav_date, spot)
        elif pts >= TARGET_PTS:
            _close_trade(state, tr, "TARGET", bhav_date, spot)
        elif pts <= -HARD_STOP_PTS:
            _close_trade(state, tr, "STOP", bhav_date, spot)
        elif (live_short and tr["side"] == "call" and spot
                and spot >= live_short["strike"] + MOMENTUM_BUFFER):
            _close_trade(state, tr, "MOMENTUM", bhav_date, spot)
        elif (live_short and tr["side"] == "put" and spot
                and spot <= live_short["strike"] - MOMENTUM_BUFFER):
            _close_trade(state, tr, "MOMENTUM", bhav_date, spot)
        else:
            # roll expired shorts so the position keeps harvesting
            rolled = any(s.get("exit_date") == bhav_date for s in tr["shorts"])
            if rolled and spot:
                leg = _near_leg(opts, day, spot, tr["side"])
                if leg:
                    exp, k, px, wk, wpx = leg
                    qty = tr["far"]["qty"] * SHORT_MULT
                    tr["shorts"].append(dict(
                        expiry=exp, strike=k, qty=qty, entry=px,
                        mark=px, exit=None, exit_date=None, rolled=True))
                    tr.setdefault("wings", []).append(dict(
                        expiry=exp, strike=wk, qty=qty, entry=wpx,
                        mark=wpx, exit=None, exit_date=None, rolled=True))

    # ---- new entry? (max 1 open, max 4/month; side follows the DISCOUNT —
    # video: both a put spread AND a call ratio were taken the same day in a
    # falling market; the 1:2 call ratio is built to profit either way) ----
    # OWNER PAUSE 6 Nov 2026: 8 trades, 28.6% WR, -Rs 63,101 realized after
    # the 6 Oct gate drop (20% -> 5%). New entries stopped; the open trade
    # kept being managed (+Rs 18,304 on exit 9 Nov).
    # REOPENED by owner 9 Nov 2026 with the S4 regime switch (far-only
    # entries in trending rallies) as the new gate.
    NEW_ENTRIES_PAUSED = False
    blocked = []
    if NEW_ENTRIES_PAUSED:
        blocked.append("entries paused by owner 6 Nov (28.6% WR, -63k) — gate review pending")
    elif open_trade(trades) is None:
        month = bhav_date[:7]
        month_net = sum(net_pnl(t) for t in trades
                        if t.get("status") == "CLOSED"
                        and str(t.get("exit_date", ""))[:7] == month)
        if _month_count(trades, month) >= MAX_TRADES_MONTH:
            blocked.append(f"month cap ({MAX_TRADES_MONTH}/month)")
        elif month_net <= MONTH_LOSS_LIMIT:
            blocked.append(f"monthly loss limit hit (net Rs {month_net:,.0f} <= "
                           f"Rs {MONTH_LOSS_LIMIT:,.0f}) - no new entries this month")
        elif not spot or not iv:
            blocked.append("spot/IV unavailable")
        else:
            cands = [b for b in board if b["discount"] >= TRADE_DISCOUNT]
            if not cands:
                # report the TRUE best discount on the chain, even below the
                # board-display gate, so "why no trade" is answerable at a glance
                global BOARD_DISCOUNT
                saved_gate = BOARD_DISCOUNT
                try:
                    BOARD_DISCOUNT = -9
                    all_rows = discount_board(opts, day, spot, iv)
                finally:
                    BOARD_DISCOUNT = saved_gate
                best_pct = max((b["discount"] for b in all_rows), default=0) * 100
                blocked.append(f"no discount >= {TRADE_DISCOUNT:.0%} "
                               f"(best {best_pct:.0f}% of {len(all_rows)} scanned)")
            else:
                best = cands[0]
                want = "call" if best["opt"] == "CE" else "put"
                # S4 structure switch: trending rally -> FAR-ONLY (no short leg);
                # range -> calendar (far + near-weekly short) as before
                structure = "far-only" if trending else "calendar"
                leg = _near_leg(opts, day, spot, want) if structure == "calendar" else None
                if structure == "calendar" and not leg:
                    blocked.append(f"no hedged weekly short with premium >= Rs "
                                   f"{MIN_SHORT_PREMIUM:.0f} and net credit >= {MIN_NET_CREDIT:.0f}")
                else:
                    credit = (leg[2] - leg[4]) if leg else None
                    lots, why = choose_lots(trades, month_net, best["discount"],
                                            best["price"], credit)
                    qty_e = LOT_SIZE * lots
                    tr = dict(
                        id=state.get("next_id", 1), side=want,
                        entry_date=bhav_date, days_seen=1, status="OPEN",
                        spot_entry=spot, iv_near_entry=round(iv, 3),
                        discount_at_entry=best["discount"],
                        structure=structure, rules="v2", lot_size=LOT_SIZE,
                        lots=lots, sizing=why, capital=CAPITAL,
                        far=dict(expiry=best["expiry"], strike=best["strike"],
                                 qty=qty_e, entry=best["price"], mark=best["price"],
                                 exit=None, exit_date=None),
                        shorts=([dict(expiry=leg[0], strike=leg[1], qty=qty_e * SHORT_MULT,
                                      entry=leg[2], mark=leg[2], exit=None,
                                      exit_date=None)] if leg else []),
                        wings=([dict(expiry=leg[0], strike=leg[3], qty=qty_e,
                                     entry=leg[4], mark=leg[4], exit=None,
                                     exit_date=None)] if leg else []),
                        pnl=None, points=None, exit_reason=None)
                    trades.append(tr)
                    state["next_id"] = tr["id"] + 1
                    _notify(state, tr, "OPEN")

    gaps = ledger_gaps(state)
    if gaps:
        blocked.append(f"LEDGER GAP: trade ids {gaps} missing - trades must never be deleted")
    state["done_date"] = bhav_date
    write_json(STATE_FILE, state)
    snap = snapshot(state, board, spot, iv, wk_spot, wk20, bias, blocked, bhav_date)
    write_json(SNAPSHOT_FILE, snap)
    return snap


def _stats(vals):
    w = [x for x in vals if x > 0]
    l = [x for x in vals if x <= 0]
    eq = peak = dd = 0.0
    for x in vals:
        eq += x
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return {"wins": len(w),
            "win_rate": round(100 * len(w) / len(vals), 1) if vals else 0,
            "total": round(sum(vals), 2),
            "pf": round(sum(w) / -sum(l), 2) if l and sum(l) else None,
            "worst": round(min(vals), 2) if vals else 0,
            "dd": round(dd, 2)}


def _summ(closed):
    """Headline numbers use the P&L AS RECORDED on each trade (never rewritten).
    Estimated costs/slippage are reported alongside, not subtracted."""
    g = _stats([t.get("pnl") or 0 for t in closed])
    n = _stats([net_pnl(t) for t in closed])
    return {"closed": len(closed), "wins": g["wins"], "win_rate": g["win_rate"],
            "realized": g["total"], "realized_gross": g["total"],
            "profit_factor": g["pf"], "worst": g["worst"], "max_drawdown": g["dd"],
            "costs": round(sum(est_costs(t) for t in closed), 2),
            "realized_net_est": n["total"], "win_rate_net_est": n["win_rate"],
            "profit_factor_net_est": n["pf"]}


def snapshot(state, board, spot, iv, wk_spot, wk20, bias, blocked, bhav_date):
    trades = state["trades"]
    closed = [t for t in trades if t["status"] == "CLOSED"]
    opens = [t for t in trades if t["status"] == "OPEN"]
    allsum = _summ(closed)                      # every trade ever taken
    head = [t for t in closed if t.get("headline", True)]
    excl = [t for t in closed if not t.get("headline", True)]
    hs = _summ(head)                            # HEADLINE = P&L as recorded
    wins = hs["wins"]
    realized = hs["realized"]
    unreal = round(sum(_trade_points(t) * t["far"]["qty"] for t in opens), 2)
    month = bhav_date[:7]
    return {
        "updated_at": _now_ist().strftime("%d %b %Y %H:%M IST"),
        "bhav_date": bhav_date,
        "desk": "NIFTY Long-Term Premium",
        "status": "RUNNING",
        "strategy": {
            "rule": ("NK sir (video SMky9fADQZw): BUY the discounted far-expiry NIFTY option "
                     "(fair value from near-month IV), SELL nearer-weekly premium against it — "
                     "buyer at discount + seller at price. Discounted CALL -> 1:2 ratio "
                     "(profits if market falls OR rises; only fast momentum hurts). "
                     "Discounted PUT -> spread. Shorts 1:1 and (v2, 15 Dec) HEDGED with a +200-pt long wing, premium >= Rs40, never carried into expiry day. "
                     "S4 regime switch (7 Nov replay): when the NIFTY spot 3-day return "
                     "> +1.5% (trending rally) the desk enters the FAR LEG ONLY — the "
                     "Nov 2-6 -75k came from call calendars re-entered daily into a rally. "
                     "v2.2 sizing: 1-3 lots of 65 on Rs 5L (base 1; +1 discount >= 10%; +1 hedged credit >= 40 pts; back to 1 after a stop/2 losses/losing month; stop-risk <= 3% of capital). v1 history: 3 x 75. P&L as recorded; estimated costs shown separately."),
            "exits": (f"target +{TARGET_PTS:.0f} pts · hold {TIME_STOP_MIN}-{TIME_STOP_DAYS} sessions (exit at first short-roll day from session {TIME_STOP_MIN}) · "
                      f"momentum exit on close through the short strike +/-{MOMENTUM_BUFFER:.0f} pt buffer · "
                      "expired shorts rolled to the next weekly (keep selling)"),
            "caps": (f"max {MAX_TRADES_MONTH} trades/month · 1 open structure · signal: discount >= {TRADE_DISCOUNT:.0%}"
                     f" · month net-loss limit Rs {-MONTH_LOSS_LIMIT:,.0f}"),
            "cadence": "EOD bhavcopy marks (intraday fills approximated by closes)",
            "source": "NK Stock Talk session 2026-10-03; rules doc NK_NIFTY_PREMIUM_RULES.md",
        },
        "levels": {"spot": round(spot, 1) if spot else None,
                   "weekly_20sma": round(wk20, 1) if wk20 else None,
                   "near_iv": round(iv, 3) if iv else None,
                   "bias": {1: "above 20W-SMA (call side)", -1: "below (put side)",
                            0: "unknown"}[bias]},
        "board": board,
        "blocked": blocked,
        "open": [{"id": t["id"], "side": t["side"], "entry": t["entry_date"],
                  "days": t["days_seen"], "points": round(_trade_points(t), 1),
                  "structure": t.get("structure", "calendar"),
                  "far": t["far"], "shorts": t["shorts"],
                  "wings": t.get("wings", []), "rules": t.get("rules", "v1"),
                  "lots": t.get("lots"), "sizing": t.get("sizing")}
                 for t in opens],
        "trades": [{"id": t["id"], "side": t["side"], "entry": t["entry_date"],
                    "exit": t.get("exit_date"), "reason": t.get("exit_reason"),
                    "points": t.get("points"),
                    "pnl": t.get("pnl"),            # as recorded, never rewritten
                    "pnl_net_est": net_pnl(t) if t["status"] == "CLOSED" else None,
                    "costs": est_costs(t) if t["status"] == "CLOSED" else None,
                    "rules": t.get("rules", "v1"),
                    "qty": t["far"]["qty"], "lots": t.get("lots"),
                    "structure": t.get("structure", "calendar"),
                    "discount_at_entry": t.get("discount_at_entry")}
                   for t in trades[-40:] if t.get("headline", True)],
        "excluded_trades": [{"id": t["id"], "entry": t["entry_date"], "exit": t.get("exit_date"),
                             "pnl": t.get("pnl")} for t in excl],
        "summary": {"trades": len(head) + len(opens), "closed": len(head),
                    "open": len(opens),
                    "this_month": _month_count(trades, month),
                    "wins": wins,
                    "win_rate": hs["win_rate"],
                    "realized": realized, "unrealized": unreal,
                    "realized_gross": hs["realized_gross"],
                    "costs": hs["costs"],
                    "realized_net_est": hs["realized_net_est"],
                    "profit_factor_net_est": hs["profit_factor_net_est"],
                    "profit_factor": hs["profit_factor"],
                    "worst": hs["worst"],
                    "max_drawdown": hs["max_drawdown"],
                    "basis": "P&L as recorded on each trade (existing trades never "
                             "rewritten); estimated costs shown separately. Trades "
                             "flagged headline=false stay in the ledger and are listed "
                             "under excluded_trades"},
        "summary_all": allsum,
        "summary_v1": _summ([t for t in head if t.get("rules", "v1") == "v1"]),
        "summary_v2": _summ([t for t in head if t.get("rules") == "v2"]),
        "ledger_gaps": ledger_gaps(state),
        "cost_model": {"lot_size": LOT_SIZE, "lots": LOTS, "slip_far_pts": SLIP_FAR,
                       "slip_near_pts": SLIP_NEAR, "stt_sell": STT_SELL,
                       "brokerage_per_order": BROKERAGE},
    }


def tick() -> None:
    """Piggyback entry: gc ticks call this; work happens on the first
    weekday tick >= 18:45 IST (bhavcopy has landed by then)."""
    n = _now_ist()
    if n.weekday() in IST_WEEKEND:
        return
    if n.hour < 18 or (n.hour == 18 and n.minute < 45):
        return
    try:
        run_day()
    except Exception as e:
        print(f"nifty ltp tick failed: {e}", flush=True)


if __name__ == "__main__":
    import json
    print(json.dumps(run_day(), indent=1, default=str))
