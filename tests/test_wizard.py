"""The setup wizard, driven by scripted answers. No AI calls, no network, nothing installed."""
import argparse
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import __main__ as cli
from engine import config, rules, wizard

AGY_OUT = ("Fetching available models...\n"
           "gemini-4-neon-high\tGemini 4 Neon (High)\n"
           "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n"
           "gemini-4-carbon-high\tGemini 4 Carbon (High)\n"
           "gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
           "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
           "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n")
MODELS = wizard.parse_agy_models(AGY_OUT)


class Script:
    """Answers questions in order. Each step is (part of the question, answer); any question
    that doesn't match the next step gets Return (keep the default)."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.asked = []
        self.said = []

    def ask(self, prompt):
        self.asked.append(prompt)
        if len(self.asked) > 600:
            raise EOFError("too many questions; the wizard is probably looping")
        if self.steps and self.steps[0][0] in prompt:
            return self.steps.pop(0)[1]
        return ""

    def say(self, text=""):
        self.said.append(str(text))

    @property
    def output(self):
        return "\n".join(self.said)


class WizardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="council-wizard-"))
        self.paths = config.Paths(self.tmp / "council")
        self.box = self.tmp / "agy-box"
        env = mock.patch.dict(os.environ, {"AGY_BOX_STATE": str(self.box),
                                           "CLAUDE_BOX_STATE": str(self.tmp / "claude-box")})
        env.start()
        self.addCleanup(env.stop)
        nobox = mock.patch.object(wizard, "container_bin", return_value=None)  # never touch the real tool
        nobox.start()
        self.addCleanup(nobox.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def go(self, steps, everything=False, models=MODELS, profile="hand"):
        if profile:
            steps = list(steps) + [("fill it in", profile)]
        s = Script(steps)
        w = wizard.Wizard(self.paths, wizard.Prompter(s.ask, s.say), everything=everything,
                          model_lister=lambda bins: list(models))
        rc = w.run()
        return rc, s

    def saved(self):
        return json.loads(self.paths.council.read_text())

    # -- the AI ---------------------------------------------------------------

    def test_pressing_return_everywhere_picks_boxed_agy_and_default_models(self):
        rc, s = self.go([])
        self.assertEqual(rc, 0, s.output)
        llm = self.saved()["llm"]
        self.assertEqual(llm, {"backend": "agy", "box": True, "model_deep": "gemini-4-carbon-high",
                               "model_fast": "gemini-4-hydrogen-medium"})
        from engine.llm import LLM
        self.assertEqual(LLM(config.load(self.paths), sandbox=self.tmp / "sb").bin,
                         str(config.ROOT / "sandbox" / "agy" / "agy-boxed"))  # the engine really boxes it
        self.assertEqual(self.saved()["settings"], {})
        self.assertIn("sign the box in once", s.output)  # no sign-in saved in the test's box folder

    def test_only_boxed_choices_are_offered(self):
        rc, s = self.go([("AI [", "3"), ("AI [", "gemini"), ("AI [", "2")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["llm"]["backend"], "claude")
        self.assertEqual(self.saved()["llm"]["box"], True)
        self.assertNotIn("Gemini CLI", s.output)
        self.assertNotIn("unboxed", s.output.split("Boxed is my pick")[1].split("Please type")[0])
        self.assertEqual(s.output.count("Please type a number from 1 to 2"), 2)

    def test_boxed_claude_missing_is_refused_until_it_lands(self):
        with mock.patch.dict(wizard.BOXED, {"claude": self.tmp / "nope" / "claude-boxed"}):
            rc, s = self.go([("AI [", "2"), ("AI [", "1")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["llm"]["backend"], "agy")
        self.assertIn("isn't in this copy of the project yet", s.output)

    def test_boxed_claude_when_present(self):
        fake = self.tmp / "claude-boxed"
        fake.write_text("#!/bin/sh\n")
        with mock.patch.dict(wizard.BOXED, {"claude": fake}):
            rc, s = self.go([("AI [", "2")])
        self.assertEqual(rc, 0, s.output)
        llm = self.saved()["llm"]
        self.assertEqual((llm["backend"], llm["box"]), ("claude", True))
        self.assertEqual(wizard.Wizard.current_ai(llm), "claude-boxed")

    def test_box_ready_once_signed_in(self):
        (self.box / "signin").mkdir(parents=True)
        (self.box / "signin" / "antigravity-oauth-token").write_text("x")
        built = mock.Mock(return_value=mock.Mock(stdout="NAME  TAG\ncouncil-agy  latest\n"))
        with mock.patch.object(wizard, "container_bin", return_value="/usr/local/bin/container"):
            self.assertEqual(wizard.box_ready("agy", run=built), (True, []))
            ready, todo = wizard.box_ready("claude", run=built)
        self.assertFalse(ready)
        self.assertTrue(any("container build --target box -t council-claude -f sandbox/claude/Containerfile sandbox" in t
                            for t in todo), todo)
        empty = mock.Mock(return_value=mock.Mock(stdout="NAME  TAG\n"))
        with mock.patch.object(wizard, "container_bin", return_value="/usr/local/bin/container"):
            ready_agy, todo_agy = wizard.box_ready("agy", run=empty)
        self.assertFalse(ready_agy)
        self.assertTrue(any("container build --target box -t council-agy -f sandbox/agy/Containerfile sandbox" in t
                            for t in todo_agy), todo_agy)

    def test_model_list_falls_back_and_accepts_any_name(self):
        rc, s = self.go([("Deep model", "__other__"), ("Model name", "my-own-model"), ("Fast model", "")],
                        models=[])
        self.assertEqual(rc, 0, s.output)
        llm = self.saved()["llm"]
        self.assertEqual(llm["model_deep"], "my-own-model")
        self.assertEqual(llm["model_fast"], "gemini-4-hydrogen-medium")  # from the built-in list
        self.assertIn("Couldn't reach `agy models`", s.output)

    def test_parse_and_recommend_models(self):
        self.assertEqual(MODELS[0], ("gemini-4-neon-high", "Gemini 4 Neon (High)"))
        self.assertEqual(len(MODELS), 6)  # the "Fetching..." line is skipped
        self.assertEqual(wizard.recommend_model(MODELS, [["carbon", "high"], ["carbon"]]), "gemini-4-carbon-high")
        self.assertEqual(wizard.recommend_model([("gemini-4-hydrogen-low", "")], [["hydrogen", "medium"], ["hydrogen"]]),
                         "gemini-4-hydrogen-low")
        self.assertEqual(wizard.recommend_model([], [["carbon"]]), "")

    def test_agy_models_survives_a_missing_or_broken_command(self):
        def boom(*a, **k):
            raise OSError("no such file")
        self.assertEqual(wizard.agy_models(["/nope/agy"], run=boom), [])
        ok = mock.Mock(return_value=mock.Mock(stdout=AGY_OUT))
        self.assertEqual(wizard.agy_models([None, "/x/agy"], run=ok), MODELS)

    # -- settings -------------------------------------------------------------

    def test_only_changed_settings_are_written_and_the_engine_reads_them(self):
        rc, s = self.go([("Pack [", "woodworking"), ("Ideas per run [", "5"), ("How harsh", "0.4"),
                         ("Most days", ""), ("Most it may cost", "20")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["settings"],
                         {"ideas_per_run": 5, "kill_rate": 0.4, "first_step": {"max_cost": 20}})
        cfg = config.load(self.paths)
        self.assertEqual(cfg["ideas_per_run"], 5)
        self.assertEqual(cfg["first_step"]["max_cost"], 20)
        self.assertIn("shop session", cfg["first_step"]["unit"])  # the pack's wording still applies

    def test_bad_numbers_are_asked_again(self):
        rc, s = self.go([("Ideas per run [", "lots"), ("Ideas per run [", "999"), ("Ideas per run [", "9")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["settings"]["ideas_per_run"], 9)
        self.assertIn("whole number", s.output)
        self.assertIn("from 1 to 40", s.output)

    def test_every_setting_mode_runs_clean_for_every_pack(self):
        for pack in config.list_packs():
            with self.subTest(pack=pack):
                if self.paths.council.exists():
                    self.paths.council.unlink()
                rc, s = self.go([("Pack [", pack)], everything=True)
                self.assertEqual(rc, 0, s.output)
                self.assertEqual(self.saved()["settings"], {}, s.output)
                self.assertIn("How survivors are scored", s.output)

    def test_judge_weights_can_be_rescaled(self):
        steps = [("Pack [", "woodworking")] + [("interest_fit", "0.6")]
        rc, s = self.go(steps + [("Scale them", "y")], everything=True)
        self.assertEqual(rc, 0, s.output)
        w = config.load(self.paths)["judge_weights"]
        self.assertAlmostEqual(sum(w.values()), 1, places=2)
        self.assertGreater(w["interest_fit"], 0.4)

    def test_existing_council_is_kept_and_backed_up(self):
        self.paths.base.mkdir(parents=True)
        old = {"pack": "research-ml",
               "llm": {"backend": "agy", "bin": str(wizard.BOXED["agy"]), "model_deep": "my-model",
                       "model_fast": "gemini-4-hydrogen-high", "timeout_sec": 900},
               "settings": {"ideas_per_run": 7, "something_new": True},
               "schedule": {"every": "daily", "time": "21:30"}}
        self.paths.council.write_text(json.dumps(old))
        rc, s = self.go([])
        self.assertEqual(rc, 0, s.output)
        new = self.saved()
        self.assertEqual(new["pack"], "research-ml")
        self.assertEqual(new["llm"], {"backend": "agy", "box": True, "model_deep": "my-model",
                                      "model_fast": "gemini-4-hydrogen-high", "timeout_sec": 900})
        self.assertEqual(new["settings"], {"ideas_per_run": 7, "something_new": True})
        self.assertEqual(new["schedule"], {"every": "daily", "time": "21:30"})
        self.assertEqual(json.loads((self.paths.base / "council.json.bak").read_text()), old)

    def test_switching_ai_drops_the_old_tools_model_names(self):
        self.paths.base.mkdir(parents=True)
        self.paths.council.write_text(json.dumps({"pack": "woodworking", "llm": {
            "backend": "agy", "bin": str(wizard.BOXED["agy"]), "model_deep": "gemini-4-carbon-high",
            "model_fast": "gemini-4-hydrogen-medium"}}))
        rc, s = self.go([("AI [", "2")])
        self.assertEqual(rc, 0, s.output)
        llm = self.saved()["llm"]
        self.assertEqual((llm["backend"], llm["box"], llm["model_deep"], llm["model_fast"]),
                         ("claude", True, "opus", "sonnet"))

    def test_how_the_engine_reads_an_llm_block(self):
        cur = wizard.Wizard.current_ai
        self.assertEqual(cur({"backend": "claude"}), "claude-boxed")  # boxed unless told otherwise
        self.assertEqual(cur({"backend": "claude", "box": False}), "claude")
        self.assertEqual(cur({"backend": "agy", "bin": "/x/agy-boxed"}), "agy-boxed")
        self.assertEqual(cur({"backend": "agy", "bin": "/opt/agy"}), "agy")
        self.assertEqual(cur({"backend": "gemini"}), "gemini")

    def test_existing_unboxed_council_is_not_defaulted_to_unboxed(self):
        self.paths.base.mkdir(parents=True)
        self.paths.council.write_text(json.dumps({"pack": "woodworking", "llm": {"backend": "claude", "box": False}}))
        rc, s = self.go([])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["llm"]["box"], True)
        self.assertEqual(self.saved()["llm"]["backend"], "agy")
        self.assertIn("currently uses claude without a box", s.output)

    def test_old_gemini_council_moves_to_a_boxed_ai(self):
        self.paths.base.mkdir(parents=True)
        self.paths.council.write_text(json.dumps({"pack": "woodworking", "llm": {
            "backend": "gemini", "model_deep": "gemini-2.5-pro"}}))
        rc, s = self.go([])
        self.assertEqual(rc, 0, s.output)
        llm = self.saved()["llm"]
        self.assertEqual((llm["backend"], llm["box"], llm["model_deep"]), ("agy", True, "gemini-4-carbon-high"))

    # -- sources --------------------------------------------------------------

    def test_add_and_remove_sources(self):
        rc, s = self.go([
            ("Pack [", "woodworking"),
            ("What next", "rss"), ("Feed address", "https://example.com/feed.xml"), ("A name", "Example Blog"),
            ("far-off field", "n"),
            ("What next", "youtube"), ("Channel", "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"),
            ("A name", "Shop Channel"), ("far-off field", "n"),
            ("What next", "reddit"), ("Subreddits", "r/Luthier, spooncarving"), ("look for", ""),
            ("far-off field", "n"),
            ("What next", "arxiv"), ("Categories", "physics.pop-ph, nonsense!!"), ("far-off field", "y"),
            ("What next", "remove"), ("Remove which", "1"),
            ("What next", "done"),
        ])
        self.assertEqual(rc, 0, s.output)
        cfg = config.load(self.paths)
        names = [x["name"] for x in cfg["sources"]]
        self.assertNotIn("Lost Art Press", names)  # removed (it was number 1)
        self.assertNotIn("1.", s.output.split("Your interest:")[1].split("Far field:")[0])  # bullets, not numbers
        self.assertIn("Example Blog", names)
        yt = next(x for x in cfg["sources"] if x["type"] == "youtube")
        self.assertEqual(yt["channel_id"], "UCabcdefghijklmnopqrstuv")
        rd = next(x for x in cfg["sources"] if x["name"].startswith("Reddit: r/Luthier"))
        self.assertEqual((rd["type"], rd["subreddits"]), ("reddit", ["Luthier", "spooncarving"]))
        self.assertEqual(cfg["far_sources"][-1]["categories"], ["physics.pop-ph"])
        from sources import FETCHERS
        for spec in cfg["sources"] + cfg["far_sources"]:
            self.assertIn(spec["type"], FETCHERS)

    def test_remove_can_be_cancelled(self):
        rc, s = self.go([("What next", "remove"), ("Remove which", ""), ("What next", "done")])
        self.assertEqual(rc, 0, s.output)
        self.assertNotIn("sources", self.saved()["settings"])

    def test_bad_sources_are_not_added(self):
        rc, s = self.go([("What next", "rss"), ("Feed address", "not a url"),
                         ("What next", "youtube"), ("Channel", "@somebody"), ("What next", "done")])
        self.assertEqual(rc, 0, s.output)
        self.assertNotIn("sources", self.saved()["settings"])
        self.assertIn("doesn't look like a web address", s.output)
        self.assertIn("couldn't find a channel ID", s.output)

    # -- schedule -------------------------------------------------------------

    def test_schedule_is_saved_and_used_by_schedule_install(self):
        rc, s = self.go([("How often", "weekly"), ("Day", "wed"), ("Time", "7:5"), ("Time", "07:05")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["schedule"], {"every": "weekly", "day": "wed", "time": "07:05"})
        a = argparse.Namespace(every=None, day=None, time=None)
        self.assertEqual(cli.schedule_choice(self.paths, a), {"every": "weekly", "day": "wed", "time": "07:05"})
        a = argparse.Namespace(every="daily", day=None, time="22:00")
        self.assertEqual(cli.schedule_choice(self.paths, a)["every"], "daily")
        self.assertEqual(cli.schedule_choice(self.paths, a)["time"], "22:00")

    def test_schedule_twice_a_day(self):
        rc, s = self.go([("How often", "daily"), ("Time", "19:00,7:00")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["schedule"], {"every": "daily", "time": "07:00,19:00"})

    def test_schedule_off(self):
        rc, s = self.go([("How often", "3")])
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.saved()["schedule"], {"every": "off"})
        self.assertNotIn("schedule install", s.output.split("== Done ==")[1])

    def test_schedule_defaults_without_a_council(self):
        a = argparse.Namespace(every=None, day=None, time=None)
        self.assertEqual(cli.schedule_choice(self.paths, a), {"every": "weekly", "day": "sun", "time": "06:00"})

    # -- folder, quitting, profile -------------------------------------------

    def test_quitting_saves_nothing(self):
        rc, s = self.go([("Pack [", "quit")], profile=None)
        self.assertEqual(rc, 1)
        self.assertFalse(self.paths.council.exists())
        self.assertIn("Nothing was saved", s.output)

    def test_saying_no_at_review_saves_nothing(self):
        rc, s = self.go([("Save this?", "n")], profile=None)
        self.assertEqual(rc, 1)
        self.assertFalse(self.paths.base.exists())

    def test_other_folder_explains_how_to_point_at_it(self):
        other = self.tmp / "elsewhere"
        rc, s = self.go([("Folder", str(other))])
        self.assertEqual(rc, 0, s.output)
        self.assertTrue((other / "council.json").exists())
        self.assertTrue((other / "notes" / "README.md").exists())
        self.assertTrue((other / "profile.md").exists())
        self.assertIn("PROJECT_COUNCIL_DIR", s.output)
        self.assertIn('--dir "%s" check --ping' % other.resolve(), s.output)

    def test_profile_interview_writes_a_usable_profile(self):
        rc, s = self.go([
            ("Pack [", "woodworking"),
            ("fill it in", "here"),
            ("goal", "get better at hand-tool joinery"),
            ("> ", "hand-cut dovetails that show"), ("> ", "small boxes as gifts"), ("> ", ""),
            ("skill level", "advanced beginner"),
            ("> ", "a walnut keepsake box"), ("> ", "a cherry side table"), ("> ", ""),   # proud of
            ("> ", "power carving"), ("> ", ""),                                       # didn't enjoy
            ("> ", "hand saws and chisels"), ("> ", "a small bandsaw"), ("> ", ""),    # tools
            ("Time per week", "6 hours"),
            ("Budget", "$60"),
            ("> ", "treadmill"), ("> ", "anything with a table saw"), ("> ", ""),
            ("How wild", "4"),
            ("What tools do you own", "mostly hand tools"),
        ], profile=None)
        self.assertEqual(rc, 0, s.output)
        prof = self.paths.profile.read_text()
        self.assertFalse(wizard.profile_is_blank(prof), prof)
        self.assertEqual(rules.never_pitch(prof), ["treadmill", "anything with a table saw"])
        self.assertIn("- hand-cut dovetails that show", prof)
        self.assertIn("## How wild\n4", prof)
        self.assertIn("mostly hand tools", prof)
        self.assertIn("- Past projects I'm proud of:\n  - a walnut keepsake box\n  - a cherry side table", prof)
        self.assertIn("- Tools, gear, software, hardware:\n  - hand saws and chisels\n  - a small bandsaw", prof)

    def test_filled_profile_is_kept_by_default(self):
        self.paths.base.mkdir(parents=True)
        mine = (config.ROOT / "examples" / "maria-woodworker" / "profile.md").read_text()
        self.paths.profile.write_text(mine)
        rc, s = self.go([], profile=None)
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(self.paths.profile.read_text(), mine)

    def test_init_still_works(self):
        rc = cli.main(["--dir", str(self.paths.base), "init", "--pack", "woodworking"])
        self.assertEqual(rc, 0)
        self.assertTrue(self.paths.profile.exists())
        self.assertTrue((self.paths.notes / "README.md").exists())
        self.assertEqual(config.load(self.paths)["pack"], "woodworking")

    def test_deleting_kind_in_setup_all_persists_through_config_load(self):
        rc, s = self.go([
            ("Pack [", "woodworking"),
            ("Change these?", "y"),
            ("Keep 'build'?", "y"),
            ("Keep 'technique'?", "y"),
            ("Keep 'mashup'?", "n"),
            ("Add a kind?", "n"),
        ], everything=True)
        self.assertEqual(rc, 0, s.output)
        self.assertEqual(sorted(self.saved()["settings"]["kinds"]), ["build", "technique"])
        cfg = config.load(self.paths)
        self.assertEqual(sorted(cfg["kinds"]), ["build", "technique"])
        self.assertNotIn("project", cfg["kinds"])

    def test_enabling_novelty_check_offers_novelty_weight(self):
        rc, s = self.go([
            ("Pack [", "woodworking"),
            ("Checks", "fit, feasibility, novelty"),
            ("novelty (how new", "0.2"),
            ("Scale them", "y"),
        ], everything=True)
        self.assertEqual(rc, 0, s.output)
        w = config.load(self.paths)["judge_weights"]
        self.assertIn("novelty", w)
        self.assertGreater(w["novelty"], 0)

    def test_wizard_adds_hf_papers_and_disclosures_are_accurate(self):
        rc, s = self.go([
            ("Pack [", "woodworking"),
            ("What next", "hf_papers"), ("upvotes", "10"), ("far-off field", "n"),
            ("What next", "reddit"), ("Subreddits", "woodworking"), ("look for", ""), ("far-off field", "n"),
            ("What next", "done"),
        ], everything=True)
        self.assertEqual(rc, 0, s.output)
        cfg = config.load(self.paths)
        hf = next(x for x in cfg["sources"] if x["type"] == "hf_papers")
        self.assertEqual(hf["min_upvotes"], 10)
        from sources import FETCHERS
        self.assertIn(hf["type"], FETCHERS)
        # Accurate disclosures (ADR 0001, 4-gram filter limit, web scouts / "web", Reddit fallback & API)
        self.assertIn("live web search on", s.output)
        self.assertIn("4-word overlaps", s.output)
        self.assertIn("two fast-model calls per subreddit", s.output)
        self.assertIn("Reddit's API", s.output)
        self.assertIn("engine/defaults.json", s.output)
        self.assertNotIn("never leaves your machine except", s.output)
        notes_readme = (self.paths.notes / "README.md").read_text()
        self.assertIn("4-word overlaps", notes_readme)
        self.assertNotIn("never leave your machine except", notes_readme)


class LooksTest(unittest.TestCase):
    """Colors and Hoot the owl: on in a real terminal, off everywhere else."""

    def strip(self, text):
        import re
        return re.sub(r"\x1b\[[0-9;]*m", "", text)

    def test_style_on_and_off(self):
        self.assertEqual(wizard.Style(False)("hi", "red"), "hi")
        self.assertIn("\x1b[38;5;203m", wizard.Style(True)("hi", "red"))
        self.assertEqual(self.strip(wizard.Style(True).gradient("A B")), "A B")

    def test_no_color_and_pipes_turn_colors_off(self):
        tty = mock.Mock(isatty=lambda: True)
        with mock.patch.dict(os.environ, {"NO_COLOR": "", "TERM": "xterm-256color"}):
            self.assertTrue(wizard.color_wanted(tty))
        with mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            self.assertFalse(wizard.color_wanted(tty))
        self.assertFalse(wizard.color_wanted(mock.Mock(isatty=lambda: False)))

    def test_banner_has_the_owl_and_the_name(self):
        plain = "\n".join(self.strip(l) for l in wizard.owl_banner(wizard.Style(True)))
        self.assertIn("(O,O)", plain)
        self.assertIn("P R O J E C T   C O U N C I L", plain)

    def test_a_colorful_run_saves_the_same_file_as_a_plain_one(self):
        results = []
        for color in (False, True):
            tmp = Path(tempfile.mkdtemp(prefix="council-looks-"))
            self.addCleanup(shutil.rmtree, tmp, True)
            s = Script([("fill it in", "hand")])
            with mock.patch.dict(os.environ, {"AGY_BOX_STATE": str(tmp / "box")}), \
                    mock.patch.object(wizard, "container_bin", return_value=None):
                w = wizard.Wizard(config.Paths(tmp / "c"), wizard.Prompter(s.ask, s.say, color=color),
                                  model_lister=lambda bins: list(MODELS))
                self.assertEqual(w.run(), 0)
            results.append((json.loads((tmp / "c" / "council.json").read_text()), s))
        self.assertEqual(results[0][0], results[1][0])
        colored = results[1][1].output
        self.assertIn("\x1b[", colored)
        self.assertIn("Step 3 of 9", self.strip(colored))
        self.assertIn("Hoot", self.strip(colored))
        self.assertNotIn("\x1b[", results[0][1].output)


if __name__ == "__main__":
    unittest.main()
