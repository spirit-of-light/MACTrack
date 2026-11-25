"""The HTTP client of the backend: a cookie jar, HTTPS only, and a host allowlist for each hop.

The client does the redirects itself, one hop at a time, so the allowlist applies to each hop
(spec MCT-001 AC21, AC22). Each request has the User-Agent USER_AGENT (AC23). The client records
each cookie that it receives, with the time at which it received it (AC16, AC61).

No error text from this module contains a query string, a cookie value or a response body (AC12,
AC13). The query string of a URL can hold a secret, for example the OAuth `code=` value of a redirect.

The transport is a callable that gets a Request and gives a Reply. The default transport is urllib
with no automatic redirect. The tests give a fake transport, so no test sends a request to a site (AC60).
"""
import http.client
import http.cookiejar
import json as jsonlib
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from urllib.parse import urlencode, urljoin, urlsplit

from . import HOSTS, USER_AGENT
from .session import Cookie

# The hosts that the client can send a request to: the seven hosts of AC4 without the first dot.
ALLOWED_HOSTS = frozenset(h.lstrip(".") for h in HOSTS)
REDIRECTS = frozenset((301, 302, 303, 307, 308))
MAX_REDIRECTS = 20
MAX_BODY = 32 * 1024 * 1024  # the maximum size of a response body in bytes (risk R10)
TIMEOUT = 30  # seconds for each request of the urllib transport
LOGIN_PATH = re.compile(r"log-?in|sign-?in", re.I)  # the login test of get() in background.js (AC32)


class FetchError(Exception):
    """A request failed. The text has no query string and no secret."""


class Refused(FetchError):
    """The client sent no request: the URL is not https, or its host is not in the allowlist (AC21, AC22)."""


class LoginNeeded(Exception):
    """The site answered with a login page: the student must log in (AC32). url has no query string."""

    def __init__(self, url):
        self.url = safe_url(url)
        super().__init__(f"login needed: {self.url}")


