"""MACTrack acceptance checks. Run: .venv/bin/python test_server.py

Plain `assert` functions named test_*; the runner below calls each one,
prints `FAIL <name>: <exception>` per failure and exits 1 if any fail.
"""
import atexit
import errno
import io
import json
import os
import re
from datetime import datetime, timedelta
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# AC60: for the full run, the default cookie store is an absent file, and the state directory is in a
# temporary directory. Thus no test reads the real qutebrowser store or the real state directory by
# accident. A test that needs other values sets them with env(), which puts these values back.
TEST_HOME = Path(tempfile.mkdtemp(prefix="mactrack-test-"))
os.environ["MACTRACK_COOKIES"] = str(TEST_HOME / "absent" / "Cookies")
os.environ["XDG_STATE_HOME"] = str(TEST_HOME / "state")
atexit.register(shutil.rmtree, TEST_HOME, ignore_errors=True)

# MCT-003 harness: for the full run, no vault is set, and the zn configuration is in the temporary
# directory. Thus no test reads or writes the real vault or the real zn configuration by accident.
# A test that needs a vault uses vault_env(). Running copies these values into its process.
for _name in ("MACTRACK_VAULT", "MACTRACK_VAULT_FOLDER", "MACTRACK_VAULT_READBACK"):
    os.environ.pop(_name, None)
os.environ["ZENNOTES_CONFIG_DIR"] = str(TEST_HOME / "zn-config")


class Running:
    """Run a copy of server.py and sources/ as `python server.py` in a temp dir,
    so token.txt and the DB land there and never in the repo. The process gets an absent
    cookie store and a temporary state directory (AC60), so a sync in it sends no request."""

    def __init__(self, token=None):
        import server  # noqa: F401  (fails with ModuleNotFoundError until server.py exists)

        self.dir = Path(tempfile.mkdtemp())
        shutil.copy(server.__file__, self.dir / "server.py")
        shutil.copytree(ROOT / "sources", self.dir / "sources", ignore=shutil.ignore_patterns("__pycache__"))
        if token is not None:
            (self.dir / "token.txt").write_text(token)
        self.env = {**os.environ, "MACTRACK_COOKIES": str(self.dir / "absent" / "Cookies"),
                    "XDG_STATE_HOME": str(self.dir / "state")}

    def __enter__(self):
        import socket

        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", 8000)) == 0:
                shutil.rmtree(self.dir, ignore_errors=True)
                raise AssertionError("port 8000 already in use (another server.py running?) - stop it and rerun")
        self.proc = subprocess.Popen(
            [sys.executable, "server.py"], cwd=self.dir, env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        deadline = time.time() + 10
        while True:
            if self.proc.poll() is not None:
                shutil.rmtree(self.dir, ignore_errors=True)
                raise AssertionError(f"server.py exited {self.proc.returncode}: {self.proc.stderr.read().decode()}")
            try:
                urllib.request.urlopen("http://127.0.0.1:8000/api/status", timeout=1).close()
                return self
            except Exception:
                if time.time() > deadline:
                    self.__exit__()
                    raise AssertionError("server.py did not answer on 127.0.0.1:8000 within 10s")
                time.sleep(0.1)

    def __exit__(self, *exc):
        self.proc.terminate()
        self.proc.wait(5)
        shutil.rmtree(self.dir, ignore_errors=True)


class InProcess:
    """Run server.make_server() in a thread on a free port with a temp DB and token.
    Use for route tests: `with InProcess() as s: s.url, s.token, s.db`.
    token_text, if given, is written to token.txt before the server starts; frontend, if given,
    replaces the default frontend origin. session.json and sync.lock are in the temporary directory;
    with state_paths=True, make_server() gives them (the state directory). sync, if given, replaces
    srv.sync; the default fake sync does nothing. The server has no timer until a test starts it."""

    def __init__(self, token_text=None, frontend=None, sync=None, state_paths=False):
        self.token_text, self.frontend, self.sync, self.state_paths = token_text, frontend, sync, state_paths

    def __enter__(self):
        import server

        self.dir = Path(tempfile.mkdtemp())
        self.db = self.dir / "test.db"
        if self.token_text is not None:
            (self.dir / "token.txt").write_text(self.token_text)
        extra = {"frontend": self.frontend} if self.frontend else {}
        if not self.state_paths:
            extra.update(session=self.dir / "session.json", lock=self.dir / "sync.lock")
        self.srv = server.make_server(("127.0.0.1", 0), self.db, self.dir / "token.txt", **extra)
        self.srv.sync = self.sync or (lambda: None)
        self.token = self.srv.token
        self.port = self.srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)


def status_of(method, url, headers=None, data=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data, headers or {}, method=method)) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


# AC1 — bound to 127.0.0.1:8000 only
def test_bind_localhost():
    import server

    assert server.ADDR == ("127.0.0.1", 8000), server.ADDR
    with Running() as s:
        if shutil.which("sockstat"):  # FreeBSD: USER COMMAND PID FD PROTO LOCAL FOREIGN
            out = subprocess.run(["sockstat", "-46", "-l", "-P", "tcp"], capture_output=True, text=True).stdout
            listens = [f[5] for f in map(str.split, out.splitlines()[1:]) if len(f) > 5 and f[2] == str(s.proc.pid)]
        else:  # macOS and Linux
            out = subprocess.run(
                ["lsof", "-nP", "-a", "-p", str(s.proc.pid), "-iTCP", "-sTCP:LISTEN"],
                capture_output=True, text=True,
            ).stdout
            listens = [line.split()[8] for line in out.splitlines()[1:]]
        assert listens == ["127.0.0.1:8000"], listens


# AC13 — .gitignore ignores *.db and token.txt
def test_gitignore():
    lines = (ROOT / ".gitignore").read_text().splitlines()
    assert "*.db" in lines and "token.txt" in lines, lines
    for name in ("tracker.db", "token.txt"):  # git allows -q with one path only
        r = subprocess.run(["git", "check-ignore", "-q", name], cwd=ROOT)
        assert r.returncode == 0, f"git does not ignore {name}"


# AC33 — no token.txt: server writes a random one
def test_token_created():
    tokens = []
    for _ in range(2):
        with Running() as s:
            t = (s.dir / "token.txt").read_text().strip()
            assert len(t) >= 16, f"token too short: {t!r}"
            tokens.append(t)
    assert tokens[0] != tokens[1], "token is not random"


# AC34 — existing token.txt is left unchanged
def test_token_kept():
    with Running(token="keep-me-0123456789abcdef\n") as s:
        assert (s.dir / "token.txt").read_text() == "keep-me-0123456789abcdef\n"


# Plan Step 1 — Host allowlist (DNS-rebinding guard)
def test_host_allowlist():
    with InProcess() as s:
        assert status_of("GET", s.url + "/api/status") == 200
        assert status_of("GET", s.url + "/api/status", {"Host": f"localhost:{s.port}"}) == 200
        assert status_of("GET", s.url + "/api/status", {"Host": f"evil.example:{s.port}"}) == 403
        assert status_of("POST", s.url + "/", {"Host": "evil.example"}, b"{}") == 403


# Plan Step 1 — request-body size cap
def test_body_cap():
    import http.client

    import server

    with InProcess() as s:
        c = http.client.HTTPConnection("127.0.0.1", s.port, timeout=5)
        c.putrequest("POST", "/api/ingest")
        c.putheader("Content-Length", str(server.MAX_BODY + 1))
        c.endheaders()  # body never sent: the server must refuse on the header alone
        assert c.getresponse().status == 413


# AC62 — course identifiers normalize to `SUBJECT NNNN`
def test_course_key():
    import server

    cases = {
        "PHYSICS_1C03_schmim10_2269": "PHYSICS 1C03",  # Avenue Code
        "MATH 1ZA3 - Fall 2026": "MATH 1ZA3",  # Crowdmark name: first two words
        "Math 1B03 F26": "MATH 1B03",  # childsmath
        "Math 1A03/1ZA3": "MATH 1A03",  # joint label: first code
    }
    got = {s: server.course_key(s) for s in cases}
    assert got == cases, got


# AC36 — title normalize: lowercase, course code removed, punctuation stripped (to a space), whitespace collapsed
def test_norm_title():
    import server

    a = server.norm_title("MATH 1ZA3: Assignment  #2", "MATH 1ZA3")
    b = server.norm_title("assignment 2", "MATH 1ZA3")
    assert a == b == "assignment 2", (a, b)
    # Session default: punctuation becomes a space (not deleted)
    c = server.norm_title("Lab-2", "MATH 1ZA3")
    d = server.norm_title("Lab 2", "MATH 1ZA3")
    assert c == d == "lab 2", (c, d)


# AC11 — kind is the first keyword in order exam, midterm, test, quiz, lab, assignment, homework
def test_kind_first_keyword():
    import server

    cases = {
        "Lab Quiz 3": "quiz",
        "Midterm Exam": "exam",
        "Midterm 1": "midterm",
        "Term Test 1": "test",
        "Lab 4": "lab",
        "Assignment #2": "assignment",
        "Homework 5": "homework",
    }
    got = {t: server.kind(t) for t in cases}
    assert got == cases, got


# AC39 — no keyword gives `other`
def test_kind_other():
    import server

    assert server.kind("Reading Response") == "other", server.kind("Reading Response")


# AC46 — outline category names map to kinds; plurals count
def test_kind_category_names():
    import server

    got = (server.kind("Assignments"), server.kind("Weekly Quizzes"))
    assert got == ("assignment", "quiz"), got


# AC80 — keywords match only at the start of a word
def test_kind_word_start():
    import server

    got = (server.kind("Prelab 2"), server.kind("latest results"))
    assert got == ("other", "other"), got


# ---- Step 3: ingest, status, raw items ----------------------------------------

FIELDS = ("course", "source", "source_id", "title", "kind", "due", "weight", "done", "mark", "out_of", "url")


def call(s, method, path, body=None, token=True):
    """JSON request to the in-process server. token=True sends the right X-Token, a str sends that, None sends none."""
    headers = {"Content-Type": "application/json"}
    if token is True:
        headers["X-Token"] = s.token
    elif token is not None:
        headers["X-Token"] = token
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(s.url + path, data, headers, method=method)) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, None


def ingest(s, source, items, status="ok", token=True, **extra):
    code, _ = call(s, "POST", "/api/ingest", {"source": source, "items": items, "status": status, **extra}, token)
    return code


def ingest_ok(s, source, items, status="ok", **extra):
    code = ingest(s, source, items, status, **extra)
    assert 200 <= code < 300, f"POST /api/ingest -> {code}"


def get_items(s):
    code, body = call(s, "GET", "/api/items")
    assert code == 200, f"GET /api/items -> {code}"
    return body["items"]


def get_status(s):
    code, body = call(s, "GET", "/api/status")
    assert code == 200, f"GET /api/status -> {code}"
    return body if isinstance(body, dict) else {row["source"]: row for row in body}


def db_dump(s):
    with sqlite3.connect(s.db) as c:
        return list(c.iterdump())


def item(sid, **kw):
    return {"course": "MATH 1ZA3", "source_id": sid, "title": f"Assignment {sid}", "due": "2026-10-20T23:59:00Z", **kw}


def by_sid(items, source):
    return {i["source_id"]: i for i in items if i["source"] == source}


# AC4 — no X-Token: 401 and nothing stored or changed
def test_ingest_no_token():
    with InProcess() as s:
        before = db_dump(s)
        code = ingest(s, "avenue", [item("1")], token=None)
        assert code == 401, f"unauthorized ingest -> {code}"
        assert db_dump(s) == before, "DB changed on an unauthorized ingest"
        ingest_ok(s, "avenue", [item("1", mark=5)])
        before = db_dump(s)
        code = ingest(s, "avenue", [item("1", mark=9), item("2")], status="error", error="x", token=None)
        assert code == 401, f"unauthorized ingest -> {code}"
        assert db_dump(s) == before, "DB changed on an unauthorized ingest"


# AC4 — wrong X-Token: 401 and nothing stored or changed
def test_ingest_bad_token():
    with InProcess() as s:
        before = db_dump(s)
        code = ingest(s, "avenue", [item("1")], token="wrong")
        assert code == 401, f"unauthorized ingest -> {code}"
        assert db_dump(s) == before, "DB changed on an unauthorized ingest"
        ingest_ok(s, "avenue", [item("1", mark=5)])
        before = db_dump(s)
        code = ingest(s, "avenue", [item("1", mark=9), item("2")], status="error", error="x", token="wrong")
        assert code == 401, f"unauthorized ingest -> {code}"
        assert db_dump(s) == before, "DB changed on an unauthorized ingest"


# AC5 + AC3 — correct token: item stored with every field, status recorded
def test_ingest_stores():
    with InProcess() as s:
        sent = item("42", title="Assignment 2", weight=5, done=True, mark=8, out_of=10, url="https://x/a2")
        ingest_ok(s, "avenue", [sent])
        items = get_items(s)
        assert len(items) == 1, items
        got = items[0]
        missing = [f for f in FIELDS if f not in got]
        assert not missing, f"fields missing from /api/items: {missing}"
        assert (got["source"], got["source_id"], got["title"], got["course"]) == ("avenue", "42", "Assignment 2", "MATH 1ZA3"), got
        assert (got["due"], got["weight"], bool(got["done"]), got["mark"], got["out_of"], got["url"]) == (
            "2026-10-20T23:59:00Z", 5, True, 8, 10, "https://x/a2"), got
        assert get_status(s)["avenue"]["status"] == "ok"


# AC6 — same (source, source_id) updates in place
def test_upsert_in_place():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("7", title="Assignment 7")])
        first = get_items(s)
        ingest_ok(s, "avenue", [item("7", title="Assignment 7 (revised)", mark=3)])
        items = get_items(s)
        assert len(items) == 1, items
        assert items[0]["title"] == "Assignment 7 (revised)" and items[0]["mark"] == 3, items[0]
        if "id" in first[0]:
            assert items[0]["id"] == first[0]["id"], (first, items)


# AC63 — every source's course identifier is stored under the one AC62 key
def test_course_key_on_store():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", course="PHYSICS_1C03_x_2269")])
        ingest_ok(s, "childsmath", [item("a", course="Physics 1C03 F26")])
        courses = {i["course"] for i in get_items(s)}
        assert courses == {"PHYSICS 1C03"}, courses


# AC11 + AC39 — kind is derived when an item is stored
def test_kind_on_store():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", title="Lab Quiz 3"), item("2", title="Reading Response")])
        kinds = {i["source_id"]: i["kind"] for i in get_items(s)}
        assert kinds == {"1": "quiz", "2": "other"}, kinds


# AC12 — per-source status, error message, last-sync time
def test_status():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        ingest_ok(s, "crowdmark", [], status="login needed")
        ingest_ok(s, "childsmath", [], status="error", error="boom: parse failed")
        st = get_status(s)
        assert {k: st[k]["status"] for k in ("avenue", "crowdmark", "childsmath")} == {
            "avenue": "ok", "crowdmark": "login needed", "childsmath": "error"}, st
        assert st["childsmath"]["error"] == "boom: parse failed", st["childsmath"]
        for k in ("avenue", "crowdmark", "childsmath"):
            assert st[k].get("synced_at"), f"no synced_at for {k}: {st[k]}"


# AC43 — an ok ingest that omits a stored item keeps the row and flags it; other sources untouched
def test_missing_flag():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1"), item("2")])
        ingest_ok(s, "crowdmark", [item("c1")])
        ingest_ok(s, "avenue", [item("1")])
        items = get_items(s)
        av, cm = by_sid(items, "avenue"), by_sid(items, "crowdmark")
        assert set(av) == {"1", "2"}, "omitted row was deleted"
        assert av["2"]["missing"] and not av["1"]["missing"], av
        assert not cm["c1"]["missing"], cm


# AC49 — login needed / error ingests neither set nor clear flags
def test_missing_untouched_on_error():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1"), item("2")])
        ingest_ok(s, "avenue", [item("1")], status="login needed")
        ingest_ok(s, "avenue", [], status="error", error="x")
        av = by_sid(get_items(s), "avenue")
        assert not av["1"]["missing"] and not av["2"]["missing"], av
        ingest_ok(s, "avenue", [item("1")])  # now 2 is flagged
        ingest_ok(s, "avenue", [item("2")], status="error", error="x")
        ingest_ok(s, "avenue", [], status="login needed")
        av = by_sid(get_items(s), "avenue")
        assert av["2"]["missing"] and not av["1"]["missing"], av


# AC50 — reappearing item has its flag cleared
def test_missing_cleared():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1"), item("2")])
        ingest_ok(s, "avenue", [item("1")])
        assert by_sid(get_items(s), "avenue")["2"]["missing"]
        ingest_ok(s, "avenue", [item("1"), item("2")])
        assert not by_sid(get_items(s), "avenue")["2"]["missing"]


# AC76 (server side) — an ingest without a `mark` key leaves the stored mark alone
def test_partial_upsert_keeps_mark():
    with InProcess() as s:
        ingest_ok(s, "childsmath", [item("t1", mark=12.5, out_of=15)])
        ingest_ok(s, "childsmath", [item("t1", title="Test #1")])
        got = by_sid(get_items(s), "childsmath")["t1"]
        assert (got["mark"], got["out_of"], got["title"]) == (12.5, 15, "Test #1"), got



# Plan Step 3 — a malformed ingest body is a 400 and writes nothing
def test_ingest_bad_body():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        before = db_dump(s)
        for body in ([], {"source": "avenue", "items": [], "status": "weird"},
                     {"source": "avenue", "items": [{"title": "no id"}], "status": "ok"},
                     {"source": "avenue", "items": [item("1", mark={"x": 1})], "status": "ok"}):
            code, _ = call(s, "POST", "/api/ingest", body)
            assert code == 400, (body, code)
        req = urllib.request.Request(s.url + "/api/ingest", b"{not json", {"X-Token": s.token}, method="POST")
        assert status_of("POST", req.full_url, dict(req.headers), req.data) == 400
        assert db_dump(s) == before, "DB changed on a malformed ingest"


# ---- Step 4: overrides and cross-source dedup ---------------------------------

def override(s, item_id, fields, ctype="application/json"):
    """What the page does: no X-Token, JSON body of edited fields."""
    req = urllib.request.Request(s.url + f"/api/items/{item_id}", json.dumps(fields).encode(),
                                 {"Content-Type": ctype}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def override_ok(s, item_id, fields):
    code = override(s, item_id, fields)
    assert 200 <= code < 300, f"POST /api/items/{item_id} -> {code}"


def overrides_of(row):
    o = row.get("overridden") or {}
    return json.loads(o) if isinstance(o, str) else o


def in_course(items, course):
    return [i for i in items if i["course"] == course]


# Same assessment as seen by two sources (AC7/AC36/AC62): titles and course ids differ in form only.
AV = {"course": "MATH_1ZA3_x_2269", "source_id": "dropbox:1", "title": "MATH 1ZA3: Assignment  #2",
      "due": "2026-10-20T23:59:00Z"}
CM = {"course": "MATH 1ZA3 Fall 2026", "source_id": "cm-77", "title": "Assignment 2",
      "due": "2026-10-21T03:59:00-04:00"}  # 8h after AV's due, other zone notation
FAR = "2026-11-30T23:59:00Z"  # > 1 day from CM's due: keeps the rows apart until re-ingested


# AC10 — override stores the values and records each in `overridden` with its edit time
def test_override_recorded():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", mark=5, out_of=10)])
        rid = get_items(s)[0]["id"]
        override_ok(s, rid, {"mark": 9, "title": "Assignment One"})
        row = get_items(s)[0]
        assert (row["mark"], row["title"]) == (9, "Assignment One"), row
        o = overrides_of(row)
        assert set(o) == {"mark", "title"}, o
        assert o["mark"]["value"] == 9 and o["title"]["value"] == "Assignment One", o
        for f in o:
            datetime.fromisoformat(o[f]["at"])  # raises if the edit time is not an ISO time


# AC9 — edited fields keep the user's value through a re-ingest; other fields take the ingest
def test_override_survives_ingest():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", mark=5, out_of=10)])
        rid = get_items(s)[0]["id"]
        override_ok(s, rid, {"mark": 9})
        ingest_ok(s, "avenue", [item("1", mark=6, out_of=12, due="2026-10-22T23:59:00Z")])
        row = get_items(s)[0]
        assert (row["mark"], row["out_of"], row["due"]) == (9, 12, "2026-10-22T23:59:00Z"), row


# Plan Step 4 — CSRF guard: a non-JSON content type is refused and stores nothing
def test_override_rejects_non_json():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", mark=5)])
        rid = get_items(s)[0]["id"]
        override_ok(s, rid, {"mark": 7})  # control: the same request as JSON is accepted
        before = db_dump(s)
        code = override(s, rid, {"mark": 9}, ctype="text/plain")
        assert 400 <= code < 500, f"text/plain override -> {code}"
        assert db_dump(s) == before, "DB changed on a non-JSON override"


# Plan Step 4 — only title/kind/due/weight/done/mark/out_of can be overridden
def test_override_whitelist():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        rid = get_items(s)[0]["id"]
        override_ok(s, rid, {"mark": 9})  # control: a whitelisted field is accepted
        override(s, rid, {"source": "evil", "source_id": "x", "course": "EVIL 0000"})
        row = get_items(s)[0]
        assert (row["source"], row["source_id"], row["course"], row["mark"]) == ("avenue", "1", "MATH 1ZA3", 9), row
        assert set(overrides_of(row)) == {"mark"}, overrides_of(row)


# AC7 — Avenue + Crowdmark, same course and normalized title, dues <= 1 day apart: one row
def test_dedup_merges():
    with InProcess() as s:
        ingest_ok(s, "avenue", [AV])
        ingest_ok(s, "crowdmark", [CM])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1, rows


# AC8 — same course and normalized title, dues > 1 day apart: two rows
def test_dedup_far_dates():
    with InProcess() as s:
        ingest_ok(s, "avenue", [AV, dict(AV, source_id="dropbox:2", course="CHEM_1A03_x_2269", title="Assignment 2")])
        ingest_ok(s, "crowdmark", [dict(CM, due="2026-10-25T23:59:00Z"), dict(CM, source_id="cm-88", course="CHEM 1A03 F26")])
        items = get_items(s)
        assert len(in_course(items, "CHEM 1A03")) == 1, "control pair (dues 8h apart) did not merge"
        rows = in_course(items, "MATH 1ZA3")
        assert len(rows) == 2, rows


# AC37 — merge keeps the Avenue row and fills its empty fields from Crowdmark
def test_merge_fills_empty():
    with InProcess() as s:
        ingest_ok(s, "avenue", [dict(AV, done=True)])
        av_id = get_items(s)[0]["id"]
        ingest_ok(s, "crowdmark", [dict(CM, mark=8, out_of=10, url="https://app.crowdmark.com/x", done=False)])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1, rows
        r = rows[0]
        assert (r["id"], r["source"], r["source_id"], r["title"], r["due"]) == (
            av_id, "avenue", "dropbox:1", AV["title"], AV["due"]), r
        assert (r["mark"], r["out_of"], r["url"]) == (8, 10, "https://app.crowdmark.com/x"), r
        assert bool(r["done"]) is True, r


# Fix — mark and out_of are filled as a pair: an unmarked Avenue gradebook row (out of 20) merged
# with a marked childsmath row (13/13) shows 13/13, not 13/20 (MATH 1B03 Assignment 1)
def test_merge_mark_out_of_pair():
    with InProcess() as s:
        ingest_ok(s, "avenue", [{"course": "MATH_1B03_x_2269", "source_id": "grade:1", "title": "Assignment 1", "out_of": 20}])
        ingest_ok(s, "childsmath", [{"course": "Math 1B03 F26", "source_id": "Math 1B03 F26:Assignment #1",
                                     "title": "Assignment #1", "mark": 13, "out_of": 13}])
        rows = in_course(get_items(s), "MATH 1B03")
        assert len(rows) == 1, rows
        assert (rows[0]["source"], rows[0]["mark"], rows[0]["out_of"]) == ("avenue", 13, 13), rows[0]


def two_overridden_rows(s, av_fields, cm_fields):
    """Ingest AV far from CM so both rows are visible, override each, then re-ingest AV so they merge."""
    ingest_ok(s, "avenue", [dict(AV, due=FAR)])
    ingest_ok(s, "crowdmark", [CM])
    items = get_items(s)
    override_ok(s, by_sid(items, "avenue")["dropbox:1"]["id"], av_fields)
    time.sleep(1.1)  # distinct edit times even at one-second resolution
    override_ok(s, by_sid(items, "crowdmark")["cm-77"]["id"], cm_fields)
    ingest_ok(s, "avenue", [AV])
    rows = in_course(get_items(s), "MATH 1ZA3")
    assert len(rows) == 1, rows
    return rows[0]


# AC38 — overrides on different fields from both rows are all kept
def test_merge_overrides_union():
    with InProcess() as s:
        r = two_overridden_rows(s, {"mark": 7}, {"weight": 15})
        assert r["source"] == "avenue", r
        assert (r["mark"], r["weight"]) == (7, 15), r
        assert set(overrides_of(r)) >= {"mark", "weight"}, overrides_of(r)


# AC48 — both rows override the same field: the later edit wins (here the Crowdmark one)
def test_merge_override_later_wins():
    with InProcess() as s:
        r = two_overridden_rows(s, {"mark": 1}, {"mark": 2})
        assert r["source"] == "avenue", r
        assert r["mark"] == 2, r
        assert overrides_of(r)["mark"]["value"] == 2, overrides_of(r)


# MCT-003 AC12 data part — each merged item gives `ids`, the sorted ids of all rows in its group.
# When a higher-priority Avenue row joins later, the visible `id` changes, but `ids` keeps the old id.
def test_merged_items_ids():
    with InProcess() as s:
        ingest_ok(s, "crowdmark", [CM, dict(CM, source_id="cm-88", course="CHEM 1A03 F26")])
        items = get_items(s)
        first = in_course(items, "MATH 1ZA3")
        assert len(first) == 1, first
        cm_id = first[0]["id"]
        assert first[0]["ids"] == [cm_id], first[0]
        other = in_course(items, "CHEM 1A03")[0]
        assert other["ids"] == [other["id"]], other
        ingest_ok(s, "avenue", [AV])
        items = get_items(s)
        rows = in_course(items, "MATH 1ZA3")
        assert len(rows) == 1, rows
        r = rows[0]
        av_id = by_sid(items, "avenue")["dropbox:1"]["id"]
        assert (r["source"], r["id"]) == ("avenue", av_id) and av_id != cm_id, r
        assert r["ids"] == sorted([cm_id, av_id]), r
        assert in_course(items, "CHEM 1A03")[0]["ids"] == [other["id"]], items



# Plan Step 4 — CSRF guard: a CORS preflight is never granted
def test_no_cors_preflight():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        rid = get_items(s)[0]["id"]
        req = urllib.request.Request(s.url + f"/api/items/{rid}", method="OPTIONS", headers={
            "Origin": "https://evil.example", "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type"})
        try:
            with urllib.request.urlopen(req) as r:
                code, headers = r.status, r.headers
        except urllib.error.HTTPError as e:
            code, headers = e.code, e.headers
        assert code >= 400, f"OPTIONS -> {code}"
        allow = [h for h in headers if h.lower().startswith("access-control-")]
        assert not allow, allow
        assert override(s, 999, {"mark": 1}) == 404


def raw_request(s, method, path, headers, data=None):
    req = urllib.request.Request(s.url + path, data, headers, method=method)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.headers


def acao_headers(headers):
    return [h for h in headers if h.lower().startswith("access-control-")]


EXT_ORIGIN = "moz-extension://abc"
PREFLIGHT = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type,x-token"}


# Zen run fix — the extension's CORS preflight on the token routes is granted, to its exact origin only
def test_extension_preflight():
    with InProcess() as s:
        for path in ("/api/ingest", "/api/outline?course=X"):
            code, h = raw_request(s, "OPTIONS", path, {"Origin": EXT_ORIGIN, **PREFLIGHT})
            assert code == 204, (path, code)
            assert h["Access-Control-Allow-Origin"] == EXT_ORIGIN, (path, dict(h))
            assert h["Access-Control-Allow-Methods"] == "POST", dict(h)
            assert h["Access-Control-Allow-Headers"] == "Content-Type, X-Token", dict(h)
            assert h["Access-Control-Max-Age"] == "600", dict(h)
            assert h["Vary"] == "Origin", dict(h)
            for origin in ({"Origin": "https://evil.example"}, {}):
                code, h = raw_request(s, "OPTIONS", path, {**origin, **PREFLIGHT})
                assert code >= 400 and not acao_headers(h), (path, origin, code, dict(h))
        ingest_ok(s, "avenue", [item("1")])
        rid = get_items(s)[0]["id"]
        for path in (f"/api/items/{rid}", "/api/items", "/api/status", "/"):
            code, h = raw_request(s, "OPTIONS", path, {"Origin": EXT_ORIGIN, **PREFLIGHT})
            assert code >= 400 and not acao_headers(h), (path, code, dict(h))
        code, h = raw_request(s, "OPTIONS", "/api/ingest", {"Origin": EXT_ORIGIN, "Host": "evil.example", **PREFLIGHT})
        assert code == 403 and not acao_headers(h), (code, dict(h))


# Zen run fix — token-route POST responses carry ACAO for the extension origin; other routes never do
FRONTEND = "http://127.0.0.1:8001"
PAGE_PREFLIGHT = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}


# Split — the backend serves no page: GET / and the old asset path are 404
def test_no_page_served():
    with InProcess() as s:
        for path in ("/", "/index.html", "/assets/fonts/michroma-400.woff2"):
            code, h = raw_request(s, "GET", path, {})
            assert code == 404, (path, code)


# Split — the configured frontend origin (and only it) gets CORS on the page routes, never on token routes
def test_frontend_cors():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        rid = get_items(s)[0]["id"]
        for path in ("/api/items", f"/api/items/{rid}", f"/api/items/{rid}/delete"):
            code, h = raw_request(s, "OPTIONS", path, {"Origin": FRONTEND, **PAGE_PREFLIGHT})
            assert code == 204 and h["Access-Control-Allow-Origin"] == FRONTEND, (path, code, dict(h))
            assert h["Access-Control-Allow-Methods"] == "GET, POST", dict(h)
            assert h["Access-Control-Allow-Headers"] == "Content-Type", dict(h)  # never X-Token
            assert h["Vary"] == "Origin", dict(h)
            for origin in ("http://127.0.0.1:8002", "http://localhost:8001", "null", "https://evil.example"):
                code, h = raw_request(s, "OPTIONS", path, {"Origin": origin, **PAGE_PREFLIGHT})
                assert code >= 400 and not acao_headers(h), (path, origin, code, dict(h))
        for path in ("/api/items", "/api/status"):
            code, h = raw_request(s, "GET", path, {"Origin": FRONTEND})
            assert code == 200 and h["Access-Control-Allow-Origin"] == FRONTEND, (path, dict(h))
            code, h = raw_request(s, "GET", path, {"Origin": "https://evil.example"})
            assert code == 200 and not acao_headers(h), (path, dict(h))
        code, h = raw_request(s, "POST", f"/api/items/{rid}", {"Origin": FRONTEND, "Content-Type": "application/json"},
                              json.dumps({"done": True}).encode())
        assert code == 200 and h["Access-Control-Allow-Origin"] == FRONTEND, (code, dict(h))
        for path in ("/api/ingest", "/api/outline?course=X"):
            code, h = raw_request(s, "OPTIONS", path, {"Origin": FRONTEND, **PREFLIGHT})
            assert code >= 400 and not acao_headers(h), (path, code, dict(h))
        code, h = raw_request(s, "OPTIONS", "/api/items", {"Origin": FRONTEND, "Host": "evil.example", **PAGE_PREFLIGHT})
        assert code == 403 and not acao_headers(h), (code, dict(h))


# Split — the frontend origin is configurable (make_server(frontend=...), MACTRACK_FRONTEND for server.py)
def test_frontend_origin_configurable():
    import server

    assert server.FRONTEND == FRONTEND
    assert 'os.environ.get("MACTRACK_FRONTEND", FRONTEND)' in Path(server.__file__).read_text()
    with InProcess(frontend="http://127.0.0.1:9000") as s:
        code, h = raw_request(s, "GET", "/api/items", {"Origin": "http://127.0.0.1:9000"})
        assert h["Access-Control-Allow-Origin"] == "http://127.0.0.1:9000", dict(h)
        code, h = raw_request(s, "GET", "/api/items", {"Origin": FRONTEND})
        assert not acao_headers(h), dict(h)


def test_extension_post_acao():
    with InProcess() as s:
        body = json.dumps({"source": "avenue", "items": [item("1")], "status": "ok"}).encode()
        hdr = {"Origin": EXT_ORIGIN, "Content-Type": "application/json", "X-Token": s.token}
        code, h = raw_request(s, "POST", "/api/ingest", hdr, body)
        assert code == 200 and h["Access-Control-Allow-Origin"] == EXT_ORIGIN and h["Vary"] == "Origin", (code, dict(h))
        code, h = raw_request(s, "POST", "/api/ingest", {**hdr, "X-Token": "wrong"}, body)
        assert code == 401, code  # token check unchanged
        code, h = raw_request(s, "POST", "/api/ingest", {**hdr, "Origin": "https://evil.example"}, body)
        assert code == 200 and not acao_headers(h), dict(h)
        rid = get_items(s)[0]["id"]
        code, h = raw_request(s, "POST", f"/api/items/{rid}", {"Origin": EXT_ORIGIN, "Content-Type": "application/json"},
                              json.dumps({"mark": 1}).encode())
        assert code == 200 and not acao_headers(h), dict(h)
        for path in ("/api/items", "/api/status"):
            code, h = raw_request(s, "GET", path, {"Origin": EXT_ORIGIN})
            assert code == 200 and not acao_headers(h), (path, dict(h))


# ---- Step 5: outlines -----------------------------------------------------------

OUTLINE_TEXT = """MATH 1ZA3 Course Outline
Instructor office hours: Monday 2pm
Assignments ...................... 20%
Midterm Test ...... 30%
Final Exam ......... 50%
"""


def tiny_pdf(lines):
    """A one-page PDF whose text layer is `lines`, built by hand (no fixture files)."""
    ops = "BT /F1 11 Tf 72 720 Td 14 TL " + " ".join(
        "(" + ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") '" for ln in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


def post_outline(s, course, body, ctype, token=True):
    headers = {"Content-Type": ctype}
    if token:
        headers["X-Token"] = s.token
    path = "/api/outline" + ("?course=" + urllib.parse.quote(course) if ctype != "application/json" else "")
    data = body if isinstance(body, bytes) else json.dumps({"course": course, "categories": body}).encode()
    return status_of("POST", s.url + path, headers, data)


def post_outline_ok(s, course, body, ctype="application/json"):
    code = post_outline(s, course, body, ctype)
    assert 200 <= code < 300, f"POST /api/outline -> {code}"


def course_weights(s, code):
    with sqlite3.connect(s.db) as c:
        row = c.execute("SELECT weights FROM courses WHERE code = ?", (code,)).fetchone()
    assert row and row[0], f"no weights stored for {code}"
    return json.loads(row[0])


def cats(*rows):
    return [{"name": n, "weights": list(w)} for n, *w in rows]


class no_pypdf:
    """server.pypdf raises if touched (AC64)."""

    def __enter__(self):
        import server

        class Boom:
            def __getattr__(self, name):
                raise AssertionError(f"pypdf.{name} called on the JSON outline path")

        self.server, self.old = server, server.__dict__.get("pypdf")
        server.pypdf = Boom()

    def __exit__(self, *exc):
        if self.old is None:
            del self.server.pypdf
        else:
            self.server.pypdf = self.old


# AC14 — `<Name> ... NN%` lines give category -> NN; other lines are ignored
def test_outline_regex():
    import server

    got = server.parse_outline_text(OUTLINE_TEXT)
    assert got == {"Assignments": 20, "Midterm Test": 30, "Final Exam": 50}, got
    # Session default: the separator is any run of dots, spaces or tabs
    got = server.parse_outline_text("Final Exam 50%\nLabs\t15%\nQuizzes . . 10%")
    assert got == {"Final Exam": 50, "Labs": 15, "Quizzes": 10}, got


# AC57 (parse side) — a range takes its upper bound and is flagged approximate
def test_pct_range():
    import server

    assert server.parse_pct("40-55%") == (55, True), server.parse_pct("40-55%")
    assert server.parse_pct("20%") == (20, False), server.parse_pct("20%")


# AC58 — footnote markers are stripped before parsing
def test_pct_footnote():
    import server

    assert server.parse_pct("0-5%**") == server.parse_pct("0-5%") == (5, True), server.parse_pct("0-5%**")
    assert server.parse_pct("10%*") == (10, False), server.parse_pct("10%*")
    assert server.parse_pct("1.5 %") == (1.5, False), server.parse_pct("1.5 %")  # live bug: space before %


# AC15 — a PDF outline is read with pypdf and its weights stored on the course
def test_outline_pdf():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", tiny_pdf(OUTLINE_TEXT.splitlines()), "application/pdf")
        w = course_weights(s, "MATH 1ZA3")
        assert w["schemes"] == [{"Assignments": 20, "Midterm Test": 30, "Final Exam": 50}], w


# Plan Step 5 — unreadable PDF bytes are a 400 and store nothing
def test_outline_bad_pdf():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "100%")))  # control: route exists
        before = db_dump(s)
        code = post_outline(s, "MATH 1ZA3", b"%PDF-1.4 not really a pdf", "application/pdf")
        assert code == 400, f"bad PDF -> {code}"
        assert db_dump(s) == before, "DB changed on a bad PDF"


DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def tiny_docx(document_xml=None):
    """Minimal .docx: a weight paragraph and a two-row weight table (cells `Name` | `NN%`)."""
    import zipfile

    def p(text):
        return f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>"

    def row(*cells):
        return "<w:tr>" + "".join(f"<w:tc>{p(c)}</w:tc>" for c in cells) + "</w:tr>"

    if document_xml is None:
        document_xml = (f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>'
                        + p("Course Outline") + p("Assignments ...... 20%")
                        + "<w:tbl>" + row("Midterm Test", "30%") + row("Final Exam", "50%") + "</w:tbl>"
                        + "</w:body></w:document>")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="xml" ContentType="application/xml"/></Types>')
        z.writestr("word/document.xml", document_xml)
    return buf.getvalue()


# AC14/AC15 (DOCX, live bug COMPSCI 1MD3) — a .docx outline's paragraphs and table rows give weights (stdlib only)
def test_outline_docx():
    with InProcess() as s:
        post_outline_ok(s, "COMPSCI 1MD3", tiny_docx(), DOCX)
        w = course_weights(s, "COMPSCI 1MD3")
        assert w["schemes"] == [{"Assignments": 20, "Midterm Test": 30, "Final Exam": 50}], w


# DOCX guard — garbage, a zip without word/document.xml, or an oversized document.xml is a 400 that stores nothing
def test_outline_bad_docx():
    import zipfile

    with InProcess() as s:
        post_outline_ok(s, "COMPSCI 1MD3", cats(("Assignments", "100%")))  # control: route exists
        before = db_dump(s)
        assert post_outline(s, "COMPSCI 1MD3", b"PK\x03\x04 not really a docx", DOCX) == 400, "garbage DOCX accepted"
        empty = io.BytesIO()
        with zipfile.ZipFile(empty, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
        assert post_outline(s, "COMPSCI 1MD3", empty.getvalue(), DOCX) == 400, "DOCX without word/document.xml accepted"
        big = (f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>Final Exam 50%</w:t></w:r></w:p>'
               + " " * (11 * 1024 * 1024) + "</w:body></w:document>")
        data = tiny_docx(big)
        assert len(data) < 1024 * 1024, "fixture should be small on the wire"
        assert post_outline(s, "COMPSCI 1MD3", data, DOCX) == 400, "oversized word/document.xml accepted"
        no_weights = tiny_docx(f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>')
        assert post_outline(s, "COMPSCI 1MD3", no_weights, DOCX) == 400, "DOCX with no weight lines accepted"
        assert db_dump(s) == before, "DB changed on a bad DOCX"


# DOCX (extension side) — a File topic's outline is sent as PDF or DOCX by its type; anything else is skipped
def test_outline_file_types():
    body = js_function(ext("background.js"), "outline")
    assert DOCX in body, "outline() never sends the DOCX content type"
    assert "application/pdf" in body, "outline() no longer sends PDFs"
    assert "outline is not a PDF or DOCX" in body, "an unknown outline file type is not skipped with a warning"

# Plan Step 5 (Ambiguity 5) — the outline route needs X-Token
def test_outline_needs_token():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "100%")))  # control: with token it works
        before = db_dump(s)
        code = post_outline(s, "MATH 1ZA3", cats(("Assignments", "50%")), "application/json", token=False)
        assert code == 401, f"outline without token -> {code}"
        assert db_dump(s) == before, "DB changed on an unauthorized outline"


# AC64 + AC54 (server side) — JSON {course, categories} stored without pypdf, under the AC62 course key
# Review — a "Total 100%" line or row is not a category (PDF/DOCX text and Simple Syllabus JSON)
def test_outline_total_skipped():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", tiny_pdf((OUTLINE_TEXT + "Total ........ 100%\n").splitlines()), "application/pdf")
        assert course_weights(s, "MATH 1ZA3")["schemes"] == [{"Assignments": 20, "Midterm Test": 30, "Final Exam": 50}]
        post_outline_ok(s, "COMPSCI 1MD3", cats(("Labs", "40%"), ("Exam", "60%"), ("Total:", "100%")))
        assert course_weights(s, "COMPSCI 1MD3")["schemes"] == [{"Labs": 40, "Exam": 60}]
    import server
    assert server.outline_categories("Labs\t40%\nTotal\t100%")[-1]["name"] == "Total"  # the row is read; storage skips it
    with InProcess() as s:
        post_outline_ok(s, "COMPSCI 1MD3", tiny_docx(), DOCX)  # control
        doc = (f'<w:document xmlns:w="{W}"><w:body><w:tbl>'
               + "".join(f"<w:tr><w:tc><w:p><w:r><w:t>{a}</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>{b}</w:t></w:r></w:p></w:tc></w:tr>"
                         for a, b in (("Labs", "40%"), ("Exam", "60%"), ("Total", "100%")))
               + "</w:tbl></w:body></w:document>")
        post_outline_ok(s, "COMPSCI 1MD3", tiny_docx(doc), DOCX)
        assert course_weights(s, "COMPSCI 1MD3")["schemes"] == [{"Labs": 40, "Exam": 60}]


# Review AC29 — a renewal re-sync the server rejected is not reported as ok
def test_rerun_rejected_is_error():
    body = js_function(ext("background.js"), "rerun")
    assert re.search(r"ingest\(", body), "rerun() does not post through ingest()"
    assert re.search(r"\?\s*body\.status\s*:\s*'error'|if\s*\(\s*!\s*(?:await\s+)?\w+\s*\)\s*status\s*=\s*'error'", body), \
        "rerun() reports the posted status even when the server rejected it"


def test_outline_json():
    with InProcess() as s, no_pypdf():
        post_outline_ok(s, "MATH_1ZA3_x_2269", cats(("Assignments", "20%"), ("Final Exam", "80%")))
        w = course_weights(s, "MATH 1ZA3")
        assert w["schemes"] == [{"Assignments": 20, "Final Exam": 80}], w
        assert not w.get("approximate"), w


# AC55 — `Term Test 1 | 10% | 15%` gives 10 in scheme 1 and 15 in scheme 2
def test_outline_two_schemes():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Term Test 1", "10%", "15%"), ("Final Exam", "90%", "85%")))
        w = course_weights(s, "MATH 1ZA3")
        assert w["schemes"] == [{"Term Test 1": 10, "Final Exam": 90}, {"Term Test 1": 15, "Final Exam": 85}], w


# AC57 + AC58 (stored) — a range stores its upper bound and marks the course approximate; footnotes ignored
def test_outline_range_approximate():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Final Exam", "40-55%"), ("Bonus", "0-5%**"), ("Assignments", "40%")))
        w = course_weights(s, "MATH 1ZA3")
        assert w["schemes"] == [{"Final Exam": 55, "Bonus": 5, "Assignments": 40}], w
        assert w["approximate"] is True, w


# AC47 — a category matching no kind gets exactly one placeholder item; weights still add up
def test_placeholder_once():
    with InProcess() as s:
        outline = cats(("Assignments", "90%"), ("Participation", "10%"))
        post_outline_ok(s, "MATH 1ZA3", outline)
        post_outline_ok(s, "MATH 1ZA3", outline)
        rows = [i for i in in_course(get_items(s), "MATH 1ZA3") if i["title"] == "Participation"]
        assert len(rows) == 1, rows
        assert (rows[0]["weight"], rows[0]["due"], rows[0]["kind"]) == (10, None, "other"), rows[0]
        assert not [i for i in get_items(s) if i["title"] == "Assignments"], "placeholder made for a kind-matching category"
        assert sum(course_weights(s, "MATH 1ZA3")["schemes"][0].values()) == 100


# AC72 (server side) — ingest category_marks are stored per course, keyed by normalized name
def test_category_mark_stored():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")], category_marks=[
            {"course": "MATH_1ZA3_x_2269", "name": "Online Homework", "value": 87.5}])
        w = course_weights(s, "MATH 1ZA3")
        assert w["category_marks"] == {"online homework": 87.5}, w


# ---- Step 6: item weights and course grades -------------------------------------

def get_courses(s):
    code, body = call(s, "GET", "/api/items")
    assert code == 200, f"GET /api/items -> {code}"
    return body["courses"]


def near(a, b):
    return a is not None and abs(a - b) < 1e-6


# Assignments 20 / Midterm Test 30 / Final Exam 50 (the AC14 outline)
GRADED = [item("a1", title="Assignment 1", mark=8, out_of=10),
          item("a2", title="Assignment 2", mark=6, out_of=10),
          item("mt", title="Midterm", mark=15, out_of=20),
          item("fx", title="Final Exam")]


def graded_course(s):
    post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "20%"), ("Midterm Test", "30%"), ("Final Exam", "50%")))
    ingest_ok(s, "avenue", GRADED)


# AC40 — category weight W over N matching items gives W/N each
def test_item_weight_split():
    with InProcess() as s:
        graded_course(s)
        w = {sid: i["weight"] for sid, i in by_sid(get_items(s), "avenue").items()}
        assert all(near(w[k], v) for k, v in {"a1": 10, "a2": 10, "mt": 30, "fx": 50}.items()), w


# AC52 — an ingested (gradebook) Weight is ignored; the outline weight is used
def test_gradebook_weight_ignored():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "20%"), ("Final Exam", "80%")))
        ingest_ok(s, "avenue", [item("grade:1", title="Assignment 1", weight=99), item("grade:2", title="Assignment 2", weight=1)])
        w = {sid: i["weight"] for sid, i in by_sid(get_items(s), "avenue").items()}
        assert near(w["grade:1"], 10) and near(w["grade:2"], 10), w


# Plan Step 6 — a user weight override wins over the derived weight
def test_weight_override_wins():
    with InProcess() as s:
        graded_course(s)
        override_ok(s, by_sid(get_items(s), "avenue")["a1"]["id"], {"weight": 12})
        w = {sid: i["weight"] for sid, i in by_sid(get_items(s), "avenue").items()}
        assert near(w["a1"], 12) and near(w["a2"], 10), w


# AC29 — course summary: weighted mark over graded items, and % of course weight graded
def test_grade_basic():
    with InProcess() as s:
        graded_course(s)
        c = get_courses(s)["MATH 1ZA3"]
        # (10*.8 + 10*.6 + 30*.75) / 50 = 73 ; graded 50 of 100
        assert near(c["grade"], 73) and near(c["graded_pct"], 50), c
        assert c["approximate"] is False, c


# AC56 — several schemes: computed under each, the higher one shown
def test_grade_two_schemes():
    with InProcess() as s:
        two = cats(("Assignments", "20%", "40%"), ("Final Exam", "80%", "60%"))
        post_outline_ok(s, "MATH 1ZA3", two)
        post_outline_ok(s, "CHEM 1A03", two)
        ingest_ok(s, "avenue", [
            item("m-a", title="Assignment 1", mark=10, out_of=10), item("m-x", title="Final Exam", mark=50, out_of=100),
            item("c-a", course="CHEM 1A03", title="Assignment 1", mark=0, out_of=10),
            item("c-x", course="CHEM 1A03", title="Final Exam", mark=100, out_of=100)])
        c = get_courses(s)
        assert near(c["MATH 1ZA3"]["grade"], 70), c  # s1 60, s2 70
        assert near(c["CHEM 1A03"]["grade"], 80), c  # s1 80, s2 60
        assert near(by_sid(get_items(s), "avenue")["m-a"]["weight"], 20), "item weight is not scheme 1"


# AC57 (server) — a range-derived weight marks the course grade approximate
def test_grade_approximate():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "45-60%"), ("Final Exam", "40%")))
        post_outline_ok(s, "CHEM 1A03", cats(("Assignments", "60%"), ("Final Exam", "40%")))
        ingest_ok(s, "avenue", [item("m", title="Assignment 1", mark=5, out_of=10),
                                item("c", course="CHEM 1A03", title="Assignment 1", mark=5, out_of=10)])
        c = get_courses(s)
        assert (c["MATH 1ZA3"]["approximate"], c["CHEM 1A03"]["approximate"]) == (True, False), c


def homework_course(s, items):
    post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "90%"), ("Online Homework", "10%")))
    ingest_ok(s, "avenue", [item("a1", title="Assignment 1", mark=9, out_of=10), *items],
              category_marks=[{"course": "MATH 1ZA3", "name": "Online Homework", "value": 80}])


# AC73 — category mark with no item marks counts for the whole category weight
def test_category_mark_used():
    with InProcess() as s:
        homework_course(s, [])
        c = get_courses(s)["MATH 1ZA3"]
        # (90*.9 + 10*.8) / 100
        assert near(c["grade"], 89) and near(c["graded_pct"], 100), c


# AC74 — any item mark in the category: the category mark is ignored
def test_category_mark_ignored():
    with InProcess() as s:
        homework_course(s, [item("h1", title="Homework 1", mark=5, out_of=10), item("h2", title="Homework 2")])
        c = get_courses(s)["MATH 1ZA3"]
        # items 5 + 5 weight; graded: 90*.9 + 5*.5 = 83.5 over 95
        assert near(c["grade"], 83.5 / 95 * 100) and near(c["graded_pct"], 95), c


# Session default — re-posting an outline without a category removes its placeholder unless overridden
def test_placeholder_removed_on_repost():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "80%"), ("Participation", "10%"), ("Attendance", "10%")))
        att = [i for i in get_items(s) if i["title"] == "Attendance"]
        assert len(att) == 1, att
        override_ok(s, att[0]["id"], {"mark": 9})
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "100%")))
        titles = [i["title"] for i in in_course(get_items(s), "MATH 1ZA3")]
        assert "Participation" not in titles, titles
        assert titles.count("Attendance") == 1, titles



# Session default — nothing graded yet: grade None, graded_pct 0
def test_grade_nothing_graded():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "40%"), ("Final Exam", "60%")))
        ingest_ok(s, "avenue", [item("a1", title="Assignment 1")])
        c = get_courses(s)["MATH 1ZA3"]
        assert c["grade"] is None and c["graded_pct"] == 0, c



# Quick — a table row "<Name>\t<pct>\t<description>" (COMPSCI 1MD3's DOCX) gives its name and weight
def test_outline_tab_rows():
    import server

    text = ("Assignment 0 (week 2)\t1%\tJust to make sure you understand auto-grading\n"
            "Midterm (Nov. 3rd)\t25%\tHeld during the evening. The lecture on Oct 30th will be a review.\n"
            "Exam (Exam week)\t45%\tCumulative.\n"
            "Weekly readings\tsee Avenue\tnot graded")
    got = server.parse_outline_text(text)
    assert got == {"Assignment 0 (week 2)": 1, "Midterm (Nov. 3rd)": 25, "Exam (Exam week)": 45}, got


# Quick — a course with no outline is graded from its item weights (MATH 1A03, weights entered by hand)
def test_grade_manual_weights():
    with InProcess() as s:
        ingest_ok(s, "childsmath", [item("m1", course="Math 1A03 F26", title="Assignment #1", mark=8, out_of=10),
                                    item("m2", course="Math 1A03 F26", title="Assignment #2"),
                                    item("m3", course="Math 1A03 F26", title="Test #1", mark=30, out_of=40)])
        ids = {i["source_id"]: i["id"] for i in get_items(s)}
        override_ok(s, ids["m1"], {"weight": 10})
        override_ok(s, ids["m2"], {"weight": 10})
        override_ok(s, ids["m3"], {"weight": 30})
        c = get_courses(s)["MATH 1A03"]
        # graded: 10 * 0.8 + 30 * 0.75 = 30.5 of 40 -> 76.25%; 40 of 50 weight graded -> 80%
        assert near(c["grade"], 76.25) and near(c["graded_pct"], 80), c


# Session default — a placeholder gives way to a real item of the same `other` category
def test_placeholder_gives_way():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "90%"), ("Participation", "10%")))
        ingest_ok(s, "avenue", [item("p", title="Participation", mark=9, out_of=10)])
        av = by_sid(get_items(s), "avenue")["p"]
        assert near(av["weight"], 10), av
        c = get_courses(s)["MATH 1ZA3"]
        assert near(c["grade"], 90) and near(c["graded_pct"], 10), c


# ---- Step 7: extension parse.js (node) -------------------------------------------

# AC25, AC59, AC60, AC69, AC70, AC71, AC76, AC77 — see test_extension.js
def test_extension_js():
    node = shutil.which("node")
    assert node, "node not found on PATH (needed for test_extension.js)"
    r = subprocess.run([node, "test_extension.js"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, (r.stdout + r.stderr).strip()[-2000:]


# ---- Step 10: extension shell (static checks; the live run is manual in Zen) ------

EXT = ROOT / "extension"
HOSTS = ("avenue.cllmcmaster.ca", "mcmaster.simplesyllabusca.com", "app.crowdmark.com", "www.childsmath.ca", "127.0.0.1:8000")


def ext(name):
    return (EXT / name).read_text()


def js_function(src, name):
    """Body of `function name(...) {...}` / `const name = (...) => {...}` (brace-matched; strings not parsed)."""
    m = re.search(rf"(?:async\s+)?function\s+{name}\s*\(|(?:const|let|var)\s+{name}\s*=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*=>\s*\{{", src)
    assert m, f"no function {name} in background.js"
    i = src.index("{", m.end() - 1 if src[m.end() - 1] == "{" else src.index(")", m.end() - 1))
    depth = 0
    for j in range(i, len(src)):
        depth += {"{": 1, "}": -1}.get(src[j], 0)
        if depth == 0:
            return src[i:j + 1]
    raise AssertionError(f"unbalanced braces in {name}")


def call_args(src, start):
    """Text of the parenthesised arguments that open at src[start] == '('."""
    depth = 0
    for j in range(start, len(src)):
        depth += {"(": 1, ")": -1}.get(src[j], 0)
        if depth == 0:
            return src[start:j + 1]
    raise AssertionError("unbalanced parens")


def fetch_calls(src):
    return [call_args(src, m.end() - 1) for m in re.finditer(r"(?<![\w.])fetch\s*\(", src)]


def server_names(src):
    """Identifiers bound to a string pointing at the local server, plus the literal itself."""
    return ["127.0.0.1"] + re.findall(r"(?:const|let|var)\s+(\w+)\s*=\s*['\"`]http://127\.0\.0\.1:8000", src)


# AC17 (+ AC18 no popup, AC35 options page) — manifest shape
def test_manifest():
    m = json.loads(ext("manifest.json"))
    assert m["manifest_version"] == 3, m.get("manifest_version")
    gecko = m["browser_specific_settings"]["gecko"]
    assert gecko.get("id"), gecko
    assert gecko.get("data_collection_permissions") == {"required": ["none"]}, gecko
    scripts = m["background"]["scripts"]
    assert "parse.js" in scripts and "background.js" in scripts, scripts
    assert scripts.index("parse.js") < scripts.index("background.js"), scripts
    assert {"alarms", "storage"} <= set(m["permissions"]), m["permissions"]
    assert "cookies" not in m["permissions"], m["permissions"]
    for host in HOSTS:
        assert any(host in p for p in m["host_permissions"]), f"no host permission for {host}"
    # Spec 0002 AC17/AC18/AC20: renewal adds notifications + tabs only; no content scripts, no IdP hosts
    assert set(m["permissions"]) == {"alarms", "storage", "notifications", "tabs"}, m["permissions"]
    assert "content_scripts" not in m, m.get("content_scripts")
    idp = [p for p in m["host_permissions"] + m.get("optional_host_permissions", [])
           if "cap.mcmaster.ca" in p or "microsoftonline" in p]
    assert not idp, f"IdP host permission: {idp}"
    assert "action" in m, "no toolbar button (manifest `action`)"
    assert "default_popup" not in m["action"], m["action"]
    page = m["options_ui"]["page"]
    assert (EXT / page).exists(), f"options page {page} missing"
    for f in scripts:
        assert (EXT / f).exists(), f"background script {f} missing"


# AC35 — options page stores the token in browser.storage; posts carry it as X-Token
def test_options_token():
    html = ext(json.loads(ext("manifest.json"))["options_ui"]["page"])
    assert re.search(r"<script[^>]*\bsrc=['\"]options\.js['\"]", html), "options page does not load options.js"
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>\s*\S", html), "inline script (blocked by MV3 CSP)"
    assert "browser.storage.local.set" in ext("options.js"), "options.js does not save to browser.storage.local"
    bg = ext("background.js")
    assert "browser.storage.local.get" in bg, "background.js does not read the token from browser.storage.local"
    posts = [a for a in fetch_calls(bg) if any(n in a for n in server_names(bg))]
    assert posts, "no fetch to the local server"
    assert all("X-Token" in a for a in posts) or "X-Token" in js_function(bg, "post"), "server post without X-Token"


# AC19 — 3-hour alarm runs sync
def test_alarm_period():
    bg = ext("background.js")
    assert re.search(r"browser\.alarms\.create\([^)]*periodInMinutes\s*:\s*180\b", bg), "no 180-minute alarm"
    assert re.search(r"browser\.alarms\.onAlarm\.addListener\([^\n]*\bsync\b", bg), "onAlarm does not call sync"


# AC18 + AC45 — toolbar click runs sync immediately
def test_toolbar_click():
    bg = ext("background.js")
    assert re.search(r"browser\.action\.onClicked\.addListener\([^\n]*\bsync\b", bg), "toolbar click does not call sync"


# AC22 — source fetches use credentials 'include'; no cookie access anywhere
def test_no_cookies():
    for f in EXT.iterdir():
        assert "cookie" not in f.read_text().lower(), f"`cookie` in extension/{f.name}"
    assert not fetch_calls(ext("parse.js")), "parse.js must stay pure (no fetch)"
    bg = ext("background.js")
    calls = fetch_calls(bg)
    srv = server_names(bg)
    include = [a for a in calls if re.search(r"credentials\s*:\s*['\"]include['\"]", a)]
    assert include, "no fetch with credentials: 'include'"
    assert re.search(r"credentials\s*:\s*['\"]include['\"]", js_function(bg, "get")), "get() does not use credentials: 'include'"
    stray = [a for a in calls if a not in include and not any(n in a for n in srv)]
    assert not stray, f"source fetch without credentials 'include': {stray}"


# AC78 — childsmath is read with GET only; its forms are never submitted
def test_childsmath_get_only():
    bg = ext("background.js")
    body = js_function(bg, "childsmath")
    assert not re.search(r"method\s*:|\.submit\s*\(|['\"]POST['\"]", body, re.I), "non-GET request in childsmath()"
    posting = {n for n in re.findall(r"(?:function\s+|(?:const|let|var)\s+)(\w+)", bg)
               if n != "childsmath" and re.search(r"method\s*:|['\"]POST['\"]", _safe_body(bg, n) or "")}
    called = {n for n in posting if re.search(rf"\b{n}\s*\(", body)}
    assert not called, f"childsmath() calls POST-capable helpers {called}"


def test_direct_syllabus_docs_deferred():
    """Quick: direct Simple Syllabus doc links (MATH 1B03 on Avenue, MATH 1A03 on childsmath's
    announce.php) are collected while sources sync and read only after syncAll, once an earlier
    LTI launch has opened the Simple Syllabus session."""
    bg = ext("background.js")
    cm = js_function(bg, "childsmath")
    assert "announce.php" in cm and "ssDocCodes(" in cm, "childsmath() does not look for outline links on announce.php"
    assert "docCategories(" not in cm, "childsmath() reads a Simple Syllabus doc before the session exists"
    assert "docCategories(" not in js_function(bg, "outline"), "outline() reads a direct doc before the session exists"
    s = js_function(bg, "sync")
    assert "syncAll(" in s and re.search(r"syncAll\(.*?(readSyllabusDocs|docCategories)\(", s, re.S), \
        "sync() does not read collected Simple Syllabus docs after syncAll"


def _safe_body(src, name):
    try:
        return js_function(src, name)
    except AssertionError:
        return None


# Implementer requirement — avenue() puts the course on each categoryMarks entry (server rejects ingest without it)
def test_category_marks_course():
    body = js_function(ext("background.js"), "avenue")
    windows = [body[m.start():m.start() + 200] for m in re.finditer(r"categoryMarks", body)]
    assert any(re.search(r"\bcourse\b", w) for w in windows), "avenue() does not attach course to categoryMarks"


# Implementer requirement — a rejected post to the server is logged, not swallowed
def test_sync_logs_rejected_posts():
    bg = ext("background.js")
    post = next((_safe_body(bg, n) for n in re.findall(r"(?:function\s+|(?:const|let|var)\s+)(\w+)", bg)
                 if "X-Token" in (_safe_body(bg, n) or "")), None)
    assert post, "no function sending X-Token"
    assert re.search(r"\.ok\b|\.status\b", post), "server post does not check the response"
    assert re.search(r"console\.(error|warn)", post), "rejected server post is not logged"


# ---- Live-run fixes (bugs 3-7; ACs from AC85) ------------------------------------

# Bug 3 — any item with a mark is done, whatever done the source sent
def test_marked_item_done():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("m1", mark=5, out_of=10, done=False), item("m2", mark=0, out_of=5),
                                item("u1", done=False)])
        a = by_sid(get_items(s), "avenue")
        assert bool(a["m1"]["done"]) is True, a["m1"]
        assert bool(a["m2"]["done"]) is True, a["m2"]
        assert not a["u1"]["done"], a["u1"]


LAB = "Lab 1: Excel Exercises"


# Bug 4 — one due missing: same course + title still merges; Avenue kept, due filled from the other
def test_dedup_one_due_missing():
    with InProcess() as s:
        ingest_ok(s, "avenue", [{"course": "MATH_1ZA3_x_2269", "source_id": "grade:9", "title": LAB, "mark": 1, "out_of": 1}])
        ingest_ok(s, "crowdmark", [{"course": "MATH 1ZA3 Fall 2026", "source_id": "cm-9", "title": LAB, "due": "2026-09-20T03:59:00Z"}])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1, rows
        assert (rows[0]["source"], rows[0]["due"]) == ("avenue", "2026-09-20T03:59:00Z"), rows[0]


# Bug 4 — both dues missing, different sources: merges
def test_dedup_both_dues_missing():
    with InProcess() as s:
        ingest_ok(s, "avenue", [{"course": "MATH 1ZA3", "source_id": "grade:9", "title": LAB}])
        ingest_ok(s, "crowdmark", [{"course": "MATH 1ZA3", "source_id": "cm-9", "title": LAB}])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1 and rows[0]["source"] == "avenue", rows


# Bug 4 — rows from the same source never merge
def test_dedup_same_source_never():
    with InProcess() as s:
        ingest_ok(s, "avenue", [{"course": "MATH 1ZA3", "source_id": "grade:9", "title": LAB},
                                {"course": "MATH 1ZA3", "source_id": "dropbox:9", "title": LAB},
                                {"course": "MATH 1ZA3", "source_id": "quiz:9", "title": LAB, "due": "2026-09-20T03:59:00Z"},
                                {"course": "MATH 1ZA3", "source_id": "quiz:10", "title": LAB, "due": "2026-09-20T05:59:00Z"}])
        assert len(in_course(get_items(s), "MATH 1ZA3")) == 4


# AC88 — three matching rows from three sources merge into one Avenue row, filled from the others
def test_dedup_three_sources():
    with InProcess() as s:
        ingest_ok(s, "childsmath", [{"course": "Math 1ZA3 F26", "source_id": "Math 1ZA3 F26:" + LAB, "title": LAB, "progress": "3/8"}])
        ingest_ok(s, "crowdmark", [{"course": "MATH 1ZA3 Fall 2026", "source_id": "cm-9", "title": LAB, "url": "https://app.crowdmark.com/x"}])
        ingest_ok(s, "avenue", [{"course": "MATH_1ZA3_x_2269", "source_id": "grade:9", "title": LAB, "mark": 1, "out_of": 1}])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1, rows
        r = rows[0]
        assert (r["source"], r["url"], r["progress"], r["mark"]) == ("avenue", "https://app.crowdmark.com/x", "3/8", 1), r


# AC88 — priority crowdmark > childsmath when there is no Avenue row; fill applies to that pair too
def test_dedup_priority_crowdmark_over_childsmath():
    with InProcess() as s:
        ingest_ok(s, "childsmath", [{"course": "Math 1ZA3 F26", "source_id": "Math 1ZA3 F26:" + LAB, "title": LAB,
                                     "due": "2026-09-20T03:59:00Z", "progress": "8/8"}])
        ingest_ok(s, "crowdmark", [{"course": "MATH 1ZA3 Fall 2026", "source_id": "cm-9", "title": LAB, "mark": 7, "out_of": 8}])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1, rows
        r = rows[0]
        assert (r["source"], r["due"], r["progress"], r["mark"]) == ("crowdmark", "2026-09-20T03:59:00Z", "8/8", 7), r


# AC90 — a "practice" outline category becomes a placeholder (no kind bucket); practice items are not stored
def test_practice_category_placeholder():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Assignments", "95%"), ("Practice Quizzes", "5%")))
        ingest_ok(s, "avenue", [item("a1", title="Assignment 1", mark=6, out_of=10),
                                item("p1", title="Practice Quiz 1", mark=10, out_of=10)])
        items = in_course(get_items(s), "MATH 1ZA3")
        ph = [i for i in items if i["title"] == "Practice Quizzes"]
        assert len(ph) == 1 and ph[0]["source"] == "outline", ph
        assert "p1" not in by_sid(items, "avenue"), items
        assert sum(course_weights(s, "MATH 1ZA3")["schemes"][0].values()) == 100
        c = get_courses(s)["MATH 1ZA3"]
        assert near(c["grade"], 60), c  # only Assignment 1 counts: 6/10


# Bug 5 — "practice" is checked before every other keyword
def test_kind_practice():
    import server

    got = [server.kind(t) for t in ("Practice Test 1", "Practice Exam", "Unit 3 - Atomic Structure - Practice Problems")]
    assert got == ["practice"] * 3, got


# Bug 6 / AC90 — synced practice items are dropped and do not count, even beside a "Tests" category
def test_practice_no_weight():
    with InProcess() as s:
        post_outline_ok(s, "MATH 1ZA3", cats(("Tests", "50%"), ("Assignments", "50%")))
        ingest_ok(s, "avenue", [item("t1", title="Test 1", mark=40, out_of=50),
                                item("p1", title="Practice Test 1", mark=10, out_of=10),
                                item("a1", title="Assignment 1", mark=6, out_of=10)])
        a = by_sid(get_items(s), "avenue")
        assert "p1" not in a, a["p1"]
        assert near(a["t1"]["weight"], 50), a["t1"]
        c = get_courses(s)["MATH 1ZA3"]
        assert near(c["grade"], 70) and near(c["graded_pct"], 100), c  # (50*.8 + 50*.6) / 100
        # a stored item retitled to practice is removed on that sync
        ingest_ok(s, "avenue", [item("a1", title="Practice Assignment 1")])
        assert "a1" not in by_sid(get_items(s), "avenue")


# Bug 7 — ingest course_info is stored per course and returned as courses[code].info; absent leaves it alone
def test_course_info_stored():
    info = [{"name": "Lab Room", "value": "ABB 102"}, {"name": "Test 1 Room", "value": ""}]
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")], course_info=[{"course": "MATH_1ZA3_x_2269", **i} for i in info])
        assert get_courses(s)["MATH 1ZA3"]["info"] == info, get_courses(s)["MATH 1ZA3"]
        ingest_ok(s, "avenue", [item("1")])
        assert get_courses(s)["MATH 1ZA3"]["info"] == info, "ingest without course_info dropped the info"
        ingest_ok(s, "avenue", [item("1")], course_info=[{"course": "MATH 1ZA3", "name": "Lab Section", "value": "L07"}])
        assert get_courses(s)["MATH 1ZA3"]["info"] == [{"name": "Lab Section", "value": "L07"}], "course_info not replaced as a whole"


# ---- Review findings ---------------------------------------------------------------

# Review MAJOR 1 — an empty or blank token.txt is replaced by a fresh token, never an empty one
def test_empty_token_file_regenerated():
    for text in ("", "  \n"):
        with InProcess(token_text=text) as s:
            t = (s.dir / "token.txt").read_text().strip()
            assert len(t) >= 16 and s.token == t, (text, t, s.token)
            body = {"source": "avenue", "items": [], "status": "ok"}
            assert call(s, "POST", "/api/ingest", body, token=None)[0] == 401
            assert call(s, "POST", "/api/ingest", body, token="")[0] == 401


# Review MAJOR 1 — an empty X-Token is refused outright
def test_empty_x_token_refused():
    with InProcess() as s:
        assert ingest(s, "avenue", [item("1")], token="") == 401


# Review MAJOR 2 — override values are type-checked per field; a bad one is a 400 and writes nothing
def test_override_field_types():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", mark=5, out_of=10)])
        rid = get_items(s)[0]["id"]
        before = db_dump(s)
        for bad in ({"mark": "abc"}, {"weight": True}, {"out_of": "10"}, {"done": "yes"}, {"done": 1},
                    {"title": 5}, {"due": 20261020}, {"kind": ["quiz"]}):
            assert override(s, rid, bad) == 400, bad
        assert db_dump(s) == before, "DB changed on a bad override"
        assert get_items(s)[0]["mark"] == 5
        override_ok(s, rid, {"mark": None, "done": True, "title": "T", "due": None, "weight": 2.5})


# Review MAJOR 2 — ingest values are type-checked per field; a bad one is a 400 and writes nothing
def test_ingest_field_types():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1", mark=5)])
        before = db_dump(s)
        for bad in ({"mark": "abc"}, {"out_of": True}, {"weight": "5"}, {"done": "true"}, {"done": 1},
                    {"closed": "no"}, {"title": 3}, {"due": 1}, {"url": 1}, {"progress": 3}, {"course": 1}):
            code, _ = call(s, "POST", "/api/ingest", {"source": "avenue", "status": "ok", "items": [item("2", **bad)]})
            assert code == 400, (bad, code)
        assert db_dump(s) == before, "DB changed on a bad ingest"


# Review MINOR 3 — a non-ASCII error detail still gets a 400 response (no dropped connection)
def test_error_detail_non_ascii():
    with InProcess() as s:
        code = post_outline(s, "MATH 1ZA3", cats(("Final Exam", "40\u201455%")), "application/json")
        assert code == 400, code


# Review MINOR 6 — an ingest naming a course replaces its category marks and info as a whole; a bare
# {course} entry names a course with none, which clears it; courses not named are left alone
def test_course_marks_and_info_replaced():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")],
                  category_marks=[{"course": "MATH 1ZA3", "name": "Online Homework", "value": 80},
                                  {"course": "CHEM 1A03", "name": "Labs", "value": 70}],
                  course_info=[{"course": "MATH 1ZA3", "name": "Lab Room", "value": "ABB 102"},
                               {"course": "CHEM 1A03", "name": "Lab Section", "value": "L07"}])
        ingest_ok(s, "avenue", [item("1")],
                  category_marks=[{"course": "MATH 1ZA3", "name": "Engagement", "value": 90}, {"course": "CHEM 1A03"}],
                  course_info=[{"course": "MATH 1ZA3"}])
        assert course_weights(s, "MATH 1ZA3")["category_marks"] == {"engagement": 90}
        assert course_weights(s, "CHEM 1A03")["category_marks"] == {}
        c = get_courses(s)
        assert c["MATH 1ZA3"]["info"] == [] and c["CHEM 1A03"]["info"] == [{"name": "Lab Section", "value": "L07"}], c
        ingest_ok(s, "avenue", [item("1")])
        assert course_weights(s, "MATH 1ZA3")["category_marks"] == {"engagement": 90}, "ingest without the key changed marks"


# Review MINOR 4 — the LTI replay only submits forms to Avenue or Simple Syllabus and checks each hop
def test_lti_replay_checks():
    body = js_function(ext("background.js"), "syllabusCategories")
    assert re.search(r"\.origin\b", body) and "AVENUE" in body and "SYLLABUS" in body, "no form-action origin allowlist"
    assert re.search(r"throw", body), "a disallowed form action is not refused"
    hop = body[body.index("for ("):]
    assert re.search(r"\.ok\b|checked\(|get\(", hop), "an LTI hop response is not checked"


# Review MINOR 7 — the sync alarm is created once, not on every background start
def test_alarm_created_once():
    bg = ext("background.js")
    create = bg.index("browser.alarms.create(")
    before = bg[max(0, create - 200):create]
    assert re.search(r"onInstalled|alarms\.get\(", before), "alarm re-created on every background start"


# ---- Spec 0002 Step 4: renewal glue (static; the live run is manual in Zen) ---------

def _listeners(src):
    return [call_args(src, m.end() - 1) for m in re.finditer(r"\.addListener\s*\(", src)]


def _object_keys(arg):
    """Top-level keys of the object literal in a call's argument text `({a: 1, b})`, or None if not a literal."""
    inner = arg.strip()[1:-1].strip()
    if not inner.startswith("{"):
        return None
    body, depth, top = inner[1:inner.rindex("}")], 0, ""
    for ch in body:
        depth += {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}.get(ch, 0)
        top += ch if depth == 0 or ch in "{[(" and depth == 1 else ""
    return [k.strip().strip("'\"[]") for k in re.findall(r"(?:^|,)\s*([\w'\"\[\]]+)\s*(?=:|,|$)", top)]


# Spec 0002 AC2 — the renewal tab opens inactive, so the student's tab stays active
def test_renew_tab_inactive():
    bg = ext("background.js")
    assert re.search(r"tabs\.create\s*\(", bg), "no tabs.create"
    body = js_function(bg, "openRenewalTab")
    creates = [call_args(body, m.end() - 1) for m in re.finditer(r"tabs\.create\s*\(", body)]
    assert creates, "openRenewalTab() does not call tabs.create"
    assert all(re.search(r"active\s*:\s*false\b", a) for a in creates), f"renewal tab not inactive: {creates}"


# Spec 0002 AC3/AC10 — the tab is watched for a logged-in URL and closed; a one-shot alarm gives the 45 s timeout
def test_renewal_tab_watch():
    bg = ext("background.js")
    assert re.search(r"browser\.tabs\.onUpdated\.addListener\s*\(", bg), "no tabs.onUpdated listener"
    assert re.search(r"\bloggedInUrl\s*\(", bg), "background.js never calls loggedInUrl"
    assert re.search(r"tabs\.remove\s*\(", bg), "a renewed tab is never closed (no tabs.remove)"
    alarms = [call_args(bg, m.end() - 1) for m in re.finditer(r"alarms\.create\s*\(", bg)]
    one_shot = [a for a in alarms if "periodInMinutes" not in a and re.search(r"\bwhen\b|\bdelayInMinutes\b", a)]
    assert one_shot, f"no one-shot browser.alarms timer: {alarms}"
    secs45 = r"45\s*\*\s*1000|45_?000|0\.75|45\s*/\s*60"
    assert any(re.search(secs45, a) for a in one_shot) or re.search(rf"=\s*(?:{secs45})\b", bg), \
        f"renewal timeout is not 45 s: {one_shot}"


# Spec 0002 AC1/AC2/AC9 — sync() posts every source first, then renews the `login needed` ones, with state in storage.session
def test_sync_renews_after_posting():
    bg = ext("background.js")
    body = js_function(bg, "sync")
    assert "syncAll(" in body, "sync() no longer calls syncAll"
    assert re.search(r"\brenewAll\s*\(", body), "sync() does not call renewAll"
    assert body.index("syncAll(") < re.search(r"\brenewAll\s*\(", body).start(), "renewAll runs before syncAll posts"
    assert "login needed" in body, "sync() does not pick the `login needed` sources"
    assert re.search(r"storage\.session\.get\s*\(", bg), "renewal state is not read from browser.storage.session"


# Spec 0002 AC24 — avenue() finds the Crowdmark entry URL and keeps it in storage.session
def test_avenue_records_crowdmark_entry():
    bg = ext("background.js")
    assert re.search(r"\bcrowdmarkEntry\s*\(", js_function(bg, "avenue")), "avenue() does not call crowdmarkEntry"
    sets = [call_args(bg, m.end() - 1) for m in re.finditer(r"storage\.session\.set\s*\(", bg)]
    keys = [k for a in sets for k in (_object_keys(a) or [])]
    assert any("crowdmark" in k.lower() for k in keys), f"no Crowdmark entry URL key in storage.session.set: {keys}"
    # AC24: the stored Crowdmark URL is re-checked before a renewal tab opens
    assert "avenueLtiUrl(" in js_function(bg, "entry"), "entry() does not re-check the stored Crowdmark URL"


# Spec 0002 AC18 — nothing is injected into any page
def test_no_injection():
    for f in EXT.iterdir():
        text = f.read_text()
        for word in ("executeScript", "insertCSS", "registerContentScripts", "content_scripts"):
            assert word not in text, f"`{word}` in extension/{f.name}"
        assert not re.search(r"\bscripting\b", text), f"`scripting` in extension/{f.name}"


# Spec 0002 AC20 — the extension never fetches an IdP or a login entry URL itself; sign-in happens only in a tab
def test_no_idp_fetch():
    bg = ext("background.js")
    for a in fetch_calls(bg):
        for bad in ("cap.mcmaster", "microsoftonline", "avenue.mcmaster.ca", "SITES", ".login", "entry("):
            assert bad not in a, f"fetch to a sign-in URL ({bad}): {a}"


# Spec 0002 AC19/AC27 — renewal keeps no secrets: no new local/sync storage, only allowed session keys, no URL logged
def test_renewal_keeps_no_secrets():
    bg = ext("background.js")
    bodies = [js_function(bg, n) for n in ("openRenewalTab", "rerun", "sync")] + _listeners(bg)
    for b in bodies:
        for m in re.finditer(r"console\.\w+\s*\(", b):
            args = call_args(b, m.end() - 1)
            assert not re.search(r"url", args, re.I), f"console call mentions a URL: {args}"
    assert not re.search(r"storage\.(local|sync)\.set\s*\(", bg), "background.js writes browser.storage.local/sync"
    sets = [call_args(bg, m.end() - 1) for m in re.finditer(r"storage\.session\.set\s*\(", bg)]
    assert sets, "renewal state is never saved to browser.storage.session"
    for a in sets:
        keys = _object_keys(a)
        assert keys is not None, f"storage.session.set argument is not an object literal; keys cannot be checked: {a}"
        extra = [k for k in keys if k not in ("fallback", "skipped") and "crowdmark" not in k.lower()]
        assert not extra, f"storage.session.set stores other keys {extra}: {a}"


# ---- Spec 0002 Step 5: fallback glue (static; the live run is manual in Zen) --------

def _listener(src, event):
    """Argument text of `browser.<event>.addListener(...)`, plus the bodies of named functions it calls (one level)."""
    m = re.search(rf"browser\.{re.escape(event)}\.addListener\s*\(", src)
    assert m, f"no browser.{event} listener"
    args = call_args(src, m.end() - 1)
    called = set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", args)) | set(re.findall(r"^\(\s*([A-Za-z_]\w*)\s*\)$", args))
    return args + "".join(_safe_body(src, n) or "" for n in sorted(called))


# Spec 0002 AC10/AC11/AC19 — one browser notification names the sources; its text carries no URL
def test_fallback_notification():
    bg = ext("background.js")
    calls = [call_args(bg, m.end() - 1) for m in re.finditer(r"notifications\.create\s*\(", bg)]
    assert calls, "no notifications.create"
    for a in calls:
        assert re.match(r"\(\s*['\"`][\w-]+['\"`]\s*,", a), f"notification without a fixed id (one per sync, replaced): {a}"
        assert not re.search(r"url|https?:|\bSITES\b|\.login\b|\bentry\s*\(", a, re.I), f"notification text may carry a URL: {a}"


# Spec 0002 AC12/AC14 — only a notification click focuses the fallback tab (or opens Avenue's entry for Crowdmark)
def test_notification_focuses_tab():
    bg = ext("background.js")
    body = _listener(bg, "notifications.onClicked")
    upd = [call_args(body, m.end() - 1) for m in re.finditer(r"tabs\.update\s*\(", body)]
    assert any(re.search(r"active\s*:\s*true\b", a) for a in upd), f"click does not make the fallback tab active: {upd}"
    wins = [call_args(body, m.end() - 1) for m in re.finditer(r"windows\.update\s*\(", body)]
    assert any(re.search(r"focused\s*:\s*true\b", a) for a in wins), "click does not focus the fallback tab's window"
    creates = [call_args(body, m.end() - 1) for m in re.finditer(r"tabs\.create\s*\(", body)]
    assert any(re.search(r"active\s*:\s*true\b", a) for a in creates), \
        "click with no Crowdmark fallback tab does not open an active tab"
    assert re.search(r"avenue", body), "Crowdmark click target is not Avenue's entry URL"
    rest = bg
    for m in re.finditer(r"browser\.notifications\.onClicked\.addListener\s*\(", bg):
        rest = rest.replace(call_args(bg, m.end() - 1), "")
    for n in set(re.findall(r"\b([A-Za-z_]\w*)\s*\(", _listener(bg, "notifications.onClicked"))):
        b = _safe_body(bg, n)
        if b and n not in ("sync", "renewAll", "fallbackSignedIn"):
            rest = rest.replace(b, "")
    for api, flag in (("tabs.update", "active"), ("windows.update", "focused"), ("tabs.create", "active")):
        for m in re.finditer(rf"{re.escape(api)}\s*\(", rest):
            a = call_args(rest, m.end() - 1)
            assert not re.search(rf"{flag}\s*:\s*true\b", a), f"{api} with {flag}: true outside the notification click: {a}"


# Spec 0002 AC13/AC29/AC30 — a tracked fallback tab reaching its logged-in URL re-syncs that source by itself
def test_fallback_sign_in_resyncs():
    bg = ext("background.js")
    body = _listener(bg, "tabs.onUpdated")
    assert re.search(r"\bloggedInUrl\s*\(", body), "tabs.onUpdated does not check loggedInUrl"
    assert re.search(r"\bfallbackSignedIn\s*\(", body), "a fallback tab reaching its logged-in URL does not call fallbackSignedIn"


# Spec 0002 AC15 (+ implementer gap) — closing a fallback tab forgets it; closing a renewal tab ends that renewal
def test_fallback_tab_closed():
    bg = ext("background.js")
    body = _listener(bg, "tabs.onRemoved")
    assert re.search(r"\bdelete\b[^;\n]*fallback|fallback[^;\n]*\bdelete\b", body), \
        "a closed fallback tab is not removed from state.fallback"
    assert re.search(r"storage\.session\.set\s*\(|\bsave\w*\s*\(", body), "the removed fallback entry is not saved"
    assert re.search(r"renew", body, re.I), "a closed renewal tab does not end its renewal"


# Live 0.1.3 bug — a renewal/fallback tab counts as signed in only once its logged-in page has finished loading
def test_renewal_waits_for_load():
    bg = ext("background.js")
    body = _listener(bg, "tabs.onUpdated")
    complete = re.search(r"status\s*[!=]==?\s*['\"]complete['\"]", body)
    assert complete, "tabs.onUpdated does not wait for status 'complete'"
    for call in ("endRenewal(", "fallbackSignedIn("):
        i = body.find(call)
        assert i > complete.start(), f"{call} reachable before the status 'complete' check"
    assert not re.search(r"\bloggedInUrl\s*\([^)]*change\w*\.url", body), \
        "loggedInUrl checks the changed URL, not the loaded tab's URL"
    assert re.search(r"\bloggedInUrl\s*\([^)]*\btab\.url", body), "loggedInUrl does not check tab.url"


# Live bug — a sync the server rejects (400) replaces the stale status with a status-only error, once
def test_rejected_sync_surfaces():
    bg = ext("background.js")
    assert re.search(r"status\s*===?\s*400", bg), "a 400 from /api/ingest is not handled"
    assert "server rejected sync" in bg, "no status-only error ingest for a rejected sync"
    assert re.search(r"\brejectReason\s*\(", bg), "the reason is not taken from the server's message"
    for name in ("sync", "rerun"):
        assert not re.search(r"post\(\s*['\"]/api/ingest", js_function(bg, name)), \
            f"{name}() posts ingest without the rejected-sync handling"



# ---- Manual items (AC105-AC110, developer-requested) ------------------------------

def page_post(s, path, body, ctype="application/json", headers=None):
    """What the page does: no X-Token. body is JSON-encoded unless it is already bytes."""
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    req = urllib.request.Request(s.url + path, data, {"Content-Type": ctype, **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"null"), r.headers
    except urllib.error.HTTPError as e:
        return e.code, None, e.headers


def add_ok(s, body):
    code, out, _ = page_post(s, "/api/items", body)
    assert code == 201, f"POST /api/items -> {code}"
    return out["id"]


# AC105 — POST /api/items creates a manual item; given fields are user overrides, kind derived from the title
def test_manual_add():
    with InProcess() as s:
        due = "2026-10-20T23:59:00.000Z"
        rid = add_ok(s, {"course": "math 1za3 fall", "title": "Quiz 3", "due": due, "weight": 5, "mark": 4, "out_of": 5})
        rid2 = add_ok(s, {"course": "MATH 1ZA3", "title": "Lab report", "kind": "assignment"})
        items = {i["id"]: i for i in get_items(s)}
        r, r2 = items[rid], items[rid2]
        assert (r["source"], r["course"], r["title"], r["kind"], r["due"], r["weight"], r["mark"], r["out_of"]) == (
            "manual", "MATH 1ZA3", "Quiz 3", "quiz", due, 5, 4, 5), r
        assert re.fullmatch(r"[0-9a-f]{32}", r["source_id"]) and r["source_id"] != r2["source_id"], (r, r2)
        o = overrides_of(r)
        assert set(o) == {"due", "weight", "mark", "out_of"}, o  # title and kind are plain columns
        assert o["mark"]["value"] == 4 and datetime.fromisoformat(o["mark"]["at"]), o
        assert r2["kind"] == "assignment" and set(overrides_of(r2)) == set(), r2
        assert not r["missing"], r


# AC106 — bad bodies are refused and write nothing
def test_manual_add_rejects():
    with InProcess() as s:
        add_ok(s, {"course": "MATH 1ZA3", "title": "Quiz 1"})  # control
        before = db_dump(s)
        for bad in ({"title": "Quiz 2"}, {"course": "MATH 1ZA3"}, {"course": "", "title": "Quiz 2"},
                    {"course": "MATH 1ZA3", "title": "  "}, {"course": "MATH 1ZA3", "title": "Quiz 2", "mark": "5"},
                    {"course": "MATH 1ZA3", "title": 7}, {"course": "MATH 1ZA3", "title": "Quiz 2", "source": "avenue"},
                    ["MATH 1ZA3", "Quiz 2"]):
            code, _, _ = page_post(s, "/api/items", bad)
            assert code == 400, (bad, code)
        code, _, _ = page_post(s, "/api/items", {"course": "MATH 1ZA3", "title": "Quiz 2"}, ctype="text/plain")
        assert code == 415, code
        assert page_post(s, "/api/items", b"{not json")[0] == 400
        assert db_dump(s) == before, "DB changed on a bad add"


# AC107 — same guard as overrides: no CORS preflight or Access-Control-* headers, Host allowlist
def test_manual_routes_guard():
    with InProcess() as s:
        rid = add_ok(s, {"course": "MATH 1ZA3", "title": "Quiz 1"})
        for path in ("/api/items", f"/api/items/{rid}/delete"):
            code, h = raw_request(s, "OPTIONS", path, {"Origin": EXT_ORIGIN, **PREFLIGHT})
            assert code >= 400 and not acao_headers(h), (path, code, dict(h))
        code, _, h = page_post(s, "/api/items", {"course": "MATH 1ZA3", "title": "Quiz 2"}, headers={"Origin": EXT_ORIGIN})
        assert code == 201 and not acao_headers(h), (code, dict(h))
        before = db_dump(s)
        for path in ("/api/items", f"/api/items/{rid}/delete"):
            code, _, _ = page_post(s, path, {"course": "MATH 1ZA3", "title": "Quiz 3"}, headers={"Host": "evil.example"})
            assert code == 403, (path, code)
        assert db_dump(s) == before


# AC108 — only manual items can be deleted
def test_manual_delete():
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        av = get_items(s)[0]["id"]
        rid = add_ok(s, {"course": "CHEM 1A03", "title": "Quiz 1"})
        before = db_dump(s)
        assert page_post(s, f"/api/items/{rid}/delete", {}, ctype="text/plain")[0] == 415
        assert page_post(s, f"/api/items/{av}/delete", {})[0] == 400
        assert page_post(s, "/api/items/999/delete", {})[0] == 404
        assert db_dump(s) == before, "DB changed on a refused delete"
        assert page_post(s, f"/api/items/{rid}/delete", {})[0] == 200
        assert [i["id"] for i in get_items(s)] == [av]


# AC109 — a manual item merges into a synced item (synced row kept); its overrides win, also after a re-sync
def test_manual_merges():
    with InProcess() as s:
        ingest_ok(s, "avenue", [AV])
        due = "2026-10-21T00:00:00.000Z"
        add_ok(s, {"course": "MATH 1ZA3", "title": "Assignment 2", "kind": "quiz", "due": due,
                   "mark": 9, "out_of": 10, "weight": 3})
        ingest_ok(s, "avenue", [dict(AV, mark=5, out_of=20)])
        rows = in_course(get_items(s), "MATH 1ZA3")
        assert len(rows) == 1, rows
        r = rows[0]
        assert (r["source"], r["source_id"], r["title"], r["kind"]) == ("avenue", "dropbox:1", AV["title"], "assignment"), r
        assert (r["due"], r["weight"], r["mark"], r["out_of"]) == (due, 3, 9, 10), r
        assert set(overrides_of(r)) == {"due", "weight", "mark", "out_of"}, overrides_of(r)


# AC110 — syncs never flag or modify manual items; an ingest cannot claim the `manual` source
def test_manual_untouched_by_sync():
    with InProcess() as s:
        rid = add_ok(s, {"course": "MATH 1ZA3", "title": "Quiz 9", "mark": 1, "out_of": 2})
        ingest_ok(s, "avenue", [item("1")])
        ingest_ok(s, "avenue", [])
        before = db_dump(s)
        sid = {i["id"]: i for i in get_items(s)}[rid]["source_id"]
        assert ingest(s, "manual", [{"source_id": sid, "title": "x", "mark": 0}]) == 400
        assert ingest(s, "manual", [], status="ok") == 400
        assert db_dump(s) == before
        r = {i["id"]: i for i in get_items(s)}[rid]
        assert not r["missing"] and (r["title"], r["mark"]) == ("Quiz 9", 1), r


# ---- Spec MCT-001 Step 1: sources/ package, HTML helpers, childsmath and Simple Syllabus port ----
# AC57: one Python test for each test_extension.js case, with the same fixtures and expected values.

PY_COURSE = "Math 1B03 F26"
PY_WITH_ANSWERS = ["(with", "answers", ", and", "marks", ")"]
PY_ADMIN_LINES = [
    "Student administration",
    "Assignment #4", "(Due date: 11:59pm on Tuesday October 20)", "3/8",
    "Matlab Lab #2", "(Due date: 9:00am on Monday November 2)", "0/4",
    "Assignment #1", "(Due date: 11:59pm on Tuesday September 22)", "5/8", *PY_WITH_ANSWERS,
    "Assignment #2", "(Due date: 12:30pm on Friday October 2)", "8/8",
    "Assignment #5", "0/8",
]
PY_MARKS_LINES = [
    "Marks",
    "Assignment #1:", "7/8",
    "Assignment #2:", "12.5/15",
    "Assignment #4:", "Marks for the class not posted yet.",
    "Test #1 Mark:", "31/40",
    "Subject:", "Send",
]
# Live 0.1.2 bug: an expired childsmath session serves its login page (HTTP 200) for student_admin.php.
PY_CM_LOGIN_PAGE = ["Childsmath", "Welcome to the McMaster Mathematics online system", "MacID login",
                    "Please sign in with your MacID to continue."]
PY_CM_ADMIN_PAGE = ["Student Admin Page", "smithj", "Log Out", "Your Courses:", "Math 1B03 F26",
                    "Assignment #1", "(Due date: 11:59pm on Tuesday September 22)", "0/8"]


def py_items():
    from sources import parse

    return parse.childsmath_items(PY_ADMIN_LINES, PY_COURSE)


def py_by_title(items):
    return {i["title"]: i for i in items}


def py_marked():
    from sources import parse

    return py_by_title(parse.apply_marks(py_items(), parse.parse_marks(PY_MARKS_LINES)))


# AC25 — childsmath items: titles, course label, unique stable source_id
def test_py_childsmath_items_ids():
    items = py_items()
    assert [i["title"] for i in items] == ["Assignment #4", "Matlab Lab #2", "Assignment #1", "Assignment #2", "Assignment #5"]
    assert all(i["course"] == PY_COURSE for i in items), items
    ids = [i["source_id"] for i in items]
    assert len(set(ids)) == len(ids), f"source_id not unique: {ids}"
    assert [i["source_id"] for i in py_items()] == ids, "source_id not stable across runs"


# AC25 — due date and time when the line shows one, none otherwise
def test_py_childsmath_due():
    t = py_by_title(py_items())
    assert t["Assignment #4"]["due"] == "2026-10-20T23:59"
    assert t["Matlab Lab #2"]["due"] == "2026-11-02T09:00"
    assert t["Assignment #2"]["due"] == "2026-10-02T12:30"
    assert not t["Assignment #5"]["due"], t["Assignment #5"]


# AC59 — progress value kept as-is
def test_py_childsmath_progress():
    t = py_by_title(py_items())
    assert t["Assignment #4"]["progress"] == "3/8"
    assert t["Matlab Lab #2"]["progress"] == "0/4"


# AC60 — "(with answers, and marks)" marks the item closed
def test_py_childsmath_closed():
    t = py_by_title(py_items())
    assert t["Assignment #1"].get("closed") is True
    assert not t["Assignment #4"].get("closed")
    assert not t["Assignment #2"].get("closed")


# AC70 — done = closed, or progress a/b with a = b
def test_py_childsmath_done():
    t = py_by_title(py_items())
    assert t["Assignment #1"].get("done") is True, "closed (5/8) not done"
    assert t["Assignment #2"].get("done") is True, "8/8 not done"
    assert not t["Assignment #4"].get("done"), "3/8 done"
    assert not t["Matlab Lab #2"].get("done"), "0/4 done"
    assert not t["Assignment #5"].get("done"), "0/8 done"


# AC69 — due_date("11:59pm on Tuesday October 20", "F26") is 2026-10-20 23:59
def test_py_childsmath_due_date():
    from sources import parse

    assert parse.due_date("11:59pm on Tuesday October 20", "F26") == "2026-10-20T23:59"
    assert parse.due_date("9:00am on Monday November 2", "F26") == "2026-11-02T09:00"
    assert parse.due_date("12:30pm on Friday October 2", "F26") == "2026-10-02T12:30"


# Session default — term letter and two digits give year 20yy (W27 -> 2027)
def test_py_childsmath_term_year():
    from sources import parse

    assert parse.due_date("11:59pm on Tuesday March 2", "Math 1B03 W27") == "2027-03-02T23:59"
    assert parse.due_date("12:00am on Monday May 3", "S27") == "2027-05-03T00:00"


# AC71 — marks-page label matched by normalized title; a/b (decimals) gives mark/out_of
def test_py_childsmath_marks_match():
    t = py_marked()
    assert [t["Assignment #1"]["mark"], t["Assignment #1"]["out_of"]] == [7, 8]
    assert [t["Assignment #2"]["mark"], t["Assignment #2"]["out_of"]] == [12.5, 15]


# AC76 — "Marks for the class not posted yet." sets no mark (no key, which would overwrite the stored mark)
def test_py_childsmath_not_posted():
    from sources import parse

    entry = next((m for m in parse.parse_marks(PY_MARKS_LINES) if "Assignment #4" in m["label"]), None)
    assert entry, "no entry for the not-posted label"
    assert "mark" not in entry, entry
    it = py_marked()["Assignment #4"]
    assert "mark" not in it, f"item carries a mark key, which would overwrite the stored mark: {it}"


# AC71 — only label lines followed by a/b or "not posted" become marks
def test_py_childsmath_mark_lines():
    from sources import parse

    labels = [m["label"] for m in parse.parse_marks(PY_MARKS_LINES)]
    assert len(labels) == 4, labels
    assert not any("Subject" in l for l in labels), f"email form parsed as a mark: {labels}"


# AC77 — an unmatched "Test #N Mark:" creates a new test item with no due
def test_py_childsmath_new_test_item():
    from sources import parse

    items = parse.apply_marks(py_items(), parse.parse_marks(PY_MARKS_LINES))
    t = py_by_title(items).get("Test #1")
    assert t, f"no Test #1 item in {[i['title'] for i in items]}"
    assert t["kind"] == "test"
    assert not t.get("due"), t
    assert [t["mark"], t["out_of"]] == [31, 40]
    assert t["course"] == PY_COURSE
    assert len({i["source_id"] for i in items}) == len(items), "new item reuses a source_id"


# Bug 2 — the childsmath course label is the last course-label line before the first item title
def test_py_bug2_label():
    from sources import parse

    lines = ["Your Courses:", "Math 1A03/1ZA3 F26", "Math 1B03 F26", "Math 1B03 F26",
             "Assignment #1", "(Due date: 11:59pm on Tuesday September 22)", "0/8",
             "Assignment #2", "(Due date: 11:59pm on Tuesday October 6)", "2/8"]
    items = parse.childsmath_items(lines)
    assert [i["title"] for i in items] == ["Assignment #1", "Assignment #2"]
    assert all(i["course"] == "Math 1B03 F26" for i in items), items
    assert items[0]["due"] == "2026-09-22T23:59"


# Bug 2 — two childsmath areas with the same titles give distinct source_ids
def test_py_bug2_two_areas():
    from sources import parse

    def area(label):
        return parse.childsmath_items(["Your Courses:", label, "Assignment #1", "0/8", "Assignment #2", "0/8"])

    ids = [i["source_id"] for i in area("Math 1B03 F26") + area("Math 1ZA3 F26")]
    assert len(set(ids)) == 4, f"source_ids collide: {ids}"


# Bug — the childsmath login page served as 200 is recognised as logged out
def test_py_childsmath_login_page():
    from sources import parse

    assert parse.childsmath_logged_out(PY_CM_LOGIN_PAGE) is True
    assert parse.childsmath_logged_out([" MacID Login "]) is True, "whitespace and case"


# Bug — the childsmath admin page, also without a course label, is not logged out
def test_py_childsmath_admin_not_logged_out():
    from sources import parse

    assert parse.childsmath_logged_out(PY_CM_ADMIN_PAGE) is False
    assert parse.childsmath_logged_out(["Student Admin Page", "smithj", "Log Out", "Your Courses:"]) is False
    # An admin page that mentions MacID is still the admin page.
    assert parse.childsmath_logged_out(["Student Admin Page", "Log Out", "Your MacID: smithj"]) is False
    assert parse.childsmath_logged_out([]) is False, "an empty page is not evidence of a login page"


# AC55 — ss_categories: % rows become {name, weights: [raw strings]}; other rows dropped
def test_py_ss_categories():
    from sources import parse

    rows = [
        ["Component", "Scheme A", "Scheme B"],
        ["Term Test 1", "10%", "15%"],
        ["Final Exam", "40-55%**", "45%"],
        ["Notes", "see the policy below"],
    ]
    assert parse.ss_categories(rows) == [
        {"name": "Term Test 1", "weights": ["10%", "15%"]},
        {"name": "Final Exam", "weights": ["40-55%**", "45%"]},
    ]


# Live bug — only percent-token cells are weights; a sentence that mentions % is dropped
def test_py_ss_categories_pct_cells():
    from sources import parse

    rows = [
        ["Prelab Quizzes", "Each prelab quiz is graded within the Stemble platform and worth 1.5 % of your final grade."],
        ["Labs", "1.5 %", "see notes"],
        ["Bonus", "0-5%**"],
        ["Final Exam", "40-55%**", "45%"],
        ["Assignments", "10%"],
    ]
    assert parse.ss_categories(rows) == [
        {"name": "Labs", "weights": ["1.5 %"]},
        {"name": "Bonus", "weights": ["0-5%**"]},
        {"name": "Final Exam", "weights": ["40-55%**", "45%"]},
        {"name": "Assignments", "weights": ["10%"]},
    ]


# AC54 — ss_code: doc code from the sso-redirect URL, "/doc/" stripped
def test_py_ss_code():
    from sources import parse

    base = "https://mcmaster.simplesyllabusca.com/en-US/sso-redirect?doc_url="
    assert parse.ss_code(base + "/doc/abc123XYZ") == "abc123XYZ"
    assert parse.ss_code(base + "%2Fdoc%2Fq9w8e7") == "q9w8e7"
    assert not parse.ss_code("https://mcmaster.simplesyllabusca.com/ui/lti-login"), "code from a URL without doc_url"


# Fix — ss_code: doc code from a direct Simple Syllabus doc link (MATH 1B03 outline)
def test_py_ss_code_direct():
    from sources import parse

    assert parse.ss_code("https://mcmaster.simplesyllabusca.com/en-US/doc/l42gfm2l4/Fall-2026-MATH-1B03-C02-CLEMENE-Linear-Algebra-I") == "l42gfm2l4"
    assert parse.ss_code("https://mcmaster.simplesyllabusca.com/doc/abc123") == "abc123"
    assert not parse.ss_code("https://example.com/en-US/doc/l42gfm2l4/x"), "doc path on another host is not a Simple Syllabus doc"
    assert not parse.ss_code("/d2l/common/dialogs/quickLink/quickLink.d2l?ou=1&type=lti"), "a relative Avenue link has no doc code"


# Quick — ss_doc_codes: Simple Syllabus doc codes from page links (MATH 1A03 outline on childsmath)
def test_py_ss_doc_codes():
    from sources import parse

    assert parse.ss_doc_codes([
        "https://www.childsmath.ca/childsa/forms/1zStuff/student_admin.php",
        "https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1A03",
        "https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1A03#grading",
        "mailto:someone@mcmaster.ca",
        "not a url",
    ]) == ["zz99abc"]
    assert parse.ss_doc_codes([]) == []


# AC54 — tool_launch_path: escaped toolLaunch path found in componentLaunch HTML, &amp; unescaped
def test_py_tool_launch_path():
    from sources import parse

    html = "<html><script>var x = \"/d2l/home\"; launch('/d2l/le/lti/123/toolLaunch/45/678?resourceCode=MCM-SS-1&amp;ou=123');</script></html>"
    assert parse.tool_launch_path(html) == "/d2l/le/lti/123/toolLaunch/45/678?resourceCode=MCM-SS-1&ou=123"
    assert not parse.tool_launch_path("<html><body>no launch here</body></html>")


# AC25 — text_lines gives the trimmed, non-empty text nodes under <body>, as textLines() with DOMParser
def test_html_text_lines():
    from sources import html, parse

    page = """<!DOCTYPE html><html><head><title>Student admin</title>
      <script>var t = "head script";</script><style>p { color: red }</style></head>
      <body><h1>Student&nbsp;Admin Page</h1><!-- note -->
      <p>Math 1B03 F26</p>
      <p><b>Assignment #4</b><br>(Due date: 11:59pm on Tuesday October 20)<br/>  3/8  </p>
      <p>Tom &amp; Jerry &lt;3</p><p>a < b</p><p>one<!-- c -->two</p>
      <img src="x.png"><script>var s = 1;</script></body></html>"""
    assert html.text_lines(page) == [
        "Student\xa0Admin Page", "Math 1B03 F26", "Assignment #4",
        "(Due date: 11:59pm on Tuesday October 20)", "3/8", "Tom & Jerry <3", "a < b", "one", "two",
        "var s = 1;",  # a script in <body> is a text node for the DOM TreeWalker too
    ]
    assert html.text_lines("Your Courses:<p>Math 1B03 F26</p>") == ["Your Courses:", "Math 1B03 F26"], "no <body> tag"
    assert html.text_lines("<head><title>only head</title></head>") == []
    lines = html.text_lines(page)
    assert parse.childsmath_label(lines) == "Math 1B03 F26"
    assert parse.childsmath_items(lines)[0]["due"] == "2026-10-20T23:59"


# AC28 — links resolves each <a href> against the page URL, as a.href does
def test_html_links():
    from sources import html, parse

    url = "https://www.childsmath.ca/childsa/forms/1zStuff/announce.php"
    page = """<body><a href="student_admin.php">admin</a><a href=" ../main_intro.php ">main</a>
      <a name="top">no href</a><a href="/childsa/x.php?a=1&amp;b=2">x</a>
      <a href="https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1A03">outline</a>
      <A HREF="mailto:someone@mcmaster.ca">mail</A><a href="">self</a></body>"""
    got = html.links(page, url)
    assert got == [
        "https://www.childsmath.ca/childsa/forms/1zStuff/student_admin.php",
        "https://www.childsmath.ca/childsa/forms/main_intro.php",
        "https://www.childsmath.ca/childsa/x.php?a=1&b=2",
        "https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1A03",
        "mailto:someone@mcmaster.ca",
        url,
    ], got
    assert parse.ss_doc_codes(got) == ["zz99abc"]


# AC55 — table_rows gives the th and td text of each `table tr`, as textContent does
def test_html_table_rows():
    from sources import html, parse

    page = """<p>Grading</p><tr><td>not in a table</td></tr>
      <table><thead><tr><th>Component</th><th>Scheme&nbsp;A</th></tr></thead>
      <tbody><tr><td><b>Term</b> Test 1</td><td>10%</td></tr>
      <tr><td>Final Exam<td>40-55%**<tr><td>Labs &amp; quizzes</td><td>1.5 %</td></tr>
      <tr><td>Bonus<table><tr><td>inner</td></tr></table></td><td>0-5%**</td></tr></tbody></table>
      <table><td>implied row</td><td>5%</td></table>"""
    rows = html.table_rows(page)
    assert rows == [
        ["Component", "Scheme\xa0A"],
        ["Term Test 1", "10%"],
        ["Final Exam", "40-55%**"],
        ["Labs & quizzes", "1.5 %"],
        ["Bonusinner", "0-5%**"],
        ["inner"],
        ["implied row", "5%"],
    ], rows
    assert parse.ss_categories(rows)[0] == {"name": "Term Test 1", "weights": ["10%"]}


# AC26, AC37 — first_form gives the first form, its action resolved against the page URL, and its input[name] fields
def test_html_first_form():
    from sources import html

    url = "https://login.microsoftonline.com/tenant/saml2"
    page = """<input name="outside" value="no"><body onload="document.forms[0].submit()">
      <FORM method="POST" action="https://avenue.mcmaster.ca/simplesaml/module.php/saml/sp/saml2-acs.php/avenue">
      <input type="hidden" name="SAMLResponse" value="fake-saml">
      <input type="hidden" name="RelayState" value="a&amp;b"/><input type="submit" value="Go">
      <input name="empty"></FORM><form action="/second"><input name="no" value="x"></form></body>"""
    form = html.first_form(page, url)
    assert form == {
        "action": "https://avenue.mcmaster.ca/simplesaml/module.php/saml/sp/saml2-acs.php/avenue",
        "method": "post",
        "fields": [("SAMLResponse", "fake-saml"), ("RelayState", "a&b"), ("empty", "")],
    }, form
    rel = html.first_form('<form action="../ltiLaunch"><input name="id_token" value="fake-t"></form>',
                          "https://avenue.cllmcmaster.ca/d2l/le/lti/1/toolLaunch")
    assert rel["action"] == "https://avenue.cllmcmaster.ca/d2l/le/lti/ltiLaunch" and rel["method"] == "get", rel
    assert html.first_form("<form><input name=a></form>", url)["action"] == url, "a form with no action posts to the page URL"
    assert html.first_form("<p>no form</p>", url) is None


# AC1 — the sources/ package imports only the Python standard library
def test_sources_stdlib_only():
    import ast

    files = sorted((ROOT / "sources").glob("*.py"))
    assert files and (ROOT / "sources" / "__init__.py") in files, files
    bad = []
    for f in files:
        for node in ast.walk(ast.parse(f.read_text(), str(f))):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            else:
                continue
            bad += [f"{f.name}: {n}" for n in names if n.split(".")[0] not in sys.stdlib_module_names]
    assert not bad, f"non-stdlib imports: {bad}"

# ---- Spec MCT-001 Step 2: Avenue and Crowdmark port, and a differential check against parse.js ----
# AC57: one Python test for each test_extension.js case, with the same fixtures and expected values.

PY_AVENUE = {
    "folders": [
        {"Id": 11, "Name": "Assignment 1", "DueDate": "2026-10-01T03:59:00.000Z", "GradeItemId": 101, "Assessment": {"ScoreDenominator": 20}},
        {"Id": 12, "Name": "Assignment 2", "DueDate": "2026-10-15T03:59:00.000Z", "GradeItemId": 102, "Assessment": {"ScoreDenominator": 20}},
        {"Id": 13, "Name": "Lab Report", "DueDate": None, "GradeItemId": None, "Assessment": {"ScoreDenominator": 10}},
    ],
    "subs": {
        11: [{"Status": 2, "Submissions": [{"SubmissionDate": "2026-09-30T20:00:00.000Z"}], "Feedback": {"Score": 18, "IsGraded": True}, "CompletionDate": None}],
        12: [{"Status": 1, "Submissions": [{"SubmissionDate": "2026-10-14T20:00:00.000Z"}], "Feedback": {"Score": 5, "IsGraded": False}, "CompletionDate": None}],
        13: [{"Status": 0, "Submissions": [], "Feedback": None, "CompletionDate": None}],
    },
    "quizzes": [
        {"QuizId": 501, "Name": "Quiz 1", "DueDate": "2026-10-05T03:59:00.000Z", "GradeItemId": 201},
        {"QuizId": 502, "Name": "Quiz 2 - Kinetics", "DueDate": "2026-10-12T03:59:00.000Z", "GradeItemId": None},
        {"QuizId": 504, "Name": "Quiz 4", "DueDate": None, "GradeItemId": 204},
    ],
    "grades": [
        {"Id": 101, "Name": "Assignment 1", "MaxPoints": 20, "Weight": 5, "GradeType": "Numeric"},
        {"Id": 102, "Name": "Assignment 2", "MaxPoints": 20, "Weight": 5, "GradeType": "Numeric"},
        {"Id": 201, "Name": "Quiz 1", "MaxPoints": 10, "Weight": 2, "GradeType": "Numeric"},
        {"Id": 202, "Name": "Quiz 2: Kinetics", "MaxPoints": 10, "Weight": 2, "GradeType": "Numeric"},
        {"Id": 204, "Name": "Quiz 4 (practice)", "MaxPoints": 10, "Weight": 0, "GradeType": "Numeric"},
        {"Id": 206, "Name": "Quiz 4", "MaxPoints": 10, "Weight": 3, "GradeType": "Numeric"},
        {"Id": 301, "Name": "Participation Bonus", "MaxPoints": 5, "Weight": 1, "GradeType": "Numeric"},
        {"Id": 302, "Name": "Midterm", "MaxPoints": 50, "Weight": 25, "GradeType": "Numeric"},
    ],
    "values": [
        {"GradeObjectIdentifier": "101", "GradeObjectName": "Assignment 1", "GradeObjectTypeName": "Numeric", "PointsNumerator": 17, "PointsDenominator": 20},
        {"GradeObjectIdentifier": "102", "GradeObjectName": "Assignment 2", "GradeObjectTypeName": "Numeric", "PointsNumerator": 15, "PointsDenominator": 20},
        {"GradeObjectIdentifier": "201", "GradeObjectName": "Quiz 1", "GradeObjectTypeName": "Numeric", "PointsNumerator": 8, "PointsDenominator": 10},
        {"GradeObjectIdentifier": "202", "GradeObjectName": "Quiz 2: Kinetics", "GradeObjectTypeName": "Numeric", "PointsNumerator": 9, "PointsDenominator": 10},
        {"GradeObjectIdentifier": "206", "GradeObjectName": "Quiz 4", "GradeObjectTypeName": "Numeric", "PointsNumerator": 7, "PointsDenominator": 10},
        {"GradeObjectIdentifier": "302", "GradeObjectName": "Midterm", "GradeObjectTypeName": "Numeric", "PointsNumerator": 41, "PointsDenominator": 50},
        {"GradeObjectIdentifier": "9001", "GradeObjectName": "Online Homework", "GradeObjectTypeName": "Category", "PointsNumerator": 45, "PointsDenominator": 50},
    ],
}
# Bug 1: a Fall 2026 course with old dropbox and quiz rows from a copied course shell.
PY_AVENUE_OLD_ROWS = {
    "code": "MATH_1B03_x_2269",
    "folders": [
        {"Id": 71, "Name": "Old Assignment 1", "DueDate": "2024-10-29T03:59:00.000Z", "GradeItemId": None, "Assessment": {"ScoreDenominator": 10}},
        {"Id": 72, "Name": "Old Assignment 2", "DueDate": "2024-12-07T04:59:00.000Z", "GradeItemId": None, "Assessment": {"ScoreDenominator": 10}},
        {"Id": 73, "Name": "Assignment 1", "DueDate": "2026-10-01T03:59:00.000Z", "GradeItemId": None, "Assessment": {"ScoreDenominator": 10}},
        {"Id": 74, "Name": "Reflection", "DueDate": None, "GradeItemId": None, "Assessment": {"ScoreDenominator": 5}},
    ],
    "subs": {71: [], 72: [], 73: [], 74: []},
    "quizzes": [{"QuizId": 81, "Name": "Old Quiz", "DueDate": "2025-03-01T03:59:00.000Z", "GradeItemId": None}],
}
PY_AVENUE_SANDBOX = {
    "code": "SANDBOX_TEST_2263",
    "folders": [{"Id": 75, "Name": "Old Sandbox Task", "DueDate": "2019-01-01T00:00:00.000Z", "GradeItemId": None, "Assessment": {"ScoreDenominator": 1}}],
    "subs": {75: []},
}
PY_AVENUE_MARKED = {
    "grades": [{"Id": 601, "Name": "Lab 1: Excel Exercises", "MaxPoints": 1, "GradeType": "Numeric"},
               {"Id": 602, "Name": "Lab 2", "MaxPoints": 5, "GradeType": "Numeric"},
               {"Id": 603, "Name": "Lab 3", "MaxPoints": 5, "GradeType": "Numeric"}],
    "values": [{"GradeObjectIdentifier": "601", "GradeObjectTypeName": "Numeric", "PointsNumerator": 1, "PointsDenominator": 1},
               {"GradeObjectIdentifier": "602", "GradeObjectTypeName": "Numeric", "PointsNumerator": 0, "PointsDenominator": 5}],
}
PY_AVENUE_TEXT_GRADES = {
    "grades": [
        {"Id": 701, "Name": "Lab Room", "MaxPoints": None, "GradeType": "Text"},
        {"Id": 702, "Name": "Lab Section", "MaxPoints": None, "GradeType": "Text"},
        {"Id": 703, "Name": "Lab Bench Number", "MaxPoints": None, "GradeType": "Text"},
        {"Id": 704, "Name": "Test 1 Room", "MaxPoints": None, "GradeType": "Text"},
        {"Id": 705, "Name": "Lab 1", "MaxPoints": 10, "GradeType": "Numeric"},
    ],
    "values": [
        {"GradeObjectIdentifier": "701", "GradeObjectName": "Lab Room", "GradeObjectTypeName": "Text", "DisplayedGrade": "ABB 102"},
        {"GradeObjectIdentifier": "702", "GradeObjectName": "Lab Section", "GradeObjectTypeName": "Text", "DisplayedGrade": "L07"},
        {"GradeObjectIdentifier": "703", "GradeObjectName": "Lab Bench Number", "GradeObjectTypeName": "Text", "DisplayedGrade": "14"},
    ],
}
PY_CM_ASSIGNMENTS = {
    "data": [
        {"id": "a1", "type": "assignments", "attributes": {"due": "2026-10-09T03:59:00Z", "submitted-at": "2026-10-08T22:00:00Z", "marks-sent-at": "2026-10-12T15:00:00Z", "normalized-points": 0.79},
         "relationships": {"exam-master": {"data": {"id": "em1", "type": "exam-masters"}}}},
        {"id": "a2", "type": "assignments", "attributes": {"due": "2026-10-16T03:59:00Z", "submitted-at": "2026-10-15T22:00:00Z", "marks-sent-at": None, "normalized-points": None},
         "relationships": {"exam-master": {"data": {"id": "em2", "type": "exam-masters"}}}},
        {"id": "a3", "type": "assignments", "attributes": {"due": "2026-10-23T03:59:00Z", "submitted-at": None, "marks-sent-at": None, "normalized-points": None},
         "relationships": {"exam-master": {"data": {"id": "em3", "type": "exam-masters"}}}},
    ],
    "included": [
        {"id": "em1", "type": "exam-masters", "attributes": {"title": "Assignment 3", "total-points": 24}},
        {"id": "em2", "type": "exam-masters", "attributes": {"title": "Assignment 4", "total-points": 30}},
        {"id": "em3", "type": "exam-masters", "attributes": {"title": "Assignment 5", "total-points": 30}},
    ],
}
PY_CM_RESULTS = {
    "a1": {"data": {"id": "a1", "type": "results", "attributes": {"marked": True, "total": 20, "total-after-penalty": 19}},
           "included": [{"id": "em1", "type": "exam-masters", "attributes": {"title": "Assignment 3", "total-points": 24}}]},
}


def py_avenue():
    """avenue_items() of a JSON copy of PY_AVENUE, as avenueItems(JSON.parse(JSON.stringify(AVENUE)))."""
    from sources import parse

    return parse.avenue_items(json.loads(json.dumps(PY_AVENUE)))


def py_by_sid(items):
    return {i["source_id"]: i for i in items}


def py_cm(total, points=None):
    """One Crowdmark assignment with marks sent; points None leaves total-points absent."""
    from sources import parse

    master = {"title": "A1"} if points is None else {"title": "A1", "total-points": points}
    return parse.crowdmark_items(
        {"data": [{"id": "a1", "attributes": {"marks-sent-at": "2026-10-12T15:00:00Z"}, "relationships": {"exam-master": {"data": {"id": "em1"}}}}],
         "included": [{"id": "em1", "attributes": master}]},
        {"a1": {"data": {"attributes": {"total-after-penalty": total}}}})[0]


# AC23 — dropbox folders: dropbox:<Id>, title, due, out_of, done from submissions, graded mark
def test_py_avenue_dropbox():
    a = py_by_sid(py_avenue()["items"])
    d11 = a.get("dropbox:11")
    assert d11, f"no dropbox:11 in {list(a)}"
    assert [d11["title"], d11["due"], d11["out_of"], d11["done"], d11["mark"]] == ["Assignment 1", "2026-10-01T03:59:00.000Z", 20, True, 18]
    assert a["dropbox:12"]["done"] is True, "submitted but ungraded folder not done"
    assert not a["dropbox:13"]["done"], "folder with no submissions is done"
    assert a["dropbox:13"].get("mark") is None, f"ungraded folder has mark {a['dropbox:13'].get('mark')}"


# AC66 + AC65 — gradebook items: grade:<Id>, title = Name, out_of = MaxPoints, a Numeric value gives the mark
def test_py_avenue_gradebook():
    a = py_by_sid(py_avenue()["items"])
    assert "grade:301" in a and "grade:302" in a, f"missing grade:301/302 in {list(a)}"
    assert [a["grade:301"]["title"], a["grade:301"]["out_of"]] == ["Participation Bonus", 5]
    assert a["grade:301"].get("mark") is None, "mark without a grade value"
    assert [a["grade:302"]["title"], a["grade:302"]["mark"], a["grade:302"]["out_of"]] == ["Midterm", 41, 50]


# AC67 — a gradebook item with a folder GradeItemId joins the dropbox row; its mark fills only an empty mark
def test_py_avenue_folder_grade_join():
    a = py_by_sid(py_avenue()["items"])
    assert "grade:101" not in a and "grade:102" not in a, "gradebook item emitted beside its dropbox row"
    assert a["dropbox:11"]["mark"] == 18, "gradebook mark replaced the dropbox feedback mark"
    assert a["dropbox:12"]["mark"] == 15, "empty dropbox mark not filled from the gradebook"


# AC68 — quizzes: quiz:<QuizId>, title = Name, due = DueDate
def test_py_avenue_quizzes():
    a = py_by_sid(py_avenue()["items"])
    assert all(k in a for k in ("quiz:501", "quiz:502", "quiz:504")), f"quiz rows missing in {list(a)}"
    assert [a["quiz:501"]["title"], a["quiz:501"]["due"]] == ["Quiz 1", "2026-10-05T03:59:00.000Z"]
    assert [a["quiz:502"]["title"], a["quiz:502"]["due"]] == ["Quiz 2 - Kinetics", "2026-10-12T03:59:00.000Z"]


# AC79 + AC81 — quiz to gradebook by GradeItemId, title only when it is null; merged, the mark fills, done follows the mark
def test_py_avenue_quiz_grade_match():
    a = py_by_sid(py_avenue()["items"])
    for sid in ("grade:201", "grade:202", "grade:204"):
        assert sid not in a, f"{sid} emitted beside its quiz row"
    assert [a["quiz:501"]["mark"], a["quiz:501"]["out_of"], a["quiz:501"]["done"]] == [8, 10, True], "linked by GradeItemId"
    assert [a["quiz:502"]["mark"], a["quiz:502"]["out_of"], a["quiz:502"]["done"]] == [9, 10, True], "linked by normalized title"
    assert not a["quiz:504"]["done"] and a["quiz:504"].get("mark") is None, "quiz 4 links to ungraded 204, not same-titled 206"
    assert [a.get("grade:206", {}).get("mark")] == [7], "unmatched gradebook item 206 not emitted per AC66"


# AC72 + AC75 — a Category grade value makes no item; it is recorded in category_marks (percent)
def test_py_avenue_category_marks():
    r = py_avenue()
    assert not any(re.search("online homework", i["title"], re.I) or "9001" in i["source_id"] for i in r["items"]), "item made for a Category value"
    assert r["category_marks"] == [{"name": "Online Homework", "value": 90}]
    assert isinstance(r["category_marks"][0]["value"], int), "90.0 in place of the JSON number 90"


# AC52 — Avenue items never carry the gradebook Weight
def test_py_avenue_no_weight():
    for i in py_avenue()["items"]:
        assert "weight" not in i and "Weight" not in i, f"weight on {i['source_id']}"


# Bug 1 — term_start: the Avenue Code suffix 2yyT gives the term start (9 Fall Sep 1, 1 Winter Jan 1, 5 Spring May 1)
def test_py_bug1_term_start():
    from sources import parse

    assert parse.term_start("MATH_1B03_x_2269") == "2026-09-01"
    assert parse.term_start("CHEM_1A03_abc_2271") == "2027-01-01"
    assert parse.term_start("PHYSICS_1C03_y_2265") == "2026-05-01"
    assert not parse.term_start("Sandbox course"), "term from a code with no term suffix"
    assert not parse.term_start("SANDBOX_TEST_2263"), "term from suffix digit 3 (only 1, 5, 9 are terms)"
    assert not parse.term_start("MATH_1B03"), "term from a code with no suffix"
    assert not parse.term_start("MATH_1B03_x_2269\n"), "JavaScript $ does not match before a final newline"


# Bug 1 — avenue_items drops items due before the term start; items without a due are kept
def test_py_bug1_drop_before_term():
    from sources import parse

    r = parse.avenue_items(PY_AVENUE_OLD_ROWS)
    assert sorted(i["source_id"] for i in r["items"]) == ["dropbox:73", "dropbox:74"]


# AC85 — a Code with no _YYYT term suffix skips nothing
def test_py_avenue_no_term_suffix():
    from sources import parse

    r = parse.avenue_items(PY_AVENUE_SANDBOX)
    assert [i["source_id"] for i in r["items"]] == ["dropbox:75"]


# Bug 3 — any Avenue item with a mark is done (gradebook 1/1 and 0/5)
def test_py_bug3_marked_done():
    from sources import parse

    a = py_by_sid(parse.avenue_items(PY_AVENUE_MARKED)["items"])
    assert a["grade:601"]["done"] is True, "1/1 not done"
    assert a["grade:602"]["done"] is True, "0/5 (a mark of zero) not done"
    assert not a["grade:603"]["done"], "unmarked item done"


# Bug 7 — Text gradebook items are not items; they come back as course_info [{name, value}]
def test_py_bug7_course_info():
    from sources import parse

    r = parse.avenue_items(PY_AVENUE_TEXT_GRADES)
    assert [i["source_id"] for i in r["items"]] == ["grade:705"]
    assert r["course_info"] == [
        {"name": "Lab Room", "value": "ABB 102"}, {"name": "Lab Section", "value": "L07"},
        {"name": "Lab Bench Number", "value": "14"}, {"name": "Test 1 Room", "value": ""}]
    assert r["category_marks"] == []


# AC24 — Crowdmark: title from exam-master, due, done = submitted-at, mark/out_of from results
def test_py_crowdmark_items():
    from sources import parse

    items = parse.crowdmark_items(PY_CM_ASSIGNMENTS, PY_CM_RESULTS)
    t = py_by_title(items)
    assert [i["title"] for i in items] == ["Assignment 3", "Assignment 4", "Assignment 5"]
    a3 = t["Assignment 3"]
    assert [a3["due"], a3["done"], a3["mark"], a3["out_of"]] == ["2026-10-09T03:59:00Z", True, 19, 24]
    assert t["Assignment 4"]["done"] is True
    assert t["Assignment 4"].get("mark") is None, "mark without marks-sent-at"
    assert not t["Assignment 5"]["done"] and t["Assignment 5"].get("mark") is None
    assert len({i["source_id"] for i in items}) == 3, "source_id not unique"


# Live bug — Crowdmark sends totals as strings: mark/out_of become numbers; blank or junk become None
def test_py_crowdmark_string_totals():
    assert [py_cm("19.5", "24")["mark"], py_cm("19.5", "24")["out_of"]] == [19.5, 24]
    assert isinstance(py_cm("19.5", "24")["out_of"], int), "24.0 in place of the JSON number 24"
    assert [py_cm("", "abc")["mark"], py_cm("", "abc")["out_of"]] == [None, None]
    assert [py_cm(None)["mark"], py_cm(None)["out_of"]] == [None, None], "missing is not 0"


# AC24, AC29, AC57, spec 0001 AC76 — the Python port gives the same JSON as parse.js in node, key presence included
PY_NODE_RUNNER = r"""
const P = require('./extension/parse.js');
let input = '';
process.stdin.on('data', (d) => { input += d; });
process.stdin.on('end', () => {
  const out = JSON.parse(input).map(([fn, args]) => P[fn](...args));
  process.stdout.write(JSON.stringify(out));
});
"""


def test_py_parse_matches_node():
    from sources import parse

    node = shutil.which("node")
    assert node, "node not found on PATH (needed for the differential check against parse.js)"
    # Edge cases for key presence and JavaScript value rules, in addition to the fixtures of the tests above.
    avenue_edges = {
        "code": "CHEM_1A03_abc_2271",
        "folders": [
            {"Id": 91, "DueDate": "2027-01-01", "Assessment": None},  # no Name; a date with no time is UTC
            {"Id": 92, "Name": "Offset", "DueDate": "2027-01-02T00:30:00+05:00", "GradeItemId": 801},
            {"Id": 93, "Name": "Local", "DueDate": "2027-01-01T00:00:00", "Assessment": {}},
            {"Id": 94, "Name": "Bad date", "DueDate": "not a date", "GradeItemId": None},
            {"Id": "95", "Name": "Text id", "DueDate": "", "GradeItemId": 802},
        ],
        "subs": {"91": None, "92": [{"Submissions": None, "Feedback": {"IsGraded": True}}], "95": [{"Submissions": "x"}]},
        "quizzes": [{"QuizId": 96, "Name": "Quiz_5!", "DueDate": "2026-12-31T23:59:59.999Z"},
                    {"QuizId": 97, "Name": "Quiz 6", "GradeItemId": "803"}],
        "grades": [{"Id": 801, "Name": "Offset"}, {"Id": 802, "Name": "Text id", "MaxPoints": 3, "GradeType": None},
                   {"Id": "803", "Name": "Quiz 6", "MaxPoints": 4}, {"Id": 804, "Name": "Quiz 5", "GradeType": "Numeric"},
                   {"Id": 806, "MaxPoints": 2},  # no Name; after 804, so the title search of quiz 96 stops before it
                   {"Id": 805, "Name": "Pass/Fail", "GradeType": "PassFail"}],
        "values": [{"GradeObjectIdentifier": 801, "PointsDenominator": 8},
                   {"GradeObjectIdentifier": "802", "PointsNumerator": None, "PointsDenominator": 3},
                   {"GradeObjectIdentifier": "804", "PointsNumerator": 2.5, "PointsDenominator": 5},
                   {"GradeObjectIdentifier": "805", "DisplayedGrade": 0},
                   {"GradeObjectTypeName": "Category", "GradeObjectName": "Labs", "PointsNumerator": 1, "PointsDenominator": 3},
                   {"GradeObjectTypeName": "Category", "GradeObjectName": "Empty", "PointsDenominator": 0},
                   {"GradeObjectTypeName": "Category", "PointsDenominator": 4}],
    }
    crowdmark_edges = {
        "data": [
            {"id": "b1", "attributes": {"marks-sent-at": "x", "submitted-at": ""}, "relationships": {"exam-master": {"data": {"id": "em9"}}}},
            {"id": "b2", "attributes": {"marks-sent-at": "x", "due": None}, "relationships": {}},
            {"id": "b3"},
            {"id": 4, "attributes": {"marks-sent-at": "x"}, "relationships": {"exam-master": {"data": {"id": 9}}}},
        ],
        "included": [{"id": "em9", "attributes": {"title": "T9", "total-points": " 0x1A "}}, {"id": 9}],
    }
    cm_edge_results = {"b1": {"data": {"attributes": {"total-after-penalty": "1e1"}}}, "b2": {"data": {}},
                       "4": {"data": {"attributes": {"total-after-penalty": "Infinity"}}}}
    cases = [
        ["childsmathItems", [PY_ADMIN_LINES, PY_COURSE]],
        ["childsmathItems", [PY_ADMIN_LINES]],
        ["childsmathItems", [["Your Courses:", "Math 1A03/1ZA3 F26", "Math 1B03 F26", "Math 1B03 F26",
                              "Assignment #1", "(Due date: 11:59pm on Tuesday September 22)", "0/8",
                              "Assignment #2", "(Due date: 11:59pm on Tuesday October 6)", "2/8"]]],
        ["childsmathItems", [["Assignment #1", "0/8", "Assignment #1", "1/8"]]],
        ["parseMarks", [PY_MARKS_LINES]],
        ["applyMarks", [parse.childsmath_items(PY_ADMIN_LINES, PY_COURSE), parse.parse_marks(PY_MARKS_LINES)]],
        ["applyMarks", [[], parse.parse_marks(PY_MARKS_LINES)]],
        ["childsmathLabel", [PY_ADMIN_LINES]],
        ["childsmathLoggedOut", [PY_CM_LOGIN_PAGE]],
        ["childsmathLoggedOut", [PY_CM_ADMIN_PAGE]],
        ["dueDate", ["11:59pm on Tuesday October 20", "F26"]],
        ["dueDate", ["11:59pm on Tuesday March 2", "Math 1B03 W27"]],
        ["dueDate", ["sometime", "F26"]],
        ["ssCategories", [[["Component", "Scheme A", "Scheme B"], ["Term Test 1", "10%", "15%"],
                           ["Final Exam", "40-55%**", "45%"], ["Notes", "see the policy below"],
                           ["Labs", "1.5 %", "see notes"], ["Bonus", "0-5%**"]]]],
        ["ssCode", ["https://mcmaster.simplesyllabusca.com/en-US/sso-redirect?doc_url=%2Fdoc%2Fq9w8e7"]],
        ["ssCode", ["https://mcmaster.simplesyllabusca.com/en-US/doc/l42gfm2l4/Fall-2026-MATH-1B03"]],
        ["ssCode", ["/d2l/common/dialogs/quickLink/quickLink.d2l?ou=1&type=lti"]],
        ["ssDocCodes", [["https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1A03",
                         "https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1A03#grading",
                         "mailto:someone@mcmaster.ca", "not a url"]]],
        ["toolLaunchPath", ["launch('/d2l/le/lti/123/toolLaunch/45/678?resourceCode=MCM-SS-1&amp;ou=123');"]],
        ["toolLaunchPath", ["<p>no launch here</p>"]],
        *[["termStart", [c]] for c in ("MATH_1B03_x_2269", "CHEM_1A03_abc_2271", "PHYSICS_1C03_y_2265",
                                       "Sandbox course", "SANDBOX_TEST_2263", "MATH_1B03", None, "")],
        ["avenueItems", [PY_AVENUE]],
        ["avenueItems", [PY_AVENUE_OLD_ROWS]],
        ["avenueItems", [PY_AVENUE_SANDBOX]],
        ["avenueItems", [PY_AVENUE_MARKED]],
        ["avenueItems", [PY_AVENUE_TEXT_GRADES]],
        ["avenueItems", [avenue_edges]],
        ["avenueItems", [{}]],
        ["crowdmarkItems", [PY_CM_ASSIGNMENTS, PY_CM_RESULTS]],
        ["crowdmarkItems", [PY_CM_ASSIGNMENTS]],
        ["crowdmarkItems", [crowdmark_edges, cm_edge_results]],
        ["crowdmarkItems", [{}]],
    ]
    funcs = {"childsmathItems": parse.childsmath_items, "parseMarks": parse.parse_marks, "applyMarks": parse.apply_marks,
             "childsmathLabel": parse.childsmath_label, "childsmathLoggedOut": parse.childsmath_logged_out,
             "dueDate": parse.due_date, "ssCategories": parse.ss_categories, "ssCode": parse.ss_code,
             "ssDocCodes": parse.ss_doc_codes, "toolLaunchPath": parse.tool_launch_path, "termStart": parse.term_start,
             "avenueItems": parse.avenue_items, "crowdmarkItems": parse.crowdmark_items}
    wire = json.dumps(cases)
    r = subprocess.run([node, "-e", PY_NODE_RUNNER], cwd=ROOT, input=wire, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr.strip()[-2000:]
    js = json.loads(r.stdout)
    assert len(js) == len(cases), (len(js), len(cases))
    for (fn, args), want in zip(json.loads(wire), js):
        got = funcs[fn](*args)  # the same JSON input as node got: int keys of subs are text
        if fn == "avenueItems":
            want = {"items": want["items"], "category_marks": want["categoryMarks"], "course_info": want["courseInfo"]}
        # The JSON text with sorted keys: a None in place of an absent key, or 90.0 in place of 90, is a difference.
        assert json.dumps(got, sort_keys=True) == json.dumps(want, sort_keys=True), \
            f"{fn}{json.dumps(args)[:200]}\n  python: {json.dumps(got, sort_keys=True)}\n  node:   {json.dumps(want, sort_keys=True)}"


# ---- Spec MCT-001 Step 3: SessionSource and QutebrowserSource --------------------------------
# All cookie stores are synthetic, in temporary directories. No test opens the real qutebrowser store (AC60).

CHROMIUM_EPOCH = 11644473600  # seconds from 1601-01-01 to 1970-01-01
# The Chromium cookies table of the qutebrowser store (meta version 24).
CHROMIUM_COOKIES = (
    "CREATE TABLE cookies(creation_utc INTEGER NOT NULL,host_key TEXT NOT NULL,top_frame_site_key TEXT NOT NULL,"
    "name TEXT NOT NULL,value TEXT NOT NULL,encrypted_value BLOB NOT NULL,path TEXT NOT NULL,"
    "expires_utc INTEGER NOT NULL,is_secure INTEGER NOT NULL,is_httponly INTEGER NOT NULL,"
    "last_access_utc INTEGER NOT NULL,has_expires INTEGER NOT NULL,is_persistent INTEGER NOT NULL,"
    "priority INTEGER NOT NULL,samesite INTEGER NOT NULL,source_scheme INTEGER NOT NULL,"
    "source_port INTEGER NOT NULL,last_update_utc INTEGER NOT NULL,source_type INTEGER NOT NULL,"
    "has_cross_site_ancestor INTEGER NOT NULL)"
)
QB_EXPIRES = 1_800_000_000  # 2027-01-15, Unix seconds
QB_UPDATED = 1_790_000_000


def chromium_us(unix):
    return (unix + CHROMIUM_EPOCH) * 1_000_000


def cookie_store(path, rows):
    """Make a synthetic Chromium schema cookie store at path. Each row is a dict with host and value,
    and optional name, path, secure, expires (Unix seconds, None for a session cookie), updated and encrypted.
    A value must start with "fake-"; an empty value needs an encrypted value that starts with b"fake-"."""
    for r in rows:
        value, encrypted = r["value"], r.get("encrypted", b"")
        if not (value.startswith("fake-") or (value == "" and encrypted.startswith(b"fake-"))):
            raise ValueError(f"cookie_store: a fixture value must start with 'fake-': {r.get('name')}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=delete")
    db.execute("CREATE TABLE meta(key LONGVARCHAR NOT NULL UNIQUE PRIMARY KEY, value LONGVARCHAR)")
    db.executemany("INSERT INTO meta VALUES (?, ?)", [("version", "24"), ("last_compatible_version", "24")])
    db.execute(CHROMIUM_COOKIES)
    for r in rows:
        expires = r.get("expires", QB_EXPIRES)
        updated = chromium_us(r.get("updated", QB_UPDATED))
        db.execute(
            "INSERT INTO cookies VALUES (?,?,'',?,?,?,?,?,?,1,?,?,?,1,0,2,443,?,0,0)",
            (updated, r["host"], r.get("name", "fake_name"), r["value"], r.get("encrypted", b""),
             r.get("path", "/"), chromium_us(expires) if expires else 0, int(r.get("secure", True)),
             updated, int(bool(expires)), int(bool(expires)), updated),
        )
    db.commit()
    db.close()
    return path


class env:
    """Set (a str) or remove (None) environment variables, and restore them at the end."""

    def __init__(self, **values):
        self.values, self.saved = values, {}

    def __enter__(self):
        import os

        for k, v in self.values.items():
            self.saved[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        return self

    def __exit__(self, *exc):
        import os

        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class vault_env:
    """MCT-003: set MACTRACK_VAULT, MACTRACK_VAULT_FOLDER and ZENNOTES_CONFIG_DIR with env(), and
    restore them at the end. With no `vault`, make a new vault below TEST_HOME. With `marker`, write
    a zn config.toml with `task_note_marker`. Refuse (AssertionError) a vault whose real path is not
    below the real path of TEST_HOME (AC112), before this class makes or changes a file.
    `with vault_env() as v:` gives v.vault and v.config (the zn configuration directory)."""

    def __init__(self, folder=None, marker=None, vault=None):
        self.folder, self.marker, self.given = folder, marker, vault

    @staticmethod
    def check(path):
        home, real = os.path.realpath(TEST_HOME), os.path.realpath(path)
        if real == home or os.path.commonpath([real, home]) != home:
            raise AssertionError(f"vault_env: the vault {real} is not below TEST_HOME {home}")

    def __enter__(self):
        if self.given is not None:
            self.check(self.given)
        base = Path(tempfile.mkdtemp(prefix="vault-env-", dir=TEST_HOME))
        self.vault = Path(self.given) if self.given is not None else base / "vault"
        self.check(self.vault)
        self.vault.mkdir(parents=True, exist_ok=True)
        self.config = base / "zn-config"
        self.config.mkdir()
        if self.marker is not None:
            (self.config / "config.toml").write_text(f'[terminal]\ntask_note_marker = "{self.marker}"\n')
        self.env = env(MACTRACK_VAULT=str(self.vault), MACTRACK_VAULT_FOLDER=self.folder,
                       ZENNOTES_CONFIG_DIR=str(self.config))
        self.env.__enter__()
        return self

    def __exit__(self, *exc):
        self.env.__exit__(*exc)


class local_zone:
    """Set TZ with env() and call time.tzset() at the start and at the end, so the local time of
    this process is the zone `tz` only in the block."""

    def __init__(self, tz):
        self.env = env(TZ=tz)

    def __enter__(self):
        self.env.__enter__()
        time.tzset()
        return self

    def __exit__(self, *exc):
        self.env.__exit__(*exc)
        time.tzset()


class count_connects:
    """Record the file URI of each sqlite3.connect call that the sources/session.py reader makes."""

    def __enter__(self):
        self.real, self.uris = sqlite3.connect, []

        def connect(database, *a, **kw):
            if str(database).startswith("file:"):
                self.uris.append(str(database))
            return self.real(database, *a, **kw)

        sqlite3.connect = connect
        return self

    def __exit__(self, *exc):
        sqlite3.connect = self.real


def qb_read(path, hosts=None):
    from sources import HOSTS
    from sources.session import QutebrowserSource

    return QutebrowserSource(str(path)).cookies(HOSTS if hosts is None else hosts)


def qb_error(path):
    from sources.session import CookieStoreError

    try:
        qb_read(path)
    except CookieStoreError as e:
        return e
    raise AssertionError(f"no CookieStoreError for {path}")


QB_ROWS = [{"host": "avenue.mcmaster.ca", "name": "d2lSessionVal", "value": "fake-avenue"},
           {"host": "app.crowdmark.com", "name": "cm_session", "value": "fake-crowdmark"}]


# AC2 — all cookie access goes through one SessionSource interface; QutebrowserSource implements it
def test_session_source_interface():
    from sources import session

    assert issubclass(session.QutebrowserSource, session.SessionSource)
    for cls in (session.SessionSource, type("NoCookies", (session.SessionSource,), {})):
        try:
            cls()
        except TypeError:
            pass
        else:
            raise AssertionError(f"{cls.__name__} is not abstract: it has no cookies() method")

    class Fixed(session.SessionSource):
        def cookies(self, hosts):
            return [c for c in rows if c.host in hosts]

    rows = [session.Cookie("app.crowdmark.com", "n", "fake-a", "/", True, None, 0.0),
            session.Cookie("evil.example", "n", "fake-b", "/", True, None, 0.0)]
    assert [c.value for c in Fixed().cookies(["app.crowdmark.com"])] == ["fake-a"]
    # No other module of the package opens a cookie store.
    others = [f.name for f in (ROOT / "sources").glob("*.py")
              if f.name != "session.py" and re.search(r"\bsqlite3\b", f.read_text())]
    assert not others, f"cookie store access outside sources/session.py: {others}"


# AC3 + AC4 — only rows whose host_key is exactly one of the asked hosts; never a suffix or a parent domain
def test_qb_exact_hosts():
    from sources import HOSTS

    assert len(HOSTS) == 7 and len(set(HOSTS)) == 7, HOSTS
    with tempfile.TemporaryDirectory() as d:
        store = cookie_store(Path(d) / "Cookies", [
            *({"host": h, "name": "n", "value": f"fake-{h}"} for h in HOSTS),
            {"host": ".crowdmark.com", "name": "n", "value": "fake-parent"},
            {"host": "evil.avenue.mcmaster.ca", "name": "n", "value": "fake-sub"},
            {"host": "notavenue.mcmaster.ca", "name": "n", "value": "fake-prefix"},
            {"host": "mcmaster.ca", "name": "n", "value": "fake-root"},
        ])
        got = qb_read(store)
        assert sorted(c.host for c in got) == sorted(HOSTS), [c.host for c in got]
        assert all(c.value == f"fake-{c.host}" for c in got), [(c.host, c.value) for c in got]
        # AC3: a shorter list gives only its hosts.
        assert [c.host for c in qb_read(store, ["app.crowdmark.com"])] == ["app.crowdmark.com"]
        assert [c.host for c in qb_read(store, [".login.microsoftonline.com"])] == [".login.microsoftonline.com"]
        assert qb_read(store, ["crowdmark.com", "%", "avenue.mcmaster.%"]) == []


# AC5 — with MACTRACK_COOKIES not set, the reader uses ~/.local/share/qutebrowser/webengine/Cookies (temporary HOME)
def test_qb_default_path():
    from sources import HOSTS
    from sources.session import QutebrowserSource

    with tempfile.TemporaryDirectory() as home:
        store = cookie_store(Path(home) / ".local/share/qutebrowser/webengine/Cookies", QB_ROWS)
        with env(HOME=home, MACTRACK_COOKIES=None), count_connects() as calls:
            src = QutebrowserSource()
            assert Path(src.path()) == store, src.path()
            got = src.cookies(HOSTS)
        assert sorted(c.value for c in got) == ["fake-avenue", "fake-crowdmark"], got
        assert calls.uris and all(home in urllib.parse.unquote(u) for u in calls.uris), calls.uris


# AC6 — MACTRACK_COOKIES names the store; the default store under the temporary HOME is not opened
def test_qb_env_path():
    from sources import HOSTS
    from sources.session import QutebrowserSource

    with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as other:
        default = cookie_store(Path(home) / ".local/share/qutebrowser/webengine/Cookies",
                               [{"host": "avenue.mcmaster.ca", "value": "fake-default"}])
        chosen = cookie_store(Path(other) / "Cookies", [{"host": "avenue.mcmaster.ca", "value": "fake-chosen"}])
        with env(HOME=home, MACTRACK_COOKIES=str(chosen)), count_connects() as calls:
            got = QutebrowserSource().cookies(HOSTS)
        assert [c.value for c in got] == ["fake-chosen"], got
        assert calls.uris, "the reader opened no store"
        assert not any(str(default.parent) in urllib.parse.unquote(u) for u in calls.uris), calls.uris


# AC7 + AC20 (reader part) — the reader reads a copy: the bytes, the mtime and the directory of the store do not change
def test_qb_reads_copy():
    import os

    with tempfile.TemporaryDirectory() as d:
        store = cookie_store(Path(d) / "Cookies", QB_ROWS)
        before = (store.read_bytes(), os.stat(store).st_mtime_ns, sorted(os.listdir(d)))
        time.sleep(0.02)
        for _ in range(2):
            assert len(qb_read(store)) == 2
        after = (store.read_bytes(), os.stat(store).st_mtime_ns, sorted(os.listdir(d)))
        assert after == before, "the reader changed the store or its directory"
        from sources import session

        assert not hasattr(session.QutebrowserSource, "write"), "the reader must not write cookies to the store"


# AC8 — a store that a writer has open (with a RESERVED lock and an uncommitted row) reads as the closed file
def test_qb_open_by_writer():
    with tempfile.TemporaryDirectory() as d:
        store = cookie_store(Path(d) / "Cookies", QB_ROWS)
        closed = qb_read(store)
        writer = sqlite3.connect(store, isolation_level=None)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE cookies SET value = 'fake-uncommitted'")
            opened = qb_read(store)
        finally:
            writer.execute("ROLLBACK")
            writer.close()
        assert opened == closed, (opened, closed)


# AC9 + AC10 (locked) — a store that stays locked: 3 attempts, below 1 second in total, cause `locked`
def test_qb_locked():
    with tempfile.TemporaryDirectory() as d:
        store = cookie_store(Path(d) / "Cookies", QB_ROWS)
        writer = sqlite3.connect(store, isolation_level=None)
        try:
            writer.execute("BEGIN EXCLUSIVE")
            with count_connects() as calls:
                start = time.monotonic()
                e = qb_error(store)
                spent = time.monotonic() - start
        finally:
            writer.execute("ROLLBACK")
            writer.close()
        assert e.cause == "locked", e.cause
        assert str(e) == "browser cookie store could not be read: locked", str(e)
        assert len(calls.uris) == 3, calls.uris
        assert spent < 1.0, spent
        assert len(qb_read(store)) == 2, "a released store reads again"


# AC10 — absent, unreadable and unknown schema stores give their cause in the error message
def test_qb_store_errors():
    import os

    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        cases = [("absent", d / "absent" / "Cookies")]
        folder = d / "folder"
        folder.mkdir()
        cases.append(("unreadable", folder))  # a directory in place of a file (also unreadable as root)
        if os.geteuid() != 0:
            locked_out = cookie_store(d / "mode000" / "Cookies", QB_ROWS)
            locked_out.chmod(0)
            cases.append(("unreadable", locked_out))
        not_db = d / "notdb"
        not_db.write_bytes(b"fake-not a SQLite file " * 64)
        cases.append(("unknown schema", not_db))
        other = d / "other.db"
        db = sqlite3.connect(other)
        db.execute("CREATE TABLE logins(origin_url TEXT)")
        db.commit()
        db.close()
        cases.append(("unknown schema", other))
        old = d / "old.db"
        db = sqlite3.connect(old)  # a cookies table without last_update_utc
        db.execute("CREATE TABLE cookies(host_key TEXT, name TEXT, value TEXT, encrypted_value BLOB, path TEXT,"
                   " expires_utc INTEGER, is_secure INTEGER, is_persistent INTEGER)")
        db.commit()
        db.close()
        cases.append(("unknown schema", old))
        empty = d / "empty"
        empty.write_bytes(b"")
        cases.append(("unknown schema", empty))
        for cause, path in cases:
            e = qb_error(path)
            assert e.cause == cause, (path.name, e.cause, cause)
            assert str(e) == f"browser cookie store could not be read: {cause}", str(e)
        assert not (d / "absent").exists(), "the reader made a file or directory for an absent store"
        assert empty.read_bytes() == b"", "the reader wrote to an empty file"


# AC11 — a plain value with an empty encrypted_value: the value text, with name, host, path, secure and expiry
def test_qb_plain_value():
    with tempfile.TemporaryDirectory() as d:
        store = cookie_store(Path(d) / "Cookies", [
            {"host": "avenue.mcmaster.ca", "name": "d2lSecureSessionVal", "value": "fake-plain value=1;x",
             "path": "/d2l", "secure": True, "expires": QB_EXPIRES, "updated": QB_UPDATED},
            {"host": "www.childsmath.ca", "name": "PHPSESSID", "value": "fake-session", "secure": False,
             "expires": None},
            # Plan ambiguity 1: an encrypted row is skipped, without an error, and is not decrypted.
            {"host": "app.crowdmark.com", "name": "enc", "value": "", "encrypted": b"fake-v10encrypted"},
        ])
        got = {c.name: c for c in qb_read(store)}
        assert set(got) == {"d2lSecureSessionVal", "PHPSESSID"}, set(got)
        c = got["d2lSecureSessionVal"]
        assert (c.host, c.name, c.value, c.path, c.secure, c.expires) == \
            ("avenue.mcmaster.ca", "d2lSecureSessionVal", "fake-plain value=1;x", "/d2l", True, QB_EXPIRES), c
        assert abs(c.updated - QB_UPDATED) < 1e-3, c.updated
        s = got["PHPSESSID"]
        assert (s.host, s.value, s.path, s.secure, s.expires) == ("www.childsmath.ca", "fake-session", "/", False, None), s


# Risk R9 — "?", "#" and "%" in the store path do not change the file: URI or remove mode=ro
def test_qb_path_uri_chars():
    import os

    with tempfile.TemporaryDirectory() as d:
        store = cookie_store(Path(d) / "a?mode=rwc#b%41 c" / "Cookies?x", QB_ROWS)
        before = (store.read_bytes(), os.stat(store).st_mtime_ns, sorted(os.listdir(d)))
        assert sorted(c.value for c in qb_read(store)) == ["fake-avenue", "fake-crowdmark"]
        e = qb_error(Path(d) / "a?mode=rwc#b%41 c" / "absent?mode=rwc")
        assert e.cause == "absent", e.cause
        after = (store.read_bytes(), os.stat(store).st_mtime_ns, sorted(os.listdir(d)))
        assert after == before, (before[2], after[2])
        assert sorted(os.listdir(store.parent)) == ["Cookies?x"], os.listdir(store.parent)


# Plan Step 3 — the cookie_store helper refuses a value that does not start with "fake-"
def test_fixture_values_fake():
    with tempfile.TemporaryDirectory() as d:
        for bad in ({"host": "avenue.mcmaster.ca", "value": "0123456789abcdef"},
                    {"host": "avenue.mcmaster.ca", "value": "", "encrypted": b"v10real"},
                    {"host": "avenue.mcmaster.ca", "value": ""}):
            try:
                cookie_store(Path(d) / "Cookies", [{"host": "app.crowdmark.com", "value": "fake-ok"}, bad])
            except ValueError as e:
                assert "fake-" in str(e), e
            else:
                raise AssertionError(f"cookie_store accepted {bad}")
            assert not (Path(d) / "Cookies").exists(), "cookie_store wrote a file before the check"
        assert cookie_store(Path(d) / "Cookies", [{"host": "app.crowdmark.com", "value": "fake-ok"}]).exists()


# Names whose values are secrets: the Microsoft, SAML and LTI tokens and the site session cookies.
SECRET_NAMES = ("ESTSAUTH", "ESTSAUTHPERSISTENT", "ESTSAUTHLIGHT", "SAMLResponse", "id_token", "d2lSessionVal",
                "d2lSecureSessionVal", "SimpleSAMLAuthToken", "SimpleSAMLSessionID", "PHPSESSID", "cm_session_id")
SECRET_PAIR = re.compile(r"\b(%s)=([^\s;&\"',)]*)" % "|".join(SECRET_NAMES))
OAUTH_CODE = re.compile(r"[?&]code=([^\s;&\"',)#]*)")
OPAQUE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}|[A-Za-z0-9+=]{40,}")


def secret_problems(src, skip=()):
    """Give each secret-like value in the Python source src that does not start with "fake-" (risk R13).
    The top-level definitions named in skip are not examined."""
    import ast

    ok = lambda v: v == "" or v.startswith("fake-")  # an empty value is an f-string part or a cleared cookie
    found = []
    top = [n for n in ast.parse(src).body
           if getattr(n, "name", None) not in skip
           and not (isinstance(n, ast.Assign) and any(getattr(t, "id", None) in skip for t in n.targets))]
    for node in (n for t in top for n in ast.walk(t)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            s = node.value
            found += [f"{n}={v}" for n, v in SECRET_PAIR.findall(s) if not ok(v)]
            if "doc-full-page-get" not in s:  # a Simple Syllabus doc code is not a secret
                found += [f"code={v}" for v in OAUTH_CODE.findall(s) if not ok(v)]
            found += [m for m in OPAQUE.findall(s) if not m.startswith("fake-")]
        if isinstance(node, (ast.Tuple, ast.List, ast.Call)):
            items = node.args if isinstance(node, ast.Call) else node.elts
            for a, b in zip(items, items[1:]):
                if (isinstance(a, ast.Constant) and a.value in SECRET_NAMES and isinstance(b, ast.Constant)
                        and isinstance(b.value, str) and not ok(b.value)
                        and b.value not in SECRET_NAMES and not b.value.startswith("/")):  # a name list, a path
                    found.append(f"{a.value}, {b.value}")
    return found


# Risk R13 — this public test file holds no real-looking secret: each token, cookie and OAuth code value
# starts with "fake-"
def test_no_real_secrets_in_tests():
    here = Path(__file__).read_text()
    skip = ("SECRET_NAMES", "test_no_real_secrets_in_tests")  # the name list and the bad examples below
    assert secret_problems(here, skip) == [], secret_problems(here, skip)
    for bad in ('h = "ESTSAUTHPERSISTENT=0.AQ8Ai9n2"',
                'u = "https://www.childsmath.ca/x?code=1.AXYZ&state=fake-s"',
                'c = ("SAMLResponse", "PHNhbWxwOlJlc3BvbnNl")',
                'Cookie("avenue.mcmaster.ca", "d2lSessionVal", "a1b2c3", "/", True, None, 1.0)',
                'j = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9"',
                'b = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVphYmNkZWZn"'):
        assert secret_problems(bad), bad
    for good in ('h = "ESTSAUTH=fake-ests"', 'u = f"{SS}/api2/doc-full-page-get?code=ab12cd"',
                 'c = ("SAMLResponse", "fake-saml")', 's = "x=; Max-Age=0"', 'p = "/d2l/le/content/111/DirectFileTopicDownload"'):
        assert not secret_problems(good), (good, secret_problems(good))


# AC12 + AC13 — the repr and the str of a Cookie do not contain its value, so a log of a Cookie shows no secret
def test_cookie_repr_no_value():
    from sources.session import Cookie

    c = Cookie("avenue.mcmaster.ca", "d2lSessionVal", "fake-secret-value", "/", True, QB_EXPIRES, 1.0)
    for text in (repr(c), str(c), f"{c}", repr([c]), str({"c": c})):
        assert "fake-secret-value" not in text, text
        assert "d2lSessionVal" in text, text
    # Equality and hash still use the value.
    other = Cookie("avenue.mcmaster.ca", "d2lSessionVal", "fake-other-value", "/", True, QB_EXPIRES, 1.0)
    assert c != other and c == Cookie(*(getattr(c, f) for f in ("host", "name", "value", "path", "secure",
                                                                   "expires", "updated")))
    assert len({c, other}) == 2


# ---- Spec MCT-001 Step 4: the state directory and the session.json store -------------------------
# Each test sets XDG_STATE_HOME or HOME to a temporary directory. No test uses the real state directory (AC60).

class umask:
    """Set the process umask, and restore it at the end."""

    def __init__(self, mask):
        self.mask = mask

    def __enter__(self):
        import os

        self.saved = os.umask(self.mask)
        return self

    def __exit__(self, *exc):
        import os

        os.umask(self.saved)


class record_calls:
    """Wrap os.<name>, and record the arguments of each call. Optional fail(args) raises in place of the call."""

    def __init__(self, name, fail=None):
        self.name, self.fail, self.calls = name, fail, []

    def __enter__(self):
        import os

        self.real = getattr(os, self.name)

        def wrapper(*args, **kw):
            self.calls.append((args, kw))
            if self.fail:
                self.fail(args)
            return self.real(*args, **kw)

        setattr(os, self.name, wrapper)
        return self

    def __exit__(self, *exc):
        import os

        setattr(os, self.name, self.real)


def mode_of(path):
    import os
    import stat

    return stat.S_IMODE(os.stat(path).st_mode)


def st_cookie(name, value, received, expires=None, host="avenue.mcmaster.ca", path="/"):
    from sources.session import Cookie

    assert value.startswith("fake-"), value
    return Cookie(host, name, value, path, True, expires, received)


NOW = 1_795_000_000  # a fixed "now" for the store tests, Unix seconds


# AC14 — an absolute XDG_STATE_HOME gives $XDG_STATE_HOME/mactrack as the state directory
def test_state_dir_xdg():
    from sources import store

    with tempfile.TemporaryDirectory() as xdg, tempfile.TemporaryDirectory() as home:
        with env(XDG_STATE_HOME=xdg, HOME=home):
            got = store.state_dir()
            assert Path(got) == Path(xdg) / "mactrack", got
            assert Path(got).is_dir()
            assert Path(store.session_path()) == Path(xdg) / "mactrack" / "session.json"
            assert Path(store.lock_path()) == Path(xdg) / "mactrack" / "sync.lock"
        assert not (Path(home) / ".local").exists(), "the fallback directory was made"
        assert not (Path(xdg) / "mactrack" / "session.json").exists(), "session_path() made the file"


# AC63 — XDG_STATE_HOME not set, empty or relative: $HOME/.local/state/mactrack; nothing below the relative path
def test_state_dir_fallback():
    import os

    from sources import store

    cwd = os.getcwd()
    for xdg in (None, "", "relative/dir"):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as work:
            os.chdir(work)
            try:
                with env(XDG_STATE_HOME=xdg, HOME=home):
                    want = Path(home) / ".local" / "state" / "mactrack"
                    assert Path(store.state_dir()) == want, (xdg, store.state_dir())
                    assert Path(store.session_path()) == want / "session.json"
                    assert Path(store.lock_path()) == want / "sync.lock"
                    assert want.is_dir()
            finally:
                os.chdir(cwd)
            assert os.listdir(work) == [], (xdg, os.listdir(work))


# AC64 — an absent state directory and its absent parents are made; the state directory has mode 0700 at creation
def test_state_dir_created_0700():
    from sources import store

    with tempfile.TemporaryDirectory() as home:
        state = Path(home) / ".local" / "state" / "mactrack"
        assert not (Path(home) / ".local").exists()
        with env(HOME=home, XDG_STATE_HOME=None), umask(0), record_calls("mkdir") as mkdirs:
            got = store.state_dir()
        assert Path(got) == state and state.is_dir()
        assert mode_of(state) == 0o700, oct(mode_of(state))
        modes = [(Path(a[0]), a[1] if len(a) > 1 else kw.get("mode")) for a, kw in mkdirs.calls]
        assert (state, 0o700) in modes, modes
        assert [p for p, _ in modes] == [Path(home) / ".local", Path(home) / ".local" / "state", state], modes
    # The same with XDG_STATE_HOME: the absent parents below it are made too.
    with tempfile.TemporaryDirectory() as d:
        xdg = Path(d) / "a" / "b"
        with env(XDG_STATE_HOME=str(xdg)), umask(0o022):
            got = store.state_dir()
        assert Path(got) == xdg / "mactrack" and mode_of(got) == 0o700, oct(mode_of(got))


# Plan ambiguity 7 — an existing state directory keeps its mode
def test_state_dir_existing_kept():
    from sources import store

    with tempfile.TemporaryDirectory() as xdg:
        state = Path(xdg) / "mactrack"
        state.mkdir()
        state.chmod(0o750)
        with env(XDG_STATE_HOME=xdg), record_calls("chmod") as chmods, record_calls("mkdir") as mkdirs:
            assert Path(store.state_dir()) == state
            store.session_path()
            store.lock_path()
        assert mode_of(state) == 0o750, oct(mode_of(state))
        assert chmods.calls == [] and mkdirs.calls == [], (chmods.calls, mkdirs.calls)


# AC19 (path part) — session_path() and lock_path() are not below the repository, also with the repository as cwd
def test_state_paths_outside_repo():
    import os

    from sources import store

    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as home:
        before = set(os.listdir(ROOT))
        os.chdir(ROOT)
        try:
            for xdg in (None, "", "relative/dir", "."):
                with env(XDG_STATE_HOME=xdg, HOME=home):
                    for p in (store.session_path(), store.lock_path(), store.state_dir()):
                        p = Path(p).resolve()
                        assert ROOT not in p.parents and p != ROOT, (xdg, p)
                        assert p.is_relative_to(Path(home).resolve()), (xdg, p)
        finally:
            os.chdir(cwd)
        assert set(os.listdir(ROOT)) == before, set(os.listdir(ROOT)) ^ before


# AC14 — the first write makes session.json in the state directory, with mode 0600 from creation
def test_session_file_created_0600():
    import os

    from sources import store

    with tempfile.TemporaryDirectory() as xdg:
        with env(XDG_STATE_HOME=xdg), umask(0), record_calls("open") as opens:
            store.write_session([st_cookie("d2lSessionVal", "fake-a", NOW)], now=NOW)
        path = Path(xdg) / "mactrack" / "session.json"
        assert path.is_file() and mode_of(path) == 0o600, oct(mode_of(path))
        assert os.listdir(path.parent) == ["session.json"], os.listdir(path.parent)
        temps = [(a, kw) for a, kw in opens.calls if Path(a[0]).name.startswith(".session.json.")]
        assert len(temps) == 1, opens.calls
        (args, kw) = temps[0]
        assert Path(args[0]).parent == path.parent, args
        mode = args[2] if len(args) > 2 else kw.get("mode")
        assert mode == 0o600, oct(mode)
        assert args[1] & os.O_CREAT and args[1] & os.O_EXCL, args[1]
        assert not any(Path(a[0]) == path for a, _ in opens.calls), "session.json was opened directly"


# AC15 — an old session.json with mode 0644 has mode 0600 after a write
def test_session_file_mode_fixed():
    from sources import store

    with tempfile.TemporaryDirectory() as xdg:
        path = Path(xdg) / "mactrack" / "session.json"
        path.parent.mkdir(mode=0o700)
        path.write_text('{"version": 1, "cookies": []}')
        path.chmod(0o644)
        with env(XDG_STATE_HOME=xdg), umask(0):
            store.write_session([st_cookie("n", "fake-a", NOW)], now=NOW)
        assert mode_of(path) == 0o600, oct(mode_of(path))
        # A path given by the caller: the same rule.
        other = Path(xdg) / "given.json"
        other.write_text("{}")
        other.chmod(0o666)
        store.write_session([st_cookie("n", "fake-a", NOW)], path=str(other), now=NOW)
        assert mode_of(other) == 0o600, oct(mode_of(other))


# Risk R4 — a write that fails after mkstemp() leaves no .session.json.* file and keeps the old session.json
def test_session_file_no_temp_left():
    import os

    from sources import store

    def fail(args):
        raise OSError(28, "fake-no space left")

    with tempfile.TemporaryDirectory() as xdg:
        with env(XDG_STATE_HOME=xdg):
            store.write_session([st_cookie("n", "fake-old", NOW)], now=NOW)
            path = Path(store.session_path())
            old = path.read_bytes()
            for name in ("write", "fsync", "replace"):
                with record_calls(name, fail) as calls:
                    try:
                        store.write_session([st_cookie("n", "fake-new", NOW + 1)], now=NOW)
                    except OSError as e:
                        assert "fake-new" not in str(e), e
                    else:
                        raise AssertionError(f"no error when os.{name} fails")
                assert calls.calls, f"os.{name} was not called"
                assert os.listdir(path.parent) == ["session.json"], (name, os.listdir(path.parent))
                assert path.read_bytes() == old, name

            # A KeyboardInterrupt (not an OSError) also deletes the temporary file.
            def interrupt(args):
                raise KeyboardInterrupt

            with record_calls("replace", interrupt):
                try:
                    store.write_session([st_cookie("n", "fake-new", NOW + 1)], now=NOW)
                except KeyboardInterrupt:
                    pass
                else:
                    raise AssertionError("no KeyboardInterrupt")
            assert os.listdir(path.parent) == ["session.json"], os.listdir(path.parent)


# AC61 — each cookie in session.json records the time at which the backend received it; a read gives it back
def test_session_file_received_time():
    from sources import store

    with tempfile.TemporaryDirectory() as xdg:
        with env(XDG_STATE_HOME=xdg):
            a = st_cookie("d2lSessionVal", "fake-a", NOW - 30.5, expires=NOW + 3600)
            b = st_cookie("ESTSAUTH", "fake-b", NOW - 10, host=".login.microsoftonline.com")
            store.write_session([a, b], now=NOW)
            data = json.loads(Path(store.session_path()).read_text())
            got = {c["name"]: c for c in data["cookies"]}
            assert got["d2lSessionVal"]["received"] == NOW - 30.5, got
            assert got["ESTSAUTH"]["received"] == NOW - 10, got
            assert got["d2lSessionVal"]["expires"] == NOW + 3600 and got["ESTSAUTH"]["expires"] is None, got
            assert sorted(store.load_session(now=NOW), key=lambda c: c.name) == [b, a]
            # An absent file reads as no cookies.
            Path(store.session_path()).unlink()
            assert store.load_session(now=NOW) == []
            # update_session keeps the cookies of earlier writes and the received time of each cookie (AC16, AC61).
            store.update_session([a], now=NOW)
            store.update_session([b], now=NOW)
            assert sorted(store.load_session(now=NOW), key=lambda c: c.name) == [b, a]


# AC18 — a write removes each expired cookie; a session cookie (no expiry) stays (plan ambiguity 3)
def test_session_file_drops_expired():
    from sources import store

    with tempfile.TemporaryDirectory() as xdg:
        with env(XDG_STATE_HOME=xdg):
            path = Path(store.session_path())
            old = st_cookie("old", "fake-old", NOW - 100, expires=NOW + 50)
            live = st_cookie("live", "fake-live", NOW - 100, expires=NOW + 5000)
            session = st_cookie("session", "fake-session", NOW - 100)
            store.write_session([old, live, session], now=NOW)
            assert {c["name"] for c in json.loads(path.read_text())["cookies"]} == {"old", "live", "session"}
            # Later, "old" has expired: the next write removes it, also when the caller does not give it.
            later = NOW + 100
            store.update_session([st_cookie("new", "fake-new", later)], now=later)
            names = {c["name"] for c in json.loads(path.read_text())["cookies"]}
            assert names == {"live", "session", "new"}, names
            assert "fake-old" not in path.read_text()
            # A cookie that expires at the write time is expired; a received cookie with a past expiry is not kept.
            store.write_session([st_cookie("edge", "fake-edge", later, expires=later),
                                 st_cookie("gone", "fake-gone", later, expires=later - 1), live], now=later)
            assert {c["name"] for c in json.loads(path.read_text())["cookies"]} == {"live"}


# AC17 — the newer of the browser cookie (last_update_utc) and the session.json cookie (received time) wins
def test_cookie_merge_newer_wins():
    from sources import store
    from sources.session import Cookie

    with tempfile.TemporaryDirectory() as xdg, tempfile.TemporaryDirectory() as d:
        received = st_cookie("d2lSessionVal", "fake-received", QB_UPDATED + 60)
        other_path = st_cookie("d2lSessionVal", "fake-other-path", QB_UPDATED - 60, path="/d2l")
        other_host = st_cookie("d2lSessionVal", "fake-other-host", QB_UPDATED - 60, host="avenue.cllmcmaster.ca")
        with env(XDG_STATE_HOME=xdg):
            store.write_session([received, other_path, other_host], now=QB_UPDATED)
            stored = store.load_session(now=QB_UPDATED)
        for browser_time, want in ((QB_UPDATED, "fake-received"), (QB_UPDATED + 120, "fake-browser")):
            qb = cookie_store(Path(d) / f"Cookies{browser_time}", [
                {"host": "avenue.mcmaster.ca", "name": "d2lSessionVal", "value": "fake-browser",
                 "updated": browser_time}])
            browser = qb_read(qb)
            for got in (store.merge(browser, stored), store.merge(stored, browser)):
                by_key = {(c.host, c.name, c.path): c.value for c in got}
                assert by_key == {("avenue.mcmaster.ca", "d2lSessionVal", "/"): want,
                                  ("avenue.mcmaster.ca", "d2lSessionVal", "/d2l"): "fake-other-path",
                                  ("avenue.cllmcmaster.ca", "d2lSessionVal", "/"): "fake-other-host"}, \
                    (browser_time, by_key)
        # The same time: the first group (the browser) wins.
        same = Cookie("app.crowdmark.com", "n", "fake-first", "/", True, None, 5.0)
        assert [c.value for c in store.merge([same], [st_cookie("n", "fake-second", 5.0, host="app.crowdmark.com")])] \
            == ["fake-first"]


# AC16 (review finding) — two Set-Cookie headers for one cookie in one response have the same received
# time; session.json keeps the later one, as the cookie jar does
def test_session_keeps_last_set_cookie():
    from sources import store
    from sources.client import Client

    pairs = (["x=; Max-Age=0; Path=/", "x=fake-new; Path=/"],  # clear, then set: keep fake-new
             ["x=fake-new; Path=/", "x=; Max-Age=0; Path=/"])  # set, then clear: keep nothing
    for headers, want in zip(pairs, ({"x": "fake-new"}, {})):
        web = FakeWeb({("GET", "https://avenue.mcmaster.ca/sso"): web_reply(200, cookies=headers)})
        client = Client(transport=web, clock=Clock())
        client.get("https://avenue.mcmaster.ca/sso")
        assert {c.name: c.value for c in client.cookies()} == want, headers
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "session.json")
            store.write_session([st_cookie("x", "fake-old", QB_UPDATED - 600)], path, now=QB_UPDATED)
            store.update_session(client.received, path, now=QB_UPDATED + 5)
            got = {c.name: c.value for c in store.load_session(path, now=QB_UPDATED + 5)}
            assert got == want, (headers, got)


# ---- Spec MCT-001 Step 5: the HTTP client ---------------------------------------------------------
# All replies come from a fake transport. No test sends a request to a site (AC60).

class FakeWeb:
    """A fake transport: it maps (method, URL) to a synthetic Reply, or to a function of the Request
    that gives one, and records each Request. A request with no reply is a test failure."""

    def __init__(self, routes):
        self.routes, self.requests = routes, []

    def __call__(self, req):
        self.requests.append(req)
        reply = self.routes.get((req.method, req.url))
        if reply is None:
            raise AssertionError(f"FakeWeb: no reply for {req.method} {req.url}")
        return reply(req) if callable(reply) else reply

    def urls(self):
        return [r.url for r in self.requests]


def web_reply(status=200, body=b"", ctype=None, location=None, cookies=()):
    from sources.client import Reply

    headers = [("Content-Type", ctype)] if ctype else []
    if location:
        headers.append(("Location", location))
    headers += [("Set-Cookie", c) for c in cookies]
    return Reply(status, headers, body.encode() if isinstance(body, str) else body)


def client_error(fn, kind=None):
    """Call fn, and give the FetchError or LoginNeeded that it raises (of class kind, when given)."""
    from sources.client import FetchError, LoginNeeded

    try:
        fn()
    except (FetchError, LoginNeeded) as e:
        assert kind is None or isinstance(e, kind), (type(e).__name__, str(e))
        return e
    raise AssertionError("no FetchError or LoginNeeded")


class Clock:
    """A fake clock that gives start, start + step, start + 2 * step, and so on."""

    def __init__(self, start=QB_UPDATED, step=1.0):
        self.t, self.step = start - step, step

    def __call__(self):
        self.t += self.step
        return self.t


CLL = "https://avenue.cllmcmaster.ca"


# AC21 — a URL that is not https gets no request, and the caller gets an error
def test_client_https_only():
    from sources.client import Client, FetchError, Refused

    assert issubclass(Refused, FetchError)
    for url in ("http://avenue.cllmcmaster.ca/d2l/home", "ftp://avenue.cllmcmaster.ca/x",
                "file:///etc/passwd", "avenue.cllmcmaster.ca/d2l/home", "HTTP://www.childsmath.ca/"):
        web = FakeWeb({})
        client = Client(transport=web)
        for call in (lambda: client.get(url), lambda: client.json(url),
                     lambda: client.request("POST", url, data={"a": "b"})):
            client_error(call, Refused)
        assert web.requests == [], (url, web.urls())
    # An upper-case scheme is still https.
    web = FakeWeb({("GET", "HTTPS://www.childsmath.ca/x"): web_reply(body="hi")})
    assert Client(transport=web).get("HTTPS://www.childsmath.ca/x").text() == "hi"


# AC22 and risk R7 — a redirect to a host that is not one of the seven hosts is not followed;
# a redirect between allowed hosts is followed, one hop at a time
def test_client_redirect_allowlist():
    from sources.client import Client, Refused, check_url

    bad = ["https://evil.example/x", "https://evil.avenue.mcmaster.ca/d2l/home",
           "https://avenue.mcmaster.ca@evil.example/", "https://avenue.mcmaster.ca.evil.example/",
           "http://avenue.mcmaster.ca/d2l/home", "https://avenue.mcmaster.ca:8443/d2l/home",
           "https://avenue.mcmaster.ca./d2l/home", "https://user:fake-pw@avenue.mcmaster.ca/",
           "https://notavenue.mcmaster.ca/", "https://crowdmark.com/", "//evil.example/x",
           "https://avenue.mcmaster.ca:bad/"]
    for location in bad:
        web = FakeWeb({("GET", CLL + "/d2l/home"): web_reply(302, location=location)})
        e = client_error(lambda: Client(transport=web).get(CLL + "/d2l/home"), Refused)
        assert web.urls() == [CLL + "/d2l/home"], (location, web.urls())
        assert "evil" not in " ".join(web.urls())
        assert "fake-pw" not in str(e), str(e)
    for url in bad[:-3] + ["https://avenue.mcmaster.ca:bad/"]:
        client_error(lambda: check_url(url), Refused)
    for url in ("https://AVENUE.mcmaster.ca/x", "https://avenue.mcmaster.ca:443/x", "https://login.microsoftonline.com/",
                "https://mcmaster.simplesyllabusca.com/doc/x", "https://www.childsmath.ca/", "https://app.crowdmark.com/"):
        check_url(url)
    # Allowed hosts: an absolute and a relative Location, with 302, 303, 307 and 301.
    web = FakeWeb({
        ("GET", CLL + "/d2l/home"): web_reply(302, location="https://avenue.mcmaster.ca/login.php?target=%2Fd2l"),
        ("GET", "https://avenue.mcmaster.ca/login.php?target=%2Fd2l"):
            web_reply(303, location="https://login.microsoftonline.com/t/saml2?SAMLRequest=fake-req"),
        ("GET", "https://login.microsoftonline.com/t/saml2?SAMLRequest=fake-req"):
            web_reply(307, location="/t/next"),
        ("GET", "https://login.microsoftonline.com/t/next"): web_reply(301, location=CLL + "/d2l/home/6606"),
        ("GET", CLL + "/d2l/home/6606"): web_reply(200, body="home"),
    })
    r = Client(transport=web).get(CLL + "/d2l/home")
    assert (r.status, r.url, r.text()) == (200, CLL + "/d2l/home/6606", "home"), r
    assert web.urls() == [CLL + "/d2l/home", "https://avenue.mcmaster.ca/login.php?target=%2Fd2l",
                          "https://login.microsoftonline.com/t/saml2?SAMLRequest=fake-req",
                          "https://login.microsoftonline.com/t/next", CLL + "/d2l/home/6606"], web.urls()
    # follow=False gives the redirect itself, with no second request.
    web = FakeWeb({("GET", CLL + "/a"): web_reply(302, location="https://evil.example/")})
    r = Client(transport=web).request("GET", CLL + "/a", follow=False)
    assert (r.status, r.header("location"), len(web.requests)) == (302, "https://evil.example/", 1)


# The method after a redirect is the method of a browser: 303, and 301 or 302 after a POST, give GET
# with no body; 307 and 308 keep the method and the body
def test_client_redirect_methods():
    from sources.client import Client

    for status, method, has_body in ((303, "GET", False), (302, "GET", False), (301, "GET", False),
                                     (307, "POST", True), (308, "POST", True)):
        web = FakeWeb({("POST", CLL + "/form"): web_reply(status, location="/next"),
                       (method, CLL + "/next"): web_reply(200)})
        Client(transport=web).request("POST", CLL + "/form", data=[("SAMLResponse", "fake-saml"), ("a", "b c")])
        first, second = web.requests
        assert first.body == b"SAMLResponse=fake-saml&a=b+c", first.body
        assert first.headers["Content-Type"] == "application/x-www-form-urlencoded"
        assert (second.method, second.body is not None) == (method, has_body), (status, second)
        assert ("Content-Type" in second.headers) == has_body, (status, list(second.headers))


# A redirect loop stops after MAX_REDIRECTS hops with an error; the next hop is not requested
def test_client_redirect_limit():
    from sources.client import MAX_REDIRECTS, Client, FetchError

    web = FakeWeb({("GET", f"{CLL}/r{i}"): web_reply(302, location=f"/r{i + 1}") for i in range(MAX_REDIRECTS + 5)})
    client_error(lambda: Client(transport=web).get(CLL + "/r0"), FetchError)
    assert len(web.requests) == MAX_REDIRECTS + 1, len(web.requests)
    web.requests.clear()
    web.routes[("GET", f"{CLL}/r{MAX_REDIRECTS}")] = web_reply(200, body="end")
    assert Client(transport=web).get(CLL + "/r0").text() == "end"


# Risk R10 — a body above the size limit gives an error, not a response
def test_client_body_limit():
    from sources.client import MAX_BODY, Client, FetchError

    assert MAX_BODY >= 16 * 1024 * 1024, MAX_BODY  # an outline file of some megabytes is allowed
    web = FakeWeb({("GET", CLL + "/big?x=fake-q"): web_reply(body=b"x" * 11),
                   ("GET", CLL + "/small"): web_reply(body=b"x" * 10)})
    e = client_error(lambda: Client(transport=web, max_body=10).get(CLL + "/big?x=fake-q"), FetchError)
    assert "?" not in str(e) and "fake-q" not in str(e), str(e)
    assert Client(transport=web, max_body=10).get(CLL + "/small").body == b"x" * 10


# AC23 — each request has the one User-Agent of sources/, which contains QtWebEngine
def test_client_user_agent():
    import sources
    from sources.client import Client

    assert "QtWebEngine" in sources.USER_AGENT and sources.USER_AGENT.startswith("Mozilla/5.0"), sources.USER_AGENT
    web = FakeWeb({("GET", CLL + "/a"): web_reply(302, location="https://avenue.mcmaster.ca/b"),
                   ("GET", "https://avenue.mcmaster.ca/b"): web_reply(200, ctype="application/json", body="{}"),
                   ("POST", CLL + "/c"): web_reply(200)})
    client = Client(transport=web)
    client.json(CLL + "/a")
    client.request("POST", CLL + "/c", data={"k": "v"}, headers={"User-Agent": "other", "user-agent": "other"})
    assert len(web.requests) == 3
    for req in web.requests:
        agents = [v for k, v in req.headers.items() if k.lower() == "user-agent"]
        assert agents == [sources.USER_AGENT], (req.url, agents)


# AC32 — 401, a final login path, or a JSON endpoint with no json Content-Type is LoginNeeded
def test_client_login_detection():
    from sources.client import Client, FetchError, LoginNeeded

    web = FakeWeb({
        ("GET", CLL + "/d2l/api/401"): web_reply(401, ctype="application/json", body="{}"),
        ("GET", CLL + "/d2l/api/r"): web_reply(302, location="/d2l/login?target=x"),
        ("GET", CLL + "/d2l/login?target=x"): web_reply(200, ctype="text/html", body="<form>"),
        ("GET", "https://app.crowdmark.com/sign-in"): web_reply(200, ctype="text/html"),
        ("GET", "https://app.crowdmark.com/users/SignIn"): web_reply(200, ctype="text/html"),
        ("GET", "https://www.childsmath.ca/log-in.php"): web_reply(200, ctype="text/html"),
        ("GET", "https://app.crowdmark.com/api/v2/html"): web_reply(200, ctype="text/html", body="<html>"),
        ("GET", "https://app.crowdmark.com/api/v2/none"): web_reply(200, body="{}"),
        ("GET", "https://app.crowdmark.com/api/v2/ok"):
            web_reply(200, ctype="application/vnd.api+json; charset=utf-8", body='{"data": [1]}'),
        ("GET", "https://app.crowdmark.com/api/v2/500"): web_reply(500, ctype="application/json", body="{}"),
        ("GET", "https://app.crowdmark.com/api/v2/bad"): web_reply(200, ctype="application/json", body="<html>"),
    })
    client = Client(transport=web)
    # Case 1: status 401, also for a JSON endpoint.
    client_error(lambda: client.get(CLL + "/d2l/api/401"), LoginNeeded)
    client_error(lambda: client.json(CLL + "/d2l/api/401"), LoginNeeded)
    # Case 2: a redirect to a final path with "login".
    e = client_error(lambda: client.json(CLL + "/d2l/api/r"), LoginNeeded)
    assert e.url == CLL + "/d2l/api/r", e.url  # the URL that was asked, as LoginNeeded(url) of background.js
    # Case 3: a final path with "sign-in", "SignIn" or "log-in".
    for url in ("https://app.crowdmark.com/sign-in", "https://app.crowdmark.com/users/SignIn",
                "https://www.childsmath.ca/log-in.php"):
        client_error(lambda: client.get(url), LoginNeeded)
    # Case 4: a JSON endpoint whose Content-Type has no "json", or no Content-Type.
    assert client.get("https://app.crowdmark.com/api/v2/html").text() == "<html>"
    client_error(lambda: client.json("https://app.crowdmark.com/api/v2/html"), LoginNeeded)
    client_error(lambda: client.json("https://app.crowdmark.com/api/v2/none"), LoginNeeded)
    # Not a login: JSON, a 500 and a bad JSON body.
    assert client.json("https://app.crowdmark.com/api/v2/ok") == {"data": [1]}
    e = client_error(lambda: client.json("https://app.crowdmark.com/api/v2/500"), FetchError)
    assert str(e) == "500 from https://app.crowdmark.com/api/v2/500", str(e)
    client_error(lambda: client.json("https://app.crowdmark.com/api/v2/bad"), FetchError)


# AC13 and risk R6 — no error text has the query string of a URL, for example an OAuth code
def test_client_error_url_no_query():
    from sources.client import Client, FetchError, LoginNeeded, safe_url

    q = "?code=fake-oauth-code&state=fake-state"
    web = FakeWeb({
        ("GET", "https://www.childsmath.ca/a.php" + q): web_reply(500),
        ("GET", "https://www.childsmath.ca/b.php" + q): web_reply(401),
        ("GET", "https://login.microsoftonline.com/x" + q):
            web_reply(302, location="https://www.childsmath.ca/c.php" + q),
        ("GET", "https://www.childsmath.ca/c.php" + q): web_reply(404),
        ("GET", "https://login.microsoftonline.com/y" + q): web_reply(302, location="https://evil.example/z" + q),
        ("GET", "https://app.crowdmark.com/api" + q): web_reply(200, ctype="text/html"),
        ("GET", "https://app.crowdmark.com/loop" + q): web_reply(302, location="/loop" + q),
    })
    client = Client(transport=web, max_redirects=3)
    errors = [
        client_error(lambda: client.get("https://www.childsmath.ca/a.php" + q), FetchError),
        client_error(lambda: client.get("https://www.childsmath.ca/b.php" + q), LoginNeeded),
        client_error(lambda: client.get("https://login.microsoftonline.com/x" + q), FetchError),
        client_error(lambda: client.get("https://login.microsoftonline.com/y" + q), FetchError),
        client_error(lambda: client.json("https://app.crowdmark.com/api" + q), LoginNeeded),
        client_error(lambda: client.get("https://app.crowdmark.com/loop" + q), FetchError),
        client_error(lambda: client.get("http://www.childsmath.ca/d.php" + q), FetchError),
        client_error(lambda: client.get("https://evil.example/e" + q), FetchError),
    ]
    for e in errors:
        text = f"{e} {getattr(e, 'url', '')} {e!r}"
        assert "?" not in text and "fake-" not in text and "code=" not in text, text
    assert safe_url("https://user:fake-pw@www.childsmath.ca:443/p.php?code=fake-c#frag") \
        == "https://www.childsmath.ca:443/p.php"


# Input for AC16 and AC61 — the client records each received cookie with the time of receipt,
# also on a redirect hop, and sends it on the next request
def test_client_records_set_cookie():
    from sources.client import Client

    web = FakeWeb({
        ("GET", "https://avenue.mcmaster.ca/d2l/lp/start"): web_reply(302, location=CLL + "/d2l/home", cookies=[
            "hostonly=fake-hostonly; Path=/; Secure; HttpOnly",
            "defpath=fake-defpath",
            "dom=fake-dom; Domain=.Avenue.McMaster.ca; Max-Age=3600; Path=/d2l",
            "exp=fake-exp; Expires=Wed, 13 Jan 2027 22:23:01 GMT; SameSite=None",
            "evil=fake-evil; Domain=evil.example",
            "tld=fake-tld; Domain=ca",
            "noequals",
        ]),
        ("GET", CLL + "/d2l/home"): web_reply(200, cookies=["d2lSessionVal=fake-cll-session; path=/"]),
        ("GET", "https://avenue.mcmaster.ca/d2l/lp/next"): web_reply(200),
    })
    clock = Clock(step=10.0)
    client = Client(transport=web, clock=clock)
    client.get("https://avenue.mcmaster.ca/d2l/lp/start")
    got = {c.name: (c.host, c.path, c.value, c.secure, c.expires) for c in client.received}
    assert got == {
        "hostonly": ("avenue.mcmaster.ca", "/", "fake-hostonly", True, None),
        "defpath": ("avenue.mcmaster.ca", "/d2l/lp", "fake-defpath", False, None),
        "dom": (".avenue.mcmaster.ca", "/d2l", "fake-dom", False, int(got["dom"][4])),
        "exp": ("avenue.mcmaster.ca", "/d2l/lp", "fake-exp", False, 1_799_878_981),
        "d2lSessionVal": ("avenue.cllmcmaster.ca", "/", "fake-cll-session", False, None),
    }, got
    times = {c.name: c.updated for c in client.received}
    first = [t for n, t in times.items() if n != "d2lSessionVal"]
    assert len(set(first)) == 1 and times["d2lSessionVal"] > first[0], times  # each response has its own time
    assert got["dom"][4] == int(first[0]) + 3600, (got["dom"], first)
    # The received cookies are in the jar and go to the next request of their host and path.
    client.get("https://avenue.mcmaster.ca/d2l/lp/next")
    sent = web.requests[-1].headers["Cookie"]
    assert sent.split("; ") == ["defpath=fake-defpath", "exp=fake-exp", "dom=fake-dom", "hostonly=fake-hostonly"], sent
    # A Max-Age=0 cookie deletes the jar cookie, and is recorded, so session.json drops the old one.
    web.routes[("GET", "https://avenue.mcmaster.ca/out")] = web_reply(200, cookies=["hostonly=; Max-Age=0; Path=/"])
    client.get("https://avenue.mcmaster.ca/out")
    assert client.received[-1].name == "hostonly" and client.received[-1].expires == 0
    assert "hostonly" not in {c.name for c in client.cookies()}


# The cookie jar sends each cookie only to its own host and path: a .login.microsoftonline.com
# cookie goes to login.microsoftonline.com and not to an Avenue host
def test_client_cookie_scope():
    from sources.session import Cookie
    from sources.client import Client

    now = QB_UPDATED
    jar = [Cookie(".login.microsoftonline.com", "ESTSAUTHPERSISTENT", "fake-ests", "/", True, None, now),
           Cookie("login.microsoftonline.com", "buid", "fake-buid", "/", True, None, now),
           Cookie("avenue.mcmaster.ca", "SimpleSAML", "fake-ssaml", "/", True, None, now),
           Cookie("avenue.cllmcmaster.ca", "d2lSessionVal", "fake-cll", "/d2l", True, None, now),
           Cookie("avenue.cllmcmaster.ca", "old", "fake-old", "/", True, now - 1, now - 100),
           Cookie("app.crowdmark.com", "cm", "fake-cm", "/", True, None, now)]
    want = {
        "https://login.microsoftonline.com/t/saml2": {"ESTSAUTHPERSISTENT=fake-ests", "buid=fake-buid"},
        "https://avenue.mcmaster.ca/login.php": {"SimpleSAML=fake-ssaml"},
        CLL + "/d2l/home": {"d2lSessionVal=fake-cll"},
        CLL + "/d2l": {"d2lSessionVal=fake-cll"},
        CLL + "/d2lx": set(),
        CLL + "/": set(),
        "https://app.crowdmark.com/api/v2/student/courses": {"cm=fake-cm"},
        "https://mcmaster.simplesyllabusca.com/doc/x": set(),
        "https://www.childsmath.ca/": set(),
    }
    web = FakeWeb({("GET", url): web_reply(200) for url in want})
    client = Client(cookies=jar, transport=web, clock=lambda: now)
    for url in want:
        client.request("GET", url)
    for req in web.requests:
        sent = set(req.headers["Cookie"].split("; ")) if "Cookie" in req.headers else set()
        assert sent == want[req.url], (req.url, sent)
    # The host rule itself: a host-only cookie does not go to a subdomain; a domain cookie does.
    from sources.client import domain_match

    assert not domain_match("avenue.mcmaster.ca", "evil.avenue.mcmaster.ca")
    assert not domain_match(".avenue.mcmaster.ca", "notavenue.mcmaster.ca")
    assert domain_match(".login.microsoftonline.com", "x.login.microsoftonline.com")


# The record types of the client do not show a cookie, a header or a body in repr (AC12)
def test_client_repr_no_secret():
    from sources.client import Client, Reply, Request, Response

    secret = "fake-secret-value"
    web = FakeWeb({("POST", CLL + "/p"): web_reply(200, body=secret, cookies=[f"s={secret}"])})
    client = Client(transport=web)
    r = client.request("POST", CLL + "/p", data={"SAMLResponse": secret})
    for obj in (web.requests[0], r, Reply(200, [("Set-Cookie", secret)], secret.encode()),
                Request("GET", CLL, {"Cookie": secret}, secret.encode()), *client.received, *client.cookies()):
        assert secret not in repr(obj) and secret not in str(obj), repr(obj)
    assert isinstance(r, Response)


# The default transport: urllib with no automatic redirect and no cookie handler. A local
# server on 127.0.0.1 answers, so no request goes to a site (AC60)
def test_client_urllib_transport():
    import http.server
    from sources.client import FetchError, Request, UrllibTransport

    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("User-Agent"), self.headers.get("Cookie")))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/target")
                self.send_header("Set-Cookie", "a=fake-a")
                self.send_header("Set-Cookie", "b=fake-b")
                body = b""
            elif self.path == "/missing":
                self.send_response(404)
                body = b"nothing"
            else:
                self.send_response(200)
                body = b"y" * 100
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        t = UrllibTransport(timeout=5, max_body=10)
        r = t(Request("GET", base + "/redirect", {"User-Agent": "fake-agent", "Cookie": "c=fake-c"}))
        assert r.status == 302 and ("Location", "/target") in r.headers, r
        assert [v for k, v in r.headers if k.lower() == "set-cookie"] == ["a=fake-a", "b=fake-b"], r.headers
        assert seen == [("/redirect", "fake-agent", "c=fake-c")], seen  # the redirect was not followed
        r = t(Request("GET", base + "/missing", {}))
        assert (r.status, r.body) == (404, b"nothing"), r
        r = t(Request("GET", base + "/big", {}))
        assert r.body == b"y" * 11, len(r.body)  # at most max_body + 1 bytes are read
    finally:
        srv.shutdown()
        srv.server_close()
    port = srv.server_address[1]  # closed now: a network error has no query in its text
    e = client_error(lambda: UrllibTransport(timeout=2)(Request("GET", f"http://127.0.0.1:{port}/x?code=fake-c", {})),
                     FetchError)
    assert "?" not in str(e) and "fake-c" not in str(e), str(e)


# ---- Spec MCT-001 Step 6: the Crowdmark and childsmath fetchers -----------------------------------
# All replies come from FakeWeb. No test sends a request to a site (AC60).

CM_API = "https://app.crowdmark.com/api"
CHM = "https://www.childsmath.ca/childsa/forms"
JSON_API = "application/vnd.api+json; charset=utf-8"


def json_reply(doc):
    return web_reply(200, ctype=JSON_API, body=json.dumps(doc))


def html_page(lines=(), hrefs=()):
    """A synthetic HTML page: each text line in its own <p>, then one <a> for each href."""
    import html as htmllib

    body = "".join(f"<p>{htmllib.escape(l)}</p>" for l in lines)
    body += "".join(f'<a href="{htmllib.escape(h)}">link</a>' for h in hrefs)
    return web_reply(200, ctype="text/html; charset=utf-8",
                     body=f"<html><head><title>childsmath</title></head><body>{body}</body></html>")


def site_cookie(host, name, value):
    from sources.session import Cookie

    assert value.startswith("fake-"), value
    return Cookie(host=host, name=name, value=value, path="/", secure=True, expires=None, updated=QB_UPDATED)


class capture_log:
    """Collect the records of the "mactrack" logger in self.records while the block runs."""

    def __enter__(self):
        import logging

        self.records, self.logger = [], logging.getLogger("mactrack")
        self.handler = logging.Handler()
        self.handler.emit = self.records.append
        self.logger.addHandler(self.handler)
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self.handler)

    def text(self):
        return "\n".join(r.getMessage() for r in self.records)


CM_COURSES = {"data": [{"id": "c1", "type": "courses", "attributes": {"name": "MATH 1ZA3 Fall 2026"}},
                       {"id": "c 2/x", "type": "courses", "attributes": {}}]}
CM_C2_ASSIGNMENTS = {
    "data": [{"id": 7, "attributes": {"due": "2026-11-01T03:59:00Z", "submitted-at": None,
                                      "marks-sent-at": "2026-11-05T15:00:00Z"},
              "relationships": {"exam-master": {"data": {"id": "em7"}}}}],
    "included": [{"id": "em7", "attributes": {"title": "Quiz 7", "total-points": "10"}}],
}
CM_C2_RESULTS = {"data": {"id": "7", "attributes": {"total-after-penalty": "8.5"}}}


def crowdmark_web(**replace):
    """The five Crowdmark answers of CM_COURSES; replace maps an API path to another reply."""
    routes = {
        "/v2/student/courses": json_reply(CM_COURSES),
        "/v2/student/assignments?filter[course]=c1": json_reply(PY_CM_ASSIGNMENTS),
        "/v1/student/results/a1": json_reply(PY_CM_RESULTS["a1"]),
        "/v2/student/assignments?filter[course]=c%202%2Fx": json_reply(CM_C2_ASSIGNMENTS),
        "/v1/student/results/7": json_reply(CM_C2_RESULTS),
    }
    routes.update(replace)
    return FakeWeb({("GET", CM_API + k): v for k, v in routes.items()})


# AC29 — the Crowdmark fetcher reads courses, assignments and the results of marked assignments
def test_fetch_crowdmark():
    from sources import crowdmark, parse
    from sources.client import Client

    web = crowdmark_web()
    out = crowdmark.fetch(Client([site_cookie("app.crowdmark.com", "cm_session", "fake-crowdmark")], transport=web))
    assert list(out) == ["items"], out
    assert web.urls() == [  # a2 and a3 have no marks sent, so their results are not read
        CM_API + "/v2/student/courses",
        CM_API + "/v2/student/assignments?filter[course]=c1",
        CM_API + "/v1/student/results/a1",
        CM_API + "/v2/student/assignments?filter[course]=c%202%2Fx",  # as encodeURIComponent() encodes it
        CM_API + "/v1/student/results/7",
    ], web.urls()
    assert {r.method for r in web.requests} == {"GET"}
    assert all(r.headers.get("Cookie") == "cm_session=fake-crowdmark" for r in web.requests)
    c1 = [{**i, "course": "MATH 1ZA3 Fall 2026"} for i in parse.crowdmark_items(PY_CM_ASSIGNMENTS, PY_CM_RESULTS)]
    assert out["items"][:3] == c1, out["items"]
    by = py_by_sid(out["items"])
    assert by["assignment:a1"] == {"source_id": "assignment:a1", "title": "Assignment 3", "due": "2026-10-09T03:59:00Z",
                                   "done": True, "mark": 19, "out_of": 24, "course": "MATH 1ZA3 Fall 2026"}
    assert by["assignment:a3"]["done"] is False and by["assignment:a3"]["mark"] is None, by["assignment:a3"]
    # A course with no name: {...i, course: undefined} of JavaScript gives no course key in the JSON.
    assert by["assignment:7"] == {"source_id": "assignment:7", "title": "Quiz 7", "due": "2026-11-01T03:59:00Z",
                                  "done": False, "mark": 8.5, "out_of": 10}, by["assignment:7"]
    assert len(out["items"]) == 4


# AC32 — Crowdmark: an HTML answer, a 401 or a sign-in redirect is `login needed`; another error fails the source
def test_fetch_crowdmark_html_is_login():
    from sources import crowdmark
    from sources.client import Client, FetchError, LoginNeeded

    cases = [
        {"/v2/student/courses": web_reply(200, ctype="text/html", body="<html><body>Sign in</body></html>")},
        {"/v2/student/assignments?filter[course]=c1": web_reply(401, ctype="application/json", body="{}")},
        {"/v1/student/results/a1": web_reply(302, location="https://app.crowdmark.com/sign-in")},
    ]
    for replace in cases:
        web = crowdmark_web(**replace)
        web.routes[("GET", "https://app.crowdmark.com/sign-in")] = web_reply(200, ctype="text/html", body="<form>")
        e = client_error(lambda: crowdmark.fetch(Client(transport=web)), LoginNeeded)
        assert e.url == CM_API + next(iter(replace)).partition("?")[0], (e.url, replace)  # AC13: no query
    web = crowdmark_web(**{"/v1/student/results/7": web_reply(500, ctype="application/json", body="{}")})
    e = client_error(lambda: crowdmark.fetch(Client(transport=web)), FetchError)
    assert str(e) == "500 from https://app.crowdmark.com/api/v1/student/results/7", str(e)


CHM_1B_ADMIN = ["Student Admin Page", "Log Out", "Your Courses:", PY_COURSE, *PY_ADMIN_LINES[1:]]
CHM_1Z_COURSE = "Math 1ZA3 F26"
CHM_1Z_ADMIN = ["Student Admin Page", "Log Out", "Your Courses:", CHM_1Z_COURSE,
                "Assignment #1", "(Due date: 11:59pm on Friday September 25)", "2/6",
                "Assignment #2", "(Due date: 11:59pm on Friday October 9)", "0/6"]
CHM_1Z_MARKS = ["Marks", "Assignment #1:", "5/6", "Test #1 Mark:", "Marks for the class not posted yet."]
CHM_1B_LINKS = ["https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1B03",
                "https://mcmaster.simplesyllabusca.com/en-US/doc/zz99abc/Fall-2026-MATH-1B03#grading",
                "marks.php", "mailto:someone@mcmaster.ca"]
CHM_1Z_LINKS = ["/childsa/forms/1zStuff/student_admin.php",
                "https://mcmaster.simplesyllabusca.com/en-US/doc/yy11def/Fall-2026-MATH-1ZA3"]


def childsmath_web(**replace):
    """The six GET pages of the two areas; replace maps "<area>/<page>" to another reply."""
    pages = {
        "1bStuff/student_admin.php": html_page(CHM_1B_ADMIN),
        "1bStuff/marks.php": html_page(PY_MARKS_LINES),
        "1bStuff/announce.php": html_page(["Announcements", "The course outline is in Simple Syllabus."], CHM_1B_LINKS),
        "1zStuff/student_admin.php": html_page(CHM_1Z_ADMIN),
        "1zStuff/marks.php": html_page(CHM_1Z_MARKS),
        "1zStuff/announce.php": html_page(["Announcements"], CHM_1Z_LINKS),
    }
    pages.update(replace)
    return FakeWeb({("GET", f"{CHM}/{k}"): v for k, v in pages.items()})


def chm_expected(admin, marks, label):
    from sources import parse

    return parse.apply_marks(parse.childsmath_items(admin, label), parse.parse_marks(marks), label)


# AC28 — childsmath: items and Simple Syllabus doc codes for both areas, GET requests only
def test_fetch_childsmath():
    from sources import childsmath
    from sources.client import Client

    web = childsmath_web()
    with capture_log() as log:
        out = childsmath.fetch(Client([site_cookie("www.childsmath.ca", "PHPSESSID", "fake-childsmath")], transport=web))
    assert log.records == [], log.text()
    assert web.urls() == [f"{CHM}/{a}/{p}" for a in ("1bStuff", "1zStuff")
                          for p in ("student_admin.php", "marks.php", "announce.php")], web.urls()
    assert [r.method for r in web.requests] == ["GET"] * 6  # spec 0001 AC78: the marks form is never sent
    assert all(r.body is None for r in web.requests)
    assert all(r.headers.get("Cookie") == "PHPSESSID=fake-childsmath" for r in web.requests)
    # The doc codes of the announcements pages, one for each code. The fetcher does not read the docs.
    assert out["syllabus_docs"] == [{"course": PY_COURSE, "code": "zz99abc"},
                                    {"course": CHM_1Z_COURSE, "code": "yy11def"}], out["syllabus_docs"]
    expected = (chm_expected(CHM_1B_ADMIN, PY_MARKS_LINES, PY_COURSE)
                + chm_expected(CHM_1Z_ADMIN, CHM_1Z_MARKS, CHM_1Z_COURSE))
    assert out["items"] == expected, out["items"]
    by = py_by_sid(out["items"])
    assert len(by) == len(out["items"]) == 9, sorted(by)
    a1 = by["Math 1B03 F26:Assignment #1"]
    assert (a1["mark"], a1["out_of"], a1["closed"], a1["done"]) == (7, 8, True, True), a1
    assert by["Math 1B03 F26:Test #1"] == {"source_id": "Math 1B03 F26:Test #1", "course": PY_COURSE,
                                           "title": "Test #1", "kind": "test", "mark": 31, "out_of": 40}
    assert by["Math 1ZA3 F26:Assignment #1"] == {
        "source_id": "Math 1ZA3 F26:Assignment #1", "course": CHM_1Z_COURSE, "title": "Assignment #1",
        "due": "2026-09-25T23:59", "progress": "2/6", "mark": 5, "out_of": 6}, by["Math 1ZA3 F26:Assignment #1"]
    assert by["Math 1ZA3 F26:Test #1"] == {"source_id": "Math 1ZA3 F26:Test #1", "course": CHM_1Z_COURSE,
                                           "title": "Test #1", "kind": "test"}  # not posted: no mark


# AC32 — childsmath: the login page (HTTP 200) or a log-in redirect fails the source
def test_fetch_childsmath_login_page():
    from sources import childsmath
    from sources.client import Client, LoginNeeded

    web = childsmath_web(**{"1bStuff/student_admin.php": html_page(PY_CM_LOGIN_PAGE)})
    e = client_error(lambda: childsmath.fetch(Client(transport=web)), LoginNeeded)
    assert e.url == f"{CHM}/1bStuff/student_admin.php", e.url
    assert web.urls() == [f"{CHM}/1bStuff/student_admin.php"], web.urls()  # the other area is not read
    # The first area fails with another error. The log-in redirect of the second area still fails the source.
    web = childsmath_web(**{"1bStuff/student_admin.php": web_reply(404, ctype="text/html", body="no"),
                            "1zStuff/marks.php": web_reply(302, location="https://www.childsmath.ca/log-in.php?code=fake-c")})
    web.routes[("GET", "https://www.childsmath.ca/log-in.php?code=fake-c")] = html_page(PY_CM_LOGIN_PAGE)
    with capture_log():
        e = client_error(lambda: childsmath.fetch(Client(transport=web)), LoginNeeded)
    assert e.url == f"{CHM}/1zStuff/marks.php" and "fake-" not in str(e), str(e)


# One area fails and is skipped; the other area gives items. No area read is an error of the source.
def test_fetch_childsmath_one_area():
    from sources import childsmath
    from sources.client import Client

    # The student is not in 1bStuff (404). The announcements page of 1zStuff is a log-in redirect with
    # a code in its query. As the .catch() of background.js, this costs only the doc codes.
    web = childsmath_web(**{"1bStuff/student_admin.php": web_reply(404, ctype="text/html", body="no"),
                            "1zStuff/announce.php": web_reply(302, location="https://www.childsmath.ca/login.php?code=fake-c")})
    web.routes[("GET", "https://www.childsmath.ca/login.php?code=fake-c")] = html_page(PY_CM_LOGIN_PAGE)
    with capture_log() as log:
        out = childsmath.fetch(Client(transport=web))
    assert out == {"items": chm_expected(CHM_1Z_ADMIN, CHM_1Z_MARKS, CHM_1Z_COURSE), "syllabus_docs": []}, out
    assert f"{CHM}/1bStuff/marks.php" not in web.urls()
    text = log.text()
    assert f"skipped childsmath 1bStuff: 404 from {CHM}/1bStuff/student_admin.php" in text, text
    assert f"childsmath 1zStuff announcements: login needed: {CHM}/1zStuff/announce.php" in text, text
    assert "?" not in text and "fake-" not in text, text
    # An area with no course label is skipped too.
    no_label = ["Student Admin Page", "Log Out", "Your Courses:", *PY_ADMIN_LINES[1:]]
    web = childsmath_web(**{"1zStuff/student_admin.php": html_page(no_label)})
    with capture_log() as log:
        out = childsmath.fetch(Client(transport=web))
    assert out["items"] == chm_expected(CHM_1B_ADMIN, PY_MARKS_LINES, PY_COURSE), out["items"]
    assert out["syllabus_docs"] == [{"course": PY_COURSE, "code": "zz99abc"}], out["syllabus_docs"]
    assert "skipped childsmath 1zStuff: ValueError" in log.text(), log.text()
    # No area read: the source fails.
    web = childsmath_web(**{"1bStuff/student_admin.php": web_reply(404, ctype="text/html", body="no"),
                            "1zStuff/marks.php": web_reply(500, ctype="text/html", body="no")})
    with capture_log():
        try:
            childsmath.fetch(Client(transport=web))
        except childsmath.NoArea as e:
            assert str(e) == "no childsmath course area could be read", str(e)
        else:
            raise AssertionError("no NoArea error")


# AC34 — no MyLab or Pearson fetcher in sources/ (a guard, not a red test)
def test_sources_no_mylab():
    files = sorted((ROOT / "sources").glob("*.py"))
    assert files, "no sources/*.py"
    for f in files:
        text = f.read_text().lower()
        assert "mylab" not in text and "pearson" not in text, f.name


# ---- Spec MCT-001 Step 7: the Avenue fetcher, outlines and Simple Syllabus -------------------------
# All replies come from FakeWeb. No test sends a request to a site (AC60). The fetcher catches the
# errors of the outline, so each test also examines the log: a FakeWeb error there is a test failure.

AV_API = CLL + "/d2l/api/le/1.45"
SS = "https://mcmaster.simplesyllabusca.com"
AV_C1, AV_C3 = "MATH_1ZA3_x_2269", "PHYSICS_1C03_x_2269"
AV_COURSES = {"Courses": [{"OrgUnitId": 111, "Code": AV_C1, "IsActive": True},
                          {"OrgUnitId": 222, "Code": "OLD_1A03_x_2249", "IsActive": False},
                          {"OrgUnitId": 333, "Code": AV_C3, "IsActive": True}]}
AV_QUIZ_NEXT = "/d2l/api/le/1.45/111/quizzes/?bookmark=fake-b2"  # a relative Next with a query string
AV_TOC_NO_OUTLINE = {"Modules": [{"Title": "Week 1", "Modules": [], "Topics": [
    {"Title": "Lecture 1", "TypeIdentifier": "File", "Url": "/content/enforced/111/lecture1.pdf"}]}]}


def av_toc(*topics):
    """A content TOC whose outline topics are in a module in a module, after a lecture topic."""
    return {"Modules": [{"Title": "Week 1", "Topics": AV_TOC_NO_OUTLINE["Modules"][0]["Topics"],
                         "Modules": [{"Title": "Course Info", "Topics": list(topics), "Modules": []}]}]}


def avenue_web(**replace):
    """The Avenue answers of AV_COURSES; replace maps a path below https://avenue.cllmcmaster.ca to another reply."""
    c1 = json.loads(json.dumps(PY_AVENUE))
    routes = {
        "/d2l/le/manageCourses/api/mycourses": json_reply(AV_COURSES),
        "/d2l/api/le/1.45/111/dropbox/folders/": json_reply(c1["folders"]),
        **{f"/d2l/api/le/1.45/111/dropbox/folders/{k}/submissions/": json_reply(v) for k, v in c1["subs"].items()},
        "/d2l/api/le/1.45/111/quizzes/": json_reply({"Objects": c1["quizzes"][:2], "Next": AV_QUIZ_NEXT}),
        AV_QUIZ_NEXT: json_reply({"Objects": c1["quizzes"][2:], "Next": None}),
        "/d2l/api/le/1.45/111/grades/": json_reply(c1["grades"]),
        "/d2l/api/le/1.45/111/grades/values/myGradeValues/": json_reply(c1["values"]),
        "/d2l/api/le/1.75/111/content/toc": json_reply(AV_TOC_NO_OUTLINE),
        "/d2l/api/le/1.45/333/dropbox/folders/": json_reply([]),
        "/d2l/api/le/1.45/333/quizzes/": json_reply({"Objects": [], "Next": None}),
        "/d2l/api/le/1.45/333/grades/": json_reply(PY_AVENUE_TEXT_GRADES["grades"]),
        "/d2l/api/le/1.45/333/grades/values/myGradeValues/": json_reply(PY_AVENUE_TEXT_GRADES["values"]),
        "/d2l/api/le/1.75/333/content/toc": json_reply({"Modules": []}),
    }
    routes.update(replace)
    return FakeWeb({("GET", CLL + k): v for k, v in routes.items()})


class av_calls:
    """The outline callbacks of the Avenue fetcher; each call goes to self.files or self.categories."""

    def __init__(self, fail=None):
        self.files, self.categories, self.fail = [], [], fail

    def outline_file(self, course, data, ctype):
        self.files.append((course, data, ctype))
        if self.fail:
            raise self.fail

    def store_categories(self, course, categories):
        self.categories.append((course, categories))


def av_fetch(web, calls=None):
    """Run the Avenue fetcher with an Avenue cookie, and give (result, callbacks, log text)."""
    from sources import avenue
    from sources.client import Client

    calls = calls or av_calls()
    client = Client([site_cookie("avenue.cllmcmaster.ca", "d2lSessionVal", "fake-avenue")], transport=web)
    with capture_log() as log:
        out = avenue.fetch(client, calls.outline_file, calls.store_categories)
    text = log.text()
    assert "FakeWeb" not in text and "AssertionError" not in text, text
    assert "?" not in text and "fake-" not in text, text  # AC12, AC13: no query string and no secret
    return out, calls, text


def av_expected(code, data):
    from sources import parse

    r = parse.avenue_items(json.loads(json.dumps({**data, "code": code})))
    return ([{**i, "course": code} for i in r["items"]],
            [{"course": code}] + [{**m, "course": code} for m in r["category_marks"]],
            [{"course": code}] + [{**i, "course": code} for i in r["course_info"]])


def av_items():
    """The items of avenue_web() with no change."""
    return av_expected(AV_C1, PY_AVENUE)[0] + av_expected(AV_C3, PY_AVENUE_TEXT_GRADES)[0]


# AC24 — the Avenue fetcher: inactive course skipped, Next page followed, items, category_marks and course_info
def test_fetch_avenue():
    web = avenue_web()
    out, calls, text = av_fetch(web)
    assert text == "", text
    api1, api3 = AV_API + "/111", AV_API + "/333"
    assert web.urls() == [
        CLL + "/d2l/le/manageCourses/api/mycourses",
        api1 + "/dropbox/folders/", *(f"{api1}/dropbox/folders/{k}/submissions/" for k in (11, 12, 13)),
        api1 + "/quizzes/", CLL + AV_QUIZ_NEXT, api1 + "/grades/", api1 + "/grades/values/myGradeValues/",
        CLL + "/d2l/api/le/1.75/111/content/toc",
        api3 + "/dropbox/folders/", api3 + "/quizzes/", api3 + "/grades/", api3 + "/grades/values/myGradeValues/",
        CLL + "/d2l/api/le/1.75/333/content/toc",
    ], web.urls()  # spec 0001 AC53: the inactive course 222 is not read
    assert {r.method for r in web.requests} == {"GET"}
    assert all(r.headers.get("Cookie") == "d2lSessionVal=fake-avenue" for r in web.requests)
    i1, m1, n1 = av_expected(AV_C1, PY_AVENUE)
    i3, m3, n3 = av_expected(AV_C3, {**PY_AVENUE_TEXT_GRADES, "folders": [], "quizzes": []})
    assert out == {"items": i1 + i3, "category_marks": m1 + m3, "course_info": n1 + n3,
                   "syllabus_docs": [], "syllabus_login": False}, out
    by = py_by_sid(out["items"])
    assert by["quiz:504"]["course"] == AV_C1 and by["quiz:504"]["title"] == "Quiz 4", by["quiz:504"]  # from the Next page
    assert by["grade:705"] == {"source_id": "grade:705", "title": "Lab 1", "mark": None, "out_of": 10,
                               "done": False, "course": AV_C3}, by["grade:705"]
    assert out["category_marks"] == [{"course": AV_C1}, {"name": "Online Homework", "value": 90, "course": AV_C1},
                                     {"course": AV_C3}], out["category_marks"]
    assert out["course_info"][:2] == [{"course": AV_C1}, {"course": AV_C3}], out["course_info"]
    assert {"name": "Lab Room", "value": "ABB 102", "course": AV_C3} in out["course_info"], out["course_info"]
    assert all("weight" not in i for i in out["items"])  # spec 0001 AC52
    assert calls.files == [] and calls.categories == []  # no outline topic


# A tool that answers with an error gives the empty value; a login page fails the source
def test_fetch_avenue_optional():
    from sources import avenue
    from sources.client import Client, LoginNeeded

    web = avenue_web(**{"/d2l/api/le/1.45/111/dropbox/folders/": web_reply(404, ctype="text/html", body="no"),
                        AV_QUIZ_NEXT: web_reply(403, ctype="application/json", body="{}"),
                        "/d2l/api/le/1.45/333/grades/": web_reply(500, ctype="application/json", body="{}")})
    out, _, text = av_fetch(web)
    assert not any("/submissions/" in u for u in web.urls()), web.urls()  # no folders, so no submissions
    c1 = json.loads(json.dumps(PY_AVENUE))
    i1, m1, n1 = av_expected(AV_C1, {**c1, "folders": [], "subs": {}, "quizzes": c1["quizzes"][:2]})
    i3, m3, _ = av_expected(AV_C3, {"values": PY_AVENUE_TEXT_GRADES["values"]})
    assert out["items"] == i1 + i3 and out["category_marks"] == m1 + m3, out
    assert out["course_info"] == n1 + [{"course": AV_C3}], out["course_info"]  # no grades: no Text items
    for url, status in ((AV_API + "/111/dropbox/folders/", 404), (AV_API + "/111/quizzes/", 403),
                        (AV_API + "/333/grades/", 500)):
        assert f"skipped {url}: {status} from {url}" in text, text
    # A login page fails the source: a redirect to the Avenue login, an HTML answer, and a 401.
    login = CLL + "/d2l/login?sessionExpired=1&target=fake-target"
    for path, reply in (("/d2l/api/le/1.45/111/grades/values/myGradeValues/", web_reply(302, location=login)),
                        ("/d2l/api/le/1.45/333/quizzes/", web_reply(200, ctype="text/html", body="<p>Log in</p>")),
                        ("/d2l/le/manageCourses/api/mycourses", web_reply(401, ctype="application/json", body="{}"))):
        web = avenue_web(**{path: reply})
        web.routes[("GET", login)] = web_reply(200, ctype="text/html", body="<form>")
        calls = av_calls()
        e = client_error(lambda: avenue.fetch(Client(transport=web), calls.outline_file, calls.store_categories),
                         LoginNeeded)
        assert e.url == CLL + path and "fake-" not in str(e), (e.url, path)


# AC25 — an outline file goes to outline_file(): PDF and DOCX by the file extension or by the Content-Type
def test_fetch_avenue_outline_file():
    cases = [  # (topic Url, Content-Type of the answer, the ctype of the callback or None)
        ("/content/enforced/111/MATH1ZA3_Outline.pdf", "application/octet-stream", "application/pdf"),
        ("/content/enforced/111/Outline.DOCX?ou=111", "text/html", DOCX),
        ("/d2l/le/content/111/topics/files/download/9/DirectFileTopicDownload", "application/pdf", "application/pdf"),
        ("/d2l/le/content/111/topics/files/download/9/DirectFileTopicDownload",
         "application/vnd.openxmlformats-officedocument.wordprocessingml.document", DOCX),
        ("/d2l/le/content/111/topics/files/download/9/DirectFileTopicDownload", "image/png", None),
        ("/content/enforced/111/outline.txt", "text/plain", None),
    ]
    for url, ctype, expected in cases:
        topic = {"Title": "Course Outline", "TypeIdentifier": "File", "Url": url}
        later = {"Title": "Outline (old)", "TypeIdentifier": "File", "Url": "/content/enforced/111/old.pdf"}
        web = avenue_web(**{"/d2l/api/le/1.75/111/content/toc": json_reply(av_toc(topic, later)),
                            url: web_reply(200, ctype=ctype, body=b"%PDF-fake outline bytes")})
        out, calls, text = av_fetch(web)
        assert CLL + url in web.urls() and CLL + later["Url"] not in web.urls(), web.urls()  # the first hit wins
        assert CLL + "/content/enforced/111/lecture1.pdf" not in web.urls()  # only the outline topic is read
        if expected:
            assert calls.files == [(AV_C1, b"%PDF-fake outline bytes", expected)], (url, ctype, calls.files)
            assert text == "", text
        else:
            assert calls.files == [], (url, ctype, calls.files)
            assert text == f"outline is not a PDF or DOCX for {AV_C1}, skipped", text
        assert calls.categories == [] and out["syllabus_docs"] == []
        assert out["items"] == av_items()
    # A title match is case-insensitive ("SYLLABUS"); a topic with no Url, or of another type, is skipped.
    for topic, log_text in (({"Title": "SYLLABUS", "TypeIdentifier": "Link", "Url": "https://example.com/syllabus"},
                             f"outline topic for {AV_C1} is an unsupported Link, skipped"),
                            ({"Title": "Course Outline", "TypeIdentifier": "File", "Url": None}, "")):
        web = avenue_web(**{"/d2l/api/le/1.75/111/content/toc": json_reply(av_toc(topic))})
        out, calls, text = av_fetch(web)
        assert text == log_text and calls.files == [] and calls.categories == [], (text, calls.files)
        assert not any("example.com" in u for u in web.urls()), web.urls()


AV_QUICKLINK = "/d2l/common/dialogs/quickLink/quickLink.d2l?ou=111&type=lti&rcode=fake-rcode"
AV_COMPONENT = CLL + "/d2l/le/lti/111/componentLaunch/5?ou=111"
AV_TOOL = CLL + "/d2l/le/lti/111/toolLaunch/45/678?resourceCode=MCM-SS-1&ou=111"
SS_DOC_JSON = {"items": [{"doc_data": {"components": [
    {"html": "<table><tr><th>Component</th><th>Weight</th></tr>"
             "<tr><td>Assignments</td><td>20%</td></tr><tr><td>Final Exam</td><td>50%</td></tr></table>"},
    {"html": None}, {"html": "<p>No table here, 10%</p>"}]}}]}
SS_DOC_CATEGORIES = [{"name": "Assignments", "weights": ["20%"]}, {"name": "Final Exam", "weights": ["50%"]}]


def lti_form(action, *fields, method="post"):
    import html as htmllib

    inputs = "".join(f'<input type="hidden" name="{n}" value="{htmllib.escape(v)}">' for n, v in fields)
    return web_reply(200, ctype="text/html; charset=utf-8",
                     body=f'<html><body><form method="{method}" action="{htmllib.escape(action)}">{inputs}'
                          f'<input type="submit"></form><script>document.forms[0].submit()</script></body></html>')


def lti_web(tool_page=None, ss=None):
    """The Avenue answers with a Simple Syllabus LTI outline topic for course 111, and the LTI chain of
    the probe: quickLink -> componentLaunch -> toolLaunch -> 2 form hops -> sso-redirect -> api2.
    ss maps a Simple Syllabus path, or a (method, path) pair, to another reply."""
    topic = {"Title": "Course Syllabus", "TypeIdentifier": "Link", "Url": AV_QUICKLINK}
    web = avenue_web(**{"/d2l/api/le/1.75/111/content/toc": json_reply(av_toc(topic))})
    page = "<html><script>launch('/d2l/le/lti/111/toolLaunch/45/678?resourceCode=MCM-SS-1&amp;ou=111');</script></html>"
    web.routes.update({
        ("GET", CLL + AV_QUICKLINK): web_reply(302, location=AV_COMPONENT),
        ("GET", AV_COMPONENT): web_reply(200, ctype="text/html", body=page),
        ("GET", AV_TOOL): tool_page or lti_form(SS + "/ui/lti-login", ("iss", CLL), ("login_hint", "fake-hint"),
                                                method="get"),
        ("GET", CLL + "/d2l/lti/authenticate?state=fake-state"): lti_form(
            SS + "/ui/lti-launch", ("id_token", "fake-id-token"), ("state", "fake-state")),
    })
    routes = {
        ("POST", "/ui/lti-login"): web_reply(302, location=CLL + "/d2l/lti/authenticate?state=fake-state"),
        ("POST", "/ui/lti-launch"): web_reply(302, location="/en-US/sso-redirect?doc_url=%2Fdoc%2Fab12cd"),
        ("GET", "/en-US/sso-redirect?doc_url=%2Fdoc%2Fab12cd"): web_reply(200, ctype="text/html", body="<p>doc</p>"),
        ("GET", "/api2/doc-full-page-get?code=ab12cd"): json_reply(SS_DOC_JSON),
    }
    routes.update({(("GET", k) if isinstance(k, str) else k): v for k, v in (ss or {}).items()})
    web.routes.update({(m, SS + p): v for (m, p), v in routes.items()})
    return web


# AC26 — the LTI outline: quickLink, componentLaunch, toolLaunch, each form sent with POST, then api2
def test_fetch_avenue_outline_lti():
    from urllib.parse import parse_qsl

    web = lti_web()
    out, calls, text = av_fetch(web)
    assert text == "", text
    assert calls.categories == [(AV_C1, SS_DOC_CATEGORIES)], calls.categories
    assert calls.files == [] and out["syllabus_docs"] == [] and out["syllabus_login"] is False, out
    chain = [(r.method, r.url) for r in web.requests if "lti" in r.url or SS in r.url or "quickLink" in r.url]
    assert chain == [
        ("GET", CLL + AV_QUICKLINK), ("GET", AV_COMPONENT), ("GET", AV_TOOL),
        ("POST", SS + "/ui/lti-login"),  # the form has method="get", but an LTI form is always sent with POST
        ("GET", CLL + "/d2l/lti/authenticate?state=fake-state"),
        ("POST", SS + "/ui/lti-launch"), ("GET", SS + "/en-US/sso-redirect?doc_url=%2Fdoc%2Fab12cd"),
        ("GET", SS + "/api2/doc-full-page-get?code=ab12cd"),
    ], chain
    posts = [r for r in web.requests if r.method == "POST"]
    assert [parse_qsl(r.body.decode()) for r in posts] == [
        [("iss", CLL), ("login_hint", "fake-hint")], [("id_token", "fake-id-token"), ("state", "fake-state")]]
    assert all(r.headers["Content-Type"] == "application/x-www-form-urlencoded" for r in posts)
    assert out["items"] == av_items()
    # At most 6 form hops: a doc after the sixth POST is read; a form after it is not sent.
    for doc_at, expected in ((6, [(AV_C1, SS_DOC_CATEGORIES)]), (7, [])):
        n = {"posts": 0}

        def loop(req, doc_at=doc_at):
            n["posts"] += 1
            if n["posts"] == doc_at:
                return web_reply(303, location=SS + "/en-US/sso-redirect?doc_url=%2Fdoc%2Fab12cd")
            return lti_form(SS + "/ui/loop", ("hop", str(n["posts"])))

        web = lti_web(tool_page=lti_form(SS + "/ui/loop", ("hop", "0")), ss={("POST", "/ui/loop"): loop})
        out, calls, text = av_fetch(web)
        assert n["posts"] == 6, (doc_at, n)
        assert calls.categories == expected, (doc_at, calls.categories)
        if not expected:
            assert text == f"outline for {AV_C1}: Simple Syllabus launch did not reach a doc", text
            assert SS + "/api2/doc-full-page-get?code=ab12cd" not in web.urls()
    # A toolLaunch page with no form, and a componentLaunch page with no toolLaunch path, store no outline.
    web = lti_web(tool_page=web_reply(200, ctype="text/html", body="<p>no form</p>"))
    out, calls, text = av_fetch(web)
    assert calls.categories == [] and text == f"outline for {AV_C1}: Simple Syllabus launch did not reach a doc", text
    web = lti_web()
    web.routes[("GET", AV_COMPONENT)] = web_reply(200, ctype="text/html", body="<p>no launch</p>")
    out, calls, text = av_fetch(web)
    assert calls.categories == [], calls.categories
    assert text == (f"outline for {AV_C1}: no toolLaunch path behind "
                    f"{CLL}/d2l/common/dialogs/quickLink/quickLink.d2l"), text


# AC27 — an LTI form whose action origin is not Avenue or Simple Syllabus is not sent; no outline is stored
def test_fetch_avenue_lti_bad_origin():
    for action, shown in (("https://avenue.mcmaster.ca/d2l/lti/fake", "https://avenue.mcmaster.ca"),
                          ("https://evil.example/collect?x=1", "https://evil.example"),
                          ("http://mcmaster.simplesyllabusca.com/ui/lti-login", "http://mcmaster.simplesyllabusca.com"),
                          ("https://mcmaster.simplesyllabusca.com:8443/ui/lti-login", "https://mcmaster.simplesyllabusca.com"),
                          ("https://avenue.cllmcmaster.ca@evil.example/ui", "https://evil.example")):
        web = lti_web(tool_page=lti_form(action, ("id_token", "fake-id-token")))
        out, calls, text = av_fetch(web)
        assert not any(r.method == "POST" for r in web.requests), (action, web.urls())
        assert web.urls()[-1] == CLL + "/d2l/api/le/1.75/333/content/toc", web.urls()  # nothing after the refusal
        assert calls.categories == [] and calls.files == [], calls.categories
        assert text == f"outline for {AV_C1}: LTI form posts to {shown}, refused", text
        assert out["syllabus_login"] is False and out["items"] == av_items(), out


# AC27 (review finding) — a 307 or 308 after an LTI form post sends the form again only to Avenue or
# Simple Syllabus; to another allowlisted host it sends nothing, and no outline is stored
def test_fetch_avenue_lti_resend_host():
    for status in (307, 308):
        for target, sent in (("https://login.microsoftonline.com/fake", False), ("https://app.crowdmark.com/fake", False),
                             (SS + "/ui/lti-launch-2", True)):
            web = lti_web(ss={("POST", "/ui/lti-launch"): web_reply(status, location=target),
                              ("POST", "/ui/lti-launch-2"): web_reply(
                                  302, location="/en-US/sso-redirect?doc_url=%2Fdoc%2Fab12cd")})
            out, calls, text = av_fetch(web)
            posts = [r.url for r in web.requests if r.method == "POST"]
            assert (target in posts) is sent, (status, target, posts)
            assert not any(u.startswith(("https://login.microsoftonline.com", "https://app.crowdmark.com"))
                           for u in web.urls()), (status, target, web.urls())
            if sent:
                assert calls.categories == [(AV_C1, SS_DOC_CATEGORIES)], (status, calls.categories)
            else:
                assert calls.categories == [], (status, target, calls.categories)
                assert "fake-" not in text and "?" not in text, text
            assert out["items"] == av_items(), out


# AC25 — a direct Simple Syllabus /doc/<code> link goes to the deferred list; doc_categories() reads it
def test_fetch_avenue_direct_doc():
    from sources import avenue
    from sources.client import Client, LoginNeeded

    topic = {"Title": "Course Outline", "TypeIdentifier": "Link",
             "Url": SS + "/en-US/doc/l42gfm2l4/Fall-2026-MATH-1B03-C02-Linear-Algebra-I"}
    web = avenue_web(**{"/d2l/api/le/1.75/333/content/toc": json_reply(av_toc(topic))})
    out, calls, text = av_fetch(web)
    assert out["syllabus_docs"] == [{"course": AV_C3, "code": "l42gfm2l4"}], out["syllabus_docs"]
    assert not any(SS in u for u in web.urls()), web.urls()  # the sync reads the doc after all sources
    assert calls.categories == [] and calls.files == [] and text == "", text
    # The sync reads a deferred doc with doc_categories(); the code is encoded as encodeURIComponent() does.
    web = FakeWeb({("GET", SS + "/api2/doc-full-page-get?code=l42gfm2l4"): json_reply(SS_DOC_JSON),
                   ("GET", SS + "/api2/doc-full-page-get?code=a%20b%2Fc"): json_reply(SS_DOC_JSON)})
    assert avenue.doc_categories(Client(transport=web), "l42gfm2l4") == SS_DOC_CATEGORIES
    assert avenue.doc_categories(Client(transport=web), "a b/c") == SS_DOC_CATEGORIES
    # With no Simple Syllabus session, api2 answers with HTML: login needed.
    web = FakeWeb({("GET", SS + "/api2/doc-full-page-get?code=l42gfm2l4"):
                   web_reply(200, ctype="text/html", body="<p>Sign in</p>")})
    e = client_error(lambda: avenue.doc_categories(Client(transport=web), "l42gfm2l4"), LoginNeeded)
    assert e.url == SS + "/api2/doc-full-page-get", e.url


# A content or outline failure is logged and costs no items
def test_fetch_avenue_outline_error_keeps_items():
    from sources.client import Client

    items = av_items()
    _, m1, n1 = av_expected(AV_C1, PY_AVENUE)
    _, m3, n3 = av_expected(AV_C3, PY_AVENUE_TEXT_GRADES)
    m, n = m1 + m3, n1 + n3
    toc = CLL + "/d2l/api/le/1.75/111/content/toc"
    pdf = {"Title": "Outline", "TypeIdentifier": "File", "Url": "/content/enforced/333/outline.pdf"}
    cases = [
        ({"/d2l/api/le/1.75/111/content/toc": web_reply(500, ctype="application/json", body="{}")}, None,
         f"content for {AV_C1}: 500 from {toc}"),
        ({"/d2l/api/le/1.75/111/content/toc": web_reply(200, ctype="text/html", body="<p>Log in</p>")}, None,
         f"content for {AV_C1}: login needed: {toc}"),
        ({"/d2l/api/le/1.75/333/content/toc": json_reply(av_toc(pdf)),
          pdf["Url"]: web_reply(404, ctype="text/html", body="no")}, None,
         f"outline for {AV_C3}: 404 from {CLL}{pdf['Url']}"),
        # A callback error (for example a PDF with no categories) gives only the class name in the log.
        ({"/d2l/api/le/1.75/333/content/toc": json_reply(av_toc(pdf)),
          pdf["Url"]: web_reply(200, ctype="application/pdf", body=b"%PDF-fake")}, ValueError("fake-detail"),
         f"outline for {AV_C3}: ValueError"),
    ]
    for replace, fail, log_text in cases:
        web = avenue_web(**replace)
        out, calls, text = av_fetch(web, av_calls(fail))
        assert out["items"] == items, (log_text, out["items"])
        assert out["category_marks"] == m and out["course_info"] == n, out
        assert text == log_text, text
        assert out["syllabus_login"] is False
    # The second course is still read after an outline error of the first course.
    web = lti_web(tool_page=web_reply(500, ctype="text/html", body="no"))
    out, calls, text = av_fetch(web)
    assert out["items"] == items and web.urls()[-1] == CLL + "/d2l/api/le/1.75/333/content/toc", web.urls()
    assert text == f"outline for {AV_C1}: 500 from {CLL}/d2l/le/lti/111/toolLaunch/45/678", text


# AC43 input — a login page in the Simple Syllabus LTI replay does not fail the Avenue source; it is a flag
def test_fetch_avenue_syllabus_login_flag():
    items = av_items()
    sso = SS + "/api2/doc-full-page-get"
    cases = [  # api2 answers with HTML, then an LTI hop that ends at the Avenue login
        (lti_web(ss={"/api2/doc-full-page-get?code=ab12cd": web_reply(200, ctype="text/html", body="<p>Sign in</p>")}),
         f"outline for {AV_C1}: login needed: {sso}"),
        (lti_web(ss={("POST", "/ui/lti-launch"): web_reply(302, location=CLL + "/d2l/login?target=fake-t")}),
         f"outline for {AV_C1}: login needed: {SS}/ui/lti-launch"),
    ]
    cases[1][0].routes[("GET", CLL + "/d2l/login?target=fake-t")] = web_reply(200, ctype="text/html", body="<form>")
    for web, log_text in cases:
        out, calls, text = av_fetch(web)
        assert out["syllabus_login"] is True, out
        assert out["items"] == items and calls.categories == [], out["items"]
        assert text == log_text, text
    # The chain goes through the Simple Syllabus /ui/lti-login page: that path is not a login page.
    out, calls, _ = av_fetch(lti_web())
    assert out["syllabus_login"] is False and calls.categories == [(AV_C1, SS_DOC_CATEGORIES)]
    # A login page for an outline file of Avenue is not a Simple Syllabus login.
    pdf = {"Title": "Outline", "TypeIdentifier": "File", "Url": "/content/enforced/111/outline.pdf"}
    web = avenue_web(**{"/d2l/api/le/1.75/111/content/toc": json_reply(av_toc(pdf)),
                        pdf["Url"]: web_reply(401, ctype="text/html", body="no")})
    out, calls, text = av_fetch(web)
    assert out["syllabus_login"] is False and out["items"] == items, out
    assert text == f"outline for {AV_C1}: login needed: {CLL}{pdf['Url']}", text

# ---- Spec MCT-001 Step 8: the SSO replay ------------------------------------------------------------
# Each chain is synthetic. Its form is the Avenue chain of the probe (exploration, "Probe result (Q1)").

MS = "https://login.microsoftonline.com"
SAML2 = MS + "/tenant-id/saml2?SAMLRequest=fake-saml-request&RelayState=fake-relay-q"
ACS = "https://avenue.mcmaster.ca/sp/module.php/saml/sp/saml2-acs.php/default-sp"
SSOLOGIN = CLL + "/d2l/lp/auth/login/ssologin.d2l?guid=fake-guid&target=%2Fd2l%2Fhome"
CHM_CODE = CHM + "/macid_login.php?code=fake-oauth-code&session_state=fake-session-state"


def ms_jar():
    """The Microsoft cookies of the browser, and an expired Avenue session."""
    return [site_cookie(".login.microsoftonline.com", "ESTSAUTHPERSISTENT", "fake-ests-persistent"),
            site_cookie("login.microsoftonline.com", "buid", "fake-buid"),
            site_cookie("avenue.cllmcmaster.ca", "d2lSessionVal", "fake-expired-d2l")]


def saml_page(action=ACS, extra="", forms=1, method="POST"):
    """The Entra page with one auto-submit form, as the probe saw it."""
    form = (f'<form method="{method}" name="hiddenform" action="{action}">'
            '<input type="hidden" name="SAMLResponse" value="fake-saml-response">'
            f'<input type="hidden" name="RelayState" value="fake-relay">{extra}'
            '<noscript><p>Script is disabled. Click Submit to continue.</p><input type="submit" value="Submit"></noscript>'
            '</form>')
    return web_reply(200, ctype="text/html; charset=utf-8",
                     body=f"<html><head><title>Working...</title></head><body>{form * forms}"
                          "<script>window.setTimeout('document.forms[0].submit()', 0);</script></body></html>")


def avenue_sso_web(saml=None):
    """The Avenue chain of the probe: login.php -> Entra /saml2 (form) -> POST to the ACS -> login.php
    -> ssologin.d2l -> /d2l/home. login.php sends to ssologin.d2l only with the SimpleSAML cookie."""
    def login_php(req):
        if "SimpleSAMLAuthToken=fake-ssaml-token" in req.headers.get("Cookie", ""):
            return web_reply(302, location=SSOLOGIN)
        return web_reply(302, location=SAML2)

    return FakeWeb({
        ("GET", "https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome"): login_php,
        ("GET", SAML2): saml or saml_page(),
        ("POST", ACS): web_reply(303, location="/login.php?target=%2Fd2l%2Fhome",
                                 cookies=["SimpleSAMLAuthToken=fake-ssaml-token; Path=/; Secure; HttpOnly"]),
        ("GET", SSOLOGIN): web_reply(302, location="/d2l/home",
                                     cookies=["d2lSessionVal=fake-new-d2l; Path=/; Secure; HttpOnly"]),
        ("GET", CLL + "/d2l/home"): web_reply(200, ctype="text/html",
                                              body="<html><head><title>Unsupported Browser</title></head></html>"),
    })


def sso_run(web, source):
    """Do the replay of source with ms_jar(). Give (Response or ReplayStopped, client, log text)."""
    import logging

    from sources import sso
    from sources.client import Client, LoginNeeded

    client = Client(cookies=ms_jar(), transport=web, clock=lambda: QB_UPDATED)
    level = sso.log.level
    sso.log.setLevel(logging.INFO)  # the success record has level INFO
    try:
        with capture_log() as log:
            try:
                out = sso.replay(client, source)
            except LoginNeeded as e:
                assert isinstance(e, sso.ReplayStopped), type(e)
                out = e
    finally:
        sso.log.setLevel(level)
    return out, client, log.text()


def assert_no_secret(*texts):
    """No fake- value, no query string and no form field value in an error or a log text (AC12, AC13, R6)."""
    for text in texts:
        assert "fake-" not in text and "?" not in text and "code=" not in text, text


def assert_stopped(out, web, source, url, why):
    from sources.sso import ReplayStopped

    assert isinstance(out, ReplayStopped), out
    assert str(out) == f"login needed: SSO replay for {source} stopped at {url}: {why}", str(out)
    assert not any(r.method == "POST" for r in web.requests), [(r.method, r.url) for r in web.requests]


# The start URLs are the login entry URLs of SITES in extension/parse.js (spec 0002 AC22, AC23)
def test_sso_start_urls():
    from sources import sso

    src = (EXT / "parse.js").read_text()
    logins = re.findall(r"login: '([^']+)'", src)
    assert logins == [sso.AVENUE_START, sso.CHILDSMATH_START], logins
    assert sso.AVENUE_START == "https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome"
    assert sso.MAX_HOPS == 20


# AC35, AC37 — the six requests of the probe chain; ESTSAUTHPERSISTENT goes only to
# login.microsoftonline.com; the SAMLResponse form is sent with POST to the Avenue ACS; success at /d2l/home
def test_sso_avenue_chain():
    from urllib.parse import parse_qsl

    web = avenue_sso_web()
    r, client, log = sso_run(web, "avenue")
    assert (r.status, r.url) == (200, CLL + "/d2l/home"), r
    assert [(q.method, q.url) for q in web.requests] == [
        ("GET", "https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome"), ("GET", SAML2), ("POST", ACS),
        ("GET", "https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome"), ("GET", SSOLOGIN),
        ("GET", CLL + "/d2l/home")], web.urls()
    for q in web.requests:
        sent = q.headers.get("Cookie", "")
        assert ("ESTSAUTHPERSISTENT=fake-ests-persistent" in sent) == q.url.startswith(MS + "/"), (q.url, sent)
    post = web.requests[2]
    assert parse_qsl(post.body.decode()) == [("SAMLResponse", "fake-saml-response"), ("RelayState", "fake-relay")]
    assert post.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert {(c.name, c.value) for c in client.received} == {
        ("SimpleSAMLAuthToken", "fake-ssaml-token"), ("d2lSessionVal", "fake-new-d2l")}, client.received
    assert "d2lSessionVal=fake-new-d2l" in client.cookie_header(CLL + "/d2l/api/lp/1.0/users/whoami")
    # Five hops: four redirects and one form submission (AC39 counts these).
    assert log == f"SSO replay for avenue reached {CLL}/d2l/home after 5 hops", log
    assert_no_secret(log)
    # A /d2l/home with a 200 answer is the success page; the same URL with a 500 answer is not.
    web = avenue_sso_web()
    web.routes[("GET", CLL + "/d2l/home")] = web_reply(500, ctype="text/html", body="<p>error</p>")
    out, _, log = sso_run(web, "avenue")
    assert str(out) == f"login needed: SSO replay for avenue stopped at {CLL}/d2l/home: status 500", str(out)
    assert_no_secret(str(out), log)


# AC36 — the childsmath chain: the authorize URL, a redirect with an OAuth code, success at main_intro.php.
# The code never goes to a log or an error text (risk R6).
def test_sso_childsmath_chain():
    from sources import sso

    web = FakeWeb({
        ("GET", sso.CHILDSMATH_START): web_reply(302, location=CHM_CODE),
        ("GET", CHM_CODE): web_reply(302, location="main_intro.php", cookies=["PHPSESSID=fake-php; Path=/; Secure"]),
        ("GET", CHM + "/main_intro.php"): web_reply(200, ctype="text/html", body="<p>Welcome</p>"),
    })
    r, client, log = sso_run(web, "childsmath")
    assert (r.status, r.url) == (200, CHM + "/main_intro.php"), r
    assert web.urls() == [sso.CHILDSMATH_START, CHM_CODE, CHM + "/main_intro.php"], web.urls()
    assert [q.method for q in web.requests] == ["GET"] * 3
    sent = [q.headers.get("Cookie", "") for q in web.requests]
    assert "ESTSAUTHPERSISTENT=fake-ests-persistent" in sent[0], sent
    assert not any("ESTSAUTH" in s for s in sent[1:]), sent
    assert "PHPSESSID=fake-php" in sent[2], sent
    assert [(c.name, c.value) for c in client.received] == [("PHPSESSID", "fake-php")]
    assert log == f"SSO replay for childsmath reached {CHM}/main_intro.php after 2 hops", log
    assert_no_secret(log)
    # The code page answers with the childsmath login page: the replay stops, and the error text and
    # the log have the URL with no code.
    web.routes[("GET", CHM_CODE)] = html_page(PY_CM_LOGIN_PAGE)
    out, _, log = sso_run(web, "childsmath")
    assert_stopped(out, web, "childsmath", CHM + "/macid_login.php", "no redirect and no form")
    assert out.url == CHM + "/macid_login.php"
    assert_no_secret(str(out), repr(out), log)


# AC38, risk R8 — a SAMLResponse form whose action host is not the form host of the source is not
# submitted; the replay stops with login needed
def test_sso_form_off_list():
    from sources import sso

    for action, shown in (("https://evil.example/acs?x=fake-x", "https://evil.example/acs"),
                          ("https://evil.avenue.mcmaster.ca/acs", "https://evil.avenue.mcmaster.ca/acs"),
                          ("https://avenue.mcmaster.ca@evil.example/acs", "https://evil.example/acs"),
                          ("http://avenue.mcmaster.ca/acs", "http://avenue.mcmaster.ca/acs"),
                          ("https://avenue.mcmaster.ca:8443/acs", "https://avenue.mcmaster.ca:8443/acs"),
                          # Allowed hosts of the client, but not the ACS host of Avenue (R8).
                          ("https://app.crowdmark.com/acs", "https://app.crowdmark.com/acs"),
                          ("https://www.childsmath.ca/acs", "https://www.childsmath.ca/acs"),
                          ("https://login.microsoftonline.com/acs", "https://login.microsoftonline.com/acs")):
        web = avenue_sso_web(saml=saml_page(action=action))
        out, _, log = sso_run(web, "avenue")
        assert_stopped(out, web, "avenue", MS + "/tenant-id/saml2", f"the form posts to {shown}, refused")
        assert web.urls() == ["https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome", SAML2], (action, web.urls())
        assert_no_secret(str(out), log)
    # A childsmath replay does not send a SAMLResponse to the Avenue ACS.
    web = FakeWeb({("GET", sso.CHILDSMATH_START): saml_page()})
    out, _, _ = sso_run(web, "childsmath")
    assert_stopped(out, web, "childsmath", MS + "/44376307-b429-42ad-8c25-28cd496f4772/oauth2/v2.0/authorize",
                   f"the form posts to {ACS}, refused")
    # Not the auto-submit form of AC37: two forms, method GET.
    for page, why in ((saml_page(forms=2), "2 forms on the page"),
                      (saml_page(method="get"), "the form is not an auto-submit form")):
        web = avenue_sso_web(saml=page)
        out, _, _ = sso_run(web, "avenue")
        assert_stopped(out, web, "avenue", MS + "/tenant-id/saml2", why)


# AC22, risk R12 — a redirect to a host that is not allowed (for example cap.mcmaster.ca, or http)
# gets no request; the replay stops with login needed
def test_sso_redirect_off_list():
    from sources import sso

    for location in ("https://cap.mcmaster.ca/idp/login?code=fake-oauth-code", "http://www.childsmath.ca/x?code=fake-c",
                     "https://evil.example/"):
        web = FakeWeb({("GET", sso.CHILDSMATH_START): web_reply(302, location=location)})
        out, _, log = sso_run(web, "childsmath")
        assert_stopped(out, web, "childsmath", location.partition("?")[0],
                       "the URL is not https or its host is not allowed")
        assert web.urls() == [sso.CHILDSMATH_START], web.urls()
        assert_no_secret(str(out), log)
    # A 307 after the form would send the SAMLResponse again: only to the form host of the source (R8).
    web = avenue_sso_web()
    web.routes[("POST", ACS)] = web_reply(307, location="https://app.crowdmark.com/x")
    out, _, _ = sso_run(web, "avenue")
    assert str(out) == ("login needed: SSO replay for avenue stopped at " + ACS +
                        ": the form goes again to https://app.crowdmark.com/x, refused"), str(out)
    assert [q.method for q in web.requests].count("POST") == 1, web.urls()
    assert web.urls()[-1] == ACS


# AC39 — at most 20 hops, redirects and form submissions together: success at hop 20 is allowed;
# with no success, hop 21 is not requested
def test_sso_hop_limit():
    from sources import sso

    hop = "https://avenue.mcmaster.ca/hop/{}".format

    def chain(success_at):
        """Request k of the replay is hop k. Hop 5 is a form submission: hop 4 gives the SAMLResponse form."""
        routes = {("GET", sso.AVENUE_START): web_reply(302, location=hop(1))}
        for k in range(1, 30):
            target = CLL + "/d2l/home" if k + 1 == success_at else hop(k + 1)
            if k == 4:
                routes[("GET", hop(k))] = saml_page(action=target)
            else:
                routes[("GET" if k != 5 else "POST", hop(k))] = web_reply(303 if k == 5 else 302, location=target)
        routes[("GET", CLL + "/d2l/home")] = web_reply(200, body="home")
        return FakeWeb(routes)

    web = chain(success_at=20)
    r, _, log = sso_run(web, "avenue")
    assert r.url == CLL + "/d2l/home" and len(web.requests) == 21, web.urls()
    assert [q.method for q in web.requests].count("POST") == 1
    assert log == f"SSO replay for avenue reached {CLL}/d2l/home after 20 hops", log
    web = chain(success_at=None)
    out, _, log = sso_run(web, "avenue")
    assert web.urls() == [sso.AVENUE_START] + [hop(k) for k in range(1, 21)], web.urls()
    assert hop(21) not in web.urls()
    assert str(out) == f"login needed: SSO replay for avenue stopped at {hop(20)}: more than 20 hops", str(out)
    assert log == str(out)
    web = chain(success_at=21)
    out, _, _ = sso_run(web, "avenue")
    assert CLL + "/d2l/home" not in web.urls() and len(web.requests) == 21, web.urls()


# AC40 — a password, MFA, account picker or "Stay signed in?" page is not submitted; the replay
# stops with login needed, and the transport records no POST
def test_sso_interactive_pages():
    from sources import sso

    def page(body):
        return web_reply(200, ctype="text/html; charset=utf-8", body=f"<html><body>{body}</body></html>")

    pages = {
        "password": (page('<form method="post" action="/tenant-id/login"><input type="email" name="login" value="">'
                          '<input type="password" name="passwd"><input type="hidden" name="ctx" value="fake-ctx">'
                          '<input type="hidden" name="flowToken" value="fake-flow"><input type="submit" value="Sign in">'
                          '</form>'), "the form has no SAMLResponse field"),
        "mfa": (page('<div>Enter code</div><form method="post" action="/common/SAS/ProcessAuth">'
                     '<input type="tel" name="otc"><input type="hidden" name="flowToken" value="fake-flow">'
                     '<input type="submit" value="Verify"></form>'), "the form has no SAMLResponse field"),
        "picker": (page('<div>Pick an account</div><div data-test-id="fake-user">Use another account</div>'),
                   "no redirect and no form"),
        "stay signed in": (page('<div>Stay signed in?</div><form method="post" action="/kmsi">'
                                '<input type="hidden" name="LoginOptions" value="1"><input type="hidden" name="ctx" '
                                'value="fake-ctx"><input type="submit" value="Yes"><input type="button" value="No">'
                                '</form>'), "the form has no SAMLResponse field"),
        # A SAMLResponse form that asks the user for a field is not an auto-submit form.
        "saml with a field": (saml_page(extra='<input type="password" name="passwd">'),
                              "the form is not an auto-submit form"),
        "no location": (web_reply(302), "status 302"),
        "401": (web_reply(401, ctype="text/html", body="<p>no</p>"), "status 401"),
    }
    for name, (reply, why) in pages.items():
        web = avenue_sso_web(saml=reply)
        out, _, log = sso_run(web, "avenue")
        assert_stopped(out, web, "avenue", MS + "/tenant-id/saml2", why)
        assert web.urls() == ["https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome", SAML2], (name, web.urls())
        assert_no_secret(str(out), log)
        web = FakeWeb({("GET", sso.CHILDSMATH_START): reply})
        out, _, _ = sso_run(web, "childsmath")
        assert_stopped(out, web, "childsmath", MS + "/44376307-b429-42ad-8c25-28cd496f4772/oauth2/v2.0/authorize", why)
        assert len(web.requests) == 1, (name, web.urls())


def test_html_forms():
    from sources import html

    url = "https://login.microsoftonline.com/t/saml2"
    # As in the DOM, a nested <form> start tag is ignored, and the first </form> ends the open form.
    page = """<input name="outside"><form method="POST" action="/a"><input type="HIDDEN" name="x" value="1">
      <form action="/nested"><input name="y"><select name="s"></select><textarea name="t"></textarea>
      <button>Go</button><input type="submit"></form><input name="after"><form action="https://avenue.mcmaster.ca/b"></form>"""
    assert html.forms(page, url) == [
        {"action": "https://login.microsoftonline.com/a", "method": "post",
         "inputs": [("x", "1", "hidden"), ("y", "", "text"), ("s", "", "select"), ("t", "", "textarea"),
                    (None, "", "submit"), (None, "", "submit")]},
        {"action": "https://avenue.mcmaster.ca/b", "method": "get", "inputs": []},
    ], html.forms(page, url)
    assert html.forms("<p>none</p>", url) == []


# ---- Spec MCT-001 Step 9: the sync without replay, and the server.py connection --------------------
# Each sync uses a synthetic cookie store, a temporary DB and session.json, and FakeWeb (AC60).

SYNC_ROWS = [{"host": "avenue.cllmcmaster.ca", "name": "d2lSessionVal", "value": "fake-avenue"},
             {"host": "app.crowdmark.com", "name": "cm_session", "value": "fake-crowdmark"},
             {"host": "www.childsmath.ca", "name": "PHPSESSID", "value": "fake-childsmath"}]


def sync_web(**replace):
    """The answers of all three sources and of the deferred Simple Syllabus docs of childsmath.
    replace maps a full URL to another GET reply."""
    routes = {**avenue_web().routes, **crowdmark_web().routes, **childsmath_web().routes}
    for code in ("zz99abc", "yy11def"):
        routes[("GET", f"{SS}/api2/doc-full-page-get?code={code}")] = json_reply(SS_DOC_JSON)
    routes.update({("GET", url): reply for url, reply in replace.items()})
    return FakeWeb(routes)


class sync_env:
    """A temporary directory with a cookie store (Cookies), a DB (tracker.db) and a session.json path."""

    def __init__(self, rows=SYNC_ROWS):
        self.rows = rows

    def __enter__(self):
        import server

        self.dir = Path(tempfile.mkdtemp())
        self.store = cookie_store(self.dir / "Cookies", self.rows) if self.rows is not None else self.dir / "Cookies"
        self.db = self.dir / "tracker.db"
        with sqlite3.connect(self.db) as c:
            c.executescript(server.SCHEMA)
        self.session = self.dir / "session.json"
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run(self, web, session=True, store=None):
        """Run server.run_sync() with FakeWeb. Give (statuses, log text)."""
        import server
        from sources.session import QutebrowserSource

        with capture_log() as log:
            out = server.run_sync(self.db, QutebrowserSource(str(store or self.store)),
                                  session_path=str(self.session) if session else None, transport=web, now=NOW)
        text = log.text()
        assert "FakeWeb" not in text and "AssertionError" not in text, text
        return out, text

    def status(self):
        with sqlite3.connect(self.db) as c:
            return {s: (st, err) for s, st, err in c.execute("SELECT source, status, error FROM status")}

    def sids(self, source):
        with sqlite3.connect(self.db) as c:
            return sorted(r[0] for r in c.execute("SELECT source_id FROM items WHERE source = ?", (source,)))

    def weights(self, code):
        with sqlite3.connect(self.db) as c:
            row = c.execute("SELECT weights FROM courses WHERE code = ?", (code,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None


def expected_sids():
    """The source_id values that each fetcher gives for sync_web() with no change."""
    from sources import childsmath, crowdmark
    from sources.client import Client

    cm = crowdmark.fetch(Client(transport=crowdmark_web()))["items"]
    chm = childsmath.fetch(Client(transport=childsmath_web()))["items"]
    return {"avenue": sorted(str(i["source_id"]) for i in av_items()),
            "crowdmark": sorted(str(i["source_id"]) for i in cm),
            "childsmath": sorted(str(i["source_id"]) for i in chm)}


ALL_OK = {"avenue": "ok", "crowdmark": "ok", "childsmath": "ok"}


# AC1 — server.py imports the sources package, and sources/ never imports server.py
def test_server_imports_sources():
    import ast

    import server
    import sources
    import sources.sync

    assert server.sources is sources and server.sources.sync is sources.sync
    tree = ast.parse((ROOT / "server.py").read_text())
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert "sources.sync" in names and "sources.session" in names, names
    assert callable(server.run_sync)
    for f in sorted((ROOT / "sources").glob("*.py")):
        for node in ast.walk(ast.parse(f.read_text(), str(f))):
            mods = ([a.name for a in node.names] if isinstance(node, ast.Import)
                    else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            assert not any(m.split(".")[0] == "server" for m in mods), (f.name, mods)


# AC60 harness part — the full run and each Running copy use an absent store and a temporary state directory
def test_harness_no_real_store():
    home = Path.home()
    for env_ in (os.environ, None):
        if env_ is None:
            r = Running()
            try:
                env_ = r.env
                assert (r.dir / "sources" / "sync.py").is_file(), "Running did not copy sources/"
                assert not (r.dir / "sources" / "__pycache__").exists()
                assert Path(env_["MACTRACK_COOKIES"]).is_relative_to(r.dir)
                assert Path(env_["XDG_STATE_HOME"]).is_relative_to(r.dir)
            finally:
                shutil.rmtree(r.dir, ignore_errors=True)
        cookies, state = Path(env_["MACTRACK_COOKIES"]), Path(env_["XDG_STATE_HOME"])
        assert cookies.is_absolute() and not cookies.exists(), cookies
        assert state.is_absolute() and not state.is_relative_to(home / ".local"), state
        assert not cookies.is_relative_to(home / ".local"), cookies


# MCT-003 harness part — the full run and each Running copy have no vault, and the zn configuration
# is below TEST_HOME; vault_env() refuses the real vault and gives a vault below TEST_HOME
def test_bridge_env_guard():
    names = ("MACTRACK_VAULT", "MACTRACK_VAULT_FOLDER", "MACTRACK_VAULT_READBACK")
    r = Running()
    try:
        for env_ in (os.environ, r.env):
            assert not [n for n in names if n in env_], [n for n in names if n in env_]
            assert Path(env_["ZENNOTES_CONFIG_DIR"]).is_relative_to(TEST_HOME), env_["ZENNOTES_CONFIG_DIR"]
    finally:
        shutil.rmtree(r.dir, ignore_errors=True)
    before = dict(os.environ)
    real = Path.home() / "Notes"
    try:
        with vault_env(vault=real):
            pass
        raise RuntimeError("vault_env() took the real vault")
    except AssertionError as e:
        assert "not below TEST_HOME" in str(e), e
    assert dict(os.environ) == before, "vault_env() changed the environment when it refused the vault"
    with vault_env(folder="Bridge", marker="page-type") as v:
        assert os.environ["MACTRACK_VAULT"] == str(v.vault) and v.vault.is_dir(), v.vault
        assert v.vault.resolve().is_relative_to(TEST_HOME.resolve()), v.vault
        assert os.environ["MACTRACK_VAULT_FOLDER"] == "Bridge", os.environ["MACTRACK_VAULT_FOLDER"]
        config = Path(os.environ["ZENNOTES_CONFIG_DIR"])
        assert config == v.config and config.resolve().is_relative_to(TEST_HOME.resolve()), config
        assert 'task_note_marker = "page-type"' in (config / "config.toml").read_text()
    assert dict(os.environ) == before, "vault_env() did not restore the environment"
    with vault_env() as v:
        assert "MACTRACK_VAULT_FOLDER" not in os.environ, os.environ["MACTRACK_VAULT_FOLDER"]
        assert not (v.config / "config.toml").exists(), "a zn config.toml with no marker"
    with local_zone("UTC"):
        assert time.strftime("%Z", time.localtime(0)) == "UTC", time.tzname
    assert dict(os.environ) == before, "local_zone() did not restore the environment"


# MCT-003 AC112 — a vault path below TEST_HOME that is a symbolic link to a folder outside
# TEST_HOME: vault_env() refuses it and writes nothing there; a link inside TEST_HOME is accepted
def test_vault_env_refuses_link():
    outside = Path(tempfile.mkdtemp(prefix="mactrack-outside-"))
    link = TEST_HOME / "vault-link-out"
    inner = TEST_HOME / "vault-link-in"
    try:
        assert not outside.resolve().is_relative_to(TEST_HOME.resolve()), outside
        link.symlink_to(outside, target_is_directory=True)
        before = dict(os.environ)
        try:
            with vault_env(vault=link):
                pass
            raise RuntimeError("vault_env() took a link to a folder outside TEST_HOME")
        except AssertionError as e:
            assert "not below TEST_HOME" in str(e), e
        assert dict(os.environ) == before, "vault_env() changed the environment when it refused the vault"
        assert list(outside.iterdir()) == [], list(outside.iterdir())
        (TEST_HOME / "vault-target").mkdir()
        inner.symlink_to(TEST_HOME / "vault-target", target_is_directory=True)
        with vault_env(vault=inner):
            assert os.environ["MACTRACK_VAULT"] == str(inner), os.environ["MACTRACK_VAULT"]
    finally:
        for p in (link, inner):
            if p.is_symlink():
                p.unlink()
        shutil.rmtree(outside, ignore_errors=True)


# MCT-003 AC111 — test_server.py is public: no string constant and no line in it has a literal path
# below the home folder. The pattern is made from parts, so this test does not contain its own text.
def test_no_home_paths_in_tests():
    import ast

    home = "/" + "home" + "/"
    # A path that starts there, also after a space or a quote. A URL path such as /d2l/home/ is not a match.
    pattern = re.compile(r"(?<![\w.~%-])" + re.escape(home))
    src = Path(__file__).read_text()
    found = []
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)):
            text = node.value if isinstance(node.value, str) else node.value.decode("latin-1")
            if text.startswith(home) or pattern.search(text):
                found.append(node.lineno)
    found += [n for n, line in enumerate(src.splitlines(), 1) if pattern.search(line)]
    assert not found, f"paths below the home folder at lines {sorted(set(found))}"
    assert pattern.search("x " + home + "u/Notes") and not pattern.search("/d2l" + home + "6606")


# MCT-003 AC108, AC110 (risks R11, R12) — the public README has the rollback procedure of the bridge
# and says which data goes into the vault and who can read it. It has no path below the home folder.
def test_readme_bridge_docs():
    text = (ROOT / "README.md").read_text()
    headings = [line.lstrip("#").strip() for line in text.splitlines() if line.startswith("#")]
    assert "Rollback procedure" in headings, headings
    for word in ("tracker.db", "zennotes.json", "git revert", '"origin": "zennotes"'):  # AC108
        assert word in text, f"AC108: the README has no {word!r}"
    for word in ("marks", "course grades", "URLs", "MCP", "server mode", "backups"):  # AC110
        assert word in text, f"AC110: the README has no {word!r}"
    assert "/" + "home" + "/" not in text, "the README has a path below the home folder"


# AC9, AC10 — a store that cannot be read: each source gets `error` with the cause, and no request goes out
def test_sync_store_unreadable():
    with sync_env() as s:
        cases = [("absent", s.dir / "absent" / "Cookies")]
        folder = s.dir / "folder"
        folder.mkdir()
        cases.append(("unreadable", folder))
        other = s.dir / "other.db"
        with sqlite3.connect(other) as c:
            c.execute("CREATE TABLE logins(origin_url TEXT)")
        cases.append(("unknown schema", other))
        cases.append(("locked", s.store))
        for cause, path in cases:
            web = sync_web()
            writer = sqlite3.connect(s.store, isolation_level=None)
            try:
                if cause == "locked":
                    writer.execute("BEGIN EXCLUSIVE")
                start = time.monotonic()
                out, text = s.run(web, store=path)
                spent = time.monotonic() - start
            finally:
                if writer.in_transaction:
                    writer.execute("ROLLBACK")
                writer.close()
            message = f"browser cookie store could not be read: {cause}"
            assert out == {k: "error" for k in ALL_OK}, (cause, out)
            assert s.status() == {k: ("error", message) for k in ALL_OK}, (cause, s.status())
            assert web.requests == [], (cause, web.urls())
            assert not s.session.exists(), cause
            assert message in text, text
            assert spent < 1.5, (cause, spent)


# AC9, AC10 — with no session_path, a store that cannot be read does not make the state directory
def test_sync_store_unreadable_no_state_dir():
    with sync_env(rows=None) as s, env(XDG_STATE_HOME=str(s.dir / "xdg")):
        out, _ = s.run(sync_web(), session=False)
        assert out == {k: "error" for k in ALL_OK}, out
        assert not (s.dir / "xdg").exists()


# AC30 — the sync stores the items in this process through ingest(); no request goes to 127.0.0.1
def test_sync_in_process():
    from urllib.parse import urlsplit

    from sources.client import ALLOWED_HOSTS

    with sync_env() as s:
        web = sync_web()
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        assert text == "", text
        assert s.status() == {k: ("ok", None) for k in ALL_OK}, s.status()
        for source, sids in expected_sids().items():
            assert sids and s.sids(source) == sids, (source, s.sids(source), sids)
        hosts = {urlsplit(u).hostname for u in web.urls()}
        assert "127.0.0.1" not in hosts and "localhost" not in hosts and hosts <= ALLOWED_HOSTS, hosts
        # The deferred Simple Syllabus docs are read after all sources, and stored through store_outline().
        docs = [i for i, u in enumerate(web.urls()) if u.startswith(SS)]
        assert docs == [len(web.urls()) - 2, len(web.urls()) - 1], web.urls()
        expected = [{"Assignments": 20, "Final Exam": 50}]
        assert s.weights("MATH 1B03")["schemes"] == expected, s.weights("MATH 1B03")
        assert s.weights("MATH 1ZA3")["schemes"] == expected, s.weights("MATH 1ZA3")
        # Avenue category marks and course info reach the courses table through ingest().
        assert "category_marks" in s.weights("MATH 1ZA3") and "info" in s.weights("MATH 1ZA3")


# AC31, AC58 (spec 0001 AC20) — one failed source does not stop the others
def test_sync_one_source_fails():
    sids = expected_sids()
    cases = [
        ("crowdmark", sync_web(**{CM_API + "/v2/student/courses": json_reply({"no data": []})}),
         "unexpected KeyError"),
        ("avenue", sync_web(**{CLL + "/d2l/le/manageCourses/api/mycourses":
                               web_reply(500, ctype="application/json", body="{}")}),
         f"500 from {CLL}/d2l/le/manageCourses/api/mycourses"),
        ("childsmath", sync_web(**{f"{CHM}/{a}/student_admin.php": web_reply(404, ctype="text/html", body="no")
                                   for a in ("1bStuff", "1zStuff")}),
         "no childsmath course area could be read"),
    ]
    for failed, web, message in cases:
        with sync_env() as s:
            out, text = s.run(web)
            assert out == {**ALL_OK, failed: "error"}, (failed, out)
            assert s.status() == {**{k: ("ok", None) for k in ALL_OK}, failed: ("error", message)}, s.status()
            assert f"{failed}: {message}" in text, text
            assert s.sids(failed) == [], failed
            for source in ALL_OK:
                if source != failed:
                    assert s.sids(source) == sids[source], (failed, source)


# AC58 (spec 0001 AC21) — a `login needed` source is reported as `login needed`; Crowdmark gets no replay
def test_sync_login_needed_reported():
    with sync_env() as s:
        web = sync_web(**{CM_API + "/v2/student/courses":
                          web_reply(200, ctype="text/html", body="<html><body>Sign in</body></html>")})
        out, text = s.run(web)
        assert out == {**ALL_OK, "crowdmark": "login needed"}, out
        assert s.status()["crowdmark"] == ("login needed", None), s.status()
        assert s.sids("avenue") and s.sids("childsmath")
        assert not any("microsoftonline" in u for u in web.urls()), web.urls()
        assert f"crowdmark: login needed: {CM_API}/v2/student/courses" in text, text


# AC33, AC58 (rejectReason) — ingest() refuses a body: a status-only `error` with "server rejected sync: <reason>"
def test_sync_rejected_ingest():
    courses = json.loads(json.dumps(CM_COURSES))
    courses["data"][0]["attributes"]["name"] = 42  # a course that is not text: ingest() raises ValueError
    with sync_env() as s:
        with sqlite3.connect(s.db) as c:  # an item of an earlier sync stays, and is not flagged missing
            c.execute("INSERT INTO items (course, source, source_id, title, kind) "
                      "VALUES ('MATH 1ZA3', 'crowdmark', 'old', 'Old', 'other')")
        out, text = s.run(sync_web(**{CM_API + "/v2/student/courses": json_reply(courses)}))
        message = "server rejected sync: wrong type for course"
        assert out == {**ALL_OK, "crowdmark": "error"}, out
        assert s.status()["crowdmark"] == ("error", message), s.status()
        assert s.sids("crowdmark") == ["old"], s.sids("crowdmark")
        with sqlite3.connect(s.db) as c:
            assert c.execute("SELECT missing FROM items WHERE source_id = 'old'").fetchone() == (0,)
        assert f"crowdmark: {message}" in text, text
        assert s.status()["avenue"] == ("ok", None) and s.status()["childsmath"] == ("ok", None)


# AC25 in a sync — outline PDF and DOCX files go through pdf_text()/docx_text() and store_outline()
def test_sync_outline_file_stored():
    pdf = {"Title": "Course Outline", "TypeIdentifier": "File", "Url": "/content/enforced/333/outline.pdf"}
    docx = {"Title": "Syllabus", "TypeIdentifier": "File", "Url": "/content/enforced/111/outline.docx"}
    web = sync_web(**{
        CLL + "/d2l/api/le/1.75/333/content/toc": json_reply(av_toc(pdf)),
        CLL + pdf["Url"]: web_reply(200, ctype="application/octet-stream", body=tiny_pdf(OUTLINE_TEXT.splitlines())),
        CLL + "/d2l/api/le/1.75/111/content/toc": json_reply(av_toc(docx)),
        CLL + docx["Url"]: web_reply(200, ctype="application/octet-stream", body=tiny_docx()),
        f"{CHM}/1zStuff/announce.php": html_page(["Announcements"]),  # no Simple Syllabus doc for MATH 1ZA3
    })
    with sync_env() as s:
        out, text = s.run(web)
        assert out == ALL_OK and text == "", (out, text)
        expected = [{"Assignments": 20, "Midterm Test": 30, "Final Exam": 50}]
        assert s.weights("PHYSICS 1C03")["schemes"] == expected, s.weights("PHYSICS 1C03")
        assert s.weights("MATH 1ZA3")["schemes"] == expected, s.weights("MATH 1ZA3")
    # An outline file with no categories costs only the outline, and the log has only the class name.
    web = sync_web(**{
        CLL + "/d2l/api/le/1.75/333/content/toc": json_reply(av_toc(pdf)),
        CLL + pdf["Url"]: web_reply(200, ctype="application/pdf", body=tiny_pdf(["fake-no weights here"])),
    })
    with sync_env() as s:
        out, text = s.run(web)
        assert out == ALL_OK, out
        assert text == f"outline for {AV_C3}: ValueError", text
        assert s.weights("PHYSICS 1C03")["schemes"] == [], s.weights("PHYSICS 1C03")


def set_cookie_web():
    """sync_web() where Avenue, Crowdmark, childsmath and Simple Syllabus each set a cookie."""
    def with_cookie(reply, header):
        return web_reply(reply.status, body=reply.body, ctype=dict(reply.headers)["Content-Type"], cookies=[header])

    web = sync_web()
    for url, header in [
        (CLL + "/d2l/le/manageCourses/api/mycourses", "d2lSessionVal=fake-new-avenue; Path=/; Secure"),
        (CM_API + "/v2/student/courses", "cm_session=fake-new-crowdmark; Path=/; Max-Age=3600"),
        (f"{CHM}/1bStuff/student_admin.php", "PHPSESSID=fake-new-childsmath; Path=/"),
        (f"{SS}/api2/doc-full-page-get?code=zz99abc", "ss_session=fake-new-syllabus; Path=/"),
    ]:
        web.routes[("GET", url)] = with_cookie(web.routes[("GET", url)], header)
    return web


# AC16, AC61 — with no session_path, the received cookies go to $XDG_STATE_HOME/mactrack/session.json
def test_sync_saves_session_file():
    with sync_env() as s, env(XDG_STATE_HOME=str(s.dir / "xdg")):
        out, _ = s.run(set_cookie_web(), session=False)
        assert out == ALL_OK, out
        path = s.dir / "xdg" / "mactrack" / "session.json"
        assert path.is_file() and not s.session.exists(), list(s.dir.rglob("*"))
        assert mode_of(path) == 0o600 and mode_of(path.parent) == 0o700
        records = json.loads(path.read_text())["cookies"]
        got = {(r["host"], r["name"], r["value"], r["received"]) for r in records}
        assert got == {("avenue.cllmcmaster.ca", "d2lSessionVal", "fake-new-avenue", NOW),
                       ("app.crowdmark.com", "cm_session", "fake-new-crowdmark", NOW),
                       ("www.childsmath.ca", "PHPSESSID", "fake-new-childsmath", NOW),
                       ("mcmaster.simplesyllabusca.com", "ss_session", "fake-new-syllabus", NOW)}, got
        expires = {r["name"]: r["expires"] for r in records}
        assert expires["cm_session"] == NOW + 3600 and expires["d2lSessionVal"] is None, expires


# AC17 in a sync — the newer of the browser cookie and the session.json cookie goes in the requests
def test_sync_uses_newer_cookie():
    from sources import store
    from sources.session import Cookie

    for browser_time, saved_time, winner in [(QB_UPDATED, QB_UPDATED + 100, "fake-saved"),
                                             (QB_UPDATED + 200, QB_UPDATED + 100, "fake-avenue")]:
        rows = [{**SYNC_ROWS[0], "updated": browser_time}, *SYNC_ROWS[1:]]
        with sync_env(rows) as s:
            store.write_session([Cookie("avenue.cllmcmaster.ca", "d2lSessionVal", "fake-saved", "/", True, None,
                                        saved_time)], str(s.session), now=NOW)
            web = sync_web()
            out, _ = s.run(web)
            assert out == ALL_OK, out
            sent = {r.headers.get("Cookie") for r in web.requests if r.url.startswith(CLL)}
            assert sent == {f"d2lSessionVal={winner}"}, (winner, sent)


# AC20 — the browser cookie store is unchanged after a sync, also when the sync receives cookies
def test_sync_store_unchanged():
    import os as os_

    with sync_env() as s:
        before = (s.store.read_bytes(), os_.stat(s.store).st_mtime_ns, sorted(p.name for p in s.dir.iterdir()))
        out, _ = s.run(set_cookie_web())
        assert out == ALL_OK, out
        assert s.session.exists()
        after = (s.store.read_bytes(), os_.stat(s.store).st_mtime_ns,
                 sorted(p.name for p in s.dir.iterdir() if p.name != "session.json"))
        assert after == before, "the sync changed the browser cookie store"


# AC12 (and risk R6) — no cookie value, Cookie header, SAMLResponse value or OAuth code in the log,
# the standard output, the standard error or the status table
def test_sync_no_secrets_logged():
    import contextlib
    import logging

    rows = [{**r, "value": f"fake-sentinel-{i}"} for i, r in enumerate(SYNC_ROWS)]
    saml = ('<html><body><form method="POST" action="https://avenue.mcmaster.ca/acs">'
            '<input type="hidden" name="SAMLResponse" value="fake-sentinel-saml"></form></body></html>')
    web = set_cookie_web()
    web.routes.update({
        ("GET", CM_API + "/v2/student/courses"): web_reply(200, ctype="text/html", body=saml),
        ("GET", f"{CHM}/1bStuff/student_admin.php"):
            web_reply(302, location=f"{CHM}/1bStuff/oauth.php?code=fake-sentinel-code&state=fake-sentinel-state"),
        ("GET", f"{CHM}/1bStuff/oauth.php?code=fake-sentinel-code&state=fake-sentinel-state"):
            web_reply(500, ctype="text/html", body="fake-sentinel-body"),
        ("GET", CLL + "/d2l/api/le/1.75/111/content/toc"):
            web_reply(500, ctype="application/json", body='{"Cookie": "fake-sentinel-json"}'),
    })
    logger = logging.getLogger("mactrack")
    level = logger.level
    logger.setLevel(logging.DEBUG)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    try:
        with sync_env(rows) as s, contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            out, text = s.run(web)
            table = json.dumps(s.status())
    finally:
        logger.setLevel(level)
    assert out == {**ALL_OK, "crowdmark": "login needed"}, out
    for name, t in [("log", text), ("stdout", out_buf.getvalue()), ("stderr", err_buf.getvalue()), ("status", table)]:
        assert "fake-" not in t and "sentinel" not in t, (name, t)
        assert "Cookie" not in t and "SAMLResponse" not in t and "code=" not in t and "?" not in t, (name, t)
    assert text, "the sync logged nothing for the failed requests"


# AC13 — a failed request to a URL with a query string: no query string in the status table or the log
def test_sync_error_url_no_query():
    url = CM_API + "/v2/student/assignments?filter[course]=c1"
    with sync_env() as s:
        out, text = s.run(sync_web(**{url: web_reply(500, ctype="application/json", body="{}")}))
        message = f"500 from {CM_API}/v2/student/assignments"
        assert out == {**ALL_OK, "crowdmark": "error"}, out
        assert s.status()["crowdmark"] == ("error", message), s.status()
        assert f"crowdmark: {message}" in text and "?" not in text and "filter" not in text, text


# ---- Spec MCT-001 Step 10: the SSO replay in the sync ----------------------------------------------
# The replay chains are the synthetic chains of Step 8, in a full sync with FakeWeb (AC60).

MS_ROWS = [{"host": ".login.microsoftonline.com", "name": "ESTSAUTHPERSISTENT", "value": "fake-ests-persistent"},
           {"host": "login.microsoftonline.com", "name": "buid", "value": "fake-buid"}]
REPLAY_ROWS = SYNC_ROWS + MS_ROWS
MYCOURSES = CLL + "/d2l/le/manageCourses/api/mycourses"
CHM_START = ("https://login.microsoftonline.com/44376307-b429-42ad-8c25-28cd496f4772/oauth2/v2.0/authorize"
             "?client_id=9132e1a8-fef6-4c34-bddb-de7608a2381a&response_type=code&response_mode=query"
             "&scope=https%3A%2F%2Fgraph.microsoft.com%2FUser.Read")
AV_START = "https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome"


def add_cookie(reply, header):
    """The same reply with one more Set-Cookie header."""
    from sources.client import Reply

    return Reply(reply.status, [*reply.headers, ("Set-Cookie", header)], reply.body)


def renewed(cookie, good, login):
    """A route that gives good when the request sends the cookie (name=value), else login."""
    def reply(req):
        return good if cookie in req.headers.get("Cookie", "") else login
    return reply


def chm_login():
    return html_page(PY_CM_LOGIN_PAGE)


def replay_web(avenue_new="fake-new-d2l", childsmath_new="fake-new-php", ests="fake-new-ests"):
    """sync_web() with the Avenue and the childsmath replay chains. Avenue (mycourses) and childsmath
    (student_admin.php) answer with a login page, except for a request with the cookie of the replay.
    The Entra page sets a Microsoft cookie (AC16)."""
    web = sync_web()
    av = avenue_sso_web()
    av.routes[("GET", SAML2)] = add_cookie(saml_page(), f"ESTSAUTH={ests}; Domain=login.microsoftonline.com; Path=/; Secure")
    web.routes.update(av.routes)
    web.routes.update({
        ("GET", CHM_START): web_reply(302, location=CHM_CODE),
        ("GET", CHM_CODE): web_reply(302, location="main_intro.php", cookies=["PHPSESSID=fake-new-php; Path=/; Secure"]),
        ("GET", CHM + "/main_intro.php"): web_reply(200, ctype="text/html", body="<p>Welcome</p>"),
    })
    web.routes[("GET", MYCOURSES)] = renewed(f"d2lSessionVal={avenue_new}", json_reply(AV_COURSES),
                                             web_reply(200, ctype="text/html", body="<p>Log in</p>"))
    for area, admin in (("1bStuff", CHM_1B_ADMIN), ("1zStuff", CHM_1Z_ADMIN)):
        web.routes[("GET", f"{CHM}/{area}/student_admin.php")] = renewed(
            f"PHPSESSID={childsmath_new}", html_page(admin), chm_login())
    return web


def assert_log_safe(text):
    assert "fake-" not in text and "?" not in text and "code=" not in text, text


# AC35, AC41, AC16 — Avenue is `login needed`: one replay from the Avenue start URL with the Microsoft
# cookies, then a second Avenue run with the renewed session; the status is the result of that run
def test_sync_avenue_replay_rerun():
    web = replay_web(childsmath_new="fake-childsmath")  # childsmath has a good session
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        assert s.status()["avenue"] == ("ok", None), s.status()
        assert s.sids("avenue") == expected_sids()["avenue"]
        urls = web.urls()
        assert urls.count(AV_START) == 2 and urls.count(SAML2) == 1 and CHM_START not in urls, urls  # one replay
        start = urls.index(AV_START)
        assert urls[0] == MYCOURSES and urls[start - 1] == MYCOURSES and urls[start + 6] == MYCOURSES, urls
        assert urls.count(MYCOURSES) == 2, urls
        assert urls[start:start + 6] == [AV_START, SAML2, ACS, AV_START, SSOLOGIN, CLL + "/d2l/home"], urls
        # The Microsoft cookies of the browser go only to login.microsoftonline.com (AC35).
        for q in web.requests:
            sent = q.headers.get("Cookie", "")
            ms = q.url.startswith(MS + "/")
            assert ("ESTSAUTHPERSISTENT=fake-ests-persistent" in sent) == ms, (q.url, sent)
            assert ("buid=fake-buid" in sent) == ms, (q.url, sent)
        # The second run uses the renewed session cookie, not the expired one.
        second = [q.headers.get("Cookie", "") for q in web.requests[start + 6:] if q.url.startswith(CLL + "/d2l/")]
        assert second and all(c == "d2lSessionVal=fake-new-d2l" for c in second), second
        # AC16: session.json holds the cookies of the replay, the Microsoft cookie included.
        records = json.loads(s.session.read_text())["cookies"]
        got = {(r["host"], r["name"], r["value"], r["received"]) for r in records}
        assert got == {(".login.microsoftonline.com", "ESTSAUTH", "fake-new-ests", NOW),
                       ("avenue.mcmaster.ca", "SimpleSAMLAuthToken", "fake-ssaml-token", NOW),
                       ("avenue.cllmcmaster.ca", "d2lSessionVal", "fake-new-d2l", NOW)}, got
        assert f"avenue: login needed: {MYCOURSES}" in text, text
        assert_log_safe(text)


# AC36, AC41 — childsmath is `login needed`: one replay from the authorize URL, then a second childsmath run
def test_sync_childsmath_replay_rerun():
    web = replay_web(avenue_new="fake-avenue")  # Avenue has a good session
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        assert s.status()["childsmath"] == ("ok", None), s.status()
        assert s.sids("childsmath") == expected_sids()["childsmath"]
        urls = web.urls()
        assert urls.count(CHM_START) == 1 and AV_START not in urls, urls
        start = urls.index(CHM_START)
        assert urls[start - 1] == f"{CHM}/1bStuff/student_admin.php", urls
        assert urls[start:start + 3] == [CHM_START, CHM_CODE, CHM + "/main_intro.php"], urls
        assert urls[start + 3:start + 9] == [f"{CHM}/{a}/{p}" for a in ("1bStuff", "1zStuff")
                                             for p in ("student_admin.php", "marks.php", "announce.php")], urls
        assert "ESTSAUTHPERSISTENT=fake-ests-persistent" in web.requests[start].headers.get("Cookie", "")
        second = [q.headers.get("Cookie", "") for q in web.requests[start + 3:] if q.url.startswith(CHM + "/")]
        assert second and all(c == "PHPSESSID=fake-new-php" for c in second), second
        records = json.loads(s.session.read_text())["cookies"]
        assert {(r["host"], r["name"], r["value"]) for r in records} == {
            ("www.childsmath.ca", "PHPSESSID", "fake-new-php")}, records
        assert f"childsmath: login needed: {CHM}/1bStuff/student_admin.php" in text, text
        assert_log_safe(text)


# AC42 — the second run is `login needed` again: no second replay; one replay start URL for each source
def test_sync_one_replay_per_source():
    web = replay_web(avenue_new="fake-never", childsmath_new="fake-never")
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == {**ALL_OK, "avenue": "login needed", "childsmath": "login needed"}, out
        assert s.status()["avenue"] == ("login needed", None) and s.status()["childsmath"] == ("login needed", None)
        assert s.status()["crowdmark"] == ("ok", None)
        urls = web.urls()
        assert urls.count(AV_START) == 2, urls  # one replay: the chain requests login.php two times
        assert urls.count(SAML2) == 1 and urls.count(SSOLOGIN) == 1, urls
        assert urls.count(CHM_START) == 1, urls
        assert urls.count(MYCOURSES) == 2 and urls.count(f"{CHM}/1bStuff/student_admin.php") == 2, urls
        assert s.sids("avenue") == [] and s.sids("childsmath") == []
        assert_log_safe(text)


def syllabus_login_web(avenue_new="fake-new-d2l"):
    """replay_web() where course 111 has a Simple Syllabus LTI outline. The LTI launch ends at the
    Avenue login page, except with the cookie of the replay. Avenue mycourses answers with any cookie."""
    web = replay_web(avenue_new="fake-avenue", childsmath_new="fake-childsmath")
    lti = lti_web()
    authenticate = ("GET", CLL + "/d2l/lti/authenticate?state=fake-state")
    lti.routes[authenticate] = renewed(f"d2lSessionVal={avenue_new}", lti.routes[authenticate],
                                       web_reply(302, location=CLL + "/d2l/login?target=fake-t"))
    lti.routes[("GET", CLL + "/d2l/login?target=fake-t")] = web_reply(200, ctype="text/html", body="<p>Log in</p>")
    web.routes.update(lti.routes)
    return web


# AC43 — a Simple Syllabus login page gives no Simple Syllabus replay: the Avenue replay, then a second
# Avenue run; with an Avenue replay already done in this sync, no other replay
def test_sync_syllabus_login_avenue_replay():
    lti_login = ("POST", SS + "/ui/lti-login")
    api2 = SS + "/api2/doc-full-page-get?code=ab12cd"
    web = syllabus_login_web()
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        assert s.sids("avenue") == expected_sids()["avenue"]
        urls = web.urls()
        assert urls.count(AV_START) == 2 and urls.count(SAML2) == 1, urls  # one Avenue replay
        assert CHM_START not in urls and not any(u.startswith(SS + "/login") for u in urls), urls
        start = urls.index(AV_START)
        posts = [i for i, q in enumerate(web.requests) if (q.method, q.url) == lti_login]
        assert len(posts) == 2 and posts[0] < start < posts[1], (posts, start)
        assert urls.count(MYCOURSES) == 2 and urls.index(api2) > start, urls
        assert f"outline for {AV_C1}: login needed: {SS}/ui/lti-login" in text, text
        assert_log_safe(text)
    # Avenue was `login needed` and had its replay; the second run finds the Simple Syllabus login:
    # no second replay, and the status is the result of the second run.
    web = syllabus_login_web(avenue_new="fake-never")
    web.routes[("GET", MYCOURSES)] = renewed("d2lSessionVal=fake-new-d2l", json_reply(AV_COURSES),
                                             web_reply(200, ctype="text/html", body="<p>Log in</p>"))
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        urls = web.urls()
        assert urls.count(SAML2) == 1 and urls.count(MYCOURSES) == 2, urls
        assert [q.url for q in web.requests if (q.method, q.url) == lti_login] == [lti_login[1]], urls
        assert api2 not in urls, urls
    # The replay stops: the Avenue source keeps the result of its first run, with its items.
    web = syllabus_login_web()
    web.routes[("GET", SAML2)] = saml_page(action="https://evil.example/acs")
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        assert s.sids("avenue") == expected_sids()["avenue"]
        assert web.urls().count(MYCOURSES) == 1 and web.urls().count(AV_START) == 1, web.urls()
        assert "SSO replay for avenue stopped at" in text, text


# AC44 — Crowdmark is `login needed`: no replay and no LTI launch to Crowdmark, also with Microsoft cookies
def test_sync_crowdmark_no_replay():
    web = replay_web(avenue_new="fake-avenue", childsmath_new="fake-childsmath")
    web.routes[("GET", CM_API + "/v2/student/courses")] = web_reply(401, ctype="text/html", body="<p>Sign in</p>")
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == {**ALL_OK, "crowdmark": "login needed"}, out
        assert s.status()["crowdmark"] == ("login needed", None), s.status()
        urls = web.urls()
        assert [u for u in urls if "crowdmark" in u] == [CM_API + "/v2/student/courses"], urls
        assert not any(u.startswith(MS + "/") for u in urls), urls
        assert AV_START not in urls and not any("/lti/" in u for u in urls), urls


# AC38-AC40 in a sync — a replay that stops gives `login needed` in the status table; no second run
def test_sync_replay_stops_login_needed():
    def password_page():
        return web_reply(200, ctype="text/html", body=(
            '<html><body><form method="post" action="/tenant-id/login"><input type="email" name="login">'
            '<input type="password" name="passwd"><input type="hidden" name="flowToken" value="fake-flow">'
            '</form></body></html>'))

    def loop(web):  # AC39: a redirect chain with no end
        hop = "https://avenue.mcmaster.ca/hop/{}".format
        web.routes[("GET", AV_START)] = web_reply(302, location=hop(1))
        for k in range(1, 25):
            web.routes[("GET", hop(k))] = web_reply(302, location=hop(k + 1))

    cases = {
        "AC38 form off the list": lambda web: web.routes.update({("GET", SAML2): saml_page(action="https://evil.example/acs")}),
        "AC39 hop limit": loop,
        "AC40 password page": lambda web: web.routes.update({("GET", SAML2): password_page()}),
    }
    for name, change in cases.items():
        web = replay_web(childsmath_new="fake-childsmath")
        change(web)
        with sync_env(REPLAY_ROWS) as s:
            out, text = s.run(web)
            assert out == {**ALL_OK, "avenue": "login needed"}, (name, out)
            assert s.status()["avenue"] == ("login needed", None), (name, s.status())
            urls = web.urls()
            assert urls.count(MYCOURSES) == 1, (name, urls)  # no second run
            assert not any(q.method == "POST" for q in web.requests), (name, urls)
            assert "https://evil.example/acs" not in urls and "SSO replay for avenue stopped at" in text, (name, text)
            assert_log_safe(text)
    # AC40 for childsmath: the authorize URL gives the password page.
    web = replay_web(avenue_new="fake-avenue")
    web.routes[("GET", CHM_START)] = password_page()
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == {**ALL_OK, "childsmath": "login needed"}, out
        assert s.status()["childsmath"] == ("login needed", None), s.status()
        assert web.urls().count(f"{CHM}/1bStuff/student_admin.php") == 1, web.urls()
        assert not any(q.method == "POST" for q in web.requests), web.urls()
        assert f"SSO replay for childsmath stopped at {MS}/44376307-b429-42ad-8c25-28cd496f4772/oauth2/v2.0/authorize" \
            in text, text
        assert_log_safe(text)


# AC45 — no quiet hours: at a local time of 23:00, 02:00, 05:59 and 12:00, the replays and the result are the same
def test_sync_no_quiet_hours():
    import server
    from sources.session import QutebrowserSource

    day = time.localtime(NOW)
    results = {}
    for hour, minute in ((23, 0), (2, 0), (5, 59), (12, 0)):
        now = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, hour, minute, 0, 0, 0, -1))
        assert time.localtime(now)[3:5] == (hour, minute)
        web = replay_web()
        with sync_env(REPLAY_ROWS) as s, capture_log():
            out = server.run_sync(s.db, QutebrowserSource(str(s.store)), session_path=str(s.session),
                                  transport=web, now=now)
            results[(hour, minute)] = (out, s.status(), [(q.method, q.url) for q in web.requests])
    first = results[(12, 0)]
    assert first[0] == ALL_OK, first[0]
    assert first[2].count((("GET", AV_START))) == 2 and first[2].count(("GET", CHM_START)) == 1, first[2]
    for at, got in results.items():
        assert got == first, (at, got[0], got[1])


class replace_attr:
    """Replace obj.name with value while the block runs, and put the old value back at the end."""

    def __init__(self, obj, name, value):
        self.obj, self.name, self.value = obj, name, value

    def __enter__(self):
        self.real = getattr(self.obj, self.name)
        setattr(self.obj, self.name, self.value)
        return self.real

    def __exit__(self, *exc):
        setattr(self.obj, self.name, self.real)


def cli(argv, db, sync=None):
    """Call server.main(argv, db=db) in this process. sync, if given, replaces server.run_sync.
    Give (exit status, standard output)."""
    import contextlib

    import server

    out = io.StringIO()
    with contextlib.ExitStack() as stack:
        if sync is not None:
            stack.enter_context(replace_attr(server, "run_sync", sync))
        stack.enter_context(contextlib.redirect_stdout(out))
        code = server.main(argv, db=db)
    return code, out.getvalue()


def fake_sync(statuses, calls=None):
    """A replacement for server.run_sync that records its db argument and gives statuses."""
    def run(db, *a, **kw):
        if calls is not None:
            calls.append(db)
        return dict(statuses)
    return run


def real_sync(store, web, session=None):
    """A replacement for server.run_sync that runs the real sync with this store and FakeWeb."""
    import server
    from sources.session import QutebrowserSource

    real = server.run_sync

    def run(db, *a, **kw):
        return real(db, QutebrowserSource(str(store)), session_path=session and str(session), transport=web, now=NOW)
    return run


def no_sync(*a, **kw):
    raise AssertionError("a sync started")


def lines(text):
    return text.splitlines()


def held_lock(state_home):
    """Make the state directory below state_home, and take the lock on its sync.lock. Give the descriptor."""
    import server

    state = Path(state_home) / "mactrack"
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = server.take_lock(str(state / "sync.lock"))
    assert fd is not None
    return fd


def cli_copy():
    """The directory and environment of a Running copy (server.py, sources/, absent store, temporary
    state directory) that is not started."""
    r = Running()
    return r.dir, r.env


ALL_OK_LINES = ["avenue: ok", "crowdmark: ok", "childsmath: ok"]
ALL_ERROR_LINES = ["avenue: error", "crowdmark: error", "childsmath: error"]


# AC54 lock part — the lock refuses a second holder, also in the same process; the default is sync.lock in the state directory
def test_lock_exclusive():
    import server

    d = Path(tempfile.mkdtemp())
    try:
        path = str(d / "sync.lock")
        first = server.take_lock(path)
        assert first is not None
        assert server.take_lock(path) is None, "a second attempt in the same process got the lock"
        server.release_lock(first)
        again = server.take_lock(path)
        assert again is not None, "the lock was not free after release_lock()"
        server.release_lock(again)
        with env(XDG_STATE_HOME=str(d / "state")):
            fd = server.take_lock()
            try:
                assert fd is not None
                assert (d / "state" / "mactrack" / "sync.lock").is_file()
                assert mode_of(d / "state" / "mactrack") == 0o700
                assert server.take_lock(str(d / "state" / "mactrack" / "sync.lock")) is None
            finally:
                server.release_lock(fd)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# AC62 — a process that holds the lock gets SIGKILL; the operating system releases the lock, and the next attempt succeeds
def test_lock_released_on_kill():
    import signal

    import server

    d = Path(tempfile.mkdtemp())
    path = str(d / "sync.lock")
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys, time, server\n"
                               "print(server.take_lock(sys.argv[1]) is not None, flush=True)\n"
                               "time.sleep(60)\n", path],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "True", child.stderr.read()
        assert server.take_lock(path) is None, "the lock of the child process did not refuse this process"
        child.send_signal(signal.SIGKILL)
        assert child.wait(5) == -signal.SIGKILL
        fd = server.take_lock(path)
        assert fd is not None, "the lock was not free after the holder got SIGKILL"
        server.release_lock(fd)
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(5)
        child.stdout.close()
        child.stderr.close()
        shutil.rmtree(d, ignore_errors=True)


# AC50 — --sync syncs into the given database, and makes no server and no listening socket
def test_cli_sync_no_server():
    import socket

    import server

    def no_server(*a, **kw):
        raise AssertionError("make_server() was called")

    def no_socket(*a, **kw):
        raise AssertionError("a socket was bound or listens")

    d = Path(tempfile.mkdtemp())
    try:
        db, calls = d / "tracker.db", []
        with replace_attr(server, "make_server", no_server), replace_attr(socket.socket, "listen", no_socket), \
                replace_attr(socket.socket, "bind", no_socket):
            code, out = cli(["--sync"], db, fake_sync(ALL_OK, calls))
        assert code == 0 and lines(out) == ALL_OK_LINES, (code, out)
        assert calls == [db], calls
        with sqlite3.connect(db) as c:  # the schema is there for the sync
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"items", "status", "courses"} <= tables, tables
    finally:
        shutil.rmtree(d, ignore_errors=True)


# AC52 — exit status 0 only when every source is `ok`; one other status gives 1
def test_cli_exit_status():
    d = Path(tempfile.mkdtemp())
    try:
        db = d / "tracker.db"
        assert cli(["--sync"], db, fake_sync(ALL_OK))[0] == 0
        for source in ALL_OK:
            for status in ("login needed", "error"):
                code, out = cli(["--sync"], db, fake_sync({**ALL_OK, source: status}))
                assert code == 1, (source, status, code)
                assert f"{source}: {status}" in lines(out), (source, status, out)
        code, out = cli(["--sync"], db, fake_sync({"avenue": "ok", "crowdmark": "ok"}))  # a source with no status
        assert code == 1 and lines(out)[2] == "childsmath: error", (code, out)
    finally:
        shutil.rmtree(d, ignore_errors=True)


# AC51 — a real sync (FakeWeb, with SSO replays) prints one line for each source, and no cookie value or query string
def test_cli_output():
    web = replay_web()
    with sync_env(REPLAY_ROWS) as s, capture_log() as log:
        code, out = cli(["--sync"], s.db, real_sync(s.store, web, s.session))
        assert code == 0 and lines(out) == ALL_OK_LINES, (code, out)
        assert any("?" in u for u in web.urls()), "the sync made no request with a query string"
        assert s.status() == {k: ("ok", None) for k in ALL_OK}, s.status()
        assert_no_secret(out, log.text())
        # A sync with an error: only the status goes to the output, not the message.
        code, out = cli(["--sync"], s.db, real_sync(s.store, sync_web(**{MYCOURSES: web_reply(500)}), s.session))
        assert code == 1 and lines(out) == ["avenue: error", "crowdmark: ok", "childsmath: ok"], (code, out)
        message = s.status()["avenue"][1]
        assert message and message not in out, (message, out)
        assert_no_secret(out)


# AC50, AC52 — `server.py --sync` in a copy, with an absent store: three `error` lines, exit 1, the process ends
def test_cli_sync_offline():
    d, env_ = cli_copy()
    try:
        p = subprocess.run([sys.executable, "server.py", "--sync"], cwd=d, env=env_, capture_output=True, text=True,
                           timeout=30)
        assert p.returncode == 1, (p.returncode, p.stdout, p.stderr)
        assert lines(p.stdout) == ALL_ERROR_LINES, p.stdout
        # The log goes to standard error, with the cause of the error.
        assert "ERROR mactrack:" in p.stderr and "browser cookie store" in p.stderr, p.stderr
        assert (Path(env_["XDG_STATE_HOME"]) / "mactrack" / "sync.lock").is_file()
        with sqlite3.connect(d / "tracker.db") as c:
            got = {r[0]: r[1] for r in c.execute("SELECT source, status FROM status")}
        assert got == {k: "error" for k in ALL_OK}, got
        assert not (d / "token.txt").exists(), "--sync made a token: make_server() ran"
    finally:
        shutil.rmtree(d, ignore_errors=True)


# AC54 CLI part — with the lock held, --sync does not sync, prints `sync already running` and exits 1
def test_cli_sync_already_running():
    import server

    d = Path(tempfile.mkdtemp())
    try:
        with env(XDG_STATE_HOME=str(d / "state")):
            fd = held_lock(d / "state")
            try:
                code, out = cli(["--sync"], d / "tracker.db", no_sync)
            finally:
                server.release_lock(fd)
            assert (code, out) == (1, "sync already running\n"), (code, out)
            assert not (d / "tracker.db").exists(), "the refused sync opened the database"
            assert cli(["--sync"], d / "tracker.db", fake_sync(ALL_OK))[0] == 0  # after the release, a sync starts
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # Another process: this test holds the lock on sync.lock in the state directory of a copy.
    d, env_ = cli_copy()
    try:
        fd = held_lock(env_["XDG_STATE_HOME"])
        try:
            p = subprocess.run([sys.executable, "server.py", "--sync"], cwd=d, env=env_, capture_output=True,
                               text=True, timeout=30)
        finally:
            server.release_lock(fd)
        assert (p.returncode, p.stdout) == (1, "sync already running\n"), (p.returncode, p.stdout, p.stderr)
        assert not (d / "tracker.db").exists(), "the refused sync opened the database"
    finally:
        shutil.rmtree(d, ignore_errors=True)


def repo_files(name):
    """The files with this name in the repository or below it (.git is not examined)."""
    found = []
    for top, dirs, files in os.walk(ROOT):
        dirs[:] = [x for x in dirs if x != ".git"]
        found += [Path(top) / f for f in files if f == name]
    return found


def git_status():
    return subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=ROOT, capture_output=True,
                          text=True, check=True).stdout


# AC19 — --sync with the repository as working directory writes sync.lock and session.json only in the state directory
def test_cli_sync_writes_no_repo_file():
    before = git_status()
    assert not repo_files("session.json") and not repo_files("sync.lock")
    d, cwd = Path(tempfile.mkdtemp()), os.getcwd()
    try:
        with env(XDG_STATE_HOME=str(d / "state")), capture_log() as log:
            os.chdir(ROOT)
            try:
                code, out = cli(["--sync"], d / "tracker.db")  # the real run_sync, with the absent store
                assert (code, lines(out)) == (1, ALL_ERROR_LINES), (code, out)
                # A sync that receives cookies, with the default session.json path.
                with sync_env(REPLAY_ROWS) as s:
                    code, out = cli(["--sync"], d / "tracker.db", real_sync(s.store, replay_web()))
                assert (code, lines(out)) == (0, ALL_OK_LINES), (code, out)
            finally:
                os.chdir(cwd)
        assert_no_secret(log.text())
        state = d / "state" / "mactrack"
        assert (state / "sync.lock").is_file() and (state / "session.json").is_file(), sorted(state.iterdir())
        assert not repo_files("session.json") and not repo_files("sync.lock")
        assert git_status() == before, (before, git_status())
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---- Plan MCT-001 Step 12: the timer and POST /api/sync ------------------------------------------------

class FakeSync:
    """A replacement for srv.sync. It records the time.monotonic() of each call in self.calls. With
    wait=True, it waits until self.go is set. Then it stores a status-only `ok` for each source in
    self.db (when the test sets it), and sets self.done."""

    def __init__(self, wait=False):
        self.calls, self.db = [], None
        self.started, self.go, self.done = threading.Event(), threading.Event(), threading.Event()
        if not wait:
            self.go.set()

    def __call__(self):
        import server

        self.calls.append(time.monotonic())
        self.started.set()
        assert self.go.wait(10), "the test did not release the fake sync"
        if self.db is not None:
            for source in ALL_OK:
                server.ingest(str(self.db), {"source": source, "status": "ok", "items": []})
        self.done.set()


def wait_until(fn, timeout=5, what="the condition"):
    deadline = time.monotonic() + timeout
    while not fn():
        if time.monotonic() > deadline:
            raise AssertionError(f"{what} did not occur in {timeout} s")
        time.sleep(0.02)


def lock_free(path):
    """True when nothing holds the lock on path. The probe releases the lock at once."""
    import server

    fd = server.take_lock(path)
    if fd is None:
        return False
    server.release_lock(fd)
    return True


def post_sync(s, headers=None, token=True):
    """POST /api/sync. token=True sends the right X-Token, a str sends that, None sends none. Give (code, headers)."""
    h = dict(headers or {})
    if token is True:
        h["X-Token"] = s.token
    elif token is not None:
        h["X-Token"] = token
    return raw_request(s, "POST", "/api/sync", h, b"")


def timer_ticks(s, period=0.05, count=3):
    """Run the timer of s.srv with a short period until it made count attempts, then stop it. Give the
    result of each attempt (True: a sync started)."""
    results, real = [], s.srv.start_sync

    def attempt():
        results.append(real())
        return results[-1]
    with replace_attr(s.srv, "start_sync", attempt):
        s.srv.start_timer(period)
        try:
            wait_until(lambda: len(results) >= count, what=f"{count} timer ticks")
        finally:
            s.srv.stop_timer()
    return results


# AC47 — POST /api/sync with no X-Token, an empty one or a wrong one: 401, and no sync starts
def test_sync_route_token():
    fake = FakeSync()
    with InProcess(sync=fake) as s:
        for token in (None, "", "wrong", s.token + "x", s.token[:-1]):
            code, _ = post_sync(s, token=token)
            assert code == 401, (token, code)
        time.sleep(0.2)
        assert fake.calls == [], fake.calls
        assert lock_free(s.srv.lock_path), "a refused request holds the sync lock"
        assert get_status(s) == {}, get_status(s)


# AC48 — 202 before the sync ends; GET /api/status shows each source after the sync ends; the lock is free then
def test_sync_route_202():
    fake = FakeSync(wait=True)
    with InProcess(sync=fake) as s:
        fake.db = s.db
        try:
            code, _ = post_sync(s)
            assert code == 202, code  # the fake sync waits, so this answer came before the sync ended
            assert fake.started.wait(5), "no sync started"
            assert not fake.done.is_set() and get_status(s) == {}, get_status(s)
            assert not lock_free(s.srv.lock_path), "the sync runs without the lock"
        finally:
            fake.go.set()
        assert fake.done.wait(5)
        wait_until(lambda: lock_free(s.srv.lock_path), what="the release of the sync lock")
        got = {k: v["status"] for k, v in get_status(s).items()}
        assert got == ALL_OK, got
        assert len(fake.calls) == 1, fake.calls


# AC53 — while a sync runs: POST /api/sync gets 409, a timer tick starts no sync, and the first sync continues
def test_sync_route_busy():
    fake = FakeSync(wait=True)
    with InProcess(sync=fake) as s:
        fake.db = s.db
        try:
            assert post_sync(s)[0] == 202
            assert fake.started.wait(5)
            for _ in range(2):
                assert post_sync(s)[0] == 409
            ticks = timer_ticks(s)
            assert not any(ticks), ticks
            assert len(fake.calls) == 1, fake.calls
        finally:
            fake.go.set()
        assert fake.done.wait(5), "the first sync did not continue"
        assert {k: v["status"] for k, v in get_status(s).items()} == ALL_OK
        wait_until(lambda: lock_free(s.srv.lock_path), what="the release of the sync lock")
        time.sleep(0.2)
        assert len(fake.calls) == 1, "the stopped timer started a sync"
        assert post_sync(s)[0] == 202, "no sync started after the first sync ended"
        wait_until(lambda: len(fake.calls) == 2, what="the second sync")


# AC54 server part — another process holds sync.lock in the state directory: 409, and the timer starts no sync
def test_sync_route_lock_other_process():
    import signal

    fake = FakeSync()
    d = Path(tempfile.mkdtemp())
    child = None
    try:
        with env(XDG_STATE_HOME=str(d / "state")), InProcess(sync=fake, state_paths=True) as s:
            state = d / "state" / "mactrack"
            assert (s.srv.lock_path, s.srv.session_path) == (str(state / "sync.lock"), str(state / "session.json"))
            child = subprocess.Popen(
                [sys.executable, "-c", "import sys, time, server\n"
                                       "print(server.take_lock(sys.argv[1]) is not None, flush=True)\n"
                                       "time.sleep(60)\n", s.srv.lock_path],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            assert child.stdout.readline().strip() == "True", child.stderr.read()
            assert post_sync(s)[0] == 409
            ticks = timer_ticks(s)
            assert not any(ticks), ticks
            assert fake.calls == [], fake.calls
            child.send_signal(signal.SIGKILL)
            child.wait(5)
            assert post_sync(s)[0] == 202, "no sync started after the other process ended"
            assert fake.done.wait(5) and len(fake.calls) == 1, fake.calls
    finally:
        if child is not None:
            if child.poll() is None:
                child.kill()
                child.wait(5)
            child.stdout.close()
            child.stderr.close()
        shutil.rmtree(d, ignore_errors=True)


# AC49 — /api/sync has no CORS: each preflight is refused, and no answer has an Access-Control-* header
def test_sync_route_no_cors():
    fake = FakeSync(wait=True)
    with InProcess(sync=fake) as s:
        try:
            for origin in (FRONTEND, EXT_ORIGIN):
                for pre in (PAGE_PREFLIGHT, PREFLIGHT):
                    code, h = raw_request(s, "OPTIONS", "/api/sync", {"Origin": origin, **pre})
                    assert code >= 400 and not acao_headers(h), (origin, code, dict(h))
            code, h = post_sync(s, {"Origin": FRONTEND, "Content-Type": "application/json"})
            assert code == 202 and not acao_headers(h), (code, dict(h))
            assert fake.started.wait(5)
            for origin in (FRONTEND, EXT_ORIGIN):
                code, h = post_sync(s, {"Origin": origin})
                assert code == 409 and not acao_headers(h), (origin, code, dict(h))
                code, h = post_sync(s, {"Origin": origin}, token=None)
                assert code == 401 and not acao_headers(h), (origin, code, dict(h))
        finally:
            fake.go.set()
        assert fake.done.wait(5) and len(fake.calls) == 1, fake.calls


# AC46 — the period is 180 minutes; the timer syncs at once and then after each period; main() starts it
def test_timer_period():
    import inspect

    import server

    assert server.SYNC_PERIOD_MIN == 180
    assert inspect.signature(server.Server.start_timer).parameters["period"].default == 180 * 60
    fake = FakeSync()
    with InProcess(sync=fake) as s:
        t0 = time.monotonic()
        s.srv.start_timer(0.5)
        wait_until(lambda: len(fake.calls) >= 2, what="two timer syncs")
        s.srv.stop_timer()
        assert fake.calls[0] - t0 < 0.25, fake.calls[0] - t0
        assert 0.45 <= fake.calls[1] - fake.calls[0] < 1.0, fake.calls[1] - fake.calls[0]
        time.sleep(0.8)
        assert len(fake.calls) == 2, "the stopped timer started a sync"

    # main() without --sync starts the timer, then the vault poll (MCT-003 Step 18), before it serves.
    order = []

    class Srv:
        def start_timer(self, *a, **kw):
            order.append(("start_timer", a, kw))

        def start_poll(self, *a, **kw):
            order.append(("start_poll", a, kw))

        def serve_forever(self):
            order.append(("serve_forever", (), {}))

    d = Path(tempfile.mkdtemp())
    try:
        with replace_attr(server, "make_server", lambda *a, **kw: Srv()):
            assert server.main([], db=d / "tracker.db") == 0
        assert order == [("start_timer", (), {}), ("start_poll", (), {}), ("serve_forever", (), {})], order
    finally:
        shutil.rmtree(d, ignore_errors=True)


# AC46 with Running — `python server.py` syncs at start; the cookie store is absent, so each source is `error`
def test_server_start_syncs():
    def status():
        with urllib.request.urlopen("http://127.0.0.1:8000/api/status", timeout=2) as r:
            return json.loads(r.read())

    with Running() as s:
        wait_until(lambda: len(status()) == 3, timeout=10, what="the start sync")
        got = status()
        assert {k: v["status"] for k, v in got.items()} == {k: "error" for k in ALL_OK}, got
        for v in got.values():
            assert "browser cookie store" in v["error"], got
        assert (Path(s.env["XDG_STATE_HOME"]) / "mactrack" / "sync.lock").is_file()


# ---- Plan MCT-001 Step 14: the replay outcome, deferred docs, and the 30-minute pause -------------------
# Each test has its own session.json in a temporary directory (AC60). The replay chains are the
# synthetic chains of Steps 8 and 10.

LOGIN_HTML = "<p>Log in</p>"
DOC_1B03 = f"{SS}/api2/doc-full-page-get?code=zz99abc"  # the deferred doc of childsmath course Math 1B03 F26


def net_error():
    """A route that raises the network FetchError of the urllib transport, with no query string."""
    from sources.client import FetchError, safe_url

    def reply(req):
        raise FetchError(f"network error from {safe_url(req.url)}: TimeoutError")
    return reply


def first_login(good):
    """A route that gives a login page (HTML for a JSON endpoint) on the first request, then good."""
    calls = []

    def reply(req):
        calls.append(req)
        return web_reply(200, ctype="text/html", body=LOGIN_HTML) if len(calls) == 1 else good
    return reply


def stop_password_page():
    """The Entra password page: the replay stops on it (AC40)."""
    return web_reply(200, ctype="text/html", body=(
        '<html><body><form method="post" action="/tenant-id/login"><input type="email" name="login">'
        '<input type="password" name="passwd"><input type="hidden" name="flowToken" value="fake-flow">'
        '</form></body></html>'))


def stop_hop_loop(web):
    """A redirect chain from the Avenue start URL with no end: the replay stops after 20 hops (AC39)."""
    hop = "https://avenue.mcmaster.ca/hop/{}".format
    web.routes[("GET", AV_START)] = web_reply(302, location=hop(1))
    for k in range(1, 25):
        web.routes[("GET", hop(k))] = web_reply(302, location=hop(k + 1))


def set_replays(path, cookies=(), **times):
    """Write a session.json with the replay record times ({source: Unix seconds})."""
    Path(path).write_text(json.dumps({"version": 1, "cookies": list(cookies), "replays": times}))


def session_doc(path):
    return json.loads(Path(path).read_text())


def deferred_login_web(**replay_kw):
    """replay_web() where Avenue and childsmath have good sessions, and the deferred doc of Math 1B03
    always gives a login page."""
    web = replay_web(**{"avenue_new": "fake-avenue", "childsmath_new": "fake-childsmath", **replay_kw})
    web.routes[("GET", DOC_1B03)] = web_reply(200, ctype="text/html", body=LOGIN_HTML)
    return web


SS_EXPECTED = [{"Assignments": 20, "Final Exam": 50}]


# AC69 store part — session.json keeps an optional `replays` record; a write of cookies only keeps it
def test_store_replay_record():
    import os

    from sources import store

    with tempfile.TemporaryDirectory() as d:
        path = str(Path(d) / "session.json")
        assert store.load_replays(path) == {}  # an absent file
        store.update_session([], path, NOW, replays={"avenue": NOW})
        assert store.load_replays(path) == {"avenue": NOW}
        assert session_doc(path) == {"version": 1, "cookies": [], "replays": {"avenue": NOW}}, session_doc(path)
        assert mode_of(path) == 0o600
        # A write of cookies only keeps the record (update and write).
        store.update_session([st_cookie("d2lSessionVal", "fake-new", NOW + 5)], path, NOW + 10)
        assert store.load_replays(path) == {"avenue": NOW}
        assert [c.value for c in store.load_session(path, NOW + 10)] == ["fake-new"]
        store.write_session(store.load_session(path, NOW + 20), path, NOW + 20)
        assert store.load_replays(path) == {"avenue": NOW}
        # A given entry replaces only the entry of its source.
        store.update_session([], path, NOW, replays={"childsmath": NOW + 1})
        assert store.load_replays(path) == {"avenue": NOW, "childsmath": NOW + 1}
        store.update_session([], path, NOW, replays={"avenue": NOW + 2})
        assert store.load_replays(path) == {"avenue": NOW + 2, "childsmath": NOW + 1}
        assert [c.value for c in store.load_session(path, NOW)] == ["fake-new"]
        # A file of VERSION 1 without `replays` stays valid, and gives {}.
        Path(path).write_text(json.dumps({"version": 1, "cookies": []}))
        assert store.load_replays(path) == {} and store.load_session(path, NOW) == []
        # A bad entry is ignored: a time that is not a number, a bool, NaN, and a source with no replay.
        set_replays(path, avenue="soon", childsmath=True, crowdmark=NOW, other=NOW)
        assert store.load_replays(path) == {}
        Path(path).write_text('{"version": 1, "cookies": [], "replays": {"avenue": NaN, "childsmath": 7.5}}')
        assert store.load_replays(path) == {"childsmath": 7.5}
        for bad in ('{"version": 1, "cookies": [], "replays": []}', "not json",
                    json.dumps({"version": 2, "cookies": [], "replays": {"avenue": NOW}})):
            Path(path).write_text(bad)
            assert store.load_replays(path) == {}, bad
        # The next write replaces a bad entry and keeps the good ones; the file mode becomes 0600.
        set_replays(path, avenue="soon", childsmath=NOW)
        os.chmod(path, 0o644)
        store.update_session([], path, NOW, replays={"avenue": NOW + 3})
        assert session_doc(path)["replays"] == {"avenue": NOW + 3, "childsmath": NOW}, session_doc(path)
        assert mode_of(path) == 0o600
        assert not list(Path(d).glob(".session.json.*"))


# AC65; changed AC38-AC40 — the Avenue replay that a Simple Syllabus login page starts stops: Avenue
# keeps the items and the `ok` status of its first run, and the log records the stop
def test_sync_syllabus_login_replay_stops_keeps_ok():
    cases = {
        "AC38 form off the list": lambda web: web.routes.update({("GET", SAML2): saml_page(action="https://evil.example/acs")}),
        "AC39 hop limit": stop_hop_loop,
        "AC40 password page": lambda web: web.routes.update({("GET", SAML2): stop_password_page()}),
    }
    for name, change in cases.items():
        web = syllabus_login_web()
        change(web)
        with sync_env(REPLAY_ROWS) as s:
            out, text = s.run(web)
            assert out == ALL_OK, (name, out, text)
            assert s.status()["avenue"] == ("ok", None), (name, s.status())
            assert s.sids("avenue") == expected_sids()["avenue"], name
            urls = web.urls()
            assert urls.count(MYCOURSES) == 1, (name, urls)  # no second Avenue run
            assert "https://evil.example/acs" not in urls, (name, urls)
            assert "SSO replay for avenue stopped at" in text, (name, text)
            assert "avenue: SSO replay stopped, the result of the first run is kept" in text, (name, text)
            assert session_doc(s.session)["replays"] == {"avenue": NOW}, name  # AC69: a stop is an attempt
            assert_log_safe(text)


# AC66, AC42; changed AC43 — a deferred doc with a login page: one Avenue replay after the last source
# run, then one more read of that doc; no source runs again; no second replay in one sync
def test_sync_deferred_doc_login_avenue_replay():
    web = replay_web(avenue_new="fake-avenue", childsmath_new="fake-childsmath")
    web.routes[("GET", DOC_1B03)] = first_login(json_reply(SS_DOC_JSON))
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        assert s.status() == {k: ("ok", None) for k in ALL_OK}, s.status()
        urls = web.urls()
        assert urls.count(AV_START) == 2 and urls.count(SAML2) == 1 and CHM_START not in urls, urls  # one replay
        start, docs = urls.index(AV_START), [i for i, u in enumerate(urls) if u == DOC_1B03]
        last_run = max(i for i, u in enumerate(urls) if u.startswith(CHM + "/") or u.startswith(CM_API))
        assert last_run < docs[0] < start < docs[1], (docs, start, urls)
        assert urls[start:start + 6] == [AV_START, SAML2, ACS, AV_START, SSOLOGIN, CLL + "/d2l/home"], urls
        assert urls[start + 6] == DOC_1B03, urls  # the same doc is read again after the replay
        # Avenue and childsmath are not run again.
        assert urls.count(MYCOURSES) == 1 and urls.count(f"{CHM}/1bStuff/student_admin.php") == 1, urls
        assert s.weights("MATH 1B03")["schemes"] == SS_EXPECTED, s.weights("MATH 1B03")
        assert s.weights("MATH 1ZA3")["schemes"] == SS_EXPECTED, s.weights("MATH 1ZA3")
        assert f"Simple Syllabus outline for {PY_COURSE}: login needed: {SS}/api2/doc-full-page-get" in text, text
        assert session_doc(s.session)["replays"] == {"avenue": NOW}
        assert_log_safe(text)
    # Avenue had its replay earlier in this sync (expired session): a deferred-doc login page gives no
    # second replay, and the doc is not read again.
    web = replay_web(childsmath_new="fake-childsmath")
    web.routes[("GET", DOC_1B03)] = web_reply(200, ctype="text/html", body=LOGIN_HTML)
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == ALL_OK, (out, text)
        urls = web.urls()
        assert urls.count(SAML2) == 1 and urls.count(AV_START) == 2 and urls.count(MYCOURSES) == 2, urls
        assert urls.index(SAML2) < urls.index(DOC_1B03) and urls.count(DOC_1B03) == 1, urls
        assert s.weights("MATH 1B03") is None and s.weights("MATH 1ZA3")["schemes"] == SS_EXPECTED
        assert_log_safe(text)


# AC67, AC13 — a network error in the replay after `login needed`: status `error`, with the network
# cause and no query string; a ReplayStopped still gives `login needed`
def test_sync_replay_network_error():
    cases = [
        ("avenue", dict(childsmath_new="fake-childsmath"), ("GET", SAML2), f"{MS}/tenant-id/saml2", MYCOURSES),
        ("childsmath", dict(avenue_new="fake-avenue"), ("GET", CHM_START),
         f"{MS}/44376307-b429-42ad-8c25-28cd496f4772/oauth2/v2.0/authorize", f"{CHM}/1bStuff/student_admin.php"),
    ]
    for source, kw, route, where, first in cases:
        web = replay_web(**kw)
        web.routes[route] = net_error()
        with sync_env(REPLAY_ROWS) as s:
            out, text = s.run(web)
            assert out == {**ALL_OK, source: "error"}, (source, out, text)
            status, message = s.status()[source]
            assert status == "error", s.status()
            assert message == f"SSO replay for {source}: network error from {where}: TimeoutError", message
            assert message.startswith(f"SSO replay for {source}: network error from") and "?" not in message
            assert message in text, text
            assert web.urls().count(first) == 1, web.urls()  # no second run
            assert s.sids(source) == [], s.sids(source)
            assert session_doc(s.session)["replays"] == {source: NOW}
            assert_log_safe(text)
    # An error that is not a FetchError gives `error` with its class name only (plan, ambiguity 11).
    web = replay_web(childsmath_new="fake-childsmath")

    def boom(req):
        raise RuntimeError("fake-leak?code=fake-oauth-code")
    web.routes[("GET", SAML2)] = boom
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert s.status()["avenue"] == ("error", "SSO replay for avenue: unexpected RuntimeError"), s.status()
        assert_log_safe(text)
    # A ReplayStopped still gives `login needed`.
    web = replay_web(childsmath_new="fake-childsmath")
    web.routes[("GET", SAML2)] = saml_page(action="https://evil.example/acs")
    with sync_env(REPLAY_ROWS) as s:
        out, text = s.run(web)
        assert out == {**ALL_OK, "avenue": "login needed"}, out
        assert s.status()["avenue"] == ("login needed", None), s.status()
        assert "SSO replay for avenue stopped at" in text, text


# AC68; changed AC35, AC36 — an attempt less than 30 minutes ago: no replay, no request of it, and
# `login needed`; 30 minutes or more, or a time later than now: the replay is done
def test_sync_replay_pause():
    from sources import store, sync

    assert sync.REPLAY_PAUSE_MIN == 30
    for record in (NOW - 29 * 60, NOW):
        web = replay_web()  # the Avenue and the childsmath sessions have expired
        with sync_env(REPLAY_ROWS) as s:
            set_replays(s.session, avenue=record, childsmath=record)
            out, text = s.run(web)
            assert out == {**ALL_OK, "avenue": "login needed", "childsmath": "login needed"}, (record, out)
            assert s.status()["avenue"] == ("login needed", None), s.status()
            assert s.status()["childsmath"] == ("login needed", None), s.status()
            urls = web.urls()
            assert AV_START not in urls and CHM_START not in urls, urls
            assert not any(u.startswith(MS + "/") for u in urls), urls
            assert urls.count(MYCOURSES) == 1 and urls.count(f"{CHM}/1bStuff/student_admin.php") == 1, urls
            minutes = (NOW - record) // 60
            for source in ("avenue", "childsmath"):
                assert f"{source}: SSO replay skipped, last attempt {minutes} min ago" in text, text
            assert store.load_replays(str(s.session)) == {"avenue": record, "childsmath": record}
            assert_log_safe(text)
    for record in (NOW - 30 * 60, NOW - 24 * 3600, NOW + 60):
        web = replay_web()
        with sync_env(REPLAY_ROWS) as s:
            set_replays(s.session, avenue=record, childsmath=record)
            out, text = s.run(web)
            assert out == ALL_OK, (record, out, text)
            assert s.sids("avenue") == expected_sids()["avenue"]
            assert s.sids("childsmath") == expected_sids()["childsmath"]
            urls = web.urls()
            assert urls.count(AV_START) == 2 and urls.count(CHM_START) == 1, urls
            assert "SSO replay skipped" not in text, text
            assert store.load_replays(str(s.session)) == {"avenue": NOW, "childsmath": NOW}


# AC68 across runs, AC69 — the record in $XDG_STATE_HOME/mactrack/session.json stops a replay in the
# next run less than 30 minutes later, and allows it 30 minutes later
def test_sync_replay_pause_across_runs():
    import server
    from sources.session import QutebrowserSource

    with sync_env(REPLAY_ROWS) as s, env(XDG_STATE_HOME=str(s.dir / "xdg")):
        path = s.dir / "xdg" / "mactrack" / "session.json"
        for now, replayed in ((NOW, True), (NOW + 29 * 60, False), (NOW + 30 * 60, True)):
            web = replay_web(childsmath_new="fake-childsmath")
            web.routes[("GET", SAML2)] = saml_page(action="https://evil.example/acs")  # the replay stops
            with capture_log() as log:
                out = server.run_sync(s.db, QutebrowserSource(str(s.store)), transport=web, now=now)
            assert out == {**ALL_OK, "avenue": "login needed"}, (now, out)
            urls = web.urls()
            assert (AV_START in urls) == replayed and (SAML2 in urls) == replayed, (now, urls)
            assert ("SSO replay skipped" in log.text()) != replayed, (now, log.text())
            last = now if replayed else NOW
            assert session_doc(path)["replays"] == {"avenue": last}, (now, session_doc(path))
            assert mode_of(path) == 0o600 and not s.session.exists()
            assert_log_safe(log.text())


# AC69 — session.json records the start time of each replay attempt: success, stop and network error,
# also in a sync that received no cookie; a skip and a sync with no replay keep the old time
def test_sync_records_replay_attempt():
    admin = f"{CHM}/1bStuff/student_admin.php"
    fpc = "fpc=fake-fpc; Path=/; Secure"

    def no_cookie_success(web):  # the first childsmath run is `login needed`; the chain sets no cookie
        calls = []

        def first_admin(req):
            calls.append(req)
            return chm_login() if len(calls) == 1 else html_page(CHM_1B_ADMIN)
        web.routes[("GET", CHM_CODE)] = web_reply(302, location="main_intro.php")
        web.routes[("GET", admin)] = first_admin
        web.routes[("GET", f"{CHM}/1zStuff/student_admin.php")] = html_page(CHM_1Z_ADMIN)

    cases = {
        "success, cookie": (lambda web: None, True),
        "success, no cookie": (no_cookie_success, False),
        "stop, cookie": (lambda web: web.routes.update({("GET", CHM_START): add_cookie(stop_password_page(), fpc)}), True),
        "stop, no cookie": (lambda web: web.routes.update({("GET", CHM_START): stop_password_page()}), False),
        "error, cookie": (lambda web: web.routes.update({("GET", CHM_START): web_reply(302, location=CHM_CODE, cookies=[fpc]),
                                                         ("GET", CHM_CODE): net_error()}), True),
        "error, no cookie": (lambda web: web.routes.update({("GET", CHM_START): net_error()}), False),
    }
    for name, (change, cookie) in cases.items():
        web = replay_web(avenue_new="fake-avenue")  # only childsmath needs a replay
        change(web)
        with sync_env(REPLAY_ROWS) as s:
            out, text = s.run(web)
            assert web.urls().count(CHM_START) == 1, (name, web.urls())
            doc = session_doc(s.session)
            assert doc["replays"] == {"childsmath": NOW}, (name, doc.get("replays"))
            assert bool(doc["cookies"]) == cookie, (name, [(c["host"], c["name"]) for c in doc["cookies"]])
            assert mode_of(s.session) == 0o600, name
            if name.startswith("success"):
                assert out == ALL_OK, (name, out, text)
            assert_log_safe(text)
    # A skip leaves the old time, also when the sync writes received cookies.
    web = replay_web()
    web.routes[("GET", CM_API + "/v2/student/courses")] = add_cookie(
        web.routes[("GET", CM_API + "/v2/student/courses")], "cm_session=fake-new-crowdmark; Path=/")
    with sync_env(REPLAY_ROWS) as s:
        set_replays(s.session, avenue=NOW - 60, childsmath=NOW - 10 * 60)
        out, text = s.run(web)
        assert AV_START not in web.urls() and CHM_START not in web.urls(), web.urls()
        doc = session_doc(s.session)
        assert doc["replays"] == {"avenue": NOW - 60, "childsmath": NOW - 10 * 60}, doc["replays"]
        assert [c["value"] for c in doc["cookies"]] == ["fake-new-crowdmark"], doc["cookies"]
    # A sync with no replay keeps the old record.
    with sync_env() as s:
        set_replays(s.session, avenue=NOW - 3600, childsmath=NOW - 7200)
        out, _ = s.run(set_cookie_web())
        assert out == ALL_OK, out
        doc = session_doc(s.session)
        assert doc["replays"] == {"avenue": NOW - 3600, "childsmath": NOW - 7200}, doc["replays"]
        assert len(doc["cookies"]) == 4, doc["cookies"]


# AC70 — the first Avenue run is `ok` with items: each replay problem keeps them; only the log records it
def test_sync_avenue_ok_kept_on_replay_problem():
    def ac65_network_error():
        web = syllabus_login_web()
        web.routes[("GET", SAML2)] = net_error()
        return web, None, "avenue: SSO replay for avenue: network error from"

    def ac65_skip():
        return syllabus_login_web(), NOW - 5 * 60, "avenue: SSO replay skipped, last attempt 5 min ago"

    def ac66_stop():
        web = deferred_login_web()
        web.routes[("GET", SAML2)] = saml_page(action="https://evil.example/acs")
        return web, None, "SSO replay for avenue stopped at"

    def ac66_network_error():
        web = deferred_login_web()
        web.routes[("GET", SAML2)] = net_error()
        return web, None, "avenue: SSO replay for avenue: network error from"

    def ac66_skip():
        return deferred_login_web(), NOW - 60, "avenue: SSO replay skipped, last attempt 1 min ago"

    for case in (ac65_network_error, ac65_skip, ac66_stop, ac66_network_error, ac66_skip):
        web, record, problem = case()
        with sync_env(REPLAY_ROWS) as s:
            if record is not None:
                set_replays(s.session, avenue=record)
            out, text = s.run(web)
            name = case.__name__
            assert out == ALL_OK, (name, out, text)
            assert s.status()["avenue"] == ("ok", None), (name, s.status())
            assert s.sids("avenue") == expected_sids()["avenue"], name
            urls = web.urls()
            assert urls.count(MYCOURSES) == 1, (name, urls)
            assert (AV_START in urls) == (record is None), (name, urls)
            assert problem in text, (name, text)
            if name.startswith("ac66"):
                assert urls.count(DOC_1B03) == 1 and s.weights("MATH 1B03") is None, (name, urls)
            expected = {"avenue": NOW} if record is None else {"avenue": record}
            assert session_doc(s.session)["replays"] == expected, (name, session_doc(s.session)["replays"])
            assert_log_safe(text)


# ---- Plan MCT-003 Step 2: the flat frontmatter reader with the zn reader rules ------------------
# The reader follows ParseFrontmatterFields, Unquote and Frontmatter of zn (internal/vault/parse.go).
# Each field is a list of strings, as in zn: a scalar is a list with one item.

# MCT-003 decision 10 — plain, quoted, flow list, block list, empty value, comment line; LF and CRLF
def test_fm_read_flat():
    from sources import frontmatter as fm

    lines = [
        "---",
        "title: Plain title",
        'quoted: "Q v"',
        "single: 'S v'",
        "flow: [a, 'b', \"c\", , \"\"]",
        "tags:",
        "  - x",
        '  - "y"',
        "  # a comment in the list",
        "  - z",
        "empty:",
        "# comment: not a key",
        "",
        "num: 12",
        "date: 2026-01-02",
        "---",
        "body line",
        "",
    ]
    expected = {
        "title": ["Plain title"], "quoted": ["Q v"], "single": ["S v"], "flow": ["a", "b", "c"],
        "tags": ["x", "y", "z"], "empty": [], "num": ["12"], "date": ["2026-01-02"],
    }
    for end in ("\n", "\r\n"):
        text = end.join(lines)
        fields, fenced = fm.read(text)
        assert fields == expected, (repr(end), fields)
        assert fenced is True, repr(end)
        block, body, fenced = fm.split(text)
        assert body == "body line" + end, (repr(end), body)
        assert fenced is True and len(block) == 14, (repr(end), block)
    # A value that looks like a number or a date stays text. first() gives the first item, as zn
    # firstScalar does, and "" for an empty list.
    fields, _ = fm.read("\n".join(lines))
    assert fm.first(fields["num"]) == "12" and fm.first(fields["flow"]) == "a", fields
    assert fm.first(fields["empty"]) == "", fields
    # A text with no frontmatter gives no fields, no block and the full text as the body.
    for text in ("no frontmatter\n", "", "--- \ntitle: a\n---\n", "x\n---\ntitle: a\n---\n", "---"):
        assert fm.read(text) == ({}, False), repr(text)
        assert fm.split(text) == (None, text, False), repr(text)
    # An empty frontmatter.
    assert fm.read("---\n---\nbody") == ({}, True)
    assert fm.split("---\r\n---\r\nbody") == ([], "body", True)


# MCT-003 AC114, AC115 — keys in lower case, Unquote, lists, the last of two equal keys,
# the task tag and the lower-case page-type key
def test_fm_read_zn_rules():
    from sources import frontmatter as fm

    def one(line):
        fields, fenced = fm.read("---\n" + line + "\n---\n")
        assert fenced, line
        return fields

    assert one("Due: 2026-01-02") == {"due": ["2026-01-02"]}
    assert one("STATUS : done") == {"status": ["done"]}
    # Unquote: the spaces at the two ends, then one pair of the same quote. No escape.
    assert one("title:  \t spaced  value \t ") == {"title": ["spaced  value"]}
    assert one('title: "a"') == {"title": ["a"]}
    assert one("title: ' a '") == {"title": [" a "]}
    assert one("title: \"'a'\"") == {"title": ["'a'"]}
    assert one("title: \"a'") == {"title": ["\"a'"]}
    assert one('title: "') == {"title": ['"']}
    assert one('title: ""') == {"title": [""]}
    assert one(r'title: "a\nb"') == {"title": ["a\\nb"]}
    assert one(r"title: 'it''s'") == {"title": ["it''s"]}
    # The spaces are the spaces of Go strings.TrimSpace: U+00A0 and U+3000 go, U+001F stays.
    assert one("title:  a　") == {"title": ["a"]}
    assert one("title: a\x1f") == {"title": ["a\x1f"]}
    # A list is found before the quotes go: '[a]' is text, [a, b] is a list. zn splits at each
    # comma and reads no quote around an item with a comma.
    assert one("x: '[a]'") == {"x": ["[a]"]}
    assert one("x: [a, b]") == {"x": ["a", "b"]}
    assert one('x: ["a, b"]') == {"x": ['"a', 'b"']}
    assert one("x: []") == {"x": []}
    # The last of two equal keys wins, and the note is not refused.
    assert one("due: 2026-01-01\nDue: 2026-02-02") == {"due": ["2026-02-02"]}
    assert one("tags:\n  - a\ntags: [b]") == {"tags": ["b"]}
    assert one("tags: [b]\nTags:\n  - c") == {"tags": ["c"]}
    # The `-` items of tags, and the task tag after lower case and one leading `#`.
    fields = one("tags:\n  - Work\n  - '#TASK'\n\t- x")
    assert fields == {"tags": ["Work", "#TASK", "x"]}, fields
    assert fm.has_task_tag(fields)
    for tags, task in (("[task]", True), ("Task", True), ("'#task'", True), ("[a, '#Task']", True),
                       ("'##task'", False), ("tasks", False), ("task, work", False), ("[]", False)):
        assert fm.has_task_tag(one("tags: " + tags)) == task, tags
    assert not fm.has_task_tag({})
    # zn reads no `- ` item at the start of a line as a list item.
    assert one("tags:\n- task") == {"tags": []}
    # Only the key `page-type` in lower case gives the note type, with exactly one value.
    for block, want, result in (
        ("page-type: task", "task", True),
        ("page-type: 'task'", "task", True),
        ("page-type: [task]", "task", True),
        ("page-type:\n  - task", "task", True),
        ("page-type: event", "task", False),
        ("page-type: event", "event", True),
        ("Page-Type: task", "task", False),
        ("page-type: [task, event]", "task", False),
        ("page-type: Task", "task", False),
        ("page-type: task\npage-type: event", "task", False),
        ("title: a", "task", False),
    ):
        text = "---\n" + block + "\n---\n"
        assert fm.has_page_type(text, want) == result, (block, want)
    assert one("Page-Type: task") == {"page-type": ["task"]}
    assert not fm.has_page_type("page-type: task\n", "task")


# MCT-003 AC83 read part — the reader splits lines only at `\n` and removes the `\r` at the line end
def test_fm_read_lines():
    from sources import frontmatter as fm

    text = ("---\r\n"
            "title: a b c\r\n"
            "note: c\vd\fe\x85f\x1cg\x1dh\x1ei\r\n"
            "mid: f\rg\r\n"
            "x: e\r\r\n"
            "---\r\n"
            "body\r\n")
    fields, fenced = fm.read(text)
    assert fenced
    assert fields == {
        "title": ["a b c"],
        "note": ["c\vd\fe\x85f\x1cg\x1dh\x1ei"],
        "mid": ["f\rg"],
        "x": ["e"],
    }, fields
    block, body, _ = fm.split(text)
    assert len(block) == 4 and body == "body\r\n", (block, body)
    # A \v or U+2028 at the start of a line does not make the line indented.
    assert fm.read("---\ntitle: a\n \n---\n") == ({"title": ["a"]}, True)


# MCT-003 AC71 reader part — the flat reader refuses what it cannot read; zn reads a duplicate key
# and an unclosed quote on one line, so the reader does not refuse them (AC115)
def test_fm_refuses_unreadable():
    from sources import frontmatter as fm

    refused = {
        "nested map": "parent:\n  child: fake-value",
        "nested map after a list item": "tags:\n  - a\n  child: fake-value",
        "| block": "body: |\n  fake-value",
        "|- block": "body: |-\n  fake-value",
        "> block": "body: >\n  fake-value\n  fake-more",
        ">+2 block": "body: >+2\n  fake-value",
        "| block with no line": "body: | # comment",
        "| block in a list": "tags:\n  - |\n    fake-value",
        "multi-line flow list": "tags: [fake-value,\n  b]",
        "multi-line flow list at the start of the line": "tags: [fake-value,\nb]",
        "multi-line quoted value": 'title: "fake-value\n  more"',
        "multi-line quoted value at the start of the line": 'title: "fake-value\nmore"',
        "multi-line plain value": "title: fake-value\n  more",
        "continued list item": "tags:\n  - fake-value\n    more",
        "indented key": "  title: fake-value",
    }
    for name, block in refused.items():
        text = "---\n" + block + "\n---\nbody\n"
        for t in (text, text.replace("\n", "\r\n")):
            try:
                fields = fm.read(t)
            except fm.FrontmatterError as e:
                assert "fake-value" not in str(e), (name, str(e))
                assert isinstance(e, ValueError), name
            else:
                raise AssertionError(f"{name}: not refused: {fields}")
    # No end fence: the reader also refuses what it cannot read.
    try:
        fm.read("---\ntitle: a\nparent:\n  child: b\n")
    except fm.FrontmatterError:
        pass
    else:
        raise AssertionError("nested map with no end fence: not refused")
    # zn reads these lines, so the reader does not refuse them.
    assert fm.read("---\ndue: a\ndue: b\n---\n") == ({"due": ["b"]}, True)
    assert fm.read('---\ntitle: "abc\n---\n') == ({"title": ['"abc']}, True)
    assert fm.read("---\ntitle: 'abc\"\n---\n") == ({"title": ["'abc\""]}, True)
    assert fm.read("---\ntitle: a: b\n---\n") == ({"title": ["a: b"]}, True)
    assert fm.read("---\ntitle: |a\n---\n") == ({"title": ["|a"]}, True)
    assert fm.read("---\ntitle: '|'\n---\n") == ({"title": ["|"]}, True)
    assert fm.read("---\ntags: [a]\n  # comment\n---\n") == ({"tags": ["a"]}, True)


# MCT-003 decision 10, AC68 — `fenced` is false when the frontmatter has no end fence
def test_fm_end_fence():
    from sources import frontmatter as fm

    for text in ("---\ntitle: a\nstatus: done\n", "---\r\ntitle: a\r\nstatus: done"):
        assert fm.read(text) == ({"title": ["a"], "status": ["done"]}, False), repr(text)
        block, body, fenced = fm.split(text)
        assert body == "" and fenced is False, repr(text)
        assert [line.rstrip("\r") for line in block if line] == ["title: a", "status: done"], block
    assert fm.read("---\n") == ({}, False)
    assert fm.split("---\n") == ([""], "", False)
    # The end fence can be the last line with no line end.
    assert fm.read("---\ntitle: a\n---") == ({"title": ["a"]}, True)
    assert fm.split("---\ntitle: a\n---") == (["title: a"], "", True)
    # As in zn, the frontmatter ends at the first line that starts with `---`, and the body
    # starts after these three characters and one line end.
    assert fm.split("---\ntitle: a\n----\nb: c\n---\n") == (["title: a"], "-\nb: c\n---\n", True)
    assert fm.split("---\ntitle: a\n---\n---\n") == (["title: a"], "---\n", True)
    assert fm.split("---\ntitle: a\n---\n\nbody") == (["title: a"], "\nbody", True)



# ---- Plan MCT-003 Step 3: the frontmatter writer: clean values, quotes and line edits ----------
# zn_fields() is a small copy of the zn reader rules (Frontmatter, ParseFrontmatterFields and Unquote
# in internal/vault/parse.go of the target branch). It is test code only and shares no code with
# sources/frontmatter.py, so a fault in the bridge reader does not hide a fault in the writer.

# The spaces of Go unicode.IsSpace (strings.TrimSpace).
ZN_SPACES = "\t\n\v\f\r \x85\xa0          " \
            "      　"
# Go `\s` is [\t\n\f\r ] and Go `\w` is [0-9A-Za-z_].
ZN_FRONTMATTER = re.compile(r"\A---\r?\n(?:---(?:\r?\n|\Z)|(.*?)\r?\n---\r?\n?)", re.DOTALL)
ZN_LIST_ITEM = re.compile(r"[\t\n\f\r ]*-[\t\n\f\r ]+(.*)")
ZN_KV = re.compile(r"([A-Za-z0-9_][0-9A-Za-z_-]*)[\t\n\f\r ]*:[\t\n\f\r ]*(.*)")


def zn_unquote(v):
    t = v.strip(ZN_SPACES)
    if len(t) >= 2 and t[0] in "\"'" and t[0] == t[-1]:
        return t[1:-1]
    return t


def zn_fields(text):
    """The fields that zn reads from a note text, or None when zn finds no frontmatter."""
    m = ZN_FRONTMATTER.match(text)
    if m is None:
        return None
    data, list_key = {}, ""
    for raw in (m.group(1) or "").split("\n"):
        raw = raw.rstrip("\r")
        trimmed = raw.strip(ZN_SPACES)
        if trimmed == "" or trimmed.startswith("#"):
            continue
        item = ZN_LIST_ITEM.fullmatch(raw)
        if list_key and raw[:1] in ("\t", "\n", "\f", "\r", " ") and raw and item:
            data[list_key].append(zn_unquote(item.group(1)))
            continue
        kv = ZN_KV.fullmatch(raw)
        if kv is None:
            list_key = ""
            continue
        key, rest = kv.group(1).lower(), kv.group(2).strip(ZN_SPACES)
        if rest == "":
            list_key = key
            data[key] = []
            continue
        list_key = ""
        if rest.startswith("[") and rest.endswith("]"):
            data[key] = [v for v in (zn_unquote(s) for s in rest[1:-1].split(",")) if v != ""]
        else:
            data[key] = [zn_unquote(rest)]
    return data


def zn_wikilinks(text):
    """The wikilink targets that zn wikilinkRe finds in the full note text."""
    return re.findall(r"!?\[\[([^\]|]+?)(?:\\?\|[^\]]+)?\]\]", text)


def control_chars(text):
    return [c for c in text if ord(c) < 0x20 or 0x7f <= ord(c) <= 0x9f]


# MCT-003 AC82, AC83 write part — clean() removes the control characters and makes no line
def test_fm_clean_control():
    from sources import frontmatter as fm

    for cp in list(range(0x20)) + [0x7f] + list(range(0x80, 0xa0)):
        c = chr(cp)
        want = "a b" if c in "\n\r\t" else "ab"
        assert fm.clean("a" + c + "b") == want, hex(cp)
    # A CRLF line end is one space. Two line ends are two spaces.
    assert fm.clean("a\r\nb") == "a b"
    assert fm.clean("a\n\rb") == "a  b"
    assert fm.clean("a\r\n\r\nb\tc") == "a  b c"
    # \v, \f and U+0085 go. U+2028 and U+2029 stay in their line.
    assert fm.clean("a\vb\fc\x85d") == "abcd"
    assert fm.clean("a b c") == "a b c"
    assert fm.clean("plain é ü 中") == "plain é ü 中"
    # Each control character goes from the written note too, and the value stays on one line.
    every = "".join(chr(cp) for cp in list(range(0x20)) + [0x7f] + list(range(0x80, 0xa0)))
    for title in (every, "x" + every + "y", "a b c" + every):
        note = fm.update("---\ntitle: old\n---\nbody\n", set={"title": title})
        lines, body, fenced = fm.split(note)
        assert fenced and body == "body\n" and len(lines) == 1, repr(note)
        assert control_chars(lines[0]) == [], repr(lines[0])
        assert fm.read(note)[0]["title"] == [fm.clean(title)], repr(note)
        assert zn_fields(note)["title"] == [fm.clean(title)], repr(note)
    assert fm.read(fm.update("", set={"title": "a b"}))[0] == {"title": ["a b"]}


# MCT-003 AC84, AC85 — the quote rule, the three quote forms and no escape
def test_fm_quote_rule():
    from sources import frontmatter as fm

    def quoted(out):
        return len(out) >= 2 and out[0] in "'\"" and out[0] == out[-1]

    def check(value, out):
        note = fm.update("", set={"x": value})
        want = fm.clean(value) if isinstance(value, str) else out
        assert fm.read(note)[0] == {"x": [want]}, (value, note)
        assert zn_fields(note) == {"x": [want]}, (value, note)

    # The start characters, the end characters and the texts of AC84 give quotes.
    must = [c + "x" for c in " -?:,[]{}#&*!|>'\"%@`"]
    must += ["x" + c for c in " :[]{}'\""]
    must += ["a: b", "a#b", "a ]]b", "", "true", "True", "FALSE", "null", "NULL", "~", "123", "1.5",
             "-1", "+2", "1e3", "0x1F", "0o7", "0b11", "1_000", ".inf", "-.Inf", ".NaN", "1:30", "nan",
             " lead", "trail　", " x"]
    for value in must:
        out = fm.scalar(value)
        assert quoted(out), (value, out)
        # No escape: the text in the quotes is the value, character for character.
        assert out[1:-1] == value, (value, out)
        check(value, out)
    # Else the value is plain.
    plain = ["Lab 3 report", "a:b", "a,b", "x-y", "it's", "a\\b", "50%", "C++", "2026-12-03",
             "2026-12-03T09:00", "a [b] c", "a b", "é", "x!", "1.2.3", "yes", "a'b\"c"]
    for value in plain:
        out = fm.scalar(value)
        assert out == value, (value, out)
        check(value, out)
    # The three quote forms of AC85.
    assert fm.scalar("-x") == "'-x'"
    assert fm.scalar('"x"') == "'\"x\"'"
    assert fm.scalar("a\\b ") == "'a\\b '"
    assert fm.scalar("'x'") == "\"'x'\""
    assert fm.scalar("it's ") == "\"it's \""
    assert fm.scalar("it's \"x\"#") == "'it's \"x\"#'"
    assert fm.scalar("'a\\b'") == "''a\\b''"
    for value in ("'x'", "it's ", "'", "\"", "\\'", "'\"", "it's \"x\"#", "a\\b's: c"):
        out = fm.scalar(value)
        assert "\\\\" not in out.replace(value, ""), (value, out)
        check(value, out)
    # Numbers and bools that the bridge writes stay plain. Other types are refused.
    assert (fm.scalar(12), fm.scalar(-3), fm.scalar(1.5), fm.scalar(True), fm.scalar(False)) == \
        ("12", "-3", "1.5", "true", "false")
    check(12, "12")
    for bad, error in ((None, TypeError), (b"x", TypeError), (float("nan"), ValueError), (float("inf"), ValueError)):
        try:
            fm.scalar(bad)
        except error:
            pass
        else:
            raise AssertionError(f"not refused: {bad!r}")
    # A list is a flow list of plain items. An item that a flow list cannot keep is refused.
    note = fm.update("", set={"tags": ["task", "work"]})
    assert note == "---\ntags: [task, work]\n---\n", note
    assert fm.read(note)[0] == zn_fields(note) == {"tags": ["task", "work"]}
    assert fm.update("", set={"tags": []}) == "---\ntags: []\n---\n"
    # An item goes through clean() as a scalar does.
    assert fm.update("", set={"tags": ["a\nb"]}) == "---\ntags: [a b]\n---\n"
    for items in (["a,b"], [""], ["#task"], ["\x1b"], ["[x]"]):
        try:
            fm.update("", set={"tags": items})
        except ValueError:
            pass
        else:
            raise AssertionError(f"not refused: {items!r}")


# MCT-003 AC86 — each `[[` becomes `[ [`, so zn finds no wikilink in a value
def test_fm_no_wikilink():
    from sources import frontmatter as fm

    assert fm.clean("[[a]]") == "[ [a]]"
    assert fm.clean("[[[b") == "[ [ [b"
    assert fm.clean("[[[[") == "[ [ [ ["
    assert fm.clean("x[\n[y") == "x[ [y"
    assert fm.clean("a [ [b") == "a [ [b"
    assert fm.scalar("[[Note]]") == "'[ [Note]]'"
    assert fm.scalar("see [[Note|x]] here") == "'see [ [Note|x]] here'"
    assert fm.scalar("see [[Note|x] here") == "see [ [Note|x] here"
    for title in ("[[a]]", "[[[b", "x [[Note]] y", "[[a|b]]", "![[img.png]]", "[\n[a]]", "[[\x1b[a]]"):
        note = fm.update("---\ntitle: old\n---\nbody\n", set={"title": title})
        assert "[[" not in note and zn_wikilinks(note) == [], (title, note)
        assert fm.read(note)[0]["title"] == zn_fields(note)["title"] == [fm.clean(title)], note
    # A wikilink in the body stays: the writer changes only frontmatter lines.
    note = fm.update("---\ntitle: a\n---\nsee [[Note]]\n", set={"title": "[[b]]"})
    assert zn_wikilinks(note) == ["Note"], note


# MCT-003 AC18, AC87 items 1 and 2 — each title of the AC87 list through clean() and update()
def test_fm_title_round_trip():
    from sources import frontmatter as fm

    titles = [
        ("line\nbreak", "line break"), ("crlf\r\nbreak", "crlf break"), ("---", "---"),
        ("a\n---\nb", "a --- b"), ("---\ntitle: x\n---", "--- title: x ---"),
        ("a: b", "a: b"), ("a # b", "a # b"), ("#x", "#x"), ('"', '"'), ("\\", "\\"), ("'", "'"),
        (" lead", " lead"), ("trail ", "trail "), ("[a]", "[a]"), ("{a}", "{a}"), ("- x", "- x"),
        ("&x", "&x"), ("*x", "*x"), ("!x", "!x"), ("|x", "|x"), (">x", ">x"), ("%x", "%x"),
        ("@x", "@x"), ('"x"', '"x"'), ("'x'", "'x'"), ('it\'s "x"', 'it\'s "x"'),
        ("a\\b's", "a\\b's"), ("[[Note]]", "[ [Note]]"), ("esc\x1b[31mred", "esc[31mred"),
        ("nel\x85x", "nelx"), ("ls x", "ls x"), ("true", "true"), ("123", "123"), ("", ""),
        ("Lab 3: Report #2 [draft]", "Lab 3: Report #2 [draft]"),
    ]
    bases = ["---\nmactrack_id: 7\ntitle: old\ncustom: keep\n---\nbody\n",
             "---\r\nmactrack_id: 7\r\ntitle: old\r\ncustom: keep\r\n---\r\nbody\r\n",
             "body only\n"]
    for title, want in titles:
        assert fm.clean(title) == want, (title, fm.clean(title))
        for base in bases:
            note = fm.update(base, set={"title": title})
            fields, fenced = fm.read(note)
            zn = zn_fields(note)
            assert fenced and fields["title"] == [want], (title, note)
            assert zn is not None and zn["title"] == [want], (title, note, zn)
            # The frontmatter has no other new key and no other new line.
            before = fm.read(base)[0]
            assert fields == zn == dict(before, title=[want]), (title, note)
            lines = fm.split(note)[0]
            assert len(lines) == max(len(fm.split(base)[0] or []), 1), (title, lines)
            # The body stays, and the next write of the same title gives the same text.
            assert note.endswith(fm.split(base)[1]), (title, note)
            assert fm.update(note, set={"title": title}) == note, (title, note)


# MCT-003 AC19 — a change, an addition and a removal keep the other lines and the body byte for byte
def test_fm_update_keeps_bytes():
    from sources import frontmatter as fm

    before = [
        "---",
        "mactrack_id: 7",
        "# a user comment: keep",
        "title: Old",
        "custom:   'odd'   ",
        "tags:",
        "  - task",
        "  # a comment in the list",
        "  - x",
        "status: open",
        "weight: 5",
        "Mixed_Key: [a,b ,  c]",
        "",
        "---",
        "body line",
        "",
        "  indented: body",
        "---",
        "end [[link]]",
    ]
    after = [
        "---",
        "mactrack_id: 7",
        "# a user comment: keep",
        "title: Old",
        "custom:   'odd'   ",
        "tags: [task]",
        "  # a comment in the list",
        "status: done",
        "Mixed_Key: [a,b ,  c]",
        "",
        "due: 2026-12-03T09:00",
        "---",
        "body line",
        "",
        "  indented: body",
        "---",
        "end [[link]]",
    ]
    for end in ("\n", "\r\n"):
        text = end.join(before)
        out = fm.update(text, set={"status": "done", "due": "2026-12-03T09:00", "tags": ["task"]},
                        remove=["weight", "absent"])
        assert out == end.join(after), (repr(end), out)
        # A removal of a key with list items removes the items. The comment stays.
        out = fm.update(text, remove=["tags"])
        assert out == end.join(before[:5] + [before[7]] + before[9:]), (repr(end), out)
        # No change gives the same text.
        assert fm.update(text) == text and fm.update(text, remove=["absent"]) == text
    # A note with no frontmatter gets one at the top, with the line end of its first line.
    assert fm.update("body\r\nx\n", set={"title": "a"}) == "---\r\ntitle: a\r\n---\r\nbody\r\nx\n"
    assert fm.update("body\n", set={"title": "a", "kind": "lab"}) == "---\ntitle: a\nkind: lab\n---\nbody\n"
    assert fm.update("", set={"title": "a"}) == "---\ntitle: a\n---\n"
    assert fm.update("---", set={"k": "v"}) == "---\nk: v\n---\n---"
    assert fm.update("body\n", remove=["title"]) == "body\n"
    # An empty frontmatter, and the removal of the last key.
    assert fm.update("---\n---\nbody", set={"k": "v"}) == "---\nk: v\n---\nbody"
    assert fm.update("---\r\n---\r\nbody", set={"k": "v"}) == "---\r\nk: v\r\n---\r\nbody"
    assert fm.update("---\nk: v\n---\nbody", remove=["k"]) == "---\n---\nbody"
    assert fm.update("---\r\nk: v\r\n---", remove=["k"]) == "---\r\n---"
    # The end fence can be the last line with no line end, and the body can have `---` lines.
    assert fm.update("---\nk: v\n---", set={"k": "w"}) == "---\nk: w\n---"
    assert fm.update("---\nk: v\n----\n---\n", set={"j": "1"}) == "---\nk: v\nj: '1'\n----\n---\n"
    # A frontmatter that the reader cannot read, or with no end fence, is refused. The error has
    # no value of the note.
    for text in ("---\nparent:\n  child: fake-value\n---\nbody\n", "---\ntitle: fake-value\n",
                 "---\r\ntitle: fake-value"):
        try:
            fm.update(text, set={"title": "a"})
        except fm.FrontmatterError as e:
            assert "fake-value" not in str(e), str(e)
        else:
            raise AssertionError(f"not refused: {text!r}")
    # A key that is not a lower-case zn key is refused.
    for key in ("Title", "a b", "", "-x", "x:"):
        try:
            fm.update("", set={key: "v"})
        except ValueError:
            pass
        else:
            raise AssertionError(f"key not refused: {key!r}")


# MCT-003 AC116 — for a key on two lines, only the last line changes, with its key text
def test_fm_update_duplicate_key():
    from sources import frontmatter as fm

    for end in ("\n", "\r\n"):
        cases = [
            (["Due: 2026-01-01", "title: a", "due: 2026-01-02"],
             ["Due: 2026-01-01", "title: a", "due: 2026-02-02"]),
            (["due: 2026-01-01", "title: a", "Due: 2026-01-02"],
             ["due: 2026-01-01", "title: a", "Due: 2026-02-02"]),
            (["DUE : 2026-01-01", "x: 1", "Due  :2026-01-02", "y: 2"],
             ["DUE : 2026-01-01", "x: 1", "Due  : 2026-02-02", "y: 2"]),
            (["due: 2026-01-01", "Due:", "  - 2026-01-02", "  # c", "  - x", "z: 3"],
             ["due: 2026-01-01", "Due: 2026-02-02", "  # c", "z: 3"]),
        ]
        for before, after in cases:
            text = end.join(["---"] + before + ["---", "body", ""])
            out = fm.update(text, set={"due": "2026-02-02"})
            assert out == end.join(["---"] + after + ["---", "body", ""]), (before, out)
            assert fm.read(out)[0]["due"] == zn_fields(out)["due"] == ["2026-02-02"], out
            # A removal removes each line of the key.
            out = fm.update(text, remove=["due"])
            assert "due" not in fm.read(out)[0] and "due" not in zn_fields(out), out
            assert [ln for ln in fm.split(out)[0] if ln.rstrip("\r").lower().startswith("due")] == [], out
        # The last line already has the value: no line changes.
        text = end.join(["---", "due: 2026-01-01", "Due: 2026-02-02", "---", ""])
        assert fm.update(text, set={"due": "2026-02-02"}) == text


# MCT-003 AC51 file part — the same values give the same text
def test_fm_update_same_value():
    from sources import frontmatter as fm

    values = {"mactrack_id": "7", "title": "it's \"x\"", "status": "done", "due": "2026-12-03T09:00",
              "weight": 5, "tags": ["task"], "course": "MATH 1ZA3", "empty": ""}
    for base in ("", "body\n", "---\r\ncustom: keep\r\n---\r\nbody\r\n"):
        note = fm.update(base, set=values)
        assert fm.update(note, set=values) == note, note
        assert fm.update(fm.update(note, set=values), set=values) == note
    # A value that the user wrote in another form, but that reads as the same value, keeps its line.
    text = ("---\nstatus: \"done\"\ntitle:   'a b'  \ntags:\n  - task\nweight: '5'\n"
            "due: \"2026-12-03\"\n---\nbody\n")
    assert fm.update(text, set={"status": "done", "title": "a b", "tags": ["task"], "weight": 5,
                                "due": "2026-12-03"}) == text
    # A different value changes only its line.
    assert fm.update(text, set={"status": "open"}) == text.replace('status: "done"', "status: open")


# ---- Spec MCT-003 Step 4: the configuration, the zn marker, the file names and the snapshot path ----

class no_fs_access:
    """Record each os call that reads or makes a file or folder while the block runs."""

    NAMES = ("stat", "lstat", "open", "scandir", "listdir", "mkdir", "makedirs", "replace", "rename")

    def __enter__(self):
        self.parts = [record_calls(n) for n in self.NAMES]
        for p in self.parts:
            p.__enter__()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.parts):
            p.__exit__(*exc)

    def calls(self):
        return {p.name: p.calls for p in self.parts if p.calls}


# MCT-003 AC42 configuration part — the default bridge folder is MACTrack, MACTRACK_VAULT_FOLDER
# replaces it; AC43 configuration part — no vault gives the reason and no file access
def test_bridge_config_env():
    from sources import zennotes as zn

    with vault_env() as v:
        cfg, why = zn.config()
        assert why is None, why
        assert cfg.vault == os.path.realpath(v.vault) and cfg.folder == ("MACTrack",), cfg
        assert cfg.bridge == os.path.join(os.path.realpath(v.vault), "MACTrack") and cfg.readback is True, cfg
        assert list(v.vault.iterdir()) == [], "config() made a file or a folder in the vault"
    for value, parts in (("School/Notes", ("School", "Notes")), ("MACTrack/", ("MACTrack",)),
                         ("./a//b", ("a", "b")), ("a..b", ("a..b",)), ("Lab #1", ("Lab #1",))):
        with vault_env(folder=value) as v:
            cfg, why = zn.config()
            assert why is None and cfg.folder == parts, (value, cfg, why)
            assert cfg.bridge == os.path.join(os.path.realpath(v.vault), *parts), cfg
    for value in (None, ""):
        with env(MACTRACK_VAULT=value, MACTRACK_VAULT_FOLDER="../fake-x"), no_fs_access() as fs:
            assert zn.config() == (None, zn.NO_VAULT), value
        assert fs.calls() == {}, fs.calls()
        assert "not set" in zn.NO_VAULT and "\n" not in zn.NO_VAULT
    # A relative vault path is refused, so the bridge never writes below the working directory.
    with env(MACTRACK_VAULT="fake-vault"), no_fs_access() as fs:
        assert zn.config() == (None, zn.VAULT_NOT_ABSOLUTE)
    assert fs.calls() == {}, fs.calls()


# MCT-003 AC113 configuration part — a vault path through a symbolic link gives the real path
def test_bridge_config_realpath():
    from sources import zennotes as zn

    base = Path(tempfile.mkdtemp(prefix="realpath-", dir=TEST_HOME))
    (base / "real" / "sub").mkdir(parents=True)
    (base / "link").symlink_to(base / "real", target_is_directory=True)
    real = os.path.realpath(base / "real")
    for given, expected in ((base / "link", real), (base / "link" / "sub", os.path.join(real, "sub"))):
        with vault_env(vault=given, folder="Bridge"):
            cfg, why = zn.config()
            assert why is None and cfg.vault == expected, (given, cfg, why)
            assert "link" not in Path(cfg.vault).parts and not os.path.islink(cfg.vault), cfg.vault
            assert cfg.bridge == os.path.join(expected, "Bridge"), cfg.bridge


# MCT-003 AC96 configuration part — MACTRACK_VAULT_READBACK=0 turns the read-back off, each other
# value and no value keep it on
def test_bridge_readback_flag():
    from sources import zennotes as zn

    for value, on in ((None, True), ("1", True), ("no", True), ("false", True), ("", True),
                      (" 0", True), ("0", False)):
        with vault_env(), env(MACTRACK_VAULT_READBACK=value):
            cfg, why = zn.config()
            assert why is None and cfg.readback is on, (value, cfg, why)


# MCT-003 AC17, AC50 message part — an absolute, empty or `..` bridge folder value is refused, with a
# reason of one line that has no part of the value, and config() makes no file
def test_bridge_folder_value_refused():
    from sources import zennotes as zn

    bad = ("/fake-abs", "../fake-x", "a/../../fake-x", "", "..", "fake-a/..", ".", "./", "/", "fake\0x")
    for value in bad:
        try:
            zn.check_folder(value)
            raise RuntimeError(f"check_folder() took {value!r}")
        except ValueError as e:
            assert str(e) == zn.BAD_FOLDER, (value, e)
        if "\0" in value:
            continue  # the environment cannot hold a NUL character
        with vault_env(folder=value) as v:
            assert zn.config() == (None, zn.BAD_FOLDER), value
            assert list(v.vault.iterdir()) == [] and sorted(v.vault.parent.iterdir()) == sorted([v.vault, v.config]), value
    assert "\n" not in zn.BAD_FOLDER and "fake" not in zn.BAD_FOLDER and "MACTRACK_VAULT_FOLDER" in zn.BAD_FOLDER
    assert zn.check_folder("MACTrack") == ("MACTrack",)


# MCT-003 AC3 setting part — the zn setting task_note_marker, as zn LoadPrefs() reads it
def test_zn_marker_setting():
    from sources import zennotes as zn

    for marker, expected in (("page-type", "page-type"), ("tag", "tag"), (" Page-Type ", "page-type"),
                             ("other", "tag"), ("", "tag")):
        with vault_env(marker=marker):
            assert zn.zn_marker() == expected, (marker, zn.zn_marker())
    with vault_env() as v:
        assert not (v.config / "config.toml").exists()
        assert zn.zn_marker() == "tag", "no file"
        toml = v.config / "config.toml"
        for text in (b"", b"[editor]\ntab_size = 4\n", b"[terminal]\nmath = \"typst\"\n",
                     b"[terminal\ntask_note_marker = \"page-type\"\n", b"terminal = 1\n",
                     b"[terminal]\ntask_note_marker = 1\n", b"[terminal]\ntask_note_marker = [\"page-type\"]\n",
                     b"[terminal]\ntask_note_marker = \"page-type\xff\"\n", b"task_note_marker = \"page-type\"\n"):
            toml.write_bytes(text)
            assert zn.zn_marker() == "tag", text
        toml.unlink()
        toml.mkdir()
        assert zn.zn_marker() == "tag", "config.toml is a folder"
    # The zn order of the folders: ZENNOTES_CONFIG_DIR, then XDG_CONFIG_HOME/zennotes, then
    # ~/.config/zennotes. HOME is a folder below TEST_HOME, so no real zn configuration is read.
    base = Path(tempfile.mkdtemp(prefix="zn-dirs-", dir=TEST_HOME))
    for sub in ("explicit", "xdg/zennotes", "home/.config/zennotes"):
        (base / sub).mkdir(parents=True)
    (base / "explicit" / "config.toml").write_text('[terminal]\ntask_note_marker = "page-type"\n')
    (base / "xdg" / "zennotes" / "config.toml").write_text('[terminal]\ntask_note_marker = "page-type"\n')
    (base / "home" / ".config" / "zennotes" / "config.toml").write_text('[terminal]\ntask_note_marker = "page-type"\n')
    cases = (({"ZENNOTES_CONFIG_DIR": str(base / "explicit")}, base / "explicit"),
             ({"ZENNOTES_CONFIG_DIR": " ", "XDG_CONFIG_HOME": str(base / "xdg")}, base / "xdg" / "zennotes"),
             ({"ZENNOTES_CONFIG_DIR": None, "XDG_CONFIG_HOME": str(base / "xdg")}, base / "xdg" / "zennotes"),
             ({"ZENNOTES_CONFIG_DIR": None, "XDG_CONFIG_HOME": None}, base / "home" / ".config" / "zennotes"))
    for values, folder in cases:
        with env(**{"HOME": str(base / "home"), "XDG_CONFIG_HOME": None, **values}):
            assert zn.zn_config_dir() == str(folder), (values, zn.zn_config_dir())
            assert zn.zn_marker() == "page-type", values
    with env(HOME=str(base / "absent"), ZENNOTES_CONFIG_DIR=None, XDG_CONFIG_HOME=None):
        assert zn.zn_marker() == "tag"


# MCT-003 AC62 (F7), AC15 name part — a file name keeps letters, digits, spaces and -_.,()&'; `#` goes
# away; each other character becomes `-`; two or more spaces become one; no dot at the start; 100
# characters; an empty name is item-<id>
def test_bridge_file_names():
    from sources import zennotes as zn

    cases = {
        "Lab 1: Intro/Setup": "Lab 1- Intro-Setup",
        "a\\b": "a-b",
        "../../etc/passwd": "-..-etc-passwd",
        "..\\..\\x": "-..-x",
        "Lab #3": "Lab 3",
        "Assignment # 1": "Assignment 1",
        "Test#2": "Test2",
        "a  b   c": "a b c",
        "Lab ## 4 #": "Lab 4",
        "...hidden": "hidden",
        ". .x": "x",
        "  Quiz 2  ": "Quiz 2",
        "Quiz-2_b.(v1), A&B's": "Quiz-2_b.(v1), A&B's",
        "Cafe\u0301 \u00e9t\u00e9": "Caf\u00e9 \u00e9t\u00e9",
        "\u6f22\u5b57 3": "\u6f22\u5b57 3",
        "tab\there\nx\x00y": "tab-here-x-y",
        "\U0001f642 x": "- x",
        "a\u00a0b\u2028c": "a-b-c",
        "x\u00b2 \u0663": "x- \u0663",
        "[[Note]] *a* `b` <c> | d? \"e\" ~f": "--Note-- -a- -b- -c- - d- -e- -f",
        "x" * 150: "x" * 100,
        " " + "y" * 100 + "z": "y" * 100,
    }
    for title, expected in cases.items():
        name = zn.file_name(title, 7)
        assert name == expected, (title, name, expected)
    for title in ("", None, "...", "  ", ". . .", " .", "#", "# #", ".#"):
        assert zn.file_name(title, 42) == "item-42", (title, zn.file_name(title, 42))
    for title in list(cases) + ["..", ".", "/", "\\", "a/../../b", "../" * 40]:
        name = zn.file_name(title, 9)
        assert name and "/" not in name and "\\" not in name and "#" not in name and "\0" not in name, (title, name)
        assert not name.startswith(".") and name not in (".", "..") and len(name) <= zn.NAME_CHARS, (title, name)
        path = os.path.normpath(os.path.join("Bridge", "Course", name + ".md"))
        assert os.path.dirname(path) == os.path.join("Bridge", "Course"), (title, path)


# MCT-003 AC102 — a file name has at most 200 bytes in UTF-8, cut at a character boundary, so a
# note with ` (N).md` can be written
def test_bridge_file_name_bytes():
    from sources import zennotes as zn

    folder = Path(tempfile.mkdtemp(prefix="names-", dir=TEST_HOME))
    cases = (("\u6f22" * 100, "\u6f22" * 66),             # 3 bytes each: 198 bytes
             ("\U00020000" * 100, "\U00020000" * 50),     # 4 bytes each: 200 bytes
             ("a" + "\U00020000" * 100, "a" + "\U00020000" * 49),
             ("ab" + "\u6f22" * 100, "ab" + "\u6f22" * 66),
             ("\u00e9" * 100, "\u00e9" * 100),            # 2 bytes each: 200 bytes, no cut
             ("\u6f22" * 66 + " \u6f22", "\u6f22" * 66))  # the space at the end after the cut goes away
    for title, expected in cases:
        name = zn.file_name(title, 3)
        assert name == expected, (len(name), len(expected), len(name.encode()))
        data = name.encode("utf-8")
        assert len(data) <= zn.NAME_BYTES and data.decode("utf-8") == name, len(data)
        (folder / f"{name} (99).md").write_text("x")
    assert sorted(p.name for p in folder.iterdir()) == sorted({f"{e} (99).md" for _, e in cases})


# MCT-003 plan decision 3 — zennotes.json is in the state directory below XDG_STATE_HOME, not in
# the repository, and bridge_path() makes no file
def test_store_bridge_path():
    from sources import store

    state = TEST_HOME / "bridge-state"
    with env(XDG_STATE_HOME=str(state)):
        path = store.bridge_path()
        assert path == str(state / "mactrack" / "zennotes.json"), path
        assert (state / "mactrack").is_dir() and not os.path.exists(path), path
        assert os.path.dirname(path) == store.state_dir() and os.path.dirname(path) == os.path.dirname(store.lock_path())
    assert Path(store.bridge_path()).is_relative_to(TEST_HOME), store.bridge_path()
    assert not Path(store.bridge_path()).resolve().is_relative_to(ROOT), store.bridge_path()


def tree_state(folder):
    """Give {relative path: (bytes or link target, st_mtime_ns)} for each entry below folder, with
    no link followed. A folder gives None as its bytes."""
    state = {}
    for dirpath, dirnames, filenames in os.walk(folder):
        for n in dirnames + filenames:
            p = os.path.join(dirpath, n)
            st = os.lstat(p)
            if os.path.islink(p):
                data = ("link", os.readlink(p))
            elif os.path.isdir(p):
                data = None
            else:
                data = Path(p).read_bytes()
            state[os.path.relpath(p, folder)] = (data, st.st_mtime_ns)
    return state


def bridge_temps(folder):
    """Give the names of the temporary files of write_atomic() below folder."""
    return sorted(n for _, _, files in os.walk(folder) for n in files
                  if n.startswith(".mactrack-") and n.endswith(".tmp"))


# MCT-003 AC16 folder part, AC17 link part, AC97 open part — open_root() opens the vault and each
# component of the bridge folder with O_DIRECTORY | O_NOFOLLOW, makes an absent component, and
# refuses a component that is a symbolic link, inside or outside the vault
def test_bridge_open_root():
    from sources import zennotes as zn

    assert zn.DIR_FD_OK, "this platform has no dir_fd access"
    with vault_env(folder="School/Notes") as v:
        cfg, why = zn.config()
        assert why is None, why
        fd = zn.open_root(cfg.vault, cfg.folder)
        try:
            bridge = v.vault / "School" / "Notes"
            assert bridge.is_dir() and not bridge.is_symlink(), sorted(v.vault.iterdir())
            assert os.path.samestat(os.fstat(fd), os.stat(bridge)), "open_root() gave another folder"
        finally:
            os.close(fd)
        fd = zn.open_root(cfg.vault, "School/Notes")  # an existing folder, and a folder value
        try:
            assert os.path.samestat(os.fstat(fd), os.stat(bridge))
        finally:
            os.close(fd)
        assert sorted(p.name for p in v.vault.rglob("*")) == ["Notes", "School"]

    outside = Path(tempfile.mkdtemp(prefix="outside-", dir=TEST_HOME))
    (outside / "keep.md").write_text("outside\n")
    before = tree_state(outside)
    cases = (
        ("MACTrack", lambda vault: (vault / "MACTrack").symlink_to(outside, target_is_directory=True)),
        ("MACTrack/Sub", lambda vault: (vault / "MACTrack").symlink_to(outside, target_is_directory=True)),
        ("School/Notes", lambda vault: ((vault / "Real").mkdir(),
                                        (vault / "School").symlink_to(vault / "Real", target_is_directory=True))),
        ("School/Notes", lambda vault: ((vault / "School").mkdir(),
                                        (vault / "School" / "Notes").symlink_to(outside, target_is_directory=True))),
        ("MACTrack", lambda vault: (vault / "MACTrack").symlink_to(outside / "absent")),
        ("MACTrack", lambda vault: (vault / "MACTrack").symlink_to(vault / "absent")),
    )
    for value, prepare in cases:
        with vault_env(folder=value) as v:
            prepare(v.vault)
            vault_before = tree_state(v.vault)
            cfg, why = zn.config()
            try:
                os.close(zn.open_root(cfg.vault, cfg.folder))
                raise RuntimeError(f"open_root() opened {value} through a link")
            except OSError:
                pass
            assert tree_state(v.vault) == vault_before, (value, tree_state(v.vault))
            assert tree_state(outside) == before, (value, tree_state(outside))
            assert not (outside / "absent").exists() and not (v.vault / "absent").exists(), value
    # A file at the name of the bridge folder is refused, and its bytes do not change.
    with vault_env() as v:
        (v.vault / "MACTrack").write_text("a file\n")
        try:
            os.close(zn.open_root(str(v.vault), ("MACTrack",)))
            raise RuntimeError("open_root() opened a file")
        except NotADirectoryError:
            pass
        assert (v.vault / "MACTrack").read_text() == "a file\n"
    # The vault itself must be the real path: a vault path that is a link is refused.
    with vault_env() as v:
        link = v.vault.parent / "vault-link"
        link.symlink_to(v.vault, target_is_directory=True)
        try:
            os.close(zn.open_root(str(link), ("MACTrack",)))
            raise RuntimeError("open_root() opened the vault through a link")
        except OSError:
            pass
        assert list(v.vault.iterdir()) == [], sorted(v.vault.iterdir())
    # Bad folder values and bad names are refused before a file access.
    with vault_env() as v:
        for folder in ("../fake-x", "/fake-abs", "", ("..",), ("a/b",), ("",), ("fake\0x",), ()):
            with no_fs_access() as fs:
                try:
                    zn.open_root(str(v.vault), folder)
                    raise RuntimeError(f"open_root() took {folder!r}")
                except ValueError as e:
                    assert str(e) in (zn.BAD_FOLDER, zn.BAD_NAME), (folder, e)
            assert fs.calls() == {}, (folder, fs.calls())
        root = os.open(v.vault, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for name in ("", ".", "..", "a/b", "../x", "x\0y", None):
                try:
                    zn.open_dir(root, name, make=True)
                    raise RuntimeError(f"open_dir() took {name!r}")
                except ValueError as e:
                    assert str(e) == zn.BAD_NAME, (name, e)
            try:
                zn.open_dir(root, "Absent")
                raise RuntimeError("open_dir() opened an absent folder")
            except FileNotFoundError:
                pass
            assert list(v.vault.iterdir()) == [], "open_dir() with make=False made a folder"
            fd = zn.open_dir(root, "Course", make=True)
            os.close(fd)
            assert (v.vault / "Course").is_dir()
        finally:
            os.close(root)
    assert tree_state(outside) == before, tree_state(outside)


# MCT-003 AC20 file part — write_atomic() writes through .mactrack-<random>.tmp in the target folder
# and os.replace with the folder descriptor; no temporary file stays after a success or an error;
# a symbolic link or a hard link at the name does not change the file of the other name
def test_bridge_write_atomic():
    from sources import zennotes as zn

    outside = Path(tempfile.mkdtemp(prefix="outside-", dir=TEST_HOME))
    (outside / "target.md").write_bytes(b"outside\n")
    (outside / "linked.md").write_bytes(b"linked\n")
    with vault_env() as v:
        root = zn.open_root(str(v.vault), ("MACTrack",))
        bridge = v.vault / "MACTrack"
        try:
            course = zn.open_dir(root, "Course", make=True)
            folder = bridge / "Course"
            try:
                text = "---\r\ntitle: Café 漢\r\n---\r\nbody\n"
                with record_calls("open") as opens, record_calls("replace") as replaces:
                    assert zn.write_atomic(course, "Note.md", text) is None
                assert (folder / "Note.md").read_bytes() == text.encode("utf-8")
                assert sorted(os.listdir(folder)) == ["Note.md"], os.listdir(folder)
                temp_opens = [(a, k) for a, k in opens.calls if str(a[0]).startswith(".mactrack-")]
                assert len(temp_opens) == 1, opens.calls
                (temp, flags, *_), kw = temp_opens[0]
                assert re.fullmatch(r"\.mactrack-[0-9a-f]{16}\.tmp", temp), temp
                assert kw.get("dir_fd") == course, kw
                need = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
                assert flags & need == need, flags
                assert replaces.calls == [((temp, "Note.md"), {"src_dir_fd": course, "dst_dir_fd": course})], replaces.calls

                # A second write puts a new file at the name.
                old = os.stat(folder / "Note.md")
                zn.write_atomic(course, "Note.md", "new\n")
                assert (folder / "Note.md").read_text() == "new\n"
                assert not os.path.samestat(old, os.stat(folder / "Note.md"))

                # An OSError from os.replace: the old note stays, and no temporary file stays.
                def no_replace(args):
                    raise OSError(5, "fake replace error")
                for name in ("Note.md", "Fresh.md"):
                    with record_calls("replace", fail=no_replace):
                        try:
                            zn.write_atomic(course, name, "lost\n")
                            raise RuntimeError("write_atomic() hid the error")
                        except OSError as e:
                            assert "fake replace error" in str(e), e
                    assert bridge_temps(bridge) == [], bridge_temps(bridge)
                    assert sorted(os.listdir(folder)) == ["Note.md"], os.listdir(folder)
                    assert (folder / "Note.md").read_text() == "new\n"

                # A write that fails half way (a full disk after the first part), and an fsync error.
                real_write = os.write
                seen = []

                def half_write(fd, data):
                    if seen:
                        raise OSError(28, "fake no space")
                    seen.append(fd)
                    return real_write(fd, bytes(data[:len(data) // 2]))
                os.write = half_write
                try:
                    zn.write_atomic(course, "Note.md", "x" * 10000)
                    raise RuntimeError("write_atomic() hid the error")
                except OSError as e:
                    assert "fake no space" in str(e), e
                finally:
                    os.write = real_write
                assert len(seen) == 1, seen
                def no_fsync(args):
                    raise OSError(5, "fake fsync")
                with record_calls("fsync", fail=no_fsync):
                    try:
                        zn.write_atomic(course, "Note.md", "y\n")
                        raise RuntimeError("write_atomic() hid the error")
                    except OSError as e:
                        assert "fake fsync" in str(e), e
                assert bridge_temps(bridge) == [] and sorted(os.listdir(folder)) == ["Note.md"], os.listdir(folder)
                assert (folder / "Note.md").read_text() == "new\n"

                # A symbolic link at the name (to a file, and to an absent file) is not written
                # through, and stays a link.
                outside_before = tree_state(outside)
                (folder / "Link.md").symlink_to(outside / "target.md")
                (folder / "Dangling.md").symlink_to(outside / "absent.md")
                for name in ("Link.md", "Dangling.md"):
                    try:
                        zn.write_atomic(course, name, "through\n")
                        raise RuntimeError(f"write_atomic() wrote {name}")
                    except OSError:
                        pass
                    assert (folder / name).is_symlink(), name
                assert tree_state(outside) == outside_before, tree_state(outside)
                assert not (outside / "absent.md").exists()
                # A folder at the name is not replaced.
                (folder / "Dir.md").mkdir()
                try:
                    zn.write_atomic(course, "Dir.md", "x\n")
                    raise RuntimeError("write_atomic() wrote over a folder")
                except OSError:
                    pass
                assert (folder / "Dir.md").is_dir() and bridge_temps(bridge) == []

                # A hard link: the rename puts a new file at the name, and the other link keeps its
                # bytes and its st_mtime_ns.
                os.link(outside / "linked.md", folder / "Hard.md")
                assert os.stat(folder / "Hard.md").st_nlink == 2
                zn.write_atomic(course, "Hard.md", "mine\n")
                assert (folder / "Hard.md").read_text() == "mine\n" and os.stat(folder / "Hard.md").st_nlink == 1
                assert tree_state(outside) == outside_before, tree_state(outside)

                # A bad name is refused before a file access.
                for name in ("../Escape.md", "a/b.md", "..", ""):
                    with no_fs_access() as fs:
                        try:
                            zn.write_atomic(course, name, "x\n")
                            raise RuntimeError(f"write_atomic() took {name!r}")
                        except ValueError:
                            pass
                    assert fs.calls() == {}, (name, fs.calls())
                assert not (bridge / "Escape.md").exists() and bridge_temps(v.vault) == []
            finally:
                os.close(course)
        finally:
            os.close(root)
    assert sorted(os.listdir(outside)) == ["linked.md", "target.md"], os.listdir(outside)


# MCT-003 AC97 — a folder that a program moves and replaces with a symbolic link after the open
# does not send a write or a mkdir out of the bridge folder
def test_bridge_dir_swap_race():
    from sources import zennotes as zn

    outside = Path(tempfile.mkdtemp(prefix="outside-", dir=TEST_HOME))
    (outside / "Note.md").write_bytes(b"outside note\n")
    before = tree_state(outside)
    assert zn._before_write is None, "the test hook is set at the start"
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            course = zn.open_dir(root, "Course", make=True)
            calls = []

            def swap(dir_fd, name):
                calls.append((dir_fd, name))
                os.rename(bridge / "Course", bridge / "Course-moved")
                (bridge / "Course").symlink_to(outside, target_is_directory=True)
            zn._before_write = swap
            try:
                zn.write_atomic(course, "Note.md", "bridge note\n")
            finally:
                zn._before_write = None
                os.close(course)
            assert calls == [(course, "Note.md")], calls
            assert (bridge / "Course").is_symlink()
            assert (bridge / "Course-moved" / "Note.md").read_text() == "bridge note\n"
            assert tree_state(outside) == before, tree_state(outside)
            # A later open of the swapped name is refused.
            try:
                os.close(zn.open_dir(root, "Course", make=True))
                raise RuntimeError("open_dir() opened the link")
            except OSError:
                pass

            # The bridge folder itself moves and becomes a link after open_root(): a new course
            # folder and its note are made in the moved folder.
            os.rename(bridge, v.vault / "MACTrack-moved")
            bridge.symlink_to(outside, target_is_directory=True)
            course = zn.open_dir(root, "New", make=True)
            try:
                zn.write_atomic(course, "Other.md", "other\n")
            finally:
                os.close(course)
            assert (v.vault / "MACTrack-moved" / "New" / "Other.md").read_text() == "other\n"
        finally:
            os.close(root)
        try:
            os.close(zn.open_root(str(v.vault), ("MACTrack",)))
            raise RuntimeError("open_root() opened the link")
        except OSError:
            pass
    assert tree_state(outside) == before, tree_state(outside)


# MCT-003 AC61 name part — a file that the bridge did not make and a note of another item take a
# name, so the new note gets ` (2)`, then ` (3)`; a name of the same item can be used again
def test_bridge_free_name():
    from sources import zennotes as zn

    with vault_env() as v:
        root = zn.open_root(str(v.vault), ("MACTrack",))
        folder = v.vault / "MACTrack"
        try:
            assert zn.free_name(root, "Lab 1", set()) == "Lab 1.md"
            (folder / "Lab 1.md").write_bytes(b"user file\n")
            assert zn.free_name(root, "Lab 1", set()) == "Lab 1 (2).md"
            (folder / "Lab 1 (2).md").write_bytes(b"---\nmactrack_id: 8\n---\n")
            assert zn.free_name(root, "Lab 1", set()) == "Lab 1 (3).md"
            assert zn.free_name(root, "Lab 1", {"Lab 1 (2).md"}) == "Lab 1 (2).md"
            assert zn.free_name(root, "Lab 1", {"Lab 1.md"}) == "Lab 1.md"
            # A symbolic link (also to an absent file) and a folder take a name too.
            (folder / "Lab 1 (3).md").symlink_to(folder / "absent.md")
            (folder / "Lab 1 (4).md").mkdir()
            name = zn.free_name(root, "Lab 1", ())
            assert name == "Lab 1 (5).md", name
            before = tree_state(folder)
            zn.write_atomic(root, name, "new note\n")
            after = tree_state(folder)
            assert after.pop(name) is not None and after == before, after
            # Another name is free, and a name differs from a longer name with the same start.
            assert zn.free_name(root, "Lab 10", ()) == "Lab 10.md"
            # Above MAX_COPIES, free_name() gives FileExistsError.
            for n in ("x.md", "x (2).md", "x (3).md"):
                (folder / n).write_text("taken\n")
            real, zn.MAX_COPIES = zn.MAX_COPIES, 3
            try:
                zn.free_name(root, "x", ())
                raise RuntimeError("free_name() gave a taken name")
            except FileExistsError:
                pass
            finally:
                zn.MAX_COPIES = real
            assert zn.free_name(root, "x", ()) == "x (4).md"
        finally:
            os.close(root)


class count_lstat:
    """Wrap sources.zennotes._lstat, and record (the real path of the folder, the name) of each call."""

    def __init__(self, zn):
        self.zn, self.calls = zn, []

    def __enter__(self):
        real = self.zn._lstat

        def wrapper(dir_fd, name):
            folder = os.readlink(f"/dev/fd/{dir_fd}") if sys.platform.startswith("linux") else None
            self.calls.append((folder, name))
            return real(dir_fd, name)
        self.attr = replace_attr(self.zn, "_lstat", wrapper)
        self.attr.__enter__()
        return self

    def __exit__(self, *exc):
        self.attr.__exit__(*exc)

    def names(self):
        return sorted(name for _, name in self.calls)


def make_files(folder, rel_paths, text="note\n"):
    """Make each file of rel_paths (with its folders) below folder."""
    for rel in rel_paths:
        p = folder / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def log_lines(log, part):
    """Give the captured log lines that contain the text part."""
    return [r.getMessage() for r in log.records if part in r.getMessage()]


# MCT-003 AC52 scan part — scan() does exactly one _lstat() call for each entry below the bridge
# folder, makes no other stat call, opens only folders, and reads no file
def test_bridge_scan_stats():
    from sources import zennotes as zn

    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        make_files(bridge, ("Top.md", "notes.txt", "Course A/Lab 1.md", "Course A/Sub/Deep.md",
                            "Course B/Quiz.md"))
        (bridge / "Empty").mkdir()
        entries = sorted(os.path.relpath(os.path.join(d, n), bridge)
                         for d, ds, fs in os.walk(bridge) for n in ds + fs)
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            with count_lstat(zn) as counted, record_calls("stat") as stats, \
                    record_calls("open") as opens, record_calls("read") as reads:
                result = zn.scan(root)
        finally:
            os.close(root)
        assert len(counted.calls) == len(entries) == 9, (counted.calls, entries)
        assert counted.names() == sorted(Path(e).name for e in entries), counted.names()
        assert len(stats.calls) == len(counted.calls), "a stat call outside _lstat()"
        assert all(kw.get("follow_symlinks") is False for _, kw in stats.calls), stats.calls
        assert all(args[1] & os.O_DIRECTORY for args, _ in opens.calls), "scan() opened a file"
        assert len(opens.calls) == 4, opens.calls  # Course A, Course A/Sub, Course B, Empty
        assert reads.calls == [], "scan() read a file"
        assert result.error is False and result.skipped == [], result
        got = ["/".join(f.path) for f in result.files]
        assert got == ["Course A/Lab 1.md", "Course A/Sub/Deep.md", "Course B/Quiz.md",
                       "Top.md", "notes.txt"], got
        for f in result.files:
            st = os.lstat(bridge.joinpath(*f.path))
            assert (f.st.st_ino, f.st.st_mtime_ns, f.st.st_size) == (st.st_ino, st.st_mtime_ns, st.st_size)
            assert f.name == f.path[-1]
        # On Linux, /dev/fd shows that each call used the folder of the entry.
        if sys.platform.startswith("linux"):
            for folder, name in counted.calls:
                assert os.path.exists(os.path.join(folder, name)), (folder, name)


# MCT-003 AC63 scan part — scan() skips each symbolic link (to a file or a folder, inside or
# outside the bridge folder) with one log line, and visits no entry below a linked folder
def test_bridge_scan_skips_links():
    from sources import zennotes as zn

    outside = Path(tempfile.mkdtemp(prefix="outside-", dir=TEST_HOME))
    make_files(outside, ("secret.md", "Inner/hidden.md"))
    before = tree_state(outside)
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        make_files(bridge, ("Course/Lab.md",))
        (bridge / "file-link.md").symlink_to(outside / "secret.md")
        (bridge / "Course" / "dir-link").symlink_to(outside, target_is_directory=True)
        (bridge / "inside-link").symlink_to(bridge / "Course", target_is_directory=True)
        (bridge / "Course" / "note-link.md").symlink_to(bridge / "Course" / "Lab.md")
        (bridge / "dead-link.md").symlink_to(bridge / "absent.md")
        links = ["Course/dir-link", "Course/note-link.md", "dead-link.md", "file-link.md", "inside-link"]
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            with capture_log() as log, count_lstat(zn) as counted, record_calls("read") as reads:
                result = zn.scan(root)
            # read_note() does not read through a link at the name either (O_NOFOLLOW).
            with capture_log() as log2, record_calls("read") as reads2:
                assert zn.read_note(root, "file-link.md") is None
        finally:
            os.close(root)
        assert result.error is False
        assert ["/".join(f.path) for f in result.files] == ["Course/Lab.md"], result.files
        assert sorted("/".join(p) for p in result.skipped) == links, result.skipped
        for link in links:
            assert len(log_lines(log, link)) == 1, (link, log.text())
            assert "symbolic link" in log_lines(log, link)[0], log.text()
        assert len(log.records) == len(links), log.text()
        assert not {"secret.md", "Inner", "hidden.md"} & set(counted.names()), counted.names()
        assert reads.calls == [] and reads2.calls == [], (reads.calls, reads2.calls)
        assert len(log_lines(log2, "file-link.md")) == 1, log2.text()
        assert "secret" not in log2.text().replace("file-link", "")
    assert tree_state(outside) == before, tree_state(outside)


# MCT-003 AC98 — read_note() skips a note with a second (hard) link before it reads a byte, and
# writes one log line with the relative path; a note with one link is read
def test_bridge_hard_link_skipped():
    from sources import zennotes as zn

    outside = Path(tempfile.mkdtemp(prefix="outside-", dir=TEST_HOME))
    (outside / "target.md").write_bytes(b"---\nmactrack_id: fake-1\n---\noutside\n")
    before = tree_state(outside)
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        make_files(bridge, ("Course/Own.md", "Course/Twin.md"))
        os.link(outside / "target.md", bridge / "Course" / "Linked.md")
        os.link(bridge / "Course" / "Twin.md", bridge / "Course" / "Twin copy.md")
        vault_before = tree_state(v.vault)
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            result = zn.scan(root)
            course = zn.open_dir(root, "Course")
            try:
                for name in ("Linked.md", "Twin.md", "Twin copy.md"):
                    with capture_log() as log, record_calls("read") as reads:
                        assert zn.read_note(course, name, ("Course", name)) is None, name
                    assert reads.calls == [], (name, reads.calls)
                    assert len(log.records) == 1, (name, log.text())
                    assert f"Course/{name}" in log.text(), log.text()
                    assert "outside" not in log.text() and "fake-1" not in log.text()
                with capture_log() as log:
                    note = zn.read_note(course, "Own.md", ("Course", "Own.md"))
                assert note is not None and note.text == "note\n", note
                assert note.st.st_nlink == 1 and log.records == [], log.text()
            finally:
                os.close(course)
        finally:
            os.close(root)
        # The scan gives the hard-linked files as files; read_note() decides.
        assert "Course/Linked.md" in ["/".join(f.path) for f in result.files]
        assert tree_state(v.vault) == vault_before
    assert tree_state(outside) == before, tree_state(outside)


# MCT-003 AC99 — read_note() skips a note larger than 262144 bytes with no os.read call and one log
# line; a note of exactly 262144 bytes is read, with no more than 262144 bytes in total
def test_bridge_large_note():
    from sources import zennotes as zn

    assert zn.MAX_NOTE_BYTES == 262144
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        bridge.mkdir()
        (bridge / "Big.md").write_bytes(b"x" * 262145)
        (bridge / "Max.md").write_bytes(b"y" * 262144)
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            with capture_log() as log, record_calls("read") as reads:
                assert zn.read_note(root, "Big.md") is None
            assert reads.calls == [], reads.calls
            assert len(log.records) == 1 and "Big.md" in log.text(), log.text()
            with capture_log() as log, record_calls("read") as reads:
                note = zn.read_note(root, "Max.md")
            assert note is not None and note.text == "y" * 262144
            assert log.records == [], log.text()
            assert sum(args[1] for args, _ in reads.calls) <= 262144, reads.calls
        finally:
            os.close(root)
        assert (bridge / "Big.md").read_bytes() == b"x" * 262145


# MCT-003 AC100 — scan() visits a note at folder level 4 (a course folder is level 1); a folder at
# level 5 gives one log line, and no entry below it is visited
def test_bridge_depth_limit():
    from sources import zennotes as zn

    assert zn.MAX_DEPTH == 4
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        make_files(bridge, ("L1/L2/L3/L4/Level4.md", "L1/L2/L3/L4/L5/Level5.md",
                            "L1/L2/L3/L4/Other5/L6/Level6.md", "L1/Level1.md"))
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            with capture_log() as log, count_lstat(zn) as counted:
                result = zn.scan(root)
            folder = zn.open_dir(root, "L1")
            try:
                for name in ("L2", "L3", "L4"):
                    child = zn.open_dir(folder, name)
                    os.close(folder)
                    folder = child
                note = zn.read_note(folder, "Level4.md")
            finally:
                os.close(folder)
        finally:
            os.close(root)
        assert result.error is False
        assert ["/".join(f.path) for f in result.files] == ["L1/L2/L3/L4/Level4.md", "L1/Level1.md"]
        assert sorted("/".join(p) for p in result.skipped) == ["L1/L2/L3/L4/L5", "L1/L2/L3/L4/Other5"]
        assert len(log.records) == 2, log.text()
        assert len(log_lines(log, "L1/L2/L3/L4/L5")) == 1 and len(log_lines(log, "Other5")) == 1
        assert not {"Level5.md", "L6", "Level6.md"} & set(counted.names()), counted.names()
        assert note is not None and note.text == "note\n"


# MCT-003 AC101 scan part — more than 5000 files and folders stop the scan with the error flag, one
# log line, no stat of a note and no read; 5000 entries give no error
def test_bridge_entry_limit():
    from sources import zennotes as zn

    assert zn.MAX_ENTRIES == 5000
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        bridge.mkdir()
        for n in range(5000):
            (bridge / f"n{n:04d}.md").write_bytes(b"")
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            with capture_log() as log:
                result = zn.scan(root)
            assert result.error is False and len(result.files) == 5000, (result.error, len(result.files))
            assert log.records == [], log.text()
            (bridge / "n5000.md").write_bytes(b"")
            with capture_log() as log, count_lstat(zn) as counted, record_calls("read") as reads:
                result = zn.scan(root)
            assert result.error is True and result.files == [] and result.skipped == [], result.error
            assert counted.calls == [] and reads.calls == [], (len(counted.calls), reads.calls)
            assert len(log.records) == 1 and "5000" in log.text(), log.text()
            # Folders count too: 4998 files, one folder and one file in it give 5000 entries,
            # then one more file in the folder gives 5001.
            for n in (4998, 4999, 5000):
                os.unlink(bridge / f"n{n:04d}.md")
            make_files(bridge, ("Course/a.md",))
            assert zn.scan(root).error is False
            make_files(bridge, ("Course/b.md",))
            with capture_log() as log:
                assert zn.scan(root).error is True
            assert len(log.records) == 1, log.text()
        finally:
            os.close(root)


# MCT-003 AC103 — read_note() reads a note again when its size or st_mtime_ns changes during the
# read, and skips it with one log line after 3 reads that all changed
def test_bridge_reread_on_change():
    from sources import zennotes as zn

    assert zn.MAX_READS == 3 and zn._after_read is None
    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        bridge.mkdir()
        note = bridge / "Note.md"
        root = zn.open_root(str(v.vault), ("MACTrack",))
        calls = []

        def run(change):
            def hook(dir_fd, name):
                calls.append(name)
                change(len(calls))
            zn._after_read = hook
            try:
                with capture_log() as log:
                    return zn.read_note(root, "Note.md", ("Note.md",)), log
            finally:
                zn._after_read = None

        try:
            # No change: one read.
            note.write_text("---\ndue: 2026-12-01\n---\n")
            got, log = run(lambda n: None)
            assert calls == ["Note.md"] and got.text == "---\ndue: 2026-12-01\n---\n" and log.records == []

            # A change of the size one time (an in-place write): two reads, the second text.
            calls.clear()
            note.write_text("---\ndue: 2026-12")

            def finish(n):
                if n == 1:
                    with open(note, "a") as f:
                        f.write("-01\n---\n")
            got, log = run(finish)
            assert len(calls) == 2, calls
            assert got.text == "---\ndue: 2026-12-01\n---\n" and log.records == [], (got, log.text())

            # A change of st_mtime_ns only, one time: two reads.
            calls.clear()
            st = note.stat()
            got, log = run(lambda n: n == 1 and os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9)))
            assert len(calls) == 2 and got is not None and log.records == [], (calls, log.text())

            # A change at each read: 3 reads, then a skip with one log line.
            calls.clear()
            got, log = run(lambda n: note.write_text("x" * n))
            assert got is None and len(calls) == 3, (got, calls)
            assert len(log.records) == 1 and "Note.md" in log.text(), log.text()
            assert "x" not in log.text().replace("Note.md", "").replace("changed", ""), log.text()
        finally:
            zn._after_read = None
            os.close(root)


# MCT-003 AC98, AC99 read part — read_note() skips an entry that is not a regular file (a FIFO, a
# folder) and a note that is not UTF-8, with one log line each; scan() skips a FIFO
def test_bridge_read_note_skips():
    from sources import zennotes as zn

    with vault_env() as v:
        bridge = v.vault / "MACTrack"
        make_files(bridge, ("Folder/a.md",))
        os.mkfifo(bridge / "pipe.md")
        (bridge / "latin.md").write_bytes(b"caf\xe9\n")
        root = zn.open_root(str(v.vault), ("MACTrack",))
        try:
            with capture_log() as log:
                result = zn.scan(root)
            assert ["/".join(p) for p in result.skipped] == ["pipe.md"], result.skipped
            assert len(log_lines(log, "pipe.md")) == 1, log.text()
            for name in ("pipe.md", "Folder", "latin.md", "absent.md"):
                with capture_log() as log:
                    assert zn.read_note(root, name) is None, name
                assert len(log.records) == 1 and name in log.text(), (name, log.text())
            for name in ("..", "a/b"):
                with capture_log() as log:
                    assert zn.read_note(root, name) is None, name
                assert len(log.records) == 1, log.text()
        finally:
            os.close(root)
        assert (bridge / "latin.md").read_bytes() == b"caf\xe9\n"



# ---- Plan MCT-003 Step 7: note shapes: task, event and course notes --------------------------------
# The tests write each shape with frontmatter.update() and read it back with the bridge reader and
# with zn_fields(). zn_outside_lines() is a small copy of the zn fence rules of the body scanners
# (taskFenceRe in internal/vault/tasks.go and events.go, and StripCodeContent in parse.go).

ZN_TASK_FENCE = re.compile(r"[\t\n\f\r ]*(```|~~~)")
ZN_FENCE_LINE = re.compile(r"[ \t]*(`{3,}|~{3,})(.*)")


def bridge_item(**kw):
    """One item of course_view() with the keys of merged_items()."""
    item = {"id": 7, "ids": [7], "course": "MATH 1ZA3", "source": "avenue", "source_id": "a:7",
            "title": "Quiz 1", "kind": "quiz", "due": None, "weight": None, "done": 0, "mark": None,
            "out_of": None, "url": None, "progress": None, "closed": None, "missing": 0,
            "overridden": {}}
    item.update(kw)
    return item


def bridge_note(item, marker="tag", text=None):
    """The note text that the keys of item_keys() give for item."""
    from sources import frontmatter as fm
    from sources import zennotes as zn

    set_, remove = zn.item_keys(item, marker, text)
    return fm.update(text or "", set=set_, remove=remove)


def zn_outside_lines(body):
    """The body lines that zn reads outside fenced code, for the two zn fence rules."""
    task_rule, strip_rule = [], []
    marker = None
    for line in body.split("\n"):
        m = ZN_TASK_FENCE.match(line)
        if m:
            if marker is None:
                marker = m.group(1)
            elif m.group(1) == marker:
                marker = None
            continue
        if marker is None:
            task_rule.append(line)
    fence = None
    for line in body.split("\n"):
        m = ZN_FENCE_LINE.fullmatch(line)
        if m:
            char, rest = m.group(1)[0], m.group(2)
            if fence is None and (char == "~" or "`" not in rest):
                fence = (char, len(m.group(1)))
                continue
            if fence is not None and char == fence[0] and len(m.group(1)) >= fence[1] and rest.strip() == "":
                fence = None
                continue
        if fence is None:
            strip_rule.append(line)
    return task_rule, strip_rule


# MCT-003 AC1, AC9, AC56, AC59 — the task kinds, and an exam with no due, give a task note
def test_bridge_task_shape():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    kinds = ("quiz", "lab", "assignment", "homework", "other", "practice", "exam", "midterm", "test")
    with local_zone("EST5"):
        for kind in kinds:
            item = bridge_item(kind=kind, title=f"{kind} 1")
            assert not zn.is_event(item), kind
            note = bridge_note(item)
            fields = fm.read(note)[0]
            assert fields == zn_fields(note), (kind, note)
            assert fields == {"tags": ["task"], "status": ["open"], "mactrack_id": ["7"],
                              "title": [f"{kind} 1"], "course": ["MATH 1ZA3"], "kind": [kind]}, note
            assert fm.has_task_tag(fields) and not fm.has_page_type(note, "event"), note
        # AC9: a done item and an item with a mark give `status: done`.
        for kw in ({"done": 1}, {"done": True}, {"mark": 0, "out_of": 10}, {"mark": 8.5, "done": 0}):
            fields = fm.read(bridge_note(bridge_item(**kw)))[0]
            assert fields["status"] == ["done"], (kw, fields)
        # A task note with a due has `due` and no `when`.
        note = bridge_note(bridge_item(kind="lab", due="2026-12-01T23:59:00-05:00"))
        fields = fm.read(note)[0]
        assert fields["due"] == ["2026-12-01T23:59"] and "when" not in fields, note
        # An exam with a due that is not a date is a task note with no due.
        item = bridge_item(kind="exam", due="soon")
        assert not zn.is_event(item)
        assert "due" not in fm.read(bridge_note(item))[0]
    # AC58: an event note that becomes a task gets the marker, `status` and `due`, and loses `when`
    # and `page-type: event`. The user keys and the body stay.
    event = "---\npage-type: event\nwhen: 2026-12-01\nmactrack_id: 7\npriority: high\n---\nmy text\n"
    note = bridge_note(bridge_item(kind="lab", due="2026-12-02"), text=event)
    fields = fm.read(note)[0]
    assert fm.has_task_tag(fields) and not fm.has_page_type(note, "event"), note
    assert "when" not in fields and "page-type" not in fields and fields["due"] == ["2026-12-02"], note
    assert fields["priority"] == ["high"] and note.endswith("---\nmy text\n"), note
    note = bridge_note(bridge_item(kind="lab"), "page-type", text=event)
    assert fm.has_page_type(note, "task") and not fm.has_task_tag(fm.read(note)[0]), note
    # A note that already has a task marker keeps it, and its other tags stay (AC72).
    for text in ("---\ntags: [x, task]\n---\n", "---\ntags: [x, '#Task']\n---\n"):
        assert "tags" not in zn.item_keys(bridge_item(), "page-type", text)[0], text
    keys = zn.item_keys(bridge_item(), "tag", "---\ntags: [x, y]\n---\n")[0]
    assert keys["tags"] == ["x", "y", "task"], keys
    assert "page-type" not in zn.item_keys(bridge_item(), "tag", "---\npage-type: task\n---\n")[0]


# MCT-003 AC2 — an exam, a midterm or a test with a due gives an event note
def test_bridge_event_shape():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    with local_zone("EST5"):
        for kind, due, when in (("exam", "2026-12-01T23:59:00-05:00", "2026-12-01T23:59"),
                                ("midterm", "2026-12-01", "2026-12-01"),
                                ("test", "2026-12-02T03:00:00+00:00", "2026-12-01T22:00")):
            item = bridge_item(kind=kind, due=due, title="Final", done=1, mark=40, out_of=50)
            assert zn.is_event(item), kind
            for marker in ("tag", "page-type"):
                note = bridge_note(item, marker)
                fields = fm.read(note)[0]
                assert fields == zn_fields(note), note
                assert fm.has_page_type(note, "event") and fields["when"] == [when], note
                assert not fm.has_task_tag(fields) and not fm.has_page_type(note, "task"), note
                assert "status" not in fields and "due" not in fields and "tags" not in fields, note
                assert {k: fields[k] for k in ("mactrack_id", "title", "course", "kind")} == {
                    "mactrack_id": ["7"], "title": ["Final"], "course": ["MATH 1ZA3"], "kind": [kind]}, note
                assert (fields["mark"], fields["out_of"]) == (["40"], ["50"]), note
        # AC57: a task note that becomes an event loses `status`, `due` and the task tag, and its
        # other tags, the user keys and the body stay.
        task = "---\ntags: [task, exam-prep]\nstatus: open\ndue: 2026-12-01\nmactrack_id: 7\nprio: 1\n---\nbody [[x]]\n"
        note = bridge_note(bridge_item(kind="exam", due="2026-12-03"), text=task)
        fields = fm.read(note)[0]
        assert fm.has_page_type(note, "event") and fields["when"] == ["2026-12-03"], note
        assert fields["tags"] == ["exam-prep"] and "status" not in fields and "due" not in fields, note
        assert fields["prio"] == ["1"] and note.endswith("---\nbody [[x]]\n"), note
        note = bridge_note(bridge_item(kind="exam", due="2026-12-03"), text="---\ntags: [task]\n---\n")
        assert "tags" not in fm.read(note)[0], note


# MCT-003 AC3 shape part — the zn setting gives the marker of a new task note
def test_bridge_marker_shape():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    note = bridge_note(bridge_item(), "page-type")
    fields = fm.read(note)[0]
    assert fm.has_page_type(note, "task") and fields["page-type"] == ["task"], note
    assert not fm.has_task_tag(fields) and "tags" not in fields, note
    assert zn_fields(note)["page-type"] == ["task"]
    for marker in ("tag", "TAG", "", None):
        note = bridge_note(bridge_item(), marker)
        fields = fm.read(note)[0]
        assert fields["tags"] == ["task"] and "page-type" not in fields, (marker, note)
        assert note.startswith("---\ntags: [task]\n"), note
    # The setting from the zn config.toml, through zn_marker().
    for setting, want in (("page-type", "page-type"), ("tag", "tag"), (None, "tag")):
        with vault_env(marker=setting):
            note = bridge_note(bridge_item(), zn.zn_marker())
            assert fm.has_page_type(note, "task") == (want == "page-type"), (setting, note)
            assert fm.has_task_tag(fm.read(note)[0]) == (want == "tag"), (setting, note)


# MCT-003 AC4, AC5 — a due in the local zone of the machine, and a date with no time
def test_bridge_local_due():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    with local_zone("EST5"):
        assert zn.local_due("2026-12-01T23:59:00-05:00") == "2026-12-01T23:59"
        assert zn.local_due("2026-12-02T04:59:30+00:00") == "2026-12-01T23:59"
        assert zn.local_due("2026-12-02T04:59:00Z") == "2026-12-01T23:59"
        # A due with no zone is local time already (parse_due() of server.py).
        assert zn.local_due("2026-12-01T23:59:00") == "2026-12-01T23:59"
        assert zn.local_due("2026-12-01") == "2026-12-01"
        assert zn.local_due(" 2026-12-01 ") == "2026-12-01"
        for bad in (None, "", "soon", "2026-13-01", "2026-02-30", "2026-12-01T25:00", 20261201):
            assert zn.local_due(bad) is None, bad
        task = fm.read(bridge_note(bridge_item(due="2026-12-01T23:59:00-05:00")))[0]
        event = fm.read(bridge_note(bridge_item(kind="exam", due="2026-12-01T23:59:00-05:00")))[0]
        assert task["due"] == ["2026-12-01T23:59"] and event["when"] == ["2026-12-01T23:59"]
        task = fm.read(bridge_note(bridge_item(due="2026-12-01")))[0]
        event = fm.read(bridge_note(bridge_item(kind="test", due="2026-12-01")))[0]
        assert task["due"] == ["2026-12-01"] and event["when"] == ["2026-12-01"]
    with local_zone("UTC0"):
        assert zn.local_due("2026-12-01T23:59:00-05:00") == "2026-12-02T04:59"
        assert zn.local_due("2026-12-01") == "2026-12-01"


# MCT-003 AC6 — weight, mark and out_of are numbers in the note
def test_bridge_numbers():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    note = bridge_note(bridge_item(weight=12.5, mark=18.0, out_of=20.0))
    fields = fm.read(note)[0]
    assert (fields["weight"], fields["mark"], fields["out_of"]) == (["12.5"], ["18"], ["20"]), note
    assert "weight: 12.5\n" in note and "mark: 18\n" in note and "out_of: 20\n" in note, note
    assert fields == zn_fields(note)
    note = bridge_note(bridge_item(weight=2 / 3, mark=0, out_of=7))
    fields = fm.read(note)[0]
    assert float(fields["weight"][0]) == 2 / 3 and fields["mark"] == ["0"], note
    # No value, or a value that is not a finite number, gives no key.
    for value in (None, float("nan"), float("inf"), True, "12"):
        set_, remove = zn.item_keys(bridge_item(weight=value, mark=value, out_of=value), "tag")
        assert not set(zn.NUMBER_KEYS) & set(set_) and set(zn.NUMBER_KEYS) <= set(remove), value
    # The note of an item whose weight goes away loses the key.
    note = bridge_note(bridge_item(), text="---\nweight: 10\nmark: 3\n---\n")
    assert "weight" not in fm.read(note)[0] and "mark" not in fm.read(note)[0], note


# MCT-003 AC7, AC109 — only an https URL of a known host with no secret word gets a `url` key
def test_bridge_url_filter():
    from sources import HOSTS
    from sources import frontmatter as fm
    from sources import zennotes as zn

    for host in HOSTS:
        url = f"https://{host}/d2l/home/6606?ou=6606#top"
        if host.startswith("."):
            assert not zn.url_ok(url), url  # plan ambiguity A8: an exact host name only
            continue
        assert zn.url_ok(url), url
        fields = fm.read(bridge_note(bridge_item(url=url)))[0]
        assert fields["url"] == [url], (url, fields)
    good = "https://avenue.mcmaster.ca/d2l/le/content/6606/viewContent/1/View?ou=6606"
    assert zn.url_ok(good) and zn.url_ok("https://Avenue.McMaster.ca/x")
    refused = [
        "http://avenue.mcmaster.ca/d2l/home/6606", "https://example.com/x",
        "https://avenue.mcmaster.ca.example.com/x", "https://user@avenue.mcmaster.ca/x",
        "https://user:pw@avenue.mcmaster.ca/x", "https://avenue.mcmaster.ca:99999/x",
        "javascript:alert(1)", "", None, 7, "avenue.mcmaster.ca/x", "//avenue.mcmaster.ca/x",
        "https://avenue.mcmaster.ca/a b", "https://avenue.mcmaster.ca/a\tb", "https://avenue.mcmaster.ca/x\n",
        "https://avenue.mcmaster.ca/[[x]]", "https://[::1/x",
        # AC109: a secret word in the query or the fragment, in each letter case.
        "https://avenue.mcmaster.ca/x?code=fake-c", "https://avenue.mcmaster.ca/x?access_token=fake-t",
        "https://avenue.mcmaster.ca/x#session=fake-s", "https://avenue.mcmaster.ca/x?Ticket=fake-x",
        "https://login.microsoftonline.com/x?SAMLRequest=fake-r", "https://app.crowdmark.com/x#a=1&CODE=fake-c",
    ]
    for url in refused:
        assert not zn.url_ok(url), url
        set_, remove = zn.item_keys(bridge_item(url=url), "tag")
        assert "url" not in set_ and "url" in remove, url
        note = bridge_note(bridge_item(url=url), text="---\nurl: https://avenue.mcmaster.ca/old\n---\n")
        assert "url" not in fm.read(note)[0], (url, note)
    # A secret word in the path is not in the query or the fragment.
    assert zn.url_ok("https://avenue.mcmaster.ca/code/token?ou=6606")


# MCT-003 AC8, AC53, AC80 key part — the course note keys, with `events: false`
def test_bridge_course_shape():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    course = {"grade": 87.25, "graded_pct": 40.0, "approximate": True, "info": [{"name": "Room", "value": "T13"}]}
    set_, remove = zn.course_keys("MATH 1ZA3", course)
    note = fm.update("", set=set_, remove=remove)
    fields = fm.read(note)[0]
    assert fields == zn_fields(note) == {"mactrack_course": ["MATH 1ZA3"], "grade": ["87.25"],
                                         "graded_pct": ["40"], "approximate": ["true"],
                                         "events": ["false"]}, note
    assert "events: false\n" in note, note
    # A course note is no task and no event note.
    assert not fm.has_task_tag(fields) and not fm.has_page_type(note, "task"), note
    assert not fm.has_page_type(note, "event") and "page-type" not in fields, note
    # No grade gives no grade key, and the other keys stay.
    set_, remove = zn.course_keys("CS 1MD3", {"grade": None, "graded_pct": 0, "approximate": False, "info": []})
    note = fm.update("---\ngrade: 90\nevents: true\n---\nmy notes\n", set=set_, remove=remove)
    fields = fm.read(note)[0]
    assert "grade" not in fields and fields["graded_pct"] == ["0"] and fields["approximate"] == ["false"], note
    assert fields["events"] == ["false"] and fields["mactrack_course"] == ["CS 1MD3"], note
    assert note.endswith("---\nmy notes\n"), note
    # A user who removes `events` gets it again; a course code goes through clean().
    set_, _ = zn.course_keys("A\x1b[[B", course)
    assert set_["mactrack_course"] == "A[ [B" and set_["events"] is False, set_


# MCT-003 AC54, AC78, AC79, AC81 block part, AC82 info part — the info block is one fenced code block
# between the MACTrack markers, and zn finds no task, event, tag or link in it
def test_bridge_info_block():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    info = [{"name": "Lab room", "value": "T13 107"}, {"name": "Seat", "value": ""},
            {"name": "Score", "value": 12.5}, "- [ ] x due:2026-12-01", "- x when:2026-12-01",
            "x when:2026-12-01", "@repeat:weekly", "#tag", "[[Note]]", "```", "  ````js", "\t```",
            "~~~", zn.INFO_END, " " + zn.INFO_START, "a\tb\x1b[31mc\x7f\x85d e\vf\fg", "two\nlines\r\nx"]
    lines = zn.info_lines(info)
    assert lines == ["Lab room: T13 107", "Seat", "Score: 12.5", "- [ ] x due:2026-12-01",
                     "- x when:2026-12-01", "x when:2026-12-01", "@repeat:weekly", "#tag", "[[Note]]",
                     "\\```", "\\  ````js", "\\ ```", "~~~", "\\" + zn.INFO_END,
                     "\\ " + zn.INFO_START, "a b[31mcd efg", "two", "lines", "x"], lines
    for line in lines:
        assert control_chars(line) == [], repr(line)
    # A new block: the markers, a fence, the lines, a fence and the end marker (AC78).
    block = [zn.INFO_START, "```"] + lines + ["```", zn.INFO_END]
    body = zn.info_block("", info)
    assert body == "\n".join(block) + "\n", body
    # Only the first line and the last line start with three backticks (AC79).
    inner = body.split("\n")[1:-2]
    assert [i for i, x in enumerate(inner) if x.lstrip(" \t").startswith("```")] == [0, len(inner) - 1], inner
    # The full course note: zn finds no task line, no event line, no tag and no link outside the
    # fence, and the frontmatter has `events: false` (AC81).
    set_, remove = zn.course_keys("MATH 1ZA3", {"grade": 80, "graded_pct": 50, "approximate": False})
    user = "# My notes\n\nSee the lab.\n"
    note = fm.update(user, set=set_, remove=remove)
    head = note[:len(note) - len(user)]
    note = head + zn.info_block(user, info)
    assert zn_fields(note)["events"] == ["false"] and set(zn_fields(note)) == set(set_), note
    body = fm.split(note)[1]
    for outside in zn_outside_lines(body):
        assert outside == ["# My notes", "", "See the lab.", "", zn.INFO_START, zn.INFO_END, ""], outside
    assert zn_wikilinks(fm.split(note)[1].replace("[[Note]]", "")) == []
    # User text before and after the block stays byte for byte when the block changes (AC54).
    before, after = "intro\r\nwith CRLF\r\n\r\n", "\r\nafter [[Link]] #tag\r\nend"
    text = before + zn.info_block("", ["old"]).replace("\n", "\r\n") + after
    new = zn.info_block(text, ["new", "```"])
    assert new == before + "\r\n".join([zn.INFO_START, "```", "new", "\\```", "```", zn.INFO_END]) + "\r\n" + after, new
    assert zn.info_block(new, ["new", "```"]) == new
    # An end marker at the end of the text with no line end keeps no line end.
    text = "a\n" + zn.INFO_START + "\n```\nold\n```\n  " + zn.INFO_END
    assert zn.info_block(text, ["n"]) == "a\n" + zn.INFO_START + "\n```\nn\n```\n" + zn.INFO_END, zn.info_block(text, ["n"])
    # A body with no marker gets the block at the end, after an empty line. No info and no
    # marker give the body unchanged; no info with markers gives an empty fence.
    assert zn.info_block("user", ["x"]) == "user\n\n" + "\n".join([zn.INFO_START, "```", "x", "```", zn.INFO_END]) + "\n"
    assert zn.info_block("user\n", []) == "user\n" and zn.info_block("", None) == ""
    assert zn.info_block(zn.info_block("u\n", ["x"]), []) == "u\n\n" + "\n".join([zn.INFO_START, "```", "```", zn.INFO_END]) + "\n"
    # The info lines from site text cannot make a second marker: the next run finds one pair.
    once = zn.info_block("u\n", [zn.INFO_END, zn.INFO_START])
    assert zn.info_block(once, ["y"]) == zn.info_block("u\n", ["y"])
    # Markers that are not one pair give ValueError, and the bridge changes no user text.
    for bad in (zn.INFO_START + "\n", zn.INFO_END + "\n", zn.INFO_END + "\n" + zn.INFO_START + "\n",
                zn.INFO_START + "\n" + zn.INFO_START + "\n" + zn.INFO_END + "\n",
                zn.INFO_START + "\n" + zn.INFO_END + "\n" + zn.INFO_END + "\n"):
        try:
            zn.info_block("u\n" + bad, ["x"])
        except ValueError as e:
            assert str(e) == zn.BAD_INFO_MARKERS
        else:
            raise AssertionError(f"not refused: {bad!r}")


# MCT-003 AC106, plan decision 3 — save_snapshot() writes zennotes.json with `version` 1 and mode
# 0600 through a temporary file and a rename in the state directory (mode 0700); load_snapshot() gives
# the same data with the state `ok`; a failed write keeps the old file and leaves no temporary file
def test_snapshot_round_trip():
    from sources import store
    from sources import zennotes as zn

    state = Path(tempfile.mkdtemp(prefix="snapshot-", dir=TEST_HOME))
    with env(XDG_STATE_HOME=str(state)), umask(0):
        path = store.bridge_path()
        assert mode_of(os.path.dirname(path)) == 0o700, oct(mode_of(os.path.dirname(path)))
        data = {"items": {"fake-1": {"path": "MATH 1ZA3/Quiz é.md", "ids": ["fake-1", "fake-2"], "type": "task",
                                     "title": "Quiz é", "keys": {"due": {"mt": ["2026-12-01", "2026-12-02"],
                                                                         "note": "2026-12-02"}}}},
                "courses": {"MATH 1ZA3": "MATH 1ZA3/MATH 1ZA3.md"}, "adopted": {}, "version": 7}
        with record_calls("open") as opens, record_calls("replace") as replaces:
            zn.save_snapshot(path, data)
        assert data["version"] == 7, data  # the data of the caller does not change
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        assert doc["version"] == 1 and type(doc["version"]) is int, doc
        assert mode_of(path) == 0o600, oct(mode_of(path))
        assert os.listdir(os.path.dirname(path)) == ["zennotes.json"], os.listdir(os.path.dirname(path))
        assert not any(Path(a[0]) == Path(path) for a, _ in opens.calls), "zennotes.json was opened directly"
        assert len(replaces.calls) == 1 and replaces.calls[0][0][1] == path, replaces.calls
        assert Path(replaces.calls[0][0][0]).parent == Path(path).parent, replaces.calls
        with capture_log() as log:
            got, st = zn.load_snapshot(path)
        assert st == "ok" and log.records == [], (st, log.text())
        assert got == dict(data, version=1), got
        # An empty data gives the empty lists of the snapshot form.
        zn.save_snapshot(path, {})
        assert zn.load_snapshot(path) == ({"version": 1, "items": {}, "courses": {}, "adopted": {}}, "ok")
        # An old file with mode 0644 has mode 0600 after a write.
        os.chmod(path, 0o644)
        zn.save_snapshot(path, data)
        assert mode_of(path) == 0o600, oct(mode_of(path))
        # A write that fails after the temporary file exists keeps the old file and leaves no
        # temporary file. The error goes to the caller.
        old = Path(path).read_bytes()

        def fail(args):
            raise OSError(28, "fake-no space left")

        for name in ("fsync", "replace"):
            with record_calls(name, fail=fail):
                try:
                    zn.save_snapshot(path, {"items": {"fake-9": {}}})
                except OSError:
                    pass
                else:
                    raise AssertionError(f"no error from {name}")
            assert Path(path).read_bytes() == old, name
            assert os.listdir(os.path.dirname(path)) == ["zennotes.json"], (name, os.listdir(os.path.dirname(path)))


# MCT-003 AC90 load part — an absent snapshot file gives the state `absent`, an empty snapshot and
# no log line; a file that the bridge cannot read or parse gives `bad`, an empty snapshot and one log
# line with no part of the file; the load changes no file
def test_snapshot_absent_or_bad():
    from sources import zennotes as zn

    empty = {"version": 1, "items": {}, "courses": {}, "adopted": {}}
    d = Path(tempfile.mkdtemp(prefix="snapshot-", dir=TEST_HOME))
    path = d / "zennotes.json"
    with capture_log() as log:
        assert zn.load_snapshot(str(path)) == (empty, "absent")
    assert log.records == [], log.text()
    assert os.listdir(d) == []
    bad = [b"{not json fake-secret", b"[]", b'["fake-secret"]', b"", b"null", b"42", b'"fake-secret"',
           b"\xff\xfe{}", b'{"version": 1, "items": ["fake-secret"]}', b'{"version": 1, "courses": "x"}',
           b'{"version": 1, "adopted": 3}', b"[" * 100000]
    for data in bad:
        path.write_bytes(data)
        with capture_log() as log:
            got, st = zn.load_snapshot(str(path))
        assert st == "bad" and got == empty, (data[:40], st, got)
        assert len(log.records) == 1, (data[:40], log.text())
        assert "fake-secret" not in log.text() and "not json" not in log.text(), log.text()
        assert path.read_bytes() == data and os.listdir(d) == ["zennotes.json"], data[:40]
    # A path that the bridge cannot read as a file (a folder) is also `bad`.
    path.unlink()
    path.mkdir()
    with capture_log() as log:
        assert zn.load_snapshot(str(path)) == (empty, "bad")
    assert len(log.records) == 1, log.text()
    # The returned empty snapshot is a new object each time, so a run can change it.
    path.rmdir()
    a, _ = zn.load_snapshot(str(path))
    a["items"]["x"] = {}
    assert zn.load_snapshot(str(path)) == (empty, "absent")


# MCT-003 AC107 load part — a snapshot file with no `version` key or with a `version` value other than
# 1 gives the state `foreign` and one log line; the file stays byte for byte
def test_snapshot_foreign_version():
    from sources import zennotes as zn

    empty = {"version": 1, "items": {}, "courses": {}, "adopted": {}}
    d = Path(tempfile.mkdtemp(prefix="snapshot-", dir=TEST_HOME))
    path = d / "zennotes.json"
    for doc in ({}, {"items": {"fake-1": {"title": "fake-secret"}}}, {"version": 2, "items": {}},
                {"version": "1"}, {"version": True}, {"version": 0}, {"version": None}):
        data = json.dumps(doc).encode()
        path.write_bytes(data)
        with capture_log() as log:
            got, st = zn.load_snapshot(str(path))
        assert st == "foreign" and got == empty, (doc, st, got)
        assert len(log.records) == 1, (doc, log.text())
        assert "fake-secret" not in log.text(), log.text()
        assert path.read_bytes() == data and os.listdir(d) == ["zennotes.json"], doc
    # Version 1 is `ok`, also with no `items`, `courses` or `adopted` key.
    path.write_text('{"version": 1, "items": {"fake-1": {"title": "T"}}}')
    with capture_log() as log:
        assert zn.load_snapshot(str(path)) == (dict(empty, items={"fake-1": {"title": "T"}}), "ok")
    assert log.records == [], log.text()


# MCT-003 AC88 (F6) — push_mt() keeps the current MACTrack value of a shared key and up to five
# earlier values, the oldest first; the same value as the current value is not added again
def test_snapshot_mt_history():
    from sources import zennotes as zn

    record = {}
    for value in ("D1", "D2", "D3", "D4", "D5", "D6", "D7"):
        assert zn.push_mt(record, "due", value) is True, value
    assert record["keys"]["due"]["mt"] == ["D2", "D3", "D4", "D5", "D6", "D7"], record
    assert zn.push_mt(record, "due", "D7") is False
    assert record["keys"]["due"]["mt"] == ["D2", "D3", "D4", "D5", "D6", "D7"], record
    # A value that is an earlier value becomes the current value, and the list has no copy of it.
    assert zn.push_mt(record, "due", "D3") is True
    assert record["keys"]["due"]["mt"] == ["D2", "D4", "D5", "D6", "D7", "D3"], record
    # Each key has its own list. The other fields of the record stay.
    record["keys"]["due"]["note"] = "D3"
    record["title"] = "T"
    assert zn.push_mt(record, "done", False) is True and zn.push_mt(record, "done", True) is True
    assert record["keys"]["done"]["mt"] == [False, True], record
    assert record["keys"]["due"] == {"mt": ["D2", "D4", "D5", "D6", "D7", "D3"], "note": "D3"} \
        and record["title"] == "T", record
    # A bool and a number are different values, so 1 after True is a change.
    assert zn.push_mt(record, "weight", True) is True and zn.push_mt(record, "weight", 1) is True
    assert record["keys"]["weight"]["mt"] == [True, 1], record
    # None (no value) is a value too; and a bad list from an old file starts again.
    assert zn.push_mt(record, "weight", None) is True and record["keys"]["weight"]["mt"] == [True, 1, None]
    record["keys"]["when"] = {"mt": "bad"}
    assert zn.push_mt(record, "when", "W1") is True and record["keys"]["when"]["mt"] == ["W1"], record


class bridge_env(vault_env):
    """MCT-003 Step 9: vault_env() with a temporary database and a temporary state directory, so
    each run test has its own zennotes.json. b.bridge is the bridge folder, b.snapshot the path of
    zennotes.json, b.db the database. b.run() calls server.run_bridge(b.db)."""

    def __enter__(self):
        import server

        super().__enter__()
        self.base = Path(tempfile.mkdtemp(prefix="bridge-run-", dir=TEST_HOME))
        self.state_env = env(XDG_STATE_HOME=str(self.base / "state"))
        self.state_env.__enter__()
        self.db = self.base / "test.db"
        server.create_schema(str(self.db))
        self.bridge = self.vault.joinpath(*(self.folder or "MACTrack").split("/"))
        self.snapshot = self.base / "state" / "mactrack" / "zennotes.json"
        return self

    def __exit__(self, *exc):
        self.state_env.__exit__(*exc)
        super().__exit__(*exc)

    def run(self):
        import server

        return server.run_bridge(self.db)

    def ingest(self, source, items, **extra):
        import server

        server.ingest(str(self.db), {"source": source, "status": "ok", "items": items, **extra})

    def ids(self):
        """{source_id: id} of the rows in the database."""
        c = sqlite3.connect(self.db)
        try:
            return dict(c.execute("SELECT source_id, id FROM items"))
        finally:
            c.close()

    def snap(self):
        return json.loads(self.snapshot.read_text(encoding="utf-8"))


def md_files(folder):
    """Give the relative paths of the .md files below folder, in sort order."""
    return sorted(p.relative_to(folder).as_posix() for p in Path(folder).rglob("*.md"))


def note_fields(path):
    from sources import frontmatter as fm

    text = Path(path).read_text(encoding="utf-8")
    fields = fm.read(text)[0]
    assert fields == zn_fields(text), (fields, zn_fields(text))
    return fields


def edit_note(path, remove=(), **values):
    """Change keys of a note as a user does, with the line writer of the bridge."""
    from sources import frontmatter as fm

    p = Path(path)
    p.write_text(fm.update(p.read_text(encoding="utf-8"), set=values, remove=remove), encoding="utf-8")


class record_callbacks:
    """Replace server.set_override and server.create_item with recorders while the block runs."""

    def __enter__(self):
        import server

        self.overrides, self.created = [], []
        self.a = replace_attr(server, "set_override", lambda *a, **kw: self.overrides.append((a, kw)))
        self.b = replace_attr(server, "create_item", lambda *a, **kw: self.created.append((a, kw)))
        self.a.__enter__()
        self.b.__enter__()
        return self

    def __exit__(self, *exc):
        self.b.__exit__(*exc)
        self.a.__exit__(*exc)


BR_COURSE = "MATH_1ZA3_x_2269"
BR_URL = "https://avenue.mcmaster.ca/d2l/le/content/6606/viewContent/1/View?ou=6606"
BR_ITEMS = [
    {"source_id": "q1", "course": BR_COURSE, "title": "Quiz 1", "due": "2026-12-01T23:59:00-05:00",
     "weight": 10, "mark": 8, "out_of": 10, "url": BR_URL},
    {"source_id": "a1", "course": BR_COURSE, "title": "Assignment 1", "due": "2026-12-02", "weight": 30,
     "done": True},
    {"source_id": "e1", "course": BR_COURSE, "title": "Midterm 1", "due": "2026-12-03T19:00:00-05:00"},
    {"source_id": "l1", "course": BR_COURSE, "title": "Lab 2"},
    {"source_id": "x1", "course": BR_COURSE, "title": "Exam 2"},
    {"source_id": "h1", "course": BR_COURSE, "title": "Homework 3", "due": "2026-12-04T09:30:00-05:00",
     "weight": 2.5},
    {"source_id": "t1", "course": BR_COURSE, "title": "Test 1", "due": "2026-12-05"},
    {"source_id": "o1", "course": BR_COURSE, "title": "Reading reflection", "weight": 5},
]


# MCT-003 AC1-AC3, AC6-AC9, AC42 path part, AC53, AC106 run part — the first run makes one note for
# each item and one course note for each course; with no vault, run_bridge() does nothing
def test_bridge_run_creates_notes():
    import server
    from sources import frontmatter as fm
    from sources import zennotes as zn

    # With no MACTRACK_VAULT, run_bridge() reads and writes nothing and writes no log line.
    absent = TEST_HOME / "bridge-absent.db"
    with env(MACTRACK_VAULT=None), capture_log() as log:
        assert server.run_bridge(absent) is None
    assert log.records == [] and not absent.exists(), log.text()

    with local_zone("EST5"), bridge_env() as b, capture_log() as log:
        b.ingest("avenue", BR_ITEMS)
        manual = server.create_item(str(b.db), {"course": "MATH 1ZA3", "title": "Practice set 1"})
        ids = b.ids()
        result = b.run()
        assert result.error is False and log.records == [], log.text()
        # Only the bridge folder is in the vault (AC42 default folder).
        assert os.listdir(b.vault) == ["MACTrack"], os.listdir(b.vault)
        folder = b.bridge / "MATH 1ZA3"
        assert md_files(b.bridge) == sorted(f"MATH 1ZA3/{n}.md" for n in (
            "MATH 1ZA3", "Quiz 1", "Assignment 1", "Midterm 1", "Lab 2", "Exam 2", "Homework 3", "Test 1",
            "Reading reflection", "Practice set 1")), md_files(b.bridge)
        assert sorted(result.written) == md_files(b.bridge), result.written
        common = {"course": ["MATH 1ZA3"]}
        # AC1, AC6, AC7, AC9: a task note with a mark is done, and has the numbers and the URL.
        assert note_fields(folder / "Quiz 1.md") == dict(
            common, tags=["task"], status=["done"], due=["2026-12-01T23:59"], mactrack_id=[str(ids["q1"])],
            title=["Quiz 1"], kind=["quiz"], weight=["10"], mark=["8"], out_of=["10"], url=[BR_URL])
        assert note_fields(folder / "Assignment 1.md") == dict(
            common, tags=["task"], status=["done"], due=["2026-12-02"], mactrack_id=[str(ids["a1"])],
            title=["Assignment 1"], kind=["assignment"], weight=["30"])
        assert note_fields(folder / "Homework 3.md") == dict(
            common, tags=["task"], status=["open"], due=["2026-12-04T09:30"], mactrack_id=[str(ids["h1"])],
            title=["Homework 3"], kind=["homework"], weight=["2.5"])
        # A new note of a not-done item has `status: open` (AC9); an exam with no due is a task (AC56).
        for name, sid, kind in (("Lab 2", "l1", "lab"), ("Exam 2", "x1", "exam")):
            assert note_fields(folder / f"{name}.md") == dict(
                common, tags=["task"], status=["open"], mactrack_id=[str(ids[sid])], title=[name], kind=[kind]), name
        assert note_fields(folder / "Reading reflection.md")["kind"] == ["other"]
        practice = note_fields(folder / "Practice set 1.md")
        assert practice["kind"] == ["practice"] and practice["mactrack_id"] == [str(manual)], practice
        assert practice["tags"] == ["task"] and practice["status"] == ["open"], practice
        # AC2: an event note has `page-type: event` and `when`, and no marker and no `status`.
        text = (folder / "Midterm 1.md").read_text()
        assert note_fields(folder / "Midterm 1.md") == dict(
            common, **{"page-type": ["event"]}, when=["2026-12-03T19:00"], mactrack_id=[str(ids["e1"])],
            title=["Midterm 1"], kind=["midterm"]), text
        assert fm.has_page_type(text, "event") and not fm.has_page_type(text, "task"), text
        assert note_fields(folder / "Test 1.md")["when"] == ["2026-12-05"]
        # AC8, AC53: the course note at <course>/<course>.md has the grade data of course_view().
        course = server.course_view(str(b.db))["courses"]["MATH 1ZA3"]
        fields = note_fields(folder / "MATH 1ZA3.md")
        assert fields == {"mactrack_course": ["MATH 1ZA3"], "grade": [fm.scalar(zn._number(course["grade"]))],
                          "graded_pct": [fm.scalar(zn._number(course["graded_pct"]))],
                          "approximate": ["false"], "events": ["false"]}, fields
        assert float(fields["grade"][0]) == course["grade"] == 80, course
        # AC106: the snapshot has `version` 1 and one record for each item note.
        snap = b.snap()
        assert snap["version"] == 1, snap
        assert sorted(snap["items"]) == sorted(str(i) for i in list(ids.values())), snap["items"]
        assert snap["items"][str(ids["q1"])]["path"] == "MATH 1ZA3/Quiz 1.md", snap
        assert snap["courses"] == {"MATH 1ZA3": "MATH 1ZA3/MATH 1ZA3.md"}, snap["courses"]

    # AC3: the zn setting `page-type` gives `page-type: task` and no task tag.
    with bridge_env(marker="page-type") as b:
        b.ingest("avenue", BR_ITEMS[3:4])
        assert b.run().error is False
        text = (b.bridge / "MATH 1ZA3" / "Lab 2.md").read_text()
        assert fm.has_page_type(text, "task") and "tags" not in note_fields(b.bridge / "MATH 1ZA3" / "Lab 2.md"), text
    # AC42: MACTRACK_VAULT_FOLDER gives the bridge folder below the vault.
    with bridge_env(folder="School/Bridge") as b:
        b.ingest("avenue", BR_ITEMS[3:4])
        assert b.run().error is False
        assert os.listdir(b.vault) == ["School"] and os.listdir(b.vault / "School") == ["Bridge"]
        assert md_files(b.vault / "School" / "Bridge") == ["MATH 1ZA3/Lab 2.md", "MATH 1ZA3/MATH 1ZA3.md"]


# MCT-003 AC51 — a second run with no change in MACTrack and no change in the vault writes no file:
# the bytes and st_mtime_ns of each file stay, and the run calls no os.replace
def test_bridge_run_no_change_no_write():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS, course_info=[{"course": BR_COURSE, "name": "Room", "value": "T13\t107"}])
        b.ingest("avenue", BR_ITEMS[1:])  # q1 is missing now
        assert b.run().error is False
        assert note_fields(b.bridge / "MATH 1ZA3" / "Quiz 1.md")["mactrack_missing"] == ["true"]
        before, snap = tree_state(b.bridge), b.snapshot.read_bytes()
        for _ in range(2):
            with record_calls("replace") as replaces, capture_log() as log:
                result = b.run()
            assert result.error is False and result.written == [], result.written
            assert replaces.calls == [] and log.records == [], (replaces.calls, log.text())
            assert tree_state(b.bridge) == before
            assert b.snapshot.read_bytes() == snap


# MCT-003 AC90 first-run part — with no snapshot file, a snapshot file that the bridge cannot parse,
# or no record for a note, the run sends no override and writes the MACTrack values into the notes
def test_bridge_first_run_no_override():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        quiz, lab, midterm = folder / "Homework 3.md", folder / "Lab 2.md", folder / "Midterm 1.md"
        want = {p: p.read_bytes() for p in (quiz, lab, midterm)}

        def user_edits():
            edit_note(quiz, status="done", due="2026-12-09T10:00", weight=7)
            edit_note(lab, status="cancelled", weight=3)
            edit_note(midterm, when="2026-12-10")

        cases = [("absent", lambda: b.snapshot.unlink()),
                 ("bad", lambda: b.snapshot.write_text("{not json")),
                 ("no record", lambda: b.snapshot.write_text(json.dumps(dict(b.snap(), items={}))))]
        for case, change in cases:
            user_edits()
            change()
            with record_callbacks() as cb, capture_log() as log:
                result = b.run()
            assert result.error is False, case
            assert cb.overrides == [] and cb.created == [], (case, cb.overrides, cb.created)
            for p, data in want.items():
                assert p.read_bytes() == data, (case, p.name, p.read_text())
            lines = log_lines(log, "snapshot")
            assert len(lines) == (1 if case == "bad" else 0) and len(log.records) == len(lines), (case, log.text())
            snap = b.snap()
            assert snap["version"] == 1 and len(snap["items"]) == len(BR_ITEMS), (case, snap)


# MCT-003 AC12 — a note keeps its `mactrack_id` when a higher-priority row joins the group of the
# item and the visible `id` changes; the run updates the same note and makes no second note
def test_bridge_identity_group():
    with bridge_env() as b:
        b.ingest("crowdmark", [CM])
        assert b.run().error is False
        cm_id = b.ids()["cm-77"]
        folder = b.bridge / "MATH 1ZA3"
        assert md_files(folder) == ["Assignment 2.md", "MATH 1ZA3.md"], md_files(folder)
        b.ingest("avenue", [AV])
        av_id = b.ids()["dropbox:1"]
        assert av_id != cm_id
        for _ in range(2):
            assert b.run().error is False
            assert md_files(folder) == ["Assignment 2.md", "MATH 1ZA3.md"], md_files(folder)
            fields = note_fields(folder / "Assignment 2.md")
            # The first mactrack_id stays, and the title of the kept (avenue) row comes (AC11).
            assert fields["mactrack_id"] == [str(cm_id)] and fields["title"] == [AV["title"]], fields
            record = b.snap()["items"][str(cm_id)]
            assert record["ids"] == sorted([cm_id, av_id]) and record["path"] == "MATH 1ZA3/Assignment 2.md", record
            assert str(av_id) not in b.snap()["items"], b.snap()
        # With no snapshot, the run finds the note by its mactrack_id in the `ids` of the item.
        b.snapshot.unlink()
        assert b.run().error is False
        assert md_files(folder) == ["Assignment 2.md", "MATH 1ZA3.md"], md_files(folder)
        assert note_fields(folder / "Assignment 2.md")["mactrack_id"] == [str(cm_id)]


# MCT-003 AC13 — a note that the user moved to a sub-folder (level 3) is updated at its new path,
# and the run makes no second note
def test_bridge_moved_note():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        deep = folder / "a" / "b"
        deep.mkdir(parents=True)
        os.replace(folder / "Quiz 1.md", deep / "Quiz 1.md")
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=12)])
        assert b.run().error is False
        assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/a/b/Quiz 1.md"], md_files(b.bridge)
        assert note_fields(deep / "Quiz 1.md")["weight"] == ["12"]
        assert b.snap()["items"][str(b.ids()["q1"])]["path"] == "MATH 1ZA3/a/b/Quiz 1.md"
        # With no snapshot, the mactrack_id finds the note in another folder.
        b.snapshot.unlink()
        other = b.bridge / "Mine"
        other.mkdir()
        os.replace(deep / "Quiz 1.md", other / "q.md")
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=14)])
        assert b.run().error is False
        assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "Mine/q.md"], md_files(b.bridge)
        assert note_fields(other / "q.md")["weight"] == ["14"]


# MCT-003 AC14, AC64 — the note of a missing synced row and of a deleted manual item stays, with
# `mactrack_missing: true`; the key goes away when the row is no longer missing
def test_bridge_missing_and_back():
    import server

    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[2:4])
        manual = server.create_item(str(b.db), {"course": "MATH 1ZA3", "title": "Own quiz", "weight": 4})
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        files = md_files(b.bridge)
        lab = folder / "Lab 2.md"
        assert "mactrack_missing" not in note_fields(lab)
        b.ingest("avenue", BR_ITEMS[2:3])  # Lab 2 is missing now
        assert b.run().error is False
        assert note_fields(lab)["mactrack_missing"] == ["true"] and md_files(b.bridge) == files
        b.ingest("avenue", BR_ITEMS[2:4])  # AC64: Lab 2 comes back
        assert b.run().error is False
        assert "mactrack_missing" not in note_fields(lab) and md_files(b.bridge) == files
        # A deleted manual item: the note stays; only `mactrack_missing: true` is new.
        own = folder / "Own quiz.md"
        before = own.read_text()
        assert server.delete_item(str(b.db), manual) is True
        assert b.run().error is False
        assert md_files(b.bridge) == files
        fields = note_fields(own)
        assert fields["mactrack_missing"] == ["true"] and fields["mactrack_id"] == [str(manual)], fields
        assert own.read_text() == before.replace("\n---\n", "\nmactrack_missing: true\n---\n", 1), own.read_text()
        # The next run writes nothing, and the record of the deleted item stays.
        assert b.run().written == [] and str(manual) in b.snap()["items"]


# MCT-003 AC11, AC76 — a new MACTrack title changes only the `title` key, and the path stays; a
# title that the user changed stays, and MACTrack gets no title override
def test_bridge_title_rule():
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[3:4])
        assert b.run().error is False
        note = b.bridge / "MATH 1ZA3" / "Lab 2.md"
        before = note.read_text()
        b.ingest("avenue", [dict(BR_ITEMS[3], title="Lab 2 (revised)")])
        assert b.run().error is False
        assert md_files(b.bridge) == ["MATH 1ZA3/Lab 2.md", "MATH 1ZA3/MATH 1ZA3.md"], md_files(b.bridge)
        assert note.read_text() == before.replace("title: Lab 2\n", "title: Lab 2 (revised)\n"), note.read_text()
        # AC76: the user title stays when MACTrack changes the title again.
        edit_note(note, title="My lab")
        b.ingest("avenue", [dict(BR_ITEMS[3], title="Lab 2 final")])
        with record_callbacks() as cb:
            assert b.run().error is False
        assert note_fields(note)["title"] == ["My lab"] and cb.overrides == [], cb.overrides
        sid = str(b.ids()["l1"])
        assert b.snap()["items"][sid]["title"] == "Lab 2 (revised)", b.snap()["items"][sid]
        # A note title equal to the last title that the bridge wrote gets the MACTrack title.
        edit_note(note, title="Lab 2 (revised)")
        assert b.run().error is False
        assert note_fields(note)["title"] == ["Lab 2 final"] and b.snap()["items"][sid]["title"] == "Lab 2 final"
        assert md_files(b.bridge) == ["MATH 1ZA3/Lab 2.md", "MATH 1ZA3/MATH 1ZA3.md"]


# MCT-003 AC19 run part — a run that changes a key keeps the body, the comments and the user keys
# byte for byte, with LF and with CRLF line ends
def test_bridge_keeps_user_bytes():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        note = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
        text = note.read_text()
        user = text.replace("---\ntags:", "---\n# my comment\npriority: high\ntags:", 1) + \
            "My text with [[Link]] and #tag\n\n- [ ] sub task due:2026-12-01\n"
        item = dict(BR_ITEMS[0])
        for eol, (key, old, value, new) in (("\n", ("due", "2026-12-01T23:59", "2026-12-02T08:00:00-05:00", "2026-12-02T08:00")),
                                            ("\r\n", ("weight", "10", 15, "15"))):
            start = user.replace("\n", eol)
            note.write_bytes(start.encode())
            item[key] = value  # the earlier change stays, so only one key changes in each run
            b.ingest("avenue", [item])
            assert b.run().error is False
            want = start.replace(f"{key}: {old}{eol}", f"{key}: {new}{eol}", 1)
            assert want != start and note.read_bytes() == want.encode(), note.read_bytes()
            user = want.replace("\r\n", "\n")


# MCT-003 AC20 run part — each note goes through a temporary file in its folder: a new note with
# os.link (AC61), an existing note with os.replace, each with the same folder descriptor for the two
# names; no temporary file stays, also after a failed rename
def test_bridge_no_temp_left():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        with record_calls("link") as links, record_calls("replace") as replaces:
            result = b.run()
        assert result.error is False
        assert not [c for c in replaces.calls if str(c[0][0]).startswith(".mactrack-")], replaces.calls
        notes = [c for c in links.calls if str(c[0][0]).startswith(".mactrack-")]
        assert len(notes) == len(result.written) == len(BR_ITEMS) + 1, (links.calls, result.written)
        for args, kw in notes:
            assert args[0].endswith(".tmp") and "/" not in args[1], args
            assert isinstance(kw.get("src_dir_fd"), int) and kw["src_dir_fd"] == kw["dst_dir_fd"], kw
        assert bridge_temps(b.vault) == [], bridge_temps(b.vault)
        # A rename that fails: the run has an error, the note does not change, no temporary file
        # stays, and the log has the path and no text of the error.
        note = b.bridge / "MATH 1ZA3" / "Lab 2.md"
        before = note.read_bytes()
        b.ingest("avenue", [dict(i, weight=9) if i["source_id"] == "l1" else i for i in BR_ITEMS])

        def fail(args):
            if str(args[0]).startswith(".mactrack-"):
                raise OSError(28, "fake-no space left")

        with record_calls("replace", fail=fail), capture_log() as log:
            result = b.run()
        assert result.error is True and result.written == [], result.written
        assert note.read_bytes() == before and bridge_temps(b.vault) == [], bridge_temps(b.vault)
        assert len(log_lines(log, "Lab 2.md")) == 1 and "fake-" not in log.text(), log.text()
        sid = str(b.ids()["l1"])
        assert b.snap()["items"][sid]["keys"]["weight"]["mt"] == [None], b.snap()["items"][sid]
        # The next run writes the note, and the course note (the new weight changes graded_pct).
        written = b.run().written
        assert sorted(written) == ["MATH 1ZA3/Lab 2.md", "MATH 1ZA3/MATH 1ZA3.md"], written
        assert note_fields(note)["weight"] == ["9"]


# MCT-003 AC61 (review of Step 10) — a program makes a file at the free name of a new note after
# free_name() and before the write: the bridge does not write over that file, no temporary file stays,
# the log has one line, and the next run puts the note at the next free name
def test_bridge_new_note_race():
    import os as os_mod

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", [i for i in BR_ITEMS if i["source_id"] == "l1"])
        user = b"fake-user text\n"
        made = []
        real = {n: getattr(os_mod, n) for n in ("replace", "link")}

        def racer(name):
            def call(src, dst, *args, **kw):
                if str(src).startswith(".mactrack-") and dst == "Lab 2.md" and not made:
                    fd = os_mod.open(dst, os_mod.O_WRONLY | os_mod.O_CREAT | os_mod.O_EXCL, 0o644,
                                     dir_fd=kw["dst_dir_fd"])
                    os_mod.write(fd, user)
                    os_mod.close(fd)
                    made.append(dst)
                return real[name](src, dst, *args, **kw)
            return call

        for n in real:
            setattr(os_mod, n, racer(n))
        try:
            with capture_log() as log:
                result = b.run()
        finally:
            for n, f in real.items():
                setattr(os_mod, n, f)
        assert made == ["Lab 2.md"], made
        lab = b.bridge / "MATH 1ZA3" / "Lab 2.md"
        assert lab.read_bytes() == user, "the bridge wrote over the file of another program"
        assert bridge_temps(b.vault) == [], bridge_temps(b.vault)
        assert len(log_lines(log, "Lab 2.md")) == 1 and "fake-" not in log.text(), log.text()
        assert result.error is False and "MATH 1ZA3/Lab 2.md" not in result.written, result.written
        # The next run finds the name taken and writes the note at the next free name.
        written = b.run().written
        assert "MATH 1ZA3/Lab 2 (2).md" in written, written
        assert lab.read_bytes() == user
        assert note_fields(b.bridge / "MATH 1ZA3" / "Lab 2 (2).md")["mactrack_id"] == [str(b.ids()["l1"])]


# MCT-003 AC21 — no file of the bridge folder contains the value of token.txt or a cookie value of
# session.json, also when an item URL has the cookie value in its query (AC109)
def test_bridge_no_secret_in_notes():
    from sources import store

    token, cookie = "fake-token-5f3a9c", "fake-cookie-77d1e0"
    with bridge_env() as b:
        (b.base / "token.txt").write_text(token + "\n")
        store.write_session([st_cookie("d2lSessionVal", cookie, NOW)], now=NOW)
        assert cookie in Path(store.session_path()).read_text()
        b.ingest("avenue", [dict(BR_ITEMS[0], url=BR_URL + "&session=" + cookie),
                            dict(BR_ITEMS[1], url="https://avenue.mcmaster.ca/x#token=" + token)])
        assert b.run().error is False
        files = [p for p in b.bridge.rglob("*") if p.is_file()]
        assert len(files) == 3, files
        for p in files + [b.snapshot]:
            data = p.read_bytes()
            assert token.encode() not in data and cookie.encode() not in data, p
        assert "url" not in note_fields(b.bridge / "MATH 1ZA3" / "Quiz 1.md")


# MCT-003 AC54 run part, AC80, AC81 run part — the course note has the info lines in one fenced
# block between the MACTrack markers; user text outside the block stays byte for byte when the
# info changes; a changed or removed `events` key becomes `events: false` again
def test_bridge_course_note_run():
    from sources import frontmatter as fm
    from sources import zennotes as zn

    info = ["- [ ] x due:2026-12-01", "- x when:2026-12-01", "x when:2026-12-01", "@repeat:weekly",
            "#tag", "[[Note]]", "```"]
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[3:4] + [dict(BR_ITEMS[3], source_id="c2", course="CHEM_1A03_y")],
                 course_info=[{"course": BR_COURSE, "name": f"Line {n}", "value": v} for n, v in enumerate(info)]
                 + [{"course": BR_COURSE, "name": v} for v in info])
        assert b.run().error is False
        note = b.bridge / "MATH 1ZA3" / "MATH 1ZA3.md"
        text = note.read_text()
        assert note_fields(note)["events"] == ["false"], text
        body = fm.split(text)[1]
        for outside in zn_outside_lines(body):
            assert outside == [zn.INFO_START, zn.INFO_END, ""], outside
        lines = body.split("\n")
        assert lines[1] == lines[-3] == "```" and lines[-4] == "\\```", lines
        # A course with no info has no block.
        assert fm.split((b.bridge / "CHEM 1A03" / "CHEM 1A03.md").read_text())[1] == ""
        # User text before and after the block, and a changed `events` key.
        head, block = text[:len(text) - len(body)], body
        before, after = "# My notes\n\nSee the lab #tag.\n\n", "\nafter [[Link]]\n"
        note.write_text(head.replace("events: false", "events: true") + before + block + after)
        assert b.run().error is False
        assert note.read_text() == head + before + block + after, note.read_text()
        # A removed `events` key comes back, and new info changes only the block.
        note.write_text(head.replace("events: false\n", "") + before + block + after)
        b.ingest("avenue", BR_ITEMS[3:4], course_info=[{"course": BR_COURSE, "name": "Room", "value": "T13 107"}])
        assert b.run().error is False
        new = note.read_text()
        assert note_fields(note)["events"] == ["false"], new
        assert new == head + before + "\n".join([zn.INFO_START, "```", "Room: T13 107", "```", zn.INFO_END]) + "\n" + after, new


def outside_dir(prefix="outside-"):
    """MCT-003 Step 10: make a folder below TEST_HOME and out of each vault, with one file in it."""
    outside = Path(tempfile.mkdtemp(prefix=prefix, dir=TEST_HOME))
    (outside / "Note.md").write_bytes(b"---\nmactrack_id: 1\n---\noutside note\n")
    return outside


def all_names(folder):
    """Give each relative path below folder as a tuple of components, with no link followed."""
    return sorted(tuple(Path(p).parts) for p in tree_state(folder))


# MCT-003 AC15 run part — titles and course names with `/`, `\` and `..` give notes in course
# folders directly below the bridge folder, and the run makes no file or folder out of it
def test_bridge_unsafe_titles():
    import server

    titles = ["../../fake-up", "a/b/c", "a\\b", "..", "x/../../y", "/fake-abs", ".hidden"]
    with bridge_env() as b:
        b.ingest("avenue", [{"source_id": f"u{n}", "course": BR_COURSE, "title": t} for n, t in enumerate(titles)])
        manual = [("../.. fake-c", "../fake-m"), ("a/b fake-c", "Lab/1"), ("..\\.. fake-c", "..\\x")]
        for course, title in manual:
            server.create_item(str(b.db), {"course": course, "title": title})
        outer = {p: sorted(os.listdir(p)) for p in (TEST_HOME, b.vault.parent)}
        result = b.run()
        assert result.error is False, result
        for p, names in outer.items():
            assert sorted(os.listdir(p)) == names, (p, os.listdir(p))
        assert os.listdir(b.vault) == ["MACTrack"], os.listdir(b.vault)
        names = all_names(b.bridge)
        for parts in names:
            assert len(parts) <= 2 and not any(x in (".", "..") or "\\" in x or x.startswith(".") for x in parts), parts
            kind = "dir" if (b.bridge.joinpath(*parts)).is_dir() else "file"
            assert (kind, len(parts)) in (("dir", 1), ("file", 2)), parts
            assert not b.bridge.joinpath(*parts).is_symlink(), parts
        files = [p for p in names if len(p) == 2]
        assert len(files) == len(titles) + len(manual) + 4, files  # 4 course notes
        # The course notes have no `title`; each item note has the title of its item.
        found = sorted(t for p in files for t in note_fields(b.bridge.joinpath(*p)).get("title", []))
        assert found == sorted(titles + [t for _, t in manual]), found
        # A second run writes nothing and makes nothing.
        assert b.run().written == [] and all_names(b.bridge) == names


# MCT-003 AC16, AC63 — a symbolic link to a file and to a folder, inside and outside the bridge
# folder, a course folder that is a link, a note that the user changed to a link, and a bridge folder
# that is a link: the run reads and writes nothing through a link, writes one log line for each link,
# and no file outside the bridge folder changes
def test_bridge_symlinks():
    from sources import zennotes as zn

    outside = outside_dir()
    (outside / "dir").mkdir()
    (outside / "dir" / "Inner.md").write_text("inner\n")
    (outside / "chem").mkdir()
    with local_zone("EST5"), bridge_env() as b:
        (b.vault / "Vault note.md").write_text("vault note\n")
        course = b.bridge / "MATH 1ZA3"
        course.mkdir(parents=True)
        (course / "Homework 3.md").symlink_to(outside / "Note.md")
        (b.bridge / "CHEM 1A03").symlink_to(outside / "chem", target_is_directory=True)
        items = BR_ITEMS + [{"source_id": "c1", "course": "CHEM_1A03_y", "title": "Lab 5", "weight": 3}]
        b.ingest("avenue", items)
        before = tree_state(outside)
        vault_note = tree_state(b.vault)["Vault note.md"]
        with capture_log() as log:
            result = b.run()
        assert result.error is False, log.text()
        # The new note of Homework 3 has the first free name; the link keeps its target.
        assert os.readlink(course / "Homework 3.md") == str(outside / "Note.md")
        assert note_fields(course / "Homework 3 (2).md")["title"] == ["Homework 3"]
        assert not any(w.startswith("CHEM 1A03/") for w in result.written), result.written
        for name in ("'MATH 1ZA3/Homework 3.md'", "'CHEM 1A03'"):
            assert len(log_lines(log, name)) == 1, (name, log.text())
        assert len(log.records) == 2, log.text()
        assert tree_state(outside) == before, tree_state(outside)

        # The user changes notes to links, and adds links to files and folders.
        (course / "Lab 2.md").unlink()
        (course / "Lab 2.md").symlink_to(outside / "Note.md")
        (course / "in-file.md").symlink_to(course / "Quiz 1.md")
        (course / "out-file.md").symlink_to(b.vault / "Vault note.md")
        (b.bridge / "OutDir").symlink_to(outside / "dir", target_is_directory=True)
        (b.bridge / "InDir").symlink_to(course, target_is_directory=True)
        links = {"MATH 1ZA3/Homework 3.md", "MATH 1ZA3/Lab 2.md", "MATH 1ZA3/in-file.md",
                 "MATH 1ZA3/out-file.md", "OutDir", "InDir", "CHEM 1A03"}
        targets = {n: os.readlink(b.bridge / n) for n in links}
        b.ingest("avenue", [dict(i, weight=(i.get("weight") or 0) + 1) for i in items])
        reads = []
        real_read = zn.read_note

        def read_note(dir_fd, name, path=None, loose=None):
            reads.append(tuple(path))
            return real_read(dir_fd, name, path, loose)

        with replace_attr(zn, "read_note", read_note), record_calls("open") as opens, capture_log() as log:
            result = b.run()
        assert result.error is False, log.text()
        assert {n: os.readlink(b.bridge / n) for n in links} == targets
        assert tree_state(outside) == before, tree_state(outside)
        assert tree_state(b.vault)["Vault note.md"] == vault_note
        link_names = {n.split("/")[-1] for n in links}
        assert not [r for r in reads if "/".join(r) in links], reads
        assert not [a for a, _ in opens.calls if a and a[0] in link_names], opens.calls
        for name in links:
            assert len(log_lines(log, repr(name))) == 1, (name, log.text())
        assert len(log.records) == len(links), log.text()
        # The other notes get the MACTrack values; the item of the note that became a link gets no
        # second note, and nothing is made below a link.
        assert "MATH 1ZA3/Quiz 1.md" in result.written and "MATH 1ZA3/Homework 3 (2).md" in result.written
        assert not (course / "Lab 2 (2).md").exists() and not [w for w in result.written if "Lab 2" in w]
        assert not any(w.split("/")[0] in ("OutDir", "InDir", "CHEM 1A03") for w in result.written), result.written
        assert note_fields(course / "Quiz 1.md")["weight"] == ["11"]

    # A bridge folder that is a link, and a bridge folder below a link: an error, one log line, and
    # no file changes.
    for folder, link in (("MACTrack", "MACTrack"), ("School/Bridge", "School")):
        with bridge_env(folder=folder) as b:
            (b.vault / link).symlink_to(outside / "dir", target_is_directory=True)
            b.ingest("avenue", BR_ITEMS[:2])
            vault = tree_state(b.vault)
            with capture_log() as log:
                result = b.run()
            assert result.error is True and result.written == [], (folder, result.written)
            assert len(log.records) == 1, (folder, log.text())
            assert tree_state(outside) == before and tree_state(b.vault) == vault, folder
            assert not b.snapshot.exists(), folder


# MCT-003 AC17, AC50 run part — a bridge folder value that is absolute, that has `..`, or that goes
# out of the vault through a link: no file in the vault changes, the log has one line, error is true
def test_bridge_bad_folder_run():
    outside = outside_dir()
    for value in ("/fake-abs", "../fake-x", "fake-a/../../fake-x", "..", "Out/fake-sub"):
        with bridge_env(folder=value) as b:
            if value.startswith("Out/"):
                (b.vault / "Out").symlink_to(outside, target_is_directory=True)
            b.ingest("avenue", BR_ITEMS[:2])
            # The state directory can exist after the run; zennotes.json does not.
            before = {p: tree_state(p) for p in (b.vault.parent, outside)}
            db = (b.db.read_bytes(), b.db.stat().st_mtime_ns)
            top = sorted(os.listdir(TEST_HOME))
            with record_callbacks() as cb, capture_log() as log:
                result = b.run()
            assert result is not None and result.error is True and result.written == [], value
            assert len(log.records) == 1 and "fake" not in log.text(), (value, log.text())
            for p, state in before.items():
                assert tree_state(p) == state, (value, p)
            assert sorted(os.listdir(TEST_HOME)) == top and not b.snapshot.exists(), value
            assert (b.db.read_bytes(), b.db.stat().st_mtime_ns) == db, value
            assert cb.overrides == [] and cb.created == [], value


# MCT-003 AC61 — a file that the bridge did not make, and the note of another item, take a name; the
# new note gets the first free ` (N)` name, and no byte or st_mtime_ns of a user file changes
def test_bridge_name_conflict():
    with bridge_env() as b:
        course = b.bridge / "MATH 1ZA3"
        course.mkdir(parents=True)
        user = {"Lab 2.md": b"user lab\n", "Lab 2 (2).md": b"---\npriority: high\n---\nmine\n",
                "MATH 1ZA3.md": b"# my course page\n", "Lab 2 (4).md": b"\r\n"}
        for name, data in user.items():
            (course / name).write_bytes(data)
        before = {n: v for n, v in tree_state(course).items() if n in user}
        b.ingest("avenue", [{"source_id": f"l{n}", "course": BR_COURSE, "title": "Lab 2", "weight": n}
                            for n in (1, 2, 3)])
        ids = b.ids()
        result = b.run()
        assert result.error is False
        assert {n: v for n, v in tree_state(course).items() if n in user} == before
        assert sorted(os.listdir(course)) == sorted(list(user) + ["Lab 2 (3).md", "Lab 2 (5).md",
                                                                  "Lab 2 (6).md", "MATH 1ZA3 (2).md"])
        got = {note_fields(course / n)["mactrack_id"][0] for n in ("Lab 2 (3).md", "Lab 2 (5).md", "Lab 2 (6).md")}
        assert got == {str(ids[s]) for s in ("l1", "l2", "l3")}, got
        assert note_fields(course / "MATH 1ZA3 (2).md")["mactrack_course"] == ["MATH 1ZA3"]
        # A new item with the same title: the notes of the other items take their names.
        b.ingest("avenue", [{"source_id": f"l{n}", "course": BR_COURSE, "title": "Lab 2", "weight": n}
                            for n in (1, 2, 3, 4)])
        result = b.run()
        assert result.error is False and "MATH 1ZA3/Lab 2 (7).md" in result.written, result.written
        assert note_fields(course / "Lab 2 (7).md")["mactrack_id"] == [str(b.ids()["l4"])]
        # With no snapshot, the notes are found by `mactrack_id`, and no user file changes.
        b.snapshot.unlink()
        names = sorted(os.listdir(course))
        assert b.run().error is False and sorted(os.listdir(course)) == names
        assert {n: v for n, v in tree_state(course).items() if n in user} == before


# MCT-003 AC97 run part, R5 — the test hook replaces a course folder with a link to a folder out of
# the bridge folder after the run opened it; the run writes through the opened folder, and no file
# out of the bridge folder exists or changes, also in the next runs
def test_bridge_run_dir_swap():
    from sources import zennotes as zn

    outside = outside_dir()
    assert zn._before_write is None, "the test hook is set at the start"
    for first in (True, False):
        with local_zone("EST5"), bridge_env() as b:
            b.ingest("avenue", BR_ITEMS)
            if not first:
                assert b.run().error is False
                b.ingest("avenue", [dict(i, weight=(i.get("weight") or 0) + 1) for i in BR_ITEMS])
            before = tree_state(outside)
            course, moved = b.bridge / "MATH 1ZA3", b.bridge / "MATH 1ZA3-moved"
            calls = []

            def swap(dir_fd, name):
                calls.append(name)
                if len(calls) == 1:
                    os.rename(course, moved)
                    course.symlink_to(outside, target_is_directory=True)
            zn._before_write = swap
            try:
                result = b.run()
            finally:
                zn._before_write = None
            assert result.error is False and len(calls) == len(result.written) == len(BR_ITEMS) + 1, (first, calls)
            assert tree_state(outside) == before, (first, tree_state(outside))
            assert course.is_symlink() and sorted(os.listdir(b.vault)) == ["MACTrack"], first
            assert sorted(os.listdir(b.bridge)) == ["MATH 1ZA3", "MATH 1ZA3-moved"], os.listdir(b.bridge)
            assert md_files(moved) == sorted(w.split("/", 1)[1] for w in result.written), (first, md_files(moved))
            assert bridge_temps(b.bridge) == [] and bridge_temps(outside) == []
            # The next run finds the notes in the moved folder, skips the link with one log line,
            # and makes no note through the link and no second note.
            b.ingest("avenue", BR_ITEMS + [dict(BR_ITEMS[0], source_id="q9", title="Quiz 9")])
            with capture_log() as log:
                result = b.run()
            assert result.error is False, (first, log.text())
            assert all(w.startswith("MATH 1ZA3-moved/") for w in result.written), (first, result.written)
            assert md_files(moved) == sorted(n for n in md_files(moved) if "Quiz 9" not in n), md_files(moved)
            # spec F5: `MATH 1ZA3-moved` also gives the course MATH 1ZA3, so a second line names the
            # folder in sort order first, the link, which stays skipped.
            assert [r.getMessage() for r in log.records] == [
                "zennotes: skipped symbolic link 'MATH 1ZA3'",
                "zennotes: 2 folders give the same course; the run uses the folder 'MATH 1ZA3'"], (first, log.text())
            assert tree_state(outside) == before, first


# MCT-003 AC113 run part, R14 — MACTRACK_VAULT through a symbolic link: the notes are below the real
# path, and the run opens, makes and renames no file through the link name
def test_bridge_vault_through_link():
    base = Path(tempfile.mkdtemp(prefix="vault-link-", dir=TEST_HOME))
    (base / "real").mkdir()
    (base / "link").symlink_to(base / "real", target_is_directory=True)
    real = os.path.realpath(base / "real")
    with local_zone("EST5"), bridge_env(vault=base / "link") as b:
        b.ingest("avenue", BR_ITEMS)
        with record_calls("open") as opens, record_calls("mkdir") as mkdirs, record_calls("replace") as replaces:
            result = b.run()
        assert result.error is False and len(result.written) == len(BR_ITEMS) + 1, result.written
        assert md_files(Path(real) / "MACTrack") == sorted(result.written)
        calls = [str(a[0]) for rec in (opens, mkdirs, replaces) for a, _ in rec.calls if a]
        assert real in calls, calls
        assert not [c for c in calls if c.startswith(str(base / "link"))], calls
        # A path with `/` is the real path of the vault or a path in the state directory.
        assert all(c == real or not c.startswith(str(base)) for c in calls if "/" in c), calls
        assert os.readlink(base / "link") == str(base / "real") and sorted(os.listdir(base)) == ["link", "real"]


# MCT-003 AC57, AC58 — an item that becomes an event (a due arrives for an exam, or the kind
# changes) and an event that becomes a task change the note type in place; the body, the other
# tags and the keys of the user stay
def test_bridge_type_switch():
    import server
    from sources import frontmatter as fm

    def user_parts(path):
        text = Path(path).read_text(encoding="utf-8")
        lines = [ln for ln in fm.split(text)[0] if ln.startswith("priority:")]
        return lines, fm.split(text)[1]

    with local_zone("EST5"), bridge_env() as b:
        exam = {"source_id": "x1", "course": BR_COURSE, "title": "Exam 2"}
        b.ingest("avenue", [exam])
        assert b.run().error is False
        files = md_files(b.bridge)
        note = b.bridge / "MATH 1ZA3" / "Exam 2.md"
        fields = note_fields(note)
        assert fields["tags"] == ["task"] and fields["status"] == ["open"] and "page-type" not in fields, fields
        edit_note(note, tags=["task", "study"], priority="high")
        with open(note, "a", encoding="utf-8") as f:
            f.write("# My plan\n\nRead chapter 4.\n")
        user = user_parts(note)
        assert user[0] == ["priority: high"] and "Read chapter 4." in user[1], user
        mid = str(b.ids()["x1"])

        # AC57: a due arrives for the exam.
        b.ingest("avenue", [dict(exam, due="2026-12-10T09:00:00-05:00")])
        assert b.run().error is False
        fields = note_fields(note)
        assert fields["page-type"] == ["event"] and fields["when"] == ["2026-12-10T09:00"], fields
        assert "status" not in fields and "due" not in fields and fields["tags"] == ["study"], fields
        assert fields["mactrack_id"] == [mid] and user_parts(note) == user and md_files(b.bridge) == files
        record = b.snap()["items"][mid]
        assert record["type"] == "event" and set(record["keys"]) == {"when", "weight"}, record

        # AC58: the due goes away, so the event is a task again (an ingest updates only the keys
        # that it sends).
        b.ingest("avenue", [dict(exam, due=None)])
        assert b.run().error is False
        fields = note_fields(note)
        assert fields["tags"] == ["study", "task"] and fields["status"] == ["open"], fields
        assert "page-type" not in fields and "when" not in fields and "due" not in fields, fields
        assert user_parts(note) == user and md_files(b.bridge) == files
        record = b.snap()["items"][mid]
        assert record["type"] == "task" and set(record["keys"]) == {"status", "due", "weight"}, record

    # A change of the kind, with the zn setting `page-type`: the marker is a `page-type` value.
    with local_zone("EST5"), bridge_env(marker="page-type") as b:
        quiz = {"source_id": "q5", "course": BR_COURSE, "title": "Quiz 5", "due": "2026-12-11T10:00:00-05:00"}
        b.ingest("avenue", [quiz])
        assert b.run().error is False
        files = md_files(b.bridge)
        note = b.bridge / "MATH 1ZA3" / "Quiz 5.md"
        edit_note(note, priority="high")
        with open(note, "a", encoding="utf-8") as f:
            f.write("Bring a calculator.\n")
        user = user_parts(note)
        assert note_fields(note)["page-type"] == ["task"]
        qid = b.ids()["q5"]
        assert server.set_override(str(b.db), qid, {"kind": "midterm"}) is True
        assert b.run().error is False
        fields = note_fields(note)
        assert fields["page-type"] == ["event"] and fields["when"] == ["2026-12-11T10:00"], fields
        assert fields["kind"] == ["midterm"] and "status" not in fields and "due" not in fields, fields
        assert "tags" not in fields and user_parts(note) == user and md_files(b.bridge) == files
        assert server.set_override(str(b.db), qid, {"kind": "quiz"}) is True
        assert b.run().error is False
        fields = note_fields(note)
        assert fields["page-type"] == ["task"] and fields["status"] == ["open"], fields
        assert fields["due"] == ["2026-12-11T10:00"] and "when" not in fields and "tags" not in fields, fields
        assert user_parts(note) == user and md_files(b.bridge) == files


# MCT-003 AC72 — a task note keeps its marker when the zn setting task_note_marker changes; a task
# note that a run makes after the change has the new marker
def test_bridge_marker_kept():
    with local_zone("EST5"), bridge_env(marker="tag") as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        old = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
        assert note_fields(old)["tags"] == ["task"]
        (b.config / "config.toml").write_text('[terminal]\ntask_note_marker = "page-type"\n')
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=11), BR_ITEMS[3]])
        assert b.run().error is False
        fields = note_fields(old)
        assert fields["tags"] == ["task"] and "page-type" not in fields and fields["weight"] == ["11"], fields
        fields = note_fields(b.bridge / "MATH 1ZA3" / "Lab 2.md")
        assert fields["page-type"] == ["task"] and "tags" not in fields, fields
        # The setting back to `tag`: the `page-type: task` note keeps its marker too.
        (b.config / "config.toml").write_text('[terminal]\ntask_note_marker = "tag"\n')
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=12), dict(BR_ITEMS[3], weight=3)])
        assert b.run().error is False
        fields = note_fields(b.bridge / "MATH 1ZA3" / "Lab 2.md")
        assert fields["page-type"] == ["task"] and "tags" not in fields and fields["weight"] == ["3"], fields
        assert note_fields(old)["tags"] == ["task"] and "page-type" not in note_fields(old)


# MCT-003 AC73 — for two notes with one `mactrack_id` and no note at the snapshot path, the run
# reads and writes only the older note (the earlier creation time, else the earlier mtime), the
# copy stays byte for byte, and the log has one line for the copy; older() is also tested with
# fake stat results (the snapshot-path rule of F4 is in test_bridge_copy_snapshot_path)
def test_bridge_duplicate_id():
    import types

    from sources import zennotes as zn

    def st(mtime, birth=None):
        values = {"st_mtime_ns": mtime}
        if birth is not None:
            values["st_birthtime"] = birth
        return types.SimpleNamespace(**values)

    # The creation time decides, also against the mtime.
    assert zn.older(st(9, 1.0), st(1, 2.0)) is True and zn.older(st(1, 2.0), st(9, 1.0)) is False
    # No creation time on one file or on the two files, a creation time of 0, or the same creation
    # time: the mtime decides.
    for a, b in ((st(1), st(2)), (st(1, 5.0), st(2)), (st(1), st(2, 0.5)), (st(1, 0), st(2, 0)),
                 (st(1, 3.0), st(2, 3.0))):
        assert zn.older(a, b) is True and zn.older(b, a) is False, (a, b)
    # The same times: neither file is older.
    assert zn.older(st(4, 2.0), st(4, 2.0)) is False and zn.older(st(4), st(4)) is False

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        note, copy = folder / "Quiz 1.md", folder / "A copy.md"
        time.sleep(0.05)  # a later creation time and mtime for the copy on each file system
        shutil.copyfile(note, copy)
        assert zn.older(os.stat(note), os.stat(copy)) is True
        copied = tree_state(folder)["A copy.md"]
        # With no snapshot, the copy is the first path in sort order; the older note wins.
        b.snapshot.unlink()
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=11)])
        with capture_log() as log:
            result = b.run()
        assert result.error is False and result.written == ["MATH 1ZA3/Quiz 1.md"], result.written
        assert note_fields(note)["weight"] == ["11"] and tree_state(folder)["A copy.md"] == copied
        assert len(log.records) == 1 and "'MATH 1ZA3/A copy.md'" in log.text(), log.text()
        assert md_files(b.bridge) == ["MATH 1ZA3/A copy.md", "MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"]
        assert b.snap()["items"][str(b.ids()["q1"])]["path"] == "MATH 1ZA3/Quiz 1.md"

    # The copy of the note of a deleted item: only the older note gets `mactrack_missing`.
    import server

    with bridge_env() as b:
        manual = server.create_item(str(b.db), {"course": "MATH 1ZA3", "title": "Own quiz", "weight": 4})
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        time.sleep(0.05)
        shutil.copyfile(folder / "Own quiz.md", folder / "0 copy.md")
        copied = tree_state(folder)["0 copy.md"]
        assert server.delete_item(str(b.db), manual) is True
        with capture_log() as log:
            assert b.run().error is False
        assert note_fields(folder / "Own quiz.md")["mactrack_missing"] == ["true"]
        assert tree_state(folder)["0 copy.md"] == copied
        assert len(log.records) == 1 and "'MATH 1ZA3/0 copy.md'" in log.text(), log.text()


# MCT-003 AC73 (spec F4) — the note at the snapshot path of the item wins over a copy, also when
# the copy is older after a write of the bridge; in each run the bridge writes the same note, the
# copy stays byte for byte, and the snapshot path stays; when the snapshot-path note is deleted,
# the older-note rule selects among the copies, and the selected note then keeps the item
def test_bridge_copy_snapshot_path():
    from sources import zennotes as zn

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        note, copy = folder / "Quiz 1.md", folder / "A copy.md"
        mid = str(b.ids()["q1"])
        time.sleep(0.05)
        shutil.copyfile(note, copy)
        copied = tree_state(folder)["A copy.md"]
        for n, weight in enumerate((11, 12, 13, 14)):
            b.ingest("avenue", [dict(BR_ITEMS[0], weight=weight)])
            with capture_log() as log:
                result = b.run()
            assert result.error is False and result.written == ["MATH 1ZA3/Quiz 1.md"], (weight, result.written)
            assert note_fields(note)["weight"] == [str(weight)], weight
            assert tree_state(folder)["A copy.md"] == copied, weight
            assert b.snap()["items"][mid]["path"] == "MATH 1ZA3/Quiz 1.md", weight
            assert len(log.records) == 1 and "'MATH 1ZA3/A copy.md'" in log.text(), (weight, log.text())
            # After the first write, the file at the snapshot path is newer than the copy.
            assert zn.older(os.stat(copy), os.stat(note)) is True, weight
        assert md_files(b.bridge) == ["MATH 1ZA3/A copy.md", "MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"]

    # The snapshot-path note is deleted: the older of the two copies wins, not the first path.
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        mid = str(b.ids()["q1"])
        time.sleep(0.05)
        shutil.copyfile(folder / "Quiz 1.md", folder / "B copy.md")
        time.sleep(0.05)
        shutil.copyfile(folder / "Quiz 1.md", folder / "A copy.md")
        assert zn.older(os.stat(folder / "B copy.md"), os.stat(folder / "A copy.md")) is True
        os.unlink(folder / "Quiz 1.md")
        copied = tree_state(folder)["A copy.md"]
        for weight in (11, 12, 13):
            b.ingest("avenue", [dict(BR_ITEMS[0], weight=weight)])
            with capture_log() as log:
                result = b.run()
            assert result.error is False and result.written == ["MATH 1ZA3/B copy.md"], (weight, result.written)
            assert note_fields(folder / "B copy.md")["weight"] == [str(weight)], weight
            assert tree_state(folder)["A copy.md"] == copied, weight
            assert b.snap()["items"][mid]["path"] == "MATH 1ZA3/B copy.md", weight
            assert len(log.records) == 1 and "'MATH 1ZA3/A copy.md'" in log.text(), (weight, log.text())
        assert md_files(b.bridge) == ["MATH 1ZA3/A copy.md", "MATH 1ZA3/B copy.md", "MATH 1ZA3/MATH 1ZA3.md"]


# MCT-003 AC71 run part — a note with frontmatter that the flat reader cannot read stays byte for
# byte; MACTrack gets no override and no item from it, and the log has one line for the note, with
# no value of the note
def test_bridge_unreadable_frontmatter():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        bad = {
            "Nested.md": "---\ntags: [task]\ntitle: fake-nested\nplan:\n  week: fake-1\n---\nbody\n",
            "Block.md": "---\npage-type: event\ntitle: fake-block\nnotes: |\n  fake-2\n---\n",
            "Folded.md": "---\ntags: [task]\nnotes: >\n  fake-3\n---\n",
            "Flow.md": "---\ntags: [task,\n  fake-4]\n---\n",
            "Quoted.md": "---\ntags: [task]\ntitle: \"fake-5\n  more\"\n---\n",
        }
        for name, text in bad.items():
            (folder / name).write_bytes(text.encode())
        # A note of the bridge whose frontmatter the user made unreadable.
        quiz = folder / "Quiz 1.md"
        quiz.write_bytes(quiz.read_bytes().replace(b"---\n", b"---\nplan:\n  week: fake-6\n", 1))
        before = tree_state(b.bridge)
        record = b.snap()["items"][str(b.ids()["q1"])]
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=11)])
        with record_callbacks() as cb, capture_log() as log:
            result = b.run()
        assert result.error is False and result.written == [], result.written
        assert tree_state(b.bridge) == before
        assert cb.overrides == [] and cb.created == []
        assert len(log.records) == len(bad) + 1, log.text()
        for name in list(bad) + ["Quiz 1.md"]:
            assert len(log_lines(log, f"'MATH 1ZA3/{name}'")) == 1, (name, log.text())
        assert "fake" not in log.text(), log.text()
        assert b.snap()["items"][str(b.ids()["q1"])] == record


# MCT-003 AC105 with AC71, AC98, AC99, AC100 and AC103 — a note of the bridge that a run skips
# stays byte for byte, the snapshot keeps its record, the item gets no second note, and MACTrack
# gets no override and no item; when the cause goes away, the next run updates the same note
def test_bridge_skipped_note_kept():
    from sources import zennotes as zn

    def unreadable(b, note):
        note.write_bytes(note.read_bytes().replace(b"---\n", b"---\nplan:\n  week: 1\n", 1))

    def unreadable_undo(b, note):
        note.write_bytes(note.read_bytes().replace(b"plan:\n  week: 1\n", b"", 1))

    def hard_link(b, note):
        os.link(note, b.base / "twin.md")

    def hard_link_undo(b, note):
        os.unlink(b.base / "twin.md")

    def large(b, note):
        with open(note, "a", encoding="utf-8") as f:
            f.write("x" * zn.MAX_NOTE_BYTES)

    def large_undo(b, note):
        note.write_bytes(note.read_bytes()[:-zn.MAX_NOTE_BYTES])

    def deep(b, note):
        # The user moves the note into a folder at level 5 (the course folder is level 1).
        target = note.parent / "a" / "b" / "c" / "d"
        target.mkdir(parents=True)
        os.replace(note, target / note.name)

    def deep_undo(b, note):
        os.replace(note.parent / "a" / "b" / "c" / "d" / note.name, note)

    cases = {"AC71": (unreadable, unreadable_undo, "Quiz 1.md"), "AC98": (hard_link, hard_link_undo, "Quiz 1.md"),
             "AC99": (large, large_undo, "Quiz 1.md"), "AC100": (deep, deep_undo, "a/b/c/d"),
             "AC103": (None, None, "Quiz 1.md")}
    for case, (make, undo, logged) in cases.items():
        with local_zone("EST5"), bridge_env() as b:
            b.ingest("avenue", BR_ITEMS[:2])
            assert b.run().error is False, case
            note = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
            files = md_files(b.bridge)
            mid = str(b.ids()["q1"])
            record = b.snap()["items"][mid]
            if make is not None:
                make(b, note)
            before = tree_state(b.bridge)
            hook = None
            if case == "AC103":
                st = note.stat()
                calls = []

                def hook(dir_fd, name):
                    # The mtime changes during each read; the bytes stay the same.
                    if name == "Quiz 1.md":
                        calls.append(name)
                        os.utime(note, ns=(st.st_atime_ns, st.st_mtime_ns + len(calls) * 10**9))
            b.ingest("avenue", [dict(BR_ITEMS[0], weight=11), dict(BR_ITEMS[1], weight=31)])
            zn._after_read = hook
            try:
                with record_callbacks() as cb, capture_log() as log:
                    result = b.run()
            finally:
                zn._after_read = None
            # The new weights change the course grades, so the course note changes too.
            changes = {"MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Assignment 1.md"}
            assert result.error is False and set(result.written) == changes, (case, result.written)
            after = tree_state(b.bridge)
            if case == "AC103":
                assert calls == ["Quiz 1.md"] * zn.MAX_READS, calls
                assert after["MATH 1ZA3/Quiz 1.md"][0] == before["MATH 1ZA3/Quiz 1.md"][0], case
                after.pop("MATH 1ZA3/Quiz 1.md")
                before.pop("MATH 1ZA3/Quiz 1.md")
            # A rename in the course folder changes the mtime of the folder; no folder comes or goes.
            assert set(before) == set(after), case
            changed = {p for p in before if before[p] != after[p] and before[p][0] is not None}
            assert changed == changes, (case, changed)
            if case != "AC100":
                assert md_files(b.bridge) == files, (case, md_files(b.bridge))
            assert not [p for p in md_files(b.bridge) if p not in files and not p.endswith("/Quiz 1.md")], case
            assert len([p for p in md_files(b.bridge) if p.endswith("Quiz 1.md")]) == 1, (case, md_files(b.bridge))
            assert b.snap()["items"][mid] == record, (case, b.snap()["items"][mid])
            assert cb.overrides == [] and cb.created == [], case
            assert log_lines(log, f"'MATH 1ZA3/{logged}'"), (case, log.text())
            assert "fake" not in log.text() and "x" * 20 not in log.text(), case
            # The cause goes away: the next run updates the same note, with no second note.
            if undo is not None:
                undo(b, note)
                with capture_log():
                    assert b.run().error is False, case
                assert md_files(b.bridge) == files and note_fields(note)["weight"] == ["11"], (case, md_files(b.bridge))
                assert b.snap()["items"][mid]["path"] == "MATH 1ZA3/Quiz 1.md", case


# MCT-003 AC101 run part — above 5000 files and folders, the run reads no note, writes no file,
# sends no override, makes no item, writes one log line and gives error True
def test_bridge_entry_limit_run():
    from sources import zennotes as zn

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:2])
        assert b.run().error is False
        user = b.bridge / "MATH 1ZA3" / "Mine.md"
        user.write_text("---\ntags: [task]\n---\nmy task\n")
        extra = b.bridge / "extra"
        extra.mkdir()
        count = sum(1 for _ in b.bridge.rglob("*"))
        for n in range(zn.MAX_ENTRIES - count):
            (extra / f"n{n:04d}.txt").write_bytes(b"")
        assert sum(1 for _ in b.bridge.rglob("*")) == zn.MAX_ENTRIES
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=11), BR_ITEMS[1], BR_ITEMS[3]])
        assert b.run().error is False  # exactly 5000 entries: no error
        (extra / "last.txt").write_bytes(b"")
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=12), BR_ITEMS[1], BR_ITEMS[3], BR_ITEMS[5]])
        before, snap = tree_state(b.bridge), b.snapshot.read_bytes()
        with record_callbacks() as cb, capture_log() as log, record_calls("read") as reads:
            result = b.run()
        assert result.error is True and result.written == [], result.written
        assert tree_state(b.bridge) == before and b.snapshot.read_bytes() == snap
        assert reads.calls == [] and cb.overrides == [] and cb.created == []
        assert len(log.records) == 1 and "5000" in log.text(), log.text()


# ---- Plan MCT-003 Step 12: the run after each sync, and server.py --zennotes ----------------------

def cli_bridge(argv, db, sync=no_sync):
    """Call cli(argv, db, sync). An argparse SystemExit (for example an unknown flag) becomes an
    AssertionError, because the runner catches Exception only. Give (exit status, standard output)."""
    try:
        return cli(argv, db, sync)
    except SystemExit as e:
        raise AssertionError(f"server.main({argv}) raised SystemExit({e.code})") from None


class fake_bridge:
    """A replacement for server.run_bridge while the block runs. It records the db argument of each
    call in self.calls and, when lock is given, lock_free(lock) at the time of the call in self.free.
    Then it gives result(), or raises when result() raises. self.called is set after each call."""

    def __init__(self, lock=None, result=lambda: None, before=None):
        self.lock, self.result, self.before = lock, result, before
        self.calls, self.free, self.called = [], [], threading.Event()

    def __enter__(self):
        import server

        def run(db, accept=False):
            self.calls.append(str(db))
            if self.lock is not None:
                self.free.append(lock_free(self.lock))
            if self.before is not None:
                self.before()
            try:
                return self.result()
            finally:
                self.called.set()
        self.replace = replace_attr(server, "run_bridge", run)
        self.replace.__enter__()
        return self

    def __exit__(self, *exc):
        self.replace.__exit__(*exc)


def error_result():
    from sources import zennotes as zn

    result = zn.Result()
    result.error = True
    return result


def ok_status_sync(statuses=None):
    """A replacement for server.run_sync that stores a status-only row for each source in db."""
    import server

    statuses = dict(statuses or ALL_OK)

    def run(db, *a, **kw):
        for source, status in statuses.items():
            server.ingest(str(db), {"source": source, "status": status, "items": []})
        return dict(statuses)
    return run


def db_statuses(db):
    c = sqlite3.connect(db)
    try:
        return dict(c.execute("SELECT source, status FROM status"))
    finally:
        c.close()


# MCT-003 AC38 timer and POST /api/sync part, AC47 — the bridge runs after the sync, while the sync
# still holds sync.lock, and the lock is free after the run
def test_bridge_after_sync_holds_lock():
    fake = FakeSync()
    with InProcess(sync=fake) as s:
        order = []
        with fake_bridge(s.srv.lock_path, before=lambda: order.append(fake.done.is_set())) as br:
            assert post_sync(s)[0] == 202
            assert br.called.wait(5), "no bridge run after POST /api/sync"
            wait_until(lambda: lock_free(s.srv.lock_path), what="the release of the sync lock")
            assert br.calls == [str(s.db)] and br.free == [False] and order == [True], (br.calls, br.free, order)
            br.called.clear()
            assert timer_ticks(s, period=60, count=1) == [True]
            assert br.called.wait(5), "no bridge run after a timer sync"
            wait_until(lambda: lock_free(s.srv.lock_path), what="the release of the sync lock")
            assert len(fake.calls) == 2 and br.free == [False, False] and order == [True, True], (br.free, order)


# MCT-003 AC38 CLI part, AC47 — server.py --sync runs the bridge after the sync and before it releases
# sync.lock; the real run writes the notes
def test_cli_sync_runs_bridge():
    with local_zone("EST5"), bridge_env() as b:
        lock = str(b.base / "state" / "mactrack" / "sync.lock")
        synced, calls = [], []
        with fake_bridge(lock, before=lambda: synced.append(len(calls))) as br:
            code, out = cli_bridge(["--sync"], b.db, fake_sync(ALL_OK, calls))
        assert (code, lines(out)) == (0, ALL_OK_LINES), (code, out)
        assert br.calls == [str(b.db)] and br.free == [False] and synced == [1], (br.calls, br.free, synced)
        assert lock_free(lock), "the lock was not free after the run"
        # The real run: the notes come from the database.
        b.ingest("avenue", BR_ITEMS[:2])
        with capture_log():
            assert cli_bridge(["--sync"], b.db, fake_sync(ALL_OK))[0] == 0
        assert md_files(b.bridge) == ["MATH 1ZA3/Assignment 1.md", "MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"], \
            md_files(b.bridge)
        assert b.snapshot.is_file() and lock_free(lock)


# MCT-003 AC48 — after a sync with the status `error` or `login needed`, and after a sync that
# raised, the run writes the notes from the data in the database
def test_bridge_after_failed_sync():
    for statuses in ({"avenue": "error", "crowdmark": "ok", "childsmath": "ok"},
                     {"avenue": "ok", "crowdmark": "login needed", "childsmath": "error"}):
        with local_zone("EST5"), bridge_env() as b:
            b.ingest("avenue", BR_ITEMS[:1])
            with capture_log():
                code, out = cli_bridge(["--sync"], b.db, fake_sync(statuses))
            assert code == 1 and "ok" in out, (code, out)
            assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"], (statuses, md_files(b.bridge))

    def raises(*a, **kw):
        raise RuntimeError("fake sync failure")
    # server.py --sync: the exception goes on after the run, and the lock is free.
    with local_zone("EST5"), bridge_env() as b:
        lock = str(b.base / "state" / "mactrack" / "sync.lock")
        b.ingest("avenue", BR_ITEMS[:1])
        try:
            with capture_log():
                cli_bridge(["--sync"], b.db, raises)
            raise AssertionError("the sync error was lost")
        except RuntimeError as e:
            assert "fake sync failure" in str(e), e
        assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"], md_files(b.bridge)
        assert lock_free(lock)
    # The timer and POST /api/sync: a sync that raises.
    with local_zone("EST5"), bridge_env() as b:
        def sync():
            raises()
        with InProcess(sync=sync) as s, capture_log() as log:
            import server

            server.ingest(str(s.db), {"source": "avenue", "status": "ok", "items": BR_ITEMS[:1]})
            assert post_sync(s)[0] == 202
            wait_until(lambda: md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"],
                       what="the notes after a failed sync")
            wait_until(lambda: lock_free(s.srv.lock_path), what="the release of the sync lock")
        assert log_lines(log, "sync failed: RuntimeError"), log.text()


# MCT-003 AC49 — a run with an error does not change the sync status `ok` or the exit status 0 of
# server.py --sync; the error goes only to the log
def test_bridge_error_keeps_sync_ok():
    def raises():
        raise RuntimeError("fake bridge failure")
    for result in (error_result, raises):
        with bridge_env() as b:
            with fake_bridge(result=result) as br, capture_log():
                code, out = cli_bridge(["--sync"], b.db, ok_status_sync())
            assert (code, lines(out)) == (0, ALL_OK_LINES), (code, out)
            assert br.calls == [str(b.db)] and db_statuses(b.db) == ALL_OK, db_statuses(b.db)
    # The real run with a bad bridge folder value.
    with bridge_env(folder="../outside") as b:
        b.ingest("avenue", BR_ITEMS[:1])
        with capture_log() as log:
            code, out = cli_bridge(["--sync"], b.db, ok_status_sync())
        assert (code, lines(out)) == (0, ALL_OK_LINES), (code, out)
        assert db_statuses(b.db) == ALL_OK and len(log.records) == 1, log.text()
    # The timer and POST /api/sync.
    with fake_bridge(result=raises) as br, capture_log() as log:
        fake = FakeSync()
        with InProcess(sync=fake) as s:
            fake.db = s.db
            assert post_sync(s)[0] == 202
            assert br.called.wait(5)
            wait_until(lambda: lock_free(s.srv.lock_path), what="the release of the sync lock")
            assert {k: v["status"] for k, v in get_status(s).items()} == ALL_OK, get_status(s)
    assert log_lines(log, "RuntimeError") and "fake bridge failure" not in log.text(), log.text()


# MCT-003 AC41 — a run with an error writes no token value and no cookie value into the log
def test_bridge_error_log_safe():
    secret = "access_token=fake-t1 session=fake-c1 cookie fake-c2"

    def fail(args):
        raise OSError(5, secret)
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:2])
        with capture_log() as log, record_calls("replace", fail=fail):
            code, out = cli_bridge(["--zennotes"], b.db)
        assert (code, out) == (1, ""), (code, out)
        assert log.records, "the write error was not logged"
        assert "fake-" not in log.text() and "token" not in log.text(), log.text()

        def raises():
            raise ValueError(secret)
        for argv, sync in ((["--zennotes"], no_sync), (["--sync"], ok_status_sync())):
            with fake_bridge(result=raises), capture_log() as log:
                cli_bridge(argv, b.db, sync)
            assert log_lines(log, "ValueError"), (argv, log.text())
            assert "fake-" not in log.text() and "token" not in log.text(), (argv, log.text())


# MCT-003 AC39, AC44, AC101 exit-status part — server.py --zennotes does one run and no sync, and
# gives 0 for a run with no error, and 1 for a write error or more than 5000 entries
def test_cli_zennotes_run():
    import server
    from sources import zennotes as zn

    real = server.run_bridge
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:2])
        with fake_bridge(result=lambda: real(b.db)) as br, capture_log():
            assert cli_bridge(["--zennotes"], b.db) == (0, "")
        assert br.calls == [str(b.db)]
        assert md_files(b.bridge) == ["MATH 1ZA3/Assignment 1.md", "MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"]
        assert set(db_statuses(b.db)) == {"avenue"}, "the run made a sync"
        with capture_log():
            assert cli_bridge(["--zennotes"], b.db) == (0, "")  # a run with no change

        def fail(args):
            raise OSError(5, "fake write error")
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=11), BR_ITEMS[1]])
        with capture_log(), record_calls("replace", fail=fail):
            assert cli_bridge(["--zennotes"], b.db)[0] == 1
        with capture_log():
            assert cli_bridge(["--zennotes"], b.db) == (0, "")
        assert note_fields(b.bridge / "MATH 1ZA3" / "Quiz 1.md")["weight"] == ["11"]

        extra = b.bridge / "extra"
        extra.mkdir()
        count = sum(1 for _ in b.bridge.rglob("*"))
        for n in range(zn.MAX_ENTRIES + 1 - count):
            (extra / f"n{n:04d}.txt").write_bytes(b"")
        with capture_log() as log:
            assert cli_bridge(["--zennotes"], b.db)[0] == 1
        assert "5000" in log.text(), log.text()


# MCT-003 AC43 — with no MACTRACK_VAULT, server.py --zennotes writes exactly one log line, opens no
# file, makes no zennotes.json and gives 1
def test_cli_zennotes_no_vault():
    d = Path(tempfile.mkdtemp(dir=TEST_HOME))
    try:
        with env(MACTRACK_VAULT=None, XDG_STATE_HOME=str(d / "state")), capture_log() as log, \
                record_calls("open") as opens, record_calls("mkdir") as mkdirs, record_calls("scandir") as scans:
            code, out = cli_bridge(["--zennotes"], d / "tracker.db")
        assert (code, out) == (1, ""), (code, out)
        assert len(log.records) == 1 and "MACTRACK_VAULT" in log.text(), log.text()
        assert opens.calls == [] and mkdirs.calls == [] and scans.calls == [], (opens.calls, mkdirs.calls)
        assert sorted(os.listdir(d)) == [], os.listdir(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # Another process: the copy of server.py gets no MACTRACK_VAULT.
    d, env_ = cli_copy()
    try:
        assert "MACTRACK_VAULT" not in env_
        p = subprocess.run([sys.executable, "server.py", "--zennotes"], cwd=d, env=env_, capture_output=True,
                           text=True, timeout=30)
        assert (p.returncode, p.stdout) == (1, ""), (p.returncode, p.stdout, p.stderr)
        assert len(p.stderr.splitlines()) == 1 and "MACTRACK_VAULT" in p.stderr, p.stderr
        assert not (d / "state" / "mactrack" / "zennotes.json").exists() and not (d / "tracker.db").exists()
    finally:
        shutil.rmtree(d, ignore_errors=True)


# MCT-003 AC45 — when another holder has sync.lock, server.py --zennotes prints `sync already
# running`, writes no note and gives 1
def test_cli_zennotes_lock_held():
    import server

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        fd = held_lock(b.base / "state")
        try:
            with fake_bridge() as br:
                code, out = cli_bridge(["--zennotes"], b.db)
        finally:
            server.release_lock(fd)
        assert (code, out) == (1, "sync already running\n"), (code, out)
        assert br.calls == [] and not b.bridge.exists() and not b.snapshot.exists()
        with capture_log():
            assert cli_bridge(["--zennotes"], b.db) == (0, "")  # after the release, the run starts
        assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"]


# MCT-003 AC47 CLI part — server.py --zennotes holds sync.lock during the run, and releases it after
# the run, also after an exception
def test_cli_zennotes_holds_lock():
    from sources import zennotes as zn

    def raises():
        raise RuntimeError("fake bridge failure")
    with bridge_env() as b:
        lock = str(b.base / "state" / "mactrack" / "sync.lock")
        # A run that gives None did nothing (the vault went away after the check): the status is 1.
        for result, status in ((zn.Result, 0), (error_result, 1), (raises, 1), (lambda: None, 1)):
            with fake_bridge(lock, result=result) as br, capture_log() as log:
                assert cli_bridge(["--zennotes"], b.db) == (status, ""), result
            assert br.calls == [str(b.db)] and br.free == [False] and lock_free(lock), (result, br.free)
            assert "fake bridge failure" not in log.text(), log.text()


# ---- MCT-003 Step 13: edits of `status` and `weight` from the vault ----------------------------------

def db_overrides(b, item_id):
    """Give the `overridden` object of the row item_id in the database of bridge_env() b."""
    c = sqlite3.connect(b.db)
    try:
        return json.loads(c.execute("SELECT overridden FROM items WHERE id = ?", (item_id,)).fetchone()[0] or "{}")
    finally:
        c.close()


def view_item(b, item_id):
    """Give the item item_id of course_view() for the database of bridge_env() b."""
    import server

    return next(i for i in server.course_view(str(b.db))["items"] if i["id"] == item_id)


def all_overrides(b):
    """Give {id: overridden} for each row in the database of bridge_env() b that has an override."""
    c = sqlite3.connect(b.db)
    try:
        rows_ = c.execute("SELECT id, overridden FROM items").fetchall()
    finally:
        c.close()
    return {i: json.loads(o) for i, o in rows_ if o and json.loads(o)}


OVERRIDE_LINE = "override from the vault"
BR_TASKS = [{"source_id": f"k{n}", "course": BR_COURSE, "title": f"Task {n}"} for n in range(1, 7)]


def task_note(b, n):
    return b.bridge / "MATH 1ZA3" / f"Task {n}.md"


# MCT-003 AC93 — an override with an origin records it next to `value` and `at`; an override from
# POST /api/items/<id> has no `origin` key; merged_items() reads the value as before
def test_override_origin():
    import server

    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:1])
        rid = b.ids()["k1"]
        assert server.set_override(str(b.db), rid, {"done": True, "weight": 4}, origin="zennotes") is True
        o = db_overrides(b, rid)
        assert set(o) == {"done", "weight"}, o
        for entry in o.values():
            assert set(entry) == {"value", "at", "origin"} and entry["origin"] == "zennotes", o
            datetime.fromisoformat(entry["at"])
        it = view_item(b, rid)
        assert it["done"] is True and it["weight"] == 4, it
        # With no origin, the entry has `value` and `at` only.
        assert server.set_override(str(b.db), rid, {"weight": 5}) is True
        o = db_overrides(b, rid)
        assert set(o["weight"]) == {"value", "at"} and o["weight"]["value"] == 5, o
        assert o["done"]["origin"] == "zennotes", o
        assert server.set_override(str(b.db), rid + 1000, {"weight": 5}, origin="zennotes") is False
    with InProcess() as s:
        ingest_ok(s, "avenue", [item("1")])
        rid = get_items(s)[0]["id"]
        override_ok(s, rid, {"weight": 5, "done": True})
        o = overrides_of(get_items(s)[0])
        assert all(set(e) == {"value", "at"} for e in o.values()) and set(o) == {"weight", "done"}, o


# MCT-003 AC22, AC65 — each finished zn status in a task note of a not-done item gives a `done`
# override with the value true and the origin `zennotes`; the note keeps the user status
def test_bridge_edit_status_done():
    values = ("done", "complete", "completed", "x", "cancelled", "canceled")
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS)
        assert b.run().error is False
        ids = b.ids()
        lines = []
        # Two runs, because one run sends at most 5 vault edits (AC91).
        for part in (range(1, 6), range(6, 7)):
            for n in part:
                assert note_fields(task_note(b, n))["status"] == ["open"]
                edit_note(task_note(b, n), status=values[n - 1])
            with capture_log() as log:
                assert b.run().error is False
            lines += log_lines(log, OVERRIDE_LINE)
        for n, value in enumerate(values, 1):
            rid = ids[f"k{n}"]
            o = db_overrides(b, rid)
            assert set(o) == {"done"} and o["done"]["value"] is True and o["done"]["origin"] == "zennotes", (value, o)
            assert view_item(b, rid)["done"] is True, value
            assert note_fields(task_note(b, n))["status"] == [value], value
        assert len(lines) == 6, lines


# MCT-003 AC117 — the bridge reads `status` in lower case, as zn does: `Done` and `CANCELLED` give
# `done` true, `In-Progress` after `done` gives `done` false, and `In-Progress` of a not-done item
# is no edit; the notes keep the user values
def test_bridge_edit_status_case():
    with bridge_env() as b:
        b.ingest("avenue", [BR_TASKS[0], BR_TASKS[1], dict(BR_TASKS[2], done=True), BR_TASKS[3]])
        assert b.run().error is False
        ids = b.ids()
        assert note_fields(task_note(b, 3))["status"] == ["done"]
        edits = ("Done", "CANCELLED", "In-Progress", "In-Progress")
        for n, value in enumerate(edits, 1):
            edit_note(task_note(b, n), status=value)
        assert b.run().error is False
        want = (True, True, False, None)
        for n, (value, done) in enumerate(zip(edits, want), 1):
            o = db_overrides(b, ids[f"k{n}"])
            if done is None:
                assert o == {}, (value, o)
            else:
                assert o["done"]["value"] is done and o["done"]["origin"] == "zennotes", (value, o)
                assert view_item(b, ids[f"k{n}"])["done"] is done, value
            assert note_fields(task_note(b, n))["status"] == [value], value
        # The next run sends nothing and writes nothing.
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [], cb.overrides


# MCT-003 AC23 — `open` or `in-progress` in the task note of a done item (with no mark) gives a
# `done` override with the value false; a change between two statuses that are not finished is no
# edit
def test_bridge_edit_status_open():
    with bridge_env() as b:
        b.ingest("avenue", [dict(BR_TASKS[0], done=True), dict(BR_TASKS[1], done=True), BR_TASKS[2]])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 1), status="open")
        edit_note(task_note(b, 2), status="in-progress")
        edit_note(task_note(b, 3), status="in-progress")
        with capture_log() as log:
            assert b.run().error is False
        for n in (1, 2):
            o = db_overrides(b, ids[f"k{n}"])
            assert set(o) == {"done"} and o["done"]["value"] is False and o["done"]["origin"] == "zennotes", o
            assert view_item(b, ids[f"k{n}"])["done"] is False
        assert db_overrides(b, ids["k3"]) == {}
        assert [note_fields(task_note(b, n))["status"] for n in (1, 2, 3)] == [["open"], ["in-progress"], ["in-progress"]]
        assert len(log_lines(log, OVERRIDE_LINE)) == 2, log.text()
        # A status that is not finished, after a status that is not finished, is no edit.
        edit_note(task_note(b, 1), status="in-progress")
        with record_callbacks() as cb:
            assert b.run().error is False
        assert cb.overrides == [] and note_fields(task_note(b, 1))["status"] == ["in-progress"], cb.overrides


# MCT-003 AC24, AC25 — a user status stays while the MACTrack `done` value does not change; when the
# item becomes done in MACTrack, the note gets `status: done`
def test_bridge_status_kept():
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:2])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 1), status="cancelled")
        edit_note(task_note(b, 2), status="in-progress")
        assert b.run().error is False
        assert db_overrides(b, ids["k1"])["done"]["value"] is True and db_overrides(b, ids["k2"]) == {}
        for _ in range(2):
            with record_callbacks() as cb:
                assert b.run().written == []
            assert cb.overrides == []
            assert note_fields(task_note(b, 1))["status"] == ["cancelled"]
            assert note_fields(task_note(b, 2))["status"] == ["in-progress"]
        # A sync that changes another key: the run writes the weights, and the statuses stay.
        b.ingest("avenue", [dict(BR_TASKS[0], weight=3), dict(BR_TASKS[1], weight=4)])
        assert b.run().error is False
        one, two = note_fields(task_note(b, 1)), note_fields(task_note(b, 2))
        assert (one["status"], one["weight"]) == (["cancelled"], ["3"]), one
        assert (two["status"], two["weight"]) == (["in-progress"], ["4"]), two
        # AC25: the item becomes done in MACTrack, and the note gets `status: done`.
        b.ingest("avenue", [dict(BR_TASKS[0], weight=3), dict(BR_TASKS[1], weight=4, done=True)])
        with record_callbacks() as cb:
            assert b.run().error is False
        assert cb.overrides == [], cb.overrides
        assert note_fields(task_note(b, 2))["status"] == ["done"]
        assert note_fields(task_note(b, 1))["status"] == ["cancelled"]


# MCT-003 AC26 — the task note of an item with a mark gets `status: done` again after the user sets
# another status, and MACTrack gets no `done` override
def test_bridge_mark_forces_done():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        rid = b.ids()["q1"]
        quiz = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
        assert note_fields(quiz)["status"] == ["done"]
        for value in ("open", "In-Progress"):
            edit_note(quiz, status=value)
            with capture_log() as log:
                assert b.run().error is False
            assert db_overrides(b, rid) == {} and view_item(b, rid)["done"] is True, value
            assert note_fields(quiz)["status"] == ["done"], value
            assert log_lines(log, OVERRIDE_LINE) == [], log.text()
        # A finished status other than `done` agrees with the mark: it stays, and nothing is sent.
        edit_note(quiz, status="cancelled")
        assert b.run().error is False
        assert db_overrides(b, rid) == {} and note_fields(quiz)["status"] == ["cancelled"]


# MCT-003 AC29 — a number in `weight` gives a `weight` override, also in an event note; a value that
# is not a number and a removed key give no override, and the note keeps its value until MACTrack
# changes
def test_bridge_edit_weight():
    from sources import zennotes as zn

    for text, want in (("7", 7), ("-1.5", -1.5), ("+2", 2), (".5", 0.5), ("3.", 3.0)):
        got = zn.read_number(text)
        assert got == want and type(got) is type(want), (text, got)
    for text in ("heavy", "", "1e3", "nan", "inf", "0x10", "1_000", "1,5", " 7", "1" * 400 + ".5", "9" * 5000, None):
        assert zn.read_number(text) is None, text
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        assert b.run().error is False
        ids = b.ids()
        folder = b.bridge / "MATH 1ZA3"
        edit_note(folder / "Homework 3.md", weight=7)
        edit_note(folder / "Assignment 1.md", weight=12.5)
        edit_note(folder / "Midterm 1.md", weight=20)
        edit_note(folder / "Lab 2.md", weight="heavy")
        edit_note(folder / "Reading reflection.md", remove=["weight"])
        edit_note(folder / "Test 1.md", weight=-1.5)
        with capture_log() as log:
            assert b.run().error is False
        sent = {"h1": 7, "a1": 12.5, "e1": 20, "t1": -1.5}
        got = all_overrides(b)
        assert set(got) == {ids[s] for s in sent}, got
        for sid, weight in sent.items():
            o = got[ids[sid]]
            assert set(o) == {"weight"} and o["weight"]["value"] == weight and o["weight"]["origin"] == "zennotes", (sid, o)
            assert view_item(b, ids[sid])["weight"] == weight, sid
        assert len(log_lines(log, OVERRIDE_LINE)) == 4, log.text()
        assert note_fields(folder / "Homework 3.md")["weight"] == ["7"]
        assert note_fields(folder / "Midterm 1.md")["weight"] == ["20"]
        assert note_fields(folder / "Lab 2.md")["weight"] == ["heavy"]
        assert "weight" not in note_fields(folder / "Reading reflection.md")
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [], cb.overrides
        # A MACTrack change of the weight goes into a note with a refused value.
        changed = {"l1": 6, "o1": 9}
        b.ingest("avenue", [dict(it, weight=changed.get(it["source_id"], it.get("weight"))) for it in BR_ITEMS])
        assert b.run().error is False
        assert note_fields(folder / "Lab 2.md")["weight"] == ["6"]
        assert note_fields(folder / "Reading reflection.md")["weight"] == ["9"]
        assert set(all_overrides(b)) == {ids[s] for s in sent}


# MCT-003 AC30 — an edit of an owned key gives no override, and the note has the MACTrack values
# again after the run; this is also true for a changed and for a removed `mactrack_id`
def test_bridge_owned_keys_no_override():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        quiz = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
        want = note_fields(quiz)
        cases = [({"mark": 1}, ()), ({"out_of": 99}, ()), ({"course": "OTHER 1000"}, ()), ({"kind": "lab"}, ()),
                 ({"url": "https://avenue.mcmaster.ca/other"}, ()), ({"mactrack_missing": True}, ()),
                 ({"mactrack_id": 999}, ()), ({}, ["mactrack_id"]), ({}, ["mark", "out_of", "url", "kind"])]
        for values, remove in cases:
            edit_note(quiz, remove=remove, **values)
            with capture_log() as log:
                assert b.run().error is False, values
            assert all_overrides(b) == {}, (values, remove)
            assert note_fields(quiz) == want, (values, remove, quiz.read_text())
            assert log_lines(log, OVERRIDE_LINE) == [] and md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md",
                                                                                    "MATH 1ZA3/Quiz 1.md"]


# MCT-003 AC31 — a user edit of a shared key and a different sync change of the same key: MACTrack
# has the user value as an override, and the note keeps it, also after a later sync
def test_bridge_user_wins_sync():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[5:6])
        assert b.run().error is False
        rid = b.ids()["h1"]
        note = b.bridge / "MATH 1ZA3" / "Homework 3.md"
        b.ingest("avenue", [dict(BR_ITEMS[5], weight=4)])
        edit_note(note, weight=6)
        assert b.run().error is False
        o = db_overrides(b, rid)
        assert o["weight"]["value"] == 6 and o["weight"]["origin"] == "zennotes", o
        assert view_item(b, rid)["weight"] == 6 and note_fields(note)["weight"] == ["6"]
        b.ingest("avenue", [dict(BR_ITEMS[5], weight=8)])
        assert b.run().error is False
        assert db_overrides(b, rid) == o and view_item(b, rid)["weight"] == 6
        assert note_fields(note)["weight"] == ["6"]


# MCT-003 AC32 — after a run that sent edits, a second run with no change sends no override and
# writes no file
def test_bridge_second_run_no_override():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        edit_note(folder / "Homework 3.md", status="Done", weight=3)
        edit_note(folder / "Lab 2.md", status="in-progress", weight=1)
        edit_note(folder / "Midterm 1.md", weight=25)
        assert b.run().error is False
        assert len(all_overrides(b)) == 3
        before, overrides = tree_state(b.bridge), all_overrides(b)
        for _ in range(2):
            with record_callbacks() as cb, capture_log() as log:
                result = b.run()
            assert result.error is False and result.written == [], result.written
            assert cb.overrides == [] and log_lines(log, OVERRIDE_LINE) == [], cb.overrides
            assert tree_state(b.bridge) == before
        assert all_overrides(b) == overrides


# MCT-003 AC34 — the run sends all edits to set_override() in process before it writes a note, with
# no HTTP request; an exception from set_override() stops the run before the first write, and the
# next run sends the edits
def test_bridge_edits_before_writes():
    import server
    from sources import zennotes as zn

    def no_http(*a, **kw):
        raise AssertionError("an HTTP request")
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:3])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 1), status="done")
        edit_note(task_note(b, 3), weight=3)
        b.ingest("avenue", [dict(BR_TASKS[0], weight=1), BR_TASKS[1], dict(BR_TASKS[2], title="Task 3b")])
        events = []
        real_override, real_write = server.set_override, zn.write_atomic

        def override(*a, **kw):
            events.append(("override", a[1]))
            return real_override(*a, **kw)

        def write(dir_fd, name, *a, **kw):
            events.append(("write", name))
            return real_write(dir_fd, name, *a, **kw)
        with replace_attr(server, "set_override", override), replace_attr(zn, "write_atomic", write), \
                replace_attr(urllib.request, "urlopen", no_http):
            assert b.run().error is False
        assert events[:2] == [("override", ids["k1"]), ("override", ids["k3"])], events
        assert {e[0] for e in events[2:]} == {"write"} and len(events) > 2, events
        one, three = note_fields(task_note(b, 1)), note_fields(task_note(b, 3))
        assert (one["status"], one["weight"]) == (["done"], ["1"]), one
        assert (three["weight"], three["title"]) == (["3"], ["Task 3b"]), three
        assert db_overrides(b, ids["k1"])["done"]["value"] is True and db_overrides(b, ids["k3"])["weight"]["value"] == 3

        # An exception from set_override(): no note and no snapshot changes, the log has the type only.
        edit_note(task_note(b, 2), status="done")
        b.ingest("avenue", [dict(BR_TASKS[0], weight=1), dict(BR_TASKS[1], weight=5), dict(BR_TASKS[2], title="Task 3b")])
        before, snap = tree_state(b.bridge), b.snapshot.read_bytes()

        def fails(*a, **kw):
            raise RuntimeError("fake-secret-text")
        with replace_attr(server, "set_override", fails), capture_log() as log:
            result = b.run()
        assert result.error is True and result.written == [], result.written
        assert tree_state(b.bridge) == before and b.snapshot.read_bytes() == snap
        assert "fake-secret-text" not in log.text() and "RuntimeError" in log.text(), log.text()
        assert db_overrides(b, ids["k2"]) == {}
        assert b.run().error is False
        assert db_overrides(b, ids["k2"])["done"]["value"] is True
        two = note_fields(task_note(b, 2))
        assert (two["status"], two["weight"]) == (["done"], ["5"]), two


# MCT-003 AC60, AC76 override part — a title that the user changed gives no `title` override, also
# when the MACTrack title changes
def test_bridge_title_edit_not_sent():
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:1])
        assert b.run().error is False
        rid = b.ids()["k1"]
        edit_note(task_note(b, 1), title="My own title")
        for title in ("Task 1", "Task 1 (new)"):
            b.ingest("avenue", [dict(BR_TASKS[0], title=title)])
            with capture_log() as log:
                assert b.run().error is False
            assert db_overrides(b, rid) == {} and view_item(b, rid)["title"] == title, title
            assert note_fields(task_note(b, 1))["title"] == ["My own title"]
            assert log_lines(log, OVERRIDE_LINE) == [], log.text()


# MCT-003 AC18 run part, AC87 item 3 — the titles of AC87: the note has the title with the changes
# of AC82 and AC86 only and no other new key; the next run sends no override and writes no file
def test_bridge_odd_titles_no_override():
    from sources import frontmatter as fm

    titles = ["line\nbreak", "---", "a: b", "a # b", "#x", '"', "\\", "'", " lead", "trail ", "[a]", "{a}",
              "- x", "&x", "*x", "!x", "|x", ">x", "%x", "@x", '"x"', "'x'", 'it\'s "x"', "a\\b's", "[[Note]]",
              "esc\x1bx", "nel\x85x", "ls x", "true", "123", ""]
    items = [{"source_id": f"o{n}", "course": BR_COURSE, "title": t} for n, t in enumerate(titles)]
    with bridge_env() as b:
        b.ingest("avenue", items)
        assert b.run().error is False
        ids = b.ids()
        snap = b.snap()["items"]
        for n, title in enumerate(titles):
            path = b.bridge / snap[str(ids[f"o{n}"])]["path"]
            fields = note_fields(path)
            assert fields["title"] == [fm.clean(title)] and "[[" not in fields["title"][0], (title, fields)
            assert set(fields) == {"tags", "status", "mactrack_id", "title", "course", "kind"}, (title, fields)
        before = tree_state(b.bridge)
        with capture_log() as log:
            result = b.run()
        assert result.error is False and result.written == [], result.written
        assert tree_state(b.bridge) == before and all_overrides(b) == {}
        assert log_lines(log, OVERRIDE_LINE) == [], log.text()


# MCT-003 AC94 — one log line for each override from the vault, with the `mactrack_id` and the key
# name, and with no value; a run with no override writes no such line
def test_bridge_override_log():
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:3])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 1), status="Completed", weight=47)
        edit_note(task_note(b, 2), weight=7.25)
        edit_note(task_note(b, 3), status="in-progress")
        with capture_log() as log:
            assert b.run().error is False
        lines = log_lines(log, OVERRIDE_LINE)
        assert sorted(lines) == sorted([
            f"zennotes: override from the vault: item {ids['k1']}, key status",
            f"zennotes: override from the vault: item {ids['k1']}, key weight",
            f"zennotes: override from the vault: item {ids['k2']}, key weight"]), lines
        for value in ("Completed", "47", "7.25", "in-progress", "True"):
            assert value not in log.text(), (value, log.text())
        with capture_log() as log:
            assert b.run().error is False
        assert log_lines(log, OVERRIDE_LINE) == [], log.text()


DUE_REFUSED = "no due override"
BR_DUES = [dict(t, due=d) for t, d in zip(BR_TASKS, (
    "2026-12-01T23:59:00-05:00", "2026-12-02", "2026-12-04T09:30:00-05:00", "2026-12-05", None, None))]
BR_EVENTS = [{"source_id": f"x{n}", "course": BR_COURSE, "title": f"Exam {n}", "due": d}
             for n, d in ((1, "2026-12-07T19:00:00-05:00"), (2, "2026-12-08"), (3, "2026-12-09T09:00:00-05:00"),
                          (4, "2026-12-10"))]


def event_note(b, n):
    return b.bridge / "MATH 1ZA3" / f"Exam {n}.md"


def due_override(b, item_id):
    """Give the `due` entry of the overrides of the row item_id, after a check of its origin."""
    o = db_overrides(b, item_id)
    assert set(o) == {"due"} and o["due"]["origin"] == "zennotes", o
    return o["due"]["value"]


def no_fence(path):
    """Remove the end fence of the frontmatter of a note, as a short read of the note can show it."""
    p = Path(path)
    lines_ = p.read_text(encoding="utf-8").split("\n")
    end = lines_.index("---", 1)
    p.write_text("\n".join(lines_[:end] + lines_[end + 1:]), encoding="utf-8")


# MCT-003 AC27 — a date and time in `due` gives a `due` override that parse_due() reads as that local
# time, also on the two sides of a DST change; a date gives the date; the note keeps the user value,
# and the next run sends nothing and writes nothing
def test_bridge_edit_due():
    import server

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_DUES[:3])
        assert b.run().error is False
        ids = b.ids()
        assert note_fields(task_note(b, 1))["due"] == ["2026-12-01T23:59"]
        edit_note(task_note(b, 1), due="2026-12-03T09:00")
        edit_note(task_note(b, 2), due="2026-12-03")
        with capture_log() as log:
            assert b.run().error is False
        assert due_override(b, ids["k1"]) == "2026-12-03T09:00"
        got = server.parse_due(view_item(b, ids["k1"])["due"])
        assert got == datetime(2026, 12, 3, 9, 0).astimezone() and got.utcoffset() == timedelta(hours=-5), got
        assert due_override(b, ids["k2"]) == "2026-12-03" and view_item(b, ids["k2"])["due"] == "2026-12-03"
        assert db_overrides(b, ids["k3"]) == {}
        assert note_fields(task_note(b, 1))["due"] == ["2026-12-03T09:00"]
        assert note_fields(task_note(b, 2))["due"] == ["2026-12-03"]
        assert sorted(log_lines(log, OVERRIDE_LINE)) == sorted(
            f"zennotes: override from the vault: item {ids[k]}, key due" for k in ("k1", "k2")), log.text()
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [], cb.overrides
    # A zone with DST: a summer time and a winter time each stay the local time of the note.
    with local_zone("EST5EDT,M3.2.0,M11.1.0"), bridge_env() as b:
        b.ingest("avenue", [dict(BR_TASKS[0], due="2026-07-01T13:00:00+00:00"),
                            dict(BR_TASKS[1], due="2026-10-30T13:00:00+00:00")])
        assert b.run().error is False
        ids = b.ids()
        assert note_fields(task_note(b, 1))["due"] == ["2026-07-01T09:00"]
        assert note_fields(task_note(b, 2))["due"] == ["2026-10-30T09:00"]
        edit_note(task_note(b, 1), due="2026-07-01T10:00")
        edit_note(task_note(b, 2), due="2026-11-02T10:00")
        assert b.run().error is False
        for n, offset, want in ((1, -4, datetime(2026, 7, 1, 10, 0)), (2, -5, datetime(2026, 11, 2, 10, 0))):
            got = server.parse_due(due_override(b, ids[f"k{n}"]))
            assert got.replace(tzinfo=None) == want and got.utcoffset() == timedelta(hours=offset), got
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [], cb.overrides
        assert note_fields(task_note(b, 2))["due"] == ["2026-11-02T10:00"]


# MCT-003 AC28 — a date with a start time, or a date only, in `when` of an event note gives a `due`
# override with that date and time; the note stays an event note with the user value
def test_bridge_edit_when():
    import server

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_EVENTS[:3])
        assert b.run().error is False
        ids = b.ids()
        assert note_fields(event_note(b, 1))["when"] == ["2026-12-07T19:00"]
        edit_note(event_note(b, 1), when="2026-12-10T18:30")
        edit_note(event_note(b, 2), when="2026-12-11")
        with capture_log() as log:
            assert b.run().error is False
        assert due_override(b, ids["x1"]) == "2026-12-10T18:30"
        got = server.parse_due(view_item(b, ids["x1"])["due"])
        assert got == datetime(2026, 12, 10, 18, 30).astimezone(), got
        assert due_override(b, ids["x2"]) == "2026-12-11"
        assert db_overrides(b, ids["x3"]) == {}
        for n, value in ((1, "2026-12-10T18:30"), (2, "2026-12-11")):
            fields = note_fields(event_note(b, n))
            assert fields["when"] == [value] and fields["page-type"] == ["event"] and "due" not in fields, fields
        assert len(log_lines(log, OVERRIDE_LINE)) == 2 and log_lines(log, "key when"), log.text()
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [], cb.overrides


# MCT-003 AC67 — a time range gives its start time; a `when` range of days gives its first date, with
# its start time when it has one; the note keeps the range, and the next run sends nothing
def test_bridge_due_ranges():
    from sources import zennotes as zn

    cases = (
        ("2026-12-03", "due", "2026-12-03"),
        ("2026-12-03T09:00", "due", "2026-12-03T09:00"),
        ("2026-12-03T09:00-10:00", "due", "2026-12-03T09:00"),
        ("2026-12-03T09:00-10:00", "when", "2026-12-03T09:00"),
        ("2026-12-03/2026-12-05", "when", "2026-12-03"),
        ("2026-12-03T22:00/2026-12-04T02:00", "when", "2026-12-03T22:00"),
        ("2026-12-03/2026-12-03", "when", "2026-12-03"),
        # zn reads a `due` range of days as its date with no time, and as a value that is not
        # correct: the bridge does not read it.
        ("2026-12-03/2026-12-05", "due", None),
        ("2026-12-03T10:00-09:00", "due", None),
        ("2026-12-03T10:00-10:00", "when", None),
        ("2026-12-05/2026-12-03", "when", None),
        ("2026-12-03T09:00/2026-12-04", "when", None),
        ("2026-12-03T09:00/2026-12-03T08:00", "when", None),
        ("2026-12-03T09:00/2026-12-04T10:00-11:00", "when", None),
        ("2026-12-03..2026-12-05", "when", None),
        ("2026-12-03T25:00", "due", None),
        ("2026-12-03T9:00", "due", None),
        ("2026-12-03 09:00", "due", None),
        ("2026-02-30", "due", None),
        ("tomorrow", "when", None),
        ("", "due", None),
        (None, "due", None),
    )
    for value, key, want in cases:
        assert zn.read_due(value, key) == want, (value, key, zn.read_due(value, key))
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_DUES[:1] + BR_EVENTS[:3])
        assert b.run().error is False
        ids = b.ids()
        edits = {task_note(b, 1): ("due", "2026-12-03T09:00-10:00", "k1", "2026-12-03T09:00"),
                 event_note(b, 1): ("when", "2026-12-03T09:00-10:00", "x1", "2026-12-03T09:00"),
                 event_note(b, 2): ("when", "2026-12-03/2026-12-05", "x2", "2026-12-03"),
                 event_note(b, 3): ("when", "2026-12-03T22:00/2026-12-04T02:00", "x3", "2026-12-03T22:00")}
        for path, (key, value, _, _) in edits.items():
            edit_note(path, **{key: value})
        assert b.run().error is False
        for path, (key, value, sid, want) in edits.items():
            assert due_override(b, ids[sid]) == want, sid
            assert note_fields(path)[key] == [value], path
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [], cb.overrides


# MCT-003 AC68, R8 — a removed `due` or `when` key gives a `due` override of null only when the
# frontmatter has its end fence and the keys `mactrack_id`, `course` and `kind`; else no override,
# one log line with the relative path, and the note gets the MACTrack due again
def test_bridge_due_removed():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_DUES[:4] + BR_EVENTS[:1])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 1), remove=["due"])
        edit_note(task_note(b, 2), remove=["due", "kind"])
        edit_note(task_note(b, 3), remove=["due", "mactrack_id"])
        edit_note(task_note(b, 4), remove=["due"])
        no_fence(task_note(b, 4))
        no_fence_text = task_note(b, 4).read_bytes()
        edit_note(event_note(b, 1), remove=["when"])
        with capture_log() as log:
            assert b.run().error is False
        assert due_override(b, ids["k1"]) is None and view_item(b, ids["k1"])["due"] is None
        assert due_override(b, ids["x1"]) is None and view_item(b, ids["x1"])["due"] is None
        assert "due" not in note_fields(task_note(b, 1))
        for sid in ("k2", "k3", "k4"):
            assert db_overrides(b, ids[sid]) == {}, sid
        lines_ = log_lines(log, DUE_REFUSED)
        assert len(lines_) == 3, log.text()
        for n in (2, 3, 4):
            assert len([line for line in lines_ if f"'MATH 1ZA3/Task {n}.md'" in line]) == 1, (n, lines_)
        # The note with no `kind` gets `kind` and the MACTrack due again. The note with no end fence
        # stays byte for byte.
        two = note_fields(task_note(b, 2))
        assert two["due"] == ["2026-12-02"] and two["kind"] == ["other"], two
        assert task_note(b, 4).read_bytes() == no_fence_text
        # The note with no `mactrack_id` is still the note of its snapshot path: it gets its
        # `mactrack_id` and its due again (AC30).
        three = note_fields(task_note(b, 3))
        assert three["due"] == ["2026-12-04T09:30"] and three["mactrack_id"] == [str(ids["k3"])], three
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().error is False
        assert cb.overrides == [] and "due" not in note_fields(task_note(b, 1)), cb.overrides
        assert len(log_lines(log, DUE_REFUSED)) == 1 and "Task 4.md" in log_lines(log, DUE_REFUSED)[0], log.text()


# MCT-003 AC66, A7 — a `due` or `when` value that MACTrack cannot read gives no override and one
# log line with the `mactrack_id` and no value in the first run, and no line in the second run; the
# note keeps the value until the MACTrack due changes
def test_bridge_bad_due_value():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_DUES[:2] + BR_EVENTS[:1])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 1), due="tomorrow")
        edit_note(event_note(b, 1), when="2026-12-07T19:00..21:00")
        with capture_log() as log:
            assert b.run().error is False
        assert all_overrides(b) == {}
        lines_ = log_lines(log, DUE_REFUSED)
        assert sorted(lines_) == sorted([
            f"zennotes: no due override from item {ids['k1']}, key due: a value that MACTrack cannot read",
            f"zennotes: no due override from item {ids['x1']}, key when: a value that MACTrack cannot read"]), lines_
        assert "tomorrow" not in log.text() and "21:00" not in log.text(), log.text()
        assert note_fields(task_note(b, 1))["due"] == ["tomorrow"]
        assert note_fields(event_note(b, 1))["when"] == ["2026-12-07T19:00..21:00"]
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().written == []
        assert cb.overrides == [] and log_lines(log, DUE_REFUSED) == [], log.text()
        # A7: a MACTrack due change goes into the note.
        b.ingest("avenue", [dict(BR_DUES[0], due="2026-12-06")] + BR_DUES[1:2] + BR_EVENTS[:1])
        with record_callbacks() as cb:
            assert b.run().error is False
        assert cb.overrides == [] and note_fields(task_note(b, 1))["due"] == ["2026-12-06"]
        assert note_fields(event_note(b, 1))["when"] == ["2026-12-07T19:00..21:00"]


# MCT-003 AC33, AC69, AC70 — a note with `repeat` sends no `due` edit (with one log line that names
# the `mactrack_id`) and no `done` edit, keeps its values, and still gets a MACTrack due change
def test_bridge_repeat_notes():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_DUES[:2] + BR_EVENTS[:1])
        assert b.run().error is False
        ids = b.ids()
        for path in (task_note(b, 1), task_note(b, 2), event_note(b, 1)):
            edit_note(path, repeat="weekly")
        with record_callbacks() as cb:
            assert b.run().error is False
        assert cb.overrides == [], cb.overrides
        # zn advances the due and finishes a task; the user finishes the other task.
        edit_note(task_note(b, 1), due="2026-12-08T23:59", status="done")
        edit_note(task_note(b, 2), status="done")
        edit_note(event_note(b, 1), when="2026-12-14T19:00")
        with capture_log() as log:
            assert b.run().error is False
        assert all_overrides(b) == {} and log_lines(log, OVERRIDE_LINE) == [], log.text()
        lines_ = log_lines(log, DUE_REFUSED)
        assert sorted(lines_) == sorted([
            f"zennotes: no due override from item {ids['k1']}, key due: the note has a repeat key",
            f"zennotes: no due override from item {ids['x1']}, key when: the note has a repeat key"]), lines_
        one = note_fields(task_note(b, 1))
        assert (one["due"], one["status"]) == (["2026-12-08T23:59"], ["done"]), one
        assert note_fields(task_note(b, 2))["status"] == ["done"]
        assert note_fields(event_note(b, 1))["when"] == ["2026-12-14T19:00"]
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().written == []
        assert cb.overrides == [] and log_lines(log, DUE_REFUSED) == [], log.text()
        # AC69: a MACTrack due change goes into the notes with `repeat`.
        b.ingest("avenue", [dict(BR_DUES[0], due="2026-12-15"), BR_DUES[1],
                            dict(BR_EVENTS[0], due="2026-12-16T18:00:00-05:00")])
        with record_callbacks() as cb:
            assert b.run().error is False
        assert cb.overrides == [], cb.overrides
        one = note_fields(task_note(b, 1))
        assert (one["due"], one["repeat"]) == (["2026-12-15"], ["weekly"]), one
        assert note_fields(event_note(b, 1))["when"] == ["2026-12-16T18:00"]
        assert all_overrides(b) == {}


# ---- MCT-003 Step 15: notes that the user makes ------------------------------------------------------

NEW_ITEM_LINE = "new item"
LIMIT_LINE = "more notes of the user give no item"


def manual_rows(b):
    """Give {id: (course, title)} of the manual rows in the database of bridge_env() b."""
    c = sqlite3.connect(b.db)
    try:
        return {i: (course, title) for i, course, title in
                c.execute("SELECT id, course, title FROM items WHERE source = 'manual'")}
    finally:
        c.close()


def user_note(path, text):
    """Write a note as the user makes it, and give its path."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))
    return p


# MCT-003 AC35, AC36 — a note that the user makes in a course folder, with the task tag,
# `page-type: task` or `page-type: event`, gives one manual item in that course with the title, the
# due (`due` or `when`) and the weight of the note; the note gets `mactrack_id`, `course` and `kind`
# and keeps its values and its body; a second run makes no second item
def test_bridge_user_note_becomes_item():
    from sources import zennotes as zn

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        tagged = user_note(folder / "Tagged.md", "---\ntags: [task]\ntitle: fake-set 4\ndue: 2026-12-03T09:00\n"
                                                 "weight: 5\n---\nfake-body\n")
        typed = user_note(folder / "Typed.md", "---\npage-type: task\ndue: 2026-12-04\n---\n")
        event = user_note(folder / "Event.md", "---\npage-type: event\ntitle: fake-midterm review\n"
                                               "when: 2026-12-05T18:00-20:00\nweight: 2.5\n---\n")
        done = user_note(folder / "Done.md", "---\ntags: [reading, task]\ntitle: fake-done\nstatus: Done\n---\n")
        with capture_log() as log:
            result = b.run()
        assert result.error is False, log.text()
        rows = manual_rows(b)
        assert len(rows) == 4, rows
        by_title = {title: i for i, (course, title) in rows.items()}
        assert {course for course, _ in rows.values()} == {"MATH 1ZA3"}, rows
        assert set(by_title) == {"fake-set 4", "Typed", "fake-midterm review", "fake-done"}, rows
        one = view_item(b, by_title["fake-set 4"])
        assert (one["due"], one["weight"], one["kind"]) == ("2026-12-03T09:00", 5, "other") and not one["done"], one
        assert zn.local_due(one["due"]) == "2026-12-03T09:00"
        two = view_item(b, by_title["Typed"])
        assert (two["due"], two["weight"]) == ("2026-12-04", None), two
        three = view_item(b, by_title["fake-midterm review"])
        assert (three["due"], three["weight"], three["kind"]) == ("2026-12-05T18:00", 2.5, "midterm"), three
        assert zn.is_event(three)
        four = view_item(b, by_title["fake-done"])
        assert four["done"] is True and four["due"] is None, four
        assert db_overrides(b, four["id"])["done"]["origin"] == "zennotes"
        # The notes get the owned keys and keep the user values, the marker and the body.
        f = note_fields(tagged)
        assert f["mactrack_id"] == [str(one["id"])] and f["course"] == ["MATH 1ZA3"] and f["kind"] == ["other"], f
        assert (f["title"], f["due"], f["weight"], f["tags"]) == (["fake-set 4"], ["2026-12-03T09:00"], ["5"], ["task"])
        assert tagged.read_text().endswith("---\nfake-body\n")
        f = note_fields(typed)
        assert (f["mactrack_id"], f["title"], f["page-type"], f["due"]) == ([str(two["id"])], ["Typed"], ["task"],
                                                                         ["2026-12-04"]), f
        f = note_fields(event)
        assert (f["mactrack_id"], f["kind"], f["page-type"], f["when"]) == (
            [str(three["id"])], ["midterm"], ["event"], ["2026-12-05T18:00-20:00"]), f
        assert "status" not in f and "due" not in f, f
        f = note_fields(done)
        assert (f["mactrack_id"], f["status"], f["tags"]) == ([str(four["id"])], ["Done"], ["reading", "task"]), f
        # The snapshot has an adopt record for each note.
        adopted = b.snap()["adopted"]
        assert adopted == {"MATH 1ZA3/Tagged.md": one["id"], "MATH 1ZA3/Typed.md": two["id"],
                           "MATH 1ZA3/Event.md": three["id"], "MATH 1ZA3/Done.md": four["id"]}, adopted
        # One log line for each new item, with its id and the path, and no note value.
        lines = log_lines(log, NEW_ITEM_LINE)
        assert len(lines) == 4 and f"zennotes: new item {one['id']} from the note 'MATH 1ZA3/Tagged.md'" in lines, lines
        assert "fake" not in log.text(), log.text()
        # AC36: a second run makes no second item, sends nothing and writes nothing.
        with record_callbacks() as cb, capture_log() as log:
            result = b.run()
        assert result.error is False and result.written == [], result.written
        assert cb.created == [] and cb.overrides == [] and log_lines(log, NEW_ITEM_LINE) == []
        assert len(manual_rows(b)) == 4


# MCT-003 AC37, spec F5 (AC123, AC124) — the user deletes the note of an adopted item; the run keeps
# the item, makes no second manual item and does not make the note again, with one log line the
# first time; the note of an item from a site is made again; a new note with the `mactrack_id` of
# the adopted item matches it again
DELETED_LINE = "the user deleted the note"


def test_bridge_user_note_deleted():
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        note = user_note(folder / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\n---\n")
        with capture_log():
            assert b.run().error is False
        rows = manual_rows(b)
        assert list(rows.values()) == [("MATH 1ZA3", "fake-mine")], rows
        mine = next(iter(rows))
        note.unlink()
        (folder / "Quiz 1.md").unlink()
        with capture_log() as log:
            assert b.run().error is False
        assert manual_rows(b) == rows
        item = view_item(b, mine)
        assert item["title"] == "fake-mine" and not item.get("missing"), item
        assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"], md_files(b.bridge)
        assert log_lines(log, DELETED_LINE) == [
            f"zennotes: no new note for item {mine}, the user deleted the note of this item"], log.text()
        assert b.snap()["items"][str(mine)]["deleted"] is True
        # A later run does not make the note again, and writes no second line.
        with capture_log() as log:
            assert b.run().written == []
        assert log_lines(log, DELETED_LINE) == [] and md_files(b.bridge) == [
            "MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Quiz 1.md"]
        # A new marked note with the `mactrack_id` of the item matches it again: no new item.
        again = user_note(folder / "Back.md", f"---\ntags: [task]\nmactrack_id: {mine}\ntitle: fake-mine\n---\n")
        with capture_log() as log:
            assert b.run().error is False
        assert manual_rows(b) == rows and log_lines(log, NEW_ITEM_LINE) == []
        assert note_fields(again)["course"] == ["MATH 1ZA3"]
        record = b.snap()["items"][str(mine)]
        assert "deleted" not in record and record["path"] == "MATH 1ZA3/Back.md", record


# MCT-003 AC55 — a course note (`mactrack_course`, no `mactrack_id`) gives no manual item, also
# with a task marker or `page-type: event`, and also in a new folder
def test_bridge_course_note_not_item():
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        course = b.bridge / "MATH 1ZA3" / "MATH 1ZA3.md"
        edit_note(course, tags=["task"])
        user_note(b.bridge / "MATH 1ZA3" / "Other.md", "---\nmactrack_course: MATH 1ZA3\ntags: [task]\n---\n")
        user_note(b.bridge / "PHYS 1D03" / "PHYS 1D03.md", "---\nmactrack_course: PHYS 1D03\npage-type: event\n"
                                                          "when: 2026-12-05\n---\n")
        user_note(b.bridge / "PHYS 1D03" / "Empty.md", "---\nmactrack_course:\npage-type: task\n---\n")
        with record_callbacks() as cb, capture_log():
            assert b.run().error is False
        assert cb.created == [] and manual_rows(b) == {}, cb.created


# MCT-003 AC74 — a note of the user with no task marker and no `page-type: event` gives no item, and
# the run does not change it; a marked note directly in the bridge folder is in no course folder
def test_bridge_plain_note_ignored():
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        notes = [
            user_note(folder / "Plain.md", "fake-text with no frontmatter\n"),
            user_note(folder / "Keys.md", "---\ntitle: fake-keys\ndue: 2026-12-03\nweight: 5\n---\n"),
            user_note(folder / "Tags.md", "---\ntags: [reading, tasks]\n---\n"),
            user_note(folder / "Project.md", "---\npage-type: project\n---\n"),
            user_note(folder / "Upper.md", "---\nPage-Type: task\n---\n"),
            user_note(folder / "Sub" / "Deep.md", "---\ntitle: fake-deep\n---\n"),
            user_note(b.bridge / "Top.md", "---\ntags: [task]\ntitle: fake-top\n---\n"),
        ]
        before = {p: p.read_bytes() for p in notes}
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().error is False
        assert cb.created == [] and manual_rows(b) == {}, cb.created
        assert {p: p.read_bytes() for p in notes} == before
        assert "fake" not in log.text(), log.text()


# MCT-003 AC75, spec F5 (AC125, AC126) — a note as in AC35 in a new folder below the bridge folder
# gives a manual item whose course is course_key() of the folder name; the course note and a later
# synced item of that course go into that folder, and the run makes no second folder for the course
def test_bridge_new_course_folder():
    import server

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        phys = user_note(b.bridge / "PHYS 1D03" / "Lab report.md", "---\ntags: [task]\ndue: 2026-12-08\n---\n")
        chem = user_note(b.bridge / "chem_1a03 winter" / "Sub" / "Quiz.md", "---\npage-type: task\n---\n")
        with capture_log():
            assert b.run().error is False
        rows = manual_rows(b)
        assert sorted(rows.values()) == [("CHEM 1A03", "Quiz"), ("PHYS 1D03", "Lab report")], rows
        assert server.course_key("chem_1a03 winter") == "CHEM 1A03"
        courses = server.course_view(str(b.db))["courses"]
        assert {"PHYS 1D03", "CHEM 1A03"} <= set(courses), sorted(courses)
        assert note_fields(phys)["course"] == ["PHYS 1D03"] and note_fields(chem)["course"] == ["CHEM 1A03"]
        assert note_fields(b.bridge / "PHYS 1D03" / "PHYS 1D03.md")["mactrack_course"] == ["PHYS 1D03"]
        assert note_fields(b.bridge / "chem_1a03 winter" / "CHEM 1A03.md")["mactrack_course"] == ["CHEM 1A03"]
        assert sorted(p.name for p in b.bridge.iterdir()) == ["MATH 1ZA3", "PHYS 1D03", "chem_1a03 winter"]
        # A later synced item of the course goes into the same folder.
        b.ingest("avenue", BR_ITEMS[:1] + [{"source_id": "c1", "course": "CHEM_1A03_x_2269", "title": "Lab 4"}])
        with capture_log():
            assert b.run().error is False
        assert note_fields(b.bridge / "chem_1a03 winter" / "Lab 4.md")["course"] == ["CHEM 1A03"]
        assert sorted(p.name for p in b.bridge.iterdir()) == ["MATH 1ZA3", "PHYS 1D03", "chem_1a03 winter"]
        assert len(manual_rows(b)) == 2


# spec F5 (AC126, AC127) — two folders give one course: the run uses the first in sort order, writes
# one log line and makes no third folder; a course folder that is a symbolic link stays skipped
def test_bridge_course_folder_choice():
    with bridge_env() as b:
        user_note(b.bridge / "chem_1a03 winter" / "Quiz.md", "---\npage-type: task\n---\n")
        (b.bridge / "CHEM 1A03 notes").mkdir(parents=True)
        b.ingest("avenue", [{"source_id": "c1", "course": "CHEM_1A03_x_2269", "title": "Lab 4"}])
        with capture_log() as log:
            assert b.run().error is False
        assert sorted(p.name for p in b.bridge.iterdir()) == ["CHEM 1A03 notes", "chem_1a03 winter"]
        assert md_files(b.bridge) == ["CHEM 1A03 notes/CHEM 1A03.md", "CHEM 1A03 notes/Lab 4.md",
                                      "chem_1a03 winter/Quiz.md"], md_files(b.bridge)
        lines = log_lines(log, "folders give the same course")
        assert lines == ["zennotes: 2 folders give the same course; the run uses the folder 'CHEM 1A03 notes'"], lines
    outside = Path(tempfile.mkdtemp(prefix="bridge-outside-", dir=TEST_HOME))
    with bridge_env() as b:
        b.bridge.mkdir(parents=True)
        (b.bridge / "CHEM 1A03 link").symlink_to(outside)
        b.ingest("avenue", [{"source_id": "c1", "course": "CHEM_1A03_x_2269", "title": "Lab 4"}])
        with capture_log() as log:
            assert b.run().error is False
        assert sorted(p.name for p in b.bridge.iterdir()) == ["CHEM 1A03 link"]
        assert list(outside.iterdir()) == []
        assert len(log_lines(log, "symbolic link")) == 1, log.text()


# MCT-003 AC95 — 12 notes of the user give 10 items in one run, for the first 10 relative paths in
# sort order; one log line has the number 2; the other two notes stay byte for byte; the next run
# makes the other 2 items
def test_bridge_user_note_limit():
    from sources import zennotes as zn

    assert zn.MAX_ADOPT == 10
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        names = [f"N{n:02d}" for n in range(1, 13)]
        # The notes are made in reverse order, and in two folders, so that only the sort order of
        # the relative paths gives the first 10.
        paths = {}
        for name in reversed(names):
            folder = "MATH 1ZA3" if name < "N07" else "PHYS 1D03"
            paths[name] = user_note(b.bridge / folder / f"{name}.md", f"---\ntags: [task]\ntitle: {name}\n---\n")
        rest = {name: paths[name].read_bytes() for name in ("N11", "N12")}
        with capture_log() as log:
            assert b.run().error is False
        assert sorted(t for _, t in manual_rows(b).values()) == names[:10]
        lines = log_lines(log, LIMIT_LINE)
        assert lines == ["zennotes: 2 more notes of the user give no item in this run; the limit is 10 items for "
                         "each run"], log.text()
        assert {name: paths[name].read_bytes() for name in rest} == rest
        assert len(log_lines(log, NEW_ITEM_LINE)) == 10
        with capture_log() as log:
            assert b.run().error is False
        assert sorted(t for _, t in manual_rows(b).values()) == names
        assert log_lines(log, LIMIT_LINE) == [] and len(log_lines(log, NEW_ITEM_LINE)) == 2, log.text()
        assert all("mactrack_id" in note_fields(p) for p in paths.values())


# MCT-003 AC104, risk R9 — the adopt record is in zennotes.json before the run writes the note;
# a note write that fails with an error gives no second item in later runs, and a later run writes
# `mactrack_id` into the note when it can be written
def test_bridge_adopt_write_fails():
    from sources import zennotes as zn

    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        note = user_note(b.bridge / "MATH 1ZA3" / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\nweight: 4\n---\n")
        data = note.read_bytes()
        seen = []

        def hook(dir_fd, name):
            if name == "Mine.md":
                seen.append(b.snap()["adopted"].get("MATH 1ZA3/Mine.md"))
                raise OSError(errno.EIO, "fake-write error")
        with replace_attr(zn, "_before_write", hook), capture_log() as log:
            result = b.run()
        assert result.error is True
        rows = manual_rows(b)
        assert list(rows.values()) == [("MATH 1ZA3", "fake-mine")], rows
        new_id = next(iter(rows))
        # The snapshot on disk had the record when the run tried the note write.
        assert seen == [new_id], seen
        assert b.snap()["adopted"] == {"MATH 1ZA3/Mine.md": new_id}
        assert note.read_bytes() == data
        assert log_lines(log, "not written") == ["zennotes: note 'MATH 1ZA3/Mine.md' not written: OSError"], log.text()
        assert "fake" not in log.text(), log.text()
        # The next run, with the same error, makes no second item.
        with replace_attr(zn, "_before_write", hook), capture_log() as log:
            assert b.run().error is True
        assert manual_rows(b) == rows and note.read_bytes() == data and len(seen) == 2
        assert log_lines(log, NEW_ITEM_LINE) == []
        # Without the error, the next run writes the note.
        with capture_log():
            assert b.run().error is False
        assert manual_rows(b) == rows
        f = note_fields(note)
        assert (f["mactrack_id"], f["course"], f["title"], f["weight"]) == (
            [str(new_id)], ["MATH 1ZA3"], ["fake-mine"], ["4"]), f
        assert view_item(b, new_id)["weight"] == 4
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.created == [] and manual_rows(b) == rows


# spec F5 (AC122) — the run does not replace a read-only note: one log line with the path, no
# error, the note byte for byte, and the snapshot keeps its record; an adopted read-only note of the
# user gives one item only
def test_bridge_read_only_note_skipped():
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:1])
        assert b.run().error is False
        quiz = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
        mine = user_note(b.bridge / "MATH 1ZA3" / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\n---\n")
        record = b.snap()["items"][str(b.ids()["q1"])]
        data = {p: p.read_bytes() for p in (quiz, mine)}
        b.ingest("avenue", [dict(BR_ITEMS[0], weight=11)])
        quiz.chmod(0o444)
        mine.chmod(0o444)
        try:
            for n in range(2):
                with capture_log() as log:
                    result = b.run()
                assert result.error is False, log.text()
                assert {p: p.read_bytes() for p in data} == data
                lines = log_lines(log, "read-only")
                assert sorted(lines) == ["zennotes: skipped note 'MATH 1ZA3/Mine.md', the file is read-only",
                                         "zennotes: skipped note 'MATH 1ZA3/Quiz 1.md', the file is read-only"], lines
                assert [r for r in log.records if r.levelname == "ERROR"] == [], log.text()
                assert "fake" not in log.text(), log.text()
                assert b.snap()["items"][str(b.ids()["q1"])] == record
                assert list(manual_rows(b).values()) == [("MATH 1ZA3", "fake-mine")]
        finally:
            quiz.chmod(0o644)
            mine.chmod(0o644)
        with capture_log():
            assert b.run().error is False
        assert note_fields(quiz)["weight"] == ["11"]
        assert note_fields(mine)["mactrack_id"] == [str(next(iter(manual_rows(b))))]


PENDING_LINE = "pending edits from the vault"
ACCEPT = "server.py --zennotes --accept-edits"
# The dues of the MACTrack changes, and the same dues as the bridge writes them in EST5.
BR_D = ("2026-12-01T23:59:00-05:00", "2026-12-02T10:00:00-05:00", "2026-12-03T10:00:00-05:00",
        "2026-12-04T10:00:00-05:00")
BR_DL = ("2026-12-01T23:59", "2026-12-02T10:00", "2026-12-03T10:00", "2026-12-04T10:00")


def pending_of(b, sid):
    """Give {key: vault value} of the pending edits in the snapshot record of the item sid."""
    rec = b.snap()["items"][str(b.ids()[sid])]
    return {k: e["pending"] for k, e in rec["keys"].items() if "pending" in e}


def pending_line(count):
    return f"zennotes: {PENDING_LINE}: {count}; {ACCEPT} sends them"


def make_pending(b, count=1, steps=1):
    """Give the task notes 1..count the due BR_D[0], then change the due in MACTrack `steps` times
    with a run after each change. Then put the old note bytes back, as a restore of the vault does,
    and run. Each note then has a pending `due` edit to BR_DL[0] (AC89). Give (old bytes by note
    number, log of the last run)."""
    tasks = BR_TASKS[:count]
    b.ingest("avenue", [dict(t, due=BR_D[0]) for t in tasks])
    assert b.run().error is False
    old = {n: task_note(b, n).read_bytes() for n in range(1, count + 1)}
    for d in BR_D[1:steps + 1]:
        b.ingest("avenue", [dict(t, due=d) for t in tasks])
        assert b.run().error is False
    for n, data in old.items():
        task_note(b, n).write_bytes(data)
    with capture_log() as log:
        assert b.run().error is False
    return old, log


# MCT-003 AC88 run part — each run records the MACTrack value of each shared key in `mt`: three
# MACTrack due changes give the current value and the two values before it
def test_bridge_mt_history_run():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[0], weight=2), dict(BR_EVENTS[0], due=BR_D[0])])
        assert b.run().error is False
        rid, eid = b.ids()["k1"], b.ids()["x1"]
        rec = b.snap()["items"][str(rid)]["keys"]
        assert rec["due"]["mt"] == [BR_DL[0]] and rec["weight"]["mt"] == [2] and rec["status"]["mt"] == [False], rec
        assert b.snap()["items"][str(eid)]["keys"]["when"]["mt"] == [BR_DL[0]]
        for n, d in enumerate(BR_D[1:], 1):
            b.ingest("avenue", [dict(BR_TASKS[0], due=d, weight=2), dict(BR_EVENTS[0], due=d)])
            assert b.run().error is False
            want = list(BR_DL[max(0, n - 5):n + 1])
            rec = b.snap()["items"][str(rid)]["keys"]
            assert rec["due"]["mt"] == want and rec["due"]["note"] == BR_DL[n], (n, rec)
            assert rec["weight"]["mt"] == [2] and rec["status"]["mt"] == [False], rec
            assert b.snap()["items"][str(eid)]["keys"]["when"]["mt"] == want
            assert note_fields(task_note(b, 1))["due"] == [BR_DL[n]]
            assert note_fields(event_note(b, 1))["when"] == [BR_DL[n]]
        assert all_overrides(b) == {}


# MCT-003 AC89, risk R3 — a vault edit back to an earlier MACTrack value gives no override: the note
# keeps it, and the edit is pending. The cases: a due restore, a `status: open` after a MACTrack
# `done`, a stale editor save with a new weight in the same note (the weight is sent), and a
# rollback of the vault after several MACTrack changes of two keys
def test_bridge_restore_old_value():
    # The due: D1 to D2 in MACTrack, then the note gets D1 again.
    with local_zone("EST5"), bridge_env() as b:
        old, log = make_pending(b)
        assert all_overrides(b) == {}
        assert task_note(b, 1).read_bytes() == old[1] and note_fields(task_note(b, 1))["due"] == [BR_DL[0]]
        assert view_item(b, b.ids()["k1"])["due"] == BR_D[1]
        assert pending_of(b, "k1") == {"due": BR_DL[0]}
        assert log_lines(log, PENDING_LINE) == [pending_line(1)] and log_lines(log, OVERRIDE_LINE) == []
    # The status: the item became done in MACTrack, and the note gets `open` again.
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:1])
        assert b.run().error is False
        b.ingest("avenue", [dict(BR_TASKS[0], done=True)])
        assert b.run().error is False
        assert note_fields(task_note(b, 1))["status"] == ["done"]
        edit_note(task_note(b, 1), status="open")
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [] and note_fields(task_note(b, 1))["status"] == ["open"], cb.overrides
        assert pending_of(b, "k1") == {"status": "open"}
    # A stale editor save: the editor has the text before a MACTrack change of the due, and the user
    # changes the weight in it. The due edit is pending, and the weight edit is sent.
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[0], weight=2)])
        assert b.run().error is False
        rid = b.ids()["k1"]
        buffer = task_note(b, 1).read_text(encoding="utf-8")
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[1], weight=2)])
        assert b.run().error is False
        assert note_fields(task_note(b, 1))["due"] == [BR_DL[1]]
        task_note(b, 1).write_text(buffer, encoding="utf-8")
        edit_note(task_note(b, 1), weight=9)
        with capture_log() as log:
            assert b.run().error is False
        o = all_overrides(b)
        assert set(o) == {rid} and set(o[rid]) == {"weight"} and o[rid]["weight"]["value"] == 9, o
        assert view_item(b, rid)["due"] == BR_D[1]
        fields = note_fields(task_note(b, 1))
        assert fields["due"] == [BR_DL[0]] and fields["weight"] == ["9"], fields
        assert pending_of(b, "k1") == {"due": BR_DL[0]}
        assert log_lines(log, OVERRIDE_LINE) == [f"zennotes: override from the vault: item {rid}, key weight"]
        assert log_lines(log, PENDING_LINE) == [pending_line(1)]
    # A rollback of the vault after two MACTrack changes of the due and one of the weight: the old
    # note comes back byte for byte, and no value of it becomes an override.
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[0], weight=2)])
        assert b.run().error is False
        old = task_note(b, 1).read_bytes()
        for d, w in ((BR_D[1], 3), (BR_D[2], 3)):
            b.ingest("avenue", [dict(BR_TASKS[0], due=d, weight=w)])
            assert b.run().error is False
        rec = b.snap()["items"][str(b.ids()["k1"])]["keys"]
        assert rec["due"]["mt"] == list(BR_DL[:3]) and rec["weight"]["mt"] == [2, 3], rec
        task_note(b, 1).write_bytes(old)
        for _ in range(2):
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().written == []
            assert cb.overrides == [] and task_note(b, 1).read_bytes() == old, cb.overrides
            assert pending_of(b, "k1") == {"due": BR_DL[0], "weight": "2"}
            assert log_lines(log, PENDING_LINE) == [pending_line(2)], log.text()
        assert all_overrides(b) == {}


# MCT-003 AC90 edit part — the pending edits of a deleted snapshot, of a snapshot with bad JSON, and
# of a record that the snapshot no longer has are lost: no override, the note gets the MACTrack
# value, and the new snapshot has no pending edit; only the bad file gives a log line
def test_bridge_no_snapshot_no_override():
    cases = [("absent", lambda b: b.snapshot.unlink()),
             ("bad", lambda b: b.snapshot.write_text("{not json")),
             ("no record", lambda b: b.snapshot.write_text(json.dumps(dict(b.snap(), items={}))))]
    for case, change in cases:
        with local_zone("EST5"), bridge_env() as b:
            make_pending(b)
            assert pending_of(b, "k1") == {"due": BR_DL[0]}, case
            change(b)
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().error is False, case
            assert cb.overrides == [] and cb.created == [], (case, cb.overrides)
            assert note_fields(task_note(b, 1))["due"] == [BR_DL[1]], case
            assert pending_of(b, "k1") == {}, case
            assert log_lines(log, PENDING_LINE) == [], (case, log.text())
            lines = log_lines(log, "snapshot")
            assert len(lines) == (1 if case == "bad" else 0) and len(log.records) == len(lines), (case, log.text())
            assert all_overrides(b) == {}, case


# MCT-003 AC91 — more than 5 new vault edits in one run give no override, and each becomes a pending
# edit; 5 new edits give 5 overrides; the pending edits, and an edit that AC89 makes pending, do not
# count
def test_bridge_edit_limit():
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS)
        assert b.run().error is False
        ids = b.ids()
        b.ingest("avenue", BR_TASKS[:5] + [dict(BR_TASKS[5], done=True)])
        assert b.run().error is False
        for n in range(1, 7):
            edit_note(task_note(b, n), weight=n + 10)
        with capture_log() as log:
            assert b.run().error is False
        assert all_overrides(b) == {} and log_lines(log, OVERRIDE_LINE) == []
        for n in range(1, 7):
            assert pending_of(b, f"k{n}") == {"weight": str(n + 10)}, n
            assert note_fields(task_note(b, n))["weight"] == [str(n + 10)], n
        assert log_lines(log, PENDING_LINE) == [pending_line(6)], log.text()
        # 5 new edits, and one more edit that AC89 makes pending (`open` after a MACTrack `done`).
        for n in range(1, 6):
            edit_note(task_note(b, n), status="done")
        edit_note(task_note(b, 6), status="open")
        with capture_log() as log:
            assert b.run().error is False
        o = all_overrides(b)
        assert set(o) == {ids[f"k{n}"] for n in range(1, 6)}, o
        assert all(set(v) == {"done"} and v["done"]["value"] is True and v["done"]["origin"] == "zennotes"
                   for v in o.values()), o
        assert len(log_lines(log, OVERRIDE_LINE)) == 5, log.text()
        assert pending_of(b, "k6") == {"weight": "16", "status": "open"}
        assert all(pending_of(b, f"k{n}") == {"weight": str(n + 10)} for n in range(1, 6))
        assert log_lines(log, PENDING_LINE) == [pending_line(7)], log.text()
        # The next run sends nothing more, and the pending edits stay.
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().written == []
        assert cb.overrides == [] and log_lines(log, PENDING_LINE) == [pending_line(7)], cb.overrides


# MCT-003 AC107 run part, plan ambiguity A11 — with a snapshot of `version` 2, the run sends no
# override, makes no manual item, writes no shared key and no title into an existing note, updates
# the owned keys, makes the note of a new item, and keeps the snapshot file byte for byte; the log
# has one line
def test_bridge_foreign_snapshot_run():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[0], weight=2), dict(BR_TASKS[1], weight=4)])
        assert b.run().error is False
        edit_note(task_note(b, 1), status="done", weight=7, title="fake-user title")
        b.snapshot.write_text(json.dumps(dict(b.snap(), version=2)))
        data = b.snapshot.read_bytes()
        mine = user_note(b.bridge / "MATH 1ZA3" / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\n---\n")
        mine_data = mine.read_bytes()
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[1], weight=2, mark=8, out_of=10),
                            dict(BR_TASKS[1], weight=5, title="Task 2 renamed"), BR_TASKS[2]])
        for _ in range(2):
            with capture_log() as log:
                assert b.run().error is False
            assert b.snapshot.read_bytes() == data
            assert all_overrides(b) == {} and manual_rows(b) == {}
            assert mine.read_bytes() == mine_data
            one, two = note_fields(task_note(b, 1)), note_fields(task_note(b, 2))
            assert (one["status"], one["weight"], one["due"], one["title"]) == (
                ["done"], ["7"], [BR_DL[0]], ["fake-user title"]), one
            assert one["mark"] == ["8"] and one["out_of"] == ["10"], one
            assert (two["weight"], two["title"]) == (["4"], ["Task 2"]), two
            assert note_fields(task_note(b, 3))["title"] == ["Task 3"]
            assert len(md_files(b.bridge)) == 5, md_files(b.bridge)
            lines = log_lines(log, "snapshot")
            assert len(lines) == 1 and len(log.records) == 1, log.text()


# MCT-003 AC119 — the snapshot has each pending edit (`mactrack_id`, key, vault value); the note keeps
# the vault value in later runs; each run with pending edits has exactly one log line with the
# number and the command, and with no value; a run with no pending edit has no such line
def test_bridge_pending_kept():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", [dict(t, due=BR_D[0]) for t in BR_TASKS[:2]])
        with capture_log() as log:
            assert b.run().error is False
        assert log_lines(log, PENDING_LINE) == []
        old = task_note(b, 1).read_bytes()
        b.ingest("avenue", [dict(t, due=BR_D[1]) for t in BR_TASKS[:2]])
        assert b.run().error is False
        task_note(b, 1).write_bytes(old)
        edit_note(task_note(b, 2), weight=3)
        with capture_log() as log:
            assert b.run().error is False
        rid = b.ids()["k1"]
        rec = b.snap()["items"][str(rid)]
        assert rec["keys"]["due"]["pending"] == BR_DL[0] and rec["keys"]["due"]["note"] == BR_DL[0], rec
        assert [k for k, e in rec["keys"].items() if "pending" in e] == ["due"], rec
        assert pending_of(b, "k2") == {}
        assert log_lines(log, PENDING_LINE) == [pending_line(1)], log.text()
        for _ in range(2):
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().written == []
            assert cb.overrides == [] and task_note(b, 1).read_bytes() == old
            assert log_lines(log, PENDING_LINE) == [pending_line(1)], log.text()
            assert "2026-12-01" not in log.text() and len(log.records) == 1, log.text()
        assert pending_of(b, "k1") == {"due": BR_DL[0]}
        # The user puts the MACTrack value into the note: the pending edit ends, with no line.
        edit_note(task_note(b, 1), due=BR_DL[1])
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().error is False
        assert cb.overrides == [] and pending_of(b, "k1") == {}
        assert log_lines(log, PENDING_LINE) == [] and log.records == [], log.text()


# MCT-003 AC120 — after a pending edit, a newer note value counts: the current MACTrack value ends the
# pending edit with no override; a value that no rule keeps is sent with the origin `zennotes`; an
# earlier MACTrack value stays pending with the new value; the older value is never sent
def test_bridge_pending_newer_value():
    with local_zone("EST5"), bridge_env() as b:
        make_pending(b, count=3, steps=2)
        ids = b.ids()
        assert all(pending_of(b, f"k{n}") == {"due": BR_DL[0]} for n in (1, 2, 3))
        edit_note(task_note(b, 1), due=BR_DL[2])
        edit_note(task_note(b, 2), due="2026-12-09T08:00")
        edit_note(task_note(b, 3), due=BR_DL[1])
        with capture_log() as log:
            assert b.run().error is False
        o = all_overrides(b)
        assert set(o) == {ids["k2"]} and due_override(b, ids["k2"]) == "2026-12-09T08:00", o
        assert pending_of(b, "k1") == {} and pending_of(b, "k2") == {}
        assert pending_of(b, "k3") == {"due": BR_DL[1]}
        assert [note_fields(task_note(b, n))["due"] for n in (1, 2, 3)] == [
            [BR_DL[2]], ["2026-12-09T08:00"], [BR_DL[1]]]
        assert log_lines(log, PENDING_LINE) == [pending_line(1)], log.text()
        # Later runs never send the older value BR_DL[0], and send nothing more.
        for _ in range(2):
            with record_callbacks() as cb:
                assert b.run().written == []
            assert cb.overrides == [], cb.overrides
        assert all_overrides(b) == o


# MCT-003 AC121 — a MACTrack change of a key with a pending edit: the note keeps the vault value, the
# edit stays pending, and `mt` gets the new value; a new MACTrack value equal to the pending value
# ends the pending edit with no override
def test_bridge_pending_mt_change():
    with local_zone("EST5"), bridge_env() as b:
        old, _ = make_pending(b, count=2)
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[2]), dict(BR_TASKS[1], due=BR_D[0])])
        with record_callbacks() as cb, capture_log() as log:
            assert b.run().error is False
        assert cb.overrides == [], cb.overrides
        assert task_note(b, 1).read_bytes() == old[1] and task_note(b, 2).read_bytes() == old[2]
        assert pending_of(b, "k1") == {"due": BR_DL[0]} and pending_of(b, "k2") == {}
        one = b.snap()["items"][str(b.ids()["k1"])]["keys"]["due"]
        assert one["mt"][-1] == BR_DL[2] and one["note"] == BR_DL[0], one
        two = b.snap()["items"][str(b.ids()["k2"])]["keys"]["due"]
        assert two["mt"][-1] == BR_DL[0] and two["note"] == BR_DL[0], two
        assert log_lines(log, PENDING_LINE) == [pending_line(1)], log.text()
        assert all_overrides(b) == {}
        # The ended edit stays ended: a later MACTrack change of k2 goes into its note.
        b.ingest("avenue", [dict(BR_TASKS[0], due=BR_D[2]), dict(BR_TASKS[1], due=BR_D[3])])
        assert b.run().error is False
        assert note_fields(task_note(b, 2))["due"] == [BR_DL[3]]
        assert note_fields(task_note(b, 1))["due"] == [BR_DL[0]] and all_overrides(b) == {}

# ---- MCT-003 Step 17: --accept-edits and the read-back switch ---------------------------------------

BR_MORE = [{"source_id": f"k{n}", "course": BR_COURSE, "title": f"Task {n}"} for n in (7, 8)]


# MCT-003 AC92 — 6 pending edits from AC91 and 1 pending edit from AC89; `server.py --zennotes
# --accept-edits` sends all 7 with the origin `zennotes`, and no pending edit stays; a later run
# without the flag sends nothing; a `repeat` note and a marked item still send no edit; a pending
# edit that a rule refuses (a `repeat` key after the edit) is not sent, and it ends
def test_cli_accept_edits():
    with local_zone("EST5"), bridge_env() as b:
        marked = dict(BR_MORE[1], mark=8, out_of=10)
        b.ingest("avenue", BR_TASKS + [BR_MORE[0], marked])
        assert b.run().error is False
        ids = b.ids()
        edit_note(task_note(b, 7), repeat="weekly")
        b.ingest("avenue", BR_TASKS[:5] + [dict(BR_TASKS[5], done=True), BR_MORE[0], marked])
        assert b.run().error is False
        for n in range(1, 7):
            edit_note(task_note(b, n), weight=n + 10)
        with capture_log():
            assert b.run().error is False
        edit_note(task_note(b, 6), status="open")
        with capture_log() as log:
            assert b.run().error is False
        assert all_overrides(b) == {}
        assert log_lines(log, PENDING_LINE) == [pending_line(7)], log.text()
        # In the run of the flag, the repeat note gets a due edit and the marked item a status edit.
        edit_note(task_note(b, 7), due="2026-12-09T08:00")
        edit_note(task_note(b, 8), status="open")
        with capture_log() as log:
            assert cli_bridge(["--zennotes", "--accept-edits"], b.db) == (0, "")
        o = all_overrides(b)
        assert set(o) == {ids[f"k{n}"] for n in range(1, 7)}, o
        for n in range(1, 7):
            v = o[ids[f"k{n}"]]
            assert v["weight"]["value"] == n + 10 and v["weight"]["origin"] == "zennotes", v
            assert set(v) == ({"weight", "done"} if n == 6 else {"weight"}), v
        assert o[ids["k6"]]["done"]["value"] is False and o[ids["k6"]]["done"]["origin"] == "zennotes", o
        assert view_item(b, ids["k6"])["done"] is False
        assert len(log_lines(log, OVERRIDE_LINE)) == 7, log.text()
        assert log_lines(log, PENDING_LINE) == [] and "2026-12-09" not in log.text(), log.text()
        assert all(pending_of(b, f"k{n}") == {} for n in range(1, 9))
        assert note_fields(task_note(b, 6))["status"] == ["open"]
        assert note_fields(task_note(b, 8))["status"] == ["done"]
        # A later run without the flag sends nothing.
        for _ in range(2):
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().error is False
            assert cb.overrides == [] and log_lines(log, PENDING_LINE) == [], cb.overrides
        assert all_overrides(b) == o
    # A pending due edit, then the user adds a `repeat` key: the flag sends no due override, and the
    # pending edit ends.
    with local_zone("EST5"), bridge_env() as b:
        make_pending(b)
        edit_note(task_note(b, 1), repeat="weekly")
        with capture_log() as log:
            assert cli_bridge(["--zennotes", "--accept-edits"], b.db) == (0, "")
        assert all_overrides(b) == {} and pending_of(b, "k1") == {}
        assert log_lines(log, PENDING_LINE) == [] and len(log_lines(log, "repeat key")) == 1, log.text()


# MCT-003 AC92, plan ambiguity A10 — `--accept-edits` without `--zennotes` is an argparse error with
# exit status 2 and its own message (not the message of an unknown flag), and no run starts
def test_cli_accept_edits_needs_zennotes():
    import contextlib

    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:1])
        for argv in (["--accept-edits"], ["--sync", "--accept-edits"]):
            calls = []
            with fake_bridge() as br, contextlib.redirect_stderr(io.StringIO()) as err:
                try:
                    cli(argv, b.db, sync=fake_sync({}, calls))
                except SystemExit as e:
                    code = e.code
                else:
                    raise AssertionError(f"server.main({argv}) gave no SystemExit")
            assert code == 2, (argv, code)
            assert "--accept-edits needs --zennotes" in err.getvalue(), err.getvalue()
            assert br.calls == [] and calls == [], (br.calls, calls)
            assert not b.bridge.exists() and not b.snapshot.exists()


# MCT-003 AC96, plan ambiguity A9 — with MACTRACK_VAULT_READBACK=0, a status edit, a weight edit and
# a note of the user in a course folder give no override and no item, and the notes get the MACTrack
# values; with the variable absent, the same notes give overrides and an item; with read-back off, a
# pending edit stays pending and its note keeps the vault value, `--accept-edits` sends nothing, and
# a new note value ends the pending edit with no override
def test_bridge_readback_off():
    with bridge_env() as b:
        b.ingest("avenue", [dict(t, weight=2) for t in BR_TASKS[:2]])
        assert b.run().error is False
        ids = b.ids()
        mine = user_note(b.bridge / "MATH 1ZA3" / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\n---\n")
        data = mine.read_bytes()
        with env(MACTRACK_VAULT_READBACK="0"):
            edit_note(task_note(b, 1), status="done")
            edit_note(task_note(b, 2), weight=7)
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().error is False
            assert cb.overrides == [] and cb.created == [], (cb.overrides, cb.created)
            assert log_lines(log, OVERRIDE_LINE) == [] and log_lines(log, NEW_ITEM_LINE) == [], log.text()
            assert note_fields(task_note(b, 1))["status"] == ["open"]
            assert note_fields(task_note(b, 2))["weight"] == ["2"]
            assert mine.read_bytes() == data and b.snap()["adopted"] == {}
            with record_callbacks() as cb:
                assert b.run().written == []
            assert cb.overrides == [] and cb.created == []
            assert all_overrides(b) == {} and manual_rows(b) == {}
        # The variable absent: the same notes give overrides and an item.
        edit_note(task_note(b, 1), status="done")
        edit_note(task_note(b, 2), weight=7)
        with capture_log():
            assert b.run().error is False
        o = all_overrides(b)
        assert o[ids["k1"]]["done"]["value"] is True and o[ids["k2"]]["weight"]["value"] == 7, o
        assert all(f["origin"] == "zennotes" for v in o.values() for f in v.values()), o
        assert len(manual_rows(b)) == 1 and mine.read_bytes() != data
    # A pending edit with read-back off (plan ambiguity A9).
    with local_zone("EST5"), bridge_env() as b:
        old, _ = make_pending(b)
        with env(MACTRACK_VAULT_READBACK="0"):
            for argv in (None, ["--zennotes", "--accept-edits"]):
                with capture_log() as log:
                    if argv is None:
                        assert b.run().error is False
                    else:
                        assert cli_bridge(argv, b.db) == (0, "")
                assert task_note(b, 1).read_bytes() == old[1], argv
                assert pending_of(b, "k1") == {"due": BR_DL[0]}, argv
                assert log_lines(log, PENDING_LINE) == [pending_line(1)], (argv, log.text())
                assert all_overrides(b) == {}, argv
            # A new note value is no edit with read-back off: the pending edit ends, and the note
            # gets the MACTrack value.
            edit_note(task_note(b, 1), due="2026-12-09T08:00")
            with capture_log() as log:
                assert b.run().error is False
            assert pending_of(b, "k1") == {} and log_lines(log, PENDING_LINE) == [], log.text()
            assert note_fields(task_note(b, 1))["due"] == [BR_DL[1]]
        with record_callbacks() as cb:
            assert b.run().written == []
        assert cb.overrides == [] and all_overrides(b) == {}


# ---- Plan MCT-003 Step 18: the poll and the server start -----------------------------------------------
# Each poll test gives a short period, or calls poll_once() itself, so no test waits 60 s. Each test
# stops the poll thread before the vault and the state directory go away.

def bump_mtime(path, seconds=2):
    """Set the mtime of path to its mtime plus seconds, so the poll sees a change on each file system."""
    t = os.stat(path).st_mtime_ns + seconds * 1_000_000_000
    os.utime(path, ns=(t, t))


def edit_note_later(path, **values):
    """Change keys of a note as edit_note() does, with an mtime 2 s after the old mtime. The new text
    and its mtime come in one rename, so a poll thread never sees the text with another mtime."""
    from sources import frontmatter as fm

    p = Path(path)
    t = os.stat(p).st_mtime_ns + 2_000_000_000
    fd, tmp = tempfile.mkstemp(dir=TEST_HOME)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(fm.update(p.read_text(encoding="utf-8"), set=values))
    os.utime(tmp, ns=(t, t))
    os.replace(tmp, p)


def weight_override(b, item_id):
    """Give the value of the `weight` override of item_id in the database of bridge_env() b, or None."""
    return db_overrides(b, item_id).get("weight", {}).get("value")


def poll_started(s, period):
    """Start the poll of s.srv with period, and wait for its first state. Give the poll thread."""
    t = s.srv.start_poll(period)
    assert t is not None and t.is_alive(), "no poll thread"
    wait_until(lambda: s.srv.poll_last is not None, what="the first poll state")
    return t


# MCT-003 AC52 — the poll period is a fixed constant of 60 seconds
def test_poll_period():
    import inspect

    import server

    assert server.POLL_PERIOD_S == 60
    assert inspect.signature(server.Server.start_poll).parameters["period"].default == 60


# MCT-003 AC40 — with a running poll, a `weight` edit in a note gives the override after the next poll,
# with no sync; the writes of that run start no second run; server_close() stops the poll
def test_poll_runs_on_change():
    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        with capture_log():
            assert b.run().error is False
        ids = b.ids()
        syncs, runs = [], []

        def run():
            runs.append(1)
            return b.run()
        with InProcess(sync=lambda: syncs.append(1)) as s:
            s.srv.bridge = run
            with capture_log() as log:
                t = poll_started(s, 0.05)
                note = b.bridge / "MATH 1ZA3" / "Homework 3.md"
                edit_note_later(note, weight=7)
                wait_until(lambda: weight_override(b, ids["h1"]) == 7, what="the override from the poll")
                time.sleep(0.4)  # some more poll periods with no change
            assert t.is_alive()
        assert not t.is_alive(), "server_close() did not stop the poll"
        assert syncs == [] and runs == [1], (syncs, runs)
        assert db_overrides(b, ids["h1"])["weight"]["origin"] == "zennotes"
        assert len(log_lines(log, OVERRIDE_LINE)) == 1, log.text()


# MCT-003 AC52 — with no change, a poll does exactly one _lstat() call for each entry, reads no note
# and starts no run; a changed mtime, an added file and a removed file each start one run; the writes
# of a run after a sync start no poll run
def test_poll_no_change_no_read():
    import server
    from sources import zennotes as zn

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        with capture_log():
            assert b.run().error is False
        runs = []

        def run():
            runs.append(1)
            return b.run()
        with InProcess() as s:
            s.srv.bridge = run
            t = poll_started(s, 3600)  # the thread does no poll in the test; the test calls poll_once()
            entries = sorted(p.name for p in b.bridge.rglob("*"))
            stats, reads = [], []
            real_lstat, real_read = zn._lstat, zn.read_note

            def lstat(dir_fd, name):
                stats.append(name)
                return real_lstat(dir_fd, name)

            def read_note(*a, **kw):
                reads.append(a[1])
                return real_read(*a, **kw)
            with replace_attr(zn, "_lstat", lstat), replace_attr(zn, "read_note", read_note), \
                    capture_log() as log:
                assert s.srv.poll_once() is False
                assert sorted(stats) == entries and len(stats) > 5, (stats, entries)
                assert reads == [] and runs == [], (reads, runs)
                # A changed mtime only: one run, and the next poll starts none.
                note = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
                before = note.read_bytes()
                bump_mtime(note)
                assert s.srv.poll_once() is True and runs == [1] and reads, (runs, reads)
                assert note.read_bytes() == before
                reads.clear()
                assert s.srv.poll_once() is False and runs == [1] and reads == []
                # An added file, then a removed file.
                plain = b.bridge / "MATH 1ZA3" / "Plain.md"
                plain.write_text("plain text\n", encoding="utf-8")
                assert s.srv.poll_once() is True and runs == [1, 1]
                assert s.srv.poll_once() is False and runs == [1, 1]
                plain.unlink()
                assert s.srv.poll_once() is True and runs == [1, 1, 1]
                assert s.srv.poll_once() is False and runs == [1, 1, 1]
                # A run after a sync writes a new note; the poll records it, so it starts no run.
                b.ingest("avenue", BR_ITEMS + [{"source_id": "n1", "course": BR_COURSE, "title": "Quiz 9"}])
                fd = server.take_lock(s.srv.lock_path)
                assert fd is not None
                try:
                    s.srv.locked_bridge()
                finally:
                    server.release_lock(fd)
                assert (b.bridge / "MATH 1ZA3" / "Quiz 9.md").is_file() and len(runs) == 4
                reads.clear()
                assert s.srv.poll_once() is False and len(runs) == 4 and reads == []
            assert "zennotes: poll" not in log.text(), log.text()
        assert not t.is_alive()


# MCT-003 AC46, AC47 poll part — while another holder has sync.lock, a poll with a change starts no
# run and keeps its old state; the next poll with a free lock starts the run, and the run holds the lock
def test_poll_lock_held():
    import server

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        with capture_log():
            assert b.run().error is False
        ids = b.ids()
        with InProcess() as s:
            lock, frees, polls = s.srv.lock_path, [], []

            def run():
                frees.append(lock_free(lock))
                return b.run()
            s.srv.bridge = run
            real_once = s.srv.poll_once

            def once():
                polls.append(real_once())
                return polls[-1]
            with replace_attr(s.srv, "poll_once", once), capture_log():
                fd = server.take_lock(lock)
                assert fd is not None
                try:
                    t = poll_started(s, 0.05)
                    note = b.bridge / "MATH 1ZA3" / "Homework 3.md"
                    edit_note_later(note, weight=7)
                    n = len(polls)
                    wait_until(lambda: len(polls) >= n + 3, what="three polls with the lock held")
                    assert frees == [] and True not in polls, (frees, polls)
                    assert weight_override(b, ids["h1"]) is None
                finally:
                    server.release_lock(fd)
                wait_until(lambda: weight_override(b, ids["h1"]) == 7, what="the run after the lock is free")
                s.srv.stop_poll()
            assert not t.is_alive()
            assert frees == [False] and polls.count(True) == 1, (frees, polls)


# MCT-003 AC118, risk R16 — a run from the poll that raises one time gives one log line with the
# exception type only; the poll thread continues, and the next period with a change runs again; a
# poll scan that raises one time does not stop the thread
def test_poll_survives_exception():
    from sources import zennotes as zn

    with local_zone("EST5"), bridge_env() as b:
        b.ingest("avenue", BR_ITEMS)
        with capture_log():
            assert b.run().error is False
        ids = b.ids()
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("fake-secret weight 7")
            return b.run()
        note = b.bridge / "MATH 1ZA3" / "Homework 3.md"
        path = ("MATH 1ZA3", "Homework 3.md")
        with InProcess() as s:
            s.srv.bridge = flaky
            with capture_log() as log:
                t = poll_started(s, 0.05)
                edit_note_later(note, weight=7)
                wait_until(lambda: weight_override(b, ids["h1"]) == 7, what="the run after the exception")
                # The poll records the state after the run.
                wait_until(lambda: (s.srv.poll_last or {}).get(path) == os.stat(note).st_mtime_ns,
                           what="the poll state after the run")
                assert len(calls) == 2 and t.is_alive(), calls
                fails, real_state = [], zn.poll_state

                def state_once(root):
                    if not fails:
                        fails.append(1)
                        raise OSError(errno.EIO, "fake-secret path")
                    return real_state(root)
                with replace_attr(zn, "poll_state", state_once):
                    wait_until(lambda: fails, what="the poll scan that raises")
                    edit_note_later(note, weight=9)
                    wait_until(lambda: weight_override(b, ids["h1"]) == 9, what="the run after the scan error")
                assert t.is_alive()
                s.srv.stop_poll()
            assert not t.is_alive()
        assert len(calls) == 3, calls
        failed = log_lines(log, "failed")
        assert failed == ["zennotes: the run failed: RuntimeError", "zennotes: poll failed: OSError"], failed
        assert "fake-secret" not in log.text() and "weight 7" not in log.text(), log.text()


# MCT-003 AC77 — with no MACTRACK_VAULT, the server start writes exactly one log line about the vault
# and starts no poll thread; timer syncs and poll periods write no more lines about the vault, and the
# bridge opens no vault folder and writes no zennotes.json
def test_server_start_vault_unset_log():
    from sources import zennotes as zn

    base = Path(tempfile.mkdtemp(prefix="vault-unset-", dir=TEST_HOME))
    vault = base / "vault"
    vault.mkdir()
    opened = []

    def refuse(*a, **kw):
        opened.append(a)
        raise AssertionError("the bridge opened a vault")
    fake = FakeSync()
    try:
        with env(MACTRACK_VAULT=None, XDG_STATE_HOME=str(base / "state")), \
                replace_attr(zn, "open_root", refuse), replace_attr(zn, "poll_state", refuse), \
                InProcess(sync=fake) as s, capture_log() as log:
            assert s.srv.start_poll(0.05) is None and s.srv.poll_thread is None
            timer_ticks(s, period=0.05, count=3)
            wait_until(lambda: len(fake.calls) >= 3 and lock_free(s.srv.lock_path), what="three timer syncs")
            time.sleep(0.3)  # some poll periods
            assert not any(t.name == "zennotes-poll" for t in threading.enumerate())
        assert log_lines(log, "vault") == ["zennotes: the vault is not set (MACTRACK_VAULT)"], log.text()
        assert opened == [] and list(vault.iterdir()) == []
        assert not (base / "state" / "mactrack" / "zennotes.json").exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)


# ---- Review fixes of the bridge (2026-11-26) ------------------------------------------------------------

RETYPE_LINE = "the event note does not show the status"


# MCT-003 review fix 1 — a type change does not end a pending edit: a pending `due` becomes a pending
# `when` (and the reverse), a pending `status` stays in the snapshot with one log line and no value,
# the number of pending edits stays, and --accept-edits sends them with the origin `zennotes`
def test_bridge_pending_type_change():
    x = "2026-12-09T08:00"
    for back in (False, True):
        with local_zone("EST5"), bridge_env() as b:
            tasks = [dict(t, due=BR_D[0]) for t in BR_TASKS[:3]]
            b.ingest("avenue", tasks)
            assert b.run().error is False
            ids = b.ids()
            for n in (1, 2, 3):
                edit_note(task_note(b, n), status="done", due=x)
            with capture_log() as log:
                assert b.run().error is False
            assert all_overrides(b) == {} and log_lines(log, PENDING_LINE) == [pending_line(6)], log.text()
            # The item k1 becomes an event: its kind changes to `midterm`, and it has a due.
            b.ingest("avenue", [dict(tasks[0], title="Midterm 1")] + tasks[1:])
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().error is False
            assert cb.overrides == [], cb.overrides
            assert log_lines(log, PENDING_LINE) == [pending_line(6)], log.text()
            assert len(log_lines(log, RETYPE_LINE)) == 1 and x not in log.text(), log.text()
            assert pending_of(b, "k1") == {"status": "done", "when": x}, pending_of(b, "k1")
            one = note_fields(task_note(b, 1))
            assert one["page-type"] == ["event"] and one["when"] == [x], one
            assert "status" not in one and "due" not in one, one
            # A second run keeps the pending edits, with no new line about the status.
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().written == []
            assert cb.overrides == [] and log_lines(log, PENDING_LINE) == [pending_line(6)], log.text()
            assert log_lines(log, RETYPE_LINE) == [], log.text()
            if back:
                # The item becomes a task again: the pending `when` becomes a pending `due`, and the
                # note shows the pending status again.
                b.ingest("avenue", tasks)
                with record_callbacks() as cb, capture_log() as log:
                    assert b.run().error is False
                assert cb.overrides == [] and log_lines(log, PENDING_LINE) == [pending_line(6)], log.text()
                assert pending_of(b, "k1") == {"status": "done", "due": x}, pending_of(b, "k1")
                one = note_fields(task_note(b, 1))
                assert one["status"] == ["done"] and one["due"] == [x] and "when" not in one, one
            with capture_log() as log:
                assert cli_bridge(["--zennotes", "--accept-edits"], b.db) == (0, "")
            o = all_overrides(b)
            assert set(o) == {ids["k1"], ids["k2"], ids["k3"]}, o
            for v in o.values():
                assert set(v) == {"done", "due"} and v["done"]["value"] is True, v
                assert v["due"]["value"] == x and v["due"]["origin"] == v["done"]["origin"] == "zennotes", v
            assert all(pending_of(b, f"k{n}") == {} for n in (1, 2, 3))
            assert log_lines(log, PENDING_LINE) == [] and len(log_lines(log, OVERRIDE_LINE)) == 6, log.text()
            with record_callbacks() as cb:
                b.run()
            assert cb.overrides == [], cb.overrides


# MCT-003 review fix 2 (AC35, AC123, AC124) — after the run recorded the delete of an adopted note, a
# new marked note at the same path with no `mactrack_id` is a new note of the user: it gives a new
# manual item, and the old item does not get it; the old note is not made again
def test_bridge_new_note_at_deleted_path():
    with bridge_env() as b:
        folder = b.bridge / "MATH 1ZA3"
        note = user_note(folder / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\n---\n")
        with capture_log():
            assert b.run().error is False
        rows = manual_rows(b)
        old = next(iter(rows))
        note.unlink()
        with capture_log():
            assert b.run().error is False
        assert b.snap()["items"][str(old)]["deleted"] is True
        user_note(folder / "Mine.md", "---\ntags: [task]\ntitle: fake-other\n---\n")
        with capture_log() as log:
            assert b.run().error is False
        now = manual_rows(b)
        new = [i for i in now if i != old]
        assert len(now) == 2 and now[old] == rows[old] and [now[i] for i in new] == [("MATH 1ZA3", "fake-other")], now
        assert len(log_lines(log, NEW_ITEM_LINE)) == 1, log.text()
        fields = note_fields(folder / "Mine.md")
        assert fields["mactrack_id"] == [str(new[0])] and fields["title"] == ["fake-other"], fields
        assert view_item(b, old)["title"] == "fake-mine"
        assert b.snap()["items"][str(old)]["deleted"] is True
        # Later runs make no other item, and do not make the note of the old item again.
        for _ in range(2):
            with record_callbacks() as cb, capture_log():
                assert b.run().written == []
            assert cb.created == [] and cb.overrides == []
        assert md_files(folder) == ["MATH 1ZA3.md", "Mine.md"], md_files(folder)


# MCT-003 review fix 3 (AC14) — a database from before the AUTOINCREMENT migration (review 2 fix 1)
# gave the id of a deleted row with the highest id to the next row; after a run marked the record of
# the deleted item, the new item with the same id does not get the old note: it gets a new note in
# its own course folder, and the old note keeps `mactrack_missing: true` and its values
def test_bridge_reused_id():
    import server

    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[3:4])
        old = server.create_item(str(b.db), {"course": "MATH 1ZA3", "title": "Own quiz", "weight": 4})
        assert b.run().error is False
        own = b.bridge / "MATH 1ZA3" / "Own quiz.md"
        assert server.delete_item(str(b.db), old) is True
        assert b.run().error is False
        before = own.read_bytes()
        assert note_fields(own)["mactrack_missing"] == ["true"]
        new = server.create_item(str(b.db), {"course": "PHYS 1D03", "title": "Other lab", "weight": 7})
        # The precondition: the new item has the same id, as an old database gave it. The schema now
        # has AUTOINCREMENT, so the test gives the id itself.
        assert new != old, (new, old)
        with sqlite3.connect(b.db) as c:
            c.execute("UPDATE items SET id = ? WHERE id = ?", (old, new))
        c.close()
        new = old
        with capture_log() as log:
            assert b.run().error is False
        assert own.read_bytes() == before
        other = b.bridge / "PHYS 1D03" / "Other lab.md"
        fields = note_fields(other)
        assert fields["mactrack_id"] == [str(new)] and fields["title"] == ["Other lab"], fields
        assert fields["weight"] == ["7"] and "mactrack_missing" not in fields, fields
        assert "copy" not in log.text(), log.text()
        for _ in range(2):
            with record_callbacks() as cb, capture_log() as log:
                assert b.run().written == []
            assert cb.overrides == [] and log.records == [], log.text()
        assert own.read_bytes() == before and note_fields(other)["title"] == ["Other lab"]


# MCT-003 review fix 4 (AC20) — a run that writes an existing note keeps the permission bits of the
# note, as zn writeFileAtomic() does: a note with mode 0600 or 0640 keeps that mode
def test_bridge_write_keeps_mode():
    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:2])
        assert b.run().error is False
        for n, mode in ((1, 0o600), (2, 0o640)):
            os.chmod(task_note(b, n), mode)
        b.ingest("avenue", [dict(t, weight=5) for t in BR_TASKS[:2]])
        result = b.run()
        assert result.error is False and len(result.written) == 2, result.written
        for n, mode in ((1, 0o600), (2, 0o640)):
            assert note_fields(task_note(b, n))["weight"] == ["5"], n
            got = os.stat(task_note(b, n)).st_mode & 0o7777
            assert got == mode, (n, oct(got))


# MCT-003 review fix 5 (AC20) — a user save after the run read a note and before the run writes it
# is not lost: the run skips the note with one log line (the path, no value), and the next run reads
# the saved note again; the same applies to a course note and to the note of a deleted item
CHANGED_LINE = "it changed after the read"


def test_bridge_save_during_run():
    import server
    from sources import zennotes as zn

    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:1])
        gone = server.create_item(str(b.db), {"course": "MATH 1ZA3", "title": "Own quiz"})
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        names = ("Task 1.md", "MATH 1ZA3.md", "Own quiz.md")
        b.ingest("avenue", [dict(BR_TASKS[0], weight=50, mark=8, out_of=10)])
        assert server.delete_item(str(b.db), gone) is True

        def save(dir_fd, name):
            if name in names:
                p = folder / name
                p.write_text(p.read_text(encoding="utf-8") + "fake-user text\n", encoding="utf-8")
        with replace_attr(zn, "_before_write", save), capture_log() as log:
            result = b.run()
        assert result.error is False and result.written == [], result.written
        assert sorted(log_lines(log, CHANGED_LINE)) == sorted(
            f"zennotes: skipped note {'MATH 1ZA3/' + n!r}, {CHANGED_LINE}; the next run reads it again"
            for n in names), log.text()
        assert "fake-user" not in log.text() and bridge_temps(b.bridge) == [], log.text()
        assert all((folder / n).read_text(encoding="utf-8").endswith("fake-user text\n") for n in names)
        with capture_log():
            assert b.run().error is False
        assert all((folder / n).read_text(encoding="utf-8").endswith("fake-user text\n") for n in names)
        assert note_fields(folder / "Task 1.md")["weight"] == ["50"]
        assert "grade" in note_fields(folder / "MATH 1ZA3.md")
        assert note_fields(folder / "Own quiz.md")["mactrack_missing"] == ["true"]


# MCT-003 review fix 6 (AC105, AC124) — a skipped file does not stop the remake of a deleted note of a
# site item; only a skipped folder can hold a moved note. A note with frontmatter that the reader
# cannot read (AC71) keeps its item also with no snapshot record: no second note `<title> (2).md`
def test_bridge_skipped_file_no_hide():
    with bridge_env() as b:
        b.ingest("avenue", BR_ITEMS[:2])
        assert b.run().error is False
        folder = b.bridge / "MATH 1ZA3"
        (folder / "Quiz 1.md").unlink()
        # Skipped files at other paths: a hard-linked note, a link to a file and a FIFO.
        other = user_note(folder / "Other.md", "---\ntitle: fake-other\n---\n")
        os.link(other, b.base / "twin.md")
        os.symlink(other, folder / "Link.md")
        os.mkfifo(folder / "Pipe.md")
        with capture_log() as log:
            assert b.run().error is False
        assert "MATH 1ZA3/Quiz 1.md" in md_files(b.bridge), md_files(b.bridge)
        assert note_fields(folder / "Quiz 1.md")["mactrack_id"] == [str(b.ids()["q1"])]
        assert log_lines(log, "skipped entry") == [], log.text()
    for change in ("absent", "no record"):
        with bridge_env() as b:
            b.ingest("avenue", BR_ITEMS[:2])
            assert b.run().error is False
            note = b.bridge / "MATH 1ZA3" / "Quiz 1.md"
            note.write_bytes(note.read_bytes().replace(b"---\n", b"---\nplan:\n  week: 1\n", 1))
            data = note.read_bytes()
            if change == "absent":
                b.snapshot.unlink()
            else:
                b.snapshot.write_text(json.dumps(dict(b.snap(), items={})))
            for _ in range(2):
                with capture_log():
                    assert b.run().error is False, change
                assert note.read_bytes() == data, change
                assert len([p for p in md_files(b.bridge) if "Quiz 1" in p]) == 1, (change, md_files(b.bridge))


# MCT-003 review fix 7 (AC11, AC76, AC90) — with no snapshot record (an absent file, a bad file, or no
# record for the note), a note keeps its `title`, also in later runs; a note with no `title` key gets
# the MACTrack title, and later MACTrack titles go into it again
def test_bridge_no_record_title_kept():
    cases = [("absent", lambda b: b.snapshot.unlink()),
             ("bad", lambda b: b.snapshot.write_text("{not json")),
             ("no record", lambda b: b.snapshot.write_text(json.dumps(dict(b.snap(), items={}))))]
    for case, change in cases:
        with bridge_env() as b:
            b.ingest("avenue", BR_TASKS[:2])
            assert b.run().error is False
            edit_note(task_note(b, 1), title="fake-user title")
            edit_note(task_note(b, 2), remove=("title",))
            change(b)
            b.ingest("avenue", [dict(t, title=t["title"] + " new") for t in BR_TASKS[:2]])
            for _ in range(2):
                with capture_log():
                    assert b.run().error is False, case
                assert note_fields(task_note(b, 1))["title"] == ["fake-user title"], case
                assert note_fields(task_note(b, 2))["title"] == ["Task 2 new"], case
            b.ingest("avenue", [dict(t, title=t["title"] + " later") for t in BR_TASKS[:2]])
            with capture_log():
                assert b.run().error is False, case
            assert note_fields(task_note(b, 1))["title"] == ["fake-user title"], case
            assert note_fields(task_note(b, 2))["title"] == ["Task 2 later"], case
            assert all_overrides(b) == {}, case


# MCT-003 review fix 8 (AC52) — a user save during a run, in a note that the run does not write, starts
# a poll run: the poll base after the run has the mtimes that the run read and the mtimes of its own
# writes, not a new scan; the writes of the run start no poll run; poll_state() makes no bridge folder
def test_poll_base_from_run():
    from sources import zennotes as zn

    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:2])
        with capture_log():
            assert b.run().error is False
        ids = b.ids()
        runs = []

        def run():
            runs.append(1)
            return b.run()
        with InProcess() as s:
            s.srv.bridge = run
            t = poll_started(s, 3600)  # the test calls poll_once() itself
            # The writes of a run start no poll run.
            b.ingest("avenue", [dict(BR_TASKS[0], weight=5), BR_TASKS[1]])
            with capture_log():
                s.srv.locked_bridge()
            assert runs == [1] and note_fields(task_note(b, 1))["weight"] == ["5"]
            assert s.srv.poll_once() is False and runs == [1]
            # The user saves Task 2 while the run writes Task 1.
            saved = []

            def save(dir_fd, name):
                if name == "Task 1.md" and not saved:
                    saved.append(name)
                    edit_note_later(task_note(b, 2), weight=9)
            b.ingest("avenue", [dict(BR_TASKS[0], weight=6), BR_TASKS[1]])
            with replace_attr(zn, "_before_write", save), capture_log():
                s.srv.locked_bridge()
            assert saved and runs == [1, 1] and weight_override(b, ids["k2"]) is None
            with capture_log():
                assert s.srv.poll_once() is True
            assert runs == [1, 1, 1] and weight_override(b, ids["k2"]) == 9
            assert s.srv.poll_once() is False
            s.srv.stop_poll()
        assert not t.is_alive()
    # poll_state() of a vault with no bridge folder is an empty state, and it makes no folder.
    with vault_env() as v:
        config, _ = zn.config()
        assert zn.poll_state(config) == {} and list(v.vault.iterdir()) == []


# MCT-003 review fix 9 (AC16, AC63) — a symbolic link or a FIFO that a program puts at the name of a
# note after the read is a skip with the log line "not a regular file", not the line of a new note
# whose name another program took; the run has no error and writes nothing through the link
def test_bridge_not_regular_at_write():
    from sources import zennotes as zn

    for kind in ("link", "fifo"):
        with bridge_env() as b:
            b.ingest("avenue", BR_TASKS[:1])
            assert b.run().error is False
            note = task_note(b, 1)
            target = b.base / "target.md"
            target.write_text("fake-target\n")

            def swap(dir_fd, name):
                if name == "Task 1.md":
                    note.unlink()
                    if kind == "link":
                        os.symlink(target, note)
                    else:
                        os.mkfifo(note)
            b.ingest("avenue", [dict(BR_TASKS[0], weight=5)])
            with replace_attr(zn, "_before_write", swap), capture_log() as log:
                result = b.run()
            assert result.error is False and result.written == [], (kind, result.written)
            assert log_lines(log, "'MATH 1ZA3/Task 1.md'") == [
                "zennotes: skipped note 'MATH 1ZA3/Task 1.md', not a regular file"], (kind, log.text())
            assert target.read_text() == "fake-target\n" and bridge_temps(b.bridge) == [], kind


# The items table of the schema before MCT-003 review 2 fix 1: INTEGER PRIMARY KEY with no
# AUTOINCREMENT, so SQLite can give the id of a deleted row with the highest id to a new row.
OLD_SCHEMA = """
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY, course TEXT, source TEXT, source_id TEXT, title TEXT, kind TEXT,
  due TEXT, weight REAL, done INTEGER, mark REAL, out_of REAL, url TEXT, progress TEXT,
  closed INTEGER, missing INTEGER DEFAULT 0, overridden TEXT DEFAULT '{}',
  UNIQUE(source, source_id));
CREATE TABLE IF NOT EXISTS courses(code TEXT PRIMARY KEY, weights TEXT);
CREATE TABLE IF NOT EXISTS status(source TEXT PRIMARY KEY, status TEXT, error TEXT, synced_at TEXT);
"""


def schema_dump(db):
    """Give the rows of each table of db (also sqlite_sequence), the SQL of the items table and its
    indexes, and the integrity check result."""
    c = sqlite3.connect(db)
    try:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        rows_ = {t: c.execute(f'SELECT * FROM "{t}" ORDER BY 1').fetchall() for t in tables}
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name = 'items'").fetchone()[0]
        indexes = sorted(r[1] for r in c.execute("PRAGMA index_list(items)"))
        check = c.execute("PRAGMA integrity_check").fetchone()[0]
        return rows_, sql, indexes, check
    finally:
        c.close()


def old_db(path):
    """Make a database with the old schema at path, with synced rows, overrides, manual items, a
    deleted manual item, courses and a status. Give the id of each manual item that stays."""
    import server

    c = sqlite3.connect(path)
    c.executescript(OLD_SCHEMA)
    c.close()
    server.ingest(str(path), {"source": "avenue", "status": "ok", "items": BR_ITEMS[:2],
                              "weights": [{"course": "MATH 1ZA3", "name": "fake-cat", "value": "10"}]})
    first_id = min(server.course_view(str(path))["items"], key=lambda i: i["id"])["id"]
    assert server.set_override(str(path), first_id, {"weight": 9, "done": True}, origin="zennotes")
    kept = [server.create_item(str(path), {"course": "MATH 1ZA3", "title": f"Own {n}", "weight": n})
            for n in (1, 2)]
    gone = server.create_item(str(path), {"course": "MATH 1ZA3", "title": "Own 3"})
    assert server.delete_item(str(path), gone) is True
    return kept


# MCT-003 review 2 fix 1 — items.id is INTEGER PRIMARY KEY AUTOINCREMENT, so a new item never gets
# the id of a deleted item. create_schema() rebuilds the items table of an old database once, in one
# transaction, with the same rows, ids and columns, the UNIQUE index and the sqlite_sequence value
# of the maximum id; the other tables do not change; a second call changes nothing. The startup of
# --sync and --zennotes also does the rebuild.
def test_items_id_autoincrement():
    import server

    d = Path(tempfile.mkdtemp(dir=TEST_HOME))
    # A new database gets AUTOINCREMENT, and a delete of the highest id gives no reuse.
    new_db = d / "new.db"
    server.create_schema(str(new_db))
    assert "AUTOINCREMENT" in schema_dump(new_db)[1].upper()
    one = server.create_item(str(new_db), {"course": "MATH 1ZA3", "title": "Own 1"})
    assert server.delete_item(str(new_db), one) is True
    assert server.create_item(str(new_db), {"course": "MATH 1ZA3", "title": "Own 2"}) > one
    # An old database migrates with identical rows in each table.
    db = d / "old.db"
    kept = old_db(db)
    before_rows, before_sql, before_indexes, _ = schema_dump(db)
    assert "AUTOINCREMENT" not in before_sql.upper() and "sqlite_sequence" not in before_rows
    server.create_schema(str(db))
    rows_, sql, indexes, check = schema_dump(db)
    assert "AUTOINCREMENT" in sql.upper() and check == "ok", (sql, check)
    max_id = max(r[0] for r in before_rows["items"])
    assert rows_.pop("sqlite_sequence") == [("items", max_id)]
    assert rows_ == before_rows, (rows_, before_rows)
    assert len(indexes) == len(before_indexes) == 1, (indexes, before_indexes)
    assert [r[0] for r in rows_["items"] if r[2] == "manual"] == kept
    # A second call changes nothing.
    server.create_schema(str(db))
    assert schema_dump(db) == (dict(rows_, sqlite_sequence=[("items", max_id)]), sql, indexes, "ok")
    # A delete of the highest id and a new item give a new id.
    assert server.delete_item(str(db), kept[-1]) is True
    assert server.create_item(str(db), {"course": "MATH 1ZA3", "title": "Own 4"}) > kept[-1]
    assert server.create_item(str(db), {"course": "MATH 1ZA3", "title": "Own 5"}) > max_id
    # An old database with no item migrates with the sequence value 0.
    empty = d / "empty.db"
    c = sqlite3.connect(empty)
    c.executescript(OLD_SCHEMA)
    c.close()
    server.create_schema(str(empty))
    rows_, sql, _, check = schema_dump(empty)
    assert "AUTOINCREMENT" in sql.upper() and check == "ok" and rows_["sqlite_sequence"] == [("items", 0)], rows_
    # Review 3 fix 5: the migration makes a custom index and a trigger of the old table again.
    own = d / "own.db"
    old_db(own)
    c = sqlite3.connect(own)
    c.executescript("""
        CREATE INDEX fake_idx ON items(course, title);
        CREATE TABLE fake_log(id INTEGER);
        CREATE TRIGGER fake_trg AFTER INSERT ON items BEGIN INSERT INTO fake_log VALUES (NEW.id); END;
    """)
    c.close()

    def extras(path):
        c = sqlite3.connect(path)
        try:
            return sorted(c.execute("SELECT type, name, sql FROM sqlite_master WHERE tbl_name = 'items' "
                                    "AND type IN ('index', 'trigger') AND sql IS NOT NULL"))
        finally:
            c.close()
    before = extras(own)
    assert [r[1] for r in before] == ["fake_idx", "fake_trg"], before
    server.create_schema(str(own))
    assert "AUTOINCREMENT" in schema_dump(own)[1].upper() and extras(own) == before
    new_id = server.create_item(str(own), {"course": "MATH 1ZA3", "title": "Own 6"})
    assert schema_dump(own)[0]["fake_log"] == [(new_id,)]
    # The startup of --sync and of --zennotes migrates an old database.
    with bridge_env():
        for argv in (["--sync"], ["--zennotes"]):
            other = d / f"cli-{argv[0][2:]}.db"
            old_db(other)
            with capture_log():
                cli(argv, other, fake_sync(ALL_OK))
            assert "AUTOINCREMENT" in schema_dump(other)[1].upper(), argv
    shutil.rmtree(d, ignore_errors=True)


class FailAt:
    """A connection for migrate_items() that raises an error before the first statement that starts
    with `at`. With end=True, it ends the transaction first, as SQLITE_FULL can do."""

    def __init__(self, c, at, end=False):
        self.c, self.at, self.end = c, at, end

    def __getattr__(self, name):
        return getattr(self.c, name)

    def __setattr__(self, name, value):
        if name == "isolation_level":
            self.c.isolation_level = value
        else:
            object.__setattr__(self, name, value)

    def execute(self, sql, *args):
        if sql.startswith(self.at):
            if self.end:
                self.c.execute("ROLLBACK")
            raise sqlite3.OperationalError("fake-failure")
        return self.c.execute(sql, *args)


# MCT-003 review 3 fix 3 (AC130) — a failure in the migration keeps the old table and its rows,
# and the first error goes to the caller, also when the error ended the transaction
def test_items_migrate_failure():
    import server

    d = Path(tempfile.mkdtemp(dir=TEST_HOME))
    for n, (at, end) in enumerate([("DROP TABLE items", False), ("ALTER TABLE", False),
                                   ("INSERT INTO items_new", True)]):
        db = d / f"old-{n}.db"
        old_db(db)
        before = schema_dump(db)
        c = sqlite3.connect(db)
        try:
            server.migrate_items(FailAt(c, at, end))
            raise AssertionError("no error")
        except sqlite3.OperationalError as e:
            assert str(e) == "fake-failure", (at, e)
        finally:
            c.close()
        assert schema_dump(db) == before, at
        # The next start migrates the database.
        server.create_schema(str(db))
        assert "AUTOINCREMENT" in schema_dump(db)[1].upper(), at
    shutil.rmtree(d, ignore_errors=True)


# MCT-003 review 3 fix 1 (AC130) — an old items table with a column that ITEMS_COLUMNS does not
# have stays unchanged, and the start writes one log line
def test_items_migrate_unknown_column():
    import server

    d = Path(tempfile.mkdtemp(dir=TEST_HOME))
    db = d / "old.db"
    old_db(db)
    c = sqlite3.connect(db)
    c.execute("ALTER TABLE items ADD COLUMN fake_extra TEXT")
    c.execute("UPDATE items SET fake_extra = 'fake-value'")
    c.commit()
    c.close()
    before = schema_dump(db)
    for _ in range(2):
        with capture_log() as log:
            server.create_schema(str(db))
        assert log_lines(log, "database:") == [
            "database: items has unknown columns fake_extra; the AUTOINCREMENT migration did not occur"
        ], log.text()
        assert schema_dump(db) == before
    shutil.rmtree(d, ignore_errors=True)


# MCT-003 review 2 fix 1 (AC104, AC129) — an adopted item that the user deletes on the page does not
# give its id to a new item: the new item gets its own note, and the run writes no line of a deleted
# note for it
def test_bridge_new_item_after_adopted_delete():
    import server

    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:1])
        assert b.run().error is False
        mine = user_note(b.bridge / "MATH 1ZA3" / "Mine.md", "---\ntags: [task]\ntitle: fake-mine\n---\n")
        with capture_log():
            assert b.run().error is False
        adopted = int(note_fields(mine)["mactrack_id"][0])
        assert server.delete_item(str(b.db), adopted) is True
        with capture_log():
            assert b.run().error is False
        new = server.create_item(str(b.db), {"course": "MATH 1ZA3", "title": "Own new"})
        assert new != adopted, new
        with capture_log() as log:
            assert b.run().error is False
        assert "user deleted" not in log.text(), log.text()
        assert note_fields(b.bridge / "MATH 1ZA3" / "Own new.md")["mactrack_id"] == [str(new)]


# MCT-003 review 2 fix 2 (AC98, AC99, AC103, AC105) — a note that the user moves and that the run
# then skips does not give its item a second note. For a skip with a read text (AC103, not UTF-8),
# read_loose() gives the `mactrack_id`, also under a new file name. For a skip with no read (a hard
# link, a note above MAX_NOTE_BYTES), a skipped file with the file name of the snapshot path stops
# the new note; a skipped file with another name does not stop the remake of a deleted note (AC124).
# Review 3 fix 4: a skip with a read text but no `mactrack_id` that read_loose() can find also stops
# the new note by its file name
def test_bridge_moved_skipped_note():
    from sources import zennotes as zn

    for change in ("large", "link", "utf8", "changing", "noid-utf8", "noid-frontmatter"):
        with bridge_env() as b:
            b.ingest("avenue", BR_TASKS[:2])
            assert b.run().error is False
            folder = b.bridge / "MATH 1ZA3"
            (folder / "sub").mkdir()
            name = "Task 1.md" if change in ("large", "link", "noid-utf8", "noid-frontmatter") else "Renamed.md"
            moved = folder / "sub" / name
            os.rename(task_note(b, 1), moved)
            if change == "large":
                with open(moved, "ab") as f:
                    f.write(b"x" * (zn.MAX_NOTE_BYTES + 1))
            elif change == "link":
                os.link(moved, b.base / "twin.md")
            elif change == "utf8":
                with open(moved, "ab") as f:
                    f.write(b"fake-\xff\xfe\n")
            elif change == "noid-utf8":
                moved.write_bytes(b"---\ntags: [task]\ntitle: fake-\xff\n---\n")
            elif change == "noid-frontmatter":
                moved.write_bytes(b"---\ntags: [task]\ntitle: |\n  fake-block\n---\n")
            # A skipped file with another name: the deleted note of Task 2 comes back (AC124).
            big = user_note(folder / "Big.md", "---\ntitle: fake-big\n---\n")
            with open(big, "ab") as f:
                f.write(b"x" * (zn.MAX_NOTE_BYTES + 1))
            task_note(b, 2).unlink()
            data = moved.read_bytes()

            def grow(dir_fd, n):
                if n == name:
                    with open(moved, "ab") as f:
                        f.write(b"y\n")
            for _ in range(2):
                with replace_attr(zn, "_after_read", grow if change == "changing" else None), \
                        capture_log() as log:
                    assert b.run().error is False, (change, log.text())
                assert md_files(b.bridge) == ["MATH 1ZA3/Big.md", "MATH 1ZA3/MATH 1ZA3.md",
                                              "MATH 1ZA3/Task 2.md", f"MATH 1ZA3/sub/{name}"], (change, md_files(b.bridge))
                if change != "changing":
                    assert moved.read_bytes() == data, change
            assert note_fields(task_note(b, 2))["mactrack_id"] == [str(b.ids()["k2"])], change


# MCT-003 review 2 fix 3 (AC123, AC124) — a note that the user deletes after the read and before the
# write is a skip with the log line of a changed note, not an error of the run; the run makes no file
# at its name, and the next run handles the delete: it makes the note of the site item again
def test_bridge_delete_before_write():
    from sources import zennotes as zn

    with bridge_env() as b:
        b.ingest("avenue", BR_TASKS[:2])
        assert b.run().error is False
        note = task_note(b, 1)

        def remove(dir_fd, name):
            if name == "Task 1.md":
                note.unlink()
        b.ingest("avenue", [dict(t, weight=5) for t in BR_TASKS[:2]])
        with replace_attr(zn, "_before_write", remove), capture_log() as log:
            result = b.run()
        assert result.error is False, log.text()
        assert result.written == ["MATH 1ZA3/Task 2.md"], result.written
        assert log_lines(log, "'MATH 1ZA3/Task 1.md'") == [
            "zennotes: skipped note 'MATH 1ZA3/Task 1.md', it changed after the read; the next run reads it again"
        ], log.text()
        assert not note.exists() and bridge_temps(b.bridge) == []
        with capture_log() as log:
            assert b.run().error is False, log.text()
        fields = note_fields(note)
        assert fields["mactrack_id"] == [str(b.ids()["k1"])] and fields["weight"] == ["5"], fields
        assert md_files(b.bridge) == ["MATH 1ZA3/MATH 1ZA3.md", "MATH 1ZA3/Task 1.md", "MATH 1ZA3/Task 2.md"]


if __name__ == "__main__":
    failed = 0
    for name, fn in [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]:
        try:
            fn()
            print(f"ok   {name}")
        except Exception as e:
            failed += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")
            if "-v" in sys.argv:
                traceback.print_exc()
    sys.exit(1 if failed else 0)
