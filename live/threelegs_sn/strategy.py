"""
Strategy Runner for SN Combination 3-Leg Options Strategy.
Single-sided run on the instrument (NIFTY or SENSEX) with the nearest
weekly expiry. --side CE/PE forces a direction; AUTO (default) picks CE
when price breaks the day's first 5-minute candle high and PE on a break
of its low.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import time
from datetime import datetime, timedelta
from typing import Dict, Any, Optional

from SmartApi.smartConnect import SmartConnect
from live.threelegs_sn.config import (
    INSTRUMENT_CONFIG,
    ENTRY_TIME,
    EXIT_TIME,
    RISK_CONFIG,
    REENTRY_CONFIG,
)
from live.threelegs_sn.logger import logger
from live.threelegs_sn.executor import (
    login_smart_api,
    get_ltp,
    place_order,
    get_open_positions,
    square_off_all,
    cancel_order,
    place_stop_loss_order,
    round_price_up_to_tick,
)
from live.threelegs_sn.instrument_map import (
    find_expiry_and_strikes,
    get_nearest_expiry_option_map,
)
from live.daybreakout.contract_finder import get_instrument_lot_size
from live.threelegs_sn.monitor import HourlyMonitor, PositionState
from live.threelegs_sn.csv_writer import save_trade_to_csv


def _wait_until(target_hhmm: str, instrument_name: str, label: str):
    """
    Waits for a pre-entry checkpoint. If the target time has already passed
    but the market is still open, proceeds immediately (mid-day launch
    enters at once). After the exit time, waits until tomorrow's target.
    """
    now = datetime.now()
    th, tm = (int(p) for p in target_hhmm.split(":"))
    ch, cm = (int(p) for p in EXIT_TIME.split(":"))
    now_min = now.hour * 60 + now.minute
    target_min = th * 60 + tm
    close_min = ch * 60 + cm
    if target_min <= now_min < close_min:
        return
    target = now.replace(hour=th, minute=tm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    wait_seconds = int((target - now).total_seconds())
    if wait_seconds > 0:
        print(f"[*] [{instrument_name}] Waiting until {label} ({wait_seconds} seconds)...")
        logger.info(f"[{instrument_name}] Waiting until {label} ({wait_seconds} seconds)")
        time.sleep(wait_seconds)


def _position_avg_price(pos: Dict[str, Any]) -> float:
    """Best-effort average entry price from a broker position row."""
    for key in ("averageprice", "avgpr", "avgprice", "avgPrice", "avg_pr"):
        try:
            value = float(pos.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if value > 0:
            return value
    try:
        netqty = int(pos.get("netqty", 0) or 0)
    except (TypeError, ValueError):
        netqty = 0
    side_key = "buyavgprice" if netqty > 0 else "sellavgprice"
    try:
        value = float(pos.get(side_key) or 0)
    except (TypeError, ValueError):
        value = 0.0
    return value if value > 0 else 0.0


def _pending_sl_order_id(smart_api: SmartConnect, symbol: str) -> Optional[str]:
    """Returns the order id of a live broker-side SL order for ``symbol``."""
    try:
        book = smart_api.orderBook()
        orders = (book or {}).get("data") or []
    except Exception as e:
        logger.warning(f"Could not inspect pending orders for {symbol}: {e}")
        return None
    terminal = {"complete", "completed", "rejected", "cancelled", "canceled", "expired"}
    for order in orders:
        if str(order.get("tradingsymbol", "")) != symbol:
            continue
        if "STOPLOSS" not in str(order.get("variety", "")).upper():
            continue
        if str(order.get("status", "")).strip().lower() in terminal:
            continue
        order_id = order.get("orderid")
        if order_id:
            return str(order_id)
    return None


def _adopt_open_positions(
    smart_api: SmartConnect,
    instrument_name: str,
    side: str,
    lots: int,
    spot_ltp: float,
    x_factor: float,
    enable_spread_2: bool,
) -> Optional[PositionState]:
    """
    Adopts an already-open basket instead of placing a second one.

    Returns a populated PositionState when a recognizable basket (or a lone
    hedge) is found, None when the book is flat, and raises RuntimeError when
    open positions cannot be mapped safely — nothing is traded in that case.
    """
    inst_config = INSTRUMENT_CONFIG[instrument_name]
    exchange = inst_config["option_exchange"]
    hedge_mult = inst_config.get("hedge_multiplier", 2)
    strike_step = 50 if instrument_name == "NIFTY" else 100
    now_hhmmss = datetime.now().strftime("%H:%M:%S")
    now_hhmm = now_hhmmss[:5]

    open_positions = get_open_positions(smart_api, instrument_name)
    if open_positions is None:
        raise RuntimeError(
            f"[{instrument_name}] Could not verify open positions; aborting "
            "to avoid doubling an existing basket"
        )
    if not open_positions:
        return None

    option_map, expiry_str = get_nearest_expiry_option_map(instrument_name)
    by_token, by_symbol = {}, {}
    for contract in option_map.values():
        by_token[str(contract["token"])] = contract
        by_symbol[str(contract["symbol"]).upper()] = contract

    matched, unmatched = [], []
    for pos in open_positions:
        token = str(pos.get("symboltoken", "") or "").strip()
        symbol = str(pos.get("tradingsymbol") or pos.get("symbolname") or "").upper()
        contract = by_token.get(token) or by_symbol.get(symbol)
        if contract is None:
            unmatched.append(pos)
        else:
            matched.append((pos, contract))

    if unmatched:
        names = ", ".join(
            str(p.get("tradingsymbol") or p.get("symbolname") or "?")
            for p in unmatched
        )
        raise RuntimeError(
            f"[{instrument_name}] Open position(s) that are not part of the "
            f"{side} basket on expiry {expiry_str}: {names}. Square them off "
            "manually or reconcile them before launching."
        )

    longs = {"CE": [], "PE": []}
    shorts = {"CE": [], "PE": []}
    for pos, contract in matched:
        try:
            qty = int(pos.get("netqty", 0) or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty > 0:
            longs[contract["option_type"]].append((pos, contract, qty))
        elif qty < 0:
            shorts[contract["option_type"]].append((pos, contract, qty))

    lot_size = None
    for group in (longs["CE"], longs["PE"], shorts["CE"], shorts["PE"]):
        for _, contract, _ in group:
            if contract.get("lot_size"):
                lot_size = int(float(contract["lot_size"]))
                break
        if lot_size:
            break
    if not lot_size:
        try:
            lot_size = int(float(get_instrument_lot_size(instrument_name, exchange)))
        except Exception:
            lot_size = None
    expected_qty = lots * lot_size if lot_size else None

    short_types = [t for t in ("CE", "PE") if shorts[t]]
    long_types = [t for t in ("CE", "PE") if longs[t]]

    hedge_only = False
    if len(short_types) == 1:
        basket_side = short_types[0]
    elif not short_types:
        if len(long_types) == 2:
            if not expected_qty:
                raise RuntimeError(
                    f"[{instrument_name}] Open positions are ambiguous "
                    "(could not determine leg quantities); aborting adoption"
                )
            basket_side = min(
                long_types,
                key=lambda t: abs(sum(q for _, _, q in longs[t]) - expected_qty),
            )
        elif len(long_types) == 1:
            only_type = long_types[0]
            only_qty = sum(q for _, _, q in longs[only_type])
            if expected_qty and only_qty >= expected_qty * hedge_mult * 0.75:
                # Quantity matches the hedge multiplier -> lone hedge remnant.
                basket_side = "PE" if only_type == "CE" else "CE"
                hedge_only = True
            else:
                basket_side = only_type
        else:
            raise RuntimeError(
                f"[{instrument_name}] No recognizable option legs in open "
                "positions; aborting adoption"
            )
    else:
        raise RuntimeError(
            f"[{instrument_name}] Open shorts on both CE and PE; ambiguous "
            "basket; aborting adoption"
        )

    if basket_side != side.upper():
        logger.warning(
            f"[{instrument_name}] Open basket is {basket_side} but --side "
            f"{side} was requested; adopting the actual {basket_side} basket"
        )
        print(f"[!] Open positions are {basket_side}; adopting actual side (requested {side})")

    hedge_type = "PE" if basket_side == "CE" else "CE"

    if (
        len(longs[basket_side]) > 1
        or len(longs[hedge_type]) > 1
    ):
        raise RuntimeError(
            f"[{instrument_name}] Ambiguous open positions for the "
            f"{basket_side} basket; aborting adoption"
        )

    atm_candidates = longs[basket_side][:1]
    hedge_candidates = longs[hedge_type][:1]
    side_shorts = shorts[basket_side]
    if len(side_shorts) > 2:
        raise RuntimeError(
            f"[{instrument_name}] More than two open short legs for the "
            f"{basket_side} basket; aborting adoption"
        )

    if atm_candidates:
        atm_strike = float(atm_candidates[0][1]["strike"])
    else:
        atm_strike = float(int(round(spot_ltp / strike_step) * strike_step))
    side_shorts = sorted(
        side_shorts,
        key=lambda item: abs(float(item[1]["strike"]) - atm_strike),
    )

    if basket_side == "CE":
        nominal_s1 = atm_strike + inst_config["spread_1"]
        nominal_s2 = atm_strike + inst_config["spread_2"]
        nominal_hedge = int(round((atm_strike - inst_config["spread_1"]) / strike_step) * strike_step)
    else:
        nominal_s1 = atm_strike - inst_config["spread_1"]
        nominal_s2 = atm_strike - inst_config["spread_2"]
        nominal_hedge = int(round((atm_strike + inst_config["spread_1"]) / strike_step) * strike_step)

    strike_1_val = float(side_shorts[0][1]["strike"]) if side_shorts else nominal_s1
    strike_2_val = float(side_shorts[1][1]["strike"]) if len(side_shorts) > 1 else nominal_s2

    def _entry_price(pos, contract) -> float:
        price = _position_avg_price(pos)
        if price <= 0:
            price = get_ltp(smart_api, contract["token"], contract["symbol"], exchange)
            logger.warning(
                f"Adopted {contract['symbol']}: broker avg price missing; "
                f"using current LTP {price:.2f} as entry (P&L tracking approximate)"
            )
        return price

    def _pack(cand):
        if cand is None:
            return None
        pos, contract, qty = cand
        return {
            "qty": abs(qty),
            "token": str(contract["token"]),
            "symbol": contract["symbol"],
            "strike": float(contract["strike"]),
            "entry": _entry_price(pos, contract),
        }

    atm_pack = _pack(atm_candidates[0] if atm_candidates else None)
    s1_pack = _pack(side_shorts[0] if side_shorts else None)
    s2_pack = _pack(side_shorts[1] if len(side_shorts) > 1 else None)
    hedge_pack = _pack(hedge_candidates[0] if hedge_candidates else None)

    main_packs = [p for p in (atm_pack, s1_pack, s2_pack) if p]
    quantities = {p["qty"] for p in main_packs}
    if len(quantities) > 1:
        raise RuntimeError(
            f"[{instrument_name}] Inconsistent leg quantities "
            f"{sorted(quantities)}; aborting adoption"
        )
    total_quantity = quantities.pop() if quantities else None
    if total_quantity is None:
        hedge_qty = hedge_pack["qty"] if hedge_pack else 0
        total_quantity = hedge_qty // hedge_mult if hedge_mult else hedge_qty

    if not lot_size and total_quantity:
        lot_size = total_quantity // max(1, lots) or None
    lots_effective = (
        (total_quantity // lot_size) if (lot_size and total_quantity) else lots
    )

    adopted_spread_2 = len(side_shorts) >= 2 or (
        enable_spread_2 and len(side_shorts) >= 1
    )

    missing = []
    if atm_pack is None:
        missing.append("ATM")
    if s1_pack is None:
        missing.append("Spread 1")
    if adopted_spread_2 and s2_pack is None:
        missing.append("Spread 2")
    if missing:
        logger.warning(
            f"[{instrument_name}] Adopted basket is missing {', '.join(missing)} "
            "leg(s); treating them as already closed (their realized P&L is "
            "not included in the final P&L)"
        )

    hedge_token = hedge_symbol = ""
    hedge_strike_val = float(nominal_hedge)
    if hedge_pack:
        hedge_token, hedge_symbol = hedge_pack["token"], hedge_pack["symbol"]
        hedge_strike_val = hedge_pack["strike"]
    else:
        # Resolve the hedge contract anyway so the monitor can still buy it
        # later at the configured triggers.
        hedge_contract = option_map.get((float(nominal_hedge), hedge_type))
        if hedge_contract:
            hedge_token = str(hedge_contract["token"])
            hedge_symbol = hedge_contract["symbol"]
            hedge_strike_val = float(hedge_contract["strike"])
        else:
            logger.warning(
                f"[{instrument_name}] Could not resolve hedge contract "
                f"{nominal_hedge} {hedge_type}; hedge buys will fail"
            )

    state = PositionState(
        entry_time=now_hhmmss,
        side=basket_side,
        atm_strike=int(atm_strike),
        strike_1=int(strike_1_val),
        strike_2=int(strike_2_val),
        hedge_strike=int(hedge_strike_val),
        hedge_type=hedge_type,
        lot_size=int(lot_size) if lot_size else 0,
        lots=int(lots_effective),
        total_quantity=int(total_quantity),
        exchange=exchange,
        atm_token=atm_pack["token"] if atm_pack else "",
        atm_symbol=atm_pack["symbol"] if atm_pack else "",
        strike_1_token=s1_pack["token"] if s1_pack else "",
        strike_1_symbol=s1_pack["symbol"] if s1_pack else "",
        strike_2_token=s2_pack["token"] if s2_pack else "",
        strike_2_symbol=s2_pack["symbol"] if s2_pack else "",
        hedge_token=hedge_token,
        hedge_symbol=hedge_symbol,
        atm_entry_price=atm_pack["entry"] if atm_pack else 0.0,
        strike_1_entry_price=s1_pack["entry"] if s1_pack else 0.0,
        strike_2_entry_price=s2_pack["entry"] if s2_pack else 0.0,
        current_spread_2=int(strike_2_val),
        current_strike_2_token=s2_pack["token"] if s2_pack else "",
        current_strike_2_symbol=s2_pack["symbol"] if s2_pack else "",
        current_strike_2_entry_price=s2_pack["entry"] if s2_pack else 0.0,
        spread_2_enabled=adopted_spread_2,
        hedge_bought=hedge_pack is not None,
        hedge_entry_price=hedge_pack["entry"] if hedge_pack else None,
        hedge_buy_time=now_hhmm if hedge_pack else None,
        hedge_quantity=hedge_pack["qty"] if hedge_pack else None,
        atm_exited=atm_pack is None,
        atm_exit_time=now_hhmm if atm_pack is None else None,
        atm_exit_pnl=0.0 if atm_pack is None else None,
        strike_1_exited=s1_pack is None,
        strike_1_exit_time=now_hhmm if s1_pack is None else None,
        strike_1_exit_pnl=0.0 if s1_pack is None else None,
        strike_2_exited=adopted_spread_2 and s2_pack is None,
        strike_2_exit_time=(
            now_hhmm if (adopted_spread_2 and s2_pack is None) else None
        ),
        strike_2_exit_pnl=0.0 if (adopted_spread_2 and s2_pack is None) else None,
        adopted=True,
        spot_entry_price=spot_ltp,
    )

    if hedge_only:
        state.exit_triggered = True
        state.exit_time = now_hhmm
        state.exit_reason = (
            "Adopted hedge-only position (main legs already closed)"
        )
        state.stop_loss_exit = True
        state.post_exit_main_pnl = 0.0
        state.hedge_only_mode = True
        logger.warning(
            f"[{instrument_name}] Only the hedge leg {hedge_type} "
            f"{state.hedge_strike} is open; adopted in hedge-only mode. "
            "Earlier main-leg realized P&L is unknown and treated as 0."
        )

    # Attach or place the broker-side hedge SL, mirroring _buy_hedge, so an
    # adopted hedge keeps the same exchange-side protection.
    if state.hedge_bought and state.hedge_symbol:
        existing_sl = _pending_sl_order_id(smart_api, state.hedge_symbol)
        if existing_sl:
            state.hedge_sl_order_id = existing_sl
            logger.info(
                f"[{instrument_name}] Adopted hedge: reusing pending broker "
                f"SL order {existing_sl}"
            )
        else:
            hedge_stop_loss = (
                inst_config.get("hedge_stop_loss", 15000) * (x_factor or 1.0)
            )
            hedge_qty = state.hedge_quantity or state.total_quantity * hedge_mult
            hedge_entry = state.hedge_entry_price or 0.0
            if hedge_stop_loss > 0 and hedge_qty > 0 and hedge_entry > 0:
                trigger = hedge_entry - hedge_stop_loss / hedge_qty
                if trigger > 0:
                    sl_id = place_stop_loss_order(
                        smart_api,
                        state.hedge_symbol,
                        state.hedge_token,
                        "SELL",
                        hedge_qty,
                        trigger,
                        exchange,
                        product_type="INTRADAY",
                        paper_trade=False,
                    )
                    if sl_id:
                        state.hedge_sl_order_id = sl_id
                        state.hedge_sl_trigger_price = round_price_up_to_tick(trigger)
                        logger.info(
                            f"[{instrument_name}] Adopted hedge: placed broker "
                            f"SL at trigger {state.hedge_sl_trigger_price:.2f}"
                        )
                    else:
                        logger.warning(
                            f"[{instrument_name}] Adopted hedge: broker SL "
                            "placement failed; monitor polling will enforce it"
                        )

    summary = (
        f"[{instrument_name}] Adopted existing {basket_side} basket on expiry "
        f"{expiry_str}: ATM={state.atm_strike} {'open' if atm_pack else 'closed'}, "
        f"S1={state.strike_1} {'open' if s1_pack else 'closed'}, "
        f"S2={state.strike_2} {'open' if s2_pack else 'closed'}, "
        f"hedge={state.hedge_strike} {hedge_type} "
        f"{'open' if hedge_pack else 'not held'}; qty={total_quantity}"
    )
    print(f"[!] {summary}")
    logger.warning(summary)
    return state


def _monitor_and_finalize(
    smart_api: SmartConnect,
    position_state: PositionState,
    paper_trade: bool,
    x_factor: float,
    instrument_name: str,
    lots: int,
    _reentry_count: int = 0,
) -> Dict[str, Any]:
    """Runs the P&L monitor to completion, squares off, and builds the result."""
    exchange = position_state.exchange

    # Start hourly monitor
    monitor = HourlyMonitor(
        smart_api,
        position_state,
        paper_trade=paper_trade,
        x_factor=x_factor,
        instrument_name=instrument_name,
    )
    monitor_thread = monitor.start()

    # Broker-side backstop SLs on the short legs (2x day stop). Placed for
    # both fresh entries and adopted positions.
    monitor.place_basket_sl_orders()

    # Wait for monitor to complete
    monitor_thread.join()

    # Square off all positions
    print(f"\n[*] [{instrument_name}] Strategy completed. Exit reason: {position_state.exit_reason}")
    logger.info(f"[{instrument_name}] Strategy completed. Exit reason: {position_state.exit_reason}")

    if not paper_trade:
        # Clear any pending broker-side hedge SL before squaring off
        if position_state.hedge_sl_order_id:
            if cancel_order(smart_api, position_state.hedge_sl_order_id, "STOPLOSS"):
                position_state.hedge_sl_order_id = None
            else:
                logger.warning(
                    f"[{instrument_name}] Could not cancel hedge SL order "
                    f"{position_state.hedge_sl_order_id}; square-off will use "
                    f"actual broker positions"
                )
        # Clear any pending broker-side basket SL orders on the short legs —
        # a leftover BUY stop would reopen a leg after square-off.
        for leg_name, sl in list(position_state.basket_sl_orders.items()):
            if cancel_order(smart_api, sl["order_id"], "STOPLOSS"):
                position_state.basket_sl_orders.pop(leg_name, None)
            else:
                logger.warning(
                    f"[{instrument_name}] Could not cancel basket SL order "
                    f"{sl['order_id']} ({leg_name}); check for stray orders"
                )
        # Guarantee every still-open leg is squared off at exit: retry until
        # the broker shows a flat book for this instrument. Covers legs that
        # were never early-exited, failed orders and transient API errors.
        for attempt in range(1, 4):
            open_positions = get_open_positions(smart_api, instrument_name)
            if open_positions is None:
                logger.error(
                    f"[{instrument_name}] Position check failed "
                    f"(square-off attempt {attempt}/3); retrying"
                )
                time.sleep(5)
                continue
            if not open_positions:
                break
            print(
                f"[*] [{instrument_name}] Square-off attempt {attempt}/3: "
                f"{len(open_positions)} open position(s)"
            )
            logger.info(
                f"[{instrument_name}] Square-off attempt {attempt}/3: "
                f"{len(open_positions)} open position(s)"
            )
            square_off_all(smart_api, open_positions, paper_trade=False, exchange=exchange)
            time.sleep(5)

        remaining = get_open_positions(smart_api, instrument_name)
        if remaining:
            msg = (
                f"[{instrument_name}] {len(remaining)} position(s) STILL OPEN "
                f"after square-off retries - MANUAL ACTION REQUIRED"
            )
            print(f"[!] {msg}")
            logger.error(msg)
    else:
        print(f"[PAPER TRADE] [{instrument_name}] Would square off all positions at market")
        logger.info(f"[PAPER TRADE] [{instrument_name}] Would square off all positions at market")

    # Final P&L is the P&L at the exit mark (realized)
    final_pnl = position_state.last_pnl if position_state.exit_triggered else 0.0

    result = {
        "status": "completed",
        "instrument": instrument_name,
        "side": position_state.side,
        "entry_time": position_state.entry_time,
        "exit_time": position_state.exit_time,
        "exit_reason": position_state.exit_reason,
        "atm_strike": position_state.atm_strike,
        "strike_1": position_state.strike_1,
        "strike_2": position_state.strike_2,
        "spread_2_enabled": position_state.spread_2_enabled,
        "hedge_strike": position_state.hedge_strike,
        "hedge_type": position_state.hedge_type,
        "hedge_bought": position_state.hedge_bought,
        "hedge_exited": position_state.hedge_exited,
        "hedge_exit_time": position_state.hedge_exit_time,
        "hedge_exit_pnl": position_state.hedge_exit_pnl,
        "hedge_sl_order_id": position_state.hedge_sl_order_id,
        "hedge_sl_trigger_price": position_state.hedge_sl_trigger_price,
        "adopted": bool(getattr(position_state, "adopted", False)),
        "leg_1_exited": position_state.strike_1_exited,
        "leg_1_exit_time": position_state.strike_1_exit_time,
        "leg_1_exit_pnl": position_state.strike_1_exit_pnl,
        "leg_2_exited": position_state.strike_2_exited,
        "leg_2_exit_time": position_state.strike_2_exit_time,
        "leg_2_exit_pnl": position_state.strike_2_exit_pnl,
        "atm_exited": position_state.atm_exited,
        "atm_exit_time": position_state.atm_exit_time,
        "atm_exit_pnl": position_state.atm_exit_pnl,
        "atm_max_pnl": position_state.atm_max_pnl,
        "atm_locked_profit": position_state.atm_locked_profit,
        "final_pnl": final_pnl,
        "spot_entry_price": position_state.spot_entry_price,
        "spot_ltp": position_state.spot_ltp,
        "spot_history": position_state.spot_history,
        "max_pnl": position_state.max_pnl,
        "min_pnl": position_state.min_pnl,
        "lots": lots,
        "x_factor": x_factor,
        "lot_size": position_state.lot_size,
        "total_quantity": position_state.total_quantity,
    }

    return _watch_for_reentry(
        smart_api=smart_api,
        result=result,
        side=position_state.side,
        lots=lots,
        paper_trade=paper_trade,
        instrument_name=instrument_name,
        x_factor=x_factor,
        enable_spread_2=position_state.spread_2_enabled,
        reentry_count=_reentry_count,
    )


def _parse_candle_ts(ts) -> datetime:
    """Parse a SmartAPI candle timestamp (ISO or 'YYYY-MM-DD HH:MM[:SS]')."""
    raw = str(ts).replace("T", " ").split("+")[0].split("Z")[0].strip()
    if len(raw) == 16:
        raw += ":00"
    return datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")


def _fetch_15m_spot_candles(smart_api: SmartConnect, inst_config: Dict[str, Any]):
    """Fetches today's 15-minute spot candles for the instrument (09:15 -> now)."""
    now = datetime.now()
    day_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
    try:
        res = smart_api.getCandleData({
            "exchange": inst_config["spot_exchange"],
            "symboltoken": str(inst_config["spot_token"]),
            "interval": "FIFTEEN_MINUTE",
            "fromdate": day_open.strftime("%Y-%m-%d %H:%M"),
            "todate": now.strftime("%Y-%m-%d %H:%M"),
        })
    except Exception as e:
        logger.warning(f"15m spot candle fetch failed: {e}")
        return []
    return (res or {}).get("data") or []


