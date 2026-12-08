---
name: council-setup
description: Set up a Project Council for the user. Runs a friendly 10-minute onboarding interview, picks a starter pack, writes their profile and settings, and checks everything works. Use when the user says "set up my council", "start a council", "onboard me", or wants to change their profile from scratch.
---

# Set up my council

You are helping someone set up their own Project Council: a team of AI roles that pitches them about one vetted project idea a week. Everything stays on their machine in `my-council/` (git-ignored). Work from the repo root.

## 1. Pick a pack and an AI
- Run `python3 -m engine packs` and tell them the options in one line each. Ask which is closest to what they want. If none fits, pick the closest and say they can tune it later (or write a pack: `docs/writing-a-pack.md`).
- Ask which AI they want the council to use: Claude (their Claude subscription) or Antigravity (their Google Antigravity sign-in). Default to the one you are running in.
- If they'd rather not do the setup through you, they can run `python3 -m engine setup` in a terminal instead: a plain question-and-answer wizard (no AI) that covers every setting, the box, models, sources, schedule and a basic profile.
- Run `python3 -m engine init --pack <pack> --backend <backend>`. It never overwrites an existing council; if one exists, ask whether they want to update the profile instead.
- Both Claude and Antigravity run inside a locked box by default (see `sandbox/claude/README.md` or `sandbox/agy/README.md`): every AI call gets a fresh throwaway container with no shell, no access to their files, and a network filter that only reaches the AI company. Explain that in one sentence. Then set it up with them:
  - It needs Apple's `container` tool (macOS on Apple silicon). If it's missing, show them the install step from the box's README and ask before installing anything. If their machine can't run it, set `"llm": {"box": false}` and tell them plainly that the AI then runs directly on their machine, with only its own tool settings as protection.
  - Build the box: `container build --target box -t council-claude -f sandbox/claude/Containerfile sandbox` (Claude) or `container build --target box -t council-agy -f sandbox/agy/Containerfile sandbox` (Antigravity).
  - Sign the box in. Claude: they run `claude setup-token` (it opens their browser and prints a token), then `sandbox/claude/claude-boxed --save-token` and paste it. Antigravity: they run `sandbox/agy/agy-boxed --login`. These are their sign-ins: have them type the commands themselves (offer the exact line), and never ask them to paste a token into this chat.

## 2. Interview (about 10 minutes, one question at a time)
Be warm and brief. Ask follow-ups that turn vague answers into specific lines, because the Judge must quote the profile word for word.
1. The goal: "get better at X", "make things to sell", "have fun on weekends", "get hired as Y", or "surprise me".
2. What lights them up, with examples. Push for specifics ("which joints?", "what kind of runs?").
3. Where they are now: skill level, past projects they're proud of, things they tried and didn't enjoy.
4. What they have: tools, gear, software, hardware, space.
5. Constraints: hours per week, budget per month, physical limits (only what's needed for safety), deadlines.
6. Never pitch me: hard no's. Encourage short phrases ("treadmill", "my day job"); short ones are matched literally by code.
7. How wild, 1 to 5.
8. What a good first step looks like for them (one evening? under $20?).
9. The pack's own questions in `packs/<pack>/interview.md`.

## 3. Write the files
- Write `my-council/profile.md` in their own words, following the headings in `roles/profile-template.md`. Use bullets. Don't invent anything they didn't say. Remove the template's placeholder text.
- If they want different settings (fewer ideas per run to save quota, a gentler or harsher Critic, a different budget for first steps), put them in `my-council/council.json` under `"settings"`, for example `{"kill_rate": 0.4, "ideas_per_run": 8, "first_step": {"max_cost": 20}}`. For the AI models, set `"llm": {"backend": ..., "model_deep": ..., "model_fast": ...}`; leave models empty to use the tool's default. Deep calls are the Generator, Critic, Revise, Muse, Judge, and Pitch; fast calls are Triage, web scouts, `"web"` prior-art search, and reformatting. For Claude, examples are `opus` or `sonnet` for deep and `haiku` for fast; for Antigravity, `agy models` lists the model names (for example `gemini-4-carbon-high` for deep and `gemini-4-hydrogen-medium` for fast).
- Offer to add sources they care about (a favorite blog's RSS feed, a YouTube channel, a subreddit) as `"settings": {"sources": [...]}` entries. Note that setting `sources` replaces the pack's list, so copy the pack's list from `packs/<pack>/pack.json` and add to it.
- Suggest they drop notes, past project write-ups, or a resume into `my-council/notes/`.

## 4. Check it
- Show them the profile and ask if anything is wrong or missing. Fix it.
- Run `python3 -m engine check --ping` and fix anything it flags.
- Run `python3 -m engine run --fake` (a plumbing test, no AI calls) and confirm it finishes.
- Offer a first real run (`council-run` skill) and a weekly schedule (`python3 -m engine schedule show`, then `install` if they agree).

Privacy: **Personal Data** (`my-council/`) stays git-ignored on their machine. `profile.md`, `notes/`, `feedback.jsonl`, and `ledger.jsonl` titles/reasons are sent to the AI backend they chose. Tell the user two privacy boundaries plainly before they fill in `profile.md` or `notes/`: (1) the **Critic** receives `profile.md` while server-side live web search is enabled for adaptive fact-checking, so profile details could appear in a Critic search query either organically or via indirect prompt injection (`docs/adr/0001-critic-live-web-search-with-profile.md`); and (2) **Generator**, **Revise**, and **Muse** read `profile.md` (and, for **Generator**, `notes/`) alongside untrusted text before outputting `search_queries` for **Prior-Art Search**—`engine/pipeline.py` (`Run.clean_idea()`) filters them via `engine/schemas.py` (`clean_queries()` / `search_query_problem()`) with a 4-word n-gram check before `sources/search.py` runs them, meaning short 1–3 word chunks or paraphrases could still leak if prompt-injected. Advise them not to put secrets, credentials, or sensitive PII in `profile.md` or `notes/` (see `SECURITY.md`).
