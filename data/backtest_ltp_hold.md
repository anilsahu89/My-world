# LTP v2 hold-length backtest

Window 2026-09-15 → 2026-12-16 · 62 sessions with data (5 missing) · 1 lot = 65 qty · net of estimated costs

| Hold (sessions; w = live 6-8 window) | Trades | Win % | Gross ₹ | Costs ₹ | **Net ₹** | Net/trade ₹ | PF | Worst ₹ | Max DD ₹ | Avg pts | Exits |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 4 | 25 | 52.0 | 75,052 | 23,614 | **51,438** | 2,058 | 3.79 | -5,347 | -6,244 | 46.2 | {'TIME': 13, 'MOMENTUM': 4, 'TARGET': 8} |
| 7 | 17 | 64.7 | 66,284 | 16,928 | **49,355** | 2,903 | 5.01 | -3,984 | -7,030 | 60.0 | {'TIME': 7, 'TARGET': 8, 'MOMENTUM': 2} |
| 8 | 15 | 60.0 | 70,642 | 15,830 | **54,812** | 3,654 | 4.97 | -5,069 | -10,220 | 72.5 | {'TIME': 5, 'MOMENTUM': 3, 'TARGET': 7} |
| 6-8 window | 17 | 70.6 | 78,673 | 17,021 | **61,652** | 3,627 | 7.55 | -5,069 | -5,443 | 71.2 | {'TIME': 4, 'TIME_EXPIRY': 3, 'MOMENTUM': 3, 'TARGET': 7} |

Per-variant trades are in data/backtest_ltp_hold.json.

Caveats: end-of-day prices only; slippage/costs are the engine's assumptions; small sample; 'w' is the live v2.1 rule (exit at the first short-roll day from session 6, never later than session 8).

Missing bhavcopy dates: 2026-10-02, 2026-10-20, 2026-11-10, 2026-11-24, 2026-12-16
