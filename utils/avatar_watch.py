"""Avatar-signal watcher — the storage and decisions behind cogs/avatar_watch.py.

DIAGNOSTIC, temporary. The identity ledger showed account avatars "changing"
back and forth far faster than a person can change them (sovereign_fold_ichi,
299 flip-backs 11/5-11/24; moeperson 12/7). on_user_update cannot say WHICH
gateway event carried the odd picture, so the cog looks at each
GUILD_MEMBER_UPDATE before discord.py applies it and hands the payload here.

What is kept (avatar_watch.db, table `signals`):
  * every event whose user copy carries a different account avatar from the
    one the bot holds ("mismatch"), and
  * every further member update for that same account for WINDOW_SECS after
    ("window") — so the events AROUND a flip are on record, agreeing ones too.

Nothing here imports discord: it is all plain values, testable anywhere.
"""
import json
import os
import sqlite3
import time
from contextlib import closing

DB_PATH = os.environ.get("AVATAR_WATCH_DB") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "avatar_watch.db"
)

WINDOW_SECS = 600        # keep recording an account this long after its last mismatch
KEEP_DAYS = 14           # rows older than this are deleted
MAX_ROWS_PER_HOUR = 5000  # hard stop so a storm cannot fill the disk
RAW_MAX = 6000           # chars of raw payload kept per row

# The account fields discord.py compares before it raises on_user_update
# (Member._update_inner_user). Snapshot key -> payload key.
USER_FIELDS = (
    ("name", "username"),
    ("avatar", "avatar"),
    ("global_name", "global_name"),
    ("public_flags", "public_flags"),
    ("decoration", "avatar_decoration_data"),
    ("primary_guild", "primary_guild"),
)


def _sku(decoration):
    """The decoration's sku id, however it is held (payload dict or None)."""
    if isinstance(decoration, dict):
        return decoration.get("sku_id")
    return None


def user_snapshot(user):
    """Plain dict of what the bot currently holds for a cached discord User."""
    if user is None:
        return None
    return {
        "name": getattr(user, "name", None),
        "avatar": getattr(user, "_avatar", None),
        "global_name": getattr(user, "global_name", None),
        "public_flags": getattr(user, "_public_flags", 0) or 0,
        "decoration": _sku(getattr(user, "_avatar_decoration_data", None)),
        "primary_guild": getattr(user, "_primary_guild", None),
    }


def payload_user_view(payload_user):
    """The same fields, read out of a gateway user object."""
    return {
        "name": payload_user.get("username"),
        "avatar": payload_user.get("avatar"),
        "global_name": payload_user.get("global_name"),
        "public_flags": payload_user.get("public_flags", 0) or 0,
        "decoration": _sku(payload_user.get("avatar_decoration_data")),
        "primary_guild": payload_user.get("primary_guild"),
    }


def user_changes(snapshot, payload_user):
    """Names of the account fields where the event disagrees with the cache."""
    if snapshot is None:
        return []
    view = payload_user_view(payload_user)
    return [k for k, _ in USER_FIELDS if snapshot.get(k) != view.get(k)]


def member_snapshot(member):
    """Plain dict of the per-server fields the bot holds for a cached Member."""
    if member is None:
        return None
    until = getattr(member, "timed_out_until", None)
    boost = getattr(member, "premium_since", None)
    return {
        "nick": getattr(member, "nick", None),
        "guild_avatar": getattr(member, "_avatar", None),
        "roles": sorted(str(r) for r in (getattr(member, "_roles", None) or [])),
        "timed_out": bool(until),
        "boosting": bool(boost),
        "pending": bool(getattr(member, "pending", False)),
    }


