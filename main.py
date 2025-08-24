# main.py
"""
Broadcast Manager Bot with:
- admin panel (admins add/remove, export, maintenance, clear db)
- referrals (require referrals to add channels)
- persistent states (so interactive flows survive restarts)
- new-user notification to admins
- add/remove/list per-user channels, global channels table
- admin broadcast to users & channels (preview + confirm)
- schedule messages (per-user)
- mandatory channel join + Verify flow (users must join specified channels to proceed)
Python 3.8 compatible. For python-telegram-bot v20+ (async).
"""

import sqlite3
import asyncio
import csv
import json
import os
import time
from typing import Optional, Dict, Any, Tuple, List
from datetime import datetime, timedelta

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ChatMemberAdministrator,
    ChatMemberOwner,
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

# ---------------- CONFIG ----------------
BOT_TOKEN = "7780123421:AAFrjy7NZJbC7zdXqOBdaKK2Jg9Q933Q7rw"   # <-- put your token here
DEFAULT_ADMIN = 7260041021              # <-- replace with your numeric Telegram ID
PERSIST_STATE_TABLE = "persist_states"
MAINTENANCE_KEY = "maintenance_mode"

# Referral config
REFS_REQUIRED_PER_CHANNEL = 1  # require 2 referrals to allow adding channels

# Mandatory channels that users MUST join before certain actions (add channel)
# Use public channel usernames like "@mychannel" or numeric chat_id like -1001234567890 for private channels.
MANDATORY_CHANNELS = [
    # Put your required channels here
      "@TaxMeBaby",
      "@HeyNarci",
]

# ---------------- DATABASE SETUP ----------------
db = sqlite3.connect("broadcast_data.db", check_same_thread=False)
cur = db.cursor()

cur.execute("CREATE TABLE IF NOT EXISTS subs (user INTEGER, channel TEXT)")
cur.execute("CREATE TABLE IF NOT EXISTS channels (chat_id INTEGER PRIMARY KEY, title TEXT, added_by INTEGER, added_ts INTEGER)")
cur.execute("CREATE TABLE IF NOT EXISTS users (user INTEGER PRIMARY KEY, name TEXT, username TEXT, first_seen INTEGER)")
cur.execute("CREATE TABLE IF NOT EXISTS admins (user INTEGER PRIMARY KEY)")
cur.execute("CREATE TABLE IF NOT EXISTS events (user INTEGER, event TEXT, ts INTEGER)")
cur.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
cur.execute("CREATE TABLE IF NOT EXISTS referrals (referrer INTEGER, referred INTEGER PRIMARY KEY, ts INTEGER)")
cur.execute("CREATE TABLE IF NOT EXISTS " + PERSIST_STATE_TABLE + " (user INTEGER PRIMARY KEY, state TEXT, data TEXT)")
db.commit()

# ensure default admin exists
cur.execute("INSERT OR IGNORE INTO admins (user) VALUES (?)", (DEFAULT_ADMIN,))
db.commit()

# ---------------- IN-MEM CACHES ----------------
user_channels: Dict[int, List[str]] = {}
seen_users = set()
admins = set()
states: Dict[int, Dict[str, Any]] = {}   # ephemeral mirror for persisted states
schedules = {}  # ephemeral scheduled jobs (not persisted)

# reload caches
for u, c in cur.execute("SELECT user, channel FROM subs"):
    user_channels.setdefault(u, []).append(c)
for (u,) in cur.execute("SELECT user FROM users"):
    seen_users.add(u)
for (a,) in cur.execute("SELECT user FROM admins"):
    admins.add(a)
for row in cur.execute("SELECT user, state, data FROM " + PERSIST_STATE_TABLE):
    try:
        u, st, data = row
        parsed = None
        if data:
            try:
                parsed = json.loads(data)
            except Exception:
                parsed = None
        states[u] = {"state": st, "data": parsed}
    except Exception:
        pass

