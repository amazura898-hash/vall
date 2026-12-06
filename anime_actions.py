"""
VALLENT EXS — Anime Actions (hug / slap / kiss / pat ... random anime GIFs)
=============================================================================
Self-contained, same design as sticker_tools.py / ticket_types.py /
antinuke.py — never imports anything from vallent.py. vallent.py only does
the command wiring (target resolution, cooldown, building the embed); this
module knows (1) which actions exist and what their messages say, and (2)
how to get a random anime GIF for one of them.

GIF sources (both free, no API key, SFW only)
---------------------------------------------
  primary   nekos.best v2   https://nekos.best/api/v2/<category>?amount=N
            -> {"results": [{"url", "anime_name", ...}]}   (200 req/min)
  fallback  waifu.pics      https://api.waifu.pics/sfw/<category>
            -> {"url": ...}

Why a small pool: asking for 10 GIFs per request means most commands are
answered instantly from memory, and the API sees ~10x fewer requests than
one-per-command would cause. The pool is in-memory only (nothing is
persisted) and refills itself when empty.

Why endpoint discovery: nekos.best adds/removes categories over time.
`/api/v2/endpoints` is asked once (and re-asked every few hours) so an
action whose category disappeared quietly falls back to waifu.pics instead
of failing. If discovery itself fails, categories are just tried directly.

Action modes
------------
  target    needs a target ("hug @user")
  optional  works with or without one ("wave" / "wave @user")
  solo      about the sender only ("cry", "dance"); any target is ignored
"""

import asyncio
import logging
import random
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Optional

import aiohttp
import discord

NEKOS_BASE   = "https://nekos.best/api/v2"
WAIFU_BASE   = "https://api.waifu.pics/sfw"
POOL_SIZE    = 10             # nekos.best allows 1..20 per request
HTTP_TIMEOUT = 6
ENDPOINTS_TTL = 6 * 3600
USER_AGENT   = "VallentEXS-DiscordBot/1.0 (anime reaction commands)"


log = logging.getLogger("anime_actions")

_CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d{15,25}>$")


def _valid_emoji(value) -> bool:
    """A full custom tag (<:name:id> / <a:name:id>) or a short plain-unicode emoji."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    return bool(_CUSTOM_EMOJI_RE.match(v)) or (0 < len(v) <= 8 and not v.startswith((":", "<")))


class ActionError(Exception):
    """Raised with a message that's safe to show the user as-is."""


@dataclass(frozen=True)
class Action:
    key: str
    mode: str                      # "target" | "optional" | "solo"
    emoji: str
    to_target: str = ""            # "{a}" = sender, "{b}" = target
    to_self: str = ""              # sender targeted themselves
    to_bot: str = ""               # sender targeted the bot
    solo: str = ""                 # no target (optional / solo modes)
    nekos: Optional[str] = None    # nekos.best category
    waifu: Optional[str] = None    # waifu.pics sfw category


def _t(key, emoji, to_target, to_self, to_bot, nekos=None, waifu=None):
    return Action(key, "target", emoji, to_target=to_target, to_self=to_self, to_bot=to_bot,
                  nekos=nekos if nekos is not None else key, waifu=waifu)


def _o(key, emoji, to_target, solo, nekos=None, waifu=None, to_self="", to_bot=""):
    return Action(key, "optional", emoji, to_target=to_target, solo=solo,
                  to_self=to_self or solo, to_bot=to_bot or to_target.replace("{b}", "me"),
                  nekos=nekos if nekos is not None else key, waifu=waifu)


def _s(key, emoji, solo, nekos=None, waifu=None):
    return Action(key, "solo", emoji, solo=solo, nekos=nekos if nekos is not None else key, waifu=waifu)


