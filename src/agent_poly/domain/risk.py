from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from agent_poly.domain.enums import AccountState, Lifecycle, OrderSide
from agent_poly.domain.models import AccountRiskState, OrderIntent


@dataclass(frozen=True, slots=True)
class RiskDecision:
    allowed: bool
    reasons: tuple[str, ...]


class RiskEngine:
    """Final-boundary fail-closed admission checks.

    This object has no ability to mutate a limit or clear a risk state. Callers must supply the
    latest authoritative account snapshot immediately before invoking an execution port.
    """

    def evaluate(self, intent: OrderIntent, risk: AccountRiskState) -> RiskDecision:
        reasons: list[str] = []
        if risk.state is AccountState.UNKNOWN:
            reasons.append("ACCOUNT_STATE_UNKNOWN")
        if risk.kill_switch_engaged:
            reasons.append("KILL_SWITCH_ENGAGED")
        if not risk.core_healthy:
            reasons.append("CORE_UNHEALTHY")
        if not risk.geo_allowed:
            reasons.append("GEO_DENIED_OR_UNKNOWN")
        if intent.generations != risk.current_generations:
            reasons.append("SNAPSHOT_GENERATION_STALE")

        if intent.side is OrderSide.BUY:
            self._evaluate_buy(intent, risk, reasons)
        else:
            self._evaluate_sell(intent, reasons)
        return RiskDecision(allowed=not reasons, reasons=tuple(reasons))

    @staticmethod
    def _evaluate_buy(
        intent: OrderIntent,
        risk: AccountRiskState,
        reasons: list[str],
    ) -> None:
        if intent.lifecycle is not Lifecycle.RUNNING:
            reasons.append("STRATEGY_NOT_RUNNING")
        if not risk.heartbeat_armed:
            reasons.append("HEARTBEAT_NOT_ARMED")
        if not risk.market_data_fresh:
            reasons.append("MARKET_DATA_STALE")
        if not risk.economics_fresh:
            reasons.append("ECONOMICS_STALE")
        if not risk.pnl_known or risk.intraday_pnl_pusd is None:
            reasons.append("INTRADAY_PNL_UNKNOWN")
        elif risk.intraday_pnl_pusd <= -risk.max_intraday_loss_pusd:
            reasons.append("INTRADAY_LOSS_LIMIT")
        if not risk.policy_allows_new_buy:
            reasons.append("ROTATION_POLICY_DENIED")
        if risk.available_capital_pusd < intent.max_loss_pusd:
            reasons.append("CAPITAL_INSUFFICIENT")
        if risk.total_exposure_pusd + intent.max_loss_pusd > risk.max_total_exposure_pusd:
            reasons.append("TOTAL_EXPOSURE_LIMIT")
        if risk.market_exposure_pusd + intent.max_loss_pusd > risk.max_market_exposure_pusd:
            reasons.append("MARKET_EXPOSURE_LIMIT")
        if (
            risk.event_group_exposure_pusd + intent.max_loss_pusd
            > risk.max_event_group_exposure_pusd
        ):
            reasons.append("EVENT_GROUP_EXPOSURE_LIMIT")

    @staticmethod
    def _evaluate_sell(intent: OrderIntent, reasons: list[str]) -> None:
        if intent.lifecycle not in {Lifecycle.RUNNING, Lifecycle.CLOSE_ONLY}:
            reasons.append("STRATEGY_CANNOT_SELL")
        evidence = intent.position_evidence
        if evidence is None:
            reasons.append("POSITION_EVIDENCE_REQUIRED")
            return
        if evidence.condition_id != intent.condition_id or evidence.token_id != intent.token_id:
            reasons.append("POSITION_EVIDENCE_MISMATCH")
        if evidence.generation != intent.generations.positions:
            reasons.append("POSITION_GENERATION_STALE")
        if intent.quantity > evidence.quantity:
            reasons.append("SELL_EXCEEDS_POSITION")

    @staticmethod
    def projected_loss_budget(intent: OrderIntent) -> Decimal:
        return intent.max_loss_pusd
