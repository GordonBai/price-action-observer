"""Causal local indicators, not provider replicas or trade signals."""
from collections import deque
from datetime import datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo('America/New_York')


def _parse_ny(time_str):
    dt = datetime.fromisoformat(str(time_str).replace('Z', '+00:00'))
    return dt.astimezone(NY)


class LocalIndicators:
    def __init__(self, tick=0.01):
        self.tick = tick if tick and tick > 0 else 0.01
        self._stream = None
        self._prior_tod_buckets = {}
        self._current_tod_date = None
        self._current_tod_buckets = {}
        self._reset_segment_state()

    def _reset_segment_state(self):
        self.bars = 0
        self.ema = self.previous = self.gain = self.loss = None
        self.gains = self.losses = 0.0
        self.tr_sum = 0.0
        self.atr14 = None
        self.ema_history = deque(maxlen=6)
        self.volumes = deque(maxlen=20)
        self.highs = deque(maxlen=20)
        self.lows = deque(maxlen=20)
        self.atr_history = deque(maxlen=100)
        self._last_tod_rvol = None

    def reset_segment(self):
        """Reset segment-local indicators while preserving prior-session TOD buckets."""
        self._reset_segment_state()

    def _reset_all(self):
        self._prior_tod_buckets = {}
        self._current_tod_date = None
        self._current_tod_buckets = {}
        self._reset_segment_state()

    def _rvol_20(self):
        if self.bars < 20 or len(self.volumes) < 20:
            return None
        avg = sum(self.volumes) / len(self.volumes)
        if avg <= 0:
            return None
        return self.volumes[-1] / avg

    def _atr_percentile(self):
        if self.bars < 20 or self.atr14 is None or not self.atr_history:
            return None
        current = self.atr14
        tol = max(1e-12, 1e-9 * abs(current))
        n = len(self.atr_history)
        lt = sum(1 for v in self.atr_history if v < current - tol)
        eq = sum(1 for v in self.atr_history if abs(v - current) <= tol)
        return ((lt + 0.5 * eq) / n) * 100.0

    def update(self, bar):
        stream = (bar.symbol, bar.timeframe, bar.source)
        if self._stream is not None and stream != self._stream:
            self._reset_all()
        self._stream = stream

        close = bar.close
        self.bars += 1
        self.ema = close if self.ema is None else self.ema + 2 / 21 * (close - self.ema)
        self.ema_history.append(self.ema)

        tr = bar.high - bar.low
        if self.previous is not None:
            tr = max(tr, abs(bar.high - self.previous), abs(bar.low - self.previous))
            delta = close - self.previous
            gain, loss = max(delta, 0), max(-delta, 0)
            if self.bars <= 15:
                self.gains += gain
                self.losses += loss
                if self.bars == 15:
                    self.gain, self.loss = self.gains / 14, self.losses / 14
            else:
                self.gain = (13 * self.gain + gain) / 14
                self.loss = (13 * self.loss + loss) / 14

        if self.bars <= 14:
            self.tr_sum += tr
            if self.bars == 14:
                self.atr14 = self.tr_sum / 14
        else:
            self.atr14 = (13 * self.atr14 + tr) / 14

        if self.atr14 is not None:
            self.atr_history.append(self.atr14)

        self.volumes.append(bar.volume)
        self.highs.append(bar.high)
        self.lows.append(bar.low)
        self.previous = close

        ny_dt = _parse_ny(bar.time)
        ny_date = ny_dt.date().isoformat()
        minute_bucket = ny_dt.hour * 60 + ny_dt.minute
        if self._current_tod_date is not None and ny_date != self._current_tod_date:
            for bucket, vols in self._current_tod_buckets.items():
                hist = self._prior_tod_buckets.setdefault(bucket, deque(maxlen=20))
                hist.append(sum(vols) / len(vols))
            self._current_tod_buckets = {}
        self._current_tod_date = ny_date

        rvol_20 = self._rvol_20()
        prior = self._prior_tod_buckets.get(minute_bucket)
        if prior:
            prior_mean = sum(prior) / len(prior)
            self._last_tod_rvol = (bar.volume / prior_mean) if prior_mean > 0 else rvol_20
        else:
            self._last_tod_rvol = rvol_20

        self._current_tod_buckets.setdefault(minute_bucket, []).append(bar.volume)

    def snapshot(self):
        rsi = None
        if self.gain is not None:
            total = self.gain + self.loss
            rsi = 100 * self.gain / total if total else 50.0

        ema20_slope_atr = None
        if self.bars >= 20 and self.atr14 is not None and len(self.ema_history) == 6:
            ema20_slope_atr = (self.ema - self.ema_history[0]) / max(self.atr14, self.tick)

        rvol_20 = self._rvol_20()
        tod_rvol = self._last_tod_rvol if self.bars >= 1 else None

        atr_percentile = self._atr_percentile()
        volatility_regime = None
        if atr_percentile is not None:
            if atr_percentile < 20.0:
                volatility_regime = 'COMPRESSED'
            elif atr_percentile >= 90.0:
                volatility_regime = 'HIGH_VOLATILITY'
            else:
                volatility_regime = 'NORMAL'

        range_location_pct = None
        if self.bars >= 1 and self.previous is not None:
            hi20 = max(self.highs)
            lo20 = min(self.lows)
            span20 = hi20 - lo20
            if span20 > 0:
                range_location_pct = max(0.0, min(1.0, (self.previous - lo20) / span20))
            else:
                range_location_pct = 0.5

        return {
            "origin": "local_closed_bar_calculation",
            "bars": self.bars,
            "ema20": {"value": self.ema, "ready": self.bars >= 20, "seed": "first_close", "warmup_bars": 20},
            "rsi14": {"value": rsi, "ready": self.bars >= 15, "seed": "mean_first_14_deltas_then_wilder", "warmup_bars": 15, "flat_value": 50},
            "atr14_wilder": {"value": self.atr14, "ready": self.bars >= 14, "seed": "mean_first_14_tr_then_wilder", "warmup_bars": 14},
            "ema20_slope_atr": ema20_slope_atr,
            "rvol_20": rvol_20,
            "tod_rvol": tod_rvol,
            "atr_percentile": atr_percentile,
            "volatility_regime": volatility_regime,
            "range_location_pct": range_location_pct,
        }
