"""Human projection of current read-only polling, not another signal engine."""
from collections import deque
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import os
import re
import shutil
import threading
import unicodedata
from zoneinfo import ZoneInfo

from .context_summary import _setup_levels
from .core import parse_time
from .timeframes import is_daily_fresh

_SEEN_LIMIT = 4096
_NEW_YORK = ZoneInfo("America/New_York")


def _ny(value):
    return parse_time(value).astimezone(_NEW_YORK).strftime("%Y-%m-%d %H:%M:%S %Z")


def _period(value):
    return value + "m" if value.isdigit() else value


_AVAILABLE = "AVAILABLE_SOURCE_UNKNOWN"
_NATIVE_QUALITY_NOTICE = "Warmup/source quality unknown"
_NATIVE_LABELS = (("ema20", "EMA20"), ("vwap", "VWAP"), ("atr14", "ATR14"),
                  ("rsi14", "RSI14"), ("pivot_points", "Pivot"), ("macd", "MACD"))
_LEVEL_LABELS = (("neckline", "Neckline"), ("trigger", "Trig"), ("stop", "Stop"),
                 ("target", "MM"), ("confirmation_level", "Confirm"))
_QUALITY_LABELS = {"ELIGIBLE_OBSERVATIONS": "Closed bars eligible",
                   "READY_FOR_RESEARCH": "Ready for research", "WARMUP": "Warming up"}


def _display_number(value, *, signed=False, fixed=True):
    """Limit display precision while preserving small nonzero magnitudes."""
    number = Decimal(str(value)) or Decimal(0)
    sign = "+" if signed else ""
    magnitude = number.adjusted()
    if not -4 <= magnitude < 7:
        return format(number, f"{sign}.2e")
    places = 2 - magnitude if magnitude < -2 else 2
    value = format(number, f"{sign}.{places}f")
    return value if fixed else value.rstrip("0").rstrip(".")


