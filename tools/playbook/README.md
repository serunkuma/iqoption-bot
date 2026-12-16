# playbook

Build a versioned, static, asset-agnostic event playbook and its initial manual
scorecard from historical tick data. The frozen bundle is a data document, not
a runtime matcher: the playbook matcher is built separately and must not edit a
frozen version.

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

## Global vetoes

- `auction_state.label = unclear`
- `volatility.state = dead`
- `session.phase in [closed, pre_close]`
- `tick_walk_180s.available = false`
- continuation after a failed breakout (`structure.failed_breakout = true`)
- rotation against a strong 180s move (`abs_net_move_atr3 >= 1.0`) with no
  rejection/balance evidence and no failed breakout