# ---------------- TEXTS (centralized) ----------------
TEXTS = {
    "new_user_admin": "🆕 <b>New User!</b>\nTotal: [{total}]\nName: {name}\nUsername: {username}\nID: <code>{uid}</code>",
    "start_user": "✨ <b>Yo!</b> Welcome to <i>Broadcast Manager</i> — hit /menu to open your panel.",
    "no_access": "🚫 Not allowed. Admins only, my friend.",
    "maintenance_on": "🔒 <b>Maintenance:</b> bot is in maintenance mode. Only admins can use it.",
    "maintenance_off": "🔓 Bot live — good vibes only.",
    "added_channel": "✅ Channel saved: <code>{chat_id}</code> — I must be admin there to post.",
    "invalid_channel": "❌ Can't access that channel. Make sure I am added & promoted.",
    "admin_added": "✅ Admin added: <b>{name}</b> ({username}) — ID: <code>{uid}</code>",
    "admin_removed": "🗑️ Admin removed: <code>{uid}</code>",
    "confirm_clear_prompt": "⚠️ You are about to CLEAR DATABASE. This is irreversible. Confirm?",
    "confirm_bcast_prompt": "📣 Preview:\n\n{preview}\n\nConfirm broadcast to {target}?",
    "export_ready": "📁 Export ready: sending file...",
    "admin_panel_title": "⚙️ <b>Admin Panel</b> — Tools & vibes",
    "user_panel_title": "📋 <b>User Panel</b> — Manage your channels",
    "ref_required_msg": "🙌 You need {need} referrals to add a channel.\nYour referrals: {have}\nShare: {link}\nAfter friends start using that link, try adding again.",
    "verify_join_prompt": "🔐 Please join these channels before continuing. Tap join buttons then press Verify.",
    "verified_ok": "🎉 Verified — you joined all required channels. You may proceed.",
    "verified_fail": "⚠ Verification failed — you still miss: {missing}",
}

# ---------------- HELPERS ----------------
def now_ts() -> int:
    return int(time.time())

def set_maintenance(on: bool):
    cur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (MAINTENANCE_KEY, "1" if on else "0"))
    db.commit()

def is_maintenance_on() -> bool:
    cur.execute("SELECT value FROM settings WHERE key = ?", (MAINTENANCE_KEY,))
    row = cur.fetchone()
    return bool(row and row[0] == "1")

def record_event(user: int, event: str):
    cur.execute("INSERT INTO events (user, event, ts) VALUES (?, ?, ?)", (user, event, now_ts()))
    db.commit()

def ensure_user_record(u: int, name: str, username: str):
    if u not in seen_users:
        t = now_ts()
        cur.execute("INSERT OR REPLACE INTO users(user, name, username, first_seen) VALUES (?, ?, ?, ?)", (u, name, username or "", t))
        db.commit()
        seen_users.add(u)

def refresh_admins():
    global admins
    admins = {row[0] for row in cur.execute("SELECT user FROM admins")}
refresh_admins()

def persist_set_state(user: int, state: str, data: Optional[Dict[str, Any]] = None):
    data_json = json.dumps(data) if data is not None else None
    cur.execute("INSERT OR REPLACE INTO " + PERSIST_STATE_TABLE + " (user, state, data) VALUES (?, ?, ?)", (user, state, data_json))
    db.commit()
    states[user] = {"state": state, "data": data}

def persist_clear_state(user: int):
    cur.execute("DELETE FROM " + PERSIST_STATE_TABLE + " WHERE user = ?", (user,))
    db.commit()
    if user in states:
        del states[user]

def get_persist_state(user: int) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    s = states.get(user)
    if s:
        return s.get("state"), s.get("data")
    cur.execute("SELECT state, data FROM " + PERSIST_STATE_TABLE + " WHERE user = ?", (user,))
    row = cur.fetchone()
    if row:
        st, data = row
        parsed = None
        if data:
            try:
                parsed = json.loads(data)
            except Exception:
                parsed = None
        return st, parsed
    return None, None

def add_channel_global(chat_id: int, title: str, added_by: int):
    cur.execute("INSERT OR IGNORE INTO channels (chat_id, title, added_by, added_ts) VALUES (?, ?, ?, ?)", (chat_id, title or "—", added_by, now_ts()))
    db.commit()

def get_top_users(days: Optional[int] = None, limit: int = 10):
    if days is None:
        cur.execute("SELECT user, COUNT(*) as cnt FROM events GROUP BY user ORDER BY cnt DESC LIMIT ?", (limit,))
    else:
        cutoff = now_ts() - days * 86400
        cur.execute("SELECT user, COUNT(*) as cnt FROM events WHERE ts >= ? GROUP BY user ORDER BY cnt DESC LIMIT ?", (cutoff, limit))
    return cur.fetchall()

