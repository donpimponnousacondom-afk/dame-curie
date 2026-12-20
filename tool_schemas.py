"""OpenAI-compatible tool schemas for Dame Curie native function calling.

Each entry maps a tool name to a JSON Schema ``parameters`` object. Descriptions
come from the live tool instances at request time so they stay in sync with
``get_description()``.
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Any

from context_tokens import token_count, token_prefix
from conversation_memory import MAX_FACT_TOKENS

logger = logging.getLogger(__name__)


def _obj(
    properties: dict[str, Any],
    required: list[str] | None = None,
    *,
    additional: bool = True,
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": additional,
    }
    if required:
        schema["required"] = required
    return schema


def _str(desc: str = "", **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "string", "description": desc}
    out.update(extra)
    return out


def _bool(desc: str = "") -> dict[str, Any]:
    return {"type": "boolean", "description": desc}


def _int(desc: str = "") -> dict[str, Any]:
    return {"type": "integer", "description": desc}


def _num(desc: str = "") -> dict[str, Any]:
    return {"type": "number", "description": desc}


# parameter schemas only - descriptions are attached from tool.get_description()
CORE_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "send_message", "post_update", "react", "search_messages", "list_channels", "context_status", "search_notes", "search_transcript", "manage_note", "save_lesson", "lookup_user", "web_search",
        "parallel_search", "fetch_url", "shell", "image_generator", "see_image", "see_video",
        "youtube", "send_file", "wait", "no_response", "more_tools", "site_status",
    }
)
TOOL_DISCOVERY_GROUPS: dict[str, frozenset[str]] = {
    "messaging": frozenset(
        {
            "edit_message", "delete_message", "create_poll", "create_invite",
            "forward_message", "typing", "pin_message", "inbox_list", "inbox_act",
        }
    ),
    "media": frozenset(
        {"change_avatar", "send_meme", "send_media", "tts"}
    ),
    "identity": frozenset(
        {"set_nickname", "set_member_nickname", "change_avatar", "change_presence"}
    ),
    "servers": frozenset(
        {
            "join_server", "server_setup", "leave_server", "list_servers",
            "list_admin_servers", "create_category", "create_channel", "edit_channel",
            "delete_channel", "set_channel_permissions", "edit_server", "manage_emoji",
        }
    ),
    "moderation": frozenset(
        {
            "kick_member", "ban_member", "unban_member", "list_bans", "timeout_member",
            "manage_role", "purge_messages", "set_member_nickname", "voice_mod",
            "lock_channel", "audit_log", "pin_message",
        }
    ),
    "voice": frozenset(
        {"join_vc", "vc_status", "vc_where", "leave_vc", "voice_mod", "tts"}
    ),
    "workflow": frozenset(
        {
            "set_activity", "sleep", "clear_sleep", "update_base_personality",
            "update_server_prompt", "guide", "spawn_background", "usage", "manage_plugin",
        }
    ),
    "games": frozenset(
        {"chess_start", "chess_move", "chess_state", "chess_resign"}
    ),
    "plugins": frozenset({"manage_plugin"}),
}

TOOL_PARAMETERS: dict[str, dict[str, Any]] = {
    "image_generator": _obj(
        {
            "prompt": _str("Describe the scene or the changes to make."),
            "image": _str(
                "URL, data URI or saved path. Up to four references as a JSON list or comma-separated string. "
                "An empty string or empty JSON list ignores attachments."
            ),
            "auto_send": {
                "type": "boolean",
                "default": False,
                "description": "Post immediately after saving.",
            },
        },
        ["prompt"],
        additional=False,
    ),
    "react": _obj({"emoji": _str("Emoji or custom emoji name")}, ["emoji"]),
    "edit_message": _obj(
        {
            "message_id": _str("Message ID to edit"),
            "content": _str("New message content"),
        },
        ["message_id", "content"],
    ),
    "delete_message": _obj(
        {
            "message_id": _str("Message ID to delete"),
            "channel_id": _str("Optional channel ID if not the current channel"),
        },
        ["message_id"],
    ),
    "change_presence": _obj(
        {"status": _str("online | idle | dnd | invisible")},
        ["status"],
    ),
    "set_activity": _obj(
        {
            "text": _str("Activity or custom status text"),
            "type": _str("playing | watching | listening | competing | custom"),
            "elapsed": _str("Optional elapsed time (for custom status)"),
        },
        ["text"],
    ),
    "create_poll": _obj(
        {
            "question": _str("Poll question"),
            "options": _str("Comma-separated options"),
            "duration_hours": _num("Optional poll duration in hours"),
        },
        ["question", "options"],
    ),
    "create_invite": _obj(
        {
            "max_uses": _int("Max uses (default 1)"),
            "max_age": _int("Max age in seconds"),
        }
    ),
    "join_server": _obj(
        {
            "invite": _str(
                "The exact invite the user provided: a full URL "
                "(https://discord.gg/xyz, https://discord.com/invite/xyz) "
                "or the bare code. Never substitute a different invite."
            )
        },
        ["invite"],
    ),
    "server_setup": _obj(
        {
            "server": _str(
                "Server name or numeric ID. Omit to set up the current server."
            ),
            "preferences": _str(
                "Optional steer for which options to take, e.g. "
                "'only AI and coding stuff, no ping roles'"
            ),
            "list_only": _bool(
                "True to list the available roles/channels without picking any"
            ),
        }
    ),
    "leave_server": _obj(
        {"server": _str("Server name or numeric ID to leave")},
        ["server"],
    ),
    "lookup_user": _obj(
        {
            "user_id": _str(
                "Numeric user ID or @mention. Returns bio/about me, banner, accent color, "
                "guild roles/nickname, account creation date, avatar, and voice status."
            )
        },
        ["user_id"],
    ),
    "manage_plugin": _obj(
        {
            "action": _str("Action to perform: 'list', 'enable', 'disable', 'status'"),
            "plugin": _str("Plugin name (e.g. 'checkers')"),
            "user_id": _str("Optional target user ID or @mention (defaults to caller)"),
            "is_global": _bool(
                "Whether to enable/disable plugin globally across all users (admin only)"
            ),
        },
        ["action"],
    ),
    "context_status": _obj({}),
    "manage_note": _obj(
        {
            "action": _str("Save an admin fact. Learn records your own tested solution globally. Replace or retire a visible global or shared note by ID.", enum=["save", "replace", "retire", "learn"]),
            "note_id": _str("Full ID from search_notes. Required for replace and retire. For learn, supply only to revise your own matching lesson."),
            "content": _str(f"Current fact or reusable lesson, up to {MAX_FACT_TOKENS} tokens. Omit for retire."),
        },
        ["action"],
        additional=False,
    ),
    "save_lesson": _obj(
        {
            "content": _str(
                f"Up to {MAX_FACT_TOKENS} tokens. Start with the public hostname or local program and the task. "
                "Give the exact working options you verified, then what failed."
            ),
            "lesson_id": _str("Only for a revision. Use the full lesson_id from search_notes."),
        },
        ["content"],
        additional=False,
    ),
    "search_transcript": _obj(
        {
            "channel_id": _str("Channel or thread ID for older posts in that room. Omit for readable server rooms or this DM."),
            "author": _str("Exact Discord ID or part of the stored display name."),
            "query": _str("Literal words in retained message text, case insensitive."),
            "after": _str("First local date to include, YYYY-MM-DD."),
            "before": _str("First local date to exclude, YYYY-MM-DD."),
            "around_id": _str("Open this message with parent, replies and neighbors. Combine only with channel_id and limit."),
            "limit": _int("Number of posts, 1 to 15. Default 5."),
            "offset": _int("Continue the same search from this match. Default 0."),
        },
        additional=False,
    ),
    "search_notes": _obj(
        {
            "query": _str("Name or literal phrase from a saved note. Case insensitive."),
            "before": _str("Optional exclusive local date YYYY-MM-DD. Uses the last cited post or the save date."),
            "offset": _int("Optional offset for the next page of the same search. Default 0."),
        },
        ["query"],
        additional=False,
    ),
    "list_channels": _obj(
        {
            "query": _str("Optional part of a channel or active thread name."),
            "offset": _int("Start at this result, counting from 0. Pages contain up to 50 rooms."),
        },
    ),
    "search_messages": _obj(
        {
            "channel_id": _str("Channel or thread ID in this server. Use alone for its latest posts. Omit for here."),
            "query": _str("Literal words in a recent page, including footers. Alone this checks recent pages across the server."),
            "author_id": _str("Discord author ID in the selected channel, or here when channel_id is absent."),
            "before_id": _str("Earlier page in the selected channel. Keep channel_id and other filters when paging."),
            "limit": _int("Number of results, 1 to 25 (default 5)"),
        },
        additional=False,
    ),
    "set_nickname": _obj(
        {"nickname": _str("New nickname, or 'reset' to clear")},
        ["nickname"],
    ),
    "forward_message": _obj(
        {
            "message_id": _str("Message ID to forward"),
            "channel_id": _str("Destination channel ID"),
        },
        ["message_id", "channel_id"],
    ),
    "typing": _obj({}),
    "list_servers": _obj({}),
    "list_admin_servers": _obj(
        {
            "guild_id": _str("Optional server ID for one-server detail"),
        }
    ),
    "create_category": _obj(
        {
            "name": _str("Category name"),
            "position": _int("Optional position"),
        },
        ["name"],
    ),
    "create_channel": _obj(
        {
            "name": _str("Channel name"),
            "type": _str("text or voice"),
            "kind": _str("Alias for type: text or voice"),
            "category_id": _str("Optional parent category ID"),
            "topic": _str("Optional channel topic"),
        },
        ["name"],
    ),
    "edit_channel": _obj(
        {
            "channel_id": _str("Channel ID"),
            "name": _str("New name"),
            "category_id": _str("New parent category ID"),
            "category_name": _str("New parent category name"),
            "topic": _str("New topic"),
            "slowmode_seconds": _int("Slowmode delay in seconds (0 to disable)"),
            "nsfw": _bool("Whether the channel is NSFW"),
            "position": _int("New position"),
        },
        ["channel_id"],
    ),
    "delete_channel": _obj(
        {
            "channel_id": _str("Channel or category ID"),
            "confirm_name": _str("Exact name confirmation"),
        },
        ["channel_id", "confirm_name"],
    ),
    "kick_member": _obj(
        {
            "user_id": _str("User ID or @mention to kick"),
            "reason": _str("Optional audit-log reason"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "ban_member": _obj(
        {
            "user_id": _str("User ID or @mention to ban"),
            "reason": _str("Optional audit-log reason"),
            "delete_message_seconds": _str(
                "Optional 0-604800 seconds of messages to delete"
            ),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "unban_member": _obj(
        {
            "user_id": _str("User ID to unban"),
            "reason": _str("Optional audit-log reason"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id"],
    ),
    "list_bans": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "limit": _int("Max bans to list (default 20)"),
        }
    ),
    "timeout_member": _obj(
        {
            "user_id": _str("User ID or @mention"),
            "duration": _str("e.g. 10m, 1h, 1d; 0/clear to remove"),
            "reason": _str("Optional audit-log reason"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id", "duration"],
    ),
    "manage_role": _obj(
        {
            "action": _str("list | create | edit | delete | add | remove"),
            "guild_id": _str("Optional server ID"),
            "name": _str("Role name (create/edit/lookup)"),
            "role_id": _str("Role ID"),
            "user_id": _str("Member for add/remove"),
            "color": _str("Optional hex color"),
            "hoist": _bool("Display separately"),
            "mentionable": _bool("Allow @role mentions"),
            "permissions": _str("Comma-separated Discord permission names"),
            "confirm_name": _str("Exact role name required to delete"),
        },
        ["action"],
    ),
    "purge_messages": _obj(
        {
            "limit": _int("How many recent messages to delete (1-100, default 20)"),
            "channel_id": _str("Optional channel ID"),
            "user_id": _str("Optional author filter"),
        }
    ),
    "pin_message": _obj(
        {
            "message_id": _str("Message ID to pin or unpin"),
            "channel_id": _str("Optional channel ID"),
            "unpin": _bool("True to unpin instead of pin"),
        },
        ["message_id"],
    ),
    "set_member_nickname": _obj(
        {
            "user_id": _str("Member to nick"),
            "nickname": _str("New nickname, or reset to clear"),
            "guild_id": _str("Optional server ID"),
        },
        ["user_id", "nickname"],
    ),
    "voice_mod": _obj(
        {
            "action": _str("mute | unmute | deafen | undeafen | move | disconnect"),
            "user_id": _str("Member in voice"),
            "channel_id": _str("Voice channel ID for move"),
            "guild_id": _str("Optional server ID"),
        },
        ["action", "user_id"],
    ),
    "lock_channel": _obj(
        {
            "channel_id": _str("Optional channel ID (defaults to current)"),
            "unlock": _bool("True to unlock"),
        }
    ),
    "set_channel_permissions": _obj(
        {
            "channel_id": _str("Channel ID"),
            "target": _str("Role ID, user ID, or everyone"),
            "allow": _str("Comma pairs like send_messages=false,view_channel=true"),
            "reset": _bool("True to clear that overwrite"),
        },
        ["channel_id", "target"],
    ),
    "edit_server": _obj(
        {
            "name": _str("New server name"),
            "description": _str("New server description"),
            "guild_id": _str("Optional server ID"),
        }
    ),
    "audit_log": _obj(
        {
            "guild_id": _str("Optional server ID"),
            "limit": _int("Entries to read (default 10)"),
        }
    ),
    "manage_emoji": _obj(
        {
            "action": _str("list | create | delete"),
            "name": _str("Emoji name"),
            "url": _str("Public image URL for create"),
            "emoji_id": _str("Emoji ID for delete"),
            "guild_id": _str("Optional server ID"),
        },
        ["action"],
    ),
    "change_avatar": _obj(
        {"url": _str("Direct image URL (jpg/png/gif/webp)")},
        ["url"],
    ),
    "guide": _obj(
        {
            "goal": _str(
                "Short description of what the user wants built (e.g. 'coop neural worm maze with backend sync'). Used as thread title and to tailor the 5 clarifying questions."
            ),
        },
    ),
    "spawn_background": _obj(
        {
            "goal": _str(
                "What the background job should build/do. Required."
            ),
            "context": _str(
                "Extra spec for the job: requirements, style, constraints. Optional."
            ),
        },
        ["goal"],
        additional=False,
    ),
    "web_search": _obj(
        {
            "query": _str("Search query"),
            "max_results": _int("Optional result limit"),
            "engine": _str("Optional search engine hint"),
        },
        ["query"],
    ),
    "parallel_search": _obj(
        {
            "objective": _str(
                "The search goal in one standalone sentence. Name the key entity or topic."
            ),
            "search_queries": {
                "type": "array",
                "items": {"type": "string"},
                "minItems": 1,
                "maxItems": 3,
                "description": (
                    "1 to 3 keyword queries of 3 to 6 words. Name the key entity or topic in each. "
                    "Vary names, synonyms or angles. No sentences and no site: operators."
                ),
            },
        },
        ["objective", "search_queries"],
    ),
    "post_update": _obj(
        {"content": _str("A brief plan, finding or next step for the current chat.")},
        ["content"],
    ),
    "send_message": _obj(
        {
            "channel_id": _str(
                "Optional channel ID or DM recipient user ID to send to. If omitted, sends to current channel."
            ),
            "content": _str("Message text (Discord markdown OK)"),
            "reply": _bool(
                "Discord quote-reply (the quoted-parent UI). Default true. "
                "Pass false only for a standalone line with no quote. Keep it "
                "on when the room has moved on, several people are talking, "
                "or you are answering an older line."
            ),
            "reply_to": _str(
                "Optional short quote or who said it, like nah or alice. Not an id."
            ),
        },
        ["content"],
    ),
    # NOTE: no more `explanation_log` tool. Reasoning now rides inside every
    # tool call via the auto-injected `explanation` param (see build_openai_tools
    # above and tool_registry.record_explanation). Plain chat goes through
    # send_message, which itself carries a explanation field.
    "no_response": _obj({}),
    "more_tools": _obj(
        {
            "group": _str(
                "Optional tools to add for the next response turn.",
                enum=sorted(TOOL_DISCOVERY_GROUPS),
            )
        },
        ["group"],
        additional=False,
    ),
    "send_file": _obj(
        {
            "filename": _str("File name with extension"),
            "content": _str("File contents (text or base64)"),
            "encoding": _str("text or base64"),
            "path": _str("Optional existing on-disk path instead of content"),
            "caption": _str(
                "Optional text posted in the same message as the attachment, not separately "
                "(max 2000 characters on Discord)"
            ),
        }
    ),
    "shell": _obj(
        {
            "command": _str(
                "Bash command to run directly inside the bot container. Multiline "
                "scripts are allowed. To write a file: cat << 'EOF' > path/file.py "
                "then the body then a line containing only EOF. Put `> file` on "
                "the opener line, not after EOF."
            ),
            "files": _str("Optional comma-separated files to attach after the command"),
        },
        ["command"],
    ),
    "fetch_url": _obj(
        {
            "url": _str("URL to fetch"),
            "max_content_tokens": _int("Text preview in tokens. Optional integer from 1 to 4096, default 4096."),
        },
        ["url"],
    ),
    "see_image": _obj(
        {
            "url": _str(
                "Image or GIF URL to look at: a direct jpg/png/gif/webp, "
                "a Discord CDN link, or a Tenor/Giphy/imgur GIF page"
            )
        },
        ["url"],
    ),
    "see_video": _obj(
        {
            "url": _str(
                "Direct mp4/webm/mov video URL to inspect with ffmpeg-derived "
                "frames; use youtube for YouTube links"
            )
        },
        ["url"],
    ),
    "youtube": _obj(
        {
            "url": _str(
                "YouTube video, channel, playlist, or search URL. "
                "Handles like @name also work."
            ),
            "query": _str("Optional YouTube search if url is omitted"),
            "limit": _int(
                "Optional max videos for channel/playlist/search (default 15)"
            ),
            "timestamps": _str("Optional comma-separated timestamps for frames"),
            "max_transcript_tokens": _int("Caption limit in tokens, 64 to 6144. Default 4096."),
            "lang": _str("Optional caption language (default en)"),
        },
    ),
    "send_meme": _obj({"subreddit": _str("Optional subreddit name (e.g. me_irl)")}),
    "send_media": _obj(
        {
            "url": _str("Direct media URL to attach"),
            "caption": _str(
                "Optional text posted in the same message as the attachment, not separately "
                "(max 2000 characters on Discord)"
            ),
        },
        ["url"],
    ),
    "tts": _obj(
        {
            "text": _str("Text to speak"),
        },
        ["text"],
    ),
    "inbox_list": _obj({}),
    "inbox_act": _obj(
        {
            "action": _str(
                "accept, decline, dismiss, or read (read demotes a notice "
                "without clearing it)"
            ),
            "item_id": _str("Inbox item id, e.g. friend_123"),
            "user_id": _str("Requester Discord id if item_id is omitted"),
        },
        ["action"],
    ),
    "join_vc": _obj(
        {
            "voice_channel_id": _str(
                "Numeric Discord voice channel id (snowflake, not a planner channel number)"
            ),
            "channel_name": _str("Voice channel name in the current server"),
            "user_id": _str("Join this user's current voice channel"),
        },
    ),
    "vc_status": _obj({}),
    "site_status": _obj(
        {"site": _str("Folder name of the site in the authoring root")}, ["site"]
    ),
    "vc_where": _obj(
        {"user_id": _str("Numeric user ID or @mention")},
        ["user_id"],
    ),
    "leave_vc": _obj({}),
    "wait": _obj(
        {"seconds": _num("Pause this tool batch (default 2, max 10)")},
    ),
    "sleep": _obj(
        {"duration_minutes": _int("Sleep window in minutes (1-60, default 30)")},
    ),
    "clear_sleep": _obj({}),
    "update_base_personality": _obj(
        {"text": _str("New base personality (100-2000 chars)")},
        ["text"],
    ),
    "update_server_prompt": _obj(
        {
            "text": _str("New prompt. Use empty text or '__CLEAR__' to clear it."),
            "server_id": _str("Optional server id or 'DM'. Defaults to the current server or DM."),
        },
        ["text"],
    ),
    # ---- Chess (Dame Curie plays real chess himself against a chosen opponent) --
    "chess_start": _obj(
        {
            "opponent": _str(
                "Who plays against this bot: a mention, Discord user id, or "
                "display name. Omit to play the person who asked, or the "
                "single @mentioned human in the message."
            ),
            "bot_side": _str(
                "white | black | auto (default white). The side this bot plays. "
                "The opponent gets the other colour."
            ),
        }
    ),
    "chess_move": _obj(
        {
            "move": _str(
                "The move to play, in SAN (e4, Nf3, O-O, exd5, Qh5) or UCI "
                "(e2e4, e7e8q). On the player's turn this is THEIR move. On "
                "this bot's turn this is the move YOU chose - pick it from the "
                "annotated legal-move list in the previous result. There is no "
                "engine playing for you; omitting move on your own turn just "
                "returns the position again."
            ),
        }
    ),
    "chess_state": _obj({}),
    "chess_resign": _obj(
        {
            "side": _str(
                "who resigns: this bot's name | player (optional; default player)"
            ),
        }
    ),
    "usage": _obj({}),
}


# ---------------------------------------------------------------------------
# Result contract
# ---------------------------------------------------------------------------
# The model had no way to know whether a tool hands its output back. That
# ignorance cost us real turns: it would answer *before* web_search returned
# ("here's what I found: ...") because it assumed the call was fire-and-forget,
# and it would sit waiting for a second turn after `react`/`typing`, which
# never produce one, leaving the channel silent.
#
# These three sets are the single source of truth. build_openai_tools() stamps
# the matching one-line contract onto every tool description, the system prompt
# lists tools grouped by contract, and bot.py imports RESULT_TOOL_NAMES to
# decide whether a batch loops back for another model turn. Add a new tool to
# exactly one set - the prompt, the schema, and the dispatch loop all follow.

# Tools whose output is fed back to the model in a fresh turn.
RESULT_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "post_update",
        "image_generator",
        "lookup_user",
        "manage_plugin",
        "context_status",
        "search_notes",
        "search_transcript",
        "manage_note",
        "save_lesson",
        "search_messages",
        "list_channels",
        "create_invite",
        "join_server",
        "leave_server",
        "server_setup",
        "create_poll",
        "forward_message",
        "edit_message",
        # change_avatar returns a bare success ack ("Avatar changed
        # successfully"). Without a follow-up turn a model that calls only
        # this leaves the turn silent - the user sees the new avatar and no
        # text at all.
        "change_avatar",
        "list_servers",
        "guide",
        "web_search",
        "parallel_search",
        "fetch_url",
        "see_image",
        "see_video",
        "youtube",
        "shell",
        "site_status",
        "list_admin_servers",
        "create_category",
        "create_channel",
        "edit_channel",
        "delete_channel",
        "kick_member",
        "ban_member",
        "unban_member",
        "list_bans",
        "timeout_member",
        "manage_role",
        "purge_messages",
        "pin_message",
        "set_member_nickname",
        "voice_mod",
        "lock_channel",
        "set_channel_permissions",
        "edit_server",
        "audit_log",
        "manage_emoji",
        "send_file",
        "send_meme",
        "send_media",
        "inbox_list",
        "inbox_act",
        "join_vc",
        "vc_status",
        "vc_where",
        "leave_vc",
        # set_activity gets a follow-up so the model can react to its own
        # status change. change_presence deliberately does NOT - that one is
        # the online/idle/dnd dot the user just set, and a follow-up turn
        # would race to undo it.
        "set_activity",
        "update_base_personality",
        "update_server_prompt",
        # more_tools expands the selected group for the following model turn.
        "more_tools",
        # chess + usage return data the model needs a follow-up turn to react to.
        "chess_start",
        "chess_move",
        "chess_state",
        "chess_resign",
        "usage",
        # spawn_background hands the job id back so the live turn can ack it
        # by name, then ends (the detached job delivers the real answer later).
        "spawn_background",
    }
)

# Tools that end the turn outright. Nothing after them runs, and there is no
# follow-up turn unless a RESULT tool shared the same batch.
TURN_ENDING_TOOL_NAMES: frozenset[str] = frozenset(
    {"send_message", "no_response", "sleep"}
)

# Plugin tools that declared ``returns_result = True``. Plugin names cannot live
# in the static set above - they are discovered at import time - and without
# this every plugin tool got the "returns nothing" contract, so the dispatch
# loop ended the turn and the plugin's output was never read by the model.
# Populated by PluginManager on load.
_PLUGIN_RESULT_TOOL_NAMES: set[str] = set()


def set_plugin_result_tools(names: set[str] | frozenset[str] | None) -> None:
    """Register which plugin tools hand their output back to the model."""
    _PLUGIN_RESULT_TOOL_NAMES.clear()
    for name in names or ():
        text = str(name or "").strip()
        if text:
            _PLUGIN_RESULT_TOOL_NAMES.add(text)


def returns_result(name: str) -> bool:
    """Whether ``name`` hands its output back for a follow-up turn."""
    return name in RESULT_TOOL_NAMES or name in _PLUGIN_RESULT_TOOL_NAMES


# One line per contract class, appended to the tool's description so the model
# reads it in the same place it reads the parameters. Kept short on purpose -
# this text is paid for on every single request, for every single tool.
_CONTRACT_RESULT = " [returns output]"
_CONTRACT_ENDING = " [ends the turn]"
_CONTRACT_SILENT = " [returns nothing]"


def result_contract(name: str) -> str:
    """The one-line result contract appended to `name`'s description."""
    if returns_result(name):
        return (
            " [returns help or a saved image. auto_send=true with __IMAGE_SENT__ means already delivered]"
            if name == "image_generator" else _CONTRACT_RESULT
        )
    if name in TURN_ENDING_TOOL_NAMES:
        return _CONTRACT_ENDING
    return _CONTRACT_SILENT


