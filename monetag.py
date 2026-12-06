"""Monetag Telegram Mini App ads as an alternative to shortener verification.

Flow: the user opens a file link -> (ad rules say an ad is due) -> the bot shows a [Watch Ad] Mini App button ->
the Mini App page (served here) shows the Monetag ad -> Monetag calls our postback with the ymid (= ad session id)
-> the session is verified -> the bot sends the files. Every bot (the main bot and each clone) has its own zone,
settings, postback secret and statistics; ad sessions live in the main database.
"""
import asyncio
import hashlib
import html
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from aiohttp import web

from config import BASE_URL
from database import BOTS, CURRENT, MAIN_DB, db

log = logging.getLogger("monetag")
IST = timezone(timedelta(hours=5, minutes=30))
SID_RE = re.compile(r"^[A-Za-z0-9_-]{8,40}$")
ZONE_RE = re.compile(r"^[0-9]{3,12}$")
SESSION_TTL = 3600  # an ad link works for one hour


# ---------------- settings helpers ----------------
def bot_id() -> int:
    bot = CURRENT.get()
    return bot.id if bot is not None else 0


def server_url() -> str:
    """The public address of THIS server (clones use the main server too)."""
    return (MAIN_DB.get("stream_base_url") or BASE_URL or "").strip().rstrip("/")


def zone() -> str:
    z = str(db.get("monetag_zone") or "").strip()
    return z if ZONE_RE.match(z) else ""


def enabled() -> bool:
    """Ads are switched on AND complete (zone + server address). An incomplete setup never blocks the users."""
    return bool(db.get("monetag_enabled")) and bool(zone()) and bool(server_url())


def today_start() -> float:
    now = datetime.now(IST)
    return now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


async def ensure_secret() -> str:
    """The postback secret of the current bot (created on first use, also registered in the main database)."""
    sec = db.get("monetag_secret")
    if not sec:
        sec = secrets.token_urlsafe(18)
        await db.set("monetag_secret", sec)
    await MAIN_DB.monetag_keys.update_one({"_id": sec}, {"$set": {"bot": bot_id()}}, upsert=True)
    return sec


def postback_url(sec: str) -> str:
    """Paste this into the Postback URL field of your Monetag SDK zone ({...} are Monetag macros)."""
    return (
        f"{server_url()}/monetag/postback?s={sec}"
        "&ymid={ymid}&zone_id={zone_id}&event_type={event_type}"
        "&reward_event_type={reward_event_type}&estimated_price={estimated_price}"
    )


# ---------------- when is an ad due? ----------------
async def ad_required(uid) -> bool:
    mode = db.get("monetag_mode") or "every"
    st = await db.ad_state(uid)
    if mode == "alternate":  # ad on the 1st link, none on the 2nd, ad on the 3rd ...
        return st["seq"] % 2 == 0
    if mode == "some":  # a fixed share of the links; the same link number always gives the same answer
        pct = max(0, min(100, int(db.get("monetag_percent") or 0)))
        h = int(hashlib.sha256(f"{uid}:{st['seq']}:{db.get('monetag_secret') or 'x'}".encode()).hexdigest(), 16) % 100
        return h < pct
    if mode == "time":  # after one ad: no ads for the chosen time
        return time.time() - st["last"] >= int(db.get("monetag_period") or 0)
    return True  # "every"


# ---------------- ad sessions ----------------
async def send_ad_prompt(client, m, payload):
    from helpers import fill, send_buttons

    await ensure_secret()
    sid = secrets.token_urlsafe(12)
    u = m.from_user
    await MAIN_DB.ad_sessions.insert_one({
        "_id": sid, "bot": bot_id(), "uid": u.id, "name": u.first_name or "", "payload": payload,
        "created": time.time(), "opened": None, "status": "open",
    })
    rows = [[{"text": "📺 Watch Ad", "webapp": f"{server_url()}/ads/{sid}"}]]
    tut = (db.get("monetag_tutorial") or "").strip()
    if tut.startswith("http"):
        rows.append([{"text": "❓ How to Watch Ads", "url": tut}])
    return await send_buttons(client, m.chat.id, fill(db.get("monetag_text"), u), rows)


class _UserMsg:
    """Minimal stand-in for 'a message from the user', so deliver() can run when an ad (not a message) triggers it."""

    def __init__(self, client, uid, name):
        self._c, self.chat = client, SimpleNamespace(id=uid)
        self.from_user = SimpleNamespace(
            id=uid, first_name=name, last_name=None, username=None,
            mention=f'<a href="tg://user?id={uid}">{html.escape(name or "there")}</a>',
        )

    async def reply(self, text, **kw):
        kw.pop("quote", None)
        return await self._c.send_message(self.chat.id, text, **kw)


