"""The state directory and the session.json store.

The state directory is $XDG_STATE_HOME/mactrack when XDG_STATE_HOME is set and absolute, else
~/.local/state/mactrack (spec MCT-001 AC14, AC63). It is outside the repository (AC19). Only the
functions here make the paths of session.json, sync.lock and zennotes.json.

session.json holds the cookies that a sync received, each with the time at which the backend
received it (AC16, AC61). In this module, the `updated` field of a Cookie from session.json is that
received time. Its contents are secret: no error message from this module contains a cookie value.

session.json can also hold a `replays` object next to `cookies`: {source: Unix seconds}, the start
time of the last SSO replay attempt of avenue and childsmath (AC68, AC69). The object is optional,
so a file of VERSION 1 without it stays valid. A write keeps the replays of the old file.
"""
import json
import math
import os
import tempfile
import time

from .session import Cookie

STATE_NAME = "mactrack"
SESSION_FILE = "session.json"
LOCK_FILE = "sync.lock"
BRIDGE_FILE = "zennotes.json"  # the snapshot of the ZenNotes bridge (spec MCT-003, plan decision 3)
TEMP_PREFIX = ".session.json."
VERSION = 1
REPLAY_SOURCES = ("avenue", "childsmath")  # the sources with a replay time in session.json (AC68, AC69)


def state_dir():
    """Give the state directory, and make it when it is absent (AC14, AC63, AC64).

    os.makedirs() makes the absent parents, and gives mode 0700 to the state directory in the mkdir
    call, so the directory never has a wider mode. The umask can only remove bits. The mode of an
    existing directory does not change (plan, ambiguity 7)."""
    base = os.environ.get("XDG_STATE_HOME", "")
    if base and os.path.isabs(base):
        path = os.path.join(base, STATE_NAME)
    else:
        # A relative or empty XDG_STATE_HOME is not used, so nothing goes below the working directory (AC63).
        path = os.path.expanduser(os.path.join("~", ".local", "state", STATE_NAME))
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def session_path():
    """Give the path of session.json in the state directory. This does not make the file."""
    return os.path.join(state_dir(), SESSION_FILE)


def lock_path():
    """Give the path of sync.lock in the state directory. This does not make the file."""
    return os.path.join(state_dir(), LOCK_FILE)


def bridge_path():
    """Give the path of zennotes.json, the snapshot of the ZenNotes bridge, in the state directory.
    This does not make the file."""
    return os.path.join(state_dir(), BRIDGE_FILE)


def expired(cookie, now):
    """True when the cookie has an expiry time and that time is not after now. A session cookie never expires here."""
    return cookie.expires is not None and cookie.expires <= now


def merge(*groups):
    """Give one cookie for each (host, name, path): the cookie with the newest `updated` time (AC17).

    For a browser cookie, `updated` is its last_update_utc; for a session.json cookie, it is the
    received time. When two times are equal, the cookie of the earlier group wins, so give the
    browser cookies first. In one group, a later cookie wins over an earlier cookie with the same time:
    two Set-Cookie headers of one response have the same received time, and the last header applies."""
    best = {}
    for group in groups:
        mine = {}  # the cookies of this group
        for c in group:
            key = (c.host, c.name, c.path)
            if key in mine:
                if c.updated >= mine[key].updated:
                    mine[key] = c
            else:
                mine[key] = c
        for key, c in mine.items():
            if key not in best or c.updated > best[key].updated:
                best[key] = c
    return list(best.values())


def _record(c):
    return {"host": c.host, "name": c.name, "value": c.value, "path": c.path, "secure": c.secure,
            "expires": c.expires, "received": c.updated}


def _cookie(r):
    """Make a Cookie from one record of session.json. Raise ValueError for a bad record, with no value in the text."""
    ok = (isinstance(r, dict)
          and all(isinstance(r.get(k), str) for k in ("host", "name", "value", "path"))
          and isinstance(r.get("secure"), bool)
          and (r.get("expires") is None or (isinstance(r["expires"], int) and not isinstance(r["expires"], bool)))
          and isinstance(r.get("received"), (int, float)) and not isinstance(r.get("received"), bool))
    if not ok:
        raise ValueError(f"{SESSION_FILE}: bad cookie record")
    return Cookie(r["host"], r["name"], r["value"], r["path"], r["secure"], r["expires"], float(r["received"]))


def load_session(path=None, now=None):
    """Give the cookies of session.json that have not expired. An absent file gives no cookies.

    Raise ValueError when the file is not a session.json of this version."""
    path = path or session_path()
    now = time_now(now)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError:
        raise ValueError(f"{SESSION_FILE}: not JSON") from None
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("cookies"), list):
        raise ValueError(f"{SESSION_FILE}: unknown format")
    return [c for c in map(_cookie, data["cookies"]) if not expired(c, now)]


def _replay_time(value):
    """True when value is a replay time: a finite number of Unix seconds, not a bool."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def load_replays(path=None):
    """Give the replay record of session.json: {source: Unix seconds} for avenue and childsmath (AC68).

    An absent file, a file that is not JSON, a file of another format and a file with no `replays`
    object give {}. A bad entry (a source that is not avenue or childsmath, or a time that is not a
    number) is ignored, so the replay of that source is allowed (plan, ambiguity 13)."""
    path = path or session_path()
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != VERSION or not isinstance(data.get("replays"), dict):
        return {}
    return {k: v for k, v in data["replays"].items() if k in REPLAY_SOURCES and _replay_time(v)}


def write_session(cookies, path=None, now=None, replays=None):
    """Write the cookies that have not expired to session.json, one for each (host, name, path) (AC18).

    The replay record of the old file stays. An entry of replays ({source: Unix seconds}) replaces the
    old entry of that source (AC69). Thus a write of cookies only keeps the record.

    The data goes to a new temporary file from mkstemp() in the same directory, which has mode 0600
    from creation. os.replace() then puts it in the place of session.json, so the file has mode 0600
    also when an old file had another mode (AC14, AC15). On each error, the temporary file is deleted (risk R4)."""
    path = path or session_path()
    now = time_now(now)
    keep = sorted((c for c in merge(cookies) if not expired(c, now)), key=lambda c: (c.host, c.name, c.path))
    record = load_replays(path)
    record.update({k: v for k, v in (replays or {}).items() if k in REPLAY_SOURCES and _replay_time(v)})
    doc = {"version": VERSION, "cookies": [_record(c) for c in keep]}
    if record:
        doc["replays"] = dict(sorted(record.items()))
    data = json.dumps(doc, indent=1).encode()
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=TEMP_PREFIX)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def update_session(received, path=None, now=None, replays=None):
    """Add the received cookies to session.json, and write it (AC16, AC18, AC61).

    A received cookie replaces an older cookie with the same host, name and path. Expired cookies
    of the file are removed. replays is as in write_session() (AC69)."""
    path = path or session_path()
    now = time_now(now)
    write_session(merge(received, load_session(path, now)), path, now, replays)


def time_now(now):
    """Give now, or the current Unix time when now is None."""
    return time.time() if now is None else now
