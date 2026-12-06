import asyncio
import base64
import hashlib
import hmac
import html
import inspect
import json
import logging
import math
import re
import secrets
import time
from types import SimpleNamespace
from urllib.parse import quote
from datetime import datetime, timedelta, timezone

import aiohttp
from pyrogram import filters
from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import FloodWait, MessageNotModified, UserNotParticipant
from pyrogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault
from pyrogram.types import InlineKeyboardButton as Btn
from pyrogram.types import InlineKeyboardMarkup as Markup

from config import BOT_TOKEN
from database import CURRENT, db
from smallcaps import sc

log = logging.getLogger("filestore")

# temporary admin state: {uid: {"mode": ...}}
def _bot_key():
    bot = CURRENT.get()
    return bot.id if bot is not None else 0


class ScopedState:
    """Conversation state per bot: the same user talking to the main bot and to a clone never shares state."""

    def __init__(self):
        self._d = {}

    def _k(self, uid):
        return (_bot_key(), uid)

    def __getitem__(self, uid):
        return self._d[self._k(uid)]

    def __setitem__(self, uid, value):
        self._d[self._k(uid)] = value

    def __delitem__(self, uid):
        del self._d[self._k(uid)]

    def __contains__(self, uid):
        return self._k(uid) in self._d

    def get(self, uid, default=None):
        return self._d.get(self._k(uid), default)

    def pop(self, uid, *default):
        return self._d.pop(self._k(uid), *default)

    def clear(self):
        key = _bot_key()
        for k in [k for k in self._d if k[0] == key]:
            del self._d[k]


class ScopedSet:
    def __init__(self):
        self._s = set()

    def add(self, uid):
        self._s.add((_bot_key(), uid))

    def discard(self, uid):
        self._s.discard((_bot_key(), uid))

    def __contains__(self, uid):
        return (_bot_key(), uid) in self._s


STATE = ScopedState()
CANCEL = ScopedSet()  # delivery cancel flags (user ids)


# ---------------- log channel ----------------
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")


async def log_event(client, text):
    chan = db.get("log_channel")
    if not chan:
        return
    try:
        await client.send_message(int(chan), text, disable_web_page_preview=True)
    except Exception as e:
        log.warning("log channel send failed: %s", e)


# ---------------- menu button (bot commands) ----------------
USER_CMDS = [
    ("start", "Start the bot"),
    ("plans", "View premium plans"),
    ("myplan", "Your premium status"),
]
ADMIN_CMDS = [
    ("genlink", "Generate a link for a file or message"),
    ("batch", "Create a batch link from channel posts"),
    ("custom_batch", "Create a custom batch of files"),
    ("settings", "Open the settings panel"),
    ("setdb", "Set the database channel"),
    ("addfsub", "Add a force-sub channel"),
    ("delfsub", "Remove a force-sub channel"),
    ("fsubs", "List force-sub channels"),
    ("addpremium", "Grant premium to a user"),
    ("removepremium", "Remove premium from a user"),
    ("premiums", "List premium users"),
    ("testverify", "Test the verification API"),
    ("stats", "Show bot statistics"),
    ("broadcast", "Broadcast a message to all users"),
    ("cancel", "Cancel the current action"),
    ("revoke", "Revoke a permanent link"),
    ("setlog", "Set the log channel"),
    ("connect", "Connect a private channel"),
    ("channels", "List connected channels"),
    ("chanlink", "Make a join link for a connected channel"),
    ("status", "Show bot health and statistics"),
    ("setmirror", "Set the mirror (backup) channel"),
    ("swapdb", "Make the mirror the main DB channel"),
    ("help", "Admin commands guide"),
]
OWNER_CMDS = [
    ("addadmin", "Add an admin"),
    ("deladmin", "Remove an admin"),
    ("admins", "List admins"),
    ("restart", "Restart the bot"),
]


MAIN_USER_CMDS = [("clone", "Create your own bot like this one")]
MAIN_ADMIN_CMDS = [("clones", "Manage clone bots")]


def _user_cmds():
    return USER_CMDS + (MAIN_USER_CMDS if db.is_main else [])


async def set_admin_menu(client, uid):
    if not uid:
        return
    cmds = _user_cmds() + ADMIN_CMDS + (MAIN_ADMIN_CMDS if db.is_main else [])
    if uid == db.owner_id:  # /restart restarts the whole server: main owner only
        cmds += [c for c in OWNER_CMDS if db.is_main or c[0] != "restart"]
    try:
        await client.set_bot_commands([BotCommand(c, sc(d)) for c, d in cmds], scope=BotCommandScopeChat(uid))
    except Exception as e:  # the admin may not have started the bot yet
        log.warning("admin menu failed for %s: %s", uid, e)