def contract_groups(names: list[str]) -> dict[str, list[str]]:
    """Split `names` into the three contract buckets, order preserved."""
    groups: dict[str, list[str]] = {"result": [], "ending": [], "silent": []}
    for name in names:
        if returns_result(name):
            groups["result"].append(name)
        elif name in TURN_ENDING_TOOL_NAMES:
            groups["ending"].append(name)
        else:
            groups["silent"].append(name)
    return groups


# Each tool gets the `explanation` argument. It gives the reason for the call
# in one sentence. It is not the model's reasoning channel. Do not name it
# `reasoning`: that name made models write <reasoning> tags into content.
# See tool_registry.py.
EXPLANATION_PARAM: dict[str, Any] = {
    "type": "string",
    "description": (
        "Give the reason in one sentence. This does not send a chat message."
    ),
}


def image_model_choices(config: Any) -> dict[str, str]:
    """Keep the text catalog, native schema and executor on the same operator-approved IDs."""
    models = getattr(config, "IMAGE_GEN_MODELS", None)
    default = getattr(config, "IMAGE_GEN_MODEL", "")
    if not isinstance(models, dict) or default not in models:
        return {}
    if getattr(config, "IMAGE_GEN_ALLOW_MODEL_SELECTION", False):
        return models
    return {default: models[default]}


