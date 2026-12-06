"""
VALLENT EXS — Global Announcements
====================================
Self-contained, same design as sticker_tools.py / maintenance_ui.py /
antinuke.py — never imports anything from vallent.py. This module knows how
to (1) describe an announcement, (2) turn it into an embed, (3) work out
WHERE it should land in each server, (4) broadcast it to many servers
politely, (5) retract it again, and (6) keep a small history. vallent.py
supplies the guild list, per-guild config, and the owner/admin UI around it.

Delivery rules (per server)
---------------------------
Types are either NORMAL (update / announcement / event) or CRITICAL
(maintenance / incident / security).

  Channel preference, first usable one wins:
    1. the server's own announcement channel (`announcements channel #ch`)
    2. the existing `announce_channel`, then `main_channel`
    3. the server's system channel
    4. CRITICAL only: the first public text channel the bot can post in
    5. CRITICAL only: a DM to the server owner
  "Usable" = a text channel where the bot can view, send and embed links.

  Opt-out: a server admin can switch announcements off. That is respected
  for NORMAL types only — critical notices (maintenance, incidents, security)
  always go out, because servers depend on knowing about them.

  Servers with no usable channel are skipped and counted, never guessed at
  for normal types: the bot won't post a product update into a random channel.

Politeness: a small concurrency cap, discord.py's own 429 handling, and
nothing is retried in a loop. A full run can be cancelled midway.

Stored data (kept in vallent's config; shapes owned here)
---------------------------------------------------------
  per guild    gc["announcements"] = {"enabled": bool, "channel": id|None, "ping_role": id|None}
  global       cfg["global_announcements"] = {"seq": int, "history": [entry, ...]}
  entry        {"id","type","title","body","image_url","button_label","button_url",
                "ts","delivered","total","stats":{...},"refs":[[channel_id,message_id],...],
                "retracted":bool}
"""

import asyncio
import datetime
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, Optional

import discord

log = logging.getLogger("announcements")

TITLE_MAX = 200
BODY_MAX = 3800
BUTTON_LABEL_MAX = 80
HISTORY_LIMIT = 25      # entries kept
REFS_KEEP = 10          # only the newest N broadcasts keep message refs (retractable)
BODY_SNIPPET = 1500     # body copy stored in history (for `news`)


@dataclass(frozen=True)
class AnnouncementType:
    key: str
    label: str
    emoji: str
    color: int
    critical: bool
    blurb: str


TYPES = {t.key: t for t in (
    AnnouncementType("update",      "Update",       "🚀", 0x3B82F6, False, "New features, changes, release notes"),
    AnnouncementType("announcement", "Announcement", "📢", 0xDC143C, False, "General news for every server"),
    AnnouncementType("event",       "Event",        "🎉", 0xA855F7, False, "Giveaways, events, community news"),
    AnnouncementType("maintenance", "Maintenance",  "🛠️", 0xF59E0B, True,  "Planned downtime — ignores server opt-out"),
    AnnouncementType("incident",    "Incident",     "🚨", 0xEF4444, True,  "Outage or bug report — ignores server opt-out"),
    AnnouncementType("security",    "Security",     "🔒", 0xF97316, True,  "Security notice — ignores server opt-out"),
)}
DEFAULT_TYPE = "announcement"

_DEFAULT_EMOJI = {t.key: t.emoji for t in TYPES.values()}
_CUSTOM_EMOJI_RE = re.compile(r"^<a?:[A-Za-z0-9_]{2,32}:\d{15,25}>$")


def _valid_emoji(value) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    return bool(_CUSTOM_EMOJI_RE.match(v)) or (0 < len(v) <= 8 and not v.startswith((":", "<")))


