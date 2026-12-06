# Advanced File Store Bot  (build: latest, all features included)

Files: bot.py, config.py, database.py, helpers.py, smallcaps.py, stream.py, weblinks.py, plugins/{start,files,admin,premium}.py

## Features
- /genlink (single), /batch, /custom_batch (Stop button) - Base64 links, saves any message type
- Force-sub (public / private / request) managed from /settings -> Force-Sub
- 1/2-step verification with gap time, /testverify
- Auto-delete, protect content, "please wait" message with Cancel button
- Premium: /addpremium /removepremium /premiums /plans /myplan
- Premium-only streaming (web player 0.5x-3x, MX Player / PLAYit / VLC buttons)
- Sponsor button, welcome photo + buttons, Settings button for admin/owner
- Log channel: #NewUser (once per new user) and #BotRestarted, /setlog, /restart (owner)
- Website: home page + permanent links (/f/<code>) with 5->0 countdown, toggle in /settings -> Website, /revoke
- Verify Flow (settings): Direct | Server first (our page -> shortener -> bot) | Shortener first (shortener -> our page -> bot)
- Shortener alias: the code after the short link's domain is a random lowercase+digit string of at least 15 characters (/settings -> Verification)
- Free limit: new users can open N links before verification starts (0 = verify at once) - /settings -> Free Limit
- Premium by screenshot: plan buttons -> payment QR/instructions -> user sends a screenshot -> admin taps Approve/Reject
- UPI ID setting: shown in the payment message with a 📋 Copy UPI ID button under Cancel (/settings -> Premium)
- Premium expiry reminder (1 day before by default, + a notice when it ended), /status health report, link cooldown (/settings -> Cooldown)
- Connected private channels: /connect, /channels, /chanlink -> one-time join link (optionally to one post), settings page 'Channel Links'
- /start buttons: Features (editable text) and About (library, language, database, developer, bot version) - /settings -> About & Features
- /start preview card: set 'Welcome Image Link' (e.g. an ibb.co image page) -> clickable image card like other bots (/settings -> Welcome)
- 'Reset 1/2 at Midnight (IST)': a user who finished only verification 1 and not 2 starts again from 1 after 12 midnight (/settings -> Verification)
- Coloured buttons: every inline button gets style=ButtonStyle.PRIMARY (blue) by default; change colour in /settings -> General -> Button Colour
- Smart button colours: Cancel buttons red, settings switches green (ON) / blue (OFF), everything else blue (/settings -> General)
- Clone bots: /clone (user request) -> admin Accept/Reject -> own bot with its own settings, users and premium; /clones to manage; /settings -> Clones (on/off, limits). Set CLONE_SECRET env once (encrypts clone tokens).
- Links: with Permanent Links ON every new link shows BOTH the original bot link and the website link, with Copy + Share buttons for each of them (Permanent Links OFF keeps the single Share button)
- Copy buttons copy on ONE tap on any library (Telegram Bot API fallback); Permanent Link Format setting for your own domain / Vercel page (see vercel-redirect/)
- Monetag Mini App ads (/settings -> Monetag Ads): replace the shortener verification; modes every / some / alternate / by time, postback verification, works for clones too
- Maintenance mode (/settings): normal users see a notice, admins keep working
- Mirror channel (/setmirror, /settings -> Mirror): files are copied to a backup channel; if the main DB channel is lost, links (also permanent ones) are served from the mirror; /swapdb promotes the mirror
- All text in English + small caps, command menu set automatically

## Render env vars
API_ID, API_HASH, BOT_TOKEN, MONGO_URI, OWNER_ID, DB_CHANNEL (optional), LOG_CHANNEL (optional), BASE_URL (optional)
Library: Kurigram 2.2.25 (requirements.txt). After switching from pyrofork use Render -> Manual Deploy -> 'Clear build cache & deploy'.
Start command: python bot.py
