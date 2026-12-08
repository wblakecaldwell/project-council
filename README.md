# Project Council

A self-hosted team of AI roles that helps you find projects worth doing, for any hobby, skill, field, or career goal. Once a week it hands you **one vetted pitch** with a small, concrete first step and a clear way to tell whether it worked, plus a record of every idea it considered and why it lost.

It runs on your own machine with your own existing AI subscription (Claude Code or Antigravity) and an optional free Reddit app. No separate hosting, council accounts, or paid API keys.

![Live terminal display of Hoot's parliament of six owls evaluating woodworking project ideas mid-run, showing the Critic awake, killed ideas falling off the branch, survivors flying to the Judge, and the canary check caught.](docs/demo-owls.png)

*Watching a run in the terminal (`woodworking` pack). Try the animation locally without AI calls via `python3 -m engine run --fake --demo`.*

## How it works

1. **Profile.** A short interview builds a plain-English profile of you: what excites you, your skill level, tools, time, budget, and what never to pitch.
2. **Sources.** A starter pack picks feeds for your interest (blogs, forums, YouTube, papers, Reddit) plus a couple of far-off fields for mashups, and your own notes folder.
3. **Generator** pitches lots of rough ideas. Each must cite a real input and include a small first step with a clear "did it work?" test.
4. **Gate (plain code)** throws out ideas with made-up citations, oversized or over-budget first steps, near-copies of past ideas, or anything on your never-pitch list.
5. **Prior-Art Search (plain code + optional AI web search)** looks each idea up for real across configured providers (arXiv, Semantic Scholar, GitHub, Hacker News, Wikipedia, and optional AI `"web"` search enabled by default in `engine/defaults.json`), so the Critic argues from actual results, not memory.
6. **Critic** tries to kill each idea using checks tuned to your goal: novelty for research; fit, feasibility, skill stretch and safety for hobbies. Hard rules in code back it up: a low safety score kills an idea even if the Critic liked it.
7. **Muse** mashes this run's ideas (both killed and survived) together with a far-field spark into new ideas, which face the Critic too.
8. **Canary.** A planted bad idea (an unsafe technique, an already-published result) is slipped in blind. If the Critic lets it live, the run is marked untrusted.
9. **Judge** scores survivors against your profile, and must quote your profile word for word to claim an idea fits.
10. **Pitch.** The top idea, if it clears the bar, becomes a one-page pitch in `my-council/pitches/`.

Every idea, killed or not, stays in `my-council/ledger.jsonl`. When your interests change, `rescore` re-judges old survivors against your new profile.

More detail: [docs/how-it-works.md](docs/how-it-works.md).

## Requirements & Platforms

- **Python & AI CLI:** Python 3.12+ (standard library only, no third-party packages) and either [Claude Code](https://claude.com/claude-code) (`claude`) or Antigravity (`agy`). Project Council runs directly from a git checkout (`python3 -m engine ...`—no `pip install` needed; on macOS, if `/usr/bin/python3` is still 3.9, install an isolated Python 3.12+ via [`uv`](https://docs.astral.sh/uv/) (`uv python install 3.12`) or `brew install python` without affecting system Python). Both backends are first-class and run inside a locked **Box** by default.
- **Default Box (recommended):** Apple-silicon macOS (macOS 26+ with Apple's free `container` tool). Start the container runtime and build the box image(s) from `sandbox/`:
  ```bash
  container system start
  container build --target box -t council-claude -f sandbox/claude/Containerfile sandbox
  container build --target box -t council-agy -f sandbox/agy/Containerfile sandbox
  ```
- **Linux / Intel macOS (unboxed opt-in):** Apple `container` is unavailable. You can opt out by setting `"llm": {"box": false}` in `my-council/council.json` by hand. **Security caveat:** without the **Box**, AI calls run directly on the **Host** with no VM, filesystem, or network isolation—only the AI CLI's own tool flags apply. See [SECURITY.md](SECURITY.md) before opting in.
- **Windows:** Unsupported for the entire engine (uses POSIX `fcntl` locking) and scheduled runs.
- **Scheduled runs:** Supported on macOS (`launchd`) and Linux (`cron`).

## 5-minute setup

On an Apple-silicon Mac, the council runs each AI call inside a locked **Box** (a throwaway Linux VM with no shell, no access to your **Host** files, a `boxinit` network wall, and an allowlisting egress proxy that only reaches the AI provider). That stops shell execution, host file reads, and direct network sockets inside the container—though the **Critic** still uses server-side live web search and your unboxed coding assistant on the **Host** reads run outputs afterward (see [SECURITY.md](SECURITY.md) and [GLOSSARY.md](GLOSSARY.md)). The setup interview walks you through it; details in [sandbox/claude/README.md](sandbox/claude/README.md) and [sandbox/agy/README.md](sandbox/agy/README.md).

```bash
git clone https://github.com/wblakecaldwell/project-council.git
cd project-council
```

Then open your AI assistant in this folder and say **"set up my council"**. In Claude Code the skills load automatically; in Antigravity, ask `agy` to follow `skills/claude/council-setup/SKILL.md`. It interviews you, writes your profile, and runs a test.

Prefer not to use an AI for setup? Run the step-by-step wizard in a terminal. It explains every setting in plain words, suggests a value, and shows you the result before saving:

```bash
python3 -m engine setup          # the settings most people change
python3 -m engine setup --all    # every setting
```

It picks the locked box described above by default and tells you the one-time steps it needs.

Or do it all by hand:

```bash
python3 -m engine packs                                      # see the starter packs
python3 -m engine init --pack woodworking                    # creates my-council/ (or add --backend agy)

# Build and sign in your locked Box (Apple-silicon macOS):
container system start
# For Claude:
container build --target box -t council-claude -f sandbox/claude/Containerfile sandbox
claude setup-token && sandbox/claude/claude-boxed --save-token
# Or for Antigravity:
# container build --target box -t council-agy -f sandbox/agy/Containerfile sandbox
# sandbox/agy/agy-boxed --login

# edit my-council/profile.md
python3 -m engine check --ping                               # checks setup, one tiny AI call
python3 -m engine run --fake                                 # plumbing test, no AI calls
python3 -m engine run                                        # a real run, 20-40 minutes
```

## Day to day

| You want to | Say to your assistant | Or run |
|---|---|---|
| Get a pitch now | "run my council" | `python3 -m engine run` |
| React to a pitch | "I tried it and loved it" | `python3 -m engine feedback loved` |
| Ask about a pitch, or change your profile | "answer my council comments" | edit `my-council/profile.md`, then `python3 -m engine rescore` |
| Run weekly | *(set up during onboarding, or run the CLI)* | `python3 -m engine schedule install --every weekly --day sun --time 06:00` |
| Run twice a day | | `python3 -m engine schedule install --every daily --time 07:00,19:00` |
| Stop the schedule | | `python3 -m engine schedule remove` |
| See where things stand | | `python3 -m engine status` |

Your front page is `my-council/NOTEBOOK.md`.

### Watching a run

A run takes 20 to 40 minutes. Started by hand in a terminal, it shows a live panel while it works: the steps (Gather, Generate, Gate, Critic, Revise, Muse, Judge, Pitch) with the current one lit up, Hoot's parliament of 6 owls perched on a branch (Scouts, Generator, Critic, Muse, Judge, and Pitch, plus the Gate between Generator and Critic—the active owl is awake while the rest doze), ideas flying between them as little blobs (bouncing off the gate, falling off the branch as a red ✗ when the Critic kills them, hopping to the Judge when they survive), a running score of ideas killed and survived, and the pitch at the end. Leave the window open until it finishes. A scheduled run needs no window: it runs in the background and logs to your council folder (`.state/schedule.log`). On macOS (`launchd`), if the Mac is asleep at a run time, the run starts when it wakes (if it's off, that time is skipped), and `caffeinate` keeps the Mac awake until the run finishes. On both macOS (`launchd`) and Linux (`cron`), a scheduled run never overlaps one you started by hand, picks up a run that stopped partway, and never pulls new code: new code always runs for the first time with you watching.

To see the display without using any AI, run `python3 -m engine run --fake --demo`. Add `--plain` to any run for plain log lines instead.

To follow a run's log from a second terminal window, hand-started or scheduled:

```bash
python3 -m engine logs          # the steps and verdicts, plus each AI call as it starts and finishes
python3 -m engine logs --ai     # also show each AI answer as it lands
python3 -m engine logs --box    # also show every address the locked box tried to reach
```

Each run's log is saved as `my-council/runs/<date>/run.log`, and every prompt and answer as `llm/*.md` next to it.

### Reddit

Reddit blocks feed readers that aren't signed in, so without a sign-in the council's Reddit sources fall back to AI scouts that search for posts (two fast-model calls per subreddit: top posts of the week and lively debates of the month). To read Reddit directly, for free:

1. Go to https://www.reddit.com/prefs/apps, click "create app", and pick **script**. ("Will only have access to the developer's account" is fine: the council only reads public posts and never acts as you.) Name it `project-council`; for "redirect uri" enter `http://localhost:8080` (required, never used).
2. The ID is the short string under the app's name; the secret is next to "secret". Save them in a private file (don't commit or paste them anywhere), putting your values in place of the placeholders:

```bash
mkdir -p ~/.config/project-council && (umask 077; cat > ~/.config/project-council/reddit.json << 'EOF'
{"client_id": "PUT_ID_HERE", "client_secret": "PUT_SECRET_HERE"}
EOF
)
```

`python3 -m engine check` says whether it's being used. If the API ever fails, the council tries the feeds, then the scout.

### Speed

A run does independent work a few steps at a time: sources are fetched together, and the Critic judges three ideas at once by default (each in its own box). Change `"parallel_calls"` in your council's settings (or with `python3 -m engine setup --all`) to go faster or gentler on your quota. The Generator reads at most 60 of the gathered items (`"max_items_for_generator"`); a quick triage step picks the ones that fit you best.

### Stopping and starting again

You can stop a run any time with Ctrl-C. Everything finished so far is saved, and running `python3 -m engine run` again picks up where it left off: steps already done come back instantly, and only the rest go to the AI. Add `--fresh` to start over. A run that stopped more than three days ago isn't picked up, since its sources would be stale.

If an AI call runs out of time (20 minutes each by default), the run stops with a plain message; give calls longer with `"timeout_sec"` in the `"llm"` part of council.json, or pick a quicker deep model.

## Starter packs

| Pack | For | Critic checks |
|---|---|---|
| `research-ml` | AI/ML research ideas and deep-dive experiments | novelty, feasibility, fit, fresh for you |
| `woodworking` | Hobby woodworking | fit, feasibility, skill stretch, safety, fresh for you |

Adding a pack is plain text, no code: see [docs/writing-a-pack.md](docs/writing-a-pack.md).

## Repo layout

```
engine/      the pipeline, gate, hard kill rules, canaries, ledger, rescore, scheduler (Python, no dependencies)
sources/     one small plug-in per kind of feed (arxiv, hf_papers, hn, reddit, rss/youtube, web scout) and prior-art search
roles/       the role prompts (triage, generator, critic, revise, muse, judge, pitch, scout, profile-template.md) and Critic check menu
packs/       starter packs per interest: settings, sources, extra guidance, canaries, interview questions
sandbox/     locked Box images (claude/, agy/, shared/ network wall & egress proxy) and lockdown tests
skills/      front door: the setup, run, and comments procedures (skills/claude), used by Claude Code and Antigravity
docs/        architecture, pack authoring guide, decisions log, and ADRs
examples/    a made-up sample user
tests/       offline tests: python3 -m unittest discover tests
my-council/  (git-ignored) your profile, notes, ledger, runs, pitches
```

## Cost and privacy

- A run makes roughly 30 to 60 AI calls on your subscription (fewer with a smaller `ideas_per_run`). Use a strong model for deep calls (Generator, Critic, Revise, Muse, Judge, Pitch) and a fast one for quick calls (Triage, web scouts, `"web"` prior-art search, reformatting) with `"llm": {"model_deep": "...", "model_fast": "..."}` in `my-council/council.json`.
  - Claude example: `{"backend": "claude", "model_deep": "opus", "model_fast": "haiku"}` (or `"sonnet"` for deep).
  - Antigravity example: `{"backend": "agy", "model_deep": "gemini-4-carbon-high", "model_fast": "gemini-4-hydrogen-medium"}` (run `agy models` to see current names).
- **Personal Data** (`my-council/`) is git-ignored. `profile.md`, `notes/`, `feedback.jsonl`, and `ledger.jsonl` titles/reasons are sent to your configured AI backend.
- **Privacy disclosures (read before filling in your profile or notes):**
  - **Critic live web search with `profile.md` ([ADR 0001](docs/adr/0001-critic-live-web-search-with-profile.md)):** The **Critic** receives `my-council/profile.md` while server-side live web search is enabled for adaptive fact-checking, so profile details could appear in a Critic search query either organically or via indirect prompt injection.
  - **Residual `search_queries` channel (`profile.md` and `notes/`):** The **Generator** reads `my-council/profile.md`, `my-council/notes/`, and **Untrusted Text** feed items before outputting `search_queries` for **Prior-Art Search**. `sources/search.py` scrubs those queries and drops any query sharing a 4-word n-gram with `profile.md` or `notes/`, which blocks verbatim excerpts but cannot stop short 1–3 word chunks or paraphrases from leaking if prompt-injected. **Do not put secrets, credentials, or sensitive PII in `my-council/profile.md` or `my-council/notes/`.**
  - See [SECURITY.md](SECURITY.md) and [GLOSSARY.md](GLOSSARY.md) for the full threat model and trust boundaries.
- Every prompt and answer is saved in `my-council/runs/<date>/llm/`, so you can see exactly what was sent.

## Contributing & License

Contributions are welcome—see [CONTRIBUTING.md](CONTRIBUTING.md) for standards, tests, and how to add a starter pack. Released under the [MIT License](LICENSE).

## Status

Early. The engine is a generalized copy of a personal research council that has been running for a while; the woodworking pack is new and untested with real users.
