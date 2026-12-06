"""Mod-log logic harness — exercises the pure helpers of cogs/mod_log.py
against synthetic audit entries / archive rows, no live Discord.

The attribution matcher is the correctness-critical piece: Discord AGGREGATES
message_delete audit entries (same mod + same author + same channel within a
few minutes = ONE entry whose `count` bumps), so "a new entry appeared" is not
the only evidence of a mod delete — "a known entry's count grew" must also
attribute, and a stale never-seen entry must NOT.

Run on any box with discord.py importable:
    /opt/peepos-reclaimer/venv/bin/python tests/test_mod_log.py
Exits non-zero on any failure.
"""
import os
import sys
import time

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

import cogs.mod_log as ml  # noqa: E402

_fails = []
_total = 0


def check(name, cond):
    global _total
    _total += 1
    print(f"{'ok  ' if cond else 'FAIL'}  {name}")
    if not cond:
        _fails.append(name)


NOW = time.time()
CH, AUTHOR, MOD = 111, 222, 333


def entry(eid, count=1, age=5.0, target=AUTHOR, channel=CH, user=MOD, reason=None):
    return {"id": eid, "user_id": user, "user_name": f"mod{user}",
            "target_id": target, "channel_id": channel,
            "count": count, "reason": reason, "created_ts": NOW - age}


# 1) fresh new entry matching channel+author → attributed
cache = {}
hit = ml.match_delete_entry([entry(1)], cache, CH, AUTHOR, NOW)
check("fresh new entry attributes", hit and hit["user_id"] == MOD)
check("cache learned the entry", cache.get(1) == 1)

# 2) same entry again, count unchanged → NOT attributed (that delete is old news)
hit = ml.match_delete_entry([entry(1)], cache, CH, AUTHOR, NOW)
check("unchanged known entry does not attribute", hit is None)

# 3) the aggregation trick: known entry's count grew → attributed even though old
hit = ml.match_delete_entry([entry(1, count=2, age=290)], cache, CH, AUTHOR, NOW)
check("count bump on aggregated entry attributes", hit and hit["user_id"] == MOD)
check("cache tracked the bumped count", cache.get(1) == 2)

# 4) stale entry never seen before (bot just restarted, unprimed) → NOT evidence
hit = ml.match_delete_entry([entry(9, age=600)], {}, CH, AUTHOR, NOW)
check("stale unseen entry does not attribute", hit is None)

# 5) wrong channel / wrong author → no match, but cache still learns it
cache = {}
hit = ml.match_delete_entry([entry(2, channel=999)], cache, CH, AUTHOR, NOW)
check("wrong channel does not attribute", hit is None)
check("non-matching entry still cached", cache.get(2) == 1)
hit = ml.match_delete_entry([entry(3, target=777)], cache, CH, AUTHOR, NOW)
check("wrong author does not attribute", hit is None)

# 6) bulk mode: author_id=None skips the target check
hit = ml.match_delete_entry([entry(4, target=None)], {}, CH, None, NOW)
check("bulk match ignores target", hit is not None)

# 7) newest matching entry wins when several qualify
hits2 = ml.match_delete_entry([entry(20, age=1), entry(10, age=2)], {}, CH, AUTHOR, NOW)
check("newest entry preferred", hits2 and hits2["id"] == 20)

# 8) self-delete: empty audit page → None
check("no entries = self delete", ml.match_delete_entry([], {}, CH, AUTHOR, NOW) is None)

# 9) audit reason rides through — the real WHO when a bot pruned for a mod
hit = ml.match_delete_entry([entry(5, target=None,
                                   reason="/prune-messages by mrdudebro1 (42)")],
                            {}, CH, None, NOW)
check("reason surfaces in deleter name", "mrdudebro1" in ml._deleter_name(hit))
check("reason surfaces in embed line", "📝" in ml._deleter_line(hit))
check("no reason = plain name", ml._deleter_name(entry(6)) == f"mod{MOD}")

