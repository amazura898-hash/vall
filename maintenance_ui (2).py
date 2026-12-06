"""
VALLENT EXS — Maintenance UI (status cards + ETA parsing)
===========================================================
Self-contained, same design as sticker_tools.py / antinuke.py / ticket_types.py
— never imports anything from vallent.py. This module only knows how to turn
the maintenance state dict into good-looking embeds and how to parse the
optional "back in ~30m" estimate. vallent.py owns the actual config, the
command lock, and presence.

State dict shape (stored under cfg["maintenance"], all keys optional so
configs saved by older versions keep working untouched):

    {"enabled": bool, "reason": str, "since": iso|None,
     "eta": iso|None,                         # estimated return, informational
     "last": {"started","ended","reason"}|None}   # previous run, for the "off" card

The ETA is purely informational — maintenance NEVER ends by itself. When the
estimate passes without the owner switching it off, the card says it's
running a bit longer than expected instead of showing a stale countdown.
"""

import datetime
import re
from typing import Optional

import discord

COLOR_ACTIVE = 0xF59E0B   # amber
COLOR_DONE   = 0x22C55E   # green
COLOR_IDLE   = 0x3B82F6   # blue

MAX_ETA = datetime.timedelta(days=30)

ICONS = {"maintenance": "🛠️", "ok": "✅"}
_DEFAULT_ICONS = dict(ICONS)


def set_icons(maintenance: Optional[str] = None, ok: Optional[str] = None) -> None:
    """Let the owner swap the title icons (emoji_config). Blank / invalid = default."""
    for key, value in (("maintenance", maintenance), ("ok", ok)):
        v = (value or "").strip() if isinstance(value, str) else ""
        valid = bool(v) and (re.match(r"^<a?:[A-Za-z0-9_]{2,32}:\d{15,25}>$", v) or (len(v) <= 8 and not v.startswith((":", "<"))))
        ICONS[key] = v if valid else _DEFAULT_ICONS[key]
MAX_REASON = 900

_DURATION_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$", re.IGNORECASE)


def parse_duration(text: str) -> Optional[datetime.timedelta]:
    """'90m', '1h30m', '2h', '1d', '45s' -> timedelta. None if it isn't a
    duration, zero, or longer than 30 days."""
    text = (text or "").strip().lower().removeprefix("eta:").removeprefix("eta=")
    if not text:
        return None
    m = _DURATION_RE.match(text)
    if not m or not any(m.groups()):
        return None
    d, h, mi, s = (int(g) if g else 0 for g in m.groups())
    td = datetime.timedelta(days=d, hours=h, minutes=mi, seconds=s)
    if td <= datetime.timedelta(0) or td > MAX_ETA:
        return None
    return td


def split_eta_and_reason(raw: str):
    """'30m Database migration' -> (timedelta(30m), 'Database migration').
    'eta:2h' also works. If the first word isn't a duration the whole text is
    the reason and there's no ETA."""
    raw = (raw or "").strip()
    if not raw:
        return None, ""
    first, _, rest = raw.partition(" ")
    td = parse_duration(first)
    if td is None:
        return None, raw[:MAX_REASON]
    return td, rest.strip()[:MAX_REASON]


def fmt_duration(td: datetime.timedelta) -> str:
    """Compact human duration: '1d 2h', '1h 12m', '8m', '40s'."""
    secs = max(int(td.total_seconds()), 0)
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d: parts.append(f"{d}d")
    if h: parts.append(f"{h}h")
    if m and not d: parts.append(f"{m}m")
    if not parts: parts.append(f"{m}m" if m else f"{s}s")
    return " ".join(parts[:2])


def _dt(iso: Optional[str]) -> Optional[datetime.datetime]:
    if not iso:
        return None
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def _now(now: Optional[datetime.datetime]) -> datetime.datetime:
    return now or datetime.datetime.now(datetime.timezone.utc)


