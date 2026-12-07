"""The live run display: what the council is doing right now, while you wait.

A run takes 20 to 40 minutes. In a real terminal this shows a panel pinned to the bottom:
the run's path with the current step lit up, an animated owl for the role that's working
(the parliament: scouts, Generator, Critic, Muse, Judge, Pitch writer), a scoreboard, and
the story so far scrolling above it, ending with the pitch.

It hooks a Run from the outside (its log and its AI calls) and changes nothing about how
the run works. Anywhere else (a scheduled run, a log file, NO_COLOR, --plain) the run prints
its usual plain log lines.
"""
import re
import shutil
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from .wizard import Style, color_wanted

STAGES = [
    ("gather", "Gather"), ("generate", "Generate"), ("gate", "Gate"), ("critic", "Critic"),
    ("revise", "Revise"), ("muse", "Muse"), ("judge", "Judge"), ("pitch", "Pitch"),
]
ORDER = [s for s, _ in STAGES]

# Each role is an owl from Hoot's parliament: (frames, name, what it's doing)
OWLS = {
    "start": (["(O,O)", "(-,-)", "(O,O)", "(O,O)"], "Hoot", "waking the parliament"),
    "gather": (["(O,O)  ", "(o,O)  ", "(O,O)  ", "(O,o)  "], "Scouts", "looking through your sources"),
    "generate": (["(^,^) ✦", "(^,^)✧ ", "(^,^) ✧", "(^,^)✦ "], "Generator", "dreaming up ideas"),
    "gate": (["[≡≡]   ", "[≡ ]   ", "[ ≡]   ", "[≡≡]   "], "The Gate", "plain code checking the rules"),
    "critic": (["(ò,ó)  ", "(ò,ó)! ", "(ò,ó)  ", "(-,-)  "], "Critic", "trying to kill each idea"),
    "revise": (["(ò,ó) ↻", "(ò,ó)↻ ", "(o,o) ↻", "(ò,ó)↻ "], "Critic", "giving the close calls a second chance"),
    "muse": (["(◕,◕) ~", "(◕,◕)~ ", "(◕,◕) ≈", "(◕,◕)≈ "], "Muse", "mashing ideas with a far-off spark"),
    "judge": (["(–,–) ⚖", "(–,–)⚖ ", "(o,o) ⚖", "(–,–)⚖ "], "Judge", "scoring the survivors against your profile"),
    "pitch": (["(O,O) ✎", "(O,O)✎ ", "(o,O) ✎", "(O,O)✎ "], "Pitch writer", "writing up the winner"),
}
STAGE_OF_TAG = [("generator", "generate"), ("critic-", "critic"), ("websearch", "critic"),
                ("revise-", "revise"), ("muse", "muse"), ("judge", "judge"), ("pitch", "pitch"),
                ("scout-", "gather"), ("triage-", "gather")]


def wanted(stream=None):
    return color_wanted(stream or sys.stdout)


def stage_for_tag(tag):
    tag = tag or ""
    for prefix, stage in STAGE_OF_TAG:
        if tag.startswith(prefix):
            return stage
    return None


def visible_len(s):
    return len(re.sub(r"\x1b\[[0-9;]*m", "", s))


# --------------------------------------------------------------------------- the branch scene

PERCH = [("gather", "Scouts"), ("generate", "Generator"), ("critic", "Critic"), ("muse", "Muse"),
         ("judge", "Judge"), ("pitch", "Pitch")]
FACES = {"gather": ["(O,O)", "(o,O)", "(O,O)", "(O,o)"], "generate": ["(^,^)", "(^,^)", "(^,~)", "(^,^)"],
         "critic": ["(ò,ó)", "(ò,ó)", "(ò,ó)", "(-,-)"], "muse": ["(◕,◕)", "(◕,◕)", "(◕,◔)", "(◕,◕)"],
         "judge": ["(–,–)", "(–,–)", "(o,o)", "(–,–)"], "pitch": ["(O,O)", "(O,O)", "(o,O)", "(O,O)"]}
