from datetime import datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from agent_poly.domain.models import FrozenCandidateSnapshot, MarketCandidate
from tests.conftest import make_candidate


def test_money_rejects_binary_float(fixed_now: datetime) -> None:
    with pytest.raises((ValidationError, TypeError), match="binary float"):
        make_candidate(fixed_now).model_copy(update={"midpoint": 0.5}, deep=True).__class__(
            **{
                **make_candidate(fixed_now).model_dump(),
                "midpoint": 0.5,
            }
        )


def test_decimal_serializes_as_string(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now)
    payload = candidate.model_dump(mode="json")
    assert payload["midpoint"] == "0.50"
    assert payload["expected_daily_pusd"] == "5"


def test_snapshot_hash_is_order_and_value_bound(fixed_now: datetime) -> None:
    first = make_candidate(fixed_now, condition_id="a")
    second = make_candidate(fixed_now, condition_id="b")
    one = FrozenCandidateSnapshot(
        snapshot_id="one", generated_at=fixed_now, candidates=(first, second)
    )
    two = FrozenCandidateSnapshot(
        snapshot_id="one", generated_at=fixed_now, candidates=(second, first)
    )
    assert one.sha256() != two.sha256()
    assert len(one.sha256()) == 64


def test_snapshot_rejects_duplicate_conditions(fixed_now: datetime) -> None:
    candidate = make_candidate(fixed_now)
    with pytest.raises(ValidationError, match="unique"):
        FrozenCandidateSnapshot(
            snapshot_id="duplicate",
            generated_at=fixed_now,
            candidates=(candidate, candidate),
        )


def test_naive_market_time_is_rejected(fixed_now: datetime) -> None:
    values = make_candidate(fixed_now).model_dump()
    values["market_data_at"] = datetime(2026, 8, 11)
    with pytest.raises(ValidationError, match="timezone-aware"):
        MarketCandidate(**values)


def test_non_finite_decimal_is_rejected(fixed_now: datetime) -> None:
    values = make_candidate(fixed_now).model_dump()
    values["competition"] = Decimal("NaN")
    with pytest.raises(ValidationError, match="finite"):
        MarketCandidate(**values)