async def clear_admin_menu(client, uid):
    try:
        await client.delete_bot_commands(scope=BotCommandScopeChat(uid))
    except Exception as e:
        log.warning("clear menu failed for %s: %s", uid, e)


async def set_menu(client):
    await client.set_bot_commands([BotCommand(c, sc(d)) for c, d in _user_cmds()], scope=BotCommandScopeDefault())
    ids = {db.owner_id}
    async for a in db.admins.find({}):
        ids.add(a["_id"])
    for uid in ids:
        await set_admin_menu(client, uid)


async def edit_msg(msg, text, kb=None):
    """Edits both text and photo (caption) messages."""
    try:
        if msg.photo or msg.video or msg.document or msg.animation:
            return await msg.edit_caption(text, reply_markup=kb)
        return await msg.edit_text(text, reply_markup=kb, disable_web_page_preview=True)
    except MessageNotModified:
        pass


# ---------------- base64 ----------------
def b64e(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def b64d(s: str) -> str:
    return base64.urlsafe_b64decode((s + "=" * (-len(s) % 4)).encode()).decode()


def make_link(client, raw: str) -> str:
    return f"https://t.me/{client.me.username}?start={b64e(raw)}"


async def _permalink(client, raw: str):
    """The permanent (website) link for one payload, or None when the feature is off or cannot be built.

    'Permanent Link Format' (/settings -> Website) decides the address:
      empty                      -> <Server Public URL>/f/<code>        (this server, the default)
      https://my.page            -> https://my.page/f/<code>            (your domain forwards /f/* to this server)
      text with placeholders     -> {code} short code (needs this server), {payload} the link data itself (works
                                    with a static page), {bot} bot username, {server} Server Public URL"""
    if not db.get("permalink_enabled"):
        return None
    base = base_url()
    tpl = (db.get("permalink_template") or "").strip()
    if tpl and not tpl.startswith(("http://", "https://")):
        tpl = ""  # not a web address: ignored
    if tpl and not any(p in tpl for p in ("{code}", "{payload}", "{bot}", "{server}")):
        tpl = tpl.rstrip("/") + "/f/{code}"
    if not tpl:
        tpl = "{server}/f/{code}"
    if "{server}" in tpl and not base:
        return None
    code = ""
    if "{code}" in tpl:
        code = secrets.token_urlsafe(5)
        ttl = int(db.get("link_expire") or 0)
        now = time.time()
        await db.links.insert_one(
            {"_id": code, "payload": b64e(raw), "at": now, "exp": now + ttl if ttl else 0, "revoked": False, "hits": 0}
        )
    bot = (db.get("permalink_bot") or "").lstrip("@") or client.me.username
    return tpl.replace("{code}", code).replace("{payload}", b64e(raw)).replace("{bot}", bot).replace("{server}", base)


async def build_links(client, raw: str) -> dict:
    """Both links for one payload: the original bot link ('direct') and, when Permanent Links is ON,
    the website link ('perm', else None)."""
    perm = await _permalink(client, raw)
    return {
        "direct": make_link(client, raw),
        "perm": perm,
        "warn": bool(db.get("permalink_enabled")) and perm is None,  # ON, but no website link could be made
    }


async def build_link(client, raw: str) -> str:
    """One link only (kept for old callers): the permanent link when it exists, otherwise the bot link."""
    links = await build_links(client, raw)
    return links["perm"] or links["direct"]


COPY_CACHE = {}  # short key -> text, used by the last-resort copy button
_COPY_OK = {}


def copy_supported() -> bool:
    """True when the installed library can build Telegram's copy button (InlineKeyboardButton(copy_text=...))."""
    if "v" not in _COPY_OK:
        try:
            from pyrogram.types import CopyTextButton  # noqa: F401

            _COPY_OK["v"] = "copy_text" in inspect.signature(Btn.__init__).parameters
        except Exception:
            _COPY_OK["v"] = False
    return _COPY_OK["v"]


_WEB_OK = {}


def webapp_supported() -> bool:
    """True when the library can build a Mini App button (InlineKeyboardButton(web_app=WebAppInfo(...)))."""
    if "v" not in _WEB_OK:
        try:
            from pyrogram.types import WebAppInfo  # noqa: F401

            _WEB_OK["v"] = "web_app" in inspect.signature(Btn.__init__).parameters
        except Exception:
            _WEB_OK["v"] = False
    return _WEB_OK["v"]


def _rows_supported(rows: list) -> bool:
    """Can the library build every special button of these rows? (If not, the Bot API is used.)"""
    for row in rows:
        for b in row:
            if "copy" in b and not copy_supported():
                return False
            if "webapp" in b and not webapp_supported():
                return False
    return True


def copy_button(label: str, text: str):
    """A library button that copies `text` on one tap. Only when the library cannot build it (or the text is
    longer than Telegram's 256 characters) a normal button is returned that sends the text in a message."""
    if len(text) <= 256 and copy_supported():
        try:
            from pyrogram.types import CopyTextButton

            return Btn(label, copy_text=CopyTextButton(text=text))
        except Exception:
            pass
    key = secrets.token_hex(4)
    COPY_CACHE[key] = text
    if len(COPY_CACHE) > 500:
        COPY_CACHE.pop(next(iter(COPY_CACHE)))
    return Btn(label, callback_data=f"cp_{key}")


def _share_url(link: str) -> str:
    return f"https://t.me/share/url?url={quote(link, safe='')}"


def link_rows(links: dict) -> list:
    """Button rows for a link result, as plain specs: {'text', 'copy' | 'url' | 'callback'}."""
    if links.get("perm"):
        return [
            [{"text": "📋 Copy Permanent", "copy": links["perm"]}, {"text": "📋 Copy Bot Link", "copy": links["direct"]}],
            [{"text": "🔁 Share Permanent", "url": _share_url(links["perm"])},
             {"text": "🔁 Share Bot Link", "url": _share_url(links["direct"])}],
        ]
    return [[{"text": "🔁 Share", "url": _share_url(links["direct"])}]]


def rows_to_markup(rows: list):
    out = []
    for row in rows:
        r = []
        for b in row:
            if "copy" in b:
                r.append(copy_button(b["text"], b["copy"]))
            elif "webapp" in b:
                if webapp_supported():
                    from pyrogram.types import WebAppInfo

                    r.append(Btn(b["text"], web_app=WebAppInfo(url=b["webapp"])))
                else:
                    r.append(Btn(b["text"], url=b["webapp"]))
            elif "url" in b:
                r.append(Btn(b["text"], url=b["url"]))
            else:
                r.append(Btn(b["text"], callback_data=b["callback"]))
        out.append(r)
    return Markup(out)


def links_markup(links: dict):
    return rows_to_markup(link_rows(links))


def links_text(links: dict) -> str:
    """The link(s) as tap-to-copy text. Two labelled links when Permanent Links is ON."""
    if links.get("perm"):
        return (
            f"🌐 <b>Permanent link</b>\n<code>{links['perm']}</code>\n\n"
            f"🤖 <b>Bot link</b>\n<code>{links['direct']}</code>"
        )
    note = (
        "\n\n⚠️ Permanent Links is ON, but no website link could be made. Set the Server Public URL "
        "(/settings → Streaming) or a Permanent Link Format (/settings → Website)."
        if links.get("warn")
        else ""
    )
    return f"<code>{links['direct']}</code>{note}"


# ---- one-tap copy buttons that work on ANY library: straight through the Telegram Bot API ----
async def bot_api(client, method: str, payload: dict):
    token = getattr(client, "bot_token", None)
    if not token:
        raise RuntimeError("this client has no bot token")
    async with aiohttp.ClientSession() as s:
        async with s.post(
            f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=aiohttp.ClientTimeout(total=20)
        ) as r:
            data = await r.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


def _raw_style(b: dict, base: str):
    if base not in ("primary", "success", "danger"):
        return None  # 'Button Colour' is OFF
    if db.get("smart_colors") and ("cancel" in b["text"].lower() or str(b.get("callback", "")).endswith("cancel")):
        return "danger"
    return base


def _raw_markup(rows: list) -> dict:
    base = (db.get("button_style") or "").strip().lower()
    out = []
    for row in rows:
        r = []
        for b in row:
            j = {"text": sc(b["text"])}
            if "copy" in b:
                j["copy_text"] = {"text": b["copy"][:256]}
            elif "webapp" in b:
                j["web_app"] = {"url": b["webapp"]}
            elif "url" in b:
                j["url"] = b["url"]
            else:
                j["callback_data"] = b["callback"]
            style = _raw_style(b, base)
            if style:
                j["style"] = style
            r.append(j)
        out.append(r)
    return {"inline_keyboard": out}


async def send_buttons(client, chat_id, text: str, rows: list, photo=None):
    """Sends `text` (HTML) with inline buttons. Copy buttons copy on ONE tap: through the library when it has
    them, otherwise straight through the Bot API. Only if both fail a tap-to-copy-message button is used."""
    for pic in ([photo, None] if photo else [None]):
        if _rows_supported(rows):
            try:
                mk = rows_to_markup(rows)
                if pic:
                    return await client.send_photo(chat_id, pic, caption=text, reply_markup=mk)
                return await client.send_message(chat_id, text, reply_markup=mk, disable_web_page_preview=True)
            except Exception as e:
                log.warning("copy buttons through the library failed (%s); using the Bot API", e)
        try:
            payload = {"chat_id": chat_id, "parse_mode": "HTML", "reply_markup": _raw_markup(rows)}
            if pic:
                payload.update(photo=pic, caption=sc(text))
                res = await bot_api(client, "sendPhoto", payload)
            else:
                payload.update(text=sc(text), link_preview_options={"is_disabled": True})
                res = await bot_api(client, "sendMessage", payload)
            return SimpleNamespace(id=res["message_id"], chat=SimpleNamespace(id=chat_id))
        except Exception as e:
            log.warning("Bot API send failed: %s", e)
    return await client.send_message(chat_id, text, reply_markup=rows_to_markup(rows), disable_web_page_preview=True)


async def edit_buttons(client, msg, text: str, rows: list):
    if _rows_supported(rows):
        try:
            return await msg.edit_text(text, reply_markup=rows_to_markup(rows), disable_web_page_preview=True)
        except Exception as e:
            log.warning("copy buttons through the library failed (%s); using the Bot API", e)
    try:
        await bot_api(client, "editMessageText", {
            "chat_id": msg.chat.id, "message_id": msg.id, "text": sc(text), "parse_mode": "HTML",
            "reply_markup": _raw_markup(rows), "link_preview_options": {"is_disabled": True},
        })
        return msg
    except Exception as e:
        log.warning("Bot API edit failed: %s", e)
    return await msg.edit_text(text, reply_markup=rows_to_markup(rows), disable_web_page_preview=True)


async def send_links(client, m, text: str, links: dict):
    return await send_buttons(client, m.chat.id, text, link_rows(links))


async def edit_links(client, msg, text: str, links: dict):
    return await edit_buttons(client, msg, text, link_rows(links))


# ---------------- misc ----------------
async def _admin(_, __, m):
    return bool(m.from_user) and await db.is_admin(m.from_user.id)


admin_f = filters.create(_admin)


# ---------------- streaming (premium) ----------------
_SECRET = hashlib.sha256(BOT_TOKEN.encode()).digest()


def base_url() -> str:
    return (db.get("stream_base_url") or "").strip().rstrip("/")


def media_of(msg):
    for a in ("video", "audio", "voice", "animation", "video_note", "document"):
        x = getattr(msg, a, None)
        if x:
            return x
    return None


def is_streamable(msg) -> bool:
    x = media_of(msg)
    if not x:
        return False
    if msg.video or msg.audio or msg.voice or msg.animation or msg.video_note:
        return True
    return (getattr(x, "mime_type", "") or "").startswith(("video/", "audio/"))


def _sig(p: str) -> str:
    return hmac.new(_SECRET, p.encode(), hashlib.sha256).hexdigest()[:24]


def make_token(chat, mid, uid, ttl) -> str:
    p = b64e(f"{chat}_{mid}_{uid}_{int(time.time() + ttl)}")
    return f"{p}.{_sig(p)}"


def parse_token(tok):
    try:
        p, sig = tok.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sig(p)):
            return None
        chat, mid, uid, exp = map(int, b64d(p).split("_"))
        return (chat, mid, uid) if exp >= time.time() else None
    except Exception:
        return None


