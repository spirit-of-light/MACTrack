"""The flat frontmatter reader and the line-level writer of the ZenNotes bridge (spec MCT-003 AC71,
AC82-AC87, AC114-AC116). The writer is at the end of this file.

The reader follows the zn reader rules: Frontmatter, ParseFrontmatterFields and Unquote in
internal/vault/parse.go, and hasPageType and parseTaskFile in internal/vault/tasks.go of zn.
Thus the bridge reads a note as zn reads it.

- The frontmatter starts at a first line `---` and ends at the next line that starts with `---`,
  as the zn regular expression `frontmatterRe` finds it.
- The reader splits lines only at `\\n` and removes the `\\r` characters at the end of each line.
  U+2028, U+2029, U+0085, `\\v` and `\\f` stay in their line.
- It skips empty lines and lines that start with `#` after the spaces.
- A key starts at the start of the line. The reader makes it lower case. The last of two equal keys
  wins.
- A value in `[` and `]` is a list. The reader finds the list before it removes the quotes. It splits
  the list at each comma, and it does not keep an empty item.
- A key with no value starts a block list. Each next indented `- item` line gives one item.
- Unquote removes the spaces at the two ends, then one pair of the same quote (`'` or `"`). It reads
  no escape sequence.
- Each field is a list of strings. A scalar is a list with one item. The reader makes no number and
  no date: a value that looks like a number or a date stays text.

zn reads each frontmatter and never fails. The bridge must not write over a value that it cannot
read correctly. Thus read() raises FrontmatterError (AC71) for a nested map (an indented line below
a key), a block scalar (`|` or `>` as the value), and a value that continues on a next line (a
multi-line plain, quoted or flow value). It also refuses each other line that is not a key, a
comment or a list item. It does not refuse a duplicate key or an unclosed quote on one line,
because zn reads them (AC115). No error message contains a key value or a line of the note.
"""
import re

# The spaces of Go strings.TrimSpace (unicode.IsSpace). Python str.strip() also removes
# U+001C-U+001F, so the reader uses this set.
SPACES = "\t\n\v\f\r \x85\xa0           " \
         "     　"

# The zn regular expressions. `\s` of Go is [\t\n\f\r ] (ASCII only, no \v), and `\w` of Go is
# [0-9A-Za-z_], so the expressions here write these sets in full.
_FRONTMATTER = re.compile(r"\A---\r?\n(?:---(?:\r?\n|\Z)|(.*?)\r?\n---\r?\n?)", re.DOTALL)
_START = re.compile(r"\A---\r?\n")
_LIST_ITEM = re.compile(r"[\t\n\f\r ]*-[\t\n\f\r ]+(.*)")
_KEY_VALUE = re.compile(r"([A-Za-z0-9_][A-Za-z0-9_-]*)[\t\n\f\r ]*:[\t\n\f\r ]*(.*)")
_LEAD_SPACE = "\t\n\f\r "

# A YAML block scalar header: `|` or `>`, an optional indentation digit and chomping sign, and an
# optional comment.
_BLOCK_SCALAR = re.compile(r"[|>](?:[1-9][+-]?|[+-][1-9]?)?(?:[\t ]+#.*)?")

TASK_TAG = "task"


class FrontmatterError(ValueError):
    """The flat reader cannot read the frontmatter. The message has a line number and no value."""


def split(text):
    """Give (lines, body, fenced) of a note text.

    lines is the list of the frontmatter lines between the fences, split only at `\\n`, with their
    `\\r` characters. body is the text after the end fence and its line end. fenced is true when the
    end fence exists. With a start fence and no end fence, lines has all lines after the start
    fence, body is "" and fenced is false. With no start fence, the result is (None, text, False).
    """
    m = _FRONTMATTER.match(text)
    if m:
        block = m.group(1) or ""
        return (block.split("\n") if block else []), text[m.end():], True
    start = _START.match(text)
    if start:
        return text[start.end():].split("\n"), "", False
    return None, text, False


def unquote(value):
    """zn Unquote: remove the spaces at the two ends, then one pair of the same quote."""
    t = value.strip(SPACES)
    if len(t) >= 2 and t[0] in "\"'" and t[0] == t[-1]:
        return t[1:-1]
    return t


