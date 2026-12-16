# playbook

Build a versioned, static, asset-agnostic event playbook and its initial manual
scorecard from historical tick data. The runtime matcher
(`engines/signal/event_driven/playbook_matcher.py`) reads the frozen bundle
read-only plus a separate matcher policy and must never edit a frozen version.

```powershell
.\.venv\Scripts\python.exe -m tools playbook <command> [args]
```

---

## Artifacts

| Path | Purpose |
|---|---|
| `data/playbooks/inventory.json` | Tick-corpus inventory (paths, rows, hashes, date ranges, provenance) |
| `data/playbooks/{version}/discovery/{asset}.parquet` | Flattened, causal context-card rows per asset |
| `data/playbooks/{version}/scan_manifest.json` | Per-asset scan counts, hashes, source ranges, drift checks |
| `data/playbooks/{version}/profile.{md,json}` | Candidate-family profiles by context and path |
| `data/playbooks/{version}/review_packets/` | Chronological human review packets |
| `data/playbooks/{version}/draft_playbook.json` | Draft entries with discovery evidence |
| `data/playbooks/{version}/draft_scorecard.json` | Discovery-calibrated manual scorecard |
| `data/playbooks/{version}/validation.{md,json}` | Gate results and per-split evidence |
| `data/playbooks/{version}/matcher_evaluation.{md,json}` | Runtime matcher decisions, vetoes, sizing bands, and fixed-vs-dynamic sizing simulation |
| `config/playbooks/{version}/playbook.json` | Frozen playbook |
| `config/playbooks/{version}/scorecard.json` | Frozen initial manual scorecard |
| `config/playbooks/{version}/manifest.json` | Frozen bundle metadata and SHA-256 hashes |

`data/` is local and gitignored. The frozen bundle under `config/playbooks/` is
tracked. A version directory is never overwritten: `freeze` refuses when the
target already exists, and `verify` checks the manifest hashes.

---

## Workflow

### 1. Inventory

```powershell
.\.venv\Scripts\python.exe -m tools playbook inventory
```

Audits the five configured assets' tick corpora (synthetic 5s ticks plus live
ticks) and writes `data/playbooks/inventory.json`.

### 2. Scan

```powershell
# all assets
.\.venv\Scripts\python.exe -m tools playbook scan --version v1

# one asset; re-scan after code or feature changes
.\.venv\Scripts\python.exe -m tools playbook scan --version v1 --assets US2000_N --force
```

Walks each tick file through the event feature builder and emits every
candidate family (`event_id:reading`, 5 events × 2 readings = 10 families)
with its context card (including the 180s tick walk and causal path features)
and 60-second label. Rows are assigned to `discovery`, `holdout`, or
`live_validation` by UTC date and provenance. Scans may run per asset in
parallel; the manifest merge uses a lock file.

### 3. Profile

```powershell
.\.venv\Scripts\python.exe -m tools playbook profile --version v1
```

Summarises win rate, EV, context labels, and path features by family.

### 4. Review packets

```powershell
.\.venv\Scripts\python.exe -m tools playbook walk --version v1 --samples-per-group 2
```

Writes chronological markdown packets with labelled win/loss examples for
human review. Uses the validated playbook when present, else the draft.

### 5. Draft

```powershell
.\.venv\Scripts\python.exe -m tools playbook draft --version v1
```

Writes the ten family playbook templates with their discovery match counts,
evidence, and `watch` defaults.

### 6. Calibrate scorecard

```powershell
.\.venv\Scripts\python.exe -m tools playbook calibrate-scorecard --version v1
```

Fits discovery-only per-axis logistic models from the causal feature vectors,
derives quantile axis thresholds and a total-score cutoff, and stores an
empirical Bayesian-shrunk probability. The initial scorecard has seven axes:

| Axis | Max |
|---|---:|
| `location` | 3 |
| `context` | 3 |
| `trigger` | 3 |
| `structure` | 2 |
| `volatility_session` | 2 |
| `risk_expectancy` | 2 |
| `path_180s` | 2 |
| **Total** | **17** |

The scorecard is calibrated on discovery rows only. It can be tuned separately
later without editing a frozen playbook.

### 7. Validate

```powershell
.\.venv\Scripts\python.exe -m tools playbook validate --version v1
```

Evaluates the scorecard-selected set on discovery, holdout, and live validation
(if available), applies the promotion gates, and writes `validation.md/json`.
Raw matched statistics stay in the evidence alongside selected statistics.

### 8. Freeze and verify

```powershell
.\.venv\Scripts\python.exe -m tools playbook freeze --version v1
.\.venv\Scripts\python.exe -m tools playbook verify --version v1
.\.venv\Scripts\python.exe -m tools playbook list
.\.venv\Scripts\python.exe -m tools playbook show --version v1
```

