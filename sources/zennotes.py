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

The scan and the reads (AC52, AC63, AC98-AC101, AC103, plan decision 16): scan() walks the bridge
folder through folder descriptors, with one _lstat() call for each entry. It skips each symbolic link
and each folder above MAX_DEPTH, and it stops above MAX_ENTRIES files and folders. read_note() reads
one note with O_NOFOLLOW and at most MAX_NOTE_BYTES bytes. It skips a hard-linked note and a large
note before it reads a byte, and it reads again when the note changes during the read. poll_state()
gives the path and the mtime of each file from one quiet scan(), for the poll of the server.

The note shapes (AC1-AC9, AC53, AC54, AC56, AC59, AC78-AC82, AC109, plan decisions 12-14):
item_keys() gives the keys of a task note or an event note, and course_keys() the keys of a course
note. local_due() gives a due in the local time zone, and url_ok() refuses each URL that is not an
https URL of a known host, or that has a secret word in its query or fragment. info_block() writes
the `info` lines of a course into one fenced code block between two MACTrack markers, so zn finds no
task, event, tag or link in them.

The snapshot (AC88, AC90, AC106, AC107, plan decision 3): load_snapshot() reads zennotes.json in
the state directory and gives one of the states `ok`, `absent`, `bad` and `foreign`. save_snapshot()
writes it with `version` 1 and mode 0600, through a temporary file and a rename. push_mt() keeps the
current MACTrack value and up to five earlier values of each shared key (F6).

This module does not import server.py, and uses the standard library only (MCT-001 AC1).
A reason from config() contains no value of a variable, so a log line with it shows no path.
"""
import errno
import json
import logging
import os
import re
import secrets
import stat
import tempfile
import tomllib
import unicodedata
from collections import namedtuple
from datetime import date, datetime
from urllib.parse import urlsplit

from . import HOSTS, store
from .frontmatter import (SPACES, FrontmatterError, clean, first, has_page_type, has_task_tag, read,
                          read_loose, split, update)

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
MAX_NOTE_BYTES = 262144  # read_note() skips a larger note and reads no more bytes (AC99)
MAX_DEPTH = 4  # scan() enters no folder above this level; a course folder is level 1 (AC100)
MAX_ENTRIES = 5000  # scan() stops with an error above this number of files and folders (AC101)
MAX_READS = 3  # read_note() skips a note that changes during each of these reads (AC103)

log = logging.getLogger("mactrack.zennotes")

# True when this platform does each folder access relative to a folder descriptor. The value comes
# at import, so a test that wraps an os function does not change it.
DIR_FD_OK = ({os.open, os.mkdir, os.rename, os.unlink, os.stat} <= os.supports_dir_fd
             and os.stat in os.supports_follow_symlinks and os.scandir in os.supports_fd)

# The test hook of AC97: when it is not None, write_atomic() calls _before_write(dir_fd, name) after
# the caller opened the folder and before the write in it.
_before_write = None

# The test hook of AC103: when it is not None, read_note() calls _after_read(dir_fd, name) after each
# read and before the second os.fstat.
_after_read = None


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

    The name keeps the letters, the decimal digits, the space and the characters of NAME_KEEP. A `#`
    goes away, so `Lab #3` gives `Lab 3` (F7). Each other character becomes `-`, so the name has no
    `/` and no `\\`. Two or more spaces in a row become one space. The name has no
    dot at the start, so it is never `.` or `..` and the file is not hidden. The name has a maximum
    of NAME_CHARS characters and of NAME_BYTES bytes in UTF-8, cut at a character boundary. An empty
    name becomes `item-<id>`. The text is in Unicode form NFC first, so a letter with a combining
    accent stays one letter."""
    text = unicodedata.normalize("NFC", title or "")
    name = "".join(ch if ch.isalpha() or ch.isdecimal() or ch in NAME_KEEP else "-"
                   for ch in text if ch != "#")
    name = _strip_name(re.sub(" {2,}", " ", name))[:NAME_CHARS]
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


def open_root(vault, folder, make=True):
    """Open the bridge folder and give its descriptor. The caller closes it.

    vault is the real path of the vault (Config.vault), and folder is the tuple of components of the
    bridge folder (Config.folder) or a folder value for check_folder(). The vault is opened with
    O_DIRECTORY | O_NOFOLLOW, then each component with open_dir(make=make) relative to the descriptor
    of its parent, so an absent component is made. With make=False, an absent component gives
    FileNotFoundError. A component that is a symbolic link, in the vault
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
            child = open_dir(fd, part, make=make)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


class ReadOnlyError(PermissionError):
    """write_atomic() does not replace a read-only file (spec F5)."""


class NotRegularError(OSError):
    """write_atomic() does not replace an entry that is not a regular file (a symbolic link, a FIFO,
    a folder). Its errno is not EEXIST, so it is not a FileExistsError of os.link."""


class ChangedError(OSError):
    """write_atomic() does not replace a file that changed after the run read it."""


def write_atomic(dir_fd, name, text, new=False, expect=None, mtimes=None):
    """Write text (UTF-8) as the file `name` in the folder of dir_fd, through a temporary file in the
    same folder and a rename (AC20). With new, the name must be free: os.link puts the temporary file
    at the name and gives FileExistsError when another program made an entry there after free_name()
    (AC61), so the bridge never writes over it; then the temporary file is removed.

    The temporary file is .mactrack-<random>.tmp, made with O_CREAT | O_EXCL | O_NOFOLLOW. os.replace
    uses dir_fd for the two names, so the rename stays in the opened folder (AC97). A rename puts a
    new file at the name: it does not write through a symbolic link, and it does not change the
    other links of a hard-linked file. A symbolic link or another entry that is not a regular file at
    the name gives NotRegularError before the write. A regular file with no write permission for its
    owner gives ReadOnlyError before the write: a rename can replace a read-only file, but the user
    made the file read-only, so the bridge does not change it (spec F5). When mtimes is a list, it
    gets the st_mtime_ns of the written file (the rename and the link do not change it). The new file of an existing
name gets the permission bits of the old file, so a note with mode 0600 keeps it. expect is the
stat result of the read of the file (Note.st), or None. Just before the rename, a file whose st_ino,
st_size or st_mtime_ns is not the same as in expect gives ChangedError: a program (for example the
editor of the user) saved the file after the read, and the rename does not remove that save. A file that
is not there just before the rename also gives ChangedError: the user deleted it after the read, and
the rename does not make it again (AC123, AC124). On each error, the
    temporary file is removed and the error goes to the caller. The text keeps its line ends."""
    _check_name(name)
    if _before_write is not None:
        _before_write(dir_fd, name)
    mode = None  # a new file gets 0666 less the umask
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        pass
    else:
        # The new file keeps the permission bits of the old file, as zn writeFileAtomic() does.
        mode = stat.S_IMODE(st.st_mode) & 0o777
        if not stat.S_ISREG(st.st_mode):
            raise NotRegularError(errno.EINVAL, "the name is not a regular file")
        if not st.st_mode & stat.S_IWUSR:
            raise ReadOnlyError(errno.EACCES, "the file is read-only")
    data = text.encode("utf-8")
    temp = f"{TEMP_PREFIX}{secrets.token_hex(8)}{TEMP_SUFFIX}"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o666 if mode is None else mode, dir_fd=dir_fd)
    try:
        try:
            if mode is not None:
                os.fchmod(fd, mode)  # the umask does not change the mode of the old file
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
            mtime = os.fstat(fd).st_mtime_ns
        finally:
            os.close(fd)
        if new:
            os.link(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd, follow_symlinks=False)
            os.unlink(temp, dir_fd=dir_fd)
        else:
            if expect is not None:
                try:
                    now = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    # The user deleted the file after the read: the next run handles the delete.
                    raise ChangedError(errno.ENOENT, "the file went away after the read") from None
                if (now.st_ino, now.st_size, now.st_mtime_ns) != (
                        expect.st_ino, expect.st_size, expect.st_mtime_ns):
                    raise ChangedError(errno.EAGAIN, "the file changed after the read")
            os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        try:
            os.unlink(temp, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    if mtimes is not None:
        mtimes.append(mtime)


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


class ScanFile(namedtuple("ScanFile", "path st")):
    """A regular file that scan() found. path is the tuple of the components below the bridge
    folder (the folders, then the file name). st is the stat result of _lstat()."""

    @property
    def name(self):
        return self.path[-1]


class Scan(namedtuple("Scan", "files skipped error folders dirs", defaults=((), ()))):
    """The result of scan(). files is the list of ScanFile in sort order. skipped is the list of the
    paths (tuples of components) of the entries that scan() did not use: a symbolic link, a folder
    above MAX_DEPTH, a folder that it could not open, and an entry that is not a file or a folder.
    error is True above MAX_ENTRIES files and folders; then files and skipped are empty (AC101).
    folders is the list of the names of the folders directly below the bridge folder that the scan
    entered, also an empty folder (spec F5). dirs is the list of the skipped paths that can be a
    folder, so a note can be in them: a folder above MAX_DEPTH, a folder that scan() could not open,
    and a symbolic link whose name does not end with `.md` (scan() does not follow a link to find
    its target)."""


class _TooMany(Exception):
    """scan() found more than MAX_ENTRIES files and folders."""


def show(path):
    """Give the text of a relative path (a tuple of components) for a log line. repr() shows each
    control character as an escape, so a file name cannot add a line to the log."""
    return repr("/".join(path))


def _lstat(dir_fd, name):
    """Give the stat result of the entry `name` in the folder of dir_fd. A symbolic link is not
    followed. scan() gets the stat of each entry through this function only (AC52)."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def _walk(dir_fd, prefix, level, files, skipped, count, folders=None, quiet=False, dirs=None):
    """Add the files below the folder of dir_fd (at `level`, path `prefix`) to files and skipped,
    and the skipped paths that can be a folder to dirs (Scan).
    count is a list with the number of entries that the scan visited. Raise _TooMany above
    MAX_ENTRIES, before a stat of the entry above the maximum. With quiet=True, write no log line."""
    warn = (lambda *a: None) if quiet else log.warning
    dirs = [] if dirs is None else dirs
    names = []
    with os.scandir(dir_fd) as entries:
        for entry in entries:
            count[0] += 1
            if count[0] > MAX_ENTRIES:
                raise _TooMany()
            names.append(entry.name)
    for name in sorted(names):
        path = prefix + (name,)
        try:
            st = _lstat(dir_fd, name)
        except FileNotFoundError:
            continue  # a program removed it after os.scandir
        if stat.S_ISLNK(st.st_mode):
            warn("zennotes: skipped symbolic link %s", show(path))
            skipped.append(path)
            if not name.endswith(".md"):
                dirs.append(path)
        elif stat.S_ISDIR(st.st_mode):
            if level + 1 > MAX_DEPTH:
                warn("zennotes: skipped folder %s, above level %d", show(path), MAX_DEPTH)
                skipped.append(path)
                dirs.append(path)
                continue
            try:
                child = open_dir(dir_fd, name)
            except (OSError, ValueError) as e:
                # A program changed the folder to a link or removed it after the stat.
                warn("zennotes: skipped folder %s: %s", show(path), type(e).__name__)
                skipped.append(path)
                dirs.append(path)
                continue
            if level == 0 and folders is not None:
                folders.append(name)
            try:
                _walk(child, path, level + 1, files, skipped, count, quiet=quiet, dirs=dirs)
            finally:
                os.close(child)
        elif stat.S_ISREG(st.st_mode):
            files.append(ScanFile(path, st))
        else:
            warn("zennotes: skipped %s, not a file or a folder", show(path))
            skipped.append(path)


