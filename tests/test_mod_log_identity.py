"""Tests for the identity ledger + name/timeout logging in cogs/mod_log.py.

The gap these guard against, found 2026-07-28: everything this cog knew about a
PERSON (names, nicknames, timeouts, lifecycle) existed only as embeds in a
Discord channel. Embeds are invisible to SQL, so a 2025 investigation into a
deleted account stalled — the only surviving record of its names and numeric id
was inside a third-party bot's embeds, recoverable one REST call at a time.
identity_events mirrors all of it in plain text, keyed by uid, forever.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cogs.mod_log import _plain  # noqa: E402


class FakeLedger:
    """The _record_identity implementation bound to a throwaway DB."""

    def __init__(self, path):
        self.path = path
        with self._conn() as c:
            c.execute(
                """CREATE TABLE IF NOT EXISTS identity_events (
                       ts REAL, guild_id TEXT, uid TEXT, username TEXT,
                       kind TEXT, before TEXT, after TEXT,
                       by_uid TEXT, by_name TEXT, reason TEXT)""")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    # copied verbatim from the cog so the test exercises the real shape
    def record(self, guild_id, user, kind, before=None, after=None,
               by_uid=None, by_name=None, reason=None):
        import time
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


def fake_user(uid=1311408487451988018, name="misanthropechudjak"):
    return SimpleNamespace(id=uid, name=name)


class PlainNameTests(unittest.TestCase):
    """Names are attacker-controlled — a nickname must not ping or reformat."""

    def test_everyone_mention_is_defanged(self):
        out = _plain("@everyone")
        self.assertNotEqual(out, "@everyone")
        self.assertIn("​", out)

    def test_markdown_is_escaped(self):
        self.assertEqual(_plain("**bold**"), r"\*\*bold\*\*")

    def test_empty_and_none(self):
        self.assertEqual(_plain(None), "")
        self.assertEqual(_plain(""), "")

    def test_ordinary_name_survives_readably(self):
        self.assertEqual(_plain("keep coping fatso"), "keep coping fatso")


class LedgerTests(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.led = FakeLedger(self.path)

    def tearDown(self):
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def rows(self):
        with self.led._conn() as c:
            return list(c.execute("SELECT * FROM identity_events ORDER BY rowid"))

    def test_nick_change_is_queryable_by_uid(self):
        u = fake_user()
        self.led.record(1, u, "nick", "loser", "half the members here are my alt")
        r = self.rows()[0]
        self.assertEqual(r["uid"], "1311408487451988018")
        self.assertEqual(r["kind"], "nick")
        self.assertEqual(r["before"], "loser")
        self.assertEqual(r["after"], "half the members here are my alt")

    def test_name_chain_reconstructable_after_account_deletion(self):
        """The whole point: uid outlives the account, names stay searchable."""
        u = fake_user()
        self.led.record(1, u, "join", after="misanthropechudjak")
        self.led.record(1, u, "nick", "loser", "keep coping fatso")
        self.led.record(1, u, "ban", by_uid=596446208021626938,
                        by_name="mrdudebro1", reason="dox threats")
        with self.led._conn() as c:
            hits = list(c.execute(
                "SELECT kind FROM identity_events WHERE uid=? ORDER BY rowid",
                ("1311408487451988018",)))
        self.assertEqual([h["kind"] for h in hits], ["join", "nick", "ban"])

    def test_searchable_by_name_without_knowing_the_uid(self):
        self.led.record(1, fake_user(), "nick", "loser", "keep coping fatso")
        with self.led._conn() as c:
            hit = c.execute(
                "SELECT uid FROM identity_events WHERE after=?",
                ("keep coping fatso",)).fetchone()
        self.assertEqual(hit["uid"], "1311408487451988018")

    def test_actor_recorded_for_mod_actions(self):
        self.led.record(1, fake_user(), "timeout", None, "2026-07-28T00:00:00",
                        by_uid=596446208021626938, by_name="mrdudebro1",
                        reason="spam")
        r = self.rows()[0]
        self.assertEqual(r["by_uid"], "596446208021626938")
        self.assertEqual(r["by_name"], "mrdudebro1")
        self.assertEqual(r["reason"], "spam")

    def test_bare_uid_accepted_when_no_user_object(self):
        """Ban audit events can hand us a raw id instead of a User."""
        self.led.record(1, 1377060168243609653, "ban")
        self.assertEqual(self.rows()[0]["uid"], "1377060168243609653")

    def test_record_never_raises_on_bad_input(self):
        """The ledger must never break the embed mods actually see."""
        self.led.record(1, object(), "nick", before=object(), after=object())  # no raise

    def test_raw_value_stored_unescaped(self):
        """Escaping is display-only; forensics needs the literal string."""
        self.led.record(1, fake_user(), "nick", None, "@everyone")
        self.assertEqual(self.rows()[0]["after"], "@everyone")


class TimeoutClassificationTests(unittest.TestCase):
    """Discord leaves an expired timestamp in place rather than clearing it, so
    'removed' must not fire on natural expiry."""

    @staticmethod
    def classify(before_ts, after_ts, now):
        applied = after_ts is not None and after_ts > now
        if not applied and before_ts is not None and before_ts <= now:
            return None  # natural expiry — don't log
        return "timeout" if applied else "untimeout"

    def test_applied(self):
        self.assertEqual(self.classify(None, 2000, 1000), "timeout")

    def test_lifted_early_by_mod(self):
        self.assertEqual(self.classify(2000, None, 1000), "untimeout")

    def test_natural_expiry_is_silent(self):
        self.assertIsNone(self.classify(500, None, 1000))

    def test_extended(self):
        self.assertEqual(self.classify(1500, 3000, 1000), "timeout")


class FastDeleteTests(unittest.TestCase):
    """A message the author nukes within seconds is the strongest cheap
    "they knew that was bad" signal. bacon hair's slur lived 5.5s (2026-07-11):
    archived correctly, but the mass-scrub tripwire needs 8 deletes in 5 min,
    so a single message tripped nothing and it surfaced months later only by
    accident, during an unrelated investigation."""

    @staticmethod
    def is_fast(created_ts, now, kind="self", is_bot=False, threshold=20):
        if kind != "self" or is_bot or not created_ts:
            return None
        alive = now - created_ts
        return alive if 0 <= alive <= threshold else None

    def test_bacon_hair_case_would_fire(self):
        self.assertAlmostEqual(self.is_fast(1000.0, 1005.5), 5.5, places=1)

    def test_slow_delete_does_not_fire(self):
        self.assertIsNone(self.is_fast(1000.0, 1000.0 + 3600))

    def test_boundary_is_inclusive(self):
        self.assertIsNotNone(self.is_fast(1000.0, 1020.0))
        self.assertIsNone(self.is_fast(1000.0, 1020.1))

    def test_mod_delete_is_not_a_self_scrub(self):
        self.assertIsNone(self.is_fast(1000.0, 1002.0, kind="mod"))

    def test_bots_excluded(self):
        self.assertIsNone(self.is_fast(1000.0, 1002.0, is_bot=True))

    def test_missing_timestamp_is_safe(self):
        self.assertIsNone(self.is_fast(None, 1002.0))

    def test_clock_skew_negative_alive_ignored(self):
        self.assertIsNone(self.is_fast(2000.0, 1000.0))


class EveryGuildRecordsTests(unittest.TestCase):
    """Paul 9/24: "all logs should be in every server". The REAL
    _record_identity (not the copy above) must write for a guild that is
    neither the operator's nor Pro — until 9/24 it silently wrote nothing."""

    def setUp(self):
        import cogs.mod_log as ml
        self.ml = ml
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        FakeLedger(self.path)  # creates the table
        path = self.path

        def _conn(_self):
            c = sqlite3.connect(path, timeout=30)
            c.row_factory = sqlite3.Row
            return c
        self.cog = SimpleNamespace(_conn=_conn.__get__(object()))

    def tearDown(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def test_free_guild_is_recorded(self):
        gid = 424242424242424242
        self.assertEqual(self.ml.retention_tier(gid), "recent")  # a plain free server
        self.ml.ModLog._record_identity(self.cog, gid, fake_user(), "leave",
                                        before="nick", after="name")
        with sqlite3.connect(self.path) as c:
            rows = c.execute("SELECT guild_id, kind FROM identity_events").fetchall()
        self.assertEqual(rows, [(str(gid), "leave")])


class AvatarSettleTests(unittest.TestCase):
    """12/7: a stale per-guild copy of the user made discord.py raise
    on_user_update twice ~0.2 s apart (new -> old, old -> new) for an avatar
    that never moved, and every server got two embeds. An account-avatar
    change is now held briefly and only the NET change is logged."""

    def setUp(self):
        import cogs.mod_log as ml
        self.ml = ml
        self._secs = ml.AVATAR_SETTLE_SECS
        ml.AVATAR_SETTLE_SECS = 0.01
        self.calls = []
        self.user = SimpleNamespace(id=7, avatar=self.asset("new"))
        guilds = [SimpleNamespace(id=g, get_member=lambda uid, g=g: SimpleNamespace(id=uid, gid=g))
                  for g in (1, 2)]
        guilds.append(SimpleNamespace(id=3, get_member=lambda uid: None))  # not a member there
        cog = SimpleNamespace(_avatar_pending={}, _avatar_tasks=set(),
                              bot=SimpleNamespace(guilds=guilds))

        async def _log_avatar_event(member, old, new, kind="avatar"):
            self.calls.append((member.gid, self.ml._asset_key(old), self.ml._asset_key(new)))
        cog._log_avatar_event = _log_avatar_event
        cog._settle_avatar = lambda user: ml.ModLog._settle_avatar(cog, user)
        self.cog = cog

    def tearDown(self):
        self.ml.AVATAR_SETTLE_SECS = self._secs

    @staticmethod
    def asset(key):
        return SimpleNamespace(key=key) if key else None

    def run_changes(self, *steps):
        """steps = (before_key, after_key) pairs, fired back to back like the gateway does."""
        import asyncio

        async def go():
            for before, after in steps:
                self.user.avatar = self.asset(after)
                self.ml.ModLog._queue_avatar_change(self.cog, self.asset(before), self.user)
            await asyncio.sleep(0.05)
        asyncio.run(go())

    def test_real_change_logged_once_per_guild(self):
        self.run_changes(("old", "new"))
        self.assertEqual(self.calls, [(1, "old", "new"), (2, "old", "new")])

    def test_phantom_flip_and_back_logs_nothing(self):
        self.run_changes(("new", "old"), ("old", "new"))
        self.assertEqual(self.calls, [])

    def test_two_real_changes_in_window_log_the_net_change(self):
        self.run_changes(("a", "b"), ("b", "c"))
        self.assertEqual(self.calls, [(1, "a", "c"), (2, "a", "c")])

    def test_default_avatar_to_picture(self):
        self.run_changes((None, "new"))
        self.assertEqual(self.calls, [(1, None, "new"), (2, None, "new")])

    def test_pending_cleared_so_the_next_change_logs(self):
        self.run_changes(("old", "new"))
        self.assertEqual(self.cog._avatar_pending, {})
        self.run_changes(("new", "newer"))
        self.assertEqual(len(self.calls), 4)

    def test_same_picture_never_reaches_the_ledger(self):
        import asyncio
        recorded = []
        cog = SimpleNamespace(_record_identity=lambda *a, **k: recorded.append(a))
        member = SimpleNamespace(bot=False, guild=SimpleNamespace(id=424242424242424242))
        asyncio.run(self.ml.ModLog._log_avatar_event(
            cog, member, self.asset("same"), self.asset("same")))
        self.assertEqual(recorded, [])


class AvatarSwitchTests(unittest.TestCase):
    """12/7: `msglog_avatars` (dashboard switch) stops the avatar EMBED only —
    the ledger row is still written, and name changes keep posting."""

    def run_event(self, **cfg):
        import asyncio
        import cogs.mod_log as ml
        recorded, posted = [], []

        async def _store_avatar(member, asset):
            return ml._asset_key(asset)

        async def _post(ch, what, **kw):
            posted.append(ch)
        cog = SimpleNamespace(
            _store_avatar=_store_avatar, _post=_post,
            _record_identity=lambda *a, **k: recorded.append(a[2:]),
            _post_channel=lambda guild, c, kind: "users-channel" if c.get("msglog_enabled", 1) else None,
            _member_line=lambda m: "someone")
        member = SimpleNamespace(id=7, bot=False, guild=SimpleNamespace(id=424242424242424242))
        orig = ml.get_config
        ml.get_config = lambda gid: dict(cfg)
        try:
            asyncio.run(ml.ModLog._log_avatar_event(
                cog, member, None, SimpleNamespace(key="new", url="https://cdn.example/new.png")))
        finally:
            ml.get_config = orig
        return recorded, posted

    def test_on_by_default_posts(self):
        recorded, posted = self.run_event()
        self.assertEqual(recorded, [("avatar", None, "new")])
        self.assertEqual(posted, ["users-channel"])

    def test_off_records_but_does_not_post(self):
        recorded, posted = self.run_event(msglog_avatars=0)
        self.assertEqual(recorded, [("avatar", None, "new")])
        self.assertEqual(posted, [])

    def test_names_switch_does_not_touch_avatars(self):
        # each kind has its own switch — turning names off leaves avatars posting
        recorded, posted = self.run_event(msglog_names=0)
        self.assertEqual(posted, ["users-channel"])
        self.assertEqual(len(recorded), 1)


if __name__ == "__main__":
    unittest.main()
