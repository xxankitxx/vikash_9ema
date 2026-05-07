#!/usr/bin/env python3
"""
EMA9 Simple -- Validation harness.

Self-contained, deterministic proof that engine.py implements the
TICK-LEVEL kiss + entry state machine:

  IDLE   --(candle close: body crosses EMA)-->  P0_DONE
  P0_DONE --(tick: price within KISS_TOL of EMA)--> ARMED
  ARMED  --(tick: price >= EMA+1 or <= EMA-1)--> ENTRY  (returns trade)

Cancels (candle-close): body pierce, close flip vs trend, kiss timeout,
P3 timeout.  No live feed, no historical data, no network.

Run:  python validate.py
"""
from __future__ import annotations
import sys
import time

from settings import Config
from engine import Candle, EMA9Calculator, StrategyStateMachine

# ---------------------------------------------------------------------------
# Tiny test framework (no pytest / no imports).
# ---------------------------------------------------------------------------
_FAILED = []

def _mark(ok: bool, label: str):
    tag = "PASS" if ok else "FAIL"
    print(f"    [{tag}] {label}")
    if not ok:
        _FAILED.append(label)

def _c(o: float, h: float, l: float, c: float) -> Candle:
    return Candle(timestamp=time.monotonic(), open=o, high=h, low=l, close=c)

def _feed(sm: StrategyStateMachine, ema_calc: EMA9Calculator, candle: Candle):
    """Update EMA then state machine with one closed candle. Return (ema, action)."""
    ema = ema_calc.update(candle)
    action, _ = sm.update(candle, ema) if ema is not None else ("WAIT", None)
    return ema, action

def _tick(sm: StrategyStateMachine, price: float, ema: float):
    """Simulate a single tick. Returns (armed_now, trade_or_None)."""
    return sm.update_tick(price, ema)

def _seed(sm: StrategyStateMachine, ema_calc: EMA9Calculator, close=25000.0, n=9):
    """Feed n flat candles so the SMA seed = `close` and state stays IDLE."""
    for _ in range(n):
        _feed(sm, ema_calc, _c(close, close + 1, close - 1, close))


# ===========================================================================
# SCENARIO 1 -- Bullish: candle-close P0, then TICK-level kiss + entry
# ===========================================================================
def scenario_1_bullish_entry() -> bool:
    print("\n[1] BULLISH: seed -> P0 (candle) -> drift -> KISS TICK -> TRIGGER TICK")
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)
    _mark(sm.state == "IDLE",                                      "post-seed: state is IDLE")
    _mark(abs(ema_calc.ema - 25000.0) < 1e-6,                      "post-seed: EMA seeded at 25000")

    # P0 -- body straddles EMA, close above => CE.  Candle-close event.
    ema, _ = _feed(sm, ema_calc, _c(o=24995, h=25006, l=24994, c=25005))
    _mark(sm.state == "P0_DONE" and sm.direction == "CE",          "P0: state=P0_DONE, direction=CE")
    _mark(abs(ema - 25001.0) < 1e-6,                               "P0: EMA updated to 25001.0")

    # Drift candle -- price stays above EMA, no kiss tick fired.
    _feed(sm, ema_calc, _c(o=25005, h=25010, l=25004, c=25008))
    _mark(sm.state == "P0_DONE",                                   "drift candle (no tick simulation): still P0_DONE")
    cur_ema = ema_calc.ema

    # ---- TICK 1: price well above EMA, no kiss yet ---------------
    armed, trade = _tick(sm, cur_ema + 5.0, cur_ema)
    _mark(not armed and trade is None,                             "tick above EMA+tol: no kiss, no trade")
    _mark(sm.state == "P0_DONE",                                   "still P0_DONE after non-kiss tick")

    # ---- TICK 2: price reaches EMA exactly => KISS, ARMED --------
    armed, trade = _tick(sm, cur_ema, cur_ema)
    _mark(armed,                                                   "tick at EMA: armed_now=True")
    _mark(sm.state == "ARMED",                                     "kiss tick: state=ARMED")
    _mark(abs(sm.kiss_price - cur_ema) < 1e-6,                     "kiss_price recorded as tick price")
    _mark(abs(sm.ema_at_kiss - cur_ema) < 1e-6,                    "ema_at_kiss recorded")

    # NEW spec: trigger = EMA + 1 (CE), not kiss.high + 1
    _mark(abs(sm.entry_price - (cur_ema + 1.0)) < 1e-6,            f"trigger = EMA+1 = {cur_ema + 1.0:.2f}")

    # Same-tick: kiss happened at EMA; price < EMA+1 so no entry yet
    _mark(trade is None,                                           "kiss tick at EMA: no entry trigger same tick")

    # ATM locked direction-aware on kiss tick spot
    expected_atm = round(cur_ema / Config.STRIKE_STEP) * Config.STRIKE_STEP
    _mark(abs(sm.atm_locked - expected_atm) < 1e-6,                f"atm_locked = {expected_atm:.0f} (spot at kiss)")

    # ---- TICK 3: price still below trigger ----------------------
    armed, trade = _tick(sm, cur_ema + 0.5, cur_ema)
    _mark(not armed and trade is None,                             "tick below trigger: no entry")
    _mark(sm.state == "ARMED",                                     "still ARMED after near-miss tick")

    # ---- TICK 4: price reaches EMA+1 => ENTRY -------------------
    armed, trade = _tick(sm, cur_ema + 1.0, cur_ema)
    _mark(trade is not None and trade["direction"] == "CE",        "tick at EMA+1: trade fires, CE")
    _mark(sm.state == "IDLE",                                      "post-trigger: state reset to IDLE")
    _mark(abs(trade["entry_price"] - (cur_ema + 1.0)) < 1e-6,      "trade entry_price = EMA+1")
    _mark(trade.get("kiss_price") is not None,                     "trade dict includes kiss_price")
    return not _FAILED


