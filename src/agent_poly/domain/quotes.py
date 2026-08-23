from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal

from agent_poly.domain.condition_state import ConditionState
from agent_poly.domain.enums import Lifecycle, QuoteAction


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
        default_half_spread: Decimal = Decimal("0.01"),
        skew_factor: Decimal = Decimal("0.0005"),
        max_skew: Decimal = Decimal("0.05"),
        tick_size: Decimal = Decimal("0.01"),
        complete_set_margin: Decimal = Decimal("0.02"),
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
    ) -> Decimal:
        raw_midpoint = (
            state.candidate.midpoint
            if token_id is None
            else state.candidate.token_midpoint(token_id)
        )
        pos = state.position_quantity
        raw_skew = min(self._max_skew, pos * self._skew_factor)
        # Quantize skew to tick boundaries to prevent micro-cancellation churn on tiny partial fills
        ticks = (raw_skew / self._tick_size).to_integral_value(rounding=ROUND_FLOOR)
        skew = ticks * self._tick_size

        if is_buy:
            price = raw_midpoint - self._default_half_spread - skew
            if len(state.candidate.token_ids) == 2 and token_id is not None:
                other_token_id = (
                    state.candidate.token_ids[1]
                    if state.candidate.token_ids[0] == token_id
                    else state.candidate.token_ids[0]
                )
                other_mid = state.candidate.token_midpoint(other_token_id)
                other_est_buy = other_mid - self._default_half_spread
                max_allowed_buy = Decimal("1.00") - self._complete_set_margin - other_est_buy
                price = min(price, max_allowed_buy)
            return max(Decimal("0.01"), min(Decimal("0.99"), price))
        else:
            price = raw_midpoint + self._default_half_spread - skew
            return max(Decimal("0.01"), min(Decimal("0.99"), price))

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
            return QuoteDecision(
                QuoteAction.PLACE,
                "CLOSE_ONLY_POSITION_BACKED_SELL",
                price=sell_price,
                quantity=state.position_quantity,
            )
        if state.strategy_lifecycle is not Lifecycle.RUNNING:
            return QuoteDecision(QuoteAction.HOLD, "STRATEGY_NOT_RUNNING")
        if state.account.kill_switch_engaged or state.account.state.value == "UNKNOWN":
            return QuoteDecision(QuoteAction.CANCEL, "ACCOUNT_FROZEN")
        if not state.account.market_data_fresh or not state.account.economics_fresh:
            return QuoteDecision(QuoteAction.HOLD, "INPUT_STALE")

        buy_price = self.compute_quote_price(state, token_id=token_id, is_buy=True)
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
