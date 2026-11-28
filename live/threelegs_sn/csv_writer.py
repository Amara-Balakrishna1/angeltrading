"""
CSV Writer for SN Combination 3-Leg Options Strategy.
Saves completed trades to a daily CSV file.
"""

import csv
from pathlib import Path
from datetime import datetime
from typing import Dict, Any

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)


def save_trade_to_csv(trade_result: Dict[str, Any]):
    """
    Saves a completed trade to the daily CSV file.

    Args:
        trade_result: Trade result dictionary from strategy
    """
    today = datetime.now().strftime("%Y-%m-%d")
    trades_dir = DATA_DIR / "trades" / today
    trades_dir.mkdir(parents=True, exist_ok=True)

    csv_file = trades_dir / "trades.csv"
    file_exists = csv_file.exists()

    with open(csv_file, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)

        if not file_exists:
            writer.writerow([
                "date", "entry_time", "exit_time", "exit_reason",
                "instrument", "side",
                "atm_strike", "strike_1", "strike_2", "hedge_strike",
                "lots", "lot_size", "total_quantity", "x_factor",
                "final_pnl", "max_pnl", "min_pnl",
                "hedge_bought", "hedge_exited", "hedge_exit_pnl",
                "leg_1_exited", "leg_1_exit_pnl",
                "leg_2_exited", "leg_2_exit_pnl",
                "atm_exited", "atm_exit_pnl",
                "reversed", "reversal_reason", "adopted",
            ])

        writer.writerow([
            today,
            trade_result.get("entry_time", ""),
            trade_result.get("exit_time", ""),
            trade_result.get("exit_reason", ""),
            trade_result.get("instrument", ""),
            trade_result.get("side", ""),
            trade_result.get("atm_strike", ""),
            trade_result.get("strike_1", ""),
            trade_result.get("strike_2", ""),
            trade_result.get("hedge_strike", ""),
            trade_result.get("lots", ""),
            trade_result.get("lot_size", ""),
            trade_result.get("total_quantity", ""),
            trade_result.get("x_factor", ""),
            trade_result.get("final_pnl", 0.0),
            trade_result.get("max_pnl", 0.0),
            trade_result.get("min_pnl", 0.0),
            trade_result.get("hedge_bought", False),
            trade_result.get("hedge_exited", False),
            trade_result.get("hedge_exit_pnl", 0.0),
            trade_result.get("leg_1_exited", False),
            trade_result.get("leg_1_exit_pnl", 0.0),
            trade_result.get("leg_2_exited", False),
            trade_result.get("leg_2_exit_pnl", 0.0),
            trade_result.get("atm_exited", False),
            trade_result.get("atm_exit_pnl", 0.0),
            trade_result.get("reversed", False),
            trade_result.get("reversal_reason", ""),
            trade_result.get("adopted", False),
        ])

    # Persist the 15-minute underlying-index samples alongside the trade so
    # the day's instrument movement can be reviewed/charted later.
    spot_history = trade_result.get("spot_history") or []
    if spot_history:
        spot_file = trades_dir / "spot_track.csv"
        spot_exists = spot_file.exists()
        with open(spot_file, "a", newline="", encoding="utf-8") as sf:
            writer = csv.writer(sf)
            if not spot_exists:
                writer.writerow(["date", "instrument", "time", "spot_ltp"])
            instrument = trade_result.get("instrument", "")
            for sample in spot_history:
                writer.writerow([
                    today,
                    instrument,
                    sample.get("time", ""),
                    sample.get("ltp", ""),
                ])
