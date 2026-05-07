#!/usr/bin/env python3
"""
EMA9 Simple -- Historical EMA bootstrap.

Breeze's WebSocket feed only delivers ticks from NOW, so a freshly started
9-EMA is cold-started and takes ~30 minutes to converge with the broker's
chart. We fix that by pulling the last N historical 1-minute futures bars,
grouping 3 consecutive 1-min bars into an IST-aligned 3-min candle, and
feeding each close into the EMA calculator before the live loop starts.

Breeze's v2 historical API only accepts: 1second, 1minute, 5minute,
30minute, 1day. So we must use 1-minute and re-bucket.
"""
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional

from settings import Config, IST
from engine import Candle, EMA9Calculator

log = logging.getLogger("ema9.history")


def _parse_breeze_datetime(s: str) -> Optional[datetime]:
    """
    Breeze returns datetimes as 'YYYY-MM-DD HH:MM:SS' in IST local time.
    (Sometimes ISO-8601 with trailing 'Z'.) Return tz-aware datetime in IST.
    """
    if not s:
        return None
    s = s.strip()
    # ISO form: '2026-04-20T09:15:00.000Z' -> IST
    if "T" in s:
        try:
            core = s.split(".")[0].rstrip("Z")
            dt = datetime.strptime(core, "%Y-%m-%dT%H:%M:%S")
            return dt.replace(tzinfo=timezone.utc).astimezone(IST)
        except ValueError:
            pass
    # Plain form: '2026-04-20 09:15:00' assumed IST local
    try:
        dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=IST)
    except ValueError:
        return None


def _group_into_3min(bars: List[Dict]) -> List[Candle]:
    """
    Group 1-min bars (dicts with open/high/low/close/datetime) into 3-min
    candles aligned on IST 3-minute boundaries (9:15, 9:18, 9:21, ...).
    Assumes bar.datetime is the OPEN time of the 1-min bar.
    """
    buckets: Dict[str, List[tuple]] = {}
    for b in bars:
        dt = _parse_breeze_datetime(b.get("datetime", ""))
        if dt is None:
            continue
        # Snap to 3-min bucket keyed by date + slot
        slot_min = (dt.hour * 60 + dt.minute) // 3 * 3
        key = f"{dt.year:04d}{dt.month:02d}{dt.day:02d}-{slot_min:04d}"
        buckets.setdefault(key, []).append((dt, b))

    out: List[Candle] = []
    for key in sorted(buckets.keys()):
        group = sorted(buckets[key], key=lambda x: x[0])
        bars_only = [b for _, b in group]
        try:
            o = float(bars_only[0]["open"])
            h = max(float(b["high"]) for b in bars_only)
            l = min(float(b["low"])  for b in bars_only)
            c = float(bars_only[-1]["close"])
        except (KeyError, ValueError, TypeError):
            continue
        ts = group[-1][0].timestamp()
        out.append(Candle(timestamp=ts, open=o, high=h, low=l, close=c))
    return out


