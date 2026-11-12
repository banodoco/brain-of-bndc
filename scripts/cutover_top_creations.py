#!/usr/bin/env python3
"""Deliberately start top-creations after a chosen UTC instant.

Stop the top-creations scheduler before applying. Preview first; --apply writes
only the checkpoint and does not send Discord messages or modify the archive.
Discord snowflake time also excludes old messages archived after the cutover.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone

from dotenv import load_dotenv
from supabase import create_client

DISCORD_EPOCH_MS = 1420070400000


def build_cutover(guild_id, channel_id, environment, at, existing=None):
    instant = datetime.fromisoformat(at.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("cutover time must include a timezone")
    instant = instant.astimezone(timezone.utc)
    if instant.microsecond % 1000:
        raise ValueError("cutover time must have millisecond precision or less")
    delta = instant - datetime(1970, 1, 1, tzinfo=timezone.utc)
    milliseconds = ((delta.days * 86400 + delta.seconds) * 1000
                    + delta.microseconds // 1000)
    if milliseconds < DISCORD_EPOCH_MS:
        raise ValueError("cutover precedes Discord epoch")
    cutoff_id = (milliseconds - DISCORD_EPOCH_MS) << 22
    state = dict((existing or {}).get("state") or {})
    old_cutoff = state.get("cutover_message_id")
    if old_cutoff is not None and cutoff_id < int(old_cutoff):
        raise ValueError("cutover cannot be moved backwards")
    state.update({"cutover_message_id": str(cutoff_id), "cutover_at": instant.isoformat()})
    return {
        "checkpoint_key": f"live_top_creations:{guild_id}:{channel_id}",
        "environment": environment, "guild_id": guild_id, "channel_id": channel_id,
        "last_source_id": str(cutoff_id), "last_source_message_id": cutoff_id,
        "last_source_created_at": instant.isoformat(), "last_run_id": None, "state": state,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guild-id", required=True, type=int)
    parser.add_argument("--channel-id", required=True, type=int, help="destination top-gens channel ID")
    parser.add_argument("--environment", required=True, choices=("prod", "dev"))
    parser.add_argument("--at", required=True, help="cutover instant, ISO 8601 with timezone")
    parser.add_argument("--apply", action="store_true", help="write checkpoint; default is preview")
    args = parser.parse_args()
    load_dotenv()
    url, key = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set")
    client = create_client(url, key)
    checkpoint_key = f"live_top_creations:{args.guild_id}:{args.channel_id}"
    response = (client.table("live_top_creation_checkpoints").select("*")
                .eq("environment", args.environment).eq("checkpoint_key", checkpoint_key).execute())
    existing = response.data[0] if response.data else None
    row = build_cutover(args.guild_id, args.channel_id, args.environment, args.at, existing)
    print(json.dumps({"mode": "apply" if args.apply else "preview", "before": existing, "after": row}, indent=2))
    if args.apply:
        result = (client.table("live_top_creation_checkpoints")
                  .upsert(row, on_conflict="environment,checkpoint_key").execute())
        if not result.data:
            raise RuntimeError("cutover checkpoint write returned no row")


if __name__ == "__main__":
    main()