# Referral helpers
def get_ref_count(user_id: int) -> int:
    cur.execute("SELECT COUNT(*) FROM referrals WHERE referrer = ?", (user_id,))
    r = cur.fetchone()
    return r[0] if r else 0

def record_referral(referrer_id: int, referred_id: int) -> bool:
    try:
        cur.execute("INSERT OR IGNORE INTO referrals (referrer, referred, ts) VALUES (?, ?, ?)", (referrer_id, referred_id, now_ts()))
        db.commit()
        return True
    except Exception:
        return False

def get_top_referrers(limit: int = 10):
    cur.execute("SELECT referrer, COUNT(*) as cnt FROM referrals GROUP BY referrer ORDER BY cnt DESC LIMIT ?", (limit,))
    return cur.fetchall()

# ---------------- MANDATORY JOIN HELPERS ----------------
async def check_user_in_channel(ctx: ContextTypes.DEFAULT_TYPE, user_id: int, chan: Any) -> bool:
    """
    chan: '@username' or numeric chat_id (int or numeric string)
    Returns True if user is member/administrator/creator; False otherwise.
    For private channels the bot usually must be a member/admin to query membership.
    """
    try:
        chat_ref = chan
        if isinstance(chan, str) and chan.lstrip("-").isdigit():
            chat_ref = int(chan)
        # get_chat_member will raise if bot lacks access for private channels
        member = await ctx.bot.get_chat_member(chat_ref, user_id)
        status = getattr(member, "status", None)
        return status in ("creator", "administrator", "member")
    except Exception:
        return False

async def check_mandatory_channels(ctx: ContextTypes.DEFAULT_TYPE, user_id: int) -> Tuple[bool, List[str]]:
    missing = []
    for ch in MANDATORY_CHANNELS:
        ok = await check_user_in_channel(ctx, user_id, ch)
        if not ok:
            missing.append(str(ch))
    return (len(missing) == 0, missing)

def join_verify_keyboard(missing_channels: List[str]) -> InlineKeyboardMarkup:
    buttons = []
    for ch in missing_channels:
        # if numeric chat id, show a label (no URL); user must join via invite or manually
        if str(ch).lstrip("-").isdigit():
            buttons.append([InlineKeyboardButton(f"Join {ch}", callback_data="noop")])
        else:
            url = f"https://t.me/{str(ch).lstrip('@')}"
            buttons.append([InlineKeyboardButton(f"Join {ch}", url=url)])
    # Verify button
    buttons.append([InlineKeyboardButton("✅ I've Joined — Verify", callback_data="verify_join")])
    return InlineKeyboardMarkup(buttons)

# ---------------- KEYBOARDS ----------------
def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Add Channel", callback_data="add_chan"),
         InlineKeyboardButton("➖ Remove Channel", callback_data="rm_chan")],
        [InlineKeyboardButton("📜 My List", callback_data="my_list"),
         InlineKeyboardButton("📢 Broadcast (to saved channels)", callback_data="bcast_ch")],
        [InlineKeyboardButton("⏰ Schedule", callback_data="schedule"),
         InlineKeyboardButton("🃏 Admin Card", callback_data="admin_card")],
    ])

def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Users", callback_data="adm_users"),
         InlineKeyboardButton("🔥 Top (30d)", callback_data="adm_top30")],
        [InlineKeyboardButton("🏆 Top (lifetime)", callback_data="adm_topall"),
         InlineKeyboardButton("📢 Bcast Users", callback_data="adm_bcast")],
        [InlineKeyboardButton("🌐 Bcast Channels", callback_data="adm_bcast_ch"),
         InlineKeyboardButton("➕ Add Admin", callback_data="adm_add")],
        [InlineKeyboardButton("➖ Del Admin", callback_data="adm_del"),
         InlineKeyboardButton("🧾 Admins List", callback_data="adm_list")],
        [InlineKeyboardButton("🔎 Refs Top", callback_data="adm_refs"),
         InlineKeyboardButton("🔁 Export Users", callback_data="adm_export_users")],
        [InlineKeyboardButton("🔁 Export Admins", callback_data="adm_export_admins"),
         InlineKeyboardButton("🔁 Export Refs", callback_data="adm_export_refs")],
        [InlineKeyboardButton("🔧 Toggle Maint.", callback_data="adm_maint"),
         InlineKeyboardButton("🗑 Clear DB", callback_data="adm_clear")],
    ])

