# signal_v6 tools

Build v6 trained candidate datasets from the v4 playbook, train/evaluate native
v6 trained packages (schema 9.0.0), and verify packages.

```powershell
.\.venv\Scripts\python.exe -m tools signal_v6 dataset --asset AXY
.\.venv\Scripts\python.exe -m tools signal_v6 train --asset AXY --dataset data\event_datasets\AXY\v6_trained.jsonl --write
.\.venv\Scripts\python.exe -m tools signal_v6 evaluate --asset AXY --dataset data\event_datasets\AXY\v6_trained.jsonl --package data\models\AXY\v6_trained.json
.\.venv\Scripts\python.exe -m tools signal_v6 verify-package --asset AXY --package data\models\AXY\v6_trained.json
```

These tools do not place orders. Live-scope package promotion is refused until
validation gates pass; packages default to `promotion_scope: paper`.
