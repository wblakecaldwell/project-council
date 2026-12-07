"""Where things live, and how the settings are put together.

Settings come from three layers, later ones winning:
  1. engine/defaults.json          (sane defaults for everyone)
  2. packs/<pack>/pack.json        (the starter pack for an interest)
  3. my-council/council.json       (this person's own choices)

All personal files live in one folder, my-council/ by default (git-ignored). Set the
PROJECT_COUNCIL_DIR environment variable to keep it somewhere else.
"""
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE = ROOT / "engine"
ROLES = ROOT / "roles"
PACKS = ROOT / "packs"

PACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
# Map-valued settings replaced whole across layers (not deep-merged key by key).
REPLACE_MAPS = frozenset({"kinds", "judge_weights"})
# Safe top-level keys a starter pack's pack.json may set (never "llm").
SAFE_PACK_KEYS = frozenset({
    "name", "description", "audience",
    "ideas_per_run", "max_items_for_generator", "parallel_calls",
    "muse_groups", "revisions_per_run", "pitch_min_score",
    "dedupe_jaccard", "evidence_per_query", "max_evidence_per_idea",
    "notes_max_files", "kill_rate", "checks", "check_floor",
    "kinds", "novelty_exempt_kinds", "search", "sources",
    "far_sources", "first_step", "judge_weights",
})


def council_dir():
    return Path(os.environ.get("PROJECT_COUNCIL_DIR") or (ROOT / "my-council")).expanduser()


class Paths:
    """Every file the engine reads or writes for one person."""

    def __init__(self, base=None):
        self.base = (Path(base).expanduser() if base else council_dir()).resolve()
        self.council = self.base / "council.json"
        self.profile = self.base / "profile.md"
        self.notes = self.base / "notes"
        self.runs = self.base / "runs"
        self.pitches = self.base / "pitches"
        self.rescores = self.base / "rescores"
        self.ledger = self.base / "ledger.jsonl"
        self.feedback = self.base / "feedback.jsonl"
        self.notebook = self.base / "NOTEBOOK.md"
        self.state = self.base / ".state"


def merge(a, b):
    """Deep-merge dict b over dict a. Lists, plain values, and map-valued replacement
    settings (kinds, judge_weights) are replaced whole, not merged key by key."""
    out = dict(a)
    for k, v in (b or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in REPLACE_MAPS:
            out[k] = merge(out[k], v)
        else:
            out[k] = dict(v) if isinstance(v, dict) else v
    return out


def _pack_dir(name):
    """Validate a pack name and return its resolved folder inside PACKS."""
    if not isinstance(name, str) or not PACK_NAME_RE.match(name):
        raise SystemExit("Invalid starter pack name %r. Available: %s" % (name, ", ".join(list_packs())))
    packs_root = PACKS.resolve()
    d = (packs_root / name).resolve()
    try:
        d.relative_to(packs_root)
    except ValueError:
        raise SystemExit("Invalid starter pack name %r. Available: %s" % (name, ", ".join(list_packs())))
    if d.parent != packs_root:
        raise SystemExit("Invalid starter pack name %r. Available: %s" % (name, ", ".join(list_packs())))
    return d


def pack_path(pack_name, filename):
    """Resolve a single file inside packs/<pack_name>/, refusing path traversal."""
    d = _pack_dir(pack_name)
    if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise ValueError("invalid pack file name: %r" % (filename,))
    p = (d / filename).resolve()
    try:
        p.relative_to(d)
    except ValueError:
        raise ValueError("pack file escapes pack directory: %r" % (filename,))
    if p.parent != d:
        raise ValueError("pack file escapes pack directory: %r" % (filename,))
    return p


def list_packs():
    return sorted(p.name for p in PACKS.iterdir()
                  if p.is_dir() and PACK_NAME_RE.match(p.name) and (p / "pack.json").exists())


def load_pack(name):
    d = _pack_dir(name)
    f = (d / "pack.json").resolve()
    try:
        f.relative_to(d)
    except ValueError:
        raise SystemExit("Invalid starter pack path for %r." % (name,))
    if not f.exists():
        raise SystemExit("No starter pack named %r. Available: %s" % (name, ", ".join(list_packs())))
    data = json.loads(f.read_text())
    if not isinstance(data, dict):
        raise SystemExit("Starter pack %r must be a JSON object." % (name,))
    if "llm" in data:
        raise SystemExit("Starter pack %r may not set 'llm'." % (name,))
    return {k: v for k, v in data.items() if k in SAFE_PACK_KEYS}


def load(paths):
    if not paths.council.exists():
        raise SystemExit("No council found at %s.\nStart one with: python3 -m engine init --pack <pack>"
                         % paths.base)
    council = json.loads(paths.council.read_text())
    cfg = json.loads((ENGINE / "defaults.json").read_text())
    cfg = merge(cfg, load_pack(council.get("pack")))
    cfg = merge(cfg, council.get("settings") or {})
    cfg["llm"] = merge(cfg.get("llm", {}), council.get("llm") or {})
    cfg["pack"] = council.get("pack")
    return cfg


def pack_text(cfg, name):
    """Optional plain-text guidance a pack can add to a role (e.g. packs/woodworking/critic.md)."""
    p = pack_path(cfg.get("pack"), name)
    return p.read_text().strip() if p.exists() else ""
