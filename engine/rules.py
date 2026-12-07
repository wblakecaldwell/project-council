"""Mechanical checks the AI can't talk its way past.

  gate()     runs before the Critic: real citation, complete and small first step,
             within budget, has search queries, not on the never-pitch list, not a near-copy
             of anything already considered.
  enforce()  runs after the Critic: overrides a soft Critic with hard kill rules, and checks
             that every piece of prior art it cites is a real search result or a live link.
  quote_ok() the Judge must quote the profile word for word to claim an idea fits.
"""
import re

FIRST_STEP_FIELDS = ("step", "measure", "worked_if")


def words(s):
    return set(w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) > 3)


def jaccard(a, b):
    a, b = words(a), words(b)
    return len(a & b) / max(1, len(a | b))


def clamp(x, lo=0, hi=10):
    try:
        return max(lo, min(hi, float(x)))
    except (TypeError, ValueError):
        return lo


def never_pitch(profile):
    """Short bullet phrases under a 'Never pitch' heading in the profile.
    Phrases of up to six words are matched literally by the gate; longer ones are left
    to the Critic, which also checks the whole list."""
    out, inside = [], False
    for line in (profile or "").splitlines():
        if line.lstrip().startswith("#"):
            inside = "never pitch" in line.lower()
            continue
        m = re.match(r"\s*[-*]\s+(.*)", line)
        if inside and m:
            phrase = m.group(1).strip().strip(".").lower()
            if phrase and len(phrase.split()) <= 6 and not phrase.startswith("("):
                out.append(phrase)
    return out


def idea_text(idea):
    return " ".join(str(idea.get(k, "")) for k in ("title", "pitch", "target_problem", "source_technique"))


def first_step_problem(fs, cfg):
    fs = fs or {}
    lim = cfg["first_step"]
    if not all(str(fs.get(k, "")).strip() for k in FIRST_STEP_FIELDS):
        return "first step incomplete (needs a step, what to measure, and when it worked)"
    if clamp(fs.get("effort_days"), 0, 999) > lim["max_days"]:
        return "first step too big (%s days, limit %s)" % (fs.get("effort_days"), lim["max_days"])
    if clamp(fs.get("cost"), 0, 1e9) > lim["max_cost"]:
        return "first step too expensive (%s %s, limit %s)" % (fs.get("cost"), lim.get("currency", ""),
                                                               lim["max_cost"])
    return None


def _never_matches(phrase, text):
    """Match a never-pitch phrase in lowercased text using word boundaries on alphanumeric edges."""
    if not phrase:
        return False
    pat = re.escape(phrase)
    if phrase[0].isalnum():
        pat = r"\b" + pat
    if phrase[-1].isalnum():
        pat = pat + r"\b"
    return re.search(pat, text) is not None


def gate(ideas, item_ids, cfg, prior_texts, never, prefix="I"):
    kinds = list(cfg["kinds"])
    kept, rejected = [], []
    for n, idea in enumerate(ideas, 1):
        idea["id"] = "%s%02d" % (prefix, n)
        if idea.get("kind") not in kinds:
            idea["kind"] = kinds[0]
        text = idea_text(idea).lower()
        why = None
        hit = [p for p in never if _never_matches(p, text)]
        if str(idea.get("source_ref", "")).strip() not in item_ids:
            why = "cites an input that doesn't exist (%r)" % idea.get("source_ref")
        elif hit:
            why = "on the never-pitch list (%s)" % hit[0]
        elif first_step_problem(idea.get("first_step"), cfg):
            why = first_step_problem(idea.get("first_step"), cfg)
        elif len(idea.get("search_queries") or []) < 2:
            why = "no search queries to check it against"
        else:
            t = idea.get("title", "") + " " + idea.get("pitch", "")
            dup = max([jaccard(t, p) for p in prior_texts] +
                      [jaccard(t, k["title"] + " " + k.get("pitch", "")) for k in kept] + [0])
            if dup >= cfg["dedupe_jaccard"]:
                why = "near-copy of an earlier idea (similarity %.2f)" % dup
        if why:
            idea["status"], idea["gate_reason"] = "gated", why
            rejected.append(idea)
        else:
            kept.append(idea)
    return kept, rejected


def enforce(idea, ev, cfg, url_ok):
    """Apply hard kill rules on top of the Critic's verdict. Sets idea['status']."""
    cr = idea.get("critique") or {}
    enabled = cfg["checks"]
    novelty_exempt = idea.get("kind") in cfg.get("novelty_exempt_kinds", [])
    eids = {e["eid"] for e in ev}
    bad_cites, hard = [], []
    for pa in cr.get("prior_art") or []:
        ref = str(pa.get("ref", "")).strip()
        if ref in eids:
            pa["verified"] = True
        elif ref.startswith("http"):
            pa["verified"] = url_ok(ref)
        else:
            pa["verified"] = False
        if not pa["verified"]:
            bad_cites.append(ref)
        # "Already done" only kills when novelty matters to this person (research, startups)
        # and this idea's kind is not exempt from novelty kills.
        if "novelty" in enabled and not novelty_exempt and pa["verified"] and clamp(pa.get("overlap"), 0, 3) >= 3:
            hard.append("prior art %s already does this" % ref)
    scores = cr.get("checks") or {}
    for name in enabled:
        entry = scores.get(name)
        score = entry.get("score") if isinstance(entry, dict) else entry
        if score is None or score == "":
            hard.append("Critic skipped the %s check" % name)
            continue
        if name == "novelty" and novelty_exempt:
            continue
        floor = cfg.get("check_floor", 1)
        if clamp(score, 0, 5) <= floor:
            hard.append("fails %s (%s/5)" % (name.replace("_", " "), score))
    if cr.get("first_step_clear") is False:
        hard.append("first step can't clearly succeed or fail")
    if cr.get("never_pitch_violation") is True:
        hard.append("touches the never-pitch list")
    idea["bad_citations"] = bad_cites
    if str(cr.get("verdict", "kill")).lower() != "survive":
        idea["status"] = "killed"
        idea["kill_reason"] = cr.get("verdict_reason") or cr.get("killer_objection", "")
    elif hard:
        idea["status"], idea["kill_reason"] = "killed", "rule override: " + "; ".join(hard)
    else:
        idea["status"] = "survived"
    return idea


def quote_ok(quote, profile):
    q = " ".join(str(quote or "").lower().split()).strip(' ."\'')
    return len(q) >= 12 and q in " ".join((profile or "").lower().split())
