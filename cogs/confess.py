"""/confess — post a message without your name on it; the author goes to an
administrators-only log channel.

Paul, 2026-12-05: "/confess and it posts an anonymous message. and logs the
author into #confession which is limited to administrators (admin perm
checked)".

How it holds together:

  * The member's reply is ephemeral and the confession itself is a plain
    `channel.send` from the bot — never the interaction response, which would
    print "X used /confess" above it.
  * The author is written to the log channel FIRST. If that fails, nothing is
    posted: there is never an anonymous message in the server without a record
    of who wrote it. If the public post then fails, the log entry is marked
    "not posted".
  * "Admin perm checked": before every confession the cog looks at who can
    VIEW the log channel. If @everyone, any role without Administrator, or any
    member without Administrator can see it, /confess refuses until that is
    fixed — an author must never land in a channel mods or members can read.
    The bot itself (its member overwrite / its own integration role) is the
    one exception. The bot never edits the channel's permissions — the owner
    adds it, or it stays out.
  * No fallback to the mod-log channels. Every other log in this bot falls
    back own → mod logs → security log; this one must not, because moderators
    read those. No admin log channel = /confess is off.
  * Links are refused (a bot-posted link skips AutoMod and LinkGuard) and
    nothing in a confession can ping: it is an embed, sent with
    AllowedMentions.none().
  * Members are told, in the command description and in the confirmation,
    that administrators can see who wrote it.

The only thing stored is a per-server counter (`confess.db`) so confessions
are numbered and an admin can match a log entry to a post. No author, no text.

Config keys (utils/security_config.DEFAULTS, mirrored in the dashboard):
  confess_enabled, confess_log_channel_id, confess_channel_id,
  confess_cooldown_sec
"""
import os
import re
import sqlite3
import sys
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils.security_config import get_config  # noqa: E402

MAX_MESSAGE = 1500
COOLDOWN_SEC_DEFAULT = 5
COOLDOWN_SEC_MAX = 86400
DB_PATH = os.environ.get(
    "CONFESS_DB",
    os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "confess.db")),
)

_LINK_RE = re.compile(r"https?://|www\.|discord(?:app)?\.(?:gg|com/invite)", re.I)


# ── pure helpers (tests/test_confess.py) ─────────────────────────────────────
def _int_or_none(raw) -> Optional[int]:
    """A channel id as an int, or None. Blank or junk reads as 'not set' —
    never raises inside a command, never becomes a channel by accident."""
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return v if v > 0 else None


def enabled(cfg) -> bool:
    v = cfg.get("confess_enabled")
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "no", "off")
    return bool(v)


def log_channel_id(cfg) -> Optional[int]:
    return _int_or_none(cfg.get("confess_log_channel_id"))


def post_channel_id(cfg) -> Optional[int]:
    return _int_or_none(cfg.get("confess_channel_id"))


def cooldown_seconds(cfg) -> int:
    """Seconds a member waits between confessions. Dashboard-set (Paul,
    2026-12-05: "do like 5 seconds … should be configurable as well"), read
    on every use so a change needs no restart. 0 = no wait. Blank or junk
    falls back to the default rather than to 'no limit'."""
    raw = cfg.get("confess_cooldown_sec")
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        return COOLDOWN_SEC_DEFAULT
    return max(0, min(COOLDOWN_SEC_MAX, v))


def cooldown_left(last_ts, cooldown_sec, now=None) -> float:
    """Seconds until this member may confess again; 0 when they may now."""
    if not last_ts or cooldown_sec <= 0:
        return 0.0
    now = time.time() if now is None else now
    return max(0.0, last_ts + cooldown_sec - now)


def has_link(text) -> bool:
    return bool(_LINK_RE.search(text or ""))


def _own_bot_role(role, me) -> bool:
    tags = getattr(role, "tags", None)
    return bool(getattr(role, "managed", False) and tags is not None
                and getattr(tags, "bot_id", None) == me.id)