async def stream_markup(uid, msg):
    """Only premium users and admins get the '▶️ Stream' button."""
    if not db.get("stream_enabled") or not base_url() or not is_streamable(msg):
        return None
    if not (await db.is_premium(uid) or await db.is_admin(uid)):
        return None
    tok = make_token(msg.chat.id, msg.id, uid, int(db.get("stream_expire") or 21600))
    return Markup([[Btn("▶️ Stream / Play", url=f"{base_url()}/watch/{tok}")]])


def sponsor_rows():
    url = (db.get("sponsor_url") or "").strip()
    if url.startswith("@"):
        url = f"https://t.me/{url[1:]}"
    return [[Btn(db.get("sponsor_label") or "🤝 Sponsor", url=url)]] if url.startswith("http") else []


def fmt_time(s) -> str:
    s, out = int(s), []
    for n, u in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        if s >= n:
            out.append(f"{s // n}{u}")
            s %= n
    return " ".join(out) or "0s"


def fill(text: str, user=None, **kw) -> str:
    text = text or ""
    if user:
        text = text.replace("{mention}", user.mention).replace("{first}", user.first_name or "")
    for k, v in kw.items():
        text = text.replace("{" + k + "}", str(v))
    return text


def parse_buttons(text):
    rows = []
    for line in (text or "").splitlines():
        if "|" in line:
            label, url = [x.strip() for x in line.split("|", 1)]
            if label and url.startswith(("http", "tg://")):
                rows.append([Btn(label, url=url)])
    return rows


