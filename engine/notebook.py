"""The person's record: ledger of every idea, reactions to pitches, and a readable notebook.

  ledger.jsonl    every idea ever considered, killed or not, with why
  feedback.jsonl  "tried it / loved it / skipped it" reactions and notes on pitches
  NOTEBOOK.md     front page: latest pitch, run log, how to react
  pitches/        one Markdown file per pitch, with a place for your notes at the bottom
"""
import json
import re
from datetime import datetime
from pathlib import Path

REACTIONS = ("tried", "loved", "skipped", "note")
_RESERVED_HEADING = re.compile(r"(?im)^ {0,3}##\s+(Your\s+(?:notes|reaction)\b)")


def md_cell(text):
    """Escape a value for a Markdown table cell."""
    return str(text or "").replace("|", "\\|").replace("\r", " ").replace("\n", " ")

PITCH_FOOTER = """
---

## Your reaction

Tell the council how this landed. It reads your reaction before the next run.

- Tried it, loved it, or skipped it? Run one of:
  `python3 -m engine feedback tried` · `python3 -m engine feedback loved` · `python3 -m engine feedback skipped`
- Or ask your AI assistant: "answer my council comments".

## Your notes

(Write anything below this line: questions, "too expensive", "love this direction". Your
assistant answers notes here when you ask it to answer your council comments.)

"""


def read_jsonl(path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def append_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def ledger_rows(run, ideas):
    return [{"run": run, "id": i["id"], "title": i.get("title", ""), "kind": i.get("kind"),
             "pitch": i.get("pitch", ""), "status": i.get("status"),
             "reason": i.get("kill_reason") or i.get("gate_reason", ""),
             "score": (i.get("scores") or {}).get("total"),
             "origin": i.get("origin", "generator")} for i in ideas]


def graveyard(paths, limit=120):
    rows = read_jsonl(paths.ledger)[-limit:]
    return "\n".join("- %s [%s: %s]" % (p["title"], p["status"], (p.get("reason") or "")[:140])
                     for p in rows) or "(none yet)"


def feedback_summary(paths, limit=20):
    rows = read_jsonl(paths.feedback)[-limit:]
    if not rows:
        return "(no reactions yet)"
    return "\n".join("- %s: %s%s" % (r.get("reaction"), r.get("title", r.get("run", "")),
                                     (" (%s)" % r["note"]) if r.get("note") else "") for r in rows)


def latest_pitch(paths):
    files = sorted(paths.pitches.glob("*.md")) if paths.pitches.exists() else []
    return files[-1] if files else None


def record_feedback(paths, reaction, run=None, note=""):
    if reaction not in REACTIONS:
        raise SystemExit("reaction must be one of: %s" % ", ".join(REACTIONS))
    if run is not None:
        if not isinstance(run, str) or not run or "/" in run or "\\" in run or ".." in run or Path(run).name != run:
            raise SystemExit("Invalid run name %r." % (run,))
        pitches_dir = paths.pitches.resolve()
        p = (pitches_dir / (run + ".md")).resolve()
        try:
            p.relative_to(pitches_dir)
        except ValueError:
            raise SystemExit("Invalid run name %r." % (run,))
        if p.parent != pitches_dir:
            raise SystemExit("Invalid run name %r." % (run,))
    else:
        p = latest_pitch(paths)
    if not p or not p.exists():
        raise SystemExit("No pitch found to react to yet.")
    title = next((l[2:].strip() for l in p.read_text().splitlines() if l.startswith("# ")), p.stem)
    row = {"time": datetime.now().isoformat(timespec="seconds"), "run": p.stem, "title": title,
           "reaction": reaction, "note": note}
    append_jsonl(paths.feedback, [row])
    return row


def write_pitch(paths, run, md):
    paths.pitches.mkdir(parents=True, exist_ok=True)
    p = paths.pitches / (run + ".md")
    body = _RESERVED_HEADING.sub(r"\1", md.rstrip())
    p.write_text(body + "\n" + PITCH_FOOTER)
    return p


def rebuild(paths):
    """Regenerate NOTEBOOK.md from the run summaries."""
    sums = []
    for f in sorted(paths.runs.glob("*/summary.json")) if paths.runs.exists() else []:
        try:
            sums.append(json.loads(f.read_text()))
        except ValueError:
            pass
    L = ["# My project council", "",
         "This page is rebuilt after every run. Pitches live in `pitches/`, full run reports "
         "in `runs/<date>/report.md`, and every idea ever considered in `ledger.jsonl`.", ""]
    lp = latest_pitch(paths)
    L += ["## Latest pitch", ""]
    if lp:
        lines = lp.read_text().splitlines()
        title = next((l[2:] for l in lines if l.startswith("# ")), lp.stem)
        summ = next((l.strip("*") for l in lines if l.startswith("*") and l.endswith("*")), "")
        L += ["**[%s](pitches/%s)**" % (title, lp.name), "", summ, ""]
    else:
        L += ["No idea has cleared the bar yet.", ""]
    L += ["## Run log", "", "| Run | Ideas | Survived | Canary | Pitch |", "|---|---|---|---|---|"]
    for s in reversed(sums):
        run_id = md_cell(s["run"])
        pitch_cell = md_cell("%s (%.1f)" % (s["pitch"], s.get("score") or 0)) if s.get("pitch") else "none"
        L.append("| [%s](runs/%s/report.md) | %s | %s | %s | %s |" % (
            run_id, s["run"], s.get("total", 0), s.get("survived", 0),
            "caught" if s.get("canary_killed") else "**missed (run untrusted)**",
            pitch_cell))
    L += ["", "## Reactions so far", "", feedback_summary(paths), ""]
    paths.notebook.write_text("\n".join(L))
