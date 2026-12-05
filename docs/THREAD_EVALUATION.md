# Offline Thread evaluation

## Price benchmark

For equity benchmarks, use one regular-session Robinhood MCP tape for signal
generation, simulated fills and P&L across all strategies. In the standard
workflow Alpaca supplies news. Report missing Robinhood coverage as a data gap.

Run the bundled synthetic fixture to exercise the bars-only command:

```sh
python -m pa_lens benchmark-replay examples/pa/synthetic_double_bottom.jsonl \
  --start 2026-11-17T14:30:00Z --end 2026-11-17T14:44:00Z --cost-bps 10
```

The command expects the same canonical close timestamps as `replay`. Its window
is inclusive at the first opening time and exclusive at the end. Indicators may
use warmup bars. The benchmark starts with cash and simulates one full-capital
long or cash, using the next listed open for a decision based on a closed bar.
The last measured close liquidates any remaining position. The quoted basis
points apply per side and the report always includes 0, 10 and 25 bp. Zero-volume
bars are price marks, including in the offline hindsight bound. Exposure is the
fraction of measured bars held. Drawdown uses marked closes and the final
cost-adjusted liquidation. The oracle gap compares each strategy with the
hindsight return available under the same budget of completed round trips.

The fixed price baselines use the chart's native bar length. Alongside cash and
buy-and-hold, EMA20/50 holds while the fast average is higher, and Donchian20/10
enters above the previous 20-bar high and exits below the previous 10-bar low
using closes. MACD(12,26,9) holds when the MACD line is above its signal EMA
after at least 34 closed bars. Wilder RSI(14) enters at or below 30, exits at or
above 70, and preserves its target between those thresholds. Indicator state
carries across regular sessions, and the first measured opening can use an
eligible warmup signal.

The separately labeled price-only rule backtest feeds the existing engine
sequentially. It arms a confirmed long setup with valid geometry and an
untouched target. A following close must reach its frozen trigger before the
setup expires, hits a boundary or the engine resets. Later closes crossing the
frozen stop or target signal an exit. Its
recomputation timestamp identifies when that backtest ran. Historical news,
private Thread plans and real fills require their own provenance.

A bars-only run compares the fixed strategies and the recomputed price rule. To measure a Thread that used news and Jev, provide its archived decisions via `--db` and `--thread-id`. The benchmark makes no news or model requests. A missing decision stream has unknown performance.

The optional journal opens read-only. A versioned decision must match the
requested Thread and exact bar stream. The first possible opening follows the
actual rule receipt and its evidence cutoff. Both policies must have verified
intents by that opening. The current ledger and applicable market evidence are
checked again at the opening. An archived eligible hard stop governs both
policies, with the absence of a standalone Jev response counted separately.
A full-window return requires effective coverage at every measured opening.
Partial coverage shows intervals without a strategy return. Only the known
prefix from the requested start shows a descriptive equity mark, with no
forced liquidation or assumed restart after the gap. Legacy position-scoped
v1 rows are counted as unbound when they have no exact Thread identity.

## Paired blind judgment

```sh
.venv/bin/python -m pa_lens evaluate-thread-decisions local_data/cases.json \
  --output local_data/decision-evaluation.json
```

Freeze the case manifest and live or shadow inputs before joining labels. The
scorer reads distinct local JSON files. Collect predictions through the
existing frozen rule/model paths, and put only the permitted cutoff evidence and
candidate inventory in their inputs. Keep labels, split assignments, future
outcomes, latency goals and scoring metadata in the offline evaluation files.

- **Manifest object** `schema` is `pa-lens/thread-judgment-cases-v1`. Provide
  `versions` with frozen values for `rule`, `jev_v1`, `jev_full` and `jev_compact`,
  `tune_from` and `holdout_from` as ET dates, `labels_file` and `predictions_file`
  relative to the manifest, and `cases` as an array. `projection_inputs_file`
  identifies the independent frozen inputs needed to score the two v2 arms.
  Set `deadline_on_time_minimum` to the required on-time fraction
  greater than zero and at most one before collecting shadow results.
