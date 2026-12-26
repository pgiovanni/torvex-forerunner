"""Message archive + mod-log — the message layer of the MEE6/Quark/Carl-bot
log replacement.

Two jobs, deliberately in one cog because the second depends on the first:

1. ARCHIVE — every guild message is persisted to messages.db (content, author,
   channel, attachments metadata, reply ref) the moment it arrives, and small
   attachments are cached to media_cache/ on disk. Discord's gateway tells you a
   message was deleted but not what it said; the archive is what lets us log
   content, and the media cache is what lets us RE-POST deleted images/videos
   (a deleted attachment's CDN URL dies with the message).

2. MOD-LOG — deletes, edits and bulk deletes are posted to the log channel as
   embeds. Single deletes are attributed via the audit log the way Quark does
   it: Discord AGGREGATES message_delete audit entries (a mod deleting a second
   message by the same author in the same channel bumps `count` on the existing
   entry instead of writing a new one), so we keep a {entry_id: count} cache
   and treat either a fresh entry or a count increase as evidence. No matching
   entry = the author deleted it themselves (self-deletes never hit the audit
   log). Bulk deletes get a chronological transcript .txt built from the
   archive plus the same attribution against message_bulk_delete entries.

Storage: ~1.25M messages ≈ 300-600 MB SQLite for the operator guild; every
other guild lives under a retention window (see RETENTION TIERS below) swept
every SWEEP_MINUTES. Re-posts made to the log channel persist in Discord, so a
cached file is deleted the moment it has been re-posted — the cache holds
pending files, not history.
Per-guild opt-in via security_config (msglog_* keys), same as antinuke/linkguard.
Backfill of pre-cog history = backfill_history.py (REST, writes the same DB).
"""
import asyncio
import glob
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections import OrderedDict

import discord
from discord import app_commands
from discord.ext import commands, tasks

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils import perm_failures  # noqa: E402
from utils.security_config import get_config, set_config, is_enabled, all_enabled  # noqa: E402
from utils.quiet_removals import is_quiet  # noqa: E402
from utils import mentions as mention_index  # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DB_PATH = os.path.join(ROOT, "messages.db")
MEDIA_DIR = os.path.join(ROOT, "media_cache")

# ── RETENTION TIERS ─────────────────────────────────────────────────────────
# This bot is public: anyone can add it. A message log that forgets is barely a
# log, but indefinite retention must never happen to a server by accident. The
# shape is the one Quark uses (2026-08-23): a SHORT rolling window for everyone,
# a LONG archive only where somebody took responsibility for it. Three tiers:
#
#   TEXT IS NEVER AGED OUT — any tier (Paul, 2026-09-10). Message text, edits,
#   the mention index, the structure ledger, the command log and the identity
#   ledger stay until somebody ASKS: `/msglog forget <uid>` (erasure request)
#   or a whole-guild purge, which since 2026-09-21 is an operator job through
#   `_purge_guild` — no command exposes it. Leaving the guild does NOT purge.
#   The trigger: Dismiss's #general was wiped back to the day the bot arrived,
#   and the free 24h text window had already thrown away everything but the
#   last day — an audit gap the log exists to close.
#   Size was weighed and accepted. The tiers below govern FILES only.
#
#   0. RECENT WINDOW (default, every msglog guild, no agreement needed)
#      Attachments are kept for MSGLOG_RECENT_HOURS (24h) and then swept, capped
#      per guild (MSGLOG_RECENT_MEDIA_MB) so a GIF-heavy stranger's server can't
#      evict the operator's evidence. Quark free: 12h + a per-channel cap.
#
#   1. PRO ARCHIVE (paid entitlement — the retention terms are agreed AT PURCHASE)
#      Files for MSGLOG_PRO_MEDIA_DAYS (30), the identity ledger surfaced through
#      `/msglog deleted` / `/msglog history`. The entitlement is granted by the
#      operator (`/msglog pro-grant`, fed by the web checkout) and THE GRANT
#      STAMPS THE ACCEPTANCE (Paul, 2026-09-21: "let them just do it when they
#      purchase it" — the /msglog terms family is gone). Buying the archive is
#      what makes the server's admin, not us, the one who decided to keep their
#      members' files longer. Quark Pro: 4 weeks.
#      (MSGLOG_PRO_TEXT_DAYS is kept as a knob for copy/compat; it no longer sweeps.)
#
#   2. OPERATOR ARCHIVE (MSGLOG_ARCHIVE_GUILDS — the operator's own servers)
#      Unlimited, nothing swept, full disk budget. Unchanged from before.
#
# Every row is keyed by guild_id and every read is filtered by it, so a guild is
# a lookup away and a purge-on-request hits exactly that guild.
ARCHIVE_GUILDS = {g.strip() for g in os.environ.get(
    "MSGLOG_ARCHIVE_GUILDS",
    os.environ.get("ALTGUARD_GUILD_ID", "")).split(",") if g.strip()}

# Tier 0/1 windows. Operator-controlled ONLY (environment) — a remote admin must
# not be able to turn the free window into indefinite storage on our disk.
RECENT_HOURS = max(1, int(os.environ.get("MSGLOG_RECENT_HOURS") or 24))
RECENT_MEDIA_MB = max(0, int(os.environ.get("MSGLOG_RECENT_MEDIA_MB") or 200))   # per guild
PRO_TEXT_DAYS = max(1, int(os.environ.get("MSGLOG_PRO_TEXT_DAYS") or 90))
PRO_MEDIA_DAYS = max(1, int(os.environ.get("MSGLOG_PRO_MEDIA_DAYS") or 30))
PRO_MEDIA_MB = max(0, int(os.environ.get("MSGLOG_PRO_MEDIA_MB") or 1024))        # per guild
PRO_GRACE_DAYS = max(0, int(os.environ.get("MSGLOG_PRO_GRACE_DAYS") or 3))       # sweep waits this long after expiry
PRO_URL = os.environ.get("MSGLOG_PRO_URL") or "https://torvex.app/Packages#discord-logging-pro"
SWEEP_MINUTES = max(5, int(os.environ.get("MSGLOG_SWEEP_MINUTES") or 30))

# guild_id -> entitlement row (expires_ts None = no expiry). Refilled from the
# archive_pro table at startup and after every grant; consulted per message.
_PRO = {}

# The operator's OWN guilds — the only ones whose settings page may influence
# shared disk policy (retention window, cache cap). A guild can be granted the
# media tier without being handed the operator's disk budget.
OPERATOR_GUILDS = {g.strip() for g in os.environ.get(
    "ALTGUARD_GUILD_ID", "").split(",") if g.strip()} or set(ARCHIVE_GUILDS)

# Bump when the terms text changes materially — acceptance records store the
# version they agreed to, so an old acceptance can be re-prompted rather than
# silently treated as consent to something they never read.
# ⚠️ There is NO in-Discord accept command since 2026-09-21: the terms are agreed
# at checkout and stamped by `/msglog pro-grant`. So a bump here drops every paid
# guild to the free FILE window with no way for them to fix it themselves —
# re-stamp the acceptance rows (or re-run pro-grant) in the same change.
TERMS_VERSION = 2   # v2 2026-08-23: free 24h window + Logging Pro windows

# guild_id -> acceptance row. Cached because on_message consults it per message;
# the DB table is the source of truth and this is refilled at startup.
_CONSENT = {}


# DRAFT — operator should review the wording before this ships publicly.
# Nothing in Discord renders this any more (`/msglog terms|accept-terms|
# revoke-terms` were removed 2026-09-21): this is the wording the PURCHASE flow
# has to show, and TERMS_VERSION is what a Pro grant stamps onto the guild.
# Keep the two in step — the checkout is the only place consent is now taken.
TERMS_TEXT = (
    "📜 **Message archive — data retention terms (v2)**\n"
    "**Every server already gets this, nothing to accept:** message text, edits and who-deleted-it "
    "are kept for as long as the bot is in the server, so a purge can always be audited. "
    f"Attachments are held for {RECENT_HOURS} hours, then swept automatically.\n\n"
    "**Logging Pro** keeps a real archive. Turning it on means the person who runs this bot "
    "stores your server's data on their machine for longer. Read this before you accept.\n"
    "**Stored:** message text, author, channel and timestamps · edit history · deletions and who "
    f"performed them · attachments, stickers and avatars (files for {PRO_MEDIA_DAYS} days) · "
    "member events (joins, leaves, nickname/username changes, timeouts, kicks, bans). "
    "Files are stored from the moment Logging Pro is granted.\n"
    f"**How long:** text for as long as the bot is here; files for {PRO_MEDIA_DAYS} days, rolling, "
    "while the Pro entitlement is active. Ask the operator and storage stops and everything held "
    "for this server is permanently deleted; when Pro lapses files fall back to the "
    f"{RECENT_HOURS}-hour window.\n"
    "**Who can read it:** people with Manage Server *in this server* (via the bot's commands), "
    "and the bot operator, who maintains the database and cannot be locked out of it.\n"
    "**Your side of it:** you tell your members what is logged, and you remain responsible for "
    "your community's data. The operator supplies the tooling, not the policy.\n"
    "**No guarantee of completeness:** outages, restarts, rate limits, size caps and Discord's "
    "own blind spots all lose records. Treat the archive as helpful, never as proof."
)


def consent_ok(guild_id) -> bool:
    """Current, un-revoked acceptance of the retention terms for this guild.

    Written by `/msglog pro-grant` since 2026-09-21 — the terms are agreed as
    part of the purchase, so the grant that fulfils it is what records them.
    """
    row = _CONSENT.get(str(guild_id))
    return bool(row) and int(row.get("version") or 0) >= TERMS_VERSION


def pro_active(guild_id, now=None, grace_days=0) -> bool:
    """Live Pro entitlement. `grace_days` lets the sweeper keep a lapsed guild's
    archive a few days past expiry so a late renewal doesn't lose history."""
    row = _PRO.get(str(guild_id))
    if not row:
        return False
    exp = row.get("expires_ts")
    if exp is None:
        return True
    try:
        exp = float(exp)
    except (TypeError, ValueError):
        # SQLite's dynamic typing accepts text in a REAL column, so a webhook
        # writing an ISO date instead of an epoch lands here. Treat an
        # unreadable expiry as EXPIRED (fail closed — a guild does not get a
        # paid archive because its row is malformed) rather than raising:
        # pro_active runs from _load_pro in __init__, and an exception there
        # takes the whole mod_log cog down with it.
        return False
    return exp + grace_days * 86400 > (now if now is not None else time.time())


def retention_tier(guild_id) -> str:
    """'operator' | 'pro' | 'recent' — which window this guild's data lives under."""
    gid = str(guild_id)
    if gid in ARCHIVE_GUILDS:
        return "operator"
    if consent_ok(gid) and pro_active(gid):
        return "pro"
    return "recent"


def guild_media_cap_bytes(guild_id):
    """Per-guild ceiling for cached files; None = operator guild, no ceiling."""
    tier = retention_tier(guild_id)
    if tier == "operator":
        return None
    return (PRO_MEDIA_MB if tier == "pro" else RECENT_MEDIA_MB) * 1024 * 1024

# Whole-cache disk limits come from the OPERATOR's environment only. They used
# to be max()'d across every msglog-enabled guild, which let any remote admin
# raise a shared global cap — and, because the cache is one flat LRU directory,
# let a busy remote server evict the operator's own moderation evidence.
MEDIA_CAP_GB = max(1, int(os.environ.get("MSGLOG_MEDIA_CAP_GB") or 5))
MEDIA_DAYS = max(1, int(os.environ.get("MSGLOG_MEDIA_DAYS") or 30))


def archives_messages(guild_id) -> bool:
    """Pro or operator: the identity ledger is SURFACED (`/msglog deleted`,
    `/msglog history`). Since 2026-09-10 this no longer governs how long text
    lives — every guild's rows are kept until the guild is purged — only which
    commands can read it back."""
    return retention_tier(guild_id) != "recent"


def archives_media(guild_id) -> bool:
    """Files beyond the recent window (Pro or operator). Avatar bytes ride on
    this too — those are members' FACES, so the free window records which
    picture it was (hash) and nothing more."""
    return retention_tier(guild_id) != "recent"


def unstored_attachments(atts, cached_paths, cap_mb):
    """Attachments named in the archive that have NO file on disk, with why.

    Feeds the honesty line on delete embeds: the log must never imply it kept
    something it didn't. Reasons are 'too large' (over the per-file cache cap)
    or 'not archived' (cache off / not granted / CDN fetch failed / pruned).
    """
    have = set()
    for p in cached_paths:
        parts = os.path.basename(p).split("_", 2)
        tok = parts[1] if len(parts) == 3 else ""
        if tok.isdigit():
            have.add(int(tok))
    cap = max(0, int(cap_mb or 0)) * 1024 * 1024
    missing = []
    for i, a in enumerate(atts or []):
        if i in have:
            continue
        size = a.get("size") or 0
        missing.append((a.get("filename") or "?",
                        "too large" if cap and size > cap else "not archived",
                        size))
    return missing
FLUSH_SECONDS = 30
RECENT_CAP = 4000           # in-memory rows for instant delete/edit lookups
AUDIT_WAIT = 1.3            # audit entries lag the gateway event slightly
AUDIT_FRESH_WINDOW = 120.0  # unseen audit entry counts as evidence only if this recent
ROLELOG_WINDOW = 20.0       # per-member role-log rate-limit window
ROLELOG_LIMIT = 6           # role changes per window before we pause this member's role logs
ROLELOG_COOLDOWN = 10.0     # after tripping the limit, suppress this member's role logs this long (no punishment)
ROLELOG_NUKE = 25           # role changes/window this high = griefing → quarantine as a nuke
SELFDEL_WINDOW = 300.0      # rolling window for the mass-self-delete detector
SELFDEL_THRESHOLD = 8       # self-deletes in window → alert (Yousef/apple.231 scrubbed
                            # their history before we caught them; self-deletes never
                            # hit the audit log, so anti-nuke is blind here BY DESIGN —
                            # this archive-side detector is the only tripwire possible)
SELFDEL_QUIET = 120.0       # episode ends after this long with no further deletes
MENTION_RE = re.compile(r"<@[!&]?\d+>|@everyone|@here")


def extract_mentions(content):
    """content -> (user_ids, role_ids, everyone, here), order-preserving dedupe.
    Ghost-ping forensics need WHO was pinged: raw <@id> markup in an embed
    renders as @unknown-user whenever the client can't resolve it."""
    c = content or ""
    users = list(dict.fromkeys(re.findall(r"<@!?(\d+)>", c)))
    roles = list(dict.fromkeys(re.findall(r"<@&(\d+)>", c)))
    return users, roles, "@everyone" in c, "@here" in c


def mentions_removed(old, new):
    """Mentions present in old content but gone from new — the edit-away ghost ping."""
    ou, orl, oe, oh = extract_mentions(old)
    nu, nrl, ne, nh = extract_mentions(new)
    return ([u for u in ou if u not in nu], [r for r in orl if r not in nrl],
            oe and not ne, oh and not nh)

COLOR_SELF_DELETE = 0xE67E22
COLOR_MOD_DELETE = 0xC0392B
COLOR_BULK = 0x8B0000
COLOR_EDIT = 0x3498DB
COLOR_JOIN = 0x3BA55D
COLOR_LEAVE = 0x95A5A6
COLOR_KICK = 0xE8A33D
COLOR_BAN = 0x992D22
COLOR_VOICE = 0x9B59B6
COLOR_ROLE = 0x1ABC9C
COLOR_CHANNEL = 0x5865F2
INVITES_DB = os.path.join(ROOT, "invites.db")  # invites cog's attribution store (read-only here)


# --------------------------------------------------------------------------- pure helpers
def _trunc(s, n=1024):
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _plain(s):
    """Render a user-chosen name safely inside an embed field.

    Names are attacker-controlled — a nickname of `@everyone` or one stuffed
    with markdown must not render as a ping or reformat the log entry. Mentions
    are defanged and markdown is escaped; the stored ledger keeps the raw value.
    """
    if not s:
        return ""
    s = str(s).replace("@", "@​")
    return discord.utils.escape_markdown(s)


def safe_filename(name, maxlen=80):
    """Attachment filenames go into filesystem paths — neutralize separators etc."""
    name = os.path.basename(name or "file")
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name[:maxlen] or "file"


def sticker_meta(stickers):
    """Rich archive metadata for a message's stickers. Name alone is useless
    for recovery — the id/url is what lets us grab the image later."""
    return [{"id": str(s.id), "name": s.name,
             "format": getattr(getattr(s, "format", None), "name", None),
             "url": getattr(s, "url", None)} for s in stickers]


def parse_stickers(raw):
    """Archived sticker column -> [{'id','name','format','url'}]. Rows written
    before 2026-07-17 stored a bare name list — normalize both shapes."""
    try:
        data = json.loads(raw or "[]")
    except (ValueError, TypeError):
        return []
    out = []
    for s in data:
        if isinstance(s, str):
            out.append({"id": None, "name": s, "format": None, "url": None})
        elif isinstance(s, dict):
            out.append({"id": s.get("id"), "name": s.get("name") or "?",
                        "format": s.get("format"), "url": s.get("url")})
    return out


def poll_meta(poll):
    """Archive metadata for a Discord poll. Polls carry no message.content, no
    attachments and no stickers, so without this a deleted poll archives as a
    fully EMPTY row and its delete log shows nothing at all (same failure
    shape as the sticker bug, hit live 2026-07-20)."""
    return {"question": poll.question or "",
            "answers": [{"text": a.text or "",
                         "emoji": str(a.emoji) if a.emoji else None}
                        for a in poll.answers],
            "multiple": bool(getattr(poll, "multiple", False)),
            "expires_ts": poll.expires_at.timestamp()
            if getattr(poll, "expires_at", None) else None}


_USER_MESSAGE_TYPES = {discord.MessageType.default, discord.MessageType.reply}


def archive_text(message):
    """What the archive stores as `content`. User messages: their text. System
    messages (join, boost, pin, thread-start …) have an EMPTY `content` —
    discord.py renders their line as `system_content` — so a ban's delete-days
    cascade sweeping "X joined the server" used to leave a blank transcript
    line that read like lost text (monki780, 2026-09-10). Keep the rendered
    line, tagged, so the row is never empty for no visible reason."""
    content = getattr(message, "content", None) or ""
    mtype = getattr(message, "type", None)
    if content or mtype in _USER_MESSAGE_TYPES:
        return content
    sys_text = (getattr(message, "system_content", None) or "").strip()
    tag = f"[system: {getattr(mtype, 'name', mtype)}]"
    return f"{tag} {sys_text}" if sys_text else tag


def forward_meta(message):
    """Metadata for a forwarded message (message_snapshots) — the other
    message type whose own content is empty. The forwarded text lives in the
    snapshot; the origin channel/message id in message.reference."""
    snaps = list(getattr(message, "message_snapshots", None) or [])
    if not snaps:
        return None
    s = snaps[0]
    ref = getattr(message, "reference", None)
    return {"content": s.content or "",
            "attachments": [a.filename for a in s.attachments],
            "stickers": [st.name for st in s.stickers],
            "origin_channel_id": str(ref.channel_id) if ref else None,
            "origin_message_id": str(ref.message_id)
            if ref and ref.message_id else None}


def parse_json_obj(raw):
    """Archived json-dict column (poll/forward) -> dict or None. NULL for all
    rows written before 2026-07-20; tolerates garbage."""
    try:
        data = json.loads(raw or "null")
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def format_poll(meta, joiner="\n"):
    """Human-readable poll rendering for embeds (newline) and transcripts."""
    if not meta:
        return ""
    parts = [meta.get("question") or "?"]
    for a in meta.get("answers") or []:
        e = f"{a.get('emoji')} " if a.get("emoji") else ""
        parts.append(f"• {e}{a.get('text') or ''}".rstrip())
    if meta.get("multiple"):
        parts.append("(multiple answers allowed)")
    return joiner.join(parts)


def format_forward(meta):
    """Human-readable forwarded-snapshot rendering for the delete embed."""
    if not meta:
        return ""
    parts = []
    if meta.get("origin_channel_id"):
        parts.append(f"from <#{meta['origin_channel_id']}>")
    if meta.get("content"):
        parts.append(_trunc(meta["content"], 800))
    if meta.get("attachments"):
        parts.append("[attachments: " + ", ".join(meta["attachments"]) + "]")
    if meta.get("stickers"):
        parts.append("[stickers: " + ", ".join(meta["stickers"]) + "]")
    return "\n".join(parts) or "(empty snapshot)"


def flood_update(times, now, window=SELFDEL_WINDOW, limit=SELFDEL_THRESHOLD):
    """Rolling self-delete counter for one member. Returns (pruned times incl.
    now, crossed) — crossed is True exactly once, on the delete that reaches
    the limit; the episode machinery owns everything after that."""
    times = [t for t in times if now - t <= window]
    times.append(now)
    return times, len(times) == limit


def media_display_name(path, atts):
    """Original filename for a cached media file. Cache names are
    '{message_id}_{i}_{fname}' for attachments and '{message_id}_s{i}_{name}.{ext}'
    for stickers; a digit token maps back into the attachment list (positional
    zip would drift when an oversized attachment was skipped)."""
    parts = os.path.basename(path).split("_", 2)
    tok = parts[1] if len(parts) == 3 else ""
    if tok.isdigit() and int(tok) < len(atts):
        return atts[int(tok)].get("filename") or parts[-1]
    return parts[-1]


# Only renderable media is ever re-uploaded to a log channel. Anything else
# (exe, zip, apk, pdf, scripts…) is summarized name+size+sha256 instead — the
# bot must never re-distribute a potentially hostile file under its own name
# to staff. The disk copy stays in media_cache for forensics until pruned.
REPOST_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".bmp",
                     ".mp4", ".mov", ".webm",
                     ".mp3", ".ogg", ".wav", ".m4a", ".flac"}


def is_repostable(path, atts):
    """True if this cached file is image/video/audio and safe to re-upload.
    Checks the original filename's extension first, then the content_type
    Discord recorded at post time (covers extensionless downloads)."""
    ext = os.path.splitext(media_display_name(path, atts).lower())[1]
    if ext in REPOST_MEDIA_EXTS:
        return True
    parts = os.path.basename(path).split("_", 2)
    tok = parts[1] if len(parts) == 3 else ""
    if tok.isdigit() and int(tok) < len(atts):
        ct = (atts[int(tok)].get("content_type") or "").lower()
        return ct.split("/")[0] in ("image", "video", "audio")
    return False


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def media_path_meta(path):
    """(guild_id | None, message_id | None, kind) from a cache path. Per-guild
    layout is media_cache/<gid>/<mid>_<i>_<name>; stickers use `_s<i>_`; the
    legacy flat layout has no guild dir. Pure for tests."""
    parent = os.path.basename(os.path.dirname(path))
    gid = parent if parent.isdigit() else None
    name = os.path.basename(path)
    parts = name.split("_", 2)
    # <mid>_<i>_ or <mid>_s<i>_ — the index slot is what proves the shape
    idx = parts[1] if len(parts) > 1 else ""
    is_sticker = idx.startswith("s") and idx[1:].isdigit()
    mid = parts[0] if parts[0] and (idx.isdigit() or is_sticker) else None
    return gid, mid, ("sticker" if is_sticker else "attachment")


def match_delete_entry(entries, cache, channel_id, author_id, now_ts,
                       fresh_window=AUDIT_FRESH_WINDOW):
    """Attribute a deletion from audit-log entries (newest first, as dicts:
    id/user_id/user_name/target_id/channel_id/count/created_ts).

    `cache` maps entry_id -> last seen count and is UPDATED with every entry we
    see (that update is the whole trick — it's how a count bump on an old
    aggregated entry becomes visible). Evidence = an entry matching the deleted
    message's channel + author that is either brand new AND fresh, or whose
    count grew since we last saw it. author_id=None (bulk) skips the author
    check. Returns the matching entry dict or None (= self-delete)."""
    hit = None
    for en in entries:
        prev = cache.get(en["id"])
        grew = prev is not None and en["count"] > prev
        fresh = prev is None and (now_ts - en["created_ts"]) <= fresh_window
        cache[en["id"]] = en["count"]
        matches = (en["channel_id"] == channel_id
                   and (author_id is None or en["target_id"] == author_id))
        if hit is None and matches and (grew or fresh):
            hit = en
    return hit


