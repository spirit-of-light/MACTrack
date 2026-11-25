"""The Avenue fetcher: the port of avenue(), optional(), topics(), outline(), syllabusCategories() and
docCategories() in background.js (spec MCT-001 AC24-AC27).

The fetcher reads the active courses, their dropbox folders and submissions, quizzes (with each Next
page), grades and grade values. A tool that answers with an error gives an empty value. A login page
fails the source (AC32).

For each course, the fetcher reads the content TOC and the outline topic. A PDF or DOCX file goes to
the callback outline_file(course, data, ctype). A Simple Syllabus LTI link is replayed: each form is
sent with POST, only to Avenue or Simple Syllabus, for 6 form hops at most (AC26, AC27). Then the
categories of the doc go to the callback store_categories(course, categories). A direct Simple
Syllabus doc link goes to the deferred list "syllabus_docs": the sync reads it after all sources,
as readSyllabusDocs() in background.js does. A content or outline failure costs no items.

A login page in the Simple Syllabus LTI replay does not fail the Avenue source. The fetcher records it
in "syllabus_login", so that the sync can do the Avenue SSO replay (AC43).

No log text has a query string, a cookie value or a form value (AC12, AC13).
"""
import logging
import re
from urllib.parse import quote, urljoin, urlsplit

from . import html, parse
from .client import FetchError, LoginNeeded, safe_url

AVENUE = "https://avenue.cllmcmaster.ca"
SYLLABUS = "https://mcmaster.simplesyllabusca.com"
LTI_HOSTS = frozenset(urlsplit(u).hostname for u in (AVENUE, SYLLABUS))  # the form action origins of AC27
MAX_LTI_HOPS = 6
PDF = "application/pdf"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
URI_COMPONENT_SAFE = "!'()*"  # the characters that encodeURIComponent() of JavaScript does not encode
OUTLINE_TITLE = re.compile(r"outline|syllabus", re.I)
FILE_EXT = re.compile(r"\.(pdf|docx)(?:$|[?#])", re.I)
D2L_LOGIN = re.compile(r"/d2l/login", re.I)

log = logging.getLogger("mactrack")


class LtiError(Exception):
    """The Simple Syllabus LTI replay stopped. The text has no query string and no form value."""


def reason(e):
    """The text of an error for the log. Only an error of this package gives its text: that text has
    no secret (AC12, AC13). Another error gives only its class name."""
    return str(e) if isinstance(e, (FetchError, LoginNeeded, LtiError)) else type(e).__name__


def optional(client, url, empty):
    """GET a JSON tool endpoint. A course without the tool answers with an error: log it and give
    empty. A login page still fails the source."""
    try:
        return client.json(url)
    except LoginNeeded:
        raise
    except Exception as e:
        log.warning("skipped %s: %s", safe_url(url), reason(e))
        return empty


def topics(modules):
    """The topics of the content TOC modules, with the topics of the modules in them, in TOC sequence."""
    out = []
    for m in modules or []:
        out += (m.get("Topics") or []) + topics(m.get("Modules"))
    return out