def member_changes(snapshot, data):
    """Names of the per-server fields where the event disagrees with the cache.
    Only fields PRESENT in the payload are compared — it can be a delta."""
    if snapshot is None:
        return []
    out = []
    if "nick" in data and data.get("nick") != snapshot["nick"]:
        out.append("nick")
    if "avatar" in data and data.get("avatar") != snapshot["guild_avatar"]:
        out.append("guild_avatar")
    if "roles" in data and sorted(str(r) for r in (data.get("roles") or [])) != snapshot["roles"]:
        out.append("roles")
    if "communication_disabled_until" in data and bool(data.get("communication_disabled_until")) != snapshot["timed_out"]:
        out.append("timeout")
    if "premium_since" in data and bool(data.get("premium_since")) != snapshot["boosting"]:
        out.append("boost")
    if "pending" in data and bool(data.get("pending")) != snapshot["pending"]:
        out.append("pending")
    return out


class Watch:
    """Decides which events are worth a row, buffers them, writes in batches."""

    def __init__(self, path=None, now=time.time):
        self.path = path or DB_PATH
        self._now = now
        self._until = {}      # uid -> ts the recording window closes
        self._buf = []
        self._hour = None     # (hour bucket, rows taken this hour)
        self.dropped = 0      # rows refused by the hourly cap
        self._init()

    def _conn(self):
        return sqlite3.connect(self.path, timeout=10)

    def _init(self):
        with closing(self._conn()) as c, c:
            c.execute(
                """CREATE TABLE IF NOT EXISTS signals (
                       ts             REAL,
                       event          TEXT,   -- gateway event name
                       guild_id       TEXT,
                       uid            TEXT,
                       why            TEXT,   -- mismatch | window
                       cached_avatar  TEXT,   -- what the bot held before this event
                       payload_avatar TEXT,   -- what this event says
                       user_changed   TEXT,   -- account fields that differ, comma-joined
                       member_changed TEXT,   -- per-server fields that differ
                       user_keys      TEXT,   -- keys present in the event's user object
                       raw            TEXT    -- the event payload (json, truncated)
                   )"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS signals_uid_ts ON signals(uid, ts)")
            c.execute("CREATE INDEX IF NOT EXISTS signals_ts ON signals(ts)")

    def _allow(self, now):
        bucket = int(now // 3600)
        if self._hour is None or self._hour[0] != bucket:
            self._hour = (bucket, 0)
        if self._hour[1] >= MAX_ROWS_PER_HOUR:
            self.dropped += 1
            return False
        self._hour = (bucket, self._hour[1] + 1)
        return True

    def observe(self, event, data, user_snap, member_snap):
        """Look at one raw member event. Returns the reason it was recorded
        ('mismatch' / 'window') or None when it was not worth a row."""
        user = data.get("user") or {}
        uid = str(user.get("id") or "")
        if not uid or user_snap is None or "avatar" not in user:
            return None
        now = self._now()
        differs = user.get("avatar") != user_snap.get("avatar")
        if differs:
            why = "mismatch"
            self._until[uid] = now + WINDOW_SECS
        elif self._until.get(uid, 0) > now:
            why = "window"
        else:
            self._until.pop(uid, None)
            return None
        if not self._allow(now):
            return None
        try:
            raw = json.dumps(data, separators=(",", ":"), default=str)[:RAW_MAX]
        except (TypeError, ValueError):
            raw = ""
        self._buf.append((
            now, event, str(data.get("guild_id") or ""), uid, why,
            user_snap.get("avatar"), user.get("avatar"),
            ",".join(user_changes(user_snap, user)),
            ",".join(member_changes(member_snap, data)),
            ",".join(sorted(user.keys())),
            raw,
        ))
        return why

    def flush(self):
        """Write buffered rows. Returns how many were written."""
        if not self._buf:
            return 0
        rows, self._buf = self._buf, []
        with closing(self._conn()) as c, c:
            c.executemany("INSERT INTO signals VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    def prune(self):
        """Drop rows past KEEP_DAYS and forget closed windows."""
        now = self._now()
        with closing(self._conn()) as c, c:
            n = c.execute("DELETE FROM signals WHERE ts < ?", (now - KEEP_DAYS * 86400,)).rowcount
        for uid in [u for u, t in self._until.items() if t <= now]:
            self._until.pop(uid, None)
        return n
