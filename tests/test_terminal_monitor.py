from datetime import datetime
import unittest

from pa_lens.terminal_monitor import TerminalMonitor

SRC = "robinhood:minute:regular:split"
T10 = "2026-11-18T15:10:00Z"
T11 = "2026-11-18T15:11:00Z"
T12 = "2026-11-18T15:12:00Z"


def dt(time):
    return datetime.fromisoformat(time.replace("Z", "+00:00"))


def event(id_, when, family="double_bottom"):
    return dict(id=id_, observed_at=when, family=family, status="confirmed",
                direction="bull", explanation="Structure closed above neckline.")


def stream(close, *, events=(), symbol="SOXL", freshness="RECENT", quarantined=0,
           quality=None, native=None, source=SRC):
    return {
        "symbol": symbol, "timeframe": "1", "source": source, "last_bar_close": close,
        "age_seconds": 5, "freshness": freshness, "readiness": "READY_FOR_RESEARCH",
        "bars": [{"time": close, "open": 10, "high": 12, "low": 9, "close": 11, "volume": 100}],
        "state": {"context": "trend_up"},
        "data_quality": {"status": "DATA_REVIEW_REQUIRED" if quarantined else quality,
                         "quarantined_count": quarantined},
        "display": {"groups": [{"events": list(events)}]},
        "native_interpretation": native or {"status": "UNAVAILABLE", "reason": "No matching snapshot"}
    }


def native_panel_rows(frame):
    top = frame.split("PRICE ACTION", 1)[0]
    return [line.split("│")[3].strip() for line in top.splitlines() if line.count("│") == 4]


