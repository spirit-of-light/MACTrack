"""Python port of the pure helpers of extension/parse.js (childsmath, Simple Syllabus, Avenue and Crowdmark).

The port keeps the JavaScript results: a key that parse.js leaves undefined is absent here,
and a JavaScript number that is a whole number is an int here, so the JSON is the same.
JavaScript \\d and \\w are ASCII only, so the patterns use [0-9] and [A-Za-z0-9_].
"""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlsplit

_UNSET = object()  # a JavaScript argument or key that is undefined

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december"]
_W = "[A-Za-z0-9_]"
_B = rf"(?:(?<={_W})(?!{_W})|(?<!{_W})(?={_W}))"  # JavaScript \b
TITLE_LINE = re.compile(r"[A-Za-z][A-Za-z0-9 ]*#[0-9]+")  # "Assignment #4", "Matlab Lab #2"
FRACTION = re.compile(r"([0-9]+(?:\.[0-9]+)?)/([0-9]+(?:\.[0-9]+)?)")
NOT_POSTED = "Marks for the class not posted yet."
COURSE_LABEL = re.compile(rf"{_B}[A-Za-z]+\s*[0-9][A-Za-z0-9]{{3}}{_B}.*{_B}[FWS][0-9]{{2}}{_B}")
TERM = re.compile(rf"{_B}[FWS]([0-9]{{2}}){_B}", re.I)
DUE = re.compile(r"([0-9]{1,2}):([0-9]{2})\s*(am|pm)\s+on\s+[A-Za-z]+\s+([A-Za-z]+)\s+([0-9]{1,2})", re.I)
# A cell that is only a percent ("10%", "1.5 %", "0-5%**"); same shape as server.parse_pct.
PCT_CELL = re.compile(r"[0-9]+(\.[0-9]+)?\s*([-–]\s*[0-9]+(\.[0-9]+)?\s*)?%\s*\**")
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
SS_HOST = "mcmaster.simplesyllabusca.com"


def _js_str(v):
    """String(v) and template text of JavaScript for the values that the helpers can get."""
    return "undefined" if v is _UNSET else "null" if v is None else str(v)


def _number(s):
    """Number(s) of a FRACTION part: an int when it is a whole number, as JSON gives it."""
    n = float(s)
    return int(n) if n.is_integer() else n


def norm_title(s):
    """normTitle() of parse.js: a copy of server.norm_title for the childsmath labels (AC71)."""
    return " ".join(re.sub(r"[^A-Za-z0-9\s]", " ", s.lower()).split())


def label_title(label):
    """AC71: "Test #1 Mark:" -> "Test #1"."""
    t = re.sub(r":\s*$", "", label)
    t = re.sub(r"\s*Mark\s*$", "", t, flags=re.I)
    return re.sub(r":\s*$", "", t).strip()


def due_date(s, term):
    """AC69: "11:59pm on Tuesday October 20" and term "F26" -> "2026-10-20T23:59", else None."""
    m = DUE.search(s)
    t = TERM.search(term or "")
    month = MONTHS.index(m[4].lower()) if m and m[4].lower() in MONTHS else -1
    if not m or not t or month < 0:
        return None
    hour = int(m[1]) % 12 + (12 if m[3].lower() == "pm" else 0)
    return f"20{t[1]}-{month + 1:02}-{m[5].zfill(2)}T{hour:02}:{m[2]}"


def childsmath_label(lines):
    """AC86: the last course-label line ("Math 1B03 F26") before the first item title, else None."""
    label = None
    for line in (l.strip() for l in lines):
        if TITLE_LINE.fullmatch(line):
            break
        if COURSE_LABEL.search(line):
            label = line
    return label


def childsmath_logged_out(lines):
    """AC21: the childsmath login page (HTTP 200) in place of student_admin.php."""
    text = "\n".join(l.strip() for l in lines)
    if re.search(r"student admin page|log ?out|your courses:", text, re.I):
        return False
    return bool(re.search(rf"{_B}macid{_B}|sign ?in|log ?in", text, re.I))