def bootstrap_ema(breeze, ema_calc: EMA9Calculator,
                  futures_expiry_iso: str,
                  lookback_3min: int = 60) -> int:
    """
    Pre-seed `ema_calc` with up to `lookback_3min` historical 3-min candles.

    Args:
        breeze:              live BreezeConnect session
        ema_calc:            the EMA9Calculator instance to warm
        futures_expiry_iso:  futures expiry as '2026-04-28T06:00:00.000Z'
        lookback_3min:       how many 3-min candles to pre-feed (default 60,
                             i.e. 3 hours of history -- ~6x the seed window)

    Returns:
        Number of 3-min candles actually fed into the EMA.
    """
    now_ist = datetime.now(IST)
    # Enough 1-min bars to build `lookback_3min` 3-min candles, plus buffer
    # for weekends + holidays. 5 days covers a long weekend (Sat+Sun + Mon
    # holiday) and even a Tue holiday after that. Bandwidth is cheap.
    from_dt = now_ist - timedelta(days=5, minutes=lookback_3min * 3)
    to_dt   = now_ist

    def _to_utc_iso(d: datetime) -> str:
        return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # ── fetch: try NSE spot index first (what the live aggregator reads,
    # what the user's TradingView chart reads). Fall back to NFO futures
    # only if spot isn't available. ───────────────────────────────────
    def _fetch(exchange_code: str, product_type: str, expiry: str = "") -> list:
        kwargs = {
            "interval":      "1minute",
            "from_date":     _to_utc_iso(from_dt),
            "to_date":       _to_utc_iso(to_dt),
            "stock_code":    Config.STOCK_CODE,
            "exchange_code": exchange_code,
            "product_type":  product_type,
        }
        if expiry:
            kwargs["expiry_date"] = expiry
        try:
            r = breeze.get_historical_data_v2(**kwargs)
        except Exception as e:
            log.warning("Historical fetch (%s/%s) raised: %s",
                        exchange_code, product_type, e)
            return []
        if not isinstance(r, dict) or r.get("Status") != 200:
            log.warning("Historical (%s/%s) status=%s err=%s",
                        exchange_code, product_type,
                        r.get("Status") if isinstance(r, dict) else "?",
                        r.get("Error")  if isinstance(r, dict) else "?")
            return []
        return r.get("Success") or []

    bars = _fetch("NSE", "cash")
    source = "NSE spot"
    if not bars:
        log.info("Spot 1-min bars unavailable; falling back to futures")
        bars = _fetch("NFO", "futures", futures_expiry_iso)
        source = "NFO futures"
    if not bars:
        log.warning("Historical: 0 bars from either spot or futures")
        return 0
    log.info("Historical source: %s (%d 1-min bars)", source, len(bars))

    # --- DIAGNOSTIC: dump first 2 and last 2 raw 1-min bars so we can
    #     verify breeze's datetime convention (open-time vs close-time)
    #     and whether the ISO `Z` marker is actually UTC or IST. ---
    for label, sample in (("first", bars[:2]), ("last", bars[-2:])):
        for b in sample:
            raw_dt = b.get("datetime", "")
            parsed = _parse_breeze_datetime(raw_dt)
            log.info("HIST-%s raw_dt=%r parsed=%s O=%s H=%s L=%s C=%s",
                     label, raw_dt,
                     parsed.isoformat() if parsed else "None",
                     b.get("open"), b.get("high"),
                     b.get("low"),  b.get("close"))

    three_min = _group_into_3min(bars)
    if not three_min:
        log.warning("Historical: 1-min bars didn't group into 3-min (n=%d)",
                    len(bars))
        return 0

    # --- DIAGNOSTIC: dump first 2 and last 2 grouped 3-min candles so we
    #     can verify bucketing matches the broker's 3-min chart. ---
    def _ts_ist(c):
        from datetime import datetime
        return datetime.fromtimestamp(c.timestamp, IST).isoformat()
    for label, sample in (("first-grp", three_min[:2]),
                          ("last-grp",  three_min[-2:])):
        for c in sample:
            log.info("HIST-%s ts=%s O=%.2f H=%.2f L=%.2f C=%.2f",
                     label, _ts_ist(c), c.open, c.high, c.low, c.close)

    three_min = three_min[-lookback_3min:]
    for c in three_min:
        ema_calc.update(c)

    # Dump the last close fed + EMA, so the user can eyeball against chart.
    if three_min:
        last = three_min[-1]
        log.info("Bootstrap: fed %d 3-min candles (from %d 1-min bars) | "
                 "last close=%.2f @ %s | EMA=%.2f",
                 len(three_min), len(bars),
                 last.close, _ts_ist(last), ema_calc.ema or 0.0)
    else:
        log.info("Bootstrap: fed %d 3-min candles (from %d 1-min bars), "
                 "EMA=%.2f", len(three_min), len(bars), ema_calc.ema or 0.0)
    return len(three_min)
