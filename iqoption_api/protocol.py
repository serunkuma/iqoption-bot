"""Frame builders and parsers, derived from captured traffic.

Every shape here is taken from a real capture:

* ``binary-options.open-option`` v2.0 with ``option_type_id: 12`` (blitz)
* ``result`` → ``{"success": true}``
* ``option`` → the confirmed order
* ``position-changed`` → ``raw_event.binary_options_option_changed1``
* ``positions-state`` → open positions
* ``timeSync`` → server time in milliseconds
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

from .models import Balance, Order, Position, Settlement

#: Blitz option type id, observed in the captured order.
OPTION_TYPE_BLITZ = 12

#: Prices travel as integers scaled by one million (185.164065 → 185164065).
PRICE_SCALE = 1_000_000

#: Smallest Blitz expiry this broker accepted. Sizes 1, 5, 15, 20, 25 and 29
#: were all refused with "Cannot purchase an option (active is suspended)";
#: 30, 45 and 60 were accepted. The message is misleading — the asset is fine.
MIN_BLITZ_EXPIRATION = 30

#: The broker spells a loss "loose".
RESULT_OPENED = "opened"
RESULT_WIN = "win"
RESULT_LOSE = "loose"
#: Draw/tie results may arrive as one of these aliases. A draw returns the
#: stake (net 0), so it must be recognized as a terminal settlement instead of
#: timing out and halting the account.
RESULT_DRAW = "equal"
SETTLEMENT_RESULTS = frozenset(
    {
        RESULT_WIN,
        RESULT_LOSE,
        "lose",
        "lost",
        "draw",
        RESULT_DRAW,
        "tie",
    }
)


def build_open_option(
    *,
    request_id: int,
    balance_id: int,
    active_id: int,
    direction: str,
    stake: float,
    price: float,
    payout: Optional[int],
    expiration_size: int,
    expired: int,
    local_time: int = 0,
) -> dict[str, Any]:
    """Build the order frame the page sends when you click CALL or PUT.

    ``payout`` may be ``None``, in which case ``profit_percent`` is omitted and
    the broker quotes the order itself.
    """

    if direction.lower() not in ("call", "put"):
        raise ValueError("direction must be 'call' or 'put'")
    if stake <= 0:
        raise ValueError("stake must be positive")
    if price <= 0:
        raise ValueError("price must be positive")
    if expiration_size <= 0:
        raise ValueError("expiration_size must be positive")

    body: dict[str, Any] = {
        "user_balance_id": int(balance_id),
        "active_id": int(active_id),
        "option_type_id": OPTION_TYPE_BLITZ,
        "direction": direction.lower(),
        "expired": int(expired),
        "refund_value": 0,
        "price": float(stake),
        "value": int(round(float(price) * PRICE_SCALE)),
        "expiration_size": int(expiration_size),
    }
    if payout is not None:
        body["profit_percent"] = int(payout)

    return {
        "name": "sendMessage",
        "request_id": str(request_id),
        "local_time": int(local_time),
        "msg": {
            "name": "binary-options.open-option",
            "version": "2.0",
            "body": body,
        },
    }


def build_get_trading_params(
    *,
    request_id: int,
    instrument_type: str = "blitz-option",
    local_time: int = 0,
) -> dict[str, Any]:
    """Ask for the commission (payout) table (captured request shape)."""

    return {
        "name": "sendMessage",
        "request_id": str(request_id),
        "local_time": int(local_time),
        "msg": {
            "name": "trading-settings.get-trading-group-params",
            "version": "2.0",
            "body": {"instrument_type": instrument_type},
        },
    }


def parse_trading_params(data: Mapping[str, Any], active_id: int) -> Optional[int]:
    """The payout percent for ``active_id`` from a ``trading-params`` reply.

    The reply carries ``commissions: [{"active_id": 2148, "value": 15}, ...]``.
    ``value`` is the *commission*, so the payout the order frame must send as
    ``profit_percent`` is ``100 - commission`` — verified: commission 15 is
    accepted as ``profit_percent: 85``.
    """

    commission = parse_commission(data, active_id)
    if commission is None:
        return None
    return 100 - commission


def parse_commission(data: Mapping[str, Any], active_id: int) -> Optional[int]:
    """The raw commission for ``active_id`` from a ``trading-params`` reply."""

    if data.get("name") != "trading-params":
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    for entry in message.get("commissions") or []:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("active_id") != int(active_id):
            continue
        value = entry.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return int(value)
    return None


def parse_actual_commission(data: Mapping[str, Any]) -> Optional[tuple[int, int]]:
    """``(active_id, commission)`` from a rate-rejection ``option`` frame.

    A refused order says::

        {"message": "The option has not been purchased because of the profit
                     rate change.",
         "result": {"actual_commission": {"active_id": 2148, "commission": 15}}}
    """

    if data.get("name") != "option":
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    result = message.get("result")
    if not isinstance(result, Mapping):
        return None
    actual = result.get("actual_commission")
    if not isinstance(actual, Mapping):
        return None
    try:
        return int(actual["active_id"]), int(actual["commission"])
    except (KeyError, TypeError, ValueError):
        return None


def parse_time_sync(data: Mapping[str, Any]) -> Optional[int]:
    """Server time in milliseconds from a ``timeSync`` frame."""

    if data.get("name") != "timeSync":
        return None
    value = data.get("msg")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def parse_balances(data: Mapping[str, Any]) -> list[Balance]:
    """Balances from either ``balance-changed`` shape."""

    if data.get("name") != "balance-changed":
        return []
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return []

    found: list[Balance] = []
    current = message.get("current_balance")
    if isinstance(current, Mapping):
        try:
            found.append(
                Balance(
                    id=int(current["id"]),
                    amount=float(current.get("amount", 0.0)),
                    currency=str(current.get("currency", "")),
                    type=None,
                )
            )
        except (KeyError, TypeError, ValueError):
            pass

    if "id" in message and ("cash" in message or "amount" in message):
        try:
            found.append(
                Balance(
                    id=int(message["id"]),
                    amount=float(message.get("cash", message.get("amount", 0.0))),
                    currency=str(message.get("currency", "")),
                    type=(
                        int(message["type"])
                        if isinstance(message.get("type"), int)
                        else None
                    ),
                )
            )
        except (TypeError, ValueError):
            pass
    return found


def parse_option_error(data: Mapping[str, Any]) -> Optional[str]:
    """The broker's rejection text from an error-shaped ``option`` frame.

    A refused order is answered with ``{"name": "option", "msg": {"message":
    "..."}}`` and no ``id``, so it must be checked before :func:`parse_option`.
    """

    if data.get("name") != "option":
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    if "id" in message:
        return None
    text = message.get("message")
    return str(text) if isinstance(text, str) else None


def parse_option(data: Mapping[str, Any]) -> Optional[Order]:
    """The confirmed order from an ``option`` frame."""

    if data.get("name") != "option":
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    try:
        created = int(message["created"])
        expiry = int(message["exp"])
        payout: Optional[int] = None
        income = message.get("profit_income")
        if isinstance(income, int) and not isinstance(income, bool):
            # ``profit_income`` is the total return percent (100 + payout).
            payout = income - 100
        return Order(
            option_id=int(message["id"]),
            active_id=int(message.get("act", 0)),
            direction=str(message.get("direction", "")),
            stake=float(message.get("price", 0.0)),
            open_price=float(message.get("value", 0.0)),
            expiry=expiry,
            created=created,
            expiration_size=max(0, expiry - created),
            payout_percent=payout,
            option_type=str(message.get("type", "")),
            raw=dict(message),
        )
    except (KeyError, TypeError, ValueError):
        return None


def parse_position_changed(data: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """The option lifecycle event, flattened."""

    if data.get("name") != "position-changed":
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    raw_event = message.get("raw_event")
    if not isinstance(raw_event, Mapping):
        return None
    for value in raw_event.values():
        if isinstance(value, Mapping) and "option_id" in value:
            return dict(value)
    return None


def _history_option_event(row: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten the nested option event inside one closed-history row."""

    raw_event = row.get("raw_event")
    if isinstance(raw_event, Mapping):
        for value in raw_event.values():
            if isinstance(value, Mapping) and (
                "option_id" in value or "result" in value
            ):
                return dict(value)
    return {}


