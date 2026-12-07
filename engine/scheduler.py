"""Run the council on a schedule (weekly by default) on the person's own machine.

  python3 -m engine schedule show                         # print what would be installed
  python3 -m engine schedule install --every weekly --day sun --time 06:00
  python3 -m engine schedule install --every daily --time 07:00,19:00   # twice a day
  python3 -m engine schedule remove

macOS uses a launchd agent in ~/Library/LaunchAgents; Linux uses crontab lines.
Nothing is installed unless you run `install`.

How a scheduled run behaves:
- If the Mac is asleep at a run time, launchd starts the run when it wakes (several missed
  times become one run). If the Mac is off, that time is skipped.
- On macOS the run is wrapped in `caffeinate -i`, so the Mac stays awake until it finishes.
- launchd never starts a second copy of the job, and the engine's run lock stops a scheduled
  run from overlapping one started by hand; the later one just says so and exits.
- A run that stopped partway is picked up by the next one, as with a run started by hand.
- Scheduled runs use the code as it is. They never pull new code, so new code always runs
  for the first time with someone watching.
"""
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

from .config import ROOT

LABEL = "org.projectcouncil.run"
DAYS = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
MARK = "# project-council"


def parse_times(time):
    """'07:00' or '07:00,19:00' -> [(7, 0), (19, 0)], sorted, no repeats."""
    out = set()
    for t in str(time).split(","):
        m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", t)
        if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
            raise SystemExit("--time must be HH:MM, or several separated by commas, like 07:00,19:00")
        out.add((int(m.group(1)), int(m.group(2))))
    return sorted(out)


def _when(every, day, time):
    times = parse_times(time)
    if every not in ("daily", "weekly"):
        raise SystemExit("--every must be daily or weekly")
    wd = DAYS.get(day[:3].lower()) if every == "weekly" else None
    if every == "weekly" and wd is None:
        raise SystemExit("--day must be one of %s" % ", ".join(DAYS))
    return times, wd


def _command(paths, mac=None):
    mac = sys.platform == "darwin" if mac is None else mac
    keep_awake = ["/usr/bin/caffeinate", "-i"] if mac else []
    return keep_awake + [sys.executable, "-m", "engine", "run"], {
        "PROJECT_COUNCIL_DIR": str(paths.base),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),  # so claude/agy are found
    }


def plist(paths, times, wd):
    cmd, env = _command(paths, mac=True)
    cal = []
    for hh, mm in times:
        c = {"Hour": hh, "Minute": mm}
        if wd is not None:
            c["Weekday"] = wd
        cal.append(c)
    log = str(paths.state / "schedule.log")
    return {"Label": LABEL, "ProgramArguments": cmd, "WorkingDirectory": str(ROOT),
            "EnvironmentVariables": env, "StartCalendarInterval": cal,
            "StandardOutPath": log, "StandardErrorPath": log}


def _cron_q(s):
    if "\n" in s or "\r" in s:
        raise SystemExit("Cannot build a crontab entry containing newline characters.")
    return _q(s).replace("%", "\\%")


def cron_lines(paths, times, wd):
    cmd, env = _command(paths, mac=False)
    for k in env:
        if "\n" in k or "\r" in k or "%" in k:
            raise SystemExit("Invalid environment variable name for crontab: %r" % (k,))
    envs = " ".join("%s=%s" % (k, _cron_q(v)) for k, v in env.items())
    return ["%d %d * * %s cd %s && %s %s >> %s 2>&1 %s" % (
        mm, hh, "*" if wd is None else wd, _cron_q(str(ROOT)), envs, " ".join(_cron_q(c) for c in cmd),
        _cron_q(str(paths.state / "schedule.log")), MARK) for hh, mm in times]


def describe(every, day, times):
    when = " and ".join("%02d:%02d" % t for t in times)
    return ("every day at %s" % when) if every == "daily" else ("every %s at %s" % (day.capitalize(), when))


def _q(s):
    return "'" + s.replace("'", "'\\''") + "'"


def _run_crontab(args, **kw):
    try:
        return subprocess.run(["crontab"] + args, **kw)
    except FileNotFoundError:
        raise SystemExit("Can't find the 'crontab' command on this machine.")


def main(paths, action, every="weekly", day="sun", time="06:00"):
    mac = sys.platform == "darwin"
    agent = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    if action == "remove":
        if mac:
            if agent.exists():
                subprocess.run(["launchctl", "unload", str(agent)], capture_output=True)
                agent.unlink()
            print("Removed schedule.")
        else:
            res = _run_crontab(["-l"], capture_output=True, text=True)
            if res.returncode != 0:
                print("No crontab found; nothing to remove.")
                return 0
            old_lines = res.stdout.splitlines()
            lines = [l for l in old_lines if MARK not in l]
            if len(lines) == len(old_lines):
                print("No project-council entry in crontab.")
                return 0
            if lines:
                _run_crontab(["-"], input="\n".join(lines) + "\n", text=True, check=True)
            else:
                _run_crontab(["-r"], check=True)
            print("Removed crontab entry.")
        return 0
    if action not in ("show", "install"):
        raise SystemExit("schedule action must be show, install, or remove")
    times, wd = _when(every, day, time)
    if action == "show":
        print("Schedule: %s.\n" % describe(every, day, times))
        if mac:
            print("Would write %s:\n" % agent)
            print(plistlib.dumps(plist(paths, times, wd)).decode())
        else:
            print("Would add these crontab lines:\n" + "\n".join(cron_lines(paths, times, wd)))
        return 0
    if action == "install":
        paths.state.mkdir(parents=True, exist_ok=True)
        if mac:
            agent.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["launchctl", "unload", str(agent)], capture_output=True)
            agent.write_bytes(plistlib.dumps(plist(paths, times, wd)))
            subprocess.run(["launchctl", "load", str(agent)], check=True)
            print("Installed: the council will run %s (or when the Mac wakes, if it was asleep).\n"
                  "Schedule file: %s\nRuns log to %s." % (describe(every, day, times), agent,
                                                          paths.state / "schedule.log"))
        else:
            res = _run_crontab(["-l"], capture_output=True, text=True)
            cur = res.stdout if res.returncode == 0 else ""
            lines = [l for l in cur.splitlines() if MARK not in l] + cron_lines(paths, times, wd)
            _run_crontab(["-"], input="\n".join(lines) + "\n", text=True, check=True)
            print("Installed: the council will run %s." % describe(every, day, times))
        return 0
