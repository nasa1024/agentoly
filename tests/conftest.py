from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agent_poly.domain.enums import AccountState, Lifecycle, OrderSide
from agent_poly.domain.models import (
    AccountRiskState,
    FrozenCandidateSnapshot,
    MarketCandidate,
    OrderIntent,
    SnapshotGenerations,
)
from agent_poly.domain.policy import RotationPolicyV1, SignedRotationPolicy, sign_policy


@pytest.fixture
def fixed_now() -> datetime:
    return datetime(2026, 8, 11, 2, 0, tzinfo=UTC)


def make_candidate(
    now: datetime,
    *,
    condition_id: str = "condition-a",
    expected_daily: str = "5",
    midpoint: str = "0.50",
    minimum_capital: str = "20",
    reward_max_spread: str | None = "0.03",
) -> MarketCandidate:
    token_midpoints = (Decimal(midpoint), Decimal("1") - Decimal(midpoint))
    token_best_bids = tuple(value - Decimal("0.01") for value in token_midpoints)
    token_best_asks = tuple(value + Decimal("0.01") for value in token_midpoints)
    return MarketCandidate(
        condition_id=condition_id,
        question=f"Will {condition_id} resolve yes?",
        token_ids=(f"{condition_id}-yes", f"{condition_id}-no"),
        token_midpoints=token_midpoints,
        accepting_orders=True,
        closed=False,
        neg_risk=False,
        live_sports=False,
        midpoint=Decimal(midpoint),
        expected_daily_pusd=Decimal(expected_daily),
        reward_min_size=Decimal(minimum_capital) / sum(token_midpoints, Decimal("0")),
        reward_max_spread=(None if reward_max_spread is None else Decimal(reward_max_spread)),
        token_best_bids=(token_best_bids[0], token_best_bids[1]),
        token_best_asks=(token_best_asks[0], token_best_asks[1]),
        token_tick_sizes=(Decimal("0.01"), Decimal("0.01")),
        minimum_capital_pusd=Decimal(minimum_capital),
        competition=Decimal("100"),
        market_data_at=now,
        economics_at=now,
        end_at=now + timedelta(days=7),
    )


def make_snapshot(now: datetime, *candidates: MarketCandidate) -> FrozenCandidateSnapshot:
    values = candidates or (make_candidate(now),)
    return FrozenCandidateSnapshot(
        snapshot_id="snapshot-1",
        generated_at=now,
        candidates=tuple(values),
    )


def make_risk(**updates: object) -> AccountRiskState:
    values: dict[str, object] = {
        "state": AccountState.HEALTHY,
        "kill_switch_engaged": False,
        "heartbeat_armed": True,
        "geo_allowed": True,
        "core_healthy": True,
        "market_data_fresh": True,
        "economics_fresh": True,
        "pnl_known": True,
        "intraday_pnl_pusd": Decimal("0"),
        "max_intraday_loss_pusd": Decimal("20"),
        "available_capital_pusd": Decimal("200"),
        "total_exposure_pusd": Decimal("0"),
        "max_total_exposure_pusd": Decimal("200"),
        "market_exposure_pusd": Decimal("0"),
        "max_market_exposure_pusd": Decimal("50"),
        "event_group_exposure_pusd": Decimal("0"),
        "max_event_group_exposure_pusd": Decimal("100"),
        "policy_allows_new_buy": True,
        "current_generations": SnapshotGenerations(positions=1, open_orders=2, cash=3),
    }
    values.update(updates)
    return AccountRiskState(**values)


def make_intent(
    now: datetime,
    *,
    side: OrderSide = OrderSide.BUY,
    lifecycle: Lifecycle = Lifecycle.RUNNING,
    **updates: object,
) -> OrderIntent:
    values: dict[str, object] = {
        "intent_id": "intent-1",
        "strategy_id": "strategy-1",
        "condition_id": "condition-a",
        "token_id": "condition-a-yes",
        "side": side,
        "price": Decimal("0.50"),
        "quantity": Decimal("10"),
        "max_loss_pusd": Decimal("5"),
        "lifecycle": lifecycle,
        "generations": SnapshotGenerations(positions=1, open_orders=2, cash=3),
        "created_at": now,
    }
    values.update(updates)
    return OrderIntent(**values)


def make_signed_policy(
    now: datetime,
    *,
    build_sha: str = "build",
    model_contract_hash: str = "model",
) -> tuple[SignedRotationPolicy, Ed25519PrivateKey]:
    private_key = Ed25519PrivateKey.generate()
    policy = RotationPolicyV1(
        policy_id="policy-1",
        build_sha=build_sha,
        decision_policy_hash="decision",
        risk_policy_hash="risk",
        model_contract_hash=model_contract_hash,
        valid_from=now - timedelta(hours=1),
        valid_until=now + timedelta(days=1),
    )
    return sign_policy(policy, private_key), private_key
