"""
Pattern Strategy Engine — live trading loop.

Watches completed 5-minute spot candles. When the last two completed
candles form the configured pattern (see config.PATTERN_CONFIG), buys a
single ATM option leg (CE on bullish, PE on bearish). Both sides are
allowed; after an exit a new pattern can trigger a new entry subject to
the day-breakout risk rules (config.RISK_CONFIG).
BANKNIFTY/SENSEX entries also require the signal close beyond the prior
high/low (BANKNIFTY: 10m, SENSEX: 25m).

Risk handling mirrors backtest/backtest_pattern.py:
- Broker-side fixed-loss STOPLOSS_LIMIT order placed at entry.
- Trailing profit armed at profit_threshold, exits on a
  min_profit_step giveback from peak.
- Max profit, daily max loss/profit, max daily trades, SL cooldown,
  consecutive-loss circuit breaker, round-hour profit cooldown,
  max position hold, EOD / expiry-day square-off.
"""

import sys
import csv
import time
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from SmartApi.smartConnect import SmartConnect

import config
from live.patternstrategy.config import (
    INSTRUMENTS,
    PATTERN_CONFIG,
    RISK_CONFIG,
    RECENT_RANGE_FILTER_MINUTES,
    DATA_DIR,
)
from live.patternstrategy.logger import logger
from live.threelegs_banknifty.executor import (
    get_ltp,
    place_order,
    place_stop_loss_order,
    cancel_order,
    get_order_status,
    is_order_successful,
    round_price_up_to_tick,
    login_smart_api,
    get_open_positions,
)
from live.daybreakout.contract_finder import (
    load_scrip_master,
    find_option_contract,
    get_instrument_lot_size,
)
from live.daybreakout.order_updates import OrderUpdateStream

POLL_INTERVAL = PATTERN_CONFIG["poll_interval_seconds"]

# Order retry configuration (from RISK_CONFIG)
ENABLE_ORDER_RETRY = RISK_CONFIG.get("enable_order_retry", True)
MAX_RETRY_ATTEMPTS = int(RISK_CONFIG.get("order_retry_max_attempts", 3))
RETRY_INITIAL_DELAY = float(RISK_CONFIG.get("order_retry_initial_delay", 180.0))


def _place_order_with_retry(
    smart_api: SmartConnect,
    tradingsymbol: str,
    token: str,
    transaction_type: str,
    quantity: int,
    exchange: str,
    order_type: str = "MARKET",
    product_type: str = "INTRADAY",
) -> Optional[str]:
    """
    Places an order with retry logic for transient failures.
    Returns order_id if successful, None otherwise.
    """
    for attempt in range(MAX_RETRY_ATTEMPTS):
        try:
            resp = place_order(
                smart_api,
                tradingsymbol,
                token,
                transaction_type,
                quantity,
                exchange=exchange,
                order_type=order_type,
                product_type=product_type,
            )

            if is_order_successful(resp):
                order_id = resp.get("data", {}).get("orderid") or resp.get("orderid")
                if order_id:
                    logger.info(f"Order placed successfully (attempt {attempt + 1}): {order_id}")
                    return order_id
                else:
                    logger.warning(f"Order placed but no order_id returned (attempt {attempt + 1})")
                    return None

            error_msg = str(resp.get("message", "")).lower()

            # Don't retry on permanent errors
            if "insufficient funds" in error_msg or "insufficient balance" in error_msg:
                logger.error(f"Insufficient funds - not retrying: {error_msg}")
                return None

            # Check if it's a transient error worth retrying
            is_transient = any(keyword in error_msg for keyword in [
                'timeout', 'connection', 'network', 'temporary',
                'exceeding access rate', 'too many requests'
            ])

            if not is_transient and attempt < MAX_RETRY_ATTEMPTS - 1:
                logger.warning(f"Order failed (attempt {attempt + 1}): {error_msg}. Will retry...")

            if attempt < MAX_RETRY_ATTEMPTS - 1:
                delay = RETRY_INITIAL_DELAY * (attempt + 1)
                logger.info(f"Retrying in {delay:.0f}s...")
                time.sleep(delay)
            else:
                logger.error(f"All {MAX_RETRY_ATTEMPTS} attempts failed for {tradingsymbol}")
                return None

        except Exception as e:
            logger.error(f"Order placement exception (attempt {attempt + 1}): {e}")
            if attempt < MAX_RETRY_ATTEMPTS - 1:
                delay = RETRY_INITIAL_DELAY * (attempt + 1)
                logger.info(f"Retrying in {delay:.0f}s...")
                time.sleep(delay)
            else:
                return None

    return None


# ============================================================
# CANDLE HELPERS
# ============================================================

