from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, DecimalException, InvalidOperation
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx

from agent_poly.domain.models import (
    REWARD_MIN_SIZE_BUFFER,
    FrozenCandidateSnapshot,
    MarketCandidate,
)
from agent_poly.domain.policy import RotationPolicyV1
from agent_poly.domain.rewards import (
    DEFAULT_COMPLETE_SET_MARGIN,
    DEFAULT_HALF_SPREAD,
    BookLevel,
    deterministic_pair_buy_prices,
    price_is_tick_aligned,
    size_qualified_reward_midpoint,
    valid_tick_size,
)

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
RESPONSE_STREAM_CHUNK_BYTES = 64 * 1024
MAX_BOOK_LEVELS = 100
MAX_MARKET_PAGES = 12
MAX_BOOK_CONCURRENCY = 8
CALIBRATION_DIVISOR = Decimal("2")
BASE_CAPITAL_PUSD = Decimal("50")
MAX_PUBLIC_DECIMAL_DIGITS = 64
MAX_PUBLIC_DECIMAL_EXPONENT = 128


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
    tick_size: Decimal | None = None
    bid_levels: tuple[BookLevel, ...] = ()
    ask_levels: tuple[BookLevel, ...] = ()


def _decimal(value: Any, *, default: Decimal | None = None) -> Decimal:
    if value is None and default is not None:
        return default
    if isinstance(value, bool):
        raise PublicMarketDataError("boolean is not a decimal in public market payload")
    if isinstance(value, float):
        value = str(value)
    try:
        result = Decimal(value)
    except (DecimalException, TypeError, ValueError) as exc:
        raise PublicMarketDataError("invalid decimal in public market payload") from exc
    if not result.is_finite():
        raise PublicMarketDataError("non-finite decimal in public market payload")
    decimal_tuple = result.as_tuple()
    exponent = decimal_tuple.exponent
    if (
        not isinstance(exponent, int)
        or len(decimal_tuple.digits) > MAX_PUBLIC_DECIMAL_DIGITS
        or abs(exponent) > MAX_PUBLIC_DECIMAL_EXPONENT
        or (result and abs(result.adjusted()) > MAX_PUBLIC_DECIMAL_EXPONENT)
    ):
        raise PublicMarketDataError("decimal magnitude exceeds public market bounds")
    return result


def _positive_reward_parameter(rewards: Any, *, field: str) -> Decimal:
    """Parse one official sampling reward parameter without inventing legacy evidence."""

    if not isinstance(rewards, dict) or field not in rewards:
        raise PublicMarketDataError(f"missing official rewards.{field}")
    value = rewards[field]
    if isinstance(value, bool):
        raise PublicMarketDataError(f"invalid official rewards.{field}")
    result = _decimal(value)
    if result <= 0:
        raise PublicMarketDataError(f"official rewards.{field} must be positive")
    return result


def _normalized_reward_max_spread(rewards: Any) -> Decimal:
    """Normalize the official cent/percentage-point value to a price-distance fraction."""

    if not isinstance(rewards, dict):
        raise PublicMarketDataError("missing official rewards.max_spread")
    fields = [field for field in ("max_spread", "maxSpread") if field in rewards]
    if not fields:
        raise PublicMarketDataError("missing official rewards.max_spread")
    raw_values = tuple(_positive_reward_parameter(rewards, field=field) for field in fields)
    if len(set(raw_values)) != 1:
        raise PublicMarketDataError("conflicting official reward max spread fields")
    # Polymarket defines v as max spread from midpoint in cents. This conversion is unconditional:
    # 3 means 0.03 and 0.2 means 0.002; values <= 1 are not already-normalized heuristically.
    normalized = raw_values[0] / Decimal("100")
    if normalized > 1:
        raise PublicMarketDataError("official reward max spread exceeds one price unit")
    return normalized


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


