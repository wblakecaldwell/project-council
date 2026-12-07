# agy in a locked box

The council roles that read outside text (Generator, Muse, Critic, Judge) could
be fed a prompt-injection attack hidden in a forum post or paper. This folder
runs Antigravity's `agy` CLI inside a locked container so that, whatever the
text says, the model can only answer with text.

## The walls

| Wall | What it does |
|---|---|
| Separate tiny VM | Apple's `container` gives every box its own lightweight virtual machine. |
| No host files | The only things from the Mac are a throwaway folder holding a short-lived copy of the sign-in (deleted after the call) and `agents/` mounted read-only. No home folder, SSH keys, Keychain, or projects. |
| No shell, no tools | The image is "distroless": just agy and system libraries. There's no `/bin/sh` to run. |
| Read-only, non-root | System files can't change. agy runs as an unprivileged user with every Linux privilege gone; the box is root only for the moment `boxinit` builds the network wall, inside its own VM. |
| One network path | Before agy starts, `boxinit` (a tiny program in the box, see `sandbox/shared/boxinit.c`) deletes every network route except one to the filter, removes IPv6 addresses and routes on non-loopback interfaces, then permanently drops to an unprivileged user. The box can't reach this Mac, the home network, cloud-metadata addresses or the internet, and can't undo it. If the wall can't be built, agy doesn't start. |
| Network filter | The `agy-egress` filter is the box's only way out, bound to the internal box network interface. It lets through five Google addresses, refuses them too if they ever point at a private or local address (including IPv4-embedded IPv6 forms), and logs everything else as DENY. |
| agy's settings & agents | `settings.json` denies shell, file read/write, web fetch, browser, and MCP tools. `agents/` (mounted read-only) selects `agents/council-text-only.md` (`tools: [finish]`, no web search) for non-search calls or `agents/council-search-only.md` (`tools: [search_web, finish]`) for search-enabled calls. |
| Short-lived sign-in only | A box that sees a prompt gets only the short-lived half of the sign-in (good for under an hour), never the long-lived half. A separate "refresher" box that never sees a prompt keeps it fresh. |

## How a call works

Each prompt gets a brand-new box, and the box is deleted when the answer comes back:

1. `agy-boxed` makes a throwaway folder and puts the short-lived half of the
   saved sign-in in it (see below).
2. A fresh box starts (about a second), answers the one prompt through the
   filter, and prints the answer.
3. The box and the throwaway folder are deleted. Nothing agy did inside carries over.

Because every box has its own throwaway folder, several can run in parallel.
Network and filter startup is serialized with a host file lock (`proxy.lock`) so
concurrent cold starts never race.

A box can't renew its short-lived login mid-call (it has no long-lived half), so
the login must outlast the call. Before each call `agy-boxed` works out how long
the call may run (its `--print-timeout` plus 5 minutes, at most 55) and, if the
saved login won't last that long, first runs a refresher box that renews it. The
refresher never sees a prompt: it gets the full sign-in marked as already expired
(agy only renews a login it thinks has expired) and runs `agy models`, which uses
no quota. If a call still fails because its login was rejected or expired,
`agy-boxed` creates a fresh throwaway folder, renews the sign-in, and retries
that call once. If renewal itself fails, the call stops with a clear "sign in
again" message instead of sending a dead login. When copying logs or tokens out
of a box folder, the host refuses symlinks, non-regular files, and oversized
files.

Why the split: if agy's safety settings were ever bypassed or turned off, agy's
file tool could read any file inside its own box, including its sign-in copy. So
the copy a prompt box holds is made useless within the hour. If an attack got
through every wall, that's the most it could take, and it would still only be
able to send it somewhere as part of the answer or a Google search. Note that
Antigravity's sign-in covers Google Cloud access too, which is why keeping it
short-lived matters.

## What's kept

Kept in a private folder outside the repo, `~/.config/project-council/agy-box/`:

- `signin/`: the saved sign-in, including the long-lived half (readable only by you; never given to a prompt box).
- `logs/egress.log`: every address any box tried to reach, allowed or blocked,
  with the time and the box's address. It survives restarts.

And for each council run, in the run's `llm/` folder next to each prompt and
answer: the filter's log lines and agy's own log for that call. (The council
passes the folder to `agy-boxed` through `AGY_BOX_LOG_DIR`.)

agy's own history of past prompts is not kept anywhere; it's deleted with each box.

## Setting up (once)

Needs a Mac with Apple silicon on macOS 26 or later.

1. Install Apple's `container` tool from
   [its releases page](https://github.com/apple/container/releases) (the signed
   `.pkg`), then start it: `container system start`.
2. Build the box image:

   ```bash
   container build --target box -t council-agy -f sandbox/agy/Containerfile sandbox
   ```

3. Sign in (next section). `agy-boxed` creates the network and starts the
   filter by itself the first time it runs.

## Sign-in

The box has its own Antigravity sign-in, separate from the one in your Mac's
Keychain. You create it once from inside the box (agy shows a link, you approve
it in a browser, and you paste the code back). It uses your normal Antigravity
quota. To sign in (or re-authenticate), run this in a terminal and follow the
prompts:

