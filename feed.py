#!/usr/bin/env python3
"""
EMA9 Simple — Lock-free price store + BreezeConnect WebSocket feed.
"""
import time
import threading
import logging
from typing import Dict, Tuple

from breeze_connect import BreezeConnect

from settings import Config

log = logging.getLogger("ema9.feed")

_NEW_TICK_EVENT = threading.Event()


class PriceStore:
    """Single-writer (WS callback) multi-reader price store."""
    def __init__(self):
        self.spot    = 0.0
        self.futures = 0.0
        self.opt_ltp: Dict[Tuple[float, str], float] = {}
        self.tick_count = 0

    @property
    def atm(self) -> float:
        s = self.spot
        return round(s / Config.STRIKE_STEP) * Config.STRIKE_STEP if s > 0 else 0.0

    def get_option_price(self, strike: float, right: str) -> float:
        return self.opt_ltp.get((strike, right), 0.0)

    def _write_spot(self, ltp: float):
        self.spot = ltp
        self.tick_count += 1
        _NEW_TICK_EVENT.set()

    def _write_futures(self, ltp: float):
        self.futures = ltp
        self.tick_count += 1
        _NEW_TICK_EVENT.set()

    def _write_option(self, strike: float, right: str, ltp: float):
        if ltp > 0:
            self.opt_ltp[(strike, right)] = ltp
        self.tick_count += 1
        _NEW_TICK_EVENT.set()


class FeedManager:
    RECONNECT_WAIT = 5.0
    MAX_RECONNECT  = 20

    def __init__(self, breeze: BreezeConnect, prices: PriceStore,
                 expiry_ws: str, futures_expiry_ws: str = ""):
        self._breeze             = breeze
        self._prices             = prices
        self._expiry_ws          = expiry_ws
        self._futures_expiry_ws  = futures_expiry_ws
        self._subscribed         = set()
        self.connected           = False
        self._reconnect_needed   = False
        self._reconnect_attempts = 0
        self._lock               = threading.Lock()

    def connect(self, max_retries: int = 5, base_wait: float = 3.0):
        def _on_ticks(tick_data):
            if not isinstance(tick_data, dict):
                return
            try:
                ex  = tick_data.get("exchange", "")
                ltp = float(tick_data.get("last") or 0)
                if ltp <= 0:
                    return
                if ex == "NSE Equity":
                    name = str(tick_data.get("stock_name", ""))
                    if Config.SPOT_NAME_FRAGMENT in name.upper():
                        self._prices._write_spot(ltp)
                elif ex == "NSE Futures & Options":
                    prod = (tick_data.get("product_type") or "").strip()
                    if prod in ("Futures", "futures", "FUTURES"):
                        self._prices._write_futures(ltp)
                    elif prod == "Options":
                        sr = tick_data.get("strike_price", "")
                        rr = (tick_data.get("right") or "").strip().lower()
                        if sr and rr in ("call", "put"):
                            strike = float(sr)
                            if strike > 0:
                                self._prices._write_option(strike, rr, ltp)
            except Exception:
                pass

        def _on_close(ws, code, msg):
            log.warning("WS closed: %s %s", code, msg)
            self.connected = False
            self._reconnect_needed = True

        def _on_error(ws, err):
            log.error("WS error: %s", err)
            self.connected = False
            self._reconnect_needed = True

        self._breeze.on_ticks = _on_ticks
        self._breeze.on_close = _on_close
        self._breeze.on_error = _on_error

        last_err = None
        for attempt in range(1, max_retries + 1):
            try:
                self._breeze.ws_connect()
                self.connected = True
                log.info("WebSocket connected")
                return
            except Exception as e:
                last_err = e
                wait = base_wait * (2 ** (attempt - 1))
                log.warning("WS connect failed (%d/%d): %s – retry in %.0fs",
                            attempt, max_retries, e, wait)
                time.sleep(wait)
        raise ConnectionError(
            f"Failed to connect WS after {max_retries} attempts: {last_err}")

    def disconnect(self):
        try:
            self._breeze.ws_disconnect()
        except Exception:
            pass
        self.connected = False

    def subscribe_spot(self):
        try:
            self._breeze.subscribe_feeds(
                stock_code=Config.STOCK_CODE,
                exchange_code="NSE",
                product_type="cash",
                get_exchange_quotes=True,
                get_market_depth=False,
            )
        except Exception as e:
            log.error("subscribe_spot failed: %s", e)

    def subscribe_futures(self, expiry_ws: str = ""):
        exp = expiry_ws or self._futures_expiry_ws
        try:
            self._breeze.subscribe_feeds(
                stock_code=Config.STOCK_CODE,
                exchange_code="NFO",
                product_type="futures",
                expiry_date=exp,
                get_exchange_quotes=True,
                get_market_depth=False,
            )
        except Exception as e:
            log.error("subscribe_futures failed: %s", e)

    def subscribe_strikes(self, atm: float, n: int = 6, step: int = 50):
        exp   = self._expiry_ws
        added = 0
        for offset in range(-n, n + 1):
            strike = atm + offset * step
            for right in ("call", "put"):
                key = (strike, right)
                with self._lock:
                    if key in self._subscribed:
                        continue
                try:
                    self._breeze.subscribe_feeds(
                        stock_code=Config.STOCK_CODE,
                        exchange_code="NFO",
                        product_type="options",
                        expiry_date=exp,
                        strike_price=str(int(strike)),
                        right=right,
                        get_exchange_quotes=True,
                        get_market_depth=False,
                    )
                    with self._lock:
                        self._subscribed.add(key)
                    added += 1
                except Exception:
                    pass
        log.info("Subscribed %d option strikes around ATM=%.0f", added, atm)
        return added

    def reconnect_if_needed(self):
        if not self._reconnect_needed:
            return
        if self._reconnect_attempts >= self.MAX_RECONNECT:
            log.critical("Max reconnect attempts reached — giving up")
            return
        self._reconnect_needed    = False
        self._reconnect_attempts += 1
        log.warning("Reconnecting WS (attempt %d/%d)",
                    self._reconnect_attempts, self.MAX_RECONNECT)
        try:
            self.disconnect()
            time.sleep(self.RECONNECT_WAIT)
            self.connect(max_retries=3, base_wait=2.0)
            self.subscribe_spot()
            if self._futures_expiry_ws:
                self.subscribe_futures()
            atm = self._prices.atm
            if atm > 0:
                self.subscribe_strikes(atm)
            self._reconnect_attempts = 0
            log.info("Reconnect successful")
        except Exception as e:
            log.error("Reconnect failed: %s", e)
            self._reconnect_needed = True