def _fetch_5m_spot_candles(smart_api: SmartConnect, inst_config: Dict[str, Any]):
    """Fetches today's 5-minute spot candles for the instrument (09:15 -> now)."""
    now = datetime.now()
    day_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
    try:
        res = smart_api.getCandleData({
            "exchange": inst_config["spot_exchange"],
            "symboltoken": str(inst_config["spot_token"]),
            "interval": "FIVE_MINUTE",
            "fromdate": day_open.strftime("%Y-%m-%d %H:%M"),
            "todate": now.strftime("%Y-%m-%d %H:%M"),
        })
    except Exception as e:
        logger.warning(f"5m spot candle fetch failed: {e}")
        return []
    return (res or {}).get("data") or []


def _auto_side_from_first_5m(candles, now: Optional[datetime] = None, deadline: str = None):
    """
    AUTO side selection from the day's first 5-minute candle (09:15-09:20).

    The first candle defines a range [low, high]. Each later 5m candle that
    completed before ``deadline`` is checked in order: a break above the
    range high selects CE, a break below the range low selects PE.
    deadline defaults to ENTRY_TIME (09:30); "09:45" is the 15-minute
    inside-range extension. Returns (side, reason); side is None when no
    break has occurred yet.
    """
    now = now or datetime.now()
    deadline = deadline or ENTRY_TIME
    first = None
    candidates = []
    for c in candles or []:
        try:
            ts = _parse_candle_ts(c[0])
        except Exception:
            continue
        hhmm = ts.strftime("%H:%M")
        if hhmm == "09:15":
            first = c
        elif "09:20" <= hhmm < deadline:
            candidates.append((ts, c))
    if first is None:
        return None, "first 5m candle (09:15-09:20) not available"

    range_high = float(first[2])
    range_low = float(first[3])
    candidates.sort(key=lambda item: item[0])
    for ts, c in candidates:
        if ts + timedelta(minutes=5) > now:
            continue  # candle still forming
        c_hhmm = ts.strftime("%H:%M")
        c_open, c_high, c_low, c_close = float(c[1]), float(c[2]), float(c[3]), float(c[4])
        broke_high = c_high > range_high
        broke_low = c_low < range_low
        if broke_high and broke_low:
            side = "CE" if c_close > c_open else "PE"
            reason = (
                f"5m candle {c_hhmm} broke both bounds [{range_low:.2f}, {range_high:.2f}]; "
                f"close {c_close:.2f} vs open {c_open:.2f}"
            )
            return side, reason
        if broke_high:
            return "CE", f"5m candle {c_hhmm} high {c_high:.2f} > first-5m high {range_high:.2f}"
        if broke_low:
            return "PE", f"5m candle {c_hhmm} low {c_low:.2f} < first-5m low {range_low:.2f}"
    return None, (
        f"no break of first-5m range [{range_low:.2f}, {range_high:.2f}] before {deadline}"
    )


