"""Single source of truth for the event-driven contract horizon.

The event-driven model predicts one contract horizon: 60 seconds. Manual and
trained modes both serve that same horizon, so runtime expiry selection, forward
labels and trained artifacts all read the value from here.
"""

from __future__ import annotations

from typing import Tuple

EVENT_EXPIRY_SECONDS: int = 60

# Bumped when the event artifact contract changes shape. Schema 2 artifacts
# carry one directional model; schema 3 packages carry the directional model and
# the regime filter. Schema 4 adds location geometry and a two-reading filter.
# Schema 5 aligns both models to the rule-chosen direction and removes the
# hour-context, regime-policy and dead-band gates. Schema 6 adds the candidate
# policy (v3 serves edge_rotation: events 1/4/5 rotation only).
TRAINED_ARTIFACT_SCHEMA_VERSION: int = 2
TRAINED_PACKAGE_SCHEMA_VERSION: int = 7
#: v5 two-model packages use artifact schema 8 with the canonical v5 feature
#: registry. v4 packages (schema 5/6/7) remain supported unchanged.
TRAINED_PACKAGE_SCHEMA_VERSION_V5: int = 8
SUPPORTED_V4_PACKAGE_SCHEMA_VERSIONS: Tuple[int, ...] = (5, 6, 7)
SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS: Tuple[int, ...] = (
    *SUPPORTED_V4_PACKAGE_SCHEMA_VERSIONS,
    TRAINED_PACKAGE_SCHEMA_VERSION_V5,
)
SUPPORTED_V5_PACKAGE_SCHEMA_VERSIONS: Tuple[int, ...] = (
    TRAINED_PACKAGE_SCHEMA_VERSION_V5,
)

# Training labels keep the tuple shape used by the dataset, ledger and replay
# code. It contains exactly the one supported event horizon.
EVENT_LABEL_EXPIRIES: Tuple[int, ...] = (EVENT_EXPIRY_SECONDS,)


__all__ = [
    "EVENT_EXPIRY_SECONDS",
    "EVENT_LABEL_EXPIRIES",
    "SUPPORTED_TRAINED_PACKAGE_SCHEMA_VERSIONS",
    "TRAINED_ARTIFACT_SCHEMA_VERSION",
    "TRAINED_PACKAGE_SCHEMA_VERSION",
]
