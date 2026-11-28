"""
Main Interactive Launcher for 3-Leg Options Strategy.
Run this script to start the 3-Leg Strategy for BANKNIFTY.
"""

import sys
import io
from pathlib import Path

# Ensure UTF-8 output and instant line-buffering on Windows console
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        else:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass


# Ensure ROOT and .venv are on sys.path
ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) in sys.path:
    sys.path.remove(str(SCRIPT_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE_PACKAGES = ROOT / ".venv" / "Lib" / "site-packages"
if VENV_SITE_PACKAGES.exists() and str(VENV_SITE_PACKAGES) not in sys.path:
    sys.path.insert(0, str(VENV_SITE_PACKAGES))


import argparse
from live.threelegs_banknifty.config import (
    INSTRUMENT_CONFIG,
    ENTRY_TIME,
    EXIT_TIME,
    MONITORING_TIMES,
    MONITORING_INTERVAL_MINUTES,
    STOP_CHECK_INTERVAL_MINUTES,
    RISK_CONFIG,
)
from live.threelegs_banknifty.executor import login_smart_api, get_ltp
from live.threelegs_banknifty.strategy import run_3leg_strategy
from live.threelegs_banknifty.logger import logger


def main():
    parser = argparse.ArgumentParser(
        description="3-Leg Options Strategy (Entry: 9:30 AM, Exit: 3:10 PM)"
    )
    parser.add_argument(
        "--side",
        "-s",
        choices=["CE", "PE", "AUTO"],
        default="AUTO",
        help="Strategy side: CE (Bullish), PE (Bearish), or AUTO (default: AUTO)"
    )
    parser.add_argument(
        "--lots",
        "-l",
        type=int,
        default=RISK_CONFIG.get("lots", 5),
        help=f"Base number of lots (default: {RISK_CONFIG.get('lots', 5)} from config)"
    )
    parser.add_argument(
        "--x-factor",
        "-x",
        type=float,
        default=None,
        help=f"Position and risk sizing multiplier (default: {RISK_CONFIG.get('x_factor', 1.0)} from config)"
    )
    parser.add_argument(
        "--paper",
        action="store_true",
        default=False,
        help="Run in paper trading mode (no real orders placed)"
    )
    parser.add_argument(
        "--instrument",
        "-i",
        choices=["BANKNIFTY"],
        default="BANKNIFTY",
        help="Instrument to trade (default: BANKNIFTY)"
    )
    parser.add_argument(
        "--enable-spread-2",
        action="store_true",
        default=None,
        help="Enable the third (Spread 2) leg. Defaults to the instrument config (disabled)."
    )
    args = parser.parse_args()

    instrument_name = args.instrument
    inst_config = INSTRUMENT_CONFIG[instrument_name]
    enable_spread_2 = (
        args.enable_spread_2
        if args.enable_spread_2 is not None
        else inst_config.get("enable_spread_2", False)
    )

    active_x_factor = args.x_factor if args.x_factor is not None else RISK_CONFIG.get("x_factor", 1.0)
    if active_x_factor <= 0:
        active_x_factor = 1.0
    effective_lots = max(1, int(args.lots * active_x_factor))

    print("\n" + "=" * 65)
    print(f"       3-LEG OPTIONS STRATEGY - {instrument_name}")
    print("=" * 65)
    print(f"  Entry Time   : {ENTRY_TIME}")
    print(f"  Exit Time    : {EXIT_TIME}")
    print(f"  Monitoring   : every {MONITORING_INTERVAL_MINUTES} min ({', '.join(MONITORING_TIMES)})")
    print(f"  Risk Stops   : every {STOP_CHECK_INTERVAL_MINUTES} min (incl. 10:00-11:00 pause)")
    print(f"  Side         : {args.side}")
    print(f"  Base Lots    : {args.lots}")
    print(f"  X-Factor     : {active_x_factor}x")
    print(f"  Effective Lots: {effective_lots}")
    print(f"  Spread 2 Leg : {'ENABLED' if enable_spread_2 else 'DISABLED (2-leg mode)'}")
    print(f"  Paper Trade  : {args.paper}")
    print("=" * 65 + "\n")

    logger.info(
        f"Starting 3-Leg Strategy - Instrument: {instrument_name}, Side: {args.side}, "
        f"Base Lots: {args.lots}, X-Factor: {active_x_factor}x, Effective Lots: {effective_lots}, "
        f"Spread 2 Leg: {'enabled' if enable_spread_2 else 'disabled (2-leg mode)'}, "
        f"Paper Trading: {args.paper}"
    )

    # Login to SmartAPI
    print("[*] Authenticating with Angel One SmartAPI...")
    logger.info("Authenticating with Angel One SmartAPI")
    smart_api = login_smart_api()

    # Brief pause to avoid rate limits
    import time as _time
    _time.sleep(2)

    # Get current spot price
    current_spot = get_ltp(
        smart_api,
        inst_config["spot_token"],
        inst_config["spot_symbol"],
        inst_config["spot_exchange"]
    )
    print(f"[+] Current {inst_config['display_name']} Spot: {current_spot:.2f}")
    logger.info(f"Current {inst_config['display_name']} Spot: {current_spot:.2f}")

    # Print risk parameters
    print(f"\n[*] Risk Parameters (x-factor {active_x_factor}x):")
    print(f"    Loss Threshold: {inst_config['loss_threshold'] * active_x_factor:.2f}")
    if enable_spread_2:
        print(f"    Spread Adjustment: {inst_config['spread_adjustment']} points")
    else:
        print(f"    Spread Adjustment: DISABLED (Spread 2 off)")
    print(f"    Stop Loss Threshold: {inst_config['stop_loss_threshold'] * active_x_factor:.2f}")
    print(f"    Leg 1 Stop Loss: {inst_config['leg_1_stop_loss'] * active_x_factor:.2f}")
    if enable_spread_2:
        print(f"    Leg 2 Stop Loss: {inst_config['leg_2_stop_loss'] * active_x_factor:.2f}")
    else:
        print(f"    Leg 2 Stop Loss: DISABLED (Spread 2 off)")
    print(f"    ATM Trailing Profit: {inst_config['atm_profit_threshold'] * active_x_factor:.2f} "
          f"(step {inst_config['atm_profit_step'] * active_x_factor:.2f})")
    print(f"    Hedge Stop Loss: {inst_config['hedge_stop_loss'] * active_x_factor:.2f}")
    print(f"    Hedge Trigger (Spread 1 Profit): "
          f"{RISK_CONFIG.get('hedge_profit_trigger', 5000.0) * active_x_factor:.2f}")
    print(f"    Hedge Multiplier: {inst_config['hedge_multiplier']}")
    spread_adj_log = (
        str(inst_config['spread_adjustment']) if enable_spread_2 else "disabled"
    )
    leg_2_stop_log = (
        f"{inst_config['leg_2_stop_loss'] * active_x_factor:.2f}"
        if enable_spread_2 else "disabled"
    )
    logger.info(
        f"Risk Parameters (x-factor {active_x_factor}x) - "
        f"Loss Threshold: {inst_config['loss_threshold'] * active_x_factor:.2f}, "
        f"Spread Adjustment: {spread_adj_log}, "
        f"Stop Loss: {inst_config['stop_loss_threshold'] * active_x_factor:.2f}, "
        f"Leg 1 Stop Loss: {inst_config['leg_1_stop_loss'] * active_x_factor:.2f}, "
        f"Leg 2 Stop Loss: {leg_2_stop_log}, "
        f"ATM Trailing Profit: {inst_config['atm_profit_threshold'] * active_x_factor:.2f} "
        f"(step {inst_config['atm_profit_step'] * active_x_factor:.2f}), "
        f"Hedge Stop Loss: {inst_config['hedge_stop_loss'] * active_x_factor:.2f}, "
        f"Hedge Trigger (Spread 1 Profit): "
        f"{RISK_CONFIG.get('hedge_profit_trigger', 5000.0) * active_x_factor:.2f}, "
        f"Hedge Multiplier: {inst_config['hedge_multiplier']}"
    )

    print("\n[*] Starting strategy execution...")
    logger.info("Starting strategy execution")

    try:
        result = run_3leg_strategy(
            smart_api=smart_api,
            side=args.side,
            lots=effective_lots,
            paper_trade=args.paper,
            instrument_name=instrument_name,
            x_factor=active_x_factor,
            enable_spread_2=enable_spread_2,
        )

        # Print results
        print("\n" + "=" * 65)
        print("           STRATEGY COMPLETED")
        print("=" * 65)
        print(f"  Status       : {result['status']}")
        print(f"  Side         : {result['side']}")
        print(f"  Entry Time   : {result['entry_time']}")
        print(f"  Exit Time    : {result['exit_time']}")
        print(f"  Exit Reason  : {result['exit_reason']}")
        print(f"  Hedge Bought : {result['hedge_bought']}")
        if result.get('hedge_exited'):
            print(f"  Hedge Exit   : {result['hedge_exit_time']} - P&L Rs.{result['hedge_exit_pnl']:.2f}")
        if result.get('atm_exited'):
            print(f"  ATM Exit     : {result['atm_exit_time']} - P&L Rs.{result['atm_exit_pnl']:.2f}")
        print(f"  Reversed     : {result['reversed']}")
        if result['reversed']:
            print(f"  Reversal     : {result['reversal_time']} - {result['reversal_reason']}")
        if result.get('leg_1_exited'):
            print(f"  Leg 1 Exit   : {result['leg_1_exit_time']} - P&L Rs.{result['leg_1_exit_pnl']:.2f}")
        if result.get('leg_2_exited'):
            print(f"  Leg 2 Exit   : {result['leg_2_exit_time']} - P&L Rs.{result['leg_2_exit_pnl']:.2f}")
        print(f"  Final P&L    : Rs.{result['final_pnl']:.2f}")
        print(f"  Max P&L      : Rs.{result['max_pnl']:.2f}")
        print(f"  Min P&L      : Rs.{result['min_pnl']:.2f}")
        print("=" * 65 + "\n")

        logger.info(
            f"Strategy Completed - Status: {result['status']}, Side: {result['side']}, "
            f"Entry: {result['entry_time']}, Exit: {result['exit_time']}, "
            f"Reason: {result['exit_reason']}, Hedge: {result['hedge_bought']}, "
            f"Final P&L: Rs.{result['final_pnl']:.2f}"
        )

    except KeyboardInterrupt:
        print("\n[!] Strategy stopped by user.")
        logger.warning("Strategy stopped by user")
    except Exception as e:
        print(f"\n[!] Strategy error: {e}")
        logger.error(f"Strategy error: {e}")
        raise


if __name__ == "__main__":
    main()