def image_features(config: Any, model: str) -> frozenset[str]:
    """Return only the features that the operator enabled for this exact image model."""
    table = getattr(config, "IMAGE_GEN_FEATURES", None)
    names = table.get(model) if isinstance(table, dict) else None
    return frozenset(names) if isinstance(names, list) else frozenset()


def image_model_catalog(config: Any) -> str:
    """Keep model selection and supported options identical in the catalog and the guide."""
    models = image_model_choices(config)
    if not models:
        return "No image models are configured. Set IMAGE_GEN_MODELS and IMAGE_GEN_MODEL."
    lines = [
        f"Use the requested model or choose by task. Pass its full ID. Omit model for {config.IMAGE_GEN_MODEL}."
        if len(models) > 1 else "The operator selects the image model."
    ]
    for model, guidance in models.items():
        features = image_features(config, model)
        options = [f"output_format={fmt}" for fmt in sorted(features & {"svg", "gif"})]
        if "markup" in features:
            options.append("markup")
        suffix = f" ({', '.join(options)})" if options else ""
        lines.append(f"{model}{suffix}: {guidance}")
    return "\n".join(lines)


class ImageGuide(str):
    """Give the current turn the instructions and keep only a receipt in history."""

    SUMMARY = "Read image help. No image was created or sent."

    @classmethod
    def for_profile(cls, config: Any) -> ImageGuide:
        """Explain only the options available to the current image tool."""
        models = image_model_choices(config)
        features = {name for model in models for name in image_features(config, model)}
        lines = [
            cls.SUMMARY,
            "If asked to create or edit, call image_generator again with a nonempty prompt. "
            "Specify subject, composition, style and lighting. Quote exact lettering. "
            "Describe each reference by number, what to change and what to preserve.",
            'Omit image to use attached stills. Use image="" to start from scratch. '
            "Use PNG, JPEG or WebP references. "
            "For specific inputs, pass a URL, saved path, data URI or a JSON list of up to four references.",
        ]
        if "gif" in features:
            lines.extend((
                'For animation use output_format="gif" with text or stills. '
                'Describe the motion and camera. Try "The robot raises one hand, waves and returns to its starting pose. '
                'Keep the camera and background still. Loop smoothly."',
                "GIF timing is optional. GPT Image 2.6 defaults to 9 frames at 200 ms each (1.8 s). "
                "Choose frame_count from 2 to 16 and frame_duration_ms from 20 to 2000. "
                "The API rounds delays to the nearest 10 ms. "
                "For a 1.2 s loop use frame_count=12 and frame_duration_ms=100.",
            ))
        if "svg" in features:
            lines.append(
                'Use output_format="svg" for static editable paths and shapes. '
                "Specify colors and layout."
            )
        if "markup" in features:
            lines.append("For markup, supply a transparent PNG overlay the same size as the first input image.")
        lines.extend((
            "Omit unused options. Leave quality and size to the operator. "
            "Share the result once via send_file or a preview link, unless auto_send=true already posted it.",
            image_model_catalog(config),
        ))
        return cls("\n".join(lines))