# ===========================================================================
# SCENARIO 2 -- Bearish: mirror of scenario 1
# ===========================================================================
def scenario_2_bearish_entry() -> bool:
    print("\n[2] BEARISH: seed -> P0 (candle) -> drift -> KISS TICK -> TRIGGER TICK")
    _FAILED.clear()
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)

    _feed(sm, ema_calc, _c(o=25005, h=25006, l=24994, c=24995))
    _mark(sm.state == "P0_DONE" and sm.direction == "PE",          "P0: state=P0_DONE, direction=PE")

    _feed(sm, ema_calc, _c(o=24995, h=24996, l=24990, c=24992))
    cur_ema = ema_calc.ema

    # Tick well below EMA - tol: no kiss
    armed, trade = _tick(sm, cur_ema - 5.0, cur_ema)
    _mark(not armed and trade is None,                             "tick below EMA-tol: no kiss")

    # Tick AT EMA => KISS
    armed, trade = _tick(sm, cur_ema, cur_ema)
    _mark(armed and sm.state == "ARMED",                           "tick at EMA: state=ARMED")
    _mark(abs(sm.entry_price - (cur_ema - 1.0)) < 1e-6,            f"trigger = EMA-1 = {cur_ema - 1.0:.2f}")

    # Tick at EMA-0.5: not yet
    armed, trade = _tick(sm, cur_ema - 0.5, cur_ema)
    _mark(trade is None,                                           "tick above trigger: no entry")

    # Tick at EMA-1: ENTRY
    armed, trade = _tick(sm, cur_ema - 1.0, cur_ema)
    _mark(trade is not None and trade["direction"] == "PE",        "tick at EMA-1: trade fires, PE")
    _mark(sm.state == "IDLE",                                      "post-trigger: reset to IDLE")
    return not _FAILED


# ===========================================================================
# SCENARIO 3 -- Cancel on post-P0 close flipping to wrong side
# ===========================================================================
def scenario_3_cancel_close_flip() -> bool:
    print("\n[3] CANCEL: after P0 (CE), next candle closes below EMA")
    _FAILED.clear()
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)

    _feed(sm, ema_calc, _c(o=24995, h=25006, l=24994, c=25005))
    _mark(sm.state == "P0_DONE" and sm.direction == "CE",          "P0 armed: CE")

    _feed(sm, ema_calc, _c(o=25005, h=25006, l=24997, c=24998))
    _mark(sm.state == "IDLE",                                      "close below EMA after P0 (CE): reset to IDLE")
    return not _FAILED


# ===========================================================================
# SCENARIO 4 -- Cancel on body pierce while ARMED (ARMED reached via tick)
# ===========================================================================
def scenario_4_cancel_pierce_while_armed() -> bool:
    print("\n[4] CANCEL: body pierces EMA while ARMED (kiss via tick)")
    _FAILED.clear()
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)
    _feed(sm, ema_calc, _c(o=24995, h=25006, l=24994, c=25005))   # P0
    _feed(sm, ema_calc, _c(o=25005, h=25010, l=25004, c=25008))   # drift
    cur_ema = ema_calc.ema

    # Tick the kiss
    armed, _ = _tick(sm, cur_ema, cur_ema)
    _mark(sm.state == "ARMED",                                     "tick at EMA: state=ARMED")

    # Now a candle whose body straddles EMA closes -> cancel
    _feed(sm, ema_calc, _c(o=25006, h=25010, l=24995, c=24998))
    _mark(sm.state == "IDLE",                                      "body pierce while ARMED: reset to IDLE")
    return not _FAILED


