"""MACTrack backend sources: read the browser session, fetch and parse each site.

This package imports only the Python standard library (spec MCT-001 AC1).
"""

# The seven exact cookie hosts (AC4). The sync reads cookies only for these hosts.
HOSTS = (
    "avenue.cllmcmaster.ca",
    "avenue.mcmaster.ca",
    "login.microsoftonline.com",
    ".login.microsoftonline.com",
    "mcmaster.simplesyllabusca.com",
    "www.childsmath.ca",
    "app.crowdmark.com",
)

# The User-Agent of each request of the backend client (AC23). It is the form of the qutebrowser
# User-Agent, so the sites see a browser-like client that contains "QtWebEngine".
USER_AGENT = ("Mozilla/5.0 (X11; FreeBSD amd64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "QtWebEngine/6.9.1 Chrome/130.0.0.0 Safari/537.36")
