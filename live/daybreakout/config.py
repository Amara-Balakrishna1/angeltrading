"""
Configuration for Day Breakout Strategy.
"""

from pathlib import Path

# Paths
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
TRADES_FILE = DATA_DIR / "trades.csv"
TRIGGERED_TRADES_FILE = DATA_DIR / "triggered_trades.csv"
ORDERS_FILE = DATA_DIR / "orders.csv"

# Supported Instruments
INSTRUMENTS = {
    "NIFTY": {
        "name": "NIFTY",
        "display_name": "NIFTY 50",
        "spot_symbol": "Nifty 50",
        "spot_token": "99926000",
        "spot_exchange": "NSE",
        "option_exchange": "NFO",
        "strike_step": 50,
        "spread_width": 300,        # 300-point Bull Call / Bear Put Spread
        "csv_prefix": "NIFTY",
    },
    "SENSEX": {
        "name": "SENSEX",
        "display_name": "BSE SENSEX",
        "spot_symbol": "SENSEX",
        "spot_token": "99919000",
        "spot_exchange": "BSE",
        "option_exchange": "BFO",
        "strike_step": 100,
        "spread_width": 1000,       # 1,000-point Bull Call / Bear Put Spread
        "csv_prefix": "SENSEX",
    }
}

# Previous Day Range Window (same filter as the 15-minute backtest)
RANGE_CONFIG = {
    "start_time": "12:30",
    "end_time": "15:15",
    "interval": "FIFTEEN_MINUTE",
}

# Breakout Confirmation Settings
# Default live path matches the 15-minute backtest: act on completed candle closes.
BREAKOUT_CONFIG = {
    "confirm_mode": "15m",          # "15m" candle close (backtest) or "tick" 5-min LTP hold
    "confirmation_seconds": 300,    # Used only in tick mode
    "poll_interval_seconds": 1.0,   # Used only in tick mode
    "first_entry_hhmm": "09:30",    # Entry only 09:30 onward (skip earlier candles/ticks)
    "last_entry_hhmm": "14:45",     # No new entries after this candle start (matches backtest)
    "candle_close_buffer_seconds": 5,  # Wait after the 15m boundary before fetching the close
    "eod_exit_hhmm": "15:10",       # Normal EOD exit time
    "expiry_exit_hhmm": "14:45",    # EOD exit time on expiry day
    "market_open_hhmm": "09:15",    # Exchange session start (orders placed outside it cannot fill)
    "market_close_hhmm": "15:30",   # Exchange session end
}

