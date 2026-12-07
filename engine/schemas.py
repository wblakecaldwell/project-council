"""Strict shapes for every AI answer, checked in plain code.

The AI is asked for these shapes (and agy enforces them while answering), but nothing it
returns is trusted until check() passes. Anything that fails is thrown away before it can
reach the ledger, the report, or another role's prompt. This is a small JSON-schema subset
(type, required, properties, extra keys, enum, lengths, number ranges) so the engine still
needs nothing beyond the Python standard library.

search_query_problem() checks the web searches the Generator and Muse write for the Critic:
they go to public search engines, so they must be short, plain, and say nothing about the
person.
"""
import re

from . import untrusted


def S(n):
    return {"type": "string", "maxLength": n}


def NUM(lo, hi):
    return {"type": "number", "minimum": lo, "maximum": hi}


def OBJ(props, required=(), extra=False):
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": extra}


def ARR(item, lo=0, hi=50):
    return {"type": "array", "items": item, "minItems": lo, "maxItems": hi}


def check(value, schema, path="answer"):
    """Return None if value fits schema, else a short description of the first problem."""
    t = schema.get("type")
    if t == "object":
        if not isinstance(value, dict):
            return "%s should be an object" % path
        for k in schema.get("required", []):
            if k not in value:
                return "%s is missing %s" % (path, k)
        props = schema.get("properties", {})
        for k, v in value.items():
            if k in props:
                err = check(v, props[k], "%s.%s" % (path, k))
                if err:
                    return err
            elif not schema.get("additionalProperties", True):
                return "%s has an unexpected field %r" % (path, str(k)[:40])
        return None
    if t == "array":
        if not isinstance(value, list):
            return "%s should be a list" % path
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", 10 ** 6):
            return "%s has %d items (allowed %s to %s)" % (path, len(value), schema.get("minItems", 0),
                                                           schema.get("maxItems", "any"))
        for i, v in enumerate(value):
            err = check(v, schema.get("items", {}), "%s[%d]" % (path, i))
            if err:
                return err
        return None
    if t == "string":
        if not isinstance(value, str):
            return "%s should be text" % path
        if len(value) > schema.get("maxLength", 10 ** 6):
            return "%s is too long (%d characters)" % (path, len(value))
        if "enum" in schema and value not in schema["enum"]:
            return "%s is %r, not one of %s" % (path, value[:40], ", ".join(schema["enum"]))
        return None
    if t == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            return "%s should be a number" % path
        if not schema.get("minimum", -1e18) <= value <= schema.get("maximum", 1e18):
            return "%s is %s (allowed %s to %s)" % (path, value, schema.get("minimum"), schema.get("maximum"))
        return None
    if t == "boolean":
        return None if isinstance(value, bool) else "%s should be true or false" % path
    return None


def to_agy(schema):
    """The same shape in the form agy's --json-schema expects (it ignores our length caps)."""
    out = {k: v for k, v in schema.items() if k in ("type", "required", "enum")}
    if "properties" in schema:
        out["properties"] = {k: to_agy(v) for k, v in schema["properties"].items()}
    if "items" in schema:
        out["items"] = to_agy(schema["items"])
    return out


# ---------- role shapes ----------

def first_step():
    return OBJ({"hypothesis": S(600), "step": S(1200), "measure": S(600), "worked_if": S(600),
                "effort_days": NUM(0, 3650), "cost": NUM(0, 1e9)},
               required=("step", "measure", "worked_if", "effort_days", "cost"))


def idea(kinds, muse=False, revise=False):
    props = {"kind": dict(S(40), enum=list(kinds)), "title": S(200), "source_ref": S(80),
             "source_technique": S(600), "target_problem": S(600), "pitch": S(2000),
             "first_step": first_step(), "search_queries": ARR(S(300), 0, 8)}
    req = ["kind", "title", "source_ref", "source_technique", "target_problem", "pitch",
           "first_step", "search_queries"]
    if muse:
        props.update(group=NUM(1, 100), parents=ARR(S(200), 0, 5))
        req += ["group", "parents"]
    if revise:
        props.update(what_changed=S(600))
    return OBJ(props, required=req)


