"""Follow a council run as it happens, from a second terminal window.

  python3 -m engine logs            the latest run's log, as it's written
  python3 -m engine logs --ai       also each AI exchange (prompt size and the answer) as it lands
  python3 -m engine logs --box      also the locked box's network filter: every address it allowed or blocked

Every run writes runs/<stamp>/run.log line by line: the steps, each idea's verdict, and each
AI call as it starts and finishes. Press Ctrl-C to stop following; the run keeps going.
"""
import os
import time
from pathlib import Path

BOX_LOGS = [("agy", "AGY_BOX_STATE", "agy-box"), ("claude", "CLAUDE_BOX_STATE", "claude-box")]


def latest_run(paths):
    runs = sorted(d for d in paths.runs.glob("*") if d.is_dir()) if paths.runs.exists() else []
    return runs[-1] if runs else None


class Follower:
    """Reads whatever was added to a file since the last look."""

    def __init__(self, path, from_start=True):
        self.path = Path(path)
        self.pos = 0 if from_start or not self.path.exists() else self.path.stat().st_size

    def new_lines(self):
        if not self.path.exists():
            return []
        size = self.path.stat().st_size
        if size < self.pos:
            self.pos = 0  # the file was replaced
        if size == self.pos:
            return []
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            raw = f.read()
        # keep a half-written last line for next time
        cut = raw.rfind(b"\n") + 1
        if not cut:
            return []
        self.pos += cut
        return raw[:cut].decode("utf-8", "replace").splitlines()


def exchange(path, max_lines=40):
    """A short view of one saved AI exchange: its title, prompt size, and the answer."""
    text = Path(path).read_text(errors="replace")
    title = text.splitlines()[0].lstrip("# ") if text else path.name
    prompt = text.split("## Prompt", 1)[-1].split("## Response", 1)[0] if "## Prompt" in text else ""
    resp = text.split("## Response", 1)[-1].strip() if "## Response" in text else ""
    lines = resp.splitlines()
    more = len(lines) - max_lines
    out = ["", "──── %s  (prompt: %d characters; full exchange in llm/%s)" % (title, len(prompt.strip()), path.name)]
    out += ["  " + l for l in lines[:max_lines]]
    if more > 0:
        out.append("  ... %d more lines" % more)
    return out


def follow(paths, ai=False, box=False, poll=0.5, out=print, once=False):
    try:
        run = latest_run(paths)
        while run is None:
            if once:
                out("No runs yet in %s." % paths.runs)
                return 1
            out("Waiting for a run to start in %s ... (Ctrl-C to stop)" % paths.runs)
            while run is None:
                time.sleep(2)
                run = latest_run(paths)
        out("Following %s  (Ctrl-C to stop; the run keeps going)" % (run / "run.log"))
        log = Follower(run / "run.log")
        seen = set(p.name for p in (run / "llm").glob("*.md")) if (run / "llm").exists() and not ai else set()
        boxes = []
        if box:
            for name, env, folder in BOX_LOGS:
                state = Path(os.environ.get(env) or Path.home() / ".config" / "project-council" / folder)
                boxes.append((name, Follower(state / "logs" / "egress.log", from_start=False)))
        while True:
            for line in log.new_lines():
                out(line)
            if ai and (run / "llm").exists():
                for p in sorted((run / "llm").glob("*.md")):
                    if p.name not in seen:
                        seen.add(p.name)
                        for line in exchange(p):
                            out(line)
            for name, f in boxes:
                for line in f.new_lines():
                    out("[%s box network] %s" % (name, line))
            if once:
                return 0
            newer = latest_run(paths)
            if newer and newer != run:
                run = newer
                out("")
                out("A new run started: following %s" % (run / "run.log"))
                log = Follower(run / "run.log")
                seen = set()
            time.sleep(poll)
    except KeyboardInterrupt:
        out("")
        out("Stopped following. The run itself is still going (or finished).")
        return 0