# ---------------- channel helpers ----------------
async def is_bot_admin(client, chat_id) -> bool:
    try:
        mem = await client.get_chat_member(chat_id, "me")
        return mem.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except Exception:
        return False


def fwd_info(m):
    chat = getattr(m, "forward_from_chat", None)
    mid = getattr(m, "forward_from_message_id", None)
    if chat and mid:
        return chat.id, mid
    fo = getattr(m, "forward_origin", None)
    if fo:
        chat = getattr(fo, "chat", None) or getattr(fo, "sender_chat", None)
        mid = getattr(fo, "message_id", None) or getattr(fo, "id", None)
        if chat and mid:
            return chat.id, mid
    return None


_LINK = re.compile(r"(?:https?://)?t\.me/(c/)?([\w\d_]+)/(\d+)")


async def parse_ref(client, m):
    """Extracts (chat_id, msg_id) from a forward or a t.me post link."""
    info = fwd_info(m)
    if info:
        return info
    if m.text:
        r = _LINK.search(m.text)
        if r:
            if r.group(1):
                return int("-100" + r.group(2)), int(r.group(3))
            chat = await client.get_chat(r.group(2))
            return chat.id, int(r.group(3))
    return None


# ---------------- force subscribe ----------------
async def not_joined(client, uid):
    missing = []
    async for ch in db.fsub.find({}):
        cid = ch["chat_id"]
        joined = False
        try:
            mem = await client.get_chat_member(cid, uid)
            joined = mem.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
        except UserNotParticipant:
            joined = False
        except Exception as e:  # e.g. bot is not an admin there -> do not block the user
            log.warning("fsub check failed for %s: %s", cid, e)
            joined = True
        if not joined and ch["mode"] == "request" and await db.has_req(uid, cid):
            joined = True
        if not joined:
            missing.append(ch)
    return missing


