# tools labels

Repair historical multi-lane candidate/decision labels from the canonical live
tick store (`data/ticks/{asset}/{UTC-day}.csv`).

```powershell
# Dry-run inventory and rebuild preview (writes nothing)
.\.venv\Scripts\python.exe -m tools labels repair

# Rebuild labels with backups and audit metadata
.\.venv\Scripts\python.exe -m tools labels repair --apply

# Limit to one run/mode
.\.venv\Scripts\python.exe -m tools labels repair --run-id <run_id> --apply
```

Backups are written under `data/backups/label_repair/<timestamp>/`; the repair
report is written under `data/analysis/label_repair/` on `--apply`.
