# SN Combination 3-Leg Options Strategy

Single-sided 3-leg options strategy that trades **NIFTY or SENSEX weekly
options** — whichever has the **nearest expiry** (maximum theta decay).

## Overview

- **Instrument selection**: `--instrument SN` (default) evaluates the
  nearest weekly expiry of NIFTY (NFO) and SENSEX (BFO) and picks the
  sooner-expiring one. You can also force `--instrument NIFTY` or
  `--instrument SENSEX`.
- **Side**: you choose `--side CE` or `--side PE` (required).
- **Single mode**: one position per day — no REVERSE/NO-REVERSE split.
- All legs of the combination (ATM buy, Spread 1 sell, Spread 2 sell,
  hedge) always use contracts from the **same nearest expiry**.

## Structure

```
live/threelegs_sn/
├── __init__.py          # Package initialization
├── config.py            # Configuration (x-factor, risk parameters, timing)
├── executor.py          # Trade executor (reuses from live/threelegs_banknifty)
├── instrument_map.py    # Contract lookup + nearest-expiry instrument selection
├── logger.py            # Logging setup
├── main.py              # Main entry point
├── monitor.py           # 15-min P&L monitor / risk management
├── strategy.py          # Strategy implementation (single-sided)
└── csv_writer.py        # Daily CSV persistence

backtest/
└── backtest_3leg_sn.py  # Backtest with --combination mode
```

## Usage

### Live Trading

Auto-pick nearest-expiry instrument (NIFTY vs SENSEX):

```bash
py live/threelegs_sn/main.py --side CE --paper
```

Force a specific instrument:

```bash
py live/threelegs_sn/main.py --side PE --instrument NIFTY --lots 20 --x-factor 0.5 --paper
```

Arguments:
- `--side`: Strategy side - REQUIRED, `CE` or `PE`
- `--instrument`: `SN` (auto nearest expiry, default), `NIFTY`, or `SENSEX`
- `--lots`: Base lots
- `--x-factor`: Position sizing multiplier
- `--paper`: Paper trading mode
- `--enable-spread-2`: Enable third leg (Spread 2)

### Backtesting

Single instrument:

```bash
py backtest/backtest_3leg_sn.py --instrument NIFTY --days 30 --side AUTO
```

SN combination — each day trades whichever of NIFTY/SENSEX has the
nearest weekly expiry (uses only days common to both exchanges):

```bash
py backtest/backtest_3leg_sn.py --combination true --days 30 --side AUTO
```

`--combination` also works as a bare flag (`--combination`) or with
`--combination false` to disable.

The backtest drives the **real 3-leg engine** from
`backtest/backtest_3leg_banknifty.py` (generalized for NIFTY/SENSEX):
real spot candles, Black-Scholes priced legs, weekly nearest expiry,
hourly monitoring, hedging and spread adjustment — and writes the same
rich per-leg CSV schema shown in the viewer's 3-Leg → Combination tab.

## Strategy Behavior

Same 3-leg structure as `live/threelegs_banknifty`:

1. **Entry**: 9:30 AM, **Exit**: 3:10 PM
2. **Legs**: Long ATM + Short Spread 1 + optional Short Spread 2 +
   opposite-side hedge (after 11:00 if in loss)
3. **Risk**: loss-threshold spread adjustment, per-leg stop-losses,
   hard stop-loss, hedge stop-loss, ATM trailing profit, day-low-break
   reversal (internal risk logic, unchanged)

## Nearest-Expiry Guarantee

Every contract resolution path — entry, mid-trade reversal, and spread
adjustment — builds its option map filtered to the **nearest expiry
only**, so the whole combination always trades one expiry.