def _history_number(*values: Any, default: float = 0.0) -> float:
    for value in values:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    return float(default)


def parse_history_positions(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Closed/history rows from a ``history-positions`` reply."""

    if data.get("name") != "history-positions":
        return []
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return []
    rows = message.get("positions")
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def settlement_from_history_position(
    row: Mapping[str, Any], option_id: int
) -> Optional[Settlement]:
    """Build a broker ``Settlement`` from one ``history-positions`` row.

    Only a closed row carrying a recognised terminal result is accepted. The
    row's nested ``raw_event`` is the same option-changed payload used by
    ``position-changed``; when it is absent the top-level history fields are
    used. The result is always matched by broker option id, never by interval.
    """

    event = _history_option_event(row)
    raw_id = row.get("external_id")
    if raw_id is None:
        raw_id = row.get("option_id")
    if raw_id is None:
        raw_id = event.get("option_id")
    try:
        row_option_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    if row_option_id != int(option_id):
        return None

    status = row.get("status")
    if status is not None and str(status).strip().lower() != "closed":
        return None

    raw_result = row.get("close_reason")
    if not isinstance(raw_result, str) or not raw_result.strip():
        raw_result = event.get("result")
    if not isinstance(raw_result, str):
        return None
    result = raw_result.strip().lower()
    if result not in SETTLEMENT_RESULTS:
        return None

    profit = _history_number(
        event.get("profit_amount"),
        row.get("close_profit"),
        row.get("close_profit_enrolled"),
        default=0.0,
    )
    amount = _history_number(
        event.get("amount"),
        row.get("invest"),
        row.get("invest_enrolled"),
        default=0.0,
    )
    open_price = _history_number(
        event.get("value"),
        row.get("open_quote"),
        default=0.0,
    )
    raw_expiration = event.get("expiration_value")
    if raw_expiration is None:
        raw_expiration = row.get("close_quote")
    expiration_value: Optional[float]
    if raw_expiration is None:
        expiration_value = None
    else:
        try:
            expiration_value = float(raw_expiration)
        except (TypeError, ValueError):
            expiration_value = None

    raw = dict(event)
    raw.setdefault("option_id", row_option_id)
    raw.setdefault("result", result)
    raw.setdefault("profit_amount", profit)
    raw.setdefault("amount", amount)
    raw.setdefault("value", open_price)
    if expiration_value is not None:
        raw.setdefault("expiration_value", expiration_value)
    raw["history_position"] = dict(row)
    return Settlement(
        option_id=row_option_id,
        result=result,
        profit=profit,
        amount=amount,
        open_price=open_price,
        expiration_value=expiration_value,
        raw=raw,
    )


def parse_history_settlement(
    data: Mapping[str, Any], option_id: int
) -> Optional[Settlement]:
    """Find the closed settlement for ``option_id`` in a history reply."""

    for row in parse_history_positions(data):
        settlement = settlement_from_history_position(row, option_id)
        if settlement is not None:
            return settlement
    return None


def build_get_balances(
    *,
    request_id: int,
    types_ids: tuple[int, ...] = (1, 4, 2),
    tournaments_statuses_ids: tuple[int, ...] = (3, 2),
    local_time: int = 0,
) -> dict[str, Any]:
    """Ask the broker for the balance list (captured request)."""

    return {
        "name": "sendMessage",
        "request_id": str(request_id),
        "local_time": int(local_time),
        "msg": {
            "name": "internal-billing.get-balances",
            "version": "1.0",
            "body": {
                "types_ids": list(types_ids),
                "tournaments_statuses_ids": list(tournaments_statuses_ids),
            },
        },
    }


def build_get_positions(
    *,
    request_id: int,
    balance_id: int,
    instrument_types: tuple[str, ...] = ("blitz-option",),
    offset: int = 0,
    limit: int = 30,
    local_time: int = 0,
) -> dict[str, Any]:
    """Ask the broker for open positions (captured request)."""

    return {
        "name": "sendMessage",
        "request_id": str(request_id),
        "local_time": int(local_time),
        "msg": {
            "name": "portfolio.get-positions",
            "version": "4.0",
            "body": {
                "offset": int(offset),
                "limit": int(limit),
                "user_balance_id": int(balance_id),
                "instrument_types": list(instrument_types),
            },
        },
    }


def build_get_history_positions(
    *,
    request_id: int,
    user_id: int,
    balance_id: int,
    instrument_types: tuple[str, ...] = ("blitz-option",),
    start: int,
    end: int,
    local_time: int = 0,
) -> dict[str, Any]:
    """Ask the broker for closed history positions (captured request)."""

    return {
        "name": "sendMessage",
        "request_id": str(request_id),
        "local_time": int(local_time),
        "msg": {
            "name": "portfolio.get-history-positions",
            "version": "2.0",
            "body": {
                "user_id": int(user_id),
                "user_balance_id": int(balance_id),
                "instrument_types": list(instrument_types),
                "start": int(start),
                "end": int(end),
            },
        },
    }


def parse_balances_frame(data: Mapping[str, Any]) -> list[Balance]:
    """Balances from the ``balances`` list reply."""

    if data.get("name") != "balances":
        return []
    message = data.get("msg")
    if not isinstance(message, list):
        return []
    found: list[Balance] = []
    for raw in message:
        if not isinstance(raw, Mapping):
            continue
        try:
            found.append(
                Balance(
                    id=int(raw["id"]),
                    amount=float(raw.get("amount", 0.0)),
                    currency=str(raw.get("currency", "")),
                    type=(
                        int(raw["type"]) if isinstance(raw.get("type"), int) else None
                    ),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return found


def _position(raw: Mapping[str, Any], expires_in: Any = None) -> Optional[Position]:
    event = raw
    nested = raw.get("raw_event")
    if isinstance(nested, Mapping):
        for value in nested.values():
            if isinstance(value, Mapping):
                event = value
                break

    def pick(name: str, default: Any = None) -> Any:
        if raw.get(name) is not None:
            return raw.get(name)
        if event.get(name) is not None:
            return event.get(name)
        return default

    option_value = raw.get("external_id")
    if option_value is None:
        option_value = pick("option_id")
    user_value = pick("user_id")
    try:
        return Position(
            id=str(pick("id", "")),
            active_id=(
                int(pick("active_id")) if pick("active_id") is not None else None
            ),
            direction=str(pick("direction", "")),
            open_price=float(pick("open_price", pick("value", 0.0))),
            current_price=float(pick("current_price", 0.0)),
            pnl=float(pick("pnl", 0.0)),
            expected_profit=float(pick("expected_profit", 0.0)),
            expires_in=int(expires_in) if isinstance(expires_in, int) else None,
            option_id=int(option_value) if option_value is not None else None,
            instrument_type=str(pick("instrument_type", "")),
            user_id=(
                int(user_value)
                if user_value is not None
                and not isinstance(user_value, bool)
                else None
            ),
        )
    except (TypeError, ValueError):
        return None


def parse_positions_frame(data: Mapping[str, Any]) -> list[Position]:
    """Open positions from the ``positions`` reply."""

    if data.get("name") != "positions":
        return []
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return []
    found: list[Position] = []
    for raw in message.get("positions") or []:
        if isinstance(raw, Mapping):
            position = _position(raw)
            if position is not None:
                found.append(position)
    return found


def parse_positions_state(data: Mapping[str, Any]) -> list[Position]:
    """Open positions from a ``positions-state`` frame."""

    if data.get("name") != "positions-state":
        return []
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return []
    expires_in = message.get("expires_in")
    found: list[Position] = []
    for raw in message.get("positions") or []:
        if isinstance(raw, Mapping):
            position = _position(raw, expires_in)
            if position is not None:
                found.append(position)
    return found


def parse_result(data: Mapping[str, Any]) -> Optional[bool]:
    """``result`` frames carry only success/failure."""

    if data.get("name") != "result":
        return None
    message = data.get("msg")
    if isinstance(message, Mapping) and isinstance(message.get("success"), bool):
        return bool(message["success"])
    return None


def parse_tick_active_id(data: Mapping[str, Any]) -> Optional[int]:
    """The ``active_id`` of a live price frame, or ``None``.

    The bridge uses this to remember which open chart is streaming which asset,
    so a command can be routed back to exactly that tab.
    """

    if data.get("name") not in ("candle-generated", "candles-generated"):
        return None
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None
    try:
        return int(message["active_id"])
    except (KeyError, TypeError, ValueError):
        return None


def parse_last_price(data: Mapping[str, Any]) -> Optional[tuple[int, float, Optional[float]]]:
    """``(active_id, close, at_seconds)`` from a price frame.

    Two shapes carry a live price:

    * ``candle-generated`` — one bar update, ``close`` is the current price.
    * ``candles-generated`` — the tick stream, ``value`` is the mid price.

    The second arrives far more often, so both are accepted. ``at`` is
    nanoseconds since the epoch; it is absent on synthetic frames.
    """

    name = data.get("name")
    message = data.get("msg")
    if not isinstance(message, Mapping):
        return None

    if name == "candle-generated":
        price_field = "close"
    elif name == "candles-generated":
        price_field = "value"
    else:
        return None

    try:
        active_id = int(message["active_id"])
        close = float(message[price_field])
    except (KeyError, TypeError, ValueError):
        return None

    at_seconds: Optional[float] = None
    raw_at = message.get("at")
    if isinstance(raw_at, int) and not isinstance(raw_at, bool) and raw_at > 0:
        at_seconds = raw_at / 1_000_000_000.0
    return active_id, close, at_seconds
