"""Following a run's live log. Offline: no AI calls, no network."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import config, logs
from engine.fake import FakeLLM
from engine.llm import LLM
from engine.pipeline import Run

ROOT = Path(__file__).resolve().parent.parent


class LogsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="council-logs-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.paths = config.Paths(self.tmp / "c")
        self.paths.base.mkdir()
        shutil.copy(ROOT / "examples" / "maria-woodworker" / "profile.md", self.paths.profile)
        self.paths.council.write_text(json.dumps({"pack": "woodworking", "llm": {"backend": "agy", "box": True}}))

    def test_a_run_writes_its_live_log_as_it_goes(self):
        cfg = config.load(self.paths)
        run = Run(paths=self.paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True)
        with mock.patch("builtins.print"):
            run.go()
        text = (run.dir / "run.log").read_text()
        self.assertIn("generator pitched", text)
        self.assertIn("pitch written", text)

    def test_ai_calls_are_noted_when_they_start_and_finish(self):
        run_dir = self.tmp / "run"
        llm = LLM({"llm": {"backend": "agy", "box": True}}, log_dir=run_dir / "llm", sandbox=self.tmp / "sb")
        run_dir.mkdir()
        llm.note("AI ▸ critic-I01: asking gemini-4-carbon-high (agy)")
        self.assertIn("critic-I01", (run_dir / "run.log").read_text())

    def test_follower_only_returns_whole_new_lines(self):
        f = self.tmp / "x.log"
        f.write_text("one\ntw")
        fol = logs.Follower(f)
        self.assertEqual(fol.new_lines(), ["one"])
        with open(f, "a") as h:
            h.write("o\nthree\n")
        self.assertEqual(fol.new_lines(), ["two", "three"])
        self.assertEqual(fol.new_lines(), [])

    def test_follow_shows_the_log_and_ai_exchanges(self):
        run = self.paths.runs / "2026-11-19-0600"
        (run / "llm").mkdir(parents=True)
        (run / "run.log").write_text("06:00:01  council run: pack woodworking\n06:00:02  I01 KILLED   A box\n")
        (run / "llm" / "001-critic-I01.md").write_text(
            "# critic-I01 (31s, agy gemini-4-carbon-high)\n\n## Prompt\n\nlong prompt\n\n## Response\n\n{\"verdict\": \"kill\"}\n")
        out = []
        self.assertEqual(logs.follow(self.paths, ai=True, out=out.append, once=True), 0)
        text = "\n".join(out)
        self.assertIn("I01 KILLED", text)
        self.assertIn("critic-I01 (31s", text)
        self.assertIn('{"verdict": "kill"}', text)

    def test_follow_with_no_runs_yet(self):
        out = []
        self.assertEqual(logs.follow(self.paths, out=out.append, once=True), 1)
        self.assertIn("No runs yet", out[0])

    def test_follower_handles_crlf_and_invalid_utf8_without_offset_drift(self):
        f = self.tmp / "bin.log"
        f.write_bytes(b"line1\r\nbad \xff\xfe bytes\r\nhalf")
        fol = logs.Follower(f)
        first = fol.new_lines()
        self.assertEqual(len(first), 2)
        self.assertEqual(first[0], "line1")
        self.assertTrue(first[1].startswith("bad ") and first[1].endswith(" bytes"))
        with open(f, "ab") as h:
            h.write(b"-done\r\nline4\n")
        self.assertEqual(fol.new_lines(), ["half-done", "line4"])
        self.assertEqual(fol.new_lines(), [])

    def test_follow_catches_keyboard_interrupt_while_waiting_for_first_run(self):
        out = []
        with mock.patch("time.sleep", side_effect=KeyboardInterrupt):
            rc = logs.follow(self.paths, out=out.append, once=False)
        self.assertEqual(rc, 0)
        self.assertTrue(any("Stopped following" in line for line in out))


if __name__ == "__main__":
    unittest.main()
