"""Python port of the pure helpers of extension/parse.js (childsmath and Simple Syllabus).

The port keeps the JavaScript results: a key that parse.js leaves undefined is absent here,
and a JavaScript number that is a whole number is an int here, so the JSON is the same.
JavaScript \\d and \\w are ASCII only, so the patterns use [0-9] and [A-Za-z0-9_].
"""
import re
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
