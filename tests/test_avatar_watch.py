"""Avatar-signal watcher (utils/avatar_watch.py): which gateway events get a
row, what the row says changed, and the limits that keep it small.

No discord import — runs anywhere.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from utils import avatar_watch as aw  # noqa: E402


def cached_user(avatar="AAA", name="sal", global_name="Sal", flags=0, deco=None, tag=None):
    return NS(name=name, _avatar=avatar, global_name=global_name, _public_flags=flags,
              _avatar_decoration_data=deco, _primary_guild=tag)


def event(avatar="AAA", uid="42", guild="7", **member):
    user = {"id": uid, "username": "sal", "avatar": avatar, "global_name": "Sal",
            "public_flags": 0, "discriminator": "0"}
    user.update(member.pop("user", {}))
    return {"guild_id": guild, "user": user, **member}


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.w = aw.Watch(os.path.join(self.dir.name, "w.db"), now=self.clock)

    def tearDown(self):
        self.dir.cleanup()

    def rows(self):
        self.w.flush()
        with closing(sqlite3.connect(self.w.path)) as c:
            c.row_factory = sqlite3.Row
            return c.execute("SELECT * FROM signals ORDER BY ts").fetchall()


class TestSnapshots(unittest.TestCase):
    def test_user_changes_names_only_what_differs(self):
        snap = aw.user_snapshot(cached_user(avatar="AAA"))
        self.assertEqual(aw.user_changes(snap, event("AAA")["user"]), [])
        self.assertEqual(aw.user_changes(snap, event("BBB")["user"]), ["avatar"])

    def test_decoration_and_tag_are_compared(self):
        snap = aw.user_snapshot(cached_user(deco={"sku_id": "1"}, tag={"tag": "ABC"}))
        u = event(user={"avatar_decoration_data": {"sku_id": "2"}, "primary_guild": {"tag": "ABC"}})["user"]
        self.assertEqual(aw.user_changes(snap, u), ["decoration"])
        u = event(user={"avatar_decoration_data": {"sku_id": "1"}, "primary_guild": None})["user"]
        self.assertEqual(aw.user_changes(snap, u), ["primary_guild"])

    def test_no_cached_user_is_no_changes(self):
        self.assertIsNone(aw.user_snapshot(None))
        self.assertEqual(aw.user_changes(None, event()["user"]), [])

    def test_member_changes_compare_only_keys_present(self):
        m = NS(nick="old", _avatar=None, _roles=[3, 1], timed_out_until=None, premium_since=None, pending=False)
        snap = aw.member_snapshot(m)
        self.assertEqual(aw.member_changes(snap, {"guild_id": "7"}), [])
        self.assertEqual(aw.member_changes(snap, {"nick": "old", "roles": ["1", "3"], "avatar": None}), [])
        self.assertEqual(
            aw.member_changes(snap, {"nick": "new", "roles": ["1"], "avatar": "g1",
                                     "communication_disabled_until": "2026-12-08T00:00:00+00:00"}),
            ["nick", "guild_avatar", "roles", "timeout"])


class TestObserve(Base):
    def test_agreeing_event_is_not_recorded(self):
        snap = aw.user_snapshot(cached_user("AAA"))
        self.assertIsNone(self.w.observe("GUILD_MEMBER_UPDATE", event("AAA"), snap, None))
        self.assertEqual(self.rows(), [])

    def test_mismatch_is_recorded_with_both_pictures(self):
        snap = aw.user_snapshot(cached_user("AAA"))
        self.assertEqual(self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), snap, None), "mismatch")
        (r,) = self.rows()
        self.assertEqual((r["why"], r["cached_avatar"], r["payload_avatar"]), ("mismatch", "AAA", "BBB"))
        self.assertEqual((r["guild_id"], r["uid"], r["user_changed"]), ("7", "42", "avatar"))
        self.assertIn("avatar", r["user_keys"].split(","))
        self.assertEqual(json.loads(r["raw"])["user"]["avatar"], "BBB")

    def test_window_keeps_agreeing_events_for_that_account_only(self):
        self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), aw.user_snapshot(cached_user("AAA")), None)
        self.clock.t += 60
        same = aw.user_snapshot(cached_user("BBB"))
        self.assertEqual(self.w.observe("GUILD_MEMBER_UPDATE", event("BBB", guild="8"), same, None), "window")
        self.assertIsNone(self.w.observe("GUILD_MEMBER_UPDATE", event("BBB", uid="99"), same, None))
        self.assertEqual([r["why"] for r in self.rows()], ["mismatch", "window"])

    def test_window_closes(self):
        self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), aw.user_snapshot(cached_user("AAA")), None)
        self.clock.t += aw.WINDOW_SECS + 1
        self.assertIsNone(
            self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), aw.user_snapshot(cached_user("BBB")), None))

    def test_a_new_mismatch_reopens_the_window(self):
        a, b = aw.user_snapshot(cached_user("AAA")), aw.user_snapshot(cached_user("BBB"))
        self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), a, None)
        self.clock.t += aw.WINDOW_SECS - 1
        self.assertEqual(self.w.observe("GUILD_MEMBER_UPDATE", event("AAA"), b, None), "mismatch")
        self.clock.t += aw.WINDOW_SECS - 1
        self.assertEqual(self.w.observe("GUILD_MEMBER_UPDATE", event("AAA"), a, None), "window")

    def test_unknown_account_or_missing_avatar_key_is_skipped(self):
        self.assertIsNone(self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), None, None))
        partial = {"guild_id": "7", "user": {"id": "42"}}
        self.assertIsNone(self.w.observe("GUILD_MEMBER_UPDATE", partial, aw.user_snapshot(cached_user()), None))
        self.assertEqual(self.rows(), [])

    def test_hourly_cap(self):
        snap = aw.user_snapshot(cached_user("AAA"))
        old = aw.MAX_ROWS_PER_HOUR
        aw.MAX_ROWS_PER_HOUR = 3
        try:
            got = [self.w.observe("GUILD_MEMBER_UPDATE", event("BBB", uid=str(i)), snap, None) for i in range(5)]
            self.assertEqual(got, ["mismatch"] * 3 + [None] * 2)
            self.assertEqual(self.w.dropped, 2)
            self.clock.t += 3600
            self.assertEqual(self.w.observe("GUILD_MEMBER_UPDATE", event("BBB", uid="9"), snap, None), "mismatch")
        finally:
            aw.MAX_ROWS_PER_HOUR = old

    def test_raw_is_truncated(self):
        big = event("BBB", nick="x" * (aw.RAW_MAX * 2))
        self.w.observe("GUILD_MEMBER_UPDATE", big, aw.user_snapshot(cached_user("AAA")), None)
        self.assertEqual(len(self.rows()[0]["raw"]), aw.RAW_MAX)

    def test_prune_drops_old_rows(self):
        snap = aw.user_snapshot(cached_user("AAA"))
        self.w.observe("GUILD_MEMBER_UPDATE", event("BBB"), snap, None)
        self.w.flush()
        self.clock.t += aw.KEEP_DAYS * 86400 + 1
        self.w.observe("GUILD_MEMBER_UPDATE", event("BBB", uid="77"), snap, None)
        self.w.flush()
        self.assertEqual(self.w.prune(), 1)
        self.assertEqual([r["uid"] for r in self.rows()], ["77"])


if __name__ == "__main__":
    unittest.main()
