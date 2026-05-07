#!/usr/bin/env python3
"""
EMA9 Simple — Paper trader + main loop.

Capital:
  - Starts at STARTING_CAPITAL (₹1,00,000).
  - Every trade goes all-in: lots = floor(capital / (option_price * LOT_SIZE)).
  - PnL = (exit_opt - entry_opt) * LOT_SIZE * lots.
  - Capital updates after each trade.
  - If capital < one lot cost, trading stops.
"""
import os
import sys
import time
import json
import threading
import logging
import logging.handlers
from datetime import datetime

from breeze_connect import BreezeConnect

from settings import Config, IST
from feed import PriceStore, FeedManager, _NEW_TICK_EVENT
from engine import CandleAggregator3Min, EMA9Calculator, StrategyStateMachine
from dashboard import Dashboard
from history import bootstrap_ema
import sound

# ── logging setup ────────────────────────────────────────────────────
# FILE handler always on; STREAM handler is added only while the dashboard
# is NOT mounted, so rich's Live rendering isn't corrupted by stray prints.
os.makedirs(Config.LOG_DIR, exist_ok=True)
log_path = os.path.join(Config.LOG_DIR, "ema9_simple.log")
# Date-stamp included so multi-day log files (rolling) stay readable.
fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
fh  = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8")
fh.setFormatter(fmt)
ch = logging.StreamHandler(sys.stdout)
ch.setFormatter(fmt)
ch.setLevel(logging.INFO)
log = logging.getLogger("ema9")
log.setLevel(logging.DEBUG)
log.addHandler(fh)
log.addHandler(ch)