def _fetch_5m_bars(smart_api: SmartConnect, inst_config: Dict[str, Any], since_ts: Optional[str] = None) -> List[Dict[str, Any]]:
    """Fetches 5-minute spot candles; returns completed bars only.

    Args:
        smart_api: SmartConnect instance
        inst_config: Instrument configuration
        since_ts: Optional ISO timestamp - only fetch candles after this time
    """
    now = datetime.now()
    day_open = now.replace(hour=9, minute=15, second=0, microsecond=0)

    # Determine fetch range - only fetch new candles if since_ts provided
    if since_ts:
        try:
            from_dt = datetime.fromisoformat(since_ts)
            # Fetch a bit before since_ts to ensure we have the previous candle for pattern
            from_dt = from_dt - timedelta(minutes=5)
        except (ValueError, TypeError):
            from_dt = day_open
    else:
        from_dt = day_open

    try:
        res = smart_api.getCandleData({
            "exchange": inst_config["spot_exchange"],
            "symboltoken": str(inst_config["spot_token"]),
            "interval": PATTERN_CONFIG["candle_interval"],
            "fromdate": from_dt.strftime("%Y-%m-%d %H:%M"),
            "todate": now.strftime("%Y-%m-%d %H:%M"),
        })
    except Exception as e:
        logger.warning(f"5m candle fetch failed: {e}")
        return []
    candles = (res or {}).get("data") or []

    bars: List[Dict[str, Any]] = []
    for c in candles:
        try:
            start = datetime.fromisoformat(str(c[0])[:19])
        except (ValueError, TypeError):
            continue
        end = start + timedelta(minutes=5)
        if end > now:
            continue  # still forming — entries only after the candle closes
        bars.append({
            "end_ts": end.strftime("%Y-%m-%dT%H:%M"),
            "end_hhmm": end.strftime("%H:%M"),
            "end_dt": end,
            "open": float(c[1]),
            "high": float(c[2]),
            "low": float(c[3]),
            "close": float(c[4]),
        })
    bars.sort(key=lambda b: b["end_ts"])
    return bars


def _candle_metrics(bar: Dict[str, float]):
    o, h, l, c = bar["open"], bar["high"], bar["low"], bar["close"]
    rng = h - l
    if rng <= 0:
        return 0.0, 1.0, 0
    direction = 1 if c > o else (-1 if c < o else 0)
    body = abs(c - o)
    if direction > 0:
        wick = min(o, c) - l
    elif direction < 0:
        wick = h - max(o, c)
    else:
        wick = rng
    return body / rng, wick / rng, direction


def detect_pattern_explain(candles: List[Dict[str, Any]]) -> Tuple[Optional[str], str]:
    """
    Checks whether the last N candles form the entry pattern.
    Returns ("CE"|"PE"|None, reason) where reason explains the first
    failed check or confirms the match.
    """
    cfg = PATTERN_CONFIG
    min_candles = cfg["min_candles"]
    if len(candles) < min_candles:
        return None, f"need {min_candles} candles, have {len(candles)}"

    # Use the last N candles
    pattern_candles = candles[-min_candles:]
    signal_candle = pattern_candles[-1]
    first_candle = pattern_candles[0]

    body_ratio, wick_ratio, direction = _candle_metrics(signal_candle)
    if direction == 0:
        return None, "signal candle doji (O==C)"
    if body_ratio < cfg["body_min_ratio"]:
        return None, f"body {body_ratio:.0%} < {cfg['body_min_ratio']:.0%}"
    if wick_ratio > cfg["wick_max_ratio"]:
        return None, f"wick {wick_ratio:.0%} > {cfg['wick_max_ratio']:.0%}"

    # Signal candle must open near the previous candle's close
    prev_candle = pattern_candles[-2]
    open_gap = abs(signal_candle["open"] - prev_candle["close"])
    open_tol = max(prev_candle["close"] * cfg["open_gap_pct"], 0.05)
    if open_gap > open_tol:
        return None, f"open gap {open_gap:.1f} > tol {open_tol:.1f}"

    if direction > 0:
        # Bullish: all candles should be green, signal closes above first candle's high
        for i in range(len(pattern_candles) - 1):
            if pattern_candles[i]["close"] <= pattern_candles[i]["open"]:
                return None, "prior candle not green"
        if signal_candle["close"] <= first_candle["high"]:
            return None, f"close {signal_candle['close']:.1f} <= first high {first_candle['high']:.1f}"

        # Breakout distance filter: close must be >= breakout_distance_pct of first candle's range above its high
        first_range = first_candle["high"] - first_candle["low"]
        breakout_distance = first_range * cfg.get("breakout_distance_pct", 0.12)
        required_close = first_candle["high"] + breakout_distance
        if signal_candle["close"] < required_close:
            return None, f"close {signal_candle['close']:.1f} < breakout req {required_close:.1f}"

        # CE requirements: close near highest price (strong close)
        signal_range = signal_candle["high"] - signal_candle["low"]
        if signal_range > 0:
            close_position = (signal_candle["close"] - signal_candle["low"]) / signal_range
            # Close should be in top 20% of range (near high)
            if close_position < 0.80:
                return None, f"close pos {close_position:.0%} < 80%"
        return "CE", "bullish pattern match"

    # Bearish: all candles should be red, signal closes below first candle's low
    for i in range(len(pattern_candles) - 1):
        if pattern_candles[i]["close"] >= pattern_candles[i]["open"]:
            return None, "prior candle not red"
    if signal_candle["close"] >= first_candle["low"]:
        return None, f"close {signal_candle['close']:.1f} >= first low {first_candle['low']:.1f}"

    # Breakout distance filter: close must be >= breakout_distance_pct of first candle's range below its low
    first_range = first_candle["high"] - first_candle["low"]
    breakout_distance = first_range * cfg.get("breakout_distance_pct", 0.12)
    required_close = first_candle["low"] - breakout_distance
    if signal_candle["close"] > required_close:
        return None, f"close {signal_candle['close']:.1f} > breakdown req {required_close:.1f}"

    # PE requirements: close near lowest price (strong close)
    signal_range = signal_candle["high"] - signal_candle["low"]
    if signal_range > 0:
        close_position = (signal_candle["close"] - signal_candle["low"]) / signal_range
        # Close should be in bottom 20% of range (near low)
        if close_position > 0.20:
            return None, f"close pos {close_position:.0%} > 20%"
    return "PE", "bearish pattern match"


