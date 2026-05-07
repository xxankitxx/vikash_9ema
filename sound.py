#!/usr/bin/env python3
"""
EMA9 Simple — Audio alerts.

Four distinct sound signatures so the user can identify the event by ear:

    armed   : two-tone rising   (600 Hz -> 900 Hz)  — "setup is loaded"
    entry   : three-tone rising (700 -> 1000 -> 1300 Hz) — "money is in"
    win     : cheerful chord    (880 Hz + 1320 Hz sweep) — "target hit"
    loss    : single low thud   (260 Hz long)            — "SL hit"

Uses the stdlib `winsound` module only — no pygame, no mp3 files, no extra deps.
Runs the beep on a background thread so the trading loop is never blocked.
Safe no-op on non-Windows platforms (returns silently).
"""
from __future__ import annotations
import threading
import logging

log = logging.getLogger("ema9.sound")

try:
    import winsound  # stdlib, Windows only
    _HAS_WINSOUND = True
except ImportError:
    _HAS_WINSOUND = False


# Per-event signatures: list of (freq_hz, duration_ms) tuples played in order.
_SIGNATURES = {
    "armed": [(600, 120), (900, 180)],
    "entry": [(700, 120), (1000, 120), (1300, 200)],
    "win":   [(880, 140), (1174, 140), (1320, 220)],
    "loss":  [(260, 550)],
}


def _play_sequence(seq):
    if not _HAS_WINSOUND:
        return
    try:
        for freq, ms in seq:
            winsound.Beep(int(freq), int(ms))
    except Exception as e:           # ignore transient audio-stack errors
        log.debug("winsound.Beep failed: %s", e)


def play(kind: str) -> None:
    """
    Fire-and-forget. `kind` is one of: 'armed', 'entry', 'win', 'loss'.
    Unknown kinds are silently ignored.
    """
    seq = _SIGNATURES.get(kind)
    if seq is None:
        return
    threading.Thread(target=_play_sequence, args=(seq,),
                     daemon=True, name=f"sound-{kind}").start()


def available() -> bool:
    """True if audio is reachable on this platform."""
    return _HAS_WINSOUND


def describe() -> str:
    """Human-readable summary of what each sound means — for UI."""
    return (
        "armed=2-tone rising   "
        "entry=3-tone rising   "
        "win=3-tone cheerful   "
        "loss=1-tone low thud"
    )