SPARKS = {"gather": ["?  ", " ? ", "  ?", " ? "], "generate": ["✦  ", " ✧ ", "  ✦", " ✧ "],
          "critic": [" ! ", "?! ", " ! ", "   "], "muse": ["~  ", " ♪ ", "  ~", " ♪ "],
          "judge": [" ⚖ ", "⚖  ", " ⚖ ", "  ⚖"], "pitch": [" ✎ ", "  ✎", " ✎ ", "✎  "]}
ROLE_OF = {"revise": "critic", "gate": "critic", "start": None}
COL, LEFT = 13, 3   # owl spacing and left margin
ROWS = 8            # sparks, flight lane, head, face, body, branch, drop zone, names


def perch_x(role):
    for i, (k, _) in enumerate(PERCH):
        if k == role:
            return LEFT + i * COL
    return LEFT


GATE_X = (perch_x("generate") + perch_x("critic")) // 2 + 2


class Scene:
    """Hoot's parliament perched on a branch, with ideas flying between them as blobs.

    Ideas leave the Generator, some bounce off the Gate, the rest pile up at the Critic.
    Killed ones fall off the branch as red ✗; survivors hop over to the Judge; the Muse
    sends mashups back to the Critic; the winner flies to the Pitch writer as a gold ★."""

    def __init__(self):
        self.t = 0
        self.flying = []        # [x, row, target_x, glyph, style..., on_arrive]
        self.falling = []       # [x, row, glyph, style, ttl]
        self.pending = []       # (start_tick, blob) waiting to take off
        self.queue = {"critic": 0, "judge": 0}
        self.gate_drops = 0
        self.owed = 0
        self.winner = False

    # events
    def launch(self, frm, to, n=1, glyph="●", style=("sky",), on_arrive=None, spacing=2):
        for i in range(n):
            self.pending.append((self.t + i * spacing,
                                 [float(perch_x(frm) + 2), 1, perch_x(to) + 2, glyph, style, on_arrive]))

    def ideas_out(self, n):
        self.launch("generate", "critic", n, on_arrive="critic")

    def gated(self, n):
        self.gate_drops += n

    def verdict(self, killed, canary=False):
        if self.queue["critic"]:
            self.queue["critic"] -= 1
        else:
            self.owed += 1  # the verdict beat its blob there; that blob won't pile up
        x = perch_x("critic") + 2
        if killed:
            # falls just beside the Critic, past the branch
            self.falling.append([x + 5, 1, "✗", ("purple", "bold") if canary else ("red", "bold"), 10])
        else:
            self.flying.append([float(x), 1, perch_x("judge") + 2, "●", ("green", "bold"), "judge"])

    def mashups(self, n):
        self.launch("muse", "critic", n, glyph="◆", style=("purple", "bold"), on_arrive="critic")

    def from_scouts(self):
        self.flying.append([0.0, 1, perch_x("gather") + 2, "·", ("sky",), None])

    def pitched(self):
        self.winner = True
        if self.queue["judge"]:
            self.queue["judge"] -= 1
        self.flying.append([float(perch_x("judge") + 2), 1, perch_x("pitch") + 2, "★", ("amber", "bold"), None])

    # motion
    def step(self):
        self.t += 1
        ready = [b for s, b in self.pending if s <= self.t]
        self.pending = [(s, b) for s, b in self.pending if s > self.t]
        self.flying += ready
        keep = []
        for b in self.flying:
            x, row, tx = b[0], b[1], b[2]
            if self.gate_drops and b[5] == "critic" and b[3] == "●" and x < GATE_X <= x + 2:
                self.gate_drops -= 1
                self.falling.append([GATE_X, 1, "·", ("grey",), 6])
                continue
            nx = x + 2 if tx > x else x - 2
            if abs(tx - x) <= 2:
                if b[5] == "critic" and self.owed:
                    self.owed -= 1
                elif b[5] in self.queue:
                    self.queue[b[5]] += 1
                continue
            b[0] = nx
            keep.append(b)
        self.flying = keep
        drops = []
        for f in self.falling:
            f[4] -= 1
            if f[1] < 6:
                f[1] += 1 if f[1] != 4 else 2   # fall past the owl bodies to the drop zone
            if f[4] > 0:
                drops.append(f)
        self.falling = drops

    # drawing
    def rows(self, active, done, width, c):
        grid = [[(" ", ())] * width for _ in range(ROWS)]

        def put(row, x, text, *style):
            for i, ch in enumerate(text):
                if 0 <= x + i < width:
                    grid[row][x + i] = (ch, style)

        for i, x in enumerate(range(0, width)):
            put(5, x, "━", "bark")
        put(1, GATE_X, "┃", "grey")
        put(0, GATE_X - 1, "gate", "grey")
        f = self.t // 2
        for key, name in PERCH:
            x = perch_x(key)
            awake = key == active
            if awake:
                spark = ["★ ★", " ♥ ", "★ ★", " ★ "][f % 4] if key == "pitch" and self.winner else SPARKS[key][f % 4]
                put(0, x + 1, spark, "amber", "bold")
                put(2, x, ",___,", "brown")
                face = FACES[key][f % 4]
                put(3, x, "(", "brown"); put(3, x + 1, face[1], "amber", "bold"); put(3, x + 2, face[2], "yellow")
                put(3, x + 3, face[3], "amber", "bold"); put(3, x + 4, ")", "brown")
                put(4, x, "/)  )", "brown")
                put(7, x, name, "teal", "bold")
            else:
                if key == "pitch" and self.winner:
                    put(0, x + 1, " ♥ ", "red")
                    put(3, x, "(^,^)", "amber")
                elif key in done:
                    put(3, x, "(o,o)", "brown")
                else:
                    zz = ["z  ", " z ", "  Z", "   "][(f + len(name)) % 4]
                    put(0, x + 3, zz, "grey")
                    put(3, x, "(-,-)", "grey")
                put(2, x, ",___,", "grey" if key not in done else "brown")
                put(4, x, "/)  )", "grey" if key not in done else "brown")
                put(7, x, name + (" ✓" if key in done else ""), "green" if key in done else "grey")
            put(5, x + 1, '"', "brown"); put(5, x + 3, '"', "brown")
            q = self.queue.get(key, 0)
            if q:
                put(1, x + 1, ("●" * min(q, 3)) + ("+" if q > 3 else ""), "green" if key == "judge" else "sky")
        for b in self.flying:
            put(b[1], int(b[0]), b[3], *b[4])
        for fl in self.falling:
            put(fl[1], int(fl[0]), fl[2], *fl[3])
        out = []
        for row in grid:
            line, cur, buf = [], None, ""
            for ch, st in row:
                if st != cur and buf:
                    line.append(c(buf, *cur) if cur else buf)
                    buf = ""
                cur = st
                buf += ch
            if buf:
                line.append(c(buf, *cur) if cur else buf)
            out.append("".join(line).rstrip())
        return out


