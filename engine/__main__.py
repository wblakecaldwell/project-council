"""Project Council engine.

  python3 -m engine packs                       list starter packs
  python3 -m engine setup [--all]               step-by-step setup wizard (no AI needed)
  python3 -m engine init --pack woodworking     create your council folder (my-council/)
  python3 -m engine check [--ping]              check setup (--ping makes one tiny AI call)
  python3 -m engine run                         one full council run (20-40 minutes); a stopped run
                                                picks up where it left off (--fresh starts over)
  python3 -m engine run --fake                  plumbing test: no AI calls, no network
  python3 -m engine run --fake --demo           the same, slowed down to show the live display
                                                (runs show a live panel in a terminal; --plain turns it off)
  python3 -m engine rescore                     re-judge past survivors against your current profile
  python3 -m engine feedback loved|tried|skipped|note [--run RUN] [--note "..."]
  python3 -m engine schedule show|install|remove [--every weekly] [--day sun] [--time 06:00]
                                                (--time 07:00,19:00 runs at both times)
                                                (defaults come from "schedule" in council.json)
  python3 -m engine status                      latest pitch and recent runs
  python3 -m engine logs [--ai] [--box]         follow the latest run's log live (from a second window)

Your files live in my-council/ (or wherever PROJECT_COUNCIL_DIR points). Add --dir PATH
to any command to use a different council folder.
"""
import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config, notebook


def cmd_init(paths, a):
    config.load_pack(a.pack)  # fail early on a bad pack name
    if paths.council.exists():
        print("A council already exists at %s; leaving it alone." % paths.base)
        return 0
    from .wizard import ensure_folder
    ensure_folder(paths)
    paths.council.write_text(json.dumps({"pack": a.pack, "llm": {"backend": a.backend}, "settings": {}},
                                        indent=2) + "\n")
    print("Created your council at %s (pack: %s, AI: %s)." % (paths.base, a.pack, a.backend))
    print("Next: fill in %s, ideally by asking your AI assistant to 'set up my council'." % paths.profile)
    return 0


def cmd_check(paths, a):
    problems = []
    cfg = config.load(paths)
    prof = paths.profile.read_text() if paths.profile.exists() else ""
    if "(replace this" in prof.lower() or len(prof.strip()) < 200:
        problems.append("profile.md still looks like the blank template")
    from . import rules
    if not rules.never_pitch(prof):
        problems.append("profile has no 'Never pitch' list (fine, but most people have one)")
    b = cfg["llm"]["backend"]
    from .llm import BOXES
    boxed = b in BOXES and cfg["llm"].get("box", True) is not False
    ai_ready = True
    if boxed:
        # The box needs Apple's container tool, the box's image, and the box's own sign-in.
        image, env_var, folder, signin_rel, how = {
            "claude": ("council-claude", "CLAUDE_BOX_STATE", "claude-box", "token",
                       "run `claude setup-token`, then `sandbox/claude/claude-boxed --save-token`"),
            "agy": ("council-agy", "AGY_BOX_STATE", "agy-box", "signin/antigravity-oauth-token",
                    "run `sandbox/agy/agy-boxed --login`")}[b]
        cbin = shutil.which("container") or ("/usr/local/bin/container"
                                             if os.path.exists("/usr/local/bin/container") else None)
        if not cbin:
            ai_ready = False
            problems.append("the locked box needs Apple's `container` tool (see sandbox/%s/README.md), "
                            "or set \"llm\": {\"box\": false} to run %s directly on this machine" % (b, b))
        else:
            try:
                res = subprocess.run([cbin, "image", "ls"], capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError) as e:
                ai_ready = False
                problems.append("couldn't check container images: %s" % e)
            else:
                if res.returncode != 0:
                    ai_ready = False
                    problems.append("couldn't list container images (exit %s): %s"
                                    % (res.returncode, (res.stderr or res.stdout).strip()[:200]))
                elif image not in (res.stdout or ""):
                    ai_ready = False
                    problems.append("the %s box isn't built yet: container build --target box -t %s "
                                    "-f sandbox/%s/Containerfile sandbox" % (b, image, b))
        state = Path(os.environ.get(env_var) or (Path.home() / ".config" / "project-council" / folder))
        if not (state / signin_rel).exists():
            ai_ready = False
            problems.append("the %s box isn't signed in yet: %s" % (b, how))
    elif not shutil.which(cfg["llm"].get("bin") or b):
        ai_ready = False
        problems.append("can't find the '%s' command on PATH" % b)
    print("Council: %s\nPack: %s\nAI backend: %s%s\nChecks: %s\nSources: %d (+%d far field)" % (
        paths.base, cfg["pack"], b, " (in a locked box)" if boxed else " (not boxed)", ", ".join(cfg["checks"]),
        len(cfg["sources"]), len(cfg["far_sources"])))
    if any(s.get("type") == "reddit" for s in cfg["sources"] + cfg["far_sources"]):
        from sources import reddit
        print("Reddit: " + ("reads through Reddit's API (signed in as your app)" if reddit.credentials() else
                            "no API sign-in saved, so it tries the feeds and then the AI scout "
                            "(see 'Reddit' in the README to read it directly)"))
    if a.ping and ai_ready:
        from .llm import LLM, LLMError
        try:
            ans = LLM(cfg, sandbox=paths.state / "sandbox").text("Reply with exactly the word: ready", tag="ping")
            print("AI ping: %s" % ans.strip()[:40])
        except LLMError as e:
            problems.append("AI ping failed: %s" % e)
    for p in problems:
        print("- " + p)
    print("Looks good." if not problems else "%d thing(s) to look at." % len(problems))
    return 0 if not problems else 1