def set_type_emoji(overrides: Optional[dict]) -> list:
    """Per-type emoji chosen by the bot owner (emoji_config.ICON_ANN_*), keyed by
    type key ('update', 'announcement', 'event', 'maintenance', 'incident',
    'security'). Blank = default. Safe to call again: defaults are restored
    first. Returns the keys that were ignored (unknown type / invalid emoji).

    Note: these show up in messages posted to OTHER servers, where a custom
    emoji from the owner's server only renders if the bot may use external
    emojis there — application emoji or unicode are the dependable choices."""
    for key, default in _DEFAULT_EMOJI.items():
        TYPES[key] = replace(TYPES[key], emoji=default)
    ignored = []
    for key, value in (overrides or {}).items():
        if not (isinstance(value, str) and value.strip()):
            continue
        if key in TYPES and _valid_emoji(value):
            TYPES[key] = replace(TYPES[key], emoji=value.strip())
        else:
            ignored.append(str(key))
    return ignored


@dataclass
class Draft:
    type: str = DEFAULT_TYPE
    title: str = ""
    body: str = ""
    image_url: str = ""
    button_label: str = ""
    button_url: str = ""
    ping: bool = False        # ping each server's configured ping role (if it set one)

    @property
    def kind(self) -> AnnouncementType:
        return TYPES.get(self.type, TYPES[DEFAULT_TYPE])

    @property
    def critical(self) -> bool:
        return self.kind.critical


def _is_https(url: str) -> bool:
    return isinstance(url, str) and url.startswith("https://") and " " not in url and len(url) <= 500


def validate(draft: Draft) -> Optional[str]:
    """Human-readable problem with the draft, or None if it's ready to send."""
    if draft.type not in TYPES:
        return "Pick an announcement type."
    if not draft.title.strip():
        return "The announcement needs a title — use **Edit Content**."
    if len(draft.title) > TITLE_MAX:
        return f"Title is too long (max {TITLE_MAX} characters)."
    if not draft.body.strip():
        return "The announcement needs a message — use **Edit Content**."
    if len(draft.body) > BODY_MAX:
        return f"Message is too long (max {BODY_MAX} characters)."
    if draft.image_url and not _is_https(draft.image_url):
        return "The image must be a direct `https://` link."
    if bool(draft.button_label) != bool(draft.button_url):
        return "A link button needs both a label and a URL (or neither)."
    if draft.button_url and not _is_https(draft.button_url):
        return "The button link must start with `https://`."
    if len(draft.button_label) > BUTTON_LABEL_MAX:
        return f"Button label is too long (max {BUTTON_LABEL_MAX} characters)."
    return None


# ══════════════════════════════════════════════════════════════════
# RENDERING
# ══════════════════════════════════════════════════════════════════

def build_embed(draft: Draft, *, bot_name: str, bot_icon: Optional[str] = None,
                announcement_id: Optional[int] = None, test: bool = False) -> discord.Embed:
    k = draft.kind
    emb = discord.Embed(title=f"{k.emoji} {draft.title.strip()}"[:256], description=draft.body.strip(),
                        color=k.color, timestamp=discord.utils.utcnow())
    emb.set_author(name=f"{bot_name} · {k.label}", icon_url=bot_icon)
    if draft.image_url:
        emb.set_image(url=draft.image_url)
    if test:
        tail = "TEST — only visible here"
    elif announcement_id is not None:
        tail = f"Official announcement · #{announcement_id}"
    else:
        tail = "Preview"
    emb.set_footer(text=f"{bot_name} · {tail}")
    return emb


def build_view(draft: Draft, support_url: str = "") -> Optional[discord.ui.View]:
    """Link buttons only (stateless — Discord handles them client-side, so
    nothing needs to be persisted or re-registered after a restart)."""
    view = discord.ui.View()
    if draft.button_label and draft.button_url:
        view.add_item(discord.ui.Button(label=draft.button_label, url=draft.button_url, style=discord.ButtonStyle.link))
    if support_url and support_url.startswith(("http://", "https://")) and support_url != draft.button_url:
        view.add_item(discord.ui.Button(label="Support Server", url=support_url, style=discord.ButtonStyle.link))
    return view if view.children else None


# ══════════════════════════════════════════════════════════════════
# WHERE DOES IT GO?
# ══════════════════════════════════════════════════════════════════

def guild_settings(gcfg: dict) -> dict:
    a = gcfg.get("announcements") or {}
    return {"enabled": a.get("enabled", True), "channel": a.get("channel"), "ping_role": a.get("ping_role")}


