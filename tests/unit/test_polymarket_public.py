from __future__ import annotations

import asyncio
import inspect
import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from agent_poly.adapters.polymarket_public import (
    MAX_RESPONSE_BYTES,
    PolymarketPublicClient,
    PublicBookSnapshot,
    PublicMarketDataError,
)
from agent_poly.persistence.postgres import PostgresRepository
from tests.conftest import make_candidate


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.yielded = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            self.yielded += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _sampling_market(
    now: datetime,
    *,
    spread_field: str = "max_spread",
    spread_value: Any = Decimal("3"),
) -> dict[str, Any]:
    return {
        "condition_id": "official-reward-market",
        "question": "Will the official reward fixture remain data, not instructions?",
        "tokens": [
            {"token_id": "official-yes", "price": Decimal("0.40")},
            {"token_id": "official-no", "price": Decimal("0.60")},
        ],
        "accepting_orders": True,
        "closed": False,
        "neg_risk": False,
        "rewards": {
            "rates": [{"asset_address": "0xasset", "rewards_daily_rate": Decimal("10")}],
            "min_size": Decimal("20"),
            spread_field: spread_value,
        },
        "end_date_iso": (now + timedelta(days=7)).isoformat(),
        "event_id": "event-1",
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_pages": 0},
        {"max_pages": 13},
        {"book_concurrency": 0},
        {"book_concurrency": 9},
    ],
)
def test_public_client_rejects_scan_resource_bounds(kwargs: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="max_pages|book_concurrency"):
        PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            allow_test_host=True,
            **kwargs,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_length",
    [str(MAX_RESPONSE_BYTES + 1), "not-a-number", "-1"],
)
async def test_sampling_get_rejects_oversized_or_invalid_content_length_before_reading(
    fixed_now: datetime,
    content_length: str,
) -> None:
    stream = _ChunkStream([b'{"data":[],"next_cursor":"LTE="}'])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/sampling-markets"
        return httpx.Response(
            200,
            headers={"content-length": content_length},
            stream=stream,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            client=http,
            allow_test_host=True,
        )
        with pytest.raises(PublicMarketDataError, match="Content-Length|too large"):
            await client.scan(now=fixed_now)

    assert stream.yielded == 0
    assert stream.closed is True


@pytest.mark.asyncio
async def test_sampling_get_rejects_compressed_response_before_reading(
    fixed_now: datetime,
) -> None:
    stream = _ChunkStream([b"compressed bytes must not be buffered"])

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200,
            headers={"content-encoding": "gzip"},
            stream=stream,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            client=http,
            allow_test_host=True,
        )
        with pytest.raises(PublicMarketDataError, match="compressed"):
            await client.scan(now=fixed_now)

    assert stream.yielded == 0
    assert stream.closed is True


@pytest.mark.asyncio
async def test_book_get_rejects_oversized_chunked_response_without_content_length() -> None:
    one_mebibyte = b"x" * (1024 * 1024)
    stream = _ChunkStream([one_mebibyte] * 9)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/book"
        return httpx.Response(200, stream=stream, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            client=http,
            allow_test_host=True,
        )
        with pytest.raises(PublicMarketDataError, match="too large"):
            await client._book("bounded-token")

    assert stream.yielded == 9
    assert stream.closed is True


