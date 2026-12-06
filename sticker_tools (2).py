"""
VALLENT EXS — Sticker Tools (add sticker from image / URL / message link)
===========================================================================
Self-contained, same design as ticket_types.py / antinuke.py / vote_system.py
— never imports anything from vallent.py. vallent.py only does the command
wiring (permission check + building the reply embed); everything else —
figuring out WHERE the sticker comes from, downloading it safely, converting
it into something Discord accepts, and uploading it — lives here.

Where a sticker can come from
-----------------------------
Resolved in this order, first match wins:

  1. A message link in the command (`https://discord.com/channels/G/C/M`) —
     works across servers, as long as the bot is in that server. The
     message's own sticker is preferred; if it has none, its first image
     attachment (or embed image) is used instead.
  2. A direct image URL in the command.
  3. An image attached to the command message itself (upload).
  4. The message being replied to — same rules as a message link: its
     sticker, else its first image attachment / embed image.

Safety
------
- Message links: the invoker must be a member of that server AND be able to
  see + read that channel (the bot owner bypasses this). Otherwise the bot
  would be a way to read channels the invoker has no access to.
- Direct URLs: http(s) only, host must resolve to a public address (no
  localhost / private network / cloud-metadata ranges), redirects are
  re-checked at every hop, download is size- and time-capped.

Image handling
--------------
Discord wants stickers at 320x320 and <= 512 KB. Pillow converts anything
it can open (png/jpg/webp/gif/apng) to a 320x320 transparent-padded PNG, or
APNG when the source is animated, and shrinks it step by step until it fits.
Discord's own Lottie (.json) stickers can't be converted — they're uploaded
as-is, which Discord only allows on VERIFIED / PARTNERED servers.
"""

import asyncio
import io
import ipaddress
import re
import unicodedata
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin, urlparse

import aiohttp
import discord

STICKER_DIM        = 320
STICKER_MAX_BYTES  = 512 * 1024
MAX_DOWNLOAD_BYTES = 8 * 1024 * 1024
DOWNLOAD_TIMEOUT   = 20
MAX_REDIRECTS      = 4
MAX_FRAMES         = 120

MIN_NAME, MAX_NAME = 2, 30

MESSAGE_LINK_RE = re.compile(
    r"^https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)/(\d+)/?$",
    re.IGNORECASE,
)
_URL_RE = re.compile(r"^<?https?://\S+?>?$", re.IGNORECASE)
_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".apng", ".bmp")


class StickerError(Exception):
    """Raised with a message that's safe to show the user as-is."""


@dataclass
class StickerSource:
    url: str
    kind: str = "image"                 # "image" | "lottie"
    name_hint: Optional[str] = None
    tags_hint: Optional[str] = None
    description: Optional[str] = None
    origin: str = ""                    # human-readable, for the reply embed


# ══════════════════════════════════════════════════════════════════
# ARGUMENT PARSING
# ══════════════════════════════════════════════════════════════════

def parse_args(raw: str):
    """`[source] [name] [| emoji]` -> (source_or_None, name, emoji_or_None).
    `source` is only recognised when the FIRST token is an http(s) URL, so a
    plain name like `cool cat` is never mistaken for one."""
    raw = (raw or "").strip()
    emoji = None
    if "|" in raw:
        raw, emoji_part = raw.split("|", 1)
        emoji = emoji_part.strip() or None
    tokens = raw.strip().split(maxsplit=1)
    source, name = None, raw.strip()
    if tokens and _URL_RE.match(tokens[0]):
        source = tokens[0].strip("<>")
        name = tokens[1] if len(tokens) > 1 else ""
    return source, " ".join(name.split()), emoji


def clean_name(name: str) -> str:
    """Normalise to what Discord accepts (2–30 chars). Returns '' if there's
    nothing usable left — caller then asks the user for a name."""
    name = re.sub(r"[^\w\- ]+", "", name or "", flags=re.UNICODE)
    name = " ".join(name.replace("_", " ").split())[:MAX_NAME].strip()
    return name if len(name) >= MIN_NAME else ""


