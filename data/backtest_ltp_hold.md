# LTP v2 hold-length backtest

Window 2026-09-15 → 2026-12-27 · 69 sessions with data (5 missing) · 1 lot = 65 qty · net of estimated costs

| Hold (sessions; w = live 6-8 window) | Trades | Win % | Gross ₹ | Costs ₹ | **Net ₹** | Net/trade ₹ | PF | Worst ₹ | Max DD ₹ | Avg pts | Exits |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 4 | 27 | 77.8 | 148,844 | 54,180 | **148,844** | 5,513 | 9.3 | -8,600 | -8,600 | 47.4 | {'TIME': 15, 'MOMENTUM': 4, 'TARGET': 8} |
| 7 | 15 | 80.0 | 99,323 | 33,672 | **99,323** | 6,622 | 6.03 | -7,927 | -10,137 | 59.7 | {'TIME': 6, 'TARGET': 7, 'MOMENTUM': 2} |
| 8 | 17 | 82.4 | 129,197 | 34,478 | **129,197** | 7,600 | 9.12 | -7,520 | -9,633 | 69.3 | {'TIME': 6, 'MOMENTUM': 3, 'TARGET': 8} |
| 6-8 window | 19 | 89.5 | 140,618 | 38,148 | **140,618** | 7,401 | 11.6 | -7,520 | -7,520 | 70.9 | {'TIME': 4, 'TIME_EXPIRY': 4, 'MOMENTUM': 3, 'TARGET': 8} |

Per-variant trades are in data/backtest_ltp_hold.json.

Caveats: end-of-day prices only; slippage/costs are the engine's assumptions; small sample; 'w' is the live v2.1 rule (exit at the first short-roll day from session 6, never later than session 8).

Missing bhavcopy dates: 2026-10-02, 2026-10-20, 2026-11-10, 2026-11-24, 2026-12-25