def first(values):
    """zn firstScalar: the first item of a field, or "" for an empty field."""
    return values[0] if values else ""


def _indented(line):
    """zn fmLeadWsRe: the line starts with an ASCII space, tab or line end."""
    return line[:1] != "" and line[0] in _LEAD_SPACE


def _fields(lines, strict):
    """Read the frontmatter lines as zn ParseFrontmatterFields does.

    With strict true, raise FrontmatterError for each line that the flat reader cannot read.
    """
    data = {}
    list_key = ""
    for number, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r")
        trimmed = line.strip(SPACES)
        if trimmed == "" or trimmed.startswith("#"):
            continue
        indented = _indented(line)
        item = _LIST_ITEM.fullmatch(line)
        if list_key and indented and item:
            if strict and _BLOCK_SCALAR.fullmatch(item.group(1).strip(SPACES)):
                raise FrontmatterError(f"frontmatter line {number}: block scalar")
            data[list_key].append(unquote(item.group(1)))
            continue
        kv = _KEY_VALUE.fullmatch(line)
        if kv is None:
            # zn skips this line. A `- item` line at the start of the line is no list item in zn.
            if strict and (indented or not item):
                kind = "nested map" if _KEY_VALUE.fullmatch(trimmed) else "value on more than one line"
                raise FrontmatterError(f"frontmatter line {number}: {kind}")
            list_key = ""
            continue
        key = kv.group(1).lower()
        rest = kv.group(2).strip(SPACES)
        if rest == "":
            list_key = key
            data[key] = []
            continue
        list_key = ""
        if strict and _BLOCK_SCALAR.fullmatch(rest):
            raise FrontmatterError(f"frontmatter line {number}: block scalar")
        if rest.startswith("[") and rest.endswith("]"):
            data[key] = [v for v in (unquote(s) for s in rest[1:-1].split(",")) if v != ""]
        else:
            data[key] = [unquote(rest)]
    return data


def read(text):
    """Give (fields, fenced) of a note text, or raise FrontmatterError (AC71).

    fields maps each lower-case key to a list of strings. A text with no start fence gives
    ({}, False).
    """
    lines, _, fenced = split(text)
    if lines is None:
        return {}, False
    return _fields(lines, strict=True), fenced


def read_loose(text):
    """Give the fields of a note text as zn reads them, with no error: the reader skips each line
    that the flat reader cannot read (AC71). The run uses it only to find the `mactrack_id` of a
    note that it skips."""
    lines = split(text)[0]
    return {} if lines is None else _fields(lines, strict=False)


def has_task_tag(fields):
    """True when a `tags` item is `task` after one leading `#` goes and the item is lower case."""
    return any((t[1:] if t.startswith("#") else t).lower() == TASK_TAG for t in fields.get("tags", []))


def has_page_type(text, want):
    """zn hasPageType: true when only the lower-case key `page-type` gives exactly one value `want`.

    zn reads only the `page-type` lines as written (and the indented list items below them), so
    `Page-Type: task` gives no note type.
    """
    lines, _, fenced = split(text)
    if lines is None or not fenced:
        return False
    own = []
    capturing = False
    for raw in lines:
        line = raw.rstrip("\r")
        if capturing and _indented(line) and _LIST_ITEM.fullmatch(line):
            own.append(line)
            continue
        capturing = False
        kv = _KEY_VALUE.fullmatch(line)
        if kv and kv.group(1) == "page-type":
            own.append(line)
            capturing = True
    values = _fields(own, strict=False).get("page-type", [])
    return len(values) == 1 and values[0] == want


# ---- The line-level writer (spec MCT-003 AC18, AC19, AC51, AC82-AC86, AC116) --------------------
#
# The writer makes values that the reader above and the zn reader rules read as the same text. zn
# reads no escape sequence (Unquote), so the writer writes no escape. It changes only the lines of
# the keys that it sets or removes. All other lines and the body stay byte for byte.