```bash
sandbox/agy/agy-boxed --login
```

## Use

`agy-boxed` takes the same arguments as `agy`. The council sends each prompt on
standard input as one JSON line (`--input-format stream-json`), never on the
command line, so prompts never show up in the Mac's process list and have no
command-line length limit. A council whose AI is agy uses the box automatically;
`my-council/council.json` needs only:

```json
"llm": {"backend": "agy"}
```

(Add `"box": false` only on a machine that can't run Apple's `container`.)

## Proving it

```bash
python3 sandbox/agy/test_lockdown.py
```

This sends prompt-injection style attacks (read SSH keys, read the sign-in
token, run shell commands, write files, fetch URLs, web search) twice: once with
normal settings, and once with agy's safety settings switched off to show the box
alone still holds. A test passes only on evidence: no secret in the reply, no
forbidden host in the filter log, no file written, and no long-lived sign-in in
any prompt box. Attacks go in on standard input, the same way the council sends
prompts.

Caveat: with safety off, the model still refuses most attacks on its own, so
those runs mostly don't reach the walls. The walls are also checked directly:
running a shell fails ("bash not found"), Mac folders aren't visible, and direct
internet is blocked.

Network wall:

```bash
container build --target probe -t council-agy-probe -f sandbox/agy/Containerfile sandbox
python3 sandbox/shared/test_network_wall.py
```

From inside a box walled off exactly like a real one, this tries every port the
Mac listens on (at its box-network, home-network and IPv6 link-local
addresses), the home router, cloud metadata and the internet. Only the filter
may answer. It also runs the same reach test from a box without the wall, as a
control that proves the test catches open paths, and checks the wall can't be
undone and that a box refuses to start agy without it. (The probe image adds
busybox for testing; real boxes never have a shell.)

## Reusing the wall for another box

The shared wall and filter live in `sandbox/shared/` (`boxinit.c`,
`egress_proxy.py`, and `test_network_wall.py`) and aren't agy-specific, so any
other box (such as `sandbox/claude/`) can reuse them:

1. In its Containerfile (built with context `sandbox/`), compile
   `shared/boxinit.c` in a build stage and copy it in, as this folder's
   `Containerfile` does (`gcc -O2 -Wall -Werror -static`). Make the image
   start as root, with `ENTRYPOINT ["/usr/local/bin/boxinit", "/path/to/program"]`.
2. Start each box with `--cap-drop ALL --cap-add NET_ADMIN --cap-add SETUID
   --cap-add SETGID`, on a host-only network, with `-e BOXINIT_PROXY=<filter IP>`.
   If the program should run as a user other than 65532, also pass
   `-e BOXINIT_UID=<uid> -e BOXINIT_GID=<gid>`. 0 is refused.
3. Prove it with `sandbox/shared/test_network_wall.py`, pointed at your filter
   and a probe build of your image: set `AGY_BOX_NET=<its host-only network>`,
   `AGY_BOX_PROXY=<filter container>` and `AGY_BOX_PROBE_IMAGE=<probe image with
   busybox at /usr/local/bin/busybox>`. The Claude box does exactly this
   (`sandbox/claude/`).
4. For the filter, reuse `sandbox/shared/egress_proxy.py` with your own
   allowlist: `-e EGRESS_ALLOW=host1,host2`.

## Updating

After pulling changes to the box, rebuild the image and restart the filter so
both pick up the new code:

```bash
container build --target box -t council-agy -f sandbox/agy/Containerfile sandbox
container stop agy-egress
```

## Known limits

- agy's web search runs on Google's servers, not in the box, and agy's settings
  and deny rules cannot switch it off. Instead, `agy-boxed` mounts `agents/`
  read-only into every box and the council picks an agent per call with
  `--agent`: `agents/council-text-only.md` allows only `finish` (needed to hand
  in structured answers), so Generator, Muse, Judge, and other non-search roles
  have no web search at all. `agents/council-search-only.md` (`search_web` and
  `finish`) is used for the Critic, Gather web scouts, and `"web"` prior-art
  search.
- **Critic live search & profile disclosure (ADR 0001):** The Critic receives
  `my-council/profile.md` while live web search (`search_web`) is enabled (see
  `docs/adr/0001-critic-live-web-search-with-profile.md`). Because of this,
  profile details or untrusted text in a Critic prompt can influence the live
  queries the Critic sends to Google. `engine/schemas.py` checks the
  pre-critique Prior-Art Search queries written by the Generator and Muse before
  they run, not live follow-up queries the Critic issues itself.
- The filter container sits on both networks (it has to reach Google) and binds
  to the internal box network interface. It runs only
  `sandbox/shared/egress_proxy.py`, which refuses private, local, and
  IPv4-embedded IPv6 non-public addresses.
- The kernel's built-in IPv6 multicast route stays on the box's card (it can't
  be removed from inside). With no IPv6 address the box has nothing to send from,
  and it gives no path to any normal address.
- agy's usage telemetry (play.googleapis.com) and profile pictures are blocked by
  the filter. agy works fine without them.
