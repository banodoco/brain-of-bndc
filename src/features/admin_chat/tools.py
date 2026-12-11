"""Tool definitions and executors for admin chat.

Tools call into existing bot functionality to maintain consistency.
Following the Arnold pattern - includes a 'reply' tool that the LLM uses to respond.
"""
import os
import re
import sys
import time
import asyncio
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from uuid import uuid4
import discord
from dotenv import load_dotenv
from src.common.db_handler import WalletUpdateBlockedError
from src.features.grants.solana_client import is_valid_solana_address
from src.features.sharing.models import PublicationSourceContext, SocialPublishRequest
from src.features.sharing.live_update_social.models import RunState
from src.features.sharing.live_update_social.tools import _make_draft_handler, _make_publish_handler

load_dotenv()

logger = logging.getLogger('DiscordBot')

# Add project root to path for weekly_digest imports
project_root = Path(__file__).parent.parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# Cached Supabase client
_supabase_client = None


def _get_supabase():
    """Get or create a cached Supabase client."""
    global _supabase_client
    if _supabase_client is None:
        from supabase import create_client
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_KEY")
        _supabase_client = create_client(url, key)
    return _supabase_client


_server_config = None


def _get_server_config():
    global _server_config
    if _server_config is None:
        from src.common.server_config import ServerConfig
        _server_config = ServerConfig(_get_supabase())
    return _server_config


