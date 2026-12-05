import json
from datetime import datetime, timezone
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pa_lens.robinhood import RobinhoodError, RobinhoodProvider, open_robinhood


def bar(time, *, interpolated=False, high="11"):
    return {"begins_at": time, "open_price": "10", "high_price": high,
            "low_price": "9", "close_price": "10.5", "volume": 100,
            "session": "reg", "interpolated": interpolated}


class Stub:
    def __init__(self, rows=(), fail=None):
        self.rows = rows
        self.calls = []
        self.fail = fail

    def __call__(self, tool, args):
        self.calls.append((tool, args.copy()))
        if self.fail:
            raise RuntimeError(self.fail)
        if tool == "get_equity_quotes":
            rows = [{"quote": {"symbol": symbol, "last_trade_price": "10"}}
                    for symbol in args["symbols"]]
        else:
            rows = [{"symbol": symbol, "bounds": args["bounds"],
                     "interval": args["interval"], "bars": list(self.rows)}
                    for symbol in args["symbols"]]
        return {"structuredContent": {"data": {"results": rows}}}


class RobinhoodTests(unittest.TestCase):
    def provider(self, stub):
        return RobinhoodProvider(stub, descriptors={"get_equity_historicals": {"inputSchema": {}},
                                              "get_equity_quotes": {"inputSchema": {}}},
                                 clock=lambda: datetime(2026, 11, 17, 15, 3, tzinfo=timezone.utc))

    def fetch(self, stub, **kwargs):
        return self.provider(stub).fetch(["SOXL"], "2026-11-17T15:00:00Z",
                                         "2026-11-17T15:06:00Z", interval="minute", **kwargs)

    def test_price_books_batches_and_partial_delivery(self):
        calls = []
        def transport(tool, args):
            self.assertEqual(tool, "get_equity_price_book")
            calls.append(args["symbols"])
            bid = [{"price": "10.00", "quantity": 42}]
            ask = [{"price": "11.00", "quantity": 73}]
            books = [dict(symbol=s, updated_at="2026-11-17T10:03:00-05:00",
                          bids=[] if s == "B" else bid,
                          asks=[] if s in {"B", "C"} else bid if s == "E" else ask)
                     for s in args["symbols"] if s != "D"]
            errors = [{"symbol": "D", "error": "market closed"}] if "D" in args["symbols"] else []
            body = {"data": {"books": books, "errors": errors}}
            if len(calls) == 1:
                return {"structuredContent": body}
            return {"content": [{"type": "text", "text": json.dumps(body)}]}

        provider = RobinhoodProvider(transport)
        result = provider.price_books(["A", "B", "C", "D", "E"])
        self.assertEqual(calls, [["A", "B", "C", "D"], ["E"]])
        self.assertEqual(list(result["books"]), ["A", "B", "C", "E"])
        self.assertEqual(result["errors"]["D"]["error"], "market closed")
        self.assertEqual(result["books"]["A"]["status"], "available")
        self.assertEqual(result["books"]["B"]["status"], "unavailable")
        self.assertEqual(result["books"]["C"]["reason"], "one_sided_book")
        self.assertEqual(result["books"]["E"]["status"], "available")  # locked
        self.assertEqual(result["books"]["A"]["raw"]["bids"], [{"price": "10.00", "quantity": 42}])
        self.assertEqual(result["books"]["A"]["event_at"], "2026-11-17T15:03:00+00:00")
        self.assertEqual(len(result["books"]["A"]["snapshot_sha256"]), 64)
        self.assertEqual(len(result["batches"][0]["response_sha256"]), 64)
        with self.assertRaises(ValueError):
            provider._call("get_equity_price_book", {"symbols": ["A", "B", "C", "D", "E"]})

    def test_failed_price_book_batch_does_not_discard_successful_batch(self):
        def transport(tool, args):
            if len(args["symbols"]) == 4:
                raise RuntimeError("offline")
            return {"data": {"books": [{"symbol": "QQQ", "updated_at": "2026-11-17T15:03:00Z",
                                        "bids": [], "asks": []}]}}
        result = RobinhoodProvider(transport).price_books(["A", "B", "C", "D", "QQQ"])
        self.assertEqual(set(result["errors"]), {"A", "B", "C", "D"})
        self.assertEqual(result["books"]["QQQ"]["reason"], "empty_book")
        self.assertIsNotNone(result["batches"][1]["response_sha256"])

    def test_crossed_price_book_keeps_raw_levels(self):
        raw = {"symbol": "QQQ", "updated_at": "2026-11-17T15:03:00Z",
               "bids": [{"price": "11", "quantity": 2}], "asks": [{"price": "10", "quantity": 3}]}
        provider = RobinhoodProvider(lambda tool, args: {"data": {"books": [raw]}})
        book = provider.price_books(["QQQ"])["books"]["QQQ"]
        self.assertEqual(book["status"], "unavailable")
        self.assertEqual(book["reason"], "crossed_book")
        self.assertEqual(book["raw"], raw)

    def test_final_interpolation_and_provenance(self):
        stub = Stub([bar("2026-11-17T15:00:00Z"), bar("2026-11-17T15:01:00Z", interpolated=True),
                     bar("2026-11-17T15:02:00Z", high="8"), bar("2026-11-17T15:03:00Z")])
        result = self.fetch(stub)
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.bars[0].time, "2026-11-17T15:01:00+00:00")
        self.assertEqual(result.bars[0].source, result.source)
        self.assertEqual(result.source, "robinhood:minute:regular:split")
        self.assertEqual(result.quality["interpolated"], 1)
        self.assertEqual(result.quality["invalid"], 1)
        self.assertEqual(result.quality["incomplete"], 1)
        self.assertEqual(result.quality["interpolated_opens"], {"SOXL": ["2026-11-17T15:01:00+00:00"]})
        self.assertEqual(len(result.raw_records), 4)
        self.assertEqual(len(result.batches[0]["schema_sha256"]), 64)

    def test_caps_and_only_known_requests(self):
        stub = Stub()
        provider = self.provider(stub)
        result = provider.fetch([f"A{i}" for i in range(11)], "2026-11-01T00:00:00Z",
                                "2026-11-09T00:00:00Z", interval="minute", bounds="24_7")
        self.assertEqual(len(result.batches), 6)
        for tool, args in stub.calls:
            self.assertEqual(tool, "get_equity_historicals")
            self.assertLessEqual(len(args["symbols"]), 10)
            dt = datetime.fromisoformat(args["end_time"]) - datetime.fromisoformat(args["start_time"])
            self.assertLess(dt.total_seconds(), 5000 * 60)
        with self.assertRaises(ValueError):
            provider.fetch(["SOXL"], "2026-11-01T00:00:00Z", "2026-11-09T00:00:00Z",
                           interval="banana")
        with self.assertRaises(ValueError):
            provider.fetch(["SOXL"], "2026-11-01T00:00:00Z", "2026-11-09T00:00:00Z",
                           interval="5minute", adjustment_type="all")
        with self.assertRaises(ValueError):
            provider._call("place_equity_order", {})
        with self.assertRaises(ValueError):
            provider._call("get_equity_quotes", {"symbols": ["SOXL"], "account_number": "123"})
        self.assertEqual(len(stub.calls), 6)
        quote = provider.quotes(["SOXL"])
        self.assertEqual(stub.calls[-1], ("get_equity_quotes", {"symbols": ["SOXL"]}))
        self.assertEqual(quote.raw_records[0]["quote"]["symbol"], "SOXL")

    def test_exact_duplicates_and_conflict(self):
        x = bar("2026-11-17T15:00:00Z")
        result = self.fetch(Stub([x, x.copy()]))
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.quality["duplicates"], 1)
        with self.assertRaisesRegex(RobinhoodError, "CONFLICT"):
            self.fetch(Stub([x, dict(x, volume=200)]))

    def test_inclusive_chunk_seam_deduped_and_safe_at_exclusive_end(self):
        x = bar("2026-11-04T11:19:00Z")  # exact 4,999-minute boundary
        y = bar("2026-11-04T11:20:00Z")
        z = bar("2026-11-04T11:21:00Z")
        provider = self.provider(Stub())
        def fetch(tool, args):
            rows = [r for r in (x, y, z) if datetime.fromisoformat(args["start_time"]) <=
                     datetime.fromisoformat(r["begins_at"].replace("Z", "+00:00")) <=
                     datetime.fromisoformat(args["end_time"])]
            return Stub(rows)(tool, args)
        provider = RobinhoodProvider(fetch, clock=provider._clock)
        result = provider.fetch(["SOXL"], "2026-11-01T00:00:00Z", "2026-11-04T11:21:00Z",
                                interval="minute")
        self.assertEqual([b.time for b in result.bars],
                         ["2026-11-04T11:20:00+00:00", "2026-11-04T11:21:00+00:00"])
        self.assertEqual(result.quality["duplicates"], 1)
        self.assertEqual(result.quality["out_of_range"], 1)

    def test_omitted_interpolation_accepted_by_default_and_rejected_when_strict(self):
        row = bar("2026-11-17T15:00:00Z")
        del row["interpolated"]
        default = self.fetch(Stub([row]))
        self.assertEqual(len(default.bars), 1)
        self.assertEqual(default.source, "robinhood:minute:regular:split")
        self.assertEqual(default.bars[0].source, default.source)
        self.assertEqual(default.quality["interpolation_omitted"], 1)
        self.assertEqual(default.quality["omitted_emitted"], 1)
        self.assertEqual(default.quality["interpolation_unknown"], 0)
        self.assertEqual(default.quality["interpolation_omitted_opens"], {"SOXL": ["2026-11-17T15:00:00+00:00"]})
        self.assertEqual(default.bar_provenance[0]["interpolation"], "omitted")
        self.assertEqual(default.bar_provenance[0]["quality"], "INTERPOLATION_OMITTED")
        strict = self.fetch(Stub([row]), strict_interpolation=True)
        self.assertFalse(strict.bars)
        self.assertEqual(strict.source, default.source + ":strict_interpolation")
        self.assertEqual(strict.quality["interpolation_omitted"], 1)
        self.assertEqual(strict.quality["omitted_emitted"], 0)
        self.assertEqual(strict.quality["interpolation_unknown"], 0)
        self.assertEqual(strict.quality["no_usable_symbols"], ["SOXL"])
        self.assertEqual(len(strict.raw_records), 1)
        with self.assertRaisesRegex(ValueError, "boolean"):
            self.fetch(Stub([row]), strict_interpolation="yes")

    def test_malformed_or_true_interpolation_always_rejected(self):
        omitted = bar("2026-11-17T15:00:00Z")
        del omitted["interpolated"]
        filled = bar("2026-11-17T15:01:00Z", interpolated=True)
        malformed_none = dict(bar("2026-11-17T15:02:00Z"), interpolated=None)
        malformed_str = dict(bar("2026-11-17T15:02:00Z"), interpolated="false")
        result = self.fetch(Stub([omitted, filled, malformed_none]))
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.bars[0].time, "2026-11-17T15:01:00+00:00")
        self.assertEqual(result.quality["interpolated"], 1)
        self.assertEqual(result.quality["invalid"], 1)
        self.assertEqual(result.quality["omitted_emitted"], 1)
        self.assertEqual(result.quality["interpolation_unknown"], 0)
        str_result = self.fetch(Stub([malformed_str]))
        self.assertFalse(str_result.bars)
        self.assertEqual(str_result.quality["invalid"], 1)

    def test_regular_session_and_minute_alignment(self):
        result = self.fetch(Stub([dict(bar("2026-11-17T15:00:00Z"), session="pre"),
                                  bar("2026-11-17T15:01:01Z")]))
        self.assertFalse(result.bars)
        self.assertEqual(result.quality["invalid"], 2)

    def test_receipt_time_cannot_promote_bar(self):
        times = iter(datetime.fromisoformat("2026-11-17T15:" + t + "+00:00")
                     for t in ("01:00", "01:04", "02:01"))
        provider = RobinhoodProvider(Stub([bar("2026-11-17T15:00:00Z"), bar("2026-11-17T15:01:00Z")]),
                                     clock=lambda: next(times))
        result = provider.fetch(["SOXL"], "2026-11-17T15:00:00Z", "2026-11-17T15:02:00Z")
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.quality["incomplete"], 1)
        self.assertEqual(result.batches[0]["received_at"], "2026-11-17T15:02:01+00:00")

    def test_descriptor_unavailable_blocks_before_network(self):
        stub = Stub()
        with self.assertRaisesRegex(RobinhoodError, "TOOL_UNAVAILABLE"):
            RobinhoodProvider(stub, descriptors={"get_equity_historicals": {}}).quotes(["SOXL"])
        self.assertEqual(stub.calls, [])

    def test_daily_availability_and_labels(self):
        stub = Stub([bar("2026-11-15T00:00:00Z"), bar("2026-11-16T05:00:00Z"),
                     bar("2026-11-16T00:00:00Z"), bar("2026-11-17T00:00:00Z")])
        result = self.provider(stub).fetch(["SOXL"], "2026-11-15T00:00:00Z",
                                           "2026-11-18T00:00:00Z", interval="day")
        self.assertEqual(len(result.raw_records),4)
        self.assertEqual((result.quality["invalid"],result.quality["incomplete"]), (2,1))
        self.assertEqual([(b.timeframe,b.time) for b in result.bars],[("D","2026-11-16T21:00:00+00:00")])
        self.assertEqual(result.bar_provenance[0]["session_date"],"2026-11-16")
        with self.assertRaisesRegex(ValueError, "regular"):
            self.provider(stub).fetch(["SOXL"],"2026-11-15T00:00:00Z","2026-11-18T00:00:00Z",interval="day",bounds="extended")

    def test_transport_failure_is_visible_without_raw_text(self):
        with self.assertRaises(RobinhoodError) as caught:
            self.fetch(Stub(fail="INTERACTIVE_AUTH_OR_APPROVAL_REQUIRED secret credentials"))
        self.assertEqual(str(caught.exception), "ROBINHOOD_AUTH_REQUIRED")
        self.assertTrue(caught.exception.__suppress_context__)

    def test_external_adapter_uses_only_read_entrypoint_and_closes(self):
        class InstalledAppServer:
            def __init__(self, **kwargs):
                self.tool_descriptors = {"get_equity_quotes": {},
                                         "place_equity_order": {}}

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                calls.append("close")

            def __call__(self, *args):
                raise AssertionError("legacy dispatcher must not run")

            def _read_call(self, tool, args):
                calls.append(tool)
                return Stub()(tool, args)

        calls = []
        fake_module = SimpleNamespace(CodexMarketTransport=InstalledAppServer)
        with patch("pa_lens.robinhood.importlib.import_module", return_value=fake_module) as load:
            with open_robinhood() as provider:
                self.assertEqual(provider.quotes(["SOXL"]).quality["received"], 1)
                with self.assertRaisesRegex(RobinhoodError, "TOOL_UNAVAILABLE"):
                    provider.fetch(["SOXL"], "2026-11-17T15:00:00Z", "2026-11-17T15:02:00Z")
            load.assert_called_once_with("trading_execution.transport")
        self.assertEqual(calls, ["get_equity_quotes", "close"])

    def test_unknown_schema_fails_closed(self):
        for payload in ({}, {"isError": True, "content": ["sensitive"]},
                        {"data": {"results": [{"symbol": "UNEXPECTED", "bars": []}]}}):
            provider = RobinhoodProvider(lambda *_: payload,
                clock=lambda: datetime(2026, 11, 17, 15, 3, tzinfo=timezone.utc))
            with self.assertRaises(RobinhoodError):
                provider.fetch(["SOXL"], "2026-11-17T15:00:00Z", "2026-11-17T15:02:00Z")
