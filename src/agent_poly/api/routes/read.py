from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status

from agent_poly.api.dependencies import get_repository, get_settings
from agent_poly.api.encoding import public_json
from agent_poly.config import Settings
from agent_poly.persistence.protocols import ControlRepository

router = APIRouter(tags=["read"])


@router.get("/health")
async def health(
    repository: ControlRepository = Depends(get_repository),
    settings: Settings = Depends(get_settings),
) -> dict:
    database_ok = await repository.ping()
    return {
        "status": "ok" if database_ok else "degraded",
        "database": "ok" if database_ok else "unavailable",
        "mode": settings.mode.value,
        "build_sha": settings.build_sha,
        "live_capability": False,
        "agent_enabled": settings.agent_enabled,
        "time": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }


@router.get("/runtime")
async def runtime(repository: ControlRepository = Depends(get_repository)) -> dict:
    return public_json(await repository.read_runtime_state())


@router.get("/overview")
async def overview(repository: ControlRepository = Depends(get_repository)) -> dict:
    runtime_state = await repository.read_runtime_state()
    kill_switch = await repository.get_kill_switch()
    strategies = await repository.list_strategy_states()
    proposals = await repository.list_agent_proposals(limit=1)
    intents = await repository.list_rotation_intents(limit=1)
    accounting = await repository.accounting_summary()
    return public_json(
        {
            "runtime": runtime_state,
            "kill_switch": kill_switch,
            "active_strategy_count": sum(item.lifecycle.value != "STOPPED" for item in strategies),
            "latest_proposal": proposals[0] if proposals else None,
            "latest_rotation_intent": intents[0] if intents else None,
            "accounting": accounting,
        }
    )


@router.get("/markets")
async def markets(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_markets(limit=limit))


@router.get("/markets/{condition_id}")
async def market_detail(
    condition_id: str,
    repository: ControlRepository = Depends(get_repository),
) -> dict:
    markets = await repository.list_markets(limit=500)
    market = next((item for item in markets if item.condition_id == condition_id), None)
    if market is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="MARKET_NOT_FOUND")
    return public_json(market)


@router.get("/portfolio")
async def portfolio(repository: ControlRepository = Depends(get_repository)) -> dict:
    return public_json(
        {
            "strategies": await repository.list_strategy_states(),
            "positions": await repository.list_positions(limit=500),
        }
    )


@router.get("/strategies")
async def strategies(repository: ControlRepository = Depends(get_repository)) -> list:
    return public_json(await repository.list_strategy_states())


@router.get("/orders")
async def orders(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_orders(limit=limit))


@router.get("/positions")
async def positions(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_positions(limit=limit))


@router.get("/agent/jobs")
async def agent_jobs(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_agent_jobs(limit=limit))


@router.get("/agent/proposals")
async def agent_proposals(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_agent_proposals(limit=limit))


@router.get("/agent/rotation-intents")
async def rotation_intents(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_rotation_intents(limit=limit))


@router.get("/agent/policy")
async def agent_policy(repository: ControlRepository = Depends(get_repository)) -> dict | None:
    return public_json(await repository.policy_view(now=datetime.now(UTC)))


@router.get("/risk/state")
async def risk_state(repository: ControlRepository = Depends(get_repository)) -> dict:
    clearable, blockers = await repository.can_clear_kill_switch()
    return public_json(
        {
            "kill_switch": await repository.get_kill_switch(),
            "clearable": clearable,
            "clear_blockers": blockers,
            "runtime": await repository.read_runtime_state(),
        }
    )


@router.get("/risk/events")
async def risk_events(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_risk_events(limit=limit))


@router.get("/accounting/summary")
async def accounting(repository: ControlRepository = Depends(get_repository)) -> dict:
    return public_json(await repository.accounting_summary())


@router.get("/equity")
async def equity(repository: ControlRepository = Depends(get_repository)) -> dict:
    summary = await repository.accounting_summary()
    snapshot = summary.get("snapshot") if isinstance(summary, dict) else None
    return public_json(
        {
            "available": bool(snapshot),
            "equity_pusd": None if not snapshot else snapshot.get("equity_pusd"),
            "captured_at": None if not snapshot else snapshot.get("captured_at"),
        }
    )


@router.get("/earnings")
async def earnings(repository: ControlRepository = Depends(get_repository)) -> dict:
    summary = await repository.accounting_summary()
    snapshot = summary.get("snapshot") if isinstance(summary, dict) else None
    return public_json(
        {
            "available": bool(snapshot and snapshot.get("pnl_known")),
            "intraday_pnl_pusd": None if not snapshot else snapshot.get("intraday_pnl_pusd"),
            "profitability_claim": False,
        }
    )


@router.get("/audit")
async def audit(
    limit: int = Query(default=100, ge=1, le=500),
    repository: ControlRepository = Depends(get_repository),
) -> list:
    return public_json(await repository.list_audit(limit=limit))


@router.get("/settings/public")
async def public_settings(settings: Settings = Depends(get_settings)) -> dict:
    return {
        "mode": settings.mode.value,
        "environment": settings.env.value,
        "build_sha": settings.build_sha,
        "agent_enabled": settings.agent_enabled,
        "agent_interval_minutes": settings.agent_interval_minutes,
        "agent_max_jobs_24h": settings.agent_max_jobs_24h,
        "proposal_ttl_seconds": settings.proposal_ttl_seconds,
        "candidate_max_age_seconds": settings.candidate_max_age_seconds,
        "base_capital_pusd": "50",
        "max_agent_exposure_pusd": "200",
        "max_active_markets": 3,
        "live_capability": False,
    }
