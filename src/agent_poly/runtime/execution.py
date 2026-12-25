from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol
from uuid import uuid4

from agent_poly.config import Settings
from agent_poly.domain.condition_state import ConditionState
from agent_poly.domain.enums import AccountState, Lifecycle, OrderSide, OrderStatus, QuoteAction
from agent_poly.domain.models import (
    REWARD_MIN_SIZE_BUFFER,
    AccountRiskState,
    ManagedOrder,
    OrderIntent,
    PositionEvidence,
    SnapshotGenerations,
)
from agent_poly.domain.policy import RotationPolicyV1
from agent_poly.domain.quotes import QuoteDecision, QuoteDecisionEngine
from agent_poly.domain.rewards import (
    DEFAULT_COMPLETE_SET_MARGIN,
    DEFAULT_HALF_SPREAD,
    deterministic_pair_buy_prices,
    modeled_reward_band_eligible,
    reward_sized_pair_quantity,
)
from agent_poly.domain.risk import RiskEngine
from agent_poly.persistence.protocols import RuntimeRepository
from agent_poly.runtime.shadow import ShadowExecutionPort, ShadowOrder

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
        self._risk = RiskEngine()
        self._book_source = book_source
        self._consumed_generations: set[tuple[str, str]] = set()
        self._latest_books: dict[str, Any] = {}
        self._last_book_poll_at: dict[str, datetime] = {}

    async def reconcile(
        self,
        *,
        policy: RotationPolicyV1,
        now: datetime,
        current_error: str | None = None,
        writer_barrier: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        if not self._settings.shadow_execution_enabled:
            return
        runtime = await self._repository.read_runtime_state()
        writer_fence = int(runtime.get("writer_fence") or 0)
        if writer_fence <= 0:
            raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
        await self._repository.initialize_shadow_accounting(
            initial_cash_pusd=policy.initial_cash_pusd,
            now=now,
            writer_fence=writer_fence,
        )
        runtime = await self._repository.read_runtime_state()
        strategies = await self._repository.list_strategy_states()
        markets = {
            item.condition_id: item for item in await self._repository.list_markets(limit=500)
        }
        managed = list(await self._repository.list_managed_orders())
        positions_before_poll = await self._repository.list_positions(limit=500)
        positioned_token_ids = {
            str(item.get("token_id") or "")
            for item in positions_before_poll
            if Decimal(str(item.get("quantity") or 0)) > 0 and item.get("token_id")
        }
        active_token_ids = {
            order.intent.token_id for order in managed if order.status in OPEN_STATUSES
        }
        active_token_ids.update(positioned_token_ids)
        active_order_ids = {
            order.platform_order_id or order.local_order_id
            for order in managed
            if order.status in OPEN_STATUSES
        }
        for strategy in strategies:
            candidate = markets.get(strategy.condition_id)
            if candidate is not None and strategy.lifecycle is not Lifecycle.STOPPED:
                active_token_ids.update(candidate.token_ids)
        self._latest_books = {
            token_id: book
            for token_id, book in self._latest_books.items()
            if token_id in active_token_ids
        }
        self._last_book_poll_at = {
            token_id: polled_at
            for token_id, polled_at in self._last_book_poll_at.items()
            if token_id in active_token_ids
        }
        self._consumed_generations = {
            item for item in self._consumed_generations if item[0] in active_order_ids
        }
        poll_token_ids = positioned_token_ids | {
            order.intent.token_id
            for order in managed
            if order.status in {OrderStatus.LIVE, OrderStatus.PARTIAL}
        }
        due_book_tokens = self._due_book_tokens(poll_token_ids, now=now)
        if due_book_tokens:
            if writer_barrier is None:
                raise RuntimeError("RUNTIME_WRITER_BARRIER_REQUIRED_AFTER_PUBLIC_IO")
            # Start public I/O from a fresh lease and, critically, renew again after it completes.
            # A takeover or expiry while requests are in flight therefore stops every subsequent
            # fill/cancel/submit before it reaches the repository transaction.
            await writer_barrier(now=now)
            await self._poll_books(due_book_tokens, now=now)
            await writer_barrier(now=now)
            barrier_state = await self._repository.read_runtime_state()
            if int(barrier_state.get("writer_fence") or 0) != writer_fence:
                raise RuntimeError("RUNTIME_WRITER_FENCE_LOST")
        writer_fence = int(runtime.get("writer_fence") or 0)
        recovery_fill_conditions = await self._simulate_fills(
            managed=managed,
            now=now,
            writer_fence=writer_fence,
        )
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
        account_state = AccountState(runtime.get("account_state", "UNKNOWN"))
        core_healthy = not runtime.get("last_error") and current_error is None
        if (
            not heartbeat_armed
            or not core_healthy
            or kill_switch.engaged
            or account_state is AccountState.UNKNOWN
        ):
            # Existing orders are mutations too. A dead heartbeat, unhealthy control plane, Kill
            # Switch, or UNKNOWN account must retire them before this tick can return; merely
            # blocking new submissions would leave stale liquidity resting indefinitely.
            await self._cancel_open_orders(
                [order for order in managed if order.status in OPEN_STATUSES],
                now=now,
            )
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
        snapshot_total_exposure = Decimal(str(snapshot.get("total_exposure_pusd") or 0))
        # Accounting snapshots may already include the reservations which are also present in
        # `managed`. Retain only the non-order component here, then add the current in-memory
        # reservation total for every admission check. This makes the second order submitted in
        # one tick see the first without double-counting a pre-existing reservation.
        non_order_exposure = max(snapshot_total_exposure - reserved, Decimal("0"))
        position_cost_by_condition = self._position_cost_by_condition(positions)
        position_exposure = sum(position_cost_by_condition.values(), Decimal("0"))
        # Legacy snapshots did not include position cost. The explicit position ledger is the
        # lower bound, while a newer authoritative snapshot may include additional non-order risk.
        non_order_exposure = max(non_order_exposure, position_exposure)

        for strategy in strategies:
            # Atomic submit/cancel advances the open-order generation. Reload the authoritative
            # aggregate at every strategy boundary so later strategies never reuse a stale
            # generation or a reservation released earlier in this same reconcile call.
            runtime = await self._repository.read_runtime_state()
            generations = SnapshotGenerations(
                positions=int(runtime.get("positions_generation") or 0),
                open_orders=int(runtime.get("open_orders_generation") or 0),
                cash=int(runtime.get("cash_generation") or 0),
            )
            managed = list(await self._repository.list_managed_orders())
            reserved = sum(
                (order.reservation_pusd for order in managed if order.status in OPEN_STATUSES),
                Decimal("0"),
            )
            strategy_open_orders = [
                order
                for order in managed
                if order.intent.strategy_id == strategy.strategy_id
                and order.status in OPEN_STATUSES
            ]
            candidate = markets.get(strategy.condition_id)
            if candidate is None:
                # Missing market evidence cannot justify a resting BUY. Risk-reducing SELLs are
                # left untouched because the missing candidate also prevents safe repricing.
                if await self._cancel_open_orders(
                    [order for order in strategy_open_orders if order.intent.side is OrderSide.BUY],
                    now=now,
                ):
                    return
                continue
            positions_by_token = {
                token_id: self._position_for(positions, strategy.condition_id, token_id)
                for token_id in candidate.token_ids
            }
            if strategy.condition_id in recovery_fill_conditions and not any(
                quantity > 0 for quantity in positions_by_token.values()
            ):
                # A recovery SELL made the condition flat in this call. Rebuilding the reward BUY
                # pair is eligible only on the next reconciliation tick.
                continue
            reward_evidence_fresh = self._reward_evidence_fresh(candidate=candidate, now=now)
            if strategy.lifecycle is Lifecycle.CLOSE_ONLY:
                # A lifecycle transition must retire every RUNNING BUY before composing
                # position-backed exits. Otherwise a stale reward quote can refill inventory
                # while the strategy is trying to become flat.
                open_buys = [
                    order for order in strategy_open_orders if order.intent.side is OrderSide.BUY
                ]
                if open_buys:
                    if await self._cancel_open_orders(open_buys, now=now):
                        return
                    continue

            running_target: Decimal | None = None
            inventory_recovery = strategy.lifecycle is Lifecycle.RUNNING and any(
                quantity > 0 for quantity in positions_by_token.values()
            )
            pair_replacement_orders: list[ManagedOrder] = []
            pair_shadow_orders: list[ShadowOrder] = []
            pending_pair_reservation = Decimal("0")
            if inventory_recovery:
                # Never compound filled inventory by immediately restoring BUY liquidity.
                # Cancel the residual pair first, then use only position-backed maker SELLs.
                # A fresh reward pair is eligible only after these deterministic offsets make
                # both token positions flat.
                open_buys = [
                    order for order in strategy_open_orders if order.intent.side is OrderSide.BUY
                ]
                if open_buys:
                    if await self._cancel_open_orders(open_buys, now=now):
                        return
                    continue
                recovery_candidate = self._candidate_with_recovery_touch(
                    candidate=candidate,
                    positions_by_token=positions_by_token,
                    now=now,
                )
                if recovery_candidate is None:
                    if await self._cancel_open_orders(strategy_open_orders, now=now):
                        return
                    LOGGER.warning(
                        "inventory recovery blocked without fresh maker touch for condition %s",
                        strategy.condition_id,
                    )
                    continue
                candidate = recovery_candidate
            elif strategy.lifecycle is Lifecycle.RUNNING:
                if not reward_evidence_fresh:
                    # Existing reward BUYs cannot rest when current reward evidence is stale. This
                    # gate is intentionally after inventory detection so stale discovery data does
                    # not silently strand a newly filled position without recovery handling.
                    if await self._cancel_open_orders(
                        [
                            order
                            for order in strategy_open_orders
                            if order.intent.side is OrderSide.BUY
                        ],
                        now=now,
                    ):
                        return
                    continue
                stale_recovery_sells = [
                    order for order in strategy_open_orders if order.intent.side is OrderSide.SELL
                ]
                if stale_recovery_sells:
                    if await self._cancel_open_orders(stale_recovery_sells, now=now):
                        return
                    continue
                allocation = min(
                    policy.base_capital_pusd,
                    strategy.allocated_capital_pusd,
                )
                running_target = self._target_pair_quantity(
                    allocation,
                    candidate.token_midpoints,
                    candidate.reward_min_size,
                )
                target_pair_prices = deterministic_pair_buy_prices(
                    midpoints=candidate.token_midpoints,
                    best_bids=candidate.token_best_bids,
                    best_asks=candidate.token_best_asks,
                    tick_sizes=candidate.token_tick_sizes,
                    max_spread=candidate.reward_max_spread,
                    default_half_spread=DEFAULT_HALF_SPREAD,
                    complete_set_margin=DEFAULT_COMPLETE_SET_MARGIN,
                )
                open_buys = [
                    order for order in strategy_open_orders if order.intent.side is OrderSide.BUY
                ]
                pair_is_reward_sized = self._open_pair_matches_target(
                    open_buys,
                    token_ids=candidate.token_ids,
                    token_midpoints=candidate.token_midpoints,
                    reward_max_spread=candidate.reward_max_spread,
                    target_prices=target_pair_prices,
                    target_quantity=running_target,
                )
                if (
                    running_target is None
                    or target_pair_prices is None
                    or (strategy_open_orders and not pair_is_reward_sized)
                ):
                    # Missing/invalid official min_size evidence, an asymmetric partial fill,
                    # or a one-leg fill can no longer silently degrade into one-sided or
                    # sub-minimum liquidity. Cancel-first; a fresh equal-share pair is eligible
                    # for replacement on the next reconciliation tick.
                    if await self._cancel_open_orders(strategy_open_orders, now=now):
                        return
                    continue
            for token_id in candidate.token_ids:
                slot_orders = [
                    order
                    for order in managed
                    if order.intent.strategy_id == strategy.strategy_id
                    and order.intent.token_id == token_id
                    and order.status in OPEN_STATUSES
                ]
                position = positions_by_token[token_id]
                market_fresh = now - candidate.market_data_at <= timedelta(
                    seconds=self._settings.candidate_max_age_seconds
                )
                economics_fresh = now - candidate.economics_at <= timedelta(
                    seconds=self._settings.candidate_max_age_seconds
                )
                risk = AccountRiskState(
                    state=account_state,
                    kill_switch_engaged=kill_switch.engaged,
                    heartbeat_armed=heartbeat_armed,
                    geo_allowed=self._settings.shadow_geo_allowed,
                    core_healthy=core_healthy,
                    market_data_fresh=market_fresh,
                    economics_fresh=economics_fresh,
                    pnl_known=pnl_known,
                    intraday_pnl_pusd=None if pnl is None else Decimal(str(pnl)),
                    max_intraday_loss_pusd=policy.max_intraday_loss_pusd,
                    available_capital_pusd=(
                        Decimal(str(cash)) - reserved - pending_pair_reservation
                    ),
                    total_exposure_pusd=(non_order_exposure + reserved + pending_pair_reservation),
                    max_total_exposure_pusd=policy.max_total_exposure_pusd,
                    market_exposure_pusd=position_cost_by_condition.get(
                        strategy.condition_id, Decimal("0")
                    )
                    + pending_pair_reservation
                    + sum(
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
                        managed,
                        markets,
                        candidate.event_group,
                        position_cost_by_condition,
                    )
                    + pending_pair_reservation,
                    max_event_group_exposure_pusd=policy.max_event_group_exposure_pusd,
                    policy_allows_new_buy=True,
                    current_generations=generations,
                )
                target = running_target if running_target is not None else position
                if target is None:
                    continue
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
                decision = (
                    self._position_sell_decision(
                        state,
                        token_id=token_id,
                        reason="INVENTORY_RECOVERY_POSITION_BACKED_SELL",
                        freeze_on_account=True,
                    )
                    if inventory_recovery
                    else self._position_sell_decision(
                        state,
                        token_id=token_id,
                        reason="CLOSE_ONLY_POSITION_BACKED_SELL",
                        freeze_on_account=False,
                    )
                    if strategy.lifecycle is Lifecycle.CLOSE_ONLY
                    else self._quotes.decide(
                        state,
                        target_quantity=target,
                        token_id=token_id,
                    )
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
                    if await self._cancel_open_orders(slot_orders, now=now):
                        return
                    continue
                if decision.action is QuoteAction.AMEND:
                    # Cancel-first: a replacement is considered only on a later tick after a
                    # durable terminal cancellation. This prevents same-tick double exposure.
                    if strategy.lifecycle is Lifecycle.RUNNING and not inventory_recovery:
                        # A price change on either reward leg invalidates the pair as a unit;
                        # never leave the unchanged leg resting by itself for another tick.
                        if await self._cancel_open_orders(strategy_open_orders, now=now):
                            return
                        break
                    if await self._cancel_open_orders(slot_orders, now=now):
                        return
                    continue
                if decision.action is not QuoteAction.PLACE or decision.price is None:
                    continue
                side = (
                    OrderSide.SELL
                    if strategy.lifecycle is Lifecycle.CLOSE_ONLY or inventory_recovery
                    else OrderSide.BUY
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
                risk_decision = self._risk.evaluate(intent, risk)
                if not risk_decision.allowed:
                    LOGGER.warning(
                        "shadow intent rejected by deterministic risk gate: %s",
                        "|".join(risk_decision.reasons),
                    )
                    continue
                local_order_id = str(uuid4())
                platform_order_id = f"shadow-{local_order_id}"
                shadow_order = ShadowOrder(
                    shadow_order_id=f"shadow-order-{local_order_id}",
                    platform_order_id=platform_order_id,
                    intent=intent,
                    remaining_quantity=intent.quantity,
                    state="LIVE",
                    created_at=now,
                    updated_at=now,
                )
                order = ManagedOrder(
                    local_order_id=local_order_id,
                    intent=intent,
                    status=OrderStatus.LIVE,
                    platform_order_id=platform_order_id,
                    reservation_pusd=(
                        intent.max_loss_pusd if side is OrderSide.BUY else Decimal("0")
                    ),
                    updated_at=now,
                    reason=("INVENTORY_RECOVERY_OFFSET" if inventory_recovery else None),
                )
                if strategy.lifecycle is Lifecycle.RUNNING and not inventory_recovery:
                    pair_replacement_orders.append(order)
                    pair_shadow_orders.append(shadow_order)
                    pending_pair_reservation += order.reservation_pusd
                else:
                    try:
                        committed = await self._repository.commit_shadow_submit(
                            order=order,
                            shadow_order=shadow_order,
                            now=now,
                            writer_fence=writer_fence,
                        )
                    except RuntimeError as exc:
                        if str(exc) in {
                            "LOSS_BUDGET_RESERVATION_DENIED",
                            "SNAPSHOT_GENERATION_STALE",
                        }:
                            LOGGER.warning("atomic shadow submit held: %s", exc)
                            continue
                        raise
                    managed.append(committed)
                    reserved += committed.reservation_pusd
                    refreshed = await self._repository.read_runtime_state()
                    generations = SnapshotGenerations(
                        positions=int(refreshed.get("positions_generation") or 0),
                        open_orders=int(refreshed.get("open_orders_generation") or 0),
                        cash=int(refreshed.get("cash_generation") or 0),
                    )

            if strategy.lifecycle is Lifecycle.RUNNING and not inventory_recovery:
                if len(pair_replacement_orders) != 2 or len(pair_shadow_orders) != 2:
                    continue
                try:
                    committed_pair = await self._repository.commit_shadow_submit_pair(
                        orders=(pair_replacement_orders[0], pair_replacement_orders[1]),
                        shadow_orders=(pair_shadow_orders[0], pair_shadow_orders[1]),
                        now=now,
                        writer_fence=writer_fence,
                    )
                except RuntimeError as exc:
                    if str(exc) in {
                        "LOSS_BUDGET_RESERVATION_DENIED",
                        "SNAPSHOT_GENERATION_STALE",
                    }:
                        LOGGER.warning("atomic shadow pair submit held: %s", exc)
                        continue
                    raise
                managed.extend(committed_pair)
                reserved += sum(
                    (order.reservation_pusd for order in committed_pair),
                    Decimal("0"),
                )

    async def _simulate_fills(
        self, *, managed: list[ManagedOrder], now: datetime, writer_fence: int
    ) -> set[str]:
        recovery_fill_conditions: set[str] = set()
        blocked_buy_conditions: set[str] = set()
        if self._book_source is None:
            return recovery_fill_conditions
        for order in managed:
            if order.status not in {OrderStatus.LIVE, OrderStatus.PARTIAL}:
                continue
            if (
                order.intent.side is OrderSide.BUY
                and order.intent.condition_id in blocked_buy_conditions
            ):
                continue
            # All public I/O for this tick was deduplicated and completed before the post-I/O
            # writer barrier. Never issue another request from inside the mutation loop.
            book = self._latest_books.get(order.intent.token_id)
            if book is None:
                continue
            if book.observed_at <= order.intent.created_at:
                continue
            book_age = now - book.observed_at
            if (
                not timedelta(0)
                <= book_age
                <= timedelta(seconds=self._settings.shadow_book_max_age_seconds)
            ):
                continue
            self._latest_books[order.intent.token_id] = book
            consumed_key = (order.platform_order_id or order.local_order_id, book.generation)
            if consumed_key in self._consumed_generations:
                continue
            observed_price = book.best_ask if order.intent.side is OrderSide.BUY else book.best_bid
            levels = book.ask_levels if order.intent.side is OrderSide.BUY else book.bid_levels
            if levels:
                available = sum(
                    (
                        size
                        for price, size in levels
                        if (
                            price <= order.intent.price
                            if order.intent.side is OrderSide.BUY
                            else price >= order.intent.price
                        )
                    ),
                    Decimal("0"),
                )
            else:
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
                sibling_cancellations: list[tuple[ManagedOrder, Any]] = []
                if order.intent.side is OrderSide.BUY:
                    for sibling in managed:
                        if (
                            sibling.local_order_id == order.local_order_id
                            or sibling.intent.condition_id != order.intent.condition_id
                            or sibling.intent.side is not OrderSide.BUY
                            or sibling.status
                            not in {
                                OrderStatus.LIVE,
                                OrderStatus.PARTIAL,
                                OrderStatus.CANCEL_PENDING,
                            }
                        ):
                            continue
                        if sibling.platform_order_id is None:
                            raise RuntimeError("SHADOW_BUY_SIBLING_WITHOUT_PLATFORM_ID")
                        sibling_shadow = await self._repository.get_shadow_order_by_platform_id(
                            sibling.platform_order_id
                        )
                        if sibling_shadow is None:
                            raise RuntimeError("SHADOW_BUY_SIBLING_MAPPING_MISSING")
                        sibling_cancellations.append(
                            (
                                sibling.model_copy(
                                    update={
                                        "status": OrderStatus.CANCELLED,
                                        "reservation_pusd": Decimal("0"),
                                        "updated_at": now,
                                        "reason": None,
                                    }
                                ),
                                replace(
                                    sibling_shadow,
                                    state="CANCELLED",
                                    updated_at=now,
                                ),
                            )
                        )
                updated = await self._repository.apply_shadow_fill(
                    order=order,
                    fill=fill,
                    book=book,
                    now=now,
                    writer_fence=writer_fence,
                    sibling_cancellations=tuple(sibling_cancellations),
                )
                if updated is not None:
                    self._consumed_generations.add(consumed_key)
                    if order.intent.side is OrderSide.BUY:
                        # Any BUY fill ends this reward-liquidity pair immediately. The repository
                        # atomically retires the filled remainder and every sibling BUY, while this
                        # in-call guard prevents a second crossing snapshot from filling the pair.
                        blocked_buy_conditions.add(order.intent.condition_id)
                    if (
                        order.intent.side is OrderSide.SELL
                        and order.reason == "INVENTORY_RECOVERY_OFFSET"
                    ):
                        recovery_fill_conditions.add(order.intent.condition_id)
        return recovery_fill_conditions

    def _due_book_tokens(self, token_ids: Iterable[str], *, now: datetime) -> tuple[str, ...]:
        """Return unique tokens whose public-book cadence is due in deterministic order."""

        poll_interval = timedelta(seconds=self._settings.book_poll_interval_seconds)
        return tuple(
            token_id
            for token_id in sorted(set(token_ids))
            if (
                (last_poll := self._last_book_poll_at.get(token_id)) is None
                or now < last_poll
                or now - last_poll >= poll_interval
            )
        )

    async def _poll_books(self, token_ids: tuple[str, ...], *, now: datetime) -> None:
        """Poll one deduplicated token batch with bounded concurrency and wall time.

        Every due token is marked attempted before scheduling. A timeout/cancellation therefore
        cannot fall back to a second, unbarriered request later in the same tick, and repeated
        upstream failures remain throttled by the per-token interval.
        """

        if self._book_source is None or not token_ids:
            return
        for token_id in token_ids:
            self._last_book_poll_at[token_id] = now
            # Once a refresh is due, the previous sample is no longer eligible for this tick.
            # A failed or timed-out refresh must not fall back to a book that only looked fresh at
            # tick start but aged while public I/O was blocked.
            self._latest_books.pop(token_id, None)
        semaphore = asyncio.Semaphore(self._settings.book_poll_concurrency)

        async def poll_one(token_id: str) -> None:
            async with semaphore:
                try:
                    book = await self._book_source.observe_book(token_id, now=now)
                    if getattr(book, "token_id", None) != token_id:
                        raise RuntimeError("PUBLIC_BOOK_TOKEN_MISMATCH")
                    self._latest_books[token_id] = book
                except asyncio.CancelledError:
                    raise
                except Exception:
                    LOGGER.warning(
                        "public book observation failed for token %s; no fill evidence retained",
                        token_id,
                        exc_info=True,
                    )

        try:
            async with asyncio.timeout(self._settings.book_poll_batch_timeout_seconds):
                await asyncio.gather(*(poll_one(token_id) for token_id in token_ids))
        except TimeoutError:
            LOGGER.warning(
                "public book batch timed out after %.3fs for %d unique tokens",
                self._settings.book_poll_batch_timeout_seconds,
                len(token_ids),
            )

    def _candidate_with_recovery_touch(
        self,
        *,
        candidate: Any,
        positions_by_token: dict[str, Decimal],
        now: datetime,
    ) -> Any | None:
        best_bids = list(candidate.token_best_bids or (None, None))
        best_asks = list(candidate.token_best_asks or (None, None))
        tick_sizes = list(candidate.token_tick_sizes or (None, None))
        maximum_age = timedelta(seconds=self._settings.shadow_book_max_age_seconds)
        candidate_fresh = (
            timedelta(0)
            <= now - candidate.market_data_at
            <= timedelta(seconds=self._settings.candidate_max_age_seconds)
        )
        for index, token_id in enumerate(candidate.token_ids):
            if positions_by_token[token_id] <= 0:
                continue
            book = self._latest_books.get(token_id)
            book_fresh = bool(
                book is not None and timedelta(0) <= now - book.observed_at <= maximum_age
            )
            if book_fresh:
                best_bids[index] = book.best_bid
                best_asks[index] = book.best_ask
                tick_sizes[index] = book.tick_size or tick_sizes[index]
            elif not candidate_fresh:
                return None
            if best_bids[index] is None or best_asks[index] is None or tick_sizes[index] is None:
                return None
        return candidate.model_copy(
            update={
                "token_best_bids": (best_bids[0], best_bids[1]),
                "token_best_asks": (best_asks[0], best_asks[1]),
                "token_tick_sizes": (tick_sizes[0], tick_sizes[1]),
            }
        )

    @staticmethod
    def _target_pair_quantity(
        base_capital: Decimal,
        token_prices: tuple[Decimal, Decimal],
        reward_min_size: Decimal | None,
    ) -> Decimal | None:
        """Return one reward-sized share quantity for both binary BUY legs.

        The public token midpoint sum provides a conservative cash upper bound for the
        deterministic maker BUY prices: ``shares * (yes_midpoint + no_midpoint)``. Unknown
        official reward size, non-positive prices, or insufficient allocation for the fixed
        min-size buffer is a fail-closed HOLD.
        """

        return reward_sized_pair_quantity(
            base_capital=base_capital,
            token_prices=token_prices,
            reward_min_size=reward_min_size,
            minimum_size_buffer=REWARD_MIN_SIZE_BUFFER,
        )

    def _position_sell_decision(
        self,
        state: ConditionState,
        *,
        token_id: str,
        reason: str,
        freeze_on_account: bool,
    ) -> QuoteDecision:
        if not state.generations_current:
            return QuoteDecision(QuoteAction.HOLD, "SNAPSHOT_GENERATION_STALE")
        if freeze_on_account and (
            state.account.kill_switch_engaged or state.account.state is AccountState.UNKNOWN
        ):
            return QuoteDecision(QuoteAction.CANCEL, "ACCOUNT_FROZEN")
        if state.position_quantity <= 0:
            return QuoteDecision(QuoteAction.CANCEL, "POSITION_SELL_FLAT")
        sell_price = self._quotes.compute_quote_price(state, token_id=token_id, is_buy=False)
        if sell_price is None:
            return QuoteDecision(QuoteAction.HOLD, "NO_FEASIBLE_POST_ONLY_SELL")
        return QuoteDecision(
            QuoteAction.PLACE if state.open_order_count == 0 else QuoteAction.AMEND,
            reason,
            price=sell_price,
            quantity=state.position_quantity,
        )

    def _reward_evidence_fresh(self, *, candidate: Any, now: datetime) -> bool:
        if candidate.reward_min_size is None or candidate.reward_max_spread is None:
            return False
        if not Decimal("0") < candidate.reward_max_spread <= Decimal("1"):
            return False
        maximum_age = timedelta(seconds=self._settings.candidate_max_age_seconds)
        return all(
            timedelta(0) <= now - timestamp <= maximum_age
            for timestamp in (candidate.market_data_at, candidate.economics_at)
        )

    @staticmethod
    def _open_pair_matches_target(
        orders: list[ManagedOrder],
        *,
        token_ids: tuple[str, str],
        token_midpoints: tuple[Decimal, Decimal],
        reward_max_spread: Decimal | None,
        target_prices: tuple[Decimal, Decimal] | None,
        target_quantity: Decimal | None,
    ) -> bool:
        if target_quantity is None or target_prices is None or len(orders) != 2:
            return False
        by_token = {order.intent.token_id: order for order in orders}
        if set(by_token) != set(token_ids) or len(by_token) != 2:
            return False
        return all(
            order.intent.quantity - order.filled_quantity == target_quantity
            and order.intent.price == target_prices[token_ids.index(token_id)]
            and modeled_reward_band_eligible(
                price=order.intent.price,
                midpoint=token_midpoints[token_ids.index(token_id)],
                max_spread=reward_max_spread,
            )
            for token_id, order in by_token.items()
        )

    async def _cancel_open_orders(
        self,
        orders: list[ManagedOrder],
        *,
        now: datetime,
    ) -> bool:
        account_unknown = False
        runtime = await self._repository.read_runtime_state()
        writer_fence = int(runtime.get("writer_fence") or 0)
        for current in orders:
            if current.status not in {
                OrderStatus.LIVE,
                OrderStatus.PARTIAL,
                OrderStatus.CANCEL_PENDING,
            }:
                if current.status is OrderStatus.UNKNOWN:
                    account_unknown = True
                continue
            if current.platform_order_id is None:
                await self._repository.set_account_unknown(
                    reason="SHADOW_CANCEL_WITHOUT_PLATFORM_ID",
                    now=now,
                    writer_fence=writer_fence,
                )
                account_unknown = True
                continue
            shadow_order = await self._repository.get_shadow_order_by_platform_id(
                current.platform_order_id
            )
            if shadow_order is None:
                await self._repository.set_account_unknown(
                    reason="SHADOW_CANCEL_ORDER_MAPPING_MISSING",
                    now=now,
                    writer_fence=writer_fence,
                )
                account_unknown = True
                continue
            cancelled = current.model_copy(
                update={
                    "status": OrderStatus.CANCELLED,
                    "reservation_pusd": Decimal("0"),
                    "updated_at": now,
                    "reason": None,
                }
            )
            cancelled_shadow = replace(
                shadow_order,
                state="CANCELLED",
                updated_at=now,
            )
            try:
                await self._repository.commit_shadow_cancel(
                    order=cancelled,
                    shadow_order=cancelled_shadow,
                    now=now,
                    writer_fence=writer_fence,
                )
            except Exception as exc:
                await self._repository.set_account_unknown(
                    reason=f"SHADOW_CANCEL_ATOMIC_FAILED:{type(exc).__name__}:{str(exc)[:300]}",
                    now=now,
                    writer_fence=writer_fence,
                )
                account_unknown = True
        return account_unknown

    @staticmethod
    def _position_for(positions: list[dict], condition_id: str, token_id: str) -> Decimal:
        for item in positions:
            if item.get("condition_id") == condition_id and item.get("token_id") == token_id:
                return Decimal(str(item.get("quantity") or 0))
        return Decimal("0")

    @staticmethod
    def _event_exposure(
        managed: list[ManagedOrder],
        markets: dict,
        event_group: str | None,
        position_cost_by_condition: dict[str, Decimal],
    ) -> Decimal:
        if event_group is None:
            return Decimal("0")
        order_exposure = sum(
            (
                order.reservation_pusd
                for order in managed
                if order.status in OPEN_STATUSES
                and markets.get(order.intent.condition_id) is not None
                and markets[order.intent.condition_id].event_group == event_group
            ),
            Decimal("0"),
        )
        position_exposure = sum(
            (
                cost
                for condition_id, cost in position_cost_by_condition.items()
                if markets.get(condition_id) is not None
                and markets[condition_id].event_group == event_group
            ),
            Decimal("0"),
        )
        return order_exposure + position_exposure

    @staticmethod
    def _position_cost_by_condition(positions: list[dict]) -> dict[str, Decimal]:
        result: dict[str, Decimal] = {}
        for item in positions:
            condition_id = item.get("condition_id")
            if not condition_id:
                continue
            quantity = Decimal(str(item.get("quantity") or 0))
            average_cost = Decimal(str(item.get("average_cost_pusd") or 0))
            if quantity <= 0 or average_cost < 0:
                continue
            result[str(condition_id)] = result.get(str(condition_id), Decimal("0")) + (
                quantity * average_cost
            )
        return result