def go(run, a, delay=0.0):
    """Start the run: with the live panel in a real terminal, plain log lines anywhere else."""
    from . import live
    if getattr(a, "plain", False) or not live.wanted():
        return run.go()
    return live.run_with_display(run, delay=delay)


def cmd_run(paths, a):
    from .pipeline import Run
    if a.fake:
        config.load(paths)  # friendly error if council.json is missing or invalid
        if not paths.profile.exists() or not paths.profile.read_text().strip():
            raise SystemExit("Your profile is empty (%s). Run the setup interview first." % paths.profile)
        from .fake import FakeLLM
        tmp_dir = tempfile.mkdtemp(prefix="council-fake-")
        try:
            tmp = config.Paths(tmp_dir)
            shutil.copy(paths.council, tmp.council)
            shutil.copy(paths.profile, tmp.profile)
            cfg = config.load(tmp)
            r = Run(paths=tmp, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True)
            path = go(r, a, delay=0.35 if a.demo else 0.0)
            print("fake run finished\npitch: %s" % (path.name if path else "none"))
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return 0
    paths.state.mkdir(parents=True, exist_ok=True)
    locked = False
    lock = open(paths.state / "run.lock", "w")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError:
            print("Another council run is already going; not starting a second one.")
            return 1
        from . import progress, rescore
        from .llm import LLMError
        resume = None
        unfinished = progress.find_unfinished(paths)
        if unfinished and getattr(a, "fresh", False):
            p = progress.Progress(unfinished)
            p.abandon()
            p.close()
            print("Starting fresh; the unfinished run in %s won't be picked up." % unfinished.name)
        elif unfinished:
            resume = unfinished
            print("Picking up %s. (Use --fresh to start over instead.)" % progress.describe(unfinished))
        try:
            path = go(Run(paths=paths, resume=resume), a)
            print("pitch:", path or "none this run")
            rescore.maybe_rescore(paths)  # profile changed? re-judge old survivors too
        except KeyboardInterrupt:
            print("\nStopped. Everything finished so far is saved; run the same command again to pick up "
                  "where it left off (or add --fresh to start over).")
            return 130
        except LLMError as e:
            print("\nThe run stopped because an AI call failed:\n  %s\n" % str(e).splitlines()[0][:300])
            if "timeout" in str(e).lower() or "timed out" in str(e).lower():
                print("That call ran out of time. Give each call longer with \"timeout_sec\" in the \"llm\" part of\n"
                      "council.json (it's in seconds; 1800 is 30 minutes), pick a quicker deep model, or ask for fewer\n"
                      "ideas. `python3 -m engine setup --all` can change all three.")
            print("Everything finished so far is saved. Run the same command again to pick up where it left off.")
            return 1
        return 0
    finally:
        if locked:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            except OSError:
                pass
        lock.close()


