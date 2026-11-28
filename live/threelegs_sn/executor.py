"""
Trade Executor for SN Combination 3-Leg Options Strategy.
Reuses executor functions from live.threelegs_banknifty.executor.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Reuse all executor functions from existing threelegs module
from live.threelegs_banknifty.executor import (
    login_smart_api,
    get_ltp,
    place_order,
    get_open_positions,
    square_off_all,
    cancel_order,
    is_order_successful,
    place_stop_loss_order,
    get_order_status,
    round_price_up_to_tick,
)