def scan(root_fd, quiet=False):
    """Walk the bridge folder of root_fd (from open_root()) and give a Scan.

    The walk uses os.scandir on folder descriptors and open_dir() for each folder, so it never goes
    through a symbolic link. It gets the stat of each entry with exactly one _lstat() call (AC52).
    It skips each symbolic link, to a file or a folder, with one log line (AC63). The files directly
    in the bridge folder are at level 0, and a course folder is level 1. A folder above MAX_DEPTH is
    not entered, with one log line (AC100). Above MAX_ENTRIES files and folders that the walk visits,
    the scan stops with one log line and gives error True and no file (AC101). The scan reads no
    file. The caller keeps root_fd open and closes it. With quiet=True (the poll of the server), the
    scan writes no log line, because the poll scans after each period and the run logs the same skips."""
    files, skipped, folders, dirs = [], [], [], []
    try:
        _walk(root_fd, (), 0, files, skipped, [0], folders, quiet, dirs)
    except _TooMany:
        if not quiet:
            log.error("zennotes: more than %d files and folders in the bridge folder, no note read",
                      MAX_ENTRIES)
        return Scan([], [], True)
    return Scan(files, skipped, False, folders, dirs)


TOO_MANY = "too many"  # the poll state of a bridge folder above MAX_ENTRIES files and folders


def poll_state(root):
    """Give the poll state of the bridge folder of root (the Config of config()), for the poll of
    the server (AC52, plan decision 17): a dict of the relative path (a tuple) and st_mtime_ns of
    each file that scan() gives, or TOO_MANY above MAX_ENTRIES files and folders.

    The state comes from one quiet scan(), so it has exactly one _lstat() call for each entry, and
    it reads no note. Two states are equal when no mtime changed and no file was added or removed.
    The poll makes no folder: an absent bridge folder gives an empty state, as the first run gives
    for the folder that it makes."""
    try:
        fd = open_root(root.vault, root.folder, make=False)
    except FileNotFoundError:
        return {}
    try:
        found = scan(fd, quiet=True)
    finally:
        os.close(fd)
    if found.error:
        return TOO_MANY
    return {f.path: f.st.st_mtime_ns for f in found.files}


def _read_max(fd):
    """Read the file of fd from its start, to its end or to MAX_NOTE_BYTES bytes, whichever is first."""
    os.lseek(fd, 0, os.SEEK_SET)
    chunks, size = [], 0
    while size < MAX_NOTE_BYTES:
        chunk = os.read(fd, MAX_NOTE_BYTES - size)
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


class Note(namedtuple("Note", "text st")):
    """A note that read_note() read. text is the UTF-8 text. st is the os.fstat result after the
    last read."""


