#!/usr/bin/env python3
"""
EMA9 Simple — Configuration.
Plain class-of-constants, no dataclasses, no nested settings.

Note: named `settings.py` (not `config.py`) because breeze_connect does a
bare `import config` internally, and a local `config.py` on sys.path[0]
gets picked up first, crashing breeze at load time.
"""
from datetime import time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

class Config:
    # Market hours
    MARKET_OPEN     = time(9, 15)
    MARKET_CLOSE    = time(15, 15)
    NO_ENTRY_AFTER  = time(15, 0)   # No new trades after 3:00 PM
    ORIENTATION_END = time(9, 45)   # First 30 min: observe only

    # Instrument
    STOCK_CODE         = "NIFTY"
    SPOT_NAME_FRAGMENT = "NIFTY 50"
    STRIKE_STEP        = 50
    LOT_SIZE           = 25
    OPTIONS_EXPIRY     = "2026-05-12"   # Adjust every week
    FUTURES_EXPIRY     = "2026-05-26"   # Adjust every month

    # Strategy parameters — ENTRY SIGNAL (lives on the index, because that's
    # where the EMA and the retest pattern live). The index is used ONLY to
    # detect the setup and the trigger price; it is NEVER used for SL/target.
    EMA_PERIOD        = 9

    # Strategy parameters — EXIT / RISK (lives on the OPTION, because that's
    # what we own and what our capital is in). Fixed absolute offsets in
    # OPTION-PREMIUM RUPEES (not index points, not percent of entry_opt).
    #
    #   opt_stop   = entry_opt − OPTION_SL_POINTS
    #   opt_target = entry_opt + OPTION_TGT_POINTS
    #
    # User spec: max loss 7–8 pts, min profit 10–12 pts on the option premium.
    OPTION_SL_POINTS  = 6    # Rs on option premium  (max loss per option)
    OPTION_TGT_POINTS = 9   # Rs on option premium  (min profit per option)

    # Secondary exit: if a fully-closed 3-min candle closes through the EMA
    # against the position, the strategy's thesis is invalidated. Exit at
    # market on that candle. Set False to rely only on option-premium SL.
    EXIT_ON_EMA_INVALIDATION = True

    # How close a wick/body must get to the EMA to count as a "kiss" (in points).
    KISS_TOLERANCE    = 1.0

    # Maximum candles to wait after P0 for a kiss before giving up.
    KISS_TIMEOUT      = 6
    # Maximum candles to wait after ARMED for live price to trigger P3.
    P3_TIMEOUT        = 15

    # Capital — always goes all-in each trade
    STARTING_CAPITAL  = 100000.0

    # Paths
    LOG_DIR   = "logs"
    TRADE_LOG = "ema9_trades.json"

    @classmethod
    def ws_expiry(cls):
        from datetime import datetime
        return datetime.strptime(cls.OPTIONS_EXPIRY, "%Y-%m-%d").strftime("%d-%b-%Y")

    @classmethod
    def futures_ws_expiry(cls):
        from datetime import datetime
        return datetime.strptime(cls.FUTURES_EXPIRY, "%Y-%m-%d").strftime("%d-%b-%Y")

    @classmethod
    def futures_rest_expiry(cls):
        """ISO-8601 UTC form expected by breeze's historical v2 REST API."""
        return f"{cls.FUTURES_EXPIRY}T06:00:00.000Z"
