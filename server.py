"""MACTrack local server. Run: .venv/bin/python server.py"""
import argparse
import fcntl
import hmac
import io
import json
import logging
import math
import os
import re
import secrets
import socketserver
import sqlite3
import sys
import threading
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pypdf

import sources.session
import sources.store
import sources.sync
import sources.zennotes

HERE = Path(__file__).resolve().parent
ADDR = ("127.0.0.1", 8000)
# The one web origin allowed to read and edit through the page routes (MACTrack-web's default).
FRONTEND = "http://127.0.0.1:8001"
MAX_BODY = 20 * 1024 * 1024  # outline PDFs are the largest bodies
MAX_PDF_PAGES = 50  # course outlines are a few pages; bounds pypdf work on untrusted bytes
MAX_DOCX_XML = 10 * 1024 * 1024  # uncompressed word/document.xml cap: bounds zip-bomb work on untrusted bytes
SYNC_PERIOD_MIN = 180  # the timer syncs at start and then after each period (spec MCT-001 AC46)
POLL_PERIOD_S = 60  # the poll compares the bridge folder after each period in seconds (spec MCT-003 AC52)
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
log = logging.getLogger("mactrack")

# AUTOINCREMENT: SQLite never gives the id of a deleted row to a new row, so a new item never gets
# the note or the snapshot record of a deleted item (MCT-003 AC104, AC129). The items table is
# ITEMS_COLUMNS in SCHEMA, and migrate_items() uses it for the rebuild of an old table.
ITEMS_COLUMNS = """(
  id INTEGER PRIMARY KEY AUTOINCREMENT, course TEXT, source TEXT, source_id TEXT, title TEXT, kind TEXT,
  due TEXT, weight REAL, done INTEGER, mark REAL, out_of REAL, url TEXT, progress TEXT,
  closed INTEGER, missing INTEGER DEFAULT 0, overridden TEXT DEFAULT '{}',
  UNIQUE(source, source_id))"""
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS items{ITEMS_COLUMNS};
CREATE TABLE IF NOT EXISTS courses(code TEXT PRIMARY KEY, weights TEXT);
CREATE TABLE IF NOT EXISTS status(source TEXT PRIMARY KEY, status TEXT, error TEXT, synced_at TEXT);
"""

STATUSES = ("ok", "login needed", "error")
ITEM_FIELDS = ("course", "title", "due", "weight", "done", "mark", "out_of", "url", "progress", "closed")
OVERRIDABLE = ("title", "kind", "due", "weight", "done", "mark", "out_of")
SCALARS = (str, int, float, bool, type(None))
TEXT_FIELDS = ("course", "title", "due", "kind", "url", "progress")
NUMBER_FIELDS = ("weight", "mark", "out_of")
BOOL_FIELDS = ("done", "closed")


def field_ok(k, v):
    """Per-field type check at the ingest and override boundaries; null is always allowed."""
    if v is None:
        return True
    if k in NUMBER_FIELDS:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
    if k in BOOL_FIELDS:
        return isinstance(v, bool)
    if k in TEXT_FIELDS:
        return isinstance(v, str)
    return isinstance(v, SCALARS)


def check_fields(fields):
    bad = [k for k, v in fields.items() if not field_ok(k, v)]
    if bad:
        raise ValueError(f"wrong type for {', '.join(bad)}")
KINDS = ("exam", "midterm", "test", "quiz", "lab", "assignment", "homework")


def course_key(s):
    """AC62: first `SUBJECT NNNN` code, uppercased; else the first two words."""
    m = re.search(r"([A-Za-z]+)[ _]*(\d[A-Za-z0-9]{3})", s)
    return f"{m[1]} {m[2]}".upper() if m else " ".join(s.split()[:2]).upper()


def norm_title(title, course):
    """AC36: lowercase, course code removed, punctuation stripped, whitespace collapsed."""
    t = re.sub(re.escape(course).replace(r"\ ", "[ _]*"), "", title, flags=re.I) if course else title
    return " ".join(re.sub(r"[^\w\s]|_", " ", t.lower()).split())


def kind(title):
    """AC90 `practice` first, then AC11/AC80: first keyword in KINDS order that starts a word; else `other`."""
    if re.search(r"\bpractice", title, re.I):
        return "practice"
    return next((k for k in KINDS if re.search(r"\b" + k, title, re.I)), "other")


def category_kind(name):
    """AC46: an outline category's kind; a `practice` category maps to no kind (AC90), so `other`."""
    k = kind(name)
    return "other" if k == "practice" else k


def connect(db):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    return c


def per_course(entries, value_ok, what):
    """[{course, name?, value?}] -> {course key: [{name, value}]} in sent order. Raises ValueError."""
    if entries is None:
        return {}
    if not isinstance(entries, list) or not all(
        isinstance(e, dict) and isinstance(e.get("course"), str)
        and ("name" not in e or (isinstance(e["name"], str) and value_ok(e.get("value", ""))))
        for e in entries
    ):
        raise ValueError(f"{what} must be [{{course, name, value}}] or [{{course}}]")
    out = {}
    for e in entries:
        group = out.setdefault(course_key(e["course"]), [])
        if "name" in e:
            group.append({"name": e["name"], "value": e.get("value", "")})
    return out