def eta_text(state: dict, now: Optional[datetime.datetime] = None) -> str:
    """Field text for the estimated return."""
    eta = _dt(state.get("eta"))
    if eta is None:
        return "Not announced yet"
    if eta > _now(now):
        return f"{discord.utils.format_dt(eta, 't')} ({discord.utils.format_dt(eta, 'R')})"
    return "Taking a little longer than expected — hang tight!"


def build_state_embed(state: dict, *, bot_name: str, bot_icon: Optional[str] = None,
                      owner_view: bool = False, now: Optional[datetime.datetime] = None) -> discord.Embed:
    """The one maintenance card used everywhere — what users see when a
    command is blocked, and what the owner sees from `maintenance status`.
    `owner_view` only changes the wording / adds owner-facing fields."""
    now = _now(now)
    if not state.get("enabled"):
        emb = discord.Embed(
            title=f"{ICONS['ok']} All Systems Operational",
            description=f"**{bot_name}** is running normally. No maintenance is in progress.",
            color=COLOR_IDLE, timestamp=now)
        last = state.get("last") or {}
        s, e = _dt(last.get("started")), _dt(last.get("ended"))
        if s and e:
            emb.add_field(name="Last maintenance", inline=False, value=(
                f"{discord.utils.format_dt(e, 'R')} · lasted **{fmt_duration(e - s)}**"
                + (f"\n> {last['reason']}" if last.get("reason") else "")))
        if bot_icon:
            emb.set_author(name=bot_name, icon_url=bot_icon)
        emb.set_footer(text=f"{bot_name} · Status")
        return emb

    since = _dt(state.get("since"))
    if owner_view:
        desc = (f"**{bot_name}** is in **maintenance mode**.\n"
                "-# All commands are locked for everyone except you.")
    else:
        desc = (f"**{bot_name}** is temporarily unavailable while we make improvements.\n"
                "-# Thanks for your patience — we'll be back shortly!")
    emb = discord.Embed(title=f"{ICONS['maintenance']} Under Maintenance", description=desc, color=COLOR_ACTIVE, timestamp=now)
    if bot_icon:
        emb.set_author(name=bot_name, icon_url=bot_icon)
        emb.set_thumbnail(url=bot_icon)
    reason = (state.get("reason") or "").strip()
    emb.add_field(name="What's happening", value=reason or "Routine maintenance and improvements.", inline=False)
    emb.add_field(name="Started", value=discord.utils.format_dt(since, "R") if since else "—", inline=True)
    emb.add_field(name="Estimated return", value=eta_text(state, now), inline=True)
    if owner_view and since:
        emb.add_field(name="Running for", value=fmt_duration(now - since), inline=True)
    emb.set_footer(text=f"{bot_name} · Maintenance")
    return emb


def build_off_embed(state_before: dict, *, bot_name: str, bot_icon: Optional[str] = None,
                    now: Optional[datetime.datetime] = None) -> discord.Embed:
    """Card shown to the owner right after `maintenance off`."""
    now = _now(now)
    emb = discord.Embed(title=f"{ICONS['ok']} Maintenance Complete",
                        description=f"**{bot_name}** is back to normal — all commands are unlocked.",
                        color=COLOR_DONE, timestamp=now)
    since = _dt(state_before.get("since"))
    if since:
        emb.add_field(name="Total downtime", value=fmt_duration(now - since), inline=True)
    if state_before.get("reason"):
        emb.add_field(name="Was working on", value=state_before["reason"], inline=False)
    if bot_icon:
        emb.set_author(name=bot_name, icon_url=bot_icon)
    emb.set_footer(text=f"{bot_name} · Maintenance")
    return emb


def build_support_view(support_url: str) -> Optional[discord.ui.View]:
    """A single 'Support Server' link button, or None if there's no valid URL."""
    if not (support_url and support_url.startswith(("http://", "https://"))):
        return None
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Support Server", style=discord.ButtonStyle.link, url=support_url))
    return view
