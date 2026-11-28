# Web Dashboards

Read-only HTTP dashboard viewers for each trading strategy.  
All viewers read from the shared `data/` folder — **no SmartAPI connection required**.

## Viewers

| File | Strategy | URL | Port |
|------|----------|-----|------|
| `web/backtest_viewer.py` | Breakout Strategy (BN + SENSEX) backtest & live trades | http://localhost:8765 | 8765 |
| `web/live_viewer.py` | Day Breakout dual-mode live dashboard | http://localhost:8766 | 8766 |

## Running

From the **project root** (`Angel-integration/`):

```bash
# Breakout Strategy / backtest viewer
python web/backtest_viewer.py

# Day Breakout live viewer
python web/live_viewer.py
```

## Notes

- Viewers do **not** place orders or connect to the broker.
- Data is read from `data/` (trade CSVs, logs, backtest results).
- Root `config.py` credentials are **not** needed for the viewers.
