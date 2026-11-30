"""
handlers.py  –  All Telegram bot handlers  (v6.1 — Pyrofork)

v6.1 changes:
  • Thumbnail support ADDED:
    - set_thumbnail_{sid} callback → sets step to 'wait_thumbnail'
    - remove_thumbnail_{sid} callback → clears thumbnail from settings
    - wait_thumbnail step in clone_step_handler → saves photo file_id
    - _get_settings_kb() helper for consistent thumbnail_set tracking
  • Premium price isolation via payments_db.py changes (no handler change needed)
"""

import asyncio
import re
import uuid
import time
import datetime
import os

from pyrogram import Client, filters, StopPropagation
from pyrogram.types import (
    Message, CallbackQuery,
    InlineKeyboardButton, InlineKeyboardMarkup,
)
from pyrogram.errors import (
    SessionPasswordNeeded, PhoneCodeInvalid, PhoneCodeExpired,
    PhoneNumberInvalid, PasswordHashInvalid, FloodWait,
)

import config
from keyboards import (
    get_settings_keyboard, get_confirm_keyboard,
    get_skip_keyboard, get_clone_info_keyboard,
    get_progress_keyboard,
)
from transfer import transfer_process
from group_clone import list_forum_topics, group_transfer_process
import database as db
from session_manager import session_manager
from heroku_manager import heroku_manager
from utils import (
    human_readable_size, time_formatter,
    extract_link_info,
)


# ── MODULE-LEVEL STATE ────────────────────────────────────────────────────────

LOGIN_STATES: dict = {}
HEROKU_MODE = bool(os.environ.get("HEROKU_API_TOKEN") and os.environ.get("HEROKU_APP_NAME"))

DYNO_RAM_LABELS = {
    "free":          "512 MB RAM",
    "eco":           "512 MB RAM",
    "basic":         "512 MB RAM",
    "standard-1x":  "512 MB RAM",
    "standard-2x":  "1 GB RAM",
    "performance-m": "2.5 GB RAM",
    "performance-l": "14 GB RAM",
}

def get_dyno_label() -> str:
    size = os.environ.get("WORKER_DYNO_SIZE", "standard-1x").lower().strip()
    return DYNO_RAM_LABELS.get(size, size)

DYNOS_PER_PAGE = 5


# ── REGISTER ALL HANDLERS ─────────────────────────────────────────────────────

