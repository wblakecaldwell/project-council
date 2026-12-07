"""Any RSS or Atom feed: blogs, magazines, newsletters, and YouTube channels
(https://www.youtube.com/feeds/videos.xml?channel_id=<id>)."""
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from .http import clip, get, slug

ATOM = "{http://www.w3.org/2005/Atom}"
MEDIA = "{http://search.yahoo.com/mrss/}"
_FRAC_RE = re.compile(r"(\.\d+)")


def _date(s):
    if not s:
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        raw = str(s).strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        raw = _FRAC_RE.sub(lambda m: "." + m.group(1)[1:7].ljust(6, "0"), raw, count=1)
        try:
            d = datetime.fromisoformat(raw)
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _atom_link(entry):
    links = [el for el in entry.findall(ATOM + "link") if (el.get("href") or "").strip()]
    for el in links:
        rel = (el.get("rel") or "").strip().lower()
        if rel in ("", "alternate"):
            return el.get("href").strip()
    for el in links:
        rel = (el.get("rel") or "").strip().lower()
        if rel not in ("self", "enclosure"):
            return el.get("href").strip()
    return links[0].get("href").strip() if links else ""


def fetch(spec):
    """spec: {"type": "rss", "name": "...", "url": "...", "max_items": 10, "days": 30}"""
    root = ET.fromstring(get(spec["url"]))
    entries = []
    for it in root.iter("item"):  # RSS 2.0
        entries.append((it.findtext("title"), it.findtext("link"),
                        it.findtext("description"), _date(it.findtext("pubDate"))))
    for e in root.iter(ATOM + "entry"):  # Atom (and YouTube)
        summary = (e.findtext(ATOM + "summary") or e.findtext(ATOM + "content") or
                   "".join(x.text or "" for x in e.iter(MEDIA + "description")))
        entries.append((e.findtext(ATOM + "title"), _atom_link(e),
                        summary, _date(e.findtext(ATOM + "published") or e.findtext(ATOM + "updated"))))
    cutoff = datetime.now(timezone.utc) - timedelta(days=spec.get("days", 30))
    prefix = spec.get("id_prefix") or slug(spec.get("name") or spec["url"])
    name = (spec.get("name") or "feed").strip()
    out = []
    for title, link, summary, when in entries:
        if when and when < cutoff:
            continue
        clean_title = clip(title, 200)
        full_title = clip("%s: %s" % (name, clean_title), 200) if clean_title else clip(name, 200)
        out.append({"kind": "feed", "id": "%s%02d" % (prefix, len(out) + 1),
                    "title": full_title,
                    "summary": clip(summary, 600), "url": (link or "").strip()})
        if len(out) >= spec.get("max_items", 10):
            break
    return out
