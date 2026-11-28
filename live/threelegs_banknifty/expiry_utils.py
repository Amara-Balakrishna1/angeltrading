"""Monthly expiry calculation helpers for the 3-leg strategy.

NSE index options use a monthly expiry (BANKNIFTY stopped having weekly
contracts). Since the September 2025 expiry-day change, NSE index monthly
contracts expire on the last Tuesday of the month. When that Tuesday is an
exchange holiday, the contract expires on the previous trading day.

The scrip master is the source of truth for the actual (holiday-adjusted)
expiry, so :func:`select_monthly_expiry` prefers a listed expiry for the
month. For dates that are not present in the master (historical backtests),
it falls back to the calculated last Tuesday of the month.
"""

import calendar
from datetime import date, datetime, timedelta
from typing import Iterable, Tuple, Union

# NSE index monthly expiry day: Tuesday (Mon=0 ... Sun=6).
NSE_MONTHLY_EXPIRY_WEEKDAY = 1


def last_weekday_of_month(year: int, month: int, weekday: int = NSE_MONTHLY_EXPIRY_WEEKDAY) -> date:
    """Return the last occurrence of ``weekday`` in the given month."""
    last_day = calendar.monthrange(year, month)[1]
    result = date(year, month, last_day)
    return result - timedelta(days=(result.weekday() - weekday) % 7)


def calculate_monthly_expiry(reference: Union[date, datetime]) -> date:
    """Return the calculated monthly expiry on/after ``reference``.

    The expiry is the last Tuesday of the reference month. If that date has
    already passed, the next month's last Tuesday is returned.
    """
    ref = reference.date() if isinstance(reference, datetime) else reference
    year, month = ref.year, ref.month
    while True:
        expiry = last_weekday_of_month(year, month)
        if expiry >= ref:
            return expiry
        month += 1
        if month > 12:
            month = 1
            year += 1


def select_monthly_expiry(
    available_expiries: Iterable[Union[date, datetime]],
    reference: Union[date, datetime],
) -> Tuple[date, bool]:
    """Select the monthly expiry on/after ``reference``.

    Args:
        available_expiries: Expiry dates listed in the scrip master.
        reference: Trading date for which the expiry is needed.

    Returns:
        ``(expiry_date, is_listed)`` where ``is_listed`` is True when the
        returned date came from ``available_expiries`` (so it already reflects
        exchange holidays) and False when it was calculated.

    The monthly contract is the last expiry listed within a calendar month,
    which makes the selection independent of the exact expiry weekday and of
    holiday shifts. Calculated expiries are used only when the month has no
    listed contract (e.g. historical backtest dates).
    """
    ref = reference.date() if isinstance(reference, datetime) else reference

    month_last = {}
    for raw_expiry in available_expiries:
        expiry = raw_expiry.date() if isinstance(raw_expiry, datetime) else raw_expiry
        key = (expiry.year, expiry.month)
        if key not in month_last or expiry > month_last[key]:
            month_last[key] = expiry

    year, month = ref.year, ref.month
    # Scan forward at most two years; that is far enough for any realistic
    # backtest or live lookup.
    for _ in range(24):
        key = (year, month)
        listed = month_last.get(key)
        if listed is not None:
            if listed >= ref:
                return listed, True
            # The listed monthly contract has expired; move to next month.
        else:
            calculated = last_weekday_of_month(year, month)
            if calculated >= ref:
                return calculated, False

        month += 1
        if month > 12:
            month = 1
            year += 1

    # Fallback: calculated expiry for the reference month.
    return calculate_monthly_expiry(ref), False
