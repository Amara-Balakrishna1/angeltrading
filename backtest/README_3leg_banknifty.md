# 3-Leg Options Strategy Backtest

## Overview

This backtest engine implements a 3-leg options strategy for BANKNIFTY and SENSEX indices using historical spot data and theoretical option prices calculated with the Black-Scholes model. No option OHLC is fetched from the API.

## Strategy Details

**Entry:** 9:30 AM  
**Exit:** 3:10 PM  
**Dynamic Exit:** If loss > 2,000, move Spread 2 closer by 500 points towards ATM. If Spread 2 touches/crosses Spread 1, exit position.  
**Hedging:** Buy the hedge when **Spread 1 (leg 1 short) is in profit by more than 5,000** (scaled by x-factor), or at 11:00 AM if total strategy P&L is negative (2x multiplier). Main 3 legs only monitored during hours 12, 13, 14.

**Hedge Stop-Loss:** Mirrors the live broker-side `STOPLOSS_LIMIT` order. The trigger is fixed at hedge entry (`entry - loss_limit / hedge_qty`, rounded up to the 0.05 tick) and checked on every 15-minute bar. The exit is booked at the trigger price, so the hedge P&L is approximately `-loss_limit` instead of the observed mark at the next 30-minute checkpoint.

### Decision Modes (`--side {AUTO,CE,PE}`)

- **`AUTO` (Default):** Evaluates trend at 9:30 AM:
  - If `Spot(09:30) >= Open(09:15)`: Bullish $\rightarrow$ execute **CE Strategy** with **PE Hedge**
  - If `Spot(09:30) < Open(09:15)`: Bearish $\rightarrow$ execute **PE Strategy** with **CE Hedge**
- **`CE` (Bullish):** Always trade CE ratio spread with PE hedge
- **`PE` (Bearish):** Always trade PE ratio spread with CE hedge

### Position Structure

| Leg | CE Strategy (Bullish) | PE Strategy (Bearish) |
| :--- | :--- | :--- |
| **Leg 1 (Long)** | BUY ATM CE | BUY ATM PE |
| **Leg 2 (Spread 1 Short)** | SELL ATM + 1000 CE | SELL ATM - 1000 PE |
| **Leg 3 (Spread 2 Short)** | SELL ATM + 2500 CE | SELL ATM - 2500 PE |
| **Hedge Leg (11:00 if P&L < 0)** | BUY ATM - 1000 PE | BUY ATM + 1000 CE |
| **Spread 2 Adjustment** | Move -500 pts down | Move +500 pts up |
| **Spread Adjustment Exit** | `Spread 2 <= Spread 1` | `Spread 2 >= Spread 1` |

> **Spread 2 is disabled by default.** The strategy runs in 2-leg mode (ATM + Spread 1) unless you pass `--enable-spread-2`. The same flag exists in the live runner (`live/threelegs_banknifty/main.py`).

## Features

- **Hourly P&L Monitoring:** Calculates strategy P&L at 10:00, 11:00, 12:00, 13:00, 14:00, 15:00, and 15:10
- **Leg-wise Analysis:** Breaks down P&L by individual option legs
- **Risk Analysis:** Tracks maximum hourly profit/loss, drawdowns, and MTM extremes
- **30-Day Statistics:** Comprehensive performance metrics including win rate, profit factor, consecutive wins/losses
- **Combined Results:** Aggregated analysis for BANKNIFTY + SENSEX
- **Custom Date Support:** Run backtests for specific historical periods
- **Data Quality Checks:** Handles missing data and marks unavailable data appropriately

## Usage

### Basic Usage

Run backtest for both BANKNIFTY and SENSEX for the last 30 trading days:

```bash
python backtest/backtest_3leg_banknifty.py
```

### Spread 2 Toggle

The third (Spread 2) leg is off by default, so the backtest trades the 2-leg setup (ATM + Spread 1). Enable the full 3-leg setup with:

```bash
python backtest/backtest_3leg_banknifty.py --enable-spread-2
```

### Side / Decision Options

```bash
# Automated decision at 9:30 AM (default):
python backtest/backtest_3leg_banknifty.py --side AUTO

# Force CE 3-leg strategy (with PE hedge):
python backtest/backtest_3leg_banknifty.py --side CE

# Force PE 3-leg strategy (with CE hedge):
python backtest/backtest_3leg_banknifty.py --side PE
```

### Instrument-Specific Backtest

Run backtest for only BANKNIFTY:

```bash
python backtest/backtest_3leg_banknifty.py --instrument BANKNIFTY
```

Run backtest for only SENSEX:

```bash
python backtest/backtest_3leg_banknifty.py --instrument SENSEX
```

### Custom Number of Days

Run backtest for a specific number of trading days:

```bash
python backtest/backtest_3leg_banknifty.py --days 15
```

### Custom Lot Size

Run backtest with a specific number of lots (default: 1 lot):

```bash
# 5 lots for BANKNIFTY (5 × 15 = 75 quantity)
python backtest/backtest_3leg_banknifty.py --instrument BANKNIFTY --lots 5

# 10 lots for SENSEX (10 × 20 = 200 quantity)
python backtest/backtest_3leg_banknifty.py --instrument SENSEX --lots 10
```

### Custom Date Range

Run backtest ending on a specific date:

```bash
python backtest/backtest_3leg_banknifty.py --custom-date 2026-09-15
```

### Combined Options

Run 15-day backtest for BANKNIFTY ending on 2026-09-10:

```bash
python backtest/backtest_3leg_banknifty.py --instrument BANKNIFTY --days 15 --custom-date 2026-09-10
```

## Output

### Console Output

The script provides the following tables and summaries:

1. **Daily Results Table:** Shows entry prices and hourly P&L for each trading day
2. **Leg-wise P&L Table:** Breaks down final P&L by individual option legs
3. **Hourly Risk Analysis:** Shows maximum profit/loss, drawdowns, and extreme MTM for each day
4. **30-Day Summary:** Comprehensive statistics including:
   - Total P&L
   - Average/Median Daily P&L
   - Win Rate
   - Maximum Single-Day Profit/Loss
   - Maximum Drawdown
   - Profit Factor
   - Consecutive Winning/Losing Days
5. **Hourly Performance Summary:** Shows average P&L, win rate, and best/worst performance for each hour
6. **Combined Results:** Aggregated metrics when running both instruments

### CSV Output

Detailed results are saved to `data/backtest_3leg_{INSTRUMENT}_{DATE}.csv` with the following columns:

- Date, Instrument, ATM Strike
- Entry prices for all three legs
- Hourly P&L (10:00, 11:00, 12:00, 13:00, 14:00, 15:00, 15:10)
- Final P&L
- Risk metrics (max hourly profit/loss, drawdown, etc.)
- Lot size

## Configuration

### Instrument Settings

Instrument configurations are defined in `INSTRUMENTS_CONFIG`:

- **BANKNIFTY:** Lot size 15, strike step 100, spreads 1000/1500
- **SENSEX:** Lot size 20, strike step 100, spreads 1000/1500

### Strategy Parameters

- **Entry Time:** 9:30 AM
- **Exit Time:** 3:10 PM
- **Monitoring Times:** 10:00, 11:00, 12:00, 13:00, 14:00, 15:00, 15:10
- **Strike Spreads:** +1000 and +1500 points from ATM

### Option Pricing (Black-Scholes)

All option legs are priced theoretically from the spot series:

$$C = S e^{-qT} N(d_1) - K e^{-rT} N(d_2)$$
$$P = K e^{-rT} N(-d_2) - S e^{-qT} N(-d_1)$$
$$d_1 = \frac{\ln(S/K) + (r - q + \tfrac{1}{2}\sigma^2)T}{\sigma\sqrt{T}}, \quad d_2 = d_1 - \sigma\sqrt{T}$$

Defaults (overridable via CLI):

- **Implied volatility (`--iv`):** 0.15 (15%)
- **Risk-free rate (`--risk-free-rate`):** 0.065 (6.5%)
- **Dividend yield (`--dividend-yield`):** 0.0
- **Time to expiry:** calendar time until 15:30 IST on the expiry date

```bash
# Custom volatility and rate assumptions
python backtest/backtest_3leg_banknifty.py --iv 0.18 --risk-free-rate 0.07
```

## Data Requirements

- Angel One SmartAPI credentials (configured in `config.py`)
- Historical 15-minute OHLC data for spot indices (cached locally)
- Instrument master file for expiry and lot-size selection
- **No option OHLC data is required** — option prices are generated by the model

### Instrument Master Download

The script downloads Angel One's complete instrument master file (~151,599 records) which includes:
- All exchange segments (NSE, BSE, NFO, BFO, MCX, etc.)
- All instrument types (equities, options, futures, commodities, currencies)
- All tradable symbols

**Why so many records?** Angel One provides a single master file containing all tradable instruments across all exchanges. This is unavoidable when using their API.

**Optimization:** The script implements intelligent caching:
- First run: Downloads and caches the full master file (~10-30 seconds)
- Subsequent runs: Uses cached file (instant loading)
- The script automatically filters to only the relevant instruments (e.g., 927 BANKNIFTY options vs 151,599 total records)

**Cache location:** `backtest/cache_3leg/instrument_master.json`

## Data Quality

The script implements strict data quality rules:

- Does not use missing or interpolated option prices
- Marks days with insufficient data as "DATA UNAVAILABLE"
- Uses actual listed strikes available for each expiry
- Verifies all contracts belong to the same expiry
- Uses historical lot sizes applicable on each date
- No future information leakage in strike/expiry selection

## Performance

- **Caching:** Option data is cached locally to avoid repeated API calls
- **Rate Limiting:** Built-in rate limiting for API requests
- **Chunked Data Fetching:** Option data fetched in time chunks to manage API limits

## Error Handling

- API connection failures with retry logic
- Missing option contract handling
- Data validation and quality checks
- Graceful degradation when data is unavailable

## Example Output

```
================================================================================
  3-LEG OPTIONS STRATEGY BACKTEST: BANKNIFTY
================================================================================
  Strategy: BUY ATM CE, SELL ATM+1000 CE, SELL ATM+1500 CE
  Entry: 9:30 AM | Exit: 3:10 PM
  No stop-loss or target
================================================================================

[1/5] Authenticating with Angel One SmartAPI...
      ✓ Connected successfully.
[2/5] Determining trading dates...
      ✓ Selected 30 trading days:
        2026-08-14  --->  2026-09-18
...
```

## Notes

- The script uses the actual option prices from the market, not theoretical pricing models
- All P&L calculations are based on the close price of each hourly candle
- The strategy uses the monthly expiry for each trading day: the last listed expiry in that calendar month (holiday-adjusted), or the calculated last Tuesday of the month when the date is not in the current scrip master
- No stop-loss or target is applied - pure time-based exit at 3:10 PM
- Results can be reproduced using the saved CSV files