def ideas(kinds, muse=False):
    """The full shape, for agy to enforce while it answers."""
    return OBJ({"ideas": ARR(idea(kinds, muse), 0, 60)}, required=("ideas",))


# In code, ideas are checked one by one so one bad idea doesn't sink the rest;
# the wrapper only has to hold a list.
IDEAS_LIST = OBJ({"ideas": ARR({}, 0, 60)}, required=("ideas",))


def revise(kinds):
    return idea(kinds, revise=True)


ABANDON = OBJ({"abandon": {"type": "boolean"}, "why": S(600)}, required=("abandon",))


def critic(checks):
    score = OBJ({"score": NUM(0, 5), "why": S(600)}, required=("score",))
    return OBJ({
        "prior_art": ARR(OBJ({"ref": S(400), "overlap": NUM(0, 3), "why": S(600)}, required=("ref", "overlap")),
                         0, 30),
        "checks": OBJ({c: score for c in checks}, required=checks),
        "first_step_clear": {"type": "boolean"}, "first_step_fix": S(800),
        "never_pitch_violation": {"type": "boolean"}, "self_deception_risk": S(600),
        "killer_objection": S(600), "verdict": dict(S(10), enum=["kill", "survive"]),
        "verdict_reason": S(600)},
        required=("checks", "first_step_clear", "never_pitch_violation", "verdict", "verdict_reason"))


JUDGE_ENTRY = OBJ({"id": S(60), "interest_fit": NUM(0, 10), "profile_quote": S(600),
                   "buildability": NUM(0, 10), "upside": NUM(0, 10), "learning_value": NUM(0, 10),
                   "fun": NUM(0, 10), "one_line_case": S(400)},
                  required=("id", "interest_fit", "profile_quote", "buildability", "upside",
                            "learning_value", "fun"))
JUDGE = OBJ({"scores": ARR(JUDGE_ENTRY, 0, 60)}, required=("scores",))

TRIAGE = OBJ({"ids": ARR(S(40), 0, 120)}, required=("ids",))

POSTS = OBJ({"posts": ARR(OBJ({"title": S(400), "url": S(500), "summary": S(1500)},
                              required=("title", "url", "summary")), 0, 40)}, required=("posts",))


# ---------- search queries ----------

_OPERATOR = re.compile(r"(?i)\b(site|inurl|intitle|intext|filetype|ext|cache|related|link|info):")
_QUERY_CHARS = re.compile(r"^[\w \-'\".,:&+/?()#]+$")


def _ngrams(text, n=4):
    w = re.findall(r"[a-z0-9]+", (text or "").lower())
    return {" ".join(w[i:i + n]) for i in range(len(w) - n + 1)}


def search_query_problem(q, profile="", notes=""):
    """None if q is a fair skeptic's search, else why not. Profile and notes text must never leak."""
    if not isinstance(q, str):
        return "not text"
    s = " ".join(q.split())
    if not s:
        return "empty"
    if len(s) > 120:
        return "longer than 120 characters"
    words = s.split()
    if not 2 <= len(words) <= 14:
        return "should be 2 to 14 words"
    if untrusted.clean(s, 200, keep_urls=True) != s or not _QUERY_CHARS.match(s):
        return "has hidden or unusual characters"
    if untrusted.clean(s, 200) != s or "@" in s:
        return "contains a link or address"
    if _OPERATOR.search(s):
        return "uses a search operator"
    if re.search(r"\d{6,}", s):
        return "contains a long number"
    private = "\n".join(t for t in (profile, notes) if t)
    if private and _ngrams(s) & _ngrams(private):
        return "repeats wording from the person's profile or notes"
    return None


def clean_queries(qs, profile="", log=None, who="idea", notes=""):
    """Keep the good queries, drop the rest (and say why)."""
    out = []
    for q in (qs if isinstance(qs, list) else []):
        why = search_query_problem(q, profile, notes=notes)
        if why:
            if log:
                log("dropped a search query from %s: %s" % (who, why))
        else:
            out.append(" ".join(q.split()))
    return out
