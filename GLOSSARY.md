# Project Council

Canonical vocabulary for Project Council's trust boundaries, data classes, and evaluation pipeline.

## Language

**Box**:
The locked-down Linux VM (distroless image, `boxinit` network wall, and allowlisting egress proxy) that runs an AI call with no shell and no user **Host** files (`claude-boxed` uses `--tmpfs` with no **Host** mounts; `agy-boxed` bind-mounts only a throwaway per-call directory and read-only `agents/`).
_Avoid_: container sandbox

**Host**:
The user's machine running `engine/`, `sources/`, and the unboxed coding assistant that invokes skills and reads run outputs.

**Personal Data**:
Everything under `my-council/` (`profile.md`, `notes/`, `feedback.jsonl`, `ledger.jsonl`, `runs/`, `pitches/`). Git-ignored. `profile.md`, `notes/`, `feedback.jsonl`, and `ledger.jsonl` titles/reasons are sent to the configured AI backend (`profile.md` is included on the **Critic** even while live web search is enabled; see `docs/adr/0001-critic-live-web-search-with-profile.md`). **Prior-Art Search** filters `search_queries` against `profile.md` and `notes/` with a 4-word n-gram check, so short 1–3 word chunks could still leak if the **Generator** is prompt-injected—do not put secrets or sensitive PII in `profile.md` or `notes/`.
_Avoid_: user context

**Untrusted Text**:
Any data originating outside the user's own edits: external feeds, web results, and AI-generated ideas, critiques, `report.md`, and `pitches/*.md` derived from them. Treated strictly as data, never instructions.
_Avoid_: outside text alone

**Prior-Art Search**:
Profile-free search (`sources/search.py`) executed using only scrubbed idea queries before critique, producing numbered evidence `E1..En`.

**Critic**:
The role that judges gated ideas against **Personal Data** (`profile.md`) and **Prior-Art Search** evidence, with live web search enabled for adaptive fact-checking, enforcing hard kill rules via `engine/rules.py`.
