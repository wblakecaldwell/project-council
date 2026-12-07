"""Saved progress, so a stopped run picks up where it left off.

Every run keeps runs/<stamp>/progress.db (SQLite, standard library). The moment an AI
answer, a prior-art search, or a link check finishes, it's saved there. If the run stops
(Ctrl-C, a crash, the Mac sleeping, a timeout), the next `engine run` finds the unfinished
run and goes through it again: steps already done come back from progress.db instantly,
and only the rest go to the AI. `engine run --fresh` starts over instead.

Replaying works because a run makes its calls in the same order each time: the gathered
items are reused (digest.json), and the run's random choices (which canary, which
mashups) come from a seed saved here. Each saved answer is keyed by the call's name, how
many times that name has been asked so far, and the model, so a changed model means a
fresh answer.

Nothing reaches the ledger until a run finishes, so a stopped run never leaves half-entries.
"""
import json
import random
import sqlite3
import threading
import time
from pathlib import Path

DB = "progress.db"
MAX_AGE_DAYS = 3  # older unfinished runs aren't picked up; their sources would be stale


class Progress:
    def __init__(self, run_dir):
        self.dir = Path(run_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.dir / DB), check_same_thread=False)
        self.lock = threading.RLock()  # calls run a few at a time; one writer at a time
        self.db.executescript(
            "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);"
            "CREATE TABLE IF NOT EXISTS saved (key TEXT PRIMARY KEY, kind TEXT, value TEXT, saved_at REAL);")
        self.seed = int(self.get_meta("seed") or 0) or random.randrange(1, 2 ** 31)
        self.set_meta("seed", str(self.seed))
        if not self.get_meta("started"):
            self.set_meta("started", str(time.time()))
        self.hits = 0      # answers reused this session
        self.counts = {}   # how many times each call name has been asked this session

    # -- tiny key/value store --------------------------------------------------

    def get_meta(self, k):
        with self.lock:
            row = self.db.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    def set_meta(self, k, v):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, v))
            self.db.commit()

    def lookup(self, key):
        with self.lock:
            row = self.db.execute("SELECT value FROM saved WHERE key=?", (key,)).fetchone()
        return (True, json.loads(row[0])) if row else (False, None)

    def store(self, key, kind, value):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO saved (key, kind, value, saved_at) VALUES (?, ?, ?, ?)",
                            (key, kind, json.dumps(value, ensure_ascii=False), time.time()))
            self.db.commit()

    def saved_count(self, kind=None):
        q = "SELECT COUNT(*) FROM saved" + (" WHERE kind=?" if kind else "")
        with self.lock:
            return self.db.execute(q, (kind,) if kind else ()).fetchone()[0]

    # -- what the run uses -------------------------------------------------------

    def memo(self, kind, key, fn):
        """fn()'s result, saved the first time and reused after (searches, link checks)."""
        k = "%s|%s" % (kind, key)
        found, value = self.lookup(k)
        if found:
            return value
        value = fn()
        self.store(k, kind, value)
        return value

    def wrap_llm(self, llm):
        """Save every AI answer as it arrives, and hand back saved ones on a replay."""
        local = threading.local()  # each thread has its own "inside a call" marker

        def wrap(method, fn):
            def call(*args, **kw):
                if getattr(local, "depth", 0):  # json() asks text() inside; save at the outer call only
                    return fn(*args, **kw)
                tag = kw.get("tag", "call")
                deep = kw.get("deep", False)
                model = getattr(llm, "model_deep" if deep else "model_fast", "") or ""
                with self.lock:
                    n = self.counts.get((method, tag), 0) + 1
                    self.counts[(method, tag)] = n
                key = "ai|%s|%s|%d|%s" % (method, tag, n, model)
                found, value = self.lookup(key)
                if found:
                    with self.lock:
                        self.hits += 1
                    return value
                local.depth = 1
                try:
                    value = fn(*args, **kw)
                finally:
                    local.depth = 0
                self.store(key, "ai", value)  # failures raise before this, so they're retried
                return value
            return call

        for name in ("text", "json"):
            if hasattr(llm, name):
                setattr(llm, name, wrap(name, getattr(llm, name)))
        return llm

    def finish(self):
        self.set_meta("finished", str(time.time()))
        self.close()

    def abandon(self):
        self.set_meta("abandoned", str(time.time()))

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None


def find_unfinished(paths, now=None):
    """The newest run that stopped before finishing and is young enough to pick up, or None."""
    if not paths.runs.exists():
        return None
    now = now or time.time()
    for d in sorted((p for p in paths.runs.iterdir() if p.is_dir()), reverse=True):
        if (d / "summary.json").exists() or not (d / DB).exists():
            continue
        p = Progress(d)
        try:
            if p.get_meta("finished") or p.get_meta("abandoned"):
                continue
            if now - float(p.get_meta("started") or now) > MAX_AGE_DAYS * 86400:
                continue
            return d
        finally:
            p.close()
    return None


def describe(run_dir):
    """'the run started 17:24 (9 AI answers already saved)' for messages."""
    p = Progress(run_dir)
    try:
        started = time.strftime("%H:%M on %b %d", time.localtime(float(p.get_meta("started") or time.time())))
        n = p.saved_count("ai")
        return "the run started at %s (%d AI answer%s already saved)" % (started, n, "" if n == 1 else "s")
    finally:
        p.close()
