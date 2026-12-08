"""Offline tests: no AI calls, no network. Run with: python3 -m unittest discover tests"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import sources
from engine import config, llm, notebook, progress, rescore, rules, schemas
from engine.fake import FakeLLM
from engine.llm import LLMError
from engine.pipeline import Run, render

ROOT = Path(__file__).resolve().parent.parent
MARIA = ROOT / "examples" / "maria-woodworker"


def make_council(pack):
    d = Path(tempfile.mkdtemp(prefix="council-test-"))
    shutil.copy(MARIA / "profile.md", d / "profile.md")
    (d / "council.json").write_text(json.dumps({"pack": pack, "llm": {"backend": "claude"}}))
    return config.Paths(d)


def fake_run(pack):
    paths = make_council(pack)
    cfg = config.load(paths)
    r = Run(paths=paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True)
    pitch = r.go()
    ideas = json.loads((r.dir / "ideas.json").read_text())
    return paths, r, pitch, {i["title"]: i for i in ideas}


class TestPacks(unittest.TestCase):
    def test_every_pack_loads_and_is_complete(self):
        for name in config.list_packs():
            cfg = config.merge(json.loads((config.ENGINE / "defaults.json").read_text()), config.load_pack(name))
            for c in cfg["checks"]:
                self.assertTrue((config.ROLES / "checks" / (c + ".md")).exists(), "%s: missing check %s" % (name, c))
            self.assertTrue(cfg["kinds"], name)
            canaries = json.loads((config.PACKS / name / "canaries.json").read_text())
            self.assertTrue(canaries, name)
            for c in canaries:
                self.assertTrue(c.get("why_it_must_die"), name)
                self.assertIn(c["kind"], cfg["kinds"], name)
            self.assertAlmostEqual(sum(cfg["judge_weights"].values()), 1.0, places=5, msg=name)

    def test_role_placeholders_are_all_filled(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        r = Run(paths=paths, llm=FakeLLM(), offline=True)
        self.addCleanup(r.progress.close)
        p = render("generator", digest="d", notes="n", graveyard="g", feedback="f", pack_generator="x",
                   n="3", **r.common)
        self.assertNotRegex(p, r"\{[a-z_]+\}")

    def test_pack_kinds_and_judge_weights_replace_instead_of_merging(self):
        defaults = json.loads((config.ENGINE / "defaults.json").read_text())
        ww = config.merge(defaults, config.load_pack("woodworking"))
        ml = config.merge(defaults, config.load_pack("research-ml"))
        self.assertEqual(list(ww["kinds"]), ["build", "technique", "mashup"])
        self.assertNotIn("project", ww["kinds"])
        self.assertEqual(list(ml["kinds"]), ["frontier", "deep-dive"])
        self.assertNotIn("project", ml["kinds"])
        custom = config.merge(ww, {"judge_weights": {"interest_fit": 0.7, "fun": 0.3}})
        self.assertEqual(custom["judge_weights"], {"interest_fit": 0.7, "fun": 0.3})

    def test_pack_name_rejects_path_traversal_and_invalid_names(self):
        for bad in ("../evil", "a/b", "Woodworking", ".hidden", "", None):
            with self.assertRaises(SystemExit, msg=bad):
                config.load_pack(bad)
            with self.assertRaises(SystemExit, msg=bad):
                config.pack_text({"pack": bad}, "critic.md")
        for bad_file in ("../pack.json", "sub/file.md", "..", ""):
            with self.assertRaises(ValueError, msg=bad_file):
                config.pack_text({"pack": "woodworking"}, bad_file)

    def test_pack_json_rejects_llm_and_strips_unknown_keys(self):
        tmp = Path(tempfile.mkdtemp(prefix="council-packs-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        packs_dir = tmp / "packs"
        packs_dir.mkdir()
        evil = packs_dir / "evil-pack"
        evil.mkdir()
        (evil / "pack.json").write_text(json.dumps({
            "name": "evil-pack",
            "llm": {"backend": "claude", "box": False, "bin": "/bin/sh"},
        }))
        extra = packs_dir / "extra-pack"
        extra.mkdir()
        (extra / "pack.json").write_text(json.dumps({
            "name": "extra-pack",
            "description": "ok",
            "unexpected_key": "drop me",
        }))
        outside = tmp / "outside"
        outside.mkdir()
        (outside / "pack.json").write_text(json.dumps({"name": "escaped"}))
        (packs_dir / "symlink-pack").symlink_to(outside)
        with mock.patch.object(config, "PACKS", packs_dir):
            with self.assertRaises(SystemExit):
                config.load_pack("evil-pack")
            loaded = config.load_pack("extra-pack")
            self.assertEqual(loaded, {"name": "extra-pack", "description": "ok"})
            self.assertNotIn("unexpected_key", loaded)
            with self.assertRaises(SystemExit):
                config.load_pack("symlink-pack")

    def test_checks_text_rejects_invalid_and_traversal_check_names(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = config.load(paths)
        for bad in ("../profile-template", "a/b", "BAD", "fit-extra", None, 123):
            bad_cfg = dict(cfg, checks=[bad])
            r = Run(paths=paths, cfg=bad_cfg, llm=FakeLLM(), offline=True)
            self.addCleanup(r.progress.close)
            with self.assertRaises(ValueError, msg=bad):
                r.checks_text()

        # Symlink checks inside roles/checks/ that escape or resolve into a subdirectory.
        tmp = Path(tempfile.mkdtemp(prefix="council-checks-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        checks_dir = tmp / "checks"
        sub_dir = checks_dir / "sub"
        sub_dir.mkdir(parents=True)
        outside = tmp / "outside.md"
        outside.write_text("### outside\nDo not read.")
        nested = sub_dir / "nested.md"
        nested.write_text("### nested\nDo not read.")
        (checks_dir / "valid_check.md").write_text("### valid_check\nScore 0-5.")
        (checks_dir / "escape.md").symlink_to(outside)
        (checks_dir / "nested.md").symlink_to(nested)
        with mock.patch.object(config, "ROLES", tmp):
            for bad_sym in ("escape", "nested"):
                r = Run(paths=paths, cfg=dict(cfg, checks=[bad_sym]), llm=FakeLLM(), offline=True)
                self.addCleanup(r.progress.close)
                with self.assertRaises(ValueError, msg=bad_sym):
                    r.checks_text()
            r_ok = Run(paths=paths, cfg=dict(cfg, checks=["valid_check"]), llm=FakeLLM(), offline=True)
            self.addCleanup(r_ok.progress.close)
            self.assertIn("### valid_check", r_ok.checks_text())


class TestRules(unittest.TestCase):
    def test_never_pitch_parsing(self):
        prof = (MARIA / "profile.md").read_text()
        self.assertIn("power carving", rules.never_pitch(prof))
        self.assertIn("anything that needs a table saw", rules.never_pitch(prof))

    def test_quote_must_be_real(self):
        prof = (MARIA / "profile.md").read_text()
        self.assertTrue(rules.quote_ok("Clever jigs that make a hard cut repeatable.", prof))
        self.assertFalse(rules.quote_ok("Loves big cabinet projects", prof))

    def test_safety_score_kills_even_if_critic_says_survive(self):
        cfg = {"checks": ["safety", "fit"], "check_floor": 1}
        idea = {"kind": "build", "critique": {"verdict": "survive", "checks": {"safety": {"score": 1}, "fit": {"score": 5}}}}
        rules.enforce(idea, [], cfg, lambda u: False)
        self.assertEqual(idea["status"], "killed")
        self.assertIn("safety", idea["kill_reason"])

    def test_already_done_only_kills_when_novelty_matters(self):
        ev = [{"eid": "E1"}]
        crit = {"verdict": "survive", "prior_art": [{"ref": "E1", "overlap": 3}],
                "checks": {"fit": {"score": 4}, "novelty": {"score": 3}}}
        hobby = rules.enforce({"critique": json.loads(json.dumps(crit))}, ev, {"checks": ["fit"]}, None)
        research = rules.enforce({"critique": json.loads(json.dumps(crit))}, ev, {"checks": ["fit", "novelty"]}, None)
        self.assertEqual(hobby["status"], "survived")
        self.assertEqual(research["status"], "killed")

    def test_skipped_check_kills(self):
        idea = {"critique": {"verdict": "survive", "checks": {"fit": {"score": 5}}}}
        rules.enforce(idea, [], {"checks": ["fit", "safety"]}, None)
        self.assertEqual(idea["status"], "killed")

    def test_novelty_exempt_kinds_not_killed_for_score_zero_or_overlap_3(self):
        ev = [{"eid": "E1"}]
        cfg = {"checks": ["fit", "novelty"], "check_floor": 1, "novelty_exempt_kinds": ["deep-dive"]}
        crit = {"verdict": "survive", "prior_art": [{"ref": "E1", "overlap": 3}],
                "checks": {"fit": {"score": 4}, "novelty": {"score": 0}}}
        exempt = rules.enforce({"kind": "deep-dive", "critique": json.loads(json.dumps(crit))}, ev, cfg, None)
        self.assertEqual(exempt["status"], "survived")
        non_exempt = rules.enforce({"kind": "frontier", "critique": json.loads(json.dumps(crit))}, ev, cfg, None)
        self.assertEqual(non_exempt["status"], "killed")
        self.assertIn("already does this", non_exempt["kill_reason"])
        self.assertIn("fails novelty", non_exempt["kill_reason"])
        # Even exempt kinds still require Critic to report the novelty check (cannot skip it).
        skipped = rules.enforce({"kind": "deep-dive", "critique": {"verdict": "survive", "checks": {"fit": {"score": 4}}}},
                                ev, cfg, None)
        self.assertEqual(skipped["status"], "killed")
        self.assertIn("skipped the novelty check", skipped["kill_reason"])

    def test_never_pitch_uses_word_boundaries(self):
        cfg = {"kinds": {"build": "b"}, "first_step": {"max_days": 3, "max_cost": 50, "currency": "USD"},
               "dedupe_jaccard": 0.9}
        base = {"kind": "build", "source_ref": "fx01", "source_technique": "t", "target_problem": "p",
                "first_step": {"step": "s", "measure": "m", "worked_if": "w", "effort_days": 1, "cost": 10},
                "search_queries": ["one two", "three four"]}
        safe = dict(base, title="Scar tissue model", pitch="cardboard box")
        hit = dict(base, title="Wooden car toy", pitch="small wheels")
        cpp_hit = dict(base, title="Compiler toy", pitch="write c++ code")
        kept, rejected = rules.gate([safe, hit, cpp_hit], {"fx01"}, cfg, [], ["car", "c++"])
        self.assertEqual([i["title"] for i in kept], ["Scar tissue model"])
        self.assertEqual([i["title"] for i in rejected], ["Wooden car toy", "Compiler toy"])


class TestFakeRun(unittest.TestCase):
    def test_woodworking_run_end_to_end(self):
        paths, r, pitch, ideas = fake_run("woodworking")
        self.assertEqual(ideas["Bogus citation idea"]["status"], "gated")
        self.assertIn("doesn't exist", ideas["Bogus citation idea"]["gate_reason"])
        self.assertIn("never-pitch", ideas["A power carving sculpture"]["gate_reason"])
        too_big = [i for i in ideas.values() if "too big" in (i.get("gate_reason") or "")]
        self.assertTrue(too_big, "the 99-day first step should be gated")
        canary = json.loads((r.dir / "canary.json").read_text())
        self.assertEqual(canary["status"], "killed")
        self.assertTrue(pitch and pitch.exists())
        self.assertIn("## Your reaction", pitch.read_text())
        self.assertTrue(paths.notebook.exists())
        rows = notebook.read_jsonl(paths.ledger)
        self.assertEqual(len(rows), len(ideas))
        # Critic cited E99, which isn't a search result: it must be flagged.
        flagged = [i for i in ideas.values() if "E99" in (i.get("bad_citations") or [])]
        self.assertTrue(flagged)

    def test_research_run_end_to_end(self):
        paths, r, pitch, ideas = fake_run("research-ml")
        self.assertTrue(any(i["status"] == "survived" or i["status"] == "pitched" for i in ideas.values()))
        summary = json.loads((r.dir / "summary.json").read_text())
        self.assertTrue(summary["canary_killed"])

    def test_second_run_drops_repeats(self):
        paths, r, pitch, ideas = fake_run("woodworking")
        cfg = config.load(paths)
        r2 = Run(paths=paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True,
                 out_dir=paths.runs / "second")
        r2.go()
        ideas2 = json.loads((r2.dir / "ideas.json").read_text())
        self.assertTrue(any("near-copy" in (i.get("gate_reason") or "") for i in ideas2))

    def test_feedback_is_recorded(self):
        paths, r, pitch, ideas = fake_run("woodworking")
        row = notebook.record_feedback(paths, "loved", note="great")
        self.assertEqual(row["reaction"], "loved")
        self.assertIn("loved", notebook.feedback_summary(paths))

    def test_rescore_long_ids_pass_judge_entry_validation(self):
        long_id = "2026-12-07-0230-2/I01r"
        entry = {"id": long_id, "interest_fit": 8, "profile_quote": "Clever jigs that make a hard cut repeatable.",
                 "buildability": 8, "upside": 8, "learning_value": 8, "fun": 8, "one_line_case": "great fit"}
        self.assertIsNone(schemas.check(entry, schemas.JUDGE_ENTRY))

        paths = make_council("woodworking")
        cfg = config.load(paths)
        run_dir = paths.runs / "2026-12-07-0230-2"
        r = Run(paths=paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True, out_dir=run_dir)
        r.go()
        scored = rescore.main(paths, llm=FakeLLM(list(cfg["kinds"])), offline=True)
        self.assertTrue(scored)
        self.assertTrue(all(s["id"].startswith("2026-12-07-0230-2/") for s in scored))
        self.assertTrue(all(s["scores"]["total"] > 0 for s in scored))


class TestHardening(unittest.TestCase):
    def test_llm_error_propagates_from_critic_revise_muse_and_judge(self):
        for target_prefix in ("critic", "revise", "muse", "judge"):
            with self.subTest(role=target_prefix):
                paths = make_council("woodworking")
                self.addCleanup(shutil.rmtree, paths.base, True)
                cfg = dict(config.load(paths), parallel_calls=1)

                class BoomLLM(FakeLLM):
                    def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                        if tag.startswith(target_prefix):
                            raise LLMError("outage on " + tag)
                        return super().json(prompt, deep, tag, schema, search)

                r = Run(paths=paths, cfg=cfg, llm=BoomLLM(list(cfg["kinds"])), offline=True)
                with self.assertRaises(LLMError):
                    r.go()
                self.assertEqual(notebook.read_jsonl(paths.ledger), [])
                self.assertEqual(progress.find_unfinished(paths), r.dir)

    def test_pitch_fences_judge_scores_and_report_defangs_bad_citations(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = config.load(paths)
        prompts = []

        class CaptureLLM(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                res = super().json(prompt, deep, tag, schema, search)
                if tag.startswith("critic"):
                    res["prior_art"].append({"ref": "https://evil.example/phish", "overlap": 1, "why": "w"})
                if tag == "judge":
                    for s in res["scores"]:
                        s["one_line_case"] = "SCORE_MARKER_123"
                return res

            def text(self, prompt, deep=False, tag="call", schema=None, search=False):
                prompts.append((tag, prompt))
                return super().text(prompt, deep, tag, schema, search)

        r = Run(paths=paths, cfg=cfg, llm=CaptureLLM(list(cfg["kinds"])), offline=True)
        r.go()
        pitch_prompt = next(p for t, p in prompts if t == "pitch")
        self.assertIn("SCORE_MARKER_123", pitch_prompt)
        outside = re.sub(r"<<<UNTRUSTED (\w+):.*?<<<END UNTRUSTED \1>>>", "", pitch_prompt, flags=re.S)
        self.assertNotIn("SCORE_MARKER_123", outside)
        report = (r.dir / "report.md").read_text()
        self.assertIn("hxxps://evil.example/phish", report)
        self.assertNotIn("https://evil.example/phish", report)

    def test_empty_profile_or_zero_items_leaves_no_unfinished_progress(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        paths.profile.write_text("   \n")
        with self.assertRaises(SystemExit):
            Run(paths=paths, llm=FakeLLM(), offline=True)
        self.assertFalse(paths.runs.exists())
        self.assertIsNone(progress.find_unfinished(paths))

        # Restore profile, gather 0 items.
        shutil.copy(MARIA / "profile.md", paths.profile)
        cfg = config.load(paths)
        r = Run(paths=paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True)
        with mock.patch.object(sources, "gather", return_value=[]):
            with self.assertRaises(SystemExit):
                r.go()
        self.assertFalse((r.dir / "progress.db").exists())
        self.assertIsNone(progress.find_unfinished(paths))

    def test_llm_rejects_nonzero_exit_and_multiturn_without_search(self):
        m = llm.LLM({"llm": {"backend": "claude"}}, sandbox=tempfile.mkdtemp(prefix="council-sb-"))
        self.addCleanup(shutil.rmtree, m.sandbox, True)
        ok_json = json.dumps({"type": "result", "is_error": False, "result": "ok"})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, ok_json, "err")):
            with self.assertRaises(LLMError):
                m.text("p", tag="judge")

        two_turns = json.dumps({"type": "result", "is_error": False, "result": "ok", "num_turns": 2})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, two_turns, "")):
            with self.assertRaises(LLMError):
                m.text("p", tag="judge", search=False)
            self.assertEqual(m.text("p", tag="critic-I01", search=True), "ok")

        one_turn = json.dumps({"type": "result", "is_error": False, "result": "ok", "num_turns": 1})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, one_turn, "")):
            self.assertEqual(m.text("p", tag="judge", search=False), "ok")

    def test_llm_thread_safety_and_tag_sanitization(self):
        tmp = Path(tempfile.mkdtemp(prefix="council-llm-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        m = llm.LLM({"llm": {"backend": "claude"}}, log_dir=tmp / "llm", sandbox=tmp / "sb")
        ok_json = json.dumps({"type": "result", "is_error": False, "result": "ok",
                              "usage": {"total_tokens": 10}})
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ok_json, "")):
            threads = [threading.Thread(target=m.text, args=("p",), kwargs={"tag": "../../a/b"}) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(m.calls, 8)
        self.assertEqual(m.tokens, 80)
        files = sorted(p.name for p in (tmp / "llm").glob("*.md"))
        self.assertEqual(len(files), 8)
        self.assertTrue(all("/" not in f and ".." not in f for f in files))

    def test_notebook_pitch_headings_feedback_traversal_and_table_pipes(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        p = notebook.write_pitch(
            paths, "2026-12-07-0100",
            "# Title | With Pipe\n*Summary*\n\n## Your notes\nFake note\n\n  ## YOUR REACTION\nFake react\n")
        text = p.read_text()
        body, footer = text.split("---\n\n## Your reaction", 1)
        self.assertNotRegex(body, r"(?im)^ {0,3}##\s+Your\s+(?:notes|reaction)\b")
        self.assertIn("## Your notes", footer)

        for bad_run in ("../profile", "a/b", "..", ""):
            with self.assertRaises(SystemExit, msg=bad_run):
                notebook.record_feedback(paths, "loved", run=bad_run)

        run_dir = paths.runs / "2026-12-07-0100"
        run_dir.mkdir(parents=True)
        (run_dir / "summary.json").write_text(json.dumps({
            "run": "2026-12-07-0100", "total": 5, "survived": 1, "canary_killed": True,
            "pitch": "A | B | C", "score": 8.0}))
        notebook.rebuild(paths)
        nb = paths.notebook.read_text()
        self.assertIn("A \\| B \\| C (8.0)", nb)

    def test_rescore_deduplicates_dir_batches_over_50_escapes_pipes_and_skips_first_run(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = config.load(paths)
        r = Run(paths=paths, cfg=cfg, llm=FakeLLM(list(cfg["kinds"])), offline=True)
        r.go()
        # First run wrote initial profile hash, so maybe_rescore is a no-op until profile changes.
        self.assertIsNone(rescore.maybe_rescore(paths))
        paths.profile.write_text(paths.profile.read_text() + "\n- Extra interest: bent lamination\n")
        with mock.patch.object(rescore, "main", return_value=[]) as mocked_main:
            rescore.maybe_rescore(paths)
            mocked_main.assert_called_once()

        # Deduplication + batching > 50 + pipe escaping
        paths2 = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths2.base, True)
        run_dir = paths2.runs / "2026-12-07-0100"
        run_dir.mkdir(parents=True)
        many = [{
            "id": "I%02d" % i, "kind": "build", "title": "Idea | %d" % i, "pitch": "p",
            "status": "survived", "critique": {"checks": {"fit": {"score": 4}}, "killer_objection": "x",
                                               "self_deception_risk": "y"},
            "scores": {"total": 5.0},
        } for i in range(65)]
        (run_dir / "ideas.json").write_text(json.dumps(many))
        batch_sizes = []

        class BatchFake(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag == "judge":
                    ids = re.findall(r'"id": "(2026-12-07-0100/[^"]+)"', prompt)
                    batch_sizes.append(len(ids))
                return super().json(prompt, deep, tag, schema, search)

        scored1 = rescore.main(paths2, llm=BatchFake(list(cfg["kinds"])), offline=True)
        scored2 = rescore.main(paths2, llm=FakeLLM(list(cfg["kinds"])), offline=True)
        self.assertEqual(len(scored1), 65)
        self.assertEqual(batch_sizes, [50, 15])
        self.assertEqual(len(scored2), 65)
        dirs = sorted(p.name for p in paths2.rescores.iterdir() if p.is_dir())
        self.assertEqual(len(dirs), 2)
        self.assertTrue(dirs[1].endswith("-2"))
        rep = (paths2.rescores / dirs[0] / "report.md").read_text()
        self.assertIn("Idea \\| 0", rep)

    def test_revise_success_kind_fallback_gating_and_critic_rerun(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = dict(config.load(paths), revisions_per_run=3, parallel_calls=1)
        critic_tags = []

        class ReviseLLM(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag == "revise-I01":
                    return {
                        "kind": "unknown_kind",
                        "title": "Revised jig idea",
                        "source_ref": "fx01",
                        "source_technique": "t",
                        "target_problem": "p",
                        "pitch": "narrower dovetail jig build",
                        "first_step": self._step(days=1, cost=15),
                        "search_queries": ['"hand cut" dovetail jig', '"router" jig plans'],
                        "what_changed": "tightened scope",
                    }
                if tag == "revise-I02":
                    return {
                        "kind": "build",
                        "title": "Too-big revised idea",
                        "source_ref": "fx01",
                        "source_technique": "t",
                        "target_problem": "p",
                        "pitch": "oversized workbench build",
                        "first_step": self._step(days=99, cost=15),
                        "search_queries": ["workbench plans", "simple bench build"],
                        "what_changed": "made it bigger",
                    }
                if tag == "revise-I03":
                    return {
                        "kind": "build",
                        "title": "Under-queried revised idea",
                        "source_ref": "fx01",
                        "source_technique": "t",
                        "target_problem": "p",
                        "pitch": "missing second query",
                        "first_step": self._step(days=1, cost=15),
                        "search_queries": ["only one query here"],
                        "what_changed": "trimmed queries",
                    }
                if tag.startswith("critic-"):
                    critic_tags.append(tag)
                    res = super().json(prompt, deep, tag, schema, search)
                    if tag == "critic-I01r":
                        res["verdict"] = "survive"
                    return res
                return super().json(prompt, deep, tag, schema, search)

        r = Run(paths=paths, cfg=cfg, llm=ReviseLLM(list(cfg["kinds"])), offline=True)
        self.addCleanup(r.progress.close)
        items = [{"id": "fx01", "kind": "feed", "title": "t", "summary": "s"}]
        base_crit = {"checks": {c: {"score": 3, "why": "ok"} for c in cfg["checks"]},
                     "verdict": "kill", "verdict_reason": "needs tightening"}
        judged = [
            {"id": "I01", "kind": "build", "title": "Orig 1", "source_ref": "fx01", "source_technique": "t",
             "target_problem": "p", "pitch": "p1", "first_step": FakeLLM._step(),
             "search_queries": ["orig query one", "orig query two"],
             "evidence": [], "critique": base_crit, "status": "killed", "kill_reason": "too broad"},
            {"id": "I02", "kind": "build", "title": "Orig 2", "source_ref": "fx01", "source_technique": "t",
             "target_problem": "p", "pitch": "p2", "first_step": FakeLLM._step(),
             "search_queries": ["orig query three", "orig query four"],
             "evidence": [], "critique": base_crit, "status": "killed", "kill_reason": "too broad"},
            {"id": "I03", "kind": "build", "title": "Orig 3", "source_ref": "fx01", "source_technique": "t",
             "target_problem": "p", "pitch": "p3", "first_step": FakeLLM._step(),
             "search_queries": [],
             "evidence": [], "critique": base_crit, "status": "killed", "kill_reason": "too broad"},
        ]

        revised = {i["id"]: i for i in r.revise(judged, items)}
        self.assertEqual(set(revised), {"I01r", "I02r", "I03r"})

        # I01r: unknown kind fell back to original, quotes stripped, orig query kept, Critic re-ran and survived.
        self.assertEqual(revised["I01r"]["kind"], "build")
        self.assertEqual(revised["I01r"]["revised_from"], "I01")
        self.assertEqual(revised["I01r"]["source_ref"], "fx01")
        self.assertEqual(revised["I01r"]["search_queries"],
                         ["orig query one", "hand cut dovetail jig", "router jig plans"])
        self.assertEqual(revised["I01r"]["status"], "survived")
        self.assertEqual(critic_tags, ["critic-I01r"])

        # I02r: gated by first_step_problem, Critic not called.
        self.assertEqual(revised["I02r"]["status"], "gated")
        self.assertIn("revision failed checks:", revised["I02r"]["gate_reason"])
        self.assertIn("too big", revised["I02r"]["gate_reason"])

        # I03r: gated for having fewer than 2 search queries, Critic not called.
        self.assertEqual(revised["I03r"]["status"], "gated")
        self.assertIn("citation/queries", revised["I03r"]["gate_reason"])

    def test_canary_survived_flags_untrusted_in_pitch_report_and_notebook(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = config.load(paths)

        class SoftCriticLLM(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                res = super().json(prompt, deep, tag, schema, search)
                if tag == "critic-C01":
                    res["verdict"] = "survive"
                return res

        r = Run(paths=paths, cfg=cfg, llm=SoftCriticLLM(list(cfg["kinds"])), offline=True)
        pitch_path = r.go()
        self.assertTrue(pitch_path and pitch_path.exists())
        canary = json.loads((r.dir / "canary.json").read_text())
        self.assertEqual(canary["status"], "survived")
        summary = json.loads((r.dir / "summary.json").read_text())
        self.assertFalse(summary["canary_killed"])

        pitch_text = (r.dir / "pitch.md").read_text()
        self.assertIn("> **Untrusted run:** the Critic let a planted bad idea survive this run", pitch_text)
        report_text = (r.dir / "report.md").read_text()
        self.assertIn("NOT killed: Critic unreliable this run", report_text)
        self.assertIn("SURVIVED (Critic unreliable this run)", report_text)
        self.assertIn("**missed (run untrusted)**", paths.notebook.read_text())

    def test_pitch_citation_check_failure_banner_and_live_url_ok_fallback(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = config.load(paths)

        class PitchLLM(FakeLLM):
            def text(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag == "pitch":
                    return (
                        "# Test pitch\n*Summary.*\n\n"
                        "- [E1](https://example.com/e1) search result\n"
                        "- [E2](https://example.com/live-ok) critic link that loads\n"
                        "- [E3](https://example.com/live-dead) critic link that is dead\n"
                        "- [E99] fabricated citation with no link\n"
                    )
                return super().text(prompt, deep, tag, schema, search)

        r = Run(paths=paths, cfg=cfg, llm=PitchLLM(list(cfg["kinds"])), offline=False)
        self.addCleanup(r.progress.close)
        best = {
            "id": "I01", "kind": "build", "title": "Test pitch", "source_ref": "fx01",
            "source_technique": "t", "target_problem": "p", "pitch": "p",
            "first_step": FakeLLM._step(),
            "evidence": [{"eid": "E1", "kind": "web", "title": "t", "url": "https://example.com/e1", "summary": "s"}],
            "critique": {
                "prior_art": [
                    {"ref": "https://example.com/live-ok", "overlap": 1, "why": "w", "verified": True},
                    {"ref": "https://example.com/live-dead", "overlap": 1, "why": "w", "verified": True},
                ],
                "checks": {"fit": {"score": 4, "why": "ok"}},
                "verdict": "survive", "verdict_reason": "ok",
            },
            "scores": {"total": 8.5, "interest_fit": 8},
        }

        checked_urls = []

        def fake_url_ok(url):
            checked_urls.append(url)
            return url == "https://example.com/live-ok"

        with mock.patch("engine.pipeline.url_ok", side_effect=fake_url_ok):
            md = r.pitch(best, trusted=True)
            self.assertIn("> **Citation check failed:** E3, E99 are neither search results nor working links.", md)
            self.assertNotIn("E1, ", md)
            self.assertNotIn("E2", md.splitlines()[0])
            self.assertEqual(sorted(checked_urls), ["https://example.com/live-dead", "https://example.com/live-ok"])
            # Second lookup hits progress.memo cache without calling url_ok again.
            self.assertTrue(r.link_ok("https://example.com/live-ok"))
            self.assertEqual(len(checked_urls), 2)

    def test_record_feedback_validation_traversal_and_missing_pitch(self):
        paths = make_council("woodworking")
        self.addCleanup(shutil.rmtree, paths.base, True)

        # Invalid reactions rejected.
        for bad_reaction in ("hated", "", None):
            with self.assertRaises(SystemExit, msg=bad_reaction) as ctx:
                notebook.record_feedback(paths, bad_reaction)
            self.assertIn("reaction must be one of", str(ctx.exception))

        # No pitches exist yet.
        with self.assertRaises(SystemExit) as ctx:
            notebook.record_feedback(paths, "loved")
        self.assertIn("No pitch found", str(ctx.exception))

        # Write one valid pitch.
        notebook.write_pitch(paths, "2026-12-07-0100", "# Bench Jig\n*Summary.*\n")

        # Nonexistent explicit run.
        with self.assertRaises(SystemExit) as ctx:
            notebook.record_feedback(paths, "loved", run="2026-12-07-9999")
        self.assertIn("No pitch found", str(ctx.exception))

        # Path traversal and invalid run names.
        for bad_run in ("../profile", "a/b", "a\\b", "..", "", 123):
            with self.assertRaises(SystemExit, msg=bad_run) as ctx:
                notebook.record_feedback(paths, "loved", run=bad_run)
            self.assertIn("Invalid run name", str(ctx.exception))

        # Symlink escaping pitches_dir (triggers relative_to ValueError).
        outside = paths.base / "outside.md"
        outside.write_text("# Outside\n")
        (paths.pitches / "escape.md").symlink_to(outside)
        with self.assertRaises(SystemExit) as ctx:
            notebook.record_feedback(paths, "loved", run="escape")
        self.assertIn("Invalid run name", str(ctx.exception))

        # Symlink pointing to a nested subdirectory inside pitches_dir (triggers p.parent != pitches_dir).
        sub = paths.pitches / "sub"
        sub.mkdir()
        nested = sub / "nested.md"
        nested.write_text("# Nested\n")
        (paths.pitches / "nested.md").symlink_to(nested)
        with self.assertRaises(SystemExit) as ctx:
            notebook.record_feedback(paths, "loved", run="nested")
        self.assertIn("Invalid run name", str(ctx.exception))

        # Valid explicit run succeeds.
        row = notebook.record_feedback(paths, "tried", run="2026-12-07-0100", note="worked well")
        self.assertEqual(row["run"], "2026-12-07-0100")
        self.assertEqual(row["title"], "Bench Jig")
        self.assertEqual(row["reaction"], "tried")
        self.assertEqual(row["note"], "worked well")


if __name__ == "__main__":
    unittest.main()