# 10) /prune-messages invoker registry — credits the mod, not the bot executor
purges = {}
ml.note_bot_purge(CH, 42, "paul", now=NOW)
inv = ml.purge_invoker(ml._bot_purges, CH, NOW + 5)
check("recent purge credited to invoking mod", inv == (42, "paul"))
check("stale purge not credited", ml.purge_invoker(ml._bot_purges, CH, NOW + 300) is None)
check("other channel not credited", ml.purge_invoker(ml._bot_purges, 999, NOW + 5) is None)

# 11) the bot's own single deletes (LinkGuard) — no audit entry exists for them
dels = ml.OrderedDict()
ml.note_bot_delete(555, "LinkGuard: invite to another server", now=NOW)
check("bot delete registered under a str id", "555" in ml._bot_deletes)
dels["555"] = ml._bot_deletes.pop("555")
check("bot delete credited with its reason",
      ml.bot_delete_reason(dels, 555, NOW + 2) == "LinkGuard: invite to another server")
check("bot delete is one-shot", ml.bot_delete_reason(dels, 555, NOW + 2) is None)
dels["556"] = ("LinkGuard: x", NOW)
check("stale bot delete not credited", ml.bot_delete_reason(dels, 556, NOW + 600) is None)
check("unregistered message not credited", ml.bot_delete_reason(dels, 777, NOW) is None)
auto = {"user_id": 9, "user_name": "Torvex Forerunner#9436",
        "reason": "LinkGuard: invite spam", "auto": True}
check("archive deleter names the bot and the reason",
      ml._deleter_name(auto) == "Torvex Forerunner#9436 — LinkGuard: invite spam")
for i in range(1100):
    ml.note_bot_delete(10_000 + i, "x", now=NOW)
check("bot delete registry is bounded", len(ml._bot_deletes) <= 1024)
ml._bot_deletes.clear()

# ---- transcript ----
rows = [
    {"message_id": "200", "author_id": "2", "author_name": "beta",
     "created_ts": NOW, "content": "second", "attachments": None},
    {"message_id": "100", "author_id": "1", "author_name": "alpha",
     "created_ts": NOW - 60, "content": "first",
     "attachments": '[{"filename": "cat.png"}]'},
]
txt = ml.build_transcript(rows, "TestGuild")
check("transcript chronological (snowflake order)", txt.index("first") < txt.index("second"))
check("transcript names authors", "alpha (1)" in txt)
check("transcript lists attachments", "cat.png" in txt)

# ---- filename sanitizer ----
check("path separators neutralized", "/" not in ml.safe_filename("../../etc/passwd")
      and "\\" not in ml.safe_filename("..\\..\\x.png"))
check("normal name preserved", ml.safe_filename("IMG_1234.png") == "IMG_1234.png")
check("long name capped", len(ml.safe_filename("a" * 300 + ".png")) <= 80)
check("empty name safe", ml.safe_filename("") == "file")

# ---- truncation ----
check("short content untouched", ml._trunc("hi") == "hi")
check("long content capped at limit", len(ml._trunc("x" * 5000)) == 1024)
check("none content ok", ml._trunc(None) == "")

# ---- media prune selection ----
old, new = ("m1", NOW - 40 * 86400), ("m2", NOW - 1 * 86400)
sel = ml.files_to_prune([old, new], NOW - 30 * 86400)
check("prunes only files past retention", sel == ["m1"])

# ---- overwrite perm diff ----
lines = ml.perm_diff_lines({}, {}, {"connect": True}, {"speak": True})
check("overwrite create shows allow and deny",
      len(lines) == 2 and "`connect`" in lines[0] and "`speak`" in lines[1])

lines = ml.perm_diff_lines({}, {"create_instant_invite": True},
                           {}, {"create_instant_invite": True, "mute_members": True})
check("new deny bit shows only the delta", lines == ["⛔ deny: `mute_members`"])

lines = ml.perm_diff_lines({"speak": True}, {}, {}, {"speak": True})
check("allow→deny is deny, not inherit", lines == ["⛔ deny: `speak`"])