def confirm_keyboard(action_tag: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Yes", callback_data=f"confirm_yes::{action_tag}"),
         InlineKeyboardButton("❌ No", callback_data=f"confirm_no::{action_tag}")]
    ])

# ---------------- HANDLERS ----------------
async def entry(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = user.id
    name = user.full_name or "Unknown"
    uname = f"@{user.username}" if user.username else "—"

    # Parse deep /start payload for referrals: "/start ref<id>"
    deep_id = None
    if update.message and update.message.text:
        parts = update.message.text.split()
        if len(parts) > 1 and parts[1].startswith("ref"):
            try:
                deep_id = int(parts[1][3:])
            except Exception:
                deep_id = None

    # Check if user already exists
    cur.execute("SELECT 1 FROM users WHERE user = ?", (uid,))
    already_exists = cur.fetchone() is not None

    # If new and deep referral present, record it
    if deep_id and not already_exists and deep_id != uid:
        recorded = record_referral(deep_id, uid)
        if recorded:
            try:
                rcount = get_ref_count(deep_id)
                try:
                    await ctx.bot.send_message(deep_id, f"⚡ You got a new referral! Total referrals: {rcount}\nUse /menu to check perks.")
                except Exception:
                    pass
            except Exception:
                pass

    # maintenance
    if is_maintenance_on() and uid not in admins:
        await update.message.reply_text(TEXTS["maintenance_on"], parse_mode="HTML")
        return

    # ensure user and record event
    ensure_user_record(uid, name, user.username or "")
    record_event(uid, "start")

    # new user notify to admins (if first_seen very recent)
    cur.execute("SELECT first_seen FROM users WHERE user = ?", (uid,))
    row = cur.fetchone()
    if row:
        first_seen = row[0]
        if now_ts() - first_seen < 6:
            cur.execute("SELECT COUNT(*) FROM users")
            total = cur.fetchone()[0]
            stylized_name = f"{name}"
            msg = TEXTS["new_user_admin"].format(total=total, name=stylized_name, username=uname, uid=uid)
            for (aid,) in cur.execute("SELECT user FROM admins"):
                try:
                    await ctx.bot.send_message(aid, msg, parse_mode="HTML")
                except Exception:
                    pass

    # show user panel (or block if mandatory join at start desired — currently we let users see panel)
    await update.message.reply_text(TEXTS["start_user"], reply_markup=main_keyboard(), parse_mode="HTML")

async def menu_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    data = q.data
    await q.answer()

    # maintenance
    if is_maintenance_on() and uid not in admins:
        await q.message.reply_text(TEXTS["maintenance_on"], parse_mode="HTML")
        return

    # ------ handle verify_join callback first ------
    if data == "verify_join":
        all_ok, missing = await check_mandatory_channels(ctx, uid)
        if all_ok:
            # resume previously stored intent if exists
            st, stdata = get_persist_state(uid)
            persist_clear_state(uid)
            # if awaiting_add_after_join was set, switch to adding_channel
            if st == "awaiting_add_after_join":
                persist_set_state(uid, "adding_channel", None)
                await q.message.reply_text(TEXTS["verified_ok"])
                await q.message.reply_text("📨 Now send the channel username (like @channelname) or numeric chat_id to add it.")
            else:
                await q.message.reply_text(TEXTS["verified_ok"])
        else:
            await q.message.reply_text(TEXTS["verified_fail"].format(missing="\n".join(missing)), reply_markup=join_verify_keyboard(missing))
        return

    # noop (placeholder) button
    if data == "noop":
        await q.answer("Open the link to join the channel in your Telegram client.", show_alert=False)
        return

    # ---------- USER ACTIONS ----------
    if data == "add_chan":
        # Admin bypass
        if uid in admins:
            persist_set_state(uid, "adding_channel", None)
            await q.message.reply_text("📨 (Admin) Send channel username (like @name) OR numeric chat_id. I'll try to save it.")
            return

        # Check mandatory channels membership
        all_ok, missing = await check_mandatory_channels(ctx, uid)
        if not all_ok:
            persist_set_state(uid, "awaiting_add_after_join", {"missing": missing})
            await q.message.reply_text(TEXTS["verify_join_prompt"], reply_markup=join_verify_keyboard(missing))
            return

        # referral threshold
        refs = get_ref_count(uid)
        if refs < REFS_REQUIRED_PER_CHANNEL:
            try:
                me = await ctx.bot.get_me()
                bot_username = me.username or "<botname>"
                link = f"https://t.me/{bot_username}?start=ref{uid}"
            except Exception:
                link = f"https://t.me/<botusername>?start=ref{uid}"
            need = max(0, REFS_REQUIRED_PER_CHANNEL - refs)
            await q.message.reply_text(TEXTS["ref_required_msg"].format(need=need, have=refs, link=link))
            return

        # passed both checks -> allow add
        persist_set_state(uid, "adding_channel", None)
        await q.message.reply_text("📨 Send the channel username (like @channelname) or numeric chat_id. (Bot must already be added & admin there.)")
        return

    elif data == "rm_chan":
        persist_set_state(uid, "removing_channel", None)
        await q.message.reply_text("❌ Send channel username or chat_id to remove from your list.")
        return

    elif data == "my_list":
        chs = [c for c in user_channels.get(uid, []) if c]
        await q.message.reply_text("📋 Channels:\n" + ("\n".join(chs) if chs else "⚠ No channels yet."))
        return

    elif data == "bcast_ch":
        persist_set_state(uid, "bcasting_channels", None)
        await q.message.reply_text("💬 Send the message you want to broadcast to YOUR saved channels.")
        return

    elif data == "schedule":
        persist_set_state(uid, "scheduling_setup", None)
        await q.message.reply_text("⏱ Send the message you want to schedule for your channels.")
        return

    elif data == "admin_card":
        cur.execute("SELECT user FROM admins")
        admin_rows = cur.fetchall()
        if not admin_rows:
            await q.message.reply_text("No admins configured.")
            return
        texts = []
        for (aid,) in admin_rows:
            cur.execute("SELECT name, username FROM users WHERE user = ?", (aid,))
            r = cur.fetchone()
            if r:
                name, uname = r
                uname = f"@{uname}" if uname else "—"
            else:
                name, uname = "—", "—"
            texts.append(f"👑 {name}\nUsername: {uname}\nID: <code>{aid}</code>")
        await q.message.reply_text("🃏 Admin Card\n\n" + "\n\n".join(texts), parse_mode="HTML")
        return

    # ---------- ADMIN ACTIONS ----------
    if data.startswith("adm_"):
        if uid not in admins:
            await q.message.reply_text(TEXTS["no_access"])
            return

        if data == "adm_users":
            cur.execute("SELECT COUNT(*) FROM users")
            total = cur.fetchone()[0]
            await q.message.reply_text(f"📊 Total users: {total}")
            return

        if data == "adm_top30":
            rows = get_top_users(days=30, limit=10)
            msg = "🔥 Top users (30d):\n"
            for user_id, cnt in rows:
                cur.execute("SELECT name FROM users WHERE user = ?", (user_id,))
                r = cur.fetchone()
                display = (r[0] if r else str(user_id))
                msg += f"• {display} — {cnt}\n"
            await q.message.reply_text(msg)
            return

        if data == "adm_topall":
            rows = get_top_users(days=None, limit=10)
            msg = "🏆 Top users (lifetime):\n"
            for user_id, cnt in rows:
                cur.execute("SELECT name FROM users WHERE user = ?", (user_id,))
                r = cur.fetchone()
                display = (r[0] if r else str(user_id))
                msg += f"• {display} — {cnt}\n"
            await q.message.reply_text(msg)
            return

        if data == "adm_bcast":
            persist_set_state(uid, "admin_bcast_users_prepare", None)
            await q.message.reply_text("💬 Send the message you want to broadcast to ALL users (will preview & ask confirm).")
            return

        if data == "adm_bcast_ch":
            persist_set_state(uid, "admin_bcast_channels_prepare", None)
            await q.message.reply_text("💬 Send the message you want to broadcast to ALL saved channels (preview & confirm).")
            return

        if data == "adm_add":
            persist_set_state(uid, "admin_adding", None)
            await q.message.reply_text("➕ Send the numeric user ID of the user to promote to admin.")
            return

        if data == "adm_del":
            persist_set_state(uid, "admin_removing", None)
            await q.message.reply_text("➖ Send the numeric user ID of the admin to remove.")
            return

        if data == "adm_list":
            cur.execute("SELECT user FROM admins")
            rows = cur.fetchall()
            lines = []
            for (aid,) in rows:
                cur.execute("SELECT name, username FROM users WHERE user = ?", (aid,))
                r = cur.fetchone()
                name = r[0] if r else "—"
                uname = f"@{r[1]}" if r and r[1] else "—"
                lines.append(f"👑 {name} ({uname}) — <code>{aid}</code>")
            await q.message.reply_text("🧾 Admins:\n\n" + "\n\n".join(lines), parse_mode="HTML")
            return

        if data == "adm_maint":
            on = is_maintenance_on()
            set_maintenance(not on)
            await q.message.reply_text(TEXTS["maintenance_off"] if on else TEXTS["maintenance_on"])
            return

        if data == "adm_clear":
            persist_set_state(uid, "adm_clear_confirm", None)
            await q.message.reply_text(TEXTS["confirm_clear_prompt"], reply_markup=confirm_keyboard("clear_db"))
            return

        if data == "adm_export_users":
            path = "export_users.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["user_id", "name", "username", "first_seen"])
                for row in cur.execute("SELECT user, name, username, first_seen FROM users"):
                    writer.writerow(row)
            await q.message.reply_text(TEXTS["export_ready"])
            try:
                await ctx.bot.send_document(uid, document=open(path, "rb"))
                os.remove(path)
            except Exception:
                await q.message.reply_text("❌ Failed sending CSV.")
            return

        if data == "adm_export_admins":
            path = "export_admins.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["admin_id", "name", "username"])
                for (aid,) in cur.execute("SELECT user FROM admins"):
                    cur.execute("SELECT name, username FROM users WHERE user = ?", (aid,))
                    r = cur.fetchone() or ("—", "—")
                    writer.writerow([aid, r[0], r[1]])
            await q.message.reply_text(TEXTS["export_ready"])
            try:
                await ctx.bot.send_document(uid, document=open(path, "rb"))
                os.remove(path)
            except Exception:
                await q.message.reply_text("❌ Failed sending CSV.")
            return

        if data == "adm_export_refs":
            path = "export_refs.csv"
            with open(path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(["referrer", "referred", "ts"])
                for row in cur.execute("SELECT referrer, referred, ts FROM referrals"):
                    writer.writerow(row)
            await q.message.reply_text(TEXTS["export_ready"])
            try:
                await ctx.bot.send_document(uid, document=open(path, "rb"))
                os.remove(path)
            except Exception:
                await q.message.reply_text("❌ Failed sending CSV.")
            return

        if data == "adm_refs":
            rows = get_top_referrers(limit=20)
            if not rows:
                await q.message.reply_text("No referrals yet.")
                return
            text = "🏅 Top Referrers:\n"
            for r_user, cnt in rows:
                cur.execute("SELECT name, username FROM users WHERE user = ?", (r_user,))
                r = cur.fetchone()
                name = r[0] if r else str(r_user)
                uname = f"@{r[1]}" if r and r[1] else "—"
                text += f"• {name} ({uname}) — {cnt}\n"
            await q.message.reply_text(text)
            return

        await q.message.reply_text("⚠ Unknown admin action.")
        return

    # fallback
    await q.message.reply_text("⚠ Unknown action or not allowed.")
    return

async def confirm_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    data = q.data
    await q.answer()
    if "::" not in data:
        await q.message.reply_text("⚠ Invalid confirm token.")
        return
    part, action = data.split("::", 1)
    if part == "confirm_no":
        persist_clear_state(uid)
        await q.message.reply_text("❌ Action cancelled.")
        return

    if action == "clear_db" and uid in admins:
        cur.execute("DELETE FROM subs")
        cur.execute("DELETE FROM channels")
        cur.execute("DELETE FROM users")
        cur.execute("DELETE FROM events")
        cur.execute("DELETE FROM admins")
        cur.execute("DELETE FROM settings")
        cur.execute("DELETE FROM referrals")
        cur.execute("DELETE FROM " + PERSIST_STATE_TABLE)
        db.commit()
        cur.execute("INSERT OR IGNORE INTO admins (user) VALUES (?)", (DEFAULT_ADMIN,))
        db.commit()
        refresh_admins()
        user_channels.clear()
        seen_users.clear()
        states.clear()
        await q.message.reply_text("🗑 All cleared. Default admin re-added.")
        return

    if action == "adm_bcast_users_confirm" and uid in admins:
        st, data_json = get_persist_state(uid)
        if not st or not data_json:
            await q.message.reply_text("❌ Missing broadcast data.")
            return
        txt = data_json.get("preview")
        cur.execute("SELECT user FROM users")
        all_users = [r[0] for r in cur.fetchall()]
        success = fail = 0
        for user_id in all_users:
            try:
                await ctx.bot.send_message(user_id, txt)
                success += 1
            except:
                fail += 1
        persist_clear_state(uid)
        await q.message.reply_text(f"📢 Broadcast Complete!\n✅ {success}\n❌ {fail}")
        return

    if action == "adm_bcast_ch_confirm" and uid in admins:
        st, data_json = get_persist_state(uid)
        if not st or not data_json:
            await q.message.reply_text("❌ Missing broadcast data.")
            return
        txt = data_json.get("preview")
        cur.execute("SELECT chat_id FROM channels")
        chat_ids = [r[0] for r in cur.fetchall()]
        success = fail = 0
        for cid in chat_ids:
            try:
                await ctx.bot.send_message(cid, txt)
                success += 1
            except:
                fail += 1
        persist_clear_state(uid)
        await q.message.reply_text(f"🌐 Channels Broadcast Done!\n✅ {success}\n❌ {fail}")
        return

    await q.message.reply_text("⚠ Unknown confirm action or not authorized.")

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    uid = user.id
    txt = (update.message.text or "").strip()

    # maintenance
    if is_maintenance_on() and uid not in admins:
        await update.message.reply_text(TEXTS["maintenance_on"], parse_mode="HTML")
        return

    # load persisted state
    st, stdata = get_persist_state(uid)

    # ADMIN flows
    if st == "admin_bcast_users_prepare" and uid in admins:
        persist_set_state(uid, "admin_bcast_users_preview", {"preview": txt})
        preview_msg = TEXTS["confirm_bcast_prompt"].format(preview=txt, target="ALL USERS (DM)")
        await update.message.reply_text(preview_msg, reply_markup=confirm_keyboard("adm_bcast_users_confirm"))
        return

    if st == "admin_bcast_channels_prepare" and uid in admins:
        persist_set_state(uid, "admin_bcast_ch_preview", {"preview": txt})
        preview_msg = TEXTS["confirm_bcast_prompt"].format(preview=txt, target="ALL SAVED CHANNELS")
        await update.message.reply_text(preview_msg, reply_markup=confirm_keyboard("adm_bcast_ch_confirm"))
        return

    if st == "admin_adding" and uid in admins:
        try:
            new_admin = int(txt)
            cur.execute("INSERT OR IGNORE INTO admins (user) VALUES (?)", (new_admin,))
            db.commit()
            refresh_admins()
            cur.execute("INSERT OR IGNORE INTO users(user, name, username, first_seen) VALUES (?, ?, ?, ?)", (new_admin, "Unknown", "", now_ts()))
            db.commit()
            await update.message.reply_text(TEXTS["admin_added"].format(name="User", username=f"@{''}", uid=new_admin), parse_mode="HTML")
        except:
            await update.message.reply_text("❌ Invalid ID format.")
        persist_clear_state(uid)
        return

    if st == "admin_removing" and uid in admins:
        try:
            rem = int(txt)
            cur.execute("DELETE FROM admins WHERE user = ?", (rem,))
            db.commit()
            refresh_admins()
            await update.message.reply_text(TEXTS["admin_removed"].format(uid=rem), parse_mode="HTML")
        except:
            await update.message.reply_text("❌ Invalid ID format.")
        persist_clear_state(uid)
        return

    # USER flows
    if st == "adding_channel":
        chan = txt
        try:
            chat = await ctx.bot.get_chat(chan)
            bot_member = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
            if not (isinstance(bot_member, ChatMemberAdministrator) or isinstance(bot_member, ChatMemberOwner)):
                await update.message.reply_text("⚠ I am not admin in that chat. Add & promote me.")
            else:
                user_channels.setdefault(uid, []).append(str(chat.id))
                cur.execute("INSERT INTO subs (user, channel) VALUES (?, ?)", (uid, str(chat.id)))
                add_channel_global(chat.id, chat.title or "—", uid)
                db.commit()
                await update.message.reply_text(TEXTS["added_channel"].format(chat_id=chat.id), parse_mode="HTML")
        except Exception:
            await update.message.reply_text(TEXTS["invalid_channel"])
        persist_clear_state(uid)
        return

    if st == "removing_channel":
        chan = txt
        lst = user_channels.get(uid, [])
        if chan in lst or str(chan) in lst:
            try:
                lst = [x for x in lst if x != chan and x != str(chan)]
                user_channels[uid] = lst
                cur.execute("DELETE FROM subs WHERE user = ? AND channel = ?", (uid, chan))
                db.commit()
                await update.message.reply_text(f"❌ Removed {chan}")
            except:
                await update.message.reply_text("⚠ Failed removing.")
        else:
            await update.message.reply_text("⚠ Channel not found in your list.")
        persist_clear_state(uid)
        return

    if st == "bcasting_channels":
        msg = txt
        targets = list(dict.fromkeys([int(c) for c in user_channels.get(uid, []) if c]))
        success = fail = 0
        for ch in targets:
            try:
                bot_member = await ctx.bot.get_chat_member(ch, ctx.bot.id)
                if not (isinstance(bot_member, ChatMemberAdministrator) or isinstance(bot_member, ChatMemberOwner)):
                    continue
                await ctx.bot.send_message(ch, msg)
                success += 1
            except:
                fail += 1
        await update.message.reply_text(f"📢 Done!\n✅ {success}\n❌ {fail}")
        persist_clear_state(uid)
        return

    if st == "scheduling_setup":
        persist_set_state(uid, "scheduling_wait", {"msg": txt})
        await update.message.reply_text("⏱ Send delay time in minutes (integer).")
        return

    if st == "scheduling_wait":
        data = stdata or {}
        try:
            mins = int(txt)
            msg = data.get("msg", "")
            await update.message.reply_text(f"🕒 Scheduled in {mins} minutes.")
            async def job():
                await asyncio.sleep(mins * 60)
                targets = list(dict.fromkeys([int(c) for c in user_channels.get(uid, []) if c]))
                s = f = 0
                for ch in targets:
                    try:
                        bm = await ctx.bot.get_chat_member(ch, ctx.bot.id)
                        if not (isinstance(bm, ChatMemberAdministrator) or isinstance(bm, ChatMemberOwner)):
                            continue
                        await ctx.bot.send_message(ch, msg)
                        s += 1
                    except:
                        f += 1
                try:
                    await ctx.bot.send_message(uid, f"📢 Scheduled sent!\n✅ {s}\n❌ {f}")
                except:
                    pass
            asyncio.create_task(job())
        except:
            await update.message.reply_text("⚠️ Invalid number.")
        persist_clear_state(uid)
        return

    # default fallback
    record_event(uid, "msg")
    await update.message.reply_text("ℹ Use /menu to manage channels or /admin to open admin panel (admins only).")

# Commands to open panels
async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if is_maintenance_on() and uid not in admins:
        await update.message.reply_text(TEXTS["maintenance_on"])
        return
    await update.message.reply_text(TEXTS["user_panel_title"], reply_markup=main_keyboard(), parse_mode="HTML")

async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if uid not in admins:
        await update.message.reply_text(TEXTS["no_access"])
        return
    await update.message.reply_text(TEXTS["admin_panel_title"], reply_markup=admin_keyboard(), parse_mode="HTML")

# Runner
def main():
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", entry))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CallbackQueryHandler(confirm_callback, pattern="^confirm_"))
    app.add_handler(CallbackQueryHandler(menu_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    print("🤖 Bot running...")
    app.run_polling()

if __name__ == "__main__":
    main()
