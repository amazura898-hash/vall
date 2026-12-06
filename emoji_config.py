r"""
VALLENT EXS — Emoji Configuration
===================================
Isi semua ID emoji dari server Discord lu di sini.

Cara ambil ID emoji:
1. Upload emoji ke server Discord lu
2. Di chat Discord ketik  \:nama_emoji:  (pakai backslash)
3. Send — Discord akan tampilkan format lengkapnya: <:nama:1234567890>
4. Copy angka ID-nya, paste di bawah

Format:
  - Emoji biasa  : "<:nama:ID>"
  - Emoji animasi: "<a:nama:ID>"

Contoh:
  BADGE_FOUNDER = "<:founder:1234567890123456>"
  BADGE_STAFF   = "<a:staff:9876543210987654>"   # animated
"""

# ══════════════════════════════════════════════════════════════════
# BADGE EMOJI
# ══════════════════════════════════════════════════════════════════

BADGE_FOUNDER    = "<:owner:1531552182573203486>"   # Emoji untuk badge FOUNDER
BADGE_DEVELOPER  = "<:Dev:1531552304447098950>"   # Emoji untuk badge DEVELOPER
BADGE_MANAGEMENT = "<:emoji_47:1528958972441137202>"   # Emoji untuk badge MANAGEMENT
BADGE_MODERATOR       = "<:emoji_68:1530536974723715222>"   # Emoji untuk badge MODERATOR — isi ID emoji lu di sini
BADGE_SERVER_MANAGER  = "<:emoji_49:1528959014304481311>"   # Emoji untuk badge SERVER MANAGER — isi ID emoji lu di sini
BADGE_STAFF      = "<:emoji_54:1528959142297997332>"   # Emoji untuk badge STAFF
BADGE_PREMIUM    = "<:premium:1528961463094612110>"   # Emoji untuk badge PREMIUM
BADGE_NOPREFIX   = "<:emoji_51:1528919382389035018>"   # Emoji untuk badge NO PREFIX
BADGE_USER       = "<:users:1531551241132441722>"   # Emoji untuk badge USER
BADGE_MOONKEEPER = "<a:emoji_55:1528919570918670396>"   # Emoji untuk badge MOONKEEPER — isi ID emoji lu di sini (fallback: 🌙)

# ══════════════════════════════════════════════════════════════════
# UI / SECTION EMOJI (untuk help, info, dll)
# ══════════════════════════════════════════════════════════════════

# Section headers di !vx help
ICON_MODERATION  = "<:1000368579:1578983839777161226>"   # Icon untuk section Moderation
ICON_ROLE        = "<:1000368606:1578984105410961559>"   # Icon untuk section Role & Voice
ICON_INFO        = "<:1000368594:1578983659216707644>"   # Icon untuk section Info
ICON_TICKET      = "<:1000368781:1578984682467622953>"   # Icon untuk section Ticket
ICON_LEVEL       = "<:1000368783:1578983226720919642>"   # Icon untuk section Level & XP
ICON_GIVEAWAY    = "<:1000368790:1578985385214746805>"   # Icon untuk section Giveaway
ICON_ANTISPAM    = "<:1000368593:1578983794893922335>"   # Icon untuk section Antispam
ICON_OWNER       = "<:1000368791:1578985807954575370>"   # Icon untuk section Owner Only
ICON_BOOST       = "<:1000368573:1578984561977720872>"   # Icon default notifikasi server boost — isi ID emoji boost lu di sini
ICON_ANTINUKE    = "<:1000368613:1578983406459687082>"   # Icon untuk section & alert Anti-Nuke — isi ID emoji lu di sini
ICON_VERIFICATION = "<:1000368592:1578983814728912906>"   # Icon untuk section & panel Verifikasi (captcha) — isi ID emoji lu di sini (fallback: 🔐)
ICON_IGNORE      = "<:1000368575:1578984546051948645>"
ICON_AUTOMOD     = "<:1000368591:1578983591914897408>"
ICON_AUTORESPONSE = "<:1000368607:1578983530262691944>"   # Icon untuk section Auto-Response — isi ID emoji lu di sini
ICON_AFK          = "<:1000368572:1578983862174875669>"   # Icon untuk section & notifikasi AFK — isi ID emoji lu di sini (fallback: 💤)
# Status / result icons
ICON_SUCCESS     = "<:1000368603:1578983095183609906>"   # Icon sukses (checklist, dll)
ICON_ERROR       = "<:1000368582:1578984434106109963>"   # Icon error / gagal
ICON_WARNING     = "<:1000368605:1578983380819640450>"   # Icon warning / peringatan
ICON_LOADING     = "<:1000368574:1578986739022823436>"   # Icon loading / proses

# ══════════════════════════════════════════════════════════════════
# BOT STATUS UPDATE ICONS (dipakai command `botstatus` — notif di channel
# status support server: online/maintenance/update/offline/degraded)
# ══════════════════════════════════════════════════════════════════
 
ICON_STATUS_ONLINE      = "<:1000368808:1578989935736659988>"   # isi ID emoji lu di sini (fallback: 🟢)
ICON_STATUS_OFFLINE     = "<:1000368807:1578989912932229241>"   # isi ID emoji lu di sini (fallback: 🔴)
ICON_STATUS_MAINTENANCE = "<:1000368804:1578989889557373129>"   # isi ID emoji lu di sini (fallback: 🟠)
ICON_STATUS_UPDATE      = "<:1000368806:1578989924009644082>"   # isi ID emoji lu di sini (fallback: 🔵)
ICON_STATUS_DEGRADED    = "<:1000368805:1578989901423185942>"   # isi ID emoji lu di sini (fallback: 🟡)