def can_post(channel, me) -> bool:
    if not isinstance(channel, discord.TextChannel) or me is None:
        return False
    p = channel.permissions_for(me)
    return p.view_channel and p.send_messages and p.embed_links


def resolve_target(guild: discord.Guild, gcfg: dict, critical: bool):
    """-> (channel, via) or (None, reason).
    via   : 'configured' | 'announce_channel' | 'main_channel' | 'system_channel' | 'fallback'
    reason: 'opted_out' | 'no_channel'"""
    s = guild_settings(gcfg)
    if not s["enabled"] and not critical:
        return None, "opted_out"
    me = guild.me
    for via, cid in (("configured", s["channel"]), ("announce_channel", gcfg.get("announce_channel")),
                     ("main_channel", gcfg.get("main_channel"))):
        ch = guild.get_channel(cid) if cid else None
        if can_post(ch, me):
            return ch, via
    if can_post(guild.system_channel, me):
        return guild.system_channel, "system_channel"
    if critical:
        for ch in guild.text_channels:
            if ch.permissions_for(guild.default_role).view_channel and can_post(ch, me):
                return ch, "fallback"
    return None, "no_channel"


def compute_audience(guilds, get_gcfg: Callable[[int], dict], critical: bool) -> dict:
    """What WOULD happen if this were sent now — no messages are sent."""
    out = {"total": 0, "will_send": 0, "opted_out": 0, "no_channel": 0, "by_via": {}}
    for g in guilds:
        out["total"] += 1
        ch, info = resolve_target(g, get_gcfg(g.id), critical)
        if ch is None:
            out[info] += 1
        else:
            out["will_send"] += 1
            out["by_via"][info] = out["by_via"].get(info, 0) + 1
    return out


# ══════════════════════════════════════════════════════════════════
# BROADCAST
# ══════════════════════════════════════════════════════════════════

@dataclass
class BroadcastResult:
    total: int = 0
    sent: int = 0
    dm_owner: int = 0
    opted_out: int = 0
    no_channel: int = 0
    forbidden: int = 0
    failed: int = 0
    cancelled: int = 0          # guilds skipped because the run was cancelled
    refs: list = field(default_factory=list)       # [[channel_id, message_id], ...]
    problems: list = field(default_factory=list)   # [(guild_name, reason), ...]

    @property
    def delivered(self) -> int:
        return self.sent + self.dm_owner

    @property
    def done(self) -> int:
        return (self.sent + self.dm_owner + self.opted_out + self.no_channel
                + self.forbidden + self.failed + self.cancelled)

    def stats(self) -> dict:
        return {"sent": self.sent, "dm_owner": self.dm_owner, "opted_out": self.opted_out,
                "no_channel": self.no_channel, "forbidden": self.forbidden, "failed": self.failed,
                "cancelled": self.cancelled}


async def _dm_owner(bot, guild: discord.Guild, embed: discord.Embed, view) -> bool:
    try:
        owner = guild.owner or await bot.fetch_user(guild.owner_id)
        await owner.send(embed=embed, view=view) if view else await owner.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException, AttributeError):
        return False


async def _deliver(bot, guild, draft: Draft, embed: discord.Embed, support_url: str,
                   get_gcfg, result: BroadcastResult):
    gcfg = get_gcfg(guild.id)
    critical = draft.critical
    ch, info = resolve_target(guild, gcfg, critical)
    if ch is None:
        if info == "opted_out":
            result.opted_out += 1
            return
        if critical and await _dm_owner(bot, guild, embed, build_view(draft, support_url)):
            result.dm_owner += 1
            return
        result.no_channel += 1
        result.problems.append((guild.name, "no channel the bot can post in"))
        return

    content, allowed = None, discord.AllowedMentions.none()
    role_id = guild_settings(gcfg)["ping_role"]
    if draft.ping and role_id:
        role = guild.get_role(role_id)
        if role is not None:
            content, allowed = role.mention, discord.AllowedMentions(everyone=False, users=False, roles=[role], replied_user=False)
    try:
        view = build_view(draft, support_url)
        kwargs = {"content": content, "embed": embed, "allowed_mentions": allowed}
        if view:
            kwargs["view"] = view
        msg = await ch.send(**kwargs)
    except discord.Forbidden:
        result.forbidden += 1
        result.problems.append((guild.name, f"missing permission in #{ch.name}"))
    except discord.HTTPException as e:
        result.failed += 1
        result.problems.append((guild.name, f"Discord error {e.status}"))
    except Exception as e:                                   # never let one server stop the run
        log.exception("announcement delivery crashed for guild %s", guild.id)
        result.failed += 1
        result.problems.append((guild.name, type(e).__name__))
    else:
        result.sent += 1
        result.refs.append([ch.id, msg.id])


