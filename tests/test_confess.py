"""/confess helpers (cogs/confess.py) — the parts that keep an author out of
the wrong hands: config coercion, the administrators-only check on the log
channel, the link refusal, the counter, and what each embed does and does not
carry.

Needs discord.py importable; nothing here touches the gateway.
"""
import os
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from cogs import confess as C  # noqa: E402


def role(rid, name, admin=False, managed=False, bot_id=None):
    return NS(id=rid, name=name, permissions=NS(administrator=admin), managed=managed,
              tags=NS(bot_id=bot_id) if bot_id else None)


class member:
    def __init__(self, mid, name, admin=False):
        self.id, self.name = mid, name
        self.guild_permissions = NS(administrator=admin)

    def __str__(self):
        return self.name


class Chan:
    """view = ids (roles) that can view once overwrites are applied;
    member_ow = {member: view_channel tri-state}."""

    def __init__(self, view=(), member_ow=None):
        self.view = set(view)
        self.overwrites = {m: NS(view_channel=v) for m, v in (member_ow or {}).items()}

    def permissions_for(self, r):
        return NS(view_channel=r.id in self.view)


ME = member(999, "bot")
EVERYONE = role(1, "@everyone")
ADMIN = role(2, "Admin", admin=True)
MOD = role(3, "Mod")
BOTROLE = role(4, "Torvex Forerunner", managed=True, bot_id=999)
OTHERBOT = role(5, "MEE6", managed=True, bot_id=555)
GUILD = NS(me=ME, default_role=EVERYONE, roles=[EVERYONE, ADMIN, MOD, BOTROLE, OTHERBOT])


class Config(unittest.TestCase):
    def test_channel_ids_coerce_and_fail_closed(self):
        self.assertEqual(C.log_channel_id({"confess_log_channel_id": "1399568893315383338"}),
                         1399568893315383338)
        for junk in (None, "", " ", "abc", 0, "0", -4):
            self.assertIsNone(C.log_channel_id({"confess_log_channel_id": junk}), junk)
            self.assertIsNone(C.post_channel_id({"confess_channel_id": junk}), junk)
        self.assertIsNone(C.log_channel_id({}))

    def test_enabled_does_not_open_on_a_stray_string(self):
        self.assertFalse(C.enabled({}))
        for off in (0, "", "0", "false", "off", None):
            self.assertFalse(C.enabled({"confess_enabled": off}), off)
        for on in (1, True, "1", "on"):
            self.assertTrue(C.enabled({"confess_enabled": on}), on)

    def test_defaults_are_off_with_no_channel(self):
        from utils.security_config import DEFAULTS
        self.assertEqual(DEFAULTS["confess_enabled"], 0)
        self.assertIsNone(DEFAULTS["confess_log_channel_id"])
        self.assertIsNone(DEFAULTS["confess_channel_id"])


class Cooldown(unittest.TestCase):
    def test_seconds_default_clamp_and_zero(self):
        self.assertEqual(C.cooldown_seconds({}), C.COOLDOWN_SEC_DEFAULT)
        for junk in (None, "", "abc"):
            self.assertEqual(C.cooldown_seconds({"confess_cooldown_sec": junk}), C.COOLDOWN_SEC_DEFAULT)
        self.assertEqual(C.cooldown_seconds({"confess_cooldown_sec": 0}), 0)
        self.assertEqual(C.cooldown_seconds({"confess_cooldown_sec": "30"}), 30)
        self.assertEqual(C.cooldown_seconds({"confess_cooldown_sec": -9}), 0)
        self.assertEqual(C.cooldown_seconds({"confess_cooldown_sec": 10 ** 9}), C.COOLDOWN_SEC_MAX)

    def test_default_matches_the_config_default(self):
        from utils.security_config import DEFAULTS
        self.assertEqual(DEFAULTS["confess_cooldown_sec"], C.COOLDOWN_SEC_DEFAULT)

    def test_left_counts_down_and_zero_means_never_wait(self):
        self.assertEqual(C.cooldown_left(None, 5, now=100), 0)
        self.assertEqual(C.cooldown_left(100, 5, now=102), 3)
        self.assertEqual(C.cooldown_left(100, 5, now=105), 0)
        self.assertEqual(C.cooldown_left(100, 0, now=100), 0)