lines = ml.perm_diff_lines({"use_soundboard": True}, {}, {}, {})
check("cleared allow shows as inherit", lines == ["↔️ inherit: `use_soundboard`"])

lines = ml.perm_diff_lines({"connect": True}, {"speak": True},
                           {"connect": True}, {"speak": True})
check("no effective change yields no lines", lines == [])

lines = ml.perm_diff_lines({"connect": True, "view_channel": True}, {"speak": True}, {}, {})
check("overwrite delete inherits everything",
      lines == ["↔️ inherit: `connect`, `speak`, `view_channel`"])

# false bits in the dicts (how dict(discord.Permissions) actually arrives) are ignored
lines = ml.perm_diff_lines({"connect": False}, {}, {"connect": False, "speak": True}, {})
check("false bits ignored", lines == ["✅ allow: `speak`"])

# ---- re-post allowlist: only renderable media may be re-uploaded to a log channel
_atts = [{"filename": "meme.png", "content_type": "image/png"},
         {"filename": "payload.exe", "content_type": "application/x-msdownload"},
         {"filename": "AQP2m8dnojnZ", "content_type": "video/mp4"},   # extensionless rip
         {"filename": "notes.pdf", "content_type": "application/pdf"}]
check("image reposts", ml.is_repostable("123_0_meme.png", _atts))
check("exe never reposts", not ml.is_repostable("123_1_payload.exe", _atts))
check("extensionless video reposts via content_type",
      ml.is_repostable("123_2_AQP2m8dnojnZ", _atts))
check("pdf not reposted", not ml.is_repostable("123_3_notes.pdf", _atts))
check("sticker grab (png cache name) reposts",
      ml.is_repostable("123_s0_popcorn.png", []))
check("no metadata + unknown ext stays quarantined",
      not ml.is_repostable("123_0_mystery.bin", []))
check("spoofed content_type without media ext stays quarantined",
      not ml.is_repostable("123_0_tool.exe", [{"filename": "tool.exe", "content_type": "application/x-msdownload"}]))

# ---- retention tiers (2026-08-23): recent window for everyone, long archive
# only where it is BOTH paid for (Pro) AND licensed (terms accepted)
ml.ARCHIVE_GUILDS = {"111"}          # operator's own guild
ml._CONSENT.clear()
ml._PRO.clear()
ml._CONSENT["222"] = {"version": ml.TERMS_VERSION, "uid": "9", "accepted_ts": 1.0}
ml._PRO["222"] = {"expires_ts": NOW + 86400}                 # paid + accepted
ml._CONSENT["333"] = {"version": 0}                          # superseded terms text
ml._PRO["333"] = {"expires_ts": None}
ml._CONSENT["555"] = {"version": ml.TERMS_VERSION}           # accepted, never paid
ml._PRO["666"] = {"expires_ts": NOW + 86400}                 # paid, never accepted
ml._CONSENT["777"] = {"version": ml.TERMS_VERSION}
ml._PRO["777"] = {"expires_ts": NOW - 3600}                  # paid, lapsed an hour ago

check("operator guild = operator tier", ml.retention_tier("111") == "operator")
check("operator guild archives messages", ml.archives_messages("111"))
check("operator guild archives media", ml.archives_media("111"))
check("operator guild has no media ceiling", ml.guild_media_cap_bytes("111") is None)
check("pro + accepted = pro tier", ml.retention_tier("222") == "pro")
check("pro guild archives messages", ml.archives_messages("222"))
check("pro guild archives media too", ml.archives_media("222"))
check("pro media ceiling applies", ml.guild_media_cap_bytes("222") == ml.PRO_MEDIA_MB * 1024 ** 2)
check("stale consent version does not count", ml.retention_tier("333") == "recent")
check("unknown guild = recent window", ml.retention_tier("444") == "recent")
check("recent guild does not long-archive", not ml.archives_messages("444"))
check("recent guild keeps no media beyond the window", not ml.archives_media("444"))
check("recent media ceiling applies", ml.guild_media_cap_bytes("444") == ml.RECENT_MEDIA_MB * 1024 ** 2)
check("accepted but unpaid = recent", ml.retention_tier("555") == "recent")
check("paid but not accepted = recent", ml.retention_tier("666") == "recent")
check("lapsed pro = recent", ml.retention_tier("777") == "recent")
check("lapsed pro still inside grace for the sweeper",
      ml.pro_active("777", NOW, grace_days=ml.PRO_GRACE_DAYS))