_ACTION_LIST = [
    # ── needs a target ───────────────────────────────────────────
    _t("hug", "🤗", "**{a}** hugs **{b}** tightly!",
       "**{a}** hugs themselves... somebody give them a real hug!",
       "Aww, thank you **{a}**! *hugs back* 💞", waifu="hug"),
    _t("kiss", "😘", "**{a}** kisses **{b}**! 💋",
       "**{a}** kisses the air... how lonely.",
       "W-what?! **{a}**, you can't just kiss a bot! >///<", waifu="kiss"),
    _t("slap", "👋", "**{a}** slaps **{b}**! Ouch!",
       "**{a}** slaps themselves. Why though?",
       "Hey! **{a}**, what did I ever do to you?!", waifu="slap"),
    _t("pat", "🫳", "**{a}** pats **{b}** on the head.",
       "**{a}** pats their own head. Good job, **{a}**!",
       "Thank you **{a}**! *happy bot noises*", waifu="pat"),
    _t("cuddle", "🥰", "**{a}** cuddles **{b}** close.",
       "**{a}** cuddles a pillow instead.",
       "Aww, **{a}**, you're so sweet! *cuddles back*", waifu="cuddle"),
    _t("poke", "👉", "**{a}** pokes **{b}**.",
       "**{a}** pokes themselves. Still there!",
       "Hey, stop poking me, **{a}**!", waifu="poke"),
    _t("bite", "😬", "**{a}** bites **{b}**! Nom!",
       "**{a}** bites themselves... that can't taste good.",
       "Ow! **{a}**, I'm not food!", waifu="bite"),
    _t("punch", "👊", "**{a}** punches **{b}**!",
       "**{a}** punches themselves. Please stop!",
       "Ouch! **{a}**, that's not nice!"),
    _t("tickle", "🤭", "**{a}** tickles **{b}**!",
       "**{a}** tries to tickle themselves... it doesn't work.",
       "Hehe, that tickles, **{a}**!"),
    _t("handhold", "🤝", "**{a}** holds **{b}**'s hand.",
       "**{a}** holds their own hand. It's okay.",
       "Aww, **{a}** is holding my hand!", waifu="handhold"),
    _t("highfive", "🙌", "**{a}** high-fives **{b}**!",
       "**{a}** high-fives the air. Nice one!",
       "High five, **{a}**! 🙌", waifu="highfive"),
    _t("feed", "🍙", "**{a}** feeds **{b}**. Say aaah~",
       "**{a}** feeds themselves. Yum!",
       "Thanks for the food, **{a}**! Nom nom."),
    _t("bonk", "🔨", "Bonk! **{a}** bonks **{b}** on the head.",
       "**{a}** bonks themselves. Self-discipline!",
       "Bonk?! **{a}**, no!", waifu="bonk"),
    _t("yeet", "🚀", "**{a}** yeets **{b}** into orbit!",
       "**{a}** yeets themselves. See you in space!",
       "**{a}** tried to yeet me, but I'm too heavy.", waifu="yeet"),
    _t("glomp", "🫂", "**{a}** glomps **{b}**!",
       "**{a}** glomps the nearest wall.",
       "Waaah! **{a}** glomped me!", nekos="", waifu="glomp"),
    _t("peck", "😚", "**{a}** gives **{b}** a little peck on the cheek.",
       "**{a}** pecks their own hand.",
       "Aww, **{a}**, you're making me blush!"),
    _t("carry", "🧍", "**{a}** carries **{b}** away!",
       "**{a}** carries themselves. Impressive.",
       "Put me down, **{a}**!"),
    _t("baka", "💢", "**{a}** calls **{b}** a baka!",
       "**{a}** called themselves a baka. Don't be so hard on yourself!",
       "I'm not a baka, **{a}**! ...Maybe a little."),

    # ── with or without a target ─────────────────────────────────
    _o("wave", "👋", "**{a}** waves at **{b}**!", "**{a}** waves hello!", waifu="wave"),
    _o("wink", "😉", "**{a}** winks at **{b}**.", "**{a}** winks.", waifu="wink"),
    _o("stare", "👀", "**{a}** stares at **{b}**...", "**{a}** stares into the void."),
    _o("nom", "😋", "**{a}** noms on **{b}**!", "**{a}** is eating. Nom nom nom.", waifu="nom"),
    _o("thumbsup", "👍", "**{a}** gives **{b}** a thumbs up!", "**{a}** gives a thumbs up!"),
    _o("blowkiss", "😘", "**{a}** blows a kiss to **{b}**!", "**{a}** blows a kiss to everyone!"),

    # ── just the sender ──────────────────────────────────────────
    _s("cry", "😢", "**{a}** is crying...", waifu="cry"),
    _s("laugh", "😂", "**{a}** is laughing out loud!"),
    _s("smile", "😊", "**{a}** smiles.", waifu="smile"),
    _s("happy", "😄", "**{a}** is so happy right now!", waifu="happy"),
    _s("blush", "😳", "**{a}** blushes.", waifu="blush"),
    _s("dance", "💃", "**{a}** dances!", waifu="dance"),
    _s("sleep", "😴", "**{a}** fell asleep... zzz"),
    _s("pout", "😤", "**{a}** pouts."),
    _s("smug", "😏", "**{a}** looks very smug.", waifu="smug"),
    _s("bored", "🥱", "**{a}** is bored."),
    _s("shrug", "🤷", "**{a}** shrugs."),
    _s("facepalm", "🤦", "**{a}** facepalms."),
    _s("yawn", "🥱", "**{a}** yawns."),
    _s("nod", "🙂", "**{a}** nods."),
    _s("nope", "🙅", "**{a}** says nope."),
    _s("think", "🤔", "**{a}** is thinking..."),
    _s("angry", "😠", "**{a}** is angry!"),
    _s("clap", "👏", "**{a}** claps."),
    _s("cringe", "😬", "**{a}** cringes.", nekos="", waifu="cringe"),
    _s("run", "🏃", "**{a}** runs away!"),
]

