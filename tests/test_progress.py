"""Picking a stopped run back up, the Generator's shortlist, Reddit feeds, plain errors.
Offline: fake AI, no network."""
import argparse
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from engine import __main__ as cli
from engine import config, notebook, progress
from engine.fake import FakeLLM
from engine.llm import LLMError
from engine.pipeline import Run, even_mix

ROOT = Path(__file__).resolve().parent.parent


class StopAt(FakeLLM):
    """The fake AI, but it 'gets Ctrl-C' on its Nth call and counts every call it really makes."""

    def __init__(self, kinds, stop_at=None):
        super().__init__(kinds)
        self.made = []
        self.stop_at = stop_at

    def json(self, prompt, deep=False, tag="call", schema=None, search=False):
        self.made.append(tag)
        if self.stop_at and len(self.made) == self.stop_at:
            raise KeyboardInterrupt()
        return super().json(prompt, deep, tag, schema, search)


def council(pack="woodworking"):
    d = Path(tempfile.mkdtemp(prefix="council-progress-"))
    shutil.copy(ROOT / "examples" / "maria-woodworker" / "profile.md", d / "profile.md")
    (d / "council.json").write_text(json.dumps({"pack": pack, "llm": {"backend": "agy", "box": True}}))
    return config.Paths(d)


def quiet():
    return mock.patch("sys.stdout", new=io.StringIO())


