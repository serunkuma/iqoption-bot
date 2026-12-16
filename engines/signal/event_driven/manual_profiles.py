"""Preloaded manual calibration profiles and deterministic static-run router."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from .calibration import (
    EventDrivenCalibration,
    _merge,
    _read_mapping,
)


@dataclass(frozen=True)
class ManualProfile:
    profile_id: str
    calibration_path: Path
    calibration: EventDrivenCalibration
    calibration_sha256: str
    description: str = ""


@dataclass(frozen=True)
class ManualProfileSelection:
    profile_id: str
    reason: str
    changed: bool
    profile: ManualProfile


class ManualProfileRouter:
    """Load all manual profiles once; select among them without editing files."""

    def __init__(
        self,
        profiles: Mapping[str, ManualProfile],
        *,
        default_profile: str,
        rules: Tuple[Mapping[str, Any], ...] = (),
        hysteresis_seconds: float = 300.0,
        registry_path: Optional[Path] = None,
        registry_sha256: str = "",
    ) -> None:
        if not profiles:
            raise ValueError("manual profile registry has no profiles")
        if default_profile not in profiles:
            raise ValueError(
                f"manual default_profile {default_profile!r} is not in profiles"
            )
        for rule in rules:
            target = str(rule.get("profile") or "")
            if target not in profiles:
                raise ValueError(
                    f"manual profile rule references unknown profile {target!r}"
                )
        self.profiles = dict(profiles)
        self.default_profile = default_profile
        self.rules = tuple(dict(rule) for rule in rules)
        self.hysteresis_seconds = max(0.0, float(hysteresis_seconds))
        self.registry_path = registry_path
        self.registry_sha256 = registry_sha256

    @classmethod
    def from_settings(cls, settings: Any) -> Optional["ManualProfileRouter"]:
        manual = getattr(settings, "manual", None)
        if manual is None or not getattr(manual, "enabled", False):
            return None
        root = Path(getattr(settings, "repo_root", Path.cwd()))
        registry_path = Path(getattr(manual, "profiles_path", "config/manual/profiles.json"))
        if not registry_path.is_absolute():
            registry_path = root / registry_path
        if not registry_path.is_file():
            raise ValueError(f"manual profiles registry not found: {registry_path}")
        raw_bytes = registry_path.read_bytes()
        payload = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(payload, Mapping):
            raise ValueError("manual profiles registry must be a JSON object")
        if str(payload.get("schema_version") or "") != "1.0.0":
            raise ValueError(
                "unsupported manual profile registry schema_version: "
                f"{payload.get('schema_version')!r}"
            )
        profiles_raw = payload.get("profiles")
        if not isinstance(profiles_raw, Mapping) or not profiles_raw:
            raise ValueError("manual profiles registry requires profiles")
        scoring_value = str(payload.get("scoring_path") or "").strip()
        scoring_path: Optional[Path] = None
        scoring_payload: Dict[str, Any] = {}
        if scoring_value:
            scoring_path = Path(scoring_value)
            if not scoring_path.is_absolute():
                scoring_path = root / scoring_path
            if not scoring_path.is_file():
                raise ValueError(
                    f"manual scoring file not found: {scoring_path}"
                )
            scoring_payload = _read_mapping(scoring_path)
        profiles: Dict[str, ManualProfile] = {}
        for profile_id, entry in profiles_raw.items():
            if not isinstance(entry, Mapping):
                raise ValueError(f"manual profile {profile_id!r} must be an object")
            cal_value = str(entry.get("calibration_path") or "").strip()
            if not cal_value:
                raise ValueError(
                    f"manual profile {profile_id!r} requires calibration_path"
                )
            cal_path = Path(cal_value)
            if not cal_path.is_absolute():
                cal_path = root / cal_path
            if not cal_path.is_file():
                raise ValueError(
                    f"manual profile {profile_id!r} calibration not found: {cal_path}"
                )
            if scoring_path is not None:
                merged = _merge(scoring_payload, _read_mapping(cal_path))
                calibration = EventDrivenCalibration.from_mapping(
                    merged,
                    sources=(str(scoring_path), str(cal_path)),
                )
            else:
                calibration = EventDrivenCalibration.load(str(cal_path))
            if calibration.mode != "manual":
                raise ValueError(
                    f"manual profile {profile_id!r} calibration must be mode manual"
                )
            digest = hashlib.sha256(cal_path.read_bytes()).hexdigest()
            profiles[str(profile_id)] = ManualProfile(
                profile_id=str(profile_id),
                calibration_path=cal_path,
                calibration=calibration,
                calibration_sha256=digest,
                description=str(entry.get("description") or ""),
            )
        router_raw = payload.get("router") if isinstance(payload.get("router"), Mapping) else {}
        default_profile = str(
            router_raw.get("default") or payload.get("default_profile") or ""
        ).strip()
        if not default_profile:
            raise ValueError("manual profile registry requires a default profile")
        rules = tuple(router_raw.get("rules") or ())
        raw_hysteresis = getattr(manual, "hysteresis_seconds", None)
        if raw_hysteresis is None:
            raw_hysteresis = router_raw.get("hysteresis_seconds", 300.0)
        hysteresis = float(raw_hysteresis)
        return cls(
            profiles,
            default_profile=default_profile,
            rules=rules,
            hysteresis_seconds=hysteresis,
            registry_path=registry_path,
            registry_sha256=hashlib.sha256(raw_bytes).hexdigest(),
        )

    def _matches(self, when: Mapping[str, Any], facts: Mapping[str, Any]) -> bool:
        for key, expected in when.items():
            actual = facts.get(str(key))
            if isinstance(expected, (list, tuple, set)):
                if actual not in list(expected):
                    return False
            else:
                if actual != expected:
                    return False
        return True

    def route(self, snapshot: Any) -> Tuple[str, str]:
        structure = getattr(snapshot, "structure", None)
        ready = bool(getattr(structure, "ready", False)) if structure is not None else False
        break_state = (
            str(getattr(structure, "break_state", "none") or "none")
            if structure is not None and ready
            else "none"
        )
        facts: Dict[str, Any] = {
            "structure_ready": ready,
            "structure_break_state": break_state,
            "structure_break_direction": int(
                getattr(structure, "break_direction", 0) or 0
            )
            if structure is not None
            else 0,
            "structure_source": str(getattr(structure, "source", "none") or "none")
            if structure is not None
            else "none",
        }
        for rule in self.rules:
            when = rule.get("when")
            if isinstance(when, Mapping) and self._matches(when, facts):
                return str(rule.get("profile")), str(
                    rule.get("reason") or "router_rule"
                )
        return self.default_profile, "router_default"

    def select(
        self,
        snapshot: Any,
        *,
        current_profile: Optional[str] = None,
        now: Optional[float] = None,
        last_switch_at: Optional[float] = None,
    ) -> ManualProfileSelection:
        routed, reason = self.route(snapshot)
        if current_profile is None:
            profile = self.profiles.get(routed) or self.profiles[self.default_profile]
            return ManualProfileSelection(
                profile_id=profile.profile_id,
                reason=reason,
                changed=False,
                profile=profile,
            )
        if routed == current_profile:
            profile = self.profiles[current_profile]
            return ManualProfileSelection(current_profile, "unchanged", False, profile)
        if (
            self.hysteresis_seconds > 0
            and now is not None
            and last_switch_at is not None
            and (float(now) - float(last_switch_at)) < self.hysteresis_seconds
        ):
            profile = self.profiles[current_profile]
            return ManualProfileSelection(
                current_profile, "hysteresis_hold", False, profile
            )
        profile = self.profiles[routed]
        return ManualProfileSelection(
            profile_id=profile.profile_id,
            reason=reason,
            changed=True,
            profile=profile,
        )

    def snapshot(self) -> Dict[str, Any]:
        return {
            "registry_path": str(self.registry_path) if self.registry_path else None,
            "registry_sha256": self.registry_sha256,
            "default_profile": self.default_profile,
            "profiles": {
                profile_id: {
                    "calibration_path": str(profile.calibration_path),
                    "calibration_sha256": profile.calibration_sha256,
                    "description": profile.description,
                }
                for profile_id, profile in sorted(self.profiles.items())
            },
            "router": {
                "rules": list(self.rules),
                "hysteresis_seconds": self.hysteresis_seconds,
            },
        }


__all__ = [
    "ManualProfile",
    "ManualProfileRouter",
    "ManualProfileSelection",
]