@dataclass(frozen=True)
class Request:
    """One request to the transport. The repr does not show the headers or the body, because they
    can hold a cookie value or a SAMLResponse value (AC12)."""
    method: str
    url: str
    headers: dict = field(repr=False)
    body: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Reply:
    """The answer of the transport. headers is a list of (name, value) pairs, with each Set-Cookie
    header as one pair. The repr does not show the headers or the body."""
    status: int
    headers: list = field(default_factory=list, repr=False)
    body: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class Response:
    """The last answer of a request, after the redirects. url is the final URL."""
    status: int
    url: str
    headers: list = field(repr=False)
    body: bytes = field(repr=False)

    @property
    def ok(self):
        return 200 <= self.status < 300

    def header(self, name):
        """Give the first value of the header name (any case), or "" when it is absent."""
        return header(self.headers, name)

    def text(self):
        m = re.search(r"charset=\"?([\w.:-]+)", self.header("Content-Type"), re.I)
        try:
            return self.body.decode(m.group(1) if m else "utf-8", errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")

    def json(self):
        return jsonlib.loads(self.text())


def header(headers, name):
    name = name.lower()
    return next((v for k, v in headers if k.lower() == name), "")


def safe_url(url):
    """Give url with no user info, no query string and no fragment, for an error text or a log (AC13)."""
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return "<bad URL>"
    host = parts.netloc.rpartition("@")[2]
    return f"{parts.scheme}://{host}{parts.path}" if parts.scheme else parts.path


def check_url(url):
    """Raise Refused when the client must not send a request to url.

    The scheme must be https (AC21). The host must be exactly one of ALLOWED_HOSTS (AC22). A URL
    with user info, with a port other than 443, or with a host that ends in a dot is refused, so
    that no other form of a host name can pass the test (risk R7)."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise Refused(f"refused: bad URL {safe_url(url)}") from None
    if parts.scheme.lower() != "https":
        raise Refused(f"refused: not https: {safe_url(url)}")
    if parts.username is not None or parts.password is not None:
        raise Refused(f"refused: user info in {safe_url(url)}")
    if port not in (None, 443):
        raise Refused(f"refused: port {port} in {safe_url(url)}")
    if parts.hostname not in ALLOWED_HOSTS:
        raise Refused(f"refused: host not allowed: {safe_url(url)}")


def domain_match(cookie_host, host):
    """True when a cookie of cookie_host goes to host. A host with a first dot is a domain cookie:
    it goes to that host and to its subdomains. Another host is a host-only cookie: it goes only to that host."""
    if cookie_host.startswith("."):
        return host == cookie_host[1:] or host.endswith(cookie_host)
    return host == cookie_host


def path_match(cookie_path, path):
    """The path match of RFC 6265, section 5.1.4."""
    if path == cookie_path:
        return True
    return path.startswith(cookie_path) and (cookie_path.endswith("/") or path[len(cookie_path)] == "/")


def default_path(path):
    """The default cookie path of RFC 6265, section 5.1.4: the path up to the last "/"."""
    if not path.startswith("/") or path.count("/") == 1:
        return "/"
    return path[:path.rindex("/")]


def parse_set_cookie(text, host, path, now):
    """Make a Cookie from one Set-Cookie header value of a response from host and path (RFC 6265).

    Give None for a header that the client ignores: no name, or a Domain that host does not match.
    A Domain with no dot is also ignored, so that a cookie cannot go to all hosts below a top-level domain."""
    first, *attrs = text.split(";")
    name, eq, value = first.partition("=")
    name, value = name.strip(), value.strip()
    if not eq or not name:
        return None
    cookie_host, cookie_path, secure, expires, max_age = host, None, False, None, None
    for attr in attrs:
        key, _, val = attr.partition("=")
        key, val = key.strip().lower(), val.strip()
        if key == "domain" and val:
            domain = val.lstrip(".").lower()
            if "." not in domain.strip(".") or not domain_match("." + domain, host):
                return None
            cookie_host = "." + domain
        elif key == "path" and val.startswith("/"):
            cookie_path = val
        elif key == "secure":
            secure = True
        elif key == "expires":
            t = http.cookiejar.http2time(val)
            if t is not None:
                expires = int(t)
        elif key == "max-age" and re.fullmatch(r"-?\d+", val):
            max_age = int(val)
    if max_age is not None:  # Max-Age is used before Expires (RFC 6265, section 5.3)
        expires = int(now) + max_age if max_age > 0 else 0
    return Cookie(host=cookie_host, name=name, value=value, path=cookie_path or default_path(path),
                  secure=secure, expires=expires, updated=now)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Give a redirect to the client as a response. The client does each hop itself."""

    def redirect_request(self, *args, **kwargs):
        return None


class UrllibTransport:
    """The default transport: one urllib request, no automatic redirect, no cookie handler.

    It reads at most max_body + 1 bytes of a body, so the client can see a body that is too large."""

    def __init__(self, timeout=TIMEOUT, max_body=MAX_BODY):
        self.timeout, self.max_body = timeout, max_body
        self.opener = urllib.request.build_opener(NoRedirect)

    def __call__(self, req):
        r = urllib.request.Request(req.url, data=req.body, headers=req.headers, method=req.method)
        try:
            with self.opener.open(r, timeout=self.timeout) as resp:
                return Reply(resp.status, list(resp.headers.items()), resp.read(self.max_body + 1))
        except urllib.error.HTTPError as e:  # a 3xx, 4xx or 5xx answer: the client decides
            with e:
                return Reply(e.code, list(e.headers.items()), e.read(self.max_body + 1))
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            reason = getattr(e, "reason", e)
            raise FetchError(f"network error from {safe_url(req.url)}: {type(reason).__name__}") from None


class Client:
    """The HTTP client of one sync. cookies is the first contents of the cookie jar.

    `received` holds each cookie that a response set, in the sequence of receipt. The `updated`
    time of a received cookie is the time of receipt, from clock (AC61)."""

    def __init__(self, cookies=(), transport=None, clock=time.time, max_body=MAX_BODY,
                 max_redirects=MAX_REDIRECTS):
        self.jar = {}
        for c in cookies:
            self.jar[(c.host, c.name, c.path)] = c
        self.transport = transport or UrllibTransport(max_body=max_body)
        self.clock, self.max_body, self.max_redirects = clock, max_body, max_redirects
        self.received = []

    def cookies(self):
        """Give the cookies of the jar that have not expired."""
        now = self.clock()
        return [c for c in self.jar.values() if c.expires is None or c.expires > now]

    def cookie_header(self, url):
        """Give the Cookie header value for url: the jar cookies whose host and path match, longer paths first."""
        parts = urlsplit(url)
        host, path = parts.hostname or "", parts.path or "/"
        https = parts.scheme.lower() == "https"
        match = [c for c in self.cookies()
                 if domain_match(c.host, host) and path_match(c.path, path) and (https or not c.secure)]
        match.sort(key=lambda c: -len(c.path))
        return "; ".join(f"{c.name}={c.value}" for c in match)

    def _receive(self, url, headers):
        parts = urlsplit(url)
        now = self.clock()
        for name, value in headers:
            if name.lower() != "set-cookie":
                continue
            c = parse_set_cookie(value, parts.hostname or "", parts.path or "/", now)
            if c is None:
                continue
            self.received.append(c)
            key = (c.host, c.name, c.path)
            if c.expires is not None and c.expires <= now:
                self.jar.pop(key, None)  # an expired cookie deletes the cookie of the jar
            else:
                self.jar[key] = c

    def _send(self, method, url, body, extra):
        check_url(url)
        # No caller can change the User-Agent (AC23).
        headers = {"Accept": "*/*", **{k: v for k, v in extra.items() if k.lower() != "user-agent"},
                   "User-Agent": USER_AGENT}
        cookie = self.cookie_header(url)
        if cookie:
            headers["Cookie"] = cookie
        reply = self.transport(Request(method, url, headers, body))
        if len(reply.body) > self.max_body:
            raise FetchError(f"response body above {self.max_body} bytes from {safe_url(url)}")
        self._receive(url, reply.headers)
        return reply

    def request(self, method, url, data=None, headers=None, follow=True, resend_hosts=None):
        """Send one request and give the Response. data is bytes, or a dict or a list of (name, value)
        pairs for a form body. With follow, the client follows the redirects, one hop at a time, and
        checks the URL of each hop before it sends the request (AC22). With resend_hosts, a 307 or 308
        sends the body again only to one of these hosts; to another host it raises Refused and sends
        nothing. This does not test the status."""
        extra = dict(headers or {})
        body = data
        if data is not None and not isinstance(data, bytes):
            body = urlencode(data).encode()
            extra.setdefault("Content-Type", "application/x-www-form-urlencoded")
        start = url
        for _ in range(self.max_redirects + 1):
            reply = self._send(method, url, body, extra)
            location = header(reply.headers, "Location")
            if not follow or reply.status not in REDIRECTS or not location:
                return Response(reply.status, url, reply.headers, reply.body)
            url = urljoin(url, location)
            if reply.status == 303 or (reply.status in (301, 302) and method == "POST"):
                method, body = "GET", None  # as a browser does
                extra = {k: v for k, v in extra.items() if k.lower() != "content-type"}
            elif body is not None and resend_hosts is not None and urlsplit(url).hostname not in resend_hosts:
                raise Refused(f"{reply.status} from {safe_url(start)} sends the body to {safe_url(url)}, refused")
        raise FetchError(f"more than {self.max_redirects} redirects from {safe_url(start)}")

    def get(self, url):
        """GET url as get() of background.js does: a 401 or a login path at the end is LoginNeeded (AC32),
        and another status that is not OK is a FetchError."""
        r = self.request("GET", url)
        if r.status == 401 or LOGIN_PATH.search(urlsplit(r.url).path):
            raise LoginNeeded(url)
        if not r.ok:
            raise FetchError(f"{r.status} from {safe_url(url)}")
        return r

    def json(self, url):
        """GET a JSON endpoint as json() of background.js does: a body that is not JSON by its
        Content-Type is a login page (AC32)."""
        r = self.get(url)
        if not re.search("json", r.header("Content-Type"), re.I):
            raise LoginNeeded(url)
        try:
            return r.json()
        except ValueError:
            raise FetchError(f"bad JSON from {safe_url(url)}") from None
