"""The paid-AI pitch on a ping in a non-enabled server.

8/29 (Paul): "make sure if the bot is pinged it runs the ai ad response unless
it's in my server." The old gate had a 1h/guild cooldown (second ping in an
hour = silence, looked like a dead bot) and keyed on message.mentions, which
Discord also fills for reply-pings — so replying to the ad re-triggered it.
"""
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cogs.ai import AI, AD_COOLDOWN_S, mentions_bot, operator_in_guild  # noqa: E402

BOT = 1372003518667558952


class MentionsBot(unittest.TestCase):
    def test_explicit_markup(self):
        self.assertTrue(mentions_bot(f"<@{BOT}>", BOT))
        self.assertTrue(mentions_bot(f"<@!{BOT}> hey", BOT))
        self.assertTrue(mentions_bot(f"yo <@{BOT}> u alive", BOT))

    def test_not_for_reply_pings_or_others(self):
        self.assertFalse(mentions_bot("hey", BOT))          # reply-ping: no markup
        self.assertFalse(mentions_bot("<@1234> hey", BOT))  # someone else
        self.assertFalse(mentions_bot("", BOT))
        self.assertFalse(mentions_bot(None, BOT))


class AdReady(unittest.TestCase):
    def setUp(self):
        self.cog = types.SimpleNamespace(_ad_last={})

    def ready(self, g, u, now):
        return AI._ad_ready(self.cog, g, u, now)

    def test_every_ping_fires_outside_the_guard(self):
        self.assertTrue(self.ready(1, 10, 0.0))
        self.assertTrue(self.ready(1, 10, AD_COOLDOWN_S))
        self.assertTrue(self.ready(1, 10, 2 * AD_COOLDOWN_S))

    def test_guard_is_per_member_not_per_guild(self):
        self.assertTrue(self.ready(1, 10, 0.0))
        self.assertFalse(self.ready(1, 10, 1.0))   # same member, burst
        self.assertTrue(self.ready(1, 11, 1.0))    # another member, same guild
        self.assertTrue(self.ready(2, 10, 1.0))    # same member, another guild

    def test_default_guard_is_seconds_not_an_hour(self):
        self.assertLessEqual(AD_COOLDOWN_S, 60)


class OperatorHere(unittest.IsolatedAsyncioTestCase):
    """12/6 (Paul): "turn off the advertising response for any servers i'm
    in" — operator = owner of the home guild."""
    OP = 42

    def guild(self, members=(), chunked=True, fetch=None):
        async def fetch_member(uid):
            g.fetches += 1
            if fetch is None:
                raise AssertionError("fetch not expected")
            if isinstance(fetch, Exception):
                raise fetch
            return object()
        g = types.SimpleNamespace(
            id=7, chunked=chunked, fetches=0, fetch_member=fetch_member,
            get_member=lambda uid: object() if uid in members else None)
        return g

    def cog(self, home_owner=OP):
        home = None if home_owner is None else types.SimpleNamespace(owner_id=home_owner)
        return types.SimpleNamespace(
            _op_here={}, bot=types.SimpleNamespace(get_guild=lambda gid: home))

    def test_pure_lookup(self):
        self.assertTrue(operator_in_guild(self.guild({self.OP}), self.OP))
        self.assertFalse(operator_in_guild(self.guild(), self.OP))
        self.assertIsNone(operator_in_guild(self.guild(chunked=False), self.OP))
        self.assertFalse(operator_in_guild(self.guild({self.OP}), None))

    async def test_member_means_no_pitch(self):
        self.assertTrue(await AI._operator_here(self.cog(), self.guild({self.OP})))

    async def test_not_a_member_pitch_still_fires(self):
        self.assertFalse(await AI._operator_here(self.cog(), self.guild()))

    async def test_unchunked_guild_fetches_once_then_caches(self):
        cog, g = self.cog(), self.guild(chunked=False, fetch=True)
        self.assertTrue(await AI._operator_here(cog, g))
        self.assertTrue(await AI._operator_here(cog, g))
        self.assertEqual(g.fetches, 1)

    async def test_unchunked_guild_not_found(self):
        import discord
        nf = discord.NotFound(types.SimpleNamespace(status=404, reason="x"), "x")
        g = self.guild(chunked=False, fetch=nf)
        self.assertFalse(await AI._operator_here(self.cog(), g))

    async def test_unknown_operator_stays_quiet(self):
        self.assertTrue(await AI._operator_here(self.cog(home_owner=None), self.guild()))


if __name__ == "__main__":
    unittest.main()