`freeze` requires prior validation and writes the three tracked files under
`config/playbooks/{version}/`. `verify` recomputes SHA-256 for the playbook and
scorecard. `show` prints selected discovery/holdout statistics and missed gates.

---

## Gates and statuses

Gate evaluation uses the playbook + scorecard selected set.

| Split | Gate |
|---|---|
| Discovery | pooled ≥ 150; ≥ 4 assets with ≥ 15 rows; win rate ≥ 55%; Wilson low > 0.50; EV > 0; ≥ 2 days; no asset > 40% share; ≥ 4 assets non-negative |
| Holdout | pooled ≥ 40; win rate > 0.5376 breakeven; EV > 0; no asset > 40% share; ≥ 3 assets non-negative |
| Live validation | with n ≥ 10, negative EV downgrades to `watch` |

Outcomes:

- `validated` / `medium`: no missed gates.
- `watch` / `low`: missed gates, but discovery shows ≥ 50 selected rows, win
  rate ≥ 50%, and EV ≥ 0. Low confidence; not a promotion claim.
- `excluded` / `none`: everything else.

Every frozen playbook carries its status, confidence, evidence, missed gates,
scorecard reference, invalidation, and required evidence.

---

## Runtime matcher and matcher policy

The runtime matcher lives in `engines/signal/event_driven/playbook_matcher.py`
and is loaded from the frozen bundle plus a separate static matcher policy
(`config/playbooks/matcher-policy.json`). It never edits the frozen playbook or
scorecard.

```powershell
# evaluate a candidate ledger file/run or a discovery parquet
.\.venv\Scripts\python.exe -m tools playbook match --version v1 --input data\playbooks\v1\discovery\US2000_N.parquet --limit 5

# evaluate decisions, veto frequencies, sizing bands and fixed-vs-dynamic stake replay
.\.venv\Scripts\python.exe -m tools playbook evaluate-matcher --version v1 --write
```

`match` accepts a ledger `candidates.jsonl`, a candidate JSON/JSONL file, a
discovery parquet, or a run directory. `evaluate-matcher` reads the discovery
parquets split by `discovery`, `holdout`, and `live_validation`, applies the
matcher policy, and writes `data/playbooks/{version}/matcher_evaluation.{json,md}`.
Both `validate` and `evaluate-matcher` apply same-tick duplicate/conflict
handling and the 60-second per-asset cooldown before reporting placed trades
and sizing simulation, so candidate rows are not counted as multiple orders.
New frozen manifests store repo-relative paths; `v1` remains the historical
frozen bundle with its original hashes.

Matcher-policy owns:

- derived discretionary features (`trend_vs_range`, `always_in`,
  `countertrend_risk`, tide/wave/ripple alignment, invalidation clarity,
  reading appropriateness)
- extra vetoes (`middle_of_range_no_invalidation`, `news_window`,
  optional strong model/manual disagreement)
- conviction weights and sizing-axis weights
- probability-band caps

The matcher decision is a causal, JSON-safe record with:

- matched playbook IDs, primary playbook, status, confidence
- decision (`pass`, `watch_shadow`, `below_score`, `vetoed`, `no_playbook`,
  `excluded`), eligible/trade_allowed flags, and reason
- setup, trigger, invalidation, and risk/expectancy blocks
- scorecard total, per-axis scores, raw values, thresholds and contributions
- global/playbook/policy veto IDs
- probability estimate/source, band, band cap, conviction and sizing components
- matcher bundle/policy/scorecard hashes

Manifest/settings snapshots are static for the entire run. `watch` playbooks
are shadow-only by default; `validated` is the default `allow_statuses`.
Strong manual/model disagreement is flagged for investigation and does not
auto-trade; policy can optionally make it a hard veto.

### Dynamic stake inputs

The matcher supplies the risk engine with:

- `sizing.band_cap` from the probability band (`1.0`, `1.25`, `1.5`, `2.0`)
- `sizing.conviction` (`0..1`) from the weighted scorecard margin, weighted
  axis score, probability edge, and multi-timeframe alignment, scaled by the
  playbook confidence weight (watch/low → 0 amplification)
- `sizing.probability_used`, source, components and weights

The risk engine applies `base_stake * (1 + (band_cap - 1) * conviction)`,
rounded down to `stake_step`, with the account stake as the hard minimum and
caps from `accounts.<name>.dynamic_stake` (`max_multiplier`, `max_stake`,
`max_stake_pct_balance`, balance, broker limits). Every trade journals the
complete `risk_decision`; fixed, martingale and dynamic stake modes are
mutually exclusive and settings never change mid-run.

## Global vetoes

- `auction_state.label = unclear`
- `volatility.state = dead`
- `session.phase in [closed, pre_close]`
- `tick_walk_180s.available = false`
- continuation after a failed breakout (`structure.failed_breakout = true`)
- rotation against a strong 180s move (`abs_net_move_atr3 >= 1.0`) with no
  rejection/balance evidence and no failed breakout
