#!/usr/bin/env python3
"""
EMA9 Simple — Strategy engine.

State machine: IDLE → P0_DONE → ARMED → ENTRY.

  IDLE     :  Hunt for P0 (candle-close).
  P0_DONE  :  A fully-closed 3-min candle whose BODY (open↔close) crosses
              the 9-EMA. Direction = where close lands (above → CE, below → PE).
              Set on candle close by update().
  ARMED    :  TICK-LEVEL — the moment a live tick price comes within
              KISS_TOLERANCE of the EMA in the trend's pullback direction.
              At kiss we LOCK three things on the index:
                - kiss_price  = the tick price at the kiss moment
                - entry_price = ema_at_kiss + 1 (CE) or ema_at_kiss - 1 (PE)
                  -- "1 point past the EMA in the direction of piercing"
                - atm_locked  = round(kiss_price / STRIKE_STEP) * STEP
                  with direction-aware mid-point rule (Spec Sec 5).
              Set on tick by update_tick().
  ENTRY    :  TICK-LEVEL — when current price breaches entry_price.
              update_tick() returns a trade dict and resets to IDLE.

  KISS + ENTRY can fire on the SAME tick (e.g. a tick at EMA-0.5
  immediately followed by a tick at EMA+1.2).  update_tick falls
  through from ARMED transition straight into the entry-trigger check.

  SL / Target live in OPTION-PREMIUM space and are set by Trader.enter()
  the moment we know entry_opt:
      opt_stop   = entry_opt - Config.OPTION_SL_POINTS   (e.g. 7.5)
      opt_target = entry_opt + Config.OPTION_TGT_POINTS  (e.g. 11.0)

Cancellation paths (each writes self.last_cancel_reason for diagnostics):
  - Body pierces EMA in P0_DONE / ARMED  → setup invalidated (candle-close)
  - Close flips to wrong side in P0_DONE → trend died, abort (candle-close)
  - KISS_TIMEOUT candles after P0 with no kiss → setup faded (candle-close)
  - P3_TIMEOUT candles ARMED with no breach → fizzled (candle-close)
"""
import time
from collections import deque
from dataclasses import dataclass
from typing import Optional, List, Tuple

from settings import Config


@dataclass
class Candle:
    timestamp: float
    open: float
    high: float
    low: float
    close: float