async def broadcast(bot, guilds, draft: Draft, *, get_gcfg: Callable[[int], dict], announcement_id: int,
                    bot_name: str, bot_icon: Optional[str] = None, support_url: str = "",
                    concurrency: int = 5, cancel_event: Optional[asyncio.Event] = None,
                    progress: Optional[Callable[[BroadcastResult], Awaitable[None]]] = None,
                    progress_every: int = 10) -> BroadcastResult:
    """Send `draft` to every guild in `guilds` (snapshot it first — the list
    can change while we run). Always returns a BroadcastResult, never raises
    because of a single bad server."""
    guilds = list(guilds)
    result = BroadcastResult(total=len(guilds))
    embed = build_embed(draft, bot_name=bot_name, bot_icon=bot_icon, announcement_id=announcement_id)
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(g):
        async with sem:
            if cancel_event is not None and cancel_event.is_set():
                result.cancelled += 1
            else:
                await _deliver(bot, g, draft, embed, support_url, get_gcfg, result)
            if progress and (result.done % progress_every == 0 or result.done == result.total):
                try:
                    await progress(result)
                except Exception:
                    log.debug("progress callback failed", exc_info=True)

    await asyncio.gather(*(one(g) for g in guilds))
    return result


async def retract(bot, refs, concurrency: int = 5) -> dict:
    """Delete previously sent announcement messages. Counts: deleted /
    already_gone / forbidden / failed."""
    out = {"deleted": 0, "already_gone": 0, "forbidden": 0, "failed": 0}
    sem = asyncio.Semaphore(max(1, concurrency))

    async def one(cid, mid):
        async with sem:
            ch = bot.get_channel(cid)
            if ch is None:
                out["already_gone"] += 1
                return
            try:
                await ch.get_partial_message(mid).delete()
                out["deleted"] += 1
            except discord.NotFound:
                out["already_gone"] += 1
            except discord.Forbidden:
                out["forbidden"] += 1
            except discord.HTTPException:
                out["failed"] += 1

    await asyncio.gather(*(one(c, m) for c, m in refs))
    return out


# ══════════════════════════════════════════════════════════════════
# HISTORY
# ══════════════════════════════════════════════════════════════════

def ensure_store(store: dict) -> dict:
    store.setdefault("seq", 0)
    store.setdefault("history", [])
    return store


def new_id(store: dict) -> int:
    ensure_store(store)
    store["seq"] += 1
    return store["seq"]


def record(store: dict, draft: Draft, announcement_id: int, result: BroadcastResult) -> dict:
    ensure_store(store)
    entry = {
        "id": announcement_id, "type": draft.type, "title": draft.title.strip(),
        "body": draft.body.strip()[:BODY_SNIPPET], "image_url": draft.image_url,
        "button_label": draft.button_label, "button_url": draft.button_url,
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "delivered": result.delivered, "total": result.total, "stats": result.stats(),
        "refs": list(result.refs), "retracted": False,
    }
    store["history"].append(entry)
    store["history"] = store["history"][-HISTORY_LIMIT:]
    # only the newest few stay retractable — keeps the config file from growing
    for old in store["history"][:-REFS_KEEP]:
        old["refs"] = []
    return entry


def get_entry(store: dict, announcement_id: int) -> Optional[dict]:
    for e in ensure_store(store)["history"]:
        if e.get("id") == announcement_id:
            return e
    return None


def recent(store: dict, n: int = 3) -> list:
    """Newest first, retracted ones hidden — used by the public `news` command."""
    items = [e for e in ensure_store(store)["history"] if not e.get("retracted")]
    return list(reversed(items))[:n]