def fsub_markup(client, missing, payload):
    rows = [[Btn(f"📢 Join {ch['title']}", url=ch["link"])] for ch in missing]
    rows.extend(sponsor_rows())
    if payload:
        rows.append([Btn("🔄 Try Again", url=f"https://t.me/{client.me.username}?start={payload}")])
    return Markup(rows)


# ---------------- verification ----------------
def _other_day(ts) -> bool:
    """True when `ts` falls on an earlier calendar day (IST) than today."""
    return datetime.fromtimestamp(ts, IST).date() != datetime.now(IST).date()


def secs_to_midnight() -> int:
    now = datetime.now(IST)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((nxt - now).total_seconds())


async def next_stage(uid) -> int:
    """0 = no verification needed, otherwise the next stage (1 or 2)."""
    mode = int(db.get("verify_mode") or 0)
    if mode <= 0:
        return 0
    v = await db.verified.find_one({"_id": uid}) or {}
    age = time.time() - v.get("at", 0)
    passed = v.get("passed", 0)
    expire = int(db.get("verify_expire") or 0)
    gap = int(db.get("verify_gap") or 0)
    if mode == 1:
        stage = 0 if (passed >= 1 and age < expire) else 1
    elif passed >= 2:
        stage = 0 if age < expire else 1
    elif passed == 1:
        if db.get("verify_midnight_reset") and _other_day(v.get("at", 0)):
            stage = 1  # 1/2 was done on an earlier day and 2/2 was never finished: start again
        else:
            stage = 0 if age < gap else 2  # free access inside the gap, then the 2nd verification
    else:
        stage = 1
    if stage and not db.get(f"v{stage}_api_url"):
        return 0
    return stage