- **Each case** includes `case_id`, `thread_id`, `state_id`, `packet_id`,
  `plan_revision`, `question_version`, evidence `as_of`, response
  `decision_cutoff`, `horizon` (`intraday` or `swing`), `source`, `coverage`,
  `provenance` (`observed`, `historical` or `synthetic`), `event_roots`,
  `evidence` (`id`, `visible_at`) and ordered `candidates` (`id`, `action`,
  `evidence_ids`, `interrupt`). Optional `arm_bindings` pins `packet_id` and
  `question_version` for an arm with a distinct immutable packet. A mapped v1
  prediction requires independent proof that it used the same applicable
  evidence and position. Optional `protected_candidate_id` supplies the
  immediate hard rule. Optional `change_id` and `change_at` identify a
  correction episode across later samples. Optional `event_version`,
  `published_at`, `received_at` and `deadline_at` describe observed timing.
  Put syndicated copies and revisions under a shared event root, or supply
  overlapping root aliases when a case links multiple events.
- **Label array** Provide `case_id`, `acceptable_candidate_ids`,
  `abstention_acceptable` and `should_interrupt`. Use optional
  `sufficient_evidence_sets` for alternative sufficient sets of evidence IDs.
  Keep rows with absent labels in the manifest to preserve their denominator.
- **Projection input array** Provide `case_id`, the compiled native `packet`,
  its precise `thread` state and the requested `model`. Freeze these before
  prediction through `pa_lens.thread_evaluation_projections.build_evaluation_projections`.
  It returns the normal runtime compact request and a full request with the
  same complete ordered candidate records and every causal evidence version
  from the packet. A full request above the transport limit is unavailable.
  The scorer reproduces both wire bodies from these inputs before loading
  blind labels.
- **Prediction array** Provide `case_id`, `arm`, `version`, `thread_id`,
  `state_id`, `plan_revision`, `packet_id`, `question_version`, `provenance`
  (`archived`, `synthetic` or `recomputed`), `status`, `candidate_id` when
  selected, and `evidence_ids` when separately captured. The two Jev v2 arms
  supply `request_body` as the exact canonical UTF-8 JSON text retained at
  submission and `projection_hash` as the SHA-256 of those bytes. The optional
  `candidate_inventory` is supplementary. The scorer checks archived bytes
  against the reproducible legal body, including complete candidate fields
  and order. Preserve `available_at`, `requested_at`, `responded_at`,
  `rendered_at`, `tokens`, `cost_usd` and `shadow` where measured. An explicit
  `abstained` result is different from `missing`, `timeout`, `stale`,
  `invalid`, `interrupted` or `pending`.

Event families and ET days form transitive groups before the chronological
split. A family spanning a boundary moves the boundary back to protect the
later split. Synthetic samples stay separate. The report uses identical
common-covered cases for all four arms and also counts excluded cases per arm.
Missed-alert rates use the cases requiring alerts. False-interruption rates
use cases that should stay quiet. Wrong-abstention rates use cases where
abstention is unacceptable. Uncertainty intervals bootstrap whole groups. Observed source-to-receipt,
receipt-to-render and model timing use actual timestamps. Deadline attainment
uses every observed deadline-bearing sample. Only correctly bound, eligible
shadow results with actual renders count toward the rollout threshold. The one-second source-to-render target
reports the measured denominator alongside missing timestamps and timeouts.
An empty sample yields unknown timing and keeps the product on the rule and
research path.

## CEO leadership events in a trading plan

A Thread can specify material issuers and trusted announcement publishers inside its plan. For example, the following field watches one public issuer in a sector ETF plan.

```json
{
  "interruption_policy": {
    "leadership_risk": {
      "issuers": {"NVDA": ["NVIDIA"]},
      "announcement_publishers": ["fiscal.ai"]
    }
  }
}
```

The router requires a matching provider ticker and an issuer-subject English headline. It recognizes reports that a CEO removal is under discussion, explicit CEO departures, and issuer-announced reinstatements. The configured publisher can attribute an announcement to the issuer. That attribution is distinct from independent first-party verification. Planned succession, ordinary articles referring back to the departure, and political pressure for reinstatement do not lift or create the restriction.

A rumor is a watch item. A qualifying departure persists across ordinary news and session boundaries. While the event is active the rule defers new long entries. For a held long it recommends an exit review, and Jev can select that exit, explicitly retain the holding under review, or abstain. A valid explicit expiry, withdrawal, correction or qualifying reinstatement updates the restriction. A lifted restriction permits the original price setup to be evaluated again. Hard stops, closed or expired Threads and price-basis reconciliation retain precedence. Alerts are advisory. The historical long/cash simulator interprets an eligible exit as full liquidation.

Event status, issuer, attribution, exposure, version, public or observed visibility time, and decisive evidence ID are part of the decision. The public issuer tag route can be used with an explicitly enabled live Thread and permitted transport sources. A private holdings join or a backfill receipt retains its own outbound restrictions. Plans without this policy retain their existing behavior.
