"""
SN Combination Backtest for 3-Leg Options Strategy.

Single-sided runs on NIFTY or SENSEX weekly options using the real
3-leg engine from backtest_3leg_banknifty.py (Black-Scholes priced
legs, hourly monitoring, hedging, spread adjustment, per-leg stops).

--combination evaluates NIFTY and SENSEX each day and trades whichever
has the nearest weekly expiry (only days common to both exchanges).
"""

import sys
import io
import json
import argparse
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, Any, List, Optional, Tuple

# Ensure UTF-8 output on Windows
if sys.platform == "win32":
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE_PACKAGES = ROOT / ".venv" / "Lib" / "site-packages"
if VENV_SITE_PACKAGES.exists() and str(VENV_SITE_PACKAGES) not in sys.path:
    sys.path.insert(0, str(VENV_SITE_PACKAGES))

import pyotp
from SmartApi.smartConnect import SmartConnect
import config
from backtest.api_helper import RateLimitedSmartApi

# Real 3-leg engine (BANKNIFTY backtest) - generalized for NIFTY/SENSEX
from backtest.backtest_3leg_banknifty import (
    INSTRUMENTS_CONFIG,
    BLACK_SCHOLES_CONFIG,
    nearest_weekly_expiry_date,
    load_instrument_map as bn_load_instrument_map,
    fetch_option_data as bn_fetch_option_data,
    run_daily_strategy as bn_run_daily_strategy,
    save_results_to_csv as bn_save_results_to_csv,
)

SN_CANDIDATES = ["NIFTY", "SENSEX"]

DATA_ROOT = ROOT / "data"
DATA_ROOT.mkdir(parents=True, exist_ok=True)

# ============================================================
# API HELPERS
# ============================================================

def get_smartapi_session():
    """Initializes and authenticates SmartConnect session."""
    api_key = config.api_key.strip()
    smart_api = SmartConnect(api_key, disable_ssl=True)
    smart_api = RateLimitedSmartApi(smart_api_instance=smart_api, max_requests_per_sec=0.5)
    totp = pyotp.TOTP(config.token).now()
    session = smart_api.generateSession(config.username, config.pwd, totp)
    if not session.get("status"):
        raise RuntimeError(f"SmartAPI login failed: {session}")
    return smart_api


def get_trading_days(smart_api, custom_date: Optional[datetime] = None, days_back: int = 30, instrument_name: str = "NIFTY"):
    """Fetches trading days for the specified period."""
    if custom_date:
        end_date = custom_date
    else:
        end_date = datetime.now()

    start_date = end_date - timedelta(days=days_back + 10)

    if instrument_name == "SENSEX":
        exchange = "BSE"
        token = "99919000"
    else:
        exchange = "NSE"
        token = "99926000"

    res = smart_api.getCandleData({
        "exchange": exchange,
        "symboltoken": token,
        "interval": "ONE_DAY",
        "fromdate": start_date.strftime("%Y-%m-%d 09:15"),
        "todate": end_date.strftime("%Y-%m-%d 15:30"),
    })
    if not res.get("status") or not res.get("data"):
        raise RuntimeError(f"Failed to fetch trading days: {res}")

    trading_dates = [c[0][:10] for c in res["data"]]
    return trading_dates[-days_back:]


