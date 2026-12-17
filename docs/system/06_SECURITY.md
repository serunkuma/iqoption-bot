# Security and Safety

Status: Current

> The system has account-based paper, demo, and pinned live environments. This document covers what must stay true for all of them.

---

## Secrets

- `.env`, credentials, and tokens stay local and gitignored.
- Pinned account balance ids are intentionally committed in the tracked `settings.json` schema 5 by owner decision (`demo` 108121381; `live1` pinned real id). Never put credentials, session tokens, or SSIDs there.
- `settings.test.json` is a local gitignored full-copy sandbox selected by runner `--test`; do not commit it and do not use it for production records.
- No `ssid` or session token belongs in `settings.json`, `asset_names.json`, docs, fixture files, or logs.
- Captured frames are sensitive: they can contain account context. Treat `data/` and any fixture as private until reviewed.
- Broker credentials come from the live browser session or an OS secret store, never from the repository.

A leak checklist before any commit touching `data/`, fixtures, or docs:

1. No `ssid` value in plaintext.
2. No credentials or session tokens.
3. No absolute paths containing a username in committed docs.
4. No raw frame dumps containing session context.

---

## Trading Safety

The account command selects the environment: `runner.py demo` sends demo Blitz orders; `runner.py live1` sends real orders on `live1`'s pinned balance id. There is no confirmation flag by owner decision. `--paper` settles locally using the account's lanes/risk; `--signal-only` journals signals/risk without orders; both are explicit mutually exclusive modifiers.

Controls in place:

| Control | Implementation |
|---|---|
| Kill switch | Global `execution.kill_switch_path` (`data/trade/KILL`) plus optional per-account `kill_switch_path`, checked by guard/client and the runner before broker connect |
| Journal-before-send | `IQClient` fsyncs the intent before send; per-account order journals `data/trade/{account}-orders.jsonl` |
| At-most-once | No retry of a `buy`; a timeout halts the lane |
| Caps | Fixed stake by default; optional payout-aware martingale ladder per account (disabled by default, 86% floor, bounded `max_level`, `on_bust=reset|halt`, `halt_scope=lane|account`); one position per asset; `max_open_trades` account-wide; `max_open_trades_per_asset`; payout floor; solvency check; dynamic stake caps at band cap 1.0/1.5/2.0, balance, and broker limits |
| Pinned account | `accounts.<name>.balance_id` must match exactly; a demo or wrong-type balance is refused |
| Reconcile on start | An open position is adopted; an unidentifiable one halts |
| Live scope | A live account requires `promotion_scope: live` manifests (even under `--paper`) |
| Audit log | Per-account broker journal/day ledger; shared run events, trades, report, decisions |
| Signal-only | No orders; hypothetical 60s settlements only advance risk state for journaling |

There is **no daily-loss or session cap** in live; that is an explicit owner decision, not a default. `data/trade/{account}-ledger/{UTC-day}.json` records every settlement and survives restarts. Do not add a fallback balance or an automatic retry.

Martingale is opt-in per account (`accounts.<name>.martingale.enabled`) and persisted in `data/trade/martingale-state.json` (keys include mode/account; `scope: lane` uses per-asset state, `scope: account` uses one shared `ACCOUNT` key across lanes). By default a bust resets to level 1; `on_bust=halt` supports `halt_scope: "lane"` or `"account"`. The broker client's `max_stake` is raised only to the ladder maximum, and any rung the balance cannot cover is refused. Dynamic stake is mutually exclusive with martingale and never exceeds available balance when supplied.

Manual admission adds a probability-band gate (`config/playbooks/matcher-policy.json` and per-profile 8-band tables): `below_breakeven`/unknown deny, `edge_low_1..3` fixed stake only; dynamic amplification only at `edge_moderate_1`/`edge_moderate_2`/`edge_high_1`/`edge_high_2` (caps 1.25/1.5/1.75/2.0). Shadow playbook mode is order-neutral; only `enforce` may gate/rank orders. Do not weaken these checks or lower thresholds until trades appear.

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
- `settings.test.json` is local/gitignored; the committed `settings.json` contains only owner-approved pinned balance ids.

---

## Failure Modes That Matter

| Failure | Consequence | Mitigation |
|---|---|---|
| Duplicate order send | Two real positions | At-most-once + intent journal |
| Order sent without a record | Unaccounted position | Journal before send |
| Stale artifact loaded | Confident wrong decisions | Manifest pins and fail-closed validation |
| Manual candidate with unknown probability admitted | Trades on an uncalibrated rubric | Hard band gate denies unknown |
| Shared broker order journal across accounts | Real/demo fills mixed | Per-account journal and day ledger |
| Warmup faked with history | Signals on unready context | Live-only warmup rule |
| Silent feed stall | Decisions on stale prices | Heartbeat staleness counters; non-fatal wait state |

---

## Related Documentation

- [Configuration](03_CONFIGURATION.md) — schema 5, accounts, bands
- [Model Validation](09_MODEL_VALIDATION.md) — the live gate
- [IQ Option API](19_IQ_OPTION_API.md) — caps, journal, reconcile rules

---

*Last updated: 2026-12-16*