def lti_origin_allowed(url):
    """True when url has the origin https://avenue.cllmcmaster.ca or https://mcmaster.simplesyllabusca.com (AC27)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme.lower() == "https" and parts.hostname in LTI_HOSTS and port in (None, 443)
            and parts.username is None and parts.password is None)


def origin(url):
    """The scheme and host of url, for a log text with no path and no query string."""
    try:
        parts = urlsplit(url)
        return f"{parts.scheme}://{parts.hostname or ''}"
    except ValueError:
        return "<bad URL>"


def doc_categories(client, code):
    """Give the grading-table categories of the Simple Syllabus doc code. A direct doc link uses the
    session that an earlier LTI launch opened. With no session, api2 answers with HTML: LoginNeeded."""
    data = client.json(f"{SYLLABUS}/api2/doc-full-page-get?code={quote(code, safe=URI_COMPONENT_SAFE)}")
    rows = []
    for c in data["items"][0]["doc_data"]["components"]:
        text = c.get("html") or ""
        rows += html.table_rows(text if isinstance(text, str) else str(text))
    return parse.ss_categories(rows)


def syllabus_categories(client, topic_url):
    """Replay the LTI 1.3 launch of an outline topic (spec 0001 AC54, AC26): the quickLink and the
    componentLaunch page give the toolLaunch path; then send each form with POST until the
    sso-redirect URL has the doc code. Give the categories of that doc."""
    launch = parse.tool_launch_path(client.get(AVENUE + topic_url).text())
    if not launch:
        raise LtiError(f"no toolLaunch path behind {safe_url(AVENUE + topic_url)}")
    r = client.get(AVENUE + launch)
    hop = 0
    while hop < MAX_LTI_HOPS and not parse.ss_code(r.url):
        form = html.first_form(r.text(), r.url)
        if form is None:
            break
        action = form["action"]
        if not lti_origin_allowed(action):  # AC27: the form is not sent
            raise LtiError(f"LTI form posts to {origin(action)}, refused")
        # LTI launch forms are always POST. A GET form would need the fields in the URL.
        r = client.request("POST", action, data=form["fields"], resend_hosts=LTI_HOSTS)  # a 307 or 308: AC27 again
        # Not the login test of client.get(): the chain goes through the Simple Syllabus /ui/lti-login.
        if D2L_LOGIN.search(urlsplit(r.url).path):
            raise LoginNeeded(action)
        if not r.ok:
            raise FetchError(f"{r.status} from LTI hop {safe_url(action)}")
        hop += 1
    code = parse.ss_code(r.url)
    if not code:
        raise LtiError("Simple Syllabus launch did not reach a doc")
    return doc_categories(client, code)


def outline(client, toc_topics, course, outline_file, store_categories, syllabus_docs):
    """Read the outline topic of a course (spec 0001 AC16, AC54, AC96, AC102): a PDF or DOCX file, a
    Simple Syllabus LTI link, or a direct Simple Syllabus doc link. Another topic type is skipped."""
    topic = next((t for t in toc_topics if OUTLINE_TITLE.search(t.get("Title") or "")), None)
    if not topic or not topic.get("Url"):
        return
    url = topic["Url"]
    if topic.get("TypeIdentifier") == "File":
        r = client.get(urljoin(AVENUE, url))
        # By the extension of the file, else by the Content-Type: PDF or DOCX; other types are skipped.
        ext = FILE_EXT.search(url)
        sent = (ext[1] if ext else r.header("Content-Type")).lower()
        ctype = PDF if "pdf" in sent else DOCX if re.search("docx|wordprocessingml", sent) else None
        if not ctype:
            log.warning("outline is not a PDF or DOCX for %s, skipped", course)
            return
        outline_file(course, r.body, ctype)
    elif re.search("type=lti", url, re.I):
        try:
            categories = syllabus_categories(client, url)
        except LoginNeeded as e:
            e.syllabus = True  # a login page in the LTI replay: the sync does the Avenue SSO replay (AC43)
            raise
        store_categories(course, categories)
    elif parse.ss_code(url):
        syllabus_docs.append({"course": course, "code": parse.ss_code(url)})  # the sync reads it later
    else:
        log.warning("outline topic for %s is an unsupported %s, skipped", course, topic.get("TypeIdentifier"))


def fetch(client, outline_file, store_categories):
    """Give {"items", "category_marks", "course_info", "syllabus_docs", "syllabus_login"} for the
    active Avenue courses.

    outline_file(course, data, ctype) gets an outline file. store_categories(course, categories) gets
    the categories of a Simple Syllabus LTI outline. Raise LoginNeeded for a login page of Avenue."""
    courses = client.json(f"{AVENUE}/d2l/le/manageCourses/api/mycourses")["Courses"]
    items, category_marks, course_info, docs = [], [], [], []
    syllabus_login = False
    for c in [x for x in courses if parse._truthy(x.get("IsActive"))]:  # spec 0001 AC53
        code = c["Code"]
        api = f"{AVENUE}/d2l/api/le/1.45/{parse._key(c['OrgUnitId'])}"
        folders = optional(client, f"{api}/dropbox/folders/", [])
        subs = {}
        for f in folders:
            subs[parse._key(f["Id"])] = optional(client, f"{api}/dropbox/folders/{parse._key(f['Id'])}/submissions/", [])
        quizzes, url, seen = [], f"{api}/quizzes/", set()
        while url and url not in seen:  # spec 0001 AC68: follow Next; a Next to a read page ends the loop
            seen.add(url)
            page = optional(client, url, {"Objects": [], "Next": None})
            quizzes += page["Objects"]
            url = urljoin(url, page["Next"]) if parse._truthy(page.get("Next")) else None
        grades = optional(client, f"{api}/grades/", [])
        values = optional(client, f"{api}/grades/values/myGradeValues/", [])
        r = parse.avenue_items({"code": code, "folders": folders, "subs": subs, "quizzes": quizzes,
                                "grades": grades, "values": values})
        items += [{**i, "course": code} for i in r["items"]]
        # A bare {course} entry tells the server that this course was synced, so its old marks and info are replaced.
        category_marks += [{"course": code}] + [{**m, "course": code} for m in r["category_marks"]]
        course_info += [{"course": code}] + [{**i, "course": code} for i in r["course_info"]]
        # A content or outline failure goes to the log, but it never costs the items of the course.
        toc_topics = []
        try:
            toc_topics = topics(client.json(f"{AVENUE}/d2l/api/le/1.75/{parse._key(c['OrgUnitId'])}/content/toc").get("Modules"))
        except Exception as e:
            log.error("content for %s: %s", code, reason(e))
        try:
            outline(client, toc_topics, code, outline_file, store_categories, docs)
        except Exception as e:
            log.error("outline for %s: %s", code, reason(e))
            if getattr(e, "syllabus", False):
                syllabus_login = True
    return {"items": items, "category_marks": category_marks, "course_info": course_info,
            "syllabus_docs": docs, "syllabus_login": syllabus_login}
