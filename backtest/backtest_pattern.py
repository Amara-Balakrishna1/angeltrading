"""
Backtest Engine for the 5-Minute Candle Pattern Strategy.

Signal (evaluated only when a 5-minute spot candle closes):
  Bullish (CE): two consecutive green candles where the second candle
    - opens near the first candle's close,
    - closes above the first candle's high,
    - has a strong body (>= body_min_ratio of its range),
    - has a small opposing (lower) wick (<= wick_max_ratio of its range).
  Bearish (PE): mirror image on red candles closing below the prior low.

Trade: single ATM option leg (CE on bullish, PE on bearish).
BANKNIFTY/SENSEX entries also require the signal close beyond the prior high/low
(BANKNIFTY: 10m, SENSEX: 25m).
Risk: same values as the day-breakout strategy (live/daybreakout/config.py
RISK_CONFIG) — broker-style fixed-loss SL trigger, trailing profit,
max profit, daily loss/profit limits, max trades, cooldowns, max hold,
EOD / expiry-day square-off.

Option prices are synthetic Black-Scholes values derived from the spot
series (same convention as backtest_3leg_banknifty.py — no option OHLC
is fetched from the API).
"""

import sys
import io
import json
import csv
import argparse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        else:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE_PACKAGES = ROOT / ".venv" / "Lib" / "site-packages"
if VENV_SITE_PACKAGES.exists() and str(VENV_SITE_PACKAGES) not in sys.path:
    sys.path.insert(0, str(VENV_SITE_PACKAGES))

# Shared helpers from the 3-leg backtest (BS pricing, instrument map,
# session/login, trading calendar, tick rounding, option price lookup).
from backtest.backtest_3leg_banknifty import (
    black_scholes_price,
    _time_to_expiry_years,
    build_bs_option_series,
    load_instrument_map,
    get_smartapi_session,
    get_trading_days,
    _round_price_up_to_tick,
    _get_option_price,
    BLACK_SCHOLES_CONFIG,
)

# Import configuration from live pattern strategy (single source of truth)
from live.patternstrategy.config import (
    INSTRUMENTS as INSTRUMENTS_CONFIG,
    PATTERN_CONFIG,
    RISK_CONFIG as RISK,
    RECENT_RANGE_FILTER_MINUTES,
    DATA_DIR,
)

# Backtest-specific cache directory (separate from live DATA_DIR)
CACHE_DIR = ROOT / "backtest" / "cache_pattern"
CACHE_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================
# DATA FETCHING (5-minute spot candles)
# ============================================================

def fetch_spot_5m(smart_api, date_str: str, instrument_name: str) -> Optional[Dict[str, Dict[str, float]]]:
    """
    Returns 5-minute spot bars keyed by candle END timestamp
    ("YYYY-MM-DDTHH:MM"), each with open/high/low/close of that bar.
    """
    cache_file = CACHE_DIR / f"spot_{instrument_name}_{date_str}.json"
    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    res = smart_api.getCandleData({
        "exchange": inst_config["spot_exchange"],
        "symboltoken": inst_config["spot_token"],
        "interval": PATTERN_CONFIG["candle_interval"],
        "fromdate": f"{date_str} 09:15",
        "todate": f"{date_str} 15:30",
    })
    if not res.get("status") or not res.get("data"):
        return None

    bars: List[Dict[str, Any]] = []
    for candle in res["data"]:
        try:
            start = datetime.fromisoformat(candle[0][:19])
        except (ValueError, TypeError):
            continue
        end = start + timedelta(minutes=5)
        bars.append({
            "end_ts": end.strftime("%Y-%m-%dT%H:%M"),
            "start_hhmm": start.strftime("%H:%M"),
            "open": float(candle[1]),
            "high": float(candle[2]),
            "low": float(candle[3]),
            "close": float(candle[4]),
        })
    bars.sort(key=lambda b: b["end_ts"])

    spot_data = {
        b["end_ts"]: {"open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"]}
        for b in bars
    }
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(spot_data, f)
    return spot_data


# ============================================================
# PATTERN DETECTION
# ============================================================

