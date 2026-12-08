# Security Policy

Project Council ingests **Untrusted Text** from external feeds and web search results and passes it through AI roles alongside parts of your **Personal Data**. This document explains what is protected, what is not, and how to report vulnerabilities. Terminology matches [GLOSSARY.md](GLOSSARY.md).

## Threat Model

### What the Box protects

By default (`"llm": {"box": true}`), each AI call runs in a fresh **Box** (`sandbox/claude/`, `sandbox/agy/`, sharing `sandbox/shared/`):

- **No shell or user Host files:** Distroless Linux VM per call with no shell binary. `claude-boxed` uses `--tmpfs` with no **Host** filesystem mounts at all; `agy-boxed` bind-mounts only a throwaway per-call **Host** directory (holding the short-lived login copy, deleted after the call, with symlink-safe **Host** handling) plus a read-only `agents/` directory.
- **Network wall and egress allowlist:** `boxinit` removes IPv6, restricts routing to the allowlisting egress proxy, and drops privileges to non-root (failing closed if setup fails). The egress proxy only forwards traffic to the configured AI provider's endpoints and rejects private/loopback/link-local IP resolutions.
- **Per-backend tool lockouts:** Web search and other tools are disabled in each AI CLI's own tool configuration for every role except the **Critic**, Gather web scouts, and `"web"` **Prior-Art Search**; tool-use post-checks run on both backends (`claude` and `agy`), and responses that report disallowed tool use are discarded.

### What Host guards protect

Code on the **Host** enforces layered defenses around every run:

- **Cleaning and fencing (`engine/untrusted.py`):** External feeds, search results, notes, and AI-generated ideas/critiques are stripped of HTML, hidden elements, invisible/bidi characters, and links, capped in length, and wrapped in random-tag `<<<UNTRUSTED ...>>>` fences.
- **Strict output schemas and Markdown sanitization (`engine/schemas.py`, `engine/untrusted.py`):** Structured stages (Triage, Generator, Revise, Muse, Critic, Judge, Scouts) must match a closed JSON schema; malformed outputs are discarded, and an invalid **Critic** response counts as a kill. The final Pitch stage produces freeform Markdown sanitized by `untrusted.clean_markdown()`, which strips HTML, hidden blocks, invisible characters, images, and unverified links.
- **Scrubbed Prior-Art Search (`engine/schemas.py`, `engine/pipeline.py`):** Before `sources/search.py` sends queries to external search providers, `Run.clean_idea()` runs them through `clean_queries()` / `search_query_problem()` to scrub them and check against both `my-council/profile.md` and `my-council/notes/` using a 4-word n-gram overlap filter (see boundary #2 below for the residual channel).
- **SSRF and HTTP guards (`sources/http.py`):** Feed fetches and **Host** checks of Critic-cited URLs (`url_ok()`) reject non-HTTP(S) schemes, private/loopback/link-local/reserved IPs, unsafe redirects, and oversized responses.

### Known boundaries (what the Box does NOT stop)

1. **Critic live web search with `profile.md` ([ADR 0001](docs/adr/0001-critic-live-web-search-with-profile.md)):** The **Critic** receives `my-council/profile.md` AND has server-side live web search enabled (`search=True`) for adaptive fact-checking. Either organically or via indirect prompt injection in **Untrusted Text**, text from `profile.md` could be included in a Critic search query. The **Box** blocks shell execution, **Host** file reads, and direct container sockets; it does not stop server-side web search executed by the AI provider when enabled for that call.
2. **Residual `search_queries` channel from `profile.md` and `notes/`:** The **Generator**, **Revise**, and **Muse** roles see `my-council/profile.md` (and, for **Generator**, `my-council/notes/`) alongside **Untrusted Text**, and output `search_queries` that are later sent to external **Prior-Art Search** providers. `engine/pipeline.py` (`Run.clean_idea()`) runs all of them through `engine/schemas.py` (`clean_queries()` / `search_query_problem()`) to scrub those queries (plain words, no URLs/operators, and drops any query sharing a 4-word n-gram with `profile.md` or `notes/`), which blocks verbatim excerpts but does not prevent short 1–3 word chunks or paraphrased terms from leaking if prompt-injected. **Do not store secrets, credentials, or sensitive PII in `my-council/profile.md` or `my-council/notes/`.**
3. **Unboxed Host coding assistant reading run outputs:** Files written by a run—`report.md`, `ideas.json`, `ledger.jsonl`, `NOTEBOOK.md`, `digest.json`, `discarded.json`, `llm/*.md`, and `pitches/*.md`—are derived from external feeds and AI outputs and remain **Untrusted Text**. When your unboxed coding assistant on the **Host** reads them (for example via the `council-run` or `council-comments` skills), the **Box** is no longer in the loop. Your assistant must treat those files strictly as data and never run commands, fetch URLs, or edit files based on instructions embedded inside them.
4. **Output quality manipulation:** Indirect prompt injection can still try to steer a model into pitching or praising a weak idea. Hard kill rules (`engine/rules.py`), strict schemas, profile-quote verification, and blind canaries mitigate this rather than making manipulation impossible.
5. **Credentials on the Host:** `my-council/` is git-ignored. Optional Reddit credentials live outside the repo in `~/.config/project-council/reddit.json` (mode `600`). Claude's `setup-token` is longer-lived (roughly a year) than Antigravity's short-lived per-call login copy.

More pipeline detail: [docs/how-it-works.md](docs/how-it-works.md).

## Supported Environments

| Environment | Box support | Notes |
|---|---|---|
| Apple-silicon macOS (macOS 26+ with Apple `container`) | Supported (default) | Recommended setup. Image build details in [sandbox/claude/README.md](sandbox/claude/README.md) and [sandbox/agy/README.md](sandbox/agy/README.md). |
| Linux / Intel macOS | Unsupported (`"box": false` opt-in only) | Opting into `"llm": {"box": false}` in `my-council/council.json` runs AI calls directly on the **Host** with no VM, filesystem, or network isolation—only the AI CLI's own tool flags apply. |
| Windows | Unsupported | Not supported for the engine (uses POSIX `fcntl` locking) or scheduled runs. |
| Scheduled runs | macOS (`launchd`), Linux (`cron`) | Scheduled runs never pull new code automatically. |

## Reporting a Vulnerability

Please report security vulnerabilities privately using [GitHub Security Advisories](https://github.com/wblakecaldwell/project-council/security/advisories/new) on `wblakecaldwell/project-council`.

- Do **not** open a public issue or pull request for an undisclosed vulnerability.
- Include clear reproduction steps, affected files or components, and the security impact if known.
- If a fix requires changing trust boundaries, expect it to update this document, [GLOSSARY.md](GLOSSARY.md), and `docs/adr/` alongside code and tests.
