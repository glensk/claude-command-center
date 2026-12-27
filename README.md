# ccc — a command center for your Claude Code sessions

You run a lot of Claude Code sessions. They pile up across projects, half-finished,
and you lose track of which one was doing what, how far it got, and what it was
waiting on. **`ccc`** is a command center that keeps all of them in one view: every
session is visually distinguishable, grouped by **your own categories** (work / home /
oss …), each carrying a stated **AIM** — the one-line done-condition — and a live
**progress bar**. Have an idea you can't act on right now? Park it as a **future
job** and start it later — from the terminal or by tapping ▶ in an Obsidian note,
even from your phone.

![the ccc TUI: sessions grouped by category, each with a per-repo badge symbol, an AIM, a progress bar, status, and subscription usage cards](docs/img/tui-main.svg)

## The two ideas that make it work

**1. Give every session an AIM.** An AIM is a few words that define *"this session
is done when: …"*. It sounds trivial; it changes how you work. `ccc` scores every AIM
for concreteness (a vague AIM gets flagged red by an independent scorer, so you sharpen
it; the AIM stays exactly as you set it — no agent or tool rewrites it), tracks
progress against it as a
checklist bar, and — with the optional checkers
on — an impartial second model grades whether the goal is actually *met*. You stop
asking "what was this session even for?" because the session already told you.

**2. Write ideas down as future jobs.** The moment you think *"I should do X in repo
Y"*, you don't have to open a session and lose your current train of thought. You save
a **future job**: an AIM, a repo, and (optionally) a fuller prompt. It sits in a
`FUTURE` list until you start it — from `ccc`, from a terminal, or by tapping a button
in an Obsidian note. This externalizes memory, queues work for later, and routes
around session/rate limits: describe now, run when there's capacity.

![a parked future job in Obsidian: the ▶ Start this job / ✓ Mark job as done / 🗑 Delete job button row above the AIM, prompt, and the status / job-type / overseer / executor / repo Controls dropdowns](docs/img/obsidian-future-job.png)

*A parked future job in Obsidian — ▶ starts it in a new terminal tab.*