def _image_properties(config: Any) -> dict[str, Any]:
    """Advertise the union of enabled arguments. Execution checks the selected model."""
    properties: dict[str, Any] = {}
    models = image_model_choices(config)
    if len(models) > 1:
        properties["model"] = _str("Exact model ID with prefix.", enum=list(models))
    features = {name for model in models for name in image_features(config, model)}
    formats = sorted(features & {"gif", "svg"})
    if formats:
        instructions = ["Omit for default output."]
        if "svg" in formats:
            instructions.append("svg for editable vectors from text or raster images.")
        if "gif" in formats:
            instructions.append("gif from text or stills. Describe motion and loop. See help for timing.")
        properties["output_format"] = _str(" ".join(instructions), enum=formats)
    if "gif" in features:
        properties["frame_count"] = _int("GIF only. Number of frames.")
        properties["frame_duration_ms"] = _int("GIF only. Milliseconds per frame.")
    if "markup" in features:
        properties["markup"] = _str(
            "Edit only: a local path or URL of a transparent PNG annotation layer for the first "
            "input image. It must have the same width and height as that image."
        )
    return properties


DEFAULT_TOOL_DESCRIPTION_TOKENS = 512


def build_openai_tools(
    tools: dict[str, Any],
    *,
    allowed_names: set[str] | None = None,
    disabled_names: set[str] | None = None,
    max_description_tokens: int = DEFAULT_TOOL_DESCRIPTION_TOKENS,
) -> list[dict[str, Any]]:
    """Build OpenAI ``tools`` payload from live tool instances.

    Every tool gets an auto-injected `explanation` parameter on top of whatever
    it declared in TOOL_PARAMETERS. The explanation lives INSIDE the tool call now -
    there is no standalone explanation_log tool anymore. If you add a new tool,
    you do nothing special: it gets explanation for free. Stop forgetting.

    Every description also gets its result contract appended (see
    result_contract) so the model knows, per tool, whether the output comes
    back to it. The contract is added AFTER the description is truncated, so
    a long description can never eat the part that changes the model's plan.
    """
    if max_description_tokens < 1:
        raise ValueError("The tool description limit must be positive")
    disabled = disabled_names or set()
    out: list[dict[str, Any]] = []
    for name, tool in tools.items():
        if name in disabled:
            continue
        if allowed_names is not None and name not in allowed_names:
            continue
        try:
            desc = str(tool.get_description() or "").strip()
        except Exception:
            desc = name
        desc = token_prefix(desc, max_description_tokens, "…")
        desc = (desc or name) + result_contract(name)
        declared = TOOL_PARAMETERS.get(name)
        if declared is None:
            # Drop-in plugins are discovered at runtime, so their schemas
            # cannot live in this module's static registry. Let a plugin
            # provide the same get_parameters() contract as built-in tools;
            # otherwise retain a permissive empty object for legacy plugins.
            getter = getattr(tool, "get_parameters", None)
            try:
                declared = getter() if callable(getter) else None
            except Exception:
                declared = None
        if not isinstance(declared, dict) or declared.get("type") != "object":
            declared = {
                "type": "object",
                "properties": {},
                "additionalProperties": True,
            }
        params = dict(declared)
        raw_props = params.get("properties")
        props = dict(raw_props) if isinstance(raw_props, dict) else {}
        if name == "image_generator":
            config = getattr(getattr(tool, "bot", None), "config", None)
            props.update(_image_properties(config))
        # `explanation` is the first property and the first required name.
        # The prompt tells the model to write it first; the schema must agree.
        props = {"explanation": props.pop("explanation", EXPLANATION_PARAM), **props}
        params["properties"] = props
        # explanation is ALWAYS required - no exceptions, no "terse on a trivial
        # call" carve-out. If the model thinks before it acts, we want the
        # trace. If it skips explanation, the provider rejects the call instead
        # of silently dropping it (which is what bit us before).
        raw_required = params.get("required")
        required = (
            [r for r in raw_required if isinstance(r, str) and r != "explanation"]
            if isinstance(raw_required, (list, tuple))
            else []
        )
        params["required"] = ["explanation", *required]
        out.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": desc,
                    "parameters": params,
                },
            }
        )
    return out