ACTIONS: dict = {a.key: a for a in _ACTION_LIST}

_emoji_overrides: dict = {}


def set_emoji_overrides(overrides: Optional[dict]) -> list:
    """Per-action emoji chosen by the bot owner (emoji_config.ANIME_EMOJI).
    Replaces any earlier overrides. Blank values mean 'use the default'.
    Returns the keys that were ignored (unknown action or invalid emoji)."""
    _emoji_overrides.clear()
    ignored = []
    for key, value in (overrides or {}).items():
        if not (isinstance(value, str) and value.strip()):
            continue
        if key in ACTIONS and _valid_emoji(value):
            _emoji_overrides[key] = value.strip()
        else:
            ignored.append(str(key))
    return ignored


def emoji_for(action: Action) -> str:
    """The emoji to show for this action: the owner's override, else the default.
    (Autocomplete lists keep using `action.emoji` — Discord can't render custom
    emoji inside autocomplete choices.)"""
    return _emoji_overrides.get(action.key, action.emoji)


# ══════════════════════════════════════════════════════════════════
# GIF POOL
# ══════════════════════════════════════════════════════════════════

@dataclass
class Gif:
    url: str
    anime: Optional[str]
    source: str                    # "nekos.best" | "waifu.pics"


_pools: dict = defaultdict(list)                 # action key -> [Gif]
_locks: dict = defaultdict(asyncio.Lock)         # one refill at a time per action
_gif_categories: Optional[set] = None            # nekos.best categories that serve GIFs
_endpoints_at: float = 0.0


def _ok_url(url) -> bool:
    return isinstance(url, str) and url.startswith("https://") and len(url) < 500


async def _get_json(session: aiohttp.ClientSession, url: str, params: Optional[dict] = None):
    async with session.get(url, params=params) as r:
        if r.status != 200:
            raise ActionError(f"HTTP {r.status}")
        return await r.json(content_type=None)


def _session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT),
                                 headers={"User-Agent": USER_AGENT})


