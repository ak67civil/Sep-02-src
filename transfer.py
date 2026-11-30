"""
transfer.py  –  Main transfer engine  (v6.2 — Pyrofork)

CHANGES in v6.2:
  1. Removed "Direct (Fast)" forward path for public channels entirely.
     All sources (public + private) now go through download→upload pipeline.
     This ensures:
       - Custom thumbnails work on public channel videos too
       - Caption/filename manipulations apply correctly
       - Consistent behaviour regardless of source type

  2. Text / web-page messages sent via bot_client (not user_client).

  3. Progress updates via 8-second throttled TransferProgress callbacks only.

  4. Custom transfer thumbnail: downloaded once, applied to all videos.

  5. PTB send_video passes duration / width / height / thumbnail.

  6. Media metadata extracted before PTB/disk branch.
"""

import asyncio
import math
import os
import time
from io import BytesIO

from pyrogram.enums import ParseMode
from pyrogram.errors import (
    FloodWait, SlowmodeWait,
    ChatWriteForbidden, ChatAdminRequired,
    UserBannedInChannel, BroadcastForbidden, ChannelPrivate,
    ChatForwardsRestricted,
    SessionExpired, AuthKeyUnregistered, AuthKeyInvalid,
    PeerIdInvalid,
)

import config
from utils import (
    human_readable_size, time_formatter,
    get_target_info, get_media_file_size,
    apply_filename_manipulations, apply_caption_manipulations,
    sanitize_filename, is_special_media,
)
from progress import TransferProgress
from keyboards import get_progress_keyboard
from session_manager import session_manager
import database as db


# ── CONSTANTS ─────────────────────────────────────────────────────────────────

SPLIT_THRESHOLD     = config.SPLIT_FILE_THRESHOLD   # 1.9 GB
CHECKPOINT_INTERVAL = 50
GET_MESSAGES_BATCH  = 200    # Pyrogram max per get_messages() call


# ── SMALL HELPERS ─────────────────────────────────────────────────────────────

def _ram_bar(ram_used: int, ram_total: int) -> str:
    if not ram_total:
        return ""
    pct      = ram_used / ram_total * 100
    used_mb  = ram_used  / (1024 * 1024)
    total_mb = ram_total / (1024 * 1024)
    filled   = min(10, int(pct / 10))
    bar      = "█" * filled + "░" * (10 - filled)
    status   = "✅ Safe" if pct < 60 else ("⚠️ High" if pct < 80 else "🔴 Critical")
    return (
        f"🧠 RAM: **{bar} {pct:.1f}%**\n"
        f"      `{used_mb:.0f}MB / {total_mb:.0f}MB` {status}\n"
    )


async def safe_edit_message(message, text: str, reply_markup=None):
    """Fire-and-forget message edit. Never raises."""
    async def _edit():
        try:
            await message.edit_text(text, reply_markup=reply_markup)
        except Exception:
            pass
    asyncio.create_task(_edit())


def _is_in_topic(msg, topic_id: int) -> bool:
    """Return True if msg belongs to the given forum topic."""
    if msg.id == topic_id:
        return True
    thread_id = getattr(msg, 'message_thread_id', None)
    if thread_id == topic_id:
        return True
    top  = getattr(msg, 'reply_to_top_message_id', None)
    repl = getattr(msg, 'reply_to_message_id', None)
    return top == topic_id or repl == topic_id


# ── PREFLIGHT CHECK ───────────────────────────────────────────────────────────

async def _preflight_check(bot_client, dest_id) -> tuple:
    """
    Resolve the destination chat peer in Pyrogram's cache.
    Returns (ok: bool, error_message: str | None).
    """
    try:
        await bot_client.get_chat(dest_id)
        config.logger.info(f"✅ Preflight OK: dest peer resolved ({dest_id})")
        return True, None
    except ChatAdminRequired:
        return False, (
            "❌ **Bot is not admin in the destination channel.**\n\n"
            "Please add the bot as **Full Admin** in your destination channel/group, "
            "then start the transfer again."
        )
    except ChatWriteForbidden:
        return False, (
            "❌ **Bot cannot post in the destination channel.**\n\n"
            "Check that the bot has the **Post Messages** permission."
        )
    except ChannelPrivate:
        return False, (
            "❌ **Destination channel is private or inaccessible.**\n\n"
            "Make sure the bot is a member AND an admin of the channel."
        )
    except FloodWait as e:
        config.logger.warning(f"Preflight FloodWait {e.x}s — waiting…")
        await asyncio.sleep(e.x + 2)
        return True, None
    except Exception as e:
        config.logger.warning(f"Preflight warning (non-fatal): {type(e).__name__}: {e}")
        return True, None


# ── ROBUST iter_messages (Pyrogram replacement) ────────────────────────────────

