from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

BookLevel = tuple[Decimal, Decimal]
DEFAULT_HALF_SPREAD = Decimal("0.01")
DEFAULT_COMPLETE_SET_MARGIN = Decimal("0.02")


def valid_tick_size(tick_size: Decimal | None) -> bool:
    """Return whether a CLOB price tick can define a finite grid inside (0, 1)."""

    return bool(
        tick_size is not None
        and tick_size.is_finite()
        and Decimal("0") < tick_size < Decimal("1")
        and (Decimal("1") / tick_size).to_integral_value() == Decimal("1") / tick_size
    )


def price_is_tick_aligned(price: Decimal, tick_size: Decimal | None) -> bool:
    return bool(
        valid_tick_size(tick_size)
        and price.is_finite()
        and (price / tick_size).to_integral_value() == price / tick_size
    )


def _first_tick_strictly_above(value: Decimal, tick_size: Decimal) -> Decimal:
    ticks = (value / tick_size).to_integral_value(rounding=ROUND_FLOOR) + 1
    return ticks * tick_size


def _last_tick_strictly_below(value: Decimal, tick_size: Decimal) -> Decimal:
    ticks = (value / tick_size).to_integral_value(rounding=ROUND_CEILING) - 1
    return ticks * tick_size


def deterministic_pair_buy_prices(
    *,
    midpoints: tuple[Decimal, Decimal],
    best_bids: tuple[Decimal, Decimal] | None,
    best_asks: tuple[Decimal, Decimal] | None,
    tick_sizes: tuple[Decimal, Decimal] | None,
    max_spread: Decimal | None,
    default_half_spread: Decimal,
    complete_set_margin: Decimal,
) -> tuple[Decimal, Decimal] | None:
    """Choose a deterministic, tick-aligned, post-only reward-eligible BUY pair.

    The returned prices are grid points strictly inside the modeled reward band and strictly
    below the current ask.  The Complete Set constraint is checked for the pair as a whole.  A
    missing feasible grid point fails closed instead of handing the Agent a candidate that will
    permanently HOLD at execution time.
    """

    if (
        best_bids is None
        or best_asks is None
        or tick_sizes is None
        or max_spread is None
        or not max_spread.is_finite()
        or max_spread <= 0
        or not default_half_spread.is_finite()
        or default_half_spread < 0
        or not complete_set_margin.is_finite()
        or not Decimal("0") <= complete_set_margin < Decimal("1")
    ):
        return None

    minimums: list[Decimal] = []
    preferred: list[Decimal] = []
    for midpoint, best_bid, best_ask, tick_size in zip(
        midpoints, best_bids, best_asks, tick_sizes, strict=True
    ):
        if (
            not midpoint.is_finite()
            or not best_bid.is_finite()
            or not best_ask.is_finite()
            or not Decimal("0") < midpoint < Decimal("1")
            or not Decimal("0") < best_bid < best_ask < Decimal("1")
            or not valid_tick_size(tick_size)
            or not price_is_tick_aligned(best_bid, tick_size)
            or not price_is_tick_aligned(best_ask, tick_size)
        ):
            return None
        lower = _first_tick_strictly_above(midpoint - max_spread, tick_size)
        upper = min(
            _last_tick_strictly_below(best_ask, tick_size),
            (midpoint / tick_size).to_integral_value(rounding=ROUND_FLOOR) * tick_size,
            Decimal("1") - tick_size,
        )
        if lower <= 0 or lower > upper:
            return None
        raw_preferred = midpoint - default_half_spread
        preferred_price = (raw_preferred / tick_size).to_integral_value(
            rounding=ROUND_FLOOR
        ) * tick_size
        minimums.append(lower)
        preferred.append(min(upper, max(lower, preferred_price)))

    pair_cap = Decimal("1") - complete_set_margin
    if sum(minimums, Decimal("0")) > pair_cap:
        return None

    prices = preferred
    # Reduce the leg with the larger grid slack first, but calculate the required tick count in
    # constant work. Public tick values are untrusted; one-tick-at-a-time adjustment lets an
    # otherwise finite tiny tick turn a scan into an effectively unbounded CPU loop.
    slack_order = sorted(
        range(2),
        key=lambda index: (prices[index] - minimums[index], -index),
        reverse=True,
    )
    for index in slack_order:
        excess = sum(prices, Decimal("0")) - pair_cap
        if excess <= 0:
            break
        tick_size = tick_sizes[index]
        available_ticks = ((prices[index] - minimums[index]) / tick_size).to_integral_value(
            rounding=ROUND_FLOOR
        )
        required_ticks = (excess / tick_size).to_integral_value(rounding=ROUND_CEILING)
        reduction_ticks = min(available_ticks, required_ticks)
        prices[index] -= reduction_ticks * tick_size
    if sum(prices, Decimal("0")) > pair_cap:
        return None

    result = (prices[0], prices[1])
    if not all(
        modeled_reward_band_eligible(
            price=price,
            midpoint=midpoints[index],
            max_spread=max_spread,
        )
        and price < best_asks[index]
        and price_is_tick_aligned(price, tick_sizes[index])
        for index, price in enumerate(result)
    ):
        return None
    return result