def ingest(db, body):
    """Store one source's sync. Raises ValueError on a malformed body (nothing written)."""
    source, items, status = body.get("source"), body.get("items"), body.get("status")
    if not isinstance(source, str) or status not in STATUSES or not isinstance(items, list):
        raise ValueError("need source, status, items[]")
    if source == "manual":  # AC110: only the page creates manual items; syncs never touch them
        raise ValueError("source 'manual' is reserved for items added on the page")
    if not all(isinstance(i, dict) and isinstance(i.get("source_id"), (str, int)) for i in items):
        raise ValueError("each item needs a source_id")
    for i in items:
        check_fields(i)
    is_num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)  # noqa: E731
    is_text = lambda v: isinstance(v, (str, int, float)) and not isinstance(v, bool)  # noqa: E731
    # AC72/AC91: each course named here has its marks/info replaced as a whole; a bare {course}
    # entry names a course that has none. Courses not named are left alone.
    marks_by_course = per_course(body.get("category_marks"), is_num, "category_marks")
    info_by_course = per_course(body.get("course_info"), is_text, "course_info")
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    c = connect(db)
    try:
        with c:  # one transaction
            c.execute("BEGIN IMMEDIATE")
            for code, entries in marks_by_course.items():  # AC72: keyed by the AC36-normalized name
                marks = {norm_title(e["name"], code): e["value"] for e in entries}
                update_weights(c, code, lambda w, m=marks: w.update(category_marks=m))
            for code, entries in info_by_course.items():
                update_weights(c, code, lambda w, e=entries: w.update(info=e))
            if status == "ok":  # AC43/AC50: flag everything, the upserts below clear what is present
                c.execute("UPDATE items SET missing = 1 WHERE source = ?", (source,))
            for i in items:
                row = {k: i[k] for k in ITEM_FIELDS if k in i}  # AC76: only keys sent are updated
                if row.get("course") is not None:
                    row["course"] = course_key(str(row["course"]))
                if "title" in row:
                    row["kind"] = kind(str(row["title"]))
                if status == "ok":
                    row["missing"] = 0
                cols = ["source", "source_id", *row]
                sets = ", ".join(f"{k} = excluded.{k}" for k in row) or "source = source"
                c.execute(
                    f"INSERT INTO items ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))}) "
                    f"ON CONFLICT(source, source_id) DO UPDATE SET {sets}",
                    (source, str(i["source_id"]), *row.values()),
                )
            # Practice items are never due, so they are not tracked; this also clears ones stored before.
            c.execute("DELETE FROM items WHERE source = ? AND kind = 'practice'", (source,))
            c.execute(
                "INSERT OR REPLACE INTO status VALUES (?, ?, ?, ?)",
                (source, status, body.get("error") if status == "error" else None, now),
            )
    finally:
        c.close()


def rows(db, sql):
    c = connect(db)
    try:
        return [dict(r) for r in c.execute(sql)]
    finally:
        c.close()