def cmd_status(paths, a):
    lp = notebook.latest_pitch(paths)
    print("Council: %s" % paths.base)
    print("Latest pitch: %s" % (lp or "none yet"))
    for f in sorted(paths.runs.glob("*/summary.json"))[-5:] if paths.runs.exists() else []:
        s = json.loads(f.read_text())
        print("  %s: %d ideas, %d survived, canary %s, pitch: %s" % (
            s["run"], s["total"], s["survived"], "caught" if s["canary_killed"] else "MISSED", s["pitch"] or "none"))
    print("Ideas on record: %d" % len(notebook.read_jsonl(paths.ledger)))
    return 0


def schedule_choice(paths, a):
    """--every/--day/--time win; then "schedule" in council.json (set by the wizard); then weekly, Sunday 06:00."""
    saved = {}
    if paths.council.exists():
        try:
            saved = json.loads(paths.council.read_text()).get("schedule") or {}
        except ValueError:
            saved = {}
    every = a.every or saved.get("every") or "weekly"
    return {"every": every, "day": a.day or saved.get("day") or "sun",
            "time": a.time or saved.get("time") or "06:00"}


def main(argv):
    ap = argparse.ArgumentParser(prog="python3 -m engine", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", help="council folder (default: my-council/ or $PROJECT_COUNCIL_DIR)")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("packs")
    p = sub.add_parser("setup")
    p.add_argument("--all", action="store_true", help="go through every setting, not just the common ones")
    p = sub.add_parser("init")
    p.add_argument("--pack", required=True)
    p.add_argument("--backend", default="claude", choices=["claude", "agy"])
    p = sub.add_parser("check")
    p.add_argument("--ping", action="store_true")
    p = sub.add_parser("run")
    p.add_argument("--fake", action="store_true")
    p.add_argument("--demo", action="store_true", help="with --fake: slow it down so you can watch the live display")
    p.add_argument("--plain", action="store_true", help="plain log lines instead of the live display")
    p.add_argument("--fresh", action="store_true", help="start a new run even if an unfinished one could be picked up")
    sub.add_parser("rescore")
    p = sub.add_parser("feedback")
    p.add_argument("reaction", choices=list(notebook.REACTIONS))
    p.add_argument("--run")
    p.add_argument("--note", default="")
    p = sub.add_parser("schedule")
    p.add_argument("action", choices=["show", "install", "remove"])
    p.add_argument("--every")
    p.add_argument("--day")
    p.add_argument("--time", help="HH:MM, or several with commas, e.g. 07:00,19:00")
    sub.add_parser("status")
    p = sub.add_parser("logs", help="follow the latest run as it happens")
    p.add_argument("--ai", action="store_true", help="also show each AI exchange as it lands")
    p.add_argument("--box", action="store_true", help="also show the locked box's network filter log")
    a = ap.parse_args(argv)
    paths = config.Paths(a.dir)
    if a.cmd == "packs":
        for name in config.list_packs():
            print("%-14s %s" % (name, config.load_pack(name).get("description", "")))
        return 0
    if a.cmd == "setup":
        from . import wizard
        return wizard.main(paths, everything=a.all)
    if a.cmd == "init":
        return cmd_init(paths, a)
    if a.cmd == "check":
        return cmd_check(paths, a)
    if a.cmd == "run":
        return cmd_run(paths, a)
    if a.cmd == "rescore":
        from . import rescore
        rescore.main(paths)
        return 0
    if a.cmd == "feedback":
        row = notebook.record_feedback(paths, a.reaction, a.run, a.note)
        notebook.rebuild(paths)
        print("Recorded: %s on %s" % (row["reaction"], row["title"]))
        return 0
    if a.cmd == "schedule":
        from . import scheduler
        if a.action == "remove":
            return scheduler.main(paths, "remove")
        s = schedule_choice(paths, a)
        if s["every"] == "off":
            print("Your council.json says to run only when you ask (schedule: off). "
                  "Pass --every weekly or daily to schedule it anyway.")
            return 1
        return scheduler.main(paths, a.action, s["every"], s["day"], s["time"])
    if a.cmd == "status":
        return cmd_status(paths, a)
    if a.cmd == "logs":
        from . import logs
        return logs.follow(paths, ai=a.ai, box=a.box)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
