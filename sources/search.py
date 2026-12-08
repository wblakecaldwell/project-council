"""Prior-art search: real results the Critic must reason over, numbered E1..En.

Callers are expected to pass already-scrubbed idea search_queries; in the pipeline,
engine/pipeline.py (Run.clean_idea) filters queries from Generator, Revise, and Muse
through engine/schemas.py (clean_queries / search_query_problem, including a 4-word
n-gram check against profile.md and notes/). This module executes the given queries
without re-scrubbing (see SECURITY.md for the residual 1–3 word / paraphrase channel).

Providers (a pack picks which ones, in "search"):
  arxiv, s2 (Semantic Scholar), github, hn   free public APIs
  wikipedia                                  free public API
  web                                        the AI's own web search; every link is checked live
"""
import json
import time
import urllib.parse

from engine import untrusted

from . import arxiv, hn, web_scout
from .http import clip, get_json, url_ok


def search_s2(query, n=4):
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode({
        "query": query, "limit": n, "fields": "title,year,url,abstract,citationCount,venue"})
    data = get_json(url, retries=3).get("data", [])
    return [{"kind": "paper", "id": "s2:" + (p.get("paperId") or "")[:10],
             "title": clip(p.get("title"), 200),
             "summary": clip("(%s, %s, %s cites) %s" % (p.get("year"), p.get("venue") or "?",
                                                        p.get("citationCount"), p.get("abstract") or ""), 700),
             "url": p.get("url") or ""} for p in data]


def search_github(query, n=4):
    url = "https://api.github.com/search/repositories?" + urllib.parse.urlencode(
        {"q": query, "per_page": n, "sort": "stars"})
    items = get_json(url, retries=1).get("items", [])
    return [{"kind": "github", "id": "gh:" + r["full_name"], "title": r["full_name"],
             "summary": clip("★%s. %s" % (r.get("stargazers_count"), r.get("description") or ""), 400),
             "url": r["html_url"]} for r in items]


def search_wikipedia(query, n=4):
    url = "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
        {"action": "query", "list": "search", "srsearch": query, "srlimit": n, "format": "json"})
    hits = get_json(url).get("query", {}).get("search", [])
    return [{"kind": "wikipedia", "id": "wp:" + h["title"], "title": h["title"],
             "summary": clip(h.get("snippet"), 400),
             "url": "https://en.wikipedia.org/wiki/" + urllib.parse.quote(h["title"].replace(" ", "_"))}
            for h in hits]


def _clean(r):
    from . import clean_item
    return clean_item(r, summary_limit=500)


PROVIDERS = {"arxiv": arxiv.search, "s2": search_s2, "github": search_github,
             "hn": hn.search, "wikipedia": search_wikipedia}

OFFLINE_EVIDENCE = [
    {"kind": "web", "id": "fx-e1", "title": "Example tutorial that covers part of this idea",
     "summary": "Offline test result.", "url": "https://example.com/tutorial"},
    {"kind": "web", "id": "fx-e2", "title": "Example forum thread with a related build",
     "summary": "Offline test result.", "url": "https://example.com/thread"},
]


def prior_art(queries, providers, llm=None, per_query=4, cap=16, offline=False, tag="websearch"):
    if offline:
        out = [dict(e) for e in OFFLINE_EVIDENCE]
    else:
        seen, out = set(), []

        def add(results, q):
            for r in results:
                key = r.get("url") or r.get("id")
                if key and key not in seen:
                    seen.add(key)
                    r["query"] = q
                    out.append(r)

        for q in queries:
            for name in providers:
                fn = PROVIDERS.get(name)
                if not fn:
                    continue
                try:
                    add(fn(q, per_query), q)
                except Exception:  # noqa: BLE001 - free APIs rate-limit; skip quietly
                    pass
                time.sleep(1.0)  # be polite to free APIs
        if "web" in providers and llm is not None:
            try:
                found = web_scout.search(queries, llm, n=per_query * 2, tag=tag)
            except Exception:  # noqa: BLE001
                found = []
            add([r for r in found if url_ok(r["url"])], "web: " + json.dumps(queries))
    # Results are outside text: clean them before the Critic (or anyone) sees them.
    out = [dict(_clean(r), eid="") for r in out[:cap]]
    for i, r in enumerate(out, 1):
        r["eid"] = "E%d" % i
    return out