def _resolve_auto_side(smart_api: SmartConnect, inst_config: Dict[str, Any], instrument_name: str):
    """
    Resolves the AUTO side. Checks completed 5m candles immediately; if the
    09:25-09:30 candle has not closed yet, waits for ENTRY_TIME and re-checks
    once. If the range is still unbroken at ENTRY_TIME, waits another 15
    minutes (through the 09:40 candle) - a break in that window still picks
    the side, otherwise PE is taken by default. Returns (side, reason);
    side is None only when the first-5m candle itself is unavailable.
    """
    side, reason = _auto_side_from_first_5m(_fetch_5m_spot_candles(smart_api, inst_config))
    if side is not None:
        return side, reason

    now = datetime.now()
    th, tm = (int(p) for p in ENTRY_TIME.split(":"))
    entry_dt = now.replace(hour=th, minute=tm, second=0, microsecond=0)
    if now < entry_dt + timedelta(minutes=2):
        _wait_until(ENTRY_TIME, instrument_name, f"{ENTRY_TIME} for AUTO side decision")
        time.sleep(8)  # let the 09:25-09:30 candle close
        side, reason = _auto_side_from_first_5m(_fetch_5m_spot_candles(smart_api, inst_config))
        if side is not None:
            return side, reason

    # Inside-range extension: wait 15 minutes, then re-check through 09:45.
    extended_dt = entry_dt + timedelta(minutes=15)
    extended_hhmm = extended_dt.strftime("%H:%M")
    now = datetime.now()
    if now < extended_dt + timedelta(minutes=2):
        _wait_until(extended_hhmm, instrument_name, f"{extended_hhmm} for AUTO side extension")
        time.sleep(8)  # let the 09:40-09:45 candle close
    if reason.startswith("no break") or side is None:
        side, reason = _auto_side_from_first_5m(
            _fetch_5m_spot_candles(smart_api, inst_config), deadline=extended_hhmm
        )
        if side is not None:
            return side, reason
        if reason.startswith("no break"):
            return "PE", f"{reason}; default PE after 15-min wait"
    return side, reason


