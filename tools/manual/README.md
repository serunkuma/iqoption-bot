# manual

Read-only manual walk tools over the event-driven candidate ledger and context
cards. They never open the bridge or place orders.

```powershell
# inspect one candidate card
.\.venv\Scripts\python.exe -m tools manual inspect --run latest --candidate 20

# walk candidates in a session window (local schedule time)
.\.venv\Scripts\python.exe -m tools manual walk --run latest --asset US2000_N --from "10:46" --to "11:30" --reveal

# only admitted candidates, JSON output
.\.venv\Scripts\python.exe -m tools manual walk --run latest --admitted --json

# aggregate card labels vs 60s labels
.\.venv\Scripts\python.exe -m tools manual summary --run latest
```

A candidate without a `context_card` (a run created before ledger schema 2) is
reported as a legacy row rather than failing the tool.
