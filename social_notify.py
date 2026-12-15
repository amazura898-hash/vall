"""
VALLENT EXS — Social Notifications (YouTube uploads + live, TikTok live)
=========================================================================
Self-contained, same design as antinuke.py / vote_system.py / ticket_types.py —
never imports anything from vallent.py. This module knows how to
  (1) resolve and check an account (network),
  (2) decide what is NEW since the last check (pure state machines, easy to test),
  (3) build the Discord message.
vallent.py owns the config, the schedule (background loop) and the actual sending.

How reliable is each part?
--------------------------
* YouTube new uploads — the channel's public RSS feed. Free, stable, no API key.
* YouTube live — if the env var YOUTUBE_API_KEY is set, the YouTube Data API v3 is
  used (one cheap batched call). Without a key it falls back to reading the watch
  page, which works today but is "best effort".
* TikTok live — TikTok has NO official API for this. Everything here is unofficial
  scraping: it can stop working whenever TikTok changes something, and datacenter
  IPs (like a Railway server) are often blocked. EVERY failure is treated as
  "unknown": it never flips a state and never posts anything.

Notification rules (so servers never get spammed)
-------------------------------------------------
* The first check of an account is a silent baseline — whatever is already out
  (or already live) is NOT announced, only things that happen afterwards.
* YouTube: a new video is announced once. A scheduled/upcoming stream is tracked
  and announced when it actually goes live.
* TikTok: announced when an account goes from offline to live. "Offline" has to be
  confirmed several checks in a row, and the same account is never re-announced
  within 30 minutes, so a flaky check can't cause repeat pings.
"""

import asyncio
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from typing import Optional

import aiohttp
import discord

log = logging.getLogger("social_notify")

# Endpoints live at module level so tests can point them at a local server.
YT_SITE      = "https://www.youtube.com/"
YT_FEED      = "https://www.youtube.com/feeds/videos.xml?channel_id={cid}"
YT_WATCH     = "https://www.youtube.com/watch?v={vid}"
YT_API       = "https://www.googleapis.com/youtube/v3/videos"
TT_ROOM_API  = "https://www.tiktok.com/api-live/user/room/"
TT_LIVE_PAGE = "https://www.tiktok.com/@{user}/live"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_YT_HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9", "Cookie": "CONSENT=YES+1; SOCS=CAI"}
_TT_HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.tiktok.com/"}

MAX_BODY            = 2 * 1024 * 1024
YT_INTERVAL         = 300      # seconds between checks of a YouTube channel
YT_PENDING_INTERVAL = 120      # …while an upcoming stream is being watched
TT_INTERVAL         = 120
TT_OFFLINE_CONFIRM  = 3        # consecutive "not live" answers before TikTok counts as offline
TT_RENOTIFY_GAP     = 1800     # never announce the same TikTok account twice within this
TT_LIVE_EXPIRY      = 1200     # a "live" state with no positive signal for this long is dropped
MAX_SEEN            = 60
PENDING_TTL         = 7 * 86400
MAX_EVENTS_PER_POLL = 5


class FetchError(Exception):
    """A check failed in a way that is worth showing to the server owner."""


# ══════════════════════════════════════════════════════════════════
# NETWORK
# ══════════════════════════════════════════════════════════════════

async def _get(session: aiohttp.ClientSession, url: str, *, params=None, headers=None) -> str:
    try:
        async with session.get(url, params=params, headers=headers,
                               timeout=aiohttp.ClientTimeout(total=12), allow_redirects=True) as r:
            if r.status != 200:
                raise FetchError(f"HTTP {r.status}")
            buf = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > MAX_BODY:
                    raise FetchError("the response was too large")
            return bytes(buf).decode(r.charset or "utf-8", errors="replace")
    except FetchError:
        raise
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise FetchError(f"network error ({type(exc).__name__})")


# ══════════════════════════════════════════════════════════════════
# YOUTUBE — parsing
# ══════════════════════════════════════════════════════════════════

