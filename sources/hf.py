"""Hugging Face daily papers: the papers the ML community upvoted on huggingface.co/papers.
A free public API, no key, read by plain code.

spec: {"type": "hf_papers", "name": "Hugging Face daily papers", "id_prefix": "hf",
       "max_items": 15, "min_upvotes": 5, "days": 7}
"""
import re
from datetime import datetime, timedelta, timezone

from .http import clip, get_json

API = "https://huggingface.co/api/daily_papers?limit=100"
_FRAC_RE = re.compile(r"(\.\d+)")


def _parse_iso(val):
    if not val:
        return None
    s = str(val).strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # Python 3.9's fromisoformat only accepts 3 or 6 fractional digits.
    s = _FRAC_RE.sub(lambda m: "." + m.group(1)[1:7].ljust(6, "0"), s, count=1)
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def fetch(spec, get=get_json):
    cutoff = datetime.now(timezone.utc) - timedelta(days=spec.get("days", 7))
    rows = []
    for row in get(API) or []:
        p = row.get("paper") or {}
        when = _parse_iso(row.get("publishedAt") or p.get("publishedAt"))
        if when and when < cutoff:
            continue
        votes = int(p.get("upvotes") or 0)
        if votes < spec.get("min_upvotes", 0) or not p.get("id"):
            continue
        rows.append((votes, p))
    rows.sort(key=lambda r: -r[0])
    prefix = spec.get("id_prefix", "hf")
    out = []
    for votes, p in rows[:spec.get("max_items", 15)]:
        out.append({"kind": "paper", "id": "%s%02d" % (prefix, len(out) + 1),
                    "title": clip("HF papers: %s" % p.get("title", ""), 200),
                    "summary": clip("%s (%d upvotes on Hugging Face)" % (p.get("summary", ""), votes), 700),
                    "url": "https://huggingface.co/papers/%s" % p["id"]})
    return out