def _decode(payload: bytes | bytearray) -> Any:
    try:
        return json.loads(payload, parse_float=Decimal, parse_int=Decimal)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise PublicMarketDataError("invalid JSON in public market response") from exc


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
    reward_max_spread: Decimal
    end_at: datetime
    event_group: str | None

    def __post_init__(self) -> None:
        if not Decimal("0") < self.reward_max_spread <= Decimal("1"):
            raise ValueError("normalized reward max spread must be in (0, 1]")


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
        if not 1 <= max_pages <= MAX_MARKET_PAGES:
            raise ValueError(f"max_pages must be between 1 and {MAX_MARKET_PAGES}")
        if not 1 <= book_concurrency <= MAX_BOOK_CONCURRENCY:
            raise ValueError(f"book_concurrency must be between 1 and {MAX_BOOK_CONCURRENCY}")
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

    async def _get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
    ) -> Any:
        """Read one public response through a hard decoded-body byte boundary.

        ``AsyncClient.get`` buffers the complete body before returning, so checking
        ``response.content`` afterwards cannot protect the process from an oversized upstream
        response. Keep the response streaming, reject an invalid/oversized declared length before
        reading, and enforce the same limit again while consuming chunked or decoded content.
        """

        async with self._client.stream(
            "GET",
            f"{self._base_url}{path}",
            params=params,
            # Bound the decoded body without first materializing a compressed response. A server
            # that ignores this request header is rejected below before any body bytes are read.
            headers={"Accept-Encoding": "identity"},
        ) as response:
            content_encoding = response.headers.get("content-encoding")
            if content_encoding is not None and content_encoding.strip().lower() != "identity":
                raise PublicMarketDataError("compressed public market response is not accepted")
            raw_content_length = response.headers.get("content-length")
            declared_length: int | None = None
            if raw_content_length is not None:
                normalized_length = raw_content_length.strip()
                if (
                    not normalized_length
                    or not normalized_length.isascii()
                    or not normalized_length.isdigit()
                ):
                    raise PublicMarketDataError("invalid public market Content-Length")
                declared_length = int(normalized_length)
                if declared_length > MAX_RESPONSE_BYTES:
                    raise PublicMarketDataError("public market response too large")

            response.raise_for_status()
            payload = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=RESPONSE_STREAM_CHUNK_BYTES):
                if len(payload) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise PublicMarketDataError("public market response too large")
                payload.extend(chunk)
            if declared_length is not None and len(payload) != declared_length:
                raise PublicMarketDataError("public market Content-Length mismatch")
        return _decode(payload)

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

        async def bounded_book(token_id: str) -> dict[str, Any]:
            # The configured bound applies to HTTP requests, not candidate pairs. Acquiring once
            # around a two-token gather would silently double the advertised network concurrency.
            async with semaphore:
                return await self._book(token_id)

        async def score(item: _RawCandidate) -> MarketCandidate | None:
            try:
                books = await asyncio.gather(
                    *(bounded_book(token_id) for token_id in item.token_ids)
                )
                book_levels = tuple(
                    (
                        self._levels(book, "bids", reverse=True),
                        self._levels(book, "asks", reverse=False),
                    )
                    for book in books
                )
                if any(not bids or not asks for bids, asks in book_levels):
                    return None
                tick_sizes = tuple(self._book_tick_size(book) for book in books)
                best_bids = tuple(levels[0][0] for levels, _ in book_levels)
                best_asks = tuple(levels[0][0] for _, levels in book_levels)
                token_midpoints = tuple(
                    size_qualified_reward_midpoint(
                        bids,
                        asks,
                        minimum_size=item.minimum_size,
                    )
                    for bids, asks in book_levels
                )
                if any(midpoint is None for midpoint in token_midpoints):
                    return None
                reward_midpoints = (token_midpoints[0], token_midpoints[1])
                token_best_bids = (best_bids[0], best_bids[1])
                token_best_asks = (best_asks[0], best_asks[1])
                token_tick_sizes = (tick_sizes[0], tick_sizes[1])
                minimum_capital = item.minimum_size * sum(reward_midpoints, Decimal("0"))
                if policy is not None and (
                    any(
                        not policy.min_midpoint <= midpoint <= policy.max_midpoint
                        for midpoint in reward_midpoints
                    )
                    or minimum_capital * REWARD_MIN_SIZE_BUFFER > policy.base_capital_pusd
                ):
                    return None
                if (
                    policy is not None
                    and deterministic_pair_buy_prices(
                        midpoints=reward_midpoints,
                        best_bids=token_best_bids,
                        best_asks=token_best_asks,
                        tick_sizes=token_tick_sizes,
                        max_spread=item.reward_max_spread,
                        default_half_spread=DEFAULT_HALF_SPREAD,
                        complete_set_margin=DEFAULT_COMPLETE_SET_MARGIN,
                    )
                    is None
                ):
                    return None
                competition = sum(
                    (
                        price * size
                        for sides in book_levels
                        for levels in sides
                        for price, size in levels
                    ),
                    Decimal("0"),
                )
                if competition <= 0:
                    return None
                share = min(Decimal("1"), base_capital_pusd / competition)
                expected_daily = item.reward_daily * share / CALIBRATION_DIVISOR
                observed_at = datetime.now(UTC)
                return MarketCandidate(
                    condition_id=item.condition_id,
                    question=item.question,
                    token_ids=item.token_ids,
                    token_midpoints=reward_midpoints,
                    accepting_orders=item.accepting_orders,
                    closed=item.closed,
                    neg_risk=item.neg_risk,
                    live_sports=item.live_sports,
                    midpoint=reward_midpoints[0],
                    expected_daily_pusd=expected_daily,
                    reward_min_size=item.minimum_size,
                    reward_max_spread=item.reward_max_spread,
                    token_best_bids=token_best_bids,
                    token_best_asks=token_best_asks,
                    token_tick_sizes=token_tick_sizes,
                    minimum_capital_pusd=minimum_capital,
                    competition=competition,
                    market_data_at=observed_at,
                    economics_at=observed_at,
                    end_at=item.end_at,
                    event_group=item.event_group,
                )
            except (httpx.HTTPError, DecimalException, PublicMarketDataError, ValueError):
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
            payload = await self._get_json("/sampling-markets", params=params)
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
            rewards = raw.get("rewards")
            minimum_size = _positive_reward_parameter(rewards, field="min_size")
            reward_max_spread = _normalized_reward_max_spread(rewards)
            rates = rewards.get("rates") or []
            if not isinstance(rates, list) or any(not isinstance(rate, dict) for rate in rates):
                return None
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
                minimum_size=minimum_size,
                reward_max_spread=reward_max_spread,
                end_at=end_at,
                event_group=str(raw.get("event_id")) if raw.get("event_id") else None,
            )
        except (
            DecimalException,
            PublicMarketDataError,
            KeyError,
            TypeError,
            IndexError,
            ValueError,
        ):
            return None

    async def _book(self, token_id: str) -> dict[str, Any]:
        payload = await self._get_json("/book", params={"token_id": token_id})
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
        except (DecimalException, InvalidOperation, OverflowError, TypeError, ValueError) as exc:
            raise PublicMarketDataError("invalid order book timestamp") from exc
        if observed_at > received_at + timedelta(seconds=5):
            raise PublicMarketDataError("order book timestamp is in the future")
        bids = self._levels(book, "bids", reverse=True)
        asks = self._levels(book, "asks", reverse=False)
        tick_size = self._book_tick_size(book)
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
            tick_size=tick_size,
            bid_levels=tuple(bids),
            ask_levels=tuple(asks),
        )

    @staticmethod
    def _levels(book: dict[str, Any], side: str, *, reverse: bool) -> list[tuple[Decimal, Decimal]]:
        raw = book.get(side)
        if not isinstance(raw, list):
            raise PublicMarketDataError("order book levels must be a list")
        tick_size = PolymarketPublicClient._book_tick_size(book)
        levels: list[tuple[Decimal, Decimal]] = []
        # The response byte cap is the outer resource bound. Parse and validate the complete
        # payload before sorting and retaining the best 100 levels; pre-slicing an unordered book
        # can discard the true touch, and silently skipping malformed levels fabricates evidence.
        for item in raw:
            if not isinstance(item, dict):
                raise PublicMarketDataError("order book level must be an object")
            if "price" not in item or "size" not in item:
                raise PublicMarketDataError("order book level price and size are required")
            price = _decimal(item["price"])
            size = _decimal(item["size"])
            if not Decimal("0") < price < Decimal("1") or size <= 0:
                raise PublicMarketDataError("order book level must have valid positive price/size")
            if not price_is_tick_aligned(price, tick_size):
                raise PublicMarketDataError("order book price is not aligned to tick_size")
            levels.append((price, size))
        return sorted(levels, key=lambda item: item[0], reverse=reverse)[:MAX_BOOK_LEVELS]

    @staticmethod
    def _book_tick_size(book: dict[str, Any]) -> Decimal:
        if "tick_size" not in book or isinstance(book["tick_size"], bool):
            raise PublicMarketDataError("order book tick_size missing or invalid")
        tick_size = _decimal(book["tick_size"])
        if not valid_tick_size(tick_size):
            raise PublicMarketDataError("order book tick_size must define a finite price grid")
        return tick_size

    @staticmethod
    def _book_notional(book: dict[str, Any]) -> Decimal:
        return sum(
            (
                price * size
                for side, reverse in (("bids", True), ("asks", False))
                for price, size in PolymarketPublicClient._levels(book, side, reverse=reverse)
            ),
            Decimal("0"),
        )