def load_engine_scrip_master(shared_cache_dir: Path) -> list:
    """Load the instrument master used by the 3-leg engine.

    bn_load_instrument_map caches the full OpenAPIScripMaster download at
    ``backtest/cache_3leg/instrument_master.json``; the expiry picker must
    use the SAME master so the chosen instrument's expiry matches what
    the engine will actually trade.
    """
    cache_file = shared_cache_dir / "instrument_master.json"
    if cache_file.exists():
        with open(cache_file, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def nearest_weekly_expiry(instrument_name: str, master_instruments: list,
                          for_date_str: str) -> Optional[Any]:
    """Nearest weekly expiry (on/after for_date) for the instrument.

    Delegates to the engine's helper so the picker and the engine's
    load_instrument_map(weekly) always resolve the SAME expiry — including
    generated historical expiries for dates no longer in the scrip master.
    """
    return nearest_weekly_expiry_date(instrument_name, master_instruments, for_date_str)


def pick_nearest_expiry_instrument(day_str: str, master_instruments: list,
                                   candidates=None) -> Tuple[str, Dict[str, Tuple[str, Any]]]:
    """
    Evaluates each candidate's nearest weekly expiry ON THE GIVEN DAY and
    returns the instrument whose expiry is soonest.

    Returns (chosen_name, {name: (expiry_str, expiry_date)}).
    """
    candidates = candidates or SN_CANDIDATES

    details = {}
    for name in candidates:
        exp = nearest_weekly_expiry(name, master_instruments, day_str)
        if exp:
            details[name] = (exp.strftime("%d%b%Y").upper(), exp)

    if not details:
        raise RuntimeError(f"Could not resolve expiry for any instrument on {day_str}")

    chosen = min(details.items(), key=lambda kv: kv[1][1])
    return chosen[0], details


# ============================================================
# MAIN BACKTEST FUNCTION
# ============================================================

def run_backtest(
    instrument_name: str = "NIFTY",
    custom_date: Optional[datetime] = None,
    days_back: int = 30,
    lots: int = 10,
    side: str = "AUTO",
    x_factor: float = 0.5,
    combination: bool = False,
    enable_spread_2: bool = False,
):
    """Runs the SN combination backtest (single-sided, weekly expiry).

    combination=True evaluates NIFTY and SENSEX each day and trades
    whichever has the nearest weekly expiry.
    """
    label = "SN_COMBINATION" if combination else instrument_name
    eval_desc = "nearest weekly expiry per day" if combination else f"{instrument_name} weekly expiry"

    print("=" * 70)
    print(f"  SN COMBINATION 3-LEG STRATEGY BACKTEST - {label}")
    print("=" * 70)
    print(f"  Days to backtest: {days_back}")
    print(f"  Base lots: {lots}")
    print(f"  X-Factor: {x_factor}x")
    print(f"  Side: {side}")
    print(f"  Spread 2 leg: {'ENABLED' if enable_spread_2 else 'DISABLED'}")
    print(f"  Instrument selection: {eval_desc}")
    print(f"  Option pricing: Black-Scholes "
          f"(IV={BLACK_SCHOLES_CONFIG['implied_volatility']:.0%}, "
          f"r={BLACK_SCHOLES_CONFIG['risk_free_rate']:.1%})")
    print("=" * 70)

    # Initialize SmartAPI
    print("\n[1/4] Authenticating with Angel One SmartAPI...")
    smart_api = get_smartapi_session()
    print("      ✓ Connected successfully.")

    # Get trading days
    print("\n[2/4] Determining trading dates...")
    if combination:
        # Use days common to BOTH exchanges (BSE/NSE holiday differences)
        per_inst_days = {}
        for name in SN_CANDIDATES:
            per_inst_days[name] = set(
                get_trading_days(smart_api, custom_date, days_back + 5, name)
            )
        trading_days = sorted(
            set.intersection(*per_inst_days.values())
        )[-days_back:]
        if not trading_days:
            raise RuntimeError("No common trading days between NIFTY and SENSEX in the selected range")
    else:
        trading_days = get_trading_days(smart_api, custom_date, days_back, instrument_name)
    print(f"      ✓ Selected {len(trading_days)} trading days:")
    print(f"        {trading_days[0]}  --->  {trading_days[-1]}")

    # Cache dirs (shared instrument master + per-instrument day data)
    shared_cache_dir = ROOT / "backtest" / "cache_3leg"
    shared_cache_dir.mkdir(parents=True, exist_ok=True)

    eval_instruments = SN_CANDIDATES if combination else [instrument_name]
    for name in eval_instruments:
        (shared_cache_dir / name.lower()).mkdir(parents=True, exist_ok=True)
        bn_load_instrument_map(name, None, trading_days[0], shared_cache_dir, verbose=False, expiry_mode="weekly")

    # Same master the engine uses - expiry picking stays consistent with
    # what load_instrument_map(weekly) will actually select per day.
    master_instruments = load_engine_scrip_master(shared_cache_dir)

    # Run daily backtests through the real 3-leg engine
    print("\n[3/4] Executing daily simulations (real 3-leg engine)...")
    print("\n" + "-" * 70)

    daily_results = []

    for idx, day_str in enumerate(trading_days, 1):
        print(f"\n[{idx:02d}/{len(trading_days)}] Processing {day_str}...")
        chosen = instrument_name

        try:
            if combination:
                chosen, details = pick_nearest_expiry_instrument(day_str, master_instruments)
                exp_summary = ", ".join(f"{n}={d[0]}" for n, d in details.items())
                print(f"    Nearest expiry -> {chosen} ({exp_summary})")
            else:
                chosen = instrument_name

            instrument_cache_dir = shared_cache_dir / chosen.lower()

            option_map, expiry, lot_size = bn_load_instrument_map(
                chosen, None, day_str, shared_cache_dir,
                verbose=False, expiry_mode="weekly",
            )

            day_data = bn_fetch_option_data(
                smart_api,
                day_str,
                option_map,
                chosen,
                instrument_cache_dir,
                lot_size,
                side=side,
                expiry_str=expiry,
                bs_config=dict(BLACK_SCHOLES_CONFIG),
            )

            if day_data and day_data.get("_no_trade"):
                reason = day_data.get("reason", "no trade")
                print(f"    ⏭️ {reason}")
                daily_results.append({
                    "status": "no_trade", "date": day_str,
                    "message": reason, "instrument": chosen,
                })
                continue

            if not day_data:
                print("    ❌ No data available")
                daily_results.append({
                    "status": "error", "date": day_str,
                    "message": "No data available", "instrument": chosen,
                })
                continue

            result = bn_run_daily_strategy(
                day_str, day_data, chosen, lots,
                side=side, x_factor=x_factor, enable_spread_2=enable_spread_2,
            )
            if not isinstance(result, dict):
                result = {"status": "error", "date": day_str,
                          "message": "Invalid strategy result", "instrument": chosen}
            daily_results.append(result)

            if result.get("status") == "success" and result.get("final_pnl") is not None:
                pnl = result["final_pnl"]
                pnl_str = f"+Rs.{pnl:,.2f}" if pnl >= 0 else f"-Rs.{abs(pnl):,.2f}"
                status = "🟢" if pnl > 0 else ("🔴" if pnl < 0 else "⚪")
                trade_side = result.get("side", "")
                extra = ""
                if result.get("exit_triggered"):
                    extra = f" | 🚫 Exit at {result.get('exit_time')}: {result.get('exit_reason')}"
                print(f"    {status} [{chosen} {trade_side}] Final P&L: {pnl_str}{extra}")
            elif result.get("status") != "success":
                print(f"    ❌ {result.get('message', 'strategy error')}")

        except Exception as e:
            print(f"    ❌ Error: {e}")
            daily_results.append({
                "status": "error", "date": day_str,
                "message": str(e), "instrument": chosen,
            })

    # Summary
    print("\n[4/4] Generating summary...\n")
    print("=" * 70)
    print("  BACKTEST SUMMARY")
    print("=" * 70)

    successful = [r for r in daily_results if r.get("status") == "success"]
    total_pnl = sum(r["final_pnl"] for r in successful)
    wins = sum(1 for r in successful if r["final_pnl"] > 0)
    losses = sum(1 for r in successful if r["final_pnl"] < 0)

    if combination:
        for name in SN_CANDIDATES:
            inst_results = [r for r in successful if r.get("instrument") == name]
            if inst_results:
                inst_pnl = sum(r["final_pnl"] for r in inst_results)
                print(f"  {name:<8} trades={len(inst_results):<3} P&L: Rs.{inst_pnl:>12,.2f}")
        print("-" * 40)

    print(f"  Successful  : {len(successful)}/{len(daily_results)}")
    print(f"  Wins/Losses : {wins}/{losses}")
    print(f"  TOTAL P&L   : Rs.{total_pnl:,.2f}")
    print("=" * 70)

    # Save results in the same rich schema the viewer parses
    bn_save_results_to_csv(
        daily_results, label, custom_date,
        csv_stem=f"backtest_3leg_sn_{label}",
    )


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SN Combination 3-Leg Strategy Backtest")
    parser.add_argument("--instrument", "-i", choices=["NIFTY", "SENSEX"], default="NIFTY", help="Instrument to backtest (ignored when --combination is set)")
    parser.add_argument("--combination", nargs="?", const=True, default=False,
                        type=lambda v: str(v).strip().lower() not in ("false", "0", "no"),
                        help="Evaluate NIFTY+SENSEX and trade whichever has the nearest weekly expiry each day (accepts optional true/false)")
    parser.add_argument("--days", "-d", type=int, default=50, help="Number of trading days")
    parser.add_argument("--lots", "-l", type=int, default=None,
                        help="Base number of lots (default: live config's lots)")
    parser.add_argument("--side", "-s", choices=["AUTO", "CE", "PE"], default="AUTO",
                        help="Strategy side: AUTO (first-5m range breakout; unbroken after 15m -> PE), CE, or PE")
    parser.add_argument("--x-factor", "-x", type=float, default=None,
                        help="X-factor multiplier (default: live config's x_factor)")
    parser.add_argument("--enable-spread-2", action="store_true", default=False, help="Enable the third (Spread 2) leg")
    parser.add_argument("--custom-date", type=str, help="Custom end date (YYYY-MM-DD)")

    args = parser.parse_args()

    # Mirror the live SN strategy config (risk values, reversal, pause
    # windows) so backtests always reflect live settings.
    from backtest.backtest_3leg_banknifty import apply_live_config
    apply_live_config("live.threelegs_sn.config")

    # Default lots / x-factor come from the live SN config.
    lots = args.lots
    if lots is None:
        try:
            from live.threelegs_sn.config import RISK_CONFIG as _LIVE_RISK
            lots = int(_LIVE_RISK.get("lots", 10))
        except Exception:
            lots = 10

    x_factor = args.x_factor
    if x_factor is None:
        try:
            from live.threelegs_sn.config import RISK_CONFIG as _LIVE_RISK
            x_factor = float(_LIVE_RISK.get("x_factor", 0.5))
        except Exception:
            x_factor = 0.5

    custom_date = None
    if args.custom_date:
        try:
            custom_date = datetime.strptime(args.custom_date, "%Y-%m-%d")
        except ValueError:
            print(f"Invalid date format: {args.custom_date}")
            sys.exit(1)

    run_backtest(
        instrument_name=args.instrument,
        custom_date=custom_date,
        days_back=args.days,
        lots=lots,
        side=args.side,
        x_factor=x_factor,
        combination=args.combination,
        enable_spread_2=args.enable_spread_2,
    )
