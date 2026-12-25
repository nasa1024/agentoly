from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pydantic import Field, field_validator

from agent_poly.domain.enums import AgentDecision, Lifecycle
from agent_poly.domain.models import (
    REWARD_MIN_SIZE_BUFFER,
    DecimalModel,
    FrozenCandidateSnapshot,
    MarketCandidate,
    StrategyState,
)
from agent_poly.domain.policy import RotationPolicyV1, SignedRotationPolicy
from agent_poly.domain.rewards import (
    DEFAULT_COMPLETE_SET_MARGIN,
    DEFAULT_HALF_SPREAD,
    deterministic_pair_buy_prices,
    reward_sized_pair_quantity,
)
from agent_poly.domain.types import require_utc


class AgentSelection(DecimalModel):
    decision: AgentDecision
    target_condition_ids: tuple[str, ...] = Field(default=(), max_length=3)
    portfolio_rationale: str = Field(default="", max_length=4000)
    confidence: Decimal = Field(default=Decimal("0"), ge=0, le=1)

    @field_validator("target_condition_ids")
    @classmethod
    def targets_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("target condition IDs must be unique")
        return value


@dataclass(frozen=True, slots=True)
class RotationValidation:
    allowed: bool
    reasons: tuple[str, ...]
    additions: tuple[str, ...] = ()
    removals: tuple[str, ...] = ()
    close_only: tuple[str, ...] = ()