def childsmath_items(lines, course_label=_UNSET):
    """AC25/AC59/AC60/AC70: student_admin text lines -> items. A block is a title line and
    the lines up to the next title."""
    if course_label is _UNSET:
        course_label = childsmath_label(lines)
    blocks = []
    for line in (l.strip() for l in lines):
        if TITLE_LINE.fullmatch(line):
            blocks.append([line])
        elif blocks:
            blocks[-1].append(line)
    seen, items = {}, []
    for title, *rest in blocks:
        seen[title] = seen.get(title, 0) + 1
        due = re.search(r"\(Due date:\s*([^)]*)\)", " ".join(rest))
        progress = next((l for l in rest if FRACTION.fullmatch(l)), None)
        closed = "(withanswers,andmarks)" in re.sub(r"\s+", "", "".join(rest)).lower()
        p = progress and FRACTION.fullmatch(progress)
        suffix = f"#{seen[title]}" if seen[title] > 1 else ""
        item = {"source_id": f"{_js_str(course_label)}:{title}{suffix}", "course": course_label, "title": title,
                "due": due_date(due[1], course_label) if due else None, "progress": progress}
        if closed:
            item["closed"] = True
        if closed or (p and float(p[1]) == float(p[2])):
            item["done"] = True
        items.append(item)
    return items


def parse_marks(lines):
    """AC71/AC76: marks text lines -> [{label, mark, out_of}], or [{label}] when not posted yet."""
    out = []
    ls = [l.strip() for l in lines]
    for i in range(len(ls) - 1):
        if not ls[i].endswith(":"):
            continue
        f = FRACTION.fullmatch(ls[i + 1])
        if f:
            out.append({"label": ls[i], "mark": _number(f[1]), "out_of": _number(f[2])})
        elif ls[i + 1] == NOT_POSTED:
            out.append({"label": ls[i]})
    return out


def apply_marks(items, marks, course_label=_UNSET):
    """AC71/AC76/AC77: a copy of the items with the marks; an unmatched "Test #N" becomes a new test item."""
    if course_label is _UNSET and items:
        course_label = items[0].get("course", _UNSET)
    out = [dict(i) for i in items]
    for m in marks:
        title = label_title(m["label"])
        it = next((i for i in out if norm_title(i["title"]) == norm_title(title)), None)
        if it is None and re.fullmatch(r"test\s*#[0-9]+", title, re.I):
            it = {"source_id": f"{_js_str(course_label)}:{title}", "course": course_label, "title": title, "kind": "test"}
            if course_label is _UNSET:
                del it["course"]  # JSON.stringify omits an undefined key
            out.append(it)
        if it is not None and "mark" in m:
            it.update(mark=m["mark"], out_of=m["out_of"])
    return out


# ---- Simple Syllabus (AC54/AC55) ----

def ss_categories(rows):
    """Grading-table rows (cell texts) -> [{name, weights: [raw % strings]}]; a row without a % cell is dropped."""
    out = []
    for cells in rows:
        cells = [_js_str(c).strip() for c in cells]
        if not cells:
            continue  # parse.js gives no weights for an empty row, so it drops it
        weights = [c for c in cells[1:] if PCT_CELL.fullmatch(c)]
        if weights:
            out.append({"name": cells[0], "weights": weights})
    return out


def ss_code(url):
    """The final sso-redirect URL -> the doc code ("/doc/" removed), else None.
    A direct doc link, as the outline topic of MATH 1B03, is /<locale>/doc/<code>/<slug>.
    As new URL() in parse.js, a URL without a scheme (a relative link) gives None."""
    url = url.strip()
    if not SCHEME.match(url):
        return None
    try:
        u = urlsplit(url)
        host = u.hostname
    except ValueError:
        return None
    doc = next((v for k, v in parse_qsl(u.query, keep_blank_values=True) if k == "doc_url"), "")
    if doc:
        return re.sub(r"^/doc/", "", doc)
    m = host == SS_HOST and re.match(r"/(?:[A-Za-z0-9_-]+/)?doc/([A-Za-z0-9_]+)", u.path)
    return m[1] if m else None


