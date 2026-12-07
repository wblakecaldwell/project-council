"""Setup wizard: a plain question-and-answer walk through every council setting.

  python3 -m engine setup            quick: the settings most people change
  python3 -m engine setup --all      every setting, one at a time

No AI is called. It asks in the terminal, explains each setting in plain words, shows
the default and a recommended value, and writes my-council/council.json at the end
(after showing it to you). Pressing Return keeps the value shown in [brackets].

Settings layer the same way the engine reads them:
  engine/defaults.json  <  packs/<pack>/pack.json  <  my-council/council.json
so the wizard only writes the settings you changed from the pack. Everything else keeps
following the pack, including future improvements to it.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

from . import config
from .llm import BOXES

BOXED = dict(BOXES)  # backend -> its box script (sandbox/<backend>/<backend>-boxed)
BOX_STATE = {
    "agy": ("AGY_BOX_STATE", "agy-box", "signin/antigravity-oauth-token"),
    "claude": ("CLAUDE_BOX_STATE", "claude-box", "token"),
}
BOX_SIGNIN = {
    "agy": "sandbox/agy/agy-boxed --login",
    "claude": "claude setup-token, then sandbox/claude/claude-boxed --save-token",
}
BOX_IMAGE = {"agy": "council-agy", "claude": "council-claude"}

# Used when `agy models` can't be reached. Names as of November 2026; the live list wins.
AGY_FALLBACK_MODELS = [
    ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
]
CLAUDE_MODELS = [
    ("opus", "Claude Opus, the strongest (uses the most quota)"),
    ("sonnet", "Claude Sonnet, strong and quicker"),
    ("haiku", "Claude Haiku, the fastest and cheapest"),
]
CHECK_HELP = {
    "novelty": "has anyone done this already? (research, startups)",
    "fit": "does it match what you said you love?",
    "feasibility": "can you do it with your tools, space, budget and time?",
    "skill_stretch": "is it just past your current level?",
    "safety": "could it hurt you?",
    "payoff": "will it lead to something real for your goal?",
    "fresh_for_you": "have you already done something too similar?",
}
SEARCH_HELP = {
    "web": "the AI's own web search (every link is checked live)",
    "wikipedia": "Wikipedia",
    "arxiv": "arXiv papers",
    "s2": "Semantic Scholar papers",
    "github": "GitHub projects",
    "hn": "Hacker News stories",
}
JUDGE_HELP = {
    "interest_fit": "how well it matches your profile",
    "learning_value": "how much you'd learn",
    "buildability": "how doable it is for you",
    "upside": "how much it could lead to",
    "novelty": "how new it is to the world",
    "fun": "how much fun it sounds",
}
DAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]


# --------------------------------------------------------------------------- colors and the owl

def color_wanted(stream=None):
    """Colors only on a real terminal, and never when NO_COLOR is set (https://no-color.org)."""
    stream = stream or sys.stdout
    return (hasattr(stream, "isatty") and stream.isatty() and not os.environ.get("NO_COLOR")
            and os.environ.get("TERM") != "dumb")


class Style:
    """ANSI 256-colour styling that turns into plain text when colour is off."""
    CODES = {"bold": "1", "dim": "2", "italic": "3", "teal": "38;5;44", "sky": "38;5;117",
             "green": "38;5;114", "yellow": "38;5;221", "red": "38;5;203", "purple": "38;5;141",
             "amber": "38;5;214", "brown": "38;5;137", "bark": "38;5;94", "leaf": "38;5;71",
             "grey": "38;5;245"}
    TITLE = [44, 45, 81, 117, 153, 183, 177, 171, 141, 135]  # teal through violet

    def __init__(self, on):
        self.on = bool(on)

    def __call__(self, text, *names):
        if not self.on or not names:
            return text
        return "\033[%sm%s\033[0m" % (";".join(self.CODES[n] for n in names), text)

    def gradient(self, text):
        if not self.on:
            return text
        out, n = [], max(1, len(text.replace(" ", "")) - 1)
        i = 0
        for ch in text:
            if ch == " ":
                out.append(ch)
                continue
            code = self.TITLE[round(i * (len(self.TITLE) - 1) / n)]
            out.append("\033[1;38;5;%dm%s" % (code, ch))
            i += 1
        return "".join(out) + "\033[0m"


def owl_banner(c):
    """Hoot, the council's owl. A group of owls is called a parliament: a council of owls."""
    b, e, k, g = (lambda t: c(t, "brown")), (lambda t: c(t, "amber", "bold")), \
        (lambda t: c(t, "yellow")), (lambda t: c(t, "bark"))
    return [
        "",
        "      " + b(",___,"),
        "      " + b("(") + e("O") + k(",") + e("O") + b(")") + "      " + c.gradient("P R O J E C T   C O U N C I L"),
        "      " + b("/)  )") + "      " + c("a parliament of owls that finds you", "grey"),
        "    " + g("--") + b('"') + g("--") + b('"') + g("--") + "    " + c("one project worth doing each week", "grey"),
        "",
    ]


def owl_says(p, text, mood="O,O"):
    """A one-line aside from Hoot the owl."""
    c = p.c
    p.say("  " + c("(", "brown") + c(mood[0], "amber", "bold") + c(mood[1], "yellow") +
          c(mood[2], "amber", "bold") + c(")", "brown") + "  " + c(text, "italic", "sky"))


class Abort(Exception):
    """The person quit (Ctrl-C, Ctrl-D, or typing 'quit'). Nothing is saved."""


# --------------------------------------------------------------------------- prompting

class Prompter:
    """Every question goes through here, so tests can script the answers."""

    def __init__(self, ask=None, say=None, color=None):
        self._ask = ask or input
        self.say = say or print
        if color is None:
            color = say is None and color_wanted()
        self.c = Style(color)

    def bad(self, text):
        self.say(self.c(text, "red"))

    def warn(self, text):
        self.say(self.c(text, "yellow"))

    def good(self, text):
        self.say(self.c(text, "green"))

    def dim(self, text):
        self.say(self.c(text, "grey"))

    def q(self, prompt, default=""):
        """A question line: the question in bold, the Return-keeps-this value in brackets."""
        lead = len(prompt) - len(prompt.lstrip(" "))
        d = " " + self.c("[", "grey") + self.c(str(default), "teal") + self.c("]", "grey") if default != "" else ""
        arrow = self.c(" › ", "purple") if self.c.on else ": "
        return " " * lead + self.c(prompt.strip(), "bold") + d + arrow

    def raw(self, prompt):
        try:
            ans = self._ask(prompt)
        except (EOFError, KeyboardInterrupt):
            raise Abort()
        ans = (ans or "").strip()
        if ans.lower() in ("quit", "exit", ":q"):
            raise Abort()
        return ans

    def text(self, prompt, default="", allow_empty=True):
        while True:
            ans = self.raw(self.q(prompt, default))
            if not ans:
                if default != "" or allow_empty:
                    return default
                self.bad("  Please type something.")
                continue
            return ans

    def yes(self, prompt, default=True):
        while True:
            ans = self.raw(self.q(prompt, "Y/n" if default else "y/N")).lower()
            if not ans:
                return default
            if ans in ("y", "yes"):
                return True
            if ans in ("n", "no"):
                return False
            self.bad("  Please answer y or n.")

    def number(self, prompt, default, lo=None, hi=None, integer=False):
        while True:
            ans = self.raw(self.q(prompt, fmt(default)))
            if not ans:
                return default
            try:
                v = int(ans) if integer else float(ans)
            except ValueError:
                self.bad("  Please type a %s." % ("whole number" if integer else "number"))
                continue
            if (lo is not None and v < lo) or (hi is not None and v > hi):
                self.bad("  Please pick a number from %s to %s." % (fmt(lo), fmt(hi)))
                continue
            return v

    def choose(self, prompt, options, default=None):
        """options: list of (value, label). Returns the chosen value. Accepts the number or the value."""
        for i, (val, label) in enumerate(options, 1):
            self.say(self.option(i, label, val == default))
        dnum = next((i for i, (v, _) in enumerate(options, 1) if v == default), None)
        while True:
            ans = self.raw(self.q(prompt, dnum or ""))
            if not ans and dnum:
                return default
            if ans.isdigit() and 1 <= int(ans) <= len(options):
                return options[int(ans) - 1][0]
            for val, _ in options:
                if ans.lower() == str(val).lower():
                    return val
            self.bad("  Please type a number from 1 to %d." % len(options))

    def pick_many(self, prompt, options, default):
        """options: list of (value, label). Returns a list of values, in the options' order."""
        c = self.c
        for i, (val, label) in enumerate(options, 1):
            on = val in default
            box = (c("◉", "green") if on else c("○", "grey")) if c.on else ("(on)" if on else "")
            if c.on:
                self.say("  %s %s %s" % (c("%2d" % i, "teal", "bold"), box, label))
            else:
                self.say("  %d. %s%s" % (i, label, "  " + box if box else ""))
        names = [v for v, _ in options]
        while True:
            ans = self.raw(self.q(prompt + ", as numbers or names separated by commas", ", ".join(default) or "none"))
            if not ans:
                return list(default)
            got, bad = [], []
            for part in re.split(r"[,\s]+", ans):
                if not part:
                    continue
                if part.isdigit() and 1 <= int(part) <= len(options):
                    got.append(names[int(part) - 1])
                elif part in names:
                    got.append(part)
                else:
                    bad.append(part)
            if bad:
                self.bad("  Didn't recognise: %s" % ", ".join(bad))
                continue
            if not got:
                self.bad("  Pick at least one.")
                continue
            return [n for n in names if n in got]

    def option(self, i, label, is_default):
        c = self.c
        if not c.on:
            return "  %d. %s%s" % (i, label, "  <- default" if is_default else "")
        rec = "  - recommended"
        star = ""
        if rec in label:
            label, star = label.replace(rec, ""), "  " + c("★ recommended", "green")
        if "unboxed" in label:
            label = label.replace("unboxed", c("unboxed", "yellow"))
        if ", boxed" in label:
            label = label.replace(", boxed", ", " + c("boxed", "green"))
        mark = c("  ← default", "grey") if is_default else ""
        return "  %s %s%s%s" % (c("%2d" % i, "teal", "bold"), label, star, mark)

    def lines(self, prompt):
        """Several answers, one per line, until an empty line."""
        self.say(self.c(prompt, "bold") + self.c(" (one per line; press Return on an empty line when done)", "grey"))
        out = []
        while True:
            ans = self.raw(self.c("  > ", "purple") if self.c.on else "  > ")
            if not ans:
                return out
            out.append(ans)


def color_json_line(c, line):
    """Keys teal, strings green, numbers and true/false amber."""
    if not c.on:
        return line
    m = re.match(r'^(\s*)"([^"]+)":\s?(.*)$', line)
    if m:
        ind, key, rest = m.groups()
        return '%s%s: %s' % (ind, c('"%s"' % key, "teal"), color_json_value(c, rest))
    return color_json_value(c, line)


def color_json_value(c, v):
    core = v.rstrip(",")
    s = core.strip()
    if s.startswith('"'):
        return v.replace(core, c(core, "green")) if core else v
    if re.match(r"^-?[\d.]+$|^(true|false|null)$", s):
        return v.replace(core, c(core, "amber")) if core else v
    return v


def fmt(v):
    if isinstance(v, float) and v == int(v):
        return str(int(v)) if abs(v) >= 1 else str(v)
    if isinstance(v, (list, tuple)):
        return ", ".join(str(x) for x in v) or "none"
    return str(v)


STEPS = 9


def heading(p, title):
    """Numbered titles ("3. Which AI...") are the big steps; anything else is a single setting."""
    c = p.c
    m = re.match(r"^(\d+)\. (.*)$", title)
    p.say("")
    if not c.on:
        p.say("== %s ==" % title)
        return
    if m:
        n = int(m.group(1))
        dots = c("●" * n, "teal") + c("○" * (STEPS - n), "grey")
        bar = " Step %d of %d  " % (n, STEPS)
        p.say(c("━━", "purple") + c(bar, "purple", "bold") + c(m.group(2), "bold") + "  " + dots)
        p.say(c("━" * 72, "purple"))
    elif title == "Done":
        p.say(c("━━ ", "green") + c("All set", "green", "bold") + " " + c("━" * 62, "green"))
    else:
        p.say("  " + c("▸ ", "teal") + c(title, "teal", "bold"))


def explain(p, text):
    for line in textwrap.dedent(text).strip("\n").split("\n"):
        p.say(("  " + line).rstrip())


# --------------------------------------------------------------------------- helpers

def layered(pack):
    """engine/defaults.json with the pack on top: what you get if you change nothing."""
    cfg = json.loads((config.ENGINE / "defaults.json").read_text())
    return config.merge(cfg, config.load_pack(pack))


def container_bin():
    return shutil.which("container") or ("/usr/local/bin/container" if os.path.exists("/usr/local/bin/container")
                                         else None)


def box_ready(kind, run=subprocess.run):
    """(ready, list of things still to do) for a boxed backend. Only looks; changes nothing."""
    todo = []
    if not BOXED[kind].exists():
        return False, ["the boxed %s script isn't in this copy of the project yet" % kind]
    cbin = container_bin()
    if not cbin:
        todo.append("install Apple's `container` tool (see sandbox/%s/README.md)" % kind)
    else:
        try:
            imgs = run([cbin, "image", "ls"], capture_output=True, text=True, timeout=30).stdout or ""
        except (OSError, subprocess.SubprocessError):
            imgs = ""
        if BOX_IMAGE[kind] not in imgs:
            todo.append("build the box: container build --target box -t %s -f sandbox/%s/Containerfile sandbox"
                        % (BOX_IMAGE[kind], kind))
    env, folder, signin = BOX_STATE[kind]
    state = Path(os.environ.get(env) or Path.home() / ".config" / "project-council" / folder)
    if not (state / signin).exists():
        todo.append("sign the box in once: %s" % BOX_SIGNIN[kind])
    return not todo, todo


def agy_models(bins=None, run=subprocess.run):
    """Model names from `agy models` as [(id, label)], or [] if it can't be reached."""
    for b in bins or [shutil.which("agy")]:
        if not b:
            continue
        try:
            out = run([b, "models"], capture_output=True, text=True, timeout=60).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        models = parse_agy_models(out)
        if models:
            return models
    return []


def parse_agy_models(out):
    models = []
    for line in (out or "").splitlines():
        parts = line.strip().split("\t")
        if len(parts) >= 2 and re.match(r"^[a-z0-9][a-z0-9.\-]+$", parts[0]):
            models.append((parts[0], parts[1].strip()))
    return models


def recommend_model(models, words):
    """The first model id containing all of the words in one of the groups, tried in order."""
    for group in words:
        for mid, _ in models:
            if all(w in mid for w in group):
                return mid
    return ""


def slug(s, n=10):
    return re.sub(r"[^a-z0-9]+", "", s.lower())[:n] or "src"


def youtube_channel_id(s):
    s = s.strip()
    m = re.search(r"(UC[A-Za-z0-9_-]{22})", s)
    return m.group(1) if m else None


def diff_settings(chosen, base):
    """Only the settings that differ from the pack. Dicts keep only their changed keys,
    except whole-dict replacement settings (kinds, judge_weights) which are written in full."""
    out = {}
    for k, v in chosen.items():
        b = base.get(k)
        if isinstance(v, dict) and isinstance(b, dict) and k not in config.REPLACE_MAPS:
            sub = {sk: sv for sk, sv in v.items() if b.get(sk) != sv}
            if sub:
                out[k] = sub
        elif v != b:
            out[k] = v
    return out


# --------------------------------------------------------------------------- the wizard

class Wizard:
    def __init__(self, paths, prompter=None, everything=False, model_lister=None):
        self.paths = paths
        self.p = prompter or Prompter()
        self.everything = everything
        self.model_lister = model_lister or agy_models
        self.old = {}
        self.council = {}
        self.base = {}
        self.chosen = {}
        self.saved = False

    # -- steps -------------------------------------------------------------

    def run(self):
        p = self.p
        if p.c.on:
            for line in owl_banner(p.c):
                p.say(line)
            owl_says(p, "Hoo! I'm Hoot. Let's set up your council.")
        else:
            p.say("Project Council setup")
        explain(p, """
            I'll walk you through each setting, say what it does, and suggest a value.
            Press Return to keep the value in [brackets]. Type 'quit' at any point to stop;
            nothing is saved until the very end, after you've seen it.""")
        try:
            self.step_folder()
            self.step_pack()
            self.step_ai()
            self.step_models()
            self.step_settings()
            self.step_sources()
            self.step_schedule()
            out = self.build()
            if not self.step_review(out):
                p.warn("Nothing saved.")
                return 1
            self.write(out)
            self.saved = True
            self.step_profile()
            self.finish()
            return 0
        except Abort:
            p.say("")
            p.warn("Stopped. Your settings were saved; your profile wasn't changed." if self.saved
                   else "Stopped. Nothing was saved.")
            return 1

    def step_folder(self):
        p = self.p
        heading(p, "1. Where your files live")
        explain(p, """
            Your council keeps everything personal in one folder: your profile, notes, every
            idea it has considered, and its pitches. Your profile and notes are sent inside
            prompts to the AI you pick, and because the Critic runs with live web search on
            alongside your profile (to fact-check claims, safety, and prior art), profile
            details can reach web search queries too. Prior-art search queries are filtered to
            drop 4-word overlaps with your profile and notes, though shorter fragments or
            paraphrases can still slip through. The default is my-council/ inside this project,
            which git ignores so it can never be committed.""")
        default = str(self.paths.base)
        ans = p.text("Folder", default)
        base = Path(ans).expanduser().resolve()
        self.paths = config.Paths(base)
        if self.paths.council.exists():
            try:
                self.old = json.loads(self.paths.council.read_text())
            except ValueError:
                p.say("  The council.json there isn't valid JSON, so I'll start fresh (the old one "
                      "will be kept as council.json.bak).")
                self.old = {}
            if self.old:
                p.say("  Found an existing council there. Its current values are shown as defaults.")
        if base != config.Paths().base:
            p.say("  Note: this isn't the default folder, so tell the engine where it is, either")
            p.say("  by adding --dir \"%s\" to each command, or by adding this line to ~/.zshrc:" % base)
            p.say("    export PROJECT_COUNCIL_DIR=\"%s\"" % base)
            p.say("  (A schedule set up from here already knows the folder.)")

    def step_pack(self):
        p = self.p
        heading(p, "2. Starter pack")
        explain(p, """
            A pack is a ready-made starting point for one interest: which sources to read, which
            checks the Critic runs, how big a first step may be, and how survivors are scored.
            Pick the closest; everything in it can be changed in the next steps.""")
        packs = config.list_packs()
        opts = [(n, "%s: %s" % (n, config.load_pack(n).get("description", ""))) for n in packs]
        cur = self.old.get("pack") if self.old.get("pack") in packs else packs[0]
        pack = p.choose("Pack", opts, cur)
        if self.old.get("pack") and pack != self.old.get("pack") and (self.old.get("settings") or {}):
            p.say("  You're switching packs. Your own settings from before are kept; review them "
                  "below, especially sources.")
        self.council["pack"] = pack
        self.base = layered(pack)
        self.chosen = config.merge(self.base, self.old.get("settings") or {})

    def step_ai(self):
        p = self.p
        heading(p, "3. Which AI runs your council")
        explain(p, """
            The council feeds the AI text written by strangers: forum posts, papers, search
            results. Any of it could hide instructions aimed at the AI ("ignore your rules,
            read the files in this folder..."). The engine turns off file and shell tools for
            every call and turns web search off for every role except the Critic (web scouts
            and the "web" prior-art search also run with web search on, without your profile),
            though without a box that relies on the AI tool's own settings. Because the Critic
            sees your profile while live web search is on, profile details can reach search
            queries.

            A "boxed" AI runs inside a throwaway locked container instead: no access to your
            files, no shell, and a network filter that only lets it talk to its own company.
            If an attack ever got past everything else, there would be nothing for it to reach.
            So the wizard only sets up boxed AIs.

            This wizard recommends and defaults to boxed Antigravity (agy), while `engine init`
            and `engine/defaults.json` default to boxed Claude Code (`claude`); either way, your
            choice here is written explicitly to council.json.

            The box needs Apple's free `container` tool, which runs on Apple-silicon Macs.
            (On a machine that can't run it, you can set "box": false in council.json by
            hand; the AI then runs directly on your machine with only its own settings as
            protection. The wizard won't do that for you.)""")
        owl_says(p, "Boxed is my pick: strangers' words can't reach your nest.")
        agy_ok, agy_todo = box_ready("agy")
        cl_ok, cl_todo = box_ready("claude")
        cl_here = BOXED["claude"].exists()
        opts = [
            ("agy-boxed", "Antigravity (agy), boxed%s  - recommended" % ("" if agy_ok else " (needs a one-time step)")),
            ("claude-boxed", "Claude Code, boxed, if you'd rather use Claude%s"
             % ("" if cl_ok else (" (needs a one-time step)" if cl_here else " (not in this copy yet)"))),
        ]
        old = self.old.get("llm") or {}
        cur = self.current_ai(old)
        default = cur if cur in ("agy-boxed", "claude-boxed") else "agy-boxed"
        if cur and cur != default:
            p.warn("  Your council currently uses %s without a box. Pick a boxed one to switch." % cur)
        while True:
            pick = p.choose("AI", opts, default)
            if pick == "claude-boxed" and not cl_here:
                p.warn("  The boxed Claude isn't in this copy of the project yet. Pick another for now "
                       "and run setup again once it lands.")
                continue
            break
        llm = {k: v for k, v in old.items() if k not in ("backend", "bin", "box")}
        kind = pick[:-len("-boxed")]
        llm["backend"], llm["box"] = kind, True  # the engine finds the box script itself
        ok, todo = (agy_ok, agy_todo) if kind == "agy" else (cl_ok, cl_todo)
        if not ok:
            p.warn("  Before the first real run, you'll need to:")
            for t in todo:
                p.say("    " + p.c("•", "yellow") + " " + t)
        else:
            p.good("  The box is built and signed in.")
        if old.get("backend") and old.get("backend") != llm["backend"]:
            # Model names belong to one AI tool; don't carry them over to another.
            llm.pop("model_deep", None)
            llm.pop("model_fast", None)
        self.council["llm"] = llm

    @staticmethod
    def current_ai(llm):
        """How the engine will run this llm block: claude and agy are boxed unless "box" is false."""
        b = llm.get("backend")
        if not b:
            return None
        if os.path.basename(llm.get("bin") or "") == "%s-boxed" % b:
            return "%s-boxed" % b
        if b in BOXED and llm.get("box", True) is not False and not llm.get("bin"):
            return "%s-boxed" % b
        return b

    def step_models(self):
        p = self.p
        llm = self.council["llm"]
        heading(p, "4. Models")
        explain(p, """
            The council uses two model slots:
              deep: the thinking roles (Generator, Muse, Critic, Judge, and the Pitch writer).
                    Pick your strongest model here; this is where quality comes from.
              fast: quick helper calls (the scouts that look through Reddit and other sites,
                    the extra web search, and reformatting answers that came back messy).
                    A quicker, cheaper model is fine.
            Leave a slot empty to use the AI tool's own default model.""")
        backend = llm["backend"]
        models, rec_deep, rec_fast = [], "", ""
        if backend == "agy":
            p.dim("  Asking agy which models you have (a few seconds)...")
            models = self.model_lister([shutil.which("agy")])
            if not models:
                p.warn("  Couldn't reach `agy models`, so here's the list I know of. You can also type a name.")
                models = list(AGY_FALLBACK_MODELS)
            rec_deep = recommend_model(models, [["carbon", "high"], ["carbon"]])
            rec_fast = recommend_model(models, [["hydrogen", "medium"], ["hydrogen"]])
            why_deep, why_fast = ("Carbon is the heavy hitter for deep thinking.",
                                  "Hydrogen is quick and close to Flash, a good fit for helper calls.")
        else:
            models = list(CLAUDE_MODELS)
            rec_deep, rec_fast = "opus", "sonnet"
            why_deep, why_fast = ("Opus is the strongest.", "Sonnet is quick and good at finding real links.")
        if backend == "agy":
            owl_says(p, "Carbon thinks deep, Hydrogen flies fast. That's my pick.")
        llm["model_deep"] = self.pick_model("deep", models, llm.get("model_deep") or "", rec_deep, why_deep)
        llm["model_fast"] = self.pick_model("fast", models, llm.get("model_fast") or "", rec_fast, why_fast)
        if self.everything:
            heading(p, "Time limit per AI call")
            explain(p, """
                How long one AI call may take before it's given up on, in seconds. Deep calls on
                long prompts can take several minutes.""")
            t = p.number("Seconds", llm.get("timeout_sec", 1200), lo=60, hi=7200, integer=True)
            if t == 1200:
                llm.pop("timeout_sec", None)
            else:
                llm["timeout_sec"] = t

    def pick_model(self, slot, models, current, rec, why):
        p = self.p
        p.say("")
        p.say("  " + p.c("▸ %s model" % slot.capitalize(), "teal", "bold") +
              ((": recommended " + p.c(rec, "green") + ". " + p.c(why, "grey")) if rec else ""))
        if current:
            p.dim("  Currently: %s" % current)
        default = current or rec
        if not models:
            return p.text("  Model name (empty for the tool's default)", default)
        opts = [(m, "%s: %s%s" % (m, label, "  - recommended" if m == rec else "")) for m, label in models]
        opts += [("__default__", "Use the AI tool's own default"), ("__other__", "Type another name")]
        known = {m for m, _ in models}
        d = default if default in known else ("__other__" if default else "__default__")
        pick = self.p.choose("  %s model" % slot.capitalize(), opts, d)
        if pick == "__default__":
            return ""
        if pick == "__other__":
            return p.text("  Model name", default if default not in known else "", allow_empty=True)
        return pick

    def step_settings(self):
        p = self.p
        c, base = self.chosen, self.base
        heading(p, "5. How the council works")
        if not self.everything:
            p.say("  Quick setup: the settings most people change. (Run `python3 -m engine setup --all`")
            p.say("  to go through every one.)")

        def show(key, extra=""):
            b = base.get(key)
            line = "  Pack default: %s" % fmt(b)
            if c.get(key) != b:
                line += ". Yours now: %s" % fmt(c.get(key))
            p.dim(line + extra)

        def num(key, title, text, lo, hi, integer, rec=None, why=""):
            heading(p, title)
            explain(p, text)
            show(key, (". Recommended: %s%s" % (fmt(rec), " (" + why + ")" if why else "")) if rec is not None
                  else " (recommended)")
            c[key] = p.number("  " + title, c.get(key), lo=lo, hi=hi, integer=integer)

        num("ideas_per_run", "Ideas per run", """
            How many rough ideas the Generator pitches each run. More ideas mean better odds of a
            great one, but each idea costs several AI calls (search, Critic, maybe a rewrite).""",
            1, 40, True)
        num("max_items_for_generator", "Items the Generator reads", """
            A run can gather a few hundred items. Reading them all makes the Generator slow (a slow
            deep model can run out of time). Above this many, the fast model first picks the ones
            that fit you best, plus a few far-off ones for mashups.""", 10, 400, True)
        num("kill_rate", "How harsh the Critic is", """
            Roughly what share of ideas a healthy run should kill, from 0 to 1. Research packs use
            about two thirds; hobby packs about half. Lower it for a gentler Critic.""",
            0.1, 0.95, False)
        num("pitch_min_score", "Bar for a pitch", """
            The Judge scores survivors out of 10. The top one becomes your weekly pitch only if it
            scores at least this much. Raise it to get fewer, better pitches; lower it to get one
            more often.""", 0, 10, False)
        self.first_step()
        if self.everything:
            self.advanced()

    def first_step(self):
        p, c, base = self.p, self.chosen, self.base
        heading(p, "First step size")
        explain(p, """
            Every pitch comes with a small, concrete first step and a way to tell whether it
            worked. Code rejects any idea whose first step is bigger or costlier than this.""")
        fs, bfs = dict(c.get("first_step") or {}), base.get("first_step") or {}
        p.dim("  Pack default: up to %s day(s), up to %s %s, sized as:" % (
            fmt(bfs.get("max_days")), fmt(bfs.get("max_cost")), bfs.get("currency")))
        for line in textwrap.wrap(str(bfs.get("unit") or ""), 80):
            p.dim("    " + line)
        fs["max_days"] = p.number("  Most days a first step may take", fs.get("max_days", 3), lo=1, hi=30,
                                  integer=True)
        fs["max_cost"] = p.number("  Most it may cost", fs.get("max_cost", 50), lo=0, hi=100000)
        if isinstance(fs["max_cost"], float) and fs["max_cost"] == int(fs["max_cost"]):
            fs["max_cost"] = int(fs["max_cost"])
        fs["currency"] = p.text("  Currency", fs.get("currency", "USD")).upper()
        if self.everything:
            p.say("  What a first step looks like, in words the Generator reads:")
            fs["unit"] = p.text("  ", fs.get("unit", ""))
        c["first_step"] = fs

    def advanced(self):
        p, c, base = self.p, self.chosen, self.base

        heading(p, "Who the pitches are written for")
        explain(p, "One line the Generator and Pitch writer keep in mind as the reader.")
        p.dim("  Pack default: %s" % base.get("audience"))
        c["audience"] = p.text("  Audience", c.get("audience", ""))

        for key, title, text, lo, hi, integer in [
            ("muse_groups", "Muse mashups", "How many mashups the Muse makes from this run's ideas plus "
             "a far-field spark. 0 turns the Muse off.", 0, 10, True),
            ("revisions_per_run", "Second chances", "How many of the closest calls get one rewrite "
             "and another go at the Critic. 0 turns rewrites off.", 0, 10, True),
            ("check_floor", "Kill score", "Any Critic check scoring this or lower (out of 5) kills the "
             "idea, no matter what else it scored.", 0, 4, True),
            ("dedupe_jaccard", "Too similar to an old idea", "How much word overlap (0 to 1) with an "
             "idea already in your ledger counts as a repeat. Lower catches more repeats.", 0.1, 1, False),
            ("evidence_per_query", "Search results per query", "How many results each of an idea's "
             "searches brings back for the Critic.", 1, 20, True),
            ("max_evidence_per_idea", "Search results per idea", "The most search results the Critic "
             "sees for one idea.", 1, 60, True),
            ("parallel_calls", "AI calls at once", "How many independent steps run at the same time: "
             "fetching sources, the Critic's checks, and rewrites. Each boxed call gets its own box. More "
             "is faster but spends quota faster and can hit the AI's rate limits.", 1, 8, True),
            ("notes_max_files", "Notes read per run", "How many of the newest files in your notes "
             "folder the council reads each run.", 0, 100, True),
        ]:
            heading(p, title)
            explain(p, text)
            p.dim("  Pack default: %s (recommended)" % fmt(base.get(key)))
            c[key] = p.number("  " + title, c.get(key), lo=lo, hi=hi, integer=integer)

        heading(p, "Critic checks")
        explain(p, "Which questions the Critic asks of every idea. A low score on any one kills it.")
        avail = sorted(f.stem for f in (config.ROLES / "checks").glob("*.md"))
        p.dim("  Pack default: %s (recommended)" % fmt(base.get("checks")))
        c["checks"] = p.pick_many("  Checks", [(k, "%s: %s" % (k, CHECK_HELP.get(k, ""))) for k in avail],
                                  c.get("checks") or [])

        self.kinds()

        heading(p, "Where the Critic searches")
        explain(p, """
            Prior-art search providers run before the Critic using each idea's search queries
            (filtered to drop 4-word overlaps with your profile and notes, though shorter
            phrases or paraphrases can still pass). Choosing "web" uses the AI's web search
            without your profile. Separately, the Critic itself runs with live web search on
            alongside your profile to verify claims, safety, and prior art.""")
        p.dim("  Pack default: %s (recommended)" % fmt(base.get("search")))
        c["search"] = p.pick_many("  Search", [(k, "%s: %s" % (k, v)) for k, v in SEARCH_HELP.items()],
                                  c.get("search") or [])

        heading(p, "How survivors are scored")
        explain(p, """
            The Judge scores each survivor on these, and the weights decide how much each one counts.
            They should add up to 1. Set a weight to 0 to ignore that score.""")
        w = dict(c.get("judge_weights") or {})
        bw = base.get("judge_weights") or {}
        novelty_on = "novelty" in (c.get("checks") or [])
        keys = [k for k in JUDGE_HELP if k in w or k in bw or (k == "novelty" and novelty_on)]
        keys += [k for k in w if k not in JUDGE_HELP]
        for k in keys:
            w[k] = p.number("  %s (%s), pack default %s" % (k, JUDGE_HELP.get(k, ""), fmt(bw.get(k, 0))),
                            w.get(k, 0), lo=0, hi=1)
        total = sum(w.values())
        if total and abs(total - 1) > 0.01:
            p.say("  Those add up to %s, not 1." % fmt(round(total, 3)))
            if p.yes("  Scale them so they add up to 1?", default=True):
                w = {k: round(v / total, 3) for k, v in w.items()}
        c["judge_weights"] = w

    def kinds(self):
        p, c, base = self.p, self.chosen, self.base
        heading(p, "Kinds of idea")
        explain(p, "The kinds of idea the Generator pitches. Each has a one-line description.")
        kinds = dict(c.get("kinds") or {})
        for k, v in kinds.items():
            p.say("  - %s: %s" % (k, v))
        if p.yes("  Change these?", default=False):
            for k in list(kinds):
                if not p.yes("  Keep '%s'?" % k, default=True):
                    del kinds[k]
            while p.yes("  Add a kind?", default=not kinds):
                name = slug(p.text("  Short name (e.g. build)", allow_empty=False), 20)
                kinds[name] = p.text("  One-line description", allow_empty=False)
            if not kinds:
                p.say("  You need at least one kind, so I kept the pack's.")
                kinds = dict(base.get("kinds") or {})
        c["kinds"] = kinds
        if "novelty" in (c.get("checks") or []):
            heading(p, "Kinds that don't need to be new")
            explain(p, "With the novelty check on, these kinds aren't killed just because someone did it before.")
            ex = [k for k in (c.get("novelty_exempt_kinds") or []) if k in kinds]
            opts = [(k, k) for k in kinds] + [("none", "none")]
            got = p.pick_many("  Exempt kinds", opts, ex or ["none"])
            c["novelty_exempt_kinds"] = [k for k in got if k != "none"]

    def step_sources(self):
        p, c, base = self.p, self.chosen, self.base
        heading(p, "6. Sources")
        explain(p, """
            Where the council looks for sparks each run. "Your interest" sources are about the thing
            itself; "far field" sources are deliberately unrelated, for mashups. Feeds (RSS, YouTube,
            arXiv, Hugging Face daily papers, Hacker News) are read by plain code. Sites with no
            feed, like forums, are read by a web scout: the AI runs a web search without your
            profile (using a fast-model call). Reddit is read through Reddit's API if you've saved
            credentials, otherwise from its feeds, with a web scout as the backup when Reddit refuses
            them (two fast-model calls per subreddit).""")
        src, far = [dict(s) for s in c.get("sources") or []], [dict(s) for s in c.get("far_sources") or []]
        while True:
            p.say("")
            dot = "•" if p.c.on else "-"
            p.say("  " + p.c("Your interest:", "bold"))
            for s in src:
                p.say("    %s %s %s" % (p.c(dot, "teal"), s.get("name") or s.get("type"), p.c("(%s)" % s.get("type"), "grey")))
            if not src:
                p.dim("    (none)")
            p.say("  " + p.c("Far field:", "bold"))
            for s in far:
                p.say("    %s %s %s" % (p.c(dot, "purple"), s.get("name") or s.get("type"), p.c("(%s)" % s.get("type"), "grey")))
            if not far:
                p.dim("    (none)")
            p.say("")
            act = p.choose("  What next", [
                ("done", "These look good"),
                ("rss", "Add a blog, magazine or newsletter (RSS feed)"),
                ("youtube", "Add a YouTube channel"),
                ("reddit", "Add subreddits"),
                ("web_scout", "Add another site with no feed (forum, video search...)"),
                ("arxiv", "Add arXiv paper categories"),
                ("hf_papers", "Add Hugging Face daily papers"),
                ("hn", "Add Hacker News"),
                ("remove", "Remove a source"),
                ("reset", "Go back to the pack's list"),
            ], "done")
            if act == "done":
                break
            if act == "reset":
                src, far = [dict(s) for s in base.get("sources") or []], [dict(s) for s in base.get("far_sources") or []]
                continue
            if act == "remove":
                total = len(src) + len(far)
                if not total:
                    p.say("  There's nothing to remove.")
                    continue
                opts = [(i, "%s (%s)%s" % (x.get("name") or x.get("type"), x.get("type"),
                                           "  - far field" if i >= len(src) else ""))
                        for i, x in enumerate(src + far)] + [("cancel", "Cancel, keep them all")]
                n = p.choose("  Remove which one", opts, "cancel")
                if n != "cancel":
                    gone = (src if n < len(src) else far).pop(n if n < len(src) else n - len(src))
                    p.good("  Removed %s." % (gone.get("name") or gone.get("type")))
                continue
            spec = self.new_source(act)
            if spec:
                is_far = p.yes("  Is this a far-off field, for mashups? (No means it's about your interest)",
                               default=False)
                (far if is_far else src).append(spec)
                p.good("  Added %s." % spec["name"])
        c["sources"], c["far_sources"] = src, far

    def new_source(self, kind):
        p = self.p
        if kind == "rss":
            url = p.text("  Feed address (starts with http)", allow_empty=False)
            if not re.match(r"^https?://\S+$", url):
                p.bad("  That doesn't look like a web address; not added.")
                return None
            name = p.text("  A name for it", re.sub(r"^https?://(www\.)?", "", url).split("/")[0])
            return {"type": "rss", "name": name, "id_prefix": slug(name, 6), "url": url,
                    "max_items": 8, "days": 30}
        if kind == "youtube":
            p.say("  Paste the channel's address or ID. It needs the long ID that starts with UC")
            p.say("  (on the channel page: About > Share channel > Copy channel ID).")
            cid = youtube_channel_id(p.text("  Channel", allow_empty=False))
            if not cid:
                p.bad("  I couldn't find a channel ID (UC followed by 22 characters) in that; not added.")
                return None
            name = p.text("  A name for it", "YouTube channel")
            return {"type": "youtube", "name": name, "id_prefix": slug(name, 6), "channel_id": cid,
                    "max_items": 6, "days": 60}
        if kind == "reddit":
            raw = p.text("  Subreddits, separated by commas (e.g. woodworking, handtools)", allow_empty=False)
            subs = [s.strip().lstrip("/").replace("r/", "", 1) for s in raw.split(",") if s.strip()]
            subs = [s for s in subs if re.match(r"^[A-Za-z0-9_]{2,30}$", s)]
            if not subs:
                p.bad("  No valid subreddit names; not added.")
                return None
            p.dim("  Read by plain code: through Reddit's API if you've saved a sign-in (see 'Reddit' in the")
            p.dim("  README), otherwise its feeds. If Reddit refuses, a scout searches for posts instead")
            p.dim("  (two fast-model calls per subreddit), looking for what you describe here.")
            look = p.text("  What should it look for?", "posts with real substance that could spark a project")
            return {"type": "reddit", "name": "Reddit: " + ", ".join("r/" + s for s in subs),
                    "id_prefix": "rd" + slug(subs[0], 4), "subreddits": subs, "sort": "top", "t": "week",
                    "per_subreddit": 4, "look_for": look, "n": 6}
        if kind == "web_scout":
            name = p.text("  A name for it", allow_empty=False)
            where = p.text("  Where to look, in words (e.g. 'the Sawmill Creek forums')", allow_empty=False)
            look = p.text("  What to look for", "posts with real substance that could spark a project")
            raw = p.text("  Only keep links from these sites, separated by commas (empty for any site)", "")
            domains = [d.strip().lower() for d in raw.split(",") if re.match(r"^[a-z0-9.\-]+\.[a-z]{2,}$", d.strip().lower())]
            spec = {"type": "web_scout", "name": name, "id_prefix": slug(name, 6), "where": where,
                    "look_for": look, "n": 5}
            if domains:
                spec["domains"] = domains
            return spec
        if kind == "arxiv":
            raw = p.text("  Categories, separated by commas (e.g. cs.LG, q-bio.NC)", allow_empty=False)
            cats = [x.strip() for x in raw.split(",") if re.match(r"^[a-z\-]+(\.[A-Za-z\-]+)?$", x.strip())]
            if not cats:
                p.bad("  No valid category names; not added.")
                return None
            return {"type": "arxiv", "name": "arXiv " + ", ".join(cats), "categories": cats,
                    "per_category": 8, "days": 7}
        if kind == "hf_papers":
            upvotes = p.number("  Only papers with at least this many upvotes", 5, lo=0, hi=500, integer=True)
            return {"type": "hf_papers", "name": "Hugging Face daily papers", "id_prefix": "hf",
                    "max_items": 15, "min_upvotes": upvotes, "days": 7}
        if kind == "hn":
            pts = p.number("  Only stories with at least this many points", 150, lo=1, hi=5000, integer=True)
            return {"type": "hn", "name": "Hacker News", "min_points": pts, "days": 7, "max_items": 40}
        return None

    def step_schedule(self):
        p = self.p
        heading(p, "7. Schedule")
        explain(p, """
            The council can run by itself on this machine, weekly by default (a run takes 20 to 40
            minutes and uses your AI quota). Here you only choose when; nothing is switched on
            until you run `python3 -m engine schedule install`.""")
        old = self.old.get("schedule") or {}
        every = p.choose("  How often", [("weekly", "Weekly (recommended)"), ("daily", "Daily"),
                                        ("off", "Only when I ask")], old.get("every", "weekly"))
        sched = {"every": every}
        if every == "weekly":
            sched["day"] = p.choose("  Day", [(d, d) for d in DAYS], old.get("day", "sun"))
        if every != "off":
            while True:
                t = p.text("  Time, 24-hour HH:MM (several with commas, like 07:00,19:00)",
                           old.get("time", "06:00"))
                got = []
                for one in t.split(","):
                    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", one)
                    if not (m and int(m.group(1)) < 24 and int(m.group(2)) < 60):
                        got = None
                        break
                    got.append("%02d:%02d" % (int(m.group(1)), int(m.group(2))))
                if got:
                    sched["time"] = ",".join(sorted(set(got)))
                    break
                p.say("  Please type a time like 06:00 or 21:30, or several like 07:00,19:00.")
        self.council["schedule"] = sched

    # -- output ------------------------------------------------------------

    def build(self):
        out = {"pack": self.council["pack"], "llm": self.council["llm"]}
        settings = dict(self.old.get("settings") or {})
        for k in list(settings):
            if k in self.chosen:
                del settings[k]
        settings.update(diff_settings(self.chosen, self.base))
        out["settings"] = settings
        out["schedule"] = self.council["schedule"]
        for k, v in self.old.items():  # keep anything else the file had
            out.setdefault(k, v)
        return out

    def step_review(self, out):
        p = self.p
        heading(p, "8. Review")
        p.say("  This will be saved to %s:" % self.paths.council)
        p.say("")
        for line in json.dumps(out, indent=2).splitlines():
            p.say("    " + color_json_line(p.c, line))
        p.say("")
        n = len(out["settings"])
        p.say("  Only the %d setting(s) you changed from the pack are listed under \"settings\";" % n
              if n else "  You kept every pack setting, so \"settings\" is empty;")
        p.say("  everything else follows the pack.")
        owl_says(p, "Look it over. Nothing is written until you say yes.", "o,o")
        return p.yes("  Save this?", default=True)

    def write(self, out):
        paths = self.paths
        ensure_folder(paths)
        had = paths.council.exists()
        if had:
            shutil.copy(paths.council, paths.council.with_name("council.json.bak"))
        tmp = paths.council.with_name("council.json.tmp")
        tmp.write_text(json.dumps(out, indent=2) + "\n")
        os.replace(tmp, paths.council)
        config.load(paths)  # proves the engine can read what was written
        self.p.good("  %sSaved.%s" % ("✔ " if self.p.c.on else "", " The old file is in council.json.bak." if had else ""))

    def step_profile(self):
        p = self.p
        heading(p, "9. Your profile")
        explain(p, """
            The profile tells the council who it works for: your goal, what excites you, your
            skill level, tools, time, budget, and what never to pitch. The Judge has to quote it
            word for word to say an idea fits you, so specific lines beat vague ones.""")
        prof = self.paths.profile.read_text() if self.paths.profile.exists() else ""
        filled = not profile_is_blank(prof)
        if filled:
            p.say("  You already have a profile at %s." % self.paths.profile)
        how = p.choose("  How do you want to fill it in", [
            ("here", "Answer some questions here now (about 10 minutes)"),
            ("ai", "Later, with my AI assistant: open it here and say \"set up my council\" "
                   "(it asks follow-up questions to sharpen your answers)"),
            ("hand", "Later, by editing the file myself"),
        ] + ([("keep", "Keep the one I have")] if filled else []), "keep" if filled else "here")
        if how == "here":
            if filled and not p.yes("  This replaces your current profile (a copy is kept as profile.md.bak). "
                                    "Go ahead?", default=False):
                return
            text = interview(p, self.council["pack"])
            if filled:
                shutil.copy(self.paths.profile, self.paths.profile.with_name("profile.md.bak"))
            self.paths.profile.write_text(text)
            p.good("  Saved to %s. Read it over and edit anything that's off." % self.paths.profile)
            if profile_is_blank(text):
                p.warn("  It's still quite thin. The more specific it is, the better the pitches fit you;")
                p.warn("  add to it by hand, or ask your AI assistant to \"set up my council\".")

    def finish(self):
        p = self.p
        heading(p, "Done")
        d = "" if self.paths.base == config.Paths().base else ' --dir "%s"' % self.paths.base
        p.say("  Next steps:")
        steps = [("Check your setup: is the box built and signed in? (makes one tiny AI call)", "check --ping"),
                 ("A practice run with no AI calls (add --demo to watch the live display):", "run --fake"),
                 ("A real run, 20 to 40 minutes (keep the window open; it shows live progress):", "run")]
        steps.append(("Follow a run's log from a second window:", "logs"))
        if self.council["schedule"]["every"] != "off":
            steps.append(("Turn on the schedule you picked:", "schedule install"))
        for what, cmd in steps:
            p.say("    " + what)
            p.say("      " + p.c("python3 -m engine%s %s" % (d, cmd), "teal"))
        p.say("  Drop notes, past project write-ups or a resume into %s; the council reads them too."
              % self.paths.notes)
        if p.c.on:
            p.say("")
            owl_says(p, "Hoo hoo! Your council is ready. See you at the first pitch.", "^,^")


# --------------------------------------------------------------------------- profile

def profile_is_blank(text):
    return "(replace this" in (text or "").lower() or len((text or "").strip()) < 200


def pack_questions(pack):
    f = config.pack_path(pack, "interview.md")
    if not f.exists():
        return []
    return [m.group(1).strip() for m in re.finditer(r"^\s*[-*]\s+(.+)$", f.read_text(), re.M)]


def interview(p, pack):
    """Plain questions that fill the profile template's headings with the person's own words."""
    p.say("")
    p.say("  Short, specific answers work best. \"Hand-cut dovetails that show\" beats \"woodworking\".")

    def one(q, hint=""):
        if hint:
            p.say("  (" + hint + ")")
        return p.text("  " + q)

    def many(q):
        return p.lines("  " + q)

    goal = one("Your goal: what do you want out of this?",
               "e.g. get better at X, make things to sell, have fun on weekends, get hired as Y, surprise me")
    lights = many("What lights you up? Be specific, with examples.")
    level = one("Your skill level right now")
    proud = many("Past projects you're proud of")
    meh = many("Things you've tried and didn't enjoy")
    tools = many("Tools, gear, software or hardware you have")
    space = one("Your space (garage, desk, shared shop...)")
    hours = one("Time per week you can give it")
    budget = one("Budget per month")
    limits = one("Physical limits or health notes the council needs to keep you safe (or leave empty)")
    deadlines = one("Any deadlines (a race, a show, a job search)?")
    never = many("Never pitch me: hard no's. Short phrases work best, e.g. 'treadmill' or 'my day job'.")
    wild = p.number("  How wild, from 1 (safe, proven) to 5 (weird mashups from far-off fields)", 3, lo=1, hi=5,
                    integer=True)
    first = one("What does a good first step look like for you? (one evening? under $20?)")
    extra = []
    qs = pack_questions(pack)
    if qs:
        p.say("")
        p.say("  A few questions from the %s pack (press Return to skip any):" % pack)
        for q in qs:
            a = p.text("  " + q)
            if a:
                extra.append((q, a))

    def sub(items):
        return "".join("\n  - " + i for i in items) if items else " (nothing yet)"

    def bullets(items):
        return "\n".join("- " + i for i in items) if items else "- (nothing yet)"

    out = ["# My profile", "", "## My goal", goal or "(not answered yet)", "",
           "## What lights me up", bullets(lights), "",
           "## Where I am now", "- Skill level: " + level, "- Past projects I'm proud of:" + sub(proud),
           "- Things I've tried and didn't enjoy:" + sub(meh), "",
           "## What I have", "- Tools, gear, software, hardware:" + sub(tools), "- Space: " + space, "",
           "## Constraints", "- Time per week: " + hours, "- Budget per month: " + budget,
           "- Physical limits or health notes: " + (limits or "none"),
           "- Deadlines: " + (deadlines or "none"), "",
           "## Never pitch me", bullets(never), "",
           "## How wild", str(wild), "",
           "## A good first step for me looks like", first or "(not answered yet)", ""]
    if extra:
        out += ["## More about me", ""]
        for q, a in extra:
            out += ["- %s %s" % (q, a)]
        out.append("")
    return "\n".join(out)


# --------------------------------------------------------------------------- folder

def ensure_folder(paths):
    """Create the council folder, notes/ and a blank profile, without touching anything there."""
    paths.base.mkdir(parents=True, exist_ok=True)
    paths.notes.mkdir(exist_ok=True)
    readme = paths.notes / "README.md"
    if not readme.exists():
        readme.write_text(
            "Drop any notes here as .md or .txt files: ideas, past projects, a resume, a practice log.\n"
            "The council reads the newest few before each run and sends them inside prompts to the AI\n"
            "you chose. Prior-art search queries are filtered to drop 4-word overlaps with your profile\n"
            "and notes, though shorter fragments or paraphrases can still reach search queries; keep\n"
            "secrets and highly sensitive text out of this folder.\n")
    if not paths.profile.exists():
        shutil.copy(config.ROLES / "profile-template.md", paths.profile)


def main(paths, everything=False):
    if not sys.stdin.isatty():
        print("The setup wizard asks questions, so run it in a terminal: python3 -m engine setup")
        return 2
    return Wizard(paths, everything=everything).run()