async def _session(sid):
    if not SID_RE.match(sid or ""):
        return None
    s = await MAIN_DB.ad_sessions.find_one({"_id": sid})
    if not s or time.time() - s["created"] > SESSION_TTL:
        return None
    return s


async def verify_session(sid) -> bool:
    """open -> verified, exactly once. Starts the delivery of the files."""
    doc = await MAIN_DB.ad_sessions.find_one_and_update(
        {"_id": sid, "status": "open"}, {"$set": {"status": "verified", "verified_at": time.time()}}
    )
    if not doc:
        return False
    asyncio.create_task(unlock(sid))
    return True


async def unlock(sid):
    s = await MAIN_DB.ad_sessions.find_one({"_id": sid})
    bot = BOTS.get(s["bot"]) if s else None
    if bot is None:
        return
    token = CURRENT.set(bot)
    try:
        from helpers import deliver

        await db.ad_mark(s["uid"])  # counts the ad and starts the 'by time' window
        shim = _UserMsg(bot.client, s["uid"], s.get("name"))
        try:
            await bot.client.send_message(s["uid"], "✅ Ad verified! Sending your files…")
        except Exception:
            pass
        await deliver(bot.client, shim, s["payload"])
    except Exception as e:
        log.error("unlock failed for %s: %s", sid, e)
    finally:
        CURRENT.reset(token)


