# Security and Safety

Status: Current

> The system has no broker order path today. This document covers what must stay true before one exists.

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

The current lane is paper. It records intent and outcome; it cannot move money.

Before a broker order path exists, all of the following are prerequisites:

| Control | Requirement |
|---|---|
| Kill switch | One flag, checked immediately before send and on every broker event |
| Journal-before-send | Intent is fsync'd before the frame leaves |
| At-most-once | No retry of a `buy` frame, ever |
| Caps | Max amount, max open trades, trades per session, daily loss |
| Reconcile on start | An unknown open position halts the lane |
| Demo first | The first order path targets the demo account only |
| Audit log | Every send, response, and settlement recorded |

No control above exists yet. Do not add a live order path without them.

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
- `pocket_core/` and its manifest are tracked provenance; do not put account data there.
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
