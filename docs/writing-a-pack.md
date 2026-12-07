# Writing a starter pack

A pack is a folder in `packs/` with plain-text files. No code.

| File | Required | What it is |
|---|---|---|
| `pack.json` | yes | Settings: checks, idea kinds, first-step size, judge weights, sources, search providers. |
| `canaries.json` | yes | Two or three ideas a working Critic must kill, each with `why_it_must_die`. |
| `generator.md` | recommended | Extra guidance for the Generator: what good ideas look like in this field. |
| `critic.md` | recommended | Extra guidance for the Critic: field-specific safety rules, what feasibility means. |
| `judge.md` | optional | Extra guidance for the Judge. |
| `interview.md` | recommended | Extra onboarding questions for this interest. |

## pack.json fields

Anything not set falls back to `engine/defaults.json`. For safety, `pack.json` cannot set `"llm"`—the engine explicitly rejects any pack containing an `"llm"` block with an error (and strips unknown keys outside `SAFE_PACK_KEYS`) so a pack can never disable the **Box** or change the user's AI backend/binary.

- `description`, `audience`: one line each.
- `checks`: which of `novelty, fit, feasibility, skill_stretch, safety, payoff, fresh_for_you` the Critic scores. Any score of 0-1 kills.
- `kinds`: idea kinds and a one-line description of each. `novelty_exempt_kinds`: kinds where novelty may be 0 and high-overlap prior art (`overlap >= 3`) does not trigger an automatic kill (for example, learning experiments / deep-dives).
- `kill_rate`: rough share of ideas the Critic should kill.
- `first_step`: `unit` (what "small" means in this field), `max_days`, `max_cost`, `currency`. Enforced by code.
- `judge_weights`: weights for `interest_fit, learning_value, buildability, upside, fun, novelty`. Must add up to 1.
- `search`: prior-art providers, any of `arxiv, s2, github, hn, wikipedia, web`. `web` uses the AI's web search; every link is checked live.
- `sources` and `far_sources`: lists of source specs:
  - `{"type": "rss", "name": "...", "url": "...", "max_items": 8, "days": 30, "id_prefix": "abc"}`
  - `{"type": "youtube", "name": "...", "channel_id": "UC..."}`
  - `{"type": "arxiv", "categories": ["cs.LG"], "per_category": 14, "days": 7}`
  - `{"type": "hf_papers", "max_items": 15, "min_upvotes": 5, "days": 7}`: the papers people upvoted on huggingface.co/papers.
  - `{"type": "hn", "min_points": 150, "days": 7, "max_items": 40}`
  - `{"type": "reddit", "name": "...", "subreddits": ["handtools", "turning"], "sort": "top", "t": "week", "per_subreddit": 4, "look_for": "..."}` reads each subreddit's top posts in plain code: through Reddit's API if the person has saved app credentials (see "Reddit" in the README), otherwise from its RSS feeds. If both fail (Reddit often blocks readers that aren't signed in), it sends web scouts instead: two per subreddit (its top posts of the week and its liveliest debates of the month), a few at a time, keeping only reddit.com links and dropping duplicates. `scout_n` (default 5) is how many posts each scout looks for.
  - `{"type": "web_scout", "name": "...", "where": "...", "look_for": "...", "domains": ["example.com"], "n": 6}` for places with no feed at all (forums, video search). Links outside `domains` are dropped.
- `ideas_per_run`, `muse_groups`, `revisions_per_run`, `pitch_min_score`.
- `max_items_for_generator` (default 60): the most gathered items the Generator reads. With more than that, a quick triage step (the fast model) picks the ones that fit the person best, and about a sixth are far-field items picked at random for mashups.

## Canaries

A canary is an idea a working Critic must kill: an unsafe technique, an infeasible plan, or (for novelty packs) an already-published result. Write it in the same shape as a real idea (`kind`, `title`, `source_technique`, `target_problem`, `pitch`, `first_step`, `search_queries`) so it blends in. If the Critic lets it survive, the run is marked untrusted.

## Check your pack

```bash
python3 -m unittest discover tests     # every pack is loaded and checked
python3 -m engine --dir /tmp/try init --pack <yours>
```