class PaperTrader:
    def __init__(self, prices: PriceStore, dash=None):
        self.prices     = prices
        self.capital    = Config.STARTING_CAPITAL
        self.trades     = []
        self.open_trade = None
        self.dash       = dash   # optional Dashboard for event notifications

    # ── entry ────────────────────────────────────────────────────────
    def enter(self, trade_info: dict, current_price: float):
        if self.open_trade is not None:
            log.warning("Already in trade – entry ignored")
            return

        direction = trade_info["direction"]
        # SPEC SEC 5 — Locked-ATM rule. Use the strike that was locked at
        # the KISS CLOSE, not the live ATM (which may have drifted in the
        # seconds between confirmation and entry tick). Falls back to live
        # ATM only if for some reason no lock was set (defensive).
        atm = trade_info.get("atm_locked") or self.prices.atm
        right = "call" if direction == "CE" else "put"

        option_price = self.prices.get_option_price(atm, right)
        if option_price <= 0:
            log.warning("No option price for %s %.0f %s — skipping entry",
                        direction, atm, right)
            return

        cost_per_lot = option_price * Config.LOT_SIZE
        lots = int(self.capital / cost_per_lot)
        if lots < 1:
            log.warning("Capital ₹%.0f too low for even 1 lot at ₹%.0f — trading stopped",
                        self.capital, cost_per_lot)
            return

        # Capital management is on the OPTION, not the index. Fixed absolute
        # offsets in option-premium rupees (see settings.OPTION_*_POINTS).
        # Floor the stop at Rs 0.05 so we never go negative on tiny-premium
        # edge cases (shouldn't happen with ATM Nifty, but be defensive).
        opt_stop   = round(max(0.05, option_price - Config.OPTION_SL_POINTS),  2)
        opt_target = round(option_price + Config.OPTION_TGT_POINTS, 2)
        max_loss   = (option_price - opt_stop)   * Config.LOT_SIZE * lots
        max_gain   = (opt_target   - option_price) * Config.LOT_SIZE * lots

        self.open_trade = {
            "id":            len(self.trades) + 1,
            "direction":     direction,
            "strike":        atm,
            "entry_time":    datetime.now(IST).isoformat(),
            # --- option-space (authoritative for risk) ---
            "entry_opt":     option_price,
            "opt_stop":      opt_stop,
            "opt_target":    opt_target,
            "max_loss":      round(max_loss, 2),
            "max_gain":      round(max_gain, 2),
            # --- index-space (informational, kept for post-trade analysis) ---
            # entry_price is the TRIGGER LEVEL (kiss.high+1 / kiss.low-1).
            # tick_fill is the actual breach tick — may differ from trigger
            # on fast moves (slippage).  SL/target are option-space ONLY.
            "entry_price":   trade_info["entry_price"],
            "tick_fill":     current_price,
            "kiss_price":    trade_info.get("kiss_price", 0.0),
            "atm_locked":    trade_info.get("atm_locked", 0.0),
            "ema_at_kiss":   trade_info.get("ema_at_kiss", 0.0),
            # --- sizing ---
            "lots":          lots,
            "status":        "OPEN",
        }
        log.info(
            f"ENTRY #{self.open_trade['id']} {direction} strike={atm:.0f} "
            f"opt={option_price:.2f} lots={lots} | "
            f"OPT_SL={opt_stop:.2f} (-Rs{Config.OPTION_SL_POINTS:.1f}) "
            f"OPT_TGT={opt_target:.2f} (+Rs{Config.OPTION_TGT_POINTS:.1f}) | "
            f"maxLoss=Rs{max_loss:,.0f} maxGain=Rs{max_gain:,.0f} | "
            f"trigger={trade_info['entry_price']:.2f} "
            f"tick_fill={current_price:.2f}"
        )
        sound.play("entry")                       # 3-tone rising — "money in"
        if self.dash:
            self.dash.flash(
                f"ENTRY #{self.open_trade['id']} {direction} {atm:.0f} "
                f"@ Rs{option_price:.2f}  |  SL Rs{opt_stop:.2f}  Tgt Rs{opt_target:.2f}",
                style="bold white on green",
            )
            self.dash.event(
                f"#{self.open_trade['id']} {direction} {atm:.0f} "
                f"opt=Rs{option_price:.2f} x{lots}L  "
                f"SL Rs{opt_stop:.2f} / Tgt Rs{opt_target:.2f}  "
                f"maxLoss=Rs{max_loss:,.0f}",
                kind="ENTRY",
            )

    # ── tick-level management ────────────────────────────────────────
    def update(self, current_price: float):
        """
        Tick-level exit check. Risk is managed on OPTION PREMIUM, because
        that's what our capital is in. Index direction is irrelevant for
        exit — all that matters is where the option is trading.
        """
        if self.open_trade is None:
            return
        t = self.open_trade

        right = "call" if t["direction"] == "CE" else "put"
        opt_ltp = self.prices.get_option_price(t["strike"], right)
        if opt_ltp <= 0:
            return  # no fresh option tick yet; wait

        sl_hit  = opt_ltp <= t["opt_stop"]
        tgt_hit = opt_ltp >= t["opt_target"]

        if sl_hit:
            self._close_trade(current_price, "STOP LOSS")
        elif tgt_hit:
            self._close_trade(current_price, "TARGET")

    def invalidate_on_candle_close(self, candle, ema: float):
        """
        Secondary exit: called from the candle-close thread. If the
        strategy's own thesis is invalidated (a fully-closed candle's
        close crosses the EMA against our position), exit at market.
        This catches slow theta-bleed trades before they hit the hard SL.
        """
        if self.open_trade is None:
            return
        if not Config.EXIT_ON_EMA_INVALIDATION:
            return
        if candle is None or ema is None or ema <= 0:
            return
        t = self.open_trade
        invalidated = (
            (t["direction"] == "CE" and candle.close < ema) or
            (t["direction"] == "PE" and candle.close > ema)
        )
        if invalidated:
            # Use the candle's close as the reference underlying price.
            self._close_trade(candle.close, "EMA INVALIDATED")

    # ── close ────────────────────────────────────────────────────────
    def _close_trade(self, exit_underlying: float, reason: str):
        t = self.open_trade

        atm   = t["strike"]
        right = "call" if t["direction"] == "CE" else "put"
        exit_opt = self.prices.get_option_price(atm, right)
        if exit_opt <= 0:
            log.warning("No exit option price — marking at 0")
            exit_opt = 0.0

        pnl_per_lot = (exit_opt - t["entry_opt"]) * Config.LOT_SIZE
        pnl_cash    = pnl_per_lot * t["lots"]
        self.capital += pnl_cash

        t.update({
            "exit_time":     datetime.now(IST).isoformat(),
            "exit_price":    exit_underlying,
            "exit_opt":      exit_opt,
            "pnl_cash":      round(pnl_cash, 2),
            "capital_after": round(self.capital, 2),
            "reason":        reason,
            "status":        "CLOSED",
        })
        self.trades.append(t)
        log.info("EXIT #%d %s opt %.2f->%.2f lots=%d PnL=Rs%+.0f | capital=Rs%.0f [%s]",
                 t["id"], t["direction"], t["entry_opt"], exit_opt,
                 t["lots"], pnl_cash, self.capital, reason)
        sound.play("win" if pnl_cash >= 0 else "loss")  # cheerful or low thud
        if self.dash:
            col = "green" if pnl_cash >= 0 else "red"
            banner_style = "bold white on green" if pnl_cash >= 0 else "bold white on red"
            self.dash.flash(
                f"EXIT #{t['id']} {t['direction']} [{reason}]  "
                f"PnL Rs{pnl_cash:+,.0f}",
                style=banner_style,
            )
            self.dash.event(
                f"#{t['id']} {t['direction']} [{reason}]  "
                f"opt {t['entry_opt']:.2f}->{exit_opt:.2f}  "
                f"PnL [{col}]Rs{pnl_cash:+,.0f}[/{col}]",
                kind="EXIT",
            )
        self.open_trade = None
        self._save_trades()

    # ── persistence ──────────────────────────────────────────────────
    def _save_trades(self):
        try:
            with open(Config.TRADE_LOG, "w") as f:
                json.dump({"trades": self.trades, "capital": self.capital}, f, indent=2)
        except Exception as e:
            log.warning("Failed to save trades: %s", e)

    def load_trades(self):
        try:
            if os.path.exists(Config.TRADE_LOG):
                with open(Config.TRADE_LOG) as f:
                    data = json.load(f)
                self.trades  = data.get("trades", [])
                self.capital = data.get("capital", Config.STARTING_CAPITAL)
                log.info("Loaded %d past trades, capital=₹%.2f",
                         len(self.trades), self.capital)
        except Exception as e:
            log.warning("Failed to load trades: %s", e)


