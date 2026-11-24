"""The childsmath fetcher: the port of childsmath() in background.js (spec MCT-001 AC28).

The fetcher reads the course areas 1bStuff and 1zStuff with GET requests only. It never sends the
form of the marks page (spec 0001 AC78). An area that fails is skipped, a login page fails the
source (AC32), and the source fails when no area could be read.

MATH 1A03 has its outline in Simple Syllabus, with a link on the announcements page. The fetcher
gives the doc codes of these links. It does not read the docs: the sync reads them after all
sources, as readSyllabusDocs() in background.js does.
"""
import logging

from . import html, parse
from .client import FetchError, LoginNeeded

BASE = "https://www.childsmath.ca"
AREAS = ("1bStuff", "1zStuff")

log = logging.getLogger("mactrack")


class NoArea(Exception):
    """No childsmath course area could be read."""


def reason(e):
    """The text of an error for the log. Only a client error gives its text: that text has no secret (AC12, AC13)."""
    return str(e) if isinstance(e, (FetchError, LoginNeeded)) else type(e).__name__


def area_items(client, area, docs):
    """Read one course area and give its items. Add the Simple Syllabus doc codes of its
    announcements page to docs. Raise LoginNeeded for a login page."""
    base = f"{BASE}/childsa/forms/{area}"
    admin = html.text_lines(client.get(f"{base}/student_admin.php").text())
    if parse.childsmath_logged_out(admin):
        raise LoginNeeded(f"{base}/student_admin.php")
    label = parse.childsmath_label(admin)  # spec 0001 AC86
    if not label:
        raise ValueError("no course label with a term on student_admin.php")
    marks = parse.parse_marks(html.text_lines(client.get(f"{base}/marks.php").text()))
    items = parse.apply_marks(parse.childsmath_items(admin, label), marks, label)
    try:
        r = client.get(f"{base}/announce.php")
        codes = parse.ss_doc_codes(html.links(r.text(), r.url))
    except Exception as e:  # as the .catch() in background.js, also a login page here costs only the doc codes
        log.warning("childsmath %s announcements: %s", area, reason(e))
    else:
        docs.extend({"course": label, "code": code} for code in codes)
    return items


def fetch(client):
    """Give {"items": [...], "syllabus_docs": [{"course", "code"}, ...]} for the two course areas.

    An area that the student is not in is skipped. Raise LoginNeeded for a login page, and NoArea
    when no area could be read."""
    items, docs, read = [], [], 0
    for area in AREAS:
        try:
            items += area_items(client, area, docs)
            read += 1
        except LoginNeeded:
            raise
        except Exception as e:
            log.warning("skipped childsmath %s: %s", area, reason(e))
    if not read:
        raise NoArea("no childsmath course area could be read")
    return {"items": items, "syllabus_docs": docs}