def _candle_metrics(bar: Dict[str, float]) -> Tuple[float, float, float]:
    """Returns (body_ratio, opposing_wick_ratio, direction) for a bar."""
    o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
    rng = h - l
    if rng <= 0:
        return 0.0, 1.0, 0
    direction = 1 if c > o else (-1 if c < o else 0)
    body = abs(c - o)
    if direction > 0:
        wick = min(o, c) - l          # lower wick on a green candle
    elif direction < 0:
        wick = h - max(o, c)          # upper wick on a red candle
    else:
        wick = rng
    return body / rng, wick / rng, direction


# ============================================================
# DATA FETCHING (5-minute spot candles)
# ============================================================

def fetch_spot_5m(smart_api, date_str: str, instrument_name: str) -> Optional[Dict[str, Dict[str, float]]]:
    """
    Returns 5-minute spot bars keyed by candle END timestamp
    ("YYYY-MM-DDTHH:MM"), each with open/high/low/close of that bar.
    """
    cache_file = CACHE_DIR / f"spot_{instrument_name}_{date_str}.json"
    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass

    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    res = smart_api.getCandleData({
        "exchange": inst_config["spot_exchange"],
        "symboltoken": inst_config["spot_token"],
        "interval": PATTERN_CONFIG["candle_interval"],
        "fromdate": f"{date_str} 09:15",
        "todate": f"{date_str} 15:30",
    })
    if not res.get("status") or not res.get("data"):
        return None

    bars: List[Dict[str, Any]] = []
    for candle in res["data"]:
        try:
            start = datetime.fromisoformat(candle[0][:19])
        except (ValueError, TypeError):
            continue
        end = start + timedelta(minutes=5)
        bars.append({
            "end_ts": end.strftime("%Y-%m-%dT%H:%M"),
            "start_hhmm": start.strftime("%H:%M"),
            "open": float(candle[1]),
            "high": float(candle[2]),
            "low": float(candle[3]),
            "close": float(candle[4]),
        })
    bars.sort(key=lambda b: b["end_ts"])

    spot_data = {
        b["end_ts"]: {"open": b["open"], "high": b["high"], "low": b["low"], "close": b["close"]}
        for b in bars
    }
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump(spot_data, f)
    return spot_data


# ============================================================
# PATTERN DETECTION
# ============================================================

def detect_pattern(bars: List[Dict[str, Any]], idx: int) -> Optional[str]:
    """
    Checks whether the last N candles form the entry pattern.
    Returns "CE", "PE" or None. `bars` entries carry OHLC plus end_ts.
    """
    # idx is the index of the just-closed signal candle
    min_candles = PATTERN_CONFIG["min_candles"]
    if idx < min_candles - 1:
        return None

    # Get the last N candles
    candles = bars[idx - min_candles + 1:idx + 1]
    if len(candles) != min_candles:
        return None

    # The signal candle is the last one
    signal_candle = candles[-1]
    first_candle = candles[0]

    body_ratio, wick_ratio, direction = _candle_metrics(signal_candle)
    if direction == 0:
        return None
    if body_ratio < PATTERN_CONFIG["body_min_ratio"]:
        return None
    if wick_ratio > PATTERN_CONFIG["wick_max_ratio"]:
        return None

    # Signal candle must open near the previous candle's close
    prev_candle = candles[-2]
    open_gap = abs(signal_candle["open"] - prev_candle["close"])
    open_tol = max(prev_candle["close"] * PATTERN_CONFIG["open_gap_pct"], 0.05)
    if open_gap > open_tol:
        return None

    if direction > 0:
        # Bullish: all candles should be green, signal closes above first candle's high
        for i in range(len(candles) - 1):
            if candles[i]["close"] <= candles[i]["open"]:
                return None
        if signal_candle["close"] <= first_candle["high"]:
            return None

        # Breakout distance filter: close must be >= breakout_distance_pct of first candle's range above its high
        first_range = first_candle["high"] - first_candle["low"]
        breakout_distance = first_range * PATTERN_CONFIG.get("breakout_distance_pct", 0.12)
        required_close = first_candle["high"] + breakout_distance
        if signal_candle["close"] < required_close:
            return None

        # CE requirements: close near highest price (strong close)
        signal_range = signal_candle["high"] - signal_candle["low"]
        if signal_range > 0:
            close_position = (signal_candle["close"] - signal_candle["low"]) / signal_range
            # Close should be in top 20% of range (near high)
            if close_position < 0.80:
                return None
        return "CE"

    # Bearish: all candles should be red, signal closes below first candle's low
    for i in range(len(candles) - 1):
        if candles[i]["close"] >= candles[i]["open"]:
            return None
    if signal_candle["close"] >= first_candle["low"]:
        return None

    # Breakout distance filter: close must be >= breakout_distance_pct of first candle's range below its low
    first_range = first_candle["high"] - first_candle["low"]
    breakout_distance = first_range * PATTERN_CONFIG.get("breakout_distance_pct", 0.12)
    required_close = first_candle["low"] - breakout_distance
    if signal_candle["close"] > required_close:
        return None

    # PE requirements: close near lowest price (strong close)
    signal_range = signal_candle["high"] - signal_candle["low"]
    if signal_range > 0:
        close_position = (signal_candle["close"] - signal_candle["low"]) / signal_range
        # Close should be in bottom 20% of range (near low)
        if close_position > 0.20:
            return None
    return "PE"


