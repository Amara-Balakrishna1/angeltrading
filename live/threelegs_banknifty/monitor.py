"""
15-Minute P&L Monitor for 3-Leg Options Strategy.
Threaded monitor that checks P&L every 15 minutes and handles:
- Day-low break detection (09:15 open -> now)
- Opposite-side position reversal instead of booking a loss
- Dynamic spread adjustment
- Leg 1 (Spread 1 short) and Leg 2 (Spread 2 short) exit when their own loss exceeds the configured limit
- Risk stops are checked every 5 minutes, including during the 10:00-11:00 pause
- ATM long leg exits on a trailing profit floor (3k threshold / 2k step) only after BOTH spreads are stopped
- Hedge leg exits when its own loss exceeds the configured hedge stop-loss
- Hedging at 11:00
- Hard stop-loss
- Exit at 15:10
"""

import sys
from pathlib import Path

# Add parent directory to path for imports
ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import time
import threading
from datetime import datetime
from dataclasses import dataclass, field
from typing import Dict, Any, List, Optional, Tuple

from SmartApi.smartConnect import SmartConnect
from live.threelegs_banknifty.config import (
    INSTRUMENT_CONFIG,
    MONITORING_TIMES,
    STOP_CHECK_TIMES,
    SPOT_SAMPLE_TIMES,
    EXIT_TIME,
    RISK_CONFIG,
    REVERSAL_CONFIG,
)
from live.threelegs_banknifty.logger import logger
from live.threelegs_banknifty.executor import (
    get_ltp,
    place_order,
    get_open_positions,
    square_off_all,
    is_order_successful,
    place_stop_loss_order,
    cancel_order,
    get_order_status,
    round_price_up_to_tick,
)
from live.threelegs_banknifty.instrument_map import download_instrument_map, find_expiry_and_strikes


@dataclass
class PositionState:
    """Tracks the state of the 3-leg position."""
    # Entry data
    entry_time: str
    side: str  # "CE" or "PE"
    atm_strike: int
    strike_1: int
    strike_2: int
    hedge_strike: int
    hedge_type: str
    lot_size: int
    lots: int
    total_quantity: int
    exchange: str

    # Contract info
    atm_token: str
    atm_symbol: str
    strike_1_token: str
    strike_1_symbol: str
    strike_2_token: str
    strike_2_symbol: str
    hedge_token: str
    hedge_symbol: str

    # Entry prices
    atm_entry_price: float
    strike_1_entry_price: float
    strike_2_entry_price: float

    # Current state
    current_spread_2: int
    current_strike_2_token: str
    current_strike_2_symbol: str
    current_strike_2_entry_price: float

    # Third leg toggle. False runs the strategy as 2-leg (ATM + Spread 1).
    spread_2_enabled: bool = True

    # Hedge state
    hedge_bought: bool = False
    hedge_entry_price: Optional[float] = None
    hedge_buy_time: Optional[str] = None
    hedge_quantity: Optional[int] = None

    # Hedge early-exit state (separate hedge stop-loss)
    hedge_exited: bool = False
    hedge_exit_time: Optional[str] = None
    hedge_exit_pnl: Optional[float] = None
    # Broker-side STOPLOSS_LIMIT order placed right after the hedge is bought
    hedge_sl_order_id: Optional[str] = None
    hedge_sl_trigger_price: Optional[float] = None

    # Broker-side basket SL orders on the short legs (hard backstop at
    # broker_sl_multiplier x the day stop). leg name -> order details.
    basket_sl_orders: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Short leg ("leg_1"/"leg_2") whose broker SL executed, if any.
    basket_sl_fired: Optional[str] = None

    # Order IDs
    atm_order_id: Optional[str] = None
    strike_1_order_id: Optional[str] = None
    strike_2_order_id: Optional[str] = None
    hedge_order_id: Optional[str] = None

    # Exit state
    exit_triggered: bool = False
    exit_time: Optional[str] = None
    exit_reason: Optional[str] = None

    # Hedge-only tracking after a stop-loss day exit: the main legs are
    # squared off, but the hedge leg stays open and is monitored until its
    # own stop-loss or the 15:10 close.
    stop_loss_exit: bool = False
    post_exit_main_pnl: Optional[float] = None
    hedge_only_mode: bool = False

    # Leg 1 (Spread 1 short) early-exit state
    strike_1_exited: bool = False
    strike_1_exit_time: Optional[str] = None
    strike_1_exit_pnl: Optional[float] = None

    # Leg 2 (Spread 2 short) early-exit state
    strike_2_exited: bool = False
    strike_2_exit_time: Optional[str] = None
    strike_2_exit_pnl: Optional[float] = None

    # ATM (long) trailing-profit state
    atm_exited: bool = False
    atm_exit_time: Optional[str] = None
    atm_exit_pnl: Optional[float] = None
    atm_max_pnl: float = 0.0
    atm_locked_profit: Optional[float] = None

    # P&L tracking
    max_pnl: float = 0.0
    min_pnl: float = 0.0
    last_pnl: float = 0.0  # most recent total P&L (incl. hedge), used as final P&L
    # Whole-basket trailing profit: peak total P&L -> ratcheted floor.
    # Armed from entry (unlike the ATM trail, which waits for the shorts).
    basket_max_pnl: float = 0.0
    basket_locked_profit: Optional[float] = None
    # Realized P&L from buying back Spread 2 legs during dynamic adjustments.
    # Without this, rebasing the entry price to the new strike erases the
    # loss/gain on the leg that was closed.
    spread_2_realized_pnl: float = 0.0

    # Day-low break / opposite-position reversal state
    day_low_broken: bool = False
    day_low: Optional[float] = None
    reversal_count: int = 0
    reversed: bool = False
    reversal_time: Optional[str] = None
    reversal_reason: Optional[str] = None

    # Underlying index tracking: spot LTP is sampled every
    # SPOT_SAMPLE_INTERVAL_MINUTES during the monitor loop so the day's
    # instrument movement is recorded alongside the position P&L.
    spot_entry_price: Optional[float] = None
    spot_ltp: Optional[float] = None
    spot_history: List[Dict[str, Any]] = field(default_factory=list)

    # Pending hedge: a hedge trigger fired but the spot had not broken the
    # day's extreme in the hedge's favor yet; retried at every check.
    hedge_pending: bool = False
    hedge_pending_reason: Optional[str] = None


