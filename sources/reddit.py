"""Reddit: top posts from each subreddit, read by plain code (no AI, no quota).

Three ways in, tried in order:
  1. Reddit's official API, if you've made a free personal "script" app and saved its ID and
     secret in ~/.config/project-council/reddit.json (or wherever REDDIT_CREDENTIALS points):
       {"client_id": "...", "client_secret": "..."}
     The council signs in as the app only (read-only, public posts), never as a user.
  2. Each subreddit's RSS feed. Reddit often refuses these for readers that aren't signed in.
  3. Web-search scouts, if both fail: two per subreddit (top posts, lively debates), each a
     fast-model call, run a few at a time. Duplicates are dropped.

spec: {"type": "reddit", "name": "Reddit ML communities", "id_prefix": "rd",
       "subreddits": ["LocalLLaMA", "MachineLearning"], "sort": "top", "t": "week",
       "per_subreddit": 5, "look_for": "...what the scout should look for if needed..."}
"""
import base64
import json
import os
import re
import stat
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import rss, web_scout
from .http import MAX_BYTES, UA, _OPENER, _check_url, clip, read_limited

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API = "https://oauth.reddit.com"
_token = {"value": None, "expires": 0}
_lock = threading.Lock()


def _safe_tag_part(s):
    return re.sub(r"[^a-z0-9_-]+", "-", str(s or "").lower()).strip("-") or "x"


def credentials_path():
    return Path(os.environ.get("REDDIT_CREDENTIALS") or
                Path.home() / ".config" / "project-council" / "reddit.json").expanduser()


def credentials(log=None):
    """(client_id, client_secret) or None. Never logged or shown."""
    p = credentials_path()
    try:
        st = p.stat()
        if os.name == "posix" and (stat.S_IMODE(st.st_mode) & 0o077) and log:
            log("warning: %s is readable by group/others (run: chmod 600 %s)" % (p, p))
        c = json.loads(p.read_text())
        cid, secret = str(c.get("client_id", "")).strip(), str(c.get("client_secret", "")).strip()
        return (cid, secret) if cid and secret and "PUT_" not in cid + secret else None
    except (OSError, ValueError, AttributeError):
        return None


def _post(url, data, headers, timeout=30, max_bytes=MAX_BYTES):
    _, _, infos = _check_url(url)
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers=headers, method="POST")
    req._pinned = (req.full_url, infos)
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(read_limited(r, max_bytes).decode("utf-8", "replace"))


def _get(url, headers, timeout=30, max_bytes=MAX_BYTES):
    _, _, infos = _check_url(url)
    req = urllib.request.Request(url, headers=headers)
    req._pinned = (req.full_url, infos)
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(read_limited(r, max_bytes).decode("utf-8", "replace"))


def token(creds, post=None, now=time.time):
    """An app-only access token (read public posts), reused until shortly before it expires."""
    with _lock:
        if _token["value"] and now() < _token["expires"] - 60:
            return _token["value"]
        post = post or _post
        basic = base64.b64encode(("%s:%s" % creds).encode()).decode()
        res = post(TOKEN_URL, {"grant_type": "client_credentials"},
                   {"Authorization": "Basic " + basic, "User-Agent": UA})
        if not res.get("access_token"):
            raise RuntimeError("Reddit didn't give a sign-in token (check the ID and secret in %s)"
                               % credentials_path())
        _token.update(value=res["access_token"], expires=now() + float(res.get("expires_in", 3600)))
        return _token["value"]


def from_api(sub, spec, creds, get=None, post=None):
    get = get or _get
    t = token(creds, post=post)
    q = urllib.parse.urlencode({"t": spec.get("t", "week"), "limit": spec.get("per_subreddit", 5) + 3})
    data = get("%s/r/%s/%s?%s" % (API, urllib.parse.quote(sub, safe=""),
                                  urllib.parse.quote(str(spec.get("sort", "top")), safe=""), q),
               {"Authorization": "bearer " + t, "User-Agent": UA})
    out = []
    prefix = "%s%s" % (spec.get("id_prefix", "rd"), sub[:4].lower())
    for child in (data.get("data") or {}).get("children", []):
        d = child.get("data") or {}
        if d.get("stickied") or d.get("over_18"):
            continue
        body = d.get("selftext") or ("Link to %s" % d.get("domain") if d.get("domain") else "")
        out.append({"kind": "web", "id": "%s%02d" % (prefix, len(out) + 1),
                    "title": clip("r/%s: %s" % (sub, d.get("title", "")), 200),
                    "summary": clip("%s (%s points, %s comments)" % (body, d.get("score", 0), d.get("num_comments", 0)), 600),
                    "url": "https://www.reddit.com" + str(d.get("permalink", ""))})
        if len(out) >= spec.get("per_subreddit", 5):
            break
    return out


