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

Folder access (AC16, AC20, AC61, AC97, plan decision 15): open_root() and open_dir() open each
folder with O_DIRECTORY | O_NOFOLLOW, relative to the descriptor of its parent. Each later access
(open, mkdir, os.replace, os.unlink, stat) uses the descriptor of the opened folder (dir_fd). Thus a
folder that a program changes to a symbolic link after the open does not send a write out of the
bridge folder. write_atomic() writes a note through a temporary file in the same folder and a rename.

This module does not import server.py, and uses the standard library only (MCT-001 AC1).
A reason from config() contains no value of a variable, so a log line with it shows no path.
"""
import errno
import os
import secrets
import stat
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
BAD_NAME = "bad name in the bridge folder"

# O_NOFOLLOW refuses a symbolic link as the last component (ELOOP, or EMLINK on FreeBSD).
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
TEMP_PREFIX = ".mactrack-"  # a temporary file of write_atomic() is .mactrack-<random>.tmp (AC20)
TEMP_SUFFIX = ".tmp"
MAX_COPIES = 10000  # free_name() gives at most `<name> (MAX_COPIES).md`

# True when this platform does each folder access relative to a folder descriptor. The value comes
# at import, so a test that wraps an os function does not change it.
DIR_FD_OK = ({os.open, os.mkdir, os.rename, os.unlink, os.stat} <= os.supports_dir_fd
             and os.stat in os.supports_follow_symlinks)

# The test hook of AC97: when it is not None, write_atomic() calls _before_write(dir_fd, name) after
# the caller opened the folder and before the write in it.
_before_write = None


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


def _check_name(name):
    """Raise ValueError for a name that is not one component: an empty name, `.`, `..`, or a name
    with `/` or a NUL character. The error message has no part of the name."""
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise ValueError(BAD_NAME)


def open_dir(parent_fd, name, make=False):
    """Open the folder `name` in the folder of parent_fd with O_DIRECTORY | O_NOFOLLOW, and give its
    descriptor. The caller closes it.

    With make=True, make an absent folder with os.mkdir(dir_fd=parent_fd), then open it. A symbolic
    link at the name (also a link to an absent target) gives an OSError, and mkdir never follows it.
    A file at the name gives NotADirectoryError. A bad name gives ValueError (AC16, AC97)."""
    _check_name(name)
    try:
        return os.open(name, DIR_FLAGS, dir_fd=parent_fd)
    except FileNotFoundError:
        if not make:
            raise
    try:
        os.mkdir(name, dir_fd=parent_fd)
    except FileExistsError:
        pass  # a program made it after the open; the next open checks it again
    return os.open(name, DIR_FLAGS, dir_fd=parent_fd)


def open_root(vault, folder):
    """Open the bridge folder and give its descriptor. The caller closes it.

    vault is the real path of the vault (Config.vault), and folder is the tuple of components of the
    bridge folder (Config.folder) or a folder value for check_folder(). The vault is opened with
    O_DIRECTORY | O_NOFOLLOW, then each component with open_dir(make=True) relative to the descriptor
    of its parent, so an absent component is made. A component that is a symbolic link, in the vault
    or out of it, gives an OSError, and no folder is made below it (AC16, AC17, AC97). A platform
    with no dir_fd access gives an OSError, so the bridge never writes through a path."""
    if not DIR_FD_OK:
        raise OSError(errno.ENOTSUP, "no dir_fd access on this platform")
    parts = check_folder(folder) if isinstance(folder, str) else tuple(folder)
    if not parts:
        raise ValueError(BAD_FOLDER)
    for part in parts:
        _check_name(part)
    fd = os.open(vault, DIR_FLAGS)
    try:
        for part in parts:
            child = open_dir(fd, part, make=True)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_atomic(dir_fd, name, text):
    """Write text (UTF-8) as the file `name` in the folder of dir_fd, through a temporary file in the
    same folder and a rename (AC20).

    The temporary file is .mactrack-<random>.tmp, made with O_CREAT | O_EXCL | O_NOFOLLOW. os.replace
    uses dir_fd for the two names, so the rename stays in the opened folder (AC97). A rename puts a
    new file at the name: it does not write through a symbolic link, and it does not change the
    other links of a hard-linked file. A symbolic link or another entry that is not a regular file at
    the name gives an OSError before the write. On each error, the temporary file is removed and the
    error goes to the caller. The text keeps its line ends."""
    _check_name(name)
    if _before_write is not None:
        _before_write(dir_fd, name)
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EEXIST, "the name is not a regular file")
    data = text.encode("utf-8")
    temp = f"{TEMP_PREFIX}{secrets.token_hex(8)}{TEMP_SUFFIX}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o666, dir_fd=dir_fd)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(temp, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def free_name(dir_fd, name, owned=()):
    """Give the first free file name for the note name `name` (from file_name()) in the folder of
    dir_fd: `<name>.md`, else `<name> (2).md`, `<name> (3).md` and so on (AC61).

    A file name is free when no entry has it (os.stat with follow_symlinks=False, so a symbolic link
    also takes the name), or when it is in `owned`: the file names in this folder that the caller can
    write over (the note of the same item). A file that the bridge did not make, and a note of
    another item, take the name. Above MAX_COPIES, give FileExistsError."""
    for n in range(1, MAX_COPIES + 1):
        candidate = f"{name}.md" if n == 1 else f"{name} ({n}).md"
        _check_name(candidate)
        if candidate in owned:
            return candidate
        try:
            os.stat(candidate, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return candidate
    raise FileExistsError(errno.EEXIST, "no free file name")
