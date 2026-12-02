"""
group_clone.py  –  Clone an entire forum group, topic by topic.

The user gives ONE link from the group. The bot lists every topic, the user
confirms which ones to copy, and a single transfer then walks through the topics
one after another (oldest first):

    topic heading / new topic  →  all messages of that topic  →  next topic

Progress is saved in MongoDB after every few messages, so an interrupted run
resumes from the exact topic and message where it stopped.
"""

import asyncio
import random
import time

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait
from pyrogram.raw import functions
from pyrogram.raw.types import InputChannel

import config
import database as db
import transfer
from keyboards import get_progress_keyboard
from session_manager import session_manager
from utils import human_readable_size, time_formatter

CHECKPOINT_EVERY = 10          # save progress after this many messages
TOPIC_PAGE_LIMIT = 100         # topics requested per API call
TITLE_LIMIT      = 128         # Telegram's topic title limit


def _flood_seconds(exc) -> int:
    return int(getattr(exc, "value", None) or getattr(exc, "x", None) or 5)


# ── SOURCE: LIST TOPICS ───────────────────────────────────────────────────────

def _raw_function(name: str):
    """
    Find a raw Telegram method across layers. Newer layers expose the forum
    methods under `messages` (peer=InputPeer); older layers under `channels`
    (channel=InputChannel). Returns (function_class, uses_channel_argument) or (None, None).
    """
    messages_ns = getattr(functions, "messages", None)
    if messages_ns is not None and hasattr(messages_ns, name):
        return getattr(messages_ns, name), False
    channels_ns = getattr(functions, "channels", None)
    if channels_ns is not None and hasattr(channels_ns, name):
        return getattr(channels_ns, name), True
    return None, None


def _raw_target(peer, uses_channel: bool) -> dict:
    """Build the peer argument for the chosen raw method variant."""
    if uses_channel:
        return {"channel": InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)}
    return {"peer": peer}


async def list_forum_topics(user_client, chat_id) -> list:
    """
    Return every topic of a forum group as [{'id': int, 'title': str}, ...],
    sorted oldest first (topic id grows with creation time).
    Uses the raw API (works with old and new Telegram layers) and falls back to
    the library's own get_forum_topics() helper when no raw method is available.
    """
    method, uses_channel = _raw_function("GetForumTopics")

    if method is None:
        helper = getattr(user_client, "get_forum_topics", None)
        if helper is None:
            raise RuntimeError(
                "This Pyrofork version cannot read forum topics. "
                "Update the 'pyrofork' package (pip install -U pyrofork) and redeploy."
            )
        topics = {}
        async for topic in helper(chat_id):
            if getattr(topic, "title", None) is not None:
                topics[topic.id] = topic.title
        return [{"id": tid, "title": topics[tid]} for tid in sorted(topics)]

    peer   = await user_client.resolve_peer(chat_id)
    target = _raw_target(peer, uses_channel)

    topics      = {}
    offset_date = offset_id = offset_topic = 0

    for _ in range(100):                                   # hard safety cap
        try:
            result = await user_client.invoke(
                method(
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_topic=offset_topic,
                    limit=TOPIC_PAGE_LIMIT,
                    **target,
                )
            )
        except FloodWait as e:
            await asyncio.sleep(_flood_seconds(e) + 1)
            continue

        # Deleted topics have no title attribute — ignore them.
        batch = [t for t in result.topics if hasattr(t, "title")]
        if not batch:
            break

        added = 0
        for t in batch:
            if t.id not in topics:
                topics[t.id] = t.title
                added += 1

        last        = batch[-1]
        dates       = {m.id: m.date for m in getattr(result, "messages", [])}
        offset_date = dates.get(last.top_message, getattr(last, "date", 0))
        offset_id   = last.top_message
        offset_topic = last.id

        if added == 0 or len(result.topics) < TOPIC_PAGE_LIMIT:
            break

    return [{"id": tid, "title": topics[tid]} for tid in sorted(topics)]


