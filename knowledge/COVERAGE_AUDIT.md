# Coverage gap audit / 覆盖缺口审计

2026-11-18. Starting inventory: 28 curated cards, not a complete PA ontology. The audit compared these with actual public official glossary entries, reviewed public sample material and CME foundations; another research contributor independently audited practical execution/product-management gaps. No new pattern code was requested or changed.

## Added after checking primary evidence

- Foundations: support/resistance; swing structure; Always In; breakout/follow-through; pullback/flag; microchannel; ii/ioi; final flag; multi-timeframe context; trend/channel lines; tight trading ranges.
- Practical boundaries: order trigger versus fill; SOXL/instrument transfer; session/liquidity; premise failure; scaling/exit policy.
- Source acquisition: Brooks official glossary direct HTTP succeeded despite web open 403. Only named entries read, not the whole page. CME support/resistance lesson text read, embedded video not watched. Practical-source scope and access details are preserved per registry entry, including search-returned official transcripts.
- Tight channel and microchannel are no longer identical aliases. Swing pivots and paper execution have partial code mappings; the other new cards do not pretend that nearby existing features implement the concept.

## Claim layers

Every card now explicitly labels `research_conclusion` as source-grounded paraphrase, `engineering_interpretation` as project synthesis (not the author's prescribed algorithm), and `open_questions` as unverified research questions. Counterexamples include original logical cautions and source examples, not automatically measured frequencies. The user permits supplementing from general knowledge; this pass could substantiate the selected gaps using primary material, so no unsupported general-knowledge definition was needed. That permission is not a reason to manufacture citations or label hypotheses as official doctrine.

## Still open, not silently completed

- Full H1–H4/L1–L4 reset rules and all inside/outside edge cases; complete MTR/final-flag variants and independently labeled charts.
- True continuous audiovisual review. Five public samples have complete caption review but only sampled frames and no heard audio; paid chapters remain unreviewed.
- News/calendar point-in-time verification; auction/open/close mechanics; exchange halts/LULD; spread, impact and borrow/short constraints.
- Dedicated tick-failure examples and near-miss execution studies. Participant intent cannot be recovered from OHLC.
- Volume/VWAP/order-flow as separate traditions, rather than mislabeling them Brooks rules.
- Triangle, ledge, broad-channel and spike-and-channel families deserve separate cards with more examples. Glossary lookup alone is not full operational mastery.
- Cross-instrument, session, corporate-action and cost-aware out-of-sample validation; known SOXL days used during design are not blind evaluation.

This audit prioritizes useful missing foundations and safety boundaries, not an assertion that all PA knowledge has now been collected. A card is a research entry, not an automatic development ticket or a validated trading recommendation.

## 2026-12-04 expansion: 44 -> 56 cards (26 -> 29 sources)

Following the 2026-11-18 backlog above, 12 additional curated cards were added to `knowledge/concepts.json` after verifying existing reviewed PDFs/transcripts and directly reading the full text of selected public manual/glossary and OIC references:

- Pattern & counting structures: `wedge` (general three-push wedge & wedge flag, explicitly kept distinct from `parabolic-wedge`), `triangle-and-ledge` (converging/expanding triangles and equal-extreme ledges), `bar-counting-h1-h4` (H1–H4 / L1–L4, ABC two-legged pullbacks, and reset boundary caveats).
- Market cycle & channel context: `spike-and-channel`, `broad-channel`, `small-pullback-trend`, `always-in-flip`.
- Execution, magnet & cross-instrument boundaries: `range-location-blsh` (Buy Low / Sell High / Scalp and avoiding the middle third), `limit-vs-stop-market`, `magnets-and-vacuum`, `disappointment-and-management` (disappointment breakeven exit, scalp-vs-swing trade-offs, trailing stops), and `stocks-gap-and-options-bridge` (US equity overnight gaps rewriting actual risk, daily-reset 3x ETF compounding divergence, LEAPS/OCC corporate-action cycles, and debit vertical spread payoff caps/pin risk).
- Source review updates: added `brooks-stop-orders`, `oic-bull-call-spread`, and `oic-leaps` (full page text read 2026-12-04); expanded `brooks-ten` to full-page-text review and `brooks-glossary-selected` to include `disappointment bar`, `High/Low 1-4`, `scalp`/`swing trade`/`scratch`, `Small Pullback Bull/Bear Trend`, `spike and channel`, `stair`/`shrinking stairs`, `trailing a stop`, `vacuum`, and `wedge flag`/`wedge reversal`.
- Code mapping boundaries: `wedge` maps strictly to `pa_lens/advanced.py` (`AdvancedDetector._wedge; AdvancedDetector._wedge_lifecycle`, `experimental_candidate_only`), without conflating generic three-push pivots with `parabolic-wedge` (`not_implemented`). `magnets-and-vacuum` maps only to level enumeration in `pa_lens/context_summary.py` (`_level_candidates; _key_levels`, `experimental_observation_only`) with no vacuum detection. The remaining 10 new cards are explicitly `not_implemented` in `pa_lens/` (`bar-counting-h1-h4` notes that `AdvancedDetector._attempts` stops at strict H1/H2/L1/L2 and skips outside bars).

## Remaining boundaries after the 56-card pass

- Counting/reset edge cases (`bar-counting-h1-h4`): public sources still leave exact reset triggers (1-tick extreme break vs close break vs minimum swing distance), equal highs/lows, outside-bar intrabar paths, and multi-level ABC leg boundaries unresolved without independent chart annotations.
- Context/channel calibration: objective thresholds separating `tight-channel`, `small-pullback-trend`, `broad-channel`, `always-in-flip`, and `spike-and-channel` stages across 1-minute, 5-minute, and daily bars remain uncalibrated.
- Execution/order-regime boundaries: `limit-vs-stop-market`, `range-location-blsh`, `disappointment-and-management`, and `magnets-and-vacuum` remain conceptual or level-listing guidance; queue position, limit non-fills, and break-even/trailing triggers require independent cost-aware evaluation.
- Options & overnight gap mechanics (`stocks-gap-and-options-bridge`): bid-ask spread width, simultaneous two-leg spread fills, early assignment on ex-dividend dates, LULD/auction rules, and out-of-sample PA-to-options mapping remain unverified in historical OHLCV datasets.
- Media & course coverage: paid Brooks chapters remain unreviewed, and the 5 public video samples remain caption-plus-sampled-frame reviews (0/5 continuous audiovisual reviews).

## Integrated code audit, 2026-12-05

The December 4 mapping counts above describe the knowledge branch before the engine merge. In the integrated checkout, the spike-and-channel rule emits a candidate. Broad channels, Always In lean and disappointment have closed-bar observations. Range thirds, order environment and the equity/options bridge have partial implementations. Dedicated small-pullback trend, triangle/ledge and full H1–H4/L1–L4 rules remain open. Each card records the audited functions, file hashes and limits. The source registry and its review dates are unchanged.
