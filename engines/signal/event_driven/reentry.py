"""Named loss-streak re-entry chains for the event engine.

A chain is an ordered set of loss thresholds. Once consecutive settled losses
reach a threshold, its conditions stay active until a placed trade wins (or a
draw resets the streak). Conditions are cumulative: a chain that requires a
different event after one loss, a top-bucket probability after two losses and a
shadow win after three losses applies all three at three losses.

Named chains keep the runtime and the backtester on one definition. Add a new
chain by adding one ``ReentryChain`` entry to ``CHAINS``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Tuple

CHAIN_NONE = "none"
CHAIN_NAMES: Tuple[str, ...] = (
    CHAIN_NONE,
    "chainA",
    "chainB",
    "chainC",
    "chainD",
    "chainE",
    "chainF",
    "chainG",
)

# v3's calibrated filter emits most passed candidates in two buckets:
# 0.560465 and 0.561678. 0.5610 selects the upper bucket without depending on
# float equality. Future packages can define their own chain thresholds.
TOP_BUCKET_MIN_PROBABILITY = 0.5610


@dataclass(frozen=True)
class ReentryRequirements:
    """Conditions active for a candidate at the current loss streak."""

    opposite_side: bool = False
    different_event: bool = False
    different_trigger: bool = False
    min_probability: Optional[float] = None
    min_raw_score: Optional[float] = None
    shadow_wins: int = 0

    def merged_with(self, other: "ReentryRequirements") -> "ReentryRequirements":
        probability_values = [
            value
            for value in (self.min_probability, other.min_probability)
            if value is not None
        ]
        raw_values = [
            value
            for value in (self.min_raw_score, other.min_raw_score)
            if value is not None
        ]
        return ReentryRequirements(
            opposite_side=self.opposite_side or other.opposite_side,
            different_event=self.different_event or other.different_event,
            different_trigger=self.different_trigger or other.different_trigger,
            min_probability=max(probability_values) if probability_values else None,
            min_raw_score=max(raw_values) if raw_values else None,
            shadow_wins=max(int(self.shadow_wins), int(other.shadow_wins)),
        )


@dataclass(frozen=True)
class ReentryChain:
    name: str
    #: Loss count -> requirements that become active at that count.
    levels: Tuple[Tuple[int, ReentryRequirements], ...]


def _opposite() -> ReentryRequirements:
    return ReentryRequirements(opposite_side=True)


def _top_bucket() -> ReentryRequirements:
    return ReentryRequirements(min_probability=TOP_BUCKET_MIN_PROBABILITY)


def _shadow(wins: int) -> ReentryRequirements:
    return ReentryRequirements(shadow_wins=int(wins))


def _different_event() -> ReentryRequirements:
    return ReentryRequirements(different_event=True)


def _different_trigger() -> ReentryRequirements:
    return ReentryRequirements(different_trigger=True)


def _merge(*items: ReentryRequirements) -> ReentryRequirements:
    merged = ReentryRequirements()
    for item in items:
        merged = merged.merged_with(item)
    return merged


# The chain definitions are intentionally plain data so adding chainH or
# customizing a chain is a one-entry edit.
CHAINS: Mapping[str, ReentryChain] = {
    CHAIN_NONE: ReentryChain(CHAIN_NONE, ()),
    # chainA: opposite side after 1 loss; top bucket after 2; shadow win after 3.
    "chainA": ReentryChain(
        "chainA",
        (
            (1, _opposite()),
            (2, _top_bucket()),
            (3, _shadow(1)),
        ),
    ),
    # chainB: different event after 1 loss; shadow win after 2; top bucket +
    # opposite side after 3.
    "chainB": ReentryChain(
        "chainB",
        (
            (1, _different_event()),
            (2, _shadow(1)),
            (3, _merge(_top_bucket(), _opposite())),
        ),
    ),
    # chainC: top bucket + opposite side after 2 losses; two shadow wins after 3.
    "chainC": ReentryChain(
        "chainC",
        (
            (2, _merge(_top_bucket(), _opposite())),
            (3, _shadow(2)),
        ),
    ),
    # chainD: different trigger after 1 loss; top bucket after 2; two shadow
    # wins after 3.
    "chainD": ReentryChain(
        "chainD",
        (
            (1, _different_trigger()),
            (2, _top_bucket()),
            (3, _shadow(2)),
        ),
    ),
    # chainE: opposite side after 1 loss; top bucket after 2; two shadow wins
    # after 3.
    "chainE": ReentryChain(
        "chainE",
        (
            (1, _opposite()),
            (2, _top_bucket()),
            (3, _shadow(2)),
        ),
    ),
    # chainF: top bucket after 2 losses; one shadow win after 3.
    "chainF": ReentryChain(
        "chainF",
        (
            (2, _top_bucket()),
            (3, _shadow(1)),
        ),
    ),
    # chainG (v3 default): different event after 1 loss; top bucket after 2;
    # one shadow win after 3.
    "chainG": ReentryChain(
        "chainG",
        (
            (1, _different_event()),
            (2, _top_bucket()),
            (3, _shadow(1)),
        ),
    ),
}

_CANONICAL = {name.lower(): name for name in CHAINS}


def canonical_chain_name(value: Optional[str]) -> str:
    """Return the canonical chain name, accepting case and ``off`` aliases."""

    if value is None:
        return CHAIN_NONE
    text = str(value).strip()
    if not text:
        return CHAIN_NONE
    lowered = text.lower().replace("-", "").replace("_", "")
    if lowered in ("off", "baseline", "none", ""):
        return CHAIN_NONE
    try:
        return _CANONICAL[lowered]
    except KeyError as exc:
        available = ", ".join(CHAIN_NAMES)
        raise ValueError(
            f"Unknown re-entry chain {value!r}; available: {available}"
        ) from exc


def chain_names() -> Tuple[str, ...]:
    return CHAIN_NAMES


def get_chain(name: Optional[str]) -> ReentryChain:
    canonical = canonical_chain_name(name)
    return CHAINS[canonical]


def requirements_at(chain_name: Optional[str], consecutive_losses: int) -> ReentryRequirements:
    """Return the cumulative requirements at a given consecutive-loss count."""

    chain = get_chain(chain_name)
    if chain.name == CHAIN_NONE:
        return ReentryRequirements()
    losses = max(0, int(consecutive_losses))
    merged = ReentryRequirements()
    for threshold, requirement in chain.levels:
        if losses >= int(threshold):
            merged = merged.merged_with(requirement)
    return merged


def check_candidate(
    requirements: ReentryRequirements,
    *,
    side: int,
    event_id: int,
    trigger_level: str,
    probability: float,
    raw_score: float,
    last_side: Optional[int],
    last_event_id: Optional[int],
    last_trigger_level: Optional[str],
) -> Optional[str]:
    """Return the first failed requirement name, or ``None`` when allowed."""

    if requirements.opposite_side and last_side is not None and int(side) == int(last_side):
        return "opposite_side"
    if (
        requirements.different_event
        and last_event_id is not None
        and int(event_id) == int(last_event_id)
    ):
        return "different_event"
    if (
        requirements.different_trigger
        and last_trigger_level is not None
        and str(trigger_level) == str(last_trigger_level)
    ):
        return "different_trigger"
    if (
        requirements.min_probability is not None
        and float(probability) + 1e-12 < float(requirements.min_probability)
    ):
        return "min_probability"
    if (
        requirements.min_raw_score is not None
        and float(raw_score) + 1e-12 < float(requirements.min_raw_score)
    ):
        return "min_raw_score"
    return None


class ReentryPolicy:
    """Stateful loss-streak gate shared by runtime and backtest simulation."""

    def __init__(self, chain: Optional[str] = None) -> None:
        self.chain = canonical_chain_name(chain)
        self.consecutive_losses = 0
        self.last_outcome: Optional[str] = None
        self.last_side: Optional[int] = None
        self.last_event_id: Optional[int] = None
        self.last_trigger_level: Optional[str] = None
        self.shadow_active = False
        self.shadow_wins = 0
        self.shadow_required = 0

    @property
    def enabled(self) -> bool:
        return self.chain != CHAIN_NONE

    def requirements(self) -> ReentryRequirements:
        if not self.enabled:
            return ReentryRequirements()
        return requirements_at(self.chain, self.consecutive_losses)

    def check_candidate(
        self,
        *,
        side: int,
        event_id: int,
        trigger_level: str,
        probability: float,
        raw_score: float,
    ) -> Optional[str]:
        if not self.enabled or self.shadow_active:
            return None
        return check_candidate(
            self.requirements(),
            side=side,
            event_id=event_id,
            trigger_level=trigger_level,
            probability=probability,
            raw_score=raw_score,
            last_side=self.last_side,
            last_event_id=self.last_event_id,
            last_trigger_level=self.last_trigger_level,
        )

    def record_placed(
        self,
        outcome: Optional[str],
        *,
        side: Optional[int],
        event_id: Optional[int],
        trigger_level: Optional[str],
    ) -> None:
        """Update sequence state after a placed trade settles."""

        if not self.enabled:
            return
        normalized = str(outcome or "").lower()
        if normalized not in ("win", "loss", "draw"):
            return
        if side is not None:
            self.last_side = int(side)
        if event_id is not None:
            self.last_event_id = int(event_id)
        if trigger_level is not None:
            self.last_trigger_level = str(trigger_level)
        self.last_outcome = normalized
        if normalized == "loss":
            self.consecutive_losses += 1
            requirement = self.requirements()
            if requirement.shadow_wins > 0:
                self.shadow_active = True
                self.shadow_wins = 0
                self.shadow_required = int(requirement.shadow_wins)
        else:
            # A win ends the streak; a draw is not a loss and also resets it.
            self.consecutive_losses = 0
            self.shadow_active = False
            self.shadow_wins = 0
            self.shadow_required = 0

    def reset_shadow_progress(self) -> None:
        """Discard a partial shadow-confirmation run after a market gap."""

        if not self.enabled:
            return
        self.shadow_wins = 0

    def record_shadow(self, win: bool) -> bool:
        """Record one shadow outcome; return True when confirmation completes."""

        if not self.enabled or not self.shadow_active:
            return False
        if win:
            self.shadow_wins += 1
        else:
            self.shadow_wins = 0
        required = max(1, int(self.shadow_required))
        if self.shadow_wins >= required:
            self.shadow_active = False
            self.shadow_wins = 0
            self.shadow_required = 0
            return True
        return False

    def snapshot(self) -> Dict[str, object]:
        return {
            "chain": self.chain,
            "consecutive_losses": int(self.consecutive_losses),
            "last_outcome": self.last_outcome,
            "last_side": self.last_side,
            "last_event_id": self.last_event_id,
            "last_trigger_level": self.last_trigger_level,
            "shadow_active": bool(self.shadow_active),
            "shadow_wins": int(self.shadow_wins),
            "shadow_required": int(self.shadow_required),
        }


__all__ = [
    "CHAINS",
    "CHAIN_NAMES",
    "CHAIN_NONE",
    "ReentryChain",
    "ReentryPolicy",
    "ReentryRequirements",
    "TOP_BUCKET_MIN_PROBABILITY",
    "canonical_chain_name",
    "chain_names",
    "check_candidate",
    "get_chain",
    "requirements_at",
]
