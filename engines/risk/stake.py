"""Stake policies and persistent martingale ladder state.

Fixed stake remains the default. When ``execution.martingale.enabled`` is true,
each asset lane uses its own payout-aware recovery ladder. The sequence is
persisted by mode/account/asset so a restart does not silently reset a loss
streak back to level 1.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from engines.risk.bust import bust_exposure

MARTINGALE_STATE_SCHEMA_VERSION = 1
MARTINGALE_STATE_FILENAME = "martingale-state.json"


@dataclass(frozen=True)
class FixedStakePolicy:
    stake: float

    def __post_init__(self) -> None:
        if float(self.stake) <= 0:
            raise ValueError("Fixed stake must be positive")

    @property
    def current_level(self) -> int:
        return 1

    @property
    def max_level(self) -> int:
        return 1

    def amount(self) -> float:
        return float(self.stake)

    def current_amount(self) -> float:
        return self.amount()

    def on_settlement(self, outcome: Any) -> str:
        return "unchanged"

    def reset(self) -> None:
        return None

    def snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": False,
            "mode": "fixed",
            "current_level": 1,
            "max_level": 1,
            "current_stake": float(self.stake),
            "amounts": {"level_1": float(self.stake)},
            "full_bust_exposure": float(self.stake),
            "consecutive_losses": 0,
            "busts": 0,
            "last_outcome": None,
            "on_bust": None,
            "halted": False,
            "halt_reason": None,
            "halt_scope": None,
        }


class MartingaleStateStore:
    """Small JSON map of ``key -> ladder state`` with atomic writes."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def _read(self) -> Dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"martingale state file is corrupt: {self.path}: {exc}"
            ) from exc
        except OSError:
            return {}
        if not isinstance(payload, dict):
            raise ValueError(f"martingale state file is not an object: {self.path}")
        states = payload.get("states")
        return states if isinstance(states, dict) else {}

    def _write(self, states: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": MARTINGALE_STATE_SCHEMA_VERSION,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "states": dict(states),
        }
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)

    def load(self, key: str) -> Optional[Dict[str, Any]]:
        value = self._read().get(key)
        return dict(value) if isinstance(value, Mapping) else None

    def save(self, key: str, state: Mapping[str, Any]) -> None:
        states = self._read()
        states[key] = dict(state)
        self._write(states)

    def reset(self, key: str) -> bool:
        states = self._read()
        if key not in states:
            return False
        states.pop(key, None)
        self._write(states)
        return True

    def snapshot(self) -> Dict[str, Any]:
        return self._read()