def set_override(db, item_id, fields, origin=None):
    """AC10: record user edits as {field: {value, at}}. Returns False if the item does not exist.
    MCT-003 AC93: an origin that is not None goes into each entry as `origin` (the bridge gives
    `zennotes`). An edit from the page or from POST /api/items/<id> has no origin key."""
    if not fields or not all(k in OVERRIDABLE for k in fields):
        raise ValueError(f"only {', '.join(OVERRIDABLE)} can be edited")
    check_fields(fields)
    at = datetime.now(timezone.utc).isoformat(timespec="microseconds")  # fixed width: sorts as text
    c = connect(db)
    try:
        c.execute("BEGIN IMMEDIATE")  # read-modify-write of `overridden` without lost updates
        row = c.execute("SELECT overridden FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            c.rollback()
            return False
        o = json.loads(row["overridden"] or "{}")
        mark = {} if origin is None else {"origin": origin}
        o.update({k: {"value": v, "at": at, **mark} for k, v in fields.items()})
        c.execute("UPDATE items SET overridden = ? WHERE id = ?", (json.dumps(o), item_id))
        c.commit()
        return True
    finally:
        c.close()


MANUAL_FIELDS = ("course", "title", "kind", "due", "weight", "mark", "out_of")


def create_item(db, body):
    """AC105: store a page-added item (source `manual`); given due/weight/mark/out_of become user overrides,
    title and kind are plain columns, so a synced row's own title/kind show after a merge. Returns its id."""
    if not isinstance(body, dict) or not all(k in MANUAL_FIELDS for k in body):
        raise ValueError(f"body must be an object with only {', '.join(MANUAL_FIELDS)}")
    check_fields(body)
    if not all(isinstance(body.get(k), str) and body[k].strip() for k in ("course", "title")):
        raise ValueError("need course and title")
    at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    given = {k: v for k, v in body.items() if k != "course" and v is not None}
    row = {"title": body["title"], "kind": kind(body["title"]), "due": None, "weight": None, "mark": None,
           "out_of": None, **given}
    c = connect(db)
    try:
        with c:
            cur = c.execute(
                "INSERT INTO items (course, source, source_id, title, kind, due, weight, mark, out_of, overridden) "
                "VALUES (?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?)",
                (course_key(body["course"]), uuid.uuid4().hex, row["title"], row["kind"], row["due"],
                 row["weight"], row["mark"], row["out_of"],
                 json.dumps({k: {"value": v, "at": at} for k, v in given.items() if k not in ("title", "kind")})),
            )
        return cur.lastrowid
    finally:
        c.close()


def delete_item(db, item_id):
    """AC108: delete a manual item. False if it does not exist; ValueError for a synced item."""
    c = connect(db)
    try:
        with c:
            row = c.execute("SELECT source FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return False
            if row["source"] != "manual":
                raise ValueError("only items added on the page can be deleted")
            c.execute("DELETE FROM items WHERE id = ?", (item_id,))
        return True
    finally:
        c.close()


def parse_due(s):
    """ISO time to an aware datetime (naive = local time), or None."""
    try:
        d = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.astimezone()


def same_assessment(kept, r):
    """AC7/AC8/AC88: a source not yet in the kept group, same course key and norm_title, and dues
    within 1 day when both have one. Outline placeholders never merge (AC84 governs them)."""
    if r["source"] in kept["_sources"] or "outline" in (r["source"], kept["source"]) or kept["course"] != r["course"]:
        return False
    if norm_title(kept["title"] or "", kept["course"] or "") != norm_title(r["title"] or "", r["course"] or ""):
        return False
    da, db_ = parse_due(kept["due"]), parse_due(r["due"])
    return not (da and db_) or abs(da - db_) <= timedelta(days=1)


def apply_overrides(row):
    row.update({k: o["value"] for k, o in row["overridden"].items()})
    return row


def merged_items(db):
    """Raw rows with overrides applied, deduped across sources (AC7/8/9/37/38/48)."""
    out = []
    # AC88/AC109: the kept row is the first by source priority avenue > crowdmark > childsmath > manual.
    raw = rows(db, "SELECT * FROM items ORDER BY CASE source WHEN 'avenue' THEN 0 WHEN 'crowdmark' THEN 1 "
                   "WHEN 'childsmath' THEN 2 WHEN 'manual' THEN 4 ELSE 3 END, id")
    for r in raw:
        r["overridden"] = json.loads(r["overridden"] or "{}")
        apply_overrides(r)
        # ponytail: O(n^2) scan; fine for a student's few hundred items
        kept = next((k for k in out if same_assessment(k, r)), None)
        if kept is None:
            r["_sources"] = {r["source"]}
            r["ids"] = [r["id"]]
            out.append(r)
            continue
        kept["_sources"].add(r["source"])
        kept["ids"].append(r["id"])
        if kept.get("mark") is None and r.get("mark") is not None:
            # A mark only means something with its own out_of: take both from the same row.
            kept["mark"], kept["out_of"] = r["mark"], r.get("out_of")
        for f, v in r.items():  # AC37/AC89: fill the kept row's empty fields, due included
            if kept.get(f) is None:
                kept[f] = v
        for f, o in r["overridden"].items():  # AC38/AC48: union, later edit wins
            if f not in kept["overridden"] or o["at"] > kept["overridden"][f]["at"]:
                kept["overridden"][f] = o
        apply_overrides(kept)
    for r in out:
        del r["_sources"]
        # MCT-003 AC12: `ids` has the ids of all rows in the group. The visible `id` can change
        # when a higher-priority row joins, but an earlier id stays in `ids`.
        r["ids"].sort()
        if r["mark"] is not None:  # AC87: a marked item is done, a mark of 0 included
            r["done"] = True
    return sorted(out, key=lambda r: r["id"])


def bucket_of(name, course, k):
    """AC40/AC46: categories and items of one kind share a bucket; each `other` name is its own."""
    return k if k != "other" else "other:" + norm_title(name or "", course or "")


def course_view(db):
    """GET /api/items body: merged items with outline-derived weights, plus per-course grades."""
    items = merged_items(db)
    outlines = {r["code"]: json.loads(r["weights"]) for r in rows(db, "SELECT * FROM courses") if r["weights"]}
    by_course = {}
    for it in items:
        # AC90: practice items get no bucket, so no weight and no grade
        it["_bucket"] = None if it["kind"] == "practice" else bucket_of(it["title"], it["course"], it["kind"])
        by_course.setdefault(it["course"], []).append(it)

    # Item weights per scheme (AC40/AC52/AC56): bucket weight / N; a user weight override wins.
    for code, its in by_course.items():
        schemes = outlines.get(code, {}).get("schemes") or []
        if not schemes:
            for it in its:
                it["_ws"] = []
            continue  # no outline: keep the stored weight
        # Session default: a placeholder gives way to real items in its bucket (no weight, not graded).
        real = {it["_bucket"] for it in its if it["source"] != "outline"}
        for it in its:
            if it["source"] == "outline" and it["_bucket"] in real:
                it["_bucket"] = None
        n = {}
        for it in its:
            n[it["_bucket"]] = n.get(it["_bucket"], 0) + 1
        bucket_w = [{} for _ in schemes]
        for bw, scheme in zip(bucket_w, schemes):
            for name, w in scheme.items():
                b = bucket_of(name, code, category_kind(name))
                bw[b] = bw.get(b, 0) + w
        for it in its:
            if it["_bucket"] is None:
                it["_ws"], it["weight"] = [None] * len(schemes), None
            elif "weight" in it["overridden"]:
                it["_ws"] = [it["weight"]] * len(schemes)
            else:
                it["_ws"] = [bw[it["_bucket"]] / n[it["_bucket"]] if it["_bucket"] in bw else None for bw in bucket_w]
                it["weight"] = it["_ws"][0]  # AC52: never the ingested (gradebook) weight

    courses = {}
    for code in sorted(set(by_course) | set(outlines), key=str):
        w = outlines.get(code, {})
        marks = w.get("category_marks", {})
        its = by_course.get(code, [])
        best = (None, 0)
        for s, scheme in enumerate(w.get("schemes") or []):
            score = graded = 0
            marked = set()
            for it in its:
                wt = it["_ws"][s] if s < len(it["_ws"]) else None
                if wt and it["mark"] is not None and it["out_of"]:
                    score += wt * it["mark"] / it["out_of"]
                    graded += wt
                    marked.add(it["_bucket"])
            for name, cw in scheme.items():  # AC73/AC74: category mark only for unmarked buckets
                m = marks.get(norm_title(name, code))
                if m is not None and bucket_of(name, code, category_kind(name)) not in marked:
                    score += cw * m / 100
                    graded += cw
            total = sum(scheme.values())
            if graded and (best[0] is None or score / graded * 100 > best[0]):  # AC56: higher scheme
                best = (score / graded * 100, graded / total * 100 if total else 0)
        if not w.get("schemes"):  # no outline: grade from the item weights (synced or entered by hand)
            weighted = [it for it in its if it["weight"] and it["kind"] != "practice"]
            done = [it for it in weighted if it["mark"] is not None and it["out_of"]]
            graded, total = sum(it["weight"] for it in done), sum(it["weight"] for it in weighted)
            if graded:
                best = (sum(it["weight"] * it["mark"] / it["out_of"] for it in done) / graded * 100,
                        graded / total * 100)
        courses[code] = {"grade": best[0], "graded_pct": best[1], "approximate": bool(w.get("approximate")),
                         "info": w.get("info", [])}
    for it in items:
        del it["_bucket"], it["_ws"]
    return {"items": items, "courses": courses}


PCT = r"\d+(?:\.\d+)?(?:\s*[-\u2013]\s*\d+(?:\.\d+)?)?\s*%"
OUTLINE_LINE = re.compile(rf"^[ \t]*(\S.*?)[ .\t]+({PCT})\**[ \t]*$", re.M)  # AC14: `<Name> ... NN%`


def parse_pct(s):
    """AC57/AC58: '20%' -> (20, False); '40-55%' -> (55, True); trailing `*` footnotes ignored."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(?:\s*[-\u2013]\s*(\d+(?:\.\d+)?))?\s*%", str(s).strip().rstrip("*").strip())
    if not m:
        raise ValueError(f"not a percent: {s!r}")
    return float(m[2] or m[1]), m[2] is not None


def outline_categories(text):
    """Outline text -> [{name, weights: [pct string]}] for every `<Name> ... NN%` line, and for every
    table row `<Name>\\t...\\t<pct>\\t<description>` (DOCX rows, COMPSCI 1MD3) whose first percent-only
    cell after the name is its weight."""
    out = []
    for line in text.splitlines():
        m = OUTLINE_LINE.match(line)
        if m:
            out.append({"name": m[1].strip(), "weights": [m[2]]})
            continue
        cells = [c.strip() for c in line.split("\t")]
        pct = next((c for c in cells[1:] if re.fullmatch(rf"{PCT}\**", c)), None)
        if cells[0] and pct:
            out.append({"name": cells[0], "weights": [pct.rstrip("*")]})
    return out


def parse_outline_text(text):
    """AC14: {category name: weight}."""
    return {c["name"]: parse_pct(c["weights"][0])[0] for c in outline_categories(text)}


def pdf_text(data):
    """Text of an outline PDF via pypdf. Raises ValueError for anything pypdf cannot read."""
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise ValueError(f"PDF has more than {MAX_PDF_PAGES} pages")
        return "\n".join(p.extract_text() or "" for p in reader.pages)
    except ValueError:
        raise
    except Exception as e:  # pypdf raises many types on malformed input; never logs content
        raise ValueError(f"unreadable PDF ({type(e).__name__})") from None


def docx_text(data):
    """Text of an outline .docx (stdlib): one line per paragraph, one tab-joined line per table row.
    ElementTree resolves no external entities. Raises ValueError for anything unreadable."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML:
                raise ValueError("word/document.xml too large")
            with z.open(info) as f:
                xml = f.read(MAX_DOCX_XML + 1)  # the declared size can lie; never read past the cap
        if len(xml) > MAX_DOCX_XML:
            raise ValueError("word/document.xml too large")
        root = ET.fromstring(xml)
    except Exception as e:  # zipfile/ET raise many types on malformed input; never logs content
        raise ValueError(f"unreadable DOCX ({type(e).__name__})") from None

    def para(p):
        return "".join(n.text or "" if n.tag == W + "t" else "\t" for n in p.iter() if n.tag in (W + "t", W + "tab"))

    lines = []

    def walk(el):
        for child in el:
            if child.tag == W + "tr":
                lines.append("\t".join(" ".join(para(p) for p in tc.iter(W + "p")).strip()
                                        for tc in child.iter(W + "tc")))
            elif child.tag == W + "p":
                lines.append(para(child))
            else:
                walk(child)

    walk(root)
    return "\n".join(lines)


def update_weights(c, code, change):
    """Read-modify-write one course's weights JSON inside the caller's transaction."""
    row = c.execute("SELECT weights FROM courses WHERE code = ?", (code,)).fetchone()
    w = json.loads(row["weights"]) if row and row["weights"] else {"schemes": [], "approximate": False, "category_marks": {}}
    change(w)
    c.execute("INSERT OR REPLACE INTO courses (code, weights) VALUES (?, ?)", (code, json.dumps(w)))


def store_outline(db, course, categories):
    """AC15/AC55/AC57/AC64/AC47: store weight schemes and one placeholder per `other` category."""
    if not isinstance(course, str) or not course.strip():
        raise ValueError("need a course")
    if not isinstance(categories, list) or not categories or not all(
        isinstance(cat, dict) and isinstance(cat.get("name"), str) and cat["name"].strip()
        and isinstance(cat.get("weights"), list) and cat["weights"] for cat in categories
    ):
        raise ValueError("need categories [{name, weights: [pct, ...]}]")
    # A "Total 100%" line or row sums the table; it is not a category (PDF, DOCX and Simple Syllabus alike).
    categories = [cat for cat in categories if norm_title(cat["name"], None) != "total"]
    if not categories:
        raise ValueError("need categories [{name, weights: [pct, ...]}]")
    parsed = {cat["name"].strip(): [parse_pct(w) for w in cat["weights"]] for cat in categories}
    n = max(len(ws) for ws in parsed.values())
    # A row with fewer columns than the table repeats its last weight in the later schemes.
    schemes = [{name: ws[min(i, len(ws) - 1)][0] for name, ws in parsed.items()} for i in range(n)]
    approximate = any(a for ws in parsed.values() for _, a in ws)
    code = course_key(course)

    def change(w):
        w.update(schemes=schemes, approximate=approximate)

    c = connect(db)
    try:
        with c:
            c.execute("BEGIN IMMEDIATE")
            update_weights(c, code, change)
            keep = [f"{code}:{name}" for name in parsed if category_kind(name) == "other"]
            # Session default: a category gone from the re-posted outline loses its placeholder,
            # unless the user edited it.
            c.execute(
                f"DELETE FROM items WHERE source = 'outline' AND course = ? AND overridden = '{{}}' "
                f"AND source_id NOT IN ({', '.join('?' * len(keep))})",
                (code, *keep),
            )
            for name in parsed:
                if category_kind(name) == "other":
                    # source_id carries the course: two courses can both have "Participation".
                    c.execute(
                        "INSERT INTO items (course, source, source_id, title, kind, weight) "
                        "VALUES (?, 'outline', ?, ?, 'other', ?) ON CONFLICT(source, source_id) "
                        "DO UPDATE SET title = excluded.title, weight = excluded.weight",
                        (code, f"{code}:{name}", name, schemes[0][name]),
                    )
    finally:
        c.close()


def store_outline_file(db, course, data, ctype):
    """Store an outline PDF or DOCX file, as POST /api/outline does with a file body. Raises ValueError."""
    kind = "PDF" if ctype == "application/pdf" else "DOCX"
    cats = outline_categories(pdf_text(data) if kind == "PDF" else docx_text(data))
    if not cats:
        raise ValueError(f"no `<Name> ... NN%` lines found in the {kind}")
    store_outline(db, course, cats)


def run_sync(db, cookies=None, session_path=None, transport=None, now=None):
    """Sync avenue, crowdmark and childsmath into db in this process, with no HTTP request to this
    server (spec MCT-001 AC30). Return {source: status}.

    cookies is a sources.session.SessionSource; None gives the qutebrowser store. session_path None
    gives session.json in the state directory. transport and now are for the tests."""
    db = str(db)
    return sources.sync.run(
        cookies if cookies is not None else sources.session.QutebrowserSource(),
        ingest=lambda body: ingest(db, body),
        store_categories=lambda course, categories: store_outline(db, course, categories),
        outline_file=lambda course, data, ctype: store_outline_file(db, course, data, ctype),
        session_path=session_path, transport=transport, now=now,
    )


def take_lock(path=None):
    """Take the sync lock on sync.lock (spec MCT-001 AC54). Give the file descriptor that holds the
    lock, or None when another holder has it. path None gives sync.lock in the state directory.

    Each call opens a new file descriptor, so two calls in one process also exclude each other. The
    lock is fcntl.flock, so the operating system releases it when the process exits (AC62)."""
    fd = os.open(path or sources.store.lock_path(), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def release_lock(fd):
    """Release the sync lock that take_lock() gave."""
    os.close(fd)


def run_bridge(db, accept=False):
    """Do one run of the ZenNotes bridge (spec MCT-003) for db, and give its sources.zennotes.Result.

    The caller holds sync.lock (AC47). With no MACTRACK_VAULT, do nothing, write no log line and
    give None (plan decision 18). A bad MACTRACK_VAULT or MACTRACK_VAULT_FOLDER value gives one log
    line and a Result with error True, and the run writes no file (AC17, AC50). The callbacks into
    the database run in this process, with no HTTP request (AC34). Each override from the vault
    has the origin `zennotes` (AC93)."""
    config, reason = sources.zennotes.config()
    if config is None:
        if reason == sources.zennotes.NO_VAULT:
            return None
        sources.zennotes.log.error("zennotes: %s", reason)
        result = sources.zennotes.Result()
        result.error = True
        return result
    db = str(db)
    return sources.zennotes.run(
        config,
        view=lambda: course_view(db),
        set_override=lambda item_id, fields: set_override(db, item_id, fields, origin="zennotes"),
        create_item=lambda body: create_item(db, body),
        snapshot_path=sources.store.bridge_path(),
        marker=sources.zennotes.zn_marker(),
        readback=config.readback, accept=accept, course_key=course_key,
    )


def bridge_error(run):
    """Call run(), a bridge run (the caller holds sync.lock, AC47), and give True when the run had an
    error. An exception from the run goes to the log with its type only, because its text can
    contain a secret or a note value (AC41). A run that did nothing (no vault) is no error."""
    try:
        result = run()
    except Exception as e:
        sources.zennotes.log.error("zennotes: the run failed: %s", type(e).__name__)
        return True
    return result is not None and bool(result.error)


def ensure_token(path):
    """Write a random token unless the file holds one already; return the token."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        token = Path(path).read_text().strip()
        if token:
            return token
        fd = os.open(path, os.O_WRONLY | os.O_TRUNC)  # blank file: never run with an empty token
    token = secrets.token_hex(16)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    return token


TOKEN_ROUTES = ("/api/ingest", "/api/outline")
PAGE_ROUTE = re.compile(r"/api/(?:status|items(?:/\d+(?:/delete)?)?)")


class Handler(BaseHTTPRequestHandler):
    cors = None  # origin echoed in Access-Control-Allow-Origin for this request, if any

    def cors_origin(self):
        """The extension's origin on a token route, the frontend's on a page route, else None."""
        origin = self.headers.get("Origin", "")
        path = urlsplit(self.path).path
        if origin.startswith("moz-extension://") and path in TOKEN_ROUTES:
            return origin
        if origin == self.server.frontend and PAGE_ROUTE.fullmatch(path):
            return origin
        return None

    def end_headers(self):
        if self.cors:
            self.send_header("Access-Control-Allow-Origin", self.cors)
            self.send_header("Vary", "Origin")
        super().end_headers()

    def do_OPTIONS(self):
        # Firefox preflights the extension's JSON/X-Token POSTs even with a host permission;
        # browsers preflight the frontend's JSON POSTs.
        self.cors = None
        if not self.host_ok():
            return
        origin = self.cors_origin()
        if not origin:
            return self.send_error(501, "Unsupported method ('OPTIONS')")
        page = origin == self.server.frontend
        self.send_response(204)
        self.send_header("Access-Control-Allow-Methods", "GET, POST" if page else "POST")
        self.send_header("Access-Control-Allow-Headers", "Content-Type" if page else "Content-Type, X-Token")
        self.send_header("Access-Control-Max-Age", "600")
        self.cors = origin
        self.end_headers()

    def host_ok(self):
        port = self.server.server_address[1]
        if self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return True
        self.send_error(403, "Host not allowed")  # DNS-rebinding guard
        return False

    def body(self):
        """Request body, or None after replying 413/400."""
        try:
            n = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_error(400, "Bad Content-Length")
            return None
        if n < 0 or n > MAX_BODY:
            self.send_error(413, "Body too large")
            return None
        return self.rfile.read(n)

    def reply(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, obj):
        self.reply(code, json.dumps(obj).encode(), "application/json")

    def token_ok(self):
        sent = self.headers.get("X-Token", "").encode()
        if sent and self.server.token and hmac.compare_digest(sent, self.server.token.encode()):
            return True
        self.send_error(401)
        return False

    def do_GET(self):
        self.cors = None
        if not self.host_ok():
            return
        self.cors = self.cors_origin()
        db = self.server.db
        if self.path == "/api/items":
            return self.json(200, course_view(db))
        if self.path == "/api/status":
            st = rows(db, "SELECT * FROM status")
            return self.json(200, {r.pop("source"): r for r in st})
        self.send_error(404)

    def do_POST(self):
        self.cors = None
        if not self.host_ok():
            return
        self.cors = self.cors_origin()
        data = self.body()
        if data is None:
            return
        url = urlsplit(self.path)
        if url.path == "/api/sync":
            # The route is not in TOKEN_ROUTES or PAGE_ROUTE, so it has no CORS (spec MCT-001 AC49).
            if not self.token_ok():  # AC47: 401, and no sync starts
                return
            if not self.server.start_sync():  # AC53, AC54: another sync holds sync.lock
                return self.send_error(409, "Conflict", "sync already running")
            return self.json(202, {"ok": True})  # AC48: the sync runs in a thread after this answer
        m = re.fullmatch(r"/api/items(?:/(\d+)(/delete)?)?", url.path)
        if m:
            return self.post_page(m[1] and int(m[1]), bool(m[2]), data)
        if url.path not in ("/api/ingest", "/api/outline"):
            return self.send_error(404)
        if not self.token_ok():  # AC4: 401 before any write
            return
        ctype = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        try:
            if url.path == "/api/outline" and ctype in ("application/pdf", DOCX):
                course = parse_qs(url.query).get("course", [""])[0]
                store_outline_file(self.server.db, course, data, ctype)
            else:
                body = json.loads(data)
                if not isinstance(body, dict):
                    raise ValueError("body must be an object")
                if url.path == "/api/ingest":
                    ingest(self.server.db, body)
                else:  # AC64: JSON outline, no pypdf
                    store_outline(self.server.db, body.get("course"), body.get("categories"))
        except ValueError as e:  # includes JSONDecodeError
            return self.send_error(400, "Bad Request", str(e))  # detail goes in the body, so non-ASCII is safe
        self.json(200, {"ok": True})


    def post_page(self, item_id, delete, data):
        """The page's routes: add (`/api/items`), override (`/<id>`), delete (`/<id>/delete`).
        No token: the page has none. CSRF guard = JSON content type (forces a CORS preflight,
        which do_OPTIONS answers only for the configured frontend origin) + Host allowlist."""
        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            return self.send_error(415, "Content-Type must be application/json")
        try:
            if delete:
                found = delete_item(self.server.db, item_id)
            else:
                fields = json.loads(data)
                if item_id is None:
                    return self.json(201, {"id": create_item(self.server.db, fields)})
                if not isinstance(fields, dict):
                    raise ValueError("body must be an object")
                found = set_override(self.server.db, item_id, fields)
        except ValueError as e:
            return self.send_error(400, "Bad Request", str(e))  # detail goes in the body, so non-ASCII is safe
        if not found:
            return self.send_error(404)
        self.json(200, {"ok": True})


class Server(ThreadingHTTPServer):
    timer_stop = None  # the Event that stops the timer thread of start_timer()
    poll_stop = None  # the Event that stops the poll thread of start_poll() (MCT-003)
    poll_thread = None  # the poll thread of start_poll()
    poll_last = None  # the last poll state of the bridge folder (sources.zennotes.poll_state())

    def server_bind(self):
        # Skip HTTPServer's socket.getfqdn() reverse lookup: it stalls ~35s on this Mac.
        socketserver.TCPServer.server_bind(self)

    def start_sync(self):
        """Take the sync lock, and run self.sync() in a new thread that releases the lock at the end.
        Give False and start no sync when another sync holds the lock, in this process or in another
        process (spec MCT-001 AC53, AC54)."""
        fd = take_lock(self.lock_path)
        if fd is None:
            return False
        try:
            threading.Thread(target=self.locked_sync, args=(fd,), daemon=True).start()
        except BaseException:
            release_lock(fd)
            raise
        return True

    def locked_sync(self, fd):
        try:
            try:
                self.sync()
            except Exception as e:
                # Only the type of the error goes to the log, because its text can contain a secret (AC12).
                log.error("sync failed: %s", type(e).__name__)
            # The bridge runs after each sync, also after a sync that failed, and before the lock is
            # released (MCT-003 AC38, AC47, AC48). A bridge error goes only to the log (AC49).
            self.locked_bridge()
        finally:
            release_lock(fd)

    def locked_bridge(self):
        """Do one bridge run, self.bridge(), while the caller holds sync.lock (MCT-003 AC47).

        After a run with no exception, the poll base is the poll state of the run (Result.poll): the
        mtimes that the run read and the mtimes of its writes. Thus the writes of the run start no
        poll run (AC51, AC52), and a user save during the run starts one. A run with no poll state
        (no scan) gives a new poll scan. After an exception, the poll keeps its old state, so the
        next poll starts a run again (AC118). bridge_error() writes the exception type only (AC41)."""
        done = []

        def run():
            result = self.bridge()
            done.append(result)
            return result
        bridge_error(run)
        if done and self.poll_stop is not None:
            state = getattr(done[0], "poll", None)
            try:
                if state is None:
                    state = self.poll_scan()
            except Exception as e:
                log.error("zennotes: poll scan failed: %s", type(e).__name__)
                return
            with self.poll_mutex:
                self.poll_last = state

    def poll_scan(self):
        """Give the poll state of the bridge folder (sources.zennotes.poll_state()), or None when
        config() gives no bridge folder. This reads no note (AC52)."""
        config, _ = sources.zennotes.config()
        if config is None:
            return None
        return sources.zennotes.poll_state(config)

    def poll_once(self):
        """Do one poll (MCT-003 AC52). Compare the bridge folder with the last state. Start a run only
        when an mtime changed, or a file was added or removed. The first state starts no run.

        The run takes sync.lock with no wait, and holds it while it reads and writes the vault (AC47).
        When another holder has the lock, start no run and keep the old state, so the next poll tries
        again (AC46). Give True when a run started."""
        state = self.poll_scan()
        if state is None:
            return False
        with self.poll_mutex:
            if self.poll_last is None:
                self.poll_last = state
                return False
            if state == self.poll_last:
                return False
        fd = take_lock(self.lock_path)
        if fd is None:
            log.info("zennotes: poll run not started, another run holds the lock")
            return False
        try:
            self.locked_bridge()
        finally:
            release_lock(fd)
        return True

    def start_poll(self, period=POLL_PERIOD_S):
        """Start the poll thread and give it (MCT-003 AC40, AC52). The thread records the bridge folder
        at once, then does poll_once() after each period in seconds.

        With no MACTRACK_VAULT, write exactly one log line, start no thread and give None (AC77). The
        thread catches each exception, writes its type only (AC41, AC118), keeps the old state, and
        continues at the next period."""
        if sources.zennotes.config()[1] == sources.zennotes.NO_VAULT:
            sources.zennotes.log.warning("zennotes: %s", sources.zennotes.NO_VAULT)
            return None
        self.poll_mutex, self.poll_last = threading.Lock(), None
        stop = self.poll_stop = threading.Event()

        def poll():
            first = True
            while True:
                try:
                    if first:
                        state = self.poll_scan()
                        with self.poll_mutex:
                            if self.poll_last is None:
                                self.poll_last = state  # a run after a sync can record it first
                    else:
                        self.poll_once()
                except Exception as e:
                    log.error("zennotes: poll failed: %s", type(e).__name__)
                first = False
                if stop.wait(period):
                    return

        t = self.poll_thread = threading.Thread(target=poll, name="zennotes-poll", daemon=True)
        t.start()
        return t

    def stop_poll(self):
        """Stop the poll thread, and wait for the end of a poll that runs now."""
        if self.poll_stop is not None:
            self.poll_stop.set()
        t = self.poll_thread
        if t is not None and t is not threading.current_thread():
            t.join(30)

    def start_timer(self, period=SYNC_PERIOD_MIN * 60):
        """Start the timer thread and give it. The thread starts a sync at once and then one after each
        period in seconds (AC46). When another sync holds the lock, it starts no sync at that time."""
        stop = self.timer_stop = threading.Event()

        def tick():
            while True:
                try:
                    if not self.start_sync():
                        log.info("timer: sync not started, another sync runs")
                except Exception as e:
                    log.error("timer: sync not started: %s", type(e).__name__)
                if stop.wait(period):
                    return

        t = threading.Thread(target=tick, name="sync-timer", daemon=True)
        t.start()
        return t

    def stop_timer(self):
        if self.timer_stop is not None:
            self.timer_stop.set()

    def server_close(self):
        self.stop_timer()
        self.stop_poll()
        super().server_close()


def create_schema(db):
    """Make the tables of SCHEMA that are not in db, and rebuild an old items table (migrate_items())."""
    c = sqlite3.connect(db)
    try:
        c.executescript(SCHEMA)
        migrate_items(c)
    finally:
        c.close()


def _autoincrement(c):
    sql = c.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'").fetchone()[0]
    return "AUTOINCREMENT" in sql.upper()


def migrate_items(c):
    """Rebuild an items table with no AUTOINCREMENT (a database from before MCT-003 review 2) as
    ITEMS_COLUMNS, in one transaction: make the new table, copy each row with its id and its columns,
    drop the old table, rename the new table, make each index and trigger of the old table again, and
    set sqlite_sequence of `items` to the maximum id. The other tables do not change. The function
    examines the table again in the transaction, so a second call, also from a second process, does
    nothing. If the old table has a column that ITEMS_COLUMNS does not have, the function writes one
    log line and keeps the old table. The function does not support a view on items, or a trigger of
    a different table that uses items: SQLite then stops the rename, the transaction rolls back, and
    the error goes to the caller. The project makes no such view or trigger."""
    if _autoincrement(c):
        return
    level, c.isolation_level = c.isolation_level, None
    try:
        c.execute("BEGIN IMMEDIATE")
        try:
            if not _autoincrement(c):
                extra = [r[0] for r in c.execute(
                    "SELECT sql FROM sqlite_master WHERE tbl_name = 'items' AND type IN ('index', 'trigger') "
                    "AND sql IS NOT NULL")]
                c.execute("DROP TABLE IF EXISTS items_new")
                c.execute("CREATE TABLE items_new" + ITEMS_COLUMNS)
                new = [r[1] for r in c.execute("PRAGMA table_info(items_new)")]
                old = [r[1] for r in c.execute("PRAGMA table_info(items)")]
                lost = [n for n in old if n not in new]
                if lost:
                    # The rebuild would delete these columns and their data. Keep the old table.
                    c.execute("ROLLBACK")
                    log.warning("database: items has unknown columns %s; the AUTOINCREMENT "
                                "migration did not occur", ", ".join(lost))
                    return
                cols = ", ".join(f'"{n}"' for n in old)
                c.execute(f"INSERT INTO items_new ({cols}) SELECT {cols} FROM items")
                c.execute("DROP TABLE items")
                c.execute("ALTER TABLE items_new RENAME TO items")
                for sql in extra:
                    c.execute(sql)
                c.execute("DELETE FROM sqlite_sequence WHERE name IN ('items', 'items_new')")
                c.execute("INSERT INTO sqlite_sequence (name, seq) SELECT 'items', COALESCE(MAX(id), 0) FROM items")
            c.execute("COMMIT")
        except BaseException:
            # An error such as SQLITE_FULL can end the transaction. Then a ROLLBACK gives a second
            # error that hides the first error.
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
    finally:
        c.isolation_level = level


def make_server(addr=ADDR, db=HERE / "tracker.db", token=HERE / "token.txt", frontend=FRONTEND,
                session=None, lock=None):
    """Create the schema and token, return an unstarted server with no timer. Tests pass port 0 and temp paths.

    session and lock None give session.json and sync.lock in the state directory. srv.sync is the sync
    that the timer and POST /api/sync start; tests replace it. srv.bridge is the bridge run after
    each sync (MCT-003 AC38)."""
    create_schema(db)
    srv = Server(addr, Handler)
    srv.db, srv.token, srv.frontend = str(db), ensure_token(token), frontend
    srv.session_path = str(session) if session else sources.store.session_path()
    srv.lock_path = str(lock) if lock else sources.store.lock_path()
    srv.sync = lambda: run_sync(srv.db, session_path=srv.session_path)
    srv.bridge = lambda: run_bridge(srv.db)
    return srv


def sync_once(db):
    """Do one sync into db with no server (spec MCT-001 AC50). Print one `<source>: <status>` line for
    each source (AC51), and give 0 only when all sources are `ok`, else 1 (AC52). When another sync
    holds the lock, do not sync: print `sync already running` and give 1 (AC54).

    After the sync, also after a sync that failed, the bridge runs before the lock is released
    (MCT-003 AC38, AC47, AC48). A bridge error does not change the exit status (AC49)."""
    fd = take_lock()
    if fd is None:
        print("sync already running")
        return 1
    try:
        create_schema(db)
        try:
            statuses = run_sync(db)
        finally:
            bridge_error(lambda: run_bridge(db))
    finally:
        release_lock(fd)
    # Only the source name and its status go to the output: no message, URL or cookie value (AC51).
    for source in sources.sync.SOURCES:
        print(f"{source}: {statuses.get(source, 'error')}")
    return 0 if all(statuses.get(s) == "ok" for s in sources.sync.SOURCES) else 1


def bridge_once(db, accept=False):
    """Do one bridge run into the vault with no sync and no server (MCT-003 AC39, AC44), and give the
    exit status: 0 for a run with no error, else 1. With accept True (--accept-edits), the run sends
    the pending edits and the new vault edits with no limit (AC92). With no MACTRACK_VAULT, write
    exactly one log line, open no file and give 1 (AC43, plan ambiguity A2). When another holder has
    sync.lock, print `sync already running`, write no note and give 1 (AC45)."""
    if sources.zennotes.config()[1] == sources.zennotes.NO_VAULT:
        sources.zennotes.log.warning("zennotes: %s", sources.zennotes.NO_VAULT)
        return 1
    fd = take_lock()
    if fd is None:
        print("sync already running")
        return 1
    try:
        create_schema(db)
        result = []

        def run():
            result.append(run_bridge(db, accept=accept))
            return result[-1]
        # A run that gives None did nothing, because the vault value went away: this is an error.
        return 1 if bridge_error(run) or result[-1] is None else 0
    finally:
        release_lock(fd)


def main(argv=None, db=HERE / "tracker.db"):
    """Run the server, or with --sync do one sync, or with --zennotes do one bridge run, and give the
    exit status. --accept-edits is valid only with --zennotes (MCT-003 AC92, plan ambiguity A10);
    without it, argparse gives exit status 2 and nothing runs. Tests give a temporary db."""
    p = argparse.ArgumentParser(prog="server.py", description="MACTrack local server.")
    once = p.add_mutually_exclusive_group()
    once.add_argument("--sync", action="store_true", help="sync every source once, then exit (no server)")
    once.add_argument("--zennotes", action="store_true",
                      help="update the ZenNotes vault once, with no sync, then exit (no server)")
    p.add_argument("--accept-edits", action="store_true",
                   help="with --zennotes: send the pending edits from the vault to MACTrack, with no limit")
    args = p.parse_args(argv)
    if args.accept_edits and not args.zennotes:
        p.error("--accept-edits needs --zennotes")
    if args.sync:
        return sync_once(db)
    if args.zennotes:
        return bridge_once(db, accept=args.accept_edits)
    srv = make_server(db=db, frontend=os.environ.get("MACTRACK_FRONTEND", FRONTEND))
    srv.start_timer()  # the server listens now: a sync at once, then every SYNC_PERIOD_MIN minutes (AC46)
    srv.start_poll()  # the vault poll after each POLL_PERIOD_S seconds; with no vault, one log line (MCT-003 AC77)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    # The backend log is the "mactrack" logger, to standard error (plan MCT-001, ambiguity 4).
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sys.exit(main())