def normalise_tags(emoji: Optional[str], fallback: str) -> str:
    """Discord's `tags` field is the NAME of the related emoji, not the
    emoji character itself. Accepts a unicode emoji, `<:name:id>` or `:name:`
    and converts it; falls back to the sticker's own name."""
    emoji = (emoji or "").strip()
    if emoji:
        m = re.match(r"^<a?:([A-Za-z0-9_]{2,32}):\d+>$", emoji) or re.match(r"^:([A-Za-z0-9_]{2,32}):$", emoji)
        if m:
            return m.group(1)[:200]
        if emoji.isascii():
            # Plain text (e.g. a tag copied from an existing sticker) — use as-is,
            # or fall through to the name-based default if it's too short.
            if len(emoji) >= 2:
                return emoji[:200]
        else:
            names = []
            for ch in emoji:
                if ch in ("\u200d", "\ufe0f"):
                    continue
                try:
                    names.append(unicodedata.name(ch).lower().replace(" ", "_"))
                except ValueError:
                    pass
            if names:
                return "_".join(names)[:200]
    return (fallback or "sticker")[:200] if len(fallback or "") >= 2 else "sticker"


# ══════════════════════════════════════════════════════════════════
# SAFE DOWNLOAD
# ══════════════════════════════════════════════════════════════════