class AdminOnlyLog(unittest.TestCase):
    def test_admin_roles_only_is_clean(self):
        self.assertEqual(C.non_admin_viewers(Chan(view={2}), GUILD), [])

    def test_everyone_visible_is_reported_once(self):
        self.assertEqual(C.non_admin_viewers(Chan(view={1, 2, 3}), GUILD), ["@everyone"])

    def test_a_mod_role_that_can_view_is_a_leak(self):
        self.assertEqual(C.non_admin_viewers(Chan(view={2, 3}), GUILD), ["@Mod"])

    def test_the_bots_own_role_and_overwrite_are_not_leaks(self):
        ch = Chan(view={2, 4}, member_ow={ME: True})
        self.assertEqual(C.non_admin_viewers(ch, GUILD), [])

    def test_another_bots_role_is_a_leak(self):
        self.assertEqual(C.non_admin_viewers(Chan(view={5}), GUILD), ["@MEE6"])

    def test_member_overwrites(self):
        pal, boss, shut = member(10, "pal"), member(11, "boss", admin=True), member(12, "shut")
        ch = Chan(view={2}, member_ow={pal: True, boss: True, shut: False})
        self.assertEqual(C.non_admin_viewers(ch, GUILD), ["pal"])
        ch = Chan(view={2}, member_ow={shut: None})          # neutral overwrite grants nothing
        self.assertEqual(C.non_admin_viewers(ch, GUILD), [])


class Links(unittest.TestCase):
    def test_links_and_invites_are_caught(self):
        for t in ("see http://x.co", "HTTPS://evil.example/a", "www.thing.com", "discord.gg/abc",
                  "discordapp.com/invite/abc", "[click](https://x.y)"):
            self.assertTrue(C.has_link(t), t)

    def test_plain_text_passes(self):
        for t in ("i ate the last slice", "he said www was a mistake", "meet at 5.30", "", None):
            self.assertFalse(C.has_link(t), t)


class Counter(unittest.TestCase):
    def test_counts_per_guild_and_survives_reopen(self):
        d = tempfile.mkdtemp()
        db = os.path.join(d, "c.db")
        self.assertEqual([C.next_number(1, db), C.next_number(1, db), C.next_number(2, db),
                          C.next_number(1, db)], [1, 2, 1, 3])


class Embeds(unittest.TestCase):
    AUTHOR = NS(id=42, mention="<@42>")

    def test_public_embed_never_names_the_author(self):
        e = C.public_embed(7, "  secret  ")
        blob = str(e.to_dict())
        self.assertEqual(e.title, "Anonymous confession #7")
        self.assertEqual(e.description, "secret")
        self.assertNotIn("42", blob)
        self.assertIn("administrators can see", e.footer.text)

    def test_public_embed_is_capped(self):
        self.assertEqual(len(C.public_embed(1, "x" * 5000).description), C.MAX_MESSAGE)

    def test_log_embed_carries_author_and_post(self):
        e = C.log_embed(7, self.AUTHOR, "secret", "<#5>", "https://discord.com/channels/1/5/9")
        blob = str(e.to_dict())
        self.assertIn("<@42>", blob)
        self.assertIn("`42`", blob)
        self.assertIn("channels/1/5/9", blob)
        self.assertNotIn("NOT POSTED", e.title)

    def test_failed_log_embed_says_so(self):
        e = C.log_embed(7, self.AUTHOR, "secret", "<#5>", failed=True)
        self.assertIn("NOT POSTED", e.title)
        self.assertEqual(len(e.fields), 2)


if __name__ == "__main__":
    unittest.main()
