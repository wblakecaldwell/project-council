"""The live run display. Offline: fake AI, no network, a tiny screen stand-in."""
import argparse
import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import __main__ as cli
from engine import config, live
from engine.fake import FakeLLM
from engine.pipeline import Run

ROOT = Path(__file__).resolve().parent.parent


def plain(s):
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", s)


class Screen:
    """Just enough of a terminal: text, newlines, and the 'go up N lines and clear' the panel uses."""

    def __init__(self):
        self.lines = [""]

    def write(self, s):
        for tok in re.split(r"(\x1b\[\d+F\x1b\[J|\x1b\[\?25[lh]|\n)", s):
            if not tok or tok.startswith("\x1b[?25"):
                continue
            m = re.match(r"\x1b\[(\d+)F\x1b\[J", tok)
            if m:
                self.lines = self.lines[:max(0, len(self.lines) - 1 - int(m.group(1)))] + [""]
            elif tok == "\n":
                self.lines.append("")
            else:
                self.lines[-1] += tok

    def flush(self):
        pass

    def text(self):
        return plain("\n".join(self.lines))


def council():
    d = Path(tempfile.mkdtemp(prefix="council-live-"))
    shutil.copy(ROOT / "examples" / "maria-woodworker" / "profile.md", d / "profile.md")
    (d / "council.json").write_text(json.dumps({"pack": "woodworking", "llm": {"backend": "agy", "box": True}}))
    return config.Paths(d)


class DisplayTest(unittest.TestCase):
    def display(self):
        scr = Screen()
        return live.Display(out=scr, color=True, animate=False), scr

    def test_panel_shows_the_step_the_owl_and_the_score(self):
        d, scr = self.display()
        d.enter("gather")
        d.begin()
        d.on_log("council run: pack woodworking, agy backend (in a locked box)")
        d.on_log("gathered 12 items (3 far field), 0 characters of notes")
        d.on_log("generator pitched 10 valid ideas")
        d.on_log("gate: 7 kept, 3 rejected")
        d.on_call("critic-I02")
        d.on_log("I02 KILLED   A box with hidden drawers")
        d.on_log("I05 SURVIVED A shaker step stool")
        d.end()
        out = scr.text()
        self.assertIn("✗ I02 A box with hidden drawers", out)
        self.assertIn("✓ I05 A shaker step stool", out)
        self.assertEqual((d.ideas, d.rejected, d.killed, d.survived), (10, 3, 1, 1))
        self.assertEqual(d.stage, "critic")
        self.assertTrue({"gather", "generate", "gate"} <= d.done)
        panel = "\n".join(plain(l) for l in d.panel())
        self.assertIn("(ò,ó)", panel)      # the Critic is awake
        self.assertIn("Scouts ✓", panel)
        self.assertIn("Generator ✓", panel)
        self.assertIn("(-,-)", panel)      # the Judge is still asleep
        self.assertIn("killed 1", panel)

    def test_several_ideas_in_flight_at_once(self):
        d, _ = self.display()
        d.on_call("critic-I02")
        d.on_call("critic-C01")
        d.on_call("critic-I05")
        self.assertEqual(d.detail, "3 at once: I02, an idea, I05")
        d.on_log("I02 KILLED   A box")
        d.on_log("C01 KILLED   A planted idea")
        self.assertEqual(d.inflight, ["I05"])
        d.on_call("revise-I07")
        d.on_log("I07 abandoned on revision: too big")
        self.assertEqual(d.inflight, ["I05"])

    def test_the_panel_is_erased_when_the_run_ends(self):
        d, scr = self.display()
        d.begin()
        d.on_log("gathered 4 items (0 far field), 0 characters of notes")
        d.end()
        self.assertNotIn("Gather", scr.text())  # only the story is left behind
        self.assertIn("gathered 4 items", scr.text())

    def test_the_canary_is_not_given_away_while_the_critic_works(self):
        d, _ = self.display()
        d.titles["C01"] = "A planted bad idea"
        d.on_call("critic-C01")
        self.assertEqual(d.detail, "the next idea")
        d.on_log("C01 KILLED   A planted bad idea")
        self.assertEqual(d.killed, 0)  # the canary isn't one of your ideas
        d.on_log("canary (A planted bad idea): KILLED (good)")
        self.assertEqual(d.canary, "caught")

    def test_panel_never_wider_than_the_terminal(self):
        d, _ = self.display()
        d.header = "x" * 500
        d.detail = "y" * 500
        with mock.patch("shutil.get_terminal_size", return_value=mock.Mock(columns=60)):
            for line in d.panel():
                self.assertLessEqual(len(plain(line)), 59)

    def test_ideas_fly_and_fall(self):
        sc = live.Scene()
        sc.ideas_out(3)
        sc.gated(1)
        for _ in range(40):
            sc.step()
        self.assertEqual(sc.queue["critic"], 2)  # one bounced off the gate
        sc.verdict(killed=True)
        sc.verdict(killed=False)
        self.assertEqual(len(sc.falling), 1)
        for _ in range(40):
            sc.step()
        self.assertEqual((sc.queue["critic"], sc.queue["judge"]), (0, 1))
        self.assertEqual(sc.falling, [])
        rows = sc.rows("judge", {"gather", "generate", "critic"}, 90, live.Style(False))
        self.assertEqual(len(rows), live.ROWS)
        self.assertTrue(all(len(r) <= 90 for r in rows))

    def test_every_role_has_an_owl(self):
        for stage, _ in live.STAGES:
            self.assertIn(stage, live.OWLS)
        self.assertEqual(live.stage_for_tag("critic-I03"), "critic")
        self.assertEqual(live.stage_for_tag("critic-I03-reformat"), "critic")
        self.assertEqual(live.stage_for_tag("scout-rdhandto"), "gather")
        self.assertEqual(live.stage_for_tag("websearch"), "critic")
        self.assertIsNone(live.stage_for_tag("ping"))

    def test_discarded_and_gated_revisions_leave_inflight(self):
        d, _ = self.display()
        d.on_call("revise-I07")
        d.on_call("revise-I08")
        d.on_call("revise-I09")
        self.assertEqual(d.inflight, ["I07", "I08", "I09"])
        d.on_log("discarded an invalid answer from revise on I07: revision is missing title")
        d.on_log("I08 revision gated: revision failed checks: too big")
        d.on_log("revise failed on I09: no JSON found")
        self.assertEqual(d.inflight, [])

    def test_finale_home_prefix_does_not_mangle_sibling_home(self):
        d, scr = self.display()
        with mock.patch.object(Path, "home", return_value=Path("/Users/bob")):
            d.finale(Path("/Users/bob/council/pitches/2026.md"), "Good pitch")
            d.finale(Path("/Users/bobby/council/pitches/2026.md"), "Sibling pitch")
        out = scr.text()
        self.assertIn("~/council/pitches/2026.md", out)
        self.assertIn("/Users/bobby/council/pitches/2026.md", out)
        self.assertNotIn("~by/", out)

    def test_concurrent_updates_and_panel_are_thread_safe(self):
        import threading
        d, _ = self.display()
        d.begin()
        errors = []

        def worker(i):
            try:
                iid = "I%02d" % i
                d.on_call("critic-" + iid)
                d.on_log("%s KILLED   Idea %d" % (iid, i))
                d.panel()
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 21)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        d.end()
        self.assertEqual(errors, [])
        self.assertEqual(d.killed, 20)
        self.assertEqual(d.inflight, [])