async def _assert_public_host(host: str):
    if not host:
        raise StickerError("That URL doesn't have a valid host.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except Exception:
        raise StickerError("Couldn't resolve that URL's host.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise StickerError("That URL points to a private/internal address, so I won't fetch it.")


async def download(url: str) -> bytes:
    """GET `url` with an SSRF guard, manual redirect handling, and caps on
    size and time. Raises StickerError with a user-facing reason."""
    timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for _ in range(MAX_REDIRECTS + 1):
                parsed = urlparse(url)
                if parsed.scheme not in ("http", "https"):
                    raise StickerError("Only http:// and https:// links are supported.")
                await _assert_public_host(parsed.hostname)
                async with session.get(url, allow_redirects=False) as r:
                    if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                        url = urljoin(url, r.headers["Location"])
                        continue
                    if r.status != 200:
                        raise StickerError(f"Failed to fetch the image: HTTP {r.status}.")
                    if r.content_length and r.content_length > MAX_DOWNLOAD_BYTES:
                        raise StickerError("That file is too large (max 8 MB).")
                    buf = bytearray()
                    async for chunk in r.content.iter_chunked(64 * 1024):
                        buf.extend(chunk)
                        if len(buf) > MAX_DOWNLOAD_BYTES:
                            raise StickerError("That file is too large (max 8 MB).")
                    return bytes(buf)
            raise StickerError("Too many redirects.")
    except StickerError:
        raise
    except asyncio.TimeoutError:
        raise StickerError("Downloading the image timed out.")
    except aiohttp.ClientError as e:
        raise StickerError(f"Couldn't download the image: {e}")


# ══════════════════════════════════════════════════════════════════
# IMAGE -> DISCORD-READY STICKER
# ══════════════════════════════════════════════════════════════════

def encode_image(data: bytes) -> bytes:
    """Any Pillow-readable image -> PNG (static) or APNG (animated) that is
    STICKER_DIM x STICKER_DIM (or smaller steps) and <= STICKER_MAX_BYTES.
    CPU-bound — call through asyncio.to_thread."""
    from PIL import Image, ImageOps, ImageSequence

    try:
        im = Image.open(io.BytesIO(data))
        if not getattr(im, "is_animated", False):
            im.load()
    except Exception:
        raise StickerError("I couldn't read that as an image (supported: png, jpg, webp, gif, apng).")

    frames, durations = [], []
    try:
        if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
            for f in ImageSequence.Iterator(im):
                frames.append(f.convert("RGBA").copy())
                durations.append(max(int(f.info.get("duration", 60) or 60), 20))
                if len(frames) >= MAX_FRAMES:
                    break
        else:
            frames, durations = [im.convert("RGBA").copy()], [0]
    except Exception:
        raise StickerError("That image looks corrupted — I couldn't decode its frames.")

    def render(dim: int, fr: list) -> list:
        out = []
        for f in fr:
            fitted = ImageOps.contain(f, (dim, dim), Image.LANCZOS)
            canvas = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
            canvas.paste(fitted, ((dim - fitted.width) // 2, (dim - fitted.height) // 2), fitted)
            out.append(canvas)
        return out

    animated = len(frames) > 1
    attempts = [(STICKER_DIM, 1), (256, 1), (192, 1), (192, 2), (128, 2), (128, 3)] if animated else [(STICKER_DIM, 1), (256, 1), (192, 1), (128, 1)]
    for dim, step in attempts:
        fr = frames[::step]
        dur = [sum(durations[i:i + step]) for i in range(0, len(durations), step)] if animated else [0]
        rendered = render(dim, fr)
        buf = io.BytesIO()
        if animated:
            rendered[0].save(buf, format="PNG", save_all=True, append_images=rendered[1:],
                             duration=dur, loop=0, optimize=False)
        else:
            rendered[0].save(buf, format="PNG", optimize=True)
        if buf.tell() <= STICKER_MAX_BYTES:
            return buf.getvalue()
    raise StickerError("I couldn't shrink that image under Discord's 512 KB sticker limit — try a simpler or shorter one.")


# ══════════════════════════════════════════════════════════════════
# SOURCE RESOLUTION
# ══════════════════════════════════════════════════════════════════

def _is_image_attachment(att: discord.Attachment) -> bool:
    ctype = (att.content_type or "").lower()
    return ctype.startswith("image/") or att.filename.lower().endswith(_IMAGE_EXTS)


async def _source_from_message(msg: discord.Message, origin: str) -> StickerSource:
    if msg.stickers:
        item = msg.stickers[0]
        tags = desc = None
        try:
            full = await item.fetch()
            desc = getattr(full, "description", None) or None
            if isinstance(full, discord.GuildSticker):
                tags = full.emoji
            else:
                tags = ", ".join(getattr(full, "tags", []) or []) or None
        except Exception:
            pass
        kind = "lottie" if item.format is discord.StickerFormatType.lottie else "image"
        return StickerSource(url=item.url, kind=kind, name_hint=item.name, tags_hint=tags,
                             description=(desc or "")[:100] or None, origin=origin)
    for att in msg.attachments:
        if _is_image_attachment(att):
            stem = att.filename.rsplit(".", 1)[0]
            return StickerSource(url=att.url, name_hint=stem, origin=origin)
    for emb in msg.embeds:
        url = (emb.image.url if emb.image else None) or (emb.thumbnail.url if emb.thumbnail else None) \
              or (emb.url if emb.type == "image" else None)
        if url:
            return StickerSource(url=url, origin=origin)
    raise StickerError("I couldn't find a sticker or an image in that message.")


async def _fetch_linked_message(bot: discord.Client, m: re.Match, invoker: discord.abc.User, bypass_access: bool) -> discord.Message:
    gid_raw, cid, mid = m.group(1), int(m.group(2)), int(m.group(3))
    if gid_raw == "@me":
        raise StickerError("Links to DMs aren't supported — upload the image or reply to the message instead.")
    guild = bot.get_guild(int(gid_raw))
    if guild is None:
        raise StickerError("I'm not in that server, so I can't read that message. Upload the image here, or reply to the sticker instead.")
    channel = guild.get_channel_or_thread(cid)
    if channel is None or not hasattr(channel, "fetch_message"):
        raise StickerError("I can't find that channel in the server — the link may be wrong, or I can't see it.")
    bot_perms = channel.permissions_for(guild.me)
    if not (bot_perms.view_channel and bot_perms.read_message_history):
        raise StickerError("I don't have access to read that channel.")
    if not bypass_access:
        member = guild.get_member(invoker.id)
        if member is None:
            try:
                member = await guild.fetch_member(invoker.id)
            except (discord.NotFound, discord.HTTPException):
                member = None
        if member is None:
            raise StickerError("You need to be a member of that server to copy from it.")
        perms = channel.permissions_for(member)
        if not (perms.view_channel and perms.read_message_history):
            raise StickerError("You don't have access to that channel, so I can't copy from it.")
    try:
        return await channel.fetch_message(mid)
    except discord.NotFound:
        raise StickerError("That message no longer exists (or the link is wrong).")
    except discord.Forbidden:
        raise StickerError("I'm not allowed to read that message.")
    except discord.HTTPException as e:
        raise StickerError(f"Couldn't fetch that message: {e}")


async def resolve_source(bot: discord.Client, message: discord.Message, source_arg: Optional[str],
                         bypass_access: bool = False) -> StickerSource:
    """Pick the sticker source following the priority in the module docstring."""
    if source_arg:
        link = MESSAGE_LINK_RE.match(source_arg)
        if link:
            msg = await _fetch_linked_message(bot, link, message.author, bypass_access)
            return await _source_from_message(msg, "message link")
        return StickerSource(url=source_arg, origin="image URL")

    for att in message.attachments:
        if _is_image_attachment(att):
            return StickerSource(url=att.url, name_hint=att.filename.rsplit(".", 1)[0], origin="uploaded image")

    ref = message.reference
    if ref and ref.message_id:
        replied = ref.resolved if isinstance(ref.resolved, discord.Message) else None
        if replied is None:
            try:
                replied = await message.channel.fetch_message(ref.message_id)
            except discord.HTTPException:
                replied = None
        if replied is not None:
            return await _source_from_message(replied, "replied message")

    raise StickerError("I need a sticker source — attach an image, reply to a message with a sticker/image, "
                       "or give a direct image URL or a message link.")


# ══════════════════════════════════════════════════════════════════
# CREATE
# ══════════════════════════════════════════════════════════════════

async def add_sticker(bot: discord.Client, message: discord.Message, guild: discord.Guild, raw_args: str,
                      bypass_access: bool = False):
    """Full flow used by the command: parse -> resolve source -> download ->
    convert -> upload. Returns (discord.GuildSticker, StickerSource).
    Raises StickerError with a user-facing message on any expected failure."""
    if len(guild.stickers) >= guild.sticker_limit:
        raise StickerError(f"This server's sticker slots are full ({len(guild.stickers)}/{guild.sticker_limit}). Delete one first.")

    source_arg, name, emoji = parse_args(raw_args)
    src = await resolve_source(bot, message, source_arg, bypass_access)

    name = clean_name(name) or clean_name(src.name_hint or "")
    if not name:
        raise StickerError("Give the sticker a name (2–30 characters): `addsticker <name>`.")

    data = await download(src.url)

    if src.kind == "lottie":
        if not ({"VERIFIED", "PARTNERED"} & set(guild.features)):
            raise StickerError("That's one of Discord's animated (Lottie) stickers — Discord only lets VERIFIED/PARTNERED "
                               "servers upload those. Pick a regular image or a server sticker instead.")
        if len(data) > STICKER_MAX_BYTES:
            raise StickerError("That sticker file is over Discord's 512 KB limit.")
        file = discord.File(io.BytesIO(data), filename="sticker.json")
    else:
        encoded = await asyncio.to_thread(encode_image, data)
        file = discord.File(io.BytesIO(encoded), filename="sticker.png")

    tags = normalise_tags(emoji or src.tags_hint, name)
    kwargs = {"name": name, "emoji": tags, "file": file,
              "reason": f"Sticker added by {message.author} ({message.author.id}) via {src.origin}"}
    if src.description:
        kwargs["description"] = src.description
    try:
        sticker = await guild.create_sticker(**kwargs)
    except discord.Forbidden:
        raise StickerError("I don't have permission to manage stickers here — I need **Manage Expressions** "
                           "(Manage Emojis and Stickers).")
    except discord.HTTPException as e:
        raise StickerError(f"Discord rejected the sticker: {e.text or e}")
    return sticker, src
