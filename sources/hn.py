"""Hacker News (via the free Algolia API): popular recent stories, and story search."""
import time
import urllib.parse

from .http import clip, get_json


def recent(spec):
    """spec: {"type": "hn", "min_points": 150, "days": 7, "max_items": 40}"""
    since = int(time.time() - spec.get("days", 7) * 86400)
    url = "https://hn.algolia.com/api/v1/search?" + urllib.parse.urlencode({
        "tags": "story",
        "numericFilters": "points>%d,created_at_i>%d" % (spec.get("min_points", 150), since),
        "hitsPerPage": spec.get("max_items", 40)})
    return [_item(h, True) for h in get_json(url).get("hits", [])]


def search(query, n=4):
    url = "https://hn.algolia.com/api/v1/search?" + urllib.parse.urlencode(
        {"query": query, "tags": "story", "hitsPerPage": n})
    return [_item(h, False) for h in get_json(url).get("hits", [])]


def _item(h, comments):
    extra = ", %s comments" % (h.get("num_comments") or 0) if comments else ""
    return {"kind": "hn", "id": "hn" + h["objectID"], "title": clip(h.get("title"), 200),
            "summary": "%s points%s." % (h.get("points") or 0, extra),
            "url": "https://news.ycombinator.com/item?id=" + h["objectID"]}