class MartingaleStakePolicy:
    """Per-asset recovery ladder with persistent loss-streak state."""

    def __init__(
        self,
        *,
        amounts: Sequence[float],
        max_level: int,
        payout_rate: float = 0.86,
        on_bust: str = "reset",
        halt_scope: str = "lane",
        scope: str = "lane",
        store: Optional[MartingaleStateStore] = None,
        state_key: Optional[str] = None,
    ) -> None:
        values = tuple(float(value) for value in amounts)
        if len(values) != int(max_level):
            raise ValueError("martingale amounts must match max_level")
        if int(max_level) < 1:
            raise ValueError("martingale max_level must be >= 1")
        if any(value <= 0 for value in values):
            raise ValueError("martingale amounts must be positive")
        if any(current <= previous for previous, current in zip(values, values[1:])):
            raise ValueError("martingale amounts must be strictly increasing")
        on_bust = str(on_bust or "reset").strip().lower()
        if on_bust not in ("halt", "reset"):
            raise ValueError("martingale on_bust must be 'halt' or 'reset'")
        halt_scope = str(halt_scope or "lane").strip().lower()
        if halt_scope not in ("lane", "account"):
            raise ValueError("martingale halt_scope must be 'lane' or 'account'")
        self.amounts = values
        self.max_level = int(max_level)
        self.payout_rate = float(payout_rate)
        scope = str(scope or "lane").strip().lower()
        if scope not in ("lane", "account"):
            raise ValueError("martingale scope must be 'lane' or 'account'")
        self.on_bust = on_bust
        self.halt_scope = halt_scope
        self.scope = scope
        self.store = store
        self.state_key = state_key
        self.level = 1
        self.consecutive_losses = 0
        self.busts = 0
        self.last_outcome: Optional[str] = None
        self.recovered_streaks = 0
        self.halted = False
        self.halt_reason: Optional[str] = None
        self._load_state()

    def _load_state(self) -> None:
        if self.store is None or not self.state_key:
            return
        state = self.store.load(self.state_key)
        if not state:
            return
        level = state.get("level", 1)
        losses = state.get("consecutive_losses", 0)
        busts = state.get("busts", 0)
        if isinstance(level, bool) or not isinstance(level, int) or level < 1:
            raise ValueError(
                f"martingale state has invalid level {level!r}; "
                "run `tools martingale reset`"
            )
        if level > self.max_level:
            raise ValueError(
                f"persisted martingale level {level} exceeds configured "
                f"max_level {self.max_level}; run `tools martingale reset` "
                "before starting"
            )
        self.level = int(level)
        self.consecutive_losses = max(0, int(losses or 0))
        self.busts = max(0, int(busts or 0))
        self.last_outcome = state.get("last_outcome")
        self.recovered_streaks = max(0, int(state.get("recovered_streaks") or 0))
        self.halted = bool(state.get("halted", False))
        stored_scope = str(state.get("halt_scope") or self.halt_scope).strip().lower()
        if stored_scope in ("lane", "account"):
            self.halt_scope = stored_scope
        self.halt_reason = (
            str(state.get("halt_reason"))
            if state.get("halt_reason")
            else ("martingale_bust_halted" if self.halted else None)
        )

    def _state(self) -> Dict[str, Any]:
        return {
            "level": int(self.level),
            "consecutive_losses": int(self.consecutive_losses),
            "max_level": int(self.max_level),
            "busts": int(self.busts),
            "last_outcome": self.last_outcome,
            "recovered_streaks": int(self.recovered_streaks),
            "halted": bool(self.halted),
            "halt_reason": self.halt_reason,
            "halt_scope": self.halt_scope,
            "on_bust": self.on_bust,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }

    def _persist(self) -> None:
        if self.store is None or not self.state_key:
            return
        self.store.save(self.state_key, self._state())

    @property
    def current_level(self) -> int:
        return int(self.level)

    def current_amount(self) -> float:
        return float(self.amounts[self.level - 1])

    def amount(self) -> float:
        return self.current_amount()

    @property
    def full_bust_exposure(self) -> float:
        return float(sum(self.amounts))

    def on_settlement(self, outcome: Any) -> str:
        if self.halted:
            return "unchanged"
        label = str(outcome or "").strip().lower()
        if label in ("loose", "lost"):
            label = "loss"
        if label == "win":
            if self.consecutive_losses > 0:
                self.recovered_streaks += 1
            self.level = 1
            self.consecutive_losses = 0
            self.last_outcome = "win"
            self._persist()
            return "win"
        if label == "draw":
            # A draw is neither a loss nor a win: keep the level and streak.
            self.last_outcome = "draw"
            self._persist()
            return "draw"
        if label == "loss":
            self.consecutive_losses += 1
            self.last_outcome = "loss"
            if self.level < self.max_level:
                self.level += 1
                self._persist()
                return "level_up"
            self.busts += 1
            self.level = 1
            self.consecutive_losses = 0
            self.last_outcome = "bust"
            if self.on_bust == "halt":
                self.halted = True
                self.halt_reason = (
                    "martingale_bust_halted"
                    if self.halt_scope == "lane"
                    else "martingale_bust"
                )
                self._persist()
                return "bust_halt"
            self._persist()
            return "bust_reset"
        return "unchanged"

    def reset(self) -> None:
        self.level = 1
        self.consecutive_losses = 0
        self.busts = 0
        self.last_outcome = None
        self.recovered_streaks = 0
        self.halted = False
        self.halt_reason = None
        if self.store is not None and self.state_key:
            self.store.reset(self.state_key)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": True,
            "mode": "martingale",
            "current_level": self.current_level,
            "max_level": int(self.max_level),
            "current_stake": self.current_amount(),
            "amounts": {
                f"level_{index}": float(value)
                for index, value in enumerate(self.amounts, start=1)
            },
            "full_bust_exposure": self.full_bust_exposure,
            "payout_rate": self.payout_rate,
            "consecutive_losses": int(self.consecutive_losses),
            "busts": int(self.busts),
            "last_outcome": self.last_outcome,
            "recovered_streaks": int(self.recovered_streaks),
            "on_bust": self.on_bust,
            "halt_scope": self.halt_scope,
            "scope": self.scope,
            "halted": bool(self.halted),
            "halt_reason": self.halt_reason,
            "state_key": self.state_key,
        }