def read_note(dir_fd, name, path=None, loose=None):
    """Read the note `name` in the folder of dir_fd, and give a Note, or None when the note is skipped.

    path is the relative path (a tuple of components) for the log lines; the default is (name,).
    The open uses O_NOFOLLOW, so a symbolic link is not read, and O_NONBLOCK, so a FIFO does not
    stop the run. Each skip writes one log line with the relative path:
    - an entry that the open refuses or that is not a regular file;
    - a file with st_nlink above 1 (a hard link), before a read (AC98);
    - a file larger than MAX_NOTE_BYTES, before a read (AC99);
    - a note that changed during each of MAX_READS reads (AC103): a read is good only when the
      st_size and st_mtime_ns of os.fstat before and after the read are the same, and the read
      gave st_size bytes;
    - a note that is not UTF-8 text.
    When loose is a list, a skip after a read (AC103, not UTF-8 text) adds the read bytes to it as
    text, with U+FFFD for each byte that is not UTF-8, so the caller can find the `mactrack_id` with
    read_loose() (AC105). The function reads at most MAX_NOTE_BYTES bytes in each read, and it
    writes nothing."""
    path = (name,) if path is None else tuple(path)
    try:
        _check_name(name)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except (OSError, ValueError) as e:
        log.warning("zennotes: skipped note %s: %s", show(path), type(e).__name__)
        return None
    try:
        for _ in range(MAX_READS):
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                log.warning("zennotes: skipped %s, not a regular file", show(path))
                return None
            if before.st_nlink > 1:
                log.warning("zennotes: skipped note %s, it has more than one link", show(path))
                return None
            if before.st_size > MAX_NOTE_BYTES:
                log.warning("zennotes: skipped note %s, larger than %d bytes", show(path),
                            MAX_NOTE_BYTES)
                return None
            data = _read_max(fd)
            if _after_read is not None:
                _after_read(dir_fd, name)
            after = os.fstat(fd)
            if ((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
                    and len(data) == after.st_size):
                if after.st_nlink > 1:
                    log.warning("zennotes: skipped note %s, it has more than one link", show(path))
                    return None
                break
        else:
            log.warning("zennotes: skipped note %s, it changed during %d reads", show(path),
                        MAX_READS)
            if loose is not None:
                loose.append(data.decode("utf-8", "replace"))
            return None
    finally:
        os.close(fd)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        log.warning("zennotes: skipped note %s, not UTF-8 text", show(path))
        if loose is not None:
            loose.append(data.decode("utf-8", "replace"))
        return None
    return Note(text, after)


# ---- The note shapes (spec MCT-003 AC1-AC9, AC53, AC54, AC56, AC59, AC78-AC82, AC109) -----------
#
# These functions are pure: they read no file and write no file. They give the keys that a run
# writes with frontmatter.update(), and the body of a course note. Each text value from site text
# goes through clean(), so a value is the text that the reader and zn read back.

EVENT_KINDS = ("exam", "midterm", "test")  # with a due, these kinds give an event note (AC2, AC56)
NUMBER_KEYS = ("weight", "mark", "out_of")  # the number keys of an item note (AC6)
# AC109: a URL whose query or fragment contains one of these words (in lower case) is refused.
URL_WORDS = ("code", "token", "session", "ticket", "saml")
INFO_START = "<!-- mactrack:info:start -->"  # the start marker of the info block (AC54)
INFO_END = "<!-- mactrack:info:end -->"  # the end marker of the info block (AC54)
FENCE = "```"  # the first line and the last line of the fenced code block (AC78)
BAD_INFO_MARKERS = "the info markers of the course note are not one pair"

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# The C0 control characters, DEL and the C1 control characters (AC82).
_INFO_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")
# zn finds a fence at a line that starts with three backticks after spaces and tabs (AC79).
_FENCE_LINE = re.compile(r"[ \t]*```")
_BODY_LINE = re.compile(r"[^\n]*\n|[^\n]+\Z")


def local_due(due):
    """Give a MACTrack due as the zn `due` or `when` value, or None (AC4, AC5, plan decision 13).

    A due with a date only (`2026-12-01`) stays a date. A due with a time gives the local date and
    time `YYYY-MM-DDTHH:MM` of this machine: a due with a zone goes to the local zone, and a due
    with no zone is already local time, as parse_due() of server.py reads it. A value that is not a
    date gives None."""
    if not isinstance(due, str):
        return None
    due = due.strip(SPACES)
    if _DATE.fullmatch(due):
        try:
            date.fromisoformat(due)
        except ValueError:
            return None
        return due
    try:
        d = datetime.fromisoformat(due)
    except ValueError:
        return None
    if d.tzinfo is not None:
        try:
            d = d.astimezone()
        except (OverflowError, ValueError):
            return None
    return f"{d.year:04d}-{d.month:02d}-{d.day:02d}T{d.hour:02d}:{d.minute:02d}"


def url_ok(url):
    """True when the bridge can write the item URL into a note, unchanged (AC7, AC109, plan
    decision 14).

    The URL must have the scheme `https`, no user name and no password, and a host name that is
    exactly an entry of sources.HOSTS, with no dot at the start. Its query and its fragment, in lower case, must not contain
    a word of URL_WORDS. A URL that clean() changes, or with a space, is refused too, because the
    note must have the value unchanged."""
    if not isinstance(url, str) or url == "" or clean(url) != url or any(c in SPACES for c in url):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # a bad port gives ValueError
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return False
    # A HOSTS entry with a dot at the start is a cookie domain, not a host name (plan ambiguity A8).
    if host is None or host.startswith(".") or host not in HOSTS:
        return False
    secret = (parts.query + "#" + parts.fragment).lower()
    return not any(word in secret for word in URL_WORDS)


def is_event(item):
    """True when the item gives an event note: a kind of EVENT_KINDS with a due (AC2, AC56)."""
    return item.get("kind") in EVENT_KINDS and local_due(item.get("due")) is not None


def _number(value):
    """Give a number value for a note, or None. A float with no fraction becomes an int, so the note
    has `20`, not `20.0`. A value that is not a finite number gives None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        if value.is_integer() and abs(value) < 2 ** 53:
            return int(value)
    return value


def _task_tag(tag):
    """True when a `tags` item is the zn task tag (as has_task_tag() reads it)."""
    return (tag[1:] if tag.startswith("#") else tag).lower() == "task"


def item_keys(item, marker, text=None):
    """Give (set, remove) for the note of one item of course_view(): the keys that a run writes with
    frontmatter.update(), and the keys that it removes.

    marker is the zn setting from zn_marker(). text is the current note text, or None for a new note.
    An item of is_event() gives an event note: `page-type: event` and `when`, and no `status`, no
    `due` and no task tag; the other tags stay (AC2, AC57). Each other item gives a task note: the
    marker, `status` (`done` for a done item or an item with a mark, else `open`) and `due`, and no
    `when` (AC1, AC3, AC9, AC56, AC58, AC59). A note that already has a task marker keeps it, also
    when the setting changes (AC72). The marker of a new task note is `page-type: task` for the
    setting `page-type`, and the task tag in all other cases.

    Each note gets `mactrack_id`, `title`, `course`, `kind`, the number keys (AC6), `url` when
    url_ok() accepts it (AC7, AC109), and `mactrack_missing: true` for a missing item (AC14). A key
    with no MACTrack value is in remove. The run applies the title rule and the edit rule to this
    result. A text that the reader cannot read gives FrontmatterError."""
    fields = read(text)[0] if text is not None else {}
    tags = list(fields.get("tags", []))
    set_, remove = {}, []
    due = local_due(item.get("due"))
    if is_event(item):
        set_["page-type"] = "event"
        set_["when"] = due
        remove += ["status", "due"]
        if has_task_tag(fields):
            others = [t for t in tags if not _task_tag(t)]
            if others:
                set_["tags"] = others
            else:
                remove.append("tags")
    else:
        is_task = has_task_tag(fields) or (text is not None and has_page_type(text, "task"))
        if not is_task:
            if marker == "page-type":
                set_["page-type"] = "task"
            else:
                set_["tags"] = tags + ["task"]
        if "page-type" not in set_ and text is not None and has_page_type(text, "event"):
            remove.append("page-type")
        done = bool(item.get("done")) or item.get("mark") is not None
        set_["status"] = "done" if done else "open"
        if due is None:
            remove.append("due")
        else:
            set_["due"] = due
        remove.append("when")
    set_["mactrack_id"] = item["id"]
    for key in ("title", "course", "kind"):
        value = item.get(key)
        set_[key] = clean("" if value is None else str(value))
    for key in NUMBER_KEYS:
        value = _number(item.get(key))
        if value is None:
            remove.append(key)
        else:
            set_[key] = value
    if url_ok(item.get("url")):
        set_["url"] = item["url"]
    else:
        remove.append("url")
    if item.get("missing"):
        set_["mactrack_missing"] = True
    else:
        remove.append("mactrack_missing")
    return set_, remove


def course_keys(code, course):
    """Give (set, remove) for the course note of one course of course_view()["courses"] (AC8, AC53,
    AC80, plan decision 12).

    The note gets `mactrack_course` with the course code, the grade keys `grade`, `graded_pct` and
    `approximate`, and `events: false`, so zn reads no inline event in the note. A grade key with no
    number is in remove. The course note has no task marker and no `page-type`."""
    set_ = {"mactrack_course": clean("" if code is None else str(code))}
    remove = []
    for key in ("grade", "graded_pct"):
        value = _number(course.get(key))
        if value is None:
            remove.append(key)
        else:
            set_[key] = value
    set_["approximate"] = bool(course.get("approximate"))
    set_["events"] = False
    return set_, remove


def info_lines(info):
    """Give the lines of the info block for the `info` list of a course (AC78, AC79, AC82, AC83).

    An entry is a dict with `name` and `value` (it gives `name: value`, or `name` for an empty
    value) or a text. A text is split only at `\\n`. In each line, each tab becomes one space, and
    each other control character goes away. A line that starts with three backticks after spaces,
    or that is a marker of the info block after spaces, gets one `\\` before it. Thus no line in
    the block closes the fence or the block."""
    out = []
    for entry in info or ():
        if isinstance(entry, dict):
            name = entry.get("name")
            value = entry.get("value")
            name = "" if name is None else str(name)
            value = "" if value is None else str(value)
            text = f"{name}: {value}" if value != "" else name
        else:
            text = "" if entry is None else str(entry)
        for line in text.split("\n"):
            line = _INFO_CONTROL.sub("", line.replace("\t", " "))
            if _FENCE_LINE.match(line) or line.strip(" ") in (INFO_START, INFO_END):
                line = "\\" + line
            out.append(line)
    return out


def _marker(line):
    """Give INFO_START or INFO_END for a marker line (with or without its line end), else None."""
    text = line.rstrip("\n").rstrip("\r").strip(" \t")
    return text if text in (INFO_START, INFO_END) else None


def info_block(body, info):
    """Give the body of a course note with the info block for `info` (AC54, AC78, AC79, AC81).

    The block is the start marker, a line of three backticks, the lines of info_lines(), a line of
    three backticks and the end marker. When the body has one start marker and one end marker after
    it, only the lines from the start marker to the end marker change; the text before and after
    them stays byte for byte. When the body has no marker, the block goes at the end, after an empty
    line. No info and no marker give the body unchanged. Each other set of markers (one marker
    only, two start markers, an end marker before the start marker) gives ValueError, because the
    bridge does not know where the user text is. The block uses the line end of the body: CRLF when
    the first line of the body ends with CRLF, else LF."""
    # The lines of the body, each with its line end. A line ends only at `\n` (AC83).
    rows = _BODY_LINE.findall(body)
    marks = [(i, m) for i, m in ((i, _marker(r)) for i, r in enumerate(rows)) if m is not None]
    first_end = body.find("\n")
    eol = "\r\n" if first_end > 0 and body[first_end - 1] == "\r" else "\n"
    block = [INFO_START, FENCE] + info_lines(info) + [FENCE, INFO_END]
    if not marks:
        if not info:
            return body
        before = body
        if before and not before.endswith("\n"):
            before += eol
        if before:
            before += eol
        return before + eol.join(block) + eol
    if [m for _, m in marks] != [INFO_START, INFO_END]:
        raise ValueError(BAD_INFO_MARKERS)
    start, end = marks[0][0], marks[1][0]
    end_row = rows[end]
    tail = end_row[len(end_row.rstrip("\n").rstrip("\r")):]
    text = eol.join(block) + tail
    return "".join(rows[:start]) + text + "".join(rows[end + 1:])


SNAPSHOT_VERSION = 1  # the `version` of zennotes.json (AC106)
SNAPSHOT_TEMP = ".zennotes.json."  # the prefix of a temporary file of save_snapshot()
SNAPSHOT_PARTS = ("items", "courses", "adopted")  # the objects of the snapshot (plan decision 3)
MT_KEEP = 6  # the current MACTrack value and five earlier values of a shared key (AC88, F6)


def empty_snapshot():
    """Give a new snapshot with no record."""
    return {"version": SNAPSHOT_VERSION, **{part: {} for part in SNAPSHOT_PARTS}}


def load_snapshot(path=None):
    """Give (data, state) for the snapshot file zennotes.json (AC90, AC106, AC107, plan decision 3).

    The state is one of:
    - `ok`: the file is a JSON object with `version` 1. The data is that object, with an empty
      object for each absent part of SNAPSHOT_PARTS.
    - `absent`: there is no file. There is no log line.
    - `bad`: the bridge cannot read the file, the file is not UTF-8 JSON, the file is not a JSON
      object, or a part of SNAPSHOT_PARTS is not an object. There is one log line (AC90).
    - `foreign`: the file is a JSON object with no `version` key, or with a `version` value other
      than the number 1. There is one log line (AC107).
    Each state other than `ok` gives a new empty snapshot as the data. This function changes no
    file. A log line has the type of the error only, and no part of the file."""
    path = path or store.bridge_path()
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read().decode("utf-8"))
    except FileNotFoundError:
        return empty_snapshot(), "absent"
    except (OSError, ValueError, RecursionError) as e:
        # json.JSONDecodeError and UnicodeDecodeError are ValueError. A deep JSON nest gives RecursionError.
        log.warning("zennotes: the snapshot file cannot be read (%s); no override in this run", type(e).__name__)
        return empty_snapshot(), "bad"
    if not isinstance(data, dict):
        log.warning("zennotes: the snapshot file is not a JSON object; no override in this run")
        return empty_snapshot(), "bad"
    version = data.get("version")
    # True is equal to 1 in Python, so the type check is necessary.
    if type(version) is not int or version != SNAPSHOT_VERSION:
        log.warning("zennotes: the snapshot file has an unknown version; no override and no snapshot write in this run")
        return empty_snapshot(), "foreign"
    for part in SNAPSHOT_PARTS:
        data.setdefault(part, {})
        if not isinstance(data[part], dict):
            log.warning("zennotes: the snapshot file has a bad %s part; no override in this run", part)
            return empty_snapshot(), "bad"
    return data, "ok"


def save_snapshot(path, data):
    """Write data as the snapshot file zennotes.json, with `version` 1 (AC106).

    The `version` of data does not go into the file, and the data of the caller does not change.
    An absent part of SNAPSHOT_PARTS gets an empty object. As in store.write_session(), the data goes
    to a new temporary file from mkstemp() in the same folder, which has mode 0600 from creation.
    os.replace() then puts it in the place of zennotes.json, so the file has mode 0600 also when an
    old file had another mode. On each error, the temporary file is deleted, the old file stays, and
    the error goes to the caller."""
    path = path or store.bridge_path()
    doc = empty_snapshot()
    doc.update((k, v) for k, v in data.items() if k != "version")
    text = json.dumps(doc, indent=1, sort_keys=True).encode()
    fd, temp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=SNAPSHOT_TEMP)
    try:
        try:
            view = memoryview(text)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def _same(a, b):
    """True when a and b are the same MACTrack value. A bool is not equal to a number here."""
    return isinstance(a, bool) == isinstance(b, bool) and a == b


def push_mt(record, key, value):
    """Add the MACTrack value of a shared key to the snapshot record of an item (AC88).

    The list record["keys"][key]["mt"] has the current value last, and up to five earlier values
    before it, the oldest first. When value is the same as the current value, nothing changes. Else,
    an earlier copy of value goes out of the list, value goes at the end, and the oldest values go
    out above MT_KEEP values. A list that is not a list (from an old file) starts again. Give True
    when the list changed. The other fields of the record do not change."""
    entry = record.setdefault("keys", {}).setdefault(key, {})
    mt = entry.get("mt")
    if not isinstance(mt, list):
        mt = []
    if mt and _same(mt[-1], value):
        return False
    mt = [v for v in mt if not _same(v, value)] + [value]
    entry["mt"] = mt[-MT_KEEP:]
    return True


# ---- The run (spec MCT-003 AC1-AC3, AC6-AC9, AC11-AC14, AC19-AC26, AC29-AC32, AC34, AC42, AC51,
# AC53, AC54, AC60, AC64, AC65, AC76, AC80, AC81, AC90, AC93, AC94, AC106, AC117, plan decisions 3,
# 4, 5 and 8; AC35-AC37, AC55, AC74, AC75, AC95, AC104, plan decision 6; AC88-AC91, AC107,
# AC119-AC121) ----------------------------------------------------------------------------------------
#
# A run reads the bridge folder, matches each note to an item, sends the edits of `status`, `due`,
# `when` and `weight` from the vault to set_override(), makes a manual item for each new task note
# or event note of the user, and then writes the MACTrack values into the notes. It writes a note
# only when its text changes (AC51). It never renames, moves or deletes a note.

MAX_ADOPT = 10  # the maximum number of manual items that one run makes from notes of the user (AC95)
MAX_EDITS = 5  # above this number of new vault edits in one run, the run sends none (AC91)
ACCEPT_COMMAND = "server.py --zennotes --accept-edits"  # the command that sends the pending edits (AC92)
SHARED_KEYS = ("status", "due", "when", "weight")  # the shared keys of an item note (spec terms)
EDIT_KEYS = ("status", "due", "when", "weight")  # the shared keys whose vault edits the run sends
OWNED_FOR_REMOVE = ("mactrack_id", "course", "kind")  # a removed due needs these keys in the note (AC68)
# The reasons why the run sends no `due` edit. Each gives one log line (AC33, AC66, AC68).
REFUSE_REPEAT = "repeat"
REFUSE_UNREADABLE = "unreadable"
REFUSE_PARTIAL = "partial"
# The zn statuses that mean finished. zn reads `status` in lower case (AC65, AC117).
FINISHED = ("done", "complete", "completed", "x", "cancelled", "canceled")
_NUMBER = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
# zn IsValidClockTime: a 24-hour `HH:MM` with two digits each.
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


class Result:
    """The result of run(). error is True when the run had an error (plan decision 8). written is
    the list of the relative paths (text) of the notes that the run wrote, in write order. poll is
    the poll base after the run (AC52), as poll_state() gives it, or None when the run did not scan:
    the mtime of each file of the scan of the run, and the mtime of each note that the run wrote.
    Thus a user save after the scan of the run is a change for the next poll."""

    def __init__(self):
        self.error = False
        self.written = []
        self.poll = None


class _Dirs:
    """The open folder descriptors of one run, by the relative path of the folder (a tuple). The
    bridge folder is (). Each folder is opened with open_dir() relative to its parent (AC97)."""

    def __init__(self, root_fd):
        self.fds = {(): root_fd}

    def get(self, folder, make=False):
        fd = self.fds.get(folder)
        if fd is None:
            fd = open_dir(self.get(folder[:-1], make), folder[-1], make=make)
            self.fds[folder] = fd
        return fd

    def close(self):
        for fd in self.fds.values():
            os.close(fd)
        self.fds = {}


def _rel(path):
    """Give the relative path text of a tuple of components, as the snapshot keeps it."""
    return "/".join(path)


def _under(path, skipped):
    """True when path, or a folder above it, is in skipped."""
    return any(path[:n] in skipped for n in range(1, len(path) + 1))


def course_folder(code):
    """Give the name of the course folder of a course code (AC15, AC53). The rules of file_name()
    apply. A code that gives an empty name gives `course`."""
    name = file_name("" if code is None else str(code), "")
    return "course" if name == "item-" else name


def _mid_value(mid):
    """Give the `mactrack_id` value to write: a number for a text of ASCII digits, else the text."""
    return int(mid) if mid.isascii() and mid.isdigit() else mid


def _mt_value(item, key):
    """Give the MACTrack value of a shared key of an item, as the snapshot keeps it (plan decision 4):
    `status` as done or not done, `due` and `when` as the local date and time, `weight` as a number."""
    if key == "status":
        return bool(item.get("done")) or item.get("mark") is not None
    if key in ("due", "when"):
        return local_due(item.get("due"))
    return _number(item.get("weight"))


def _shared_keys(event):
    """Give the shared keys of a task note or of an event note."""
    return ("when", "weight") if event else ("status", "due", "weight")


def _note_value(fields, key):
    """Give the value of a key of a note as the snapshot keeps it: the first item, or None for a
    key that the note does not have."""
    values = fields.get(key)
    return values[0] if values else None


def finished(status):
    """True when a note status is a finished zn status, in each letter case (AC65, AC117)."""
    return isinstance(status, str) and status.lower() in FINISHED


def read_number(text):
    """Give the number of a note value (`weight`), or None when the value is not a decimal number.
    A value with no `.` gives an int. A value that is not finite gives None. A value with more
    digits than int() reads (sys.int_info) gives None."""
    if not isinstance(text, str) or not _NUMBER.fullmatch(text):
        return None
    if "." not in text:
        try:
            return int(text)
        except ValueError:
            return None
    value = float(text)
    return value if value not in (float("inf"), float("-inf")) else None


def _iso_date(text):
    """zn IsValidISODate: True for a real date `YYYY-MM-DD`."""
    if not _DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _date_time_range(text):
    """zn parseDateTimeRange: give (date, start, end, ok) of a value `YYYY-MM-DD`,
    `YYYY-MM-DDTHH:MM` or `YYYY-MM-DDTHH:MM-HH:MM`. ok is True only for one of these forms, with an
    end time that is later than the start time. date is "" when the value does not start with a
    real date."""
    if len(text) < 10 or not _iso_date(text[:10]):
        return "", "", "", False
    day, rest = text[:10], text[10:]
    if rest == "":
        return day, "", "", True
    if rest[0] != "T":
        return (day if rest.startswith(("-", "/", "..")) else ""), "", "", False
    rest = rest[1:]
    if _CLOCK.fullmatch(rest):
        return day, rest, "", True
    if len(rest) >= 6 and _CLOCK.fullmatch(rest[:5]) and rest[5] == "-":
        start, tail = rest[:5], rest[6:]
        if _CLOCK.fullmatch(tail) and tail > start:
            return day, start, tail, True
        return day, start, "", False
    return day, "", "", False


def read_due(value, key):
    """Give the MACTrack due of a note value of `due` (task) or `when` (event), or None when the
    bridge cannot read the value (AC27, AC28, AC66, AC67).

    The result is `YYYY-MM-DD`, or `YYYY-MM-DDTHH:MM` with no zone, so parse_due() of server.py
    reads it as local time (plan decision 13). The bridge reads only the values that zn reads with
    no problem (zn SplitDateTime and ParseWhenValue):
    - a date, or a date with a start time;
    - a time range `YYYY-MM-DDTHH:MM-HH:MM` with an end after the start: the start time (AC67);
    - for `when` only, a range of days `start/end`, with a date at the two ends or a date and time
      at the two ends, and an end that is not before the start: the first date, with its start time
      when it has one (AC67). zn reads a `due` with `/` as its date with no time, and as a value
      that is not correct, so the bridge does not read it.
    Each other value gives None, also a time that is not correct (`T25:00`) and `..`."""
    if not isinstance(value, str):
        return None
    cut = value.find("/")
    if key == "when" and cut >= 10:
        day, start, end, ok = _date_time_range(value[:cut])
        if not ok or end:
            return None
        to_day, to_start, to_end, to_ok = _date_time_range(value[cut + 1:])
        if not to_ok or to_end or (start == "") != (to_start == ""):
            return None
        if (to_day < day) if not start else (f"{to_day}T{to_start}" <= f"{day}T{start}"):
            return None
    else:
        day, start, _, ok = _date_time_range(value)
        if not ok:
            return None
    return f"{day}T{start}" if start else day


def has_repeat(fields):
    """True when a note has a `repeat` key (AC33, AC70)."""
    return "repeat" in fields


def _vault_mt(key, value):
    """Give the MACTrack value of a note value of a shared key, as _mt_value() gives it: `status` as
    done or not done, `due` and `when` as read_due() gives them (None for a removed key), `weight`
    as a number."""
    if key == "status":
        return finished(value)
    if key in ("due", "when"):
        return None if value is None else read_due(value, key)
    return read_number(value)


def vault_edits(fields, item, record, fenced=True, accept=False):
    """Give (override, keys, refused, pending) for the vault edits of the shared keys of one note
    (plan decision 4). fields are the note fields, item is the item of course_view(), record is the
    snapshot record of the note, and fenced is True when the frontmatter has its end fence. accept
    is True for a run of ACCEPT_COMMAND (AC92). override has the fields for set_override(), and keys
    has the note keys that give them. refused has a pair (key, reason) for each `due` or `when`
    change that the run does not send (REFUSE_REPEAT, REFUSE_UNREADABLE, REFUSE_PARTIAL); the run
    writes one log line for each. pending has the note value of each key with a pending edit after
    this check (AC89, AC119-AC121).

    A key is a vault change only when the note value differs from the last note value in the
    snapshot. A record with no note value for the key gives no edit. Then:
    - `status`: a finished status (FINISHED, in each letter case) means `done` true (AC22, AC65,
      AC117). Another status means `done` false, but only when the last note value was a finished
      status (AC23), or when the key had a pending edit (AC120). A change from a status that is not
      finished to another status that is not finished is no edit (AC24, AC25). An item with a mark
      gets no `done` edit (AC26).
    - `weight`: a decimal number gives a `weight` override (AC29). Each other value, and a removed
      key, gives no edit.
    - `due` (task) and `when` (event): a value of read_due() gives a `due` override (AC27, AC28,
      AC67). A value that read_due() cannot read gives no edit (AC66). A removed key gives a `due`
      override of null, but only when the frontmatter has its end fence and the keys `mactrack_id`,
      `course` and `kind` (AC68, risk R8). A key with no value is not a removed key.
    - A note with a `repeat` key gives no `due` edit and no `done` edit (AC33, AC70).
    A value that is the same as the current MACTrack value is no edit. A value that is the same as
    an earlier MACTrack value in the `mt` list of the record (not the current value) is not sent: it
    is a pending edit (AC89, risk R3). The owned keys and `title` never give an edit (AC30, AC60,
    AC76).

    The pending edits (AC119-AC121): a pending edit is the `pending` value of the record entry of a
    key. When the note value is the same as the last note value, the pending edit stays, but it
    ends when the current MACTrack value is the same as its value (AC121). When the note value
    changed, the old pending edit ends, and the newest note value is a new vault change with the
    rules above (AC120). Thus the bridge never sends an older vault value after a newer one. The
    limit of AC91 is a rule of the run, not of one note.

    With accept True (AC92), each pending edit is a vault change with the note value, and AC89 does not
    apply: the value goes into override, not into pending. The other rules stay (AC26, AC33, AC66,
    AC70). Thus pending is empty, and a pending edit that a rule refuses ends."""
    override, keys, refused, pending = {}, [], [], {}
    entries = record.get("keys")
    if not isinstance(entries, dict):
        return override, keys, refused, pending
    repeat = has_repeat(fields)
    for key in EDIT_KEYS:
        entry = entries.get(key)
        if key not in _shared_keys(is_event(item)) and not _held_status(key, entry):
            continue
        if not isinstance(entry, dict) or "note" not in entry:
            continue
        now = _mt_value(item, key)
        held = "pending" in entry
        value = _note_value(fields, key)
        if value == entry["note"] and not (held and accept):
            if held and not _same(_vault_mt(key, entry["pending"]), now):
                pending[key] = entry["pending"]
            continue
        if key == "status":
            if value is None or repeat:
                continue
            if finished(value):
                want = True
            elif finished(entry["note"]) or held:
                want = False
            else:
                continue
            if _same(want, now) or item.get("mark") is not None:
                continue
            field = "done"
        elif key in ("due", "when"):
            if repeat:
                refused.append((key, REFUSE_REPEAT))
                continue
            if key not in fields:
                if not fenced or not all(k in fields for k in OWNED_FOR_REMOVE):
                    refused.append((key, REFUSE_PARTIAL))
                    continue
                want = None
            else:
                want = read_due(first(fields[key]), key)
                if want is None:
                    refused.append((key, REFUSE_UNREADABLE))
                    continue
            if _same(want, now):
                continue
            field = "due"
        else:
            want = read_number(value)
            if want is None or _same(want, now):
                continue
            field = "weight"
        mt = entry.get("mt") if isinstance(entry.get("mt"), list) else []
        if not accept and any(_same(want, v) and not _same(v, now) for v in mt):
            pending[key] = value
            continue
        override[field] = want
        keys.append(key)
    return override, keys, refused, pending


def _held_status(key, entry):
    """True when entry is the record entry of a pending `status` edit. Such an edit stays also when
    the item becomes an event, whose note has no `status` (_retype())."""
    return key == "status" and isinstance(entry, dict) and "pending" in entry and "note" in entry


def _retype(fields, item, record, mid):
    """Give (fields, moved) for a note whose item changed its type since the record (task to event,
    or event to task). A type change does not end a pending edit.

    The note still has the keys of the old type. The record entry of `due` becomes the entry of
    `when` (or the reverse), and the given fields read the old key as the new key. Thus a pending
    `due` becomes a pending `when`. A pending `status` stays in the record also for an event; the
    fields give its last note value when the note has no `status`. moved has the note value of each
    key that the note gets from another key, so the run writes it into the note when it keeps the
    value. The first run after a change to an event writes one log line, with no value, when the
    record has a pending `status`. With no type change, the fields and the record do not change."""
    moved = {}
    entries = record.get("keys")
    if not isinstance(entries, dict):
        return fields, moved
    event = is_event(item)
    old = record.get("type")
    view = dict(fields)
    if old in ("task", "event") and old != ("event" if event else "task"):
        src, dst = ("due", "when") if event else ("when", "due")
        if src in entries and dst not in entries:
            entries[dst] = entries.pop(src)
        if src in view and dst not in view:
            view[dst] = view.pop(src)
            moved[dst] = _note_value(view, dst)
        if event and _held_status("status", entries.get("status")):
            log.warning("zennotes: item %s has a pending status edit; the event note does not show the status", mid)
    entry = entries.get("status")
    if _held_status("status", entry) and "status" not in view and entry["note"] is not None:
        view["status"] = [entry["note"]]
        if not event:
            moved["status"] = entry["note"]
    return view, moved


def held_edits(fields, item, record):
    """Give the pending edits that stay in a run with read-back off (AC96, plan ambiguity A9): {key:
    vault value} for each key of the record with a pending edit whose note value did not change. The
    run reads no new vault edit, so a pending edit ends when the note value changed (AC120 does not
    apply) or when the MACTrack value is the same as its value (AC121)."""
    pending = {}
    entries = record.get("keys")
    if not isinstance(entries, dict):
        return pending
    for key in EDIT_KEYS:
        entry = entries.get(key)
        if not isinstance(entry, dict) or (key not in _shared_keys(is_event(item)) and not _held_status(key, entry)):
            continue
        if "pending" not in entry or "note" not in entry or _note_value(fields, key) != entry["note"]:
            continue
        if not _same(_vault_mt(key, entry["pending"]), _mt_value(item, key)):
            pending[key] = entry["pending"]
    return pending


def _keep(key, n, item, record):
    """True when the run keeps the note value of an edit key, and does not write the MACTrack value
    (plan decision 4). The note n has a snapshot record.

    A key that sent an edit in this run keeps the vault value. A `status` stays while it agrees
    with the MACTrack `done` value: a finished status for a done item, another status for an item
    that is not done (AC24, AC25, AC26). A `weight`, a `due` and a `when` stay while the MACTrack
    value is the same as the last MACTrack value in the snapshot. Thus a value that the run refused
    stays in the note until MACTrack changes (AC66, AC69, plan ambiguity A7). The same applies to the
    `status` of a note with `repeat` (AC70), but not for an item with a mark (AC26). A removed `due`
    or `when` that the run refused (AC68) does not stay: the note gets the MACTrack due again.

    A key with a pending edit keeps the vault value, also when MACTrack changes (AC119 item 2,
    AC121). When a pending edit ended in this run and the note value gives the MACTrack value
    (AC120 item 1, AC121), the note keeps its value, for example a time range in `due`.

    With read-back off (AC96), only a pending edit and a value that gives the MACTrack value stay.
    Each other key gets the MACTrack value."""
    if key in n.get("edited", ()) or key in n.get("pending", ()):
        return True
    if n.get("no_readback"):
        return _agrees(key, n["fields"], item)
    if key in n.get("restore", ()):
        return False
    entries = record.get("keys")
    entry = entries.get(key) if isinstance(entries, dict) else None
    if isinstance(entry, dict) and "pending" in entry and _agrees(key, n["fields"], item):
        return True
    if key == "status":
        value = _note_value(n["fields"], key)
        if value is not None and finished(value) == _mt_value(item, key):
            return True
        if not has_repeat(n["fields"]) or item.get("mark") is not None:
            return False
    if not isinstance(entry, dict) or "note" not in entry:
        return False
    mt = entry.get("mt")
    return isinstance(mt, list) and bool(mt) and _same(mt[-1], _mt_value(item, key))


def _remember(record, item, path, final, title, pending=None):
    """Write the snapshot record of the note of an item after a run read or wrote the note.

    record gets the relative path, the ids of the merged group, the note type, the last title that
    the bridge wrote (when title is not None), and for each shared key the MACTrack value (push_mt(),
    AC88) and the note value. A key of the other note type goes out of the record. pending has the
    vault value of each key with a pending edit (AC119 item 1): such a key gets `pending`, and each
    other key loses its `pending`. With pending None, the `pending` values do not change."""
    event = is_event(item)
    record.pop("deleted", None)
    record["path"] = _rel(path)
    record["ids"] = sorted(item.get("ids") or [item["id"]])
    record["type"] = "event" if event else "task"
    if title is not None:
        record["title"] = title
    fields = read(final)[0]
    keys = _shared_keys(event)
    if not isinstance(record.get("keys"), dict):
        record["keys"] = {}
    for key in list(record["keys"]):
        if key not in keys:
            # A pending `status` of an event stays (_retype()).
            if _held_status(key, record["keys"][key]) and (pending is None or key in pending):
                if pending is not None:
                    record["keys"][key]["pending"] = pending[key]
                continue
            del record["keys"][key]
    for key in keys:
        push_mt(record, key, _mt_value(item, key))
        values = fields.get(key)
        entry = record["keys"][key]
        entry["note"] = values[0] if values else None
        if pending is None:
            continue
        if key in pending:
            entry["pending"] = pending[key]
        else:
            entry.pop("pending", None)


def _birth(st):
    """Give the creation time of a stat result, or None when the file system gives none. A value of
    0 or less is not a creation time (a file system with no creation time can give it)."""
    value = getattr(st, "st_birthtime", None)
    return value if isinstance(value, (int, float)) and value > 0 else None


def older(a, b):
    """True when the file of the stat result a is older than the file of the stat result b (AC73).

    The older file has the earlier creation time (st_birthtime). When one of the two files has no
    creation time, or the two creation times are the same, the older file has the earlier mtime
    (st_mtime_ns). Two files with the same times are not older than each other."""
    ba, bb = _birth(a), _birth(b)
    if ba is not None and bb is not None and ba != bb:
        return ba < bb
    return a.st_mtime_ns < b.st_mtime_ns


def _oldest(notes):
    """Give the note of the list (dicts with `st` and `path`) whose file is the oldest (AC73). For
    notes of the same age, the first relative path in sort order is the oldest."""
    best = None
    for n in sorted(notes, key=lambda n: n["path"]):
        if best is None or older(n["st"], best["st"]):
            best = n
    return best


def _write(dirs, path, text, result, new=False, expect=None):
    """Write the note at the relative path through write_atomic() in its folder. Give True on
    success. A name that is not a regular file is a skip with one log line (AC16, AC63). A
    read-only file is a skip with one log line, and not an error (spec F5). A new note
    whose name another program took after free_name() is a skip with one log line; the next run
    gives the next free name (AC61). A note that changed after the read (expect, the stat result of
    the read) is a skip with one log line; the next run reads it again. Each other OSError is an error of the run, with one log line.
    A log line has the path and the error type only (AC41)."""
    try:
        mtimes = []
        write_atomic(dirs.get(path[:-1]), path[-1], text, new=new, expect=expect, mtimes=mtimes)
    except ChangedError:
        log.warning("zennotes: skipped note %s, it changed after the read; the next run reads it again", show(path))
        return False
    except NotRegularError:
        log.warning("zennotes: skipped note %s, not a regular file", show(path))
        return False
    except FileExistsError:
        log.warning("zennotes: skipped new note %s, another program made a file at the name", show(path))
        return False
    except ReadOnlyError:
        log.warning("zennotes: skipped note %s, the file is read-only", show(path))
        return False
    except OSError as e:
        log.error("zennotes: note %s not written: %s", show(path), type(e).__name__)
        result.error = True
        return False
    result.written.append(_rel(path))
    if result.poll is not None:
        result.poll[tuple(path)] = mtimes[0]
    return True


def _course_text(text, code, course, path):
    """Give the course note text with the keys of course_keys() and the info block (AC8, AC53,
    AC54, AC78-AC81). Bad info markers give one log line, and the body does not change."""
    set_, remove = course_keys(code, course)
    new = update(text, set=set_, remove=remove)
    body = split(new)[1]
    head = new[:len(new) - len(body)]
    try:
        body = info_block(body, course.get("info"))
    except ValueError:
        log.warning("zennotes: course note %s, %s; the body is not changed", show(path), BAD_INFO_MARKERS)
    return head + body


def user_item(n):
    """True when the note n (a note of _read_notes() with no snapshot record, no adopt record and no
    `mactrack_id` value) is a note of the user that gives a manual item (AC35, AC75): it is in a
    folder below the bridge folder, it has no `mactrack_course` key (AC55), and it has the task
    marker (the task tag or `page-type: task`) or `page-type: event`. A note with no marker gives no
    item (AC74)."""
    if len(n["path"]) < 2 or "mactrack_course" in n["fields"]:
        return False
    return has_task_tag(n["fields"]) or has_page_type(n["text"], "task") or has_page_type(n["text"], "event")


def _event_kind(title):
    """Give the kind of the manual item of an event note of the user: the first kind of EVENT_KINDS
    that starts a word of the title, else the first kind of EVENT_KINDS. Thus the item gives an
    event note again when it has a due (AC2)."""
    return next((k for k in EVENT_KINDS if re.search(r"\b" + k, title, re.I)), EVENT_KINDS[0])


def adopt_body(n):
    """Give (body, done) for create_item() from a note of the user (AC35, AC75), or None when the
    note gives no item.

    body has `course` (the name of the first folder below the bridge folder; create_item() gives
    course_key() of it), `title` (the `title` key, else the file name with no `.md`), `due` (from
    `due` in a task note, from `when` in an event note, as read_due() gives it), and `weight` (a
    number of read_number()). An event note (`page-type: event`) also gives `kind` (_event_kind()).
    A task note gives no `kind`, so MACTrack gives the kind of the title. done is True for a task
    note with a finished `status`. A `due`, `when` or `weight` value that the bridge cannot read, or
    no title, gives None: the note stays as it is, so the user can correct it."""
    fields, path = n["fields"], n["path"]
    event = has_page_type(n["text"], "event")
    title = clean(first(fields.get("title", []))).strip()
    if not title:
        title = clean(path[-1][:-len(".md")]).strip()
    if not title:
        return None
    body = {"course": path[0], "title": title}
    key = "when" if event else "due"
    value = first(fields.get(key, []))
    if value != "":
        due = read_due(value, key)
        if due is None:
            return None
        body["due"] = due
    value = first(fields.get("weight", []))
    if value != "":
        weight = read_number(value)
        if weight is None:
            return None
        body["weight"] = weight
    if event:
        body["kind"] = _event_kind(title)
    return body, not event and finished(first(fields.get("status", [])))


def _agrees(key, fields, item):
    """True when the note value of a shared key gives the same MACTrack value as the item: the run
    keeps such a value in an adopted note, so a time range in `when` stays (AC67)."""
    value = _note_value(fields, key)
    if value is None:
        return False
    if key == "status":
        return finished(value) == _mt_value(item, key)
    if key in ("due", "when"):
        return _same(read_due(value, key), _mt_value(item, key))
    return _same(read_number(value), _mt_value(item, key))


def _read_notes(dirs, found, skipped, skipped_dirs, skipped_ids, skipped_names):
    """Read each `.md` file of the scan. Give the list of notes: dicts with `path`, `text`,
    `fields`, `fenced` (the frontmatter has its end fence) and `st` (the os.fstat result of
    read_note()). A note that read_note() skips, or whose frontmatter the reader cannot read (AC71),
    goes into skipped with one log line. A folder that the run cannot open also goes into
    skipped_dirs. For a skipped note with a read text (AC71, AC103, not UTF-8 text), skipped_ids gets
    its `mactrack_id` from read_loose(), so its item keeps the note also with no snapshot record or
    after a move (AC105). For a skipped note with no read text (for example AC98, AC99), or with no
    `mactrack_id` that read_loose() can find, skipped_names gets its file name."""
    notes = []
    for f in found.files:
        if not f.name.endswith(".md"):
            continue
        try:
            fd = dirs.get(f.path[:-1])
        except (OSError, ValueError) as e:
            log.warning("zennotes: skipped folder %s: %s", show(f.path[:-1]), type(e).__name__)
            skipped.add(f.path[:-1])
            skipped_dirs.add(f.path[:-1])
            continue
        loose = []
        note = read_note(fd, f.name, f.path, loose)
        if note is None:
            skipped.add(f.path)
            mid = first(read_loose(loose[0]).get("mactrack_id", [])) if loose else None
            if mid:
                skipped_ids.append(mid)
            else:
                skipped_names.add(f.name)
            continue
        try:
            fields, fenced = read(note.text)
        except FrontmatterError:
            log.warning("zennotes: skipped note %s, frontmatter that the reader cannot read", show(f.path))
            skipped.add(f.path)
            mid = first(read_loose(note.text).get("mactrack_id", []))
            if mid:
                skipped_ids.append(mid)
            else:
                skipped_names.add(f.name)
            continue
        notes.append({"path": f.path, "text": note.text, "fields": fields, "fenced": fenced, "st": note.st})
    return notes


def run(root, view, set_override, create_item, snapshot_path, marker, readback=True, accept=False,
        course_key=None):
    """Do one run of the bridge, and give a Result.

    root is the Config of config(). view() gives course_view() of MACTrack. set_override(item_id,
    fields) and create_item(body) are the MACTrack callbacks; create_item() gives the id of the new
    manual item.
    snapshot_path is the path of zennotes.json (None gives store.bridge_path()). marker is the zn
    setting of zn_marker(). readback is False to read no edit from the vault (AC96), and accept is
    True for a run of ACCEPT_COMMAND (AC92).
    course_key(name) gives the MACTrack course key of a folder name (server.course_key()); with
    None, only the folder of file_name() of a course code is the folder of that course.

    The run opens the bridge folder (open_root()), scans it, reads each note, and matches each note
    to an item (plan decision 5): first by the relative path of a snapshot record, then by the
    relative path of an adopt record, then by its `mactrack_id`. A note belongs to the item whose
    `ids` contain the `mactrack_id`, or one of the ids of the snapshot record (AC12, AC13). For two
    or more notes of one item, the run uses only the note at the snapshot path, else the older note
    of older(), and writes one log line for each copy (AC73, spec F4). A note that the run skips
    (AC71, AC98-AC100, AC103) keeps its snapshot record, and its item gets no second note (AC105).
    Above MAX_ENTRIES files and folders, the run reads no note, writes no file and gives error True
    (AC101).

    The edits from the vault (plan decision 4): for each note with a snapshot record, vault_edits()
    gives the edits of `status`, `due`, `when` and `weight`, and the refused `due` edits, each with
    one log line (AC33, AC66, AC68). The run sends them to set_override(), one call for
    each item, before it writes a note (AC34). It writes one log line for each override, with the
    `mactrack_id` and the key name, and with no value (AC94). Then it gets view() again, so the
    notes get the values with the overrides. A note keeps the vault value of a key with an edit, a
    `status` that agrees with the MACTrack `done` value (AC24, AC25), and a refused value until
    MACTrack changes (_keep()). An exception from set_override() is an error of the run: the run
    writes no note and no snapshot, so the next run reads the same edits again.

    The pending edits (AC89, AC91, AC119-AC121, risk R3): a vault edit to an earlier MACTrack value
    of the `mt` list is a pending edit, and is not sent (AC89). When the notes give more than
    MAX_EDITS new vault edits in total, the run sends none, and each becomes a pending edit (AC91).
    The snapshot record keeps the vault value of each pending edit (`pending`), and the note keeps
    that value, also when MACTrack changes (AC119, AC121). A newer note value replaces a pending
    edit (AC120). A run that ends with pending edits writes one log line with their number and
    ACCEPT_COMMAND, and with no value (AC119).

    With accept True (ACCEPT_COMMAND, AC92), the run sends each pending edit and each new vault edit,
    with no MAX_EDITS limit and with no AC89 rule; the other refusals stay (vault_edits()). Then no
    pending edit stays.

    With readback False (MACTRACK_VAULT_READBACK=0, AC96), the run sends no override, makes no item
    from a note of the user, and writes the MACTrack values into the notes. Only a pending edit
    whose note value did not change stays, and its note keeps the vault value (held_edits(), plan
    ambiguity A9). Thus accept True sends nothing in such a run.

    The notes of the user (plan decision 6): a note with no `mactrack_id`, no snapshot record and no
    adopt record for its path, in a folder below the bridge folder, with the task marker or
    `page-type: event` and with no `mactrack_course` key, gives a manual item (user_item(),
    adopt_body(), AC35, AC55, AC74, AC75). The first folder name gives the course, so a new folder
    gives a new course (AC75). The run makes at most MAX_ADOPT items, for the first relative paths
    in sort order, and writes one log line with the number of the other notes; these notes do not
    change (AC95). For each item, the run calls create_item(), then writes the snapshot file with an
    adopt record (the relative path and the new id), and only then writes `mactrack_id`, `course`
    and `kind` into the note. A note at a path with an adopt record never gives a second item, also
    when the write of the note failed; a later run writes the note (AC36, AC104). An adopted note
    keeps each shared value that gives the MACTrack value (_agrees()). A task note with a finished
    `status` also gives a `done` override (AC94 log line). The run makes no item with the snapshot
    state `foreign`, because it cannot record the adopt step (AC107). A deleted note does not delete
    its item (AC37), and the run does not make the note of an adopted item again (_note_deleted(),
    spec F5). The note of an item from a site is made again.

    The course folder (spec F5): the run puts a course note or a new item note into the folder
    whose name gives the course with course_key(), and makes a folder only when there is none
    (_course_folders()).

    Then the run writes the course notes (AC8, AC53, AC54, AC80), updates the note of each item,
    makes the note of each item with no note (AC1-AC9), marks the note of a deleted item with
    `mactrack_missing: true` (AC14), and writes the snapshot (AC106). The snapshot gets the note
    values and the MACTrack values after the run, so a second run sends nothing (AC32).

    The title rule (AC11, AC76): the run writes a new MACTrack title only when the `title` of the
    note is the last title that the bridge wrote. For a note with no record of that title, the run
    writes it only when the note has no `title` key. With the
    snapshot state `absent` or `bad`, no note has a record (AC90). With the state `foreign`, the run
    writes no shared key and no title into a note that exists, and does not write the snapshot
    (AC107). With a state other than `ok`, or for a note with no record, the run sends no override
    (AC90, AC107)."""
    result = Result()
    old, state = load_snapshot(snapshot_path)
    snap = json.loads(json.dumps(old))
    try:
        root_fd = open_root(root.vault, root.folder)
    except (OSError, ValueError) as e:
        log.error("zennotes: the bridge folder cannot be opened: %s", type(e).__name__)
        result.error = True
        return result
    dirs = _Dirs(root_fd)
    try:
        done = _run(dirs, view, set_override, create_item, snapshot_path, snap, state, marker, result,
                    course_key, readback, accept)
        if done and state != "foreign" and (state != "ok" or snap != old):
            try:
                save_snapshot(snapshot_path, snap)
            except OSError as e:
                log.error("zennotes: the snapshot file not written: %s", type(e).__name__)
                result.error = True
    finally:
        dirs.close()
    return result


def _view(view, result):
    """Give (items, courses) of view(), or None after an error of the run with one log line."""
    try:
        data = view()
    except Exception as e:
        log.error("zennotes: the MACTrack data cannot be read: %s", type(e).__name__)
        result.error = True
        return None
    items = [it for it in data.get("items") or () if isinstance(it, dict) and isinstance(it.get("id"), int)]
    return items, data.get("courses") or {}


def _run(dirs, view, set_override, create_item, snapshot_path, snap, state, marker, result, course_key=None,
         readback=True, accept=False):
    """The body of run(). Give True when the run came to its end, so the snapshot can be written."""
    found = scan(dirs.fds[()])
    if found.error:
        result.error = True
        return False
    result.poll = {f.path: f.st.st_mtime_ns for f in found.files}
    got = _view(view, result)
    if got is None:
        return False
    items, courses = got
    foreign = state == "foreign"
    records = snap["items"]
    skipped, skipped_dirs, skipped_ids, skipped_names = set(found.skipped), set(found.dirs), [], set()
    notes = _read_notes(dirs, found, skipped, skipped_dirs, skipped_ids, skipped_names)
    folder_of = _course_folders(found.folders, skipped, course_key)

    # The identity of each note (plan decision 5).
    # After the run recorded the delete of a note (_note_deleted()), a note at its path matches the
    # item only through its `mactrack_id`. Thus a new note of the user at that path is a new note
    # (AC35), and the deleted note is not made again (spec F5).
    item_paths, course_paths, deleted = {}, {}, set()
    for mid, rec in records.items():
        if isinstance(rec, dict) and rec.get("deleted"):
            deleted.add(mid)
        elif isinstance(rec, dict) and isinstance(rec.get("path"), str):
            item_paths.setdefault(rec["path"], mid)
    for code, path in snap["courses"].items():
        if isinstance(path, str):
            course_paths.setdefault(path, code)
    # The adopt records: the relative path of a note of the user and the id of its manual item (AC104).
    adopted_paths = {path: str(i) for path, i in snap["adopted"].items()
                     if isinstance(i, int) and not isinstance(i, bool)}
    adopted_ids = {int(i) for i in adopted_paths.values()}
    adopted_paths = {path: mid for path, mid in adopted_paths.items() if mid not in deleted}
    item_notes, course_notes, user_notes = [], [], []
    for n in notes:
        rel = _rel(n["path"])
        mid = first(n["fields"].get("mactrack_id", []))
        code = first(n["fields"].get("mactrack_course", []))
        if rel in course_paths:
            n["code"] = course_paths[rel]
            course_notes.append(n)
        elif rel in item_paths:
            n["mid"], n["by_path"] = item_paths[rel], True
            item_notes.append(n)
        elif rel in adopted_paths:
            # An adopted note whose write failed: no second item, and this run writes it (AC104).
            n["mid"], n["by_path"], n["adopted"] = adopted_paths[rel], True, True
            item_notes.append(n)
        elif mid:
            n["mid"], n["by_path"] = mid, False
            item_notes.append(n)
        elif code:
            n["code"] = code
            course_notes.append(n)
        elif user_item(n):
            user_notes.append(n)
        # Each other note is a note of the user that gives no item (AC74). The run does not change it.

    def match(items, quiet):
        """Match the item notes to the items. Give (item_of, owner, gone, kept, hidden). quiet
        writes no log line, for the second match after the edits."""
        by_id = {}
        for it in items:
            for i in it.get("ids") or [it["id"]]:
                by_id.setdefault(i, it)

        def item_of(mid):
            rec = records.get(mid)
            if isinstance(rec, dict) and rec.get("gone"):
                return None  # SQLite can give the id of a deleted item to a new item (_gone())
            ids = [int(mid)] if mid.isascii() and mid.isdigit() else []
            if isinstance(rec, dict) and isinstance(rec.get("ids"), list):
                ids += [i for i in rec["ids"] if isinstance(i, int)]
            return next((by_id[i] for i in ids if i in by_id), None)

        # Two or more notes of one item: the run reads and writes only one note, and each other note is
        # a copy with one log line (AC73). The note at the snapshot path of the item wins. A write puts
        # a new file at the path (os.replace, AC20), so the creation time of the written note is not
        # its age (spec F4). Only when no note is at the snapshot path, the oldest note of older()
        # wins. The notes of a deleted item follow the same rule.
        groups, lost = {}, {}
        for n in item_notes:
            it = item_of(n["mid"])
            if it is not None:
                groups.setdefault(it["id"], []).append(n)
            elif n["mid"] in records or (n["mid"].isascii() and n["mid"].isdigit()):
                lost.setdefault(n["mid"], []).append(n)

        def oldest(group):
            n = _oldest([c for c in group if c["by_path"]] or group)
            for copy in sorted((c for c in group if c is not n), key=lambda c: c["path"]):
                if not quiet:
                    log.warning("zennotes: skipped note %s, a copy of the note %s", show(copy["path"]), show(n["path"]))
            return n

        owner = {item_id: oldest(groups[item_id]) for item_id in sorted(groups)}
        gone = [oldest(lost[mid]) for mid in sorted(lost)]
        # An item whose note the run skipped keeps its note and its record: the run makes no second
        # note (AC105). kept has the items whose snapshot path the run skipped, and the items of the
        # `mactrack_id` of a skipped note with a read text (AC71, AC103, not UTF-8 text). hidden has
        # the items whose snapshot path the scan did not find while the run skipped a folder: the
        # user can have moved the note into a skipped folder (AC100), so a new note can be a second
        # note. hidden also has the items whose snapshot path has the file name of a skipped note
        # with no read text (AC98, AC99): the user can have moved that note. Each other skipped file
        # does not hide a note, so the run makes a deleted note again (AC124). An item of kept or hidden whose note the run found at another path is updated
        # at that path (AC13); for example, a course folder that became a link after a move (AC63).
        kept, hidden = set(), set()
        files = {f.path for f in found.files}
        for mid, rec in records.items():
            if isinstance(rec, dict) and isinstance(rec.get("path"), str) and rec["path"]:
                path = tuple(rec["path"].split("/"))
                it = item_of(mid)
                if it is None:
                    continue
                if _under(path, skipped):
                    kept.add(it["id"])
                elif path not in files and (skipped_dirs or path[-1] in skipped_names):
                    hidden.add(it["id"])
        for mid in skipped_ids:
            it = item_of(mid)
            if it is not None:
                kept.add(it["id"])
        return item_of, owner, gone, kept, hidden

    item_of, owner, gone, kept, hidden = match(items, False)

    # The edits from the vault, before the first write (AC34, plan decision 4). Only a note with a
    # record in a snapshot of the state `ok` gives edits (AC90, AC107). Without such a record, the
    # pending edits are lost, and the note gets the MACTrack values (AC90).
    sent = False
    edits = []
    for it in items:
        n = owner.get(it["id"])
        rec = records.get(n["mid"]) if n is not None and state == "ok" else None
        if not isinstance(rec, dict):
            continue
        n["fields"], n["moved"] = _retype(n["fields"], it, rec, n["mid"])
        if not readback:
            # Read-back off (AC96): no edit goes to MACTrack, and no new pending edit starts.
            n["pending"], n["no_readback"] = held_edits(n["fields"], it, rec), True
            continue
        override, keys, refused, pending = vault_edits(n["fields"], it, rec, n["fenced"], accept)
        n["pending"] = pending
        for key, why in refused:
            if why == REFUSE_REPEAT:
                log.warning("zennotes: no due override from item %s, key %s: the note has a repeat key", n["mid"], key)
            elif why == REFUSE_UNREADABLE:
                log.warning("zennotes: no due override from item %s, key %s: a value that MACTrack cannot read",
                            n["mid"], key)
            else:
                log.warning("zennotes: no due override from note %s, key %s removed: the frontmatter has no end "
                            "fence or no mactrack_id, course or kind", show(n["path"]), key)
                n.setdefault("restore", []).append(key)
        if override:
            edits.append((it, n, override, keys))
    # Above MAX_EDITS new vault edits in one run, the run sends none of them, and each becomes a
    # pending edit (AC91, risk R3). The pending edits of AC89 and the edits that were already
    # pending do not count. A run of ACCEPT_COMMAND has no limit (AC92).
    if not accept and sum(len(keys) for _, _, _, keys in edits) > MAX_EDITS:
        for _, n, _, keys in edits:
            n["pending"].update((key, _note_value(n["fields"], key)) for key in keys)
        edits = []
    for it, n, override, keys in edits:
        try:
            set_override(it["id"], override)
        except Exception as e:
            log.error("zennotes: the override of item %s cannot be recorded: %s", n["mid"], type(e).__name__)
            result.error = True
            return False
        sent = True
        n["edited"] = keys
        for key in keys:
            log.warning("zennotes: override from the vault: item %s, key %s", n["mid"], key)

    # The notes of the user become manual items (AC35, AC75, AC95, AC104, plan decision 6). With
    # the snapshot state `foreign`, the run cannot record the adopt step, so it makes no item (AC107).
    # With read-back off, the run makes no item, and the notes do not change (AC96).
    ready = []
    for n in user_notes if readback and not foreign else ():
        got = adopt_body(n)
        if got is None:
            log.warning("zennotes: no item from note %s: no title, or a due, when or weight value that MACTrack "
                        "cannot read", show(n["path"]))
        else:
            ready.append((n, *got))
    ready.sort(key=lambda r: r[0]["path"])
    if len(ready) > MAX_ADOPT:
        log.warning("zennotes: %d more notes of the user give no item in this run; the limit is %d items for each run",
                    len(ready) - MAX_ADOPT, MAX_ADOPT)
    for n, body, done in ready[:MAX_ADOPT]:
        try:
            new_id = create_item(body)
        except ValueError as e:
            log.warning("zennotes: no item from note %s: %s", show(n["path"]), type(e).__name__)
            continue
        except Exception as e:
            log.error("zennotes: the item of note %s cannot be made: %s", show(n["path"]), type(e).__name__)
            result.error = True
            return False
        if isinstance(new_id, bool) or not isinstance(new_id, int):
            log.error("zennotes: the item of note %s has no id", show(n["path"]))
            result.error = True
            return False
        sent = True
        n["mid"], n["by_path"], n["adopted"] = str(new_id), True, True
        item_notes.append(n)
        log.warning("zennotes: new item %d from the note %s", new_id, show(n["path"]))
        # The adopt record goes to the file before the run writes the note (AC104, risk R9).
        snap["adopted"][_rel(n["path"])] = new_id
        try:
            save_snapshot(snapshot_path, snap)
        except OSError as e:
            # The note write gives the note its `mactrack_id`, so the next run makes no second
            # item. The run makes no more items, because it cannot record them.
            log.error("zennotes: the snapshot file not written: %s", type(e).__name__)
            result.error = True
            break
        if done:
            try:
                set_override(new_id, {"done": True})
            except Exception as e:
                log.error("zennotes: the override of item %d cannot be recorded: %s", new_id, type(e).__name__)
                result.error = True
                return False
            log.warning("zennotes: override from the vault: item %d, key status", new_id)
    if sent:
        got = _view(view, result)
        if got is None:
            return False
        items, courses = got
        item_of, owner, gone, kept, hidden = match(items, True)

    # The records of the deleted items, before a new item with the same id gets a note (_gone()).
    for n in gone:
        _gone(n, records)

    # The course notes first, so that `<course>/<course>.md` is the name of the course note (AC53).
    for code in sorted(courses, key=str):
        course = courses[code]
        if not isinstance(code, str) or not code.strip() or not isinstance(course, dict):
            continue
        mine = sorted((n for n in course_notes if n["code"] == code),
                      key=lambda n: (snap["courses"].get(code) != _rel(n["path"]), n["path"]))
        made = not mine  # a new course note: its name must still be free at the write (AC61)
        if mine:
            n = mine[0]
            path, text = n["path"], n["text"]
        else:
            rec_path = snap["courses"].get(code)
            if isinstance(rec_path, str) and rec_path and _under(tuple(rec_path.split("/")), skipped):
                continue
            folder = folder_of(code)
            if folder is None:
                continue  # the scan wrote the one log line of the link (AC16, AC63)
            try:
                fd = dirs.get((folder,), make=True)
                path, text = (folder, free_name(fd, course_folder(code))), ""
            except (OSError, ValueError) as e:
                log.warning("zennotes: skipped course folder %s: %s", show((folder,)), type(e).__name__)
                continue
        try:
            new = _course_text(text, code, course, path)
        except ValueError as e:
            log.warning("zennotes: skipped course note %s: %s", show(path), type(e).__name__)
            continue
        if new == text or _write(dirs, path, new, result, new=made, expect=None if made else n["st"]):
            snap["courses"][code] = _rel(path)

    for it in items:
        n = owner.get(it["id"])
        if n is not None:
            _update_note(dirs, n, it, records, state, foreign, marker, result)
        elif it["id"] in kept:
            pass  # the run wrote the one log line of the skip (AC105)
        elif it["id"] in hidden:
            log.warning("zennotes: no new note for item %d, its note can be in a skipped entry", it["id"])
        elif adopted_ids.intersection(it.get("ids") or [it["id"]]) or any(item_of(m) is it for m in deleted):
            _note_deleted(it, records, item_of)
        else:
            _new_note(dirs, it, records, item_of, marker, result, folder_of)

    # The note of a deleted item stays, with `mactrack_missing: true` (AC14).
    for n in gone:
        try:
            new = update(n["text"], set={"mactrack_missing": True})
        except ValueError as e:
            log.warning("zennotes: skipped note %s: %s", show(n["path"]), type(e).__name__)
            continue
        if new != n["text"]:
            _write(dirs, n["path"], new, result, expect=n["st"])

    # One log line for a run that ends with pending edits, with their number and no value (AC119).
    count = pending_count(snap)
    if count:
        log.warning("zennotes: pending edits from the vault: %d; %s sends them", count, ACCEPT_COMMAND)
    return True


def pending_count(snap):
    """Give the number of pending edits in the snapshot data snap (AC119)."""
    count = 0
    for rec in snap["items"].values():
        entries = rec.get("keys") if isinstance(rec, dict) else None
        if isinstance(entries, dict):
            count += sum(1 for e in entries.values() if isinstance(e, dict) and "pending" in e)
    return count


def _update_note(dirs, n, it, records, state, foreign, marker, result):
    """Write the MACTrack values into the note n of the item it, and update its snapshot record."""
    text, fields, mid = n["text"], n["fields"], n["mid"]
    rec = records.get(mid) if state == "ok" else None
    if not isinstance(rec, dict):
        rec = None
    try:
        set_, remove = item_keys(it, marker, text)
    except ValueError as e:
        log.warning("zennotes: skipped note %s: %s", show(n["path"]), type(e).__name__)
        return
    # A note keeps the `mactrack_id` that the bridge wrote first (plan decision 5, AC12, AC30).
    set_["mactrack_id"] = _mid_value(mid)
    # The title rule (AC11, AC76): a title that the user changed stays. With no record of the last
    # title that the bridge wrote (no record, or a snapshot of the state `absent` or `bad`), the
    # note keeps its `title`, unless it is the MACTrack title; a note with no `title` key gets it.
    if rec is not None and isinstance(rec.get("title"), str):
        if first(fields.get("title", [])) != rec["title"]:
            set_.pop("title")
    elif "title" in fields and first(fields["title"]) != set_["title"]:
        set_.pop("title")
    # The edit rule (plan decision 4): a vault value that the run keeps is not written over. A note
    # with no record gets the MACTrack values (AC90).
    if rec is not None and not foreign:
        for key in EDIT_KEYS:
            if key in _shared_keys(is_event(it)) and _keep(key, n, it, rec):
                set_.pop(key, None)
                remove = [k for k in remove if k != key]
                # After a type change, the note gets the kept value under the key of the new type.
                if n.get("moved", {}).get(key) is not None:
                    set_[key] = n["moved"][key]
    # An adopted note of the user keeps each shared value that gives the MACTrack value, for
    # example a time range in `when` (plan decision 6).
    if rec is None and n.get("adopted") and not foreign:
        for key in _shared_keys(is_event(it)):
            if _agrees(key, fields, it):
                set_.pop(key, None)
                remove = [k for k in remove if k != key]
    if foreign:
        for key in SHARED_KEYS + ("title",):
            set_.pop(key, None)
        remove = [key for key in remove if key not in SHARED_KEYS]
    try:
        new = update(text, set=set_, remove=remove)
    except ValueError as e:
        log.warning("zennotes: skipped note %s: %s", show(n["path"]), type(e).__name__)
        return
    if new != text and not _write(dirs, n["path"], new, result, expect=n["st"]):
        return
    if foreign:
        return
    record = rec if rec is not None else {}
    _remember(record, it, n["path"], new, set_.get("title"), n.get("pending"))
    records[mid] = record


def _gone(n, records):
    """Mark the snapshot record of the note n, whose item went away from MACTrack (AC14), with
    `gone`, the relative path, and the course and the title of the note. The id of the item does
    not match such a record again: SQLite can give the id of a deleted row with the highest id to a
    new row, and that new item gets its own note (_new_note())."""
    rec = records.get(n["mid"])
    if not isinstance(rec, dict):
        rec = records[n["mid"]] = {}
    rec["gone"] = True
    rec["path"] = _rel(n["path"])
    rec["course"] = first(n["fields"].get("course", []))
    rec.setdefault("title", first(n["fields"].get("title", [])))


def _note_deleted(it, records, item_of):
    """The user deleted the note of an item that came from a note of the user (an adopt record).
    The run makes no new note: the item stays in MACTrack, and its snapshot record gets `deleted`,
    so later runs do not make the note again. One log line the first time (spec F5). A note with the
    `mactrack_id` of the item matches it again, and _remember() then removes `deleted`."""
    mids = [m for m in records if item_of(m) is it] or [str(it["id"])]
    if not any(isinstance(records.get(m), dict) and records[m].get("deleted") for m in mids):
        log.warning("zennotes: no new note for item %d, the user deleted the note of this item", it["id"])
    for m in mids:
        if not isinstance(records.get(m), dict):
            records[m] = {}
        records[m]["deleted"] = True


def _course_folders(folders, skipped, course_key):
    """Give folder_of(code): the name of the folder of a course below the bridge folder (spec F5).

    The folder of a course is the first folder in sort order, directly below the bridge folder,
    whose name gives the course code with course_key(). With two or more such folders, there is one
    log line. With no such folder, it is course_folder(code), and the run makes it. A folder that the
    scan skipped (a symbolic link, or a folder that it could not open) gives None: the run writes no
    note for the course, and the scan wrote the log line (AC16, AC63). The result of each code stays
    for the run, so the run makes no second folder for a course."""
    names = sorted(set(folders) | {p[0] for p in skipped if len(p) == 1})
    chosen = {}

    def folder_of(code):
        if code in chosen:
            return chosen[code]
        own = course_folder(code)
        if course_key is not None and isinstance(code, str):
            same = [n for n in names if course_key(n) == code]
        else:
            same = [n for n in names if n == own]
        if len(same) > 1:
            log.warning("zennotes: %d folders give the same course; the run uses the folder %s",
                        len(same), show((same[0],)))
        folder = same[0] if same else own
        chosen[code] = None if (folder,) in skipped else folder
        return chosen[code]
    return folder_of


def _new_note(dirs, it, records, item_of, marker, result, folder_of):
    """Make the note of an item with no note in its course folder (AC1-AC9, AC15, AC61), and give
    it a new snapshot record. The old records of the item go away, because their notes are gone.

    folder_of() gives the course folder (spec F5). A course folder that the scan skipped (a
    symbolic link, or a folder that it could not open) gets no note and no second log line (AC16,
    AC63). free_name() gives a name that no entry has, so the new note never goes over a file that
    the bridge did not make or through a link (AC61)."""
    folder = folder_of(it.get("course"))
    if folder is None:
        return
    try:
        fd = dirs.get((folder,), make=True)
        name = free_name(fd, file_name(it.get("title"), it["id"]))
    except (OSError, ValueError) as e:
        log.warning("zennotes: skipped course folder %s: %s", show((folder,)), type(e).__name__)
        return
    set_, remove = item_keys(it, marker)
    try:
        text = update("", set=set_, remove=remove)
    except ValueError as e:
        log.warning("zennotes: skipped the note of item %d: %s", it["id"], type(e).__name__)
        return
    path = (folder, name)
    if not _write(dirs, path, text, result, new=True):
        return
    for mid in [m for m in records if item_of(m) is it]:
        del records[mid]
    mid = str(it["id"])
    old = records.get(mid)
    if isinstance(old, dict) and old.get("gone"):
        # The record of a deleted item with the same id keeps its old note (_gone()).
        key, count = f"{mid}-gone", 2
        while key in records:
            key, count = f"{mid}-gone-{count}", count + 1
        records[key] = records.pop(mid)
    record = {}
    _remember(record, it, path, text, set_["title"])
    records[mid] = record
