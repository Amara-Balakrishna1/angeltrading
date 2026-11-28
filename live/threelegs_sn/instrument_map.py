"""
Instrument Map for SN Combination 3-Leg Options Strategy.
Reuses contract_finder from daybreakout for dynamic lot size fetching.
Selects NIFTY or SENSEX by whichever has the nearest weekly expiry.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Reuse contract_finder from daybreakout
from live.daybreakout.contract_finder import (
    get_instrument_lot_size,
    load_scrip_master,
    get_nearest_expiry,
)


def build_option_map(scrip_master, instrument_name, exchange, expiry_str):
    """
    Builds {(strike, opt_type): contract} for a single expiry only,
    so every leg of the combination trades the same expiry's contracts.
    """
    option_map = {}
    for item in scrip_master:
        if (
            item.get("name") == instrument_name
            and item.get("exch_seg") == exchange
            and item.get("instrumenttype") == "OPTIDX"
            and item.get("expiry") == expiry_str
        ):
            strike = float(item["strike"]) / 100.0
            opt_type = item["symbol"][-2:]
            try:
                contract_lot_size = int(float(item["lotsize"])) if item.get("lotsize") else None
            except (TypeError, ValueError):
                contract_lot_size = None
            option_map[(strike, opt_type)] = {
                "token": str(item["token"]),
                "symbol": item["symbol"],
                "strike": strike,
                "option_type": opt_type,
                "expiry": expiry_str,
                "lot_size": contract_lot_size,
            }
    return option_map


def get_nearest_expiry_option_map(instrument_name, date=None, scrip_master=None):
    """
    Returns (option_map, expiry_str) restricted to the nearest expiry.
    Use this wherever a contract is resolved mid-trade (e.g. spread
    adjustment) so the whole combination stays on the nearest expiry.
    """
    from live.threelegs_sn.config import INSTRUMENT_CONFIG

    exchange = INSTRUMENT_CONFIG[instrument_name]["option_exchange"]
    if scrip_master is None:
        scrip_master = load_scrip_master(force_reload=False)
    expiry_str, _ = get_nearest_expiry(
        instrument_name, exchange, for_date=date, scrip_master=scrip_master
    )
    return build_option_map(scrip_master, instrument_name, exchange, expiry_str), expiry_str


def get_expiry_info(instrument_name, date=None, scrip_master=None):
    """
    Returns (expiry_str, expiry_date) for the instrument's nearest
    non-expired weekly expiry.
    """
    from live.threelegs_sn.config import INSTRUMENT_CONFIG

    exchange = INSTRUMENT_CONFIG[instrument_name]["option_exchange"]
    if scrip_master is None:
        scrip_master = load_scrip_master(force_reload=False)
    return get_nearest_expiry(
        instrument_name, exchange, for_date=date, scrip_master=scrip_master
    )


def select_nearest_expiry_instrument(candidates=("NIFTY", "SENSEX"), date=None, scrip_master=None):
    """
    Evaluates each candidate's nearest weekly expiry and picks the
    instrument whose expiry is soonest (maximum theta decay).

    Returns (chosen_name, {name: (expiry_str, expiry_date)}, chosen_expiry_str).
    """
    if scrip_master is None:
        scrip_master = load_scrip_master(force_reload=False)

    info = {}
    for name in candidates:
        try:
            info[name] = get_expiry_info(name, date=date, scrip_master=scrip_master)
        except Exception as e:
            print(f"[!] Could not resolve expiry for {name}: {e}")

    if not info:
        raise RuntimeError("Could not resolve nearest expiry for any candidate instrument")

    chosen_name, (chosen_expiry_str, chosen_expiry_date) = min(
        info.items(), key=lambda kv: kv[1][1]
    )
    return chosen_name, info, chosen_expiry_str


def find_expiry_and_strikes(
    spot: float,
    side: str,
    date=None,
    instrument_name: str = "NIFTY"
):
    """
    Finds the nearest expiry and strikes for the 3-leg strategy.
    Uses contract_finder for lot size (same as daybreakout).
    """
    from live.threelegs_sn.config import INSTRUMENT_CONFIG
    
    inst_config = INSTRUMENT_CONFIG[instrument_name]
    exchange = inst_config["option_exchange"]
    
    # Determine strike step based on instrument
    strike_step = 50 if instrument_name == "NIFTY" else 100  # NIFTY: 50, SENSEX: 100
    
    # Load scrip master
    scrip_master = load_scrip_master(force_reload=False)
    
    # Get nearest expiry
    expiry_str, expiry_date = get_nearest_expiry(instrument_name, exchange, for_date=date, scrip_master=scrip_master)
    
    # Build option map for selected expiry
    option_map = build_option_map(scrip_master, instrument_name, exchange, expiry_str)
    
    # Calculate strikes using instrument-specific strike step
    atm_strike = int(round(spot / strike_step) * strike_step)
    
    if side.upper() == "CE":
        strike_1 = atm_strike + inst_config["spread_1"]
        strike_2 = atm_strike + inst_config["spread_2"]
        hedge_strike = int(round((atm_strike - inst_config["spread_1"]) / strike_step) * strike_step)
        hedge_type = "PE"
    else:
        strike_1 = atm_strike - inst_config["spread_1"]
        strike_2 = atm_strike - inst_config["spread_2"]
        hedge_strike = int(round((atm_strike + inst_config["spread_1"]) / strike_step) * strike_step)
        hedge_type = "CE"
    
    # Get lot size using contract_finder (same as daybreakout)
    try:
        lot_size = get_instrument_lot_size(instrument_name, exchange)
        lot_size = int(float(lot_size))
        print(f"[+] Lot size from contract_finder: {lot_size}")
    except Exception as e:
        print(f"[!] Error fetching lot size: {e}")
        raise RuntimeError(f"Could not fetch lot size for {instrument_name}")
    
    return {
        "atm": atm_strike,
        "strike_1": strike_1,
        "strike_2": strike_2,
        "hedge_strike": hedge_strike,
        "hedge_type": hedge_type,
        "expiry": expiry_str,
        "lot_size": lot_size,
        "option_map": option_map,
        "exchange": exchange,
    }