def _resolve_guild_id(params: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Prefer explicit tool input, then fall back to the configured default guild."""
    explicit = None
    if params:
        raw = params.get('guild_id')
        if raw not in (None, '', 0, '0'):
            try:
                explicit = int(raw)
            except (TypeError, ValueError):
                pass
    return _get_server_config().resolve_guild_id(explicit, require_write=True)


def _browse_guild_id(params: Optional[Dict[str, Any]] = None,
                     resolved_guild_id: Optional[int] = None) -> Optional[int]:
    """Resolve the guild scope for message-browse tools.

    Order: explicit `guild_id` in tool input > caller-provided resolved guild
    > None (search all guilds). Unlike `_resolve_guild_id`, never falls back to
    the configured default guild — that fallback would scope DM searches to one
    guessed server (e.g. the member's default guild) instead of the whole corpus.
    """
    if params:
        raw = params.get('guild_id')
        if raw not in (None, '', 0, '0'):
            try:
                return int(raw)
            except (TypeError, ValueError):
                pass
    return resolved_guild_id

# Tables the agent is allowed to query
QUERYABLE_TABLES = {
    'competitions', 'competition_entries', 'discord_reactions',
    'discord_messages', 'members', 'discord_channels',
    'events', 'invite_codes', 'grant_applications',
    'daily_summaries', 'channel_summary', 'shared_posts',
    'pending_intros', 'intro_votes', 'timed_mutes',
    'social_publications', 'social_channel_routes',
    'topic_editor_runs', 'topics', 'topic_sources', 'topic_aliases',
    'topic_transitions', 'editorial_observations',
    'topic_editor_checkpoints', 'topic_editor_drafts',
    'live_update_editor_runs', 'live_update_candidates',
    'live_update_decisions', 'live_update_feed_items',
    'live_update_editorial_memory', 'live_update_watchlist',
    'live_update_duplicate_state', 'live_update_checkpoints',
    'live_top_creation_runs', 'live_top_creation_posts',
    'live_top_creation_checkpoints',
}
assert 'payment_requests' not in QUERYABLE_TABLES
assert 'payment_channel_routes' not in QUERYABLE_TABLES
assert 'wallet_registry' not in QUERYABLE_TABLES


# ========== Tool Definitions (Anthropic format) ==========

TOOLS = [
    {
        "name": "reply",
        "description": "Send one or more messages back to the user. Use this to respond. Can send multiple messages if needed (e.g., for long content or separate topics).",
        "input_schema": {
            "type": "object",
            "properties": {
                "messages": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Array of messages to send to the user (sent as separate Discord messages)"
                },
                "message": {
                    "type": "string",
                    "description": "Single message to send (alternative to messages array)"
                }
            },
            "required": []
        }
    },
    {
        "name": "end_turn",
        "description": "End the current turn without sending a message. Use when you've completed actions silently or when no response is needed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Optional: brief reason for ending without reply (for logging)"
                }
            },
            "required": []
        }
    },
    {
        "name": "find_messages",
        "description": "Search and browse Discord messages. Combine any filters. Use for ALL message finding: top posts, user posts, content search, channel browsing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Text search (case-insensitive)"
                },
                "username": {
                    "type": "string",
                    "description": "Filter by user (partial match)"
                },
                "channel_id": {
                    "type": "string",
                    "description": "Filter to channel/thread"
                },
                "min_reactions": {
                    "type": "integer",
                    "description": "Min reactions (default 0)"
                },
                "has_media": {
                    "type": "boolean",
                    "description": "Only posts with attachments"
                },
                "days": {
                    "type": "integer",
                    "description": "Filter to last N days. Omit to search all time."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 20, max 100)"
                },
                "sort": {
                    "type": "string",
                    "enum": ["reactions", "unique_reactors", "date"],
                    "description": "Sort order (default: date, most recent first). reactions = most reacted. unique_reactors = most distinct reactors."
                },
                "refresh_media": {
                    "type": "boolean",
                    "description": "Get fresh media URLs for results (use for showing images/videos)"
                },
                "live": {
                    "type": "boolean",
                    "description": "Use live Discord API instead of DB (requires channel_id). Good for seeing current state including bot posts."
                }
            },
            "required": []
        }
    },
    {
        "name": "inspect_message",
        "description": "Deep look at one message: full content, reactions with emoji counts, surrounding context, replies, fresh media URLs. Use to drill into a specific post.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "Discord message ID"
                },
                "context_size": {
                    "type": "integer",
                    "description": "Number of surrounding messages to include (default 3)"
                }
            },
            "required": ["message_id"]
        }
    },
    {
        "name": "share_to_social",
        "description": "Share or schedule a Discord message to social media. Supports X/Twitter posts, replies, retweets, and quote tweets, plus YouTube posts via Zapier. Use schedule_for for queued publishing with an ISO-8601 timestamp. Use action plus target_post for X replies/retweets. reply_to_tweet remains supported as a reply-only alias and replies still default to text_only=true unless you explicitly set text_only=false. Publishing resolves the configured social route for the message channel unless you supply route_key to force a specific route. Also supports direct posting with media_urls + tweet_text, bypassing Discord message lookup. Immediate success returns provider_url/provider_ref plus legacy tweet_url/tweet_id aliases when applicable; scheduled success returns publication_id with queued status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_link": {
                    "type": "string",
                    "description": "Discord message link (e.g., https://discord.com/channels/123/456/789)"
                },
                "message_id": {
                    "type": "string",
                    "description": "Discord message ID (alternative to message_link)"
                },
                "tweet_text": {
                    "type": "string",
                    "description": "Custom tweet text (max 280 chars). If provided, this exact text is used as the tweet instead of auto-generating."
                },
                "media_urls": {
                    "type": "array",
                    "items": {
                        "type": "string"
                    },
                    "description": "Direct media URLs to post (e.g. Supabase video links). Use instead of message_link/message_id for external media. tweet_text is required when using media_urls."
                },
                "action": {
                    "type": "string",
                    "enum": ["post", "reply", "retweet", "quote"],
                    "description": "Publish action. Defaults to post. If omitted but target_post/reply_to_tweet is provided, reply is assumed. Use quote to quote-tweet a target_post."
                },
                "target_post": {
                    "type": "string",
                    "description": "Target tweet/X post ID or full URL for reply/retweet actions."
                },
                "reply_to_tweet": {
                    "type": "string",
                    "description": "Backward-compatible alias for target_post when action=reply. Accepts a Tweet ID or full tweet URL."
                },
                "text_only": {
                    "type": "boolean",
                    "description": "Skip the source message's attachments and post text only. Defaults to true for thread replies (so a follow-up doesn't reattach the same media as the parent tweet) and false otherwise. Set to false explicitly to force a reply that DOES include media."
                },
                "schedule_for": {
                    "type": "string",
                    "description": "Optional ISO-8601 timestamp for queued publishing. Stored in UTC. Example: 2026-04-09T18:30:00Z"
                },
                "platform": {
                    "type": "string",
                    "description": "Optional platform override. Supported: twitter/x and youtube."
                },
                "route_key": {
                    "type": "string",
                    "description": "Optional explicit social route override. Use a social_channel_routes.id value when you need to bypass the normal channel -> parent -> guild-default route resolution."
                }
            },
            "required": []
        }
    },
    {
        "name": "reply_to_tweet",
        "description": "Reply to an existing X/Twitter post — the intuitive way to post a follow-up in the SAME thread. Pass the target tweet as a URL or numeric ID in `tweet`, or OMIT `tweet` to reply to the most recent X post this guild published. Use this whenever the admin asks to 'follow up', 'reply to the tweet', 'post the link under it', 'continue the thread', or attach something to a post we already made. A follow-up should almost never be a new standalone tweet — prefer this over share_to_social with action=post. Note: X refuses replies to tweets that have been edited; the tool will surface that error so you can tell the admin instead of silently posting standalone.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Reply text (max 280 chars)."
                },
                "tweet": {
                    "type": "string",
                    "description": "Optional target tweet: a full URL (e.g. https://x.com/banodoco/status/123456) or a numeric Tweet ID. Omit to reply to the most recent X post this guild published."
                },
                "media_urls": {
                    "type": "array",
                    "items": {
                        "type": "string"
                    },
                    "description": "Optional media URLs to attach to the reply (e.g. Discord CDN or Supabase video links)."
                },
                "schedule_for": {
                    "type": "string",
                    "description": "Optional ISO-8601 timestamp (UTC, with Z or offset) for queued publishing. Example: 2026-04-09T18:30:00Z"
                },
                "route_key": {
                    "type": "string",
                    "description": "Optional explicit social route override (social_channel_routes.id)."
                }
            },
            "required": ["text"]
        }
    },
    {
        "name": "list_social_routes",
        "description": "List configured outbound social routes for the current guild. Use this before creating or overriding routes. Omit channel_id to include guild-default and channel-specific rows.",
        "input_schema": {
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "description": "Optional platform filter. Defaults to twitter. Supported: twitter/x and youtube."
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional Discord channel ID filter."
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Optional enabled-state filter."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows to return (default 50, max 100)."
                }
            },
            "required": []
        }
    },
    {
        "name": "create_social_route",
        "description": "Create a social route row for a guild default or a specific channel. Omit channel_id for the guild-default route. For twitter, route_config needs {\"account\": \"main\"}. For youtube, route_config can include privacy_status, default_tags, playlist_id, made_for_kids, and webhook_env_var.",
        "input_schema": {
            "type": "object",
            "properties": {
                "platform": {
                    "type": "string",
                    "description": "Platform name. Defaults to twitter. Supported: twitter/x and youtube."
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional Discord channel ID. Omit for the guild-default route."
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Whether the route is enabled. Defaults to true."
                },
                "route_config": {
                    "type": "object",
                    "description": "JSON route config payload, for example {\"account\": \"main\"} for twitter or {\"privacy_status\": \"private\", \"default_tags\": [\"ADOS\"]} for youtube."
                }
            },
            "required": []
        }
    },
    {
        "name": "update_social_route",
        "description": "Update one social route row by id. Pass channel_id as an empty string to convert it to the guild-default route.",
        "input_schema": {
            "type": "object",
            "properties": {
                "route_id": {
                    "type": "string",
                    "description": "social_channel_routes.id to update."
                },
                "platform": {
                    "type": "string",
                    "description": "Optional platform override."
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional Discord channel ID. Pass an empty string to clear to the guild-default route."
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Optional enabled-state override."
                },
                "route_config": {
                    "type": "object",
                    "description": "Optional replacement JSON route config payload."
                }
            },
            "required": ["route_id"]
        }
    },
    {
        "name": "delete_social_route",
        "description": "Delete one social route row by id.",
        "input_schema": {
            "type": "object",
            "properties": {
                "route_id": {
                    "type": "string",
                    "description": "social_channel_routes.id to delete."
                }
            },
            "required": ["route_id"]
        }
    },
    {
        "name": "list_payment_routes",
        "description": "List configured payment routes for the active guild. Use this before creating or overriding payment confirmations/notifications.",
        "input_schema": {
            "type": "object",
            "properties": {
                "producer": {
                    "type": "string",
                    "description": "Optional producer filter, for example grants."
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional Discord channel ID filter."
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Optional enabled-state filter."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows to return (default 50, max 100)."
                }
            },
            "required": []
        }
    },
    {
        "name": "create_payment_route",
        "description": "Create a payment route row for a guild default or a specific channel. route_config can direct confirmations/notifications to the source thread/forum post or to explicit channel/thread IDs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "producer": {
                    "type": "string",
                    "description": "Producer name, for example grants."
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional Discord channel ID. Omit for the guild-default route."
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Whether the route is enabled. Defaults to true."
                },
                "route_config": {
                    "type": "object",
                    "description": "JSON route config payload, for example {\"use_source_thread\": true} or explicit confirm/notify destination IDs."
                }
            },
            "required": ["producer"]
        }
    },
    {
        "name": "update_payment_route",
        "description": "Update one payment route row by id. Pass channel_id as an empty string to convert it to the guild-default route.",
        "input_schema": {
            "type": "object",
            "properties": {
                "route_id": {
                    "type": "string",
                    "description": "payment_channel_routes.id to update."
                },
                "producer": {
                    "type": "string",
                    "description": "Optional producer override."
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional Discord channel ID. Pass an empty string to clear to the guild-default route."
                },
                "enabled": {
                    "type": "boolean",
                    "description": "Optional enabled-state override."
                },
                "route_config": {
                    "type": "object",
                    "description": "Optional replacement JSON route config payload."
                }
            },
            "required": ["route_id"]
        }
    },
    {
        "name": "delete_payment_route",
        "description": "Delete one payment route row by id.",
        "input_schema": {
            "type": "object",
            "properties": {
                "route_id": {
                    "type": "string",
                    "description": "payment_channel_routes.id to delete."
                }
            },
            "required": ["route_id"]
        }
    },
    {
        "name": "list_wallets",
        "description": "List wallet registry rows for the active guild with redacted wallet addresses.",
        "input_schema": {
            "type": "object",
            "properties": {
                "chain": {
                    "type": "string",
                    "description": "Optional chain filter, for example solana."
                },
                "discord_user_id": {
                    "type": "string",
                    "description": "Optional Discord user ID filter."
                },
                "verified": {
                    "type": "boolean",
                    "description": "Optional filter for whether a wallet has been verified."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows to return (default 50, max 100)."
                }
            },
            "required": []
        }
    },
    {
        "name": "list_payments",
        "description": "List payment ledger rows for the active guild with redacted wallet addresses.",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Optional payment status filter."
                },
                "producer": {
                    "type": "string",
                    "description": "Optional producer filter, for example grants."
                },
                "recipient_discord_id": {
                    "type": "string",
                    "description": "Optional recipient Discord user ID filter."
                },
                "wallet_id": {
                    "type": "string",
                    "description": "Optional wallet_id filter."
                },
                "is_test": {
                    "type": "boolean",
                    "description": "Optional test-vs-final filter."
                },
                "route_key": {
                    "type": "string",
                    "description": "Optional route key filter."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows to return (default 50, max 100)."
                }
            },
            "required": []
        }
    },
    {
        "name": "get_payment_status",
        "description": "Get one payment row by payment_id with redacted wallet address and status details.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payment_id": {
                    "type": "string",
                    "description": "payment_requests.payment_id to inspect."
                }
            },
            "required": ["payment_id"]
        }
    },
    {
        "name": "retry_payment",
        "description": "Move one failed payment back to queued. This is blocked for submitted and manual_hold rows.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payment_id": {
                    "type": "string",
                    "description": "payment_requests.payment_id to retry."
                }
            },
            "required": ["payment_id"]
        }
    },
    {
        "name": "hold_payment",
        "description": "Force one payment into manual_hold with a reason.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payment_id": {
                    "type": "string",
                    "description": "payment_requests.payment_id to hold."
                },
                "reason": {
                    "type": "string",
                    "description": "Reason to record on the payment."
                }
            },
            "required": ["payment_id", "reason"]
        }
    },
    {
        "name": "release_payment",
        "description": "Release one manual_hold payment. Allowed targets are failed or manual_hold.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payment_id": {
                    "type": "string",
                    "description": "payment_requests.payment_id to release."
                },
                "new_status": {
                    "type": "string",
                    "enum": ["failed", "manual_hold"],
                    "description": "Target status."
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason to record."
                }
            },
            "required": ["payment_id", "new_status"]
        }
    },
    {
        "name": "cancel_payment",
        "description": "Cancel one payment if it has never entered submitted or manual_hold.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payment_id": {
                    "type": "string",
                    "description": "payment_requests.payment_id to cancel."
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason to record."
                }
            },
            "required": ["payment_id"]
        }
    },
    {
        "name": "initiate_payment",
        "description": (
            "Create an admin-triggered payment request for a Banodoco user. "
            "The flow branches on the recipient's current wallet state: a verified wallet goes "
            "straight to admin approval; an unverified wallet already on file (from a prior "
            "attempt or from the inline wallet_address below) is reused — the bot fires the test "
            "payment immediately without re-asking the recipient; no wallet on file puts the "
            "intent in awaiting_wallet and prompts the recipient in-channel. Use wallet_address "
            "when the admin gives you the address inline ('pay @X Y SOL, wallet is Z') so the "
            "whole flow happens in one tool call instead of two."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "recipient_user_id": {
                    "type": "string",
                    "description": "Discord user ID of the intended payment recipient."
                },
                "amount_sol": {
                    "type": "number",
                    "description": "SOL amount requested by the admin."
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason to store with the payment intent."
                },
                "wallet_address": {
                    "type": "string",
                    "description": (
                        "Optional Solana wallet address to register for the recipient inline. "
                        "If provided, the tool upserts the wallet (unverified) before running "
                        "the flow, so the recipient skips the awaiting_wallet step and the "
                        "test payment fires immediately. Only pass this when the admin explicitly "
                        "provides a wallet address in their command."
                    )
                }
            },
            "required": ["recipient_user_id", "amount_sol"]
        }
    },
    {
        "name": "initiate_batch_payment",
        "description": "Create 1-20 admin-triggered payment intents atomically for multiple Banodoco users.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payments": {
                    "type": "array",
                    "description": "Batch of intended recipients and SOL amounts.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "recipient_user_id": {
                                "type": "string",
                                "description": "Discord user ID of the intended payment recipient."
                            },
                            "amount_sol": {
                                "type": "number",
                                "description": "SOL amount requested by the admin."
                            },
                            "reason": {
                                "type": "string",
                                "description": "Optional reason to store with this payment intent."
                            }
                        },
                        "required": ["recipient_user_id", "amount_sol"]
                    }
                }
            },
            "required": ["payments"]
        }
    },
    {
        "name": "query_payment_state",
        "description": "Read-only payment state lookup by payment_id or by recipient user_id. Wallets are redacted.",
        "input_schema": {
            "type": "object",
            "properties": {
                "payment_id": {
                    "type": "string",
                    "description": "Optional payment_requests.payment_id to inspect."
                },
                "user_id": {
                    "type": "string",
                    "description": "Optional Discord user ID to list recent payments for."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max recent rows when querying by user_id (default 20, max 100)."
                }
            },
            "required": []
        }
    },
    {
        "name": "query_wallet_state",
        "description": "Read-only wallet_registry lookup for a Discord user with redacted wallet addresses.",
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID whose wallets should be listed."
                }
            },
            "required": ["user_id"]
        }
    },
    {
        "name": "list_recent_payments",
        "description": "Read-only list of recent payment_requests rows with redacted wallet addresses.",
        "input_schema": {
            "type": "object",
            "properties": {
                "producer": {
                    "type": "string",
                    "description": "Optional producer filter, for example admin_chat."
                },
                "user_id": {
                    "type": "string",
                    "description": "Optional recipient Discord user ID filter."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows to return (default 20, max 100)."
                }
            },
            "required": []
        }
    },
    {
        "name": "upsert_wallet_for_user",
        "description": (
            "Admin-only wallet upsert for a user. The wallet remains unverified until a test "
            "payment round-trip completes. If this user has a pending awaiting_wallet intent, "
            "this tool also advances it to the test-payment phase automatically — the bot fires "
            "the test payment and asks the recipient to confirm receipt, just as if they had "
            "posted the wallet themselves."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID whose wallet should be created or updated."
                },
                "wallet_address": {
                    "type": "string",
                    "description": "Solana wallet address to register."
                },
                "chain": {
                    "type": "string",
                    "description": "Blockchain identifier. Only solana is supported."
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason to store in wallet metadata."
                }
            },
            "required": ["user_id", "wallet_address"]
        }
    },
    {
        "name": "resolve_admin_intent",
        "description": "Admin-only cancel path for one admin payment intent. Cancels linked payments when they are still cancellable.",
        "input_schema": {
            "type": "object",
            "properties": {
                "intent_id": {
                    "type": "string",
                    "description": "admin_payment_intents.intent_id to cancel."
                },
                "note": {
                    "type": "string",
                    "description": "Optional operator note to include in the cancellation reason."
                }
            },
            "required": ["intent_id"]
        }
    },
    {
        "name": "get_active_channels",
        "description": "List channels that have been active recently, sorted by message count. Use this to find where the activity is.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "How many days back to check (default 7)"
                }
            },
            "required": []
        }
    },
    {
        "name": "get_daily_summaries",
        "description": "Get legacy bot-generated daily summaries for historical channel context. For active topic-editor state, use get_live_update_status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "description": "How many days of summaries to fetch (default 7)"
                },
                "channel_id": {
                    "type": "string",
                    "description": "Optional: filter to a specific channel"
                }
            },
            "required": []
        }
    },
    {
        "name": "get_live_update_status",
        "description": "Get active topic-editor state for live updates: recent runs, drafts including null-topic abandoned/validation-failed rows, posted/watching topics, rejections, overrides, publication/media diagnostics, and legacy rollback-only live_update_* state.",
        "input_schema": {
            "type": "object",
            "properties": {
                "hours": {
                    "type": "integer",
                    "description": "How many hours back to inspect (default 24)"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum rows per section (default 10, max 50)"
                }
            },
            "required": []
        }
    },
    {
        "name": "get_member_info",
        "description": "Get information about a Discord member including their sharing preferences and social handles.",
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID"
                },
                "username": {
                    "type": "string",
                    "description": "Discord username to search for (alternative to user_id)"
                }
            },
            "required": []
        }
    },
    {
        "name": "update_member_socials",
        "description": (
            "Set or clear a member's Twitter/Reddit handle on file. The Twitter handle is "
            "used by social picks to auto-tag the creator when drafting tweets. Pass an "
            "empty string to clear a field; omit a field to leave it unchanged. Accepts "
            "@handle, full URLs (twitter.com/x.com), or plain usernames — they'll be "
            "normalized when used."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID of the member to update"
                },
                "twitter_url": {
                    "type": "string",
                    "description": "Twitter handle (@handle, URL, or username). Empty string clears it."
                },
                "reddit_url": {
                    "type": "string",
                    "description": "Reddit handle (u/name or URL). Empty string clears it."
                }
            },
            "required": ["user_id"]
        }
    },
    {
        "name": "mute_speaker",
        "description": (
            "Remove the Speaker role from a member, or update the duration of an existing "
            "mute. Mirrors the /mute slash command. Pass an optional `duration` like "
            "'5m', '1h', '7d', '2w' for an auto-unmute; omit for a permanent mute. If the user "
            "is already muted, this updates/replaces their timed-mute record (e.g. "
            "convert a permanent mute to a 30-day mute, or extend a 7-day to 30-day). "
            "`reason` is required and is posted to the moderation log channel."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID of the member to mute"
                },
                "reason": {
                    "type": "string",
                    "description": "Required free-text reason recorded with the mute and posted to the moderation channel."
                },
                "duration": {
                    "type": "string",
                    "description": "Optional duration like '5m', '1h', '7d', '2w'. Omit for a permanent mute."
                }
            },
            "required": ["user_id", "reason"]
        }
    },
    {
        "name": "unmute_speaker",
        "description": (
            "Restore the Speaker role to a member, reversing a /mute or mute_speaker call. "
            "Mirrors the /unmute slash command. Clears any pending timed-mute record."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID of the member to unmute"
                },
                "reason": {
                    "type": "string",
                    "description": "Optional free-text reason recorded in the audit log."
                }
            },
            "required": ["user_id"]
        }
    },
    {
        "name": "grant_speaker",
        "description": (
            "Grant the Speaker role to a member directly, bypassing the intro flow. "
            "Use when the admin says 'make X a speaker', 'grant speaker to X', "
            "'approve X without intro', or wants to fix a missed intro. Works for "
            "Newbie -> Speaker, Moderated -> Speaker (clears timed mute and restores DM access), "
            "or any user without a tier role. If the user already has Speaker, returns "
            "already_speaker. Also marks any pending intro as approved so gating stops tracking them."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "string",
                    "description": "Discord user ID to grant Speaker to"
                },
                "reason": {
                    "type": "string",
                    "description": "Optional free-text reason recorded in the audit log. Defaults to 'Granted Speaker via admin chat'."
                }
            },
            "required": ["user_id"]
        }
    },
    {
        "name": "get_bot_status",
        "description": "Get the bot's current status including uptime and connections.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "search_logs",
        "description": "Search the bot's system logs. See errors, recent tool calls, feature traces. Use to check what happened, diagnose issues, or review your own recent actions.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Text to search for in log messages (e.g. 'AdminChat', 'error', 'share')"
                },
                "level": {
                    "type": "string",
                    "enum": ["ERROR", "WARNING", "INFO"],
                    "description": "Filter by log level (default: all levels)"
                },
                "hours": {
                    "type": "integer",
                    "description": "Hours back to search (default 6, max 48)"
                },
                "limit": {
                    "type": "integer",
                    "description": "Max results (default 30, max 100)"
                }
            },
            "required": []
        }
    },
    {
        "name": "send_message",
        "description": "Send a message to a Discord text channel or thread as the bot. Can optionally reply to a specific message. Forum channels cannot accept plain messages: for a forum channel pass title (which creates a new forum post with content as its first message) or use create_forum_post instead.",
        "input_schema": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Discord channel or thread ID to send to"
                },
                "content": {
                    "type": "string",
                    "description": "Message content to send"
                },
                "reply_to": {
                    "type": "string",
                    "description": "Optional: message ID to reply to"
                },
                "title": {
                    "type": "string",
                    "description": "Optional, forum channels only: title for the new forum post. Required to post into a forum channel via send_message; max 100 characters."
                }
            },
            "required": ["channel_id", "content"]
        }
    },
    {
        "name": "create_forum_post",
        "description": "Create a new post (thread) in a Discord forum channel as the bot, with content as the post's first message. Use this for forum channels such as #admin or #support — plain send_message cannot post there. Returns thread_id, the starter message_id, and jump_url.",
        "input_schema": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Discord forum channel ID to create the post in"
                },
                "title": {
                    "type": "string",
                    "description": "Post title (max 100 characters)"
                },
                "content": {
                    "type": "string",
                    "description": "First message of the forum post"
                },
                "tag_names": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional: names of existing forum tags to apply, matched case-insensitively against the forum's available tags"
                }
            },
            "required": ["channel_id", "title", "content"]
        }
    },
    {
        "name": "edit_message",
        "description": "Edit a bot message in a Discord channel. Can only edit messages sent by the bot.",
        "input_schema": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Discord channel ID"
                },
                "message_id": {
                    "type": "string",
                    "description": "Message ID to edit"
                },
                "content": {
                    "type": "string",
                    "description": "New message content"
                }
            },
            "required": ["channel_id", "message_id", "content"]
        }
    },
    {
        "name": "delete_message",
        "description": "Delete one or more messages by ID. Use find_messages(live=true) first to see messages and their IDs, then delete the ones that need removing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Discord channel ID"
                },
                "message_id": {
                    "type": "string",
                    "description": "Single message ID to delete"
                },
                "message_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of message IDs to delete (for bulk deletion)"
                }
            },
            "required": ["channel_id"]
        }
    },
    {
        "name": "log_live_update_feedback",
        "description": "Log structured feedback for a live update (topic). Use this to record a disposition (e.g., 'correction', 'approval', 'deletion-request', 'no_change') and free-text feedback for the live update that the person replying to it gave. Optionally include a one-line `verdict` summarising your ground-truth sense-check (shown in the editorial-decisions post). The topic_id, environment, admin_user_id, and replied_to_message_id are injected from context — you only need to supply feedback_text and optionally disposition/verdict.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic_id": {
                    "type": "string",
                    "description": "UUID of the live update (topic) this feedback relates to"
                },
                "feedback_text": {
                    "type": "string",
                    "description": "Free-text feedback describing what should happen to this live update"
                },
                "disposition": {
                    "type": "string",
                    "description": "Optional structured disposition: 'correction', 'approval', 'deletion-request', 'no_change', etc."
                },
                "verdict": {
                    "type": "string",
                    "description": "Optional one-line sense-check conclusion: does the feedback hold against the ground truth (source messages)? e.g. 'Feedback matches the source — edited the headline.' or 'Feedback not supported by sources; no change.'"
                }
            },
            "required": ["topic_id", "feedback_text"]
        }
    },
    {
        "name": "get_live_update_ground_truth",
        "description": "Fetch the verbatim source Discord messages a live update (topic) was built from — the GROUND TRUTH for fact-checking. Compare the posted update's claims against these messages before deciding whether to edit or delete it. The topic_id, guild_id, and environment are injected from context.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic_id": {
                    "type": "string",
                    "description": "UUID of the live update (topic) whose sources to fetch"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum source messages to return (default 30, max 50)"
                }
            },
            "required": ["topic_id"]
        }
    },
    {
        "name": "upload_file",
        "description": "Upload a file to a Discord channel. Use for sharing videos, images, or other files. The file must be accessible on the local filesystem.",
        "input_schema": {
            "type": "object",
            "properties": {
                "channel_id": {
                    "type": "string",
                    "description": "Discord channel ID"
                },
                "file_path": {
                    "type": "string",
                    "description": "Local file path to upload"
                },
                "content": {
                    "type": "string",
                    "description": "Optional message to send with the file"
                }
            },
            "required": ["channel_id", "file_path"]
        }
    },
    {
        "name": "resolve_user",
        "description": "Resolve a username to a Discord user ID (for mentions). Also returns their display name.",
        "input_schema": {
            "type": "object",
            "properties": {
                "username": {
                    "type": "string",
                    "description": "Username to look up"
                }
            },
            "required": ["username"]
        }
    },
    {
        "name": "query_table",
        "description": "Query any database table directly. Use for data that isn't covered by other tools (e.g. competition_entries, competitions, discord_reactions, social_publications, social_channel_routes, events, grant_applications). Returns up to `limit` rows matching the filters.",
        "input_schema": {
            "type": "object",
            "properties": {
                "table": {
                    "type": "string",
                    "description": "Table name (e.g. competition_entries, competitions, discord_reactions, social_publications, social_channel_routes, events, invite_codes, grant_applications, members, discord_messages, discord_channels)"
                },
                "select": {
                    "type": "string",
                    "description": "Comma-separated columns to return (default: *)"
                },
                "filters": {
                    "type": "object",
                    "description": "Equality filters as {column: value}. Use special prefixes for other operators: 'gt.', 'gte.', 'lt.', 'lte.', 'neq.', 'like.', 'ilike.' (e.g. {\"reaction_count\": \"gte.5\", \"author_id\": \"123456789\"})"
                },
                "order": {
                    "type": "string",
                    "description": "Column to order by (prefix with '-' for descending). Use a real column for the table you queried (e.g. '-reaction_count' for discord_messages)."
                },
                "limit": {
                    "type": "integer",
                    "description": "Max rows to return (default: 25, max: 100)"
                }
            },
            "required": ["table"]
        }
    },
    {
        "name": "download_media",
        "description": "Download attachments from a Discord message to the local filesystem for processing. Files are saved to /tmp/media/{message_id}/. Use before run_media_command.",
        "input_schema": {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "Discord message ID"
                },
                "channel_id": {
                    "type": "string",
                    "description": "Channel/thread ID containing the message"
                }
            },
            "required": ["message_id", "channel_id"]
        }
    },
    {
        "name": "run_media_command",
        "description": "Run a media processing command (ffmpeg, ffprobe, or python3 for PIL/Pillow). Working directory is /tmp/media/. 5 minute timeout. Use for combining images, transcoding video, generating thumbnails, image compositing with PIL, etc. For PIL: python3 -c \"from PIL import Image; ...\"",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to run. Must start with ffmpeg, ffprobe, or python3."
                }
            },
            "required": ["command"]
        }
    },
    {
        "name": "list_media_files",
        "description": "List files in the media working directory (/tmp/media/). Use to see downloaded files and processing results.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Subdirectory to list (relative to /tmp/media/). Defaults to listing all."
                }
            },
            "required": []
        }
    },
    {
        "name": "inspect_social_runs",
        "description": "Inspect recent live-update social review runs. Filterable by guild_id, terminal_status (draft, queued, published, skip, needs_review), and mode (draft, publish). Returns a summary of recent runs with their status and outcomes. Use this to audit the social review pipeline.",
        "input_schema": {
            "type": "object",
            "properties": {
                "guild_id": {
                    "type": "integer",
                    "description": "Filter by guild ID. Uses the configured default guild when omitted."
                },
                "terminal_status": {
                    "type": "string",
                    "description": "Filter by terminal status: draft, queued, published, skip, needs_review."
                },
                "mode": {
                    "type": "string",
                    "description": "Filter by mode: draft or publish."
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum runs to return (default: 20, max: 50)."
                }
            },
            "required": []
        }
    },
    {
        "name": "inspect_social_publication",
        "description": "Inspect social publications linked to a specific live_update_social run by run_id. Returns the publication records including their status, provider references, media attachment outcomes, and timestamps.",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id from a live_update_social_runs row."
                }
            },
            "required": ["run_id"]
        }
    },
    {
        "name": "develop_social_proposal",
        "description": "Convert a proposed social post idea (from propose mode) into a draft on the same run. The admin picked one of the proposals — you draft the tweet text for it, attach the media refs it needs, and this tool flips the run from 'proposed' to 'draft' so the normal review loop (approve/publish) applies. Only works when the run's terminal_status is 'proposed'. Provide the FULL draft text as the tweet; selected_media overrides the run's current media selection.",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the proposed social run to develop."
                },
                "proposal_index": {
                    "type": "integer",
                    "description": "1-based index of the proposal the admin picked (from the run's proposals list)."
                },
                "draft_text": {
                    "type": "string",
                    "description": "The full tweet draft text developed from the chosen proposal (theme + media strategy applied)."
                },
                "selected_media": {
                    "type": "array",
                    "items": {
                        "type": "object"
                    },
                    "description": "Optional media identities for the draft. If omitted, the run's existing media_decisions.selected is preserved."
                }
            },
            "required": ["run_id", "proposal_index", "draft_text"]
        }
    },
    {
        "name": "update_social_draft",
        "description": "Update the draft text for a social draft run. Resets approval state to pending — the draft MUST be re-approved after any edit. If selected_media is omitted, the existing media_decisions.selected list is preserved unchanged. Provide new_text with the full revised draft content.",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the social draft to update."
                },
                "new_text": {
                    "type": "string",
                    "description": "The full revised draft text replacing the current draft."
                },
                "selected_media": {
                    "type": "array",
                    "items": {
                        "type": "object"
                    },
                    "description": "Optional media identity list. If omitted, the existing media_decisions.selected is preserved. Provide an empty array [] to clear all selected media."
                }
            },
            "required": ["run_id", "new_text"]
        }
    },
    {
        "name": "approve_social_draft",
        "description": "Record admin approval for a social draft run. admin_approval_quote must be a verbatim phrase from the admin's DM — do NOT infer, paraphrase, or generate it. Approval and publish are ALWAYS separate turns. This tool only records approval; use publish_social_draft to post.",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the social draft to approve."
                },
                "admin_approval_quote": {
                    "type": "string",
                    "description": "Verbatim phrase from the admin's DM confirming approval. Copy exactly — do not paraphrase."
                }
            },
            "required": ["run_id", "admin_approval_quote"]
        }
    },
    {
        "name": "publish_social_draft",
        "description": "Publish an approved social draft to the configured social platform(s). ONLY works when a current-revision attested approval exists (approve_social_draft must have been called on this revision and not reset by a subsequent update_social_draft). Approval and publish are ALWAYS separate turns — never call this in the same turn as approve_social_draft.",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the approved social draft to publish."
                }
            },
            "required": ["run_id"]
        }
    },
    {
        "name": "preview_social_draft",
        "description": "Preview a social draft run's current state including draft text, media decisions, approval status, and revision number. Read-only — does not modify any state.",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the social draft to preview."
                }
            },
            "required": ["run_id"]
        }
    },
    {
        "name": "list_pending_social_drafts",
        "description": "List all pending social review runs (terminal_status='draft' OR 'proposed', approval_state not 'expired'). Use this to discover active drafts and proposals — especially as a recovery path when an admin DM reply does not resolve to a known run (orphaned reply).",
        "input_schema": {
            "type": "object",
            "properties": {
                "environment": {
                    "type": "string",
                    "description": "Optional environment filter (e.g. 'prod', 'dev'). Defaults to prod."
                }
            },
            "required": []
        }
    },
    {
        "name": "discard_social_draft",
        "description": "Discard a social draft run entirely. By default require_confirmation is true and you must pass a literal confirm token to proceed: confirm:'discard'. Set require_confirmation=false to bypass the token gate (use with caution).",
        "input_schema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "The run_id of the social draft to discard."
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason for discarding the draft."
                },
                "require_confirmation": {
                    "type": "boolean",
                    "description": "Whether to require a literal confirm token (default: true). When true, you must pass confirm:'discard'."
                }
            },
            "required": ["run_id"]
        }
    },
]

# ========== Helper Functions ==========

_VISIBLE_CHANNEL_CACHE_TTL_SECONDS = 60
_visible_channel_cache: Dict[Tuple[int, int], Tuple[float, Set[int]]] = {}

def parse_message_link(link: str) -> Optional[Dict[str, int]]:
    """Parse a Discord message link into guild_id, channel_id, message_id."""
    pattern = r'https?://(?:discord\.com|discordapp\.com)/channels/(\d+)/(\d+)/(\d+)'
    match = re.match(pattern, link)
    if match:
        return {
            'guild_id': int(match.group(1)),
            'channel_id': int(match.group(2)),
            'message_id': int(match.group(3))
        }
    return None


def _normalize_social_platform(platform: Any) -> str:
    normalized = str(platform or 'twitter').strip().lower()
    if normalized == 'x':
        return 'twitter'
    return normalized


def _social_posted_message(platform: Any, action: str, provider_url: Optional[str]) -> str:
    normalized = _normalize_social_platform(platform)
    if normalized == 'youtube':
        return f"Queued YouTube upload via Zapier: {provider_url or 'URL pending from Zapier'}"
    if action == 'reply':
        return f"Posted tweet: {provider_url} (reply in thread)"
    if action == 'retweet':
        return f"Retweeted post: {provider_url}"
    if action == 'quote':
        return f"Quote tweeted: {provider_url}"
    return f"Posted tweet: {provider_url}"


def _normalize_payment_producer(producer: Any) -> str:
    normalized = str(producer or '').strip().lower()
    if not normalized:
        raise ValueError("producer is required")
    return normalized


def _parse_optional_channel_id(raw_value: Any, *, allow_clear: bool = True) -> Optional[int]:
    if raw_value is None:
        return None
    if raw_value == '' and allow_clear:
        return None
    if raw_value == '':
        raise ValueError("channel_id cannot be empty")
    try:
        return int(str(raw_value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("channel_id must be a Discord channel ID") from exc


def _normalize_route_config(route_config: Any) -> Dict[str, Any]:
    if route_config in (None, ''):
        return {}
    if not isinstance(route_config, dict):
        raise ValueError("route_config must be a JSON object")
    return dict(route_config)


def _normalize_social_route_config(route_config: Any, *, platform: Any) -> Dict[str, Any]:
    normalized = _normalize_route_config(route_config)
    normalized_platform = _normalize_social_platform(platform)
    if normalized_platform == 'twitter':
        account = str(normalized.get('account') or '').strip()
        if not account:
            raise ValueError(
                "social twitter routes require route_config.account. "
                "If you meant payouts or payment confirmations, use create_payment_route instead."
            )
        normalized['account'] = account
    return normalized


def _resolve_db_handler_guild_id(db_handler: Any, params: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """Resolve a guild for db-handler-backed tools, with a narrow in-memory fallback for tests."""
    params = params or {}
    if params.get('guild_id') not in (None, '', 0, '0'):
        return _resolve_guild_id(params)

    server_config = getattr(db_handler, 'server_config', None)
    if server_config is not None:
        try:
            return server_config.resolve_guild_id(None, require_write=True)
        except Exception:
            pass

    for attr_name in ('payment_routes', 'wallets', 'payments'):
        rows = getattr(db_handler, attr_name, None)
        if not isinstance(rows, list):
            continue
        guild_ids = {
            int(row['guild_id'])
            for row in rows
            if isinstance(row, dict) and row.get('guild_id') is not None
        }
        if len(guild_ids) == 1:
            return next(iter(guild_ids))

    return _resolve_guild_id(params)


def _list_wallet_rows(
    db_handler: Any,
    *,
    guild_id: int,
    chain: Optional[str],
    discord_user_id: Optional[int],
    verified: Optional[bool],
    limit: int,
) -> List[Dict[str, Any]]:
    """Support both the production db handler and lightweight test doubles."""
    try:
        return db_handler.list_wallets(
            guild_id=guild_id,
            chain=chain,
            discord_user_id=discord_user_id,
            verified_only=bool(verified) if verified is not None else False,
            limit=limit,
        )
    except TypeError:
        return db_handler.list_wallets(
            guild_id=guild_id,
            chain=chain,
            discord_user_id=discord_user_id,
            verified=verified,
            limit=limit,
        )


def _redact_wallet_address(wallet_address: Any) -> Optional[str]:
    if wallet_address in (None, ''):
        return None
    wallet = str(wallet_address)
    if len(wallet) <= 10:
        return wallet
    return f"{wallet[:4]}...{wallet[-4:]}"


def _redact_payment_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "payment_id": row.get("payment_id"),
        "guild_id": row.get("guild_id"),
        "producer": row.get("producer"),
        "producer_ref": row.get("producer_ref"),
        "wallet_id": row.get("wallet_id"),
        "recipient_discord_id": row.get("recipient_discord_id"),
        "recipient_wallet": _redact_wallet_address(row.get("recipient_wallet")),
        "chain": row.get("chain"),
        "provider": row.get("provider"),
        "is_test": row.get("is_test"),
        "route_key": row.get("route_key"),
        "confirm_channel_id": row.get("confirm_channel_id"),
        "confirm_thread_id": row.get("confirm_thread_id"),
        "notify_channel_id": row.get("notify_channel_id"),
        "notify_thread_id": row.get("notify_thread_id"),
        "amount_token": row.get("amount_token"),
        "amount_usd": row.get("amount_usd"),
        "token_price_usd": row.get("token_price_usd"),
        "status": row.get("status"),
        "send_phase": row.get("send_phase"),
        "tx_signature": row.get("tx_signature"),
        "attempt_count": row.get("attempt_count"),
        "retry_after": row.get("retry_after"),
        "scheduled_at": row.get("scheduled_at"),
        "confirmed_by": row.get("confirmed_by"),
        "confirmed_by_user_id": row.get("confirmed_by_user_id"),
        "confirmed_at": row.get("confirmed_at"),
        "submitted_at": row.get("submitted_at"),
        "completed_at": row.get("completed_at"),
        "last_error": row.get("last_error"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _redact_wallet_row(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "wallet_id": row.get("wallet_id"),
        "guild_id": row.get("guild_id"),
        "discord_user_id": row.get("discord_user_id"),
        "chain": row.get("chain"),
        "wallet_address": _redact_wallet_address(row.get("wallet_address")),
        "verified_at": row.get("verified_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _pop_and_warn_wallet_override(params: Dict[str, Any], *, tool_name: str) -> Dict[str, Any]:
    trusted = dict(params or {})
    popped_wallet_address = trusted.pop('wallet_address', None)
    popped_recipient_wallet = trusted.pop('recipient_wallet', None)
    if popped_wallet_address not in (None, '') or popped_recipient_wallet not in (None, ''):
        logger.warning(
            "[AdminChat] Ignoring injected wallet fields for %s: wallet_address=%s recipient_wallet=%s",
            tool_name,
            _redact_wallet_address(popped_wallet_address),
            _redact_wallet_address(popped_recipient_wallet),
        )
    return trusted


def _get_configured_admin_user_id() -> Optional[int]:
    raw_admin_user_id = os.getenv('ADMIN_USER_ID')
    if raw_admin_user_id in (None, ''):
        return None
    try:
        return int(raw_admin_user_id)
    except (TypeError, ValueError):
        logger.error("[AdminChat] Invalid ADMIN_USER_ID value: %r", raw_admin_user_id)
        return None


def _require_injected_admin_user_id(params: Dict[str, Any]) -> tuple[Optional[int], Optional[str]]:
    configured_admin_user_id = _get_configured_admin_user_id()
    if configured_admin_user_id is None:
        return None, "ADMIN_USER_ID is not configured"

    try:
        injected_admin_user_id = int(params.get('admin_user_id'))
    except (TypeError, ValueError):
        return None, "Permission denied"

    if injected_admin_user_id != configured_admin_user_id:
        return None, "Permission denied"
    return configured_admin_user_id, None


async def _dm_admin_user(
    bot: discord.Client,
    admin_user_id: int,
    message: str,
    *,
    log_context: str,
) -> bool:
    if bot is None:
        return False
    try:
        admin_user = await bot.fetch_user(admin_user_id)
        await admin_user.send(message)
        return True
    except (discord.Forbidden, discord.HTTPException) as e:
        logger.warning("[AdminChat] Failed to DM admin for %s: %s", log_context, e)
        return False


def _force_wallet_unverified(db_handler: Any, wallet_record: Dict[str, Any], *, guild_id: int) -> Dict[str, Any]:
    if not wallet_record:
        return wallet_record
    wallet_id = wallet_record.get('wallet_id')
    if wallet_id and getattr(db_handler, 'supabase', None):
        try:
            result = (
                db_handler.supabase.table('wallet_registry')
                .update({'verified_at': None})
                .eq('wallet_id', wallet_id)
                .eq('guild_id', guild_id)
                .execute()
            )
            if result.data:
                return result.data[0]
        except Exception as e:
            logger.error(
                "[AdminChat] Error clearing verification for wallet %s in guild %s: %s",
                wallet_id,
                guild_id,
                e,
                exc_info=True,
            )
    updated_wallet = dict(wallet_record)
    updated_wallet['verified_at'] = None
    return updated_wallet


def _coerce_bool(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    raise ValueError(f"{field_name} must be true or false")


def format_message_for_llm(msg: Dict, include_link: bool = True) -> Dict:
    """Format a message dict for LLM consumption."""
    result = {
        "message_id": str(msg.get('message_id')),
        "author": msg.get('author_name', 'Unknown'),
        "content": (msg.get('content', '') or '')[:300],
        "reactions": msg.get('reaction_count', 0),
        "unique_reactors": msg.get('unique_reactor_count'),
        "has_media": bool(msg.get('attachments') or msg.get('attachment_urls')),
        "date": msg.get('created_at', '')[:10] if msg.get('created_at') else None,
        "channel_id": str(msg.get('channel_id', '')),
    }
    if msg.get('channel_name'):
        result["channel"] = msg.get('channel_name')
    if msg.get('media_urls'):
        result["media_urls"] = msg['media_urls']
    if include_link:
        link_guild_id = msg.get('guild_id') or _get_server_config().resolve_guild_id(require_write=True)
        # Route through thread_id when set so links to forum posts land on the
        # specific thread instead of the parent forum's main page.
        thread_id = msg.get('thread_id')
        route_id = thread_id if thread_id else msg.get('channel_id')
        result["link"] = f"https://discord.com/channels/{link_guild_id}/{route_id}/{msg.get('message_id')}"
    return result


def _build_summary(formatted: List[Dict], header: str, media_urls_map: Dict[str, str] = None) -> str:
    """Build a pre-formatted summary string from formatted messages.

    Uses ---SPLIT--- markers so the cog sends each entry as a separate message
    for proper media embedding.
    """
    media_urls_map = media_urls_map or {}
    SPLIT_MARKER = "\n---SPLIT---\n"

    parts = [header]

    for i, msg in enumerate(formatted, 1):
        content_preview = msg.get('content', '')[:100]
        if len(msg.get('content', '')) > 100:
            content_preview += "..."

        media_url = media_urls_map.get(msg['message_id'])
        channel_tag = f" in #{msg['channel']}" if msg.get('channel') else ""

        ur = msg.get('unique_reactors')
        react_str = f"{ur} unique reactors" if ur is not None else f"{msg['reactions']} reactions"
        entry = f"**{i}. {msg['author']}** — {react_str}{channel_tag}"
        if content_preview:
            entry += f"\n> {content_preview}"
        entry += f"\n`{msg['message_id']}`"

        if media_url:
            entry += f"\n{media_url}"

        parts.append(entry)

    return SPLIT_MARKER.join(parts)


async def _get_visible_channel_ids(bot: discord.Client, guild_id: int, user_id: int) -> Set[int]:
    """Return channel and active thread IDs the requester can view.

    Cached for 60s to avoid repeated Discord API lookups. Permission changes can
    take up to one cache window to propagate here.
    """
    cache_key = (guild_id, user_id)
    now = time.monotonic()
    cached = _visible_channel_cache.get(cache_key)
    if cached and now - cached[0] < _VISIBLE_CHANNEL_CACHE_TTL_SECONDS:
        return set(cached[1])

    if not bot:
        return set()

    guild = bot.get_guild(guild_id)
    if guild is None:
        try:
            guild = await bot.fetch_guild(guild_id)
        except Exception:
            return set()

    member = guild.get_member(user_id)
    if member is None:
        try:
            member = await guild.fetch_member(user_id)
        except Exception:
            return set()

    visible_channel_ids: Set[int] = set()
    for channel in list(guild.channels) + list(guild.threads):
        try:
            if channel.permissions_for(member).view_channel:
                visible_channel_ids.add(channel.id)
        except Exception:
            continue

    _visible_channel_cache[cache_key] = (now, visible_channel_ids)
    return set(visible_channel_ids)


# ========== Tool Executors ==========

def execute_reply(params: Dict[str, Any]) -> Dict[str, Any]:
    """Execute the reply tool - returns message(s) to send."""
    # Support both single message and array of messages
    messages = params.get('messages', [])
    single_message = params.get('message', '')

    # Handle case where messages is passed as a string instead of array
    if isinstance(messages, str):
        messages = [messages]

    if single_message and not messages:
        messages = [single_message]

    if not messages:
        return {"success": False, "error": "No message provided"}

    # Filter out empty messages
    messages = [m for m in messages if m and m.strip()]

    if not messages:
        return {"success": False, "error": "All messages were empty"}

    return {
        "success": True,
        "messages": messages  # Array of messages to send
    }


def execute_end_turn(params: Dict[str, Any]) -> Dict[str, Any]:
    """Execute the end_turn tool - ends without sending a message."""
    reason = params.get('reason', 'No reason provided')
    logger.info(f"[AdminChat] End turn: {reason}")
    return {
        "success": True,
        "end_turn": True,
        "reason": reason
    }


async def execute_find_messages(
    params: Dict[str, Any],
    bot: discord.Client = None,
    visible_channels: Optional[Set[int]] = None,
    resolved_guild_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Unified message search. Delegates DB queries to discord_tools.find_messages,
    keeping the live Discord API path and LLM formatting here."""
    from scripts.discord_tools import (
        find_messages as dt_find, resolve_user as dt_resolve_user,
        _set_active_guild_id, _channel_map,
    )
    from src.common.discord_utils import refresh_media_url

    query = params.get('query', '')
    username = params.get('username', '')
    channel_id = params.get('channel_id', '')
    min_reactions = params.get('min_reactions', 0)
    has_media = params.get('has_media', False)
    days = params.get('days')  # None = all time
    limit = min(params.get('limit', 20), 100)
    sort = params.get('sort', 'date')
    do_refresh_media = params.get('refresh_media', False)
    live = params.get('live', False)

    # Resolve username to author_id upfront (used by both paths)
    author_id = None
    resolved_username = None
    if username:
        user_data = dt_resolve_user(username)
        if not user_data:
            return {"success": False, "error": f"User '{username}' not found"}
        author_id = user_data['member_id']
        resolved_username = user_data.get('username', username)

    try:
        # Browse scope: explicit guild_id, else caller's resolved guild, else
        # search all guilds (e.g. DMs, which have no single-guild context).
        resolved_guild_id = _browse_guild_id(params, resolved_guild_id)

        # ---- Live path: use Discord API directly ----
        if live:
            if not channel_id:
                return {"success": False, "error": "channel_id is required when live=true"}
            if not bot:
                return {"success": False, "error": "Bot not available for live queries"}

            channel = bot.get_channel(int(channel_id))
            if not channel:
                channel = await bot.fetch_channel(int(channel_id))
            if visible_channels is not None and channel.id not in visible_channels:
                return {"success": False, "error": "Permission denied"}

            messages = []
            need_all = sort in ('reactions', 'unique_reactors')
            fetch_limit = limit * 3 if need_all else limit * 2
            async for msg in channel.history(limit=min(fetch_limit, 500)):
                if author_id and msg.author.id != author_id:
                    continue
                if query and query.lower() not in (msg.content or '').lower():
                    continue
                total_reactions = sum(r.count for r in msg.reactions) if msg.reactions else 0
                if min_reactions and total_reactions < min_reactions:
                    continue
                if has_media and not msg.attachments:
                    continue

                messages.append({
                    "message_id": msg.id,
                    "channel_id": int(channel_id),
                    "author_name": msg.author.display_name,
                    "content": (msg.content or '')[:400],
                    "reaction_count": total_reactions,
                    "attachments": [a.url for a in msg.attachments] if msg.attachments else [],
                    "media_urls": [a.url for a in msg.attachments] if msg.attachments else None,
                    "created_at": msg.created_at.isoformat(),
                })
                if not need_all and len(messages) >= limit:
                    break

            if sort == 'unique_reactors':
                messages.sort(key=lambda m: m.get('unique_reactor_count', 0), reverse=True)
            elif sort == 'reactions':
                messages.sort(key=lambda m: m['reaction_count'], reverse=True)
            messages = messages[:limit]

        # ---- DB path: delegate to discord_tools ----
        else:
            _set_active_guild_id(resolved_guild_id)

            # Build allowed channel list (non-NSFW + visible)
            allowed_channel_ids = None
            if channel_id:
                requested_channel_id = int(channel_id)
                if visible_channels is not None and requested_channel_id not in visible_channels:
                    return {"success": False, "error": "Permission denied"}
                # channel_id is passed directly, no need for allowed list
            else:
                cmap = _channel_map(exclude_nsfw=True)
                safe_ids = set(cmap.keys())
                if visible_channels is not None:
                    safe_ids = safe_ids & visible_channels
                if not safe_ids:
                    return {
                        "success": True, "count": 0,
                        "summary": f"No messages found matching your filters.",
                        "messages": []
                    }
                allowed_channel_ids = list(safe_ids)

            messages = dt_find(
                query=query, days=days,
                channel_id=int(channel_id) if channel_id else None,
                author_id=author_id,
                min_reactions=min_reactions, has_media=has_media,
                limit=limit, sort=sort,
                exclude_nsfw=False,  # handled above via allowed_channel_ids
                allowed_channel_ids=allowed_channel_ids,
            )

        # ---- Common output for both paths ----
        if not messages:
            desc_parts = []
            if query:
                desc_parts.append(f"matching '{query}'")
            if resolved_username:
                desc_parts.append(f"from {resolved_username}")
            if min_reactions:
                desc_parts.append(f"with {min_reactions}+ reactions")
            desc = " ".join(desc_parts) or "matching your filters"
            time_desc = f"in the last {days} days" if days else "across all time"
            return {
                "success": True,
                "count": 0,
                "summary": f"No messages found {desc} {time_desc}.",
                "messages": []
            }

        # Refresh media URLs for top results if requested
        media_urls_map = {}
        if do_refresh_media and bot:
            for msg in messages[:min(limit, 20)]:
                try:
                    ch_id = msg.get('channel_id')
                    m_id = msg.get('message_id')
                    result = await refresh_media_url(bot, ch_id, m_id, logger)
                    if result and result.get('success'):
                        urls = [att['url'] for att in result.get('attachments', []) if att.get('url')]
                        if urls:
                            media_urls_map[str(m_id)] = urls[0]
                            msg['media_urls'] = urls
                except Exception as e:
                    logger.debug(f"[AdminChat] Could not refresh media for {msg.get('message_id')}: {e}")

        formatted = [format_message_for_llm(msg) for msg in messages]

        # Build header
        hit_cap = len(formatted) >= limit
        count_str = f"{len(formatted)}+" if hit_cap else str(len(formatted))
        header_parts = [f"**Found {count_str} messages"]
        if resolved_username:
            header_parts.append(f" from {resolved_username}")
        if query:
            header_parts.append(f" matching '{query}'")
        if live:
            header_parts.append(f" in <#{channel_id}>")
        if days:
            header_parts.append(f" (last {days} days)")
        else:
            header_parts.append(" (all time)")
        header_parts.append(f", sorted by {sort}")
        if hit_cap:
            header_parts.append(f" (showing top {limit}, use limit param for more)")
        header_parts.append(":**")

        summary = _build_summary(formatted, "".join(header_parts), media_urls_map)

        return {
            "success": True,
            "count": len(formatted),
            "summary": summary,
            "messages": formatted
        }

    except Exception as e:
        logger.error(f"[AdminChat] Error in find_messages: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_inspect_message(
    params: Dict[str, Any],
    bot: discord.Client = None,
    visible_channels: Optional[Set[int]] = None,
) -> Dict[str, Any]:
    """Deep look at one message: content, reactions, context, replies, fresh media."""
    from scripts.discord_tools import context as dt_context, _set_active_guild_id
    from src.common.discord_utils import refresh_media_url
    from src.features.sharing.live_update_social.helpers import inspect_discord_message as _shared_inspect

    message_id = params.get('message_id', '')
    context_size = params.get('context_size', 3)

    if not message_id:
        return {"success": False, "error": "message_id is required"}

    try:
        # No guild fallback: inspect is by global message_id, so leave active
        # guild unset to look up across all guilds (DMs have no single-guild
        # context).
        resolved_guild_id = _browse_guild_id(params)
        _set_active_guild_id(resolved_guild_id)

        # Get message + context from DB via discord_tools
        ctx = dt_context(int(message_id), surrounding=context_size)

        if ctx.get('error'):
            return {"success": False, "error": ctx['error']}

        target = ctx.get('target', {})
        replies = ctx.get('replies', [])
        before = ctx.get('before', [])
        after = ctx.get('after', [])

        # Try to get live data from Discord API (fresh URLs + reaction detail)
        live_reactions = []
        media_urls = []
        channel_id = target.get('channel_id')
        if visible_channels is not None and channel_id not in visible_channels:
            return {"success": False, "error": "Permission denied"}

        if bot and channel_id:
            try:
                # Use the shared helper for structured live data (attachments, embeds, reactions)
                inspected = await _shared_inspect(bot, channel_id, int(message_id))
                live_reactions = inspected.get("reactions", [])
                # Combine attachments and embed-derived media for the media_urls list
                media_urls.extend(inspected.get("attachments", []))
                for emb in inspected.get("embeds_media", []):
                    media_urls.append({
                        "filename": f"embed_{emb.get('slot', 'unknown')}",
                        "url": emb.get("url", ""),
                        "content_type": None,
                    })
            except Exception as e:
                logger.debug(f"[AdminChat] Could not fetch live message {message_id}: {e}")

        # Format target
        formatted_target = format_message_for_llm(target, include_link=True)
        # Override with full content (not truncated)
        formatted_target["content"] = (target.get('content', '') or '')

        # Format replies
        formatted_replies = [
            {
                "author": r.get('author_name', 'Unknown'),
                "content": (r.get('content', '') or '')[:200],
                "message_id": str(r.get('message_id', '')),
                "reactions": r.get('reaction_count', 0),
            }
            for r in replies[:10]
        ]

        # Format surrounding context
        formatted_before = [
            {"author": m.get('author_name', 'Unknown'), "content": (m.get('content', '') or '')[:150]}
            for m in before
        ]
        formatted_after = [
            {"author": m.get('author_name', 'Unknown'), "content": (m.get('content', '') or '')[:150]}
            for m in after
        ]

        # Build summary using ---SPLIT--- so the cog sends media URLs as separate messages
        SPLIT = "\n---SPLIT---\n"
        total_reactions = sum(r['count'] for r in live_reactions) if live_reactions else target.get('reaction_count', 0)

        # First part: message info
        info_lines = [f"**Message by {formatted_target['author']}** — {total_reactions} reactions"]
        if formatted_target['content']:
            info_lines.append(f"> {formatted_target['content'][:500]}")
        else:
            info_lines.append("*(no text content)*")
        info_lines.append(formatted_target.get('link', ''))
        if live_reactions:
            reaction_str = "  ".join(f"{r['emoji']} {r['count']}" for r in live_reactions)
            info_lines.append(reaction_str)
        if formatted_replies:
            info_lines.append(f"\n**Replies** ({len(formatted_replies)})")
            for r in formatted_replies[:5]:
                reply_preview = r['content'][:100] + ("..." if len(r['content']) > 100 else "")
                info_lines.append(f"> **{r['author']}:** {reply_preview}")

        parts = ["\n".join(info_lines)]

        # Each media URL as its own split part so it embeds properly
        for m in media_urls:
            parts.append(m['url'])

        return {
            "success": True,
            "message": formatted_target,
            "reactions": live_reactions,
            "media": media_urls,
            "replies": formatted_replies,
            "reply_count": len(replies),
            "context_before": formatted_before,
            "context_after": formatted_after,
            "summary": SPLIT.join(parts),
        }

    except Exception as e:
        logger.error(f"[AdminChat] Error in inspect_message: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_share_to_social(
    bot: discord.Client,
    sharer,
    params: Dict[str, Any],
    guild_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute the share_to_social tool through the unified social publish service."""

    message_link = params.get('message_link', '')
    message_id = params.get('message_id', '')
    media_urls = params.get('media_urls') or []
    target_post_input = params.get('target_post')
    raw_reply_to_tweet = params.get('reply_to_tweet')
    raw_action = str(params.get('action', '') or '').strip().lower()
    raw_route_override = params.get('route_key')
    if raw_route_override in (None, ''):
        raw_route_override = params.get('route_override')
    target_post_id = None
    reply_to_tweet_id = None

    target_input = target_post_input if target_post_input not in (None, '') else raw_reply_to_tweet

    if target_input not in (None, ''):
        reply_value = str(target_input).strip()
        status_match = re.search(r'status/(\d+)', reply_value)
        if status_match:
            target_post_id = status_match.group(1)
        elif reply_value.isdigit():
            target_post_id = reply_value
        else:
            return {
                "success": False,
                "error": "target_post/reply_to_tweet must be a Tweet ID or a tweet URL containing status/<digits>"
            }

    if raw_action and raw_action not in {"post", "reply", "retweet", "quote"}:
        return {"success": False, "error": "action must be one of: post, reply, retweet, quote"}

    if raw_action:
        action = raw_action
    elif raw_reply_to_tweet not in (None, '') or target_post_id:
        action = 'reply'
    else:
        action = 'post'

    if action in {'reply', 'retweet', 'quote'} and not target_post_id:
        return {"success": False, "error": f"action={action} requires target_post or reply_to_tweet"}
    if action == 'post' and target_post_id:
        return {"success": False, "error": "target_post/reply_to_tweet is only valid for reply, retweet, or quote actions"}

    reply_to_tweet_id = target_post_id if action == 'reply' else None

    # Default text_only=True for thread replies so a follow-up doesn't
    # reattach the parent tweet's media. Caller can override with explicit false.
    raw_text_only = params.get('text_only')
    if raw_text_only is None:
        text_only = action == 'reply'
    else:
        text_only = bool(raw_text_only)

    platform = str(params.get('platform') or 'twitter').strip().lower()
    if platform == 'x':
        platform = 'twitter'
    if platform not in {'twitter', 'youtube'}:
        return {"success": False, "error": f"Unsupported platform: {platform}"}
    if platform == 'youtube' and action != 'post':
        return {"success": False, "error": "YouTube only supports action=post"}

    route_override = None
    if raw_route_override not in (None, ''):
        route_override = {'route_key': str(raw_route_override).strip()}

    scheduled_at = None
    raw_schedule_for = params.get('schedule_for')
    if raw_schedule_for not in (None, ''):
        schedule_value = str(raw_schedule_for).strip().replace('Z', '+00:00')
        try:
            scheduled_at = datetime.fromisoformat(schedule_value)
        except ValueError:
            return {"success": False, "error": "schedule_for must be a valid ISO-8601 timestamp"}
        if scheduled_at.tzinfo is None:
            return {"success": False, "error": "schedule_for must include a timezone offset or Z suffix"}
        scheduled_at = scheduled_at.astimezone(timezone.utc)

    tweet_text = params.get('tweet_text', '').strip() or None

    # Parse link or use direct ID
    if message_link:
        parsed = parse_message_link(message_link)
        if not parsed:
            return {"success": False, "error": "Invalid message link format"}
        channel_id = parsed['channel_id']
        message_id = parsed['message_id']
    elif message_id:
        # Need to find the channel - search in DB
        from scripts.discord_tools import get_message as dt_get_message
        msg_data = dt_get_message(int(message_id))
        if not msg_data:
            return {"success": False, "error": f"Message {message_id} not found in database"}
        channel_id = msg_data['channel_id']
        message_id = int(message_id)
    else:
        if not isinstance(media_urls, list):
            return {"success": False, "error": "media_urls must be an array of URL strings"}

        direct_media_urls = [str(url).strip() for url in media_urls if str(url).strip()]
        if action == 'retweet':
            if tweet_text:
                return {"success": False, "error": "tweet_text is not supported for retweet actions"}
            if direct_media_urls:
                return {"success": False, "error": "media_urls is not supported for retweet actions"}
        elif not tweet_text:
            return {
                "success": False,
                "error": "tweet_text is required for post or reply actions without message_link or message_id",
            }

        if guild_id is None:
            guild_id = int(os.getenv('GUILD_ID', 0)) or None
        if guild_id is None:
            return {"success": False, "error": "guild_id is required for direct social posts"}

        social_publish_service = getattr(sharer, 'social_publish_service', None)
        if social_publish_service is None:
            return {"success": False, "error": "Social publish service is not available"}

        downloaded_attachments = []
        preserve_downloads = False
        try:
            for index, url in enumerate(direct_media_urls):
                downloaded_item = await sharer._download_media_from_url(url, 'direct', index)
                if not downloaded_item or not downloaded_item.get('local_path'):
                    return {"success": False, "error": f"Failed to download media from URL: {url}"}
                downloaded_attachments.append(downloaded_item)

            request = SocialPublishRequest(
                message_id=0,
                channel_id=0,
                guild_id=guild_id,
                user_id=0,
                platform=platform,
                action=action,
                scheduled_at=scheduled_at,
                target_post_ref=target_post_id,
                route_override=route_override or {'route_key': 'direct'},
                text=tweet_text if action != 'retweet' else None,
                media_hints=downloaded_attachments,
                source_kind='admin_chat',
                duplicate_policy={'check_existing': False},
                text_only=not downloaded_attachments,
                announce_policy={'enabled': False},
                first_share_notification_policy={'enabled': False},
                legacy_shared_post_policy={'enabled': False},
                source_context=PublicationSourceContext(
                    source_kind='admin_chat',
                    metadata={
                        'user_details': {'direct_post': True},
                        'guild_id': guild_id,
                    },
                ),
            )

            if scheduled_at is not None:
                result = await social_publish_service.enqueue(request)
                if not result.success:
                    return {"success": False, "error": result.error or "Scheduling failed"}
                preserve_downloads = True
                return {
                    "success": True,
                    "message": f"Scheduled {action} for {scheduled_at.isoformat()}",
                    "tweet_url": None,
                    "tweet_id": None,
                    "publication_id": result.publication_id,
                    "status": "queued",
                    "already_shared": False,
                }

            result = await social_publish_service.publish_now(request)
            if not result.success:
                return {"success": False, "error": result.error or "Sharing failed"}

            tweet_url = getattr(result, "tweet_url", None)
            tweet_id = getattr(result, "tweet_id", None)
            provider_url = getattr(result, "provider_url", None) or tweet_url
            provider_ref = getattr(result, "provider_ref", None) or tweet_id
            publication_id = getattr(result, "publication_id", None)

            response_message = _social_posted_message(platform, action, provider_url)

            return {
                "success": True,
                "message": response_message,
                "tweet_url": tweet_url,
                "tweet_id": tweet_id,
                "provider_url": provider_url,
                "provider_ref": provider_ref,
                "publication_id": publication_id,
                "already_shared": False,
            }
        finally:
            if not preserve_downloads:
                sharer._cleanup_files([
                    att['local_path']
                    for att in downloaded_attachments
                    if att.get('local_path')
                ])

    try:
        social_publish_service = getattr(sharer, 'social_publish_service', None)
        if social_publish_service is None:
            return {"success": False, "error": "Social publish service is not available"}

        channel = bot.get_channel(channel_id)
        if channel is None:
            return {"success": False, "error": f"Could not find channel {channel_id}"}

        if isinstance(channel, discord.ForumChannel) or not hasattr(channel, 'fetch_message'):
            resolved_channel = None
            guild = getattr(channel, 'guild', None)
            if guild:
                resolved_channel = guild.get_thread(int(message_id))

            if resolved_channel is None:
                try:
                    fetched_channel = await bot.fetch_channel(int(message_id))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    fetched_channel = None

                if isinstance(fetched_channel, discord.Thread):
                    resolved_channel = fetched_channel

            if resolved_channel is None or not hasattr(resolved_channel, 'fetch_message'):
                return {"success": False, "error": f"Could not resolve thread for forum post {message_id}"}

            channel = resolved_channel

        message = await channel.fetch_message(message_id)
        if not message:
            return {"success": False, "error": f"Could not find message {message_id}"}

        guild_id = getattr(message.guild, 'id', None)
        if guild_id is None:
            return {"success": False, "error": "This message is not in a server-backed channel"}

        if action == 'retweet' and tweet_text:
            return {"success": False, "error": "tweet_text is not supported for retweet actions"}
        logger.info(
            f"[AdminChat] Triggering share for message {message_id} by user {message.author.id}" +
            (f" with custom tweet: '{tweet_text[:80]}...'" if tweet_text else "") +
            (f" with action={action}" if action else "") +
            (f" targeting tweet {target_post_id}" if target_post_id else "") +
            (f" scheduled for {scheduled_at.isoformat()}" if scheduled_at else "")
        )

        user_details = sharer.db_handler.get_member(message.author.id)
        if not user_details:
            return {"success": False, "error": f"Could not load member {message.author.id} from the database"}

        existing_publication = sharer._find_existing_publication(
            message_id=message.id,
            guild_id=guild_id,
            platform=platform,
            action=action,
            source_kind='admin_chat',
        )
        if existing_publication:
            provider_url = existing_publication.get('provider_url')
            provider_ref = existing_publication.get('provider_ref')
            return {
                "success": True,
                "message": f"Already shared: {provider_url}",
                "tweet_url": provider_url if platform == 'twitter' else None,
                "tweet_id": provider_ref if platform == 'twitter' else None,
                "provider_url": provider_url,
                "provider_ref": provider_ref,
                "publication_id": existing_publication.get('publication_id'),
                "already_shared": True,
            }

        downloaded_attachments = []
        if not text_only and action != 'retweet':
            for attachment in message.attachments:
                downloaded_item = await sharer._download_attachment(attachment)
                if downloaded_item:
                    downloaded_attachments.append(downloaded_item)

        twitter_content = None
        if action != 'retweet':
            if tweet_text:
                twitter_content = tweet_text
            else:
                twitter_content = f"Check out this post by {message.author.display_name}! {message.jump_url}"

        request = SocialPublishRequest(
            message_id=message.id,
            channel_id=channel.id,
            guild_id=guild_id,
            user_id=message.author.id,
            platform=platform,
            action=action,
            scheduled_at=scheduled_at,
            target_post_ref=target_post_id,
            route_override=route_override,
            text=twitter_content,
            media_hints=downloaded_attachments,
            source_kind='admin_chat',
            duplicate_policy={'check_existing': action == 'post'},
            text_only=text_only,
            announce_policy={
                'enabled': True,
                'author_display_name': message.author.display_name,
                'original_message_jump_url': message.jump_url,
            },
            first_share_notification_policy={'enabled': True},
            legacy_shared_post_policy={'enabled': action == 'post', 'delete_eligible_hours': 6},
            source_context=PublicationSourceContext(
                source_kind='admin_chat',
                metadata={
                    'user_details': user_details,
                    'original_content': message.content,
                    'author_display_name': message.author.display_name,
                    'original_message_jump_url': message.jump_url,
                    'guild_id': guild_id,
                },
            ),
        )

        if scheduled_at is not None:
            result = await social_publish_service.enqueue(request)
            if not result.success:
                return {"success": False, "error": result.error or "Scheduling failed"}
            return {
                "success": True,
                "message": f"Scheduled {action} for {scheduled_at.isoformat()}",
                "publication_id": result.publication_id,
                "status": "queued",
                "already_shared": False,
            }

        try:
            result = await social_publish_service.publish_now(request)
        finally:
            sharer._cleanup_files([
                att['local_path']
                for att in downloaded_attachments
                if att.get('local_path')
            ])

        if not result.success:
            return {"success": False, "error": result.error or "Sharing failed"}

        tweet_url = getattr(result, "tweet_url", None)
        tweet_id = getattr(result, "tweet_id", None)
        provider_url = getattr(result, "provider_url", None) or tweet_url
        provider_ref = getattr(result, "provider_ref", None) or tweet_id
        publication_id = getattr(result, "publication_id", None)

        if platform == 'twitter' and tweet_url:
            await sharer._announce_tweet_url(
                tweet_url,
                message.author.display_name,
                message.jump_url,
                str(message.id),
                guild_id=guild_id,
                is_reply=(action == 'reply'),
            )

        from src.features.sharing.subfeatures.notify_user import send_post_share_notification

        is_first_share = platform == 'twitter' and sharer.db_handler.mark_member_first_shared(message.author.id, guild_id=guild_id)
        if is_first_share:
            await send_post_share_notification(
                bot=bot,
                user=message.author,
                discord_message=message,
                publication_id=publication_id,
                tweet_id=tweet_id,
                tweet_url=tweet_url,
                db_handler=sharer.db_handler,
            )

        response_message = _social_posted_message(platform, action, provider_url)

        return {
            "success": True,
            "message": response_message,
            "tweet_url": tweet_url,
            "tweet_id": tweet_id,
            "provider_url": provider_url,
            "provider_ref": provider_ref,
            "publication_id": publication_id,
            "already_shared": False,
        }

    except discord.NotFound:
        return {"success": False, "error": f"Message {message_id} not found"}
    except discord.Forbidden:
        return {"success": False, "error": "Bot doesn't have permission to access that channel/message"}
    except Exception as e:
        logger.error(f"[AdminChat] Error in share_to_social: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_active_channels(
    params: Dict[str, Any],
    visible_channels: Optional[Set[int]] = None,
    resolved_guild_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Get list of active channels."""
    from scripts.discord_tools import channels as dt_channels, _set_active_guild_id

    days = params.get('days', 7)

    try:
        resolved_guild_id = _browse_guild_id(params, resolved_guild_id)
        _set_active_guild_id(resolved_guild_id)

        chs = dt_channels(days=days)

        # Apply visible_channels filter
        if visible_channels is not None:
            chs = [ch for ch in chs if ch['channel_id'] in visible_channels]

        # Format for LLM (top 20)
        formatted = [
            {
                "channel_id": str(ch['channel_id']),
                "name": ch['channel_name'],
                "messages": ch['messages']
            }
            for ch in chs[:20]
        ]

        return {
            "success": True,
            "count": len(formatted),
            "channels": formatted
        }

    except Exception as e:
        logger.error(f"[AdminChat] Error in get_active_channels: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_daily_summaries(
    params: Dict[str, Any],
    visible_channels: Optional[Set[int]] = None,
    resolved_guild_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Get daily summaries."""
    from collections import defaultdict
    from scripts.discord_tools import summaries as dt_summaries, _set_active_guild_id

    days = params.get('days', 7)
    channel_id = params.get('channel_id')

    try:
        resolved_guild_id = _browse_guild_id(params, resolved_guild_id)
        _set_active_guild_id(resolved_guild_id)

        # Permission check for specific channel
        if channel_id and visible_channels is not None:
            if int(channel_id) not in visible_channels:
                return {"success": False, "error": "Permission denied"}

        rows = dt_summaries(days=days, channel_id=int(channel_id) if channel_id else None)

        # Apply visible_channels filter
        if visible_channels is not None:
            rows = [row for row in rows if int(row['channel_id']) in visible_channels]

        by_date = defaultdict(list)
        for r in rows:
            by_date[r['date']].append(r)

        summary_lines = []
        for date in sorted(by_date.keys(), reverse=True):
            items = by_date[date]
            summary_lines.append(f"\n**{date}** ({len(items)} channels)")
            for item in items:
                s = (item.get('short_summary') or '')[:300]
                summary_lines.append(f"  [{item['channel_id']}] {s}")

        return {
            "success": True,
            "days": days,
            "summary": "\n".join(summary_lines),
            "total_summaries": len(rows)
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in get_daily_summaries: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_live_update_status(params: Dict[str, Any]) -> Dict[str, Any]:
    """Read the active topic-editor status plus legacy rollback state."""
    try:
        hours = max(1, min(int(params.get("hours", 24)), 168))
        limit = max(1, min(int(params.get("limit", 10)), 50))
    except (TypeError, ValueError):
        return {"success": False, "error": "hours and limit must be integers"}

    try:
        guild_id = _resolve_guild_id(params)
        sb = _get_supabase()
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        table_errors: Dict[str, str] = {}

        def _fetch(
            table: str,
            *,
            order_col: str = "created_at",
            since_col: Optional[str] = None,
            row_limit: Optional[int] = None,
            optional: bool = False,
        ):
            try:
                query = sb.table(table).select("*")
                if guild_id:
                    query = query.eq("guild_id", guild_id)
                if since_col:
                    query = query.gte(since_col, cutoff)
                return query.order(order_col, desc=True).limit(row_limit or limit).execute().data or []
            except Exception as exc:
                if not optional:
                    raise
                table_errors[table] = str(exc)
                logger.warning("[AdminChat] Optional live status table unavailable: %s: %s", table, exc)
                return []

        runs = _fetch("topic_editor_runs", order_col="started_at", since_col="started_at")
        topics = _fetch("topics", order_col="updated_at")
        drafts = _fetch("topic_editor_drafts", order_col="updated_at", since_col="updated_at", optional=True)
        transitions = _fetch("topic_transitions", order_col="created_at", since_col="created_at")
        observations = _fetch("editorial_observations", order_col="created_at", since_col="created_at", optional=True)
        legacy_runs = _fetch("live_update_editor_runs", order_col="created_at")
        legacy_feed_items = _fetch("live_update_feed_items", order_col="created_at")
        legacy_watchlist = _fetch("live_update_watchlist")
        legacy_duplicate_state = _fetch("live_update_duplicate_state")

        topic_counts = {
            "posted": sum(1 for topic in topics if topic.get("state") == "posted"),
            "watching": sum(1 for topic in topics if topic.get("state") == "watching"),
            "discarded": sum(1 for topic in topics if topic.get("state") == "discarded"),
        }
        recent_rejections = [row for row in transitions if str(row.get("action") or "").startswith("rejected_")]
        recent_overrides = [row for row in transitions if row.get("action") == "override"]
        publication_problems = [
            topic for topic in topics
            if topic.get("publication_status") in {"failed", "partial"}
        ]
        draft_status_counts: Dict[str, int] = {}
        for draft in drafts:
            status = str(draft.get("status") or "unknown")
            draft_status_counts[status] = draft_status_counts.get(status, 0) + 1

        def _diagnostic_codes(row: Dict[str, Any]) -> Set[str]:
            codes: Set[str] = set()
            diagnostics = row.get("publish_diagnostics") or {}
            if isinstance(diagnostics, dict):
                for code in diagnostics.get("reason_codes") or []:
                    if code:
                        codes.add(str(code))
                for failure in diagnostics.get("media_failures") or []:
                    if isinstance(failure, dict) and failure.get("reason_code"):
                        codes.add(str(failure.get("reason_code")))
                if diagnostics.get("renderer_safety_chunking_used"):
                    codes.add("renderer_safety_chunking_used")
                if diagnostics.get("legacy_direct_post_used"):
                    codes.add("legacy_direct_post_used")
            validation = row.get("validation_result") or {}
            if isinstance(validation, dict):
                if validation.get("errors"):
                    codes.add("draft_validation_failed")
                validation_text = str(validation).lower()
                if "preview" in validation_text and (
                    "stale" in validation_text
                    or "missing" in validation_text
                    or "latest_valid_preview_hash" in validation_text
                ):
                    codes.add("stale_or_missing_preview")
            publish_result = row.get("publish_result") or {}
            if isinstance(publish_result, dict):
                status = publish_result.get("status")
                if status in {"failed", "partial"}:
                    codes.add(f"publish_{status}")
            if row.get("status") == "needs_revision":
                codes.add("draft_validation_failed")
            if row.get("status") == "abandoned":
                codes.add("draft_abandoned")
            return codes

        transition_diagnostic_codes: Set[str] = set()
        for transition in transitions:
            action = str(transition.get("action") or "")
            reason = str(transition.get("reason") or "")
            extra = transition.get("extra") or transition.get("metadata") or {}
            text = f"{action} {reason} {extra}".lower()
            if "legacy_post_disabled" in text:
                transition_diagnostic_codes.add("legacy_post_disabled")
            if "legacy_direct_post_used" in text:
                transition_diagnostic_codes.add("legacy_direct_post_used")
            if isinstance(extra, dict):
                transition_diagnostic_codes.update(_diagnostic_codes(extra))

        draft_diagnostic_codes: Set[str] = set()
        for draft in drafts:
            draft_diagnostic_codes.update(_diagnostic_codes(draft))
        topic_diagnostic_codes = {
            f"publish_{topic.get('publication_status')}"
            for topic in publication_problems
            if topic.get("publication_status")
        }
        run_diagnostic_codes = set()
        if runs:
            latest_run = runs[0]
            if latest_run.get("status") == "failed":
                run_diagnostic_codes.add("run_failed")
            if (
                latest_run.get("status") != "running"
                and latest_run.get("source_message_count") is not None
                and int(latest_run.get("source_message_count") or 0) == 0
            ):
                run_diagnostic_codes.add("no_recent_source_data")
            if int(latest_run.get("failed_publish_count") or 0) > 0:
                run_diagnostic_codes.add("publish_failed")
        schema_diagnostic_codes = {
            f"missing_or_unreadable_{table}"
            for table in table_errors
        }

        diagnostic_categories = sorted(
            draft_diagnostic_codes
            | transition_diagnostic_codes
            | topic_diagnostic_codes
            | run_diagnostic_codes
            | schema_diagnostic_codes
        )

        def _preview_summary(draft: Dict[str, Any]) -> Dict[str, Any]:
            preview_units = draft.get("preview_units") or []
            if not isinstance(preview_units, list):
                preview_units = []
            media_units = [
                unit for unit in preview_units
                if isinstance(unit, dict) and unit.get("type") == "media"
            ]
            text_units = [
                unit for unit in preview_units
                if isinstance(unit, dict) and unit.get("type") == "text"
            ]
            validation = draft.get("validation_result") or {}
            errors = validation.get("errors") if isinstance(validation, dict) else None
            warnings = validation.get("warnings") if isinstance(validation, dict) else None
            return {
                "draft_id": draft.get("draft_id"),
                "run_id": draft.get("run_id"),
                "topic_id": draft.get("topic_id"),
                "status": draft.get("status"),
                "revision_number": draft.get("revision_number"),
                "revision_hash": draft.get("revision_hash"),
                "revision_attempts": draft.get("revision_attempts"),
                "latest_valid_preview_hash": draft.get("latest_valid_preview_hash"),
                "validation_error_count": len(errors or []),
                "validation_warning_count": len(warnings or []),
                "preview_unit_count": len(preview_units),
                "preview_text_unit_count": len(text_units),
                "preview_media_unit_count": len(media_units),
                "publish_result": draft.get("publish_result"),
                "publish_diagnostics": draft.get("publish_diagnostics"),
                "updated_at": draft.get("updated_at"),
                "submitted_at": draft.get("submitted_at"),
            }

        draft_summaries = [_preview_summary(draft) for draft in drafts]
        total_publish_decisions = topic_counts["posted"] + len(recent_rejections)
        override_rate = (len(recent_overrides) / total_publish_decisions) if total_publish_decisions else 0.0

        summary = "\n".join([
            (
                f"Topic-editor primary status: {len(runs)} recent runs; "
                f"{topic_counts['posted']} posted, {topic_counts['watching']} watching topics."
            ),
            (
                f"Drafts: {len(drafts)} recent rows; "
                f"{draft_status_counts.get('needs_revision', 0)} validation failures, "
                f"{draft_status_counts.get('abandoned', 0)} abandoned."
            ),
            f"Failed/partial publications: {len(publication_problems)} topics.",
            f"Diagnostics: {', '.join(diagnostic_categories) if diagnostic_categories else 'none'}.",
            f"Schema/data gaps: {', '.join(table_errors.keys()) if table_errors else 'none'}.",
            f"Recent rejections: {len(recent_rejections)}; overrides: {len(recent_overrides)}.",
            "Rollback legacy live-update state only: live_update_* rows are not the active overview system.",
        ])

        return {
            "success": True,
            "hours": hours,
            "runs": runs,
            "topics": topics,
            "drafts": drafts,
            "draft_summaries": draft_summaries,
            "transitions": transitions,
            "observations": observations,
            "topic_counts": topic_counts,
            "draft_status_counts": draft_status_counts,
            "state_counts": {
                "recent_rejections": len(recent_rejections),
                "recent_overrides": len(recent_overrides),
                "publication_problems": len(publication_problems),
                "draft_validation_failures": draft_status_counts.get("needs_revision", 0),
                "abandoned_drafts": draft_status_counts.get("abandoned", 0),
            },
            "diagnostic_categories": diagnostic_categories,
            "table_errors": table_errors,
            "override_rate": override_rate,
            "publication_problems": publication_problems,
            "summary": summary,
            "legacy_rollback_state": {
                "runs": legacy_runs,
                "feed_items": legacy_feed_items,
                "watchlist": legacy_watchlist,
                "duplicate_state": legacy_duplicate_state,
            },
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in get_live_update_status: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_member_info(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Get member information from the database."""

    user_id = params.get('user_id')
    username = params.get('username')

    if not user_id and not username:
        return {"success": False, "error": "Provide either user_id or username"}

    try:
        if user_id:
            member = db_handler.get_member(int(user_id))
        else:
            result = db_handler._run_async_in_thread(
                db_handler.storage_handler.supabase_client.table('members')
                .select('*')
                .ilike('username', f'%{username}%')
                .limit(5)
                .execute
            )
            if result.data:
                if len(result.data) > 1:
                    usernames = [m.get('username', 'unknown') for m in result.data]
                    return {"success": False, "error": f"Multiple matches: {', '.join(usernames)}. Use user_id for exact match."}
                member = result.data[0]
            else:
                member = None

        if not member:
            return {"success": False, "error": f"No member found"}

        return {
            "success": True,
            "member": {
                "id": member.get('member_id'),
                "username": member.get('username'),
                "display_name": member.get('global_name') or member.get('server_nick'),
                "include_in_updates": member.get('include_in_updates'),
                "allow_content_sharing": member.get('allow_content_sharing'),
                "first_shared_at": member.get('first_shared_at'),
                "twitter_url": member.get('twitter_url'),
                "reddit_url": member.get('reddit_url'),
            }
        }

    except Exception as e:
        logger.error(f"[AdminChat] Error in get_member_info: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_reply_to_tweet(
    bot: discord.Client,
    sharer,
    params: Dict[str, Any],
    guild_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute the reply_to_tweet tool: post a follow-up reply in the SAME thread.

    The target tweet can be given explicitly (URL or numeric ID) or omitted to
    reply to the most recent succeeded X post published by the guild. This is
    the intuitive path for admin-chat follow-ups — no need to dig up a Tweet ID.
    """
    text = str(params.get('text') or '').strip()
    if not text:
        return {"success": False, "error": "text is required for reply_to_tweet"}

    raw_tweet = params.get('tweet')
    raw_route_override = params.get('route_key')
    if raw_route_override in (None, ''):
        raw_route_override = params.get('route_override')

    media_urls = params.get('media_urls') or []
    if not isinstance(media_urls, list):
        return {"success": False, "error": "media_urls must be an array of URL strings"}
    direct_media_urls = [str(url).strip() for url in media_urls if str(url).strip()]

    # ── resolve the target tweet id ────────────────────────────────
    target_post_id = None
    if raw_tweet not in (None, ''):
        tweet_value = str(raw_tweet).strip()
        status_match = re.search(r'status/(\d+)', tweet_value)
        if status_match:
            target_post_id = status_match.group(1)
        elif tweet_value.isdigit():
            target_post_id = tweet_value
        else:
            return {
                "success": False,
                "error": "tweet must be a Tweet ID or a tweet URL containing status/<digits>",
            }
    else:
        # Default-to-last: reply to the most recent succeeded X post for the guild.
        effective_guild_id = guild_id or _resolve_guild_id(params)
        if effective_guild_id is None:
            return {"success": False, "error": "guild_id is required to resolve the most recent tweet"}
        try:
            pubs = sharer.db_handler.list_social_publications(
                guild_id=effective_guild_id,
                status='succeeded',
                platform='twitter',
                limit=1,
            )
        except Exception as e:
            logger.error("[AdminChat] reply_to_tweet: list_social_publications failed: %s", e, exc_info=True)
            return {"success": False, "error": f"Failed to look up the most recent tweet: {e}"}
        if not pubs or not pubs[0].get('provider_ref'):
            return {
                "success": False,
                "error": (
                    "No recent X post found for this guild — pass `tweet` with a "
                    "tweet URL or ID to reply to a specific post."
                ),
            }
        target_post_id = str(pubs[0]['provider_ref'])

    if guild_id is None:
        guild_id = int(os.getenv('GUILD_ID', 0)) or None
    if guild_id is None:
        return {"success": False, "error": "guild_id is required for direct social replies"}

    social_publish_service = getattr(sharer, 'social_publish_service', None)
    if social_publish_service is None:
        return {"success": False, "error": "Social publish service is not available"}

    # ── download media (same direct path as share_to_social) ────────
    downloaded_attachments = []
    preserve_downloads = False
    try:
        for index, url in enumerate(direct_media_urls):
            downloaded_item = await sharer._download_media_from_url(url, 'direct', index)
            if not downloaded_item or not downloaded_item.get('local_path'):
                return {"success": False, "error": f"Failed to download media from URL: {url}"}
            downloaded_attachments.append(downloaded_item)

        route_override = None
        if raw_route_override not in (None, ''):
            route_override = {'route_key': str(raw_route_override).strip()}
        else:
            route_override = {'route_key': 'direct'}

        scheduled_at = None
        raw_schedule_for = params.get('schedule_for')
        if raw_schedule_for not in (None, ''):
            schedule_value = str(raw_schedule_for).strip().replace('Z', '+00:00')
            try:
                scheduled_at = datetime.fromisoformat(schedule_value)
            except ValueError:
                return {"success": False, "error": "schedule_for must be a valid ISO-8601 timestamp"}
            if scheduled_at.tzinfo is None:
                return {"success": False, "error": "schedule_for must include a timezone offset or Z suffix"}
            scheduled_at = scheduled_at.astimezone(timezone.utc)

        request = SocialPublishRequest(
            message_id=0,
            channel_id=0,
            guild_id=guild_id,
            user_id=0,
            platform='twitter',
            action='reply',
            scheduled_at=scheduled_at,
            target_post_ref=target_post_id,
            route_override=route_override,
            text=text,
            media_hints=downloaded_attachments,
            source_kind='admin_chat',
            duplicate_policy={'check_existing': False},
            text_only=not downloaded_attachments,
            announce_policy={'enabled': False},
            first_share_notification_policy={'enabled': False},
            legacy_shared_post_policy={'enabled': False},
            source_context=PublicationSourceContext(
                source_kind='admin_chat',
                metadata={
                    'user_details': {'direct_post': True, 'reply_to_tweet': target_post_id},
                    'guild_id': guild_id,
                },
            ),
        )

        if scheduled_at is not None:
            result = await social_publish_service.enqueue(request)
            if not result.success:
                return {"success": False, "error": result.error or "Scheduling failed"}
            preserve_downloads = True
            return {
                "success": True,
                "message": f"Scheduled reply to tweet {target_post_id} for {scheduled_at.isoformat()}",
                "tweet_url": None,
                "tweet_id": None,
                "publication_id": result.publication_id,
                "status": "queued",
                "already_shared": False,
            }

        result = await social_publish_service.publish_now(request)
        if not result.success:
            return {"success": False, "error": result.error or "Reply failed"}

        reply_url = getattr(result, "provider_url", None) or getattr(result, "tweet_url", None)
        return {
            "success": True,
            "message": f"Replied to tweet {target_post_id}: {reply_url}",
            "tweet_url": getattr(result, "tweet_url", None),
            "tweet_id": getattr(result, "tweet_id", None),
            "provider_url": getattr(result, "provider_url", None),
            "provider_ref": getattr(result, "provider_ref", None),
            "publication_id": getattr(result, "publication_id", None),
            "already_shared": False,
        }
    finally:
        if not preserve_downloads:
            sharer._cleanup_files([
                att['local_path']
                for att in downloaded_attachments
                if att.get('local_path')
            ])


async def execute_list_social_routes(params: Dict[str, Any]) -> Dict[str, Any]:
    """List configured social routes for the active guild."""
    limit = min(int(params.get('limit', 50)), 100)
    try:
        guild_id = _resolve_guild_id(params)
        platform = _normalize_social_platform(params.get('platform'))
        channel_id = None
        if params.get('channel_id') not in (None, ''):
            channel_id = _parse_optional_channel_id(params.get('channel_id'), allow_clear=False)

        sb = _get_supabase()
        query = (
            sb.table('social_channel_routes')
            .select('*')
            .eq('guild_id', guild_id)
            .eq('platform', platform)
        )
        if channel_id is None:
            pass
        else:
            query = query.eq('channel_id', channel_id)
        if 'enabled' in params and params.get('enabled') is not None:
            query = query.eq('enabled', _coerce_bool(params.get('enabled'), 'enabled'))

        result = query.limit(limit).execute()
        return {
            "success": True,
            "count": len(result.data or []),
            "data": result.data or [],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in list_social_routes: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_create_social_route(params: Dict[str, Any]) -> Dict[str, Any]:
    """Create a social route row."""
    try:
        guild_id = _resolve_guild_id(params)
        platform = _normalize_social_platform(params.get('platform'))
        payload = {
            'guild_id': guild_id,
            'platform': platform,
            'channel_id': _parse_optional_channel_id(params.get('channel_id')),
            'enabled': _coerce_bool(params['enabled'], 'enabled') if 'enabled' in params else True,
            'route_config': _normalize_social_route_config(params.get('route_config'), platform=platform),
        }
        result = _get_supabase().table('social_channel_routes').insert(payload).execute()
        return {
            "success": True,
            "message": "Social route created",
            "route": result.data[0] if result.data else payload,
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in create_social_route: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_update_social_route(params: Dict[str, Any]) -> Dict[str, Any]:
    """Update one social route row."""
    route_id = str(params.get('route_id') or '').strip()
    if not route_id:
        return {"success": False, "error": "route_id is required"}

    try:
        guild_id = _resolve_guild_id(params)
        updates: Dict[str, Any] = {}
        platform = _normalize_social_platform(params.get('platform'))
        existing_route = None
        if 'platform' in params:
            updates['platform'] = platform
        if 'channel_id' in params:
            updates['channel_id'] = _parse_optional_channel_id(params.get('channel_id'))
        if 'enabled' in params:
            updates['enabled'] = _coerce_bool(params.get('enabled'), 'enabled')
        if 'route_config' in params:
            if 'platform' not in params:
                existing_result = (
                    _get_supabase().table('social_channel_routes')
                    .select('platform')
                    .eq('id', route_id)
                    .eq('guild_id', guild_id)
                    .limit(1)
                    .execute()
                )
                existing_route = (existing_result.data or [None])[0]
                platform = _normalize_social_platform((existing_route or {}).get('platform'))
            updates['route_config'] = _normalize_social_route_config(params.get('route_config'), platform=platform)

        if not updates:
            return {"success": False, "error": "Provide at least one field to update"}

        result = (
            _get_supabase().table('social_channel_routes')
            .update(updates)
            .eq('guild_id', guild_id)
            .eq('id', route_id)
            .execute()
        )
        if not result.data:
            return {"success": False, "error": f"Route {route_id} not found"}
        return {
            "success": True,
            "message": "Social route updated",
            "route": result.data[0],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in update_social_route: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_delete_social_route(params: Dict[str, Any]) -> Dict[str, Any]:
    """Delete one social route row."""
    route_id = str(params.get('route_id') or '').strip()
    if not route_id:
        return {"success": False, "error": "route_id is required"}

    try:
        guild_id = _resolve_guild_id(params)
        result = (
            _get_supabase().table('social_channel_routes')
            .delete()
            .eq('guild_id', guild_id)
            .eq('id', route_id)
            .execute()
        )
        if not result.data:
            return {"success": False, "error": f"Route {route_id} not found"}
        return {
            "success": True,
            "message": "Social route deleted",
            "route": result.data[0],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in delete_social_route: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_list_payment_routes(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """List configured payment routes for the active guild."""
    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        channel_id = None
        if params.get('channel_id') not in (None, ''):
            channel_id = _parse_optional_channel_id(params.get('channel_id'), allow_clear=False)
        producer = None
        if params.get('producer') not in (None, ''):
            producer = _normalize_payment_producer(params.get('producer'))
        enabled = params.get('enabled') if 'enabled' in params else None
        if enabled is not None:
            enabled = _coerce_bool(enabled, 'enabled')

        rows = db_handler.list_payment_routes(
            guild_id=guild_id,
            producer=producer,
            channel_id=channel_id,
            enabled=enabled,
            limit=min(int(params.get('limit', 50)), 100),
        )
        return {"success": True, "count": len(rows), "data": rows}
    except Exception as e:
        logger.error(f"[AdminChat] Error in list_payment_routes: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_create_payment_route(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Create a payment route row."""
    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        route = db_handler.create_payment_route(
            {
                'guild_id': guild_id,
                'producer': _normalize_payment_producer(params.get('producer')),
                'channel_id': _parse_optional_channel_id(params.get('channel_id')),
                'enabled': _coerce_bool(params['enabled'], 'enabled') if 'enabled' in params else True,
                'route_config': _normalize_route_config(params.get('route_config')),
            },
            guild_id=guild_id,
        )
        if not route:
            return {"success": False, "error": "Failed to create payment route"}
        return {"success": True, "message": "Payment route created", "route": route}
    except Exception as e:
        logger.error(f"[AdminChat] Error in create_payment_route: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_update_payment_route(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Update one payment route row."""
    route_id = str(params.get('route_id') or '').strip()
    if not route_id:
        return {"success": False, "error": "route_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        updates: Dict[str, Any] = {}
        if 'producer' in params:
            updates['producer'] = _normalize_payment_producer(params.get('producer'))
        if 'channel_id' in params:
            updates['channel_id'] = _parse_optional_channel_id(params.get('channel_id'))
        if 'enabled' in params:
            updates['enabled'] = _coerce_bool(params.get('enabled'), 'enabled')
        if 'route_config' in params:
            updates['route_config'] = _normalize_route_config(params.get('route_config'))

        if not updates:
            return {"success": False, "error": "Provide at least one field to update"}

        route = db_handler.update_payment_route(route_id, updates, guild_id=guild_id)
        if not route:
            return {"success": False, "error": f"Route {route_id} not found"}
        return {"success": True, "message": "Payment route updated", "route": route}
    except Exception as e:
        logger.error(f"[AdminChat] Error in update_payment_route: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_delete_payment_route(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Delete one payment route row."""
    route_id = str(params.get('route_id') or '').strip()
    if not route_id:
        return {"success": False, "error": "route_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        route = db_handler.delete_payment_route(route_id, guild_id=guild_id)
        if not route:
            return {"success": False, "error": f"Route {route_id} not found"}
        return {"success": True, "message": "Payment route deleted", "route": route}
    except Exception as e:
        logger.error(f"[AdminChat] Error in delete_payment_route: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_list_wallets(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """List wallet registry rows with redacted addresses."""
    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        chain = params.get('chain')
        discord_user_id = params.get('discord_user_id')
        if discord_user_id not in (None, ''):
            discord_user_id = int(discord_user_id)
        verified = params.get('verified') if 'verified' in params else None
        if verified is not None:
            verified = _coerce_bool(verified, 'verified')

        rows = _list_wallet_rows(
            db_handler,
            guild_id=guild_id,
            chain=chain,
            discord_user_id=discord_user_id,
            verified=verified,
            limit=min(int(params.get('limit', 50)), 100),
        )
        return {
            "success": True,
            "count": len(rows),
            "data": [_redact_wallet_row(row) for row in rows],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in list_wallets: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_list_payments(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """List payment ledger rows with redacted wallet addresses."""
    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        producer = None
        if params.get('producer') not in (None, ''):
            producer = _normalize_payment_producer(params.get('producer'))
        recipient_discord_id = params.get('recipient_discord_id')
        if recipient_discord_id not in (None, ''):
            recipient_discord_id = int(recipient_discord_id)
        is_test = params.get('is_test') if 'is_test' in params else None
        if is_test is not None:
            is_test = _coerce_bool(is_test, 'is_test')

        rows = db_handler.list_payment_requests(
            guild_id=guild_id,
            status=params.get('status'),
            producer=producer,
            recipient_discord_id=recipient_discord_id,
            wallet_id=params.get('wallet_id'),
            is_test=is_test,
            route_key=params.get('route_key'),
            limit=min(int(params.get('limit', 50)), 100),
        )
        return {
            "success": True,
            "count": len(rows),
            "data": [_redact_payment_row(row) for row in rows],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in list_payments: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_payment_status(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Fetch one payment row by id with redacted wallet details."""
    payment_id = str(params.get('payment_id') or '').strip()
    if not payment_id:
        return {"success": False, "error": "payment_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
        if not row:
            return {"success": False, "error": f"Payment {payment_id} not found"}
        return {"success": True, "payment": _redact_payment_row(row)}
    except Exception as e:
        logger.error(f"[AdminChat] Error in get_payment_status: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_retry_payment(bot, db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Retry one failed payment."""
    configured_admin_user_id, admin_error = _require_injected_admin_user_id(params)
    if admin_error:
        return {"success": False, "error": admin_error}

    payment_id = str(params.get('payment_id') or '').strip()
    if not payment_id:
        return {"success": False, "error": "payment_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        payment_service = getattr(bot, 'payment_service', None)
        if payment_service is None:
            return {"success": False, "error": "payment_service unavailable"}

        decision = await payment_service.reconcile_with_chain(payment_id, guild_id=guild_id)
        if decision.decision in {'reconciled_confirmed', 'reconciled_failed'}:
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            return {
                "success": True,
                "decision": decision.decision,
                "payment": _redact_payment_row(row or {"payment_id": payment_id}),
            }
        if decision.decision == 'keep_in_hold':
            db_handler.mark_payment_manual_hold(payment_id, reason=decision.reason, guild_id=guild_id)
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            return {
                "success": False,
                "error": decision.reason,
                "payment": _redact_payment_row(row or {"payment_id": payment_id}),
            }
        if decision.decision == 'not_applicable':
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            return {
                "success": False,
                "error": decision.reason,
                "payment": _redact_payment_row(row or {"payment_id": payment_id}),
            }

        source_channel_id = params.get('source_channel_id')
        admin_chat_cog = bot.get_cog('AdminChatCog') if hasattr(bot, 'get_cog') else None
        if source_channel_id and admin_chat_cog and hasattr(admin_chat_cog, '_resolve_admin_payment_provider'):
            try:
                channel = bot.get_channel(int(source_channel_id))
                if not channel:
                    channel = await bot.fetch_channel(int(source_channel_id))
                target_provider = admin_chat_cog._resolve_admin_payment_provider(channel)
                row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
                if row and target_provider and row.get('provider') != target_provider:
                    updater = getattr(db_handler, '_update_payment_request_record', None)
                    if callable(updater):
                        updater(payment_id, {'provider': target_provider}, guild_id=guild_id)
            except Exception as exc:
                logger.warning(
                    "[AdminChat] Could not repair provider before retrying payment %s: %s",
                    payment_id,
                    exc,
                )

        success = db_handler.requeue_payment(payment_id, guild_id=guild_id)
        if not success:
            return {"success": False, "error": "Payment is not in a retryable failed state"}
        row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
        return {"success": True, "payment": _redact_payment_row(row or {"payment_id": payment_id})}
    except Exception as e:
        logger.error(f"[AdminChat] Error in retry_payment: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_hold_payment(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Force one payment into manual_hold."""
    configured_admin_user_id, admin_error = _require_injected_admin_user_id(params)
    if admin_error:
        return {"success": False, "error": admin_error}

    payment_id = str(params.get('payment_id') or '').strip()
    reason = str(params.get('reason') or '').strip()
    if not payment_id or not reason:
        return {"success": False, "error": "payment_id and reason are required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        success = db_handler.mark_payment_manual_hold(payment_id, reason=reason, guild_id=guild_id)
        if not success:
            return {"success": False, "error": "Payment could not be moved to manual_hold"}
        row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
        return {"success": True, "payment": _redact_payment_row(row or {"payment_id": payment_id})}
    except Exception as e:
        logger.error(f"[AdminChat] Error in hold_payment: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_release_payment(bot, db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Release one manual_hold payment."""
    configured_admin_user_id, admin_error = _require_injected_admin_user_id(params)
    if admin_error:
        return {"success": False, "error": admin_error}

    payment_id = str(params.get('payment_id') or '').strip()
    new_status = str(params.get('new_status') or '').strip()
    if not payment_id or not new_status:
        return {"success": False, "error": "payment_id and new_status are required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        payment_service = getattr(bot, 'payment_service', None)
        if payment_service is None:
            return {"success": False, "error": "payment_service unavailable"}

        decision = await payment_service.reconcile_with_chain(payment_id, guild_id=guild_id)
        if decision.decision in {'reconciled_confirmed', 'reconciled_failed'}:
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            return {
                "success": True,
                "decision": decision.decision,
                "payment": _redact_payment_row(row or {"payment_id": payment_id}),
            }
        if decision.decision == 'keep_in_hold':
            db_handler.mark_payment_manual_hold(payment_id, reason=decision.reason, guild_id=guild_id)
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            return {
                "success": False,
                "error": decision.reason,
                "payment": _redact_payment_row(row or {"payment_id": payment_id}),
            }
        if decision.decision == 'not_applicable':
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            return {
                "success": False,
                "error": decision.reason,
                "payment": _redact_payment_row(row or {"payment_id": payment_id}),
            }

        success = db_handler.release_payment_hold(
            payment_id,
            new_status=new_status,
            guild_id=guild_id,
            reason=params.get('reason'),
        )
        if not success:
            return {"success": False, "error": "Payment could not be released from manual_hold"}
        row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
        return {"success": True, "payment": _redact_payment_row(row or {"payment_id": payment_id})}
    except Exception as e:
        logger.error(f"[AdminChat] Error in release_payment: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_cancel_payment(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Cancel one payment."""
    configured_admin_user_id, admin_error = _require_injected_admin_user_id(params)
    if admin_error:
        return {"success": False, "error": admin_error}

    payment_id = str(params.get('payment_id') or '').strip()
    if not payment_id:
        return {"success": False, "error": "payment_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        success = db_handler.cancel_payment(
            payment_id,
            guild_id=guild_id,
            reason=params.get('reason'),
        )
        if not success:
            return {"success": False, "error": "Payment could not be cancelled from its current state"}
        row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
        linked_intent = None
        if row and str(row.get('producer') or '').strip().lower() == 'admin_chat':
            finder = getattr(db_handler, 'find_admin_chat_intent_by_payment_id', None)
            updater = getattr(db_handler, 'update_admin_payment_intent', None)
            if callable(finder) and callable(updater):
                linked_intent = finder(payment_id)
                linked_status = str((linked_intent or {}).get('status') or '').strip().lower()
                if linked_intent and linked_status not in {'completed', 'failed', 'cancelled'}:
                    linked_intent = updater(
                        linked_intent['intent_id'],
                        {'status': 'cancelled'},
                        int(linked_intent['guild_id']),
                    ) or linked_intent
        response = {"success": True, "payment": _redact_payment_row(row or {"payment_id": payment_id})}
        if linked_intent:
            response["intent"] = {
                "intent_id": linked_intent.get("intent_id"),
                "status": linked_intent.get("status"),
                "recipient_user_id": linked_intent.get("recipient_user_id"),
                "final_payment_id": linked_intent.get("final_payment_id"),
                "test_payment_id": linked_intent.get("test_payment_id"),
            }
        return response
    except Exception as e:
        logger.error(f"[AdminChat] Error in cancel_payment: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_initiate_payment(bot: discord.Client, db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Create or resume one admin-triggered payment intent.

    Flow branches based on the recipient's wallet state, in this order:
      1. Verified wallet on file → verified fast path: real payment goes
         directly to admin approval (no test needed).
      2. Unverified wallet on file → reuse the existing address, skip the
         awaiting_wallet state entirely, and fire the test payment
         immediately. The recipient only needs to confirm receipt.
      3. No wallet → create the intent in awaiting_wallet and prompt
         the recipient to post their Solana address.

    The optional wallet_address parameter lets the admin provide the address
    inline. When provided, it is upserted into wallet_registry as unverified
    and the flow proceeds through branch (2) above. This is the intended
    shape of 'pay @X Y SOL, wallet is Z' as a single atomic admin command.
    """
    try:
        guild_id = int(params.get('guild_id'))
        source_channel_id = int(params.get('source_channel_id'))
        recipient_user_id = int(params.get('recipient_user_id'))
        amount_sol = float(params.get('amount_sol'))
    except (TypeError, ValueError):
        return {"success": False, "error": "guild_id, source_channel_id, recipient_user_id, and amount_sol must be valid"}
    if guild_id <= 0 or source_channel_id <= 0 or recipient_user_id <= 0 or amount_sol <= 0:
        return {"success": False, "error": "guild_id, source_channel_id, recipient_user_id, and amount_sol must be > 0"}
    if not getattr(bot, 'payment_service', None):
        return {"success": False, "error": "payment_service is not configured"}

    existing = db_handler.get_active_intent_for_recipient(guild_id, source_channel_id, recipient_user_id)
    if existing:
        return {"success": True, "duplicate": True, "intent": existing}

    channel = bot.get_channel(source_channel_id)
    if not channel:
        try:
            channel = await bot.fetch_channel(source_channel_id)
        except Exception as e:
            logger.error(f"[AdminChat] Error fetching initiate_payment channel {source_channel_id}: {e}", exc_info=True)
            return {"success": False, "error": "Could not access source channel"}

    reason = str(params.get('reason') or '').strip() or None
    admin_user_id = None
    if params.get('admin_user_id') is not None:
        try:
            parsed_admin_user_id = int(params.get('admin_user_id'))
            if parsed_admin_user_id > 0:
                admin_user_id = parsed_admin_user_id
        except (TypeError, ValueError):
            return {"success": False, "error": "admin_user_id must be a valid positive integer when provided"}
    producer_ref = f"{guild_id}_{recipient_user_id}_{int(time.time() * 1000)}"

    # Optional: admin provides a wallet address inline. Upsert it (unverified)
    # before the wallet-state lookup below so branch (2) picks it up.
    #
    # Security note: this relaxes the earlier "LLM never sources wallet addresses"
    # rule. The admin DM approval gate remains the authoritative money-movement
    # check — the admin sees the target wallet in their approval DM before any
    # real payment fires. The inline path is an ergonomic shortcut for admins,
    # not a security bypass. Every use is audit-logged below for traceability.
    inline_wallet_address = str(params.get('wallet_address') or '').strip()
    if inline_wallet_address:
        if not is_valid_solana_address(inline_wallet_address):
            return {"success": False, "error": "wallet_address is not a valid Solana address"}
        logger.info(
            "[AdminChat] initiate_payment inline wallet used: recipient=%s wallet=%s admin=%s",
            recipient_user_id,
            _redact_wallet_address(inline_wallet_address),
            admin_user_id,
        )
        try:
            db_handler.upsert_wallet(
                guild_id=guild_id,
                discord_user_id=recipient_user_id,
                chain='solana',
                address=inline_wallet_address,
                metadata={
                    'producer': 'admin_chat',
                    'source': 'initiate_payment_inline',
                    'channel_id': source_channel_id,
                },
            )
        except WalletUpdateBlockedError as exc:
            return {"success": False, "error": f"Cannot update wallet inline: {exc}"}
        except Exception as e:
            logger.error(
                f"[AdminChat] Error upserting inline wallet for user {recipient_user_id}: {e}",
                exc_info=True,
            )
            return {"success": False, "error": "Failed to persist inline wallet"}

    wallet_record = db_handler.get_wallet(guild_id, recipient_user_id, 'solana')

    # Branch 1: verified wallet → fast path straight to admin approval.
    if wallet_record and wallet_record.get('verified_at'):
        cog = bot.get_cog('AdminChatCog')
        if not cog or not hasattr(cog, '_gate_fresh_intent_atomic'):
            return {"success": False, "error": "Admin payment flow is not available"}
        try:
            gated = await cog._gate_fresh_intent_atomic(
                channel,
                guild_id,
                recipient_user_id,
                amount_sol,
                source_channel_id,
                wallet_record,
                admin_user_id,
                reason,
                producer_ref,
            )
        except Exception as e:
            logger.error(
                f"[AdminChat] Error starting verified fast-path payment flow for user {recipient_user_id}: {e}",
                exc_info=True,
            )
            return {"success": False, "error": "Failed to start payment flow"}

        if not gated:
            return {"success": False, "error": "Failed to start payment flow"}
        if gated.get('duplicate'):
            return {"success": True, "duplicate": True, "intent": gated.get('intent')}
        return {
            "success": True,
            "intent": gated.get('intent'),
            "wallet_on_file": True,
            "verified": True,
        }

    # Branch 2: unverified wallet already on file → use it, skip awaiting_wallet,
    # fire the test payment immediately. This covers both the "wallet set by a
    # previous attempt" case and the inline-wallet_address case (because we
    # just upserted it above).
    if wallet_record:
        intent = db_handler.create_admin_payment_intent(
            {
                'guild_id': guild_id,
                'channel_id': source_channel_id,
                'admin_user_id': admin_user_id,
                'recipient_user_id': recipient_user_id,
                'wallet_id': wallet_record.get('wallet_id'),
                'requested_amount_sol': amount_sol,
                'producer_ref': producer_ref,
                'reason': reason,
                'status': 'awaiting_test',
            },
            guild_id=guild_id,
        )
        if not intent:
            return {"success": False, "error": "Failed to create payment intent"}

        cog = bot.get_cog('AdminChatCog')
        if not cog or not hasattr(cog, '_start_admin_payment_flow'):
            db_handler.update_admin_payment_intent(intent['intent_id'], {'status': 'failed'}, guild_id)
            return {"success": False, "error": "Admin payment flow is not available"}

        try:
            await cog._start_admin_payment_flow(channel, intent)
        except Exception as e:
            logger.error(
                f"[AdminChat] Error starting unverified on-file payment flow for intent {intent.get('intent_id')}: {e}",
                exc_info=True,
            )
            db_handler.update_admin_payment_intent(intent['intent_id'], {'status': 'failed'}, guild_id)
            return {"success": False, "error": "Failed to start test payment flow"}

        return {
            "success": True,
            "intent": intent,
            "wallet_on_file": True,
            "verified": False,
        }

    # Branch 3: no wallet at all → create intent in awaiting_wallet and ask
    # the recipient to post their address.
    intent = db_handler.create_admin_payment_intent(
        {
            'guild_id': guild_id,
            'channel_id': source_channel_id,
            'admin_user_id': admin_user_id,
            'recipient_user_id': recipient_user_id,
            'wallet_id': None,
            'requested_amount_sol': amount_sol,
            'producer_ref': producer_ref,
            'reason': reason,
            'status': 'awaiting_wallet',
        },
        guild_id=guild_id,
    )
    if not intent:
        return {"success": False, "error": "Failed to create payment intent"}

    try:
        prompt = await channel.send(
            f"<@{recipient_user_id}> — a payment of {amount_sol} SOL has been initiated for you. "
            "Please reply with your Solana wallet address."
        )
    except Exception as e:
        logger.error(f"[AdminChat] Error sending wallet prompt for intent {intent.get('intent_id')}: {e}", exc_info=True)
        db_handler.update_admin_payment_intent(intent['intent_id'], {'status': 'failed'}, guild_id)
        return {"success": False, "error": "Failed to prompt recipient for wallet"}

    intent_id = intent['intent_id']
    intent = db_handler.update_admin_payment_intent(
        intent_id,
        {'prompt_message_id': prompt.id},
        guild_id,
    )
    if not intent:
        db_handler.update_admin_payment_intent(intent_id, {'status': 'failed'}, guild_id)
        return {"success": False, "error": "Failed to persist wallet prompt"}
    return {"success": True, "intent": intent, "wallet_on_file": False, "verified": False}


async def execute_initiate_batch_payment(bot: discord.Client, db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Create multiple admin payment intents atomically, then fan out per-recipient flow."""
    params = _pop_and_warn_wallet_override(params, tool_name='initiate_batch_payment')
    if not getattr(bot, 'payment_service', None):
        return {"success": False, "error": "payment_service is not configured"}

    try:
        guild_id = int(params.get('guild_id'))
        source_channel_id = int(params.get('source_channel_id'))
    except (TypeError, ValueError):
        return {"success": False, "error": "guild_id and source_channel_id must be valid"}
    if guild_id <= 0 or source_channel_id <= 0:
        return {"success": False, "error": "guild_id and source_channel_id must be > 0"}

    raw_payments = params.get('payments')
    if not isinstance(raw_payments, list):
        return {"success": False, "error": "payments must be an array"}
    if not 1 <= len(raw_payments) <= 20:
        return {"success": False, "error": "payments must contain between 1 and 20 entries"}

    amount_by_user_id: Dict[int, float] = {}
    wallet_by_user_id: Dict[int, Optional[Dict[str, Any]]] = {}
    prepared_records: List[Dict[str, Any]] = []
    seen_recipients: Set[int] = set()

    admin_user_id = None
    if params.get('admin_user_id') is not None:
        try:
            parsed_admin_user_id = int(params.get('admin_user_id'))
            if parsed_admin_user_id > 0:
                admin_user_id = parsed_admin_user_id
        except (TypeError, ValueError):
            return {"success": False, "error": "admin_user_id must be a valid positive integer when provided"}

    for index, raw_payment in enumerate(raw_payments):
        if not isinstance(raw_payment, dict):
            return {"success": False, "error": f"payments[{index}] must be an object"}

        payment_params = _pop_and_warn_wallet_override(raw_payment, tool_name=f'initiate_batch_payment[{index}]')
        try:
            recipient_user_id = int(payment_params.get('recipient_user_id'))
            amount_sol = float(payment_params.get('amount_sol'))
        except (TypeError, ValueError):
            return {
                "success": False,
                "error": f"payments[{index}].recipient_user_id and payments[{index}].amount_sol must be valid",
            }
        if recipient_user_id <= 0 or amount_sol <= 0:
            return {
                "success": False,
                "error": f"payments[{index}].recipient_user_id and payments[{index}].amount_sol must be > 0",
            }
        if recipient_user_id in seen_recipients:
            return {"success": False, "error": f"Duplicate recipient_user_id in batch: {recipient_user_id}"}
        seen_recipients.add(recipient_user_id)

        existing = db_handler.get_active_intent_for_recipient(guild_id, source_channel_id, recipient_user_id)
        if existing:
            return {
                "success": False,
                "error": f"Recipient {recipient_user_id} already has an active payment intent in this channel",
            }

        reason = str(payment_params.get('reason') or '').strip() or None
        producer_ref = f"{guild_id}_{recipient_user_id}_{int(time.time() * 1000)}_{index}"
        wallet_record = db_handler.get_wallet(guild_id, recipient_user_id, 'solana')
        if wallet_record and not wallet_record.get('verified_at'):
            wallet_record = None

        wallet_by_user_id[recipient_user_id] = wallet_record
        amount_by_user_id[recipient_user_id] = amount_sol
        prepared_records.append(
            {
                'intent_id': str(uuid4()),
                'channel_id': source_channel_id,
                'admin_user_id': admin_user_id,
                'recipient_user_id': recipient_user_id,
                'wallet_id': wallet_record.get('wallet_id') if wallet_record else None,
                'requested_amount_sol': amount_sol,
                'producer_ref': producer_ref,
                'reason': reason,
                'status': 'awaiting_admin_init' if wallet_record else 'awaiting_wallet',
                'final_payment_id': None,
            }
        )

    channel = bot.get_channel(source_channel_id)
    if not channel:
        try:
            channel = await bot.fetch_channel(source_channel_id)
        except Exception as e:
            logger.error(f"[AdminChat] Error fetching initiate_batch_payment channel {source_channel_id}: {e}", exc_info=True)
            return {"success": False, "error": "Could not access source channel"}

    created_intents = db_handler.create_admin_payment_intents_batch(prepared_records, guild_id=guild_id)
    if created_intents is None:
        return {"success": False, "error": "Failed to create payment intents"}

    cog = bot.get_cog('AdminChatCog')
    if any(wallet_by_user_id.get(int(intent['recipient_user_id'])) for intent in created_intents):
        if not cog or not hasattr(cog, '_gate_existing_intent'):
            return {"success": False, "error": "Admin payment flow is not available"}

    try:
        for intent in created_intents:
            recipient_user_id = int(intent['recipient_user_id'])
            wallet_record = wallet_by_user_id.get(recipient_user_id)
            if wallet_record:
                gated = await cog._gate_existing_intent(
                    channel,
                    intent,
                    wallet_record,
                    amount_by_user_id[recipient_user_id],
                )
                if not gated:
                    raise RuntimeError(f"Failed to gate verified intent {intent['intent_id']}")
                continue

            prompt = await channel.send(
                f"<@{recipient_user_id}> — a payment of {amount_by_user_id[recipient_user_id]} SOL has been initiated for you. "
                "Please reply with your Solana wallet address."
            )
            updated_intent = db_handler.update_admin_payment_intent(
                intent['intent_id'],
                {'prompt_message_id': prompt.id},
                guild_id,
            )
            if not updated_intent:
                raise RuntimeError(f"Failed to persist wallet prompt for intent {intent['intent_id']}")
        return {
            "success": True,
            "count": len(created_intents),
            "intents": created_intents,
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error during initiate_batch_payment fan-out: {e}", exc_info=True)
        return {"success": False, "error": "Failed to fan out payment intents", "count": len(created_intents)}


async def execute_query_payment_state(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Read-only payment lookup by id or recipient user."""
    trusted_params = _pop_and_warn_wallet_override(params, tool_name='query_payment_state')
    payment_id = str(trusted_params.get('payment_id') or '').strip()
    user_id = trusted_params.get('user_id')
    limit = min(int(trusted_params.get('limit', 20)), 100)

    if not payment_id and user_id in (None, ''):
        return {"success": False, "error": "payment_id or user_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, trusted_params)
        response: Dict[str, Any] = {"success": True}

        if payment_id:
            row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            if not row:
                return {"success": False, "error": f"Payment {payment_id} not found"}
            response["payment"] = _redact_payment_row(row)

        if user_id not in (None, ''):
            recipient_user_id = int(user_id)
            rows = db_handler.list_payment_requests(
                guild_id=guild_id,
                recipient_discord_id=recipient_user_id,
                limit=limit,
            )
            response["user_id"] = recipient_user_id
            response["count"] = len(rows)
            response["payments"] = [_redact_payment_row(row) for row in rows]

        return response
    except Exception as e:
        logger.error(f"[AdminChat] Error in query_payment_state: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_query_wallet_state(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Read-only wallet lookup for one user."""
    trusted_params = _pop_and_warn_wallet_override(params, tool_name='query_wallet_state')
    user_id = trusted_params.get('user_id')
    if user_id in (None, ''):
        return {"success": False, "error": "user_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, trusted_params)
        discord_user_id = int(user_id)
        rows = _list_wallet_rows(
            db_handler,
            guild_id=guild_id,
            chain=None,
            discord_user_id=discord_user_id,
            verified=None,
            limit=100,
        )
        return {
            "success": True,
            "user_id": discord_user_id,
            "count": len(rows),
            "wallets": [_redact_wallet_row(row) for row in rows],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in query_wallet_state: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_list_recent_payments(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Read-only recent payment listing."""
    trusted_params = _pop_and_warn_wallet_override(params, tool_name='list_recent_payments')

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, trusted_params)
        producer = None
        if trusted_params.get('producer') not in (None, ''):
            producer = _normalize_payment_producer(trusted_params.get('producer'))

        recipient_discord_id = trusted_params.get('user_id')
        if recipient_discord_id not in (None, ''):
            recipient_discord_id = int(recipient_discord_id)

        rows = db_handler.list_payment_requests(
            guild_id=guild_id,
            producer=producer,
            recipient_discord_id=recipient_discord_id,
            limit=min(int(trusted_params.get('limit', 20)), 100),
        )
        return {
            "success": True,
            "count": len(rows),
            "payments": [_redact_payment_row(row) for row in rows],
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in list_recent_payments: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_upsert_wallet_for_user(bot: discord.Client, db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Admin-only wallet upsert that always leaves the wallet unverified."""
    configured_admin_user_id, admin_error = _require_injected_admin_user_id(params)
    if admin_error:
        return {"success": False, "error": admin_error}

    user_id = params.get('user_id')
    wallet_address = str(params.get('wallet_address') or '').strip()
    chain = str(params.get('chain') or 'solana').strip().lower()
    reason = str(params.get('reason') or '').strip() or None

    if user_id in (None, ''):
        return {"success": False, "error": "user_id is required"}
    try:
        recipient_user_id = int(user_id)
    except (TypeError, ValueError):
        return {"success": False, "error": "user_id must be a valid positive integer"}
    if recipient_user_id <= 0:
        return {"success": False, "error": "user_id must be a valid positive integer"}
    if chain != 'solana':
        return {"success": False, "error": "Only chain='solana' is supported"}
    if not wallet_address:
        return {"success": False, "error": "wallet_address is required"}
    if not is_valid_solana_address(wallet_address):
        return {"success": False, "error": "wallet_address must be a valid Solana address"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        # When called from a DM, the resolver defaults to the "home" guild which
        # may differ from the guild where the recipient's intent lives. Check all
        # writable guilds for a pending awaiting_wallet intent and prefer that
        # guild so the wallet and intent stay in sync.
        server_config = getattr(db_handler, 'server_config', None)
        if server_config is not None:
            try:
                writable_guilds = [
                    int(s['guild_id'])
                    for s in server_config.get_enabled_servers(require_write=True)
                    if s.get('guild_id') is not None
                ]
            except Exception:
                writable_guilds = []
            for candidate_guild_id in writable_guilds:
                if candidate_guild_id == guild_id:
                    continue
                try:
                    pending = db_handler.get_awaiting_wallet_intent_for_user(
                        candidate_guild_id, recipient_user_id,
                    )
                    if pending:
                        guild_id = candidate_guild_id
                        break
                except Exception:
                    pass
        metadata: Dict[str, Any] = {'producer': 'admin_chat', 'source': 'upsert_wallet_for_user'}
        if reason:
            metadata['reason'] = reason
        wallet_record = db_handler.upsert_wallet(
            guild_id=guild_id,
            discord_user_id=recipient_user_id,
            chain=chain,
            address=wallet_address,
            metadata=metadata,
        )
    except WalletUpdateBlockedError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"[AdminChat] Error in upsert_wallet_for_user: {e}", exc_info=True)
        return {"success": False, "error": str(e)}

    if not wallet_record:
        return {"success": False, "error": "Failed to upsert wallet"}

    wallet_record = _force_wallet_unverified(db_handler, wallet_record, guild_id=guild_id)
    redacted_wallet = _redact_wallet_address(wallet_record.get('wallet_address') or wallet_address)

    # If there's a pending intent blocked on wallet collection for this user,
    # advance it to the test phase now that the wallet is on file. This is the
    # "admin provides wallet later" flow: admin says 'pay X Y SOL', recipient
    # never posts, admin follows up in chat with 'X's wallet is Z' — the
    # agent calls upsert_wallet_for_user, and this branch unblocks the
    # pending intent without requiring a separate step.
    advanced_intent_id: Optional[str] = None
    pending_intent = None
    try:
        pending_intent = db_handler.get_awaiting_wallet_intent_for_user(guild_id, recipient_user_id)
    except Exception as e:
        logger.warning(
            "[AdminChat] Failed to look up awaiting_wallet intent for user %s: %s",
            recipient_user_id,
            e,
        )
    if pending_intent:
        cog = bot.get_cog('AdminChatCog')
        if cog and hasattr(cog, '_advance_intent_to_test_phase'):
            channel_id = int(pending_intent.get('channel_id') or 0)
            pending_channel = None
            if channel_id:
                pending_channel = bot.get_channel(channel_id)
                if pending_channel is None:
                    try:
                        pending_channel = await bot.fetch_channel(channel_id)
                    except Exception as fetch_err:
                        logger.warning(
                            "[AdminChat] Failed to fetch channel %s while advancing intent %s: %s",
                            channel_id,
                            pending_intent.get('intent_id'),
                            fetch_err,
                        )
            if pending_channel is not None:
                try:
                    advanced = await cog._advance_intent_to_test_phase(
                        pending_channel,
                        pending_intent,
                        wallet_record,
                    )
                    if advanced:
                        advanced_intent_id = str(pending_intent.get('intent_id'))
                        logger.info(
                            "[AdminChat] upsert_wallet_for_user advanced intent %s to awaiting_test",
                            advanced_intent_id,
                        )
                except Exception as e:
                    logger.error(
                        "[AdminChat] Failed to advance intent %s after wallet upsert: %s",
                        pending_intent.get('intent_id'),
                        e,
                        exc_info=True,
                    )

    advance_note = ""
    if advanced_intent_id:
        advance_note = f" Pending intent `{advanced_intent_id}` advanced to test phase."
    await _dm_admin_user(
        bot,
        configured_admin_user_id,
        f"wallet for <@{recipient_user_id}> set to {redacted_wallet}, will be verified on next payment.{advance_note}",
        log_context=f"upsert_wallet_for_user:{recipient_user_id}",
    )
    return {
        "success": True,
        "wallet": _redact_wallet_row(wallet_record),
        "advanced_intent_id": advanced_intent_id,
        "message": (
            f"wallet for <@{recipient_user_id}> set to {redacted_wallet}, "
            f"will be verified on next payment.{advance_note}"
        ),
    }


async def execute_resolve_admin_intent(bot: discord.Client, db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Cancel one admin payment intent and any linked cancellable payments."""
    configured_admin_user_id, admin_error = _require_injected_admin_user_id(params)
    if admin_error:
        return {"success": False, "error": admin_error}
    if 'resolution' in params:
        return {
            "success": False,
            "error": "resolve_admin_intent is cancel-only. Use /payment-resolve if you need to mark a payment completed.",
        }

    intent_id = str(params.get('intent_id') or '').strip()
    note = str(params.get('note') or '').strip() or None
    if not intent_id:
        return {"success": False, "error": "intent_id is required"}

    try:
        guild_id = _resolve_db_handler_guild_id(db_handler, params)
        intent = db_handler.get_admin_payment_intent(intent_id, guild_id)
        if not intent:
            return {"success": False, "error": f"Intent {intent_id} not found"}

        intent_status = str(intent.get('status') or '').strip().lower()
        if intent_status in {'completed', 'failed', 'cancelled'}:
            return {"success": False, "error": f"Intent {intent_id} is already terminal ({intent_status})"}

        linked_payments: List[Dict[str, Any]] = []
        cancel_reason = note or "Admin cancelled payment intent"
        for payment_field in ('test_payment_id', 'final_payment_id'):
            payment_id = intent.get(payment_field)
            if not payment_id:
                continue

            payment_row = db_handler.get_payment_request(payment_id, guild_id=guild_id)
            if not payment_row:
                continue

            payment_status = str(payment_row.get('status') or '').strip().lower()
            is_test_payment = payment_field == 'test_payment_id'
            if is_test_payment and payment_status == 'confirmed':
                linked_payments.append(_redact_payment_row(payment_row))
                continue

            if payment_status in {'submitted', 'confirmed', 'manual_hold'}:
                return {
                    "success": False,
                    "error": (
                        f"Linked payment {payment_id} is {payment_status}. "
                        "Use /payment-resolve for submitted or manual_hold payments, "
                        "or inspect confirmed final payouts before cancelling the intent."
                    ),
                }

            if payment_status != 'cancelled':
                cancelled = db_handler.cancel_payment(payment_id, guild_id=guild_id, reason=cancel_reason)
                if not cancelled:
                    return {
                        "success": False,
                        "error": f"Linked payment {payment_id} could not be cancelled from status {payment_status}",
                    }
                payment_row = db_handler.get_payment_request(payment_id, guild_id=guild_id) or payment_row

            linked_payments.append(_redact_payment_row(payment_row))

        updated_intent = db_handler.update_admin_payment_intent(
            intent_id,
            {'status': 'cancelled'},
            guild_id,
        )
        if not updated_intent:
            return {"success": False, "error": f"Failed to cancel intent {intent_id}"}

        await _dm_admin_user(
            bot,
            configured_admin_user_id,
            f"admin payment intent `{intent_id}` cancelled for <@{intent.get('recipient_user_id')}>",
            log_context=f"resolve_admin_intent:{intent_id}",
        )
        return {
            "success": True,
            "intent": updated_intent,
            "payments": linked_payments,
            "note": note,
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in resolve_admin_intent: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_update_member_socials(db_handler, params: Dict[str, Any]) -> Dict[str, Any]:
    """Update a member's twitter/reddit handle without touching anything else."""
    user_id = params.get('user_id')
    if not user_id:
        return {"success": False, "error": "user_id is required"}
    try:
        member_id = int(user_id)
    except (TypeError, ValueError):
        return {"success": False, "error": f"Invalid user_id: {user_id!r}"}

    twitter_url = params.get('twitter_url')
    reddit_url = params.get('reddit_url')
    if twitter_url is None and reddit_url is None:
        return {"success": False, "error": "Provide twitter_url and/or reddit_url"}

    try:
        existing = db_handler.get_member(member_id)
        if not existing:
            return {"success": False, "error": f"No member found for user_id {member_id}"}

        ok = await asyncio.to_thread(
            db_handler.update_member_socials,
            member_id,
            twitter_url,
            reddit_url,
        )
        if not ok:
            return {"success": False, "error": "Database update failed"}

        updated = db_handler.get_member(member_id)
        return {
            "success": True,
            "member_id": member_id,
            "username": (updated or {}).get('username'),
            "twitter_url": (updated or {}).get('twitter_url'),
            "reddit_url": (updated or {}).get('reddit_url'),
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in update_member_socials: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


def _resolve_speaker_role_id(guild_id: int) -> Optional[int]:
    """Mirror AdminCog._get_speaker_role_id: server_config field, then env fallback."""
    sc = _get_server_config()
    value = sc.get_server_field(guild_id, 'speaker_role_id', cast=int)
    if value is not None:
        return value
    env_value = os.getenv('SPEAKER_ROLE_ID')
    return int(env_value) if env_value else None


def _resolve_newbie_role_id(guild_id: int) -> Optional[int]:
    """Mirror AdminCog._get_newbie_role_id."""
    sc = _get_server_config()
    value = sc.get_server_field(guild_id, 'newbie_role_id', cast=int)
    if value is not None:
        return value
    env_value = os.getenv('NEWBIE_ROLE_ID')
    return int(env_value) if env_value else None


def _resolve_moderated_role_id(guild_id: int) -> Optional[int]:
    """Mirror AdminCog._get_moderated_role_id."""
    sc = _get_server_config()
    value = sc.get_server_field(guild_id, 'moderated_role_id', cast=int)
    if value is not None:
        return value
    env_value = os.getenv('MODERATED_ROLE_ID')
    return int(env_value) if env_value else None


def _invalidate_dm_cache(bot, member_id: int) -> None:
    """Best-effort: drop the AdminCog's 60s DM-access cache for this member."""
    if bot is None:
        return
    # discord.py keeps the full class name as the cog name (AdminCog, not Admin).
    for name in ('AdminCog', 'Admin'):
        cog = bot.get_cog(name)
        if cog is not None and hasattr(cog, '_dm_access_cache'):
            cog._dm_access_cache.pop(member_id, None)
            return


def _is_speaker_management_enabled(guild_id: int) -> bool:
    """Mirror AdminCog._is_speaker_management_enabled."""
    sc = _get_server_config()
    server = sc.get_server(guild_id)
    if server and server.get('speaker_management_enabled') is not None:
        return bool(server.get('speaker_management_enabled'))
    if guild_id == sc.bndc_guild_id:
        return True
    return False


async def execute_mute_speaker(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Remove the Speaker role from a user — DM/admin-chat counterpart to /mute.

    If the user is already muted, this updates/replaces their timed-mute record so
    the admin can extend, shorten, or convert a permanent mute to a timed one
    without first calling unmute.
    """
    from src.features.admin.admin_cog import _parse_duration, post_mute_to_moderation

    user_id_raw = params.get('user_id')
    if not user_id_raw:
        return {"success": False, "error": "user_id is required"}
    try:
        member_id = int(user_id_raw)
    except (TypeError, ValueError):
        return {"success": False, "error": f"Invalid user_id: {user_id_raw!r}"}

    reason_text = (params.get('reason') or "").strip()
    if not reason_text:
        return {"success": False, "error": "reason is required (will be posted to the moderation channel)"}

    guild_id = _resolve_guild_id(params)
    if not guild_id:
        return {"success": False, "error": "Could not resolve guild_id"}

    if not _is_speaker_management_enabled(guild_id):
        return {"success": False, "error": "Speaker mute controls are not enabled in this server."}

    role_id = _resolve_speaker_role_id(guild_id)
    if not role_id:
        return {"success": False, "error": "SPEAKER_ROLE_ID is not configured."}
    newbie_role_id = _resolve_newbie_role_id(guild_id)
    moderated_role_id = _resolve_moderated_role_id(guild_id)
    if not newbie_role_id or not moderated_role_id:
        return {"success": False, "error": "NEWBIE_ROLE_ID / MODERATED_ROLE_ID are not configured."}

    guild = bot.get_guild(guild_id)
    if not guild:
        return {"success": False, "error": f"Guild {guild_id} not in cache"}

    speaker_role = guild.get_role(role_id)
    newbie_role = guild.get_role(newbie_role_id)
    moderated_role = guild.get_role(moderated_role_id)
    if not speaker_role or not newbie_role or not moderated_role:
        return {"success": False, "error": "Speaker/Newbie/Moderated roles not all found in this server."}

    member = guild.get_member(member_id)
    if not member:
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            return {"success": False, "error": f"Member {member_id} not in guild"}
        except discord.HTTPException as e:
            return {"success": False, "error": f"Failed to fetch member: {e}"}

    duration = params.get('duration')
    td = None
    if duration:
        td = _parse_duration(duration)
        if td is None:
            return {
                "success": False,
                "error": f"Invalid duration {duration!r}. Use a number + m/h/d/w (e.g. '5m', '1h', '7d', '2w').",
            }

    admin_user_id = params.get('admin_user_id')
    actor_label = f"admin {admin_user_id}" if admin_user_id else "admin chat"

    from src.common.speaker_mute import mute_speaker_member
    result = await mute_speaker_member(
        db_handler,
        guild=guild,
        member=member,
        tier_roles={'newbie': newbie_role, 'speaker': speaker_role, 'moderated': moderated_role},
        reason=reason_text,
        actor_label=actor_label,
        actor_user_id=int(admin_user_id) if admin_user_id else None,
        duration=duration,
        mute_end_at=(datetime.now(timezone.utc) + td) if td else None,
        allow_update=True,
        invalidate_dm_cache=lambda mid: _invalidate_dm_cache(bot, mid),
    )
    if not result['success']:
        logger.error(f"[AdminChat] mute_speaker failed for {member_id}: {result.get('error')}")
        return {"success": False, "error": result.get('error') or 'mute failed'}

    mute_end_iso = result.get('mute_end_at')
    timed_saved = result['timed_mute_scheduled']
    was_already_muted = result['was_already_muted']

    mod_log_posted = await post_mute_to_moderation(
        bot,
        target_user_id=member_id,
        target_username=member.name,
        actor_user_id=int(admin_user_id) if admin_user_id else None,
        actor_label=actor_label,
        duration=duration,
        mute_end_at_iso=mute_end_iso,
        reason=reason_text,
    )

    action_verb = "updated mute on" if was_already_muted else "muted"
    logger.info(
        f"[AdminChat] mute_speaker: {action_verb} {member_id} ({member.name}) by {actor_label}"
        + (f" for {duration}" if duration else " permanently")
        + f" — reason: {reason_text}"
    )

    if was_already_muted:
        if duration and timed_saved:
            msg = f"<@{member_id}> was already muted — updated to expire after {duration}."
        elif duration and not timed_saved:
            msg = f"<@{member_id}> was already muted — but the {duration} auto-unmute couldn't be scheduled."
        else:
            msg = f"<@{member_id}> was already muted — converted to permanent (cleared any timer)."
    else:
        if duration and timed_saved:
            msg = f"Muted <@{member_id}> for {duration} — moved to Moderated."
        elif duration and not timed_saved:
            msg = f"Muted <@{member_id}> — moved to Moderated, but auto-unmute couldn't be scheduled."
        else:
            msg = f"Muted <@{member_id}> — moved to Moderated."

    if not mod_log_posted:
        msg += " (Note: couldn't post to the moderation log channel — check bot permissions / channel type.)"

    return {
        "success": True,
        "user_id": str(member_id),
        "username": member.name,
        "duration": duration,
        "permanent": duration is None,
        "mute_end_at": mute_end_iso,
        "timed_mute_scheduled": timed_saved,
        "was_already_muted": was_already_muted,
        "reason": reason_text,
        "moderation_log_posted": mod_log_posted,
        "message": msg,
    }


async def execute_unmute_speaker(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Restore the Speaker role — DM/admin-chat counterpart to /unmute."""
    user_id_raw = params.get('user_id')
    if not user_id_raw:
        return {"success": False, "error": "user_id is required"}
    try:
        member_id = int(user_id_raw)
    except (TypeError, ValueError):
        return {"success": False, "error": f"Invalid user_id: {user_id_raw!r}"}

    guild_id = _resolve_guild_id(params)
    if not guild_id:
        return {"success": False, "error": "Could not resolve guild_id"}

    if not _is_speaker_management_enabled(guild_id):
        return {"success": False, "error": "Speaker mute controls are not enabled in this server."}

    role_id = _resolve_speaker_role_id(guild_id)
    if not role_id:
        return {"success": False, "error": "SPEAKER_ROLE_ID is not configured."}
    newbie_role_id = _resolve_newbie_role_id(guild_id)
    moderated_role_id = _resolve_moderated_role_id(guild_id)
    if not newbie_role_id or not moderated_role_id:
        return {"success": False, "error": "NEWBIE_ROLE_ID / MODERATED_ROLE_ID are not configured."}

    guild = bot.get_guild(guild_id)
    if not guild:
        return {"success": False, "error": f"Guild {guild_id} not in cache"}

    speaker_role = guild.get_role(role_id)
    newbie_role = guild.get_role(newbie_role_id)
    moderated_role = guild.get_role(moderated_role_id)
    if not speaker_role or not newbie_role or not moderated_role:
        return {"success": False, "error": "Speaker/Newbie/Moderated roles not all found in this server."}

    member = guild.get_member(member_id)
    if not member:
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            return {"success": False, "error": f"Member {member_id} not in guild"}
        except discord.HTTPException as e:
            return {"success": False, "error": f"Failed to fetch member: {e}"}

    admin_user_id = params.get('admin_user_id')
    actor_label = f"admin {admin_user_id}" if admin_user_id else "admin chat"
    reason_text = (params.get('reason') or "").strip() or "Unmuted via admin chat"

    if moderated_role not in member.roles:
        # Make sure DB & timed-mute state are in sync even if Discord role is already correct.
        if db_handler:
            prior_status = db_handler.get_member_prior_status(member_id, guild_id) or 'speaker'
            if prior_status not in ('newbie', 'speaker'):
                prior_status = 'speaker'
            db_handler.set_member_status(member_id, guild_id, prior_status)
            db_handler.delete_timed_mute(member_id, guild_id)
        return {
            "success": True,
            "already_unmuted": True,
            "user_id": str(member_id),
            "username": member.name,
            "message": f"<@{member_id}> is not moderated.",
        }

    # Determine prior tier from the DB snapshot (default Speaker for legacy mutes).
    prior_status = 'speaker'
    prior_can_message_bot = None
    if db_handler:
        prior_status = db_handler.get_member_prior_status(member_id, guild_id) or 'speaker'
        if prior_status not in ('newbie', 'speaker'):
            prior_status = 'speaker'
        gm = db_handler.get_guild_member(member_id, guild_id)
        if gm and gm.get('prior_can_message_bot') is not None:
            prior_can_message_bot = bool(gm['prior_can_message_bot'])

    try:
        if db_handler:
            db_handler.set_member_status(member_id, guild_id, prior_status)
        await member.remove_roles(moderated_role, reason=f"Unmuted by {actor_label}: {reason_text}"[:512])
        restore_role = speaker_role if prior_status == 'speaker' else newbie_role
        if restore_role not in member.roles:
            await member.add_roles(restore_role, reason=f"Unmuted by {actor_label}: {reason_text}"[:512])
        if db_handler:
            if prior_can_message_bot is not None:
                db_handler.set_member_can_message_bot(member_id, prior_can_message_bot, username=member.name)
            db_handler.delete_timed_mute(member_id, guild_id)
        _invalidate_dm_cache(bot, member_id)
        logger.info(
            f"[AdminChat] unmute_speaker: {member_id} ({member.name}) unmuted by {actor_label} — restored {prior_status}"
        )
        return {
            "success": True,
            "user_id": str(member_id),
            "username": member.name,
            "message": f"Unmuted <@{member_id}> — restored to {'Speaker' if prior_status == 'speaker' else 'Newbie'}.",
        }
    except discord.Forbidden:
        return {"success": False, "error": "I don't have permission to change that user's roles."}
    except Exception as e:
        logger.error(f"[AdminChat] Error in unmute_speaker for {member_id}: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_grant_speaker(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Grant Speaker directly, bypassing the intro/approval flow.

    Mirrors GatingCog._approve_member but works without a pending intro:
    - Newbie -> Speaker
    - Moderated -> Speaker (clears timed mute, restores DM access)
    - No-role/unknown -> Speaker
    - Already Speaker -> idempotent success with already_speaker=True
    """
    user_id_raw = params.get('user_id')
    if not user_id_raw:
        return {"success": False, "error": "user_id is required"}
    try:
        member_id = int(user_id_raw)
    except (TypeError, ValueError):
        return {"success": False, "error": f"Invalid user_id: {user_id_raw!r}"}

    guild_id = _resolve_guild_id(params)
    if not guild_id:
        return {"success": False, "error": "Could not resolve guild_id"}

    if not _is_speaker_management_enabled(guild_id):
        return {"success": False, "error": "Speaker management is not enabled in this server."}

    speaker_role_id = _resolve_speaker_role_id(guild_id)
    if not speaker_role_id:
        return {"success": False, "error": "SPEAKER_ROLE_ID is not configured."}
    newbie_role_id = _resolve_newbie_role_id(guild_id)
    moderated_role_id = _resolve_moderated_role_id(guild_id)
    if not newbie_role_id or not moderated_role_id:
        return {"success": False, "error": "NEWBIE_ROLE_ID / MODERATED_ROLE_ID are not configured."}

    guild = bot.get_guild(guild_id)
    if not guild:
        return {"success": False, "error": f"Guild {guild_id} not in cache"}

    speaker_role = guild.get_role(speaker_role_id)
    newbie_role = guild.get_role(newbie_role_id)
    moderated_role = guild.get_role(moderated_role_id)
    if not speaker_role or not newbie_role or not moderated_role:
        return {"success": False, "error": "Speaker/Newbie/Moderated roles not all found in this server."}

    member = guild.get_member(member_id)
    if not member:
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            return {"success": False, "error": f"Member {member_id} not in guild"}
        except discord.HTTPException as e:
            return {"success": False, "error": f"Failed to fetch member: {e}"}

    admin_user_id = params.get('admin_user_id')
    actor_label = f"admin {admin_user_id}" if admin_user_id else "admin chat"
    reason_text = (params.get('reason') or "").strip() or f"Granted Speaker by {actor_label}"

    is_speaker = speaker_role in member.roles
    is_moderated = moderated_role in member.roles

    # Idempotent: already Speaker and not Moderated
    if is_speaker and not is_moderated:
        # Heal stray Newbie if present (Speaker+Newbie is valid transiently but
        # should be cleaned; reconcile loop also fixes it, but fix eagerly).
        is_stray_newbie = newbie_role in member.roles
        try:
            if is_stray_newbie:
                await member.remove_roles(newbie_role, reason=f"Granted Speaker by {actor_label}: clean stray Newbie"[:512])
        except Exception as e:
            logger.warning(f"[AdminChat] grant_speaker: failed to clean stray Newbie for {member_id}: {e}")
        if db_handler:
            try:
                if db_handler.get_member_status(member_id, guild_id) != 'speaker':
                    ok = db_handler.set_member_status(member_id, guild_id, 'speaker')
                    if not ok:
                        logger.warning(f"[AdminChat] grant_speaker: set_member_status failed for {member_id}")
                db_handler.set_member_can_message_bot(member_id, True, username=member.name)
                db_handler.delete_timed_mute(member_id, guild_id)
                pending = db_handler.get_pending_intro_by_member(member_id, guild_id=guild_id)
                if pending:
                    db_handler.approve_pending_intro(pending['message_id'], guild_id=guild_id)
            except Exception as e:
                logger.warning(f"[AdminChat] grant_speaker: already_speaker DB repair failed for {member_id}: {e}", exc_info=True)
            _invalidate_dm_cache(bot, member_id)
        if is_stray_newbie:
            return {
                "success": True,
                "already_speaker": True,
                "user_id": str(member_id),
                "username": member.name,
                "message": f"<@{member_id}> already has Speaker — cleaned stray Newbie.",
            }
        return {
            "success": True,
            "already_speaker": True,
            "user_id": str(member_id),
            "username": member.name,
            "message": f"<@{member_id}> already has Speaker.",
        }

    is_newbie = newbie_role in member.roles

    try:
        # Write DB status first so on_member_update sees 'speaker' (mirrors GatingCog)
        if db_handler:
            ok = db_handler.set_member_status(member_id, guild_id, 'speaker')
            if not ok:
                logger.warning(f"[AdminChat] grant_speaker: set_member_status speaker failed for {member_id} — continuing to role swap (reconcile will heal)")

        roles_to_remove = []
        if is_moderated:
            roles_to_remove.append(moderated_role)
        if is_newbie:
            roles_to_remove.append(newbie_role)
        if roles_to_remove:
            await member.remove_roles(*roles_to_remove, reason=f"Granted Speaker by {actor_label}: {reason_text}"[:512])
        if speaker_role not in member.roles:
            await member.add_roles(speaker_role, reason=f"Granted Speaker by {actor_label}: {reason_text}"[:512])

        if db_handler:
            # Granting Speaker should re-enable DM access; timed mutes should not survive a grant
            db_handler.set_member_can_message_bot(member_id, True, username=member.name)
            db_handler.delete_timed_mute(member_id, guild_id)
            try:
                pending = db_handler.get_pending_intro_by_member(member_id, guild_id=guild_id)
                if pending:
                    db_handler.approve_pending_intro(pending['message_id'], guild_id=guild_id)
            except Exception as e:
                logger.warning(f"[AdminChat] grant_speaker: pending intro approve failed for {member_id}: {e}", exc_info=True)
        _invalidate_dm_cache(bot, member_id)
        logger.info(f"[AdminChat] grant_speaker: {member_id} ({member.name}) granted Speaker by {actor_label} — {reason_text}")

        if is_moderated:
            msg = f"Granted Speaker to <@{member_id}> — removed Moderated and cleared any timed mute."
        elif is_newbie:
            msg = f"Granted Speaker to <@{member_id}> — promoted from Newbie."
        else:
            msg = f"Granted Speaker to <@{member_id}>."
        return {
            "success": True,
            "user_id": str(member_id),
            "username": member.name,
            "prior_moderated": is_moderated,
            "prior_newbie": is_newbie,
            "reason": reason_text,
            "message": msg,
        }
    except discord.Forbidden:
        return {"success": False, "error": "I don't have permission to change that user's roles."}
    except Exception as e:
        logger.error(f"[AdminChat] Error in grant_speaker for {member_id}: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_bot_status(bot: discord.Client) -> Dict[str, Any]:
    """Get bot status information."""
    import time

    try:
        uptime_seconds = None
        if hasattr(bot, 'start_time'):
            uptime_seconds = int(time.time() - bot.start_time)

        return {
            "success": True,
            "status": {
                "online": bot.is_ready(),
                "latency_ms": round(bot.latency * 1000, 2),
                "uptime_seconds": uptime_seconds,
                "dev_mode": getattr(bot, 'dev_mode', False),
                "guilds": len(bot.guilds),
            }
        }

    except Exception as e:
        logger.error(f"[AdminChat] Error in get_bot_status: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_search_logs(params: Dict[str, Any]) -> Dict[str, Any]:
    """Search bot system logs from Supabase."""
    from supabase import create_client as sc

    query = params.get('query', '')
    level = params.get('level', '')
    hours = min(params.get('hours', 6), 48)
    limit = min(params.get('limit', 30), 100)

    try:
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_KEY")
        client = sc(url, key)

        cutoff = (datetime.utcnow() - timedelta(hours=hours)).isoformat()
        q = client.table('system_logs').select(
            'timestamp, level, logger_name, message'
        ).gte('timestamp', cutoff).order('timestamp', desc=True)

        if level:
            q = q.eq('level', level)
        if query:
            q = q.ilike('message', f'%{query}%')
        q = q.limit(limit)

        rows = q.execute().data

        if not rows:
            return {
                "success": True,
                "count": 0,
                "summary": f"No logs found{' matching ' + repr(query) if query else ''} in the last {hours}h."
            }

        # Format oldest-first for readability
        rows.reverse()
        lines = []
        for r in rows:
            ts = r['timestamp'][:19].replace('T', ' ')
            lvl = r['level'][:4]
            msg = r['message'][:200]
            lines.append(f"`{ts}` **{lvl}** {msg}")

        return {
            "success": True,
            "count": len(rows),
            "summary": "\n".join(lines)
        }

    except Exception as e:
        logger.error(f"[AdminChat] Error in search_logs: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def _refresh_cdn_urls(bot: discord.Client, content: str) -> str:
    """Replace expired Discord CDN URLs in content with fresh ones.

    Finds Discord CDN attachment URLs, extracts channel_id/message_id,
    fetches fresh URLs from the Discord API, and substitutes them.
    """
    from src.common.discord_utils import refresh_media_url

    cdn_pattern = re.compile(
        r'https://cdn\.discordapp\.com/attachments/(\d+)/(\d+)/([^\s\)]+)'
    )
    matches = list(cdn_pattern.finditer(content))
    if not matches:
        return content

    # Deduplicate by (channel_id, attachment_id) to avoid redundant API calls
    seen = {}
    for match in matches:
        ch_id, att_id = int(match.group(1)), int(match.group(2))
        if (ch_id, att_id) not in seen:
            seen[(ch_id, att_id)] = match

    # For each unique attachment, find the source message and refresh
    # The channel_id in a CDN URL is the channel where the file was uploaded
    # We need to find the message that contains this attachment
    for (ch_id, att_id), match in seen.items():
        try:
            result = await refresh_media_url(bot, ch_id, att_id, logger)
            if result and result.get('attachments'):
                old_filename = match.group(3).split('?')[0]  # Strip query params
                for att in result['attachments']:
                    if att.get('filename') == old_filename or old_filename in att.get('url', ''):
                        content = content.replace(match.group(0), att['url'])
                        break
        except Exception as e:
            logger.debug(f"[AdminChat] Could not refresh CDN URL: {e}")

    return content


def _is_forum_channel(channel: Any) -> bool:
    """True only for real forum channels, not media channels.

    discord.py maps GUILD_MEDIA channels to ForumChannel too, so prefer the
    channel type when it is present (see speaker_perms.pin_allowed).
    """
    channel_type = getattr(channel, 'type', None)
    if channel_type is not None:
        return channel_type is discord.ChannelType.forum
    return isinstance(channel, discord.ForumChannel)


def _resolve_forum_tags(channel: Any, tag_names: Any) -> Tuple[List[Any], Optional[str]]:
    """Resolve requested tag names against the forum's available tags."""
    if not tag_names:
        return [], None
    if isinstance(tag_names, str):
        tag_names = [tag_names]
    available = list(getattr(channel, 'available_tags', None) or [])
    by_name = {str(tag.name).lower(): tag for tag in available}
    resolved = []
    for name in tag_names:
        tag = by_name.get(str(name).strip().lower())
        if tag is None:
            names = ", ".join(str(t.name) for t in available) or "(none)"
            return [], f"Unknown forum tag {name!r}. Available tags: {names}"
        resolved.append(tag)
    return resolved, None


async def _create_forum_post_in_channel(
    bot: discord.Client,
    channel: Any,
    title: str,
    content: str,
    tag_names: Any = None,
) -> Dict[str, Any]:
    """Create a forum post in an already-resolved forum channel."""
    title = str(title or '').strip()
    if not title:
        return {"success": False, "error": "title is required to create a forum post"}
    # Discord caps forum post titles at 100 characters.
    if len(title) > 100:
        return {"success": False, "error": f"title is {len(title)} characters; forum post titles are limited to 100"}

    applied_tags, tag_error = _resolve_forum_tags(channel, tag_names)
    if tag_error:
        return {"success": False, "error": tag_error}

    content = await _refresh_cdn_urls(bot, content)
    kwargs: Dict[str, Any] = {"name": title, "content": content}
    if applied_tags:
        kwargs["applied_tags"] = applied_tags
    result = await channel.create_thread(**kwargs)

    # ForumChannel.create_thread returns a ThreadWithMessage (.thread/.message);
    # older call sites in this bot also tolerate a bare thread.
    thread = getattr(result, 'thread', None) or result
    starter = getattr(result, 'message', None)
    thread_id = getattr(thread, 'id', None)
    jump_url = getattr(starter, 'jump_url', None) or getattr(thread, 'jump_url', None)
    out: Dict[str, Any] = {"success": True, "channel_id": str(channel.id), "title": title}
    if thread_id is not None:
        out["thread_id"] = str(thread_id)
    if starter is not None and getattr(starter, 'id', None) is not None:
        out["message_id"] = str(starter.id)
    if jump_url:
        out["jump_url"] = jump_url
    return out


async def _resolve_channel(bot: discord.Client, channel_id: Any):
    channel = bot.get_channel(int(channel_id))
    if not channel:
        channel = await bot.fetch_channel(int(channel_id))
    return channel


async def execute_create_forum_post(bot: discord.Client, params: Dict[str, Any]) -> Dict[str, Any]:
    """Create a forum post (thread) in a forum channel, with content as its first message."""
    channel_id = params.get('channel_id', '')
    title = params.get('title', '')
    content = params.get('content', '')

    if not channel_id or not str(title or '').strip() or not content:
        return {"success": False, "error": "channel_id, title, and content are required"}

    try:
        channel = await _resolve_channel(bot, channel_id)
        if not _is_forum_channel(channel):
            kind = getattr(channel, 'type', type(channel).__name__)
            return {
                "success": False,
                "error": (
                    f"Channel {channel_id} is not a forum channel (type: {kind}); "
                    "use send_message for text channels and threads"
                ),
            }
        return await _create_forum_post_in_channel(bot, channel, title, content, params.get('tag_names'))
    except Exception as e:
        logger.error(f"[AdminChat] Error in create_forum_post: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_send_message(bot: discord.Client, params: Dict[str, Any]) -> Dict[str, Any]:
    """Send a message to a channel, optionally as a reply. Auto-refreshes Discord CDN URLs.

    Forum channels cannot accept plain messages, so a forum target is routed
    to forum-post creation: it requires title, or fails pointing at
    create_forum_post instead of surfacing Discord's raw error.
    """
    channel_id = params.get('channel_id', '')
    content = params.get('content', '')
    reply_to = params.get('reply_to')
    title = params.get('title')

    if not channel_id or not content:
        return {"success": False, "error": "channel_id and content are required"}

    try:
        channel = await _resolve_channel(bot, channel_id)

        if _is_forum_channel(channel):
            if reply_to or not str(title or '').strip():
                return {
                    "success": False,
                    "error": (
                        f"Channel {channel_id} is a forum channel and cannot accept plain messages; "
                        "use create_forum_post (or send_message with title) to create a forum post"
                    ),
                }
            return await _create_forum_post_in_channel(bot, channel, title, content, params.get('tag_names'))

        # Auto-refresh any Discord CDN URLs before sending
        content = await _refresh_cdn_urls(bot, content)

        kwargs = {}
        if reply_to:
            try:
                ref_msg = await channel.fetch_message(int(reply_to))
                kwargs['reference'] = ref_msg
            except Exception:
                pass  # Send without reply if message not found

        msg = await channel.send(content, **kwargs)
        return {
            "success": True,
            "message_id": str(msg.id),
            "jump_url": msg.jump_url
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in send_message: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_edit_message(bot: discord.Client, params: Dict[str, Any]) -> Dict[str, Any]:
    """Edit a bot message."""
    channel_id = params.get('channel_id', '')
    message_id = params.get('message_id', '')
    content = params.get('content', '')

    if not all([channel_id, message_id, content]):
        return {"success": False, "error": "channel_id, message_id, and content are required"}

    try:
        channel = bot.get_channel(int(channel_id))
        if not channel:
            channel = await bot.fetch_channel(int(channel_id))
        msg = await channel.fetch_message(int(message_id))
        if msg.author.id != bot.user.id:
            return {"success": False, "error": "Can only edit bot's own messages"}
        await msg.edit(content=content)
        return {"success": True, "message_id": str(msg.id)}
    except discord.NotFound:
        return {"success": False, "error": "Message not found"}
    except Exception as e:
        logger.error(f"[AdminChat] Error in edit_message: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_delete_message(bot: discord.Client, params: Dict[str, Any]) -> Dict[str, Any]:
    """Delete one or more messages by ID."""
    channel_id = params.get('channel_id', '')
    message_id = params.get('message_id', '')
    message_ids = params.get('message_ids', [])

    if not channel_id:
        return {"success": False, "error": "channel_id is required"}

    # Combine single + list into one list
    ids_to_delete = list(message_ids)
    if message_id:
        ids_to_delete.append(message_id)
    if not ids_to_delete:
        return {"success": False, "error": "message_id or message_ids is required"}

    try:
        channel = bot.get_channel(int(channel_id))
        if not channel:
            channel = await bot.fetch_channel(int(channel_id))
    except Exception as e:
        return {"success": False, "error": f"Could not find channel: {e}"}

    deleted = []
    errors = []
    for mid in ids_to_delete:
        try:
            msg = await channel.fetch_message(int(mid))
            await msg.delete()
            deleted.append(mid)
        except discord.NotFound:
            errors.append(f"{mid}: not found")
        except discord.Forbidden:
            errors.append(f"{mid}: missing permissions")
        except Exception as e:
            errors.append(f"{mid}: {e}")

    result = {"success": True, "deleted": len(deleted), "deleted_ids": deleted}
    if errors:
        result["errors"] = errors
    return result


async def execute_upload_file(bot: discord.Client, params: Dict[str, Any]) -> Dict[str, Any]:
    """Upload a file to a channel."""
    channel_id = params.get('channel_id', '')
    file_path = params.get('file_path', '')
    content = params.get('content', '')

    if not channel_id or not file_path:
        return {"success": False, "error": "channel_id and file_path are required"}

    if not os.path.exists(file_path):
        return {"success": False, "error": f"File not found: {file_path}"}

    try:
        channel = bot.get_channel(int(channel_id))
        if not channel:
            channel = await bot.fetch_channel(int(channel_id))
        file = discord.File(file_path)
        msg = await channel.send(content=content or None, file=file)
        urls = [a.url for a in msg.attachments]
        return {
            "success": True,
            "message_id": str(msg.id),
            "attachment_urls": urls
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in upload_file: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_resolve_user(params: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve a username to a Discord user ID."""
    from scripts.discord_tools import resolve_user as dt_resolve_user

    username = params.get('username', '')
    if not username:
        return {"success": False, "error": "username is required"}

    try:
        user_data = dt_resolve_user(username)
        if not user_data:
            return {"success": False, "error": f"User '{username}' not found"}
        return {
            "success": True,
            "user_id": str(user_data['member_id']),
            "username": user_data.get('username'),
            "display_name": user_data.get('global_name') or user_data.get('server_nick'),
            "mention": f"<@{user_data['member_id']}>"
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in resolve_user: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_query_table(params: Dict[str, Any]) -> Dict[str, Any]:
    """Query any allowed database table with filters."""
    table = params.get('table', '')
    select_cols = params.get('select', '*')
    filters = params.get('filters', {})
    order = params.get('order', '')
    limit = min(params.get('limit', 25), 100)

    if not table:
        return {"success": False, "error": "table is required"}
    if table not in QUERYABLE_TABLES:
        return {"success": False, "error": f"Table '{table}' not allowed. Available: {', '.join(sorted(QUERYABLE_TABLES))}"}

    try:
        resolved_guild_id = _resolve_guild_id(params)
        sb = _get_supabase()
        query = sb.table(table).select(select_cols)

        # Auto-scope guild_id for tables that have it
        GUILD_SCOPED_TABLES = {'discord_messages', 'discord_channels', 'daily_summaries',
                               'shared_posts', 'pending_intros', 'discord_reactions',
                               'discord_reaction_log', 'competitions', 'social_publications',
                               'social_channel_routes', 'topic_editor_runs', 'topics',
                               'topic_sources', 'topic_aliases', 'topic_transitions',
                               'editorial_observations', 'topic_editor_checkpoints',
                               'topic_editor_drafts'}
        if table in GUILD_SCOPED_TABLES and 'guild_id' not in filters:
            if resolved_guild_id:
                query = query.eq('guild_id', resolved_guild_id)

        # Apply filters with operator support
        for col, val in filters.items():
            val_str = str(val)
            if val_str.startswith('gt.'):
                query = query.gt(col, val_str[3:])
            elif val_str.startswith('gte.'):
                query = query.gte(col, val_str[4:])
            elif val_str.startswith('lt.'):
                query = query.lt(col, val_str[3:])
            elif val_str.startswith('lte.'):
                query = query.lte(col, val_str[4:])
            elif val_str.startswith('neq.'):
                query = query.neq(col, val_str[4:])
            elif val_str.startswith('like.'):
                query = query.like(col, val_str[5:])
            elif val_str.startswith('ilike.'):
                query = query.ilike(col, val_str[6:])
            elif val_str.startswith('in.'):
                # Comma-separated list: "in.a,b,c"
                values = val_str[3:].split(',')
                query = query.in_(col, values)
            elif val_str == 'is.null':
                query = query.is_(col, 'null')
            elif val_str == 'not.null':
                query = query.not_.is_(col, 'null')
            else:
                query = query.eq(col, val)

        # Apply ordering
        if order:
            desc = order.startswith('-')
            col_name = order.lstrip('-')
            query = query.order(col_name, desc=desc)

        query = query.limit(limit)
        result = query.execute()

        return {
            "success": True,
            "count": len(result.data),
            "data": result.data,
        }
    except Exception as e:
        logger.error(f"[AdminChat] Error in query_table: {e}", exc_info=True)
        return {"success": False, "error": str(e)}


# ========== Media Tools ==========

MEDIA_DIR = '/tmp/media'
ALLOWED_MEDIA_BINARIES = {'ffmpeg', 'ffprobe', 'python3'}


async def execute_download_media(bot: discord.Client, params: Dict[str, Any]) -> Dict[str, Any]:
    """Download attachments from a Discord message to /tmp/media/."""
    import aiohttp

    message_id = params.get('message_id', '')
    channel_id = params.get('channel_id', '')

    if not message_id or not channel_id:
        return {"success": False, "error": "message_id and channel_id are required"}

    try:
        channel = bot.get_channel(int(channel_id))
        if not channel:
            channel = await bot.fetch_channel(int(channel_id))
        message = await channel.fetch_message(int(message_id))
    except Exception as e:
        return {"success": False, "error": f"Failed to fetch message: {e}"}

    if not message.attachments:
        return {"success": False, "error": "Message has no attachments"}

    out_dir = os.path.join(MEDIA_DIR, str(message_id))
    os.makedirs(out_dir, exist_ok=True)

    downloaded = []
    async with aiohttp.ClientSession() as session:
        for att in message.attachments:
            file_path = os.path.join(out_dir, att.filename)
            try:
                async with session.get(att.url) as resp:
                    if resp.status == 200:
                        with open(file_path, 'wb') as f:
                            f.write(await resp.read())
                        downloaded.append({
                            "filename": att.filename,
                            "path": file_path,
                            "size_bytes": os.path.getsize(file_path),
                            "content_type": att.content_type,
                        })
            except Exception as e:
                downloaded.append({"filename": att.filename, "error": str(e)})

    return {"success": True, "directory": out_dir, "files": downloaded}


async def execute_run_media_command(params: Dict[str, Any]) -> Dict[str, Any]:
    """Run a whitelisted media command (ffmpeg, ffprobe, python3)."""
    import asyncio as _asyncio
    import shlex

    command = params.get('command', '').strip()
    if not command:
        return {"success": False, "error": "command is required"}

    # Validate the binary is allowed
    try:
        parts = shlex.split(command)
    except ValueError as e:
        return {"success": False, "error": f"Invalid command syntax: {e}"}

    binary = os.path.basename(parts[0])
    if binary not in ALLOWED_MEDIA_BINARIES:
        return {"success": False, "error": f"Binary '{binary}' not allowed. Use: {', '.join(sorted(ALLOWED_MEDIA_BINARIES))}"}

    os.makedirs(MEDIA_DIR, exist_ok=True)

    try:
        proc = await _asyncio.create_subprocess_shell(
            command,
            stdout=_asyncio.subprocess.PIPE,
            stderr=_asyncio.subprocess.PIPE,
            cwd=MEDIA_DIR,
        )
        stdout, stderr = await _asyncio.wait_for(proc.communicate(), timeout=300)
        return {
            "success": proc.returncode == 0,
            "return_code": proc.returncode,
            "stdout": stdout.decode(errors='replace')[:4000],
            "stderr": stderr.decode(errors='replace')[:4000],
        }
    except _asyncio.TimeoutError:
        proc.kill()
        return {"success": False, "error": "Command timed out after 5 minutes"}
    except Exception as e:
        return {"success": False, "error": str(e)}


async def execute_list_media_files(params: Dict[str, Any]) -> Dict[str, Any]:
    """List files in the media working directory."""
    sub = params.get('path', '')
    base = os.path.join(MEDIA_DIR, sub) if sub else MEDIA_DIR

    # Prevent directory traversal
    base = os.path.realpath(base)
    if not base.startswith(MEDIA_DIR):
        return {"success": False, "error": "Path must be within /tmp/media/"}

    if not os.path.exists(base):
        return {"success": True, "files": [], "note": "Directory does not exist yet. Download some media first."}

    files = []
    for root, dirs, filenames in os.walk(base):
        for fn in filenames:
            fp = os.path.join(root, fn)
            rel = os.path.relpath(fp, MEDIA_DIR)
            files.append({
                "path": fp,
                "relative": rel,
                "size_bytes": os.path.getsize(fp),
            })

    return {"success": True, "directory": base, "files": files}


# ── Sprint 3: Live Update Social admin inspection tools ──────────────


async def execute_inspect_social_runs(
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Inspect recent live_update_social_runs.

    Access db_handler directly (passed through from bot instance).
    """
    try:
        guild_id = _resolve_guild_id(params)
        terminal_status = params.get("terminal_status")
        mode = params.get("mode")
        limit = min(int(params.get("limit", 20)), 50)

        runs = db_handler.get_recent_social_runs(
            guild_id=guild_id,
            terminal_status=terminal_status,
            mode=mode,
            limit=limit,
        )

        # Summarise for readability
        summary = []
        for r in runs:
            entry = {
                "run_id": r.get("run_id"),
                "topic_id": r.get("topic_id"),
                "platform": r.get("platform"),
                "action": r.get("action"),
                "mode": r.get("mode"),
                "terminal_status": r.get("terminal_status"),
                "draft_text": (
                    r.get("draft_text", "")[:200]
                    if r.get("draft_text")
                    else None
                ),
                "created_at": r.get("created_at"),
                "updated_at": r.get("updated_at"),
            }
            # Include summary of publication outcome
            outcome = r.get("publication_outcome")
            if outcome:
                if isinstance(outcome, dict):
                    entry["publication_outcome_summary"] = {
                        "success": outcome.get("success"),
                        "provider_ref": outcome.get("provider_ref"),
                        "error": outcome.get("error"),
                        "failure_reason": outcome.get("failure_reason"),
                    }
                else:
                    entry["publication_outcome_summary"] = str(outcome)[:200]
            summary.append(entry)

        return {
            "success": True,
            "count": len(summary),
            "filters": {
                "guild_id": guild_id,
                "terminal_status": terminal_status,
                "mode": mode,
            },
            "runs": summary,
        }
    except Exception as e:
        logger.error(
            "[AdminChat] inspect_social_runs failed: %s", e, exc_info=True,
        )
        return {"success": False, "error": str(e)}


async def execute_inspect_social_publication(
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Inspect social publications linked to a live_update_social run."""
    run_id = params.get("run_id", "")
    if not run_id:
        return {"success": False, "error": "run_id is required"}

    try:
        publications = db_handler.get_social_publications_by_run_id(
            run_id=run_id,
        )

        summary = []
        for p in publications:
            summary.append({
                "publication_id": p.get("publication_id"),
                "status": p.get("status"),
                "action": p.get("action"),
                "platform": p.get("platform"),
                "provider_ref": p.get("provider_ref"),
                "provider_url": p.get("provider_url"),
                "media_attached": p.get("media_attached"),
                "media_missing": p.get("media_missing"),
                "last_error": p.get("last_error"),
                "created_at": p.get("created_at"),
                "updated_at": p.get("updated_at"),
            })

        return {
            "success": True,
            "run_id": run_id,
            "count": len(summary),
            "publications": summary,
        }
    except Exception as e:
        logger.error(
            "[AdminChat] inspect_social_publication failed: %s",
            e, exc_info=True,
        )
        return {"success": False, "error": str(e)}


async def execute_log_live_update_feedback(
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Persist a live-update feedback row.

    topic_id and feedback_text are LLM-supplied (topic_id is injected from
    context — the LLM does not pick it). guild_id, admin_user_id, environment,
    and replied_to_message_id are injected from non-LLM context by the agent
    before the tool runs.
    """
    topic_id = params.get('topic_id', '').strip()
    feedback_text = params.get('feedback_text', '').strip()
    disposition = params.get('disposition', '').strip() or None
    verdict = params.get('verdict', '').strip() or None

    if not topic_id:
        return {"success": False, "error": "topic_id is required"}
    if not feedback_text:
        return {"success": False, "error": "feedback_text is required"}

    guild_id = params.get('guild_id')
    admin_user_id = params.get('admin_user_id')
    environment = params.get('environment') or 'prod'
    replied_to_message_id = params.get('replied_to_message_id')

    try:
        feedback = {
            'topic_id': topic_id,
            'guild_id': guild_id,
            'environment': environment,
            'admin_user_id': admin_user_id,
            'feedback_text': feedback_text,
            'replied_to_message_id': replied_to_message_id,
            'disposition': disposition,
            'verdict': verdict,
        }
        row = db_handler.store_live_update_feedback(feedback, environment=environment)
        if row is None:
            return {"success": False, "error": "Feedback storage rejected (write gate or storage unavailable)"}
        return {"success": True, "feedback_id": row.get('feedback_id')}
    except Exception as e:
        logger.error("[AdminChat] log_live_update_feedback failed: %s", e, exc_info=True)
        return {"success": False, "error": str(e)}


async def execute_get_live_update_ground_truth(
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Return the verbatim source messages a live update (topic) was built from.

    topic_id is injected from context — the LLM does not pick it. guild_id and
    environment are injected by the agent loop before the tool runs.
    """
    topic_id = str(params.get('topic_id') or '').strip()
    if not topic_id:
        return {"success": False, "error": "topic_id is required"}
    try:
        limit = max(1, min(int(params.get('limit') or 30), 50))
    except (TypeError, ValueError):
        limit = 30
    guild_id = params.get('guild_id')
    environment = params.get('environment') or 'prod'
    try:
        rows = await asyncio.to_thread(
            db_handler.get_topic_ground_truth,
            topic_id,
            guild_id,
            environment,
            limit,
        )
        return {
            "success": True,
            "topic_id": topic_id,
            "source_count": len(rows or []),
            "ground_truth": rows or [],
        }
    except Exception as e:
        logger.error("[AdminChat] get_live_update_ground_truth failed: %s", e, exc_info=True)
        return {"success": False, "error": str(e)}


# ========== Social-draft review executors (Sprint 2) ==========


def _canon(text: Optional[str]) -> str:
    """Canonicalise draft text for stable equality checks.

    Strips leading/trailing whitespace and collapses every internal whitespace
    run to a single space. Used to compare approved_text vs the persisted
    draft_text at publish time.
    """
    return re.sub(r"\s+", " ", (text or "").strip())


async def execute_develop_social_proposal(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Convert a chosen proposal into a draft on the same run.

    The admin picked a proposal (proposal_index, 1-based) from the run's
    ``proposals`` list. The agent supplies the developed tweet text and
    optional media refs; this flips the run to terminal_status='draft' so
    the standard update/approve/publish loop applies.
    """
    run_id = (params.get("run_id") or "").strip()
    draft_text = params.get("draft_text")
    proposal_index = params.get("proposal_index")
    if not run_id:
        return {"success": False, "code": "missing_run_id"}
    if draft_text is None or not str(draft_text).strip():
        return {"success": False, "code": "missing_draft_text"}
    if proposal_index is None:
        return {"success": False, "code": "missing_proposal_index"}

    try:
        row = db_handler.get_live_update_social_run(run_id)
        if not row:
            return {"success": False, "code": "missing_run"}
        if row.get("terminal_status") != "proposed":
            return {
                "success": False,
                "code": "not_proposed",
                "detail": f"terminal_status={row.get('terminal_status')} — only 'proposed' runs can be developed",
            }
        if row.get("approval_state") == "expired":
            return {"success": False, "code": "expired"}

        proposals = row.get("proposals") or []
        if not proposals:
            return {"success": False, "code": "no_proposals"}
        try:
            proposal_idx = int(proposal_index)
        except (TypeError, ValueError):
            return {"success": False, "code": "bad_proposal_index"}
        if proposal_idx < 1 or proposal_idx > len(proposals):
            return {
                "success": False,
                "code": "proposal_out_of_range",
                "detail": f"proposals has {len(proposals)} item(s)",
            }

        chosen = proposals[proposal_idx - 1]

        if "selected_media" in params:
            selected_media = params.get("selected_media") or []
        else:
            # Default to the chosen proposal's own media refs when present
            # (the propose handler attached the run's resolved media to each
            # idea); fall back to the run-wide selection.
            proposal_media = chosen.get("media_refs") or []
            if proposal_media:
                selected_media = proposal_media
            else:
                selected_media = (row.get("media_decisions") or {}).get("selected", [])

        run_state = RunState.from_row(row)
        handler = _make_draft_handler(db_handler)
        draft_result = await handler(run_state, {"draft_text": draft_text, "selected_media": selected_media})
        if not draft_result.get("ok"):
            return {
                "success": False,
                "code": "draft_persist_failed",
                "detail": draft_result.get("error") or "draft write returned not ok",
            }

        new_revision = int(row.get("revision", 0)) + 1
        rev_ok = db_handler.update_live_update_social_run(
            run_id,
            revision=new_revision,
            approval_state="pending",
            clear_approval=True,
            environment=row.get("environment", "prod"),
        )
        if not rev_ok:
            return {
                "success": False,
                "code": "revision_persist_failed",
                "detail": "revision/approval write returned not ok",
            }

        # Verify the transition actually landed — a concurrent develop could
        # have raced past us, or a failed write left the run non-terminal.
        verify = db_handler.get_live_update_social_run(run_id)
        if not verify or verify.get("terminal_status") != "draft":
            return {
                "success": False,
                "code": "transition_not_verified",
                "detail": f"terminal_status={verify.get('terminal_status') if verify else None}",
            }

        return {
            "success": True,
            "run_id": run_id,
            "proposal_index": proposal_idx,
            "proposal_theme": chosen.get("theme"),
            "proposal_media_strategy": chosen.get("media_strategy"),
            "terminal_status": "draft",
            "revision": new_revision,
            "draft_text": draft_text,
            "approval_state": "pending",
        }
    except Exception as e:
        logger.error("[AdminChat] develop_social_proposal failed for %s: %s", run_id, e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


async def execute_update_social_draft(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Update the draft text on a pending social-review run.

    Resets approval state to pending (any prior approval is cleared). Preserves
    the existing media_decisions.selected list when selected_media is omitted
    (a supplied empty list intentionally clears it).
    """
    run_id = (params.get("run_id") or "").strip()
    new_text = params.get("new_text")
    if not run_id:
        return {"success": False, "code": "missing_run_id"}
    if new_text is None:
        return {"success": False, "code": "missing_new_text"}

    try:
        row = db_handler.get_live_update_social_run(run_id)
        if not row or row.get("terminal_status") == "published":
            return {"success": False, "code": "missing_or_published"}
        if row.get("approval_state") == "expired":
            return {"success": False, "code": "expired"}

        run_state = RunState.from_row(row)

        if "selected_media" in params:
            selected_media = params.get("selected_media") or []
        else:
            selected_media = (row.get("media_decisions") or {}).get("selected", [])

        handler = _make_draft_handler(db_handler)
        await handler(run_state, {"draft_text": new_text, "selected_media": selected_media})

        new_revision = int(row.get("revision", 0)) + 1
        db_handler.update_live_update_social_run(
            run_id,
            revision=new_revision,
            approval_state="pending",
            clear_approval=True,
            environment=row.get("environment", "prod"),
        )

        return {
            "success": True,
            "run_id": run_id,
            "revision": new_revision,
            "draft_text": new_text,
            "approval_state": "pending",
        }
    except Exception as e:
        logger.error("[AdminChat] update_social_draft failed for %s: %s", run_id, e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


async def execute_approve_social_draft(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Record admin approval for a social draft, bound to the current revision.

    Canonicalises the draft and stores it as approved_text so a later publish
    can verify the text has not drifted. Performs a non-blocking check that the
    admin's quote appears in recent DM history; attaches a warning if not.
    """
    run_id = (params.get("run_id") or "").strip()
    quote = params.get("admin_approval_quote") or ""
    if not run_id:
        return {"success": False, "code": "missing_run_id"}
    if not quote.strip():
        return {"success": False, "code": "missing_quote"}

    try:
        row = db_handler.get_live_update_social_run(run_id)
        if not row:
            return {"success": False, "code": "missing_or_published"}
        if row.get("terminal_status") == "published":
            return {"success": False, "code": "missing_or_published"}
        if row.get("approval_state") == "expired":
            return {"success": False, "code": "expired"}

        draft_text = row.get("draft_text") or ""
        if not draft_text.strip():
            return {"success": False, "code": "empty_draft"}

        approved_text_canon = _canon(draft_text)
        now_iso = datetime.now(timezone.utc).isoformat()
        revision = int(row.get("revision", 0))

        # Non-blocking DM quote check — attaches a warning when not found.
        warning: Optional[str] = None
        try:
            admin_user_id = os.getenv("ADMIN_USER_ID")
            if admin_user_id:
                user = await bot.fetch_user(int(admin_user_id))
                dm_channel = getattr(user, "dm_channel", None)
                if dm_channel is None:
                    dm_channel = await user.create_dm()
                needle = _canon(quote).lower()
                haystack_found = False
                if needle:
                    async for past_msg in dm_channel.history(limit=20):
                        hay = _canon(getattr(past_msg, "content", "") or "").lower()
                        if needle in hay:
                            haystack_found = True
                            break
                if not haystack_found:
                    warning = "quote_not_found_in_recent_dm"
        except Exception as e:
            logger.warning(
                "[AdminChat] approve_social_draft quote check failed (non-blocking) for %s: %s",
                run_id, e,
            )
            warning = "quote_not_found_in_recent_dm"

        ok = db_handler.update_live_update_social_run(
            run_id,
            approval_state="approved",
            approved_revision=revision,
            approved_text=approved_text_canon,
            approved_quote=quote,
            approved_at=now_iso,
            environment=row.get("environment", "prod"),
        )
        if not ok:
            return {"success": False, "code": "persist_failed"}

        result: Dict[str, Any] = {
            "success": True,
            "run_id": run_id,
            "approved_revision": revision,
            "approval_state": "approved",
        }
        if warning:
            result["warning"] = warning
        return result
    except Exception as e:
        logger.error("[AdminChat] approve_social_draft failed for %s: %s", run_id, e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


async def execute_publish_social_draft(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Publish a previously-approved social draft.

    Early-returns a refusal code for each precondition. Uses a publish_revision
    TOCTOU stamp + re-fetch to detect concurrent updates between the
    pre-check and the actual publish call. Delegates the external post to
    ``_make_publish_handler(force_publish=True)``.
    """
    run_id = (params.get("run_id") or "").strip()
    if not run_id:
        return {"success": False, "code": "missing_run_id"}

    social_publish_service = getattr(bot, "social_publish_service", None)
    if social_publish_service is None:
        return {"success": False, "code": "service_unavailable"}

    try:
        row = db_handler.get_live_update_social_run(run_id)
        if not row:
            return {"success": False, "code": "missing_or_published"}
        if row.get("terminal_status") == "published":
            return {"success": False, "code": "already_published"}
        if row.get("approval_state") != "approved" or row.get("approved_revision") is None:
            return {"success": False, "code": "no_approval"}
        revision = int(row.get("revision", 0))
        if int(row.get("approved_revision")) != revision:
            return {"success": False, "code": "stale_revision"}
        if _canon(row.get("approved_text")) != _canon(row.get("draft_text")):
            return {"success": False, "code": "text_changed"}

        # TOCTOU stamp: claim this revision for publish, then re-fetch and re-verify.
        db_handler.update_live_update_social_run(
            run_id,
            publish_revision=revision,
            environment=row.get("environment", "prod"),
        )
        row2 = db_handler.get_live_update_social_run(run_id)
        if not row2:
            return {"success": False, "code": "missing_or_published"}
        if row2.get("terminal_status") == "published":
            return {"success": False, "code": "already_published"}
        revision2 = int(row2.get("revision", 0))
        if (
            row2.get("approved_revision") is None
            or int(row2.get("approved_revision")) != revision2
        ):
            return {"success": False, "code": "stale_revision"}
        if int(row2.get("publish_revision") or -1) != revision2:
            return {"success": False, "code": "stale_revision"}
        if _canon(row2.get("approved_text")) != _canon(row2.get("draft_text")):
            return {"success": False, "code": "text_changed"}

        run_state = RunState.from_row(row2)
        handler_params = {
            "draft_text": row2["draft_text"],
            "selected_media": (row2.get("media_decisions") or {}).get("selected", []),
            # Media was understood by the topic editor / develop step; we
            # resolve fresh URLs + durable-upload, but skip re-understanding.
            "skip_media_understanding": True,
            "skip_media_reason": (
                "media already understood during editorial/develop step; "
                "resolve URLs + durable-upload only"
            ),
        }
        publish_handler = _make_publish_handler(
            db_handler=db_handler,
            bot=bot,
            social_publish_service=social_publish_service,
            force_publish=True,
        )
        result = await publish_handler(run_state, handler_params)

        if not result.get("ok"):
            return {
                "success": False,
                "code": "publish_failed",
                "detail": result.get("error") or str(result),
            }

        tweet_url = result.get("provider_url") or (result.get("provider_refs") or [None])[0]
        return {
            "success": True,
            "run_id": run_id,
            "tweet_url": tweet_url,
            "provider_ref": result.get("provider_ref"),
            "final_text": row2["draft_text"],
        }
    except Exception as e:
        logger.error("[AdminChat] publish_social_draft failed for %s: %s", run_id, e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


async def execute_preview_social_draft(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Read-only preview of a social draft's current state."""
    run_id = (params.get("run_id") or "").strip()
    if not run_id:
        return {"success": False, "code": "missing_run_id"}

    try:
        row = db_handler.get_live_update_social_run(run_id)
        if not row:
            return {"success": False, "code": "missing_or_published"}

        selected = (row.get("media_decisions") or {}).get("selected", []) or []
        first = selected[0] if selected else None
        first_url_or_title = None
        if isinstance(first, dict):
            first_url_or_title = first.get("url") or first.get("title")
        elif first is not None:
            first_url_or_title = str(first)

        topic_title = (row.get("topic_summary_data") or {}).get("title")

        return {
            "success": True,
            "run_id": run_id,
            "draft_text": row.get("draft_text"),
            "revision": row.get("revision", 0),
            "approval_state": row.get("approval_state"),
            "approved_revision": row.get("approved_revision"),
            "expires_at": row.get("expires_at"),
            "topic_title": topic_title,
            "media": {
                "count": len(selected),
                "first_url_or_title": first_url_or_title,
            },
        }
    except Exception as e:
        logger.error("[AdminChat] preview_social_draft failed for %s: %s", run_id, e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


async def execute_list_pending_social_drafts(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """List pending review drafts. Uses list_pending_review_social_runs
    (NOT list_open_social_runs, which filters terminal_status IS NULL and would
    exclude rows that have already been transitioned to terminal_status='draft').
    """
    environment = params.get("environment")
    try:
        rows = db_handler.list_pending_review_social_runs(environment=environment)
        now = datetime.now(timezone.utc)
        summary = []
        for r in rows:
            created_at = r.get("created_at")
            age_seconds: Optional[int] = None
            if created_at:
                try:
                    ts = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    age_seconds = int((now - ts).total_seconds())
                except Exception:
                    age_seconds = None
            summary.append({
                "run_id": r.get("run_id"),
                "topic_title": (
                    r.get("topic_summary_data")
                    or r.get("publish_units")
                    or {}
                ).get("title"),
                "revision": r.get("revision", 0),
                "approval_state": r.get("approval_state"),
                "age_seconds": age_seconds,
                "expires_at": r.get("expires_at"),
            })
        return {"success": True, "count": len(summary), "drafts": summary}
    except Exception as e:
        logger.error("[AdminChat] list_pending_social_drafts failed: %s", e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


async def execute_discard_social_draft(
    bot: discord.Client,
    db_handler,
    params: Dict[str, Any],
) -> Dict[str, Any]:
    """Discard a social draft run: set approval_state='expired' + terminal_status='skip'.

    Defaults to requiring a literal confirm token ("discard"). Passing
    ``require_confirmation=False`` bypasses the gate.
    """
    run_id = (params.get("run_id") or "").strip()
    if not run_id:
        return {"success": False, "code": "missing_run_id"}

    require_confirmation = params.get("require_confirmation", True)
    if require_confirmation:
        if params.get("confirm") != "discard":
            return {"success": False, "code": "confirmation_required"}

    try:
        row = db_handler.get_live_update_social_run(run_id)
        if not row:
            return {"success": False, "code": "missing_or_published"}
        if row.get("terminal_status") == "published":
            return {"success": False, "code": "already_published"}

        reason = params.get("reason")
        trace_entries = list(row.get("trace_entries") or [])
        trace_entries.append({
            "event": "tool",
            "tool": "discard_social_draft",
            "ts": datetime.now(timezone.utc).isoformat(),
            "discard_reason": reason,
        })

        ok = db_handler.update_live_update_social_run(
            run_id,
            approval_state="expired",
            terminal_status="skip",
            trace_entries=trace_entries,
            environment=row.get("environment", "prod"),
        )
        if not ok:
            return {"success": False, "code": "persist_failed"}
        return {"success": True, "run_id": run_id}
    except Exception as e:
        logger.error("[AdminChat] discard_social_draft failed for %s: %s", run_id, e, exc_info=True)
        return {"success": False, "code": "exception", "detail": str(e)}


# ========== Tool Executor Dispatcher ==========

async def execute_tool(
    tool_name: str,
    tool_input: Dict[str, Any],
    bot: discord.Client,
    db_handler,
    sharer,
    allowed_tools: Optional[Set[str]] = None,
    requester_id: Optional[int] = None,
    trusted_guild_id: Optional[int] = None,
    dm_channel_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute a tool by name and return the result as a dict."""

    if allowed_tools is not None and tool_name not in allowed_tools:
        return {"success": False, "error": "Permission denied"}

    # Log params for search tools (skip reply/end_turn which are noisy)
    if tool_name not in ("reply", "end_turn"):
        logger.info(f"[AdminChat] Executing tool: {tool_name} {tool_input}")
    else:
        logger.info(f"[AdminChat] Executing tool: {tool_name}")

    trusted_tool_input = dict(tool_input)
    resolved_guild_id = trusted_guild_id if requester_id is not None else None
    visible_channels: Optional[Set[int]] = None

    if requester_id is not None and trusted_guild_id is not None:
        trusted_tool_input['guild_id'] = trusted_guild_id
        if tool_name in {"find_messages", "inspect_message", "get_active_channels", "get_daily_summaries", "get_live_update_status"}:
            visible_channels = await _get_visible_channel_ids(bot, trusted_guild_id, requester_id)
            # Allow the requester to read their own DM with the bot via live=true.
            if dm_channel_id is not None:
                if visible_channels is None:
                    visible_channels = {dm_channel_id}
                else:
                    visible_channels = set(visible_channels) | {dm_channel_id}
    if requester_id is not None and tool_name in {"upsert_wallet_for_user", "resolve_admin_intent", "mute_speaker", "unmute_speaker", "grant_speaker"}:
        trusted_tool_input['admin_user_id'] = requester_id

    if tool_name == "reply":
        return execute_reply(trusted_tool_input)
    elif tool_name == "end_turn":
        return execute_end_turn(trusted_tool_input)
    elif tool_name == "find_messages":
        return await execute_find_messages(
            trusted_tool_input,
            bot,
            visible_channels=visible_channels,
            resolved_guild_id=resolved_guild_id,
        )
    elif tool_name == "inspect_message":
        return await execute_inspect_message(
            trusted_tool_input,
            bot,
            visible_channels=visible_channels,
        )
    elif tool_name == "share_to_social":
        return await execute_share_to_social(
            bot,
            sharer,
            trusted_tool_input,
            guild_id=trusted_guild_id,
        )
    elif tool_name == "reply_to_tweet":
        return await execute_reply_to_tweet(
            bot,
            sharer,
            trusted_tool_input,
            guild_id=trusted_guild_id,
        )
    elif tool_name == "list_social_routes":
        return await execute_list_social_routes(trusted_tool_input)
    elif tool_name == "create_social_route":
        return await execute_create_social_route(trusted_tool_input)
    elif tool_name == "update_social_route":
        return await execute_update_social_route(trusted_tool_input)
    elif tool_name == "delete_social_route":
        return await execute_delete_social_route(trusted_tool_input)
    elif tool_name == "list_payment_routes":
        return await execute_list_payment_routes(db_handler, trusted_tool_input)
    elif tool_name == "create_payment_route":
        return await execute_create_payment_route(db_handler, trusted_tool_input)
    elif tool_name == "update_payment_route":
        return await execute_update_payment_route(db_handler, trusted_tool_input)
    elif tool_name == "delete_payment_route":
        return await execute_delete_payment_route(db_handler, trusted_tool_input)
    elif tool_name == "list_wallets":
        return await execute_list_wallets(db_handler, trusted_tool_input)
    elif tool_name == "list_payments":
        return await execute_list_payments(db_handler, trusted_tool_input)
    elif tool_name == "get_payment_status":
        return await execute_get_payment_status(db_handler, trusted_tool_input)
    elif tool_name == "retry_payment":
        return await execute_retry_payment(bot, db_handler, trusted_tool_input)
    elif tool_name == "hold_payment":
        return await execute_hold_payment(db_handler, trusted_tool_input)
    elif tool_name == "release_payment":
        return await execute_release_payment(bot, db_handler, trusted_tool_input)
    elif tool_name == "cancel_payment":
        return await execute_cancel_payment(db_handler, trusted_tool_input)
    elif tool_name == "initiate_payment":
        return await execute_initiate_payment(bot, db_handler, trusted_tool_input)
    elif tool_name == "initiate_batch_payment":
        return await execute_initiate_batch_payment(bot, db_handler, trusted_tool_input)
    elif tool_name == "query_payment_state":
        return await execute_query_payment_state(db_handler, trusted_tool_input)
    elif tool_name == "query_wallet_state":
        return await execute_query_wallet_state(db_handler, trusted_tool_input)
    elif tool_name == "list_recent_payments":
        return await execute_list_recent_payments(db_handler, trusted_tool_input)
    elif tool_name == "upsert_wallet_for_user":
        return await execute_upsert_wallet_for_user(bot, db_handler, trusted_tool_input)
    elif tool_name == "resolve_admin_intent":
        return await execute_resolve_admin_intent(bot, db_handler, trusted_tool_input)
    elif tool_name == "get_active_channels":
        return await execute_get_active_channels(
            trusted_tool_input,
            visible_channels=visible_channels,
            resolved_guild_id=resolved_guild_id,
        )
    elif tool_name == "get_daily_summaries":
        return await execute_get_daily_summaries(
            trusted_tool_input,
            visible_channels=visible_channels,
            resolved_guild_id=resolved_guild_id,
        )
    elif tool_name == "get_live_update_status":
        return await execute_get_live_update_status(trusted_tool_input)
    elif tool_name == "get_member_info":
        return await execute_get_member_info(db_handler, trusted_tool_input)
    elif tool_name == "update_member_socials":
        return await execute_update_member_socials(db_handler, trusted_tool_input)
    elif tool_name == "mute_speaker":
        return await execute_mute_speaker(bot, db_handler, trusted_tool_input)
    elif tool_name == "unmute_speaker":
        return await execute_unmute_speaker(bot, db_handler, trusted_tool_input)
    elif tool_name == "grant_speaker":
        return await execute_grant_speaker(bot, db_handler, trusted_tool_input)
    elif tool_name == "get_bot_status":
        return await execute_get_bot_status(bot)
    elif tool_name == "search_logs":
        return await execute_search_logs(trusted_tool_input)
    elif tool_name == "send_message":
        return await execute_send_message(bot, trusted_tool_input)
    elif tool_name == "create_forum_post":
        return await execute_create_forum_post(bot, trusted_tool_input)
    elif tool_name == "edit_message":
        return await execute_edit_message(bot, trusted_tool_input)
    elif tool_name == "delete_message":
        return await execute_delete_message(bot, trusted_tool_input)
    elif tool_name == "log_live_update_feedback":
        return await execute_log_live_update_feedback(db_handler, trusted_tool_input)
    elif tool_name == "get_live_update_ground_truth":
        return await execute_get_live_update_ground_truth(db_handler, trusted_tool_input)
    elif tool_name == "upload_file":
        return await execute_upload_file(bot, trusted_tool_input)
    elif tool_name == "resolve_user":
        return await execute_resolve_user(trusted_tool_input)
    elif tool_name == "query_table":
        return await execute_query_table(trusted_tool_input)
    elif tool_name == "download_media":
        return await execute_download_media(bot, trusted_tool_input)
    elif tool_name == "run_media_command":
        return await execute_run_media_command(trusted_tool_input)
    elif tool_name == "list_media_files":
        return await execute_list_media_files(trusted_tool_input)
    elif tool_name == "inspect_social_runs":
        return await execute_inspect_social_runs(db_handler, trusted_tool_input)
    elif tool_name == "inspect_social_publication":
        return await execute_inspect_social_publication(db_handler, trusted_tool_input)
    elif tool_name == "update_social_draft":
        return await execute_update_social_draft(bot, db_handler, trusted_tool_input)
    elif tool_name == "develop_social_proposal":
        return await execute_develop_social_proposal(bot, db_handler, trusted_tool_input)
    elif tool_name == "approve_social_draft":
        return await execute_approve_social_draft(bot, db_handler, trusted_tool_input)
    elif tool_name == "publish_social_draft":
        return await execute_publish_social_draft(bot, db_handler, trusted_tool_input)
    elif tool_name == "preview_social_draft":
        return await execute_preview_social_draft(bot, db_handler, trusted_tool_input)
    elif tool_name == "list_pending_social_drafts":
        return await execute_list_pending_social_drafts(bot, db_handler, trusted_tool_input)
    elif tool_name == "discard_social_draft":
        return await execute_discard_social_draft(bot, db_handler, trusted_tool_input)
    elif tool_name == "search_hivemind":
        # Lazy imports keep admin_chat decoupled from the support feature.
        from src.features.support.tools_support import execute_search_hivemind
        return await execute_search_hivemind(trusted_tool_input)
    elif tool_name == "comfy_workflow":
        from src.features.support.comfy_tools import execute_comfy_workflow
        return await execute_comfy_workflow(trusted_tool_input, bot=bot)
    else:
        return {"success": False, "error": f"Unknown tool: {tool_name}"}
