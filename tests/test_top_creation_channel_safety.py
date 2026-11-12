import asyncio
from types import SimpleNamespace

import pytest

from src.common.storage_handler import StorageHandler


class Query:
    def __init__(self, data=None, error=None):
        self.data = data
        self.error = error

    def __getattr__(self, name):
        return lambda *args, **kwargs: self

    def execute(self):
        if self.error:
            raise self.error
        return SimpleNamespace(data=self.data)


def storage_with_channels(channels):
    storage = StorageHandler.__new__(StorageHandler)
    rows = [
        {"message_id": 1, "channel_id": 10, "created_at": "2026-01-01", "attachments": [{"url": "secret.mp4"}]},
        {"message_id": 2, "channel_id": 11, "created_at": "2026-01-02", "attachments": [{"url": "safe.mp4"}]},
    ]
    storage.supabase_client = SimpleNamespace(table=lambda name: Query(rows) if name == "discord_messages" else channels)

    async def snapshots(*args, **kwargs):
        return {}

    storage.get_author_context_snapshots = snapshots
    return storage


def test_scan_turns_unknown_and_nsfw_channels_into_inert_cursor_markers():
    for channels in ([], [{"channel_id": 10, "channel_name": "private", "nsfw": True}]):
        storage = storage_with_channels(Query(channels + [{"channel_id": 11, "channel_name": "general", "nsfw": False}]))
        rows = asyncio.run(storage.get_top_creation_scan_page({"last_message_id": 0}, guild_id=1))
        assert rows[0] == {"message_id": 1, "created_at": "2026-01-01"}
        assert rows[1]["attachments"][0]["url"] == "safe.mp4"


def test_scan_channel_lookup_failure_raises_but_other_consumers_keep_legacy_behavior():
    storage = storage_with_channels(Query(error=RuntimeError("lookup failed")))
    with pytest.raises(RuntimeError, match="lookup failed"):
        asyncio.run(storage.get_top_creation_scan_page({"last_message_id": 0}, guild_id=1))
    original = [{"message_id": 1, "channel_id": 10}]
    assert asyncio.run(storage._attach_channel_context_and_filter_nsfw(original)) == original
