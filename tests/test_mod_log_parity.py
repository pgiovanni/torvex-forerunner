"""Quark-parity events (2026-12-26): channel reorders + category moves, empty
permission overwrites, invites created/deleted, webhooks, reactions removed —
and invite attribution on by default in every guild.

    PYTHONIOENCODING=utf-8 python tests/test_mod_log_parity.py
"""
import asyncio
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import discord  # noqa: E402
import cogs.mod_log as ml  # noqa: E402
import cogs.invites as inv  # noqa: E402

GID = 111
A = discord.AuditLogAction


class _Bot:
    user = type("U", (), {"id": 1})()

    def get_guild(self, gid):
        return self.guild if gid == self.guild.id else None

    async def fetch_user(self, uid):
        return f"user{uid}"


class _Chan:
    def __init__(self, cid, name, pos=0, cat=None, synced=None):
        self.id, self.name, self.position, self.category = cid, name, pos, cat
        self.category_id = cat.id if cat else None
        self.permissions_synced = synced
        self.mention = f"<#{cid}>"
        self.sent = []
        self.guild = None

    async def send(self, **kw):
        self.sent.append(kw)
        return object()


class _Guild:
    def __init__(self, log):
        self.id, self.name, self.log = GID, "g", log
        self.members = {}
        self.owner_id = 9
        self.roles = []

    def get_channel(self, cid):
        return self.log if cid == self.log.id else None

    def get_member(self, uid):
        return self.members.get(uid)


class _NS:
    def __init__(self, **kw):
        self.__dict__.update(kw)

    def __iter__(self):
        return iter(self.__dict__.items())


class _Entry:
    def __init__(self, guild, action, before=None, after=None, target=None, extra=None, reason=None):
        self.guild, self.action = guild, action
        self.changes = _NS(before=before or _NS(), after=after or _NS())
        self.user_id, self.user, self.reason = 5, "mod#0", reason
        self.target, self.extra = target, extra


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class Lines(unittest.TestCase):
    def test_category_move_is_its_own_line_never_a_reorder(self):
        cat, pos = ml.channel_move_lines([dict(
            where="<#1>", from_cat="main", to_cat="important", cat_changed=True,
            from_pos=3, to_pos=0, synced=True)])
        self.assertEqual(pos, [])
        self.assertEqual(cat, ["<#1> moved to **important** (from **main**)"
                               " · permissions synced with the category"])

    def test_out_of_category_and_unsynced(self):
        cat, _ = ml.channel_move_lines([dict(where="<#1>", from_cat="main", to_cat=None,
                                             cat_changed=True, from_pos=0, to_pos=0, synced=None)])
        self.assertEqual(cat, ["<#1> moved out of its category (from **main**)"])
        cat, _ = ml.channel_move_lines([dict(where="<#1>", from_cat=None, to_cat="x",
                                             cat_changed=True, from_pos=0, to_pos=0, synced=False)])
        self.assertEqual(cat, ["<#1> moved to **x** (had no category) · keeps its own permissions"])

    def test_reorder_biggest_jump_first_one_based(self):
        _, pos = ml.channel_move_lines([
            dict(where="<#2>", to_cat="main", from_pos=1, to_pos=2),
            dict(where="<#1>", to_cat="main", from_pos=4, to_pos=1),
            dict(where="<#3>", to_cat=None, from_pos=2, to_pos=3)])
        self.assertEqual(pos[0], "<#1> moved up in **main**: position 5 → 2")
        self.assertIn("<#2> moved down in **main**: position 2 → 3", pos)
        self.assertIn("<#3> moved down: position 3 → 4", pos)

    def test_net_zero_moves_dropped_and_cap(self):
        self.assertEqual(ml.channel_move_lines([dict(where="a", from_pos=2, to_pos=2)]), ([], []))
        self.assertEqual(ml.channel_move_lines([dict(
            where="a", cat_changed=True, from_cat="x", to_cat="x", from_pos=1, to_pos=5)]), ([], []))
        many = [dict(where=f"<#{i}>", from_pos=i, to_pos=i + 1) for i in range(20)]
        _, pos = ml.channel_move_lines(many, limit=15)
        self.assertEqual(len(pos), 16)
        self.assertEqual(pos[-1], "…and 5 more shifted")

    def test_invite_lines(self):
        self.assertEqual(ml.invite_lines("abc", "<#7>", 3600, 5, 0, True, False, now=1000),
                         ["`discord.gg/abc` → <#7>", "expires <t:4600:R>", "max uses: 5",
                          "temporary membership (kicked on disconnect unless given a role)"])
        self.assertEqual(ml.invite_lines("abc", None, 0, 0, 0, False, False),
                         ["`discord.gg/abc`", "never expires"])
        self.assertEqual(ml.invite_lines("abc", "<#7>", 0, 0, 1, False, True),
                         ["`discord.gg/abc` → <#7>", "used 1 time"])


