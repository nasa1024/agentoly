from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from agent_poly.domain.condition_state import ConditionState
from agent_poly.domain.enums import Lifecycle, QuoteAction
from agent_poly.domain.rewards import (
    DEFAULT_COMPLETE_SET_MARGIN,
    DEFAULT_HALF_SPREAD,
    deterministic_maker_sell_price,
    deterministic_pair_buy_prices,
    modeled_reward_band_eligible,
)


@dataclass(frozen=True, slots=True)
class QuoteDecision:
    action: QuoteAction
    reason: str
    price: Decimal | None = None
    quantity: Decimal | None = None


class QuoteDecisionEngine:
    """Deterministic decision boundary with dynamic spread and inventory skew.

    The model never enters this method.
    """

    def __init__(
        self,
        *,
        default_half_spread: Decimal = DEFAULT_HALF_SPREAD,
        skew_factor: Decimal = Decimal("0.0005"),
        max_skew: Decimal = Decimal("0.05"),
        tick_size: Decimal = Decimal("0.01"),
        complete_set_margin: Decimal = DEFAULT_COMPLETE_SET_MARGIN,
    ) -> None:
        self._default_half_spread = default_half_spread
        self._skew_factor = skew_factor
        self._max_skew = max_skew
        self._tick_size = tick_size
        self._complete_set_margin = complete_set_margin

    def compute_quote_price(
        self,
        state: ConditionState,
        *,
        token_id: str | None,
        is_buy: bool,
    ) -> Decimal | None:
        raw_midpoint = (
            state.candidate.midpoint
            if token_id is None
            else state.candidate.token_midpoint(token_id)
        )
        if is_buy:
            if token_id is None:
                return None
            pair = deterministic_pair_buy_prices(
                midpoints=state.candidate.token_midpoints,
                best_bids=state.candidate.token_best_bids,
                best_asks=state.candidate.token_best_asks,
                tick_sizes=state.candidate.token_tick_sizes,
                max_spread=state.candidate.reward_max_spread,
                default_half_spread=self._default_half_spread,
                complete_set_margin=self._complete_set_margin,
            )
            return None if pair is None else pair[state.candidate.token_ids.index(token_id)]
        if token_id is None:
            return None
        index = state.candidate.token_ids.index(token_id)
        token_tick_size = (
            None
            if state.candidate.token_tick_sizes is None
            else state.candidate.token_tick_sizes[index]
        )
        # Recovery aggressiveness is part of the token's real price grid. The constructor tick is
        # retained only as a compatibility fallback for legacy candidates; deterministic SELL
        # pricing still fails closed below when current token tick evidence is absent.
        skew_tick_size = token_tick_size or self._tick_size
        pos = state.position_quantity
        raw_skew = min(self._max_skew, pos * self._skew_factor)
        ticks = (raw_skew / skew_tick_size).to_integral_value(rounding=ROUND_FLOOR)
        skew = ticks * skew_tick_size
        return deterministic_maker_sell_price(
            midpoint=raw_midpoint,
            best_bid=(
                None
                if state.candidate.token_best_bids is None
                else state.candidate.token_best_bids[index]
            ),
            best_ask=(
                None
                if state.candidate.token_best_asks is None
                else state.candidate.token_best_asks[index]
            ),
            tick_size=token_tick_size,
            default_half_spread=self._default_half_spread,
            inventory_skew=skew,
        )

    def decide(
        self, state: ConditionState, *, target_quantity: Decimal, token_id: str | None = None
    ) -> QuoteDecision:
        if not state.generations_current:
            return QuoteDecision(QuoteAction.HOLD, "SNAPSHOT_GENERATION_STALE")
        if state.strategy_lifecycle is Lifecycle.PAUSED:
            return QuoteDecision(QuoteAction.CANCEL, "STRATEGY_PAUSED")
        if state.strategy_lifecycle is Lifecycle.CLOSE_ONLY:
            if state.position_quantity <= 0:
                return QuoteDecision(QuoteAction.CANCEL, "CLOSE_ONLY_FLAT")
            sell_price = self.compute_quote_price(state, token_id=token_id, is_buy=False)
            if sell_price is None:
                return QuoteDecision(QuoteAction.HOLD, "NO_FEASIBLE_POST_ONLY_SELL")
            return QuoteDecision(
                QuoteAction.PLACE,
                "CLOSE_ONLY_POSITION_BACKED_SELL",
                price=sell_price,
                quantity=state.position_quantity,
            )
        if state.strategy_lifecycle is not Lifecycle.RUNNING:
            return QuoteDecision(QuoteAction.HOLD, "STRATEGY_NOT_RUNNING")
        if state.position_quantity > 0:
            return QuoteDecision(QuoteAction.CANCEL, "INVENTORY_RECOVERY_REQUIRED")
        if state.account.kill_switch_engaged or state.account.state.value == "UNKNOWN":
            return QuoteDecision(QuoteAction.CANCEL, "ACCOUNT_FROZEN")
        if not state.account.market_data_fresh or not state.account.economics_fresh:
            return QuoteDecision(QuoteAction.HOLD, "INPUT_STALE")

        buy_price = self.compute_quote_price(state, token_id=token_id, is_buy=True)
        if buy_price is None:
            return QuoteDecision(QuoteAction.HOLD, "NO_FEASIBLE_REWARD_MAKER_PAIR")
        reward_midpoint = (
            state.candidate.midpoint
            if token_id is None
            else state.candidate.token_midpoint(token_id)
        )
        if not modeled_reward_band_eligible(
            price=buy_price,
            midpoint=reward_midpoint,
            max_spread=state.candidate.reward_max_spread,
        ):
            return QuoteDecision(QuoteAction.HOLD, "MODELED_REWARD_BAND_INELIGIBLE")
        return QuoteDecision(
            QuoteAction.PLACE if state.open_order_count == 0 else QuoteAction.AMEND,
            "DETERMINISTIC_MAKER_QUOTE",
            price=buy_price,
            quantity=target_quantity,
        )


@dataclass(frozen=True, slots=True)
class ReconcileAction:
    action: QuoteAction
    slot: str
    reason: str


class OrderReconciler:
    def reconcile(
        self, decision: QuoteDecision, *, slot: str, cancel_confirmed: bool
    ) -> ReconcileAction:
        if decision.action in {QuoteAction.PLACE, QuoteAction.AMEND} and not cancel_confirmed:
            return ReconcileAction(QuoteAction.HOLD, slot, "CANCEL_UNCONFIRMED")
        return ReconcileAction(decision.action, slot, decision.reason)