A job can also declare it **depends on** another job finishing first
A ready prompt you would otherwise leave unsent until the usage limit resets can be
**parked** (`ccc park`, or `ccc new-job --at-reset`): it is stored as a future job and
auto-launches the moment the rate-limit window resets — countdown in the tab title,
daemon fallback if the tab dies (see `docs/reference.md` § Parked prompts). Jobs can
also depend on each other
(`ccc new-job -d <id-or-hash>`, or the `/depends-on` row in the TUI `e` editor). A row
whose dependency isn't done yet wears a red `|-->` marker and, when its dependency is
visible, hoists directly under it in the TUI and `ccc ls`; every launch path (CLI, TUI,
the Obsidian `launch: true` toggle) warns before starting a still-blocked job. See
[Dependent jobs](docs/reference.md#dependent-jobs) for the full behaviour.

`ccc edit-job <id> …` changes a parked job in the store with the `new-job` flags (only the
given fields change). With `future_files = false` the jobs live in the store only;
`ccc sync-future --detach` makes that switch once, and `future_pad_enabled = true` keeps
the single Obsidian capture pad (`new-prompt.md`) working on its own.

A job can also start its interactive `claude` through a configured **launch profile**
(`ccc new-job -L <label>`, labels from the `claude_launch_profiles` config key, default
`[]`): one executable per label replaces the bare `claude`, the env carries only
`CCC_LAUNCH_PROFILE=<label>`, and every launch surface either propagates it or refuses —
never a bare `claude` on another billing route. See
[Launch profiles](docs/reference.md#launch-profiles).

Everything else — the progress bars, the drift checker, the peek panel, auto-resume
— falls out of taking those two ideas seriously.

## Quickstart (5 minutes)

```commands
# 1. install the `ccc` CLI on PATH
uv tool install git+https://github.com/glensk/claude-command-center

# 2. see it immediately — no wiring, fake data, throwaway store
ccc demo            # opens the TUI against ~10 demo sessions
ccc demo --ls       # or the flat list; `ccc demo --clean` removes the demo dir

# 3. set it up for real (interactive wizard: env check → consent → installers)
ccc init

# 4. start sessions with `c` (the shell wrapper `ccc init` offers, recommended-yes)
c                   # asks "AIM of this session (empty to skip):", then launches claude
ccc                 # the interactive TUI (flat list when piped)
ccc ls              # a scripting-friendly flat list of every tracked session
```

The intended default flow is the **shell integration** `ccc init` offers (and
recommends): a wrapper named `c` that, before it launches `claude`, asks
`AIM of this session (empty to skip):` and seeds the session with that
done-condition — so every session starts already knowing what it's for, shows up in
`ccc` with that AIM, and gets a live progress bar and status line. You can also set or
refine the AIM from inside a running session with `/aim`. Opting out is trivial: answer
no in `ccc init`, remove the wrapper later with `ccc install-shell --uninstall`, or
just run `claude` directly.

> **A fresh install does nothing until you ask it to.** Out of the box `ccc` spends
> **no** LLM tokens, makes **no** network calls, auto-closes **nothing**, and writes
> **only** under `CLAUDE_HOME`. Every token/network/vault/reap feature is opt-in —
> `ccc init` presents them as a consent checklist. `ccc demo` is completely
> self-contained and safe to run on any machine.

## What you get

Core tracking and the TUI work anywhere Python does. The richer features are opt-in
and some are macOS-first (they drive iTerm2 (some also Ghostty) / Karabiner). Honest table:

| Feature                       | What it gives you                                                                            | Requires                                                           | Enable                               |
| :---------------------------- | :------------------------------------------------------------------------------------------- | :----------------------------------------------------------------- | :----------------------------------- |
| Core tracking                 | AIM, progress, next-step, deadline, blocked-on per session                                   | Python only                                                        | always on                            |
| Textual TUI (`ccc`)           | arrow-key UI: cards, bars, category grouping, resume-in-new-tab                              | `textual`                                                          | always on                            |
| Browser UI (`ccc serve`)      | the same TUI served to `localhost` (ships, but the author has not used it day-to-day so far) | `textual-serve`                                                    | `ccc serve`                          |
| Hooks + status line           | `/aim` seeding, live progress in the status line, live todos                                 | Claude Code hooks                                                  | `ccc init` / `ccc install-hooks`     |
| AIM concreteness score        | flags a vague AIM red (independent scorer); you sharpen it with `!aim` / `/aim`              | pluggable ladder: Copilot (opencode) / gemini-cli / codex / claude | `aim_score_on_set`                   |
| Sub-goal auto-derive + grade  | auto-builds + ticks the checklist so the bar moves on its own                                | a cheap LLM (Haiku)                                                | `autoprogress` / `grade_on_turn`     |
| Drift + DONE checkers         | impartial second model grades goal-drift and "is the AIM met?"                               | a cheap LLM (Haiku)                                                | `drift_check` / `assess_aim_on_turn` |
| Future jobs                   | park a described job, launch it later from terminal or Obsidian                              | Python only                                                        | always on                            |
| Obsidian capture pad          | queue (and launch) a future job from any device, your phone included                        | an Obsidian vault                                                  | `future_pad_enabled`                 |
| Background daemon + alerts    | reaps idle sessions, regenerates summaries, desktop-notifies                                 | launchd (macOS) / systemd --user (Linux); `notify-send` on Linux   | `ccc daemon --install`               |
| Auto-resume halted            | resumes rate-limit-halted sessions once the limit resets (machine must stay on)              | `claude-session-continue`                                          | `resume_halted`                      |
| Rate-limit failover           | a halted session relaunches itself on an account that still has quota, same tab              | a second account in `claude_accounts`                              | `auto_switch_on_limit`               |
| Cross-session file locks      | serializes edits when several sessions share one checkout                                    | Claude Code hooks                                                  | `file_lock_enabled` (default on)     |
| Codex delegation              | hand implementation to OpenAI Codex; Claude only verifies. Every Codex call bills the ChatGPT login whose weekly allowance resets soonest (`codex_seat_policy = "fill"`; `codex-in-claude policy order` restores the strict `codex-in-claude order`) and falls through at run time when one is held, exhausted or refusing. A login SHARED with a colleague on alternating weeks goes on a weekly rota (`codex-in-claude rota set <seat> -s <monday> alice bob`) and leaves the ranking for their week. A Codex DEBATE starts only on a live-eligible seat (plan, per-model refusal, quota; `ccc quota` shows why a seat is skipped; `codex_debate_seats` is a preference order, not an allowlist) below its five-hour cap with a 30 % five-hour reserve left (or the first unmeasured seat in codex order) AND, when its weekly reading is known, above a small weekly floor (3 %, `debate-seat -k` reports the measured cost per model) (`codex-in-claude debate-seat`; `codex_debate_*` keys, see [docs/codex.md](docs/codex.md)); mid-debate `debate-seat -c <seat> [-p tool\|human] [-x <seat>]` keeps it below `codex_debate_pause_pct` (default 90) or fails over / pauses | `codex` CLI                                                        | `-j codex` jobs / slash command      |
| Voice-bridge JSON CLI         | agents list, read and answer live sessions (`ccc sessions/inspect/send/answer -j`)           | macOS + iTerm2 Python API                                          | always on                            |
| Copilot usage card            | month-to-date GitHub Copilot spend in the TUI                                                | `gh` CLI + a Copilot seat                                          | `copilot_usage`                      |
| Peek + jump *(macOS)*         | float a panel of a tab's prompts/AIM; one-key toggle to/from `ccc`                           | macOS + iTerm2 + Karabiner                                         | Karabiner chords                     |

*LLM-checker cost note:* the checkers run on a cheap model (Haiku by default) and are
bounded (one call per turn, debounced, capped per daemon pass). You choose the model,
and the provider is pluggable.

## Underplayed killers

A few features that don't fit in a one-liner but are the reason people keep it running:

- **Rate-limit failover — the other seat instead of the clock.** When a turn dies on a
  session/weekly limit, `auto_switch_on_limit` relaunches that session on another
  configured account **in its own tab**, conversation intact, and lets it carry on. The
  trigger is Claude Code's `StopFailure` hook (it fires no `Stop` for a halted turn), with
  the daemon as a backstop, so recovery takes seconds rather than the rest of the window.
  It refuses to act on a transient server 429, on a halt it already handled, on a target
  that is capped too or that the allow-list does not permit — and it only ever **reads**
  the target account's folder-trust flag, never grants it.
- **Auto-resume after a rate-limit reset.** When an account hits its session/weekly
  limit, its tracked sessions go `|| halted`. Turn on `resume_halted` and a watcher
  resumes them the moment that limit clears — staggered across repos, serial within a
  repo, so nothing thundering-herds and no two resumes edit one checkout at once. Each
  account has its **own** reset gate and each session is revived **on the seat it was
  started from** (a `work` session comes back on `work`), so one account's limit never
  holds back another's. A halt that ccc will revive shows a green `▶` after the red
  `||` (`||▶`); a bare `||` means it is stranded until you resume it yourself.
- **Impartial drift + DONE checkers with published rubrics.** A long-running agent that
  re-derives its own sub-goals can quietly move the goalposts.
  A **separate** model — never the session agent, fed only the goals and the evidence —
  grades goal-drift and whether the AIM is genuinely met, against a fixed, published
  rubric. A confirmed drift shows a blue `●`; a met AIM shows a red `DONE` stamped
  inside the bar.
- **Cross-session file locks.** Several sessions in one working tree editing the same
  file interleave their changes into one ambiguous blob. An advisory per-file lock (via
  hooks) serializes writes, with an agent-judged hand-off that commits before releasing.
- **Session cards.** `ccc show -s <id> [-t] [-j]` prints any session — running, parked,
  done or future — from the store: AIM history, sub-goals, next step, prompts and, with
  `-t`, the whole conversation rendered terminal-like (`-j` for JSON).
- **The peek panel.** Hold a key, and a floating panel shows every prompt you've typed
  in the focused tab (plus its AIM history) — so *"what have I been asking here?"* is
  one keystroke, not a scroll through the transcript. The opt-in resident panel server
  (`ccc panel-server --install`, macOS) opens it — and the q+p park panel — in ≤ 0.2 s.
- **Park on an event, not a clock.** `ccc await -z 123 -u 3d -m "Reply: {event}" -C -P
  "Waiting for the requester's answer on the quota question." -T zoho#123` records why,
  closes a session that is waiting on a person and resumes *that* session — same
  transcript, same account — when the requester answers the Zoho Desk ticket, a Slack
  DM arrives, or a shell predicate turns true. A 60 s poller checks with zero tokens;
  the first source wins, a deadline expires the wait with a notification, and the event
  reaches the model as bounded, explicitly untrusted JSON.
- **Snapshot the whole desk before a reboot.** `ccc snapshot` (iTerm2 only) saves every iTerm window,
  tab and split — which Claude session ran where (and on which account), and the exact
  `argv` of the other panes. After the update, `ccc restore-snapshot` rebuilds the layout:
  each session resumed on its own seat, each allowlisted program re-run at its cwd, the
  rest a shell with a note of what used to be there. macOS + iTerm2 only.
- **Survive the automatic macOS update restart.** With the opt-in tick agent
  (`ccc install-update-window`; `-u` removes it), `ccc update-window` notices a pending
  restart-required update in the night window, holds tp's dispatcher, and asks every
  running interactive session (mid-turn — a pending permission prompt included — or with work
  in flight; anything not proven idle counts as running; an idle one is left alone and stays
  cold) to write a handoff and end its turn; each is closed only after it is
  re-verified. After the restart one tab per parked session shows the line that starts a
  NEW session from its handoff; you type it, nothing starts by itself (`ccc reboot-park` /
  `ccc reboot-resume`). Sessions that could not park cleanly keep running and get a
  facts-only salvage handoff; headless work checkpoints itself, and `headless_ready` says
  when every headless entry is proven done.
- **Restart the Mac by day without losing a session.** `ccc prepare-restart`, in a plain
  terminal tab, has every working Claude session write its handoff and closes it, keeps the
  idle ones, and prints `SAFE TO RESTART`, or `NOT YET` with what to do per session (typed
  text in an input box included). After the restart and login, with the tick agent installed,
  the idle ones reopen without a prompt, and each working one gets a tab with the line that
  starts its successor. `-s` looks again, `-u` goes back, `-n` only shows.

## Commands

`ccc --help` lists every command, and the full command reference — every flag, the TUI
keys, the future-job files, the daemon — lives in
[docs/reference.md](docs/reference.md). The two worth knowing on day one are `ccc demo`
(the zero-setup, fake-data command center) and `ccc doctor` (a read-only health check of
your install and environment). `ccc show` prints one session's card straight from
the store (AIM, status, next step, sub-goals, summary, AIM history, models; `-s ID`,
`-t` adds the full conversation, `-j` JSON); in the TUI, the `sp` and `os` chords open
the highlighted row's peek panel, whose session tab shows that full conversation. Inside a Claude Code session, the slash commands `/aim`
`/next-step` `/done` `/block` `/deadline` (installed by `ccc init`) drive the same
actions from the prompt, and the `ccc-mark-done-and-close` skill (shipped by default)
lets you say "mark this session as done" to finish AND close the session — its terminal
pane/tab closes itself after the turn. With two Claude accounts configured,
`ccc switch-account <label>` moves the live session to the other subscription in the
same tab after the turn (the conversation continues via `claude --resume`, and with
`-p` the relaunched session submits a first prompt — `continue` by default — so it
keeps working on the new seat instead of parking idle; `-K` makes that conditional on
the session's own state, submitting it only when its work was really interrupted, so a
switch leaves an idle session idle — see docs/reference.md). Because Anthropic caches per organization that switch pays a full prompt-cache write on the new seat; `ccc continue-session` (the `/cwork-to-cpriv`, `/cpriv-to-cwork` and `/c…-continue-in-new-session` slash commands) hands the work to a NEW, small session from a handoff instead — ccc fills most of it from recorded facts (`ccc continue-session collect` previews them, `facts` reads a frozen snapshot back, `handoff_facts` plugs in providers), the current session writes only three short model sections, `start --facts-only` relays with no model turn at all, and `start -X -s <sid> -A <label> -f <handoff>` opens the transfer of a live, idle session from any other shell — and the same-session switch keeps the names `/cwork-to-cpriv-cache-write-hit` / `/cpriv-to-cwork-cache-write-hit`. The same move exists for the OpenAI Codex TUI: with several ChatGPT logins configured as `CODEX_HOME`s, typing `/switch [seat]` (leading space) inside any live Codex thread relaunches it under another seat in the same tab with zero tokens (`ccc codex-switch`, driven by a `UserPromptSubmit` hook). A parked session resumes on any configured account with `ccc resume-job <id> -A <label>` (when both accounts share the transcript; `-P FILE` adds a first prompt, `-j` a JSON result). For automations that just changed ccc's own code or config (an
editable install), `ccc restart-tui` bounces the running TUI in its **own** terminal tab
so the new code loads — no manual keystroke; it exits 0 once the TUI is back, 1 if none
is running.

The voice-bridge commands (`ccc sessions | inspect | send | answer | delivery | events`, all
`-j`) are the machine interface other agents use: `ccc inspect -j` returns a session's state,
pending decision, cwd, account, every `You [kind]: …` step of its last to-do list and its
`**Decision brief**` blocks; `ccc send` / `ccc answer` type into the session's tab without
ever focusing it, and refuse with `user_active` while you are typing into that tab (it is
iTerm's focused tab and a key was pressed in the last `bridge_typing_guard_sec`, default
30 s); `ccc send` also refuses with `input_not_empty` while the session's input box already
holds text, never clearing it (`bridge_input_guard`, default on). Headless `claude -p` runs
are never sessions; `ccc headless [-m SECS] -j` lists them separately and read-only: every
live one at least `-m` seconds old (default 60) on every account, with its transcript and,
from the API-key wrapper's live marker on its process ancestry (`claude_apikey_live_dir`,
default `~/.local/state/claude-apikey/live`), its `apikey` `{item, seat, tp, caller}` or
null. Contract and error codes:
[docs/reference.md](docs/reference.md) § "The voice-bridge JSON CLI".

