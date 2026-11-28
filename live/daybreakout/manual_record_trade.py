"""
Manually record a trade that was interrupted (e.g., by Ctrl+C before natural exit).
Use this to add trades to the completed CSV that were not properly closed.
"""

import sys
from pathlib import Path
from datetime import datetime

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from live.daybreakout.executor import record_trade


def manual_record_trade(
    symbol_base: str,
    entry_time: str,
    exit_time: str,
    entry_price: float,
    exit_price: float,
    quantity: int,
    structure: str = "NAKED",
    mode: str = "NO-REVERSE",
    buy_symbol: str = "",
    sell_symbol: str = "N/A",
    trade_reason: str = "Manually recorded (interrupted trade)",
):
    """
    Manually record a trade to the completed CSV.

    Example:
        python manual_record_trade.py \\
            --symbol NIFTY \\
            --entry "10:45:40" \\
            --exit "10:55:00" \\
            --entry-price 51.70 \\
            --exit-price 52.50 \\
            --quantity 650 \\
            --mode NO-REVERSE \\
            --buy-symbol NIFTY03NOV2623650CE
    """
    # Calculate P&L
    pnl = (exit_price - entry_price) * quantity

    print(f"\nRecording trade:")
    print(f"  Symbol: {symbol_base}")
    print(f"  Mode: {mode}")
    print(f"  Entry: {entry_time} @ Rs.{entry_price}")
    print(f"  Exit: {exit_time} @ Rs.{exit_price}")
    print(f"  Quantity: {quantity}")
    print(f"  P&L: Rs.{pnl:+.2f}")
    print()

    confirm = input("Confirm recording? [Y/n]: ").strip().lower()
    if confirm in ("n", "no"):
        print("Cancelled.")
        return

    try:
        record_trade(
            buy_item={
                "symbol": buy_symbol,
                "entry_price": entry_price,
                "exit_price": exit_price,
                "quantity": quantity,
            },
            sell_item=None,
            total_pnl=pnl,
            max_pnl=0.0,
            status="MANUAL_RECORD",
            symbol_base=symbol_base,
            expiry="",
            start_time=entry_time,
            end_time=exit_time,
            trade_reason=trade_reason,
            structure=structure,
            mode=mode,
        )
        print(f"\n[+] Trade recorded successfully to CSV for {mode} mode.")
    except Exception as e:
        print(f"\n[!] Error recording trade: {e}")
        raise


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Manually record an interrupted trade")
    parser.add_argument("--symbol", required=True, help="Symbol base (NIFTY or SENSEX)")
    parser.add_argument("--entry", required=True, help="Entry time (HH:MM:SS)")
    parser.add_argument("--exit", required=True, help="Exit time (HH:MM:SS)")
    parser.add_argument("--entry-price", type=float, required=True, help="Entry price")
    parser.add_argument("--exit-price", type=float, required=True, help="Exit price")
    parser.add_argument("--quantity", type=int, required=True, help="Quantity")
    parser.add_argument("--mode", default="NO-REVERSE", choices=["REVERSE", "NO-REVERSE"], help="Mode (default: NO-REVERSE)")
    parser.add_argument("--structure", default="NAKED", choices=["SPREAD", "NAKED"], help="Structure (default: NAKED)")
    parser.add_argument("--buy-symbol", default="", help="Buy symbol (e.g., NIFTY03NOV2623650CE)")
    parser.add_argument("--sell-symbol", default="N/A", help="Sell symbol (for spreads)")
    parser.add_argument("--reason", default="Manually recorded (interrupted trade)", help="Trade reason")

    args = parser.parse_args()

    manual_record_trade(
        symbol_base=args.symbol,
        entry_time=args.entry,
        exit_time=args.exit,
        entry_price=args.entry_price,
        exit_price=args.exit_price,
        quantity=args.quantity,
        structure=args.structure,
        mode=args.mode,
        buy_symbol=args.buy_symbol,
        sell_symbol=args.sell_symbol,
        trade_reason=args.reason,
    )