async def _refresh_endpoints(session: aiohttp.ClientSession):
    """Ask nekos.best which categories currently exist as GIFs. Best effort —
    on any failure the previous answer (or 'unknown') is kept."""
    global _gif_categories, _endpoints_at
    if time.monotonic() - _endpoints_at < ENDPOINTS_TTL and _gif_categories is not None:
        return
    _endpoints_at = time.monotonic()           # don't hammer it if it's failing
    try:
        data = await _get_json(session, f"{NEKOS_BASE}/endpoints")
        if isinstance(data, dict) and data:
            _gif_categories = {c for c, meta in data.items()
                               if not isinstance(meta, dict) or meta.get("format") == "gif"}
    except Exception:
        pass


def _nekos_usable(action: Action) -> bool:
    if not action.nekos:
        return False
    return _gif_categories is None or action.nekos in _gif_categories


async def _fetch_nekos(session, action: Action) -> list:
    data = await _get_json(session, f"{NEKOS_BASE}/{action.nekos}", {"amount": POOL_SIZE})
    out = []
    for item in (data.get("results") or []):
        if _ok_url(item.get("url")):
            out.append(Gif(item["url"], (item.get("anime_name") or None), "nekos.best"))
    return out


async def _fetch_waifu(session, action: Action) -> list:
    results = await asyncio.gather(
        *[_get_json(session, f"{WAIFU_BASE}/{action.waifu}") for _ in range(4)],
        return_exceptions=True)
    seen, out = set(), []
    for r in results:
        if isinstance(r, dict) and _ok_url(r.get("url")) and r["url"] not in seen:
            seen.add(r["url"])
            out.append(Gif(r["url"], None, "waifu.pics"))
    return out


async def _refill(action: Action):
    async with _session() as session:
        await _refresh_endpoints(session)
        if _nekos_usable(action):
            try:
                gifs = await _fetch_nekos(session, action)
                if gifs:
                    _pools[action.key].extend(gifs)
                    return
            except Exception:
                pass
        if action.waifu:
            try:
                gifs = await _fetch_waifu(session, action)
                if gifs:
                    _pools[action.key].extend(gifs)
            except Exception:
                pass


async def get_gif(action: Action) -> Gif:
    pool = _pools[action.key]
    if not pool:
        async with _locks[action.key]:
            if not pool:
                await _refill(action)
    if not pool:
        raise ActionError("Couldn't fetch an anime GIF right now — the GIF service might be down. Try again in a bit!")
    return pool.pop(random.randrange(len(pool)))


# ══════════════════════════════════════════════════════════════════
# PUBLIC API
# ══════════════════════════════════════════════════════════════════

@dataclass
class ActionResult:
    text: str
    gif_url: str
    footer: str
    emoji: str


def _clean(name: str) -> str:
    """Display names are user-controlled: neutralise mentions and markdown so a
    name like `@everyone` or `**` can't break the message."""
    return discord.utils.escape_markdown(discord.utils.escape_mentions(name or "Someone"))


def render_text(action: Action, author: str, target: Optional[str], *, is_self: bool = False, is_bot: bool = False) -> str:
    if action.mode == "solo":
        target = None                      # solo actions never address anyone
    a, b = _clean(author), _clean(target) if target else None
    if target is None:
        tpl = action.solo
    elif is_bot:
        tpl = action.to_bot
    elif is_self:
        tpl = action.to_self
    else:
        tpl = action.to_target
    return tpl.format(a=a, b=b or "")


async def perform(action: Action, author: str, target: Optional[str] = None, *,
                  is_self: bool = False, is_bot: bool = False) -> ActionResult:
    """Build the message and fetch a GIF. Caller has already enforced that a
    'target' action received a target. Raises ActionError (user-safe text)."""
    if action.mode == "solo":
        target = None
    text = render_text(action, author, target, is_self=is_self, is_bot=is_bot)
    gif = await get_gif(action)
    footer = f"Anime: {gif.anime} · via {gif.source}" if gif.anime else f"via {gif.source}"
    return ActionResult(text=text, gif_url=gif.url, footer=footer, emoji=emoji_for(action))


def grouped() -> dict:
    """{'target': [...], 'optional': [...], 'solo': [...]} of Action, for listings."""
    out = {"target": [], "optional": [], "solo": []}
    for a in ACTIONS.values():
        out[a.mode].append(a)
    return out