def detect_pattern(candles: List[Dict[str, Any]]) -> Optional[str]:
    """Returns "CE" (bullish), "PE" (bearish) or None."""
    return detect_pattern_explain(candles)[0]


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
# TRADE LOGGING
# ============================================================

def _trades_csv_path(instrument_name: str) -> Path:
    today = datetime.now().strftime("%Y-%m-%d")
    day_dir = DATA_DIR / today
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir / f"pattern_{instrument_name}.csv"


TRADE_FIELDS = [
    "date", "trade_no", "side", "pattern", "entry_time", "exit_time",
    "strike", "opt_type", "spot_entry", "spot_exit",
    "entry_premium", "exit_premium", "quantity", "pnl", "peak_pnl",
    "exit_reason", "hold_minutes", "c1", "c2", "exit_detail",
]


def record_trade(instrument_name: str, trade: Dict[str, Any]) -> None:
    path = _trades_csv_path(instrument_name)
    write_header = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=TRADE_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow(trade)


# ============================================================
# STRATEGY LOOP
# ============================================================

def run_pattern_strategy(
    smart_api: SmartConnect,
    instrument_name: str,
    lots: Optional[int] = None,
    x_factor: Optional[float] = None,
    paper_trade: bool = False,
) -> None:
    inst_config = INSTRUMENTS[instrument_name]
    risk = RISK_CONFIG
    cfg = PATTERN_CONFIG

    lots = int(lots if lots is not None else risk.get("lots", 12))
    x_factor = float(x_factor if x_factor is not None else risk.get("x_factor", 0.5))

    # ---- risk parameters (same values as the day-breakout strategy) ----
    fixed_loss_amount = float(risk.get("fixed_loss_amount", 0)) * x_factor
    enable_fixed_sl = bool(risk.get("enable_fixed_loss_sl", True)) and fixed_loss_amount > 0
    profit_threshold = float(risk.get("profit_threshold", 3000)) * x_factor
    min_profit_step = float(risk.get("min_profit_step", 2000)) * x_factor
    max_profit = float(risk.get("max_profit", 50000)) * x_factor
    daily_max_loss = float(risk.get("daily_max_loss", -10000)) * x_factor
    daily_max_profit = float(risk.get("daily_max_profit", 35000)) * x_factor
    max_daily_trades = int(risk.get("max_daily_trades", 4))
    max_hold_minutes = int(risk.get("max_position_hold_minutes", 120))
    exit_cooldowns = risk.get("exit_cooldown_minutes", {})
    sl_cooldown = int(risk.get("sl_cooldown_minutes", 45))
    max_consec_losses = int(risk.get("max_consecutive_losses", 3))
    consec_cooldown = int(risk.get("consecutive_loss_cooldown_minutes", 60))
    round_hour_cd = int(risk.get("profit_round_hour_cooldown_minutes", 60))

    # ---- day state ----
    day_pnl = 0.0
    trade_count = 0
    consec_losses = 0
    cooldown_until: Optional[datetime] = None
    day_stopped = False
    evaluated_end_ts: set = set()
    scrip_master = load_scrip_master()

    position: Optional[Dict[str, Any]] = None

    # Initialize WebSocket order update stream for real-time order status
    order_update_stream: Optional[OrderUpdateStream] = None
    if not paper_trade:
        try:
            order_update_stream = OrderUpdateStream(
                auth_token=smart_api.access_token,
                api_key=config.api_key.strip(),
                client_code=config.username,
                feed_token=smart_api.getfeedToken(),
            )
            order_update_stream.start()
            logger.info("Started Angel order-update WebSocket")
        except Exception as e:
            logger.warning(f"Failed to start order-update WebSocket: {e}")
            order_update_stream = None

    print(f"\n{'='*70}")
    print(f"  PATTERN STRATEGY — {inst_config['display_name']}")
    print(f"  Signal : 2 consecutive 5m candles (body>=50%, wick<=25%)")
    print(f"  Trade  : single ATM option leg, both sides allowed")
    print(f"  Window : {cfg['first_entry_hhmm']} -> {cfg['last_entry_hhmm']}, "
          f"EOD {cfg['eod_exit_hhmm']} (expiry day {cfg['expiry_exit_hhmm']})")
    print(f"  Size   : {lots} lot(s) x x_factor {x_factor}")
    print(f"{'='*70}\n")

    def _is_expiry_day(contract_expiry: Optional[str]) -> bool:
        if not contract_expiry:
            return False
        try:
            exp_date = datetime.strptime(contract_expiry, "%d%b%y").date()
            return datetime.now().date() == exp_date
        except Exception:
            return False

    _PENDING_ORDER_STATUSES = {
        "open", "pending", "new", "trigger pending", "trigger_pending",
        "untriggered", "put order req received",
    }
    _DEAD_ORDER_STATUSES = {"rejected", "cancelled", "canceled", "expired"}

    def _ws_order_status_text(order_id: str) -> str:
        """Latest order status seen on the Angel order-update WebSocket."""
        if order_update_stream is None:
            return ""
        try:
            _version, event = order_update_stream.snapshot(order_id)
        except Exception:
            return ""
        if not event:
            return ""
        return str(
            event.get("orderstatus", event.get("orderStatus", event.get("status", ""))) or ""
        ).strip().lower()

    def _order_executed(order_id: Optional[str], required_quantity: Optional[int] = None) -> bool:
        """Check if order is executed with retry logic for API delays."""
        if not order_id or paper_trade:
            return False

        # Status strings that indicate order is filled/executed
        executed_statuses = {
            "complete", "completed", "filled", "executed", "done",
            "success", "successful", "ok", "closed"
        }

        # Fast path: the order-update WebSocket already knows the status.
        ws_status = _ws_order_status_text(order_id)
        if ws_status in executed_statuses:
            logger.info(f"Order {order_id} confirmed executed via WebSocket: {ws_status}")
            return True
        if ws_status in _DEAD_ORDER_STATUSES:
            logger.warning(f"Order {order_id} is {ws_status} — not executed")
            return False

        # Retry logic for API delays (check up to 3 times with 1s delay)
        for attempt in range(3):
            try:
                status = get_order_status(smart_api, order_id)
                if status is None:
                    # Fall back to WebSocket once more before warning.
                    ws_status = _ws_order_status_text(order_id)
                    if ws_status in executed_statuses:
                        logger.info(f"Order {order_id} confirmed executed via WebSocket: {ws_status}")
                        return True
                    if attempt < 2:
                        time.sleep(1)
                        continue
                    logger.warning(f"Order status API returned None for {order_id} (attempt {attempt + 1})")
                    return False

                # Extract status from various possible response formats
                status_text = ""
                if isinstance(status, dict):
                    status_text = str(
                        status.get("orderstatus", "") or
                        status.get("orderStatus", "") or
                        status.get("status", "") or
                        status.get("order_status", "") or
                        status.get("state", "") or
                        ""
                    ).strip().lower()
                else:
                    status_text = str(status).strip().lower()

                # Pending orders (incl. untriggered SL) are simply not filled yet —
                # return quietly; the next poll cycle re-checks.
                if status_text in _PENDING_ORDER_STATUSES:
                    logger.debug(f"Order {order_id} pending ({status_text}) — not executed yet")
                    return False
                if status_text in _DEAD_ORDER_STATUSES:
                    logger.warning(f"Order {order_id} is {status_text} — not executed")
                    return False

                # Check if status indicates execution
                if status_text in executed_statuses:
                    if required_quantity is not None:
                        order_details = status if isinstance(status, dict) else {}
                        filled_quantity = int(
                            order_details.get("filledquantity", order_details.get("filledshares", order_details.get("filledQuantity", 0))) or 0
                        )
                        if filled_quantity < required_quantity:
                            if attempt == 0:
                                logger.debug(
                                    f"Order {order_id} partially filled: {filled_quantity}/{required_quantity}"
                                )
                            if attempt < 2:
                                time.sleep(1)
                            continue
                    logger.info(f"Order {order_id} confirmed executed: {status_text}")
                    return True

                # Unknown status — one debug line, keep polling.
                if attempt == 0:
                    logger.debug(f"Order {order_id} status: {status_text}")

                # Wait before retry
                if attempt < 2:
                    time.sleep(1)

            except Exception as e:
                logger.warning(f"Order status check failed for {order_id} (attempt {attempt + 1}): {e}")
                if attempt < 2:
                    time.sleep(1)

        ws_status = _ws_order_status_text(order_id)
        if ws_status in executed_statuses:
            logger.info(f"Order {order_id} confirmed executed via WebSocket: {ws_status}")
            return True
        logger.debug(f"Order {order_id} still pending after status checks (last ws status: {ws_status or 'none'})")
        return False

    def _wait_for_order_fill(order_id: str, timeout: int = 30, required_quantity: Optional[int] = None) -> bool:
        """Wait for order to be filled with timeout."""
        if not order_id or paper_trade:
            return False

        start_time = time.time()
        while time.time() - start_time < timeout:
            if _order_executed(order_id, required_quantity=required_quantity):
                return True
            time.sleep(1)

        logger.warning(f"Order {order_id} not filled within {timeout}s timeout")
        return False

    def _check_manual_exit(pos: Dict[str, Any]) -> bool:
        """
        Check if position was manually exited at broker.
        Returns True if position is no longer open at broker.
        """
        if paper_trade or pos is None:
            return False

        try:
            open_positions = get_open_positions(smart_api)
            if open_positions is None:
                logger.warning("Failed to fetch broker positions for manual exit check")
                return False

            # Check if our position is still open
            position_exists = False
            for broker_pos in open_positions:
                # Match by tradingsymbol or token
                if (broker_pos.get("tradingsymbol") == pos["tradingsymbol"] or
                    broker_pos.get("symboltoken") == pos["token"] or
                    broker_pos.get("token") == pos["token"]):
                    # Check if quantity is non-zero
                    net_qty = int(broker_pos.get("netqty", 0) or broker_pos.get("quantity", 0) or 0)
                    if net_qty != 0:
                        position_exists = True
                        break

            if not position_exists:
                logger.info(f"Position {pos['tradingsymbol']} not found at broker - manual exit detected")
                return True

            return False

        except Exception as e:
            logger.error(f"Error checking manual exit for {pos['tradingsymbol']}: {e}")
            return False

    def _handle_manual_exit(pos: Dict[str, Any]) -> None:
        """Handle manual exit - record it and continue with next pattern."""
        nonlocal position

        # Try to get exit price from broker or use last known LTP
        exit_price = pos.get("last_ltp") or pos.get("entry_price", 0.0)

        # Record the exit
        _record_exit(pos, "MANUAL_EXIT", exit_price)
        position = None

        logger.info(f"Manual exit recorded for {pos['tradingsymbol']} - waiting for next pattern")

    def _square_off(reason: str, exit_price: Optional[float] = None, skip_sell: bool = False, detail: str = "") -> None:
        """Cancels the broker SL (if any) and market-sells the position."""
        nonlocal position
        pos = position
        if pos is None:
            return
        sl_filled = False
        if pos.get("sl_order_id") and not paper_trade:
            if _order_executed(pos["sl_order_id"]):
                sl_filled = True
            else:
                cancel_order(smart_api, pos["sl_order_id"])
                # Give the exchange a moment; do not double-sell if the SL filled.
                for _ in range(3):
                    if _order_executed(pos["sl_order_id"]):
                        sl_filled = True
                        break
                    time.sleep(1)
            if sl_filled:
                exit_price = pos["sl_trigger"] or exit_price
        if paper_trade or exit_price is None:
            exit_price = pos.get("last_ltp") or pos["entry_price"]

        # If SL filled or skipping sell, we can record exit directly
        if sl_filled or skip_sell or paper_trade:
            _record_exit(pos, reason, exit_price, detail=detail)
            position = None
            return

        # Place SELL order and verify execution before recording exit
        sell_order_id = _place_order_with_retry(
            smart_api,
            pos["tradingsymbol"],
            pos["token"],
            "SELL",
            pos["quantity"],
            exchange=pos["exchange"],
            order_type="MARKET",
            product_type="INTRADAY",
        )

        # Verify order was placed successfully
        if sell_order_id is None:
            logger.error(f"SELL order failed for {pos['tradingsymbol']} — NOT recording exit, position may still be open")
            return  # Don't record exit - position might still be open at broker

        # Wait for order to be filled
        if not _wait_for_order_fill(sell_order_id, timeout=30):
            logger.error(f"SELL order {sell_order_id} not confirmed filled — NOT recording exit, position may still be open")
            return  # Don't record exit - position might still be open at broker

        # Order confirmed filled - safe to record exit
        _record_exit(pos, reason, exit_price, detail=detail)
        position = None

    def _record_exit(pos: Dict[str, Any], reason: str, exit_price: float, detail: str = "") -> None:
        nonlocal day_pnl, trade_count, consec_losses, cooldown_until, day_stopped
        pnl = (exit_price - pos["entry_price"]) * pos["quantity"]
        now = datetime.now()
        trade = {
            "date": now.strftime("%Y-%m-%d"),
            "trade_no": trade_count + 1,
            "side": pos["side"],
            "pattern": pos["pattern"],
            "entry_time": pos["entry_time"],
            "exit_time": now.strftime("%H:%M"),
            "strike": pos["strike"],
            "opt_type": pos["opt_type"],
            "spot_entry": pos["spot_entry"],
            "spot_exit": pos.get("spot_exit", 0.0),
            "entry_premium": pos["entry_price"],
            "exit_premium": exit_price,
            "quantity": pos["quantity"],
            "pnl": pnl,
            "peak_pnl": pos["peak_pnl"],
            "exit_reason": reason,
            "exit_detail": detail,
            "hold_minutes": int((now - pos["entry_dt"]).total_seconds() // 60),
            "c1": pos["c1_desc"],
            "c2": pos["c2_desc"],
        }
        record_trade(instrument_name, trade)
        trade_count += 1
        day_pnl += pnl
        pos["pnl"] = pnl
        suffix = f" | {detail}" if detail else ""
        logger.info(
            f"EXIT {pos['side']} {pos['tradingsymbol']} | reason={reason} | "
            f"entry={pos['entry_price']:.2f} exit={exit_price:.2f} | P&L={pnl:+,.2f} | day={day_pnl:+,.2f}{suffix}"
        )
        print(f"[EXIT] {reason} | P&L {pnl:+,.2f} | Day {day_pnl:+,.2f}{suffix}")

        if pnl < 0:
            consec_losses += 1
        else:
            consec_losses = 0

        cd = exit_cooldowns.get(reason, exit_cooldowns.get("MANUAL_EXIT", 5))
        reason_l = reason.lower()
        if pnl < 0 and ("loss" in reason_l or "stop" in reason_l):
            cd = max(cd, sl_cooldown)
        if consec_losses >= max_consec_losses:
            cd = max(cd, consec_cooldown)
        if pnl > 0 and now.strftime("%H:%M").endswith(":00"):
            cd = max(cd, round_hour_cd)
        if 0 < cd < 9000:
            cooldown_until = now + timedelta(minutes=cd)

        if day_pnl <= daily_max_loss or day_pnl >= daily_max_profit or trade_count >= max_daily_trades:
            day_stopped = True
            logger.warning(f"Daily limit reached (P&L {day_pnl:+,.2f}, trades {trade_count}) — no more entries today")

    def _candle_decision(idx: int) -> str:
        """Short reason appended to each completed 5m candle log line."""
        bar = all_bars[idx]
        if position is not None:
            return "position open - no new entry"
        if bar["end_ts"] in evaluated_end_ts:
            return "already evaluated"
        if day_stopped or trade_count >= max_daily_trades:
            return "daily limit reached"
        if cooldown_until is not None and datetime.now() < cooldown_until:
            return f"cooldown until {cooldown_until.strftime('%H:%M')}"
        if bar["end_hhmm"] < cfg["first_entry_hhmm"] or bar["end_hhmm"] >= cfg["last_entry_hhmm"]:
            return f"outside entry window {cfg['first_entry_hhmm']}-{cfg['last_entry_hhmm']}"
        window = all_bars[max(0, idx - cfg["min_candles"] + 1): idx + 1]
        side, reason = detect_pattern_explain(window)
        if side:
            filter_minutes = RECENT_RANGE_FILTER_MINUTES.get(instrument_name)
            if filter_minutes is not None and not _passes_recent_range_filter(all_bars, idx, side, filter_minutes):
                return f"no trade: recent {filter_minutes}m range filter"
            return f"signal {side}: {reason}"
        return f"no trade: {reason}"

    def _try_enter(bars: List[Dict[str, Any]]) -> None:
        nonlocal position
        min_candles = cfg["min_candles"]
        if len(bars) < min_candles:
            return
        idx = len(bars) - 1
        pattern_candles = bars[-min_candles:]
        c2 = pattern_candles[-1]
        if c2["end_ts"] in evaluated_end_ts:
            return
        evaluated_end_ts.add(c2["end_ts"])

        now = datetime.now()
        now_hhmm = now.strftime("%H:%M")
        if day_stopped or trade_count >= max_daily_trades:
            return
        if cooldown_until is not None and now < cooldown_until:
            return
        if c2["end_hhmm"] < cfg["first_entry_hhmm"] or c2["end_hhmm"] >= cfg["last_entry_hhmm"]:
            return

        # Pattern detection using the provided candles
        side = detect_pattern(pattern_candles)
        if side is None:
            return
        filter_minutes = RECENT_RANGE_FILTER_MINUTES.get(instrument_name)
        if filter_minutes is not None and not _passes_recent_range_filter(bars, idx, side, filter_minutes):
            return

        spot = c2["close"]
        strike = int(round(spot / inst_config["strike_step"]) * inst_config["strike_step"])
        logger.info(f"ENTRY ATTEMPT {side} based on {c2['end_hhmm']} candle close {spot:.2f} (strike {strike})")
        contract = find_option_contract(
            symbol_base=inst_config["name"],
            exchange=inst_config["option_exchange"],
            strike=strike,
            option_type=side,
            scrip_master=scrip_master,
        )
        if not contract:
            logger.warning(f"ENTRY SKIPPED: no option contract for {side} {strike}")
            return

        lot_size = int(contract.get("lot_size") or 0) or get_instrument_lot_size(
            inst_config["name"], inst_config["option_exchange"]
        )
        quantity = int(round(lots * lot_size * x_factor))
        quantity = max(lot_size, (quantity // lot_size) * lot_size)

        entry_ltp = get_ltp(
            smart_api, contract["token"], contract["tradingsymbol"],
            exchange=contract["exchange"], last_price=0.0,
        )
        if entry_ltp <= 0:
            logger.warning(f"ENTRY SKIPPED: could not fetch option LTP for {contract['tradingsymbol']}")
            return

        sl_trigger = None
        sl_order_id = None
        if enable_fixed_sl and quantity > 0:
            raw = entry_ltp - (fixed_loss_amount / quantity)
            if raw > 0:
                sl_trigger = round_price_up_to_tick(raw)

        if not paper_trade:
            order_id = _place_order_with_retry(
                smart_api,
                contract["tradingsymbol"],
                contract["token"],
                "BUY",
                quantity,
                exchange=contract["exchange"],
                order_type="MARKET",
                product_type="INTRADAY",
            )
            if order_id is None:
                logger.error(f"ENTRY FAILED: BUY order failed for {contract['tradingsymbol']} — no position opened")
                return

            # Verify BUY order was filled before creating position
            if not _wait_for_order_fill(order_id, timeout=30, required_quantity=quantity):
                logger.error(
                    f"ENTRY FAILED: BUY order {order_id} for {contract['tradingsymbol']} "
                    f"not confirmed filled with quantity {quantity} — NOT creating position"
                )
                return

            if sl_trigger is not None:
                sl_order_id = place_stop_loss_order(
                    smart_api, contract["tradingsymbol"], contract["token"],
                    "SELL", quantity, sl_trigger,
                    exchange=contract["exchange"], product_type="INTRADAY",
                )
        else:
            print(f"[PAPER] BUY {quantity} {contract['tradingsymbol']} @ {entry_ltp:.2f} (SL trigger {sl_trigger})")

        # Get all candles for description
        candle_count = cfg["min_candles"]
        c1_desc = " | ".join([f"{c['end_hhmm']} O{c['open']:.1f} H{c['high']:.1f} L{c['low']:.1f} C{c['close']:.1f}" for c in pattern_candles[:-1]])
        c2_desc = f"{pattern_candles[-1]['end_hhmm']} O{pattern_candles[-1]['open']:.1f} H{pattern_candles[-1]['high']:.1f} L{pattern_candles[-1]['low']:.1f} C{pattern_candles[-1]['close']:.1f}"

        pattern_name = f"BULLISH_{candle_count}C" if side == "CE" else f"BEARISH_{candle_count}C"
        position = {
            "side": side,
            "pattern": pattern_name,
            "strike": strike,
            "opt_type": side,
            "tradingsymbol": contract["tradingsymbol"],
            "token": contract["token"],
            "exchange": contract["exchange"],
            "expiry": contract.get("expiry"),
            "quantity": quantity,
            "entry_price": entry_ltp,
            "entry_time": now.strftime("%H:%M"),
            "entry_dt": now,
            "spot_entry": spot,
            "spot_exit": spot,
            "sl_trigger": sl_trigger,
            "sl_order_id": sl_order_id,
            "peak_pnl": 0.0,
            "last_ltp": entry_ltp,
            "c1_desc": c1_desc,
            "c2_desc": c2_desc,
        }
        logger.info(
            f"ENTRY {side} {contract['tradingsymbol']} qty={quantity} @ {entry_ltp:.2f} "
            f"(spot {spot:.1f}, strike {strike}, SL trigger {sl_trigger})"
        )
        print(f"[ENTRY] {side} {contract['tradingsymbol']} x{quantity} @ {entry_ltp:.2f}")

    def _manage_position(bars: List[Dict[str, Any]]) -> None:
        nonlocal position
        pos = position
        if pos is None:
            return
        now = datetime.now()

        # Broker-side SL executed?
        if pos.get("sl_order_id") and _order_executed(pos["sl_order_id"]):
            _square_off("EXIT_MAX_LOSS", exit_price=pos["sl_trigger"] or pos["last_ltp"],
                        detail=f"broker SL order {pos['sl_order_id']} filled @ trigger {pos['sl_trigger']:.2f}")
            return

        # Check for manual exit (position closed externally at broker)
        if _check_manual_exit(pos):
            _handle_manual_exit(pos)
            return

        ltp = get_ltp(smart_api, pos["token"], pos["tradingsymbol"],
                      exchange=pos["exchange"], last_price=pos["last_ltp"])
        if ltp > 0:
            pos["last_ltp"] = ltp
        if bars:
            pos["spot_exit"] = bars[-1]["close"]

        pnl = (pos["last_ltp"] - pos["entry_price"]) * pos["quantity"]
        pos["peak_pnl"] = max(pos["peak_pnl"], pnl)
        hold_min = (now - pos["entry_dt"]).total_seconds() / 60.0
        now_hhmm = now.strftime("%H:%M")

        # Daily loss/profit limits (includes open P&L)
        if day_pnl + pnl <= daily_max_loss:
            _square_off("EXIT_DAILY_MAX_LOSS",
                        detail=f"day {day_pnl:+,.2f} + open {pnl:+,.2f} <= limit {daily_max_loss:+,.2f}")
            return
        if day_pnl + pnl >= daily_max_profit:
            _square_off("EXIT_DAILY_MAX_PROFIT",
                        detail=f"day {day_pnl:+,.2f} + open {pnl:+,.2f} >= limit {daily_max_profit:+,.2f}")
            return

        # EOD / expiry-day square-off
        eod = cfg["expiry_exit_hhmm"] if _is_expiry_day(pos.get("expiry")) else cfg["eod_exit_hhmm"]
        if now_hhmm >= eod:
            _square_off("EXIT_EOD_SQUARE_OFF" if now_hhmm >= "15:10" else "EXIT_EOD",
                        detail=f"time {now_hhmm} >= {eod}" + (" (expiry day)" if _is_expiry_day(pos.get("expiry")) else ""))
            return

        # Fixed-loss SL: broker order is primary; software check is the
        # fallback if the SL order failed to place or hasn't synced yet.
        if pos.get("sl_trigger") is not None and pos["last_ltp"] <= pos["sl_trigger"]:
            _square_off("EXIT_MAX_LOSS",
                        detail=f"ltp {pos['last_ltp']:.2f} <= SL trigger {pos['sl_trigger']:.2f}")
            return

        # Max hold
        if hold_min >= max_hold_minutes:
            _square_off("EXIT_MAX_HOLD",
                        detail=f"held {hold_min:.0f}m >= {max_hold_minutes}m")
            return

        # Trailing profit
        if pos["peak_pnl"] >= profit_threshold:
            floor = pos["peak_pnl"] - min_profit_step
            if pnl < floor:
                _square_off("EXIT_TRAILING_PROFIT",
                            detail=f"peak {pos['peak_pnl']:+,.2f} - step {min_profit_step:,.2f} = floor {floor:+,.2f}; now {pnl:+,.2f}")
                return

        # Max profit
        if pnl >= max_profit:
            _square_off("EXIT_MAX_PROFIT",
                        detail=f"pnl {pnl:+,.2f} >= cap {max_profit:+,.2f}")
            return

    # ---- main loop ----
    now_hhmm = datetime.now().strftime("%H:%M")
    if now_hhmm >= cfg["market_close_hhmm"]:
        print(f"[!] Market is closed (now {now_hhmm}, close {cfg['market_close_hhmm']}).")
        print("    Pattern strategy only trades during market hours — exiting.")
        return
    if now_hhmm < cfg["market_open_hhmm"]:
        print(f"[*] Market not open yet (now {now_hhmm}). Waiting for {cfg['market_open_hhmm']}...")

    print("[*] Pattern strategy running. Ctrl+C to stop.\n")
    last_fetched_ts: Optional[str] = None
    all_bars: List[Dict[str, Any]] = []  # Cache all bars for pattern detection
    # First 5m candle (09:15-09:20) completes at 09:20; after that one bar
    # completes every 5 minutes. Only call the candle API near those times —
    # polling every 15s between boundaries wastes calls and trips rate limits.
    open_h, open_m = (int(x) for x in cfg["market_open_hhmm"].split(":"))
    market_open_dt = datetime.now().replace(hour=open_h, minute=open_m, second=0, microsecond=0)
    next_candle_fetch = market_open_dt + timedelta(minutes=5, seconds=3)

    while True:
        now = datetime.now()
        now_hhmm = now.strftime("%H:%M")

        if now_hhmm >= cfg["market_close_hhmm"]:
            if position is not None:
                _square_off("MARKET_CLOSE", detail=f"market close {cfg['market_close_hhmm']} reached")
            print(f"[+] Market closed ({now_hhmm}). Day complete. Trades: {trade_count} | Day P&L: {day_pnl:+,.2f}")
            break

        # Don't call the candle API before market open — no candles exist yet.
        if now_hhmm < cfg["market_open_hhmm"]:
            time.sleep(POLL_INTERVAL)
            continue

        new_bars: List[Dict[str, Any]] = []
        if now >= next_candle_fetch:
            # Fetch only new candles since last check (reduces API calls)
            prev_last_ts = last_fetched_ts
            new_bars = _fetch_5m_bars(smart_api, inst_config, since_ts=last_fetched_ts)

            if new_bars:
                # Update cache with new bars
                existing_ts = {b["end_ts"] for b in all_bars}
                added_ts = set()
                for bar in new_bars:
                    if bar["end_ts"] not in existing_ts:
                        all_bars.append(bar)
                        existing_ts.add(bar["end_ts"])
                        added_ts.add(bar["end_ts"])
                all_bars.sort(key=lambda b: b["end_ts"])
                for i, bar in enumerate(all_bars):
                    if bar["end_ts"] not in added_ts:
                        continue
                    logger.info(
                        f"5m Candle @ {bar['end_hhmm']} - "
                        f"O:{bar['open']:.2f} H:{bar['high']:.2f} "
                        f"L:{bar['low']:.2f} C:{bar['close']:.2f} | "
                        f"{_candle_decision(i)}"
                    )
                last_fetched_ts = all_bars[-1]["end_ts"]

            if all_bars and all_bars[-1]["end_ts"] != prev_last_ts:
                # Next bar completes 5 minutes after the newest one we have.
                next_candle_fetch = all_bars[-1]["end_dt"] + timedelta(minutes=5, seconds=3)
            else:
                # No new bar yet (API lag) — retry in 30s instead of every poll.
                next_candle_fetch = now + timedelta(seconds=30)

        # Use cached bars for position management and pattern detection
        bars = all_bars

        if position is not None:
            _manage_position(bars)
        else:
            # Evaluate only the newest completed bar for a fresh pattern.
            if bars:
                newest = bars[-1]
                if newest["end_ts"] not in evaluated_end_ts:
                    _try_enter(bars)

        time.sleep(POLL_INTERVAL)

    print(f"\n[+] Day complete. Trades: {trade_count} | Day P&L: {day_pnl:+,.2f}")

    # Cleanup WebSocket connection
    if order_update_stream is not None:
        try:
            order_update_stream.close()
            logger.info("Closed Angel order-update WebSocket")
        except Exception as e:
            logger.warning(f"Error closing order-update WebSocket: {e}")


# ============================================================
# ENTRY POINT
# ============================================================

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Pattern Strategy (5m candle patterns)")
    parser.add_argument("--instrument", "-i", choices=list(INSTRUMENTS.keys()),
                        default="BANKNIFTY", help="Instrument to trade")
    parser.add_argument("--lots", "-l", type=int, default=None, help="Lots per trade")
    parser.add_argument("--x-factor", type=float, default=None, help="Risk/size multiplier")
    parser.add_argument("--paper", action="store_true", help="Paper trade mode (no orders)")
    args = parser.parse_args()

    smart_api = login_smart_api()
    try:
        run_pattern_strategy(smart_api, args.instrument, args.lots, args.x_factor, args.paper)
    except KeyboardInterrupt:
        print("\n[!] Stopped by user.")


if __name__ == "__main__":
    main()
