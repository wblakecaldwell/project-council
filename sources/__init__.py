"""Sources: small plug-ins with one job, return recent items (id, title, summary, url).

The Generator never cares where an item came from, only that it is real and can be cited.
A pack lists its sources in "sources" (the interest itself) and "far_sources" (unrelated
fields the Muse and Generator use as sparks for mashups).

To add a new kind of source, write a module with a fetch(spec) function returning items
and register it in FETCHERS below.

Everything a source returns is outside text, so gather() cleans it here, once, before it
is saved or shown to any AI role: no HTML, hidden text, invisible characters, or links in
titles and summaries, and lengths are capped (see engine/untrusted.py).
"""
from pathlib import Path

from engine import untrusted

from . import arxiv, hf, hn, reddit, rss, web_scout

FETCHERS = {
    "arxiv": lambda spec, llm: arxiv.recent(spec),
    "hn": lambda spec, llm: hn.recent(spec),
    "rss": lambda spec, llm: rss.fetch(spec),
    "youtube": lambda spec, llm: rss.fetch(dict(spec, url=spec.get("url") or
                                                "https://www.youtube.com/feeds/videos.xml?channel_id="
                                                + spec["channel_id"])),
    "web_scout": web_scout.fetch,
    "reddit": reddit.fetch,
    "hf_papers": lambda spec, llm: hf.fetch(spec),
}

OFFLINE_ITEMS = [
    {"kind": "feed", "id": "fx01", "title": "Example feed: a new technique write-up",
     "summary": "Offline test item.", "url": "https://example.com/1"},
    {"kind": "feed", "id": "fx02", "title": "Example feed: a build log",
     "summary": "Offline test item.", "url": "https://example.com/2"},
    {"kind": "web", "id": "fx03", "title": "Example forum: a heated debate",
     "summary": "Offline test item.", "url": "https://example.com/3"},
    {"kind": "feed", "id": "fx04", "title": "Example far field: a strange idea from elsewhere",
     "summary": "Offline test item.", "url": "https://example.com/4", "far": True},
]


def clean_item(it, summary_limit=600):
    """A fetched item with only safe, plain fields."""
    out = {"kind": untrusted.clean_id(it.get("kind"), 20), "id": untrusted.clean_id(it.get("id")),
           "title": untrusted.clean(it.get("title"), 200),
           "summary": untrusted.clean(it.get("summary"), summary_limit),
           "url": untrusted.clean_url(it.get("url"))}
    for k in ("published", "query"):
        if it.get(k):
            out[k] = untrusted.clean(it[k], 200)
    if it.get("far"):
        out["far"] = True
    return out


def label(spec):
    return spec.get("name") or spec.get("type", "?")


def gather(cfg, llm, log, offline=False):
    if offline:
        return [clean_item(i) for i in OFFLINE_ITEMS]
    from engine.parallel import parallel_map
    items, seen = [], set()
    specs = [(False, s) for s in cfg.get("sources", [])] + [(True, s) for s in cfg.get("far_sources", [])]
    workers = max(1, int(cfg.get("parallel_calls", 3) or 1))
    n_llm_sources = sum(1 for _, s in specs if s.get("type") in ("reddit", "web_scout"))
    # Avoid multiplying nested concurrency when several scout-capable sources run alongside each other.
    inner_workers = max(1, workers // min(max(n_llm_sources, 1), workers))

    def fetch(fs):
        far, spec = fs
        fn = FETCHERS.get(spec.get("type"))
        if not fn:
            log("unknown source type %r, skipped" % spec.get("type"))
            return None
        try:
            if spec.get("type") == "reddit":
                limit = min(int(spec.get("parallel_calls") or inner_workers), inner_workers)
                return fn(dict(spec, parallel_calls=max(1, limit)), llm, log)
            return fn(spec, llm)
        except Exception as e:  # noqa: BLE001 - one broken source shouldn't stop a run
            log("source %s failed: %s" % (label(spec), e))
            return None

    # Sources are fetched a few at a time; their items are merged in the pack's order.
    fetched = parallel_map(fetch, specs, workers)
    for (far, spec), got in zip(specs, fetched):
        if got is None:
            continue
        n = 0
        for it in got:
            it = clean_item(it)
            while it["id"] in seen:
                it["id"] += "x"
            seen.add(it["id"])
            if far:
                it["far"] = True
            items.append(it)
            n += 1
        log("source %s: %d items%s" % (label(spec), n, " (far field)" if far else ""))
    return items


def read_notes(notes_dir, max_files=10):
    """The person's own notes folder: any .md or .txt file, newest first. Notes often hold
    pasted web text, so they get the same cleaning as fetched items."""
    d = Path(notes_dir)
    if not d.exists() or not d.is_dir():
        return ""
    base = d.resolve()
    candidates = []
    for p in d.iterdir():
        if p.is_symlink() or not p.is_file():
            continue
        if p.suffix not in (".md", ".txt") or p.name.lower() == "readme.md":
            continue
        try:
            p.resolve().relative_to(base)
        except ValueError:
            continue
        candidates.append(p)
    files = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[:max_files]
    return "\n\n".join("### %s\n%s" % (untrusted.clean(p.name, 80), untrusted.clean(p.read_text(errors="replace"), 3000))
                       for p in files)