def _passes_recent_range_filter(bars: List[Dict[str, Any]], idx: int, side: str, minutes: int) -> bool:
    candles = minutes // 5
    if candles <= 0 or idx < candles:
        return False
    window = bars[idx - candles:idx]
    if len(window) != candles:
        return False

    signal_close = bars[idx]["close"]
    if side == "CE":
        return signal_close > max(bar["high"] for bar in window)
    if side == "PE":
        return signal_close < min(bar["low"] for bar in window)
    return False


# ============================================================
# DAILY SIMULATION
# ============================================================

def run_daily_pattern(
    date_str: str,
    spot_data: Dict[str, Dict[str, float]],
    instrument_name: str,
    expiry_str: str,
    lot_size: int,
    lots: int,
    x_factor: float,
    bs_config: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    Simulates one trading day of the pattern strategy.
    spot_data is keyed by 5-min candle END timestamps.
    """
    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    bs_config = bs_config or dict(BLACK_SCHOLES_CONFIG)
    cfg = PATTERN_CONFIG
    risk = RISK

    # Ordered bars with end timestamps.
    bar_keys = sorted(spot_data.keys())
    bars = []
    for k in bar_keys:
        d = spot_data[k]
        bars.append({
            "end_ts": k,
            "end_hhmm": k[11:16],
            "open": d["open"], "high": d["high"], "low": d["low"], "close": d["close"],
        })
    if len(bars) < cfg["min_candles"] + 1:
        return {"status": "error", "date": date_str, "message": "Insufficient 5m bars", "instrument": instrument_name}

# Expiry-day check: compare the trade date to the parsed expiry date.
    try:
        expiry_date = datetime.strptime(expiry_str, "%d%b%Y").date()
        is_expiry_day = datetime.strptime(date_str, "%Y-%m-%d").date() == expiry_date
    except Exception:
        is_expiry_day = False

    eod_exit = cfg["expiry_exit_hhmm"] if is_expiry_day else cfg["eod_exit_hhmm"]

    strike_step = inst_config["strike_step"]
    base_qty = lots * lot_size
    quantity = int(round(base_qty * x_factor))
    quantity = (quantity // lot_size) * lot_size if lot_size > 0 else quantity
    if quantity <= 0:
        quantity = lot_size

    expiry_dt = datetime.strptime(expiry_str, "%d%b%Y").replace(
        hour=int(bs_config["expiry_hour"]),
        minute=int(bs_config["expiry_minute"]),
        second=0,
        microsecond=0,
    )

    def opt_price(strike: float, opt_type: str, spot_close: float, ts_end: str) -> float:
        t_years = _time_to_expiry_years(ts_end, expiry_dt,
                                        float(bs_config.get("trading_days_per_year", 252.0)),
                                        float(bs_config.get("trading_minutes_per_day", 375.0)))
        return black_scholes_price(
            spot=spot_close, strike=float(strike), t_years=t_years,
            rate=float(bs_config["risk_free_rate"]),
            volatility=float(bs_config["implied_volatility"]),
            option_type=opt_type,
            dividend_yield=float(bs_config["dividend_yield"]),
        )

    # ---- risk state ----
    fixed_loss_amount = risk.get("fixed_loss_amount", 0) * x_factor
    enable_fixed_sl = bool(risk.get("enable_fixed_loss_sl", True)) and fixed_loss_amount > 0
    profit_threshold = risk.get("profit_threshold", 3000) * x_factor
    min_profit_step = risk.get("min_profit_step", 2000) * x_factor
    max_profit = risk.get("max_profit", 50000) * x_factor
    daily_max_loss = risk.get("daily_max_loss", -10000) * x_factor
    daily_max_profit = risk.get("daily_max_profit", 35000) * x_factor
    max_daily_trades = int(risk.get("max_daily_trades", 4))
    max_hold_minutes = int(risk.get("max_position_hold_minutes", 120))
    exit_cooldowns = risk.get("exit_cooldown_minutes", {})
    sl_cooldown = int(risk.get("sl_cooldown_minutes", 45))
    max_consec_losses = int(risk.get("max_consecutive_losses", 3))
    consec_cooldown = int(risk.get("consecutive_loss_cooldown_minutes", 60))
    round_hour_cd = int(risk.get("profit_round_hour_cooldown_minutes", 60))

    trades: List[Dict[str, Any]] = []
    day_pnl = 0.0
    trade_count = 0
    consec_losses = 0
    cooldown_until: Optional[datetime] = None
    day_stopped = False

    position: Optional[Dict[str, Any]] = None
    last_signal_idx = -1

    def _hhmm_to_dt(hhmm: str) -> datetime:
        return datetime.strptime(f"{date_str} {hhmm}", "%Y-%m-%d %H:%M")

    def _pnl_at(entry_price: float, mark: float) -> float:
        return (mark - entry_price) * quantity

    def _close_position(bar: Dict[str, Any], reason: str, price: Optional[float] = None) -> None:
        nonlocal position, day_pnl, trade_count, consec_losses, cooldown_until, day_stopped
        mark = price if price is not None else opt_price(
            position["strike"], position["opt_type"], bar["close"], bar["end_ts"]
        )
        pnl = _pnl_at(position["entry_price"], mark)
        exit_dt = _hhmm_to_dt(bar["end_hhmm"])
        trades.append({
            "date": date_str,
            "trade_no": trade_count + 1,
            "side": position["side"],
            "pattern": position["pattern"],
            "entry_time": position["entry_hhmm"],
            "exit_time": bar["end_hhmm"],
            "strike": position["strike"],
            "opt_type": position["opt_type"],
            "spot_entry": position["spot"],
            "spot_exit": bar["close"],
            "entry_premium": position["entry_price"],
            "exit_premium": mark,
            "quantity": quantity,
            "pnl": pnl,
            "peak_pnl": position["peak_pnl"],
            "exit_reason": reason,
            "hold_minutes": int((exit_dt - position["entry_dt"]).total_seconds() // 60),
            "c1": position["c1_desc"],
            "c2": position["c2_desc"],
        })
        trade_count += 1
        day_pnl += pnl
        is_loss_exit = pnl < 0 and ("stop" in reason.lower() or "loss" in reason.lower() or "cooldown" in reason.lower())
        if pnl < 0:
            consec_losses += 1
        else:
            consec_losses = 0

        # Cooldown selection (daybreakout rules).
        cd_minutes = exit_cooldowns.get(reason, exit_cooldowns.get("MANUAL_EXIT", 5))
        if is_loss_exit:
            cd_minutes = max(cd_minutes, sl_cooldown)
        if consec_losses >= max_consec_losses:
            cd_minutes = max(cd_minutes, consec_cooldown)
        if pnl > 0 and bar["end_hhmm"].endswith(":00"):
            cd_minutes = max(cd_minutes, round_hour_cd)
        if cd_minutes and cd_minutes < 9000:
            cooldown_until = exit_dt + timedelta(minutes=cd_minutes)

        position = None

        if day_pnl <= daily_max_loss or day_pnl >= daily_max_profit or trade_count >= max_daily_trades:
            day_stopped = True

    # ---- main loop over completed 5-min bars ----
    for idx in range(1, len(bars)):
        bar = bars[idx]
        bar_dt = _hhmm_to_dt(bar["end_hhmm"])

        if position is not None:
            # ----- manage open position -----
            mark = opt_price(position["strike"], position["opt_type"], bar["close"], bar["end_ts"])
            pnl = _pnl_at(position["entry_price"], mark)
            position["peak_pnl"] = max(position["peak_pnl"], pnl)

            hold_min = (bar_dt - position["entry_dt"]).total_seconds() / 60.0

            # EOD / expiry-day square-off
            if bar["end_hhmm"] >= eod_exit:
                _close_position(bar, "EXIT_EOD_SQUARE_OFF" if bar["end_hhmm"] >= "15:10" else "EXIT_EOD")
                continue

            # Broker-style fixed loss SL (fill at trigger price)
            if enable_fixed_sl and position["sl_trigger"] is not None and mark <= position["sl_trigger"]:
                _close_position(bar, "EXIT_MAX_LOSS", price=position["sl_trigger"])
                continue

            # Trailing profit: armed at profit_threshold, exits on a
            # min_profit_step giveback from the peak.
            if position["peak_pnl"] >= profit_threshold:
                floor = position["peak_pnl"] - min_profit_step
                if pnl < floor:
                    _close_position(bar, "EXIT_TRAILING_PROFIT")
                    continue

            # Max profit
            if pnl >= max_profit:
                _close_position(bar, "EXIT_MAX_PROFIT")
                continue

            # Max hold time
            if hold_min >= max_hold_minutes:
                _close_position(bar, "EXIT_MAX_HOLD")
                continue

            continue

        # ----- flat: look for a pattern entry -----
        if day_stopped:
            break
        if trade_count >= max_daily_trades:
            break
        if cooldown_until is not None and bar_dt < cooldown_until:
            continue
        if bar["end_hhmm"] < cfg["first_entry_hhmm"] or bar["end_hhmm"] >= cfg["last_entry_hhmm"]:
            continue
        if idx == last_signal_idx:
            continue

        side = detect_pattern(bars, idx)
        if side is None:
            continue
        filter_minutes = RECENT_RANGE_FILTER_MINUTES.get(instrument_name)
        if filter_minutes is not None and not _passes_recent_range_filter(bars, idx, side, filter_minutes):
            continue
        last_signal_idx = idx

        spot = bar["close"]
        strike = int(round(spot / strike_step) * strike_step)
        opt_type = side  # CE on bullish, PE on bearish
        entry_price = opt_price(strike, opt_type, spot, bar["end_ts"])
        if entry_price is None or entry_price <= 0:
            continue

        sl_trigger = None
        if enable_fixed_sl and fixed_loss_amount > 0 and quantity > 0:
            raw = entry_price - (fixed_loss_amount / quantity)
            if raw > 0:
                sl_trigger = _round_price_up_to_tick(raw)

        # Get all candles for description
        candle_count = PATTERN_CONFIG["min_candles"]
        pattern_candles = bars[idx - candle_count + 1:idx + 1]
        c1_desc = " | ".join([f"{c['end_hhmm']} O{c['open']:.1f} H{c['high']:.1f} L{c['low']:.1f} C{c['close']:.1f}" for c in pattern_candles[:-1]])
        c2_desc = f"{pattern_candles[-1]['end_hhmm']} O{pattern_candles[-1]['open']:.1f} H{pattern_candles[-1]['high']:.1f} L{pattern_candles[-1]['low']:.1f} C{pattern_candles[-1]['close']:.1f}"

        pattern_name = f"BULLISH_{candle_count}C" if side == "CE" else f"BEARISH_{candle_count}C"
        position = {
            "side": side,
            "pattern": pattern_name,
            "strike": strike,
            "opt_type": opt_type,
            "entry_price": entry_price,
            "entry_hhmm": bar["end_hhmm"],
            "entry_dt": bar_dt,
            "spot": spot,
            "sl_trigger": sl_trigger,
            "peak_pnl": 0.0,
            "c1_desc": c1_desc,
            "c2_desc": c2_desc,
        }

    # Mark any still-open position at the last bar.
    if position is not None:
        last = bars[-1]
        _close_position(last, "MARKET_CLOSE")

    total_pnl = sum(t["pnl"] for t in trades)
    wins = sum(1 for t in trades if t["pnl"] > 0)
    return {
        "status": "success",
        "date": date_str,
        "instrument": instrument_name,
        "trades": trades,
        "trade_count": trade_count,
        "total_pnl": total_pnl,
        "win_count": wins,
        "loss_count": trade_count - wins,
    }


# ============================================================
# CSV OUTPUT
# ============================================================

def save_trades_csv(all_trades: List[Dict[str, Any]], instrument_name: str) -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    csv_file = DATA_DIR / f"backtest_pattern_{instrument_name}.csv"
    fieldnames = [
        "date", "trade_no", "side", "pattern", "entry_time", "exit_time",
        "strike", "opt_type", "spot_entry", "spot_exit",
        "entry_premium", "exit_premium", "quantity", "pnl", "peak_pnl",
        "exit_reason", "hold_minutes", "c1", "c2",
    ]
    with open(csv_file, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for t in all_trades:
            writer.writerow(t)
    return csv_file


def print_summary(results: List[Dict[str, Any]], instrument_name: str) -> None:
    print(f"\n{'='*80}")
    print(f"  PATTERN STRATEGY BACKTEST SUMMARY — {instrument_name}")
    print(f"{'='*80}")
    total_pnl = sum(r.get("total_pnl", 0.0) for r in results)
    total_trades = sum(r.get("trade_count", 0) for r in results)
    wins = sum(r.get("win_count", 0) for r in results)
    days = len([r for r in results if r.get("status") == "success"])
    print(f"  Days simulated : {days}")
    print(f"  Total trades   : {total_trades}")
    print(f"  Win rate       : {(wins / total_trades * 100) if total_trades else 0:.1f}%")
    print(f"  Total P&L      : Rs.{total_pnl:+,.2f}")
    print(f"  Avg P&L / day  : Rs.{(total_pnl / days) if days else 0:+,.2f}")

    print(f"\n  {'Date':<12} {'Trades':>7} {'P&L':>14}  Exits")
    for r in results:
        if r.get("status") != "success":
            print(f"  {r['date']:<12} {'—':>7} {'DATA UNAVAILABLE':>14}")
            continue
        reasons = ", ".join(f"{t['exit_time']}:{t['exit_reason']}" for t in r["trades"])
        print(f"  {r['date']:<12} {r['trade_count']:>7} {r['total_pnl']:>+14,.2f}  {reasons}")


# ============================================================
# DRIVER
# ============================================================

def run_backtest(
    instrument_name: str,
    custom_date: Optional[datetime] = None,
    days_back: int = 30,
    lots: Optional[int] = None,
    x_factor: Optional[float] = None,
    bs_config: Optional[Dict[str, float]] = None,
):
    inst_config = INSTRUMENTS_CONFIG[instrument_name]
    bs_config = bs_config or dict(BLACK_SCHOLES_CONFIG)
    lots = lots if lots is not None else int(RISK.get("lots", 12))
    x_factor = x_factor if x_factor is not None else float(RISK.get("x_factor", 0.5))

    print(f"\n{'='*80}")
    print(f"  PATTERN STRATEGY BACKTEST — {instrument_name}")
    print(f"{'='*80}")
    print(f"  Signal   : 2 consecutive 5m candles (body>={PATTERN_CONFIG['body_min_ratio']:.0%}, "
          f"wick<={PATTERN_CONFIG['wick_max_ratio']:.0%}, 2nd close beyond 1st extreme)")
    print(f"  Trade    : single ATM option leg, both sides allowed")
    filter_minutes = RECENT_RANGE_FILTER_MINUTES.get(instrument_name)
    if filter_minutes is not None:
        print(f"  Filter   : signal close beyond prior {filter_minutes}m high/low")
    print(f"  Entries  : {PATTERN_CONFIG['first_entry_hhmm']} -> {PATTERN_CONFIG['last_entry_hhmm']}, "
          f"EOD {PATTERN_CONFIG['eod_exit_hhmm']} (expiry day {PATTERN_CONFIG['expiry_exit_hhmm']})")
    print(f"  Risk     : pattern RISK_CONFIG (fixed loss SL, trail {RISK.get('profit_threshold')} "
          f"/ step {RISK.get('min_profit_step')}, daily loss/profit, max {RISK.get('max_daily_trades')} trades)")
    print(f"  Size     : {lots} lot(s) x x_factor {x_factor} (lot size fetched dynamically)")
    print(f"  Pricing  : Black-Scholes (IV={bs_config['implied_volatility']:.1%}, "
          f"r={bs_config['risk_free_rate']:.2%}, q={bs_config['dividend_yield']:.2%})")
    print(f"{'='*80}\n")

    print("[1/4] Authenticating with Angel One SmartAPI...")
    smart_api = get_smartapi_session()
    print("      ✓ Connected successfully.")

    print("[2/4] Determining trading dates...")
    trading_days = get_trading_days(smart_api, custom_date, days_back)
    print(f"      ✓ Selected {len(trading_days)} trading days: {trading_days[0]} ---> {trading_days[-1]}")

    shared_cache_dir = ROOT / "backtest" / "cache_3leg"
    master_instruments = None
    if trading_days:
        load_instrument_map(instrument_name, None, trading_days[0], shared_cache_dir, verbose=True)

    print("\n[3/4] Executing daily simulations...\n")
    daily_results = []
    all_trades: List[Dict[str, Any]] = []
    for idx, day_str in enumerate(trading_days, 1):
        print(f"[{idx:02d}/{len(trading_days)}] Processing {day_str}...", end=" ", flush=True)
        try:
            option_map, expiry, lot_size = load_instrument_map(
                instrument_name, master_instruments, day_str, shared_cache_dir,
                verbose=False, expiry_mode=inst_config["expiry_mode"],
            )
            spot_data = fetch_spot_5m(smart_api, day_str, instrument_name)
            if not spot_data:
                print("no 5m spot data")
                daily_results.append({"status": "error", "date": day_str, "message": "No spot data", "instrument": instrument_name})
                continue
            result = run_daily_pattern(
                day_str, spot_data, instrument_name, expiry, lot_size,
                lots, x_factor, bs_config,
            )
            daily_results.append(result)
            all_trades.extend(result.get("trades", []))
            if result.get("status") == "success":
                print(f"{result['trade_count']} trade(s), P&L Rs.{result['total_pnl']:+,.2f}")
            else:
                print(result.get("message", "error"))
        except Exception as e:
            print(f"error: {e}")
            daily_results.append({"status": "error", "date": day_str, "message": str(e), "instrument": instrument_name})

    print("\n[4/4] Generating reports...")
    csv_file = save_trades_csv(all_trades, instrument_name)
    print(f"\n[+] Trades saved to: {csv_file}")
    print_summary(daily_results, instrument_name)
    return daily_results


def main():
    parser = argparse.ArgumentParser(description="5-Minute Candle Pattern Strategy Backtest")
    parser.add_argument("--instrument", "-i", choices=list(INSTRUMENTS_CONFIG.keys()),
                        default="BANKNIFTY", help="Instrument to backtest")
    parser.add_argument("--days", "-d", type=int, default=30, help="Trading days back")
    parser.add_argument("--custom-date", type=str, help="End date (exclusive), YYYY-MM-DD")
    parser.add_argument("--lots", "-l", type=int, default=None, help="Lots per trade")
    parser.add_argument("--x-factor", type=float, default=None, help="Risk/size multiplier")
    parser.add_argument("--iv", type=float, default=BLACK_SCHOLES_CONFIG["implied_volatility"],
                        help="Implied volatility for Black-Scholes pricing")
    args = parser.parse_args()

    custom_date = None
    if args.custom_date:
        try:
            custom_date = datetime.strptime(args.custom_date, "%Y-%m-%d")
        except ValueError:
            print(f"Invalid date format: {args.custom_date}. Use YYYY-MM-DD.")
            return

    bs_config = dict(BLACK_SCHOLES_CONFIG)
    bs_config["implied_volatility"] = args.iv

    run_backtest(
        args.instrument, custom_date, args.days,
        lots=args.lots, x_factor=args.x_factor, bs_config=bs_config,
    )


if __name__ == "__main__":
    main()