def ss_doc_codes(hrefs):
    """Page links -> the unique Simple Syllabus doc codes (the outline of MATH 1A03 is linked from childsmath)."""
    return list(dict.fromkeys(c for c in map(ss_code, hrefs) if c))


def tool_launch_path(html):
    """The componentLaunch HTML -> the toolLaunch path with "&amp;" changed to "&", else None."""
    m = re.search(r"[\"'](/d2l/le/lti/[^\"']*toolLaunch[^\"']*)[\"']", html)
    return m[1].replace("&amp;", "&") if m else None


# ---- JavaScript value rules for the Avenue and Crowdmark port ----

def _get(obj, key):
    """obj[key] of JavaScript: _UNSET when the key is absent."""
    return obj.get(key, _UNSET) if isinstance(obj, dict) else _UNSET


def _nullish(v):
    """v == null of JavaScript: true for null and undefined."""
    return v is None or v is _UNSET


def _truthy(v):
    """Boolean(v) of JavaScript: an empty list or dict is true, 0, "" and NaN are false."""
    if v is None or v is _UNSET or v is False:
        return False
    if isinstance(v, (int, float)):
        return v == v and v != 0
    if isinstance(v, str):
        return v != ""
    return True


def _key(v):
    """String(v) of JavaScript for an object key or a template part: 101.0 -> "101", True -> "true"."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return _js_str(v)


def _json_number(n):
    """The JSON value of a JavaScript number: NaN and Infinity are null, a whole number is an int."""
    if isinstance(n, float):
        if n != n or n in (float("inf"), float("-inf")):
            return None
        if n.is_integer():
            return int(n)
    return n


def _has_length(v):
    """(v || []).length > 0 of JavaScript for a list or a text."""
    return isinstance(v, (list, str)) and len(v) > 0


def _clean(row):
    """A copy of the row without the undefined keys, as JSON.stringify gives it."""
    return {k: v for k, v in row.items() if v is not _UNSET}


# ECMAScript date time string format: YYYY, YYYY-MM, YYYY-MM-DD, then THH:mm, :ss, .sss, Z or +HH:mm.
JS_DATE = re.compile(r"([+-][0-9]{6}|[0-9]{4})(?:-([0-9]{2})(?:-([0-9]{2}))?)?"
                     r"(?:T([0-9]{2}):([0-9]{2})(?::([0-9]{2})(?:\.([0-9]{1,9}))?)?(Z|[+-][0-9]{2}:[0-9]{2})?)?")


def _js_time(v):
    """new Date(v).getTime() / 1000 of JavaScript for an ISO string or a number of milliseconds, else None (NaN).
    A date without a time is UTC; a date and time without Z or an offset is local time.
    Other text, which V8 can also read, gives None here. Avenue sends ISO text."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v / 1000 if v == v else None
    if not isinstance(v, str):
        return None
    m = JS_DATE.fullmatch(v)
    if not m:
        return None
    year, month, day, hour, minute, sec, frac, zone = m.groups()
    try:
        d = datetime(int(year), int(month or 1), int(day or 1), int(hour or 0), int(minute or 0), int(sec or 0),
                     int((frac or "0")[:3].ljust(3, "0")) * 1000)
    except ValueError:
        return None
    if hour is None or zone == "Z":
        return d.replace(tzinfo=timezone.utc).timestamp()
    if zone:
        offset = timedelta(hours=int(zone[1:3]), minutes=int(zone[4:6]))
        return d.replace(tzinfo=timezone(offset if zone[0] == "+" else -offset)).timestamp()
    return d.timestamp()  # a naive datetime is local time, as in JavaScript


