from datetime import datetime, timedelta

import pytest

from agent_poly.persistence.memory import InMemoryRepository


@pytest.mark.asyncio
async def test_writer_lease_fences_second_writer(fixed_now: datetime) -> None:
    repository = InMemoryRepository()
    first = await repository.acquire_writer_lease(
        lease_name="runtime-writer", holder_id="one", now=fixed_now, lease_seconds=30
    )
    second = await repository.acquire_writer_lease(
        lease_name="runtime-writer", holder_id="two", now=fixed_now, lease_seconds=30
    )
    takeover = await repository.acquire_writer_lease(
        lease_name="runtime-writer",
        holder_id="two",
        now=fixed_now + timedelta(seconds=31),
        lease_seconds=30,
    )
    assert first == 1
    assert second is None
    assert takeover == 2
    assert not await repository.renew_writer_lease(
        lease_name="runtime-writer",
        holder_id="one",
        fence_token=1,
        now=fixed_now + timedelta(seconds=31),
        lease_seconds=30,
    )
