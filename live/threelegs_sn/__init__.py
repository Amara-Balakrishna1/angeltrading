"""
SN Combination 3-Leg Options Strategy.
Single-sided runs on NIFTY or SENSEX weekly options - whichever has the
nearest expiry (maximum theta decay).
"""

from live.threelegs_sn.config import (
    INSTRUMENT_CONFIG,
    RISK_CONFIG,
    ENTRY_TIME,
    EXIT_TIME,
    MONITORING_TIMES,
)