# ---------------- the Mini App page ----------------
PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>Watch ad</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script src="%%SDK%%" data-zone="%%ZONE%%" data-sdk="show_%%ZONE%%"></script>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:#0b0d12;color:#eef1f6;text-align:center}
.card{width:100%;max-width:420px;margin:16px;background:#141821;border:1px solid #262d3b;border-radius:22px;padding:28px 22px}
h1{font-size:20px;margin:0 0 8px}p{color:#9aa4b5;line-height:1.55;margin:6px 0 16px}
button{width:100%;padding:15px;border:0;border-radius:14px;font-size:16px;font-weight:600;color:#fff;cursor:pointer;
background:linear-gradient(135deg,#2a7fff,#4d6bff)}button:disabled{opacity:.55}
#msg{min-height:22px;font-size:14px;margin-top:14px;color:#9aa4b5}
</style></head><body><div class="card">
<h1>📺 Watch a short ad</h1>
<p>Watch the ad to the end. Your files are sent to the chat automatically.</p>
<button id="watch" type="button">Watch Ad</button><div id="msg"></div></div>
<script>
(function(){
var tg=window.Telegram&&window.Telegram.WebApp; if(tg){try{tg.ready();tg.expand();}catch(e){}}
var SID="%%SID%%",ZONE="%%ZONE%%",btn=document.getElementById("watch"),msg=document.getElementById("msg");
function poll(){var n=0,t=setInterval(function(){
  fetch("/ads/"+SID+"/status").then(function(r){return r.json();}).then(function(d){
    if(d.status==="verified"){clearInterval(t);msg.textContent="✅ Verified! Your files are on the way.";btn.style.display="none";
      setTimeout(function(){if(tg){try{tg.close();}catch(e){}}},1500);}
    else if(++n>40){clearInterval(t);msg.textContent="Still checking. If the files do not arrive, tap Watch Ad again.";btn.disabled=false;}
  }).catch(function(){});},1500);}
btn.onclick=function(){
  var fn=window["show_"+ZONE];
  if(typeof fn!=="function"){msg.textContent="Ads are not available right now. Please try again later.";return;}
  btn.disabled=true;msg.textContent="Loading the ad…";
  fn({ymid:SID}).then(function(){msg.textContent="Checking…";return fetch("/ads/"+SID+"/done",{method:"POST"});})
    .then(function(){poll();})
    .catch(function(){btn.disabled=false;msg.textContent="The ad could not be shown. Tap to try again.";});
};
})();
</script></body></html>"""


def _msg_page(text, status):
    body = f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><body style="font-family:system-ui;background:#0b0d12;color:#eef1f6;text-align:center;padding:40px 20px"><p>{html.escape(text)}</p></body>'
    return web.Response(text=body, content_type="text/html", status=status)


async def ads_page(request):
    sid = request.match_info["sid"]
    s = await _session(sid)
    if not s:
        return _msg_page("This ad link is invalid or has expired. Open your file link again.", 410)
    bot = BOTS.get(s["bot"])
    if bot is None:
        return _msg_page("This bot is not running right now. Please try again later.", 503)
    token = CURRENT.set(bot)
    try:
        z, sdk = zone(), (db.get("monetag_sdk_url") or "").strip()
    finally:
        CURRENT.reset(token)
    if not z or not sdk.startswith("https://"):
        return _msg_page("Ads are not set up for this bot yet.", 503)
    await MAIN_DB.ad_sessions.update_one({"_id": sid, "opened": None}, {"$set": {"opened": time.time()}})
    page = PAGE.replace("%%SDK%%", html.escape(sdk, quote=True)).replace("%%ZONE%%", z).replace("%%SID%%", sid)
    return web.Response(text=page, content_type="text/html", headers={"Cache-Control": "no-store"})


async def ads_done(request):
    """The page says the ad ended. With 'postback' verification this only notes it (Monetag's postback is the proof);
    with 'trust' verification it verifies after a minimum watching time."""
    sid = request.match_info["sid"]
    s = await _session(sid)
    if not s:
        return web.json_response({"ok": False, "error": "expired"}, status=410)
    bot = BOTS.get(s["bot"])
    if bot is None:
        return web.json_response({"ok": False, "error": "bot offline"}, status=503)
    token = CURRENT.set(bot)
    try:
        mode, min_s = db.get("monetag_verify") or "postback", int(db.get("monetag_min_seconds") or 0)
    finally:
        CURRENT.reset(token)
    await MAIN_DB.ad_sessions.update_one({"_id": sid}, {"$set": {"client_done": time.time()}})
    if mode == "trust":
        waited = time.time() - (s.get("opened") or s["created"])
        if waited < min_s:
            return web.json_response({"ok": False, "wait": int(min_s - waited) + 1}, status=429)
        await verify_session(sid)
    return web.json_response({"ok": True})


async def ads_status(request):
    s = await _session(request.match_info["sid"])
    return web.json_response({"status": s["status"] if s else "expired"})


async def postback(request):
    """Monetag server-to-server call. Always answers 200 'OK' for valid calls (Monetag retries otherwise)."""
    q = request.query
    key = await MAIN_DB.monetag_keys.find_one({"_id": q.get("s", "")})
    if not key:
        return web.Response(text="forbidden", status=403)
    bot = BOTS.get(key["bot"])
    sid = q.get("ymid", "")
    s = await MAIN_DB.ad_sessions.find_one({"_id": sid}) if SID_RE.match(sid) else None
    if bot is None or not s or s["bot"] != key["bot"]:
        return web.Response(text="OK")
    token = CURRENT.set(bot)
    try:
        my_zone = zone()
    finally:
        CURRENT.reset(token)
    if q.get("zone_id") and my_zone and q["zone_id"] != my_zone:
        return web.Response(text="OK")
    reward, event = q.get("reward_event_type", ""), q.get("event_type", "")
    if reward == "valuable" or (not reward and event == "impression"):
        await verify_session(sid)  # idempotent: a repeated postback changes nothing
    return web.Response(text="OK")


def setup(web_app):
    web_app.add_routes([
        web.get("/ads/{sid}", ads_page),
        web.post("/ads/{sid}/done", ads_done),
        web.get("/ads/{sid}/status", ads_status),
        web.get("/monetag/postback", postback),
        web.post("/monetag/postback", postback),
    ])


async def check_text() -> str:
    mark = lambda ok: "✅" if ok else "❌"  # noqa: E731
    z, srv = zone(), server_url()
    sdk = (db.get("monetag_sdk_url") or "").strip()
    modes = {"every": "Every link", "some": "Some links", "alternate": "Alternate links", "time": "By time"}
    lines = [
        "🎯 <b>Monetag setup check</b>",
        "",
        f"{mark(db.get('monetag_enabled'))} Monetag Ads switch is ON",
        f"{mark(z)} Zone ID: <code>{html.escape(z) or 'not set'}</code>",
        f"{mark(srv)} Server address: <code>{html.escape(srv) or 'not set (Settings → Streaming → Server Public URL)'}</code>",
        f"{mark(sdk.startswith('https://'))} SDK URL: <code>{html.escape(sdk) or 'not set'}</code>",
        f"{mark(db.get('monetag_secret'))} Postback secret created (open 📋 Postback URL once)",
        "",
        f"Mode: <b>{modes.get(db.get('monetag_mode') or 'every')}</b>   "
        f"Verification: <b>{'Postback (secure)' if (db.get('monetag_verify') or 'postback') == 'postback' else 'Page only (weak)'}</b>",
    ]
    if db.get("monetag_enabled") and not (z and srv):
        lines += ["", "⚠️ Ads are ON but the setup is incomplete, so users are NOT asked to watch ads yet."]
    return "\n".join(lines)