class Events(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="modlog_parity_")
        self._db, self._media = ml.DB_PATH, ml.MEDIA_DIR
        ml.DB_PATH = os.path.join(self.tmp, "messages.db")
        ml.MEDIA_DIR = os.path.join(self.tmp, "media_cache")
        self._get = ml.get_config
        self.cfg = {"msglog_enabled": 1, "msglog_channel_id": 900, "msglog_reactions": 1}
        ml.get_config = lambda gid: dict(self.cfg)
        self._ok, self._note = ml.perm_failures.ok, ml.perm_failures.note
        ml.perm_failures.ok = lambda *a, **k: None
        ml.perm_failures.note = lambda *a, **k: None
        self.log = _Chan(900, "log")
        self.guild = _Guild(self.log)
        self.log.guild = self.guild
        bot = _Bot()
        bot.guild = self.guild
        self.cog = ml.ModLog(bot)

    def tearDown(self):
        ml.DB_PATH, ml.MEDIA_DIR, ml.get_config = self._db, self._media, self._get
        ml.perm_failures.ok, ml.perm_failures.note = self._ok, self._note
        shutil.rmtree(self.tmp, ignore_errors=True)

    def rows(self):
        with self.cog._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM guild_events ORDER BY rowid")]

    def embeds(self):
        return [m["embed"] for m in self.log.sent]

    def moves(self):
        with self.cog._conn() as c:
            return [tuple(r) for r in c.execute(
                "SELECT channel_id, from_position, to_position, from_category_id,"
                " to_category_id, by_uid FROM channel_moves ORDER BY rowid")]

    def cats(self):
        with self.cog._conn() as c:
            return [tuple(r) for r in c.execute(
                "SELECT category_id, guild_id, name, position, deleted_ts IS NOT NULL"
                " FROM channel_categories ORDER BY category_id")]

    # ---- channel moves
    def _moves(self):
        return [dict(id=1, name="rules", where="<#1>", from_cat="main", from_cat_id=10,
                     to_cat="important", to_cat_id=20, cat_changed=True, from_pos=3, to_pos=0,
                     synced=True),
                dict(id=2, name="chat", where="<#2>", from_cat="main", from_cat_id=10,
                     to_cat="main", to_cat_id=10, cat_changed=False, from_pos=1, to_pos=2,
                     synced=None)]

    def test_flush_posts_one_embed_and_writes_ledger(self):
        run(self.cog._flush_channel_moves(self.guild, self._moves()))
        e = self.embeds()
        self.assertEqual(len(e), 1)
        self.assertEqual(e[0].title, "📂 Channel moved to another category")
        self.assertIn("<#1> moved to **important**", e[0].description)
        self.assertIn("<#2> moved down in **main**: position 2 → 3", e[0].description)
        self.assertEqual(len(e[0].fields), 0)          # no audit actor → no "By"
        # numbers only: one row per moved channel, category ids on both sides,
        # nothing in the prose ledger
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.moves(), [("1", 3, 0, "10", "20", None),
                                        ("2", 1, 2, "10", "10", None)])

    def test_category_names_live_in_their_own_table(self):
        self.guild.categories = [_Chan(10, "main", 0), _Chan(20, "important", 1)]
        run(self.cog._flush_channel_moves(self.guild, self._moves()))
        self.assertEqual(self.cats(), [("10", str(GID), "main", 0, 0),
                                       ("20", str(GID), "important", 1, 0)])
        self.guild.categories = [_Chan(10, "lobby", 0)]          # renamed; 20 deleted
        self.cog._sync_categories(self.guild, deleted_id=20)
        self.assertEqual(self.cats(), [("10", str(GID), "lobby", 0, 0),
                                       ("20", str(GID), "important", 1, 1)])
        with self.cog._conn() as c:                              # a move resolves by join
            got = c.execute("SELECT c.name FROM channel_moves m JOIN channel_categories c"
                            " ON c.category_id = m.to_category_id WHERE m.channel_id='1'").fetchone()[0]
        self.assertEqual(got, "important")

    def test_purge_guild_drops_moves_and_categories(self):
        self.guild.categories = [_Chan(10, "main", 0)]
        run(self.cog._flush_channel_moves(self.guild, self._moves()))
        self.cog._purge_guild(str(GID))
        self.assertEqual(self.moves(), [])
        self.assertEqual(self.cats(), [])

    def test_flush_names_the_audit_actor_when_fresh(self):
        self.cog._chan_move_actor[GID] = {"by_id": 5, "by_name": "mod#0", "ts": ml.time.time()}
        run(self.cog._flush_channel_moves(self.guild, self._moves()[1:]))
        e = self.embeds()[0]
        self.assertEqual(e.title, "↕️ Channels reordered")
        self.assertEqual(e.fields[0].value, "<@5> (mod#0)")
        self.assertEqual(self.moves()[0][5], "5")
        self.cog._chan_move_actor[GID]["ts"] -= 60     # stale → not credited
        run(self.cog._flush_channel_moves(self.guild, self._moves()[1:]))
        self.assertEqual(len(self.embeds()[1].fields), 0)

    def test_reorder_switch_off_keeps_ledger_drops_embed(self):
        self.cfg["msglog_reorders"] = 0
        run(self.cog._flush_channel_moves(self.guild, self._moves()[1:]))
        self.assertEqual(self.embeds(), [])
        self.assertEqual(len(self.moves()), 1)
        run(self.cog._flush_channel_moves(self.guild, self._moves()))   # category line still posts
        self.assertEqual(len(self.embeds()), 1)
        self.assertNotIn("<#2>", self.embeds()[0].description)

    def test_gateway_updates_collect_into_one_settled_batch(self):
        main, imp = _Chan(10, "main"), _Chan(20, "important")
        ml.CHAN_MOVE_SETTLE, keep = 0.05, ml.CHAN_MOVE_SETTLE

        async def go():
            b, a = _Chan(1, "rules", 3, main), _Chan(1, "rules", 0, imp, synced=True)
            b.guild = a.guild = self.guild
            await self.cog.on_guild_channel_update(b, a)
            b2, a2 = _Chan(2, "chat", 1, main), _Chan(2, "chat", 2, main)
            b2.guild = a2.guild = self.guild
            await self.cog.on_guild_channel_update(b2, a2)
            await self.cog.on_guild_channel_update(a2, b2)      # ...and back: nets to nothing
            same = _Chan(3, "x", 1, main)
            same.guild = self.guild
            await self.cog.on_guild_channel_update(same, same)  # a rename etc. is not a move
            await asyncio.sleep(0.3)
        try:
            run(go())
        finally:
            ml.CHAN_MOVE_SETTLE = keep
        self.assertEqual(len(self.embeds()), 1)
        self.assertNotIn("<#2>", self.embeds()[0].description)
        self.assertEqual(self.moves(), [("1", 3, 0, "10", "20", None)])   # the there-and-back wrote nothing
        self.assertEqual(self.cog._chan_moves, {})

    # ---- overwrites
    def test_empty_overwrite_create_is_logged(self):
        role = discord.Object(id=77)
        role.type = "role"
        e = _Entry(self.guild, A.overwrite_create, target=_NS(id=900), extra=role)
        run(self.cog._log_channel_event(e))
        self.assertEqual(self.embeds()[0].title, "🔐 Channel permissions added")
        self.assertIn("no permissions set yet", self.embeds()[0].description)
        self.assertEqual(self.rows()[0]["kind"], "overwrite")
        e = _Entry(self.guild, A.overwrite_update, target=_NS(id=900), extra=role)
        run(self.cog._log_channel_event(e))                    # an edit with no diff stays silent
        self.assertEqual(len(self.embeds()), 1)

    # ---- invites
    def test_invite_create_and_delete(self):
        ch = _NS(id=7, name="general")
        after = _NS(code="abc", channel=ch, max_age=0, max_uses=0, uses=0, temporary=False,
                    inviter=_NS(id=5))
        run(self.cog._log_invite_event(_Entry(self.guild, A.invite_create, after=after)))
        e = self.embeds()[0]
        self.assertEqual(e.title, "✉️ Invite created")
        self.assertIn("`discord.gg/abc` → <#7>", e.description)
        self.assertEqual(e.fields[0].value, "<@5> (mod#0)")
        before = _NS(code="abc", channel=ch, max_age=0, max_uses=0, uses=4, temporary=False,
                     inviter=_NS(id=8))
        run(self.cog._log_invite_event(_Entry(self.guild, A.invite_delete, before=before)))
        e = self.embeds()[1]
        self.assertEqual(e.title, "🗑️ Invite deleted")
        self.assertIn("used 4 times", e.description)
        self.assertIn("created by <@8>", e.description)
        r = self.rows()
        self.assertEqual([(x["kind"], x["action"], x["target_id"]) for x in r],
                         [("invite", "create", "abc"), ("invite", "delete", "abc")])
        self.assertIn("#general", r[0]["summary"])

    def test_invite_switch_off(self):
        self.cfg["msglog_invites"] = 0
        after = _NS(code="abc", channel=None, max_age=0, max_uses=0, uses=0, temporary=False)
        run(self.cog._log_invite_event(_Entry(self.guild, A.invite_create, after=after)))
        self.assertEqual(self.embeds(), [])
        self.assertEqual(len(self.rows()), 1)

    # ---- webhooks
    def test_webhook_lifecycle(self):
        ch = _NS(id=7, name="general")
        t = _NS(id=55)
        run(self.cog._log_webhook_event(_Entry(
            self.guild, A.webhook_create, after=_NS(name="Hook", channel=ch, type=1), target=t)))
        run(self.cog._log_webhook_event(_Entry(
            self.guild, A.webhook_update, before=_NS(name="Hook"), after=_NS(name="@everyone"),
            target=t)))
        run(self.cog._log_webhook_event(_Entry(
            self.guild, A.webhook_update, target=t)))             # nothing we show → silent
        run(self.cog._log_webhook_event(_Entry(
            self.guild, A.webhook_delete, before=_NS(name="Hook", channel=ch), target=t)))
        titles = [e.title for e in self.embeds()]
        self.assertEqual(titles, ["🪝 Webhook created", "✏️ Webhook edited", "🗑️ Webhook deleted"])
        self.assertIn("**Hook** in <#7>", self.embeds()[0].description)
        self.assertNotIn("**@everyone**", self.embeds()[1].description.split("\n")[0])  # defanged
        self.assertEqual([(x["kind"], x["action"], x["target_id"]) for x in self.rows()],
                         [("webhook", "create", "55"), ("webhook", "update", "55"),
                          ("webhook", "delete", "55")])

    # ---- reactions
    def _payload(self, uid=42, ch=7, emoji="👍", eid=None):
        return _NS(guild_id=GID, user_id=uid, channel_id=ch, message_id=1234,
                   emoji=type("E", (), {"id": eid, "name": "thumb", "__str__": lambda s: emoji})())

    def test_reaction_remove_logged_under_the_member(self):
        m = type("M", (), {"id": 42, "bot": False, "mention": "<@42>", "__str__": lambda s: "ann"})()
        self.guild.members[42] = m
        run(self.cog.on_raw_reaction_remove(self._payload()))
        e = self.embeds()[0]
        self.assertEqual(e.title, "➖ Reaction removed")
        self.assertIn("(`42`)", e.description)
        self.assertEqual(e.fields[0].value, "👍")
        self.assertIn(f"/channels/{GID}/7/1234", e.fields[1].value)
        r = self.rows()[0]
        # target_type member + the uid: /msglog forget already deletes these rows
        self.assertEqual((r["kind"], r["action"], r["target_type"], r["target_id"]),
                         ("reaction", "remove", "member", "42"))

    def test_reaction_skips_bots_own_bot_log_channel_and_dms(self):
        self.guild.members[50] = type("M", (), {"id": 50, "bot": True})()
        run(self.cog.on_raw_reaction_remove(self._payload(uid=50)))
        run(self.cog.on_raw_reaction_remove(self._payload(uid=1)))        # the bot itself
        run(self.cog.on_raw_reaction_remove(self._payload(ch=900)))       # inside the log channel
        p = self._payload()
        p.guild_id = None
        run(self.cog.on_raw_reaction_remove(p))
        self.assertEqual(self.embeds(), [])
        self.assertEqual(self.rows(), [])

    def test_reaction_toggle_spam_is_capped(self):
        for _ in range(ml.REACTLOG_LIMIT + 6):
            run(self.cog.on_raw_reaction_remove(self._payload()))
        self.assertEqual(len(self.embeds()), ml.REACTLOG_LIMIT)
        self.assertEqual(len(self.rows()), ml.REACTLOG_LIMIT)
        self.assertTrue(self.cog._reaction_allowed(GID, 42, now=ml.time.time() + ml.REACTLOG_WINDOW + 1))
        self.assertTrue(self.cog._reaction_allowed(GID, 43))              # per member

    def test_reactions_are_off_by_default_and_off_records_nothing(self):
        from utils import security_config
        self.assertEqual(security_config.DEFAULTS["msglog_reactions"], 0)
        del self.cfg["msglog_reactions"]              # a guild that never touched the switch
        run(self.cog.on_raw_reaction_remove(self._payload()))
        run(self.cog.on_raw_reaction_clear(_NS(guild_id=GID, channel_id=7, message_id=1234)))
        self.assertEqual(self.embeds(), [])
        self.assertEqual(self.rows(), [])             # no ledger row either

    def test_reactions_cleared(self):
        run(self.cog.on_raw_reaction_clear(_NS(guild_id=GID, channel_id=7, message_id=1234)))
        run(self.cog.on_raw_reaction_clear_emoji(
            _NS(guild_id=GID, channel_id=7, message_id=1234, emoji="🔥")))
        self.assertEqual([e.title for e in self.embeds()], ["🧹 Reactions cleared"] * 2)
        self.assertIn("all reactions", self.embeds()[0].description)
        self.assertIn("every 🔥 reaction", self.embeds()[1].description)
        self.assertEqual([x["action"] for x in self.rows()], ["clear", "clear"])

    def test_new_kinds_route_to_their_own_channel(self):
        for kind in ("reactions", "invites", "webhooks"):
            self.assertEqual(self.cog.KIND_KEYS[kind], f"msglog_{kind}_channel_id")


