"""Avatar-signal watcher (DIAGNOSTIC, temporary — Paul, 12/7).

The mod log posted "Avatar changed" for pictures that never moved. The bot has
no presence intent, so the only gateway event that can raise on_user_update for
another account is GUILD_MEMBER_UPDATE. This cog looks at each of those BEFORE
discord.py applies it and records the ones whose user copy disagrees with the
cached account avatar, plus the same account's next ten minutes of member
updates. It changes nothing: the original parser always runs, with the same
payload, whatever happens in here.

Rows land in avatar_watch.db (utils/avatar_watch.py). No commands, no embeds.
Remove the cog from commands.json "listener_cogs" to switch it off.
"""
import os
import sys

from discord.ext import commands, tasks

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils import avatar_watch as aw  # noqa: E402

EVENT = "GUILD_MEMBER_UPDATE"


class AvatarWatch(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.watch = aw.Watch()
        self._orig = None
        self._errors = 0

    async def cog_load(self):
        parsers = self.bot._connection.parsers
        self._orig = parsers[EVENT]
        orig = self._orig

        def wrapped(data):
            try:
                self._peek(data)
            except Exception as e:  # the watcher must never cost an event
                self._errors += 1
                if self._errors <= 3:
                    print(f"[avatar_watch] peek failed: {type(e).__name__}: {e}")
            return orig(data)

        self._wrapped = wrapped
        parsers[EVENT] = wrapped
        self.flusher.start()
        print(f"[avatar_watch] watching {EVENT} -> {self.watch.path}")

    async def cog_unload(self):
        self.flusher.cancel()
        parsers = self.bot._connection.parsers
        if parsers.get(EVENT) is getattr(self, "_wrapped", None) and self._orig is not None:
            parsers[EVENT] = self._orig
        try:
            self.watch.flush()
        except Exception:
            pass

    def _peek(self, data):
        user = data.get("user") or {}
        uid = user.get("id")
        if uid is None or "avatar" not in user:
            return
        uid = int(uid)
        state = self.bot._connection
        guild = state._get_guild(int(data["guild_id"]))
        member = guild.get_member(uid) if guild is not None else None
        cached = member._user if member is not None else state.get_user(uid)
        if cached is None or getattr(cached, "bot", False):
            return
        self.watch.observe(EVENT, data, aw.user_snapshot(cached), aw.member_snapshot(member))

    @tasks.loop(seconds=15)
    async def flusher(self):
        try:
            self.watch.flush()
            if self.flusher.current_loop % 240 == 0:  # hourly
                self.watch.prune()
        except Exception as e:
            self._errors += 1
            if self._errors <= 3:
                print(f"[avatar_watch] flush failed: {type(e).__name__}: {e}")


async def setup(bot):
    await bot.add_cog(AvatarWatch(bot))
