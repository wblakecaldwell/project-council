# Rules for AI assistants working in this repo

Applies to Claude, Gemini, Antigravity, and anything else running here.

## What lives where
- `engine/`, `sources/`: code. It enforces the honesty rules (citations, gate, hard kill rules, canaries, quote check) and the prompt-injection defences (**Untrusted Text** cleaned and fenced, strict answer shapes, web search enabled only for the **Critic**, Gather web scouts, and `"web"` **Prior-Art Search**). Don't weaken these to make a run "work".
- `roles/`, `packs/`: plain-text content shared by everyone who uses this repo.
- `skills/`: the front door. `skills/claude/*/SKILL.md` are the canonical procedures (used by Claude Code via `.claude/skills` and by Antigravity).
- `my-council/`: the user's personal files. Git-ignored. Never commit it, never copy it elsewhere.

## Default behavior
- When the user asks to set up, run, or answer comments on their council, follow the matching skill.
- Personal changes (profile, settings, sources) go in `my-council/`. Only edit `engine/`, `roles/`, or `packs/` when the user explicitly asks to change the shared project.
- Don't make up facts about runs. Quote `my-council/runs/*/report.md` or `ideas.json`, or say you don't know.
- Never put anything from `my-council/profile.md` or `my-council/notes/` into **Prior-Art Search**, URLs, or commits (see `GLOSSARY.md` and `docs/adr/0001-critic-live-web-search-with-profile.md` for the **Critic** live-search boundary).
- Explain results in plain English; the user may not read code.

## Changing the shared project
- Run `python3 -m unittest discover tests` before committing.
- Log decisions about how the council works in `docs/decisions.md` (and `docs/adr/` for hard-to-reverse trade-offs).
