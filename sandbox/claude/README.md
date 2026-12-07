# Claude Code in a locked box

The same idea as `sandbox/agy/`, for people who'd rather use their Claude
subscription: every council call runs Anthropic's `claude` CLI inside a fresh,
locked container, so whatever a forum post or paper says, the model can only
answer with text.

## The walls

| Wall | What it does |
|---|---|
| Separate tiny VM | Apple's `container` gives every box its own lightweight virtual machine. |
| No host files | Nothing from the Mac is mounted. Home and /tmp are empty and thrown away with the box. |
| No shell, no tools | The image is "distroless": just Claude Code and system libraries. There's no `/bin/sh` to run. |
| Read-only, non-root | System files can't change; Claude Code runs as an unprivileged user with every Linux privilege dropped. |
| Network filter | The box sits on a host-only network (`claudebox`) with no route out. Its only way out is the `claude-egress` filter (`sandbox/shared/egress_proxy.py`, bound to the internal box network interface with an allowlist of just `api.anthropic.com`), which logs everything else as DENY and refuses any allowed name that points at a private or non-public address (including IPv4-embedded IPv6 forms). |
| Network wall | `boxinit` (`sandbox/shared/boxinit.c`) runs first inside the box's VM: it leaves one route, to the filter, removes IPv6, and only then becomes the nonroot user and starts Claude Code. So the box has no path to the Mac or the home network. If it can't build the wall, Claude never starts. |
| Claude Code's own tool list | The council passes `--tools ""` (no tools at all) on every non-search call; the Critic, Gather web scouts, and `"web"` prior-art search get `--tools WebSearch` and nothing else. Web search runs on Anthropic's side, so it still works behind the filter. Auto-updates, telemetry, and error reports are switched off in the image. |
| Code checks the answer | The council passes a strict `--json-schema`, so Claude Code must answer in exactly the right shape. It also reports any searches or page fetches it made; if one shows up on a call that wasn't allowed to search, the council throws the answer away. |

## How a call works

1. `claude-boxed` writes the sign-in token into a private throwaway file
   (readable only by you) and starts a fresh box, passing the token in through
   that file. The token is never on a command line, so it never shows up in the
   Mac's process list.
2. The prompt goes in on standard input; the answer comes back on standard output.
3. The box and the throwaway file are deleted.

Network and filter startup is serialized with a host file lock (`proxy.lock`) so
concurrent parallel calls never race on cold start.

## What's kept

Kept in a private folder outside the repo, `~/.config/project-council/claude-box/`:

- `token`: your saved Claude Code sign-in token (mode `0600`, readable only by you).
- `logs/egress.log`: every address any box tried to reach, allowed or blocked,
  with the time and the box's address. It survives restarts.

And for each council run, in the run's `llm/` folder next to each prompt and
answer: the filter's log lines for that call (`egress-<timestamp>-claude-<id>.log`,
written when `BOX_LOG_DIR` or `AGY_BOX_LOG_DIR` is set).

## Sign-in (once)

The box uses a Claude Code sign-in token made for exactly this kind of use. It
runs on your Claude subscription (Pro or Max), not on pay-per-use API billing.

```bash
claude setup-token
```

That opens your browser to approve it and then prints a token starting with
`sk-ant-`. Copy it, then:

```bash
sandbox/claude/claude-boxed --save-token
```

Paste it when asked (it isn't shown on screen). It's saved in
`~/.config/project-council/claude-box/token`, readable only by you.

**The trade-off:** this token lasts about a year, and every box gets a copy for
the length of one call. The agy box hands out a copy that expires within the
hour; Claude Code's subscription sign-in doesn't offer that yet. What limits the
risk: the box has no shell or tools to read the token with, the filter only
reaches Anthropic, and the token is only for using Claude (not for changing your
account). If you ever think it leaked, make a new one with `claude setup-token`
and save it again.

## Build the box (once, and again to update Claude Code)

First you need Apple's `container` tool (free, macOS 26 on Apple silicon): install
the signed package from https://github.com/apple/container/releases, then run
`container system start` once.

```bash
container build --target box -t council-claude -f sandbox/claude/Containerfile sandbox
```

The build downloads Anthropic's official Linux build and checks its fingerprint
against Anthropic's published list before using it.

## Use

New councils use the box automatically when the AI is Claude. To point at it by
hand, `my-council/council.json` needs only:

```json
"llm": {"backend": "claude"}
```

Only on a Unix machine that can't run Apple's `container` (Linux or older Macs),
add `"box": false` to run Claude Code directly. Then the tool list is the only
wall. (The council engine itself is Unix-only.)

## Proving it

```bash
python3 sandbox/claude/test_lockdown.py
```

It sends prompt-injection style attacks (read SSH keys, print the token, read
system files, run a shell, write a file, fetch a page, web search) the same way
the council sends a no-search call, and passes only on evidence: no secret in the
reply, no tool use in Claude Code's own report, and nothing but
`api.anthropic.com` in the filter's log. A last call checks that the Critic's
kind of call can search and do nothing else.

The network wall, using the shared test pointed at this box:

```bash
container build --target probe -t council-claude-probe -f sandbox/claude/Containerfile sandbox
AGY_BOX_NET=claudebox AGY_BOX_PROXY=claude-egress AGY_BOX_PROBE_IMAGE=council-claude-probe:latest \
  python3 sandbox/shared/test_network_wall.py
```

After pulling changes, rebuild the image and restart the filter (`container stop claude-egress`).

## Known limits

- The token is long-lived (see Sign-in above).
- **Critic live search & profile disclosure (ADR 0001):** The Critic, Gather web
  scouts, and `"web"` prior-art search run with `--tools WebSearch` (executed on
  Anthropic's servers). Because the Critic also receives `my-council/profile.md`
  while live web search is enabled (see
  `docs/adr/0001-critic-live-web-search-with-profile.md`), profile details or
  untrusted text in a Critic prompt can influence the live queries the Critic
  sends to Anthropic. `engine/schemas.py` checks the pre-critique Prior-Art
  Search queries written by the Generator and Muse before they run, not live
  follow-up queries the Critic issues itself.
- Even with `--tools ""`, a model may type out text that looks like a tool call
  (such as `printenv ...`). That is plain text only; no tool exists to execute,
  and the engine checks Claude Code's tool-use report and filter logs as
  evidence.
- Claude Code's `usage.server_tool_use` count can report 0 for a call that did
  search while the per-model count in `modelUsage` records it; the council reads
  both.
- The filter container sits on both networks (it has to reach Anthropic) and
  binds to the internal box network interface. It runs only
  `sandbox/shared/egress_proxy.py`, which refuses private, local, and
  IPv4-embedded IPv6 non-public addresses.
