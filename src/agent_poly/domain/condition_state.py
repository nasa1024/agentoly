from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from agent_poly.domain.enums import Lifecycle
from agent_poly.domain.models import AccountRiskState, MarketCandidate, SnapshotGenerations
from agent_poly.domain.types import require_utc


@dataclass(frozen=True, slots=True)
class ConditionState:
    condition_id: str
    candidate: MarketCandidate
    strategy_lifecycle: Lifecycle
    account: AccountRiskState
    observed_generations: SnapshotGenerations
    open_order_count: int
    position_quantity: Decimal
    observed_at: datetime

    def __post_init__(self) -> None:
        if self.condition_id != self.candidate.condition_id:
            raise ValueError("condition state candidate mismatch")
        if self.open_order_count < 0 or self.position_quantity < 0:
            raise ValueError("position and open-order values cannot be negative")
        require_utc(self.observed_at, field="observed_at")

    @property
    def generations_current(self) -> bool:
        return self.observed_generations == self.account.current_generations