# Risk Management Settings (Matching broken_call.py)
RISK_CONFIG = {
    "lots": 12,                      # Base number of lots to trade (single source for live + backtest)
    "x_factor": 0.5,                   # Multiplier for position sizing and risk parameters (1x = base, 2x = double, etc.)
    "max_loss": -5000.0,
    "max_profit": 50000.0,
    "profit_threshold": 3000.0,
    "min_profit_step": 2000.0,
    "daily_max_loss": -10000.0,
    "daily_max_profit": 35000.0,    # Daily profit > Rs.25K -> no more trades of that day
    "sl_cooldown_minutes": 45,      # Wait at least 45-60 min after a stop-loss before another entry
    "max_daily_trades": 4,
    "check_interval": 900.0,   # Check live P&L and threshold exits every 900 seconds; candle signals remain 15-minute.
    # Consecutive loss circuit breaker
    "max_consecutive_losses": 3,    # Stop if 3 consecutive stop-losses occur
    "consecutive_loss_cooldown_minutes": 60,  # Wait time after consecutive losses
    # Maximum position holding time (to prevent stuck positions)
    "max_position_hold_minutes": 120,  # Force square-off after 2 hours
    # Fixed monetary loss stop loss (broker-side STOPLOSS_LIMIT order placed at trade entry)
    # Trigger price = entry_price - (fixed_loss_amount / quantity), rounded up to a valid 0.05 tick.
    "enable_fixed_loss_sl": True,      # Broker-side fixed monetary loss SL
    "fixed_loss_amount": 10400.0,      # Broker-side fixed loss threshold per trade in Rs.
    # Exit-type specific cooldowns (in minutes)
    "exit_cooldown_minutes": {
        "EXIT_MAX_LOSS": 0,              # Stop loss - longer cooldown to avoid revenge trading
        "EXIT_TRAILING_PROFIT": 0,       # Profit trailed off - market reversing, wait for confirmation
        "EXIT_MAX_PROFIT": 0,            # Hit big profit - wait to see if trend continues
        "EXIT_EOD": 9999,                 # End of day - no re-entry
        "EXIT_DAILY_MAX_LOSS": 9999,      # Daily max loss - stop for the day
        "MANUAL_EXIT": 5,                 # Manual exit - short cooldown to check status
        "EXIT_EOD_SQUARE_OFF": 9999,      # EOD square off - no re-entry
    },
    # Profit exit at round hour cooldown (in minutes)
    # If a trade exits in profit at a round hour (e.g., 10:00, 11:00), wait this many minutes before next entry
    "profit_round_hour_cooldown_minutes": 60,
    # Order execution settings
    "enable_order_retry": True,        # Enable retry logic for rejected orders
    "order_retry_max_attempts": 3,     # Maximum retry attempts for rejected orders
    "order_retry_initial_delay": 180.0,  # Initial retry delay in seconds (3 minutes)
    "enable_order_polling": True,      # Enable order status polling
    "order_poll_interval": 15.0,       # Poll interval in seconds (15-20s)
    "order_poll_max_time": 120.0,      # Maximum polling time in seconds (2 minutes)
    "cancel_confirm_timeout": 30.0,    # Seconds to wait for the order book to confirm a cancellation
    "max_eod_close_attempts": 5,       # Automatic EOD close tries per trade before manual intervention
    "enable_manual_exit_price_fetch": True,  # Enable historical price fetch for manual exits
}

# Gap & Opening Rules Configuration
# Thresholds are stored as fractions (e.g. 0.003 = 0.30%)
GAP_CONFIG = {
    # |gap%| < flat_threshold  → treated as flat open (no gap)
    "flat_threshold":   0.0025,   # ±0.25%

    # |gap%| < small_threshold → SMALL gap
    "small_threshold":  0.0060,   # < 0.60%

    # |gap%| < medium_threshold → MEDIUM gap (0.30 – 0.60%)
    "medium_threshold": 0.0090,   # < 0.90%

    # |gap%| < large_threshold → LARGE gap (0.60 – 1.00%)
    "large_threshold":  0.0120,   # < 1.20%

    # |gap%| >= large_threshold → VERY_LARGE gap (> 1.00%)

    # Extra confirmation wait for LARGE gaps: additional seconds on top of the
    # standard confirmation_seconds, applied when price moves in the same
    # direction as the gap (no-chase rule).
    "large_gap_extra_wait_seconds": 300,   # additional 5 minutes

    # No-chase cutoff: once the clock is at/after this HH:MM, skip the extra
    # no-chase wait and confirm breakouts with the standard confirmation_seconds
    # only. Prevents a late program start from re-imposing the opening wait.
    "no_chase_cutoff_hhmm": "10:30",
}

# India VIX Configuration for Breakout Filter
VIX_CONFIG = {
    "exchange": "NSE",
    "token": "99926017",
    "symbol": "India VIX",
    "bearish_vix_threshold": 8.0,   # If instrument is negative (BEARISH breakout) and VIX > +8%, take no reverse trade
    "bullish_vix_threshold": -8.0,  # If instrument is positive (BULLISH breakout) and VIX <= -8%, take no reverse trade
    # Backtest-only VIX entry delay knobs (live no longer parks/delays entries)
    "vix_increase_min": 8,          # Backtest: min VIX increase for delay band
    "vix_decrease_max": -8,         # Backtest: max VIX decrease for delay band
    "vix_delay_minutes": 15,        # Backtest: initial delay duration in minutes
    "vix_max_stall_minutes": 30,    # Backtest: absolute max stall before forced decision
    "vix_candle_check_count": 3,    # Backtest: recent 15m candles checked at max stall
}