@pytest.mark.asyncio
async def test_book_get_accepts_valid_json_at_response_byte_limit(fixed_now: datetime) -> None:
    prefix = json.dumps(
        {
            "timestamp": str(int(fixed_now.timestamp() * 1000)),
            "hash": "boundary-generation",
            "tick_size": "0.01",
            "bids": [{"price": "0.39", "size": "20"}],
            "asks": [{"price": "0.41", "size": "20"}],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    padding_length = MAX_RESPONSE_BYTES - len(prefix)
    padding_chunk = b" " * (64 * 1024)
    chunks = [prefix, *([padding_chunk] * (padding_length // len(padding_chunk)))]
    if remainder := padding_length % len(padding_chunk):
        chunks.append(b" " * remainder)
    stream = _ChunkStream(chunks)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/book"
        return httpx.Response(
            200,
            headers={"content-length": str(MAX_RESPONSE_BYTES)},
            stream=stream,
            request=request,
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            client=http,
            allow_test_host=True,
        )
        observed = await client.observe_book("bounded-token", now=fixed_now)

    assert observed.generation == "boundary-generation"
    assert observed.best_bid == Decimal("0.39")
    assert observed.best_ask == Decimal("0.41")
    assert stream.closed is True


@pytest.mark.parametrize(
    ("spread_field", "raw_spread", "normalized"),
    [
        ("max_spread", Decimal("3"), Decimal("0.03")),
        # Values <= 1 are still official cents and must never trigger an already-normalized guess.
        ("max_spread", Decimal("0.2"), Decimal("0.002")),
        ("maxSpread", Decimal("3.5"), Decimal("0.035")),
    ],
)
def test_sampling_reward_max_spread_is_unconditionally_normalized_from_cents(
    fixed_now: datetime,
    spread_field: str,
    raw_spread: Decimal,
    normalized: Decimal,
) -> None:
    raw = PolymarketPublicClient._raw_candidate(
        _sampling_market(
            fixed_now,
            spread_field=spread_field,
            spread_value=raw_spread,
        ),
        fixed_now,
    )

    assert raw is not None
    assert raw.minimum_size == Decimal("20")
    assert raw.reward_max_spread == normalized


@pytest.mark.parametrize(
    "invalid_spread",
    [None, Decimal("0"), Decimal("-1"), Decimal("101"), "not-a-decimal", "NaN", True],
)
def test_sampling_market_without_valid_positive_reward_max_spread_fails_closed(
    fixed_now: datetime,
    invalid_spread: Any,
) -> None:
    payload = _sampling_market(fixed_now, spread_value=invalid_spread)

    assert PolymarketPublicClient._raw_candidate(payload, fixed_now) is None


def test_sampling_market_missing_or_conflicting_spread_aliases_fails_closed(
    fixed_now: datetime,
) -> None:
    missing = _sampling_market(fixed_now)
    missing["rewards"].pop("max_spread")
    assert PolymarketPublicClient._raw_candidate(missing, fixed_now) is None

    conflicting = _sampling_market(fixed_now)
    conflicting["rewards"]["maxSpread"] = Decimal("4")
    assert PolymarketPublicClient._raw_candidate(conflicting, fixed_now) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("extreme_min_size", ["1E-999999999", "1E+999999999"])
async def test_scan_drops_only_candidate_with_extreme_finite_decimal(
    fixed_now: datetime,
    extreme_min_size: str,
) -> None:
    valid = _sampling_market(fixed_now)
    valid["condition_id"] = "valid-market"
    valid["tokens"] = [
        {"token_id": "valid-yes", "price": "0.40"},
        {"token_id": "valid-no", "price": "0.60"},
    ]
    invalid = _sampling_market(fixed_now)
    invalid["condition_id"] = "extreme-market"
    invalid["tokens"] = [
        {"token_id": "extreme-yes", "price": "0.40"},
        {"token_id": "extreme-no", "price": "0.60"},
    ]
    invalid["rewards"]["min_size"] = extreme_min_size

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sampling-markets":
            return httpx.Response(
                200,
                content=json.dumps(
                    {"data": [invalid, valid], "next_cursor": "LTE="},
                    default=str,
                ).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
        if request.url.path == "/book":
            return httpx.Response(
                200,
                json={
                    "tick_size": "0.01",
                    "bids": [{"price": "0.39", "size": "100"}],
                    "asks": [{"price": "0.41", "size": "100"}],
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            client=http,
            allow_test_host=True,
        )
        snapshot = await client.scan(now=fixed_now)

    assert [candidate.condition_id for candidate in snapshot.candidates] == ["valid-market"]


@pytest.mark.asyncio
async def test_observe_book_exposes_ordered_capped_levels_with_compatible_defaults(
    fixed_now: datetime,
) -> None:
    legacy = PublicBookSnapshot(
        token_id="legacy",
        generation="legacy-generation",
        observed_at=fixed_now,
        best_bid=None,
        best_ask=None,
        bid_quantity=Decimal("0"),
        ask_quantity=Decimal("0"),
    )
    assert legacy.bid_levels == ()
    assert legacy.ask_levels == ()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/book"
        return httpx.Response(
            200,
            json={
                "timestamp": str(int(fixed_now.timestamp() * 1000)),
                "hash": "ordered-generation",
                "tick_size": "0.01",
                "bids": [
                    {"price": "0.37", "size": "20"},
                    {"price": "0.39", "size": "5"},
                ],
                "asks": [
                    {"price": "0.43", "size": "20"},
                    {"price": "0.41", "size": "5"},
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            client=http,
            allow_test_host=True,
        )
        observed = await client.observe_book("token", now=fixed_now)

    assert observed.bid_levels == (
        (Decimal("0.39"), Decimal("5")),
        (Decimal("0.37"), Decimal("20")),
    )
    assert observed.ask_levels == (
        (Decimal("0.41"), Decimal("5")),
        (Decimal("0.43"), Decimal("20")),
    )
    assert observed.tick_size == Decimal("0.01")


@pytest.mark.asyncio
async def test_observe_book_rejects_timestamp_decimal_overflow(
    fixed_now: datetime,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/book"
        return httpx.Response(
            200,
            json={
                "timestamp": "1E+999999999",
                "tick_size": "0.01",
                "bids": [{"price": "0.39", "size": "20"}],
                "asks": [{"price": "0.41", "size": "20"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            client=http,
            allow_test_host=True,
        )
        with pytest.raises(PublicMarketDataError, match="timestamp"):
            await client.observe_book("token", now=fixed_now)


def test_order_book_parses_all_levels_before_best_100_cap() -> None:
    book = {
        "tick_size": "0.01",
        "bids": [
            {"price": f"0.{index:02d}", "size": "1"} for index in range(1, 51) for _ in range(2)
        ]
        + [{"price": "0.90", "size": "20"}],
    }

    levels = PolymarketPublicClient._levels(book, "bids", reverse=True)

    assert len(levels) == 100
    assert levels[0] == (Decimal("0.90"), Decimal("20"))


@pytest.mark.parametrize(
    "bad_level",
    [
        None,
        {},
        {"price": "0.40", "size": "0"},
        {"price": "1", "size": "10"},
        {"price": "0.405", "size": "10"},
        {"price": "0.40", "size": True},
    ],
)
def test_any_malformed_order_book_level_fails_closed(bad_level: Any) -> None:
    book = {
        "tick_size": "0.01",
        "bids": [{"price": "0.39", "size": "20"}, bad_level],
    }

    with pytest.raises(PublicMarketDataError, match="order book|boolean"):
        PolymarketPublicClient._levels(book, "bids", reverse=True)


@pytest.mark.asyncio
async def test_scan_propagates_official_reward_spread_into_frozen_candidate(
    fixed_now: datetime,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sampling-markets":
            payload = {
                "data": [_sampling_market(fixed_now, spread_value=Decimal("0.2"))],
                "next_cursor": "LTE=",
            }
            return httpx.Response(
                200,
                content=json.dumps(payload, default=str).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
        if request.url.path == "/book":
            return httpx.Response(
                200,
                json={
                    "tick_size": "0.01",
                    "bids": [{"price": "0.39", "size": "100"}],
                    "asks": [{"price": "0.41", "size": "100"}],
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            client=http,
            allow_test_host=True,
        )
        snapshot = await client.scan(now=fixed_now)

    assert len(snapshot.candidates) == 1
    candidate = snapshot.candidates[0]
    assert candidate.reward_min_size == Decimal("20")
    assert candidate.reward_max_spread == Decimal("0.002")
    assert candidate.token_midpoints == (Decimal("0.40"), Decimal("0.40"))
    assert candidate.midpoint == Decimal("0.40")
    assert candidate.minimum_capital_pusd == Decimal("16.00")


@pytest.mark.asyncio
async def test_scan_drops_candidate_when_a_book_lacks_a_size_qualified_side(
    fixed_now: datetime,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sampling-markets":
            return httpx.Response(
                200,
                content=json.dumps(
                    {"data": [_sampling_market(fixed_now)], "next_cursor": "LTE="},
                    default=str,
                ).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
        if request.url.path == "/book":
            return httpx.Response(
                200,
                json={
                    "tick_size": "0.01",
                    "bids": [{"price": "0.39", "size": "20"}],
                    "asks": [{"price": "0.41", "size": "19.99"}],
                },
            )
        raise AssertionError(f"unexpected path: {request.url.path}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            client=http,
            allow_test_host=True,
        )
        snapshot = await client.scan(now=fixed_now)

    assert snapshot.candidates == ()


@pytest.mark.asyncio
async def test_empty_book_drops_only_its_candidate(fixed_now: datetime) -> None:
    valid = _sampling_market(fixed_now)
    valid["condition_id"] = "valid"
    valid["tokens"] = [
        {"token_id": "valid-yes", "price": Decimal("0.40")},
        {"token_id": "valid-no", "price": Decimal("0.60")},
    ]
    empty = _sampling_market(fixed_now)
    empty["condition_id"] = "empty"
    empty["tokens"] = [
        {"token_id": "empty-yes", "price": Decimal("0.40")},
        {"token_id": "empty-no", "price": Decimal("0.60")},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sampling-markets":
            return httpx.Response(
                200,
                content=json.dumps(
                    {"data": [valid, empty], "next_cursor": "LTE="},
                    default=str,
                ).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
        token_id = request.url.params["token_id"]
        is_empty = token_id.startswith("empty-")
        return httpx.Response(
            200,
            json={
                "tick_size": "0.01",
                "bids": [] if is_empty else [{"price": "0.39", "size": "100"}],
                "asks": [] if is_empty else [{"price": "0.41", "size": "100"}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            client=http,
            allow_test_host=True,
        )
        snapshot = await client.scan(now=fixed_now)

    assert tuple(candidate.condition_id for candidate in snapshot.candidates) == ("valid",)


@pytest.mark.asyncio
async def test_scan_book_concurrency_caps_http_requests_not_candidate_pairs(
    fixed_now: datetime,
) -> None:
    markets: list[dict[str, Any]] = []
    for index in range(3):
        market = _sampling_market(fixed_now)
        market["condition_id"] = f"condition-{index}"
        market["tokens"] = [
            {"token_id": f"yes-{index}", "price": Decimal("0.40")},
            {"token_id": f"no-{index}", "price": Decimal("0.60")},
        ]
        markets.append(market)

    class CountingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.active_books = 0
            self.max_active_books = 0

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/sampling-markets":
                return httpx.Response(
                    200,
                    content=json.dumps(
                        {"data": markets, "next_cursor": "LTE="},
                        default=str,
                    ).encode("utf-8"),
                    headers={"content-type": "application/json"},
                    request=request,
                )
            if request.url.path != "/book":
                raise AssertionError(f"unexpected path: {request.url.path}")
            self.active_books += 1
            self.max_active_books = max(self.max_active_books, self.active_books)
            try:
                await asyncio.sleep(0.01)
                return httpx.Response(
                    200,
                    json={
                        "tick_size": "0.01",
                        "bids": [{"price": "0.39", "size": "100"}],
                        "asks": [{"price": "0.41", "size": "100"}],
                    },
                    request=request,
                )
            finally:
                self.active_books -= 1

    transport = CountingTransport()
    async with httpx.AsyncClient(transport=transport) as http:
        client = PolymarketPublicClient(
            base_url="https://public-fixture.invalid",
            max_pages=1,
            book_concurrency=2,
            client=http,
            allow_test_host=True,
        )
        snapshot = await client.scan(now=fixed_now)

    assert len(snapshot.candidates) == 3
    assert transport.max_active_books == 2


def test_postgres_reward_spread_contract_is_persisted_without_legacy_inference(
    fixed_now: datetime,
) -> None:
    migration = (
        Path(__file__).resolve().parents[2] / "migrations" / "0007_reward_min_size.sql"
    ).read_text(encoding="utf-8")
    normalized_sql = " ".join(migration.lower().split())
    replace_source = inspect.getsource(PostgresRepository.replace_markets)
    read_source = inspect.getsource(PostgresRepository._market)

    assert "add column if not exists reward_max_spread numeric" in normalized_sql
    assert "reward_max_spread > 0 and reward_max_spread <= 1" in normalized_sql
    assert "update agent_poly.markets" not in normalized_sql
    assert "item.reward_max_spread" in replace_source
    assert "reward_max_spread=excluded.reward_max_spread" in replace_source
    assert 'row["reward_max_spread"]' in read_source

    row = make_candidate(fixed_now).model_dump(mode="python")
    restored = PostgresRepository._market(row)
    assert restored.reward_max_spread == Decimal("0.03")

    legacy_row = dict(row)
    legacy_row.pop("reward_max_spread")
    legacy = PostgresRepository._market(legacy_row)
    assert legacy.reward_max_spread is None