def deterministic_maker_sell_price(
    *,
    midpoint: Decimal,
    best_bid: Decimal | None,
    best_ask: Decimal | None,
    tick_size: Decimal | None,
    default_half_spread: Decimal,
    inventory_skew: Decimal,
) -> Decimal | None:
    """Return a tick-aligned maker SELL strictly above the current best bid."""

    if (
        best_bid is None
        or best_ask is None
        or tick_size is None
        or not valid_tick_size(tick_size)
        or not midpoint.is_finite()
        or not best_bid.is_finite()
        or not best_ask.is_finite()
        or not Decimal("0") < best_bid < best_ask < Decimal("1")
        or not price_is_tick_aligned(best_bid, tick_size)
        or not price_is_tick_aligned(best_ask, tick_size)
    ):
        return None
    raw = midpoint + default_half_spread - inventory_skew
    preferred = (raw / tick_size).to_integral_value(rounding=ROUND_CEILING) * tick_size
    price = max(_first_tick_strictly_above(best_bid, tick_size), preferred, tick_size)
    if price >= Decimal("1") or not price_is_tick_aligned(price, tick_size):
        return None
    return price


def reward_sized_pair_quantity(
    *,
    base_capital: Decimal,
    token_prices: tuple[Decimal, Decimal],
    reward_min_size: Decimal | None,
    minimum_size_buffer: Decimal,
) -> Decimal | None:
    """Return the equal-share quantity using the exact discrete runtime capital rule."""

    if (
        reward_min_size is None
        or not base_capital.is_finite()
        or base_capital <= 0
        or not minimum_size_buffer.is_finite()
        or minimum_size_buffer < 1
        or any(not price.is_finite() or price <= 0 for price in token_prices)
    ):
        return None
    combined_price = sum(token_prices, Decimal("0"))
    if combined_price <= 0:
        return None
    shares = (base_capital / combined_price).to_integral_value(rounding=ROUND_FLOOR)
    return shares if shares >= reward_min_size * minimum_size_buffer else None


def size_qualified_reward_midpoint(
    bid_levels: Sequence[BookLevel],
    ask_levels: Sequence[BookLevel],
    *,
    minimum_size: Decimal,
) -> Decimal | None:
    """Model the reward midpoint from independently size-qualified book levels.

    A thin touch cannot establish the reward midpoint: each selected price level must by
    itself carry at least the official reward minimum size. Missing either side fails closed.
    """

    if not minimum_size.is_finite() or minimum_size <= 0:
        return None

    qualified_bids = tuple(
        price
        for price, size in bid_levels
        if price.is_finite()
        and size.is_finite()
        and Decimal("0") < price < Decimal("1")
        and size >= minimum_size
    )
    qualified_asks = tuple(
        price
        for price, size in ask_levels
        if price.is_finite()
        and size.is_finite()
        and Decimal("0") < price < Decimal("1")
        and size >= minimum_size
    )
    if not qualified_bids or not qualified_asks:
        return None

    best_bid = max(qualified_bids)
    best_ask = min(qualified_asks)
    if best_bid >= best_ask:
        return None
    return (best_bid + best_ask) / Decimal("2")


def modeled_reward_band_eligible(
    *,
    price: Decimal,
    midpoint: Decimal,
    max_spread: Decimal | None,
) -> bool:
    """Return modeled band eligibility; the official boundary is strictly excluded."""

    if (
        max_spread is None
        or not price.is_finite()
        or not midpoint.is_finite()
        or not max_spread.is_finite()
        or not Decimal("0") < price < Decimal("1")
        or not Decimal("0") < midpoint < Decimal("1")
        or not Decimal("0") < max_spread <= Decimal("1")
    ):
        return False
    return abs(price - midpoint) < max_spread
