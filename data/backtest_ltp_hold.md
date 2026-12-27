# LTP v2 hold-length backtest

Window 2026-01-05 → 2026-12-27 · 239 sessions with data (16 missing) · 1 lot = 65 qty · net of estimated costs

| Hold (sessions; w = live 6-8 window) | Trades | Win % | Gross ₹ | Est. costs ₹ | **Net of est. costs ₹** | Net/trade ₹ | PF gross | PF net | Worst (gross) ₹ | Max DD (gross) ₹ | Avg lots | Avg pts | Exits |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 6-8 window@1lot | 48 | 54.2 | 49,985 | 49,231 | **754** | 16 | 1.67 | 1.01 | -24,642 | -48,250 | 1.0 | 16.0 | {'TARGET': 12, 'TIME': 9, 'MOMENTUM': 8, 'TIME_EXPIRY': 16, 'STOP': 3} |
| 6-8 window@2lot | 48 | 54.2 | 88,988 | 73,402 | **15,586** | 325 | 1.84 | 1.11 | -49,283 | -75,302 | 1.4 | 16.0 | {'TARGET': 12, 'TIME': 9, 'MOMENTUM': 8, 'TIME_EXPIRY': 16, 'STOP': 3} |
| 6-8 window@3lot | 48 | 54.2 | 87,214 | 79,427 | **7,787** | 162 | 1.8 | 1.05 | -49,283 | -75,302 | 1.46 | 16.0 | {'TARGET': 12, 'TIME': 9, 'MOMENTUM': 8, 'TIME_EXPIRY': 16, 'STOP': 3} |

Per-variant trades are in data/backtest_ltp_hold.json.

Caveats: end-of-day prices only; slippage/costs are the engine's assumptions; small sample; 'w' is the live v2.1 rule (exit at the first short-roll day from session 6, never later than session 8).

Missing bhavcopy dates: 2026-01-15, 2026-01-26, 2026-03-03, 2026-03-26, 2026-03-31, 2026-04-03, 2026-04-14, 2026-05-01, 2026-05-28, 2026-06-26, 2026-09-14, 2026-10-02, 2026-10-20, 2026-11-10, 2026-11-24, 2026-12-25
