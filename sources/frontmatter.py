"""The flat frontmatter reader of the ZenNotes bridge (spec MCT-003 AC71, AC83, AC114, AC115).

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