class DynamicStakePolicy:
    """Conviction-scaled stake policy wrapper (base stake is the floor)."""

    def __init__(
        self,
        base_stake: float,
        *,
        max_multiplier: float = 2.0,
        max_stake: Optional[float] = None,
        max_stake_pct_balance: float = 0.0,
        stake_step: float = 0.01,
    ) -> None:
        if float(base_stake) <= 0:
            raise ValueError("dynamic base stake must be positive")
        if float(max_multiplier) < 1.0:
            raise ValueError("dynamic max_multiplier must be >= 1.0")
        if max_stake is not None and float(max_stake) <= 0:
            raise ValueError("dynamic max_stake must be positive")
        if not 0.0 <= float(max_stake_pct_balance) <= 1.0:
            raise ValueError("dynamic max_stake_pct_balance must be 0..1")
        if float(stake_step) <= 0:
            raise ValueError("dynamic stake_step must be positive")
        self.base_stake = float(base_stake)
        self.max_multiplier = float(max_multiplier)
        self.max_stake = None if max_stake is None else float(max_stake)
        self.max_stake_pct_balance = float(max_stake_pct_balance)
        self.stake_step = float(stake_step)

    @property
    def current_level(self) -> int:
        return 1

    @property
    def max_level(self) -> int:
        return 1

    @property
    def consecutive_losses(self) -> int:
        return 0

    @property
    def busts(self) -> int:
        return 0

    @property
    def last_outcome(self) -> Optional[str]:
        return None

    @property
    def recovered_streaks(self) -> int:
        return 0

    @property
    def halted(self) -> bool:
        return False

    @property
    def halt_reason(self) -> Optional[str]:
        return None

    @property
    def halt_scope(self) -> str:
        return "lane"

    @property
    def full_bust_exposure(self) -> float:
        return float(self.base_stake)

    def amount(self) -> float:
        return self.base_stake

    def current_amount(self) -> float:
        return self.base_stake

    def on_settlement(self, outcome: Any) -> str:
        return "unchanged"

    def reset(self) -> None:
        return None

    def snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": True,
            "mode": "dynamic",
            "current_level": 1,
            "max_level": 1,
            "current_stake": float(self.base_stake),
            "base_stake": float(self.base_stake),
            "max_multiplier": float(self.max_multiplier),
            "max_stake": self.max_stake,
            "max_stake_pct_balance": float(self.max_stake_pct_balance),
            "stake_step": float(self.stake_step),
            "amounts": {"level_1": float(self.base_stake)},
            "full_bust_exposure": float(self.base_stake),
            "consecutive_losses": 0,
            "busts": 0,
            "last_outcome": None,
            "on_bust": None,
            "halted": False,
            "halt_reason": None,
            "halt_scope": None,
        }


def martingale_state_path(settings: Any) -> Path:
    return Path(settings.storage.data_root) / "trade" / MARTINGALE_STATE_FILENAME


def martingale_state_account_prefix(settings: Any) -> str:
    mode = str(getattr(settings, "mode", "paper"))
    execution = settings.execution
    account_name = str(getattr(settings, "account_name", "") or "").strip()
    if mode == "live":
        account = str(getattr(execution, "live_balance_id", None) or "live")
    elif mode == "demo":
        account = str(getattr(execution, "demo_balance_id", None) or "demo")
    else:
        account = "paper"
    if account_name:
        account = account_name
    return f"{mode}:{account}:"


MARTINGALE_ACCOUNT_STATE_KEY = "ACCOUNT"


def martingale_state_key(settings: Any, asset: Optional[str] = None) -> str:
    martingale = getattr(getattr(settings, "execution", None), "martingale", None)
    scope = str(getattr(martingale, "scope", "lane") or "lane").strip().lower()
    prefix = martingale_state_account_prefix(settings)
    if scope == "account":
        return f"{prefix}{MARTINGALE_ACCOUNT_STATE_KEY}"
    symbol = asset or getattr(getattr(settings, "asset", None), "symbol", "asset")
    return f"{prefix}{symbol}"


def max_stake_limit(settings: Any) -> float:
    execution = settings.execution
    dynamic = getattr(execution, "dynamic_stake", None)
    if dynamic is not None and dynamic.enabled:
        cap = float(execution.stake) * float(dynamic.max_multiplier)
        if dynamic.max_stake is not None:
            cap = min(cap, float(dynamic.max_stake))
        return cap
    martingale = getattr(execution, "martingale", None)
    if martingale is not None and martingale.enabled and martingale.amounts:
        return float(max(martingale.amounts))
    return float(execution.stake)


def build_stake_policy(
    settings: Any,
    *,
    asset: Optional[str] = None,
    store: Optional[MartingaleStateStore] = None,
) -> Any:
    execution = settings.execution
    dynamic = getattr(execution, "dynamic_stake", None)
    if dynamic is not None and dynamic.enabled:
        return DynamicStakePolicy(
            execution.stake,
            max_multiplier=dynamic.max_multiplier,
            max_stake=dynamic.max_stake,
            max_stake_pct_balance=dynamic.max_stake_pct_balance,
            stake_step=dynamic.stake_step,
        )
    martingale = getattr(execution, "martingale", None)
    if martingale is None or not martingale.enabled:
        return FixedStakePolicy(execution.stake)
    symbol = asset or getattr(getattr(settings, "asset", None), "symbol", None)
    state_key = martingale_state_key(settings, symbol)
    state_store = store if store is not None else MartingaleStateStore(
        martingale_state_path(settings)
    )
    return MartingaleStakePolicy(
        amounts=martingale.amounts,
        max_level=martingale.max_level,
        payout_rate=martingale.payout_rate,
        on_bust=martingale.on_bust,
        halt_scope=getattr(martingale, "halt_scope", "lane"),
        scope=getattr(martingale, "scope", "lane"),
        store=state_store,
        state_key=state_key,
    )


__all__ = [
    "DynamicStakePolicy",
    "FixedStakePolicy",
    "MartingaleStakePolicy",
    "MartingaleStateStore",
    "MARTINGALE_STATE_FILENAME",
    "MARTINGALE_STATE_SCHEMA_VERSION",
    "build_stake_policy",
    "martingale_state_account_prefix",
    "MARTINGALE_ACCOUNT_STATE_KEY",
    "martingale_state_key",
    "martingale_state_path",
    "max_stake_limit",
]