def register_handlers(bot_client: Client):

    # ── Shared utilities ──────────────────────────────────────────────────────

    async def get_user_status(user_id: int) -> str:
        if user_id == config.ADMIN_ID:
            return "ADMIN"
        is_valid, _, _ = await db.check_user(user_id)
        return "PAID" if is_valid else "FREE"

    async def get_active_subscriber_count() -> int:
        try:
            users = await db.get_all_users()
            now   = time.time()
            return sum(1 for u in users if u[1] and u[1] > now)
        except Exception:
            return 0

    def format_expiry_ist(expiry_ts: float) -> str:
        utc_dt = datetime.datetime.fromtimestamp(expiry_ts, datetime.timezone.utc)
        ist_dt = utc_dt + datetime.timedelta(hours=5, minutes=30)
        return ist_dt.strftime('%d %b %Y, %I:%M %p IST')

    def find_session_for_user(user_id: int):
        for sid, data in config.active_sessions.items():
            if data.get('user_id') == user_id:
                return sid
        return None

    def cancel_existing_sessions(user_id: int) -> int:
        to_delete = [
            sid for sid, data in config.active_sessions.items()
            if data.get('user_id') == user_id
        ]
        for sid in to_delete:
            task = config.active_sessions[sid].get('task_object')
            if task and not task.done():
                task.cancel()
            del config.active_sessions[sid]
        return len(to_delete)

    async def _kill_user_dyno(user_id: int) -> str:
        dyno_rec = await db.get_user_dyno(user_id)
        if not dyno_rec:
            return ""
        task_id = dyno_rec.get('task_id')
        if task_id:
            await db.request_task_stop(task_id)
        dyno_name = dyno_rec.get('dyno_name')
        killed    = False
        if dyno_name and HEROKU_MODE:
            killed = await heroku_manager.kill_dyno(dyno_name)
        await db.clear_user_dyno(user_id)
        if killed:
            return f"🖥️ Dyno `{dyno_name}` killed."
        elif dyno_name:
            return f"⚠️ Dyno API call failed but DB cleared. ({dyno_name})"
        return "🛑 Task stopped."

    def _make_ram_bar(ram_used: int, ram_total: int) -> str:
        if not ram_total:
            return "🧠 RAM: Waiting for data..."
        pct      = ram_used / ram_total * 100
        used_mb  = ram_used  / (1024 * 1024)
        total_mb = ram_total / (1024 * 1024)
        filled   = min(10, int(pct / 10))
        bar      = "█" * filled + "░" * (10 - filled)
        icon     = "✅" if pct < 60 else ("⚠️" if pct < 80 else "🔴")
        return f"🧠 {bar} {pct:.1f}% | `{used_mb:.0f}/{total_mb:.0f} MB` {icon}"

    def _build_dynos_page(dynos: list, page: int):
        now         = time.time()
        total       = len(dynos)
        total_pages = max(1, (total + DYNOS_PER_PAGE - 1) // DYNOS_PER_PAGE)
        page        = max(0, min(page, total_pages - 1))
        start       = page * DYNOS_PER_PAGE
        end         = start + DYNOS_PER_PAGE
        page_dynos  = dynos[start:end]
        active_count = sum(
            1 for d in dynos
            if d.get('status') == 'running' and d.get('last_ping') and now - d['last_ping'] < 30
        )
        msg  = f"🖥️ **Dyno Panel** | Page {page+1}/{total_pages}\n"
        msg += f"Active: **{active_count}** / Total: **{total}**\n"
        msg += "━━━━━━━━━━━━━━━━\n\n"
        for rec in page_dynos:
            uid        = rec.get('user_id', '?')
            fname      = rec.get('first_name', 'User')
            raw_tid    = rec.get('task_id')
            task_short = (raw_tid[:8] + "…") if raw_tid else "–"
            dyno_name  = rec.get('dyno_name') or '–'
            status     = rec.get('status', 'unknown')
            started_at = rec.get('started_at', 0)
            last_ping  = rec.get('last_ping', 0)
            ram_used   = rec.get('ram_used', 0)
            ram_total  = rec.get('ram_total', 0)
            label      = rec.get('label', '')
            alive      = (last_ping and now - last_ping < 30)
            if status == 'running' and alive:       status_icon = "🟢 Running"
            elif status == 'running' and not alive: status_icon = "🟡 Stale (no ping >30s)"
            else:                                   status_icon = "⚫ Stopped"
            running_sec = int(now - started_at) if started_at else 0
            running_fmt = time_formatter(running_sec) if running_sec else "–"
            ram_line    = _make_ram_bar(ram_used, ram_total) if ram_total else "🧠 RAM: Waiting..."
            msg += (
                f"👤 [{fname}](tg://user?id={uid}) (`{uid}`)\n"
                f"🖥️ `{dyno_name}` | {status_icon}\n"
                f"{ram_line}\n"
                f"📊 `{label}`\n"
                f"⏱️ Uptime: `{running_fmt}` | Task: `{task_short}`\n"
                f"🛑 `/kill_dyno {dyno_name}`\n\n"
            )
        if not HEROKU_MODE:
            msg += "\n⚠️ HEROKU_API_TOKEN / HEROKU_APP_NAME not set."
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("◀️ Prev",    callback_data=f"dynos_page_{page-1}"))
        nav.append(    InlineKeyboardButton("🔄 Refresh", callback_data=f"dynos_page_{page}"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton("Next ▶️",    callback_data=f"dynos_page_{page+1}"))
        markup = InlineKeyboardMarkup([nav]) if nav else None
        return msg, markup

    async def _safe_cb_edit(query: CallbackQuery, text: str, markup=None):
        """Edit the callback message, catching all exceptions."""
        try:
            await query.message.edit_text(text, reply_markup=markup)
        except Exception as e:
            config.logger.error(f"_safe_cb_edit failed: {e}")

    # ── THUMBNAIL HELPER ──────────────────────────────────────────────────────
    # Returns settings keyboard with correct thumbnail_set status from session.

    def _get_settings_kb(sid: str) -> InlineKeyboardMarkup:
        """Get settings keyboard with current thumbnail status from session."""
        session       = config.active_sessions.get(sid, {})
        dest_topic_id = session.get('dest_topic_id')
        thumbnail_set = session.get('settings', {}).get('thumbnail_set', False)
        kb = get_settings_keyboard(sid, dest_topic_id, thumbnail_set=thumbnail_set)
        if session.get('mode') == 'group':
            # Group clone creates the destination topics itself — hide the manual option.
            rows = [
                row for row in kb.inline_keyboard
                if not any((b.callback_data or '').startswith('set_dest_topic_') for b in row)
            ]
            kb = InlineKeyboardMarkup(rows)
        return kb

    # ═══════════════════════════════════════════════════════════════════════════
    # COMMAND HANDLERS
    # ═══════════════════════════════════════════════════════════════════════════

    @bot_client.on_message(filters.command("id"))
    async def id_handler(client: Client, message: Message):
        await message.reply(f"🆔 Chat ID: `{message.chat.id}`")

    @bot_client.on_message(filters.command("start") & filters.private)
    async def start_handler(client: Client, message: Message):
        user_id    = message.from_user.id
        first_name = message.from_user.first_name or "User"
        await db.update_user_name(user_id, first_name)
        status = await get_user_status(user_id)

        if status == "ADMIN":
            await message.reply(
                "👑 **Admin Panel**\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "**Users:** `/add_user ID DUR` · `/revoke ID` · `/users` · `/paid_users`\n"
                "**Dynos:** `/dynos` · `/kill_dyno NAME`\n"
                "**Export:** `/extract_string`\n"
                "**Broadcast:** Reply `/broadcast` to any message\n"
                "**System:** `/set_log CHANNEL_ID` · `/login` · `/clone`"
            )
            return

        if status == "PAID":
            _, session, _ = await db.check_user(user_id)
            login_status  = "✅ Logged In" if session else "❌ Not Logged In"
            users         = await db.get_all_users()
            expiry_ts     = next((u[1] for u in users if u[0] == user_id), 0)
            expiry_str    = format_expiry_ist(expiry_ts) if expiry_ts else "Unknown"
            remaining_sec = max(0, int(expiry_ts - time.time())) if expiry_ts else 0
            rem_days      = remaining_sec // 86400
            rem_hrs       = (remaining_sec % 86400) // 3600
            if rem_days > 0:   rem_str = f"{rem_days}d {rem_hrs}h remaining"
            elif rem_hrs > 0:  rem_str = f"{rem_hrs}h remaining ⚠️"
            else:              rem_str = "Expiring soon! ⚠️"
            dyno_rec  = await db.get_user_dyno(user_id)
            dyno_line = ""
            if dyno_rec and dyno_rec.get('status') == 'running':
                dyno_line = f"\n🖥️ Active Dyno: `{dyno_rec.get('dyno_name', 'Unknown')}`"
            await message.reply(
                f"🚀 **Content Saver Bot**\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 **{first_name}** | {login_status}{dyno_line}\n"
                f"📅 Expires: `{expiry_str}` _(⏳ {rem_str})_\n"
                f"━━━━━━━━━━━━━━━━━━━━\n\n"
                f"`/login` — Connect your Telegram account\n"
                f"`/clone` — Start a new file transfer\n"
                f"`/stop` — Stop transfer & kill dyno\n"
                f"`/kill` — Force stop if transfer is stuck\n"
                f"`/dyno_status` — Check RAM usage\n"
                f"`/cleanup_ram` — Free up RAM during transfer\n"
                f"`/buy` — Renew subscription\n"
                f"`/logout` — Logout\n"
                f"`/help` — Full usage guide",
                reply_markup=get_clone_info_keyboard()
            )
        else:
            active_subs = await get_active_subscriber_count()
            dyno_label  = get_dyno_label()
            await message.reply(
                f"👋 **Welcome to Save Restricted Content Bot!**\n"
                f"━━━━━━━━━━━━━━━━━━━━\n\n"
                f"Kisi bhi **private ya public** Telegram channel/group se files forward karo —\n"
                f"chahe **forwarding band** ho tab bhi. **Topics/Threads** bhi supported hain.\n\n"
                f"✅ Dedicated **{dyno_label}** per user\n"
                f"✅ Forward-restricted channel/group supported\n"
                f"✅ Topics/Threads groups supported\n"
                f"✅ 2GB+ files · Smart caption & filename editing\n"
                f"✅ Custom transfer thumbnail support\n\n"
                f"👥 **{active_subs}** active subscribers\n\n"
                f"Access lene ke liye 👉 `/buy` command send karo"
            )

    @bot_client.on_message(filters.command("help") & filters.private)
    async def help_handler(client: Client, message: Message):
        user_id = message.from_user.id
        if user_id == config.ADMIN_ID:
            await message.reply(
                "👑 **Admin Guide**\n"
                "━━━━━━━━━━━━━━━━━━━━\n\n"
                "**Users:** `/add_user ID DUR` (e.g. `30d`, `1h`, `7d`)\n"
                "**Revoke:** `/revoke ID`\n"
                "**Dynos:** `/dynos`\n"
                "**Broadcast:** Reply `/broadcast` to any message\n"
                "**Export sessions:** `/extract_string`"
            )
            return
        await message.reply(
            "📚 **User Guide**\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "**Step 1 — Buy / Renew**\n"
            f"Use `/buy` → Contact {config.OWNER_USERNAME} to purchase your plan.\n\n"
            "**Step 2 — Login**\n"
            "Use `/login` → send phone: `+91XXXXXXXXXX`\n"
            "→ OTP format: `1-2-3-4-5` (dashes optional)\n"
            "→ If 2FA: enter your Telegram password\n\n"
            "**Step 3 — Clone**\n"
            "Use `/clone` → you need 3 things:\n"
            "  1 First message link (start point)\n"
            "  2 Last message link (end point)\n"
            "  3 Destination channel/group ID\n\n"
            "**Whole forum group (all topics)**\n"
            "Use `/clonegroup` → send ONE link from the group → pick topics → send the destination. "
            "Every topic is copied one after another, automatically.\n\n"
            "**Thumbnail Set Karne Ka Tarika:**\n"
            "1 `/clone` start karo\n"
            "2 Settings mein **Set Transfer Thumbnail** dabao\n"
            "3 Koi bhi photo bhejo (as image)\n"
            "4 Woh thumbnail saare videos pe lagega!\n\n"
            "**Message link kaise milega?**\n"
            "Message pe long press karo → Copy Link\n"
            "Private: `https://t.me/c/1234567/100`\n"
            "Public: `https://t.me/channelname/100`\n"
            "Forum topic: `https://t.me/c/1234567/5/100`\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "`/login` `/logout` `/clone` `/clonegroup` `/stop` `/kill`\n"
            "`/cancel` `/dyno_status` `/cleanup_ram` `/buy` `/id`\n\n"
            f"Help chahiye? {config.OWNER_USERNAME}"
        )

    @bot_client.on_message(filters.command("buy") & filters.private)
    async def buy_handler(client: Client, message: Message):
        await message.reply(f"Contact {config.OWNER_USERNAME} to purchase Premium Save Restricted Plan")

    @bot_client.on_message(filters.command("login") & filters.private)
    async def login_start(client: Client, message: Message):
        user_id = message.from_user.id
        if user_id != config.ADMIN_ID:
            is_valid, _, _ = await db.check_user(user_id)
            if not is_valid:
                await message.reply("❌ Subscription Required. Use `/buy` first.")
                return
        _, session, _ = await db.check_user(user_id)
        if session:
            await message.reply("✅ Already logged in!\n\nUse `/logout` to switch accounts.")
            return
        LOGIN_STATES[user_id] = {'state': 'PHONE'}
        await message.reply(
            "Login — Step 1/3\n\n"
            "Apna phone number international format mein bhejo.\n\n"
            "Example: `+91XXXXXXXXXX`"
        )

    @bot_client.on_message(filters.command("logout") & filters.private)
    async def logout_handler(client: Client, message: Message):
        await db.update_user_session(message.from_user.id, None, None)
        await message.reply("Logged out successfully.")

    @bot_client.on_message(filters.command("stop") & filters.private)
    async def stop_command_handler(client: Client, message: Message):
        user_id    = message.from_user.id
        session_id = find_session_for_user(user_id)
        if session_id:
            config.active_sessions[session_id]['stop_flag'] = True
            task = config.active_sessions[session_id].get('task_object')
            if task and not task.done():
                task.cancel()
        dyno_kill_msg = await _kill_user_dyno(user_id)
        if session_id or dyno_kill_msg:
            reply = "Transfer Stopped!"
            if dyno_kill_msg: reply += f"\n{dyno_kill_msg}"
            reply += "\n\nUse `/clone` to start a new transfer."
            await message.reply(reply)
        else:
            await message.reply("No active transfer found.")

    @bot_client.on_message(filters.command("cancel") & filters.private)
    async def cancel_command_handler(client: Client, message: Message):
        user_id    = message.from_user.id
        session_id = find_session_for_user(user_id)
        parts      = []
        if session_id:
            del config.active_sessions[session_id]
            parts.append("Session cancelled.")
        if user_id in LOGIN_STATES:
            del LOGIN_STATES[user_id]
            parts.append("Login/purchase cancelled.")
        dyno_kill_msg = await _kill_user_dyno(user_id)
        if dyno_kill_msg: parts.append(dyno_kill_msg)
        if parts:
            await message.reply("Cancelled.\n" + "\n".join(parts) + "\n\nUse `/clone` to start again.")
        else:
            await message.reply("Nothing active to cancel.")

    @bot_client.on_message(filters.command("kill") & filters.private)
    async def user_kill_handler(client: Client, message: Message):
        user_id = message.from_user.id
        if user_id != config.ADMIN_ID:
            is_valid, _, _ = await db.check_user(user_id)
            if not is_valid:
                await message.reply("❌ No active subscription.")
                return
        cancel_existing_sessions(user_id)
        dyno_kill_msg = await _kill_user_dyno(user_id)
        if dyno_kill_msg:
            await message.reply(f"Done! {dyno_kill_msg}\n\nUse `/clone` to start a new transfer.")
        else:
            await message.reply("No active dyno found. Use `/clone` directly.")

    @bot_client.on_message(filters.command("dyno_status") & filters.private)
    async def dyno_status_handler(client: Client, message: Message):
        user_id = message.from_user.id
        if user_id != config.ADMIN_ID:
            is_valid, _, _ = await db.check_user(user_id)
            if not is_valid:
                await message.reply("❌ No active subscription.")
                return
        dyno_rec = await db.get_user_dyno(user_id)
        if not dyno_rec or dyno_rec.get('status') != 'running':
            await message.reply("No active dyno. Start with `/clone`.")
            return
        ram_used  = dyno_rec.get('ram_used', 0)
        ram_total = dyno_rec.get('ram_total', 0)
        label     = dyno_rec.get('label', '')
        dyno_name = dyno_rec.get('dyno_name', 'Unknown')
        ping_ago  = int(time.time() - dyno_rec.get('last_ping', 0))
        ram_bar   = _make_ram_bar(ram_used, ram_total)
        pct       = ram_used / ram_total * 100 if ram_total else 0
        tip = ""
        if pct >= 80:   tip = "\nRAM critical! Use `/cleanup_ram`."
        elif pct >= 60: tip = "\nRAM high. Consider `/cleanup_ram`."
        await message.reply(
       
