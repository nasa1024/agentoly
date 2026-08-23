from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from agent_poly.domain.models import FrozenCandidateSnapshot, MarketCandidate
from agent_poly.domain.policy import RotationPolicyV1

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
CALIBRATION_DIVISOR = Decimal("2")
BASE_CAPITAL_PUSD = Decimal("50")


class PublicMarketDataError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PublicBookSnapshot:
    token_id: str
    generation: str
    observed_at: datetime
    best_bid: Decimal | None
    best_ask: Decimal | None
    bid_quantity: Decimal
    ask_quantity: Decimal


def _decimal(value: Any, *, default: Decimal | None = None) -> Decimal:
    if value is None and default is not None:
        return default
    if isinstance(value, float):
        value = str(value)
    try:
        result = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PublicMarketDataError("invalid decimal in public market payload") from exc
    if not result.is_finite():
        raise PublicMarketDataError("non-finite decimal in public market payload")
    return result


def _parse_time(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise PublicMarketDataError("missing public market timestamp")
    normalized = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise PublicMarketDataError("invalid public market timestamp") from exc
    if parsed.tzinfo is None:
        raise PublicMarketDataError("naive public market timestamp")
    return parsed.astimezone(UTC)


def _decode(response: httpx.Response) -> Any:
    if len(response.content) > MAX_RESPONSE_BYTES:
        raise PublicMarketDataError("public market response too large")
    response.raise_for_status()
    return json.loads(response.text, parse_float=Decimal, parse_int=Decimal)


@dataclass(frozen=True, slots=True)
class _RawCandidate:
    condition_id: str
    question: str
    token_ids: tuple[str, str]
    token_prices: tuple[Decimal, Decimal]
    accepting_orders: bool
    closed: bool
    neg_risk: bool
    live_sports: bool
    reward_daily: Decimal
    minimum_size: Decimal
    end_at: datetime
    event_group: str | None


class PolymarketPublicClient:
    """Strict unauthenticated adapter for fixed official public endpoints."""

    def __init__(
        self,
        *,
        base_url: str,
        max_pages: int = 12,
        book_concurrency: int = 8,
        client: httpx.AsyncClient | None = None,
        allow_test_host: bool = False,
    ) -> None:
        parsed = urlparse(base_url)
        if not allow_test_host and (
            parsed.scheme != "https" or parsed.hostname != "clob.polymarket.com"
        ):
            raise ValueError("public market base URL must be https://clob.polymarket.com")
        self._base_url = base_url.rstrip("/")
        self._max_pages = max_pages
        self._book_concurrency = book_concurrency
        self._owned_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(20),
            follow_redirects=False,
            headers={"User-Agent": "agent-poly-shadow/0.1"},
        )

    async def close(self) -> None:
        if self._owned_client:
            await self._client.aclose()

    async def scan(
        self,
        *,
        now: datetime | None = None,
        policy: RotationPolicyV1 | None = None,
        pinned_condition_ids: tuple[str, ...] = (),
    ) -> FrozenCandidateSnapshot:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        raw = await self._list_sampling_markets(current)
        # Remove markets that can never pass the deterministic rotation validator before
        # spending the bounded book-request budget. Policy-dependent limits are applied by
        # Runtime when it freezes the Agent job snapshot.
        horizon_start = datetime.combine(
            (current + timedelta(days=1)).date(), datetime.min.time(), tzinfo=UTC
        )
        raw = [
            item
            for item in raw
            if item.accepting_orders
            and not item.closed
            and not item.neg_risk
            and not item.live_sports
            and item.end_at >= horizon_start + timedelta(days=1, hours=12)
            and (
                policy is None
                or (
                    policy.min_midpoint <= item.token_prices[0] <= policy.max_midpoint
                    and item.minimum_size * sum(item.token_prices) <= policy.base_capital_pusd
                )
            )
        ]
        ranked = sorted(raw, key=lambda item: (item.reward_daily, item.condition_id), reverse=True)
        raw_by_condition = {item.condition_id: item for item in raw}
        pinned = tuple(
            candidate
            for condition_id in pinned_condition_ids
            if (candidate := raw_by_condition.get(condition_id)) is not None
        )
        pinned_ids = {item.condition_id for item in pinned}
        # Refresh currently managed, still-eligible markets in the same public scan. They are
        # evidence pins, not a ranking boost: the final snapshot remains capped at 20 and the
        # remaining slots preserve deterministic expected-daily ranking.
        shortlist = (
            *pinned,
            *(item for item in ranked if item.condition_id not in pinned_ids),
        )[:60]
        semaphore = asyncio.Semaphore(self._book_concurrency)
        base_capital_pusd = BASE_CAPITAL_PUSD if policy is None else policy.base_capital_pusd

        async def score(item: _RawCandidate) -> MarketCandidate | None:
            async with semaphore:
                try:
                    books = await asyncio.gather(
                        *(self._book(token_id) for token_id in item.token_ids)
                    )
                    competition = sum((self._book_notional(book) for book in books), Decimal("0"))
                    if competition <= 0:
                        return None
                    minimum_capital = item.minimum_size * sum(item.token_prices)
                    share = min(Decimal("1"), base_capital_pusd / competition)
                    expected_daily = item.reward_daily * share / CALIBRATION_DIVISOR
                    observed_at = datetime.now(UTC)
                    return MarketCandidate(
                        condition_id=item.condition_id,
                        question=item.question,
                        token_ids=item.token_ids,
                        token_midpoints=item.token_prices,
                        accepting_orders=item.accepting_orders,
                        closed=item.closed,
                        neg_risk=item.neg_risk,
                        live_sports=item.live_sports,
                        midpoint=item.token_prices[0],
                        expected_daily_pusd=expected_daily,
                        minimum_capital_pusd=minimum_capital,
                        competition=competition,
                        market_data_at=observed_at,
                        economics_at=observed_at,
                        end_at=item.end_at,
                        event_group=item.event_group,
                    )
                except (httpx.HTTPError, PublicMarketDataError, ValueError):
                    return None

        scored = [
            item for item in await asyncio.gather(*(score(item) for item in shortlist)) if item
        ]
        scored_by_condition = {item.condition_id: item for item in scored}
        pinned_scored = tuple(
            candidate
            for condition_id in pinned_condition_ids
            if (candidate := scored_by_condition.get(condition_id)) is not None
        )
        pinned_scored_ids = {item.condition_id for item in pinned_scored}
        ranked_scored = sorted(
            scored,
            key=lambda item: (item.expected_daily_pusd, item.condition_id),
            reverse=True,
        )
        top = (
            *pinned_scored,
            *(item for item in ranked_scored if item.condition_id not in pinned_scored_ids),
        )[:20]
        completed_at = datetime.now(UTC)
        return FrozenCandidateSnapshot(
            snapshot_id=f"public-{completed_at.strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:8]}",
            generated_at=completed_at,
            candidates=tuple(top),
        )

    async def _list_sampling_markets(self, now: datetime) -> list[_RawCandidate]:
        cursor: str | None = None
        seen: set[str] = set()
        items: list[_RawCandidate] = []
        for _ in range(self._max_pages):
            params = {} if cursor is None else {"next_cursor": cursor}
            response = await self._client.get(f"{self._base_url}/sampling-markets", params=params)
            payload = _decode(response)
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise PublicMarketDataError("sampling-markets response shape changed")
            for raw in payload["data"]:
                candidate = self._raw_candidate(raw, now)
                if candidate is not None:
                    items.append(candidate)
            next_cursor = payload.get("next_cursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == "LTE=":
                break
            if next_cursor in seen:
                break
            seen.add(next_cursor)
            cursor = next_cursor
        return items

    @staticmethod
    def _raw_candidate(raw: Any, now: datetime) -> _RawCandidate | None:
        if not isinstance(raw, dict):
            return None
        tokens = raw.get("tokens")
        if not isinstance(tokens, list) or len(tokens) != 2:
            return None
        try:
            condition_id = str(raw.get("condition_id") or "").strip()
            token_ids = tuple(str(token.get("token_id") or "").strip() for token in tokens)
            token_prices = tuple(_decimal(token.get("price")) for token in tokens)
            rewards = raw.get("rewards") or {}
            rates = rewards.get("rates") or []
            reward_daily = sum(
                (_decimal(rate.get("rewards_daily_rate"), default=Decimal("0")) for rate in rates),
                Decimal("0"),
            )
            end_at = _parse_time(raw.get("end_date_iso"))
            game_start = raw.get("game_start_time")
            live_sports = bool(game_start and _parse_time(game_start) <= now < end_at)
            if (
                not condition_id
                or any(not token_id for token_id in token_ids)
                or token_ids[0] == token_ids[1]
                or reward_daily <= 0
            ):
                return None
            return _RawCandidate(
                condition_id=condition_id,
                question=str(raw.get("question") or condition_id)[:1000],
                token_ids=(token_ids[0], token_ids[1]),
                token_prices=(token_prices[0], token_prices[1]),
                accepting_orders=bool(raw.get("accepting_orders")),
                closed=bool(raw.get("closed")),
                neg_risk=bool(raw.get("neg_risk")),
                live_sports=live_sports,
                reward_daily=reward_daily,
                minimum_size=_decimal(rewards.get("min_size"), default=Decimal("0")),
                end_at=end_at,
                event_group=str(raw.get("event_id")) if raw.get("event_id") else None,
            )
        except (PublicMarketDataError, KeyError, TypeError, IndexError):
            return None

    async def _book(self, token_id: str) -> dict[str, Any]:
        response = await self._client.get(f"{self._base_url}/book", params={"token_id": token_id})
        payload = _decode(response)
        if not isinstance(payload, dict):
            raise PublicMarketDataError("order book response shape changed")
        return payload

    async def observe_book(
        self, token_id: str, *, now: datetime | None = None
    ) -> PublicBookSnapshot:
        received_at = (now or datetime.now(UTC)).astimezone(UTC)
        book = await self._book(token_id)
        raw_timestamp = book.get("timestamp")
        if raw_timestamp is None:
            raise PublicMarketDataError("order book timestamp missing")
        try:
            timestamp = Decimal(str(raw_timestamp))
            # CLOB snapshots currently use Unix milliseconds; accept seconds defensively.
            seconds = timestamp / 1000 if timestamp >= 10_000_000_000 else timestamp
            observed_at = datetime.fromtimestamp(float(seconds), tz=UTC)
        except (InvalidOperation, OverflowError, TypeError, ValueError) as exc:
            raise PublicMarketDataError("invalid order book timestamp") from exc
        if observed_at > received_at + timedelta(seconds=5):
            raise PublicMarketDataError("order book timestamp is in the future")
        bids = self._levels(book, "bids", reverse=True)
        asks = self._levels(book, "asks", reverse=False)
        best_bid = bids[0][0] if bids else None
        best_ask = asks[0][0] if asks else None
        generation = str(book.get("hash") or str(raw_timestamp))
        return PublicBookSnapshot(
            token_id=token_id,
            generation=generation,
            observed_at=observed_at,
            best_bid=best_bid,
            best_ask=best_ask,
            bid_quantity=sum((size for price, size in bids if price == best_bid), Decimal("0")),
            ask_quantity=sum((size for price, size in asks if price == best_ask), Decimal("0")),
        )

    @staticmethod
    def _levels(book: dict[str, Any], side: str, *, reverse: bool) -> list[tuple[Decimal, Decimal]]:
        raw = book.get(side) or []
        if not isinstance(raw, list):
            raise PublicMarketDataError("order book levels must be a list")
        levels: list[tuple[Decimal, Decimal]] = []
        for item in raw[:100]:
            if not isinstance(item, dict):
                continue
            price = _decimal(item.get("price"), default=Decimal("0"))
            size = _decimal(item.get("size"), default=Decimal("0"))
            if price > 0 and size > 0:
                levels.append((price, size))
        return sorted(levels, key=lambda item: item[0], reverse=reverse)

    @staticmethod
    def _book_notional(book: dict[str, Any]) -> Decimal:
        total = Decimal("0")
        for side in ("bids", "asks"):
            levels = book.get(side) or []
            if not isinstance(levels, list):
                raise PublicMarketDataError("order book levels must be a list")
            for level in levels[:100]:
                if not isinstance(level, dict):
                    continue
                price = _decimal(level.get("price"), default=Decimal("0"))
                size = _decimal(level.get("size"), default=Decimal("0"))
                if price > 0 and size > 0:
                    total += price * size
        return total