class ResumeTest(unittest.TestCase):
    def setUp(self):
        self.paths = council()
        self.addCleanup(shutil.rmtree, self.paths.base, True)
        self.cfg = config.load(self.paths)
        self.cfg["parallel_calls"] = 1  # one at a time, so "stop at the 5th call" is exact
        self.kinds = list(self.cfg["kinds"])

    def test_a_stopped_run_picks_up_without_asking_the_ai_again(self):
        # An uninterrupted run, for comparison.
        ref_paths = council()
        self.addCleanup(shutil.rmtree, ref_paths.base, True)
        ref_llm = StopAt(self.kinds)
        with quiet():
            Run(paths=ref_paths, cfg=self.cfg, llm=ref_llm, offline=True).go()
        total = len(ref_llm.made)

        # Stop part-way, during the Critic.
        first = StopAt(self.kinds, stop_at=5)
        run = Run(paths=self.paths, cfg=self.cfg, llm=first, offline=True)
        with quiet(), self.assertRaises(KeyboardInterrupt):
            run.go()
        self.assertFalse((run.dir / "summary.json").exists())
        self.assertEqual(notebook.read_jsonl(self.paths.ledger), [])  # no half-entries
        self.assertEqual(progress.find_unfinished(self.paths), run.dir)

        # Pick it up.
        second = StopAt(self.kinds)
        resumed = Run(paths=self.paths, cfg=self.cfg, llm=second, offline=True, resume=run.dir)
        with quiet():
            resumed.go()
        self.assertEqual(resumed.dir, run.dir)
        self.assertEqual(len(second.made), total - 4)       # the 4 answers before the stop were reused
        self.assertEqual(resumed.progress.hits, 4)
        self.assertNotIn("generator", second.made)
        summary = json.loads((run.dir / "summary.json").read_text())
        ref = json.loads(sorted(ref_paths.runs.glob("*/summary.json"))[0].read_text())
        self.assertEqual(summary["counts"], ref["counts"])  # same ending as a run that never stopped
        self.assertEqual(len(notebook.read_jsonl(self.paths.ledger)), summary["total"])  # recorded once
        self.assertIsNone(progress.find_unfinished(self.paths))  # finished runs aren't picked up again
        self.assertIn("picking up where it stopped", (run.dir / "run.log").read_text())

    def test_picking_up_works_when_calls_ran_several_at_a_time(self):
        cfg = dict(self.cfg, parallel_calls=3)
        ref_paths = council()
        self.addCleanup(shutil.rmtree, ref_paths.base, True)
        ref_llm = StopAt(self.kinds)
        with quiet():
            Run(paths=ref_paths, cfg=cfg, llm=ref_llm, offline=True).go()
        first = StopAt(self.kinds, stop_at=6)
        run = Run(paths=self.paths, cfg=cfg, llm=first, offline=True)
        with quiet(), self.assertRaises(KeyboardInterrupt):
            run.go()
        second = StopAt(self.kinds)
        resumed = Run(paths=self.paths, cfg=cfg, llm=second, offline=True, resume=run.dir)
        with quiet():
            resumed.go()
        # whichever calls finished before the stop are reused; nothing is asked twice or skipped
        self.assertEqual(resumed.progress.hits + len(second.made), len(ref_llm.made))
        self.assertGreaterEqual(resumed.progress.hits, 1)
        summary = json.loads((run.dir / "summary.json").read_text())
        ref = json.loads(sorted(ref_paths.runs.glob("*/summary.json"))[0].read_text())
        self.assertEqual(summary["counts"], ref["counts"])

    def test_old_or_abandoned_runs_are_not_picked_up(self):
        run = Run(paths=self.paths, cfg=self.cfg, llm=StopAt(self.kinds, stop_at=3), offline=True)
        with quiet(), self.assertRaises(KeyboardInterrupt):
            run.go()
        self.assertEqual(progress.find_unfinished(self.paths), run.dir)
        self.assertIsNone(progress.find_unfinished(self.paths, now=time.time() + 4 * 86400))
        p = progress.Progress(run.dir)
        p.abandon()
        p.close()
        self.assertIsNone(progress.find_unfinished(self.paths))
        self.assertIn("2 AI answers already saved", progress.describe(run.dir))

    def test_searches_and_link_checks_are_saved(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        p = progress.Progress(tmp)
        self.addCleanup(p.close)
        calls = []
        self.assertEqual(p.memo("link", "https://x.test", lambda: calls.append(1) or True), True)
        self.assertEqual(p.memo("link", "https://x.test", lambda: calls.append(1) or False), True)
        self.assertEqual(len(calls), 1)

    def test_a_failed_ai_call_is_tried_again_on_resume(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        p = progress.Progress(tmp)
        self.addCleanup(p.close)
        llm = FakeLLM(self.kinds)
        boom = mock.Mock(side_effect=LLMError("timed out"))
        llm.json = boom
        p.wrap_llm(llm)
        with self.assertRaises(LLMError):
            llm.json("x", tag="generator")
        self.assertEqual(p.saved_count("ai"), 0)


class ParallelTest(unittest.TestCase):
    def test_results_keep_their_order_and_errors_come_through(self):
        from engine.parallel import parallel_map

        def slow(x):
            time.sleep(0.01 * (5 - x))
            return x * 10
        self.assertEqual(parallel_map(slow, range(5), 3), [0, 10, 20, 30, 40])
        with self.assertRaises(KeyboardInterrupt):
            parallel_map(lambda x: (_ for _ in ()).throw(KeyboardInterrupt()) if x == 2 else x, range(5), 3)
        self.assertEqual(parallel_map(lambda x: x, [], 3), [])

    def test_the_critic_works_on_several_ideas_at_once(self):
        import threading
        paths = council()
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = dict(config.load(paths), parallel_calls=3)
        seen, now = [], [0]
        lock = threading.Lock()

        class Watch(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag.startswith("critic"):
                    with lock:
                        now[0] += 1
                        seen.append(now[0])
                    time.sleep(0.05)
                    with lock:
                        now[0] -= 1
                return super().json(prompt, deep, tag, schema, search)
        with quiet():
            Run(paths=paths, cfg=cfg, llm=Watch(list(cfg["kinds"])), offline=True).go()
        self.assertEqual(max(seen), 3)


class ShortlistTest(unittest.TestCase):
    def items(self, n_near=150, n_far=60):
        near = [{"id": "ax%03d" % i, "kind": "arxiv", "title": "t%d" % i, "summary": "s"} for i in range(n_near // 2)]
        near += [{"id": "hn%03d" % i, "kind": "hn", "title": "h%d" % i, "summary": "s"} for i in range(n_near // 2)]
        far = [{"id": "far%03d" % i, "kind": "arxiv", "title": "f%d" % i, "summary": "s", "far": True}
               for i in range(n_far)]
        return near + far

    def run_with(self, llm):
        paths = council("research-ml")
        self.addCleanup(shutil.rmtree, paths.base, True)
        cfg = config.load(paths)
        return Run(paths=paths, cfg=cfg, llm=llm, offline=True)

    def test_the_generator_gets_a_capped_shortlist(self):
        class Picky(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag.startswith("triage"):
                    return {"ids": ["hn001", "hn002", "made-up-id", "ax003", "hn001"]}
                return super().json(prompt, deep, tag, schema, search)
        run = self.run_with(Picky(["frontier"]))
        items = self.items()
        with quiet():
            short = run.shortlist(items)
        ids = {i["id"] for i in short}
        self.assertLessEqual(len(short), 60)
        self.assertGreaterEqual(len(short), 55)
        self.assertTrue({"hn001", "hn002", "ax003"} <= ids)   # its picks are kept
        self.assertNotIn("made-up-id", ids)                  # invented IDs are dropped
        self.assertEqual(sum(1 for i in short if i.get("far")), 10)  # a sixth kept for mashups
        self.assertTrue((run.dir / "shortlist.json").exists())

    def test_falls_back_to_an_even_mix_when_triage_fails(self):
        class Broken(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag.startswith("triage"):
                    raise LLMError("nope")
                return super().json(prompt, deep, tag, schema, search)
        run = self.run_with(Broken(["frontier"]))
        with quiet():
            short = run.shortlist(self.items())
        near = [i for i in short if not i.get("far")]
        self.assertEqual(len(near), 50)
        self.assertGreater(sum(1 for i in near if i["kind"] == "hn"), 15)  # both sources represented
        self.assertGreater(sum(1 for i in near if i["kind"] == "arxiv"), 15)

    def test_small_digests_pass_through(self):
        run = self.run_with(FakeLLM(["frontier"]))
        items = self.items(20, 5)
        self.assertEqual(run.shortlist(items), items)

    def test_even_mix_takes_turns(self):
        items = self.items(10, 0)
        self.assertEqual([i["id"][:2] for i in even_mix(items, 4)], ["ax", "hn", "ax", "hn"])

    def test_shortlist_clamps_small_caps_and_skips_triage_when_n_near_zero(self):
        triage_calls = []

        class SpyLLM(FakeLLM):
            def json(self, prompt, deep=False, tag="call", schema=None, search=False):
                if tag.startswith("triage"):
                    triage_calls.append(tag)
                return super().json(prompt, deep, tag, schema, search)

        for cap in (2, 3):
            triage_calls.clear()
            run = self.run_with(SpyLLM(["frontier"]))
            self.addCleanup(run.progress.close)
            run.cfg["max_items_for_generator"] = cap
            with quiet():
                short = run.shortlist(self.items(n_near=10, n_far=5))
            self.assertEqual(len(short), cap)
            self.assertTrue(all(i.get("far") for i in short))
            self.assertEqual(triage_calls, [])


class RedditTest(unittest.TestCase):
    SPEC = {"type": "reddit", "name": "Reddit", "id_prefix": "rd", "subreddits": ["LocalLLaMA", "r/handtools"]}

    def setUp(self):
        from sources import reddit
        self.tmp = Path(tempfile.mkdtemp(prefix="council-reddit-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        env = mock.patch.dict("os.environ", {"REDDIT_CREDENTIALS": str(self.tmp / "reddit.json")})
        env.start()
        self.addCleanup(env.stop)
        reddit._token.update(value=None, expires=0)

    def save_creds(self, cid="abc123", secret="s3cr3t"):
        (self.tmp / "reddit.json").write_text(json.dumps({"client_id": cid, "client_secret": secret}))

    def test_the_api_is_used_when_credentials_are_saved(self):
        from sources import reddit
        self.save_creds()
        posted, got = [], []

        def post(url, data, headers, timeout=30):
            posted.append((url, data, headers))
            return {"access_token": "tok", "expires_in": 3600}

        def get(url, headers, timeout=30):
            got.append((url, headers))
            return {"data": {"children": [
                {"data": {"title": "Pinned rules", "stickied": True, "permalink": "/r/x/1"}},
                {"data": {"title": "A tiny model trick", "selftext": "details", "score": 512,
                          "num_comments": 40, "permalink": "/r/LocalLLaMA/comments/abc/x/"}}]}}
        with mock.patch.object(reddit, "_post", post), mock.patch.object(reddit, "_get", get), \
                mock.patch("sources.rss.fetch") as feed:
            items = reddit.fetch(self.SPEC, llm=None)
        feed.assert_not_called()
        self.assertEqual(len(posted), 1)  # one sign-in, reused for both subreddits
        self.assertEqual(posted[0][1], {"grant_type": "client_credentials"})
        self.assertTrue(posted[0][2]["Authorization"].startswith("Basic "))
        self.assertIn("/r/handtools/top?", got[1][0])
        self.assertEqual(got[0][1]["Authorization"], "bearer tok")
        self.assertEqual(items[0]["title"], "r/LocalLLaMA: A tiny model trick")
        self.assertEqual(items[0]["url"], "https://www.reddit.com/r/LocalLLaMA/comments/abc/x/")
        self.assertIn("512 points", items[0]["summary"])
        self.assertEqual(len(items), 2)  # the pinned post is skipped in each

    def test_a_failing_api_falls_back_to_feeds_and_never_shows_the_secret(self):
        from sources import reddit
        self.save_creds(secret="s3cr3t-value")
        logged = []
        with mock.patch.object(reddit, "_post", side_effect=OSError("HTTP Error 401")), \
                mock.patch("sources.rss.fetch", return_value=[{"kind": "feed", "id": "x", "title": "t",
                                                              "summary": "s", "url": "u"}]) as feed:
            items = reddit.fetch(self.SPEC, llm=None, log=logged.append)
        self.assertEqual(feed.call_count, 2)
        self.assertEqual(len(items), 2)
        self.assertNotIn("s3cr3t-value", " ".join(logged))

    def test_placeholder_credentials_are_ignored(self):
        from sources import reddit
        self.save_creds("PUT_ID_HERE", "PUT_SECRET_HERE")
        self.assertIsNone(reddit.credentials())

    def test_feeds_are_read_by_code(self):
        from sources import reddit
        got = [{"kind": "feed", "id": "x01", "title": "t", "summary": "s", "url": "https://www.reddit.com/r/a"}]
        with mock.patch("sources.rss.fetch", return_value=list(got)) as f:
            items = reddit.fetch(self.SPEC, llm=None)
        self.assertEqual(f.call_count, 2)
        self.assertIn("/r/handtools/top/.rss", f.call_args_list[1][0][0]["url"])
        self.assertEqual(items[0]["kind"], "web")

    def test_scouts_step_in_when_reddit_refuses(self):
        from sources import reddit
        logged, specs = [], []

        def fake_scout(spec, llm):
            specs.append(spec)
            sub = spec["name"]
            # both angles find the same top post, plus one of their own
            return [{"kind": "web", "id": spec["id_prefix"] + "01", "title": "t", "summary": "s",
                     "url": "https://www.reddit.com/%s/comments/top1/?utm=x" % sub},
                    {"kind": "web", "id": spec["id_prefix"] + "02", "title": "t", "summary": "s",
                     "url": "https://www.reddit.com/%s/comments/%s/" % (sub, spec["tag"])}]
        with mock.patch("sources.rss.fetch", side_effect=OSError("HTTP Error 429")), \
                mock.patch("sources.web_scout.fetch", side_effect=fake_scout):
            items = reddit.fetch(self.SPEC, llm=object(), log=logged.append)
        self.assertEqual(len(specs), 4)                      # 2 subreddits x 2 angles
        self.assertEqual(len({s["tag"] for s in specs}), 4)  # each search saved under its own name
        self.assertTrue(all(s["domains"] == ["reddit.com"] for s in specs))
        self.assertIn("r/handtools", specs[-1]["where"])
        self.assertEqual(len(items), 6)                      # the shared top post counted once per subreddit
        self.assertIn("refused", logged[0])
        with mock.patch("sources.rss.fetch", side_effect=OSError("429")):
            self.assertEqual(reddit.fetch(self.SPEC, llm=None), [])

    def test_hugging_face_daily_papers(self):
        from sources import hf
        now = "2099-01-01T00:00:00.000Z"
        rows = [{"publishedAt": now, "paper": {"id": "2601.0001", "title": "Popular", "summary": "s", "upvotes": 40}},
                {"publishedAt": now, "paper": {"id": "2601.0002", "title": "Quiet", "summary": "s", "upvotes": 1}},
                {"publishedAt": "2001-01-01T00:00:00Z", "paper": {"id": "old", "title": "Old", "summary": "s", "upvotes": 99}}]
        items = hf.fetch({"min_upvotes": 5, "days": 7}, get=lambda url: rows)
        self.assertEqual([i["url"] for i in items], ["https://huggingface.co/papers/2601.0001"])
        self.assertIn("40 upvotes", items[0]["summary"])

    def test_packs_read_reddit_from_feeds(self):
        for name in config.list_packs():
            types = {s["type"] for s in config.load_pack(name).get("sources", []) if "Reddit" in s.get("name", "")}
            self.assertEqual(types, {"reddit"}, name)


class JudgeWeightsTest(unittest.TestCase):
    def test_novelty_weight_is_shared_out_when_the_check_is_off(self):
        from engine.pipeline import judge_weights
        w = {"interest_fit": 0.25, "learning_value": 0.25, "novelty": 0.2, "buildability": 0.15,
             "upside": 0.15, "fun": 0.0}
        self.assertEqual(judge_weights({"judge_weights": w, "checks": ["novelty", "fit"]}), w)
        off = judge_weights({"judge_weights": w, "checks": ["fit", "feasibility"]})
        self.assertNotIn("novelty", off)
        self.assertAlmostEqual(sum(off.values()), 1.0)
        # the real case: an idea with these scores totalled 6.00 (below the 6.5 bar) with novelty
        # counted as 0, and clears it once novelty's weight is shared out
        sc = {"interest_fit": 8, "learning_value": 7, "buildability": 8, "upside": 7, "fun": 9}
        self.assertAlmostEqual(sum(sc[k] * v for k, v in off.items()), 7.5)


class ErrorsTest(unittest.TestCase):
    def test_a_timeout_gets_a_plain_message_not_a_traceback(self):
        paths = council()
        self.addCleanup(shutil.rmtree, paths.base, True)

        class Stub:
            def __init__(self, **kw):
                pass

            def go(self):
                raise LLMError("model call failed (generator, exit 0): [agy] print timeout after 10m0s")
        out = io.StringIO()
        a = argparse.Namespace(fake=False, demo=False, plain=True, fresh=False)
        with mock.patch("engine.pipeline.Run", Stub), mock.patch("sys.stdout", new=out):
            self.assertEqual(cli.cmd_run(paths, a), 1)
        self.assertIn("timeout_sec", out.getvalue())
        self.assertIn("pick up where it left off", out.getvalue())

    def test_default_time_limit_is_twenty_minutes(self):
        self.assertEqual(json.loads((config.ENGINE / "defaults.json").read_text())["llm"]["timeout_sec"], 1200)

    def test_cmd_run_catches_errors_during_maybe_rescore(self):
        for exc, code in ((LLMError("rescore failed"), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(exc=type(exc).__name__):
                paths = council()
                self.addCleanup(shutil.rmtree, paths.base, True)

                class Stub:
                    def __init__(self, **kw):
                        pass

                    def go(self):
                        return None

                out = io.StringIO()
                a = argparse.Namespace(fake=False, demo=False, plain=True, fresh=False)
                with mock.patch("engine.pipeline.Run", Stub), \
                        mock.patch("engine.rescore.maybe_rescore", side_effect=exc), \
                        mock.patch("sys.stdout", new=out):
                    self.assertEqual(cli.cmd_run(paths, a), code)

    def test_cmd_run_fake_validates_council_and_cleans_up_temp_dir(self):
        missing = config.Paths(Path(tempfile.mkdtemp(prefix="council-missing-")) / "nope")
        self.addCleanup(shutil.rmtree, missing.base.parent, True)
        a = argparse.Namespace(fake=True, demo=False, plain=True, fresh=False)
        with self.assertRaises(SystemExit):
            cli.cmd_run(missing, a)

        paths = council()
        self.addCleanup(shutil.rmtree, paths.base, True)
        created = []
        real_mkdtemp = tempfile.mkdtemp

        def spy_mkdtemp(*args, **kw):
            d = real_mkdtemp(*args, **kw)
            created.append(Path(d))
            return d

        with mock.patch("tempfile.mkdtemp", side_effect=spy_mkdtemp), quiet():
            rc = cli.cmd_run(paths, a)
        self.assertEqual(rc, 0)
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())

    def test_cmd_check_honors_container_bin_env_state_returncode_and_skips_ping(self):
        import subprocess
        paths = council()
        self.addCleanup(shutil.rmtree, paths.base, True)
        box_state = paths.base / "custom-agy-box"
        (box_state / "signin").mkdir(parents=True)
        (box_state / "signin" / "antigravity-oauth-token").write_text("tok")
        a = argparse.Namespace(ping=True)

        # Non-zero container image ls skips --ping and uses shutil.which result
        fail = subprocess.CompletedProcess(["/opt/bin/container", "image", "ls"], 1, "", "daemon down")
        out = io.StringIO()
        with mock.patch.dict("os.environ", {"AGY_BOX_STATE": str(box_state)}), \
                mock.patch("shutil.which", return_value="/opt/bin/container"), \
                mock.patch("subprocess.run", return_value=fail) as run_mock, \
                mock.patch("engine.llm.LLM") as llm_cls, \
                mock.patch("sys.stdout", new=out):
            rc = cli.cmd_check(paths, a)
        self.assertEqual(rc, 1)
        self.assertEqual(run_mock.call_args[0][0][0], "/opt/bin/container")
        llm_cls.assert_not_called()

        # Built + signed in via AGY_BOX_STATE -> passes and runs ping
        ok = subprocess.CompletedProcess(["/opt/bin/container", "image", "ls"], 0, "council-agy latest\n", "")
        out2 = io.StringIO()
        with mock.patch.dict("os.environ", {"AGY_BOX_STATE": str(box_state)}), \
                mock.patch("shutil.which", return_value="/opt/bin/container"), \
                mock.patch("subprocess.run", return_value=ok), \
                mock.patch("engine.llm.LLM") as llm_cls, \
                mock.patch("sys.stdout", new=out2):
            llm_cls.return_value.text.return_value = "ready"
            rc = cli.cmd_check(paths, a)
        self.assertEqual(rc, 0, out2.getvalue())
        llm_cls.return_value.text.assert_called_once()

        # Missing container tool uses "this machine" (not "this Mac") and skips --ping
        out3 = io.StringIO()
        real_exists = os.path.exists
        with mock.patch.dict("os.environ", {"AGY_BOX_STATE": str(box_state)}), \
                mock.patch("shutil.which", return_value=None), \
                mock.patch("os.path.exists",
                           side_effect=lambda p: False if str(p) == "/usr/local/bin/container" else real_exists(p)), \
                mock.patch("engine.llm.LLM") as llm_cls, \
                mock.patch("sys.stdout", new=out3):
            rc = cli.cmd_check(paths, a)
        self.assertEqual(rc, 1)
        self.assertIn("this machine", out3.getvalue())
        self.assertNotIn("this Mac", out3.getvalue())
        llm_cls.assert_not_called()


if __name__ == "__main__":
    unittest.main()