# ── SOURCE: MESSAGES OF ONE TOPIC ─────────────────────────────────────────────

async def collect_topic_messages(user_client, chat_id, topic_id: int, after_id: int = 0) -> list:
    """
    Return all messages of one topic, oldest first, newer than `after_id`.
    A topic is a thread whose root message id equals the topic id, so the
    thread-replies API returns exactly that topic's messages (newest first).
    """
    for _ in range(8):
        collected = []
        try:
            async for msg in user_client.get_discussion_replies(chat_id, topic_id):
                if msg is None or getattr(msg, "empty", False):
                    continue
                if msg.id <= after_id:
                    break                                   # everything older is already done
                collected.append(msg)
            collected.sort(key=lambda m: m.id)
            return collected
        except FloodWait as e:
            await asyncio.sleep(_flood_seconds(e) + 1)
    raise RuntimeError(f"Could not read topic {topic_id}: repeated FloodWait")


# ── DESTINATION HELPERS ───────────────────────────────────────────────────────

async def destination_is_forum(bot_client, dest_id) -> bool:
    try:
        chat = await bot_client.get_chat(dest_id)
        return bool(getattr(chat, "is_forum", False))
    except Exception:
        return False


def _topic_id_from_updates(result):
    """The new topic's id equals the id of its creation service message."""
    for update in getattr(result, "updates", []) or []:
        message = getattr(update, "message", None)
        if message is not None and getattr(message, "id", None):
            return message.id
    return None


async def create_dest_topic(bot_client, dest_id, title: str):
    """
    Create a topic in the destination group.
    Returns (topic_id, error_text): the id on success, otherwise None and the reason.
    """
    clean_title = (title or "Topic")[:TITLE_LIMIT] or "Topic"
    method, uses_channel = _raw_function("CreateForumTopic")

    for _ in range(3):
        try:
            if method is not None:
                peer   = await bot_client.resolve_peer(dest_id)
                result = await bot_client.invoke(
                    method(
                        title=clean_title,
                        random_id=random.randint(1, 2 ** 62),
                        **_raw_target(peer, uses_channel),
                    )
                )
                topic_id = _topic_id_from_updates(result)
                if topic_id is None:
                    return None, "Telegram created the topic but did not return its id"
                return topic_id, ""

            helper = getattr(bot_client, "create_forum_topic", None)
            if helper is None:
                return None, "this Pyrofork version cannot create forum topics (update pyrofork)"
            created  = await helper(dest_id, clean_title)
            topic_id = getattr(created, "message_thread_id", None) or getattr(created, "id", None)
            return (topic_id, "") if topic_id else (None, "Telegram did not return the new topic id")

        except FloodWait as e:
            await asyncio.sleep(_flood_seconds(e) + 1)
        except Exception as e:
            config.logger.warning(f"create_dest_topic failed for '{title}': {type(e).__name__}: {e}")
            return None, f"{type(e).__name__}: {e}"[:300]
    return None, "repeated FloodWait"


def _is_not_a_forum_error(reason: str) -> bool:
    """True when Telegram says the destination simply has no Topics."""
    upper = (reason or "").upper()
    return "FORUM" in upper and "ADMIN" not in upper and "RIGHT" not in upper


async def _send_heading(bot_client, dest_id, title: str, dest_topic_id=None):
    try:
        await bot_client.send_message(
            dest_id, f"📚 {title}",
            message_thread_id=dest_topic_id,
            parse_mode=ParseMode.DISABLED,
        )
    except Exception as e:
        config.logger.warning(f"Heading message failed for '{title}': {e}")


# ── MAIN: GROUP TRANSFER ──────────────────────────────────────────────────────

