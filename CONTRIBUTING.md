# Contributing to Project Council

Thanks for helping improve Project Council. Contributions—bug fixes, new starter packs, documentation improvements, and hardening—are welcome.

## Repo Layout

```text
engine/      pipeline, gate, hard kill rules, canaries, ledger, rescore, scheduler
sources/     feed adapters (arxiv, hn, rss/youtube, reddit, hf_papers, web scout), HTTP guards, Prior-Art Search
roles/       shared role prompts (triage, generator, critic, revise, muse, judge, pitch, scout, profile-template.md) and Critic check definitions
packs/       starter packs (settings, sources, extra guidance, canaries, interview questions)
sandbox/     locked Box images, boxinit network wall, allowlisting egress proxy, and lockdown tests
skills/      canonical assistant skills (skills/claude/) used by Claude Code and Antigravity
docs/        architecture, decisions log, ADRs, and pack authoring guide
tests/       offline unit tests
```

Never commit `my-council/`, personal credentials, or run artifacts.

## Standards and Rules

- **Python 3.12+, standard library only.** Keep `engine/` and `sources/` free of third-party Python dependencies so anyone with Python 3.12+ can run the project without a package install.
- **Run tests before committing:**
  ```bash
  python3 -m unittest discover tests
  ```
- **Never weaken honesty or prompt-injection defenses.** Do not relax citation checks, gate rules, hard kill rules (`engine/rules.py`), canaries, profile-quote verification, `engine/untrusted.py` cleaning/fencing, `engine/schemas.py` validation, `sources/http.py` SSRF guards, or **Box** isolation to make a run "work." Review [SECURITY.md](SECURITY.md) before touching trust boundaries.
- **Use canonical terminology.** Follow [GLOSSARY.md](GLOSSARY.md) in code comments, docs, and skills.
- **Document decisions:**
  - Add a brief dated entry to [docs/decisions.md](docs/decisions.md) when changing how the council works.
  - Add a short ADR in `docs/adr/` for hard-to-reverse architectural or security trade-offs.

## Adding a Starter Pack

Starter packs are plain text (JSON and Markdown) and require no engine code. See [docs/writing-a-pack.md](docs/writing-a-pack.md) for the step-by-step guide.
