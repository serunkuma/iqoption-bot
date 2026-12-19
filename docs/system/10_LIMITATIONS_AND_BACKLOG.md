# Limitations and Backlog

Status: Current

> What does not work, what is unverified, and what to fix first. A limitation listed here is a known gap, not an excuse.

---

## Hard Limitations

| Limitation | Consequence |
|---|---|
| Live has no loss cap | The owner chose it; the per-account persistent day ledger (`data/trade/{account}-ledger/`, with `by_asset`) is the only daily record. A bad run can exhaust the account |
| `live1` runs five lanes with five concurrent fixed-$1 positions | Five simultaneous Blitz positions on one login have never been exercised; the live `positions` reply has not been captured with an open entry |
| Four live packages lack live-tick validation | Gold, SPX, oil, and DXY v4 packages were promoted to `promotion_scope: live` by owner authorization for `live1`; their evidence is synthetic holdout only, not live-tick edge |
| Manual signal set is not committed as an account default | `config/manual/` is wired and tested, but selecting manual is a per-account `signal_set` edit (or `settings.test.json`); manual mode is hard-gated by probability bands and requires playbook `shadow`/`enforce` |
| No validated IQ-trained artifact | v4 packages on US2000 are synthetic-trained and paper-scope/live-scope pinned; no live-tick validated edge exists |
| 5s bars are structure, not ticks | Training event corpora use synthetic ticks generated from stored 5s bars; they preserve bar OHLC but are not observations. Live ticks are collected separately |
| Live tick corpus is fresh | `data/ticks` starts when a lane first runs; nothing before that can be recovered |
| One chart per lane | The page only streams `candle-generated` for the chart that is open, so every traded asset needs its own tab and every lane idles when its chart is closed |
| Session-bound instruments | The `-op` / `:N` family only streams during exchange hours; use an `-OTC` twin outside the session (and measure its tick size) |
| Tick sizes are lane facts | A new lane's `min_tick_size`/`pip_size` must be measured from its own live ticks; a wrong value quietly distorts tick profiles |
| Frame semantics partly unverified | Tick cadence and completeness are approximate; payload `volume` is not verified traded volume |
| No demonstrated edge | Every metric so far is a baseline or a wiring check |
| Expanded expiries are tabled, not implemented | 2/3/5-minute expiries do not exist in event/v6/v4/v5 playbook paths; fixed 60-second Blitz only |
| True bid/ask and volume are not captured yet | Tick store `bid`/`ask` currently equal `price`; no volume column; expanded v5 capture planned (OTC assets have no volume; `BTCUSD_op` is the only non-OTC asset without volume) |
| v4 demo-watch branch is not validated | 17 assets / 127 families (39 watch, 88 excluded), `insufficient_validation`, `production_ready=false`, adjusted p=1.0 over 9,860 rules |
| v5 Playbook + Scorecard is planning-only | No v5 playbook bundle/runtime; must beat v4 on matched untouched evidence first |
| Signal Engine v6 is demo-watch ready and has a scoped tournament3 live pilot, not an edge | `signal_v6` manual v4 parity and paper-scope native trained packages exist, but all packages are `insufficient_validation`; only `live_pilot_accounts: ["tournament3"]` is allowed on live and unlisted accounts remain fail-closed |

---

## Documentation Debt

- None currently blocking; the checker enforces status labels, links, reachability, and stale references.

---

## Capability Backlog

| Item | Priority | Blocked by |
|---|---|---|
| Accumulate live ticks long enough for a live-validated event package | critical | nothing (runs write `data/ticks`) |
| Measure the real tick quantum for any new asset | high | one run to populate `data/ticks/{asset}` |
| Live-tick evaluation for the four promoted live packages | high | live tick sessions, evaluation |
| Select/manual-review workflow for the `manual` signal set on an account | medium | operator choice; band hard gate already active |
| Daily loss / session caps | medium | explicit risk decision |
| Per-account manual/trained account matrix and automated selection | medium | config edits; signal sets are already per account |
| Production verification of five simultaneous positions | medium | first five-lane demo/live session |
| Signal Engine v6 production/live evidence | high | forward demo broker labels, payout verification, support/CI/AUC gates; current v4 bundle is insufficient and all v6 trained packages are paper-scope; tournament3 OTC live pilot is explicitly unvalidated |
| V5 Playbook + Scorecard improvement branch | high | [V5 Playbook + Scorecard Context](../planning/v5-playbook-scorecard-context.md); must beat v4; v3 research branch iterates v3.1/v3.2 |
| Expanded 2/3/5-minute expiries | deferred | explicitly tabled; separate owner decision + protocol/label/payout/simulation/versioning required |
| Expanded v5 data capture: true bid/ask/spread + volume (availability-aware) | high | broker frame/field fixtures with hashes; OTC and `BTCUSD_op` volume unavailable; tick-store schema update; coverage reporting |

---

## Known Unknowns

| Unknown | Resolved by |
|---|---|
| Whether a background tab keeps streaming while unfocused | `runner.py asset-discover demo` with every chart open |
| Whether the broker rejects a duplicate `request_id` | never rely on it; routing sends to one tab |
| Whether the broker allows several simultaneous positions on one balance | first multi-lane demo/live session |
| Blitz availability and payout distribution per asset | `tools trade quote demo --asset <symbol>` |
| Whether profile features carry information on OTC | evaluation |
| Whether manual probability bands generalize after live-tick calibration | manual-run/journal review |

---

## Deliberate Non-Goals

- Hidden loss-doubling; martingale is explicit, opt-in per account, 86% floor, bounded depth, with reset/halt policy.
- Training in this repository via the donor's trainer.
- Higher-timeframe strategies.
- Portfolio-level risk sizing beyond explicit account exposure caps and optional dynamic stake caps.

---

## Improvement Ordering Rule

Fix data integrity before signal quality, and signal quality before execution speed. A faster path to a wrong decision is a regression.

---

## Related Documentation

- [Active Build Plan](../planning/active-build-plan.md)
- [Testing Strategy](05_TESTING.md)
- [Model Validation](09_MODEL_VALIDATION.md)
- [Configuration](03_CONFIGURATION.md)
- [Broker History](../data/10_BROKER_HISTORY.md)
- [Playbook Branching and Versioning Policy](../planning/playbook-branching-policy.md)
- [V5 Playbook + Scorecard Context](../planning/v5-playbook-scorecard-context.md)

---

*Last updated: 2026-12-19*
