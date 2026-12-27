#!/usr/bin/env python3
"""Replay the Long-Term Premium desk (v2 rules) over past NSE bhavcopies with
different time-stops (hold lengths).

It drives the LIVE engine (cloud_nifty_ltp.run_day) day by day, so entries,
the hedge wing, the Rs 40 premium floor, rolls, stops, monthly caps and the
net-of-cost model are exactly what the paper desk runs - only TIME_STOP_DAYS
changes between variants.  1 lot = 65 qty.

    python scanners/backtest_ltp_hold.py [--start 2026-09-15] [--end 2026-12-15]
                                         [--holds 4,6,7,8]

Writes data/backtest_ltp_hold.json and data/backtest_ltp_hold.md.
Caveats (also written into the report): end-of-day prices only (no intraday
gaps/stops), slippage is an assumption, few trades => wide error bars.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT_JSON = HERE.parent / "data" / "backtest_ltp_hold.json"
OUT_MD = HERE.parent / "data" / "backtest_ltp_hold.md"


def load_engine():
    spec = importlib.util.spec_from_file_location("ltp", HERE / "cloud_nifty_ltp.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def trading_days(start: date, end: date):
    d = start
    while d <= end:
        if d.weekday() < 5:
            yield d
        d += timedelta(days=1)


def run_variant(ltp, days, chains, hold, tmp: Path, max_lots=None):
    if max_lots is not None:           # sizing cap: 1 = flat 1 lot, 3 = live v2.2 sizing
        ltp.MAX_LOTS = int(max_lots)
    if hold == "w":                    # the live v2.1 rule: 6-8 session window
        ltp.TIME_STOP_MIN, ltp.TIME_STOP_DAYS = 6, 8
    else:                              # flat N-session time-stop (window guard off)
        ltp.TIME_STOP_MIN, ltp.TIME_STOP_DAYS = 10 ** 6, int(hold)
    ltp.STATE_FILE = tmp / f"state_{hold}_{max_lots}.json"
    ltp.SNAPSHOT_FILE = tmp / f"snap_{hold}_{max_lots}.json"
    for f in (ltp.STATE_FILE, ltp.SNAPSHOT_FILE):
        if f.exists():
            f.unlink()
    cur = {"d": None}
    ltp._now_ist = lambda: datetime(cur["d"].year, cur["d"].month, cur["d"].day, 19, 0)
    ltp.weekly_20sma = lambda: (None, None)      # bias is display-only, not a trade rule
    ltp._notify = lambda *a, **k: None
    ltp.load_bhav = lambda d: chains.get(d, {})
    for d in days:
        if d not in chains:
            continue
        cur["d"] = d
        ltp.run_day()
    return json.loads(ltp.STATE_FILE.read_text())


def describe(ltp, state, hold):
    trades = state["trades"]
    closed = [t for t in trades if t["status"] == "CLOSED"]
    rows = []
    for t in closed:
        rows.append({
            "id": t["id"], "side": t["side"], "structure": t.get("structure"),
            "entry": t["entry_date"], "exit": t["exit_date"],
            "reason": t["exit_reason"], "sessions_held": t.get("days_seen"),
            "far": f'{t["far"]["expiry"]} {t["far"]["strike"]:.0f}',
            "discount": round(t.get("discount_at_entry", 0), 3),
            "rolls": max(0, len(t["shorts"]) - 1), "lots": t.get("lots", 1),
            "points": t.get("points"), "gross": t["pnl"],
            "costs": ltp.est_costs(t), "net": ltp.net_pnl(t)})
    opens = [t for t in trades if t["status"] == "OPEN"]
    open_rows = [{"id": t["id"], "side": t["side"], "entry": t["entry_date"],
                  "sessions_held": t.get("days_seen"),
                  "unrealized_points": round(ltp._trade_points(t), 1),
                  "unrealized_gross": round(ltp._trade_points(t) * t["far"]["qty"], 0)}
                 for t in opens]
    s = ltp._summ(closed)
    reasons = {}
    for r in rows:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    s.update(hold=hold, avg_net=round(s["realized_net_est"] / len(rows), 0) if rows else 0,
             avg_points=round(sum(r["points"] for r in rows) / len(rows), 1) if rows else 0,
             avg_sessions=round(sum(r["sessions_held"] or 0 for r in rows) / len(rows), 1) if rows else 0,
             exit_reasons=reasons)
    return {"summary": s, "trades": rows, "open_at_end": open_rows}


def write_report(res, meta):
    L = ["# LTP v2 hold-length backtest", "",
         f"Window {meta['start']} → {meta['end']} · {meta['days_with_data']} sessions with data "
         f"({len(meta['missing'])} missing) · 1 lot = 65 qty · net of estimated costs", "",
         "| Hold (sessions; w = live 6-8 window) | Trades | Win % | Gross ₹ | Est. costs ₹ | **Net of est. costs ₹** | Net/trade ₹ | PF gross | PF net | Worst (gross) ₹ | Max DD (gross) ₹ | Avg lots | Avg pts | Exits |",
         "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for h, r in res.items():
        s = r["summary"]
        label = h.replace("w", "6-8 window") if str(h).startswith("w") else h
        L.append(f"| {label} | {s['closed']} | {s['win_rate']} | {s['realized_gross']:,.0f} | {s['costs']:,.0f} | "
                 f"**{s['realized_net_est']:,.0f}** | {s['avg_net']:,.0f} | {s['profit_factor']} | "
                 f"{s['profit_factor_net_est']} | {s['worst']:,.0f} | "
                 f"{s['max_drawdown']:,.0f} | {s.get('avg_lots', 1)} | {s['avg_points']} | {s['exit_reasons']} |")
    L += ["", "Per-variant trades are in data/backtest_ltp_hold.json.", "",
          "Caveats: end-of-day prices only; slippage/costs are the engine's assumptions; "
          "small sample; 'w' is the live v2.1 rule (exit at the first short-roll day from session 6, never later than session 8).", ""]
    if meta["missing"]:
        L.append("Missing bhavcopy dates: " + ", ".join(meta["missing"]))
    OUT_MD.write_text("\n".join(L) + "\n")


def main(argv=None, ltp=None, chain_fn=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-09-15")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--holds", default="4,7,8,w")
    ap.add_argument("--maxlots", default="", help="e.g. 1,3 -> compare flat 1 lot vs sizing up to 3")
    a = ap.parse_args(argv)
    ltp = ltp or load_engine()
    start, end = date.fromisoformat(a.start), date.fromisoformat(a.end)
    days = list(trading_days(start, end))
    chains, missing = {}, []
    fetch = chain_fn or ltp.load_bhav
    for d in days:
        c = {}
        for attempt in range(3):
            c = fetch(d)
            if c:
                break
            time.sleep(1.5)
        if c:
            chains[d] = c
        else:
            missing.append(d.isoformat())
    print(f"chains loaded: {len(chains)}/{len(days)}; missing (holidays/blocked): {missing}", flush=True)
    if len(chains) < 20:
        print("too few sessions loaded - aborting", flush=True)
        return 2
    tmp = Path(tempfile.mkdtemp())
    res = {}
    mls = [x.strip() for x in a.maxlots.split(",") if x.strip()] or [None]
    combos = [(h.strip(), ml) for h in a.holds.split(",") for ml in mls]
    for h, ml in combos:
        key = h if ml is None else f"{h}@{ml}lot"
        st = run_variant(ltp, days, chains, h, tmp, ml)
        res[key] = describe(ltp, st, h)
        s = res[key]["summary"]
        rows_ = res[key]["trades"]
        s["avg_lots"] = round(sum(r["lots"] for r in rows_) / len(rows_), 2) if rows_ else 0
        print(f"hold {key}: trades {s['closed']} win {s['win_rate']}% gross {s['realized']:,.0f} net_est {s['realized_net_est']:,.0f} PF {s['profit_factor']}", flush=True)
    meta = {"start": a.start, "end": a.end, "days_with_data": len(chains), "missing": missing,
            "lot": ltp.LOT_SIZE, "lots": ltp.LOTS, "generated": datetime.now().isoformat(timespec="seconds")}
    OUT_JSON.write_text(json.dumps({"meta": meta, "variants": {str(k): v for k, v in res.items()}}, indent=1) + "\n")
    write_report(res, meta)
    print(OUT_MD.read_text(), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