def build_transcript(rows, guild_name=""):
    """Chronological plain-text transcript of bulk-deleted messages, from
    archive rows (dicts). Uncached ids are listed at the end."""
    lines = [f"Bulk-deleted messages — {guild_name}", "=" * 60]
    for r in sorted(rows, key=lambda r: int(r["message_id"])):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["created_ts"] or 0))
        atts = ""
        try:
            names = [a.get("filename", "?") for a in json.loads(r["attachments"] or "[]")]
            if names:
                atts = f"  [attachments: {', '.join(names)}]"
        except (ValueError, TypeError):
            pass
        st = parse_stickers(r.get("stickers") if isinstance(r, dict) else None)
        if st:
            atts += f"  [stickers: {', '.join(s['name'] for s in st)}]"
        pm = parse_json_obj(r.get("poll") if isinstance(r, dict) else None)
        if pm:
            atts += f"  [poll: {format_poll(pm, joiner=' | ')}]"
        fw = parse_json_obj(r.get("forward") if isinstance(r, dict) else None)
        if fw:
            atts += f"  [forwarded: {_trunc(fw.get('content') or '', 200)}]"
        lines.append(f"[{ts}] {r['author_name'] or r['author_id']} ({r['author_id']}): "
                     f"{r['content'] or ''}{atts}")
    return "\n".join(lines) + "\n"


def files_to_prune(entries, cutoff_ts):
    """entries = [(path, mtime)]; return paths older than cutoff. Pure for tests."""
    return [p for p, m in entries if m < cutoff_ts]


def files_to_evict(entries, max_bytes):
    """entries = [(path, mtime, size)]; if the total exceeds max_bytes, return
    oldest-first paths to delete until back under the cap. Pure for tests."""
    total = sum(s for _, _, s in entries)
    evict = []
    for path, _, size in sorted(entries, key=lambda e: e[1]):
        if total <= max_bytes:
            break
        evict.append(path)
        total -= size
    return evict


def _jsonable(v):
    """Audit-log diff values → something json.dumps accepts, losslessly enough
    to grep: Permissions become the list of granted flag names, snowflake
    objects their id/name, everything exotic its str()."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, discord.Permissions):
        return sorted(p for p, on in v if on)
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if hasattr(v, "id"):
        name = getattr(v, "name", None)
        return f"{name} ({v.id})" if name else str(v.id)
    return str(v)


def audit_changes_json(changes):
    """AuditLogChanges → json '[{key, before, after}]' or None. Walks the
    before/after AuditLogDiff pairs (each iterates as (attr, value)), so it
    works for every action type without per-kind code."""
    if changes is None:
        return None
    try:
        b = dict(iter(getattr(changes, "before", None) or ()))
        a = dict(iter(getattr(changes, "after", None) or ()))
    except Exception:
        return None
    keys = [k for k in list(b) + [k for k in a if k not in b]]
    out = [{"key": k, "before": _jsonable(b.get(k)), "after": _jsonable(a.get(k))} for k in keys]
    return json.dumps(out, default=str)[:4000] if out else None


def perm_diff_lines(b_allow, b_deny, a_allow, a_deny):
    """Human-readable lines for a permission-overwrite change. Inputs are
    {perm_name: bool} dicts (dict(discord.Permissions)). A perm can move
    between three states — allowed / denied / inherit — so the diff is three
    buckets: newly allowed, newly denied, and reset-to-inherit (cleared from
    allow or deny without landing in the other). Empty list = nothing changed."""
    def on(d):
        return {p for p, v in (d or {}).items() if v}
    ba, bd, aa, ad = on(b_allow), on(b_deny), on(a_allow), on(a_deny)
    lines = []
    if aa - ba:
        lines.append("✅ allow: " + ", ".join(f"`{p}`" for p in sorted(aa - ba)))
    if ad - bd:
        lines.append("⛔ deny: " + ", ".join(f"`{p}`" for p in sorted(ad - bd)))
    inherit = ((ba - aa) | (bd - ad)) - aa - ad
    if inherit:
        lines.append("↔️ inherit: " + ", ".join(f"`{p}`" for p in sorted(inherit)))
    return lines


CHAN_MOVE_SETTLE = 3.0      # one drag fires an update per shifted channel — collect this long, post once
CHAN_MOVE_ACTOR_SECS = 20.0 # how long a channel_update audit actor stays usable for a reorder
CHAN_MOVE_MAX_LINES = 15
REACTLOG_WINDOW = 60.0      # per-member reaction-removal rate limit window
REACTLOG_LIMIT = 5          # removals logged per window; the rest are dropped (toggle spam)


def channel_move_lines(moves, limit=CHAN_MOVE_MAX_LINES):
    """Lines for a settled batch of channel moves → (category_lines, reorder_lines).

    `moves` = dicts with: where (mention / bold name), from_cat / to_cat
    (category NAME or None), cat_changed, from_pos / to_pos (0-based, as
    Discord stores them), synced (True / False / None = unknown).
    A move that ended where it started is dropped. A category change is its
    own line — it can change who sees the channel, a reorder can't — and never
    also listed as a reorder. Reorders show the biggest jump first: dragging one
    channel shifts every sibling by one, and the dragged one is the story."""
    cat, pos = [], []
    for m in moves:
        if m.get("cat_changed"):
            if m.get("from_cat") == m.get("to_cat"):
                continue   # moved out and back inside the window
            dest = f"moved to **{m['to_cat']}**" if m.get("to_cat") else "moved out of its category"
            src = f" (from **{m['from_cat']}**)" if m.get("from_cat") else " (had no category)"
            sync = {True: " · permissions synced with the category",
                    False: " · keeps its own permissions"}.get(m.get("synced"), "")
            cat.append(f"{m['where']} {dest}{src}{sync}")
        elif m.get("from_pos") != m.get("to_pos") and m.get("from_pos") is not None \
                and m.get("to_pos") is not None:
            d = m["to_pos"] - m["from_pos"]
            inside = f" in **{m['to_cat']}**" if m.get("to_cat") else ""
            pos.append((abs(d), f"{m['where']} moved {'down' if d > 0 else 'up'}{inside}: "
                                f"position {m['from_pos'] + 1} → {m['to_pos'] + 1}"))
    pos.sort(key=lambda t: -t[0])
    lines = [t[1] for t in pos]
    if len(lines) > limit:
        lines = lines[:limit] + [f"…and {len(lines) - limit} more shifted"]
    return cat, lines


def invite_lines(code, channel, max_age, max_uses, uses, temporary, deleted, now=None):
    """Description lines for an invite created / deleted embed."""
    lines = [f"`discord.gg/{code}`" + (f" → {channel}" if channel else "")]
    if deleted:
        if uses is not None:
            lines.append(f"used {uses} time{'s' if uses != 1 else ''}")
    else:
        if max_age:
            lines.append(f"expires <t:{int((now or time.time()) + int(max_age))}:R>")
        else:
            lines.append("never expires")
        if max_uses:
            lines.append(f"max uses: {max_uses}")
        if temporary:
            lines.append("temporary membership (kicked on disconnect unless given a role)")
    return lines


# When OUR bot bulk-deletes on a mod's behalf (/prune-messages), the audit log
# names the bot and Discord drops the X-Audit-Log-Reason on bulk deletes
# (verified live) — so the moderation cog registers the invoker here instead.
_bot_purges = {}  # channel_id(str) -> (mod_id, mod_name, ts)


def note_bot_purge(channel_id, mod_id, mod_name, now=None):
    _bot_purges[str(channel_id)] = (int(mod_id), mod_name, now or time.time())


def purge_invoker(purges, channel_id, now, window=60.0):
    """The mod who asked the bot to purge this channel just now, or None."""
    rec = purges.get(str(channel_id))
    if rec and now - rec[2] <= window:
        return rec[0], rec[1]
    return None


# When OUR bot deletes ONE message itself (LinkGuard taking an invite down),
# Discord writes no audit entry at all — single deletes by a bot are not
# audited — so the archive called it a self-delete, the embed read "⚡ Deleted
# 2s after posting" and the mass-self-delete tripwire counted it. The cog that
# deletes registers the message here first; the delete listener reads it.
_bot_deletes = OrderedDict()  # message_id(str) -> (reason, ts)


def note_bot_delete(message_id, reason, now=None):
    """Call BEFORE the delete request — the gateway event can beat the reply."""
    _bot_deletes[str(message_id)] = (str(reason or "automatic removal"), now or time.time())
    while len(_bot_deletes) > 1024:
        _bot_deletes.popitem(last=False)


def bot_delete_reason(deletes, message_id, now, window=120.0):
    """Why the bot deleted this message just now, or None. One-shot."""
    rec = deletes.pop(str(message_id), None)
    if rec and now - rec[1] <= window:
        return rec[0]
    return None


def _deleter_name(hit):
    """Deleter for the archive row. Audit reasons matter when a BOT performed
    the deletion on a human's behalf (/prune-messages stamps
    '/prune-messages by mod (id)' — the reason is the real WHO)."""
    return hit["user_name"] + (f" — {hit['reason']}" if hit.get("reason") else "")


def _deleter_line(hit):
    """Deleter field for log embeds, reason included when present."""
    line = f"<@{hit['user_id']}> (`{hit['user_id']}`)"
    if hit.get("reason"):
        line += f"\n📝 {_trunc(hit['reason'], 480)}"
    return line


AVATAR_SETTLE_SECS = 4.0   # how long an account-avatar change must hold before it is logged


def _asset_key(asset):
    """Discord's hash for an avatar asset; None for the default avatar."""
    return getattr(asset, "key", None) if asset else None


