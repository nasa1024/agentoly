from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Protocol
from uuid import uuid4

from agent_poly.config import Settings
from agent_poly.domain.condition_state import ConditionState
from agent_poly.domain.enums import AccountState, Lifecycle, OrderSide, OrderStatus, QuoteAction
from agent_poly.domain.models import (
    AccountRiskState,
    ManagedOrder,
    OrderIntent,
    PositionEvidence,
    SnapshotGenerations,
)
from agent_poly.domain.orders import OrderManager
from agent_poly.domain.policy import RotationPolicyV1
from agent_poly.domain.quotes import QuoteDecisionEngine
from agent_poly.domain.risk import RiskEngine
from agent_poly.persistence.protocols import RuntimeRepository
from agent_poly.runtime.shadow import ShadowExecutionPort

OPEN_STATUSES = {
    OrderStatus.PENDING,
    OrderStatus.LIVE,
    OrderStatus.PARTIAL,
    OrderStatus.CANCEL_PENDING,
    OrderStatus.UNKNOWN,
}
LOGGER = logging.getLogger("agent_poly.runtime.execution")


class PublicBookSource(Protocol):
    async def observe_book(self, token_id: str, *, now: datetime | None = None) -> Any: ...


class ShadowExecutionService:
    """Deterministic SHADOW quote composition. The Agent never enters this boundary."""

    def __init__(
        self,
        *,
        repository: RuntimeRepository,
        settings: Settings,
        book_source: PublicBookSource | None = None,
    ) -> None:
        self._repository = repository
        self._settings = settings
        self._quotes = QuoteDecisionEngine()
        self._shadow = ShadowExecutionPort(store=repository)
        self._orders = OrderManager(
            self._shadow,
            repository,
            RiskEngine(),
        )
        self._book_source = book_source
        self._consumed_generations: set[tuple[str, str]] = set()

    async def reconcile(self, *, policy: RotationPolicyV1, now: datetime) -> None:
        if not self._settings.shadow_execution_enabled:
            return
        await self._repository.initialize_shadow_accounting(
            initial_cash_pusd=policy.initial_cash_pusd,
            now=now,
        )
        runtime = await self._repository.read_runtime_state()
        strategies = await self._repository.list_strategy_states()
        markets = {
            item.condition_id: item for item in await self._repository.list_markets(limit=500)
        }
        managed = list(await self._repository.list_managed_orders())
        writer_fence = int(runtime.get("writer_fence") or 0)
        await self._simulate_fills(managed=managed, now=now, writer_fence=writer_fence)
        # A fill advances cash, positions and open-order generations. Never quote from the
        # pre-fill view, even inside the same tick.
        runtime = await self._repository.read_runtime_state()
        accounting = await self._repository.accounting_summary()
        snapshot = accounting.get("snapshot") if accounting.get("available") else None
        if not isinstance(snapshot, dict):
            return
        strategies = await self._repository.list_strategy_states()
        positions = await self._repository.list_positions(limit=500)
        managed = list(await self._repository.list_managed_orders())
        kill_switch = await self._repository.get_kill_switch()
        generations = SnapshotGenerations(
            positions=int(runtime.get("positions_generation") or 0),
            open_orders=int(runtime.get("open_orders_generation") or 0),
            cash=int(runtime.get("cash_generation") or 0),
        )
        heartbeat_at = runtime.get("heartbeat_at")
        heartbeat_armed = bool(
            heartbeat_at
            and now - heartbeat_at <= timedelta(seconds=self._settings.writer_lease_seconds * 2)
        )
        if not heartbeat_armed:
            return
        await self._repository.stop_flat_close_only_strategies(
            writer_fence=writer_fence,
            now=now,
        )
        strategies = await self._repository.list_strategy_states()
        reserved = sum(
            (order.reservation_pusd for order in managed if order.status in OPEN_STATUSES),
            Decimal("0"),
        )
        cash = snapshot.get("cash_pusd")
        pnl = snapshot.get("intraday_pnl_pusd")
        pnl_known = bool(snapshot.get("pnl_known")) and pnl is not None
        total_exposure = Decimal(str(snapshot.get("total_exposure_pusd") or 0))

        for strategy in strategies:
            candidate = markets.get(strategy.condition_id)
            if candidate is None:
                continue
            for token_id in candidate.token_ids:
                slot_orders = [
                    order
                    for order in managed
                    if order.intent.strategy_id == strategy.strategy_id
                    and order.intent.token_id == token_id
                    and order.status in OPEN_STATUSES
                ]
                position = self._position_for(positions, strategy.condition_id, token_id)
                market_fresh = now - candidate.market_data_at <= timedelta(
                    seconds=self._settings.candidate_max_age_seconds
                )
                economics_fresh = now - candidate.economics_at <= timedelta(
                    seconds=self._settings.candidate_max_age_seconds
                )
                risk = AccountRiskState(
                    state=AccountState(runtime.get("account_state", "UNKNOWN")),
                    kill_switch_engaged=kill_switch.engaged,
                    heartbeat_armed=heartbeat_armed,
                    geo_allowed=self._settings.shadow_geo_allowed,
                    core_healthy=not runtime.get("last_error"),
                    market_data_fresh=market_fresh,
                    economics_fresh=economics_fresh,
                    pnl_known=pnl_known,
                    intraday_pnl_pusd=None if pnl is None else Decimal(str(pnl)),
                    max_intraday_loss_pusd=policy.max_intraday_loss_pusd,
                    available_capital_pusd=Decimal(str(cash)) - reserved,
                    total_exposure_pusd=total_exposure,
                    max_total_exposure_pusd=policy.max_total_exposure_pusd,
                    market_exposure_pusd=sum(
                        (
                            order.reservation_pusd
                            for order in managed
                            if order.intent.condition_id == strategy.condition_id
                            and order.status in OPEN_STATUSES
                        ),
                        Decimal("0"),
                    ),
                    max_market_exposure_pusd=policy.max_market_exposure_pusd,
                    event_group_exposure_pusd=self._event_exposure(
                        managed, markets, candidate.event_group
                    ),
                    max_event_group_exposure_pusd=policy.max_event_group_exposure_pusd,
                    policy_allows_new_buy=True,
                    current_generations=generations,
                )
                target = self._target_quantity(
                    policy.base_capital_pusd, candidate.token_midpoint(token_id)
                )
                quote_quantity = (
                    target
                    if strategy.lifecycle is Lifecycle.CLOSE_ONLY
                    else max(target - position, Decimal("0"))
                )
                state = ConditionState(
                    condition_id=strategy.condition_id,
                    candidate=candidate,
                    strategy_lifecycle=strategy.lifecycle,
                    account=risk,
                    observed_generations=generations,
                    open_order_count=len(slot_orders),
                    position_quantity=position,
                    observed_at=now,
                )
                decision = self._quotes.decide(
                    state,
                    target_quantity=quote_quantity,
                    token_id=token_id,
                )
                if (
                    decision.action is QuoteAction.AMEND
                    and decision.price is not None
                    and decision.quantity is not None
                    and len(slot_orders) == 1
                    and slot_orders[0].intent.price == decision.price
                    and slot_orders[0].intent.quantity - slot_orders[0].filled_quantity
                    == decision.quantity
                ):
                    # The desired quote already exists. Preserve queue position and avoid
                    # cancel/re-submit churn.
                    continue
                if decision.action is QuoteAction.CANCEL:
                    for current in slot_orders:
                        cancelled = await self._orders.cancel(current, now=now)
                        await self._repository.put_managed_order(cancelled)
                        if cancelled.status is OrderStatus.UNKNOWN:
                            await self._repository.set_account_unknown(
                                reason=cancelled.reason or "CANCEL_OUTCOME_UNKNOWN",
                                now=now,
                            )
                    continue
                if decision.action is QuoteAction.AMEND:
                    # Cancel-first: a replacement is considered only on a later tick after a
                    # durable terminal cancellation. This prevents same-tick double exposure.
                    for current in slot_orders:
                        cancelled = await self._orders.cancel(current, now=now)
                        await self._repository.put_managed_order(cancelled)
                        if cancelled.status is OrderStatus.UNKNOWN:
                            await self._repository.set_account_unknown(
                                reason=cancelled.reason or "CANCEL_OUTCOME_UNKNOWN",
                                now=now,
                            )
                    continue
                if decision.action is not QuoteAction.PLACE or decision.price is None:
                    continue
                side = (
                    OrderSide.SELL if strategy.lifecycle is Lifecycle.CLOSE_ONLY else OrderSide.BUY
                )
                if side is OrderSide.SELL and position <= 0:
                    continue
                intent_id = str(uuid4())
                quantity = position if side is OrderSide.SELL else decision.quantity
                if quantity is None or quantity < 1:
                    continue
                intent = OrderIntent(
                    intent_id=intent_id,
                    strategy_id=strategy.strategy_id,
                    condition_id=strategy.condition_id,
                    token_id=token_id,
                    side=side,
                    price=decision.price,
                    quantity=quantity,
                    max_loss_pusd=decision.price * quantity,
                    lifecycle=strategy.lifecycle,
                    generations=generations,
                    position_evidence=(
                        PositionEvidence(
                            condition_id=strategy.condition_id,
                            token_id=token_id,
                            quantity=position,
                            generation=generations.positions,
                            observed_at=now,
                        )
                        if side is OrderSide.SELL
                        else None
                    ),
                    created_at=now,
                )
                order = await self._orders.submit(
                    local_order_id=str(uuid4()),
                    intent=intent,
                    latest_risk=risk,
                    now=now,
                )
                await self._repository.put_managed_order(order)
                managed.append(order)
                reserved += order.reservation_pusd
                if order.status is OrderStatus.UNKNOWN:
                    await self._repository.set_account_unknown(
                        reason=order.reason or "SUBMIT_OUTCOME_UNKNOWN",
                        now=now,
                    )
                    return

    async def _simulate_fills(
        self, *, managed: list[ManagedOrder], now: datetime, writer_fence: int
    ) -> None:
        if self._book_source is None:
            return
        for order in managed:
            if order.status not in {OrderStatus.LIVE, OrderStatus.PARTIAL}:
                continue
            try:
                book = await self._book_source.observe_book(order.intent.token_id, now=now)
            except Exception:
                LOGGER.warning(
                    "public book observation failed for token %s; no SHADOW fill applied",
                    order.intent.token_id,
                    exc_info=True,
                )
                continue
            if book.observed_at <= order.intent.created_at:
                continue
            if now - book.observed_at > timedelta(
                seconds=self._settings.shadow_book_max_age_seconds
            ):
                continue
            consumed_key = (order.platform_order_id or order.local_order_id, book.generation)
            if consumed_key in self._consumed_generations:
                continue
            observed_price = book.best_ask if order.intent.side is OrderSide.BUY else book.best_bid
            available = (
                book.ask_quantity if order.intent.side is OrderSide.BUY else book.bid_quantity
            )
            if observed_price is None or available <= 0 or order.platform_order_id is None:
                continue
            fill = await self._shadow.simulate_cross(
                platform_order_id=order.platform_order_id,
                observed_price=observed_price,
                available_quantity=available,
                observed_at=book.observed_at,
                persist=False,
            )
            if fill is not None:
                updated = await self._repository.apply_shadow_fill(
                    order=order,
                    fill=fill,
                    book=book,
                    now=now,
                    writer_fence=writer_fence,
                )
                if updated is not None:
                    self._consumed_generations.add(consumed_key)

    @staticmethod
    def _target_quantity(base_capital: Decimal, midpoint: Decimal) -> Decimal:
        return (base_capital / Decimal("2") / midpoint).to_integral_value(rounding=ROUND_FLOOR)

    @staticmethod
    def _position_for(positions: list[dict], condition_id: str, token_id: str) -> Decimal:
        for item in positions:
            if item.get("condition_id") == condition_id and item.get("token_id") == token_id:
                return Decimal(str(item.get("quantity") or 0))
        return Decimal("0")

    @staticmethod
    def _event_exposure(
        managed: list[ManagedOrder], markets: dict, event_group: str | None
    ) -> Decimal:
        if event_group is None:
            return Decimal("0")
        return sum(
            (
                order.reservation_pusd
                for order in managed
                if order.status in OPEN_STATUSES
                and markets.get(order.intent.condition_id) is not None
                and markets[order.intent.condition_id].event_group == event_group
            ),
            Decimal("0"),
        )