class RotationValidator:
    def validate(
        self,
        *,
        selection: AgentSelection,
        snapshot: FrozenCandidateSnapshot,
        snapshot_sha256: str,
        expected_snapshot_sha256: str,
        strategies: tuple[StrategyState, ...],
        signed_policy: SignedRotationPolicy,
        signature_valid: bool,
        now: datetime,
        build_sha: str,
        decision_policy_hash: str,
        risk_policy_hash: str,
        model_contract_hash: str,
        max_snapshot_age_seconds: int = 300,
    ) -> RotationValidation:
        now = require_utc(now, field="now")
        policy = signed_policy.policy
        reasons: list[str] = []
        if not signature_valid:
            reasons.append("POLICY_SIGNATURE_INVALID")
        if not policy.valid_from <= now <= policy.valid_until:
            reasons.append("POLICY_EXPIRED_OR_NOT_YET_VALID")
        bindings = {
            "BUILD_SHA_MISMATCH": (policy.build_sha, build_sha),
            "DECISION_POLICY_HASH_MISMATCH": (
                policy.decision_policy_hash,
                decision_policy_hash,
            ),
            "RISK_POLICY_HASH_MISMATCH": (policy.risk_policy_hash, risk_policy_hash),
            "MODEL_CONTRACT_HASH_MISMATCH": (policy.model_contract_hash, model_contract_hash),
        }
        reasons.extend(reason for reason, pair in bindings.items() if pair[0] != pair[1])
        if snapshot_sha256 != expected_snapshot_sha256 or snapshot.sha256() != snapshot_sha256:
            reasons.append("SNAPSHOT_HASH_MISMATCH")
        if now - snapshot.generated_at > timedelta(seconds=max_snapshot_age_seconds):
            reasons.append("SNAPSHOT_STALE")
        if selection.decision is AgentDecision.HOLD:
            if selection.target_condition_ids:
                reasons.append("HOLD_MUST_NOT_HAVE_TARGETS")
            return RotationValidation(allowed=not reasons, reasons=tuple(reasons))

        candidates = {candidate.condition_id: candidate for candidate in snapshot.candidates}
        target_ids = selection.target_condition_ids
        if not target_ids:
            reasons.append("REBALANCE_REQUIRES_TARGETS")
        if len(target_ids) > policy.max_active_markets:
            reasons.append("MAX_ACTIVE_MARKETS_EXCEEDED")
        for condition_id in target_ids:
            candidate = candidates.get(condition_id)
            if candidate is None:
                reasons.append(f"TARGET_NOT_IN_SNAPSHOT:{condition_id}")
                continue
            reasons.extend(self.candidate_reasons(candidate, policy, now))

        current = {
            strategy.condition_id: strategy
            for strategy in strategies
            if strategy.lifecycle != Lifecycle.STOPPED
        }
        target_set = set(target_ids)
        current_set = set(current)
        additions = tuple(
            condition_id for condition_id in target_ids if condition_id not in current_set
        )
        removals = tuple(sorted(current_set - target_set))
        if len(additions) + len(removals) > policy.max_adjustments_per_job:
            reasons.append("MAX_ADJUSTMENTS_EXCEEDED")
        projected_capital = policy.base_capital_pusd * Decimal(len(target_ids))
        residual = sum(
            (
                strategy.allocated_capital_pusd
                for condition_id, strategy in current.items()
                if condition_id in removals
                and (strategy.position_quantity > 0 or strategy.open_buy_quantity > 0)
            ),
            Decimal("0"),
        )
        if projected_capital + residual > policy.max_agent_exposure_pusd:
            reasons.append("MAX_AGENT_EXPOSURE_EXCEEDED")

        stopped_by_condition = {
            strategy.condition_id: strategy for strategy in strategies if strategy.stopped_at
        }
        for condition_id in additions:
            stopped = stopped_by_condition.get(condition_id)
            if (
                stopped
                and stopped.stopped_at
                and now - stopped.stopped_at < timedelta(hours=policy.reentry_cooldown_hours)
            ):
                reasons.append(f"REENTRY_COOLDOWN:{condition_id}")

        self._validate_improvement(additions, removals, candidates, current, policy, reasons)
        close_only = tuple(
            condition_id
            for condition_id in removals
            if current[condition_id].position_quantity > 0
            or current[condition_id].open_buy_quantity > 0
        )
        return RotationValidation(
            allowed=not reasons,
            reasons=tuple(reasons),
            additions=additions,
            removals=removals,
            close_only=close_only,
        )

    @staticmethod
    def candidate_reasons(
        candidate: MarketCandidate,
        policy: RotationPolicyV1,
        now: datetime,
    ) -> list[str]:
        reasons: list[str] = []
        prefix = candidate.condition_id
        if not candidate.accepting_orders or candidate.closed:
            reasons.append(f"MARKET_NOT_OPEN:{prefix}")
        if candidate.neg_risk:
            reasons.append(f"NEG_RISK_INELIGIBLE:{prefix}")
        if candidate.live_sports:
            reasons.append(f"LIVE_SPORTS_INELIGIBLE:{prefix}")
        if any(
            not policy.min_midpoint <= midpoint <= policy.max_midpoint
            for midpoint in candidate.token_midpoints
        ):
            reasons.append(f"MIDPOINT_OUTSIDE_ENVELOPE:{prefix}")
        if candidate.expected_daily_pusd <= 0 or candidate.competition <= 0:
            reasons.append(f"ECONOMICS_INELIGIBLE:{prefix}")
        if candidate.reward_min_size is None:
            reasons.append(f"REWARD_MIN_SIZE_UNAVAILABLE:{prefix}")
        elif (
            reward_sized_pair_quantity(
                base_capital=policy.base_capital_pusd,
                token_prices=candidate.token_midpoints,
                reward_min_size=candidate.reward_min_size,
                minimum_size_buffer=REWARD_MIN_SIZE_BUFFER,
            )
            is None
        ):
            reasons.append(f"REWARD_BUFFERED_MINIMUM_EXCEEDS_BASE:{prefix}")
        if candidate.reward_max_spread is None:
            reasons.append(f"REWARD_MAX_SPREAD_UNAVAILABLE:{prefix}")
        elif not Decimal("0") < candidate.reward_max_spread <= Decimal("1"):
            reasons.append(f"REWARD_MAX_SPREAD_INVALID:{prefix}")
        if (
            candidate.token_best_bids is None
            or candidate.token_best_asks is None
            or candidate.token_tick_sizes is None
        ):
            reasons.append(f"QUOTE_EVIDENCE_UNAVAILABLE:{prefix}")
        elif (
            deterministic_pair_buy_prices(
                midpoints=candidate.token_midpoints,
                best_bids=candidate.token_best_bids,
                best_asks=candidate.token_best_asks,
                tick_sizes=candidate.token_tick_sizes,
                max_spread=candidate.reward_max_spread,
                default_half_spread=DEFAULT_HALF_SPREAD,
                complete_set_margin=DEFAULT_COMPLETE_SET_MARGIN,
            )
            is None
        ):
            reasons.append(f"REWARD_PAIR_NOT_QUOTEABLE:{prefix}")
        if candidate.minimum_capital_pusd > policy.base_capital_pusd:
            reasons.append(f"MINIMUM_CAPITAL_EXCEEDS_BASE:{prefix}")
        horizon_start = datetime.combine(
            (now + timedelta(days=1)).date(), datetime.min.time(), tzinfo=UTC
        )
        if candidate.end_at < horizon_start + timedelta(days=1, hours=12):
            reasons.append(f"EVIDENCE_HORIZON_TOO_SHORT:{prefix}")
        return reasons

    @staticmethod
    def _validate_improvement(
        additions: tuple[str, ...],
        removals: tuple[str, ...],
        candidates: dict[str, MarketCandidate],
        current: dict[str, StrategyState],
        policy: RotationPolicyV1,
        reasons: list[str],
    ) -> None:
        if not additions or not removals:
            return
        incoming = sorted(
            (candidates[item].expected_daily_pusd for item in additions if item in candidates),
            reverse=True,
        )
        outgoing = sorted(current[item].expected_daily_pusd for item in removals)
        for new_value, old_value in zip(incoming, outgoing, strict=False):
            absolute = new_value - old_value
            relative = absolute / old_value if old_value > 0 else Decimal("Infinity")
            if absolute < policy.min_absolute_improvement_pusd:
                reasons.append("ABSOLUTE_IMPROVEMENT_TOO_SMALL")
            if relative < policy.min_relative_improvement:
                reasons.append("RELATIVE_IMPROVEMENT_TOO_SMALL")