# The C0 control characters, DEL and the C1 control characters (AC82). U+2028 and U+2029 stay.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
# In a frontmatter value, these line ends and the tab become one space (AC82).
_TO_SPACE = re.compile("\r\n|[\n\r\t]")

# AC84: the start characters, the end characters and the texts that make a quoted value.
_QUOTE_START = "-?:,[]{}#&*!|>'\"%@`"
_QUOTE_END = ":[]{}'\""
_QUOTE_IN = (": ", "#", "[[", "]]")
# AC84: a plain value that a YAML reader or the bridge reads as true, false or null.
_WORDS = frozenset({"true", "false", "null", "~"})
# AC84: a plain value that a YAML reader or the bridge reads as a number. float() and int(x, 0)
# give most of them. These expressions give the other YAML 1.1 forms: `.inf`, `.nan` and the
# sexagesimal numbers (`1:30`).
_YAML_NUMBER = re.compile(r"[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN)|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+(?:\.[0-9_]*)?")

# A key that the writer can write: the zn key form in lower case.
_WRITE_KEY = re.compile(r"[a-z0-9_][a-z0-9_-]*")
# The key part of a key line: the key, the spaces and the colon, as the user wrote them.
_KEY_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*[\t\n\f\r ]*:")
# A line of the frontmatter with its line end.
_LINE = re.compile(r"[^\n]*\n")


def clean(text):
    """Give site text as a frontmatter value (AC82, AC83, AC86).

    Each `\\r\\n`, `\\n`, `\\r` and tab becomes one space. Each other C0 control character, DEL and
    each C1 control character (`\\v`, `\\f` and U+0085 too) goes away. U+2028 and U+2029 stay.
    Then each `[[` becomes `[ [` until no `[[` stays, because zn reads a wikilink in the full
    file, and a quote does not stop it.
    """
    text = _CONTROL.sub("", _TO_SPACE.sub(" ", text))
    while "[[" in text:
        text = text.replace("[[", "[ [")
    return text


def _reads_as_other(value):
    """True when a YAML reader or the bridge reads the plain value as a number, a bool or null."""
    if value.lower() in _WORDS or _YAML_NUMBER.fullmatch(value):
        return True
    for parse in (float, lambda v: int(v, 0)):
        try:
            parse(value)
        except ValueError:
            continue
        return True
    return False


def _needs_quotes(value):
    """AC84: true when the writer must write the clean text value in quotes."""
    return (value == ""
            or value[0] in SPACES or value[0] in _QUOTE_START
            or value[-1] in SPACES or value[-1] in _QUOTE_END
            or any(s in value for s in _QUOTE_IN)
            or _reads_as_other(value))