# ---- Avenue (AC23, AC52, AC65-AC68, AC72, AC79, AC81, AC85, AC87, AC91) ----

TERM_MONTH = {"9": "09", "1": "01", "5": "05"}  # the term digit of an Avenue Code -> the first month


def term_start(code):
    """AC85: the Avenue Code suffix _2YYT (T: 9 Fall, 1 Winter, 5 Spring/Summer) -> "YYYY-MM-DD", else None."""
    m = re.search(r"_2([0-9]{2})([159])\Z", code if isinstance(code, str) else "")
    return f"20{m[1]}-{TERM_MONTH[m[2]]}-01" if m else None


def avenue_items(data):
    """{code, folders, subs, quizzes, grades, values} -> {items, category_marks, course_info}.
    The items have no course (the caller adds it) and never a weight (AC52).
    The keys of subs are the folder Ids as text, as in JSON; an int key is also found."""
    code = _get(data, "code")
    folders = data.get("folders", [])
    subs = data.get("subs", {})
    quizzes = data.get("quizzes", [])
    all_grades = data.get("grades", [])
    values = data.get("values", [])

    value, category_marks = {}, []
    for v in values:
        if _get(v, "GradeObjectTypeName") != "Category":
            value[_key(_get(v, "GradeObjectIdentifier"))] = v
        elif _truthy(_get(v, "PointsDenominator")):
            num = _get(v, "PointsNumerator")
            num = float("nan") if num is _UNSET else 0 if num is None else num
            category_marks.append(_clean({"name": _get(v, "GradeObjectName"),
                                          "value": _json_number(num / v["PointsDenominator"] * 100)}))

    def grade_row(g):
        v = value.get(_key(_get(g, "Id")))
        return {"source_id": f"grade:{_key(_get(g, 'Id'))}", "title": _get(g, "Name"),
                "mark": _get(v, "PointsNumerator") if v is not None else None,
                "out_of": _get(v, "PointsDenominator") if v is not None else _get(g, "MaxPoints"),
                "done": v is not None and not _nullish(_get(v, "PointsNumerator"))}

    def fill(row, g):
        """AC67/AC81: the gradebook mark fills only an empty mark."""
        gr = grade_row(g)
        if _nullish(row["mark"]) and not _nullish(gr["mark"]):
            row.update(mark=gr["mark"], out_of=gr["out_of"])
        if _nullish(row["out_of"]):
            row["out_of"] = gr["out_of"]

    # AC91: a gradebook item that is not Numeric (for example Text: the lab room) is course info, not an item.
    def numeric(g):
        return _nullish(_get(g, "GradeType")) or _get(g, "GradeType") == "Numeric"

    grades = [g for g in all_grades if numeric(g)]
    course_info = []
    for g in all_grades:
        if not numeric(g):
            v = value.get(_key(_get(g, "Id")))
            shown = _get(v, "DisplayedGrade") if v is not None else _UNSET
            course_info.append(_clean({"name": _get(g, "Name"), "value": shown if _truthy(shown) else ""}))
    used = set()
    by_id = {_key(_get(g, "Id")): g for g in grades}

    items = []
    for f in folders:
        fid = _get(f, "Id")
        entries = subs.get(_key(fid), subs.get(fid, _UNSET)) if isinstance(fid, (int, float, str)) else _UNSET
        entries = entries if _truthy(entries) else []
        graded = next((e for e in entries if _truthy(_get(e, "Feedback")) and _truthy(_get(e["Feedback"], "IsGraded"))), None)
        assessment = _get(f, "Assessment")
        row = {"source_id": f"dropbox:{_key(fid)}", "title": _get(f, "Name"), "due": _get(f, "DueDate"),
               "out_of": _get(assessment, "ScoreDenominator") if _truthy(assessment) else None,
               "done": any(_has_length(_get(e, "Submissions")) for e in entries),
               "mark": _get(graded["Feedback"], "Score") if graded is not None else None}
        g = None if _nullish(_get(f, "GradeItemId")) else by_id.get(_key(f["GradeItemId"]))
        if g is not None:
            fill(row, g)
            used.add(_get(g, "Id"))
        row["done"] = row["done"] or not _nullish(row["mark"])  # AC87
        items.append(row)

    for q in quizzes:
        row = {"source_id": f"quiz:{_key(_get(q, 'QuizId'))}", "title": _get(q, "Name"), "due": _get(q, "DueDate"),
               "mark": None, "out_of": None}
        # AC79: the GradeItemId when it is there; the normalized title only when it is null.
        if not _nullish(_get(q, "GradeItemId")):
            g = by_id.get(_key(q["GradeItemId"]))
        else:
            g = next((x for x in grades if _get(x, "Id") not in used and norm_title(x["Name"]) == norm_title(q["Name"])), None)
        if g is not None:
            fill(row, g)
            used.add(_get(g, "Id"))
        row["done"] = not _nullish(row["mark"])
        items.append(row)

    items += [grade_row(g) for g in grades if _get(g, "Id") not in used]  # AC66
    # AC85: remove the dropbox and quiz rows due before the term of the course (gradebook rows have no due).
    start = term_start(code)
    start_time = start and _js_time(f"{start}T00:00:00")

    def current(i):
        if not start or not _truthy(_get(i, "due")):
            return True
        t = _js_time(i["due"])
        return t is not None and t >= start_time  # an invalid date is NaN, and NaN >= x is false

    return {"items": [_clean(i) for i in items if current(i)], "category_marks": category_marks,
            "course_info": course_info}


