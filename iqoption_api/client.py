"""The client: connect, read balances and prices, place a Blitz order.

Everything is driven by captured protocol shapes. Nothing here invents a frame.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from . import protocol
from .errors import (
    PortInUse,
    IQOptionError,
    NoPayout,
    NoPrice,
    NotConnected,
    PayoutBelowFloor,
    PositionUnreadable,
    Rejected,
    Timeout,
    UnresolvedAsset,
)
from .journal import OrderJournal
from .models import Balance, Order, Position, Settlement


def parse_positions_strict(frame: Any, source: str) -> list[Position]:
    """Parse a positions frame; refuse to read unreadable rows as flat.

    A row shape the parser does not recognise means we do not know the account
    state. Returning ``[]`` there would let the lane place a second order on top
    of an open position, so this raises instead.
    """

    parser = (
        protocol.parse_positions_state
        if source == "positions-state"
        else protocol.parse_positions_frame
    )
    parsed = parser(frame)
    message = frame.get("msg") or {}
    rows = [
        row
        for row in (message.get("positions") or [])
        if isinstance(row, dict)
    ]
    usable = [p for p in parsed if p.id and p.open_price > 0]
    if rows and len(usable) != len(rows):
        raise PositionUnreadable(
            f"the broker returned {len(rows)} {source} row(s) but only "
            f"{len(usable)} carried an id and a price; refusing to assume the "
            "account is flat"
        )
    return usable
from .orders import OrderLimits, check_limits
from .session import merge_balances, select_balance
from .ticks import DEFAULT_QUEUE, AssetResolver, TickFeed, TickSubscription
from .transport import POLL_SECONDS, ExtensionBridge
from .runner_client import CoordinatorProxy, RunnerBridgeClient

LOGGER = logging.getLogger("iqoption_api.client")

REQUEST_ID_BASE = 900_000
CONNECT_TIMEOUT = 60.0
ORDER_TIMEOUT = 10.0
BALANCE_TIMEOUT = 5.0

#: A price older than this is refused; a closed chart must not supply a
#: reference price for a live order.
PRICE_MAX_AGE = 5.0

#: An offset larger than this means the clock sample is not trustworthy.
MAX_CLOCK_OFFSET_MS = 600_000


class IQClient:
    """Facade over the extension bridge."""

    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 8766,
        journal_path: Path | str | None = None,
        limits: OrderLimits | None = None,
        frame_log: Path | str | None = None,
        assets: AssetResolver | None = None,
        daemon: bool = False,
        run_id: Optional[str] = None,
        subscriptions: Optional[set[int] | list[int] | tuple[int, ...]] = None,
        all_frames: Optional[bool] = None,
        account: Optional[str] = None,
    ) -> None:
        self._frame_log_path = Path(frame_log) if frame_log else None
        if self._frame_log_path is not None:
            self._frame_log_path.parent.mkdir(parents=True, exist_ok=True)
        self._daemon_mode = bool(daemon)
        if self._daemon_mode:
            subs = set(int(item) for item in (subscriptions or ()))
            frames_all = True if all_frames is None and not subs else bool(all_frames)
            self.bridge = RunnerBridgeClient(
                host=host,
                port=port,
                run_id=str(run_id or "runner"),
                subscriptions=subs,
                all_frames=frames_all,
                frame_log=self._frame_log_path,
                frame_sink=self._write_frame if frame_log else None,
            )
            self.bridge.account = str(account or "")
        else:
            self.bridge = ExtensionBridge(
                host=host,
                port=port,
                sink=self._write_frame if frame_log else None,
            )
        self.assets = assets
        self.ticks = TickFeed(self.bridge, names=self._known_names())
        self.journal = OrderJournal(journal_path) if journal_path else None
        self.coordinator: Optional[CoordinatorProxy] = None
        self.limits = limits or OrderLimits()
        self._offset_ms = 0
        self._request_id = REQUEST_ID_BASE
        self._user_id: Optional[int] = None
        self._trades = 0
        self.last_reload_request_id: Optional[int] = None
        self._server: Optional[asyncio.Task] = None

    def _known_names(self) -> dict[str, str]:
        """``active_id`` → name for log labels, when a resolver supplies one."""

        lookup = getattr(self.assets, "id_to_name", None)
        return dict(lookup()) if callable(lookup) else {}

    def _write_frame(self, envelope: Any) -> None:
        if self._frame_log_path is None:
            return
        record = {
            "t": time.time(),
            "direction": envelope.get("direction"),
            "payload": envelope.get("payload"),
        }
        with self._frame_log_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    # -- lifecycle ---------------------------------------------------------

    async def connect(self, timeout: float = CONNECT_TIMEOUT) -> None:
        if self._daemon_mode:
            await self.bridge.connect(timeout=timeout)
            self._server = None
            self.coordinator = (
                CoordinatorProxy(self.bridge)
                if getattr(self.bridge, "coordinator_available", False)
                else None
            )
            self.ticks.start()
            return
        self._server = asyncio.create_task(self.bridge.serve())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout)
        connected = False
        try:
            while True:
                if self._server.done():
                    exc = self._server.exception()
                    if isinstance(exc, OSError):
                        raise PortInUse(
                            f"bridge port {self.bridge.port} on "
                            f"{self.bridge.host} is already in use or "
                            f"unavailable: {exc}. Stop the existing runner or "
                            "choose another account/port."
                        ) from exc
                    raise NotConnected(
                        f"bridge failed to start on port {self.bridge.port}: "
                        f"{exc}"
                    ) from exc
                if self.bridge.clients:
                    connected = True
                    break
                if loop.time() >= deadline:
                    break
                await asyncio.sleep(0.05)
            if not connected:
                raise NotConnected(
                    "the Chrome extension did not connect on port "
                    f"{self.bridge.port}. Is the IQ page open with the "
                    "extension loaded?"
                )
            # The extension replays its queue on connect; let it drain, then
            # forget those frames so the clock and prices come from live
            # traffic only.
            await asyncio.sleep(1.0)
            self.bridge.clear()
            # Subscriptions start after the clear, so a replayed backlog never
            # reaches a subscriber as a burst of old ticks.
            self.ticks.start()
        except BaseException:
            if self._server is not None:
                if not self._server.done():
                    self._server.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._server
                self._server = None
            raise

    def take_control(self) -> Optional[str]:
        """Return and clear the latest control request from the extension."""
        return self.bridge.take_control()

    async def close(self) -> None:
        self.ticks.stop()
        if self._daemon_mode:
            await self.bridge.close()
            return
        if self._server is not None:
            if not self._server.done():
                self._server.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._server
            self._server = None

    async def __aenter__(self) -> "IQClient":
        await self.connect()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    @property
    def daemon_mode(self) -> bool:
        return bool(self._daemon_mode)

    @property
    def daemon_hosted(self) -> bool:
        return bool(self._daemon_mode)

    async def _journal_record(self, event: str, payload: Mapping[str, Any]) -> None:
        """Serialize the order journal through the daemon coordinator if present."""

        if self._daemon_mode and self.coordinator is not None:
            try:
                recorded = await self.coordinator.journal(event, payload)
                if recorded:
                    return
            except Exception:
                LOGGER.exception("coordinator journal failed; falling back locally")
        if self.journal is not None:
            self.journal.record(event, payload)

    # -- clock -------------------------------------------------------------

    async def sync_time(self, samples: int = 2, timeout: float = 5.0) -> int:
        """Align with the server clock using the newest ``timeSync`` frames.

        The offset is measured against the moment the frame was *received*, not
        the moment it is read, so a queued backlog cannot skew the clock.
        """

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if len(self.bridge.time_sync_samples()) >= samples:
                break
            await asyncio.sleep(POLL_SECONDS)

        found = self.bridge.time_sync_samples()
        if not found:
            LOGGER.warning("no timeSync frame seen; using local clock")
            return self._offset_ms

        server_ms, received_at = found[-1]
        offset = int(server_ms - received_at * 1000)
        if abs(offset) > MAX_CLOCK_OFFSET_MS:
            LOGGER.warning(
                "ignoring implausible clock offset %d ms (stale timeSync?)", offset
            )
            return self._offset_ms
        self._offset_ms = offset
        return offset

    def server_now(self) -> int:
        return int((time.time() * 1000 + self._offset_ms) / 1000)

    # -- account -----------------------------------------------------------

    def _next_request_id(self) -> int:
        """Allocate a request id that no other call can reuse."""

        self._request_id += 1
        return self._request_id

    async def balances(self, timeout: float = BALANCE_TIMEOUT) -> list[Balance]:
        """Ask the broker for balances; fall back to pushed frames."""

        request_id = self._next_request_id()
        cursor = self.bridge.cursor()
        sent = await self.bridge.send_frame(
            protocol.build_get_balances(
                request_id=request_id,
                local_time=int(time.time() * 1000) % 1_000_000,
            )
        )
        if sent:
            data = await self.bridge.wait_for(
                lambda direction, frame: direction == "in"
                and frame.get("name") == "balances"
                and str(frame.get("request_id")) == str(request_id),
                timeout=timeout,
                since=cursor,
            )
            if data is not None:
                parsed = protocol.parse_balances_frame(data)
                if parsed:
                    return merge_balances(parsed)

        await self.bridge.wait_for(
            lambda direction, frame: direction == "in"
            and frame.get("name") == "balance-changed",
            timeout=1.0,
        )
        found: list[Balance] = []
        for direction, frame in self.bridge.parsed_frames():
            if direction == "in":
                found.extend(protocol.parse_balances(frame))
        return merge_balances(found)

    async def balance(
        self, *, demo: bool = True, balance_id: Optional[int] = None
    ) -> Balance:
        return select_balance(
            await self.balances(), demo=demo, balance_id=balance_id
        )

    async def payout(
        self,
        active_id: int,
        *,
        instrument_type: str = "blitz-option",
        timeout: float = 3.0,
    ) -> Optional[int]:
        """Ask the broker for the current payout on ``active_id``.

        The page's own request; the reply is the ``commissions`` table the
        order frame's ``profit_percent`` comes from.
        """

        request_id = self._next_request_id()
        cursor = self.bridge.cursor()
        sent = await self.bridge.send_frame(
            protocol.build_get_trading_params(
                request_id=request_id,
                instrument_type=instrument_type,
                local_time=int(time.time() * 1000) % 1_000_000,
            )
        )
        if not sent:
            return None
        data = await self.bridge.wait_for(
            lambda direction, frame: direction == "in"
            and frame.get("name") == "trading-params"
            and str(frame.get("request_id")) == str(request_id),
            timeout=timeout,
            since=cursor,
        )
        if data is None:
            return None
        return protocol.parse_trading_params(data, active_id)

    async def positions(
        self, *, balance_id: Optional[int] = None, timeout: float = 2.0
    ) -> list[Position]:
        """Ask the broker for open positions; fall back to pushed state."""

        if balance_id is None:
            try:
                balance_id = (await self.balance()).id
            except IQOptionError:
                balance_id = None

        if balance_id is not None:
            request_id = self._next_request_id()
            cursor = self.bridge.cursor()
            sent = await self.bridge.send_frame(
                protocol.build_get_positions(
                    request_id=request_id,
                    balance_id=balance_id,
                    local_time=int(time.time() * 1000) % 1_000_000,
                )
            )
            if sent:
                data = await self.bridge.wait_for(
                    lambda direction, frame: direction == "in"
                    and frame.get("name") == "positions"
                    and str(frame.get("request_id")) == str(request_id),
                    timeout=timeout,
                    since=cursor,
                )
                if data is not None:
                    return parse_positions_strict(data, "positions")

        data = await self.bridge.wait_for(
            lambda direction, frame: direction == "in"
            and frame.get("name") == "positions-state",
            timeout=timeout,
        )
        if data is None:
            return []
        return parse_positions_strict(data, "positions-state")

    async def history_positions(
        self,
        *,
        balance_id: int,
        user_id: Optional[int] = None,
        instrument_types: Sequence[str] = ("blitz-option",),
        start: int,
        end: Optional[int] = None,
        timeout: float = 3.0,
    ) -> list[dict[str, Any]]:
        """Ask the broker for closed history positions in a time window."""

        uid = int(user_id) if user_id is not None else self._user_id
        if uid is None:
            LOGGER.warning(
                "history-positions request skipped: broker user_id is unknown"
            )
            return []
        now = self.server_now()
        start_s = int(start)
        end_s = int(end) if end is not None else int(now)
        if end_s < start_s:
            end_s = start_s
        request_id = self._next_request_id()
        cursor = self.bridge.cursor()
        sent = await self.bridge.send_frame(
            protocol.build_get_history_positions(
                request_id=request_id,
                user_id=uid,
                balance_id=int(balance_id),
                instrument_types=tuple(str(item) for item in instrument_types)
                or ("blitz-option",),
                start=start_s,
                end=end_s,
                local_time=int(time.time() * 1000) % 1_000_000,
            )
        )
        if not sent:
            return []
        data = await self.bridge.wait_for(
            lambda direction, frame: direction == "in"
            and frame.get("name") == "history-positions"
            and str(frame.get("request_id")) == str(request_id),
            timeout=timeout,
            since=cursor,
        )
        if data is None:
            return []
        return protocol.parse_history_positions(data)

    async def reconcile_settlement(
        self,
        option_id: int,
        *,
        balance_id: int,
        user_id: Optional[int] = None,
        created: Optional[int] = None,
        timeout: float = 3.0,
    ) -> Optional[Settlement]:
        """Recover a missed settlement from the broker's closed-position history.

        A ``position-changed`` push can be lost during a page-socket or network
        gap.  The history reply is authoritative and carries the same option id,
        terminal result, profit and expiration value, so a trade is never failed
        merely because one push frame was missed.
        """

        now = int(self.server_now())
        if created is not None:
            start = int(created) - 30
            end = max(now + 5, int(created) + 300)
        else:
            start = now - 3600
            end = now + 5
        rows = await self.history_positions(
            balance_id=balance_id,
            user_id=user_id,
            start=start,
            end=end,
            timeout=timeout,
        )
        for row in rows:
            settlement = protocol.settlement_from_history_position(row, option_id)
            if settlement is None:
                continue
            row_user = row.get("user_id")
            if isinstance(row_user, int) and not isinstance(row_user, bool):
                self._user_id = row_user
            await self._journal_record(
                "settlement",
                {
                    "option_id": settlement.option_id,
                    "result": settlement.result,
                    "profit": settlement.profit,
                    "net": settlement.net,
                    "expiration_value": settlement.expiration_value,
                    "source": "broker_reconcile",
                },
            )
            return settlement
        return None

    # -- market ------------------------------------------------------------

    def last_price(self, active_id: int, *, max_age: Optional[float] = None) -> Optional[float]:
        return self.bridge.last_price(active_id, max_age=max_age)

    async def request_page_reload(self, *, active_id: Optional[int] = None) -> bool:
        """Ask the owning extension tab to reload its IQ Option page."""

        from .transport import COMMAND_SOURCE

        request_id = self._next_request_id()
        self.last_reload_request_id = request_id
        message = {
            "source": COMMAND_SOURCE,
            "action": "reload_tab",
            "id": request_id,
        }
        sent = await self.bridge.send_one(message, active_id=active_id)
        return bool(sent)

    async def publish_system_status(self, payload: Mapping[str, Any]) -> int:
        """Push the operator status document to connected extension tabs."""

        try:
            return await self.bridge.publish_status(payload)
        except Exception:
            return 0

    def subscribe(
        self,
        target: int | str,
        *,
        maxsize: int = DEFAULT_QUEUE,
        history: int = 0,
    ) -> TickSubscription:
        """Stream ticks for one asset, by ``active_id`` or by symbol.

        A symbol is resolved through the injected ``assets`` resolver; this
        package never reads the repository's catalogue itself. Subscribing does
        not ask the page to stream anything — it filters the shared stream.
        """

        active_id, symbol = self._resolve_asset(target)
        return self.ticks.subscribe(
            active_id, maxsize=maxsize, history=history, symbol=symbol
        )

    def subscribe_all(self, *, maxsize: int = DEFAULT_QUEUE) -> TickSubscription:
        """Stream every asset the page is currently pushing."""

        return self.ticks.subscribe_all(maxsize=maxsize)

    def _resolve_asset(self, target: int | str) -> tuple[int, Optional[str]]:
        if isinstance(target, bool):
            raise UnresolvedAsset(f"{target!r} is not an asset identifier")
        if isinstance(target, int):
            return int(target), self._name_for(target)
        if isinstance(target, str):
            text = target.strip()
            if not text:
                raise UnresolvedAsset("an empty string is not an asset identifier")
            if text.isdigit():
                return int(text), self._name_for(int(text))
            if self.assets is None:
                raise UnresolvedAsset(
                    f"{text!r} needs a symbol resolver: construct IQClient with "
                    "assets=<AssetRegistry>, or subscribe by active_id"
                )
            resolved = self.assets.id_for(text)
            if resolved is None:
                raise UnresolvedAsset(f"{text!r} is not in the asset registry")
            return int(resolved), self._name_for(int(resolved)) or text
        raise UnresolvedAsset(f"{target!r} is not an asset identifier")

    def _name_for(self, active_id: int) -> Optional[str]:
        lookup = getattr(self.assets, "name_for", None)
        return lookup(active_id) if callable(lookup) else None

    # -- trading -----------------------------------------------------------

    async def buy(
        self,
        *,
        active_id: int,
        direction: str,
        stake: float = 1.0,
        expiration_size: int = 30,
        payout: Optional[int] = 85,
        demo: bool = True,
        balance_id: Optional[int] = None,
        dry_run: bool = False,
        expired_in: Optional[int] = None,
        min_payout: Optional[int] = None,
    ) -> Any:
        """Place one Blitz order, or return the frame a dry run would send."""

        balance = await self.balance(demo=demo, balance_id=balance_id)
        price = self.last_price(active_id, max_age=PRICE_MAX_AGE)
        if price is None:
            raise NoPrice(
                f"no tick for active_id {active_id} in the last "
                f"{PRICE_MAX_AGE:g}s; open that asset's chart and retry"
            )

        if payout is None:
            # Ask the broker, exactly as the page does, instead of guessing.
            payout = await self.payout(active_id)
            if payout is None:
                raise NoPayout(
                    f"the broker quoted no payout for active_id {active_id}; "
                    "pass --payout explicitly if you know it"
                )

        if min_payout is not None and int(payout) < int(min_payout):
            raise PayoutBelowFloor(
                f"quoted payout {int(payout)}% is below the floor "
                f"{int(min_payout)}%; no order was sent"
            )

        # One id per attempt, used for the frame, the journal, and the reply
        # matcher. Any later call allocates its own, so it can never shift it.
        if dry_run:
            return self._order_frame(
                balance.id,
                active_id,
                direction,
                stake,
                price,
                payout,
                expiration_size,
                expired_in=expired_in,
            )

        positions = await self.positions(balance_id=balance.id, timeout=2.0)
        open_positions = len(
            [
                position
                for position in positions
                if int(position.active_id or 0) == int(active_id)
            ]
        )
        check_limits(
            self.limits,
            stake=stake,
            open_positions=open_positions,
            trades_this_session=self._trades,
            balance=balance,
            total_open_positions=len(positions),
        )

        # A refused order never opened, so correcting the rate and sending once
        # more is safe. A timeout is not: that path halts and never resends.
        attempt_payout = payout
        for attempt in (1, 2):
            request_id = self._next_request_id()
            expired = self.server_now() + (
                int(expired_in) if expired_in is not None else int(expiration_size) - 1
            )
            frame = protocol.build_open_option(
                request_id=request_id,
                balance_id=balance.id,
                active_id=active_id,
                direction=direction,
                stake=stake,
                price=price,
                payout=attempt_payout,
                expiration_size=expiration_size,
                expired=expired,
                local_time=int(time.time() * 1000) % 1_000_000,
            )
            intent = {
                "request_id": request_id,
                "attempt": attempt,
                "active_id": active_id,
                "direction": direction,
                "stake": stake,
                "price": price,
                "payout": attempt_payout,
                "expiration_size": expiration_size,
                "expired": expired,
                "balance_id": balance.id,
            }
            await self._journal_record("intent", intent)

            cursor = self.bridge.cursor()
            # Exactly one tab receives the order: the one whose chart is
            # streaming this asset. Broadcasting would inject the same frame into
            # every open chart and can place the order twice.
            sent = await self.bridge.send_frame(frame, active_id=active_id)
            if sent == 0:
                raise NotConnected(
                    "the extension disconnected before the order was sent"
                )

            data = await self.bridge.wait_for(
                lambda direction, frame: direction == "in"
                and frame.get("name") == "option"
                and str(frame.get("request_id")) == str(request_id),
                timeout=ORDER_TIMEOUT,
                since=cursor,
            )
            if data is None:
                rejection = await self.bridge.wait_for(
                    lambda direction, frame: direction == "in"
                    and frame.get("name") in ("error", "fail"),
                    timeout=1.0,
                    since=cursor,
                )
                # The reply was missed, but the order may still be live. Ask the
                # broker what it thinks before telling the caller anything.
                live = await self._open_on(active_id, balance.id)
                await self._journal_record(
                    "unconfirmed",
                    {**intent, "rejection": rejection, "open_positions": live},
                )
                if live:
                    raise Timeout(
                        "no confirmation frame, but the broker reports "
                        f"{len(live)} open position(s) on active_id {active_id}: "
                        f"{'; '.join(live)}. Check with `trade positions` before "
                        "doing anything else. The order will not be resent."
                    )
                raise Timeout(
                    "the broker did not confirm the order and reports no open "
                    "position; do not retry blindly"
                )

            order = protocol.parse_option(data)
            if order is not None:
                self._trades += 1
                raw_user = order.raw.get("user_id")
                if isinstance(raw_user, int) and not isinstance(raw_user, bool):
                    self._user_id = raw_user
                order = replace(order, request_id=request_id)
                await self._journal_record(
                    "confirmed",
                    {
                        "request_id": request_id,
                        "option_id": order.option_id,
                        "active_id": order.active_id,
                        "direction": order.direction,
                        "stake": order.stake,
                        "open_price": order.open_price,
                        "expiry": order.expiry,
                        "payout": attempt_payout,
                    },
                )
                return order

            reason = protocol.parse_option_error(data)
            actual = protocol.parse_actual_commission(data)
            await self._journal_record(
                "rejected",
                {**intent, "reason": reason, "actual_commission": actual},
            )

            if attempt == 1 and actual is not None:
                corrected = 100 - actual[1]
                if corrected != attempt_payout and corrected > 0:
                    if min_payout is not None and corrected < int(min_payout):
                        raise PayoutBelowFloor(
                            f"the broker's corrected payout {corrected}% is below "
                            f"the floor {int(min_payout)}%; the order was not "
                            "resent"
                        )
                    LOGGER.warning(
                        "broker quoted %d%% (commission %d%%), not %d%%; "
                        "sending once more at the quoted rate",
                        corrected,
                        actual[1],
                        attempt_payout,
                    )
                    attempt_payout = corrected
                    continue

            raise Rejected(
                self._explain_refusal(reason, expiration_size)
                if reason
                else "the option frame could not be parsed"
            )

        raise Rejected("the order was refused twice; stop and inspect the log")

    @staticmethod
    def _explain_refusal(reason: str, expiration_size: int) -> str:
        """Turn the broker's terse refusal into something actionable."""

        text = f"broker refused the order: {reason}"
        if (
            "suspended" in reason.lower()
            and int(expiration_size) < protocol.MIN_BLITZ_EXPIRATION
        ):
            text += (
                f" — this broker's smallest Blitz expiry is "
                f"{protocol.MIN_BLITZ_EXPIRATION}s, so {expiration_size}s was "
                "never available (1, 5, 15, 20, 25 and 29 were refused the same "
                "way; 30 and 45 were accepted)"
            )
        return text

    def _order_frame(
        self,
        balance_id: int,
        active_id: int,
        direction: str,
        stake: float,
        price: float,
        payout: Optional[int],
        expiration_size: int,
        *,
        expired_in: Optional[int] = None,
    ) -> dict[str, Any]:
        """Build the frame a dry run would send."""

        return protocol.build_open_option(
            request_id=self._next_request_id(),
            balance_id=balance_id,
            active_id=active_id,
            direction=direction,
            stake=stake,
            price=price,
            payout=payout,
            expiration_size=expiration_size,
            expired=self.server_now()
            + (int(expired_in) if expired_in is not None else int(expiration_size) - 1),
            local_time=int(time.time() * 1000) % 1_000_000,
        )

    async def _open_on(self, active_id: int, balance_id: int) -> list[str]:
        """Describe any open position on ``active_id`` (used for recovery)."""

        try:
            positions = await self.positions(balance_id=balance_id, timeout=2.0)
        except IQOptionError:
            return []
        return [
            position.describe()
            for position in positions
            if position.active_id == int(active_id)
        ]

    async def wait_settlement(
        self, option_id: int, *, timeout: float = 120.0
    ) -> Optional[Settlement]:
        """Wait for the broker to close the order."""

        # Scan every frame this session remembers, not just new ones: a short
        # contract can settle before ``watch`` is even started.
        data = await self.bridge.wait_for(
            lambda direction, frame: direction == "in"
            and _is_settlement(frame, option_id),
            timeout=timeout,
            since=0,
        )
        if data is None:
            return None
        event = protocol.parse_position_changed(data)
        if event is None:
            return None
        try:
            settlement = Settlement(
                option_id=int(event.get("option_id", option_id)),
                result=str(event.get("result", "")).strip().lower(),
                profit=float(event.get("profit_amount") or 0.0),
                amount=float(event.get("amount") or 0.0),
                open_price=float(event.get("value") or 0.0),
                expiration_value=(
                    float(event["expiration_value"])
                    if event.get("expiration_value") is not None
                    else None
                ),
                raw=event,
            )
        except (TypeError, ValueError):
            return None
        await self._journal_record(
            "settlement",
            {
                "option_id": settlement.option_id,
                "result": settlement.result,
                "profit": settlement.profit,
                "net": settlement.net,
                "expiration_value": settlement.expiration_value,
            },
        )
        return settlement


def _is_settlement(frame: Any, option_id: int) -> bool:
    event = protocol.parse_position_changed(frame)
    if event is None:
        return False
    if int(event.get("option_id", 0)) != int(option_id):
        return False
    result = event.get("result")
    if not isinstance(result, str):
        return False
    return result.strip().lower() in protocol.SETTLEMENT_RESULTS
