"""
Main Launcher for SN Combination 3-Leg Options Strategy.
Trades NIFTY or SENSEX weekly options (whichever has the nearest expiry)
on a single side: user-chosen CE/PE, or AUTO (first-5m range breakout).
"""

import sys
import io
from pathlib import Path
import argparse
import time
from datetime import datetime

# Ensure UTF-8 output
if sys.platform == "win32":
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        else:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) in sys.path:
    sys.path.remove(str(SCRIPT_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE_PACKAGES = ROOT / ".venv" / "Lib" / "site-packages"
if VENV_SITE_PACKAGES.exists() and str(VENV_SITE_PACKAGES) not in sys.path:
    sys.path.insert(0, str(VENV_SITE_PACKAGES))

from live.threelegs_sn.config import (
    INSTRUMENT_CONFIG,
    ENTRY_TIME,
    EXIT_TIME,
    MONITORING_TIMES,
    RISK_CONFIG,
)
from live.threelegs_sn.executor import login_smart_api, get_ltp
from live.threelegs_sn.strategy import run_3leg_strategy
from live.threelegs_sn.logger import logger
from live.threelegs_sn.csv_writer import save_trade_to_csv
from live.threelegs_sn.instrument_map import select_nearest_expiry_instrument

SN_CANDIDATES = ("NIFTY", "SENSEX")


def resolve_instrument(choice: str) -> str:
    """
    Resolves the --instrument choice to a concrete instrument.
    'SN' picks whichever of NIFTY/SENSEX has the nearest weekly expiry.
    """
    if choice != "SN":
        return choice

    print("[*] Evaluating nearest weekly expiry for SN combination...")
    logger.info("Evaluating nearest weekly expiry for SN combination")

    chosen, info, chosen_expiry = select_nearest_expiry_instrument(SN_CANDIDATES)

    today = datetime.now().date()
    print("    Instrument   | Nearest Expiry | Days Left")
    print("    " + "-" * 55)
    for name in SN_CANDIDATES:
        if name in info:
            exp_str, exp_date = info[name]
            days_left = (exp_date - today).days if hasattr(exp_date, 'year') else "?"
            marker = "  <-- SELECTED" if name == chosen else ""
            print(f"    {name:<12} | {exp_str:<14} | {days_left}{marker}")

    print(f"[+] SN combination selected: {chosen} (expiry {chosen_expiry})")
    logger.info(f"SN combination selected {chosen} with nearest expiry {chosen_expiry}")
    return chosen


def main():
    parser = argparse.ArgumentParser(
        description="SN Combination 3-Leg Options Strategy (NIFTY/SENSEX nearest expiry, single side)"
    )
    parser.add_argument(
        "--side",
        "-s",
        choices=["CE", "PE", "AUTO"],
        default="AUTO",
        help="Strategy side: CE, PE, or AUTO (default: AUTO = first-5m candle "
             "range breakout - high break -> CE, low break -> PE)"
    )
    parser.add_argument(
        "--instrument",
        "-i",
        choices=["SN", "NIFTY", "SENSEX"],
        default="SN",
        help="Instrument to trade: SN = auto-pick nearest expiry (default), or NIFTY/SENSEX"
    )
    parser.add_argument(
        "--combination",
        nargs="?",
        const=True,
        default=False,
        type=lambda v: str(v).strip().lower() in ("1", "true", "yes", "on"),
        help="Combination mode: auto-pick NIFTY/SENSEX by nearest weekly "
             "expiry (same as --instrument SN). Accepts optional true/false."
    )
    parser.add_argument(
        "--lots",
        "-l",
        type=int,
        default=RISK_CONFIG.get("lots", 20),
        help=f"Base number of lots (default: {RISK_CONFIG.get('lots', 20)})"
    )
    parser.add_argument(
        "--x-factor",
        "-x",
        type=float,
        default=None,
        help=f"Risk/position sizing multiplier (default: {RISK_CONFIG.get('x_factor', 1.0)} from config)"
    )
    parser.add_argument(
        "--paper",
        action="store_true",
        default=False,
        help="Run in paper trading mode"
    )
    parser.add_argument(
        "--enable-spread-2",
        action="store_true",
        default=False,
        help="Enable the third (Spread 2) leg"
    )
    args = parser.parse_args()

    # --combination is a convenience alias for --instrument SN
    if args.combination:
        args.instrument = "SN"

    # Override x-factor if provided
    if args.x_factor is not None:
        RISK_CONFIG["x_factor"] = args.x_factor
        print(f"[*] X-Factor overridden via CLI: {args.x_factor}x")
        logger.info(f"X-Factor overridden via CLI: {args.x_factor}x")

    active_x_factor = RISK_CONFIG.get("x_factor", 1.0)
    effective_lots = max(1, int(args.lots * active_x_factor))

    # Resolve SN -> concrete instrument by nearest weekly expiry
    instrument_name = resolve_instrument(args.instrument)
    inst_config = INSTRUMENT_CONFIG[instrument_name]

    print("\n" + "=" * 70)
    print("       SN COMBINATION 3-LEG OPTIONS STRATEGY")
    print("=" * 70)
    print(f"  Entry Time   : {ENTRY_TIME}")
    print(f"  Exit Time    : {EXIT_TIME}")
    print(f"  Monitoring   : {', '.join(MONITORING_TIMES)}")
    print(f"  Instrument   : {instrument_name} ({inst_config.get('display_name', instrument_name)})"
          f"{' [COMBINATION: nearest expiry]' if args.instrument == 'SN' else ''}")
    print(f"  Side         : {args.side}"
          + (" (first-5m range breakout)" if args.side == "AUTO" else ""))
    print(f"  Base Lots    : {args.lots}")
    print(f"  X-Factor     : {active_x_factor}x")
    print(f"  Effective Lots: {effective_lots}")
    print(f"  Spread 2 Leg : {'ENABLED' if args.enable_spread_2 else 'DISABLED'}")
    print(f"  Paper Trade  : {args.paper}")
    print("=" * 70 + "\n")

    logger.info(
        f"Starting SN Combination 3-Leg Strategy - Instrument: {instrument_name}, "
        f"Side: {args.side}, Base Lots: {args.lots}, X-Factor: {active_x_factor}x, "
        f"Effective Lots: {effective_lots}, Paper: {args.paper}"
    )

    # Login to SmartAPI
    print("[*] Authenticating with Angel One SmartAPI...")
    logger.info("Authenticating with Angel One SmartAPI")
    smart_api = login_smart_api()
    time.sleep(2)

    # Get current spot price
    current_spot = get_ltp(
        smart_api,
        inst_config["spot_token"],
        inst_config["spot_symbol"],
        inst_config["spot_exchange"]
    )
    print(f"[+] Current {inst_config['display_name']} Spot: {current_spot:.2f}")
    logger.info(f"Current {inst_config['display_name']} Spot: {current_spot:.2f}")

    # Run the single-sided strategy
    print(f"\n[*] Starting {instrument_name} {args.side} strategy...")
    logger.info(f"Starting {instrument_name} {args.side} strategy")

    try:
        result = run_3leg_strategy(
            smart_api=smart_api,
            side=args.side,
            lots=effective_lots,
            paper_trade=args.paper,
            instrument_name=instrument_name,
            x_factor=active_x_factor,
            enable_spread_2=args.enable_spread_2,
        )
    except Exception as e:
        logger.error(f"Strategy error: {e}")
        print(f"\n[!] Strategy error: {e}")
        raise

    # Save to CSV
    if "error" not in result:
        save_trade_to_csv(result)
        logger.info(f"Trade saved to CSV (instrument={instrument_name})")

    # Print final result
    print("\n" + "=" * 70)
    print("           SN COMBINATION STRATEGY COMPLETED")
    print("=" * 70)

    if "error" in result:
        print(f"  Status    : ERROR - {result['error']}")
    else:
        print(f"  Instrument: {result.get('instrument', instrument_name)}")
        print(f"  Side      : {result.get('side', args.side)}")
        print(f"  Status    : {result.get('status', 'UNKNOWN')}")
        print(f"  Exit Reason: {result.get('exit_reason', 'N/A')}")
        print(f"  Final P&L : Rs.{result.get('final_pnl', 0):.2f}")
        print(f"  Max P&L   : Rs.{result.get('max_pnl', 0):.2f}")
        print(f"  Min P&L   : Rs.{result.get('min_pnl', 0):.2f}")

    print("=" * 70 + "\n")

    logger.info(
        f"SN Combination Strategy Completed - Instrument: {instrument_name}, "
        f"Side: {args.side}, Final P&L: Rs.{result.get('final_pnl', 0):.2f}"
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[!] Strategy stopped by user.")
        logger.warning("Strategy stopped by user")
    except Exception as e:
        print(f"\n[!] Strategy error: {e}")
        logger.error(f"Strategy error: {e}")
        raise
