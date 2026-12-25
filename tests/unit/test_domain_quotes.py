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
    reward_max_spread: str = "0.03",
) -> ConditionState:
    return ConditionState(
        condition_id="condition-a",
        candidate=make_candidate(fixed_now, reward_max_spread=reward_max_spread),
        strategy_lifecycle=lifecycle,
        account=make_risk(),
        observed_generations=SnapshotGenerations(positions=1, open_orders=2, cash=3),
        open_order_count=0,
        position_quantity=position_quantity,
        observed_at=fixed_now,
    )


def test_close_only_quotes_only_evidenced_position(fixed_now: datetime) -> None:
    decision = QuoteDecisionEngine().decide(
        state(fixed_now, Lifecycle.CLOSE_ONLY),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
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


def test_running_position_cancels_buy_for_inventory_recovery(fixed_now: datetime) -> None:
    engine = QuoteDecisionEngine(
        default_half_spread=Decimal("0.01"),
        skew_factor=Decimal("0.001"),
        tick_size=Decimal("0.01"),
    )
    # Position = 30 -> skew = floor(30 * 0.001 / 0.01) * 0.01 = 0.03
    decision = engine.decide(
        state(
            fixed_now,
            Lifecycle.RUNNING,
            position_quantity=Decimal("30"),
            reward_max_spread="0.05",
        ),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )
    assert decision.action is QuoteAction.CANCEL
    assert decision.reason == "INVENTORY_RECOVERY_REQUIRED"


def test_recovery_sell_skew_uses_current_token_tick(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now).model_copy(
        update={
            "token_best_bids": (Decimal("0.499"), Decimal("0.489")),
            "token_best_asks": (Decimal("0.511"), Decimal("0.511")),
            "token_tick_sizes": (Decimal("0.001"), Decimal("0.001")),
        }
    )
    value = replace(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("15")),
        candidate=candidate,
    )
    engine = QuoteDecisionEngine(
        default_half_spread=Decimal("0.01"),
        skew_factor=Decimal("0.0005"),
        tick_size=Decimal("0.01"),
    )

    price = engine.compute_quote_price(
        value,
        token_id="condition-a-yes",
        is_buy=False,
    )

    # Raw skew 0.0075 floors to seven current 0.001 ticks. The old fixed 0.01 grid yielded 0.510.
    assert price == Decimal("0.503")


def test_complete_set_clamp_outside_modeled_band_holds(fixed_now: datetime) -> None:
    engine = QuoteDecisionEngine(
        default_half_spread=Decimal("0.005"),
        complete_set_margin=Decimal("0.04"),
    )
    decision = engine.decide(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("0")),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )
    assert decision.action is QuoteAction.PLACE
    assert decision.price == Decimal("0.48")


def test_default_half_spread_at_modeled_band_boundary_holds(fixed_now: datetime) -> None:
    decision = QuoteDecisionEngine().decide(
        state(
            fixed_now,
            Lifecycle.RUNNING,
            position_quantity=Decimal("0"),
            reward_max_spread="0.01",
        ),
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )

    assert decision.action is QuoteAction.HOLD
    assert decision.reason == "NO_FEASIBLE_REWARD_MAKER_PAIR"


def test_buy_stays_post_only_below_thin_touch(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now).model_copy(
        update={
            "token_best_bids": (Decimal("0.48"), Decimal("0.49")),
            "token_best_asks": (Decimal("0.49"), Decimal("0.51")),
        }
    )
    value = replace(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("0")),
        candidate=candidate,
    )

    decision = QuoteDecisionEngine().decide(
        value,
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )

    assert decision.action is QuoteAction.PLACE
    assert decision.price == Decimal("0.48")
    assert decision.price < candidate.token_best_asks[0]


def test_half_tick_midpoint_is_quantized_without_crossing(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now).model_copy(
        update={
            "midpoint": Decimal("0.505"),
            "token_midpoints": (Decimal("0.505"), Decimal("0.495")),
            "token_best_bids": (Decimal("0.49"), Decimal("0.48")),
            "token_best_asks": (Decimal("0.52"), Decimal("0.51")),
            "token_tick_sizes": (Decimal("0.01"), Decimal("0.01")),
        }
    )
    value = replace(
        state(fixed_now, Lifecycle.RUNNING, position_quantity=Decimal("0")),
        candidate=candidate,
    )

    decision = QuoteDecisionEngine().decide(
        value,
        target_quantity=Decimal("10"),
        token_id="condition-a-yes",
    )

    assert decision.action is QuoteAction.PLACE
    assert decision.price == Decimal("0.49")
    assert decision.price % Decimal("0.01") == 0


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
