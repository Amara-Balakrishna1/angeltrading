"""
Instrument Map for 3-Leg Options Strategy.
Downloads & caches OpenAPIScripMaster, finds expiry/strikes.
Uses shared contract_finder for lot size fetching (same as daybreakout).
"""

import sys
from pathlib import Path

# Add parent directory to path for imports
ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import json
import requests
from datetime import datetime
from typing import Dict, Any, Optional, Tuple, Union

from live.threelegs_banknifty.config import INSTRUMENT_CONFIG
from live.threelegs_banknifty.expiry_utils import select_monthly_expiry
from live.daybreakout.contract_finder import get_instrument_lot_size, load_scrip_master

# Cache directory
ROOT_DIR = Path(__file__).resolve().parent.parent.parent
CACHE_DIR = ROOT_DIR / "backtest" / "cache_3leg"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

_scrip_master_cache: Optional[list] = None
_instrument_cache_file = CACHE_DIR / "instrument_master.json"


def download_instrument_map(force_reload: bool = True) -> list:
    """
    Downloads and caches the Angel One OpenAPIScripMaster.
    Uses shared load_scrip_master from contract_finder (same as daybreakout).
    """
    global _scrip_master_cache

    if _scrip_master_cache is not None and not force_reload:
        return _scrip_master_cache

    # Use shared contract_finder method (same as daybreakout)
    print("[*] Loading OpenAPIScripMaster using contract_finder (same as daybreakout)...")
    _scrip_master_cache = load_scrip_master(force_reload=force_reload)
    print(f"[+] Loaded {len(_scrip_master_cache)} instruments into cache.")
    
    return _scrip_master_cache


def find_expiry_and_strikes(
    spot: float,
    side: str,
    date: Optional[datetime] = None,
    instrument_name: str = "BANKNIFTY"
) -> Dict[str, Any]:
    """
    Finds the monthly expiry and strikes for the 3-leg strategy.

    The monthly contract is the last listed expiry in its calendar month
    (holiday-adjusted); if it is missing, the last Tuesday of the month is
    calculated.

    Args:
        spot: Current spot price
        side: "CE" or "PE"
        date: Reference date for expiry (default: today)
        instrument_name: Instrument name (default: BANKNIFTY)

    Returns:
        Dict with atm, strike_1, strike_2, hedge_strike, option_map, lot_size
    """
    inst_config = INSTRUMENT_CONFIG[instrument_name]
    scrip_master = download_instrument_map()

    target_date = date.date() if date else datetime.now().date()

    # Pre-filter to relevant instruments
    matching = [
        item for item in scrip_master
        if item.get("name") == instrument_name
        and item.get("exch_seg") == inst_config["option_exchange"]
        and item.get("instrumenttype") == "OPTIDX"
        and item.get("expiry")
    ]

    # Collect all listed and future expiries.
    valid_expiries = []
    all_expiries = []

    for item in matching:
        try:
            expiry_str = item.get("expiry")
            if expiry_str:
                exp_date = datetime.strptime(expiry_str, "%d%b%Y").date()
                all_expiries.append(exp_date)

                # Only consider future expiries (not expired)
                if exp_date >= target_date:
                    valid_expiries.append(exp_date)
        except (ValueError, TypeError):
            pass

    print(f"[*] Found {len(all_expiries)} total expiries, {len(valid_expiries)} future expiries")

    # Monthly expiry: prefer the listed (holiday-adjusted) monthly contract;
    # otherwise calculate the last Tuesday of the reference month.
    selected_expiry_date, expiry_is_listed = select_monthly_expiry(all_expiries, target_date)
    selected_expiry_str = selected_expiry_date.strftime("%d%b%Y").upper()
    source = "listed" if expiry_is_listed else "calculated"
    print(f"[+] Selected monthly expiry ({source}): {selected_expiry_str}")

    # Build option map for selected expiry
    option_map = {}

    for item in matching:
        if item.get("expiry") == selected_expiry_str:
            strike = float(item["strike"]) / 100.0
            opt_type = item["symbol"][-2:]

            option_map[(strike, opt_type)] = {
                "token": str(item["token"]),
                "symbol": item["symbol"],
                "strike": strike,
                "option_type": opt_type,
                "expiry": selected_expiry_str,
                "lot_size": None  # Will be filled below
            }

    # A calculated monthly expiry may not exist in a stale scrip master.
    # Fall back to the nearest listed future expiry so live orders can still
    # be placed, but warn loudly because it is not the monthly contract.
    if not option_map and valid_expiries:
        fallback_expiry = min(valid_expiries)
        selected_expiry_date = fallback_expiry
        selected_expiry_str = fallback_expiry.strftime("%d%b%Y").upper()
        print(
            f"[!] Warning: monthly expiry not listed in scrip master; "
            f"falling back to nearest listed expiry {selected_expiry_str}"
        )
        for item in matching:
            if item.get("expiry") == selected_expiry_str:
                strike = float(item["strike"]) / 100.0
                opt_type = item["symbol"][-2:]
                option_map[(strike, opt_type)] = {
                    "token": str(item["token"]),
                    "symbol": item["symbol"],
                    "strike": strike,
                    "option_type": opt_type,
                    "expiry": selected_expiry_str,
                    "lot_size": None,
                }
    elif not option_map and not valid_expiries:
        print("[!] Warning: No listed expiries found; using calculated monthly expiry")

    # Use shared contract_finder to get lot size (same as daybreakout)
    print(f"[*] Fetching lot size using contract_finder (same as daybreakout)...")
    try:
        lot_size = get_instrument_lot_size(instrument_name, inst_config["option_exchange"])
        print(f"[+] Lot size from contract_finder: {lot_size}")
    except Exception as e:
        print(f"[!] Error fetching lot size from contract_finder: {e}")
        raise RuntimeError(f"Could not fetch lot size for {instrument_name} using contract_finder")

    # Apply the lot size to all contracts
    for key, contract in option_map.items():
        contract["lot_size"] = lot_size

    print(f"[*] Using lot size: {lot_size}")

    # Calculate strikes
    atm_strike = int(round(spot / 500) * 500)

    if side.upper() == "CE":
        strike_1 = atm_strike + inst_config["spread_1"]  # ATM + 1000
        strike_2 = atm_strike + inst_config["spread_2"]  # ATM + 2500
        hedge_strike = int(round((atm_strike - 1000) / 500) * 500)
        hedge_type = "PE"
    else:
        strike_1 = atm_strike - inst_config["spread_1"]  # ATM - 1000
        strike_2 = atm_strike - inst_config["spread_2"]  # ATM - 2500
        hedge_strike = int(round((atm_strike + 1000) / 500) * 500)
        hedge_type = "CE"

    return {
        "atm": atm_strike,
        "strike_1": strike_1,
        "strike_2": strike_2,
        "hedge_strike": hedge_strike,
        "hedge_type": hedge_type,
        "option_map": option_map,
        "lot_size": lot_size,
        "expiry": selected_expiry_str,
        "exchange": inst_config["option_exchange"],
    }
