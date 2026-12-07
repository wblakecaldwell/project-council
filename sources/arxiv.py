"""arXiv: new papers by category, and paper search for prior art."""
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

from .http import clip, get

ATOM = "{http://www.w3.org/2005/Atom}"


def _parse(xml):
    out = []
    for e in ET.fromstring(xml).findall(ATOM + "entry"):
        aid = e.findtext(ATOM + "id", "").rsplit("/abs/", 1)[-1]
        out.append({
            "kind": "arxiv", "id": aid,
            "title": clip(e.findtext(ATOM + "title"), 200),
            "summary": clip(e.findtext(ATOM + "summary"), 700),
            "published": e.findtext(ATOM + "published", "")[:10],
            "url": "https://arxiv.org/abs/" + aid,
        })
    return out


def recent(spec):
    """spec: {"type": "arxiv", "categories": [...], "per_category": 14, "days": 7}"""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=spec.get("days", 7))).strftime("%Y-%m-%d")
    out = []
    for cat in spec.get("categories", []):
        url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({
            "search_query": "cat:" + cat, "sortBy": "submittedDate", "sortOrder": "descending",
            "max_results": spec.get("per_category", 14)})
        out += [p for p in _parse(get(url)) if p["published"] >= cutoff]
        time.sleep(3)  # arXiv asks for a pause between API calls
    return out


def search(query, n=4):
    terms = [t for t in query.replace('"', " ").split() if len(t) > 2][:8]
    url = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode(
        {"search_query": " AND ".join("all:" + t for t in terms), "max_results": n,
         "sortBy": "relevance"})
    return _parse(get(url))