def _is_reentry_exit(exit_reason: str) -> bool:
    """True for Spread-1 stop-loss / broker SL on Spread 1 / trailing-profit exits."""
    r = (exit_reason or "").lower()
    return (
        ("spread 1" in r and "stop-loss" in r)
        or "broker sl fired on spread 1" in r
        or "trailing profit" in r
    )


def _seconds_to_next_15m_close(now: datetime, buffer_seconds: int) -> float:
    """Seconds until the next 15-minute candle close plus a small buffer."""
    minute_offset = now.minute % 15
    second_offset = now.second
    if minute_offset == 0 and second_offset < buffer_seconds:
        return max(1.0, float(buffer_seconds - second_offset))
    minutes_to_next = 15 - minute_offset if minute_offset > 0 else 15
    next_close = now.replace(second=0, microsecond=0) + timedelta(minutes=minutes_to_next)
    return max(1.0, (next_close + timedelta(seconds=buffer_seconds) - now).total_seconds())


def _watch_for_reentry(
    smart_api: SmartConnect,
    result: Dict[str, Any],
    side: str,
    lots: int,
    paper_trade: bool,
    instrument_name: str,
    x_factor: float,
    enable_spread_2: bool,
    reentry_count: int,
) -> Dict[str, Any]:
    """
    Re-entry watch after a qualifying exit. Records the day's high (CE) or
    low (PE) from 15-min spot candles at exit, then keeps watching: when a
    completed 15-min candle breaks that level, the same side is re-entered.
    """
    if not REENTRY_CONFIG.get("enabled"):
        return result
    if reentry_count >= REENTRY_CONFIG.get("max_reentries", 3):
        return result

    exit_reason = result.get("exit_reason") or ""
    if not _is_reentry_exit(exit_reason):
        return result

    direction = (side or "").upper()
    if direction not in ("CE", "PE"):
        return result

    inst_config = INSTRUMENT_CONFIG[instrument_name]
    candles = _fetch_15m_spot_candles(smart_api, inst_config)
    if not candles:
        logger.warning(f"[{instrument_name}] Re-entry watch skipped: no spot candles")
        return result

    # Day extreme so far (the still-forming candle's partial high/low counts).
    day_high = max(float(c[2]) for c in candles)
    day_low = min(float(c[3]) for c in candles)
    level = day_high if direction == "CE" else day_low
    level_label = "day high" if direction == "CE" else "day low"

    print(
        f"[*] [{instrument_name}] Re-entry watch armed: {direction} re-enters on "
        f"15m break of {level_label} {level:.2f} (exit: {exit_reason})"
    )
    logger.info(
        f"[{instrument_name}] Re-entry watch armed: {direction} level {level:.2f} "
        f"(exit: {exit_reason})"
    )

    latest_entry = REENTRY_CONFIG.get("latest_entry_time", "14:30")
    buffer_seconds = int(REENTRY_CONFIG.get("candle_buffer_seconds", 5))

    while True:
        now = datetime.now()
        now_hhmm = now.strftime("%H:%M")
        if now_hhmm >= latest_entry or now_hhmm >= EXIT_TIME:
            logger.info(f"[{instrument_name}] Re-entry watch ended at {now_hhmm}")
            return result

        time.sleep(_seconds_to_next_15m_close(now, buffer_seconds))

        now = datetime.now()
        now_hhmm = now.strftime("%H:%M")
        if now_hhmm >= latest_entry or now_hhmm >= EXIT_TIME:
            return result

        candles = _fetch_15m_spot_candles(smart_api, inst_config)
        completed = []
        for c in candles:
            try:
                if _parse_candle_ts(c[0]) + timedelta(minutes=15) <= now:
                    completed.append(c)
            except Exception:
                continue
        if not completed:
            continue

        last = completed[-1]
        c_time = str(last[0])[11:16]
        c_high = float(last[2])
        c_low = float(last[3])

        if direction == "CE" and c_high > level:
            trigger = f"15m candle {c_time} high {c_high:.2f} > {level_label} {level:.2f}"
        elif direction == "PE" and c_low < level:
            trigger = f"15m candle {c_time} low {c_low:.2f} < {level_label} {level:.2f}"
        else:
            continue

        print(f"[+] [{instrument_name}] Re-entry triggered: {trigger}")
        logger.info(f"[{instrument_name}] Re-entry triggered: {trigger}")

        # Persist this completed trade before re-entering — main.py only
        # saves the final result, so without this every earlier exit on a
        # re-entry day would be a "ghost" missing from trades.csv.
        try:
            save_trade_to_csv(result)
        except Exception as exc:
            logger.error(
                f"[{instrument_name}] Failed to save trade to CSV: {exc}"
            )

        return run_3leg_strategy(
            smart_api=smart_api,
            side=direction,
            lots=lots,
            paper_trade=paper_trade,
            instrument_name=instrument_name,
            x_factor=x_factor,
            enable_spread_2=enable_spread_2,
            _reentry_count=reentry_count + 1,
        )