def non_admin_viewers(channel, guild) -> list:
    """Names of everything that can VIEW `channel` without holding
    Administrator. Empty list = the channel is administrators-only.

    Roles are judged with the channel's overwrites applied; member overwrites
    are judged on the member's server permissions. The bot's own member
    overwrite and its own integration role are skipped — it has to be in the
    channel to write the log."""
    me = guild.me
    if channel.permissions_for(guild.default_role).view_channel:
        return ["@everyone"]
    out = []
    for role in guild.roles:
        if role.id == guild.default_role.id or role.permissions.administrator:
            continue
        if _own_bot_role(role, me):
            continue
        if channel.permissions_for(role).view_channel:
            out.append("@" + role.name)
    for target, ow in channel.overwrites.items():
        perms = getattr(target, "guild_permissions", None)
        if perms is None:            # a role — handled above
            continue
        if target.id == me.id or perms.administrator:
            continue
        if ow.view_channel:
            out.append(str(target))
    return out


def public_embed(number, text) -> discord.Embed:
    e = discord.Embed(title=f"Anonymous confession #{number}",
                      description=(text or "").strip()[:MAX_MESSAGE],
                      color=0x2B2D31)
    e.set_footer(text="/confess to post your own · administrators can see who wrote each one")
    return e


def log_embed(number, author, text, channel_mention, jump_url=None, failed=False) -> discord.Embed:
    e = discord.Embed(title=f"Confession #{number}" + (" — NOT POSTED" if failed else ""),
                      description=(text or "").strip()[:MAX_MESSAGE],
                      color=0xED4245 if failed else 0x5865F2)
    e.add_field(name="Author", value=f"{author.mention} · `{author}` · `{author.id}`", inline=False)
    e.add_field(name="Channel", value=channel_mention, inline=True)
    if jump_url:
        e.add_field(name="Post", value=f"[jump]({jump_url})", inline=True)
    return e


# ── counter ──────────────────────────────────────────────────────────────────
def next_number(guild_id, db=None) -> int:
    """Bump and return this server's confession counter. Holds a number, never
    an author or a word of the text."""
    c = sqlite3.connect(db or DB_PATH, timeout=30, isolation_level=None)
    try:
        c.execute("CREATE TABLE IF NOT EXISTS confess_counter ("
                  "guild_id TEXT PRIMARY KEY, n INTEGER NOT NULL)")
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO confess_counter(guild_id, n) VALUES (?, 1) "
                  "ON CONFLICT(guild_id) DO UPDATE SET n = n + 1", (str(guild_id),))
        n = c.execute("SELECT n FROM confess_counter WHERE guild_id=?",
                      (str(guild_id),)).fetchone()[0]
        c.execute("COMMIT")
        return int(n)
    finally:
        c.close()


def _can_post(channel, member) -> bool:
    p = channel.permissions_for(member)
    send = p.send_messages_in_threads if isinstance(channel, discord.Thread) else p.send_messages
    return bool(p.view_channel and send)