# ---- Crowdmark (AC24) ----

# StringNumericLiteral of JavaScript: Number() of other text is NaN.
JS_NUMBER = re.compile(r"[+-]?(?:Infinity|(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
                       r"|0[xX][0-9a-fA-F]+|0[oO][0-7]+|0[bB][01]+")


def crowdmark_num(v):
    """num() of parse.js: Crowdmark JSON:API sends totals as text ("19.5"); absent, blank or junk -> None."""
    if _nullish(v):
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return _json_number(v)
    if not isinstance(v, str):
        return None  # an array or object; parse.js gives null for these in all but rare cases
    s = v.strip()
    if not JS_NUMBER.fullmatch(s):
        return None
    if s[:2].lower() in ("0x", "0o", "0b"):
        return int(s, 0)
    return _json_number(float(s))


def crowdmark_items(assignments, results_by_id=None):
    """The assignments JSON:API document and {assignment id: results document} -> items."""
    results_by_id = results_by_id or {}
    included = _get(assignments, "included")
    masters = {}
    for x in included if _truthy(included) else []:
        attrs = _get(x, "attributes")
        masters[_key(_get(x, "id"))] = attrs if _truthy(attrs) else {}
    items = []
    data = _get(assignments, "data")
    for a in data if _truthy(data) else []:
        at = _get(a, "attributes")
        at = at if _truthy(at) else {}
        rel = _get(a, "relationships")
        rel = _truthy(rel) and _get(rel, "exam-master")
        rel = _truthy(rel) and _get(rel, "data")
        em = masters.get(_key(_get(rel, "id"))) if _truthy(rel) else None
        em = em if _truthy(em) else {}
        res = results_by_id.get(_key(_get(a, "id"))) if _truthy(_get(at, "marks-sent-at")) else None
        r = _get(res, "data") if _truthy(res) else None
        r = _get(r, "attributes") if _truthy(r) else None
        r = r if _truthy(r) else None
        items.append(_clean({"source_id": f"assignment:{_key(_get(a, 'id'))}", "title": _get(em, "title"),
                             "due": _get(at, "due"), "done": _truthy(_get(at, "submitted-at")),
                             "mark": crowdmark_num(_get(r, "total-after-penalty")) if r is not None else None,
                             "out_of": crowdmark_num(_get(em, "total-points")) if r is not None else None}))
    return items
