# Security and Safety

Status: Current

> The system has a demo broker order path. This document covers what must stay true before a real-money path exists.

---

## Secrets

- `.env`, credentials, and account data stay local and gitignored.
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
orders to the **demo** balance only; real-money execution is rejected.

Demo controls in place:

| Control | Implementation |
|---|---|
| Kill switch | `execution.kill_switch_path`, checked by the guard and the client |
| Journal-before-send | `IQClient` fsyncs the intent before the frame leaves |
| At-most-once | No retry of a `buy`; a timeout halts the lane |
| Caps | Fixed stake, one open position, payout floor |
| Reconcile on start | An open position is adopted; an unidentifiable one halts |
| Demo first | Balance type 4 only; `demo_only` is required |
| Audit log | Broker journal, run events, trades, report |

There is no daily-loss or session cap in the first demo lane; that is a
deliberate default, not a gap to fill silently. Do not add a real-money path
without the validation gate, a daily loss limit, and an explicit review.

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