# ===========================================================================
# SCENARIO 5 -- Kiss timeout: KISS_TIMEOUT candles after P0 with no kiss tick
# ===========================================================================
def scenario_5_kiss_timeout() -> bool:
    print(f"\n[5] TIMEOUT: P0 then {Config.KISS_TIMEOUT} drifts with no kiss tick")
    _FAILED.clear()
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)
    _feed(sm, ema_calc, _c(o=24995, h=25006, l=24994, c=25005))
    _mark(sm.state == "P0_DONE",                                   "post-P0: P0_DONE")

    for i in range(Config.KISS_TIMEOUT):
        _feed(sm, ema_calc, _c(o=25020, h=25021, l=25019, c=25020))
        # We deliberately DON'T call update_tick — simulating zero in-tolerance
        # ticks for this candle (sparse / above-tolerance feed).
        expected = "IDLE" if (i + 1) == Config.KISS_TIMEOUT else "P0_DONE"
        _mark(sm.state == expected, f"drift #{i+1}: state={sm.state} (expected {expected})")
    return not _FAILED


# ===========================================================================
# SCENARIO 6 -- Sideways chop: many P0s, zero entries (no tick simulation)
# ===========================================================================
def scenario_6_sideways_chop() -> bool:
    print("\n[6] CHOP: alternating body-pierces with no kiss ticks => no ARMED")
    _FAILED.clear()
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)

    armed_seen = False
    for i in range(10):
        if i % 2 == 0:
            _feed(sm, ema_calc, _c(o=24995, h=25006, l=24994, c=25005))
        else:
            _feed(sm, ema_calc, _c(o=25005, h=25006, l=24994, c=24995))
        if sm.state == "ARMED":
            armed_seen = True
    _mark(not armed_seen,                                          "no ARMED reached without kiss ticks")
    _mark(sm.state in ("IDLE", "P0_DONE"),                         f"final state in (IDLE, P0_DONE); got {sm.state}")
    return not _FAILED


# ===========================================================================
# SCENARIO 7 -- Same-tick kiss + entry (immediate fire)
# ===========================================================================
def scenario_7_same_tick_kiss_and_entry() -> bool:
    print("\n[7] IMMEDIATE: kiss + entry on the SAME tick")
    _FAILED.clear()
    sm, ema_calc = StrategyStateMachine(), EMA9Calculator(period=9)
    _seed(sm, ema_calc)
    _feed(sm, ema_calc, _c(o=24995, h=25006, l=24994, c=25005))   # P0 CE
    _feed(sm, ema_calc, _c(o=25005, h=25010, l=25004, c=25008))   # drift
    cur_ema = ema_calc.ema
    _mark(sm.state == "P0_DONE",                                   "pre-tick: P0_DONE")

    # A single tick that BOTH kisses (within tol of EMA) AND breaches EMA+1.
    # Our impl checks kiss first (sets state=ARMED), then falls through
    # to the breach check on the SAME tick.
    # If KISS_TOLERANCE is 1.0 and we tick at EMA+1.0:
    #   - kiss check (CE): price <= EMA + 1.0  -> True  (kissed)
    #   - breach check  : price >= EMA + 1.0  -> True  (entry!)
    armed, trade = _tick(sm, cur_ema + 1.0, cur_ema)
    _mark(armed,                                                   "armed_now=True (kiss happened this tick)")
    _mark(trade is not None,                                       "trade returned same tick (breach happened too)")
    _mark(sm.state == "IDLE",                                      "post-tick: reset to IDLE (entered)")
    if trade:
        _mark(abs(trade["entry_price"] - (cur_ema + 1.0)) < 1e-6,  "entry_price = EMA+1")
    return not _FAILED