# ---------------------------------------------------------------------------
# IST-aligned 3-minute candle aggregator
# ---------------------------------------------------------------------------
class CandleAggregator3Min:
    """
    Builds 3-minute candles from tick prices, snapped to IST-aligned boundaries
    (9:15, 9:18, 9:21, ... 15:12) so candles match the broker/TradingView chart.
    """
    INTERVAL_SEC = 180

    def __init__(self):
        self._current = None   # [open, high, low, close, boundary_epoch]
        self._closed: deque = deque(maxlen=200)

    @staticmethod
    def _boundary(ts_epoch: float) -> float:
        ist_offset = 5 * 3600 + 30 * 60
        ts_ist = ts_epoch + ist_offset
        day_start = ts_ist - (ts_ist % 86400)
        mins_past_midnight = (ts_ist - day_start) // 60
        slot = (mins_past_midnight // 3) * 3
        return day_start + slot * 60 - ist_offset

    def update(self, price: float) -> Optional[Candle]:
        now = time.time()
        boundary = self._boundary(now)

        if self._current is None:
            self._current = [price, price, price, price, boundary]
            return None

        if boundary > self._current[4]:
            # Close the previous candle
            completed = Candle(
                timestamp=time.monotonic(),
                open=self._current[0],
                high=self._current[1],
                low=self._current[2],
                close=self._current[3],
            )
            self._closed.append(completed)
            self._current = [price, price, price, price, boundary]
            return completed

        # Still within same candle — update OHLC
        self._current[1] = max(self._current[1], price)
        self._current[2] = min(self._current[2], price)
        self._current[3] = price
        return None

    @property
    def last_closed(self) -> Optional[Candle]:
        return self._closed[-1] if self._closed else None

    @property
    def all_closed(self) -> List[Candle]:
        return list(self._closed)


# ---------------------------------------------------------------------------
# 9-period EMA, seeded with SMA of first 9 closes
# ---------------------------------------------------------------------------
class EMA9Calculator:
    def __init__(self, period: int = 9):
        self.period = period
        self._alpha = 2.0 / (period + 1)
        self._ema: Optional[float] = None
        self._seed: List[float] = []
        self._count = 0

    def update(self, candle: Candle) -> Optional[float]:
        close = candle.close
        self._count += 1

        if self._ema is None:
            self._seed.append(close)
            if len(self._seed) >= self.period:
                self._ema = sum(self._seed) / len(self._seed)
                self._seed = []
            return self._ema

        self._ema = self._alpha * close + (1 - self._alpha) * self._ema
        return self._ema

    @property
    def ema(self) -> Optional[float]:
        return self._ema

    @property
    def is_valid(self) -> bool:
        return self._ema is not None and self._count >= self.period


# ---------------------------------------------------------------------------
# Strategy state machine — IDLE → P0_DONE → ARMED → ENTRY
# ---------------------------------------------------------------------------
class StrategyStateMachine:
    def __init__(self):
        # last_cancel_reason persists across reset()s so the trader can read
        # WHY a setup died (body pierce / close flip / kiss timeout / P3 t/o)
        # AFTER the engine has already reset back to IDLE.
        self.last_cancel_reason = ""
        self.reset()

    def reset(self):
        self.state = "IDLE"
        self.direction: Optional[str] = None       # "CE" or "PE"
        self.p0_candle: Optional[Candle] = None
        # Kiss is now a TICK event, not a candle.
        self.kiss_price = 0.0       # spot price at the moment of kiss
        self.ema_at_kiss = 0.0      # EMA value at the moment of kiss
        self.entry_price = 0.0      # TRIGGER level = ema_at_kiss ± 1
        self.atm_locked = 0.0       # ATM strike locked at kiss tick (Spec Sec 5)
        self._wait_count = 0        # candles observed since P0
        self._armed_count = 0       # candles observed since ARMED
        # NOTE: do NOT touch last_cancel_reason — see __init__.

    # ---- body-geometry helpers ----------------------------------------
    @staticmethod
    def _body_lo(c: Candle) -> float:
        return min(c.open, c.close)

    @staticmethod
    def _body_hi(c: Candle) -> float:
        return max(c.open, c.close)

    def _body_pierces_ema(self, c: Candle, ema: float) -> bool:
        """Body straddles the EMA line — low < EMA < high (strict)."""
        return self._body_lo(c) < ema < self._body_hi(c)

    # ---- ATM rounding (direction-aware mid-point rule, Spec Sec 5) ----
    def _compute_atm(self, spot_price: float) -> float:
        """Round spot_price to nearest STRIKE_STEP. On exact midpoints
        (e.g. 24125.0 / 50 = 482.5), CE rounds DOWN (slight ITM bias) and
        PE rounds UP. Avoids OTM-gamma whip on the locked strike.
        """
        step = Config.STRIKE_STEP
        ratio = spot_price / step
        if abs(ratio - (int(ratio) + 0.5)) < 1e-9:
            if self.direction == "CE":
                return float(int(ratio)) * step      # floor
            else:
                return float(int(ratio) + 1) * step  # ceil
        return round(ratio) * float(step)

    # ---- per-candle state advance (P0 + cancels, NO kiss) -------------
    def update(self, candle: Candle, ema: float) -> Tuple[str, Optional[dict]]:
        """
        Process one fully-closed 3-minute candle.

        Returns (action, _) where action is "WAIT" | "CANCEL".

        Kiss detection and ENTRY are tick-level — see update_tick().
        This method only handles:
          - IDLE → P0_DONE on body-pierce
          - P0_DONE / ARMED → IDLE cancel paths
        """
        if candle is None or ema is None or ema <= 0:
            return "WAIT", None

        # ---- IDLE: hunt for P0 ---------------------------------------
        if self.state == "IDLE":
            if self._body_pierces_ema(candle, ema):
                self.p0_candle = candle
                self.direction = "CE" if candle.close > ema else "PE"
                self.state = "P0_DONE"
                self._wait_count = 0
            return "WAIT", None

        # ---- P0_DONE: cancel checks only (kiss is tick-level) --------
        if self.state == "P0_DONE":
            self._wait_count += 1

            if self._body_pierces_ema(candle, ema):
                self.last_cancel_reason = (
                    f"body pierced EMA in P0_DONE "
                    f"(O={candle.open:.2f} H={candle.high:.2f} "
                    f"L={candle.low:.2f} C={candle.close:.2f} EMA={ema:.2f})"
                )
                self.reset()
                return "CANCEL", None

            if self.direction == "CE" and candle.close < ema:
                self.last_cancel_reason = (
                    f"CE close flipped below EMA "
                    f"(close={candle.close:.2f} < EMA={ema:.2f})"
                )
                self.reset()
                return "CANCEL", None
            if self.direction == "PE" and candle.close > ema:
                self.last_cancel_reason = (
                    f"PE close flipped above EMA "
                    f"(close={candle.close:.2f} > EMA={ema:.2f})"
                )
                self.reset()
                return "CANCEL", None

            if self._wait_count >= Config.KISS_TIMEOUT:
                self.last_cancel_reason = (
                    f"kiss timeout — {Config.KISS_TIMEOUT} candles after P0, "
                    f"no tick reached EMA"
                )
                self.reset()
                return "CANCEL", None

            return "WAIT", None

        # ---- ARMED: cancel on body-pierce or P3 timeout --------------
        if self.state == "ARMED":
            self._armed_count += 1
            if self._body_pierces_ema(candle, ema):
                self.last_cancel_reason = (
                    f"body pierced EMA while ARMED "
                    f"(O={candle.open:.2f} H={candle.high:.2f} "
                    f"L={candle.low:.2f} C={candle.close:.2f} EMA={ema:.2f})"
                )
                self.reset()
                return "CANCEL", None
            if self._armed_count >= Config.P3_TIMEOUT:
                self.last_cancel_reason = (
                    f"P3 timeout — {Config.P3_TIMEOUT} candles ARMED, "
                    f"no breach of EMA±1 trigger"
                )
                self.reset()
                return "CANCEL", None
            return "WAIT", None

        return "WAIT", None

    # ---- tick-level: kiss detection + entry trigger -------------------
    def update_tick(self, current_price: float,
                    current_ema: float) -> Tuple[bool, Optional[dict]]:
        """
        Tick-level state advance. Called on every price poll while in a
        non-IDLE state.

        Returns (armed_now, trade_or_None) where:
          - armed_now is True ONLY on the tick that transitions
            P0_DONE → ARMED (so the caller can log/sound/dash-event ONCE).
          - trade is a dict if an entry was triggered THIS tick, else None.

        Both can be true on the same tick: kiss fires (ARMED) and the same
        tick already breaches EMA±1 (entry).
        """
        if current_ema is None or current_ema <= 0:
            return False, None

        armed_now = False

        # ---- P0_DONE → ARMED on tick-level kiss ----------------------
        if self.state == "P0_DONE":
            tol = Config.KISS_TOLERANCE
            kissed = False
            if self.direction == "CE":
                # Pullback from above: tick price reached EMA from above
                kissed = current_price <= current_ema + tol
            elif self.direction == "PE":
                kissed = current_price >= current_ema - tol

            if kissed:
                self.kiss_price  = current_price
                self.ema_at_kiss = current_ema
                # Trigger = 1 pt past EMA in the trend direction.
                # Spec: "as soon as it starts trading 1 point more after
                # kissing, towards the direction of piercing."
                if self.direction == "CE":
                    self.entry_price = current_ema + 1.0
                else:
                    self.entry_price = current_ema - 1.0
                self.atm_locked  = self._compute_atm(current_price)
                self._armed_count = 0
                self.state = "ARMED"
                armed_now = True
                # FALL THROUGH — same tick may already breach trigger.

        # ---- ARMED → ENTRY on tick-level breach ----------------------
        if self.state == "ARMED":
            triggered = (
                (self.direction == "CE" and current_price >= self.entry_price) or
                (self.direction == "PE" and current_price <= self.entry_price)
            )
            if triggered:
                trade = {
                    "direction":   self.direction,
                    "entry_price": self.entry_price,    # = ema_at_kiss ± 1
                    "tick_price":  current_price,        # actual breach tick
                    "atm_locked":  self.atm_locked,
                    "ema_at_kiss": self.ema_at_kiss,
                    "kiss_price":  self.kiss_price,
                }
                self.reset()
                return armed_now, trade

        return armed_now, None