# ══════════════════════════════════════════════════════════════════
# EMBED BUILDER ICONS (dipakai command `embed` / `/embed` — help menu
# section icon & tombol Send di panel builder)
# ══════════════════════════════════════════════════════════════════
 
ICON_EMBED       = "<:1000368583:1578986941188415598>"   # Icon untuk section Embed Builder di help menu — isi ID emoji lu di sini (fallback: 🖼️)
ICON_EMBED_SEND  = "<:1000368610:1578983505864429759>"   # Icon untuk tombol Send di panel /embed — isi ID emoji lu di sini (fallback: ✅)
ICON_COMPONENT   = "<:1000368587:1578986915921661973>"   # Icon untuk section Message Component Builder (/component) di help menu — isi ID emoji lu di sini (fallback: 🔘)
 
# Profile card icons
ICON_PROFILE     = "<:emoji_52:1528948967314817024>"   # Icon di header profile
ICON_BADGES      = "<a:emoji_47:1528089656783142993>"   # Icon di ALL BADGES
ICON_COMMANDS    = "<a:music_2:1528961515879927949>"   # Icon di Commands Runned
ICON_PREMIUM_TAG = "<a:emoji_52:1529240243167826021>"   # Icon di keterangan premium

# Ticket icons
ICON_TICKET_OPEN  = "<:1000368785:1578983272304742400>"  # Icon tombol Open Ticket
ICON_TICKET_CLOSE = "<:1000368780:1578983293540372600>"  # Icon tombol Close Ticket

# Giveaway icons
ICON_GIVEAWAY_REACT = "<:1000368799:1578987578147872908>" # Icon reaksi giveaway (default 🎉 kalau kosong)
ICON_GIVEAWAY_PARTICIPANTS = "<:1000368615:1578987671760674906>"
ICON_WINNER          = "<:1000368801:1578987924744306868>" # Icon pengumuman pemenang

# ══════════════════════════════════════════════════════════════════
# ANIME ACTIONS (hug, slap, kiss, dll) — command `!vx hug @user` / `/anime`
# ══════════════════════════════════════════════════════════════════

ICON_ANIME = "<:1000368625:1578983613620555959>"   # Icon section Anime Actions di help menu & `!vx actions` — isi ID emoji lu di sini (fallback: 💞)

# Emoji tiap aksi, tampil di depan teks (mis. "🤗 Joel hugs Dom tightly!").
# Kosong = pakai emoji bawaan. Isi CUMA yang mau lu ganti, contoh:
#   ANIME_EMOJI = {"hug": "<:hug:1234567890123456>", "slap": "<a:slap:9876543210987654>"}
# Nama aksi yang valid:
#   hug kiss slap pat cuddle poke bite punch tickle handhold highfive feed bonk yeet glomp
#   peck carry baka wave wink stare nom thumbsup blowkiss cry laugh smile happy blush dance
#   sleep pout smug bored shrug facepalm yawn nod nope think angry clap cringe run
# Nama aksi yang salah / format emoji yang gak valid di-skip dan dicatat di log bot.
# Catatan: dropdown autocomplete `/anime` gak bisa nampilin emoji custom (batasan Discord),
# jadi di situ tetap pakai emoji bawaan.
ANIME_EMOJI = {}

# ══════════════════════════════════════════════════════════════════
# ANNOUNCEMENT GLOBAL & MAINTENANCE (`!vx gannounce`, `!vx news`, `!vx maintenance`)
# ══════════════════════════════════════════════════════════════════

ICON_ANNOUNCEMENT = "<:1000368578:1578983705819750400>"   # Icon section Announcements di help menu, header builder & `!vx news` (fallback: 📣)
ICON_MAINTENANCE  = "<:1000368828:1578994350539546745>"   # Icon di kartu status maintenance & tombol "Announce" (fallback: 🛠️)

# Icon per tipe announcement — tampil di judul pesan yang dikirim ke SEMUA server.
ICON_ANN_UPDATE      = "<:1000368830:1578994720959369237>"   # tipe "update"        (fallback: 🚀)
ICON_ANN_NEWS        = "<:1000368831:1578995023695978576>"   # tipe "announcement"  (fallback: 📢)
ICON_ANN_EVENT       = "<:1000368621:1578995083464937542>"   # tipe "event"         (fallback: 🎉)
ICON_ANN_MAINTENANCE = "<:1000368804:1578989889557373129>"   # tipe "maintenance"   (fallback: ICON_MAINTENANCE, lalu 🛠️)
ICON_ANN_INCIDENT    = "<:1000368832:1578995367012208771>"   # tipe "incident"      (fallback: 🚨)
ICON_ANN_SECURITY    = "<:1000368624:1578983254839795775>"   # tipe "security"      (fallback: 🔒)
# PENTING: announcement dikirim ke server LAIN. Emoji custom dari server lu cuma tampil di sana
# kalau bot punya izin "Use External Emojis" di channel tujuan — kalau enggak, yang muncul teks
# ":nama:". Paling aman pakai emoji APLIKASI (Application Emoji dari Developer Portal — gak butuh
# izin itu) atau biarkan kosong biar pakai emoji unicode bawaan.

# ══════════════════════════════════════════════════════════════════
# HELPER FUNCTION
# ══════════════════════════════════════════════════════════════════

def e(emoji_str: str, fallback: str = "") -> str:
    """
    Return emoji kalau sudah diisi, fallback kalau masih kosong.
    Contoh: e(BADGE_FOUNDER, "👑") → "<:founder:123>" atau "👑"
    """
    return emoji_str if emoji_str.strip() else fallback