class Confess(commands.Cog):
    """Anonymous confessions with an administrators-only author log."""

    def __init__(self, bot):
        self.bot = bot
        self._last = {}     # (guild_id, user_id) -> ts of their last confession (in-memory)

    @app_commands.command(
        name="confess",
        description="Post a message without your name on it (administrators can see who wrote it)")
    @app_commands.describe(message="What you want to say — no links")
    @app_commands.guild_only()
    async def confess(self, interaction: discord.Interaction,
                      message: app_commands.Range[str, 1, MAX_MESSAGE]):
        guild, user = interaction.guild, interaction.user
        is_admin = user.guild_permissions.administrator
        cfg = get_config(guild.id)

        async def refuse(text):
            await interaction.response.send_message(
                text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

        log_id = log_channel_id(cfg)
        if not enabled(cfg) or log_id is None:
            await refuse("Confessions aren't set up here. An administrator can turn them on "
                         "and pick the admin log channel on the dashboard — **Confessions** card.")
            return
        log_ch = guild.get_channel(log_id)
        if not isinstance(log_ch, discord.TextChannel):
            await refuse("Confessions are paused: the admin log channel is gone. An administrator "
                         "needs to pick another one on the dashboard (**Confessions** card).")
            return
        mine = log_ch.permissions_for(guild.me)
        if not (mine.view_channel and mine.send_messages and mine.embed_links):
            await refuse("Confessions are paused: I can't write to the admin log channel."
                         + (f" Give me View, Send Messages and Embed Links in {log_ch.mention}."
                            if is_admin else " An administrator needs to fix that."))
            return
        leaks = non_admin_viewers(log_ch, guild)
        if leaks:
            detail = ""
            if is_admin:
                shown = ", ".join(leaks[:8]) + (f" and {len(leaks) - 8} more" if len(leaks) > 8 else "")
                detail = (f" {log_ch.mention} can be seen by: {shown}. Remove their View Channel "
                          "there (or pick another channel) and it works again.")
            await refuse("Confessions are paused: the author log isn't limited to administrators."
                         + (detail or " An administrator needs to fix that."))
            return

        post_id = post_channel_id(cfg)
        if post_id is not None:
            target = guild.get_channel(post_id)
            if target is None:
                await refuse("Confessions are paused: the confessions channel is gone. An "
                             "administrator needs to pick another one on the dashboard.")
                return
        else:
            target = interaction.channel
            if not _can_post(target, user):
                await refuse("You can't post in this channel, so you can't confess here either.")
                return
        if target.id == log_ch.id:
            await refuse("This is the admin log channel — confess somewhere members can read it.")
            return
        if not _can_post(target, guild.me) or not target.permissions_for(guild.me).embed_links:
            await refuse(f"I can't post in {target.mention} (I need Send Messages and Embed Links).")
            return
        if has_link(message):
            await refuse("Confessions can't contain links.")
            return

        key = (guild.id, user.id)
        left = cooldown_left(self._last.get(key), cooldown_seconds(cfg))
        if left > 0:
            await refuse(f"Easy — try again in {max(1, round(left))}s.")
            return
        if len(self._last) > 5000:      # drop stale entries; nothing here outlives a day
            cutoff = time.time() - COOLDOWN_SEC_MAX
            self._last = {k: t for k, t in self._last.items() if t > cutoff}
        self._last[key] = time.time()

        await interaction.response.defer(ephemeral=True)
        none = discord.AllowedMentions.none()
        try:
            number = next_number(guild.id)
            log_msg = await log_ch.send(
                embed=log_embed(number, user, message, target.mention), allowed_mentions=none)
        except Exception as e:  # noqa: BLE001 — no author record → no anonymous post
            print(f"[confess] log write failed in {guild.id}: {type(e).__name__}: {e}")
            await interaction.followup.send(
                "That didn't go through — nothing was posted. Try again in a moment.", ephemeral=True)
            return
        try:
            post = await target.send(embed=public_embed(number, message), allowed_mentions=none)
        except Exception as e:  # noqa: BLE001
            print(f"[confess] post failed in {guild.id}: {type(e).__name__}: {e}")
            try:
                await log_msg.edit(embed=log_embed(number, user, message, target.mention, failed=True))
            except discord.HTTPException:
                pass
            await interaction.followup.send(
                "I couldn't post that — nothing went out. Try again in a moment.", ephemeral=True)
            return
        try:
            await log_msg.edit(embed=log_embed(number, user, message, target.mention, post.jump_url))
        except discord.HTTPException:
            pass
        await interaction.followup.send(
            f"Posted as **confession #{number}** in {target.mention}. Other members can't see it "
            "was you; this server's administrators can.", ephemeral=True)

    @confess.error
    async def _confess_error(self, interaction: discord.Interaction, error):
        print(f"[confess] error: {type(error).__name__}: {error}")
        msg = "That didn't work. Try again in a moment."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


async def setup(bot):
    await bot.add_cog(Confess(bot))
