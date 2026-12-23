"""/setup mod-log must write the key the mod-log cog actually posts to.

12/23: the command saved `modLogChannelId` to the web API, which nothing in
the bot reads, so a server could pick its log channel, get a green tick, and
never see a log. It now writes `msglog_enabled` + `msglog_channel_id` in
security_config — the same keys cogs/mod_log.py routes on.

    /opt/peepos-reclaimer/venv/bin/python tests/test_setup_modlog.py
Exits non-zero on any failure.
"""
import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
_TMP = tempfile.mkdtemp(prefix="setup-modlog-")
os.environ["TORVEX_SECURITY_DB"] = os.path.join(_TMP, "security_config.db")

from utils.security_config import get_config, set_config, is_enabled  # noqa: E402
from cogs.setup import Setup, modlog_fields, modlog_missing  # noqa: E402
import cogs.mod_log as mod_log  # noqa: E402

_fails = []
_total = 0


def check(name, cond):
    global _total
    _total += 1
    print(f"{'ok  ' if cond else 'FAIL'}  {name}")
    if not cond:
        _fails.append(name)


G, CH = 1584942520444518432, 1585367023700152470

f = modlog_fields(CH)
check("stores the channel under msglog_channel_id, as text", f.get("msglog_channel_id") == str(CH))
check("turns the log on in the same write", f.get("msglog_enabled") == 1)
check("writes nothing else", set(f) == {"msglog_enabled", "msglog_channel_id"})

set_config(G, msglog_enabled=0, msglog_avatars=0)
set_config(G, **modlog_fields(CH))
cfg = get_config(G)
check("after the command the log is enabled", is_enabled(G, "msglog"))
check("other switches on the row are left alone", cfg.get("msglog_avatars") == 0)

guild = SimpleNamespace(id=G, get_channel=lambda cid: SimpleNamespace(id=cid) if cid == CH else None)
ch = mod_log.ModLog._log_channel(SimpleNamespace(KIND_KEYS=mod_log.ModLog.KIND_KEYS), guild, cfg, "users")
check("mod_log routes embeds to that channel", ch is not None and ch.id == CH)

full = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)
check("nothing missing when the bot can post", modlog_missing(full) == [])
ro = SimpleNamespace(view_channel=True, send_messages=False, embed_links=False)
check("view-only channel names what is missing", modlog_missing(ro) == ["Send Messages", "Embed Links"])

names = [c.name for c in Setup.setup.commands]
check("/setup mod-log still exists", "mod-log" in names)
sub = [c.name for c in mod_log.ModLog.msglog.commands]
check("/msglog enable is gone", "enable" not in sub)
check("/msglog disable is kept", "disable" in sub)

print(f"\n{_total - len(_fails)}/{_total} passed")
sys.exit(1 if _fails else 0)
