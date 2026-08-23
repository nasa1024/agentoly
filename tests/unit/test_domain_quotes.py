from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from agent_poly.domain.condition_state import ConditionState
from agent_poly.domain.enums import Lifecycle, QuoteAction
from agent_poly.domain.models import SnapshotGenerations
from agent_poly.domain.quotes import OrderReconciler, QuoteDecision, QuoteDecisionEngine
from tests.conftest import make_candidate, make_risk


def state(
    fixed_now: datetime,
    lifecycle: Lifecycle,
    position_quantity: Decimal = Decimal("4"),
) -> ConditionState:
    return ConditionState(
        condition_id="condition-a",
        candidate=make_candidate(fixed_now),
        strategy_lifecycle=lifecycle,
        account=make_risk(),
        observed_generations=SnapshotGenerations(positions=1, open_orders=2, cash=3),
        open_order_count=0,
        position_quantity=position_quantity,
        observed_at=fixed_now,
    )


def test_close_only_quotes_only_evidenced_position(fixed_now: datetime) -> None:
    decision = QuoteDecisionEngine().decide(
        state(fixed_now, Lifecycle.CLOSE_ONLY), target_quantity=Decimal("10")
    )
    assert decision.action is QuoteAction.PLACE
    assert decision.quantity == Decimal("4")
    # Midpoint is 0.50, half-spread is 0.01 -> sell price is 0.51
    assert decision.price == Decimal("0.51")


def test_running_buy_quotes_with_dynamic_spread(fixed_now: datetime) -> None:
    engine = QuoteDecisionEngine(default_half_spread=Decimal("0.02"))
    decision = engine.decide(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("0")),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )
    assert decision.action is QuoteAction.PLACE
    assert decision.quantity == Decimal("10")
    # Midpoint is 0.50, half spread is 0.02 -> 0.48
    assert decision.price == Decimal("0.48")


def test_inventory_skew_lowers_buy_price_for_accumulated_position(fixed_now: datetime) -> None:
    engine = QuoteDecisionEngine(
        default_half_spread=Decimal("0.01"),
        skew_factor=Decimal("0.001"),
        tick_size=Decimal("0.01"),
    )
    # Position = 30 -> skew = floor(30 * 0.001 / 0.01) * 0.01 = 0.03
    decision = engine.decide(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("30")),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )
    assert decision.action is QuoteAction.PLACE
    # 0.50 - 0.01 - 0.03 = 0.46
    assert decision.price == Decimal("0.46")


def test_complete_set_parity_constraint(fixed_now: datetime) -> None:
    engine = QuoteDecisionEngine(
        default_half_spread=Decimal("0.005"),
        complete_set_margin=Decimal("0.04"),
    )
    decision = engine.decide(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("0")),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )
    # Other token midpoint is 0.50, other est buy = 0.50 - 0.005 = 0.495
    # Max allowed buy = 1.00 - 0.04 - 0.495 = 0.465
    assert decision.price <= Decimal("0.465")


def test_stale_generation_holds(fixed_now: datetime) -> None:
    value = state(fixed_now, Lifecycle.RUNNING)
    stale = replace(
        value,
        observed_generations=SnapshotGenerations(positions=99, open_orders=2, cash=3),
    )
    assert QuoteDecisionEngine().decide(stale, target_quantity=Decimal("1")).reason == (
        "SNAPSHOT_GENERATION_STALE"
    )


def test_reconciler_blocks_replacement_until_cancel_confirmed() -> None:
    decision = QuoteDecision(QuoteAction.AMEND, "REPRICE", Decimal("0.5"), Decimal("1"))
    result = OrderReconciler().reconcile(decision, slot="yes-buy", cancel_confirmed=False)
    assert result.action is QuoteAction.HOLD
    assert result.reason == "CANCEL_UNCONFIRMED"