_NATIVE_MAX_CALLS = 10
_NATIVE_MAX_ID_BYTES = 128
_NATIVE_MAX_NAME_BYTES = 128
_NATIVE_MAX_ARGUMENT_BYTES = 16_000
_NATIVE_MAX_BATCH_ARGUMENT_BYTES = 32_000
_NATIVE_MAX_BATCH_ENVELOPE_BYTES = 40_000
_NATIVE_MAX_ARGUMENT_DEPTH = 32


_NATIVE_MAX_ARGUMENT_DECODES = 3
_MALFORMED = "Malformed native tool-call batch"
_OVERSIZED = "Oversized native tool-call batch"


def _native_argument_depth_problem(text: str) -> str:
    """Why JSON text is unbalanced or too deep; "" when it is neither."""
    depth = 0
    quoted = escaped = False
    for position, character in enumerate(text):
        if quoted and escaped:
            escaped = False
        elif quoted and character == "\\":
            escaped = True
        elif character == '"':
            quoted = not quoted
        elif not quoted and character in "{[":
            depth += 1
            if depth > _NATIVE_MAX_ARGUMENT_DEPTH:
                return f"nest deeper than {_NATIVE_MAX_ARGUMENT_DEPTH} levels"
        elif not quoted and character in "}]":
            depth -= 1
            if depth < 0:
                return f"close an unopened bracket at character {position} (from 0)"
    if quoted:
        return "end inside a string"
    if depth:
        return f"leave {depth} open bracket{'s' if depth > 1 else ''}"
    return ""