_NS = {"a": "http://www.w3.org/2005/Atom",
       "yt": "http://www.youtube.com/xml/schemas/2015",
       "m": "http://search.yahoo.com/mrss/"}


def parse_youtube_input(text: str):
    """What did the user type? -> ("id", "UC…") | ("path", "@handle" / "c/Name" / "user/Name") | None.
    Only these tightly-matched pieces are ever put into a URL — never the raw input."""
    t = (text or "").strip()
    if re.fullmatch(r"UC[0-9A-Za-z_-]{22}", t):
        return ("id", t)
    m = re.search(r"youtube\.com/channel/(UC[0-9A-Za-z_-]{22})", t)
    if m:
        return ("id", m.group(1))
    m = re.search(r"youtube\.com/(@[A-Za-z0-9._-]{3,60})", t)
    if m:
        return ("path", m.group(1))
    m = re.search(r"youtube\.com/(c|user)/([A-Za-z0-9._-]{1,60})", t)
    if m:
        return ("path", f"{m.group(1)}/{m.group(2)}")
    if re.fullmatch(r"@[A-Za-z0-9._-]{3,60}", t):
        return ("path", t)
    return None


def parse_channel_id_from_html(page: str) -> Optional[str]:
    for pat in (r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[0-9A-Za-z_-]{22})"',
                r'"externalId":"(UC[0-9A-Za-z_-]{22})"',
                r'<meta itemprop="(?:channelId|identifier)" content="(UC[0-9A-Za-z_-]{22})"',
                r'"channelId":"(UC[0-9A-Za-z_-]{22})"'):
        m = re.search(pat, page)
        if m:
            return m.group(1)
    return None


