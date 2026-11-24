"""Standard-library replacement for the DOMParser calls of extension/background.js."""
from html.parser import HTMLParser
from urllib.parse import urljoin

# Elements that can be in <head>. A start tag of another element starts the body (HTML tree rules).
HEAD_TAGS = {"html", "head", "title", "meta", "link", "style", "script", "base", "noscript",
             "template", "basefont", "bgsound"}
HEAD_TEXT = {"title", "style", "script", "noscript", "template"}  # their text before the body is head text


class _Lines(HTMLParser):
    """Text nodes under <body>. html.parser can split one text node into more data calls,
    so the text is kept until the next tag or comment, as the DOM keeps it in one node."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.text, self.body, self.head_text = [], [], False, 0

    def _flush(self):
        line = "".join(self.text).strip()
        if line and self.body:
            self.lines.append(line)
        self.text = []

    def handle_starttag(self, tag, attrs):
        self._flush()
        if self.body:
            return
        if tag not in HEAD_TAGS:
            self.body = True
        elif tag in HEAD_TEXT:
            self.head_text += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        self._flush()
        if not self.body and tag in HEAD_TEXT and self.head_text:
            self.head_text -= 1

    def handle_data(self, data):
        # Text that is not white space and not in a head element starts the body.
        if not self.body and not self.head_text and data.strip():
            self.body = True
        self.text.append(data)

    def handle_comment(self, data):
        self._flush()

    def handle_decl(self, decl):
        self._flush()

    def handle_pi(self, data):
        self._flush()

    def close(self):
        super().close()
        self._flush()


def text_lines(html):
    """HTML -> the trimmed, non-empty text nodes under <body>, as textLines() in background.js."""
    p = _Lines()
    p.feed(html)
    p.close()
    return p.lines


class _Links(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.links = base, []

    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get("href")
        if tag == "a" and href is not None:
            self.links.append(urljoin(self.base, href.strip()))

    handle_startendtag = handle_starttag


def links(html, base):
    """HTML -> the href of each <a href>, resolved against the page URL, as a.href gives it."""
    p = _Links(base)
    p.feed(html)
    p.close()
    return p.links


class _Tables(HTMLParser):
    """Rows of `table tr` with the text of each th or td cell. A cell or a row without an end tag
    ends at the next cell, row or table end. A cell also gets the text of a table in it."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows, self.depth, self.open = [], 0, []  # open: [kind, table depth, row or cell]

    def _close(self, kinds):
        while self.open and self.open[-1][1] == self.depth and self.open[-1][0] in kinds:
            self.open.pop()

    def _row(self):
        row = []
        self.rows.append(row)
        self.open.append(["row", self.depth, row])

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.depth += 1
        elif not self.depth:
            return
        elif tag == "tr":
            self._close({"cell", "row"})
            self._row()
        elif tag in ("td", "th"):
            self._close({"cell"})
            if not (self.open and self.open[-1][0] == "row" and self.open[-1][1] == self.depth):
                self._row()  # a cell with no <tr> gets an implied row
            cell = []
            self.open[-1][2].append(cell)
            self.open.append(["cell", self.depth, cell])

    def handle_endtag(self, tag):
        if not self.depth:
            return
        if tag in ("td", "th"):
            self._close({"cell"})
        elif tag == "tr":
            self._close({"cell", "row"})
        elif tag == "table":
            self._close({"cell", "row"})
            self.depth -= 1

    def handle_data(self, data):
        for kind, _, cell in self.open:
            if kind == "cell":
                cell.append(data)


def table_rows(html):
    """HTML -> [[cell text, ...] for each `table tr`], as the textContent of its th and td cells."""
    p = _Tables()
    p.feed(html)
    p.close()
    return [["".join(cell) for cell in row] for row in p.rows]


class _Form(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form, self.inside = None, False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and self.form is None:
            self.form = {"action": a.get("action"), "method": (a.get("method") or "get").lower(), "fields": []}
            self.inside = True
        elif tag == "input" and self.inside and a.get("name") is not None:
            self.form["fields"].append((a["name"], a.get("value") or ""))

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def first_form(html, base):
    """HTML -> the first <form> as {action, method, fields: [(name, value)]}, else None.
    The action is resolved against the page URL. A form with no action posts to the page URL."""
    p = _Form()
    p.feed(html)
    p.close()
    if p.form is not None:
        p.form["action"] = urljoin(base, (p.form["action"] or "").strip())
    return p.form


class _Forms(HTMLParser):
    """Each <form> with its input, select, textarea and button fields. As in the DOM, a <form> start
    tag in an open form does not start a new form, and a field outside a form is not in a form."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms, self.inside = [], False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form" and not self.inside:
            self.forms.append({"action": a.get("action"), "method": (a.get("method") or "get").lower(), "inputs": []})
            self.inside = True
        elif self.inside and tag in ("input", "select", "textarea", "button"):
            kind = (a.get("type") or ("text" if tag == "input" else "submit" if tag == "button" else tag)).lower()
            self.forms[-1]["inputs"].append((a.get("name"), a.get("value") or "", kind))

    handle_startendtag = handle_starttag

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def forms(html, base):
    """HTML -> each <form> as {action, method, inputs: [(name or None, value, type)]}.

    The type of an input with no type attribute is "text"; of a <button>, "submit"; of a <select> or a
    <textarea>, its tag name. The action is resolved against the page URL."""
    p = _Forms()
    p.feed(html)
    p.close()
    for form in p.forms:
        form["action"] = urljoin(base, (form["action"] or "").strip())
    return p.forms