class InviteTracking(unittest.TestCase):
    """Attribution is on in every guild unless its `invite_tracking` is off."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="invites_parity_")
        self._db, self._get = inv.DB_PATH, inv.get_config
        inv.DB_PATH = os.path.join(self.tmp, "invites.db")
        self.cfg = {}
        inv.get_config = lambda gid: dict(self.cfg)
        self.cog = inv.Invites(_Bot())

    def tearDown(self):
        inv.DB_PATH, inv.get_config = self._db, self._get
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _guild(self, invites):
        g = type("G", (), {"id": GID, "features": []})()

        async def _inv():
            if isinstance(invites, Exception):
                raise invites
            return invites
        g.invites = _inv
        return g

    def _invite(self, code, uses, inviter=5):
        return _NS(code=code, uses=uses, inviter=_NS(id=inviter), expires_at=None)

    def _member(self, g, uid=42):
        return _NS(guild=g, bot=False, id=uid,
                   created_at=type("T", (), {"timestamp": lambda s: 0})())

    def _attr(self):
        with self.cog._conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM invite_attributions")]

    def test_default_on_and_switch_off(self):
        g = self._guild([])
        self.assertTrue(self.cog._tracked(g))
        self.cfg["invite_tracking"] = 0
        self.assertFalse(self.cog._tracked(g))
        self.assertFalse(self.cog._tracked(None))
        self.assertFalse(hasattr(inv, "TRACK_GUILDS"))

    def test_unprimed_guild_takes_a_snapshot_and_attributes_nothing(self):
        live = [self._invite("old", 9)]
        g = self._guild(live)
        run(self.cog.on_member_join(self._member(g)))
        self.assertEqual(self._attr(), [])                 # NOT pinned on the long-used invite
        self.assertEqual(self.cog._cache[GID], {"old": (9, "5")})
        live[0] = self._invite("old", 10)
        run(self.cog.on_member_join(self._member(g, 43)))  # the next join diffs properly
        a = self._attr()
        self.assertEqual((a[0]["uid"], a[0]["code"], a[0]["kind"], a[0]["inviter_id"]),
                         ("43", "old", "native", "5"))

    def test_invite_created_before_priming_does_not_start_a_partial_cache(self):
        g = self._guild([])
        new = self._invite("new", 0)
        new.guild = g
        run(self.cog.on_invite_create(new))
        self.assertNotIn(GID, self.cog._cache)
        self.cog._cache[GID] = {}
        run(self.cog.on_invite_create(new))
        self.assertEqual(self.cog._cache[GID], {"new": (0, "5")})

    def test_switched_off_guild_records_nothing(self):
        self.cfg["invite_tracking"] = 0
        g = self._guild([self._invite("old", 9)])
        run(self.cog.on_member_join(self._member(g)))
        self.assertEqual(self._attr(), [])
        self.assertNotIn(GID, self.cog._cache)

    def test_forbidden_guild_is_skipped_quietly(self):
        resp = type("R", (), {"status": 403, "reason": "Forbidden"})()
        g = self._guild(discord.Forbidden(resp, "no"))
        self.assertIsNone(run(self.cog._refresh_cache(g)))
        self.assertIn(GID, self.cog._no_access)
        run(self.cog.on_member_join(self._member(g)))
        self.assertEqual(self._attr(), [])


if __name__ == "__main__":
    unittest.main(verbosity=1)
