from decimal import Decimal

from agent_poly.domain.rewards import (
    deterministic_pair_buy_prices,
    modeled_reward_band_eligible,
    price_is_tick_aligned,
    size_qualified_reward_midpoint,
)


def test_reward_midpoint_skips_thin_touch_levels() -> None:
    midpoint = size_qualified_reward_midpoint(
        (
            (Decimal("0.39"), Decimal("19.99")),
            (Decimal("0.37"), Decimal("20")),
        ),
        (
            (Decimal("0.41"), Decimal("19.99")),
            (Decimal("0.43"), Decimal("20")),
        ),
        minimum_size=Decimal("20"),
    )

    assert midpoint == Decimal("0.40")


def test_reward_midpoint_fails_closed_when_one_side_has_no_qualified_level() -> None:
    assert (
        size_qualified_reward_midpoint(
            ((Decimal("0.39"), Decimal("20")),),
            ((Decimal("0.41"), Decimal("19.99")),),
            minimum_size=Decimal("20"),
        )
        is None
    )


def test_modeled_three_cent_reward_band_strictly_excludes_boundary() -> None:
    assert modeled_reward_band_eligible(
        price=Decimal("0.5299"),
        midpoint=Decimal("0.50"),
        max_spread=Decimal("0.03"),
    )
    assert not modeled_reward_band_eligible(
        price=Decimal("0.53"),
        midpoint=Decimal("0.50"),
        max_spread=Decimal("0.03"),
    )
    assert not modeled_reward_band_eligible(
        price=Decimal("0.50"),
        midpoint=Decimal("0.50"),
        max_spread=Decimal("1.01"),
    )


def test_pair_complete_set_adjustment_is_bounded_for_small_valid_tick() -> None:
    tick = Decimal("0.000001")

    prices = deterministic_pair_buy_prices(
        midpoints=(Decimal("0.70"), Decimal("0.70")),
        best_bids=(Decimal("0.60"), Decimal("0.60")),
        best_asks=(Decimal("0.80"), Decimal("0.80")),
        tick_sizes=(tick, tick),
        max_spread=Decimal("0.30"),
        default_half_spread=Decimal("0"),
        complete_set_margin=Decimal("0.02"),
    )

    assert prices is not None
    assert sum(prices, Decimal("0")) <= Decimal("0.98")
    assert all(price_is_tick_aligned(price, tick) for price in prices)
    assert all(
        modeled_reward_band_eligible(
            price=price,
            midpoint=Decimal("0.70"),
            max_spread=Decimal("0.30"),
        )
        for price in prices
    )