# ===========================================================================
# SPEC ALIGNMENT
# ===========================================================================
def spec_alignment():
    print("\n" + "=" * 72)
    print("SPEC ALIGNMENT")
    print("=" * 72)
    rows = [
        # (spec-ref, rule, implemented?, where)
        ("Spec Sec 2.1",   "EMA formula: 2/(n+1) weighting on closes",          True,  "engine.EMA9Calculator.update"),
        ("Spec Sec 18.3",  "EMA seeded with SMA of first 9 closes, not cold",   True,  "engine.EMA9Calculator update (seed branch)"),
        ("Spec Sec 3.2",   "3-min candles aligned to IST 9:15/9:18/...",        True,  "engine.CandleAggregator3Min._boundary"),
        ("Spec Sec 3.2",   "Closed candles drive P0 detection + cancels",       True,  "engine.update"),
        ("User brief",     "TICK-level kiss: as soon as price reaches EMA",     True,  "engine.update_tick (P0_DONE branch)"),
        ("User brief",     "TICK-level entry: 1 pt past EMA in trend dir",      True,  "engine.update_tick (ARMED branch, trigger=EMA+/-1)"),
        ("User brief",     "Same-tick kiss + entry fires immediately",          True,  "engine.update_tick (fall-through)"),
        ("User brief",     "SL/Target on OPTION premium (Rs7.5 / Rs11)",        True,  "trader.enter (OPTION_SL/TGT_POINTS)"),
        ("Spec Sec 16.3",  "No entries after 15:00 IST",                        True,  "trader.safe_to_trade"),
        ("Spec Sec 7",     "No trades before 9:45 IST (orientation)",           True,  "trader.safe_to_trade"),
        ("Retest Sec 5",   "ATM locked at KISS TICK (not entry tick)",          True,  "engine.update_tick (atm_locked at kiss)"),
        ("Retest Sec 5",   "Direction-aware mid-point rounding (CE down/PE up)",True,  "engine._compute_atm"),
        ("Retest Sec 5",   "Entry uses locked ATM, not live ATM",                True,  "trader.enter (trade_info['atm_locked'])"),
    ]
    for ref, rule, ok, where in rows:
        tag = "YES" if ok else "NO "
        print(f"  [{tag}] {ref:<14}  {rule:<54}  ->  {where}")


# ===========================================================================
# GAPS -- spec rules NOT implemented (by design, or unimplemented)
# ===========================================================================
def gaps():
    print("\n" + "=" * 72)
    print("GAPS -- spec rules NOT implemented by current code")
    print("=" * 72)
    items = [
        ("Spec Sec 12.2",  "Index-space SL=EMA / Tgt=2R -- REPLACED BY DESIGN with option-premium SL/Tgt"),
        ("Spec Sec 18.3 Gate 1", "Prior impulse leg (3+ candles one side) not required before P0"),
        ("Spec Sec 18.3 Gate 4", "Rejection-quality score (body%, wick ratio, volume) not computed"),
        ("Spec Sec 15.1",  "Flat-EMA disqualifier: no check for horizontal EMA"),
        ("Spec Sec 15.2",  "Multi-crossing chop disqualifier -- REMOVED BY DESIGN (user: no blockers)"),
        ("Spec Sec 15.3",  "Steep-pullback disqualifier absent"),
        ("Retest Sec 10",  "Position sizing: trader goes ALL-IN (floor(capital/(opt*lot)))."),
        ("Retest Sec 10",  "Per-trade risk cap of 1% of capital NOT enforced."),
        ("Retest Sec 10",  "Daily loss limit (2% of capital) NOT enforced."),
        ("Retest Sec 10",  "Max 3 trades/day NOT enforced."),
        ("Retest Sec 17",  "Post-stop-out cooldown NOT enforced."),
        ("Retest Sec 7",   "Partial profit at 1R + trail on EMA NOT implemented."),
        ("Spec Sec 19.3",  "EMA slope reversal during open trade -> exit rule absent."),
        ("Spec Sec 5",     "Pre-market prep (PDH/PDL/ORB marking) not loaded."),
    ]
    for ref, desc in items:
        print(f"  [GAP] {ref:<22}  {desc}")


# ===========================================================================
# MAIN
# ===========================================================================
if __name__ == "__main__":
    scenarios = [
        scenario_1_bullish_entry,
        scenario_2_bearish_entry,
        scenario_3_cancel_close_flip,
        scenario_4_cancel_pierce_while_armed,
        scenario_5_kiss_timeout,
        scenario_6_sideways_chop,
        scenario_7_same_tick_kiss_and_entry,
    ]
    all_ok = True
    for s in scenarios:
        _FAILED.clear()
        ok = s()
        all_ok = all_ok and ok

    spec_alignment()
    gaps()

    print("\n" + "=" * 72)
    if all_ok:
        print("RESULT: ALL SCENARIOS PASSED")
        sys.exit(0)
    else:
        print(f"RESULT: FAILURES in: {', '.join(_FAILED)}")
        sys.exit(1)
