# Security and Safety

Status: Current

> The system has paper, demo, and a pinned real-money lane. This document covers what must stay true for all three.

---

## Secrets

- `.env`, credentials, and account data stay local and gitignored.
- The live account id lives only in `settings.live.json`, which is gitignored. Never put it in the tracked `settings.json`, docs, fixtures, or logs.
- No `ssid`, session token, balance id, or account identifier belongs in `settings.json`, `asset_names.json`, docs, fixture files, or logs.
- Captured frames are sensitive: they can contain account context. Treat `data/` and any fixture as private until reviewed.
- Broker credentials come from the live browser session or an OS secret store, never from the repository.

A leak checklist before any commit touching `data/`, fixtures, or docs:

1. No `ssid` value in plaintext.
2. No account or balance identifiers.
3. No absolute paths containing a username in committed docs.
4. No raw frame dumps containing session context.

---

## Trading Safety

`settings.mode` selects the lane. `paper` cannot move money. `demo` sends Blitz
orders to the **demo** balance only. `live` sends real orders to the balance id
pinned in `settings.live.json` and refuses to start without
`--i-understand-live`.

Controls in place:

| Control | Implementation |
|---|---|
| Kill switch | `execution.kill_switch_path`, checked by the guard, the client, and the runner before connect |
| Journal-before-send | `IQClient` fsyncs the intent before the frame leaves (live writes `data/trade/live-orders.jsonl`) |
| At-most-once | No retry of a `buy`; a timeout halts the lane |
| Caps | Fixed stake by default; optional payout-aware martingale ladder (disabled by default, 86% floor, configurable `max_level`, `on_bust=reset` default, `halt_scope=lane|account` for `halt`, full exposure warned); one open position; payout floor; solvency check against the current rung |
| Pinned account | `execution.live_balance_id` must match exactly; a demo or wrong-type balance is refused |
| Reconcile on start | An open position is adopted; an unidentifiable one halts |
| Live scope | The package manifest must say `promotion_scope: live` in live mode |
| Audit log | Broker journal, run events, trades, report, persistent UTC-day ledger |

There is **no daily-loss or session cap** in live; that is an explicit owner
decision, not a default. `data/trade/live-ledger/{UTC-day}.json` records every
settlement and survives restarts. Do not add a second account, a fallback
balance, or an automatic retry.

Martingale is opt-in (`execution.martingale.enabled`) and per-asset persistent
in `data/trade/martingale-state.json`; by default a bust resets only that asset
lane to level 1, while `on_bust=halt` supports `halt_scope: "lane"` (halt only
that lane, persisted) or `"account"` (shared guard halts every lane). The broker
client's `max_stake` is raised only to the ladder maximum, and any rung the
balance cannot cover is refused.

---

## Platform and Legal

- Automating trade placement may violate IQ Option's terms of service.
- Realistic consequences include account restriction and voided profits.
- Binary options are restricted or prohibited in many jurisdictions.
- This is a research project, not financial advice.

Verify eligibility and platform rules before any real-money use.

---

## Data Safety

- `data/` is local and gitignored.
- `asset_names.json` and the captured frame logs are tracked provenance; do not put account data in either.
- A dataset store keeps training data for a long time; review it before sharing or exporting.

---

## Failure Modes That Matter

| Failure | Consequence | Mitigation |
|---|---|---|
| Duplicate order send | Two real positions | At-most-once + intent journal |
| Order sent without a record | Unaccounted position | Journal before send |
| Stale artifact loaded | Confident wrong decisions | Manifest pins and fail-closed validation |
| Warmup faked with history | Signals on unready context | Live-only warmup rule |
| Silent feed stall | Decisions on stale prices | Heartbeat staleness counters |

---

## Related Documentation

- [Configuration](03_CONFIGURATION.md) — secrets handling
- [Model Validation](09_MODEL_VALIDATION.md) — the live gate
- [IQ Option API](19_IQ_OPTION_API.md) — caps, journal, reconcile rules

---

*Last updated: 2026-12-12*