class RunTest(unittest.TestCase):
    def test_a_watched_run_ends_the_same_as_a_plain_one(self):
        results = []
        for watched in (False, True):
            paths = council()
            self.addCleanup(shutil.rmtree, paths.base, True)
            cfg = config.load(paths)
            run = Run(paths=paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True)
            scr = Screen()
            if watched:
                real = live.Display
                with mock.patch.object(live, "Display", lambda out=None: real(out=scr, animate=False)):
                    pitch = live.run_with_display(run)
            else:
                with mock.patch("sys.stdout", new=io.StringIO()):
                    pitch = run.go()
            ideas = json.loads((run.dir / "ideas.json").read_text())
            report = (run.dir / "report.md").read_text()
            results.append((pitch is not None, sorted((i["id"], i["status"]) for i in ideas), report, scr.text()))
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual(len(results[0][1]), len(results[1][1]))
        self.assertIn("generator pitched", results[1][2])  # the report still has the plain log
        self.assertIn("This week's pitch is ready", results[1][3])
        self.assertIn("AI calls", results[1][3])

    def test_plain_log_when_not_a_terminal_or_asked(self):
        run = mock.Mock()
        run.go.return_value = "p.md"
        with mock.patch.object(live, "wanted", return_value=False), \
                mock.patch.object(live, "run_with_display") as rwd:
            self.assertEqual(cli.go(run, argparse.Namespace(plain=False)), "p.md")
            rwd.assert_not_called()
        with mock.patch.object(live, "wanted", return_value=True), \
                mock.patch.object(live, "run_with_display", return_value="q.md") as rwd:
            self.assertEqual(cli.go(run, argparse.Namespace(plain=True)), "p.md")
            rwd.assert_not_called()
            self.assertEqual(cli.go(run, argparse.Namespace(plain=False)), "q.md")


if __name__ == "__main__":
    unittest.main()
