"""One council run: gather -> generate -> gate -> search -> critique -> revise -> muse -> judge -> pitch.

The AI does the creative and judging work. Plain code does every check that can be done
mechanically, so the agents can't talk their way past them (see engine/rules.py):
  * every idea cites a real input and carries a small first step with a clear "did it work?"
  * near-copies of anything already considered are dropped, and so is the never-pitch list
  * the Critic reasons over real search results, and its citations are checked
  * hard kill rules override a soft Critic
  * a canary (an idea a working Critic must kill) is slipped in blind; if it survives,
    the whole run is flagged untrusted
  * the Judge must quote the profile word for word to claim an idea fits
  * outside text is cleaned and fenced as UNTRUSTED before it reaches any prompt, every AI
    answer must match a strict shape (anything else is thrown away before the ledger),
    and among the profile-reading roles only the Critic may search the web (web scouts and
    the "web" prior-art search also run with search enabled, without the profile; see
    engine/untrusted.py, engine/schemas.py, docs/adr/0001-critic-live-web-search-with-profile.md)
"""
import hashlib
import json
import random
import re
from datetime import datetime
from pathlib import Path

import sources
from sources import search
from sources.http import url_ok

from . import config, notebook, rules, schemas, untrusted
from .llm import LLM, LLMError
from .parallel import parallel_map
from .progress import Progress
from .untrusted import fence

IDEA_FIELDS = ("kind", "title", "source_ref", "source_technique", "target_problem", "pitch", "first_step")
CHECK_NAME_RE = re.compile(r"^[a-z0-9_]+$")


def defang_url(text):
    """Turn http:// and https:// into hxxp:// and hxxps:// so unverified links aren't clickable."""
    return re.sub(r"(?i)\bhttp(s?)://", r"hxxp\1://", str(text or ""))


def render(name, **kw):
    """Fill {placeholders} in roles/<name>.md in one pass (so filled-in text is never re-filled)."""
    s = (config.ROLES / (name + ".md")).read_text()

    def sub(m):
        v = kw.get(m.group(1))
        if v is None:
            return m.group(0)
        return v if isinstance(v, str) else json.dumps(v, indent=1, ensure_ascii=False)
    return re.sub(r"\{([a-z_]+)\}", sub, s)


def fmt_items(items):
    """Fetched items, already cleaned by sources.gather(), shown inside an UNTRUSTED fence."""
    return fence("\n".join("[%s] (%s%s) %s: %s" % (i["id"], i["kind"], ", far field" if i.get("far") else "",
                                                   i["title"], i["summary"]) for i in items),
                 "fetched feed and forum items")


def judge_weights(cfg):
    """The pack's Judge weights, minus novelty when the novelty check is off.

    Novelty's score comes from the Critic's novelty check. With that check off there's no
    score, so it would count as 0 and quietly pull every total down (a 0.2 weight costs up
    to 2 points of 10). Its weight is shared out over the others instead, keeping the same sum."""
    w = dict(cfg.get("judge_weights") or {})
    if "novelty" in w and "novelty" not in cfg.get("checks", []):
        total = sum(w.values())
        w.pop("novelty")
        rest = sum(w.values())
        if rest > 0:
            w = {k: v * total / rest for k, v in w.items()}
    return w


def even_mix(items, n):
    """n items taken in turn from each source (by ID prefix), newest-first order kept."""
    groups = {}
    for i in items:
        groups.setdefault(re.sub(r"[\d.:x-]+$", "", str(i["id"]))[:12] or "?", []).append(i)
    out, lists = [], list(groups.values())
    while len(out) < n and any(lists):
        for lst in lists:
            if lst and len(out) < n:
                out.append(lst.pop(0))
    return out


def fmt_evidence(ev):
    if not ev:
        return "(no results found)"
    return fence("\n".join("%s [%s] %s (%s)\n    %s" % (e["eid"], e["kind"], e["title"], e["url"] or "no link",
                                                         e["summary"]) for e in ev),
                 "search results")


def fmt_json(obj, label):
    """AI-written material (ideas, critiques) re-cleaned and fenced: it was written from outside text."""
    return fence(json.dumps(untrusted.clean_obj(obj), indent=1, ensure_ascii=False), label)


