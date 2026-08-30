from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from agent_poly.domain.enums import AccountState, Lifecycle, OrderSide, OrderStatus
from agent_poly.domain.rewards import price_is_tick_aligned, valid_tick_size
from agent_poly.domain.types import decimal_value, require_utc, sha256_json

REWARD_MIN_SIZE_BUFFER = Decimal("1.15")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class DecimalModel(StrictModel):
    @field_serializer("*", when_used="json", check_fields=False)
    def serialize_decimal(self, value: object) -> object:
        if isinstance(value, Decimal):
            return format(value, "f")
        return value


class SnapshotGenerations(StrictModel):
    positions: int = Field(ge=0)
    open_orders: int = Field(ge=0)
    cash: int = Field(ge=0)


class MarketCandidate(DecimalModel):
    condition_id: str = Field(min_length=1, max_length=200)
    question: str = Field(min_length=1, max_length=1000)
    token_ids: tuple[str, str]
    token_midpoints: tuple[Decimal, Decimal]
    accepting_orders: bool
    closed: bool
    neg_risk: bool
    live_sports: bool
    midpoint: Decimal
    expected_daily_pusd: Decimal
    reward_min_size: Decimal | None = None
    reward_max_spread: Decimal | None = Field(
        default=None,
        description=(
            "Official sampling rewards.max_spread normalized from cents to a price-distance "
            "fraction by dividing by 100; an eligibility-band input, not order-scoring proof"
        ),
    )
    token_best_bids: tuple[Decimal, Decimal] | None = None
    token_best_asks: tuple[Decimal, Decimal] | None = None
    token_tick_sizes: tuple[Decimal, Decimal] | None = None
    minimum_capital_pusd: Decimal
    competition: Decimal
    market_data_at: datetime
    economics_at: datetime
    end_at: datetime
    event_group: str | None = Field(default=None, max_length=200)

    @field_validator(
        "midpoint", "expected_daily_pusd", "minimum_capital_pusd", "competition", mode="before"
    )
    @classmethod
    def decimals_only(cls, value: Decimal, info: object) -> Decimal:
        return decimal_value(value, field=getattr(info, "field_name", "decimal"))

    @field_validator("reward_min_size", mode="before")
    @classmethod
    def reward_size(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        result = decimal_value(value, field="reward_min_size")
        if result <= 0:
            raise ValueError("reward min size must be positive when known")
        return result

    @field_validator("reward_max_spread", mode="before")
    @classmethod
    def reward_spread(cls, value: Decimal | None) -> Decimal | None:
        if value is None:
            return None
        result = decimal_value(value, field="reward_max_spread")
        if not Decimal("0") < result <= Decimal("1"):
            raise ValueError("normalized reward max spread must be in (0, 1] when known")
        return result

    @field_validator("token_best_bids", "token_best_asks", "token_tick_sizes", mode="before")
    @classmethod
    def token_quote_evidence(cls, value: object, info: object) -> tuple[Decimal, Decimal] | None:
        if value is None:
            return None
        if not isinstance(value, (tuple, list)) or len(value) != 2:
            raise ValueError(f"{getattr(info, 'field_name', 'token evidence')} requires two values")
        return (
            decimal_value(value[0], field=getattr(info, "field_name", "token evidence")),
            decimal_value(value[1], field=getattr(info, "field_name", "token evidence")),
        )

    @field_validator("token_midpoints", mode="before")
    @classmethod
    def token_prices(cls, value: object) -> tuple[Decimal, Decimal]:
        if not isinstance(value, (tuple, list)) or len(value) != 2:
            raise ValueError("binary candidates require two token midpoints")
        first = decimal_value(value[0], field="token_midpoints")
        second = decimal_value(value[1], field="token_midpoints")
        if any(not Decimal("0") < item < Decimal("1") for item in (first, second)):
            raise ValueError("token midpoints must be between zero and one")
        return first, second

    @field_validator("market_data_at", "economics_at", "end_at")
    @classmethod
    def timestamps_utc(cls, value: datetime, info: object) -> datetime:
        return require_utc(value, field=getattr(info, "field_name", "timestamp"))

    @model_validator(mode="after")
    def binary_market_invariants(self) -> MarketCandidate:
        if len(self.token_ids) != 2 or self.token_ids[0] == self.token_ids[1]:
            raise ValueError("binary candidates require two distinct token IDs")
        if self.reward_min_size is not None:
            expected_minimum_capital = self.reward_min_size * sum(
                self.token_midpoints, Decimal("0")
            )
            if self.minimum_capital_pusd != expected_minimum_capital:
                raise ValueError("minimum capital must bind reward min size and both token prices")
        quote_fields = (self.token_best_bids, self.token_best_asks, self.token_tick_sizes)
        if any(value is not None for value in quote_fields):
            if any(value is None for value in quote_fields):
                raise ValueError("token best bids, asks and tick sizes must be supplied together")
            assert self.token_best_bids is not None
            assert self.token_best_asks is not None
            assert self.token_tick_sizes is not None
            for best_bid, best_ask, tick_size in zip(
                self.token_best_bids,
                self.token_best_asks,
                self.token_tick_sizes,
                strict=True,
            ):
                if not Decimal("0") < best_bid < best_ask < Decimal("1"):
                    raise ValueError("token touch must be an open, non-crossed book")
                if not valid_tick_size(tick_size):
                    raise ValueError("token tick size must define a finite price grid")
                if not price_is_tick_aligned(best_bid, tick_size) or not price_is_tick_aligned(
                    best_ask, tick_size
                ):
                    raise ValueError("token touch prices must align with the token tick size")
        return self

    def token_midpoint(self, token_id: str) -> Decimal:
        try:
            return self.token_midpoints[self.token_ids.index(token_id)]
        except ValueError as exc:
            raise KeyError(f"token is not part of candidate: {token_id}") from exc


class FrozenCandidateSnapshot(StrictModel):
    snapshot_id: str = Field(min_length=1, max_length=100)
    generated_at: datetime
    candidates: tuple[MarketCandidate, ...] = Field(max_length=20)
    current_condition_ids: tuple[str, ...] = Field(default=(), max_length=3)

    @field_validator("generated_at")
    @classmethod
    def generated_utc(cls, value: datetime) -> datetime:
        return require_utc(value, field="generated_at")

    @model_validator(mode="after")
    def unique_ids(self) -> FrozenCandidateSnapshot:
        candidate_ids = [candidate.condition_id for candidate in self.candidates]
        if len(candidate_ids) != len(set(candidate_ids)):
            raise ValueError("candidate condition IDs must be unique")
        if len(self.current_condition_ids) != len(set(self.current_condition_ids)):
            raise ValueError("current condition IDs must be unique")
        return self

    def sha256(self) -> str:
        return sha256_json(self.model_dump(mode="python"))


class StrategyState(DecimalModel):
    strategy_id: str
    condition_id: str
    lifecycle: Lifecycle
    allocated_capital_pusd: Decimal
    expected_daily_pusd: Decimal
    position_quantity: Decimal = Decimal("0")
    open_buy_quantity: Decimal = Decimal("0")
    stopped_at: datetime | None = None

    @field_validator(
        "allocated_capital_pusd",
        "expected_daily_pusd",
        "position_quantity",
        "open_buy_quantity",
        mode="before",
    )
    @classmethod
    def strategy_decimals(cls, value: Decimal, info: object) -> Decimal:
        result = decimal_value(value, field=getattr(info, "field_name", "decimal"))
        if getattr(info, "field_name", "") != "expected_daily_pusd" and result < 0:
            raise ValueError("strategy quantities and capital cannot be negative")
        return result

    @field_validator("stopped_at")
    @classmethod
    def stopped_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else require_utc(value, field="stopped_at")


class PositionEvidence(DecimalModel):
    condition_id: str
    token_id: str
    quantity: Decimal = Field(gt=0)
    generation: int = Field(ge=0)
    observed_at: datetime

    @field_validator("quantity", mode="before")
    @classmethod
    def quantity_decimal(cls, value: Decimal) -> Decimal:
        return decimal_value(value, field="quantity")

    @field_validator("observed_at")
    @classmethod
    def observed_utc(cls, value: datetime) -> datetime:
        return require_utc(value, field="observed_at")


class OrderIntent(DecimalModel):
    intent_id: str
    strategy_id: str
    condition_id: str
    token_id: str
    side: OrderSide
    price: Decimal
    quantity: Decimal
    max_loss_pusd: Decimal
    lifecycle: Lifecycle
    generations: SnapshotGenerations
    position_evidence: PositionEvidence | None = None
    created_at: datetime

    @field_validator("price", "quantity", "max_loss_pusd", mode="before")
    @classmethod
    def order_decimals(cls, value: Decimal, info: object) -> Decimal:
        result = decimal_value(value, field=getattr(info, "field_name", "decimal"))
        if getattr(info, "field_name", "") == "price" and not Decimal("0") < result < Decimal("1"):
            raise ValueError("price must be between zero and one")
        if getattr(info, "field_name", "") != "price" and result <= 0:
            raise ValueError("quantity and max loss must be positive")
        return result

    @field_validator("created_at")
    @classmethod
    def created_utc(cls, value: datetime) -> datetime:
        return require_utc(value, field="created_at")


class ManagedOrder(DecimalModel):
    local_order_id: str
    intent: OrderIntent
    status: OrderStatus
    platform_order_id: str | None = None
    filled_quantity: Decimal = Decimal("0")
    reservation_pusd: Decimal = Decimal("0")
    updated_at: datetime
    reason: str | None = None

    @field_validator("updated_at")
    @classmethod
    def updated_utc(cls, value: datetime) -> datetime:
        return require_utc(value, field="updated_at")

    @field_validator("filled_quantity", "reservation_pusd", mode="before")
    @classmethod
    def managed_decimals(cls, value: Decimal, info: object) -> Decimal:
        result = decimal_value(value, field=getattr(info, "field_name", "decimal"))
        if result < 0:
            raise ValueError("managed order quantities cannot be negative")
        return result


class AccountRiskState(DecimalModel):
    state: AccountState
    kill_switch_engaged: bool
    heartbeat_armed: bool
    geo_allowed: bool
    core_healthy: bool
    market_data_fresh: bool
    economics_fresh: bool
    pnl_known: bool
    intraday_pnl_pusd: Decimal | None
    max_intraday_loss_pusd: Decimal
    available_capital_pusd: Decimal
    total_exposure_pusd: Decimal
    max_total_exposure_pusd: Decimal
    market_exposure_pusd: Decimal
    max_market_exposure_pusd: Decimal
    event_group_exposure_pusd: Decimal
    max_event_group_exposure_pusd: Decimal
    policy_allows_new_buy: bool
    current_generations: SnapshotGenerations

    @field_validator(
        "intraday_pnl_pusd",
        "max_intraday_loss_pusd",
        "available_capital_pusd",
        "total_exposure_pusd",
        "max_total_exposure_pusd",
        "market_exposure_pusd",
        "max_market_exposure_pusd",
        "event_group_exposure_pusd",
        "max_event_group_exposure_pusd",
        mode="before",
    )
    @classmethod
    def account_decimals(cls, value: Decimal | None, info: object) -> Decimal | None:
        if value is None:
            return None
        return decimal_value(value, field=getattr(info, "field_name", "decimal"))
