from decimal import Decimal
from pathlib import Path

from agent_poly.runtime.execution import ShadowExecutionService


def test_pair_target_uses_both_asymmetric_prices_and_equal_shares() -> None:
    target = ShadowExecutionService._target_pair_quantity(
        Decimal("50"),
        (Decimal("0.20"), Decimal("0.80")),
        Decimal("20"),
    )

    assert target == Decimal("50")
    assert target * (Decimal("0.20") + Decimal("0.80")) == Decimal("50")


def test_pair_target_requires_official_min_size_with_fixed_buffer() -> None:
    assert (
        ShadowExecutionService._target_pair_quantity(
            Decimal("50"),
            (Decimal("0.20"), Decimal("0.80")),
            Decimal("44"),
        )
        is None
    )
    assert (
        ShadowExecutionService._target_pair_quantity(
            Decimal("50"),
            (Decimal("0.20"), Decimal("0.80")),
            None,
        )
        is None
    )


def test_migration_does_not_promote_derived_legacy_capital_to_official_min_size() -> None:
    migration = (
        Path(__file__).resolve().parents[2] / "migrations" / "0007_reward_min_size.sql"
    ).read_text(encoding="utf-8")
    normalized = " ".join(migration.lower().split())

    assert "add column if not exists reward_min_size numeric" in normalized
    assert "update agent_poly.markets" not in normalized
    assert "minimum_capital_pusd /" not in normalized
