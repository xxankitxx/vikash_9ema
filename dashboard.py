#!/usr/bin/env python3
"""
EMA9 Simple -- Hawk-style TUI dashboard.

Rich-powered multi-panel Live layout. Auto-refreshes 4x/sec. Panels:

  +------------------------------------------------------------+
  |                 Header (banner, clock, capital)            |
  +-----------------------------+------------------------------+
  |                             |  Prices   (spot/fut/atm/opt) |
  |    Strategy Engine          +------------------------------+
  |    (state, EMA, candles,    |  Open Trade (live PnL)       |
  |     P0/kiss/armed levels,   +------------------------------+
  |     progress bars)          |  Events   (last 12)          |
  |                             |                              |
  +-----------------------------+------------------------------+
  |            Recent Trades footer (W/L/WR/Total)             |
  +------------------------------------------------------------+
"""
from datetime import datetime
from collections import deque
import threading
import time

from rich.layout import Layout
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.align import Align
from rich import box

from settings import Config, IST

try:
    import sound as _sound  # for the legend line; optional
except Exception:
    _sound = None


class Dashboard:
    FLASH_SECONDS = 3.0   # how long a banner stays visible

    def __init__(self):
        self._prices = None
        self._ema = None
        self._sm = None
        self._trader = None
        self._agg = None    # candle aggregator (so we can show last closes)
        # Phase + event ledger.  Bumped from 14 -> 100 so the user can see
        # the entire session's phase history (P0s that died, kiss timeouts,
        # body pierces while ARMED, every entry/exit).  The terminal renders
        # what fits — the rest stays accessible in logs/ema9_simple.log.
        self._events = deque(maxlen=100)
        self._events_lock = threading.Lock()
        # Per-kind counters for the title bar of the phases panel.
        self._kind_counts = {
            "P0": 0, "ARMED": 0, "ENTRY": 0, "EXIT": 0,
            "CXL": 0, "T/O": 0, "INFO": 0, "ERR": 0,
        }
        self._market_flag = "STARTING"
        self._started_at = time.monotonic()
        # flash banner state
        self._flash_text  = ""
        self._flash_style = ""
        self._flash_until = 0.0

    def attach(self, prices, ema_calc, state_machine, trader, candle_agg=None):
        self._prices = prices
        self._ema = ema_calc
        self._sm = state_machine
        self._trader = trader
        self._agg = candle_agg

    def set_market_flag(self, flag: str):
        self._market_flag = flag

    # color + label per kind, used by both the row prefix and counter line
    _KIND_STYLE = {
        "P0":    ("yellow",      "P0   "),
        "ARMED": ("magenta",     "ARMED"),
        "ENTRY": ("bold green",  "ENTRY"),
        "EXIT":  ("bold cyan",   "EXIT "),
        "CXL":   ("red",         "CXL  "),
        "T/O":   ("dim red",     "T/O  "),
        "INFO":  ("dim white",   "INFO "),
        "ERR":   ("bold red",    "ERR  "),
    }

    def event(self, msg: str, kind: str = "INFO"):
        """Record one event in the phase + event ledger.

        kind: one of P0 | ARMED | ENTRY | EXIT | CXL | T/O | INFO | ERR.
              Drives the color tag and the per-kind counter at the top of
              the panel.  Unknown kinds are accepted but rendered as INFO.
        """
        ts = datetime.now(IST).strftime("%H:%M:%S")
        if kind not in self._kind_counts:
            kind = "INFO"
        # Counters survive across all events of the session so the user
        # always sees today-so-far totals.
        self._kind_counts[kind] += 1
        style, label = self._KIND_STYLE[kind]
        with self._events_lock:
            self._events.appendleft(
                f"[dim]{ts}[/dim] [{style}][{label}][/{style}] {msg}"
            )

    def flash(self, text: str, style: str = "bold white on magenta",
              seconds: float | None = None) -> None:
        """
        Post a high-contrast banner in the header for `seconds` (default 3s).
        Paired with audio signals so the user can't miss critical events
        (ARMED / ENTRY / EXIT).
        """
        self._flash_text  = text
        self._flash_style = style
        self._flash_until = time.monotonic() + (seconds or self.FLASH_SECONDS)

    # ---- rich hook ----
    def renderable(self):
        try:
            return self._build()
        except Exception as e:
            return Text(f"Render error: {e}", style="red")

    # ---- build ----
    def _build(self):
        p, ema, sm, tr = self._prices, self._ema, self._sm, self._trader
        now_str = datetime.now(IST).strftime("%H:%M:%S IST")

        layout = Layout()
        layout.split_column(
            Layout(name="header", size=3),
            Layout(name="body"),
            Layout(name="footer", size=12),
        )
        layout["body"].split_row(
            Layout(name="left", ratio=1),
            Layout(name="right", ratio=1),
        )
        layout["right"].split_column(
            Layout(name="prices", size=7),
            Layout(name="trade", size=9),
            Layout(name="events"),
        )

        layout["header"].update(self._build_header(tr, now_str))
        layout["left"].update(self._build_strategy(sm, ema))
        layout["prices"].update(self._build_prices(p))
        layout["trade"].update(self._build_trade(p, tr))
        layout["events"].update(self._build_events())
        layout["footer"].update(self._build_footer(tr))

        return layout

    # ---- header ----
    def _build_header(self, tr, now_str):
        # If a flash is active, take over the whole header so it's impossible
        # to miss. Sound plays simultaneously (see trader.py).
        if time.monotonic() < self._flash_until and self._flash_text:
            remain = self._flash_until - time.monotonic()
            banner = Text.from_markup(
                f"[{self._flash_style}]  >>  {self._flash_text}  "
                f"({remain:.1f}s)  <<  [/{self._flash_style}]"
            )
            return Panel(Align.center(banner, vertical="middle"),
                         style=self._flash_style, box=box.HEAVY)

        cap = tr.capital if tr else Config.STARTING_CAPITAL
        cap_pct = (cap / Config.STARTING_CAPITAL - 1) * 100.0
        cap_col = "green" if cap_pct >= 0 else "red"
        mkt_col = {
            "LIVE": "bold green", "ORIENTATION": "yellow",
            "NO-ENTRY": "yellow", "PRE-OPEN": "dim",
            "CLOSED": "red", "CLOSED-wkend": "red", "STARTING": "dim",
        }.get(self._market_flag, "white")

        uptime = int(time.monotonic() - self._started_at)
        up_str = f"{uptime // 3600:02d}:{(uptime // 60) % 60:02d}:{uptime % 60:02d}"

        txt = (f"[bold cyan]EMA9 Simple[/bold cyan]   "
               f"|   {now_str}   "
               f"|   Mkt: [{mkt_col}]{self._market_flag}[/{mkt_col}]   "
               f"|   Capital: [{cap_col}]Rs{cap:,.2f} ({cap_pct:+.2f}%)[/{cap_col}]   "
               f"|   Uptime: [dim]{up_str}[/dim]")
        return Panel(
            Align.center(Text.from_markup(txt), vertical="middle"),
            style="bold blue", box=box.ROUNDED,
        )

    # ---- strategy panel ----
    # Friendly labels mapped from internal state names so the user reads
    # plain English instead of state-machine jargon.
    _STATE_LABEL = {
        "IDLE":    ("dim white",     "WAITING for P0",       "no setup yet — looking for a candle whose body crosses the EMA"),
        "P0_DONE": ("bold yellow",   "P0 SEEN, awaiting kiss", "trend candle done — waiting for a TICK to touch the EMA"),
        "ARMED":   ("bold magenta",  "ARMED — awaiting trigger", "kiss happened — waiting for tick to move 1 pt past EMA"),
    }

    def _build_strategy(self, sm, ema):
        tbl = Table(show_header=False, expand=True, box=None, padding=(0, 1))
        tbl.add_column("k", style="dim", width=18)
        tbl.add_column("v")

        state = sm.state if sm else "--"
        state_col, state_label, _ = self._STATE_LABEL.get(
            state, ("white", state, ""),
        )
        tbl.add_row("Phase", f"[{state_col}]{state_label}[/{state_col}]")

        direction = (sm.direction if sm else None) or "--"
        dir_col = ("green" if direction == "CE"
                   else "red" if direction == "PE" else "dim")
        tbl.add_row("Direction", f"[{dir_col}]{direction}[/{dir_col}]")

        # 9-EMA + last close + delta — front-and-centre so it's easy to
        # cross-check against the TradingView EMA(9, close) line.
        e = ema.ema if ema else None
        if e and e > 0:
            tbl.add_row("9-EMA (3min)", f"[bold]{e:,.2f}[/bold]")
            last = self._agg.last_closed if self._agg else None
            if last is not None:
                delta = last.close - e
                col = "green" if delta >= 0 else "red"
                tbl.add_row("Last close",
                            f"{last.close:,.2f}  "
                            f"[{col}]({delta:+.2f} vs EMA)[/{col}]")
        else:
            tbl.add_row("9-EMA (3min)", "[dim]warming up...[/dim]")

        # Last 5 closed candles vs EMA (sparkline-ish). Lets the user see
        # the trend direction at a glance and verify against the chart.
        if self._agg and e and e > 0:
            closes = self._agg.all_closed[-5:]
            if closes:
                parts = []
                for c in closes:
                    d = c.close - e
                    sign = "[green]^[/green]" if d >= 0 else "[red]v[/red]"
                    parts.append(f"{sign}{c.close:.0f}")
                tbl.add_row("Recent (last 5)", "  ".join(parts))

        # P0 candle
        if sm and sm.p0_candle:
            c = sm.p0_candle
            tbl.add_row("P0 candle",
                        f"O {c.open:.2f}  H {c.high:.2f}  "
                        f"L {c.low:.2f}  C {c.close:.2f}")
        else:
            tbl.add_row("P0 candle", "[dim]--[/dim]")

        # Kiss tick (price + EMA at the moment the kiss fired)
        if sm and sm.kiss_price > 0:
            tbl.add_row("Kiss tick",
                        f"price {sm.kiss_price:.2f}  "
                        f"EMA {sm.ema_at_kiss:.2f}  "
                        f"(delta {sm.kiss_price - sm.ema_at_kiss:+.2f})")
        else:
            tbl.add_row("Kiss tick", "[dim]--[/dim]")

        # Trigger price on the index (signal) + locked ATM (Spec Sec 5).
        # Trigger = ema_at_kiss ± 1.  Risk lives on the option premium.
        if state == "ARMED" and sm:
            sign = "+" if sm.direction == "CE" else "-"
            tbl.add_row("Idx trigger",
                        f"[bold cyan]{sm.entry_price:,.2f}[/bold cyan]  "
                        f"[dim](EMA{sign}1)[/dim]")
            tbl.add_row("ATM locked",
                        f"[bold yellow]{sm.atm_locked:,.0f}[/bold yellow]  "
                        f"[dim](will not drift)[/dim]")
            tbl.add_row("Opt SL (on entry)",
                        f"[red]entry_opt - Rs{Config.OPTION_SL_POINTS:.1f}[/red]")
            tbl.add_row("Opt Tgt (on entry)",
                        f"[green]entry_opt + Rs{Config.OPTION_TGT_POINTS:.1f}[/green]")
        else:
            tbl.add_row("Idx trigger",     "[dim]--[/dim]")
            tbl.add_row("ATM locked",      "[dim]-- (locked at kiss close)[/dim]")
            tbl.add_row("Opt SL",          "[dim]-- (set at entry)[/dim]")
            tbl.add_row("Opt Tgt",         "[dim]-- (set at entry)[/dim]")

        # Progress bars
        if sm and state == "P0_DONE":
            n = sm._wait_count
            nmax = Config.KISS_TIMEOUT
            bar = self._progress(n, nmax)
            tbl.add_row("Kiss wait", f"{bar} {n}/{nmax}")
        elif sm and state == "ARMED":
            n = sm._armed_count
            nmax = Config.P3_TIMEOUT
            bar = self._progress(n, nmax)
            tbl.add_row("Trigger wait", f"{bar} {n}/{nmax}")
        else:
            tbl.add_row("Progress", "[dim]--[/dim]")

        # LAST FAIL — what killed the previous setup. Survives across resets
        # so the user always sees why the most recent attempt died.
        if sm and getattr(sm, "last_cancel_reason", ""):
            reason = sm.last_cancel_reason
            # Truncate for the panel; full text is in the events log.
            if len(reason) > 60:
                reason = reason[:57] + "..."
            tbl.add_row("Last fail",
                        f"[red]{reason}[/red]")

        title = "STRATEGY"
        if state in self._STATE_LABEL:
            _, _, hint = self._STATE_LABEL[state]
            if hint:
                title = f"STRATEGY   [dim]{hint}[/dim]"

        return Panel(tbl, title=Text.from_markup(title),
                     border_style="cyan", box=box.ROUNDED)

    @staticmethod
    def _progress(n, nmax, width=20):
        pct = min(1.0, max(0.0, n / nmax if nmax else 0))
        filled = int(pct * width)
        col = "red" if pct >= 0.85 else "yellow" if pct >= 0.5 else "green"
        bar = "#" * filled + "-" * (width - filled)
        return f"[{col}]{bar}[/{col}]"

    # ---- prices ----
    def _build_prices(self, p):
        spot = p.spot     if p else 0.0
        fut  = p.futures  if p else 0.0
        atm  = p.atm      if p else 0.0
        ce   = p.get_option_price(atm, "call") if p and atm > 0 else 0.0
        pe   = p.get_option_price(atm, "put")  if p and atm > 0 else 0.0

        def fmt(v, w=10, d=2):
            return f"{v:>{w},.{d}f}" if v > 0 else f"{'--':>{w}}"

        txt = (f"Spot     [bold]{fmt(spot)}[/bold]    "
               f"Futures  [bold]{fmt(fut)}[/bold]    "
               f"ATM [bold yellow]{fmt(atm, 7, 0)}[/bold yellow]\n\n"
               f"ATM CE [green]Rs{fmt(ce, 8)}[/green]        "
               f"ATM PE [red]Rs{fmt(pe, 8)}[/red]")
        return Panel(Text.from_markup(txt), title="LIVE PRICES",
                     border_style="green", box=box.ROUNDED)

    # ---- open trade ----
    def _build_trade(self, p, tr):
        if not (tr and tr.open_trade):
            return Panel("[dim]-- No active trade --[/dim]",
                         title="OPEN TRADE",
                         border_style="dim", box=box.ROUNDED)

        t = tr.open_trade
        right = "call" if t["direction"] == "CE" else "put"
        live = p.get_option_price(t["strike"], right) if p else 0.0
        if live > 0 and t["entry_opt"] > 0:
            pnl   = (live - t["entry_opt"]) * Config.LOT_SIZE * t["lots"]
            pnlpc = (live / t["entry_opt"] - 1.0) * 100.0
        else:
            pnl, pnlpc = 0.0, 0.0
        pnl_col = "green" if pnl >= 0 else "red"
        dir_col = "green" if t["direction"] == "CE" else "red"

        opt_sl  = t.get("opt_stop",   0.0)
        opt_tgt = t.get("opt_target", 0.0)

        # Distance-to-exit rendered in Rs for the option we actually hold.
        dist_sl  = (live - opt_sl)  if live > 0 else 0.0
        dist_tgt = (opt_tgt - live) if live > 0 else 0.0
        max_loss = t.get("max_loss", 0.0)

        txt = (f"[{dir_col}]NIFTY {t['strike']:.0f} {t['direction']}[/{dir_col}]   "
               f"[bold]{t['lots']}[/bold] lot(s) x {Config.LOT_SIZE}\n"
               f"Entry opt: Rs[bold]{t['entry_opt']:>8.2f}[/bold]   "
               f"Live opt:  Rs[bold]{live:>8.2f}[/bold]\n"
               f"[red]SL  Rs{opt_sl:>7.2f}[/red]  "
               f"([red]-Rs{dist_sl:.2f} to hit[/red])    "
               f"[green]Tgt Rs{opt_tgt:>7.2f}[/green]  "
               f"([green]+Rs{dist_tgt:.2f} to hit[/green])\n"
               f"Max loss: [red]Rs{max_loss:,.0f}[/red]     "
               f"PnL: [{pnl_col}][bold]Rs{pnl:+,.0f}[/bold] "
               f"({pnlpc:+.1f}%)[/{pnl_col}]")
        return Panel(Text.from_markup(txt), title="OPEN TRADE (risk on option)",
                     border_style="bold green", box=box.ROUNDED)

    # ---- phases & events ----
    def _build_events(self):
        with self._events_lock:
            evts = list(self._events)
        txt = "\n".join(evts) if evts else "[dim]--[/dim]"

        c = self._kind_counts
        # Setups = P0 events; kissed = ARMED events; entered = ENTRY events.
        # Failed-phase totals: cancelled (CXL) + timed-out (T/O).
        setups   = c["P0"]
        kissed   = c["ARMED"]
        entered  = c["ENTRY"]
        exited   = c["EXIT"]
        failed   = c["CXL"] + c["T/O"]
        # Title shows todayʼs totals so you can SEE how many setups died.
        title = (
            f"PHASES & EVENTS   "
            f"[yellow]P0:{setups}[/yellow]  "
            f"[magenta]ARMED:{kissed}[/magenta]  "
            f"[bold green]ENTRY:{entered}[/bold green]  "
            f"[bold cyan]EXIT:{exited}[/bold cyan]  "
            f"[red]CXL:{c['CXL']}[/red]  "
            f"[dim red]T/O:{c['T/O']}[/dim red]  "
            f"[bold]Failed:{failed}[/bold]"
        )
        return Panel(Text.from_markup(txt),
                     title=Text.from_markup(title),
                     border_style="blue", box=box.ROUNDED)

    # ---- footer (recent trades) ----
    def _build_footer(self, tr):
        trades = tr.trades if tr else []
        wins   = sum(1 for t in trades if t.get("pnl_cash", 0) > 0)
        losses = len(trades) - wins
        wr     = (wins / len(trades) * 100.0) if trades else 0.0
        total  = sum(t.get("pnl_cash", 0) for t in trades)
        tot_col = "green" if total >= 0 else "red"

        if not trades:
            return Panel(
                "[dim]-- No trades yet --[/dim]",
                title="RECENT TRADES   W:0 L:0",
                border_style="dim", box=box.ROUNDED,
            )

        rec = Table(expand=True, show_lines=False,
                    box=box.SIMPLE, padding=(0, 1))
        rec.add_column("", width=2)
        rec.add_column("#", width=3, style="dim")
        rec.add_column("Option", min_width=20)
        rec.add_column("Entry",  justify="right", width=9)
        rec.add_column("Exit",   justify="right", width=9)
        rec.add_column("Lots",   justify="right", width=4)
        rec.add_column("PnL",    justify="right", width=12)
        rec.add_column("Reason", width=10)
        rec.add_column("Time",   width=18)
        for t in reversed(trades[-8:]):
            pnl = t.get("pnl_cash", 0)
            col = "green" if pnl > 0 else "red"
            icon = "[green]W[/green]" if pnl > 0 else "[red]L[/red]"
            dir_col = "green" if t["direction"] == "CE" else "red"
            opt = f"[{dir_col}]NIFTY {t['strike']:.0f} {t['direction']}[/{dir_col}]"
            t_in  = t.get("entry_time", "")[11:19]
            t_out = t.get("exit_time",  "")[11:19]
            rec.add_row(
                icon, str(t["id"]), opt,
                f"{t.get('entry_opt', 0):.2f}",
                f"{t.get('exit_opt', 0):.2f}",
                str(t.get("lots", 0)),
                f"[{col}]Rs{pnl:+,.0f}[/{col}]",
                t.get("reason", "")[:10],
                f"{t_in} -> {t_out}",
            )
        title = (f"RECENT TRADES   W:{wins}  L:{losses}  "
                 f"WR:{wr:.0f}%   Total: [{tot_col}]Rs{total:+,.0f}[/{tot_col}]")
        return Panel(rec, title=Text.from_markup(title), border_style="blue")