class ModLog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._pending = OrderedDict()   # message_id -> row dict, awaiting flush
        self._recent = OrderedDict()    # message_id -> row dict (same objects)
        self._audit_cache = {}          # audit entry_id -> last seen count
        self._audit_lock = asyncio.Lock()
        self._primed = set()            # guild ids whose audit cache is primed
        self._removals = {}             # user_id -> kick/ban audit record (classifies member_remove)
        self._removal_ids_seen = set()  # audit entry ids consumed by the fallback poll
        self._role_changes = {}         # user_id -> member_role_update audit record (attributes role diffs)
        self._member_updates = {}       # user_id -> member_update audit record (attributes nick + timeout)
        self._avatar_pending = {}       # user_id -> avatar asset from BEFORE the first change still settling
        self._avatar_tasks = set()      # settle tasks (held so they aren't garbage-collected mid-sleep)
        self._rolelog_hits = {}         # user_id -> [timestamps] for role-log rate limiting
        self._rolelog_cd = {}           # user_id -> cooldown-until ts (logs suppressed while spamming)
        self._chan_moves = {}           # guild_id -> {"items": {channel_id: move dict}, "last": ts} still settling
        self._chan_move_tasks = set()   # settle tasks (held so they aren't garbage-collected mid-sleep)
        self._chan_move_actor = {}      # guild_id -> channel_update audit actor {"by_id","by_name","ts"}
        self._reactlog_hits = {}        # (guild_id, user_id) -> [timestamps] for reaction-log rate limiting
        self._bytes_since_cap_check = 0  # fresh cache writes since the last size-cap enforcement
        self._selfdel = {}              # (guild_id, author_id) -> {"times": [...], "episode": {...}|None}
        os.makedirs(MEDIA_DIR, exist_ok=True)
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute(
                """CREATE TABLE IF NOT EXISTS messages (
                       message_id  TEXT PRIMARY KEY,
                       guild_id    TEXT, channel_id TEXT,
                       author_id   TEXT, author_name TEXT,
                       bot         INTEGER, webhook INTEGER,
                       created_ts  REAL,
                       content     TEXT,
                       reply_to    TEXT,
                       attachments TEXT,           -- json [{filename,url,size,content_type}]
                       stickers    TEXT,
                       deleted_ts  REAL,
                       deleted_by  TEXT, deleted_by_name TEXT,
                       delete_kind TEXT            -- 'self' | 'mod' | 'bulk' | 'unknown'
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_msgs_chan ON messages(guild_id, channel_id, created_ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_msgs_author ON messages(guild_id, author_id, created_ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_msgs_deleted ON messages(guild_id, deleted_ts)")
            # 2026-07-20: polls + forwarded messages archive as empty rows without these
            cols = {r[1] for r in c.execute("PRAGMA table_info(messages)")}
            for col in ("poll", "forward"):
                if col not in cols:
                    c.execute(f"ALTER TABLE messages ADD COLUMN {col} TEXT")
            c.execute(
                """CREATE TABLE IF NOT EXISTS edits (
                       message_id TEXT, guild_id TEXT,
                       edited_ts REAL, old_content TEXT, new_content TEXT
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_edits_msg ON edits(message_id)")
            # 2026-09-06: who-was-pinged index for /mentions — a content scan of the
            # 2 GB archive took 24 s; this is one indexed read (utils/mentions.py).
            mention_index.ensure_schema(c)
            # 2026-07-28: identity/lifecycle ledger. Embeds in a log channel are
            # NOT searchable — a 2025 investigation stalled because the only
            # record of a deleted account's names and numeric id lived inside
            # Carl-bot embeds, which no SQL query can see. Everything this cog
            # logs about a PERSON is mirrored here in plain text, keyed by uid,
            # so a deleted account's history stays greppable forever.
            c.execute(
                """CREATE TABLE IF NOT EXISTS identity_events (
                       ts        REAL,
                       guild_id  TEXT,
                       uid       TEXT,
                       username  TEXT,     -- account name as seen at event time
                       kind      TEXT,     -- nick|username|global_name|avatar|timeout|
                                           -- untimeout|join|leave|kick|ban|unban|roles
                       before    TEXT,
                       after     TEXT,
                       by_uid    TEXT,
                       by_name   TEXT,
                       reason    TEXT
                   )""")
            # Avatar bytes, deduped by Discord's asset hash. Stored as a BLOB
            # rather than base64 — SQLite handles small blobs faster than the
            # filesystem and base64 would inflate every row by a third for
            # nothing. The point is that a CDN avatar URL dies with the account:
            # if we only kept the hash, a deleted adversary's picture is gone.
            c.execute(
                """CREATE TABLE IF NOT EXISTS avatar_blobs (
                       hash        TEXT PRIMARY KEY,
                       uid         TEXT,
                       first_seen  REAL,
                       content_type TEXT,
                       size        INTEGER,
                       data        BLOB
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_avatar_uid ON avatar_blobs(uid)")
            # Who agreed to us keeping their server's data, when, and to which
            # version of the terms. Kept in the same DB as the data it licenses,
            # so a copy of the archive always carries its own permission slip.
            c.execute(
                """CREATE TABLE IF NOT EXISTS archive_consent (
                       guild_id    TEXT PRIMARY KEY,
                       guild_name  TEXT,
                       uid         TEXT,           -- who accepted (guild owner)
                       username    TEXT,
                       accepted_ts REAL,
                       version     INTEGER,
                       revoked_ts  REAL
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ident_uid ON identity_events(uid, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ident_kind ON identity_events(guild_id, kind, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_ident_after ON identity_events(after)")
            # 2026-08-23: Logging Pro entitlement. One row per guild; the web
            # checkout (or the operator by hand) extends expires_ts. Consent is
            # a separate table on purpose — paying and agreeing are different
            # acts by possibly different people, and both are required.
            c.execute(
                """CREATE TABLE IF NOT EXISTS archive_pro (
                       guild_id    TEXT PRIMARY KEY,
                       guild_name  TEXT,
                       expires_ts  REAL,           -- NULL = no expiry
                       granted_ts  REAL,
                       granted_by  TEXT,
                       note        TEXT,
                       order_ref   TEXT            -- web order id, for idempotent grants
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_edits_guild_ts ON edits(guild_id, edited_ts)")
            # 2026-08-29: guild-structure ledger. Role / channel / permission-
            # overwrite / emoji-sticker / AutoMod-rule changes and member role
            # add/removes used to exist ONLY as embeds — one `?purge` of the log
            # channel (Dismiss, 8/29) erased the whole setup history, and
            # Discord's own audit log forgets after 45 days. Same rule as the
            # identity ledger: anything worth logging lands in a queryable
            # table, plain text, with WHO + before/after.
            c.execute(
                """CREATE TABLE IF NOT EXISTS guild_events (
                       ts          REAL,
                       guild_id    TEXT,
                       kind        TEXT,     -- role|channel|overwrite|emoji|sticker|
                                             -- automod_rule|member_roles
                       action      TEXT,     -- create|delete|update|add|remove
                       target_type TEXT,     -- role|channel|member|emoji|sticker|rule
                       target_id   TEXT,
                       target_name TEXT,
                       by_uid      TEXT,
                       by_name     TEXT,
                       reason      TEXT,
                       summary     TEXT,     -- the plain-text lines the embed showed
                       changes     TEXT      -- json [{key,before,after}]
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_gev_guild_ts ON guild_events(guild_id, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_gev_target ON guild_events(guild_id, target_id, ts)")
            # 2026-12-26 (Paul): channel order is NUMBERS, not prose. One row per
            # channel a move touched — positions (0-based, as Discord stores
            # them) plus the category id on each side; from_category_id !=
            # to_category_id is a category move. Category names are not repeated
            # here: they live once in channel_categories.
            c.execute(
                """CREATE TABLE IF NOT EXISTS channel_moves (
                       ts               REAL,
                       guild_id         TEXT,
                       channel_id       TEXT,
                       from_position    INTEGER,
                       to_position      INTEGER,
                       from_category_id TEXT,     -- NULL = not in a category
                       to_category_id   TEXT,
                       by_uid           TEXT      -- NULL = Discord recorded no actor
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_chmove_guild ON channel_moves(guild_id, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_chmove_chan ON channel_moves(channel_id, ts)")
            c.execute(
                """CREATE TABLE IF NOT EXISTS channel_categories (
                       category_id TEXT PRIMARY KEY,
                       guild_id    TEXT,
                       name        TEXT,
                       position    INTEGER,
                       updated_ts  REAL,
                       deleted_ts  REAL           -- set when the category is deleted; row kept so old moves still resolve
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_chcat_guild ON channel_categories(guild_id)")
            # Slash-command usage. Discord keeps no record of who ran what, an
            # ephemeral reply leaves nothing in the archive, and a denied command
            # (CheckFailure) is invisible everywhere — so someone mapping the
            # bot's command surface left no trace at all (8/29). Same retention
            # as guild_events: the guild's text window, purged with the guild.
            c.execute(
                """CREATE TABLE IF NOT EXISTS command_log (
                       ts         REAL,
                       guild_id   TEXT,     -- 'dm' outside a guild
                       channel_id TEXT,
                       user_id    TEXT,
                       user_name  TEXT,
                       command    TEXT,     -- qualified name: 'msglog audit'
                       options    TEXT,     -- json {name: value}, truncated
                       ok         INTEGER,  -- 1 completed, 0 raised
                       error      TEXT      -- error class when ok=0
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_cmd_guild_ts ON command_log(guild_id, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_cmd_user ON command_log(guild_id, user_id, ts)")
            # Permanent record of every cached file: hash + metadata outlive the
            # bytes (Paul, 2026-09-10: "we can store hashes forever, for all
            # servers, and metadata"). A swept file keeps its row with swept_ts
            # set, so "was this exact image posted here before" stays answerable.
            c.execute(
                """CREATE TABLE IF NOT EXISTS media_index (
                       path         TEXT PRIMARY KEY,  -- cache path when written
                       message_id   TEXT,
                       guild_id     TEXT,
                       channel_id   TEXT,
                       author_id    TEXT,
                       filename     TEXT,
                       size         INTEGER,
                       content_type TEXT,
                       kind         TEXT,     -- 'attachment' | 'sticker'
                       sha256       TEXT,
                       cached_ts    REAL,
                       swept_ts     REAL,     -- NULL while the bytes are still on disk
                       swept_reason TEXT      -- 'window' | 'cap' | 'reposted' | 'purge'
                   )""")
            c.execute("CREATE INDEX IF NOT EXISTS idx_media_msg ON media_index(message_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_media_sha ON media_index(sha256)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_media_guild ON media_index(guild_id, cached_ts)")
        self._load_consent()
        self._load_pro()
        self._guild_bytes = {}          # guild_id -> cached-file bytes on disk (lazy, kept current)

    def _load_consent(self):
        """Refill the acceptance cache from disk. Consulted per message, so it
        must never touch the DB on the hot path."""
        _CONSENT.clear()
        try:
            with self._conn() as c:
                for r in c.execute("SELECT * FROM archive_consent WHERE revoked_ts IS NULL"):
                    _CONSENT[str(r["guild_id"])] = dict(r)
        except Exception:
            pass  # a consent read that fails must fail CLOSED: no rows = no retention
        self._export_tiers()

    def _load_pro(self):
        """Refill the entitlement cache. Same fail-closed rule as consent."""
        _PRO.clear()
        try:
            with self._conn() as c:
                for r in c.execute("SELECT * FROM archive_pro"):
                    _PRO[str(r["guild_id"])] = dict(r)
        except Exception:
            pass
        self._export_tiers()

    def _export_tiers(self):
        """Publish each guild's retention tier for the dashboard's Mod Logs
        page (same no-drift pipe as ai-energy.json: written from the live
        tables, never hand-maintained). The dashboard can't read messages.db
        and shouldn't — this is the only thing it needs from it. Best-effort."""
        path = os.getenv("TORVEX_MSGLOG_TIERS_JSON", "/var/lib/torvex/msglog-tiers.json")
        try:
            guilds = {}
            for gid in set(_PRO) | set(_CONSENT) | set(ARCHIVE_GUILDS):
                row = _PRO.get(gid) or {}
                guilds[gid] = {
                    "tier": retention_tier(gid),
                    "pro_expires_ts": row.get("expires_ts"),
                    "pro_active": pro_active(gid),
                    "terms_accepted": consent_ok(gid),
                }
            payload = {
                "recent_hours": RECENT_HOURS, "recent_media_mb": RECENT_MEDIA_MB,
                "pro_text_days": PRO_TEXT_DAYS, "pro_media_days": PRO_MEDIA_DAYS,
                "pro_media_mb": PRO_MEDIA_MB, "pro_url": PRO_URL,
                "text_kept_forever": True,   # since 2026-09-10: tiers govern files only
                "terms_version": TERMS_VERSION,
                "guilds": guilds, "generated_at": int(time.time()),
            }
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1)
            os.replace(tmp, path)
        except Exception as e:
            # Never raise: this runs from _load_pro/_load_consent, which run
            # from __init__. A docs artifact must not be able to stop the cog
            # from loading (deletes, edits, joins would all stop being logged).
            print(f"[mod_log] tier export skipped: {e!r}")

    # ------------------------------------------------------------- media layout
    # Files live in a per-guild subdirectory (media_cache/<guild_id>/...) so a
    # guild's usage is one directory size and its purge is one rmtree. The old
    # flat layout is still READ (operator guild's pre-existing cache) and is
    # aged out by the pruner like before.
    def _media_dir(self, guild_id, create=False):
        d = os.path.join(MEDIA_DIR, str(guild_id))
        if create:
            os.makedirs(d, exist_ok=True)
        return d

    def _guild_media_bytes(self, guild_id):
        gid = str(guild_id)
        if gid not in self._guild_bytes:
            entries = []
            try:
                for e in os.scandir(self._media_dir(gid)):
                    if e.is_file():
                        st = e.stat()
                        entries.append((e.path, st.st_mtime, st.st_size))
            except OSError:
                pass
            self._guild_bytes[gid] = self._unique_bytes(entries)
        return self._guild_bytes[gid]

    def _note_media_bytes(self, guild_id, delta):
        gid = str(guild_id)
        self._guild_bytes[gid] = max(0, self._guild_media_bytes(gid) + delta)

    def _remove_media_file(self, path, reason="window"):
        """Delete a cached file and keep the per-guild byte count honest. The
        media_index row STAYS — it just records when and why the bytes went."""
        try:
            size = os.path.getsize(path)
            os.remove(path)
        except OSError:
            return False
        parent = os.path.basename(os.path.dirname(path))
        if parent.isdigit():
            self._note_media_bytes(parent, -size)
        try:
            with self._conn() as c:
                c.execute("UPDATE media_index SET swept_ts=?, swept_reason=? WHERE path=? AND swept_ts IS NULL",
                          (time.time(), reason, path))
        except sqlite3.Error as e:
            print(f"[mod_log] media_index sweep note failed for {path}: {e!r}")
        return True

    def _index_media_file(self, path, message_id, guild_id, channel_id=None, author_id=None,
                          filename=None, content_type=None, kind="attachment", size=None,
                          cached_ts=None, dedupe=True):
        """Blocking: hash one cached file, record it, and — when an identical
        file is already cached anywhere — replace it with a hardlink to that
        copy so the bytes exist once on disk (Paul, 9/10: "only one of each
        hash"). Every message keeps its own path; a link going away never
        touches the others. Idempotent on path."""
        try:
            digest = file_sha256(path)
            if size is None:
                size = os.path.getsize(path)
        except OSError:
            return False
        if dedupe:
            self._dedupe_into(path, digest)
        with self._conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO media_index (path,message_id,guild_id,channel_id,author_id,"
                "filename,size,content_type,kind,sha256,cached_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (path, str(message_id) if message_id else None,
                 str(guild_id) if guild_id else None,
                 str(channel_id) if channel_id else None,
                 str(author_id) if author_id else None,
                 filename, size, content_type, kind, digest,
                 cached_ts if cached_ts is not None else time.time()))
        return True

    def _dedupe_into(self, path, digest):
        """Blocking: if another live cache entry has the same sha256, turn `path`
        into a hardlink of it. Returns True when linked. Same filesystem is a
        given (one media_cache tree); anything odd just leaves the file as is."""
        with self._conn() as c:
            others = [r[0] for r in c.execute(
                "SELECT path FROM media_index WHERE sha256=? AND swept_ts IS NULL AND path!=? "
                "ORDER BY cached_ts LIMIT 8", (digest, path))]
        for other in others:
            try:
                if not os.path.isfile(other) or os.path.samefile(other, path):
                    continue
                tmp = path + ".dedupe"
                os.link(other, tmp)
                os.replace(tmp, path)
                return True
            except OSError:
                continue
        return False

    def _dedupe_existing(self):
        """Blocking, one-shot: collapse live index rows that share a sha256 but
        still hold separate copies on disk (files indexed before dedupe
        existed). Oldest cached copy is the one the others link to. Returns
        the number of files turned into links."""
        with self._conn() as c:
            rows = c.execute(
                "SELECT sha256, path FROM media_index WHERE swept_ts IS NULL AND sha256 IN "
                "(SELECT sha256 FROM media_index WHERE swept_ts IS NULL GROUP BY sha256 HAVING COUNT(*) > 1) "
                "ORDER BY sha256, cached_ts").fetchall()
        linked = 0
        canonical = {}
        for digest, path in rows:
            if not os.path.isfile(path):
                continue
            head = canonical.get(digest)
            if head is None:
                canonical[digest] = path
                continue
            try:
                if os.path.samefile(head, path):
                    continue
                tmp = path + ".dedupe"
                os.link(head, tmp)
                os.replace(tmp, path)
                linked += 1
            except OSError:
                continue
        if linked:
            self._guild_bytes.clear()
        return linked

    @staticmethod
    def _unique_bytes(entries):
        """Sum sizes counting each inode once — hardlinked duplicates share bytes."""
        seen, total = set(), 0
        for path, _, size in entries:
            try:
                st = os.stat(path)
                key = (st.st_dev, st.st_ino)
            except OSError:
                continue
            if key in seen:
                continue
            seen.add(key)
            total += size
        return total

    def _index_existing_media(self):
        """Blocking, one-shot at startup: files on disk that predate media_index
        get hashed and recorded (message/channel/author looked up from the
        archive by the id in the filename). Returns rows added."""
        with self._conn() as c:
            known = {r[0] for r in c.execute("SELECT path FROM media_index")}
        added = 0
        for path, mtime, size in sorted(self._all_media_entries(), key=lambda e: e[1]):
            if path in known:
                continue
            gid, mid, kind = media_path_meta(path)
            row = self._row_from_db(mid) if mid else None
            if row is not None:
                gid = gid or row["guild_id"]
            # cached_ts = the file's mtime: it WAS cached then, and the sweep
            # ages by cached_ts (a hardlink shares its inode's mtime, so mtime
            # alone would let an old home copy age a fresh tenant link out).
            self._index_media_file(
                path, mid, gid,
                channel_id=row["channel_id"] if row else None,
                author_id=row["author_id"] if row else None,
                filename=os.path.basename(path).split("_", 2)[-1],
                kind=kind, size=size, cached_ts=mtime)
            added += 1
        return added

    def _conn(self):
        c = sqlite3.connect(DB_PATH, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    async def cog_load(self):
        self.flusher.start()
        self.retention_sweeper.start()
        # Failed app commands never reach a listener — only tree.on_error sees
        # them. Chain in front of whatever handler is set (recon_watch does the
        # same) and always hand the error on.
        self._orig_tree_error = self.bot.tree.on_error
        self.bot.tree.on_error = self._on_tree_error
        # Prime the audit cache BEFORE any delete event arrives. Priming lazily
        # at event time is a bug: the fetch would cache the very entry we're
        # trying to attribute, making it look already-seen.
        self._prime_task = asyncio.create_task(self._prime_all())

    async def _prime_all(self):
        await self.bot.wait_until_ready()
        for gid in all_enabled("msglog"):
            guild = self.bot.get_guild(gid)
            if guild is not None:
                await self._prime_audit(guild)

    async def cog_unload(self):
        self.flusher.cancel()
        self.retention_sweeper.cancel()
        self._prime_task.cancel()
        for t in list(self._avatar_tasks):
            t.cancel()
        if getattr(self, "_orig_tree_error", None) is not None:
            self.bot.tree.on_error = self._orig_tree_error
        self._flush()

    # ------------------------------------------------------------- command log
    def _record_command(self, interaction, command=None, error=None):
        """One row per slash-command invocation, completed or denied.

        Best-effort and swallowing, like the other ledgers. `error` is unwrapped
        to the class the check/handler actually raised (MissingPermissions,
        CheckFailure, CommandOnCooldown…) — that class is the enumeration signal.
        """
        try:
            if interaction.type != discord.InteractionType.application_command:
                return
            cmd = command if command is not None else getattr(interaction, "command", None)
            name = getattr(cmd, "qualified_name", None)
            if not name:
                name = str((getattr(interaction, "data", None) or {}).get("name") or "?")
            opts = None
            ns = getattr(interaction, "namespace", None)
            # /confess: the text is the secret. The author record belongs in
            # the server's admins-only channel, not beside the words in here.
            if ns is not None and name != "confess":
                try:
                    d = {k: _jsonable(v) for k, v in iter(ns)}
                    opts = json.dumps(d, default=str)[:500] if d else None
                except Exception:
                    opts = None
            err = None
            if error is not None:
                err = getattr(error, "original", None) or error
                err = type(err).__name__
            user = interaction.user
            with self._conn() as c:
                c.execute(
                    "INSERT INTO command_log (ts, guild_id, channel_id, user_id, user_name,"
                    " command, options, ok, error) VALUES (?,?,?,?,?,?,?,?,?)",
                    (time.time(),
                     str(interaction.guild_id) if interaction.guild_id else "dm",
                     str(interaction.channel_id) if interaction.channel_id else None,
                     str(user.id), str(user)[:100], name[:100], opts,
                     0 if error is not None else 1, err))
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_app_command_completion(self, interaction, command):
        self._record_command(interaction, command)

    async def _on_tree_error(self, interaction, error):
        self._record_command(interaction, error=error)
        if getattr(self, "_orig_tree_error", None) is not None:
            await self._orig_tree_error(interaction, error)

    # ------------------------------------------------------------- archive
    def _remember(self, row):
        mid = row["message_id"]
        self._pending[mid] = row
        self._recent[mid] = row
        while len(self._recent) > RECENT_CAP:
            self._recent.popitem(last=False)

    def _flush(self):
        if not self._pending:
            return
        items = list(self._pending.values())
        self._pending.clear()
        try:
            with self._conn() as c:
                c.executemany(
                    """INSERT OR IGNORE INTO messages
                       (message_id,guild_id,channel_id,author_id,author_name,bot,webhook,
                        created_ts,content,reply_to,attachments,stickers,poll,forward,
                        deleted_ts,deleted_by,deleted_by_name,delete_kind)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    [(r["message_id"], r["guild_id"], r["channel_id"], r["author_id"],
                      r["author_name"], r["bot"], r["webhook"], r["created_ts"],
                      r["content"], r["reply_to"], r["attachments"], r["stickers"],
                      r.get("poll"), r.get("forward"),
                      r.get("deleted_ts"), r.get("deleted_by"), r.get("deleted_by_name"),
                      r.get("delete_kind")) for r in items])
                # Same transaction as the archive rows they point at.
                mention_index.write_mentions(c, items, self._recent)
        except Exception:
            for r in items:  # retry on next flush
                self._pending.setdefault(r["message_id"], r)

    @tasks.loop(seconds=FLUSH_SECONDS)
    async def flusher(self):
        self._flush()

    @flusher.before_loop
    async def _before_flush(self):
        await self.bot.wait_until_ready()

    def _row_from_db(self, message_id):
        self._flush()
        with self._conn() as c:
            r = c.execute("SELECT * FROM messages WHERE message_id=?", (str(message_id),)).fetchone()
        return dict(r) if r else None

    def _get_row(self, message_id):
        return self._recent.get(str(message_id)) or self._row_from_db(message_id)

    def _mark_deleted(self, message_id, kind, by_id=None, by_name=None):
        mid = str(message_id)
        now = time.time()
        row = self._recent.get(mid) or self._pending.get(mid)
        if row is not None:
            row.update(deleted_ts=now, delete_kind=kind,
                       deleted_by=str(by_id) if by_id else None, deleted_by_name=by_name)
        with self._conn() as c:  # no-op if the row is still unflushed; flush writes the dict
            c.execute("UPDATE messages SET deleted_ts=?, delete_kind=?, deleted_by=?, deleted_by_name=? "
                      "WHERE message_id=?",
                      (now, kind, str(by_id) if by_id else None, by_name, mid))

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # EVERY guild is archived (Paul, 2026-09-10: "it defaults to on"). The
        # msglog_enabled switch only decides whether log embeds get POSTED —
        # 13 servers had sat on the old opt-in default with nothing recorded.
        if message.guild is None:
            return
        # Every msglog guild is remembered — for the recent window at least. The
        # sweeper, not this path, decides how long the row lives (tier 0: hours).
        atts = [{"filename": a.filename, "url": a.url, "size": a.size,
                 "content_type": a.content_type} for a in message.attachments]
        fwd = forward_meta(message)
        self._remember({
            "message_id": str(message.id), "guild_id": str(message.guild.id),
            "channel_id": str(message.channel.id),
            "author_id": str(message.author.id), "author_name": str(message.author),
            "bot": 1 if message.author.bot else 0,
            "webhook": 1 if message.webhook_id else 0,
            "created_ts": message.created_at.timestamp(),
            "content": archive_text(message),
            "reply_to": str(message.reference.message_id)
            if message.reference and message.reference.message_id else None,
            "attachments": json.dumps(atts) if atts else None,
            "stickers": json.dumps(sticker_meta(message.stickers)) if message.stickers else None,
            "poll": json.dumps(poll_meta(message.poll)) if message.poll else None,
            "forward": json.dumps(fwd) if fwd else None,
        })
        if atts or message.stickers:
            await self._cache_media(message)

    async def _cache_media(self, message):
        # Every tier caches files now — the recent window is what makes "deleted
        # image re-posted" work for a server that just added the bot. What
        # differs per tier is the per-guild ceiling and how soon it's swept.
        gid = message.guild.id
        cfg = get_config(gid)
        if not cfg.get("msglog_media"):
            return
        cap = int(cfg.get("msglog_media_max_mb", 25)) * 1024 * 1024
        guild_cap = guild_media_cap_bytes(gid)
        ddir = self._media_dir(gid, create=True)

        def room_for(size):
            # Per-guild ceiling (tier 0/1). Newest-wins would let an attacker
            # churn a mod's evidence out; oldest-wins means a full cache just
            # stops taking files until the sweeper frees space. Either way the
            # delete embed says "not stored" rather than pretending.
            if guild_cap is None:
                return True
            return self._guild_media_bytes(gid) + size <= guild_cap

        for i, att in enumerate(message.attachments):
            if att.size > cap or not room_for(att.size):
                continue
            path = os.path.join(ddir, f"{message.id}_{i}_{safe_filename(att.filename)}")
            try:
                await att.save(path)
            except Exception:
                continue  # CDN hiccup — the attachment URL metadata is still archived
            self._note_media_bytes(gid, att.size)
            await asyncio.to_thread(
                self._index_media_file, path, message.id, gid, message.channel.id,
                message.author.id, att.filename, att.content_type, "attachment", att.size)
            # burst guard: the 12h pruner can't outrun a deliberate fill run, so
            # re-check the whole-cache cap every ~512MB of fresh writes
            self._bytes_since_cap_check += att.size
            if self._bytes_since_cap_check >= 512 * 1024 * 1024:
                self._bytes_since_cap_check = 0
                self._enforce_media_cap()
        # stickers too: a sticker message has no content and no attachments, so
        # without this the delete log would come out EMPTY (they're tiny, ≤512KB)
        for i, s in enumerate(message.stickers):
            ext = getattr(s.format, "file_extension", "png")
            if ext == "json":
                continue  # Lottie — no image file to re-post
            if not room_for(512 * 1024):
                continue
            path = os.path.join(ddir, f"{message.id}_s{i}_{safe_filename(s.name)}.{ext}")
            try:
                data = await s.read()
                with open(path, "wb") as f:
                    f.write(data)
                self._note_media_bytes(gid, len(data))
                await asyncio.to_thread(
                    self._index_media_file, path, message.id, gid, message.channel.id,
                    message.author.id, f"{s.name}.{ext}", f"image/{ext}", "sticker", len(data))
            except Exception:
                pass  # the archived sticker url is still a recovery path

    def _cached_media(self, message_id, guild_id=None):
        paths = glob.glob(os.path.join(MEDIA_DIR, f"{message_id}_*"))  # legacy flat layout
        if guild_id is not None:
            paths += glob.glob(os.path.join(self._media_dir(guild_id), f"{message_id}_*"))
        else:
            paths += glob.glob(os.path.join(MEDIA_DIR, "*", f"{message_id}_*"))
        return sorted(paths)

    def _all_media_entries(self):
        """(path, mtime, size) for every cached file, flat layout + per-guild dirs."""
        out = []
        try:
            for e in os.scandir(MEDIA_DIR):
                if e.is_file():
                    st = e.stat()
                    out.append((e.path, st.st_mtime, st.st_size))
                elif e.is_dir():
                    try:
                        for f in os.scandir(e.path):
                            if f.is_file():
                                st = f.stat()
                                out.append((f.path, st.st_mtime, st.st_size))
                    except OSError:
                        pass
        except OSError:
            pass
        return out

    # ------------------------------------------------------------- audit attribution
    @staticmethod
    def _entry_dict(e, bulk=False):
        extra_ch = getattr(getattr(e, "extra", None), "channel", None)
        return {"id": e.id,
                "user_id": e.user.id if e.user else None,
                "user_name": str(e.user) if e.user else "?",
                "target_id": None if bulk else getattr(e.target, "id", None),
                "channel_id": getattr(e.target, "id", None) if bulk
                else getattr(extra_ch, "id", None),
                "count": int(getattr(getattr(e, "extra", None), "count", 1) or 1),
                "reason": getattr(e, "reason", None),
                "created_ts": e.created_at.timestamp()}

    async def _fetch_entries(self, guild, action, bulk=False, limit=12):
        out = []
        try:
            async for e in guild.audit_logs(limit=limit, action=action):
                out.append(self._entry_dict(e, bulk=bulk))
        except discord.Forbidden:
            pass
        return out

    async def _prime_audit(self, guild):
        """Baseline the aggregation counts once per guild so a count bump on a
        pre-existing entry is attributable from the first deletion we see."""
        if guild.id in self._primed:
            return
        self._primed.add(guild.id)
        async with self._audit_lock:
            for action, bulk in ((discord.AuditLogAction.message_delete, False),
                                 (discord.AuditLogAction.message_bulk_delete, True)):
                for en in await self._fetch_entries(guild, action, bulk=bulk, limit=25):
                    self._audit_cache[en["id"]] = en["count"]

    async def _attribute(self, guild, channel_id, author_id, bulk=False):
        # No lazy priming here — see cog_load. An unprimed guild still works:
        # fresh entries attribute via the fresh_window path.
        await asyncio.sleep(AUDIT_WAIT)
        action = discord.AuditLogAction.message_bulk_delete if bulk \
            else discord.AuditLogAction.message_delete
        async with self._audit_lock:
            entries = await self._fetch_entries(guild, action, bulk=bulk)
            return match_delete_entry(entries, self._audit_cache, channel_id,
                                      None if bulk else author_id, time.time())

    # ------------------------------------------------------------- logging
    # Optional per-event destinations — every event class the log produces can be
    # routed to its own channel (the Dyno / carl-bot style split). Each falls back
    # to the one msglog channel, so a single-channel setup is unchanged and nothing
    # here can ever route into the security log by default.
    KIND_KEYS = {
        "members":      "msglog_members_channel_id",       # joins, leaves, kicks, bans, unbans
        "users":        "msglog_users_channel_id",         # username / nickname / avatar changes
        "member_roles": "msglog_member_roles_channel_id",  # roles added to / removed from a member
        "voice":        "msglog_voice_channel_id",         # voice join / leave / move, server mute / deafen
        "channels":     "msglog_channels_channel_id",      # channel create / delete / edit / overwrites
        "roles":        "msglog_roles_channel_id",         # role create / delete / edit
        "expressions":  "msglog_expressions_channel_id",   # emoji + sticker create / delete
        "automod":      "msglog_automod_channel_id",       # AutoMod blocks + rule changes
        "reactions":    "msglog_reactions_channel_id",     # reactions removed / cleared
        "invites":      "msglog_invites_channel_id",       # invites created / deleted
        "webhooks":     "msglog_webhooks_channel_id",      # webhooks created / edited / deleted
        "mod":          "mod_log_channel_id",              # timeouts — beside the moderation cog's own actions
    }

    def _log_channel(self, guild, cfg, kind="messages"):
        key = self.KIND_KEYS.get(kind)
        cid = ((cfg.get(key) if key else None) or cfg.get("msglog_channel_id")
               or cfg.get("modlog_channel_id"))
        if not cid:
            return None
        ch = guild.get_channel(int(cid))
        if ch is None:
            # Configured but gone (deleted, or hidden from the bot). Recorded so
            # /check-perms can say so — before this, the log just stopped.
            perm_failures.note(guild, cid, f"find the {kind} log channel")
        return ch

    async def _post(self, log_ch, what, **kw):
        """Every log embed goes out through here. A channel the bot can't post
        into used to be a 16-line traceback per event (~50/day) and nothing
        the admin could see; now it's one journal line, a ledger row that
        /check-perms reads, and a once-a-day DM to the alert contact saying
        which permission is missing where."""
        try:
            msg = await log_ch.send(**kw)
        except discord.Forbidden as e:
            await perm_failures.report(self.bot, log_ch.guild, log_ch, what, e)
            return None
        except discord.HTTPException as e:
            if e.code == 10003:                         # Unknown Channel
                await perm_failures.report(self.bot, log_ch.guild, log_ch, what, e)
            else:
                perm_failures.log.warning("guild %s: couldn't %s in #%s: %s",
                                          log_ch.guild.id, what, log_ch.name, e)
            return None
        perm_failures.ok(log_ch.guild.id, log_ch.id, what)
        return msg

    def _post_channel(self, guild, cfg, kind="messages"):
        """Where to POST an embed, or None. The msglog switch (and each kind's
        own switch, checked by the caller) decides only what gets posted —
        every ledger row is written regardless, in every guild (Paul 9/24:
        "all logs should be in every server")."""
        if not cfg.get("msglog_enabled", 1):
            return None
        return self._log_channel(guild, cfg, kind)

    def _media_channel(self, guild, cfg):
        """Separate destination for deleted-media re-posts (age-restricted staff
        channel). None = media stays attached to the log embeds as before."""
        cid = cfg.get("msglog_media_channel_id")
        return guild.get_channel(int(cid)) if cid else None

    def _skip_logging(self, cfg, channel_id, log_ch):
        if log_ch is not None and int(channel_id) == log_ch.id:
            return True  # never log the log channel — feedback loop
        for key in self.KIND_KEYS.values():
            v = cfg.get(key)
            if v and int(channel_id) == int(v):
                return True  # ...nor any of the split log channels
        mcid = cfg.get("msglog_media_channel_id")
        if mcid and int(channel_id) == int(mcid):
            return True  # ...nor the media channel
        return str(channel_id) in [str(x) for x in cfg.get("msglog_ignore_channels") or []]

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.guild_id is None:
            return   # bookkeeping runs for every guild; posting is gated below
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        row = self._get_row(payload.message_id)
        if row is None and payload.cached_message is not None:
            m = payload.cached_message
            fwd = forward_meta(m)
            row = {"message_id": str(m.id), "guild_id": str(payload.guild_id),
                   "channel_id": str(payload.channel_id),
                   "author_id": str(m.author.id), "author_name": str(m.author),
                   "bot": 1 if m.author.bot else 0, "webhook": 1 if m.webhook_id else 0,
                   "created_ts": m.created_at.timestamp(), "content": archive_text(m),
                   "reply_to": str(m.reference.message_id)
                   if m.reference and m.reference.message_id else None,
                   # Names/sizes only — nothing is fetched or written to disk.
                   # Without this a non-archiving guild's delete embed showed no
                   # sign an attachment was ever there, which reads as "there
                   # wasn't one" rather than "we didn't keep it".
                   "attachments": json.dumps(
                       [{"filename": a.filename, "url": a.url, "size": a.size,
                         "content_type": a.content_type} for a in m.attachments])
                   if m.attachments else None,
                   "stickers": json.dumps(sticker_meta(m.stickers)) if m.stickers else None,
                   "poll": json.dumps(poll_meta(m.poll)) if getattr(m, "poll", None) else None,
                   "forward": json.dumps(fwd) if fwd else None}

        author_id = int(row["author_id"]) if row else None
        why = bot_delete_reason(_bot_deletes, payload.message_id, time.time())
        if why is not None:
            # our own delete: there is no audit entry to wait for
            me = guild.me or self.bot.user
            hit = {"user_id": me.id, "user_name": str(me), "reason": why, "auto": True}
        else:
            hit = await self._attribute(guild, payload.channel_id, author_id)
        kind = "mod" if hit else ("self" if row else "unknown")
        self._mark_deleted(payload.message_id, kind,
                           by_id=hit and hit["user_id"], by_name=hit and _deleter_name(hit))

        cfg = get_config(payload.guild_id)
        log_ch = self._log_channel(guild, cfg)
        if not cfg.get("msglog_enabled") or not cfg.get("msglog_deletes") or log_ch is None:
            return
        # mass-self-delete tripwire BEFORE the per-channel ignore check — a
        # scrub is a scrub no matter which channel it happens in
        if kind == "self" and row and not row.get("bot"):
            if await self._track_selfdel(guild, row, payload.channel_id, cfg, log_ch):
                return  # active episode: individual embeds paused, summary comes later
        if self._skip_logging(cfg, payload.channel_id, log_ch):
            return

        # A message the author nukes within seconds is the strongest cheap
        # "they knew that was bad" signal there is, and the mass-scrub tripwire
        # can't see it — that needs 8 deletes in 5 minutes, and this is one.
        # bacon hair's slur (2026-07-11) lived 5.5s: archived, but nobody was
        # told, and it surfaced only in an unrelated investigation months later.
        fast = None
        if kind == "self" and row and not row.get("bot") and row.get("created_ts"):
            alive = time.time() - row["created_ts"]
            if 0 <= alive <= float(cfg.get("msglog_fastdel_secs", 20)):
                fast = alive

        if hit and hit.get("auto"):
            title, color = "🤖 Message removed automatically", COLOR_MOD_DELETE
        elif hit:
            title, color = "🛡️ Message deleted by moderator", COLOR_MOD_DELETE
        elif fast is not None:
            title, color = f"⚡ Deleted {fast:.0f}s after posting", COLOR_MOD_DELETE
        else:
            title, color = "🗑️ Message deleted", COLOR_SELF_DELETE
        embed = discord.Embed(title=title, color=color)
        if row:
            embed.add_field(name="Author",
                            value=f"<@{row['author_id']}> (`{row['author_id']}`)"
                                  + (" 🤖" if row.get("bot") else ""), inline=True)
            embed.add_field(name="Channel", value=f"<#{payload.channel_id}>", inline=True)
            embed.add_field(name="Sent", value=f"<t:{int(row['created_ts'])}:R>", inline=True)
            if row.get("content"):
                embed.add_field(name="Content", value=_trunc(row["content"]), inline=False)
                if MENTION_RE.search(row["content"]):
                    pinged = await self._mention_lines(guild, *extract_mentions(row["content"]))
                    embed.add_field(name="📣 Pinged", value=_trunc("\n".join(pinged)),
                                    inline=False)
            if row.get("reply_to"):  # reply ghost-ping: no mention markup, still pings
                ref = self._get_row(row["reply_to"])
                if ref:
                    embed.add_field(
                        name="↩️ Reply to",
                        value=f"**{ref['author_name']}** (`{ref['author_id']}`) "
                              f"— reply-pings the author unless suppressed",
                        inline=False)
            stickers = parse_stickers(row.get("stickers"))
            if stickers:  # sticker messages have no content — this WAS the "empty log" bug
                embed.add_field(
                    name="Sticker" if len(stickers) == 1 else "Stickers",
                    value=_trunc(", ".join(f"[{s['name']}]({s['url']})" if s["url"] else s["name"]
                                           for s in stickers), 1024),
                    inline=True)
            pm = parse_json_obj(row.get("poll"))
            if pm:  # polls are the other no-content message type (the "pole" case)
                embed.add_field(name="📊 Poll", value=_trunc(format_poll(pm), 1024),
                                inline=False)
            fw = parse_json_obj(row.get("forward"))
            if fw:
                embed.add_field(name="↪️ Forwarded message",
                                value=_trunc(format_forward(fw), 1024), inline=False)
        else:
            # No upsell here: this embed is read by another server's mods all day.
            # Pro is explained where an admin asks — /msglog pro, the dashboard.
            why = "predates tracking"   # text is never swept, so this is the only way
            embed.description = (f"Message `{payload.message_id}` in <#{payload.channel_id}> "
                                 f"— **content not recoverable** ({why}).")
        if hit:
            embed.add_field(name="Deleted by", value=_deleter_line(hit), inline=False)
        files, quarantined = [], []
        atts = json.loads(row["attachments"]) if row and row.get("attachments") else []
        cached = self._cached_media(payload.message_id, payload.guild_id)
        for path in cached:
            if not is_repostable(path, atts):
                quarantined.append(path)
                continue
            if len(files) >= 9:
                break
            try:
                if os.path.getsize(path) <= guild.filesize_limit:
                    files.append(discord.File(path, filename=media_display_name(path, atts)))
            except OSError:
                pass
        if quarantined:
            lines = []
            for p in quarantined[:5]:
                try:
                    lines.append(f"`{media_display_name(p, atts)}` · {os.path.getsize(p):,} B\n"
                                 f"sha256 `{file_sha256(p)}`")
                except OSError:
                    lines.append(f"`{media_display_name(p, atts)}` · unreadable")
            if len(quarantined) > 5:
                lines.append(f"… +{len(quarantined) - 5} more")
            embed.add_field(
                name=f"⚠️ Non-media file{'s' if len(quarantined) != 1 else ''} — NOT re-posted",
                value=_trunc("\n".join(lines) + "\nKept on disk (media_cache) for review.", 1024),
                inline=False)
        media_ch = self._media_channel(guild, cfg)
        route_media = bool(files) and media_ch is not None and media_ch.id != log_ch.id
        # Say plainly what we did NOT keep. A log that lists an attachment while
        # silently having no copy of it reads like evidence right up until the
        # moment somebody needs the file.
        cap_mb = cfg.get("msglog_media_max_mb", 25)
        missing = unstored_attachments(atts, cached, cap_mb)
        if missing:
            lines = []
            for name, why, size in missing[:5]:
                reason = f"over the {cap_mb} MB cache limit" if why == "too large" else "not archived"
                lines.append(f"`{name}` · {reason}" + (f" ({size:,} B)" if size else ""))
            if len(missing) > 5:
                lines.append(f"… +{len(missing) - 5} more")
            if not archives_media(guild.id):
                lines.append(f"*Files are kept for {RECENT_HOURS}h ({RECENT_MEDIA_MB} MB per server).*")
            embed.add_field(
                name=f"📭 Not stored — unrecoverable ({len(missing)})",
                value=_trunc("\n".join(lines), 1024), inline=False)
        if route_media:
            embed.add_field(name="🖼️ Deleted media",
                            value=f"re-posted in {media_ch.mention}", inline=False)
        elif files:
            embed.add_field(name="🖼️ Deleted media re-posted below", value="​", inline=False)
        embed.set_footer(text=f"Message ID {payload.message_id}")
        ping = None
        if fast is not None and cfg.get("msglog_fastdel_ping", 0):
            # OFF by default: the retitled embed already carries the signal, and
            # an @ on every fast delete is noise on a busy server. Turn it on
            # where the failure mode matters more than the interruptions.
            who = cfg.get("msglog_alert_ping", guild.owner_id)
            if who:
                ping = f"<@&{who}>" if str(who) in {str(r.id) for r in guild.roles} else f"<@{who}>"
        await self._post(log_ch, "post the message-delete log", 
            content=ping, embed=embed,
            files=discord.utils.MISSING if route_media else (files or discord.utils.MISSING),
            allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        if route_media:
            ref = discord.Embed(title="🖼️ Deleted media", color=color)
            ref.description = (f"From message `{payload.message_id}` in <#{payload.channel_id}>"
                               + (f", author <@{row['author_id']}>" if row else ""))
            ref.set_footer(text=f"Message ID {payload.message_id}")
            await media_ch.send(embed=ref, files=files,
                                allowed_mentions=discord.AllowedMentions.none())
        # For tenant guilds the re-post in Discord IS the evidence — the local
        # copy only existed for this moment, so drop it. Operator guilds keep
        # the bytes on disk until reviewed by hand (2026-09-10). Quarantined
        # (non-media) files stay for review everywhere.
        if files:
            keep_local = str(payload.guild_id) in ARCHIVE_GUILDS
            for f in files:
                fp = getattr(f, "fp", None)
                name = getattr(fp, "name", None)
                try:
                    f.close()
                except Exception:
                    pass
                if name and not keep_local:
                    self._remove_media_file(name, "reposted")

    # ---------------------------------------------------- mass self-delete tripwire
    def _alert_ping(self, guild, cfg):
        """Who to @ on a mass self-delete. msglog_alert_ping = role/user id,
        '0' to disable; default = the guild owner."""
        pid = cfg.get("msglog_alert_ping")
        if str(pid) == "0":
            return None
        if pid:
            return f"<@&{pid}>" if guild.get_role(int(pid)) else f"<@{pid}>"
        return f"<@{guild.owner_id}>"

    async def _track_selfdel(self, guild, row, channel_id, cfg, log_ch):
        """Count a self-delete; open an episode + fire the alert at threshold.
        Returns True while an episode is active (individual embeds paused)."""
        key = (guild.id, row["author_id"])
        st = self._selfdel.setdefault(key, {"times": [], "episode": None})
        now = time.time()
        st["times"], crossed = flood_update(st["times"], now)
        ep = st["episode"]
        if ep:
            ep["count"] += 1
            ep["last"] = now
            ep["channels"].add(str(channel_id))
            return True
        if not crossed:
            return False
        st["episode"] = {"count": len(st["times"]), "start": st["times"][0],
                         "last": now, "channels": {str(channel_id)}}
        member = guild.get_member(int(row["author_id"]))
        who = self._member_line(member) if member else \
            f"**{row.get('author_name') or '?'}** — <@{row['author_id']}> (`{row['author_id']}`)"
        embed = discord.Embed(
            title="🚨 Mass self-delete in progress", color=COLOR_BULK,
            description=f"{who}\nhas deleted **{len(st['times'])}** of their own messages "
                        f"in the last {int(SELFDEL_WINDOW / 60)} min — and counting. "
                        f"Self-deletes never hit the audit log, so only the archive sees this.")
        created = ((int(row["author_id"]) >> 22) + 1420070400000) / 1000
        embed.add_field(name="Account created", value=f"<t:{int(created)}:R>", inline=True)
        if member and member.joined_at:
            embed.add_field(name="Joined", value=f"<t:{int(member.joined_at.timestamp())}:R>",
                            inline=True)
        embed.add_field(
            name="What happens now",
            value="Per-message delete logs for this member are paused; a summary with a "
                  "full transcript posts when the run stops. The archive keeps everything.",
            inline=False)
        embed.set_footer(text=f"User ID {row['author_id']}")
        await self._post(log_ch, "post the self-delete alert", content=self._alert_ping(guild, cfg), embed=embed,
                          allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        asyncio.create_task(self._selfdel_summary(guild, row["author_id"], key))
        return True

    async def _selfdel_summary(self, guild, author_id, key):
        """Wait for the deletion run to go quiet, then post one summary embed
        with a transcript of everything that was wiped in the episode."""
        while True:
            await asyncio.sleep(15)
            st = self._selfdel.get(key)
            ep = st and st["episode"]
            if ep is None:
                return
            if time.time() - ep["last"] >= SELFDEL_QUIET:
                break
        st["episode"] = None
        st["times"] = []
        self._flush()
        with self._conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM messages WHERE guild_id=? AND author_id=? AND delete_kind='self' "
                "AND deleted_ts BETWEEN ? AND ? ORDER BY created_ts",
                (str(guild.id), str(author_id),
                 ep["start"] - SELFDEL_WINDOW, ep["last"] + 1))]
            lifetime = c.execute(
                "SELECT COUNT(*) FROM messages WHERE guild_id=? AND author_id=? "
                "AND deleted_ts IS NOT NULL", (str(guild.id), str(author_id))).fetchone()[0]
            total = c.execute(
                "SELECT COUNT(*) FROM messages WHERE guild_id=? AND author_id=?",
                (str(guild.id), str(author_id))).fetchone()[0]
        cfg = get_config(guild.id)
        log_ch = self._log_channel(guild, cfg)
        if log_ch is None:
            return
        member = guild.get_member(int(author_id))
        who = self._member_line(member) if member else f"<@{author_id}> (`{author_id}`)"
        embed = discord.Embed(
            title=f"🧨 Mass self-delete — {ep['count']} messages", color=COLOR_BULK,
            description=f"{who}\nRun lasted {max(1, int((ep['last'] - ep['start']) / 60))} min "
                        f"across {len(ep['channels'])} channel(s): "
                        + " ".join(f"<#{c}>" for c in sorted(ep["channels"])))
        embed.add_field(
            name="Lifetime",
            value=f"{lifetime} of {total} archived messages now deleted "
                  f"({lifetime / total:.0%})" if total else "—", inline=False)
        if not member:
            embed.add_field(name="⚠️", value="No longer in the server", inline=True)
        embed.set_footer(text=f"User ID {author_id} · transcript of the wiped messages attached")
        files = discord.utils.MISSING
        if rows:
            buf = io.BytesIO(build_transcript(rows, guild.name).encode("utf-8"))
            files = [discord.File(buf, filename=f"self_delete_{author_id}.txt")]
        await self._post(log_ch, "post the self-delete summary", embed=embed, files=files,
                          allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if payload.guild_id is None:
            return   # bookkeeping runs for every guild; posting is gated below
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        ids = [str(i) for i in payload.message_ids]
        self._flush()
        rows = []
        with self._conn() as c:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                q = ",".join("?" * len(chunk))
                rows += [dict(r) for r in
                         c.execute(f"SELECT * FROM messages WHERE message_id IN ({q})", chunk)]
        hit = await self._attribute(guild, payload.channel_id, None, bulk=True)
        if hit and hit["user_id"] == self.bot.user.id:
            inv = purge_invoker(_bot_purges, payload.channel_id, time.time())
            if inv:  # credit the mod who ran /prune-messages, not the executor
                hit = dict(hit, user_id=inv[0],
                           user_name=f"{inv[1]} — via /prune-messages",
                           reason="/prune-messages (executed by the bot)")
        for mid in ids:
            self._mark_deleted(mid, "bulk",
                               by_id=hit and hit["user_id"], by_name=hit and _deleter_name(hit))

        cfg = get_config(payload.guild_id)
        log_ch = self._log_channel(guild, cfg)
        if not cfg.get("msglog_enabled") or not cfg.get("msglog_bulk") or log_ch is None \
                or self._skip_logging(cfg, payload.channel_id, log_ch):
            return
        embed = discord.Embed(
            title=f"🧹 Bulk delete — {len(ids)} messages", color=COLOR_BULK,
            description=f"In <#{payload.channel_id}> · **{len(rows)}** recovered from the archive"
                        + (f", {len(ids) - len(rows)} predate tracking" if len(rows) < len(ids) else ""))
        if hit:
            embed.add_field(name="Deleted by", value=_deleter_line(hit), inline=False)
        else:
            embed.add_field(name="Deleted by",
                            value="unattributed — possibly a ban's delete-days cascade", inline=False)
        media = [p for mid in ids for p in self._cached_media(mid, payload.guild_id)]
        if media:
            keep = (f"until the {RECENT_HOURS}h window sweeps them"
                    if retention_tier(payload.guild_id) == "recent" else "on disk")
            embed.add_field(name="Media", value=f"{len(media)} cached file(s) preserved {keep}",
                            inline=False)
        embed.set_footer(text=f"Channel ID {payload.channel_id}")
        files = discord.utils.MISSING
        if rows:
            buf = io.BytesIO(build_transcript(rows, guild.name).encode("utf-8"))
            files = [discord.File(buf, filename=f"bulk_delete_{payload.channel_id}.txt")]
        await self._post(log_ch, "post the bulk-delete log", embed=embed, files=files,
                          allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        if payload.guild_id is None:
            return   # bookkeeping runs for every guild; posting is gated below
        guild = self.bot.get_guild(payload.guild_id)
        data = payload.data or {}
        if guild is None or "content" not in data:
            return  # partial update with no content — nothing to compare
        # Discord now sends the FULL message object on every MESSAGE_UPDATE, so
        # "content is present" no longer means "content changed". The reliable
        # tell is edited_timestamp: null on embed-unfurl / pin / component /
        # flag updates, set on a real user edit. Without this, a guild with no
        # stored copy of the message (old is None below) logged every GIF link's
        # unfurl as "Message edited — Before: not in archive" (xottic, 8/23).
        if not data.get("edited_timestamp"):
            return
        new = data.get("content") or ""
        row = self._get_row(payload.message_id)
        old = row["content"] if row else None
        if old is not None and old == new:
            return  # content unchanged (unfurl adds an embed, fires MESSAGE_UPDATE)
        edited_ts = time.time()
        row_in_mem = self._recent.get(str(payload.message_id))
        if row_in_mem is not None:
            row_in_mem["content"] = new
        # An edit row is message content like any other: it lives under the same
        # guild window as the message (the sweeper prunes edits by guild + ts),
        # so every tier records it — a free guild's second edit must show the
        # real "Before", not the original text.
        with self._conn() as c:
            c.execute("UPDATE messages SET content=? WHERE message_id=?",
                      (new, str(payload.message_id)))
            c.execute("INSERT INTO edits(message_id,guild_id,edited_ts,old_content,new_content) "
                      "VALUES (?,?,?,?,?)",
                      (str(payload.message_id), str(payload.guild_id), edited_ts, old, new))

        cfg = get_config(payload.guild_id)
        log_ch = self._log_channel(guild, cfg)
        if not cfg.get("msglog_enabled") or not cfg.get("msglog_edits") or log_ch is None \
                or self._skip_logging(cfg, payload.channel_id, log_ch):
            return
        author = data.get("author") or {}
        if (author.get("bot") or data.get("webhook_id")) and not cfg.get("msglog_log_bots"):
            return
        embed = discord.Embed(title="✏️ Message edited", color=COLOR_EDIT)
        aid = author.get("id") or (row and row["author_id"])
        if aid:
            embed.add_field(name="Author", value=f"<@{aid}> (`{aid}`)", inline=True)
        embed.add_field(name="Channel", value=f"<#{payload.channel_id}>", inline=True)
        embed.add_field(
            name="Jump",
            value=f"[to message](https://discord.com/channels/"
                  f"{payload.guild_id}/{payload.channel_id}/{payload.message_id})", inline=True)
        embed.add_field(name="Before",
                        value=_trunc(old) if old is not None else "*not in archive*", inline=False)
        embed.add_field(name="After", value=_trunc(new) or "*empty*", inline=False)
        if old:  # edit-away ghost ping: mention gone from the new content
            gu, gr, ge, gh = mentions_removed(old, new)
            if gu or gr or ge or gh:
                gone = await self._mention_lines(guild, gu, gr, ge, gh)
                embed.add_field(name="📣 Pings edited out",
                                value=_trunc("\n".join(gone)), inline=False)
        embed.set_footer(text=f"Message ID {payload.message_id}")
        await self._post(log_ch, "post the message-edit log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------- retention sweep
    def _guild_windows(self, guild_id, now):
        """(text_cutoff, media_cutoff) for one guild — None = never swept.
        text_cutoff is ALWAYS None: text is never aged out (see the header)."""
        gid = str(guild_id)
        if gid in ARCHIVE_GUILDS:
            # Operator guilds: files are kept until Paul reviews and wipes by
            # hand (2026-09-10) — no age sweep, no cap eviction, no post-repost
            # cleanup. MSGLOG_MEDIA_DAYS is retired for them.
            return None, None
        # Lapsed Pro keeps its files for PRO_GRACE_DAYS so a late renewal
        # doesn't lose them; after that they are swept down to the free window.
        if consent_ok(gid) and pro_active(gid, now, grace_days=PRO_GRACE_DAYS):
            return None, now - PRO_MEDIA_DAYS * 86400
        return None, now - RECENT_HOURS * 3600

    def _sweep_rows(self, now):
        """Blocking. Text rows are never aged out — messages, edits, mentions,
        guild_events, command_log and identity_events all stay until the guild
        is purged on request (`/msglog forget`, or an operator `_purge_guild`);
        the bot leaving a guild does not purge.
        Kept as the sweeper's hook so the tier logic has one place to live;
        returns {} because nothing is swept by time. (Until 2026-09-10 this
        deleted free-tier text after 24h — Dismiss's #general wipe showed that
        to be an audit gap, and disk growth was weighed and accepted.)"""
        return {}

    def _sweep_files(self, now):
        """Blocking: age out cached files per guild window, then the global cap."""
        removed = 0
        # Age by the index's cached_ts, not the inode mtime: deduped files are
        # hardlinks and share one mtime, which could be years old.
        with self._conn() as c:
            cached_at = {r[0]: r[1] for r in c.execute(
                "SELECT path, cached_ts FROM media_index WHERE swept_ts IS NULL")}
        for path, mtime, _ in self._all_media_entries():
            parent = os.path.basename(os.path.dirname(path))
            if parent.isdigit() and parent not in ARCHIVE_GUILDS:
                _, media_cutoff = self._guild_windows(parent, now)
            else:
                media_cutoff = None   # operator guilds + the old flat layout: kept until reviewed
            age_ts = cached_at.get(path, mtime)
            if media_cutoff is not None and age_ts < media_cutoff:
                if self._remove_media_file(path, "window"):
                    removed += 1
        self._guild_bytes.clear()  # recomputed lazily from disk after a sweep
        return removed

    @tasks.loop(minutes=SWEEP_MINUTES)
    async def retention_sweeper(self):
        now = time.time()
        self._flush()
        if not getattr(self, "_media_indexed", False):
            # One-shot: files cached before media_index existed get hashed.
            try:
                added = await asyncio.to_thread(self._index_existing_media)
                if added:
                    print(f"[mod_log] media_index: recorded {added} pre-existing cached file(s)")
                linked = await asyncio.to_thread(self._dedupe_existing)
                if linked:
                    print(f"[mod_log] media_index: deduped {linked} file(s) into hardlinks")
            except Exception as e:
                print(f"[mod_log] media_index backfill failed: {e!r}")
            self._media_indexed = True
        try:
            swept = await asyncio.to_thread(self._sweep_rows, now)
            removed = await asyncio.to_thread(self._sweep_files, now)
        except Exception as e:  # a failed sweep must never kill the loop
            print(f"[mod_log] retention sweep failed: {e!r}")
            return
        await asyncio.to_thread(self._enforce_media_cap)
        if swept or removed:
            print(f"[mod_log] retention sweep: rows {sum(swept.values())} across "
                  f"{len(swept)} guild(s), files {removed}")

    def _enforce_media_cap(self):
        """Hard whole-cache size cap, oldest evicted first. Age retention alone
        leaves a disk-fill DoS open (a Nitro account can post ~250MB/message);
        this turns the worst case into 'attacker evicts old memes'."""
        # The cap is the OPERATOR's disk budget and comes from their environment
        # only. Reading it from guild config (even an allowlisted guild's) let a
        # granted server raise a shared global limit from its own settings page.
        cap_gb = MEDIA_CAP_GB
        entries = self._all_media_entries()
        # Operator files (per-guild dirs on the allowlist + the legacy flat
        # layout) are never evicted — only reviewed by hand. The cap is enforced
        # against everyone else's files; if the operator's own files alone
        # exceed it, say so loudly and leave them alone.
        def _protected(path):
            parent = os.path.basename(os.path.dirname(path))
            return (not parent.isdigit()) or parent in ARCHIVE_GUILDS
        protected_bytes = self._unique_bytes([e for e in entries if _protected(e[0])])
        budget = max(0, cap_gb * 1024 ** 3 - protected_bytes)
        evict = files_to_evict([e for e in entries if not _protected(e[0])], budget)
        for path in evict:
            self._remove_media_file(path, "cap")
        if evict:
            print(f"[mod_log] media cache over {cap_gb}GB cap — evicted {len(evict)} oldest file(s)")
        if protected_bytes > cap_gb * 1024 ** 3:
            print(f"[mod_log] WARNING: operator media alone is {protected_bytes / 1024 ** 3:.1f}GB, "
                  f"over the {cap_gb}GB cap — nothing evicted; review media_cache by hand")

    @retention_sweeper.before_loop
    async def _before_sweep(self):
        await self.bot.wait_until_ready()

    # ------------------------------------------------------------- member lifecycle
    # Joins (with the invite used, read from the invites cog's attribution DB),
    # leaves, and kick/ban/unban with WHO + reason. Kick/ban executors come from
    # AUDIT_LOG_ENTRY_CREATE (real-time, carries the reason); on_member_remove
    # waits briefly for that record so a kick is never mislogged as a leave.

    def _members_log_channel(self, guild):
        if not is_enabled(guild.id, "msglog"):
            return None, None
        cfg = get_config(guild.id)
        if not cfg.get("msglog_members", 1):
            return None, None
        return self._log_channel(guild, cfg, "members"), cfg

    def _join_invite_line(self, uid, guild_id):
        """Latest invite attribution the invites cog recorded for this join."""
        try:
            c = sqlite3.connect(INVITES_DB, timeout=5)
            c.row_factory = sqlite3.Row
            r = c.execute("SELECT * FROM invite_attributions WHERE uid=? AND guild_id=? "
                          "ORDER BY joined_at DESC LIMIT 1", (str(uid), str(guild_id))).fetchone()
            c.close()
        except sqlite3.Error:
            return None
        if not r or time.time() - (r["joined_at"] or 0) > 300:
            return None  # stale row from a previous join — not this one
        if r["kind"] == "vanity":
            return "vanity URL"
        if r["kind"] == "discovery":
            return "Server Discovery / untracked"
        if r["code"]:
            line = f"`discord.gg/{r['code']}`"
            if r["inviter_id"]:
                line += f" from <@{r['inviter_id']}>"
            if r["label"] and r["kind"] in ("public", "tracked"):
                line += f" · “{r['label']}”"
            return line
        return None

    @staticmethod
    def _mod_line(rec):
        who = f"<@{rec['by_id']}>" if rec.get("by_id") else "?"
        if rec.get("by_name"):
            who += f" ({rec['by_name']})"
        return who

    @staticmethod
    def _member_line(member):
        # plain-text name first — mentions of users no longer in the server
        # render as @unknown-user, and the log must say WHO it was regardless
        return (f"**{member}** — {member.mention} (`{member.id}`)"
                + (" 🤖" if member.bot else ""))

    async def _mention_lines(self, guild, users, roles, everyone, here,
                             max_users=15, max_fetch=5):
        """Resolve mention ids to plain-text names for a ping field (same
        @unknown-user rationale as _member_line). fetch_user is capped so a
        paste full of dead ids can't turn one delete into an API storm."""
        lines, fetched = [], 0
        for uid in users[:max_users]:
            u = guild.get_member(int(uid)) or self.bot.get_user(int(uid))
            if u is None and fetched < max_fetch:
                fetched += 1
                try:
                    u = await self.bot.fetch_user(int(uid))
                except discord.HTTPException:
                    u = None
            lines.append(f"**{u}** (`{uid}`)" if u else f"unknown user (`{uid}`)")
        if len(users) > max_users:
            lines.append(f"…and {len(users) - max_users} more users")
        for rid in roles:
            r = guild.get_role(int(rid))
            lines.append(f"role **{r.name}** (`{rid}`)" if r else f"unknown role (`{rid}`)")
        if everyone:
            lines.append("**@everyone**")
        if here:
            lines.append("**@here**")
        return lines

    async def _user_line(self, target, target_id):
        """Same, from an audit-log target that may be a bare Object (ID only)."""
        name = str(target) if isinstance(target, (discord.User, discord.Member)) else None
        if name is None:
            try:
                name = str(await self.bot.fetch_user(target_id))
            except discord.HTTPException:
                pass
        return (f"**{name}** — " if name else "") + f"<@{target_id}> (`{target_id}`)"

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        guild = member.guild
        # Ledger first, unconditionally: the name↔uid pair at join time is the
        # single most valuable row we can hold on an account that later deletes.
        self._record_identity(guild.id, member, "join",
                              after=member.global_name or member.name)
        try:  # baseline the avatar at join so a later change has a "before"
            if member.avatar is not None:
                await self._store_avatar(member, member.avatar)
        except Exception:
            pass
        log_ch, _ = self._members_log_channel(guild)
        if log_ch is None:
            return
        await asyncio.sleep(3.0)  # let the invites cog attribute the join first
        embed = discord.Embed(
            title="📥 Member joined", color=COLOR_JOIN,
            description=self._member_line(member))
        age_days = (time.time() - member.created_at.timestamp()) / 86400
        flag = " · ⚠️ **new account**" if age_days < 7 else ""
        embed.add_field(name="Account created",
                        value=f"<t:{int(member.created_at.timestamp())}:R>{flag}", inline=True)
        embed.add_field(name="Members", value=f"{guild.member_count:,}", inline=True)
        inv = None if member.bot else self._join_invite_line(member.id, guild.id)
        if inv:
            embed.add_field(name="Invite used", value=inv, inline=False)
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text=f"User ID {member.id}")
        await self._post(log_ch, "post the join log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry):
        guild = entry.guild
        if guild is None:
            return
        A = discord.AuditLogAction
        if entry.action is A.member_role_update:
            self._note_role_change(entry)
            return
        automod_actions = tuple(
            getattr(A, n) for n in ("automod_rule_create", "automod_rule_update",
                                    "automod_rule_delete") if hasattr(A, n))
        if automod_actions and entry.action in automod_actions:
            # Disabling the slur filter is a silent, high-impact change: the
            # protection just stops existing and nothing else says so.
            await self._log_automod_rule_event(entry)
            return
        if entry.action is A.member_update:
            # nickname edits AND timeouts both land here; on_member_update reads
            # this cache to name the actor
            self._note_member_update(entry)
            return
        if entry.action in (A.role_create, A.role_delete, A.role_update):
            await self._log_guild_role_event(entry)
            return
        if entry.action in (A.channel_create, A.channel_delete, A.channel_update,
                            A.overwrite_create, A.overwrite_update, A.overwrite_delete):
            if entry.action is A.channel_update and (
                    hasattr(entry.changes.before, "position")
                    or hasattr(entry.changes.after, "position")):
                # a drag: the gateway channel updates carry no actor, this does
                self._chan_move_actor[guild.id] = {
                    "by_id": entry.user_id,
                    "by_name": str(entry.user) if entry.user else None, "ts": time.time()}
            await self._log_channel_event(entry)
            return
        if entry.action in tuple(getattr(A, n) for n in (
                "invite_create", "invite_delete") if hasattr(A, n)):
            await self._log_invite_event(entry)
            return
        if entry.action in tuple(getattr(A, n) for n in (
                "webhook_create", "webhook_update", "webhook_delete") if hasattr(A, n)):
            await self._log_webhook_event(entry)
            return
        if entry.action in (A.emoji_create, A.emoji_delete, A.emoji_update,
                            A.sticker_create, A.sticker_delete, A.sticker_update):
            await self._log_expression_event(entry)
            return
        if entry.action not in (A.kick, A.ban, A.unban):
            return
        target_id = getattr(entry.target, "id", None)
        if target_id is None:
            return
        now = time.time()
        # lazy prune so the map can't grow unbounded
        self._removals = {k: v for k, v in self._removals.items() if now - v["ts"] < 300}
        rec = {"action": entry.action, "by_id": entry.user_id,
               "by_name": str(entry.user) if entry.user else None,
               "reason": entry.reason, "ts": now}
        if entry.action in (A.kick, A.ban):
            self._removals[target_id] = rec
        if entry.action is A.kick:
            return  # embed posted by on_member_remove — it still has roles/join date
        banned = entry.action is A.ban
        self._record_identity(guild.id, entry.target or target_id,
                              "ban" if banned else "unban",
                              by_uid=rec["by_id"], by_name=rec["by_name"],
                              reason=rec["reason"])
        log_ch, _ = self._members_log_channel(guild)
        if log_ch is None:
            return
        embed = discord.Embed(
            title="🔨 Member banned" if banned else "♻️ Member unbanned",
            color=COLOR_BAN if banned else COLOR_JOIN,
            description=await self._user_line(entry.target, target_id))
        embed.add_field(name="By", value=self._mod_line(rec), inline=True)
        embed.add_field(name="Reason", value=_trunc(rec["reason"] or "No reason provided"), inline=False)
        embed.set_footer(text=f"User ID {target_id}")
        await self._post(log_ch, "post the kick/ban log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _log_automod_rule_event(self, entry):
        """AutoMod rule created / edited / deleted, with the diff."""
        guild = entry.guild
        cfg = get_config(guild.id)
        # embed only if the kind is on and routed; the ledger row is written regardless
        log_ch = self._post_channel(guild, cfg, "automod") if cfg.get("msglog_automod", 1) else None
        A = discord.AuditLogAction
        if entry.action == getattr(A, "automod_rule_create", None):
            title, color = "🆕 AutoMod rule created", COLOR_JOIN
        elif entry.action == getattr(A, "automod_rule_delete", None):
            title, color = "🗑️ AutoMod rule deleted", COLOR_MOD_DELETE
        else:
            title, color = "⚙️ AutoMod rule changed", COLOR_ROLE
        name = getattr(entry.target, "name", None) or str(getattr(entry.target, "id", "?"))
        lines = [f"**{_plain(name)}**"]
        for change in (entry.changes or []):
            key = getattr(change, "key", "?")
            b, a = getattr(change, "before", None), getattr(change, "after", None)
            if key == "enabled":
                lines.append(f"• **enabled**: {b} → {a}"
                             + ("  ⚠️ **protection turned OFF**" if a is False else ""))
            else:
                lines.append(f"• `{key}`: {_trunc(_plain(str(b)), 120)} → "
                             f"{_trunc(_plain(str(a)), 120)}")
        self._record_guild_event(guild.id, "automod_rule", entry.action.name.split("_")[-1],
                                 "rule", getattr(entry.target, "id", None), name,
                                 entry=entry, lines=[name] + lines[1:])
        if log_ch is None:
            return
        embed = discord.Embed(title=title, color=color, description=_trunc("\n".join(lines), 3000))
        embed.add_field(name="By", value=self._mod_line(
            {"by_id": entry.user_id, "by_name": str(entry.user) if entry.user else None}),
            inline=True)
        if entry.reason:
            embed.add_field(name="Reason", value=_trunc(entry.reason), inline=False)
        await self._post(log_ch, "post the AutoMod-rule log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    def _record_identity(self, guild_id, user, kind, before=None, after=None,
                         by_uid=None, by_name=None, reason=None):
        """Mirror one person-event into identity_events (plain text, uid-keyed).

        Deliberately best-effort and swallowing: the ledger must never be able
        to break the embed that the mods actually see.

        Written for EVERY guild, like the message archive (Paul 9/24: "all logs
        should be in every server"). Until then only Pro/operator guilds got
        rows — every other server had live embeds and no history at all. Which
        commands may READ it back is a separate question (archives_messages).
        """
        try:
            uid = getattr(user, "id", user)
            uname = getattr(user, "name", None) or str(user)
            with self._conn() as c:
                c.execute(
                    "INSERT INTO identity_events"
                    " (ts, guild_id, uid, username, kind, before, after, by_uid, by_name, reason)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (time.time(), str(guild_id), str(uid), uname, kind,
                     None if before is None else str(before),
                     None if after is None else str(after),
                     None if by_uid is None else str(by_uid), by_name, reason))
        except Exception:
            pass

    def _record_guild_event(self, guild_id, kind, action, target_type, target_id,
                            target_name, entry=None, lines=None, by_uid=None,
                            by_name=None, reason=None, changes=None):
        """Mirror one guild-structure event into guild_events (plain text).

        `entry` (an AuditLogEntry) supplies actor / reason / before-after diff;
        `lines` are the exact description lines the embed shows, kept as the
        human-readable summary. Best-effort and swallowing like the identity
        ledger — it must never break the embed. Rows live under the guild's
        text window (free 24h / Pro 90d / operator forever), swept with messages.
        """
        try:
            if entry is not None:
                by_uid = by_uid if by_uid is not None else getattr(entry, "user_id", None)
                by_name = by_name or (str(entry.user) if getattr(entry, "user", None) else None)
                reason = reason if reason is not None else getattr(entry, "reason", None)
                if changes is None:
                    changes = audit_changes_json(getattr(entry, "changes", None))
            elif changes is not None and not isinstance(changes, str):
                changes = json.dumps(changes, default=str)
            summary = "\n".join(str(x) for x in (lines or []))[:2000] or None
            with self._conn() as c:
                c.execute(
                    "INSERT INTO guild_events (ts, guild_id, kind, action, target_type, target_id,"
                    " target_name, by_uid, by_name, reason, summary, changes)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (time.time(), str(guild_id), kind, action, target_type,
                     None if target_id is None else str(target_id),
                     None if target_name is None else str(target_name)[:200],
                     None if by_uid is None else str(by_uid), by_name, reason, summary, changes))
        except Exception:
            pass

    def _note_member_update(self, entry):
        """Cache a member_update audit record so on_member_update can say WHO.

        Covers BOTH nickname edits and timeouts — Discord files them under the
        same action, so one cache serves both.
        """
        target_id = getattr(entry.target, "id", None)
        if target_id is None:
            return
        now = time.time()
        self._member_updates = {k: v for k, v in self._member_updates.items()
                                if now - v["ts"] < 300}
        self._member_updates[target_id] = {
            "by_id": entry.user_id,
            "by_name": str(entry.user) if entry.user else None,
            "reason": entry.reason, "ts": now}

    async def _who_changed_member(self, guild, member_id):
        """Actor behind a nick/timeout change: realtime cache first, then a
        one-shot audit poll (aggregated entries don't re-dispatch the gateway
        event — same gap the role logger handles)."""
        rec = None
        for attempt in range(3):
            if attempt:
                await asyncio.sleep(0.8)
            r = self._member_updates.get(member_id)
            if r and time.time() - r["ts"] < 30:
                return r
        try:
            async for e in guild.audit_logs(limit=8, action=discord.AuditLogAction.member_update):
                if getattr(e.target, "id", None) != member_id:
                    continue
                if time.time() - e.created_at.timestamp() < AUDIT_FRESH_WINDOW:
                    rec = {"by_id": e.user.id if e.user else None,
                           "by_name": str(e.user) if e.user else None,
                           "reason": e.reason}
                    break
        except discord.Forbidden:
            pass
        return rec

    def _note_role_change(self, entry):
        """Cache a member_role_update audit record so on_member_update can say WHO."""
        target_id = getattr(entry.target, "id", None)
        if target_id is None:
            return
        now = time.time()
        self._role_changes = {k: v for k, v in self._role_changes.items() if now - v["ts"] < 300}
        self._role_changes[target_id] = {
            "by_id": entry.user_id,
            "by_name": str(entry.user) if entry.user else None,
            "reason": entry.reason, "ts": now,
            # for member_role_update, changes.after.roles = added, before.roles = removed
            "added": {r.id for r in (getattr(entry.changes.after, "roles", None) or [])},
            "removed": {r.id for r in (getattr(entry.changes.before, "roles", None) or [])},
        }

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        # Nickname + timeout ride the same gateway event as role changes but are
        # logged independently (own config key, no rate limiter — a nick edit is
        # never a flood vector the way reaction-role toggles are).
        if before.nick != after.nick:
            await self._log_name_event(after, "nick", before.nick, after.nick)
        if getattr(before, "guild_avatar", None) != getattr(after, "guild_avatar", None):
            await self._log_avatar_event(after, before.guild_avatar, after.guild_avatar,
                                         kind="guild_avatar")
        if getattr(before, "timed_out_until", None) != getattr(after, "timed_out_until", None):
            await self._log_timeout_event(before, after)
        if before.roles == after.roles:
            return
        guild = after.guild
        cfg = get_config(guild.id)
        if after.bot and not cfg.get("msglog_log_bots", 0):
            return
        # None = don't post; the ledger row below is written either way
        log_ch = (self._post_channel(guild, cfg, "member_roles")
                  if cfg.get("msglog_roles", 1) else None)
        added = [r for r in after.roles if r not in before.roles]
        removed = [r for r in before.roles if r not in after.roles]
        if not added and not removed:
            return
        changed_ids = {r.id for r in added} | {r.id for r in removed}

        # --- per-member role-log rate limit (anti-troll-flood) -------------
        # Runs BEFORE the audit attribution so a spammer short-circuits cheaply.
        # Mild bursts just pause this member's role logs for a short cooldown —
        # no action against them. A massive burst that's confirmed self-inflicted
        # reaction-role spam (bot actor + self-assign reason, read from the
        # realtime audit cache) is treated as a nuke and quarantined.
        now = time.time()
        hits = [t for t in self._rolelog_hits.get(after.id, ()) if now - t < ROLELOG_WINDOW]
        hits.append(now)
        self._rolelog_hits[after.id] = hits
        # A flood pauses the EMBEDS (and the per-change audit lookups), never the
        # ledger: those rows are written below with WHO unknown.
        paused = False
        if log_ch is None:
            paused = len(hits) > ROLELOG_LIMIT
        elif len(hits) >= ROLELOG_NUKE:
            crec = self._role_changes.get(after.id)
            if crec and crec.get("by_id") == self.bot.user.id \
                    and "self-assign role menu" in (crec.get("reason") or "").lower():
                await self._quarantine_role_spammer(after, log_ch, len(hits))
            self._rolelog_cd[after.id] = now + ROLELOG_COOLDOWN
            self._rolelog_hits[after.id] = []
            paused = True
        elif now < self._rolelog_cd.get(after.id, 0):
            paused = True  # in cooldown — suppress this member's role embeds
        elif len(hits) > ROLELOG_LIMIT:
            self._rolelog_cd[after.id] = now + ROLELOG_COOLDOWN
            note = discord.Embed(
                title="🎭 Role logs paused (rate limit)", color=COLOR_ROLE,
                description=f"{self._member_line(after)} changed roles {len(hits)}× "
                            f"in ~{int(ROLELOG_WINDOW)}s — pausing their role logs for "
                            f"{int(ROLELOG_COOLDOWN)}s. No action taken.")
            note.set_footer(text=f"User ID {after.id}")
            await self._post(log_ch, "post the member-update log", embed=note, allowed_mentions=discord.AllowedMentions.none())
            paused = True

        # WHO: the audit event usually lands within a second; check the cache
        # immediately, then briefly wait. Aggregated entries (same mod changing
        # the same member again inside Discord's merge window) don't re-dispatch
        # the gateway event, so a one-shot poll covers that gap.
        rec = None
        for attempt in range(1 if paused else 4):
            if attempt:
                await asyncio.sleep(1.0)
            r = self._role_changes.get(after.id)
            if r and time.time() - r["ts"] < 30:
                rec = r
                break
        if not paused and (rec is None or not (changed_ids & (rec["added"] | rec["removed"]))):
            try:
                async for e in guild.audit_logs(limit=8, action=discord.AuditLogAction.member_role_update):
                    if getattr(e.target, "id", None) != after.id:
                        continue
                    e_roles = {r.id for r in (getattr(e.changes.after, "roles", None) or [])} \
                            | {r.id for r in (getattr(e.changes.before, "roles", None) or [])}
                    if changed_ids & e_roles and time.time() - e.created_at.timestamp() < AUDIT_FRESH_WINDOW:
                        rec = {"by_id": e.user.id if e.user else None,
                               "by_name": str(e.user) if e.user else None, "reason": e.reason}
                        break
            except discord.Forbidden:
                pass

        # Bot-made role changes split two ways. The automated / self-documenting
        # systems — the reward-role sweep + level rewards (bulk), AltGuard
        # quarantine/restore/join-defaults — fire constantly and keep their own
        # trail, so they stay out of the log. Reaction-role self-assigns are the
        # exception: the member clicked the button and the bot only applied it,
        # so they DO belong here (the Age/Pronouns panels most of all),
        # attributed to the member rather than to the bot.
        self_assign = False
        if rec and rec.get("by_id") == self.bot.user.id:
            if "self-assign role menu" in (rec.get("reason") or "").lower():
                self_assign = True
            else:
                return

        self._record_guild_event(
            guild.id, "member_roles", "update", "member", after.id, after.name,
            lines=([f"+ {', '.join(r.name for r in added)}"] if added else [])
                  + ([f"- {', '.join(r.name for r in removed)}"] if removed else []),
            by_uid=after.id if self_assign else (rec or {}).get("by_id"),
            by_name="self-assign (reaction role)" if self_assign else (rec or {}).get("by_name"),
            reason=None if self_assign else (rec or {}).get("reason"),
            changes={"added": [f"{r.name} ({r.id})" for r in added],
                     "removed": [f"{r.name} ({r.id})" for r in removed]})
        if paused or log_ch is None:
            return
        embed = discord.Embed(title="🎭 Roles updated", color=COLOR_ROLE,
                              description=self._member_line(after))
        if added:
            embed.add_field(name="Added", value=_trunc(" ".join(r.mention for r in added)), inline=False)
        if removed:
            embed.add_field(name="Removed", value=_trunc(" ".join(r.mention for r in removed)), inline=False)
        by = "🎭 Self-assigned (reaction role)" if self_assign \
            else (self._mod_line(rec) if rec else "? (no audit entry found)")
        embed.add_field(name="By", value=by, inline=True)
        if rec and rec.get("reason") and not self_assign:
            embed.add_field(name="Reason", value=_trunc(rec["reason"]), inline=False)
        embed.set_footer(text=f"User ID {after.id}")
        await self._post(log_ch, "post the member-update log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _log_name_event(self, member, kind, old, new):
        """Nickname / username / global-name change → embed + ledger row.

        The ledger row is the point: a name is the only handle you have on an
        account that later deletes itself, and 'Before → After' in plain text is
        what makes the chain reconstructable years later.
        """
        guild = member.guild
        cfg = get_config(guild.id)
        if member.bot and not cfg.get("msglog_log_bots", 0):
            return
        rec = None
        if kind == "nick":
            rec = await self._who_changed_member(guild, member.id)
            # A member editing their own nick is self-service, not moderation;
            # only surface WHO when somebody else did it.
            if rec and rec.get("by_id") == member.id:
                rec = None
        self._record_identity(guild.id, member, kind, old, new,
                              by_uid=(rec or {}).get("by_id"),
                              by_name=(rec or {}).get("by_name"),
                              reason=(rec or {}).get("reason"))
        log_ch = self._post_channel(guild, cfg, "users") if cfg.get("msglog_names", 1) else None
        if log_ch is None:
            return
        title = {"nick": "🏷️ Nickname changed",
                 "username": "🪪 Username changed",
                 "global_name": "🪪 Display name changed"}.get(kind, "🪪 Name changed")
        embed = discord.Embed(title=title, color=COLOR_ROLE,
                              description=self._member_line(member))
        embed.add_field(name="Before", value=_trunc(_plain(old) or "*(none)*"), inline=True)
        embed.add_field(name="After", value=_trunc(_plain(new) or "*(none)*"), inline=True)
        if rec:
            embed.add_field(name="By", value=self._mod_line(rec), inline=False)
            if rec.get("reason"):
                embed.add_field(name="Reason", value=_trunc(rec["reason"]), inline=False)
        embed.set_footer(text=f"User ID {member.id}")
        await self._post(log_ch, "post the name-change log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _store_avatar(self, user, asset):
        """Persist an avatar's bytes once, keyed by Discord's asset hash.

        Returns the hash (stored or not) so the event row always records WHICH
        picture it was, even when byte storage is off or the fetch fails.
        """
        if asset is None:
            return None
        ahash = getattr(asset, "key", None) or str(asset)
        gid = getattr(getattr(user, "guild", None), "id", 0) or 0
        # Bytes are tier 3 like any other cached file — these are members' FACES,
        # so a text-tier guild records which picture it was (hash) and nothing more.
        if not archives_media(gid):
            return ahash
        cfg = get_config(gid)
        if not cfg.get("msglog_avatar_bytes", 1):
            return ahash
        try:
            with self._conn() as c:
                if c.execute("SELECT 1 FROM avatar_blobs WHERE hash=?", (ahash,)).fetchone():
                    return ahash  # deduped — same picture, already held
        except Exception:
            return ahash
        max_kb = int(cfg.get("msglog_avatar_max_kb", 1024))
        try:
            data = await asset.read()
        except Exception:
            return ahash
        if not data or len(data) > max_kb * 1024:
            return ahash
        ctype = "image/gif" if bytes(data[:6]) in (b"GIF87a", b"GIF89a") else "image/png"
        try:
            with self._conn() as c:
                c.execute(
                    "INSERT OR IGNORE INTO avatar_blobs"
                    " (hash, uid, first_seen, content_type, size, data) VALUES (?,?,?,?,?,?)",
                    (ahash, str(getattr(user, "id", "")), time.time(), ctype, len(data), data))
        except Exception:
            pass
        return ahash

    async def _log_avatar_event(self, member, old_asset, new_asset, kind="avatar"):
        """Profile-picture change. The new picture's bytes are captured because
        a reused avatar is one of the strongest cheap alt signals there is, and
        the CDN copy vanishes the moment the account does."""
        guild = member.guild
        cfg = get_config(guild.id)
        if member.bot and not cfg.get("msglog_log_bots", 0):
            return
        old_hash = _asset_key(old_asset)
        if old_hash == _asset_key(new_asset):
            return  # same picture on both sides — not a change, whatever the gateway said
        new_hash = await self._store_avatar(member, new_asset)
        self._record_identity(guild.id, member, kind, old_hash, new_hash)
        # own switch (12/7): avatars are the bulk of the "users" embeds and each
        # one is a screenful, so a server can drop them and keep name changes.
        # The ledger row above is written either way.
        log_ch = self._post_channel(guild, cfg, "users") if cfg.get("msglog_avatars", 1) else None
        if log_ch is None:
            return
        embed = discord.Embed(
            title="🖼️ Avatar changed" if kind == "avatar" else "🖼️ Server avatar changed",
            color=COLOR_ROLE, description=self._member_line(member))
        # Show the PICTURES, not the hashes (Paul, 8/23: "before and after as
        # hashes, that's useless"). Both are fetched right now — the old one is
        # still on the CDN for a moment after the change — and attached as
        # files, so the log keeps its own copy after the CDN forgets. Works on
        # every tier: nothing lands on our disk through this path. The hashes
        # stay in the identity ledger (Pro) and in the footer for cross-referencing.
        files = []

        async def grab(asset, name):
            if asset is None:
                return None
            try:
                ext = "gif" if getattr(asset, "is_animated", lambda: False)() else "png"
                data = await asset.with_size(256).read()
                fname = f"{name}.{ext}"
                files.append(discord.File(io.BytesIO(data), filename=fname))
                return f"attachment://{fname}"
            except Exception:
                return asset.url  # CDN hiccup — fall back to the live link
        before_url = await grab(old_asset, "before")
        after_url = await grab(new_asset, "after")
        embed.add_field(name="Before", value="*default avatar*" if before_url is None else "↗️ top right",
                        inline=True)
        embed.add_field(name="After", value="*default avatar*" if after_url is None else "⬇️ below",
                        inline=True)
        if before_url:
            embed.set_thumbnail(url=before_url)
        if after_url:
            embed.set_image(url=after_url)
        short = lambda h: (h[:12] + "…") if h and len(h) > 14 else (h or "default")  # noqa: E731
        embed.set_footer(text=f"User ID {member.id} · {short(old_hash)} → {short(new_hash)}")
        await self._post(log_ch, "post the avatar-change log", embed=embed, files=files or discord.utils.MISSING,
                          allowed_mentions=discord.AllowedMentions.none())

    async def _log_timeout_event(self, before, after):
        """Timeout applied / lifted. Previously invisible entirely — a mod
        timing someone out left no trace in our logs at all."""
        guild = after.guild
        cfg = get_config(guild.id)
        until = getattr(after, "timed_out_until", None)
        was = getattr(before, "timed_out_until", None)
        # Discord expires a timeout by leaving the (now past) stamp in place, so
        # "removed" means cleared or moved into the past.
        applied = until is not None and until.timestamp() > time.time()
        if not applied and was is not None and was.timestamp() <= time.time():
            return  # natural expiry, not a mod action — don't log noise
        rec = await self._who_changed_member(guild, after.id)
        self._record_identity(
            guild.id, after, "timeout" if applied else "untimeout",
            before=was.isoformat() if was else None,
            after=until.isoformat() if until else None,
            by_uid=(rec or {}).get("by_id"), by_name=(rec or {}).get("by_name"),
            reason=(rec or {}).get("reason"))
        log_ch = self._post_channel(guild, cfg, "mod") if cfg.get("msglog_timeouts", 1) else None
        if log_ch is None:
            return
        embed = discord.Embed(
            title="⏳ Member timed out" if applied else "⏱️ Timeout removed",
            color=COLOR_BAN if applied else COLOR_JOIN,
            description=self._member_line(after))
        if applied:
            embed.add_field(name="Until",
                            value=f"<t:{int(until.timestamp())}:F> (<t:{int(until.timestamp())}:R>)",
                            inline=False)
        embed.add_field(name="By", value=self._mod_line(rec) if rec else "? (no audit entry found)",
                        inline=True)
        if rec and rec.get("reason"):
            embed.add_field(name="Reason", value=_trunc(rec["reason"]), inline=False)
        embed.set_footer(text=f"User ID {after.id}")
        await self._post(log_ch, "post the timeout log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_automod_action(self, execution: discord.AutoModAction):
        """AutoMod-blocked content is the ONE thing the archive can never hold.

        A blocked message is never created, so on_message never fires and no
        row is ever written — meaning the single worst thing anyone tried to
        say is precisely what we have no record of. Discord hands us the
        rejected text here and nowhere else, so this is the only chance to keep
        it. Also records a ledger row: repeat attempts are a pattern.
        """
        guild = self.bot.get_guild(execution.guild_id)
        if guild is None:
            return
        cfg = get_config(guild.id)
        member = guild.get_member(execution.user_id)
        action = getattr(getattr(execution, "action", None), "type", None)
        blocked = getattr(execution, "content", None) or getattr(execution, "matched_content", None)
        self._record_identity(
            guild.id, member or execution.user_id, "automod",
            before=getattr(execution, "matched_keyword", None),
            after=_trunc(blocked or "", 400),
            reason=f"rule:{execution.rule_id} action:{getattr(action, 'name', action)}")
        log_ch = self._post_channel(guild, cfg, "automod") if cfg.get("msglog_automod", 1) else None
        if log_ch is None:
            return
        embed = discord.Embed(
            title="🛡️ AutoMod blocked a message", color=COLOR_MOD_DELETE,
            description=(self._member_line(member) if member
                         else f"<@{execution.user_id}> (`{execution.user_id}`)"))
        if execution.channel_id:
            embed.add_field(name="Channel", value=f"<#{execution.channel_id}>", inline=True)
        embed.add_field(name="Action", value=str(getattr(action, "name", action)), inline=True)
        if getattr(execution, "matched_keyword", None):
            embed.add_field(name="Matched", value=_trunc(_plain(execution.matched_keyword), 200),
                            inline=True)
        if blocked:
            # the payload Discord refused to deliver — kept verbatim, escaped
            embed.add_field(name="Blocked content", value=_trunc(_plain(blocked)), inline=False)
        embed.set_footer(text=f"User ID {execution.user_id} · rule {execution.rule_id}")
        await self._post(log_ch, "post the AutoMod-action log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User):
        """Account-level username / display-name changes.

        Fires once globally, so fan out to every guild that has us enabled and
        actually contains the user — this is the event that would have caught
        an adversary renaming an account mid-incident.
        """
        changes = []
        if before.name != after.name:
            changes.append(("username", before.name, after.name))
        if getattr(before, "global_name", None) != getattr(after, "global_name", None):
            changes.append(("global_name", before.global_name, after.global_name))
        if before.avatar != after.avatar:
            self._queue_avatar_change(before.avatar, after)
        if not changes:
            return
        for guild in self.bot.guilds:
            member = guild.get_member(after.id)
            if member is None:
                continue
            for kind, old, new in changes:
                try:
                    await self._log_name_event(member, kind, old, new)
                except Exception:
                    pass

    def _queue_avatar_change(self, old_asset, user):
        """Hold an account-avatar change for AVATAR_SETTLE_SECS, then log the NET
        change once.

        Discord sends a presence update per shared guild, each with its own copy
        of the user, and discord.py raises on_user_update from every one of them.
        A stale copy reads as "changed back" and the next fresh copy as "changed
        again" ~0.2 s later — two embeds per server for a picture that never
        moved (moeperson, 12/7 05:51 + 07:03 UTC). `user` is the LIVE cached
        object, so reading it after the settle gives where the avatar ended up.
        """
        if user.id in self._avatar_pending:
            return  # already settling — the first "before" is the true starting point
        self._avatar_pending[user.id] = old_asset
        task = asyncio.create_task(self._settle_avatar(user))
        self._avatar_tasks.add(task)
        task.add_done_callback(self._avatar_tasks.discard)

    async def _settle_avatar(self, user):
        try:
            await asyncio.sleep(AVATAR_SETTLE_SECS)
        finally:
            old_asset = self._avatar_pending.pop(user.id, None)
        new_asset = user.avatar  # read ONCE — the live object can move again mid-loop
        if _asset_key(old_asset) == _asset_key(new_asset):
            return  # ended where it started: a phantom flip, nothing to log
        for guild in self.bot.guilds:
            member = guild.get_member(user.id)
            if member is None:
                continue
            try:
                await self._log_avatar_event(member, old_asset, new_asset)
            except Exception:
                pass

    async def _quarantine_role_spammer(self, member, log_ch, count):
        """Massive self-inflicted reaction-role churn = griefing. Reuse anti-nuke's
        quarantine (strip roles + lock out, saved for restore via /altguard-release)
        so the response matches a real nuke. Falls back to an alert if anti-nuke is
        off or no quarantine role is configured."""
        guild = member.guild
        cfg = get_config(guild.id)
        reason = f"role-toggle spam ({count}× in ~{int(ROLELOG_WINDOW)}s)"
        anti = self.bot.get_cog("AntiNuke")
        done = False
        if anti is not None and cfg.get("quarantine_role_id"):
            try:
                done = await anti._quarantine_offender(guild, member, reason, cfg)
            except Exception:
                done = False
        embed = discord.Embed(
            title="🚨 Role-spam quarantine" if done else "🚨 Role-spam detected",
            color=COLOR_MOD_DELETE,
            description=f"{self._member_line(member)} — {reason}."
                        + ("\nQuarantined (roles stripped + locked out). Reversible with `/altguard-release`."
                           if done else
                           "\n⚠️ Could not auto-quarantine (anti-nuke off or no quarantine role set) — review manually."))
        embed.set_footer(text=f"User ID {member.id}")
        await self._post(log_ch, "post the role-spam notice", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _log_guild_role_event(self, entry):
        """Role created / deleted / edited — straight from the audit event, which
        carries actor + diff in one payload (no aggregation for these actions)."""
        guild = entry.guild
        cfg = get_config(guild.id)
        # embed only if the kind is on and routed; the ledger row is written regardless
        log_ch = self._post_channel(guild, cfg, "roles") if cfg.get("msglog_roles", 1) else None
        A = discord.AuditLogAction
        role = entry.target  # discord.Role, or bare Object once deleted
        role_id = getattr(role, "id", "?")
        name = getattr(role, "name", None) or getattr(entry.changes.before, "name", None) \
            or getattr(entry.changes.after, "name", None) or f"ID {role_id}"

        if entry.action is A.role_create:
            title, color = "🆕 Role created", COLOR_JOIN
            lines = [role.mention if isinstance(role, discord.Role) else f"**{name}**"]
        elif entry.action is A.role_delete:
            title, color = "🗑️ Role deleted", COLOR_MOD_DELETE
            lines = [f"**{name}**"]
        else:  # role_update — show what changed, skip position-only reorders (noise)
            before, after = entry.changes.before, entry.changes.after
            diffs = []
            for attr in ("name", "hoist", "mentionable"):
                if hasattr(before, attr) or hasattr(after, attr):
                    diffs.append(f"{attr}: `{getattr(before, attr, '?')}` → `{getattr(after, attr, '?')}`")
            if hasattr(before, "colour") or hasattr(after, "colour"):
                diffs.append(f"color: `{getattr(before, 'colour', '?')}` → `{getattr(after, 'colour', '?')}`")
            if hasattr(before, "permissions") or hasattr(after, "permissions"):
                pb = dict(getattr(before, "permissions", None) or discord.Permissions.none())
                pa = dict(getattr(after, "permissions", None) or discord.Permissions.none())
                gained = sorted(p for p, v in pa.items() if v and not pb.get(p))
                lost = sorted(p for p, v in pb.items() if v and not pa.get(p))
                if gained:
                    diffs.append("perms **+** " + ", ".join(f"`{p}`" for p in gained))
                if lost:
                    diffs.append("perms **−** " + ", ".join(f"`{p}`" for p in lost))
            if not diffs:
                return
            title, color = "✏️ Role edited", COLOR_EDIT
            lines = [role.mention if isinstance(role, discord.Role) else f"**{name}**"] + diffs

        self._record_guild_event(guild.id, "role", entry.action.name.split("_")[-1],
                                 "role", role_id, name, entry=entry, lines=[f"@{name}"] + lines[1:])
        if log_ch is None:
            return
        embed = discord.Embed(title=title, color=color, description=_trunc("\n".join(lines), 4000))
        embed.add_field(name="By", value=self._mod_line(
            {"by_id": entry.user_id, "by_name": str(entry.user) if entry.user else None}), inline=True)
        if entry.reason:
            embed.add_field(name="Reason", value=_trunc(entry.reason), inline=False)
        embed.set_footer(text=f"Role ID {role_id}")
        await self._post(log_ch, "post the role-change log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _log_expression_event(self, entry):
        """Custom emoji / sticker created, deleted or edited — audit event
        carries actor + name diff. On DELETION the asset is grabbed and
        re-posted: the CDN keeps serving a deleted expression's image by id,
        so fetching at event time and attaching it to the log preserves the
        image in Discord permanently (the CDN copy is not guaranteed to)."""
        guild = entry.guild
        cfg = get_config(guild.id)
        # embed only if the kind is on and routed; the ledger row is written regardless
        log_ch = self._post_channel(guild, cfg, "expressions") if cfg.get("msglog_expressions", 1) else None
        A = discord.AuditLogAction
        is_sticker = entry.action in (A.sticker_create, A.sticker_delete, A.sticker_update)
        kind = "Sticker" if is_sticker else "Emoji"
        target_id = getattr(entry.target, "id", None)
        before, after = entry.changes.before, entry.changes.after
        name = (getattr(after, "name", None) or getattr(before, "name", None)
                or getattr(entry.target, "name", None) or f"ID {target_id}")

        if entry.action in (A.emoji_create, A.sticker_create):
            title, color, lines = f"🆕 {kind} created", COLOR_JOIN, [f"**{name}**"]
        elif entry.action in (A.emoji_delete, A.sticker_delete):
            title, color, lines = f"🗑️ {kind} deleted", COLOR_MOD_DELETE, [f"**{name}**"]
        else:
            diffs = []
            for attr in ("name", "description"):
                if hasattr(before, attr) or hasattr(after, attr):
                    diffs.append(f"{attr}: `{getattr(before, attr, '?')}` → `{getattr(after, attr, '?')}`")
            if not diffs:
                return
            title, color, lines = f"✏️ {kind} edited", COLOR_EDIT, [f"**{name}**"] + diffs

        self._record_guild_event(guild.id, kind.lower(), entry.action.name.split("_")[-1],
                                 kind.lower(), target_id, name, entry=entry, lines=[name] + lines[1:])
        if log_ch is None:
            return
        embed = discord.Embed(title=title, color=color, description=_trunc("\n".join(lines), 4000))
        embed.add_field(name="By", value=self._mod_line(
            {"by_id": entry.user_id, "by_name": str(entry.user) if entry.user else None}), inline=True)
        if entry.reason:
            embed.add_field(name="Reason", value=_trunc(entry.reason), inline=False)
        embed.set_footer(text=f"{kind} ID {target_id}")

        file = discord.utils.MISSING
        data, ext = await self._fetch_expression_asset(target_id, is_sticker)
        if data:
            fname = f"{safe_filename(name)}.{ext}"
            file = discord.File(io.BytesIO(data), filename=fname)
            embed.set_thumbnail(url=f"attachment://{fname}")
        elif entry.action in (A.emoji_delete, A.sticker_delete):
            embed.add_field(name="Image", value="not recoverable (CDN no longer serves it)",
                            inline=False)
        await self._post(log_ch, "post the emoji/sticker log", embed=embed, file=file,
                          allowed_mentions=discord.AllowedMentions.none())

    async def _fetch_expression_asset(self, target_id, is_sticker):
        """Expression image bytes straight off the CDN by id. Animated emojis
        must be asked for as .gif (a .png request serves the first frame), so
        gif is tried first; static ones 415 on .gif and fall through to png."""
        if not target_id:
            return None, None
        if is_sticker:
            urls = [(f"https://media.discordapp.net/stickers/{target_id}.png", "png"),
                    (f"https://cdn.discordapp.com/stickers/{target_id}.gif", "gif")]
        else:
            urls = [(f"https://cdn.discordapp.com/emojis/{target_id}.gif", "gif"),
                    (f"https://cdn.discordapp.com/emojis/{target_id}.png", "png")]
        for url, ext in urls:
            try:
                return await self.bot.http.get_from_cdn(url), ext
            except discord.HTTPException:
                continue
            except Exception:
                break
        return None, None

    async def _log_channel_event(self, entry):
        """Channel created / deleted / edited + permission-overwrite changes —
        straight from the audit event (actor + diff in one payload, same shape
        as role events). Own-bot changes ARE logged, unlike member-role ones:
        overwrite edits made through the bot (REST tooling, lockdowns) are
        exactly the kind of change the log must show, and they're rare enough
        not to be noise. Reorders and category moves are NOT here — the audit
        entry carries no parent, so on_guild_channel_update handles both."""
        guild = entry.guild
        cfg = get_config(guild.id)
        # embed only if the kind is on and routed; the ledger row is written regardless
        log_ch = self._post_channel(guild, cfg, "channels") if cfg.get("msglog_channels", 1) else None
        A = discord.AuditLogAction
        target_id = getattr(entry.target, "id", None)
        chan = guild.get_channel(target_id) if target_id else None
        name = (getattr(chan, "name", None)
                or getattr(entry.changes.before, "name", None)
                or getattr(entry.changes.after, "name", None) or f"ID {target_id}")
        where = chan.mention if chan else f"**#{name}**"

        if entry.action is A.channel_create:
            title, color, lines = "🆕 Channel created", COLOR_JOIN, [where]
        elif entry.action is A.channel_delete:
            title, color, lines = "🗑️ Channel deleted", COLOR_MOD_DELETE, [f"**#{name}**"]
        elif entry.action is A.channel_update:
            before, after = entry.changes.before, entry.changes.after
            diffs = []
            for attr in ("name", "topic", "nsfw", "slowmode_delay", "bitrate", "user_limit"):
                if hasattr(before, attr) or hasattr(after, attr):
                    diffs.append(f"{attr}: `{getattr(before, attr, '?')}` → `{getattr(after, attr, '?')}`")
            if not diffs:
                return
            title, color, lines = "✏️ Channel edited", COLOR_EDIT, [where] + diffs
        else:  # overwrite_create / overwrite_update / overwrite_delete
            who = entry.extra  # Role | Member | bare Object with .id/.type
            if isinstance(who, discord.Role):
                subject = f"role {who.mention}"
            elif isinstance(who, (discord.Member, discord.User)):
                subject = f"member {who.mention}"
            else:
                kind = "member" if str(getattr(who, "type", "")) == "member" else "role"
                subject = f"{kind} <@{'&' if kind == 'role' else ''}{getattr(who, 'id', '?')}>"

            def pd(obj, attr):
                return dict(getattr(obj, attr, None) or discord.Permissions.none())
            b, a = entry.changes.before, entry.changes.after
            if entry.action is A.overwrite_delete:
                title, color = "🔐 Channel permissions removed", COLOR_MOD_DELETE
                diffs = perm_diff_lines(pd(b, "allow"), pd(b, "deny"), {}, {})
            else:
                title = ("🔐 Channel permissions added" if entry.action is A.overwrite_create
                         else "🔐 Channel permissions edited")
                color = COLOR_CHANNEL
                diffs = perm_diff_lines(pd(b, "allow"), pd(b, "deny"), pd(a, "allow"), pd(a, "deny"))
            if not diffs:
                if entry.action is A.overwrite_update:
                    return
                # Added to (or dropped from) the channel's permission list with
                # nothing ticked. Still a change: the entry now exists, and the
                # next edit to it reads as "edited", not "added".
                diffs = ["no permissions set yet" if entry.action is A.overwrite_create
                         else "no permissions were set on it"]
            lines = [f"{where} — {subject}"] + diffs

        is_ow = entry.action in (A.overwrite_create, A.overwrite_update, A.overwrite_delete)
        self._record_guild_event(guild.id, "overwrite" if is_ow else "channel",
                                 entry.action.name.split("_")[-1], "channel", target_id, name,
                                 entry=entry, lines=[f"#{name}" + (f" — {subject}" if is_ow else "")] + lines[1:])
        if log_ch is None:
            return
        embed = discord.Embed(title=title, color=color, description=_trunc("\n".join(lines), 4000))
        embed.add_field(name="By", value=self._mod_line(
            {"by_id": entry.user_id, "by_name": str(entry.user) if entry.user else None}), inline=True)
        if entry.reason:
            embed.add_field(name="Reason", value=_trunc(entry.reason), inline=False)
        embed.set_footer(text=f"Channel ID {target_id}")
        await self._post(log_ch, "post the channel-change log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ---- channel reorders + category moves (gateway; the audit log has no parent) ----
    @commands.Cog.listener()
    async def on_guild_channel_update(self, before, after):
        if isinstance(after, discord.CategoryChannel) and (
                before.name != after.name or before.position != after.position):
            self._sync_categories(after.guild)
        cat_changed = getattr(before, "category_id", None) != getattr(after, "category_id", None)
        if not cat_changed and getattr(before, "position", None) == getattr(after, "position", None):
            return
        guild = after.guild
        buf = self._chan_moves.get(guild.id)
        fresh = buf is None
        if fresh:
            buf = self._chan_moves[guild.id] = {"items": {}, "last": 0.0}
        buf["last"] = time.time()
        item = buf["items"].get(after.id)
        if item is None:   # keep the FIRST "from": several updates in one window net out
            item = buf["items"][after.id] = {
                "id": after.id,
                "from_cat": getattr(getattr(before, "category", None), "name", None),
                "from_cat_id": getattr(before, "category_id", None),
                "from_pos": getattr(before, "position", None), "cat_changed": False}
        item.update(
            name=after.name, where=after.mention,
            to_cat=getattr(getattr(after, "category", None), "name", None),
            to_cat_id=getattr(after, "category_id", None),
            to_pos=getattr(after, "position", None),
            cat_changed=item["from_cat_id"] != getattr(after, "category_id", None),
            synced=(getattr(after, "permissions_synced", None)
                    if getattr(after, "category_id", None) else None))
        if fresh:
            t = asyncio.create_task(self._settle_channel_moves(guild))
            self._chan_move_tasks.add(t)
            t.add_done_callback(self._chan_move_tasks.discard)

    async def _settle_channel_moves(self, guild):
        try:
            while True:
                buf = self._chan_moves.get(guild.id)
                if buf is None:
                    return
                wait = buf["last"] + CHAN_MOVE_SETTLE - time.time()
                if wait <= 0:
                    break
                await asyncio.sleep(wait)
            buf = self._chan_moves.pop(guild.id, None)
            if buf:
                await self._flush_channel_moves(guild, list(buf["items"].values()))
        except Exception:
            self._chan_moves.pop(guild.id, None)

    def _sync_categories(self, guild, deleted_id=None):
        """Upsert every category the guild has into channel_categories (id →
        name + position). Cheap — it reads the gateway cache — and it runs on
        every settled move and every category create / edit / delete, so a
        category id in channel_moves always resolves to a name."""
        try:
            now = time.time()
            with self._conn() as c:
                for cat in getattr(guild, "categories", None) or []:
                    c.execute(
                        "INSERT INTO channel_categories (category_id, guild_id, name, position,"
                        " updated_ts, deleted_ts) VALUES (?,?,?,?,?,NULL)"
                        " ON CONFLICT(category_id) DO UPDATE SET name=excluded.name,"
                        " position=excluded.position, updated_ts=excluded.updated_ts, deleted_ts=NULL",
                        (str(cat.id), str(guild.id), cat.name, cat.position, now))
                if deleted_id is not None:
                    c.execute("UPDATE channel_categories SET deleted_ts=? WHERE category_id=?",
                              (now, str(deleted_id)))
        except Exception:
            pass

    def _record_channel_moves(self, guild, moves, by_uid=None):
        """One numeric row per channel whose position or category actually
        changed. Best-effort and swallowing, like the other ledgers."""
        def sid(v):
            return None if v is None else str(v)
        try:
            now = time.time()
            rows = [(now, str(guild.id), str(m["id"]), m.get("from_pos"), m.get("to_pos"),
                     sid(m.get("from_cat_id")), sid(m.get("to_cat_id")), sid(by_uid))
                    for m in moves
                    if m.get("from_pos") != m.get("to_pos")
                    or m.get("from_cat_id") != m.get("to_cat_id")]
            if rows:
                with self._conn() as c:
                    c.executemany(
                        "INSERT INTO channel_moves (ts, guild_id, channel_id, from_position,"
                        " to_position, from_category_id, to_category_id, by_uid)"
                        " VALUES (?,?,?,?,?,?,?,?)", rows)
            self._sync_categories(guild)
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_guild_channel_create(self, channel):
        if isinstance(channel, discord.CategoryChannel):
            self._sync_categories(channel.guild)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if isinstance(channel, discord.CategoryChannel):
            self._sync_categories(channel.guild, deleted_id=channel.id)

    async def _flush_channel_moves(self, guild, moves):
        cat_lines, pos_lines = channel_move_lines(moves)
        if not cat_lines and not pos_lines:
            return
        cfg = get_config(guild.id)
        actor = self._chan_move_actor.get(guild.id)
        if actor and time.time() - actor["ts"] > CHAN_MOVE_ACTOR_SECS:
            actor = None
        by_uid = actor["by_id"] if actor else None
        by_name = actor["by_name"] if actor else None
        self._record_channel_moves(guild, moves, by_uid)
        show = []
        if cat_lines and cfg.get("msglog_channels", 1):
            show += cat_lines
        if pos_lines and cfg.get("msglog_reorders", 1):
            show += pos_lines
        log_ch = self._post_channel(guild, cfg, "channels") if show else None
        if log_ch is None:
            return
        embed = discord.Embed(
            title="📂 Channel moved to another category" if cat_lines and cfg.get("msglog_channels", 1)
            else "↕️ Channels reordered",
            color=COLOR_CHANNEL, description=_trunc("\n".join(show), 4000))
        if actor:
            embed.add_field(name="By", value=self._mod_line(actor), inline=True)
        await self._post(log_ch, "post the channel-move log", embed=embed,
                         allowed_mentions=discord.AllowedMentions.none())

    # ---- invites created / deleted (audit: carries WHO) ----
    async def _log_invite_event(self, entry):
        guild = entry.guild
        cfg = get_config(guild.id)
        deleted = entry.action is discord.AuditLogAction.invite_delete
        cs = entry.changes.before if deleted else entry.changes.after
        code = getattr(cs, "code", None) or "?"
        ch = getattr(cs, "channel", None)
        ch_txt = f"<#{ch.id}>" if getattr(ch, "id", None) else None
        inviter = getattr(cs, "inviter", None)
        lines = invite_lines(code, ch_txt, getattr(cs, "max_age", None), getattr(cs, "max_uses", None),
                             getattr(cs, "uses", None), getattr(cs, "temporary", None), deleted)
        inviter_id = getattr(inviter, "id", None)
        if deleted and inviter_id and inviter_id != entry.user_id:
            lines.append(f"created by <@{inviter_id}>")
        self._record_guild_event(guild.id, "invite", "delete" if deleted else "create",
                                 "invite", code, code, entry=entry,
                                 lines=[ln.replace(ch_txt, f"#{getattr(ch, 'name', None) or ch.id}")
                                        if ch_txt else ln for ln in lines])
        log_ch = self._post_channel(guild, cfg, "invites") if cfg.get("msglog_invites", 1) else None
        if log_ch is None:
            return
        embed = discord.Embed(title="🗑️ Invite deleted" if deleted else "✉️ Invite created",
                              color=COLOR_MOD_DELETE if deleted else COLOR_JOIN,
                              description=_trunc("\n".join(lines), 4000))
        embed.add_field(name="By", value=self._mod_line(
            {"by_id": entry.user_id, "by_name": str(entry.user) if entry.user else None}), inline=True)
        if entry.reason:
            embed.add_field(name="Reason", value=_trunc(entry.reason), inline=False)
        embed.set_footer(text=f"Invite {code}")
        await self._post(log_ch, "post the invite log", embed=embed,
                         allowed_mentions=discord.AllowedMentions.none())

    # ---- webhooks created / edited / deleted (audit: carries WHO) ----
    async def _log_webhook_event(self, entry):
        guild = entry.guild
        cfg = get_config(guild.id)
        A = discord.AuditLogAction
        b, a = entry.changes.before, entry.changes.after
        target_id = getattr(entry.target, "id", None)
        name = (getattr(a, "name", None) or getattr(b, "name", None)
                or getattr(entry.target, "name", None) or f"ID {target_id}")
        ch = getattr(a, "channel", None) or getattr(b, "channel", None)
        ch_txt = f"<#{ch.id}>" if getattr(ch, "id", None) else None
        head = f"**{_plain(str(name))}**" + (f" in {ch_txt}" if ch_txt else "")
        if entry.action is A.webhook_create:
            title, color, lines = "🪝 Webhook created", COLOR_JOIN, [head]
        elif entry.action is A.webhook_delete:
            title, color, lines = "🗑️ Webhook deleted", COLOR_MOD_DELETE, [head]
        else:
            diffs = []
            if hasattr(b, "name") or hasattr(a, "name"):
                diffs.append(f"name: `{getattr(b, 'name', '?')}` → `{getattr(a, 'name', '?')}`")
            if hasattr(b, "channel") or hasattr(a, "channel"):
                def cm(o):
                    c = getattr(o, "channel", None)
                    return f"<#{c.id}>" if getattr(c, "id", None) else "?"
                diffs.append(f"channel: {cm(b)} → {cm(a)}")
            if hasattr(b, "avatar") or hasattr(a, "avatar"):
                diffs.append("avatar changed")
            if not diffs:
                return
            title, color, lines = "✏️ Webhook edited", COLOR_EDIT, [head] + diffs
        self._record_guild_event(guild.id, "webhook", entry.action.name.split("_")[-1],
                                 "webhook", target_id, name, entry=entry,
                                 lines=[ln.replace(ch_txt, f"#{getattr(ch, 'name', None) or ch.id}")
                                        if ch_txt else ln for ln in lines])
        log_ch = self._post_channel(guild, cfg, "webhooks") if cfg.get("msglog_webhooks", 1) else None
        if log_ch is None:
            return
        embed = discord.Embed(title=title, color=color, description=_trunc("\n".join(lines), 4000))
        embed.add_field(name="By", value=self._mod_line(
            {"by_id": entry.user_id, "by_name": str(entry.user) if entry.user else None}), inline=True)
        if entry.reason:
            embed.add_field(name="Reason", value=_trunc(entry.reason), inline=False)
        embed.set_footer(text=f"Webhook ID {target_id}")
        await self._post(log_ch, "post the webhook log", embed=embed,
                         allowed_mentions=discord.AllowedMentions.none())

    # ---- reactions removed / cleared (gateway; Discord keeps no audit entry) ----
    # Opt-in per guild (msglog_reactions, default 0): the one event class here
    # that members generate by the hundred, so unlike the others it writes
    # nothing — no embed, no ledger row — until a server switches it on.
    def _reaction_allowed(self, guild_id, user_id, now=None):
        """Rate limit: REACTLOG_LIMIT removals per member per window. Toggling
        a reaction on and off is free and fast — without this one member can
        flood the log and the ledger."""
        now = now or time.time()
        key = (guild_id, user_id)
        hits = [t for t in self._reactlog_hits.get(key, ()) if now - t < REACTLOG_WINDOW]
        ok = len(hits) < REACTLOG_LIMIT
        if ok:
            hits.append(now)
        self._reactlog_hits[key] = hits
        if len(self._reactlog_hits) > 5000:   # bound the map
            self._reactlog_hits = {k: v for k, v in self._reactlog_hits.items()
                                   if v and now - v[-1] < REACTLOG_WINDOW}
        return ok

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None or payload.user_id == self.bot.user.id:
            return
        member = guild.get_member(payload.user_id)
        if member is not None and member.bot:
            return
        cfg = get_config(guild.id)
        if not cfg.get("msglog_reactions", 0):
            return   # off by default, and off = no ledger row either (volume)
        log_ch = self._post_channel(guild, cfg, "reactions")
        if self._skip_logging(cfg, payload.channel_id, log_ch):
            return
        if not self._reaction_allowed(guild.id, payload.user_id):
            return
        emoji = str(payload.emoji)
        jump = f"https://discord.com/channels/{guild.id}/{payload.channel_id}/{payload.message_id}"
        self._record_guild_event(
            guild.id, "reaction", "remove", "member", payload.user_id,
            str(member) if member else None, by_uid=payload.user_id,
            by_name=str(member) if member else None,
            lines=[f"{emoji} removed from message {payload.message_id} in channel {payload.channel_id}"],
            changes=[{"key": "emoji", "before": emoji, "after": None},
                     {"key": "message_id", "before": str(payload.message_id), "after": None},
                     {"key": "channel_id", "before": str(payload.channel_id), "after": None}])
        if log_ch is None:
            return
        who = self._member_line(member) if member else await self._user_line(None, payload.user_id)
        embed = discord.Embed(title="➖ Reaction removed", color=COLOR_LEAVE, description=who)
        embed.add_field(name="Emoji", value=emoji + (f" `{payload.emoji.name}`"
                                                     if payload.emoji.id else ""), inline=True)
        embed.add_field(name="Message", value=f"<#{payload.channel_id}> · [jump]({jump})", inline=True)
        embed.set_footer(text=f"User ID {payload.user_id}")
        await self._post(log_ch, "post the reaction log", embed=embed,
                         allowed_mentions=discord.AllowedMentions.none())

    async def _log_reaction_clear(self, payload, emoji=None):
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        cfg = get_config(guild.id)
        if not cfg.get("msglog_reactions", 0):
            return   # off by default, and off = no ledger row either (volume)
        log_ch = self._post_channel(guild, cfg, "reactions")
        if self._skip_logging(cfg, payload.channel_id, log_ch):
            return
        what = f"every {emoji} reaction" if emoji else "all reactions"
        jump = f"https://discord.com/channels/{guild.id}/{payload.channel_id}/{payload.message_id}"
        self._record_guild_event(
            guild.id, "reaction", "clear", "message", payload.message_id, None,
            lines=[f"{what} cleared from message {payload.message_id} in channel {payload.channel_id}"],
            changes=[{"key": "emoji", "before": emoji or "all", "after": None},
                     {"key": "channel_id", "before": str(payload.channel_id), "after": None}])
        if log_ch is None:
            return
        embed = discord.Embed(
            title="🧹 Reactions cleared", color=COLOR_MOD_DELETE,
            description=f"{what} removed from a message in <#{payload.channel_id}> · [jump]({jump})\n"
                        f"Discord doesn't record who cleared them.")
        embed.set_footer(text=f"Message ID {payload.message_id}")
        await self._post(log_ch, "post the reaction log", embed=embed,
                         allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent):
        await self._log_reaction_clear(payload)

    @commands.Cog.listener()
    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent):
        await self._log_reaction_clear(payload, emoji=str(payload.emoji))

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        guild = member.guild
        if member.id == self.bot.user.id:
            return
        log_ch, _ = self._members_log_channel(guild)
        # classify + record even when nothing is posted: the leave/kick row is
        # the ledger's whole point. Wait for the audit event (kick/ban/leave).
        rec = None
        for _ in range(3):
            await asyncio.sleep(1.5)
            r = self._removals.get(member.id)
            if r and time.time() - r["ts"] < 30:
                rec = self._removals.pop(member.id)
                break
        if rec is None:
            # audit event missed (no perm / gateway drop) — poll once as fallback
            for action in (discord.AuditLogAction.kick, discord.AuditLogAction.ban):
                for en in await self._fetch_entries(guild, action, limit=6):
                    if en["target_id"] == member.id and time.time() - en["created_ts"] < 15 \
                            and en["id"] not in self._removal_ids_seen:
                        self._removal_ids_seen.add(en["id"])
                        rec = {"action": action, "by_id": en["user_id"],
                               "by_name": en["user_name"], "reason": en["reason"], "ts": time.time()}
                        break
                if rec:
                    break
        self._record_identity(
            guild.id, member,
            "kick" if rec and rec["action"] is discord.AuditLogAction.kick
            else ("ban" if rec and rec["action"] is discord.AuditLogAction.ban else "leave"),
            before=member.nick, after=member.global_name or member.name,
            by_uid=(rec or {}).get("by_id"), by_name=(rec or {}).get("by_name"),
            reason=(rec or {}).get("reason"))
        if log_ch is None or is_quiet(member.id):
            return  # not posted — the ledger row above is written either way
        if rec and rec["action"] is discord.AuditLogAction.ban:
            return  # the ban embed (with reason) is posted from the audit event
        joined = f"<t:{int(member.joined_at.timestamp())}:R>" if member.joined_at else "?"
        roles = [r.mention for r in reversed(member.roles) if r != guild.default_role]
        if rec:  # kick
            embed = discord.Embed(
                title="👢 Member kicked", color=COLOR_KICK,
                description=self._member_line(member))
            embed.add_field(name="By", value=self._mod_line(rec), inline=True)
            embed.add_field(name="Joined", value=joined, inline=True)
            embed.add_field(name="Reason", value=_trunc(rec["reason"] or "No reason provided"), inline=False)
        else:    # plain leave
            embed = discord.Embed(
                title="📤 Member left", color=COLOR_LEAVE,
                description=self._member_line(member))
            embed.add_field(name="Joined", value=joined, inline=True)
            embed.add_field(name="Members", value=f"{guild.member_count:,}", inline=True)
        if roles:
            embed.add_field(name="Roles", value=_trunc(" ".join(roles), 1024), inline=False)
        embed.set_footer(text=f"User ID {member.id}")
        await self._post(log_ch, "post the leave log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        # Voice channel join / leave / move, plus SERVER mute/deafen (a mod did
        # it to them — attributed via the audit log). Self-mute/deafen, stream
        # and camera toggles are deliberately NOT logged — that's device state,
        # not moderation. Own bot excluded; other bots gated by msglog_log_bots.
        guild = member.guild
        if guild is None or member.id == self.bot.user.id:
            return
        b, a = before.channel, after.channel
        server_state = (before.mute, before.deaf) != (after.mute, after.deaf)
        if b == a and not server_state:
            return
        if not is_enabled(guild.id, "msglog"):
            return
        cfg = get_config(guild.id)
        if not cfg.get("msglog_voice", 1):
            return
        if member.bot and not cfg.get("msglog_log_bots", 0):
            return
        log_ch = self._log_channel(guild, cfg, "voice")
        if log_ch is None:
            return

        if b == a:             # same channel: server mute / deafen changed
            if a is not None and self._skip_logging(cfg, a.id, log_ch):
                return
            await self._log_server_voice_state(member, before, after, log_ch)
            return

        if b is None:          # joined voice
            if self._skip_logging(cfg, a.id, log_ch):
                return
            title, color, channel = "🔊 Joined voice", COLOR_VOICE, a.mention
        elif a is None:        # left voice
            if self._skip_logging(cfg, b.id, log_ch):
                return
            title, color, channel = "🔇 Left voice", COLOR_LEAVE, b.mention
        else:                  # moved between channels
            if self._skip_logging(cfg, a.id, log_ch) and self._skip_logging(cfg, b.id, log_ch):
                return
            title, color, channel = "🔀 Switched voice", COLOR_VOICE, f"{b.mention} → {a.mention}"

        embed = discord.Embed(title=title, color=color, description=self._member_line(member))
        embed.add_field(name="Channel", value=channel, inline=False)
        embed.set_footer(text=f"User ID {member.id}")
        await self._post(log_ch, "post the voice log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _log_server_voice_state(self, member, before, after, log_ch):
        """Server mute/deafen applied or lifted by a moderator (Quark Pro's
        'see who muted/deafened users' — free here). One embed per event even
        when both flip at once."""
        changes = []
        if before.mute != after.mute:
            changes.append(("🔇 Server muted", "🔈 Server unmuted", after.mute))
        if before.deaf != after.deaf:
            changes.append(("🙉 Server deafened", "👂 Server undeafened", after.deaf))
        rec = await self._who_changed_member(member.guild, member.id)
        by = self._mod_line(rec) if rec else "? (no audit entry found)"
        for on_title, off_title, now_on in changes:
            embed = discord.Embed(title=on_title if now_on else off_title,
                                  color=COLOR_VOICE, description=self._member_line(member))
            if after.channel is not None:
                embed.add_field(name="Channel", value=after.channel.mention, inline=True)
            embed.add_field(name="By", value=by, inline=True)
            if rec and rec.get("reason"):
                embed.add_field(name="Reason", value=_trunc(rec["reason"]), inline=False)
            embed.set_footer(text=f"User ID {member.id}")
            await self._post(log_ch, "post the voice mute/deafen log", embed=embed, allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------- commands
    msglog = app_commands.Group(
        name="msglog", description="Message archive + deletion/edit logging (Manage Server)",
        guild_only=True, default_permissions=discord.Permissions(manage_guild=True))

    # Turning the log ON and choosing its channel is `/setup mod-log`
    # (cogs/setup.py) — one command for it, not two (Paul 12/23).

    # ------------------------------------------------------------- Pro
    def _pro_state_lines(self, guild):
        gid = str(guild.id)
        tier = retention_tier(gid)
        row = _PRO.get(gid)
        lines = []
        if tier == "operator":
            lines.append("🟢 **Operator archive** — unlimited, nothing is swept.")
        elif tier == "pro":
            exp = row.get("expires_ts") if row else None
            until = f"until <t:{int(exp)}:D>" if exp else "no expiry"
            lines.append(f"🟢 **Logging Pro active** ({until}) — text kept for good, "
                         f"files {PRO_MEDIA_DAYS} days ({PRO_MEDIA_MB} MB), identity history, "
                         "`/msglog deleted` + `/msglog history`.")
        else:
            lines.append("🗄️ **Free tier** — deleted/edited message text is kept for good; deleted "
                         f"images recoverable for {RECENT_HOURS}h ({RECENT_MEDIA_MB} MB of files), then swept.")
            if row and not pro_active(gid):
                lines.append(f"⏳ Pro **expired** <t:{int(row['expires_ts'])}:R>. Files are kept "
                             f"{PRO_GRACE_DAYS} more days, then fall back to the {RECENT_HOURS}h window. "
                             f"Renew: {PRO_URL}")
            elif row and pro_active(gid) and not consent_ok(gid):
                # Shouldn't happen since 2026-09-21 — the grant stamps the
                # acceptance — but a pre-removal paid guild can still sit here,
                # and it is OUR side to finish, not something they can fix.
                lines.append("💳 Pro is **paid for** but the archive is not switched on yet — "
                             f"that one is on us. Nudge us at {PRO_URL} and we'll finish it.")
            else:
                lines.append(f"⬆️ **Logging Pro** — {PRO_MEDIA_DAYS} days of deleted images, identity "
                             "history, and the archive searchable by member. Quark Pro keeps 4 "
                             f"weeks. Get it at {PRO_URL} — the retention terms are part of "
                             "checkout, and the archive starts the moment the grant lands.")
        return lines

    @msglog.command(name="pro", description="Logging Pro: what this server has, what it would get.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def pro_cmd(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "⭐ **Logging Pro**\n" + "\n".join(self._pro_state_lines(interaction.guild)),
            ephemeral=True)

    @msglog.command(name="pro-grant",
                    description="Operator: grant/extend/revoke Logging Pro for a server (home guild only).")
    @app_commands.describe(guild_id="Server to grant", days="Days to add from now (0 = no expiry, -1 = revoke)",
                           note="Why (order id, comp, trial…)")
    @app_commands.checks.has_permissions(administrator=True)
    async def pro_grant_cmd(self, interaction: discord.Interaction, guild_id: str,
                            days: int, note: str = ""):
        # Fulfilment is operator-only, from the operator's own guild — this
        # hands out storage on our disk. Same shape as /ai-credit-grant.
        if str(interaction.guild_id) not in OPERATOR_GUILDS:
            await interaction.response.send_message("Operator command — home guild only.", ephemeral=True)
            return
        gid = guild_id.strip()
        if not gid.isdigit():
            await interaction.response.send_message("guild_id must be numeric.", ephemeral=True)
            return
        target = self.bot.get_guild(int(gid))
        gname = target.name if target else None
        now = time.time()
        with self._conn() as c:
            if days < 0:
                c.execute("DELETE FROM archive_pro WHERE guild_id=?", (gid,))
            else:
                cur = c.execute("SELECT expires_ts FROM archive_pro WHERE guild_id=?", (gid,)).fetchone()
                if days == 0:
                    exp = None
                else:
                    # Extend from the current expiry when still active — a
                    # renewal paid early must not eat the days already owned.
                    base = now
                    if cur and cur["expires_ts"] and float(cur["expires_ts"]) > now:
                        base = float(cur["expires_ts"])
                    exp = base + days * 86400
                c.execute(
                    "INSERT INTO archive_pro (guild_id, guild_name, expires_ts, granted_ts, granted_by, note, order_ref)"
                    " VALUES (?,?,?,?,?,?,NULL)"
                    " ON CONFLICT(guild_id) DO UPDATE SET guild_name=COALESCE(excluded.guild_name, guild_name),"
                    " expires_ts=excluded.expires_ts, granted_ts=excluded.granted_ts,"
                    " granted_by=excluded.granted_by, note=excluded.note",
                    (gid, gname, exp, now, str(interaction.user), note or None))
                # The terms are agreed at CHECKOUT (Paul, 2026-09-21: "let them
                # just do it when they purchase it"), so the grant that fulfils
                # the purchase is what records the acceptance — there is no
                # `/msglog accept-terms` any more. revoked_ts is cleared so a
                # re-purchase after a purge licenses the archive again, and the
                # version stamped is the one the checkout showed.
                c.execute(
                    "INSERT INTO archive_consent"
                    " (guild_id, guild_name, uid, username, accepted_ts, version, revoked_ts)"
                    " VALUES (?,?,?,?,?,?,NULL)"
                    " ON CONFLICT(guild_id) DO UPDATE SET"
                    " guild_name=COALESCE(excluded.guild_name, guild_name),"
                    " uid=excluded.uid, username=excluded.username,"
                    " accepted_ts=excluded.accepted_ts, version=excluded.version,"
                    " revoked_ts=NULL",
                    (gid, gname, str(interaction.user.id),
                     f"purchase ({note})" if note else "purchase", now, TERMS_VERSION))
        self._load_pro()
        self._load_consent()
        if days < 0:
            await interaction.response.send_message(
                f"🗑️ Pro revoked for `{gid}`{f' ({gname})' if gname else ''}. Its archive is kept "
                f"{PRO_GRACE_DAYS} days, then swept to the free window.", ephemeral=True)
            return
        row = _PRO.get(gid) or {}
        exp = row.get("expires_ts")
        until = f"until <t:{int(exp)}:D>" if exp else "no expiry"
        state = ("archive ON (terms v%d recorded with the purchase)" % TERMS_VERSION
                 if consent_ok(gid) else
                 "⚠️ acceptance NOT recorded — the archive stays on the free window; re-run this grant")
        await interaction.response.send_message(
            f"⭐ Pro granted to `{gid}`{f' ({gname})' if gname else ''} — {until}. {state}.",
            ephemeral=True)
        # Tell the server: the admin who paid is not necessarily the one
        # reading the log channel.
        if target is not None:
            cfg = get_config(target.id)
            log_ch = self._log_channel(target, cfg)
            if log_ch is not None:
                try:
                    embed = discord.Embed(title="⭐ Logging Pro is active on this server",
                                          color=COLOR_EDIT,
                                          description="\n".join(self._pro_state_lines(target)))
                    await self._post(log_ch, "post the Logging Pro notice", embed=embed, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass

    # `/msglog terms`, `/msglog accept-terms` and `/msglog revoke-terms` were
    # REMOVED 2026-09-21 (Paul: "let them just do it when they purchase it.
    # remove the commands"). Acceptance is taken at checkout and stamped by
    # `/msglog pro-grant`; TERMS_TEXT above is the wording that flow must show.
    # `_purge_guild` below is now operator-only — no command calls it, so a
    # purge-on-request is a deliberate act, not something a remote admin can
    # fire to erase the record of their own purges.
    # identity_events kinds that are ABOUT a person (what they were called, what
    # they looked like) rather than about what happened to them. A content-only
    # purge drops these and keeps the action kinds (timeout/kick/ban/roles/
    # join/leave) — those are the record of what the bot and the mods did.
    _IDENTITY_PERSONAL_KINDS = ("nick", "username", "global_name", "avatar")

    def _purge_guild(self, gid, content_only=False):
        """Delete what the archive holds for one guild.

        Default: every row and cached file. `content_only=True` (the blocklist
        purge, Paul 9/27: "not purge all records just the bad ones so we can
        keep bug tracking alive") drops what was SAID and WHO people were —
        messages, edits, media, personal identity rows — and keeps the
        operational record: command_log, the structural guild_events ledger,
        and identity rows for actions (timeout/kick/ban/roles/join/leave).

        Blocking on purpose — the caller runs it off the event loop. Media files
        are named by message id, so the ids have to be read before the rows go.
        """
        counts = {"messages": 0, "edits": 0, "identity": 0, "events": 0, "commands": 0, "files": 0}
        with self._conn() as c:
            ids = [r[0] for r in c.execute("SELECT message_id FROM messages WHERE guild_id=?", (gid,))]
            counts["edits"] = c.execute("DELETE FROM edits WHERE guild_id=?", (gid,)).rowcount
            if not content_only:
                counts["events"] = c.execute("DELETE FROM guild_events WHERE guild_id=?", (gid,)).rowcount
                c.execute("DELETE FROM channel_moves WHERE guild_id=?", (gid,))
                c.execute("DELETE FROM channel_categories WHERE guild_id=?", (gid,))
                counts["commands"] = c.execute("DELETE FROM command_log WHERE guild_id=?", (gid,)).rowcount
            counts["messages"] = c.execute("DELETE FROM messages WHERE guild_id=?", (gid,)).rowcount
            if content_only:
                marks = ",".join("?" * len(self._IDENTITY_PERSONAL_KINDS))
                counts["identity"] = c.execute(
                    f"DELETE FROM identity_events WHERE guild_id=? AND kind IN ({marks})",
                    (gid, *self._IDENTITY_PERSONAL_KINDS)).rowcount
            else:
                counts["identity"] = c.execute("DELETE FROM identity_events WHERE guild_id=?",
                                               (gid,)).rowcount
            # A requested purge takes the hash/metadata index with it too —
            # "delete everything held for this server" means everything.
            c.execute("DELETE FROM media_index WHERE guild_id=?", (gid,))
            # Avatar blobs are shared across guilds by design (one picture, one
            # row) — drop only those no surviving identity row still points at.
            c.execute("DELETE FROM avatar_blobs WHERE uid NOT IN"
                      " (SELECT DISTINCT uid FROM identity_events)")
        for mid in ids:
            for p in glob.glob(os.path.join(MEDIA_DIR, f"{mid}_*")):  # legacy flat layout
                try:
                    os.remove(p)
                    counts["files"] += 1
                except OSError:
                    pass
        gdir = self._media_dir(gid)
        if os.path.isdir(gdir):
            for p in glob.glob(os.path.join(gdir, "*")):
                if self._remove_media_file(p):
                    counts["files"] += 1
            try:
                os.rmdir(gdir)
            except OSError:
                pass
        self._guild_bytes.pop(gid, None)
        return counts

    @msglog.command(name="disable", description="Turn off archiving + logging.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def disable_cmd(self, interaction: discord.Interaction):
        set_config(interaction.guild.id, msglog_enabled=0)
        await interaction.response.send_message(
            "⏸️ Message log disabled — no archiving or logging. Existing archive kept.",
            ephemeral=True)

    @msglog.command(name="ignore", description="Toggle a channel out of delete/edit LOGGING (still archived).")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def ignore_cmd(self, interaction: discord.Interaction, channel: discord.TextChannel):
        cfg = get_config(interaction.guild.id)
        ignored = [str(x) for x in cfg.get("msglog_ignore_channels") or []]
        if str(channel.id) in ignored:
            ignored.remove(str(channel.id))
            verb = "▶️ logging again"
        else:
            ignored.append(str(channel.id))
            verb = "🔇 no longer logged (still archived)"
        set_config(interaction.guild.id, msglog_ignore_channels=ignored)
        await interaction.response.send_message(f"{channel.mention}: {verb}.", ephemeral=True)

    @msglog.command(name="media-channel",
                    description="Route deleted-media re-posts to a separate channel (e.g. 18+ staff only).")
    @app_commands.describe(channel="Destination for media re-posts; omit to attach media to the log embeds again")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def media_channel_cmd(self, interaction: discord.Interaction,
                                channel: discord.TextChannel = None):
        set_config(interaction.guild.id,
                   msglog_media_channel_id=str(channel.id) if channel else None)
        await interaction.response.send_message(
            f"🖼️ Deleted-media re-posts now go to {channel.mention}; the text log embeds "
            f"reference them there." if channel else
            "🖼️ Media routing cleared — deleted media attaches to the log embeds again.",
            ephemeral=True)

    @msglog.command(name="voice", description="Toggle voice channel join/leave/move logging on or off.")
    @app_commands.describe(enabled="On = log voice join/leave/switch to the mod-log")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def voice_cmd(self, interaction: discord.Interaction, enabled: bool):
        set_config(interaction.guild.id, msglog_voice=1 if enabled else 0)
        await interaction.response.send_message(
            f"🔊 Voice logging **{'on' if enabled else 'off'}** — "
            + ("join/leave/switch events post to the mod-log."
               if enabled else "voice movement is no longer logged."),
            ephemeral=True)

    @msglog.command(name="names", description="Toggle nickname/username logging on or off.")
    @app_commands.describe(enabled="On = log nickname, username and display-name changes")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def names_cmd(self, interaction: discord.Interaction, enabled: bool):
        set_config(interaction.guild.id, msglog_names=1 if enabled else 0)
        await interaction.response.send_message(
            f"🪪 Name logging **{'on' if enabled else 'off'}** — "
            + ("nickname, username and display-name changes post to the mod-log."
               if enabled else "these changes are no longer posted."
                               " (The identity ledger keeps recording regardless.)"),
            ephemeral=True)

    @msglog.command(name="history", description="Every recorded name, timeout and lifecycle event for a user ID.")
    @app_commands.describe(user_id="Numeric user ID — works for users who already left or deleted their account")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def history_cmd(self, interaction: discord.Interaction, user_id: str):
        uid = "".join(ch for ch in user_id if ch.isdigit())
        if not uid:
            await interaction.response.send_message("Give me a numeric user ID.", ephemeral=True)
            return
        with self._conn() as c:
            rows = list(c.execute(
                "SELECT ts, kind, username, before, after, by_name, reason FROM identity_events"
                " WHERE uid=? AND guild_id=? ORDER BY ts DESC LIMIT 40",
                (uid, str(interaction.guild.id))))
        if not rows:
            await interaction.response.send_message(
                f"No identity events recorded for `{uid}`.", ephemeral=True)
            return
        lines = []
        for r in rows:
            when = f"<t:{int(r['ts'])}:f>"
            bit = f"{when} · **{r['kind']}**"
            if r["before"] or r["after"]:
                bit += f" · {_plain(r['before']) or '∅'} → {_plain(r['after']) or '∅'}"
            if r["by_name"]:
                bit += f" · by {_plain(r['by_name'])}"
            if r["reason"]:
                bit += f" · _{_plain(r['reason'])[:60]}_"
            lines.append(bit)
        embed = discord.Embed(
            title=f"🪪 Identity history — {rows[0]['username'] or uid}",
            color=COLOR_ROLE, description=_trunc("\n".join(lines), 4000))
        embed.set_footer(text=f"User ID {uid} · {len(rows)} event(s)")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @msglog.command(name="automod", description="Toggle AutoMod block + rule-change logging.")
    @app_commands.describe(enabled="On = log what AutoMod blocks and any rule changes")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def automod_cmd(self, interaction: discord.Interaction, enabled: bool):
        set_config(interaction.guild.id, msglog_automod=1 if enabled else 0)
        await interaction.response.send_message(
            f"🛡️ AutoMod logging **{'on' if enabled else 'off'}** — "
            + ("blocked content and rule changes post to the mod-log. Blocked messages "
               "exist nowhere else: they are never created, so the archive never sees them."
               if enabled else "AutoMod activity is no longer logged."),
            ephemeral=True)

    @msglog.command(name="audit", description="Server-change ledger: roles, channels, permissions, emoji, AutoMod rules, member roles.")
    @app_commands.describe(
        kind="Filter by kind (default: everything)",
        target_id="Only events about this role/channel/member/emoji ID",
        limit="How many (1–40, default 25)")
    @app_commands.choices(kind=[
        app_commands.Choice(name="roles (create/delete/edit)", value="role"),
        app_commands.Choice(name="channels (create/delete/edit/move)", value="channel"),
        app_commands.Choice(name="channel permissions", value="overwrite"),
        app_commands.Choice(name="member role changes", value="member_roles"),
        app_commands.Choice(name="emoji", value="emoji"),
        app_commands.Choice(name="stickers", value="sticker"),
        app_commands.Choice(name="AutoMod rules", value="automod_rule"),
        app_commands.Choice(name="invites (create/delete)", value="invite"),
        app_commands.Choice(name="webhooks", value="webhook"),
        app_commands.Choice(name="reactions removed", value="reaction"),
    ])
    @app_commands.checks.has_permissions(manage_guild=True)
    async def audit_cmd(self, interaction: discord.Interaction, kind: str = None,
                        target_id: str = None, limit: int = 25):
        """The text twin of Discord's audit log, except it never forgets inside
        the archive window and survives a purge of the log channel."""
        limit = max(1, min(40, limit))
        tid = "".join(ch for ch in (target_id or "") if ch.isdigit()) or None
        q = ("SELECT ts, kind, action, target_type, target_id, target_name, by_name, reason, summary"
             " FROM guild_events WHERE guild_id=?")
        args = [str(interaction.guild.id)]
        if kind:
            q += " AND kind=?"; args.append(kind)
        if tid:
            q += " AND target_id=?"; args.append(tid)
        q += " ORDER BY ts DESC LIMIT ?"; args.append(limit)
        with self._conn() as c:
            rows = list(c.execute(q, args))
        if not rows:
            await interaction.response.send_message(
                "Nothing in the server-change ledger for that filter.", ephemeral=True)
            return
        lines = []
        for r in rows:
            bit = f"<t:{int(r['ts'])}:f> · **{r['kind']} {r['action']}**"
            if r["target_name"]:
                bit += f" · {_plain(str(r['target_name']))}"
            if r["target_id"]:
                bit += f" (`{r['target_id']}`)"
            if r["by_name"]:
                bit += f" · by {_plain(r['by_name'])}"
            if r["reason"]:
                bit += f" · _{_plain(r['reason'])[:60]}_"
            detail = [l for l in (r["summary"] or "").split("\n")[1:] if l.strip()]
            if detail:
                bit += "\n> " + _trunc(_plain(" · ".join(detail)), 300)
            lines.append(bit)
        embed = discord.Embed(title="📒 Server-change ledger", color=COLOR_ROLE,
                              description=_trunc("\n".join(lines), 4000))
        tier = self._pro_state_lines(interaction.guild)[0].split(" — ")[0]
        embed.set_footer(text=f"{len(rows)} event(s) · retention: {_plain(tier).strip('*🟢🕐 ')}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @msglog.command(name="commands", description="Who ran which slash commands — including denied ones.")
    @app_commands.describe(
        user_id="Only this user's commands",
        command="Only this command (e.g. msglog audit)",
        denied="Only denied/failed invocations",
        limit="How many (1–40, default 25)")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def commands_cmd(self, interaction: discord.Interaction, user_id: str = None,
                           command: str = None, denied: bool = False, limit: int = 25):
        """The record Discord doesn't keep. A run of ⛔ rows across many
        different commands from one member is someone mapping the bot."""
        limit = max(1, min(40, limit))
        uid = "".join(ch for ch in (user_id or "") if ch.isdigit()) or None
        q = ("SELECT ts, channel_id, user_id, user_name, command, options, ok, error"
             " FROM command_log WHERE guild_id=?")
        args = [str(interaction.guild.id)]
        if uid:
            q += " AND user_id=?"; args.append(uid)
        if command:
            q += " AND command LIKE ?"; args.append(command.strip().lstrip("/") + "%")
        if denied:
            q += " AND ok=0"
        q += " ORDER BY ts DESC LIMIT ?"; args.append(limit)
        with self._conn() as c:
            rows = list(c.execute(q, args))
        if not rows:
            await interaction.response.send_message(
                "No slash-command records for that filter.", ephemeral=True)
            return
        lines = []
        for r in rows:
            mark = "✅" if r["ok"] else f"⛔ {r['error'] or 'error'}"
            bit = (f"<t:{int(r['ts'])}:f> · `/{r['command']}` · {_plain(r['user_name'] or '?')}"
                   f" (`{r['user_id']}`) · {mark}")
            if r["channel_id"]:
                bit += f" · <#{r['channel_id']}>"
            if r["options"]:
                bit += "\n> " + _trunc(_plain(r["options"]), 200)
            lines.append(bit)
        embed = discord.Embed(title="⌨️ Slash-command log", color=COLOR_ROLE,
                              description=_trunc("\n".join(lines), 4000))
        tier = self._pro_state_lines(interaction.guild)[0].split(" — ")[0]
        embed.set_footer(text=f"{len(rows)} invocation(s) · retention: {_plain(tier).strip('*🟢🕐 ')}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @msglog.command(name="forget", description="Erase all identity records + stored avatars for a user ID.")
    @app_commands.describe(user_id="Numeric user ID to erase from the identity ledger")
    @app_commands.checks.has_permissions(administrator=True)
    async def forget_cmd(self, interaction: discord.Interaction, user_id: str):
        """Right-to-erasure path. The ledger holds names and profile PICTURES,
        and this server skews young — an under-age purge (or any 'delete my
        data' request) has to be one command, not a hand-written DELETE."""
        uid = "".join(ch for ch in user_id if ch.isdigit())
        if not uid:
            await interaction.response.send_message("Give me a numeric user ID.", ephemeral=True)
            return
        # Scope: a server admin erases THEIR server's records. Only the operator's
        # own guilds purge a user everywhere (the under-age / right-to-be-forgotten
        # case) — before 8/23 this deleted across every guild, which let any
        # remote admin wipe the home ledger for a user.
        gid = str(interaction.guild.id)
        everywhere = gid in OPERATOR_GUILDS
        with self._conn() as c:
            if everywhere:
                ev = c.execute("DELETE FROM identity_events WHERE uid=?", (uid,)).rowcount
            else:
                ev = c.execute("DELETE FROM identity_events WHERE uid=? AND guild_id=?",
                               (uid, gid)).rowcount
            # member role add/removes are the uid's rows in the guild ledger too
            if everywhere:
                ev += c.execute("DELETE FROM guild_events WHERE target_type='member' AND target_id=?",
                                (uid,)).rowcount
            else:
                ev += c.execute("DELETE FROM guild_events WHERE target_type='member' AND target_id=?"
                                " AND guild_id=?", (uid, gid)).rowcount
            # and the commands they ran
            if everywhere:
                ev += c.execute("DELETE FROM command_log WHERE user_id=?", (uid,)).rowcount
            else:
                ev += c.execute("DELETE FROM command_log WHERE user_id=? AND guild_id=?",
                                (uid, gid)).rowcount
            # only drop blobs this uid alone owns — a shared/default asset hash
            # could belong to someone else's history too
            av = c.execute(
                "DELETE FROM avatar_blobs WHERE uid=? AND hash NOT IN"
                " (SELECT after FROM identity_events WHERE after IS NOT NULL)", (uid,)).rowcount
        # Conduct record + evidence files live in their own store; a purge that
        # leaves them behind is the "survives a purge everyone thought was
        # complete" hole. Same scope rule.
        try:
            from utils import conduct as conduct_store
            cr = conduct_store.forget_user(uid, None if everywhere else gid)
            conduct_line = (f" Conduct: **{cr['entries']}** entr{'y' if cr['entries'] == 1 else 'ies'}, "
                            f"**{cr['files']}** evidence file(s).")
        except Exception as e:  # the cog may not be loaded on this deployment
            conduct_line = f" Conduct record not purged ({type(e).__name__})."
        scope = "everywhere (operator)" if everywhere else "in this server"
        await interaction.response.send_message(
            f"🧹 Erased **{ev}** identity event(s) and **{av}** stored avatar(s) for `{uid}` {scope}."
            f"{conduct_line}\nMessage archive is untouched — purge that separately if needed.",
            ephemeral=True)

    @msglog.command(name="roles", description="Toggle role-change logging on or off.")
    @app_commands.describe(enabled="On = log member role add/remove + role create/delete/edit")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def roles_cmd(self, interaction: discord.Interaction, enabled: bool):
        set_config(interaction.guild.id, msglog_roles=1 if enabled else 0)
        await interaction.response.send_message(
            f"🎭 Role logging **{'on' if enabled else 'off'}** — "
            + ("member role changes (with who) + role create/delete/edit post to the mod-log. "
               "Changes made by this bot itself (level roles, role menus, quarantine) are not logged."
               if enabled else "role changes are no longer logged."),
            ephemeral=True)

    @msglog.command(name="channels", description="Toggle channel-change logging on or off.")
    @app_commands.describe(enabled="On = log channel create/delete/edit + permission-overwrite changes")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def channels_cmd(self, interaction: discord.Interaction, enabled: bool):
        set_config(interaction.guild.id, msglog_channels=1 if enabled else 0)
        await interaction.response.send_message(
            f"🔐 Channel logging **{'on' if enabled else 'off'}** — "
            + ("channel create/delete/edit + permission-overwrite changes (with who) "
               "post to the mod-log, including changes made through this bot."
               if enabled else "channel changes are no longer logged."),
            ephemeral=True)

    @msglog.command(name="expressions", description="Toggle emoji/sticker create/delete/edit logging on or off.")
    @app_commands.describe(enabled="On = log custom emoji + sticker changes, with the image grabbed on deletion")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def expressions_cmd(self, interaction: discord.Interaction, enabled: bool):
        set_config(interaction.guild.id, msglog_expressions=1 if enabled else 0)
        await interaction.response.send_message(
            f"😀 Expression logging **{'on' if enabled else 'off'}** — "
            + ("custom emoji + sticker create/delete/edit (with who) post to the mod-log; "
               "deleted ones get their image re-posted so it isn't lost."
               if enabled else "emoji/sticker changes are no longer logged."),
            ephemeral=True)

    @msglog.command(name="status", description="Archive totals + configuration.")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def status_cmd(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        self._flush()
        gid = str(interaction.guild.id)
        with self._conn() as c:
            total = c.execute("SELECT COUNT(*) FROM messages WHERE guild_id=?", (gid,)).fetchone()[0]
            deleted = c.execute("SELECT COUNT(*) FROM messages WHERE guild_id=? AND deleted_ts IS NOT NULL",
                                (gid,)).fetchone()[0]
            edits = c.execute("SELECT COUNT(*) FROM edits WHERE guild_id=?", (gid,)).fetchone()[0]
            gevents = c.execute("SELECT COUNT(*) FROM guild_events WHERE guild_id=?", (gid,)).fetchone()[0]
            span = c.execute("SELECT MIN(created_ts), MAX(created_ts) FROM messages WHERE guild_id=?",
                             (gid,)).fetchone()
        # This guild's own files only — the shared cache total is the operator's business.
        gdir = self._media_dir(interaction.guild.id)
        n_files, n_bytes = 0, 0
        try:
            for e in os.scandir(gdir):
                if e.is_file():
                    n_files += 1
                    n_bytes += e.stat().st_size
        except OSError:
            pass
        if str(interaction.guild.id) in ARCHIVE_GUILDS:  # operator: include the legacy flat cache
            try:
                for e in os.scandir(MEDIA_DIR):
                    if e.is_file():
                        n_files += 1
                        n_bytes += e.stat().st_size
            except OSError:
                pass
        cfg = get_config(interaction.guild.id)
        target = cfg.get("msglog_channel_id") or cfg.get("modlog_channel_id")
        db_mb = os.path.getsize(DB_PATH) / 1e6 if os.path.exists(DB_PATH) else 0
        tier = self._pro_state_lines(interaction.guild)[0]
        lines = [
            f"{'🟢 ON' if cfg.get('msglog_enabled') else '🔴 OFF'} · log → "
            + (f"<#{target}>" if target else "*none*"),
            tier,
            f"**{total:,}** messages archived"
            + (f" (<t:{int(span[0])}:d> → <t:{int(span[1])}:d>)" if span and span[0] else ""),
            f"**{deleted:,}** deletions · **{edits:,}** edits recorded · "
            f"**{gevents:,}** server changes in the ledger (`/msglog audit`)",
            f"Members: {'🟢' if cfg.get('msglog_members', 1) else '🔴'} · "
            f"Voice: {'🟢' if cfg.get('msglog_voice', 1) else '🔴'} · "
            f"Roles: {'🟢' if cfg.get('msglog_roles', 1) else '🔴'} · "
            f"Names: {'🟢' if cfg.get('msglog_names', 1) else '🔴'} · "
            f"Avatars: {'🟢' if cfg.get('msglog_avatars', 1) else '🔴'} · "
            f"Timeouts: {'🟢' if cfg.get('msglog_timeouts', 1) else '🔴'} · "
            f"AutoMod: {'🟢' if cfg.get('msglog_automod', 1) else '🔴'} · "
            f"Channels: {'🟢' if cfg.get('msglog_channels', 1) else '🔴'} · "
            f"Expressions: {'🟢' if cfg.get('msglog_expressions', 1) else '🔴'} · "
            f"Reorders: {'🟢' if cfg.get('msglog_reorders', 1) else '🔴'} · "
            f"Reactions: {'🟢' if cfg.get('msglog_reactions', 0) else '🔴'} · "
            f"Invites: {'🟢' if cfg.get('msglog_invites', 1) else '🔴'} · "
            f"Webhooks: {'🟢' if cfg.get('msglog_webhooks', 1) else '🔴'}",
        ]
        gcap = guild_media_cap_bytes(interaction.guild.id)
        if gcap is None:
            lines.append(
                f"Media cache: **{n_files}** files, {n_bytes/1e6:.1f} MB "
                f"(≤{cfg.get('msglog_media_max_mb')} MB/file, {cfg.get('msglog_media_days')}d "
                f"retention, {MEDIA_CAP_GB}GB cap) · DB: {db_mb:.1f} MB")
        else:
            lines.append(
                f"Files held: **{n_files}** ({n_bytes/1e6:.1f} of {gcap/1e6:.0f} MB, "
                f"≤{cfg.get('msglog_media_max_mb')} MB/file)")
        ignored = cfg.get("msglog_ignore_channels") or []
        if ignored:
            lines.append("Ignored: " + " ".join(f"<#{i}>" for i in ignored))
        await interaction.followup.send("📜 **Message log**\n" + "\n".join(lines), ephemeral=True)

    @msglog.command(name="deleted", description="A user's recently deleted messages, from the archive.")
    @app_commands.describe(user="Whose deleted messages", limit="How many (default 10, max 25)")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def deleted_cmd(self, interaction: discord.Interaction, user: discord.User,
                          limit: app_commands.Range[int, 1, 25] = 10):
        await interaction.response.defer(ephemeral=True, thinking=True)
        self._flush()
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM messages WHERE guild_id=? AND author_id=? AND deleted_ts IS NOT NULL "
                "ORDER BY deleted_ts DESC LIMIT ?",
                (str(interaction.guild.id), str(user.id), limit)).fetchall()
        if not rows:
            await interaction.followup.send(f"No archived deletions for {user.mention}.", ephemeral=True)
            return
        lines = []
        for r in rows:
            by = f" · deleted by **{r['deleted_by_name']}**" if r["deleted_by"] else ""
            kind = {"bulk": " · bulk", "mod": ""}.get(r["delete_kind"] or "", "")
            txt = r["content"]
            if not txt:
                st = parse_stickers(r["stickers"])
                pm = parse_json_obj(r["poll"])
                fw = parse_json_obj(r["forward"])
                if st:
                    txt = f"[sticker: {', '.join(s['name'] for s in st)}]"
                elif pm:
                    txt = f"[poll: {format_poll(pm, joiner=' | ')}]"
                elif fw:
                    txt = f"[forwarded: {fw.get('content') or ''}]"
                else:
                    txt = "*no text*"
            lines.append(f"<t:{int(r['deleted_ts'])}:R> in <#{r['channel_id']}>{by}{kind}\n"
                         f"> {_trunc(txt, 150)}")
        embed = discord.Embed(title=f"🗑️ Deleted messages — {user}",
                              description=_trunc("\n".join(lines), 4000), color=COLOR_SELF_DELETE)
        await interaction.followup.send(embed=embed, ephemeral=True)


async def setup(bot):
    await bot.add_cog(ModLog(bot))
