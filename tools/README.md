# Tools

Single-purpose tools, dispatched from one hub:

```powershell
python -m tools <command> [args]
```

---

## history_data

Two commands. That's the whole tool.

```powershell
# scroll the chart, press Ctrl+C, get data
.\.venv\Scripts\python.exe -m tools history_data harvest

# what is stored
.\.venv\Scripts\python.exe -m tools history_data status
```

### harvest

1. Starts a listener on `ws://127.0.0.1:8766`.
2. You set the chart timeframe and **scroll left**.
3. A counter shows what is arriving:

```text
frames=1240 candles=38
frames=3980 candles=142
```

4. You press `Ctrl+C`. Everything else happens automatically:

```text
session  : 20261213T093000000000Z
frames   : 2663
requests : 65
responses: 57
candles  : BCHUSD-OTC 5s  count=2820  2026-12-10 20:21:00 -> 2026-12-12 19:30:00
derived  : 11280 ticks (ohlc4-v1)
wrote    : ...\data\history\assets\BCHUSD-OTC\candles-5s.csv
wrote    : ...\data\history\assets\BCHUSD-OTC\derived-ticks.csv (11280 rows)
```

| Flag | Meaning |
|---|---|
| `--session <id\|path>` | re-parse an existing capture instead of listening |
| `--symbol <name>` | asset used to pick the right catalogue (default from settings) |
| `--from <when>` | keep only bars from this point; defaults to everything captured |
| `--to <when>` | keep only bars up to this point; defaults to now |
| `--last <duration>` | shorthand for `--from now-duration` |
| `--no-derive` | store candles only |
| `--no-validate` | skip the 5s→60s rollup check |
| `--host`, `--port` | capture listener address |

### Time windows

`--from` and `--to` accept dates, date-times, epoch values, or names. Everything is UTC; the resolved window is printed in both zones.

| Say this | You get (UTC) |
|---|---|
| `now` | right now |
| `today`, `yesterday` | that day at 00:00 |
| `monday` … `sunday` | 00:00 of the most recent such day |
| `friday-close` | most recent Friday 22:00 |
| `12h`, `90m`, `2d` | that duration before now |
| `2026-12-12`, `2026-12-12T22:00` | literal values |

Window names work as the start of a range:

| Say this | Start (UTC) |
|---|---|
| `weekend` | most recent Saturday 00:00 |
| `week` | most recent Monday 00:00 |
| `asia` | most recent 00:00 |
| `london` | most recent 07:00 |
| `newyork` | most recent 13:00 |

```powershell
# the weekend gap, from Friday's close until now
history_data harvest --from friday-close

# only the Asia session
history_data harvest --from asia --to "today 09:00"

# a bounded window
history_data harvest --from 2026-12-01 --to 2026-12-08

# last 12 hours
history_data harvest --last 12h
```

```text
window   : 2026-12-12 00:00:00 -> 2026-12-13 09:12:30 UTC
           2026-12-12 03:00:00 -> 2026-12-13 12:12:30 local
requested: 33h 12m
captured : 59% of the requested window
```

The window filters what a run **adds**; it never deletes stored bars.

### status

```text
history root : ...\data\history\assets

asset        : BCHUSD-OTC
  candles    : 5s  count=2820  2026-12-10 20:21:00 -> 2026-12-12 19:30:00  span=47h
  derived    : 11280 ticks  2026-12-10 20:21:00 -> 2026-12-12 19:30:45
```

---

## What gets stored

```text
data/history/assets/BCHUSD-OTC/
├── candles-5s.csv          broker_seed      OHLC as the broker reported it
└── derived-ticks.csv       candle_derived   4 points per bar, ohlc4-v1
```

**Candles are canonical.** Everything else can be rebuilt from them, so this file is the one that matters.

Derived ticks are a compatibility view: open, high, low and close placed at 0%, 25%, 50% and 75% of the bar. That ordering is a convention, recorded in every row as `expansion=ohlc4-v1`. It is not observed path information.

Re-running `harvest` merges into the existing files and cannot duplicate rows.

---

## What is deliberately absent

| Not built | Why |
|---|---|
| live tick capture | history is the chosen source |
| sending our own history requests | scrolling already gets the data |
| scheduling / unattended runs | on-demand only |
| volume features | the broker sends `volume: 0` on every frame |
| POC from ticks | no ticks in history; POC must come from bar geometry |

---

## Adding a tool

1. `tools/<name>/` with `__init__.py`, `cli.py`, `README.md`.
2. Expose `main(argv) -> int`.
3. Register it in `COMMANDS` in `tools/__main__.py`.

---

*Last updated: 2026-12-13*
