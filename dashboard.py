"""
VALLENT EXS — Web Dashboard
==============================================================
Self-contained, same design as vote_system.py — never imports anything
from vallent.py. This module only knows how to (1) run the Discord OAuth2
login flow, (2) manage a signed session cookie, and (3) serve the
dashboard's HTML/JS + JSON API routes. vallent.py wires it into the SAME
aiohttp app the top.gg vote webhook already runs on, and hands it small
getter/setter callables so this file never touches `cfg`/`bot` directly —
the bot process stays the only thing that ever reads or writes
data/config.json, so there's no risk of the dashboard and the bot racing
each other to save the file.

Why a dashboard needs its own backend at all
----------------------------------------------
A pure static site (like the marketing pages) can't do a Discord OAuth2
login — that flow needs a server that holds a secret (the OAuth Client
Secret) and can make a server-to-server request to Discord to exchange a
login code for that user's identity. That's what all of this is.

Session design
----------------
No database and no server-side session store — sessions are a single
HMAC-signed, timestamped cookie. It holds the logged-in user's id/name/
avatar plus the list of guilds they're allowed to manage (fetched once
from Discord at login and cached for the cookie's lifetime). Tampering
with the cookie invalidates its signature; Discord permissions changing
mid-session just means they see a slightly stale guild list until they
log in again — an acceptable trade-off for a first version of this.

Every request that would actually change a guild's config re-checks,
live, that the bot is still in that guild (`get_bot().get_guild(...)`) —
the cached "can manage" flag from login only ever grants read access to
try; a live bot-presence check gates anything that writes.
"""

import base64
import hashlib
import hmac
import json
import re
import asyncio
import time
import logging
from typing import Callable, Optional, Awaitable
from urllib.parse import urlencode

import aiohttp
import discord
from aiohttp import web

log = logging.getLogger("dashboard")

DISCORD_API = "https://discord.com/api/v10"
SESSION_COOKIE = "vx_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 7  # 7 days
MANAGE_GUILD_BIT = 0x20

# ── Website checkout ────────────────────────────────────────────────
# Source of truth for what an order costs. The checkout page and the
# order endpoint both read from here, so a buyer editing the URL or the
# request can never change the price. KEEP IN SYNC with pricing.html:
# when you change a price or add a plan there, change it here too.
PRICING = {
    "premium": {
        "7d":       {"label": "7 Days",   "price": "0.99"},
        "15d":      {"label": "15 Days",  "price": "1.55"},
        "31d":      {"label": "31 Days",  "price": "3.88"},
        "lifetime": {"label": "Lifetime", "price": "7.99"},
    },
    "noprefix": {
        "10d":      {"label": "10 Days",  "price": "0.99"},
        "25d":      {"label": "25 Days",  "price": "1.99"},
        "31d":      {"label": "31 Days",  "price": "2.44"},
        "lifetime": {"label": "Lifetime", "price": "6.99"},
    },
    "badge": {
        "1badge":   {"label": "1 Badge",      "price": "0.77"},
        "2badges":  {"label": "2 Badges",     "price": "1.11"},
        "4badges":  {"label": "3 + 1 Badges", "price": "2.11"},
    },
}
MAX_PROOF_BYTES = 6 * 1024 * 1024   # payment-proof screenshot upload cap
MAX_QRIS_BYTES = 5 * 1024 * 1024
ORDER_COOLDOWN_SECONDS = 30         # min gap after an accepted order, per account
ORDER_MAX_PER_HOUR = 12             # upload attempts (accepted or rejected) per account per hour


