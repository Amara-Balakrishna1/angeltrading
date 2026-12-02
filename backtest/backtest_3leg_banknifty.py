"""
Backtest Engine for 3-Leg Options Strategy with Dynamic Spread Adjustment & Hedging
- Entry: 9:30 AM | Exit: 3:10 PM
- Decision Modes:
    * AUTO: Decides CE or PE from the first 5-min candle (09:15-09:20) range -
      a break above its high -> CE, below its low -> PE. If the range stays
      unbroken, the check extends 15 minutes (through 09:45); still unbroken
      -> PE by default.
    * CE (Bullish): BUY ATM CE, SELL ATM+1000 CE, SELL ATM+2500 CE | Hedge: BUY ATM-1000 PE
    * PE (Bearish): BUY ATM PE, SELL ATM-1000 PE, SELL ATM-2500 PE | Hedge: BUY ATM+1000 CE
- Dynamic Spread Adjustment: If loss > 2000, move spread 2 closer by 500 points towards ATM
- Per-Leg Exit: Spread 1 stop-loss 7000, Spread 2 stop-loss 3000; exit that leg only.
  Stops are checked every 15 minutes including the 10:00-11:00 pause and book
  the exact observed P&L at the triggering mark (the limit is only the trigger).
- Hedge Stop-Loss: mirrors the live broker-side STOPLOSS_LIMIT order. The
  trigger price is set at hedge entry and checked on every 15-minute bar;
  the P&L is booked at the trigger price (~15000 loss) instead of the
  observed mark at the next 30-minute monitoring checkpoint.
- ATM Trailing Profit: only starts after BOTH short legs are stopped out.
  Once ATM P&L reaches 3000, lock a floor and trail it in 2000 increments;
  exit the ATM leg if P&L falls below the floor.
- Exit Condition: If spread 2 crosses or reaches spread 1, exit position
- Hedging: Buy the opposite hedge when Spread 1 (leg 1 short) is in profit by
  more than 5000 (scaled by x_factor), or at 11:00 if total strategy P&L is
  negative (2x multiplier)
- Main-Only P&L: For hours 12, 13, 14, calculate P&L for main 3 legs only if hedge was bought
- 30-minute P&L monitoring from 09:45 to 15:00, plus 15:10
- Strategy actions paused from 10:00 to 11:00 (11:00 checkpoint retained for
  hedging); per-leg risk stops remain active during the pause
- Option prices are theoretical Black-Scholes values derived from the spot series
  (no option OHLC is fetched from the API; only spot/instrument data is fetched)
- BANKNIFTY
"""

import sys
import io
import json
import math
import time
import csv
import argparse
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple
from collections import defaultdict

# Ensure UTF-8 output on Windows
if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE_PACKAGES = ROOT / ".venv" / "Lib" / "site-packages"
if VENV_SITE_PACKAGES.exists() and str(VENV_SITE_PACKAGES) not in sys.path:
    sys.path.insert(0, str(VENV_SITE_PACKAGES))

import requests
import pyotp
from SmartApi.smartConnect import SmartConnect
import config
from backtest.api_helper import RateLimitedSmartApi

# Import daybreakout's contract_finder for dynamic lot size fetching
from live.daybreakout.contract_finder import get_instrument_lot_size
from live.threelegs_banknifty.expiry_utils import select_monthly_expiry

# ============================================================
# CONFIGURATION
# ============================================================

INSTRUMENTS_CONFIG = {
    "BANKNIFTY": {
        "name": "BANKNIFTY",
        "display_name": "BANKNIFTY",
        "spot_symbol": "BANKNIFTY",
        "spot_token": "99926009",
        "spot_exchange": "NSE",
        "option_exchange": "NFO",
        "default_lot_size": 15,  # Fallback if dynamic fetch fails
        "strike_step": 500,      # ATM strike rounding step used by this backtest
        "spread_1": 1000,
        "spread_2": 2500,
        # Third (Spread 2) leg is disabled by default (2-leg mode). Pass
        # --enable-spread-2 to trade the full 3-leg setup.
        "enable_spread_2": False,
        "loss_threshold": 2000,  # Loss threshold to trigger spread adjustment
        "spread_adjustment": 500,  # Points to move spread 2 when threshold hit
        "stop_loss_threshold": 10000,  # Hard stop-loss - exit immediately if loss exceeds this
        "leg_1_stop_loss": 7000,  # Exit ALL legs if Spread 1 short loss exceeds this (matches live)
        "leg_2_stop_loss": 3000,  # Exit ALL legs if Spread 2 short loss exceeds this
        "hedge_stop_loss": 15000,  # Exit the hedge leg if its own loss exceeds this (matches live)
        "hedge_day_stop_loss": 0,  # Hard day-loss cap incl. hedge in hedge-only phase (0 = off; live config supplies it)
        "hedge_multiplier": 2,  # Hedge contract quantity multiplier (e.g., 2 = double lots)
        # ATM long leg trailing profit (same 3k / 2k logic as day-breakout).
        "atm_profit_threshold": 3000,  # Start trailing ATM profit at this P&L (matches live)
        "atm_profit_step": 2000,  # Lock in additional ATM profit in this step size (matches live)
        # Whole-basket trailing profit: protects open profit while the short
        # legs are still live (the ATM trail only arms after they stop out).
        "basket_profit_threshold": 5000,
        "basket_profit_step": 2000,
        # Live REENTRY_CONFIG: same-side re-entry on 15m day-extreme break
        # after a Spread-1 stop-loss or trailing-profit exit.
        "reentry_enabled": True,
        "reentry_max": 3,
        "reentry_latest_entry": "14:30",
    },
    # SN Combination instruments (used by backtest_3leg_sn.py). Weekly
    # nearest-expiry options, same 3-leg structure with smaller spreads.
    # Risk values mirror live/threelegs_sn/config.py + monitor.py exactly.
    "NIFTY": {
        "name": "NIFTY",
        "display_name": "NIFTY",
        "spot_symbol": "NIFTY",
        "spot_token": "99926000",
        "spot_exchange": "NSE",
        "option_exchange": "NFO",
        "default_lot_size": 65,
        "strike_step": 50,
        "spread_1": 400,
        "spread_2": 700,
        "enable_spread_2": False,
        "loss_threshold": 2500,  # Spread-2 adjustment trigger (live inst_config)
        "spread_adjustment": 100,
        "hard_stop_loss": 5000,  # Live RISK_CONFIG stop_loss_threshold magnitude
        "stop_loss_threshold": 2000,  # Live inst_config value (unused by monitor)
        "leg_1_stop_loss": 7000,
        "leg_2_stop_loss": 3000,
        "hedge_stop_loss": 5000,
        "hedge_multiplier": 2,
        "hedge_profit_trigger": 2000,  # Live RISK_CONFIG hedge_profit_trigger
        "atm_profit_threshold": 3500,
        "atm_profit_step": 2000,
        "basket_profit_threshold": 5000,
        "basket_profit_step": 2000,
        # Live SN monitor: opposite-side reversal on day-low break.
        "reversal_enabled": True,
        "max_reversals": 1,
        "reversal_require_day_low_break": True,
        "reversal_loss_threshold": -3000,  # Live RISK_CONFIG loss_threshold
        # Live SN pause window is 10:00-10:45 (no 11:00 checkpoint).
        "monitoring_pause_windows": [("10:00", "10:45")],
        # Live SN main passes effective lots (base lots x x_factor), same
        # as BANKNIFTY live.
        "scale_lots_by_x_factor": True,
        "reentry_enabled": True,
        "reentry_max": 3,
        "reentry_latest_entry": "14:30",
    },
    "SENSEX": {
        "name": "SENSEX",
        "display_name": "SENSEX",
        "spot_symbol": "SENSEX",
        "spot_token": "99919000",
        "spot_exchange": "BSE",
        "option_exchange": "BFO",
        "default_lot_size": 20,
        "strike_step": 100,
        "spread_1": 1000,
        "spread_2": 1500,
        "enable_spread_2": False,
        "loss_threshold": 3000,
        "spread_adjustment": 200,
        "hard_stop_loss": 5000,
        "stop_loss_threshold": 2000,
        "leg_1_stop_loss": 7000,
        "leg_2_stop_loss": 3000,
        "hedge_stop_loss": 5000,
        "hedge_multiplier": 2,
        "hedge_profit_trigger": 2000,
        "atm_profit_threshold": 3000,
        "atm_profit_step": 2000,
        "basket_profit_threshold": 5000,
        "basket_profit_step": 2000,
        "reversal_enabled": True,
        "max_reversals": 1,
        "reversal_require_day_low_break": True,
        "reversal_loss_threshold": -3000,
        "monitoring_pause_windows": [("10:00", "10:45")],
        "scale_lots_by_x_factor": True,
        "reentry_enabled": True,
        "reentry_max": 3,
        "reentry_latest_entry": "14:30",
    },
}

# Risk Management Configuration (x-factor scaling)
RISK_CONFIG = {
    "lots": 5,  # Base number of lots (will be scaled by x_factor)
    "x_factor": 1.0,  # Position and risk sizing multiplier (matches live default)
    # Buy the hedge when Spread 1 (leg 1 short) is in profit by more than
    # this. This protects the spread's gains against a reversal. Scaled by
    # x_factor like the other profit thresholds.
    "hedge_profit_trigger": 5000.0,
}

# Black-Scholes option-pricing assumptions (used to synthesize option prices)
BLACK_SCHOLES_CONFIG = {
    "risk_free_rate": 0.065,       # 6.5% annual risk-free rate
    "dividend_yield": 0.0,         # Index dividend yield
    "implied_volatility": 0.15,    # 15% annualized implied volatility
    # Trading-time convention: ~6.25h sessions, 252 trading days/year.
    # Calendar-time T massively underprices expiry-day and weekly options.
    "trading_days_per_year": 252.0,
    "trading_minutes_per_day": 375.0,  # 09:15 - 15:30 IST
    "expiry_hour": 15,             # NSE options expire at 15:30 IST
    "expiry_minute": 30,
}

MONITORING_INTERVAL_MINUTES = 30
MONITORING_START_TIME = "09:45"

# Monitoring is paused inside these [start, end) windows (matches live).
MONITORING_PAUSE_WINDOWS = [("10:00", "11:00")]


def _is_monitoring_paused(time_str: str, windows=None) -> bool:
    """True when time_str falls inside a configured pause window."""
    windows = MONITORING_PAUSE_WINDOWS if windows is None else windows
    return any(start <= time_str < end for start, end in windows)


def _build_monitoring_times(
    start: str = MONITORING_START_TIME,
    end: str = "15:00",
    step_minutes: int = MONITORING_INTERVAL_MINUTES,
    exit_time: str = "15:10",
    pause_windows=None,
) -> list:
    """Builds checkpoints every `step_minutes`, excluding pause windows."""
    pause_windows = MONITORING_PAUSE_WINDOWS if pause_windows is None else pause_windows
    current = datetime.strptime(start, "%H:%M")
    end_dt = datetime.strptime(end, "%H:%M")
    times = []
    while current <= end_dt:
        check_time = current.strftime("%H:%M")
        if not _is_monitoring_paused(check_time, pause_windows):
            times.append(check_time)
        current += timedelta(minutes=step_minutes)

    # Keep the end boundary (15:00) even if the step does not land on it.
    if end not in times and not _is_monitoring_paused(end, pause_windows):
        times.append(end)

    # Re-add pause-window boundaries (e.g. 11:00 for the hedge rule).
    for _, pause_end in pause_windows:
        if start <= pause_end <= end and pause_end not in times:
            times.append(pause_end)

    times.sort()
    if exit_time not in times:
        times.append(exit_time)
    return times


def _round_price_up_to_tick(price: float, tick_size: float = 0.05) -> float:
    """Rounds a protective sell trigger upward to a valid exchange tick."""
    tick = Decimal(str(tick_size))
    value = Decimal(str(price))
    if tick <= 0:
        raise ValueError("tick_size must be positive")
    ticks = (value / tick).quantize(Decimal("1"), rounding=ROUND_CEILING)
    return float(ticks * tick)


# Matches the live monitor: 30-minute checkpoints, with 10:00-11:00 paused.
MONITORING_TIMES = _build_monitoring_times()
ENTRY_TIME = "09:30"
EXIT_TIME = "15:10"


def apply_live_config(live_module_name: str) -> None:
    """
    Overrides this module's INSTRUMENTS_CONFIG / RISK_CONFIG / timing globals
    with the values from a live strategy config module, so backtests mirror
    the live risk settings. Call once at driver startup.

    Per-instrument keys are copied only for instruments present in the live
    config (e.g. SN live has NIFTY+SENSEX, BANKNIFTY live has BANKNIFTY).
    """
    global MONITORING_PAUSE_WINDOWS, MONITORING_TIMES
    global ENTRY_TIME, EXIT_TIME, MONITORING_START_TIME, MONITORING_INTERVAL_MINUTES

    import importlib
    live = importlib.import_module(live_module_name)
    live_risk = getattr(live, "RISK_CONFIG", {}) or {}
    live_rev = getattr(live, "REVERSAL_CONFIG", {}) or {}
    live_re = getattr(live, "REENTRY_CONFIG", {}) or {}
    live_inst = getattr(live, "INSTRUMENT_CONFIG", {}) or {}

    # Keys with identical names in live INSTRUMENT_CONFIG and backtest
    # INSTRUMENTS_CONFIG.
    shared_keys = (
        "spread_1", "spread_2", "enable_spread_2", "loss_threshold",
        "spread_adjustment", "leg_1_stop_loss", "leg_2_stop_loss",
        "hedge_stop_loss", "hedge_day_stop_loss", "hedge_multiplier", "hedge_profit_trigger",
        "atm_profit_threshold", "atm_profit_step",
        "basket_profit_threshold", "basket_profit_step",
        "spot_symbol", "spot_token", "spot_exchange", "option_exchange",
    )

    for inst_name, inst_cfg in INSTRUMENTS_CONFIG.items():
        src = live_inst.get(inst_name)
        if not src:
            continue
        for key in shared_keys:
            if key in src:
                inst_cfg[key] = src[key]

        # Day hard stop comes from live RISK_CONFIG stop_loss_threshold
        # (magnitude). The live per-instrument stop_loss_threshold is unused
        # by the monitor, so hard_stop_loss takes precedence in the engine.
        sl = live_risk.get("stop_loss_threshold")
        if sl is not None:
            hard = abs(float(sl))
            inst_cfg["hard_stop_loss"] = hard
            inst_cfg["stop_loss_threshold"] = hard

        # Reversal settings from live REVERSAL_CONFIG / RISK_CONFIG.
        inst_cfg["reversal_enabled"] = bool(
            live_rev.get("enabled", inst_cfg.get("reversal_enabled", False))
        )
        if "max_reversals" in live_rev:
            inst_cfg["max_reversals"] = live_rev["max_reversals"]
        inst_cfg["reversal_require_day_low_break"] = bool(
            live_rev.get(
                "require_day_low_break",
                inst_cfg.get("reversal_require_day_low_break", True),
            )
        )
        if "loss_threshold" in live_risk:
            inst_cfg["reversal_loss_threshold"] = live_risk["loss_threshold"]

        # Same-side re-entry watch settings from live REENTRY_CONFIG.
        inst_cfg["reentry_enabled"] = bool(
            live_re.get("enabled", inst_cfg.get("reentry_enabled", False))
        )
        if "max_reentries" in live_re:
            inst_cfg["reentry_max"] = live_re["max_reentries"]
        if "latest_entry_time" in live_re:
            inst_cfg["reentry_latest_entry"] = live_re["latest_entry_time"]

        # Hedge extreme-break gate from live RISK_CONFIG.
        if "hedge_require_extreme_break" in live_risk:
            inst_cfg["hedge_require_extreme_break"] = live_risk[
                "hedge_require_extreme_break"
            ]

        if getattr(live, "MONITORING_PAUSE_WINDOWS", None):
            inst_cfg["monitoring_pause_windows"] = [
                tuple(w) for w in live.MONITORING_PAUSE_WINDOWS
            ]

    # Global risk config. broker_sl_multiplier defaults to 0.0 (disabled)
    # when the live config does not define it, so the broker-SL simulation
    # only runs for strategies whose live monitor actually places those
    # orders.
    for key in (
        "x_factor", "hedge_profit_trigger", "hedge_trigger_loss",
        "max_profit", "daily_max_profit",
    ):
        if key in live_risk:
            RISK_CONFIG[key] = live_risk[key]
    RISK_CONFIG["broker_sl_multiplier"] = float(
        live_risk.get("broker_sl_multiplier", 0.0)
    )

    # Timing globals (used by the summary prints / hourly stats).
    if getattr(live, "MONITORING_PAUSE_WINDOWS", None):
        MONITORING_PAUSE_WINDOWS = [tuple(w) for w in live.MONITORING_PAUSE_WINDOWS]
    for name in (
        "ENTRY_TIME", "EXIT_TIME", "MONITORING_START_TIME",
        "MONITORING_INTERVAL_MINUTES",
    ):
        if hasattr(live, name):
            globals()[name] = getattr(live, name)
    live_times = getattr(live, "MONITORING_TIMES", None)
    MONITORING_TIMES = list(live_times) if live_times else _build_monitoring_times()

DATA_ROOT = ROOT / "data"
DATA_ROOT.mkdir(parents=True, exist_ok=True)

# ============================================================
# API HELPERS
# ============================================================

def get_lot_size_from_angel_api(symbol_name, month_year):
    """
    Fetch lot size from Angel One API using symbol name and expiry month.
    Updated to use daybreakout's contract_finder method which reads from refreshed JSON.
    """
    try:
        # Use daybreakout's contract_finder which reads from local cached JSON
        # This matches the daybreakout strategy's lot size fetching method
        instrument_name = symbol_name.upper()
        exchange = "NFO"  # BANKNIFTY options are on NFO
        
        lot_size = get_instrument_lot_size(instrument_name, exchange)
        
        if lot_size:
            return {
                "symbol": symbol_name,
                "expiry": month_year,
                "lot_size": lot_size
            }
        else:
            print(f"    ⚠️ Could not find lot size for {symbol_name} using contract_finder")
            return None
    except Exception as e:
        print(f"    ⚠️ Error fetching lot size from contract_finder: {e}")
        return None


def get_smartapi_session():
    """Initializes and authenticates SmartConnect session."""
    api_key = config.api_key.strip()
    smart_api = SmartConnect(api_key, disable_ssl=True)
    smart_api = RateLimitedSmartApi(smart_api_instance=smart_api, max_requests_per_sec=0.5)
    totp = pyotp.TOTP(config.token).now()
    session = smart_api.generateSession(config.username, config.pwd, totp)
    if not session.get("status"):
        raise RuntimeError(f"SmartAPI login failed: {session}")
    return smart_api


def get_trading_days(smart_api, custom_date: Optional[datetime] = None, days_back: int = 30):
    """Fetches trading days for the specified period."""
    if custom_date:
        end_date = custom_date
    else:
        end_date = datetime.now()
    
    start_date = end_date - timedelta(days=days_back + 10)
    
    res = smart_api.getCandleData({
        "exchange": "NSE",  # Use NSE for trading calendar
        "symboltoken": "99926000",  # NIFTY token for calendar
        "interval": "ONE_DAY",
        "fromdate": start_date.strftime("%Y-%m-%d 09:15"),
        "todate": end_date.strftime("%Y-%m-%d 15:30"),
    })
    
    if not res.get("status") or not res.get("data"):
        raise RuntimeError(f"Failed to fetch trading days: {res}")
    
    trading_dates = [c[0][:10] for c in res["data"]]
    
    # Filter to get completed trading days before custom_date
    if custom_date:
        trading_dates = [d for d in trading_dates if d < custom_date.strftime("%Y-%m-%d")]
    
    return trading_dates[-days_back:] if len(trading_dates) >= days_back else trading_dates


