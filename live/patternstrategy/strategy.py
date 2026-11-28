"""
Pattern Strategy Engine — live trading loop.

Watches completed 5-minute spot candles. When the last two completed
candles form the configured pattern (see config.PATTERN_CONFIG), buys a
single ATM option leg (CE on bullish, PE on bearish). Both sides are
allowed; after an exit a new pattern can trigger a new entry subject to
the day-breakout risk rules (config.RISK_CONFIG).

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
from typing import Dict, Any, List, Optional

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from SmartApi.smartConnect import SmartConnect

from live.patternstrategy.config import (
    INSTRUMENTS,
    PATTERN_CONFIG,
    RISK_CONFIG,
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
)
from live.daybreakout.contract_finder import (
    load_scrip_master,
    find_option_contract,
    get_instrument_lot_size,
)

POLL_INTERVAL = PATTERN_CONFIG["poll_interval_seconds"]


# ============================================================
# CANDLE HELPERS
# ============================================================

def _fetch_5m_bars(smart_api: SmartConnect, inst_config: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetches today's 5-minute spot candles; returns completed bars only."""
    now = datetime.now()
    day_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
    try:
        res = smart_api.getCandleData({
            "exchange": inst_config["spot_exchange"],
            "symboltoken": str(inst_config["spot_token"]),
            "interval": PATTERN_CONFIG["candle_interval"],
            "fromdate": day_open.strftime("%Y-%m-%d %H:%M"),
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


def detect_pattern(c1: Dict[str, Any], c2: Dict[str, Any]) -> Optional[str]:
    """
    Same rules as backtest_pattern.detect_pattern.
    Returns "CE" (bullish), "PE" (bearish) or None.
    """
    body_ratio, wick_ratio, direction = _candle_metrics(c2)
    if direction == 0:
        return None
    if body_ratio < PATTERN_CONFIG["body_min_ratio"]:
        return None
    if wick_ratio > PATTERN_CONFIG["wick_max_ratio"]:
        return None

    open_gap = abs(c2["open"] - c1["close"])
    open_tol = max(c1["close"] * PATTERN_CONFIG["open_gap_pct"], 0.05)
    if open_gap > open_tol:
        return None

    if direction > 0:
        if c1["close"] <= c1["open"]:
            return None
        if c2["close"] <= c1["high"]:
            return None
        return "CE"

    if c1["close"] >= c1["open"]:
        return None
    if c2["close"] >= c1["low"]:
        return None
    return "PE"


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
    "exit_reason", "hold_minutes", "c1", "c2",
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

    def _order_executed(order_id: Optional[str]) -> bool:
        if not order_id or paper_trade:
            return False
        status = get_order_status(smart_api, order_id)
        text = str((status or {}).get("status", "")).strip().lower()
        return text in ("complete", "completed", "filled", "executed")

    def _square_off(reason: str, exit_price: Optional[float] = None, skip_sell: bool = False) -> None:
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
        if sl_filled or skip_sell or paper_trade:
            pass
        else:
            place_order(
                smart_api,
                pos["tradingsymbol"],
                pos["token"],
                "SELL",
                pos["quantity"],
                exchange=pos["exchange"],
                order_type="MARKET",
                product_type="INTRADAY",
            )
        _record_exit(pos, reason, exit_price)
        position = None

    def _record_exit(pos: Dict[str, Any], reason: str, exit_price: float) -> None:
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
            "hold_minutes": int((now - pos["entry_dt"]).total_seconds() // 60),
            "c1": pos["c1_desc"],
            "c2": pos["c2_desc"],
        }
        record_trade(instrument_name, trade)
        trade_count += 1
        day_pnl += pnl
        pos["pnl"] = pnl
        logger.info(
            f"EXIT {pos['side']} {pos['tradingsymbol']} | reason={reason} | "
            f"entry={pos['entry_price']:.2f} exit={exit_price:.2f} | P&L={pnl:+,.2f} | day={day_pnl:+,.2f}"
        )
        print(f"[EXIT] {reason} | P&L {pnl:+,.2f} | Day {day_pnl:+,.2f}")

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

    def _try_enter(bars: List[Dict[str, Any]]) -> None:
        nonlocal position
        if len(bars) < 2:
            return
        c1, c2 = bars[-2], bars[-1]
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

        side = detect_pattern(c1, c2)
        if side is None:
            return

        spot = c2["close"]
        strike = int(round(spot / inst_config["strike_step"]) * inst_config["strike_step"])
        contract = find_option_contract(
            symbol_base=inst_config["name"],
            exchange=inst_config["option_exchange"],
            strike=strike,
            option_type=side,
            scrip_master=scrip_master,
        )
        if not contract:
            logger.warning(f"No option contract for {side} {strike} — skipping entry")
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
            logger.warning("Could not fetch option LTP — skipping entry")
            return

        sl_trigger = None
        sl_order_id = None
        if enable_fixed_sl and quantity > 0:
            raw = entry_ltp - (fixed_loss_amount / quantity)
            if raw > 0:
                sl_trigger = round_price_up_to_tick(raw)

        if not paper_trade:
            resp = place_order(
                smart_api, contract["tradingsymbol"], contract["token"],
                "BUY", quantity, exchange=contract["exchange"],
                order_type="MARKET", product_type="INTRADAY",
            )
            if not is_order_successful(resp):
                logger.error(f"BUY order failed for {contract['tradingsymbol']} — no position opened")
                return
            if sl_trigger is not None:
                sl_order_id = place_stop_loss_order(
                    smart_api, contract["tradingsymbol"], contract["token"],
                    "SELL", quantity, sl_trigger,
                    exchange=contract["exchange"], product_type="INTRADAY",
                )
        else:
            print(f"[PAPER] BUY {quantity} {contract['tradingsymbol']} @ {entry_ltp:.2f} (SL trigger {sl_trigger})")

        position = {
            "side": side,
            "pattern": "BULLISH_2C" if side == "CE" else "BEARISH_2C",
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
            "c1_desc": f"{c1['end_hhmm']} O{c1['open']:.1f} H{c1['high']:.1f} L{c1['low']:.1f} C{c1['close']:.1f}",
            "c2_desc": f"{c2['end_hhmm']} O{c2['open']:.1f} H{c2['high']:.1f} L{c2['low']:.1f} C{c2['close']:.1f}",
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
            _square_off("EXIT_MAX_LOSS", exit_price=pos["sl_trigger"] or pos["last_ltp"])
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
            _square_off("EXIT_DAILY_MAX_LOSS")
            return
        if day_pnl + pnl >= daily_max_profit:
            _square_off("EXIT_DAILY_MAX_PROFIT")
            return

        # EOD / expiry-day square-off
        eod = cfg["expiry_exit_hhmm"] if _is_expiry_day(pos.get("expiry")) else cfg["eod_exit_hhmm"]
        if now_hhmm >= eod:
            _square_off("EXIT_EOD_SQUARE_OFF" if now_hhmm >= "15:10" else "EXIT_EOD")
            return

        # Fixed-loss SL: broker order is primary; software check is the
        # fallback if the SL order failed to place or hasn't synced yet.
        if pos.get("sl_trigger") is not None and pos["last_ltp"] <= pos["sl_trigger"]:
            _square_off("EXIT_MAX_LOSS")
            return

        # Max hold
        if hold_min >= max_hold_minutes:
            _square_off("EXIT_MAX_HOLD")
            return

        # Trailing profit
        if pos["peak_pnl"] >= profit_threshold:
            floor = pos["peak_pnl"] - min_profit_step
            if pnl < floor:
                _square_off("EXIT_TRAILING_PROFIT")
                return

        # Max profit
        if pnl >= max_profit:
            _square_off("EXIT_MAX_PROFIT")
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
    while True:
        now = datetime.now()
        now_hhmm = now.strftime("%H:%M")

        if now_hhmm >= cfg["market_close_hhmm"]:
            if position is not None:
                _square_off("MARKET_CLOSE")
            print(f"[+] Market closed ({now_hhmm}). Day complete. Trades: {trade_count} | Day P&L: {day_pnl:+,.2f}")
            break

        bars = _fetch_5m_bars(smart_api, inst_config)

        if position is not None:
            _manage_position(bars)
        else:
            # Evaluate only the newest completed bar for a fresh pattern.
            new_bars = [b for b in bars if b["end_ts"] not in evaluated_end_ts]
            if new_bars:
                newest = new_bars[-1]
                idx = next((i for i, b in enumerate(bars) if b["end_ts"] == newest["end_ts"]), -1)
                if idx >= 1:
                    # mark intermediate bars evaluated without signalling on them
                    for b in new_bars[:-1]:
                        evaluated_end_ts.add(b["end_ts"])
                    _try_enter([bars[idx - 1], newest])

        time.sleep(POLL_INTERVAL)

    print(f"\n[+] Day complete. Trades: {trade_count} | Day P&L: {day_pnl:+,.2f}")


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
