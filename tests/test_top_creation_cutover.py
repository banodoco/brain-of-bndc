import asyncio
from types import SimpleNamespace

import pytest

from scripts.cutover_top_creations import build_cutover
from src.common.storage_handler import StorageHandler


def test_cutover_preserves_dedupe_and_rejects_backwards_or_naive_time():
    existing = {"state": {"posted_duplicate_keys": ["kept"]}}
    row = build_cutover(1, 2, "prod", "2026-01-01T00:00:00Z", existing)
    assert row["state"]["posted_duplicate_keys"] == ["kept"]
    assert int(row["state"]["cutover_message_id"]) == row["last_source_message_id"]
    with pytest.raises(ValueError):
        build_cutover(1, 2, "prod", "2025-01-01T00:00:00Z", row)
    with pytest.raises(ValueError):
        build_cutover(1, 2, "prod", "2026-01-01T00:00:00")


def test_reconsideration_query_honors_cutover_even_after_cursor_reset():
    class Query:
        def __init__(self): self.filters = []
        def select(self, *args): return self
        def eq(self, *args): self.filters.append(("eq", *args)); return self
        def order(self, *args, **kwargs): return self
        def limit(self, *args): return self
        def gt(self, *args): self.filters.append(("gt", *args)); return self
        def execute(self): return SimpleNamespace(data=[])
    query = Query()
    handler = object.__new__(StorageHandler)
    handler.supabase_client = SimpleNamespace(table=lambda name: query)
    checkpoint = {"last_message_created_at": "2026-01-01T00:00:00+00:00",
                  "state": {"cutover_message_id": "100"}}
    assert asyncio.run(handler.get_top_creation_scan_page(checkpoint, 1)) == []
    assert ("gt", "message_id", 100) in query.filters
    assert ("gt", "created_at", checkpoint["last_message_created_at"]) in query.filters


def test_checkpoint_progress_retains_cutover_for_subsequent_sweeps():
    from src.features.summarising.live_top_creations import LiveTopCreations

    class DB:
        def upsert_live_top_creation_checkpoint(self, checkpoint, environment):
            return checkpoint

    service = LiveTopCreations(DB())
    row = asyncio.run(service._write_checkpoint(
        "key", 1, 2, "run", [{"message_id": 101, "created_at": "2026-01-01T00:00:01Z"}],
        set(), "skipped", skipped_count=0, prior_state={"cutover_message_id": "100"},
    ))
    assert row["state"]["cutover_message_id"] == "100"
    reset = asyncio.run(service._reset_scan_checkpoint(row, "run"))
    assert reset["state"]["cutover_message_id"] == "100"
    assert reset["last_source_message_id"] is None


def test_cutover_rejects_fractional_milliseconds():
    with pytest.raises(ValueError, match="millisecond precision"):
        build_cutover(1, 2, "prod", "2026-01-01T00:00:00.000001Z")
    first = build_cutover(1, 2, "prod", "2026-01-01T00:00:00.000Z")
    second = build_cutover(1, 2, "prod", "2026-01-01T00:00:00.001Z")
    assert second["last_source_message_id"] - first["last_source_message_id"] == 1 << 22