def _parse_master_expiry(item) -> Optional[Any]:
    """Parses an OpenAPIScripMaster expiry string (''d%b%Y'') to a date."""
    try:
        return datetime.strptime(item["expiry"], "%d%b%Y").date()
    except (ValueError, TypeError, KeyError):
        return None


def nearest_weekly_expiry_date(
    instrument_name: str,
    instruments: list,
    for_date_str: str,
):
    """
    Nearest weekly expiry on/after ``for_date_str``.

    Uses expiries listed in the scrip master when present. For historical
    dates whose contracts have already expired (and are absent from the
    master) the instrument's weekly-expiry weekday is inferred from the
    listed expiries and that weekday's dates are generated, so the backtest
    trades the expiry that was actually nearest on that day.
    """
    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    target = datetime.strptime(for_date_str, "%Y-%m-%d").date()

    listed = []
    weekday_counts: Dict[int, int] = {}
    for item in instruments:
        if not (
            item.get("name") == instrument_name
            and item.get("exch_seg") == inst_config["option_exchange"]
            and item.get("instrumenttype") == "OPTIDX"
            and item.get("expiry")
        ):
            continue
        d = _parse_master_expiry(item)
        if d is None:
            continue
        listed.append(d)
        weekday_counts[d.weekday()] = weekday_counts.get(d.weekday(), 0) + 1

    candidates = {d for d in listed if d >= target}

    # Infer the weekly expiry weekday (mode across listed expiries — monthly
    # and holiday-shifted dates are the minority) and generate that weekday
    # around the target. This recovers the true nearest weekly expiry for
    # historical dates whose contracts are no longer listed.
    if weekday_counts:
        weekly_weekday = max(weekday_counts, key=weekday_counts.get)
        d = target + timedelta(days=(weekly_weekday - target.weekday()) % 7)
        horizon = target + timedelta(days=21)
        while d <= horizon:
            candidates.add(d)
            d += timedelta(days=7)

    return min(candidates) if candidates else None


def load_instrument_map(instrument_name: str, instruments=None, for_date_str=None, cache_dir=None, verbose=True, expiry_mode: str = "monthly"):
    """Loads OpenAPIScripMaster and selects the expiry for the date.

    expiry_mode="monthly" (default): the monthly contract is the last listed
    expiry in its calendar month (holiday-adjusted). If the date's month is
    not in the master (historical backtest), the last Tuesday of that month
    is calculated instead.

    expiry_mode="weekly": the nearest listed expiry on/after the date
    (used by the SN combination backtest). For historical dates this picks
    the earliest currently-listed expiry, which approximates the weekly
    that was nearest at the time.
    """
    # Cache the instrument master file to avoid repeated downloads
    if cache_dir is None:
        cache_dir = ROOT / "backtest" / "cache_3leg"
    
    cache_dir.mkdir(parents=True, exist_ok=True)
    instrument_cache_file = cache_dir / "instrument_master.json"
    
    if instruments is None:
        if instrument_cache_file.exists():
            if verbose:
                print(f"    📂 Loading instrument master from cache...")
            with open(instrument_cache_file, "r", encoding="utf-8") as f:
                instruments = json.load(f)
        else:
            if verbose:
                print(f"    📡 Downloading instrument master (this may take a moment)...")
            url = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
            resp = requests.get(url, timeout=30, verify=False)
            instruments = resp.json()
            
            # Cache the downloaded file
            with open(instrument_cache_file, "w", encoding="utf-8") as f:
                json.dump(instruments, f)
            if verbose:
                print(f"    ✅ Instrument master cached ({len(instruments):,} records)")
    
    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    target_date = datetime.strptime(for_date_str, "%Y-%m-%d").date() if for_date_str else datetime.now().date()
    
    # Pre-filter to only relevant instruments to speed up processing
    matching = [
        item for item in instruments
        if item.get("name") == instrument_name
        and item.get("exch_seg") == inst_config["option_exchange"]
        and item.get("instrumenttype") == "OPTIDX"
        and item.get("expiry")
    ]
    
    if verbose:
        print(f"    🔍 Filtering for {instrument_name} {inst_config['option_exchange']} options...")
        print(f"    ✅ Found {len(matching)} {instrument_name} option contracts")
    
    # Collect every listed expiry. The monthly contract is the last expiry
    # within each calendar month; select_monthly_expiry prefers that listed
    # (holiday-adjusted) date and otherwise calculates the last Tuesday of
    # the reference month (needed for historical dates absent from the master).
    all_expiries = []
    for item in matching:
        try:
            expiry_str = item.get("expiry")
            if expiry_str:
                all_expiries.append(datetime.strptime(expiry_str, "%d%b%Y").date())
        except (ValueError, TypeError):
            pass

    if expiry_mode == "weekly":
        # Nearest expiry on/after the date. Historical dates have no listed
        # contracts, so the instrument's weekly-expiry weekday is generated
        # as a fallback — recovering the expiry actually nearest that day.
        selected_expiry_date = nearest_weekly_expiry_date(
            instrument_name,
            instruments,
            for_date_str or datetime.now().strftime("%Y-%m-%d"),
        ) or target_date
        selected_expiry_str = selected_expiry_date.strftime("%d%b%Y").upper()
        if verbose:
            print(f"    🗓️  Weekly expiry: {selected_expiry_str}")
    else:
        selected_expiry_date, expiry_is_listed = select_monthly_expiry(all_expiries, target_date)
        selected_expiry_str = selected_expiry_date.strftime("%d%b%Y").upper()

        if verbose:
            source = "listed" if expiry_is_listed else "calculated"
            print(f"    🗓️  Monthly expiry ({source}): {selected_expiry_str}")
    
    option_map = {}
    lot_size = inst_config["default_lot_size"]  # Default fallback
    lot_size_found = False

    for item in matching:
        if item.get("expiry") == selected_expiry_str:
            strike = float(item["strike"]) / 100.0
            opt_type = item["symbol"][-2:]
            item_lot_size = item.get("lotsize")
            option_map[(strike, opt_type)] = {
                "token": str(item["token"]),
                "symbol": item["symbol"],
                "strike": strike,
                "option_type": opt_type,
                "expiry": selected_expiry_str,
                "lot_size": item_lot_size if item_lot_size else inst_config["default_lot_size"]
            }
            # Update lot size from actual instrument data
            if item_lot_size and isinstance(item_lot_size, (int, float)):
                lot_size = int(item_lot_size)  # Convert to int
                lot_size_found = True

    # A calculated/purged historical expiry has no contracts in a current
    # scrip master. In that case derive the lot size from any listed
    # option of the same instrument so position sizing stays correct.
    if not lot_size_found and matching:
        lot_counts = defaultdict(int)
        for item in matching:
            try:
                listed_lot = int(item.get("lotsize"))
            except (TypeError, ValueError):
                continue
            if listed_lot > 0:
                lot_counts[listed_lot] += 1
        if lot_counts:
            lot_size = max(lot_counts, key=lot_counts.get)
            lot_size_found = True

    # Last resort: try the Angel One lot-size lookup (BANKNIFTY path).
    if not lot_size_found:
        month_year = selected_expiry_date.strftime("%b%Y").upper()
        api_result = get_lot_size_from_angel_api(instrument_name, month_year)
        if api_result and api_result.get("lot_size"):
            lot_size = int(api_result["lot_size"])
            if verbose:
                print(f"    📊 Lot size fetched from Angel API for {month_year}: {lot_size}")
    
    if verbose:
        print(f"    📊 Lot size for {selected_expiry_str}: {lot_size}")
    
    return option_map, selected_expiry_str, lot_size


# ============================================================
# BLACK-SCHOLES OPTION PRICING
# ============================================================

