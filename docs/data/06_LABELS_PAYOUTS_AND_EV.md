# Labels, Payouts, and Expected Value

Status: Planning

> How a Blitz outcome becomes a label, and why the payout decides whether any win rate is profitable. Replaces the removed snapshot-horizon labels.

---

## Blitz Expiry

A Blitz round expires at `created + expiration_size`, where `created` is the
broker's own timestamp when it accepts the order. The `expired` value sent in
the request is advisory; two live orders returned `exp − created = 60` regardless
of the value sent.

| Order | `created` | `expiry` | `expiration_size` |
|---|---|---|---|
| 60 s | broker accept time | `created + 60` | 60 |
| 30 s | broker accept time | `created + 30` | 30 |

Consequences:

1. The broker's `expiry` is the label cut-off; a local `entry + duration` is an
   approximation used only by the paper lane.
2. The minimum Blitz expiry is 30 seconds; a one-second contract does not exist.
3. Paper labels and broker labels can differ by the fill latency; record both
   times and never treat a local estimate as broker truth.

---

## Labels

| Label | Rule |
|---|---|
| `win` | `CALL` and exit > entry, or `PUT` and exit < entry |
| `loss` | the opposite |
| `draw` | exit price equals entry price |
| `excluded` | no valid exit tick |

Rules:

- `draw` and `excluded` never become a direction.
- `excluded` is not a loss; treating it as one biases every metric.
- Entry is the price actually available at decision time, not the signal's reference price.

---

## Payout Arithmetic

| Quantity | Formula |
|---|---|
| Breakeven win rate | `1 / (1 + payout)` |
| EV per unit stake | `q × (1 + payout) − 1` |
| Profit on win | `stake × payout` |
| Loss on loss | `−stake` |

| Payout | Breakeven win rate |
|---|---|
| 0.80 | 55.6% |
| 0.85 | 54.1% |
| **0.86** | **53.8%** |
| 0.90 | 52.6% |
| 0.95 | 51.3% |

The account floor is **0.86**, so the working gate is `1 / 1.86 = 53.76%`. A 54% hit rate is a losing strategy there. Never report accuracy as profitability.

---

## Payout Is a Quote, Not a Constant

- Read the payout from the quote stream at entry.
- Record it on the trade and on every candidate row.
- A stale payout silently changes every decision.
- `execution.payout` in settings is a paper-mode requirement, not a market truth.

---

## Labels and Progress

A `draw` is genuinely ambiguous for binary settlement: the broker may void or resolve it by rule. Capture the broker's own settlement for a known draw once, and pin the result as a fixture before trusting a local guess.

---

## Costs Not Yet Modeled

- Entry/exit price slippage between the decision tick and the broker fill.
- Rejected orders when the round closes during send.
- Payout movement between quote and fill.

Each of these reduces EV and must be measured before any promotion.

---

## Related Documentation

- [ML Pipeline](../system/08_ML_PIPELINE.md)
- [Dataset Store](11_DATASET_STORE.md)
- [Execution and Resolution](../system/14_EXECUTION_AND_RESOLUTION.md)
- [IQ Model Ownership](../system/20_IQ_MODEL_OWNERSHIP.md)

---

*Last updated: 2026-12-12*
