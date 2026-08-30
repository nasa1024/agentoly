from enum import StrEnum


class AccountState(StrEnum):
    HEALTHY = "HEALTHY"
    UNKNOWN = "UNKNOWN"


class AgentDecision(StrEnum):
    HOLD = "HOLD"
    REBALANCE = "REBALANCE"


class AgentMode(StrEnum):
    """Model-owned Provider allocation mode.

    ``AgentDecision`` remains the deterministic internal rotation action. NORMAL and CAUTIOUS
    both derive REBALANCE; HOLD derives HOLD.
    """

    NORMAL = "NORMAL"
    CAUTIOUS = "CAUTIOUS"
    HOLD = "HOLD"


class Lifecycle(StrEnum):
    DRAFT = "DRAFT"
    RUNNING = "RUNNING"
    CLOSE_ONLY = "CLOSE_ONLY"
    PAUSED = "PAUSED"
    STOPPED = "STOPPED"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(StrEnum):
    PENDING = "PENDING"
    LIVE = "LIVE"
    PARTIAL = "PARTIAL"
    FILLED = "FILLED"
    CANCEL_PENDING = "CANCEL_PENDING"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    UNKNOWN = "UNKNOWN"


class QuoteAction(StrEnum):
    HOLD = "HOLD"
    PLACE = "PLACE"
    AMEND = "AMEND"
    CANCEL = "CANCEL"


class IntentStatus(StrEnum):
    PENDING = "PENDING"
    APPLIED = "APPLIED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    LEASED = "LEASED"
    COMPLETED = "COMPLETED"
    HOLD = "HOLD"
