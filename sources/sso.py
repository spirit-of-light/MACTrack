"""The SSO replay: renew the Avenue or the childsmath session with the Microsoft cookies of the jar
(spec MCT-001 AC35-AC40).

The replay starts at the login URL of its source and does each hop itself. A hop is one redirect or
one form submission (AC39). The replay follows only:
- a redirect to a host of the allowlist of the client (AC22);
- a page with one auto-submit form that has a SAMLResponse field, all its fields hidden, method POST,
  and an https action on the form host of the source (AC37, risk R8).
The replay succeeds when it gets an OK answer on the success page of its source. On all other pages,
for example a password, MFA, account picker or "Stay signed in?" page, it submits nothing and stops
(AC40). It also stops before hop MAX_HOPS + 1 (AC39). A stop is LoginNeeded for the source (AC38-AC40).

No log text and no error text has a query string, a cookie value or a form value (AC12, AC13). The
childsmath chain carries an OAuth code in the query string of a redirect (risk R6).
"""
import logging
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from . import html
from .client import REDIRECTS, LoginNeeded, Refused, check_url, safe_url

# The login entry URLs of SITES in extension/parse.js (spec 0002 AC22, AC23), copied as constants.
AVENUE_START = "https://avenue.mcmaster.ca/login.php?target=%2Fd2l%2Fhome"
CHILDSMATH_START = (
    "https://login.microsoftonline.com/44376307-b429-42ad-8c25-28cd496f4772/oauth2/v2.0/authorize"
    "?client_id=9132e1a8-fef6-4c34-bddb-de7608a2381a&response_type=code&response_mode=query"
    "&scope=https%3A%2F%2Fgraph.microsoft.com%2FUser.Read")
MAX_HOPS = 20  # redirects and form submissions together (AC39)

log = logging.getLogger("mactrack")


@dataclass(frozen=True)
class Site:
    """The replay data of one source: the start URL, the success page, and the hosts that a
    SAMLResponse form of this source can post to (risk R8)."""
    start: str
    success_host: str
    success_paths: tuple
    form_hosts: frozenset

    def success(self, url, status):
        parts = urlsplit(url)
        return (200 <= status < 300 and parts.scheme.lower() == "https"
                and parts.hostname == self.success_host and parts.path in self.success_paths)


SITES = {
    # The probe chain ends at /d2l/home on avenue.cllmcmaster.ca (AC35, AC41). The SAMLResponse goes
    # to the SimpleSAMLphp ACS on avenue.mcmaster.ca.
    "avenue": Site(AVENUE_START, "avenue.cllmcmaster.ca", ("/d2l/home", "/d2l/home/"),
                   frozenset({"avenue.mcmaster.ca"})),
    # The childsmath chain is an OAuth code flow with no SAML form. The live check of 2026-11-24 found:
    # Entra authorize -> /childsa/forms/main_login.php -> /childsa/forms/main_intro.php.
    "childsmath": Site(CHILDSMATH_START, "www.childsmath.ca", ("/childsa/forms/main_intro.php",),
                       frozenset({"www.childsmath.ca"})),
}


class ReplayStopped(LoginNeeded):
    """The SSO replay stopped before the success page. The source is `login needed`.
    The text has the URL with no query string, and no cookie or form value."""

    def __init__(self, source, url, why):
        self.url, self.source, self.why = safe_url(url), source, why
        Exception.__init__(self, f"login needed: SSO replay for {source} stopped at {self.url}: {why}")


def saml_form(r, site):
    """Give (action, fields, None) for the auto-submit SAMLResponse form of the page r, else (None, None, why).

    The page must have exactly one form. The form must have method POST, a SAMLResponse field, only
    hidden named fields, and an https action on a form host of the site (AC37, AC38, risk R8)."""
    if not 200 <= r.status < 300:
        return None, None, f"status {r.status}"
    found = html.forms(r.text(), r.url)
    if len(found) != 1:
        return None, None, f"{len(found)} forms on the page" if found else "no redirect and no form"
    form = found[0]
    named = [(n, v, t) for n, v, t in form["inputs"] if n is not None]
    if not any(n == "SAMLResponse" for n, _, _ in named):
        return None, None, "the form has no SAMLResponse field"
    if form["method"] != "post" or any(t != "hidden" for _, _, t in named):
        return None, None, "the form is not an auto-submit form"
    action = form["action"]
    try:
        check_url(action)
    except Refused:
        return None, None, f"the form posts to {safe_url(action)}, refused"
    if urlsplit(action).hostname not in site.form_hosts:
        return None, None, f"the form posts to {safe_url(action)}, refused"
    return action, [(n, v) for n, v, _ in named], None


def replay(client, source):
    """Do the SSO replay of source ("avenue" or "childsmath") with the cookies of client.

    Give the Response of the success page. Raise ReplayStopped (a LoginNeeded) when the replay stops.
    A network error is a FetchError, as in the other requests of the client."""
    site = SITES[source]
    method, url, data, hops = "GET", site.start, None, 0
    while True:
        try:
            r = client.request(method, url, data=data, follow=False)
        except Refused:
            raise stop(source, url, "the URL is not https or its host is not allowed") from None
        if site.success(r.url, r.status):
            log.info("SSO replay for %s reached %s after %d hops", source, safe_url(r.url), hops)
            return r
        location = r.header("Location")
        if r.status in REDIRECTS and location:
            target = urljoin(r.url, location)
            if r.status == 303 or (r.status in (301, 302) and method == "POST"):
                method, data = "GET", None  # as a browser does
            elif method == "POST" and urlsplit(target).hostname not in site.form_hosts:
                # A 307 or 308 sends the form again: only to a form host of the site (risk R8).
                raise stop(source, r.url, f"the form goes again to {safe_url(target)}, refused")
        else:
            target, fields, why = saml_form(r, site)
            if target is None:
                raise stop(source, r.url, why)
            method, data = "POST", fields
        if hops >= MAX_HOPS:
            raise stop(source, r.url, f"more than {MAX_HOPS} hops")
        hops += 1
        url = target


def stop(source, url, why):
    e = ReplayStopped(source, url, why)
    log.warning("%s", e)
    return e
