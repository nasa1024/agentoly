from datetime import datetime, timedelta
from decimal import Decimal

from agent_poly.domain.enums import AgentDecision, Lifecycle
from agent_poly.domain.models import StrategyState
from agent_poly.domain.rotation import AgentSelection, RotationValidator
from tests.conftest import make_candidate, make_signed_policy, make_snapshot


def validate(
    fixed_now: datetime,
    *,
    targets: tuple[str, ...],
    strategies: tuple[StrategyState, ...] = (),
    expected: tuple[object, ...] = (),
):
    candidates = expected or tuple(make_candidate(fixed_now, condition_id=item) for item in targets)
    snapshot = make_snapshot(fixed_now, *candidates)
    signed, private = make_signed_policy(fixed_now)
    del private
    return RotationValidator().validate(
        selection=AgentSelection(
            decision=AgentDecision.REBALANCE,
            target_condition_ids=targets,
            portfolio_rationale="bounded selection",
            confidence=Decimal("0.8"),
        ),
        snapshot=snapshot,
        snapshot_sha256=snapshot.sha256(),
        expected_snapshot_sha256=snapshot.sha256(),
        strategies=strategies,
        signed_policy=signed,
        signature_valid=True,
        now=fixed_now,
        build_sha="build",
        decision_policy_hash="decision",
        risk_policy_hash="risk",
        model_contract_hash="model",
    )


def test_valid_three_market_portfolio_uses_150_under_200_ceiling(fixed_now: datetime) -> None:
    result = validate(fixed_now, targets=("a", "b", "c"))
    assert result.allowed
    assert result.additions == ("a", "b", "c")


def test_target_must_be_in_frozen_top20(fixed_now: datetime) -> None:
    snapshot = make_snapshot(fixed_now, make_candidate(fixed_now, condition_id="a"))
    signed, _ = make_signed_policy(fixed_now)
    result = RotationValidator().validate(
        selection=AgentSelection(
            decision=AgentDecision.REBALANCE,
            target_condition_ids=("missing",),
            portfolio_rationale="bad",
            confidence=Decimal("0.1"),
        ),
        snapshot=snapshot,
        snapshot_sha256=snapshot.sha256(),
        expected_snapshot_sha256=snapshot.sha256(),
        strategies=(),
        signed_policy=signed,
        signature_valid=True,
        now=fixed_now,
        build_sha="build",
        decision_policy_hash="decision",
        risk_policy_hash="risk",
        model_contract_hash="model",
    )
    assert "TARGET_NOT_IN_SNAPSHOT:missing" in result.reasons


def test_target_without_official_reward_min_size_fails_closed(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now, condition_id="missing-min-size").model_copy(
        update={"reward_min_size": None}
    )

    result = validate(
        fixed_now,
        targets=(candidate.condition_id,),
        expected=(candidate,),
    )

    assert not result.allowed
    assert "REWARD_MIN_SIZE_UNAVAILABLE:missing-min-size" in result.reasons


def test_target_without_official_reward_max_spread_fails_closed(fixed_now: datetime) -> None:
    candidate = make_candidate(
        fixed_now,
        condition_id="missing-max-spread",
        reward_max_spread=None,
    )

    result = validate(
        fixed_now,
        targets=(candidate.condition_id,),
        expected=(candidate,),
    )

    assert not result.allowed
    assert "REWARD_MAX_SPREAD_UNAVAILABLE:missing-max-spread" in result.reasons


def test_target_with_invalid_normalized_reward_max_spread_fails_closed(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now, condition_id="invalid-max-spread").model_copy(
        update={"reward_max_spread": Decimal("1.01")}
    )

    result = validate(
        fixed_now,
        targets=(candidate.condition_id,),
        expected=(candidate,),
    )

    assert not result.allowed
    assert "REWARD_MAX_SPREAD_INVALID:invalid-max-spread" in result.reasons