def run_3leg_strategy(
    smart_api: SmartConnect,
    side: str = "AUTO",
    lots: int = 5,
    paper_trade: bool = False,
    instrument_name: str = "NIFTY",
    x_factor: float = 1.0,
    enable_spread_2: bool = False,
    _reentry_count: int = 0,
) -> Dict[str, Any]:
    """
    Runs the 3-leg strategy once on the selected instrument/side.

    Args:
        smart_api: SmartConnect instance
        side: "CE", "PE", or "AUTO" (default: AUTO = first-5m range breakout)
        lots: Effective number of lots to trade (already scaled by x_factor)
        paper_trade: If True, skip actual order placement
        instrument_name: Instrument to trade (NIFTY or SENSEX)
        x_factor: Multiplier used to scale monetary risk limits
        enable_spread_2: If True, trade the third (Spread 2) leg

    Returns:
        Dict with strategy results
    """
    inst_config = INSTRUMENT_CONFIG[instrument_name]
    if x_factor <= 0:
        x_factor = 1.0

    logger.info(f"Starting SN Combination strategy on {instrument_name} side={side} x_factor={x_factor}")
    
    # Wait until 9:25 to fetch data before entry
    _wait_until("09:25", instrument_name, "9:25 AM")

    # Fetch current spot LTP at 9:30
    print(f"[*] [{instrument_name}] Fetching spot LTP at {datetime.now().strftime('%H:%M:%S')}...")
    logger.info(f"[{instrument_name}] Fetching spot LTP for entry")
    spot_ltp = get_ltp(
        smart_api,
        inst_config["spot_token"],
        inst_config["spot_symbol"],
        inst_config["spot_exchange"]
    )
    print(f"[+] [{instrument_name}] Current Spot: {spot_ltp:.2f}")
    logger.info(f"[{instrument_name}] Current Spot: {spot_ltp:.2f}")

    # Resolve the trade side. AUTO watches the first 5-minute candle's range:
    # a break above its high selects CE, a break below its low selects PE.
    side_upper = (side or "AUTO").upper()
    chosen_side = None
    decision_reason = ""
    if side_upper == "AUTO":
        chosen_side, decision_reason = _resolve_auto_side(
            smart_api, inst_config, instrument_name
        )
        if chosen_side is not None:
            # Refresh spot so strike selection uses the price at decision time
            spot_ltp = get_ltp(
                smart_api,
                inst_config["spot_token"],
                inst_config["spot_symbol"],
                inst_config["spot_exchange"]
            )
            print(f"[+] [{instrument_name}] Current Spot: {spot_ltp:.2f}")
            logger.info(f"[{instrument_name}] Current Spot (AUTO decision): {spot_ltp:.2f}")
    elif side_upper in ("CE", "PE"):
        chosen_side = side_upper
        decision_reason = f"Manual {side_upper} mode"
    else:
        raise ValueError(f"Invalid side '{side}': must be CE, PE or AUTO")

    print(f"[+] [{instrument_name}] Side: {chosen_side or 'AUTO pending'} ({decision_reason})")
    logger.info(f"[{instrument_name}] Side: {chosen_side or 'AUTO pending'} - {decision_reason}")

    # Adopt an already-open basket instead of doubling it when the script is
    # relaunched while legs are still open. Paper mode never adopts.
    adopted_state = (
        None
        if paper_trade
        else _adopt_open_positions(
            smart_api=smart_api,
            instrument_name=instrument_name,
            side=chosen_side or "AUTO",
            lots=lots,
            spot_ltp=spot_ltp,
            x_factor=x_factor,
            enable_spread_2=enable_spread_2,
        )
    )
    if adopted_state is not None:
        return _monitor_and_finalize(
            smart_api=smart_api,
            position_state=adopted_state,
            paper_trade=paper_trade,
            x_factor=x_factor,
            instrument_name=instrument_name,
            lots=lots,
            _reentry_count=_reentry_count,
        )

    if chosen_side is None:
        msg = (
            f"[{instrument_name}] AUTO side undecided ({decision_reason}); "
            "no trade today"
        )
        print(f"[!] {msg}")
        logger.info(msg)
        return {
            "error": msg,
            "status": "no_trade",
            "side": "AUTO",
            "instrument": instrument_name,
            "exit_reason": decision_reason,
            "final_pnl": 0.0,
            "max_pnl": 0.0,
            "min_pnl": 0.0,
        }

    # Find expiry and strikes
    strike_info = find_expiry_and_strikes(spot_ltp, chosen_side, instrument_name=instrument_name)

    atm_strike = strike_info["atm"]
    strike_1 = strike_info["strike_1"]
    strike_2 = strike_info["strike_2"]
    hedge_strike = strike_info["hedge_strike"]
    hedge_type = strike_info["hedge_type"]
    option_map = strike_info["option_map"]
    lot_size = strike_info["lot_size"]
    exchange = strike_info["exchange"]

    print(f"[+] [{instrument_name}] Strike Selection:")
    print(f"    ATM: {atm_strike} {chosen_side}")
    print(f"    Spread 1: {strike_1} {chosen_side}")
    print(f"    Spread 2: {strike_2} {chosen_side}")
    print(f"    Hedge: {hedge_strike} {hedge_type}")
    print(f"    Lot Size: {lot_size}")
    print(f"    Spread 2 Leg: {'ENABLED' if enable_spread_2 else 'DISABLED (2-leg mode)'}")
    logger.info(f"[{instrument_name}] Strike Selection - ATM: {atm_strike}, S1: {strike_1}, S2: {strike_2}, Hedge: {hedge_strike} {hedge_type}, Lot Size: {lot_size}, Spread 2: {'enabled' if enable_spread_2 else 'disabled'}")

    # Get contract info
    atm_key = (float(atm_strike), chosen_side)
    strike_1_key = (float(strike_1), chosen_side)
    strike_2_key = (float(strike_2), chosen_side)
    hedge_key = (float(hedge_strike), hedge_type)

    required_keys = [atm_key, strike_1_key, hedge_key]
    if enable_spread_2:
        required_keys.append(strike_2_key)
    if any(key not in option_map for key in required_keys):
        raise RuntimeError("Required contracts not found in option map")

    atm_contract = option_map[atm_key]
    strike_1_contract = option_map[strike_1_key]
    strike_2_contract = option_map[strike_2_key] if enable_spread_2 else None
    hedge_contract = option_map[hedge_key]

    # Use the lot size from the actual contract for more accuracy
    actual_lot_size = atm_contract.get("lot_size") or lot_size
    try:
        actual_lot_size = int(float(actual_lot_size))
    except (TypeError, ValueError):
        actual_lot_size = int(lot_size)
    print(f"[*] [{instrument_name}] Using actual lot size from contract: {actual_lot_size}")
    logger.info(f"[{instrument_name}] Using actual lot size from contract: {actual_lot_size}")

    total_quantity = lots * actual_lot_size

    # Validate quantity is a multiple of lot size
    if total_quantity % actual_lot_size != 0:
        print(f"[!] [{instrument_name}] Warning: Quantity {total_quantity} is not a multiple of lot size {actual_lot_size}")
        total_quantity = (total_quantity // actual_lot_size) * actual_lot_size
        print(f"[!] [{instrument_name}] Adjusted quantity to {total_quantity}")

    if total_quantity < actual_lot_size:
        print(f"[!] [{instrument_name}] Warning: Quantity {total_quantity} is less than lot size {actual_lot_size}")
        total_quantity = actual_lot_size
        print(f"[!] [{instrument_name}] Adjusted quantity to minimum lot size: {total_quantity}")

    print(f"[*] [{instrument_name}] Order Quantity: {total_quantity} ({lots} lots × {actual_lot_size} lot size)")
    logger.info(f"[{instrument_name}] Order Quantity: {total_quantity} ({lots} lots × {actual_lot_size} lot size)")

    # Wait until 9:30 for entry
    _wait_until(ENTRY_TIME, instrument_name, f"{ENTRY_TIME} for entry")

    # Get entry prices
    print(f"[*] [{instrument_name}] Fetching entry prices at {datetime.now().strftime('%H:%M:%S')}...")
    logger.info(f"[{instrument_name}] Fetching entry prices")

    atm_entry_price = get_ltp(smart_api, atm_contract["token"], atm_contract["symbol"], exchange)
    strike_1_entry_price = get_ltp(smart_api, strike_1_contract["token"], strike_1_contract["symbol"], exchange)
    strike_2_entry_price = 0.0
    if enable_spread_2:
        strike_2_entry_price = get_ltp(smart_api, strike_2_contract["token"], strike_2_contract["symbol"], exchange)

    print(f"[+] [{instrument_name}] Entry Prices:")
    print(f"    ATM: {atm_entry_price:.2f}")
    print(f"    Spread 1: {strike_1_entry_price:.2f}")
    print(f"    Spread 2: {strike_2_entry_price:.2f}" if enable_spread_2 else "    Spread 2: DISABLED")
    logger.info(f"[{instrument_name}] Entry Prices - ATM: {atm_entry_price:.2f}, S1: {strike_1_entry_price:.2f}, S2: {strike_2_entry_price:.2f}")

    # Place entry orders
    print(f"[*] [{instrument_name}] Placing entry orders...")
    logger.info(f"[{instrument_name}] Placing entry orders")

    # BUY ATM
    atm_order_id = place_order(
        smart_api,
        atm_contract["symbol"],
        atm_contract["token"],
        "BUY",
        total_quantity,
        exchange,
        paper_trade=paper_trade
    )

    # SELL Strike 1
    strike_1_order_id = place_order(
        smart_api,
        strike_1_contract["symbol"],
        strike_1_contract["token"],
        "SELL",
        total_quantity,
        exchange,
        paper_trade=paper_trade
    )

    # SELL Strike 2 (only when the third leg is enabled)
    strike_2_order_id = None
    if enable_spread_2:
        strike_2_order_id = place_order(
            smart_api,
            strike_2_contract["symbol"],
            strike_2_contract["token"],
            "SELL",
            total_quantity,
            exchange,
            paper_trade=paper_trade
        )

    # Create position state
    position_state = PositionState(
        entry_time=datetime.now().strftime("%H:%M:%S"),
        side=chosen_side,
        atm_strike=atm_strike,
        strike_1=strike_1,
        strike_2=strike_2,
        hedge_strike=hedge_strike,
        hedge_type=hedge_type,
        lot_size=actual_lot_size,
        lots=lots,
        total_quantity=total_quantity,
        exchange=exchange,
        atm_token=atm_contract["token"],
        atm_symbol=atm_contract["symbol"],
        strike_1_token=strike_1_contract["token"],
        strike_1_symbol=strike_1_contract["symbol"],
        strike_2_token=strike_2_contract["token"] if strike_2_contract else "",
        strike_2_symbol=strike_2_contract["symbol"] if strike_2_contract else "",
        hedge_token=hedge_contract["token"],
        hedge_symbol=hedge_contract["symbol"],
        atm_entry_price=atm_entry_price,
        strike_1_entry_price=strike_1_entry_price,
        strike_2_entry_price=strike_2_entry_price,
        current_spread_2=strike_2,
        current_strike_2_token=strike_2_contract["token"] if strike_2_contract else "",
        current_strike_2_symbol=strike_2_contract["symbol"] if strike_2_contract else "",
        current_strike_2_entry_price=strike_2_entry_price,
        spread_2_enabled=enable_spread_2,
        spot_entry_price=spot_ltp,
        atm_order_id=atm_order_id,
        strike_1_order_id=strike_1_order_id,
        strike_2_order_id=strike_2_order_id,
    )

    print(f"[+] [{instrument_name}] Entry completed at {position_state.entry_time}")
    logger.info(f"[{instrument_name}] Entry completed at {position_state.entry_time}")

    return _monitor_and_finalize(
        smart_api=smart_api,
        position_state=position_state,
        paper_trade=paper_trade,
        x_factor=x_factor,
        instrument_name=instrument_name,
        lots=lots,
        _reentry_count=_reentry_count,
    )
