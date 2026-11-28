"""Smoke test for _adopt_open_positions with mocked broker data."""
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
VENV = ROOT / ".venv" / "Lib" / "site-packages"
if VENV.exists():
    sys.path.insert(0, str(VENV))

from live.threelegs_sn import strategy as st


def make_option_map():
    m = {}
    for strike, otype in [
        (22400.0, "PE"), (22100.0, "PE"), (21900.0, "PE"),
        (22700.0, "CE"), (22900.0, "CE"),
    ]:
        m[(strike, otype)] = {
            "token": f"TOK{int(strike)}{otype}",
            "symbol": f"NIFTY26O{int(strike)}{otype}",
            "strike": strike,
            "option_type": otype,
            "expiry": "2026-10-27",
            "lot_size": 65,
        }
    return m


def pos(symbol, token, netqty, avg=100.0):
    return {
        "tradingsymbol": symbol,
        "symboltoken": token,
        "netqty": netqty,
        "averageprice": avg,
        "symbolname": "NIFTY",
    }


OM = make_option_map()


def run_case(name, positions, side="PE", lots=5, expect=None, expect_error=None):
    api = MagicMock()
    with patch.object(st, "get_open_positions", return_value=positions), \
         patch.object(st, "get_nearest_expiry_option_map", return_value=(OM, "2026-10-27")), \
         patch.object(st, "get_ltp", return_value=50.0), \
         patch.object(st, "place_stop_loss_order", return_value="SLID"), \
         patch.object(st, "_pending_sl_order_id", return_value=None):
        try:
            state = st._adopt_open_positions(
                api, "NIFTY", side, lots, spot_ltp=22450.0,
                x_factor=0.5, enable_spread_2=False,
            )
        except RuntimeError as e:
            state = None
            err = str(e)
            if expect_error:
                print(f"[{name}] OK abort: {err[:90]}")
                return
            print(f"[{name}] UNEXPECTED abort: {err}")
            return
        if expect_error:
            print(f"[{name}] FAIL: expected abort, got state={state}")
            return
        if state is None:
            print(f"[{name}] FAIL: expected state, got None")
            return
        checks = expect(state)
        print(f"[{name}] {'OK' if checks else 'FAIL'}: side={state.side} "
              f"atm={state.atm_strike} s1={state.strike_1} s2={state.strike_2} "
              f"hedge={state.hedge_strike}{state.hedge_type} qty={state.total_quantity} "
              f"hedge_bought={state.hedge_bought} hedge_only={state.hedge_only_mode} "
              f"s2_enabled={state.spread_2_enabled} adopted={state.adopted}")


# 1. Flat book
run_case("flat", [], expect=lambda s: False)  # expect None -> handled below

# redo flat properly
api = MagicMock()
with patch.object(st, "get_open_positions", return_value=[]):
    r = st._adopt_open_positions(api, "NIFTY", "PE", 5, 22450.0, 0.5, False)
print(f"[flat] {'OK' if r is None else 'FAIL'}: {r}")

# 2. Full PE basket: ATM PE 22400 long 325, S1 PE 22100 short 325, hedge CE 22700 long 650
positions = [
    pos("NIFTY26O22400PE", "TOK22400PE", 325, 150.0),
    pos("NIFTY26O22100PE", "TOK22100PE", -325, 80.0),
    pos("NIFTY26O22700CE", "TOK22700CE", 650, 120.0),
]
run_case("full-basket", positions, expect=lambda s: (
    s.side == "PE" and s.atm_strike == 22400 and s.strike_1 == 22100
    and s.hedge_bought and s.hedge_strike == 22700 and s.hedge_type == "CE"
    and s.total_quantity == 325 and s.hedge_quantity == 650
    and not s.hedge_only_mode and not s.spread_2_enabled
    and not s.atm_exited and not s.strike_1_exited
))

# 3. Hedge-only: single CE long 650 (main legs closed)
positions = [pos("NIFTY26O22700CE", "TOK22700CE", 650, 120.0)]
run_case("hedge-only", positions, expect=lambda s: (
    s.side == "PE" and s.hedge_bought and s.hedge_only_mode
    and s.exit_triggered and s.hedge_quantity == 650
    and s.atm_exited and s.strike_1_exited
))

# 4. ATM-only remnant: PE long 325, no shorts, no hedge
positions = [pos("NIFTY26O22400PE", "TOK22400PE", 325, 150.0)]
run_case("atm-only", positions, expect=lambda s: (
    s.side == "PE" and not s.hedge_bought and not s.hedge_only_mode
    and not s.atm_exited and s.strike_1_exited
))

# 5. Shorts only (ATM+hedge already closed)
positions = [pos("NIFTY26O22100PE", "TOK22100PE", -325, 80.0)]
run_case("short-only", positions, expect=lambda s: (
    s.side == "PE" and s.atm_exited and s.strike_1_exited is False
    and not s.hedge_bought and not s.hedge_only_mode
))

# 6. Unmatched position -> abort
positions = [pos("NIFTY26O22000PE", "TOK_UNKNOWN", -65, 50.0)]
run_case("unmatched", positions, expect_error=True)

# 7. Ambiguous: shorts on both sides
positions = [
    pos("NIFTY26O22100PE", "TOK22100PE", -325, 80.0),
    pos("NIFTY26O22900CE", "TOK22900CE", -325, 80.0),
]
run_case("both-side-shorts", positions, expect_error=True)

# 8. API failure -> abort
api = MagicMock()
with patch.object(st, "get_open_positions", return_value=None):
    try:
        st._adopt_open_positions(api, "NIFTY", "PE", 5, 22450.0, 0.5, False)
        print("[api-fail] FAIL: no error")
    except RuntimeError as e:
        print(f"[api-fail] OK abort: {str(e)[:80]}")