def test_rotation_requires_both_token_reward_midpoints_inside_policy_envelope(
    fixed_now: datetime,
) -> None:
    candidate = make_candidate(fixed_now, condition_id="second-token-outside").model_copy(
        update={
            "token_midpoints": (Decimal("0.50"), Decimal("0.95")),
            "minimum_capital_pusd": Decimal("29"),
        }
    )

    result = validate(
        fixed_now,
        targets=(candidate.condition_id,),
        expected=(candidate,),
    )

    assert not result.allowed
    assert "MIDPOINT_OUTSIDE_ENVELOPE:second-token-outside" in result.reasons


def test_rotation_requires_both_absolute_and_relative_improvement(fixed_now: datetime) -> None:
    current = StrategyState(
        strategy_id="old",
        condition_id="old",
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=Decimal("10"),
    )
    incoming = make_candidate(fixed_now, condition_id="new", expected_daily="12")
    result = validate(
        fixed_now,
        targets=("new",),
        strategies=(current,),
        expected=(incoming,),
    )
    assert "RELATIVE_IMPROVEMENT_TOO_SMALL" in result.reasons


def test_gradual_rotation_can_retain_two_current_markets_and_replace_one(
    fixed_now: datetime,
) -> None:
    strategies = tuple(
        StrategyState(
            strategy_id=f"strategy-{condition_id}",
            condition_id=condition_id,
            lifecycle=Lifecycle.RUNNING,
            allocated_capital_pusd=Decimal("50"),
            expected_daily_pusd=Decimal(expected_daily),
        )
        for condition_id, expected_daily in (("old-a", "1"), ("old-b", "2"), ("old-c", "3"))
    )
    result = validate(
        fixed_now,
        targets=("old-b", "old-c", "new"),
        strategies=strategies,
        expected=(
            make_candidate(fixed_now, condition_id="old-b", expected_daily="2"),
            make_candidate(fixed_now, condition_id="old-c", expected_daily="3"),
            make_candidate(fixed_now, condition_id="new", expected_daily="5"),
        ),
    )

    assert result.allowed
    assert result.additions == ("new",)
    assert result.removals == ("old-a",)


def test_position_removal_becomes_close_only_and_reserves_exposure(fixed_now: datetime) -> None:
    current = StrategyState(
        strategy_id="old",
        condition_id="old",
        lifecycle=Lifecycle.RUNNING,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=Decimal("1"),
        position_quantity=Decimal("10"),
    )
    result = validate(
        fixed_now,
        targets=("new",),
        strategies=(current,),
        expected=(make_candidate(fixed_now, condition_id="new", expected_daily="5"),),
    )
    assert result.allowed
    assert result.close_only == ("old",)


def test_reentry_cooldown_is_24_hours(fixed_now: datetime) -> None:
    stopped = StrategyState(
        strategy_id="stopped",
        condition_id="new",
        lifecycle=Lifecycle.STOPPED,
        allocated_capital_pusd=Decimal("50"),
        expected_daily_pusd=Decimal("5"),
        stopped_at=fixed_now - timedelta(hours=23),
    )
    result = validate(fixed_now, targets=("new",), strategies=(stopped,))
    assert "REENTRY_COOLDOWN:new" in result.reasons


def test_snapshot_over_five_minutes_is_rejected(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now - timedelta(minutes=6))
    snapshot = make_snapshot(fixed_now - timedelta(minutes=6), candidate)
    signed, _ = make_signed_policy(fixed_now)
    result = RotationValidator().validate(
        selection=AgentSelection(
            decision=AgentDecision.REBALANCE,
            target_condition_ids=(candidate.condition_id,),
            portfolio_rationale="stale",
            confidence=Decimal("0.5"),
        ),
        snapshot=snapshot,
        snapshot_sha256=snapshot.sha256(),
        expected_snapshot_sha256=snapshot.sha256(),
        strategies=(),
        signed_policy=signed,
        signature_valid=True,
        now=fixed_now,
        build_sha="build",
        decision_policy_hash="decision",
        risk_policy_hash="risk",
        model_contract_hash="model",
    )
    assert "SNAPSHOT_STALE" in result.reasons