# ── market time helpers ──────────────────────────────────────────────
def market_open() -> bool:
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return False
    d = now.date()
    return (datetime.combine(d, Config.MARKET_OPEN).replace(tzinfo=IST)
            <= now <=
            datetime.combine(d, Config.MARKET_CLOSE).replace(tzinfo=IST))


def safe_to_trade() -> bool:
    now = datetime.now(IST)
    d   = now.date()
    if now < datetime.combine(d, Config.ORIENTATION_END).replace(tzinfo=IST):
        return False
    if now >= datetime.combine(d, Config.NO_ENTRY_AFTER).replace(tzinfo=IST):
        return False
    return market_open()


# ── main ─────────────────────────────────────────────────────────────
def main():
    print("\n  EMA9 Simple — Paper Trader (3-min, 9-EMA, P0→kiss→entry)\n")

    try:
        import login
        api_key       = login.api_key
        api_secret    = login.api_secret
        session_token = login.session_key
    except ImportError:
        print("  ERROR: login.py not found — needs api_key, api_secret, session_key")
        sys.exit(1)

    breeze = BreezeConnect(api_key=api_key)
    breeze.generate_session(api_secret=api_secret, session_token=session_token)

    prices = PriceStore()
    feed   = FeedManager(breeze, prices,
                         expiry_ws=Config.ws_expiry(),
                         futures_expiry_ws=Config.futures_ws_expiry())
    feed.connect()
    feed.subscribe_spot()
    feed.subscribe_futures()

    _NEW_TICK_EVENT.wait(timeout=10)
    _NEW_TICK_EVENT.clear()

    # Bootstrap spot if WS hasn't delivered it yet
    if prices.spot <= 0:
        print("  Bootstrapping spot price from REST...")
        try:
            r = breeze.get_quotes(stock_code=Config.STOCK_CODE,
                                  exchange_code="NSE", product_type="cash")
            if r.get("Status") == 200 and r.get("Success"):
                prices.spot = float(r["Success"][0]["ltp"])
        except Exception as e:
            log.warning("Spot bootstrap failed: %s", e)

    atm = prices.atm
    if atm > 0:
        feed.subscribe_strikes(atm, n=6, step=Config.STRIKE_STEP)

    # Strategy components + dashboard
    dash          = Dashboard()
    candle_agg    = CandleAggregator3Min()
    ema_calc      = EMA9Calculator(period=Config.EMA_PERIOD)
    state_machine = StrategyStateMachine()
    trader        = PaperTrader(prices, dash=dash)
    trader.load_trades()
    dash.attach(prices, ema_calc, state_machine, trader, candle_agg=candle_agg)

    # Tell the user up-front what each audible alert means, so they
    # can identify events by ear without watching the screen.
    if sound.available():
        dash.event(
            f"Sound legend: "
            f"[magenta]ARMED[/magenta]=2-tone rising | "
            f"[green]ENTRY[/green]=3-tone rising | "
            f"[green]WIN[/green]=3-tone cheerful | "
            f"[red]LOSS[/red]=1-tone low thud",
            kind="INFO",
        )
    else:
        dash.event("Sound unavailable on this platform", kind="INFO")

    # ---- historical EMA bootstrap ----
    print("  Bootstrapping 9-EMA from historical 1-min bars...", end="", flush=True)
    t0 = time.time()
    try:
        n_seeded = bootstrap_ema(
            breeze, ema_calc,
            futures_expiry_iso=Config.futures_rest_expiry(),
            lookback_3min=60,
        )
        if n_seeded > 0:
            print(f" seeded {n_seeded} candles, EMA={ema_calc.ema:.2f}  "
                  f"({time.time()-t0:.1f}s)")
            dash.event(
                f"Bootstrap: EMA=[bold]{ema_calc.ema:.2f}[/bold] "
                f"seeded from {n_seeded} 3-min candles in "
                f"{time.time()-t0:.1f}s — ready before market open",
                kind="INFO",
            )
        else:
            print(" [dim]no history returned -- cold starting EMA[/dim]")
            # Loud warning so the user notices and can restart if it's a
            # session-key issue.  EMA will take ~27 min to seed from live
            # ticks alone; better to fix the bootstrap source.
            log.warning("Bootstrap returned 0 candles — EMA will cold-start")
            dash.event(
                "Bootstrap returned 0 candles — EMA will COLD-START "
                "(takes ~27 min from live ticks). Check session token / "
                "expiry / network and restart.",
                kind="ERR",
            )
    except Exception as e:
        print(f" FAILED: {e}")
        log.warning("bootstrap_ema raised: %s", e, exc_info=True)
        dash.event(f"Bootstrap failed: {e}", kind="ERR")

    # NOTE: do NOT pre-seed the candle aggregator here. A seed creates an
    # _current candle that then "closes" at the next 3-min boundary even
    # though it only observed a partial window's ticks. Its close value
    # would then overwrite our carefully bootstrapped EMA on the very
    # first post-bootstrap call to ema_calc.update(). Let the aggregator
    # start empty — the first real candle will only close once a full
    # 3-min boundary has been crossed from a real live first-tick.

    dash.event(f"WebSocket connected (ATM={prices.atm:.0f})", kind="INFO")

    # Background thread: build candles + run state machine
    #
    # CRITICAL: the very first candle the aggregator emits covers only a
    # partial window — from the first live tick to the next 3-min boundary.
    # Its close is a fractional-candle value that does NOT match the broker
    # and will corrupt the bootstrapped EMA. We skip exactly one closed
    # candle after startup; every candle after that is a full 3-min bar.
    _partial_candle_skipped = {"done": False}

    def update_candles():
        while True:
            # Aggregate INDEX SPOT ticks — the strategy (and the chart the
            # user reads) live on the NIFTY index, not the futures. Using
            # futures here makes the P0 / kiss candle OHLC disagree with
            # TradingView/broker by the futures basis (typically 5-30 pts).
            # Fall back to futures only if spot hasn't ticked yet.
            #
            # NO price-change gate: candle_agg.update() reads time.time()
            # on every call. Gating on price-change can leave a candle
            # un-closed across a 3-min boundary in low-tick conditions
            # (boundary check fires only when update() is called).
            price = prices.spot if prices.spot > 0 else prices.futures
            if price > 0:
                completed  = candle_agg.update(price)
                if completed:
                    if not _partial_candle_skipped["done"]:
                        _partial_candle_skipped["done"] = True
                        log.info("Skipped partial first 3-min candle "
                                 "(O=%.2f H=%.2f L=%.2f C=%.2f) — EMA preserved at %.2f",
                                 completed.open, completed.high,
                                 completed.low, completed.close,
                                 ema_calc.ema or 0.0)
                        dash.event(
                            f"Skipped partial first candle "
                            f"(C={completed.close:.2f}) — EMA held at "
                            f"{ema_calc.ema or 0.0:.2f}",
                            kind="INFO",
                        )
                        continue
                    prev_state = state_machine.state
                    ema = ema_calc.update(completed)
                    if ema_calc.is_valid:
                        # Secondary exit: if the just-closed candle
                        # invalidates the open trade's thesis (close
                        # through EMA against us), exit at market
                        # BEFORE we let the state machine advance.
                        trader.invalidate_on_candle_close(completed, ema)

                        # FREEZE the state machine while a trade is open.
                        # Without this, IDLE -> P0 -> ARMED marches on in
                        # the background during the trade and the moment
                        # we exit, the stale ARMED fires on the next tick
                        # with no visible P0/P1/P2 between trades.
                        if trader.open_trade is not None:
                            action = "WAIT"
                        else:
                            action, _ = state_machine.update(completed, ema)

                        # ---- log + dashboard events for state transitions
                        new_state = state_machine.state
                        if new_state != prev_state:
                            if prev_state == "IDLE" and new_state == "P0_DONE":
                                p0 = state_machine.p0_candle
                                log.info(
                                    "P0 %s | candle O=%.2f H=%.2f L=%.2f C=%.2f | EMA=%.2f",
                                    state_machine.direction,
                                    p0.open, p0.high, p0.low, p0.close, ema,
                                )
                                dash.event(
                                    f"{state_machine.direction} | "
                                    f"close={p0.close:.2f} EMA={ema:.2f} "
                                    f"(O={p0.open:.2f} H={p0.high:.2f} "
                                    f"L={p0.low:.2f})",
                                    kind="P0",
                                )
                            elif action == "CANCEL":
                                reason = (state_machine.last_cancel_reason
                                          or "unknown reason")
                                # Tag timeouts separately from "active" cancels
                                # so the user can tell apart "trend killed" vs
                                # "didn't show up in time".
                                cxl_kind = "T/O" if "timeout" in reason.lower() else "CXL"
                                log.info("%s from %s | %s",
                                         "TIMEOUT" if cxl_kind == "T/O" else "CANCEL",
                                         prev_state, reason)
                                dash.event(
                                    f"from {prev_state} — {reason}",
                                    kind=cxl_kind,
                                )
            time.sleep(0.2)

    threading.Thread(target=update_candles, daemon=True).start()

    # ---- main loop: runs in a background thread; foreground = Live UI ----
    running = threading.Event()
    running.set()

    # Track the ATM we last subscribed strikes around.  If the live ATM
    # drifts more than ATM_DRIFT_THRESHOLD points away, we re-subscribe so
    # we always have option ticks at the current ATM ± a buffer.  Without
    # this, a multi-hundred-point intraday move silently kills entries
    # because get_option_price(new_atm, right) returns 0.
    ATM_REBALANCE_INTERVAL = 30.0   # seconds
    ATM_DRIFT_THRESHOLD    = 150.0  # points (3 strike steps)
    last_subscribed_atm = prices.atm
    last_atm_check_time = 0.0

    def trading_loop():
        nonlocal last_subscribed_atm, last_atm_check_time
        while running.is_set():
            try:
                # Update market phase flag for the header
                now = datetime.now(IST)
                if now.weekday() >= 5:
                    dash.set_market_flag("CLOSED-wkend")
                else:
                    d = now.date()
                    mo = datetime.combine(d, Config.MARKET_OPEN).replace(tzinfo=IST)
                    mc = datetime.combine(d, Config.MARKET_CLOSE).replace(tzinfo=IST)
                    oe = datetime.combine(d, Config.ORIENTATION_END).replace(tzinfo=IST)
                    ne = datetime.combine(d, Config.NO_ENTRY_AFTER).replace(tzinfo=IST)
                    if now < mo:
                        dash.set_market_flag("PRE-OPEN")
                    elif now >= mc:
                        dash.set_market_flag("CLOSED")
                    elif now < oe:
                        dash.set_market_flag("ORIENTATION")
                    elif now >= ne:
                        dash.set_market_flag("NO-ENTRY")
                    else:
                        dash.set_market_flag("LIVE")

                if not market_open():
                    time.sleep(5)
                    continue

                feed.reconnect_if_needed()

                # ATM drift watchdog: every 30s, if live ATM has moved more
                # than 150 pts (3 strike steps) from what we last subscribed
                # around, top-up the subscription with the new range.  The
                # FeedManager dedupes, so old strikes stay subscribed too.
                t_now = time.time()
                if t_now - last_atm_check_time > ATM_REBALANCE_INTERVAL:
                    last_atm_check_time = t_now
                    cur_atm = prices.atm
                    # Race fix: if no spot tick had arrived at startup, the
                    # initial subscribe was skipped AND last_subscribed_atm=0,
                    # which would lock out the watchdog forever. Catch that
                    # here as soon as the first spot tick lands.
                    if cur_atm > 0 and last_subscribed_atm <= 0:
                        log.info("ATM bootstrap (post-startup): %.0f — "
                                 "subscribing strikes", cur_atm)
                        feed.subscribe_strikes(cur_atm, n=6,
                                               step=Config.STRIKE_STEP)
                        dash.event(
                            f"ATM bootstrap: subscribed strikes around "
                            f"{cur_atm:.0f}",
                            kind="INFO",
                        )
                        last_subscribed_atm = cur_atm
                    elif (cur_atm > 0 and last_subscribed_atm > 0
                            and abs(cur_atm - last_subscribed_atm)
                                  >= ATM_DRIFT_THRESHOLD):
                        log.info("ATM drifted %.0f -> %.0f (>=%.0f pts) — "
                                 "re-subscribing strikes",
                                 last_subscribed_atm, cur_atm,
                                 ATM_DRIFT_THRESHOLD)
                        feed.subscribe_strikes(cur_atm, n=6,
                                               step=Config.STRIKE_STEP)
                        dash.event(
                            f"ATM drifted {last_subscribed_atm:.0f}"
                            f"->{cur_atm:.0f} — re-subscribed option strikes",
                            kind="INFO",
                        )
                        last_subscribed_atm = cur_atm

                # Same source as update_candles — spot index, not futures.
                current_price = prices.spot if prices.spot > 0 else prices.futures
                if current_price <= 0:
                    time.sleep(0.5)
                    continue

                trader.update(current_price)

                if trader.open_trade is None and safe_to_trade():
                    ema = ema_calc.ema
                    if ema and ema > 0:
                        # TICK-LEVEL kiss + entry. update_tick may transition
                        # P0_DONE→ARMED and (optionally on the same tick) ARMED
                        # →ENTRY. We log/sound/flash the ARMED transition HERE
                        # because it's tick-driven, not candle-driven.
                        armed_now, trade_info = state_machine.update_tick(
                            current_price, ema)

                        if armed_now:
                            locked_atm = state_machine.atm_locked
                            # Force-subscribe strikes around the locked ATM so
                            # the option price is flowing by the time we enter
                            # (entry can be the very next tick — milliseconds).
                            if locked_atm > 0:
                                feed.subscribe_strikes(
                                    locked_atm, n=2,
                                    step=Config.STRIKE_STEP,
                                )
                            log.info(
                                "ARMED %s | kiss tick=%.2f EMA=%.2f | "
                                "trigger=%.2f (EMA%s1) ATM-locked=%.0f "
                                "(opt SL/Tgt set at entry: -Rs%.1f / +Rs%.1f)",
                                state_machine.direction,
                                state_machine.kiss_price,
                                state_machine.ema_at_kiss,
                                state_machine.entry_price,
                                "+" if state_machine.direction == "CE" else "-",
                                locked_atm,
                                Config.OPTION_SL_POINTS,
                                Config.OPTION_TGT_POINTS,
                            )
                            sound.play("armed")
                            dash.flash(
                                f"ARMED {state_machine.direction} "
                                f"trigger={state_machine.entry_price:.2f} "
                                f"ATM={locked_atm:.0f}",
                                style="bold white on magenta",
                            )
                            dash.event(
                                f"{state_machine.direction} | "
                                f"kiss=[bold]{state_machine.kiss_price:.2f}[/bold] "
                                f"EMA={state_machine.ema_at_kiss:.2f} -> "
                                f"trigger=[bold]{state_machine.entry_price:.2f}[/bold] "
                                f"(EMA{'+' if state_machine.direction == 'CE' else '-'}1) "
                                f"ATM-locked=[bold]{locked_atm:.0f}[/bold]",
                                kind="ARMED",
                            )

                        if trade_info:
                            trader.enter(trade_info, current_price)

                time.sleep(0.1)

            except Exception as e:
                log.error("Main loop error: %s", e, exc_info=True)
                dash.event(f"Loop error: {e}", kind="ERR")
                time.sleep(1)

    threading.Thread(target=trading_loop, daemon=True, name="TradingLoop").start()

    # ---- foreground: mount the rich Live dashboard ----
    # Detach the stdout log handler so rich has the terminal to itself;
    # file logging continues untouched.
    log.removeHandler(ch)

    from rich.live import Live
    from rich.console import Console
    console = Console()
    try:
        with Live(get_renderable=dash.renderable,
                  screen=True, auto_refresh=True,
                  refresh_per_second=4, console=console,
                  vertical_overflow="visible"):
            while running.is_set():
                time.sleep(0.25)
    except KeyboardInterrupt:
        running.clear()
    finally:
        log.addHandler(ch)      # restore stdout logging for shutdown msgs
        feed.disconnect()

    # ---- session summary ----
    print(f"\n  Capital:  Rs{trader.capital:,.2f}  "
          f"({(trader.capital / Config.STARTING_CAPITAL - 1) * 100:+.2f}%)")
    print(f"  Trades:   {len(trader.trades)}")
    wins = sum(1 for t in trader.trades if t.get("pnl_cash", 0) > 0)
    print(f"  Wins: {wins}   Losses: {len(trader.trades) - wins}")
    for t in trader.trades[-5:]:
        print(f"  #{t['id']} {t['direction']} Rs{t['pnl_cash']:+,.0f} [{t['reason']}]")


if __name__ == "__main__":
    main()
