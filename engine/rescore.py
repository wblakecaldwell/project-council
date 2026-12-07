"""Re-judge every past idea that got past the Critic against the CURRENT profile.

Interests change; an idea that scored 5.8 last month may clear the bar today. Ideas the
Critic killed stay dead (feasibility, safety and prior art don't depend on your mood), but
all of them stay on record in ledger.jsonl and runs/*/ideas.json.
"""
import hashlib
import json
from datetime import datetime

from . import notebook
from .pipeline import Run

BATCH_SIZE = 50


def past_survivors(paths):
    out = []
    for f in sorted(paths.runs.glob("*/ideas.json")) if paths.runs.exists() else []:
        for i in json.loads(f.read_text()):
            if i.get("status") in ("survived", "pitched") and i.get("critique"):
                i = dict(i, old_total=(i.get("scores") or {}).get("total"), run=f.parent.name)
                i["id"] = "%s/%s" % (f.parent.name, i["id"])
                out.append(i)
    return out


def main(paths, llm=None, offline=False):
    stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
    out_dir = paths.rescores / stamp
    n = 2
    while out_dir.exists():  # two rescores in the same minute
        out_dir = paths.rescores / ("%s-%d" % (stamp, n))
        n += 1
    r = Run(paths=paths, llm=llm, out_dir=out_dir, offline=offline)
    try:
        ideas = past_survivors(paths)
        r.log("rescoring %d past ideas that survived the Critic" % len(ideas))
        if not ideas:
            (r.dir / "report.md").write_text("# Rescore %s\n\nNo past ideas have survived the Critic yet.\n"
                                             % out_dir.name)
            r.progress.finish()
            return []
        if len(ideas) <= BATCH_SIZE:
            scored = r.judge(ideas)
        else:
            scored = []
            for start in range(0, len(ideas), BATCH_SIZE):
                scored.extend(r.judge(ideas[start:start + BATCH_SIZE]))
            scored.sort(key=lambda s: s["scores"]["total"], reverse=True)
        bar = r.cfg["pitch_min_score"]
        lines = ["# Rescore %s" % out_dir.name, "",
                 "Every past idea that survived the Critic, re-judged against your current profile. "
                 "Pitch bar: %.1f." % bar, "", "| Now | Before | Idea | Run |", "|---|---|---|---|"]
        for s in scored:
            new, old = s["scores"]["total"], s.get("old_total")
            flag = " **(now clears the bar)**" if new >= bar and (old is None or old < bar) else ""
            lines.append("| %.2f%s | %s | %s | %s |" % (
                new, flag, "-" if old is None else "%.2f" % old,
                notebook.md_cell(s["title"]), notebook.md_cell(s["run"])))
        r.save("scores.json", [{"id": s["id"], "title": s["title"], "old": s.get("old_total"),
                                "scores": s["scores"]} for s in scored])
        (r.dir / "report.md").write_text("\n".join(lines) + "\n")
        r.progress.finish()
        return scored
    finally:
        r.progress.close()


def maybe_rescore(paths):
    """Rescore only when the profile changed since the last rescore (called after each real run)."""
    h = hashlib.sha256(paths.profile.read_bytes()).hexdigest()
    mark = paths.state / "profile-rescored.sha256"
    if mark.exists() and mark.read_text().strip() == h:
        return None
    if not past_survivors(paths):
        mark.parent.mkdir(parents=True, exist_ok=True)
        mark.write_text(h)
        return None
    out = main(paths)
    mark.parent.mkdir(parents=True, exist_ok=True)
    mark.write_text(h)
    return out
