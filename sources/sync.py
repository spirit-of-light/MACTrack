"""The sync of all sources: the port of sync(), syncAll() and readSyllabusDocs() of the extension
(spec MCT-001 AC9, AC10, AC16, AC17, AC30, AC31, AC33).

A sync reads the browser cookies of the seven hosts and the cookies of session.json, and puts the
newer cookie of each (host, name, path) in one cookie jar (AC17). Then it runs the fetchers of
avenue, crowdmark and childsmath, each in isolation: an exception of one source never stops the
others (AC31). Each source gives one body to the ingest callback. When the callback raises
ValueError, the source gets a status-only `error` body with "server rejected sync: <reason>" (AC33).
After all sources, the sync reads the deferred Simple Syllabus docs. At the end, it writes the
cookies that it received to session.json (AC16, AC61).

When the browser cookie store cannot be read, each source gets `error` with the cause, and the sync
sends no request (AC9, AC10). The sync never writes to the browser cookie store (AC20).

This module does not import server.py. The caller gives the storage functions as callbacks (AC30):
- ingest(body) stores one source body, and raises ValueError for a bad body;
- store_categories(course, categories) stores the outline categories of a course;
- outline_file(course, data, ctype) stores an outline PDF or DOCX file.

No log text and no status message has a query string, a cookie value or a form value (AC12, AC13).
"""
import logging
import time

from . import HOSTS, avenue, childsmath, crowdmark, store
from .avenue import LtiError
from .childsmath import NoArea
from .client import Client, FetchError, LoginNeeded
from .session import CookieStoreError, QutebrowserSource

SOURCES = ("avenue", "crowdmark", "childsmath")
# The errors of this package. Their text has no secret, so it can go to the status table and the log.
SAFE_ERRORS = (FetchError, LoginNeeded, LtiError, NoArea, CookieStoreError)

log = logging.getLogger("mactrack")


def reason(e):
    """The text of an error for the status table or the log. Only an error of this package gives its
    text. Another error gives only its class name, because its text can hold data of a response (AC12)."""
    return str(e) if isinstance(e, SAFE_ERRORS) else f"unexpected {type(e).__name__}"


class Sync:
    """One sync. Use run(); this class keeps the state of the sync between its parts."""

    def __init__(self, cookies, ingest, store_categories, outline_file, session_path=None, transport=None,
                 now=None):
        self.source = cookies if cookies is not None else QutebrowserSource()
        self.ingest, self.store_categories, self.outline_file = ingest, store_categories, outline_file
        self.session_path, self.transport, self.now = session_path, transport, now
        self.client, self.docs, self.statuses = None, [], {}

    def clock(self):
        return time.time() if self.now is None else self.now

    def path(self):
        """The path of session.json. The default path is found only when the sync needs it, so a sync
        that cannot read the browser store does not make the state directory."""
        if self.session_path is None:
            self.session_path = store.session_path()
        return self.session_path

    def jar(self):
        """The browser cookies and the session.json cookies; the newer cookie of each key wins (AC17).
        Raise CookieStoreError when the browser store cannot be read."""
        browser = self.source.cookies(HOSTS)
        try:
            saved = store.load_session(self.path(), self.clock())
        except ValueError as e:  # a bad session.json costs only its cookies; the text has no value
            log.warning("%s, not used", e)
            saved = []
        return store.merge(browser, saved)  # browser cookies first: they win when the times are equal

    def store(self, body):
        """Give the body to the ingest callback. A ValueError gives a status-only error body (AC33)."""
        source = body["source"]
        try:
            self.ingest(body)
        except ValueError as e:
            body = {"source": source, "status": "error", "error": f"server rejected sync: {e}", "items": []}
            log.error("%s: %s", source, body["error"])
            try:
                self.ingest(body)  # one retry only: the error body itself is never retried
            except Exception as e2:
                log.error("%s: status not stored: %s", source, type(e2).__name__)
        except Exception as e:
            log.error("%s: sync not stored: %s", source, type(e).__name__)
            body = {**body, "status": "error"}
        self.statuses[source] = body["status"]

    def fetch(self, source):
        """Run the fetcher of source, and give its body for ingest(). Raise as the fetcher does."""
        if source == "avenue":
            r = avenue.fetch(self.client, self.outline_file, self.store_categories)
        elif source == "crowdmark":
            r = crowdmark.fetch(self.client)
        else:
            r = childsmath.fetch(self.client)
        body = {"source": source, "status": "ok", "items": r["items"]}
        # As syncAll() of the extension: an empty list is not sent.
        for key in ("category_marks", "course_info"):
            if r.get(key):
                body[key] = r[key]
        self.docs += r.get("syllabus_docs") or []
        return body

    def run_source(self, source):
        """Fetch and store one source. An exception gives `login needed` or `error`, and never stops the sync (AC31)."""
        try:
            body = self.fetch(source)
        except LoginNeeded as e:
            log.warning("%s: %s", source, reason(e))
            body = {"source": source, "status": "login needed", "items": []}
        except Exception as e:
            log.error("%s: %s", source, reason(e))
            body = {"source": source, "status": "error", "error": reason(e), "items": []}
        self.store(body)

    def read_docs(self):
        """Read the deferred Simple Syllabus docs. Do this after all sources, so that an LTI launch of an
        earlier course has opened the Simple Syllabus session. Each failure goes to the log only."""
        for d in self.docs:
            try:
                self.store_categories(d["course"], avenue.doc_categories(self.client, d["code"]))
            except Exception as e:
                log.warning("Simple Syllabus outline for %s: %s", d["course"], reason(e))
        self.docs = []

    def save(self):
        """Add the received cookies to session.json (AC16, AC18, AC61). A write error goes to the log
        only: the sources are already stored."""
        received = self.client.received
        if not received:
            return
        try:
            try:
                store.update_session(received, self.path(), self.clock())
            except ValueError as e:  # a bad session.json: write only the received cookies
                log.warning("%s, replaced", e)
                store.write_session(received, self.path(), self.clock())
        except Exception as e:
            log.error("%s not written: %s", store.SESSION_FILE, type(e).__name__)

    def run(self):
        try:
            cookies = self.jar()
        except CookieStoreError as e:  # AC9, AC10: each source gets the error, and no request goes out
            log.error("%s", e)
            for source in SOURCES:
                self.store({"source": source, "status": "error", "error": str(e), "items": []})
            return dict(self.statuses)
        self.client = Client(cookies, transport=self.transport, clock=self.clock)
        for source in SOURCES:
            self.run_source(source)
        self.read_docs()
        self.save()
        return dict(self.statuses)


def run(cookies, ingest, store_categories, outline_file, session_path=None, transport=None, now=None):
    """Sync all sources, and give {source: status} for avenue, crowdmark and childsmath.

    cookies is a SessionSource; None gives QutebrowserSource(). session_path None gives session.json
    in the state directory. transport None gives the urllib transport. now is a Unix time in seconds
    for all the times of the sync; None gives the current time."""
    return Sync(cookies, ingest, store_categories, outline_file, session_path, transport, now).run()
