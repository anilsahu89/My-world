# LTP v2 hold-length backtest

Window 2026-09-15 → 2026-12-15 · 61 sessions with data (5 missing) · 1 lot = 65 qty · net of estimated costs

| Hold (sessions) | Trades | Win % | Gross ₹ | Costs ₹ | **Net ₹** | Net/trade ₹ | PF | Worst ₹ | Max DD ₹ | Avg pts | Exits |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 4 | 25 | 52.0 | 75,052 | 23,614 | **51,438** | 2,058 | 3.79 | -5,347 | -6,244 | 46.2 | {'TIME': 13, 'MOMENTUM': 4, 'TARGET': 8} |
| 6 | 17 | 58.8 | 58,858 | 17,296 | **41,561** | 2,445 | 3.86 | -4,300 | -9,030 | 53.3 | {'TIME': 7, 'MOMENTUM': 3, 'TARGET': 7} |
| 7 | 16 | 68.8 | 65,107 | 15,584 | **49,523** | 3,095 | 5.08 | -3,984 | -7,030 | 62.6 | {'TIME': 6, 'TARGET': 8, 'MOMENTUM': 2} |
| 8 | 15 | 60.0 | 70,642 | 15,830 | **54,812** | 3,654 | 4.97 | -5,069 | -10,220 | 72.5 | {'TIME': 5, 'MOMENTUM': 3, 'TARGET': 7} |

Per-variant trades are in data/backtest_ltp_hold.json.

Caveats: end-of-day prices only; slippage/costs are the engine's assumptions; small sample; the 4-session row is the live v2 setting.

Missing bhavcopy dates: 2026-10-02, 2026-10-20, 2026-11-10, 2026-11-24, 2026-12-15
