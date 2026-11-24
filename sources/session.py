"""The browser session: the SessionSource interface and the qutebrowser cookie store reader.

All cookie access goes through SessionSource (spec MCT-001 AC2). QutebrowserSource reads a copy
of the Chromium SQLite store of qutebrowser and never writes to it (AC7, AC20).
"""
import abc
import os
import sqlite3
import time
from dataclasses import dataclass, field
from urllib.parse import quote

DEFAULT_STORE = "~/.local/share/qutebrowser/webengine/Cookies"
ENV_STORE = "MACTRACK_COOKIES"
ATTEMPTS = 3
RETRY_DELAYS = (0.1, 0.2)  # the wait before attempt 2 and attempt 3; the total stays below 1 second (AC9)
CHROMIUM_EPOCH = 11644473600  # seconds from 1601-01-01 to 1970-01-01 (UTC)
COLUMNS = {"host_key", "name", "value", "encrypted_value", "path", "expires_utc", "is_secure",
           "is_persistent", "last_update_utc"}
CAUSES = ("absent", "unreadable", "locked", "unknown schema")


@dataclass(frozen=True)
class Cookie:
    """One cookie. expires and updated are Unix times in seconds; expires is None for a session cookie.

    The repr and the str do not show the value, so a log of a Cookie contains no secret (AC12, AC13).
    Equality and the hash use the value."""
    host: str
    name: str
    value: str = field(repr=False)
    path: str
    secure: bool
    expires: int | None
    updated: float


class CookieStoreError(Exception):
    """The browser cookie store could not be read. cause is one of CAUSES."""

    def __init__(self, cause):
        assert cause in CAUSES, cause
        self.cause = cause
        super().__init__(f"browser cookie store could not be read: {cause}")


class SessionSource(abc.ABC):
    """The one interface for all cookie access (AC2)."""

    @abc.abstractmethod
    def cookies(self, hosts):
        """Give the cookies of the hosts in `hosts`, exact host names only (AC3). Raise CookieStoreError."""


def chromium_time(us):
    """Convert a Chromium time (microseconds from 1601-01-01 UTC) to a Unix time in seconds."""
    return us / 1_000_000 - CHROMIUM_EPOCH


class QutebrowserSource(SessionSource):
    """The cookies of the qutebrowser store: MACTRACK_COOKIES, else DEFAULT_STORE (AC5, AC6).

    The path is found at each read, so a change of the environment applies to the next read."""

    def __init__(self, path=None):
        self._path = path

    def path(self):
        if self._path:
            return self._path
        return os.environ.get(ENV_STORE) or os.path.expanduser(DEFAULT_STORE)

    def cookies(self, hosts):
        hosts = list(hosts)
        if not hosts:
            return []
        copy = self._copy(self.path())
        try:
            return self._rows(copy, hosts)
        finally:
            copy.close()

    @staticmethod
    def _copy(path):
        """Copy the store into memory with backup(), and close the file at once (AC7, AC8).

        timeout=0 stops the 5-second default wait of sqlite3 on a lock. A locked store gets
        at most ATTEMPTS attempts (AC9)."""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            raise CookieStoreError("absent")
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            raise CookieStoreError("unreadable")
        # quote() encodes "?", "#" and "%" in the path, so the path cannot change the URI or remove mode=ro.
        uri = f"file:{quote(path)}?mode=ro"
        for attempt in range(ATTEMPTS):
            if attempt:
                time.sleep(RETRY_DELAYS[attempt - 1])
            try:
                src = sqlite3.connect(uri, uri=True, timeout=0, isolation_level=None)
            except sqlite3.Error:
                raise CookieStoreError("unreadable") from None
            try:
                # The read transaction gets the shared lock before backup(). backup() itself waits
                # without limit on a busy store, so a locked store must fail here.
                src.execute("BEGIN")
                src.execute("SELECT count(*) FROM sqlite_master").fetchall()
                copy = sqlite3.connect(":memory:")
                try:
                    src.backup(copy)
                except BaseException:
                    copy.close()
                    raise
                return copy
            except sqlite3.Error as e:
                code = getattr(e, "sqlite_errorcode", None)
                if code is not None and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    continue
                if code == sqlite3.SQLITE_NOTADB:
                    raise CookieStoreError("unknown schema") from None
                raise CookieStoreError("unreadable") from None
            finally:
                src.close()
        raise CookieStoreError("locked")

    @staticmethod
    def _rows(db, hosts):
        names = {r[1] for r in db.execute("PRAGMA table_info(cookies)")}
        if not COLUMNS <= names:
            raise CookieStoreError("unknown schema")
        marks = ",".join("?" * len(hosts))
        # Exact host names with IN, never LIKE: ".crowdmark.com" or "evil.avenue.mcmaster.ca" do not match (AC4).
        rows = db.execute(
            "SELECT host_key, name, value, encrypted_value, path, expires_utc, is_secure, is_persistent,"
            f" last_update_utc FROM cookies WHERE host_key IN ({marks}) ORDER BY host_key, name, path",
            hosts,
        ).fetchall()
        out = []
        for host, name, value, encrypted, path, expires, secure, persistent, updated in rows:
            if not value and encrypted:
                continue  # an encrypted value: this reader does not decrypt it (plan, ambiguity 1)
            out.append(Cookie(
                host=host, name=name, value=value, path=path, secure=bool(secure),
                expires=expires // 1_000_000 - CHROMIUM_EPOCH if persistent and expires else None,
                updated=chromium_time(updated),
            ))
        return out