class Display:
    """Draws the panel. All writes go through one lock, so the animation thread and the
    run never print over each other."""

    PANEL = 6

    def __init__(self, out=None, color=True, clock=time.time, animate=True):
        self.out = out or sys.stdout
        self.c = Style(color)
        self.clock = clock
        self.start = clock()
        self.stage = "start"
        self.done = set()
        self.detail = ""
        self.ideas = self.rejected = self.killed = self.survived = 0
        self.canary = "waiting"
        self.calls = 0
        self.titles = {}
        self.frame = 0
        self.drawn = False
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.animate = animate
        self.header = ""
        self.scene = Scene()
        self.drawn_h = 0
        self.step_start = clock()
        self.counter = None  # () -> (real AI calls, answers reused from saved progress)
        self.inflight = []   # ideas the Critic is working on right now

    # -- drawing -------------------------------------------------------------

    def width(self):
        return max(40, min(shutil.get_terminal_size((100, 24)).columns, 110) - 1)

    def fit(self, parts):
        """parts: [(text, style...)]. Cut to the terminal width so the panel never wraps."""
        out, room = [], self.width()
        for text, *style in parts:
            if room <= 0:
                break
            piece = text[:room]
            room -= len(piece)
            out.append(self.c(piece, *style))
        return "".join(out)

    def panel(self):
        with self.lock:
            c = self.c
            _, name, doing = OWLS.get(self.stage, OWLS["start"])
            secs = int(self.clock() - self.start)
            step = int(self.clock() - self.step_start)
            clock = "%d:%02d  this step %d:%02d" % (secs // 60, secs % 60, step // 60, step % 60)
            real, reused = self.counter() if self.counter else (self.calls, 0)
            calls = str(real) + (" (+%d reused)" % reused if reused else "")
            canary = {"waiting": ("waiting", "grey"), "caught": ("caught ✓", "green"),
                      "missed": ("MISSED ✗", "red", "bold")}[self.canary]
            what = self.detail if self.detail.startswith("searching") else \
                doing + (": " + self.detail if self.detail else "")
            role = ROLE_OF.get(self.stage, self.stage)
            done = {k for k in self.done} | ({"critic"} if {"revise", "muse", "judge"} & self.done else set())
            w = min(self.width(), LEFT + COL * len(PERCH) + 2)
            scene = self.scene.rows(role, done, w, c)
            return ([self.fit([("─" * 200, "purple")])] + scene + [
                self.fit([("  ",), (name, "teal", "bold"), ("  " + what, "sky"), ("   ⏱ " + clock, "grey")]),
                self.fit([("  ideas ", "grey"), (str(self.ideas), "bold"),
                          ("   gated ", "grey"), (str(self.rejected), "bold"),
                          ("   ✗ killed ", "red"), (str(self.killed), "bold"),
                          ("   ✓ survived ", "green"), (str(self.survived), "bold"),
                          ("   canary ", "grey")] + [canary] + [("   AI calls ", "grey"), (calls, "bold")]),
                self.fit([("─" * 200, "purple")]),
            ])

    def _erase(self):
        if self.drawn and self.drawn_h:
            self.out.write("\x1b[%dF\x1b[J" % self.drawn_h)

    def _draw(self):
        lines = self.panel()
        for line in lines:
            self.out.write(line + "\n")
        self.out.flush()
        self.drawn, self.drawn_h = True, len(lines)

    def redraw(self):
        with self.lock:
            self._erase()
            self._draw()

    def say(self, line):
        """Print a story line above the panel."""
        with self.lock:
            self._erase()
            self.out.write(line + "\n")
            self._draw()

    # -- animation -----------------------------------------------------------

    def begin(self):
        self.out.write("\x1b[?25l")  # hide the cursor while the panel animates
        self.redraw()
        if self.animate:
            self.thread = threading.Thread(target=self._tick, daemon=True)
            self.thread.start()

    def _tick(self):
        while not self.stopping.wait(0.12):
            with self.lock:
                self.frame += 1
                self.scene.step()
            self.redraw()

    def end(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(1)
        with self.lock:
            self._erase()
            self.drawn = False
            self.out.write("\x1b[?25h")
            self.out.flush()

    # -- events from the run -------------------------------------------------

    def enter(self, stage, detail=""):
        with self.lock:
            if stage != self.stage or detail != self.detail:
                self.step_start = self.clock()
            if stage in ORDER:
                # anything earlier in the path is finished once a later step starts
                self.done.update(ORDER[:ORDER.index(stage)])
                self.done.discard(stage)
            self.stage = stage
            self.detail = detail

    def on_call(self, tag):
        stage = stage_for_tag(tag)
        detail = ""
        with self.lock:
            if tag and tag.startswith(("critic-", "revise-")):
                iid = tag.split("-", 1)[1].replace("-reformat", "")
                shown = "an idea" if iid.startswith("C") else iid  # the canary is blind; don't give it away
                if shown not in self.inflight:
                    self.inflight.append(shown)
                busy = list(self.inflight)
                if len(busy) > 1:
                    detail = "%d at once: %s" % (len(busy), ", ".join(busy))
                else:
                    detail = "the next idea" if iid.startswith("C") else \
                        iid + (" " + self.titles[iid] if iid in self.titles else "")
            elif tag and tag.startswith("scout-"):
                detail = tag[len("scout-"):]
                self.scene.from_scouts()
            if stage:
                self.enter(stage, detail[:60])
            self.calls += 1
            self.redraw()

    def _clear_inflight(self, iid):
        done_id = "an idea" if iid.startswith("C") else iid
        for x in (done_id, iid[:-1] if iid.endswith("r") else None):  # a rewrite frees its original too
            if x in self.inflight:
                self.inflight.remove(x)

    def on_log(self, msg):
        c = self.c
        stamp = c(datetime.now().strftime("%H:%M:%S"), "grey") + "  "
        m = re.match(r"^(\S+) (KILLED|SURVIVED)\s+(.*)$", msg)
        with self.lock:
            if msg.startswith("council run:"):
                self.header = msg[len("council run: "):]
                self.say(stamp + c(msg, "bold"))
            elif m:
                iid, verdict, title = m.groups()
                self.titles.setdefault(iid, title)
                self._clear_inflight(iid)
                canary = iid.startswith("C")
                self.scene.verdict(verdict == "KILLED", canary)
                if verdict == "KILLED":
                    self.killed += 0 if canary else 1
                    mark = c("✗", "red", "bold")
                else:
                    self.survived += 0 if canary else 1
                    mark = c("✓", "green", "bold")
                label = c("canary", "purple") if canary else c(iid, "teal")
                self.say(stamp + "%s %s %s" % (mark, label, title))
            elif msg.startswith("gathered"):
                self.enter("generate")
                self.say(stamp + c("✓ ", "green") + msg)
            elif msg.startswith("searching prior art for "):
                iid = msg.rsplit(" ", 1)[-1]
                self.enter("critic", "searching prior art for " + ("the next idea" if iid.startswith("C") else iid))
                self.say(stamp + c(msg if not iid.startswith("C") else "searching prior art for the next idea", "grey"))
            elif msg.startswith(("triage", "picking up", "reusing")):
                self.say(stamp + c(msg, "sky"))
            elif msg.startswith("source "):
                self.say(stamp + c(msg, "grey"))
            elif msg.startswith("generator pitched"):
                n = re.search(r"(\d+)", msg)
                self.ideas += int(n.group(1)) if n else 0
                self.scene.ideas_out(int(n.group(1)) if n else 0)
                self.say(stamp + c("✦ ", "amber") + msg)
            elif msg.startswith("gate:"):
                n = re.search(r"(\d+) rejected", msg)
                self.rejected += int(n.group(1)) if n else 0
                if self.stage != "muse":
                    self.scene.gated(int(n.group(1)) if n else 0)
                if self.stage in ("generate", "start", "gather"):
                    self.enter("gate")
                self.say(stamp + c("≡ ", "grey") + msg)
            elif msg.startswith("muse mashed"):
                n = re.search(r"into (\d+)", msg)
                self.ideas += int(n.group(1)) if n else 0
                self.scene.mashups(int(n.group(1)) if n else 0)
                self.say(stamp + c("~ ", "purple") + msg)
            elif msg.startswith("canary"):
                self.canary = "caught" if "KILLED" in msg else "missed"
                self.say(stamp + (c("🦉 the planted bad idea was caught: the Critic is awake", "green")
                                  if self.canary == "caught" else
                                  c("⚠ the planted bad idea survived: treat this run with care", "red", "bold")))
            elif msg.startswith("judge "):
                self.enter("judge")
                parts = msg.split(" ", 3)
                score = parts[2] if len(parts) > 2 else ""
                self.say(stamp + c("⚖ ", "amber") + c(score, "bold") + " " + (parts[3] if len(parts) > 3 else ""))
            elif msg.startswith("pitch written:"):
                self.done.update(ORDER)
                self.stage = "pitch"
                self.scene.pitched()
                self.say(stamp + c("✎ ", "green") + msg)
            elif "failed" in msg or "discarded" in msg or "abandoned" in msg or "revision gated" in msg:
                gone = (re.match(r"^discarded an invalid answer from (?:revise|critic) on (\S+?):", msg)
                        or re.match(r"^(?:revise|critic) failed on (\S+?):", msg)
                        or re.match(r"^(\S+?) (?:abandoned|revision gated)", msg))
                if gone:
                    self._clear_inflight(gone.group(1))
                self.say(stamp + c(msg, "yellow"))
            else:
                self.say(stamp + msg)
            self.redraw()

    def finale(self, pitch_path, title=None):
        c = self.c
        with self.lock:
            secs = int(self.clock() - self.start)
            took = "%d min %d s" % (secs // 60, secs % 60)
            bar = c("━" * min(self.width(), 72), "green" if pitch_path else "yellow")
            lines = ["", bar]
            if pitch_path:
                lines += ["  " + c("(^,^)", "amber", "bold") + "  " + c("Hoo hoo! This week's pitch is ready.", "green", "bold")]
                if title:
                    lines += ["         " + c(title, "bold")]
                try:
                    rel = Path(pitch_path).relative_to(Path.home())
                    shown = "~" if str(rel) == "." else "~/" + str(rel)
                except ValueError:
                    shown = str(pitch_path)
                lines += ["         " + c(shown, "teal")]
            else:
                lines += ["  " + c("(-,-)", "amber", "bold") + "  " +
                          c("No idea cleared the bar this time. Every idea is still kept in your ledger.", "yellow")]
            real, reused = self.counter() if self.counter else (self.calls, 0)
            lines += ["         " + c("%d ideas, %d killed, %d survived, %d AI calls%s, %s" % (
                self.ideas, self.killed, self.survived, real, " (+%d reused)" % reused if reused else "", took),
                "grey"), bar, ""]
            for line in lines:
                self.out.write(line + "\n")
            self.out.flush()


def attach(run, display, delay=0.0):
    """Route a Run's log lines and AI calls through the display. Changes nothing else."""
    orig_log = run.log

    def log(msg):
        line = "%s  %s" % (datetime.now().strftime("%H:%M:%S"), msg)
        if hasattr(run, "record"):
            run.record(line)  # the report and the live log file still get the plain line
        else:
            run.log_lines.append(line)
        display.on_log(msg)

    run.log = log
    llm = run.llm
    prog = getattr(run, "progress", None)
    display.counter = lambda: (getattr(llm, "calls", 0), prog.hits if prog else 0)
    local = threading.local()

    def wrap(fn):
        def call(*args, **kw):
            local.depth = getattr(local, "depth", 0) + 1
            try:
                if local.depth == 1:  # json() calls text() inside; count it once
                    display.on_call(kw.get("tag", "call"))
                    if delay:
                        time.sleep(delay)
                return fn(*args, **kw)
            finally:
                local.depth -= 1
        return call

    for name in ("text", "json"):
        if hasattr(llm, name):
            setattr(llm, name, wrap(getattr(llm, name)))
    return orig_log


def run_with_display(run, out=None, delay=0.0):
    """Run it with the live panel; returns what run.go() returns."""
    d = Display(out=out)
    attach(run, d, delay=delay)
    d.enter("gather")
    d.begin()
    pitch, title = None, None
    try:
        pitch = run.go()
        if pitch and d.animate:
            time.sleep(2)  # let the gold star reach the Pitch writer
    finally:
        d.end()
    if pitch:
        m = re.search(r"pitch written: (.*)$", "\n".join(run.log_lines), re.M)
        title = m.group(1) if m else None
    d.finale(pitch, title)
    return pitch