def _native_argument_value_problem(value: dict) -> str:
    """Why an argument object is not plain JSON; "" when it is."""
    pending = [value]
    while pending:
        current = pending.pop()
        if isinstance(current, dict):
            if any(not isinstance(key, str) for key in current):
                return "hold a non-string key"
            pending.extend(current.values())
        elif isinstance(current, (list, tuple)):
            pending.extend(current)
        elif isinstance(current, float) and not math.isfinite(current):
            return "hold a non-finite number"
    return ""


def _utf8_size(text: str, place: str, part: str = "the arguments") -> int:
    """UTF-8 byte size of call text; a lone surrogate is a malformed call."""
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ValueError(
            f"{_MALFORMED}: {place}: character {error.start} (from 0) of "
            f"{part} is not valid UTF-8"
        ) from None


def _parse_native_argument_json(
    text: str, decoder: json.JSONDecoder, place: str
) -> object:
    """Parse one complete nesting-bounded JSON argument value."""
    problem = (
        _native_argument_depth_problem(text) if text[:1] in {"{", "[", '"'} else ""
    )
    if problem:
        raise ValueError(f"{_MALFORMED}: {place}: the arguments {problem}")
    try:
        parsed, end = decoder.raw_decode(text)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"{_MALFORMED}: {place}: the arguments are not valid JSON: "
            f"{error.msg} at character {error.pos} of the decoded text (from 0)"
        ) from None
    if text[end:].strip():
        raise ValueError(
            f"{_MALFORMED}: {place}: the arguments have text after the JSON "
            f"value, from character {end} of the decoded text (from 0)"
        )
    return parsed


