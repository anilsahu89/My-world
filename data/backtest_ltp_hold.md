# LTP v2 hold-length backtest

Window 2026-09-15 → 2026-12-27 · 69 sessions with data (5 missing) · 1 lot = 65 qty · net of estimated costs

| Hold (sessions; w = live 6-8 window) | Trades | Win % | Gross ₹ | Est. costs ₹ | **Net of est. costs ₹** | Net/trade ₹ | PF gross | PF net | Worst (gross) ₹ | Max DD (gross) ₹ | Avg lots | Avg pts | Exits |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 4 | 27 | 77.8 | 148,844 | 54,180 | **94,663** | 3,506 | 9.3 | 3.4 | -8,600 | -8,600 | 1.81 | 47.4 | {'TIME': 15, 'MOMENTUM': 4, 'TARGET': 8} |
| 7 | 15 | 80.0 | 99,323 | 33,672 | **65,651** | 4,377 | 6.03 | 2.89 | -7,927 | -10,137 | 1.93 | 59.7 | {'TIME': 6, 'TARGET': 7, 'MOMENTUM': 2} |
| 8 | 17 | 82.4 | 129,197 | 34,478 | **94,720** | 5,572 | 9.12 | 4.39 | -7,520 | -9,633 | 1.71 | 69.3 | {'TIME': 6, 'MOMENTUM': 3, 'TARGET': 8} |
| 6-8 window | 19 | 89.5 | 140,618 | 38,148 | **102,470** | 5,393 | 11.6 | 5.07 | -7,520 | -7,520 | 1.74 | 70.9 | {'TIME': 4, 'TIME_EXPIRY': 4, 'MOMENTUM': 3, 'TARGET': 8} |

Per-variant trades are in data/backtest_ltp_hold.json.

Caveats: end-of-day prices only; slippage/costs are the engine's assumptions; small sample; 'w' is the live v2.1 rule (exit at the first short-roll day from session 6, never later than session 8).

Missing bhavcopy dates: 2026-10-02, 2026-10-20, 2026-11-10, 2026-11-24, 2026-12-25
