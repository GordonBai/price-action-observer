"""Deterministic, invented GOOGL tape for the two-plan Dashboard demonstration."""

from datetime import date, timedelta
from math import cos, sin

from pa_lens.timeframes import calendar

SYMBOL = "GOOGL"
SOURCE = "synthetic_googl_threads"
PRICE_BASIS = {"adjustment": "none", "version": "synthetic-googl-2026-11-27"}
SESSION = date(2026, 12, 4)

# Regular-session minute offsets and closes for the recorded trade plans:
# swing protection $95 on a completed 5m close, intraday invalidation below $99.
_FRIDAY_PATH = (
    (0, 101.25), (5, 101.00), (16, 101.66), (24, 101.31),
    (30, 102.20), (32, 102.25), (35, 98.80), (38, 98.60),
    (40, 97.00), (41, 93.10), (45, 93.50), (58, 95.20),
    (77, 94.93), (151, 97.62), (196, 96.48), (233, 98.40),
    (315, 99.15), (390, 100.50),
)
# November 27's early close supplies a short 4h tail rather than a full 4h bar.
_FIRST_BUCKET_LOWS = {
    "2026-11-24": 97.00, "2026-11-25": 98.00, "2026-11-30": 96.00,
    "2026-12-01": 99.00, "2026-12-02": 100.00,
}


def _friday_close(minute):
    for (start, left), (end, right) in zip(_FRIDAY_PATH, _FRIDAY_PATH[1:]):
        if minute <= end:
            t = (minute - start) / (end - start)
            wiggle = 0.13 * sin(minute * 0.73) * sin(t * 3.141592653589793)
            return round(left + (right - left) * t + wiggle, 2)
    raise ValueError("minute outside the demo session")


def minute_bars():
    """Yield canonical closed bars in increasing UTC time. All prices are invented."""
    schedule = calendar()
    for index, session in enumerate(schedule.sessions_in_range("2026-11-24", SESSION.isoformat())):
        opening = schedule.session_open(session).to_pydatetime()
        closing = schedule.session_close(session).to_pydatetime()
        length = int((closing - opening).total_seconds() / 60)
        day = session.date()
        first_low = _FIRST_BUCKET_LOWS.get(day.isoformat(), 100.75)
        previous = 101.25 if day == SESSION else 102.80
        for minute in range(1, length + 1):
            if day == SESSION:
                close = _friday_close(minute)
                open_price = 93.00 if minute == 41 else previous
            else:
                # Smooth valley for the early December confirmed swing low.
                depth = max(0, 1 - abs(minute - 120) / 100)
                close = round(103.5 - (103.5 - first_low - 0.12) * depth
                              + 0.14 * sin(minute / 7 + index) * (1 - depth), 2)
                if minute == length and day.isoformat() == "2026-12-03":
                    close = 103.00
                open_price = previous
            low = round(min(open_price, close) - 0.04, 2)
            if day == SESSION and minute == 39:
                low = 94.50
            elif day != SESSION and minute == 120:
                low = first_low
            high = round(max(open_price, close) + 0.06, 2)
            volume = 700 + int(200 * (1 + cos(minute / 9))) + (2200 if minute in (35, 41) else 0)
            yield dict(symbol=SYMBOL, source=SOURCE, timeframe="1",
                       time=(opening + timedelta(minutes=minute)).isoformat(),
                       open=open_price, high=high, low=low, close=close, volume=volume)
            previous = close
