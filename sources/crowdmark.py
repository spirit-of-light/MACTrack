"""The Crowdmark fetcher: the port of crowdmark() in background.js (spec MCT-001 AC29).

The fetcher reads the v2 courses and assignments and the v1 results with the client and its cookie
jar. A JSON endpoint that answers with HTML is a login page, so the source is `login needed` (AC32).
The fetcher does not catch errors: an error of one request fails the Crowdmark source.
"""
from urllib.parse import quote

from . import parse

BASE = "https://app.crowdmark.com"
URI_COMPONENT_SAFE = "!'()*"  # the characters that encodeURIComponent() of JavaScript does not encode


def fetch(client):
    """Give {"items": [...]} for all Crowdmark courses. Raise LoginNeeded or FetchError."""
    courses = client.json(f"{BASE}/api/v2/student/courses")
    items = []
    for c in courses["data"]:
        course_id = quote(parse._key(c["id"]), safe=URI_COMPONENT_SAFE)
        assignments = client.json(f"{BASE}/api/v2/student/assignments?filter[course]={course_id}")
        results = {}
        for a in assignments["data"]:
            if parse._truthy(parse._get(a["attributes"], "marks-sent-at")):
                key = parse._key(a["id"])
                results[key] = client.json(f"{BASE}/api/v1/student/results/{key}")
        name = parse._get(c["attributes"], "name")
        for i in parse.crowdmark_items(assignments, results):
            # {...i, course: name} of JavaScript: JSON.stringify omits an undefined course.
            items.append(i if name is parse._UNSET else {**i, "course": name})
    return {"items": items}