async def group_transfer_process(
    event,
    user_client,
    bot_client,
    source_id,
    dest_id,
    topics: list,
    session_id: str,
    log_channel=None,
    resume=None,
):
    """
    Copy the given topics (a list of {'id', 'title'}) one after another.
    `resume` is a saved checkpoint dict, or None for a fresh run.
    """
    session_data = config.active_sessions.get(session_id, {})
    settings     = session_data.get("settings", {})
    user_id      = session_data.get("user_id")
    task_id      = session_data.get("task_id")
    chat_id      = session_data.get("chat_id")
    resume       = resume or {}

    done          = set(int(t) for t in resume.get("done", []))
    dest_map      = {int(k): v for k, v in resume.get("dest_map", {}).items()}
    resume_topic  = resume.get("current_topic")
    resume_last   = int(resume.get("last_msg", 0) or 0)
    total_topics  = len(topics)

    totals        = {"success": 0, "size": 0, "skipped": 0}
    last_error    = ""
    started_at    = time.time()
    reason        = "done"
    error_text    = ""
    current_state = {"topic": None, "last": 0}

    async def respond(text, reply_markup=None):
        if hasattr(event, "respond"):
            return await event.respond(text, reply_markup=reply_markup)
        return await event.reply(text, reply_markup=reply_markup)

    async def edit(message, text, reply_markup=None):
        if message is None:
            return
        try:
            await message.edit_text(text, reply_markup=reply_markup, parse_mode=ParseMode.DISABLED)
        except Exception:
            pass

    async def should_stop() -> bool:
        if config.global_stop_flag or session_id not in config.active_sessions:
            return True
        if session_data.get("stop_flag"):
            return True
        if task_id:
            return await db.check_stop_signal(task_id)
        return False

    async def save_checkpoint():
        if not user_id:
            return
        await db.save_group_checkpoint(user_id, {
            "source_id":     str(source_id),
            "dest_id":       str(dest_id),
            "topics":        topics,
            "done":          sorted(done),
            "dest_map":      {str(k): v for k, v in dest_map.items()},
            "current_topic": current_state["topic"],
            "last_msg":      current_state["last"],
            "settings":      settings,
            "log_channel":   log_channel,
            "chat_id":       chat_id,
        })

    session_data["task_object"] = asyncio.current_task()

    status_message = await respond(
        "🔍 **Checking permissions…**\n"
        f"📚 Group clone: {total_topics} topic(s) selected",
        reply_markup=get_progress_keyboard(),
    )

    # ── Destination preflight ──────────────────────────────────────────────
    ok, error = await transfer._preflight_check(bot_client, dest_id)
    if not ok:
        await transfer.safe_edit_message(status_message, error)
        config.active_sessions.pop(session_id, None)
        return

    # The is_forum flag of get_chat() is unreliable, so the real test is to try creating a topic.
    # The first failure switches the whole run to heading messages.
    can_create_topics = True
    tracker           = await respond(
        f"📚 Group clone started\nTopics: {total_topics}\n"
        "Destination: one topic per source topic "
        "(a heading message is used instead if the group has no Topics)"
    )

    try:
        for index, topic in enumerate(topics, 1):
            topic_id = int(topic["id"])
            title    = topic["title"]

            if topic_id in done:
                continue
            if await should_stop():
                reason = "stopped"
                break

            await edit(
                tracker,
                f"📚 Topic {index}/{total_topics}\n"
                f"▶️ {title}\n\n"
                f"✅ Topics completed: {len(done)}\n"
                f"📦 Files so far: {totals['success']}",
            )

            # ── Destination for this topic (created once, reused on resume) ──
            dest_topic_id = dest_map.get(topic_id) or None
            if topic_id not in dest_map:
                if can_create_topics:
                    dest_topic_id, problem = await create_dest_topic(bot_client, dest_id, title)
                    if dest_topic_id is None:
                        can_create_topics = False
                        if not _is_not_a_forum_error(problem):
                            await respond(
                                "⚠️ Could not create a topic in the destination group.\n"
                                f"Reason: {problem}\n\n"
                                "Check that Topics are ON and that the bot is an admin with the "
                                "\"Manage Topics\" right. The files will be sent to the General topic "
                                "with a heading before each topic."
                            )
                if dest_topic_id is None:
                    await _send_heading(bot_client, dest_id, title)
                dest_map[topic_id] = dest_topic_id or 0

            current_state["topic"] = topic_id
            current_state["last"]  = resume_last if topic_id == resume_topic else 0
            await save_checkpoint()

            # ── Read this topic's messages ───────────────────────────────────
            after_id = current_state["last"]
            messages = await collect_topic_messages(user_client, source_id, topic_id, after_id)

            async def topic_iterator(items=messages):
                for item in items:
                    yield item

            counter = {"n": 0}

            async def on_progress(msg_id, _t=topic_id, _c=counter):
                _c["n"] += 1
                current_state["last"] = msg_id
                if _c["n"] % CHECKPOINT_EVERY == 0:
                    await save_checkpoint()

            stats = await transfer.transfer_process(
                event, user_client, bot_client,
                source_id, dest_id, 0, 0, session_id,
                log_channel=log_channel,
                topic_id=None,
                dest_topic_id=dest_topic_id,
                message_iter=topic_iterator(),
                status_message=status_message,
                sub_run=True,
                progress_cb=on_progress,
            ) or {}

            totals["success"] += stats.get("success", 0)
            totals["size"]    += stats.get("size", 0)
            totals["skipped"] += stats.get("skipped", 0)
            if stats.get("last_error"):
                last_error = stats["last_error"]

            outcome = stats.get("reason", "done")
            if outcome != "done":
                reason     = outcome
                error_text = stats.get("error", "")
                await save_checkpoint()        # keep the exact resume point
                break

            done.add(topic_id)
            current_state["topic"] = None
            current_state["last"]  = 0
            await save_checkpoint()
            resume_topic = None

        else:
            # Loop finished without break: every topic is complete.
            if user_id:
                await db.clear_group_checkpoint(user_id)

    except asyncio.CancelledError:
        reason = "cancelled"
        await save_checkpoint()
    except Exception as e:
        reason     = "error"
        error_text = str(e)[:200]
        config.logger.error(f"Group transfer crashed: {e}", exc_info=True)
        try:
            await save_checkpoint()
        except Exception:
            pass
    finally:
        elapsed = time.time() - started_at
        if reason == "done":
            header = "🏁 **Group clone complete!**"
        elif reason in ("stopped", "cancelled"):
            header = "🛑 **Group clone stopped.** Progress is saved — use /clonegroup to resume."
        elif reason == "permission":
            header = "❌ **Stopped: the bot cannot post in the destination.** Fix its admin rights, then resume with /clonegroup."
        elif reason == "errors":
            header = "❌ **Stopped after repeated upload failures.** Progress is saved — resume with /clonegroup."
            if last_error:
                header += f"\nLast error: `{last_error}`"
        else:
            header = f"💥 **Group clone stopped by an error.**\n`{error_text}`\nProgress is saved — resume with /clonegroup."

        summary = (
            f"{header}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📚 Topics completed: `{len(done)}/{total_topics}`\n"
            f"✅ Files copied:     `{totals['success']}`\n"
            f"⏭️ Skipped:          `{totals['skipped']}`\n"
            f"📦 Total size:       `{human_readable_size(totals['size'])}`\n"
            f"⏱️ Time:             `{time_formatter(elapsed)}`"
        )
        await transfer.safe_edit_message(status_message, summary)
        await edit(tracker, f"📚 {len(done)}/{total_topics} topics completed")

        config.active_sessions.pop(session_id, None)
        if hasattr(session_manager, "semaphore") and not task_id:
            try:
                await session_manager.stop_user_session(user_client)
            except Exception:
                pass
        config.logger.info("✅ Group transfer cleanup complete")