def _quality_age(symbol, freshness, seconds):
    seconds = round(seconds)
    hours, minutes = divmod(abs(seconds) // 60, 60)
    remainder = f"{abs(seconds) % 60}s"
    elapsed = f"{hours}h {minutes:02d}m {remainder}" if hours else f"{minutes}m {remainder}" if minutes else remainder
    return f"{symbol}  {freshness} · age {'-' if seconds < 0 else ''}{elapsed}"


def _native_value(key, row, *, compact):
    values = row.get("values", {})
    number = _display_number if compact else str
    if key == "pivot_points":
        return f"P {number(values['pivot'])} / R1 {number(values['r1'])} / S1 {number(values['s1'])}"
    if key == "macd":
        delta = row.get("histogram_delta")
        if compact:
            main = f"{number(values['macd'])}  Sig {number(values['signal'])}"
            hist = f"Hist  {number(values['histogram'])}"
            if delta is not None:
                hist += f"  Delta {_display_number(delta, signed=True)}"
            return f"{main}\n{hist}"
        value = f"{values['macd']} / Sig {values['signal']} / Hist {values['histogram']}"
        return value if delta is None else f"{value} / Delta {delta}"
    value = number(row["value"])
    relation = row.get("relation")
    if relation:
        rel = {"above": "↑", "below": "↓", "equal": "="}.get(relation, relation)
        value += f" {rel}" if compact and key == "ema20" else f" | close {relation}"
    if key == "ema20" and row.get("distance") is not None:
        distance = row["distance"]
        value += f" {_display_number(distance, signed=True) if compact else format(float(distance), '+.8g')}"
        if row.get("atr_multiple") is not None:
            multiple = row["atr_multiple"]
            value += (f" ({_display_number(multiple, signed=True)} ATR)" if compact
                      else f" ({float(multiple):+.2f} ATR)")
    return value


def _native_rows(context, *, compact=False):
    rows = []
    for key, label in _NATIVE_LABELS:
        if key not in context:
            continue
        entry = context[key]
        if entry.get("status") == _AVAILABLE:
            rows.append((label, _native_value(key, entry, compact=compact), entry["effective_at"], None))
        else:
            rows.append((label, entry.get("status", "UNAVAILABLE"), None, entry.get("reason")))
    return rows


def _native_lines(context, *, daily=False):
    status = context.get("status", "UNAVAILABLE")
    if status == "NOT_REQUESTED":
        return ["  Native context: NOT REQUESTED"]
    lines = [f"  Native context: {status} (warmup/source quality unknown)"]
    if context.get("reason"):
        lines.append(f"    {context['reason']}")
    for label, value, timestamp, reason in _native_rows(context):
        if timestamp:
            timing = "available at" if daily else "effective"
            lines.append(f"    {label} {value} | {timing} {_ny(timestamp)}")
        else:
            lines.append(f"    {label}: {value}" + (f" | {reason}" if reason else ""))
    return lines


def _level_text(levels, *, compact=False):
    return " · ".join(
        f"{label} {_display_number(levels[key], fixed=False) if compact else format(levels[key], '.8g')}"
        for key, label in _LEVEL_LABELS if key in levels
    )


def _setup_brief_note(setup, *, compact=False):
    parts = []
    if compact:
        if setup.get("planned_rr") is not None:
            rr_str = f"R:R {setup['planned_rr']:.2f}"
            if setup.get("current_close_rr") is not None:
                rr_str += f" (c{setup['current_close_rr']:.2f})"
            if setup.get("breakout_bar_rr") is not None:
                rr_str += f" bb{setup['breakout_bar_rr']:.2f}"
            parts.append(rr_str)
        elif setup.get("early_rr") is not None:
            parts.append(f"Early R:R {setup['early_rr']:.2f}")
        if setup.get("path_blocked") and setup.get("blocking_levels"):
            b0 = setup["blocking_levels"][0]
            hr = setup.get("headroom_r")
            hr_s = f" {hr:.2f}R" if hr is not None else ""
            parts.append(f"PATH BLOCKED {b0['label']} {_display_number(b0['price'], fixed=False)}{hr_s}")
        qf = setup.get("quote_feasibility")
        if qf and qf.get("cost_warning"):
            parts.append(f"COST WARNING ({qf['spread_bps']:.1f}bps)")
    else:
        rr_items = [
            f"{lbl}={setup[key]:.2f}"
            for lbl, key in (("planned", "planned_rr"), ("close", "current_close_rr"),
                             ("early", "early_rr"), ("bb", "breakout_bar_rr"))
            if setup.get(key) is not None
        ]
        if rr_items:
            parts.append("R:R " + " ".join(rr_items))
        if setup.get("rr_warning"):
            parts.append(str(setup["rr_warning"]))
        if setup.get("path_blocked") and setup.get("blocking_levels"):
            b0 = setup["blocking_levels"][0]
            hr = setup.get("headroom_r")
            hr_s = f", {hr:.2f}R" if hr is not None else ""
            parts.append(f"PATH BLOCKED ({b0['label']} {b0['price']:.8g}{hr_s})")
        qf = setup.get("quote_feasibility")
        if qf:
            q_s = f"spread={qf['spread_bps']:.1f}bps"
            if qf.get("cost_warning"):
                q_s += " COST WARNING"
            parts.append(q_s)
    return " | ".join(parts)


def _bar_freshness(close, now, limit, daily):
    age = (now - close).total_seconds()
    if age < -5:
        return "FUTURE"
    if daily:
        try:
            return "RECENT" if is_daily_fresh(close, now) else "STALE"
        except ValueError:
            # Match the journal fallback for legacy non-session daily inputs.
            pass
    return "STALE" if age > limit else "RECENT"


class TerminalMonitor:
    """Keep a per-session baseline plus a bounded set of presented event IDs."""

    def __init__(self, symbols):
        self.symbols = tuple(symbols)
        self.last_close = {}
        self.seen = set()
        self.seen_order = deque()
        self.round = 0

    def _record_id(self, event_id):
        if event_id in self.seen:
            return False
        self.seen.add(event_id)
        self.seen_order.append(event_id)
        if len(self.seen_order) > _SEEN_LIMIT:
            self.seen.remove(self.seen_order.popleft())
        return True

    def render(self, snapshot, receipts, *, now, source, fixed_end=False, native_enabled=True):
        """Render a human-readable text snapshot."""
        return self.view(snapshot, receipts, now=now, source=source, fixed_end=fixed_end,
                         native_enabled=native_enabled)["text"]

    def view(self, snapshot, receipts, *, now, source, fixed_end=False, native_enabled=True):
        """Project detached journal state once for either layout."""
        self.round += 1
        line = (f"[{_ny(now)}] Robinhood read-only monitor | poll {self.round} | "
                f"{source} | research only")
        lines = [line + (" | FIXED END (not following live)" if fixed_end else "")]
        panels = {key: [] for key in ("MARKET", "NATIVE INDICATORS", "PRICE ACTION", "DATA QUALITY")}
        streams = {s["symbol"]: s for s in snapshot["streams"] if s["source"] == source}
        acquisitions = {s: (r, len(symbols)) for symbols, r in receipts for s in symbols}
        transport_errors = {entry["symbol"] for entry in snapshot.get("transport", ())
                            if entry["source"] == source and entry.get("status") == "error"}
        risk = dict.fromkeys(("QUARANTINE", "ERROR", "UNKNOWN", "STALE"), 0)
        receipt_ids = {result.get("acquisition_id") for _, result in receipts} - {None}
        recorded_receipts = [parse_time(item["received_at"]) for item in snapshot.get("acquisitions", ())
                             if item["id"] in receipt_ids and item["source"] == source]
        clock_slots = []
        primary_native_end = None
        for symbol in self.symbols:
            stream = streams.get(symbol)
            result, batch_size = acquisitions.get(symbol, ({}, 0))
            acquisition = result.get("status", "NO_RECEIPT")
            if symbol in result.get("quality", {}).get("no_usable_symbols", []):
                acquisition = "NO_USABLE_BARS"
            omitted_by_symbol = result.get("omitted_emitted_by_symbol")
            omitted = (omitted_by_symbol.get(symbol, 0) if omitted_by_symbol is not None
                       else result.get("quality", {}).get("omitted_emitted", 0) if batch_size == 1 else 0)
            stream_quality = stream.get("data_quality", {}) if stream else {}
            stream_flags = {stream_quality.get("status"), stream_quality.get("acquisition_status"),
                            stream.get("readiness") if stream else None, acquisition}
            risk["QUARANTINE"] += int(bool(stream_quality.get("quarantined_count"))
                                      or "DATA_REVIEW_REQUIRED" in stream_flags)
            risk["ERROR"] += int(symbol in transport_errors
                                 or any(flag and "ERROR" in flag for flag in stream_flags))
            risk["UNKNOWN"] += int(source.endswith(":accept_unknown")
                                   or "DATA_QUALITY_UNKNOWN" in stream_flags)
            risk["STALE"] += int(bool(stream) and stream.get("freshness") in ("STALE", "FUTURE"))
            ingested, repeats = result.get("ingested"), result.get("duplicates")
            summary = f" | batch accepted={ingested}, unchanged={repeats}" if isinstance(ingested, int) else ""
            lines.append(f"{symbol} | acquisition={acquisition}{summary}")
            if not stream or not stream["bars"]:
                lines.append("  No accepted closed bar. No new key PA event.")
                panels["MARKET"].append(f"{symbol}  No accepted closed bar")
                panels["NATIVE INDICATORS"].append(f"{symbol}  No bar to match")
                panels["PRICE ACTION"].append(f"{symbol}  No new key PA event")
                panels["DATA QUALITY"].extend((symbol, f"Acquisition: {acquisition}"))
                continue
            last = stream["bars"][-1]
            close = parse_time(last["time"])
            previous = self.last_close.get(symbol)
            if previous is None or close > previous:
                self.last_close[symbol] = close
            quality = stream["data_quality"]
            freshness = stream["freshness"]
            counts = quality.get("quarantined_count", 0)
            flags = [value for value in (quality.get("status"), quality.get("acquisition_status"))
                     if value and value != "NO_QUARANTINED_OBSERVATIONS"]
            if source.endswith(":accept_unknown") and "DATA_QUALITY_UNKNOWN" not in flags:
                flags.append("DATA_QUALITY_UNKNOWN")
            daily = stream["timeframe"] == "D"
            bar_label = "daily bar available at" if daily else f"{_period(stream['timeframe'])} closed bar"
            market_label = "Daily bar available at" if daily else f"{_period(stream['timeframe'])} CLOSED"
            lines.append(f"  Latest journaled {bar_label} {_ny(close)} "
                         f"| O={last['open']} H={last['high']} L={last['low']} C={last['close']} V={last['volume']}")
            status = f"  {freshness} | age={stream['age_seconds']:.0f}s | {stream['readiness']}"
            market = panels["MARKET"]
            market_row = len(market) + 1
            retained = acquisition in ("NO_RECEIPT", "NO_USABLE_BARS")
            open_, high, low, latest = (_display_number(last[key]) for key in ("open", "high", "low", "close"))
            price_width = max(len(open_), len(high), len(low), len(latest))
            volume = format(Decimal(str(last["volume"])), ",f") if last["volume"] is not None else "—"
            market.extend((f"{symbol}  {market_label}", f"{_ny(close)}  |  {freshness}",
                           f"Close {latest:>{price_width}}"))
            if retained:
                market.append("Retained from journal")
            market.extend((f"Open  {open_:>{price_width}}  High {high:>{price_width}}",
                           f"Low   {low:>{price_width}}  Vol  {volume:>{price_width}}"))
            if flags:
                status += " | " + " / ".join(dict.fromkeys(flags))
            rtt_ms = stream.get("transport_rtt_ms")
            if rtt_ms is None:
                rtt_ms = result.get("transport_rtt_ms")
            if rtt_ms is not None:
                status += f" | rtt={rtt_ms:.1f}ms"
            lines.append(status)
            qt = stream.get("quote_telemetry")
            if qt is None and isinstance(result.get("quote_spread_telemetry"), dict):
                qt = result["quote_spread_telemetry"].get(symbol)
            if qt:
                lines.append(
                    f"  Quote: Bid {qt['bid']} Ask {qt['ask']} Spread {qt['spread']} ({qt['spread_bps']:.1f}bps)"
                )
            quality_row = len(panels["DATA QUALITY"])
            quality_panel = panels["DATA QUALITY"]
            quality_panel.append(_quality_age(symbol, freshness, stream["age_seconds"]))
            if counts:
                quality_panel.append(f"QUARANTINE: {counts} revision/late rows")
            quality_panel.extend(_QUALITY_LABELS.get(flag, flag) for flag in dict.fromkeys(flags or [acquisition]))
            if flags and acquisition not in flags:
                quality_panel.append(f"Acquisition: {_QUALITY_LABELS.get(acquisition, acquisition)}")
            readiness_row = None
            if stream["readiness"] not in (*flags, freshness, acquisition):
                if stream["readiness"] in ("READY_FOR_RESEARCH", "WARMUP"):
                    readiness_row = len(quality_panel)
                quality_panel.append(_QUALITY_LABELS.get(stream["readiness"], stream["readiness"]))
            if rtt_ms is not None:
                quality_panel.append(f"RTT {rtt_ms:.1f}ms")
            if counts:
                lines.append(f"  QUARANTINE: {counts} known revision/late arrival record(s); "
                             "first-received OHLC retained, PA judgments not refreshed.")
            if retained:
                lines.append("  Latest bar is retained from the journal, not confirmed by this poll.")
            elif ingested == 0 and isinstance(repeats, int):
                market.append("No newly accepted bar this poll")
            if qt:
                market.append(
                    f"Bid {_display_number(qt['bid'])} Ask {_display_number(qt['ask'])} ({qt['spread_bps']:.1f}bps)"
                )
            if omitted:
                lines.append("  Interp marker: omitted by provider")
                quality_panel.append("Interp marker: omitted by provider")
            summary = stream.get("summary", {})
            regime = summary.get("regime", {})
            context = regime.get("context", stream["state"].get("context", "unavailable"))
            efficiency = regime.get("efficiency_20")
            efficiency_text = f"20B eff {efficiency:.2f}" if efficiency is not None else ""
            native_atr = regime.get("atr_origin") == "robinhood_native_atr14"
            engine_atr = regime.get("engine_atr") if native_atr else regime.get("reference_atr")
            local = f"Engine ATR15 {engine_atr:.8g}" if engine_atr is not None else ""
            atr = regime.get("reference_atr")
            use_native_atr = native_enabled and native_atr and atr is not None
            reference = f"Native ATR14 {atr:.8g}" if use_native_atr else local
            context_detail = " | ".join(filter(None, (efficiency_text, reference)))
            detail = f" | {context_detail}" if context_detail else ""
            lines.append(f"  PA context: {context}{detail} (first-received bars; research only)")
            htf = summary.get("htf_alignment")
            if htf:
                lines.append(
                    f"  HTF ({htf.get('htf_timeframe')} {htf.get('htf_source', '')}): "
                    f"{htf.get('htf_context')} | EMA20 {htf.get('htf_ema20_relation')} | "
                    f"{htf.get('alignment')} ({htf.get('htf_freshness')}/{htf.get('htf_readiness')})"
                )
            brief = summary.get("decision_brief")
            if brief:
                mc = brief.get("market_cycle_read", {})
                brief_parts = [str(brief.get("stance")), str(brief.get("order_environment"))]
                if mc.get("range_location_pct") is not None:
                    brief_parts.append(f"loc={mc['range_location_pct']:.0%}")
                if mc.get("volatility_regime"):
                    brief_parts.append(f"vol={mc['volatility_regime']}")
                if mc.get("rvol_20") is not None:
                    brief_parts.append(f"rvol20={mc['rvol_20']:.2f}")
                if mc.get("overnight_gap_atr") is not None:
                    brief_parts.append(f"gap={mc['overnight_gap_atr']:+.2f}ATR")
                lines.append("  Decision Brief: " + " | ".join(brief_parts))
                for item in brief.get("pro_reasons", ())[:3]:
                    lines.append(f"    Pro: {item}")
                for item in brief.get("con_reasons", ())[:3]:
                    lines.append(f"    Con: {item}")
                for item in brief.get("invalidation_playbook", ())[:2]:
                    lines.append(f"    Invalidation: {item}")
            pa = panels["PRICE ACTION"]
            pa.append(f"{symbol}  {context.replace('_', ' ').capitalize()}")
            display_eff = f"20B eff {_display_number(efficiency)}" if efficiency is not None else ""
            display_local = f"Engine ATR15 {_display_number(engine_atr)}" if engine_atr is not None else ""
            display_atr = f"Native ATR14 {_display_number(atr)}" if use_native_atr else display_local
            display_detail = " | ".join(filter(None, (display_eff, display_atr)))
            stale_detail = " | ".join(filter(None, (display_eff, display_local)))
            native = stream.get("native_interpretation", {})
            native_rows = []
            native_header = None
            if native_enabled:
                lines.extend(_native_lines(native, daily=daily))
                panel = panels["NATIVE INDICATORS"]
                native_status = native.get("status", "UNAVAILABLE")
                native_header = len(panel)
                panel.append(f"{symbol} {_NATIVE_QUALITY_NOTICE if native_status == _AVAILABLE else native_status}")
                if native_status != _AVAILABLE:
                    panel.append(_NATIVE_QUALITY_NOTICE)
                rows = _native_rows({"ema20": {}, "rsi14": {}, **native}, compact=True)
                timing = "Available:" if daily else "Effective"
                effective_at = dict.fromkeys(timestamp for _, _, timestamp, _ in rows if timestamp)
                panel.extend(f"{timing} {_ny(timestamp)}" for timestamp in effective_at)
                for index, (label, value, timestamp, _) in enumerate(rows):
                    if (label == "RSI14" and timestamp and index and rows[index - 1][0] == "ATR14"
                            and rows[index - 1][2] == timestamp):
                        panel[-1] += f"  {label} {value}"
                        native_rows[-1] = (len(panel) - 1, "ATR14 / RSI14")
                    elif timestamp:
                        main, _, continuation = value.partition("\n")
                        native_rows.append((len(panel), label))
                        panel.append(f"{label:<5} {main}")
                        if continuation:
                            native_rows.append((len(panel), ""))
                            panel.append(continuation)
                    else:
                        panel.append(f"{label:<5} {value}")
                if primary_native_end is None and native_rows:
                    primary_native_end = len(panel)
                reasons = list(dict.fromkeys(r for r in (
                    native.get("reason"), *(row[3] for row in rows)) if r))
                panel.extend(reasons[:2])
            else:
                lines.append("  Native context: NOT REQUESTED; no local fallback.")
                panels["NATIVE INDICATORS"].append(f"{symbol}  NOT REQUESTED | no fallback")

            seconds = int(stream["timeframe"]) * 60 if stream["timeframe"].isdigit() else 86400
            max_age = max(120, 2 * seconds)
            setups = summary.get("active_structures", {}).get("live_setups", ())[:3]
            setup_lines = [(f"Active: {setup['family']} / {setup['status']}", setup.get("levels", {}))
                           for setup in setups]
            key_levels = {level["label"]: level["price"] for level in summary.get("key_levels", ())}
            prior_labels = ("PrevDayHi", "PrevDayLo") if daily else ("PDH", "PDL")
            if not any(label in key_levels for label in prior_labels):
                prior_labels = ("20B Hi", "20B Lo")
            levels = " · ".join(f"{label} {key_levels[label]:.8g}"
                                for label in ("SwHi", "SwLo", *prior_labels) if label in key_levels)

            current = []
            held = 0
            held_reason = ("quarantine" if counts else "fixed end" if fixed_end else
                           "stale/future bar" if freshness != "RECENT" else
                           "no usable acquisition" if acquisition in ("NO_RECEIPT", "NO_USABLE_BARS") else None)
            groups = stream["display"]["groups"]
            if previous is None:
                lines.append("  BASELINE: history loaded; no historical PA events announced as new.")
            else:
                for group in groups:
                    for event in group["events"]:
                        timestamp = parse_time(event["observed_at"])
                        if not previous < timestamp <= close or not self._record_id(event["id"]):
                            continue
                        if (held_reason or timestamp > now or (daily and timestamp != close)
                                or _bar_freshness(timestamp, now, max_age, daily) != "RECENT"):
                            held += 1
                            continue
                        current.append(event)
                if not current:
                    lines.append("  No new key PA event (display filter applied).")

            event_warning = " [DATA_QUALITY_UNKNOWN; exploratory]" if "DATA_QUALITY_UNKNOWN" in flags else ""
            tag = " [UNKNOWN]" if event_warning else ""
            for event in current:
                lines.append(f"  NEW PA{event_warning} {_ny(event['observed_at'])} | "
                             f"{event['family']} / {event['status']} / {event.get('direction', 'neutral')} "
                             f"| id={event['id']}")
                coords = _level_text(_setup_levels(event))
                if coords:
                    lines.append(f"    {coords}")
                if event.get("explanation"):
                    lines.append(f"    {event['explanation']}")

            recent = current[-1] if current else next(
                (group["events"][-1] for group in reversed(groups) if group["events"]), None)
            context_tail = []
            if recent:
                recent_levels = _setup_levels(recent)
                coords = _level_text(recent_levels)
                observed_at = _ny(recent["observed_at"])
                description = f"{recent['family']} / {recent['status']}"
                if current:
                    pa.append(f"NEW PA{tag} · {recent['family'].replace('_', ' ')} {recent['status']}")
                    context_tail.append(f"{recent.get('direction', 'neutral')} · {observed_at}")
                else:
                    pa.extend(("HISTORY · not new", description.replace("_", " ")))
                    lines.append(f"  HISTORY (not new) {observed_at} | {description}")
                    context_tail.append(observed_at)
                    if coords:
                        lines.append(f"    {coords}")
                    if recent.get("explanation"):
                        lines.append(f"    {recent['explanation']}")
                if coords:
                    pa.append(_level_text(recent_levels, compact=True))
                if recent.get("explanation"):
                    context_tail.append(recent["explanation"])
            else:
                pa.append("BASELINE · no new announcements" if previous is None else "No new key PA event")

            if levels:
                lines.append(f"  Levels: {levels}")
                parts = ["  ".join(f"{label} {_display_number(key_levels[label], fixed=False)}"
                                   for label in labels if label in key_levels)
                         for labels in (("SwHi", "SwLo"), prior_labels)]
                formatted = [part for part in parts if part]
                formatted[0] = f"Levels: {formatted[0]}"
                pa.extend(formatted)
            pa.extend(description.replace("_", " ") for description, _ in setup_lines)
            atr_clock = (len(pa), stale_detail) if use_native_atr else None
            if display_detail:
                pa.append(display_detail)
            if held:
                reason = held_reason or "older catch-up"
                lines.append(f"  Not announced as current: {held} display-filtered event(s) "
                             f"({reason}); journal evidence retained.")
                pa.append(f"Held {held} · {reason}")
            if brief:
                pa.append(f"Brief: {brief.get('stance')} | {brief.get('order_environment')}")
                if htf:
                    pa.append(f"HTF {htf.get('htf_timeframe')}: {htf.get('htf_context')} · {htf.get('alignment')}")
                for setup in setups:
                    note = _setup_brief_note(setup, compact=True)
                    if note:
                        pa.append(note)
                if brief.get("pro_reasons"):
                    pa.append(f"Pro: {brief['pro_reasons'][0]}")
                if brief.get("con_reasons"):
                    pa.append(f"Con: {brief['con_reasons'][0]}")
            pa.extend(context_tail)
            for event in reversed(current[:-1]):
                coords = _level_text(_setup_levels(event), compact=True)
                pa.append(f"NEW PA{tag} · {event['family'].replace('_', ' ')} {event['status']}")
                if coords:
                    pa.append(coords)
                if event.get("explanation"):
                    pa.append(event["explanation"])
            for setup, (description, setup_levels) in zip(setups, setup_lines):
                coords = _level_text(setup_levels)
                note = _setup_brief_note(setup, compact=False)
                tail = " | ".join(filter(None, (coords, note)))
                lines.append(f"  {description}" + (f" | {tail}" if tail else ""))
                if coords:
                    pa.append(_level_text(setup_levels, compact=True))
            clock_slots.append((symbol, close, max_age, daily, market_row,
                                quality_row, readiness_row if not counts else None,
                                native_header, tuple(native_rows), atr_clock))
        return {"text": "\n".join(lines), "panels": panels, "round": self.round,
                "timestamp": parse_time(now).isoformat(), "source": source, "fixed_end": fixed_end,
                "risk": risk, "symbol_count": len(self.symbols), "clock_slots": tuple(clock_slots),
                "primary_native_end": primary_native_end,
                "receipt": max(recorded_receipts, default=None)}


def terminal_output(requested, stream):
    """Use control sequences only on a capable terminal."""
    if requested in ("jsonl", "text"):
        return requested
    tty = stream.isatty()
    if requested == "tui":
        return "tui" if tty and os.environ.get("TERM", "") not in ("", "dumb") else "text"
    return "text" if tty else "jsonl"


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def visible_width(value):
    return sum(_char_width(char) for char in _ANSI.sub("", value))


def _char_width(char):
    if unicodedata.combining(char) or unicodedata.category(char) in ("Cf", "Cc"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("F", "W") else 1


def _take(value, limit):
    used = 0
    for index, char in enumerate(value):
        used += _char_width(char)
        if used > limit:
            return value[:index], value[index:]
    return value, ""


def _wrap(value, limit):
    value = "".join(c if unicodedata.category(c) != "Cc" else " " for c in _ANSI.sub("", value))
    while value:
        line, remaining = _take(value, limit)
        if remaining:
            prefix, start, aside = line.rpartition(" (")
            if start and ")" not in aside and visible_width(prefix) >= limit // 2:
                # Keep a parenthesized unit such as "(-1.35 ATR)" together.
                line, remaining = prefix, start + aside + remaining
            elif not remaining.startswith(" ") and " " in line:
                prefix, tail = line.rsplit(" ", 1)
                if visible_width(prefix) >= limit // 2:
                    line, remaining = prefix, tail + remaining
        yield line.rstrip()
        value = remaining.lstrip()


def _panel(title, contents, width, height, *, color):
    def paint(text, code):
        return f"\x1b[{code}m{text}\x1b[0m" if color else text

    inside = width - 4
    label = _take(title, width - 5)[0]
    body = [line for text in contents for line in _wrap(text, inside)]
    max_body = height - 2
    omitted = max(0, len(body) - max_body)
    body = body[:max_body]
    body += [""] * (max_body - len(body))
    rule = " " + "─" * (width - 5 - visible_width(label)) + "╮"
    rows = [paint("╭─ ", "2") + paint(label, "1;36") + paint(rule, "2")]
    for raw in body:
        value = _take(raw, inside)[0]
        padding = " " * (inside - visible_width(value))
        emph = ("1;33" if any(tag in value for tag in ("STALE", "FUTURE", "UNKNOWN", "QUARANTINE",
                                                       "REVIEW_REQUIRED", "ERROR", "BLOCKED", "COST WARNING"))
                else "1;32" if value.startswith("NEW PA")
                else "1" if title == "MARKET" and value.startswith("Close ") else None)
        rows.append(paint("│", "2") + " " + (paint(value, emph) if emph else value)
                    + padding + " " + paint("│", "2"))
    omission = f" +{omitted} lines omitted " if omitted else ""
    rows.append(paint("╰" + "─" + omission + "─" * (width - 3 - visible_width(omission)) + "╯", "2"))
    return rows


def format_tui(view, *, width, height, color=False):
    """Return a resize-safe dashboard canvas without cursor/control commands."""
    def paint(text, code):
        return f"\x1b[{code}m{text}\x1b[0m" if color else text

    # The risk strip is based on every requested symbol, never the clipped panels.
    # On extremely narrow terminals use abbreviated labels while retaining all counts.
    risk_tags = [(label, count) for label, count in view["risk"].items() if count]
    risk = "RISK  " + (" · ".join(f"{label} {count}" for label, count in risk_tags)
                       if risk_tags else "no flagged symbols")
    if height < 6 or width < 16:
        short = {"QUARANTINE": "Q", "ERROR": "E", "UNKNOWN": "U", "STALE": "S"}
        risk = "RISK " + " ".join(f"{short[label]}{count}" for label, count in risk_tags)
    usable = max(1, min(160, width - 1))
    risk_rows = list(_wrap(risk, usable))
    risk_lines = [paint(line, "1;33" if risk_tags else "2") for line in risk_rows]
    clock_rows = view.get("clock_rows", ())
    if len(clock_rows) > 1 and visible_width(clock_rows[1]) > usable:
        clock_rows = view.get("compact_clock_rows", clock_rows)
    kind = "FIXED END" if view["fixed_end"] else "READ-ONLY"
    header = f"PA OBSERVER  /  {kind}  ·  POLL {view['round']}"
    compact = [*risk_lines, *(_wrap(header, usable)),
               *(line for row in clock_rows[:1] for line in _wrap(row, usable)),
               *_wrap("Enlarge terminal for 4 panels · Ctrl-C stops", usable),
               *(line for row in clock_rows[1:] for line in _wrap(row, usable))]
    if width < 25 or height < (23 if width < 71 else 17):
        return "\n".join(compact[:max(1, height)])
    # Leave a spare column and row so terminals cannot auto-wrap/scroll the canvas.
    width, height = usable, height - 1
    subtitle = clock_rows[0] if clock_rows else _ny(view["timestamp"])
    lines = [paint(_take(header, width)[0], "1;36"), *list(_wrap(subtitle, width))[:2], *risk_lines,
             *(paint(line, "2") for row in clock_rows[1:] for line in _wrap(row, width))]
    names = list(view["panels"])
    remaining = height - len(lines) - 1
    if remaining < (6 if width >= 70 else 12):
        return "\n".join(compact[:max(1, height)])
    if width >= 70:
        left = (width - 2) // 2
        right = width - left - 2
        top = remaining // 2
        if primary_end := view.get("primary_native_end"):
            native = view["panels"]["NATIVE INDICATORS"][:primary_end]
            needed_top = 2 + sum(1 for row in native for _ in _wrap(row, right - 4))
            # Allow one extra row for the first symbol with native values
            # while reserving space for both bottom panels.
            top = max(top, min(needed_top, top + 1, remaining - 3))
        for idx, rows in ((0, top), (2, remaining - top)):
            a = _panel(names[idx], view["panels"][names[idx]], left, rows, color=color)
            b = _panel(names[idx+1], view["panels"][names[idx+1]], right, rows, color=color)
            lines.extend(x + "  " + y for x, y in zip(a, b))
    else:
        # On narrow windows put readiness near the top and use one honest, compact column.
        for index, idx in enumerate((0, 3, 2, 1)):
            count = remaining // 4 + int(index < remaining % 4)
            lines.extend(_panel(names[idx], view["panels"][names[idx]], width, count, color=color))
    footer = f"Ctrl-C stops · {view['source']}" if clock_rows else "Ctrl-C stops · Closed bars only · Research only"
    lines.append(paint(_take(footer, width)[0], "2"))
    return "\n".join(lines)


def clock_frame(view, now, phase, pull_started):
    """Age the copied display only. No new bars, events, or provider deductions."""
    view = deepcopy(view)
    now = parse_time(now)
    walls = view["panels"]
    stale = 0
    for (symbol, close, limit, daily, market_row, quality_row, readiness_row,
         native_header, native_rows, atr_clock) in view["clock_slots"]:
        age = (now - close).total_seconds()
        freshness = _bar_freshness(close, now, limit, daily)
        stale += int(freshness != "RECENT")
        walls["MARKET"][market_row] = f"{_ny(close)}  |  {freshness}"
        walls["DATA QUALITY"][quality_row] = _quality_age(symbol, freshness, age)
        if freshness != "RECENT" and readiness_row is not None:
            walls["DATA QUALITY"][readiness_row] = "Snapshot no longer current"
        if freshness != "RECENT" and atr_clock is not None:
            index, line = atr_clock
            walls["PRICE ACTION"][index] = line
        if freshness != "RECENT" and native_rows:
            current_header = walls["NATIVE INDICATORS"][native_header]
            notice = f" · {_NATIVE_QUALITY_NOTICE}" if current_header.endswith(_NATIVE_QUALITY_NOTICE) else ""
            walls["NATIVE INDICATORS"][native_header] = f"{symbol}  {freshness} SNAPSHOT{notice}"
            for index, name in native_rows:
                walls["NATIVE INDICATORS"][index] = f"{name}  {freshness} (last pull)" if name else ""
    view["risk"]["STALE"] = stale
    # Observation state never advances on a timer. Explicitly date the retained
    # PA and native snapshot and distinguish it from the currently running pull.
    timestamp = view.get("timestamp")
    age = (f"{max(0, int((now - parse_time(timestamp)).total_seconds()))}s old"
           if timestamp else "pending")

    local_now = now.astimezone(_NEW_YORK)

    def timing(value, *, compact):
        if not value:
            return "—"
        local = parse_time(value).astimezone(_NEW_YORK)
        if compact and local.date() == local_now.date():
            return local.strftime("%H:%M:%S %Z")
        return _ny(local)

    for key, compact in (("clock_rows", False), ("compact_clock_rows", True)):
        started = timing(pull_started, compact=compact)
        received = timing(view.get("receipt"), compact=compact)
        view[key] = (f"NY NOW {_ny(now)}  ·  {phase}",
                     f"Pull start {started} · Bars received {received} · Snapshot {age}")
    return view


class TuiClock:
    """Own terminal redraws using only a detached main-thread snapshot."""

    def __init__(self, stream, *, source, symbols, fixed_end=False, clock=None,
                 size=None, tick_seconds=1, color=None):
        self._stream = stream
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._size = size or self._terminal_size
        self._tick = tick_seconds
        self._color = "NO_COLOR" not in os.environ if color is None else color
        self._condition = threading.Condition()
        self._phase = "CONNECTING"
        self._pull_started = None
        self._dirty = True
        self._closing = False
        waiting = [f"{symbol}  Awaiting first completed pull" for symbol in symbols]
        self._view = {"round": 0, "timestamp": None, "source": source, "fixed_end": fixed_end,
                      "panels": {name: waiting for name in (
                          "MARKET", "NATIVE INDICATORS", "PRICE ACTION", "DATA QUALITY")},
                      "risk": dict.fromkeys(("QUARANTINE", "ERROR", "UNKNOWN", "STALE"), 0),
                      "clock_slots": (), "receipt": None}
        self._thread = threading.Thread(target=self._draw_loop, name="pa-tui-clock", daemon=True)

    @property
    def running(self):
        return self._thread.is_alive()

    def _terminal_size(self):
        try:
            return os.get_terminal_size(self._stream.fileno())
        except (AttributeError, OSError, ValueError):
            return shutil.get_terminal_size(fallback=(80, 24))

    def start(self):
        self._thread.start()

    def status(self, phase, *, pull_started=None):
        self._enqueue(phase, pull_started=pull_started)

    def publish(self, view):
        self._enqueue("WAITING", view=deepcopy(view))

    def _enqueue(self, phase, *, pull_started=None, view=None):
        with self._condition:
            if self._closing:
                return
            self._phase = phase
            if pull_started is not None:
                self._pull_started = pull_started
            if view is not None:
                self._view = view
            self._dirty = True
            self._condition.notify()

    def close(self):
        with self._condition:
            self._closing = True
            self._condition.notify()
        if self._thread.ident is not None:
            self._thread.join()

    def _draw_loop(self):
        try:
            while True:
                with self._condition:
                    if not self._dirty and not self._closing:
                        self._condition.wait(self._tick)
                    if self._closing and not self._dirty:
                        return
                    view, phase, started = self._view, self._phase, self._pull_started
                    self._dirty = False
                size = self._size()
                snapshot = clock_frame(view, self._clock(), phase, started)
                canvas = format_tui(snapshot, width=size.columns, height=size.lines, color=self._color)
                self._stream.write("\x1b[2J\x1b[H" + canvas)
                self._stream.flush()
        except OSError:
            # Closing or losing the terminal does not change the acquired data.
            return