def parse_feed(xml_text: str) -> dict:
    """YouTube's Atom feed -> {"channel_id", "name", "videos": [newest first]}."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        raise FetchError("YouTube returned a feed that couldn't be read")
    if root.tag != "{http://www.w3.org/2005/Atom}feed":
        raise FetchError("YouTube returned something that isn't a channel feed")
    name = (root.findtext("a:author/a:name", default="", namespaces=_NS)
            or root.findtext("a:title", default="", namespaces=_NS)).strip()
    videos = []
    for entry in root.findall("a:entry", _NS):
        vid = entry.findtext("yt:videoId", default="", namespaces=_NS).strip()
        if not re.fullmatch(r"[0-9A-Za-z_-]{11}", vid):
            continue
        thumb = entry.find("m:group/m:thumbnail", _NS)
        videos.append({
            "id": vid,
            "title": (entry.findtext("a:title", default="", namespaces=_NS) or "").strip(),
            "published": entry.findtext("a:published", default="", namespaces=_NS) or "",
            "url": YT_WATCH.format(vid=vid),
            "thumbnail": thumb.get("url") if thumb is not None and thumb.get("url") else f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        })
    videos.sort(key=lambda v: v["published"], reverse=True)
    return {"channel_id": root.findtext("yt:channelId", default="", namespaces=_NS), "name": name, "videos": videos}


def classify_watch_html(page: str) -> Optional[str]:
    """live | upcoming | video | None (couldn't tell) — from a watch page."""
    if '"isLiveNow":true' in page:
        return "live"
    if '"isUpcoming":true' in page:
        return "upcoming"
    if "ytInitialPlayerResponse" in page or '"videoDetails"' in page:
        return "video"
    return None


def classify_api_item(item: dict) -> Optional[str]:
    return {"live": "live", "upcoming": "upcoming", "none": "video"}.get((item.get("snippet") or {}).get("liveBroadcastContent"))


# ══════════════════════════════════════════════════════════════════
# YOUTUBE — checking
# ══════════════════════════════════════════════════════════════════

async def resolve_youtube_channel(session, text: str):
    """Channel link / @handle / channel ID -> (channel_id, display name)."""
    parsed = parse_youtube_input(text)
    if not parsed:
        raise FetchError("Use a YouTube channel link, an @handle, or a channel ID (starts with UC).")
    kind, value = parsed
    if kind == "id":
        cid = value
    else:
        try:
            page = await _get(session, YT_SITE + value, headers=_YT_HEADERS)
        except FetchError as exc:
            raise FetchError("Couldn't find that YouTube channel (" + str(exc) + ").")
        cid = parse_channel_id_from_html(page)
        if not cid:
            raise FetchError("Couldn't find that YouTube channel.")
    try:
        feed = parse_feed(await _get(session, YT_FEED.format(cid=cid), headers=_YT_HEADERS))
    except FetchError as exc:
        raise FetchError("Couldn't read that channel's feed (" + str(exc) + ").")
    return cid, feed["name"] or cid


async def classify_videos(session, ids: list, api_key: Optional[str]) -> dict:
    """{video_id: live|upcoming|video|gone} for whatever could be determined."""
    out: dict = {}
    ids = list(dict.fromkeys(ids))
    if not ids:
        return out
    if api_key:
        try:
            text = await _get(session, YT_API, params={"part": "snippet", "id": ",".join(ids[:50]), "key": api_key})
            items = json.loads(text).get("items", [])
            for item in items:
                kind = classify_api_item(item)
                if kind:
                    out[item.get("id")] = kind
            for vid in ids[:50]:
                out.setdefault(vid, "gone")          # private or deleted videos aren't returned
            return out
        except (FetchError, ValueError, AttributeError) as exc:
            log.warning("YouTube Data API call failed (%s) — falling back to reading watch pages", exc)
            out = {}
    for vid in ids[:6]:
        try:
            kind = classify_watch_html(await _get(session, YT_WATCH.format(vid=vid), headers=_YT_HEADERS))
        except FetchError:
            continue
        if kind:
            out[vid] = kind
    return out


def _yt_event(feed: dict, video: dict, kind: str) -> dict:
    return {"platform": "youtube", "kind": kind, "channel": feed["name"], "title": video["title"], "url": video["url"],
            "thumbnail": video["thumbnail"], "video_id": video["id"],
            "author_url": account_url("youtube", feed.get("channel_id") or "") if feed.get("channel_id") else "", "avatar": ""}


def apply_youtube(state: dict, feed: dict, classes: dict, now: float):
    """Pure state machine: (old state, fresh feed, classifications) -> (events, new state)."""
    videos = feed["videos"]
    by_id = {v["id"]: v for v in videos}
    first = not state.get("init")
    seen_list = list(state.get("seen", []))
    seen = set(seen_list)
    pending = dict(state.get("pending", {}))
    events = []

    if first:
        # Silent baseline: remember everything that exists, but keep watching streams that are
        # already scheduled so their "went live" moment is still announced later.
        seen_list = [v["id"] for v in videos][:MAX_SEEN]
        pending = {vid: {"since": now} for vid in seen_list if classes.get(vid) == "upcoming"}
    else:
        for v in reversed(videos):                                  # oldest first
            if v["id"] in seen:
                continue
            seen.add(v["id"]); seen_list.append(v["id"])
            kind = classes.get(v["id"])
            if kind == "live":
                events.append(_yt_event(feed, v, "live"))
            elif kind == "upcoming":
                pending[v["id"]] = {"since": now}
            elif kind != "gone":
                events.append(_yt_event(feed, v, "video"))          # "video" or couldn't tell: still worth a link
        for vid, meta in list(pending.items()):
            v, kind = by_id.get(vid), classes.get(vid)
            if kind == "live" and v:
                events.append(_yt_event(feed, v, "live")); del pending[vid]
            elif kind in ("video", "gone") or v is None or now - meta.get("since", now) > PENDING_TTL:
                del pending[vid]
    new_state = {"init": True, "seen": seen_list[-MAX_SEEN:], "pending": pending, "name": feed["name"]}
    return events[-MAX_EVENTS_PER_POLL:], new_state


async def check_youtube(session, channel_id: str, state: Optional[dict], *, api_key: Optional[str] = None, now: Optional[float] = None):
    """-> (events, new_state, next_interval_seconds)."""
    now = now or time.time()
    state = dict(state or {})
    try:
        feed = parse_feed(await _get(session, YT_FEED.format(cid=channel_id), headers=_YT_HEADERS))
    except FetchError as exc:
        raise FetchError("YouTube feed: " + str(exc))
    videos = feed["videos"]
    if state.get("init"):
        seen = set(state.get("seen", []))
        wanted = [v["id"] for v in videos if v["id"] not in seen][:10] + list(state.get("pending", {}))[:20]
    else:
        wanted = [v["id"] for v in videos][:5]
    classes = await classify_videos(session, wanted, api_key) if wanted else {}
    events, new_state = apply_youtube(state, feed, classes, now)
    return events, new_state, (YT_PENDING_INTERVAL if new_state["pending"] else YT_INTERVAL)


# ══════════════════════════════════════════════════════════════════
# TIKTOK — parsing  (unofficial; every unknown answer is None, never "offline")
# ══════════════════════════════════════════════════════════════════

def _find_key(obj, key, depth=0):
    if depth > 8:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for v in obj.values():
            found = _find_key(v, key, depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj[:50]:
            found = _find_key(v, key, depth + 1)
            if found is not None:
                return found
    return None


def _first_url(value) -> str:
    if isinstance(value, str):
        return value if value.startswith("http") else ""
    if isinstance(value, dict):
        for k in ("url_list", "urlList"):
            if isinstance(value.get(k), list) and value[k]:
                return _first_url(value[k][0])
    return ""


def parse_tiktok_room(data) -> Optional[dict]:
    """TikTok's room payload -> {live, room_id, title, viewers, cover, nickname, avatar}, or None when
    the payload doesn't contain a trustworthy answer."""
    if not isinstance(data, dict):
        return None
    if data.get("statusCode") not in (None, 0):
        return None
    body = data.get("data") if isinstance(data.get("data"), dict) else data
    info = _find_key(body, "liveRoomUserInfo")
    if not isinstance(info, dict):
        info = body
    user = info.get("user") if isinstance(info.get("user"), dict) else None
    room = info.get("liveRoom") if isinstance(info.get("liveRoom"), dict) else {}
    if user is None:
        return None
    u_status, r_status = user.get("status"), room.get("status")
    if u_status is None and r_status is None:
        return None
    room_id = str(user.get("roomId") or room.get("roomId") or "")
    live = (u_status == 2 or r_status == 2) and room_id not in ("", "0")
    stats = room.get("liveRoomStats") if isinstance(room.get("liveRoomStats"), dict) else {}
    try:
        viewers = int(stats.get("userCount") or room.get("userCount") or 0)
    except (TypeError, ValueError):
        viewers = 0
    return {"live": bool(live), "room_id": room_id, "title": str(room.get("title") or "").strip(), "viewers": viewers,
            "cover": _first_url(room.get("coverUrl") or room.get("cover")),
            "nickname": str(user.get("nickname") or "").strip(),
            "avatar": _first_url(user.get("avatarLarger") or user.get("avatarMedium") or user.get("avatarThumb"))}


_SCRIPT_RE = re.compile(r'<script[^>]+id="(?:SIGI_STATE|__UNIVERSAL_DATA_FOR_REHYDRATION__)"[^>]*>(.*?)</script>', re.S)


def parse_tiktok_page(page: str) -> Optional[dict]:
    low = page[:200000].lower()
    if "captcha" in low or "verify to continue" in low:
        raise FetchError("TikTok showed a captcha — this server's IP is probably blocked")
    m = _SCRIPT_RE.search(page)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
    except ValueError:
        return None
    return parse_tiktok_room({"data": data})


def normalize_tiktok_username(text: str) -> Optional[str]:
    t = (text or "").strip()
    m = re.search(r"tiktok\.com/@([A-Za-z0-9_.]{2,24})", t)
    if m:
        t = m.group(1)
    t = t.lstrip("@")
    return t.lower() if re.fullmatch(r"[A-Za-z0-9_.]{2,24}", t) else None


async def fetch_tiktok(session, username: str) -> Optional[dict]:
    """-> room dict, or None when the answer is unknown. Raises FetchError when blocked / unreachable."""
    first_error: Optional[FetchError] = None
    try:
        text = await _get(session, TT_ROOM_API, headers=_TT_HEADERS, params={
            "aid": "1988", "app_name": "tiktok_web", "device_platform": "web_pc", "uniqueId": username, "sourceType": "54"})
        room = parse_tiktok_room(json.loads(text))
        if room is not None:
            return room
    except FetchError as exc:
        first_error = exc
    except ValueError:
        pass
    try:
        return parse_tiktok_page(await _get(session, TT_LIVE_PAGE.format(user=username), headers=_TT_HEADERS))
    except FetchError as exc:
        raise FetchError("TikTok: " + str(exc if not first_error else first_error))


def apply_tiktok(state: dict, room: Optional[dict], username: str, now: float):
    """Pure state machine -> (events, new state). room=None means "unknown": nothing changes."""
    st = dict(state or {})
    events = []
    if room is None:
        if st.get("live") and now - st.get("last_live_seen", now) > TT_LIVE_EXPIRY:
            st["live"] = False
        return events, st
    if room["live"]:
        was_live = bool(st.get("live"))
        last_event = st.get("last_event")
        if st.get("init") and not was_live and (last_event is None or now - last_event >= TT_RENOTIFY_GAP):
            events.append({"platform": "tiktok", "kind": "live", "channel": room["nickname"] or username, "username": username,
                           "title": room["title"], "url": TT_LIVE_PAGE.format(user=username), "thumbnail": room["cover"],
                           "avatar": room["avatar"], "viewers": room["viewers"], "author_url": f"https://www.tiktok.com/@{username}"})
            st["last_event"] = now
        st.update(init=True, live=True, offline_streak=0, last_live_seen=now, room_id=room["room_id"])
        st.update(title=room["title"], viewers=room["viewers"])
    else:
        if not st.get("init"):
            st.update(init=True, live=False, offline_streak=0)
        else:
            st["offline_streak"] = st.get("offline_streak", 0) + 1
            if st["offline_streak"] >= TT_OFFLINE_CONFIRM:
                st["live"] = False
            elif st.get("live") and now - st.get("last_live_seen", now) > TT_LIVE_EXPIRY:
                st["live"] = False
    return events, st


async def check_tiktok(session, username: str, state: Optional[dict], *, now: Optional[float] = None):
    """-> (events, new_state, next_interval_seconds)."""
    now = now or time.time()
    room = await fetch_tiktok(session, username)
    events, new_state = apply_tiktok(state or {}, room, username, now)
    return events, new_state, TT_INTERVAL


# ══════════════════════════════════════════════════════════════════
# DIAGNOSTICS (dashboard "Check" button — reads only, never changes state or posts)
# ══════════════════════════════════════════════════════════════════

async def peek_youtube(session, channel_id: str, api_key: Optional[str]) -> str:
    feed = parse_feed(await _get(session, YT_FEED.format(cid=channel_id), headers=_YT_HEADERS))
    if not feed["videos"]:
        return f"Found “{feed['name']}”, but the feed has no videos yet."
    latest = feed["videos"][:3]
    classes = await classify_videos(session, [v["id"] for v in latest], api_key)
    method = "YouTube Data API" if api_key else "reading the watch page (best effort)"
    live = [v for v in latest if classes.get(v["id"]) == "live"]
    lines = [f"Found “{feed['name']}”. Latest upload: “{latest[0]['title']}”."]
    lines.append(("Live right now: “" + live[0]["title"] + "”.") if live else "Not live right now.")
    lines.append(f"Live detection uses {method}.")
    return " ".join(lines)


async def peek_tiktok(session, username: str) -> str:
    room = await fetch_tiktok(session, username)
    if room is None:
        return "TikTok answered, but the bot couldn't tell whether this account is live. TikTok may have changed its page."
    if room["live"]:
        return f"Live right now: “{room['title'] or 'no title'}”" + (f" with {room['viewers']:,} watching." if room["viewers"] else ".")
    return "Not live right now. The bot can read TikTok’s live status for this account."


# ══════════════════════════════════════════════════════════════════
# MESSAGES  — the notification is a "card": a short line (with the optional role ping), an embed with the channel
# name, the title as a link and a big picture, and a link button underneath.
# ══════════════════════════════════════════════════════════════════

DEFAULT_TEMPLATES = {
    ("youtube", "video"): "{role}\n**{channel}** just uploaded a new video!",
    ("youtube", "live"):  "{role}\n**{channel}** is live now!",
    ("tiktok", "live"):   "{role}\n**{channel}** is live on TikTok!",
}
BUTTON_LABELS = {("youtube", "video"): "Watch Video", ("youtube", "live"): "Watch Stream", ("tiktok", "live"): "Watch Stream"}
BRAND_COLORS = {"youtube": 0xFF0033, "tiktok": 0xFE2C55}
MAX_CUSTOM_MESSAGE = 500


def sample_event(platform: str, kind: str, channel: str) -> dict:
    if platform == "youtube":
        return {"platform": "youtube", "kind": kind, "channel": channel, "title": "Your next upload will look like this",
                "url": "https://www.youtube.com/", "thumbnail": "", "video_id": "", "author_url": "https://www.youtube.com/", "avatar": ""}
    return {"platform": "tiktok", "kind": "live", "channel": channel, "username": channel, "title": "Your live title appears here",
            "url": "https://www.tiktok.com/", "thumbnail": "", "avatar": "", "viewers": 0, "author_url": "https://www.tiktok.com/"}


def render_text(template: str, event: dict, role_mention: str = "") -> str:
    """Plain replace, never str.format, so a stray brace in a custom message can't raise.
    A `{role}` that ends a line puts the ping on its own line (the default layout); anywhere else it is inline."""
    if role_mention:
        template = template.replace("{role}\n", role_mention + "\n").replace("{role}", role_mention + " ")
    else:
        template = template.replace("{role}\n", "").replace("{role}", "")
    return (template.replace("{channel}", event["channel"])
                    .replace("{title}", event.get("title", ""))
                    .replace("{url}", event["url"]))


def build_message(sub: dict, event: dict, role_mention: str = "", *, preview: bool = False):
    """-> (content, embed, view). The link lives in the title and on the button, so no raw link is added to the text."""
    key = (event["platform"], event["kind"])
    template = (sub.get("message") or "").strip() or DEFAULT_TEMPLATES[key]
    content = render_text(template, event, role_mention)
    if preview:
        content += "\n-# Test notification from the dashboard"
    embed = discord.Embed(title=(event.get("title") or ("Live now" if event["kind"] == "live" else "New video"))[:256],
                          url=event["url"], color=BRAND_COLORS[event["platform"]])
    embed.set_author(name=event["channel"][:256], url=event.get("author_url") or None, icon_url=event.get("avatar") or None)
    if event.get("thumbnail"):
        embed.set_image(url=event["thumbnail"])
    if event.get("viewers"):
        embed.set_footer(text=f"{event['viewers']:,} watching")
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(style=discord.ButtonStyle.link, label=BUTTON_LABELS[key], url=event["url"]))
    return content[:1990], embed, view


def account_url(platform: str, key: str) -> str:
    return f"https://www.youtube.com/channel/{key}" if platform == "youtube" else f"https://www.tiktok.com/@{key}"