def sniff_image(data: bytes) -> Optional[str]:
    """Return 'png' / 'jpg' / 'webp' by magic bytes, or None if it isn't one
    of those. We never trust the filename or the browser's content-type."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


# ══════════════════════════════════════════════════════════════════
# SIGNED SESSION COOKIE — stateless, no DB/session store needed
# ══════════════════════════════════════════════════════════════════

def _sign(payload_b64: str, secret: str) -> str:
    return hmac.new(secret.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()

def create_session(data: dict, secret: str, max_age: int = SESSION_MAX_AGE) -> str:
    body = {"data": data, "exp": time.time() + max_age}
    b64 = base64.urlsafe_b64encode(json.dumps(body).encode()).decode()
    return f"{b64}.{_sign(b64, secret)}"

def read_session(cookie_value: Optional[str], secret: str) -> Optional[dict]:
    if not cookie_value or "." not in cookie_value:
        return None
    b64, sig = cookie_value.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(b64, secret)):
        return None
    try:
        body = json.loads(base64.urlsafe_b64decode(b64.encode()))
        if body["exp"] < time.time():
            return None
        return body["data"]
    except Exception:
        return None


# ══════════════════════════════════════════════════════════════════
# DASHBOARD APP FACTORY
# ══════════════════════════════════════════════════════════════════

def build_dashboard_routes(
    app: web.Application,
    *,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    session_secret: str,
    get_bot: Callable[[], object],
    get_leveling: Callable[[int], dict],
    set_leveling: Callable[[int, dict], Optional[str]],
    add_leveling_noxp_role: Callable[[int, int], Optional[str]],
    remove_leveling_noxp_role: Callable[[int, int], None],
    set_leveling_role_reward: Callable[[int, int, int], Optional[str]],
    remove_leveling_role_reward: Callable[[int, int], None],
    get_tickets: Callable[[int], dict],
    set_ticket_panel: Callable[[int, str, dict], Optional[str]],
    send_ticket_panel: Callable[[int, str, dict, int], Awaitable[Optional[str]]],
    get_components: Callable[[int], dict],
    set_component: Callable[[int, str, dict], Optional[str]],
    send_component: Callable[[int, str, dict, int], Awaitable[Optional[str]]],
    add_component_button: Callable[[int, str, dict], Optional[str]],
    remove_component_button: Callable[[int, str, int], Optional[str]],
    get_antinuke: Callable[[int], dict],
    set_antinuke: Callable[[int, dict], Optional[str]],
    add_antinuke_whitelist: Callable[[int, int], Optional[str]],
    remove_antinuke_whitelist: Callable[[int, int], None],
    get_antispam: Callable[[int], dict],
    set_antispam: Callable[[int, dict], Optional[str]],
    add_antispam_ignore: Callable[[int, str, int], Optional[str]],
    remove_antispam_ignore: Callable[[int, str, int], None],
    get_verification: Callable[[int], dict],
    set_verification: Callable[[int, dict], Optional[str]],
    send_verification_panel: Callable[[int, Optional[int]], Awaitable[Optional[str]]],
    get_customization: Callable[[int], dict],
    set_rank_colors: Callable[[int, Optional[list]], Optional[str]],
    set_rank_background: Callable[[int, Optional[str]], Optional[str]],
    set_profile_colors: Callable[[int, Optional[list]], Optional[str]],
    set_profile_background: Callable[[int, Optional[str]], Optional[str]],
    get_payment_methods: Callable[[], dict],
    create_premium_order: Callable[..., str],
    get_autoresponse: Callable[[int], dict],
    set_autoresponse_enabled: Callable[[int, bool], None],
    upsert_autoresponse: Callable[[int, str, str, str, bool], Optional[str]],
    delete_autoresponse: Callable[[int, str], None],
    get_welcome: Callable[[int], dict],
    set_welcome: Callable[[int, str, dict], Optional[str]],
    send_welcome_test: Callable[[int, str, int], Awaitable[Optional[str]]],
    list_orders: Callable[[int, bool], list],
    get_order_proof: Callable[[str], Optional[tuple]],
    decide_order: Callable[..., Awaitable[tuple]],
    can_admin: Callable[[int], bool],
    get_perks: Callable[[int], dict],
    get_warnings: Callable[[int], dict],
    add_warning: Callable[..., Awaitable[tuple]],
    remove_warning: Callable[[int, int, int, str], Optional[str]],
    clear_warnings: Callable[[int, int], None],
    get_social: Callable[[int, int], dict],
    add_social: Callable[[int, dict, int], Awaitable[tuple]],
    update_social: Callable[[int, str, dict], Optional[str]],
    delete_social: Callable[[int, str], None],
    test_social: Callable[[int, str], Awaitable[Optional[str]]],
    check_social: Callable[[int, str], Awaitable[tuple]],
    get_boost: Callable[[int], dict],
    set_boost: Callable[[int, dict], Optional[str]],
    send_boost_test: Callable[[int, int], Awaitable[Optional[str]]],
    get_giveaways: Callable[[int], dict],
    start_giveaway: Callable[[int, int, dict], Awaitable[tuple]],
    end_giveaway: Callable[[int, str], Awaitable[Optional[str]]],
    reroll_giveaway: Callable[[int, str, int], Awaitable[tuple]],
) -> None:
    """Registers every /auth, /dashboard, and /api route onto the shared
    aiohttp `app` (the same one the top.gg webhook runs on). Everything
    this module needs from the bot/config side comes in as a callable:
      - get_bot()                    -> the discord.py Bot instance
      - get_leveling(guild_id)       -> {"enabled", "channel_id", "difficulty", "xp_min", "xp_max",
        "cooldown", "message", "noxp_roles": [{"id","name"}], "level_roles": [{"level","role_id","role_name"}]}
      - set_leveling(guild_id, dict) -> applies + persists a partial update; returns an error string or None
      - add/remove_leveling_noxp_role(guild_id, role_id) -> mutate the no-XP role list by one role
      - set_leveling_role_reward(guild_id, level, role_id) -> upsert one level's role reward; returns an error string or None
      - remove_leveling_role_reward(guild_id, level) -> remove one level's role reward
      - get_tickets(guild_id) -> {"panels": [{"id","title","description","welcome_message","category_id",
        "category_name","log_channel_id","log_channel_name","support_role_id","support_role_name",
        "max_tickets","thumbnail","image","color","button_label","button_emoji","button_style",
        "open_type","is_live","post_channel_id","post_channel_name","types_count"}]}
      - set_ticket_panel(guild_id, panel_id, dict) -> settings-only update on a panel that already
        exists; applies + persists, and refreshes the live panel message in place if there is one.
        Returns an error string or None.
      - send_ticket_panel(guild_id, panel_id, dict, post_channel_id) -> ASYNC (await this one).
        Creates a brand-new panel and posts it, OR updates + reposts/moves an existing one — same
        mechanics as the /ticketpanel builder's own Send/Update step (edits the existing live message
        in place if it's still there, otherwise posts fresh in post_channel_id). Returns an error
        string or None.
      - get_components(guild_id) -> {"components": [{"id","title","description","thumbnail","image",
        "color","buttons":[{"index","kind","label","url","emoji","style","response_title",
        "response_description","response_thumbnail","response_banner","description"}],"is_live",
        "post_channel_id","post_channel_name"}], "max_buttons": int} — mirrors the `/component` builder
        (a Container message with link and/or response buttons).
      - set_component(guild_id, component_id, dict) -> settings-only update (title/description/
        thumbnail/image/color) on a message that already exists; refreshes the live message in place
        if there is one. Returns an error string or None.
      - send_component(guild_id, component_id, dict, post_channel_id) -> ASYNC (await this one).
        Same create-or-move mechanics as send_ticket_panel, for a message component instead of a
        ticket panel.
      - add_component_button(guild_id, component_id, dict) -> dict needs "kind": "link" (+ label, url,
        emoji) or "kind": "response" (+ label, response_title, response_description, emoji, style,
        response_thumbnail, response_banner). Appends one button; returns an error string or None, and
        refreshes the live message if there is one.
      - remove_component_button(guild_id, component_id, index) -> removes one button by its index;
        returns an error string or None, and refreshes the live message if there is one.
      - get_antinuke(guild_id)       -> {"enabled", "log_channel", "punishment", "whitelist": [...], "bot_has_audit_log_perm"}
      - set_antinuke(guild_id, dict) -> applies + persists a partial update; returns an error string or None
      - add/remove_antinuke_whitelist(guild_id, user_id) -> mutate the whitelist by one user
      - get_verification(guild_id)   -> {"enabled", "channel_id", "unverified_role_id", "verified_role_id",
        "log_channel_id", "panel_title", "panel_message", "result_message", "defaults": {...}, "limits": {...},
        "panel": {"is_live","channel_id","channel_name"}, "health": [{"key","level","label","detail"}],
        "ready": bool, "pending_members", "verified_members", "icon_url", "icon_fallback"} — mirrors the
        `verification` command family plus live health checks (level is ok / warn / error / info).
      - set_verification(guild_id, dict) -> partial update, validated as a whole and only committed if every
        check passes (same bar as `verification enable`, plus the two roles must differ). Returns an error
        string or None, and refreshes the live Verify panel in place when its title/message changed.
      - send_verification_panel(guild_id, channel_id|None) -> ASYNC (await this one). Posts the Verify button
        (or edits it in place if it's already live in that channel; a different channel moves it). Returns an
        error string or None.
      - get_customization(uid)       -> {"is_premium", "rank_colors", "rank_background", "profile_colors", "profile_background"}
        (rank_* mirrors the `rankcolor`/`rankbg` commands — rank card + level-up card;
         profile_* mirrors `idcardcolor`/`idcardbg` — the `profile` ID card, kept separate)
      - set_rank_colors/set_profile_colors(uid, [hex, hex, hex?] | None) -> error string or None; None removes the gradient
      - set_rank_background/set_profile_background(uid, url | None) -> error string or None; None removes the background
        All five are user-scoped (not guild-scoped) and are expected to enforce the Premium
        gate themselves, exactly like the equivalent Discord commands do.
      - get_payment_methods() -> {"qris": {...}, "bank": {...}, "ewallet": {...}} — only the enabled
        ones (and only their display fields) are meant to reach the client; the bot owner configures
        these themselves once real payment is wired up.
      - get_autoresponse(guild_id) -> {"enabled", "limit", "entries": [{"key","trigger","response","match","case_sensitive"}]};
        set_autoresponse_enabled(guild_id, bool); upsert_autoresponse(guild_id, trigger, response, match,
        case_sensitive) -> error|None; delete_autoresponse(guild_id, key).
      - get_welcome(guild_id) -> {"welcome": {...}, "goodbye": {...}} (each: enabled, channel_id, embed, title,
        color, message); set_welcome(guild_id, section, partial dict) -> error|None;
        send_welcome_test(guild_id, section, user_id) -> ASYNC, posts a preview using the caller as the member.
      - list_orders(uid, admin) -> [order dict]: the caller's own orders, or EVERY order when admin=True.
        get_order_proof(order_id) -> (bytes, ext) | None. can_admin(uid) -> bool (bot owner / Moonkeeper).
        decide_order(order_id, "approve"|"reject", actor_uid, activate, reason) -> ASYNC (ok, message, order|None);
        the callback owns the "only pending orders can be decided" rule.
      - get_perks(uid) -> {"premium": {active, permanent, expires}, "noprefix": {...}, "noprefix_via_premium": bool}.
      - get_warnings(guild_id) -> {user_id_str: [{"reason","warned_by","timestamp"}]} (only users with warnings);
        add_warning(guild_id, uid, reason, by_uid) -> ASYNC (error|None, dm_sent); remove_warning(guild_id, uid,
        index_1_based, timestamp) -> error|None (the timestamp guards against removing the wrong entry);
        clear_warnings(guild_id, uid).
      - get_social(guild_id, viewer_uid) -> {"subs": [...], "limits": {...}, "youtube_api": bool, "access": {can_add, reason,
        premium_required, premium, staff, free_limit, free_used, per_user_limit, per_user_used}}; add_social(guild_id, data, uid) -> ASYNC
        (error|None, sub_view|None, warning|None) — the callback enforces the Premium gate; update_social(guild_id, sub_id, patch) -> error|None;
        delete_social(guild_id, sub_id); test_social(guild_id, sub_id) -> ASYNC error|None (posts a marked sample);
        check_social(guild_id, sub_id) -> ASYNC (error|None, report text) — read-only diagnostic.
      - get_boost(guild_id) -> {enabled, channel_id, title, emoji, description, defaults{}, stats{count,tier}};
        set_boost(guild_id, partial dict) -> error|None; send_boost_test(guild_id, uid) -> ASYNC error|None.
      - get_giveaways(guild_id) -> {"active": [...], "history": [...], "limits": {...}};
        start_giveaway(guild_id, uid, data) -> ASYNC (error|None, view|None) — the callback owns ALL validation;
        end_giveaway(guild_id, message_id) -> ASYNC error|None; reroll_giveaway(guild_id, message_id, count) -> ASYNC (error|None, winners|None).
      - (Overview and AutoMod need no callbacks: they read/act on Discord directly through get_bot().)
      - create_premium_order(uid, username, product, plan_id, plan_label, price, proof, proof_ext)
        -> order_id (str). Called once a logged-in user submits the checkout form on
        /dashboard/checkout. `plan_label`/`price` come from PRICING above (never from the client);
        `proof` is the verified payment-screenshot bytes and `proof_ext` is png/jpg/webp. This is an
        ORDER, not a confirmed payment — persisting it and (best-effort) notifying the bot owner is
        entirely up to this callable; fulfillment stays manual (the owner runs `grantpremium`/`noprefix`
        themselves). It may raise ValueError(message) to reject an order (e.g. too many pending
        orders); the message is shown to the buyer as-is.
    """

    def _session_from_request(request: web.Request) -> Optional[dict]:
        return read_session(request.cookies.get(SESSION_COOKIE), session_secret)

    def _guild_summaries(bot) -> Callable[[int], Optional[dict]]:
        def _get(guild_id: int):
            g = bot.get_guild(guild_id)
            if not g:
                return None
            return {"id": str(g.id), "name": g.name, "icon": str(g.icon.url) if g.icon else None}
        return _get

    # ---------------- OAuth2 login flow ----------------

    async def handle_login(request: web.Request) -> web.Response:
        next_path = request.query.get("next", "")
        # Only ever redirect back into our own /dashboard/* — never an
        # open redirect to an arbitrary host.
        state = next_path if next_path.startswith("/dashboard") else ""
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "identify guilds",
            "prompt": "none",
        }
        if state:
            params["state"] = state
        return web.HTTPFound(f"https://discord.com/oauth2/authorize?{urlencode(params)}")

    async def handle_callback(request: web.Request) -> web.Response:
        code = request.query.get("code")
        if not code:
            return web.HTTPFound("/dashboard?error=missing_code")

        async with aiohttp.ClientSession() as session:
            token_resp = await session.post(
                f"{DISCORD_API}/oauth2/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            if token_resp.status != 200:
                log.warning(f"OAuth token exchange failed: {token_resp.status} {await token_resp.text()}")
                return web.HTTPFound("/dashboard?error=oauth_failed")
            token_data = await token_resp.json()
            access_token = token_data["access_token"]
            auth_header = {"Authorization": f"Bearer {access_token}"}

            user_resp = await session.get(f"{DISCORD_API}/users/@me", headers=auth_header)
            guilds_resp = await session.get(f"{DISCORD_API}/users/@me/guilds", headers=auth_header)
            if user_resp.status != 200 or guilds_resp.status != 200:
                return web.HTTPFound("/dashboard?error=oauth_failed")
            user = await user_resp.json()
            user_guilds = await guilds_resp.json()

        bot = get_bot()
        manageable = []
        for g in user_guilds:
            try:
                perms = int(g.get("permissions", 0))
            except (TypeError, ValueError):
                perms = 0
            can_manage = g.get("owner") or (perms & MANAGE_GUILD_BIT) == MANAGE_GUILD_BIT
            if not can_manage:
                continue
            bot_present = bot.get_guild(int(g["id"])) is not None if bot else False
            manageable.append({
                "id": g["id"], "name": g["name"],
                "icon": (f"https://cdn.discordapp.com/icons/{g['id']}/{g['icon']}.png" if g.get("icon") else None),
                "bot_present": bot_present,
            })

        session_data = {
            "uid": user["id"],
            "username": user.get("global_name") or user["username"],
            "avatar": (f"https://cdn.discordapp.com/avatars/{user['id']}/{user['avatar']}.png" if user.get("avatar") else None),
            "guilds": manageable,
        }
        cookie = create_session(session_data, session_secret)
        dest = request.query.get("state") or "/dashboard"
        if not dest.startswith("/dashboard"):
            dest = "/dashboard"
        resp = web.HTTPFound(dest)
        resp.set_cookie(SESSION_COOKIE, cookie, max_age=SESSION_MAX_AGE, httponly=True, samesite="Lax", secure=True)
        return resp

    async def handle_logout(request: web.Request) -> web.Response:
        resp = web.HTTPFound("/dashboard")
        resp.del_cookie(SESSION_COOKIE)
        return resp

    # ---------------- JSON API ----------------

    async def api_me(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"logged_in": False})
        bot = get_bot()
        guilds = sess.get("guilds", [])
        if bot:
            for g in guilds:
                g["bot_present"] = bot.get_guild(int(g["id"])) is not None
        return web.json_response({
            "logged_in": True,
            "username": sess["username"],
            "avatar": sess["avatar"],
            "guilds": guilds,
            "is_admin": bool(can_admin(int(sess["uid"]))),
        })

    def _require_guild_access(request: web.Request, guild_id: str):
        """Returns (session, error_response_or_None). Checks the cached
        'can manage' flag from login AND a LIVE bot-presence check — the
        cache only ever grants trying to read; presence is always fresh."""
        sess = _session_from_request(request)
        if not sess:
            return None, web.json_response({"error": "not_logged_in"}, status=401)
        allowed = any(g["id"] == guild_id for g in sess.get("guilds", []))
        if not allowed:
            return None, web.json_response({"error": "forbidden"}, status=403)
        bot = get_bot()
        if not bot or not bot.get_guild(int(guild_id)):
            return None, web.json_response({"error": "bot_not_in_guild"}, status=404)
        return sess, None

    async def api_get_leveling(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_leveling(int(guild_id)))

    async def api_patch_leveling(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        # lightweight CSRF mitigation: cross-site form posts can't set this
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        update = {}
        if "enabled" in body:
            update["enabled"] = bool(body["enabled"])
        if "channel_id" in body:
            update["channel_id"] = str(body["channel_id"]) if body["channel_id"] else None
        if "difficulty" in body:
            try:
                d = float(body["difficulty"])
            except (TypeError, ValueError):
                return web.json_response({"error": "invalid_difficulty"}, status=400)
            if not (0.1 <= d <= 10):
                return web.json_response({"error": "difficulty_out_of_range"}, status=400)
            update["difficulty"] = d
        if "xp_min" in body or "xp_max" in body:
            try:
                if "xp_min" in body:
                    update["xp_min"] = int(body["xp_min"])
                if "xp_max" in body:
                    update["xp_max"] = int(body["xp_max"])
            except (TypeError, ValueError):
                return web.json_response({"error": "invalid_xp_range"}, status=400)
        if "cooldown" in body:
            try:
                update["cooldown"] = int(body["cooldown"])
            except (TypeError, ValueError):
                return web.json_response({"error": "invalid_cooldown"}, status=400)
        if "message" in body:
            update["message"] = str(body["message"])[:800]
        error = set_leveling(int(guild_id), update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_leveling(int(guild_id)))

    async def api_guild_roles(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        bot = get_bot()
        guild = bot.get_guild(int(guild_id))
        top = guild.me.top_role if guild.me else None
        roles = [
            {"id": str(r.id), "name": r.name, "assignable": bool(top and not r.managed and r < top)}
            for r in guild.roles if not r.is_default()
        ]
        roles.sort(key=lambda r: r["name"].lower())
        return web.json_response(roles)

    async def api_guild_categories(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        bot = get_bot()
        guild = bot.get_guild(int(guild_id))
        cats = [{"id": str(c.id), "name": c.name} for c in guild.categories]
        cats.sort(key=lambda c: c["name"].lower())
        return web.json_response(cats)

    async def api_guild_emojis(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        bot = get_bot()
        guild = bot.get_guild(int(guild_id))
        emojis = [{"id": str(e.id), "name": e.name, "animated": e.animated, "url": str(e.url), "tag": f"<{'a' if e.animated else ''}:{e.name}:{e.id}>"} for e in guild.emojis]
        emojis.sort(key=lambda e: e["name"].lower())
        return web.json_response(emojis)

    async def api_get_tickets(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_tickets(int(guild_id)))

    def _extract_ticket_fields(body: dict) -> dict:
        fields = {}
        for key in ("title", "description", "welcome_message", "thumbnail", "image", "color", "button_label", "button_emoji", "button_style", "open_type"):
            if key in body:
                fields[key] = str(body[key]) if body[key] is not None else ""
        for key in ("category_id", "log_channel_id", "support_role_id"):
            if key in body:
                fields[key] = str(body[key]) if body[key] else None
        if "max_tickets" in body:
            fields["max_tickets"] = body["max_tickets"]
        return fields

    async def api_patch_ticket_panel(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        panel_id = request.match_info["panel_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        update = _extract_ticket_fields(body)
        error = set_ticket_panel(int(guild_id), panel_id, update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_tickets(int(guild_id)))

    async def api_post_ticket_panel(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        panel_id = str(body.get("panel_id", "")).strip()
        post_channel_id = body.get("post_channel_id")
        if not panel_id or not post_channel_id:
            return web.json_response({"error": "Pick a panel ID and a channel to post in."}, status=400)
        try:
            post_channel_id = int(post_channel_id)
        except (TypeError, ValueError):
            return web.json_response({"error": "invalid_channel"}, status=400)
        fields = _extract_ticket_fields(body)
        error = await send_ticket_panel(int(guild_id), panel_id, fields, post_channel_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_tickets(int(guild_id)))

    async def api_get_components(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_components(int(guild_id)))

    def _extract_component_fields(body: dict) -> dict:
        fields = {}
        for key in ("title", "description", "thumbnail", "image", "color"):
            if key in body:
                fields[key] = str(body[key]) if body[key] is not None else ""
        return fields

    async def api_patch_component(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        component_id = request.match_info["component_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        update = _extract_component_fields(body)
        error = set_component(int(guild_id), component_id, update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_components(int(guild_id)))

    async def api_post_component(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        component_id = str(body.get("component_id", "")).strip()
        post_channel_id = body.get("post_channel_id")
        if not component_id or not post_channel_id:
            return web.json_response({"error": "Pick a message ID and a channel to post in."}, status=400)
        try:
            post_channel_id = int(post_channel_id)
        except (TypeError, ValueError):
            return web.json_response({"error": "invalid_channel"}, status=400)
        fields = _extract_component_fields(body)
        error = await send_component(int(guild_id), component_id, fields, post_channel_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_components(int(guild_id)))

    async def api_add_component_button(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        component_id = request.match_info["component_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        kind = str(body.get("kind", "")).strip()
        button_fields = {"kind": kind}
        for key in ("label", "url", "emoji", "style", "response_title", "response_description", "response_thumbnail", "response_banner"):
            if key in body:
                button_fields[key] = str(body[key]) if body[key] is not None else ""
        error = add_component_button(int(guild_id), component_id, button_fields)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_components(int(guild_id)))

    async def api_remove_component_button(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        component_id = request.match_info["component_id"]
        index = request.match_info["index"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            index = int(index)
        except (TypeError, ValueError):
            return web.json_response({"error": "invalid_index"}, status=400)
        error = remove_component_button(int(guild_id), component_id, index)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_components(int(guild_id)))

    async def api_add_leveling_noxp(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            role_id = int(body["id"])
        except Exception:
            return web.json_response({"error": "invalid_id"}, status=400)
        error = add_leveling_noxp_role(int(guild_id), role_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_leveling(int(guild_id)))

    async def api_remove_leveling_noxp(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        role_id = request.match_info["role_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            remove_leveling_noxp_role(int(guild_id), int(role_id))
        except Exception:
            return web.json_response({"error": "invalid_id"}, status=400)
        return web.json_response(get_leveling(int(guild_id)))

    async def api_set_leveling_role_reward(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            level = int(body["level"])
            role_id = int(body["role_id"])
        except Exception:
            return web.json_response({"error": "invalid_id"}, status=400)
        error = set_leveling_role_reward(int(guild_id), level, role_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_leveling(int(guild_id)))

    async def api_remove_leveling_role_reward(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        level = request.match_info["level"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            remove_leveling_role_reward(int(guild_id), int(level))
        except Exception:
            return web.json_response({"error": "invalid_level"}, status=400)
        return web.json_response(get_leveling(int(guild_id)))

    async def api_guild_channels(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        bot = get_bot()
        guild = bot.get_guild(int(guild_id))
        channels = [{"id": str(c.id), "name": c.name} for c in guild.text_channels]
        return web.json_response(channels)

    async def api_get_antinuke(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_antinuke(int(guild_id)))

    async def api_patch_antinuke(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        update = {}
        if "enabled" in body:
            update["enabled"] = bool(body["enabled"])
        if "log_channel" in body:
            update["log_channel"] = str(body["log_channel"]) if body["log_channel"] else None
        if "punishment" in body:
            update["punishment"] = str(body["punishment"])
        error = set_antinuke(int(guild_id), update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_antinuke(int(guild_id)))

    async def api_add_antinuke_whitelist(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            user_id = int(body["user_id"])
        except Exception:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        error = add_antinuke_whitelist(int(guild_id), user_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_antinuke(int(guild_id)))

    async def api_remove_antinuke_whitelist(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        user_id = request.match_info["user_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            remove_antinuke_whitelist(int(guild_id), int(user_id))
        except Exception:
            return web.json_response({"error": "invalid_user_id"}, status=400)
        return web.json_response(get_antinuke(int(guild_id)))

    async def api_get_antispam(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_antispam(int(guild_id)))

    async def api_patch_antispam(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        update = {}
        if "enabled" in body:
            update["enabled"] = bool(body["enabled"])
        for field in ("trap_channel", "log_channel"):
            if field in body:
                update[field] = str(body[field]) if body[field] else None
        if "punishment" in body:
            update["punishment"] = str(body["punishment"])
        error = set_antispam(int(guild_id), update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_antispam(int(guild_id)))

    async def api_add_antispam_ignore(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        kind = request.match_info["kind"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if kind not in ("user", "role"):
            return web.json_response({"error": "invalid_kind"}, status=400)
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            target_id = int(body["id"])
        except Exception:
            return web.json_response({"error": "invalid_id"}, status=400)
        error = add_antispam_ignore(int(guild_id), kind, target_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_antispam(int(guild_id)))

    async def api_remove_antispam_ignore(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        kind = request.match_info["kind"]
        target_id = request.match_info["target_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if kind not in ("user", "role"):
            return web.json_response({"error": "invalid_kind"}, status=400)
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            remove_antispam_ignore(int(guild_id), kind, int(target_id))
        except Exception:
            return web.json_response({"error": "invalid_id"}, status=400)
        return web.json_response(get_antispam(int(guild_id)))

    # ---------------- My Rank Card / Profile customization (user-scoped) ----------------
    # Same validation shapes as the `rankcolor`/`rankbg`/`idcardcolor`/`idcardbg`
    # commands: 2-3 six-digit hex colors, or a direct image URL ending in
    # .png/.jpg/.jpeg/.webp. The injected setters own the authoritative check
    # (and the Premium gate) — this just does cheap shape validation so bad
    # input never even reaches them.
    _HEX_RE = re.compile(r"^#?[0-9A-Fa-f]{6}$")
    _URL_RE = re.compile(r"^https?://\S+\.(png|jpe?g|webp)(\?\S*)?$", re.IGNORECASE)

    def _parse_colors_body(body: dict):
        """Returns (colors_or_None_or_SENTINEL_missing, error_or_None).
        `colors: null` (or an empty list) means "remove the gradient"."""
        if "colors" not in body:
            return None, "missing_colors"
        colors = body["colors"]
        if colors is None or colors == []:
            return None, None
        if not isinstance(colors, list) or not (2 <= len(colors) <= 3) or not all(isinstance(c, str) for c in colors):
            return None, "Give 2 or 3 hex colors, e.g. #A672FF."
        if not all(_HEX_RE.match(c.strip()) for c in colors):
            return None, "That doesn't look like a valid hex color — use 6-digit hex like #A672FF."
        return [c.strip().lstrip("#") for c in colors], None

    def _parse_url_body(body: dict):
        if "url" not in body:
            return None, "missing_url"
        url = body["url"]
        if not url:
            return None, None
        url = str(url).strip()
        if not _URL_RE.match(url):
            return None, "That doesn't look like a valid direct image URL — it must start with http(s):// and end in .png, .jpg, .jpeg, or .webp."
        return url, None

    async def api_get_customization(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        return web.json_response(get_customization(int(sess["uid"])))

    async def _handle_customization_patch(request: web.Request, kind: str) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)

        uid = int(sess["uid"])
        if kind in ("rankcolor", "idcardcolor"):
            value, err = _parse_colors_body(body)
            if err == "missing_colors":
                return web.json_response({"error": "missing_colors"}, status=400)
            if err:
                return web.json_response({"error": err}, status=400)
            setter = set_rank_colors if kind == "rankcolor" else set_profile_colors
        else:
            value, err = _parse_url_body(body)
            if err == "missing_url":
                return web.json_response({"error": "missing_url"}, status=400)
            if err:
                return web.json_response({"error": err}, status=400)
            setter = set_rank_background if kind == "rankbg" else set_profile_background

        error = setter(uid, value)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_customization(uid))

    async def api_patch_rankcolor(request: web.Request) -> web.Response:
        return await _handle_customization_patch(request, "rankcolor")

    async def api_patch_rankbg(request: web.Request) -> web.Response:
        return await _handle_customization_patch(request, "rankbg")

    async def api_patch_idcardcolor(request: web.Request) -> web.Response:
        return await _handle_customization_patch(request, "idcardcolor")

    async def api_patch_idcardbg(request: web.Request) -> web.Response:
        return await _handle_customization_patch(request, "idcardbg")

    # ---------------- Premium checkout (order intake — no live payment yet) ----------------

    _order_attempts: dict = {}   # uid -> [timestamps of recent upload attempts]
    _order_last_ok: dict = {}    # uid -> time of the last accepted order
    _qris_cache: dict = {}       # url -> (fetched_at, bytes, content_type)

    async def api_get_payment_methods(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        return web.json_response(get_payment_methods())

    async def api_get_premium_plans(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        return web.json_response(PRICING)

    async def api_get_qris_image(request: web.Request) -> web.Response:
        """Serves the owner's QRIS image from our own origin so the checkout
        page can show it reliably (no hotlink/expiry surprises mid-checkout)
        and offer a real Download button (`?download=1`)."""
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        url = str((get_payment_methods().get("qris") or {}).get("image_url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return web.json_response({"error": "no_qris"}, status=404)
        hit = _qris_cache.get(url)
        if hit and time.time() - hit[0] < 600:
            _, body, ctype = hit
        else:
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                async with aiohttp.ClientSession(timeout=timeout) as http:
                    async with http.get(url) as r:
                        if r.status != 200:
                            return web.json_response({"error": "qris_unavailable"}, status=502)
                        ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
                        if not ctype.startswith("image/"):
                            return web.json_response({"error": "qris_not_an_image"}, status=502)
                        buf = bytearray()
                        async for chunk in r.content.iter_chunked(65536):
                            buf.extend(chunk)
                            if len(buf) > MAX_QRIS_BYTES:
                                return web.json_response({"error": "qris_too_large"}, status=502)
                        body = bytes(buf)
            except Exception:
                log.warning("Could not fetch the QRIS image", exc_info=True)
                return web.json_response({"error": "qris_unavailable"}, status=502)
            _qris_cache[url] = (time.time(), body, ctype)
        ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}.get(ctype, "png")
        disposition = "attachment" if request.query.get("download") else "inline"
        return web.Response(body=body, content_type=ctype, headers={
            "Content-Disposition": f'{disposition}; filename="QRIS-VALLENT-EXS.{ext}"',
            "Cache-Control": "private, max-age=300",
        })

    async def api_post_premium_order(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        if not request.content_type.startswith("multipart/"):
            return web.json_response({"error": "Please attach your payment proof."}, status=400)

        uid = int(sess["uid"])
        now = time.time()
        last_ok = _order_last_ok.get(uid, 0)
        if now - last_ok < ORDER_COOLDOWN_SECONDS:
            wait = int(ORDER_COOLDOWN_SECONDS - (now - last_ok)) + 1
            return web.json_response({"error": f"Please wait {wait}s before submitting another order."}, status=429)
        recent = [t for t in _order_attempts.get(uid, []) if now - t < 3600]
        if len(recent) >= ORDER_MAX_PER_HOUR:
            return web.json_response({"error": "Too many order attempts. Please try again in a while or contact support."}, status=429)
        recent.append(now)
        _order_attempts[uid] = recent

        fields: dict = {}
        proof = bytearray()
        try:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if not hasattr(part, "read_chunk"):
                    continue
                if part.name == "proof":
                    while True:
                        chunk = await part.read_chunk(65536)
                        if not chunk:
                            break
                        proof.extend(chunk)
                        if len(proof) > MAX_PROOF_BYTES:
                            return web.json_response({"error": "That image is too large (max 6 MB). Try a smaller screenshot."}, status=413)
                elif part.name in ("product", "plan_id"):
                    fields[part.name] = (await part.text())[:40].strip()
        except Exception:
            return web.json_response({"error": "Couldn't read the upload. Please try again."}, status=400)

        product = fields.get("product", "").lower()
        plan_id = fields.get("plan_id", "")
        plan = (PRICING.get(product) or {}).get(plan_id)
        if not plan:
            return web.json_response({"error": "That plan doesn't exist. Go back to pricing and pick again."}, status=400)
        ext = sniff_image(bytes(proof)) if len(proof) > 2048 else None
        if not ext:
            return web.json_response({"error": "Attach your payment proof as a PNG, JPG or WEBP screenshot."}, status=400)

        try:
            order_id = create_premium_order(uid, sess["username"], product, plan_id,
                                            plan["label"], plan["price"], bytes(proof), ext)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=409)
        _order_last_ok[uid] = time.time()
        return web.json_response({"order_id": order_id, "label": plan["label"], "price": plan["price"]})

    # ---------------- Verification ----------------

    async def api_get_verification(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_verification(int(guild_id)))

    async def api_patch_verification(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "invalid_json"}, status=400)
        update = {}
        if "enabled" in body:
            update["enabled"] = bool(body["enabled"])
        for key in ("channel_id", "unverified_role_id", "verified_role_id", "log_channel_id"):
            if key in body:
                update[key] = str(body[key]) if body[key] else None
        for key in ("panel_title", "panel_message", "result_message"):
            if key in body:
                update[key] = str(body[key]) if body[key] is not None else ""
        error = set_verification(int(guild_id), update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_verification(int(guild_id)))

    async def api_post_verification_panel(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            body = {}
        raw_channel = body.get("channel_id") if isinstance(body, dict) else None
        try:
            channel_id = int(raw_channel) if raw_channel else None
        except (TypeError, ValueError):
            return web.json_response({"error": "invalid_channel_id"}, status=400)
        error = await send_verification_panel(int(guild_id), channel_id)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_verification(int(guild_id)))

    # ---------------- Frontend shell ----------------

    async def serve_dashboard_shell(request: web.Request) -> web.Response:
        return web.Response(text=DASHBOARD_HTML, content_type="text/html")

    # ---------------- Overview ----------------
    _BOT_PERMS = [
        ("manage_roles",     "Manage Roles",      "level rewards, verification and role tools"),
        ("manage_channels",  "Manage Channels",   "creating ticket channels and verification setup"),
        ("manage_messages",  "Manage Messages",   "antispam cleanup and message tools"),
        ("kick_members",     "Kick Members",      "kick punishments"),
        ("ban_members",      "Ban Members",       "ban punishments"),
        ("moderate_members", "Timeout Members",   "timeout punishments"),
        ("view_audit_log",   "View Audit Log",    "Anti-Nuke detection"),
        ("manage_guild",     "Manage Server",     "creating AutoMod rules"),
        ("embed_links",      "Embed Links",       "panels and embedded messages"),
    ]

    def _guild_or_404(guild_id: str):
        guild = get_bot().get_guild(int(guild_id))
        if guild is None:
            return None, web.json_response({"error": "guild_not_found"}, status=404)
        return guild, None

    async def api_get_overview(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        me = guild.me
        perms = me.guild_permissions
        return web.json_response({
            "name": guild.name,
            "member_count": guild.member_count or 0,
            "channel_count": len([c for c in guild.channels if not isinstance(c, discord.CategoryChannel)]),
            "role_count": max(len(guild.roles) - 1, 0),
            "bot_top_role": me.top_role.name,
            "roles_above_bot": sum(1 for r in guild.roles if r.position > me.top_role.position),
            "permissions": [
                {"key": key, "label": label, "why": why, "ok": bool(perms.administrator or getattr(perms, key))}
                for key, label, why in _BOT_PERMS
            ],
        })

    # ---------------- Auto-Response ----------------
    async def api_get_autoresponse(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_autoresponse(int(guild_id)))

    async def api_patch_autoresponse(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if "enabled" in body:
            set_autoresponse_enabled(int(guild_id), bool(body["enabled"]))
        return web.json_response(get_autoresponse(int(guild_id)))

    async def api_post_autoresponse_entry(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            trigger, response = str(body["trigger"]), str(body["response"])
            match = str(body.get("match", "contains"))
            case_sensitive = bool(body.get("case_sensitive", False))
        except Exception:
            return web.json_response({"error": "invalid_request"}, status=400)
        error = upsert_autoresponse(int(guild_id), trigger, response, match, case_sensitive)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_autoresponse(int(guild_id)))

    async def api_delete_autoresponse_entry(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        key = request.query.get("key", "")
        if not key:
            return web.json_response({"error": "missing_key"}, status=400)
        delete_autoresponse(int(guild_id), key)
        return web.json_response(get_autoresponse(int(guild_id)))

    # ---------------- AutoMod (Discord's native rules) ----------------
    _AM_KINDS = {
        discord.AutoModRuleTriggerType.keyword_preset: ("profanity", "Profanity & slurs filter"),
        discord.AutoModRuleTriggerType.keyword:        ("keywords", "Blocked words"),
        discord.AutoModRuleTriggerType.mention_spam:   ("mention_spam", "Mention spam"),
        discord.AutoModRuleTriggerType.spam:           ("spam", "Spam content"),
        discord.AutoModRuleTriggerType.harmful_link:   ("links", "Harmful links"),
    }

    def _automod_rule_json(rule, bot_id: int) -> dict:
        kind, label = _AM_KINDS.get(rule.trigger.type, ("other", "Other"))
        if kind == "keywords":
            n = len(rule.trigger.keyword_filter or []) + len(rule.trigger.regex_patterns or [])
            summary = f"{n} blocked word{'s' if n != 1 else ''} or pattern{'s' if n != 1 else ''}"
        elif kind == "profanity":
            p = rule.trigger.presets
            names = [n for n, on in (("profanity", p.profanity), ("sexual content", p.sexual_content), ("slurs", p.slurs)) if on] if p else []
            summary = "Blocks " + (", ".join(names) if names else "preset words")
        elif kind == "mention_spam":
            summary = f"Blocks messages with more than {rule.trigger.mention_limit} mentions"
        else:
            summary = "Managed in Server Settings"
        return {
            "id": str(rule.id), "name": rule.name, "enabled": bool(rule.enabled),
            "kind": kind, "kind_label": label, "summary": summary,
            "mine": rule.creator_id == bot_id,
            "alert_channel_id": next((str(a.channel_id) for a in rule.actions if a.channel_id), None),
        }

    async def _automod_state(guild) -> dict:
        can_manage = bool(guild.me.guild_permissions.manage_guild)
        rules = []
        if can_manage:
            try:
                rules = [_automod_rule_json(r, guild.me.id) for r in await guild.fetch_automod_rules()]
            except discord.HTTPException:
                can_manage = False
        return {"can_manage": can_manage, "rules": rules}

    async def api_get_automod(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        return web.json_response(await _automod_state(guild))

    async def api_post_automod(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        if not guild.me.guild_permissions.manage_guild:
            return web.json_response({"error": "Give the bot the Manage Server permission first."}, status=400)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        kind = str(body.get("kind", ""))
        name = str(body.get("name") or "").strip()[:100]
        if kind == "profanity":
            trigger = discord.AutoModTrigger(presets=discord.AutoModPresets(profanity=True, sexual_content=True, slurs=True))
            name = name or "VALLENT EXS — Profanity filter"
        elif kind == "keywords":
            raw = body.get("keywords") or []
            words = []
            for w in (raw if isinstance(raw, list) else str(raw).replace(",", "\n").split("\n")):
                w = str(w).strip()
                if w and w.lower() not in [x.lower() for x in words]:
                    words.append(w)
            if not words:
                return web.json_response({"error": "Add at least one word to block."}, status=400)
            if len(words) > 100 or any(len(w) > 60 for w in words):
                return web.json_response({"error": "Use up to 100 words, each at most 60 characters."}, status=400)
            trigger = discord.AutoModTrigger(keyword_filter=words)
            name = name or "VALLENT EXS — Blocked words"
        elif kind == "mention_spam":
            try:
                limit = int(body.get("mention_limit"))
            except (TypeError, ValueError):
                limit = 0
            if not 1 <= limit <= 50:
                return web.json_response({"error": "The mention limit must be between 1 and 50."}, status=400)
            trigger = discord.AutoModTrigger(mention_limit=limit)
            name = name or "VALLENT EXS — Mention spam"
        else:
            return web.json_response({"error": "Unknown rule type."}, status=400)

        block_message = str(body.get("block_message") or "").strip()
        if len(block_message) > 150:
            return web.json_response({"error": "The block message can be at most 150 characters."}, status=400)
        actions = [discord.AutoModRuleAction(custom_message=block_message or None)]
        alert = body.get("alert_channel_id")
        if alert:
            ch = guild.get_channel(int(alert)) if str(alert).isdigit() else None
            if not isinstance(ch, discord.TextChannel):
                return web.json_response({"error": "Pick a text channel for alerts."}, status=400)
            actions.append(discord.AutoModRuleAction(channel_id=ch.id))
        try:
            await guild.create_automod_rule(
                name=name, event_type=discord.AutoModRuleEventType.message_send, trigger=trigger,
                actions=actions, enabled=True, reason=f"Dashboard — {sess['username']}")
        except discord.Forbidden:
            return web.json_response({"error": "Discord refused: the bot lacks permission to manage AutoMod."}, status=400)
        except discord.HTTPException as exc:
            return web.json_response({"error": f"Discord rejected the rule: {exc.text or 'invalid settings'}"}, status=400)
        return web.json_response(await _automod_state(guild))

    async def _automod_mine_or_error(guild, rule_id: str):
        try:
            rule = await guild.fetch_automod_rule(int(rule_id))
        except (ValueError, discord.HTTPException):
            return None, web.json_response({"error": "Rule not found."}, status=404)
        if rule.creator_id != guild.me.id:
            return None, web.json_response({"error": "This rule wasn't created by the bot. Manage it in Server Settings → AutoMod."}, status=403)
        return rule, None

    async def api_patch_automod(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        try:
            body = await request.json()
            enabled = bool(body["enabled"])
        except Exception:
            return web.json_response({"error": "invalid_request"}, status=400)
        rule, err = await _automod_mine_or_error(guild, request.match_info["rule_id"])
        if err:
            return err
        try:
            await rule.edit(enabled=enabled, reason=f"Dashboard — {sess['username']}")
        except discord.HTTPException as exc:
            return web.json_response({"error": f"Discord rejected the change: {exc.text or 'try again'}"}, status=400)
        return web.json_response(await _automod_state(guild))

    async def api_delete_automod(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        rule, err = await _automod_mine_or_error(guild, request.match_info["rule_id"])
        if err:
            return err
        try:
            await rule.delete(reason=f"Dashboard — {sess['username']}")
        except discord.HTTPException as exc:
            return web.json_response({"error": f"Discord rejected the change: {exc.text or 'try again'}"}, status=400)
        return web.json_response(await _automod_state(guild))

    # ---------------- Welcome / Goodbye ----------------
    _welcome_test_last: dict = {}

    async def api_get_welcome(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_welcome(int(guild_id)))

    async def api_patch_welcome(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            section = str(body["section"])
        except Exception:
            return web.json_response({"error": "invalid_request"}, status=400)
        update = {}
        for field in ("enabled", "embed"):
            if field in body:
                update[field] = bool(body[field])
        for field in ("message", "title", "color"):
            if field in body:
                update[field] = str(body[field])
        if "channel_id" in body:
            cid = body["channel_id"]
            if cid and not str(cid).isdigit():
                return web.json_response({"error": "invalid_channel"}, status=400)
            update["channel_id"] = str(cid) if cid else None
        error = set_welcome(int(guild_id), section, update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_welcome(int(guild_id)))

    async def api_post_welcome_test(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            section = str((await request.json())["section"])
        except Exception:
            return web.json_response({"error": "invalid_request"}, status=400)
        now = time.time()
        if now - _welcome_test_last.get((guild_id, section), 0) < 10:
            return web.json_response({"error": "Wait a few seconds before sending another preview."}, status=429)
        _welcome_test_last[(guild_id, section)] = now
        error = await send_welcome_test(int(guild_id), section, int(sess["uid"]))
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"ok": True})


    # ---------------- Orders: buyer view + admin review ----------------
    def _require_admin(request: web.Request):
        sess = _session_from_request(request)
        if not sess:
            return None, web.json_response({"error": "not_logged_in"}, status=401)
        if not can_admin(int(sess["uid"])):
            return None, web.json_response({"error": "forbidden"}, status=403)
        return sess, None

    async def api_get_my_orders(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        return web.json_response({"orders": list_orders(int(sess["uid"]), False)})

    async def api_get_admin_orders(request: web.Request) -> web.Response:
        sess, err = _require_admin(request)
        if err:
            return err
        return web.json_response({"orders": list_orders(int(sess["uid"]), True)})

    async def api_get_admin_order_proof(request: web.Request) -> web.Response:
        _, err = _require_admin(request)
        if err:
            return err
        found = get_order_proof(request.match_info["order_id"])
        if not found:
            return web.json_response({"error": "no_proof"}, status=404)
        data, ext = found
        ctype = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}.get(ext)
        if not ctype:
            return web.json_response({"error": "no_proof"}, status=404)
        return web.Response(body=data, content_type=ctype, headers={
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'inline; filename="proof-{request.match_info["order_id"]}.{ext}"',
        })

    async def api_post_admin_order_decision(request: web.Request) -> web.Response:
        sess, err = _require_admin(request)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            decision = str(body["decision"])
        except Exception:
            return web.json_response({"error": "invalid_request"}, status=400)
        if decision not in ("approve", "reject"):
            return web.json_response({"error": "Unknown decision."}, status=400)
        ok, note, order = await decide_order(request.match_info["order_id"], decision, int(sess["uid"]),
                                             bool(body.get("activate", False)), str(body.get("reason") or "")[:200])
        if not ok:
            return web.json_response({"error": note, "order": order}, status=409 if order else 404)
        return web.json_response({"note": note, "order": order})

    # ---------------- Perks (buyer) ----------------
    async def api_get_my_perks(request: web.Request) -> web.Response:
        sess = _session_from_request(request)
        if not sess:
            return web.json_response({"error": "not_logged_in"}, status=401)
        return web.json_response(get_perks(int(sess["uid"])))

    # ---------------- Moderation: warnings ----------------
    _search_last: dict = {}

    def _person_json(guild, uid: int) -> dict:
        bot = get_bot()
        member = guild.get_member(uid)
        user = member or bot.get_user(uid)
        return {
            "id": str(uid),
            "name": (member.display_name if member else (user.name if user else f"User {uid}")),
            "avatar": str(user.display_avatar.url) if user else None,
            "in_server": member is not None,
        }

    def _warn_json(guild, index: int, w: dict) -> dict:
        by = w.get("warned_by")
        return {"index": index, "reason": str(w.get("reason", "")), "timestamp": str(w.get("timestamp", "")),
                "warned_by": str(by or ""), "warned_by_name": _person_json(guild, int(by))["name"] if by else "Unknown"}

    async def api_get_warnings(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        rows = []
        for uid_str, warns in get_warnings(int(guild_id)).items():
            if not uid_str.isdigit():
                continue
            person = _person_json(guild, int(uid_str))
            person.update(count=len(warns), last_at=max((str(w.get("timestamp", "")) for w in warns), default=""))
            rows.append(person)
        rows.sort(key=lambda r: r["last_at"], reverse=True)
        return web.json_response({"members": rows[:200], "total": len(rows)})

    async def api_get_member_warnings(request: web.Request) -> web.Response:
        guild_id, uid = request.match_info["guild_id"], request.match_info["uid"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        if not uid.isdigit():
            return web.json_response({"error": "invalid_user"}, status=400)
        warns = get_warnings(int(guild_id)).get(uid, [])
        return web.json_response({"member": _person_json(guild, int(uid)),
                                  "warnings": [_warn_json(guild, i + 1, w) for i, w in enumerate(warns)]})

    async def api_search_members(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        guild, err = _guild_or_404(guild_id)
        if err:
            return err
        q = request.query.get("q", "").strip()[:40]
        if len(q) < 2:
            return web.json_response({"members": []})
        now = time.time()
        if now - _search_last.get(sess["uid"], 0) < 0.4:
            return web.json_response({"error": "Slow down a little."}, status=429)
        _search_last[sess["uid"]] = now
        found = []
        try:
            if q.isdigit():
                m = guild.get_member(int(q))
                if m:
                    found.append(m)
            if not found:
                found = await asyncio.wait_for(guild.query_members(query=q, limit=10), timeout=6)
        except Exception:
            return web.json_response({"error": "Couldn't search members right now."}, status=502)
        return web.json_response({"members": [_person_json(guild, m.id) for m in found if not m.bot][:10]})

    async def api_post_warning(request: web.Request) -> web.Response:
        guild_id, uid = request.match_info["guild_id"], request.match_info["uid"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard" or not uid.isdigit():
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            reason = str((await request.json()).get("reason") or "")
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        error, dm_sent = await add_warning(int(guild_id), int(uid), reason, int(sess["uid"]))
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"ok": True, "dm_sent": dm_sent})

    async def api_delete_warning(request: web.Request) -> web.Response:
        guild_id, uid = request.match_info["guild_id"], request.match_info["uid"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard" or not uid.isdigit():
            return web.json_response({"error": "bad_request"}, status=400)
        if request.query.get("all") == "1":
            clear_warnings(int(guild_id), int(uid))
            return web.json_response({"ok": True})
        try:
            index = int(request.query["index"])
        except (KeyError, ValueError):
            return web.json_response({"error": "missing_index"}, status=400)
        error = remove_warning(int(guild_id), int(uid), index, request.query.get("ts", ""))
        if error:
            return web.json_response({"error": error}, status=409)
        return web.json_response({"ok": True})

    # ---------------- Social notifications (YouTube / TikTok) ----------------
    _social_last: dict = {}

    def _social_throttled(key, seconds: float) -> bool:
        now = time.time()
        if now - _social_last.get(key, 0) < seconds:
            return True
        _social_last[key] = now
        return False

    def _social_guard(request: web.Request, need_csrf: bool = True):
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return None, err
        if need_csrf and request.headers.get("X-Requested-With") != "vallent-dashboard":
            return None, web.json_response({"error": "bad_request"}, status=400)
        return (int(guild_id), int(sess["uid"])), None

    async def api_get_social(request: web.Request) -> web.Response:
        who, err = _social_guard(request, need_csrf=False)
        if err:
            return err
        gid, uid = who
        return web.json_response(get_social(gid, uid))

    async def api_post_social(request: web.Request) -> web.Response:
        who, err = _social_guard(request)
        if err:
            return err
        gid, uid = who
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        if _social_throttled((gid, "add"), 3):
            return web.json_response({"error": "Wait a few seconds before adding another account."}, status=429)
        error, _view, warning = await add_social(gid, body, uid)
        if error:
            return web.json_response({"error": error}, status=400)
        out = get_social(gid, uid)
        out["warning"] = warning
        return web.json_response(out)

    async def api_patch_social(request: web.Request) -> web.Response:
        who, err = _social_guard(request)
        if err:
            return err
        gid, uid = who
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        patch = {k: body[k] for k in ("enabled", "channel_id", "role_id", "kinds", "message") if k in body}
        error = update_social(gid, request.match_info["sub_id"], patch)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_social(gid, uid))

    async def api_delete_social(request: web.Request) -> web.Response:
        who, err = _social_guard(request)
        if err:
            return err
        gid, uid = who
        delete_social(gid, request.match_info["sub_id"])
        return web.json_response(get_social(gid, uid))

    async def api_post_social_test(request: web.Request) -> web.Response:
        who, err = _social_guard(request)
        if err:
            return err
        gid, uid = who
        if _social_throttled((gid, request.match_info["sub_id"], "test"), 8):
            return web.json_response({"error": "Wait a few seconds before sending another test."}, status=429)
        error = await test_social(gid, request.match_info["sub_id"])
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"ok": True})

    async def api_post_social_check(request: web.Request) -> web.Response:
        who, err = _social_guard(request)
        if err:
            return err
        gid, uid = who
        if _social_throttled((gid, request.match_info["sub_id"], "check"), 8):
            return web.json_response({"error": "Wait a few seconds before checking again."}, status=429)
        error, report = await check_social(gid, request.match_info["sub_id"])
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"report": report})

    # ---------------- Boost notifications ----------------
    _boost_test_last: dict = {}

    async def api_get_boost(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        return web.json_response(get_boost(int(guild_id)))

    async def api_patch_boost(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        _, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        update = {}
        for field in ("title", "emoji", "description"):
            if field in body:
                update[field] = str(body[field])
        if "enabled" in body:
            update["enabled"] = bool(body["enabled"])
        if "channel_id" in body:
            cid = body["channel_id"]
            if cid and not str(cid).isdigit():
                return web.json_response({"error": "invalid_channel"}, status=400)
            update["channel_id"] = str(cid) if cid else None
        error = set_boost(int(guild_id), update)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_boost(int(guild_id)))

    async def api_post_boost_test(request: web.Request) -> web.Response:
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return err
        if request.headers.get("X-Requested-With") != "vallent-dashboard":
            return web.json_response({"error": "bad_request"}, status=400)
        now = time.time()
        if now - _boost_test_last.get(guild_id, 0) < 8:
            return web.json_response({"error": "Wait a few seconds before sending another preview."}, status=429)
        _boost_test_last[guild_id] = now
        error = await send_boost_test(int(guild_id), int(sess["uid"]))
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"ok": True})

    # ---------------- Giveaways ----------------
    _gw_last: dict = {}

    def _gw_guard(request: web.Request, need_csrf: bool = True):
        guild_id = request.match_info["guild_id"]
        sess, err = _require_guild_access(request, guild_id)
        if err:
            return None, err
        if need_csrf and request.headers.get("X-Requested-With") != "vallent-dashboard":
            return None, web.json_response({"error": "bad_request"}, status=400)
        return (int(guild_id), int(sess["uid"])), None

    async def api_get_giveaways(request: web.Request) -> web.Response:
        who, err = _gw_guard(request, need_csrf=False)
        if err:
            return err
        return web.json_response(get_giveaways(who[0]))

    async def api_post_giveaway(request: web.Request) -> web.Response:
        who, err = _gw_guard(request)
        if err:
            return err
        gid, uid = who
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError
        except Exception:
            return web.json_response({"error": "invalid_json"}, status=400)
        now = time.time()
        if now - _gw_last.get((gid, "start"), 0) < 3:
            return web.json_response({"error": "Wait a few seconds before starting another giveaway."}, status=429)
        _gw_last[(gid, "start")] = now
        data = {k: body.get(k) for k in ("prize", "description", "channel_id", "winner_count", "duration_seconds", "required_role_id", "winner_role_id")}
        error, _view = await start_giveaway(gid, uid, data)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_giveaways(gid))

    async def api_post_giveaway_end(request: web.Request) -> web.Response:
        who, err = _gw_guard(request)
        if err:
            return err
        error = await end_giveaway(who[0], request.match_info["message_id"])
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response(get_giveaways(who[0]))

    async def api_post_giveaway_reroll(request: web.Request) -> web.Response:
        who, err = _gw_guard(request)
        if err:
            return err
        gid = who[0]
        try:
            count = int((await request.json()).get("count", 1))
        except Exception:
            return web.json_response({"error": "invalid_request"}, status=400)
        if time.time() - _gw_last.get((gid, "reroll"), 0) < 3:
            return web.json_response({"error": "Wait a few seconds before rerolling again."}, status=429)
        _gw_last[(gid, "reroll")] = time.time()
        error, winners = await reroll_giveaway(gid, request.match_info["message_id"], max(1, min(count, 20)))
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"winners": winners})

    app.router.add_get("/auth/discord/login", handle_login)
    app.router.add_get("/auth/discord/callback", handle_callback)
    app.router.add_get("/auth/discord/logout", handle_logout)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/me/customization", api_get_customization)
    app.router.add_patch("/api/me/rankcolor", api_patch_rankcolor)
    app.router.add_patch("/api/me/rankbg", api_patch_rankbg)
    app.router.add_patch("/api/me/idcardcolor", api_patch_idcardcolor)
    app.router.add_patch("/api/me/idcardbg", api_patch_idcardbg)
    app.router.add_get("/api/payment-methods", api_get_payment_methods)
    app.router.add_get("/api/premium/plans", api_get_premium_plans)
    app.router.add_get("/api/orders", api_get_my_orders)
    app.router.add_get("/api/me/perks", api_get_my_perks)
    app.router.add_get("/api/guilds/{guild_id}/warnings", api_get_warnings)
    app.router.add_get("/api/guilds/{guild_id}/warnings/{uid}", api_get_member_warnings)
    app.router.add_post("/api/guilds/{guild_id}/warnings/{uid}", api_post_warning)
    app.router.add_delete("/api/guilds/{guild_id}/warnings/{uid}", api_delete_warning)
    app.router.add_get("/api/guilds/{guild_id}/members/search", api_search_members)
    app.router.add_get("/api/guilds/{guild_id}/giveaways", api_get_giveaways)
    app.router.add_post("/api/guilds/{guild_id}/giveaways", api_post_giveaway)
    app.router.add_post("/api/guilds/{guild_id}/giveaways/{message_id}/end", api_post_giveaway_end)
    app.router.add_post("/api/guilds/{guild_id}/giveaways/{message_id}/reroll", api_post_giveaway_reroll)
    app.router.add_get("/api/guilds/{guild_id}/boost", api_get_boost)
    app.router.add_patch("/api/guilds/{guild_id}/boost", api_patch_boost)
    app.router.add_post("/api/guilds/{guild_id}/boost/test", api_post_boost_test)
    app.router.add_get("/api/guilds/{guild_id}/social", api_get_social)
    app.router.add_post("/api/guilds/{guild_id}/social", api_post_social)
    app.router.add_patch("/api/guilds/{guild_id}/social/{sub_id}", api_patch_social)
    app.router.add_delete("/api/guilds/{guild_id}/social/{sub_id}", api_delete_social)
    app.router.add_post("/api/guilds/{guild_id}/social/{sub_id}/test", api_post_social_test)
    app.router.add_post("/api/guilds/{guild_id}/social/{sub_id}/check", api_post_social_check)
    app.router.add_get("/api/admin/orders", api_get_admin_orders)
    app.router.add_get("/api/admin/orders/{order_id}/proof", api_get_admin_order_proof)
    app.router.add_post("/api/admin/orders/{order_id}/decision", api_post_admin_order_decision)
    app.router.add_get("/api/payment-methods/qris", api_get_qris_image)
    app.router.add_post("/api/premium/order", api_post_premium_order)
    app.router.add_get("/api/guilds/{guild_id}/overview", api_get_overview)
    app.router.add_get("/api/guilds/{guild_id}/autoresponse", api_get_autoresponse)
    app.router.add_patch("/api/guilds/{guild_id}/autoresponse", api_patch_autoresponse)
    app.router.add_post("/api/guilds/{guild_id}/autoresponse/entries", api_post_autoresponse_entry)
    app.router.add_delete("/api/guilds/{guild_id}/autoresponse/entries", api_delete_autoresponse_entry)
    app.router.add_get("/api/guilds/{guild_id}/automod", api_get_automod)
    app.router.add_post("/api/guilds/{guild_id}/automod", api_post_automod)
    app.router.add_patch("/api/guilds/{guild_id}/automod/{rule_id}", api_patch_automod)
    app.router.add_delete("/api/guilds/{guild_id}/automod/{rule_id}", api_delete_automod)
    app.router.add_get("/api/guilds/{guild_id}/welcome", api_get_welcome)
    app.router.add_patch("/api/guilds/{guild_id}/welcome", api_patch_welcome)
    app.router.add_post("/api/guilds/{guild_id}/welcome/test", api_post_welcome_test)
    app.router.add_get("/api/guilds/{guild_id}/leveling", api_get_leveling)
    app.router.add_patch("/api/guilds/{guild_id}/leveling", api_patch_leveling)
    app.router.add_post("/api/guilds/{guild_id}/leveling/noxp", api_add_leveling_noxp)
    app.router.add_delete("/api/guilds/{guild_id}/leveling/noxp/{role_id}", api_remove_leveling_noxp)
    app.router.add_post("/api/guilds/{guild_id}/leveling/role-reward", api_set_leveling_role_reward)
    app.router.add_delete("/api/guilds/{guild_id}/leveling/role-reward/{level}", api_remove_leveling_role_reward)
    app.router.add_get("/api/guilds/{guild_id}/channels", api_guild_channels)
    app.router.add_get("/api/guilds/{guild_id}/roles", api_guild_roles)
    app.router.add_get("/api/guilds/{guild_id}/categories", api_guild_categories)
    app.router.add_get("/api/guilds/{guild_id}/emojis", api_guild_emojis)
    app.router.add_get("/api/guilds/{guild_id}/tickets", api_get_tickets)
    app.router.add_post("/api/guilds/{guild_id}/tickets", api_post_ticket_panel)
    app.router.add_patch("/api/guilds/{guild_id}/tickets/{panel_id}", api_patch_ticket_panel)
    app.router.add_get("/api/guilds/{guild_id}/components", api_get_components)
    app.router.add_post("/api/guilds/{guild_id}/components", api_post_component)
    app.router.add_patch("/api/guilds/{guild_id}/components/{component_id}", api_patch_component)
    app.router.add_post("/api/guilds/{guild_id}/components/{component_id}/buttons", api_add_component_button)
    app.router.add_delete("/api/guilds/{guild_id}/components/{component_id}/buttons/{index}", api_remove_component_button)
    app.router.add_get("/api/guilds/{guild_id}/antinuke", api_get_antinuke)
    app.router.add_patch("/api/guilds/{guild_id}/antinuke", api_patch_antinuke)
    app.router.add_post("/api/guilds/{guild_id}/antinuke/whitelist", api_add_antinuke_whitelist)
    app.router.add_delete("/api/guilds/{guild_id}/antinuke/whitelist/{user_id}", api_remove_antinuke_whitelist)
    app.router.add_get("/api/guilds/{guild_id}/antispam", api_get_antispam)
    app.router.add_patch("/api/guilds/{guild_id}/antispam", api_patch_antispam)
    app.router.add_post("/api/guilds/{guild_id}/antispam/ignore/{kind}", api_add_antispam_ignore)
    app.router.add_delete("/api/guilds/{guild_id}/antispam/ignore/{kind}/{target_id}", api_remove_antispam_ignore)
    app.router.add_get("/api/guilds/{guild_id}/verification", api_get_verification)
    app.router.add_patch("/api/guilds/{guild_id}/verification", api_patch_verification)
    app.router.add_post("/api/guilds/{guild_id}/verification/panel", api_post_verification_panel)
    app.router.add_get("/dashboard", serve_dashboard_shell)
    app.router.add_get("/dashboard/{guild_id}", serve_dashboard_shell)


# ══════════════════════════════════════════════════════════════════
# FRONTEND — single-page shell, vanilla JS, same brand tokens as the
# marketing site (crimson accent, Bricolage Grotesque + Hanken Grotesk). Kept as one
# inline template so the whole dashboard ships from this one module.
# ══════════════════════════════════════════════════════════════════

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Dashboard — VALLENT EXS</title>
<meta name="theme-color" content="#111013">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Bricolage+Grotesque:opsz,wght@12..96,500;600;700&family=Hanken+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
  /* Vallent EXS dashboard — graphite surfaces, one red accent, green = on.
     Class names and CSS variable names are kept from the previous version
     because the JS below builds markup and inline styles with them. */
  :root{
    color-scheme:dark;
    --void:#111013; --surface:#19181c; --surface-2:#211f25; --surface-3:#2a282f;
    --line:rgba(255,255,255,0.075); --line-2:rgba(255,255,255,0.14); --line-3:rgba(255,255,255,0.24);
    --crimson:#e0364e; --crimson-deep:#4a1019; --crimson-glow:rgba(224,54,78,0.30); --crimson-bright:#ec4a60;
    --gold:#e8ab4f; --gold-deep:#b9822f; --gold-glow:rgba(232,171,79,0.28);
    --ok:#3fb67f; --ok-soft:rgba(63,182,127,0.14);
    --accent:#cf2a43; --accent-soft:rgba(224,54,78,0.13);
    --ink:#f3f1f4; --ink-2:#d2cdd8; --muted:#a8a3ae; --muted-2:#8a8591;
    --radius-lg:12px; --radius-md:10px; --radius-sm:8px;
    --shadow-lg:0 18px 40px -16px rgba(0,0,0,0.65); --shadow-sm:none;
    --bar:56px;
    --font-ui:'Hanken Grotesk',system-ui,-apple-system,'Segoe UI',sans-serif;
    --font-head:'Bricolage Grotesque','Hanken Grotesk',system-ui,sans-serif;
  }
  *{ margin:0; padding:0; box-sizing:border-box; }
  html{ scrollbar-color:var(--surface-3) var(--void); }
  body{ background:var(--void); color:var(--ink); font-family:var(--font-ui); font-size:14.5px; line-height:1.5; min-height:100vh; -webkit-font-smoothing:antialiased; }
  ::selection{ background:var(--accent); color:#fff; }
  ::-webkit-scrollbar{ width:10px; height:10px; }
  ::-webkit-scrollbar-track{ background:var(--void); }
  ::-webkit-scrollbar-thumb{ background:var(--surface-3); border-radius:8px; border:2px solid var(--void); }
  a{ color:inherit; text-decoration:none; }
  [hidden]{ display:none !important; }
  a:focus-visible, button:focus-visible, input:focus-visible, select:focus-visible, textarea:focus-visible{ outline:2px solid var(--crimson); outline-offset:2px; border-radius:6px; }
  h1,h2,.display{ font-family:var(--font-head); font-weight:600; letter-spacing:-0.015em; }
  .mono{ font-family:'JetBrains Mono',monospace; }
  .wrap{ max-width:1280px; margin:0 auto; padding:0 24px; }
  @media (max-width:640px){ .wrap{ padding:0 16px; } }

  /* ---------- Top bar ---------- */
  .topbar{ position:sticky; top:0; z-index:50; height:var(--bar); background:rgba(17,16,19,0.92); backdrop-filter:blur(12px); -webkit-backdrop-filter:blur(12px); border-bottom:1px solid var(--line); }
  .topbar-row{ height:100%; display:flex; align-items:center; gap:14px; padding:0 20px; }
  .brand{ display:flex; align-items:center; gap:10px; font-family:var(--font-head); font-weight:600; font-size:16px; letter-spacing:-0.01em; }
  .hex{ width:32px; height:32px; flex-shrink:0; background:url("https://vallentexs.web.id/assets/logo.png") center/contain no-repeat; }
  .hex span{ display:none; }
  .topbar-sep{ width:1px; height:18px; background:var(--line-2); }
  .topbar-section{ font-size:13.5px; color:var(--muted); }
  .brand-site-link{ margin-left:8px; font-size:13px; color:var(--muted-2); transition:color .15s ease; }
  .brand-site-link:hover{ color:var(--ink); }
  #navRight{ margin-left:auto; }
  @media (max-width:640px){ .brand-site-link, .topbar-sep, .topbar-section{ display:none; } .topbar-row{ padding:0 16px; } }
  .userchip{ display:flex; align-items:center; gap:9px; font-size:13.5px; color:var(--ink-2); }
  .userchip img{ width:26px; height:26px; border-radius:50%; }
  .userchip span{ max-width:150px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .brand, #navRight .btn{ white-space:nowrap; }
  @media (max-width:520px){ .userchip span{ max-width:84px; } }

  /* ---------- Buttons ---------- */
  .btn{ display:inline-flex; align-items:center; justify-content:center; gap:8px; padding:9px 16px; font-family:var(--font-ui); font-weight:600; font-size:13.5px; border-radius:8px; border:1px solid transparent; cursor:pointer; transition:background .15s ease, border-color .15s ease, opacity .15s ease; }
  .btn:disabled{ opacity:0.45; cursor:not-allowed; }
  .btn-sm{ padding:7px 12px; font-size:13px; }
  .btn-block{ width:100%; }
  .btn-primary{ background:var(--accent); color:#fff; }
  .btn-primary:hover:not(:disabled){ background:#e0364e; }
  .btn-ghost{ background:transparent; border-color:var(--line-2); color:var(--ink); }
  .btn-ghost:hover:not(:disabled){ background:var(--surface-2); border-color:var(--line-3); }
  .btn-gold{ background:var(--gold); color:#1d1306; }
  .btn-gold:hover:not(:disabled){ background:#f0b963; }

  main.wrap{ padding-top:32px; padding-bottom:96px; min-height:calc(100vh - var(--bar)); }
  #navRight .btn{ padding:6px 12px; font-size:13px; }
  .loading{ text-align:center; padding:120px 0; color:var(--muted-2); font-size:14px; }
  .login-card{ max-width:400px; margin:80px auto; text-align:center; padding:40px 32px; border:1px solid var(--line); border-radius:var(--radius-lg); background:var(--surface); }
  .login-card .hex{ width:60px; height:60px; margin:0 auto; }
  .login-card h1{ font-size:24px; line-height:1.25; margin:20px 0 10px; }
  .login-card p{ color:var(--muted); font-size:14px; margin-bottom:26px; line-height:1.6; }

  /* ---------- Server picker + page headings ---------- */
  .page-title{ font-size:clamp(26px,3.2vw,34px); line-height:1.15; margin-bottom:8px; }
  .page-sub{ color:var(--muted); font-size:15px; margin-bottom:32px; line-height:1.6; max-width:580px; }
  .panel + .page-title{ margin-top:36px; }
  .guild-grid{ display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:12px; margin-top:8px; }
  .guild-card{ background:var(--surface); border:1px solid var(--line); border-radius:var(--radius-md); padding:16px; cursor:pointer; transition:border-color .15s ease, background .15s ease; display:flex; align-items:center; gap:14px; }
  .guild-card:hover{ border-color:var(--line-3); background:var(--surface-2); }
  .guild-card.disabled{ opacity:0.5; cursor:not-allowed; }
  .guild-card.disabled:hover{ border-color:var(--line); background:var(--surface); }
  .guild-icon{ width:44px; height:44px; border-radius:12px; background:var(--surface-3); flex-shrink:0; object-fit:cover; }
  .guild-name{ font-size:14.5px; font-weight:600; }
  .guild-note{ font-size:12.5px; color:var(--muted-2); margin-top:2px; }
  .status-badge{ display:inline-flex; align-items:center; gap:6px; font-size:12.5px; font-weight:600; padding:3px 10px; border-radius:100px; flex-shrink:0; }
  .status-badge::before{ content:""; width:6px; height:6px; border-radius:50%; background:currentColor; }
  .status-badge.on{ background:var(--ok-soft); color:var(--ok); }
  .status-badge.off{ background:var(--surface-3); color:var(--muted); }
  .back-link{ display:inline-flex; align-items:center; gap:6px; font-size:13.5px; color:var(--muted); margin-bottom:24px; }
  .back-link:hover{ color:var(--ink); }

  /* ---------- App shell: sidebar + content ---------- */
  .app-shell{ display:flex; align-items:flex-start; margin:-32px 0 0; min-height:calc(100vh - var(--bar)); }
  .app-sidebar{ width:260px; flex-shrink:0; position:sticky; top:var(--bar); height:calc(100vh - var(--bar)); overflow-y:auto; border-right:1px solid var(--line); padding:28px 16px 32px 0; margin-right:40px; }
  .sidebar-back{ display:inline-flex; align-items:center; gap:6px; font-size:13.5px; color:var(--muted); margin-bottom:18px; transition:color .15s ease; }
  .sidebar-back:hover{ color:var(--ink); }
  .sidebar-guild-chip{ display:flex; align-items:center; gap:11px; padding:10px; border-radius:10px; background:var(--surface); border:1px solid var(--line); margin-bottom:26px; }
  .sidebar-guild-chip img{ width:32px; height:32px; border-radius:9px; flex-shrink:0; object-fit:cover; }
  .sidebar-guild-chip .no-icon{ width:32px; height:32px; border-radius:9px; background:var(--surface-3); flex-shrink:0; }
  .sidebar-guild-chip .name{ font-size:14px; font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .sidebar-label{ font-size:12.5px; color:var(--muted-2); font-weight:600; margin-bottom:8px; padding:0 10px; }
  .sidebar-nav{ display:flex; flex-direction:column; gap:2px; }
  .sidebar-item{ display:flex; align-items:center; gap:11px; padding:9px 10px; border-radius:8px; border:none; background:transparent; color:var(--muted); font-family:var(--font-ui); font-size:14px; font-weight:500; cursor:pointer; text-align:left; width:100%; transition:background .15s ease, color .15s ease; }
  .sidebar-item:hover{ background:var(--surface); color:var(--ink); }
  .sidebar-item.active{ background:var(--accent-soft); color:var(--ink); }
  .sidebar-item svg{ width:17px; height:17px; flex-shrink:0; stroke:currentColor; }
  .sidebar-item.active svg{ stroke:var(--crimson); }
  .sidebar-item-label{ flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .sidebar-dot{ width:7px; height:7px; border-radius:50%; flex-shrink:0; }
  .sidebar-dot.on{ background:var(--ok); }
  .sidebar-dot.off{ background:var(--surface-3); box-shadow:inset 0 0 0 1px var(--line-3); }
  .sidebar-dot.neutral{ background:var(--gold); }
  .sidebar-item.disabled{ opacity:0.45; cursor:not-allowed; }
  .sidebar-item.disabled:hover{ background:transparent; color:var(--muted); }
  .sidebar-divider{ height:1px; background:var(--line); margin:16px 10px; }
  .sidebar-soon{ font-size:11.5px; color:var(--muted-2); background:var(--surface-3); padding:1px 8px; border-radius:100px; flex-shrink:0; }
  @media (max-width:900px){
    .app-shell{ flex-direction:column; margin-top:-20px; }
    .app-sidebar{ width:100%; position:relative; top:0; height:auto; border-right:none; border-bottom:1px solid var(--line); padding:16px 0; margin-right:0; }
    .app-sidebar .sidebar-label, .app-sidebar .sidebar-nav, .sidebar-divider{ display:none; }
    .sidebar-back{ margin-bottom:12px; }
    .sidebar-guild-chip{ margin-bottom:0; }
  }

  .app-content{ flex:1; min-width:0; padding:36px 0 0; max-width:880px; }
  @media (max-width:900px){ .app-content{ padding:24px 0 0; max-width:none; } }
  .content-panel{ display:none; }
  .content-panel.active{ display:block; animation:panelIn .16s ease; }
  @keyframes panelIn{ from{ opacity:0; } to{ opacity:1; } }
  @media (prefers-reduced-motion:reduce){ .content-panel.active{ animation:none; } * { transition:none !important; } }
  .panel-page-head{ display:flex; align-items:center; gap:14px; margin-bottom:28px; padding-bottom:24px; border-bottom:1px solid var(--line); }
  .panel-page-icon{ width:42px; height:42px; border-radius:10px; background:var(--surface-2); border:1px solid var(--line); display:flex; align-items:center; justify-content:center; flex-shrink:0; }
  .panel-page-icon svg{ width:20px; height:20px; }
  .panel-page-head h1{ font-size:24px; line-height:1.2; margin-bottom:2px; }
  .panel-page-head p{ font-size:14px; color:var(--muted); }
  .panel-page-head .status-badge{ margin-left:auto; }
  svg[stroke="#a80f2c"]{ stroke:var(--crimson); }
  svg[stroke="#f5a623"]{ stroke:var(--gold); }
  svg[stroke="#a3908d"]{ stroke:var(--muted); }

  /* ---------- Panels + form controls ---------- */
  .panel{ background:var(--surface); border:1px solid var(--line); border-radius:var(--radius-lg); padding:24px; margin-bottom:16px; }
  .panel-head{ display:flex; align-items:center; justify-content:space-between; margin-bottom:18px; }
  .panel-head h2{ font-size:17px; }
  .field{ margin-bottom:18px; }
  .field label{ display:block; font-size:13.5px; font-weight:600; color:var(--ink-2); margin-bottom:7px; }
  .field select, .field input[type=number], .field input[type=text], .field input[type=url], .field textarea{
    width:100%; background:var(--void); border:1px solid var(--line-2); border-radius:8px; padding:9px 12px;
    color:var(--ink); font-family:var(--font-ui); font-size:14.5px; outline:none; transition:border-color .15s ease, box-shadow .15s ease;
  }
  .field textarea{ resize:vertical; min-height:72px; line-height:1.5; }
  .field select:focus, .field input:focus, .field textarea:focus{ border-color:var(--crimson); box-shadow:0 0 0 3px var(--accent-soft); }
  .field input:disabled, .field select:disabled{ opacity:0.5; cursor:not-allowed; }
  .field-row{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }
  @media (max-width:520px){ .field-row{ grid-template-columns:1fr; } }
  .toggle{ position:relative; display:inline-block; width:44px; height:24px; flex-shrink:0; }
  .toggle input{ opacity:0; width:0; height:0; }
  .toggle-slider{ position:absolute; inset:0; background:var(--surface-3); border:1px solid var(--line-2); border-radius:100px; cursor:pointer; transition:background .15s ease, border-color .15s ease; }
  .toggle-slider::before{ content:""; position:absolute; width:16px; height:16px; left:3px; top:3px; background:var(--muted); border-radius:50%; transition:transform .15s ease, background .15s ease; }
  .toggle input:checked + .toggle-slider{ background:var(--ok); border-color:var(--ok); }
  .toggle input:checked + .toggle-slider::before{ transform:translateX(20px); background:#fff; }
  .toggle input:focus-visible + .toggle-slider{ outline:2px solid var(--crimson); outline-offset:2px; }
  .save-row{ display:flex; align-items:center; gap:14px; margin-top:22px; padding-top:20px; border-top:1px solid var(--line); }
  .save-status{ font-size:13.5px; color:var(--muted-2); }
  .save-status.ok{ color:var(--ok); }
  .save-status.err{ color:var(--crimson); }
  .soon-note{ font-size:13px; color:var(--muted-2); margin-top:6px; }

  /* ---------- Emoji picker ---------- */
  .emoji-field{ display:flex; gap:8px; }
  .emoji-field input{ flex:1; }
  .emoji-pick-btn{ width:42px; height:42px; flex-shrink:0; border-radius:8px; border:1px solid var(--line-2); background:var(--void); cursor:pointer; font-size:18px; display:flex; align-items:center; justify-content:center; transition:border-color .15s ease; }
  .emoji-pick-btn:hover{ border-color:var(--line-3); }
  .emoji-pick-btn img{ width:20px; height:20px; }
  .emoji-popover{ position:fixed; z-index:300; width:290px; max-height:340px; overflow-y:auto; background:var(--surface-2); border:1px solid var(--line-2); border-radius:10px; box-shadow:var(--shadow-lg); padding:14px; display:none; }
  .emoji-popover.open{ display:block; }
  .emoji-popover h6{ font-size:12.5px; color:var(--muted); font-weight:600; margin:12px 0 8px; }
  .emoji-popover h6:first-child{ margin-top:0; }
  .emoji-grid{ display:grid; grid-template-columns:repeat(7,1fr); gap:3px; }
  .emoji-grid button{ background:transparent; border:none; border-radius:6px; padding:6px 0; cursor:pointer; font-size:18px; display:flex; align-items:center; justify-content:center; transition:background .12s ease; }
  .emoji-grid button:hover{ background:var(--surface-3); }
  .emoji-grid img{ width:20px; height:20px; }
  .emoji-clear-btn{ font-size:12.5px; color:var(--muted-2); background:transparent; border:none; cursor:pointer; padding:2px 0; }
  .emoji-clear-btn:hover{ color:var(--ink); }
  .emoji-popover-empty{ font-size:12.5px; color:var(--muted-2); line-height:1.5; }

  /* ---------- My Rank Card / customization ---------- */
  .premium-banner{ display:flex; align-items:center; gap:14px; padding:14px 16px; border-radius:10px; margin-bottom:22px; background:rgba(232,171,79,0.08); border:1px solid rgba(232,171,79,0.28); }
  .premium-banner.is-off{ background:var(--surface-2); border-color:var(--line); }
  .premium-banner .pb-icon{ width:34px; height:34px; border-radius:9px; flex-shrink:0; display:flex; align-items:center; justify-content:center; background:rgba(232,171,79,0.15); }
  .premium-banner.is-off .pb-icon{ background:var(--surface-3); }
  .premium-banner .pb-icon svg{ width:17px; height:17px; }
  .premium-banner .pb-text{ font-size:13.5px; color:var(--muted); line-height:1.5; }
  .premium-banner .pb-text b{ color:var(--gold); }
  .premium-banner.is-off .pb-text b{ color:var(--ink); }
  .custom-subhead{ font-size:15.5px; font-weight:600; margin:28px 0 4px; display:flex; align-items:center; gap:8px; }
  .custom-subhead:first-of-type{ margin-top:6px; }
  .custom-subnote{ font-size:13.5px; color:var(--muted-2); margin-bottom:16px; }
  .color-stops{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:14px; }
  .color-stop{ display:flex; align-items:center; gap:8px; background:var(--void); border:1px solid var(--line-2); border-radius:8px; padding:6px 10px 6px 6px; }
  .color-stop input[type=color]{ width:28px; height:28px; border:none; border-radius:6px; overflow:hidden; padding:0; background:none; cursor:pointer; }
  .color-stop input[type=color]::-webkit-color-swatch-wrapper{ padding:0; }
  .color-stop input[type=color]::-webkit-color-swatch{ border:1px solid var(--line-2); border-radius:6px; }
  .color-stop input[type=text]{ width:84px; background:transparent; border:none; color:var(--ink); font-family:'JetBrains Mono',monospace; font-size:13px; padding:0; outline:none; box-shadow:none; }
  .color-stop .stop-remove{ background:transparent; border:none; color:var(--muted-2); cursor:pointer; font-size:16px; line-height:1; padding:0 2px; }
  .color-stop .stop-remove:hover{ color:var(--crimson); }
  .add-stop-btn{ background:transparent; border:1px dashed var(--line-3); color:var(--muted); border-radius:8px; padding:8px 14px; font-size:13px; cursor:pointer; }
  .add-stop-btn:hover{ color:var(--ink); border-color:var(--muted); }
  .add-stop-btn:disabled{ opacity:0.35; cursor:not-allowed; }
  .mini-id-card{ width:100%; max-width:420px; aspect-ratio:934/300; position:relative; border-radius:12px; background:linear-gradient(160deg,#1a1114 0%,#2d0d14 60%,#1a1114 100%); border:1px solid rgba(232,171,79,0.24); overflow:hidden; margin-bottom:18px; transition:background-image .3s ease; }
  .mini-id-card::before{ content:"VX"; position:absolute; right:-6%; top:-22%; font-family:var(--font-head); font-weight:700; font-size:150px; color:rgba(255,255,255,0.035); line-height:1; pointer-events:none; }
  .mc-corner{ position:absolute; width:16px; height:16px; border:2px solid var(--gold); opacity:0.85; }
  .mc-corner.tl{ top:8px; left:8px; border-right:none; border-bottom:none; }
  .mc-corner.br{ bottom:8px; right:8px; border-left:none; border-top:none; }
  .mc-body{ position:absolute; inset:0; display:flex; align-items:center; padding:7% 8%; gap:5%; }
  .mc-avatar{ flex-shrink:0; width:24%; aspect-ratio:1; clip-path:polygon(50% 0%,100% 25%,100% 75%,50% 100%,0% 75%,0% 25%); background:linear-gradient(145deg,var(--gold),var(--crimson)) border-box; padding:3px; display:flex; align-items:center; justify-content:center; }
  .mc-avatar img{ width:100%; height:100%; object-fit:cover; clip-path:polygon(50% 0%,100% 25%,100% 75%,50% 100%,0% 75%,0% 25%); background:var(--surface-2); }
  .mc-info{ flex:1; min-width:0; }
  .mc-name{ font-family:var(--font-head); font-weight:700; font-size:clamp(13px,3vw,21px); color:#fff; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .mc-tag{ display:inline-flex; align-items:center; gap:6px; font-size:clamp(7px,1.3vw,10px); color:var(--gold); letter-spacing:0.08em; font-weight:600; margin:4px 0 8px; }
  .mc-dot{ width:5px; height:5px; background:var(--gold); clip-path:polygon(50% 0%,100% 25%,100% 75%,50% 100%,0% 75%,0% 25%); flex-shrink:0; }
  .mc-bar{ display:flex; gap:2px; }
  .mc-bar i{ flex:1; height:7px; background:rgba(255,255,255,0.08); border-radius:1px; }
  .mc-bar i.on{ background:linear-gradient(90deg,var(--crimson),var(--gold)); }
  .mc-sub{ font-size:clamp(6px,1.1vw,9px); color:var(--muted); margin-top:7px; letter-spacing:0.04em; }
  .bg-preview{ width:100%; aspect-ratio:934/300; border-radius:10px; border:1px solid var(--line); background:var(--surface-2) center/cover no-repeat; margin-bottom:14px; display:flex; align-items:center; justify-content:center; color:var(--muted-2); font-size:13px; overflow:hidden; }
  .custom-divider{ height:1px; background:var(--line); margin:30px 0 6px; }

  /* ---------- Ticket system: tabs + live preview ---------- */
  .tix-tabs{ display:flex; gap:2px; flex-wrap:wrap; margin-bottom:24px; border-bottom:1px solid var(--line); }
  .tix-tab{ background:transparent; border:none; border-bottom:2px solid transparent; margin-bottom:-1px; color:var(--muted); font-family:var(--font-ui); font-size:14px; font-weight:600; padding:10px 14px; cursor:pointer; display:flex; align-items:center; gap:8px; transition:color .15s ease, border-color .15s ease; white-space:nowrap; }
  .tix-tab:hover{ color:var(--ink); }
  .tix-tab.active{ color:var(--ink); border-bottom-color:var(--crimson); }
  .tix-tab-new{ color:var(--crimson-bright); }
  .tix-tab-new.active{ border-bottom-color:var(--crimson); }
  .tix-dot{ width:7px; height:7px; border-radius:50%; flex-shrink:0; }
  .tix-dot.on{ background:var(--ok); }
  .tix-dot.off{ background:var(--surface-3); box-shadow:inset 0 0 0 1px var(--line-3); }
  .tix-pane{ display:none; }
  .tix-pane.active{ display:block; }
  .tix-layout{ display:grid; grid-template-columns:260px 1fr; gap:28px; align-items:start; }
  @media (max-width:760px){ .tix-layout{ grid-template-columns:1fr; } }
  .tix-preview{ position:sticky; top:calc(var(--bar) + 20px); border-radius:10px; overflow:hidden; background:var(--surface-2); border:1px solid var(--line); }
  .tix-preview-banner{ height:76px; background:linear-gradient(120deg,var(--crimson-deep),var(--accent)); background-size:cover; background-position:center; }
  .tix-preview-body{ padding:16px; border-left:3px solid #8B0000; }
  .tix-preview-head{ display:flex; align-items:center; gap:10px; margin-bottom:8px; }
  .tix-preview-thumb{ width:32px; height:32px; border-radius:7px; object-fit:cover; flex-shrink:0; background:var(--surface-3); }
  .tix-preview-title{ font-size:14px; font-weight:700; line-height:1.3; }
  .tix-preview-desc{ font-size:12.5px; color:var(--muted); line-height:1.55; margin-bottom:14px; white-space:pre-wrap; word-break:break-word; }
  .tix-preview-btn{ display:inline-flex; align-items:center; gap:6px; padding:8px 14px; border-radius:5px; font-size:13px; font-weight:600; color:#fff; }
  .tix-preview-caption{ font-size:12px; color:var(--muted-2); text-align:center; padding:8px 0 2px; }

  /* ---------- Checkout ---------- */
  .checkout-panel{ max-width:560px; }
  .order-summary{ border:1px solid var(--line); border-radius:10px; overflow:hidden; margin-bottom:24px; }
  .order-row{ display:flex; align-items:center; justify-content:space-between; padding:12px 16px; font-size:14px; border-bottom:1px solid var(--line); background:var(--surface-2); }
  .order-row:last-child{ border-bottom:none; }
  .order-row span{ color:var(--muted); }
  .order-row b{ display:flex; align-items:center; gap:8px; font-weight:600; }
  .order-avatar{ width:22px; height:22px; border-radius:50%; }
  .order-total{ background:rgba(232,171,79,0.07); }
  .order-total b{ color:var(--gold); font-size:16px; }
  .pay-loading{ color:var(--muted-2); font-size:13px; }
  .pay-fallback{ font-size:13.5px; color:var(--muted); line-height:1.6; padding:14px 16px; border:1px dashed var(--line-3); border-radius:8px; }
  .pay-method{ background:var(--surface-2); border:1px solid var(--line); border-radius:8px; padding:14px 16px; margin-bottom:10px; }
  .pay-method-name{ font-weight:600; font-size:14px; margin-bottom:6px; }
  .pay-method-info{ font-size:13px; color:var(--muted); line-height:1.5; }
  .checkout-status{ font-size:13.5px; margin-top:10px; color:var(--muted-2); }
  .checkout-status.err{ color:#f0788a; }
  .order-done{ text-align:center; padding:20px 0; }
  .order-done-icon{ width:52px; height:52px; border-radius:50%; background:var(--ok-soft); color:var(--ok); font-size:24px; display:flex; align-items:center; justify-content:center; margin:0 auto 16px; }
  .order-done p{ color:var(--muted); font-size:14px; line-height:1.6; margin-top:8px; }

  /* ---------- Verification ---------- */
  .vf-layout{ display:grid; grid-template-columns:minmax(0,1fr) 300px; gap:28px; align-items:start; }
  @media (max-width:900px){ .vf-layout{ grid-template-columns:1fr; } }
  .vf-side{ position:sticky; top:calc(var(--bar) + 20px); display:flex; flex-direction:column; gap:22px; }
  @media (max-width:900px){ .vf-side{ position:static; } }
  .vf-stats{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px; margin-bottom:24px; }
  @media (max-width:520px){ .vf-stats{ grid-template-columns:1fr; } }
  .vf-stat{ background:var(--surface-2); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
  .vf-stat-label{ font-size:13px; color:var(--muted); margin-bottom:4px; }
  .vf-stat-value{ font-family:var(--font-head); font-size:22px; font-weight:600; }
  .vf-stat-value.on{ color:var(--ok); }
  .vf-stat-value.off{ color:var(--muted); }
  .vf-section-title{ font-size:15.5px; font-weight:600; margin:2px 0 12px; }
  .vf-checks{ display:flex; flex-direction:column; gap:8px; margin-bottom:26px; }
  .vf-check{ display:flex; gap:12px; align-items:flex-start; background:var(--surface-2); border:1px solid var(--line); border-radius:10px; padding:11px 14px; }
  .vf-check-icon{ width:20px; height:20px; border-radius:50%; flex-shrink:0; display:flex; align-items:center; justify-content:center; font-size:11px; font-weight:800; margin-top:1px; }
  .vf-check.ok .vf-check-icon{ background:var(--ok-soft); color:var(--ok); }
  .vf-check.warn .vf-check-icon{ background:rgba(232,171,79,0.16); color:var(--gold); }
  .vf-check.error .vf-check-icon{ background:var(--accent-soft); color:var(--crimson-bright); }
  .vf-check.info .vf-check-icon{ background:var(--surface-3); color:var(--muted); }
  .vf-check-title{ font-size:14px; font-weight:600; word-break:break-word; }
  .vf-check-detail{ font-size:13px; color:var(--muted); margin-top:2px; line-height:1.45; word-break:break-word; }
  .vf-counter{ font-size:12.5px; color:var(--muted-2); display:flex; justify-content:space-between; align-items:center; margin-top:6px; }
  .vf-link-btn{ background:transparent; border:none; color:var(--crimson-bright); font-size:12.5px; cursor:pointer; padding:0; font-family:var(--font-ui); }
  .vf-link-btn:hover{ text-decoration:underline; }
  .vf-actions{ display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-top:24px; }
  .vf-actions .btn:disabled{ opacity:0.55; cursor:not-allowed; }
  .vf-tip{ font-size:13px; color:var(--muted); line-height:1.65; background:rgba(232,171,79,0.06); border:1px solid rgba(232,171,79,0.22); border-radius:10px; padding:14px 16px; margin-top:24px; }
  .vf-tip b{ color:var(--gold); }
  .vf-embed{ background:var(--surface-2); border:1px solid var(--line); border-left:4px solid #8B0000; border-radius:8px; padding:14px 16px; }
  .vf-embed-title{ font-size:14px; font-weight:700; margin-bottom:8px; display:flex; align-items:center; gap:7px; word-break:break-word; }
  .vf-embed-title img{ width:18px; height:18px; flex-shrink:0; }
  .vf-embed-desc{ font-size:13px; color:var(--muted); line-height:1.55; word-break:break-word; }
  .vf-embed-desc b{ color:var(--ink); }
  .vf-embed-btn{ display:inline-flex; align-items:center; margin-top:12px; padding:7px 18px; border-radius:5px; font-size:13px; font-weight:600; background:#4e5058; color:#fff; }
  .vf-embed-fields{ display:grid; grid-template-columns:1fr 1fr; gap:10px 14px; margin-top:10px; }
  .vf-embed-field.wide{ grid-column:1 / -1; }
  .vf-embed-field-name{ font-size:12px; font-weight:700; color:var(--ink); margin-bottom:2px; }
  .vf-embed-field-value{ font-size:12.5px; color:var(--muted); word-break:break-word; }
  .vf-caption{ font-size:12px; color:var(--muted-2); text-align:center; margin-top:8px; }

  /* ---------- Quick system switcher (phones / tablets) ---------- */
  .sys-bar, .sys-sheet{ display:none; }
  @media (max-width:900px){
    .sys-bar{ display:flex; align-self:stretch; align-items:center; gap:4px; position:sticky; top:calc(var(--bar) + 8px); z-index:40; margin:12px 0 0; padding:4px; background:rgba(25,24,28,0.96); -webkit-backdrop-filter:blur(12px); backdrop-filter:blur(12px); border:1px solid var(--line-2); border-radius:12px; }
    .sys-sheet{ display:block; position:fixed; inset:0; z-index:45; }
    .sys-sheet[hidden]{ display:none; }
    .sys-sheet-backdrop{ position:absolute; inset:0; background:rgba(5,5,6,0.6); }
    .sys-sheet-list{ position:absolute; left:16px; right:16px; display:grid; grid-template-columns:1fr 1fr; gap:6px; padding:10px; overflow-y:auto; overscroll-behavior:contain; background:var(--surface); border:1px solid var(--line-2); border-radius:12px; box-shadow:var(--shadow-lg); }
  }
  @media (max-width:360px){ .sys-sheet-list{ grid-template-columns:1fr; } }
  .sys-bar-main{ flex:1; min-width:0; display:flex; align-items:center; gap:10px; height:42px; padding:0 12px; border:none; border-radius:9px; background:var(--surface-2); color:var(--ink); font-family:var(--font-ui); font-size:14.5px; font-weight:600; cursor:pointer; }
  .sys-bar-icon{ display:flex; flex-shrink:0; }
  .sys-bar-icon svg{ width:17px; height:17px; display:block; }
  .sys-bar-label{ flex:1; min-width:0; text-align:left; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .sys-bar-chev{ color:var(--muted-2); font-size:12px; flex-shrink:0; }
  .sys-bar-arrow{ width:42px; height:42px; flex-shrink:0; border:none; border-radius:9px; background:transparent; color:var(--muted); font-size:24px; line-height:1; cursor:pointer; }
  .sys-bar-arrow:active{ background:var(--surface-2); color:var(--ink); }
  .sys-item{ display:flex; align-items:center; gap:10px; padding:12px; min-height:48px; border-radius:10px; border:1px solid var(--line); background:var(--surface-2); color:var(--muted); font-family:var(--font-ui); font-size:14px; font-weight:500; cursor:pointer; text-align:left; }
  .sys-item svg{ width:16px; height:16px; flex-shrink:0; stroke:currentColor; }
  .sys-item-label{ flex:1; min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .sys-item.active{ color:var(--ink); background:var(--accent-soft); border-color:rgba(224,54,78,0.45); }
  .sys-item.disabled{ opacity:0.4; cursor:not-allowed; }
  /* Inline-styled controls inside the JS templates (they hard-code the old font and a 6px radius) */
  select[style*="Outfit"], input[style*="Outfit"], textarea[style*="Outfit"]{ font-family:var(--font-ui) !important; background:var(--void) !important; border-color:var(--line-2) !important; border-radius:8px !important; font-size:14.5px !important; }
  /* ---------- Checkout steps ---------- */
  .co-step{ margin-top:24px; padding-top:22px; border-top:1px solid var(--line); }
  .co-step-head{ display:flex; gap:14px; align-items:flex-start; margin-bottom:16px; }
  .co-step-num{ width:26px; height:26px; border-radius:50%; background:var(--accent-soft); color:var(--crimson-bright); font-weight:700; font-size:13px; display:flex; align-items:center; justify-content:center; flex-shrink:0; margin-top:1px; }
  .co-step-head h2{ font-size:16px; margin-bottom:2px; }
  .co-step-head p{ font-size:13.5px; color:var(--muted); line-height:1.5; }
  .co-kv{ display:flex; align-items:center; gap:10px; padding:8px 0; border-top:1px solid var(--line); font-size:14px; }
  .co-kv-label{ width:118px; flex-shrink:0; font-size:13px; color:var(--muted); }
  .co-kv-value{ flex:1; min-width:0; overflow-wrap:anywhere; font-weight:600; }
  @media (max-width:520px){ .co-kv{ flex-wrap:wrap; row-gap:2px; } .co-kv-label{ width:100%; } }
  .co-copy{ background:transparent; border:1px solid var(--line-2); color:var(--ink-2); border-radius:6px; font-family:var(--font-ui); font-size:12.5px; font-weight:600; padding:4px 10px; cursor:pointer; }
  .co-copy:hover{ background:var(--surface-3); }
  .qris-open{ display:block; background:#fff; border:none; border-radius:10px; padding:10px; cursor:zoom-in; margin:6px 0 12px; }
  .pay-qris-img{ display:block; width:220px; max-width:100%; height:auto; }
  .qris-actions{ display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
  .qris-actions .pay-method-info{ flex:1; min-width:180px; }
  .proof-drop{ width:100%; display:flex; flex-direction:column; align-items:center; gap:4px; padding:26px 16px; background:var(--void); border:1px dashed var(--line-3); border-radius:10px; color:var(--ink); cursor:pointer; font-family:var(--font-ui); transition:border-color .15s ease, background .15s ease; }
  .proof-drop:hover{ border-color:var(--crimson); background:var(--accent-soft); }
  .proof-drop-title{ font-weight:600; font-size:14.5px; }
  .proof-drop-sub{ font-size:13px; color:var(--muted-2); }
  .proof-drop[hidden], .proof-preview[hidden]{ display:none; }
  .proof-preview{ display:flex; gap:14px; align-items:center; background:var(--void); border:1px solid var(--line-2); border-radius:10px; padding:10px; }
  .proof-preview img{ width:72px; height:72px; object-fit:cover; border-radius:8px; flex-shrink:0; background:var(--surface-3); }
  .proof-meta{ min-width:0; display:flex; flex-direction:column; gap:4px; align-items:flex-start; }
  .proof-name{ max-width:100%; font-size:13.5px; color:var(--ink-2); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .lightbox{ position:fixed; inset:0; z-index:400; background:rgba(5,5,6,0.88); display:flex; align-items:center; justify-content:center; padding:20px; cursor:zoom-out; }
  .lightbox img{ max-width:min(92vw,560px); max-height:90vh; background:#fff; padding:14px; border-radius:12px; }
  .order-done h2{ font-size:20px; }
  .co-next{ text-align:left; margin:18px auto 0; max-width:380px; padding-left:18px; color:var(--muted); font-size:14px; line-height:1.6; }
  .co-next li + li{ margin-top:6px; }
  .co-done-actions{ display:flex; gap:10px; justify-content:center; flex-wrap:wrap; margin-top:22px; }
  /* ---------- Overview ---------- */
  .ov-stats{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:16px; }
  .ov-stat{ background:var(--surface); border:1px solid var(--line); border-radius:12px; padding:16px 18px; }
  .ov-stat-label{ font-size:13px; color:var(--muted); margin-bottom:4px; }
  .ov-stat-value{ font-family:var(--font-head); font-size:26px; font-weight:600; line-height:1.15; }
  .ov-of{ font-size:16px; font-weight:500; color:var(--muted-2); }
  .ov-systems{ display:grid; grid-template-columns:repeat(auto-fill,minmax(230px,1fr)); gap:10px; }
  .ov-system{ text-align:left; background:var(--surface-2); border:1px solid var(--line); border-radius:10px; padding:14px 16px; cursor:pointer; color:var(--ink); font-family:var(--font-ui); transition:border-color .15s ease, background .15s ease; }
  .ov-system:hover{ border-color:var(--line-3); background:var(--surface-3); }
  .ov-system-top{ display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:4px; }
  .ov-system-name{ font-weight:600; font-size:14.5px; }
  .ov-system-desc{ font-size:13px; color:var(--muted); line-height:1.45; }
  @media (max-width:760px){ .ov-stats{ grid-template-columns:repeat(2,1fr); } .ov-stat-value{ font-size:22px; } }
  @media (max-width:380px){ .ov-systems{ grid-template-columns:1fr; } }

  /* ---------- Lists, inline forms (Auto-Response, AutoMod, Welcome) ---------- */
  .toggle-row{ display:flex; align-items:center; justify-content:space-between; gap:16px; padding:2px 0 18px; }
  .toggle-row-title{ font-size:14.5px; font-weight:600; }
  .list-head{ display:flex; align-items:baseline; justify-content:space-between; gap:12px; margin:10px 0 12px; padding-top:20px; border-top:1px solid var(--line); }
  .list-head h3, .inline-form h3{ font-size:16px; }
  #amNotice:empty + .list-head{ border-top:none; padding-top:0; margin-top:0; }
  .row-list{ border:1px solid var(--line); border-radius:10px; overflow:hidden; margin-bottom:26px; }
  .row-item{ display:flex; align-items:center; gap:14px; padding:13px 14px; background:var(--surface-2); border-bottom:1px solid var(--line); }
  .row-item:last-child{ border-bottom:none; }
  .row-main{ flex:1; min-width:0; }
  .row-title{ display:flex; align-items:center; flex-wrap:wrap; gap:8px; font-weight:600; font-size:14.5px; overflow-wrap:anywhere; }
  .row-meta{ display:flex; flex-wrap:wrap; gap:6px; margin-top:6px; }
  .row-sub{ margin-top:4px; font-size:13.5px; color:var(--muted); overflow-wrap:anywhere; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }
  .row-actions{ display:flex; align-items:center; gap:10px; flex-shrink:0; }
  .row-empty{ padding:22px 16px; text-align:center; font-size:14px; color:var(--muted-2); background:var(--surface-2); }
  .tag-chip{ display:inline-block; font-size:12px; font-weight:600; padding:2px 8px; border-radius:6px; background:var(--surface-3); color:var(--ink-2); white-space:nowrap; }
  .tag-chip-accent{ background:var(--accent-soft); color:var(--crimson-bright); }
  .btn-danger{ background:var(--accent); border-color:var(--accent); color:#fff; }
  .btn-danger:hover:not(:disabled){ background:var(--crimson); border-color:var(--crimson); }
  .inline-form{ padding-top:22px; border-top:1px solid var(--line); }
  .inline-form h3{ margin-bottom:16px; }
  .field label.check-row{ display:flex; align-items:center; gap:10px; font-weight:500; color:var(--ink-2); margin-bottom:0; cursor:pointer; }
  .check-row input{ width:18px; height:18px; accent-color:var(--accent); }
  .note-warn{ margin-bottom:18px; padding:12px 14px; font-size:13.5px; line-height:1.5; color:var(--muted); background:rgba(232,171,79,0.08); border:1px solid rgba(232,171,79,0.28); border-radius:10px; }
  .note-warn b{ color:var(--gold); }
  @media (max-width:620px){
    .row-item{ flex-wrap:wrap; }
    .row-actions{ width:100%; justify-content:space-between; }
    .toggle-row{ align-items:flex-start; }
    .list-head{ flex-direction:column; align-items:flex-start; gap:2px; }
  }

  /* ---------- Welcome & Goodbye ---------- */
  .wc-layout{ display:grid; grid-template-columns:minmax(0,1fr) 300px; gap:28px; align-items:start; }
  .wc-pane[hidden], .wcEmbedOpts[hidden], .wc-embed[hidden], .wc-text[hidden]{ display:none; }
  .wc-preview-wrap{ position:sticky; top:calc(var(--bar) + 20px); }
  .wc-preview-label{ font-size:13px; font-weight:600; color:var(--muted-2); margin-bottom:8px; }
  .wc-preview{ background:#313338; border:1px solid var(--line); border-radius:10px; padding:16px; }
  .wc-msg{ display:flex; gap:12px; }
  .wc-avatar{ width:38px; height:38px; border-radius:50%; background:var(--accent); flex-shrink:0; }
  .wc-msg-body{ min-width:0; flex:1; }
  .wc-msg-head{ display:flex; align-items:center; gap:6px; font-size:14.5px; margin-bottom:3px; }
  .wc-app{ font-size:10px; font-weight:700; background:#5865f2; color:#fff; padding:1px 5px; border-radius:4px; }
  .wc-text{ font-size:14.5px; color:#dbdee1; line-height:1.45; overflow-wrap:anywhere; white-space:pre-wrap; }
  .wc-embed{ display:flex; gap:12px; margin-top:4px; padding:10px 12px; background:#2b2d31; border-left:4px solid var(--accent); border-radius:4px; }
  .wc-embed-main{ min-width:0; flex:1; }
  .wc-embed-title{ font-weight:700; font-size:14.5px; margin-bottom:4px; overflow-wrap:anywhere; }
  .wc-embed-desc{ font-size:13.5px; color:#dbdee1; line-height:1.45; overflow-wrap:anywhere; white-space:pre-wrap; }
  .wc-embed-thumb{ width:56px; height:56px; border-radius:6px; background:#4e5058; flex-shrink:0; }
  .color-line{ display:flex; align-items:center; gap:10px; height:42px; }
  .color-line input[type=color]{ width:42px; height:42px; padding:0; border:1px solid var(--line-2); border-radius:8px; background:var(--void); cursor:pointer; }
  .color-line .mono{ font-size:13.5px; color:var(--muted); }
  @media (max-width:900px){
    .wc-layout{ grid-template-columns:1fr; gap:20px; }
    .wc-preview-wrap{ position:static; order:-1; }
  }
  /* ---------- Orders ---------- */
  .nav-link{ font-size:14px; color:var(--muted); padding:6px 10px; border-radius:8px; transition:color .15s ease, background .15s ease; }
  .nav-link:hover{ color:var(--ink); background:var(--surface); }
  @media (max-width:760px){ .nav-link{ display:none; } }
  .quick-links{ display:flex; gap:8px; flex-wrap:wrap; margin:-18px 0 26px; }
  .orders-wrap{ max-width:860px; margin:0 auto; }
  .oc{ display:grid; grid-template-columns:minmax(0,1fr) auto; gap:18px; padding:18px; margin-bottom:12px; background:var(--surface); border:1px solid var(--line); border-radius:12px; }
  .oc.oc-single{ grid-template-columns:1fr; }
  .oc-top{ display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; }
  .oc-title{ font-weight:600; font-size:16px; overflow-wrap:anywhere; }
  .oc-meta{ display:flex; flex-wrap:wrap; gap:4px 14px; margin-top:4px; font-size:13.5px; color:var(--muted); }
  .oc-buyer{ display:flex; align-items:center; flex-wrap:wrap; gap:6px 10px; margin-top:12px; font-size:14px; }
  .oc-buyer-name{ font-weight:600; overflow-wrap:anywhere; }
  .oc-uid{ font-size:12.5px; color:var(--muted-2); }
  .oc-note{ margin-top:10px; font-size:13.5px; line-height:1.5; color:var(--muted); overflow-wrap:anywhere; }
  .oc-actions{ display:flex; gap:8px; flex-wrap:wrap; margin-top:14px; }
  .oc-reject{ display:flex; flex-direction:column; gap:8px; margin-top:14px; }
  .oc-reject input{ width:100%; background:var(--void); border:1px solid var(--line-2); border-radius:8px; padding:9px 12px; color:var(--ink); font-family:var(--font-ui); font-size:14.5px; outline:none; }
  .oc-reject input:focus{ border-color:var(--crimson); box-shadow:0 0 0 3px var(--accent-soft); }
  .oc-reject-row{ display:flex; gap:8px; flex-wrap:wrap; }
  .oc-status{ margin-top:8px; min-height:0; }
  .oc-status:empty{ display:none; }
  .oc-side{ width:132px; }
  .oc-proof{ display:block; width:132px; height:132px; padding:0; border:1px solid var(--line-2); border-radius:10px; overflow:hidden; background:var(--void); cursor:zoom-in; }
  .oc-proof img{ display:block; width:100%; height:100%; object-fit:cover; }
  .oc-noproof{ width:132px; height:132px; display:flex; align-items:center; justify-content:center; text-align:center; padding:10px; font-size:12.5px; color:var(--muted-2); border:1px dashed var(--line-3); border-radius:10px; }
  .oc-count{ display:inline-block; min-width:20px; padding:0 6px; margin-left:4px; font-size:12px; font-weight:700; line-height:20px; text-align:center; color:#fff; background:var(--accent); border-radius:100px; }
  .oc-count[hidden]{ display:none; }
  .oc-refresh{ margin-left:auto; align-self:center; margin-bottom:4px; }
  .oc-toast{ margin-bottom:14px; padding:11px 14px; font-size:14px; line-height:1.45; color:var(--ok); background:var(--ok-soft); border:1px solid rgba(63,182,127,0.3); border-radius:10px; overflow-wrap:anywhere; }
  .oc-toast.err{ color:var(--gold); background:rgba(232,171,79,0.10); border-color:rgba(232,171,79,0.3); }
  .orders-empty{ text-align:center; padding:36px 20px; }
  .orders-empty h2{ font-size:18px; margin-bottom:6px; }
  .orders-empty p{ color:var(--muted); font-size:14.5px; margin-bottom:16px; }
  .orders-empty p:last-child{ margin-bottom:0; }
  .status-badge.warn{ background:rgba(232,171,79,0.15); color:var(--gold); }
  .lightbox.proof img{ max-width:min(94vw,720px); padding:0; background:none; }
  @media (max-width:620px){
    .oc{ grid-template-columns:1fr; }
    .oc-side{ order:-1; width:100%; }
    .oc-proof, .oc-noproof{ width:100%; height:auto; aspect-ratio:16/9; }
    .oc-actions .btn, .oc-reject-row .btn{ flex:1; }
    .quick-links{ margin-top:-10px; }
  }
  /* ---------- Moderation + perks ---------- */
  button.row-click{ width:100%; text-align:left; border:none; border-bottom:1px solid var(--line); color:var(--ink); font-family:var(--font-ui); cursor:pointer; transition:background .15s ease; }
  button.row-click:last-child{ border-bottom:none; }
  button.row-click:hover{ background:var(--surface-3); }
  .mod-member{ display:flex; align-items:center; gap:12px; width:100%; min-width:0; }
  .mod-member .row-actions{ width:auto; justify-content:flex-end; }
  .mod-member .row-main{ min-width:0; flex:1 1 0; }
  .mod-avatar{ width:34px; height:34px; border-radius:50%; background:var(--surface-3); object-fit:cover; flex-shrink:0; }
  .mod-detail{ margin-bottom:26px; padding:16px; background:var(--surface-2); border:1px solid var(--line-2); border-radius:12px; }
  .mod-detail .row-list{ background:var(--surface); }
  .mod-detail .row-item{ background:transparent; }
  .perk-grid{ display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-bottom:22px; }
  .perk-card{ display:flex; flex-direction:column; align-items:flex-start; gap:10px; padding:16px 18px; background:var(--surface); border:1px solid var(--line); border-radius:12px; }
  .perk-card-top{ display:flex; align-items:center; justify-content:space-between; gap:10px; width:100%; }
  .perk-card-title{ font-weight:600; font-size:15px; }
  .perk-card-line{ font-size:13.5px; color:var(--muted); }
  @media (max-width:620px){ .perk-grid{ grid-template-columns:1fr; } }
  /* ---------- Social notifications ---------- */
  .check-group{ display:flex; flex-wrap:wrap; gap:8px 22px; }
  .check-group .check-row{ margin:0; }
  .soc-name{ overflow-wrap:anywhere; text-decoration:underline; text-decoration-color:var(--line-3); text-underline-offset:3px; }
  .soc-name:hover{ text-decoration-color:var(--crimson); }
  .soc-warn{ color:var(--gold); }
  .row-sub.soc-status{ -webkit-line-clamp:5; }
  .soc-report{ margin-top:8px; padding:8px 10px; font-size:13px; line-height:1.5; color:var(--ink-2); background:var(--surface); border:1px solid var(--line); border-radius:8px; overflow-wrap:anywhere; }
  .soc-report[hidden]{ display:none; }
  .soc-row .row-actions{ flex-wrap:wrap; justify-content:flex-end; max-width:290px; }
  @media (max-width:620px){ .soc-row .row-actions{ max-width:none; justify-content:flex-start; } }
  .soc-upsell{ display:flex; align-items:center; justify-content:space-between; gap:16px; flex-wrap:wrap; margin-bottom:22px; padding:16px 18px; background:rgba(232,171,79,0.08); border:1px solid rgba(232,171,79,0.28); border-radius:12px; }
  .soc-upsell-text{ flex:1 1 280px; min-width:0; }
  .soc-upsell-title{ font-weight:600; font-size:15.5px; margin-bottom:4px; }
  .soc-upsell-body{ font-size:13.5px; line-height:1.55; color:var(--muted); }
  .soc-upsell-actions{ display:flex; gap:8px; flex-wrap:wrap; }
  .inline-form[hidden]{ display:none; }
  @media (max-width:620px){ .soc-upsell-actions{ width:100%; } .soc-upsell-actions .btn{ flex:1; } }
  .soc-hint{ margin-bottom:18px; font-size:13.5px; color:var(--muted); }
  .soc-hint a{ color:var(--gold); text-decoration:underline; text-underline-offset:3px; }
  .wc-embed-footer{ margin-top:8px; font-size:11.5px; color:#949ba4; }
  .wc-emoji{ width:1.15em; height:1.15em; vertical-align:-0.2em; }
  .gw-count{ width:64px; background:var(--void); border:1px solid var(--line-2); border-radius:8px; padding:6px 8px; color:var(--ink); font-family:var(--font-ui); font-size:13.5px; outline:none; }
  .gw-count:focus{ border-color:var(--crimson); box-shadow:0 0 0 3px var(--accent-soft); }
  .gw-row .row-actions{ flex-wrap:wrap; justify-content:flex-end; }
  .sp-author{ display:flex; align-items:center; gap:8px; margin-bottom:6px; font-size:13px; font-weight:600; color:#fff; overflow-wrap:anywhere; }
  .sp-ava{ width:22px; height:22px; border-radius:50%; background:#4e5058; flex-shrink:0; }
  .sp-title{ margin-bottom:8px; font-size:14.5px; font-weight:700; color:#00a8fc; overflow-wrap:anywhere; }
  .sp-image{ width:100%; aspect-ratio:16/9; border-radius:6px; background:linear-gradient(135deg,#1c2541,#3a506b 60%,#5bc0be); }
  .sp-btn-row{ margin-top:8px; }
  .sp-btn{ display:inline-flex; align-items:center; padding:7px 14px; border-radius:5px; background:#4e5058; color:#fff; font-size:13px; font-weight:600; }
  .wc-mention{ padding:0 2px; border-radius:3px; background:rgba(88,101,242,0.3); color:#c9cdfb; }
  #socForm .wc-embed{ display:block; max-width:420px; }
  #socForm .wc-preview{ max-width:520px; }
</style>
</head>
<body>
<header class="topbar"><div class="topbar-row">
  <a href="/dashboard" class="brand"><div class="hex"><span>V</span></div>Vallent EXS</a>
  <span class="topbar-sep"></span>
  <span class="topbar-section">Dashboard</span>
  <a href="https://vallentexs.web.id" class="brand-site-link">Back to website</a>
  <div id="navRight"></div>
</div></header>
<main class="wrap" id="app"><div class="loading">Loading…</div></main>

<script>
const app = document.getElementById('app');
const navRight = document.getElementById('navRight');

function el(html){ const t = document.createElement('template'); t.innerHTML = html.trim(); return t.content.childNodes.length === 1 ? t.content.firstChild : t.content; }

const _ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
function escHtml(v){ return String(v === null || v === undefined ? '' : v).replace(/[&<>"']/g, ch => _ESC_MAP[ch]); }

async function api(path, opts={}) {
  const res = await fetch(path, { credentials: 'same-origin', headers: {'X-Requested-With':'vallent-dashboard','Content-Type':'application/json'}, ...opts });
  return res;
}

// ---------------- Shared emoji picker ----------------
// One popover reused everywhere an emoji field shows up (ticket buttons,
// component buttons, etc) — pulls the actual server's custom emoji list
// (passed in per-call) alongside a curated set of common unicode emoji,
// so people aren't stuck typing/pasting emoji codes by hand.
const COMMON_EMOJIS = ['🎫','💬','✅','❌','⚠️','🔒','🔓','📋','📌','🛠️','💰','🎉','🔗','📢','👋','🙋','❓','📝','🚀','⭐','🔔','📦','🎁','🛡️','⚡','🔥','💡','📎','🗑️','➕'];
let _emojiPopover = null;
let _emojiPopoverTarget = null;

function _ensureEmojiPopover() {
  if (_emojiPopover) return _emojiPopover;
  _emojiPopover = el(`<div class="emoji-popover"></div>`);
  document.body.appendChild(_emojiPopover);
  document.addEventListener('click', (e) => {
    if (_emojiPopover.classList.contains('open') && !_emojiPopover.contains(e.target) && !e.target.closest('.emoji-pick-btn')) {
      _emojiPopover.classList.remove('open');
    }
  });
  // Tutup saat halaman di-scroll, tapi JANGAN kalau yang di-scroll itu popover emoji sendiri
  window.addEventListener('scroll', (e) => {
    if (_emojiPopover.contains(e.target)) return;
    _emojiPopover.classList.remove('open');
  }, true);
  return _emojiPopover;
}

function attachEmojiPicker(inputEl, customEmojis) {
  const wrap = el(`<div class="emoji-field"></div>`);
  inputEl.parentNode.insertBefore(wrap, inputEl);
  wrap.appendChild(inputEl);
  const pickBtn = el(`<button type="button" class="emoji-pick-btn" title="Pick an emoji">🙂</button>`);
  wrap.appendChild(pickBtn);

  function updatePickBtnFace() {
    const v = (inputEl.value || '').trim();
    const custom = customEmojis.find(e => e.tag === v);
    pickBtn.innerHTML = custom ? `<img src="${escHtml(custom.url)}">` : (v && !v.startsWith('<') ? v : '🙂');
  }
  updatePickBtnFace();
  inputEl.addEventListener('input', updatePickBtnFace);

  pickBtn.onclick = (e) => {
    e.stopPropagation();
    const pop = _ensureEmojiPopover();
    if (pop.classList.contains('open') && _emojiPopoverTarget === inputEl) { pop.classList.remove('open'); return; }
    _emojiPopoverTarget = inputEl;
    pop.innerHTML = '';
    pop.appendChild(el(`<h6>Common</h6>`));
    const commonGrid = el(`<div class="emoji-grid"></div>`);
    COMMON_EMOJIS.forEach(em => {
      const b = el(`<button type="button">${em}</button>`);
      b.onclick = () => { inputEl.value = em; inputEl.dispatchEvent(new Event('input')); pop.classList.remove('open'); };
      commonGrid.appendChild(b);
    });
    pop.appendChild(commonGrid);
    pop.appendChild(el(`<h6>This Server</h6>`));
    if (customEmojis.length) {
      const customGrid = el(`<div class="emoji-grid"></div>`);
      customEmojis.forEach(ce => {
        const b = el(`<button type="button" title=":${escHtml(ce.name)}:"><img src="${escHtml(ce.url)}"></button>`);
        b.onclick = () => { inputEl.value = ce.tag; inputEl.dispatchEvent(new Event('input')); pop.classList.remove('open'); };
        customGrid.appendChild(b);
      });
      pop.appendChild(customGrid);
    } else {
      pop.appendChild(el(`<div class="emoji-popover-empty">No custom emoji on this server yet.</div>`));
    }
    const clearBtn = el(`<button type="button" class="emoji-clear-btn">Clear emoji</button>`);
    clearBtn.onclick = () => { inputEl.value = ''; inputEl.dispatchEvent(new Event('input')); pop.classList.remove('open'); };
    pop.appendChild(clearBtn);

    const r = pickBtn.getBoundingClientRect();
    pop.style.top = Math.min(r.bottom + 6, window.innerHeight - 350) + 'px';
    pop.style.left = Math.max(8, Math.min(r.left, window.innerWidth - 300)) + 'px';
    pop.classList.add('open');
  };
}

function renderNav(me) {
  navRight.innerHTML = '';
  if (!me.logged_in) return;
  const chip = el(`<div style="display:flex;align-items:center;gap:12px;">
    <a href="/dashboard/orders" class="nav-link">My orders</a>
    ${me.is_admin ? '<a href="/dashboard/admin" class="nav-link">Orders</a>' : ''}
    <div class="userchip">${me.avatar ? `<img src="${escHtml(me.avatar)}">` : ''}<span>${escHtml(me.username)}</span></div>
    <a href="/auth/discord/logout" class="btn btn-ghost">Log Out</a>
  </div>`);
  navRight.appendChild(chip);
}

function renderLogin() {
  app.innerHTML = '';
  const next = encodeURIComponent(window.location.pathname + window.location.search);
  app.appendChild(el(`
    <div class="login-card">
      <div class="hex" style="margin:0 auto;"><span>V</span></div>
      <h1>Sign in to manage<br>your server</h1>
      <p>Log in with Discord to configure VALLENT EXS on any server where you have Manage Server permission.</p>
      <a href="/auth/discord/login?next=${next}" class="btn btn-primary" style="width:100%;justify-content:center;">Continue with Discord</a>
    </div>
  `));
}

const PRODUCT_LABELS = { premium: 'Premium', noprefix: 'No-Prefix Only', badge: 'Custom Profile Badge' };

function copyText(text, btn) {
  const done = () => { const old = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => { btn.textContent = old; }, 1500); };
  if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(done, done); return; }
  const t = document.createElement('textarea'); t.value = text; document.body.appendChild(t); t.select();
  try { document.execCommand('copy'); } catch (e) {}
  t.remove(); done();
}

function openLightbox(src, variant) {
  const lb = el(`<div class="lightbox ${variant || ''}" role="dialog" aria-label="Enlarged image"><img src="${escHtml(src)}" alt=""></div>`);
  const close = () => { lb.remove(); document.removeEventListener('keydown', onKey); };
  const onKey = (e) => { if (e.key === 'Escape') close(); };
  lb.onclick = close;
  document.addEventListener('keydown', onKey);
  document.body.appendChild(lb);
}

// Screenshots straight from a phone can be several MB — shrink big ones in the browser first.
async function shrinkProof(file) {
  if (file.size <= 4 * 1024 * 1024) return file;
  try {
    const bmp = await createImageBitmap(file);
    const scale = Math.min(1, 2000 / Math.max(bmp.width, bmp.height));
    const c = document.createElement('canvas');
    c.width = Math.round(bmp.width * scale); c.height = Math.round(bmp.height * scale);
    c.getContext('2d').drawImage(bmp, 0, 0, c.width, c.height);
    const blob = await new Promise(r => c.toBlob(r, 'image/jpeg', 0.88));
    return blob || file;
  } catch (e) { return file; }
}

function buildPayMethod(key, v) {
  const copyRow = (label, value) => `
    <div class="co-kv"><span class="co-kv-label">${label}</span><span class="co-kv-value mono">${escHtml(value)}</span>
    <button type="button" class="co-copy" data-copy="${escHtml(value)}">Copy</button></div>`;
  if (key === 'qris') {
    const node = el(`
      <div class="pay-method">
        <div class="pay-method-name">QRIS</div>
        ${v.image_url ? `
          <button type="button" class="qris-open" aria-label="Enlarge QRIS code"><img class="pay-qris-img" src="/api/payment-methods/qris" alt="QRIS code"></button>
          <div class="qris-actions">
            <a class="btn btn-ghost btn-sm" href="/api/payment-methods/qris?download=1" download>Download QRIS</a>
            <span class="pay-method-info">Tap the code to enlarge it, or download it and scan it from your gallery.</span>
          </div>` : ''}
        ${v.info ? `<p class="pay-method-info" style="margin-top:8px;">${escHtml(v.info)}</p>` : ''}
      </div>`);
    const img = node.querySelector('.pay-qris-img');
    if (img) {
      img.onerror = () => { node.querySelector('.qris-open').replaceWith(el(`<p class="pay-method-info">The QRIS image couldn't load right now. Use another method or ask in the support server.</p>`)); const act = node.querySelector('.qris-actions'); if (act) act.remove(); };
      node.querySelector('.qris-open').onclick = () => openLightbox('/api/payment-methods/qris');
    }
    return node;
  }
  if (key === 'bank') {
    return el(`
      <div class="pay-method">
        <div class="pay-method-name">Bank transfer</div>
        <div class="co-kv"><span class="co-kv-label">Bank</span><span class="co-kv-value">${escHtml(v.bank_name || '')}</span></div>
        ${copyRow('Account number', v.account_number || '')}
        <div class="co-kv"><span class="co-kv-label">Account name</span><span class="co-kv-value">${escHtml(v.account_name || '')}</span></div>
      </div>`);
  }
  return el(`
    <div class="pay-method">
      <div class="pay-method-name">${escHtml(v.type || 'E-wallet')}</div>
      ${copyRow('Number', v.number || '')}
    </div>`);
}

async function renderCheckout(me) {
  app.innerHTML = '';
  const q = new URLSearchParams(window.location.search);
  const product = (q.get('product') || '').toLowerCase();
  const planId = q.get('plan') || '';
  const backLink = `<a class="back-link" href="https://vallentexs.web.id/pricing.html">&larr; Back to pricing</a>`;

  // Label and price always come from the server, never from the URL.
  let plan = null;
  try {
    const pr = await api('/api/premium/plans');
    if (pr.ok) { const plans = await pr.json(); plan = (plans[product] || {})[planId] || null; }
  } catch (e) {}
  if (!PRODUCT_LABELS[product] || !plan) {
    app.appendChild(el(`${backLink}<div class="panel"><h2>Plan not found</h2><p style="color:var(--muted);margin-top:8px;">This checkout link doesn't match a plan. Go back to the pricing page and pick one again.</p></div>`));
    return;
  }
  const planLabel = plan.label, price = plan.price;

  app.appendChild(el(backLink));
  app.appendChild(el(`<h1 class="page-title">Checkout</h1><p class="page-sub">Pay, upload your proof, and submit. We verify every order by hand, then activate it on your Discord account.</p>`));

  const card = el(`<div class="panel checkout-panel"></div>`);
  card.appendChild(el(`
    <div class="order-summary">
      <div class="order-row"><span>Product</span><b>${escHtml(PRODUCT_LABELS[product])}</b></div>
      <div class="order-row"><span>Plan</span><b>${escHtml(planLabel)}</b></div>
      <div class="order-row"><span>Activated for</span><b>${me.avatar ? `<img class="order-avatar" src="${escHtml(me.avatar)}" alt="">` : ''}${escHtml(me.username)}</b></div>
      <div class="order-row order-total"><span>Total</span><b>$${escHtml(price)}</b></div>
    </div>`));

  // ---- Step 1: pay ----
  const payBox = el(`<div class="pay-methods"><div class="pay-loading">Loading payment options…</div></div>`);
  const step1 = el(`<section class="co-step"><div class="co-step-head"><span class="co-step-num">1</span><div><h2>Send the payment</h2><p>Pay the total above with any method below.</p></div></div></section>`);
  step1.appendChild(payBox);
  card.appendChild(step1);

  // ---- Step 2: proof ----
  let proofFile = null;
  const fileInput = el(`<input type="file" accept="image/png,image/jpeg,image/webp" hidden>`);
  const pickBtn = el(`<button type="button" class="proof-drop"><span class="proof-drop-title">Choose a screenshot</span><span class="proof-drop-sub">PNG, JPG or WEBP, up to 6 MB</span></button>`);
  const preview = el(`<div class="proof-preview" hidden><img alt="Payment proof preview"><div class="proof-meta"><span class="proof-name"></span><button type="button" class="vf-link-btn">Change</button></div></div>`);
  const step2 = el(`<section class="co-step"><div class="co-step-head"><span class="co-step-num">2</span><div><h2>Upload your proof</h2><p>A screenshot of the transfer. The amount, date and recipient should be visible.</p></div></div></section>`);
  step2.appendChild(fileInput); step2.appendChild(pickBtn); step2.appendChild(preview);
  card.appendChild(step2);

  // ---- Step 3: submit ----
  const submitBtn = el(`<button type="button" class="btn btn-primary btn-block" disabled>Submit order</button>`);
  const statusEl = el(`<div class="checkout-status">Upload your proof to enable this button.</div>`);
  const step3 = el(`<section class="co-step"><div class="co-step-head"><span class="co-step-num">3</span><div><h2>Submit your order</h2><p>We'll check your proof and DM you on Discord when it's activated. Keep your DMs open so you don't miss it.</p></div></div></section>`);
  step3.appendChild(submitBtn); step3.appendChild(statusEl);
  card.appendChild(step3);
  app.appendChild(card);

  const setStatus = (text, cls) => { statusEl.textContent = text; statusEl.className = 'checkout-status' + (cls ? ' ' + cls : ''); };

  const choose = () => fileInput.click();
  pickBtn.onclick = choose;
  preview.querySelector('.vf-link-btn').onclick = choose;
  fileInput.onchange = () => {
    const f = fileInput.files && fileInput.files[0];
    if (!f) return;
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(f.type)) { setStatus('That file isn’t a PNG, JPG or WEBP image.', 'err'); return; }
    if (f.size > 25 * 1024 * 1024) { setStatus('That image is too large. Pick a smaller screenshot.', 'err'); return; }
    proofFile = f;
    preview.querySelector('img').src = URL.createObjectURL(f);
    preview.querySelector('.proof-name').textContent = f.name;
    preview.hidden = false; pickBtn.hidden = true;
    submitBtn.disabled = false;
    setStatus('Ready to submit.', '');
  };

  function showDone(orderId) {
    card.innerHTML = '';
    card.appendChild(el(`
      <div class="order-done">
        <div class="order-done-icon">✓</div>
        <h2>Order received</h2>
        <p>Order <span class="mono">#${escHtml(orderId)}</span> for <b>${escHtml(PRODUCT_LABELS[product])} — ${escHtml(planLabel)}</b> is waiting for verification.</p>
        <ul class="co-next">
          <li>We check your proof by hand.</li>
          <li>Once it's confirmed, your purchase is activated and you get a DM from VALLENT EXS.</li>
          <li>Questions? Mention order #${escHtml(orderId)} in the support server.</li>
        </ul>
        <div class="co-done-actions">
          <a href="/dashboard/orders" class="btn btn-primary">View my orders</a>
          <a href="/dashboard" class="btn btn-ghost">Back to dashboard</a>
        </div>
      </div>`));
  }

  let submitting = false;
  submitBtn.onclick = async () => {
    if (submitting || !proofFile) return;
    submitting = true; submitBtn.disabled = true;
    setStatus('Uploading your order…', '');
    try {
      const blob = await shrinkProof(proofFile);
      const ext = blob.type === 'image/png' ? 'png' : (blob.type === 'image/webp' ? 'webp' : 'jpg');
      const fd = new FormData();
      fd.append('product', product); fd.append('plan_id', planId); fd.append('proof', blob, 'proof.' + ext);
      const res = await fetch('/api/premium/order', { method: 'POST', credentials: 'same-origin', headers: { 'X-Requested-With': 'vallent-dashboard' }, body: fd });
      let data = {};
      try { data = await res.json(); } catch (e) {}
      if (res.ok) { showDone(data.order_id); return; }
      setStatus(data.error || 'Something went wrong. Please try again or ask in the support server.', 'err');
    } catch (e) {
      setStatus('Network problem. Check your connection and try again.', 'err');
    }
    submitting = false; submitBtn.disabled = !proofFile;
  };

  // ---- payment methods (loaded last so the page is usable immediately) ----
  const pmRes = await api('/api/payment-methods');
  payBox.innerHTML = '';
  if (!pmRes.ok) {
    payBox.appendChild(el(`<p class="pay-method-info">Couldn't load payment options. Ask in the <a href="https://discord.gg/ahHan43mqe" style="color:var(--crimson-bright);">support server</a> how to pay, then upload your proof here.</p>`));
    return;
  }
  const pm = await pmRes.json();
  const active = Object.entries(pm).filter(([, v]) => v && v.enabled);
  if (active.length === 0) {
    payBox.appendChild(el(`<div class="pay-fallback">Payment options aren't set up yet. Ask in the <a href="https://discord.gg/ahHan43mqe" style="color:var(--crimson-bright);">support server</a> how to pay, then upload your proof here.</div>`));
    return;
  }
  active.forEach(([key, v]) => payBox.appendChild(buildPayMethod(key, v)));
  payBox.querySelectorAll('.co-copy').forEach(b => { b.onclick = () => copyText(b.getAttribute('data-copy'), b); });
}

async function renderGuildPicker(me) {
  app.innerHTML = '';
  app.appendChild(await buildCustomizationCard(me));
  app.appendChild(el(`<h1 class="page-title">Your Servers</h1><p class="page-sub">Pick a server to configure. Only servers where VALLENT EXS is present and you have Manage Server show as available.</p>`));
  app.appendChild(el(`<div class="quick-links"><a class="btn btn-ghost btn-sm" href="/dashboard/orders">My orders</a>${me.is_admin ? '<a class="btn btn-ghost btn-sm" href="/dashboard/admin">Manage orders</a>' : ''}</div>`));
  const grid = el('<div class="guild-grid"></div>');
  me.guilds.forEach(g => {
    const card = el(`
      <div class="guild-card ${g.bot_present ? '' : 'disabled'}">
        ${g.icon ? `<img class="guild-icon" src="${g.icon}">` : `<div class="guild-icon"></div>`}
        <div><div class="guild-name">${escHtml(g.name)}</div><div class="guild-note">${g.bot_present ? 'Manage settings' : 'Bot not in this server'}</div></div>
      </div>
    `);
    if (g.bot_present) card.onclick = () => { window.location.href = '/dashboard/' + g.id; };
    grid.appendChild(card);
  });
  app.appendChild(grid);
}

// ---------------- My Rank Card / Profile customization ----------------
// Personal, not per-server — mirrors the bot's own `rankcolor`/`rankbg`
// (rank card + level-up card) and `idcardcolor`/`idcardbg` (profile ID
// card, kept separate) commands.

function defaultStops(existing) {
  if (existing && existing.length >= 2) return existing.slice(0, 3).map(c => c.replace('#', ''));
  return ['A672FF', '20DCD2'];
}

function buildGradientEditor(me, label, subnote, existingColors, existingBg, saveColorPath, saveBgPath, isPremium) {
  const wrap = el(`<div></div>`);
  wrap.appendChild(el(`<div class="custom-subhead">${label}</div><div class="custom-subnote">${subnote}</div>`));

  // ---- gradient ----
  let stops = defaultStops(existingColors);
  const stopsBox = el(`<div class="color-stops"></div>`);
  const addBtn = el(`<button type="button" class="add-stop-btn">+ Add a 3rd color</button>`);

  // ---- live mini card preview, synced to the real logged-in user ----
  const avatarHtml = me.avatar ? `<img src="${escHtml(me.avatar)}">` : '';
  const miniCard = el(`
    <div class="mini-id-card">
      <div class="mc-corner tl"></div>
      <div class="mc-corner br"></div>
      <div class="mc-body">
        <div class="mc-avatar">${avatarHtml}</div>
        <div class="mc-info">
          <div class="mc-name">${escHtml((me.username || 'YOU').toUpperCase())}</div>
          <div class="mc-tag"><span class="mc-dot"></span>${isPremium ? 'Premium Member' : 'Preview'}</div>
          <div class="mc-bar">${Array.from({length: 15}, (_, i) => `<i class="${i < 8 ? 'on' : ''}"></i>`).join('')}</div>
          <div class="mc-sub">LIVE PREVIEW &middot; ${label.toUpperCase()}</div>
        </div>
      </div>
    </div>
  `);
  function updateMiniGradient() {
    const grad = `linear-gradient(90deg, ${stops.map(s => '#' + s).join(', ')})`;
    miniCard.querySelectorAll('.mc-bar i.on').forEach(i => { i.style.background = grad; });
    miniCard.querySelector('.mc-avatar').style.background = `linear-gradient(145deg, ${stops.map(s => '#' + s).join(', ')}) border-box`;
    miniCard.querySelector('.mc-dot').style.background = '#' + stops[stops.length - 1];
  }
  function updateMiniBackground(url) {
    miniCard.style.backgroundImage = url ? `linear-gradient(160deg, rgba(10,6,5,0.55), rgba(10,6,5,0.75)), url('${url}')` : '';
    miniCard.style.backgroundSize = 'cover';
    miniCard.style.backgroundPosition = 'center';
  }
  if (existingBg) updateMiniBackground(existingBg);

  function updateBar() {
    addBtn.disabled = stops.length >= 3 || !isPremium;
    updateMiniGradient();
  }

  function renderStops() {
    stopsBox.innerHTML = '';
    stops.forEach((hex, idx) => {
      const row = el(`
        <div class="color-stop">
          <input type="color" value="#${hex}" ${isPremium ? '' : 'disabled'}>
          <input type="text" value="${hex}" maxlength="7" ${isPremium ? '' : 'disabled'}>
          ${idx === 2 ? `<button type="button" class="stop-remove" title="Remove this color">&times;</button>` : ''}
        </div>
      `);
      const colorInput = row.querySelector('input[type=color]');
      const textInput = row.querySelector('input[type=text]');
      colorInput.oninput = () => { const v = colorInput.value.replace('#','').toUpperCase(); textInput.value = v; stops[idx] = v; updateBar(); };
      textInput.oninput = () => {
        let v = textInput.value.replace('#','').trim();
        if (/^[0-9A-Fa-f]{6}$/.test(v)) { colorInput.value = '#' + v; stops[idx] = v.toUpperCase(); updateBar(); }
      };
      const rm = row.querySelector('.stop-remove');
      if (rm) rm.onclick = () => { stops = stops.slice(0, 2); renderStops(); updateBar(); };
      stopsBox.appendChild(row);
    });
  }
  renderStops(); updateBar();

  addBtn.onclick = () => { if (stops.length < 3) { stops.push('F5A623'); renderStops(); updateBar(); } };

  const gradStatus = el(`<span class="save-status"></span>`);
  const saveGradBtn = el(`<button class="btn btn-primary btn-sm" ${isPremium ? '' : 'disabled'}>Save Gradient</button>`);
  const removeGradBtn = el(`<button class="btn btn-ghost btn-sm" ${isPremium ? '' : 'disabled'}>Remove</button>`);
  saveGradBtn.onclick = async () => {
    gradStatus.textContent = 'Saving...'; gradStatus.className = 'save-status';
    const res = await api(saveColorPath, { method: 'PATCH', body: JSON.stringify({ colors: stops.map(s => '#' + s) }) });
    const data = await res.json();
    if (res.ok) { gradStatus.textContent = 'Saved.'; gradStatus.className = 'save-status ok'; }
    else { gradStatus.textContent = data.error || 'Failed to save.'; gradStatus.className = 'save-status err'; }
  };
  removeGradBtn.onclick = async () => {
    gradStatus.textContent = 'Removing...'; gradStatus.className = 'save-status';
    const res = await api(saveColorPath, { method: 'PATCH', body: JSON.stringify({ colors: null }) });
    if (res.ok) {
      gradStatus.textContent = 'Removed — back to default gold.'; gradStatus.className = 'save-status ok';
      stops = defaultStops(null); renderStops(); updateBar();
    }
    else { const data = await res.json(); gradStatus.textContent = data.error || 'Failed to remove.'; gradStatus.className = 'save-status err'; }
  };

  wrap.appendChild(miniCard);
  wrap.appendChild(stopsBox);
  wrap.appendChild(addBtn);
  wrap.appendChild(el(`<div class="save-row">${''}</div>`));
  const gradRow = wrap.querySelector('.save-row');
  gradRow.appendChild(saveGradBtn); gradRow.appendChild(removeGradBtn); gradRow.appendChild(gradStatus);

  // ---- background ----
  wrap.appendChild(el(`<div class="custom-subhead" style="margin-top:26px;font-size:13.5px;">Custom Background</div>`));
  const bgInput = el(`<input type="url" placeholder="https://example.com/background.png" value="${existingBg || ''}" ${isPremium ? '' : 'disabled'}>`);
  const bgStatus = el(`<span class="save-status"></span>`);
  const saveBgBtn = el(`<button class="btn btn-primary btn-sm" ${isPremium ? '' : 'disabled'}>Save Background</button>`);
  const removeBgBtn = el(`<button class="btn btn-ghost btn-sm" ${isPremium ? '' : 'disabled'}>Remove</button>`);
  saveBgBtn.onclick = async () => {
    bgStatus.textContent = 'Saving...'; bgStatus.className = 'save-status';
    const res = await api(saveBgPath, { method: 'PATCH', body: JSON.stringify({ url: bgInput.value.trim() }) });
    const data = await res.json();
    if (res.ok) {
      bgStatus.textContent = 'Saved.'; bgStatus.className = 'save-status ok';
      updateMiniBackground(bgInput.value.trim());
    } else { bgStatus.textContent = data.error || 'Failed to save.'; bgStatus.className = 'save-status err'; }
  };
  removeBgBtn.onclick = async () => {
    bgStatus.textContent = 'Removing...'; bgStatus.className = 'save-status';
    const res = await api(saveBgPath, { method: 'PATCH', body: JSON.stringify({ url: null }) });
    if (res.ok) { bgStatus.textContent = 'Removed.'; bgStatus.className = 'save-status ok'; bgInput.value = ''; updateMiniBackground(''); }
    else { const data = await res.json(); bgStatus.textContent = data.error || 'Failed to remove.'; bgStatus.className = 'save-status err'; }
  };
  wrap.appendChild(el(`<div class="field" style="margin-bottom:10px;"></div>`)).appendChild(bgInput);
  wrap.appendChild(el(`<div class="save-row">${''}</div>`));
  const bgRow = wrap.lastChild;
  bgRow.appendChild(saveBgBtn); bgRow.appendChild(removeBgBtn); bgRow.appendChild(bgStatus);

  return wrap;
}

async function buildCustomizationCard(me) {
  const res = await api('/api/me/customization');
  if (!res.ok) return el('<div></div>');
  const c = await res.json();

  const card = el(`<div class="panel"></div>`);
  card.appendChild(el(`<div class="panel-head"><h2>My Rank Card &amp; Profile</h2></div>`));
  card.appendChild(el(
    c.is_premium
      ? `<div class="premium-banner"><div class="pb-icon"><svg viewBox="0 0 24 24" fill="none" stroke="#f5a623" stroke-width="1.8"><path d="M12 2l2.4 7.2H22l-6 4.6 2.3 7.2L12 16.4 5.7 21l2.3-7.2-6-4.6h7.6z"/></svg></div><div class="pb-text"><b>Premium active</b> — customize the gradient and background on your rank card, level-up card, and profile ID card below. The preview updates live and reflects your own Discord name &amp; avatar.</div></div>`
      : `<div class="premium-banner is-off"><div class="pb-icon"><svg viewBox="0 0 24 24" fill="none" stroke="#a3908d" stroke-width="1.8"><path d="M12 2l2.4 7.2H22l-6 4.6 2.3 7.2L12 16.4 5.7 21l2.3-7.2-6-4.6h7.6z"/></svg></div><div class="pb-text">Custom gradients and backgrounds are a <b>Premium</b> perk. <a href="https://vallentexs.web.id/pricing.html" style="color:var(--gold);">Get Premium</a> to unlock these.</div></div>`
  ));

  card.appendChild(buildGradientEditor(me, 'Rank Card & Level-Up Card', 'Applies to your `rank` card and level-up announcement card.', c.rank_colors, c.rank_background, '/api/me/rankcolor', '/api/me/rankbg', c.is_premium));
  card.appendChild(el(`<div class="custom-divider"></div>`));
  card.appendChild(buildGradientEditor(me, 'Profile ID Card', 'Applies to your `profile` ID card only — kept separate so it can look different from your rank card.', c.profile_colors, c.profile_background, '/api/me/idcardcolor', '/api/me/idcardbg', c.is_premium));

  return card;
}

function badgeHtml(enabled) {
  if (enabled === null) return `<span class="status-badge" data-badge style="background:rgba(245,166,35,0.15);color:var(--gold);">Always Active</span>`;
  if (typeof enabled === 'string') return `<span class="status-badge" data-badge style="background:var(--surface-2);color:var(--muted);">${enabled}</span>`;
  return `<span class="status-badge ${enabled ? 'on' : 'off'}" data-badge>${enabled ? 'Enabled' : 'Disabled'}</span>`;
}

function setBadge(card, enabled) {
  const badge = card.querySelector('[data-badge]');
  badge.textContent = enabled ? 'Enabled' : 'Disabled';
  badge.className = `status-badge ${enabled ? 'on' : 'off'}`;
}

async function renderGuildEditor(guildId, me) {
  app.innerHTML = '<div class="loading">Loading server settings…</div>';
  const [lvlRes, chRes, rolesRes, catRes, anRes, asRes, tixRes, compRes, emojiRes, vfRes, ovRes, arRes, amRes, wcRes, modRes, socRes, boostRes, gwRes] = await Promise.all([
    api(`/api/guilds/${guildId}/leveling`),
    api(`/api/guilds/${guildId}/channels`),
    api(`/api/guilds/${guildId}/roles`),
    api(`/api/guilds/${guildId}/categories`),
    api(`/api/guilds/${guildId}/antinuke`),
    api(`/api/guilds/${guildId}/antispam`),
    api(`/api/guilds/${guildId}/tickets`),
    api(`/api/guilds/${guildId}/components`),
    api(`/api/guilds/${guildId}/emojis`),
    api(`/api/guilds/${guildId}/verification`),
    api(`/api/guilds/${guildId}/overview`),
    api(`/api/guilds/${guildId}/autoresponse`),
    api(`/api/guilds/${guildId}/automod`),
    api(`/api/guilds/${guildId}/welcome`),
    api(`/api/guilds/${guildId}/warnings`),
    api(`/api/guilds/${guildId}/social`),
    api(`/api/guilds/${guildId}/boost`),
    api(`/api/guilds/${guildId}/giveaways`),
  ]);
  if (lvlRes.status === 403 || lvlRes.status === 404) {
    app.innerHTML = `<div class="loading">You don't have access to manage this server.</div>`;
    return;
  }
  const lvl = await lvlRes.json();
  const channels = await chRes.json();
  const roles = await rolesRes.json();
  const categories = await catRes.json();
  const an = await anRes.json();
  const as_ = await asRes.json();
  const tix = await tixRes.json();
  const comps = await compRes.json();
  const guildEmojis = emojiRes.ok ? await emojiRes.json() : [];
  const vfData = vfRes.ok ? await vfRes.json() : null;
  const ovData = ovRes.ok ? await ovRes.json() : null;
  const guildMeta = (me && me.guilds || []).find(g => g.id === guildId);

  app.innerHTML = '';
  const shell = el(`<div class="app-shell"></div>`);
  const sidebar = el(`
    <aside class="app-sidebar">
      <a href="/dashboard" class="sidebar-back">&larr; All Servers</a>
      <div class="sidebar-guild-chip">
        ${guildMeta && guildMeta.icon ? `<img src="${guildMeta.icon}">` : `<div class="no-icon"></div>`}
        <div class="name">${guildMeta ? guildMeta.name : 'Server Settings'}</div>
      </div>
      <div class="sidebar-label">Systems</div>
      <nav class="sidebar-nav" id="sidebarNav"></nav>
    </aside>
  `);
  const content = el(`<main class="app-content" id="appContent"></main>`);
  shell.appendChild(sidebar);
  shell.appendChild(content);
  app.appendChild(shell);
  const sidebarNav = sidebar.querySelector('#sidebarNav');

  function addSidebarItem(key, iconSvg, label, dotClass) {
    const btn = el(`
      <button class="sidebar-item" data-target="${key}">
        ${iconSvg}<span class="sidebar-item-label">${label}</span><span class="sidebar-dot ${dotClass}"></span>
      </button>
    `);
    btn.onclick = () => showSystem(key);
    sidebarNav.appendChild(btn);
    return btn;
  }
  function addSidebarComingSoon(iconSvg, label) {
    sidebarNav.appendChild(el(`
      <div class="sidebar-item disabled">${iconSvg}<span class="sidebar-item-label">${label}</span><span class="sidebar-soon">Soon</span></div>
    `));
  }
  function showSystem(key, opts) {
    sidebarNav.querySelectorAll('.sidebar-item').forEach(b => b.classList.toggle('active', b.getAttribute('data-target') === key));
    content.querySelectorAll('.content-panel').forEach(p => p.classList.toggle('active', p.getAttribute('data-panel') === key));
    updateSysBar();
    if (opts && opts.initial) return;
    try { history.replaceState(null, '', '#' + key); } catch (_) {}
    scrollToContentTop();
  }
  function makePanelPage(key, icon, title, subtitle, enabled, bodyHtml) {
    const pane = el(`
      <div class="content-panel" data-panel="${key}">
        <div class="panel-page-head">
          <div class="panel-page-icon">${icon}</div>
          <div><h1>${title}</h1><p>${subtitle}</p></div>
          ${badgeHtml(enabled)}
        </div>
        <div class="panel">${bodyHtml}</div>
      </div>
    `);
    content.appendChild(pane);
    return pane;
  }

  // ---------------- Level & XP ----------------
  const roleOptions = (selectedId) => roles.map(r => `<option value="${r.id}" ${selectedId === r.id ? 'selected' : ''}>@${escHtml(r.name)}</option>`).join('');

  const lvlCard = makePanelPage('leveling', '<svg viewBox="0 0 24 24" fill="none" stroke="#f5a623" stroke-width="1.6"><path d="M4 20V10M12 20V4M20 20v-7"/></svg>', 'Level &amp; XP', 'XP gain, level-up announcements, difficulty', lvl.enabled, `
    <div class="field">
      <label>Enabled</label>
      <label class="toggle"><input type="checkbox" id="lvlEnabled" ${lvl.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
    </div>
    <div class="field">
      <label>Level-Up Announcement Channel</label>
      <select id="lvlChannel">
        <option value="">— None (announce in the channel it happened) —</option>
        ${channels.map(c => `<option value="${c.id}" ${lvl.channel_id === c.id ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('')}
      </select>
    </div>
    <div class="field-row">
      <div class="field"><label>Min XP per Message</label><input type="number" id="lvlXpMin" min="1" max="1000" value="${lvl.xp_min}"></div>
      <div class="field"><label>Max XP per Message</label><input type="number" id="lvlXpMax" min="1" max="1000" value="${lvl.xp_max}"></div>
    </div>
    <div class="field-row">
      <div class="field"><label>XP Cooldown (seconds, 0–3600)</label><input type="number" id="lvlCooldown" min="0" max="3600" value="${lvl.cooldown}"></div>
      <div class="field"><label>Difficulty Multiplier (0.1 – 10)</label><input type="number" id="lvlDifficulty" min="0.1" max="10" step="0.1" value="${lvl.difficulty}"></div>
    </div>
    <div class="field">
      <label>Level-Up Message</label>
      <textarea id="lvlMessage" rows="3">${escHtml(lvl.message)}</textarea>
      <div class="soon-note">Placeholders: <span class="mono">{mention}</span> <span class="mono">{user}</span> <span class="mono">{level}</span> <span class="mono">{server}</span> <span class="mono">{roles}</span> — <span class="mono">{roles}</span> is blank when no role reward was earned.</div>
    </div>
    <div class="save-row">
      <button class="btn btn-primary" id="saveLvl">Save Changes</button>
      <span class="save-status" id="lvlStatus"></span>
    </div>

    <div class="field" style="margin-top:28px;">
      <label>No-XP Roles (members with these never gain XP or level up)</label>
      <div id="noxpList" style="display:flex;flex-direction:column;gap:8px;margin-bottom:14px;"></div>
      <div style="display:flex;gap:8px;">
        <select id="noxpRole" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">${roles.length ? roleOptions() : '<option value="">No roles found</option>'}</select>
        <button class="btn btn-ghost" id="noxpAdd">Add</button>
      </div>
      <span class="save-status" id="noxpStatus"></span>
    </div>

    <div class="field" style="margin-top:28px;">
      <label>Level Role Rewards (auto-grant a role at a level)</label>
      <div id="lvlRoleList" style="display:flex;flex-direction:column;gap:8px;margin-bottom:14px;"></div>
      <div style="display:flex;gap:8px;">
        <input type="number" id="lvlRewardLevel" placeholder="Level" min="1" style="width:90px;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">
        <select id="lvlRewardRole" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">${roles.length ? roleOptions() : '<option value="">No roles found</option>'}</select>
        <button class="btn btn-ghost" id="lvlRewardAdd">Add</button>
      </div>
      <span class="save-status" id="lvlRewardStatus"></span>
    </div>
  `);

  function renderNoxpList(list) {
    const box = lvlCard.querySelector('#noxpList');
    box.innerHTML = '';
    if (!list.length) { box.appendChild(el(`<div class="soon-note">No no-XP roles set — everyone gains XP normally.</div>`)); return; }
    list.forEach(r => {
      const row = el(`
        <div style="display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:8px 12px;">
          <span style="flex:1;font-size:13.5px;">@${escHtml(r.name)}</span>
          <button data-rid="${r.id}" style="background:transparent;border:none;color:var(--muted-2);cursor:pointer;font-size:16px;">&times;</button>
        </div>
      `);
      row.querySelector('button').onclick = async (e) => {
        e.stopPropagation();
        const rid = e.target.getAttribute('data-rid');
        const res = await api(`/api/guilds/${guildId}/leveling/noxp/${rid}`, { method: 'DELETE' });
        if (res.ok) { const data = await res.json(); renderNoxpList(data.noxp_roles); }
      };
      box.appendChild(row);
    });
  }
  renderNoxpList(lvl.noxp_roles);

  lvlCard.querySelector('#noxpAdd').onclick = async (e) => {
    e.stopPropagation();
    const select = lvlCard.querySelector('#noxpRole');
    const status = lvlCard.querySelector('#noxpStatus');
    if (!select.value) return;
    status.textContent = 'Adding...'; status.className = 'save-status';
    const res = await api(`/api/guilds/${guildId}/leveling/noxp`, { method: 'POST', body: JSON.stringify({ id: select.value }) });
    const data = await res.json();
    if (res.ok) { status.textContent = ''; renderNoxpList(data.noxp_roles); }
    else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
  };

  function renderLvlRoleList(list) {
    const box = lvlCard.querySelector('#lvlRoleList');
    box.innerHTML = '';
    if (!list.length) { box.appendChild(el(`<div class="soon-note">No role rewards set yet.</div>`)); return; }
    list.forEach(r => {
      const row = el(`
        <div style="display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:8px 12px;">
          <span style="flex:1;font-size:13.5px;">Level <b>${r.level}</b> &rarr; @${r.role_name}</span>
          <button data-lvl="${r.level}" style="background:transparent;border:none;color:var(--muted-2);cursor:pointer;font-size:16px;">&times;</button>
        </div>
      `);
      row.querySelector('button').onclick = async (e) => {
        e.stopPropagation();
        const level = e.target.getAttribute('data-lvl');
        const res = await api(`/api/guilds/${guildId}/leveling/role-reward/${level}`, { method: 'DELETE' });
        if (res.ok) { const data = await res.json(); renderLvlRoleList(data.level_roles); }
      };
      box.appendChild(row);
    });
  }
  renderLvlRoleList(lvl.level_roles);

  lvlCard.querySelector('#lvlRewardAdd').onclick = async (e) => {
    e.stopPropagation();
    const levelInput = lvlCard.querySelector('#lvlRewardLevel');
    const roleSelect = lvlCard.querySelector('#lvlRewardRole');
    const status = lvlCard.querySelector('#lvlRewardStatus');
    const level = parseInt(levelInput.value, 10);
    if (!level || level < 1 || !roleSelect.value) { status.textContent = 'Pick a level and a role.'; status.className = 'save-status err'; return; }
    status.textContent = 'Adding...'; status.className = 'save-status';
    const res = await api(`/api/guilds/${guildId}/leveling/role-reward`, { method: 'POST', body: JSON.stringify({ level, role_id: roleSelect.value }) });
    const data = await res.json();
    if (res.ok) { status.textContent = ''; levelInput.value = ''; renderLvlRoleList(data.level_roles); }
    else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
  };

  lvlCard.querySelector('#saveLvl').onclick = async (e) => {
    e.stopPropagation();
    const status = document.getElementById('lvlStatus');
    status.textContent = 'Saving...'; status.className = 'save-status';
    const body = {
      enabled: document.getElementById('lvlEnabled').checked,
      channel_id: document.getElementById('lvlChannel').value || null,
      xp_min: parseInt(document.getElementById('lvlXpMin').value, 10),
      xp_max: parseInt(document.getElementById('lvlXpMax').value, 10),
      cooldown: parseInt(document.getElementById('lvlCooldown').value, 10),
      difficulty: parseFloat(document.getElementById('lvlDifficulty').value),
      message: document.getElementById('lvlMessage').value,
    };
    const res = await api(`/api/guilds/${guildId}/leveling`, { method: 'PATCH', body: JSON.stringify(body) });
    if (res.ok) { status.textContent = 'Saved.'; status.className = 'save-status ok'; setBadge(lvlCard, body.enabled); }
    else { const data = await res.json(); status.textContent = data.error || 'Failed to save — try again.'; status.className = 'save-status err'; }
  };

  // ---------------- Anti-Nuke ----------------
  const anCard = makePanelPage('antinuke', '<svg viewBox="0 0 24 24" fill="none" stroke="#a80f2c" stroke-width="1.6"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/></svg>', 'Anti-Nuke', 'Raid protection, mass-action detection', an.enabled, `
    <div class="field">
      <label>Enabled</label>
      <label class="toggle"><input type="checkbox" id="anEnabled" ${an.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
    </div>
    ${!an.bot_has_audit_log_perm ? `<div class="soon-note" style="color:var(--crimson);margin-bottom:16px;">The bot is missing the "View Audit Log" permission — Anti-Nuke can't detect anything until that's granted in Discord's server settings.</div>` : ''}
    <div class="field">
      <label>Alert Log Channel</label>
      <select id="anLogChannel">
        <option value="">— None —</option>
        ${channels.map(c => `<option value="${c.id}" ${an.log_channel === c.id ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('')}
      </select>
    </div>
    <div class="field">
      <label>Punishment</label>
      <select id="anPunishment">
        <option value="strip_roles" ${an.punishment === 'strip_roles' ? 'selected' : ''}>Strip Roles</option>
        <option value="kick" ${an.punishment === 'kick' ? 'selected' : ''}>Kick</option>
        <option value="ban" ${an.punishment === 'ban' ? 'selected' : ''}>Ban</option>
      </select>
    </div>
    <div class="save-row">
      <button class="btn btn-primary" id="saveAn">Save Changes</button>
      <span class="save-status" id="anStatus"></span>
    </div>
    <div class="field" style="margin-top:28px;">
      <label>Whitelist (trusted staff exempt from detection)</label>
      <div id="wlList" style="display:flex;flex-direction:column;gap:8px;margin-bottom:14px;"></div>
      <div style="display:flex;gap:8px;">
        <input type="text" id="wlUserId" placeholder="Discord User ID" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">
        <button class="btn btn-ghost" id="wlAdd">Add</button>
      </div>
      <span class="save-status" id="wlStatus"></span>
    </div>
  `);

  function renderWhitelist(list) {
    const wlList = anCard.querySelector('#wlList');
    wlList.innerHTML = '';
    if (!list.length) { wlList.appendChild(el(`<div class="soon-note">No one whitelisted yet.</div>`)); return; }
    list.forEach(u => {
      const row = el(`
        <div style="display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:8px 12px;">
          ${u.avatar ? `<img src="${u.avatar}" style="width:24px;height:24px;border-radius:50%;">` : `<div style="width:24px;height:24px;border-radius:50%;background:var(--surface);"></div>`}
          <span style="flex:1;font-size:13.5px;">${escHtml(u.name)}</span>
          <button data-uid="${u.id}" style="background:transparent;border:none;color:var(--muted-2);cursor:pointer;font-size:16px;">&times;</button>
        </div>
      `);
      row.querySelector('button').onclick = async (e) => {
        e.stopPropagation();
        const uid = e.target.getAttribute('data-uid');
        const res = await api(`/api/guilds/${guildId}/antinuke/whitelist/${uid}`, { method: 'DELETE' });
        if (res.ok) { const data = await res.json(); renderWhitelist(data.whitelist); }
      };
      wlList.appendChild(row);
    });
  }
  renderWhitelist(an.whitelist);

  anCard.querySelector('#wlAdd').onclick = async (e) => {
    e.stopPropagation();
    const input = anCard.querySelector('#wlUserId');
    const status = anCard.querySelector('#wlStatus');
    const uid = input.value.trim();
    if (!uid) return;
    status.textContent = 'Adding...'; status.className = 'save-status';
    const res = await api(`/api/guilds/${guildId}/antinuke/whitelist`, { method: 'POST', body: JSON.stringify({ user_id: uid }) });
    const data = await res.json();
    if (res.ok) { status.textContent = ''; input.value = ''; renderWhitelist(data.whitelist); }
    else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
  };

  anCard.querySelector('#saveAn').onclick = async (e) => {
    e.stopPropagation();
    const status = anCard.querySelector('#anStatus');
    status.textContent = 'Saving...'; status.className = 'save-status';
    const body = {
      enabled: anCard.querySelector('#anEnabled').checked,
      log_channel: anCard.querySelector('#anLogChannel').value || null,
      punishment: anCard.querySelector('#anPunishment').value,
    };
    const res = await api(`/api/guilds/${guildId}/antinuke`, { method: 'PATCH', body: JSON.stringify(body) });
    const data = await res.json();
    if (res.ok) { status.textContent = 'Saved.'; status.className = 'save-status ok'; setBadge(anCard, body.enabled); }
    else { status.textContent = data.error || 'Failed to save — try again.'; status.className = 'save-status err'; anCard.querySelector('#anEnabled').checked = an.enabled; }
  };

  // ---------------- Antispam ----------------
  const asCard = makePanelPage('antispam', '<svg viewBox="0 0 24 24" fill="none" stroke="#a80f2c" stroke-width="1.6"><path d="M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6l8-4z"/><path d="M9 12l2 2 4-4"/></svg>', 'Antispam', 'Honeypot trap channel — punishes anyone who posts in it', as_.enabled, `
    <div class="field">
      <label>Enabled</label>
      <label class="toggle"><input type="checkbox" id="asEnabled" ${as_.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
    </div>
    <div class="field">
      <label>Honeypot / Trap Channel</label>
      <select id="asTrapChannel">
        <option value="">— None —</option>
        ${channels.map(c => `<option value="${c.id}" ${as_.trap_channel === c.id ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('')}
      </select>
    </div>
    <div class="field">
      <label>Alert Log Channel</label>
      <select id="asLogChannel">
        <option value="">— None —</option>
        ${channels.map(c => `<option value="${c.id}" ${as_.log_channel === c.id ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('')}
      </select>
    </div>
    <div class="field">
      <label>Punishment</label>
      <select id="asPunishment">
        <option value="ban" ${as_.punishment === 'ban' ? 'selected' : ''}>Ban</option>
        <option value="kick" ${as_.punishment === 'kick' ? 'selected' : ''}>Kick</option>
        <option value="timeout" ${as_.punishment === 'timeout' ? 'selected' : ''}>Timeout</option>
      </select>
    </div>
    <div class="soon-note" id="asNoTrapNote" style="margin-bottom:16px;${(as_.enabled && !as_.trap_channel) ? '' : 'display:none;'}">Antispam is on but no honeypot channel is set — nothing will trigger until you pick one.</div>
    <div class="save-row">
      <button class="btn btn-primary" id="saveAs">Save Changes</button>
      <span class="save-status" id="asStatus"></span>
    </div>

    <div class="field" style="margin-top:28px;">
      <label>Ignored Users (exempt from the honeypot)</label>
      <div id="asUserList" style="display:flex;flex-direction:column;gap:8px;margin-bottom:14px;"></div>
      <div style="display:flex;gap:8px;">
        <input type="text" id="asUserId" placeholder="Discord User ID" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">
        <button class="btn btn-ghost" id="asUserAdd">Add</button>
      </div>
      <span class="save-status" id="asUserStatus"></span>
    </div>

    <div class="field">
      <label>Ignored Roles (exempt from the honeypot)</label>
      <div id="asRoleList" style="display:flex;flex-direction:column;gap:8px;margin-bottom:14px;"></div>
      <div style="display:flex;gap:8px;">
        <input type="text" id="asRoleId" placeholder="Discord Role ID" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">
        <button class="btn btn-ghost" id="asRoleAdd">Add</button>
      </div>
      <span class="save-status" id="asRoleStatus"></span>
    </div>
  `);

  function renderIgnoreUsers(list) {
    const box = asCard.querySelector('#asUserList');
    box.innerHTML = '';
    if (!list.length) { box.appendChild(el(`<div class="soon-note">None ignored.</div>`)); return; }
    list.forEach(u => {
      const row = el(`
        <div style="display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:8px 12px;">
          ${u.avatar ? `<img src="${u.avatar}" style="width:24px;height:24px;border-radius:50%;">` : `<div style="width:24px;height:24px;border-radius:50%;background:var(--surface);"></div>`}
          <span style="flex:1;font-size:13.5px;">${escHtml(u.name)}</span>
          <button data-id="${u.id}" style="background:transparent;border:none;color:var(--muted-2);cursor:pointer;font-size:16px;">&times;</button>
        </div>
      `);
      row.querySelector('button').onclick = async (e) => {
        e.stopPropagation();
        const res = await api(`/api/guilds/${guildId}/antispam/ignore/user/${e.target.getAttribute('data-id')}`, { method: 'DELETE' });
        if (res.ok) { const data = await res.json(); renderIgnoreUsers(data.ignore_users); }
      };
      box.appendChild(row);
    });
  }

  function renderIgnoreRoles(list) {
    const box = asCard.querySelector('#asRoleList');
    box.innerHTML = '';
    if (!list.length) { box.appendChild(el(`<div class="soon-note">None ignored.</div>`)); return; }
    list.forEach(r => {
      const row = el(`
        <div style="display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:8px 12px;">
          <div style="width:10px;height:10px;border-radius:50%;background:${r.color};"></div>
          <span style="flex:1;font-size:13.5px;">${escHtml(r.name)}</span>
          <button data-id="${r.id}" style="background:transparent;border:none;color:var(--muted-2);cursor:pointer;font-size:16px;">&times;</button>
        </div>
      `);
      row.querySelector('button').onclick = async (e) => {
        e.stopPropagation();
        const res = await api(`/api/guilds/${guildId}/antispam/ignore/role/${e.target.getAttribute('data-id')}`, { method: 'DELETE' });
        if (res.ok) { const data = await res.json(); renderIgnoreRoles(data.ignore_roles); }
      };
      box.appendChild(row);
    });
  }

  renderIgnoreUsers(as_.ignore_users);
  renderIgnoreRoles(as_.ignore_roles);

  asCard.querySelector('#asUserAdd').onclick = async (e) => {
    e.stopPropagation();
    const input = asCard.querySelector('#asUserId');
    const status = asCard.querySelector('#asUserStatus');
    const id = input.value.trim();
    if (!id) return;
    status.textContent = 'Adding...'; status.className = 'save-status';
    const res = await api(`/api/guilds/${guildId}/antispam/ignore/user`, { method: 'POST', body: JSON.stringify({ id }) });
    const data = await res.json();
    if (res.ok) { status.textContent = ''; input.value = ''; renderIgnoreUsers(data.ignore_users); }
    else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
  };

  asCard.querySelector('#asRoleAdd').onclick = async (e) => {
    e.stopPropagation();
    const input = asCard.querySelector('#asRoleId');
    const status = asCard.querySelector('#asRoleStatus');
    const id = input.value.trim();
    if (!id) return;
    status.textContent = 'Adding...'; status.className = 'save-status';
    const res = await api(`/api/guilds/${guildId}/antispam/ignore/role`, { method: 'POST', body: JSON.stringify({ id }) });
    const data = await res.json();
    if (res.ok) { status.textContent = ''; input.value = ''; renderIgnoreRoles(data.ignore_roles); }
    else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
  };

  asCard.querySelector('#saveAs').onclick = async (e) => {
    e.stopPropagation();
    const status = asCard.querySelector('#asStatus');
    status.textContent = 'Saving...'; status.className = 'save-status';
    const body = {
      enabled: asCard.querySelector('#asEnabled').checked,
      trap_channel: asCard.querySelector('#asTrapChannel').value || null,
      log_channel: asCard.querySelector('#asLogChannel').value || null,
      punishment: asCard.querySelector('#asPunishment').value,
    };
    const res = await api(`/api/guilds/${guildId}/antispam`, { method: 'PATCH', body: JSON.stringify(body) });
    const data = await res.json();
    if (res.ok) {
      status.textContent = 'Saved.'; status.className = 'save-status ok';
      as_.enabled = data.enabled; as_.trap_channel = data.trap_channel;
      setBadge(asCard, data.enabled);
      asCard.querySelector('#asNoTrapNote').style.display = (data.enabled && !data.trap_channel) ? '' : 'none';
      const dot = sidebarNav.querySelector('[data-target="antispam"] .sidebar-dot');
      if (dot) dot.className = 'sidebar-dot ' + (data.enabled ? 'on' : 'off');
    }
    else { status.textContent = data.error || 'Failed to save — try again.'; status.className = 'save-status err'; asCard.querySelector('#asEnabled').checked = as_.enabled; }
  };

  // ---------------- Ticket System ----------------
  const catOptions = (selectedId) => categories.map(c => `<option value="${c.id}" ${selectedId === c.id ? 'selected' : ''}>${escHtml(c.name)}</option>`).join('');
  const chOptions = (selectedId) => channels.map(c => `<option value="${c.id}" ${selectedId === c.id ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('');
  const BUTTON_STYLE_OPTS = [['danger','Red'],['primary','Blurple'],['secondary','Gray'],['success','Green']];
  const BUTTON_STYLE_COLORS = { danger:'#da373c', primary:'#5865f2', secondary:'#4e5058', success:'#248046' };
  const styleOptions = (sel) => BUTTON_STYLE_OPTS.map(([v,l]) => `<option value="${v}" ${sel === v ? 'selected' : ''}>${l}</option>`).join('');

  function ticketFieldsHtml(cls, p) {
    p = p || { title:'Support Tickets', description:'Click the button below to open a support ticket.', welcome_message:'', category_id:null, log_channel_id:null, support_role_id:null, max_tickets:1, thumbnail:'', image:'', color:'8B0000', button_label:'Open Ticket', button_emoji:'', button_style:'danger', open_type:'button' };
    return `
      <div class="field">
        <label>Panel Title</label>
        <input type="text" class="${cls}Title" value="${escHtml(p.title)}">
      </div>
      <div class="field">
        <label>Panel Description</label>
        <textarea class="${cls}Desc" rows="2">${escHtml(p.description)}</textarea>
      </div>
      <div class="field">
        <label>Welcome Message (sent inside a new ticket)</label>
        <textarea class="${cls}Welcome" rows="2">${p.welcome_message}</textarea>
      </div>
      <div class="field-row">
        <div class="field"><label>Ticket Category</label>
          <select class="${cls}Category"><option value="">— None —</option>${catOptions(p.category_id)}</select>
        </div>
        <div class="field"><label>Log Channel</label>
          <select class="${cls}Log"><option value="">— None —</option>${chOptions(p.log_channel_id)}</select>
        </div>
      </div>
      <div class="field-row">
        <div class="field"><label>Support Role</label>
          <select class="${cls}Role"><option value="">— None —</option>${roleOptions(p.support_role_id)}</select>
        </div>
        <div class="field"><label>Max Open Tickets / User (1–5)</label>
          <input type="number" class="${cls}Max" min="1" max="5" value="${p.max_tickets}">
        </div>
      </div>
      <div class="custom-subhead" style="margin-top:8px;font-size:13.5px;">Appearance</div>
      <div class="field-row">
        <div class="field"><label>Thumbnail URL</label>
          <input type="url" class="${cls}Thumb" placeholder="https://example.com/icon.png" value="${p.thumbnail}">
        </div>
        <div class="field"><label>Banner URL</label>
          <input type="url" class="${cls}Banner" placeholder="https://example.com/banner.png" value="${p.image}">
        </div>
      </div>
      <div class="field">
        <label>Embed Color</label>
        <div style="display:flex;gap:10px;align-items:center;">
          <input type="color" class="${cls}ColorPick" value="#${p.color}" style="width:40px;height:40px;border:none;border-radius:8px;padding:0;background:none;cursor:pointer;">
          <input type="text" class="${cls}Color" value="${p.color}" maxlength="7" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'JetBrains Mono',monospace;font-size:13px;">
        </div>
      </div>
      <div class="custom-subhead" style="margin-top:8px;font-size:13.5px;">Open Control</div>
      <div class="field-row">
        <div class="field"><label>Open Type</label>
          <select class="${cls}OpenType">
            <option value="button" ${p.open_type === 'button' ? 'selected' : ''}>Button</option>
            <option value="dropdown" ${p.open_type === 'dropdown' ? 'selected' : ''}>Dropdown</option>
          </select>
        </div>
        <div class="field"><label>Button Style</label>
          <select class="${cls}Style">${styleOptions(p.button_style)}</select>
        </div>
      </div>
      <div class="field-row">
        <div class="field"><label>Button Label</label>
          <input type="text" class="${cls}Label" maxlength="80" value="${p.button_label}">
        </div>
        <div class="field"><label>Button Emoji (optional)</label>
          <input type="text" class="${cls}Emoji" placeholder="🎫" value="${p.button_emoji}">
        </div>
      </div>
    `;
  }

  function ticketPreviewHtml(cls) {
    return `
      <div class="tix-preview">
        <div class="tix-preview-banner ${cls}PrevBanner"></div>
        <div class="tix-preview-body ${cls}PrevBody">
          <div class="tix-preview-head">
            <img class="tix-preview-thumb ${cls}PrevThumb" style="display:none;">
            <div class="tix-preview-title ${cls}PrevTitle">Support Tickets</div>
          </div>
          <div class="tix-preview-desc ${cls}PrevDesc">Click the button below to open a support ticket.</div>
          <div class="tix-preview-btn ${cls}PrevBtn">🎫 Open Ticket</div>
        </div>
      </div>
      <div class="tix-preview-caption">Live preview — updates as you type</div>
    `;
  }

  function bindTicketFields(scope, cls) {
    const colorPick = scope.querySelector(`.${cls}ColorPick`);
    const colorText = scope.querySelector(`.${cls}Color`);
    colorPick.oninput = () => { colorText.value = colorPick.value.replace('#','').toUpperCase(); colorText.dispatchEvent(new Event('input')); };
    colorText.addEventListener('input', () => { const v = colorText.value.replace('#','').trim(); if (/^[0-9A-Fa-f]{6}$/.test(v)) colorPick.value = '#' + v; });
    attachEmojiPicker(scope.querySelector(`.${cls}Emoji`), guildEmojis);
    return {
      title: () => scope.querySelector(`.${cls}Title`).value,
      description: () => scope.querySelector(`.${cls}Desc`).value,
      welcome_message: () => scope.querySelector(`.${cls}Welcome`).value,
      category_id: () => scope.querySelector(`.${cls}Category`).value || null,
      log_channel_id: () => scope.querySelector(`.${cls}Log`).value || null,
      support_role_id: () => scope.querySelector(`.${cls}Role`).value || null,
      max_tickets: () => parseInt(scope.querySelector(`.${cls}Max`).value, 10),
      thumbnail: () => scope.querySelector(`.${cls}Thumb`).value,
      image: () => scope.querySelector(`.${cls}Banner`).value,
      color: () => scope.querySelector(`.${cls}Color`).value,
      open_type: () => scope.querySelector(`.${cls}OpenType`).value,
      button_style: () => scope.querySelector(`.${cls}Style`).value,
      button_label: () => scope.querySelector(`.${cls}Label`).value,
      button_emoji: () => scope.querySelector(`.${cls}Emoji`).value,
    };
  }

  function wireTicketPreview(scope, cls, f) {
    const banner = scope.querySelector(`.${cls}PrevBanner`);
    const body   = scope.querySelector(`.${cls}PrevBody`);
    const thumb  = scope.querySelector(`.${cls}PrevThumb`);
    const title  = scope.querySelector(`.${cls}PrevTitle`);
    const desc   = scope.querySelector(`.${cls}PrevDesc`);
    const btn    = scope.querySelector(`.${cls}PrevBtn`);
    function refresh() {
      title.textContent = f.title() || 'Support Tickets';
      desc.textContent = f.description() || 'Click the button below to open a support ticket.';
      const thumbUrl = f.thumbnail();
      if (thumbUrl) { thumb.src = thumbUrl; thumb.style.display = ''; thumb.onerror = () => { thumb.style.display = 'none'; }; }
      else { thumb.style.display = 'none'; }
      const bannerUrl = f.image();
      banner.style.backgroundImage = bannerUrl ? `url('${bannerUrl}')` : '';
      const color = '#' + (f.color() || '8B0000').replace('#','');
      body.style.borderLeftColor = /^#[0-9A-Fa-f]{6}$/.test(color) ? color : '#8B0000';
      btn.style.background = BUTTON_STYLE_COLORS[f.button_style()] || BUTTON_STYLE_COLORS.danger;
      btn.textContent = (f.button_emoji() ? f.button_emoji() + ' ' : '') + (f.button_label() || 'Open Ticket');
    }
    scope.querySelectorAll(`.${cls}Title, .${cls}Desc, .${cls}Thumb, .${cls}Banner, .${cls}Color, .${cls}Style, .${cls}Label, .${cls}Emoji`).forEach(inp => {
      inp.addEventListener('input', refresh);
    });
    refresh();
  }

  const tixBadge = tix.panels.length ? `${tix.panels.length} panel${tix.panels.length === 1 ? '' : 's'}` : 'No panels yet';

  const tabsHtml = `<div class="tix-tabs">` +
    tix.panels.map((p, idx) => `<button class="tix-tab" data-tab="ex${idx}"><span class="tix-dot ${p.is_live ? 'on' : 'off'}"></span>${p.id}</button>`).join('') +
    `<button class="tix-tab tix-tab-new" data-tab="new">+ New Panel</button></div>`;

  const existingPanes = tix.panels.map((p, idx) => `
    <div class="tix-pane" data-pane="ex${idx}">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:18px;flex-wrap:wrap;">
        <span class="mono" style="font-size:13px;color:var(--gold);">${p.id}</span>
        ${p.is_live ? `<span class="status-badge on" style="font-size:10px;">Live${p.post_channel_name ? ' in #' + p.post_channel_name : ''}</span>` : `<span class="status-badge off" style="font-size:10px;">Not posted</span>`}
        ${p.types_count ? `<span class="soon-note" style="margin:0;">${p.types_count} ticket type${p.types_count === 1 ? '' : 's'} via /tickettype</span>` : ''}
      </div>
      <div class="tix-layout">
        <div>${ticketPreviewHtml('ex' + idx)}</div>
        <div>
          ${ticketFieldsHtml('ex' + idx, p)}
          <div class="save-row">
            <button class="btn btn-primary exSave" data-idx="${idx}">Save Settings</button>
            <span class="save-status exStatus" data-idx="${idx}"></span>
          </div>
          <div class="custom-subhead" style="margin-top:24px;font-size:13.5px;">Post / Move This Panel</div>
          <div class="custom-subnote">Sends this panel's current message to the channel below — updates it in place if it's still there, otherwise posts a fresh one.</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
            <select class="exPostChannel" data-idx="${idx}" style="flex:1;min-width:180px;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">
              <option value="">— Pick a channel —</option>${chOptions(p.post_channel_id)}
            </select>
            <button class="btn btn-gold exPost" data-idx="${idx}">Post to Channel</button>
          </div>
          <span class="save-status exPostStatus" data-idx="${idx}"></span>
        </div>
      </div>
    </div>
  `).join('');

  const newPane = `
    <div class="tix-pane" data-pane="new">
      <div class="custom-subnote" style="margin-bottom:18px;">Give it a short ID (e.g. <span class="mono">support</span>), configure how it looks, pick a channel, and post it.</div>
      <div class="tix-layout">
        <div>${ticketPreviewHtml('new')}</div>
        <div>
          <div class="field">
            <label>Panel ID</label>
            <input type="text" id="newPanelId" placeholder="support" maxlength="32">
          </div>
          ${ticketFieldsHtml('new', null)}
          <div class="field">
            <label>Post In Channel</label>
            <select id="newPostChannel"><option value="">— Pick a channel —</option>${chOptions(null)}</select>
          </div>
          <div class="save-row">
            <button class="btn btn-gold" id="newPost">Create &amp; Post Panel</button>
            <span class="save-status" id="newPostStatus"></span>
          </div>
        </div>
      </div>
    </div>
  `;

  const tixBody = tabsHtml + `<div class="tix-panes">` + existingPanes + newPane + `</div>`;

  const tixCard = makePanelPage('tickets', '<svg viewBox="0 0 24 24" fill="none" stroke="#a80f2c" stroke-width="1.6"><rect x="4" y="5" width="16" height="14" rx="2"/><path d="M4 10h16"/></svg>', 'Ticket System', 'Support panels, categories, staff roles', tixBadge, tixBody);

  // ---- tab switching ----
  const tixTabBtns = tixCard.querySelectorAll('.tix-tab');
  const tixPanes = tixCard.querySelectorAll('.tix-pane');
  function showTixTab(name) {
    tixTabBtns.forEach(b => b.classList.toggle('active', b.getAttribute('data-tab') === name));
    tixPanes.forEach(p => p.classList.toggle('active', p.getAttribute('data-pane') === name));
  }
  tixTabBtns.forEach(b => { b.onclick = (e) => { e.stopPropagation(); showTixTab(b.getAttribute('data-tab')); }; });
  showTixTab(tix.panels.length ? 'ex0' : 'new');

  // ---- existing panels: fields, preview, save, post ----
  tixCard.querySelectorAll('[data-pane^="ex"]').forEach((pane, idx) => {
    const panelId = tix.panels[idx].id;
    const f = bindTicketFields(pane, 'ex' + idx);
    wireTicketPreview(pane, 'ex' + idx, f);

    pane.querySelector('.exSave').onclick = async (e) => {
      e.stopPropagation();
      const status = pane.querySelector('.exStatus');
      status.textContent = 'Saving...'; status.className = 'save-status exStatus';
      const body = {
        title: f.title(), description: f.description(), welcome_message: f.welcome_message(),
        category_id: f.category_id(), log_channel_id: f.log_channel_id(), support_role_id: f.support_role_id(),
        max_tickets: f.max_tickets(), thumbnail: f.thumbnail(), image: f.image(), color: f.color(),
        open_type: f.open_type(), button_style: f.button_style(), button_label: f.button_label(), button_emoji: f.button_emoji(),
      };
      const res = await api(`/api/guilds/${guildId}/tickets/${panelId}`, { method: 'PATCH', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { status.textContent = 'Saved — live panel message updated too.'; status.className = 'save-status exStatus ok'; }
      else { status.textContent = data.error || 'Failed to save — try again.'; status.className = 'save-status exStatus err'; }
    };

    pane.querySelector('.exPost').onclick = async (e) => {
      e.stopPropagation();
      const status = pane.querySelector('.exPostStatus');
      const channelSel = pane.querySelector('.exPostChannel');
      if (!channelSel.value) { status.textContent = 'Pick a channel first.'; status.className = 'save-status exPostStatus err'; return; }
      status.textContent = 'Posting...'; status.className = 'save-status exPostStatus';
      const body = {
        panel_id: panelId, post_channel_id: channelSel.value,
        title: f.title(), description: f.description(), welcome_message: f.welcome_message(),
        category_id: f.category_id(), log_channel_id: f.log_channel_id(), support_role_id: f.support_role_id(),
        max_tickets: f.max_tickets(), thumbnail: f.thumbnail(), image: f.image(), color: f.color(),
        open_type: f.open_type(), button_style: f.button_style(), button_label: f.button_label(), button_emoji: f.button_emoji(),
      };
      const res = await api(`/api/guilds/${guildId}/tickets`, { method: 'POST', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { status.textContent = 'Posted.'; status.className = 'save-status exPostStatus ok'; setTimeout(() => renderGuildEditor(guildId, me), 700); }
      else { status.textContent = data.error || 'Failed to post — try again.'; status.className = 'save-status exPostStatus err'; }
    };
  });

  // ---- new panel: fields, preview, create ----
  (function bindNewPanel() {
    const newPaneEl = tixCard.querySelector('[data-pane="new"]');
    const f = bindTicketFields(newPaneEl, 'new');
    wireTicketPreview(newPaneEl, 'new', f);
    newPaneEl.querySelector('#newPost').onclick = async (e) => {
      e.stopPropagation();
      const status = newPaneEl.querySelector('#newPostStatus');
      const idInput = newPaneEl.querySelector('#newPanelId');
      const channelSel = newPaneEl.querySelector('#newPostChannel');
      if (!idInput.value.trim()) { status.textContent = 'Give the panel an ID.'; status.className = 'save-status err'; return; }
      if (!channelSel.value) { status.textContent = 'Pick a channel to post in.'; status.className = 'save-status err'; return; }
      status.textContent = 'Posting...'; status.className = 'save-status';
      const body = {
        panel_id: idInput.value.trim(), post_channel_id: channelSel.value,
        title: f.title(), description: f.description(), welcome_message: f.welcome_message(),
        category_id: f.category_id(), log_channel_id: f.log_channel_id(), support_role_id: f.support_role_id(),
        max_tickets: f.max_tickets(), thumbnail: f.thumbnail(), image: f.image(), color: f.color(),
        open_type: f.open_type(), button_style: f.button_style(), button_label: f.button_label(), button_emoji: f.button_emoji(),
      };
      const res = await api(`/api/guilds/${guildId}/tickets`, { method: 'POST', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { status.textContent = 'Posted! Reloading...'; status.className = 'save-status ok'; setTimeout(() => renderGuildEditor(guildId, me), 700); }
      else { status.textContent = data.error || 'Failed to post — try again.'; status.className = 'save-status err'; }
    };
  })();

  // ---------------- Message Components ----------------
  const RESPONSE_STYLE_COLORS = { primary:'#5865f2', secondary:'#4e5058', success:'#248046', danger:'#da373c' };
  const RESPONSE_STYLE_OPTS = [['secondary','Gray'],['primary','Blurple'],['success','Green'],['danger','Red']];
  const responseStyleOptions = (sel) => RESPONSE_STYLE_OPTS.map(([v,l]) => `<option value="${v}" ${sel === v ? 'selected' : ''}>${l}</option>`).join('');

  function componentFieldsHtml(cls, c) {
    c = c || { title:'', description:'', thumbnail:'', image:'', color:'8B0000' };
    return `
      <div class="field">
        <label>Title (optional)</label>
        <input type="text" class="${cls}Title" maxlength="256" value="${escHtml(c.title)}">
      </div>
      <div class="field">
        <label>Description</label>
        <textarea class="${cls}Desc" rows="3">${escHtml(c.description)}</textarea>
      </div>
      <div class="field-row">
        <div class="field"><label>Thumbnail URL</label>
          <input type="url" class="${cls}Thumb" placeholder="https://example.com/icon.png" value="${c.thumbnail}">
        </div>
        <div class="field"><label>Banner URL</label>
          <input type="url" class="${cls}Banner" placeholder="https://example.com/banner.png" value="${c.image}">
        </div>
      </div>
      <div class="field">
        <label>Accent Color</label>
        <div style="display:flex;gap:10px;align-items:center;">
          <input type="color" class="${cls}ColorPick" value="#${c.color}" style="width:40px;height:40px;border:none;border-radius:8px;padding:0;background:none;cursor:pointer;">
          <input type="text" class="${cls}Color" value="${c.color}" maxlength="7" style="flex:1;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'JetBrains Mono',monospace;font-size:13px;">
        </div>
      </div>
    `;
  }

  function componentPreviewHtml(cls) {
    return `
      <div class="tix-preview">
        <div class="tix-preview-banner ${cls}PrevBanner"></div>
        <div class="tix-preview-body ${cls}PrevBody">
          <div class="tix-preview-head">
            <img class="tix-preview-thumb ${cls}PrevThumb" style="display:none;">
            <div class="tix-preview-title ${cls}PrevTitle"></div>
          </div>
          <div class="tix-preview-desc ${cls}PrevDesc">Nothing set yet.</div>
          <div class="${cls}PrevButtons" style="display:flex;flex-wrap:wrap;gap:6px;"></div>
        </div>
      </div>
      <div class="tix-preview-caption">Live preview — updates as you type</div>
    `;
  }

  function bindComponentFields(scope, cls) {
    const colorPick = scope.querySelector(`.${cls}ColorPick`);
    const colorText = scope.querySelector(`.${cls}Color`);
    colorPick.oninput = () => { colorText.value = colorPick.value.replace('#','').toUpperCase(); colorText.dispatchEvent(new Event('input')); };
    colorText.addEventListener('input', () => { const v = colorText.value.replace('#','').trim(); if (/^[0-9A-Fa-f]{6}$/.test(v)) colorPick.value = '#' + v; });
    return {
      title: () => scope.querySelector(`.${cls}Title`).value,
      description: () => scope.querySelector(`.${cls}Desc`).value,
      thumbnail: () => scope.querySelector(`.${cls}Thumb`).value,
      image: () => scope.querySelector(`.${cls}Banner`).value,
      color: () => scope.querySelector(`.${cls}Color`).value,
    };
  }

  function componentButtonPreviewHtml(btn) {
    if (btn.kind === 'link') {
      return `<span style="display:inline-flex;align-items:center;gap:5px;padding:7px 12px;border-radius:5px;font-size:12px;font-weight:600;border:1px solid var(--line-2);color:var(--ink);">${btn.emoji ? escHtml(btn.emoji) + ' ' : ''}${escHtml(btn.label)} &#8599;</span>`;
    }
    const bg = RESPONSE_STYLE_COLORS[btn.style] || RESPONSE_STYLE_COLORS.secondary;
    return `<span style="display:inline-flex;align-items:center;gap:5px;padding:7px 12px;border-radius:5px;font-size:12px;font-weight:600;color:#fff;background:${bg};">${btn.emoji ? escHtml(btn.emoji) + ' ' : ''}${escHtml(btn.label)}</span>`;
  }

  function wireComponentPreview(scope, cls, f, getButtons) {
    const banner = scope.querySelector(`.${cls}PrevBanner`);
    const body   = scope.querySelector(`.${cls}PrevBody`);
    const thumb  = scope.querySelector(`.${cls}PrevThumb`);
    const title  = scope.querySelector(`.${cls}PrevTitle`);
    const desc   = scope.querySelector(`.${cls}PrevDesc`);
    const btnsEl = scope.querySelector(`.${cls}PrevButtons`);
    function refresh() {
      const t = f.title();
      title.textContent = t; title.style.display = t ? '' : 'none';
      desc.textContent = f.description() || 'Nothing set yet.';
      const thumbUrl = f.thumbnail();
      if (thumbUrl) { thumb.src = thumbUrl; thumb.style.display = ''; thumb.onerror = () => { thumb.style.display = 'none'; }; }
      else { thumb.style.display = 'none'; }
      const bannerUrl = f.image();
      banner.style.backgroundImage = bannerUrl ? `url('${bannerUrl}')` : '';
      const color = '#' + (f.color() || '8B0000').replace('#','');
      body.style.borderLeftColor = /^#[0-9A-Fa-f]{6}$/.test(color) ? color : '#8B0000';
      const buttons = getButtons ? getButtons() : [];
      btnsEl.innerHTML = buttons.length ? buttons.map(componentButtonPreviewHtml).join('') : '';
    }
    scope.querySelectorAll(`.${cls}Title, .${cls}Desc, .${cls}Thumb, .${cls}Banner, .${cls}Color`).forEach(inp => inp.addEventListener('input', refresh));
    refresh();
    return refresh;
  }

  function buttonManagerHtml(cls, buttons, maxButtons) {
    const rows = buttons.map(b => `
      <div style="display:flex;align-items:center;gap:10px;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:9px 12px;">
        <span style="flex:1;font-size:12.5px;">${escHtml(b.description)}</span>
        <button class="btnRemove" data-idx="${b.index}" style="background:transparent;border:none;color:var(--muted-2);cursor:pointer;font-size:16px;">&times;</button>
      </div>
    `).join('');
    return `
      <div class="${cls}ButtonSection">
      <div class="custom-subhead" style="margin-top:8px;font-size:13.5px;">Buttons <span class="soon-note" style="margin:0;display:inline;">(${buttons.length}/${maxButtons})</span></div>
      <div class="${cls}BtnList" style="display:flex;flex-direction:column;gap:8px;margin-bottom:16px;">${rows || `<div class="soon-note">No buttons yet — add one below.</div>`}</div>
      <div style="display:flex;gap:8px;margin-bottom:12px;">
        <button type="button" class="${cls}KindBtn" data-kind="link" style="flex:1;">+ Link Button</button>
        <button type="button" class="${cls}KindBtn" data-kind="response" style="flex:1;">+ Response Button</button>
      </div>
      <div class="${cls}LinkForm" style="display:none;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:16px;margin-bottom:12px;">
        <div class="field-row">
          <div class="field"><label>Label</label><input type="text" class="${cls}LinkLabel" maxlength="80" placeholder="Visit Website"></div>
          <div class="field"><label>Emoji (optional)</label><input type="text" class="${cls}LinkEmoji" placeholder="🔗"></div>
        </div>
        <div class="field"><label>URL</label><input type="url" class="${cls}LinkUrl" placeholder="https://example.com"></div>
        <button type="button" class="btn btn-primary btn-sm ${cls}LinkAdd">Add Link Button</button>
        <span class="save-status ${cls}LinkStatus"></span>
      </div>
      <div class="${cls}RespForm" style="display:none;background:var(--surface-2);border:1px solid var(--line);border-radius:8px;padding:16px;margin-bottom:12px;">
        <div class="field-row">
          <div class="field"><label>Label</label><input type="text" class="${cls}RespLabel" maxlength="80" placeholder="More Info"></div>
          <div class="field"><label>Emoji (optional)</label><input type="text" class="${cls}RespEmoji" placeholder="💬"></div>
        </div>
        <div class="field"><label>Button Style</label><select class="${cls}RespStyle">${responseStyleOptions('secondary')}</select></div>
        <div class="field"><label>Response Title</label><input type="text" class="${cls}RespTitle" maxlength="256" placeholder="Shown when clicked"></div>
        <div class="field"><label>Response Description</label><textarea class="${cls}RespDesc" rows="2"></textarea></div>
        <div class="field-row">
          <div class="field"><label>Response Thumbnail (optional)</label><input type="url" class="${cls}RespThumb"></div>
          <div class="field"><label>Response Banner (optional)</label><input type="url" class="${cls}RespBanner"></div>
        </div>
        <button type="button" class="btn btn-primary btn-sm ${cls}RespAdd">Add Response Button</button>
        <span class="save-status ${cls}RespStatus"></span>
      </div>
      </div>
    `;
  }

  function bindButtonManager(scope, cls, guildIdRef, componentIdRef, onChanged) {
    const linkBtn = scope.querySelector(`.${cls}KindBtn[data-kind="link"]`);
    const respBtn = scope.querySelector(`.${cls}KindBtn[data-kind="response"]`);
    const linkForm = scope.querySelector(`.${cls}LinkForm`);
    const respForm = scope.querySelector(`.${cls}RespForm`);
    if (linkBtn) linkBtn.onclick = (e) => { e.stopPropagation(); linkForm.style.display = linkForm.style.display === 'none' ? '' : 'none'; respForm.style.display = 'none'; };
    if (respBtn) respBtn.onclick = (e) => { e.stopPropagation(); respForm.style.display = respForm.style.display === 'none' ? '' : 'none'; linkForm.style.display = 'none'; };
    attachEmojiPicker(scope.querySelector(`.${cls}LinkEmoji`), guildEmojis);
    attachEmojiPicker(scope.querySelector(`.${cls}RespEmoji`), guildEmojis);

    const linkAdd = scope.querySelector(`.${cls}LinkAdd`);
    if (linkAdd) linkAdd.onclick = async (e) => {
      e.stopPropagation();
      const status = scope.querySelector(`.${cls}LinkStatus`);
      status.textContent = 'Adding...'; status.className = 'save-status';
      const body = {
        kind: 'link',
        label: scope.querySelector(`.${cls}LinkLabel`).value,
        url: scope.querySelector(`.${cls}LinkUrl`).value,
        emoji: scope.querySelector(`.${cls}LinkEmoji`).value,
      };
      const res = await api(`/api/guilds/${guildIdRef}/components/${componentIdRef()}/buttons`, { method: 'POST', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { onChanged(data); }
      else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
    };

    const respAdd = scope.querySelector(`.${cls}RespAdd`);
    if (respAdd) respAdd.onclick = async (e) => {
      e.stopPropagation();
      const status = scope.querySelector(`.${cls}RespStatus`);
      status.textContent = 'Adding...'; status.className = 'save-status';
      const body = {
        kind: 'response',
        label: scope.querySelector(`.${cls}RespLabel`).value,
        emoji: scope.querySelector(`.${cls}RespEmoji`).value,
        style: scope.querySelector(`.${cls}RespStyle`).value,
        response_title: scope.querySelector(`.${cls}RespTitle`).value,
        response_description: scope.querySelector(`.${cls}RespDesc`).value,
        response_thumbnail: scope.querySelector(`.${cls}RespThumb`).value,
        response_banner: scope.querySelector(`.${cls}RespBanner`).value,
      };
      const res = await api(`/api/guilds/${guildIdRef}/components/${componentIdRef()}/buttons`, { method: 'POST', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { onChanged(data); }
      else { status.textContent = data.error || 'Failed to add.'; status.className = 'save-status err'; }
    };

    scope.querySelectorAll(`.${cls}BtnList .btnRemove`).forEach(btn => {
      btn.onclick = async (e) => {
        e.stopPropagation();
        const idx = btn.getAttribute('data-idx');
        const res = await api(`/api/guilds/${guildIdRef}/components/${componentIdRef()}/buttons/${idx}`, { method: 'DELETE' });
        const data = await res.json();
        if (res.ok) onChanged(data);
      };
    });
  }

  const compsBadge = comps.components.length ? `${comps.components.length} message${comps.components.length === 1 ? '' : 's'}` : 'No messages yet';

  const compTabsHtml = `<div class="tix-tabs">` +
    comps.components.map((c, idx) => `<button class="tix-tab" data-tab="comp${idx}"><span class="tix-dot ${c.is_live ? 'on' : 'off'}"></span>${c.id}</button>`).join('') +
    `<button class="tix-tab tix-tab-new" data-tab="compnew">+ New Message</button></div>`;

  const compExistingPanes = comps.components.map((c, idx) => `
    <div class="tix-pane" data-pane="comp${idx}">
      <div style="display:flex;align-items:center;gap:10px;margin-bottom:18px;flex-wrap:wrap;">
        <span class="mono" style="font-size:13px;color:var(--gold);">${c.id}</span>
        ${c.is_live ? `<span class="status-badge on" style="font-size:10px;">Live${c.post_channel_name ? ' in #' + c.post_channel_name : ''}</span>` : `<span class="status-badge off" style="font-size:10px;">Not posted</span>`}
      </div>
      <div class="tix-layout">
        <div>${componentPreviewHtml('cx' + idx)}</div>
        <div>
          ${componentFieldsHtml('cx' + idx, c)}
          <div class="save-row">
            <button class="btn btn-primary cxSave" data-idx="${idx}">Save Settings</button>
            <span class="save-status cxStatus" data-idx="${idx}"></span>
          </div>
          <div class="custom-divider"></div>
          ${buttonManagerHtml('cx' + idx, c.buttons, comps.max_buttons)}
          <div class="custom-subhead" style="margin-top:24px;font-size:13.5px;">Post / Move This Message</div>
          <div class="custom-subnote">Sends this message's current content to the channel below — updates it in place if it's still there, otherwise posts a fresh one.</div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
            <select class="cxPostChannel" data-idx="${idx}" style="flex:1;min-width:180px;background:var(--surface-2);border:1px solid var(--line);border-radius:6px;padding:10px 12px;color:var(--ink);font-family:'Outfit',sans-serif;font-size:14px;">
              <option value="">— Pick a channel —</option>${chOptions(c.post_channel_id)}
            </select>
            <button class="btn btn-gold cxPost" data-idx="${idx}">Post to Channel</button>
          </div>
          <span class="save-status cxPostStatus" data-idx="${idx}"></span>
        </div>
      </div>
    </div>
  `).join('');

  const compNewPane = `
    <div class="tix-pane" data-pane="compnew">
      <div class="custom-subnote" style="margin-bottom:18px;">Give it a short ID (e.g. <span class="mono">rules</span>), write your message, pick a channel, and post it. Buttons can be added once it's created.</div>
      <div class="tix-layout">
        <div>${componentPreviewHtml('cnew')}</div>
        <div>
          <div class="field">
            <label>Message ID</label>
            <input type="text" id="compNewId" placeholder="rules" maxlength="32">
          </div>
          ${componentFieldsHtml('cnew', null)}
          <div class="field">
            <label>Post In Channel</label>
            <select id="compNewPostChannel"><option value="">— Pick a channel —</option>${chOptions(null)}</select>
          </div>
          <div class="save-row">
            <button class="btn btn-gold" id="compNewPost">Create &amp; Post Message</button>
            <span class="save-status" id="compNewPostStatus"></span>
          </div>
        </div>
      </div>
    </div>
  `;

  const compBody = compTabsHtml + `<div class="tix-panes">` + compExistingPanes + compNewPane + `</div>`;

  const compCard = makePanelPage('components', '<svg viewBox="0 0 24 24" fill="none" stroke="#a80f2c" stroke-width="1.6"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M9 9h6M9 13h6M9 17h3"/></svg>', 'Message Components', 'Custom messages with link &amp; response buttons', compsBadge, compBody);

  // ---- tab switching ----
  const compTabBtns = compCard.querySelectorAll('.tix-tab');
  const compPanes = compCard.querySelectorAll('.tix-pane');
  function showCompTab(name) {
    compTabBtns.forEach(b => b.classList.toggle('active', b.getAttribute('data-tab') === name));
    compPanes.forEach(p => p.classList.toggle('active', p.getAttribute('data-pane') === name));
  }
  compTabBtns.forEach(b => { b.onclick = (e) => { e.stopPropagation(); showCompTab(b.getAttribute('data-tab')); }; });
  showCompTab(comps.components.length ? 'comp0' : 'compnew');

  // ---- existing messages: fields, preview, buttons, save, post ----
  compCard.querySelectorAll('[data-pane^="comp"]:not([data-pane="compnew"])').forEach((pane, idx) => {
    const componentId = comps.components[idx].id;
    let currentButtons = comps.components[idx].buttons;
    const f = bindComponentFields(pane, 'cx' + idx);
    const refreshPreview = wireComponentPreview(pane, 'cx' + idx, f, () => currentButtons);

    function rebindButtons() {
      bindButtonManager(pane, 'cx' + idx, guildId, () => componentId, (data) => {
        const updated = data.components.find(c => c.id === componentId);
        currentButtons = updated ? updated.buttons : [];
        const section = pane.querySelector(`.cx${idx}ButtonSection`);
        section.outerHTML = buttonManagerHtml('cx' + idx, currentButtons, comps.max_buttons);
        rebindButtons();
        refreshPreview();
      });
    }
    rebindButtons();

    pane.querySelector('.cxSave').onclick = async (e) => {
      e.stopPropagation();
      const status = pane.querySelector('.cxStatus');
      status.textContent = 'Saving...'; status.className = 'save-status cxStatus';
      const body = { title: f.title(), description: f.description(), thumbnail: f.thumbnail(), image: f.image(), color: f.color() };
      const res = await api(`/api/guilds/${guildId}/components/${componentId}`, { method: 'PATCH', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { status.textContent = 'Saved — live message updated too.'; status.className = 'save-status cxStatus ok'; }
      else { status.textContent = data.error || 'Failed to save — try again.'; status.className = 'save-status cxStatus err'; }
    };

    pane.querySelector('.cxPost').onclick = async (e) => {
      e.stopPropagation();
      const status = pane.querySelector('.cxPostStatus');
      const channelSel = pane.querySelector('.cxPostChannel');
      if (!channelSel.value) { status.textContent = 'Pick a channel first.'; status.className = 'save-status cxPostStatus err'; return; }
      status.textContent = 'Posting...'; status.className = 'save-status cxPostStatus';
      const body = { component_id: componentId, post_channel_id: channelSel.value, title: f.title(), description: f.description(), thumbnail: f.thumbnail(), image: f.image(), color: f.color() };
      const res = await api(`/api/guilds/${guildId}/components`, { method: 'POST', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { status.textContent = 'Posted.'; status.className = 'save-status cxPostStatus ok'; setTimeout(() => renderGuildEditor(guildId, me), 700); }
      else { status.textContent = data.error || 'Failed to post — try again.'; status.className = 'save-status cxPostStatus err'; }
    };
  });

  // ---- new message: fields, preview, create (buttons added after creation) ----
  (function bindNewComponent() {
    const newPaneEl = compCard.querySelector('[data-pane="compnew"]');
    const f = bindComponentFields(newPaneEl, 'cnew');
    wireComponentPreview(newPaneEl, 'cnew', f, () => []);
    newPaneEl.querySelector('#compNewPost').onclick = async (e) => {
      e.stopPropagation();
      const status = newPaneEl.querySelector('#compNewPostStatus');
      const idInput = newPaneEl.querySelector('#compNewId');
      const channelSel = newPaneEl.querySelector('#compNewPostChannel');
      if (!idInput.value.trim()) { status.textContent = 'Give the message an ID.'; status.className = 'save-status err'; return; }
      if (!channelSel.value) { status.textContent = 'Pick a channel to post in.'; status.className = 'save-status err'; return; }
      status.textContent = 'Posting...'; status.className = 'save-status';
      const body = { component_id: idInput.value.trim(), post_channel_id: channelSel.value, title: f.title(), description: f.description(), thumbnail: f.thumbnail(), image: f.image(), color: f.color() };
      const res = await api(`/api/guilds/${guildId}/components`, { method: 'POST', body: JSON.stringify(body) });
      const data = await res.json();
      if (res.ok) { status.textContent = 'Posted! Reloading...'; status.className = 'save-status ok'; setTimeout(() => renderGuildEditor(guildId, me), 700); }
      else { status.textContent = data.error || 'Failed to post — try again.'; status.className = 'save-status err'; }
    };
  })();

  if (vfData) {
    // ---------------- Verification ----------------
    let vf = vfData;
    const VF_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="#f5a623" stroke-width="1.6"><path d="M9 12l2 2 4-4M7.5 3.5L12 2l4.5 1.5L18 8l-1 8-5 4-5-4-1-8z"/></svg>';
    const vfChannelOptions = (selectedId) => '<option value="">— Not set —</option>' + channels.map(c => `<option value="${c.id}" ${selectedId === c.id ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('');
    const vfRoleOptions = (selectedId) => '<option value="">— Not set —</option>' + roles.map(r => {
      const bad = r.assignable === false;
      const isSel = selectedId === r.id;
      return `<option value="${r.id}" ${isSel ? 'selected' : ''} ${bad && !isSel ? 'disabled' : ''}>@${escHtml(r.name)}${bad ? ' — bot can’t assign (above its role / managed)' : ''}</option>`;
    }).join('');

    const vfCard = makePanelPage('verification', VF_SVG, 'Verification', 'Captcha gate — new members must pass a DM captcha to unlock the server', vf.enabled, `
      <div class="vf-stats" id="vfStats"></div>
      <div class="vf-layout">
        <div class="vf-main">
          <div class="vf-section-title">Setup checklist</div>
          <div class="vf-checks" id="vfChecks"></div>

          <div class="vf-section-title">Configuration</div>
          <div class="field">
            <label>Enabled</label>
            <label class="toggle"><input type="checkbox" id="vfEnabled" ${vf.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
            <div class="soon-note">While on, every new human member gets the Unverified role the moment they join. Existing members are never touched.</div>
          </div>
          <div class="field">
            <label>Verification Channel</label>
            <select id="vfChannel">${vfChannelOptions(vf.channel_id)}</select>
            <div class="soon-note">Where the Verify button gets posted.</div>
          </div>
          <div class="field-row">
            <div class="field">
              <label>Unverified Role</label>
              <select id="vfUnverified">${vfRoleOptions(vf.unverified_role_id)}</select>
              <div class="soon-note">Given automatically on join.</div>
            </div>
            <div class="field">
              <label>Verified Role</label>
              <select id="vfVerified">${vfRoleOptions(vf.verified_role_id)}</select>
              <div class="soon-note">Given once the captcha is solved.</div>
            </div>
          </div>
          <div class="field">
            <label>Log Channel (optional)</label>
            <select id="vfLog">${vfChannelOptions(vf.log_channel_id)}</select>
            <div class="soon-note">Every successful verification is logged here.</div>
          </div>

          <div class="vf-section-title" style="margin-top:30px;">Messages</div>
          <div class="field">
            <label>Panel Title</label>
            <input type="text" id="vfTitle" maxlength="${vf.limits.panel_title}" placeholder="${escHtml(vf.defaults.panel_title)}" value="${escHtml(vf.panel_title)}">
            <div class="soon-note">Leave empty to use the default title.</div>
          </div>
          <div class="field">
            <label>Panel Message</label>
            <textarea id="vfPanelMsg" rows="4" maxlength="${vf.limits.panel_message}">${escHtml(vf.panel_message)}</textarea>
            <div class="vf-counter"><span id="vfPanelCount"></span><button type="button" class="vf-link-btn" id="vfPanelReset">Reset to default</button></div>
          </div>
          <div class="field">
            <label>Result Message</label>
            <textarea id="vfResultMsg" rows="3" maxlength="${vf.limits.result_message}">${escHtml(vf.result_message)}</textarea>
            <div class="vf-counter"><span id="vfResultCount"></span><button type="button" class="vf-link-btn" id="vfResultReset">Reset to default</button></div>
          </div>

          <div class="vf-actions">
            <button class="btn btn-primary" id="vfSave">Save Changes</button>
            <button class="btn btn-ghost" id="vfPost">Save &amp; Post Panel</button>
            <span class="save-status" id="vfStatus"></span>
          </div>

          <div class="vf-tip">
            <b>How it works.</b> A new member gets the Unverified role, clicks <b>Verify</b> in the channel above, and the bot DMs them a captcha image. Solving it swaps Unverified for Verified.
            Members need <b>Direct Messages from server members</b> enabled to receive the code.<br><br>
            <b>Recommended setup.</b> In Discord, hide every channel from the Unverified role except the verification channel, and give the Verified role access to the rest of the server.
            The bot’s own role must sit <b>above</b> both roles in Server Settings → Roles.
          </div>
        </div>

        <div class="vf-side">
          <div>
            <div class="vf-section-title">Verify panel</div>
            <div class="vf-embed">
              <div class="vf-embed-title" id="vfPrevTitle"></div>
              <div class="vf-embed-desc" id="vfPrevDesc"></div>
              <div class="vf-embed-btn">Verify</div>
            </div>
            <div class="vf-caption">Live preview — updates as you type</div>
          </div>
          <div>
            <div class="vf-section-title">Result card</div>
            <div class="vf-embed">
              <div class="vf-embed-title" id="vfResTitle"></div>
              <div class="vf-embed-fields">
                <div class="vf-embed-field"><div class="vf-embed-field-name">Username</div><div class="vf-embed-field-value" id="vfResUser"></div></div>
                <div class="vf-embed-field"><div class="vf-embed-field-name">Status</div><div class="vf-embed-field-value">✅ Verified</div></div>
                <div class="vf-embed-field wide"><div class="vf-embed-field-name">Verification Time</div><div class="vf-embed-field-value" id="vfResTime"></div></div>
                <div class="vf-embed-field wide"><div class="vf-embed-field-name">Message</div><div class="vf-embed-field-value" id="vfResMsg"></div></div>
              </div>
            </div>
            <div class="vf-caption">Shown to the member after they finish the captcha</div>
          </div>
        </div>
      </div>
    `);

    const vfEls = {
      enabled: vfCard.querySelector('#vfEnabled'),
      channel: vfCard.querySelector('#vfChannel'),
      unverified: vfCard.querySelector('#vfUnverified'),
      verified: vfCard.querySelector('#vfVerified'),
      log: vfCard.querySelector('#vfLog'),
      title: vfCard.querySelector('#vfTitle'),
      panelMsg: vfCard.querySelector('#vfPanelMsg'),
      resultMsg: vfCard.querySelector('#vfResultMsg'),
      status: vfCard.querySelector('#vfStatus'),
      save: vfCard.querySelector('#vfSave'),
      post: vfCard.querySelector('#vfPost'),
    };

    function vfMd(text) {
      return escHtml(text).replace(/[*][*]([^*]+)[*][*]/g, '<b>$1</b>').split(String.fromCharCode(10)).join('<br>');
    }
    function vfIconHtml() {
      return vf.icon_url ? `<img src="${escHtml(vf.icon_url)}" alt="">` : `<span>${vf.icon_fallback}</span>`;
    }

    function vfRenderStats() {
      const fmt = (n) => (n === null || n === undefined) ? '—' : String(n);
      vfCard.querySelector('#vfStats').innerHTML = `
        <div class="vf-stat"><div class="vf-stat-label">Status</div><div class="vf-stat-value ${vf.enabled ? 'on' : 'off'}">${vf.enabled ? 'Active' : 'Off'}</div></div>
        <div class="vf-stat"><div class="vf-stat-label">Awaiting verification</div><div class="vf-stat-value">${fmt(vf.pending_members)}</div></div>
        <div class="vf-stat"><div class="vf-stat-label">Verified members</div><div class="vf-stat-value">${fmt(vf.verified_members)}</div></div>
      `;
    }

    function vfRenderChecks() {
      const icons = { ok: '✓', warn: '!', error: '✕', info: 'i' };
      vfCard.querySelector('#vfChecks').innerHTML = vf.health.map(h => `
        <div class="vf-check ${h.level}">
          <div class="vf-check-icon">${icons[h.level] || 'i'}</div>
          <div><div class="vf-check-title">${escHtml(h.label)}</div>${h.detail ? `<div class="vf-check-detail">${escHtml(h.detail)}</div>` : ''}</div>
        </div>
      `).join('');
    }

    function vfRenderPreview() {
      const title = vfEls.title.value.trim() || vf.defaults.panel_title;
      const panelMsg = vfEls.panelMsg.value.trim() || vf.defaults.panel_message;
      const resultMsg = vfEls.resultMsg.value.trim() || vf.defaults.result_message;
      vfCard.querySelector('#vfPrevTitle').innerHTML = vfIconHtml() + '<span>' + escHtml(title) + '</span>';
      vfCard.querySelector('#vfPrevDesc').innerHTML = vfMd(panelMsg);
      vfCard.querySelector('#vfResTitle').innerHTML = vfIconHtml() + '<span>Verification Result</span>';
      vfCard.querySelector('#vfResUser').textContent = (me && me.username) || 'Member';
      vfCard.querySelector('#vfResTime').textContent = new Date().toLocaleString();
      vfCard.querySelector('#vfResMsg').innerHTML = vfMd(resultMsg);
      vfCard.querySelector('#vfPanelCount').textContent = vfEls.panelMsg.value.length + ' / ' + vf.limits.panel_message;
      vfCard.querySelector('#vfResultCount').textContent = vfEls.resultMsg.value.length + ' / ' + vf.limits.result_message;
    }

    // Re-sync everything on screen from a fresh server response (the server
    // may have normalised a value, e.g. a blank message back to its default).
    function vfRefresh() {
      setBadge(vfCard, vf.enabled);
      const dot = sidebarNav.querySelector('[data-target="verification"] .sidebar-dot');
      if (dot) dot.className = 'sidebar-dot ' + (vf.enabled ? 'on' : 'off');
      vfEls.enabled.checked = vf.enabled;
      vfEls.title.value = vf.panel_title;
      vfEls.panelMsg.value = vf.panel_message;
      vfEls.resultMsg.value = vf.result_message;
      vfRenderStats();
      vfRenderChecks();
      vfRenderPreview();
    }

    function vfBody() {
      return {
        enabled: vfEls.enabled.checked,
        channel_id: vfEls.channel.value || null,
        unverified_role_id: vfEls.unverified.value || null,
        verified_role_id: vfEls.verified.value || null,
        log_channel_id: vfEls.log.value || null,
        panel_title: vfEls.title.value,
        panel_message: vfEls.panelMsg.value,
        result_message: vfEls.resultMsg.value,
      };
    }

    function vfSetStatus(text, kind) {
      vfEls.status.textContent = text;
      vfEls.status.className = 'save-status' + (kind ? ' ' + kind : '');
    }

    async function vfSaveRequest() {
      const res = await api(`/api/guilds/${guildId}/verification`, { method: 'PATCH', body: JSON.stringify(vfBody()) });
      let data = {};
      try { data = await res.json(); } catch (_) {}
      if (!res.ok) {
        vfSetStatus(data.error || 'Failed to save — try again.', 'err');
        vfEls.enabled.checked = vf.enabled;
        return null;
      }
      vf = data;
      vfRefresh();
      return data;
    }

    [vfEls.title, vfEls.panelMsg, vfEls.resultMsg].forEach(inp => inp.addEventListener('input', vfRenderPreview));
    vfCard.querySelector('#vfPanelReset').onclick = (e) => { e.stopPropagation(); vfEls.panelMsg.value = vf.defaults.panel_message; vfRenderPreview(); };
    vfCard.querySelector('#vfResultReset').onclick = (e) => { e.stopPropagation(); vfEls.resultMsg.value = vf.defaults.result_message; vfRenderPreview(); };

    vfEls.save.onclick = async (e) => {
      e.stopPropagation();
      vfEls.save.disabled = true; vfEls.post.disabled = true;
      vfSetStatus('Saving...', '');
      try {
        const data = await vfSaveRequest();
        if (data) vfSetStatus(vf.panel.is_live ? 'Saved — live panel updated too.' : 'Saved.', 'ok');
      } finally {
        vfEls.save.disabled = false; vfEls.post.disabled = false;
      }
    };

    vfEls.post.onclick = async (e) => {
      e.stopPropagation();
      if (!vfEls.enabled.checked) {
        vfSetStatus('Turn on Enabled first — the Verify button only works while verification is on.', 'err');
        return;
      }
      vfEls.save.disabled = true; vfEls.post.disabled = true;
      vfSetStatus('Saving...', '');
      try {
        const saved = await vfSaveRequest();
        if (!saved) return;
        vfSetStatus('Posting...', '');
        const res = await api(`/api/guilds/${guildId}/verification/panel`, { method: 'POST', body: JSON.stringify({ channel_id: vfEls.channel.value || null }) });
        let data = {};
        try { data = await res.json(); } catch (_) {}
        if (res.ok) {
          vf = data;
          vfRefresh();
          vfSetStatus('Verify panel posted.', 'ok');
        } else {
          vfSetStatus(data.error || 'Failed to post — try again.', 'err');
        }
      } finally {
        vfEls.save.disabled = false; vfEls.post.disabled = false;
      }
    };

    vfRefresh();

  }

  // ======================= Overview / Welcome / Auto-Response / AutoMod =======================
  const ICON = {
    overview: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/></svg>',
    welcome: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="9" cy="8" r="3.2"/><path d="M3.5 19c.5-3 2.7-4.6 5.5-4.6s5 1.6 5.5 4.6"/><path d="M18 8v6M15 11h6"/></svg>',
    autoresponse: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M4 5h16v11H9.5L5 20v-4H4z"/><path d="M8 9.5h8M8 12.5h5"/></svg>',
    automod: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 3l8 3v6c0 4.5-3.2 7.7-8 9-4.8-1.3-8-4.5-8-9V6z"/><path d="M8.5 12h7"/></svg>',
  };
  const accent = (svg) => svg.replace('currentColor', '#a80f2c');
  const flash = (node, text, ok) => { node.textContent = text; node.className = 'save-status' + (ok === true ? ' ok' : (ok === false ? ' err' : '')); };
  const sendJson = async (path, method, body) => {
    const res = await api(path, { method, body: body === undefined ? undefined : JSON.stringify(body) });
    let data = {}; try { data = await res.json(); } catch (e) {}
    return { ok: res.ok, data };
  };
  const chanOptions = (selected, none) => `<option value="">${none}</option>` + channels.map(c => `<option value="${c.id}" ${String(selected) === String(c.id) ? 'selected' : ''}>#${escHtml(c.name)}</option>`).join('');
  const setDot = (key, on) => { const d = sidebarNav.querySelector(`[data-target="${key}"] .sidebar-dot`); if (d) d.className = 'sidebar-dot ' + (on ? 'on' : 'off'); };
  // Two-step delete: first tap arms the button, second tap confirms (no browser dialogs).
  function armedClick(btn, onConfirm) {
    const label = btn.textContent;
    btn.onclick = () => {
      if (btn.dataset.armed) { delete btn.dataset.armed; btn.textContent = label; btn.classList.remove('btn-danger'); onConfirm(); return; }
      btn.dataset.armed = '1'; btn.textContent = 'Confirm'; btn.classList.add('btn-danger');
      setTimeout(() => { if (btn.isConnected && btn.dataset.armed) { delete btn.dataset.armed; btn.textContent = label; btn.classList.remove('btn-danger'); } }, 3000);
    };
  }

  // ---------------- Auto-Response ----------------
  let arData = arRes && arRes.ok ? await arRes.json() : null;
  let arCard = null;
  if (arData) {
    const MATCH_LABEL = { contains: 'contains', exact: 'exact', startswith: 'starts with' };
    arCard = makePanelPage('autoresponse', accent(ICON.autoresponse), 'Auto-Response', 'Reply automatically when someone sends a certain word or phrase.', arData.enabled, `
      <div class="toggle-row">
        <div><div class="toggle-row-title">Auto-responses</div><div class="soon-note" style="margin:2px 0 0;">Turn the whole system on or off. Your responses are kept.</div></div>
        <label class="toggle"><input type="checkbox" id="arEnabled" ${arData.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
      </div>
      <div class="list-head"><h3>Responses</h3><span class="soon-note" id="arCount"></span></div>
      <div class="row-list" id="arList"></div>
      <div class="inline-form" id="arForm">
        <h3 id="arFormTitle">Add a response</h3>
        <div class="field-row">
          <div class="field"><label for="arMatch">When a message</label>
            <select id="arMatch"><option value="contains">contains</option><option value="exact">is exactly</option><option value="startswith">starts with</option></select></div>
          <div class="field"><label for="arTrigger">Trigger</label><input type="text" id="arTrigger" maxlength="100" placeholder="e.g. how to buy"></div>
        </div>
        <div class="field"><label for="arResponse">The bot replies with</label>
          <textarea id="arResponse" rows="3" maxlength="1500" placeholder="Write the reply here"></textarea>
          <div class="soon-note"><span id="arCounter">0</span> / 1500</div></div>
        <div class="field"><label class="check-row"><input type="checkbox" id="arCase"> Match capital letters exactly</label></div>
        <div class="save-row" style="margin-top:6px;">
          <button class="btn btn-primary" id="arSave">Add response</button>
          <button class="btn btn-ghost" id="arCancel" hidden>Cancel</button>
          <span class="save-status" id="arStatus"></span>
        </div>
      </div>`);
    const $ = (sel) => arCard.querySelector(sel);
    let editingKey = null;
    const resetForm = () => {
      editingKey = null; $('#arTrigger').value = ''; $('#arResponse').value = ''; $('#arMatch').value = 'contains'; $('#arCase').checked = false;
      $('#arFormTitle').textContent = 'Add a response'; $('#arSave').textContent = 'Add response'; $('#arCancel').hidden = true; $('#arCounter').textContent = '0';
    };
    function renderArList() {
      const list = $('#arList'); list.innerHTML = '';
      $('#arCount').textContent = `${arData.entries.length} of ${arData.limit}`;
      if (!arData.entries.length) { list.appendChild(el(`<div class="row-empty">No responses yet. Add your first one below.</div>`)); return; }
      arData.entries.forEach(en => {
        const row = el(`
          <div class="row-item">
            <div class="row-main">
              <div class="row-title"><span class="tag-chip">${MATCH_LABEL[en.match] || en.match}</span><span class="mono">${escHtml(en.trigger)}</span></div>
              <div class="row-sub">${escHtml(en.response)}</div>
            </div>
            <div class="row-actions"><button class="btn btn-ghost btn-sm" type="button">Edit</button><button class="btn btn-ghost btn-sm" type="button">Delete</button></div>
          </div>`);
        const [editBtn, delBtn] = row.querySelectorAll('button');
        editBtn.onclick = () => {
          editingKey = en.key; $('#arTrigger').value = en.trigger; $('#arResponse').value = en.response; $('#arMatch').value = en.match; $('#arCase').checked = !!en.case_sensitive;
          $('#arFormTitle').textContent = 'Edit response'; $('#arSave').textContent = 'Save changes'; $('#arCancel').hidden = false; $('#arCounter').textContent = en.response.length;
          $('#arForm').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        };
        armedClick(delBtn, async () => {
          const r = await sendJson(`/api/guilds/${guildId}/autoresponse/entries?key=${encodeURIComponent(en.key)}`, 'DELETE');
          if (r.ok) { arData = r.data; if (editingKey === en.key) resetForm(); renderArList(); }
          else flash($('#arStatus'), r.data.error || 'Could not delete — try again.', false);
        });
        list.appendChild(row);
      });
    }
    renderArList();
    $('#arResponse').oninput = () => { $('#arCounter').textContent = $('#arResponse').value.length; };
    $('#arCancel').onclick = resetForm;
    $('#arEnabled').onchange = async (e) => {
      const r = await sendJson(`/api/guilds/${guildId}/autoresponse`, 'PATCH', { enabled: e.target.checked });
      if (r.ok) { arData.enabled = r.data.enabled; setBadge(arCard, r.data.enabled); setDot('autoresponse', r.data.enabled); }
      else { e.target.checked = arData.enabled; flash($('#arStatus'), r.data.error || 'Could not save — try again.', false); }
    };
    $('#arSave').onclick = async () => {
      const status = $('#arStatus'); flash(status, 'Saving…');
      const trigger = $('#arTrigger').value.trim();
      const r = await sendJson(`/api/guilds/${guildId}/autoresponse/entries`, 'POST', { trigger, response: $('#arResponse').value, match: $('#arMatch').value, case_sensitive: $('#arCase').checked });
      if (!r.ok) { flash(status, r.data.error || 'Could not save — try again.', false); return; }
      let data = r.data;
      if (editingKey && editingKey !== trigger.toLowerCase()) {
        const d = await sendJson(`/api/guilds/${guildId}/autoresponse/entries?key=${encodeURIComponent(editingKey)}`, 'DELETE');
        if (d.ok) data = d.data;
      }
      arData = data; resetForm(); renderArList(); flash(status, 'Saved.', true);
    };
  }

  // ---------------- AutoMod (Discord native rules) ----------------
  let amData = amRes && amRes.ok ? await amRes.json() : null;
  let amCard = null;
  const amOn = () => !!(amData && amData.rules.some(r => r.mine && r.enabled));
  if (amData) {
    amCard = makePanelPage('automod', accent(ICON.automod), 'AutoMod', 'Block unwanted messages with Discord’s built-in AutoMod. It keeps working even when the bot is offline.', amOn(), `
      <div id="amNotice"></div>
      <div class="list-head"><h3>Rules</h3></div>
      <div class="row-list" id="amList"></div>
      <div class="inline-form" id="amForm">
        <h3>Create a rule</h3>
        <div class="field"><label for="amKind">Rule type</label>
          <select id="amKind">
            <option value="profanity">Profanity &amp; slurs filter</option>
            <option value="keywords">Blocked words</option>
            <option value="mention_spam">Mention spam</option>
          </select>
          <div class="soon-note" id="amKindNote"></div></div>
        <div class="field" id="amKeywordsBox" hidden><label for="amKeywords">Words to block</label>
          <textarea id="amKeywords" rows="4" placeholder="One per line or separated by commas. Use * as a wildcard, e.g. scam*"></textarea></div>
        <div class="field" id="amLimitBox" hidden><label for="amLimit">Max mentions per message</label>
          <input type="number" id="amLimit" min="1" max="50" value="5"></div>
        <div class="field-row">
          <div class="field"><label for="amAlert">Alert channel (optional)</label><select id="amAlert">${chanOptions('', '— No alert —')}</select></div>
          <div class="field"><label for="amBlockMsg">Message shown to the sender (optional)</label><input type="text" id="amBlockMsg" maxlength="150" placeholder="Your message was blocked."></div>
        </div>
        <div class="field"><label for="amName">Rule name (optional)</label><input type="text" id="amName" maxlength="100" placeholder="Auto-named if empty"></div>
        <div class="save-row" style="margin-top:6px;">
          <button class="btn btn-primary" id="amCreate">Create rule</button>
          <span class="save-status" id="amStatus"></span>
        </div>
      </div>`);
    const $ = (sel) => amCard.querySelector(sel);
    const KIND_NOTE = {
      profanity: 'Blocks profanity, sexual content and slurs using Discord’s maintained word lists. One rule of this type per server.',
      keywords: 'Block your own words or phrases. Discord allows up to 6 custom word rules per server.',
      mention_spam: 'Blocks messages that mention too many people or roles at once. One rule of this type per server.',
    };
    const syncKind = () => {
      const k = $('#amKind').value;
      $('#amKindNote').textContent = KIND_NOTE[k];
      $('#amKeywordsBox').hidden = k !== 'keywords'; $('#amLimitBox').hidden = k !== 'mention_spam';
    };
    $('#amKind').onchange = syncKind; syncKind();
    function renderAm() {
      $('#amNotice').innerHTML = amData.can_manage ? '' : `<div class="note-warn">The bot needs the <b>Manage Server</b> permission to show and create AutoMod rules. Give it that permission, then reload this page.</div>`;
      $('#amCreate').disabled = !amData.can_manage;
      const list = $('#amList'); list.innerHTML = '';
      if (!amData.rules.length) { list.appendChild(el(`<div class="row-empty">${amData.can_manage ? 'No AutoMod rules in this server yet. Create one below.' : 'Rules can’t be loaded right now.'}</div>`)); return; }
      amData.rules.forEach(r => {
        const row = el(`
          <div class="row-item">
            <div class="row-main">
              <div class="row-title">${escHtml(r.name)}</div>
              <div class="row-meta"><span class="tag-chip">${escHtml(r.kind_label)}</span><span class="tag-chip ${r.mine ? 'tag-chip-accent' : ''}">${r.mine ? 'Created by the bot' : 'Managed in Server Settings'}</span></div>
              <div class="row-sub">${escHtml(r.summary)}</div>
            </div>
            ${r.mine ? `<div class="row-actions"><label class="toggle" title="Enable or disable"><input type="checkbox" ${r.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label><button class="btn btn-ghost btn-sm" type="button">Delete</button></div>`
                     : `<div class="row-actions"><span class="status-badge ${r.enabled ? 'on' : 'off'}">${r.enabled ? 'On' : 'Off'}</span></div>`}
          </div>`);
        if (r.mine) {
          const box = row.querySelector('input[type=checkbox]');
          box.onchange = async () => {
            const res = await sendJson(`/api/guilds/${guildId}/automod/${r.id}`, 'PATCH', { enabled: box.checked });
            if (res.ok) { amData = res.data; renderAm(); setBadge(amCard, amOn()); setDot('automod', amOn()); }
            else { box.checked = r.enabled; flash($('#amStatus'), res.data.error || 'Could not change the rule.', false); }
          };
          armedClick(row.querySelector('button'), async () => {
            const res = await sendJson(`/api/guilds/${guildId}/automod/${r.id}`, 'DELETE');
            if (res.ok) { amData = res.data; renderAm(); setBadge(amCard, amOn()); setDot('automod', amOn()); }
            else flash($('#amStatus'), res.data.error || 'Could not delete the rule.', false);
          });
        }
        list.appendChild(row);
      });
    }
    renderAm();
    $('#amCreate').onclick = async () => {
      const status = $('#amStatus'); flash(status, 'Creating…');
      const kind = $('#amKind').value;
      const body = { kind, name: $('#amName').value, alert_channel_id: $('#amAlert').value || null, block_message: $('#amBlockMsg').value };
      if (kind === 'keywords') body.keywords = $('#amKeywords').value;
      if (kind === 'mention_spam') body.mention_limit = $('#amLimit').value;
      const res = await sendJson(`/api/guilds/${guildId}/automod`, 'POST', body);
      if (res.ok) {
        amData = res.data; renderAm(); setBadge(amCard, amOn()); setDot('automod', amOn());
        $('#amKeywords').value = ''; $('#amName').value = ''; $('#amBlockMsg').value = ''; flash(status, 'Rule created.', true);
      } else flash(status, res.data.error || 'Could not create the rule.', false);
    };
  }

  // ---------------- Welcome & Goodbye ----------------
  let wcData = wcRes && wcRes.ok ? await wcRes.json() : null;
  let wcCard = null;
  const wcOn = () => !!(wcData && (wcData.welcome.enabled || wcData.goodbye.enabled));
  if (wcData) {
    wcCard = makePanelPage('welcome', accent(ICON.welcome), 'Welcome & Goodbye', 'Greet new members and say goodbye when they leave.', wcOn(), `
      <div class="tix-tabs" id="wcTabs">
        <button class="tix-tab active" data-sec="welcome" type="button"><span class="tix-dot ${wcData.welcome.enabled ? 'on' : 'off'}"></span>Welcome</button>
        <button class="tix-tab" data-sec="goodbye" type="button"><span class="tix-dot ${wcData.goodbye.enabled ? 'on' : 'off'}"></span>Goodbye</button>
      </div>
      <div id="wcPanes"></div>`);
    const mdLite = (text) => escHtml(text).split('**').map((part, i) => i % 2 ? `<b>${part}</b>` : part).join('');
    const sample = (t) => t.split('{mention}').join('@' + me.username).split('{user}').join(me.username).split('{server}').join(guildMeta ? guildMeta.name : 'Your Server').split('{count}').join(((ovData && ovData.member_count) || 1234).toLocaleString('en-US'));
    function buildSection(sec) {
      const d = wcData[sec];
      const pane = el(`
        <div class="wc-pane" data-sec="${sec}" ${sec === 'welcome' ? '' : 'hidden'}>
          <div class="wc-layout">
            <div class="wc-form">
              <div class="toggle-row">
                <div><div class="toggle-row-title">${sec === 'welcome' ? 'Welcome message' : 'Goodbye message'}</div><div class="soon-note" style="margin:2px 0 0;">${sec === 'welcome' ? 'Sent when someone joins.' : 'Sent when someone leaves.'}</div></div>
                <label class="toggle"><input type="checkbox" class="wcEnabled" ${d.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
              </div>
              <div class="field"><label>Channel</label><select class="wcChannel">${chanOptions(d.channel_id, '— Choose a channel —')}</select></div>
              <div class="field"><label>Message</label>
                <textarea class="wcMessage" rows="4" maxlength="1500">${escHtml(d.message)}</textarea>
                <div class="soon-note">Placeholders: <span class="mono">{mention}</span> <span class="mono">{user}</span> <span class="mono">{server}</span> <span class="mono">{count}</span></div></div>
              <div class="toggle-row">
                <div><div class="toggle-row-title">Send as embed</div><div class="soon-note" style="margin:2px 0 0;">A card with the member’s avatar and a colored edge.</div></div>
                <label class="toggle"><input type="checkbox" class="wcEmbed" ${d.embed ? 'checked' : ''}><span class="toggle-slider"></span></label>
              </div>
              <div class="field-row wcEmbedOpts">
                <div class="field"><label>Embed title</label><input type="text" class="wcTitle" maxlength="100" value="${escHtml(d.title)}"></div>
                <div class="field"><label>Accent color</label><div class="color-line"><input type="color" class="wcColor" value="${escHtml(d.color)}"><span class="mono wcColorHex">${escHtml(d.color)}</span></div></div>
              </div>
              <div class="save-row">
                <button class="btn btn-primary wcSave" type="button">Save changes</button>
                <button class="btn btn-ghost wcTest" type="button">Send preview</button>
                <span class="save-status wcStatus"></span>
              </div>
            </div>
            <aside class="wc-preview-wrap">
              <div class="wc-preview-label">Live preview</div>
              <div class="wc-preview"><div class="wc-msg">
                <div class="wc-avatar"></div>
                <div class="wc-msg-body">
                  <div class="wc-msg-head"><b>VALLENT EXS</b><span class="wc-app">APP</span></div>
                  <div class="wc-text"></div>
                  <div class="wc-embed" hidden><div class="wc-embed-main"><div class="wc-embed-title"></div><div class="wc-embed-desc"></div></div><div class="wc-embed-thumb"></div></div>
                </div>
              </div></div>
            </aside>
          </div>
        </div>`);
      const q = (s) => pane.querySelector(s);
      const paint = () => {
        const useEmbed = q('.wcEmbed').checked, msg = sample(q('.wcMessage').value);
        q('.wcEmbedOpts').hidden = !useEmbed; q('.wcColorHex').textContent = q('.wcColor').value;
        q('.wc-text').hidden = useEmbed; q('.wc-text').innerHTML = mdLite(msg);
        q('.wc-embed').hidden = !useEmbed; q('.wc-embed').style.borderLeftColor = q('.wcColor').value;
        q('.wc-embed-title').textContent = sample(q('.wcTitle').value); q('.wc-embed-title').hidden = !q('.wcTitle').value.trim();
        q('.wc-embed-desc').innerHTML = mdLite(msg);
      };
      ['input', 'change'].forEach(ev => pane.addEventListener(ev, paint)); paint();
      q('.wcSave').onclick = async () => {
        const st = q('.wcStatus'); flash(st, 'Saving…');
        const r = await sendJson(`/api/guilds/${guildId}/welcome`, 'PATCH', { section: sec, enabled: q('.wcEnabled').checked, channel_id: q('.wcChannel').value || null, message: q('.wcMessage').value, embed: q('.wcEmbed').checked, title: q('.wcTitle').value, color: q('.wcColor').value });
        if (r.ok) {
          wcData = r.data; flash(st, 'Saved.', true); setBadge(wcCard, wcOn()); setDot('welcome', wcOn());
          const dot = wcCard.querySelector(`.tix-tab[data-sec="${sec}"] .tix-dot`); if (dot) dot.className = 'tix-dot ' + (wcData[sec].enabled ? 'on' : 'off');
        } else { q('.wcEnabled').checked = d.enabled; flash(st, r.data.error || 'Could not save — try again.', false); }
      };
      q('.wcTest').onclick = async () => {
        const st = q('.wcStatus'); flash(st, 'Sending preview…');
        const r = await sendJson(`/api/guilds/${guildId}/welcome/test`, 'POST', { section: sec });
        flash(st, r.ok ? 'Preview sent to the channel.' : (r.data.error || 'Could not send the preview.'), r.ok);
      };
      return pane;
    }
    const panes = wcCard.querySelector('#wcPanes');
    ['welcome', 'goodbye'].forEach(sec => panes.appendChild(buildSection(sec)));
    wcCard.querySelectorAll('.tix-tab').forEach(tab => { tab.onclick = () => {
      wcCard.querySelectorAll('.tix-tab').forEach(t => t.classList.toggle('active', t === tab));
      panes.querySelectorAll('.wc-pane').forEach(p => { p.hidden = p.getAttribute('data-sec') !== tab.getAttribute('data-sec'); });
    }; });
  }

  // ---------------- Moderation (warnings) ----------------
  let modData = null;
  if (modRes && modRes.ok) { const raw = await modRes.json(); modData = { members: Array.isArray(raw.members) ? raw.members : [], total: raw.total || 0 }; }
  let modCard = null;
  if (modData) {
    ICON.moderation = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6l8-4z"/><path d="M12 8v4.5M12 15.5v.01"/></svg>';
    modCard = makePanelPage('moderation', accent(ICON.moderation), 'Moderation', 'Warn members and review their warnings.', false, `
      <div class="inline-form" style="border-top:none;padding-top:0;">
        <h3>Find a member</h3>
        <div class="field"><label for="modQuery">Search by name or ID</label><input type="text" id="modQuery" placeholder="Start typing a name…" autocomplete="off"></div>
        <div class="row-list" id="modResults" hidden></div>
      </div>
      <div id="modDetail" hidden></div>
      <div class="list-head"><h3>Members with warnings</h3><span class="soon-note" id="modCount"></span></div>
      <div class="row-list" id="modList"></div>`);
    const stray = modCard.querySelector('.status-badge'); if (stray) stray.remove();   // no on/off switch for this one
    const $ = (sel) => modCard.querySelector(sel);
    const base = `/api/guilds/${guildId}`;
    const personHtml = (p, extra) => `
      <div class="mod-member">
        ${p.avatar ? `<img class="mod-avatar" src="${escHtml(p.avatar)}" alt="" loading="lazy">` : `<div class="mod-avatar"></div>`}
        <div class="row-main"><div class="row-title">${escHtml(p.name)}</div><div class="row-sub mono" style="-webkit-line-clamp:1;">${escHtml(p.id)}</div></div>
        ${extra || ''}
      </div>`;

    function renderModList() {
      const list = $('#modList'); list.innerHTML = '';
      $('#modCount').textContent = modData.total ? `${modData.total} member${modData.total > 1 ? 's' : ''}` : '';
      if (!modData.members.length) { list.appendChild(el(`<div class="row-empty">No one has warnings yet. Search for a member above to warn them.</div>`)); return; }
      modData.members.forEach(m => {
        const row = el(`<button type="button" class="row-item row-click">${personHtml(m, `<div class="row-actions"><span class="tag-chip tag-chip-accent">${m.count} warning${m.count > 1 ? 's' : ''}</span></div>`)}</button>`);
        row.onclick = () => openMember(m);
        list.appendChild(row);
      });
    }
    async function refreshList() {
      const r = await api(`${base}/warnings`);
      if (r.ok) { const raw = await r.json(); modData = { members: Array.isArray(raw.members) ? raw.members : [], total: raw.total || 0 }; renderModList(); }
    }
    async function openMember(person) {
      const box = $('#modDetail'); box.hidden = false; box.innerHTML = `<div class="mod-detail"><div class="soon-note">Loading…</div></div>`;
      box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      const r = await jsonCall(`${base}/warnings/${encodeURIComponent(person.id)}`, 'GET');
      if (!r.ok) { box.innerHTML = `<div class="mod-detail"><div class="soon-note">Couldn’t load this member. Try again.</div></div>`; return; }
      const { member, warnings } = r.data;
      const card = el(`
        <div class="mod-detail">
          <div class="mod-detail-head">${personHtml(member, `<div class="row-actions"><button type="button" class="btn btn-ghost btn-sm" data-act="close">Close</button></div>`)}</div>
          <div class="row-list" id="modWarns" style="margin:14px 0 18px;"></div>
          <div class="field" style="margin-bottom:10px;"><label for="modReason">Add a warning</label>
            <input type="text" id="modReason" maxlength="300" placeholder="Reason (optional)" ${member.in_server ? '' : 'disabled'}></div>
          ${member.in_server ? '' : `<div class="soon-note" style="margin:0 0 10px;">This user isn’t in the server anymore, so you can’t warn them. You can still remove their old warnings.</div>`}
          <div class="save-row" style="margin-top:0;padding-top:14px;">
            <button type="button" class="btn btn-primary" data-act="warn" ${member.in_server ? '' : 'disabled'}>Warn member</button>
            ${warnings.length ? `<button type="button" class="btn btn-ghost" data-act="clear">Clear all</button>` : ''}
            <span class="save-status" id="modStatus"></span>
          </div>
        </div>`);
      const status = card.querySelector('#modStatus');
      const wl = card.querySelector('#modWarns');
      if (!warnings.length) wl.appendChild(el(`<div class="row-empty">No warnings.</div>`));
      warnings.forEach(w => {
        const row = el(`<div class="row-item"><div class="row-main"><div class="row-title" style="font-weight:500;">${escHtml(w.reason || 'No reason provided.')}</div><div class="row-sub">by ${escHtml(w.warned_by_name)} · ${escHtml(timeAgo(w.timestamp))}</div></div><div class="row-actions"><button type="button" class="btn btn-ghost btn-sm">Remove</button></div></div>`);
        armedClick(row.querySelector('button'), async () => {
          const d = await jsonCall(`${base}/warnings/${encodeURIComponent(member.id)}?index=${w.index}&ts=${encodeURIComponent(w.timestamp)}`, 'DELETE');
          if (d.ok) { await refreshList(); openMember(member); } else flash(status, d.data.error || 'Could not remove it.', false);
        });
        wl.appendChild(row);
      });
      card.querySelector('[data-act="close"]').onclick = () => { box.hidden = true; box.innerHTML = ''; };
      const warnBtn = card.querySelector('[data-act="warn"]');
      warnBtn.onclick = async () => {
        warnBtn.disabled = true; flash(status, 'Saving…');
        const d = await jsonCall(`${base}/warnings/${encodeURIComponent(member.id)}`, 'POST', { reason: card.querySelector('#modReason').value });
        if (d.ok) { await refreshList(); await openMember(member); const s2 = $('#modStatus'); if (s2) flash(s2, d.data.dm_sent ? 'Warned. They were notified by DM.' : 'Warned. Their DMs are closed, so they weren’t notified.', true); }
        else { warnBtn.disabled = false; flash(status, d.data.error || 'Could not warn this member.', false); }
      };
      const clearBtn = card.querySelector('[data-act="clear"]');
      if (clearBtn) armedClick(clearBtn, async () => {
        const d = await jsonCall(`${base}/warnings/${encodeURIComponent(member.id)}?all=1`, 'DELETE');
        if (d.ok) { await refreshList(); openMember(member); } else flash(status, d.data.error || 'Could not clear the warnings.', false);
      });
      box.innerHTML = ''; box.appendChild(card);
    }

    let searchTimer = null, searchSeq = 0;
    $('#modQuery').oninput = (e) => {
      const q = e.target.value.trim(), out = $('#modResults');
      clearTimeout(searchTimer);
      if (q.length < 2) { out.hidden = true; out.innerHTML = ''; return; }
      searchTimer = setTimeout(async () => {
        const seq = ++searchSeq;
        const r = await jsonCall(`${base}/members/search?q=${encodeURIComponent(q)}`, 'GET');
        if (seq !== searchSeq) return;            // a newer search is already running
        out.innerHTML = ''; out.hidden = false;
        if (!r.ok) { out.appendChild(el(`<div class="row-empty">${escHtml(r.data.error || 'Search failed.')}</div>`)); return; }
        if (!r.data.members.length) { out.appendChild(el(`<div class="row-empty">No members found.</div>`)); return; }
        r.data.members.forEach(m => {
          const row = el(`<button type="button" class="row-item row-click">${personHtml(m)}</button>`);
          row.onclick = () => { out.hidden = true; out.innerHTML = ''; $('#modQuery').value = ''; openMember(m); };
          out.appendChild(row);
        });
      }, 300);
    };
    renderModList();
  }

  // ---------------- Social Notifications (YouTube + TikTok) ----------------
  let socData = null;
  if (socRes && socRes.ok) { const raw = await socRes.json(); socData = { subs: Array.isArray(raw.subs) ? raw.subs : [], limits: raw.limits || { per_guild: 10, tiktok: 5 }, youtube_api: !!raw.youtube_api, access: raw.access || { can_add: true, reason: 'ok', premium_required: false } }; }
  let socCard = null;
  const socOn = () => !!(socData && socData.subs.some(s => s.enabled && !s.paused));
  if (socData) {
    ICON.notifications = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M6 9a6 6 0 1112 0c0 5 2 6.5 2 6.5H4S6 14 6 9z"/><path d="M10 19a2 2 0 004 0"/></svg>';
    socCard = makePanelPage('notifications', accent(ICON.notifications), 'Social Notifications', 'Get a message in Discord when a YouTube channel uploads or goes live, or a TikTok account goes live.', socOn(), `
      <div class="note-warn" id="socNote"></div>
      <div id="socUpsell"></div>
      <div class="list-head" style="border-top:none;padding-top:0;margin-top:0;"><h3>Tracked accounts</h3><span class="soon-note" id="socCount"></span></div>
      <div class="row-list" id="socList"></div>
      <div class="inline-form" id="socForm">
        <h3 id="socFormTitle">Add an account</h3>
        <div class="field-row">
          <div class="field"><label for="socPlatform">Platform</label>
            <select id="socPlatform"><option value="youtube">YouTube</option><option value="tiktok">TikTok</option></select></div>
          <div class="field"><label for="socAccount" id="socAccountLabel">Channel</label><input type="text" id="socAccount" maxlength="200" autocomplete="off"></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="socChannel">Post in</label><select id="socChannel">${chanOptions('', '— Choose a channel —')}</select></div>
          <div class="field"><label for="socRole">Ping a role (optional)</label><select id="socRole"><option value="">— No ping —</option>${roles.map(r => `<option value="${escHtml(r.id)}">@${escHtml(r.name)}</option>`).join('')}</select></div>
        </div>
        <div class="field" id="socKindsBox"><label>Notify me about</label>
          <div class="check-group">
            <label class="check-row"><input type="checkbox" id="socKindVideo" checked> New videos</label>
            <label class="check-row"><input type="checkbox" id="socKindLive" checked> Live streams</label>
          </div></div>
        <div class="field"><label for="socMessage">Custom message (optional)</label>
          <textarea id="socMessage" rows="3" maxlength="500" placeholder="Leave empty to use the default message"></textarea>
          <div class="soon-note">Placeholders: <span class="mono">{role}</span> <span class="mono">{channel}</span> <span class="mono">{title}</span>. The card and the Watch button already carry the link.</div></div>
        <div class="field"><label>Preview</label>
          <div class="wc-preview"><div class="wc-msg">
            <div class="wc-avatar"></div>
            <div class="wc-msg-body">
              <div class="wc-msg-head"><b>VALLENT EXS</b><span class="wc-app">APP</span></div>
              <div class="wc-text" id="spText"></div>
              <div class="wc-embed" id="spEmbed"><div class="wc-embed-main">
                <div class="sp-author"><span class="sp-ava"></span><span id="spAuthor"></span></div>
                <div class="sp-title" id="spTitle"></div>
                <div class="sp-image"></div>
                <div class="wc-embed-footer" id="spFoot"></div>
              </div></div>
              <div class="sp-btn-row"><span class="sp-btn" id="spBtn"></span></div>
            </div>
          </div></div></div>
        <div class="save-row" style="margin-top:6px;">
          <button class="btn btn-primary" id="socSave" type="button">Add account</button>
          <button class="btn btn-ghost" id="socCancel" type="button" hidden>Cancel</button>
          <span class="save-status" id="socStatus"></span>
        </div>
      </div>`);
    const $ = (sel) => socCard.querySelector(sel);
    const base = `/api/guilds/${guildId}/social`;
    const chanName = (id) => { const c = channels.find(x => String(x.id) === String(id)); return c ? '#' + c.name : 'unknown channel'; };
    const roleName = (id) => { const r = roles.find(x => String(x.id) === String(id)); return r ? '@' + r.name : null; };
    let editingId = null;

    function syncNote() {
      const bits = [`<b>TikTok has no official live API.</b> The bot reads TikTok’s public page, so checks can fail or get blocked now and then. A failing account shows a warning below instead of posting anything wrong.`];
      if (!socData.youtube_api) bits.push(`YouTube uploads are detected reliably. Live detection works too, but it’s best effort until the bot owner adds a <span class="mono">YOUTUBE_API_KEY</span>.`);
      $('#socNote').innerHTML = bits.join('<br>');
    }
    function syncForm() {
      const tt = $('#socPlatform').value === 'tiktok';
      $('#socAccountLabel').textContent = tt ? 'TikTok username' : 'YouTube channel';
      $('#socAccount').placeholder = tt ? 'e.g. @username' : 'Channel link, @handle or channel ID';
      $('#socKindsBox').hidden = tt;
    }
    function resetForm() {
      editingId = null; $('#socAccount').value = ''; $('#socAccount').disabled = false; $('#socPlatform').disabled = false; $('#socPlatform').value = 'youtube';
      $('#socChannel').value = ''; $('#socRole').value = ''; $('#socKindVideo').checked = true; $('#socKindLive').checked = true; $('#socMessage').value = '';
      $('#socFormTitle').textContent = 'Add an account'; $('#socSave').textContent = 'Add account'; $('#socCancel').hidden = true; syncForm(); renderAccess();
    }
    function renderAccess() {
      const a = socData.access, box = $('#socUpsell'); box.innerHTML = '';
      $('#socForm').hidden = !(a.can_add || editingId);
      if (a.can_add) {
        if (a.premium_required && !a.premium) box.appendChild(el(`<div class="soc-hint">Free: ${a.free_limit} account per server (${a.free_used} used). <a href="https://vallentexs.web.id/pricing.html">Premium</a> unlocks up to ${a.per_user_limit}.</div>`));
        return;
      }
      const msg = {
        premium: ['Upgrade to add more accounts', `Every server gets ${a.free_limit} free account, and this server’s is in use. Premium members can track up to ${a.per_user_limit} YouTube and TikTok accounts. Accounts that are already set up keep working.`],
        user_limit: ['You’ve reached your limit', `You’ve added ${a.per_user_used} of ${a.per_user_limit} accounts. Remove one to add another.`],
        guild_limit: ['This server is full', `A server can track up to ${socData.limits.per_guild} accounts. Remove one to add another.`],
      }[a.reason] || ['You can’t add accounts right now', 'Try again later.'];
      box.appendChild(el(`<div class="soc-upsell"><div class="soc-upsell-text"><div class="soc-upsell-title">${escHtml(msg[0])}</div><div class="soc-upsell-body">${escHtml(msg[1])}</div></div>${a.reason === 'premium' ? '<div class="soc-upsell-actions"><a class="btn btn-gold" href="https://vallentexs.web.id/pricing.html">Get Premium</a><a class="btn btn-ghost" href="/dashboard/orders">My orders</a></div>' : ''}</div>`));
    }
    function refreshChrome() { setBadge(socCard, socOn()); setDot('notifications', socOn()); $('#socCount').textContent = `${socData.subs.length} of ${socData.limits.per_guild}`; renderAccess(); }

    function renderSocList() {
      const list = $('#socList'); list.innerHTML = '';
      refreshChrome();
      if (!socData.subs.length) { list.appendChild(el(`<div class="row-empty">Nothing tracked yet. Add a YouTube channel or TikTok account below.</div>`)); return; }
      socData.subs.forEach(s => {
        const st = s.status || {};
        let statusHtml;
        if (s.paused) statusHtml = `<span class="soc-warn">${s.added_by_me ? 'Paused — your Premium has ended. Renew it to resume; nothing is lost.' : 'Paused — the person who added this no longer has Premium, and each server keeps only its first account for free. Renew Premium, or remove it and add it again with a Premium account.'}</span>`;
        else if (st.error) statusHtml = `<span class="soc-warn">${st.fails > 1 ? `Couldn’t check the last ${st.fails} times — ` : ''}${escHtml(st.error)}</span>`;
        else if (st.waiting) statusHtml = 'Waiting for the first check…';
        else statusHtml = `Checked ${escHtml(timeAgo(st.checked_at))}`;
        const kinds = s.platform === 'tiktok' ? ['Live'] : [s.kinds.video ? 'Videos' : null, s.kinds.live ? 'Live' : null].filter(Boolean);
        const row = el(`
          <div class="row-item soc-row">
            <div class="row-main">
              <div class="row-title"><span class="tag-chip ${s.platform === 'youtube' ? 'tag-chip-accent' : ''}">${s.platform === 'youtube' ? 'YouTube' : 'TikTok'}</span><a class="soc-name" href="${escHtml(s.account_url)}" target="_blank" rel="noopener noreferrer">${escHtml(s.name)}</a>${s.paused ? '<span class="status-badge warn">Paused</span>' : (st.live ? '<span class="status-badge on">Live now</span>' : '')}${s.free_slot ? '<span class="tag-chip">Free slot</span>' : ''}</div>
              <div class="row-meta"><span class="tag-chip">${escHtml(chanName(s.channel_id))}</span>${s.role_id && roleName(s.role_id) ? `<span class="tag-chip">${escHtml(roleName(s.role_id))}</span>` : ''}${kinds.map(k => `<span class="tag-chip">${k}</span>`).join('')}</div>
              <div class="row-sub soc-status">${statusHtml}</div>
              <div class="soc-report" hidden></div>
            </div>
            <div class="row-actions">
              <label class="toggle" title="Pause or resume"><input type="checkbox" ${s.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
              <button type="button" class="btn btn-ghost btn-sm" data-act="test">Test</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="check">Check</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="edit">Edit</button>
              <button type="button" class="btn btn-ghost btn-sm" data-act="delete">Delete</button>
            </div>
          </div>`);
        const q = (a) => row.querySelector(`[data-act="${a}"]`), report = row.querySelector('.soc-report');
        const say = (text, bad) => { report.hidden = false; report.textContent = text; report.className = 'soc-report' + (bad ? ' soc-warn' : ''); };
        row.querySelector('input[type=checkbox]').onchange = async (e) => {
          const r = await sendJson(`${base}/${s.id}`, 'PATCH', { enabled: e.target.checked });
          if (r.ok) { socData = normalizeSoc(r.data); renderSocList(); } else { e.target.checked = s.enabled; say(r.data.error || 'Could not change this.', true); }
        };
        q('test').onclick = async () => { q('test').disabled = true; const r = await sendJson(`${base}/${s.id}/test`, 'POST'); q('test').disabled = false; say(r.ok ? `A test message was posted in ${chanName(s.channel_id)}.` : (r.data.error || 'Could not send the test.'), !r.ok); };
        q('check').onclick = async () => { q('check').disabled = true; say('Checking…'); const r = await sendJson(`${base}/${s.id}/check`, 'POST'); q('check').disabled = false; say(r.ok ? r.data.report : (r.data.error || 'The check failed.'), !r.ok); };
        q('edit').onclick = () => {
          editingId = s.id; $('#socPlatform').value = s.platform; $('#socPlatform').disabled = true; $('#socAccount').value = s.name; $('#socAccount').disabled = true; syncForm();
          $('#socChannel').value = s.channel_id; $('#socRole').value = s.role_id || ''; $('#socKindVideo').checked = !!s.kinds.video; $('#socKindLive').checked = !!s.kinds.live; $('#socMessage').value = s.message || '';
          $('#socFormTitle').textContent = 'Edit ' + s.name; $('#socSave').textContent = 'Save changes'; $('#socCancel').hidden = false; $('#socForm').hidden = false;
          $('#socForm').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        };
        armedClick(q('delete'), async () => {
          const r = await sendJson(`${base}/${s.id}`, 'DELETE');
          if (r.ok) { socData = normalizeSoc(r.data); if (editingId === s.id) resetForm(); renderSocList(); } else say(r.data.error || 'Could not delete this.', true);
        });
        list.appendChild(row);
      });
    }
    function normalizeSoc(raw) { return { subs: Array.isArray(raw.subs) ? raw.subs : [], limits: raw.limits || socData.limits, youtube_api: raw.youtube_api === undefined ? socData.youtube_api : !!raw.youtube_api, access: raw.access || socData.access }; }

    $('#socPlatform').onchange = syncForm;
    $('#socCancel').onclick = resetForm;
    $('#socSave').onclick = async () => {
      const status = $('#socStatus'), btn = $('#socSave'); btn.disabled = true; flash(status, editingId ? 'Saving…' : 'Checking the account…');
      const tt = $('#socPlatform').value === 'tiktok';
      const kinds = tt ? { live: true } : { video: $('#socKindVideo').checked, live: $('#socKindLive').checked };
      let r;
      if (editingId) r = await sendJson(`${base}/${editingId}`, 'PATCH', { channel_id: $('#socChannel').value || null, role_id: $('#socRole').value || null, kinds, message: $('#socMessage').value });
      else r = await sendJson(base, 'POST', { platform: $('#socPlatform').value, account: $('#socAccount').value, channel_id: $('#socChannel').value || null, role_id: $('#socRole').value || null, kinds, message: $('#socMessage').value });
      btn.disabled = false;
      if (!r.ok) { flash(status, r.data.error || 'Could not save — try again.', false); return; }
      socData = normalizeSoc(r.data); const warning = r.data.warning; const wasEdit = !!editingId; resetForm(); renderSocList();
      flash(status, warning || (wasEdit ? 'Saved.' : 'Added. The first check is a silent baseline — you’ll be notified about what happens next.'), warning ? null : true);
    };
    // Live preview of the notification card (mirrors social_notify.build_message)
    const NL = String.fromCharCode(10);
    const PREVIEW_TEXT = { 'youtube:video': '{role}' + NL + '**{channel}** just uploaded a new video!', 'youtube:live': '{role}' + NL + '**{channel}** is live now!', 'tiktok:live': '{role}' + NL + '**{channel}** is live on TikTok!' };
    function paintPreview() {
      const tt = $('#socPlatform').value === 'tiktok';
      const kind = tt ? 'live' : ($('#socKindVideo').checked ? 'video' : 'live');
      const typed = $('#socAccount').value.trim().replace(/^@/, '').replace(/^https?:.*[/@]/, '');
      const name = (editingId ? $('#socAccount').value : typed) || 'Channel name';
      const roleOpt = $('#socRole').selectedOptions[0], roleName = $('#socRole').value && roleOpt ? roleOpt.textContent : '';
      const mention = roleName ? `<span class="wc-mention">${escHtml(roleName)}</span>` : '';
      let template = ($('#socMessage').value.trim() || PREVIEW_TEXT[(tt ? 'tiktok' : 'youtube') + ':' + kind]);
      const title = kind === 'live' ? 'Your live title appears here' : 'Your next upload will look like this';
      let html = escHtml(template).split('**').map((part, i) => i % 2 ? `<b>${part}</b>` : part).join('');
      html = html.split('{channel}').join(escHtml(name)).split('{title}').join(escHtml(title)).split('{url}').join('link');
      html = mention ? html.split('{role}').join(mention + (html.indexOf('{role}' + String.fromCharCode(10)) >= 0 ? '' : ' ')) : html.split('{role}' + String.fromCharCode(10)).join('').split('{role}').join('');
      $('#spText').innerHTML = html;
      $('#spEmbed').style.borderLeftColor = tt ? '#fe2c55' : '#ff0033';
      $('#spAuthor').textContent = name; $('#spTitle').textContent = title;
      $('#spFoot').textContent = tt ? '1,234 watching' : ''; $('#spFoot').hidden = !tt;
      $('#spBtn').textContent = (kind === 'video' ? 'Watch Video' : 'Watch Stream') + ' ↗';
    }
    ['input', 'change'].forEach(ev => $('#socForm').addEventListener(ev, paintPreview));
    paintPreview();
    syncNote(); syncForm(); renderSocList();
  }

  // ---------------- Boost Notifications ----------------
  let boostData = null;
  if (boostRes && boostRes.ok) { const raw = await boostRes.json(); if (raw && raw.defaults) boostData = raw; }
  let boostCard = null;
  if (boostData) {
    ICON.boost = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 3l2.4 5.6L20 9.4l-4.2 3.9 1.2 5.7L12 16l-5 3 1.2-5.7L4 9.4l5.6-.8z"/></svg>';
    boostCard = makePanelPage('boost', accent(ICON.boost), 'Boost Notifications', 'Thank members in a channel whenever they boost the server.', boostData.enabled, `
      <div class="wc-layout">
        <div class="wc-form">
          <div class="toggle-row">
            <div><div class="toggle-row-title">Boost notifications</div><div class="soon-note" style="margin:2px 0 0;">Sent once for every new boost.</div></div>
            <label class="toggle"><input type="checkbox" id="bsEnabled" ${boostData.enabled ? 'checked' : ''}><span class="toggle-slider"></span></label>
          </div>
          <div class="field"><label for="bsChannel">Channel</label><select id="bsChannel">${chanOptions(boostData.channel_id, '— Choose a channel —')}</select></div>
          <div class="field-row">
            <div class="field"><label for="bsEmoji">Emoji</label><input type="text" id="bsEmoji" maxlength="80" placeholder="Default" value="${escHtml(boostData.emoji)}"></div>
            <div class="field"><label for="bsTitle">Title</label><input type="text" id="bsTitle" maxlength="100" placeholder="${escHtml(boostData.defaults.title)}" value="${escHtml(boostData.title)}"></div>
          </div>
          <div class="field"><label for="bsDesc">Message</label>
            <textarea id="bsDesc" rows="4" maxlength="1500" placeholder="${escHtml(boostData.defaults.description)}">${escHtml(boostData.description)}</textarea>
            <div class="soon-note">Placeholders: <span class="mono">{mention}</span> <span class="mono">{user}</span> <span class="mono">{server}</span> <span class="mono">{count}</span> <span class="mono">{tier}</span>. Leave a field empty to use the default.</div></div>
          <div class="save-row">
            <button class="btn btn-primary" id="bsSave" type="button">Save changes</button>
            <button class="btn btn-ghost" id="bsTest" type="button">Send preview</button>
            <span class="save-status" id="bsStatus"></span>
          </div>
        </div>
        <aside class="wc-preview-wrap">
          <div class="wc-preview-label">Live preview</div>
          <div class="wc-preview"><div class="wc-msg">
            <div class="wc-avatar"></div>
            <div class="wc-msg-body">
              <div class="wc-msg-head"><b>VALLENT EXS</b><span class="wc-app">APP</span></div>
              <div class="wc-embed" id="bsEmbed" style="border-left-color:#f47fff;">
                <div class="wc-embed-main"><div class="wc-embed-title" id="bsPvTitle"></div><div class="wc-embed-desc" id="bsPvDesc"></div><div class="wc-embed-footer" id="bsPvFoot"></div></div>
                <div class="wc-embed-thumb"></div>
              </div>
            </div>
          </div></div>
        </aside>
      </div>`);
    const $ = (sel) => boostCard.querySelector(sel);
    attachEmojiPicker($('#bsEmoji'), guildEmojis);
    const customEmojiRe = /^<(a?):[A-Za-z0-9_]{2,32}:([0-9]{15,25})>$/;
    const emojiHtml = (tag) => { const m = customEmojiRe.exec((tag || '').trim()); return m ? `<img class="wc-emoji" alt="" src="https://cdn.discordapp.com/emojis/${m[2]}.${m[1] ? 'gif' : 'png'}?size=48">` : escHtml(tag || ''); };
    const nextCount = (boostData.stats.count || 0) + 1;
    const fillSample = (t) => t.split('{mention}').join('@' + me.username).split('{user}').join(me.username).split('{server}').join(guildMeta ? guildMeta.name : 'Your Server').split('{count}').join(String(nextCount)).split('{tier}').join(String(boostData.stats.tier || 0));
    const bold = (text) => escHtml(text).split('**').map((part, i) => i % 2 ? `<b>${part}</b>` : part).join('');
    function paint() {
      const emoji = $('#bsEmoji').value.trim() || boostData.defaults.emoji;
      const title = fillSample($('#bsTitle').value.trim() || boostData.defaults.title);
      const desc = fillSample($('#bsDesc').value.trim() || boostData.defaults.description);
      $('#bsPvTitle').innerHTML = `${emojiHtml(emoji)} ${escHtml(title)}`.trim();
      $('#bsPvDesc').innerHTML = bold(desc);
      $('#bsPvFoot').textContent = `${guildMeta ? guildMeta.name : 'Your Server'} • Boost #${nextCount}`;
    }
    ['input', 'change'].forEach(ev => boostCard.addEventListener(ev, paint)); paint();
    $('#bsSave').onclick = async () => {
      const st = $('#bsStatus'), btn = $('#bsSave'); btn.disabled = true; flash(st, 'Saving…');
      const r = await sendJson(`/api/guilds/${guildId}/boost`, 'PATCH', { enabled: $('#bsEnabled').checked, channel_id: $('#bsChannel').value || null, emoji: $('#bsEmoji').value, title: $('#bsTitle').value, description: $('#bsDesc').value });
      btn.disabled = false;
      if (r.ok) { boostData = r.data; flash(st, 'Saved.', true); setBadge(boostCard, boostData.enabled); setDot('boost', boostData.enabled); }
      else { $('#bsEnabled').checked = boostData.enabled; flash(st, r.data.error || 'Could not save — try again.', false); }
    };
    $('#bsTest').onclick = async () => {
      const st = $('#bsStatus'); flash(st, 'Sending preview…');
      const r = await sendJson(`/api/guilds/${guildId}/boost/test`, 'POST');
      flash(st, r.ok ? 'Preview sent to the channel.' : (r.data.error || 'Could not send the preview.'), r.ok);
    };
  }

  // ---------------- Giveaways ----------------
  let gwData = null;
  const normGw = (raw) => ({ active: Array.isArray(raw.active) ? raw.active : [], history: Array.isArray(raw.history) ? raw.history : [], limits: raw.limits || { max_active: 10, max_winners: 20, max_days: 7 } });
  if (gwRes && gwRes.ok) { gwData = normGw(await gwRes.json()); }
  let gwCard = null;
  if (gwData) {
    ICON.giveaways = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="3.5" y="9" width="17" height="4" rx="1"/><path d="M5 13v7h14v-7M12 9v11"/><path d="M12 9c-2.5 0-4-1-4-2.5S9 4 10 4c1.4 0 2 2.5 2 5zm0 0c2.5 0 4-1 4-2.5S15 4 14 4c-1.4 0-2 2.5-2 5z"/></svg>';
    gwCard = makePanelPage('giveaways', accent(ICON.giveaways), 'Giveaways', 'Start giveaways without typing commands, and end or reroll them from here.', gwData.active.length > 0, `
      <div class="inline-form" style="border-top:none;padding-top:0;">
        <h3>Start a giveaway</h3>
        <div class="field"><label for="gwPrize">Prize</label><input type="text" id="gwPrize" maxlength="200" placeholder="e.g. 1 month of Nitro"></div>
        <div class="field"><label for="gwDesc">Details (optional)</label><textarea id="gwDesc" rows="2" maxlength="1000" placeholder="Rules, how to claim, anything members should know"></textarea></div>
        <div class="field-row">
          <div class="field"><label for="gwChannel">Post in</label><select id="gwChannel">${chanOptions('', '— Choose a channel —')}</select></div>
          <div class="field"><label for="gwWinners">Winners</label><input type="number" id="gwWinners" min="1" max="${gwData.limits.max_winners}" value="1"></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="gwDur">Runs for</label><input type="number" id="gwDur" min="1" value="24"></div>
          <div class="field"><label for="gwUnit">Unit</label><select id="gwUnit"><option value="60">minutes</option><option value="3600" selected>hours</option><option value="86400">days</option></select></div>
        </div>
        <div class="field-row">
          <div class="field"><label for="gwReq">Only members with role (optional)</label><select id="gwReq"><option value="">— Everyone can enter —</option>${roles.map(r => `<option value="${escHtml(r.id)}">@${escHtml(r.name)}</option>`).join('')}</select></div>
          <div class="field"><label for="gwWin">Give winners a role (optional)</label><select id="gwWin"><option value="">— No role —</option>${roles.filter(r => !r.managed).map(r => `<option value="${escHtml(r.id)}">@${escHtml(r.name)}</option>`).join('')}</select></div>
        </div>
        <div class="save-row" style="margin-top:6px;"><button class="btn btn-primary" id="gwStart" type="button">Start giveaway</button><span class="save-status" id="gwStatus"></span></div>
      </div>
      <div class="list-head"><h3>Running</h3><span class="soon-note" id="gwActiveCount"></span></div>
      <div class="row-list" id="gwActive"></div>
      <div class="list-head"><h3>Past giveaways</h3><button type="button" class="btn btn-ghost btn-sm" id="gwRefresh">Refresh</button></div>
      <div class="row-list" id="gwHistory"></div>`);
    const $ = (sel) => gwCard.querySelector(sel);
    const base = `/api/guilds/${guildId}/giveaways`;
    const chanLabel = (g) => g.channel_name ? '#' + g.channel_name : 'unknown channel';
    const roleChip = (id, label) => { const r = roles.find(x => String(x.id) === String(id)); return id ? `<span class="tag-chip">${escHtml(label)}: ${escHtml(r ? '@' + r.name : 'deleted role')}</span>` : ''; };
    const remaining = (ts) => {
      const s = Math.max(0, Math.floor(ts - Date.now() / 1000));
      if (s < 60) return 'less than a minute';
      const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
      return d ? `${d} d ${h} h` : (h ? `${h} h ${m} m` : `${m} m`);
    };
    const when = (ts) => new Date(ts * 1000).toLocaleString(undefined, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
    const refreshChrome = () => { setBadge(gwCard, gwData.active.length > 0); setDot('giveaways', gwData.active.length > 0); $('#gwActiveCount').textContent = `${gwData.active.length} of ${gwData.limits.max_active}`; };

    function renderActive() {
      const list = $('#gwActive'); list.innerHTML = ''; refreshChrome();
      if (!gwData.active.length) { list.appendChild(el(`<div class="row-empty">No giveaways are running. Start one above.</div>`)); return; }
      gwData.active.forEach(g => {
        const row = el(`
          <div class="row-item gw-row">
            <div class="row-main">
              <div class="row-title">${escHtml(g.prize)}</div>
              <div class="row-meta"><span class="tag-chip">${escHtml(chanLabel(g))}</span><span class="tag-chip">${g.winner_count} winner${g.winner_count > 1 ? 's' : ''}</span><span class="tag-chip tag-chip-accent">${g.entries} entr${g.entries === 1 ? 'y' : 'ies'}</span>${roleChip(g.required_role, 'Needs')}${roleChip(g.winner_role, 'Prize role')}</div>
              <div class="row-sub">Ends in <b class="gw-left" data-ends="${g.ends_ts}">${escHtml(remaining(g.ends_ts))}</b> · ${escHtml(when(g.ends_ts))} · hosted by ${escHtml(g.host.name)} · <a class="soc-name" href="${escHtml(g.jump_url)}" target="_blank" rel="noopener noreferrer">View message</a></div>
              <div class="soc-report" hidden></div>
            </div>
            <div class="row-actions"><button type="button" class="btn btn-ghost btn-sm">End now</button></div>
          </div>`);
        armedClick(row.querySelector('button'), async () => {
          const r = await sendJson(`${base}/${g.id}/end`, 'POST');
          const rep = row.querySelector('.soc-report');
          if (r.ok) { await reload(); } else { rep.hidden = false; rep.className = 'soc-report soc-warn'; rep.textContent = r.data.error || 'Could not end it.'; }
        });
        list.appendChild(row);
      });
    }
    function renderHistory() {
      const list = $('#gwHistory'); list.innerHTML = '';
      if (!gwData.history.length) { list.appendChild(el(`<div class="row-empty">Finished giveaways show up here, so you can reroll a winner.</div>`)); return; }
      gwData.history.forEach(g => {
        const names = g.winners.length ? g.winners.map(w => escHtml(w.name)).join(', ') : 'No winners';
        const row = el(`
          <div class="row-item gw-row">
            <div class="row-main">
              <div class="row-title">${escHtml(g.prize)}</div>
              <div class="row-meta"><span class="tag-chip">${escHtml(chanLabel(g))}</span><span class="tag-chip">${g.entries} entr${g.entries === 1 ? 'y' : 'ies'}</span></div>
              <div class="row-sub">Winners: ${names} · ended ${escHtml(timeAgo(new Date((g.ended_ts || g.ends_ts) * 1000).toISOString()))}</div>
              <div class="soc-report" hidden></div>
            </div>
            ${g.entries ? `<div class="row-actions"><input class="gw-count" type="number" min="1" max="${g.winner_count}" value="1" aria-label="How many winners to draw"><button type="button" class="btn btn-ghost btn-sm">Reroll</button></div>` : ''}
          </div>`);
        const btn = row.querySelector('button');
        if (btn) armedClick(btn, async () => {
          const n = Math.max(1, parseInt(row.querySelector('.gw-count').value, 10) || 1);
          const r = await sendJson(`${base}/${g.id}/reroll`, 'POST', { count: n });
          const rep = row.querySelector('.soc-report'); rep.hidden = false;
          rep.className = 'soc-report' + (r.ok ? '' : ' soc-warn');
          rep.textContent = r.ok ? `Rerolled in ${chanLabel(g)}: ${r.data.winners.map(w => w.name).join(', ')}` : (r.data.error || 'Could not reroll.');
        });
        list.appendChild(row);
      });
    }
    async function reload() {
      const r = await sendJson(base, 'GET');
      if (r.ok) { gwData = normGw(r.data); renderActive(); renderHistory(); }
    }
    $('#gwRefresh').onclick = reload;
    $('#gwStart').onclick = async () => {
      const st = $('#gwStatus'), btn = $('#gwStart');
      if (!$('#gwPrize').value.trim()) { flash(st, 'Enter the prize first.', false); return; }
      if (!$('#gwChannel').value) { flash(st, 'Choose the channel to post in.', false); return; }
      const secs = Math.floor((parseFloat($('#gwDur').value) || 0) * parseInt($('#gwUnit').value, 10));
      if (secs < 60 || secs > gwData.limits.max_days * 86400) { flash(st, `Choose a duration between 1 minute and ${gwData.limits.max_days} days.`, false); return; }
      btn.disabled = true; flash(st, 'Starting…');
      const r = await sendJson(base, 'POST', { prize: $('#gwPrize').value, description: $('#gwDesc').value, channel_id: $('#gwChannel').value || null, winner_count: parseInt($('#gwWinners').value, 10) || 0, duration_seconds: secs, required_role_id: $('#gwReq').value || null, winner_role_id: $('#gwWin').value || null });
      btn.disabled = false;
      if (!r.ok) { flash(st, r.data.error || 'Could not start the giveaway.', false); return; }
      $('#gwPrize').value = ''; $('#gwDesc').value = ''; flash(st, 'Giveaway started — it’s live in the channel.', true);
      await reload();
    };
    renderActive(); renderHistory();
    clearInterval(window.__gwTimer);
    window.__gwTimer = setInterval(() => { document.querySelectorAll('.gw-left').forEach(n => { n.textContent = remaining(parseFloat(n.getAttribute('data-ends'))); }); }, 30000);
  }

  // ---------------- Overview ----------------
  {
    const systems = [
      { key: 'leveling', name: 'Level & XP', desc: 'XP, levels and role rewards', on: lvl.enabled },
      { key: 'antinuke', name: 'Anti-Nuke', desc: 'Stops mass deletes and bans', on: an.enabled },
      { key: 'antispam', name: 'Antispam', desc: 'Honeypot channel for spam bots', on: as_.enabled },
      { key: 'tickets', name: 'Ticket System', desc: tix.panels.length ? `${tix.panels.length} panel${tix.panels.length > 1 ? 's' : ''} set up` : 'Support panels and ticket channels', on: tix.panels.length > 0 },
      { key: 'components', name: 'Message Components', desc: 'Messages with link and reply buttons', on: comps.components.length > 0 },
      vfData ? { key: 'verification', name: 'Verification', desc: 'Captcha check for new members', on: vfData.enabled } : null,
      wcData ? { key: 'welcome', name: 'Welcome & Goodbye', desc: 'Greet and farewell messages', on: wcOn() } : null,
      arData ? { key: 'autoresponse', name: 'Auto-Response', desc: arData.entries.length ? `${arData.entries.length} response${arData.entries.length > 1 ? 's' : ''}` : 'Keyword replies', on: arData.enabled && arData.entries.length > 0 } : null,
      amData ? { key: 'automod', name: 'AutoMod', desc: "Discord's built-in word and mention filters", on: amOn() } : null,
      gwData ? { key: 'giveaways', name: 'Giveaways', desc: gwData.active.length ? `${gwData.active.length} running` : 'Start and manage giveaways', on: gwData.active.length > 0 } : null,
      boostData ? { key: 'boost', name: 'Boost Notifications', desc: 'Thank members who boost', on: boostData.enabled } : null,
      socData ? { key: 'notifications', name: 'Social Notifications', desc: socData.subs.length ? `${socData.subs.length} account${socData.subs.length > 1 ? 's' : ''} tracked` : (socData.access.reason === 'premium' ? 'Premium to add more' : '1 free account per server'), on: socOn() } : null,
    ].filter(Boolean);

    const checks = [];
    const add = (level, title, detail) => checks.push({ level, title, detail });
    if (ovData) {
      ovData.permissions.filter(p => !p.ok).forEach(p => add('warn', `The bot is missing ${p.label}`, `Needed for ${p.why}.`));
      if (ovData.roles_above_bot > 0) add('info', `${ovData.roles_above_bot} role${ovData.roles_above_bot > 1 ? 's are' : ' is'} above the bot`, `The bot can’t assign or remove roles higher than “${ovData.bot_top_role}”. Move its role up in Server Settings → Roles if a feature needs that.`);
    }
    if (as_.enabled && !as_.trap_channel) add('warn', 'Antispam is on but has no honeypot channel', 'Nothing will trigger until you pick one.');
    const unposted = tix.panels.filter(p => !p.is_live).length;
    if (unposted) add('warn', `${unposted} ticket panel${unposted > 1 ? 's are' : ' is'} saved but not posted`, 'Members can’t open tickets until the panel is posted in a channel.');
    if (!an.enabled) add('info', 'Anti-Nuke is off', 'Turn it on to react to mass channel deletes, bans and risky permission grants.');
    if (amData && !amData.can_manage) add('info', 'AutoMod rules can’t be managed yet', 'Give the bot the Manage Server permission to create and view AutoMod rules.');
    if (!checks.length) add('ok', 'Everything looks good', 'No problems found with the bot’s permissions or your enabled systems.');
    const iconFor = { ok: '✓', warn: '!', info: 'i' };
    const sortedChecks = checks.slice().sort((a, b) => ({ warn: 0, info: 1, ok: 2 }[a.level] - { warn: 0, info: 1, ok: 2 }[b.level]));
    const activeCount = systems.filter(s => s.on).length;

    const pane = el(`
      <div class="content-panel" data-panel="overview">
        <div class="panel-page-head">
          <div class="panel-page-icon">${accent(ICON.overview)}</div>
          <div><h1>Overview</h1><p>${escHtml(guildMeta ? guildMeta.name : 'Your server')} at a glance.</p></div>
        </div>
        ${ovData ? `<div class="ov-stats">
          <div class="ov-stat"><div class="ov-stat-label">Members</div><div class="ov-stat-value">${ovData.member_count.toLocaleString('en-US')}</div></div>
          <div class="ov-stat"><div class="ov-stat-label">Channels</div><div class="ov-stat-value">${ovData.channel_count.toLocaleString('en-US')}</div></div>
          <div class="ov-stat"><div class="ov-stat-label">Roles</div><div class="ov-stat-value">${ovData.role_count.toLocaleString('en-US')}</div></div>
          <div class="ov-stat"><div class="ov-stat-label">Systems on</div><div class="ov-stat-value">${activeCount}<span class="ov-of"> / ${systems.length}</span></div></div>
        </div>` : ''}
        <div class="panel">
          <div class="panel-head"><h2>Setup health</h2></div>
          <div class="vf-checks" style="margin-bottom:0;">
            ${sortedChecks.map(c => `<div class="vf-check ${c.level}"><div class="vf-check-icon">${iconFor[c.level]}</div><div><div class="vf-check-title">${escHtml(c.title)}</div><div class="vf-check-detail">${escHtml(c.detail)}</div></div></div>`).join('')}
          </div>
        </div>
        <div class="panel">
          <div class="panel-head"><h2>Systems</h2></div>
          <div class="ov-systems" id="ovSystems"></div>
        </div>
      </div>`);
    const grid = pane.querySelector('#ovSystems');
    systems.forEach(s => {
      const card = el(`<button type="button" class="ov-system"><div class="ov-system-top"><span class="ov-system-name">${escHtml(s.name)}</span><span class="status-badge ${s.on ? 'on' : 'off'}">${s.on ? 'On' : 'Off'}</span></div><div class="ov-system-desc">${escHtml(s.desc)}</div></button>`);
      card.onclick = () => showSystem(s.key);
      grid.appendChild(card);
    });
    content.appendChild(pane);
  }

  // ---------------- Sidebar registration + default view ----------------
  addSidebarItem('overview', ICON.overview, 'Overview', '');
  addSidebarItem('leveling', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M4 20V10M12 20V4M20 20v-7"/></svg>', 'Level & XP', lvl.enabled ? 'on' : 'off');
  addSidebarItem('antinuke', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/></svg>', 'Anti-Nuke', an.enabled ? 'on' : 'off');
  addSidebarItem('antispam', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6l8-4z"/><path d="M9 12l2 2 4-4"/></svg>', 'Antispam', as_.enabled ? 'on' : 'off');
  addSidebarItem('tickets', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="4" y="5" width="16" height="14" rx="2"/><path d="M4 10h16"/></svg>', 'Ticket System', tix.panels.length ? 'on' : 'off');
  addSidebarItem('components', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="4" y="4" width="16" height="16" rx="3"/><path d="M9 9h6M9 13h6M9 17h3"/></svg>', 'Message Components', comps.components.length ? 'on' : 'off');
  if (vfData) addSidebarItem('verification', '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M9 12l2 2 4-4M7.5 3.5L12 2l4.5 1.5L18 8l-1 8-5 4-5-4-1-8z"/></svg>', 'Verification', vfData.enabled ? 'on' : 'off');
  if (wcData) addSidebarItem('welcome', ICON.welcome, 'Welcome & Goodbye', wcOn() ? 'on' : 'off');
  if (arData) addSidebarItem('autoresponse', ICON.autoresponse, 'Auto-Response', (arData.enabled && arData.entries.length) ? 'on' : 'off');
  if (amData) addSidebarItem('automod', ICON.automod, 'AutoMod', amOn() ? 'on' : 'off');
  if (gwData) addSidebarItem('giveaways', ICON.giveaways, 'Giveaways', gwData.active.length ? 'on' : 'off');
  if (boostData) addSidebarItem('boost', ICON.boost, 'Boost Notifications', boostData.enabled ? 'on' : 'off');
  if (socData) addSidebarItem('notifications', ICON.notifications, 'Social Notifications', socOn() ? 'on' : 'off');
  sidebarNav.appendChild(el(`<div class="sidebar-divider"></div>`));
  if (modData) addSidebarItem('moderation', ICON.moderation, 'Moderation', '');
  else addSidebarComingSoon('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6l8-4z"/></svg>', 'Moderation');
  if (!vfData) {
  addSidebarComingSoon('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><path d="M9 12l2 2 4-4M7.5 3.5L12 2l4.5 1.5L18 8l-1 8-5 4-5-4-1-8z"/></svg>', 'Verification');
  }
  // ---------------- Quick system switcher (phones / tablets) ----------------
  // A pill pinned under the header: shows where you are, opens a one-tap list
  // of every system, and has ‹ › to step through them. Hidden on desktop,
  // where the sidebar is already sticky.
  const sysBar = el(`
    <div class="sys-bar" id="sysBar">
      <button type="button" class="sys-bar-arrow" id="sysPrev" aria-label="Previous system">&lsaquo;</button>
      <button type="button" class="sys-bar-main" id="sysBarBtn" aria-haspopup="true" aria-expanded="false">
        <span class="sys-bar-icon" id="sysBarIcon"></span>
        <span class="sys-bar-label" id="sysBarLabel"></span>
        <span class="sidebar-dot off" id="sysBarDot"></span>
        <span class="sys-bar-chev">&#9662;</span>
      </button>
      <button type="button" class="sys-bar-arrow" id="sysNext" aria-label="Next system">&rsaquo;</button>
    </div>
  `);
  const sysSheet = el(`<div class="sys-sheet" id="sysSheet" hidden><div class="sys-sheet-backdrop"></div><div class="sys-sheet-list" role="menu"></div></div>`);
  shell.insertBefore(sysBar, content);
  shell.appendChild(sysSheet);

  const sysItems = () => [...sidebarNav.querySelectorAll('.sidebar-item')];
  function sysActiveKey() {
    const a = sidebarNav.querySelector('.sidebar-item.active');
    return a ? a.getAttribute('data-target') : null;
  }
  function updateSysBar() {
    const a = sidebarNav.querySelector('.sidebar-item.active');
    if (!a) return;
    const svg = a.querySelector('svg');
    const dot = a.querySelector('.sidebar-dot');
    sysBar.querySelector('#sysBarIcon').innerHTML = svg ? svg.outerHTML : '';
    sysBar.querySelector('#sysBarLabel').textContent = a.querySelector('.sidebar-item-label').textContent;
    sysBar.querySelector('#sysBarDot').className = 'sidebar-dot ' + (dot && dot.classList.contains('on') ? 'on' : 'off');
  }
  // Dots flip when a system is enabled/disabled from its own page — keep the pill in sync.
  new MutationObserver(updateSysBar).observe(sidebarNav, { subtree: true, attributes: true, attributeFilter: ['class'] });

  function renderSysSheet() {
    const list = sysSheet.querySelector('.sys-sheet-list');
    list.innerHTML = '';
    const activeKey = sysActiveKey();
    sysItems().forEach(it => {
      const key = it.getAttribute('data-target');
      const label = it.querySelector('.sidebar-item-label').textContent;
      const svg = it.querySelector('svg') ? it.querySelector('svg').outerHTML : '';
      if (!key) {
        list.appendChild(el(`<div class="sys-item disabled" aria-disabled="true">${svg}<span class="sys-item-label">${escHtml(label)}</span><span class="sidebar-soon">Soon</span></div>`));
        return;
      }
      const dot = it.querySelector('.sidebar-dot');
      const on = dot && dot.classList.contains('on');
      const btn = el(`<button type="button" class="sys-item ${key === activeKey ? 'active' : ''}" role="menuitem">${svg}<span class="sys-item-label">${escHtml(label)}</span><span class="sidebar-dot ${on ? 'on' : 'off'}"></span></button>`);
      btn.onclick = (e) => { e.stopPropagation(); closeSysSheet(); showSystem(key); };
      list.appendChild(btn);
    });
  }
  function openSysSheet() {
    renderSysSheet();
    const r = sysBar.getBoundingClientRect();
    const list = sysSheet.querySelector('.sys-sheet-list');
    list.style.top = (r.bottom + 8) + 'px';
    list.style.maxHeight = Math.max(160, window.innerHeight - r.bottom - 24) + 'px';
    sysSheet.hidden = false;
    sysBar.querySelector('#sysBarBtn').setAttribute('aria-expanded', 'true');
  }
  function closeSysSheet() {
    sysSheet.hidden = true;
    sysBar.querySelector('#sysBarBtn').setAttribute('aria-expanded', 'false');
  }
  function stepSystem(dir) {
    const keys = sysItems().map(i => i.getAttribute('data-target')).filter(Boolean);
    const i = keys.indexOf(sysActiveKey());
    if (i < 0 || keys.length < 2) return;
    showSystem(keys[(i + dir + keys.length) % keys.length]);
  }
  // After switching, bring the top of the new page into view — otherwise you
  // land wherever the previous (taller or shorter) page happened to be scrolled.
  function scrollToContentTop() {
    const barVisible = sysBar.offsetParent !== null;
    const offset = 72 + (barVisible ? sysBar.offsetHeight + 20 : 0) + 8;
    const delta = content.getBoundingClientRect().top - offset;
    if (delta < 0) window.scrollTo({ top: window.pageYOffset + delta, behavior: 'auto' });
  }

  sysBar.querySelector('#sysBarBtn').onclick = (e) => { e.stopPropagation(); if (sysSheet.hidden) openSysSheet(); else closeSysSheet(); };
  sysBar.querySelector('#sysPrev').onclick = (e) => { e.stopPropagation(); stepSystem(-1); };
  sysBar.querySelector('#sysNext').onclick = (e) => { e.stopPropagation(); stepSystem(1); };
  // Close on tap-outside / Esc only — never on scroll, so the list stays scrollable on small screens.
  sysSheet.querySelector('.sys-sheet-backdrop').onclick = closeSysSheet;
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && sysSheet.isConnected && !sysSheet.hidden) closeSysSheet(); });

  // Remember where you were: re-renders (e.g. after posting a panel) and reloads
  // land back on the same system instead of jumping to the first one.
  const hashKey = (window.location.hash || '').replace('#', '');
  const hashItem = sysItems().find(b => b.getAttribute('data-target') === hashKey);
  showSystem(hashItem ? hashKey : 'overview', { initial: true });
}

// ---------------- Orders: "My orders" (buyers) and the admin review queue ----------------
async function jsonCall(path, method, body) {
  const res = await api(path, { method, body: body === undefined ? undefined : JSON.stringify(body) });
  let data = {}; try { data = await res.json(); } catch (e) {}
  return { ok: res.ok, status: res.status, data };
}

function timeAgo(iso) {
  const t = Date.parse(iso); if (!t) return '';
  const m = Math.floor((Date.now() - t) / 60000);
  if (m < 1) return 'just now';
  if (m < 60) return m + ' min ago';
  const h = Math.floor(m / 60);
  if (h < 24) return h + (h === 1 ? ' hour ago' : ' hours ago');
  const d = Math.floor(h / 24);
  return d + (d === 1 ? ' day ago' : ' days ago');
}

function orderStatus(o, admin) {
  if (o.status === 'fulfilled') return { label: admin ? 'Approved' : 'Approved', cls: 'on' };
  if (o.status === 'cancelled') return { label: admin ? 'Rejected' : 'Not approved', cls: 'off' };
  return { label: admin ? 'Pending' : 'Waiting for verification', cls: 'warn' };
}

function orderHeader(o, admin) {
  const st = orderStatus(o, admin);
  return `
    <div class="oc-top">
      <div class="oc-title">${escHtml(PRODUCT_LABELS[o.product] || o.product)} · ${escHtml(o.plan_label)}</div>
      <span class="status-badge ${st.cls}">${st.label}</span>
    </div>
    <div class="oc-meta"><span class="mono">#${escHtml(o.id)}</span><span>$${escHtml(o.price)}</span><span>${escHtml(timeAgo(o.created_at))}</span></div>`;
}

function buyerOrderCard(o) {
  let note = 'We’re checking your payment proof. You’ll get a DM from VALLENT EXS as soon as it’s done.';
  if (o.status === 'fulfilled') note = o.product === 'badge' && !o.activated ? 'Payment verified. The team will set up your badge shortly.' : 'Activated on your account.';
  if (o.status === 'cancelled') note = 'This order wasn’t approved.' + (o.reason ? ' Reason: ' + o.reason : '') + ' Questions? Mention the order ID in the support server.';
  return el(`<div class="oc oc-single"><div class="oc-main">${orderHeader(o, false)}<div class="oc-note">${escHtml(note)}</div></div></div>`);
}

async function renderMyOrders(me) {
  app.innerHTML = '';
  app.appendChild(el(`<a class="back-link" href="/dashboard">&larr; Back to dashboard</a>`));
  const wrap = el(`<div class="orders-wrap"><h1 class="page-title">My orders</h1><p class="page-sub">Everything you’ve bought from the website, and where each order stands.</p><div id="ocList"></div></div>`);
  app.appendChild(wrap);
  const list = wrap.querySelector('#ocList');
  const perksRes = await jsonCall('/api/me/perks', 'GET');
  if (perksRes.ok && perksRes.data && perksRes.data.premium && perksRes.data.noprefix) {   // optional extra: never block the order list
    const pk = perksRes.data;
    const state = (st) => st.permanent ? { line: 'Active — permanent', cls: 'on' } : (st.active ? { line: st.expires ? 'Active until ' + new Date(st.expires).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }) : 'Active', cls: 'on' } : { line: 'Not active', cls: 'off' });
    const card = (title, st, note, renewHref) => { const s = state(st); return `
      <div class="perk-card"><div class="perk-card-top"><span class="perk-card-title">${title}</span><span class="status-badge ${s.cls}">${s.cls === 'on' ? 'Active' : 'Inactive'}</span></div>
        <div class="perk-card-line">${escHtml(note || s.line)}</div>
        <a class="btn btn-ghost btn-sm" href="${renewHref}">${s.cls === 'on' && !st.permanent ? 'Extend' : (st.permanent ? 'Details' : 'Get it')}</a></div>`; };
    const nopNote = pk.noprefix_via_premium ? 'Included with your Premium' : null;
    wrap.insertBefore(el(`<div class="perk-grid">${card('Premium', pk.premium, null, 'https://vallentexs.web.id/pricing.html')}${card('No-Prefix', pk.noprefix_via_premium ? Object.assign({}, pk.premium) : pk.noprefix, nopNote, 'https://vallentexs.web.id/pricing.html')}</div>`), list);
  }
  const r = await jsonCall('/api/orders', 'GET');
  if (!r.ok) { list.appendChild(el(`<div class="panel">Couldn’t load your orders. Try again in a moment.</div>`)); return; }
  if (!r.data.orders.length) {
    list.appendChild(el(`<div class="panel orders-empty"><h2>No orders yet</h2><p>When you buy Premium, No-Prefix or a custom badge, it shows up here.</p><a class="btn btn-primary" href="https://vallentexs.web.id/pricing.html">See pricing</a></div>`));
    return;
  }
  r.data.orders.forEach(o => list.appendChild(buyerOrderCard(o)));
}

function adminOrderCard(o, onChange) {
  const canActivate = o.product === 'premium' || o.product === 'noprefix';
  const pending = o.status === 'pending';
  let decided = '';
  const by = o.decided_by_name ? ' by ' + o.decided_by_name : '';
  if (o.status === 'fulfilled') decided = (o.activated ? 'Approved and activated automatically' : 'Approved (activate manually)') + by + (o.decided_at ? ' · ' + timeAgo(o.decided_at) : '');
  if (o.status === 'cancelled') decided = 'Rejected' + by + (o.decided_at ? ' · ' + timeAgo(o.decided_at) : '') + (o.reason ? ' — ' + o.reason : '');
  const card = el(`
    <div class="oc">
      <div class="oc-main">
        ${orderHeader(o, true)}
        <div class="oc-buyer"><span class="oc-buyer-name">${escHtml(o.username)}</span><span class="mono oc-uid">${escHtml(o.uid)}</span><button type="button" class="co-copy" data-copy="${escHtml(o.uid)}">Copy ID</button></div>
        ${decided ? `<div class="oc-note">${escHtml(decided)}</div>` : ''}
        ${pending ? `
          <div class="oc-actions">
            <button type="button" class="btn btn-primary btn-sm" data-act="approve">${canActivate ? 'Approve & activate' : 'Approve'}</button>
            <button type="button" class="btn btn-ghost btn-sm" data-act="reject">Reject</button>
          </div>
          ${canActivate ? '' : `<div class="oc-note">Custom badges are set up by hand — approve after you’ve checked the payment, then create the badge yourself.</div>`}
          <div class="oc-reject" hidden>
            <input type="text" maxlength="200" placeholder="Reason (optional, sent to the buyer)">
            <div class="oc-reject-row"><button type="button" class="btn btn-danger btn-sm" data-act="reject-confirm">Reject order</button><button type="button" class="btn btn-ghost btn-sm" data-act="reject-cancel">Cancel</button></div>
          </div>` : ''}
        <div class="save-status oc-status"></div>
      </div>
      <div class="oc-side">${o.has_proof
        ? `<button type="button" class="oc-proof" aria-label="Enlarge payment proof"><img loading="lazy" alt="Payment proof" src="/api/admin/orders/${encodeURIComponent(o.id)}/proof"></button>`
        : `<div class="oc-noproof">${pending ? 'No proof on file' : 'Proof deleted'}</div>`}</div>
    </div>`);
  const status = card.querySelector('.oc-status');
  const say = (text, ok) => { status.textContent = text; status.className = 'save-status oc-status' + (ok === true ? ' ok' : (ok === false ? ' err' : '')); };
  const proofBtn = card.querySelector('.oc-proof');
  if (proofBtn) proofBtn.onclick = () => openLightbox(proofBtn.querySelector('img').src, 'proof');
  const copyBtn = card.querySelector('.co-copy');
  if (copyBtn) copyBtn.onclick = () => copyText(o.uid, copyBtn);

  async function decide(decision, extra) {
    card.querySelectorAll('button').forEach(b => { b.disabled = true; });
    say('Working…');
    const r = await jsonCall(`/api/admin/orders/${encodeURIComponent(o.id)}/decision`, 'POST', Object.assign({ decision }, extra));
    if (r.ok) { onChange(r.data.order, r.data.note); return; }
    card.querySelectorAll('button').forEach(b => { b.disabled = false; });
    if (r.data.order) { onChange(r.data.order, r.data.error); return; }   // someone else already decided it
    say(r.data.error || 'Something went wrong — try again.', false);
  }
  const approve = card.querySelector('[data-act="approve"]');
  if (approve) {
    const label = approve.textContent;
    approve.onclick = () => {
      if (approve.dataset.armed) { decide('approve', { activate: canActivate }); return; }
      approve.dataset.armed = '1'; approve.textContent = canActivate ? 'Confirm: grant access' : 'Confirm approve';
      setTimeout(() => { if (approve.isConnected && approve.dataset.armed) { delete approve.dataset.armed; approve.textContent = label; } }, 4000);
    };
    const reject = card.querySelector('[data-act="reject"]'), box = card.querySelector('.oc-reject');
    reject.onclick = () => { box.hidden = false; reject.hidden = true; box.querySelector('input').focus(); };
    card.querySelector('[data-act="reject-cancel"]').onclick = () => { box.hidden = true; reject.hidden = false; };
    card.querySelector('[data-act="reject-confirm"]').onclick = () => decide('reject', { reason: box.querySelector('input').value });
  }
  return card;
}

async function renderAdminOrders(me) {
  app.innerHTML = '';
  app.appendChild(el(`<a class="back-link" href="/dashboard">&larr; Back to dashboard</a>`));
  if (!me.is_admin) { app.appendChild(el(`<div class="panel"><h2>No access</h2><p style="color:var(--muted);margin-top:8px;">This page is only for the bot owner and Moonkeepers.</p></div>`)); return; }
  const wrap = el(`
    <div class="orders-wrap">
      <div class="orders-toolbar"><div><h1 class="page-title">Orders</h1><p class="page-sub" style="margin-bottom:20px;">Check the payment proof, then approve or reject. Premium and No-Prefix activate automatically and the buyer gets a DM.</p></div></div>
      <div class="oc-toast" id="ocToast" hidden></div>
      <div class="tix-tabs" id="ocTabs">
        <button class="tix-tab active" data-f="pending" type="button">Pending <span class="oc-count" data-c="pending"></span></button>
        <button class="tix-tab" data-f="fulfilled" type="button">Approved</button>
        <button class="tix-tab" data-f="cancelled" type="button">Rejected</button>
        <button class="tix-tab" data-f="all" type="button">All</button>
        <button class="btn btn-ghost btn-sm oc-refresh" id="ocRefresh" type="button">Refresh</button>
      </div>
      <div id="ocList"></div>
    </div>`);
  app.appendChild(wrap);
  let orders = [], filter = 'pending', toastTimer = null;
  const list = wrap.querySelector('#ocList');
  const toastEl = wrap.querySelector('#ocToast');
  function toast(text, ok) {
    toastEl.textContent = text; toastEl.className = 'oc-toast' + (ok ? '' : ' err'); toastEl.hidden = false;
    clearTimeout(toastTimer); toastTimer = setTimeout(() => { toastEl.hidden = true; }, 6000);
  }
  function paint() {
    const pendingN = orders.filter(o => o.status === 'pending').length;
    const badge = wrap.querySelector('[data-c="pending"]'); badge.textContent = pendingN ? pendingN : ''; badge.hidden = !pendingN;
    list.innerHTML = '';
    const shown = orders.filter(o => filter === 'all' || o.status === filter);
    if (!shown.length) {
      list.appendChild(el(`<div class="panel orders-empty"><h2>${filter === 'pending' ? 'Nothing waiting' : 'Nothing here yet'}</h2><p>${filter === 'pending' ? 'New orders show up here and in your DMs.' : 'Orders with this status will appear here.'}</p></div>`));
      return;
    }
    shown.forEach(o => {
      const card = adminOrderCard(o, (updated, note) => {
        const i = orders.findIndex(x => x.id === updated.id); if (i >= 0) orders[i] = updated;
        paint();
        const verb = updated.status === 'fulfilled' ? 'approved' : (updated.status === 'cancelled' ? 'rejected' : 'updated');
        toast(`Order #${updated.id} ${verb}. ${note || ''}`, !(note || '').toLowerCase().includes('already'));
      });
      card.setAttribute('data-oid', o.id);
      list.appendChild(card);
    });
  }
  async function load() {
    const r = await jsonCall('/api/admin/orders', 'GET');
    if (!r.ok) { list.innerHTML = ''; list.appendChild(el(`<div class="panel">Couldn’t load orders. Try again in a moment.</div>`)); return; }
    orders = r.data.orders; paint();
  }
  wrap.querySelectorAll('#ocTabs .tix-tab').forEach(tab => { tab.onclick = () => {
    wrap.querySelectorAll('#ocTabs .tix-tab').forEach(t => t.classList.toggle('active', t === tab));
    filter = tab.getAttribute('data-f'); paint();
  }; });
  wrap.querySelector('#ocRefresh').onclick = load;
  await load();
}

async function boot() {
  const meRes = await api('/api/me');
  const me = await meRes.json();
  renderNav(me);
  if (!me.logged_in) { renderLogin(); return; }

  const parts = window.location.pathname.split('/').filter(Boolean);
  if (parts.length === 2 && parts[0] === 'dashboard' && parts[1] === 'checkout') {
    renderCheckout(me);
  } else if (parts.length === 2 && parts[0] === 'dashboard' && parts[1] === 'orders') {
    renderMyOrders(me);
  } else if (parts.length === 2 && parts[0] === 'dashboard' && parts[1] === 'admin') {
    renderAdminOrders(me);
  } else if (parts.length === 2 && parts[0] === 'dashboard') {
    renderGuildEditor(parts[1], me);
  } else {
    renderGuildPicker(me);
  }
}
boot();
</script>
</body>
</html>"""