def feed_url(sub, sort="top", t="week"):
    return "https://www.reddit.com/r/%s/%s/.rss?t=%s" % (
        urllib.parse.quote(str(sub), safe=""),
        urllib.parse.quote(str(sort), safe=""),
        urllib.parse.quote(str(t), safe=""),
    )


def from_feed(sub, spec):
    got = rss.fetch({"url": feed_url(sub, spec.get("sort", "top"), spec.get("t", "week")),
                     "name": "r/" + sub, "id_prefix": "%s%s" % (spec.get("id_prefix", "rd"), sub[:4].lower()),
                     "max_items": spec.get("per_subreddit", 5), "days": spec.get("days", 10)})
    for it in got:
        it["kind"] = "web"
    return got


def fetch(spec, llm, log=None):
    subs = [s.strip().lstrip("/").replace("r/", "", 1) for s in spec.get("subreddits", []) if s.strip()]
    creds = credentials(log=log)
    out, failed, api_failed = [], [], False
    for sub in subs:
        if creds and not api_failed:
            try:
                out += from_api(sub, spec, creds)
                continue
            except Exception as e:  # noqa: BLE001 - fall through to the feed
                api_failed = True
                if log:
                    log("Reddit's API didn't answer (%s); trying its feeds" % str(e)[:120])
        try:
            out += from_feed(sub, spec)
        except Exception:  # noqa: BLE001 - Reddit blocks some readers; try the rest
            failed.append(sub)
    if not failed:
        return out
    if llm is None:
        if log:
            log("Reddit refused its feeds (%s)" % ", ".join("r/" + s for s in failed))
        return out
    if log:
        log("Reddit refused its feeds (%s); sending scouts to search for posts instead%s" % (
            ", ".join("r/" + s for s in failed),
            "" if creds else ". To read Reddit directly, see 'Reddit' in the README"))
    return out + scout(failed, spec, llm, log)


ANGLES = [
    ("top", "the most upvoted posts from the past week"),
    ("talk", "the most discussed or hotly debated threads from the past month"),
]


def scout(subs, spec, llm, log=None):
    """Several small searches, not one big one: each subreddit gets its own scouts, one per
    angle (top posts, lively debates), a few at a time. Duplicate links are dropped."""
    from engine.parallel import parallel_map
    look = spec.get("look_for", "posts with real substance that could spark a project")
    jobs = [(sub, key, angle) for sub in subs for key, angle in spec.get("scout_angles") or ANGLES]
    scout_n = spec.get("scout_n", spec.get("n", 5))

    def one(job):
        sub, key, angle = job
        try:
            return web_scout.fetch({
                "name": "r/" + sub, "tag": "scout-rd-%s-%s" % (_safe_tag_part(sub), _safe_tag_part(key)),
                "id_prefix": "%s%s%s" % (spec.get("id_prefix", "rd"), sub[:4].lower(), key[0]),
                "where": "the subreddit r/%s (only reddit.com/r/%s links), focusing on %s" % (sub, sub, angle),
                "look_for": look, "domains": ["reddit.com"], "n": scout_n}, llm)
        except Exception as e:  # noqa: BLE001 - one failed search shouldn't lose the rest
            if log:
                log("Reddit scout for r/%s (%s) failed: %s" % (sub, key, e))
            return []

    out, seen = [], set()
    workers = max(1, int(spec.get("parallel_calls", 3) or 1))
    for got in parallel_map(one, jobs, workers):
        for it in got:
            key = it["url"].split("?")[0].rstrip("/").lower()
            if key not in seen:
                seen.add(key)
                out.append(it)
    return out