async def _shorten_once(api_url, api_key, url, alias=None):
    """Returns (short_url or None, debug_text)."""
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
    try:
        async with aiohttp.ClientSession(headers=headers) as s:
            async with s.get(
                api_url.strip(),
                params={"api": api_key.strip(), "url": url, **({"alias": alias} if alias else {})},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as r:
                status = r.status
                txt = (await r.text()).strip()
    except Exception as e:
        return None, f"Request error: {e}"
    try:
        data = json.loads(txt)
    except Exception:
        data = None
    if isinstance(data, dict):
        for k in ("shortenedUrl", "shortened_url", "short_url", "shortUrl", "url"):
            if isinstance(data.get(k), str) and data[k].startswith("http"):
                return data[k], txt
    if txt.startswith("http") and "\n" not in txt:
        return txt, txt
    return None, f"HTTP {status}: {txt[:300]}"


_ALIAS_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"  # lowercase + digits, like vplink.in/flm6vo1qv6


def alias_length() -> int:
    try:
        n = int(db.get("alias_length") or 15)
    except (TypeError, ValueError):
        n = 15
    return max(15, min(30, n))  # never shorter than 15 characters


def gen_alias() -> str:
    """Random alias of at least 15 characters (lowercase letters + digits)."""
    return "".join(secrets.choice(_ALIAS_CHARS) for _ in range(alias_length()))


async def shorten(api_url, api_key, url):
    """Shortens `url`. The short link gets a long random alias (15+ characters) so the code after the
    shortener's domain is hidden by the browser's "..." in the address bar. If the shortener rejects the
    alias it is retried once with a new one and then without. Returns (short_url or None, debug_text)."""
    if db.get("shortener_alias"):
        for _ in range(2):
            short, info = await _shorten_once(api_url, api_key, url, gen_alias())
            if short:
                return short, info
            if info.startswith("Request error"):  # network problem, retrying will not help
                return None, info
        log.info("shortener rejected the custom alias, retrying without it: %s", info)
    return await _shorten_once(api_url, api_key, url)


async def send_verify(client, m, stage, payload):
    uid = m.from_user.id
    token = secrets.token_urlsafe(8)
    base = base_url()
    # 0 = direct | 1 = our server page -> shortener -> bot | 2 = shortener -> our server page -> bot
    flow = int(db.get("verify_via_server") or 0) if base else 0
    await db.tokens.insert_one({
        "_id": token, "uid": uid, "stage": stage, "payload": payload, "at": time.time(),
        "via_server": flow in (1, 2), "order": {1: "server_first", 2: "shortener_first"}.get(flow),
    })
    if flow == 1:
        link = f"{base}/verify/{token}"  # the shortener link is created later, on the server page
    else:
        url = f"{base}/verify/{token}" if flow == 2 else f"https://t.me/{client.me.username}?start=verify_{token}"
        link, err = await shorten(db.get(f"v{stage}_api_url"), db.get(f"v{stage}_api_key"), url)
        if not link:
            log.warning("verify %s shortener failed: %s", stage, err)
            try:
                await client.send_message(
                    db.owner_id,
                    f"⚠️ <b>Verification {stage} error</b>\n<code>{html.escape(err)}</code>\n\nTest: /testverify {stage}",
                )
            except Exception:
                pass
            return await m.reply("⚠️ The verification service is not working right now. Please contact the admin.")
    rows = [[Btn("✅ Verify Now", url=link)]]
    if db.get("verify_tutorial"):
        rows.append([Btn("❓ How to Verify", url=db.get("verify_tutorial"))])
    text = fill(
        db.get("verify_text"),
        m.from_user,
        stage=stage,
        mode=db.get("verify_mode"),
        time=fmt_time(db.get("verify_expire")),
    )
    await m.reply(text, reply_markup=Markup(rows), disable_web_page_preview=True)


# ---------------- delivery ----------------
async def cooldown_left(uid) -> int:
    """Seconds the user still has to wait before opening another link (0 = free to go)."""
    cd = int(db.get("link_cooldown") or 0)
    if cd <= 0:
        return 0
    last = await db.last_open(uid)
    return max(0, math.ceil(last + cd - time.time()))


_last_mirror_alert = 0.0


async def fetch_msgs(client, chat, ids):
    """Messages for `ids` in `chat` (None where unavailable). Anything missing from the main channel
    (deleted, copyright strike, bot removed) is read from the mirror channel instead."""
    global _last_mirror_alert
    try:
        got = await client.get_messages(chat, ids)
    except Exception as e:
        log.warning("get_messages(%s) failed: %s", chat, e)
        got = []
    if not isinstance(got, list):
        got = [got]
    res = []
    for idx in range(len(ids)):
        msg = got[idx] if idx < len(got) else None
        res.append(msg if msg and not msg.empty else None)
    missing = [i for i, msg in enumerate(res) if msg is None]
    if not missing:
        return res
    maps = await db.get_mirrors(chat, [ids[i] for i in missing])
    by_chat = {}
    for i in missing:
        hit = maps.get(f"{chat}_{ids[i]}")
        if hit:
            by_chat.setdefault(hit[0], []).append((i, hit[1]))
    used = 0
    for mchat, pairs in by_chat.items():
        try:
            mm = await client.get_messages(mchat, [p[1] for p in pairs])
        except Exception as e:
            log.warning("mirror get_messages(%s) failed: %s", mchat, e)
            continue
        if not isinstance(mm, list):
            mm = [mm]
        for (i, _), msg in zip(pairs, mm):
            if msg and not msg.empty:
                res[i] = msg
                used += 1
    if used and time.time() - _last_mirror_alert > 600:
        _last_mirror_alert = time.time()
        await log_event(
            client,
            f"⚠️ <b>#MirrorUsed</b>\nThe main channel <code>{chat}</code> could not provide {used} file(s). "
            "They were delivered from the mirror channel.",
        )
    return res


async def mirror_save(client, src, chan, db_mid):
    """Copies a saved message to the mirror channel and remembers where it went. Returns an error text or ''."""
    mch = int(db.get("mirror_channel") or 0)
    if not mch:
        return ""
    try:
        mc = await src.copy(mch)
        await db.save_mirror(chan, db_mid, mch, mc.id)
        return ""
    except Exception as e:
        log.warning("mirror save failed: %s", e)
        return str(e)


def _fmt_size(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{int(n)} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def describe_post(msg) -> str:
    """Short description of a channel post: what it is, plus file name and size."""
    for kind in ("video", "audio", "voice", "animation", "video_note", "document", "photo"):
        media = getattr(msg, kind, None)
        if media:
            name = getattr(media, "file_name", None) or kind
            size = getattr(media, "file_size", 0) or 0
            return f"{kind} — {html.escape(name)}" + (f" ({_fmt_size(size)})" if size else "")
    txt = (getattr(msg, "text", None) or getattr(msg, "caption", None) or "").strip().replace("\n", " ")
    return f"text — {html.escape(txt[:60])}" if txt else "message"


def post_url(ch, mid):
    """Link to a post of a connected channel (works for people who joined)."""
    if ch.get("username"):
        return f"https://t.me/{ch['username']}/{mid}"
    cid = str(ch["_id"])
    return f"https://t.me/c/{cid[4:]}/{mid}" if cid.startswith("-100") else None


async def send_join(client, m, payload):
    """Link type 'j': gives the user a ONE-TIME invite link to a connected private channel
    (and, if the link points at a post, a button that opens exactly that post)."""
    uid = m.from_user.id
    try:
        _, chat_s, mid_s = b64d(payload).split("_")
        chat, mid = int(chat_s), int(mid_s)
    except Exception:
        return await m.reply("❌ This link is invalid or has expired.")
    if not db.get("join_enabled"):
        return await m.reply("❌ Channel join links are turned off right now.")
    ch = await db.channels.find_one({"_id": chat})
    if not ch:
        return await m.reply("❌ This channel is no longer connected.")
    try:
        mem = await client.get_chat_member(chat, uid)
        member = mem.status not in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED)
    except Exception:
        member = False
    ttl = int(db.get("join_expire") or 600)
    rows = []
    if not member:
        try:
            inv = await client.create_chat_invite_link(
                chat,
                name=f"user {uid}"[:32],
                expire_date=datetime.now(timezone.utc) + timedelta(seconds=ttl),
                member_limit=1,  # one person only: the link is used up by the first join
            )
        except Exception as e:
            log.warning("invite link failed for %s: %s", chat, e)
            await log_event(
                client,
                f"⚠️ <b>Join link error</b> for <code>{chat}</code>\n<code>{html.escape(str(e))[:150]}</code>\n"
                "The bot needs the admin right to invite users.",
            )
            return await m.reply("⚠️ Could not create the invite link right now. Please contact the admin.")
        await db.joins.insert_one({"_id": inv.invite_link, "chat": chat, "uid": uid, "exp": time.time() + ttl + 60})
        rows.append([Btn("🔓 Join channel", url=inv.invite_link)])
    url = post_url(ch, mid or 1)
    if url:
        rows.append([Btn("📄 Open the file" if mid else "📂 Open the channel", url=url)])
    info = ""
    if mid:
        try:
            msg = await client.get_messages(chat, mid)
            if msg and not msg.empty:
                info = f"\n\n📄 {describe_post(msg)}"
        except Exception:
            pass
    if member:
        text = "✅ <b>You are already in this channel.</b>\nTap the button below to open it."
    else:
        text = fill(db.get("join_text"), m.from_user, time=fmt_time(ttl), title=html.escape(ch.get("title", "")))
    await db.touch_open(uid)  # counts as a link open for the cooldown
    await m.reply(text + info, reply_markup=Markup(rows) if rows else None, disable_web_page_preview=True)


async def revoke_expired_joins(client):
    """Revokes invite links whose time is over, so old links never pile up in the channel."""
    async for d in db.joins.find({"exp": {"$lte": time.time()}}):
        try:
            await client.revoke_chat_invite_link(d["chat"], d["_id"])
        except Exception as e:
            log.info("revoke %s failed: %s", d["_id"], e)
        await db.joins.delete_one({"_id": d["_id"]})


async def deliver(client, m, payload):
    uid = m.from_user.id
    try:
        is_join = b64d(payload).startswith("j_")
    except Exception:
        is_join = False
    if is_join:
        return await send_join(client, m, payload)
    try:
        parts = b64d(payload).split("_")
        kind = parts[0]
        if kind == "s":
            chat, ids = int(parts[1]), [int(parts[2])]
        elif kind == "b":
            chat, a, b = int(parts[1]), int(parts[2]), int(parts[3])
            ids = list(range(min(a, b), max(a, b) + 1))
        elif kind == "c":
            doc = await db.batches.find_one({"_id": parts[1]})
            if not doc:
                raise ValueError("batch missing")
            chat, ids = doc["chat_id"], doc["ids"]
        else:
            raise ValueError("bad kind")
    except Exception:
        return await m.reply("❌ This link is invalid or has expired.")

    CANCEL.discard(uid)
    cancelled = False
    wait = await m.reply(
        db.get("wait_text"),
        reply_markup=Markup([[Btn("❌ Cancel Delivery", callback_data="dl_cancel")]] + sponsor_rows()),
    )
    protect = bool(db.get("protect_content"))
    sent = []
    failed = False
    try:
        for i in range(0, len(ids), 100):
            msgs = await fetch_msgs(client, chat, ids[i : i + 100])
            for msg in msgs:
                if uid in CANCEL:
                    cancelled = True
                    break
                if not msg or msg.empty:
                    continue
                rm = await stream_markup(uid, msg)
                for attempt in range(3):
                    try:
                        c = await msg.copy(uid, protect_content=protect, reply_markup=rm)
                        sent.append(c.id)
                        break
                    except FloodWait as e:
                        await asyncio.sleep(e.value + 1)
                    except Exception as e:
                        log.warning("copy failed: %s", e)
                        if rm is not None:  # if the button URL is rejected, resend without the button
                            rm = None
                            continue
                        break
                await asyncio.sleep(0.4)
            if cancelled:
                break
    except Exception as e:
        log.error("deliver error: %s", e)
        failed = True
        await m.reply("❌ Could not fetch the files. Please contact the admin.")
    try:
        await wait.delete()
    except Exception:
        pass

    if sent:
        await db.touch_open(uid)  # starts the cooldown
        await db.ad_bump(uid)  # counts delivered links (Monetag 'alternate' / 'some links' modes)
    if not sent and not cancelled and not failed:
        await m.reply("❌ These files are no longer available.")
    if cancelled:
        CANCEL.discard(uid)
        await m.reply("❌ Delivery cancelled.")
    delay = int(db.get("auto_delete") or 0)
    if delay > 0 and db.get("premium_no_autodelete") and await db.is_premium(uid):
        delay = 0
    if sent and delay > 0:
        rows = sponsor_rows()
        note = await m.reply(
            fill(db.get("auto_delete_text"), m.from_user, time=fmt_time(delay)),
            reply_markup=Markup(rows) if rows else None,
        )
        sent.append(note.id)
        await db.schedule_delete(uid, sent, delay)