check("lapsed pro past grace is gone",
      not ml.pro_active("777", NOW + (ml.PRO_GRACE_DAYS + 1) * 86400, grace_days=ml.PRO_GRACE_DAYS))
check("no-expiry pro is active forever", ml.pro_active("333", NOW + 10 ** 9))
check("guild id type does not matter", ml.retention_tier(222) == "pro")
ml._CONSENT.clear()
ml._PRO.clear()

# ---- honesty line: what the archive did NOT keep
_a = [{"filename": "kept.png", "size": 1000},
      {"filename": "huge.mp4", "size": 40 * 1024 * 1024},
      {"filename": "gone.png", "size": 2000}]
_missing = ml.unstored_attachments(_a, ["9_0_kept.png"], 25)
check("cached attachment is not reported missing",
      [m[0] for m in _missing] == ["huge.mp4", "gone.png"])
check("oversize file is explained by the cap", _missing[0][1] == "too large")
check("absent file reads as not archived", _missing[1][1] == "not archived")
check("nothing cached means everything missing",
      len(ml.unstored_attachments(_a, [], 25)) == 3)
check("no attachments, nothing to warn about", ml.unstored_attachments([], [], 25) == [])
check("all cached, no warning",
      ml.unstored_attachments([{"filename": "a.png", "size": 1}], ["9_0_a.png"], 25) == [])
check("sticker cache names never mask an attachment",
      len(ml.unstored_attachments(_a, ["9_s0_pop.png"], 25)) == 3)
check("cap of zero blames absence, not size",
      ml.unstored_attachments(_a, [], 0)[1][1] == "not archived")

# ---- size-cap eviction: oldest-first until back under the cap
_e = [("old.png", 100, 400), ("mid.png", 200, 400), ("new.png", 300, 400)]
check("under cap evicts nothing", ml.files_to_evict(_e, 2000) == [])
check("at cap evicts nothing", ml.files_to_evict(_e, 1200) == [])
check("one over evicts exactly the oldest", ml.files_to_evict(_e, 1199) == ["old.png"])
check("deep over evicts oldest-first until under",
      ml.files_to_evict(_e, 500) == ["old.png", "mid.png"])
check("cap zero evicts everything",
      ml.files_to_evict(_e, 0) == ["old.png", "mid.png", "new.png"])
check("empty cache is a no-op", ml.files_to_evict([], 1) == [])

# ---- ghost-ping forensics: mention extraction + edit-away diff
check("user mentions extracted in order, deduped",
      ml.extract_mentions("<@111> hi <@!222> <@111>") == (["111", "222"], [], False, False))
check("role mention not misread as user",
      ml.extract_mentions("<@&333> ping") == ([], ["333"], False, False))
check("everyone and here flagged",
      ml.extract_mentions("wake up @everyone and @here") == ([], [], True, True))
check("plain text extracts nothing",
      ml.extract_mentions("no pings here, just email@example.com") == ([], [], False, False))
check("empty/None content is safe",
      ml.extract_mentions(None) == ([], [], False, False))

check("edit removing a user ping is caught",
      ml.mentions_removed("<@111> loser", "loser") == (["111"], [], False, False))
check("edit keeping the ping reports nothing",
      ml.mentions_removed("<@111> hey", "<@111> hey there") == ([], [], False, False))
check("everyone edited out is caught",
      ml.mentions_removed("@everyone free nitro", "free nitro") == ([], [], True, False))
check("role ping swapped for user ping reports only the role",
      ml.mentions_removed("<@&333> raid", "<@111> raid") == ([], ["333"], False, False))

print(f"\n{_total - len(_fails)}/{_total} passed")
sys.exit(1 if _fails else 0)