async def robust_iter_messages(user_client, source_id, start_msg: int,
                                end_msg: int, topic_id=None):
    """
    Async generator — yields Pyrogram Messages from [start_msg, end_msg].
    Uses get_messages(chat_id, ids=[list]) in batches of 200 IDs.
    Topic-filtered client-side via _is_in_topic().
    """
    current     = start_msg
    zero_misses = 0
    MAX_CONN_RETRIES = 5
    conn_retries     = 0

    while current <= end_msg:
        batch_end = min(current + GET_MESSAGES_BATCH - 1, end_msg)
        ids       = list(range(current, batch_end + 1))

        # ── Connection health check ────────────────────────────────────────
        if not user_client.is_connected:
            config.logger.warning("user_client disconnected — reconnecting…")
            try:
                await user_client.start()
                me = await user_client.get_me()
                if not me:
                    raise Exception("Session invalid after reconnect.")
                conn_retries = 0
            except Exception as e:
                conn_retries += 1
                if conn_retries > MAX_CONN_RETRIES:
                    raise Exception(f"Could not reconnect user_client: {e}")
                await asyncio.sleep(10 * conn_retries)
                continue

        try:
            messages = await user_client.get_messages(source_id, ids)
            conn_retries = 0
        except FloodWait as e:
            wait = e.x + 2
            config.logger.warning(f"FloodWait {e.x}s during source scan — waiting {wait}s")
            await asyncio.sleep(wait)
            continue
        except (SessionExpired, AuthKeyUnregistered, AuthKeyInvalid):
            raise Exception(
                "⚠️ User session expired during transfer.\n"
                "Please use /login to reconnect and try again."
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            conn_retries += 1
            config.logger.error(f"get_messages error (attempt {conn_retries}): {e}")
            if conn_retries > MAX_CONN_RETRIES:
                raise Exception(f"Too many errors fetching messages: {e}")
            await asyncio.sleep(5 * conn_retries)
            continue

        # ── Filter and yield valid messages ────────────────────────────────
        valid_in_batch = 0
        sorted_msgs    = sorted(
            [m for m in messages if m and not m.empty],
            key=lambda m: m.id
        )

        for msg in sorted_msgs:
            if msg.id < start_msg or msg.id > end_msg:
                continue
            if topic_id is not None and not _is_in_topic(msg, topic_id):
                continue
            valid_in_batch += 1
            zero_misses     = 0
            yield msg

        # ── Zero-progress protection ───────────────────────────────────────
        if valid_in_batch == 0:
            zero_misses += 1
            if zero_misses >= config.ZERO_PROGRESS_RETRIES:
                config.logger.warning(
                    f"iter: {config.ZERO_PROGRESS_RETRIES} consecutive empty batches "
                    f"at msg {current}. Concluding done."
                )
                return
            delay = config.ZERO_PROGRESS_DELAYS[
                min(zero_misses - 1, len(config.ZERO_PROGRESS_DELAYS) - 1)
            ]
            config.logger.warning(
                f"iter: empty batch at {current}–{batch_end} "
                f"(retry {zero_misses}/{config.ZERO_PROGRESS_RETRIES} in {delay}s…)"
            )
            await asyncio.sleep(delay)
            continue

        current = batch_end + 1
        await asyncio.sleep(1)


# ── LOG TRANSFER ──────────────────────────────────────────────────────────────

async def log_transfer(bot_client, log_channel, sent_message,
                        session_id, dest_id, file_name, part_num=None):
    if not log_channel or not sent_message or isinstance(sent_message, bool):
        return
    msg_id = sent_message if isinstance(sent_message, int) else sent_message.id
    try:
        await bot_client.forward_messages(
            chat_id=log_channel,
            from_chat_id=dest_id,
            message_ids=[msg_id],
        )
        note = "📝 **Log**"
        if part_num:
            note += f" (Part {part_num})"
        note += f"\n📂 `{file_name}`\n📤 To: `{dest_id}`"
        await bot_client.send_message(log_channel, note)
    except ChatForwardsRestricted:
        try:
            await sent_message.copy(log_channel)
        except Exception as e:
            config.logger.error(f"Log fallback failed: {e}")
    except Exception as e:
        config.logger.error(f"Log error: {e}")


# ── PTB SEND (< 45 MB) ────────────────────────────────────────────────────────

async def _ptb_send_media(
    ptb_bot, dest_id: int,
    data: bytes, file_name: str, mime_type: str, caption: str,
    dest_topic_id, is_photo: bool, is_video: bool, is_audio: bool,
    custom_thumb_path: str = None,
    duration: int = 0,
    width: int = 0,
    height: int = 0,
) -> bool:
    """
    Upload data (bytes) to dest_id via PTB Bot API.
    Passes duration / width / height / thumbnail for videos.
    """
    from telegram import InputFile
    from telegram.error import RetryAfter, Forbidden, TelegramError
    from telegram.constants import ParseMode as PTBParseMode

    bio    = BytesIO(data)
    common = {
        'chat_id':    dest_id,
        'caption':    caption or '',
        'parse_mode': PTBParseMode.HTML,
    }
    if dest_topic_id:
        common['message_thread_id'] = dest_topic_id

    thumb_inp = None
    if custom_thumb_path and os.path.exists(custom_thumb_path):
        try:
            with open(custom_thumb_path, 'rb') as tf:
                thumb_bio = BytesIO(tf.read())
            thumb_inp = InputFile(thumb_bio, filename="thumb.jpg")
        except Exception as te:
            config.logger.warning(f"PTB thumb prepare failed: {te}")

    for attempt in range(config.MAX_RETRIES):
        try:
            bio.seek(0)
            inp = InputFile(bio, filename=file_name)

            if is_photo:
                msg = await ptb_bot.send_photo(**common, photo=inp)

            elif is_video:
                msg = await ptb_bot.send_video(
                    **common,
                    video=inp,
                    supports_streaming=True,
                    thumbnail=thumb_inp,
                    duration=duration or None,
                    width=width   or None,
                    height=height or None,
                )

            elif is_audio:
                msg = await ptb_bot.send_audio(
                    **common,
                    audio=inp,
                    duration=duration or None,
                )

            else:
                msg = await ptb_bot.send_document(**common, document=inp)

            return msg.message_id

        except RetryAfter as e:
            wait = e.retry_after + 2
            config.logger.warning(f"⏳ PTB RetryAfter {e.retry_after}s — waiting {wait}s")
            await asyncio.sleep(wait)

        except Forbidden as e:
            raise PermissionError(
                f"❌ **Bot cannot post in destination channel.**\n"
                f"Make sure the bot is **Full Admin** there.\n`{e}`"
            )

        except TelegramError as e:
            backoff = min(10 * (2 ** attempt), 120)
            config.logger.error(
                f"PTB send attempt {attempt+1}/{config.MAX_RETRIES} failed "
                f"for {file_name}: {e} — retrying in {backoff}s"
            )
            await asyncio.sleep(backoff)

        except asyncio.CancelledError:
            raise

        except Exception as e:
            backoff = min(10 * (2 ** attempt), 120)
            config.logger.error(f"PTB unknown error (attempt {attempt+1}): {e} — retrying in {backoff}s")
            await asyncio.sleep(backoff)

    return False


# ── BOT_CLIENT DISK UPLOAD (≥ 45 MB) ─────────────────────────────────────────

async def _bot_disk_upload(
    bot_client, dest_id: int,
    file_path: str, file_name: str, file_size: int,
    caption: str, is_video: bool, is_audio: bool,
    thumb_path, dest_topic_id,
    progress_tracker: TransferProgress,
    duration: int = 0, width: int = 0, height: int = 0,
) -> tuple:
    """
    Upload a file from disk via Pyrogram bot_client (MTProto).
    Supports files up to ~1.9 GB per call.
    Returns (success: bool, sent_message).
    """
    common_kwargs = {
        'chat_id':           dest_id,
        'caption':           caption or '',
        'message_thread_id': dest_topic_id,
        'progress':          progress_tracker.upload_cb,
        'parse_mode':        ParseMode.HTML,
    }

    for attempt in range(config.MAX_RETRIES):
        try:
            if is_video:
                sent = await bot_client.send_video(
                    **common_kwargs,
                    video=file_path,
                    supports_streaming=True,
                    thumb=thumb_path,
                    duration=duration,
                    width=width,
                    height=height,
                )
            elif is_audio:
                sent = await bot_client.send_audio(
                    **common_kwargs,
                    audio=file_path,
                    duration=duration,
                )
            else:
                sent = await bot_client.send_document(
                    **common_kwargs,
                    document=file_path,
                    force_document=True,
                )
            return True, sent

        except FloodWait as e:
            wait = e.x + 5
            config.logger.warning(
                f"⏳ FloodWait {e.x}s on upload attempt {attempt+1} — "
                f"waiting {wait}s (not counted as failure)"
            )
            await asyncio.sleep(wait)

        except SlowmodeWait as e:
            wait = e.x + 2
            config.logger.warning(f"⏳ SlowMode {e.x}s — waiting {wait}s")
            await asyncio.sleep(wait)

        except (
            ChatWriteForbidden, ChatAdminRequired,
            UserBannedInChannel, BroadcastForbidden, ChannelPrivate,
        ) as e:
            raise PermissionError(
                f"❌ **Bot lacks permission in destination channel.**\n"
                f"Ensure the bot is **Full Admin** there.\n`{type(e).__name__}`"
            )

        except asyncio.CancelledError:
            raise

        except Exception as e:
            backoff = min(10 * (2 ** attempt), 120)
            config.logger.error(
                f"Upload attempt {attempt+1}/{config.MAX_RETRIES} failed "
                f"for {file_name}: {type(e).__name__}: {e} — retrying in {backoff}s"
            )
            await asyncio.sleep(backoff)

    return False, None


# ── MAIN TRANSFER FUNCTION ────────────────────────────────────────────────────

async def transfer_process(
    event,
    user_client,
    bot_client,
    source_id,
    dest_id: int,
    start_msg: int,
    end_msg: int,
    session_id: str,
    log_channel=None,
    topic_id=None,
    dest_topic_id=None,
    message_iter=None,
    status_message=None,
    sub_run: bool = False,
    progress_cb=None,
):
    """
    Copy messages from source_id to dest_id.

    Group-clone support (all optional, defaults keep the classic /clone behaviour):
      message_iter    async iterator of messages that replaces the range scan
      status_message  an existing progress message to reuse
      sub_run         True when called once per topic by group_clone: no preflight,
                      no final summary, no session clean-up, returns a stats dict
      progress_cb     async callback(message_id) fired after each message is handled
    """
    stats = {'success': 0, 'size': 0, 'skipped': 0, 'reason': 'done', 'error': ''}
    session_data = config.active_sessions.get(session_id, {})
    settings     = session_data.get('settings', {})
    user_id      = session_data.get('user_id')
    task_id      = session_data.get('task_id')

    # All sources use same download→upload pipeline now
    mode_text = "Standard"
    if topic_id      is not None: mode_text += f" | 🧵 Src Topic {topic_id}"
    if dest_topic_id is not None: mode_text += f" | 🎯 Dst Topic {dest_topic_id}"

    async def _event_respond(text, reply_markup=None):
        if hasattr(event, 'respond'):
            return await event.respond(text, reply_markup=reply_markup)
        return await event.reply(text, reply_markup=reply_markup)

    if status_message is None:
        status_message = await _event_respond(
            f"🔍 **Checking permissions…**\n"
            f"⚡ Mode: {mode_text}\n"
            f"📍 Source: `{source_id}` → Dest: `{dest_id}`",
            reply_markup=get_progress_keyboard()
        )
    session_data['task_object'] = asyncio.current_task()

    # ── STEP 0: Preflight (group_clone has already done it once) ──────────────
    if not sub_run:
        preflight_ok, preflight_err = await _preflight_check(bot_client, dest_id)
        if not preflight_ok:
            await safe_edit_message(status_message, preflight_err)
            config.active_sessions.pop(session_id, None)
            return

    # ── STEP 0b: PTB Bot singleton ────────────────────────────────────────────
    try:
        ptb_bot = await config.get_ptb_bot()
    except Exception as e:
        config.logger.warning(f"PTB init failed (will use bot_client only): {e}")
        ptb_bot = None

    # ── STEP 0c: Download custom thumbnail once (if user set one) ─────────────
    custom_thumb_path = None
    thumbnail_file_id = settings.get('thumbnail_file_id')
    if thumbnail_file_id:
        try:
            thumb_io = await bot_client.download_media(thumbnail_file_id, in_memory=True)
            custom_thumb_path = f"/tmp/custom_thumb_{user_id}_{int(time.time())}.jpg"
            with open(custom_thumb_path, 'wb') as f:
                f.write(bytes(thumb_io.getvalue()))
            config.logger.info(f"✅ Custom thumbnail ready: {custom_thumb_path}")
        except Exception as e:
            config.logger.warning(f"Custom thumbnail download failed: {e}")
            custom_thumb_path = None

    thumb_note = " | 🖼️ Custom Thumb" if custom_thumb_path else ""
    if not sub_run:
        await safe_edit_message(
            status_message,
            f"🚀 **Starting Transfer…**\n"
            f"⚡ Mode: {mode_text}{thumb_note}\n"
            f"📍 Source: `{source_id}` → Dest: `{dest_id}`",
            reply_markup=get_progress_keyboard()
        )

    # ── State vars ────────────────────────────────────────────────────────────
    total_success      = 0
    total_size         = 0
    total_skipped      = 0
    deleted_msgs       = 0
    consecutive_errors = 0
    idx                = 0
    last_seen_id       = start_msg - 1
    overall_start      = time.time()

    async def _should_stop() -> bool:
        if config.global_stop_flag or session_id not in config.active_sessions:
            return True
        if session_data.get('stop_flag'):
            return True
        if task_id:
            return await db.check_stop_signal(task_id)
        return False

    def _progress_text(title: str, extra: str = "") -> str:
        ram_used  = session_data.get('ram_used',  0)
        ram_total = session_data.get('ram_total', 0)
        ram_line  = _ram_bar(ram_used, ram_t
