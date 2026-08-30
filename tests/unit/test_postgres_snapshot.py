from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from agent_poly.domain.models import FrozenCandidateSnapshot
from agent_poly.persistence.postgres import PostgresRepository
from tests.conftest import make_candidate


def test_postgres_market_snapshot_codec_preserves_exact_frozen_payload(fixed_now) -> None:
    first = make_candidate(
        fixed_now + timedelta(seconds=1),
        condition_id="codec-first",
        expected_daily="1",
    )
    second = make_candidate(
        fixed_now + timedelta(seconds=2),
        condition_id="codec-second",
        expected_daily="9",
    )
    snapshot = FrozenCandidateSnapshot(
        snapshot_id="codec-snapshot",
        generated_at=fixed_now + timedelta(seconds=10),
        candidates=(first, second),
        current_condition_ids=(second.condition_id,),
    )
    row = {
        "snapshot_id": snapshot.snapshot_id,
        "snapshot_sha256": snapshot.sha256(),
        "snapshot": json.loads(snapshot.model_dump_json()),
        "generated_at": snapshot.generated_at,
    }

    restored = PostgresRepository._market_snapshot(row)

    assert restored == snapshot
    assert restored.sha256() == snapshot.sha256()
    assert tuple(item.condition_id for item in restored.candidates) == (
        "codec-first",
        "codec-second",
    )
    assert restored.current_condition_ids == ("codec-second",)


def test_postgres_market_snapshot_codec_rejects_sha_or_metadata_drift(fixed_now) -> None:
    snapshot = FrozenCandidateSnapshot(
        snapshot_id="codec-corrupt",
        generated_at=fixed_now,
        candidates=(make_candidate(fixed_now, condition_id="codec-corrupt-market"),),
    )
    row = {
        "snapshot_id": snapshot.snapshot_id,
        "snapshot_sha256": "0" * 64,
        "snapshot": json.loads(snapshot.model_dump_json()),
        "generated_at": snapshot.generated_at,
    }
    with pytest.raises(RuntimeError, match="MARKET_SNAPSHOT_INTEGRITY_ERROR"):
        PostgresRepository._market_snapshot(row)

    row["snapshot_sha256"] = snapshot.sha256()
    row["snapshot_id"] = "different-id"
    with pytest.raises(RuntimeError, match="MARKET_SNAPSHOT_INTEGRITY_ERROR"):
        PostgresRepository._market_snapshot(row)


def test_market_snapshot_migration_is_append_only_and_hash_bound() -> None:
    migration = (Path("migrations") / "0010_market_snapshots.sql").read_text(encoding="utf-8")
    normalized = " ".join(migration.lower().split())

    assert "create table if not exists agent_poly.market_snapshots" in normalized
    assert "snapshot_sequence bigint generated always as identity" in normalized
    assert "snapshot_sha256 ~ '^[0-9a-f]{64}$'" in normalized
    assert "before update or delete on agent_poly.market_snapshots" in normalized
    assert "market_snapshots_append_only" in normalized