def _norm_cdf(x: float) -> float:
    """Standard normal cumulative distribution function."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _time_to_expiry_years(
    timestamp: str,
    expiry_dt: datetime,
    trading_days_per_year: float = 252.0,
    trading_minutes_per_day: float = 375.0,
) -> float:
    """
    Trading-time remaining until expiry, in years.

    Counts fractions of the 375-minute session (09:15-15:30) over 252
    trading days. On the expiry date itself only the session remainder
    counts; earlier dates add whole sessions plus today's remainder.
    """
    try:
        ts = datetime.fromisoformat(timestamp)
    except (ValueError, TypeError):
        return 0.0
    if ts >= expiry_dt:
        return 0.0

    if ts.date() == expiry_dt.date():
        minutes_left = (expiry_dt - ts).total_seconds() / 60.0
    else:
        today_close = ts.replace(hour=15, minute=30, second=0, microsecond=0)
        minutes_left = max((today_close - ts).total_seconds() / 60.0, 0.0)
        days_between = (expiry_dt.date() - ts.date()).days - 1
        # Full intervening sessions + the expiry day's full session
        # (options trade until 15:30 on expiry day).
        minutes_left += max(days_between, 0) * trading_minutes_per_day
        minutes_left += trading_minutes_per_day

    trading_days_left = (minutes_left / trading_minutes_per_day)
    return max(trading_days_left, 0.0) / trading_days_per_year


def black_scholes_price(
    spot: float,
    strike: float,
    t_years: float,
    rate: float,
    volatility: float,
    option_type: str,
    dividend_yield: float = 0.0,
) -> float:
    """
    European Black-Scholes price for an index option with a continuous
    dividend yield. Returns intrinsic value at/after expiry.
    """
    option_type = option_type.upper()
    if spot <= 0 or strike <= 0:
        return 0.0

    if t_years <= 0:
        if option_type == "CE":
            return max(spot - strike, 0.0)
        return max(strike - spot, 0.0)

    discount_r = math.exp(-rate * t_years)
    discount_q = math.exp(-dividend_yield * t_years)

    if volatility <= 0:
        if option_type == "CE":
            return max(spot * discount_q - strike * discount_r, 0.0)
        return max(strike * discount_r - spot * discount_q, 0.0)

    sqrt_t = math.sqrt(t_years)
    d1 = (
        math.log(spot / strike)
        + (rate - dividend_yield + 0.5 * volatility * volatility) * t_years
    ) / (volatility * sqrt_t)
    d2 = d1 - volatility * sqrt_t

    if option_type == "CE":
        return (
            spot * discount_q * _norm_cdf(d1)
            - strike * discount_r * _norm_cdf(d2)
        )
    return (
        strike * discount_r * _norm_cdf(-d2)
        - spot * discount_q * _norm_cdf(-d1)
    )


def build_bs_option_series(
    spot_data: Dict[str, Dict[str, float]],
    strikes: List[Tuple[float, str]],
    expiry_str: str,
    bs_config: Optional[Dict[str, float]] = None,
) -> Dict[str, Dict[str, Dict[str, float]]]:
    """
    Builds synthetic 15-minute option OHLC series from the spot series using
    Black-Scholes. Only the close is used by the strategy, so open/high/low
    are set to the same theoretical price.
    """
    cfg = bs_config or BLACK_SCHOLES_CONFIG
    expiry_dt = datetime.strptime(expiry_str, "%d%b%Y").replace(
        hour=int(cfg["expiry_hour"]),
        minute=int(cfg["expiry_minute"]),
        second=0,
        microsecond=0,
    )

    rate = float(cfg["risk_free_rate"])
    dividend_yield = float(cfg["dividend_yield"])
    volatility = float(cfg["implied_volatility"])
    trading_days_per_year = float(cfg.get("trading_days_per_year", 252.0))
    trading_minutes_per_day = float(cfg.get("trading_minutes_per_day", 375.0))

    option_data: Dict[str, Dict[str, Dict[str, float]]] = {}
    for strike, opt_type in strikes:
        series: Dict[str, Dict[str, float]] = {}
        for timestamp, spot_bar in spot_data.items():
            t_years = _time_to_expiry_years(
                timestamp, expiry_dt, trading_days_per_year, trading_minutes_per_day
            )
            price = black_scholes_price(
                spot=spot_bar["close"],
                strike=float(strike),
                t_years=t_years,
                rate=rate,
                volatility=volatility,
                option_type=opt_type,
                dividend_yield=dividend_yield,
            )
            series[timestamp] = {
                "open": price,
                "high": price,
                "low": price,
                "close": price,
            }
        option_data[f"{strike}_{opt_type}"] = series

    return option_data


def _decide_side_from_5m_candles(candles, deadline: str = "09:30"):
    """
    AUTO side selection from the day's first 5-minute candle (09:15-09:20).

    Mirrors the live strategies: the first candle defines a range
    [low, high]; each later 5m candle before ``deadline`` is checked in
    order - a break above the range high selects CE, a break below the
    range low selects PE. deadline="09:30" is the normal entry window;
    "09:45" is the 15-minute extension for inside-range days. Returns
    (side, reason); side is None when no break occurred before deadline.
    """
    first = None
    candidates = []
    for c in candles or []:
        hhmm = str(c[0])[11:16]
        if hhmm == "09:15":
            first = c
        elif "09:20" <= hhmm < deadline:
            candidates.append(c)
    if first is None:
        return None, "first 5m candle (09:15-09:20) not found in data"

    range_high = float(first[2])
    range_low = float(first[3])
    candidates.sort(key=lambda c: str(c[0]))
    for c in candidates:
        hhmm = str(c[0])[11:16]
        c_open, c_high, c_low, c_close = float(c[1]), float(c[2]), float(c[3]), float(c[4])
        broke_high = c_high > range_high
        broke_low = c_low < range_low
        if broke_high and broke_low:
            side = "CE" if c_close > c_open else "PE"
            reason = (
                f"5m candle {hhmm} broke both bounds [{range_low:.2f}, {range_high:.2f}]; "
                f"close {c_close:.2f} vs open {c_open:.2f}"
            )
            return side, reason
        if broke_high:
            return "CE", f"5m candle {hhmm} high {c_high:.2f} > first-5m high {range_high:.2f}"
        if broke_low:
            return "PE", f"5m candle {hhmm} low {c_low:.2f} < first-5m low {range_low:.2f}"
    return None, (
        f"no break of first-5m range [{range_low:.2f}, {range_high:.2f}] before {deadline}"
    )


def fetch_option_data(
    smart_api,
    date_str: str,
    option_map: Dict,
    instrument_name: str,
    cache_dir: Path,
    lot_size: int,
    side: str = "AUTO",
    expiry_str: Optional[str] = None,
    bs_config: Optional[Dict[str, float]] = None,
):
    """
    Provides 15-minute spot data (cached or fetched) and synthesizes option
    price series with Black-Scholes for the chosen side. Option candles are
    never fetched from the API.
    """
    cache_file = cache_dir / f"options_{instrument_name}_{date_str}.json"
    cached_data = None
    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached_data = json.load(f)
        except Exception:
            cached_data = None

    inst_config = INSTRUMENTS_CONFIG[instrument_name]

    # Spot data: load from cache if available, else fetch from API
    if cached_data and "spot" in cached_data and cached_data["spot"]:
        spot_data = cached_data["spot"]
    else:
        print(f"    📡 Fetching spot data from API...")
        spot_res = smart_api.getCandleData({
            "exchange": inst_config["spot_exchange"],
            "symboltoken": inst_config["spot_token"],
            "interval": "FIFTEEN_MINUTE",
            "fromdate": f"{date_str} 09:15",
            "todate": f"{date_str} 15:30",
        })
        if not spot_res.get("status") or not spot_res.get("data"):
            print(f"[!] No spot data for {date_str}, skipping.")
            return None

        spot_data = {}
        for candle in spot_res["data"]:
            timestamp = candle[0][:16]
            spot_data[timestamp] = {
                "open": float(candle[1]),
                "high": float(candle[2]),
                "low": float(candle[3]),
                "close": float(candle[4])
            }

    # First-5m candles for AUTO side selection (cached with the day data).
    # Cached copies must cover through 09:40 so the 15-min inside-range
    # extension can be evaluated; older caches stop at 09:30 and are refetched.
    first5m = (cached_data or {}).get("first5m")
    stale_5m = first5m is not None and not any(
        str(c[0])[11:16] >= "09:40" for c in first5m
    )
    if (first5m is None or stale_5m) and side.upper() == "AUTO":
        try:
            res5m = smart_api.getCandleData({
                "exchange": inst_config["spot_exchange"],
                "symboltoken": str(inst_config["spot_token"]),
                "interval": "FIVE_MINUTE",
                "fromdate": f"{date_str} 09:15",
                "todate": f"{date_str} 09:45",
            })
            first5m = (res5m or {}).get("data") or []
        except Exception as e:
            print(f"    ⚠️ 5m candle fetch failed for {date_str}: {e}")
            first5m = []

    # Extract 9:15 Open and 9:30 Close
    spot_915_open = None
    spot_930 = None
    for timestamp, data in spot_data.items():
        if "09:15" in timestamp and spot_915_open is None:
            spot_915_open = data["open"]
        if "09:30" in timestamp:
            spot_930 = data["close"]

    if spot_930 is None:
        print(f"[!] No 9:30 data for {date_str}, skipping.")
        return None
    if spot_915_open is None:
        spot_915_open = spot_930

    # Determine strategy side: CE or PE
    if side.upper() == "AUTO":
        chosen_side, decision_reason = _decide_side_from_5m_candles(first5m, deadline="09:30")
        if chosen_side is None and first5m:
            # Inside-range day: wait 15 minutes (through the 09:40 candle);
            # a break in that window still picks the side, otherwise PE.
            chosen_side, decision_reason = _decide_side_from_5m_candles(first5m, deadline="09:45")
            if chosen_side is None and decision_reason.startswith("no break"):
                chosen_side = "PE"
                decision_reason = f"{decision_reason}; default PE after 15-min wait"
        if chosen_side is None:
            if first5m:
                print(f"    ⏭️ AUTO: {decision_reason}; skipping {date_str}")
                return {"_no_trade": True, "reason": decision_reason, "date": date_str}
            # No 5m data at all: fall back to the legacy open-vs-9:30 rule
            chosen_side = "CE" if spot_930 >= spot_915_open else "PE"
            decision_reason = (
                f"Spot 9:30 ({spot_930:.2f}) vs Open 9:15 ({spot_915_open:.2f}) "
                "(fallback: first-5m data unavailable)"
            )
    elif side.upper() == "PE":
        chosen_side = "PE"
        decision_reason = "Manual PE mode"
    else:
        chosen_side = "CE"
        decision_reason = "Manual CE mode"

    # Base ATM strike (nearest strike_step-divisible; 500 for BANKNIFTY,
    # 50 for NIFTY, 100 for SENSEX)
    strike_step = inst_config.get("strike_step", 500)
    atm_strike = int(round(spot_930 / strike_step) * strike_step)

    spread_1 = inst_config["spread_1"]
    spread_2 = inst_config["spread_2"]
    spread_adjustment = inst_config.get("spread_adjustment", spread_2 - spread_1)

    # Determine required strikes and option types based on chosen_side
    if chosen_side == "CE":
        main_opt_type = "CE"
        strike_1 = atm_strike + spread_1
        strike_2 = atm_strike + spread_2
        hedge_opt_type = "PE"
        hedge_strike = int(round((atm_strike - spread_1) / strike_step) * strike_step)
    else:
        main_opt_type = "PE"
        strike_1 = atm_strike - spread_1
        strike_2 = atm_strike - spread_2
        hedge_opt_type = "CE"
        hedge_strike = int(round((atm_strike + spread_1) / strike_step) * strike_step)

    # All option legs priced by the model. When the live strategy supports
    # opposite-side reversal or same-side re-entry, price BOTH sides over a
    # strike grid covering the day's full spot range so the new position can
    # be entered at any checkpoint (live resolves strikes from spot then).
    if inst_config.get("reversal_enabled") or inst_config.get("reentry_enabled"):
        spot_lows = [d["low"] for d in spot_data.values()]
        spot_highs = [d["high"] for d in spot_data.values()]
        pad = max(spread_1, spread_2) + strike_step
        grid_first = int(math.floor((min(spot_lows) - pad) / strike_step)) * strike_step
        grid_last = int(math.ceil((max(spot_highs) + pad) / strike_step)) * strike_step
        grid_strikes = list(range(grid_first, grid_last + 1, strike_step))
        needed_contracts = [(s, t) for s in grid_strikes for t in ("CE", "PE")]
    else:
        # Full ladder of Spread-2 candidate strikes between spread_1 and
        # spread_2 in spread_adjustment steps. The strategy may roll Spread 2
        # toward Spread 1 on losses, so every intermediate strike needs a
        # synthetic price series.
        ladder_offsets = {spread_1, spread_2}
        v = spread_2
        while spread_adjustment > 0 and v - spread_adjustment > 0:
            v -= spread_adjustment
            ladder_offsets.add(v)

        if chosen_side == "CE":
            main_strikes = [atm_strike] + [atm_strike + off for off in sorted(ladder_offsets)]
        else:
            main_strikes = [atm_strike] + [atm_strike - off for off in sorted(ladder_offsets)]

        needed_contracts = [(s, main_opt_type) for s in main_strikes] + [(hedge_strike, hedge_opt_type)]

    if not expiry_str:
        print(f"[!] Missing expiry for {date_str}; cannot run Black-Scholes pricing.")
        return None

    print(f"    🧮 Pricing {chosen_side} legs with Black-Scholes ({decision_reason})...")
    print(f"       Strikes: ATM={atm_strike} {main_opt_type}, S1={strike_1}, S2={strike_2}, Hedge={hedge_strike} {hedge_opt_type}")

    option_data = build_bs_option_series(
        spot_data=spot_data,
        strikes=needed_contracts,
        expiry_str=expiry_str,
        bs_config=bs_config,
    )

    day_data = {
        "spot": spot_data,
        "spot_915_open": spot_915_open,
        "spot_930": spot_930,
        "first5m": first5m,
        "chosen_side": chosen_side,
        "decision_reason": decision_reason,
        "atm_strike": atm_strike,
        "strike_1": strike_1,
        "strike_2": strike_2,
        "hedge_strike": hedge_strike,
        "lot_size": int(lot_size) if isinstance(lot_size, (int, float)) else inst_config["default_lot_size"],
        "options": option_data,
        "expiry": expiry_str,
        "pricing_model": "BLACK_SCHOLES",
    }

    # Cache spot + generated prices for inspection; spot is reused on next run
    cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump(day_data, f)
    except Exception as e:
        print(f"    ⚠️ Could not write cache: {e}")

    cfg = bs_config or BLACK_SCHOLES_CONFIG
    print(
        f"    ✅ Black-Scholes prices generated for {len(needed_contracts)} strikes "
        f"(IV={cfg['implied_volatility']:.1%}, r={cfg['risk_free_rate']:.2%}, "
        f"q={cfg['dividend_yield']:.2%}, expiry={expiry_str})"
    )
    return day_data


def _find_closest_option_timestamp(option_timestamps, target_ts: str) -> str:
    """Find the closest available option timestamp to the target.
    Option data may have 15-min candles while spot data has 1-min candles.
    Returns the exact match if available, otherwise the closest timestamp.
    """
    if target_ts in option_timestamps:
        return target_ts
    
    # Sort available timestamps and find closest
    sorted_ts = sorted(option_timestamps)
    if not sorted_ts:
        return None
    
    # Find closest by string comparison (ISO format sorts correctly)
    best = None
    best_diff = float('inf')
    for ts in sorted_ts:
        # Compare just the time portion for proximity
        try:
            target_minutes = int(target_ts[-5:-3]) * 60 + int(target_ts[-2:])
            ts_minutes = int(ts[-5:-3]) * 60 + int(ts[-2:])
            diff = abs(target_minutes - ts_minutes)
            if diff < best_diff:
                best_diff = diff
                best = ts
        except (ValueError, IndexError):
            continue
    
    return best


def _get_option_price(option_data: Dict, key: str, target_timestamp: str) -> float:
    """Get option close price at or near a target timestamp.
    Falls back to nearest available timestamp if exact match is missing.
    """
    if key not in option_data:
        return None
    contract_data = option_data[key]
    if target_timestamp in contract_data:
        return contract_data[target_timestamp]["close"]
    # Fallback: find closest available timestamp
    closest = _find_closest_option_timestamp(contract_data, target_timestamp)
    if closest and closest in contract_data:
        return contract_data[closest]["close"]
    return None


# ============================================================
# STRATEGY IMPLEMENTATION
# ============================================================

def _is_reentry_exit_reason(exit_reason: str) -> bool:
    """
    Mirrors live strategy._is_reentry_exit: Spread-1 stop-loss, broker SL on
    Spread 1, or any trailing-profit exit arms the same-side re-entry watch.
    """
    r = (exit_reason or "").lower()
    return (
        ("spread 1" in r and "stop-loss" in r)
        or "broker sl fired on spread 1" in r
        or "trailing profit" in r
    )


def run_daily_strategy(date_str: str, day_data: Dict, instrument_name: str, lots: int = 5, side: str = "AUTO", x_factor: Optional[float] = None, enable_spread_2: bool = False) -> Dict[str, Any]:
    """Runs the 3-leg strategy for a single day for either CE or PE side."""
    if x_factor is None:
        x_factor = float(RISK_CONFIG.get("x_factor", 1.0))
    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    spread_2_enabled = bool(enable_spread_2)
    # Per-instrument monitoring checkpoints (SN uses the live 10:00-10:45
    # pause window, which has no 11:00 checkpoint).
    monitoring_times = _build_monitoring_times(
        pause_windows=inst_config.get("monitoring_pause_windows")
    )
    spot_data = day_data["spot"]
    option_data = day_data["options"]
    spot_930 = day_data["spot_930"]
    spot_915_open = day_data.get("spot_915_open", spot_930)
    atm_strike = day_data["atm_strike"]
    lot_size = day_data["lot_size"]

    # Ensure lot_size is an integer
    if isinstance(lot_size, (list, tuple)):
        lot_size = int(lot_size[0]) if lot_size else inst_config["default_lot_size"]
    elif not isinstance(lot_size, int):
        lot_size = int(lot_size) if lot_size else inst_config["default_lot_size"]

    # Apply x-factor scaling to lots. Both live mains pass effective lots
    # (base lots x x_factor), so all instruments keep the scaled behavior.
    if inst_config.get("scale_lots_by_x_factor", True):
        effective_lots = max(1, int(lots * x_factor))
    else:
        effective_lots = max(1, int(lots))
    print(f"[*] X-Factor: {x_factor}x, Base lots: {lots}, Effective lots: {effective_lots}")

    # Determine strategy side: CE or PE
    if side.upper() == "AUTO":
        chosen_side = day_data.get("chosen_side", "CE" if spot_930 >= spot_915_open else "PE")
    else:
        chosen_side = side.upper()

    total_quantity = effective_lots * lot_size
    
    # Apply x-factor scaling to risk thresholds
    loss_threshold = inst_config["loss_threshold"] * x_factor
    spread_adjustment = inst_config["spread_adjustment"]
    # Hard stop-loss magnitude (live SN uses RISK_CONFIG stop_loss_threshold;
    # hard_stop_loss carries that value per instrument).
    stop_loss_threshold = inst_config.get(
        "hard_stop_loss", inst_config.get("stop_loss_threshold", 10000)
    ) * x_factor
    leg_1_loss_limit = inst_config.get(
        "leg_1_stop_loss", inst_config.get("leg_1_loss_limit", 7000)
    ) * x_factor  # Spread 1 leg stop-loss
    leg_2_loss_limit = inst_config.get(
        "leg_2_stop_loss", inst_config.get("leg_2_loss_limit", 3000)
    ) * x_factor  # Spread 2 leg stop-loss
    hedge_stop_loss_limit = inst_config.get("hedge_stop_loss", 15000) * x_factor  # Hedge leg stop-loss
    # Hard day-loss cap in the hedge-only phase: P&L at stop-loss plus the
    # live hedge mark breaching this squares the hedge (live parity).
    hedge_day_stop_loss = inst_config.get("hedge_day_stop_loss", 0) * x_factor
    atm_profit_threshold = inst_config.get("atm_profit_threshold", 3000) * x_factor  # ATM trailing start
    atm_profit_step = inst_config.get("atm_profit_step", 2000) * x_factor  # ATM trailing step
    # Whole-basket trailing profit: armed from entry (unlike the ATM trail,
    # which waits for the short legs to stop out). Locks a floor on the
    # cumulative day P&L so a reversal cannot give back a large open profit.
    basket_profit_threshold = inst_config.get("basket_profit_threshold", 5000) * x_factor
    basket_profit_step = inst_config.get("basket_profit_step", 2000) * x_factor
    # Spread 1 profit that switches on the opposite hedge; scaled by x_factor.
    hedge_profit_trigger = inst_config.get(
        "hedge_profit_trigger", RISK_CONFIG.get("hedge_profit_trigger", 5000.0)
    ) * x_factor
    # 11:00 hedge rule: buy the hedge only when P&L is below this (live
    # RISK_CONFIG hedge_trigger_loss, scaled by x_factor). Default 0 keeps
    # the legacy "any negative P&L" behaviour for strategies without it.
    hedge_trigger_loss = RISK_CONFIG.get("hedge_trigger_loss", 0.0) * x_factor

    # Fixed profit targets (live RISK_CONFIG max_profit / daily_max_profit,
    # scaled by x_factor). The lowest configured target exits the whole
    # basket; unset/zero disables that limit.
    profit_targets = [
        (float(RISK_CONFIG[key]) * x_factor, label)
        for key, label in (
            ("max_profit", "Profit target"),
            ("daily_max_profit", "Daily max profit"),
        )
        if RISK_CONFIG.get(key)
    ]
    profit_target = (
        min(profit_targets, key=lambda t: t[0]) if profit_targets else None
    )

    # Symmetric strike setup
    strike_step = inst_config.get("strike_step", 500)
    if chosen_side == "CE":
        opt_type = "CE"
        hedge_type = "PE"
        strike_1 = day_data.get("strike_1", atm_strike + inst_config["spread_1"])
        strike_2 = day_data.get("strike_2", atm_strike + inst_config["spread_2"])
        hedge_strike = day_data.get(
            "hedge_strike",
            int(round((atm_strike - inst_config["spread_1"]) / strike_step) * strike_step),
        )
        adj_step = -spread_adjustment  # Move downward towards ATM / strike_1
    else:
        opt_type = "PE"
        hedge_type = "CE"
        strike_1 = day_data.get("strike_1", atm_strike - inst_config["spread_1"])
        strike_2 = day_data.get("strike_2", atm_strike - inst_config["spread_2"])
        hedge_strike = day_data.get(
            "hedge_strike",
            int(round((atm_strike + inst_config["spread_1"]) / strike_step) * strike_step),
        )
        adj_step = +spread_adjustment  # Move upward towards ATM / strike_1

    current_spread_2 = strike_2
    spread_adjustments = []
    # Realized P&L from buying back Spread 2 legs during dynamic adjustments.
    # This must be carried forward: rebasing the entry price to the new strike
    # would otherwise erase the loss/gain on the leg that was closed.
    spread_2_realized_pnl = 0.0
    exit_triggered = False
    exit_time = None
    exit_reason = None

    # Per-leg stop-loss tracking for the two short legs
    leg_1_exited = False
    leg_1_exit_time = None
    leg_1_exit_pnl = None
    leg_1_exit_reason = None

    leg_2_exited = False
    leg_2_exit_time = None
    leg_2_exit_pnl = None
    leg_2_exit_reason = None

    # ATM long-leg trailing-profit tracking
    atm_exited = False
    atm_exit_time = None
    atm_exit_pnl = None
    atm_exit_reason = None
    atm_max_pnl = 0.0
    atm_locked_profit = None

    # Whole-basket trailing-profit tracking (peak cumulative P&L -> floor)
    basket_max_pnl = 0.0
    basket_locked_profit = None

    # Hedging tracking
    hedge_enabled = True
    hedge_multiplier = inst_config.get("hedge_multiplier", 2)
    hedge_bought = False
    hedge_entry_price = None
    hedge_buy_time = None
    hedge_trigger_reason = None
    hedge_entry_ts = None
    hedge_trigger_price = None
    hedge_exited = False
    hedge_exit_time = None
    hedge_exit_price = None
    hedge_exit_pnl = None
    hedge_exit_reason = None
    hedge_key = f"{hedge_strike}_{hedge_type}"

    # Pending hedge gate (live parity): a hedge trigger only buys once the
    # spot has crossed the day's extreme in the hedge's favor — CE hedge
    # needs spot > day high, PE hedge needs spot < day low.
    hedge_gate_enabled = inst_config.get(
        "hedge_require_extreme_break",
        RISK_CONFIG.get("hedge_require_extreme_break", True),
    )
    hedge_pending = False
    hedge_pending_reason = None

    # Opposite-side reversal state (live SN monitor: on the loss threshold
    # with the day's low broken, close and re-enter the other side once).
    reversal_enabled = inst_config.get("reversal_enabled", False)
    max_reversals = inst_config.get("max_reversals", 1)
    reversal_require_day_low = inst_config.get("reversal_require_day_low_break", True)
    reversal_loss_threshold = inst_config.get("reversal_loss_threshold", -1000) * x_factor
    reversal_count = 0
    reversed = False
    reversal_time = None
    reversal_reason = None
    day_low_broken = False
    # P&L already booked on positions closed by a reversal. Recorded P&L is
    # cumulative (realized + open) while trigger checks stay open-only, as live.
    realized_pnl = 0.0

    # Hedge-only tracking after a stop-loss exit: the hedge leg stays open
    # and is monitored until its own stop or 15:10 (live parity).
    hedge_only_active = False
    hedge_only_main_pnl = 0.0

    # Same-side re-entry watch (live parity): after a Spread-1 stop-loss or
    # trailing-profit exit, the day's high (CE) / low (PE) is recorded at
    # exit and 15-min spot bars are watched for a break; on trigger the same
    # side is re-entered at the current spot.
    reentry_enabled = inst_config.get("reentry_enabled", False)
    reentry_max = inst_config.get("reentry_max", 3)
    reentry_latest_entry = inst_config.get("reentry_latest_entry", "14:30")
    reentry_count = 0
    reentered = False
    reentry_time = None
    reentry_reason = None
    reentry_level = None
    reentry_armed = False
    reentry_watch_since_ts = None
    reentry_closed_pnl = 0.0
    # 15-min bar timestamp where the latest full-basket exit filled, and the
    # position-only P&L booked there (carried into realized_pnl on re-entry).
    exit_scan_ts = None
    last_full_exit_pnl = 0.0

    # Per-trade segment records (initial entry + every reversal/re-entry).
    trade_segments: List[Dict[str, Any]] = []
    current_segment: Optional[Dict[str, Any]] = None

    # Get entry prices at 9:30
    entry_timestamp = None
    for timestamp in spot_data.keys():
        if "09:30" in timestamp:
            entry_timestamp = timestamp
            break

    if not entry_timestamp:
        return {"status": "error", "date": date_str, "message": "No 9:30 timestamp found", "instrument": instrument_name}

    # Contract keys
    atm_key = f"{atm_strike}_{opt_type}"
    strike_1_key = f"{strike_1}_{opt_type}"
    strike_2_key = f"{strike_2}_{opt_type}"

    entry_prices = {}
    entry_legs = [(atm_key, "ATM"), (strike_1_key, "SPREAD_1")]
    if spread_2_enabled:
        entry_legs.append((strike_2_key, "SPREAD_2"))
    for key, leg_name in entry_legs:
        price = _get_option_price(option_data, key, entry_timestamp)
        if price is not None:
            entry_prices[leg_name] = price
        else:
            return {"status": "error", "date": date_str, "message": f"Missing entry data for {leg_name} ({key})", "instrument": instrument_name}
    if not spread_2_enabled:
        entry_prices["SPREAD_2"] = 0.0

    # Backward compatibility aliases
    entry_prices[f"ATM_{opt_type}"] = entry_prices["ATM"]
    entry_prices[f"ATM_1000_{opt_type}"] = entry_prices["SPREAD_1"]
    entry_prices[f"ATM_1500_{opt_type}"] = entry_prices["SPREAD_2"]

    # Broker-side basket SL on the short legs (live parity): BUY stops at
    # broker_sl_multiplier x the effective day stop, allocated across the
    # short legs proportional to their leg stop configs. A fire exits the
    # whole basket.
    broker_sl_budget = stop_loss_threshold * RISK_CONFIG.get(
        "broker_sl_multiplier", 0.0
    )
    sl_weights = {"LEG_1": leg_1_loss_limit}
    if spread_2_enabled:
        sl_weights["LEG_2"] = leg_2_loss_limit
    sl_weight_total = sum(sl_weights.values()) or 1
    broker_sl_triggers = {}
    if broker_sl_budget > 0:
        for _leg, _leg_key, _entry in (
            ("LEG_1", strike_1_key, entry_prices["SPREAD_1"]),
            ("LEG_2", strike_2_key, entry_prices["SPREAD_2"]),
        ):
            if _leg in sl_weights and _entry:
                _leg_budget = broker_sl_budget * sl_weights[_leg] / sl_weight_total
                broker_sl_triggers[_leg] = _entry + _leg_budget / total_quantity

    # Calculate hourly P&L with dynamic spread adjustment and hedging
    hourly_pnl = {}
    hourly_leg_pnl = {t: {} for t in monitoring_times}

    # All available (15-minute) timestamps, used for intra-hour leg-2 stop checks
    scan_timestamps = sorted(spot_data.keys())
    last_scan_timestamp = entry_timestamp

    def _buy_hedge_at(check_time: str, target_ts: str, reason: str, pnl_at_hedge: float) -> bool:
        """Buys the hedge on the backtest timeline. Returns True when bought."""
        nonlocal hedge_bought, hedge_entry_price, hedge_buy_time
        nonlocal hedge_trigger_reason, hedge_entry_ts, hedge_trigger_price

        hedge_price = _get_option_price(option_data, hedge_key, target_ts)
        if hedge_price is None:
            spread_adjustments.append({
                "time": check_time,
                "type": f"{hedge_type}_HEDGE_FAILED",
                "hedge_type": hedge_type,
                "hedge_strike": hedge_strike,
                "reason": f"Hedge data not available for {hedge_key} at {check_time}",
                "pnl_at_attempt": pnl_at_hedge,
                "pe_strike": hedge_strike,
            })
            return False

        hedge_entry_price = hedge_price
        hedge_bought = True
        hedge_buy_time = check_time
        hedge_trigger_reason = reason
        hedge_entry_ts = target_ts
        hedge_quantity = total_quantity * hedge_multiplier
        if hedge_stop_loss_limit > 0 and hedge_quantity > 0 and hedge_entry_price > 0:
            raw_trigger = hedge_entry_price - (hedge_stop_loss_limit / hedge_quantity)
            if raw_trigger > 0:
                hedge_trigger_price = _round_price_up_to_tick(raw_trigger)
        spread_adjustments.append({
            "time": check_time,
            "type": f"{hedge_type}_HEDGE",
            "hedge_type": hedge_type,
            "hedge_strike": hedge_strike,
            "hedge_entry_price": hedge_entry_price,
            "hedge_multiplier": hedge_multiplier,
            "reason": reason,
            "pnl_at_hedge": pnl_at_hedge,
            "pe_strike": hedge_strike,
            "pe_entry_price": hedge_entry_price,
            "pe_multiplier": hedge_multiplier,
        })
        return True

    def _hedge_extreme_ok(target_ts: str) -> bool:
        """
        True when the spot has crossed the day's extreme in the hedge's
        favor: CE hedge needs spot > day high, PE hedge needs spot < day
        low. The day extreme is computed from completed 15-min spot bars
        (bars before target_ts); the bar at target_ts is still forming.
        """
        if not hedge_gate_enabled or hedge_bought:
            return True
        ref_bars = [d for ts, d in spot_data.items() if ts < target_ts]
        if not ref_bars:
            return False
        day_high = max(d["high"] for d in ref_bars)
        day_low = min(d["low"] for d in ref_bars)
        bar = spot_data.get(target_ts)
        spot_now = bar.get("close") if bar else None
        if spot_now is None:
            return False
        if hedge_type == "CE":
            return spot_now > day_high
        if hedge_type == "PE":
            return spot_now < day_low
        return True

    def _try_buy_hedge_at(
        check_time: str, target_ts: str, reason: str, pnl_at_hedge: float
    ) -> bool:
        """
        Hedge buy gated on the day's extreme break (live _try_buy_hedge).
        When the trigger fires but spot has not crossed the day high (CE
        hedge) / day low (PE hedge) yet, the hedge stays pending and is
        retried on every 15-min scan until it fills.
        """
        nonlocal hedge_pending, hedge_pending_reason
        if hedge_bought:
            return True
        if not _hedge_extreme_ok(target_ts):
            if not hedge_pending:
                hedge_pending = True
                hedge_pending_reason = reason
                extreme = "high" if hedge_type == "CE" else "low"
                spread_adjustments.append({
                    "time": check_time,
                    "type": "HEDGE_PENDING",
                    "hedge_type": hedge_type,
                    "hedge_strike": hedge_strike,
                    "reason": (
                        f"{reason} — waiting for spot to break day {extreme}"
                    ),
                })
            return False
        return _buy_hedge_at(check_time, target_ts, reason, pnl_at_hedge)

    # ---------------------------------------------------------------
    # Per-trade segment tracking. Each position lifecycle (initial entry,
    # reversal, re-entry) is recorded as its own segment so results/CSV can
    # report every trade on a separate row instead of one merged day row.
    # ---------------------------------------------------------------
    def _segment_snapshot() -> Dict[str, Any]:
        """Captures the leg/hedge exit state of the segment being closed."""
        return {
            "leg_1_exited": leg_1_exited,
            "leg_1_exit_time": leg_1_exit_time,
            "leg_1_exit_pnl": leg_1_exit_pnl,
            "leg_1_exit_reason": leg_1_exit_reason,
            "leg_2_exited": leg_2_exited,
            "leg_2_exit_time": leg_2_exit_time,
            "leg_2_exit_pnl": leg_2_exit_pnl,
            "leg_2_exit_reason": leg_2_exit_reason,
            "atm_exited": atm_exited,
            "atm_exit_time": atm_exit_time,
            "atm_exit_pnl": atm_exit_pnl,
            "atm_exit_reason": atm_exit_reason,
            "hedge_bought": hedge_bought,
            "hedge_type": hedge_type,
            "hedge_strike": hedge_strike,
            "hedge_entry_price": hedge_entry_price,
            "hedge_buy_time": hedge_buy_time,
            "hedge_trigger_reason": hedge_trigger_reason,
            "hedge_multiplier": hedge_multiplier,
            "hedge_exited": hedge_exited,
            "hedge_exit_time": hedge_exit_time,
            "hedge_exit_price": hedge_exit_price,
            "hedge_exit_pnl": hedge_exit_pnl,
            "hedge_exit_reason": hedge_exit_reason,
            "hedge_sl_trigger_price": hedge_trigger_price,
        }

    def _start_segment(entry_hhmm: str, entry_ts: str, kind: str) -> Dict[str, Any]:
        """Snapshots the freshly-entered position as a new trade segment."""
        return {
            "seq": len(trade_segments),
            "kind": kind,
            "side": chosen_side,
            "entry_time": entry_hhmm,
            "entry_ts": entry_ts,
            "atm_strike": atm_strike,
            "strike_1": strike_1,
            "strike_2": strike_2,
            "final_spread_2": current_spread_2,
            "spread_2_enabled": spread_2_enabled,
            "hedge_strike": hedge_strike,
            "hedge_type": hedge_type,
            "entry_prices": dict(entry_prices),
            "start_realized_pnl": realized_pnl,
            "spot_at_entry": (spot_data.get(entry_ts) or {}).get("close"),
        }

    def _close_segment(
        exit_hhmm: str,
        exit_reason_text: str,
        end_cum_pnl: float,
        exit_ts: Optional[str] = None,
    ) -> None:
        """Books the open segment's exit and appends it to trade_segments."""
        nonlocal current_segment
        if current_segment is None:
            return
        seg = dict(current_segment)
        seg.update(_segment_snapshot())
        # Mark-to-market P&L of every leg at segment close. Legs that never
        # fired their own stop have no exit_pnl, so the viewer needs this
        # fallback to show their end price and P&L.
        seg["leg_pnl_at_close"] = {
            "ATM": atm_pnl,
            "SPREAD_1": spread_1_pnl,
            "SPREAD_2": spread_2_total_pnl if spread_2_enabled else None,
        }
        seg["exit_time"] = exit_hhmm
        seg["exit_ts"] = exit_ts
        seg["exit_reason"] = exit_reason_text
        seg["final_time"] = exit_hhmm
        # Segment P&L = cumulative day P&L at close minus the realized P&L
        # that was already booked before this position was entered.
        seg["pnl"] = end_cum_pnl - seg["start_realized_pnl"]
        trade_segments.append(seg)
        current_segment = None

    def _attempt_reversal(
        check_time: str,
        target_ts: str,
        closed_pnl: float,
        same_side: bool = False,
        reentry_level_val: Optional[float] = None,
    ) -> bool:
        """
        Mirrors live monitor._reverse_position: validate the opposite-side
        legs at the current mark first, then book the closed position's P&L,
        flip the side, re-strike around the current spot and reset all leg
        state so monitoring continues on the new position.

        With ``same_side=True`` this is the live re-entry path instead: the
        side is kept, strikes are re-selected at the current spot, and the
        flat-watch state is cleared so monitoring resumes on the new basket.
        """
        nonlocal chosen_side, opt_type, hedge_type
        nonlocal atm_strike, strike_1, strike_2, hedge_strike, adj_step
        nonlocal current_spread_2, spread_2_realized_pnl
        nonlocal leg_1_exited, leg_1_exit_time, leg_1_exit_pnl, leg_1_exit_reason
        nonlocal leg_2_exited, leg_2_exit_time, leg_2_exit_pnl, leg_2_exit_reason
        nonlocal atm_exited, atm_exit_time, atm_exit_pnl, atm_exit_reason
        nonlocal atm_max_pnl, atm_locked_profit
        nonlocal basket_max_pnl, basket_locked_profit
        nonlocal hedge_bought, hedge_entry_price, hedge_buy_time
        nonlocal hedge_trigger_reason, hedge_entry_ts, hedge_trigger_price
        nonlocal hedge_exited, hedge_exit_time, hedge_exit_price
        nonlocal hedge_exit_pnl, hedge_exit_reason, hedge_key
        nonlocal atm_key, strike_1_key, strike_2_key, entry_prices
        nonlocal last_scan_timestamp
        nonlocal reversal_count, reversed, reversal_time, reversal_reason
        nonlocal reentry_count, reentered, reentry_time, reentry_reason
        nonlocal exit_triggered, exit_time, exit_reason
        nonlocal current_segment
        nonlocal realized_pnl

        old_side = chosen_side
        new_side = old_side if same_side else ("PE" if old_side == "CE" else "CE")
        spot_now = spot_data[target_ts]["close"]
        new_atm = int(round(spot_now / strike_step) * strike_step)

        if new_side == "CE":
            new_opt_type = "CE"
            new_hedge_type = "PE"
            new_strike_1 = new_atm + inst_config["spread_1"]
            new_strike_2 = new_atm + inst_config["spread_2"]
            new_hedge_strike = int(round((new_atm - inst_config["spread_1"]) / strike_step) * strike_step)
            new_adj_step = -spread_adjustment
        else:
            new_opt_type = "PE"
            new_hedge_type = "CE"
            new_strike_1 = new_atm - inst_config["spread_1"]
            new_strike_2 = new_atm - inst_config["spread_2"]
            new_hedge_strike = int(round((new_atm + inst_config["spread_1"]) / strike_step) * strike_step)
            new_adj_step = +spread_adjustment

        new_atm_key = f"{new_atm}_{new_opt_type}"
        new_s1_key = f"{new_strike_1}_{new_opt_type}"
        new_s2_key = f"{new_strike_2}_{new_opt_type}"
        new_hedge_key = f"{new_hedge_strike}_{new_hedge_type}"

        # Validate all required opposite-side prices BEFORE closing anything
        # (live resolves contracts and entry prices prior to square-off).
        new_entry = {}
        required = [(new_atm_key, "ATM"), (new_s1_key, "SPREAD_1")]
        if spread_2_enabled:
            required.append((new_s2_key, "SPREAD_2"))
        for key, leg_name in required:
            price = _get_option_price(option_data, key, target_ts)
            if price is None:
                spread_adjustments.append({
                    "time": check_time,
                    "type": "REENTRY_FAILED" if same_side else "REVERSAL_FAILED",
                    "reason": f"Missing {'same-side' if same_side else 'opposite-side'} price for {leg_name} ({key}) at {check_time}",
                    "pnl_at_attempt": closed_pnl,
                })
                return False
            new_entry[leg_name] = price

        realized_pnl += closed_pnl
        if not same_side:
            # Reversal closes the current segment (re-entries are already
            # closed by _exit_all_legs before the watch begins).
            _close_segment(
                check_time,
                f"Reversed {old_side} -> {new_side}",
                realized_pnl,
            )
        if same_side:
            level_label = "day high" if new_side == "CE" else "day low"
            event_reason = (
                f"15m break of {level_label} {reentry_level_val}: "
                f"re-entered {new_side} at loss {closed_pnl:.2f}"
            )
        else:
            event_reason = f"Day low broken; reversed {old_side} to {new_side} at loss {closed_pnl:.2f}"
        spread_adjustments.append({
            "time": check_time,
            "type": "REENTRY" if same_side else "REVERSAL",
            "old_side": old_side,
            "new_side": new_side,
            "new_atm": new_atm,
            "new_strike_1": new_strike_1,
            "new_strike_2": new_strike_2,
            "new_hedge": f"{new_hedge_strike} {new_hedge_type}",
            "reason": event_reason,
            "pnl_at_reversal": closed_pnl,
            "cumulative_realized_pnl": realized_pnl,
        })

        # Flip the position to the opposite side
        chosen_side = new_side
        opt_type = new_opt_type
        hedge_type = new_hedge_type
        atm_strike = new_atm
        strike_1 = new_strike_1
        strike_2 = new_strike_2
        hedge_strike = new_hedge_strike
        adj_step = new_adj_step
        atm_key, strike_1_key, strike_2_key = new_atm_key, new_s1_key, new_s2_key
        hedge_key = new_hedge_key
        current_spread_2 = new_strike_2
        entry_prices = dict(new_entry)
        if not spread_2_enabled:
            entry_prices["SPREAD_2"] = 0.0
        entry_prices[f"ATM_{opt_type}"] = entry_prices["ATM"]
        entry_prices[f"ATM_1000_{opt_type}"] = entry_prices["SPREAD_1"]
        entry_prices[f"ATM_1500_{opt_type}"] = entry_prices["SPREAD_2"]

        # Recompute broker-side basket SL triggers for the reversed basket.
        # The old side's triggers are stale — they were priced off the
        # opposite-side options and would fire instantly on the new legs.
        broker_sl_triggers.clear()
        if broker_sl_budget > 0:
            for _leg, _entry in (
                ("LEG_1", entry_prices["SPREAD_1"]),
                ("LEG_2", entry_prices["SPREAD_2"]),
            ):
                if _leg in sl_weights and _entry:
                    _leg_budget = (
                        broker_sl_budget * sl_weights[_leg] / sl_weight_total
                    )
                    broker_sl_triggers[_leg] = (
                        _entry + _leg_budget / total_quantity
                    )

        # Reset every leg/hedge state flag (live clears the same fields)
        leg_1_exited = leg_2_exited = False
        leg_1_exit_time = leg_1_exit_pnl = leg_1_exit_reason = None
        leg_2_exit_time = leg_2_exit_pnl = leg_2_exit_reason = None
        atm_exited = False
        atm_exit_time = atm_exit_pnl = atm_exit_reason = None
        atm_max_pnl = 0.0
        atm_locked_profit = None
        basket_max_pnl = 0.0
        basket_locked_profit = None
        hedge_bought = hedge_exited = False
        hedge_entry_price = hedge_buy_time = hedge_trigger_reason = None
        hedge_entry_ts = hedge_trigger_price = None
        hedge_exit_time = hedge_exit_price = hedge_exit_pnl = hedge_exit_reason = None
        spread_2_realized_pnl = 0.0
        last_scan_timestamp = target_ts

        if same_side:
            # The previous basket already booked its exit; clear the flat
            # state so the new position is monitored normally again.
            exit_triggered = False
            exit_time = None
            exit_reason = None
            reentry_count += 1
            reentered = True
            reentry_time = check_time
            reentry_reason = event_reason
            current_segment = _start_segment(check_time, target_ts, "REENTRY")
            return True

        reversal_count += 1
        reversed = True
        reversal_time = check_time
        reversal_reason = (
            f"Day low broken; reversed {old_side} to {new_side} "
            f"at ATM {new_atm} (closed P&L {closed_pnl:.2f})"
        )
        current_segment = _start_segment(check_time, target_ts, "REVERSAL")
        return True

    def _arm_reentry_watch(check_time: str, target_ts: str) -> bool:
        """
        Arms the same-side re-entry watch after a qualifying full-basket
        exit (live strategy._watch_for_reentry). Records the day's high (CE)
        or low (PE) from the 15-min spot bars up to the exit bar; returns
        True when the monitor should keep running in flat-watch mode.
        """
        nonlocal reentry_armed, reentry_level, reentry_watch_since_ts
        nonlocal reentry_closed_pnl

        if not reentry_enabled or reentry_count >= reentry_max:
            return False
        if not _is_reentry_exit_reason(exit_reason):
            return False
        if check_time >= reentry_latest_entry:
            return False

        ref_ts = exit_scan_ts or target_ts
        prior_bars = [d for ts, d in spot_data.items() if ts <= ref_ts]
        if not prior_bars:
            return False
        day_high = max(d["high"] for d in prior_bars)
        day_low = min(d["low"] for d in prior_bars)
        reentry_level = day_high if chosen_side == "CE" else day_low
        reentry_closed_pnl = last_full_exit_pnl
        reentry_armed = True
        reentry_watch_since_ts = ref_ts

        level_label = "day high" if chosen_side == "CE" else "day low"
        spread_adjustments.append({
            "time": check_time,
            "type": "REENTRY_WATCH",
            "side": chosen_side,
            "level": reentry_level,
            "level_label": level_label,
            "reason": (
                f"{chosen_side} re-enters on 15m break of {level_label} "
                f"{reentry_level:.2f} (exit: {exit_reason})"
            ),
        })
        return True

    def _exit_all_legs(
        check_time: str,
        scan_ts: str,
        target_ts: str,
        fallback_prices: Dict[str, Any],
        trigger_desc: str,
        trigger_leg: str,
        price_overrides: Optional[Dict[str, float]] = None,
    ) -> float:
        """
        Full basket exit on a leg-level stop (live parity): books every open
        leg at the scan timestamp, closes the hedge at market if held, and
        records the checkpoint P&L. Returns total P&L including hedge.

        ``trigger_leg`` is "LEG_1", "LEG_2" or "ATM". Only that leg's reason
        keeps the "observed X" text — the viewer uses it to correct legacy
        limit-priced exits, and embedding it in every leg's reason would
        corrupt the other legs' recorded P&L.

        ``price_overrides`` maps leg names ("ATM"/"SPREAD_1"/"SPREAD_2") to
        an exit price, used for broker-side SL fills which execute at their
        limit (trigger) price rather than the next checkpoint mark.
        """
        nonlocal leg_1_exited, leg_1_exit_time, leg_1_exit_pnl, leg_1_exit_reason
        nonlocal leg_2_exited, leg_2_exit_time, leg_2_exit_pnl, leg_2_exit_reason
        nonlocal atm_exited, atm_exit_time, atm_exit_pnl, atm_exit_reason
        nonlocal hedge_exited, hedge_exit_time, hedge_exit_price
        nonlocal hedge_exit_pnl, hedge_exit_reason
        nonlocal exit_triggered, exit_time, exit_reason
        nonlocal exit_scan_ts, last_full_exit_pnl

        scan_hhmm = scan_ts[-5:]
        trigger_prefix = trigger_desc.split(" observed")[0].rstrip(": ")

        def _leg_reason(leg: str) -> str:
            if leg == trigger_leg:
                return f"{trigger_desc} -> full basket exit"
            return f"Full basket exit ({trigger_prefix})"

        def _px(key, fallback, leg=None):
            if leg and price_overrides and leg in price_overrides:
                return price_overrides[leg]
            price = _get_option_price(option_data, key, scan_ts)
            return price if price is not None else fallback

        p_atm = _px(atm_key, fallback_prices.get("ATM"), "ATM")
        p_s1 = _px(strike_1_key, fallback_prices.get("SPREAD_1"), "SPREAD_1")
        p_s2 = (
            _px(strike_2_key, fallback_prices.get("SPREAD_2"), "SPREAD_2")
            if spread_2_enabled else 0.0
        )

        atm_x = (p_atm - entry_prices["ATM"]) * total_quantity
        s1_x = (entry_prices["SPREAD_1"] - p_s1) * total_quantity
        s2_leg_x = (
            (entry_prices["SPREAD_2"] - p_s2) * total_quantity
            if spread_2_enabled else 0.0
        )

        leg_1_exited = True
        leg_1_exit_time = scan_hhmm
        leg_1_exit_pnl = s1_x
        leg_1_exit_reason = _leg_reason("LEG_1")
        if spread_2_enabled:
            leg_2_exited = True
            leg_2_exit_time = scan_hhmm
            leg_2_exit_pnl = s2_leg_x
            leg_2_exit_reason = _leg_reason("LEG_2")
        atm_exited = True
        atm_exit_time = scan_hhmm
        atm_exit_pnl = atm_x
        atm_exit_reason = _leg_reason("ATM")

        total_x = atm_x + s1_x + s2_leg_x + spread_2_realized_pnl
        hedge_x = 0.0
        if hedge_bought and hedge_exited:
            # Hedge already closed earlier (own stop); keep its realized P&L.
            hedge_x = hedge_exit_pnl or 0.0
        elif hedge_bought:
            p_h = _get_option_price(option_data, hedge_key, scan_ts)
            if p_h is None:
                p_h = _get_option_price(option_data, hedge_key, target_ts)
            if p_h is None:
                p_h = hedge_entry_price
            hedge_exit_time = scan_hhmm
            hedge_exit_price = p_h
            hedge_exit_pnl = (
                (p_h - hedge_entry_price) * total_quantity * hedge_multiplier
            )
            hedge_exit_reason = "Closed with full basket exit"
            hedge_x = hedge_exit_pnl

        total_with_hedge = total_x + hedge_x

        exit_triggered = True
        exit_time = check_time
        exit_reason = f"{trigger_desc} - full basket exit"
        exit_scan_ts = scan_ts
        last_full_exit_pnl = total_with_hedge

        hourly_pnl[check_time] = realized_pnl + total_with_hedge
        hourly_leg_pnl[check_time] = {
            "ATM": atm_x,
            "SPREAD_1": s1_x,
            "SPREAD_2": s2_leg_x + spread_2_realized_pnl,
            "Total": realized_pnl + total_with_hedge,
            "Hedge_PNL": hedge_x if hedge_bought else 0,
            "Status": "LEG_STOP_FULL_EXIT",
        }
        spread_adjustments.append({
            "time": check_time,
            "type": "FULL_EXIT",
            "reason": trigger_desc,
            "pnl_at_exit": total_with_hedge,
        })
        _close_segment(scan_hhmm, exit_reason, realized_pnl + total_with_hedge, scan_ts)
        return total_with_hedge

    # First trade segment of the day (reversals/re-entries append more).
    current_segment = _start_segment(ENTRY_TIME, entry_timestamp, "INITIAL")

    for time in monitoring_times:
        # Find closest timestamp (exact match first, then fallback to nearest)
        target_timestamp = None
        for timestamp in spot_data.keys():
            if time in timestamp:
                target_timestamp = timestamp
                break

        if not target_timestamp:
            # Fallback: find closest spot timestamp to the target time
            target_timestamp = _find_closest_option_timestamp(spot_data, f"{date_str}T{time}")
        
        if not target_timestamp:
            hourly_pnl[time] = None
            continue

        # Re-entry watch: the position is flat after a qualifying exit.
        # Scan the completed 15-min spot bars since the previous checkpoint
        # for a break of the day extreme recorded at exit (live parity:
        # candles must CLOSE before latest_entry_time to trigger).
        if reentry_armed:
            trigger_ts = None
            for scan_ts in scan_timestamps:
                if scan_ts <= reentry_watch_since_ts or scan_ts >= target_timestamp:
                    continue
                try:
                    bar_end = (
                        datetime.fromisoformat(str(scan_ts)[:19])
                        + timedelta(minutes=15)
                    ).strftime("%H:%M")
                except Exception:
                    continue
                if bar_end >= reentry_latest_entry:
                    break  # scan_timestamps are sorted; later bars are too late
                bar = spot_data.get(scan_ts)
                if bar is None:
                    continue
                if (
                    chosen_side == "CE" and bar["high"] > reentry_level
                ) or (
                    chosen_side == "PE" and bar["low"] < reentry_level
                ):
                    trigger_ts = scan_ts
                    break

            # While flat, the curve carries realized P&L plus the exited
            # basket's booked P&L (added to realized_pnl only on re-entry).
            flat_pnl = realized_pnl + reentry_closed_pnl
            if trigger_ts is not None:
                if _attempt_reversal(
                    time,
                    trigger_ts,
                    reentry_closed_pnl,
                    same_side=True,
                    reentry_level_val=reentry_level,
                ):
                    reentry_armed = False
                    hourly_pnl[time] = realized_pnl
                    hourly_leg_pnl[time] = {
                        "Total": realized_pnl,
                        "Status": "REENTERED",
                    }
                else:
                    reentry_armed = False
                    hourly_pnl[time] = flat_pnl
                    hourly_leg_pnl[time] = {
                        "Total": flat_pnl,
                        "Status": "REENTRY_FAILED",
                    }
                continue

            reentry_watch_since_ts = target_timestamp
            hourly_pnl[time] = flat_pnl
            hourly_leg_pnl[time] = {
                "Total": flat_pnl,
                "Status": "REENTRY_WATCH",
            }
            continue

        # Get current prices for active legs (with fallback to closest timestamp)
        current_prices = {}
        active_legs = [(atm_key, "ATM"), (strike_1_key, "SPREAD_1")]
        if spread_2_enabled:
            active_legs.append((strike_2_key, "SPREAD_2"))
        for key, leg_name in active_legs:
            price = _get_option_price(option_data, key, target_timestamp)
            current_prices[leg_name] = price
        if not spread_2_enabled:
            current_prices["SPREAD_2"] = 0.0

        if None in current_prices.values():
            hourly_pnl[time] = None
            continue

        # Day-low break tracking (live SN): the day's low is the lowest low
        # of all completed spot bars before this checkpoint; it is "broken"
        # once spot trades below it. 15-minute bars approximate live's
        # 1-minute candles.
        if reversal_enabled and not day_low_broken:
            prior_lows = [
                d["low"] for ts, d in spot_data.items() if ts < target_timestamp
            ]
            if prior_lows and spot_data[target_timestamp]["close"] < min(prior_lows):
                day_low_broken = True

        # Mark-to-market P&L for each leg. Legs stopped in earlier intervals
        # remain frozen at their realized value.
        atm_pnl = (
            atm_exit_pnl if atm_exited
            else (current_prices["ATM"] - entry_prices["ATM"]) * total_quantity
        )
        spread_1_pnl = (
            leg_1_exit_pnl if leg_1_exited
            else (entry_prices["SPREAD_1"] - current_prices["SPREAD_1"]) * total_quantity
        )
        spread_2_pnl = (
            0.0 if not spread_2_enabled
            else leg_2_exit_pnl if leg_2_exited
            else (entry_prices["SPREAD_2"] - current_prices["SPREAD_2"]) * total_quantity
        )

        # Stop-loss scans, evaluated every 15 minutes. Short-leg stops book the
        # exact observed mark. The hedge stop mirrors the live broker-side
        # STOPLOSS_LIMIT order: the trigger is fixed at hedge entry, so the
        # fill is booked at that trigger price rather than waiting for the
        # next 30-minute monitoring checkpoint and booking a worse mark.
        for scan_ts in scan_timestamps:
            if scan_ts <= last_scan_timestamp or scan_ts > target_timestamp:
                continue

            # Pending hedge retry (live parity): once the spot breaks the
            # day's extreme in the hedge's favor, buy the hedge contract.
            if hedge_pending and not hedge_bought and _hedge_extreme_ok(scan_ts):
                if _buy_hedge_at(
                    scan_ts[-5:],
                    scan_ts,
                    hedge_pending_reason or "pending hedge trigger",
                    realized_pnl,
                ):
                    hedge_pending = False
                    hedge_pending_reason = None

            # Broker-side basket SL on the short legs (live parity): BUY
            # stops at broker_sl_multiplier x the day stop. A fire exits the
            # whole basket — checked before the software leg stops.
            sl_fired_leg = None
            sl_fired_price = None
            for _sl_leg, _sl_key, _sl_trig in (
                ("LEG_1", strike_1_key, broker_sl_triggers.get("LEG_1")),
                ("LEG_2", strike_2_key, broker_sl_triggers.get("LEG_2")),
            ):
                if _sl_trig is None:
                    continue
                if _sl_leg == "LEG_1" and leg_1_exited:
                    continue
                if _sl_leg == "LEG_2" and (leg_2_exited or not spread_2_enabled):
                    continue
                _sl_px = _get_option_price(option_data, _sl_key, scan_ts)
                if _sl_px is not None and _sl_px >= _sl_trig:
                    sl_fired_leg, sl_fired_price = _sl_leg, _sl_px
                    break
            if sl_fired_leg:
                _sl_label = "Spread 1" if sl_fired_leg == "LEG_1" else "Spread 2"
                _sl_strike = strike_1 if sl_fired_leg == "LEG_1" else current_spread_2
                _exit_all_legs(
                    time,
                    scan_ts,
                    target_timestamp,
                    current_prices,
                    f"Broker SL fired on {_sl_label} {_sl_strike} {opt_type}: "
                    f"price {sl_fired_price:.2f} >= trigger "
                    f"{broker_sl_triggers[sl_fired_leg]:.2f}",
                    sl_fired_leg,
                    # STOPLOSS_LIMIT fills at the trigger (limit) price —
                    # book the fired leg there, not at the scan mark.
                    price_overrides={
                        "SPREAD_1" if sl_fired_leg == "LEG_1" else "SPREAD_2":
                            broker_sl_triggers[sl_fired_leg]
                    },
                )
                break

            if not leg_1_exited:
                scan_price_1 = _get_option_price(option_data, strike_1_key, scan_ts)
                if scan_price_1 is not None:
                    scan_pnl_1 = (entry_prices["SPREAD_1"] - scan_price_1) * total_quantity
                    if scan_pnl_1 < -leg_1_loss_limit:
                        # Live parity: a leg stop exits the WHOLE basket.
                        _exit_all_legs(
                            time,
                            scan_ts,
                            target_timestamp,
                            current_prices,
                            f"Leg 1 (Spread 1 {strike_1} {opt_type}) stop-loss hit: "
                            f"observed {scan_pnl_1:.2f} <= {-leg_1_loss_limit:.2f}",
                            "LEG_1",
                        )
                        break

            if spread_2_enabled and not leg_2_exited:
                scan_price_2 = _get_option_price(option_data, strike_2_key, scan_ts)
                if scan_price_2 is not None:
                    scan_pnl_2 = (entry_prices["SPREAD_2"] - scan_price_2) * total_quantity
                    if scan_pnl_2 < -leg_2_loss_limit:
                        # Live parity: a leg stop exits the WHOLE basket.
                        _exit_all_legs(
                            time,
                            scan_ts,
                            target_timestamp,
                            current_prices,
                            f"Leg 2 (Spread 2 {current_spread_2} {opt_type}) stop-loss hit: "
                            f"observed {scan_pnl_2:.2f} <= {-leg_2_loss_limit:.2f}",
                            "LEG_2",
                        )
                        break

            # Simulated broker-side hedge stop. Skip the entry bar itself.
            if (
                hedge_bought
                and not hedge_exited
                and hedge_trigger_price is not None
                and (hedge_entry_ts is None or scan_ts > hedge_entry_ts)
            ):
                scan_hedge_price = _get_option_price(option_data, hedge_key, scan_ts)
                if scan_hedge_price is not None and scan_hedge_price <= hedge_trigger_price:
                    hedge_exited = True
                    hedge_exit_time = scan_ts[-5:]
                    hedge_exit_price = hedge_trigger_price
                    hedge_exit_pnl = (
                        (hedge_exit_price - hedge_entry_price)
                        * total_quantity
                        * hedge_multiplier
                    )
                    observed_hedge_pnl = (
                        (scan_hedge_price - hedge_entry_price)
                        * total_quantity
                        * hedge_multiplier
                    )
                    hedge_exit_reason = (
                        f"Hedge ({hedge_strike} {hedge_type}) broker SL triggered: "
                        f"mark {scan_hedge_price:.2f} <= trigger {hedge_trigger_price:.2f} "
                        f"(limit {-hedge_stop_loss_limit:.2f})"
                    )
                    spread_adjustments.append({
                        "time": hedge_exit_time,
                        "type": "HEDGE_EXIT",
                        "hedge_type": hedge_type,
                        "hedge_strike": hedge_strike,
                        "reason": hedge_exit_reason,
                        "pnl_at_exit": hedge_exit_pnl,
                        "exit_price": hedge_exit_price,
                        "trigger_price": hedge_trigger_price,
                        "stop_limit": -hedge_stop_loss_limit,
                        "observed_pnl": observed_hedge_pnl,
                    })

            if (
                leg_1_exited
                and leg_2_exited
                and (not hedge_bought or hedge_exited)
            ):
                break
        last_scan_timestamp = target_timestamp

        # A leg stop inside the scan exited the whole basket; stop monitoring
        # — unless the exit arms the same-side re-entry watch (live parity).
        if exit_triggered:
            if _arm_reentry_watch(time, target_timestamp):
                continue
            break

        # Once a short leg is stopped out, freeze its P&L so later marks
        # do not change the result.
        if leg_1_exited:
            spread_1_pnl = leg_1_exit_pnl
        if leg_2_exited:
            spread_2_pnl = leg_2_exit_pnl

        # Profit-protection hedge: when Spread 1 (the first short leg) is
        # still open and in profit by more than the configured amount, buy
        # the opposite hedge to protect those gains against a reversal.
        if (
            hedge_enabled
            and not hedge_bought
            and not leg_1_exited
            and spread_1_pnl > hedge_profit_trigger
        ):
            _try_buy_hedge_at(
                time,
                target_timestamp,
                f"Spread 1 profit {spread_1_pnl:.2f} > {hedge_profit_trigger:.2f}",
                spread_1_pnl,
            )

        # ATM trailing-profit exit: only starts after BOTH short spread legs
        # have been stopped out. Until then the ATM long keeps offsetting the
        # spreads. Exit at the exact observed mark when the floor is breached.
        if (
            not atm_exited
            and atm_profit_step > 0
            and leg_1_exited
            and (not spread_2_enabled or leg_2_exited)
        ):
            atm_max_pnl = max(atm_max_pnl, atm_pnl)
            if atm_max_pnl >= atm_profit_threshold:
                new_locked = (
                    ((atm_max_pnl - atm_profit_threshold) // atm_profit_step)
                    * atm_profit_step
                    + atm_profit_threshold
                )
                if atm_locked_profit is None or new_locked > atm_locked_profit:
                    atm_locked_profit = new_locked
            if atm_locked_profit is not None and atm_pnl < atm_locked_profit:
                # Live parity: an ATM trailing breach exits the WHOLE basket.
                _exit_all_legs(
                    time,
                    target_timestamp,
                    target_timestamp,
                    current_prices,
                    f"ATM trailing profit: observed {atm_pnl:.2f} "
                    f"< locked {atm_locked_profit:.2f}",
                    "ATM",
                )
                if _arm_reentry_watch(time, target_timestamp):
                    continue
                break

        # Current open Spread 2 leg P&L plus P&L already realized on legs that
        # were bought back during earlier spread adjustments.
        spread_2_total_pnl = spread_2_pnl + spread_2_realized_pnl
        total_pnl = atm_pnl + spread_1_pnl + spread_2_total_pnl

        # Calculate hedge P&L if hedge was bought (for stop-loss check)
        hedge_pnl_at_current = 0
        if hedge_bought and hedge_exited:
            # Hedge was closed by its own stop-loss; freeze the realized P&L.
            hedge_pnl_at_current = hedge_exit_pnl or 0.0
            total_pnl_with_hedge = total_pnl + hedge_pnl_at_current
        elif hedge_bought and hedge_key:
            hedge_current_price = _get_option_price(option_data, hedge_key, target_timestamp)
            if hedge_current_price is not None:
                hedge_pnl_at_current = (hedge_current_price - hedge_entry_price) * total_quantity * hedge_multiplier
                total_pnl_with_hedge = total_pnl + hedge_pnl_at_current
            else:
                total_pnl_with_hedge = total_pnl
        else:
            total_pnl_with_hedge = total_pnl

        # Whole-basket trailing profit: armed from entry, unlike the ATM
        # trail which waits for the short legs to stop out. Once cumulative
        # day P&L peaks past the threshold, a floor ratchets up in step
        # increments; a breach exits the whole basket at the observed mark.
        if not exit_triggered and basket_profit_step > 0:
            cumulative_pnl = realized_pnl + total_pnl_with_hedge
            basket_max_pnl = max(basket_max_pnl, cumulative_pnl)
            if basket_max_pnl >= basket_profit_threshold:
                new_locked = (
                    ((basket_max_pnl - basket_profit_threshold) // basket_profit_step)
                    * basket_profit_step
                    + basket_profit_threshold
                )
                if basket_locked_profit is None or new_locked > basket_locked_profit:
                    basket_locked_profit = new_locked
            if basket_locked_profit is not None and cumulative_pnl < basket_locked_profit:
                _exit_all_legs(
                    time,
                    target_timestamp,
                    target_timestamp,
                    current_prices,
                    f"Basket trailing profit: observed {cumulative_pnl:.2f} "
                    f"< locked {basket_locked_profit:.2f}",
                    "ATM",
                )
                if _arm_reentry_watch(time, target_timestamp):
                    continue
                break

        # Fixed profit target: exit the whole basket once cumulative day
        # P&L (incl. hedge and realized reversal P&L) reaches the lowest
        # configured max_profit / daily_max_profit limit.
        if profit_target is not None:
            day_pnl = realized_pnl + total_pnl_with_hedge
            if day_pnl >= profit_target[0]:
                _exit_all_legs(
                    time,
                    target_timestamp,
                    target_timestamp,
                    current_prices,
                    f"{profit_target[1]} reached: observed {day_pnl:.2f} "
                    f">= {profit_target[0]:.2f}",
                    "ATM",
                )
                if _arm_reentry_watch(time, target_timestamp):
                    continue
                break

        # Hedge stop-loss is evaluated in the 15-minute scan above, mirroring
        # the live broker-side STOPLOSS_LIMIT order. The three main legs keep
        # running after the hedge alone is stopped out.

        # Hedging: at 11:00, if still unhedged and P&L is below the live
        # hedge_trigger_loss threshold, buy the opposite-side hedge contract.
        if hedge_enabled and not hedge_bought and time == "11:00" and total_pnl < hedge_trigger_loss:
            if _try_buy_hedge_at(
                time,
                target_timestamp,
                f"11:00 P&L {total_pnl:.2f} < {hedge_trigger_loss:.2f}, bought {hedge_multiplier}x {hedge_strike} {hedge_type}",
                total_pnl,
            ):
                hourly_pnl[time] = realized_pnl + total_pnl
                hourly_leg_pnl[time] = {
                    "ATM": atm_pnl,
                    "SPREAD_1": spread_1_pnl,
                    "SPREAD_2": spread_2_total_pnl,
                    "Total": realized_pnl + total_pnl,
                    "Hedge_Just_Bought": True,
                    "PE_Just_Bought": (hedge_type == "PE")
                }
                continue  # Skip spread adjustment for 11:00

        # Opposite-side reversal (live SN monitor): at the loss threshold
        # with the day's low broken, close and re-enter the other side
        # instead of booking the loss. Checked before the hard stop, which
        # retries the reversal once more before exiting.
        can_reverse = (
            reversal_enabled
            and reversal_count < max_reversals
            and (day_low_broken or not reversal_require_day_low)
        )
        if can_reverse and total_pnl_with_hedge <= reversal_loss_threshold:
            if _attempt_reversal(time, target_timestamp, total_pnl_with_hedge):
                hourly_pnl[time] = realized_pnl
                hourly_leg_pnl[time] = {
                    "Total": realized_pnl,
                    "Status": "REVERSED",
                }
                continue

        # HARD STOP-LOSS CHECK - Exit immediately if loss exceeds threshold
        # Use total P&L including hedge for accurate stop-loss trigger
        if not exit_triggered and total_pnl_with_hedge < -stop_loss_threshold:
            if can_reverse and _attempt_reversal(time, target_timestamp, total_pnl_with_hedge):
                hourly_pnl[time] = realized_pnl
                hourly_leg_pnl[time] = {
                    "Total": realized_pnl,
                    "Status": "REVERSED",
                }
                continue
            exit_triggered = True
            exit_time = time
            exit_reason = f"Stop-loss triggered: Loss {total_pnl_with_hedge:.2f} < -{stop_loss_threshold}"
            hourly_pnl[time] = realized_pnl + total_pnl_with_hedge
            hourly_leg_pnl[time] = {
                "ATM": atm_pnl,
                "SPREAD_1": spread_1_pnl,
                "SPREAD_2": spread_2_total_pnl,
                "Total": realized_pnl + total_pnl_with_hedge,
                "Hedge_PNL": hedge_pnl_at_current if hedge_bought else 0,
                "Status": "STOP_LOSS_EXIT"
            }
            spread_adjustments.append({
                "time": time,
                "type": "STOP_LOSS",
                "reason": exit_reason,
                "pnl_at_exit": total_pnl_with_hedge
            })

            # Hedge lives independently after a stop-loss exit (live parity):
            # buy it when missing and total P&L is negative, then keep
            # marking it until its own stop or 15:10 instead of closing it.
            hedge_only_main_pnl = realized_pnl + total_pnl
            # Skip the hedge when the day P&L already breaches the hedge-only
            # day-loss cap — buying it would just be squared on the next scan.
            hedge_within_cap = (
                hedge_day_stop_loss <= 0
                or hedge_only_main_pnl >= -hedge_day_stop_loss
            )
            if (
                hedge_enabled
                and not hedge_bought
                and total_pnl_with_hedge < 0
                and hedge_within_cap
            ):
                _try_buy_hedge_at(
                    time,
                    target_timestamp,
                    f"Stop-loss exit negative P&L {total_pnl_with_hedge:.2f}",
                    total_pnl_with_hedge,
                )
            hedge_only_active = (hedge_bought or hedge_pending) and not hedge_exited
            break  # Main legs done; hedge-only scan runs after the loop

        # For hours 12, 13, 14, calculate P&L for main 3 legs only if hedge was bought
        if hedge_bought and not hedge_exited and time in ["12:00", "13:00", "14:00"]:
            main_only_pnl = atm_pnl + spread_1_pnl + spread_2_total_pnl
            hourly_pnl[time] = realized_pnl + main_only_pnl
            hourly_leg_pnl[time] = {
                "ATM": atm_pnl,
                "SPREAD_1": spread_1_pnl,
                "SPREAD_2": spread_2_total_pnl,
                "Total": realized_pnl + main_only_pnl,
                "Hedge_Excluded": True,
                "PE_Excluded": (hedge_type == "PE")
            }
            continue

        # Dynamic spread adjustment check (only in 3-leg mode and skip if the
        # Spread 2 leg was exited)
        if (
            spread_2_enabled
            and not exit_triggered
            and not leg_2_exited
            and total_pnl < -loss_threshold
            and not (hedge_bought and hedge_buy_time == time)
        ):
            new_spread_2 = current_spread_2 + adj_step
            # Exit check: CE reaches <= strike_1, PE reaches >= strike_1
            is_exit_met = (new_spread_2 <= strike_1) if chosen_side == "CE" else (new_spread_2 >= strike_1)

            if is_exit_met:
                exit_triggered = True
                exit_time = time
                op_symbol = "<=" if chosen_side == "CE" else ">="
                exit_reason = f"Spread 2 ({new_spread_2}) {op_symbol} Spread 1 ({strike_1})"

                # Include hedge P&L in exit P&L if hedge was bought
                exit_pnl = total_pnl_with_hedge if hedge_bought else total_pnl

                hourly_pnl[time] = realized_pnl + exit_pnl
                hourly_leg_pnl[time] = {
                    "ATM": atm_pnl,
                    "SPREAD_1": spread_1_pnl,
                    "SPREAD_2": spread_2_total_pnl,
                    "Total": realized_pnl + exit_pnl,
                    "Hedge_PNL": hedge_pnl_at_current if hedge_bought else 0,
                    "Status": "EXITED"
                }
                spread_adjustments.append({
                    "time": time,
                    "old_spread_2": current_spread_2,
                    "new_spread_2": new_spread_2,
                    "reason": "Exit condition triggered",
                    "pnl_at_adjustment": exit_pnl
                })
                break
            else:
                old_spread_2 = current_spread_2
                old_entry_price = entry_prices.get("SPREAD_2")
                # Market price at which the old short leg is bought back.
                old_exit_price = current_prices["SPREAD_2"]
                realized_pnl = (
                    (old_entry_price - old_exit_price) * total_quantity
                    if old_entry_price is not None else 0.0
                )
                current_spread_2 = new_spread_2

                # Update the spread 2 leg key
                new_strike_2_key = f"{current_spread_2}_{opt_type}"
                new_entry_price = _get_option_price(option_data, new_strike_2_key, target_timestamp)

                spread_adjustments.append({
                    "time": time,
                    "old_spread_2": old_spread_2,
                    "new_spread_2": current_spread_2,
                    "old_entry_price": old_entry_price,
                    "old_exit_price": old_exit_price,
                    "realized_pnl": realized_pnl,
                    "new_entry_price": new_entry_price,
                    "reason": f"Loss threshold exceeded ({total_pnl:.2f} < -{loss_threshold})",
                    "pnl_at_adjustment": total_pnl
                })

                if new_entry_price is not None:
                    # Carry the realized P&L forward instead of silently
                    # dropping it when the entry price is rebased.
                    spread_2_realized_pnl += realized_pnl
                    entry_prices["SPREAD_2"] = new_entry_price
                    strike_2_key = new_strike_2_key
                    # Roll the broker SL trigger onto the new Spread 2 leg.
                    if "LEG_2" in broker_sl_triggers:
                        _l2_budget = (
                            broker_sl_budget * sl_weights["LEG_2"] / sl_weight_total
                        )
                        broker_sl_triggers["LEG_2"] = (
                            new_entry_price + _l2_budget / total_quantity
                        )

                    # The new leg starts flat at the adjustment price.
                    spread_2_pnl = 0.0
                    spread_2_total_pnl = spread_2_realized_pnl
                    total_pnl = atm_pnl + spread_1_pnl + spread_2_total_pnl
                    total_pnl_with_hedge = total_pnl + hedge_pnl_at_current

        # Use total P&L including hedge for recording if hedge was bought
        record_pnl = realized_pnl + (total_pnl_with_hedge if hedge_bought else total_pnl)

        hourly_pnl[time] = record_pnl
        hourly_leg_pnl[time] = {
            "ATM": atm_pnl,
            "SPREAD_1": spread_1_pnl,
            "SPREAD_2": spread_2_total_pnl,
            "Total": record_pnl,
            "Hedge_PNL": hedge_pnl_at_current if hedge_bought else 0
        }

    # Hedge-only tracking after a stop-loss exit: the hedge leg stays open
    # and is monitored on the same scan grid until its own stop-loss or the
    # 15:10 close (live parity).
    if hedge_only_active:
        exit_ts = None
        for timestamp in spot_data.keys():
            if exit_time in timestamp:
                exit_ts = timestamp
                break
        if exit_ts is None:
            exit_ts = _find_closest_option_timestamp(
                spot_data, f"{date_str}T{exit_time}"
            )
        if exit_ts is None:
            # No timestamp resolved: skip the SL scan, still mark the close.
            exit_ts = max(scan_timestamps)
        last_ts = max(spot_data.keys())
        for scan_ts in scan_timestamps:
            if scan_ts <= exit_ts or scan_ts > last_ts:
                continue
            # Pending hedge after the stop-loss exit can still fill once the
            # spot breaks the day's extreme (live parity).
            if (
                hedge_pending
                and not hedge_bought
                and hedge_within_cap
                and _hedge_extreme_ok(scan_ts)
            ):
                if _buy_hedge_at(
                    scan_ts[-5:],
                    scan_ts,
                    hedge_pending_reason or "pending hedge trigger",
                    hedge_only_main_pnl,
                ):
                    hedge_pending = False
                    hedge_pending_reason = None
            if not hedge_bought:
                continue
            scan_hedge_price = _get_option_price(option_data, hedge_key, scan_ts)
            if scan_hedge_price is None:
                continue
            scan_hedge_pnl = (
                (scan_hedge_price - hedge_entry_price)
                * total_quantity
                * hedge_multiplier
            )
            # Fill monitoring-time P&L columns with the hedge-only mark.
            hhmm = scan_ts[-5:]
            if hhmm in monitoring_times:
                hourly_pnl[hhmm] = hedge_only_main_pnl + scan_hedge_pnl
                hourly_leg_pnl[hhmm] = {
                    "Hedge_PNL": scan_hedge_pnl,
                    "Total": hedge_only_main_pnl + scan_hedge_pnl,
                    "Status": "HEDGE_ONLY",
                }
            # Exit thresholds on the declining hedge: the broker-side SL
            # (fills at the trigger price) and the hedge-only day-loss cap
            # (software exit at the scan mark). Whichever threshold price is
            # higher is hit first intrabar and binds.
            day_cap_trigger = None
            if hedge_day_stop_loss > 0:
                _hedge_qty = total_quantity * hedge_multiplier
                if _hedge_qty > 0:
                    day_cap_trigger = hedge_entry_price - (
                        hedge_day_stop_loss + hedge_only_main_pnl
                    ) / _hedge_qty
            if hedge_trigger_price is not None and (
                day_cap_trigger is None or hedge_trigger_price >= day_cap_trigger
            ):
                binding_kind, binding_price = "sl", hedge_trigger_price
            elif day_cap_trigger is not None:
                binding_kind, binding_price = "cap", day_cap_trigger
            else:
                binding_kind = binding_price = None
            if binding_price is not None and scan_hedge_price <= binding_price:
                hedge_exited = True
                hedge_exit_time = hhmm
                observed_hedge_pnl = scan_hedge_pnl
                if binding_kind == "sl":
                    hedge_exit_price = hedge_trigger_price
                    hedge_exit_pnl = (
                        (hedge_exit_price - hedge_entry_price)
                        * total_quantity
                        * hedge_multiplier
                    )
                    hedge_exit_reason = (
                        f"Hedge ({hedge_strike} {hedge_type}) broker SL triggered: "
                        f"mark {scan_hedge_price:.2f} <= trigger {hedge_trigger_price:.2f} "
                        f"(limit {-hedge_stop_loss_limit:.2f})"
                    )
                    spread_adjustments.append({
                        "time": hedge_exit_time,
                        "type": "HEDGE_EXIT",
                        "hedge_type": hedge_type,
                        "hedge_strike": hedge_strike,
                        "reason": hedge_exit_reason,
                        "pnl_at_exit": hedge_exit_pnl,
                        "exit_price": hedge_exit_price,
                        "trigger_price": hedge_trigger_price,
                        "stop_limit": -hedge_stop_loss_limit,
                        "observed_pnl": observed_hedge_pnl,
                    })
                else:
                    # Software cap: live detects it on the next ~5-min check,
                    # so fill at the cap threshold price rather than gapping
                    # to the 15-min scan mark.
                    hedge_exit_price = binding_price
                    hedge_exit_pnl = (
                        (hedge_exit_price - hedge_entry_price)
                        * total_quantity
                        * hedge_multiplier
                    )
                    hedge_exit_reason = (
                        f"Day-loss cap {-hedge_day_stop_loss:.2f} hit: "
                        f"hedge-only P&L {hedge_only_main_pnl + hedge_exit_pnl:.2f} "
                        f"(incl. hedge {hedge_exit_pnl:.2f})"
                    )
                    spread_adjustments.append({
                        "time": hedge_exit_time,
                        "type": "HEDGE_EXIT",
                        "hedge_type": hedge_type,
                        "hedge_strike": hedge_strike,
                        "reason": hedge_exit_reason,
                        "pnl_at_exit": hedge_exit_pnl,
                        "exit_price": hedge_exit_price,
                        "stop_limit": -hedge_day_stop_loss,
                        "observed_pnl": observed_hedge_pnl,
                    })
                break
        else:
            # No SL hit: the hedge is squared at the 15:10 mark.
            close_ts = None
            for timestamp in spot_data.keys():
                if "15:10" in timestamp:
                    close_ts = timestamp
                    break
            if close_ts is None:
                close_ts = _find_closest_option_timestamp(
                    spot_data, f"{date_str}T15:10"
                )
            close_price = (
                _get_option_price(option_data, hedge_key, close_ts)
                if close_ts and hedge_bought else None
            )
            if close_price is not None and hedge_entry_price is not None:
                hedge_exit_time = "15:10"
                hedge_exit_price = close_price
                hedge_exit_pnl = (
                    (close_price - hedge_entry_price)
                    * total_quantity
                    * hedge_multiplier
                )
                hedge_exit_reason = "Hedge held to 15:10 market close"

    # Final exit P&L
    if exit_triggered:
        final_time = exit_time
        if hedge_only_active:
            final_pnl = hedge_only_main_pnl + (hedge_exit_pnl or 0.0)
        else:
            final_pnl = hourly_pnl.get(exit_time)
    else:
        final_pnl = hourly_pnl.get("15:10")
        final_time = "15:10"

    # Calculate hedge P&L if hedge was bought
    hedge_pnl = 0
    if hedge_bought and hedge_exit_pnl is not None:
        # Hedge closed intraday (own stop) or at the 15:10 hedge-only close;
        # use the realized value.
        hedge_pnl = hedge_exit_pnl
        if final_pnl is None:
            final_pnl = hedge_pnl
    elif hedge_bought and hedge_key:
        # Always exit hedge at the same time as main trade
        final_timestamp = None
        for timestamp in spot_data.keys():
            if final_time in timestamp:
                final_timestamp = timestamp
                break

        if not final_timestamp:
            final_timestamp = _find_closest_option_timestamp(spot_data, f"{date_str}T{final_time}")

        if not final_timestamp:
            final_timestamp = f"{date_str}T{final_time}"

        hedge_exit_price = _get_option_price(option_data, hedge_key, final_timestamp)
        if hedge_exit_price is not None:
            hedge_pnl = (hedge_exit_price - hedge_entry_price) * total_quantity * hedge_multiplier

        # Note: hourly_pnl at exit_time (both 15:10 normal exit and stop-loss / hard exit)
        # already includes total_pnl_with_hedge. Do NOT add hedge_pnl again to final_pnl.
        if final_pnl is None:
            final_pnl = hedge_pnl

    # Close out the last open segment (position ran to the close or exited
    # via a non-basket path such as the hard stop / spread-2 condition).
    # final_pnl is cumulative day P&L, so the segment P&L falls out of the
    # start_realized_pnl baseline recorded at entry.
    if current_segment is not None:
        _close_segment(
            final_time or "15:10",
            exit_reason or "Market close (15:10)",
            final_pnl if final_pnl is not None else current_segment["start_realized_pnl"],
        )

    # Final leg-level P&L snapshot for reporting (ATM / Spread 1 / Spread 2)
    final_leg_pnl = hourly_leg_pnl.get(final_time) or hourly_leg_pnl.get("15:10") or {}

    # Risk metrics
    valid_pnls = [pnl for pnl in hourly_pnl.values() if pnl is not None and isinstance(pnl, (int, float))]
    if valid_pnls:
        max_hourly_profit = max(valid_pnls)
        max_hourly_loss = min(valid_pnls)
        lowest_mtm = min(valid_pnls)
        highest_mtm = max(valid_pnls)
        max_intraday_drawdown = min(valid_pnls)
        max_profit_time = [t for t, pnl in hourly_pnl.items() if pnl == max_hourly_profit][0] if max_hourly_profit in hourly_pnl.values() else "N/A"
        max_loss_time = [t for t, pnl in hourly_pnl.items() if pnl == max_hourly_loss][0] if max_hourly_loss in hourly_pnl.values() else "N/A"
    else:
        max_hourly_profit = None
        max_hourly_loss = None
        lowest_mtm = None
        highest_mtm = None
        max_intraday_drawdown = None
        max_profit_time = "N/A"
        max_loss_time = "N/A"

    spread_adjustment_details = [
        adj for adj in spread_adjustments
        if adj.get("old_spread_2") is not None and adj.get("new_spread_2") is not None
    ]

    return {
        "status": "success",
        "date": date_str,
        "instrument": instrument_name,
        "side": chosen_side,
        "entry_time": ENTRY_TIME,
        "final_time": final_time,
        "spot_915_open": spot_915_open,
        "spot_930": spot_930,
        "atm_strike": atm_strike,
        "strike_1": strike_1,
        "strike_2": strike_2,
        "spread_2_enabled": spread_2_enabled,
        "entry_prices": entry_prices,
        "hourly_pnl": hourly_pnl,
        "hourly_leg_pnl": hourly_leg_pnl,
        "final_leg_pnl": final_leg_pnl,
        "final_spread_2": current_spread_2 if spread_2_enabled else None,
        "final_pnl": final_pnl,
        "max_hourly_profit": max_hourly_profit,
        "max_hourly_loss": max_hourly_loss,
        "lowest_mtm": lowest_mtm,
        "highest_mtm": highest_mtm,
        "max_intraday_drawdown": max_intraday_drawdown,
        "max_profit_time": max_profit_time,
        "max_loss_time": max_loss_time,
        "lots": lots,
        "lot_size": lot_size,
        "total_quantity": total_quantity,
        "spread_adjustments": spread_adjustments,
        "exit_triggered": exit_triggered,
        "exit_time": exit_time,
        "exit_reason": exit_reason,
        "leg_1_exited": leg_1_exited,
        "leg_1_exit_time": leg_1_exit_time,
        "leg_1_exit_pnl": leg_1_exit_pnl,
        "leg_1_exit_reason": leg_1_exit_reason,
        "leg_2_exited": leg_2_exited,
        "leg_2_exit_time": leg_2_exit_time,
        "leg_2_exit_pnl": leg_2_exit_pnl,
        "leg_2_exit_reason": leg_2_exit_reason,
        "atm_exited": atm_exited,
        "atm_exit_time": atm_exit_time,
        "atm_exit_pnl": atm_exit_pnl,
        "atm_exit_reason": atm_exit_reason,
        "atm_max_pnl": atm_max_pnl,
        "atm_locked_profit": atm_locked_profit,
        "basket_max_pnl": basket_max_pnl,
        "basket_locked_profit": basket_locked_profit,
        "hedge_bought": hedge_bought,
        "hedge_type": hedge_type,
        "hedge_strike": hedge_strike,
        "hedge_entry_price": hedge_entry_price,
        "hedge_buy_time": hedge_buy_time,
        "hedge_trigger_reason": hedge_trigger_reason,
        "hedge_multiplier": hedge_multiplier,
        "hedge_pnl": hedge_pnl,
        "hedge_exited": hedge_exited,
        "hedge_exit_time": hedge_exit_time,
        "hedge_exit_price": hedge_exit_price,
        "hedge_exit_pnl": hedge_exit_pnl,
        "hedge_exit_reason": hedge_exit_reason,
        "hedge_sl_trigger_price": hedge_trigger_price,
        "spread_adjustments_detail": spread_adjustment_details,
        "pe_bought": hedge_bought if hedge_type == "PE" else False,
        "pe_strike": hedge_strike if hedge_type == "PE" else None,
        "pe_entry_price": hedge_entry_price if hedge_type == "PE" else None,
        "pe_pnl": hedge_pnl if hedge_type == "PE" else 0,
        "reversed": reversed,
        "reversal_count": reversal_count,
        "reversal_time": reversal_time,
        "reversal_reason": reversal_reason,
        "reentered": reentered,
        "reentry_count": reentry_count,
        "reentry_time": reentry_time,
        "reentry_reason": reentry_reason,
        "reentry_level": reentry_level,
        "trade_segments": trade_segments,
        "realized_pnl": realized_pnl,
    }


# ============================================================
# ANALYSIS AND REPORTING
# ============================================================

def calculate_30day_summary(daily_results: List[Dict]) -> Dict[str, Any]:
    """Calculates 30-day summary statistics."""
    valid_results = [r for r in daily_results if r["status"] == "success"]
    
    if not valid_results:
        return {}
    
    final_pnls = [r["final_pnl"] for r in valid_results if r["final_pnl"] is not None]
    
    if not final_pnls:
        return {}
    
    total_pnl = sum(final_pnls)
    avg_daily_pnl = total_pnl / len(final_pnls)
    median_daily_pnl = sorted(final_pnls)[len(final_pnls) // 2]
    
    profitable_days = sum(1 for pnl in final_pnls if pnl > 0)
    losing_days = sum(1 for pnl in final_pnls if pnl < 0)
    win_rate = (profitable_days / len(final_pnls)) * 100 if final_pnls else 0
    
    max_single_day_profit = max(final_pnls)
    max_single_day_loss = min(final_pnls)
    
    # Calculate max drawdown
    cumulative_pnl = 0
    peak = 0
    max_drawdown = 0
    for pnl in final_pnls:
        cumulative_pnl += pnl
        if cumulative_pnl > peak:
            peak = cumulative_pnl
        drawdown = peak - cumulative_pnl
        if drawdown > max_drawdown:
            max_drawdown = drawdown
    
    gross_profit = sum(pnl for pnl in final_pnls if pnl > 0)
    gross_loss = abs(sum(pnl for pnl in final_pnls if pnl < 0))
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else 0
    
    avg_winning_day = gross_profit / profitable_days if profitable_days > 0 else 0
    avg_losing_day = gross_loss / losing_days if losing_days > 0 else 0
    
    # Calculate consecutive wins/losses
    consecutive_wins = 0
    consecutive_losses = 0
    current_streak = 0
    current_type = None
    
    for pnl in final_pnls:
        if pnl > 0:
            if current_type == "win":
                current_streak += 1
            else:
                current_streak = 1
                current_type = "win"
            consecutive_wins = max(consecutive_wins, current_streak)
        elif pnl < 0:
            if current_type == "loss":
                current_streak += 1
            else:
                current_streak = 1
                current_type = "loss"
            consecutive_losses = max(consecutive_losses, current_streak)
        else:
            current_type = None
            current_streak = 0
    
    return {
        "total_pnl": total_pnl,
        "avg_daily_pnl": avg_daily_pnl,
        "median_daily_pnl": median_daily_pnl,
        "profitable_days": profitable_days,
        "losing_days": losing_days,
        "win_rate": win_rate,
        "max_single_day_profit": max_single_day_profit,
        "max_single_day_loss": max_single_day_loss,
        "max_drawdown": max_drawdown,
        "profit_factor": profit_factor,
        "avg_winning_day": avg_winning_day,
        "avg_losing_day": avg_losing_day,
        "consecutive_wins": consecutive_wins,
        "consecutive_losses": consecutive_losses,
        "total_days": len(final_pnls)
    }


def calculate_hourly_performance(all_daily_results: List[Dict]) -> Dict[str, Dict[str, Any]]:
    """Calculates hourly performance statistics across all days."""
    hourly_stats = {time: {} for time in MONITORING_TIMES}
    
    for time in MONITORING_TIMES:
        pnls = []
        for day_result in all_daily_results:
            if day_result["status"] == "success" and time in day_result["hourly_pnl"]:
                pnl = day_result["hourly_pnl"][time]
                if pnl is not None:
                    pnls.append(pnl)
        
        if pnls:
            hourly_stats[time] = {
                "average_pnl": sum(pnls) / len(pnls),
                "median_pnl": sorted(pnls)[len(pnls) // 2],
                "profitable_pct": (sum(1 for pnl in pnls if pnl > 0) / len(pnls)) * 100,
                "losing_pct": (sum(1 for pnl in pnls if pnl < 0) / len(pnls)) * 100,
                "best_pnl": max(pnls),
                "worst_pnl": min(pnls),
                "count": len(pnls)
            }
        else:
            hourly_stats[time] = {
                "average_pnl": None,
                "median_pnl": None,
                "profitable_pct": None,
                "losing_pct": None,
                "best_pnl": None,
                "worst_pnl": None,
                "count": 0
            }
    
    return hourly_stats


def print_daily_table(daily_results: List[Dict], instrument_name: str):
    """Prints the daily results table."""
    header = (
        f"{'Date':<12} | {'Side':<8} | {'ATM':<8} | {'Entry Prices':<46} | "
        + " | ".join(f"{t:<10}" for t in MONITORING_TIMES)
    )
    width = max(len(header), 185)
    print(f"\n{'='*width}")
    print(f"                    {instrument_name} DAILY RESULTS TABLE")
    print(f"{'='*width}")
    print(header)
    print(f"{'-'*width}")
    
    for result in daily_results:
        if result.get("status") != "success" or not isinstance(result, dict):
            date_str = result.get("date", "N/A") if isinstance(result, dict) else "N/A"
            print(f"{date_str:<12} | {'N/A':<8} | {'N/A':<8} | DATA UNAVAILABLE")
            continue
        
        side = result.get("side", "CE")
        atm_p = result['entry_prices'].get('ATM', result['entry_prices'].get(f'ATM_{side}', 0.0))
        s1_p = result['entry_prices'].get('SPREAD_1', result['entry_prices'].get(f'ATM_1000_{side}', 0.0))
        s2_p = result['entry_prices'].get('SPREAD_2', result['entry_prices'].get(f'ATM_1500_{side}', 0.0))
        s2_str = f"{s2_p:.2f}" if result.get("spread_2_enabled", True) else "OFF"
        entry_str = f"ATM({side}):{atm_p:.2f}, S1:{s1_p:.2f}, S2:{s2_str}"
        
        hourly_strs = []
        for time in MONITORING_TIMES:
            pnl = result["hourly_pnl"].get(time)
            if pnl is not None:
                hourly_strs.append(f"{pnl:+.2f}")
            else:
                hourly_strs.append("N/A")
        
        print(f"{result['date']:<12} | {side:<8} | {result['atm_strike']:<8} | {entry_str:<46} | " + " | ".join(f"{s:<10}" for s in hourly_strs))
    
    print(f"{'='*width}\n")


def print_leg_pnl_table(daily_results: List[Dict], instrument_name: str):
    """Prints the leg-wise P&L table."""
    print(f"\n{'='*110}")
    print(f"                    {instrument_name} LEG-WISE P&L TABLE")
    print(f"{'='*110}")
    print(f"{'Date':<12} | {'Side':<6} | {'ATM Long P&L':<14} | {'Short S1 P&L':<14} | {'Short S2 P&L':<14} | {'Hedge P&L':<12} | {'Total P&L':<12}")
    print(f"{'-'*110}")
    
    for result in daily_results:
        if result.get("status") != "success":
            continue
        
        side = result.get("side", "CE")
        # Use exit time or 15:10
        exit_t = result.get("exit_time") or "15:10"
        final_leg_pnl = result.get("hourly_leg_pnl", {}).get(exit_t, {})
        if not final_leg_pnl:
            final_leg_pnl = result.get("hourly_leg_pnl", {}).get("15:10", {})
        
        atm_pnl = final_leg_pnl.get("ATM", final_leg_pnl.get("ATM_CE"))
        pnl_1 = final_leg_pnl.get("SPREAD_1", final_leg_pnl.get("ATM_1000_CE"))
        pnl_2 = final_leg_pnl.get("SPREAD_2", final_leg_pnl.get("ATM_1500_CE"))
        hedge_pnl = result.get("hedge_pnl", result.get("pe_pnl", 0))
        total = result.get("final_pnl")
        
        atm_str = f"{atm_pnl:+14.2f}" if atm_pnl is not None else f"{'N/A':<14}"
        pnl_1_str = f"{pnl_1:+14.2f}" if pnl_1 is not None else f"{'N/A':<14}"
        if result.get("spread_2_enabled", True):
            pnl_2_str = f"{pnl_2:+14.2f}" if pnl_2 is not None else f"{'N/A':<14}"
        else:
            pnl_2_str = f"{'OFF':<14}"
        hedge_str = f"{hedge_pnl:+12.2f}" if hedge_pnl is not None else f"{'N/A':<12}"
        total_str = f"{total:+12.2f}" if total is not None else f"{'N/A':<12}"
        
        print(f"{result['date']:<12} | {side:<6} | {atm_str} | {pnl_1_str} | {pnl_2_str} | {hedge_str} | {total_str}")
    
    print(f"{'='*110}\n")


def print_hourly_risk_analysis(daily_results: List[Dict], instrument_name: str):
    """Prints hourly risk analysis for each day."""
    print(f"\n{'='*140}")
    print(f"                    {instrument_name} HOURLY RISK ANALYSIS")
    print(f"{'='*140}")
    print(f"{'Date':<12} | {'Max Hourly Profit':<18} | {'Max Hourly Loss':<16} | {'Lowest MTM':<14} | {'Highest MTM':<15} | {'Final P&L':<12} | {'Max Drawdown':<14} | {'Max Profit Time':<16} | {'Max Loss Time':<15}")
    print(f"{'-'*140}")
    
    for result in daily_results:
        if result["status"] != "success":
            continue
        
        print(f"{result['date']:<12} | ", end="")
        print(f"{result['max_hourly_profit']:+18.2f} | " if result['max_hourly_profit'] is not None else f"{'N/A':<18} | ", end="")
        print(f"{result['max_hourly_loss']:+16.2f} | " if result['max_hourly_loss'] is not None else f"{'N/A':<16} | ", end="")
        print(f"{result['lowest_mtm']:+14.2f} | " if result['lowest_mtm'] is not None else f"{'N/A':<14} | ", end="")
        print(f"{result['highest_mtm']:+15.2f} | " if result['highest_mtm'] is not None else f"{'N/A':<15} | ", end="")
        print(f"{result['final_pnl']:+12.2f} | " if result['final_pnl'] is not None else f"{'N/A':<12} | ", end="")
        print(f"{result['max_intraday_drawdown']:+14.2f} | " if result['max_intraday_drawdown'] is not None else f"{'N/A':<14} | ", end="")
        print(f"{result['max_profit_time']:<16} | {result['max_loss_time']:<15}")
    
    print(f"{'='*140}\n")


def print_30day_summary(summary: Dict[str, Any], instrument_name: str):
    """Prints the 30-day summary statistics."""
    print(f"\n{'='*80}")
    print(f"                    {instrument_name} 30-DAY SUMMARY")
    print(f"{'='*80}")
    print(f"Total P&L              : Rs. {summary['total_pnl']:+,.2f}")
    print(f"Average Daily P&L      : Rs. {summary['avg_daily_pnl']:+,.2f}")
    print(f"Median Daily P&L       : Rs. {summary['median_daily_pnl']:+,.2f}")
    print(f"Profitable Days        : {summary['profitable_days']} ({summary['win_rate']:.1f}%)")
    print(f"Losing Days            : {summary['losing_days']}")
    print(f"Maximum Single-Day Profit : Rs. {summary['max_single_day_profit']:+,.2f}")
    print(f"Maximum Single-Day Loss  : Rs. {summary['max_single_day_loss']:+,.2f}")
    print(f"Maximum Drawdown       : Rs. {summary['max_drawdown']:+,.2f}")
    print(f"Profit Factor          : {summary['profit_factor']:.2f}")
    print(f"Average Winning Day    : Rs. {summary['avg_winning_day']:+,.2f}")
    print(f"Average Losing Day     : Rs. {summary['avg_losing_day']:+,.2f}")
    print(f"Consecutive Winning Days: {summary['consecutive_wins']}")
    print(f"Consecutive Losing Days : {summary['consecutive_losses']}")
    print(f"Total Days Analyzed    : {summary['total_days']}")
    print(f"{'='*80}\n")


def print_hourly_performance_summary(hourly_stats: Dict[str, Dict[str, Any]], instrument_name: str):
    """Prints hourly performance summary table."""
    print(f"\n{'='*120}")
    print(f"                    {instrument_name} HOURLY PERFORMANCE SUMMARY")
    print(f"{'='*120}")
    print(f"{'Time':<8} | {'Average P&L':<14} | {'Median P&L':<12} | {'Profitable %':<14} | {'Losing %':<10} | {'Best P&L':<12} | {'Worst P&L':<12}")
    print(f"{'-'*120}")
    
    for time in MONITORING_TIMES:
        stats = hourly_stats[time]
        if stats["count"] > 0:
            print(f"{time:<8} | {stats['average_pnl']:+14.2f} | {stats['median_pnl']:+12.2f} | {stats['profitable_pct']:>13.1f}% | {stats['losing_pct']:>9.1f}% | {stats['best_pnl']:+12.2f} | {stats['worst_pnl']:+12.2f}")
        else:
            print(f"{time:<8} | {'N/A':<14} | {'N/A':<12} | {'N/A':<14} | {'N/A':<10} | {'N/A':<12} | {'N/A':<12}")
    
    print(f"{'='*120}\n")


def print_spread_adjustments(daily_results: List[Dict], instrument_name: str):
    """Prints spread adjustment and hedging details for days with adjustments."""
    print(f"\n{'='*100}")
    print(f"                    {instrument_name} SPREAD ADJUSTMENT & HEDGING DETAILS")
    print(f"{'='*100}")
    
    adjustment_days = [r for r in daily_results if r.get("status") == "success" and r.get("spread_adjustments")]
    
    if not adjustment_days:
        print("No spread adjustments or hedging occurred during the backtest period.")
        print(f"{'='*100}\n")
        return
    
    for result in adjustment_days:
        side = result.get("side", "CE")
        print(f"\nDate: {result['date']} | Side: {side} | ATM Strike: {result['atm_strike']}")
        print(f"{'-'*80}")
        for adj in result['spread_adjustments']:
            adj_type = adj.get('type', '')
            if 'HEDGE' in adj_type and 'FAILED' not in adj_type and adj_type != 'HEDGE_EXIT':
                h_type = adj.get('hedge_type', 'PE' if 'PE' in adj_type else 'CE')
                h_strike = adj.get('hedge_strike', adj.get('pe_strike'))
                h_entry = adj.get('hedge_entry_price', adj.get('pe_entry_price', 0.0))
                h_mult = adj.get('hedge_multiplier', 1)
                print(f"  🛡️ {h_type} HEDGE AT {adj['time']}")
                print(f"  {h_type} Strike: {h_strike}")
                print(f"  {h_type} Entry Price: {h_entry:.2f}")
                print(f"  {h_type} Multiplier: {h_mult}x")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_hedge', 0)
                print(f"  P&L at hedge: Rs.{pnl_value:+,.2f}")
            elif 'FAILED' in adj_type:
                h_type = adj.get('hedge_type', 'PE' if 'PE' in adj_type else 'CE')
                h_strike = adj.get('hedge_strike', adj.get('pe_strike'))
                print(f"  ❌ {h_type} HEDGE FAILED AT {adj['time']}")
                print(f"  {h_type} Strike: {h_strike}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_attempt', 0)
                print(f"  P&L at attempt: Rs.{pnl_value:+,.2f}")
            elif 'STOP_LOSS' in adj_type:
                print(f"  🚨 STOP-LOSS EXIT AT {adj['time']}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_exit', 0)
                print(f"  P&L at exit: Rs.{pnl_value:+,.2f}")
            elif adj_type == 'ATM_TRAILING_EXIT':
                print(f"  ✂️ ATM TRAILING-PROFIT EXIT AT {adj['time']}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_exit', 0)
                print(f"  Locked P&L: Rs.{pnl_value:+,.2f}")
            elif adj_type == 'HEDGE_EXIT':
                h_type = adj.get('hedge_type', 'PE')
                h_strike = adj.get('hedge_strike')
                print(f"  ✂️ {h_type} HEDGE STOP-LOSS AT {adj['time']}")
                print(f"  {h_type} Strike: {h_strike}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_exit', 0)
                print(f"  Locked P&L: Rs.{pnl_value:+,.2f}")
            elif adj_type == 'LEG_1_EXIT' or adj_type == 'LEG_2_EXIT':
                leg_name = "LEG 1 (SPREAD 1)" if adj_type == 'LEG_1_EXIT' else "LEG 2 (SPREAD 2)"
                print(f"  ✂️ {leg_name} EXIT AT {adj['time']}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_exit', 0)
                print(f"  Locked P&L: Rs.{pnl_value:+,.2f}")
            elif adj_type == 'FULL_EXIT':
                print(f"  🚪 FULL EXIT AT {adj['time']}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_exit', 0)
                print(f"  P&L at exit: Rs.{pnl_value:+,.2f}")
            elif adj_type == 'REVERSAL':
                print(f"  🔁 REVERSAL AT {adj['time']}")
                print(f"  {adj.get('old_side')} → {adj.get('new_side')} "
                      f"(ATM {adj.get('new_atm')}, S1 {adj.get('new_strike_1')}, "
                      f"S2 {adj.get('new_strike_2')}, Hedge {adj.get('new_hedge')})")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_reversal', 0)
                print(f"  Realized P&L: Rs.{pnl_value:+,.2f}")
            elif adj.get('old_spread_2') is not None or adj.get('new_spread_2') is not None:
                print(f"  🔄 SPREAD ADJUSTMENT AT {adj['time']}")
                print(f"  Spread 2: {adj.get('old_spread_2')} → {adj.get('new_spread_2')}")
                print(f"  Reason: {adj['reason']}")
                pnl_value = adj.get('pnl_at_adjustment', adj.get('pnl_at_exit', 0))
                print(f"  P&L at adjustment: Rs.{pnl_value:+,.2f}")
            else:
                print(f"  📌 {adj_type or 'EVENT'} AT {adj['time']}")
                print(f"  Reason: {adj.get('reason', '')}")
                for key in ('pnl_at_adjustment', 'pnl_at_exit', 'pnl_at_reversal', 'pnl_at_hedge', 'pnl_at_attempt'):
                    if adj.get(key) is not None:
                        print(f"  P&L: Rs.{adj[key]:+,.2f}")
                        break
            print()
        
        # Add Hedge P&L if hedge was bought
        if result.get('hedge_bought') or result.get('pe_bought'):
            h_type = result.get('hedge_type', 'PE' if result.get('pe_bought') else 'CE')
            h_pnl = result.get('hedge_pnl', result.get('pe_pnl', 0))
            print(f"  📊 {h_type} Final P&L: Rs.{h_pnl:+,.2f}")
            print()
    
    print(f"{'='*100}\n")


def save_results_to_csv(daily_results: List[Dict], instrument_name: str, custom_date: Optional[datetime] = None, csv_stem: Optional[str] = None):
    """Saves detailed results to CSV.

    csv_stem overrides the output filename prefix (default
    ``backtest_3leg_{instrument_name}``). The per-row ``instrument`` column
    always comes from each result so mixed-instrument runs (SN combination)
    record the right instrument per day.
    """
    if custom_date:
        date_suffix = custom_date.strftime("%Y%m%d")
    else:
        date_suffix = datetime.now().strftime("%Y%m%d")

    stem = csv_stem or f"backtest_3leg_{instrument_name}"
    csv_file = DATA_ROOT / f"{stem}_{date_suffix}.csv"
    
    if not daily_results:
        return
    
    # P&L checkpoint columns come from the union of hourly_pnl keys actually
    # produced (SN uses a different pause window -> different checkpoints).
    pnl_times = sorted({
        t for r in daily_results
        for t in (r.get("hourly_pnl") or {}).keys()
        if isinstance(t, str)
    }) or list(MONITORING_TIMES)

    # Determine fieldnames from successful results
    fieldnames = [
        "date", "instrument", "side", "entry_time", "final_time",
        "spot_915_open", "spot_930", "atm_strike", "strike_1", "strike_2",
        "spread_2_enabled",
        "final_spread_2", "entry_atm", "entry_spread_1", "entry_spread_2",
        "leg_atm_pnl", "leg_spread_1_pnl", "leg_spread_2_pnl",
        *[f"pnl_{t.replace(':', '_')}" for t in pnl_times],
        "final_pnl", "max_hourly_profit", "max_hourly_loss", "lowest_mtm", "highest_mtm",
        "max_intraday_drawdown", "max_profit_time", "max_loss_time", "lots", "lot_size", "total_quantity",
        "spread_adjustments", "spread_adjustments_json", "exit_triggered", "exit_time", "exit_reason",
        "leg_1_exited", "leg_1_exit_time", "leg_1_exit_pnl", "leg_1_exit_reason",
        "leg_2_exited", "leg_2_exit_time", "leg_2_exit_pnl", "leg_2_exit_reason",
        "atm_exited", "atm_exit_time", "atm_exit_pnl", "atm_exit_reason",
        "atm_max_pnl", "atm_locked_profit",
        "hedge_bought", "hedge_type", "hedge_strike", "hedge_entry_price",
        "hedge_buy_time", "hedge_trigger_reason", "hedge_multiplier", "hedge_pnl",
        "hedge_exited", "hedge_exit_time", "hedge_exit_price", "hedge_exit_pnl",
        "hedge_exit_reason", "hedge_sl_trigger_price",
        "reversed", "reversal_count", "reversal_time", "reversal_reason",
        "segment_seq", "segment_kind", "segment_pnl",
        "realized_pnl"
    ]

    def _build_row(
        result: Dict[str, Any],
        seg: Optional[Dict[str, Any]] = None,
        with_day_stats: bool = True,
    ) -> Dict[str, Any]:
        """Builds one CSV row; ``seg`` overrides the trade fields with a
        per-segment (re-entry/reversal) record when the day had several.
        ``with_day_stats`` gates the cumulative day-level analytics columns
        (hourly P&L curve, MTM stats, adjustments) which are only written on
        the last segment row of a multi-trade day."""
        entry_p = seg["entry_prices"] if seg else result.get("entry_prices", {})
        side = (seg or {}).get("side") or result.get("side", "CE")
        seg_leg_mtm = (seg or {}).get("leg_pnl_at_close") or {}
        leg_pnl = (
            {
                "ATM": seg.get("atm_exit_pnl")
                if seg.get("atm_exit_pnl") is not None
                else seg_leg_mtm.get("ATM"),
                "SPREAD_1": seg.get("leg_1_exit_pnl")
                if seg.get("leg_1_exit_pnl") is not None
                else seg_leg_mtm.get("SPREAD_1"),
                "SPREAD_2": seg.get("leg_2_exit_pnl")
                if seg.get("leg_2_exit_pnl") is not None
                else seg_leg_mtm.get("SPREAD_2"),
            }
            if seg else (result.get("final_leg_pnl") or {})
        )
        spread2_on = seg["spread_2_enabled"] if seg else result.get("spread_2_enabled", True)
        row = {
            "date": result["date"],
            "instrument": result.get("instrument") or instrument_name,
            "side": side,
            "entry_time": (seg or {}).get("entry_time") or result.get("entry_time", ENTRY_TIME),
            "final_time": (seg or {}).get("final_time") or result.get("final_time", result.get("exit_time") or "15:10"),
            "spot_915_open": result.get("spot_915_open", ""),
            "spot_930": result.get("spot_930", ""),
            "atm_strike": (seg or {}).get("atm_strike") or result["atm_strike"],
            "strike_1": (seg or {}).get("strike_1") or result.get("strike_1", ""),
            "strike_2": (seg or {}).get("strike_2") or result.get("strike_2", ""),
            "spread_2_enabled": spread2_on,
            "final_spread_2": (seg or {}).get("final_spread_2") or result.get("final_spread_2", result.get("strike_2", "")),
            "entry_atm": entry_p.get("ATM", entry_p.get(f"ATM_{side}", "")),
            "entry_spread_1": entry_p.get("SPREAD_1", entry_p.get(f"ATM_1000_{side}", "")),
            "entry_spread_2": (
                entry_p.get("SPREAD_2", entry_p.get(f"ATM_1500_{side}", ""))
                if spread2_on else ""
            ),
            "leg_atm_pnl": leg_pnl.get("ATM"),
            "leg_spread_1_pnl": leg_pnl.get("SPREAD_1"),
            "leg_spread_2_pnl": (leg_pnl.get("SPREAD_2") if spread2_on else ""),
            "final_pnl": seg["pnl"] if seg else result["final_pnl"],
            "max_hourly_profit": result["max_hourly_profit"] if with_day_stats else "",
            "max_hourly_loss": result["max_hourly_loss"] if with_day_stats else "",
            "lowest_mtm": result["lowest_mtm"] if with_day_stats else "",
            "highest_mtm": result["highest_mtm"] if with_day_stats else "",
            "max_intraday_drawdown": result["max_intraday_drawdown"] if with_day_stats else "",
            "max_profit_time": result["max_profit_time"] if with_day_stats else "",
            "max_loss_time": result["max_loss_time"] if with_day_stats else "",
            "lots": result["lots"],
            "lot_size": result["lot_size"],
            "total_quantity": result["total_quantity"],
            "spread_adjustments": len(result.get("spread_adjustments", [])) if with_day_stats else "",
            "spread_adjustments_json": (
                json.dumps(result.get("spread_adjustments_detail", []), default=str)
                if with_day_stats else ""
            ),
            "exit_triggered": (
                result.get("exit_triggered", False)
                if not seg
                else not str(seg.get("exit_reason") or "").startswith("Market close")
            ),
            "exit_time": (seg or result).get("exit_time", ""),
            "exit_reason": (seg or result).get("exit_reason", ""),
            "leg_1_exited": (seg or result).get("leg_1_exited", False),
            "leg_1_exit_time": (seg or result).get("leg_1_exit_time", ""),
            "leg_1_exit_pnl": (seg or result).get("leg_1_exit_pnl", ""),
            "leg_1_exit_reason": (seg or result).get("leg_1_exit_reason", ""),
            "leg_2_exited": (seg or result).get("leg_2_exited", False),
            "leg_2_exit_time": (seg or result).get("leg_2_exit_time", ""),
            "leg_2_exit_pnl": (seg or result).get("leg_2_exit_pnl", ""),
            "leg_2_exit_reason": (seg or result).get("leg_2_exit_reason", ""),
            "atm_exited": (seg or result).get("atm_exited", False),
            "atm_exit_time": (seg or result).get("atm_exit_time", ""),
            "atm_exit_pnl": (seg or result).get("atm_exit_pnl", ""),
            "atm_exit_reason": (seg or result).get("atm_exit_reason", ""),
            "atm_max_pnl": result.get("atm_max_pnl", "") if with_day_stats else "",
            "atm_locked_profit": result.get("atm_locked_profit", "") if with_day_stats else "",
            "hedge_bought": (seg or result).get("hedge_bought", result.get("pe_bought", False)),
            "hedge_type": (seg or result).get("hedge_type") or ("PE" if result.get("pe_bought") else ""),
            "hedge_strike": (seg or result).get("hedge_strike") or result.get("pe_strike", ""),
            "hedge_entry_price": (seg or result).get("hedge_entry_price") or result.get("pe_entry_price", ""),
            "hedge_buy_time": (seg or result).get("hedge_buy_time") or ("11:00" if result.get("hedge_bought") else ""),
            "hedge_trigger_reason": (seg or result).get("hedge_trigger_reason", ""),
            "hedge_multiplier": (seg or result).get("hedge_multiplier", 2),
            "hedge_pnl": (seg or {}).get("hedge_exit_pnl", "") if seg else result.get("hedge_pnl", result.get("pe_pnl", 0)),
            "hedge_exited": (seg or result).get("hedge_exited", False),
            "hedge_exit_time": (seg or result).get("hedge_exit_time", ""),
            "hedge_exit_price": (seg or result).get("hedge_exit_price", ""),
            "hedge_exit_pnl": (seg or result).get("hedge_exit_pnl", ""),
            "hedge_exit_reason": (seg or result).get("hedge_exit_reason", ""),
            "hedge_sl_trigger_price": (seg or result).get("hedge_sl_trigger_price", ""),
            "reversed": result.get("reversed", False) if with_day_stats else "",
            "reversal_count": result.get("reversal_count", 0) if with_day_stats else "",
            "reversal_time": result.get("reversal_time", "") if with_day_stats else "",
            "reversal_reason": result.get("reversal_reason", "") if with_day_stats else "",
            "segment_seq": seg["seq"] if seg else "",
            "segment_kind": seg["kind"] if seg else "",
            "segment_pnl": seg["pnl"] if seg else "",
            "realized_pnl": result.get("realized_pnl", 0.0) if with_day_stats else "",
        }
        if with_day_stats:
            for time in pnl_times:
                row[f"pnl_{time.replace(':', '_')}"] = (result.get("hourly_pnl") or {}).get(time)
        return row

    with open(csv_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()

        for result in daily_results:
            if result["status"] != "success":
                row = {k: "" for k in fieldnames}
                row["date"] = result.get("date", "")
                row["instrument"] = result.get("instrument") or instrument_name
                writer.writerow(row)
                continue

            # Multi-trade days (reversals / re-entries) get one row per
            # segment; day-level analytics ride on the last segment row.
            segments = result.get("trade_segments") or []
            if len(segments) > 1:
                last_idx = len(segments) - 1
                for i, seg in enumerate(segments):
                    writer.writerow(_build_row(result, seg, with_day_stats=(i == last_idx)))
            else:
                writer.writerow(_build_row(result))

    print(f"[+] Detailed results saved to: {csv_file}")


# ============================================================
# MAIN BACKTEST FUNCTION
# ============================================================

def run_backtest(instrument_name: str, custom_date: Optional[datetime] = None, days_back: int = 30, lots: int = 5, side: str = "AUTO", bs_config: Optional[Dict[str, float]] = None, enable_spread_2: bool = False):
    """Runs the complete backtest for a single instrument."""
    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    bs_config = bs_config or dict(BLACK_SCHOLES_CONFIG)

    print(f"\n{'='*80}")
    print(f"  3-LEG OPTIONS STRATEGY BACKTEST: {instrument_name} ({side.upper()} MODE)")
    print(f"{'='*80}")
    print(f"  Spread 2 Leg: {'ENABLED (3-leg mode)' if enable_spread_2 else 'DISABLED (2-leg mode)'}")
    print(f"  CE Mode: BUY ATM CE, SELL ATM+1000 CE, SELL ATM+2500 CE | PE Hedge: ATM-1000")
    print(f"  PE Mode: BUY ATM PE, SELL ATM-1000 PE, SELL ATM-2500 PE | CE Hedge: ATM+1000")
    print(f"  Decision (AUTO): 9:30 Spot >= 9:15 Open -> CE, else PE")
    print(f"  Option Pricing: Black-Scholes (IV={bs_config['implied_volatility']:.1%}, "
          f"r={bs_config['risk_free_rate']:.2%}, q={bs_config['dividend_yield']:.2%})")
    print(f"  Entry: 9:30 AM | Exit: 3:10 PM")
    print(f"  HARD STOP-LOSS: If loss > {inst_config.get('stop_loss_threshold', 10000)}, exit immediately")
    if enable_spread_2:
        print(f"  Dynamic Exit: If loss > {inst_config['loss_threshold']}, move spread 2 closer by {inst_config['spread_adjustment']} pts")
        print(f"  Exit Condition: If spread 2 touches/crosses spread 1, exit position")
        print(f"  Per-Leg Stop: Spread 1 > {inst_config.get('leg_1_stop_loss', 7000)}, "
              f"Spread 2 > {inst_config.get('leg_2_stop_loss', 3000)}, "
              f"Hedge > {inst_config.get('hedge_stop_loss', 15000)} "
              f"(checked every 15 min incl. pause; books exact observed P&L)")
    else:
        print(f"  Per-Leg Stop: Spread 1 > {inst_config.get('leg_1_stop_loss', 7000)}, "
              f"Hedge > {inst_config.get('hedge_stop_loss', 15000)} "
              f"(checked every 15 min incl. pause; books exact observed P&L)")
    spread_stop_desc = "BOTH spreads have stopped" if enable_spread_2 else "the Spread 1 leg has stopped"
    print(f"  ATM Trailing Profit: starts only after {spread_stop_desc}, "
          f"then trails from {inst_config.get('atm_profit_threshold', 3000)} "
          f"in {inst_config.get('atm_profit_step', 2000)} steps")
    pause_desc = ", ".join(f"{s}-{e}" for s, e in MONITORING_PAUSE_WINDOWS)
    print(f"  Monitoring: every {MONITORING_INTERVAL_MINUTES} min "
          f"({MONITORING_TIMES[0]} -> {EXIT_TIME}; paused {pause_desc})")
    print(f"  Hedging: opposite hedge if Spread 1 profit > "
          f"{RISK_CONFIG.get('hedge_profit_trigger', 5000.0) * RISK_CONFIG['x_factor']:.0f}; "
          f"also at 11:00 if position negative")
    print(f"  Hedge Stop: broker-style trigger checked every 15 min; "
          f"books the fill at the trigger price (~{inst_config.get('hedge_stop_loss', 15000)} loss)")
    print(f"  Main-Only P&L: Hours 12, 13, 14 calculate main legs only if hedge bought")
    print(f"  Position Size: {lots} lot(s) (lot size fetched dynamically)")
    print(f"{'='*80}\n")
    
    # Initialize API
    print("[1/5] Authenticating with Angel One SmartAPI...")
    smart_api = get_smartapi_session()
    print("      ✓ Connected successfully.")
    
    # Get trading days
    print("[2/5] Determining trading dates...")
    trading_days = get_trading_days(smart_api, custom_date, days_back)
    print(f"      ✓ Selected {len(trading_days)} trading days:")
    print(f"        {trading_days[0]}  --->  {trading_days[-1]}")
    
    # Setup cache directories
    shared_cache_dir = ROOT / "backtest" / "cache_3leg"
    shared_cache_dir.mkdir(parents=True, exist_ok=True)
    
    instrument_cache_dir = shared_cache_dir / instrument_name.lower()
    instrument_cache_dir.mkdir(parents=True, exist_ok=True)
    
    # Load instrument master (with caching)
    print("[3/5] Loading instrument master...")
    
    # Pre-load and cache the instrument master once to show filtering info
    if trading_days:
        _, _, _ = load_instrument_map(instrument_name, None, trading_days[0], shared_cache_dir, verbose=True)
    
    # Now it's cached, so subsequent calls will be silent and fast
    master_instruments = None  # Will use cached version
    
    # Run daily backtests
    print(f"\n[4/5] Executing daily simulations...\n")
    
    daily_results = []
    for idx, day_str in enumerate(trading_days, 1):
        print(f"[{idx:02d}/{len(trading_days)}] Processing {day_str}...", end=" ", flush=True)
        
        try:
            # Load option map for this date (with caching, silent for subsequent calls)
            # Use shared cache for instrument master, instrument-specific cache for data
            shared_cache_dir = ROOT / "backtest" / "cache_3leg"
            option_map, expiry, lot_size = load_instrument_map(instrument_name, master_instruments, day_str, shared_cache_dir, verbose=False)
            
            # Build spot + Black-Scholes option data
            day_data = fetch_option_data(
                smart_api,
                day_str,
                option_map,
                instrument_name,
                instrument_cache_dir,
                lot_size,
                side=side,
                expiry_str=expiry,
                bs_config=bs_config,
            )
            
            if day_data and day_data.get("_no_trade"):
                reason = day_data.get("reason", "no trade")
                print(f"⏭️ {reason}")
                daily_results.append({
                    "status": "no_trade", "date": day_str,
                    "message": reason, "instrument": instrument_name,
                })
                continue

            if not day_data:
                print("❌ No data available")
                daily_results.append({"status": "error", "date": day_str, "message": "No data available", "instrument": instrument_name})
                continue
            
            # Run strategy
            result = run_daily_strategy(
                day_str,
                day_data,
                instrument_name,
                lots,
                side=side,
                enable_spread_2=enable_spread_2,
            )
            if result and isinstance(result, dict):
                daily_results.append(result)
            else:
                print("❌ Strategy execution returned invalid result")
                daily_results.append({"status": "error", "date": day_str, "message": "Invalid strategy result", "instrument": instrument_name})
            
            if result["status"] == "success":
                if result['final_pnl'] is not None:
                    pnl_str = f"+Rs.{result['final_pnl']:,.2f}" if result['final_pnl'] >= 0 else f"-Rs.{abs(result['final_pnl']):,.2f}"
                    status = "🟢" if result['final_pnl'] > 0 else ("🔴" if result['final_pnl'] < 0 else "⚪")
                    
                    # Show side and adjustments
                    trade_side = result.get('side', 'CE')
                    adjustments = []
                    if result.get('spread_adjustments'):
                        hedges = sum(1 for adj in result['spread_adjustments'] if 'HEDGE' in adj.get('type', '') and 'FAILED' not in adj.get('type', ''))
                        hedges_failed = sum(1 for adj in result['spread_adjustments'] if 'FAILED' in adj.get('type', ''))
                        spread_adj = len(result['spread_adjustments']) - hedges - hedges_failed
                        h_type = result.get('hedge_type', 'Hedge')
                        if spread_adj > 0:
                            adjustments.append(f"🔄 {spread_adj} spread adj(s)")
                        if hedges > 0:
                            adjustments.append(f"🛡️ {hedges} {h_type} hedge(s)")
                        if hedges_failed > 0:
                            adjustments.append(f"❌ {hedges_failed} {h_type} hedge failed")
                    
                    side_tag = f"[{trade_side}]"
                    if result.get('exit_triggered'):
                        print(f"{status} {side_tag} Final P&L: {pnl_str} | 🚫 Exit at {result['exit_time']}: {result['exit_reason']}")
                    elif adjustments:
                        print(f"{status} {side_tag} Final P&L: {pnl_str} | {' | '.join(adjustments)}")
                    else:
                        print(f"{status} {side_tag} Final P&L: {pnl_str}")
                else:
                    print("⚪ Final P&L: N/A")
            else:
                print(f"❌ {result['message']}")
        
        except Exception as e:
            print(f"❌ Error: {e}")
            daily_results.append({"status": "error", "date": day_str, "message": str(e), "instrument": instrument_name})
    
    # Calculate summaries
    print(f"\n[5/5] Generating reports...\n")
    
    summary = calculate_30day_summary(daily_results)
    hourly_stats = calculate_hourly_performance(daily_results)
    
    # Print all reports
    print_daily_table(daily_results, instrument_name)
    print_leg_pnl_table(daily_results, instrument_name)
    print_hourly_risk_analysis(daily_results, instrument_name)
    
    if summary:
        print_30day_summary(summary, instrument_name)
    
    print_hourly_performance_summary(hourly_stats, instrument_name)
    print_spread_adjustments(daily_results, instrument_name)
    
    # Save results
    save_results_to_csv(daily_results, instrument_name, custom_date)
    
    return daily_results, summary, hourly_stats


def main():
    parser = argparse.ArgumentParser(description="3-Leg Options Strategy Backtest with Dynamic Spread Adjustment & Hedging")
    parser.add_argument("--days", "-d", type=int, default=50,
                        help="Number of trading days to backtest (default: 30)")
    parser.add_argument("--custom-date", type=str, 
                        help="Custom end date in YYYY-MM-DD format (default: today)")
    parser.add_argument("--lots", "-l", type=int, default=None,
                        help="Number of lots to trade (default: live config's lots)")
    parser.add_argument("--side", "-s", choices=["AUTO", "CE", "PE"], default="AUTO",
                        help="Strategy side: AUTO (first-5m candle range breakout - high break -> CE, low break -> PE, unbroken after 15m -> PE), CE (Bullish), or PE (Bearish) (default: AUTO)")
    parser.add_argument("--iv", type=float, default=BLACK_SCHOLES_CONFIG["implied_volatility"],
                        help="Black-Scholes implied volatility, e.g. 0.15 for 15%% (default: %(default)s)")
    parser.add_argument("--risk-free-rate", type=float, default=BLACK_SCHOLES_CONFIG["risk_free_rate"],
                        help="Black-Scholes risk-free rate, e.g. 0.065 for 6.5%% (default: %(default)s)")
    parser.add_argument("--dividend-yield", type=float, default=BLACK_SCHOLES_CONFIG["dividend_yield"],
                        help="Black-Scholes continuous dividend yield (default: %(default)s)")
    parser.add_argument("--enable-spread-2", action="store_true", default=None,
                        help="Enable the third (Spread 2) leg. Defaults to the instrument config (disabled).")
    
    args = parser.parse_args()

    # Mirror the live BANKNIFTY strategy config (risk values, reversal,
    # pause windows, x_factor) unless overridden on the CLI.
    apply_live_config("live.threelegs_banknifty.config")

    lots = args.lots
    if lots is None:
        try:
            from live.threelegs_banknifty.config import RISK_CONFIG as _LIVE_RISK
            lots = int(_LIVE_RISK.get("lots", 5))
        except Exception:
            lots = 5

    if args.iv < 0:
        print("Invalid implied volatility: must be >= 0.")
        return
    
    # Parse custom date if provided
    custom_date = None
    if args.custom_date:
        try:
            custom_date = datetime.strptime(args.custom_date, "%Y-%m-%d")
        except ValueError:
            print(f"Invalid date format: {args.custom_date}. Use YYYY-MM-DD.")
            return
    
    bs_config = dict(BLACK_SCHOLES_CONFIG)
    bs_config["implied_volatility"] = args.iv
    bs_config["risk_free_rate"] = args.risk_free_rate
    bs_config["dividend_yield"] = args.dividend_yield
    
    # Only run BANKNIFTY
    instrument = "BANKNIFTY"
    enable_spread_2 = (
        args.enable_spread_2
        if args.enable_spread_2 is not None
        else INSTRUMENTS_CONFIG[instrument].get("enable_spread_2", False)
    )
    daily_results, summary, hourly_stats = run_backtest(
        instrument, custom_date, args.days, lots, side=args.side, bs_config=bs_config,
        enable_spread_2=enable_spread_2,
    )


if __name__ == "__main__":
    main()