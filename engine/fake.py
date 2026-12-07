"""Stand-in AI for plumbing tests: well-formed answers, no AI calls, no network.

It deliberately includes bad ideas (a made-up citation, a too-big first step, a never-pitch
topic, a fake citation from the Critic) so the tests can prove the mechanical checks work.
"""
import json
import re


class FakeLLM:
    def __init__(self, kinds=("project",)):
        self.calls = 0
        self.kinds = list(kinds)
        self.tokens = 0

    def text(self, prompt, deep=False, tag="call", schema=None, search=False):
        self.calls += 1
        if tag == "pitch":
            return ("# Fake pitch\n*A one-sentence summary.*\n\n## What's already out there\n"
                    "- [E1](https://example.com/tutorial) covers part of it.\n")
        return json.dumps(self.json(prompt, deep, tag, schema))

    @staticmethod
    def _step(days=1, cost=10):
        return {"hypothesis": "h", "step": "do a small thing", "measure": "m",
                "worked_if": "a clear threshold", "effort_days": days, "cost": cost}

    def json(self, prompt, deep=False, tag="call", schema=None, search=False):
        self.calls += 1
        k = self.kinds[0]
        if tag == "generator":
            ids = re.findall(r"^\[([^\]]+)\] \(", prompt, re.M)[:4]
            ideas = []
            for n, i in enumerate(ids * 2):
                ideas.append({"kind": k, "title": "Fake idea %d from %s" % (n, i), "source_ref": i,
                              "source_technique": "t", "target_problem": "p",
                              "pitch": "unique words alpha%d beta%d gamma%d" % (n, n, n),
                              "first_step": self._step(days=99 if n == 5 else 1),
                              "search_queries": ["query one here", "query two here"]})
            ideas.append(dict(ideas[0], source_ref="bogus123", title="Bogus citation idea",
                              pitch="other words delta epsilon"))
            ideas.append(dict(ideas[1], title="An idea about spreadsheets at work",
                              pitch="spreadsheets at work zeta omega"))
            ideas.append(dict(ideas[2], title="A power carving sculpture",
                              pitch="power carving kappa lambda"))
            return {"ideas": ideas}
        if tag.startswith("scout") or tag == "websearch":
            return {"posts": [{"title": "Fake post", "url": "https://example.com/p", "summary": "s"}]}
        if tag == "muse":
            groups = re.findall(r"^### Group (\d+)", prompt, re.M)
            return {"ideas": [{"group": int(g), "kind": k, "title": "Muse mash %s" % g, "source_ref": "wrong",
                               "parents": ["p"], "source_technique": "t", "target_problem": "p",
                               "pitch": "muse words zeta%s eta%s theta%s" % (g, g, g),
                               "first_step": self._step(), "search_queries": ["a b c d", "e f g h"]}
                              for g in groups]}
        if tag.startswith("revise"):
            return {"abandon": True, "why": "fake"}
        if tag.startswith("critic"):
            names = re.findall(r"^### check: ([a-z_]+)", prompt, re.M)
            survive = any(s in prompt for s in ("Fake idea 0 ", "Fake idea 1 ", "Muse mash 1"))
            return {"prior_art": [{"ref": "E1", "overlap": 1, "why": "w"},
                                  {"ref": "E99", "overlap": 1, "why": "made up"}],
                    "checks": {n: {"score": 4, "why": "fake"} for n in names},
                    "first_step_clear": True, "never_pitch_violation": False,
                    "killer_objection": "x", "self_deception_risk": "y",
                    "verdict": "survive" if survive else "kill", "verdict_reason": "fake"}
        if tag == "judge":
            ids = re.findall(r'"id": "([^"]+)"', prompt)
            body = prompt.split("## The person", 1)[-1].split("\n## ", 1)[0]
            quote = next((l.strip("-* ").strip() for l in body.splitlines()[1:]
                          if len(l.strip()) > 20 and not l.lstrip().startswith("#")), "")
            return {"scores": [{"id": i, "interest_fit": 9, "profile_quote": quote, "buildability": 8,
                                "upside": 7, "learning_value": 8, "fun": 8, "one_line_case": "c"} for i in ids]}
        return {}