class TerminalMonitorTests(unittest.TestCase):
    def render(self, monitor, streams, now, status="ELIGIBLE_OBSERVATIONS", *, fixed=False):
        return monitor.render({"streams": streams}, [(("SOXL",), {"status": status})],
                              now=dt(now), source=SRC, fixed_end=fixed)

    def test_first_snapshot_is_baseline_then_new_id_once(self):
        monitor = TerminalMonitor(["SOXL"])
        bootstrap = self.render(monitor, [stream(T10, events=[event("old-id", T10)])], T10)
        self.assertIn("BASELINE", bootstrap)
        self.assertIn("O=10 H=12 L=9 C=11 V=100", bootstrap)
        self.assertIn("2026-11-18 10:10:00 EST", bootstrap)
        self.assertNotIn("old-id", bootstrap)
        new = event("new-id", T11)
        second = self.render(monitor, [stream(T11, events=[event("old-id", T10), new, new])], T11)
        self.assertEqual(second.count("new-id"), 1)
        self.assertIn("double_bottom", second)
        self.assertIn("Structure closed above neckline", second)
        self.assertNotIn("old-id", second)
        again = self.render(monitor, [stream(T12, events=[dict(new, observed_at=T12)])], T12)
        self.assertNotIn("new-id", again)
        self.assertIn("No new key PA event", again)

    def test_stale_fixed_end_and_quarantine_not_promoted(self):
        monitor = TerminalMonitor(["SOXL"])
        self.render(monitor, [stream(T10)], T10)
        stale = self.render(monitor, [stream(T11, events=[event("stale-id", T11)],
                                             freshness="STALE")], "2026-11-18T15:20:00Z")
        self.assertIn("STALE", stale)
        self.assertNotIn("stale-id", stale)
        quarantined = self.render(monitor, [stream(T12, events=[event("q-id", T12)],
                                                   quarantined=2)], T12)
        self.assertIn("QUARANTINE", quarantined)
        self.assertIn("first-received", quarantined)
        self.assertNotIn("q-id", quarantined)
        T13 = "2026-11-18T15:13:00Z"
        fixed = self.render(monitor, [stream(T13, events=[event("fix-id", T13)])], T13, fixed=True)
        self.assertIn("FIXED END", fixed)
        self.assertNotIn("fix-id", fixed)

    def test_no_data_then_baseline_and_unknown_native_is_explicit(self):
        monitor = TerminalMonitor(["SOXL"])
        empty = self.render(monitor, [], T10, "NO_USABLE_BARS")
        self.assertIn("No accepted closed bar", empty)
        native = {"status": "PARTIAL_NATIVE_CONTEXT", "ema20": {"status": "AVAILABLE_SOURCE_UNKNOWN",
                   "value": "10.5", "relation": "above", "effective_at": T11},
                  "rsi14": {"status": "UNAVAILABLE", "reason": "native snapshot is stale"}}
        baseline = self.render(monitor, [stream(T11, quality="DATA_QUALITY_UNKNOWN", native=native)], T11,
                               "DATA_QUALITY_UNKNOWN")
        for label in ("BASELINE", "DATA_QUALITY_UNKNOWN", "EMA20", "10.5", "above", "native snapshot is stale",
                      "warmup/source quality unknown", "trend_up"):
            self.assertIn(label, baseline)

    def test_recent_bar_does_not_promote_older_catchup_event(self):
        monitor = TerminalMonitor(["SOXL"])
        self.render(monitor, [stream(T10)], T10)
        later = "2026-11-18T15:20:00Z"
        text = self.render(monitor, [stream(later, events=[event("historical", T11), event("current", later)])], later)
        self.assertNotIn("historical", text)
        self.assertIn("id=current", text)

    def test_multiple_symbols_keep_per_cycle_acquisition_status(self):
        monitor = TerminalMonitor(["SOXL", "SPY"])
        rows = [stream(T10), stream(T10, symbol="SPY")]
        text = monitor.render({"streams": rows},
            [(("SOXL", "SPY"), {"status": "PARTIAL_DATA", "quality": {"no_usable_symbols": ["SPY"]}})],
            now=dt(T10), source=SRC, native_enabled=False)
        self.assertIn("SOXL | acquisition=PARTIAL_DATA", text)
        self.assertIn("SPY | acquisition=NO_USABLE_BARS", text)
        self.assertIn("not confirmed by this poll", text)
        self.assertIn("NOT REQUESTED", text)

    def test_cli_text_and_machine_formats(self):
        from contextlib import redirect_stdout
        from datetime import timedelta, timezone
        from io import StringIO
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from pa_lens.__main__ import main

        observed = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=1)
        def acquire(_provider, journal, symbols, _start, _end, **_kwargs):
            journal.ingest_observation(dict(symbol=symbols[0], timeframe="1", source=SRC,
                time=observed.isoformat(), open=10, high=12, low=9, close=11, volume=100))
            return {"status": "ELIGIBLE_OBSERVATIONS"}

        with TemporaryDirectory() as tmp:
            for format_ in ("text", "jsonl", None):
                out = StringIO()
                argv = ["pa_lens", "poll-robinhood", "--no-native-context", "--once",
                        "--db", str(Path(tmp) / f"{format_}.db")]
                if format_:
                    argv += ["--output", format_]
                with patch("sys.argv", argv), patch("pa_lens.robinhood.open_robinhood"), \
                     patch("pa_lens.rh_runtime.acquire", side_effect=acquire), redirect_stdout(out):
                    main()
                if format_ == "text":
                    self.assertIn("Latest journaled 1m closed bar", out.getvalue())
                    self.assertIn("history loaded", out.getvalue())
                else:
                    records = [json.loads(line) for line in out.getvalue().splitlines()]
                    self.assertEqual(records[0]["status"], "ELIGIBLE_OBSERVATIONS")
                    self.assertIn("native_pa_context", records[1])

    def test_tui_layout_fits_80_and_120_columns_and_keeps_quality_visible(self):
        from pa_lens.terminal_monitor import format_tui, visible_width
        old = event("archive-id", T10)
        monitor = TerminalMonitor(["SOXL"])
        def view():
            return monitor.view({"streams": [stream(T10, events=[old], freshness="STALE",
                                                   quality="DATA_QUALITY_UNKNOWN")]},
                                [(("SOXL",), {"status": "DATA_QUALITY_UNKNOWN"})],
                                now=dt(T11), source=SRC)
        for width, height in ((80, 24), (120, 33), (52, 28)):
            frame = format_tui(view(), width=width, height=height)
            for heading in ("MARKET", "NATIVE INDICATORS", "PRICE ACTION", "DATA QUALITY"):
                self.assertIn(heading, frame)
            self.assertIn("STALE", frame)
            self.assertIn("DATA_QUALITY_UNKNOWN", frame)
            self.assertIn("HISTORY", frame)
            self.assertNotIn("NEW PA", frame)
            self.assertLessEqual(len(frame.splitlines()), height)
            self.assertTrue(all(visible_width(line) <= width for line in frame.splitlines()))

    def test_explicit_tui_without_terminal_falls_back_to_plain_text(self):
        from unittest.mock import patch
        from io import StringIO
        from pa_lens.terminal_monitor import terminal_output
        stream_ = StringIO()
        self.assertEqual(terminal_output("tui", stream_), "text")
        with patch.object(stream_, "isatty", return_value=True), patch.dict(
                "os.environ", {"TERM": "xterm-256color"}):
            self.assertEqual(terminal_output("tui", stream_), "tui")
        with patch.object(stream_, "isatty", return_value=True), patch.dict(
                "os.environ", {"TERM": "dumb"}):
            self.assertEqual(terminal_output("tui", stream_), "text")

    def test_daily_tui_fits_close_native_values_and_provenance_at_80_columns(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui, visible_width

        observed = "2026-11-18T21:00:00Z"
        received = "2026-11-19T04:59:55Z"
        started = dt("2026-11-19T04:59:50Z")
        source = "robinhood:day:regular:split"

        def available(**fields):
            return dict(status="AVAILABLE_SOURCE_UNKNOWN", effective_at=observed, **fields)

        native = dict(status="AVAILABLE_SOURCE_UNKNOWN",
                      ema20=available(value="123.45678901", relation="below",
                                      distance="-12.3456789", atr_multiple="-3.32"),
                      atr14=available(value="9.681157003847956"),
                      rsi14=available(value="21.10307514093138"),
                      macd=available(values=dict(macd="-16.94293145304235",
                                                signal="-13.11873607189251",
                                                histogram="-3.8241953811498384"),
                                     histogram_delta="0.000000123456"))
        row = dict(stream(observed, native=native, source=source), timeframe="D")
        row["bars"][0].update(close=111.23456789, volume=340362982)
        snapshot = {"streams": [row], "acquisitions": [{
            "id": 7, "source": source, "received_at": received}]}
        receipts = [(("SOXL",), {"status": "ELIGIBLE_OBSERVATIONS", "acquisition_id": 7})]
        view = TerminalMonitor(["SOXL"]).view(snapshot, receipts, now=dt(received), source=source)
        frame = clock_frame(view, dt("2026-11-19T05:00:02Z"), "WAITING", started)
        for width, height in ((80, 24), (120, 36)):
            with self.subTest(width=width):
                plain = format_tui(frame, width=width, height=height)
                colored = format_tui(frame, width=width, height=height, color=True)
                self.assertIn("Available: 2026-11-18 16:00:00 EST", native_panel_rows(plain))
                for clock in ("NY NOW 2026-11-19 00:00:02 EST", "2026-11-18 23:59:50 EST",
                              "2026-11-18 23:59:55 EST"):
                    self.assertIn(clock, plain)
                for expected in ("111.23", "340,362,982", "123.46", "-12.35", "-3.32 ATR",
                                 "9.68", "21.10", "-16.94", "-13.12", "-3.82",
                                 "1.23e-7", "Warmup/source quality unknown",
                                 "WAITING", "READ-ONLY", "Ctrl-C stops", "Ready for research",
                                 "Closed bars eligible", "Trend up"):
                    self.assertIn(expected, plain)
                for raw in ("111.23456789", "123.45678901", "0.000000123456"):
                    self.assertIn(raw, view["text"])
                    self.assertNotIn(raw, plain)
                self.assertNotIn("\x1b[", plain)
                self.assertIn("\x1b[", colored)
                self.assertEqual([visible_width(line) for line in plain.splitlines()],
                                 [visible_width(line) for line in colored.splitlines()])
                self.assertTrue(all(visible_width(line) < width for line in colored.splitlines()))

    def test_partial_daily_tui_shows_source_quality_before_native_values(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui

        observed = "2026-11-18T21:00:00Z"
        now = dt("2026-11-18T21:01:00Z")
        source = "robinhood:day:regular:split"

        def available(**fields):
            return dict(status="AVAILABLE_SOURCE_UNKNOWN", effective_at=observed, **fields)

        native = dict(status="PARTIAL_NATIVE_CONTEXT",
                      ema20=available(value="12.502701", relation="below",
                                      distance="-1.502701", atr_multiple="-0.5"),
                      atr14=available(value="3.005402"),
                      rsi14=dict(status="UNAVAILABLE", reason="No matching snapshot"),
                      macd=available(values=dict(macd="-2.111", signal="-1.50", histogram="-0.611"),
                                     histogram_delta="0.10677"))
        daily = dict(stream(observed, native=native, source=source), timeframe="D")
        view = TerminalMonitor(["SOXL"]).view({"streams": [daily]}, [], now=now, source=source)
        frame = format_tui(clock_frame(view, now, "WAITING", now), width=80, height=24)
        rows = native_panel_rows(frame)
        native_panel = "\n".join(rows)
        for clue in ("PARTIAL_NATIVE_CONTEXT", "Warmup/source quality unknown", "EMA20 12.50", "ATR14 3.01",
                     "RSI14 UNAVAILABLE", "Hist  -0.61  Delta +0.11"):
            self.assertIn(clue, native_panel)
        self.assertIn("Available: 2026-11-18 16:00:00 EST", rows)
        self.assertLess(native_panel.index("Warmup/source quality unknown"), native_panel.index("EMA20 12.50"))

    def test_daily_wide_ema_keeps_macd_continuation_across_new_york_midnight(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui

        symbol = "BRK.A"
        observed = "2026-11-18T21:00:00Z"
        received = "2026-11-19T04:59:55Z"
        started = dt("2026-11-19T04:59:50Z")
        source = "robinhood:day:regular:split"

        def available(**fields):
            return dict(status="AVAILABLE_SOURCE_UNKNOWN", effective_at=observed, **fields)

        native = dict(status="AVAILABLE_SOURCE_UNKNOWN",
                      ema20=available(value="631308.75", relation="below",
                                      distance="-3352.88", atr_multiple="-1.35"),
                      atr14=available(value="2483.61"),
                      rsi14=available(value="42.51"),
                      macd=available(values=dict(macd="-16.94", signal="-13.12", histogram="-3.82"),
                                     histogram_delta="0.17"))
        row = dict(stream(observed, symbol=symbol, native=native, source=source), timeframe="D")
        row["bars"][0].update(open=629000, high=631000, low=627000, close=627955.87)
        snapshot = {"streams": [row], "acquisitions": [{"id": 7, "source": source, "received_at": received}]}
        receipts = [((symbol,), {"status": "ELIGIBLE_OBSERVATIONS", "acquisition_id": 7})]
        view = TerminalMonitor([symbol]).view(snapshot, receipts, now=dt(received), source=source)
        current = dt("2026-11-19T05:00:02Z")
        frame = format_tui(clock_frame(view, current, "WAITING", started), width=80, height=24)
        rows = native_panel_rows(frame)
        for clue in ("BRK.A Warmup/source quality unknown", "EMA20 631308.75", "-3352.88", "(-1.35 ATR)"):
            self.assertIn(clue, "\n".join(rows))
        self.assertIn("Available: 2026-11-18 16:00:00 EST", rows)
        self.assertIn("Hist  -3.82  Delta +0.17", rows)
        self.assertIn("2026-11-18 23:59:55 EST", frame)

    def test_daily_market_keeps_retained_close_visible_across_new_york_midnight(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui

        symbol = "BRK.A"
        observed = "2026-11-18T21:00:00Z"
        received = "2026-11-19T04:59:55Z"
        started = dt("2026-11-19T04:59:50Z")
        current = dt("2026-11-19T05:00:02Z")
        source = "robinhood:day:regular:split"
        row = dict(stream(observed, symbol=symbol, source=source), timeframe="D")
        row["bars"][0].update(open=629000, high=631000, low=627000, close=627955.87, volume=340362982)
        snapshot = {"streams": [row], "acquisitions": [{"id": 7, "source": source, "received_at": received}]}
        for status, ingested, duplicates in (("NO_USABLE_BARS", 0, 0),
                                             ("ELIGIBLE_OBSERVATIONS", 0, 1),
                                             ("ELIGIBLE_OBSERVATIONS", 1, 0)):
            with self.subTest(status=status, ingested=ingested, duplicates=duplicates):
                receipts = [((symbol,), dict(status=status, acquisition_id=7,
                                             ingested=ingested, duplicates=duplicates))]
                view = TerminalMonitor([symbol]).view(snapshot, receipts, now=dt(received), source=source)
                frame = format_tui(clock_frame(view, current, "WAITING", started), width=80, height=24)
                top = frame.split("PRICE ACTION", 1)[0]
                market = "\n".join(line.split("│")[1].strip() for line in top.splitlines() if line.count("│") == 4)
                self.assertIn("RECENT", market)
                self.assertRegex(market, r"Close +627955\.87")
                retained = status == "NO_USABLE_BARS"
                self.assertEqual("Retained from journal" in market, retained)
                self.assertEqual("not confirmed by this poll" in view["text"], retained)
                self.assertEqual("No newly accepted bar this poll" in view["panels"]["MARKET"], duplicates == 1)

    def test_compact_tui_retains_fixed_end_phase_risks_and_stop(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui

        row = stream(T11, quarantined=1)
        view = TerminalMonitor(["SOXL"]).view({"streams": [row]}, [], now=dt(T11),
                                               source=SRC, fixed_end=True)
        frame = clock_frame(view, dt(T11), "PULLING", dt(T11))
        compact = format_tui(frame, width=45, height=18)
        for label in ("FIXED END", "PULLING", "NY NOW", "QUARANTINE 1", "Ctrl-C stops", "Enlarge"):
            self.assertIn(label, compact)

    def test_tui_history_and_new_both_show_engine_judgment_under_separate_labels(self):
        from pa_lens.terminal_monitor import format_tui

        monitor = TerminalMonitor(["SOXL"])
        old = event("prior", T10)
        receipts = [(("SOXL",), {"status": "ELIGIBLE_OBSERVATIONS"})]
        baseline = monitor.view({"streams": [stream(T10, events=[old])]}, receipts,
                                now=dt(T10), source=SRC)
        history = format_tui(baseline, width=80, height=24)
        self.assertIn("HISTORY", history)
        self.assertIn("not new", history)
        self.assertIn("Structure closed above neckline.", history)
        self.assertIn("Structure closed above neckline.", baseline["text"])
        self.assertNotIn("NEW PA", history)

        new = dict(event("fresh", T11), explanation="Confirmed on the closing bar.")
        next_view = monitor.view({"streams": [stream(T11, events=[old, new])]}, receipts,
                                 now=dt(T11), source=SRC)
        live = format_tui(next_view, width=80, height=24)
        self.assertIn("NEW PA", live)
        self.assertIn("Confirmed on the closing bar.", live)
        self.assertNotIn("HISTORY", live)

    def test_tui_top_risk_never_hidden_by_other_symbols_or_small_viewport(self):
        from pa_lens.terminal_monitor import format_tui

        monitor = TerminalMonitor(["SOXL", "SPY", "QQQ", "IWM"])
        snapshot = {"streams": [stream(T10), stream(T10, symbol="SPY", quarantined=2),
            stream(T10, symbol="QQQ", freshness="STALE", quality="DATA_QUALITY_UNKNOWN")],
            "transport": [{"symbol": "IWM", "source": SRC, "status": "error"}]}
        receipts = [(("SOXL", "SPY", "QQQ"), {"status": "ELIGIBLE_OBSERVATIONS"})]
        view = monitor.view(snapshot, receipts, now=dt(T10), source=SRC)
        for width, height in ((80, 17), (80, 24), (42, 8)):
            frame = format_tui(view, width=width, height=height)
            header = "\n".join(frame.splitlines()[:6])
            for label in ("QUARANTINE 1", "UNKNOWN 1", "STALE 1", "ERROR 1"):
                self.assertIn(label, header)
            if height >= 17:
                self.assertIn("omitted", frame)
            else:
                self.assertIn("Enlarge", frame)

    def test_clock_frame_separates_wall_pull_receipt_and_ages_cached_bar(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui
        monitor = TerminalMonitor(["SOXL"])
        native = {"status": "AVAILABLE_SOURCE_UNKNOWN",
                  "ema20": {"status": "AVAILABLE_SOURCE_UNKNOWN", "value": "123.456",
                            "effective_at": T10}}
        snapshot = {"streams": [stream(T10, native=native)], "acquisitions": [{
            "id": 7, "source": SRC, "received_at": "2026-11-18T15:10:06Z"}]}
        view = monitor.view(snapshot, [(("SOXL",), {"status": "ELIGIBLE_OBSERVATIONS",
            "acquisition_id": 7})], now=dt(T10), source=SRC)
        wall = dt("2026-11-18T15:12:01Z")
        live = clock_frame(view, wall, "PULLING", dt(T12))
        text = format_tui(live, width=120, height=28)
        for label in ("NY NOW 2026-11-18 10:12:01 EST", "Pull start 2026-11-18 10:12:00 EST",
                      "Bars received 2026-11-18 10:10:06 EST", "Snapshot 121s old", "STALE",
                      "2026-11-18 10:10:00 EST", "EMA20  STALE", SRC):
            self.assertIn(label, text)
        self.assertNotIn("Ready for research", text)
        self.assertNotIn("123.456", text)
        self.assertNotIn("STALE", format_tui(view, width=120, height=28))

    def test_clock_renderer_ticks_during_blocked_main_and_leaves_final_frame(self):
        from datetime import timedelta
        from io import StringIO
        from itertools import count
        from queue import Queue
        from types import SimpleNamespace
        from unittest.mock import patch
        from pa_lens.terminal_monitor import TuiClock

        class Output(StringIO):
            def write(self, value):
                result = super().write(value)
                if value.startswith("\x1b"):
                    updates.put(value)
                return result

        updates = Queue()
        calls = (dt(T10) + timedelta(seconds=second) for second in count())
        out = Output()
        with patch.dict("os.environ", NO_COLOR=""):
            clock = TuiClock(out, source=SRC, symbols=["SOXL"], clock=lambda: next(calls),
                             size=lambda: SimpleNamespace(columns=120, lines=28), tick_seconds=0.01)
        clock.start()
        before = updates.get(timeout=2)
        following = updates.get(timeout=2)
        self.assertIn("CONNECTING", before)
        self.assertNotRegex(before, r"\x1b\[[\d;]*m")
        self.assertNotEqual(before, following)
        monitor = TerminalMonitor(["SOXL"])
        view = monitor.view({"streams": [stream(T10)]}, [], now=dt(T10), source=SRC)
        clock.publish(view)
        clock.status("PULLING", pull_started=dt(T11))
        in_flight = []
        for _ in range(8):
            candidate = updates.get(timeout=2)
            if "PULLING" in candidate and "2026-11-18 10:10:00 EST" in candidate:
                in_flight.append(candidate)
            if len(in_flight) == 2:
                break
        clock.close()
        self.assertEqual(len(in_flight), 2)
        self.assertNotEqual(*in_flight)
        self.assertFalse(clock.running)
        self.assertIn("SOXL", out.getvalue().split("\x1b[2J")[-1])
        self.assertIn("Snapshot", out.getvalue().split("\x1b[2J")[-1])

    def test_dates_roll_back_to_new_york_and_dst_fold_retains_zone_labels(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui
        close = "2026-07-02T00:01:00Z"
        wall = dt("2026-07-02T00:01:10Z")
        native = {"status": "AVAILABLE_SOURCE_UNKNOWN", "ema20": {
            "status": "AVAILABLE_SOURCE_UNKNOWN", "value": "12.50", "effective_at": close}}
        snapshot = {"streams": [stream(close, events=[event("p", close)], native=native)],
                    "acquisitions": [{"id": 2, "source": SRC, "received_at": "2026-07-02T00:01:06Z"}]}
        monitor = TerminalMonitor(["SOXL"])
        view = monitor.view(snapshot, [(("SOXL",), {"acquisition_id": 2})], now=wall, source=SRC)
        rendered = format_tui(clock_frame(view, wall, "WAITING", dt(close)), width=120, height=31)
        for label in ("NY NOW 2026-07-01 20:01:10 EDT", "Pull start 2026-07-01 20:01:00 EDT",
                      "Bars received 2026-07-01 20:01:06 EDT", "Effective 2026-07-01 20:01:00 EDT",
                      "HISTORY"):
            self.assertIn(label, rendered)
        self.assertNotIn("2026-07-02", rendered)
        self.assertIn("effective 2026-07-01 20:01:00 EDT", view["text"])
        self.assertIn("HISTORY (not new) 2026-07-01 20:01:00 EDT", view["text"])
        for utc, tz in (("2026-11-01T05:30:00Z", "EDT"), ("2026-11-01T06:30:00Z", "EST")):
            moment = dt(utc)
            folded = clock_frame(view, moment, "PULLING", moment)
            self.assertIn(f"NY NOW 2026-11-01 01:30:00 {tz}", folded["clock_rows"][0])
            self.assertIn(f"Pull start 2026-11-01 01:30:00 {tz}", folded["clock_rows"][1])

    def test_daily_display_time_is_availability_not_actual_session_close(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui
        boundary = "2026-11-18T00:00:00Z"
        native = {"status": "AVAILABLE_SOURCE_UNKNOWN", "ema20": {
            "status": "AVAILABLE_SOURCE_UNKNOWN", "value": "12.50", "effective_at": boundary}}
        daily = stream(boundary, native=native)
        daily["timeframe"] = "D"
        now = dt(boundary)
        view = TerminalMonitor(["SOXL"]).view({"streams": [daily]}, [], now=now, source=SRC)
        rendered = format_tui(clock_frame(view, now, "WAITING", now), width=80, height=24)
        self.assertIn("Daily bar available at", rendered)
        self.assertIn("2026-11-17 19:00:00 EST", rendered)
        self.assertIn("daily bar available at 2026-11-17 19:00:00 EST", view["text"])
        self.assertIn("Available: 2026-11-17 19:00:00 EST", native_panel_rows(rendered))
        self.assertIn("available at 2026-11-17 19:00:00 EST", view["text"])

    def test_intraday_expanded_native_values_all_age_and_omission_is_provenance(self):
        from pa_lens.terminal_monitor import clock_frame
        def available(value, **fields):
            return dict(status="AVAILABLE_SOURCE_UNKNOWN", effective_at=T11, value=value, **fields)
        row = stream(T11, native=dict(status="AVAILABLE_SOURCE_UNKNOWN",
            ema20=available("10.5", relation="above", distance="0.5", atr_multiple="0.25"),
            vwap=available("11.2", relation="below"), atr14=available("2"), rsi14=available("60"),
            pivot_points=available("10.3", values=dict(pivot="10.3", r1="12.7", s1="9.2"))))
        receipt = dict(status="ELIGIBLE_OBSERVATIONS", quality={"omitted_emitted": 1})
        view = TerminalMonitor(["SOXL"]).view({"streams": [row]}, [(("SOXL",), receipt)], now=dt(T11), source=SRC)
        for expected in ("0.25 ATR", "EMA20", "VWAP", "below", "ATR14", "RSI14", "Pivot", "12.7"):
            self.assertIn(expected, view["text"])
        self.assertIn("Interp marker: omitted by provider", view["panels"]["DATA QUALITY"])
        self.assertEqual(view["risk"]["UNKNOWN"], 0)
        expired = clock_frame(view, dt("2026-11-18T15:14:00Z"), "WAITING", dt(T11))
        stale_rows = [label for label in expired["panels"]["NATIVE INDICATORS"] if "STALE (last pull)" in label]
        self.assertEqual(len(stale_rows), 4)
        for indicator in ("EMA20", "VWAP", "ATR14", "RSI14", "Pivot"):
            self.assertTrue(any(indicator in row for row in stale_rows))
        self.assertIn("12.7", " ".join(view["panels"]["NATIVE INDICATORS"]))
        self.assertNotIn("12.7", " ".join(expired["panels"]["NATIVE INDICATORS"]))

        receipt["omitted_emitted_by_symbol"] = {"SOXL": 1}
        bundled = TerminalMonitor(["SOXL", "SPY"]).view({"streams": [row, stream(T11, symbol="SPY")]},
            [(("SOXL", "SPY"), receipt)], now=dt(T11), source=SRC)
        self.assertEqual(bundled["panels"]["DATA QUALITY"].count("Interp marker: omitted by provider"), 1)

    def test_daily_native_and_market_stay_recent_until_expected_session(self):
        from pa_lens.terminal_monitor import clock_frame
        friday = "2026-11-13T21:00:00Z"
        native = dict(status="AVAILABLE_SOURCE_UNKNOWN", macd=dict(status="AVAILABLE_SOURCE_UNKNOWN",
            effective_at=friday, values=dict(macd="2", signal="1", histogram="1"), histogram_delta="0.5"))
        row = dict(stream(friday, native=native), timeframe="D")
        view = TerminalMonitor(["SOXL"]).view({"streams": [row]}, [], now=dt(friday), source=SRC)
        sunday = clock_frame(view, dt("2026-11-16T02:00:00Z"), "WAITING", dt(friday))
        self.assertEqual(sunday["risk"]["STALE"], 0)
        for value in ("MACD", "Sig", "Hist", "Delta"):
            self.assertIn(value, " ".join(sunday["panels"]["NATIVE INDICATORS"]))
        monday = clock_frame(view, dt("2026-11-16T23:01:00Z"), "WAITING", dt(friday))
        self.assertIn("MACD  STALE (last pull)", monday["panels"]["NATIVE INDICATORS"])
        self.assertNotIn("Delta", " ".join(monday["panels"]["NATIVE INDICATORS"]))

    def test_price_action_renders_active_setups_and_reference_coordinates(self):
        monitor = TerminalMonitor(["SOXL"])
        receipts = [(("SOXL",), {"status": "ELIGIBLE_OBSERVATIONS"})]
        candidate = dict(event("first", T10), status="candidate", anchors=dict(neckline=12))
        confirmed = dict(event("second", T11), anchors=dict(neckline=12, confirmation_level=12),
                         trigger=13, stop=9, target=15)
        baseline = monitor.view({"streams": [stream(T10, events=[candidate])]}, receipts, now=dt(T10), source=SRC)
        self.assertIn("Neckline 12", " ".join(baseline["panels"]["PRICE ACTION"]))
        row = stream(T11, events=[candidate, confirmed])
        row["summary"] = dict(regime=dict(efficiency_20=0.42, reference_atr=2),
            active_structures=dict(live_setups=[dict(family="double_bottom", status="confirmed", levels={}),
                                               dict(family="three_push_wedge", status="candidate", levels={})]),
            key_levels=[dict(label="SwLo", price=9), dict(label="PDH", price=13)])
        current = monitor.view({"streams": [row]}, receipts, now=dt(T11), source=SRC)
        panel = " ".join(current["panels"]["PRICE ACTION"])
        for content in [current["text"], panel]:
            for field in ("NEW PA", "Neckline 12", "Trig 13", "Stop 9", "MM 15", "Confirm 12",
                          "Levels:", "SwLo 9", "PDH 13", "0.42"):
                self.assertIn(field, content)
        self.assertIn("three_push_wedge / candidate", current["text"])
        self.assertIn("three push wedge / candidate", panel)

    def test_daily_catchup_only_announces_latest_session_during_grace(self):
        thursday = "2026-11-12T21:00:00Z"
        friday = "2026-11-13T21:00:00Z"
        monday = "2026-11-16T21:00:00Z"
        monitor = TerminalMonitor(["SOXL"])
        self.render(monitor, [dict(stream(thursday), timeframe="D")], thursday)
        events = [event("friday-catchup", friday), event("monday-current", monday)]
        text = self.render(monitor, [dict(stream(monday, events=events), timeframe="D")], "2026-11-16T21:05:00Z")
        self.assertIn("id=monday-current", text)
        self.assertNotIn("id=friday-catchup", text)
        self.assertIn("1 display-filtered event(s) (older catch-up)", text)

    def test_monitor_labels_reference_atr_and_excludes_native_on_optout(self):
        from pa_lens.terminal_monitor import clock_frame
        row = stream(T11)
        row["summary"] = {"regime": {"context": "trend_up", "efficiency_20": 0.8,
            "reference_atr": 3.25, "engine_atr": 1.75, "atr_origin": "robinhood_native_atr14"}}
        def view(enabled):
            return TerminalMonitor(["SOXL"]).view({"streams": [row]}, [], now=dt(T11),
                                                  source=SRC, native_enabled=enabled)
        fresh = view(True)
        aged = clock_frame(fresh, dt("2026-11-18T15:15:00Z"), "WAITING", dt(T11))
        self.assertIn("Native ATR14 3.25", fresh["text"])
        self.assertIn("Engine ATR15 1.75", " ".join(aged["panels"]["PRICE ACTION"]))
        off = view(False)
        for destination in (off["text"], " ".join(off["panels"]["PRICE ACTION"])):
            self.assertIn("Engine ATR15 1.75", destination)
            self.assertNotIn("3.25", destination)

    def test_small_tui_prioritizes_latest_event_coordinates_and_clues(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui, visible_width
        monitor = TerminalMonitor(["SOXL"])
        receipts = [(("SOXL",), {"status": "ELIGIBLE_OBSERVATIONS"})]
        monitor.view({"streams": [stream(T10)]}, receipts, now=dt(T10), source=SRC)
        earlier = dict(event("earlier", T11, "final_flag_development"), explanation="Verbose " * 25)
        latest = dict(event("latest", T11), anchors={"neckline": 12}, trigger=13, stop=9, target=15)
        row = stream(T11, events=[earlier, latest])
        row["summary"] = dict(regime=dict(context="range_or_transition", efficiency_20=0.42,
                                            reference_atr=2, atr_origin="local_engine_atr15"),
            active_structures=dict(live_setups=[dict(family="double_bottom", status="confirmed", levels={})]),
            key_levels=[dict(label="SwLo", price=9), dict(label="PDH", price=13)])
        view = monitor.view({"streams": [row]}, receipts, now=dt(T11), source=SRC)
        frame = format_tui(clock_frame(view, dt(T11), "WAITING", dt(T11)), width=80, height=24)
        for clue in ("NEW PA · double bottom", "Neckline 12", "Trig 13", "Stop 9", "MM 15",
                     "Active: double bottom", "Levels:", "SwLo 9", "PDH 13"):
            self.assertIn(clue, frame)
        self.assertIn("id=earlier", view["text"])
        self.assertIn("id=latest", view["text"])
        self.assertLessEqual(len(frame.splitlines()), 24)
        self.assertTrue(all(visible_width(line) < 80 for line in frame.splitlines()))

    def test_copilot_decision_brief_and_telemetry_surface_in_text_and_tui(self):
        from pa_lens.terminal_monitor import clock_frame, format_tui, visible_width
        monitor = TerminalMonitor(["SOXL"])
        row = stream(T11, events=[event("setup1", T11)])
        row["transport_rtt_ms"] = 18.4
        row["quote_telemetry"] = {"bid": 10.99, "ask": 11.01, "mid": 11.0, "spread": 0.02, "spread_bps": 18.18}
        row["summary"] = {
            "regime": {"context": "range_or_transition", "efficiency_20": 0.35, "reference_atr": 1.5,
                       "atr_origin": "local_engine_atr15"},
            "active_structures": {"live_setups": [{
                "family": "double_bottom", "status": "confirmed", "direction": "long",
                "levels": {"trigger": 11.1, "stop": 9.9, "target": 12.1},
                "planned_rr": 0.83, "current_close_rr": 0.92, "breakout_bar_rr": 1.4,
                "rr_warning": "NEGATIVE_EX_ANTE_RR", "path_blocked": True,
                "blocking_levels": [{"label": "PDH", "price": 11.5, "headroom_r": 0.33}],
                "headroom_r": 0.33,
                "quote_feasibility": {"spread_bps": 18.18, "cost_warning": False},
            }]},
            "key_levels": [{"label": "SwLo", "price": 9.9}, {"label": "PDH", "price": 11.5}],
            "htf_alignment": {"htf_timeframe": "D", "htf_source": "robinhood:day:regular:split",
                              "htf_context": "trend_up", "htf_ema20_relation": "above",
                              "alignment": "ALIGNED", "htf_freshness": "RECENT",
                              "htf_readiness": "READY_FOR_RESEARCH"},
            "decision_brief": {
                "stance": "WAIT_NO_EDGE",
                "order_environment": "LIMIT_BLSH_FAVORED",
                "market_cycle_read": {"range_location_pct": 0.52, "volatility_regime": "NORMAL",
                                      "rvol_20": 1.35, "overnight_gap_atr": 0.25},
                "pro_reasons": ["HTF D trend_up aligns with setup."],
                "con_reasons": ["Path blocked by PDH @ 11.5 (0.33R < 1.0R)."],
                "invalidation_playbook": ["IF price <= 9.9 THEN stand aside."],
            },
        }
        receipts = [(("SOXL",), {"status": "ELIGIBLE_OBSERVATIONS"})]
        view = monitor.view({"streams": [row]}, receipts, now=dt(T11), source=SRC)
        text = view["text"]
        for expected in (
            "rtt=18.4ms", "Quote: Bid 10.99 Ask 11.01", "18.2bps",
            "HTF (D robinhood:day:regular:split): trend_up | EMA20 above | ALIGNED",
            "Decision Brief: WAIT_NO_EDGE | LIMIT_BLSH_FAVORED | loc=52% | vol=NORMAL | rvol20=1.35 | gap=+0.25ATR",
            "Pro: HTF D trend_up aligns with setup.",
            "Con: Path blocked by PDH @ 11.5 (0.33R < 1.0R).",
            "Invalidation: IF price <= 9.9 THEN stand aside.",
            "R:R planned=0.83 close=0.92 bb=1.40",
            "NEGATIVE_EX_ANTE_RR", "PATH BLOCKED (PDH 11.5, 0.33R)",
        ):
            self.assertIn(expected, text)

        pa_panel = "\n".join(view["panels"]["PRICE ACTION"])
        for panel_token in ("Brief: WAIT_NO_EDGE | LIMIT_BLSH_FAVORED", "PATH BLOCKED PDH 11.5 0.33R", "Pro:", "Con:"):
            self.assertIn(panel_token, pa_panel)

        frame120 = format_tui(clock_frame(view, dt(T11), "WAITING", dt(T11)), width=120, height=33)
        for token in ("LIMIT_BLSH_FAVORED", "PATH BLOCKED", "RTT 18.4ms", "18.2bps"):
            self.assertIn(token, frame120)
        self.assertLessEqual(len(frame120.splitlines()), 33)
        self.assertTrue(all(visible_width(line) < 120 for line in frame120.splitlines()))

        frame80 = format_tui(clock_frame(view, dt(T11), "WAITING", dt(T11)), width=80, height=24)
        self.assertLessEqual(len(frame80.splitlines()), 24)
        self.assertTrue(all(visible_width(line) < 80 for line in frame80.splitlines()))
