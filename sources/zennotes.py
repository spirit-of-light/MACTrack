"""The ZenNotes bridge (spec MCT-003): the configuration, the zn marker and the file names.

The configuration comes from the environment (AC42, AC43, AC96, AC113):
- MACTRACK_VAULT is the vault path. config() gives its real path (os.path.realpath()), so a run
  never writes through a symbolic link in the vault path. With no value, the bridge is off.
- MACTRACK_VAULT_FOLDER is the bridge folder below the vault, default `MACTrack`. check_folder()
  refuses an absolute value, an empty value and each `..` component (AC17).
- MACTRACK_VAULT_READBACK=0 turns off the read-back direction (AC96). Each other value and no
  value keep it on.

zn_marker() reads the zn setting `[terminal] task_note_marker` from the zn config.toml, as zn finds
it (AC3). file_name() makes the file name of a note from a title (AC15, AC62, AC102).

This module does not import server.py, and uses the standard library only (MCT-001 AC1).
A reason from config() contains no value of a variable, so a log line with it shows no path.
"""
import os
import tomllib
import unicodedata
from collections import namedtuple

from .frontmatter import SPACES

DEFAULT_FOLDER = "MACTrack"
NAME_CHARS = 100  # the maximum number of characters of a file name (AC62)
NAME_BYTES = 200  # the maximum number of bytes of a file name in UTF-8 (AC102)
NAME_KEEP = " -_.,()&'"  # the characters other than letters and digits that a file name keeps (AC62)
MARKERS = ("tag", "page-type")  # the values of the zn setting task_note_marker (AC3)

NO_VAULT = "the vault is not set (MACTRACK_VAULT)"
VAULT_NOT_ABSOLUTE = "the vault path is not absolute (MACTRACK_VAULT)"
BAD_FOLDER = "bad bridge folder value (MACTRACK_VAULT_FOLDER)"


class Config(namedtuple("Config", "vault folder readback")):
    """The bridge configuration. vault is the real path of the vault. folder is the tuple of the
    components of the bridge folder below the vault. readback is False when MACTRACK_VAULT_READBACK
    is `0`."""

    @property
    def bridge(self):
        """The path of the bridge folder. Step 5 opens it one component at a time."""
        return os.path.join(self.vault, *self.folder)


def check_folder(folder):
    """Give the tuple of the components of a bridge folder value. Raise ValueError for an absolute
    value, an empty value, a `..` component or a NUL character (AC17). A `.` component and an empty
    component (from `a//b` or a `/` at the end) go away. The error message has no part of the value."""
    if not folder or folder.startswith("/") or "\0" in folder:
        raise ValueError(BAD_FOLDER)
    parts = tuple(p for p in folder.split("/") if p not in ("", "."))
    if not parts or ".." in parts:
        raise ValueError(BAD_FOLDER)
    return parts


def config():
    """Give (Config, None), or (None, reason) when the bridge cannot run.

    With no MACTRACK_VAULT (or an empty value), give the reason NO_VAULT before each file access
    (AC43). A relative vault path gives VAULT_NOT_ABSOLUTE, so the bridge never writes below the
    working directory. A bad MACTRACK_VAULT_FOLDER gives BAD_FOLDER (AC17, AC50). This function
    makes and writes no file. Only os.path.realpath() reads the vault path (AC113)."""
    vault = os.environ.get("MACTRACK_VAULT", "")
    if not vault:
        return None, NO_VAULT
    if not os.path.isabs(vault):
        return None, VAULT_NOT_ABSOLUTE
    try:
        folder = check_folder(os.environ.get("MACTRACK_VAULT_FOLDER", DEFAULT_FOLDER))
    except ValueError as e:
        return None, str(e)
    readback = os.environ.get("MACTRACK_VAULT_READBACK") != "0"
    return Config(os.path.realpath(vault), folder, readback), None


def zn_config_dir():
    """Give the zn directory of config.toml, as zn PortableConfigDir() finds it:
    $ZENNOTES_CONFIG_DIR, else $XDG_CONFIG_HOME/zennotes, else ~/.config/zennotes."""
    explicit = os.environ.get("ZENNOTES_CONFIG_DIR", "").strip(SPACES)
    if explicit:
        return explicit
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip(SPACES)
    if xdg:
        return os.path.join(xdg, "zennotes")
    return os.path.join(os.path.expanduser("~"), ".config", "zennotes")


def zn_marker():
    """Give the zn setting `[terminal] task_note_marker`: `page-type` or `tag` (AC3).

    As in zn LoadPrefs(), the value `page-type` in each letter case and with spaces at the two ends
    gives `page-type`. Each other value gives `tag`. An absent file, a file that this function
    cannot read, bad TOML, and no key also give `tag`, the zn default."""
    try:
        with open(os.path.join(zn_config_dir(), "config.toml"), "rb") as f:
            doc = tomllib.load(f)
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return "tag"
    terminal = doc.get("terminal")
    value = terminal.get("task_note_marker") if isinstance(terminal, dict) else None
    if isinstance(value, str) and value.strip(SPACES).lower() == "page-type":
        return "page-type"
    return "tag"


def _strip_name(name):
    """Remove the spaces at the two ends and the dots at the start, until none stays."""
    while True:
        stripped = name.strip(" ").lstrip(".")
        if stripped == name:
            return name
        name = stripped


def file_name(title, item_id):
    """Give the file name of a note for a title, with no ` (N)` and no `.md` (AC15, AC62, AC102).

    The name keeps the letters, the decimal digits, the space and the characters of NAME_KEEP.
    Each other character becomes `-`, so the name has no `/`, no `\\` and no `#`. The name has no
    dot at the start, so it is never `.` or `..` and the file is not hidden. The name has a maximum
    of NAME_CHARS characters and of NAME_BYTES bytes in UTF-8, cut at a character boundary. An empty
    name becomes `item-<id>`. The text is in Unicode form NFC first, so a letter with a combining
    accent stays one letter."""
    text = unicodedata.normalize("NFC", title or "")
    name = "".join(ch if ch.isalpha() or ch.isdecimal() or ch in NAME_KEEP else "-" for ch in text)
    name = _strip_name(name)[:NAME_CHARS]
    # A cut in the middle of a character gives bytes that decode() with "ignore" removes.
    name = _strip_name(name.encode("utf-8")[:NAME_BYTES].decode("utf-8", "ignore"))
    return name or f"item-{item_id}"