ccc makes a handful of small LLM calls of its own (AIM scoring, the done-check, sub-goal
derive/grade, drift, parked-session summaries, the short-AIM label). **`ccc llm-routing`
— also printed at the bottom of `ccc -h` — resolves each one against your live config and
names the quota it bills**, plus the config key that turns it off or moves it. It calls out
any action still spending the OpenAI Codex seat, which is usually the one you want reserved
for adversarial plan review rather than for generating dashboard labels. Every row obeys
`llm_custom_command`, the single escape hatch that routes ccc's calls through your own
multi-provider router (the purpose rides along in `$CCC_LLM_PURPOSE`).

When that router is `ai.py` (the maintainer's private multi-provider router), the table does not stop
at "ask your router" — it asks, once, via `ai routing -p <purposes>`, and shows the rung that
really runs plus the full fallback ladder per purpose, in ai.py's own colours. Any other
router is reported as opaque rather than guessed at. The lookup happens only when you
actually ask for help: `build_parser` runs on every `ccc` call (`ccc statusline` fires on
each prompt render), so the block is built solely for `-h`/`--help`.

In the TUI, the `t` leader chord expands/collapses the usage cards: `t1`…`t8` for the
Claude/Codex/Copilot subscription cards (`t5` is a second Codex card for a second
ChatGPT login, shown once `codex_home_private` points at another `CODEX_HOME`; and more
via `codex_homes_extra`, one `"label=path"` entry per further login → cards `t6`…`t8`;
a login you SHARE with a colleague on alternating weeks also takes a `codex_seat_rota`
entry, which blocks it for every Codex consumer during their week — and folds its card
away for that week, titled `t3:⛔Codex …`, since its bars are a week of numbers nothing
may spend; the chord still opens it for the current view, nothing is written to
`config.toml`, and `usage_card_codex_rota_collapse = false` opts out. See
[docs/codex.md](docs/codex.md) § "Sharing a seat on a weekly rota"),
and `to`/`ta` for two optional cards fed by an
*external* homelab "overseer" alert-triage daemon (incidents awaiting you + recent
automatic activity) — off until you set `nixos_overseer_dir` in `config.toml`. A
collapsed card keeps its titled top border (`╭─ t3:Codex first…@example.org ─╮`,
each Codex card naming its own account) and drops the rest of the box, so the chord that
brings it back stays on screen. And `u`
undoes the last action — a close/park, mark-done, Keep, importance, sub-goal tick,
account switch, or any toggle — walking back up to 20 steps per run. See
[docs/reference.md](docs/reference.md).

## Platform support

- **macOS is the first-class target**, with **iTerm2** or **Ghostty** ≥ 1.4
  (`launcher = "ghostty"`). In Ghostty these work: job launch, resume, `ccc terminal-probe`,
  relay successors, focusing a live session, closing its one terminal, the peek panel, the
  q+p park panel, and the `ccc jump` toggle both ways. Focus, peek and park re-check that
  the tab's tty still belongs to the claude process ccc recorded and refuse otherwise.
  Typing into a session needs the `term-open` helper, and tab colours stay iTerm2-only.
  See the [Ghostty support table](docs/reference.md#ghostty-support--what-works-what-needs-a-helper-what-stays-iterm-only).
  (Karabiner drives the global chords.)
- **Any terminal through a launcher command** (`launcher = "term-open"`): ccc runs
  `term_open_cmd` (default `term-open`) to open job and resume tabs and reads one JSON line
  back (`created` / `refused` / `uncertain`, the hosting terminal, a request id), so job
  launch works in whatever terminal that command drives, a fallback terminal included.
  Focus, titles, send and close still go through the iTerm2 / Ghostty paths above. See
  [docs/reference.md](docs/reference.md), "Where did it land?".
- **Terminal.app / other terminals**: core tracking, `ccc ls`, the TUI and the daemon
  all work; `ccc install-shell` adds cross-terminal OSC tab badges; the iTerm-specific
  launch/peek/jump niceties do not (ccc's built-in launcher has no Terminal.app rung).
- **Linux (Ubuntu) is a supported core path**, not an afterthought — a plain terminal
  runs the store, CLI, the TUI, the Claude Code hooks, the routed checkers,
  future jobs, `ccc obsidian-setup`, `notify-send` desktop alerts, OSC tab
  badges (`ccc install-shell`) and a **systemd --user** daemon. Job launch and
  resume-in-a-new-window use **tmux** (`launcher = "tmux"`, recommended). The peek
  floating panel and the `jump` chord (and iTerm tab colors) stay macOS-only. See
  **[docs/linux.md](docs/linux.md)** for the Ubuntu quickstart.

## Mobile access (GrapheneOS)

ccc's sessions run on an always-on Mac/Linux host; the phone is a **remote control**, not
a second install. Three complementary channels — all verified on a de-Googled
[GrapheneOS](https://grapheneos.org) Pixel, none of them Android-specific:

1. **The Claude mobile app + a `remote-control` server (no terminal at all).** Run
   `claude remote-control --spawn same-dir --name <host-name>` (e.g. `mac-42git`) on the
   host, inside tmux
   (or a login agent) so it survives reboots, with your repos' parent directory as its
   working dir. It registers with your claude.ai account and appears in the app's
   **Code tab** under that name — open it, type a task ("in `<category>/<repo>`, fix X"),
   and it **spawns a fresh Claude Code session on the host on demand**. Every session it
   spawns shows up in `ccc ls`/the TUI like any other, and every session you start in a
   terminal shows up in the app, so you can start at the desk and steer from the couch.
   Caveats: the app can't answer permission prompts (pick your permission mode
   accordingly), and it only spawns under the server's root — anything else is channel 2.
   On macOS the server runs fine without a TTY, so a LaunchAgent (`KeepAlive`) replaces
   tmux; start it through `zsh -i -l -c` so spawned sessions get the PATH and env your
   `~/.zshrc` sets (launchd never reads it). A typical setup: one LaunchAgent rooted at
   your code directory with `--permission-mode bypassPermissions`, which then shows up
   under *Select environment → Remote control* in the app. The Mac must be awake.
2. **Termux + SSH + tmux (the full-control channel).** A private overlay network
   (WireGuard or similar) plus `ssh <host>` from [Termux](https://termux.dev) attaches
   the host's persistent tmux session: the full `ccc` TUI renders fine on a phone
   terminal (truecolor works), `r` resumes a parked session into a new tmux window
   (`launcher = "tmux"`), and a dropped connection loses nothing — reconnect and tmux is
   exactly where you left it. `ccc serve` offers the same TUI in the phone browser as an
   even lighter client.
3. **Obsidian mobile (queue + launch, zero terminal).** The synced capture pad queues a
   future job, and its `launch:` checkbox is a one-tap "start this on the host" button — see [docs/obsidian.md](docs/obsidian.md).

As a fallback for when the host is unreachable, Claude Code itself runs on the phone
inside a Termux **proot** Linux userland (unofficial but workable: official installer,
autoupdater disabled, `ccc` with `launcher = "tmux"`). Background, principles and the
full phone story: [docs/roadmap-mobile-grapheneos.md](docs/roadmap-mobile-grapheneos.md).

## Tech stack

- **Python 3.11+, stdlib-first** — a handful of runtime deps (`textual`, `textual-serve`,
  `pyyaml`, and `pyobjc` on macOS only), so `uv tool install` is quick and the surface
  area stays small.
- **[Textual](https://textual.textualize.io/)** drives the TUI; the *same* UI is served
  to the browser by `ccc serve` (`textual-serve`) with no separate frontend.
- **SQLite is the single source of truth** — a WAL store under
  `CLAUDE_HOME/command-center/`; no server or running daemon is needed to read it.
- **Claude Code integration is transcript-first** — ccc reads Claude Code's own hooks and
  status-line JSON plus its on-disk transcripts. It never wraps or proxies the model API;
  the transcript is the source of truth.
- **Pluggable, multi-provider LLM ladder** for the cheap checkers (AIM score, drift, DONE,
  short-AIM): Copilot / gemini / codex / claude, first working rung wins, with a `custom`
  shell-command escape hatch. Anthropic is the default, not a hard dependency.
- **Packaging is `uv` + `hatchling`** — the Linux hotkey samples and
  the pinned Obsidian plugin manifest ship as package data inside the wheel.
- **Optional Obsidian layer** (Meta Bind): a phone capture pad for new jobs.
- **Platform glue**: macOS uses AppleScript + PyObjC (iTerm tabs, the peek panel); Linux
  uses the equivalents — **systemd** user units, **`notify-send`**, and **OSC** terminal
  tab badges.

## Column alignment (a hard rule for every contributor, human or LLM)

Both views — the TUI table and `ccc ls` — are **columns**, and a column has ONE width. The
whole point of the list is that your eye scans straight down it; a cell that changes width
with its content drags every column after it sideways and destroys that.

So, whenever you add or change anything that renders into a row:

- **Reserve the cell's width unconditionally** — including when the cell has nothing to
  say. An empty/skipped cell pads to a full-width blank; it never collapses to zero. The
  prompt-cache cell is the worked example: `cachettl.CELL_WIDTH` + `cachettl.cell_padding()`
  keep `♨ 59:26`, `❄ cold`, `▶` and "nothing at all" all exactly 8 columns wide, on live,
  parked, done and future rows alike.
- **Measure the width, don't assume it.** Pad on the *raw* text: ANSI colour codes and OSC 8
  hyperlinks have zero width, so `ccc ls` must pad outside `_paint()` / `osc8_link()` (and
  trailing blanks must not be clickable). Many glyphs are two cells wide (`💤 😴 🏠 💼`) —
  if a cell can hold one, measure with `rich.cells.cell_len`, not `len()`.
- **A different row type is not an excuse.** Future (draft) and done rows share the same
  columns as live rows; if they render a shorter id or skip a cell, they pad to match.
- **Pin it with a test.** Render the same column across several statuses (live / waiting /
  parked / done / draft) and assert the following column starts at one identical offset —
  see `test_ls.py::test_render_row_cache_cell_is_fixed_width_across_rows`. Alignment
  regressions are invisible to unit tests that only assert "the glyph is somewhere in the
  line", which is exactly how they get shipped.

## Docs

- [docs/reference.md](docs/reference.md) — the full feature reference (TUI keys, peek/jump,
  future-job files, locks, daemon, resume-halted, AIM scoring/drift/DONE internals).
- [docs/hooks.md](docs/hooks.md) — what each installed hook does, the status line, the
  Stop-hook lock lease (same-event hooks run in parallel, so the lease — not a wiring
  order — is what keeps a peer off a file that is still being committed).
- [docs/obsidian.md](docs/obsidian.md) — the Obsidian integration: the capture pad and its
  phone-friendly `launch:` toggle, the launch credential check, troubleshooting.
- [docs/codex.md](docs/codex.md) — delegating implementation to OpenAI Codex.
- [docs/linux.md](docs/linux.md) — the Ubuntu quickstart: what works out of the box, the
  systemd daemon, `notify-send`, tmux job launch, and the keyd/xremap hotkey samples.
- [docs/roadmap-mobile-grapheneos.md](docs/roadmap-mobile-grapheneos.md) — following and
  starting jobs from a phone.

The TUI screenshot above is regenerated from the `ccc demo` data with
`tools/gen_screenshots.py`; a terminal GIF renders from `docs/demo.tape` with
[vhs](https://github.com/charmbracelet/vhs) (`vhs docs/demo.tape`). The Obsidian figure
is a captured `ccc obsidian-setup` demo vault.

## License

Apache-2.0 — see [LICENSE](LICENSE).
