"""Seed a local, synthetic two-Thread demonstration for the normal dashboard server."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from pa_lens.news import normalize_news
from pa_lens.rh_runtime import compute_quote_spread_telemetry
from pa_lens.robinhood import _book_snapshot
from pa_lens.service import Journal
from pa_lens.trade_threads import import_thread_events
from .thread_demo_tape import PRICE_BASIS, SESSION, SOURCE, SYMBOL, minute_bars

_DELAYED_BARS = {
    "2026-12-04T15:05:00+00:00": "2026-12-04T15:05:20Z",
    "2026-12-04T15:15:00+00:00": "2026-12-04T15:15:20Z",
}
_FRIDAY_ANCHORS = (
    ("opening", "首根 5m", "14:35:00"),
    ("before-news", "新闻可见前", "15:01:04"),
    ("news", "宏观新闻", "15:01:05"),
    ("pre-failure", "收盘回报前", "15:05:19"),
    ("failure", "突破失效", "15:05:20"),
    ("sale", "B 人工卖出", "15:08:00"),
    ("wick", "下影触及", "15:10:00"),
    ("protection", "A 保护复核", "15:15:20"),
    ("issuer", "公司公告", "15:24:00"),
    ("independent", "独立监测", "15:26:00"),
)
_MONDAY_ANCHORS = (
    ("before-correction", "更正可见前", "14:35:04"),
    ("correction", "公告更正", "14:35:05"),
)


def _release(article_id, headline, published, visible, *, publisher="Synthetic issuer",
             role="primary", **metadata):
    row = dict(id=article_id, headline=headline, source=publisher,
               symbols=[SYMBOL], created_at=published, assumed_visible_at=visible,
               source_role=role, **metadata)
    return normalize_news(row, source="synthetic_demo_wire", symbol=SYMBOL, mode="synthetic",
                          received_at=visible, holdings=())


def evidence_rows():
    quote_at = "2026-12-04T15:00:57Z"
    quote = dict(symbol=SYMBOL, bid_price="101.90", ask_price="102.30", bid_size=90, ask_size=60,
                 venue_bid_time=quote_at, venue_ask_time=quote_at)
    yield dict(kind="quote", scope="symbol", symbol=SYMBOL, source="synthetic_demo_quote",
               original_id="q1", version=1, event_at=quote_at, received_at=quote_at,
               mode="synthetic", stream_key=(SOURCE, SYMBOL, "1"),
               payload={"status": "available", "timestamp_basis": "provider", "price_basis": PRICE_BASIS,
                        "quote_spread_telemetry": compute_quote_spread_telemetry([quote])[SYMBOL],
                        "raw": {"quote": quote}})
    yield _release("rates", "Federal Reserve rate decision · 模拟利率路径超出预期",
                   "2026-12-04T15:01:00Z", "2026-12-04T15:01:05Z",
                   event_kind="macro", event_family="demo-rate-path", origin_id="demo-rate-release",
                   credibility="primary", strength="material", expectation="unchanged path",
                   expectation_source="synthetic consensus")
    initial = "2026-12-04T15:23:50Z"
    incident = dict(event_family="demo-service-incident", event_kind="customer_outage",
                    origin_id="issuer-service-status", strength="material", claim_id="customer-impact")
    yield _release("issuer-status", "模拟公司公告 · 客户服务受到中断影响", initial,
                   "2026-12-04T15:24:00Z", thesis_effect="challenges", **incident)
    yield _release("monitor-status", "模拟独立探针 · 检测到集群故障，客户影响待核实",
                   "2026-12-04T15:25:50Z", "2026-12-04T15:26:00Z",
                   publisher="Synthetic independent monitor", role="independent",
                   event_kind="customer_outage", event_family="demo-service-incident",
                   origin_id="monitor-cluster", claim_id="cluster-errors", thesis_effect="unknown")
    yield _release("issuer-status", "模拟更正 · 故障限于内部测试集群，客户服务未受影响",
                   initial, "2026-12-07T14:35:05Z", updated_at="2026-12-07T14:35:00Z",
                   correction=True, thesis_effect="unchanged", **incident)


    # Invented, provider-shaped ladder from the same instant as the wide BBO.
    # Other anchors have no fresh depth; the model packet must express that.
    book = dict(symbol=SYMBOL, venue="Synthetic demo", updated_at=quote_at,
                bids=[dict(price=round(101.90 - n / 100, 2), quantity=90 + 2 * n) for n in range(7)],
                asks=[dict(price=round(102.30 + n / 100, 2), quantity=60 + 3 * n) for n in range(7)])
    yield dict(kind="level2", scope="symbol", symbol=SYMBOL, source="synthetic_demo_depth",
               original_id="book1", version=1, event_at=quote_at, received_at=quote_at,
               mode="synthetic", stream_key=(SOURCE, SYMBOL, "1"), payload=_book_snapshot(book))


def seed(directory):
    """Replay invented market data with two deterministic simulated delivery delays."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "synthetic-googl.sqlite3"
    journal = Journal(path)
    try:
        # Seed bars before there are any private plans. This tape belongs to this demo.
        for bar in minute_bars():
            assumed = _DELAYED_BARS.get(bar["time"], bar["time"])
            journal.ingest(bar, historical_import=True, synthetic_known_at=assumed)
        import_thread_events(journal.conn, Path(__file__).with_name("synthetic_thread_ledger.jsonl"))
        for evidence in evidence_rows():
            if evidence["kind"] == "news":
                evidence["received_at"] = datetime.now(timezone.utc)
            journal.append_evidence(evidence)
    finally:
        journal.close()
    provenance = directory / "market-provenance.json"
    provenance.write_text(json.dumps({SOURCE: {"price_basis": PRICE_BASIS}}, indent=2) + "\n",
                          encoding="utf-8")
    anchors = {}
    for session, points in ((str(SESSION), _FRIDAY_ANCHORS), ("2026-12-07", _MONDAY_ANCHORS)):
        destination = directory / f"replay-anchors-{session}.json"
        values = [dict(id=ident, label=label, as_of=f"{session}T{when}Z") for ident, label, when in points]
        destination.write_text(json.dumps(values, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        anchors[session] = str(destination)
    return dict(database=str(path), provenance=str(provenance), replay_session=str(SESSION),
                replay_anchors=anchors, symbol=SYMBOL, mode="synthetic")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=Path("local_data/thread-demo"))
    print(json.dumps(seed(parser.parse_args().dir), indent=2))
