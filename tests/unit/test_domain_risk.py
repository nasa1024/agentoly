from datetime import datetime
from decimal import Decimal

from agent_poly.domain.enums import AccountState, Lifecycle, OrderSide
from agent_poly.domain.models import PositionEvidence, SnapshotGenerations
from agent_poly.domain.risk import RiskEngine
from tests.conftest import make_intent, make_risk


def test_buy_requires_every_final_gate(fixed_now: datetime) -> None:
    risk = make_risk(
        state=AccountState.UNKNOWN,
        kill_switch_engaged=True,
        heartbeat_armed=False,
        geo_allowed=False,
        core_healthy=False,
        market_data_fresh=False,
        economics_fresh=False,
        pnl_known=False,
        intraday_pnl_pusd=None,
        policy_allows_new_buy=False,
        current_generations=SnapshotGenerations(positions=9, open_orders=9, cash=9),
    )
    decision = RiskEngine().evaluate(make_intent(fixed_now), risk)
    assert not decision.allowed
    assert {
        "ACCOUNT_STATE_UNKNOWN",
        "KILL_SWITCH_ENGAGED",
        "HEARTBEAT_NOT_ARMED",
        "INTRADAY_PNL_UNKNOWN",
        "ROTATION_POLICY_DENIED",
        "SNAPSHOT_GENERATION_STALE",
    }.issubset(decision.reasons)


def test_buy_enforces_capital_and_all_exposure_caps(fixed_now: datetime) -> None:
    intent = make_intent(fixed_now, max_loss_pusd=Decimal("10"))
    risk = make_risk(
        available_capital_pusd=Decimal("5"),
        total_exposure_pusd=Decimal("195"),
        market_exposure_pusd=Decimal("45"),
        event_group_exposure_pusd=Decimal("95"),
    )
    reasons = RiskEngine().evaluate(intent, risk).reasons
    assert reasons == (
        "CAPITAL_INSUFFICIENT",
        "TOTAL_EXPOSURE_LIMIT",
        "MARKET_EXPOSURE_LIMIT",
        "EVENT_GROUP_EXPOSURE_LIMIT",
    )


def test_close_only_sell_requires_current_position_evidence(fixed_now: datetime) -> None:
    intent = make_intent(
        fixed_now,
        side=OrderSide.SELL,
        lifecycle=Lifecycle.CLOSE_ONLY,
        position_evidence=None,
    )
    decision = RiskEngine().evaluate(intent, make_risk())
    assert decision.reasons == ("POSITION_EVIDENCE_REQUIRED",)


def test_close_only_cannot_short_or_use_stale_position(fixed_now: datetime) -> None:
    evidence = PositionEvidence(
        condition_id="condition-a",
        token_id="condition-a-yes",
        quantity=Decimal("5"),
        generation=0,
        observed_at=fixed_now,
    )
    intent = make_intent(
        fixed_now,
        side=OrderSide.SELL,
        lifecycle=Lifecycle.CLOSE_ONLY,
        quantity=Decimal("6"),
        position_evidence=evidence,
    )
    reasons = RiskEngine().evaluate(intent, make_risk()).reasons
    assert reasons == ("POSITION_GENERATION_STALE", "SELL_EXCEEDS_POSITION")


def test_valid_position_backed_close_only_sell_is_allowed(fixed_now: datetime) -> None:
    evidence = PositionEvidence(
        condition_id="condition-a",
        token_id="condition-a-yes",
        quantity=Decimal("10"),
        generation=1,
        observed_at=fixed_now,
    )
    intent = make_intent(
        fixed_now,
        side=OrderSide.SELL,
        lifecycle=Lifecycle.CLOSE_ONLY,
        position_evidence=evidence,
    )
    assert RiskEngine().evaluate(intent, make_risk()).allowed