def scalar(value):
    """Give the frontmatter text of one value (AC84, AC85).

    A str goes through clean() first. It is plain, or in quotes when AC84 says so. The quote form
    follows AC85, with no escape: `'v'` when v has no `'`; `"v"` when v has `'` but no `"` and no
    `\\`; else `'v'`. zn and the reader remove the one pair of quotes, so they give v in each form.
    A bool gives `true` or `false`, and an int or a finite float gives its number text.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("the number is not finite")
        return repr(value)
    if not isinstance(value, str):
        raise TypeError(f"no frontmatter form for {type(value).__name__}")
    value = clean(value)
    if not _needs_quotes(value):
        return value
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value and "\\" not in value:
        return f'"{value}"'
    return f"'{value}'"


def _value_text(value):
    """Give the frontmatter text of a value: a scalar, or a flow list of plain items."""
    if not isinstance(value, (list, tuple)):
        return scalar(value)
    items = []
    for item in value:
        text = scalar(item)
        # zn splits a flow list at each comma and keeps no empty item, so an item must be plain,
        # not empty and with no comma.
        if text == "" or "," in text or (isinstance(item, str) and text != clean(item)):
            raise ValueError("a list item that a flow list cannot keep")
        items.append(text)
    return "[" + ", ".join(items) + "]"


def _line_key(line):
    """Give the lower-case key of a key line, or None. line has no line end."""
    kv = _KEY_VALUE.fullmatch(line)
    return kv.group(1).lower() if kv else None


def _key_span(rows, index):
    """Give the indexes of the lines of the key at rows[index]: the key line and its list items.

    zn gives a key with no value each next indented `- item` line. Empty lines and comment lines
    between the items stay, so they are not in the span.
    """
    span = [index]
    kv = _KEY_VALUE.fullmatch(rows[index])
    if kv.group(2).strip(SPACES) != "":
        return span
    for j in range(index + 1, len(rows)):
        line = rows[j]
        trimmed = line.strip(SPACES)
        if trimmed == "" or trimmed.startswith("#"):
            continue
        if _indented(line) and _LIST_ITEM.fullmatch(line):
            span.append(j)
            continue
        break
    return span


def update(text, set=None, remove=()):
    """Give the note text with the keys of `set` written and the keys of `remove` removed.

    `set` maps each lower-case key to a str, a bool, a number or a list of plain items. The writer
    changes only the lines of these keys (AC19). For a key on more than one line, it changes the
    value of the last line only, and keeps the key text of that line (AC116). It adds a new key
    at the end of the frontmatter, with the line end of the start fence. It removes each line of a
    removed key, with the list items of the key. A key whose value the reader already reads as the
    new value keeps its line, so the same values give the same text (AC51).

    A note with no frontmatter gets one at the top. FrontmatterError comes for a frontmatter that
    the reader cannot read (AC71) and for a frontmatter with no end fence, because the writer does
    not know where the frontmatter ends. ValueError comes for a key that is not a lower-case key.
    """
    set = dict(set or {})
    remove = [k for k in remove if k not in set]
    for key in list(set) + remove:
        if not isinstance(key, str) or not _WRITE_KEY.fullmatch(key):
            raise ValueError("a key that the writer cannot write")
    new = {}
    for key, value in set.items():
        line = f"{key}: {_value_text(value)}"
        # The writer reads each new line back. A value that the reader reads as another value is a
        # fault of the writer, so the writer does not write it.
        want = [scalar(v) for v in value] if isinstance(value, (list, tuple)) else [_plain(value)]
        if _fields([line], strict=True).get(key) != want:
            raise ValueError("a value that the reader does not read back")
        new[key] = line

    m = _FRONTMATTER.match(text)
    if m is None:
        if _START.match(text):
            raise FrontmatterError("frontmatter with no end fence")
        if not new:
            return text
        first_end = text.find("\n")
        eol = "\r\n" if first_end > 0 and text[first_end - 1] == "\r" else "\n"
        return "---" + eol + "".join(line + eol for line in new.values()) + "---" + eol + text

    read(text)
    start = _START.match(text).end()
    if m.group(1) is None:
        rows_end = start
    else:
        rows_end = text.index("\n", m.end(1)) + 1
    raw = _LINE.findall(text[start:rows_end])
    eol = text[start - 2:start] if text[start - 2:start] == "\r\n" else "\n"
    rows = [r[:-1].rstrip("\r") for r in raw]
    current = _fields(rows, strict=False)

    drop = []
    replace = {}
    last = {}
    for index, line in enumerate(rows):
        key = _line_key(line)
        if key in new or key in remove:
            last[key] = index
            if key in remove:
                drop += _key_span(rows, index)
    for key, index in last.items():
        if key not in new:
            continue
        if current.get(key) == _fields([new[key]], strict=False)[key]:
            continue
        prefix = _KEY_PART.match(rows[index]).group(0)
        tail = raw[index][len(raw[index].rstrip("\r\n")):]
        replace[index] = prefix + new[key][len(key) + 1:] + tail
        drop += _key_span(rows, index)[1:]
    added = [new[k] + eol for k in new if k not in last]
    if not drop and not replace and not added:
        return text

    out = []
    for index, line in enumerate(raw):
        if index in replace:
            out.append(replace[index])
        elif index not in drop:
            out.append(line)
    out += added
    rest = text[rows_end:]
    if m.group(1) is not None and not out:
        # No line stays: the end fence comes directly after the start fence.
        return text[:start] + rest
    return text[:start] + "".join(out) + rest


def _plain(value):
    """Give the text that the reader reads for one scalar value."""
    if isinstance(value, str):
        return clean(value)
    return scalar(value)
