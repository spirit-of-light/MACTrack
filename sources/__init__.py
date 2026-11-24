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
