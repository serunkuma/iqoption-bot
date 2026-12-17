"""Calculate, inspect, and configure the 86%-floor martingale ladder."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence

from engines.risk.bust import (
    DEFAULT_LEVELS,
    DEFAULT_PAYOUT_RATE,
    ROUNDING_CENT,
    ROUNDING_DOLLAR,
    bust_exposure,
    choose_l1_for_bust_target,
    compute_martingale_amounts,
)
from engines.risk.stake import (
    MartingaleStateStore,
    martingale_state_key,
    martingale_state_path,
    martingale_state_account_prefix,
)
from settings import Settings, SettingsError, load_settings

ROOT = Path(__file__).resolve().parents[2]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools martingale",
        description=(
            "Calculate and configure payout-aware martingale stake ladders. "
            "Uses the 86% payout floor by default."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--payout", type=float, default=None, help="payout rate, e.g. 0.86")
    common.add_argument(
        "--max-level",
        type=int,
        default=None,
        help=f"number of martingale levels (default {DEFAULT_LEVELS})",
    )
    common.add_argument(
        "--rounding",
        choices=(ROUNDING_DOLLAR, ROUNDING_CENT),
        default=ROUNDING_DOLLAR,
        help="ladder ceiling rounding (default dollar; cent needs broker verification)",
    )
    common.add_argument("--json", action="store_true", help="print JSON")

    calc = sub.add_parser("calc", parents=[common], help="calculate a ladder without writing files")
    calc.add_argument("--stake", type=float, default=None, help="initial base stake (level 1)")
    calc.add_argument("--balance", type=float, default=None, help="account balance for exposure checks")
    calc.add_argument(
        "--busts",
        type=int,
        default=10,
        help="target busts the account should survive when --balance is used (default 10)",
    )
    set_cmd = sub.add_parser("set", parents=[common], help="write the account ladder into settings.json")
    set_cmd.add_argument("account", help="account name declared in settings.json")
    set_cmd.add_argument("--stake", type=float, default=None, help="initial base stake (defaults to the account stake)")
    set_cmd.add_argument(
        "--on-bust",
        choices=("halt", "reset"),
        default=None,
        help="what to do after losing at max_level (default preserve existing, else reset)",
    )
    set_cmd.add_argument(
        "--halt-scope",
        choices=("lane", "account"),
        default=None,
        help="halt only this asset lane or the whole account when on_bust=halt (default lane)",
    )
    set_cmd.add_argument(
        "--scope",
        choices=("lane", "account"),
        default=None,
        help="track the loss-streak ladder per lane or across the whole account (default lane)",
    )
    set_cmd.add_argument(
        "--max-concurrent-trades",
        type=int,
        default=None,
        help="account-scope concurrent position cap (default 3; also bounded by account max_open_trades)",
    )
    toggle = set_cmd.add_mutually_exclusive_group()
    toggle.add_argument("--enable", action="store_true", help="enable martingale in settings")
    toggle.add_argument("--disable", action="store_true", help="disable martingale in settings")
    set_cmd.add_argument("--dry-run", action="store_true", help="validate and print diff without writing")

    show = sub.add_parser("show", parents=[common], help="show configured ladder and persisted state")
    show.add_argument("account", help="account name declared in settings.json")

    reset = sub.add_parser("reset", parents=[common], help="clear persisted ladder state")
    reset.add_argument("account", help="account name declared in settings.json")
    reset.add_argument("--asset", default=None, help="lane asset symbol (default: all lanes for this account)")
    return parser


def _settings_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = ROOT / path
    return path


def _load(path: Path, account: Optional[str] = None) -> Settings:
    try:
        return load_settings(
            path, account=account, repo_root=path.resolve().parent
        )
    except SettingsError as exc:
        raise ValueError(f"settings error: {exc}") from exc


def _effective_payout_floor(settings: Settings) -> Dict[str, Any]:
    candidates: Dict[str, float] = {}
    execution = settings.execution
    if execution.min_payout:
        candidates["execution.min_payout"] = float(execution.min_payout) / 100.0
    if execution.payout is not None:
        candidates["execution.payout"] = float(execution.payout)
    for lane in settings.lanes:
        floor = getattr(lane.signal, "payout_floor", None)
        if floor is None:
            continue
        try:
            value = float(floor)
        except (TypeError, ValueError):
            continue
        if 0.0 < value < 1.0:
            candidates[f"{lane.symbol}:payout_floor"] = value
    payout = min(candidates.values()) if candidates else DEFAULT_PAYOUT_RATE
    return {
        "payout_rate": payout,
        "default_rate": DEFAULT_PAYOUT_RATE,
        "sources": candidates,
    }


def _ladder_payload(
    base: float,
    payout: float,
    max_level: int,
    rounding: str,
    balance: Optional[float] = None,
    busts: int = 10,
) -> Dict[str, Any]:
    amounts = compute_martingale_amounts(
        base, payout, levels=max_level, rounding=rounding
    )
    levels = []
    cumulative = 0.0
    for level in range(1, max_level + 1):
        amount = float(amounts[f"level_{level}"])
        gross = amount * payout
        net = gross - cumulative
        cumulative += amount
        levels.append(
            {
                "level": level,
                "stake": round(amount, 6),
                "prior_loss": round(cumulative - amount, 6),
                "gross_win": round(gross, 6),
                "net_profit_on_win": round(net, 6),
                "exposure_after_loss": round(cumulative, 6),
            }
        )
    full_exposure = bust_exposure(amounts)
    target_profit = base * payout
    result: Dict[str, Any] = {
        "base_stake": float(base),
        "payout_rate": float(payout),
        "max_level": int(max_level),
        "rounding": rounding,
        "target_profit": round(target_profit, 6),
        "max_stake": round(max(amounts.values()), 6),
        "full_bust_exposure": round(full_exposure, 6),
        "amounts": amounts,
        "levels": levels,
        "balance": None,
        "busts_target": None,
    }
    if balance is not None:
        balance_value = float(balance)
        budget = balance_value / float(max(1, busts))
        result["balance"] = balance_value
        result["busts_target"] = int(max(1, busts))
        result["bust_target"] = round(budget, 6)
        result["busts_survived"] = round(
            balance_value / full_exposure if full_exposure > 0 else 0.0, 3
        )
        result["full_exposure_covered"] = full_exposure <= balance_value + 1e-9
        result["balance_shortfall"] = round(
            max(0.0, full_exposure - balance_value), 6
        )
        result["budget_covered"] = full_exposure <= budget + 1e-9
        result["warnings"] = _warnings(
            full_exposure, balance_value, budget, base, max_level, payout
        )
    else:
        result["warnings"] = _warnings(
            full_exposure, None, None, base, max_level, payout
        )
    return result


def _warnings(
    exposure: float,
    balance: Optional[float],
    budget: Optional[float],
    base: float,
    max_level: int,
    payout: float,
) -> list[str]:
    warnings: list[str] = []
    if max_level > 3:
        warnings.append(
            f"max_level={max_level} grows exposure geometrically "
            f"(full exposure=${exposure:.2f})"
        )
    if balance is not None and exposure > balance + 1e-9:
        warnings.append(
            f"full ladder exposure ${exposure:.2f} exceeds balance "
            f"${balance:.2f}; higher rungs may be refused"
        )
    if budget is not None and exposure > budget + 1e-9:
        warnings.append(
            f"full ladder exposure ${exposure:.2f} exceeds bust budget "
            f"${budget:.2f}"
        )
    if balance is None and exposure > base:
        warnings.append(
            f"pass --balance to check coverage; full exposure ${exposure:.2f}"
        )
    if payout > 0.86 + 1e-9:
        warnings.append(
            f"payout_rate {payout:.4f} is above the 86% floor; verify the broker quote"
        )
    return warnings


def _print_ladder(payload: Mapping[str, Any], *, title: str = "MARTINGALE LADDER") -> None:
    print(title)
    print(f"  Base stake          : ${payload['base_stake']:.2f}")
    print(f"  Payout rate         : {payload['payout_rate']:.4f} ({payload['payout_rate'] * 100:.2f}%)")
    print(f"  Max level           : {payload['max_level']}")
    print(f"  Rounding            : {payload['rounding']}")
    print(f"  Target profit       : ${payload['target_profit']:.2f}")
    print(f"  Max single stake    : ${payload['max_stake']:.2f}")
    print(f"  Full bust exposure  : ${payload['full_bust_exposure']:.2f}")
    print()
    print("  Level  Stake    Prior loss  Gross win  Net on win  Exposure")
    for row in payload.get("levels") or []:
        print(
            f"  {row['level']:>5d}  ${row['stake']:>7.2f}  "
            f"${row['prior_loss']:>9.2f}  ${row['gross_win']:>8.2f}  "
            f"${row['net_profit_on_win']:>9.2f}  ${row['exposure_after_loss']:>8.2f}"
        )
    balance = payload.get("balance")
    if balance is not None:
        print()
        print(f"  Balance             : ${balance:.2f}")
        print(f"  Bust target         : ${payload.get('bust_target', 0.0):.2f} "
              f"({payload.get('busts_target')} busts)")
        print(f"  Busts survived      : {payload.get('busts_survived')}")
        if not payload.get("full_exposure_covered"):
            print(
                f"  WARNING: balance shortfall ${payload.get('balance_shortfall', 0.0):.2f}; "
                "a full ladder cannot be covered"
            )
    for warning in payload.get("warnings") or []:
        print(f"  WARNING: {warning}")


def _calc(args: argparse.Namespace) -> int:
    if args.stake is None and args.balance is None:
        raise ValueError("calc requires --stake (or --balance to derive base from bust budget)")
    settings = None
    floor_info = {
        "payout_rate": DEFAULT_PAYOUT_RATE,
        "sources": {},
    }
    payout = float(args.payout) if args.payout is not None else float(floor_info["payout_rate"])
    if not 0.0 < payout < 1.0:
        raise ValueError("payout must be between 0 and 1")
    if args.payout is not None and settings is not None and payout > float(floor_info["payout_rate"]) + 1e-9:
        raise ValueError(
            f"payout {payout:.4f} is above the resolved payout floor "
            f"{float(floor_info['payout_rate']):.4f}; use the floor or lower"
        )
    max_level = int(args.max_level if args.max_level is not None else DEFAULT_LEVELS)
    if max_level < 1:
        raise ValueError("--max-level must be >= 1")
    if args.busts < 1:
        raise ValueError("--busts must be >= 1")
    base = args.stake
    if base is None:
        if args.balance is None:
            raise ValueError("--stake is required when --balance is not given")
        target = float(args.balance) / float(args.busts)
        base = choose_l1_for_bust_target(
            target, payout, levels=max_level, rounding=args.rounding
        )
        message = (
            f"Derived base stake ${base:.2f} from balance ${args.balance:.2f} / "
            f"{args.busts} busts = ${target:.2f} bust target"
        )
        print(message, file=sys.stderr if args.json else sys.stdout)
    if base <= 0:
        raise ValueError("--stake must be > 0")
    payload = _ladder_payload(
        float(base),
        payout,
        max_level,
        args.rounding,
        balance=args.balance,
        busts=args.busts,
    )
    payload["payout_sources"] = floor_info.get("sources", {})
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    _print_ladder(payload)
    return 0


def _backup_dir(settings: Settings, settings_path: Path) -> Path:
    return Path(settings.storage.data_root) / "backups" / "settings"


def _validate_candidate(
    payload: Mapping[str, Any], settings_path: Path, repo_root: Path, account: str
) -> Settings:
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".json",
        prefix=".martingale-check-",
        dir=str(settings_path.parent),
        delete=False,
    )
    temp_path = Path(handle.name)
    try:
        with handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        return load_settings(temp_path, account=account, repo_root=repo_root)
    finally:
        try:
            temp_path.unlink()
        except OSError:
            pass


def _set(args: argparse.Namespace) -> int:
    path = _settings_path(str(ROOT / "settings.json"))
    if not path.is_file():
        raise ValueError(f"settings file not found: {path}")
    settings = _load(path, args.account)
    repo_root = path.resolve().parent
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("settings file must contain a JSON object")
    accounts = raw.get("accounts")
    if not isinstance(accounts, dict) or args.account not in accounts:
        raise ValueError(f"account {args.account!r} is not in settings.accounts")
    account_entry = accounts[args.account]
    if not isinstance(account_entry, dict):
        raise ValueError(f"accounts.{args.account} must be an object")
    existing_martingale = account_entry.get("martingale")
    if existing_martingale is not None and not isinstance(existing_martingale, dict):
        raise ValueError(f"accounts.{args.account}.martingale must be an object")
    existing_martingale = dict(existing_martingale or {})
    old_stake = float(account_entry.get("stake", settings.execution.stake))
    base = float(args.stake if args.stake is not None else old_stake)
    if base <= 0:
        raise ValueError("--stake must be > 0")
    if args.max_level is not None:
        max_level = int(args.max_level)
    elif existing_martingale.get("max_level") is not None:
        max_level = int(existing_martingale["max_level"])
    else:
        max_level = DEFAULT_LEVELS
    if max_level < 1:
        raise ValueError("--max-level must be >= 1")
    floor_info = _effective_payout_floor(settings)
    floor = float(floor_info["payout_rate"])
    payout = float(args.payout) if args.payout is not None else floor
    if not 0.0 < payout < 1.0:
        raise ValueError("payout must be between 0 and 1")
    if payout > floor + 1e-9:
        raise ValueError(
            f"payout {payout:.4f} is above the resolved payout floor {floor:.4f}; "
            "a ladder computed above the floor would be optimistic"
        )
    amounts = compute_martingale_amounts(
        base, payout, levels=max_level, rounding=args.rounding
    )
    if args.enable:
        enabled = True
    elif args.disable:
        enabled = False
    elif "enabled" in existing_martingale:
        enabled = bool(existing_martingale["enabled"])
    else:
        enabled = False
    on_bust = (
        args.on_bust
        if args.on_bust is not None
        else str(existing_martingale.get("on_bust", "reset"))
    )
    halt_scope = (
        args.halt_scope
        if args.halt_scope is not None
        else str(existing_martingale.get("halt_scope", "lane"))
    )
    scope = (
        args.scope
        if args.scope is not None
        else str(existing_martingale.get("scope", "lane"))
    )
    max_concurrent_trades = (
        int(args.max_concurrent_trades)
        if getattr(args, "max_concurrent_trades", None) is not None
        else int(existing_martingale.get("max_concurrent_trades", 3))
    )
    if max_concurrent_trades < 1:
        raise ValueError("--max-concurrent-trades must be >= 1")
    if enabled:
        dynamic_entry = account_entry.get("dynamic_stake")
        if isinstance(dynamic_entry, dict) and dynamic_entry.get("enabled"):
            dynamic_entry = dict(dynamic_entry)
            dynamic_entry["enabled"] = False
            account_entry["dynamic_stake"] = dynamic_entry
    account_entry["stake"] = base
    account_entry["stake_mode"] = "martingale" if enabled else "fixed"
    account_entry["martingale"] = {
        "enabled": bool(enabled),
        "payout_rate": round(payout, 6),
        "max_level": max_level,
        "amounts": amounts,
        "on_bust": on_bust,
        "halt_scope": halt_scope,
        "scope": scope,
        "max_concurrent_trades": max_concurrent_trades,
    }
    validated = _validate_candidate(raw, path, repo_root, args.account)
    payload = _ladder_payload(
        base,
        payout,
        max_level,
        args.rounding,
        balance=None,
    )
    payload.update(
        {
            "settings": str(path),
            "account": args.account,
            "enabled": bool(enabled),
            "on_bust": on_bust,
            "halt_scope": halt_scope,
            "scope": scope,
            "max_concurrent_trades": max_concurrent_trades,
            "dry_run": bool(args.dry_run),
            "payout_sources": floor_info.get("sources", {}),
            "previous_stake": old_stake,
            "changed": raw != json.loads(path.read_text(encoding="utf-8")),
        }
    )
    if args.dry_run:
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _print_ladder(payload, title="MARTINGALE SET (DRY RUN)")
            print(f"  Account             : {args.account}")
            print(f"  Enabled             : {enabled}")
            print(f"  On bust             : {on_bust} (halt_scope={halt_scope})")
            print(f"  State scope         : {scope}")
            print(f"  Settings            : {path}")
            print("  Dry run: no files written")
        return 0
    backup_path = None
    if payload["changed"]:
        backup_dir = _backup_dir(validated, path)
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = backup_dir / f"{path.name}.bak.{stamp}"
        shutil.copy2(path, backup_path)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    payload["backup"] = str(backup_path) if backup_path else None
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_ladder(payload, title="MARTINGALE SET")
        print(f"  Account             : {args.account}")
        print(f"  Enabled             : {enabled}")
        print(f"  On bust             : {on_bust} (halt_scope={halt_scope})")
        print(f"  State scope         : {scope}")
        print(f"  Max concurrent      : {max_concurrent_trades}")
        print(f"  Settings            : {path}")
        print(f"  Backup              : {backup_path or 'no change'}")
        if not enabled:
            print("  Note: martingale is disabled; runtime keeps fixed stake until --enable")
    return 0


def _show(args: argparse.Namespace) -> int:
    path = _settings_path(str(ROOT / "settings.json"))
    settings = _load(path, args.account)
    floor_info = _effective_payout_floor(settings)
    martingale = settings.execution.martingale
    state_path = martingale_state_path(settings)
    states = {}
    if state_path.is_file():
        try:
            states = MartingaleStateStore(state_path).snapshot()
        except ValueError as exc:
            states = {"error": str(exc)}
    prefix = martingale_state_account_prefix(settings)
    matching = {
        key: value
        for key, value in states.items()
        if isinstance(key, str) and key.startswith(prefix)
    } if isinstance(states, dict) else {}
    payload = {
        "settings": str(path),
        "account": args.account,
        "enabled": martingale.enabled,
        "max_level": martingale.max_level,
        "payout_rate": martingale.payout_rate,
        "amounts": martingale.amount_map(),
        "on_bust": martingale.on_bust,
        "halt_scope": martingale.halt_scope,
        "scope": martingale.scope,
        "max_concurrent_trades": martingale.max_concurrent_trades,
        "full_bust_exposure": round(bust_exposure(martingale.amount_map()), 6)
        if martingale.amounts
        else None,
        "execution_stake": float(settings.execution.stake),
        "resolved_payout_floor": floor_info,
        "state_file": str(state_path),
        "states": matching,
    }
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    print("MARTINGALE CONFIG")
    print(f"  Settings            : {path}")
    print(f"  Account             : {args.account}")
    print(f"  Enabled             : {martingale.enabled}")
    print(f"  Max level           : {martingale.max_level}")
    print(f"  Payout rate         : {martingale.payout_rate:.4f}")
    print(f"  On bust             : {martingale.on_bust} (halt_scope={martingale.halt_scope})")
    print(f"  State scope         : {martingale.scope}")
    print(f"  Max concurrent      : {martingale.max_concurrent_trades}")
    print(f"  Base stake          : ${float(settings.execution.stake):.2f}")
    print(f"  Resolved payout floor: {floor_info['payout_rate']:.4f} ({floor_info['sources']})")
    if martingale.amounts:
        ladder = " / ".join(f"${value:g}" for value in martingale.amounts)
        print(f"  Ladder              : {ladder}")
        print(
            f"  Full bust exposure  : ${bust_exposure(martingale.amount_map()):.2f}"
        )
        for warning in _warnings(
            bust_exposure(martingale.amount_map()),
            None,
            None,
            float(martingale.amounts[0]),
            martingale.max_level,
            float(martingale.payout_rate),
        ):
            print(f"  WARNING: {warning}")
    print(f"  State file          : {state_path}")
    if matching:
        for key, value in sorted(matching.items()):
            print(
                f"  State {key}: level={value.get('level')} "
                f"losses={value.get('consecutive_losses')} busts={value.get('busts')} "
                f"last={value.get('last_outcome')}"
            )
    else:
        print("  State               : no persisted ladder state")
    return 0


def _reset(args: argparse.Namespace) -> int:
    path = _settings_path(str(ROOT / "settings.json"))
    settings = _load(path, args.account)
    state_path = martingale_state_path(settings)
    store = MartingaleStateStore(state_path)
    if args.asset:
        keys = [martingale_state_key(settings, args.asset)]
    else:
        prefix = martingale_state_account_prefix(settings)
        try:
            all_states = store.snapshot()
        except ValueError:
            all_states = {}
        keys = [
            key for key in all_states
            if isinstance(key, str) and key.startswith(prefix)
        ]
    reset_keys = []
    for key in keys:
        if store.reset(key):
            reset_keys.append(key)
    payload = {"state_file": str(state_path), "reset": reset_keys}
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"State file : {state_path}")
        print(f"Reset      : {', '.join(reset_keys) if reset_keys else 'nothing to reset'}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "calc":
            return _calc(args)
        if args.command == "set":
            return _set(args)
        if args.command == "show":
            return _show(args)
        if args.command == "reset":
            return _reset(args)
    except (ValueError, SettingsError) as exc:
        print(f"martingale: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