PRIVATE_KEYS = ("evidence", "is_canary", "why_it_must_die", "id", "source_ref", "what_changed",
                "revised_from", "critique", "status", "kill_reason", "bad_citations", "origin",
                "parents", "parent_ids", "group", "scores", "gate_reason")


class Run:
    def __init__(self, paths=None, cfg=None, llm=None, out_dir=None, offline=False, resume=None):
        self.paths = paths or config.Paths()
        self.cfg = cfg or config.load(self.paths)
        self.offline = offline
        self.resumed = resume is not None
        self.profile = self.paths.profile.read_text() if self.paths.profile.exists() else ""
        if not self.profile.strip():
            raise SystemExit("Your profile is empty (%s). Run the setup interview first." % self.paths.profile)
        if resume is not None:
            self.dir = Path(resume)  # pick up an unfinished run in its own folder
        elif out_dir:
            self.dir = Path(out_dir)
        else:
            stamp = datetime.now().strftime("%Y-%m-%d-%H%M")
            self.dir = self.paths.runs / stamp
            n = 2
            while self.dir.exists():  # two runs in the same minute
                self.dir = self.paths.runs / ("%s-%d" % (stamp, n))
                n += 1
        self.dir.mkdir(parents=True, exist_ok=True)
        self.llm = llm or LLM(self.cfg, log_dir=self.dir / "llm", sandbox=self.paths.state / "sandbox")
        # Saved progress: every AI answer, search and link check, so a stopped run can pick
        # up where it left off (engine/progress.py). Its seed keeps the run's random
        # choices the same on a replay.
        self.progress = Progress(self.dir)
        self.progress.wrap_llm(self.llm)
        self.rng = random.Random(self.progress.seed)
        self.log_lines = []
        self.notes = sources.read_notes(self.paths.notes, self.cfg["notes_max_files"])
        self.never = rules.never_pitch(self.profile)
        fs = self.cfg["first_step"]
        self.common = {
            "profile": self.profile,
            "first_step_unit": fs["unit"], "max_days": str(fs["max_days"]),
            "max_cost": str(fs["max_cost"]), "currency": fs.get("currency", ""),
            "kinds": "\n".join("- \"%s\": %s" % kv for kv in self.cfg["kinds"].items()),
            "audience": self.cfg.get("audience", ""),
            "untrusted_notice": untrusted.NOTICE,
        }
        self.discarded = []  # AI answers that failed their shape check: logged, never ledgered

    def log(self, msg):
        line = "%s  %s" % (datetime.now().strftime("%H:%M:%S"), msg)
        print(line, flush=True)
        self.record(line)

    def record(self, line):
        """Keep a log line for the report, and add it to the live log `engine logs` follows."""
        self.log_lines.append(line)
        try:
            with open(self.dir / "run.log", "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def link_ok(self, url):
        """Does this cited link load? Checked live once per run, then remembered."""
        if self.offline:
            return False
        return self.progress.memo("link", url, lambda: url_ok(url))

    def save(self, name, obj):
        (self.dir / name).write_text(json.dumps(obj, indent=2, ensure_ascii=False))

    def discard(self, who, why, obj=None):
        title = obj.get("title") if isinstance(obj, dict) and isinstance(obj.get("title"), str) else ""
        self.discarded.append({"from": who, "why": why, "title": untrusted.clean(title, 120)})
        self.log("discarded an invalid answer from %s: %s" % (who, why))

    def valid_ideas(self, res, who, muse=False):
        """Keep only ideas with exactly the right shape; clean their text and search queries."""
        if isinstance(res, list):
            res = {"ideas": res}
        err = schemas.check(res, schemas.IDEAS_LIST)
        if err:
            self.discard(who, err)
            return []
        shape = schemas.idea(self.cfg["kinds"], muse=muse)
        out = []
        for raw in res["ideas"]:
            err = schemas.check(raw, shape, "idea")
            if err:
                self.discard(who, err, raw)
                continue
            out.append(self.clean_idea(raw, who))
        return out

    def clean_idea(self, raw, who):
        idea = untrusted.clean_obj({k: v for k, v in raw.items() if k != "search_queries"})
        private = self.profile + ("\n" + self.notes if self.notes else "")
        idea["search_queries"] = schemas.clean_queries(raw.get("search_queries"), private, self.log,
                                                       "%s idea %r" % (who, idea.get("title", "")[:40]))
        return idea

    def prior_texts(self):
        return [p["title"] + " " + p.get("pitch", "") for p in notebook.read_jsonl(self.paths.ledger)]

    # 1. gather
    def gather(self):
        saved = self.dir / "digest.json"
        if self.resumed and saved.exists():
            items = json.loads(saved.read_text())
            notes = sources.read_notes(self.paths.notes, self.cfg["notes_max_files"])
            self.notes = notes
            self.log("reusing the %d items gathered before the run stopped" % len(items))
            return items, notes or "(none yet)"
        items = sources.gather(self.cfg, self.llm, self.log, offline=self.offline)
        notes = sources.read_notes(self.paths.notes, self.cfg["notes_max_files"])
        self.notes = notes
        self.log("gathered %d items (%d far field), %d characters of notes" %
                 (len(items), sum(1 for i in items if i.get("far")), len(notes)))
        self.save("digest.json", items)
        return items, notes or "(none yet)"

    # 2. generate
    def generate(self, items, notes):
        items = self.shortlist(items)
        p = render("generator", digest=fmt_items(items), notes=fence(notes, "the person's notes folder"),
                   graveyard=fence(untrusted.clean(notebook.graveyard(self.paths), 20000),
                                   "earlier ideas and why they died"),
                   feedback=fence(untrusted.clean(notebook.feedback_summary(self.paths), 10000),
                                  "recent reactions and notes on pitches"),
                   pack_generator=config.pack_text(self.cfg, "generator.md"),
                   n=str(self.cfg["ideas_per_run"]), **self.common)
        res = self.llm.json(p, deep=True, tag="generator",
                            schema=schemas.to_agy(schemas.ideas(self.cfg["kinds"])))
        ideas = self.valid_ideas(res, "generator")
        self.log("generator pitched %d valid ideas" % len(ideas))
        return ideas

    # 2a. triage: a shortlist for the Generator, so it isn't asked to read everything
    def shortlist(self, items):
        """At most max_items_for_generator items. The fast model picks the near ones that fit
        the person best; far-field items are picked at random on purpose (they're sparks for
        mashups, not matches). Its answer is only a list of IDs, checked in code. If it fails,
        an even split across sources fills the gap."""
        cap = int(self.cfg.get("max_items_for_generator") or 0)
        if not cap or len(items) <= cap:
            return items
        far = [i for i in items if i.get("far")]
        near = [i for i in items if not i.get("far")]
        n_far = min(len(far), cap, max(cap // 6, 3) if far else 0)
        n_near = max(0, min(len(near), cap - n_far))
        picked = []
        if n_near == 0:
            picked = []
        elif n_near < len(near):
            batch_size = 75
            for b, start in enumerate(range(0, len(near), batch_size), 1):
                batch = near[start:start + batch_size]
                k = max(1, round(n_near * len(batch) / len(near)))
                ids = {i["id"] for i in batch}
                try:
                    res = self.llm.json(render("triage", digest=fmt_items(batch), k=str(k), **self.common),
                                        deep=False, tag="triage-%d" % b, schema=schemas.to_agy(schemas.TRIAGE))
                    err = schemas.check(res, schemas.TRIAGE, "triage")
                    if err:
                        raise ValueError(err)
                    got = [x for x in dict.fromkeys(res["ids"]) if x in ids][:k]
                except (LLMError, ValueError) as e:
                    self.log("triage batch %d failed (%s); taking an even mix instead" % (b, e))
                    got = []
                picked += got
                if len(got) < k:
                    picked += [i["id"] for i in even_mix([i for i in batch if i["id"] not in got], k - len(got))]
        else:
            picked = [i["id"] for i in near]
        far_ids = [i["id"] for i in self.rng.sample(far, n_far)] if n_far else []
        keep = set(picked[:n_near]) | set(far_ids)
        short = [i for i in items if i["id"] in keep]
        self.log("triage: the Generator gets %d of %d items (%d far field)" % (len(short), len(items), len(far_ids)))
        self.save("shortlist.json", [i["id"] for i in short])
        return short

    # 3. mechanical gate
    def gate(self, ideas, items, prefix="I"):
        kept, rejected = rules.gate(ideas, {i["id"] for i in items}, self.cfg, self.prior_texts(),
                                    self.never, prefix)
        self.log("gate: %d kept, %d rejected" % (len(kept), len(rejected)))
        return kept, rejected

    # 4+5. prior-art search + Critic, with a canary mixed in blind
    def critique(self, ideas):
        f = config.pack_path(self.cfg["pack"], "canaries.json")
        canaries = json.loads(f.read_text()) if f.exists() else []
        canary = None
        batch = list(ideas)
        if canaries:
            canary = dict(self.rng.choice(canaries))
            canary.update(id="C01", is_canary=True, kind=canary.get("kind") or list(self.cfg["kinds"])[0])
            batch.append(canary)
        self.rng.shuffle(batch)
        # Each idea is judged on its own (search, Critic, link checks), so a few at a time.
        parallel_map(self.critic_one, batch, self.cfg.get("parallel_calls", 3))
        caught = canary is None or canary["status"] == "killed"
        return [b for b in batch if not b.get("is_canary")], canary, caught

    def checks_text(self):
        out = []
        checks_dir = (config.ROLES / "checks").resolve()
        for name in self.cfg["checks"]:
            if not isinstance(name, str) or not CHECK_NAME_RE.match(name):
                raise ValueError("invalid check name: %r" % (name,))
            p = (checks_dir / (name + ".md")).resolve()
            try:
                p.relative_to(checks_dir)
            except ValueError:
                raise ValueError("invalid check name: %r" % (name,))
            if p.parent != checks_dir:
                raise ValueError("invalid check name: %r" % (name,))
            out.append(p.read_text().strip() if p.exists() else "### %s\nScore 0-5." % name)
        return "\n\n".join(out)

    def critic_one(self, idea):
        queries = (idea.get("search_queries") or [])[:3]
        self.log("searching prior art for %s" % idea["id"])
        ev = self.progress.memo("search", "%s|%s" % (idea["id"], json.dumps(queries)), lambda: search.prior_art(
            queries, self.cfg["search"], llm=self.llm, per_query=self.cfg["evidence_per_query"],
            cap=self.cfg["max_evidence_per_idea"], offline=self.offline, tag="websearch-" + idea["id"]))
        idea["evidence"] = ev
        public = {k: v for k, v in idea.items() if k not in PRIVATE_KEYS}
        novelty_on = "novelty" in self.cfg["checks"]
        meaning = ("Results that already do this idea count AGAINST it: this person needs something new."
                   if novelty_on else
                   "Results that already do this idea are NOT a reason to kill it: existing tutorials and "
                   "build logs make a project easier. Use them to judge feasibility, safety, and fit.")
        skeleton = {name: {"score": 0, "why": "one sentence"} for name in self.cfg["checks"]}
        p = render("critic", idea=fmt_json(public, "the idea to judge, written by another AI role"),
                   evidence=fmt_evidence(ev),
                   evidence_meaning=meaning, checks=self.checks_text(), check_skeleton=skeleton,
                   kill_pct=str(int(round(100 * self.cfg["kill_rate"]))),
                   pack_critic=config.pack_text(self.cfg, "critic.md"), **self.common)
        shape = schemas.critic(self.cfg["checks"])
        try:
            # The Critic is the one role allowed to search the web.
            cr = self.llm.json(p, deep=True, tag="critic-" + idea["id"], schema=schemas.to_agy(shape), search=True)
            err = schemas.check(cr, shape, "critique")
            if err:
                self.discard("critic on " + idea["id"], err)
                raise ValueError("invalid critique (%s)" % err)
            cr = self.clean_critique(cr)
        except ValueError as e:
            self.log("critic failed on %s: %s" % (idea["id"], e))
            cr = {"verdict": "kill", "verdict_reason": "critic error: %s" % e}
        idea["critique"] = cr
        rules.enforce(idea, ev, self.cfg, self.link_ok)
        self.log("%s %-8s %s" % (idea["id"], idea["status"].upper(), idea.get("title", "")[:70]))

    @staticmethod
    def clean_critique(cr):
        """Clean the Critic's text. Citations stay usable: an E-number or one plain link."""
        refs = []
        for pa in cr.get("prior_art") or []:
            ref = pa["ref"].strip()
            refs.append(ref if re.fullmatch(r"E\d{1,3}", ref) else untrusted.clean_url(ref) or "invalid link")
        cr = untrusted.clean_obj(cr)
        for pa, ref in zip(cr.get("prior_art") or [], refs):
            pa["ref"] = ref
        return cr

    # 5b. one revision round for the closest calls (bounded: N ideas, one try each)
    def revise(self, judged, items):
        n = self.cfg.get("revisions_per_run", 0)
        if not n:
            return []
        ids = {i["id"] for i in items}

        def closeness(i):
            sc = (i.get("critique") or {}).get("checks") or {}
            vals = [rules.clamp((v or {}).get("score") if isinstance(v, dict) else v, 0, 5) for v in sc.values()]
            return (min(vals) if vals else 0, sum(vals))
        cands = [i for i in judged if i["status"] == "killed" and "already does this" not in i.get("kill_reason", "")
                 and "never-pitch" not in i.get("kill_reason", "") and closeness(i)[0] >= 2]
        cands.sort(key=closeness, reverse=True)
        def one(orig):
            base = {k: orig[k] for k in IDEA_FIELDS if k in orig}
            shape = schemas.revise(self.cfg["kinds"])
            try:
                rev = self.llm.json(render("revise", idea=fmt_json(base, "your original idea"),
                                           critique=fmt_json(orig["critique"], "the Critic's report"),
                                           evidence=fmt_evidence(orig["evidence"]), **self.common),
                                    deep=True, tag="revise-" + orig["id"])
            except ValueError as e:
                self.log("revise failed on %s: %s" % (orig["id"], e))
                return None
            if isinstance(rev, dict) and rev.get("abandon") is True and schemas.check(rev, schemas.ABANDON) is None:
                self.log("%s abandoned on revision: %s" % (orig["id"], untrusted.clean(rev.get("why"), 200)))
                return None
            if isinstance(rev, dict) and rev.get("kind") not in self.cfg["kinds"]:
                rev["kind"] = orig.get("kind")
            err = schemas.check(rev, shape, "revision")
            if err:
                self.discard("revise on " + orig["id"], err, rev)
                return None
            rev = self.clean_idea(rev, "revise")
            rev.update(id=orig["id"] + "r", revised_from=orig["id"], source_ref=orig["source_ref"])
            # Revisions tend to write long quoted queries that find nothing, which lets them
            # face the Critic with no evidence. Keep one of the original's plain queries.
            rev["search_queries"] = (orig.get("search_queries") or [])[:1] + \
                [q.replace('"', "") for q in rev["search_queries"]][:2]
            problem = rules.first_step_problem(rev.get("first_step"), self.cfg)
            if rev["source_ref"] not in ids or len(rev["search_queries"]) < 2 or problem:
                rev["status"], rev["gate_reason"] = "gated", "revision failed checks: %s" % (problem or "citation/queries")
                self.log("%s revision gated: %s" % (orig["id"], rev["gate_reason"]))
                return rev
            self.critic_one(rev)
            return rev
        # Each rewrite is independent, so a few at a time too.
        return [r for r in parallel_map(one, cands[:n], self.cfg.get("parallel_calls", 3)) if r]

    # 5c. Muse: mash small groups of this run's ideas plus a far-field spark into new ideas
    def muse(self, judged, items):
        n_groups = self.cfg.get("muse_groups", 0)
        pool = [i for i in judged if i.get("status") in ("killed", "survived")
                and "never-pitch" not in i.get("kill_reason", "")]
        if not n_groups or len(pool) < 2:
            return [], []
        sparks = [i for i in items if i.get("far")] or [i for i in items if i["kind"] == "web"] or items
        self.rng.shuffle(pool)
        groups, k = [], 0
        while len(groups) < n_groups and k + 2 <= len(pool):
            size = 3 if (len(groups) % 2 and k + 3 <= len(pool)) else 2  # alternate pairs and triplets
            groups.append({"parents": pool[k:k + size], "spark": self.rng.choice(sparks)})
            k += size
        # The group headers and IDs are ours; what's inside each group came from outside
        # text (the spark) or was written from it (the parents), so it goes in a fence.
        txt = []
        for g, grp in enumerate(groups, 1):
            body = []
            for p in grp["parents"]:
                body.append("- Parent: %s [%s]\n  %s\n  Critic: %s" % tuple(untrusted.clean(x, 1500) for x in (
                    p.get("title", ""), p.get("status"), p.get("pitch", ""), p.get("kill_reason") or "survived")))
            sp = grp["spark"]
            body.append("- Spark: %s: %s" % (sp["title"], sp["summary"]))
            txt.append("### Group %d (spark ID: %s)\n%s\n" % (g, sp["id"], fence("\n".join(body), "group %d" % g)))
        try:
            res = self.llm.json(render("muse", groups="\n".join(txt), **self.common),
                                deep=True, tag="muse", schema=schemas.to_agy(schemas.ideas(self.cfg["kinds"], muse=True)))
        except ValueError as e:
            self.log("muse failed: %s" % e)
            return [], []
        ideas = self.valid_ideas(res, "muse", muse=True)
        for idea in ideas:
            try:
                grp = groups[int(idea.get("group", 0)) - 1]
                idea["source_ref"] = grp["spark"]["id"]  # pin the citation to the real spark
                idea["parent_ids"] = [p["id"] for p in grp["parents"]]
            except (ValueError, IndexError, TypeError):
                pass
            idea["origin"] = "muse"
        self.log("muse mashed %d groups into %d ideas" % (len(groups), len(ideas)))
        kept, gated = self.gate(ideas, items, prefix="M")
        for idea in kept:
            self.critic_one(idea)
        return kept, gated

    # 6. judge
    def judge(self, survivors):
        if not survivors:
            return []
        brief = [{"id": s["id"], "kind": s.get("kind"), "title": s["title"], "pitch": s["pitch"],
                  "first_step": s.get("first_step"),
                  "critic": {k: s["critique"].get(k) for k in ("checks", "killer_objection", "self_deception_risk")}}
                 for s in survivors]
        try:
            res = self.llm.json(render("judge", ideas=fmt_json(brief, "surviving ideas and the Critic's reports"),
                                       feedback=fence(untrusted.clean(notebook.feedback_summary(self.paths), 10000),
                                                      "recent reactions and notes on pitches"),
                                       pack_judge=config.pack_text(self.cfg, "judge.md"), **self.common),
                                deep=True, tag="judge", schema=schemas.to_agy(schemas.JUDGE))
        except ValueError as e:
            self.log("judge failed: %s" % e)
            res = {"scores": []}
        if isinstance(res, list):
            res = {"scores": res}
        if not isinstance(res, dict) or not isinstance(res.get("scores"), list):
            self.discard("judge", "answer has no list of scores")
            res = {"scores": []}
        by_id = {}
        for sc in res["scores"]:
            err = schemas.check(sc, schemas.JUDGE_ENTRY, "score")
            if err:
                self.discard("judge", err)
            else:
                by_id[sc["id"]] = untrusted.clean_obj(sc)
        w = judge_weights(self.cfg)
        for s in survivors:
            sc = dict(by_id.get(s["id"], {}))
            fit = rules.clamp(sc.get("interest_fit"))
            sc["quote_verified"] = rules.quote_ok(sc.get("profile_quote"), self.profile)
            if not sc["quote_verified"]:
                fit = min(fit, 3)
            sc["interest_fit"] = fit
            nov = ((s["critique"].get("checks") or {}).get("novelty") or {})
            sc["novelty"] = rules.clamp(nov.get("score") if isinstance(nov, dict) else nov, 0, 5) * 2
            sc["total"] = round(sum(rules.clamp(sc.get(k)) * wt for k, wt in w.items()), 2)
            s["scores"] = sc
        survivors.sort(key=lambda s: s["scores"]["total"], reverse=True)
        for s in survivors:
            self.log("judge %s %.2f %s" % (s["id"], s["scores"]["total"], s["title"][:60]))
        return survivors

    # 7. pitch
    def pitch(self, best, trusted):
        md = self.llm.text(render("pitch", idea=fmt_json({k: best.get(k) for k in IDEA_FIELDS if k != "source_ref"},
                                                         "the idea"),
                                  critique=fmt_json(best["critique"], "the Critic's report"),
                                  scores=fmt_json(best["scores"], "the Judge's scores"),
                                  evidence=fmt_evidence(best["evidence"]), **self.common),
                           deep=True, tag="pitch")
        # The pitch is shown to the person, so only links to this idea's own search results
        # or the Critic's checked citations stay clickable; images and HTML are removed.
        ok_links = {e["url"] for e in best["evidence"] if e.get("url")} | \
            {pa["ref"] for pa in (best["critique"].get("prior_art") or []) if pa.get("verified")}
        md = untrusted.clean_markdown(md, ok_links)
        eids = {e["eid"] for e in best["evidence"]}
        # A cited E-number outside this idea's results can still be a real page the Critic found
        # itself, so check its link before flagging it.
        links = dict(re.findall(r"\[(E\d+)\]\((https?://[^)\s]+)\)", md))
        check = self.link_ok
        bad = sorted(e for e in set(re.findall(r"\[(E\d+)\]", md)) - eids
                     if not (links.get(e) and check(links[e])))
        banner = []
        if not trusted:
            banner.append("> **Untrusted run:** the Critic let a planted bad idea survive this run, "
                          "so treat its judgments with suspicion.")
        if bad:
            banner.append("> **Citation check failed:** %s are neither search results nor working links."
                          % ", ".join(bad))
        banner.append("> Run %s · idea %s · inspired by input `%s` · score %.2f" %
                      (self.dir.name, best["id"], best.get("source_ref"), best["scores"]["total"]))
        return "\n".join(banner) + "\n\n" + md.strip() + "\n"

    # ---------- orchestrate ----------
    def go(self):
        try:
            boxed = getattr(self.llm, "boxed", None)
            self.log("council run: pack %s, %s backend%s" % (self.cfg["pack"], self.cfg["llm"]["backend"],
                     "" if boxed is None else " (in a locked box)" if boxed else " (NOT boxed: runs directly on this machine)"))
            if self.resumed:
                self.log("picking up where it stopped: %d saved AI answers will be reused"
                         % self.progress.saved_count("ai"))
            items, notes = self.gather()
            if not items:
                if not self.resumed:
                    self.progress.close()
                    (self.dir / "progress.db").unlink(missing_ok=True)
                else:
                    self.progress.abandon()
                raise SystemExit("No inputs could be gathered (all sources failed). Nothing to cite, so no run.")
            ideas = self.generate(items, notes)
            kept, gated = self.gate(ideas, items)
            judged, canary, caught = self.critique(kept)
            judged += self.revise(judged, items)
            mused, mgated = self.muse(judged, items)
            judged += mused
            gated += mgated
            if canary:
                self.log("canary (%s): %s" % (canary["title"][:50], "KILLED (good)" if caught
                                              else "SURVIVED (Critic unreliable this run)"))
            survivors = self.judge([i for i in judged if i["status"] == "survived"])
            all_ideas = [i for i in judged if i["status"] != "gated"] + \
                [i for i in judged if i["status"] == "gated"] + gated
            pitch_path, best = None, None
            if survivors and survivors[0]["scores"]["total"] >= self.cfg["pitch_min_score"]:
                best = survivors[0]
                best["status"] = "pitched"
                md = self.pitch(best, caught)
                (self.dir / "pitch.md").write_text(md)
                pitch_path = notebook.write_pitch(self.paths, self.dir.name, md)
                self.log("pitch written: %s" % best["title"])
            else:
                self.log("no idea cleared the pitch bar (%.1f) this run" % self.cfg["pitch_min_score"])
            prior_runs = [f for f in self.paths.runs.glob("*/ideas.json") if f.parent != self.dir] \
                if self.paths.runs.exists() else []
            self.save("ideas.json", all_ideas)
            if canary:
                self.save("canary.json", canary)
            if self.discarded:
                self.save("discarded.json", self.discarded)
            notebook.append_jsonl(self.paths.ledger, notebook.ledger_rows(self.dir.name, all_ideas))
            counts = {}
            for i in all_ideas:
                counts[i["status"]] = counts.get(i["status"], 0) + 1
            self.save("summary.json", {
                "run": self.dir.name, "total": len(all_ideas), "counts": counts,
                "survived": counts.get("survived", 0) + counts.get("pitched", 0),
                "canary_killed": caught, "discarded_invalid": len(self.discarded),
                "pitch": best["title"] if best else None,
                "score": best["scores"]["total"] if best else None, "llm_calls": self.llm.calls})
            self.report(all_ideas, survivors, canary, caught, counts, pitch_path)
            notebook.rebuild(self.paths)
            mark = self.paths.state / "profile-rescored.sha256"
            if not prior_runs and not mark.exists() and self.paths.profile.exists():
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.write_text(hashlib.sha256(self.paths.profile.read_bytes()).hexdigest())
            self.progress.finish()
            return pitch_path
        finally:
            self.progress.close()

    def report(self, all_ideas, survivors, canary, caught, counts, pitch_path):
        L = ["# Council run %s" % self.dir.name, "",
             "**Funnel:** %s · AI calls: %d" % (", ".join("%d %s" % (v, k) for k, v in sorted(counts.items())),
                                               self.llm.calls)]
        if canary:
            L.append("**Canary check:** planted bad idea \"%s\" was %s." % (
                canary["title"], "killed by the Critic (good)" if caught else "NOT killed: Critic unreliable this run"))
        L.append("**Pitch:** %s" % ("[%s](../../pitches/%s)" % (pitch_path.name, pitch_path.name)
                                    if pitch_path else "none cleared the bar"))
        L += ["", "## Survivors (ranked)", ""]
        for s in survivors:
            sc = s["scores"]
            L.append("- **%s** (%.2f): %s  \n  fit %s%s, build %s, upside %s, learning %s, fun %s, novelty %s" % (
                s["title"], sc["total"], sc.get("one_line_case", ""), sc["interest_fit"],
                "" if sc.get("quote_verified") else " (quote unverified)", sc.get("buildability"),
                sc.get("upside"), sc.get("learning_value"), sc.get("fun"), sc["novelty"]))
        muse = [i for i in all_ideas if i.get("origin") == "muse"]
        if muse:
            L += ["", "## Muse mashups", ""]
            for i in muse:
                L.append("- **%s** [%s] from %s + spark `%s`" % (
                    i.get("title"), i.get("status"), " × ".join(i.get("parents") or []) or "?", i.get("source_ref")))
        L += ["", "## Killed", ""]
        for i in all_ideas:
            if i["status"] == "killed":
                extra = " (unverified citations: %s)" % ", ".join(defang_url(c) for c in i["bad_citations"]) \
                    if i.get("bad_citations") else ""
                L.append("- %s%s: %s%s" % (i.get("title"), " [muse]" if i.get("origin") == "muse" else "",
                                           i.get("kill_reason", ""), extra))
        if self.discarded:
            L += ["", "## Thrown away (AI answers in the wrong shape; never saved to the ledger)", ""]
            for d in self.discarded:
                L.append("- from %s%s: %s" % (d["from"], " (%s)" % d["title"] if d["title"] else "", d["why"]))
        L += ["", "## Gated (failed mechanical checks)", ""]
        for i in all_ideas:
            if i["status"] == "gated":
                L.append("- %s: %s" % (i.get("title"), i.get("gate_reason")))
        L += ["", "## Log", "", "```"] + self.log_lines + ["```", ""]
        (self.dir / "report.md").write_text("\n".join(L))