class HourlyMonitor:
    """
    Threaded 15-minute P&L monitor for the 3-leg strategy.
    Wakes at each MONITORING_TIMES boundary and checks P&L.
    If the loss threshold is hit and the day's low has been broken at least
    once, the monitor closes the current legs and opens the opposite side.
    """

    def __init__(
        self,
        smart_api: SmartConnect,
        position_state: PositionState,
        paper_trade: bool = False,
        x_factor: float = 1.0,
    ):
        self.smart_api = smart_api
        self.position_state = position_state
        self.paper_trade = paper_trade
        self.x_factor = x_factor if x_factor > 0 else 1.0
        self._stop_requested = False
        self._thread: Optional[threading.Thread] = None
        self.inst_config = INSTRUMENT_CONFIG["BANKNIFTY"]
        logger.info(f"Monitor risk scaling: x-factor {self.x_factor}x")

    def start(self) -> threading.Thread:
        """Starts the monitor thread."""
        self._stop_requested = False
        self._thread = threading.Thread(
            target=self._monitor_loop,
            daemon=True,
            name="PnL_Monitor_15m"
        )
        self._thread.start()
        logger.info("15-minute P&L monitor thread started")
        return self._thread

    def stop(self):
        """Signals the monitor thread to stop."""
        self._stop_requested = True
        logger.info("Signaled 15-minute P&L monitor to stop")

    def _wait_until_time(self, target_time: str):
        """Waits until the specified time (HH:MM format)."""
        while not self._stop_requested:
            now = datetime.now()
            current_time = now.strftime("%H:%M")
            if current_time >= target_time:
                return

            # Calculate seconds to wait
            target_parts = target_time.split(":")
            now_parts = current_time.split(":")
            target_seconds = int(target_parts[0]) * 3600 + int(target_parts[1]) * 60
            now_seconds = int(now_parts[0]) * 3600 + int(now_parts[1]) * 60
            wait_seconds = target_seconds - now_seconds

            if wait_seconds > 0:
                time.sleep(min(wait_seconds, 10))  # Sleep in chunks to check stop flag
            else:
                return

    @staticmethod
    def _order_status_text(status: Optional[Dict[str, Any]]) -> str:
        return str((status or {}).get("status", "")).strip().lower()

    @staticmethod
    def _is_order_executed(status_text: str) -> bool:
        return status_text in ("complete", "completed", "filled", "executed")

    @staticmethod
    def _order_fill_price(status: Optional[Dict[str, Any]]) -> Optional[float]:
        if not status:
            return None
        for key in (
            "averageprice", "averagePrice", "avgprice", "avgPrice",
            "fillprice", "fillPrice", "price",
        ):
            try:
                price = float(status.get(key))
            except (TypeError, ValueError):
                continue
            if price > 0:
                return price
        return None

    def _apply_hedge_sl_execution(self, status: Optional[Dict[str, Any]]) -> None:
        """Marks the hedge as closed after its broker-side SL order executed."""
        state = self.position_state
        qty = state.hedge_quantity or (
            state.total_quantity * self.inst_config["hedge_multiplier"]
        )
        fill_price = self._order_fill_price(status)
        if fill_price is not None and state.hedge_entry_price:
            hedge_pnl = (fill_price - state.hedge_entry_price) * qty
        else:
            hedge_pnl = -(self.inst_config.get("hedge_stop_loss", 15000) * self.x_factor)

        state.hedge_exited = True
        state.hedge_exit_time = datetime.now().strftime("%H:%M")
        state.hedge_exit_pnl = hedge_pnl
        state.hedge_sl_order_id = None
        logger.warning(
            f"Hedge broker SL executed at {state.hedge_exit_time}; "
            f"booked hedge P&L {hedge_pnl:+.2f} "
            f"(trigger was {state.hedge_sl_trigger_price})"
        )

    def _sync_hedge_sl_status(self) -> bool:
        """
        Polls the broker-side hedge SL once per monitor cycle. If it executed,
        the hedge is marked closed so later P&L/exit logic does not re-sell it.
        """
        state = self.position_state
        if (
            self.paper_trade
            or not state.hedge_bought
            or state.hedge_exited
            or not state.hedge_sl_order_id
        ):
            return False

        status = get_order_status(self.smart_api, state.hedge_sl_order_id)
        if not status:
            return False

        status_text = self._order_status_text(status)
        if self._is_order_executed(status_text):
            self._apply_hedge_sl_execution(status)
            return True
        if status_text in ("rejected", "cancelled", "canceled", "aborted", "expired", "stale"):
            logger.warning(
                f"Hedge broker SL order {state.hedge_sl_order_id} is {status_text}; "
                f"monitor polling will handle the hedge stop"
            )
            state.hedge_sl_order_id = None
        return False

    def _cancel_hedge_sl(self) -> str:
        """
        Cancels a pending hedge SL order.

        Returns:
            CANCELLED  - no SL remains pending; safe to send a market exit.
            EXECUTED   - the broker SL already closed the hedge.
            PENDING    - cancellation could not be confirmed; do not send
                         another SELL because the hedge quantity is still locked.
            NONE       - there was no SL order to cancel.
        """
        state = self.position_state
        if not state.hedge_sl_order_id:
            return "NONE"

        if self.paper_trade:
            state.hedge_sl_order_id = None
            return "CANCELLED"

        status = get_order_status(self.smart_api, state.hedge_sl_order_id)
        if self._is_order_executed(self._order_status_text(status)):
            self._apply_hedge_sl_execution(status)
            return "EXECUTED"

        if cancel_order(self.smart_api, state.hedge_sl_order_id, "STOPLOSS"):
            state.hedge_sl_order_id = None
            return "CANCELLED"

        # Cancel failed: re-check in case the SL executed in the meantime.
        status = get_order_status(self.smart_api, state.hedge_sl_order_id)
        if self._is_order_executed(self._order_status_text(status)):
            self._apply_hedge_sl_execution(status)
            return "EXECUTED"
        return "PENDING"

    def _tighten_hedge_sl_for_day_cap(self, current_time: str) -> None:
        """
        Hedge-only phase: enforce the day-loss cap (post-exit main-leg P&L +
        hedge P&L < -hedge_day_stop_loss) at the broker by moving the hedge
        SL trigger to the cap price when it sits above the leg stop-loss
        trigger. The looser leg stop stays implied — the tighter trigger
        always fires first. The software check in _check_hedge_only remains
        as a fallback if the order cannot be placed.
        """
        state = self.position_state
        cap = self.inst_config.get("hedge_day_stop_loss", 0) * self.x_factor
        entry = state.hedge_entry_price
        qty = state.hedge_quantity or (
            state.total_quantity * self.inst_config["hedge_multiplier"]
        )
        if (
            cap <= 0
            or not state.hedge_bought
            or state.hedge_exited
            or not entry
            or qty <= 0
        ):
            return

        cap_trigger = entry - (cap + (state.post_exit_main_pnl or 0.0)) / qty
        if cap_trigger <= 0:
            return
        cap_trigger = round_price_up_to_tick(cap_trigger)

        current = state.hedge_sl_trigger_price
        if current is not None and current >= cap_trigger:
            return  # leg stop-loss trigger is already the tighter bound

        sl_result = self._cancel_hedge_sl()
        if sl_result == "EXECUTED":
            logger.info(
                "Hedge closed by its broker SL while tightening for day cap"
            )
            return
        if sl_result == "PENDING":
            logger.error(
                "Could not confirm hedge SL cancel; software day-cap "
                "check remains active"
            )
            return

        sl_order_id = place_stop_loss_order(
            self.smart_api,
            state.hedge_symbol,
            state.hedge_token,
            "SELL",
            int(qty),
            cap_trigger,
            state.exchange,
            product_type="INTRADAY",
            paper_trade=self.paper_trade,
        )
        if sl_order_id:
            state.hedge_sl_order_id = sl_order_id
            state.hedge_sl_trigger_price = cap_trigger
            logger.warning(
                f"[{current_time}] Hedge SL tightened to day-cap trigger "
                f"{cap_trigger:.2f} (leg SL trigger was {current})"
            )
        else:
            logger.error(
                "Failed to place tightened hedge SL; software day-cap "
                "check remains active"
            )

    # ── Broker-side basket SL on the short legs ──────────────────────────
    # Hard backstop at broker_sl_multiplier x the day stop. The budget is
    # split across the open short legs proportional to their configured
    # leg stop-loss values. When one fires, the leg is already flat at the
    # broker; the monitor squares the whole basket at the next risk check.

    def _basket_sl_budget(self) -> float:
        """Total loss budget (₹) for the broker-side short-leg SL basket."""
        stop = abs(RISK_CONFIG["stop_loss_threshold"]) * self.x_factor
        return stop * RISK_CONFIG.get("broker_sl_multiplier", 2.0)

    def _short_leg_weights(self) -> Dict[str, float]:
        """Risk weight per open short leg, from the leg stop configs."""
        state = self.position_state
        weights: Dict[str, float] = {}
        if not state.strike_1_exited:
            weights["leg_1"] = self.inst_config.get("leg_1_stop_loss", 7000)
        if state.spread_2_enabled and not state.strike_2_exited:
            weights["leg_2"] = self.inst_config.get("leg_2_stop_loss", 3000)
        return weights

    def _place_short_leg_sl(
        self,
        name: str,
        symbol: str,
        token: str,
        entry_price: float,
        weight: float,
        weight_total: float,
    ) -> None:
        """Places one broker BUY STOPLOSS order for a short leg."""
        state = self.position_state
        budget = self._basket_sl_budget()
        if budget <= 0 or weight_total <= 0 or state.total_quantity <= 0:
            return
        if not symbol or not token or not entry_price or entry_price <= 0:
            logger.warning(f"Basket SL skipped for {name}: missing contract/entry")
            return
        leg_budget = budget * weight / weight_total
        # Short leg loses when the option price rises.
        trigger = entry_price + leg_budget / state.total_quantity
        order_id = place_stop_loss_order(
            self.smart_api,
            symbol,
            token,
            "BUY",
            state.total_quantity,
            trigger,
            state.exchange,
            product_type="INTRADAY",
            paper_trade=self.paper_trade,
        )
        if order_id:
            state.basket_sl_orders[name] = {
                "order_id": order_id,
                "trigger_price": round_price_up_to_tick(trigger),
                "symbol": symbol,
                "token": token,
                "qty": state.total_quantity,
                "budget": leg_budget,
            }
            logger.info(
                f"Basket SL on {name} {symbol}: BUY trigger "
                f"{round_price_up_to_tick(trigger):.2f} "
                f"(budget {leg_budget:.2f}, qty {state.total_quantity})"
            )
        else:
            logger.warning(
                f"Failed to place basket SL on {name}; software stops still apply"
            )

    def place_basket_sl_orders(self) -> None:
        """
        Places broker-side BUY STOPLOSS orders on the open short legs,
        sized so their combined loss budget equals
        |stop_loss_threshold| * x_factor * broker_sl_multiplier.
        Skipped in paper-trade mode (software stops cover simulation).
        """
        state = self.position_state
        if self.paper_trade or state.basket_sl_orders or state.basket_sl_fired:
            return
        weights = self._short_leg_weights()
        weight_total = sum(weights.values()) or len(weights)
        if "leg_1" in weights:
            self._place_short_leg_sl(
                "leg_1",
                state.strike_1_symbol,
                state.strike_1_token,
                state.strike_1_entry_price,
                weights["leg_1"],
                weight_total,
            )
        if "leg_2" in weights:
            self._place_short_leg_sl(
                "leg_2",
                state.current_strike_2_symbol,
                state.current_strike_2_token,
                state.current_strike_2_entry_price,
                weights["leg_2"],
                weight_total,
            )

    def _apply_basket_sl_execution(self, name: str, status: Dict[str, Any]) -> None:
        """Marks a short leg closed after its broker basket SL executed."""
        state = self.position_state
        sl = state.basket_sl_orders.get(name) or {}
        qty = sl.get("qty") or state.total_quantity
        fill_price = self._order_fill_price(status)
        entry = (
            state.strike_1_entry_price if name == "leg_1"
            else state.current_strike_2_entry_price
        )
        if fill_price is not None and entry:
            leg_pnl = (entry - fill_price) * qty
        else:
            leg_pnl = -(sl.get("budget") or 0.0)
        now = datetime.now().strftime("%H:%M")
        if name == "leg_1":
            state.strike_1_exited = True
            state.strike_1_exit_time = now
            state.strike_1_exit_pnl = leg_pnl
        else:
            state.strike_2_exited = True
            state.strike_2_exit_time = now
            state.strike_2_exit_pnl = leg_pnl
        state.basket_sl_orders.pop(name, None)
        state.basket_sl_fired = name
        logger.warning(
            f"Broker basket SL executed on {name} at {now}; booked leg P&L "
            f"{leg_pnl:+.2f} (trigger {sl.get('trigger_price')}) — "
            f"whole basket will be squared at the next risk check"
        )

    def _sync_basket_sl_status(self) -> None:
        """Polls pending basket SL orders; marks executed legs as closed."""
        state = self.position_state
        if self.paper_trade or not state.basket_sl_orders:
            return
        for name, sl in list(state.basket_sl_orders.items()):
            status = get_order_status(self.smart_api, sl["order_id"])
            if not status:
                continue
            status_text = self._order_status_text(status)
            if self._is_order_executed(status_text):
                self._apply_basket_sl_execution(name, status)
            elif status_text in (
                "rejected", "cancelled", "canceled", "aborted", "expired", "stale"
            ):
                logger.warning(
                    f"Basket SL order for {name} is {status_text}; "
                    f"software stops still apply"
                )
                state.basket_sl_orders.pop(name, None)

    def _cancel_basket_sl(self) -> Dict[str, str]:
        """
        Cancels pending basket SL orders before manually closing legs.
        Returns {leg: CANCELLED|EXECUTED|PENDING}.
        """
        state = self.position_state
        results: Dict[str, str] = {}
        if not state.basket_sl_orders:
            return results
        if self.paper_trade:
            state.basket_sl_orders.clear()
            return results
        for name, sl in list(state.basket_sl_orders.items()):
            status = get_order_status(self.smart_api, sl["order_id"])
            if self._is_order_executed(self._order_status_text(status)):
                self._apply_basket_sl_execution(name, status)
                results[name] = "EXECUTED"
                continue
            if cancel_order(self.smart_api, sl["order_id"], "STOPLOSS"):
                state.basket_sl_orders.pop(name, None)
                results[name] = "CANCELLED"
                continue
            status = get_order_status(self.smart_api, sl["order_id"])
            if self._is_order_executed(self._order_status_text(status)):
                self._apply_basket_sl_execution(name, status)
                results[name] = "EXECUTED"
            else:
                results[name] = "PENDING"
        return results

    def _calculate_pnl(self) -> Dict[str, float]:
        """Calculates current P&L for all active legs."""
        state = self.position_state
        self._sync_hedge_sl_status()
        self._sync_basket_sl_status()

        # Fetch current LTPs
        atm_ltp = None
        if not state.atm_exited:
            atm_ltp = get_ltp(
                self.smart_api,
                state.atm_token,
                state.atm_symbol,
                state.exchange,
                last_price=state.atm_entry_price
            )
        strike_1_ltp = None
        if not state.strike_1_exited:
            strike_1_ltp = get_ltp(
                self.smart_api,
                state.strike_1_token,
                state.strike_1_symbol,
                state.exchange,
                last_price=state.strike_1_entry_price
            )

        # Calculate leg P&L
        if state.atm_exited:
            # ATM is closed; keep its P&L frozen at the exit value.
            atm_pnl = state.atm_exit_pnl or 0.0
        else:
            atm_pnl = (atm_ltp - state.atm_entry_price) * state.total_quantity
        if state.strike_1_exited:
            # Leg 1 is closed; keep its P&L frozen at the exit value.
            strike_1_pnl = state.strike_1_exit_pnl or 0.0
        else:
            strike_1_pnl = (state.strike_1_entry_price - strike_1_ltp) * state.total_quantity
        if not state.spread_2_enabled:
            strike_2_leg_pnl = 0.0
            strike_2_pnl = 0.0
        elif state.strike_2_exited:
            # Leg 2 is closed; keep its P&L frozen at the exit value.
            strike_2_leg_pnl = state.strike_2_exit_pnl or 0.0
            strike_2_pnl = strike_2_leg_pnl + state.spread_2_realized_pnl
        else:
            strike_2_ltp = get_ltp(
                self.smart_api,
                state.current_strike_2_token,
                state.current_strike_2_symbol,
                state.exchange,
                last_price=state.current_strike_2_entry_price
            )
            strike_2_leg_pnl = (state.current_strike_2_entry_price - strike_2_ltp) * state.total_quantity
            # Total Spread 2 contribution = current leg mark-to-market plus P&L
            # already realized on legs bought back during spread adjustments.
            strike_2_pnl = strike_2_leg_pnl + state.spread_2_realized_pnl
        total_pnl = atm_pnl + strike_1_pnl + strike_2_pnl

        # Calculate hedge P&L if hedge was bought
        hedge_pnl = 0.0
        if state.hedge_bought and state.hedge_exited:
            # Hedge was closed by its own stop-loss; freeze the realized P&L.
            hedge_pnl = state.hedge_exit_pnl or 0.0
        elif state.hedge_bought and state.hedge_entry_price:
            hedge_ltp = get_ltp(
                self.smart_api,
                state.hedge_token,
                state.hedge_symbol,
                state.exchange,
                last_price=state.hedge_entry_price
            )
            hedge_multiplier = self.inst_config["hedge_multiplier"]
            hedge_pnl = (hedge_ltp - state.hedge_entry_price) * state.total_quantity * hedge_multiplier

        return {
            "atm_pnl": atm_pnl,
            "strike_1_pnl": strike_1_pnl,
            "strike_2_pnl": strike_2_pnl,
            "strike_2_leg_pnl": strike_2_leg_pnl,
            # Combined loss on the two sold legs, kept for logging/diagnostics.
            "short_legs_pnl": strike_1_pnl + strike_2_pnl,
            "total_pnl": total_pnl,
            "hedge_pnl": hedge_pnl,
            "total_pnl_with_hedge": total_pnl + hedge_pnl,
        }

    def _fetch_day_extremes(self) -> Tuple[Optional[float], Optional[float]]:
        """
        Returns (day_high, day_low) of today's completed 5-minute spot
        candles (from the 09:15 open until now). The most recent candle is
        excluded because it may still be forming.
        """
        now = datetime.now()
        day_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
        try:
            response = self.smart_api.getCandleData({
                "exchange": self.inst_config["spot_exchange"],
                "symboltoken": str(self.inst_config["spot_token"]),
                "interval": "FIVE_MINUTE",
                "fromdate": day_open.strftime("%Y-%m-%d %H:%M"),
                "todate": now.strftime("%Y-%m-%d %H:%M"),
            })
            if not response or not response.get("status") or not response.get("data"):
                return None, None
            candles = response["data"]
            completed = candles[:-1] if len(candles) > 1 else []
            if not completed:
                return None, None
            # Candle layout: [timestamp, open, high, low, close, volume]
            day_high = max(float(candle[2]) for candle in completed)
            day_low = min(float(candle[3]) for candle in completed)
            return day_high, day_low
        except Exception as e:
            logger.error(f"Failed to fetch day extremes: {e}")
            return None, None

    def _fetch_day_low(self) -> Optional[float]:
        """Returns the day's low (see _fetch_day_extremes)."""
        _, day_low = self._fetch_day_extremes()
        return day_low

    def _update_day_low_broken(self):
        """Flags the day's low as broken once spot trades below it."""
        state = self.position_state
        if state.day_low_broken:
            return

        day_low = self._fetch_day_low()
        if day_low is None:
            return
        state.day_low = day_low

        spot = get_ltp(
            self.smart_api,
            self.inst_config["spot_token"],
            self.inst_config["spot_symbol"],
            self.inst_config["spot_exchange"],
        )
        if spot <= 0:
            return

        if spot < day_low:
            state.day_low_broken = True
            logger.warning(
                f"Day low broken: spot {spot:.2f} < day low {day_low:.2f}"
            )

    def _square_off_current_legs(self, include_hedge: bool = True) -> bool:
        """
        Closes all currently open legs.
        Returns True on success (paper mode always succeeds).

        ``include_hedge=False`` squares only the three main legs and leaves
        the hedge (and its broker-side SL) untouched — used by the
        stop-loss exit path where the hedge keeps living independently.
        """
        state = self.position_state
        if self.paper_trade:
            logger.info("[PAPER TRADE] Would square off current legs before reversal")
            return True

        # Cancel the broker-side hedge SL before closing anything. If it cannot
        # be cancelled, abort before partially closing the position. Skipped
        # when the hedge is meant to stay open.
        hedge_sl_result = "NONE"
        if include_hedge and state.hedge_bought and not state.hedge_exited:
            hedge_sl_result = self._cancel_hedge_sl()
            if hedge_sl_result == "PENDING":
                logger.error("Reversal: hedge SL still pending; aborting square-off")
                return False

        # Cancel broker-side basket SL orders on the short legs. A pending
        # BUY stop must never survive a manual square-off — it would reopen
        # the leg later. PENDING aborts like the hedge SL.
        basket_sl_results = self._cancel_basket_sl()
        if "PENDING" in basket_sl_results.values():
            logger.error("Basket SL still pending; aborting square-off")
            return False

        # Close short strike 2 (current, possibly adjusted) unless already exited
        if state.spread_2_enabled and not state.strike_2_exited:
            resp = place_order(
                self.smart_api,
                state.current_strike_2_symbol,
                state.current_strike_2_token,
                "BUY",
                state.total_quantity,
                state.exchange,
            )
            if not is_order_successful(resp):
                logger.error("Reversal: failed to buy back strike 2")
                return False

        # Close short strike 1 unless already exited
        if not state.strike_1_exited:
            resp = place_order(
                self.smart_api,
                state.strike_1_symbol,
                state.strike_1_token,
                "BUY",
                state.total_quantity,
                state.exchange,
            )
            if not is_order_successful(resp):
                logger.error("Reversal: failed to buy back strike 1")
                return False

        # Close long ATM if it is still open
        if not state.atm_exited:
            resp = place_order(
                self.smart_api,
                state.atm_symbol,
                state.atm_token,
                "SELL",
                state.total_quantity,
                state.exchange,
            )
            if not is_order_successful(resp):
                logger.error("Reversal: failed to sell ATM leg")
                return False

        # Close hedge if it was bought and is still open
        if include_hedge and state.hedge_bought and not state.hedge_exited:
            if hedge_sl_result == "EXECUTED":
                logger.info("Reversal: hedge was already closed by its broker SL")
            else:
                hedge_qty = state.hedge_quantity or (
                    state.total_quantity * self.inst_config["hedge_multiplier"]
                )
                resp = place_order(
                    self.smart_api,
                    state.hedge_symbol,
                    state.hedge_token,
                    "SELL",
                    hedge_qty,
                    state.exchange,
                )
                if not is_order_successful(resp):
                    logger.error("Reversal: failed to sell hedge leg")
                    return False

        return True

    def _reverse_position(self, current_time: str, pnl: float) -> bool:
        """
        Closes the current 3 legs and opens the opposite side's 3 legs
        at the current spot. Returns True if the reversal was performed.
        """
        state = self.position_state

        if not REVERSAL_CONFIG["enabled"]:
            return False
        if state.reversal_count >= REVERSAL_CONFIG["max_reversals"]:
            return False

        new_side = "PE" if state.side == "CE" else "CE"
        logger.warning(
            f"[{current_time}] Loss {pnl:.2f} with day low broken -> "
            f"reversing {state.side} to {new_side} instead of booking loss"
        )

        # Determine the new strike set from the current spot
        spot = get_ltp(
            self.smart_api,
            self.inst_config["spot_token"],
            self.inst_config["spot_symbol"],
            self.inst_config["spot_exchange"],
        )
        if spot <= 0:
            logger.error("Reversal aborted: could not fetch spot price")
            return False

        try:
            strike_info = find_expiry_and_strikes(
                spot, new_side, instrument_name=self.inst_config["name"]
            )
        except Exception as e:
            logger.error(f"Reversal aborted: failed to resolve strikes: {e}")
            return False
        option_map = strike_info["option_map"]

        atm_strike = strike_info["atm"]
        strike_1 = strike_info["strike_1"]
        strike_2 = strike_info["strike_2"]
        hedge_strike = strike_info["hedge_strike"]
        hedge_type = strike_info["hedge_type"]
        exchange = strike_info["exchange"]
        lot_size = strike_info["lot_size"]

        atm_contract = option_map.get((float(atm_strike), new_side))
        strike_1_contract = option_map.get((float(strike_1), new_side))
        strike_2_contract = option_map.get((float(strike_2), new_side)) if state.spread_2_enabled else None
        hedge_contract = option_map.get((float(hedge_strike), hedge_type))

        required_contracts = [atm_contract, strike_1_contract, hedge_contract]
        if state.spread_2_enabled:
            required_contracts.append(strike_2_contract)
        if not all(required_contracts):
            logger.error("Reversal aborted: required opposite-side contracts not found")
            return False

        # Fetch entry prices for the opposite legs
        atm_entry = get_ltp(
            self.smart_api, atm_contract["token"], atm_contract["symbol"], exchange
        )
        strike_1_entry = get_ltp(
            self.smart_api, strike_1_contract["token"], strike_1_contract["symbol"], exchange
        )
        strike_2_entry = 0.0
        if state.spread_2_enabled:
            strike_2_entry = get_ltp(
                self.smart_api, strike_2_contract["token"], strike_2_contract["symbol"], exchange
            )

        entry_prices = [atm_entry, strike_1_entry]
        if state.spread_2_enabled:
            entry_prices.append(strike_2_entry)
        if min(entry_prices) <= 0:
            logger.error("Reversal aborted: could not fetch opposite-side entry prices")
            return False

        # Close the existing position only after the new legs are fully validated
        if not self._square_off_current_legs():
            logger.error("Reversal aborted: could not close current legs")
            state.exit_triggered = True
            state.exit_time = current_time
            state.exit_reason = "Reversal square-off failed; manual review required"
            return False

        # Place the opposite-side entry orders
        atm_order_id = place_order(
            self.smart_api,
            atm_contract["symbol"],
            atm_contract["token"],
            "BUY",
            state.total_quantity,
            exchange,
            paper_trade=self.paper_trade,
        )
        strike_1_order_id = place_order(
            self.smart_api,
            strike_1_contract["symbol"],
            strike_1_contract["token"],
            "SELL",
            state.total_quantity,
            exchange,
            paper_trade=self.paper_trade,
        )
        strike_2_order_id = None
        if state.spread_2_enabled:
            strike_2_order_id = place_order(
                self.smart_api,
                strike_2_contract["symbol"],
                strike_2_contract["token"],
                "SELL",
                state.total_quantity,
                exchange,
                paper_trade=self.paper_trade,
            )

        order_ids = [atm_order_id, strike_1_order_id]
        if state.spread_2_enabled:
            order_ids.append(strike_2_order_id)
        if not self.paper_trade and not all(
            is_order_successful(r) for r in order_ids
        ):
            logger.error("Reversal: one or more opposite-side entry orders failed")
            state.exit_triggered = True
            state.exit_time = current_time
            state.exit_reason = "Reversal entry failed after closing position; manual review required"
            return False

        # Replace the tracked position with the opposite side
        state.side = new_side
        state.atm_strike = atm_strike
        state.strike_1 = strike_1
        state.strike_2 = strike_2
        state.hedge_strike = hedge_strike
        state.hedge_type = hedge_type
        state.lot_size = atm_contract.get("lot_size") or lot_size
        state.exchange = exchange

        state.atm_token = atm_contract["token"]
        state.atm_symbol = atm_contract["symbol"]
        state.strike_1_token = strike_1_contract["token"]
        state.strike_1_symbol = strike_1_contract["symbol"]
        state.strike_2_token = strike_2_contract["token"] if strike_2_contract else ""
        state.strike_2_symbol = strike_2_contract["symbol"] if strike_2_contract else ""
        state.hedge_token = hedge_contract["token"]
        state.hedge_symbol = hedge_contract["symbol"]

        state.atm_entry_price = atm_entry
        state.strike_1_entry_price = strike_1_entry
        state.strike_2_entry_price = strike_2_entry
        state.current_spread_2 = strike_2
        state.current_strike_2_token = strike_2_contract["token"] if strike_2_contract else ""
        state.current_strike_2_symbol = strike_2_contract["symbol"] if strike_2_contract else ""
        state.current_strike_2_entry_price = strike_2_entry

        state.hedge_bought = False
        state.hedge_entry_price = None
        state.hedge_buy_time = None
        state.hedge_quantity = None
        state.hedge_exited = False
        state.hedge_exit_time = None
        state.hedge_exit_pnl = None
        state.hedge_sl_order_id = None
        state.hedge_sl_trigger_price = None
        state.spread_2_realized_pnl = 0.0

        # The new opposite-side position starts with all enabled legs active.
        state.atm_exited = False
        state.atm_exit_time = None
        state.atm_exit_pnl = None
        state.atm_max_pnl = 0.0
        state.atm_locked_profit = None
        state.basket_max_pnl = 0.0
        state.basket_locked_profit = None
        state.strike_1_exited = False
        state.strike_1_exit_time = None
        state.strike_1_exit_pnl = None
        state.strike_2_exited = False
        state.strike_2_exit_time = None
        state.strike_2_exit_pnl = None

        state.atm_order_id = atm_order_id
        state.strike_1_order_id = strike_1_order_id
        state.strike_2_order_id = strike_2_order_id

        state.reversal_count += 1
        state.reversed = True
        state.reversal_time = current_time
        state.reversal_reason = (
            f"Day low broken; reversed to {new_side} position at loss {pnl:.2f}"
        )

        logger.info(
            f"Reversal complete: {new_side} ATM={atm_strike}, S1={strike_1}, "
            f"S2={strike_2}, Hedge={hedge_strike} {hedge_type}"
        )
        return True

    def _exit_atm_leg(self, current_time: str, atm_pnl: float) -> bool:
        """
        Sells the long ATM leg when its P&L falls below the trailing profit
        floor. The two short spread legs stay open.
        """
        state = self.position_state
        if state.atm_exited:
            return True

        logger.warning(
            f"[{current_time}] ATM trailing profit breached: P&L {atm_pnl:.2f} "
            f"< locked {state.atm_locked_profit:.2f}, exiting ATM leg"
        )

        if not self.paper_trade:
            resp = place_order(
                self.smart_api,
                state.atm_symbol,
                state.atm_token,
                "SELL",
                state.total_quantity,
                state.exchange,
            )
            if not is_order_successful(resp):
                logger.error("ATM trailing exit failed: could not sell ATM; will retry")
                return False

        state.atm_exited = True
        state.atm_exit_time = current_time
        state.atm_exit_pnl = atm_pnl
        logger.info(
            f"ATM leg exited at {current_time}; locked P&L {atm_pnl:.2f}"
        )
        return True

    def _exit_short_leg(self, leg: int, current_time: str, leg_pnl: float) -> bool:
        """
        Buys back a short leg (1 = Spread 1, 2 = Spread 2) when that leg's
        own loss exceeds the configured stop-loss. The remaining legs stay open.
        """
        state = self.position_state
        if leg == 2 and not state.spread_2_enabled:
            return True
        if leg == 1:
            if state.strike_1_exited:
                return True
            symbol, token = state.strike_1_symbol, state.strike_1_token
            strike_label = f"Spread 1 {state.strike_1}"
        else:
            if state.strike_2_exited:
                return True
            symbol, token = state.current_strike_2_symbol, state.current_strike_2_token
            strike_label = f"Spread 2 {state.current_spread_2}"

        logger.warning(
            f"[{current_time}] Leg {leg} ({strike_label} {state.side}) "
            f"loss {leg_pnl:.2f} breached stop-loss, exiting leg"
        )

        if not self.paper_trade:
            resp = place_order(
                self.smart_api,
                symbol,
                token,
                "BUY",
                state.total_quantity,
                state.exchange,
            )
            if not is_order_successful(resp):
                logger.error(f"Leg {leg} exit failed: could not buy back {symbol}; will retry")
                return False

        if leg == 1:
            state.strike_1_exited = True
            state.strike_1_exit_time = current_time
            state.strike_1_exit_pnl = leg_pnl
        else:
            state.strike_2_exited = True
            state.strike_2_exit_time = current_time
            state.strike_2_exit_pnl = leg_pnl
        logger.info(
            f"Leg {leg} exited at {current_time}; locked P&L {leg_pnl:.2f}"
        )
        return True

    def _exit_hedge(self, current_time: str, hedge_pnl: float) -> bool:
        """
        Sells the hedge leg when its own loss exceeds the separate hedge
        stop-loss. The other legs stay open.
        """
        state = self.position_state
        if not state.hedge_bought or state.hedge_exited:
            return True

        logger.warning(
            f"[{current_time}] Hedge ({state.hedge_strike} {state.hedge_type}) "
            f"loss {hedge_pnl:.2f} breached hedge stop-loss, exiting hedge"
        )

        # The broker-side SL normally closes the hedge. Cancel it before the
        # polling fallback sends a market SELL so the quantity is not locked.
        sl_result = self._cancel_hedge_sl()
        if sl_result == "EXECUTED":
            logger.info("Hedge was already closed by its broker-side SL order")
            return True
        if sl_result == "PENDING":
            logger.error(
                "Hedge SL still pending at broker; skipping market exit this cycle"
            )
            return False

        if not self.paper_trade:
            hedge_qty = state.hedge_quantity or (
                state.total_quantity * self.inst_config["hedge_multiplier"]
            )
            resp = place_order(
                self.smart_api,
                state.hedge_symbol,
                state.hedge_token,
                "SELL",
                hedge_qty,
                state.exchange,
            )
            if not is_order_successful(resp):
                logger.error("Hedge exit failed: could not sell hedge; will retry")
                return False

        state.hedge_exited = True
        state.hedge_exit_time = current_time
        state.hedge_exit_pnl = hedge_pnl
        logger.info(
            f"Hedge exited at {current_time}; locked P&L {hedge_pnl:.2f}"
        )
        return True

    def _exit_all_positions(self, current_time: str, reason: str, pnl_data: Dict[str, float]) -> bool:
        """
        Full basket exit: squares every open leg including the hedge.
        Used when a leg-level stop (Spread 1 / Spread 2 / ATM trailing)
        breaches — the whole basket is closed instead of a single leg.
        """
        state = self.position_state
        logger.warning(f"[{current_time}] {reason}; exiting ALL positions")
        state.exit_triggered = True
        state.exit_time = current_time
        state.exit_reason = reason

        if not self._square_off_current_legs(include_hedge=True):
            logger.error(
                "Full exit: square-off failed; final cleanup will retry "
                "remaining positions"
            )

        # Freeze realized marks for reporting
        if not state.atm_exited:
            state.atm_exited = True
            state.atm_exit_time = current_time
            state.atm_exit_pnl = pnl_data["atm_pnl"]
        if not state.strike_1_exited:
            state.strike_1_exited = True
            state.strike_1_exit_time = current_time
            state.strike_1_exit_pnl = pnl_data["strike_1_pnl"]
        if state.spread_2_enabled and not state.strike_2_exited:
            state.strike_2_exited = True
            state.strike_2_exit_time = current_time
            state.strike_2_exit_pnl = pnl_data["strike_2_leg_pnl"]
        if state.hedge_bought and not state.hedge_exited:
            state.hedge_exited = True
            state.hedge_exit_time = current_time
            state.hedge_exit_pnl = pnl_data["hedge_pnl"]
        state.last_pnl = pnl_data["total_pnl_with_hedge"]
        return True

    def _handle_spread_adjustment(self, pnl: float):
        """Handles dynamic spread adjustment when loss threshold is exceeded."""
        state = self.position_state
        inst_config = self.inst_config

        # Nothing to adjust when the Spread 2 leg is disabled.
        if not state.spread_2_enabled:
            return

        # Nothing to adjust if the Spread 2 leg was already stopped out.
        if state.strike_2_exited:
            return

        loss_threshold = inst_config["loss_threshold"] * self.x_factor
        if pnl >= -loss_threshold:
            return

        # Calculate new spread 2
        if state.side == "CE":
            adj_step = -inst_config["spread_adjustment"]  # Move downward
            new_spread_2 = state.current_spread_2 + adj_step
            is_exit_met = new_spread_2 <= state.strike_1
        else:
            adj_step = inst_config["spread_adjustment"]  # Move upward
            new_spread_2 = state.current_spread_2 + adj_step
            is_exit_met = new_spread_2 >= state.strike_1

        if is_exit_met:
            # Exit condition met
            state.exit_triggered = True
            state.exit_time = datetime.now().strftime("%H:%M")
            op_symbol = "<=" if state.side == "CE" else ">="
            state.exit_reason = f"Spread 2 ({new_spread_2}) {op_symbol} Spread 1 ({state.strike_1})"
            logger.warning(f"Exit condition triggered: {state.exit_reason}")
            return

        # Perform spread adjustment
        logger.info(f"Spread adjustment: {state.current_spread_2} -> {new_spread_2} (P&L: {pnl:.2f})")

        # Market price at which the old short leg will be bought back.
        old_exit_price = get_ltp(
            self.smart_api,
            state.current_strike_2_token,
            state.current_strike_2_symbol,
            state.exchange,
            last_price=state.current_strike_2_entry_price,
        )
        realized_pnl = (
            (state.current_strike_2_entry_price - old_exit_price) * state.total_quantity
        )

        # Cancel the old Spread 2 basket SL before buying the leg back — a
        # pending BUY stop must not survive the roll.
        old_sl = state.basket_sl_orders.pop("leg_2", None)
        if old_sl and not self.paper_trade:
            cancel_order(self.smart_api, old_sl["order_id"], "STOPLOSS")

        # BUY back old strike 2
        if not self.paper_trade:
            buy_resp = place_order(
                self.smart_api,
                state.current_strike_2_symbol,
                state.current_strike_2_token,
                "BUY",
                state.total_quantity,
                state.exchange,
                paper_trade=False
            )
            if not buy_resp:
                logger.error("Failed to buy back old strike 2 in spread adjustment")
                return

        # Find new strike 2 contract info from instrument map
        option_map = download_instrument_map()
        new_key = (float(new_spread_2), state.side)
        if new_key not in option_map:
            logger.error(f"New strike 2 contract not found: {new_spread_2} {state.side}")
            return

        new_contract = option_map[new_key]
        new_entry_price = get_ltp(
            self.smart_api,
            new_contract["token"],
            new_contract["symbol"],
            state.exchange
        )

        # SELL new strike 2
        if not self.paper_trade:
            sell_resp = place_order(
                self.smart_api,
                new_contract["symbol"],
                new_contract["token"],
                "SELL",
                state.total_quantity,
                state.exchange,
                paper_trade=False
            )
            if not sell_resp:
                logger.error("Failed to sell new strike 2 in spread adjustment")
                return

        # Update state. The old leg's P&L is realized now; keep it in the
        # accumulator because rebasing the entry price would otherwise drop it.
        state.spread_2_realized_pnl += realized_pnl
        state.current_spread_2 = new_spread_2
        state.current_strike_2_token = new_contract["token"]
        state.current_strike_2_symbol = new_contract["symbol"]
        state.current_strike_2_entry_price = new_entry_price

        # Roll the broker-side basket SL onto the new Spread 2 contract.
        weights = self._short_leg_weights()
        weight_total = sum(weights.values()) or 1
        if "leg_2" in weights:
            self._place_short_leg_sl(
                "leg_2",
                state.current_strike_2_symbol,
                state.current_strike_2_token,
                state.current_strike_2_entry_price,
                weights["leg_2"],
                weight_total,
            )

        logger.info(
            f"Spread adjustment completed: {new_spread_2} {state.side}; "
            f"old leg bought back at {old_exit_price:.2f} "
            f"(realized {realized_pnl:+.2f}, cumulative realized "
            f"{state.spread_2_realized_pnl:+.2f})"
        )

    def _buy_hedge(self, current_time: str, reason: str) -> bool:
        """
        Buys the opposite-side hedge contract once. Returns True when the
        hedge is (or already was) in place.
        """
        state = self.position_state
        inst_config = self.inst_config

        if state.hedge_bought:
            return True

        logger.info(f"Hedging triggered at {current_time} ({reason})")

        hedge_multiplier = inst_config["hedge_multiplier"]
        hedge_quantity = state.total_quantity * hedge_multiplier

        # Validate hedge quantity is a multiple of lot size
        if hedge_quantity % state.lot_size != 0:
            logger.warning(f"Hedge quantity {hedge_quantity} not a multiple of lot size {state.lot_size}, adjusting")
            hedge_quantity = (hedge_quantity // state.lot_size) * state.lot_size

        if not self.paper_trade:
            resp = place_order(
                self.smart_api,
                state.hedge_symbol,
                state.hedge_token,
                "BUY",
                hedge_quantity,
                state.exchange,
                paper_trade=False
            )
            if not resp:
                logger.error("Failed to buy hedge contract")
                return False

        # Update state
        state.hedge_bought = True
        state.hedge_quantity = hedge_quantity
        state.hedge_entry_price = get_ltp(
            self.smart_api,
            state.hedge_token,
            state.hedge_symbol,
            state.exchange
        )
        state.hedge_buy_time = current_time

        logger.info(
            f"Hedge bought: {state.hedge_strike} {state.hedge_type} "
            f"@ {state.hedge_entry_price:.2f} ({reason})"
        )

        # Broker-side hedge stop-loss: trigger = entry - (stop_loss / quantity).
        # This lets the exchange close the hedge at the configured loss level
        # instead of waiting for the next polling cycle.
        hedge_stop_loss = self.inst_config.get("hedge_stop_loss", 15000) * self.x_factor
        if hedge_stop_loss > 0 and hedge_quantity > 0 and state.hedge_entry_price > 0:
            trigger_price = state.hedge_entry_price - (hedge_stop_loss / hedge_quantity)
            if trigger_price > 0:
                sl_order_id = place_stop_loss_order(
                    self.smart_api,
                    state.hedge_symbol,
                    state.hedge_token,
                    "SELL",
                    hedge_quantity,
                    trigger_price,
                    state.exchange,
                    product_type="INTRADAY",
                    paper_trade=self.paper_trade,
                )
                if sl_order_id:
                    state.hedge_sl_order_id = sl_order_id
                    state.hedge_sl_trigger_price = round_price_up_to_tick(trigger_price)
                    logger.info(
                        f"Hedge broker SL placed at trigger "
                        f"{state.hedge_sl_trigger_price:.2f} "
                        f"(loss limit {hedge_stop_loss:.2f}, qty {hedge_quantity})"
                    )
                else:
                    logger.warning(
                        "Failed to place hedge broker SL; monitor polling will "
                        "enforce the hedge stop-loss"
                    )
            else:
                logger.warning(
                    f"Hedge broker SL skipped: trigger price would be negative "
                    f"({trigger_price:.2f})"
                )
        else:
            logger.warning(
                "Hedge broker SL skipped: invalid entry price or quantity"
            )
        return True

    def _hedge_gate_enabled(self) -> bool:
        """Whether hedge buys require the day's extreme to break first."""
        return bool(RISK_CONFIG.get("hedge_require_extreme_break", True))

    def _hedge_extreme_confirmed(self) -> bool:
        """
        True when the spot has crossed the day's extreme in the hedge's
        favor: a CE hedge needs spot > day high, a PE hedge needs
        spot < day low (completed 5-minute candles only).
        """
        state = self.position_state
        if state.hedge_bought or not self._hedge_gate_enabled():
            return True
        day_high, day_low = self._fetch_day_extremes()
        if day_high is None or day_low is None:
            return False
        spot = get_ltp(
            self.smart_api,
            self.inst_config["spot_token"],
            self.inst_config["spot_symbol"],
            self.inst_config["spot_exchange"],
        )
        if not spot or spot <= 0:
            return False
        if state.hedge_type == "CE":
            return spot > day_high
        if state.hedge_type == "PE":
            return spot < day_low
        return True

    def _try_buy_hedge(self, current_time: str, reason: str) -> bool:
        """
        Hedge buy gated on the day's extreme break. When the trigger fires
        but spot has not crossed the day high (CE hedge) / day low (PE
        hedge) yet, the hedge stays pending and is retried at every check.
        """
        state = self.position_state
        if state.hedge_bought:
            return True
        if not self._hedge_extreme_confirmed():
            if not state.hedge_pending:
                state.hedge_pending = True
                state.hedge_pending_reason = reason
                extreme = "high" if state.hedge_type == "CE" else "low"
                logger.info(
                    f"[{current_time}] Hedge pending ({reason}): waiting for "
                    f"spot to break day {extreme}"
                )
            return False
        return self._buy_hedge(current_time, reason)

    def _check_pending_hedge(self, current_time: str):
        """Retries a pending hedge once the day's extreme has broken."""
        state = self.position_state
        if not state.hedge_pending or state.hedge_bought:
            return
        # A pending hedge only lives while the position is open or inside
        # the stop-loss hedge-only phase; a normal full exit cancels it.
        if state.exit_triggered and not (
            state.stop_loss_exit or state.hedge_only_mode
        ):
            state.hedge_pending = False
            state.hedge_pending_reason = None
            return
        # In the hedge-only phase, skip the fill when the post-exit P&L
        # already breaches the day-loss cap — the hedge would be squared on
        # the next check anyway.
        if state.stop_loss_exit and not state.hedge_only_mode:
            day_stop = self.inst_config.get("hedge_day_stop_loss", 0) * self.x_factor
            if (
                day_stop > 0
                and (state.post_exit_main_pnl or 0.0) < -day_stop
            ):
                state.hedge_pending = False
                state.hedge_pending_reason = None
                return
        if self._hedge_extreme_confirmed():
            reason = state.hedge_pending_reason or "pending hedge trigger"
            if self._buy_hedge(current_time, reason):
                state.hedge_pending = False
                state.hedge_pending_reason = None
                if state.stop_loss_exit:
                    state.hedge_only_mode = (
                        state.hedge_bought and not state.hedge_exited
                    )
                    if state.hedge_only_mode:
                        self._tighten_hedge_sl_for_day_cap(current_time)

    def _handle_hedging(self, pnl: float, current_time: str):
        """Handles hedging at 11:00 if position is negative."""
        state = self.position_state

        if current_time != "11:00":
            return

        if state.hedge_bought:
            return

        if pnl >= 0:
            return

        self._try_buy_hedge(current_time, f"11:00 negative P&L {pnl:.2f}")

    def _update_atm_trailing(self, current_time: str, pnl_data: Dict[str, float]):
        """Trails the ATM long leg's profit (3k threshold / 2k step)."""
        state = self.position_state
        if state.atm_exited:
            return

        atm_pnl = pnl_data["atm_pnl"]
        atm_profit_threshold = self.inst_config.get("atm_profit_threshold", 3000) * self.x_factor
        atm_profit_step = self.inst_config.get("atm_profit_step", 2000) * self.x_factor
        if atm_profit_step <= 0:
            return

        state.atm_max_pnl = max(state.atm_max_pnl, atm_pnl)
        if state.atm_max_pnl >= atm_profit_threshold:
            new_locked = (
                ((state.atm_max_pnl - atm_profit_threshold) // atm_profit_step)
                * atm_profit_step
                + atm_profit_threshold
            )
            if state.atm_locked_profit is None or new_locked > state.atm_locked_profit:
                state.atm_locked_profit = new_locked

        if state.atm_locked_profit is not None and atm_pnl < state.atm_locked_profit:
            self._exit_all_positions(
                current_time,
                f"ATM trailing profit breached: P&L {atm_pnl:.2f} "
                f"< locked {state.atm_locked_profit:.2f}",
                pnl_data,
            )

    def _check_risk_stops(self, current_time: str, pnl_data: Dict[str, float]):
        """
        Enforces the leg-level risk stops. A Spread 1 / Spread 2 stop-loss
        or an ATM trailing breach exits the WHOLE basket (all legs plus the
        hedge). The hedge stop-loss remains independent.
        """
        state = self.position_state

        # A broker-side basket SL on a short leg fired: that leg is already
        # flat at the broker, so square the whole basket now.
        if state.basket_sl_fired:
            fired_leg = "Spread 1" if state.basket_sl_fired == "leg_1" else "Spread 2"
            self._exit_all_positions(
                current_time,
                f"Broker SL fired on {fired_leg}: leg closed at broker, "
                f"exiting whole basket",
                pnl_data,
            )
            return

        leg_1_stop_loss = self.inst_config.get("leg_1_stop_loss", 7000) * self.x_factor
        if not state.strike_1_exited and pnl_data["strike_1_pnl"] < -leg_1_stop_loss:
            self._exit_all_positions(
                current_time,
                f"Spread 1 ({state.strike_1} {state.side}) stop-loss: "
                f"P&L {pnl_data['strike_1_pnl']:.2f} <= {-leg_1_stop_loss:.2f}",
                pnl_data,
            )
            return

        leg_2_stop_loss = self.inst_config.get("leg_2_stop_loss", 3000) * self.x_factor
        if (
            state.spread_2_enabled
            and not state.strike_2_exited
            and pnl_data["strike_2_leg_pnl"] < -leg_2_stop_loss
        ):
            self._exit_all_positions(
                current_time,
                f"Spread 2 ({state.current_spread_2} {state.side}) stop-loss: "
                f"P&L {pnl_data['strike_2_leg_pnl']:.2f} <= {-leg_2_stop_loss:.2f}",
                pnl_data,
            )
            return

        # ATM trailing only after every enabled short spread leg has been stopped.
        short_legs_done = state.strike_1_exited and (
            state.strike_2_exited or not state.spread_2_enabled
        )
        if short_legs_done:
            self._update_atm_trailing(current_time, pnl_data)

        # Whole-basket trailing profit: armed from entry so a large open
        # profit cannot round-trip while the short legs are still live.
        # Once total P&L (incl. hedge) peaks past the threshold, a floor
        # ratchets up in step increments; a breach exits the whole basket.
        basket_threshold = (
            self.inst_config.get("basket_profit_threshold", 5000) * self.x_factor
        )
        basket_step = (
            self.inst_config.get("basket_profit_step", 2000) * self.x_factor
        )
        if basket_step > 0:
            total_with_hedge = pnl_data["total_pnl_with_hedge"]
            state.basket_max_pnl = max(state.basket_max_pnl, total_with_hedge)
            if state.basket_max_pnl >= basket_threshold:
                new_locked = (
                    ((state.basket_max_pnl - basket_threshold) // basket_step)
                    * basket_step
                    + basket_threshold
                )
                if (
                    state.basket_locked_profit is None
                    or new_locked > state.basket_locked_profit
                ):
                    state.basket_locked_profit = new_locked
            if (
                state.basket_locked_profit is not None
                and total_with_hedge < state.basket_locked_profit
            ):
                self._exit_all_positions(
                    current_time,
                    f"Basket trailing profit breached: P&L {total_with_hedge:.2f} "
                    f"< locked {state.basket_locked_profit:.2f}",
                    pnl_data,
                )
                return

        # Separate hedge stop-loss: close the hedge leg if its own loss
        # exceeds the configured limit. The main three legs stay open.
        hedge_stop_loss = self.inst_config.get("hedge_stop_loss", 15000) * self.x_factor
        if (
            state.hedge_bought
            and not state.hedge_exited
            and pnl_data["hedge_pnl"] < -hedge_stop_loss
        ):
            self._exit_hedge(current_time, pnl_data["hedge_pnl"])

    def _check_stops_only(self, current_time: str):
        """Runs only the risk stops between full strategy checkpoints."""
        state = self.position_state
        if state.exit_triggered:
            return
        pnl_data = self._calculate_pnl()
        self._check_risk_stops(current_time, pnl_data)

    def _handle_stop_loss_exit(self, current_time: str, pnl_data: Dict[str, float]):
        """
        Stop-loss day exit: square the three main legs but let the hedge
        leg live independently — it is monitored until its own stop-loss or
        the 15:10 close. When no hedge is in place yet and total P&L is
        negative, the hedge is still bought (same rule as live's 11:00
        negative-P&L hedge).
        """
        state = self.position_state
        state.stop_loss_exit = True
        state.post_exit_main_pnl = pnl_data["total_pnl"]

        if not self._square_off_current_legs(include_hedge=False):
            logger.error(
                "Stop-loss exit: main-leg square-off failed; "
                "final cleanup will retry remaining positions"
            )

        # Skip the hedge when the main-leg loss already breaches the
        # hedge-only day-loss cap — buying it would just be squared on the
        # next check.
        day_stop_loss = self.inst_config.get("hedge_day_stop_loss", 0) * self.x_factor
        hedge_within_cap = day_stop_loss <= 0 or pnl_data["total_pnl"] >= -day_stop_loss
        if (
            not state.hedge_bought
            and pnl_data["total_pnl_with_hedge"] < 0
            and hedge_within_cap
        ):
            self._try_buy_hedge(
                current_time,
                f"Stop-loss exit negative P&L {pnl_data['total_pnl_with_hedge']:.2f}",
            )

        state.hedge_only_mode = state.hedge_bought and not state.hedge_exited
        if state.hedge_only_mode:
            self._tighten_hedge_sl_for_day_cap(current_time)
            logger.warning(
                f"[{current_time}] Stop-loss exit: hedge "
                f"{state.hedge_strike} {state.hedge_type} stays open and is "
                f"monitored independently until 15:10 or its own stop"
            )
        else:
            state.last_pnl = pnl_data["total_pnl_with_hedge"]

    def _check_hedge_only(self, current_time: str):
        """
        Hedge-only monitoring after a stop-loss exit: marks the hedge P&L,
        enforces the hedge stop-loss, and squares the hedge at 15:10.
        """
        state = self.position_state
        if not state.hedge_bought or state.hedge_exited:
            state.hedge_only_mode = False
            return

        self._sync_hedge_sl_status()
        if state.hedge_exited:
            state.last_pnl = (state.post_exit_main_pnl or 0.0) + (
                state.hedge_exit_pnl or 0.0
            )
            state.hedge_only_mode = False
            return

        hedge_ltp = get_ltp(
            self.smart_api,
            state.hedge_token,
            state.hedge_symbol,
            state.exchange,
            last_price=state.hedge_entry_price,
        )
        hedge_qty = state.hedge_quantity or (
            state.total_quantity * self.inst_config["hedge_multiplier"]
        )
        hedge_pnl = (hedge_ltp - state.hedge_entry_price) * hedge_qty
        state.last_pnl = (state.post_exit_main_pnl or 0.0) + hedge_pnl

        # Hard day-loss cap including the hedge: post-exit main-leg P&L plus
        # the live hedge P&L breaching the cap squares the hedge now.
        day_stop_loss = self.inst_config.get("hedge_day_stop_loss", 0) * self.x_factor
        if (
            day_stop_loss > 0
            and (state.post_exit_main_pnl or 0.0) + hedge_pnl < -day_stop_loss
        ):
            logger.warning(
                f"[{current_time}] Hedge-only day-loss cap: "
                f"{(state.post_exit_main_pnl or 0.0) + hedge_pnl:.2f} "
                f"< {-day_stop_loss:.2f} — squaring hedge"
            )
            self._exit_hedge(current_time, hedge_pnl)
            state.last_pnl = (state.post_exit_main_pnl or 0.0) + (
                state.hedge_exit_pnl or hedge_pnl
            )
            state.hedge_only_mode = False
            return

        hedge_stop_loss = self.inst_config.get("hedge_stop_loss", 15000) * self.x_factor
        if hedge_pnl < -hedge_stop_loss:
            logger.warning(
                f"[{current_time}] Hedge-only stop-loss: hedge P&L "
                f"{hedge_pnl:.2f} < {-hedge_stop_loss:.2f}"
            )
            self._exit_hedge(current_time, hedge_pnl)
            state.last_pnl = (state.post_exit_main_pnl or 0.0) + (
                state.hedge_exit_pnl or hedge_pnl
            )
            state.hedge_only_mode = False
            return

        if current_time == EXIT_TIME:
            # Market close: square the surviving hedge. The broker SL is
            # cancelled first so the quantity is not locked; if cancellation
            # cannot be confirmed the final strategy cleanup retries.
            sl_result = self._cancel_hedge_sl()
            if sl_result == "EXECUTED":
                logger.info("Hedge was already closed by its broker-side SL order")
            elif sl_result != "PENDING" and not self.paper_trade:
                resp = place_order(
                    self.smart_api,
                    state.hedge_symbol,
                    state.hedge_token,
                    "SELL",
                    hedge_qty,
                    state.exchange,
                )
                if is_order_successful(resp):
                    state.hedge_exit_time = current_time
                    state.hedge_exit_pnl = hedge_pnl
                    logger.info(
                        f"[{current_time}] Hedge squared at market close; "
                        f"P&L {hedge_pnl:.2f}"
                    )
                else:
                    logger.error(
                        f"[{current_time}] Hedge market-close square-off failed; "
                        f"final cleanup will retry"
                    )
            elif sl_result == "PENDING":
                logger.error(
                    f"[{current_time}] Hedge SL still pending at broker; "
                    f"final cleanup will retry"
                )
            state.last_pnl = (state.post_exit_main_pnl or 0.0) + (
                state.hedge_exit_pnl if state.hedge_exit_pnl is not None else hedge_pnl
            )
            state.hedge_only_mode = False

    def _check_and_act(self, current_time: str):
        """Checks P&L and takes appropriate actions."""
        state = self.position_state
        if state.exit_triggered:
            return

        # Track whether today's low (09:15 open -> now) has been broken
        self._update_day_low_broken()

        pnl_data = self._calculate_pnl()
        total_pnl = pnl_data["total_pnl"]
        total_pnl_with_hedge = pnl_data["total_pnl_with_hedge"]

        # Update max/min P&L and remember the latest mark for final reporting
        state.max_pnl = max(state.max_pnl, total_pnl_with_hedge)
        state.min_pnl = min(state.min_pnl, total_pnl_with_hedge)
        state.last_pnl = total_pnl_with_hedge

        short_legs_pnl = pnl_data["short_legs_pnl"]

        # Log current P&L
        logger.info(
            f"[{current_time}] P&L: ATM={pnl_data['atm_pnl']:.2f}, "
            f"S1={pnl_data['strike_1_pnl']:.2f}, S2={pnl_data['strike_2_pnl']:.2f}, "
            f"SoldLegs={short_legs_pnl:.2f}, Total={total_pnl:.2f}, "
            f"Hedge={pnl_data['hedge_pnl']:.2f}, "
            f"Net={total_pnl_with_hedge:.2f}, DayLowBroken={state.day_low_broken}"
        )

        # ATM trailing-profit exit (same 3k threshold / 2k step logic as the
        # day-breakout strategy). It only becomes active after BOTH short
        # spread legs have been stopped out, so the ATM long keeps offsetting
        # the spreads while they are still open.
        # (Handled by _check_risk_stops below, together with the leg stops.)

        # Profit-protection hedge: when Spread 1 (the first short leg) is
        # still open and in profit by more than the configured amount, buy
        # the opposite hedge to protect those gains against a reversal.
        hedge_profit_trigger = (
            RISK_CONFIG.get("hedge_profit_trigger", 5000.0) * self.x_factor
        )
        if (
            not state.hedge_bought
            and not state.strike_1_exited
            and pnl_data["strike_1_pnl"] > hedge_profit_trigger
        ):
            self._try_buy_hedge(
                current_time,
                f"Spread 1 profit {pnl_data['strike_1_pnl']:.2f} > "
                f"{hedge_profit_trigger:.2f}",
            )

        # Enforce all risk stops (Spread 1, Spread 2, gated ATM trailing,
        # hedge stop-loss). This same helper is also called every 5 minutes
        # between strategy checkpoints, including during the pause.
        self._check_risk_stops(current_time, pnl_data)
        if state.exit_triggered:
            return

        loss_threshold = RISK_CONFIG["loss_threshold"] * self.x_factor
        can_reverse = (
            REVERSAL_CONFIG["enabled"]
            and state.reversal_count < REVERSAL_CONFIG["max_reversals"]
            and (state.day_low_broken or not REVERSAL_CONFIG["require_day_low_break"])
        )

        # At the loss threshold, take the opposite position instead of the loss
        if can_reverse and total_pnl_with_hedge <= loss_threshold:
            if self._reverse_position(current_time, total_pnl_with_hedge):
                return
            if state.exit_triggered:
                return

        # HARD STOP-LOSS CHECK (reversal is still preferred if eligible)
        stop_loss_threshold = RISK_CONFIG["stop_loss_threshold"] * self.x_factor
        if total_pnl_with_hedge < stop_loss_threshold:
            if can_reverse and self._reverse_position(current_time, total_pnl_with_hedge):
                return
            if state.exit_triggered:
                return

            state.exit_triggered = True
            state.exit_time = current_time
            state.exit_reason = f"Stop-loss triggered: Loss {total_pnl_with_hedge:.2f} < {stop_loss_threshold}"
            logger.error(f"Stop-loss triggered: {state.exit_reason}")
            self._handle_stop_loss_exit(current_time, pnl_data)
            return

        # Handle hedging at 11:00
        self._handle_hedging(total_pnl, current_time)

        # Handle spread adjustment
        self._handle_spread_adjustment(total_pnl)

    def _sample_spot(self, current_time: str):
        """Fetches the underlying index LTP and records it in spot_history."""
        state = self.position_state
        try:
            spot_ltp = get_ltp(
                self.smart_api,
                self.inst_config["spot_token"],
                self.inst_config["spot_symbol"],
                self.inst_config["spot_exchange"],
            )
        except Exception as exc:
            logger.warning(f"[{current_time}] Spot fetch failed: {exc}")
            return
        if not spot_ltp or spot_ltp <= 0:
            return
        if state.spot_entry_price is None:
            state.spot_entry_price = spot_ltp
        state.spot_ltp = spot_ltp
        state.spot_history.append({"time": current_time, "ltp": round(spot_ltp, 2)})
        logger.info(
            f"[{current_time}] {self.inst_config['spot_symbol']} spot: {spot_ltp:.2f}"
        )

    def _monitor_loop(self):
        """Main monitor loop."""
        logger.info(f"Starting P&L monitor at {datetime.now().strftime('%H:%M:%S')}")

        # Full strategy checks run at MONITORING_TIMES; the intermediate
        # STOP_CHECK_TIMES only enforce risk stops (including during pauses).
        # SPOT_SAMPLE_TIMES add the every-15-minutes index tracking samples.
        spot_sample_times = set(SPOT_SAMPLE_TIMES)
        event_times = sorted(
            set(MONITORING_TIMES) | set(STOP_CHECK_TIMES) | spot_sample_times
        )

        # Mid-day launches enter immediately; skip checkpoints that already
        # passed so the monitor does not fast-forward to market close.
        entry_hhmm = (self.position_state.entry_time or "00:00")[:5]

        for monitor_time in event_times:
            if monitor_time <= entry_hhmm:
                continue

            if self._stop_requested:
                break

            if (
                self.position_state.exit_triggered
                and not self.position_state.hedge_only_mode
                and not self.position_state.hedge_pending
            ):
                break

            self._wait_until_time(monitor_time)

            if self._stop_requested:
                break

            # Record the underlying index movement at each 15-min sample.
            if monitor_time in spot_sample_times:
                self._sample_spot(monitor_time)

            # Retry a pending hedge once the day's extreme has broken.
            self._check_pending_hedge(monitor_time)

            if self.position_state.exit_triggered:
                if self.position_state.hedge_only_mode:
                    # Hedge-only phase after a stop-loss exit: keep marking
                    # the hedge until its own stop or the 15:10 close.
                    self._check_hedge_only(monitor_time)
                    if (
                        monitor_time == EXIT_TIME
                        or not self.position_state.hedge_only_mode
                    ):
                        break
                    continue
                if self.position_state.hedge_pending:
                    # Stop-loss exit with the hedge still waiting on the
                    # day's extreme break; keep watching until 15:10.
                    if monitor_time == EXIT_TIME:
                        break
                    continue
                break

            # Full strategy check at checkpoints; stop-only otherwise.
            if monitor_time in MONITORING_TIMES:
                self._check_and_act(monitor_time)
            else:
                self._check_stops_only(monitor_time)

            # Exit if this was the last monitoring time
            if monitor_time == EXIT_TIME:
                self.position_state.exit_triggered = True
                self.position_state.exit_time = monitor_time
                self.position_state.exit_reason = "Market close (15:10)"
                logger.info("Market close time reached (15:10)")
                break

        logger.info("P&L monitor stopped")