def _decode_native_tool_arguments(
    raw_args: object, place: str, *, allow_oversized: bool = False
) -> tuple[dict[str, object], int, bool]:
    """Strictly decode one JSON-object argument payload within its mode's bound."""
    if raw_args is None:
        return {}, 0, False
    if isinstance(raw_args, dict):
        problem = _native_argument_value_problem(raw_args)
        if problem:
            raise ValueError(f"{_MALFORMED}: {place}: the arguments {problem}")
        encoded = json.dumps(
            raw_args, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        argument_bytes = _utf8_size(encoded, place)
        current = raw_args
    elif isinstance(raw_args, str):
        argument_bytes = _utf8_size(raw_args, place)
        current = raw_args.strip().lstrip("\ufeff")
    else:
        raise ValueError(
            f"{_MALFORMED}: {place}: the arguments have type "
            f"{type(raw_args).__name__}, not a JSON object or string"
        )
    oversized = argument_bytes > _NATIVE_MAX_ARGUMENT_BYTES
    if oversized and not allow_oversized:
        raise ValueError(
            f"{_OVERSIZED}: {place}: the arguments are {argument_bytes:,} bytes; "
            f"the limit is {_NATIVE_MAX_ARGUMENT_BYTES:,}"
        )
    if isinstance(raw_args, dict):
        problem = _native_argument_depth_problem(encoded)
        if problem:
            raise ValueError(f"{_MALFORMED}: {place}: the arguments {problem}")
    if isinstance(current, str) and not current:
        return {}, argument_bytes, oversized

    decoder = json.JSONDecoder()
    # Up to 3 decode or unwrap steps, then one more pass checks the object.
    for _ in range(_NATIVE_MAX_ARGUMENT_DECODES + 1):
        if isinstance(current, str):
            current = _parse_native_argument_json(current, decoder, place)
            continue
        if not isinstance(current, dict):
            raise ValueError(
                f"{_MALFORMED}: {place}: the arguments decode to type "
                f"{type(current).__name__}, not a JSON object"
            )
        wrapper = next(
            (
                key
                for key in ("arguments", "parameters")
                if len(current) == 1 and key in current and isinstance(current[key], (dict, str))
            ),
            None,
        )
        if wrapper is not None:
            current = current[wrapper]
            continue
        problem = _native_argument_value_problem(current)
        if problem:
            raise ValueError(f"{_MALFORMED}: {place}: the arguments {problem}")
        return dict(current), argument_bytes, oversized
    if not isinstance(current, (dict, str)):
        raise ValueError(
            f"{_MALFORMED}: {place}: the arguments decode to type "
            f"{type(current).__name__}, not a JSON object"
        )
    raise ValueError(
        f"{_MALFORMED}: {place}: the arguments need more than "
        f"{_NATIVE_MAX_ARGUMENT_DECODES} decode or unwrap steps"
    )


def normalize_native_tool_calls(
    raw_calls: list | None, *, allow_oversized_arguments: bool = False
) -> list[dict[str, Any]]:
    """Validate and normalize a complete provider tool-call batch."""
    if raw_calls is None:
        return []
    if not isinstance(raw_calls, list):
        raise ValueError(
            f"{_MALFORMED}: tool_calls has type {type(raw_calls).__name__}, "
            "not list"
        )
    if len(raw_calls) > _NATIVE_MAX_CALLS and not allow_oversized_arguments:
        raise ValueError(
            f"{_OVERSIZED}: the response has {len(raw_calls)} calls; the limit is "
            f"{_NATIVE_MAX_CALLS}"
        )
    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    batch_argument_bytes = 0
    batch_envelope_bytes = 0
    for i, call in enumerate(raw_calls):
        place = f"call {i + 1} of {len(raw_calls)}"
        if not isinstance(call, dict) or call.get("type") not in (None, "function"):
            raise ValueError(f"{_MALFORMED}: {place} is not a function call")
        fn_value = call.get("function")
        if fn_value is not None and not isinstance(fn_value, dict):
            raise ValueError(f"{_MALFORMED}: the function of {place} is not an object")
        fn = fn_value if isinstance(fn_value, dict) else {}
        raw_name = fn.get("name")
        if raw_name is None or raw_name == "":
            raw_name = call.get("name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError(
                f"{_MALFORMED}: the name of {place} has type "
                f"{type(raw_name).__name__}, not str"
            )
        if not raw_name or not raw_name.strip():
            raise ValueError(f"{_MALFORMED}: {place} has no function name")
        if _utf8_size(raw_name, place, "the name") > _NATIVE_MAX_NAME_BYTES:
            raise ValueError(
                f"{_OVERSIZED}: the name of {place} is longer than "
                f"{_NATIVE_MAX_NAME_BYTES} bytes"
            )
        original_name = raw_name.strip()
        name = original_name[5:] if original_name.lower().startswith("tool_") else original_name
        if not name:
            raise ValueError(
                f"{_MALFORMED}: the name of {place} is only the prefix tool_"
            )
        place = f"{place} ({original_name!r})"
        raw_args = fn.get("arguments", call.get("arguments", {}))
        args, argument_bytes, oversized_arguments = _decode_native_tool_arguments(
            raw_args, place, allow_oversized=allow_oversized_arguments
        )
        batch_argument_bytes += argument_bytes
        if (
            batch_argument_bytes > _NATIVE_MAX_BATCH_ARGUMENT_BYTES
            and not allow_oversized_arguments
        ):
            raise ValueError(
                f"{_OVERSIZED}: the batch reaches {batch_argument_bytes:,} bytes of "
                f"arguments at {place}; the limit is "
                f"{_NATIVE_MAX_BATCH_ARGUMENT_BYTES:,}"
            )
        raw_id = call.get("id")
        if raw_id in (None, ""):
            call_id = f"call_{i}"
        elif isinstance(raw_id, str):
            call_id = raw_id
        else:
            raise ValueError(
                f"{_MALFORMED}: the id of {place} has type "
                f"{type(raw_id).__name__}, not str"
            )
        if not call_id.strip():
            raise ValueError(f"{_MALFORMED}: the id of {place} is blank")
        if _utf8_size(call_id, place, "the id") > _NATIVE_MAX_ID_BYTES:
            raise ValueError(
                f"{_OVERSIZED}: the id of {place} is longer than "
                f"{_NATIVE_MAX_ID_BYTES} bytes"
            )
        if call_id in seen_ids:
            raise ValueError(f"{_MALFORMED}: {place} repeats the id {call_id!r}")
        seen_ids.add(call_id)
        batch_envelope_bytes += _utf8_size(
            json.dumps(call, ensure_ascii=False, separators=(",", ":")),
            place,
            "the call envelope",
        )
        if (
            batch_envelope_bytes > _NATIVE_MAX_BATCH_ENVELOPE_BYTES
            and not allow_oversized_arguments
        ):
            raise ValueError(
                f"{_OVERSIZED}: the batch envelope reaches {batch_envelope_bytes:,} "
                f"bytes at {place}; the limit is {_NATIVE_MAX_BATCH_ENVELOPE_BYTES:,}"
            )
        normalized.append(
            {
                "id": call_id,
                "name": name,
                "raw_name": original_name,
                "arguments": args if not oversized_arguments else {},
                "oversized_arguments": oversized_arguments,
                "raw": call if not oversized_arguments else None,
            }
        )
    batch_limit_error = ""
    if len(raw_calls) > _NATIVE_MAX_CALLS:
        batch_limit_error = (
            f"the response has {len(raw_calls)} calls; the limit is {_NATIVE_MAX_CALLS}"
        )
    elif batch_argument_bytes > _NATIVE_MAX_BATCH_ARGUMENT_BYTES:
        batch_limit_error = (
            f"the batch carries {batch_argument_bytes:,} bytes of arguments; "
            f"the limit is {_NATIVE_MAX_BATCH_ARGUMENT_BYTES:,}"
        )
    elif batch_envelope_bytes > _NATIVE_MAX_BATCH_ENVELOPE_BYTES:
        batch_limit_error = (
            f"the batch envelope is {batch_envelope_bytes:,} bytes; "
            f"the limit is {_NATIVE_MAX_BATCH_ENVELOPE_BYTES:,}"
        )
    for entry in normalized:
        entry["batch_limit_error"] = batch_limit_error
    return normalized


# ── tool-loop transcript bounds ──────────────────────────────────────────
# Tool history has an independent allowance. It can hold up to 21 single-call rounds.
# Both foreground chat and the text planner must separate tool media before counting text.
TOOL_IMAGE = re.compile(r"__IMAGE_B64__([A-Za-z0-9+/=\s]+)__END_IMAGE_B64__")
TOOL_AUDIO = re.compile(r"__AUDIO_B64__([A-Za-z0-9+/=\s]+)__END_AUDIO_B64__")
TOOL_TAIL_MAX_MESSAGES = 42
TOOL_TAIL_MAX_TOKENS = 32_768
TOOL_TAIL_NEWEST_GROUP_TOKENS = 8_192
TOOL_TAIL_NEWEST_MIN_TOKENS = 4_096
TOOL_RESULT_COMPACT_TOKENS = 2_048
TOOL_RESULT_OMISSION = "…"
_ARGUMENTS_TOKENS = 1_024
_FIELD_TOKENS = 512
_EXPLANATION_TOKENS = 96
_TEXT_RESULTS_HEADER = "=== TOOL RESULTS ===\n"


def message_tokens(message: dict) -> int:
    """Count text, replayed reasoning, result IDs and serialized calls. Media has separate limits."""
    total = token_count(str(message.get("tool_call_id") or ""))
    calls = message.get("tool_calls")
    if calls:
        total += token_count(json.dumps(calls, ensure_ascii=False, separators=(",", ":")))
    for key in ("content", "reasoning_content"):
        content = message.get(key)
        if isinstance(content, list):
            total += sum(
                token_count(str(part.get("text") or "") if isinstance(part, dict) else part)
                for part in content if isinstance(part, (dict, str))
            )
        elif content:
            total += token_count(str(content))
    return total


class _HistoryPreview(str):
    """Keep the original size across fits without interpreting text as a harness marker."""

    original_tokens: int
    kept: int


class _RoundNotice(str):
    """Carry prior evictions in memory without changing the JSON sent to the provider."""

    result: str
    rounds: int
    names: tuple[str, ...]


def tool_tail_groups(tail: list[dict]) -> list[list[dict]]:
    """Group complete native batches and assistant/synthetic-user result pairs.

    Reject orphan or mismatched native results rather than replaying a broken
    assistant/tool sequence or silently trimming half of a batch.
    """
    groups: list[list[dict]] = []
    for msg in tail:
        role = msg.get("role")
        if role == "tool":
            if not groups or not groups[-1][0].get("tool_calls"):
                raise ValueError("Orphan tool result in tool history")
            groups[-1].append(msg)
        elif (
            role == "user"
            and groups
            and groups[-1][0].get("role") == "assistant"
            and len(groups[-1]) == 1
            and str(msg.get("content") or "").startswith(_TEXT_RESULTS_HEADER)
        ):
            groups[-1].append(msg)
        else:
            groups.append([msg])
    for group in groups:
        calls = group[0].get("tool_calls") or []
        if not calls:
            continue
        ids = [str(call.get("id") or "") for call in calls]
        results = [str(msg.get("tool_call_id") or "") for msg in group[1:]]
        if not all(ids) or len(set(ids)) != len(ids) or sorted(ids) != sorted(results):
            raise ValueError("Incomplete or mismatched native tool-call batch")
    return groups


def _truncate_history_text(content: str, limit: int, label: str, header: str) -> str:
    """Preserve the synthetic header and count the complete preview after each token boundary change."""
    size = token_count(content)
    if size <= limit:
        return content
    original = content.original_tokens if isinstance(content, _HistoryPreview) else size
    body = content[:content.kept] if isinstance(content, _HistoryPreview) else content
    room = limit - token_count(f"\n… [{original} tokens truncated from {label}]")
    while room >= 0:
        preview = token_prefix(body, room)
        if not preview.startswith(header):
            break
        missing = original - token_count(preview)
        text = f"{preview}\n… [{missing} tokens truncated from {label}]"
        excess = token_count(text) - limit
        if excess <= 0:
            shortened = _HistoryPreview(text)
            shortened.original_tokens = original
            shortened.kept = len(preview)
            return shortened
        room -= excess
    return header + TOOL_RESULT_OMISSION


def _fit_tool_group(group: list[dict], limit: int, *, compact: bool = False) -> tuple[int, int]:
    """Divide the remaining tokens fairly. Return total and immutable costs for whole-round eviction."""
    fixed = 0
    contents = []
    for msg in group:
        calls = msg.get("tool_calls")
        if calls:
            msg["tool_calls"] = elide_tool_calls_for_history(
                calls, max_args_tokens=_ARGUMENTS_TOKENS // len(calls)
            )
        content = msg.get("content")
        if not isinstance(content, str):
            fixed += message_tokens(msg)
            continue
        # tool_tail_groups only pairs a user message with a call when the results header is present.
        header = _TEXT_RESULTS_HEADER if len(group) > 1 and msg.get("role") == "user" else ""
        label = "tool history"
        if msg.get("role") == "tool":
            label = "earlier tool result" if compact else "tool result"
        if compact:
            content = _truncate_history_text(content, TOOL_RESULT_COMPACT_TOKENS, label, header)
            msg["content"] = content
        # Every nonempty result needs space for at least an omission mark.
        cost = token_count(content)
        minimum = min(cost, token_count(header + TOOL_RESULT_OMISSION)) if content != header else cost
        size = cost - minimum
        fixed += message_tokens(msg) - size
        contents.append((msg, label, header, minimum, size))
    if fixed > limit:
        raise ValueError(
            "Tool-call IDs, names, arguments, reasoning, result headers or omission marks exceed the remaining history budget"
        )
    available = limit - fixed
    sizes = [size for _, _, _, _, size in contents]
    if sum(sizes) <= available:
        return fixed + sum(sizes), fixed
    low, high = 0, max(sizes)
    while low < high:
        mid = (low + high + 1) // 2
        if sum(min(size, mid) for size in sizes) <= available:
            low = mid
        else:
            high = mid - 1
    for msg, label, header, minimum, size in contents:
        if size > low:
            msg["content"] = _truncate_history_text(msg["content"], minimum + low, label, header)
    return sum(map(message_tokens, group)), fixed


def _round_tool_names(group: list[dict]) -> list[str]:
    """Keep the omission notice parseable when a tool name contains punctuation."""
    calls = group[0].get("tool_calls") or [] if group else []
    names = [
        re.sub(r"[^A-Za-z0-9_.-]", "_", str((call.get("function") or {}).get("name") or "tool"))[:40]
        for call in calls
    ]
    return names or ["text tool round"]


def _dropped_marker(first: list[dict], rounds: int, names: list[str]) -> tuple[dict | None, str, int]:
    """Measure the full notice at both text boundaries before changing the first result."""
    if not rounds:
        return None, "", 0
    target = next((msg for msg in first if msg.get("role") in {"tool", "user"}), None)
    if target is None or not isinstance(target.get("content"), str):
        raise ValueError(
            f"Tool history dropped {rounds} round(s), but the oldest kept group "
            "has no text tool result to carry the dropped-rounds marker"
        )
    content = target["content"]
    header = _TEXT_RESULTS_HEADER if len(first) > 1 and target.get("role") == "user" else ""
    unique = list(dict.fromkeys(names))
    listed = unique[:8] + (["and others"] if len(unique) > 8 else [])
    notice = _RoundNotice(
        f"{header}[Earlier in this turn {rounds} tool round(s) were dropped from context: "
        f"{', '.join(listed)}. Their results are no longer visible.]\n{content[len(header):]}"
    )
    notice.result = content
    notice.rounds = rounds
    notice.names = tuple(listed)
    return target, notice, token_count(notice) - token_count(content)


def trim_tool_tail(
    tail: list[dict],
    *,
    max_messages: int = TOOL_TAIL_MAX_MESSAGES,
    max_tokens: int = TOOL_TAIL_MAX_TOKENS,
) -> list[dict]:
    """Fit complete rounds and their notices. Never modify a prior request or an executable call."""
    groups = tool_tail_groups([dict(message) for message in tail])
    if not groups:
        return []
    if len(groups[-1]) > max_messages:
        raise ValueError("Newest tool-call batch exceeds history message cap")
    rounds, names = 0, []
    for msg in groups[0]:
        notice = msg.get("content")
        if isinstance(notice, _RoundNotice):
            rounds, names = notice.rounds, list(notice.names)
            msg["content"] = notice.result
            break
    dropped_groups, dropped_tokens = 0, 0
    while sum(map(len, groups)) > max_messages:
        dropped = groups.pop(0)
        dropped_tokens += sum(map(message_tokens, dropped))
        dropped_groups += 1
        names.extend(_round_tool_names(dropped))
    # A smaller tail can evict an older round even when its fixed fields alone exceed max_tokens.
    group_limit = TOOL_TAIL_NEWEST_GROUP_TOKENS
    older = [_fit_tool_group(group, group_limit, compact=True)[0] for group in groups[:-1]]
    newest, fixed = _fit_tool_group(groups[-1], min(group_limit, max_tokens))
    while True:
        target, notice, cost = _dropped_marker(groups[0], rounds + dropped_groups, names)
        # Charge the notice to the whole tail. The newest group already fits its own limit.
        room = max_tokens - sum(older) - cost
        if room >= newest:
            if target is not None:
                target["content"] = notice
            break
        if not older or room >= max(TOOL_TAIL_NEWEST_MIN_TOKENS, fixed):
            newest, _ = _fit_tool_group(groups[-1], room)
            continue
        names.extend(_round_tool_names(groups.pop(0)))
        dropped_groups += 1
        dropped_tokens += older.pop(0)
    if dropped_groups:
        logger.info(
            "Tool history dropped %d older round(s), %d tokens, to fit %d messages and %d tokens",
            dropped_groups, dropped_tokens, max_messages, max_tokens,
        )
    return [msg for group in groups for msg in group]


def elide_tool_calls_for_history(
    tool_calls: list[dict],
    *,
    max_tokens: int = _FIELD_TOKENS,
    max_args_tokens: int = _ARGUMENTS_TOKENS,
) -> list[dict]:
    """Bound serialized arguments and individual string fields only in the replay copy."""
    import copy

    out = copy.deepcopy(tool_calls or [])
    for call in out:
        fn = call.get("function")
        if not isinstance(fn, dict):
            continue
        raw_args = fn.get("arguments")
        if isinstance(raw_args, str):
            original = token_count(raw_args)
            try:
                args = json.loads(raw_args.strip() or "{}")
            except json.JSONDecodeError:
                fn["arguments"] = json.dumps({"_elided": f"[malformed arguments omitted, {original} tokens]"})
                continue
        elif isinstance(raw_args, dict):
            original = token_count(json.dumps(raw_args, ensure_ascii=False, separators=(",", ":")))
            args = raw_args
        else:
            continue
        if not isinstance(args, dict):
            fn["arguments"] = json.dumps({"_elided": f"[non-object arguments omitted, {original} tokens]"})
            continue
        changed = False
        for key, value in args.items():
            if not isinstance(value, str):
                continue
            limit = _EXPLANATION_TOKENS if key == "explanation" else max_tokens
            size = token_count(value)
            if size > limit:
                if key == "explanation":
                    marker = f"… [{size} tokens total, explanation shortened]"
                    args[key] = token_prefix(value, limit, marker)
                else:
                    args[key] = f"[large {key} omitted, {size} tokens]"
                changed = True
        if changed or isinstance(raw_args, dict) or not raw_args.strip() or original > max_args_tokens:
            encoded = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
            if token_count(encoded) > max_args_tokens:
                encoded = json.dumps({"_elided": f"[large arguments omitted, {original} tokens]"})
            fn["arguments"] = encoded
    return out
