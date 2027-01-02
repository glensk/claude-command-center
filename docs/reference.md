# ccc — full reference

The complete feature reference for `ccc`, the command center for your Claude Code
sessions. For the pitch and 5-minute quickstart see the [README](../README.md). The
Obsidian, hooks, Codex and mobile guides live alongside this file:
[obsidian.md](obsidian.md) · [hooks.md](hooks.md) · [codex.md](codex.md) ·
[roadmap-mobile-grapheneos.md](roadmap-mobile-grapheneos.md).

Throughout, `repo_root` is the root of your category/repo tree (the `repo_root` config
key, or `$GIT_BASE`); sessions are grouped by the first folder beneath it (e.g.
`work` / `home` / `oss`).

**Repos that move out of the tree (optional).** When a code-root resolver is installed at
`~/.local/lib/coderoot/coderoot.py` (API version 1; it reads the host's repo registry), a
repo whose checkout moved to `<code_root>/<host>/<owner>/<repo>` keeps its category in the
dashboard and in the future-job picker. Every start (`start-job`, `resume`, `resume-job`,
the TUI resume, the auto-resume queue) runs in the directory the repo's checkout is in
now; the stored cwd and the transcript paths are never rewritten. `ccc ls` shows and links
that directory too, and `ccc show -j` names it as `resume_cwd` (`cwd` stays as recorded).
Where a resume cannot work, `ccc ls` prints the reason instead of the link (`folder gone`,
`no conversation`, …; `resume_problem` in `ccc show -j`). A file lock is
identified by (repo id, path below the checkout), so the old and the new spelling of one
file contend. `ccc quiesce <repo>` pauses new starts in one repo and lists its live
sessions, workers, file locks (also those held from another repo) and queued starts
(exit 0 quiet, 1 busy); `-l` lists only, `-r` releases. Once a repo of the host has
moved, a repo created from the TUI gets the path `<code_root>/<host>/<owner>/<name>`: set
`new_repo_owner = "<host>/<owner>"` in the config to where your `create_repo_command`
creates it (unset: the TUI says so and creates nothing). Without the resolver nothing
changes. `CCC_CODEROOT_MODULE` / `CCC_CODEROOT_REGISTRY` point at another resolver or
registry file (empty: none).

### Commands — the full catalogue

`ccc --help` prints the whole catalogue; `ccc <cmd> --help` documents each command's
flags. Grouped by what they do:

**The command center**

- `ccc` / `ccc tui` — the interactive Textual TUI (falls back to the flat list when piped).
- `ccc ls` — a flat, clickable, one-line-per-session list (scripting-friendly).
- `ccc demo [--ls] [--clean]` — a throwaway fake-data command center; safe to try with zero setup.
- `ccc serve [--host --port]` — serve the TUI in the browser (`textual-serve`).
- `ccc doctor` — read-only health check of the install + environment (exit 1 on any ❌;
  ⚠️ rows are warnings that never change the exit code, and the verdict line counts them). Its
  "Spawn fast path" section names the ccc subcommands the installed status line and hooks
  spawn and whether each takes the short parser (`statusline`, `aim`, `hook`, `tab-symbol`
  do; anything else is informational, never ❌).
- `ccc init` — first-run wizard: environment check → consent → installers.

**AIM, progress & the checkers**

- `ccc set-aim "<done-when>"` — set the done-condition (the single chokepoint for CLI/TUI/hook);
  `-f/--first` instead rewrites the FIRST recorded AIM (`/aim (1)`) in place, adding no revision;
  `-b/--by {user,tool}` stamps who wrote it on the history row (`set_by`; default `tool` when
  `AI_AUTOMATED` is set, else `user`), so a tool that writes an AIM passes `--by tool` and the
  handover never carries it as the user's AIM.
  Every call re-titles the session's tab (unless the tab is frozen or the session done);
  when iTerm reads the tab back showing the AIM words (`aim_in_tab_title`), stdout carries a
  line `tab titled: <title>` — the confirmation a title-setting script waits for before it
  leaves the tab to ccc (tp#2211).
  The AIM is static: only the user sets it (`!aim`, `/aim`, the TUI); no agent and no tracker
  rewrites it, and a change is not announced to the agent (no "AIM changed" notice).
- `ccc set-aim-eta [ETA]` (`-s/--session`, `-c/--clear`, `-g/--get`) — store the session's estimated time of done
  BESIDE the AIM (one line, ≤ 40 chars: `17:30`, `45 min`, `tomorrow`, `?`); never touches the AIM or anything
  derived from it. `-g` prints it back (empty line when none); the TUI detail pane shows it as `· ~<eta>`.
- `ccc aim` · `ccc aim-history` — the current AIM / its first→current progression (each
  revision with its `set_by` stamp: `user`, `launch`, `tool`, `relay`, or `-` for a legacy
  row; see "Who wrote each AIM row" below).
  `ccc aim-history -s ID -t` shows the whole **thread** instead (every continue-session hop,
  root first; see "Thread AIM history" below), `-j` the same as JSON. `-s` takes a full id
  or a unique id prefix; an unknown or ambiguous prefix is an error (exit 1).
- `ccc show` (`-s/--session ID`, `-t/--transcript`, `-j/--json`) — one session's card,
  read from the store only (no vault file): AIM (current, first, short), status and phase
  (`draft`/`running`/`parked`/`done`, plus `archived`), next step, blocked, sub-goals and
  progress, summary, AIM history, models (configured and observed), repo, deadline,
  dependency and transcript path; for a future job also its prompt, start date and
  when-note. Default session = the caller's (like `ccc aim`); `-s` takes a full id or a
  unique prefix. `-t` appends the full conversation (the segments the `ccc peek` session
  tab shows); `-j` prints one JSON object (`schema_version: 1`, every key always present,
  `conversation` set only with `-t`). stdout only, nothing persisted.
- `ccc strip-aim-runs` (`-a/--all` | `-s/--session`, `-n/--dry-run`) — one-time cleanup from
  when a tracker still rewrote AIMs: a non-archived, not-done session whose one-line AIM ends
  in a `: tp#N, #M` run with words before it gets the words alone (`Store.rewrite_aim_text`,
  one history row keeping the stamp of the row it rewrites, `tool` only when that row has
  none — the words stay their author's; sub-goals, score, DONE verdict, grading offset and the
  `old ====> new` transition are left as they are). A run-only AIM is listed, not touched.
  Run `-n` first: it prints each session's id, old and new AIM and writes nothing.
- `ccc restamp-aims` (`-a/--apply`, `-r/--revert LOG`) — one-off backfill of `set_by` for AIM
  rows written before every writer stamped (internal-style, no TUI key; code: `restamp.py`).
  Only rows with `set_by IS NULL` change: ccc's own template texts (`continue the work handed
  over by session <8hex>`, the removed `handoff accepted by session <8hex>`) become `tool`; a
  relay successor's (`handed_off_from`) row whose text matches a row of its source (the
  `Store.stamp_of` rule: newest exact match, else equal after `aimtext.words`, a
  `strip-aim-runs` `tool` row looked through) copies that row's stamp, in chain order (root
  first) to a fixpoint (≤ 50 passes), so A→B→C stamps B from A, then C from B; only after the
  fixpoint a row whose matching source row is still unstamped becomes `relay`. Roots,
  pre-history seeds and unmatched rows keep NULL. Default: a read-only dry run printing counts
  per `old → new`. `-a` first copies `state.db` with the sqlite backup API to
  `backups/state-pre-restamp-<YYYYmmdd-HHMMSS>.db` beside it (0600; nothing to change → no
  backup), then re-plans and writes in one `BEGIN IMMEDIATE` transaction (any failure rolls
  it back) and writes a 0600 JSON log `(id, old, new)` next to the backup. `-r LOG -a` undoes
  an apply, only on rows still holding the logged stamp (`-r LOG` alone: dry run).
  Idempotent: a second `-a` changes 0 rows.
- `ccc thread-backfill` (`-n/--dry-run` default, `-w/--write`, `-j/--json`, `-o/--out PATH`,
  `-T/--tp-db PATH`, `-d/--db PATH`, `-F/--fingerprint HEX`) — one-off fill of empty
  `sessions.thread_id` columns with the thread root (internal-style, no TUI key; code:
  `thread_backfill.py`). It audits the RAW lineage first (every `handed_off_from` and every
  non-failed transfer, `prepared`/`opened` included; an edge counts as a succession only with
  an accepted transfer of the same pair) and groups the sessions into components (connected
  by any edge). A component with a cycle, a chain past 50 hops, a missing ancestor row, a
  target with two candidate parents, a source with two successors, a recorded `thread_id`
  that is not the structural root, or an unaccepted edge is **quarantined**: listed with its
  reasons and sessions, never written. A clean component gets its root on every empty column
  (`WHERE COALESCE(thread_id, '') = ''`; a root gets its own id, a recorded id is never
  overwritten, a re-run writes nothing). `-j` prints `{written, already, quarantined: [{root,
  reason, reasons, sessions, tp_claims, obligations}], summary, fingerprint}`; `-T` reads a
  tp DB (never written) for the open holdings (claims, drives, plan rows; from `user_version`
  1000 on the open claims, one entry per ticket) of quarantined sessions; one it cannot read is
  an error (exit 1). `-o` writes the full report plus every `(session_id, thread_id)` written (the
  undo list) as 0600 JSON. `-w` needs the dry run's `-F` fingerprint, re-audits inside one
  `BEGIN IMMEDIATE` transaction and refuses (exit 2, nothing written) when anything changed.
- `ccc set-next` · `ccc set-blocked` · `ccc set-deadline` · `ccc set-donecheck` — the other job fields.
- `ccc subgoals "step" …` (`--list`, `--adaptive`, `--merge`) — the progress checklist.
- `ccc check <N>` (`--uncheck`) · `ccc subgoal-check <N> "<cmd>"` — tick an item / attach a shell predicate.
- `ccc mark-done` (`--undo`, `-c/--close`, `-q/--quiet`) · `ccc keep` (`--off`) — finish / exempt a session from the idle reaper. `--close` also closes the session's pane/tab after the turn ends (see the `ccc-mark-done-and-close` skill); `--quiet` suppresses the summary print.
- `ccc switch-account <label>` (`-s/--session`, `-u/--undo`, `-f/--force`, `-p/--prompt`, `-C/--no-continue`, `-K/--continue-if-interrupted`, `-q/--quiet`) — move THIS live session to another configured Claude account without losing the conversation: arms a one-shot relaunch that the release-locks Stop hook claims when the turn ends (same-event hooks run in PARALLEL, so that claim is never ordered after your auto-commit); the detached `ccc switch-now` then waits for the Stop chain to be OBSERVED drained — refusing the kill (exit 1, tab alive) on a timeout, an unreadable `ps` or an identity change — terminates the bound Claude process, waits for the tab's tty to be back at a POSIX shell prompt and types `cd <cwd> && ( <account env pin> claude --resume <id> )` into that same iTerm tab / tmux pane. `-p/--prompt [TEXT]` appends Claude Code's positional prompt to that line (bare `-p` sends `continue`), so the relaunched session submits a turn on the new seat by ITSELF instead of parking at an idle composer — a plain resume keeps the conversation but nobody drives it, which is the whole reason the switch was made; `-C/--no-continue` suppresses it whatever the flag order, and a prompt holding a control character is refused (the line is TYPED into a shell, where a newline submits early). `-K/--continue-if-interrupted` decides that auto-continue from the session's STATE instead of hard-coding it, so a seat change preserves what the session was doing: `continue` is submitted only when its work was really interrupted — its last main-chain turn died on THIS account's usage limit (`limitswitch.observe`, which unlike `is_halted` also rejects a transient server-side 429: "not your usage limit" means the other seat hits the same overloaded server), or `-f` cut a live turn off — and an idle session relaunches idle, waiting at its composer exactly as it was left. An explicit `-p` (any text) or `-C` answers the question outright and the gate never runs; an unreadable transcript answers "not interrupted" (the recoverable side: the user types one word, versus unattended work nobody asked for). The `-N` outcome line then ends with "It lands IDLE: …" so a silent composer reads as the deliberate choice it is. This is what the shipped `/cpriv-to-cwork-cache-write-hit` and `/cwork-to-cpriv-cache-write-hit` send (2026-09-09: a long-idle session moved to the other seat used to relaunch and start working); the automatic failover is unaffected — a turn that dies on a rate limit is interrupted work by definition and `limitswitch` passes its own explicit prompt. The armed path carries it in the row's `switch_prompt`, claimed and spent with the arm; `-N` hands it to `switch-now --prompt` directly. Fails closed (exit 1, nothing armed) when: only one account is configured, the label is unknown or already the billing account, the shell is not the named session (`CLAUDE_CODE_SESSION_ID` / `CLAUDE_PID`), the id is live under two accounts, background tasks/agents are still in flight (process tree + the transcript's launch/notification records + the `SubagentStart`/`SubagentStop` counter, which is the only evidence of an in-process Agent-tool subagent — it spawns no child process and its transcript record can lag; `--force` overrides; a forced relaunch's Stop-drain wait also ignores the session's Bash-tool shells and their subtrees, so that work may be interrupted, including a git commit and its hooks — ccc signals only the claude process), the target dir is not logged in as its `claude_account_emails` identity, the target cannot see the transcript at `<dir>/projects/<cwd slug>/<id>.jsonl` (share the store: symlink `projects/`), or the cwd could not be confirmed trusted for the target. `switch-now` re-checks identity/trust/same-file transcript before the kill and again after the exit; any abort is logged to `events.log` (`switch-now`) and raised as a desktop notification carrying the manual command. Wire it to a slash command per direction (e.g. `/to-work` → `ccc switch-account work -s "$CLAUDE_CODE_SESSION_ID"`, then end the turn). `-N/--now` skips the arm and relaunches immediately — the way out of an account that hit its session limit (its prompts, slash commands included, are rejected before any turn, so nothing after-turn can fire): run it with zero model quota from a slash command whose file carries the inline expansion `` !`ccc switch-account <label> -s "$CLAUDE_CODE_SESSION_ID" -N -c -K` `` (inline expansions execute client-side BEFORE any model request — unlike the interactive `!` prefix, whose output Claude answers as a normal turn; `-c/--cancel-prompt` exits 1 after spawning the relauncher so Claude Code cancels the prompt outright, and the registry's "busy" raised by that very prompt is not treated as a turn in flight) or `ccc switch-account <label> -s <id> -N` from any other terminal; the session must be idle (`-f` cuts a turn off). `$ARGUMENTS` is substituted inside the expansion, so `… -N -c -K $ARGUMENTS` lets `/to-work -f` force past the in-flight veto — and `/to-work -p` force the auto-continue, `/to-work -p "<text>"` send a different first prompt, or `/to-work -C` forbid one — without a second command file (the shipped `/cwork-to-cpriv-cache-write-hit` and `/cpriv-to-cwork-cache-write-hit` are exactly this; the plain `/cwork-to-cpriv` / `/cpriv-to-cwork` names are the handoff to a NEW session — `ccc continue-session`). The veto's transcript evidence credits a `<task-notification>` in every shape Claude Code has written one — an `attachment` record (≤ 2.0), a `user` record whose content is the notice (current), or a `queue-operation` holding one queued mid-turn — a scanner knowing only the first reported 28 finished tasks as in flight.
- `ccc todos` — a session's live TodoWrite/Task list; `ccc ack-drift` — acknowledge a flagged drift.
- `ccc subgoal-history` — the checklist's evolution + drift verdicts.
- Internal LLM checkers, spawned automatically (rarely run by hand): `ccc score-aim`, `ccc short-aim`, `ccc check-drift`, `ccc assess-aim`, `ccc autoprogress`.

**Future jobs**

- `ccc new-job -a "AIM" [-p PROMPT] [-c REPO] [-s YYYY-MM-DD] [-d DEP] [-j codex] [-O overseer] [-E executor] [-l] [-F SID [-G start|accept] [-r RECORD -g N]]` — park a future job (`-d` = another job it depends on; `-l/--lean-start` exports `CC_LEAN_START=1` into the job's session so it starts lean; `-F/--thread-from` makes it a relay successor that continues SID's thread, see "Relay successors carry the thread" below).
- `ccc thread-accept -S NEW -f OLD -r RECORD -g N [-O OP] [-J]` · `ccc thread-handback -S NEW -O OP [-n] [-J]` — accept a staff relay successor into its predecessor's thread, or cancel its still pending reservation by the op token (internal-style, no TUI key; see "Relay successors carry the thread" below).
- `ccc thread-register -H -r RUN -S SID [-c CWD]` · `-e -S SID` · `-x -S SID` — the supervising launcher's verb for a headless run (tp#2372): writes the `headless` thread `run:<RUN>` with SID as generation 0 before the child spawns (idempotent), `-e` stamps the end (`done`), `-x` closes the row after a spawn failure (`closed`). A shared store that is off or missing is a quiet no-op, exit 0.
- `ccc thread-reconcile [-r] [-J]` — settles the shared thread store against state.db (tp#2372): re-pins a stale authority epoch after a restore, quarantines every private operation newer than the restored store's recovery point (continue/relay accepts, hand-backs, reservations, session starts; listed, never applied, a still pending reservation of one is failed), finishes or cancels interrupted successions by op id and fails orphan reservations older than 1 h without a private record. `-r/--report` lists it all and writes nothing; `-J/--json` prints JSON. Exit 1 under maintenance, an unknown component version or an epoch that moved since the report.
- `ccc thread-seed [-S PATH] [-n] [-J]` — imports every session's thread and generation from state.db into the shared thread tables (tp#2372): generations by `handed_off_at` order along each clean chain, handed-off members ended `handed_off`. Existing shared rows are reconciled, never overwritten: missing ones are inserted, every disagreement is listed as a conflict (nothing of that thread written), F1-quarantined components and lone drafts are skipped and listed. A second run writes nothing. `-S/--store` names the shared file (the import before `shared_store_path` is set), `-n/--dry-run` plans only, `-J/--json` prints JSON.
- `ccc config set KEY VALUE` · `ccc config unset KEY` — the supported way to change one `config.toml` key (e.g. `ccc config set shared_store_path <path>`; never a hand edit). The key must be in the defaults (inert keys included) and the value is coerced to the default's type (bool `true`/`false`, int, float, str, list as a JSON array or comma-separated, dict as JSON); an unknown key or a wrong type exits 2 with nothing written. `unset` restores the default. The write is atomic (one-deep `.bak`) and refuses an unparsable existing `config.toml`.
- `ccc new-prompt [-r cat/repo] [-o]` — a prefilled capture file for a future job. It refuses while `future_files` is off and points at `ccc new-job`.
- `ccc edit-job ID [-a AIM] [-p PROMPT | -P FILE] [-c REPO] [-D DATE] [-w WHEN] [-d DEP] [-s YYYY-MM-DD] [-j TYPE] [-O MODEL] [-E MODEL] [-A LABEL] [-N | -C] [-R] [-T] [-W] [-U] [-S] [-J]` — change a future job (draft) in the store; only the given fields change. It shares the job-file import's one write path, so the same validation applies: a dependency cycle or an invalid field is refused before any write, and a non-draft exits 2. An AIM change lands in the AIM history as set by the user. `-R/-T/-W/-U/-S` clear the prompt, deadline, when-note, dependency and fixed start date; `-C` allows Codex again after `-N`. `-J` prints one JSON line `{version, session_id, changed}`.
- `ccc jobs` — list registered future jobs (drafts).
- `ccc job-account` — per-account usage urgency + which account a new job will bill to (the `job_account` policy). `-j/--json` lists every configured account as `{label, default, usable, reason, pick}`: `usable` is a local check (not listed in `claude_accounts_disabled`, config dir present, logged in, hard-linked identity matches; `reason` `disabled` · `missing` · `logged_out` · `identity_mismatch`), so a resume picker can default a session whose own account is unusable to a usable one.
- `ccc quota` — cache-first quota oracle: which provider/account still has tokens, when each allowance renews, and when each blocked one unblocks.
- `ccc start-job <id>` / `ccc open-job <id>|--file` — launch a saved job (in place / in a new tab, safe from Obsidian). Prefer `open-job` from scripts and agents: `start-job` execs in place and refuses without a TTY (it opens a tab instead) — see "Terminal guard" below.
- `ccc done-job` · `ccc delete-job` · `ccc restore-job` · `ccc unlaunch` — the lifecycle: done-without-running / trash / restore / back-to-draft.
- `ccc await -z TICKET | -S USER | -x CMD [-L LABEL] -P PURPOSE [-T ITEM] -u DATE -m '…{event}…' [-C] [-F]` — park THIS session on an external event (a Zoho Desk reply, a Slack DM, a shell predicate) and resume it when the first one fires (`-F`: start a NEW session instead); `-l` / `-d` / `-R` / `-r` list, disarm, retry, run one pass. Active groups show in the TUI's `AWAITING` section and at the end of `ccc ls`. See "Await — resume a parked session on an external event" below.

Every `<id>` above accepts the **8-char id `ccc jobs` prints** (or any unique prefix), not just the full UUID — exact match wins, an ambiguous prefix errors with the matches listed, matching is case-insensitive.

**Sessions & tabs**

- `ccc resume <id>` — resume a session in this terminal (`execvp`).
- `ccc resume-job <id> [-A LABEL] [-P FILE] [-j]` — resume a parked session in a new tab (focuses it if already live). `-A/--account` resumes it on another configured account: only when its transcript is one shared file under both accounts (else `not_shared`) and after trusting the cwd for the target (else `untrusted`); the target's env pin comes from `accounts.py`, `no_codex` and the launch profile travel, a live session is refused (`live`, never focused) and the row then records the new account. `-P/--prompt-file` gives claude a first prompt from a private (0600) file, fed on stdin through a temp copy the tab's shell unlinks before claude starts (never argv or shell history); the file is removed whether or not the resume succeeds. `-j/--json` prints the bridge envelope: data `{session_id, result: "resumed", account}`, or `error.code` `unknown_account` · `disabled_account` (listed in `claude_accounts_disabled`) · `not_shared` · `untrusted` · `live` · `no_transcript` · `no_tab` · `no_session` · `draft` · `no_account` · `prompt_file` (exit 2) · `automated` (exit 75 under `AI_AUTOMATED`).
- `ccc focus-job <id>` — bring a live session's tab forward (verifies it is live first).
- `ccc archive <id>` (`-u/--undo`) — soft-hide a PARKED session (`archived=1`) so it is listed once, on tp's board (`tp import-ccc -a -z` calls this); the row keeps its cwd/account, so `ccc resume <id>` / `ccc resume-job <id>` still work, and the moment the session is seen live again it is un-archived (it parks back into ccc's list until tp re-archives it). Refuses live sessions and FUTURE drafts (`delete-job` is the draft trash).
- `ccc rm` · `ccc prune` — drop a tracked row / delete leftovers (contentless, headless `claude -p`, and dead-launched jobs that never had a turn).
- `ccc peek` (`--print`) · `ccc jump` — the macOS peek panel / the ccc↔session toggle.
- `ccc snapshot` (`-l/--list`, `-n/--dry-run`) · `ccc restore-snapshot [name]` (`-n/--dry-run`, `-y/--yes`) — save the whole iTerm layout before a reboot, rebuild it afterwards (other launchers: the live Claude session list, reopened through the launcher without window geometry).
- `ccc update-window` (`-n/--dry-run`, `-F/--force`, `-j/--json`, `-D/--diagnose`, `-p/--pane UUID`, `-P/--plist`) · `ccc reboot-park` (`-n/--dry-run`, `-a/--all`, `-d/--deadline MIN`, `-o/--only SID`, `-g/--generation ID`, `-t/--hold-token TOKEN`, `-j/--json`) · `ccc prepare-restart` (`-d/--deadline MIN`, `-w/--wait MIN`, `-o/--only SID`, `-s/--status`, `-u/--undo`, `-n/--dry-run`, `-j/--json`) · `ccc reboot-resume` (`-n/--dry-run`, `-f/--force`, `-m/--manifest PATH`, `-j/--json`) · `ccc install-update-window` (`-n/--dry-run`, `-u/--uninstall`) — park every running interactive session before an automatic macOS update restart and show the line that starts each one again as a NEW session from its handoff afterwards (an idle one is left alone and stays cold); see "macOS update restart" below.
- `ccc sessions` · `ccc inspect` · `ccc send` · `ccc answer` · `ccc close` · `ccc lineage` · `ccc user-aims` · `ccc delivery` · `ccc events` · `ccc sent` · `ccc name` (all `-j`) — the voice-bridge JSON CLI: list, read, message, answer and close live sessions, list a session's predecessors, every session's hand-set AIM and done flag, what ccc itself typed into a session; see "The voice-bridge JSON CLI" below.
- `ccc draft-check -s SID [-j]` — is a live session's input box provably empty? Prints one state (`empty`, `text`, `typing` or `unknown`) with a short reason, never the text; read-only, also for a busy session. `unknown` = not provable: no draft read on this terminal, `bridge_draft_read` off on Ghostty, an ambiguous tab or any error. Exit 0 for every state, 2 for wrong usage.
- `ccc input-ledger [-S | -A [-F] | -D] [-j]` — show, arm or disarm the input ledger's coverage watermark (the read side of `ccc sent`); see "The input ledger" below.

**Obsidian**

- `ccc obsidian-setup [-r VAULT] [--install-plugins]` — seed the capture pad and strip the retired job-button entries.
- `ccc sync-future` — reconcile the future-job files and the capture pad (usually automatic). `ccc sync-future` only touches job files while `future_files` is on. The capture pad (`future_pad`, `new-prompt.md`) is served while `future_files` **or** `future_pad_enabled` (default `false`) is on. With `future_files` off, a pad job is registered in the store only (no job file), and a refused pad launch writes its error onto the pad and unticks `launch`. `ccc sync-future -x/--detach` is the one-off switch to store-only future jobs. It refuses while `future_files` is on. Under the sync lock it runs a final import of each draft's linked file and refuses on any error, including an unregistered ready file. It then records `launched_from_draft` on launched rows that still have a job file and clears the file link on ALL rows. A re-run clears 0 and never re-imports a file. `ccc unlaunch` keys on `launched_from_draft`, not on the file.

**Cross-session file locks**

- `ccc handoff <file>` — commit+push a locked file, then release it for a waiting session.
- `ccc locks` · `ccc lock-release <file>` — list / force-release active locks.
- `ccc quiesce [<repo>] [-l] [-r] [-j]` — pause new starts in one repo and list what still
  runs there (needs a code-root resolver; see the top of this file).

**Install & housekeeping**

- `ccc install-hooks` · `ccc install-statusline` · `ccc install-commands` · `ccc install-shell` — the individual installers `ccc init` runs. `install-hooks` and `install-statusline` refuse (exit 1) before any write — no settings backup, no `statusline-chain.sh`, no settings write — when `settings.json` resolves into the Nix store or is not writable; preview with `--dry-run` and make the change in the file's declaration.
- `ccc daemon [--install|--uninstall|--status|--dry-run|-O STEP[,STEP]]` — the background housekeeper (launchd on macOS, systemd `--user` on Linux).
- `ccc resume-halted [--watch|--dry-run]` — auto-resume rate-limit-halted sessions once the limit resets.
- `ccc switch-on-limit` (`-s/--session`, `-c/--cwd`, `-t/--transcript`, `-D/--dry-run`) — the rate-limit FAILOVER for one halted session: move it to an account that still has quota instead of waiting for the reset. Spawned by the `StopFailure` hook the instant a turn dies on a limit, and called by the daemon as a backstop. `-D` prints the decision and changes nothing. Exit 0 = a switch was dispatched, 1 = nothing to do (the reason is printed and appended to `events.log`).
- `ccc continue-session state|template|drain|start|launch|abort|accept|status|collect|facts|lean-check` — hand a session's work to a NEW Claude Code session (its own session id, never `--resume`) from a handoff document; the cheap alternative to the same-session `switch-account` (`/…-cache-write-hit`), whose first turn re-writes the whole conversation into the other organization's prompt cache. `state [-s SID] [-j]` (read-only: AIM, unchecked sub-goals, cwd, account, observed model, `no_codex`, the in-flight inventory, lineage), `template` (the handoff template: the model writes only its three model sections), `collect [-s SID] [-j|-m] [-S] [-p capture|finalize] [-F]` (the code facts a handoff carries: `-m` previews and writes nothing, `-S` captures the in-flight work BEFORE the drain), `drain [-t SEC]` (blocks until the in-flight detector is clear, exit 1 on timeout), `start -A LABEL [-P/--pick] (-f FILE | -C/--capped | -F/--facts-only) [-I/--await-idle] [-X/--outside -s SID [-B/--allow-burst]] [-D/--drain SEC] [-s] [-O] [-E] [-w SEC] [-n] [-j]` (`-P` makes `-A` the base account and picks the successor's account by the relay rule of `ccc quota -n`; `-D` first waits ≤ 60 s for the in-flight detector to clear, else exit 1 with no transfer; `-w` is clamped so the call fits one 600 s Bash call; collect and freeze the facts, compose them with the model part, validate, launch the successor, wait for `accept`, finalize; `-j` prints JSON on a dry run `-n` only, a real start prints plain lines), `start … -L/--later -K/--key KEY [-F | -f FILE [-G/--source-gone]]` (store the validated handoff as a DEFERRED transfer and launch nothing; `-K` makes a retry idempotent, `-F` stores a facts-only salvage for a busy or gone source, `-G` prepares a handoff whose source is gone), `launch <transfer> [-w SEC] [-V iterm\|ghostty] [-I] [-y] [-n] [-j]` (launch an `authorized` deferred transfer as a NEW session; anything else refused; `-y`: you start it yourself; exit 75 = still waits for you), `accept <transfer> [-j]` (in the successor: runs `handoff_hooks`, then accepts), `status [<transfer>|-s SID] [-j|-l]` (state, snapshot, recovery step; `-l` prints the line that starts a stored handoff), `facts <transfer|sid> [-j] [-k KEY]` (read-only: the frozen facts snapshot a handoff was composed from, the place every size cut points to). `lean-check [-s SID] [-j] [-r SEC]` (read-only: may the relay hook hand over by code, `start --facts-only --await-idle` without a model-written turn? `ready` only with an AIM, a next step while the session answered within `-r` seconds (default 3600) or a `collect -S` capture that young, a valid required `handoff_facts` provider and an unconsumed relaunch record with a readable capsule per running subagent; one-line JSON `{"version": 1, "session_id", "ready", "missing": ["aim"|"next_action"|"facts_providers"|"capsule:<agent>"|"session"], "aim", "next_action": "next_step"|"capture"|"", "providers": [names], "agents": [{"id", "capsule"}]}`; exit 0 ready, 1 not; writes nothing, not even the stale-counter reset `state` does). Full story: "Hand a session to a new one" below. Shipped as `/cwork-to-cpriv`, `/cpriv-to-cwork`, `/cwork-continue-in-new-session` and `/cpriv-continue-in-new-session`.
- `ccc codex-switch` (`-t/--target`, `-n/--dry-run`, `-p/--pid`, `-i/--input`) · `ccc codex-switch-now` · `ccc codex-switch-exec <token> [-S]` — the Codex twin of `switch-account -N`: move a LIVE Codex TUI thread to another ChatGPT login (`CODEX_HOME`) in the same iTerm tab / tmux pane, zero model tokens, so it works after "Usage limit reached". Codex has no account beyond `$CODEX_HOME/auth.json`, so the move is: quit the TUI, port the thread's rollout into the target home, relaunch `codex … resume <thread>` there. The trigger is a `UserPromptSubmit` hook (client-side, runs BEFORE any request; its `{"decision":"block"}` cancels the prompt) — `$CODEX_HOME/hooks/codex-switch-hook.py` pipes the payload into `ccc codex-switch`, registered once in the shared `config.toml` with a `hooks.state` trust row per seat (the key embeds each seat's own config path; the hash is `sha256:` of the canonical JSON of the normalized handler, `codex-rs/hooks/src/engine/discovery.rs::hook_hash`). Type `/switch [seat[!]]` WITH a leading space (the composer rejects an unknown slash command; a leading space or a `/` inside the name bypasses that check), or `//switch`, `/switch/`, `switch`. The seat is a label (`default`/`private`/an extra), a `codex_seat_aliases` alias (`["work=default", "gl=private"]`) or the login e-mail; bare `/switch` takes the seat oracle's best OTHER seat (`codex_homes_in_order(probe=False)`: cooldowns, refusals, 100 % windows, pins, fill policy and the weekly `codex_seat_rota` all honoured — a seat whose week belongs to a colleague is never the automatic pick); an explicit seat the oracle does not list is refused unless spelled `<seat>!`, and the forced switch's note then names the block it overrode (`forced past ccc's seat oracle on 'default' (rota: 14.9.–20.9. used by alice)`). Planning (hook side) fails closed with the reason as the block: the `transcript_path` must be a real rollout under a registered seat whose `session_meta` names the thread; the codex process is the OUTERMOST exact-name `codex` ancestor, foreground on its tty, with a `CODEX_HOME` agreeing with the transcript's home — from Codex 0.179 the hook runs under the shared `codex app-server` daemon instead (no tty, its environment that of whichever tab started it), so the TUI is the foreground `codex` on a tty with the transcript's `CODEX_HOME` and the thread's cwd (`-C` or `$PWD`), an argv naming the thread breaking a tie, anything else refused as ambiguous, and `$TMUX_PANE`/`$ITERM_SESSION_ID` come from that TUI's environment; the target must be logged in, not hold the thread's writer lock (`flock` probe on `thread-writer-locks/<uuid>.lock`), its SQLite row (if any) must name the mirrored path, a `-p/--profile` must exist identically as `<home>/<name>.config.toml` there; `--remote` sessions and unknown codex options refuse (complete allow-list of 0.153.4's TUI options, before and after `resume`, `=`/attached-short spellings included; `-i`, positionals and `resume`'s selector flags are dropped). The launch is a 0600 record under `<app_home>/codex-switch/<token>.json` (exe, options, carried env — the launcher families `AI_* TP_* CCC_* CLAUDE_SESSION_* CODEX_*` minus Codex's storage-routing names and secret-shaped names; values never appear in reasons, logs or argv). `codex-switch-now` (detached) waits for the hook process to exit, re-binds the pid to the tab, types `/quit` (never a signal — the TUI has no SIGTERM handler), waits for the process to be gone, the tty to sit at a shell prompt twice a second apart and the source writer lock to be released (≤ 90 s: Codex 0.179's daemon unloads a thread ~60 s after its last TUI left; the prompt is re-checked after), then ports the rollout by PREFIX-MERGE (the target's existing copy must be a prefix after nulling `rate_limits` on both sides; its own bytes are kept so its seat telemetry and Codex's byte-offset history projection stay intact, only the new tail is scrubbed; a longer or differing copy is set aside as `*.switch-diverged-<ts>` and the switch refused) and types `ccc codex-switch-exec <token>`, which `execve`s codex under the target `CODEX_HOME`. Any failure after the source exited types `… -S` instead (the source seat comes back — the tab never ends dead); before it, the TUI is left alive. Everything lands in `events.log` (`codex-switch`) and, on abort, a desktop notification with the manual command. A `<thread>.pending` marker (240 s) refuses a second `/switch` while one is in flight. The relaunched session lands IDLE. Tests: `tests/test_codex_switch.py`.
- `ccc toggle-idle` · `ccc tab-symbol` · `ccc tag` · `ccc copilot-usage` · `ccc codex-usage` — mute idle popups / per-repo badge / typed @tags / refresh Copilot usage / refresh the live OpenAI Codex usage.
- `ccc restart-tui` — restart the running ccc TUI in its own tab (for automations that changed ccc's code/config).

Inside a Claude Code session the slash commands `/aim` `/next-step` `/done` `/block`
`/deadline` (plus `/aim-history`, `/subgoal-history`) drive the same actions from the
prompt; they are installed by `ccc init` / `ccc install-commands`. The same installer
also ships the **`ccc-mark-done-and-close`** skill (by default): when the user asks to
finish AND close the whole job — "mark this session as done", "we're done here — close
it" — it runs `ccc mark-done --close -q`, which marks the session done and then, once the
turn's Stop-hook chain has been OBSERVED drained, SIGTERMs the Claude process and closes
its terminal pane/tab. The wiring is the internal `ccc close-now --session <id> [--pid
<CLAUDE_PID>] [--iterm <id>]` command, spawned by the `release-locks` Stop hook once the
close request is atomically claimed. Same-event hooks run in PARALLEL, so `close-now`
cannot be ordered after a foreign auto-commit: it polls the process tree instead (two
clean scans `stop_barrier_settle_sec` apart, bounded by `stop_barrier_wait_sec`) and is
**fail-closed** — a timeout with hooks still running, an unreadable `ps`, an unresolvable
pid or a pid whose identity changed leaves the process and the tab ALIVE, with an
`events.log` line, a notification and exit 1. Right before the signal it looks for background
work as `switch-account` does (running agents, background commands that have not reported
back, an unreadable transcript); finished work, a subagent counter older than two minutes, a
keep-warm timer and the session's own `tp wake-wait` / `staff wait` doorbell do not count.
With `stop_barrier_enabled = false` it does not look. Last of all it asks for its close
request once more: withdrawn (`mark-done --undo`, or un-done in the TUI) or replaced since
then, it signals nothing and only logs. A *transient* refusal (hooks still
running, background work in flight, `ps` unreadable) hands the claimed arm
back (`Store.restore_close`): bound to the arm's
token and to the verified `pid:start` of that Claude process, with its ORIGINAL stamp, so
the same process's next Stop retries with every check — within the 10-minute TTL, never
extended. A turn that ends while `close-now` is still at work leaves the arm with it. The notification then says "re-armed until HH:MM; it closes after your NEXT turn
ends". With no tmux pane and no iTerm id, a session running under Ghostty has its tty bound
to exactly ONE Ghostty terminal before the final identity check; after the process exits
that terminal alone is closed (never its tab, so sibling splits survive), and the
`session-close` line in `events.log` says `terminal=ghostty-closed` or
`terminal=ghostty-unbound:<why>` (e.g. two terminals on the tty). A handed-off (relayed)
session is closed by the handoff closer instead: `close-now` adopts its close token and
runs the same idle-proof, drain, signal and close steps, keeping the token (or a close
debt) for a retry whenever the close is not proven. Its close-now first waits up to
`stop_barrier_wait_sec` (either barrier setting) for the bound source's registry status to
leave `busy` (Claude Code flips it only after the Stop chain exits) before the unchanged
stable-idle proof; the `--handoff-transfer` closers never wait, and `stop_barrier_enabled`
still controls only the drain. Every other refusal (pid gone or replaced, none resolvable) retires the arm, and so
do `--undo`, a new arm, a `switch-account -N` and any SessionStart other than `compact` /
`clear` (a new process); the notification then says to close the tab by hand or run
`/ccc-mark-done-and-close` again inside that session (`mark-done --close` from another
shell only arms a close nobody claims while the session sits idle). `ccc doctor`'s *Stop-hook timeout coverage*
check compares the longest declared foreign `Stop` timeout against `stop_barrier_wait_sec`
(the window the lock lease covers). Undo a mistaken close with `ccc mark-done --undo
--session <id>`, then `ccc resume <id>`.

### Ghostty support — what works, what needs a helper, what stays iTerm-only

Under `launcher = "ghostty"` (or a session whose recorded terminal is Ghostty). The detail
for each row is in the section it names.

| Area | In Ghostty |
|---|---|
| Close one terminal | `ccc close`, the Stop-chain close-now, the TUI close, the resume reap and the daemon reap close the ONE Ghostty terminal on the session's tty, only after the exit of that claude is proven. `terminal: tab` means that terminal is gone; a tab that holds other splits survives. A failure answers `terminal: none` with a reason and never falls back to a stale iTerm id (`ghostty-unbound:<why>`). See `ccc close`. |
| Typed input (`ccc send`, switch, park) | Needs the `term-open` helper (`term_open_cmd`); without it `no_input_channel`. A launcher reply `partial` or `uncertain` is never retyped. |
| Screen read (input-box guard) | Opt-in: `bridge_draft_read = true` enables the `write_screen_file` draft check; without it the guard fails closed with `input_not_ready` (`data.draft_check`). |
| Switch account (`-N`), Codex `/switch`, relaunch | Pick the live terminal backend first (a Ghostty tab with an inherited `ITERM_SESSION_ID` is typed into by its tty). Partial or uncertain delivery stops with a manual recovery instruction. |
| Park panel (`q`+`p`) | Attaches to a Ghostty session when the bridge can deliver there (recorded identity holds, helper found, draft check on while the input guard is); otherwise the header names the reason and the prompt becomes a separate job. |
| Peek | Transcript-backed: it reads the session's transcript, not the terminal. |
| Tab colour | iTerm2 only: Ghostty 1.4.0 has no per-tab colour. The TUI id chip and the wait marker remain. |
| Snapshot / restore | Sessions only: `ccc snapshot` saves the live Claude sessions and `restore-snapshot` resumes them in new tabs; no window geometry, splits or titles (see "Snapshot & restore"). |
| `update-window -D` | Runs a bounded read-only Ghostty probe (see "Diagnosing an unreachable Ghostty"); `ccc doctor` adds a drive-helper row. `-p` / `-P` are iTerm only (exit 2). |

### Peek — "what have I asked here?" (`ccc peek`)

> [!tip] Opening too slowly? The opt-in resident panel server (§ Parked prompts →
> *Resident panel server*) opens this panel and the q+p park panel in ≤ 0.2 s.

`ccc peek` resolves the iTerm tab you are looking at to the Claude session running
in it and shows a floating macOS panel titled **"ccc peek panel"** (so you can refer to
it by name). A **header** mirrors the Claude Code status
line so the panel is unambiguously "this tab": the tab's coloured emoji **badge**
(💙 / 🔵 / …), the **session id** painted on its tab-colour background (the same
colour the status line uses — the per-tab `iterm-tab-rgb` cache, repo colour as
fallback), and the **working directory**. Below it are **three tabs**:

- **prompts** — every *human* prompt of the session, oldest `(1)` at the top down to
  the most recent at the bottom (the view opens scrolled to the bottom), in a
  permanently-scrollable pane. Each prompt is headed by a `(N) ───…` **rule line**
  (number + separator on one line, in a distinct blue) followed by a blank line; the
  **newest prompt renders pronounced in bold gold** so the current ask always stands
  out. A prompt you typed **while Claude was working** is queued by the harness and
  stored in a different transcript shape (a `queued_command` attachment, not a user
  record) — it is listed too, at the point the queue delivered it. Your answers to
  Claude's **question tool** (`AskUserQuestion`) are listed as prompts too: each
  question with its header, every option marked `✅` (picked / ticked on a
  multi-select) or `⬜`, any typed "Other" answer as `✅ Other: …` and a note as
  `📝 …`. Background-task
  completion notices (`<task-notification>`) and cross-session messages from a peer
  session are **not** prompts and are filtered out — the list is what *you* typed only.
- **session** — the **full conversation**, terminal-like: each `## (N) you` prompt
  (numbering matches the prompts tab), Claude's replies, and dim `⏺ Tool(input…)` /
  `⎿ result…` one-liners for every tool call (results truncated to a few lines; no
  thinking blocks, no full tool outputs). It is the SAME canonical render `ccc show -t` prints (`command_center/sessionmd.py` is
  the single source), capped at 512 KiB keeping the newest whole turns (`showing last N of M
  turns` note when trimmed).
- **aim** — the session's AIM (done-condition) history, oldest first with the current
  AIM marked `← current`, including each revision's score and short label.

**Parked / done sessions**: when the focused tab is the **ccc TUI itself**, the panel
resolves the TUI's *selected row* instead (the same `jump_selected` state `f+j` uses)
— so `s`+`p` on the ccc tab peeks at any parked, running or done session without a
live tab. (Checked before the tab-UUID map, so a stale UUID recorded on the ccc tab
can never shadow the selected row.) Inside the TUI you can also just type the **`sp`
chord** (`s` then `p`, like the other two-key chords `sh` / `os` / `ah`): it spawns
`ccc peek --session <highlighted-row-id>` directly, so it always hits the row under
the cursor regardless of tty/uuid detection — the reliable in-TUI path, versus the
global Karabiner `s`+`p` which needs a *simultaneous* press to fire.

`←` / `→` switch tabs; **⌘C** copies the visible tab (the selection if you made one,
otherwise the whole body). **`/`** or **⌘F** starts an incremental **search** over the
visible tab — every match is highlighted amber, the current one orange, with a `n/total`
counter; **Return** / **⇧Return** step to the next / previous match (search follows you
across tabs), **⌫** edits the query, **⎋** leaves search (a second **⎋** closes). When
not searching, **Space**, **Return** or **Escape** close the panel — and it also
**closes on click-away** (the moment you click the terminal or any other window), so it
never lingers in the foreground; clicking inside the panel keeps it open. The **✕** button
in the top-right corner closes it by mouse when neither of those works. The frontmost
terminal (iTerm2, Ghostty or Terminal.app) comes from `lsappinfo` (no Automation grant);
only THAT terminal is asked for its focused tab. The mapping tries the `iterm_session_id`
(the `$ITERM_SESSION_ID` tab UUID) ccc records per iTerm session, then the claude
processes on the focused tab's **tty** (any terminal), checked against the terminal
registry: a tracked session is shown only while the claude process ccc recorded for it
(pid + start time) still runs on that tty. A tty reused by another process makes the panel
say `not shown — …` instead of guessing. The AIM
history (and the badge/colour) come from ccc's store, so they are only populated for a
tab ccc tracks (the cwd fallback for an untracked tab shows prompts only, coloured by
the repo). The AppKit panel (PyObjC, macOS-only dependency) is imported lazily, so no
other `ccc` command pays its cost. `--print` prints the prompts to stdout instead of
showing the panel.

It is wired to a **Karabiner** chord — **hold `s`, then tap `p` while `s` is still
down**, only while a terminal (iTerm2, Ghostty, Terminal.app) is frontmost. This mirrors the existing movement-layer
idiom (`simultaneous [s, …]`, strict key-down order, 500 ms threshold); the rule
runs `ccc peek` and lives in your `karabiner.json`. Typing `sp` normally is unaffected unless `s` is held down.

### Jump — a one-key toggle between ccc and your session (`ccc jump`)

`ccc jump` is **context-aware** — tapping the chord flips you back and forth between
the command center and the tab you came from:

- **In a Claude session tab** → the live TUI moves its cursor onto *that* session's
  row, then the ccc tab comes forward.
- **In the ccc tab** → it does what the TUI's **`r`** does: brings the
  currently-selected session's tab forward (or resumes it in a new tab if its tab is
  gone). Arrow to any row first and `f+j` jumps to *that* session.
- **In another app** (or with `--no-toggle`) → it just brings ccc forward; if no TUI
  is running it opens one (`--no-launch` suppresses that and exits non-zero).

So from a session you go to ccc-with-that-row-selected, and from ccc you go straight
back — `f+j` · `f+j` round-trips, in iTerm2, Ghostty and Terminal.app. The TUI tab is
located by the bare `ccc` process's controlling **tty** (`ps` → the terminal's tty of the
tab) — title-independent, so renamed/badged tabs still match; it falls back to the
`tab_title` (e.g. `!!!`). Every focus re-checks the terminal registry first (the
session's recorded claude pid, its start time and tty): a tty that now belongs to another
process is never selected or focused.

**Fast path (a live TUI is running).** `ccc jump` hands the *whole* toggle to the
resident TUI — the out-of-process chord run only writes a one-byte request verb and
returns (~80 ms), skipping its own `ps` scan and the AppleScript window walk (~1 s over
many tabs). The TUI does the toggle in-process; under iTerm2 over **iTerm2's Python API**:
a warm, long-lived websocket makes focus-refresh, session-by-id lookup, and activation
sub-millisecond, so the whole f+j lands in ~0.2 s (Ghostty and Terminal.app answer one
AppleScript query for the focused tab's tty instead). The iTerm2 speed-up needs the bundled
`iterm2` package **and** iTerm's *Settings → General → Magic → Enable Python API*
turned on. When no TUI is running, the API is off/unavailable, or you pass
`--no-toggle`, `ccc jump` falls back to the original AppleScript path described above —
it must work with no TUI at all.

Coordination with the live TUI is a handful of tiny files under
`$CLAUDE_HOME/command-center/` (`jumpstate`): the TUI publishes its cursor's session
(`jump_selected`) and its own identity (`jump_tui`, `pid|iterm_session_id`, enabling the
fast path), and consumes a cursor-move request (`jump_request`), the whole-toggle verb
(`jump_toggle`), or the restart verb (`jump_restart`, see `ccc restart-tui` below). They
are polled every **0.1 s** (an idle tick is three `stat` calls; a file is read only once it
exists), so the jump feels instant — and that cadence (not a slow osascript walk) now bounds the
perceived f+j latency. The frontmost-app check uses `lsappinfo` (no Accessibility
prompt).

It is wired to a **global Karabiner** chord — **hold `f`, then tap `j` while `f` is
still down** — mirroring the `s+p` peek idiom (`simultaneous [f, j]`, strict
key-down order, 500 ms threshold) but with **no frontmost-app condition**, so it
works everywhere. The chord shadows the redundant `f`-layer `f+j → ↓`; the `s`-layer
still provides `s+j → ↓`, so vim-down is not lost. Revert by removing the
`Global: f+j … ccc jump` rule from `karabiner.json` (a timestamped
`karabiner.pre-ccc-jump.*.bak.json` backup sits beside it).

> **The TUI half needs a restart to activate.** `ccc` is installed editable, but the
> *running* TUI loaded its code at launch — quit (`q`) and relaunch `ccc` once so it
> starts publishing its selection and polling for jump requests.

#### Restart the TUI in place (`ccc restart-tui`)

`ccc restart-tui` automates that "quit and relaunch" step for **automations** — a Claude
session (or any script) that just edited ccc's code or config on an editable install and
needs the running TUI to pick it up. It reuses the jump plumbing: it writes the
`jump_restart` verb, the live TUI's 0.1 s poll consumes it, exits cleanly, and — once
Textual has restored the terminal — the process **re-execs itself in place**
(`os.execv`/`execvp`), so the TUI comes back up in its **own terminal tab** with the new
code, no new window or manual keystroke. It exits **0** once the TUI has restarted (the
request was consumed and a live TUI re-registered), and **1** when no TUI is running or
the restart did not complete within 25 s. It is an internal-style command (no TUI key, no
footer entry). A leftover restart request is always cleared on TUI startup, so a stale
file can never loop-restart a freshly launched TUI.

**Liveness watchdog.** The TUI runs a plain daemon thread (`watchdog.py`, not a Textual
timer — those are the first casualty of a wedge) that the 0.1 s poll beats. If the
heartbeat stops for 120 s while the app is not exiting, or an exit (quit / restart) has
not finished within 10 s, the TUI is wedged: the watchdog appends a report — the app's
state flags plus a `faulthandler` dump of **every thread's Python stack** — to
`$CCC_HOME/command-center/tui-watchdog.log`, restores the terminal, and then re-execs
the TUI in place (a stall, or a hung restart) or finishes the quit. At most three
consecutive watchdog re-execs (`$CCC_TUI_WATCHDOG_RESTARTS`, reset by the first applied
refresh) — past that it exits 1 and names the log. `kill -USR1 <pid>` writes the same
all-thread stack dump on demand. Why: on 2026-09-02 a shutdown hung before `Unmount`
and the last frame sat on screen for hours — ages, next-steps and progress bars frozen
while the store (and the status line) moved on, and `ccc restart-tui` could not help
because the poll that consumes its request was dead too. The 25 s `restart-tui` budget
covers that heal.

In the TUI, **`d`** marks the selected session done (its in-session `Status:` line
shows `done` on that session's next render). If the session is still live, `d` then
asks whether to close it — confirming SIGTERMs the process and closes its iTerm
pane, taking the whole tab with it when that was the only pane.

Navigate with **`↑/↓`** (whole-row highlight); in whole-row mode **`Enter`** **resumes /
switches to the session's tab** (same as `r` — a LIVE tab is focused, a PARKED session
resumes in a new tab, a FUTURE job launches). Press **`←/→`** to cycle a single-cell
cursor across the editable columns (`/aim` · `/next-step` · `progress`, wrapping at either
end); there **`Enter`** edits one inline — on the **progress bar** it asks for a **manual
percentage** (0-100; blank returns the bar to auto = the sub-goal ratio) — `↑/↓` (or
`Esc`) snap back to whole-row selection. The
**word-back / word-forward** keys (`Option+←/→`, which iTerm
sends as `Esc b`/`Esc f` → Textual `ctrl+←/→`) **jump three rows down / up** (wrapping
around at the top/bottom). The single keys `a` `n` `D` `b` still edit a field directly,
and **`e`** edits the fields **in place** — the `job details:` **layout does not change** (the
divider reads `job details (e to edit):`, the `e` gilded gold); the editable lines simply gain a
cursor (the focused line is tinted — that tint shows immediately on `e`, scrolled into view — no
boxes, no popup). While editing, `Tab` is **confined to the detail pane**: it cycles the fields
plus the read-only **`Status:` head** as an extra stop (tinted too, scrolls the pane to its top),
so the top of the pane is always reachable; it never escapes into the session table. The head
also **compacts** while editing — its models/account readout, `Scheduled for:` line and
*Prompt to run* body drop out, since those are exactly the form's editable rows (every option
shows once). In multi-account mode the form's top **`/account`** row (a private / work dropdown)
moves **any** row — future job, parked or finished session, live session — between the accounts;
what that means per row kind is under *Home-icon marker* in Multi-account. **`↑/↓`** move between the one-line fields
(**`/next-step` · `/deadline` · `progress %` · `/block`**); the **AIM**, the **sub-goal checklist**
and the future-job **prompt to run** are borderless **multi-line** fields that grow to fit
(**`Tab`** leaves them). **`progress %`** sets a manual bar override (blank = auto from sub-goals;
cleared when the session is marked done). The **sub-goals** field edits the checklist one item per
line — **add or delete lines** freely, ticks carry over by text — and a manual edit labels the
checklist **`manual`** (instead of e.g. `auto (claude-haiku-4-5)`) in the detail pane. For a
**future job** you also edit the **folder/repo** it runs in (category→repo picker). Type to edit,
and **`Esc`** saves every changed field and returns focus to the session table — **clearing the AIM
warns first** (it is never lost: every AIM stays in aim-history). Ticking stays on `Space`
or `ccc check`; the bottom checklist (with its tick state) stays put
(**`/deadline` & `/block` are no longer table columns** — set them with `D` / `b` or via
`e`; their full values, and the deadline badge, show in the detail pane). The narrow **version column**
(third, just before the repo name) shows the **patch part of the Claude Code version** that
last wrote the session's transcript (`193` of `2.1.193`) — live sessions are stamped on every
reconcile, parked/legacy rows are self-healed by a daemon backfill, and a session with no
on-disk transcript shows blank. A session using
`/codex-implement-task-and-claude-review` shows an inverse **`OAI`** badge there instead,
including manually-invoked workflow sessions detected from the transcript. That column's
header carries the **`head:`** label — it both names
the version column and, like the footer's `keys:`, names the whole column-header line (which is why
the importance `!`/`!!`/`!!!` column to its left has no heading of its own). Right of the repo
name the **`id` column** mimics the Claude Code status line: the tab's **emoji badge** and the
**first 4 chars of the session id** form **one contiguous chip** — a single run painted on
that tab's **colour** (the per-tab `iterm-tab-rgb` cache, else the repo colour) with black or
white text picked by luminance, no uncoloured gap between badge and id. Only a row whose
**tab is actually open** is painted: a parked (`☾`), finished or failed row — and a future job,
which shows its blue 4-hex display hash — keeps its badge but gets **no background**, so the
colour reads as "this session is on screen right now". Two open tabs that would show the same
colour are automatically pulled apart (see
[Tab badges](#tab-badges-telling-same-folder-sessions-apart)). The **`/aim` column
auto-stretches** to fill the leftover row width so the trailing **`progress` column is
pinned flush to the right edge** (it crops the AIM text to whatever fits and re-fits on
resize). The `/aim`, `/next-step` and
`/block` editors open as a **large, soft-wrapping editor** so a long, multi-line value is
fully visible without scrolling — there **`Enter` inserts a newline**, **`Ctrl+S` saves**,
`Esc` cancels, and **`Tab` completes the current `@tag`** (`/deadline` stays a one-line
field that `Enter` submits). **DONE** sessions are **hidden by default** (toggle with the
`td` chord) and **FUTURE jobs are shown by default** (toggle with `tf`); a session **waiting
for input** shows its
`⏸` indicator in **red**. A session **halted by a Claude rate limit** — its last turn
ended in a "You've hit your … limit ·" API error (the 5-hour *session* or 7-day *weekly*
window) — shows a **red `||`** instead (status `halted`); it clears automatically once the
session **successfully** resumes past the limit (a non-error assistant turn lands).
Detection reads the transcript tail and keys on the **last *assistant* record** being a
genuine API-error: a queued "continue", a background task-notification, or any other
trailing *user* record arriving while still rate-limited does **not** clear it — otherwise
the indicator would flip-flop between `halted` and `working` during the wait, with no
work actually happening. A prompt that merely *quotes* the phrase never trips it. A
Codex-workflow session waiting on an exhausted OpenAI Codex usage window shows `😴`
instead; it is lower-precedence than active/waiting/halted states and lower than
`💤` snoozed when a live background task still exists.

Press **`?`** (or `h`) for the full key reference. The footer shows **`toggle`** (the `t`
leader); the **`td`** chord (type `t` then `d`) shows/hides DONE sessions, **`tf`** (`t`
then `f`) shows/hides FUTURE jobs, and **`ti`** (`t` then `i`) mutes/unmutes Claude Code's
idle "waiting for input" macOS popups (it flips the native `agentPushNotifEnabled` in
`settings.json` — global, ON by default; also `ccc toggle-idle`). When `settings.json` is
declared read-only (a config manager builds it), set `idle_overlay_path` to a writable JSON
file: the toggle then writes only that overlay (the one allowlisted key, mode 0600, a temp
file and a rename), never `settings.json`, and reads it back first, then the default
account's declared value. A launcher must pass the overlay to new sessions
(`claude --settings <overlay>`, or merged into its own generated settings file); ccc's direct launches
(`resume`, `fire-attached`, `fire-await`, `start-job`, `claude-session-continue`) pass it
themselves when no startup-prompt flags are added, and print one line instead when the
command brings its own `--settings`. A session started any other way keeps the declared
value; `ti` and `ccc toggle-idle` say so. Two more `t…` chords act on
the highlighted row: **`tp`** / **`tw`** set its Claude account to private / work (see
*Home-icon marker* under Multi-account). Pressing `t` alone briefly lists the available chords. **`u`** undoes the last action (close, done, toggles, account switch, sub-goal tick), walking back up to 20 steps. The bottom footer hint line — prefixed **`keys:`** — lists **the commands that opt
in (any with a `footer_pos`), each with its key gilded gold** — single letters in place
(`/`**a**`im`) and two-key chords with both letters gilded (**a**im-**h**istory = `ah`,
**s**ubgoal-**h**istory = `sh`). A few keys are deliberately kept out of this line to keep
it short (e.g. **`K`**eep) and live only in the help menu. Every keystroke, that footer line,
the column-header mnemonics and the help are generated from one registry
(`command_center/views/commands.py`), so a command added there (with a `footer_pos`) surfaces
everywhere at once — it can never be wired in one place and forgotten in another.

**Named UI parts.** So each region can be referred to by name (when talking about the TUI
with a person or an LLM), the major parts carry a `name:`-style label, mirroring the footer's
long-standing **`keys:`** prefix:

| Name           | Where                                                                       |
| :------------- | :-------------------------------------------------------------------------- |
| `head:`        | the column-header line at the top of the session table (was the `!` column) |
| `keys:`        | the bottom footer hint line (the commands with a `footer_pos`)              |
| `job details:` | the divider above the detail pane (the bottom half of the screen)           |
| usage cards    | `Claude` · `Codex` · `GitHub Copilot <model>` (top-right of the detail pane) |

There is **no top title bar** — the table (with its `head:` line) is the topmost widget, so
the screen opens straight onto the sessions. The same names are listed under **Named parts**
in the in-TUI help (`?`).

![the ccc detail pane (job details:): the selected session's AIM, its concreteness score, the sub-goal checklist, the next step, and the stacked Claude / Codex / GitHub Copilot subscription-usage cards](img/tui-detail.svg)

### Snapshot & restore — survive a reboot with your desk intact (`ccc snapshot`)

A macOS update is about to take the machine down and you have eleven Claude sessions,
three `vim`s and an `htop` spread across four iTerm windows. `ccc snapshot` writes the
*shape* of that desk to a JSON file; after the reboot `ccc restore-snapshot` rebuilds it.

**What is captured.** Every iTerm2 window (its frame and which tab was selected), every
tab with the **title iTerm displays for it** (the shell's/ccc's OSC 1 title, or a tab-level
"Edit Tab Title" override, flagged as such — not the pane's profile-derived name), and each
tab's **split topology** — read from `tab.root`'s splitter tree, so pane
*order* is preserved (`tab.sessions` is unordered and is never used for layout). Per pane
one of three things:

- **a Claude session** — matched to Claude Code's live session registry by the pane UUID
  first (the `iterm_session_id` ccc already stores), then by the live process's tty, then
  by a registry pid on the pane's foreground process chain — accepted only when that
  process runs the Claude CLI and its argv names no OTHER session (a registry file can
  outlive its process, and the pid be reused). When the registry yields
  nothing (2026-10-27: every Claude pane of two captures was recorded as a plain command,
  tp#1317), a foreground **`claude`** process is still recorded as a Claude session: its id
  comes from the exact argv (`--session-id X`, `--resume X`, `-r X`, `=` forms; only before
  a bare `--`; never with `--fork-session`), else from the open (not done, not archived)
  ccc store row whose `last_seen_pid` is that process **and** whose tab is this pane — a
  pid alone is reused and a tab outlives its sessions, so one fact alone names nothing.
  Stored as its session id **plus the account** (`config_dir`) it
  was running under and its `no_codex` pin — taken from the row of THAT id only, never
  from another session's row. `matched` records which join fired (`uuid`, `tty`, `pid`,
  `argv`, `store`; diagnostic only), and the file's `registry_live` how
  many live sessions the registry reported. A `claude` with no recoverable id stays a
  command (restore prints a note).
- **a command** — the foreground program's **exact `argv`**, read straight out of the
  kernel (`sysctl KERN_PROCARGS2`), never re-parsed from a display string. An **ancestor
  rule** walks up from the foreground process toward the login shell and keeps the
  *highest* allowlisted ancestor, so `man git` wins over the `less` child that actually
  owns the terminal. The pane's cwd comes from one batched `lsof`.
- **a shell** — nothing in the foreground (or a program whose `argv` could not be read):
  just the cwd, plus a note naming what was there.

Snapshots live in `$CLAUDE_HOME/command-center/snapshots/` (dir `0700`, files `0600`,
written `mkstemp` + `os.replace` so a file is never half-written) as
`<YYYYmmdd-HHMMSS>.json`, with `-2`, `-3` … on a same-second collision. There is no
`latest.json`: "latest" is resolved as the newest file at restore time. `ccc snapshot -l`
lists what you have (name, age, window/tab/pane counts, how many are Claude sessions);
`ccc snapshot -n` prints the capture — tab titles and per-pane classification, with the
`via <join>` of each Claude pane and the registry's live count — without writing.

**What restore does.** `ccc restore-snapshot` (no argument = the newest snapshot; a bare
name resolves in the snapshots dir with or without `.json`; anything containing `/` is
used as a path) prints the snapshot's age, then plans every pane:

| Pane | Action |
| :--- | :----- |
| Claude session, already live | left alone — `already running — skipped` |
| Claude session, resume blocked | **error** pane: only `cd <cwd>`, with the reason |
| Claude session, clean | `cd <cwd> && claude --resume <id>`, prefixed with the account pin |
| legacy `command` pane running `claude` with an id (`--session-id`/`--resume`/`-r`) | upgraded in memory to a Claude session (account + `no_codex` from the ccc store row of that id, else the account of that id's own registry entry unless it is a D9 conflict, else blank) and planned by the three Claude rows above; the file is not rewritten |
| `claude` with no recoverable id | `cd <cwd>` + a printed note — never re-run, even if `claude` is allowlisted |
| command on the allowlist | `cd <cwd> && <argv re-quoted element by element>` |
| command not on the allowlist | `cd <cwd>` + a printed `[ccc-restore] was running: …` note |
| shell / unreadable argv | `cd <cwd>` (+ the note when we know what ran) |
| cwd gone from disk | nothing is run; the pane is reported as degraded (not an error) |

"Resume blocked" is the **same** `core.resume_blockers` pre-flight `ccc resume` uses:
an unknown account while several are configured, an id live under two accounts at once,
or no transcript on disk. So a restore can never bill the wrong seat or exec a doomed
`claude --resume`, and the wording is identical on both surfaces.

Execution is **two-phase**: first the *whole* empty layout is built (windows in order,
frames best-effort, tabs, then each tab's splits rebuilt recursively — child 0 keeps the
pane it was handed, each later child is split off the previous one), then every pane
receives its command and its title back: a tab-level override is re-applied to the tab
(`async_set_title` with the override's own interpolated expression,
`titleOverrideFormat`), any other recorded tab title is written into the tab's first pane
as OSC 1 (the escape `iterm-set-tabtitle.py` and ccc use, so ccc's later badge updates
still replace it; C0/C1 control characters stripped) once the typed program has taken
the foreground — so the shell's own `cd` title hook cannot overwrite it — and a snapshot
without tab titles falls back to each pane's name, Claude panes included (they run with
`CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1`). A title that cannot be set is a `warning:` on
stderr, never a failed restore. A failure
half-way therefore leaves a usable, if bare, desk rather than a half-typed one; per-pane
failures are collected and reported — including a tab iTerm hands back without a
session, which counts as a failure for each of its panes rather than a silent skip.
Commands are typed as soon as the pane exists: the tty queues them until the shell has
finished its startup files, so a slow `.zshrc` costs nothing. **Exit 0** = everything
restored or cleanly skipped; **1** = any pane errored (or a guard refused).

**Guards.**

- `-n/--dry-run` prints the full window/tab/pane plan and touches iTerm not at all.
- macOS restores app windows *itself* after a reboot, and restoring on top of that
  silently **duplicates** the layout. So restore counts the panes iTerm already has
  besides the one you are typing in (identified via `$ITERM_SESSION_ID`) and **refuses**
  while any exist — `-y/--yes` overrides.
- `launcher = "tmux"` refuses with a pointer at `tmux attach` (tmux persists its own
  layout); a missing iTerm2 Python API refuses naming
  *Settings → General → Magic → Enable Python API*.

**Config.** `snapshot_restore_commands` (list) is the allowlist of programs a pane may
**re-run** from its captured argv — default
`["vi", "vim", "nvim", "less", "man", "tail", "htop", "btop", "top", "ccc", "ssh"]`.
Anything else only ever gets *printed*. Matching **sees through interpreter wrappers**: a
`#!`-script is exec'd as `<interpreter> <script> …`, so a `python`/`python3*`/`perl`/
`ruby`/`node`/`bun` argv0 is matched by the **script's** basename instead — which is what
makes the `ccc` entry relaunch the TUI (really `python3 …/bin/ccc`). An interpreter with
no script (`python3 -m http.server`) stays matched as `python3`, and what gets re-run is
always the full exact argv, interpreter included.

**Safety model in one line:** a restored command is rebuilt exclusively from exact
kernel-read `argv` of your own processes, re-quoted per element with `shlex.quote`;
free-text fields are never executed, only `printf`-ed.

**v1 limitations** (deliberate):

- No periodic snapshot. The only automatic one is taken by `ccc reboot-park` at the start
  of a macOS update park (see "macOS update restart" below); otherwise you run it before
  the reboot. A park's sessions go on as NEW sessions through `ccc reboot-resume`, not
  through `restore-snapshot`.
- The full layout needs `launcher = "iterm"` and its Python API; no AppleScript,
  Terminal.app or tmux backend (`launcher = "tmux"` refuses: tmux keeps its own layout).
- **Any other launcher** (`ghostty`, `term-open`) takes the *launcher path*: `ccc snapshot`
  saves the list of live interactive Claude sessions (`"layout": "sessions"`, one tab
  each, no frame) and `restore-snapshot` resumes each one not already live in a new tab
  through the launcher, on its own account with its Codex opt-out and launch profile.
  **Window geometry, splits, tab titles and non-Claude panes are dropped** (an iTerm
  snapshot restored this way skips its non-Claude panes); live sessions are skipped, so
  the `-y` guard does not apply. This path never imports the iTerm2 modules.
- Split *topology* is restored, pane **sizes** are not; profiles are not; a frame that
  will not apply (multi-monitor) is skipped silently.
- Natively-restored panes are not adopted or reused — hence the guard above; a
  deliberate double restore duplicates non-Claude tabs.
- Codex CLI panes come back as a shell + note (there is no reliable `codex resume` map).
- A tmux session running *inside* an iTerm pane is not descended into.

### macOS update restart — park before, go on in new sessions (`ccc update-window`)

macOS installs an automatic update at night and restarts the machine; every Claude session
that was running dies mid-thought. `ccc update-window` parks them first: each interactive
session writes a handoff and is closed cleanly. After the restart one tab per handoff shows
the line that starts a **NEW session from that handoff** (a deferred `continue-session`
transfer). You type it: no session starts by itself, no old conversation is reopened and no
prompt is typed into one. Headless work
(tp dispatcher launches, `cc-worker.py` workers) checkpoints through its own executor. The
feature is inert until you install the agent.

**The window and the tick.** `ccc update-window [-n] [-F] [-j]` is one time-aware tick, run
every 30 min, at login and at the window's opening time by the launchd agent
`<prefix>.ccc-update-window` (`StartInterval` 1800 + `RunAtLoad` + a `StartCalendarInterval`
at the opening). `ccc install-update-window [-n] [-u]` writes its plist to
`~/Library/LaunchAgents/` (`-n` prints it); load it with `launchctl bootstrap gui/<uid>
<plist>`. One tick decides from the clock, the boot id and the open park manifests:

| Situation | Action |
| :-- | :-- |
| no open manifest, inside the night window (`update_window`, default `"01:00-06:00"` local), gate true | take the tp hold, then `ccc reboot-park` with its token |
| no open manifest, gate false or outside the window | nothing (a late wake never parks) |
| open manifest, boot id changed | `ccc reboot-resume` (post-reboot mode) |
| open manifest, boot ids not comparable (one unreadable, or an old `kern.boottime` value) | an error for that manifest (exit 1), nothing changed in it |
| open manifest, same boot, still inside its window | rescan for sessions started since the inventory, park them in the same generation, wait |
| open manifest, same boot, park interrupted | continue it (`ccc reboot-park -g <generation>`) |
| open manifest another process parks or resumes right now | wait (no error) |
| open manifest, same boot, its window over | `ccc reboot-resume` (same-boot mode: the restart did not happen) |

The **gate** is `AutomaticallyInstallMacOSUpdates = 1` in
`/Library/Preferences/com.apple.SoftwareUpdate` plus a pending restart-required update
(`softwareupdate --list --no-scan`, an `Action: restart` entry, timeout 120 s); `-F/--force`
takes it as true (the window still applies). `-n` decides and prints, changes and logs
nothing. Every real tick appends one JSON line to
`$CLAUDE_HOME/command-center/update-window.log` (`0600`, rotated to `.1` past 1 MiB), with
its `coverage_failures` (a failed gate probe, the headless ledger's open coverage failures
— a failed census, request or status read, an `unresolved` worker, a box launch no worker
carries, a local `tp drive -p` child — a **late wake** — no tick for over 65 min across the window opening — and a session
found after the park deadline) and its `reservation_cleanup`.

**Hold and token.** A park (`-F` included) REQUIRES the tp hold `tp hold none -U
<window end + 1 h> -r "macOS update window"`: no `tp` or a refused hold means no park and a
`hold_refused` log line (exit 1). `none` is no repo: the hold is the mark of one park at a
time and stops no landing. Its token, the window, the window end and the hold end
are recorded in the manifest beside the park deadline, so a continued run never extends
them (the recorded window end wins over a changed config). A park that fails before its
manifest is written releases the hold again; otherwise `ccc reboot-resume` releases it once
every entry is resolved (a transient error is retried by the next run; a hold that already
expired or was released is a terminal result).

**Headless checkpoints (the headless park ledger).** Once the manifest is durable the tick
takes a census — `tp hold -s -j` (`launches`: every launch leased or running, with its attempt
and pid), `cc-worker.py list -n -j` (every worker with cc-worker's own `reboot_candidate`)
and the local process table — and asks each new entry once: `tp dispatch reboot-checkpoint
-l <launch> -g <generation> -j` and `cc-worker.py reboot-checkpoint -w <worker> -g
<generation> -e <worker generation> -j`. Entries are keyed by (launch, attempt) and
(worker, generation): a new attempt or worker generation is a new entry. Each JSON reply is
parsed (`requested`, `already`, `checkpointed`, `skipped` with tp's reason, `duplicate`,
`reported`, `refused` with its exit code and reason, `unreadable`) and saved in the
manifest under `headless` before the next request; a refused or unreadable request is
retried by the next pass. A worker `absent` (an old unleased row) is skipped; `unresolved`
(or a cc-worker without candidacy) is a coverage failure. tp's `skipped` for a box launch
routes it to the worker whose reply names that launch; a box launch no worker carries is a
coverage failure. A plain local `tp drive -p` child (it bypasses the leased executor) is
reported as an uncovered coverage failure. An executor that is not installed is skipped.

The ledger is polled while the interactive park runs (at most once a minute, once more
after its finish) and by every later tick of the open generation inside its window. An
entry is done only by a proven outcome: `checkpointed_exited` (a launch: this park's
request listed by `tp dispatch reboot-checkpoint -s -g <generation> -j` and the attempt's
own record in `tp launch show <launch> -j` ended `requeue` code `reboot`; a worker: its
`reboot-checkpoint -s` row for this park and generation carries the checkpoint; both plus
the old process's exit), `completed` (the attempt or worker ended on its own, plus the
exit) or `lease_returned` (the attempt was handed back before admission). tp's `settled`
(the row moved past the attempt), an empty census, an unreadable status or plain
disappearance from the running lists never count. Every tick that parked, continued or
polled a generation reports the final readout: `headless` (entries with ids and outcomes,
the census, the coverage failures; no token, prompt or capsule content) and
`headless_ready` — true only when every census entry is done by a proven outcome and
nothing is uncovered (at the top of the record for a new park, on the manifest step
otherwise).

**The manifest.** `ccc reboot-park [-n] [-a] [-d MIN] [-o SID] [-g ID] [-t TOKEN] [-j]` first takes
a `ccc snapshot`, then writes `$CLAUDE_HOME/command-center/reboot-park/<generation>.json`
(dir `0700`, file `0600`, atomic + fsync) BEFORE anything is typed anywhere: boot id
(`kern.bootsessionuuid`; Linux: `/proc`'s `boot_id`), generation, hold token, snapshot name, window and deadline, and a park
request for EVERY live interactive Claude session (UUID, account directory and its unique
configured label, `no_codex`, cwd, iTerm tab/pane, pid, tty). A session whose account is
unknown, ambiguous or conflicted is recorded `refused` with the reason, never dropped;
headless and background sessions are not inventoried. `active.json` beside the manifests
marks the generation open for the hooks. `-d` is the deadline (default 20 min), `-o`
parks only the named sessions (idle or not), `-a` parks idle sessions too, `-g` names the generation (an existing manifest of this boot
is continued from its recorded states, no new snapshot or inventory), `-t` records the hold
token, `-n` prints the inventory and changes nothing.

**Running sessions only — a cold session stays cold.** The tick and `ccc reboot-park`
(without `-a` or `-o`) park only the sessions that are RUNNING at the inventory. Fail safe:
only a session proven idle (registry `idle`, or `shell` with no open turn, and nothing in
flight) is skipped. RUNNING = not proven idle (registry `busy`, `shell` with an open turn,
`waiting`: a permission prompt or a question the model asked holds a turn that has not ended,
`blocked`: it needs a person before it continues, a missing or unknown status, or a registry
entry that does not read back) or with anything in flight by the in-flight
inventory `continue-session` uses (a background Bash or Monitor task, a subagent, a child
`claude`, or anything unreadable: fail closed). Only the session's own pure waits do not count:
a background command that is exactly its `tp wake-wait -S <its id>` doorbell or its keep-warm
timer (`cc-keepwarm.sh`, `keep-warm-guard.py -T`); one chained with anything else is work. The
same rule decides when a session is asked, prepared and closed. At this inventory the doorbell
still counts as running (that session waits for work and would not come back by itself); `ccc
prepare-restart`, which reopens idle sessions, treats it as idle. Every other session — its turn ended and it waits at
its prompt for your next message, nothing in flight, however warm its cache — is recorded
`idle_skipped`: it is never asked (a park request would re-write a cold cache with the whole
context), never closed, gets no transfer and is NOT relaunched after the restart; you bring it
back yourself if you want it. A skipped session that starts working while the generation is
open (its Stop hook fires at a turn boundary, or a pass no longer sees it idle, a permission
prompt included) is promoted back to `pending` and parked like any other; a session started after
the inventory is parked regardless. The manifest records the choice as `skip_idle`.

**Park request and delivery.** The request says: macOS update restart; start no new work,
stop or wait for your subagents and background tasks; fill the continue-session handoff
template (`ccc continue-session template`) into `<manifest dir>/<generation>/<sid>.md`;
you come back as a NEW session started from that file, not resumed; then end the turn. An
**idle** session gets it through `ccc send`'s path, only into a provably empty input box and
after a user-activity check. A **busy** session gets it from its Stop hook, which claims the
generation's request once at the next turn boundary (an `O_EXCL` claim file the parker
takes too, so a session is asked once, by exactly one channel); a turn that never ends stays
`pending` until the deadline. **Late arrivals**: every pass rescans the live registry, and
the `SessionStart` hook enrolls a session started while the generation is open.

**Park states**, each written durably before the next side effect:

| State | Meaning |
| :-- | :-- |
| `refused` | unknown / ambiguous / conflicted account; never asked |
| `idle_skipped` | not running at the inventory: never asked, never closed, no transfer, not relaunched (promoted to `pending` if it starts working while the generation is open) |
| `pending` | recorded, not asked yet (or a busy turn that has not ended) |
| `asked` | the request was delivered |
| `handoff_valid` | the handoff file exists, is non-empty and names the generation |
| `transfer_deferred` | the preparation key `<generation>:<sid>` recorded, then `ccc continue-session start -X -s <sid> -A <label> -L -K <key> -f <file>` stored the deferred transfer (id, target UUID, payload digest recorded), and tp's reboot reservation requested |
| `close_intent` | the acknowledgment binds generation, process incarnation (pid + start time), payload digest, transcript stamp and the confirmed reservation's transfer, taken idle with an empty composer, nobody typing and nothing in flight |
| `exited` | every binding re-checked immediately before the SIGTERM; the confirmed exit writes the **clean-exit receipt** |
| `pane_closed` | the exact pane closed (split siblings survive) after it is shown not to belong to another process; else `pane_kept` says why |
| `hard` | any mismatch, or no clean-exit receipt at the deadline: left running, its clean transfer revoked (`continue-session abort`) |
| `salvage_deferred` | a `hard` entry's bounded facts-only salvage (`continue-session start -L -F`), flagged `degraded` |
| `salvage_pending_resume` | a validated, acknowledged handoff without exit proof at the deadline (`exit_unconfirmed`): left running, its clean transfer kept `deferred` with its reservation; only the salvage key is recorded and `ccc reboot-resume` picks clean or salvage |

**Deferred transfers and salvage.** `ccc continue-session start -L/--later -K/--key KEY`
validates and stores the handoff + first prompt as a `deferred` transfer without launching;
a retry with the same key returns the same transfer and target. `-L -F` stores a facts-only
salvage for a busy or gone source; `-L -G/--source-gone -f FILE` prepares a handoff whose
source is gone (legacy manifests). A deferred transfer moves to `authorized` only with its
park generation and the source's clean-exit receipt; `ccc continue-session launch <transfer>
[-w SEC] [-n] [-j]` then launches it as a NEW session (route, trust, source liveness and a
target collision revalidated; anything not authorized refused; never a `--resume`). See
"Deferred transfers" in "Hand a session to a new one" below for the full contract.

**Resume.** `ccc reboot-resume [-n] [-f] [-m PATH] [-j]` takes the recovery lock (a
concurrent run is refused), reloads every manifest not `done` under it (`-m`: just that
one) and handles only the park's prepared transfers. It starts no session. For each handoff
it opens one tab in the old session's folder, which runs `ccc continue-session status
<transfer> -l`:

```text
Session 1a2b3c4d was closed with a handoff. Nothing has been started.
To go on in a new session, type:

  ccc continue-session launch -y t0123456789ab

Account: work. Folder: ~/code/example
Its tp items stay reserved until 2027-01-03 07:10.
To give it up: ccc continue-session abort t0123456789ab
```

The reservation line appears only when tp confirmed one; a salvage adds that only facts were
saved. After the start the same command says `Already started as session X.`, after an
abort `Given up: <reason>.` A lost tab loses nothing: `ccc continue-session status -s <old
session id> -l` prints the line again, and `status -l` alone prints every waiting one. The
idle sessions of a `prepare-restart` manifest are reopened under their old id, without a
prompt. The only run that starts successors is `ccc prepare-restart -u` typed in a plain
terminal.

The order of one run: first **settle** every entry (clock, exit proof, tp reservation,
authorization), opening nothing; finish the manifests with nothing left to do; then make the
**terminal** app (iTerm2 or Ghostty, by `launcher`) ready; then **offer** (open the tabs).
To make it ready, an app that is not running is started once with `/usr/bin/open -g -b
<bundle id>` (a failed start backs off from 60 s, doubling up to 30 min; iTerm2's is recorded
in `.iterm-start.state` under the manifest root), then a probe pane proves a tab opens
(never tmux) and that exact pane is closed by its id. A terminal that is not ready is
`not_ready` in the result and exit 75 while an entry still waits, and the next tick retries;
the handoffs are already authorized and the other entries settled. **Post-reboot** (boot id
changed, or `-f/--force`): an old UUID that is live again keeps its work, its transfer is
aborted. **Same boot** (park finished, window over, no restart): the successors of cleanly
exited sources are offered, the transfers of sources still alive aborted. Clean transfers
are authorized with the clean-exit receipt; salvage ones (degraded — the first prompt opens
with a degraded-recovery note: reconcile the worktree and pending actions first) only after
the source's exit is confirmed. A version-1 manifest (no transfer) is prepared via `start -L
-G` only with source-exit evidence, else `blocked`. `-n` prints the open manifests and
changes nothing.

**The 2 h limit.** 2 h after the first recovery attempt, a handoff that is `authorized` is
never aborted: it is `offered` without a tab (`no tab opened`) and the notification carries
its line. A launch under way that nobody claimed goes back to `authorized` and is offered
the same way. Every other unresolved entry becomes an `incident`.

One run has ONE budget (300 s) shared by the settling pass, the app start, the probe and the
tabs, plus, with `-u`, the launches and their accepts: each `launch` call waits at most
45 s (clamped to what is left; under 15 s left, the entry waits for the next tick), and
later passes pick the accept up from the transfer store, so one slow successor never uses
the whole budget.

| Resume state | Meaning |
| :-- | :-- |
| `pending` | not offered or launched yet; `reason` says what it waits for |
| `offer_intent` | recorded BEFORE the tab with the start line opens; a recorded refusal is tried again (3 attempts in all), an attempt without an answer exactly once more, an uncertain answer never |
| `offered` | the handoff waits, `authorized` and with its reservation, for the start line; the notification names the line (`reason`: `no tab opened`, `tab not confirmed`, or `old session open` — no tab, close the old session first) |
| `launch_intent` | (`prepare-restart -u`, or a launch found under way) recorded BEFORE `continue-session launch`; a retry relaunches only a proven unclaimed launch, an unclaimed draft stays `launch_unconfirmed` (no second tab, no second prompt); a tab that provably opened nothing returns the transfer to `authorized` and the same run relaunches it (same transfer, same target), at most 3 attempts, then `offered` |
| `launched` | the target claimed its draft |
| `accepted` | the transfer is accepted AND the target's first prompt was seen |
| `live_found` | the old UUID is live: its transfer aborted, no successor, no kill |
| `left_running` | same boot, the source is still alive: its transfers aborted |
| `incident` | still unresolved 2 h after the first recovery attempt (a waiting handoff is `offered` instead), or the launched transfer failed: terminal, transfer aborted, evidence kept, never replayed |
| `blocked` | cannot be launched (refused account, no transfer, route drift, …) |
| `idle` | the park left it `idle_skipped`: nothing launched, nothing aborted, also when its old UUID is live |

When every entry is resolved, the hold is released, ONE notification reports the clean /
degraded / hard / headless / incident / blocked / idle counts (and `offered`, when there are
any), every start line (`start by hand: <old session>: ccc continue-session launch -y
<transfer>; …`), plus a verified summary (interactive successors accepted with their first
prompt seen, of those needed, the offered ones counted apart as waiting for you; headless
checkpoints the ledger proved, of those it tracked), and the manifest is marked `done`
— so the next window can park again. The send intent (keyed by the generation) is saved
before the send; a run that finds it without the `sent` stamp, or a send that raised,
records `ambiguous` and never sends again.

**tp's reboot reservation.** A parked source's tp holdings (claims, pending wakes,
Boxes-done evidence) must survive until its successor accepts, however late that is.
`command_center/reboot_reservations.py` is the only ccc code that calls `tp handoff -S
<source> -t <target> -R <transfer> -g <generation> -j` (reserve) and the same with `-x`
(release); before any call the transfer store records an intent row per transfer, and a
per-source lock, inherited by the tp child, serializes the writes.

- **Reserve points.** The park reserves right after the deferred transfer is stored and
  retries from its step dispatch while unconfirmed (a lost prepare reply is recovered by the
  preparation key). Recovery reserves, recorded `late`, for a pre-wiring, legacy or salvage
  transfer before authorization or launch (also before the proven-unclaimed launch retry).
  A salvage's reserve waits (`pending`) until the clean transfer's release is confirmed
  (`released`/`none`) or no clean intent existed: until then tp keeps the source's tickets
  for the clean one. Right before the SIGTERM the reserve is repeated, because tp moves what
  the source holds at the call, not what it claims later.
- **Confirmation.** tp moves the tickets at once and its reply names only those it moved, so
  ccc reads the state back with `tp held` and `tp log`: the source holds nothing any more, and
  every ticket it held (written to the intent row before the call) went to the target with
  this transfer, was closed, or was taken by somebody's own command. The intent row binds the
  transfer to its generation, which tp does not keep. Only that counts (`reserved`, with the
  time of the oldest handover); anything else is `reserve_error`. `close_intent` and both
  SIGTERM branches (also an already-gone pid) require a matching, unexpired confirmation.
- **Late or missing protection.** Unconfirmed, the source keeps running in
  `transfer_deferred` and turns `hard` at the deadline (salvage), never closed as clean. A
  salvage left without a reservation is flagged `reservation_missing`, counted degraded and
  named in the notification; a recovery entry still without protection meets the two-hour
  incident. While another transfer of the same source still keeps tickets, a second one is
  not confirmed.
- **24-hour cap.** tp keeps moved tickets for a successor that has not started for 24 hours.
  An offered handoff keeps them until its successor accepts, the handoff is given up, or that
  cap; after the cap the start line still works, but tp may have released the items to another
  session. The start line text names the date.
- **Release points.** The `failed` transition of a transfer enqueues its release in the same
  transaction (manual or daemon abort, a revoked clean transfer, a failed launch); the
  terminal outcomes `incident`, `live_found`, `left_running` and `blocked` enqueue every
  recorded reservation of the entry once the outcome is saved. A transfer that can still
  accept keeps its protection; at `accepted` the reservation is tp's own (consumed by the
  successor's `accept` hook, which moves the claims), never released by ccc. A repeated
  abort reports the pending cleanup.
- **Cleanup after the hold release.** The release queue is drained, bounded per pass, by
  every non-dry `reboot-resume` run and every real `update-window` tick — also after the
  manifest is `done` and the hold released, with no open manifest. `released`/`none`
  complete a row, once tp's log shows no ticket still on its way to the successor; anything
  else is retried with back-off. The drain never holds up an outcome, `done` or the hold
  release.

**An attended restart: `ccc prepare-restart`.** The daytime counterpart, run by hand in a
plain terminal tab: `ccc prepare-restart [-d MIN] [-w MIN] [-o SID] [-j]`, wait for
`SAFE TO RESTART`, then restart the Mac yourself. It never starts an update, a restart or a
logout; a pending macOS update is only named. It refuses inside a Claude session, with a park
manifest already open, or without the tp hold. It then takes
the night's hold-and-park step with `reopen_idle`: a working session writes its handoff and
is closed, and after the restart a tab shows the line that starts its successor; an idle one
stays open and is reopened after the restart, without a prompt; headless work checkpoints. `-d` (default 20) is the time for the handoffs, `-w`
(default 240, at most 659) the time for the restart, recorded as the manifest's `window_end`;
the hold lasts one hour longer. While it waits it names the sessions that wait for your answer
and says what each other one waits for (the end of its turn, or the background work by name).
On a Mac without any tp database (tp says so, the file it names does not exist and nothing beside
it shows a lost one) there is nothing to hold: preparing, `-u` and the reopening go on
without a hold and without tp's reboot reservations, and the output and the manifest
(`hold_note`) say so. Any other tp failure still refuses.

The verdict comes from a last look: a fresh list of the open sessions of all accounts against
the manifest, registry records that do not parse, `claude` processes with a terminal but no
record, the input box of every open session, and the headless ledger. `SAFE TO RESTART`
(exit 0) needs every working session closed with its handoff stored, `headless_ready`, no
missing conversation, no idle session that is working, would not reopen or has a non-empty or
unreadable input box, and no session the manifest does not know. The box of a session that only
waits (registry `shell`, its turn ended, nothing but its own pure waits in the background) is
read like an idle one's; that proof is taken right before the read and again after it, so a turn
that begins in between counts as unreadable. The park asks and closes such a session by the same
proof: it is taken around the box read and once more right before the request is typed or the
session is signalled, together with the check that you are not typing. If a wait ends and starts
a turn meanwhile, nothing is typed (the next pass tries again) and nothing is closed; a turn that
starts after the acknowledgment leaves the session running, `NOT YET`. The waits end with the
session. `ccc send` and every other delivery still need an `idle` session on a terminal other
than iTerm2. Otherwise `NOT YET` (exit 1) with one line per session and what to do. Do not close an idle tab by hand: it reopens after the restart
only if it is open now, so an unreadable box asks you to check the tab and leave it open. Typed
text is never printed, only its length. Codex sessions and plain shells do not come back.

| Option | What it does |
| :-- | :-- |
| `-s/--status` | the last look and the verdict again; changes nothing |
| `-u/--undo` | no restart after all: an interrupted park is finished without asking or closing anyone, then the same-boot resume runs and the hold is released; refused while another process parks or resumes. Typed in a plain terminal it starts the successors (`launch -y`); inside a Claude session, under `AI_AUTOMATED`, in the background or without a terminal it shows the start lines only |
| `-n/--dry-run` | which sessions would write a handoff, reopen or be refused; reads no input box, takes no hold |
| `-o/--only SID` | rehearsal: only these sessions, no headless work; the verdict is `REHEARSAL` |

Without a restart the tick runs the same resume once `window_end` is over, but it only shows
the start lines. For a `reopen_idle` manifest a resume takes the park lock before its own,
and once it has begun no park touches the manifest again; a tick that finds the lock taken
logs `wait`. A checkpointed worker whose owner session did not come back is not started: it
is named with its command (`cc-worker.py reboot-checkpoint -r -w <worker> -g <generation>`),
behind `waits for handoff <transfer>` when its owner still waits for the start line (a
reopened idle session does not count as its owner). One with a continued owner is left to
it, and a requeued `tp` launch is reported open (only the dispatcher runs it again). The
notification names every headless entry.

**Rollback.** `ccc install-update-window -u` boots the agent out and removes its plist; no
tick runs after that. An open manifest can still be finished by hand with `ccc
reboot-resume` (`-f` treats every manifest as post-restart, but is refused for one with
`reopen_idle` unless the boot id really changed; without it a same-boot
manifest is resumed in same-boot mode once its window is over).

**Diagnosing an unreachable iTerm.** `ccc update-window -D [-p UUID] [-j]` is read-only (no
tick, no log line): it walks the park's own path to iTerm and stops at the first failing
stage — `app` (iTerm running, no Apple event sent to an absent app), `automation` (a
bounded `version` Apple event; the error number names a missing Automation consent,
`-1743`, or a pending prompt, a timeout), `cookie` (the bounded cookie request the
`iterm2` package otherwise sends unbounded, in-process), `transport` (the websocket
handshake with exactly that cookie) and, with `-p`, the fixture pane's `screen`,
`foreground` process (`jobPid`/`tty`) and `composer` classification. The outcome is one of
`app_absent`, `automation_failed`, `cookie_failed`, `transport_failed`, `pane_missing`,
`screen_failed`, `foreground_failed`, `composer_unreadable` or `ok`; the record also
carries `screen_locked` and the running identity (executable, launchd label). The cookie
and the screen text never leave the process. A run from a terminal proves only that
terminal's Automation identity: `ccc update-window -D -P [-p UUID]` prints a scratch agent
`<prefix>.ccc-iterm-diagnose` with the installed update-window agent's own program,
environment and session type (it writes and loads nothing), so the diagnose runs as the
night job does.

**Diagnosing an unreachable Ghostty.** Under `launcher = "ghostty"`, `ccc update-window -D
[-j]` probes Ghostty instead, read-only and bounded, from the invoking context (its
executable's Automation identity): `app` (Ghostty.app installed; no Apple event), `running`
(NSWorkspace; the probe never launches Ghostty), then ONE bounded Apple event that counts
the terminal collection (no `activate`, nothing opened, typed or closed), whose failure is
`automation` (an Apple-event error; `-1743`/`-1744` carry `denied`), `timeout` (no answer
within 8 s, a pending prompt looks like this) or `reply` (malformed; `terminals: 0`, an
empty collection, is valid). The outcome is one of `app_absent`, `app_not_running`,
`automation_failed`, `query_timeout`, `reply_malformed` or `ok`, with the same `ok` /
`outcome` / `stages` record and exit codes (0 / 1) as the iTerm diagnose, which this path
never imports. The iTerm fixture flags `-p` / `-P` are refused there (`iTerm fixture flags
need launcher = "iterm"`, exit 2).

**The stuck-iTerm guard** (no resident connection; the same probe, `iterm_diagnose.diagnose`
without a pane, under a hard 45 s bound: no answer or a crash counts as unresponsive, every
outcome but `ok` and `app_absent` too). *Evening warning*: a tick in the six hours before the
window opens probes only with the gate open (auto-install on with a restart pending)
and, on an unresponsive iTerm, sends at most one notification per night (the
marker `iterm-warning.json` beside the log, written atomically before the send): "iTerm2 is
not answering Apple events; tonight's park cannot type into its tabs. Park first (`ccc
reboot-park`), then restart iTerm2 — restarting it now ends every session in its tabs
without a handoff." `app_absent` never warns. *Park mode*: inside the window, after the hold
and before the park, the probe decides the mode, never whether the night runs. Unresponsive
= degraded: the manifest records `iterm_unresponsive` (outcome, failing stage, error), the
park types nothing and sends no SIGTERM, while the Stop-hook claim, the headless
checkpoints, the deadline salvage and the hold stay; one notification. `app_absent` parks
normally.

**Park without terminal proof.** A failed `ccc snapshot` is recorded (`snapshot_error`) and
never moves an entry out of `pending`, so the Stop hook can still claim it. While it is set,
each pass retakes the snapshot at most once (45 s bound); a retake that works clears the error
and binds pane, tty and pid to entries that lack them, only where a fresh pane read proves
the session the pane's one current owner. `no_tab` of a never-bound entry is transient until
the deadline. After an entry's first `iterm_unreachable` the parker stops typing to it
(`typing_paused`) until a later snapshot works; handoff listening goes on to the deadline.
Without terminal proof a validated handoff is prepared from registry and process identity
alone (`prepared_via: registry`) and acknowledged the same way (`terminal_proof: false`):
such an entry is never signalled, and a draft or a typing user seen later voids the
acknowledgment (`ack_voided`, salvaged at the deadline). At the deadline an acknowledged
entry without exit proof whose transcript still equals the acknowledgment's stamp keeps its
clean transfer (`exit_unconfirmed`, state `salvage_pending_resume`); no salvage transfer is
stored before the reboot, since `continue-session` keeps one live transfer per source.
`ccc reboot-resume` launches the clean handoff only when the boot id changed AND the
transcript stamp still equals the acknowledgment's. Otherwise it aborts the clean transfer
first, prepares the salvage (`continue-session start -s SID -A LABEL -L -F -H -K
<salvage_key>`) and launches it degraded; a failed prepare is an `incident`. On the same
boot with the source alive, the live-source rule applies: the old UUID stays and gets no
successor.

### Future jobs — park a thought, start it later (`f`+`n`)

A **future job** is a Claude Code session you *describe now and start later* — a way to
capture "I should do X in repo Y" without opening a session for it yet. In the TUI, put the
cursor on a repo row (or a category header like `home`/`sdsc`) and press **`f` then `n`**.
You get a small dialog that captures the **AIM** (required — the done-condition), an optional
**prompt** (the first message to send; defaults to the AIM), an optional **intended start**
note (free text like *"during holidays"*, shown in the **id** column), an optional **fixed
start date** (ISO `YYYY-MM-DD` — see **SCHEDULED** below), an optional
**deadline**, and a **"Run as"** selector — *Claude Code (normal)* by default, or
*Codex delegate (patch)* / *Codex delegate (write)* to launch the job into
[`/codex-implement-task-and-claude-review`](#delegate-a-task-to-codex-codex-implement-task-and-claude-review)
instead (Codex implements, Claude only verifies — see below). On a category header (or anywhere off the repo tree) you first pick the repo
from a menu of everything under `$GIT_BASE/<category>/`, including a **"➕ create new repo"**
entry that runs your `create_repo_command` for you.

Saved jobs collect under a blue **`── FUTURE ──`** section (shown by default; toggle with
**`tf`**). The `── FUTURE ──` line is shown even when no future jobs are registered (the hint
then reads `(fn adds one)`), so `tf` always has at least this one line to toggle. Select one and press **`r`** (or `Enter`) to launch it: a new tab opens running
`claude --session-id <id> "<prompt>"` in the repo, with the AIM already set — the draft simply
becomes the live session (it reuses the pre-assigned id, so the AIM carries over). Everything
is also scriptable: `ccc new-job -a "…" [-p "…"] [-c REPO] [-w "during holidays"]
[-s YYYY-MM-DD] [-O overseer] [-E executor] [-N] [-L LABEL] [-K KEY] [-J] [-l]`, `ccc jobs [-j]`,
`ccc start-job <id>`. Future jobs are
inert until launched — the daemon never reaps, grades, or alerts on them.

#### Banning Codex for one job (`-N/--no-codex`)

`ccc new-job -N` marks a job **no-codex**: every ccc-owned surface that launches or resumes it
exports `CCC_NO_CODEX=1`, the kill switch all Codex integrations honour (the plan-gate debate,
the optional-offload hook, `codex-in-claude`). One helper — `accounts.session_launch_env` and
its `session_apply_to_environ` / `session_launch_env_prefix` renderings — is the single place
that decides this, and **every** launch surface goes through it: `start-job`, `resume` (the
in-place `execvp`), `resume-job`, the TUI's `r` and its undo-close, `ccc jump`, the
attached-prompt `fire-attached`, the halted-session auto-resume, and snapshot restore (the typed
tab command carries the `export`). An ambient `CCC_NO_CODEX` from the parent shell is never
cleared — the flag is only ever added.

The flag round-trips through the job file (`no_codex: true` in the frontmatter, emitted only when
set so existing files stay byte-identical) and is shown as a `[no-codex]` tag in `ccc jobs`.
It is **refused together with `-j codex` / `-j codex-write`** — that job type *is* Codex work, so
banning Codex would make it unrunnable. The refusal fires at the domain boundary
(`ccc new-job` exits 2; `Store.create_draft` raises; the job-file import writes a sync-error
callout) **and** again at launch, where `ccc start-job` refuses a row that somehow carries both,
before it claims the draft — so nothing is lost.

#### Launch profiles

`ccc new-job -L/--launch-profile`: a billing route that is not an account. A **launch profile** routes ONE job's interactive `claude` through a configured executable
(for example a wrapper that bills the session to an API key instead of a subscription seat).
ccc only knows an opaque label and the one executable it maps to; what the executable does is
its own business. Configure profiles as `"label=executable"` entries — default `[]`, so
nothing changes until you add one:

```toml
claude_launch_profiles = ["billing=/opt/tools/claude-billing-wrapper"]
```

A label matches `[a-z0-9-]{1,32}`; the executable is exactly one token — a name found on
`PATH` or an absolute / `~` path — with no arguments, env assignments or shell, and no control
characters (a malformed entry is skipped). It is resolved at registration **and** at every
launch.

`ccc new-job -L billing …` stores the label on the job (the nullable `launch_profile` column;
immutable identity, like `no_codex`). Every launch and resume then starts
`<resolved executable> <the usual claude arguments>` and exports exactly one extra variable,
`CCC_LAUNCH_PROFILE=<label>`. A session **without** a profile unsets that variable, so a label
never leaks from a parent shell into another launch.

**Fail closed.** A profile never falls back to the bare `claude`: an unknown label, or an
executable that vanished, REFUSES the launch before any state changes (the draft stays a
draft, a parked prompt stays parked, no trust is granted, no tab opens, nothing is reaped).
Surfaces that propagate the profile: `start-job`, `resume`, `resume-job`, the TUI `r` and its
undo-close, `ccc jump`, `fire-attached`, snapshot restore (the typed tab command carries
the export), `ccc await` arming and delivery, and `continue-session start` (the successor
draft carries the label; an unresolvable one refuses the start). Surfaces that **refuse** a
profile session because their relaunch would be a bare `claude` on another route: account
switching (`switch-account`, `switch-now`, the automatic rate-limit failover) and the
halted-session auto-resume.

**A session started outside ccc.** A shell that exports `CCC_LAUNCH_PROFILE=<label>` and runs
the profile's executable itself (a shell function, say) is adopted at SessionStart: when the
label is configured in `claude_launch_profiles` and the session row has no profile yet, the
hook records it, so that session's relay successor, resume and jump start through the same
executable and account switching refuses it. An unconfigured label is ignored, and a row that
already carries a profile keeps it.

**Account vs billing profile.** The account (`-A`, `claude_accounts`) pins WHICH Claude config
dir and subscription seat a session uses; the profile pins HOW the process is started and
billed. They are independent and both are kept: the account still names the config dir
(transcripts, trust), the profile replaces the launcher. Because the profile, not the account,
decides the billing, the account-switch features above do not apply to a profile session.

The job file carries it as `launch_profile: "<label>"` (emitted only when set, so existing
files stay byte-identical). The store stays the authority: a hand edit of that key never
re-routes an existing job, and a file that names an unresolvable label is refused at import.
The label also appears as `launch_profile` in `new-job -J`, `jobs -j`, `sessions -j` and
`inspect -j` (`null` / `""` when absent), as a `[profile: <label>]` tag in `ccc jobs`, and as
the `/profile` readout in the TUI detail pane. A `-K` key reused with a different
`--launch-profile` is a caller bug (exit 2), like a different `--no-codex`.

#### Watchable profile workers — the overseer recipe and result protocol

A launch profile lets an orchestrating session (the **overseer**) run a builder as an ordinary,
visible ccc tab billed through the profile, instead of an invisible headless `claude -p`. ccc
tracks it like any other session (TUI row, `ccc peek`, `ccc sessions -j`, `ccc inspect`), and
the worker hands its result back through one file. The steps below use the example label
`billing`; ccc itself knows nothing of the protocol — it is a convention between the overseer
and the worker's prompt.

1. **Preflight the profile.** Before registering anything, run the profile executable's own
   key-free check, if it offers one (with `CCC_LAUNCH_PROFILE=billing` exported, as ccc would),
   and stop on a non-zero exit. ccc only checks that the label is configured and its executable
   resolves — at `new-job` and again at launch — not that the route behind it can serve.
2. **Preallocate the result dir.** Pick a random nonce and create `<scratch>/worker-<nonce>/`.
   The prompt names that dir and the nonce and tells the worker, as its LAST act, to write
   `result.tmp` there and then rename it to `result.json` (the rename is atomic on one
   filesystem, so a reader never sees a half-written file):

   ```json
   {"nonce": "<the nonce from the prompt>", "session_id": "<its own Claude session id>",
    "status": "<the worker's own verdict, e.g. done | failed>", "report": "<final report>"}
   ```

3. **Register, then open.**

   ```commands
   ccc new-job -L billing -O sonnet-5 -E sonnet-5 -N -K <key> -c <worktree> -a "<aim>" -P <prompt-file> -J
   ccc open-job <session_id> -j
   ```

   `-K` makes a retry of the overseer return the same job (a reused key with a different
   `--launch-profile` exits 2); `-J` prints `{version, session_id, created, account, no_codex,
   launch_profile}`. `-P <file>` gives the worker its prompt from a private (0600 or narrower) file you own, so
   it never shows in argv or `ps`; `-p "<prompt>"` works
   too. `-N` is optional (bans Codex in the worker). `open-job -j` prints `{version,
   session_id, launcher[, tmux]}`. Under `AI_AUTOMATED=1` `open-job` exits 75 and leaves a
   draft — the overseer must be an interactive session. `open-job -B` (or
   `TERM_OPEN_BACKGROUND=1` in the caller's environment) opens the worker without taking
   your focus: Ghostty gets a new window, and the terminal and app you were using get the
   focus back.
4. **Wait with a deadline.** Poll (a Monitor until-loop, say) for `result.json` AND the
   session's state via `ccc sessions -j` (`status`) and `ccc inspect -s <session_id> -N -j`
   (`live`, `state`, `turn_active`). Exactly one outcome ends the wait:

   | Outcome          | Condition                                                                                  | Overseer action                                         |
   | :--------------- | :----------------------------------------------------------------------------------------- | :------------------------------------------------------ |
   | `completed`      | `result.json` parses, its `nonce` is the one issued and its `session_id` is the job's       | read `status` / `report`                                |
   | `needs_input`    | no result, session live and idle (`turn_active: false`) — it asked something or stopped    | read `inspect` (`last_reply`, `actions`), answer it     |
   | `process_exited` | no result, the session is no longer listed / `inspect` says `live: false`                  | treat the job as failed; the result dir stays as is     |
   | `timed_out`      | the deadline passed with none of the above                                                 | inspect the tab; stop or extend                         |

   A `result.json` with a wrong nonce or session id is not a completion (a stale or foreign
   file); `result.tmp` alone is ignored. Check for the file before the session state, so a
   worker that wrote its result and then exited counts as `completed`.
5. **The tab stays open.** Nothing closes it automatically; the overseer (or the user) closes
   it once the result has been read — for an idle session `ccc close -s <session_id> -j`.

#### Idempotent registration + JSON output (for automations)

`ccc new-job -K/--idempotency-key KEY` makes registration **create-or-retrieve**: the first call
registers the job, every later call with the same KEY returns that same job instead of a second
one. The claim is a single `BEGIN IMMEDIATE` transaction against a partial UNIQUE index, so even
concurrent creators collapse onto one row. A KEY reused with a **different** `cwd`/`aim`/
`--no-codex`/`--launch-profile` is a caller bug: exit 2 naming the differences, rather than silently handing back
the wrong job. Keyless jobs are never deduplicated (their key is `NULL`).

Two machine-readable outputs, both a single line, schema `version: 1` (additive fields keep
version 1 — read by key):

```commands
ccc new-job -a "…" -c <repo> -K deploy-42 -J
# {"version":1,"session_id":"…","created":true,"account":"private","no_codex":false,
#  "launch_profile":""}

ccc jobs -j
# {"version":1,"jobs":[{"session_id":"…","cwd":"…","aim":"…","draft":true,"archived":false,
#                      "created_at":1756…,"account":"private","no_codex":false,
#                      "launch_profile":null,"idempotency_key":null}]}
```

`--json` suppresses every human line on stdout (warnings still go to stderr). Note the short
options: on `new-job`, `-j` is already `--job-type`, so JSON takes **`-J`**; on `jobs` there is no
clash and it is **`-j`**. Both accept the long `--json`.

#### Automated callers register, the user starts (`AI_AUTOMATED`)

A launcher that runs unattended (a LaunchAgent, a dispatcher) declares itself with
`AI_AUTOMATED` in its environment. Under `AI_AUTOMATED=1` it can never start a Claude session:
`open-job`, `start-job`, `resume`, `resume-job` and `park` exit **75** (`skipped: automated
session start; registered as a draft`) before any state change, and the in-process launch seam
(`terminal.start_job_launch`, plus the resume seams) opens nothing, whichever path reaches it.
`new-job` stays allowed: it registers the draft, strips `--at-reset` arming and stamps the job
`registered_by = automated`. The daemon's reset fire and the job file's `launch` toggle never
start a stamped job; the TUI's start key, `ccc open-job`/`start-job` and the ▶ Start button do.
The TUI shows a stamped draft as `waiting for your start`. Each refusal appends one
`automated-start` line (`{launcher, job_key, cwd, ts}`; launcher = `AI_AUTOMATED_LAUNCHER` or
launchd's label) to `events.log`. `AI_AUTOMATED=observe` changes nothing and logs
`automated-observe` lines instead. Only the explicit value counts: a start with no terminal
and no `AI_AUTOMATED` (an Obsidian button, the phone toggle, the daemon) is allowed.

**SCHEDULED — future jobs with a fixed start date.** A future job can carry a machine-readable
`start_date` (`-s/--start-date YYYY-MM-DD`, the dialog's *Fixed start date* field, the `e`
form's **`Scheduled for:`** row, or the `start_date` frontmatter key of its job file) in
addition to the free-text `start_when` note.
A dated job leaves the FUTURE block and sinks into its own blue **`SCHEDULED`** section at the
**very bottom** of the table (below FINISHED), ordered soonest-date-first; the date is shown in
blue as a compact `D.M.YY` label (`2026-08-11` → `11.8.26`) **spanning** the `!!!` (importance)
and `head:` (version) cells at the row's start — no column widens and the **id** column stays a
narrow bare hash — and the Obsidian future-jobs dashboard mirrors the same bottom section.
Both the FUTURE and SCHEDULED headers render like the category dividers — a full-width blue rule
from the left edge to the right edge of the screen. Launching a scheduled job **before** its date
is guarded: `ccc start-job` warns (`⚠ start date 2026-08-11 not reached — 39 days early`) and
launches only on an explicit `y` (non-interactive callers must pass `-F/--force`); the TUI's
**`r`**/`Enter` first asks with a *Start anyway / Cancel* dialog and, on OK, passes `--force` so
the new tab never asks twice. The Obsidian ▶ button routes through the same in-tab question. Once
the date arrives the guard disappears and the job launches like any other.

#### Dependent jobs

A job can declare it **depends on another job finishing first** — a single dependency,
stored as the dependency's full session UUID in the `sessions.depends_on` column (`''`/NULL =
none). Set it with `ccc new-job -d <id-or-hash>` (a full UUID or any unique id/4-hex-hash
prefix), or from the TUI `e` editor's **`/depends-on:`** row — a button that opens a picker
over candidate jobs (every session that is not done, not archived, not itself, and would not
form a cycle). Cycles are refused at every write boundary (the CLI, the editor commit, and the
Obsidian file import, which drops the edit with a managed sync-error callout).

A job's dependency is in one of four states, read from the dependency's own row: **satisfied**
(a real completion — `done`, not cancelled), **unmet** (still running / parked / a not-yet-done
future job), **cancelled** (the dependency was `mark-done`-on-draft or `delete-job`-trashed), or
**missing** (no such row). The impartial "looks done" verdict never counts — only the human
`done` flag does.

- **Marker + hoisting.** A row whose dependency is *unsatisfied* (unmet / cancelled / missing)
  wears a red **`|-->`** marker starting at column 0. When the dependency's row is **visible and
  unmet**, the dependent row additionally **hoists** directly under it, indented one level per
  depth; chains nest. A satisfied (or missing/cancelled-but-hidden) dependency shows the marker
  (when unsatisfied) but does not move the row. `ccc ls` shows the same marker plus a
  `depends: <hash> (<state>)` note on the `↳` line. Hoisting is a TUI/`ccc ls` concern only — the
  Obsidian future dashboard shows a neutral `depends: <hash>` hint and keeps its category→created
  sort.
- **Launch guard.** Every launch path consults one shared check: `ccc start-job` warns
  (`⚠ depends on <hash> "<aim>" — <state>`) and launches only on an explicit `y` (non-interactive
  callers must pass `-F/--force`); the TUI's **`r`**/`Enter` folds the dependency into its
  *Start anyway / Cancel* dialog; the Obsidian `launch: true` toggle refuses to spawn and writes a
  managed `blocked: depends on <hash> — <state>` sync-error callout instead. A *satisfied*
  dependency never blocks.
- **Round-trip.** `depends_on:` is emitted in a future-job file's frontmatter **only when non-empty**, so dependency-less files stay
  byte-identical.

Each future job also picks **which models it runs on**: `-O/--overseer` and `-E/--executor`
(choices `opus` / `opus-4.8` / `sonnet-5` / `haiku-4.5` / `fable-5.2`, both
defaulting to `opus`; `opus` floats: it launches as `claude --model opus`, Claude Code's alias for
the newest Opus, so a new Opus release needs no ccc edit, while `opus-4.8` stays pinned; `fable-5.2` launches as `claude-fable-5-2` and delegates to `fable`; sonnet-5 is natively 1M). At launch the session
runs on the **overseer's** model (`claude --model …`) with an **explicit reasoning effort**
(`claude --effort <level>`, config key `launch_effort`, default `xhigh`; set it to `""` to omit the
flag and let `~/.claude/settings.json`'s `effortLevel` decide — whose own absence means `high`).
Jobs stored with a retired choice are resolved through one table
(`models.RETIRED_LLM_REPLACEMENTS`: `fable-5` → `opus`; `opus-5` and the formerly pinned
default `opus-5.5` → `opus`; `opus-4.8-1m` → `opus-4.8`) at launch, with one
notice on stderr; the retired model is never passed to Claude or offered by a model selector.
The same table covers raw ids: `claude_argv` never emits `--model claude-opus-5`, and a
`continue-session` successor never inherits its predecessor's retired observed model — a
chain started on Opus 5 moves to the newest Opus at its next relay (tp#2032). Any raw Opus id
of generation 5 or newer (`claude-opus-5-5`, `claude-opus-5-6`, an unknown `claude-opus-5-7`)
also launches as `--model opus` (`models.current_model`); the display still shows the
observed id (`opus-5-6·xhigh`). Opus 4.x ids stay pinned.
The choices are the offered menu (labels, colours, CLI choices), not a gate (tp#2335): a job may
also hold a **raw model id** ccc has no row for — any plain token (`models.is_raw_model_id`:
letters, digits, `._:/[]-`, no leading `-`, never `<synthetic>`), e.g. a model released after
this table. It is stored, synced and validated as-is, launched as `claude --model <id>` (one
argv element), shown without a colour, and offered as an extra option by the TUI dropdowns and
the Meta Bind selects of the job that holds it (Meta Bind only for ids of letters, digits,
`._-`); its Agent-tool alias is the family word in the id (`opus`, `sonnet`, `haiku`,
`fable`), and without one the delegation line names the id itself. Only an empty or non-token
value falls back to `opus`. `ccc new-job`/`edit-job -O/-E` still accept the choices only.
If the **executor** differs, the launch
prompt tells the overseer to delegate implementation to Agent-tool subagents on the executor's model
(e.g. Opus oversees, Sonnet executes) while keeping planning, review and integration itself. Both fields
round-trip through the mirror file's frontmatter and Meta Bind selects. In the inline editor (`e`)
the overseer/executor are **clickable dropdowns** (Textual `Select`s) — pick with the mouse or the
arrow keys; invalid input is impossible. Shortcut: **clicking the `overseer ▸ exec` cell** (the
`model` column) of a future-job row opens the editor straight onto the overseer dropdown.

**Launch from outside the TUI:** `ccc open-job <id>` (or `ccc open-job -f/--file <path>`, which
reads the id from a job file's frontmatter) opens a future job in a new iTerm tab exactly
the way the TUI's **`r`** does — it reuses the same helper (a new **login-shell** tab running
`ccc start-job <id>`), creating an iTerm window first if none is open. That login shell gives the
tab a complete `PATH`, so a play button in an Obsidian dashboard can launch a job without hitting
the `execvp("claude")` ENOENT that a bare AppleScript window (no login shell) used to. `open-job`
takes exactly one of the id or `--file` and validates the id is a real, un-archived draft (errors
otherwise; `ccc start-job` remains the in-tab exec that actually replaces the process).

**Where did it land? (tp#90, 2026-09-02).** The `launcher` config key picks the backend:
`iterm` (default; an unknown value means `iterm` with a one-time warning) | `ghostty` |
`term-open` | `tmux`.
The ladder per backend: `iterm` = iTerm2 via AppleScript →
iTerm2 via the Python API (only when iTerm2's root-owned `disable-automation-auth` switch makes
that path free of Apple events — otherwise the `iterm2` package would re-run the very
`osascript` that just failed, with no timeout) → a window in the persistent tmux session
(`tmux_session`); `ghostty` = a Ghostty tab via AppleScript → the same tmux window, and only
after a *definite* refusal (no `osascript`, Ghostty missing, Automation denied) — an uncertain
create (a timeout or an error after the create event) never starts a second backend;
`term-open` = an external launcher command (below) → the same tmux window, under the same
refusal-only rule; `tmux` = the tmux window alone. `open-job` never hides the rung: the human
line says where the job runs, and a tmux landing on a GUI-configured Mac adds a `warning:` on
stderr.

`-j/--json` prints exactly one line, **the launch contract** (version 3, tp#3467):

```json
{"version": 3, "session_id": "<uuid>", "launcher": "term-open", "backend": "ghostty",
 "outcome": "created", "request_id": "<id>"}
```

- `launcher` — the rung: `iterm_applescript` | `iterm_api` | `ghostty` | `term-open` | `tmux`,
  `""` when nothing launched (an open enum: map an unknown value to "unknown").
- `backend` — the terminal that actually hosts the job: `iterm` | `ghostty` | `terminal`
  (Terminal.app, a launcher's fallback) | `tmux`; `""` unknown.
- `outcome` — `created` (a confirmed tab, or a tmux window), `uncertain` (the launch was not
  confirmed: the tab may exist — **never launch again**), `refused` (nothing launched; the line
  then adds `reason` when one is known).
- `request_id` — the id a `term-open` launch sent (`TERM_OPEN_ID` in the new tab), `""` for the
  built-in rungs.

A tmux landing adds the `tmux` object (version 2's field). **Exit 0 iff something launched or
may have** — tmux and `uncertain` included, the job IS or may be running — and 1 iff nothing
did (`refused`); consumers (gitlab-ci-watch) read `outcome`/`backend` to tell a visible tab
from a tmux window and an unconfirmed launch from a failure, and never retry a launch that
returned 0. Version 2 (`{"version": 2, "session_id", "launcher"}`, no JSON line on a refusal)
is gone; `ccc terminal-probe -j` (version 1) carries the same `backend`, `outcome` and
`request_id` keys.

**The `term-open` launcher.** `launcher = "term-open"` hands the tab to an external command,
`term_open_cmd` (default `term-open`, looked up on PATH), so ccc needs no code for the
terminal you use; the command picks the terminal from its own configuration. ccc runs
`<cmd> open -j -r <request id> [-d DIR] [-e KEY=VAL]… -c <program>` with
`TERM_OPEN_TIMEOUT_S` set to the launch timeout and reads one JSON line back:
`{"outcome": "created" | "refused" | "uncertain", "terminal", "tty", "term_id",
"request_id", "detail"}` (exit 0 / 3 / 4; 2 = usage or config error). The launcher must set
`TERM_OPEN_ID=<request id>` in the new surface. Only a stated `refused` (or exit 2/3, or a
command that is not found or cannot start) moves the ladder on; any other reply that is not a
`created` for ccc's own request id — a timeout, no JSON, an unknown outcome — is `uncertain`.
A launcher may land the tab in a fallback terminal after a clear refusal of its configured
one; `backend` then names that terminal. `ccc doctor` (Terminal) checks the command resolves;
the launcher's own `probe` reports its terminal's Automation grant.

Steps that act on the terminal app itself rather than open a tab — raising the app for a tmux
focus, `ccc update-window -D`, the `ccc reboot-resume` app start, probe and successor pin — take
the app from the launcher's contract: `<cmd> probe -j`, whose `terminal` field (with `"outcome":
"ok"`, exit 0) names it; the answer is cached for 60 s. `ghostty` or `iterm2` selects that app;
anything else (another terminal, a failed probe) selects no app — never iTerm2 by default:
`update-window -D` exits 1, `reboot-resume` is not ready (exit as for an app that is not up) and
a tmux focus raises nothing. A `tmux attach` tab under this launcher opens through the launcher.

**The terminal registry (tp#3467).** Each session row records the terminal its claude process
runs in, stamped by the hooks from `$CLAUDE_PID` once per process (a new pid or a new
`$TERM_OPEN_ID` re-probes; the same process again costs no `ps`): `term_pid` and
`term_pid_start` (its `ps` start stamp — the incarnation, so a recycled pid is never the same
process), `term_tty`, `term_backend` (`iterm` | `ghostty` | `terminal` | `tmux`, from the
process ancestry) and `term_id` (the launcher's `TERM_OPEN_ID`, `""` for a tab ccc did not open
through `term-open`). The record is replaced as a whole, so it always describes one process.
TTYs are reused: a caller that acts on a tab revalidates tty → pid → start stamp first and
refuses on a mismatch. `iterm_session_id` stays for the iTerm2 paths that still key on it.

Under launchd the AppleScript rung is gated by macOS **Automation (TCC)** for the launchd job's
*real executable path* (the process launchd started — for a job launched by another program,
that program's interpreter, not ccc's). Every Homebrew/uv python patch release is a new path
and therefore a new prompt; an unattended job hits ccc's tab-launch `osascript` timeout and
falls through to tmux until Allow is clicked once. The same holds for Ghostty
(`com.mitchellh.ghostty`) under its own Automation row. A session already running inside
Ghostty needs no grant to open Ghostty tabs; launchd callers do. Asking Ghostty anything
while it is not running starts it (focus lookups check first).

**Tab-launch timeout (tp#2449).** The AppleScript tab-open call waits up to 30 s
(`CCC_LAUNCH_TIMEOUT_S`, a whole number ≥ 1; any other value keeps 30 s and warns once on
stderr). Under heavy load a 10 s bound expired although iTerm2 still opened the tab, so a
live tab was reported as "no terminal tab". Only the launch call uses it: every other
`osascript` call (focus, close, paste, the Automation probe) keeps its own 10 s or 5 s bound,
and each of the tmux rung's calls stays at 5 s. The worst-case ladder is 30 + 8 (Python API,
only when it is free of Apple events) + 3 × 5 (tmux) = 53 s. `continue-session start` also
clamps the AppleScript bound to the time left in its `-w` accept wait; the late-launch grace
(`CCC_RELAY_LATE_LAUNCH_S`, 30 s) follows inside that same wait, so launch plus grace (83 s)
fit even the 120 s `-w` floor. Two tools make this visible without dispatching
anything real: **`ccc terminal-probe [-j]`** runs the exact `open-job` ladder with one harmless
command that prints `CCC-TERMINAL-PROBE <nonce>` into the tab it opens (JSON `{"version": 1,
"launcher", "marker"}`; exit 0 iff something launched; a tmux landing closes itself) — run it
from the LaunchAgent (or shell) in question, with `-j` showing the backend it reached, and look for the marker in a NEW terminal tab
(gitlab-ci-watch's `tests/acceptance/launchd_tab_probe.sh` automates that); and **`ccc doctor`**'s
*Terminal* section reads the Automation verdict for ccc's own interpreter (❌ only on an explicit
denial; a never-asked path or an unreadable store is −), plus the Python-API server and
auth-disable switches. With `launcher = "ghostty"` it adds the Ghostty rows (app installed,
`osascript`, the Automation grant for ccc's interpreter → Ghostty, and a pointer at
`ccc terminal-probe -j` as the proof; the iTerm rows turn informational), and a mismatch
row warns when the shell runs in Ghostty while `launcher` is not `ghostty` (fix: `ccc config
set launcher ghostty`). Doctor never sends Apple events and never probes.

**Relays from a GUI tab.** A relay source that runs in a Ghostty/iTerm2 tab (not a tmux pane)
is tab-only: the configured backend opens the successor or the launch is refused with the fix
on the last line; the tmux window is never a silent substitute. A tmux landing prints a
`tmux:` attach line before `opened:` and fires the push hook once, detached.
`CCC_GHOSTTY_FORCE_REFUSE=1` is a **test-only seam**: the Ghostty runner then reports
`refused` without sending any Apple event, so a canary can prove the refusal path (exit 1,
source alive, transfer failed and withdrawn, no tmux window). Never set it in a config, a
LaunchAgent or a shell profile.

**Terminal guard — a job always starts in its own tab.** `ccc start-job` (and `ccc resume`)
`execvp` claude *in place*, and Claude Code only runs an interactive session when it owns a
TTY. Launched from a pipe, `</dev/null`, or an agent's background shell, the exec'd process
instead consumes its argv prompt as a headless **one-shot** and exits after a single turn —
and its transcript then opens with a `queue-operation` record, which is exactly the signature
`ClaudeAdapter.is_oneshot_headless` matches, so the daemon's `prune_headless` self-heal
deletes the row. Net effect: no tab, no ccc row, and no error logged anywhere. Job
`42fc3505` was lost that way on 2026-08-28 (an agent ran `ccc start-job -u` inside a
`run_in_background` shell instead of `ccc open-job`).

So both commands now check `cli.has_terminal()` (a TTY on **both** stdin and stdout) *before
any state mutation*. With no terminal they hand the launch to a real tab
(`terminal.start_job_in_new_tab` / `resume_in_new_tab`) and exit 0; if no tab can be opened
they refuse with exit 1 rather than exec headless, leaving the draft and its file untouched
(an `--auto` dispatch additionally disarms `fire_at` so the daemon stops retrying). Inside
the spawned tab stdin *is* a TTY, so the guard passes and the exec proceeds — no recursion.

`CCC_START_JOB_HEADLESS=1` opts out for a deliberate headless one-shot (the test suite sets
it via an autouse fixture in `tests/conftest.py`). This is intentionally the *only* escape
hatch: explicitly-launched headless subagents (`claude -p`, `cpriv` runs) still produce
`queue-operation` transcripts and are still pruned, so they stay invisible in ccc — which is
the desired split. Covered by `tests/test_start_job_tty.py`.

Each synced job file carries an in-note **button row** — **▶ Start this job · ✓ Mark job as done ·
🗑 Delete job** (three hidden Meta Bind `meta-bind-button` definitions plus one inline
`BUTTON[start-job, done-job, delete-job]` line, between the frontmatter and `## AIM`), so a parked
job can be launched, finished, or trashed straight from its Obsidian note. Each button runs the
matching vault `obsidian-shellcommands` entry → `ccc open-job|done-job|delete-job --file
{{file_path:absolute}}` against the active (job) file. The buttons are emitted only when the draft
has a real `session_id` — the button-less capture pad stays inert. **✓ done-job** means "this got
done without running": the draft is promoted out of draft-hood (`draft=0, done=1`, sub-goals
reconciled to 100%), its file is archived with a terminal `done` status — distinct from `ccc mark-done` on a draft,
which *cancels* it (archived). **🗑 delete-job** soft-deletes the row (`archived=1`) and moves the file
to the **`01-llm/ccc-tasks/delete/` trash** (keeping the `<cat>/<repo>` substructure) with
`status: deleted`, a `deleted: <date>` stamp and a single **↩ Stage job back in** button;
`ccc restore-job` (the button, the trash dashboard's ↩ column, or the CLI) un-archives the row and
moves the file back to its live spot (`status: registered`) — and can re-register from the file
alone (same UUID) even if the row was pruned. `ccc obsidian-setup` no longer registers those
`obsidian-shellcommands` entries (it strips them from an existing `data.json`) and no longer seeds
the `future.md` / `delete/delete.md` job dashboards (tp#2266): the buttons only fire where the
entries were added by hand; the `--file` verbs stay available on the CLI.

> **Troubleshooting — buttons show "Button ID not Found".** Meta Bind keys its button registry
> by *file path* with refcounted register/unregister per render. When a job file is renamed or
> moved **while its tab is open** (e.g. a repo-category migration relocating
> `future/<cat>/<repo>/`, or mass rewrites hitting an open note), the inline
> `BUTTON[start-job, …]` row can end up looking the buttons up under a different path than the
> hidden definitions registered under — all three chips then read "Button ID not Found" even
> though the file content is correct. **Fix: close and reopen the note (or reload Obsidian,
> Cmd+R).** Nothing is wrong with the file, the Shell Commands entries, or `ccc` — verify with
> `ccc sync-future -v` (expect `errors=0`) if in doubt. Diagnosed 2026-07-04 during the
> home→llms repo moves; a plain restart re-registers everything.

Below the prompt, every job file ends in a **`## Controls`** section of labelled Meta Bind inline
selects — **status**, **job type**, **overseer** / **executor** (the `llm_overseer` / `llm_exec`
model fields), **account** (which Claude account the job launches/bills under — emitted only when
more than one account is configured, see the multi-account section; also settable via
`ccc new-job -A <label>` and the TUI's account selects), and **repo** (one box listing every
`<cat>/<repo>` on disk, the file's own repo first). These dropdowns are the intended edit surface:
Obsidian's native Properties panel can only *suggest* values already used somewhere in the vault,
it has no fixed option lists.

A future job also mirrors to an editable markdown file in the Obsidian vault. The **id**
column shows the bare 4-hex display hash, and the **`/next-step`** column doubles as the
draft's **tags/notes column**: any typed `@tags` plus the free-text `start_when` note (e.g.
`@home · tomorrow evening`, note in blue) — `ccc ls` shows the same as `next:` / `when:`
detail lines. The draft's configured models stay a colour-coded `overseer ▸ executor`
readout in the **model** column; in the job-details pane they render **on the `Status:` line
itself** (`/overseer: … /executor: …`; in multi-account mode **every** row's `Status:` line —
draft, parked, live — also carries `/account: …`), and every
draft shows a **`Scheduled for:`** line directly under `Status:` — the blue `D.M.YY` date when
set, a grey `—` when not. While editing (`e`) those readouts drop out of the head (their
editable rows — `/overseer` `/executor` `/account` `Scheduled for` — are the **top rows of the
form**, so each option renders exactly once). All of it is editable inline in the job-details pane
(`e`). The 4-hex hash is plain text in the TUI and in `ccc ls`: a job lives in ccc's store, so
there is no Obsidian file to link to (the `oo` open-in-Obsidian chord is retired, tp#2266);
`ccc show -s <id>` prints the whole job.

You can also **capture a new job as a file first**: `ccc new-prompt [-r cat/repo] [-o]` writes a
fresh, hash-named draft page under the future root (prefilled frontmatter + Meta Bind repo
picker) and prints its clickable `obsidian://` path (`-o` opens it in Obsidian); fill in the
AIM/prompt and flip `status: ready` to register it. The persistent capture pad
`01-llm/ccc-tasks/new-prompt.md` is the manual variant — write into it, flip it to `ready`, and the
sync registers its content into a hash-named file and resets the pad (a deleted pad self-heals).

**No vault mirrors.** The running/done/session mirror export (and its `ccc sync-mirrors` verb,
dashboards and `mirror_*` / `*_dir` keys) is gone (tp#2266): read a session with `ccc show -s <id>`
(`-t` adds the whole conversation, `-j` prints JSON). An old `config.toml` still carrying
`mirror_running`, `mirror_done`, `mirror_sessions`, `running_dir`, `done_dir`, `sessions_dir` or
`mirror_allow_unscrubbed` loads unchanged; the next save drops them. Archive an old mirror tree with
`tools/retire_vault_files.py -k mirrors` (dry run by default; `-x` removes after a verified archive).
The model column — the observed model (the last real `message.model` in the transcript, persisted
in the `transcript_scan` table) and the observed effort — renders in the TUI and `ccc ls`
(e.g. `opus-5.5·xhigh`; a draft shows its CONFIGURED `overseer ▸ executor` pair instead). In the
TUI, the **`os`** chord opens the peek panel (the conversation is its **session** tab).

**The FUTURE-draft tripwire (`launch_secret_check`).** A credential pasted into a draft's
prompt would be spoken to the session (and so land in its transcript) the moment the job runs. The check is armed by its own key,
`launch_secret_check = true` (inert default `false`; `ccc init` offers it only when a scrubber
resolves). Armed,
flipping `launch: true` first runs the scrubber's `check` verb over the draft's AIM + prompt. A
leak — or a checker that cannot vouch (degraded/unavailable/missing) — **refuses the launch**:
nothing is spawned, and the file gets the managed `status: error` callout naming the credential's
**label** (never its value), e.g. *"launch refused: live credential in prompt/AIM (aws.key) —
remove it and re-tick launch"*. The toggle was already consumed by the canonical rewrite, so a
refusal never loops: remove the value (or fix the scrubber) and tick `launch` again. Disarmed
(the fresh-install default), a machine with no scrubber can still launch jobs. `ccc doctor`
prints `launch secret check: armed` or `launch secret check: disarmed`, and the
"launch check → scrubber" row stays ❌ for an unresolvable scrubber while the check depends on it.

**The toggle never trusts a folder.** Folder trust is granted when a job is registered with
`ccc new-job` (a sync import from a job file or the pad grants nothing) and by a human launch (`ccc open-job`, the TUI's `r`, a plain `ccc start-job`); automatic launches
(`start-job -u/--auto`), the `launch: true` toggle and the `continue-session` successor tab
(`start-job --no-grant`, after a source-side trust pre-check that refuses with the source
session still authoritative) only check it. The toggle's tab runs
`ccc start-job --force --no-grant <id>` (`-G/--no-grant`: check folder trust, never grant it;
every other guard behaves as a manual start), and before it spawns that tab the sync refuses a job
whose folder is not trusted for its account: nothing is spawned and the file gets the callout
*"blocked: folder … is not trusted for account … — start it with ccc open-job <id> or the TUI
(the toggle never trusts a folder)"*. A job registered from the phone into a folder never trusted
on that account therefore needs one human launch. A `--no-grant` refusal inside `start-job` (the
file re-read moved the cwd) writes the same callout to the job file.

`ccc unlaunch <id>` reverses a launch
(back to a FUTURE draft — requires the tab be closed first), and `ccc start-job` is **resume-aware**:
if the job already has a transcript in its current repo it relaunches as a bare `claude --resume`
(continuing the original prompt) instead of re-submitting it. `ccc resume-job <id>` is the
shell-invokable equivalent of pressing **`r`** on a parked (`☾`) row — it opens the session in a
**new** iTerm tab (never execs in place),
focuses the existing tab instead when the session is still live, and refuses a transcript-less or
draft session.

**Dead rows (a launched job that never had a turn).** `ccc start-job` clears a future job's draft
flag and execs `claude --session-id <id>`; if that tab is closed before the first turn (or the work
happened in a different session), the row is stranded — no longer a FUTURE draft, yet with no
`<id>.jsonl` it can't be resumed. Pressing **`r`** on such a row opens a triage dialog: **Restore to
FUTURE** (re-lists it as a job to run — offered only when the launched-draft file is still
recoverable), **Delete** (removes it from the command center), or **Keep**. These phantoms carry an
AIM inherited from the launch, so the contentless guards spare them; `ccc prune` and a daemon pass
now reap them anyway (they are `[orphan]`-tagged in `prune`'s output) — a row is only ever treated
as dead-launched when it is parked, not live, `prompt_count == 0`, **and** has no transcript under
any account (so a real session whose transcript was merely deleted, which keeps a non-zero
`prompt_count`, is never auto-deleted).

> **Headless `claude -p` sessions never appear.** Both row-creating paths skip
> them: the adapter ignores live `~/.claude/sessions/<pid>.json` entries whose
> `entrypoint` starts with `sdk` (the daemon's own summary calls, etc.), and the
> hooks bail when `CLAUDE_CODE_ENTRYPOINT` says `sdk-*`. The hook guard matters
> because a `claude -p` spawned *from inside* a real session (e.g. `ai.py`'s
> commit-message generation) inherits that session's `CLAUDE_SESSION_AIM` and cwd
> — without it, every such run leaked a duplicate row stamped with the parent's
> AIM. `ccc prune` mops up any that a pre-fix process left behind (it spots them
> by their transcript: a `claude -p` one-shot opens with a `queue-operation`
> record), and a daemon pass does the same automatically (`prune_headless`, on by
> default).

`set-*` resolve the target session from `--session`, then `$CLAUDE_SESSION_ID`,
then the live session running in the current directory. In a Claude Code
session, use the slash commands `/aim` `/next-step` `/done` `/block` `/deadline`.

### Parked prompts — auto-fire at the token reset (`ccc park`, `new-job --at-reset`)

A ready-made prompt you would otherwise leave sitting unsent in a Claude Code composer
until the usage limit resets can be **parked** instead — registered now, launched
automatically the moment the rate-limit window resets. (The composer draft itself lives
only in process memory and can never be captured; parking replaces that habit rather
than reading it.)

Two front-ends, one persistent mechanism — every parked prompt is a normal future-job
draft row armed with a fire time (`fire_at`, epoch seconds) and the window that produced
it (`fire_window`):

- **`ccc park [PROMPT] [-c] [-N] [-n] [-w WINDOW] [-b SEC] [-a AIM] [-e]`** — same-tab
  flow. With no prompt argument and no piped stdin, the **floating "ccc park panel"**
  opens (the editable sibling of the s+p peek panel): a dark panel with the target
  repo · account · fire time in the header and a multi-line editor — **⌘↵ parks, ⎋
  cancels**, plain Return is a newline. `-c/--clipboard` prefills the panel for
  review; `-e/--editor` uses `$EDITOR` instead (with a fallback chain
  `$EDITOR → $VISUAL → vim → vi → nano` when the configured binary is missing).
  The job is registered FIRST (Ctrl-C, a closed tab, or a reboot never loses it),
  then the command waits in the tab with a live countdown (tab title `⏳42m → auto`)
  and at the reset execs the job right there via the canonical `ccc start-job` path.
  Enter fires early; Ctrl-C keeps the job but disarms auto-fire; `-n/--no-auto` rings
  instead of launching; `-N/--now` skips the wait. Shell alias: `alias qp="ccc park"`.
- **`ccc park -g/--grab`** — the **global q+p chord** (Karabiner: hold `q`, tap `p`
  while a terminal is frontmost, mirroring the s+p peek chord): the park panel pops over
  whatever tab you are looking at (resolution as in peek: tracked session first, with the
  same terminal-registry check — a tab whose recorded claude process no longer owns it is
  never attached to, the header says why — then the tab cwd fallback). Attaching needs a
  session in iTerm2 (delivery types into its tab); other terminals park a new job. Two targets, chosen automatically and named in the panel
  header:
  - **Over a live Claude session tab (default: ATTACH)** — the prompt is parked
    ON that session (`prompt` + fire time on its row, no new job): the "open the
    session with its AIM first, define the real prompt with q+p" workflow. At the
    reset the daemon **types the prompt into that session's tab** (bracketed
    paste + ⏎, same context and billing); if the tab or process is gone it opens
    a resume tab instead (`ccc fire-attached` → `claude --resume <id> "<prompt>"`,
    double-delivery excluded by a one-shot claim). The paste goes through the
    `ccc send` input-box guard (tp#1867): while the session's box holds a draft,
    you are typing in its tab, the box is not drawn yet or another delivery holds
    the tab, the prompt is HELD — never a resume tab for a live session — and
    retried one daemon pass later (`daemon_interval_sec - 60`, at least 60 s),
    with a notification ("parked prompt held — <why>; retrying at HH:MM") on the
    first held pass and once more after 10 min held; a paste whose ⏎ did not go
    out is disarmed with the prompt kept ("press Return in that tab"), never
    re-pasted. A COLD session is left alone: see "The cold gate" under `ccc await`.
    `-N` delivers into the tab
    immediately through the same guard, minus the typing check (the tab is the one
    you just pressed the chord in): while the box holds a draft, is not drawn yet
    or another delivery holds the tab, the prompt is NOT lost — it is parked on the
    session with that one-pass retry lease ("<why> — prompt parked, retrying at
    HH:MM", exit 0) and the daemon delivers it once the box is empty; a paste whose
    ⏎ did not go out exits 1 ("press Return in that tab") and is not re-parked;
    a session that left or a tab that cannot be typed into exits 1 as before.
    `-j/--new-job` forces the detached behaviour below; the session's
    own statusline shows `⏳ parked prompt for THIS session fires …` while armed.
    **Re-edit:** a second q+p over the same session reopens the panel PREFILLED
    with the armed prompt — ⌘↵ overwrites prompt + fire time. **"continue" works:**
    while armed, the session's hooks (SessionStart + every user prompt) announce
    the parked prompt, so telling the session to continue/run it makes it call
    `ccc claim-fire <id>` — a one-shot claim that prints the full prompt, disarms
    the auto-fire, and hands delivery to the session itself (the daemon and a
    manual claim can never both run it).
  - **Over any other tab (DETACHED)** — an armed future job for that tab's repo +
    account; the daemon launches it as a NEW session in a new tab at the reset
    (`-N` launches immediately). Feedback arrives via notify — there is no
    terminal attached to a chord launch.
- **`ccc new-job -R/--at-reset [-W WINDOW]`** — headless flow: the job is armed and the
  **daemon** fires it in a new tab within ~5 minutes after the reset (it warns at
  registration when the daemon service is not installed).

Scheduling is **deterministic**: the fire time is the selected window's `resets_at`
plus a small buffer (`-b`, default 90 s) — utilization never decides the schedule, and
missing/stale usage data is a loud registration error, never "start now". The window
is `five_hour` by default; `seven_day` only on explicit selection (a job armed on the
retired `fable_week` window fires on `seven_day`).

Dispatch correctness: the daemon only touches jobs ≥ 2 min past their fire time (a
live `ccc park` waiter always wins its own tab), re-arms the fire time 15 min forward
BEFORE dispatching (a crash or a tab that never ran simply retries — nothing is lost),
and launches with `start-job --auto`, which **never bypasses** the start-date /
dependency / account guards — a tripped guard disarms the job and keeps it as a draft.
The actual promotion is a one-shot atomic claim, so two racing launchers can never
start the same job twice. If a fresh usage snapshot shows the job's OWN window still
exhausted at fire time, the fire is postponed to that window's next reset (other
windows never hold a job back). Markers: the park tab title, `ccc jobs`
(`[⏳ fires 14:03 (in 37m)]`, overdue-aware), and a `⏳ parked prompt fires …` chip in
every session's statusline rows. `restore-job`/`unlaunch` clear a stale fire time —
a restored job never silently auto-launches.

#### Resident panel server — q+p / s+p in ≤ 0.2 s (`ccc panel-server`, macOS, opt-in)

A cold `ccc park -g` / `ccc peek` pays Python start-up, ~210 ms of AppKit framework load
and ~280 ms per AppleScript focus query before its panel appears (0.35–1.1 s). The
optional **resident panel server** keeps one process up with AppKit loaded and the
park/peek code imported, so both chord panels open in ≤ 0.2 s. It reads the focused tab
per chord exactly like the cold path (`lsappinfo` + one AppleScript query of the
frontmost terminal); the warm iTerm2 Python-API link it once kept is retired.
Nothing changes until you opt in:

```commands
ccc panel-server -I        # --install: LaunchAgent (<launchd_label>-panel-server) + chord poker
ccc panel-server -t        # --status: agent loaded? pidfile state (ready/busy/degraded)?
ccc panel-server -x -n 60  # --stats: latency of the last 60 chords (p50/p95)
ccc panel-server -r        # --restart: re-exec after editing ccc (deferred while a panel is open)
ccc panel-server -S / -s   # --stop / --start (launchctl bootout / bootstrap)
ccc panel-server -U [-P]   # --uninstall; -P/--purge also removes the poker
```

- **Wiring.** `--install` writes `<app_home>/panel-poke.sh`, a POSIX `sh` poker; point the
  two Karabiner rules at it (`… panel-poke.sh park` / `… panel-poke.sh peek`, see
  `command_center/assets/karabiner/README.md`). The poker hands the chord to the server
  through one request file per chord and falls back to the cold command by itself when the
  server is not installed, not running, `degraded`, or does not claim the request within
  ~0.5 s. A server that claimed a request and then wedges shows no panel until its
  watchdog recovers it — never a duplicate panel.
- **Only the bare chord verbs are served.** Every flagged or env-controlled invocation
  (`-N`, `-j`, `-c`, `--session`, `--timeout`, `CCC_PARK_PANEL_TIMEOUT`,
  `CCC_PANEL_COLD=1`) runs cold in its own process, exactly as before.
- **Same behaviour, same look.** Both paths run the same park/peek code and the same
  focus source; only the run loop (modal session vs `NSApp.run`) differs. The account rule is unchanged: a tracked tab parks under that
  session's account, an untracked tab under the default account.
- **Latency target.** `shown_ms` p95 + 17 ms ≤ 200 ms for park and for peek on a
  transcript-cache hit or append. The first peek of a transcript the server has not read
  yet (a cache **miss**, ~0.4 s on a 100 MB transcript) is exempt and reported separately;
  the server prewarms the cache for recently active sessions after it starts.
  Per-chord rows go to `<app_home>/panel-metrics.jsonl`; `--stats` prints nearest-rank
  p50/p95 per verb, peek split by `cache_state`.
- **Code changes.** The install is editable, so the running server keeps old code until
  it restarts: `ccc doctor` reports a stale server, `ccc restart-tui` prints a hint, and
  the daemon pass asks a stale live server to re-exec itself (pid-targeted; deferred while
  a panel is open). `ccc doctor` → *Daemon* → *panel server*: − not installed, ✅ running
  current code, ❌ installed but dead / degraded / stale.
- **Logs.** `<app_home>/panel-server.log` / `.err`, wedge reports in
  `panel-server-watchdog.log`. `ccc panel-server -k` (`--smoke`) runs 50 invisible
  park + peek cycles in-process and checks that windows, threads and fds return to
  baseline.

### Await — resume a parked session on an external event (`ccc await`)

A session that is waiting on a *person* — a requester's answer on a Zoho Desk ticket, a
Slack DM from one colleague, or any condition a shell command can test — arms an **await
group** on itself and closes. A dedicated poller checks the group's sources cheaply (no
model, no tokens); the first source to fire wins, and ccc resumes **that exact session**
(same transcript, same account) with your message template, `{event}` replaced by the
event as bounded JSON. Nothing fires before the deadline → the group expires with a
notification and nothing is resumed.

```commands
ccc await -z 123 -u 2026-10-05 -m "The requester replied: {event}. Continue." -C \
    -P "Waiting for the requester to confirm the quota; the reply unblocks the fix." -T zoho#123
ccc await -S U012AB3CD -z 123 -u 3d -m "An answer arrived: {event}" \
    -P "Need the account owner to approve the migration window before we start."
ccc await -x 'gh pr checks 12 --required' -i 300 -u 1d -m "CI finished: {event}" \
    -P "Waiting for the required CI checks of PR 12 before merging it." -T tp#12
ccc await -z 123 -x 'test -f done' -L 'vendor reply' -L 'build flag' -u 3d -m "{event}" \
    -P "Either the vendor answers or the build flag appears; both unblock the deploy."
ccc await -l          # this session's groups + sources (-A: every session)
ccc await -d 7        # disarm group 7 (-d all: this session's active groups)
ccc await -R 7        # retry a BLOCKED group (payload + watermarks kept)
ccc await -r          # one evaluation pass now (what the poller runs)
```

| Flag                   | Meaning                                                                                   |
| :--------------------- | :---------------------------------------------------------------------------------------- |
| `-s/--session ID`      | target session (default: the calling session)                                             |
| `-z/--zoho TICKET`     | fire on a NEW inbound reply on that Zoho Desk ticket (`zoho-api.py -i`) — repeatable       |
| `-S/--slack-dm USER`   | fire on a DM from USER (member id, `@handle` or email; `slack_api.py`) — repeatable        |
| `-x/--cmd CMD`         | fire when CMD exits 0 in the session's cwd; its stdout is the event — repeatable           |
| `-L/--label TEXT`      | optional display name for a source — repeatable, see "Labels" below                        |
| `-P/--purpose TEXT`    | REQUIRED when arming: what the session waits for and what the event resolves (20–400 chars) |
| `-T/--item REF`        | a related work item (`zoho#256`, `tp#123`, `SD-69829`, a URL) — repeatable, optional       |
| `-i/--interval SEC`    | seconds between probes of each source (≥ 60, default 120)                                  |
| `-u/--until DATE`      | deadline (required): `YYYY-MM-DD` (end of day), `YYYY-MM-DDTHH:MM`, or `30m`/`12h`/`3d`/`2w` |
| `-m/--message TEMPLATE`| the resume prompt (required); must contain `{event}`                                       |
| `-C/--close`           | close this tab after the current turn (calling, interactive session only)                  |
| `-n/--dry-run`         | arm: take the baselines, write nothing; `-r`: probe and deliver nothing                    |
| `-j/--json`            | machine-readable output                                                                   |
| `-l` `-d` `-R` `-r`    | list / disarm / retry / run — mutually exclusive with arming and with each other          |

**Arming.** Each source's REMOTE baseline is taken first — the ticket's newest inbound
thread (`<epoch_ms>:<thread_id>`), the DM's newest `ts` — so only what arrives *after*
the arm counts. The session's cwd is then trusted for the session's account (a
deliberate act by the session; automation later only *checks* trust), and the group,
its sources and (with `-C`) the close-after-turn arm are written in ONE transaction. Any
failure before that writes nothing. One active group per session; the probe CLIs are
resolved once (`ZOHO_API_BIN` / `SLACK_API_BIN` → `$PATH`) and stored as absolute paths.
`ccc doctor` resolves both the same way (path only — it never runs them; ⚠️ when unusable)
and checks the pinned path of every still-probed source (❌ when it no longer exists or is
not executable — restoring the env var does not re-pin it).

**Labels.** `-L` names a source for display only (the AWAITING section, `ccc ls`, `-l`);
it never reaches a probe or a shell. argparse keeps no order ACROSS `-z`/`-S`/`-x`, so
the labels go to the sources in the order they are built: every `-z` (as given), then
every `-S`, then every `-x`. Fewer labels than sources leave the rest unlabelled; more
is a usage error (exit 2). Control characters and whitespace runs collapse to one space,
capped at 80 characters. Stored in `await_sources.label` (an older DB gains the column
on first open; its sources read as unlabelled). A label cannot be added to an existing
group — disarm and re-arm.

**Purpose and related items.** Every arm must say WHY the session waits: `-P/--purpose`
takes one or two sentences — what the session is waiting for and what the event will
resolve. It is flattened like a label (control characters and whitespace runs → one
space), capped at 400 characters, and a purpose that is missing or shorter than 20
characters is a usage error (exit 2) — so a parked session never sits in `AWAITING`
with nobody remembering what it was for. `-T/--item REF` (repeatable, optional) records
the related work items as free text: `tracker #N` is normalised to `tracker#N`
(`Zoho # 256` → `zoho#256`), anything else (`SD-69829`, a URL) is kept as given;
blanks and duplicates are dropped. Both live on the group row
(`await_groups.purpose`, `await_groups.items` — a JSON list); an older DB gains the
columns on first open and its groups read as `(no purpose recorded)` with no items.
`ccc await -l` prints a `purpose:` (and, when set, an `items:`) line under each group,
`-l -j` carries `purpose` and `items` fields.

**Fresh delivery — `-F/--fresh`.** By default the event resumes THE waiting session
(`claude --resume <id>`), so it wakes up with its whole old conversation. With `-F` the
event is for a NEW session instead: `claude "<preamble + prompt>"`, no `--resume`, in
the group's folder under the same pinned account — useful when the old context is stale
or huge and the repo's plan/tickets carry the state. The group still belongs to (and
occupies the one active slot of) the arming session, and `-C` still closes its tab.
Stored as `await_groups.fresh` (0/1; an older DB gains the column on first open, its
groups read as resume). Automation starts no session, so you start it: a fired fresh group
stays `fired`, one notification and `ccc await -l` name the command, `ccc fire-await 7`
(same at-most-once claim, trust check and hand-back; no token needed). It is NEVER typed
into a live tab, and preflight skips the two checks that only protect a resume (the old transcript, a
pending attached prompt). The new session's prompt starts with one paragraph:

```text
This is a NEW session started by ccc await group 7 (armed by session 1a2b3c4d in /path/to/repo on 2026-09-30). Purpose: Continue the migration once the nightly run passes. Related items: tp#12. The previous session's transcript is NOT loaded — rely on the repo's plan/tickets.
```

then a blank line and the usual framed prompt. `ccc await -l` prints `mode: fresh
session` / `mode: resume` under each group, `-l -j` carries `fresh` and `mode`; the
AWAITING row and the `ccc ls` line end with `→ new session` / `→ resume`, and the detail
pane has a `Delivery mode:` line (`fresh — starts a new session in <folder>` / `resume
<short id>`).

```commands
ccc await -F -x 'gh run watch 42 --exit-status' -u 1d -C \
    -m 'The nightly run finished: {event}. Pick up the plan.' \
    -P 'Continue the migration in a fresh session once the nightly run passes.'
```

**Seeing what is armed — the AWAITING section.** While at least one group is active
(`armed`, `grace`, `fired`, `delivering` or `blocked` — never `delivered` / `expired` /
`disarmed`), the TUI shows a full-width blue `AWAITING  (ccc await -l · -d GROUP
disarms)` rule directly above `FUTURE` (at the end of the active block when `tf` hides
FUTURE), with one `◷` row per group: the target folder, the session's short id, and in
the `/aim` column `<sources> — <state> · until <deadline> · next <probe> · → resume` (`→ new session`
for a `-F` group) followed by
`│ <the session's AIM>`. Each source reads as its label, else `zoho #<ticket>`,
`slack DM <user>` or `cmd <first 40 chars>…`; a blocked group shows
`blocked(<reason>)` in red; `next` is the soonest armed source's next probe (only while
polling). Enter on such a row moves the cursor to the target session's row (nothing
when that row is not listed, e.g. a hidden done session). `ccc ls` appends the same
lines as a trailing `AWAITING` block (plain text, `group <id>` first), each followed by
an indented dim `↳ <purpose>  · items: <items>` line. Both views only READ the store —
rendering never probes a source, calls the network or writes. Both headers (the TUI
rule and the `ccc ls` line) end with the recorded **delivery channels** (see "Live-tab
delivery channels" below): `Python API: ✅ · AppleScript: ✅ (checked 14:02)`, ❌ for a
channel that was down, `?` when nothing was ever recorded.

```text
AWAITING  (ccc await -l · -d GROUP disarms)  Python API: ❌ · AppleScript: ✅ (checked 14:02)
◷ group 7  work/repo  bbbb  vendor reply · slack DM U1AB — armed · until 2026-10-05 23:59 · next 14:02 · → resume  │ the vendor answered
    ↳ Waiting for the vendor to confirm the quota fix before closing the ticket.  · items: zoho#256
```

**The detail pane of an AWAITING row.** With the cursor on a `◷` row the TUI's detail
pane describes that group, read-only, one field per line (`await_view.detail_lines`):
`Purpose`, `Related items`, `Target session` (folder · short id · `parked` / `done` /
`live (<status>)` — AIM), one `Source N` line per source (kind, `[label]`, its FULL spec
— the whole shell command and its cwd for `cmd`, `ticket #N` for Zoho, `user U… (DM
D…)` for Slack — then state, next probe, fail count and the last error), `Until`,
`Group state` (with the blocked reason), `Armed at`, `Delivery mode` (`fresh — starts a
new session in <folder>` / `resume <short id>`), `Delivery channels` (the header's
channel text plus, when the Python API is down, why — e.g. `Delivery channels: Python
API: ❌ · AppleScript: ✅ (checked 14:02) — Python API: connection refused — iTerm
Settings → General → Magic → Enable Python API`) and `Resume prompt` (the message
template, full text, wrapped). The row is a separator row, so no session-editing key
(`e`, `a`, `n`, `D`, `b`, ←/→ edits, …) acts on it; Enter still moves to the session.

**Polling.** `ccc daemon --install` also installs a 60 s poller (launchd
`<launchd_label>.await`, or a systemd `oneshot` timer) running `ccc await -r`; it
returns after one query when nothing is armed. The daemon's own pass is the backstop,
so a missing poller only slows the reaction to the daemon interval. Each pass leases at
most 10 due sources, probes them 4 at a time under a 50 s pass deadline (a probe dies at
30 s), and records every outcome:

| Kind         | Fired                          | Not fired            | Transient (backoff ×2, ≤ 30 min)       | Permanent (source blocked)          |
| :----------- | :----------------------------- | :------------------- | :------------------------------------- | :---------------------------------- |
| `zoho-reply` | exit 0 + `fired: true`         | exit 0 + `fired: false` | exit 5, timeout, any other exit      | exit 2/3/4, malformed JSON, spawn error |
| `slack-dm`   | a message from USER, `ts > W`  | none                 | timeout, rate limit / 5xx / network    | auth error, malformed JSON, spawn error |
| `cmd`        | exit 0                         | non-zero exit        | timeout                                | spawn error                         |

A permanent failure blocks only that SOURCE (one notification); the group blocks only
when no viable source is left. `-R` re-arms blocked sources at their ORIGINAL watermark,
so replies that arrived during an outage are still caught. At `--until` the group
enters a 24 h **grace**: sources keep polling, but an event only fires if it is dated at
or before the deadline; after the grace the group expires.

**Delivery** (outbox + token). Before any claim: the session is not done; its transcript
exists under the snapshot account's OWN projects dir (no cross-account fallback); the
cwd is trusted for that account; and the session has no pending attached prompt
(delivery waits, never overwrites). A failed check blocks the group with a reason —
`ccc await -l` shows it, `-R` retries. Then:

- **live, idle, interactive, same account, no conflict** → the prompt is typed into the
  tab (at-least-once: a crash between the keystrokes and the mark can repeat it) — see
  "Live-tab delivery channels" below. The paste goes through the same checks as `ccc send`
  (tp#1867): inside the per-tab lock the tab is revalidated, then the typing guard and the
  input-box guard run, and only then is the outbox row claimed. When the input box holds
  text (`input_not_empty`), you are typing in that tab (`user_active`), the box is not
  drawn yet (`input_not_ready`), another delivery holds the tab (`tab_locked`) or `ps`
  timed out under load (`ps_unreadable`, tp#1868; a `ps` that fails outright is
  `stale_tab`), the delivery is HELD: nothing is typed, no attempt is used, the group stays `fired`, the
  pass lists it under `held` (`ccc await -r -j`: `"held": ["7:input_not_empty"]`) and the
  next pass retries. A group held for 10 minutes sends ONE notification ("await group 7
  held: the input box of 1a2b3c4d holds 12 chars — clear it in that tab"; a count, never
  the draft), separate from the fired/delivered notice, which still follows. A paste
  whose Return did not go out (`partial`) is never re-pasted — the text may sit in the
  box: the group blocks at once ("prompt pasted but not submitted in 1a2b3c4d — press
  Return in that tab"). A stale tab, a foreign foreground process, an unreachable iTerm
  or a paste that typed nothing count an attempt (blocked after 3); a session that left
  the registry, or one with no known tab, waits. `bridge_input_guard = false` turns the
  box check off;
- **live but busy / waiting / another account** → wait for the next pass;
- **closed** → a new tab runs `ccc fire-await <group> <token>`, which claims the outbox
  row by its token BEFORE `claude --resume` (at-most-once). A launcher that fails hands
  the row back, at most 3 times, then blocks it;
- **fresh group (`-F`)** → waits for you to run `ccc fire-await <group>`, live session or
  not (`held`: `7:start_by_hand`); it execs `claude --session-id <new uuid> "<preamble + prompt>"` (a new session, no `--resume`; the id is pre-assigned so the input ledger's row is bound to it).

**The cold gate.** A cold session (its last answer is older than the prompt cache) re-reads
its whole context at full price, so only you start it. Before ccc delivers an await event or
an attached prompt, or resumes a session halted on a usage limit, it runs an external script,
`<cold_gate_script> -q <session id> [-c <config dir>]`, and reads the exit code (5 s
timeout):

| Exit | Meaning | What ccc does |
| :--- | :------ | :------------ |
| 0 | may be started | delivers |
| 3 | cold; a closed session whose last answer is too old counts too | holds; one notification names the start line |
| 4 | no network, or the machine is only half awake | holds silently; the next pass asks again |
| other, timeout, no script | no answer | holds; one notification names `cold_gate_script` |

Held means: nothing is typed or launched, no attempt is counted, the await group stays
`fired` (`held`: `7:cold`, `7:offline`, `7:no_gate`), an attached prompt keeps its fire time
and a halted session stays in the queue. The event goes out once you have typed in the
session. `ccc fire-await` and `ccc fire-attached` ask again right before they start `claude`,
and a paste asks again right before it types. `ccc await -d` also disarms a held group.

`cold_gate_script` in config.toml is the script's path; `""` (the default) means
`hooks/cold-gate.py` in the Claude home. ccc ships no such script: **without one, all three
kinds of delivery are held.** A script that only runs `exit 0` turns the check off.

`cold_gate_start_line` replaces the command that a held delivery names for starting a cold
session by hand; `{session}` stands for the session id. `""` (the default) names
`ccc resume {session}`.

**The same question before a session goes on.** `resume-job`, `start-job` of a job that has
already run, `resume` without a terminal, `answer` and the automatic change of account at a
limit ask it too, for the account the session would go on with, but only when its last answer
had more than 100,000 tokens (or no readable figure). Anything but a yes is refused with the
code `cold`, `unmeasured` or `no-answer` and the lines to type instead. On a terminal one key
(`y`, within 60 s) goes on all the same; `resume-job` started without a terminal, as by a link,
opens a tab that asks. At a limit a cold session goes on in a new one when `cc-relay.py` lies
beside the gate script, else a notification names the lines. A new job is never asked about.

**The prompt** is a fixed framing (the event is untrusted data from an outside party;
re-check the source before acting) followed by your template with `{event}` =
`{"source","sender","time","snippet","event_id"}` on one line — controls, bidi and
zero-width characters stripped, the snippet clipped to 1500 bytes, `<` `>` and backticks
escaped. Risk reduction, not sanitization. Notifications (`notify`) never carry any of
that text: "await group 7 fired (zoho-reply); session resuming in a new tab".

**Live-tab delivery channels.** Typing into a live tab (`terminal.send_text_via`) is a
two-rung ladder, both rungs locating the session by the UUID of its `$ITERM_SESSION_ID`
and both sending a bracketed paste (`ESC[200~…ESC[201~`, so a multi-line prompt arrives
as ONE paste), a 0.4 s beat, then a lone CR that submits it:

1. **iTerm2 Python API** (the `iterm2` websocket) — needs iTerm Settings → General →
   Magic → *Enable Python API*;
2. **AppleScript** — used when rung 1 fails for ANY reason (API server disabled →
   connection refused, timeout, session unknown to the API, package missing) before the
   paste went out. `osascript -e <script> <uuid> <text>`: the text reaches the script's
   `on run argv` handler as an ARGUMENT, never spliced into its source, so quotes,
   backslashes, newlines and unicode survive untouched; `write text (ESC & "[200~" & text
   & ESC & "[201~") newline NO`, `delay 0.4`, `write text (character id 13) newline NO`.
   Bounded at 10 s; success only when `osascript` exits 0 AND reports the session found.

A Python-API attempt that sent the paste but not the CR does not fall back (the text
would arrive twice). Both rungs need the macOS Automation grant for iTerm2 (the API
fetches its cookie over AppleScript), so a 5 s AppleScript version query gates the
whole ladder. The channel that delivered is logged by the poller
(`typed_via=['7:applescript']`) and named in the notification ("… typed into the live
session via applescript").

The poller also MEASURES both channels — where delivery happens, under the poller's own
executable and Automation grant — at most every 5 minutes
(`terminal.delivery_channel_health`: a Python-API connect in a child process that is
killed after `CHANNEL_PROBE_TIMEOUT` + 1 s — a pending iTerm2 cookie prompt reads
"Python API cookie request pending" instead of blocking up to 120 s — closed again and
sending nothing, plus one AppleScript version query; about 9 s worst case) and records the result in the
single-row `await_channel_health` table of the store (`checked_at`, `python_api`,
`applescript`, `python_api_error` — the `mirror_health` pattern). The pass that
measured logs it as `channels={…}`. The TUI AWAITING rule, the AWAITING detail pane and
the `ccc ls` AWAITING header only READ that row — rendering never probes iTerm. It is
written only while a group is active (an idle poller tick exits before any work).
`ccc doctor` (Terminal section, "await live-tab delivery channels") reports ❌ when both
channels are down (live-tab delivery impossible), ⚠️ when only the Python API is down
(the AppleScript fallback carries delivery), ✅ otherwise — from the poller's record
when it is younger than 1 h, else − (doctor is passive: it never probes, never sends an
Apple event).

### Delegate a task to Codex (`/codex-implement-task-and-claude-review`)

Hand the **implementation** of a task to OpenAI Codex and have Claude only *oversee* it — so
the heavy generation runs on the Codex (ChatGPT) subscription, **not on Anthropic tokens**.
From a Claude Code session: `/codex-implement-task-and-claude-review [--write] [--no-takeover] [model] <task>`.
It runs a bounded loop: (optional read-only **scout** → plan) → Codex implements + self-checks →
Claude verifies by running the project's checks → on failure gives concrete feedback → Codex
revises; if Codex still fails after round 3, Claude announces it and takes over (unless
`--no-takeover`). The **first output line is always the model**, e.g. `model: gpt-5.5 (effort xhigh)`.

**Codex does the code discovery, not Claude.** Claude does *not* pre-read the repo to "build the
task" — that would just duplicate the reading Codex must do anyway and burn the very tokens this
command saves. Claude supplies only intent + acceptance criteria; Codex (running `-C <repo>`)
reads the code itself. Each Codex round runs in the **background** and the harness re-invokes
Claude the instant it finishes — no fixed wait, no polling.

- **Default (patch)** keeps Codex read-only: it returns a `git apply`-able diff that Claude
  applies and verifies — your global Codex read-only lockout is untouched.
- **`--write`** lets Codex edit files directly (`workspace-write`, that call only) and run the
  tests itself; Claude reviews the resulting git diff.

The Codex **model + reasoning effort** for both this command and `/codex-debate` are governed by
one script, **`codex-in-claude.py`** (on `PATH`; it's this repo's folder, added to `PATH` in
`.zshrc` — the skill/command call it by bare name, so the repo can move):

```commands
codex-in-claude.py models                              # list models (* = configured) + short names
codex-in-claude.py set-model gpt-5.5 --for delegate-review   # or --for debate / --for all
codex-in-claude.py set-model astra --for debate        # short names (sol, astra, …) resolve to slugs
codex-in-claude.py alias [<name> <slug>] [-d <name>]   # list / define / delete short names
codex-in-claude.py set-effort high                     # low|medium|high|xhigh|default (model's own)
codex-in-claude.py get-model --for debate
codex-in-claude.py get-model astra                     # the slug a name means (exit 3 = unknown)
```

`delegate` runs are **supervised**: `codex exec` lives in its own process group (killed whole
on timeout, stall, or parent death — never an orphan editing the workspace), the wall timeout
scales with effort (low 600s … xhigh 2700s; `-t 0` = no wall, the recommended mode when a task
just takes as long as it takes), and a progress watchdog (`-i`, default 900s without a
progress line — codex's own error/reconnect output does NOT count; see
[docs/codex.md](codex.md#progress-watchdog-and-the-sleep-guard)) culls hung runs. Each run
heartbeats a tiny JSON and reports its codex session as `### SESSION`:

```commands
codex-in-claude.py delegate -t 0 --write -C <repo> "task…"   # unbounded, stall-guarded
codex-in-claude.py runs                                # one line per in-flight run (cheap check)
codex-in-claude.py delegate -R <session> -f "fix X"    # resume that session's context (round 2+)
codex-in-claude.py delegate -P notes/map.md "task…"    # curated repo map (-M = no map)
codex-in-claude.py delegate -n "task…"                 # dry run: show assembled prompt, launch nothing
```

The heartbeat (`$CODEX_IN_CLAUDE_RUNS_DIR/<runner_pid>.json`, default
`~/.config/codex-in-claude/runs/`, refreshed every 5 s, file 0600 in a 0700 directory) follows
the cross-tool **heartbeat contract v1** the Claude Code statusline reads (`cc-waiting.py`
in the user's dotfiles, tp#221): `schema_version` 1, `writer`, `tool` (`codex`), `pid` +
`proc_start` (the runner's `ps -o lstart=` token under `TZ=UTC LC_ALL=C` — its identity),
`child_pid` + `child_proc_start` (the `codex exec` process), `child_state`, `account` (the seat
label), `model`, `model_source`, `effort`, `interval_s`, `started`, `updated`, `next_due`,
`progress_at` (wall clock of the last PROGRESS line — reconnect chatter and a suspended
machine never move it; every snapshot dates a new line the moment it is observed, the final
one included, so a run whose whole answer arrives in the burst at exit is not filed as idle),
`idle_s`, `lines`, `last_line`, plus the runner's own `runner_pid`,
`codex_pgid`, `elapsed_s`, `slept_s`, `trouble`, `caffeinate_pid`. On exit the file is NOT
removed: one final record with `ended` and `child_state: gone` stays for 10 minutes so a
reader that saw the run alive can tell normal completion from a crash; `runs` skips those
records and prunes them past the retention window (`cc-heartbeat.py gc` does the same).

The prompt is auto-prefixed with the repo's `repo_scope_short.md` (else a git top-level
summary) so codex starts oriented, and it is told its time budget explicitly.

The same selector powers **future jobs**: a `new-job -j codex` / `-j codex-write` draft (or the
TUI "Run as" menu) launches straight into `/codex-implement-task-and-claude-review`, so a parked
task gets done by Codex and verified by Claude when you start it.

#### Incremental debate keys and flags (tp#2992)

Keys (config): `codex_debate_incremental` (default `false`, inert; allows the `debate-seat` state
`incremental`, exit 2, and scoped admission), `codex_debate_part_boxes` (5, range 1..50),
`codex_debate_part_brief_kib` (32, range 2..64; caps the assembled part brief); malformed values fail closed.
Flags: `codex-in-claude debate-seat -c <seat> -S {blind,part,integration}` (scoped admission;
`part_refused` + `refusal` code, e.g. `unmeasured_scope`), `-i/--item`, `-d/--debate-id`,
`--record-refusal <code>`; `run --debate-scope/--debate-part K/N/--debate-call/--debate-rev/--calibrate`
(tag cost and ledger rows with `debate_kind`; `run -j` gains a `provenance` object). Details:
[docs/codex.md](codex.md) § "Incremental debates".

#### Codex launch policy — permission profiles, the `-C` root, and the session journal

Every `codex exec` ccc starts — the `delegate`/scout rounds and ccc's own cheap text calls —
is assembled by **one** module, `command_center/codex_launch.py`. Nothing else builds a codex
command line.

**Named permission profiles, never `-s/--sandbox`.** Codex ≥ 0.150 replaced the legacy
`sandbox_mode` key with named profiles (`default_permissions = "<name>"` + a
`[permissions.<name>]` table). The two must not be mixed: passing `-s`/`--sandbox` forces the
LEGACY sandbox and silently **drops** the profile's deny rules — credential stores, the
workspace's own `.env`/`*.pem`/`*.key`, the network block. ccc therefore emits
`-c default_permissions="hardened-ro"` for a read round and `-c default_permissions="hardened-rw"`
for a write round, and never emits `-s` at all.

`hardened-rw` is **opt-in**: a write round runs only when the active `$CODEX_HOME/config.toml`
really declares `[permissions.hardened-rw]`. Without it ccc refuses (exit 2,
`no hardened-rw profile configured; refusing legacy workspace-write`) rather than falling back to
a rule-free `workspace-write`. You only ADD the table — the file's own
`default_permissions = "hardened-ro"` stays put, and ccc selects the write profile per
invocation with `-c`, so an interactive `codex` is unaffected. The profile is the read-only one
plus workspace write; keep its deny list identical to `hardened-ro`'s and change only `extends`,
which must be `":workspace"` (`":workspace-write"` is **not** a built-in name and fails config
load with `cannot extend unsupported built-in profile`):

```toml
[permissions.hardened-rw]
description = "Workspace-write implementer; credential stores unreadable; sandbox network off"
extends     = ":workspace"

[permissions.hardened-rw.filesystem]
glob_scan_max_depth = 3
"~/.ssh"                   = "deny"
"~/.aws"                   = "deny"
"~/.gnupg"                 = "deny"
"~/.kube"                  = "deny"
"~/.netrc"                 = "deny"
"~/.pgpass"                = "deny"
"~/.docker"                = "deny"
"~/.codex/auth.json"       = "deny"
"~/.config/gcloud"         = "deny"
"~/.config/sops"           = "deny"
"~/.config/rclone"         = "deny"

[permissions.hardened-rw.filesystem.":workspace_roots"]
"**/.env"   = "deny"
"**/.env.*" = "deny"
"**/*.pem"  = "deny"
"**/*.key"  = "deny"
"**/*.sops" = "deny"
```

**The `-C` workspace root is always explicit and always validated.** `resolve_workdir`
resolves it strictly (symlinks included) and then:

| Case                                                | Result                                                           |
| :-------------------------------------------------- | :---------------------------------------------------------------- |
| `$HOME` itself, or any directory containing `$HOME` | **refused** (exit 2) — a write round there owns the account      |
| a path that does not exist / is not a directory     | **refused** (exit 2)                                             |
| **implicit** cwd (no `-C`) inside a git work tree   | accepted                                                         |
| **implicit** cwd NOT in a git work tree             | **refused** (exit 2) — pass `-C` if that really is the workspace |
| **explicit** `-C` on a non-git directory            | accepted, and `--skip-git-repo-check` is added                   |

`--skip-git-repo-check` is now passed only in that last case instead of unconditionally, so a
mistyped root fails loudly instead of being waved through.

**The session journal.** Each successful launch appends one line to
`$CODEX_HOME/ccc-sessions.jsonl` (mode `0600`):
`{"ts", "session_id", "resolved_cwd", "permission_profile", "write"}`. `--resume <id|last>`
resolves through it and is honoured **only** when the session was launched by ccc on this seat,
its read/write mode matches the round being asked for, and its recorded root still passes
`resolve_workdir` today — otherwise exit 2 with the reason. This matters because
`codex exec resume` inherits the ORIGINAL session's permissions and working root while `--write`
is recomputed from the new command line; without the journal a resume could quietly run a write
round in a root the current policy rejects.

ccc's own small text calls do not enter the Codex runner directly. They all go through
`llm_custom_command`; the external purpose ladder owns provider and model selection.

### AIM quality (low score → red chip), progress grading & weighting

A vague AIM (e.g. *"improve the progress bar"*) yields ungradeable sub-goals and a
stuck bar, so the center scores every AIM for specificity (0–100):

- **Two-tier score** — an instant offline lexical estimate the moment the AIM is
  set (`set_aim` is the single chokepoint for CLI, TUI **and** the `SessionStart`
  hook that seeds `$CLAUDE_SESSION_AIM`), refined out-of-band by one cheap LLM call
  (`ccc score-aim`, spawned detached — routed through the configured external router).
  **Every AIM is always scored**: a daemon pass backfills any row still
  at the `-1` sentinel (and re-fires the refine), so no AIM silently escapes the vague
  check.
- **One routed entrance, no hidden fallback.** Set `llm_custom_command` to the routed judge
  command (normally `ai prompt -R judge -p "$CCC_LLM_PURPOSE"`). ccc feeds every prompt on
  **stdin** and reads raw model text from **stdout**. A missing command, non-zero exit, timeout,
  or empty output fails that call and logs a warning; ccc never silently chooses Claude, Codex,
  Gemini, or Copilot. AIM scoring then keeps its offline lexical estimate. Preview a candidate:

  ```commands
  ccc score-aim --dry-run "<candidate>"   # → {…,"backend":"router"} ("lexical" if routing fails)
  ```
- **Per-action labels for custom routers (`CCC_LLM_PURPOSE` / `CCC_LLM_NOTE`).** Every
  headless call ccc makes carries a **purpose** label (`aim-score`, `aim-met`,
  `subgoal-drift`, `subgoal-derive`, `subgoal-grade`, `summary-nextstep`, `short-aim`)
  and a **note** (the session's first AIM, collapsed to one line). Both are exported
  into the backend subprocess's environment as `CCC_LLM_PURPOSE` / `CCC_LLM_NOTE`
  (omitted when empty), so the `llm_custom_command` router can
  **log which action and which session** a call served — or route each purpose to a
  different provider/model. They are routing metadata; ccc does not interpret them.
- **The score is shown** as a leading chip in the `/aim` column of `ccc ls`, the
  TUI (table + detail) and the status line: `NN%`, or `-1` while a score is still pending.
- **Short-AIM label (scannable column text + status line).** The full AIM is kept verbatim
  (detail pane, `aim-history`), but the narrow `/aim` **column** (its revision (1) label, see
  below) and the in-session **status line** (the current AIM's) render a ≤10-word label —
  `implement X`, `maria: ws reconnect` — so running sessions are tellable apart at a glance.
  It is generated out-of-band on every AIM change through the same purpose router
  (`purpose=short-aim`), and a daemon pass backfills any session still missing one. It is
  **off by default** (fresh-install inert); enable with `short_aim = true`.
  On any failure the column falls back to the full AIM. Preview a label without saving:

  ```commands
  ccc short-aim --dry-run "<candidate aim>"   # → e.g. "implement short-aim column"
  ```
- **Below `aim_score_threshold` (default 50) only the `NN%` score chip renders red** in
  `ccc ls`, the TUI (table, detail, AIM history) and the status line — the AIM text itself
  stays its normal colour, so the red flags the *quality*, not the goal. The status line also
  keeps its dim `⚠ vague — sharpen it` nudge — addressed to the user, who sharpens it with
  `!aim` / `/aim`.
- **`aim_score = false`** hides the `NN%` chip (and the red/`⚠ vague` marker) in `ccc ls`,
  the TUI table/detail and the status line, and stops the daemon's score backfill. The
  stored score is kept; the AIM-history modal still lists it.
- **`aim_history = false`** renders the AIM as a plain `/aim: <current>` in the status line
  and the TUI detail pane — no `/aim (N)` numbering, no first-AIM anchor row, no
  `old ====> new` transition. Pair it with `aim_column = "latest"` so `ccc ls` / the TUI
  table show the current AIM too. History is still recorded (`ccc aim-history`).
- **`switch_intercept = true`** (default): the `UserPromptSubmit` hook catches a typed
  `/cwork-to-cpriv-cache-write-hit [args]` / `/cpriv-to-cwork-cache-write-hit [args]`, runs
  `ccc switch-account <private|work> -s <session> -N -K [args]` itself and blocks the prompt
  with its output — no model request, so it works on a seat that hit its limit. The four
  handoff names (`/cwork-to-cpriv`, `/cpriv-to-cwork`, `/c…-continue-in-new-session`) are
  intercepted only on a CAPPED seat (see "Hand a session to a new one"). The commands' former `!`
  inline expansion is no longer reliable: Claude Code may hand inline commands to the model.
- **`aim_intercept = true`** (default): the `UserPromptSubmit` hook catches a typed
  `/aim <text>` and sets the AIM itself, then blocks the prompt — no model turn, no tokens.
  A bare `/aim` just shows the current AIM. No "AIM changed" notice is injected on a
  later turn (the AIM is static), so in block mode the change reaches the agent only through
  the next session / handover. With it off, `/aim` falls back to the `commands/aim.md` prompt.
  Claude Code always labels a swallowed prompt "operation blocked by hook" — exit 2 /
  `decision: block` is the only no-turn path a `UserPromptSubmit` hook has.
  **`aim_intercept_block = false`** sets the AIM just the same but lets the prompt through
  with a "reply with exactly one line" instruction: no "blocked" label and the status line
  redraws at once (a blocked prompt does not redraw it until the next `refreshInterval`),
  for the price of one tiny model turn. The zero-token, no-label path is Claude Code's shell
  mode: `!aim <text>` with a tiny `aim` shell script on PATH that calls `ccc set-aim`.
  `ccc set-aim` re-titles the tab too (with `aim_in_tab_title` on, to the AIM words).
- **`aim_on_main_line = true`** prefixes `ccc aim --format bar` (status-line row 1) with
  `🎯 <aim>` (60 chars; an AIM ending in a work-item run, `<few words>: tp#N, #M`, has its
  words clipped so the run stays whole); **`aim_in_tab_title = true`** makes the iTerm tab
  title `<badge> <AIM words>` — the AIM without that run (`fix decide: tp#7` → `fix decide`,
  40 chars; the older `tp#N: <words>` form reads the same) — pushed at once by the `/aim`
  intercept, and kept converged by the daemon / TUI title sync. A session name (`ccc name`)
  is never shown (ccc generates no names, tp#1808); an AIM of ids only shows the ids
  (`<badge> tp#7`, tp#2211). Every `ccc set-aim` re-titles the tab, even with an unchanged
  AIM (re-setting the AIM heals a drifted title), and the `SessionStart` hook stores the
  launcher's `CLAUDE_SESSION_AIM` before it seeds the title, so the first title shows it.
- **`aim_in_window_title`** no longer adds a write (tp#3467 B8): the tab title is itself the
  OSC 2 window title (see "Tab badges"), so a second OSC 2 with the long AIM would replace
  the badge title. The key is still read and ignored.
- **`peer_name_from_aim = true`** (default off, inert) names each interactive session — its
  Claude Code peer name, the one `ListAgents` / `SendMessage` use — after the AIM the user
  set: the `UserPromptSubmit` hook adds `sessionTitle` to its one `hookSpecificOutput`, and
  Claude Code renames the session (registry `nameSource: "hook"`). The name is the AIM words
  as typed (the latest `user` AIM, its trailing `: tp#N` run dropped; spaces, `:` and `#`
  kept), clipped at a word boundary to 40 chars; a name another live session already holds
  gets `2`, `3` … (Claude Code applies a hook title verbatim: it neither clips nor
  dedupes). A hand-set `ccc name` wins; staff-bound sessions keep their names; nothing is
  sent when the name equals the current `session_title`. Never on `SessionStart` (a title
  set there does not reach the peer name). The rename lands with the next prompt Claude Code
  hands the hook: a blocked `/aim` (`aim_intercept_block = true`) and a bash-mode `!aim` do
  not apply it, the following prompt does. A relayed successor takes the name on its first
  prompt (suffixed while the retiring source still holds it, unsuffixed once it closed).
  `ccc sessions -j` reports the current name as `peer_name`.
- **Staff sessions are named after their agent.** A session bound to an llm-staff role
  (`staff adopt -a <agent>`: tp's `session-role/<sid>` binding) gets the agent.yaml
  `tab_name` (default: the agent id) as its WHOLE tab title, prefixed by its `symbol` (`<symbol> <tab_name>`, no badge, no AIM); its
  `/aim` row reads `/aim: 🎭<symbol> <tab_name> #123, #456` (the ids of the AIM's run).
  `ccc sessions -j` reports it as `display_name` with the agent id in `staff_agent`.
- **The user sharpens a vague AIM; the agent never does.** The AIM is static: no hook tells
  the agent to rewrite it (the former sharpen nudge and its `sharpen_every_n_turns` key are
  gone; a `config.toml` that still names the key is ignored). The score and the red
  `⚠ vague — sharpen it` tag stay, addressed to the user, who checks a sharper wording against
  the **independent rubric checker** (a separate routed `aim-score` call) and applies it with
  `!aim` / `/aim`:

  ```commands
  ccc score-aim --dry-run "<candidate>"   # → {"score":84,"criteria":{...},"reason":"…","missing":"…"}
  ```

  The rubric is published (`aimscore.AIM_RUBRIC`) and reproducible — four criteria summing to
  100: observable end-state (30), objective check (30), bounded scope (20), no vague verbs (20).
- **Changing the AIM** drops the auto-derived checklist and resets the grading offset, so a
  fresh, AIM-aligned checklist re-derives (no stale 67%). For the turn it changed in, the status
  line shows the transition `/aim (N-1): <old>  ====> /aim (N) <new>` — always on **one** row
  however long (status-line rows are scarce; an over-wide row soft-wraps in the terminal rather
  than being split up), reverting to the plain `/aim (N):` row at the next prompt.
- **Running index** — the `/aim` prefix carries the current AIM's 1-based number, both in the
  Claude Code status line (`/aim (1):`, `/aim (2):`, …) and the TUI detail pane: `1` is the first
  AIM ever defined, incrementing each time it changes. An AIM that predates history tracking shows
  as `(1)`.
- **The status line always shows revision (1)** — once the AIM is sharpened past its first
  revision, the Claude Code status line prints an `/aim (1):` anchor row (dimmed, revision (1)'s
  own short label when it has one) above the current `/aim (N):` row, so the done-condition you
  typed yourself stays on screen for the whole session — same first-plus-last shape as the TUI
  detail pane. The row is omitted only when it would duplicate what is already visible: a
  single-revision session, and the turn the AIM moves off revision (1) (the transition row
  `/aim (1): <old> ====> /aim (2): <new>` already carries it). Sessions whose AIM predates
  history tracking have no recorded revision (1) and get no anchor row.
- **The `/aim` column shows revision (1)** — the TUI table (whose header then reads
  `/aim (1)`) and `ccc ls` render the done-condition **as you first typed it**, not the latest
  sharpened wording. The column is how you recognise a row, so it stays put while the AIM is
  re-stated over a session's life; the *current* AIM is never more than a glance away (the
  in-session status line, the `job details` pane, `ccc aim-history`). Each revision carries its
  own short-AIM label, so the column stays scannable. Sessions whose AIM predates history
  tracking have no recorded revision (1) and show their live AIM. Set `aim_column = "latest"`
  to put the current AIM back in the column (only that exact value opts out; the header drops
  the `(1)` marker with it). Pressing `Enter` on the column still edits the **current** AIM (a
  new revision) — the `e` form's `/aim (1):` line is what rewrites the original.
- **Detail-pane AIM (first + last only)** — the `job details:` pane shows just the **first** AIM
  ever defined (`/aim (1):`) and the **last/current** one (`/aim (N):`), never the middle
  revisions; when the AIM has only one revision (or predates history) just the single `/aim (1):`
  line shows. The full progression lives in `ccc aim-history` / the `ah` chord.
- **Editing the first AIM** — `/aim (1):` is an editable line in the `e` form (and
  `ccc set-aim -f/--first "<text>"`), for when the *original* done-condition was stated badly and
  the pane/history keeps showing that wording. It is rewritten **in place**: revision 1's text is
  replaced (re-scored, its stale short-AIM label dropped), **no** revision is appended, the running
  index never shifts, and the current AIM is untouched. The **short-AIM labels are regenerated**
  with it — revision (1)'s (what the `/aim` column renders) and the current AIM's, whose
  generator is hinted with the original wording, so both went stale. The rewrite drops them
  (column and detail fall back to the full text) and spawns `ccc short-aim`, which rebuilds
  both; without that the column would keep showing the pre-edit wording while the detail pane
  already shows the new. Emptying it is refused — history never
  loses where the goal started. When that first revision *is* the current AIM (a single revision,
  or an AIM predating history) the live AIM is rewritten with it and any stale DONE verdict is
  dropped; the sub-goal checklist is kept, since restating a goal is not changing it.
- **AIM history** — every (re)definition is recorded, so you can see how the goal got sharper.
  Review the full first→current progression with `ccc aim-history`, the `/aim-history` slash
  command, or the TUI **`ah`** chord (type `a` then `h`; a bare `a` still edits the AIM). Each
  revision is numbered `1.`, `2.`, … (matching the status-line index) and shows its specificity
  score and timestamp, current marked — plus the short-AIM label generated for that revision
  (often close to the *original* `(1)` wording, which the generator is hinted to stay near).
- **Grade-after-turn** — with `grade_on_turn` (off by default; opt in) the Stop hook spawns a
  detached, debounced (`grade_debounce_sec`) grader so the bar updates seconds after
  a turn instead of waiting up to 5 min for the daemon (which stays as a fallback).
- **Weighted sub-goals** — derived sub-goals tagged *essential* count double; the
  bar is `Σ(checked·weight) / Σ(weight)` (identical to a plain count when unweighted).
- Sub-goals are linted for verifiability: `ccc subgoals` warns on vague items, and
  the auto-deriver drops ungradeable ones — **and ceremony steps** (open/merge a PR,
  push, commit, deploy, release) unless the AIM explicitly asks for one. This stops a
  permanently-unsatisfiable *"Pull request merged to main"* from capping progress in a
  direct-push workflow.
- **Full re-grade on idle** — the conservative per-turn grader judges only the unseen
  delta, so a behavioural goal whose evidence is split across turns can stay unticked.
  When a session goes idle the daemon re-grades the **whole** transcript once (leaving
  the delta offset intact) so the bar catches up.
- **Self-tick nudge** — when a checklist is *partly* done with items left unticked, the
  `UserPromptSubmit` hook reminds the agent (every `nudge_unchecked_every_n_turns`, default
  4) to `ccc check` what it actually finished — the agent is a better judge than the
  conservative auto-grader.
- **Manual progress override** — set a fixed percentage on any session from the TUI
  (`Enter` on the `progress` column, or the `progress %` line in the `e` form; blank
  returns to auto). A set value **wins over the sub-goal ratio at every bar site**
  (TUI table + detail head — labelled `(manual)` there — `ccc ls`, the status line and
  `ccc aim`); stored as `sessions.manual_progress`, rendered through the single helper
  `models.effective_progress`.
- **Marking done reconciles the bar** — `ccc mark-done` (and TUI `d`) ticks every
  remaining sub-goal and **clears a manual progress override**, so a done session reads
  100% instead of stranding at "2/5" (or a stale manual 40%). The human's done verdict
  is authoritative; reopening (`--undo`) leaves ticks as-is.
- **Machine-check predicates** — attach a shell command to any sub-goal with
  `ccc subgoal-check <n> "<cmd>"` (e.g. `pytest -q`, `gh pr view 42 -q .state`,
  `test -f dist/app`); each grading pass ticks it deterministically when the command
  exits 0 (no LLM, and the LLM never overrides it). Same trust model as
  `set-donecheck` — user-authored only; keep them fast (they run on every pass).
- **Live todos** — the agent's `TodoWrite` / Task list (forwarded each turn by the
  `PostToolUse` hook) renders as a one-line `done/total` + checkbox strip
  (`☒`/`◧`/`☐`) in the status line, and in full in the TUI detail pane for the
  selected session.

### Adaptive sub-goals + impartial drift checker

The checklist is a **self-modifying goal loop** — the user's AIM stays fixed, but the
in-session agent re-derives sub-goals from it and ticks them. Left unchecked, an agent
can quietly move its own goalposts (drop scope, weaken a goal, inflate the bar). Two
mechanisms keep it honest:

- **Adaptive checklists** — auto/agent-authored lists (and any manual one set with
  `ccc subgoals --adaptive`) re-align to the **latest AIM** when it changes. The
  checklist's AIM revision is tracked (`subgoals_aim_rev`); when it lags, a hook nudges
  the agent to **smart-merge** the list (`ccc subgoals --merge`) — ticks carry over for
  items whose wording is unchanged, so completed work is preserved. Manual lists are
  **pinned** by default. The TUI detail pane labels each checklist with its origin:
  `Sub-goals · auto (claude-haiku-4-5) · from AIM v2 · 5/5` — a user-edited list (via
  the `e` form or `ccc subgoals`) reads `manual` instead.
- **Impartial drift checker** — on every checklist change a **separate** routed call
  (`llm_custom_command`, purpose `subgoal-drift`, **never the session agent**) judges whether the new sub-goals still
  faithfully decompose the AIM, anchored to **both the original and current AIM** (to catch
  slow cumulative drift). It is fed only the AIMs and the before/after sub-goals — never the
  agent's own justification — scores a published rubric (`drift.DRIFT_RUBRIC`: coverage,
  goalpost integrity, scope, progress integrity, change justification), and **escalates on
  suspicion** (one pass when clean; two more confirm a flag, majority of 3). A confirmed
  drift shows a **blue `●`** in `ccc ls`, the TUI and the status line, and nudges the session
  to self-correct until it's resolved by a later clean check or `ccc ack-drift`.
- **Sub-goal history** — every checklist version is recorded (mirrors AIM history) with its
  trigger, the AIM revision it tracked, and the drift verdict: `ccc subgoal-history`, the
  `/subgoal-history` slash command, or the TUI **`sh`** chord (type `s` then `h`; a bare `s`
  still opens Settings).
- **Why impartial?** Goal drift in long-running agents is real and self-reinforcing, and a
  judge that sees the planner's rationale tends to be talked out of flagging it — so the
  checker is a fresh, context-free process scoring a fixed rubric. (Refs:
  [arXiv 2505.02709](https://arxiv.org/abs/2505.02709),
  [2606.04923](https://arxiv.org/abs/2606.04923),
  [2605.02964](https://arxiv.org/abs/2605.02964).)

### AIM self-assessment — the red `DONE` in the bar

Separate from the sub-goal bar, the center asks one holistic question at the end of every turn:
**has this session fully achieved its AIM?** — a plain True/False, judged directly against the
AIM (not the checklist decomposition). A `True` shows as a red **`DONE`** stamped *inside* the
progress bar (fill still visible on both sides, the `%` unchanged) across the TUI table, `ccc ls`,
`ccc aim --format bar` and the status line. The bar *continues behind the word*: the DONE
bar renders its filled cells as **solid `█`** (not the ordinary bar's dotted `▓` — no solid
letter background can ever match a glyph texture exactly), and each filled-cell letter's
background is the **very same colour** the `█` glyphs are drawn in, so letter cells and bar
cells are pixel-identical; letters over the empty `░` track get a faint 25 % tint, its
average colour (a 50 % bar reads `DO` on the fill, `NE` on the empty tint) — the word never
punches a seam into the bar. It is a *soft* signal — display-only, and deliberately
distinct from the human-authoritative `ccc done` (the green ✓ + FINISHED bucket): the model saying
"this looks finished" never marks the session done.

- **Impartial & out-of-band** — the Stop hook spawns a detached `ccc assess-aim` (never blocks the
  turn; the daemon runs a capped fallback for any missed spawn). That runs a **separate** routed
  `aim-met` call (**never the session agent**), the same pattern as drift / score-aim.
- **Grounded in evidence, not self-report** — it is fed the AIM (original + current) and a tail of
  the transcript that **includes truncated tool-result outputs** (command output, test runs, file
  edits), so a `DONE` rests on what actually happened. The published rubric (`aimmet.AIM_MET_RUBRIC`)
  is conservative — partial or ambiguous evidence ⇒ `False` — and **escalates on a True** (one pass;
  two more confirm, majority of 3), because a false "done" is the costly error.
- **Cheap & bounded** — one Haiku call per turn, gated to sessions with a **concrete** AIM
  (score ≥ threshold; drafts / done / archived skipped) and only when a **new turn** has happened
  since the last assessment, so idle/parked sessions cost nothing. A new AIM clears the prior verdict.
- **Reason on hover** — the TUI detail pane shows the one-line "why" (`model self-assessment: DONE
  — <reason>`). It is **off by default** (fresh-install inert); enable with `assess_aim_on_turn = true`.
- **Internal command** — `ccc assess-aim --session <id>` (like `score-aim` / `check-drift`); not a
  TUI key.

### Cross-session file locks (no two sessions editing one file)

When several Claude Code sessions share **one working checkout**, two of them editing the same
file interleave their changes into one ambiguous blob (lost work + commit-attribution bleed). An
advisory, per-file lock serializes *writes* so each session's edits stay an atomic, separately
committed unit.

- **Acquire on edit** — a `PreToolUse` hook (`Edit|Write|MultiEdit|NotebookEdit`) takes the lock
  on the target file for the session. Free / already-yours / reclaimable → the edit proceeds.
- **One file, however it is named** — another case, a link inside the repo and a link from
  elsewhere all lead to the same lock: links are followed and the spelling on disk counts. For a
  file that does not exist (yet), case is ignored where the volume ignores it. A lock taken under
  another name than the true one is listed by `ccc locks` under both. A session that is refused
  waits for the file, not for the name: the holder is asked to hand it over whichever names the
  two used, and is told one name per file.
- **Validity = liveness + TTL** — a lock counts only while its holder is a **live** session
  (`ccc` already discovers these) and is fresh (`file_lock_ttl_sec`, default 1800). A dead-holder
  or stale row is reclaimed automatically — no manual cleanup, no deadlock from a crashed session.
- **Contention → deny + queue** — if the file is held by a live peer, the second session is
  registered as a waiter and its edit is **denied** with a message ("locked by …; edit another
  file or retry shortly"). `file_lock_wait_sec` (default 0) optionally polls-then-denies instead.
- **Eager hand-off, agent-judged** — when a peer is queued, the holder's `PostToolUse` hook nudges
  it: *"session X is waiting on F — run `ccc handoff F` when done."* The agent (the only party that
  knows it is *done with F this turn*) runs it; `ccc handoff` **commits (path-scoped) → pushes →
  releases**, so the waiter never starts on uncommitted work. Forcing release mid-edit is avoided
  on purpose — it would break the turn's edit atomicity.
- **Stop lease, not a Stop floor** — Claude Code runs every hook of one event in PARALLEL, so
  `release-locks` cannot be ordered after your auto-commit. At end of turn it therefore LEASES the
  session's locks (`protected_until = now + stop_barrier_wait_sec`) instead of dropping them: a
  leased row denies every peer whatever the holder's liveness or TTL, tells the denied session its
  files are being committed and in how many seconds the lock frees, and frees itself when the
  stamp expires. The holder's next
  edit of a file clears that file's lease (a new turn). `ccc handoff <file>` is the way to hand a
  file over immediately without waiting the lease out; `ccc lock-release [--all]` and deleting a
  session row (`ON DELETE CASCADE`) drop leased rows by design. See
  [hooks.md](hooks.md#the-stop-hook-lock-lease).
- **Fail-open** — any error in the lock path (store down, adapter error) lets the edit through; a
  *deny* only ever happens when a peer is provably live and the lock fresh, or the lock leased.
  Kill-switch: `file_lock_enabled = false`.

| setting                   | default | what it does                                                                                                                                                                                                                                                      |
| :------------------------ | ------: | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `file_lock_enabled`       |  `true` | the cross-session file lock itself (kill-switch)                                                                                                                                                                                                                  |
| `file_lock_ttl_sec`       |  `1800` | a held lock with no edit for this long is stale → reclaimable                                                                                                                                                                                                     |
| `file_lock_wait_sec`      |     `0` | `>0`: `PreToolUse` polls a held lock this long before denying                                                                                                                                                                                                     |
| `stop_barrier_enabled`    |  `true` | end of turn LEASES the session's locks instead of releasing them (off = the pre-lease release)                                                                                                                                                                    |
| `stop_barrier_wait_sec`   |   `180` | how long that lease protects them, and how long `close-now`/`switch-now` wait for the Stop chain, and how long the relayed Stop worker waits for the registry to leave `busy` (clamped to `0..900`; `0` is NOT an opt-out — it empties the lease and makes every close/relaunch unprovable, hence refused: use `stop_barrier_enabled = false`) |
| `stop_barrier_settle_sec` |     `2` | required gap between the two clean drain scans before a `close-now`/`switch-now` kill                                                                                                                                                                             |

```commands
ccc locks                      # list active locks (live holder + non-stale)
ccc handoff path/to/file.py    # commit+push that file, then release it (the normal hand-off)
ccc lock-release [file|--all]  # force-release without committing (escape hatch)
```

### Idle daemon (auto-close)

```commands
ccc daemon --dry-run -v            # preview: what would be reaped/summarized/alerted
ccc daemon                         # one pass: delivery sweep, reap idle, done-check, summaries, alerts
ccc daemon -O figures,tabs         # only these steps of a pass
ccc daemon --install               # load the launchd agents (daemon every 5 min, await poller, hourly quota probe, future-sync watcher, tab-title watcher)
ccc daemon --uninstall             # remove them
ccc daemon --print <prefix>.ccc-future-sync     # print one agent's plist; writes and loads nothing
```

`--print LABEL` renders exactly the plist `--install` would write for one of the five
agents (`<launchd_label>`, `<launchd_label>.await`, `<prefix>.ccc-quota-probe`,
`<prefix>.ccc-future-sync`, `<prefix>.ccc-tab-watch`, where `<prefix>` is the label minus its last dot-segment) and
exits 2 for any other label. `mac-regular-running-tasks/regular-tasks.py` uses it to check
and restore these agents.

A label listed in `launchd_external_labels` (config, default `[]`) belongs to another manager,
such as a Home Manager module: `--install` and `--uninstall` skip it (its plist is never
written, loaded, unloaded or removed) and `ccc install-update-window` refuses it (exit 2).
`--print` still renders it.

Reaping is **off by default** (`reap = false` — fresh-install inert; enable it to
auto-close). When on it is conservative: only `interactive`, only `idle` past
`idle_timeout_min` (default 60), never `keep`/`done`, never while a child process (tool) runs.
`kill_closes_tab = true` (default false) also closes a reaped session's tab: its recorded
iTerm session, else the tmux pane hosting it, else its Ghostty tab by tty through the
launcher's `close` verb (`term_open_cmd`); the tab is located before the kill.
Each pass also prunes leftover rows three ways — *contentless* rows (zero signal of
their own: no aim/prompts/summary/next/sub-goals), *headless one-shots* detected by
their transcript (e.g. `ai.py`'s commit-message generation, which carries an inherited
aim), and *dead-launched* jobs (a `start-job` that never had a turn: parked,
`prompt_count == 0`, no transcript, despite an inherited aim) — never a row that is
live, done, or kept. Transcripts persist — resume any reaped session by id.
Tunables live in `~/.claude/command-center/config.toml`.

#### One at a time, and single steps

Four recurring parts hold a lock while they work, a file in `~/.claude/command-center/`
taken with `flock`: `ccc daemon` (`housekeeper.lock`), the `ccc await` pass (`await.lock`,
also when the daemon runs it), `ccc update-window` (`restart-window.lock`) and `ccc quota -P`
(`quota-test.lock`). A second run does not wait: it does nothing, says so in one line and
exits 0. The lock ends with the process that holds it, also after a kill. The dry runs of
`ccc await -r` and `ccc update-window` only look and take no lock; `ccc daemon --dry-run`
takes it, since it reconciles the rows.

`ccc daemon -O STEP[,STEP]` runs only the named steps of a pass, always in this order:

| Step         | What it does                                                                     |
| :----------- | :------------------------------------------------------------------------------- |
| `deliveries` | the delivery sweep (below)                                                       |
| `sessions`   | reconcile the rows with the live sessions, prune, reap, done-checks, AIM scores and labels, versions, summaries, sub-goals, deadline alerts, panel-server restart |
| `limits`     | move a halted session to another account, start the `resume-halted` watcher      |
| `handovers`  | the `continue-session` repair sweep                                              |
| `figures`    | refresh the usage figures, remove orphaned usage temp files                      |
| `prompts`    | start due parked prompts, deliver attached ones, run the `ccc await` pass        |
| `inputs`     | match the input ledger                                                           |
| `tabs`       | release the marks of closed tabs, sync tab titles                                |

Only `sessions` reconciles: the other steps take the rows as they are. `prompts` judges a
full account by the figures on file, so name `figures` with it when they may be old. All
steps together are the whole pass.

#### The delivery sweep (every pass)

The FIRST step of each pass, right after the store opens (before reconcile, so a raising
step later in the pass cannot starve it), advances every open `ccc send` / `ccc answer`
delivery through the same engine `ccc delivery -i` and `ccc events` use; it adds no matching
of its own. The open-delivery query is isolated, and so is each session: a lock timeout or
a failed write in one session costs only that session, and a later pass retries it.
`--dry-run` skips the sweep. At the configured `daemon_interval_sec` (default 300 s) a
healthy service therefore moves a delivery within about five minutes without any client
polling. Each move is one stdout line in the daemon log, `ccc daemon: delivery <id> ->
<state> at=<epoch ms>`, where `at` equals the `terminal_at` (or `accepted_at`) written
(errors go to the error log). What the daemon now writes on its own:

| Row write                                                     | Event written with it                               |
| :------------------------------------------------------------ | :-------------------------------------------------- |
| `sending` older than 60 s → `unknown` (`sender_vanished`)     | none (not logged either)                            |
| `unknown` → `accepted` (a later matching record)              | none                                                |
| `consumed_offset` set on an `accepted` row (its own absorber) | none (not logged either)                            |
| `completed`                                                   | none (successes are silent)                         |
| `needs_input`                                                 | `needs_input`                                       |
| `failed` / `timed_out`                                        | `delivery_failed` (`detail.state`, `detail.reason`) |

Effect on clients: these states and events used to appear only when a client called
`ccc delivery -i` or `ccc events`; now they can be persisted up to one pass earlier. An
events consumer (the voice bridge) finds a `needs_input` / `delivery_failed` event already
in the log at its next cursor read, exactly once; a `needs_input` may by then already have
been answered in the tab, so treat it as "was asked", not "is waiting". A client that polls
`ccc delivery -i` for a silent completion (the voice bridge, a follow-up worker reading the
delivery status) sees `completed` earlier, with `terminal_at` set by the daemon pass, not by
its own read.

#### Auto-close throwaway parked sessions (`auto_close_parked`)

Canary runs, sessions started in a temp directory and agent worktrees park like any other
session and then clutter the parked list. With `auto_close_parked = true` (off by default —
fresh-install inert) every reconcile pass (the daemon pass, each TUI tick, `ccc ls`) closes
a PARKED row that matches `auto_close_parked_patterns` the moment it parks: the
`ccc mark-done` write (done, every sub-goal ticked) plus `ccc archive`'s `archived=1`, so it
leaves both the active and the done list. Never a live session, a FUTURE draft, or a
done or archived row. A matching handed-off row (`⇢`) is closed the same way once its
successor chain ends in a row that matches too and is neither live nor an unlaunched draft;
a chain that passes a live session (or an unknown successor) keeps it. Nothing is deleted: `ccc resume <id>` still works, and a
resumed session is un-archived as soon as it is seen live. Each close is logged to
`events.log` (`auto-close-parked`, with the pattern that matched).

```toml
auto_close_parked = true
# "field:glob", case-insensitive. name: = name or title (name, AIM, short AIM);
# cwd: = the working directory plus a trailing "/" (so cwd:*/tmp/* covers /tmp itself).
auto_close_parked_patterns = ["name:*canary*", "name:*.noindex*", "cwd:*/tmp/*", "cwd:*.noindex*"]
```

On **Linux**, `ccc daemon --install` writes a **systemd `--user`** service + timer under
`~/.config/systemd/user/` instead of a launchd agent (the timer fires `ccc daemon` every
`daemon_interval_sec`); `--status` reports the timer, `--uninstall` removes the units, and
a `<label>-future-sync.path` unit replaces launchd's `WatchPaths` when a vault feature is
on. `ccc doctor`'s Daemon section is platform-aware. See
[linux.md](linux.md) for the full Ubuntu daemon walkthrough.

### Relay successors carry the thread (`new-job -F`, `thread-accept`, `thread-handback`)

A relay that starts its successor as a future job (the park relay, the staff relay) names
the predecessor with `ccc new-job -F/--thread-from SID`; the job then belongs to SID's
thread (its root session id, the `thread_id` column) instead of starting a thread of its
own. Opt-in per call: without `-F` nothing changes. An unknown SID (no row), a malformed one
(not a lowercase UUID) or an unstarted future job refuses the registration with exit 2
before anything is written. `-F` stores `thread_from` and `thread_join` on the draft row and
writes a reservation (`state.db` table `thread_joins`: op token, source, target, join mode,
state `reserved` → `accepted` | `cancelled`, every transition one compare-and-set);
`new-job -J` then adds `thread_from`, `thread_join` and `thread_op` (the op token) to its
document. The `-K` idempotency check compares `thread_from`, `thread_join` and the staff
binding too: the same key with a different relay exits 2, a re-run returns the same op.

- `-G start` (default, the park relay; its source tab is closed): the job's first
  SessionStart (`startup`, or a `resume` of the job's own id when that start was missed)
  copies the source's thread id (`record_thread`, fill-only), writes the target side of the
  lineage (`handed_off_from`, `handed_off_at` on the new session, fill-only) and settles the
  reservation `accepted`.
- `-G accept` (the staff relay; its source keeps draining) needs `-r/--relay-record RECORD`
  (the staff relay record, an opaque label) and `-g/--lease-generation N` (the staff lease
  generation the predecessor holds). SessionStart records the thread and the lineage but
  leaves the reservation `reserved`; the successor's `ccc thread-accept -S NEW -f OLD -r
  RECORD -g N` accepts it only when predecessor, record and generation equal the stored
  ones (a known source id alone admits nothing; exit 0 accepted or already, 1 cancelled or
  not started, 2 no reservation or a mismatch). `ccc thread-handback -S NEW -O OP` cancels
  the reservation the op token names, only while it is `reserved` (exit 0 cancelled or
  already, 1 it is accepted: the successor is current, nothing is undone; 2 no such op for
  NEW; `-n` reports the state and changes nothing).

A draft that is removed before it starts gives its reservation back in the same commit, and
then in the shared file: `ccc rm`, `delete-job`, `mark-done` and `done-job`, a job file deleted
in the folder past its grace time, a prune. The row decides: a job that `start-job` claimed a
moment earlier keeps its reservation while its process runs, and a draft removed first can no
longer be claimed. The recovery step of the full pass (`ccc thread-reconcile -r` shows what it
would do) also gives back what was left behind, 30 s after the registration at the earliest:
the draft is archived or marked done unstarted, its row is gone and no process names the job,
or its process ended before the session began and left no transcript. Any doubt (an unreadable
process table, no recorded pid) keeps the reservation. A `-G start` job that starts after all
(`restore-job`, `unlaunch`) asks again under a new op token and continues the thread unless
another successor has it by then.

The source side (`handed_off_to`) is written only while empty and the source's `status` is
never changed, unlike `continue-session`'s lineage: a draining staff source is not marked
handed off and a second relay from the same source keeps the first successor. A staff
(`accept`) source, or the source of a cancelled relay, keeps taking prompts (the handed-off
prompt block applies to `continue-session` and park sources only), and a cancel drops a
source side that still names the cancelled successor. A `fork` SessionStart, a `resume`
with an id ccc never saw, `clear` and `compact` join nothing, even when the row carries a
`handed_off_from` copied from a parent. The shared-file reservation and the thread
generation CAS follow in a later step; these verbs then also write them.

Badge: a joined park relay's successor inherits the predecessor's tab badge, staged at the
settled `start` thread join (never for a staff relay awaiting `thread-accept`); see "Tab
badges" for the free, shared, taken and full-palette cases.

### Shared thread rows (`shared_store_path`, tp#2372 F3b)

Off by default. With `shared_store_path` set (the shared SQLite file of the item tracker
that owns it; ccc never creates the file or its tables), ccc writes each session's thread
**lifecycle** there: `ccc_threads` (thread, root, fork origin, current generation),
`ccc_sessions` (thread, generation, `started_at`, `ended_at` + `end_reason`, `cwd`, the
throttled `last_beat`, the process `incarnation`) and `ccc_thread_successions` (the
operation-bound succession: `reserved` → `committing` → `accepted` | `cancelled` |
`failed`, at most one unsettled reservation per source generation). Everything else
(AIM, status, `done`, todos, per-turn columns) stays in `state.db`. Two facts, two
columns: `state.db`'s `closed_at` is ccc's tab state; the shared `ended_at` is the
session's lifecycle end (once per process incarnation).

**Process incarnation key** (tp#2372 FB12): a hook names its Claude process by its parent
pid (`ppid:<pid>` in `state.db`'s `shared_incarnations` and `shared_clear_marks`), not by
the Claude session registry's `pid`. Probed 2026-11-21 on Claude Code 2.1.330: Claude runs a
hook as `/bin/sh -c '<command>'` and the shell execs a simple command in place, so the
hook's parent is the registry pid on every launch route: an interactive tab, `claude -p`,
an Agent subagent (its SubagentStart/Stop fire from the same process) and a
`claude-wrapper.sh` launch (the wrapper `exec`s `claude`). Only a compound hook command
(`a && ccc hook …`) keeps `sh` in between; `ccc install` writes each hook as a simple
`<ccc> hook <event>`, so keep it that way. The registry `.json` of an interactive session
was not yet written during its first hooks, another reason not to read it here.

Every shared write is one `BEGIN IMMEDIATE` transaction that first checks
`meta.ccc_shared_schema = 1`, that the store is not under maintenance (`meta.backend`)
and that `meta.holder_authority_epoch` equals the epoch ccc pinned at its first write; any
mismatch writes nothing and logs one line to `command-center/shared-store.log`. Lifecycle
writes wait up to 5 s for the lock, a beat not at all. Each committed write appends one
`ccc_write` row (lock hold in ms) to the JSONL file `TP_TIMING_LOG` names (a separate
file: a timing row adds no database write).

**Two formats of the shared file** (tp#3876), chosen at every read by its `user_version`:
below 1000 the owner's `holdings` table says what a session holds, from 1000 on the view
`core_claim_v1`, and pure reads then open the file `mode=rw` with `query_only` (whether
`mode=ro` works alone depends on SQLite's build). Such a read leaves one line in
`TP_TIMING_LOG` (`"verb": "reading"`, time from open to close).

**From 1000 on only the owner's program writes the file**
([`shared_program.py`](../command_center/shared_program.py)): each write above is one call
of `~/.local/lib/tp-core/bin/tp session …` (`TP_PROGRAM` names another one) with
`TP_DB_PATH` set to `shared_store_path`; ccc's connections to it cannot write. A program
that is missing is an error (one log line, nothing written), never a way back to ccc's own
SQL. Exit 0 is an answer, also `lost` and `quarantined`; 75 is tried once more. No hook
and no status line sends a beat: the owner looks at the processes itself. The pinned epoch,
the incarnations and the `/clear` marks stay in `state.db`:

- an accept is one call: it takes the op from `reserved` to `accepted`. `committing` is
  written only when that call got no answer, for the reconciler to finish;
- a `/clear` is one call (reserve, accept, end the source); its mark goes only after a
  definite answer, and the next UserPromptSubmit hook finishes one that is left;
- a SessionEnd whose process has no noted incarnation is sent only for incarnation 0, so
  the lost note of a resume never ends a session that a later process goes on with;
- `ccc thread-seed` refuses: a session the file lacks comes back with its next start or
  handover.

Below 1000 ccc writes itself, as described above. Each of these writes, the status line's
beat too, asks for the number and the identity of the file again under its own lock: a
process may have slept while the owner put another file in its place, then it writes nothing.

Measured 2026-11-21 12:12-16:50 UTC (tp#2372 FB11, `ccc_write` and `slow_tx` rows of
`TP_TIMING_LOG`): beats ran 368 an hour on average, 414 at peak (1 800 from the statusline
fast path, 41 from the hooks, which the statusline mostly pre-empts within the 60 s
throttle), well under the 600-an-hour estimate; ccc's lock holds stayed small (statusline
beat p95 0.63 ms, max 18 ms; hook beat max 0.7 ms; lifecycle writes max 2.1 ms; the
one-off `thread-seed` 336 ms). The file owner's own slow transactions held the lock p50
1.6 s, p95 4.6 s, max 6.6 s: a 2 s lifecycle wait would lose about 0.17 % of lifecycle
writes, 5 s (the owner's own `busy_timeout`) about 0.01 %, so lifecycle writes wait 5 s;
a beat still waits 0 s (skipped at most ~0.65 % of the time, retried a minute later).

**Session ids the installed Claude Code mints** (checked 2026-11-21 on 2.1.330 and in
transcripts of 2.1.292-2.1.322):

| action | session id | SessionStart `source` |
| :-- | :-- | :-- |
| `/clear` | NEW id (a new transcript; the old one ends with SessionEnd `reason = clear`) | `clear` |
| `/compact` (auto or manual) | SAME id (one transcript across the compact boundary) | `compact` |
| `claude --resume ID --fork-session` | NEW id (transcript lines carry `forkedFrom.sessionId`) | `resume` (an id ccc never saw) |
| `/branch` (in-session fork) | NEW id | `fork` |

The hooks therefore write, per SessionStart `source`: `startup` → generation 0 of its own
thread, unless a relay reservation targets it (`new-job -F`, an inbound `continue-session`
transfer); `resume` of a known id → a new `incarnation`, `ended_at` cleared (a delayed
SessionEnd of the older process is ignored); `resume` of an unknown id and `fork` → a new
thread (`forked_from` = the origin's thread when ccc can name it) holding nothing; `clear`
→ the new id joins as the next generation of the outgoing session that the same process's
SessionEnd(`clear`) marked, and the outgoing one ends `handed_off`; `compact` → nothing.
SessionEnd otherwise writes `ended_at` with `end_reason` `done` or `closed`. Stop,
UserPromptSubmit and PostToolUse (their current matchers) write `last_beat` at most once
per 60 s per session, skipped when the lock is busy: it is "last hook activity", never
liveness.

Relays: `new-job -F` writes the shared reservation (`park_start`, or `staff_accept` with
`-G accept`) with the same op id as `thread_joins`; a `start` join publishes the successor
at its first SessionStart (the generation compare-and-set; a gen-0 root the successor
already wrote is re-parented only when it is the sole member of its thread and holds no
open claim, drive or plan row, else the op fails `quarantined`); `thread-accept`
publishes before `state.db`'s accepted CAS and refuses (exit 1, the source stays
current) when the publication is not `accepted`; `thread-handback` cancels the shared
reservation by its op token first, and an op the shared store already accepted is
settled `accepted` in `state.db` too (never undone). A second successor of the same
source loses the reservation and is told the winner (target and op id).

#### Back up and restore the shared thread rows (runbook, tp#2372 FB10)

The thread rows live in the shared file, so the file owner's snapshot and restore carry
them; `state.db` is not rolled back with them. After a restore the **restored shared
snapshot is authoritative at its recovery point** (the newest ccc fact it holds: a thread
creation, a session start, end or beat, a succession step). Every private `state.db`
operation newer than that point is **reported, never applied**.

1. **Back up.** Take the owner's snapshot of the shared file, or an online SQLite backup
   (`sqlite3 <shared file> ".backup <backup file>"`); a plain file copy of a live WAL
   database is not a backup. ccc needs nothing of its own backed up for the thread rows.
2. **Restore.** The owner fences writers (maintenance flag on, old connections closed),
   puts the snapshot back and mints a new `meta.holder_authority_epoch`. From that moment
   every ccc write sees a **stale epoch** (the store's epoch differs from the one ccc
   pinned) and writes nothing: hooks, `thread-accept`, `thread-handback`,
   `continue-session` and beats log one `refused, nothing written` line to
   `command-center/shared-store.log` and go on. A delayed callback (a re-delivered
   accept, a late hand-back, the draining source's SessionEnd) therefore cannot change the
   restored rows.
3. **Report.** `ccc thread-reconcile -r` (`-J` for JSON) writes nothing anywhere and shows:
   the epoch (`store 2  pinned 1  (stale)`), the recovery point, and every **quarantined**
   private operation newer than it whose outcome the restored store does not show, with
   its kind (`continue-accept`, `continue-abort`, `relay-accept`, `relay-handback`,
   `relay-reserve`, `session-start`), op id, session, `state.db` state and shared state.
   Example: a staff relay accepted after the backup (its source still draining) shows as
   `relay-accept`, `state.db accepted`, `shared reserved`; a hand-back after the backup as
   `relay-handback`, `state.db cancelled`, `shared reserved`. A headless admission leaves
   no private record and is not listed.
4. **Acknowledge.** `ccc thread-reconcile` (no `-r`) re-pins the new epoch and, in the
   same transaction, settles each still pending shared reservation of a quarantined
   operation `failed`, so no later recovery can publish it. It publishes nothing: the
   restored sources stay current. It exits 1 and writes nothing when the store is under
   maintenance, of an unknown component version, or moved to yet another epoch since the
   report. Then it finishes or cancels interrupted successions by op id and fails orphan
   reservations, as on any run.
5. **Decide each quarantined operation.** The overseer re-runs it as a fresh operation (a
   new relay or `continue-session`, a new op id) or drops it; nothing is replayed
   automatically.
6. **Check.** `ccc thread-reconcile -r` again: `(ok)`, nothing quarantined; the next
   SessionStart writes its row (writes flow at the new epoch).
7. **Missing facts only.** `ccc thread-seed -n` shows what a seed would write (threads and
   sessions `state.db` knows that the restored file lacks) and every conflict;
   `ccc thread-seed` then inserts only those proven-missing facts. It never decides a winner after a restore: a conflict is the overseer's
   call (step 5).

The drill is pinned by `tests/test_shared_store.py::test_restore_drill_reports_newer_private_ops_and_applies_none`.

### Hand a session to a new one — `ccc continue-session` (handoff)

Moving a conversation to the other Claude account with `switch-account` keeps it intact,
but Anthropic caches per organization: the first turn on the new seat re-sends the whole
conversation as a cache WRITE (1.25x input for the 5-min TTL). The handoff instead has the
CURRENT session write a self-contained handoff (full context; its extra turn is mostly a
0.1x cache read) and starts a NEW session — fresh `--session-id`, never `--resume` — on the
named account, whose first turn writes only its own system prompt, instructions and the
handoff (≤ 24 KB). Commands (the account named LAST is the target; typed from the "wrong"
source a command still hands off to its target and says the account changes or not):

| Command                           | What it does                                                |
| :-------------------------------- | :---------------------------------------------------------- |
| `/cwork-to-cpriv`                 | handoff to a new session on `private`                       |
| `/cpriv-to-cwork`                 | handoff to a new session on `work`                          |
| `/cwork-continue-in-new-session`  | handoff to a fresh session on `work` (shed a big context)   |
| `/cpriv-continue-in-new-session`  | handoff to a fresh session on `private`                     |
| `/cwork-to-cpriv-cache-write-hit` | the same-session switch (`switch-account private -N -K`)    |
| `/cpriv-to-cwork-cache-write-hit` | the same-session switch (`switch-account work -N -K`)       |

**The procedure** (the four handoff `.md` commands, run by the model): `ccc
continue-session collect -S -m` FIRST — it records what is running right now (agents with
their spec and transcript, shells with command, cwd, consumer and restart class) in
`capture.json` and prints the facts preview; `ccc continue-session state -j` (inventory:
AIM, unchecked sub-goals, account, observed model, `no_codex`, every in-flight item
classified `subagent` / `shell` / `keepwarm` / `unknown` by `command_center/inflight.py`, the
same detector that vetoes `switch-account`); every running subagent is asked by
`SendMessage` to stop after its current atomic operation and return a continuation capsule;
restartable background shells are stopped; keep-warm timers are stopped and never handed
over; `ccc continue-session drain -t 540` blocks until the detector is clear — exit 1 aborts
and the source stays authoritative (nothing is `TaskStop`ped for the transfer); the model
writes ONLY the three model sections of `ccc continue-session template` (`Current state`,
`Decisions and constraints`, `First steps`; ≤ 2,500 characters, only what the preview lacks) and runs
ONE `ccc continue-session start -A <label> -f <file>` (the `# new-session-ok` marker,
`new-session-guard.py` treats only `start` as a launch).

**One-call start: `-D/--drain SECONDS` and the accept-wait clamp.** `start -D N` (0 ≤ N ≤ 60,
default: no wait) folds the drain into `start`: before any facts are collected it runs the
same detector as `drain` (keep-warm timers and the session's OWN `tp wake-wait -S <its full
id>` doorbell never count; nothing is signalled) for at most N seconds; work still in flight then prints the inventory and exits 1 with no transfer row,
no handoff file and no launch — the source stays authoritative.

**A handoff a hook asked for: `-b/--planned-break`** (tp#3656, `planned_break.py`). A Stop
hook may tell a main session to hand off at a planned break. Nobody asked for that handoff, so
`start -b` refuses (exit 1, one line, nothing opened, no active transfer left) unless all of
this is proven:

- the mode `break_handoff.mode` in the relay policy file is `enforce`
  (`~/.claude/hooks/cc_relay_modes.json`, or `CC_RELAY_MODES_FILE`). A missing file or key and
  an unknown value are `off`, and the file's `off` beats the environment. `CC_RELAY_BREAK=0`
  and `CC_NO_CONTEXT_RELAY=1` switch it off; `CC_RELAY_BREAK=enforce` lifts a `shadow` file
  for the start only. The optional key `break_handoff.sessions`, a list of full session ids,
  limits `enforce` to those sessions: any other one is treated as `shadow` and the refusal says
  `the break handoff is not on for this session`. Without the key every session is on; an empty
  list, or a value that is no list of strings, is on for nobody, and no environment value lifts
  it. Start, accept and close all ask for the OLD session, so a successor needs no entry;
- the transcript holds the Stop block that asked (its text names `continue-session start` with
  `-b` or `--planned-break`), and after it no typed prompt, no queued message, no started agent
  or background task;
- no required facts provider failed and none warned about held items, plans or the to-do list;
- nothing is in flight, and the process table is readable;
- the input box is `empty` (as `ccc draft-check` reads it).

It asks when it begins and again directly before the launcher. The successor's `accept` asks
the mode, the transcript and the box a third time, before the first ownership hook; a refusal
fails the transfer, the source keeps its work and the daemon sweep closes the successor's tab.
A message reaches the transcript only after its prompt hooks ran, so the source's own
`UserPromptSubmit` hook refuses too: a prompt that is no task notification fails the transfer
until the first ownership hook begins. From then on ownership may have moved: a later prompt
no longer stops that accept, it is passed on.

**Messages typed into the old tab while the successor accepts** (every handoff, not only `-b`).
From the start of the ownership hooks until the source is retired, the source's prompt hook
records each prompt for the successor, and `accept` prints them at its end: when it was sent,
who sent it (typed into the tab, sent by ccc, sent by another session) and the quoted text. The
automatic accept puts them after its note; above 8000 characters it names
`ccc continue-session accept <transfer>` instead, and every repeated `accept` prints them again
(`-j`: `late_messages`, a list of `at`, `from`, `text`). The old session gets the prompt too,
because the accept can still fail. A prompt that comes later is blocked with a pointer to the
successor. The text goes through the handoff's credential scrub (8 s at most) into
`handoffs/<transfer>.late-<id>.md` (0600); when it is withheld the successor is told that a
message came in. Task notifications are not passed on. A prompt counts as sent by ccc when it
matches an input-ledger row written in the two minutes before it.
The closer asks the mode and the box a last time directly before its signal; while they refuse,
the old tab stays open and the sweep tries again. Accept and closer read the policy file whose
path the transfer stores, so that file itself must say `enforce`.

When the mode (or the session list) refuses to close a source that still runs three times in a
row, about 20 to 30 minutes, the close ends: one desktop notice, one `events.log` line, nothing
is signalled and the sweep does not come back. A draft in the input box starts the count again
and never ends the close. `ccc continue-session status -o/--open-sources [-j]` lists every
finalized planned-break handoff whose old session still runs, with its tty, its successor and
`close pending` or `close by hand`. It reads the transfers and the live registry, so it also
shows a close that was given up. It changes nothing and exits 0 on an empty list.

**The last reply** (`last_reply.py`, only `start -b`): the person was away and has not read the
reply that ended the turn before the Stop block. ccc takes it from the transcript (the last text
before each Stop block of that turn; nothing written after the stored one) into the fact record
`last_reply`. The handoff shows up to 4000 characters of it under `"Open items and questions"`;
a longer one ends with a line that names `ccc continue-session facts <source> -k last_reply`,
which prints all of it. The successor's first message begins with `Last reply of the old
session:` and that text. A turn without text gives one line that says so and stops nothing.

One Stop block starts one successor. It is replaced once at most, and only when its draft was
withdrawn unlaunched or its recorded process is gone from `ps`. A planned-break transfer and
any other one never adopt or replace each other: the second `start` refuses. `-b` does not
combine with `-L`, `-C`, `-T` or `-X`.

`CCC_BREAK_PAUSE` is for tests only: it makes a planned-break handoff wait between two checks,
so that a test can type into the input box or flip the mode. Value: `<point>[:<seconds>]`,
several separated by commas; default 30 s, at most 60 s. It is read from the environment of
`start -b`; unset, unknown points and junk mean no pause, and no other handoff ever reads it.
Each pause happens once and writes two `break-pause` lines to `events.log`. The points:
`launch` (before the last check of `start -b`), `accept` (after that check, before the
successor's tab opens; the successor's accept is the next check) and `close` (before the
closer's check; `start -b` leaves the seconds in `<transfer>.break-pause` beside the handoff
file, because the closer may run without that environment).

**The own `tp wake-wait` doorbell is disposable** (tp#2557). Every `continue-session` inventory
(`state`, `drain`, the `start` preflight and `-D` drain, `collect`/handoff facts, `lean-check`)
lists the session's own backgrounded `tp wake-wait -S <its own session id>` as `keepwarm` and
does not let it veto, like a keep-warm timer. Why it is safe: tp supersedes the waiter at
handoff (the doorbell exits without claiming once the session is superseded) and re-pends any
wake the source claimed after the transfer's prepare time, and the successor arms its own
waiter. Nothing is signalled, and the waiter appears in neither the shell facts nor the
keep-warm facts (no `restart:` line). Limits: only the literal full own id in a closed grammar
(`[path/]tp[.py] wake-wait`, or `tp wake wait` in the new spelling, with `-S/--session`,
`-t/--timeout/--seconds` digits, `-j/--json`, a trailing `2>&1`) counts; a `$CLAUDE_CODE_SESSION_ID` form, a short id, another session's id, a pipe, a
chain or any other word still vetoes. `switch-account` and `close -A` keep their predicates. Because the whole `start`
call (drain, the providers run one after another, the accept wait, launch and finalize) has
to fit one Bash tool call, `start` lowers `-w` to `min(-w, 540 − D − Σ handoff_facts
timeout_s − 30)`, never below 120 s (an explicitly smaller `-w` is kept), and prints the
effective value on stderr (`accept wait: 420s (effective -w)`). The caller passes the Bash
tool `timeout: 600000` (the default 120 s would cut the call off); a run that still runs out
of accept wait exits 3 and the identical command re-run keeps waiting.

**Dead successor: one automatic relaunch (tp#2172).** While it waits, `start` also checks
that the successor is alive (Claude's registry, never a `ps` of some pid) and writes its own
pid and a heartbeat (`transfers.start_pid`, `start_heartbeat_at`) on every 2 s poll. The
successor is dead when it is still a draft 120 s after its launch (`never-started`); when
its draft cleared (`transfers.target_launched_at`, stamped by the claim) but no live registry
entry appeared within `CCC_RELAY_START_GRACE_S` (default 90; `0` = at once;
`never-registered`); when a registry entry seen alive in this wait is missing on two polls in
a row (`process-gone`, no grace: a closed tab); or when it is registered but its transcript
has not grown and it has not accepted for `CCC_RELAY_NO_ACCEPT_S` (default 240; `no-accept`,
e.g. a model turn that never ran accept). When the successor never got a first turn at all
(`prompt_count` 0, no matched `start_job` ledger row, no human prompt in its transcript) the
verdict is `no-first-turn` instead: a trust dialog, a stalled start hook, or a launch route
that did not submit the prompt (the successor's tab shows which). An invalid knob value falls back to its default with a stderr
note. A dead successor aborts its transfer (`aborted: successor dead: <why>`) and `start`
creates ONE fresh transfer with the same snapshot and text, launches it and waits for the rest
of the same `-w` budget, printing `relaunched: successor <new> (first <old> died: <why>)` (a
still-open first tab is then identifiable). A second death exits 1 with `successor died twice:
<why1>; <why2>; nothing moved`: two `failed` rows, no active transfer, the source untouched.
A `no-first-turn` death is never relaunched (every case seen was deterministic: a second
launch through the same route would spend the rest of `-w` and leave a second dead tab):
`start` aborts the transfer and exits 1 with `successor <id> never received its first prompt
(no-first-turn: …); nothing moved and THIS session stays authoritative`, and the daemon
sweep aborts such a transfer the same way (`sweep: successor dead: no-first-turn`). The abort
stamps the transfer (`accept_refused_at`, "accept refused or orphaned") so the orphan closer
closes the idle successor tab (with no transcript, as such a stub has none, it proves idle by
the same process, registry `idle` and the successor's still-pending launch row in the input
ledger); fix the cause and run `start` again.

**Relay burst guard (tp#3484).** A facts-only successor once re-ran its source's relay
instruction six times, each successor relaying again within minutes. `start` therefore
refuses, before any relay write, when the source's INBOUND lineage already holds
`relay_burst_max` relays (default 3) within `relay_burst_window_min` minutes (default 30).
A relay is an inbound `prepared` / `opened` / `accepted` / `finalized` transfer, or a
`failed` one whose successor claimed its draft; it is timed by the claim
(`target_launched_at`), else by `accepted_at`, else by `created_at`. The refusal is `error:
relay burst: session <id8> is the Nth relay of its lineage within W min (…) — no transfer
started …`, exit 1, no transfer row, and one `relay burst refused: N relays in W min (…)`
line in `events.log` (under `-C` the `capped handoff failed: relay burst: …` line, with a
notification; `-n` prints the refusal and logs nothing). Only the integer `0` turns the
guard off; any other malformed or out-of-range value keeps the default. The operator
override is `start -X -s SID -B/--allow-burst` from another shell (`-B` without `-X` exits
2): it prints `note: relay burst override (-B): …` and logs that line. Admission is decided
when a transfer is stored: a retry that drives the stored active transfer, `start`'s own
automatic relaunch and `continue-session launch` of a deferred transfer never re-check;
superseding a differing active transfer whose successor is dead does, before the abort. A
reboot-park entry refused for a burst is final (`refused`): never retried or salvaged.

**Pick the account: `-P/--pick` (tp#2877).** `start -A <base> -P` makes `-A` the BASE
account instead of the target. After the drain (`-D`) `start` refreshes every Claude
account's usage once and runs the relay pick of `ccc quota -n <base>`
(`quota.pick_account`): the successor stays on the base unless the base is proven full (an
observed block, or a figure at or over `relay_switch_weekly_pct`, default 98, on a
`relay_switch_windows` window, default `seven_day`, that has not ended) AND another account is
proven to have room; a stale reading below the threshold, a missing or unreadable
one, or both accounts full, stays on the base. It prints
`account: <base> → <picked> (<reason>)` and stores the pick (base, account, decision,
reason, time) in the transfer's `account_pick` column; a re-run of the same `start` while
that transfer is `prepared` / `opened` reuses the stored pick (the line then ends in
`[stored pick reused]`) and never re-decides. An unknown base exits 1 before anything is
collected; a pick that cannot be made (invalid `relay_switch_*` config) stays on the base
with the why in the reason. Without `-P`, `-A` is the target, as always. The capped
intercept passes `-P` for the two same-seat commands (`/cwork-continue-in-new-session`,
`/cpriv-continue-in-new-session`); the cross-seat `/cwork-to-cpriv` and `/cpriv-to-cwork`
name their target and stay hard.

**A differing re-run never refuses (tp#2172).** A `start` that meets an active `prepared` /
`opened` transfer of the same source with a different snapshot (handoff text, account `-A`,
overseer `-O`, executor `-E`, AIM, …) judges that transfer's successor by the same rules. A
dead or never-started successor: the old transfer is aborted (`aborted: superseded`) and a
new one is created and launched. A live or starting successor: `start` drives the EXISTING
transfer with its STORED text and never rewrites its handoff file (the successor already read
it); stderr names what this call could not apply (`note: transfer <id>'s successor <sid> is
starting (opened); it keeps the handoff it was given; ignored from this call: handoff text,
account -A work (the successor stays on account private)`). Two concurrent starts: the loser
re-reads once and follows the same rules (an identical snapshot drives the winner's transfer).

**Code facts and the model part.** The handoff is split: six sections are filled by code
(`Goal and done-condition`, `tp ownership`, `Repositories, files, worktrees`, `Subagent
continuations`, `Background restarts`, `Open items and questions`; ccc fills them from its
own records plus whatever the `handoff_facts` providers return), three by the model. `start`
collects the facts ONCE per transfer (phase `finalize`: the recorded transcripts refreshed,
final agent results attached, the providers re-run), freezes them into a snapshot
`<app_home>/handoffs/facts/<source_sid>/<snap12>.json` (id = sha256 of its canonical JSON,
stored in the transfer's `facts_snapshot` column) and composes: code facts first in every
section, budgeted against 24 KB minus a 2 KB scrub margin, truncated lowest priority first
in cut tiers 1-8 (filed-not-held items, older commits, box texts, result capsules, worktree
details, waits/schedules, owned files, legacy model notes), each cut ending with `… N more —
full: ccc continue-session facts <transfer> -k <key>`. Below tier 9 the held items share ONE
line, `- held: tp#N [state] plan …/<plan file> d/t next <box>; tp#M [state]` (plan, counts
and next box only when present), followed by one indented `tp#N <what>:` line each for a
blocked reason, start condition, pickup, non-default hold, decisions (count + newest, clipped)
and assumptions, and ONE pointer line `… per-item fields: ccc continue-session facts
<transfer> -k <key> (tp_item:N, …)` (title, repo, follow-ups live there; tp#1681 L3c2).
Tier 9 renders each held item as ONE
line (`tp#N [state] <title ≤ 80 B> (repo, prio); plan <path> d/t; blocked: <kind> — <reason
≤ 100 B>; <n> assumptions`; hold, start condition, pickup and follow-ups dropped; a released
item stays, tagged `record only`). Tier 10 collapses the remaining lists (worktrees, plans,
commits, owned files, keep-warm entries and timers, relay latches, headless runs, to-do
lists, debate pauses, cron jobs, awaits, sub-goals) into one `… N <noun> — full: ccc
continue-session facts <transfer>` line each (no `-k`: a list is not one key). Tier 11 is the
floor: held items become comma-joined `tp#N [state]` (`tp#N [state, record]` when
released), each question, `You` line and warning is cut to 240 B ending in `… -k <key>`,
each restart line to 300 B, and each agent keeps id, status and spec path (its relaunch call
and result become one `-k <key>` pointer). A hard guard then cuts the remaining unprotected
lines, last section first and the never-cut sections last, until the facts leave 2 KB for
the model part. Never cut: the AIM, held tracker ids with their state, open questions and
`You` lines, background restarts, agent spec paths, warning lines.
Subagent specs are copied verbatim from the agent transcript into
`handoffs/facts/<sid>/agents/<id>.spec.md`, their last result into `<id>.result.md` (≤ 3 KB
inline). Pending shells are classified, never inferred: `declared-restartable` (a
`cc-bg-keep` consumer declaration or the allowlist) gets a `restart:` line, everything else
goes under `Decide before restarting` as evidence. Every inserted free text is
heading-escaped (a leading `#` gets a backslash), so a copied `## First steps` cannot shadow
the real section. A legacy full document still works: its bodies under code-filled names go
into `### Model notes` after that section's facts, sharing the 10 KB model budget. Without a
capture, the agent sections come from the results that arrived since the relay latch, plus a
warning line.

**`--facts-only`** (`-F`, no `-f`, no `--capped`) is the zero-model, emergency path: code
also writes the three model sections (Current state = the last to-do list and the last
three main-chain assistant texts, ≤ 4 KB, under the banner `EMERGENCY RELAY — no
model-written part`; Decisions = the recorded tracker decisions plus a pointer to the
predecessor transcript; First steps = the fixed accept / claims / restart list). `-I/
--await-idle` first waits up to 120 s (2 s polls) until the session reads idle AND its
transcript is unchanged for 10 s; no provable idle → exit 1, no transfer. The in-flight
preflight still applies. One stderr line says what it waits for and how long; the refusal
(`… is not provably idle — no transfer started: after 120s <why>`) names what the last poll
found: the registry status as written, an open turn, a missing or unparsable transcript, one
still being written, too short an idle time, or a session that is no longer live. It then lists
up to five agents and shells that still run.

**From another shell: `-X/--outside`** (tp#1722). `start` normally refuses unless it runs
inside the source session (its own Bash tool). `ccc continue-session start -X -s <sid> -A
<label> -f <handoff>` opens the transfer from any other shell (a relay helper resuming a
parked session): `-X` requires `-s` (without it: exit 2; the source id is never taken from
the environment), the source must be a live session in Claude's registry (pid 0 → exit 1 at
once, no idle wait), and `-X` implies `--await-idle`: the provable idle replaces the
inside-the-session check. Account, cwd, pid and transcript resolve from the registry/store
as for any outside caller; no process ancestry is ignored by the in-flight detector. Every
other preflight check still applies, with one exception (tp#3937, `ended_agents.py`): a
background shell that a subagent of the session left behind does not block once that subagent
has provably ended. Its command must be found in exactly one Bash call of the whole session, in
that agent's transcript, and the session's last word about the agent must be a `completed`,
`failed` or `killed` task notification with no message, resume or agent record after it; any
doubt, an unreadable file or a `claude` process below the shell blocks as before. The shell is
not signalled: a stderr note and a warning in the handoff name it. An automatic trigger (a relay hook that starts it after N ignored
relay requests) lives outside ccc.

**In this terminal: `-T/--this-terminal`.** A person running `start` (usually `-X`) from an
interactive shell can get the successor right there instead of a new tab or tmux window: the
opener starts `ccc start-job --no-grant <id>` as a CHILD that inherits the terminal (stdin,
stdout, stderr, process group; `start-job` pins the account and execs `claude` as always), and
`start` goes on driving the transfer with fd 0 on `/dev/null` and fds 1/2 on a private log
(SIGINT/SIGQUIT ignored), so nothing it prints lands on the session's screen. It returns once
the session exits, prints the log, and exits with the transfer's code. The transfer's
`launcher` is `this_terminal`; a dead successor is never relaunched (one terminal holds one
successor: `SuccessorDied`). The accept wait has no `-w` deadline while that child runs: it ends
on the accept (exit 0) or a death, the child's exit before any accept included
(`exited-in-this-terminal`, exit 1), never with the `waiting` exit 3. After the child exits the
terminal's modes saved before the spawn are put back (a killed or crashed `claude` leaves it
raw). Refused with exit 2 before anything is written when stdin or
stdout is no terminal, and together with `-L`/`-C`. The default stays the launcher ladder:
only an explicit `-T` changes it.

**Validation** (every path): the model part is ≤ 10 KB and carries no `##` heading but the
three model section names (`validate_model_part`); the composed document is strict UTF-8,
≤ 24 KB, no control characters but newline and tab, every template section present and
non-empty, credential shapes scrubbed through the fail-closed `mirror_scrub_cmd` gate
(`scrub.py`; no scrubber = rejected), sha256 recorded. Compose takes the smallest cut tier
whose facts leave room for the model part within 22 KB (24 KB minus a 2 KB scrub margin).
A code-generated part (`--facts-only`, `--capped`) never fails for its size: its bodies are
cut to what the facts leave, keeping the banner and the predecessor-transcript line, with a
`… cut — full original: <path>` pointer to `handoffs/facts/<sid>/<snapshot>.model.md`. A
model-written part (`-f`) whose section bodies (comments not counted) are over 2,500
characters is cut, never refused (tp#2172): each section keeps a share proportional to its
length, cut at a line boundary and ended by a `… (continued in the full model part named in
the preamble)` line (a section of at most 200 characters stays whole), and the whole file,
scrubbed the same way, is kept in `handoffs/<transfer>.model-full.md` (0600); stderr says
`note: model part N chars, cut to 2500; full text in <path>` and the successor's preamble
names the file. The transfer digest is taken from the UNCUT part, so the identical re-run of
a stored `prepared`/`opened` transfer still reuses it. ccc carries the facts, the model
writes decisions, next actions and pointers. When the facts still overflow beside the model
part after every cut tier, the fewest lowest-priority fact records (never-cut kinds last)
move to `handoffs/<transfer>.facts-rest.md` (0600, named by one line of the document and by
the preamble) instead of a refusal. Only a text that overflows with every record moved is
still refused (`… it may have at most A bytes`, A ≤ 10 KB). Facts that overflow alone after every cut
get their own message (`… this is a ccc defect, not the model part — file it`, plus `relay
with --facts-only` for a written part). When the scrubber lengthens the text past 24 KB,
compose fits once more with the budget less the measured growth and 256 B (at most two
validate passes). `tools/replay_handoff_snapshots.py` replays stored snapshots through the
facts-only path (read-only; absent snapshots are skipped). Every persisted facts file is
scrubbed the same way, and a scrub failure on any of them refuses `start`. A rejected handoff changes nothing.

**The transfer** (`transfers` table, `transfer_store.py`; one active transfer per source;
every transition a compare-and-set):

| State       | Entered by                                         | Source session                                   |
| :---------- | :------------------------------------------------- | :----------------------------------------------- |
| `prepared`  | `start`: validated, snapshot written               | untouched                                        |
| `opened`    | `start`: a launcher accepted `start-job`           | untouched                                        |
| `accepted`  | first handoff prompt submitted, or manual `accept`; every hook succeeded | untouched until finalized (same `accept` call)   |
| `finalized` | `accept` (primary), `start` or the daemon sweep    | status `handed_off`, closer spawned              |
| `failed`    | a typed refusal / launcher failure                 | untouched                                        |

The snapshot (source / target session and account, cwd, source AIM and revision, models,
`no_codex`, prompt sha256, the stored handoff `<app_home>/handoffs/<transfer>.md`) is
immutable: re-running `start` with an identical snapshot reuses the transfer (relaunching
the successor only while it is still an unstarted draft; a `start` that timed out — exit 3
— is simply re-run and finalizes once accepted, unless `accept` already did), a different one is refused naming the
differing fields. The prompt sha256 binds sha256(model part) and the facts snapshot id, not
the composed text, and a re-run on an active `prepared`/`opened` transfer reuses its STORED
snapshot and composed handoff without recollecting — so `start` → exit 3 → a ledger change
→ the same `start` still reuses the transfer. The successor is a draft job (`create_draft`: the source's latest user AIM — see below —, cwd,
`no_codex`, the observed model unless `-O`/`-E` say otherwise — a retired one such as `opus-5`
is replaced through `models.RETIRED_LLM_REPLACEMENTS`, tp#2032; a raw observed id is mapped
to its ccc choice, tp#2330, and one ccc has no row for passes through unchanged, so the
successor runs on the same model whatever its name or version, tp#2335 — except an Opus of
generation 5 or newer, which moves to the floating `opus` (the newest Opus); only an empty or
non-token observation such as `<synthetic>` falls back to `opus`, the latter with a stderr
notice; an explicit `-O`/`-E` takes a choice or a raw id —, the unchecked sub-goals)
launched through `start-job` in a new tab; its prompt is a short preamble (take over from
session X, transfer T, FIRST run `ccc continue-session accept T`, then relaunch the agents
from their capsules, restart only the `restart:` shells, judge the `Decide before
restarting` ones, and fetch a cut fact only by key, `ccc continue-session facts <source> -k
<key>`, never the whole snapshot; no re-claim instruction) plus the handoff
text. `accept` refuses unless it runs in the recorded target session under the recorded
account, runs the accept-prepare transaction, then the `handoff_hooks`, and only then CASes
`opened → accepted`; a failing hook leaves `opened` and prints why. Each hook run is
bounded by `accept_hook_timeout_sec` (config, default 180, clamped 10..480; tp#1805). A
hook that exits non-zero (e.g. `tp handoff` refusing while the source is between two
`start` runs, after an exit 3) or times out (a loaded machine) is retried within ONE
monotonic window of `accept_hook_retry_sec` (config, default 420, `0` = one attempt,
clamped 0..480): accept's deadline is `max(window, timeout)` from its first hook, so it
stays under the 600 s Bash cap the successor's preamble asks for (`timeout 600000`). The
wait doubles (10, 20, 40 s), at most 4 attempts; a new attempt starts only if elapsed +
the wait + a 20 s minimum budget still fits the window, each of its hook runs is bounded
by `min(accept_hook_timeout_sec, what remains)`, and each attempt re-reads the transfer
(`failed` stops, `accepted` is done), re-runs accept-prepare (an await group mid-delivery
stops it, nothing rebound) and then the WHOLE hook list from the first entry. Each wait
prints `waiting: handoff hook failed (…); retrying in Ns (attempt K of at most 4)` and
records `hook (retrying K): …` as the transfer's failure; success clears it. A missing
executable or a malformed answer is never retried. The final error names the attempt
count and elapsed seconds and says the transfer is still `opened`; the successor's
preamble says accept already retries by itself and lets it run accept once more on
exactly that error, stopping on any other.

**The successor accepts by itself on its first handoff prompt** (tp#1681 L18, tp#2326, config
`handoff_auto_accept`, default `true`; `false` restores the manual-only flow). SessionStart
moves nothing for a handoff. The `UserPromptSubmit` hook (never inside ccc's own `claude -p`)
acts only on a prompt that carries the handoff head (`[handoff] You take over the work of
session` within its first 4096 characters, so a prepended orchestration line does not hide
it) and names `transfer <id>`; any other prompt accepts nothing, so a successor that never
read the handoff cannot accept it. It then looks up the `prepared`/`opened` transfers whose
target is this session. None: silent. Exactly one whose id the prompt names: it runs the
same `accept` (same session and account checks, same accept-prepare, same
`handoff_hooks`) once, with no retry window and the hooks bounded by
`min(accept_hook_timeout_sec, 45)` seconds in all (Claude Code's default hook timeout is
60 s), before the AIM context is built so the reconciled AIM shows. Its output is captured;
the context gets one note of at most 200 bytes (then the messages typed into the old tab
meanwhile, if any), first: `handoff T accepted (auto)` (plus the
hooks' next steps when they fit), or `handoff T NOT accepted (auto): <reason>; run: ccc
continue-session accept T` with the transfer left as it was. A prompt naming no inbound
transfer, several inbound transfers or an unreadable row accept none and name `ccc
continue-session status -s <session>`. A resume after the accept finds no `prepared`/`opened`
row and stays silent. The preamble tells the successor to skip its `accept` when a ccc hook
note on its prompt reads `handoff T accepted`; `accept` by hand keeps working and stays
idempotent. A successor that never gets its first prompt moves nothing (no ownership, AIM,
await groups or source state change) and is judged `no-first-turn` (see the dead-successor
paragraph above).

Right before the first hook, `accept` moves its OWN process out of darwin background
(`setpriority(PRIO_DARWIN_PROCESS, 0, 0)` plus `taskpolicy -B -p <pid>`, bounded by 10 s,
never raising, no-op off macOS), so the hooks inherit normal QoS instead of the Bash
tool's background throttling (tp#1322); `nice` is left as inherited.

**The source's `ccc await` group moves by code.** `start` reserves the source's active
group under the transfer in the same transaction that creates it (delivery defers a
reserved group); a group the source arms AFTER `start` joins the reservation inside its own
arm transaction, and arming is refused on a session that is the source of an `accepted` or `finalized`
transfer or the target of a `prepared`/`opened` one. `accept` first runs accept-prepare,
BEFORE any hook: it sweeps the source's still-unreserved groups in, refuses when the
successor already holds an active group (naming `ccc await cancel`; no merge) and refuses
retryably while a reserved group is mid-delivery. The rebind (successor's session, account
dir, cwd, `no_codex`, launch profile; every fired group under a fresh delivery token) runs
in the `accepted` CAS's transaction after every hook; a `failed` transfer releases the
reservation and a fired group is delivered to the source as usual.

**The AIM carried over.** The successor's AIM is the LATEST AIM the user set in the source
lineage (`Store.latest_user_aim`): the newest `aim_history` row stamped `set_by = user`;
without one (legacy, unstamped history) the source's current AIM with its trailing tp id run
stripped (`aimtext.words`); when that is empty (no AIM, or a run-only AIM) the source's first
AIM; and only when the source has no AIM at all the `transfer.source_aim` recorded at `start`,
then a generic `continue the work handed over by session <old8>`. The carried row keeps the
stamp of the source row holding that text (`Store.stamp_of`), `relay` when that row is
unstamped, `tool` for the generic pointer, so a chain A→B→C still finds the AIM the user set
in B and no successor row is NULL. `accept` copies the source's first AIM in as the
successor's `/aim (1)` (`carry_first_aim`, stamp kept, an unstamped one written `relay`) and
then reconciles once (`_reconcile_successor_aim`, idempotent, same stamps): an AIM the user
changed in the source between `start` and `accept` replaces the draft's. A duplicate `accept`
re-runs only `carry_first_aim` (idempotent: heals a crash between the accepted CAS and the
anchor copy), never the reconcile (it would overwrite an AIM the successor changed since). `transfer.source_aim`
keeps the source's actual AIM at `start` for audit.

**Who wrote each AIM row (`aim_history.set_by`).** Every writer stamps its row (tp#1566,
tp#1991):

| Stamp    | Written by                                                                                                                                             |
| :------- | :----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `user`   | `/aim`, `!aim` / `ccc set-aim` (default), `ccc set-aim -f`, TUI AIM edits, job file sync, job creation                                                 |
| `launch` | the launcher's start AIM (`CLAUDE_SESSION_AIM`, first hook event)                                                                                      |
| `tool`   | `ccc set-aim --by tool` or under `AI_AUTOMATED`, a job an automated caller registered, the generic successor AIM, `strip-aim-runs` on an unstamped row |
| `relay`  | a handoff copy whose source row is unstamped (successor AIM, `/aim (1)` anchor): author unknown                                                        |
| NULL     | a pre-history seed (an AIM that predates the history table) and rows written before every writer stamped                                               |

`ccc restamp-aims` backfills the old NULL rows of relay successors (and ccc's template rows)
by these rules; roots and seeds keep NULL.

`relay` and NULL both mean "author unknown"; ccc's own handover reads only `user` rows as the
user's AIM. The naming rule (`ccc sessions -j` `user_aim`, the hand-set AIM) counts `launch`
like `user` and never takes a `tool` row. A `strip-aim-runs` row keeps the stamp of the row it rewrote, and `Store.stamp_of`
looks through an older `tool` row of that kind to the row before it.

Finalize does NOT touch the source's AIM (it stays exactly as the user set it, history
included); the handoff shows as status `handed_off` + `handed_off_to`
(terminal — `ccc ls` / the TUI show `⇢ <8-char successor>`; `limitswitch`, `resume.py`
and the daemon's auto-resume refuse such a session), records `handed_off_to/from/at` and
hands the source's close to a token-scoped closer. Once the transfer is
`accepted`/`finalized` and the source's process is gone, the next reconcile pass marks the
source done (it sinks to FINISHED; `handed_off_to` and the `⇢` marker stay).
`ccc continue-session status` names the recovery step for every state; for an `accepted`
transfer it is to re-run `ccc continue-session accept` in the successor (never touch the
source). For an `opened` transfer whose
successor has no first turn yet (`status -j` row `first_turn: false`; `null` for a draft or
a non-`opened` transfer) it says to press Enter in the successor's tab when the handoff text
sits there unsent, else `abort` and fix the launch route. A `failed` transfer ending in
`no-first-turn` reads: nothing moved, the source stays authoritative, the idle successor tab
is closed by the daemon; fix the cause and start a new transfer. `ccc continue-session abort <transfer> [-r REASON] [-j]` gives up a `prepared` or
`opened` transfer whose successor is stuck or dead: it moves it to `failed` with
`aborted: REASON` (default `by hand`), hands the reserved `ccc await` groups back to the
source and archives a never-started (draft) successor; a started successor tab stays open
and its `accept` then refuses. A draft successor is withdrawn atomically BEFORE the transfer
fails: when its tab claims the draft first, the abort exits 1 with `successor started: …` and
changes nothing (run `abort` again to give up the now-started successor). The same
withdraw-first rule guards `start`'s `never-started` relaunch, the daemon sweep and a refused
launch profile, so a `failed` transfer never has a started successor. It refuses an
`accepted` transfer (ownership already moved: run `accept` in the successor) and reports a
`finalized` or `failed` one unchanged (exit 0).

**Deferred transfers (tp#3247 B5a).** `ccc continue-session start -L -K KEY …` validates and
scrubs the handoff like any `start`, writes the handoff, its sidecars and the full first
prompt (`<transfer>.prompt.md`, 0600) and stores the transfer as `deferred` WITHOUT a
launch: no successor draft exists yet, so nothing can start it. `-K` is the caller's
preparation key (the reboot park uses `<generation>:<source uuid>`; the part before the
last `:` is the transfer's park generation): a retry with the same key returns the same
transfer id and target UUID, also after a crash between the store commit and the caller's
record. `-X -s <sid>` takes a live idle source as usual; `-L -F` (facts only) also stores a
salvage payload for a source that is busy or gone. A deferred (or `authorized`) transfer
counts in source exclusivity (an ordinary `start` refuses while it exists) and holds the
source's `ccc await` reservation; it is never judged by the launch grace or the daemon's
dead-transfer scan. `abort` cancels it and releases the reservation. A store
compare-and-set (`authorize_transfer`) moves it to `authorized` only with its park
generation and the source's clean-exit receipt (`generation`, `source_session`, `pid`,
`process_start`, `payload_digest` = the transfer's `prompt_sha256`); the launch grace and the
daemon's timeout start at the authorization / launch, never at `created_at`. `ccc
continue-session launch <transfer> [-w S] [-V {iterm,ghostty}] [-I] [-y] [-n] [-j]` (`-V/--visible-tab`: the
target opens in a tab of that backend only, never a tmux window; `-I/--iterm-only` = `-V iterm`; without either, the configured terminal app) refuses anything not `authorized` (a
retry of a launch already under way goes on waiting), revalidates the route (the label
still names the same account directory and only it, enabled and logged in, the launch
profile resolves) and the folder trust, refuses while the source is live and when the fixed
target already has a transcript (a collision, never a resume), then opens the target
through the usual draft claim, input ledger and accept path with the stored prompt; a dead
successor is never relaunched. `start-job` refuses any transfer target whose transcript
already exists, so a transfer launch never takes the `--resume` branch.

**Who may start a stored handoff.** Without `-y`, `launch` first asks the cold gate ("The
cold gate" above) about the old session. Only its yes goes on, and only when that session's transcript is found in its
recorded account. Cold, no network or no answer: nothing changes, the start line is printed
and the exit code is 75. The tab's own `start-job -c/--gate` asks once more right before it
claims the draft; on no it starts nothing, prints the line and exits 75. `-y/--by-hand` asks
nothing and is only for you: it is refused inside a Claude session, under `AI_AUTOMATED` and
without a controlling terminal in the foreground (a guard against automatic callers, not a
proof of a person). The only code that passes it is `ccc prepare-restart -u` typed by you.
The same exit 75 ends a `launch` whose tab nobody claimed within 120 s: the transfer is
`authorized` again, not `failed` (with a `-w` under 120 s `launch` exits 3 and the daemon's
sweep puts it back later). Running the typed line twice starts one session.

**A waiting handoff and its old session.** It waits without a time limit. It ends when you
start it, `abort` it, or the old session is reopened and completes its next turn (its Stop
hook gives the handoff up, and the `ccc await` groups and the tp reservation go back to
it). Opening the old session, a prompt alone or an interrupted turn ends nothing. tp keeps
the old session's items for the new one for at most 24 hours.

**Launch truth and late launches (tp#2449).** Whether the successor started is decided by the
store, not by the launcher: `claim_draft` (its tab's `start-job` took the draft; it now requires
`archived = 0`) versus `withdraw_draft` (the relay archived it first). Exactly one wins, and
the launcher's return value is only a hint. After a launch that reported failure, `start` keeps
checking inside its `-w` accept window for a late launch: a grace of `CCC_RELAY_LATE_LAUNCH_S`
seconds (default 30; `0` = one check only), counted from that window, so a tab that opens
slowly is accepted rather than orphaned. When the launcher reported failure but the successor
claimed its draft anyway (during the grace, or between the last check and the withdraw), the
transfer is `opened` with the launcher `unconfirmed` and the normal accept wait follows. Without
a claim, a still-`prepared` transfer has its draft withdrawn once the grace ends and is failed
(`launch: no terminal tab`); an `opened` re-run whose relaunch reports failure never withdraws.
A `continue-session launch` of an authorized transfer is not failed then: its transfer goes
back to `authorized` (same id, same fixed target, its reservations kept, the draft left
withdrawn), and the next `launch` restores the draft after its `authorized → prepared` CAS, so a late `start-job` of the earlier tab and the new tab's
compete for one claim — one successor at most.
A withdrawn draft that a tab later starts is refused: `start-job` exits 1 with `job <id> was
withdrawn by its launcher (...)`, and `ccc mark-done --undo`, `ccc restore-job` and
`ccc archive -u` will not revive a withdrawn draft. The tab-open bound itself is in
"Tab-launch timeout" above.

**Who finalizes and closes the source.** `ccc continue-session accept` is the primary
finalizer: right after the `opened → accepted` CAS, when the source is idle (or alive), it
marks the transfer `finalized`, writes the source's handed-off state and spawns the closer
`ccc close-now --handoff-transfer <id> -s <src>`. `start` in the source is an idempotent race
participant: whichever of `accept` / `start` finalizes first wins, the other is a no-op. From
then on the source row refuses every new prompt (the `UserPromptSubmit` hook), and `ccc await`
refuses arming on the source of a finalized handoff. The closer claims the source's close
token, binds ONE live process (PID + start time), requires 10 s of stable idle, drains the
Stop chain, revalidates, looks once more for background work (what `start` drains on; an
uncertain answer counts as work), sends SIGTERM and closes the terminal; a refusal hands the
token back. The first refusal of a handover because work still runs is a desktop notification
too; its retries are only logged. A capped transfer is finalized as metadata only: the source
is never closed. The
`ccc daemon` pass runs a handoff repair sweep EVERY pass, independent of reaping: it
finalizes stranded `accepted` transfers and retries pending close tokens of finalized
transfers (one closer spawn per source per 10 min); a kept `handoff:` close debt (signal
sent, pane still open) is retried by closing the pane only. It never closes a tab by age, and
a completed close is never re-armed, so a tab the user reopened stays open. `ccc daemon
--dry-run -v` shows `handoff_finalized=` / `handoff_closers=` / `handoff_reclaimed=`.

**A closer that died mid-close.** A close token claimed by a closer (or by the source's
Stop chain) that was then killed — SIGKILL, a crash, a reboot — would otherwise stay "in
flight" for good. Every claim therefore records who holds the token (`"pid:start"`) and
since when. The daemon sweep puts such a token back to pending only when BOTH hold: it was
claimed at least 20 minutes ago (`STALE_MS`, longer than any legitimate close), and no
process ever registered as its holder or the recorded holder is provably gone (its pid is
not in a readable `ps`, or the pid now belongs to another process). A live holder is never
touched however long it runs, and an unreadable `ps` never counts as dead. A token from
before this rule (no claim time) counts its age from the first pass that sees it. The
reclaim keeps the token's binding, and the sweep spawns the closer on a later pass, paced as
usual. The closer writes its close debt onto the token BEFORE it sends SIGTERM, so if it
dies after the signal, the retry only closes the pane and never signals again. If it dies
between the debt write and the signal, the retry refuses ("still running after SIGTERM — not
re-signalled") and leaves the tab open, which is the safe direction. The 20-minute floor
only decides when an existing in-flight token may be retried. It never closes a tab by age,
and a completed close is never re-armed.

**The source's own Stop chain hands a handoff token back.** A close token on a handed-off
source belongs to the daemon sweep. A Stop on that source never clears it, and when the
source's own close-after-turn path claims it and then refuses (hooks still running, no pid,
a replaced process, a binding to an older process, a close debt, a failed spawn), it puts
the same token back to pending instead of dropping it, close debt included. The sweep's
closer then retries. This applies only while the source's transfer is finalized, not
capped, and still names the successor. A capped handoff, or an ordinary `mark-done --close`
on a session that was never handed off, behaves as before.

**`handoff_hooks`** (config, default `[]`, inert): argv templates run by `accept`, no
shell, `accept_hook_timeout_sec` per run (default 180 s, process group killed), stdout ≤ 64 KB and a JSON object with `"ok":
true` (`"next_steps"` printed); placeholders `{old}`, `{new}`, `{label}`, `{transfer}`.
ccc keeps no tracker dependency; a ticket tracker plugs in here, e.g.
`handoff_hooks = [["/path/to/tp.py", "handoff", "-S", "{old}", "--to", "{new}", "-j"]]`.
argv[0] must be an executable on `PATH` or an absolute path: no shell runs, so a shell
alias (such as a `tp` alias) is not found and `accept` fails with "could not run". Hooks
must be idempotent: a non-zero exit or a timeout re-runs the whole list from the first hook (see
`accept_hook_retry_sec` above), as does a manual re-run of `accept`.

**Decision briefs** (`decision_briefs.py`): every `You [decision]` line of the session's last
to-do list gives one `decision_brief` record under `"Open items and questions"`, with the text
of its brief. ccc looks for it in the session's own messages (newest first, the whole
transcript), then in the handoff the session itself came from, then in what a provider returned
(a `you_line` record's `brief`, or a `question` record's background). A brief that only probably
belongs to the line (same tp item, other words) says so, and one that is not found is named:
`decision brief NOT FOUND for …`. That is no warning, so it does not refuse a planned break.
When a brief has to leave the handoff for size, its question stays on one line with
`brief moved for size` and `ccc continue-session facts <source> -k decision_brief:N`.

**`handoff_facts`** (config, default `[]`, inert; tp#1479): fact PROVIDERS for `ccc
continue-session collect` and the `start` composition. Each entry is a table
`{argv, timeout_s, optional, name, failure_section, failure_hint}` run like a hook (argv
only, own process group, killed on timeout, stdout ≤ 256 KB, stderr never echoed). Placeholders: `{session}`, `{cwd}`,
`{transcript}`, `{config_dir}`, `{phase}` (`capture`/`finalize`) and `{tp_ids}` (the tp ids
of the `tp_item` records earlier providers returned, `1479,1480`; with none known the
argument and its preceding flag are dropped). A provider prints `{version: 1, provider,
facts: [{kind, key, section, priority, fields}], repos, warnings}` with a closed `kind` set;
markdown-typed fields, unknown kinds/keys, duplicate keys or control characters make that
provider a failure (a kill at `timeout_s` reads `timed out after Ns (timeout_s)`), which
becomes ONE `warning` fact and never blocks the relay. The fact lands in the entry's
`failure_section` (default `"Open items and questions"`; a value that is not a handoff
section keeps the provider, uses the default and adds one config warning) and ends with
the entry's `failure_hint` (default empty = `run ARGV by hand`; the same placeholders as
`argv` except `{tp_ids}`). An `optional = true` provider says `⚠ facts provider NAME failed:
ERR — HINT`. A REQUIRED provider (`optional = false`, the default) says `UNKNOWN — required
facts provider NAME failed: ERR; what it reports is NOT in this handoff — HINT`, so the
section it owns shows that line instead of `none` (point `failure_section` at it, e.g.
`"tp ownership"`), and `start` prints `⚠ required facts provider NAME failed (ERR): the
handoff marks its section UNKNOWN` on stderr (a `--capped` run, spawned detached, also
writes it to `events.log` and sends a desktop notification). The transfer proceeds. A
re-run of `start` on the same PREPARED/OPENED transfer reuses the frozen snapshot, UNKNOWN
included, and does not re-run the provider; only a new transfer (once this one has failed)
collects again. `collect -j` lists every run in `providers[]` with `optional`. Providers
run in order, so put the required part first and let the optional one reuse its tp ids
(`tp held` takes 3-5 s idle, more under load, hence `timeout_s = 15`):

```toml
handoff_facts = [
  { name = "required", timeout_s = 15, failure_section = "tp ownership", failure_hint = "run tp handoff -S {session} -n to see the held items", argv = ["/path/cc-handoff-facts.py", "-s", "{session}", "-t", "{transcript}", "-c", "{cwd}", "-P", "required", "-p", "{phase}", "-j"] },
  { name = "optional", timeout_s = 6, optional = true, argv = ["/path/cc-handoff-facts.py", "-s", "{session}", "-t", "{transcript}", "-c", "{cwd}", "-P", "optional", "-p", "{phase}", "-i", "{tp_ids}", "-j"] },
]
```

`collect [-s SID] [-j|-m] [-S] [-p capture|finalize] [-F]` prints the facts (`-S` writes
`handoffs/facts/<sid>/capture.json` BEFORE the drain so `start` still knows what was running;
`-F` freezes the snapshot `<snap12>.json`); `facts <transfer|sid> [-j] [-k KEY]` reads a
frozen snapshot back. Every persisted file (snapshot, capture, agent `*.spec.md` /
`*.result.md`) is scrubbed through `mirror_scrub_cmd` (fail closed) and written 0600.

**A capped seat** cannot run a model turn. The `UserPromptSubmit` intercept
(`switch_intercept._HANDOFF_COMMANDS` → `handoff_capped.py`) lets a handoff command reach
the model while the seat has quota; when it is capped (a usage-limit halt per
`limitswitch.observe`, the quota snapshot showing the seat BLOCKED with no turn on that
seat succeeding since the window first read full, or `CCC_HANDOFF_ASSUME_CAPPED=1`) it refuses at once while work is in flight (naming the
`*-cache-write-hit` command), refuses a handoff to the capped account itself, and otherwise
spawns a detached `ccc continue-session start --capped` and blocks the prompt with a status
line (the two `…-continue-in-new-session` commands add `-P`, see "Pick the account"
above). `--capped` collects and renders the code facts first, sends `llm_custom_command`
(`CCC_LLM_PURPOSE=handoff-summary`, `ccc llm-routing` lists it) a compact digest (≤ 8 KB)
and accepts back ONLY a JSON model supplement `{current_state, decisions, first_steps}`
(strings, each ≤ 3 KB, no `#` headings, no control characters, no other keys), rendered as
the three model sections through the same compose, scrub and snapshot path. A router that
is unset, fails or returns anything else falls back to `--facts-only` instead of refusing
(logged to `events.log`, `handoff`). A capped transfer is finalized as metadata only: the source is never closed, so its tab stays open, idle and `handed_off`.
A BLOCKED reading alone is not a cap (tp#1327): a seat on extra usage reads 100 % and still
runs turns. The usage cache records `full_since` per window (the first capture that read it
full; `captured_at` is bumped every few seconds by the status line and cannot date it), and
`is_capped` compares it with the newest successful main-chain turn of the source and every
live session on the same account; a usage-limit halt newer than that turn caps again, and an
unknown `full_since` stays capped. `ccc continue-session state` prints the verdict (`seat:`;
`capped` in `-j`).

Badge: the successor's tab shows the source's badge. The request is staged inside the
winning `accept` CAS and applied right after it (`ccc tab-symbol --sync` retries a `pending`
one); an aborted, refused or lost transfer stages nothing, and a capped source keeps its
badge on its still-open tab, shared with the successor. See "Tab badges".

### Rate-limit failover — switch seats instead of waiting (`auto_switch_on_limit`)

The fast rung of halt recovery, and the one that preempts the reset-based rung below: when
a session's account hits its session (5 h) or weekly limit mid-turn, ccc relaunches that
session on another configured account **in its own tab**, conversation intact, and (by
default) submits `continue` there — the same thing `/cwork-to-cpriv-cache-write-hit` does
by hand, without
waiting for someone to notice. **Off by default** (`auto_switch_on_limit`, inert on a fresh
install); it needs a second account in `claude_accounts`.

**The trigger is a hook, not a poller.** Claude Code fires **no `Stop`** for a turn that
dies on a rate limit (measured 2026-09-09: a session halted at 15:30:48 and its stop-hook
status log shows the previous chain at 15:26:36, the next only at 15:48). It does fire
`StopFailure` with `error: "rate_limit"`, carrying `session_id`, `cwd`, `transcript_path`
and the message — so `ccc hook stop-failure` acts within a second. The daemon pass repeats
the check as a **backstop** for halts the hook could not serve (a session started before
the hook was wired, a worker killed at the 10 s hook timeout, a switch refused once because
background work was in flight). A launchd `StartInterval` is a cadence, not a deadline: the
backstop is "the next pass", not a guarantee.

**What it refuses, and why:**

- **A transient server 429.** "Server is temporarily limiting requests (not your usage
  limit)" also arrives as `error: "rate_limit"` — both accounts share that server, so
  moving is pointless. Only the usage-limit shape in the transcript record counts.
- **A halt it has already handled.** `is_halted` stays true after the relaunch (it ignores
  trailing user records) until the first assistant record lands on the new seat, so the halt
  is identified by its transcript record's `uuid` and claimed exactly once — the hook worker
  and the daemon backstop race on purpose, and the store's compare-and-swap picks the winner.
- **An unauthorized target.** Quota is not billing authorization: `auto_switch_targets`
  (`["private>work", …]`, empty = every configured pair) decides which transitions may
  happen at all, and the target must be logged in as its `claude_account_emails` identity.
- **A target with no quota.** One model-scoped `ccc quota` reading filters blocked accounts
  and ranks the rest by urgency (the allowance that resets soonest is spent first). If every
  authorized account is capped too, nothing moves and the reset rung below takes over.
- **A target that does not already trust the cwd.** Automatic recovery **reads**
  `hasTrustDialogAccepted`, never writes it — granting a second seat permission to execute
  in a folder no human approved for it is not a machine decision. `auto_switch_trust =
  "ensure"` opts back into writing it; anything but that literal string means `"require"`.
- **A session with work in flight, or a human decision already armed.** Background tasks,
  in-process subagents, a `mark-done --close` or an armed `switch-account` all stand the
  automation down; a refusal carries a reason-specific backoff and never consumes
  `auto_switch_max_per_day` (which counts successes only).

The relaunch itself is the ordinary `switch-account <label> -N` path, so every guard it
already had applies — including the second look for background work right before the
SIGTERM, which every switch without `--force` takes — plus two re-checks of its own (the
claim is still ours, the session still sits on the SAME halt), because the wait for the Stop
chain can be minutes long and automatic mode never passes `--force`.
Every outcome, including every refusal, is one `limit-switch` line in `events.log`.

While a failover owns a session, the reset-based watcher below stands down — in its planner
**and** in its executor, since that executor reaps the live process and closes its tab.

### Auto-resume rate-limit-halted sessions

When a Claude account hits its session/rate limit, its tracked sessions stall
(`||` **halted** — the last turn was a `You've hit your … limit` error).
With `resume_halted` on (**off by default** — fresh-install inert; enable it to use this),
the daemon spawns a singleton watcher (`ccc resume-halted --watch`) that resumes them
**automatically once the limit resets**, via `claude-session-continue.py`:

- **Reset is detected explicitly, per account** — each account with queued work gets
  its own headless `claude-session-continue.py --wait-only` detector, spawned with that
  account's `CLAUDE_CONFIG_DIR` pinned, so it probes the rate-limit window of the very
  seat it gates. Resumes only fire after **that** account's limit is confirmed clear.
  Every probe (`claude --print --model haiku --output-format json hi`, timeouts
  included) appends one run-ledger row (`provider: claude`, seat = that account,
  `purpose: probe-claude-session`), so the probes show in `ai logs`.
- **Each session is revived on the account it was started from** — a `work` session
  comes back on `work`, a `private` one on `private` (the stored `config_dir` is
  prefixed onto the resume command). A `work` halt never gates a `private` resume,
  and vice versa: the two windows are independent.
- **Staggered across repos** — at most one resume every `resume_stagger_sec`
  (default 120 s), so a backlog doesn't thundering-herd the moment the window opens.
- **Serial within a repo** — one resume in flight per git repo; the next in that
  repo starts only after the prior session's turn completes (a finished transcript
  turn, then idle), so two sessions never edit one checkout at once.
- **A fresh halt invalidates pre-halt reset evidence** — the queue file outlives
  drained cycles, so a reset confirmation (or leftover signal file) from an earlier
  limit window would otherwise release a NEW halt immediately, dispatching a
  premature resume into the still-active limit. A newly-halted session instead
  re-arms its account's gate and waits for a fresh detector to confirm the reset.

A still-open halted REPL is SIGTERM'd (at its freshly-resolved pid) and relaunched
in a new tab. A resume that re-hits the limit is **never terminal**:

- a **productive** re-halt (the resumed session produced real model output before
  the next window's limit) is a fresh halt — full requeue, attempts reset;
- a **barren** re-halt (only the injected prompt + an error turn landed — e.g. a
  weekly/Opus cap the haiku probe cannot see) backs off until the reset time the
  halting error itself names, else an escalating fallback (15 min · 2^attempts,
  capped at 5 h), then retries. The watcher exits during a long backoff; the daemon
  respawns it when the retry is due.

`state="failed"` (bounded by `resume_max_attempts`, default 3) is reserved for
launch-infrastructure faults — a resume that never took at all. A failed entry whose
session finishes is pruned automatically; legacy rate-limit `failed` entries from
older versions are revived into the backoff machinery on the next tick. Inspect
without acting: `ccc resume-halted --dry-run` (guaranteed to touch neither the queue
file nor `resume.log`). Disable with `resume_halted = false`.

A COLD session is not revived ("The cold gate" under `ccc await`): right before the reap its
entry goes back to `queued` with no attempt counted, its tab stays open, and `resume.log`
gets a `held` row. Most sessions are cold when a limit of several hours resets.

Every dispatched restart and queue/gate transition is appended to
`<state dir>/resume.log` (TSV: timestamp, event, session id, detail — e.g.
`launch <id> cwd=… account=… ok=True`), so "which sessions did ccc restart, and
when?" is a `grep launch` away even though the detached watcher's stdout is
discarded.

The one thing auto-resume still **refuses** is a session whose account it cannot
identify (no stamped `config_dir` while several accounts are configured): reviving it
would probe and bill an arbitrary seat, so it is skipped rather than guessed. Such a
row shows a bare `||` (no `▶`) — see the status-icon table below.

### List order

Sessions with an **AIM defined** sort first, then sessions without one; the
**done** section sinks to the bottom. Status (working / waiting / parked …) is
read from the first-column icon, not from group separators. Within each of the
AIM / no-AIM blocks, rows are grouped by repo category (`folder_order`, default
`home, infra, llms, sdsc`) and then ordered by most progress first (a session
with no sub-goal checklist sorts last). In the TUI each category is shown once as
a full-width blue divider — `──────── home ────────` — whose name starts exactly
at the **`folder`** column (the `head:` `folder` heading is aligned to that same
column), with its repos nested (indented) beneath it; the flat done block
keeps the full `category/repo` label. Reorder the categories via `folder_order` in
`config.toml`. Any session **outside** the `repo_root` tree (running in `~`, `/tmp`,
or anywhere else) is gathered under a single `others` header, where each row shows
its full home-relative path (`~/scratch`, `/tmp/x`) instead of just a repo name.

### Status icons

The first-column glyph on every row encodes the session's state. The same legend
is shown in the TUI help (`h`) — both are generated from `models.STATUS_ICON` /
`STATUS_HELP`, so this table can never drift from the code (an import-time assert
forces every `Status` to carry an icon and a help line):

| Icon | Status          | Meaning                                  |
|:----:|-----------------|------------------------------------------|
| `▶`  | `working`       | live — the agent is busy right now       |
| `⏸`  | `waiting_input` | live — paused, waiting for your input     |
| `\|\|▶` | `halted`     | live — rate-limit halt; **auto-resumes** when that account's limit resets |
| `\|\|` | `halted`        | live — rate-limit halt; **nothing will revive it** (resume it yourself with `r`) |
| `😴` | `waiting_codex` | live — idle, waiting for Codex quota reset |
| `❯`  | `idle`          | live — idle, waiting for your input (amber) |
| `💤` | `snoozed`       | live — idle, waiting on a background task |
| `☾`  | `parked`        | closed — process gone; resume with `r`    |
| `✓`  | `done`          | AIM marked achieved (done)                |
| `✗`  | `failed`        | ended in failure                          |

**The `||▶` two-tone halt icon.** A rate-limit halt is painted **red `||`**. When ccc will
bring that session back by itself — once **its own** account's limit resets — a **green `▶`**
is appended, so the red/green pair answers "do I need to do anything?" at a glance:

- **`||▶`** — leave it. The reset will revive it on the account it was started from.
  Sessions waiting out a barren-re-halt backoff keep the `▶` — they WILL retry.
- **`||`** — **stranded**: nothing will resume it but you (`r`). Shown for ineligible
  sessions (unattributable account, no transcript, feature off) and for a session
  whose auto-resume ended in a terminal launch-infrastructure failure
  (`resume_max_attempts` exhausted with zero progress).

The `▶` is per-session, not decoration: it appears only when the resume watcher would
actually act — `resume_halted` is on, the session's Claude account is identifiable, and it
has a transcript on disk (`claude --resume` needs a recorded conversation). Done, draft and
archived sessions never get one. See
[Auto-resume rate-limit-halted sessions](#auto-resume-rate-limit-halted-sessions).

A session marked **done** while the agent is still mid-turn keeps showing `▶`
(working) in the head column until that turn ends — the `✓` takes over the moment
it stops being busy. Derived live each refresh, never stored as a sticky flag.

A **waiting_codex** (`😴`) session is a Codex-workflow session that is otherwise
idle, while the OpenAI Codex 5-hour or weekly usage window is at 100% and its reset
time is still in the future. It is derived live from `read_codex_usage` each
refresh, never stored as a sticky flag, and clears as soon as usage is healthy again
or the session is no longer idle. When the reset is known, the row/detail hint says
which Codex window is blocking and how long until reset.

A **snoozed** (`💤`) session is idle *and* has a background task it spawned still
running (e.g. a `run_in_background` shell that will re-invoke the agent when it
finishes). It is derived live from the process tree each refresh — purely
deterministic, with no stored flag — so the instant that task exits the row
reverts to plain `❯` idle. (The idle reaper leaves snoozed sessions alone.)

A **closed** session is exactly a **parked** (`☾`) one — there is no separate
"closed" status. Accordingly the footer's close hint renders as **`☾lose`**, the
moon standing in (in gold) for the `c` key that parks the highlighted session.
**Done wins over parked**: closing (`c`) a session already marked done keeps its
status `done` — it is never demoted to `parked` — so the row sinks to the bottom
FINISHED section instead of lingering in the active list. Reconcile self-heals
any done row a pre-fix close left stamped `parked`.

### Tab badges (telling same-folder sessions apart)

Several Claude Code sessions running in the **same folder** look identical in the
list. Each iTerm tab is therefore given a distinct **colored emoji badge** shown
in two places that always agree:

- in the TUI, **opening the `id` cell** — badge and 4-char id form one chip painted on the
  tab's colour (`ccc ls` keeps it inline before the repo name), and
- prepended to the **iTerm tab title**, so a row maps to its tab at a glance.

A **live** row shows the badge its iTerm tab actually claimed (keyed by
`$ITERM_SESSION_ID`). Every other row — parked, finished, a future job, or a session in a
plain terminal with no iTerm cache — falls back to the **deterministic per-repo symbol**, so
a row (and a screenshot) always carries a glyph. The live cache is deliberately not trusted
there: that process is gone, so no open tab wears the emoji, and its `$ITERM_SESSION_ID` may
since have been recycled by an unrelated shell.

The chip's **colour is deduped the same way**: when two **open** tabs resolve to the same
background (the usual cause: both sit in the same repo, so both fall back to the repo colour),
every one but the oldest is assigned an unused colour from a distinct-hue palette. The tab
itself and the Claude Code status line follow: the assignment is written to the per-tab
`iterm-tab-rgb` cache plus a `<slug>.manual` marker, and with that marker present the
status-line wrapper takes the cached colour as authoritative and repaints the real tab to it
on its next render — no terminal API involved. The recoloured tab is also repainted
immediately: dedupe resolves the session's pane tty from its pid (`ps -o tty=`) and writes
the colour escapes straight to that device, so even an idle session — whose status line may
not re-render for a long time — wears the new colour at once. It runs on every TUI refresh,
writes only on a real collision, and is idempotent (a recoloured tab already resolves
distinct next pass).

Badges come from a palette spanning **six shapes** (circle / square / diamond /
triangle / heart / star) across well-separated colors. Assignment is **greedy and
derived from every open badge**, by a lexicographic preference (least-used wins):
a new tab gets the free badge whose shape — then color — is least used by *other
tabs in the same folder* first (so same-folder sessions, the reason badges exist,
are pushed apart hardest — e.g. 7 tabs in one folder → 7 distinct colors and all 6
shapes), and then, among badges equally good for the folder, the shape — then
color — least used **globally across all open tabs** (so a new tab also prefers a
shape *and* color no other open tab is wearing, regardless of folder). The palette
order (`🔺 🟢 🟪 ⭐ 🔷 🤎 …`) breaks the final tie and is front-loaded for
distinctness — one red and one warm-yellow up front, look-alikes (extra
reds/yellows, dark glyphs) pushed to the tail.

**A handed-off session's successor keeps its badge.** When a session is handed to a new
one, the successor's tab shows the predecessor's badge instead of claiming a fresh one
(the chip colour follows the emoji; the tab's `iterm-tab-rgb` colour is unchanged). The
request is staged in the `badge_inherit` table only by the step that wins the handoff:
the accepted CAS of a `continue-session` transfer, or the settled `start` thread join of a
park relay. A lost, refused or aborted operation, and a staff relay still waiting for
`thread-accept`, stage nothing. It is applied (`tabsymbol.apply_inherit`) in `accept`
itself, at the successor's SessionStart, and by `ccc tab-symbol --sync`, which retries
every `pending` request. The request is bound to the successor tab it is first applied on:
if that tab has vanished by a later attempt it settles `distinct` and never repaints
another tab. Outcome by who holds the badge:

- **Free**: the successor takes it (`applied`).
- **Shared with the predecessor**: the predecessor's tab is verifiably still open and shows
  the badge (a capped source whose tab stays open); both tabs wear it while both are open
  (`applied`).
- **Held by anyone else**: the badge is never stolen; the successor keeps (or gets) a
  distinct badge near the usual preference (`distinct`).
- **Full palette**: no duplicate badge is invented; the request stays `pending` and
  `--sync` retries it.

The predecessor keeps its badge until its own tab closes, and a handed-off session never
gets a new badge of its own. The title is recomposed with a bumped claim revision, so a
title planned before the switch is rejected; a frozen tab keeps its title.

The badge is keyed to the iTerm tab (`$ITERM_SESSION_ID`), not the Claude
session, so it is claimed at **folder-entry time** (before `claude` runs) and is
stable for the life of the tab. Assignment is owned by:

```commands
ccc tab-symbol            # claim (or reuse) this tab's badge, print it; idempotent
ccc tab-symbol --read     # print the existing badge only, never assign
ccc tab-symbol --sync     # ensure every tracked live tab has a badge AND its title shows it
ccc tab-symbol --heal     # prefix the badge onto every tab title renamed in iTerm (one pass)
ccc tab-symbol --watch    # --heal every 2 s until killed (the <prefix>.ccc-tab-watch agent)
ccc tab-symbol --palette  # print the badge pool (llm-staff's lint keeps agent symbols out of it)
ccc tab-symbol -g         # --gone: preview dead rows + cache files of gone tabs (nothing removed)
ccc tab-symbol -G         # --release-gone: release/remove them now (what every daemon pass does)
ccc tab-symbol -k         # print this tab's surface-generation key
ccc tab-symbol -W on|off  # set/clear the wait marker and recompose the title (-T TTY, -C NAME)
ccc tab-symbol -D on|off  # set/clear the done marker (✅, e.g. -D on -T /dev/ttys004 -C green)
```

**Tab titles are OSC 2, keyed by the surface generation** (tp#3467 B8). ccc writes
`ESC ] 2 ; <marker?><badge> <AIM words> BEL` to the session's tty (the terminal
registry's `term_tty`, after the recorded claude incarnation is re-proven on it), on every
terminal: no AppleScript `set name`, no read-back. Title text is stripped of ESC, BEL and
every other control character. What ccc last wrote is kept per tab in
`~/.cache/ccc-tab-title/<key>.json`, so an unchanged title is never rewritten (an explicit
`ccc set-aim` / `/aim` rewrites it anyway). One composer builds the title from that state:
ccc sets the badge + AIM core, hooks and the shell set the marker with
`ccc tab-symbol -W on|off` (wait, 🔴) or `-D on|off` (done, ✅: a Stop hook sets it when the
session's last message says it can be closed) instead of writing a competing OSC 2, and both
change their part under one lock, so a marker set while `ccc set-aim` runs keeps both. The
wait and the done marker exclude each other: setting one clears the other, and `-W on` wins
when one call sets both. A staff tab's `tab_name` is written whole (no marker) and a frozen tab is never written. A tab name
set by hand in the terminal (Ghostty's "name override") wins over OSC 2; ccc does not fight
it. Under iTerm2 the tab label escape OSC 1 goes along, and the tab colour escape OSC 6 is
written only to iTerm2 tabs. With `launcher = "term-open"`, `-C NAME` colours the tab
through `<term_open_cmd> color -T <tty> NAME` (best effort: exit 3, no colour path on that
terminal, is ignored); other launchers get no status colour from ccc.

The cache key of a tab (badge, `iterm-tab-rgb` colour, title state) is its
**surface-generation key**: `tty-<ttysNNN>-t<TERM_OPEN_ID>` for a tab `term-open` opened,
else `tty-<ttysNNN>-s<session-leader pid>-<start-time hash>`. TTYs are reused; a new tab on
an old tty is a new generation, so it never inherits a stale badge. The hook stamps the key
on the row (`term_surface`); rows from before it keep their `$ITERM_SESSION_ID` key. When the
registry release drops a dead incarnation's binding, that generation's badge, colour and
title state files go too.

**Dead rows on gone tabs release their tab** (tp#1990). A row keeps its tab id after the tab
closes, so parked rows used to hold tab ids and, through them, badge files (palette slots).
Each daemon pass (its own step, not gated by `sync_tab_titles`) and `-G` release a row's
binding only on **two proofs**: its process is dead (a positive `last_seen_pid` that is not
running and not alive in the live registry; a NULL/0 pid is unknown and keeps the row) and
its tab is gone (absent from every reliable pane read for at least 10 minutes). The first
absence is stamped in `~/.claude/command-center/tab-missing.json`; seeing the pane again drops
the stamp, so a partial restore snapshot releases nothing. Pane reads fail closed: iTerm not
running, a failed read or an empty pane list skip the pass with nothing written. A release
is a compare-and-swap that clears only the tab id and its title state; the row stays with
its status, AIM and `closed_at`, resumable, and the next hook event in a new tab re-stamps it
(its first title write there is unconditional). `-g` lists each row on a missing tab (short
id, status, tab, missing age, release or keep reason), then a counts line with the badge and
colour files that would go, and writes only the missing-since stamps; `ccc daemon -v` prints a
`tab-release:` line per released row. The same pass also sweeps the badge cache and the tab
colour cache `~/.cache/iterm-tab-rgb/` (tp#1992; both below): every UUID a row, a badge file
or a colour file names gets a missing clock, so a shell tab without a row is judged too.

**Staff agents wear their own symbol** (tp#1288). A session that ran `staff adopt -a
<agent>` (tp's binding `~/.cache/tp/session-role/<sid>`, the same one behind the status
line's `🎭`) shows its agent's `symbol:` from `<staff root>/<agent>/agent.yaml` (staff root
`$TP_STAFF_ROOT`, else `~/obsidian/01-llm/staff`) **instead of** the tab badge: in the tab
title (`✉ email-automator`), in its TUI / `ccc ls` badge cell (live or not — the role belongs
to the session), in the peek header, and after the `🎭` on its status-line `/aim` row
(`🎭📧`). The tab keeps its palette badge claimed underneath, so the title falls back to it
once the binding is gone. An agent without a symbol, or with one that is not a single
non-ASCII codepoint (VS16/ZWJ/skin-tone sequences are refused: wider than two cells) or
that equals a palette badge, keeps the ordinary badge. The title parsers (`--heal`, the
hand-set-name detection) treat agent symbols like palette badges: one never stacks on the
other, and `✉ email-automator` is never mistaken for a name you typed.

An agent may also carry a `glyph:` — one Nerd Font codepoint (slack-automator: `"\uf198"`,
nf-fa-slack). It replaces the symbol only where ccc draws in the terminal font: the TUI
badge cell (padded to two cells) and the status-line marker (`🎭`). The iTerm tab bar draws
titles in the macOS system font, whose fallback for Private Use Area codepoints is the
LastResort font (a boxed "?"), so the tab title keeps the emoji `symbol:`.

A tab renamed via iTerm's *Edit Tab Title* shows its title override instead of the
session name ccc sets, so the badge would vanish. `--heal`/`--watch` read each tab's
`titleOverride` over the iTerm2 Python API and put the tab's badge in front of it
(a stale palette badge left from before a recycle is replaced, not stacked). The
`<prefix>.ccc-tab-watch` LaunchAgent (installed by `ccc daemon --install`, `KeepAlive`)
runs `--watch`, so a rename gets its badge back within ~2 s; log in
`~/.claude/command-center/tab-watch.log`.

`--sync` (and the daemon, every pass — see below) is **marker-preserving**: it
rewrites only the `<emoji> repo` *core* of a tab title, so a tab flagged
"waiting" by `set-wait-marker.sh` stays `🔴 <emoji> repo` rather than being
reset to `<emoji> repo`.

A staff-bound tab is the exception (tp#1366): its title is always `<symbol> <tab_name>` of the agent,
so the sync writes it whole and drops a `🔴` the hooks put in front.

`ccc tab-symbol` owns the palette and guarantees uniqueness across live tabs
(recycling the oldest when the palette is exhausted). State is one tiny file per
tab under `~/.cache/iterm-tab-symbol/<ITERM_SESSION_ID>` — mirroring the sibling
`~/.cache/iterm-tab-rgb/` tab-color cache: the shell **writes**, the TUI
**reads**, no daemon/DB coordination. The zsh `chpwd` hook
(`_repo_tab_color_hook` in `.zshrc`) calls it once per tab and prepends the badge
to the title it already sets; with `ccc` absent the title is simply left
un-badged. Colored emoji are used (not ANSI-styled glyphs) so the exact same
character renders identically in the terminal table and the tab title.
The same release pass sweeps this cache under the `.lock` `assign` takes: a badge file
(and its `.dir` sidecar) whose tab is gone past the grace and that no alive-or-unknown row
protects is removed, so its slot is free instead of `assign` stealing a live tab's badge.
Files of present panes (shell tabs without a row included), `.lock` and other names are
never touched.
The pass sweeps the `~/.cache/iterm-tab-rgb/` colour cache by the same rule (tp#1992): a
colour file `<slug>` and its `<slug>.manual` marker go once their tab is gone past the grace
and no alive-or-unknown row (nor a row whose release the compare-and-swap refused) protects
it. The shell writers (`chpwd` hook, the manual colour helper, the status line) take no lock, so
there is none here either; instead a **fresh-mtime guard** keeps a UUID's files whenever any
of them was modified within the last 10 minutes (all-or-nothing per UUID, so a marker never
outlives its colour file; the colour file is unlinked first). Odd names (no tab UUID), temp
files and directories are never touched, a missing directory is never created, and a file
recreated after a sweep (e.g. by a TUI colour dedupe from a stale snapshot) is kept one more
grace, then removed. A missing colour file costs at most one fallback render (repo colour).
Accepted risk: an iTerm session the pane read does not list (a buried session, reachable only
through its window) counts as gone, so after the grace it loses its badge (since tp#1990) and
its `.manual` colour pin; its colour file comes back on its next `cd`, the pin does not.

The `chpwd` hook only fires on `cd`, which never happens while `claude` holds the
foreground — so a badge **assigned mid-session** (e.g. a tab opened before the
badge cache existed, or a resume that re-keyed the tab) would otherwise show in
the TUI row but never reach the tab title. The cache (read by the TUI row **and**
the status line) is the source of truth; the tab title is a *pushed* copy, so it
goes stale whenever a badge is reassigned (e.g. palette recycling) and nothing
re-pushes. Three paths close that gap by pushing the badge into a running tab's
title via AppleScript (`set name`, which beats the CLI's own OSC title): the
**`SessionStart` hook** seeds it the moment a session launches; the **daemon**
re-converges every live tab each pass (`sync_tab_titles`, default on); and the
**TUI itself** re-converges on every refresh (~5 s, gated so AppleScript fires
only when the badge↔tab mapping actually moves) — so tabs heal **while you watch
them in the TUI**, even with no daemon loaded. All are marker-preserving and
idempotent.

Every write after a tab's first is compare-and-swap against the title ccc recorded
(`title_written`), so a title typed by hand is never replaced. ccc no longer reads live
titles to adopt a hand-typed one as the session's name, nor to heal a lost write
(tp#1808; both ran only with the removed `session_names` key). A tab an older ccc froze
(origin `manual-tab`) stays unwritten until `ccc name -s ID -R` (`--reset`) drops that
name and clears `title_written`.

The **status-line wrapper** (`statusline-command.sh`) reads the same
`~/.cache/iterm-tab-symbol/<id>` cache to **prepend the badge as the first
character of status-line line 1**, and ends that line with a compact
AIM-progress bar from `ccc aim --session <id> --format bar` (filled `▓` green,
empty `░` dim, `NN%`; a dim `░░░░░░░░` when the AIM has no checklist yet, and a
`🎯 /aim` hint when none is set) — so the main status line now opens with *which
tab* and closes with *how far along*. The bar reads `store.progress` **live**, so
it is always as fresh as the store; the only latency is Claude Code's status-line
cadence. Claude Code runs the command event-driven (after each message, debounced
300 ms) and **goes silent while the session is idle**, so an out-of-band progress
change (the daemon/after-turn grader ticking a sub-goal) would otherwise not show
until the next activity. Set `"refreshInterval": <seconds>` on the `statusLine`
block in `settings.json` to also re-run on a timer while idle (we use `3`) — that
is the only supported way to refresh an idle status line; there is no external
trigger.

> **Prerequisite — stop the CLI clobbering the title.** Claude Code overwrites
> the tab title on startup, *after* the shell hook ran, which would wipe the
> emoji. Set `CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1` (e.g. in `~/.claude/settings.json`
> `env`) so the shell-set title sticks. Tabs already open before the hook landed
> are healed automatically — the daemon badges every running session's tab in
> place each pass — or run **`ccc tab-symbol --sync`** to do it instantly.
> (`codex` tabs aren't tracked by `ccc` and manage their own title, so they stay
> un-badged.)
>
> ccc's own launches carry that flag regardless, together with
> `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`, so a session moved to another Claude account
> resumes in place instead of stopping at Claude Code's "This session belongs to another
> account" picker; see [cross-account-resume.md](cross-account-resume.md).

### Usage panels — Claude + Codex + GitHub Copilot (in the TUI)

The TUI's detail pane (bottom half) shows your subscription usage in the top-right,
as **stacked, border-titled cards** so the providers are never confused —
`Claude (private)` (gold border, per-bar green/orange/red usage bars) on top, `Claude (work)`
(blue border — shown only when a second `work` account is configured, see
*Multi-account* below), one `Codex <account>` card per configured ChatGPT login
(green border, green bars — the second one only when `codex_home_private` is set, further
ones per `codex_homes_extra` entry), and
`<copilot_card_title> <copilot_model>` (violet border) below — the Copilot title
shows the default delegation model from the `copilot_model` config (e.g. `gpt-6.1-terra`).
Each Codex card names its own account in the title (`t3:Codex first…@example.org`,
read from that home's `auth.json`), so two logins are never mistaken for one another.
The titles drop the vendor prefix and the word "usage", and the bars drop "used", to keep
the cards narrow — a title wider than the card's 34 columns is truncated by Textual, and
what it truncates away is the domain that tells two accounts apart.
Each window is a **single bar** — no standalone title line; the window name and the
reset time are **embossed inside the bar itself** (`Session:` / `Week:`, dark over the
used portion, the card's accent colour over the track) so the bar's fill still shows
usage behind it. The percentage sits **immediately after the bar**, flush against the
card's inner edge: the bar takes the whole row minus the percentage's own width, so
there is no gap between bar and number (a `100%` bar is therefore one cell shorter than
a `27%` one). The cards are **compact — no box**: each card is a header line (its title,
bold, in the card's colour: gold/`$accent` Claude private, blue work, green Codex, violet
Copilot), its bars below, and one blank line before the next card. Each Claude card ends
with its account's **monthly API-credit bar** when `claude_api_credits` configures a grant
for it (see *Monthly API credits* under `ccc quota`): the share of the promotional grant
used, embossed `API PROMO: $X left →D.M.` (a fresh measured balance, `balance_json`) or
`API PROMO: ≈$X left →D.M.` (the estimate) — or a grey `balance n/a` line when no source
is configured. A measured reading that also carries a one-time Claude Code
**cloud-session credit** (`cloud_credit`, fresh and not expired) adds a bar right under it,
`CLOUD: $X left →D.M.` (used ÷ granted) — none for an account without such a credit. A
measured reading that also carries the org's monthly spend limit adds another bar, `API cap: $S of $L →D.M.` (spent ÷ limit, when it resets) — only when that
cap binds first, i.e. its room (limit − spent) is smaller than the money left (promo
remaining + purchased balance):

```text
 t1:Claude (private) 🏠
 ██Session: Resets in 1h 57m░░░░░░33%
 ██Week: Resets in 3d 11h 36m░░░░░20%
 API PROMO: ≈$150 left →26.10.░░25%

 t3:Codex first…@example.org
 ██Session: Resets in 2h 11m░░░░░░14%
 ██Week: Resets in 6d 0h 5m░░░░░░░10%
```

**Hidden cards — `usage_cards_hidden`.** A card listed there is not drawn at all, title
line included (its fetches are unaffected, so `ccc quota` still reports it). Name it by
card name — `claude_private`, `claude_work`, `codex`, `codex_private`, `codex_<label>`,
`copilot`, `nixos_supervised`, `nixos_tier_a` — or by its chord (`t4`). The default is
`["copilot"]`; set `usage_cards_hidden = []` to bring the Copilot card back. Its `t…` chord
still flips the gate and says the card is hidden.

**Expand/collapse each card with the persistent `t1`…`t8` / `to` / `ta` chords** (`t1` = Claude
private, `t2` = Claude work, `t3` = Codex, `t4` = Copilot, `t5` = the second Codex login,
`t6`/`t7`/`t8` = the first three `codex_homes_extra` logins,
`to` = nixos overseer supervised,
`ta` = nixos overseer tier_a; type `t` alone for the menu). **Collapsed is not hidden**: the card
keeps its header line — the line that names its own chord — and drops its bars, so a
folded-away card stays one keystroke from coming back:

```
 t1:Claude (private) 🏠

 t3:Codex first…@example.org

 t4:Copilot gpt-6.1-terra
 ░Resets in 4d░░░░░░░░░░░░░░░░░░░░░░0%
```

A collapsed card also gives back its **width**: the cards share one auto-width column
pinned to the right edge, so the widest card decides how far left the column starts and
how little room is left for the job-details pane beside it. Collapsed, a card is sized to
its title alone rather than to its (now hidden) content — folding away the nixos
supervised card, ~79 cells wide with real incidents, hands ~38 columns back to the left.

Unlike the view-local `td`/`tf` toggles these **persist** to `config.toml`
(`usage_card_private/_work/_codex/_codex_private/_copilot`,
`usage_card_codex_extra_collapsed` for the `t6`…`t8` cards,
`card_nixos_overseer_supervised/_tier_a` — pure render gates); `t4` also flips the
`copilot_usage` network-fetch gate so a collapsed Copilot card costs no `gh` call, and
`t2` on a machine with no `work` account explains itself instead of toggling an empty
box (that card is absent entirely, title line included — as is the `t5` card without a
`codex_home_private` and a `t6`…`t8` card with no `codex_homes_extra` entry at that
position; those, and the cards `usage_cards_hidden` lists, are the only cards that ever
disappear outright).

**A Codex card whose seat is somebody else's this week collapses by itself.** A login
shared on a `codex_seat_rota` (docs/codex.md § "Sharing a seat on a weekly rota") is
BLOCKED for every Codex consumer during the other person's week, so its card folds to its
titled top border and that title takes a ⛔ (`t3:⛔Codex op.ac@example.org` — the marker
is paid for out of the same 32-cell budget, so a borderline address squeezes its local
part rather than the card widening). The persisted `usage_card_codex*` gate is neither
read nor written for that week: it keeps meaning "my preference for a week the seat is
mine" and takes over again at the handover, so the card comes back by itself. The card's
chord still toggles it — view-locally, leaving `config.toml` alone — and the `t` menu
reports `collapsed (rota week)` / `shown (rota week)` instead of expanded/collapsed.
`usage_card_codex_rota_collapse = false` turns the collapsing off; the ⛔ is independent
of it (a fact, not a behaviour). Only the rota does this — a seat blocked by quota or a
hold keeps its card, because its bars are exactly what you want to look at then.

**The two nixos-overseer cards** read incidents from an *external* homelab
"overseer" alert-triage daemon (a separate project — nothing to do with ccc's own
future jobs) and are OFF until you point `nixos_overseer_dir` at that daemon's
directory (its SQLite DB is read **read-only** at `<dir>/state/overseer.sqlite`,
one cheap query per render tick, never blocking — every failure collapses to a
one-line placeholder). Both card titles carry a live count — e.g. `nixos
overseer supervised (6)` — of every incident in the category (the tier_a count
includes rows folded into the `… +N more` tail); a broken/unset source shows no
count. The **supervised** card (`to`, orange, shown by default)
lists incidents awaiting a human decision (`<id> <status> <fingerprint> <age>`,
newest first) with an `approve: …` hint, and prepends a red `⛔ dispatch disabled`
line when the daemon is halted; zero rows is the good `— none —` state. The
**tier_a** card (`ta`, teal, hidden by default) lists recent *automatic* activity
over the last 7 days (capped at 10 with a `… +N more` tail).

The Claude/Codex cards show a 5-hour (`Session:`) and a weekly (`Week:`) window with
**relative** reset times (`Session: Resets in 1h 57m`), recomputed on every re-read
(`usage_refresh_sec`, default 5 s — the cards repaint on that cadence; the row rebuild has its
own change-driven cadence, see "TUI refresh cadence" below). The
Copilot card is a single bar too: once the seat is on usage-based **AI Credits**
billing (the case since 2026-06) the bar is credits used ÷ the seat's credit
entitlement, embossing the reset **and** both figures (`Resets in 3d · 1505/1500cr`);
otherwise it falls back to premium requests used ÷ `copilot_quota` (300), resetting on
the 1st of the month. Both AI-Credit numbers come from the seat's own live meter,
`gh api /copilot_internal/user` → `quota_snapshots.premium_interactions`
(`entitlement` + `credits_used`) — the entitlement differs per plan (1,500 on an
individual/faculty seat) and the billing endpoint's month-to-date quantity lags by up
to a day, so anything else is a guess that silently mis-scales the bar. When that
endpoint does not answer, the bar degrades to the billing quantity ÷ the configured
`copilot_credit_quota` (default `1900`, the documented Copilot Business per-user
baseline) and `ccc copilot-usage` marks the denominator with a `?`.

**Claude Code** exposes this data only in its **status-line JSON**
(`rate_limits.{five_hour,seven_day}.{used_percentage,resets_at}`) — the numbers
ride on every API response's `anthropic-ratelimit-unified-{5h,7d}-*` headers,
there is no standalone endpoint. The status-line wrapper therefore pipes its JSON
to `ccc statusline --session <id> --capture-usage`, which persists the
(account-global) snapshot to `~/.claude/command-center/usage.json`; the TUI reads
it. The account *totals* are global, but each session's status-line block only
reflects **that session's last API response**, so an idle session reports a stale
view (percentages and `resets_at` from days ago). Since every concurrent session
writes the one shared file, `write_usage` **merges** per window — a reset already
in the past is dropped as stale, the later (freshest) `resets_at` wins, and at an
equal reset (idle sessions share the fixed weekly boundary) the higher cumulative
`used_percentage` wins. So a parked session can neither make the card read "Resets
now" nor flip-flop the percentage (e.g. 8% ↔ 28%). The panel therefore works even
when every session is parked, and over `ccc serve` in the browser:

> **Closing the gap vs `claude`'s own `/usage` — the OAuth fetch (opt-in).** The
> capture path above only *replays* what sessions report, so with every session idle
> the card can lag the CLI's live `/usage`. Setting `claude_usage = true` closes that
> gap: `ccc claude-usage [-a LABEL]` reads each account's OAuth token from the macOS
> Keychain (`Claude Code-credentials`; the token is never logged, an expired one is
> skipped, and on Linux/no-keychain it degrades to a silent no-op) and fetches
> `https://api.anthropic.com/api/oauth/usage` — the same endpoint the CLI queries.
> The fetch **authoritatively replaces** the snapshot (self-healing a window boundary
> Anthropic rebased, which merge rules would pin forever) and also picks up any
> **weekly model-scoped window** (rendered as a third bar in the Claude card — the
> status line never carries it). A re-pin guard then stops idle sessions' status-line
> replays from overwriting the fresh figures for an hour, while an actively working
> session's same-window rise still merges (the ~3 s fast path survives). The fetch is
> throttled like Copilot's (`claude_usage_refresh_sec` 600 s idle /
> `claude_usage_refresh_active_sec` 200 s while any job works) and runs out-of-band —
> the daemon per configured account, plus a detached TUI spawn when the snapshot is
> stale. Off by default (fresh-install inert: a keychain read + network call).
>
> **429 backoff & stale marking.** The endpoint has started answering HTTP 429 with a
> large `Retry-After` (observed 3357 s). Rather than keep hammering it every few minutes,
> such a 429 persists `oauth_backoff_until` (= now + the server-given wait, capped at 2 h)
> into the account's usage cache; while that time is in the future `claude_usage_stale`
> reports the cache fresh, so neither the daemon nor the TUI re-attempts the fetch until it
> passes (a successful fetch clears the field). The Claude cards show only `Session:` and
> `Week:`; model-scoped windows in the endpoint's `limits[]` are not read.
>
> **Session/Week staleness (bare `?%`, no bar).** A frozen number is never shown
> as if it were live: once
> `now - captured_at` exceeds the window's own lifetime — 5 h for `Session:`, 7 d for
> `Week:` — that row drops its coloured bar for a bare `Session: ?%` / `Week: ?%`
> instead, since no session has talked to the API recently enough for the figure to
> mean anything. Each row is gated independently off the one shared `captured_at`
> clock. Codex and Copilot are unaffected (their own sources are already "as fresh as
> the last event").
>
> **No 5-hour window reported (`Session: no 5h limit reported`).** An account the
> endpoint meters by the week alone answers `five_hour: null` with no `session` entry in
> `limits[]` — observed on the private account on 2026-10-31 while it was in active use,
> and its status-line `rate_limits` then carries no `five_hour` either (tp#1475). A fresh
> snapshot without that window renders the grey words instead of a bare dash, which
> would read as a fetch gap; a stale one keeps `Session: —` (the window is unknown, not
> absent). `ccc quota -j` stays truthful by leaving `five_hour` out of `windows` (only
> `seven_day` governs the verdict), the same shape every consumer already handles.

```commands
echo "$input" | ccc statusline --session "$sid" --capture-usage
```

**OpenAI Codex** has two sources, and `read_codex_usage` serves whichever is **newer**.

*The live endpoint (opt-in, `codex_usage = true`).* ChatGPT's own
`https://chatgpt.com/backend-api/wham/usage` returns exactly what its *Settings → Usage*
page shows. `ccc codex-usage` GETs it with the credentials `codex login` parked in
`$CODEX_HOME/auth.json` (`Authorization: Bearer <tokens.access_token>` +
`ChatGPT-Account-Id: <tokens.account_id>`; the token is never logged or printed, and an
API-key login — `auth_mode` other than `chatgpt` — is skipped, since it has no
subscription windows). The two windows are identified by their `limit_window_seconds`
(18000 → `Session:`, 604800 → `Week:`), never by their primary/secondary position, and a
`rate_limit_reached_type` marks the card blocked from the same code the rollout path
reads. The card draws **no red banner** when the snapshot already pins the exhausted
window: that row reads `Session: Resets in 19m … 100%`, which is both the refusal and
when it lifts, so `⛔ usage limit reached` / `access returns in 19m` were two lines
repeating the bar under them. A live pinned snapshot shows the bare bars; a
rollout-sourced pinned one keeps only the grey `100% = the limit that fired; other
figures are <age> old` caveat (its 100% is ccc's pin, the other bar a stale reading).
Where the bars do *not* carry the block — no window data, or no live exhausted window to
pin — the banner stays, in **card-sized wording** (`⛔ usage limit reached`);
`ccc codex-usage` and `codex-in-claude headroom` keep the long explanatory form
(`BLOCKED — included usage limit reached (no credit overflow)`), which at 61 characters
would stretch the 38-column card past 60 and steal that width from the job-details pane
beside it. A refusal code with no short form mapped falls through to its long label, so
the card never drops the reason. The access token is a JWT valid ~10 days that `codex` refreshes as it runs;
if it has expired anyway the endpoint answers **401**, and the fetch falls back once to
the official `codex app-server` (JSON-RPC `account/rateLimits/read` over stdio), which
refreshes the token itself and writes it back. The fetch is throttled exactly like the
Claude one (`codex_usage_refresh_sec` 600 s idle / `codex_usage_refresh_active_sec`
200 s while any job works) and runs out-of-band — the daemon per configured home, plus a
detached TUI spawn when a cache is stale; the render path only reads the cached JSON.
Off by default (fresh-install inert: an `auth.json` read + a network call).

```commands
ccc codex-usage              # refresh + print one line per configured CODEX_HOME
ccc codex-usage --json       # dump the cached snapshots (a dict keyed by home label)
ccc codex-usage -a private   # just the second login
```

*The rollout files (always available, no wiring, no network).* Codex writes a
`rate_limits` block (`primary` = 5-hour, `secondary` = weekly) onto each
`token_count` event in its session rollout files
(`$CODEX_HOME/sessions/**/rollout-*.jsonl`, default `~/.codex`) — account-global, like
Claude's. Codex emits more than one block shape, though: the `limit_id: "codex"` block
carries the windows, while short `codex exec` runs (the ones ccc spawns for
short-aim/delegate) log a **windowless** `limit_id: "premium"` block whose
`primary`/`secondary` are both `null`. The reader skips windowless blocks and scans back
through enough files to find the freshest one that actually has data — otherwise the
pile-up of tiny exec runs would bury the real numbers and the card would read "(run Codex
to populate)". Each rollout file is parsed once, by a single reverse read of its tail; the result
(newest windowed block plus any refusal) is memoised and persisted in
`<app_home>/codex-rollout-evidence-v1.json`, invalidated per file by its
`(dev, ino, size, mtime_ns)` fingerprint. The manifest is a disposable, fail-open cache
(delete it any time; a bad one means a cold parse). Newest-event ordering, live-vs-rollout
precedence and refusal stapling are unchanged, and final verdicts are never cached.
This source is only as fresh as your most recent Codex turn, which is the
gap the endpoint closes: on 2026-08-30 the newest windowed event was ~14 h old and its
5-hour reset had long passed, so the only *live* window left for a refusal to pin was the
weekly one — the card claimed `Week: 100%, access returns in 6d 8h` while the web page
said the 5-hour window had just filled (19 min to go) and the week still had 77% headroom.
With live data the block is attributed to the window that actually filled — and the card
then needs no banner at all, where the rollout path still prefixes its bars with the grey
`100% = the limit that fired; other figures are <age> old` caveat.

*A second ChatGPT login.* Point `codex_home_private` at another `CODEX_HOME` (create it
with `CODEX_HOME=~/.codex-private codex login`) and a second green card appears, with its
own `t5` chord, its own throttled fetch and its own cache. Empty — the default — means no
second card at all (absent, not merely collapsed). Each card titles itself with the
account e-mail read from that home's `auth.json` `id_token` (abbreviated:
`t3:Codex first…@example.org`, and squeezed further — `fi.la@example.org` — when the
title would otherwise outgrow its card), so the two are never confused. The rollout files
belong to the default login, so the second card is live-endpoint-only, and a refusal
recorded by one login never bleeds into the other's card.

*A third, fourth, fifth ChatGPT login.* `codex_homes_extra` takes one `"label=path"`
entry per further login (same shape as `claude_accounts`, e.g.
`codex_homes_extra = ["de=~/.codex-de"]`); the labels are validated
`^[a-z0-9][a-z0-9_-]*$` and may not re-use the fixed `default`/`private`. Each entry adds,
in config order: a green card with the widget id `usage-codex-x-<label>` and the chord
`t6`, `t7` or `t8` (positional — a fourth extra login still gets a card, just no chord);
a `codex:<label>` quota row, so `ccc quota` shows the seat and a
`codex-in-claude.py home <PATH> -u <DATE>` pin on it is honoured by the selector; the
subscription key `codex_<label>` for `subscription_ends`; and the label
`ccc codex-usage -a <label>` takes. Collapsing is inverted for these cards:
`usage_card_codex_extra_collapsed` lists the labels that start COLLAPSED, so a newly
added login is expanded without touching a second key. A login added under a running TUI
gets its widget only after `ccc restart-tui` (the cards are composed once at launch).

*A login you SHARE with a colleague.* `codex_seat_rota` puts one seat on a weekly rota —
one `"label=YYYY-MM-DD@IANA_ZONE:name,name[,name…]"` entry per shared seat, where the date
is the **Monday** of the FIRST name's week and the names take turns from there, forever
(forwards and backwards from that Monday). Weeks are `[Monday 00:00, next Monday 00:00)` in
the entry's OWN zone — the zone is required, so travelling or another consumer's `$TZ`
cannot move the day the seat changes hands. `codex_seat_rota_me` says which of the names
this machine is; membership is decided per seat. During somebody else's week the seat is a
BLOCKED quota row (`blocked_by="rota"`, `resets_at` = your next Monday, or the underlying
block's own reset when that is later) for EVERY Codex consumer — ranking, pin, probe,
`headroom`, `-Q`, a registered `$CODEX_HOME`, a journal resume — and only a human
`/switch <seat>!` overrides it. An entry ccc cannot read, or one whose names do not contain
`codex_seat_rota_me`, blocks that seat too (failing open would bill a colleague's week); an
entry naming no configured seat is reported in `ccc quota -j`'s `codex_seat_rota_errors` and
ignored. Manage it with `codex-in-claude rota [show|set|clear|me]` (`-s` the Monday, `-z` the
zone, defaulting to this machine's); full reference in
[docs/codex.md](codex.md) § "Sharing a seat on a weekly rota".

**GitHub Copilot** is read from the official `gh` CLI hitting your own per-user
enhanced-billing usage endpoint (`/users/{login}/settings/billing/usage`) — no
proxy, your real GitHub credentials. `fetch_copilot_usage` sums the current month's
`copilot` line-items (premium requests historically, **AI Credits** since 2026-06)
into a single month-to-date figure with its list cost; `net == 0` renders as
`· covered` (absorbed by the subscription). The `gh` call is **throttled** and run
out-of-band — the daemon refreshes it (`copilot_usage_refresh_sec`, default 900 s),
the TUI also fires a detached `ccc copilot-usage` when the cache is stale, and the
render path only reads the cached `copilot_usage.json`. The throttle is the **only**
adaptive one (it is the only card whose data costs a network call): while **any**
tracked session is actively working (`working`/`snoozed`) it tightens to
`copilot_usage_refresh_active_sec` (default 300 s, ~1/3 of idle; `0` disables the
speed-up) so the card tracks reality more closely during active work — applied both
in the daemon and the TUI-spawned refresh, never to the cheap Claude/Codex cache
reads. Refresh by hand or inspect the raw snapshot with:

```commands
ccc copilot-usage          # refresh + print this month's figure
ccc copilot-usage --json   # dump the cached snapshot
```

The card is **off by default** (fresh-install inert — the `gh` call is a network hit);
enable it with `copilot_usage = true`. (Independent of the `/copilot` slash command, which
*delegates* prompts to a Copilot-served model via OpenCode — the card just reports what that
seat has spent this month.)

### Multi-account Claude Code (private + work)

One ccc can watch sessions from **several Claude Code accounts** (e.g. a private and a
work subscription, each with its own config dir and its own rate-limit windows) without
ever billing the wrong seat. Configure the accounts as `"label=path"` entries — the
**first entry is the default account**:

```toml
claude_accounts = ["private=~/.claude", "work=~/.claude-work"]
```

Empty (the default) means today's single account, so single-account installs are
completely unaffected. Labels must match `^[a-z0-9][a-z0-9_-]*$` (they feed cache
filenames); malformed entries are skipped.

- **The billing pin (`accounts.py`) — never hand-roll the env.** Claude Code hashes
  `CLAUDE_CONFIG_DIR` into its Keychain service name **whenever the var is set**, so
  the default account must run with it **UNSET** (exporting its own default path
  authenticates nothing) and any other account with it **SET** to that account's dir;
  `CLAUDE_SECURESTORAGE_CONFIG_DIR` is always stripped (it outranks the config dir in
  that hash). Three renderings of the one rule: `launch_env` (a `Popen(env=)` dict),
  `apply_to_environ` (in place, before an `os.execvp`), `launch_env_prefix` (a shell
  snippet for the iTerm/tmux launchers, which take a command *string*). Exports use
  the account's **configured spelling** — a resolved symlink would hash differently
  and read as "not authenticated".
- **Attribution.** `sessions.config_dir` records the account a session **last ran
  under**: the adapter's `discover()` scans every account's live registry and stamps
  each live session; `core.reconcile` persists it on change; the in-session hooks
  stamp it from the session's own env. A store migration backfills pre-existing rows
  to the default account, so afterwards an empty `config_dir` means **unknown — and
  fails closed**.
- **Fail-closed launches.** `ccc resume`, `ccc resume-job`, `ccc start-job` and the
  `jump` chord all refuse (stderr + exit 1) when several accounts are configured and
  the session's account is unknown, or when the id is **live under two accounts at
  once** (a conflict needs two *live* processes — a stale registry file left by a
  crash never blocks resume). Launching pins the session's own account into the child
  env, so an ambient `CLAUDE_CONFIG_DIR` in your tab can never flip the seat.
  Resuming a session under a *different* account than it last ran under gets a
  SessionStart warning inside the session — the only guard that reaches the native
  `claude --resume` picker.
- **Per-account usage.** Each account keeps its **own snapshot**
  (`usage.json` for the default, `usage-<label>-<hash8>.json` otherwise) and its own
  card; a statusline write is routed by the session's `CLAUDE_CONFIG_DIR` and skipped
  entirely for an unknown account, so two accounts' windows can never merge into one
  bar.
- **Identity hard-link (`claude_account_emails`) — surviving a drifted login.** WHICH
  config dir a label points at is a path; WHICH Claude account is actually logged
  into that dir can drift (a bare `/login` in a shell with the wrong, or unset,
  `CLAUDE_CONFIG_DIR` silently overwrites it — the dir named `work` can end up
  holding the private account, or vice-versa, with no visible cause). Configure an
  expected email per label, same `"label=email"` shape as `claude_accounts`:
  ```toml
  claude_account_emails = ["work=you@company.com", "private=you@personal.example"]
  ```
  Before rendering, `accounts.resolve_card_label(label)` reads every configured
  account's **current** identity — `oauthAccount.emailAddress` from Claude Code's own
  `.claude.json` (the DEFAULT account's lives at `$HOME/.claude.json`, a sibling of
  `~/.claude/`, not inside it; any other account's lives at `<config_dir>/.claude.json`
  — the same field `/status` prints as `Email:`) — and swaps in whichever account's
  cache actually matches, so e.g. the "work" card always shows the SDSC/company
  account's numbers regardless of which physical dir currently holds them. A label
  with no hard link configured passes through unchanged (today's pure path-based
  behaviour, zero extra reads); one WITH a hard link but no current match renders
  **empty** rather than falling back to a path-based guess that could be wrong again.
  Empty (the default) ⇒ no hard link for any label — single-account installs and
  anyone who hasn't hit this drift are completely unaffected.
- **Retired seats (`claude_accounts_disabled`).** A seat you gave up can still be
  logged in, so the login check alone would call it usable. List its label:
  ```toml
  claude_accounts_disabled = ["work"]
  ```
  The account stays configured (its old sessions keep resolving and can be resumed on
  another account with `-A` of the resume-job command), but `ccc job-account -j` reports
  it `usable: false`, `reason: "disabled"`, and every command that takes an account label
  from you refuses it with exit 1 (`new-job --account`, `resume-job -A` with error code
  `disabled_account`, `continue-session start -A`, `switch-account`). Empty (the default)
  ⇒ no account is disabled.
- **Subscription end dates (`subscription_ends`) — the `-> D.M` a card can carry.** A
  paid plan you mean to cancel is only cancellable if you remember it renews. Pin the
  date to the card that bills it and its border title says so:
  ```toml
  subscription_ends = ["claude_private=auto", "codex_private=2026-09-30"]
  ```
  ```
  ╭─ t1:Claude (private) 🏠 -> 18.9 ──────╮
  ╭─ t5:Codex se.lo@example.com -> 30.9 ──╮
  ```
  Cards: `claude_private`, `claude_work`, `codex`, `codex_private`, plus `codex_<label>`
  for each `codex_homes_extra` card (`codex_de=2026-10-01`). The date renders
  Swiss `D.M` — four columns, no padding, no year — and gains a `!` (`30.8!`) once it is
  past, so a **pinned** date cannot quietly rot after its renewal. Empty (the default) ⇒
  no card carries a date and no extra endpoint is ever called.

  `auto` derives the date instead of pinning it, and is only as good as its source:
  - **Claude cards** — Anthropic's OAuth `/profile` exposes `subscription_created_at`,
    `subscription_status` and `billing_type` but **no** `current_period_end`, so the date
    is the next **monthly billing anniversary** of that creation timestamp (clamped in
    short months, Stripe's own rule). It is the *earlier* of the monthly/annual readings
    on purpose: this date exists to be cancelled before. The profile is fetched at most
    once a day, riding along with `ccc claude-usage`, and only when an `auto` entry asks
    for it.
  - **Codex cards** — ChatGPT's `backend-api/subscriptions` answers 403 behind Cloudflare
    (only `wham/usage` is reachable with the Codex token), leaving the `auth.json`
    id_token's `chatgpt_subscription_active_until` claim. That claim is refreshed only by
    a `codex login`, so it goes stale within weeks — prefer a pinned date here.

  Either way an unresolvable `auto` renders **nothing** rather than a guess. Note the
  title budget: Textual clips a border title at the card width minus four (32 cells at
  the default 38-column card), and the date sits at the very end — so a title carrying
  one squeezes its **local part** (`al.gl@gmail.com`, two characters per dotted segment)
  and, if that still does not fit, the card widens by the cells needed. The domain is
  never squeezed and nothing is ever cut.
- **Per-job account.** A future job carries the account it will launch (bill) under:
  `ccc new-job -A <label>`, the TUI's new-job/`e`-form account selects, and the job
  file's `account` frontmatter + control — all shown **only when more than one
  account is configured**, so single-account setups see nothing new. `ccc jobs` tags
  a non-default account `[<label>]`.
- **Per-account glyph + the `tp`/`tw` quick switches.** In the **model** column (TUI and
  `ccc ls`), each row is prefixed with a little per-account glyph: **🏠** for the
  **`private` (cpriv)** account, **💼** for the **`work` (cwork)** account — so you can see
  at a glance which sessions are personal vs work; any other (unknown) account gets an
  equal-width blank so the model text stays aligned. The same 🏠 / 💼 also appears on the
  two Claude usage-card titles and in the **statusline** right after the model name
  (`Model: Opus 4.8 🏠 | xhigh | …`) — the statusline (`dotfiles/claude/.claude/
  statusline-command.sh`) calls `ccc statusline --print-glyph`, a standalone
  Store-free fast path that prints `accounts.current_account_glyph()`: the session's
  `CLAUDE_CONFIG_DIR`, corrected by the identity hard-link
  (`accounts.effective_account_label`) when `claude_account_emails` is configured, so
  the badge survives a drifted login rather than just trusting the path. Falls back
  to a plain path check when `ccc` is unavailable. The **row** markers are corrected the
  same way: each render/listing resolves every configured dir's current identity once
  (`accounts.effective_home_markers`, then a per-row `accounts.home_marker_from` lookup —
  one `.claude.json` read per account, never per session), so a drifted login shows the
  account each row TRULY bills instead of the one its config dir happens to be named
  after. Without a hard link configured (or with an unreadable identity) both surfaces
  degrade to exactly the old path-based marker. Keep the glyphs in sync with
  `accounts._HOME_GLYPH` / `_WORK_GLYPH` (public accessor: `accounts.card_glyph`).
  The glyph only shows in multi-account mode (with one account it would sit on every
  row and mean nothing). To change a row's account fast, without opening the `e` form: highlight it
  and press **`tp`** (type `t` then `p`) for **private** or **`tw`** for **work**. Both
  are per-session `t…` chords, listed in the `t` leader menu. They flip a **FUTURE job**
  (draft) freely (it never ran); on a **PARKED** session they re-stamp the account **only
  when that session's transcript already lives under the target account** (else they warn
  and leave it unchanged — resuming under an account with no transcript would find
  nothing); a **LIVE** session cannot be switched by the chords (it already bills the
  account its process runs under). The **`e` form's `/account` row** (top of the form, a
  private / work dropdown) applies the same rules to a future job and a parked or finished
  session, and goes one step further for a **LIVE** session: it hands the change to
  `ccc switch-account <label> -s <id> -K`, which relaunches the session under the new
  account **in its own tab** — `-N` (now) when the session is idle, armed for the end of
  the turn when it is busy or waiting on a prompt — keeping the conversation and its state
  (interrupted work continues on the new seat, an idle session lands idle). The command's
  own fail-closed verdict (transcript not visible to the target, folder not trusted for it,
  background work in flight, both dirs logged in as the same identity, …) is shown as the
  notification, and on a refusal nothing changes; the row's account follows once the
  relaunched process registers itself.
- **Routing a NEW job (`job_account`).** When a job is created **without** an explicit
  account (no `-A`, no account select), the `job_account` config key decides which
  account it bills to: `""` (default) ⇒ the default account (today's behaviour); a
  configured label ⇒ that account (a pin); `"auto"` ⇒ the account with the highest
  **required burn rate** `(100 − used%) ÷ hours-to-reset` over its plain 7-day window
  (`seven_day`). Routing to the max saturates the allowance
  that resets *soonest* first and self-balances as it fills (the leader's remaining%
  falls until the other overtakes); a snapshot older than 6h, or an account ≥ 90% used
  while another is usable, is skipped so a routed job never trusts stale data or dies on
  the hard cap. Whatever the policy, an account that is proven full (`seat_full`, see "The
  seat-full verdict"), also a pinned or the default one, is passed over when another account
  that is not in `claude_accounts_disabled` is proven to have room: under `"auto"` the one of
  those with the highest burn rate, else the first in config order; without one the policy's
  account stands. The stamp is evaluated once, at **creation** (visible/editable in the TUI
  and the job file's account select), never re-routed on edit. `ccc job-account` prints
  each account's used%, reset, urgency, and the account the policy currently resolves to;
  `ccc job-account -p/--pick` prints only the picked label — the machine-readable form a
  shell launcher can dispatch on per invocation (so a long-lived shell never goes stale).
- **Transcripts.** `transcript_path` searches the session's **owning account first**,
  then every other account, so a shared transcript tree is an optimisation — never a
  correctness precondition.
- **Auto-resume.** The rate-limit auto-resumer keeps **one reset gate per account** —
  a detector process and signal file each, spawned with that account's
  `CLAUDE_CONFIG_DIR` pinned — and revives each session **on the seat it was started
  from**. The accounts' limit windows are independent: `work` being rate-limited never
  holds back a `private` resume. Only a session whose account cannot be identified (no
  stamped `config_dir` in multi-account mode) is skipped and purged from the queue —
  ccc will not guess which seat to bill.
- **ccc's own state stays account-independent**: the DB/config root is `$CCC_HOME`
  (default: the `claude_home()` tree), so one store, daemon and TUI serve every
  account; only the usage snapshots are per-account.


## `ccc quota` — the quota oracle

Answers "which provider still has tokens, and until when?" from **cache only** (~0.07 s of
reading, ~0.3 s of process start), so any script or agent can consult it before spending a
provider attempt. This exists because the alternative is discovering a dead provider by
ATTEMPTING it: with the GitHub Copilot seat hard-429 for three days, every `ai.py push`
paid a doomed retry — 300 s of it, because the same-seat OpenCode fallback re-ran the
already-refused request.

```commands
ccc quota                       # human table: provider · state · age · session+week bars · renew
ccc quota -B                    # the same table without the bars (plain columns)
ccc quota -w                    # full lines: no clipping to the terminal width
ccc quota -j                    # versioned JSON contract (for scripts), schema v2
ccc quota -p codex-priv         # one provider; exit 0=available 1=blocked 2=unknown
ccc quota -b                    # best CLAUDE account label only
ccc quota -M claude-opus-4-6    # scope Claude windows to the model you will call
ccc quota -r                    # force a live re-fetch (the ONLY networked path)
ccc quota -m copilot -u 272848 -R "429 quota exceeded"   # record an authoritative block
ccc quota -m codex-work -H -U 2026-09-07T00:00 -R "team seat reserved"  # administrative HOLD
ccc quota -c copilot            # clear a block (also the only way to lift a hold)
ccc quota -c claude-priv -O     # observed-only clear: lifts a rejection, never a hold
ccc quota -C 15                 # record the OpenCode Zen balance you read in the console
ccc quota -P                    # ask the OpenCode free tier for one reply (its only meter)
ccc quota -p muse               # the Muse Code row: muse's own est. cost against muse_budget_usd
ccc quota -n work -j -F rec.json  # relay successor account pick, frozen in rec.json (0600)
ccc quota -n work -A private    # a named account: kept unless it is full and another has room
```

On a terminal the report prints **one line per row**: every table row, API-credit row and
`codex seats` / `⚠` / `pin` footer line is clipped to the terminal width with a trailing
`…` (measured in terminal cells, colour codes excluded), so a long refusal reason or
last-run note never wraps onto a second line. `-w/--wide` prints every line in full; piped
output and `-j` are never clipped.

### The relay successor's account pick (`-n/--next-from`)

`ccc quota -n LABEL` (a label or that account's config dir) is the ONE account rule every
successor launcher shares: the successor **stays** on its predecessor's account and
switches only when the source is proven full — a figure at or over the threshold on a
**gate window** that has not ended, whatever the figure's age (use only grows within a
window; if the stored end is damaged, only while younger than 15 min), or an
observed block (`ccc quota -m`) — AND another
configured account is `available` with a reading younger than 15 min below the threshold on
every live gate window (a window past its reset is not live). The gate is configurable:

```toml
relay_switch_weekly_pct = 98          # threshold, 1..100 (default 98)
relay_switch_windows = ["seven_day"]  # gate windows: "seven_day" and/or "five_hour"
```

By default only the weekly window counts, so a full five-hour window never moves a relay
(an invalid value makes the pick exit 2, naming the key). A stale figure below the
threshold, missing, malformed or unknown evidence, or both accounts full, means stay.

`-A LABEL` names the account (`asked` in the document, decision `override`). It yields to
another one only when it is proven full and the other one is proven to have room (decision
`switch`). `start-job` and `resume-job` apply the same rule once more right before the start,
to the account a job names; a stored handoff is held instead, never moved.

A label in `claude_accounts_disabled` never hosts a successor: it is never a switch
target, `-A` naming it exits 2, and a disabled base is left for the first enabled account
in config order (one proven to have room wins, else the first enabled one, `full` from its
evidence; reason `source <base> disabled (claude_accounts_disabled); …`). With no account
enabled the pick stays on the base (`no enabled account`). `continue-session start -P`
applies the same rule and re-decides a stored pick that names a disabled account; its
fail-open fallback leaves a disabled base for the first enabled account. Each pick
refreshes every Claude account ONCE first (skipped for `-A` and for a frozen pick).
Output: `successor account: <label> (<decision>: <why>)`, or with `-j` the document
`version` (4), `base`, `account`,
`decision` (`stay`/`switch`/`override`), `reason`, `full`, `threshold_pct`, `windows`,
`fresh_within_s`, `decided_at`, `frozen`, `disabled` (sorted labels) and per-account `evidence` (state, reading age,
windows, `live_max_pct` over every live window, `gate_max_pct` over the live gate windows —
the figure room is read from — and `proof_max_pct` over those of them that can prove the
account full). `-F FILE` freezes that document (0600, create-only; a concurrent
first pick reads the winner's), so a retried launch reuses the decision and never
re-measures; a frozen file of an older `version` is re-decided and replaced, one for a
different base or `-A` exits 2. Exit 0 = decided, 1 = decided but the chosen account is
itself full (the JSON is still complete), 2 = no pick.

### The seat-full verdict (`seat_full`)

The same pair of keys is **the seat-full threshold** for relays, staff starts and hand
starts, and `ccc quota` publishes the judgement so no consumer re-derives it (additive,
schema still v2). Every Claude row of `ccc quota -j` (and of `-p claude:<x> -j`) carries
`seat_full` (always present on a Claude row, `true` or `false`) and `seat_full_pct` (the
threshold applied). A row is `seat_full` exactly when the pick above would call it a full
source: an observed cooldown or hold block, or a figure at or over
`relay_switch_weekly_pct` on a `relay_switch_windows` window that has not ended, whatever
the figure's age. A missing reading, or one whose window has ended, is never full.
The payload's top level carries `seat_full_pct` and
`seat_full_windows`. An invalid config value fails **open** here: every row's `seat_full`
is `false`, the row's `reason` and the top-level `seat_full_reason` name the key, and the
top-level `seat_full_pct` / `seat_full_windows` are `null` / `[]`.

`best_claude_account` (and `ccc quota -b`) is the first `available` account that is not
`seat_full`, in urgency order; when every available account is full it is the first
`available` one. The human table marks a full row `full ≥98%` (the configured threshold) in
its detail column, and `ccc quota -p claude-priv` appends `(full ≥98%)` to the state.
Readers built against an older ccc fall back to the weekly window at 98 % when the field is
absent.

**`seat-full.json` and the status-line seat row (tp#2877 B7).** Every `ccc statusline
--capture-usage` call judges every configured Claude account with the same rule, from the
usage cache and the cooldown store only (no network, stdlib only, the lean path too), and
keeps `<app_home>/seat-full.json` current: `{"version": 1, "threshold_pct": 98.0,
"accounts": {"private": {"full": true, "pct": 98.0, "room": false}, …}, "at": <epoch>}`.
`pct` is the highest live gate window (`null` without one), `room` the pick's "proven room"
(available, a reading younger than 15 min, every live gate window below the threshold).
The file is replaced atomically when its content (everything but `at`) changes, and also
every 5 min while any account is full, so a reader such as the Stop hook can trust a full
verdict whose `at` is younger than 15 min. An invalid config writes `threshold_pct: null`
and nothing full. When the session's own account is full the status line adds one row:
`⇄ cpriv 98 % weekly: the next relay moves to cwork (6 %)` (the first other account with
proven room, config order), else `⚠ cpriv and cwork at or above 98 %: staying on cpriv`; an
other account without a fresh reading is named as such and never offered. Every error is
silent: no row, no file.

### Two vocabularies: what you read and what machines key on

The report names every seat **the way you open it** — `claude-work (cwork)`,
`claude-priv (cpriv)`, `codex-work`, `codex-priv`, `codex-de` — so a blocked row already
tells you the command for the seat to use instead. The JSON contract keeps the ids it
always had (`claude:work`, `codex`, `codex:private`): they key the cooldown store and
every consumer's provider map, and renaming them would orphan recorded blocks. The two
are joined by `quota.display_id` / `quota.canonical_id` (exact inverses, pinned by a
round-trip test), and **`-p`, `-m` and `-c` accept either spelling**, so a name copied off
the report always addresses the right provider. Since 2026-09-18 each `-j` provider row
also carries `display` (the human name) and, for a seat that has one, `command` (the shell
alias) — additive, schema still v2 — so a consumer renders a report without re-deriving
the rules. Since 2026-09-19 it also carries `color`: the hex accent the table paints the
row's name in (`quota.seat_color` — the same value as the seat's TUI usage card), so a
consumer that shows the same seat (`ai logs`, `ai routing`) reads the colour from the row
instead of keeping a copy of the palette; change an accent in `usage.py` and every surface
follows. Since 2026-09-21 a Codex row also carries `last_run` — the seat's newest physical
attempt from the run ledger (`ts`, `age_s`, `purpose`, `outcome`, `ok`, `ms`, `runs_24h`;
absent for a seat never launched here), which the table prints as `last run 58m ago ·
checker · 6s` — and the payload's top level carries `llm_runs_log` (and its first-day
alias `codex_runs_log`, the same path; a reader takes one, never both), the ledger's path
(`docs/codex.md` § "The run ledger"). The ledger also holds the Claude turns an external
caller files with `ccc record-run` (`provider: claude`); those never stamp a Codex row. `ccc quota -b` is unchanged: it prints the bare Claude account LABEL (`work`),
which is what shell wrappers feed to `CLAUDE_CONFIG_DIR` logic. The `codex seats …` footer
keeps naming SEAT LABELS (`default`/`private`/`de`) in its ranked ladder, because those are
the tokens `ccc set codex-order` takes; only its `next attempt` is a provider id and is
spelled like the rows.

`ccc ledger-relabel` is the one-shot history repair for sdsc reply judgements that were
formerly filed as `checker`: by default it lists the qualifying post-cutoff note-less rows;
`--apply` takes the ledger lock, writes `codex-runs.jsonl.bak`, and atomically relabels them
to `reply-2nd-opinion` with `relabelled_from: checker`. Tagged genuine checker rows and all
rows at or before the cutoff remain unchanged.

Every Codex seat appears as its own row — `codex-work` (the canonical team seat,
`~/.codex`, env-independent; id `codex`), `codex-priv` (`codex_home_private`) and one
`codex-<label>` per `codex_homes_extra` login — each with the account e-mail from its `auth.json` as identity
proof and its own rollout-refusal attribution. A seat whose path is already listed is
deduped away, so one billable identity is never counted twice. A seat on a `codex_seat_rota`
is BLOCKED for the weeks that belong to somebody else (`blocked_by="rota"`, the row carrying
a `rota` object with the week, the holder and when it is yours again). The footer names the seat delegation bills right now
(`best_codex_account`: an ELIGIBLE pin wins, holds/blocks exclude a seat first,
team-first otherwise); `codex-in-claude`'s `_codex_home()` and `codex-review.py` (via
`codex-in-claude.py home -j`) both follow that one
selector. The `data age` column shows how old each row's governing evidence is
(`marked <age>` for cooldown/hold rows — the age of the mark, not of quota data).

### The OpenCode Zen rows — `opencode-free` and `opencode-priv`

Two rungs for one binary, sharing nothing but the executable: the free one is
opened with `opencode -m opencode/<opencode_free_model>` and
costs nothing; the paid one meters a prepaid Zen wallet. Its command is plain `opencode`,
which runs whatever model `opencode` itself is configured to use and spends that wallet only
while the configured model is a Zen one. Each row ends with its command (`open: …`).

**Zen publishes no meter, and that is researched rather than assumed** (2026-09-19):
`/zen/v1/{usage,billing,account,me,credits,limits}` all 404, `/zen/go/v1/usage` exists but
answers `403 EntitlementError: OpenCode Go subscription required` to a pay-as-you-go key,
the docs state no rate limits for either tier, and upstream has four open requests for a
balance endpoint (anomalyco/opencode#10447, #10448, #16017, #44189). The prepaid balance
lives in the web console behind an interactive login. The only balance signal an API key
ever sees is the `Insufficient balance` error you get at $0.

So each row is metered by the only evidence that exists for it.

**`opencode-priv` — a wallet, not a period.** It is reconstructed from two halves: the
balance **you** read off the console and record with `ccc quota -C 15`, minus what this
machine has spent since that instant. Spend comes from opencode's own store
(`~/.local/share/opencode/opencode.db`, or `$CCC_OPENCODE_DB`), summed **per assistant
message** — never `session.cost`, which is a running total stamped with the session's LAST
model and LAST activity, so resuming an old conversation would move its whole history into
today and file it under whatever model spoke last. The all-time sum matches `opencode
stats` to the cent.

```
❔ opencode-priv unknown  0m  ███████░balance░░░░░░░░░25% —   ≈$15.00 of $20.00 left
                                                             — $15.00 read 14m ago
                                                             − $0.00 spent here since
```

Both halves are stated because the second is a **lower bound**: spend from another machine
is invisible here, and on the store this was built against it accounted for roughly half
the real burn. That is exactly why the anchor exists — the row starts from a number a human
read and only infers the delta. With no anchor it falls back to all-time local spend
against the top-up and says `≤` instead of `≈`. `opencode_credit_usd` is the top-up size
(the bar's denominator, `0` = no bar); there is no honest default, because Zen's own
`$5 → $20` is wallet auto-reload, not an allowance.

The row **has no renewal** — a wallet refills when money is added, never on a clock — so
its window is named `wallet`, is absent from `_RENEW_WINDOWS`, and the renew field shows
`—`. It stays `unknown` until the wallet is provably empty: headroom reconstructed from a
human reading plus an incomplete delta cannot *prove* anything, and `available` would be a
guess wearing a verdict's clothes. An empty wallet is a real block (`blocked_by="wallet"`).

**`opencode-free` — ask it.** The free tier has no meter either, but it can be
interrogated: `ccc quota -P` sends one free request and records whether Zen served it. A
success is the one thing in this oracle that makes an unmetered rung `available` — it is
not an inference, it is the provider doing the thing. A refusal is `blocked` in the
provider's own words.

The probe **streams** the CLI's output and stops at the first decisive line, because a
spent tier does not fail fast: `opencode run` enters its own retry schedule and sits there
(the answer arrives in ~4 s, but the process keeps going for minutes). It runs in a stable
scratch directory under the app home — opencode initialises its working directory as a
project, and in a fresh temp directory that init swallowed the whole timeout. A verdict
governs for `opencode_probe_ttl_sec` (1 h) and then ages to `unknown`: the free tier turns
over faster than a day.

**The refusal carries no reset a script can read.** The opencode TUI renders one
(`Free usage exceeded, subscribe to Go [retrying in 9h 53m attempt #1]`) but nothing
writes it to stdout, the logs or the store, and the HTTP API refuses free models outright
(`403 FreeTierError: free tier can only be used from within OpenCode`). Rather than invent
a plausible number, the row says so — and a countdown you read off the TUI is recorded the
same way any other observed deadline is:

```commands
ccc quota -P                                    # is the free tier up right now?
ccc quota -m opencode-free -u 35580 -R "free usage exceeded (TUI: 9h 53m)"
ccc quota -C 15                                 # the balance you just read in the console
```

**The hourly probe (2026-09-23, tp#392).** `ccc daemon --install` also writes and loads a
second LaunchAgent, `<prefix>.ccc-quota-probe` (the `launchd_label` minus its last
dot-segment — `com.example.claude-command-center` → `com.example.ccc-quota-probe`), which
runs `ccc quota -P` every 3600 s and NOT at load; `--uninstall` removes both. The probe asks
the model of the first `opencode-free` rung of the `cheap` ladder in `ai ladders -j` (the
LLM ladder registry; `AI_BIN` is written into the agent's environment when ccc finds
`ai.py` at install time) and falls back to `opencode_free_model` only when ai.py is
missing, fails or names no such rung — one model, one request, no fallback routing. Every
probe, an inconclusive one included, appends one run-ledger row (`provider: opencode`,
`seat: free`, `purpose: probe-opencode-free`), and while the agent's plist is installed the
free row carries `next_probe_at` and prints `next probe in N min`. Without that plist the time
comes from the last start that ccc-core's clock recorded, plus an hour
(`~/.local/state/ccc-core/tick/quota-test.json`, `started` in epoch seconds).

These rows are **visibility only**: no rung in `ai.py`'s ladder, no `_ORACLE_IDS` entry, no
TUI usage card.

### Monthly API credits — `claude_api_credits`

A Claude plan can grant API credits to a linked Console org every billing cycle (Max: to
the linked API org; Team: to the linked Console org). They pay for the Claude API
(Messages, Batches), the Console Playground, Managed Agents and the Agent SDK — including
`claude -p` run with a Console API key — but **not** interactive Claude Code or extra
usage, so they are a separate pot from the windows in the table. Pin each account's grant:

```toml
claude_api_credits = [
  "private=usd:200,day:26,from:2026-10-09",
  "work=usd:500,day:20,from:2026-10-20",
]
```

`usd` is the grant per cycle, `day` the day of month the cycle turns over (the current grant
expires and the next one lands; clamped in short months), `from` the optional first grant
(before it only the next grant is shown). Two optional display fields: `name:<word>`
(letters, digits, `_.-`, ≤ 24) replaces the account name on the `ccc quota` rows (e.g.
`name:api-team` → rows `api-team` and `api-team cap`), `label:<words>` (≤ 12 characters,
spaces allowed) replaces `API PROMO` on the TUI card's bar. A bad entry is skipped, never
the others.

**Measured balance — `balance_json:<path>`.** No API ccc could call exposes the balance,
but the Console billing page shows it, so a tool of your own that reads that page (in a
browser you are logged into) can write it to a JSON file, and ccc reads that file — no
browser, no network, no credentials in ccc. Add it to `claude_api_credit_spend` next to
(not instead of) the estimate source:

```toml
claude_api_credit_spend = [
  "work=balance_json:~/.local/state/console-balance/work.json",
  "work=admin_api:~/secrets/anthropic-admin.env",   # the fallback estimate
]
```

The file (schema 1; times as epoch seconds or ISO-8601, amounts in USD):

```json
{"schema": 1, "status": "ok", "error": "",
 "measured_at": 1793270400, "checked_at": 1793270400,
 "currency": "USD", "purchased_usd": 100.0,
 "promo": [{"remaining_usd": 498.03, "granted_usd": 500.0,
            "expires_at": "2026-11-22T00:00:00Z", "granted_at": "2026-10-19T13:43:08Z",
            "name": "API credit (Team)"}],
 "cap": {"spent_usd": 1.97, "limit_usd": 500.0, "resets_at": "2026-11-01T00:00:00Z"}}
```

`measured_at` is the last GOOD reading; a failed attempt keeps those figures and sets
`status` (e.g. `logged_out`) and `checked_at`. While the reading is under 3 hours old the
row shows the REAL remaining balance (summed over the unexpired promo rows), the real grant
and the real expiry and grant dates (UTC; the row that expires first) instead of the
configured cycle, labelled `measured`, never `est.`; a failed latest attempt is said
(`last read failed: logged_out`). `cloud_credit` (optional, `null` = none) is `{remaining_usd, granted_usd, expires_at,
measured_at}` of the one-time Claude Code cloud-session credit. `cap` is the org's monthly spend limit — a ceiling the
provider enforces, not money — and gets its own row ONLY when it binds first: `cap_binds`
is true when `limit − spent` is smaller than promo remaining + purchased balance (the cap
would stop the org before the money runs out); otherwise the money is the limit and the
cap row would say nothing. A missing, never-good or stale file
falls back to the estimate below, and the line says why (`no Console reading`,
`Console read failed: logged_out`, `Console reading 10h old`); a stale cap draws no row.

**Spend estimate — `claude_api_credit_spend`.** No API exposes the remaining balance, but the
spend since the grant landed can be read, so the grant minus that spend is shown as an
ESTIMATE (labelled `est.` / `≈` everywhere). One estimate source per account (plus, optionally,
the `balance_json` file above):

```toml
claude_api_credit_spend = [
  "work=admin_api:~/secrets/anthropic-admin.env",                 # org Admin API cost_report
  "private=runs_jsonl:~/.local/state/claude-apikey/runs.jsonl#anthropic-api-private",   # local run ledger, one key
]
```

- `admin_api[:<dotenv path>]` — the Console org's Admin API `cost_report`, with the org
  admin key `ANTHROPIC_ADMIN_API_KEY` read from that dotenv file (or the environment when no
  path is given). It counts **completed UTC days only** (today's spend lands tomorrow) and
  everything the org spent, which may be invoiced instead of paid from the grant. It is a
  network call, so it never runs inside a report: `ccc claude-usage` (spawned by the TUI and
  the daemon) refreshes it at most every 30 minutes, `ccc quota -r` forces it, and the
  result is cached in `api_credit_spend.json` (a failed fetch is recorded there and keeps
  the last good figure for the same grant). The key is never written anywhere.
- `runs_jsonl:<path>` — the `cost_usd` sum of a local ledger (one JSON object per line with
  `ts` and `cost_usd`) since the grant date: what THIS machine spent, a lower bound, labelled
  "this machine only". `runs_jsonl:<path>#<item>` (split on the last `#`; an empty item
  skips the entry) counts only rows whose `item` field equals `<item>`, for a ledger
  shared by several API keys. Read on every report (memoised on the file's identity).

The report draws one row per grant in the table's own columns — `api est.` (or `api`
without an estimate) in the state column, the spend figure's age, one bar across the
session + week columns (spent ÷ grant, embossed `API PROMO ≈`), the grant's expiry in the renew
column, then the detail:

```
  API credits (Claude API, Console, Agent SDK — not interactive Claude Code):
     claude-priv (cpriv)   api est.   12m      ░░░░░░API PROMO ≈░░░░░░░0% renew 9d 6h    ≈$199.99 of $200 left (est.) · $0.01 spent since 9.10. (run ledger, this machine only) · expires 26.10. (in 10d), next grant then
     claude-work (cwork)   api        —        ░░░░░░░░░░API n/a░░░░░░░░░░ renew 3d 5h    $500/cycle · granted 16.10. · expires 20.10. (in 4d), next grant then · balance: n/a
```

With a fresh measured balance the row reads `api` in the state column, the bar is embossed
`API PROMO` without the `≈` (used ÷ grant), the age column is the reading's age and the detail reads
`$185.88 of $200 left (Console, measured 12m ago) · granted 23.10. · expires 26.11. (in 28d)
· purchased $0`; a reading whose `cap` binds first adds a row `<name> cap` (`api cap`, bar `API cap` =
spent ÷ limit, the renew column its reset, detail `$153.89 of $500 monthly spend limit
(Console, measured 12m ago) · resets 1.11. (in 3d) · a usage ceiling, not a balance`).
A reading with a `cloud_credit` adds a row `<name> cloud` (`api cloud`, bar `CLOUD` = used ÷
granted, the renew column its expiry, detail `$118.40 of $250 left (claude.ai, measured 12m
ago) · expires 5.11. (in 7d) · one-time Claude Code cloud-session credit`) before the cap
row; the credit has its own freshness (its `measured_at`, same 9 h rule) and drops out
when expired.

Without a spend source the bar reads `API n/a` with no percentage (a `0%` would claim an
untouched grant) and the line ends `balance: n/a`; a configured source with nothing for
the current grant yet says `spend not read yet (`ccc quota -r`)`. `-j` carries the same
facts as a top-level `api_credits` list (`id`, `account`, `usd_per_cycle`, `cycle_day`,
`granted_on`, `expires_on`, `next_grant_on`, `balance_usd: null`, `balance_source: "n/a"`,
`source: "config"`, `display`, `command`, and with a spend source `est_spent_usd`,
`est_left_usd`, `est_used_pct`, `spend_source`, `spend_scope` (`org`/`machine`),
`spend_at`, `spend_pending`, `spend_error`; `name`, `label`; with a `balance_json` source
`balance_usd`, `balance_grant_usd`, `balance_used_pct`, `balance_source: "measured"`,
`balance_at`, `balance_age_sec`, `balance_rows`, `purchased_usd`, `balance_error`,
`balance_note`, `balance_state`, `balance_status`, `balance_hint`, `cap_spent_usd`, `cap_limit_usd`, `cap_used_pct`, `cap_resets_on`,
`cap_room_usd`, `cap_binds`, and with a fresh `cloud_credit` `cloud_left_usd`,
`cloud_granted_usd`, `cloud_used_pct`, `cloud_expires_on`, `cloud_at`, `cloud_age_sec`;
additive, schema still v2, absent when nothing is configured). `balance_usd` is `null`
unless a fresh measured reading exists: an estimate is not a balance. They are not
provider rows: no verdict, ranking or ladder reads them.

**Unusable balance reading.** With a `balance_json` source configured, `balance_state`
classifies the file: `missing` (no or unreadable file, or no good reading and no failure),
`logged_out` (no usable reading, writer status `logged_out` or `wrong_account`),
`read_failed` (no usable reading, any other failure), `stale` (older than 9 h, status `ok`),
`no_promo` (fresh, no active promo row), `measured_failing` (fresh measured figure, but the
latest attempt failed) and `measured`. "No usable reading" means no `measured_at` or one older
than 9 h. `balance_status` and `balance_hint` carry the writer's `status` and `error` strings
whenever a file was read. For `missing`, `logged_out`, `read_failed` and `stale` the estimate
is never shown as if it were the balance:

- **API PROMO card**: one warning line `<label>: <word> · <age> old` replaces the bar, with
  the words `logged out`, `wrong account`, `read failed`, `stale` or `no Console reading`
  (no age part for the last); a reading that never succeeded ends `· no data`. No `$`, no `%`,
  no bar. The writer's hint follows as a grey line. A `measured_failing` or `no_promo` row
  keeps its figure and adds a grey `Console <status>` line.
- **`ccc quota`**: the state column reads `logged out`, `wrong acct`, `read fail`, `stale` or
  `no reading`, no bar is drawn, the renew column is `—` (the configured expiry is as untrusted
  as the estimate), the age column is the reading's age, and the detail leads with the state
  and ends in `estimate only: …` followed by the spend estimate.

### The Muse Code row — `muse`

One rung for Meta's Muse Code CLI (`muse`; the name is the command, so the row carries no
alias), painted in Meta-magenta (`usage._MUSE_ACCENT`). Muse publishes no account meter,
but — unlike Zen — it **writes down everything the estimate needs, on this machine**
(researched 2026-09-20 on muse 1.3.0):

- every model step is a `runtime.session` record in that session's `session.jsonl`
  (`~/.local/share/muse/sessions/<yyyy>/<mm>/<dd>/<id>/`, or `$CCC_MUSE_DATA`) whose
  `event.kind == "model_completed"` carries the provider's own token counts and the model
  that answered (`input_tokens`, `cached_tokens` — a **subset** of input, the OpenAI shape;
  muse's own `/usage` panel confirms it: `Total` is Input + Output — `output_tokens`,
  `reasoning_tokens`);
- the provider's price list is cached verbatim by muse in `model-catalog/*.json`
  (`rows[].cost = {input, output, cached}`, USD per million tokens; the contributor model
  `muse-spark-1.3-contributor` is $0.10 / $0.20 / $0.002, the full-price
  `muse-spark-1.3` $1.25 / $4.25 / $0.15). `usage._MUSE_FALLBACK_PRICES` carries that
  catalog as of 2026-09-20 for a machine whose muse has never fetched one; the cached
  catalog wins row by row.

So the row's figure **is muse's own `Cost (USD, est.)`** — `(input − cached)·p_in +
cached·p_cached + output·p_out` per step — summed over **every** session log on this
machine and measured against `muse_budget_usd` (default `$20`, `0` = no bar):

```
✅ muse  available  0m  ░░░░░░░░░budget░░░░░░░░░░0% —  $0.01 of $20.00 spent here (est.) — 98k in / 2k out over 5 steps in 7 sessions · muse-spark-1.3-contributor
```

Two things the sum does that muse's per-session panel does not: it **includes the hidden
child sessions** (the memory/skill "reminder" agents muse spawns beside a turn log their
own steps under `<session>/subagent/<id>/session.jsonl`; the panel says `Subagents: none`,
the bill does not), and it spans sessions. Its limits are the panel's own: list prices
(`est.`), this machine only (`here` — a session on another machine or one run with
`--no-session-log` leaves nothing to count), and a step whose model no price list names
is counted in tokens and **named in the reason** (`unpriced steps NOT in the sum: …`),
never priced as free.

The verdict rules differ from the Zen wallet's on purpose. A fresh reading under the cap
is **`available`**: the meter is the provider's own counts at the provider's own prices,
complete for this machine, and the only thing the user supplies is the line to measure
them against — where half the Zen wallet's burn is invisible and it must stay `unknown`.
Reaching the cap **blocks as local policy** (`blocked_by="budget"`, no reset: nothing
renews a budget but a bigger number, so the window is named `budget`, is absent from
`_RENEW_WINDOWS`, and the renew field shows `—`); 90 % is `risky`; a reading older than a
day is `unknown`. A recorded refusal (`ccc quota -m muse -u …`) outranks the meter and the
measured bar still rides along behind it.

The walk is **incremental**: session logs are append-only, so a log whose `(size, mtime)`
match the cache (`muse_usage.json` under the app home) is not reopened, and only lines
carrying `"model_completed"` are ever JSON-decoded — a log is dominated by ~100 KB
instruction records. What is cached per log is its token tally **per model**, never a
dollar figure, so a catalog update re-prices history without re-reading it. Re-walked at
most every `muse_usage_refresh_sec` (900 s). Like the Zen rows, this one is **visibility
only**: no ladder rung, no `_ORACLE_IDS` entry, no TUI usage card.

### `renew` — by when must I spend this?

The field after the bars answers the question a percentage cannot: **when does this
allowance come back, and therefore by when is it use-it-or-lose-it?** `renew 2d 12h`.
Every row has it, and a row with nothing to renew says `—` rather than guessing.

It states the row's **longest** horizon (`_RENEW_WINDOWS`: credits, seven_day and
Antigravity's two weeks) and deliberately never the 5-hour session window, which renews
several times a day and is not something anyone plans around. A row with no renewing
window but a known deadline — a recorded 429, a hold, a rota week, the free tier's
refusal — shows that instead, because it is the same question: when does this rung come
back?

**The colour marks an opportunity, not a countdown.** Red under a day, orange under two,
green beyond — but only where there is allowance left to lose. A `blocked` row, or one
past `quota._RISKY_PCT` (90 %, this module's own "nearly spent" line), keeps the same date
in plain text. Shouting about a quota you have already used is noise: waiting is all you
can do with it, and the colour is needed by the rows that really do have something about
to expire.

It **replaced** the old `unblocks` field rather than joining it — the table is two columns
narrower than before. That is possible because the two were usually the same fact: a
window that blocks by being full unblocks exactly when it renews. What is left over is
kept: a deadline more than an hour from the renewal (a recorded 429, an administrative
hold, a rota week) is stated in the detail column as `unblocks in 15m`, and a SECOND
allowance on the same row (a window with no bar slot) carries its own `(renew 5d 2h)`
beside its percentage, because one field cannot speak for two deadlines.

### The two usage bars

Every row draws a **session** and a **week** bar, with the percentage embossed inside the
bar the way the TUI cards emboss their reset time — that is what lets two bar columns sit
beside the text ones instead of needing a number column after each (`usage.ansi_bar`, next
to the cards' own `usage._bar`).

Each provider fills the two slots from its own windows (`quota.BAR_SLOTS`): Claude and
Codex from `five_hour` / `seven_day`, Antigravity from `gemini_week`. A provider whose kind
is in `quota.BAR_SPAN_KINDS` has **one** allowance rather than two and gets a single bar
across both columns — that is Copilot, whose budget is a month, the Zen wallet (`balance`)
and Muse Code's spending cap (`budget`); squeezing a month into the
"week" cell and leaving "session" blank would describe a provider with two horizons when it
has one. A slot with no window of its own draws an empty bar reading `0%`, not a dash: both
say "nothing measured here", but the bar keeps the column's shape. The one exception is a
kind that declares itself UNMETERED (`quota.BAR_SPAN_EMPTY` — an OpenCode row with nothing
measured): there the bar is centred on `unmetered` and drops the percentage, because `0%`
would claim a measurement that was never possible, which is the opposite of "nothing is
published".

**Each bar names its own period.** A percentage is a fraction of an unnamed thing until it
does: the spanning bars carry `monthly` (Copilot) or `weekly` (Antigravity) centred in
them, and the two-column rows take the words from their headings instead. When a window is
actually FULL the bar takes the whole width and turns red, because a row at 100 % has
nothing left to compare against and the shape then says only "full". It no longer states
its own reset: the `renew` field below does that for every row, and a deadline printed in
two places on the widest row in the table is one place too many.

**The fill scale is the oracle's, not the cards'.** The cards go orange at 66 % and red at
86 % — an at-a-glance health light. Here a colour that disagrees with the verdict in the
next column is a bug: a seat at 97 % is `available`, so painting it the same red as an
exhausted one says "stop" about a rung the table says to use. So `usage.cli_fill_for_pct`
is green below `quota._RISKY_PCT` (90 %), orange while risky, and **red only once the
window is actually full** (100 %). A test pins the two thresholds to quota's own.

A window drawn as a bar is **not** repeated in the textual `windows` column, so each figure
appears once; what has no slot (Antigravity's second bucket) still shows
there. A stale figure keeps its bar but loses its colour — it is the last thing measured,
not a live reading. The `state` column is painted too: green for `available`, red for
`blocked`/`disabled`, and deliberately unpainted for `unknown`, which is the fail-open
state — colouring it like a block would advertise the exact conclusion the oracle refuses
to draw from a measurement failure.

The provider name is painted in the **same accent as its TUI usage card** — gold for the
private Claude seat, blue for the work one, green Codex, violet Copilot, olive
Antigravity — and `ai routing` paints its rungs from the same values, so one provider reads
as one colour across all three surfaces. The `state` column is painted too: green for
`available`, red for `blocked`/`disabled`, and deliberately unpainted for `unknown`.

Header and rows are built from the same widths (the mark cell padded to a known
`_MARK_WIDTH`, then the name padded to the measured column), so the headings cannot drift
off their columns. Colour is emitted only on a TTY without `NO_COLOR`; `-B/--no-bars` drops
the bar columns entirely and restores the plain `windows` listing.

### Google Antigravity — two rungs, `agy` and `agy-gpt`

One account, **two independent weekly allowances**, and which one a call spends is decided
by nothing but `--model`:

| row | bucket | models | spent by |
| :-------- | :-------------- | :---------------------------------- | :---------------------- |
| `agy`     | `gemini_week`   | Gemini Flash, Gemini Pro            | `agy` (the CLI default) |
| `agy-gpt` | `claudegpt_week`| Claude Opus, Claude Sonnet, GPT-OSS | `agy-gpt` (shell alias) |

They are **two rows, not one provider with two windows**, because the budgets are
exhausted independently: each is blocked only by its own bucket, a refusal is recorded
against the bucket that refused, and an empty Claude/GPT week cannot take the Gemini rung
down with it. Neither has a session window, so each fills only the report's week slot. The
wire ids follow the seat convention — `agy` and `agy:gpt`, spelled `agy` / `agy-gpt` for
humans, joined by `display_id` / `canonical_id` like every other seat.

Both come from the same cached meter: the CLI's own `/usage` command
(`agy -p /usage --output-format json`), which costs **nothing** — it answers from the
account's quota service, `num_turns: 0`, `total_tokens: 0` — so it is cheap enough to poll.
Off by default (`agy_usage`, an INERT key like `copilot_usage`); turn it on and the daemon
refreshes it on `agy_usage_refresh_sec` (900 s idle / 300 s while a job works), `ccc quota
-r` forces it, and the binary is resolved through the `agy` entry in `external_deps.py`
(`AGY_BIN` overrides `$PATH`). A missing binary, a timeout or an unparseable answer leaves
the previous cache standing and the rows age out to `unknown` — never to `blocked`.

#### What a model costs

**Antigravity publishes no per-model multiplier.** Its own `/usage` text says only that
"quota is consumed proportionally to the cost of the tokens", and Google's plan
announcements say the Flash and Pro models share one limit "drawn down as per API
pricing". The CLI receives the figure — its protobufs carry a `QuotaCostMetric` with a
`GetCost` — but never surfaces it, and nothing in the binary holds a table. So the numbers
below were **measured**, one identical trivial prompt per model, 2026-09-18 on this
account, by reading `/usage` before and after:

| model | bucket | % of week / call | % per 1k tokens | trivial calls/week |
| :------------------------- | :------ | ---: | -----: | ---: |
| `gpt-oss-120b-medium`      | 3p      | 0.078 | 0.0045 | ~1280 |
| `gemini-3.8-flash-low`     | gemini  | 0.584 | 0.0301 |  ~171 |
| `gemini-3.8-flash-medium`  | gemini  | 0.646 | 0.0326 |  ~155 |
| `gemini-3.8-flash-high`    | gemini  | 0.656 | 0.0330 |  ~152 |
| `gemini-3.6-flash-low`     | gemini  | 0.716 | 0.0336 |  ~140 |
| `gemini-3.1-pro-low`       | gemini  | 1.709 | 0.0856 |   ~59 |
| `claude-sonnet-4-6`        | 3p      | 4.089 | ~0.19  |   ~24 |
| `claude-opus-4-6-thinking` | 3p      | 6.824 | ~0.31  |   ~15 |

Two things the table settles:

- **The `-low` / `-medium` / `-high` suffix is reasoning effort, not a price tier.** Across
  the three 3.8-Flash variants the per-token rate barely moves (0.0301 → 0.0330); what
  grows is the token count, from 0 thinking tokens at `low` to 491 at `high`. Paying for
  effort means paying for more tokens at the same rate.
- **The model family is the real lever.** `gemini-3.1-pro-low` costs 2.8x a 3.8-Flash per
  token, and `gpt-oss-120b-medium` is another ~7x cheaper again — which is exactly why the
  message ladder leads with it.

The per-call column assumes this harness's ~20 k-token system prompt and a one-word
answer; a real session with a long context costs proportionally more. The **% per 1k
tokens** column is the transferable one.

The table is also kept as a runnable script, `agy-consts.py`, beside `ai.py` in whichever
toolbox owns your ladder — run it for the same figures with their measurement date
attached, `-a` to also list models Antigravity has added since (unpriced rather than
guessed), `-j` for JSON.

### Four states, and why the distinction matters

| state | meaning | effect on a caller's ladder |
| :--------- | :------------------------------------------------------ | :-------------------------- |
| `available` | headroom proven by fresh, authoritative data | use it |
| `blocked` | a window at 100 %, or an unexpired provider rejection | skip it |
| `unknown` | no data, stale data, or a *guessed* denominator | **still try it** |
| `disabled` | a capability fact with no reset (retired Gemini tier) | skip it, permanently |

`unknown` is deliberately not `blocked`. Refusing to try a provider because we failed to
*measure* it would silently delete a working rung — a worse failure than one wasted
attempt. Callers fail open.

### Windows are never collapsed

A provider can be at 100 % on its 5-hour window and 49 % on its weekly one. A single
`used_pct` would render that as healthy and send the caller straight into a rejection, so
each provider carries a `windows` map, a `blocked_by` naming the window that blocks, and a
`resets_at` taken from *that* window.

### Hard exhaustion ≠ routing risk

`routing._EXHAUSTED_PCT` (90 %) deprioritizes an account because a long job launched there
might die mid-run. Reusing it here would throw away a tenth of a paid subscription, so
this module reports `risky` separately; only `blocked` (≥ 100 %, or a rejection) removes a
rung.

### A blocked row still carries what the meter measured

The cooldown store decides the **verdict** — that is its whole job — but not what the row
knows. Every resolver measures FIRST and passes its windows into the blocked row, so a
seat rejected by an observed 429 still reports the meter beside it. Before this, `ccc
quota` drew empty `0 %` bars for an account whose weekly window the TUI card next to it
showed at 100 %, and a JSON consumer reading a blocked row could not see the figures at
all. The verdict fields are untouched: `blocked_by` stays `observed-rejection` / `hold`
and `resets_at` stays the entry's deadline, because a rejection is not a meter reading.

The same separation runs through Copilot: its credit window is now built from whatever
snapshot exists — including one whose denominator is a configured guess, or a stale one —
while the rule that only a *live-entitlement* denominator may establish exhaustion is
unchanged. Showing a figure and letting it decide are two different things.

### The cooldown store

`cooldowns.json` records authoritative rejections — HTTP status, quota marker, scope,
`observed_at`, and an absolute `blocked_until` taken from the provider's own `Retry-After`.
It is *retry suppression*, not a billing calendar. The whole read-merge-write runs under
one `flock` (atomic replacement alone prevents corruption but not lost updates), and
entries apply by `observed_at` so a slow process's stale 429 cannot overwrite a later
success.

Two entry kinds share the store. `observed` (the default) is a provider's own
rejection; `hold` (`-H`, deadline via `-U`, EXCLUSIVE — blocked while `now < STAMP`)
is an administrative reservation ("leave the team seat alone until the weekly reset").
An unexpired hold outranks every observed write regardless of timestamps, a success
never lifts it (`-O` exists precisely so success-path clears cannot), and only expiry
or an explicit `-c` removes it. An `observed` entry whose scope is exactly `quota` is
SUPERSEDED (without being deleted) by the seat's own newer, unblocked, well-formed and
`available` usage reading — the 2026-09-14 fix for a three-day-old refusal that outlived
every measurement contradicting it; a hold and the auth/entitlement scopes are never
superseded. `scope` tags why a block exists — `ai.py` records
Claude auth/billing failures with `scope=auth`, and its all-blocked safety valve
refuses to restore auth-scoped rungs (an unpaid seat rejects every attempt until a
human acts). Expiry is filtered on READ, so concurrent invocations racing an expired
entry can each probe once before the first failure re-records — accepted; they
converge via `observed_at` ordering.

## The voice-bridge JSON CLI — `ccc sessions | inspect | send | answer | delivery | events | sent`

Machine-facing commands (no TUI key) that the mac-voice Claude bridge (my-stt-tts
`claude_sessions.py` / `attention.py`) and other agents drive to list, read, message and
answer live Claude Code sessions. Code: `command_center/bridge_cli.py` and the
`bridge_{json,target,inspect,send,answer,close,lineage,aims,delivery,events,store}.py` modules beside it.

```commands
ccc sessions -j                                    # every live session of every account
ccc inspect -s <session-id> -j                     # state, last reply/prompt, pending decision
ccc inspect -s <session-id> -N -j                  # the same without the voice-brief LLM summary
printf '%s\n' <id> <id> | ccc inspect -b -N -j     # … of up to 200 sessions in one start (JSON Lines)
echo 'run the tests' | ccc send -s <session-id> -j # type a message into the session's tab
echo '{"decision_id": "…", "answers": [{"question_index": 0, "option_indices": [1]}]}' \
  | ccc answer -s <session-id> -j                  # answer its AskUserQuestion picker
ccc close -s <session-id> -j                       # close an IDLE session (decide's close)
ccc close -s <session-id> -A <agent> -j            # … a session bound to staff agent <agent>
ccc close -s <session-id> -d -j                    # … and mark it done (decide's d)
ccc lineage -s <session-id> -j                     # its continue-session predecessors
ccc user-aims -j -d 400                            # every session's hand-set AIM + done flag
ccc user-aims -j -s <session-id> -s <session-id>   # … of just these sessions
ccc delivery -i <delivery-id> -j                   # follow one send up
ccc events -a 0 -l 200 -j                          # the problem stream after a cursor
ccc sent -s <session-id> -a 2026-11-16T15:00:00Z -j   # what ccc typed into it
```

### The envelope

With `-j/--json`, stdout carries exactly one JSON line (`ccc inspect -b` prints several, see
there); logs go to stderr only:

```json
{"schema_version": 1, "ok": true, "data": {}, "error": null}
{"schema_version": 1, "ok": false, "data": null, "error": {"code": "not_running", "message": "session … is not running"}}
```

| Exit | Meaning                                                    |
| :--- | :--------------------------------------------------------- |
| `0`  | ok                                                         |
| `1`  | refused or failed — `error.code` says why                  |
| `2`  | usage (bad argument, unknown input field, stdin not given) |
| `3`  | internal (`error.code` `internal`; traceback on stderr)    |

Times are ISO-8601 UTC (`2026-10-09T12:00:00Z`). Unknown input — an argument or a JSON field —
is a usage error; with `-j` even an argv error comes back as an envelope. A command that
already acted (a delivery exists) and did not succeed returns `ok: false` WITH its `data`, so
the caller can follow the delivery up. Without `-j` the data is printed as indented JSON and a
refusal as one `❌ <code>: <message>` line on stderr; the exit codes are the same. Message text
travels on stdin only, never in argv (readable by every `ps`).

### `ccc sessions` (`-j/--json`)

Lists the live interactive and background Claude Code sessions of every configured account.
Live means what `ccc inspect` calls `live`: an alive registry entry (a running process). A
background job that only `claude agents --json` still lists — no running worker, no pid,
e.g. a stale `blocked` job — is not live and not listed (tp#1857); `claude agents --json`
only supplies the status of listed sessions. It is asked only when the registry leaves a doubt
about one of them: a kind other than `interactive`, a status that is missing or not exactly
`busy`, `shell`, `idle` or `waiting`, a missing kind, no single account, or several running
processes with one id. Otherwise the registry's words are used and no `claude` process starts.
Headless `claude -p` runs (registry `entrypoint` `sdk-cli`) are never listed. The listing asks
`ps` only for the listed pids and iTerm for its tabs only while an iTerm2 process exists.
`data.sessions[]`:

| Field                  | Meaning                                                                                            |
| :--------------------- | :------------------------------------------------------------------------------------------------- |
| `session_id`           | the Claude session id                                                                              |
| `name` / `name_origin` | the memorable canonical name and where it came from (`llm` / `fallback` / `manual` / `manual-tab`) |
| `display_name`         | what to call it: a staff session's agent `tab_name`, else its AIM (`fix decide: tp#7`), else `name`|
| `staff_agent`          | the staff agent id the session adopted (`staff adopt`), else null                                  |
| `account`              | the account label of the session's config dir                                                      |
| `account_conflict`     | the id is live under two accounts at once (never messaged)                                         |
| `pid`                  | the claude process                                                                                 |
| `kind`                 | `interactive` or `background` (background: listed and read, never messaged)                        |
| `status` / `status_at` | `busy` / `idle` / `waiting` / `blocked` / `unknown` (a `shell` with no open turn = idle, else busy) |
| `raw_status`           | the raw word `status` was mapped from (the CLI's view if asked, else the registry's; null if none) |
| `aim_short`            | the short AIM label                                                                                |
| `done`                 | ccc's own DONE flag (`ccc mark-done`), `false` without a ccc row                                   |
| `tab.iterm_session_id` | the iTerm session of the tab (null for a background job)                                           |
| `tab.validated`        | the registry pid's controlling tty is the tab's tty                                                |
| `thread_id`            | the thread: the session's handoff chain's root session id (its own id when never handed over)      |
| `peer_name`            | the name Claude Code gave the process (registry `name`, e.g. `repo-ab`), null when unknown         |
| `user_aim`             | the hand-set AIM (first line, ≤ 200 chars; the rule below), null when none                         |
| `aims_n`               | the number of the thread's real AIM changes (`ccc aim-history -t`), a cheap change signal          |
| `user_aim_by`          | the `user_aim` row's `set_by`: `user` / `launch` / `relay` / null (unstamped or pre-history)       |
| `user_aim_tier`        | `user` (`user`/`launch` row) / `unstamped` (`relay`/NULL row, or a pre-history AIM) / null         |
| `user_aim_at`          | ISO-8601 UTC the `user_aim` row was written, null when unknown (a pre-history AIM)                 |
| `agents`               | optional, `-j` only: the session's running background subagents (below)                            |

The thread id (tp#1989) is `sessions.thread_id`, which `continue-session accept` copies from
the source onto the successor (a failed or never-accepted draft keeps none); without it the
root is found by the `ccc lineage` walk, so relays from before the column need no backfill.
`thread_id`, `user_aim`, `aims_n` and the three `user_aim_*` fields come from one batched read
per call; a failed read leaves all of them null. A session ccc never saw is its own thread
(`aims_n` 0, `user_aim` and the `user_aim_*` fields null).

**The hand-set AIM** (tp#1991, `aimprov.hand_set_aim`; also `ccc lineage -j`
`data.thread.user_aim` and the peer name): the newest `aim_history` row stamped `user` or
`launch` (tier `user`); else the newest row stamped `relay` or unstamped (tier `unstamped`);
else, for a session with no rows at all, its current AIM (tier `unstamped`, `by` and `at`
null); else null. A `tool` row never names a session, however new. A relay successor's
`/aim (1)` anchor (its first row, the copy of the source's first row) is skipped when later
rows exist, so the root's first AIM never beats the successor's own. This is the naming rule;
the handover rule (what a successor starts with) stays `Store.latest_user_aim`.

`agents` lists the subagents the session launched in the background that still run, in launch
order, at most 20. "Running" is the in-flight definition: an `async_launched` agent launch
with no later `<task-notification>` naming it and no successful `TaskStop` on it (last 32 MB of
the transcript). Foreground Agent calls, Bash tasks and keep-warm timers are not listed. Each
entry: `id` (the agent id), `description`, `agent_type` (both from the agent's `meta.json`,
else the launch input, else `""`), `state` (always `"running"`), `started_at` (the launch
record's time, ISO-8601 UTC `YYYY-MM-DDTHH:MM:SSZ`, or null) and `tp_id` (the int of the
first line-start `[tp-item: N]` marker in the launch prompt, or null). Metadata only, never
transcript text. The key is **omitted** when the inventory is unknown (no or unreadable
transcript, a malformed record, a scan skipped by the 150 ms per-call budget, any error)
and is `[]` when the scan ran and nothing runs. Results are cached per transcript in the
store (`subagent_scan`); plain `ccc sessions` never scans.

`ccc name -s ID "x y"` (`-s/--session`, `-R/--reset`, `-j/--json`) shows or sets a
hand-set name (ccc generates none, tp#1808); `-R` drops a hand-set name (e.g.
`ccc name -s 1a2b -R`); data `{session_id, name, name_origin, changed,
rename_command}`; codes `name_taken`, `invalid_name`, `not_found`, `ambiguous_session`,
`usage` (`-R` with a name).

### `ccc inspect` (`-s/--session ID` or `-b/--batch`, `-N/--no-llm`, `-j/--json`)

Reads the session's transcript. `data`:

| Field         | Meaning                                                                 |
| :------------ | :---------------------------------------------------------------------- |
| `state`       | the live registry status while running, else the transcript's own state |
| `live`        | the session's process is alive                                          |
| `last_reply`  | the last assistant reply, ≤ 1500 characters, tail kept                  |
| `last_prompt` | the last user prompt, ≤ 500 characters, head kept                       |
| `decision`    | the pending decision or `null` (below)                                  |
| `cwd`         | the session's working directory (`null` when unknown)                   |
| `config_dir`  | the resolved Claude account config dir (`null` = account unknown)       |
| `account`     | that dir's configured account label, as in `ccc sessions -j`            |
| `actions`     | every `You [kind]: …` line of the current turn's to-do list (below)     |
| `brief`       | the pending picker's `**Decision brief**` block, or `null` (below)      |
| `turn_active` | the transcript says a main-chain turn is open (below)                   |
| `raw_status`  | the registry's word before the `state` mapping, `null` when not live    |

`decision = {decision_id, source, questions: [{text, multi_select, options: [{label,
consequence}]}], recommendation, recommendation_reason, context: {aim, ticket,
recent_summary}}`. `source` is `ask_user_question` (a pending picker) or `todo_line` (only
while idle: the `You [decision]:` lines of the last reply's `## To-do list`, numbered (`1.` or
`1)`), bulleted (`-`/`*`) or bare, backticked or not (the prefixes `actions[]` reads); options
from `a)/b)` markers, numbered markers (`A (1, recommended), B (2), or C (3)`, labels after
the stem's last `:`) or an "X or Y" split, the recommendation from a `(Recommended)` /
`(N, recommended)` marker or an "I recommend" sentence). `decision_id` is a sha256 over the anchor and the questions — pass it
to `ccc answer`. `recent_summary` (≤ 800 characters) comes from the ccc LLM purpose
`voice-brief` (10 s budget, cached per transcript size); `-N`, no router or a failed call fall
back to the first three sentences of the last reply. Codes: `unknown_session`,
`transcript_missing`, `transcript_unknown`.

The last seven fields are additive (`schema_version` stays 1); absent values are `null` or
`[]`, never an error.

- `actions[] = {kind, text, tp_id, brief_ref, brief}` — one per `You [kind]: text` line
  (numbered, bulleted or bare) of the last `## To-do list` of the current turn's reply,
  `### tp#N …` group headings included. `kind` is the bracket's content lower-cased
  (`decision`, `sudo`, `login`, `ui`, `secret`, `ui|login` …); `text` is the rest of the line
  without its `(brief D<n>)` marker (kept in `(brief D1) (tp#12/Q3)`, `(brief D1, tp#12/Q3)`
  and `(tp#12/Q3, brief D1)`, where a question id ends the line with it); `tp_id` the first
  `tp#N` on the line, else the one of its group heading; `brief_ref` the `D<n>` of that marker
  and `brief` the matching
  `**D<n> …**` entry of the reply's `## Decision briefs` section. `actions` is filled in
  every state — act on it only while `state` is `idle`.
- `brief` — for a pending AskUserQuestion: the LAST block that opens with the line
  `**Decision brief**` in the assistant text written since the previous tool result,
  i.e. right before the call. The block runs over its labelled lines (`Background:`,
  `Building:`, `Fit:`, `Recommendation:`) up to a heading, another bold title line or a
  blank line not followed by a labelled line.
- `turn_active` — `true` while the transcript shows a main-chain turn in progress (a prompt,
  tool call or a `<task-notification>` user record opened it and no end-of-turn marker
  closed it) or a pending picker; `false` once the turn ended. Read from the transcript
  alone, whatever the registry says: `state` keeps the registry word, so an idle session
  that holds a background task (a staff wait, a keep-warm timer) reads `state: busy`,
  `turn_active: false`. `null` only when it cannot be told (never for a parsed transcript).
- `raw_status` — the registry's word before it is mapped to `state` (`shell`, `busy`,
  `idle`, …), `null` when the session is not live. Diagnostics only.

Every `brief` (top-level and per action) is raw markdown, at most 4000 characters, head kept
(cut with `…`). A `todo_line` decision's question text drops the `(brief D<n>)` marker too.

**Many sessions in one start**: `ccc inspect -b -N -j` reads full session ids from stdin to its
end, one per line (1 to 200; a repeated id counts once, blank lines are ignored), and prints
JSON Lines, each flushed at once:

```json
{"batch": 1, "n": 2}
{"begin": "<id 1>"}
{"id": "<id 1>", "envelope": {"schema_version": 1, "ok": true, "data": {}, "error": null}}
{"begin": "<id 2>"}
{"id": "<id 2>", "envelope": {"schema_version": 1, "ok": false, "data": null, "error": {"code": "transcript_missing", "message": "…"}}}
{"end": 2}
```

`batch` is the version of the format. The ids come in input order. `begin` is printed directly
before the session's registry entry, store row and transcript are read, and the envelope is the
one `ccc inspect -s <id> -N -j` would print at that moment, so an error stays with its session.
An envelope above 4 MiB is replaced by the error `too_large`. The exit code is 0 once `end` is
out, whatever the envelopes say; output without `end` is incomplete. ccc sets no time limit: a
caller that wants one per session measures from `begin`. Usage errors (exit 2, one plain
envelope, nothing read): `-b` with `-s`, without `-N` (a batch never calls a model) or without
`-j`, no id, more than 200, `invalid_session`, `stdin_required`. A ccc without `-b` answers with
its usage error for the missing `-s/--session`.

### `ccc send` (`-s/--session ID`, `-j/--json`)

Message on stdin: ≤ 4000 characters, no control characters except newline and tab (ESC, NUL
and CR are rejected). Inside a per-tab lock and right before the first byte the target is
revalidated: live, interactive, one account, the tab's tty is the registry pid's, the tab's
foreground job is that claude, no pending picker. `idle` expects a `user` record, `busy` a
`queue-operation/enqueue`; `waiting`, `blocked` and background sessions are refused. The text
is typed through the iTerm2 Python API (AppleScript fallback) and matched against records
appended after the anchor (normalised-text sha256, FIFO — no marker is added to the text).
Never retried.

The last check before the first byte, still inside the lock, is the **typing guard**: the
command refuses with `user_active` (exit 1, nothing typed, no delivery row) while iTerm2 is
the frontmost app AND a physical key was pressed in the last `bridge_typing_guard_sec`
seconds (config, default 30, clamped 0..600; 0 turns the guard off) AND the target is the
focused session of iTerm's key window. The probes are read-only and run cheapest first:
`lsappinfo` for the frontmost app (no Apple event), CoreGraphics
`CGEventSourceSecondsSinceLastEventType(hidSystemState, keyDown)` for the last key press (no
Input Monitoring grant; text that ccc itself types never resets it), and only then one
Python-API read of `current_terminal_window.current_tab.current_session`. A probe that cannot
answer counts as "maybe"; a definite "another app is in front", "no key for the whole
window" or "another tab is focused" lets the message through. Nothing is ever activated,
selected or raised. `ccc answer` runs the same guard.

Trade-off: the iTerm2 Python API has no per-session "last keystroke" time — its
`KeystrokeMonitor` only streams keys to a process that is already listening, and no session
variable records input time — so the key time is the Mac-wide one. The guard therefore also
holds a message when a key was pressed in another app or another iTerm tab within the window
and the user then switched to the target tab; it never lets a message through while the user
is typing into the focused target tab. Dictation that sends no key events is not seen.

Right after the typing guard, still inside the lock, comes the **input-box guard** (tp#1844):
one read-only iTerm2 Python-API screen read of the tab (`async_get_screen_contents`, the
bottom 60 lines, cell by cell). Claude Code's input box is the lines between the last two
full-width `─` rules; its first line opens with the prompt glyph (`❯`, `>` on older builds,
`!` in bash mode). Once the session has a title (a hook `sessionTitle` or `/rename`, Claude
Code 2.1.322) the top rule carries it (`──…── <title> ─`); such a titled rule counts only as
the top rule right above the box (the first rule-shaped line above the plain bottom rule,
followed by a prompt glyph), so a transcript line of `─` plus words is never taken for it
(tp#1989). Content is every cell after the glyph that is neither blank nor faint, so
the dim placeholder and suggestion text do not count, while a typed draft, a single stray
character, a `[Pasted text #1 +N lines]` marker or a slash command do. The cursor cell is not
content when Ink draws it inverse on the first letter of a faint placeholder (every later cell
on that line faint or blank); an inverse cursor after real text still leaves that text
counted. Bash mode refuses even with nothing after the `!`: the paste would run as a shell
command. A box holding text is refused with `input_not_empty` (exit 1, nothing typed, nothing
cleared, no delivery row; `data = {input_chars, input_mode}` — a count and `prompt` / `bash` /
`unknown`, never the text). When the box cannot be classified (no rule pair, an unknown
glyph — `unrecognized`) or not read at all (no screen, or any exception while reading or
parsing — `unreadable`; the stderr line names only the exception type), an ESTABLISHED
session gets the message anyway and the result's `data.input_check` says `unrecognized` or
`unreadable` (absent when the box read empty), so a Claude Code TUI change shows up instead
of holding every send. A FRESH session (no transcript yet) or one whose process started less
than 30 s ago is refused with `input_not_ready` instead, since its box may not be drawn yet.
The read and the paste are not atomic: a key pressed in the second between them is not seen;
the typing guard and the stray-prefix matcher cover that window. Config `bridge_input_guard`
(default `true`; `false` skips the read entirely) is the switch. `ccc answer` is not guarded:
a pending picker replaces the input box and its keys go to the picker, so a draft survives.

**Other terminals** (tp#3467 B9). A session whose recorded terminal is Ghostty is reached by
its tty and typed into through the external launcher's `input` (text on stdin) and `keys`
verbs (config `term_open_cmd`, default `term-open`); Terminal.app is refused
(`no_input_channel`), and so is Ghostty when the launcher command is not found. The target
checks are the tty forms of the iTerm ones: the registry pid runs on that tty, the recorded
terminal identity (pid, start time, tty) still holds, and the tty's foreground process group
is that claude or its children. The typing guard asks the frontmost app (`lsappinfo`) and
Ghostty's focused tty; the idle time comes from `ioreg -c IOHIDSystem` `HIDIdleTime` (any HID
event), CoreGraphics as the fallback. The input-box guard then runs the typing guard again
(at least 5 s), refuses unless the session is `idle`, and needs a **draft read**: Ghostty's
`write_screen_file:copy,vt` (the clipboard is saved and written back in the same AppleScript
call, only while it still holds the dump's path; the dump file is deleted), opt-in with
`bridge_draft_read = true` (default `false`). Without a draft read, or when it is unreadable
or ambiguous, the guard FAILS CLOSED: `input_not_ready` with `data.draft_check` =
`unavailable` / `not_idle` / `unreadable` / `unrecognized`; nothing is typed. A launcher reply
`partial` or `uncertain` is the partial-delivery outcome (`delivery_unknown`), never retyped.
`ccc sessions -j` publishes `attached`, `can_input` and `can_close` per session: all true on a
validated iTerm tab; on Ghostty / Terminal.app `attached` and `can_close` once the recorded
identity matches, `can_input` only on Ghostty with the draft read on and the launcher found.
The same launcher verbs carry the other typed and closing paths in a Ghostty tab: the
`switch-account --now` relaunch line and the Codex `/switch` (`/quit` and the trampoline)
type through `input` once the tty is back at a shell prompt (the hook's pid names the tab;
Terminal.app refused, `partial` never retyped), and the TUI close, the resume reap and the
`kill_closes_tab` daemon reap close the tab through `close`, located by tty before the kill.
Under a non-iTerm launcher the iTerm-only background paths (the renamed-tab badge watcher,
the update-window iTerm probe, the tab-release sweep, the `ccc await` channel probe and
`ccc snapshot`'s layout walk) never import `iterm_api` / `iterm_conn` / `iterm_diagnose` or
the `iterm2` package (the await poller records no channel health there, so `ccc doctor`
shows its row as not probed); `update-window -D` under `launcher = "ghostty"` runs the
Ghostty diagnose instead (see "Diagnosing an unreachable Ghostty").

**Lifecycle on other terminals** (tp#3467 B9a). The session lifecycle keys on the terminal
registry (backend, tty, launcher id, Claude pid + start time), not on an iTerm session id.
`ccc close` on a Ghostty or Terminal.app session closes its tab through `term-open close -b
<backend>` by tty (that tab only, never a sibling split or the window), and only while the
recorded incarnation holds: a record naming another claude on the tty (a new pid
incarnation) refuses `identity_changed` before any signal, and a tty a live claude holds again
is never closed. The handoff close keeps its Ghostty terminal-id close; a stored iTerm id counts
there only while the registry names iTerm (or nothing). `ccc reboot-park` proves a tty tab's
owner by the one registered process on the tty plus the registry incarnation, and closes it
through the same launcher verb; a session without a draft read (Terminal.app, or Ghostty
without `bridge_draft_read` or the launcher) is never parked: `refused` with reason `close by
hand: …` (the Stop hook does not claim it either) and listed in the summary's `close_by_hand`.
Under a non-iTerm launcher the tab-release sweep (`ccc tab-symbol -g/-G`, the daemon) clears
the registry tty and launcher id of rows whose claude incarnation is provably gone.

`data = {delivery_id, outcome, channel}` (plus `input_check` as above) — `outcome` `accepted`
(matching record within 8 s), `unknown` (typed, no record yet; `ok: false`, code
`delivery_unknown`) or `failed` (nothing typed; code `delivery_failed`).

### `ccc answer` (`-s/--session ID`, `-j/--json`)

stdin: `{"decision_id": "<from ccc inspect>", "answers": [{"question_index": 0,
"option_indices": [1]} | {"question_index": 1, "other_text": "…"}]}` — one entry per question,
`other_text` ≤ 500 characters. Only for exactly one pending AskUserQuestion whose recomputed
`decision_id` matches, with the session `waiting` and the typing guard clear (`user_active`,
see `ccc send`). The keys go through
`terminal.send_keys_via` (Python API only, no focus change); single- and multi-select are
supported. The answer is verified within 10 s through the call's `tool_use_id` and
`toolUseResult.answers` — every expected label must match.

`data = {decision_id, tool_use_id, outcome, channel, keys}` (`mismatched_questions` on a
mismatch); `outcome` `accepted` / `unknown` / `failed`.

### `ccc close` (`-s/--session ID`, `-A/--staff-agent AGENT`, `-d/--done`, `-j/--json`)

Closes an IDLE live session from outside it (tp#1481; decide's Mac applier). Code:
`bridge_close.py`, built on the handoff closer (`handoff_close.py`). Any failed check refuses
(exit 1, `error.code` = `data.reason`) and signals nothing: live, interactive, one account
(`not_running` / `background` / `conflict`); not a staff session (`staff_bound`); no close
token in flight (an armed `mark-done --close` firing, another closer, a handoff:
`close_in_flight`); **idle is mandatory** — no pending picker (`picker_pending`), registry
`idle` and no open turn (`busy`, also for a DONE session), no subagent or background shell in
flight (the `continue-session` probe: `subagents` / `background_shell`). Then the close token
is claimed (`Store.claim_close`; a user's pending `mark-done --close` arm is claimed and, on a
refusal, handed back pending; otherwise a fresh arm is retired on a refusal), the process is
bound (pid + start time), proven stably idle with an unchanged transcript
(`stale_evidence`), its Stop chain drained (≤ 15 s: `stop_chain`), the probe repeated and,
inside the tab's send lock, everything revalidated on a fresh snapshot (`identity_changed`,
`stale_evidence`) and the probe taken a last time right before the close
debt is bound and the SIGTERM goes out.
`unobservable` = `ps`, the registry or the transcript could not be read, or the close ran
past its 75 s budget (tp#1868: one deadline for the whole close, under decide's 90 s; every
`ps` read inside it is capped at the time left, a probe re-reads an empty table or retries a
timed-out start stamp only while time is left, never under the tab lock).

The terminal, selected once before the signal: the hosting tmux pane (`tmux`); else, for a
Ghostty session (Ghostty in the pid's ancestry, else its incarnation-checked registry row),
the ONE Ghostty terminal on its tty, bound by id while Claude lives and recorded in the close
debt — closed after the exit is proven, only while it still has that tty, and reported `tab`
once the id is gone from Ghostty's full terminal collection (only that terminal closes: the
tab itself survives when it holds other splits; a stored iTerm id is never used instead);
else the iTerm pane (`pane`) or tab (`tab`) through AppleScript `close` (no `activate`, no
selection) — only a tab validated against the live pid's tty, never a store-only id
(`none`); a Terminal.app tab closes by its tty through `term-open close`. The pid's tty is
re-checked under the tab lock (`identity_changed`). A Ghostty close that fails answers
`terminal: none` with a `reason`: an unproven exit, Ghostty unreachable (Automation denied)
or an unconfirmed close keep the close debt; an id that moved to another tty, a source with
no single terminal on its tty or an old tty-only Ghostty debt retire it ("close by hand").
The `bridge-close` closelog line says `terminal=<kind>`. The store status becomes DONE when ccc's
DONE flag is set, else PARKED (HANDED_OFF for a handed-off row); without `-d` the verb never
marks a session done. `-d/--done` (tp#2375, decide's `d` key) marks it done with
`mark-done`'s own write (`cli.mark_session_done`: done, status DONE, `done_at`, every sub-goal
ticked, a draft archived) once every check passed, inside the tab lock right before the
SIGTERM, so a refused close marks nothing; `data` then adds `done: true` and `status` is
`done`. `data = {session_id, result: "closed", terminal, status, close_debt[, reason]}`;
`close_debt: true` = the pane did not close: a repeated call closes it without signalling
again. A session already gone answers `not_running`. `ccc mark-done --close` stays the
in-session path (it arms a close for after the next turn).

A staff-bound session (`staffrole.adopted_role`) closes only with `-A AGENT` naming the agent
it is bound to (tp#1790; the caller, decide's applier, has asked the staff tool that the agent
has no task — ccc never runs `staff`). Another agent or no binding refuses `staff_bound`.
The in-flight probes then treat that agent's doorbell (`staff wait -a AGENT` / `staff watch
-a AGENT`, anchored on the command word, no chained command) as disposable, like a keep-warm
timer; another agent's doorbell or any other shell still refuses `background_shell`. Inside
the tab lock, next to the revalidation, the binding is read again: a re-adopt in the window
refuses `identity_changed`. A close without `-A` re-reads it there too: a session adopted
in the window refuses `staff_bound` (tp#1845). The status gate accepts a doorbell-only
session: its registry `shell` with no open turn is `idle`, as in `ccc sessions -j`.

### `ccc lineage` (`-s/--session ID`, `-j/--json`)

A session's continue-session predecessors, newest first (tp#1481; decide's relay
lineage collector). Code: `bridge_lineage.py`. Read-only: it only reads ccc's store.
From the given (full) session id it walks back one hop at a time: the row's
`handed_off_from` (its `at` / `state` from the matching transfer, else `handed_off_at` and
`state: null`), else the best non-failed `transfers` row into the session (`finalized`,
then `accepted`, `opened`, `prepared`, then the newest). A `failed` transfer is never a
hop. At most 50 hops; an id already in the chain (or the session itself) cuts the walk
(cycle guard); either cut sets `truncated: true`. An unknown id answers an empty chain
(exit 0). `data = {session_id, chain: [{session_id, at, via: "continue-session", state}],
truncated}`; `at` = ISO-8601 UTC when the successor took over (accepted, else finalized /
opened / created; `null` when unknown).

`data.thread` (tp#1989, additive; `thread.py`) is the session's thread and its AIM history:
`{thread_id, thread_exact, current_aim, user_aim, aims: [{at, aim, aim_full_len, by,
session_id, hop}], truncated}`. See "Thread AIM history" below.

#### Thread AIM history

A thread is every session one piece of work ran in across continue-session relays; its id is
the chain root's session id (`sessions.thread_id`, written by `accept`; else the walk above).
`thread_exact` is false when the walk was cut (cycle, > 50 hops) or a session row on the path
is gone and no recorded `thread_id` vouches for the id. `aims` lists the real AIM changes on
the path root → session, oldest first: each session's `aim_history` rows (a session with an
AIM but no rows contributes one synthesized entry), minus the rows ccc itself copied at a
relay — on every session after the root, its FIRST row when it equals the thread's first
entry (the `/aim (1)` anchor `accept` carries) and any row equal to the previous kept entry
(the carried current AIM). A real change back to an older wording is kept. Fork siblings are
not on the path. Entry: `at` ISO-8601 UTC (null when unknown), `aim` the first line (≤ 300
chars), `aim_full_len` the full text's length, `by` = `user` (`!aim`, `/aim`, TUI, job AIM,
default `ccc set-aim`) / `launch` (the launcher's start AIM) / `tool` (`ccc set-aim --by
tool`, ccc's own text) / `relay` (a handoff copy of unknown origin) / null (legacy row), `hop` the session's 0-based position on the path. At most the 50
newest entries; `truncated` when cut. `current_aim` is the session's AIM (first line, ≤ 300),
`user_aim` its hand-set AIM (first line, ≤ 200; the rule under `ccc sessions`: the newest
`user`/`launch` row, else the newest `relay`/NULL row, else a row-less session's current AIM,
never a `tool` row). Read-only, computed on read: no
schema change. `ccc sessions -j` `aims_n` counts these entries (before the 50 cut).

### `ccc user-aims` (`-d/--days N`, default 400; `-s/--session SID`, repeatable; `-j/--json`)

Every session's hand-set AIM and done flag, closed sessions included (tp#1991; the bulk read
decide's relay backfill uses instead of reading `state.db`). Code: `bridge_aims.py`.
Read-only in every sense: its own `sqlite3` connection on a `file:…?mode=ro` URI (2 s busy
timeout), never the migrating `Store`; a missing `state.db` answers an empty list. Window:
the sessions whose `updated_at` lies in the last `-d` days (1 ≤ N ≤ 3650); `-s` (full ids, at
most 200, more is a usage error, exit 2) overrides the window. Newest `updated_at` first; an
unknown `-s` id comes last with every field null and `known: false`. A session with neither a
hand-set nor a current AIM is still listed (nulls; its `done` counts). `data = {sessions:
[...], as_of}`, each item:

| Field           | Meaning                                                                                  |
| :-------------- | :--------------------------------------------------------------------------------------- |
| `session_id`    | the Claude session id                                                                    |
| `known`         | `true` for a ccc row; `false` for an `-s` id ccc has no row for (every other field null)  |
| `user_aim`      | the hand-set AIM (first line, ≤ 200 chars; the rule under `ccc sessions`), null when none |
| `user_aim_by`   | its row's `set_by`: `user` / `launch` / `relay` / null (unstamped or pre-history)        |
| `user_aim_tier` | `user` / `unstamped` / null (no hand-set AIM: only `tool` rows, or no AIM at all)         |
| `user_aim_at`   | ISO-8601 UTC the row was written, null when unknown                                      |
| `current_aim`   | the session's current AIM (first line, ≤ 300 chars), null when none                      |
| `done`          | ccc's DONE flag (`true` / `false`)                                                       |
| `updated_at`    | ISO-8601 UTC of the row's last update                                                    |

`as_of` is the ISO-8601 UTC time of the read. A store from before the `set_by` column reads
every row unstamped (`user_aim_by` null). Without `-j`: one line per session, `sid8  tier
by  done  aim`. Example: `ccc user-aims -j -s <session-id>`.

### `ccc delivery` (`-i/--id ID`, `-j/--json`)

Advances the delivery's session, then returns `{delivery_id, session_id, kind, state, outcome,
channel, matched_kind, reason, created_at, accepted_at, terminal_at}`. States: `sending` →
`accepted` | `unknown` (a later matching record promotes it) | `failed`; from `accepted`:
`completed` (the first turn end after the prompt was consumed), `needs_input` (an
AskUserQuestion after it), `failed` (a StopFailure after it, process gone, transcript replaced)
or `timed_out` (no turn end within 6 h). Each terminal state is written once — by this
command, `ccc events` or the daemon's delivery sweep, whichever advances first (see "The
delivery sweep"). Code: `unknown_delivery`.

### `ccc events` (`-a/--after CURSOR`, default 0; `-l/--limit N`, default 200; `-j/--json`)

Advances every open delivery, then returns `{events: [{cursor, kind, session_id, at, detail}],
next_cursor}`. `kind`: `stop_failure` (one per failed turn, from the StopFailure hook, every
error kind; `detail.error`), `needs_input`, `delivery_failed` (a delivery `failed` or
`timed_out`; `detail` carries `delivery_id`, `state`, `reason`). Successes emit no event;
details never carry message text. The daemon's delivery sweep writes the same events every
pass, so one can already be in the log before any `ccc events` call; each still appears
once as the cursor advances. Code: `invalid_cursor` (a negative cursor, exit 2).

### `ccc sent` (`-s/--session ID`, `-a/--after SINCE`, `-u/--until UNTIL`, `-j/--json`)

What did ccc itself type or launch into this session? Read-only: it opens the store with
`mode=ro` (never migrates, never writes), reads the `inputs` rows, the gap file and the
transcript, and matches a still-`pending` row IN MEMORY; the stored row stays `pending`.

| Option             | Meaning                                                                                                                         |
| :----------------- | :------------------------------------------------------------------------------------------------------------------------------ |
| `-s/--session`     | the full session id (36-char UUID; no prefix matching)                                                                          |
| `-a/--after SINCE` | window start, inclusive: ISO-8601 with `Z` or an offset, or epoch ms (default `0`)                                              |
| `-u/--until UNTIL` | window end, exclusive: the same forms (default: now)                                                                            |
| `-j/--json`        | the envelope; without it a header (window, watermark, verdict) and one line per row `HH:MM:SS  kind  state  sha[:12]  uuid[:8]` |

An ISO time without a zone is refused (`invalid_time`); so are other unparsable times and
times before 1970. `since=0` prints as `1970-01-01T00:00:00Z`. Rows written up to 6 h
(`MATCH_WINDOW_MS`) before `SINCE` are looked at too: a prompt typed just before the window can
match a line inside it. `data`:

| Field                                               | Meaning                                                                                                        |
| :-------------------------------------------------- | :------------------------------------------------------------------------------------------------------------- |
| `session_id`                                        | the session asked about                                                                                        |
| `since` / `since_ms`, `until` / `until_ms`, `as_of` | the window (ISO and epoch ms) and the time of the read                                                         |
| `normalisation`                                     | `ccc-text-sha-v1` — see "The input ledger"                                                                     |
| `coverage`                                          | the stored coverage integer, `null` when not armed                                                             |
| `complete_since` / `complete_since_ms`              | the watermark, `null` when not armed                                                                           |
| `complete`                                          | true iff `incomplete_reasons` is empty                                                                         |
| `incomplete_reasons`                                | `not_armed` · `coverage_stale` · `before_watermark` · `pending_match` · `unbound_rows` · `ledger_write_failed` |
| `inputs[]`                                          | one row per input, ordered by `created_at` (below)                                                             |

`inputs[]`: `input_id`, `kind`, `origin`, `created_at` / `created_at_ms`, `norm`, `content_sha`,
`alt_sha`, `state`, `stored_state`, `matched_in_memory`, `transcript_path`, `transcript_inode`,
`anchor_offset`, `line_offset`, `line_uuid`, `line_kind`, `stray_len`, `delivery_id`, `reason`.
Empty strings and a `line_offset` of `-1` render as `null`. `state` is what the listing
concludes; `stored_state` is what the row holds, and `matched_in_memory` says the matcher moved
the row for this answer only (a row past the 6 h window reads `unmatched` with `reason`
`match_window`). `failed` rows are listed too (audit, with their reason code; nothing was
typed).

**The `complete` rule.** `complete` is true iff the ledger is armed, the stored `coverage` is
this build's, `SINCE >= complete_since`, and the lookback holds no `pending` row of the
session, no unbound row (`session_id` empty) and no gap-file entry. Each failing condition
adds its reason: `not_armed` (no watermark; also an older store without the ledger tables),
`coverage_stale`, `before_watermark`, `pending_match`, `unbound_rows`, `ledger_write_failed`.
A consumer that needs certainty treats `complete: false` as "unknown", never as "nothing was
injected". Usage errors (exit 2): `invalid_session`, `invalid_time`, `invalid_window`.

### The input ledger

Every path that types or launches text into a Claude session writes one `inputs` row FIRST
(`input_ledger.record`): after the fact, a prompt ccc injected (a parked prompt, an `ccc await`
delivery, a job's first prompt, an auto-resume "continue") is indistinguishable in the
transcript from one a person typed. The row holds the sha256 of the normalised text and
transcript facts — **never the text**, not a prefix, not a length. `cwd` and `transcript_path`
are paths the store already holds.

**Kinds and origins** (`origin` is a hint, not a verdict: `caller` = text handed in by another
program or stored on a row ccc cannot attribute; the consumer decides which kinds count):

| kind              | path                                 | origin                                                         | text hashed                                                                                                              |
| :---------------- | :----------------------------------- | :------------------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------- |
| `send`            | `ccc send`                           | `caller`                                                       | the stdin message                                                                                                        |
| `answer`          | `ccc answer`                         | `caller`                                                       | canonical JSON of the expected answers (sorted keys); never matches a prompt line, it matches the answered `tool_result` |
| `park_now`        | a parked prompt fired now            | `user` when it came from the park panel capture, else `caller` | the pasted prompt                                                                                                        |
| `attached_paste`  | a prompt pasted into an attached tab | `caller`                                                       | the pasted prompt                                                                                                        |
| `attached_resume` | a resume in an attached tab          | `caller`                                                       | the stdin prompt                                                                                                         |
| `await_paste`     | `ccc await` delivery into a live tab | `automation`                                                   | the delivery prompt                                                                                                      |
| `await_resume`    | `ccc await` delivery by resume       | `automation`                                                   | the stdin prompt                                                                                                         |
| `start_job`       | `ccc start-job`                      | `caller` (a handoff successor: `automation`)                   | the final launch prompt, prefixes included                                                                               |
| `resume_prompt`   | `ccc resume-job -P`                  | `caller`                                                       | the `-P` prompt file's text                                                                                              |
| `switch_resume`   | an account-switch resume             | `automation`                                                   | the `--prompt` value                                                                                                     |
| `limit_resume`    | the rate-limit auto-resume           | `automation`                                                   | the prompt                                                                                                               |

`ccc await -F` (a fresh session) pre-assigns the new session's id with `claude --session-id`
(the flag `start-job` uses), so its row is bound to the session it starts. A `last` resume that
resolves no session writes the row with an empty `session_id` (unbound).

**Normalisation `ccc-text-sha-v1`.** `content_sha = sha256_hex(utf8(N(text)))`, `N`: Unicode
NFC; `\r\n` and `\r` become `\n`; every line `rstrip()`ed (all trailing Unicode whitespace);
the whole `strip()`ped. `alt_sha` is the same over the one-line form the AppleScript paste rung
types, when that differs from `N(text)`, else empty (exec and argv kinds never have one). The
row's `norm` names the contract; a change of rules is `ccc-text-sha-v2` and a new `norm`.
**Consumer recipe:** take a transcript line's text (a string content, or its `text` parts
joined with `\n`), compute the sha of it AND of the same text with `<pasted_content>` wrappers
unwrapped, and compare both with `content_sha` / `alt_sha`. A line behind a stray prefix cannot
be reproduced from hashes; ccc's own match covers it through `line_uuid`.

**States.** A row is written `pending` BEFORE the typing (anchored on the session's transcript,
or the expected path of a fresh session), so a crash after the typing still leaves a row.
`failed` (with a `reason` code, never text): nothing was typed. `matched`: the row claimed a
transcript record (`line_offset`, `line_uuid`, `line_kind`; `stray_len` for a stray prefix; a
queued prompt is followed to the record that consumes it). `unmatched` (final): no match within
6 h of `created_at`. A paste whose Return did not go out stays `pending`. Rows of a session are
matched FIFO, each claiming the first unclaimed prompt record at or after its anchor. `ccc
send` and `ccc answer` record their own match; every other row is advanced by a daemon step
after the await backstop, reported as `inputs_matched` / `inputs_unmatched` in the daemon's
report. **The consumer's rule:** a candidate line is ccc's when its `uuid` equals a row's
`line_uuid`; a `pending` row in the window makes the answer incomplete; `unmatched` rows are
final and may be matched by sha at the consumer's discretion.

**The coverage watermark.** `bridge_meta` keys `inputs.complete_since_ms` and
`inputs.coverage` (an integer naming the set of ledgered paths; this build's is reported as
`coverage_build`). Nothing sets them automatically: until armed, `ccc sent` says
`complete_since: null` and every answer is incomplete. A build with a higher coverage reports
`coverage_stale` until re-armed, so a later path cannot retro-claim old history. Re-arming
moves the watermark to now.

`ccc input-ledger [-S | -A [-F] | -D] [-j]` (no TUI key):

| Option        | Meaning                                                                                                                                                                                                                 |
| :------------ | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `-S/--status` | default: `armed`, watermark, `coverage`, `coverage_build`, `coverage_stale`, `counts` by state, `gaps` and `last_gap_at`; read-only                                                                                     |
| `-A/--arm`    | `complete_since` = now, `coverage` = this build's; refuses with `stale_processes` (exit 1, pids only in `data.stale_pids`) while a ccc process started before the newest installed `command_center/*.py` mtime is alive |
| `-F/--force`  | with `-A` only (without it: a usage error); arms anyway, `forced` and `stale_pids` say so                                                                                                                               |
| `-D/--disarm` | deletes both keys; every listing then reads `not_armed`                                                                                                                                                                 |
| `-j/--json`   | the envelope                                                                                                                                                                                                            |

The stale-process check ignores two long-runners that never type: `ccc tab-symbol -w/--watch`
and `ccc resume-halted --watch` (the `claude-session-continue` it starts runs fresh code).
Only the executable position marks a ccc process: `argv[0]`, or the script/module after a
python interpreter (a `claude` prompt or a `tmux -s ccc` that merely mentions ccc is not one).
The TUI stamps its code-load time (`tui_loaded`, with its pid) at every (re)exec, so an
in-place `ccc restart-tui`, which keeps the pid and its start time, counts as current; a stamp
for another pid is ignored.

**The gap file.** A ledger write that fails (locked database, disk full) does not stop the
injection: one JSON line `{"at_ms", "session_id", "kind", "error_class"}` is appended to
`input-ledger-gaps.jsonl` in the ccc app home (0600). A gap entry in the lookback (for that
session, or with an empty session id) makes the listing `ledger_write_failed`. If even the
append fails the window stays silently uncovered (the stderr log says so); accepted as the
residual risk.

### Error codes

| Code                                                                                                                                                                    | Commands              | Meaning                                                                 |
| :---------------------------------------------------------------------------------------------------------------------------------------------------------------------- | :-------------------- | :---------------------------------------------------------------------- |
| `not_running` / `background` / `account_conflict`                                                                                                                       | send, answer          | not live / a background session (read-only) / live under two accounts   |
| `no_tab` / `stale_tab` / `foreground_not_claude` / `iterm_unreachable`                                                                                                  | send, answer          | the tab cannot be proven to be this session's claude                    |
| `ps_unreadable`                                                                                                                                                         | send, answer          | `ps` timed out, or 12 s of the send passed — nothing typed; retry       |
| `tab_locked`                                                                                                                                                            | send, answer          | another send/answer to this tab is running (3 s wait)                   |
| `user_active`                                                                                                                                                           | send, answer          | the user is typing into the focused target tab — retry later            |
| `input_not_empty`                                                                                                                                                       | send                  | the input box already holds text — nothing typed; clear it              |
| `input_not_ready`                                                                                                                                                       | send                  | a fresh session's input box is not drawn yet — retry                    |
| `waiting` / `blocked` / `unknown_status` / `picker_pending`                                                                                                             | send                  | not typed into in this state (`picker_pending`: use `ccc answer`)       |
| `delivery_failed` / `delivery_unknown`                                                                                                                                  | send                  | nothing reached the tab / typed, but no matching record within 8 s      |
| `not_waiting` / `decision_changed` / `unsupported_shape` / `invalid_answer`                                                                                             | answer                | no single pending picker matching the `decision_id`, or a bad choice    |
| `answer_failed` / `answer_unknown` / `answer_mismatch`                                                                                                                  | answer                | no key reached / no answer recorded in 10 s / a different answer        |
| `unknown_session` / `transcript_missing` / `transcript_unknown`                                                                                                         | inspect, send, answer | ccc does not know it / no transcript / a transcript that does not parse |
| `unknown_delivery` / `invalid_cursor`                                                                                                                                   | delivery, events      | no such delivery / negative cursor                                      |
| `invalid_session` / `invalid_time` / `invalid_window`                                                                                                                   | sent                  | bad session id / time without zone / until <= since (exit 2)            |
| `stale_processes`                                                                                                                                                       | input-ledger          | `-A` refused: stale ccc processes (`data.stale_pids`)                   |
| `empty_message` / `message_too_long` / `control_characters` / `stdin_required` / `invalid_json` / `invalid_answers` / `invalid_decision_id` / `unknown_field` / `usage` | all                   | usage errors (exit 2)                                                   |
| `internal`                                                                                                                                                              | all                   | unexpected exception (exit 3)                                           |

## The call count

Every start of `ccc` adds one line to `~/.claude/command-center/calls/<YYYY-MM-DD>.jsonl`: which
commands run how often, who starts them and what they cost. The file stays on this machine and
holds names only, never the value of an option, a path or a prompt; a word `ccc` does not know
is written as `?`. Files older than 14 days are removed. `CCC_NO_COUNT=1` switches the count off
for the processes that see it. A count never fails a call.

| Key | Meaning |
| --- | --- |
| `t` | start, epoch seconds |
| `v`, `e` | command (empty: bare `ccc`) and its second word, such as the hook event |
| `o` | names of the options; `-sVALUE` and `-jq` count as their first letter |
| `k`, `by` | kind of caller (`hook`, `agent`, `launchd`, `shell`, `program`) and its program name |
| `ms`, `cpu`, `sub` | duration after the start of Python, processor time, that of its children (ms) |

Commands that stay open or become another program (the TUI, `start-job`, `resume`,
`continue-session start`, …) are written at their start, without the three times. A call killed
by a signal leaves no line. Starts and processor seconds per command and caller:

```bash
jq -rs 'group_by([.v, .e, .o, .k, .by])[]
  | [length, (map((.cpu // 0) + (.sub // 0)) | add / 1000), .[0].v, .[0].e, (.[0].o | join(" ")),
     .[0].k, .[0].by] | @tsv' ~/.claude/command-center/calls/*.jsonl | sort -rn
```

## Passing calls on

Another program can answer single calls in place of `ccc`. Off by default; two keys in
config.toml, both full paths (`~` is allowed):

```toml
pass_on_program = "~/bin/other-ccc"            # takes the same arguments as ccc
pass_on_list = "~/.config/other-ccc/commands"  # one form per line
```

A form is a command and its options without values; lines with `#` are comments:

```text
lineage -j -s
user-aims -j
user-aims -j -s
```

- A call fits when it has exactly the options of one line, in any order and spelled the same
  way: `-s` and `--session` are two forms, `-sID` and abbreviations never fit. Where `ccc` takes
  an option repeatedly (`user-aims -s`), one line covers any number of them.
- The program replaces the `ccc` process: same arguments, process number, output, exit code, and
  an input nobody has read from. The call count leaves its line to the program.
- `ccc` answers itself when a key or the list is empty, a file `off` lies in the folder of the
  list, or the program is missing, damaged or not executable. A program that starts and is then
  killed gives no answer.
- In the forms that write, a word in capitals is a free word (`set-aim --session TEXT`,
  `name -j -s NAME`, `set-aim-eta -s ETA`, `tab-symbol -p PATH`). A word that begins with `-`, a
  `--session=ID` or anything but `on` and `off` after `-D` and `-W` does not fit. A writing call
  runs once: `ccc` never repeats what a started program did, and the program may hand a call
  back only before its first write.
- The program gets `CCC_NO_FORWARD=1`, and a `ccc` that sees it passes nothing on. So it can
  hand a call back by starting `ccc` again, before it has read input or printed anything.
- Two tables in the code say what may be listed: the options of commands that only read
  (`passon.READING`), and whole forms of `mark-done`, `name`, `set-aim`, `set-aim-eta` and
  `tab-symbol`, which write (`passon.WRITING`). Any other line (one that picks an account, uses
  the network, starts a job or hands over, any `config`) is refused and passes nothing on.
  `command_center/passon.py` prints what is passed on and what is refused (exit 1).

To switch it off, valid from the next call: empty the list, or create the file `off` beside it.

## Comparing the answers of `ccc quota`

A second program can look at the answers of `ccc quota` after they are out, to compare them with
its own. Off by default; `quota_compare_program` in config.toml is its full path. After each
`-j`, `-b`, `-p ID` and `-p ID -j`, `ccc` starts `PROGRAM quota -A` with one JSON object on its
input (`version`, `now`, `words`, `out`, `code`) and does not wait for it. The caller gets the same
answer and exit code whatever the program does. `ccc config set quota_compare_program ""` ends it,
from the next question on.

## Layout

```text
command_center/
  passon.py        passes listed calls on to another program; off by default
  callcount.py     one line per start of ccc: names, caller, cost; never a value
  config.py        paths + user tunables (~/.claude/command-center/config.toml)
  models.py        dataclasses, Status enum, pure formatters
  store.py         SQLite store (WAL) — single source of truth
  usage.py         account usage snapshots (Claude + Codex bars; Copilot month-to-date via gh)
  tabsymbol.py     per-iTerm-tab colored badge (claim/read), shared by shell + TUI
  staffrole.py     adopted staff role of a session + its agent.yaml symbol (tp#1288); legacy agent ids resolve through <staff root>/_shared/agent-id-aliases.json (tp#1383, stdlib json cached by mtime_ns+size, missing/bad file = no aliasing)
  links.py         OSC 8 clickable links (vendored from new-repo.py / list_repos.py)
  core.py          reconcile(live registry → store), build_rows()
  adapters/        claude.py = the ONLY reader of Claude Code internals
  views/commands.py  single source of truth for TUI keys/commands (bindings, footer, headers, help)
  views/tui.py     the interactive Textual command center
  views/ls.py      the flat clickable list
  cli.py           the `ccc` entry point
```

## TUI refresh cadence

The TUI no longer rebuilds its rows on a fixed timer (tp#1427). A cheap check runs every
second on the UI thread (`CommandCenterApp._tick`, under 1 ms on a real store) and
`refreshgate.RefreshGate` decides whether a build starts:

- **Never back to back.** A build may start only `max(3 s, 2 × the last build's duration)`
  after the previous one *ended*, so a build that is slow under load is never followed
  straight away by another. Explicit user actions call `refresh_data()` directly and rebuild
  at once (still one build at a time, one coalesced follow-up).
- **On a change.** `PRAGMA data_version` of a long-lived UI-thread connection (moves when any
  other connection commits), the live-session registry directory entries
  (`ClaudeAdapter.registry_dirs`, `(path, mtime_ns, size)`), or the `(mtime_ns, size)` of the
  transcripts of the live rows. The build's own commits are not a change: the data-version
  baseline is taken when the build ends, and a commit by another process *during* the build is
  caught by the worker's own connection (its `data_version` ignores its own commits).
- **Or after `usage_refresh_sec × 6` (30 s)** with no signal, for relative ages and
  background facts that have no signal.
- The usage cards still repaint every `usage_refresh_sec`, build or not.

A tick builds with `build_rows(..., restrict=True)`: only the sessions it can show are
loaded and reconciled (not-done and draft rows, every live session, and — with finished rows
shown — done rows inside `done_max_age_days`), selected in SQL by
`Store.list_relevant_sessions`. Done rows outside that set keep their persisted facts; the
daemon's full pass keeps them current. `ccc ls` and the daemon keep the full pass.

`_apply_rows` collects the rows it would draw into a plan and diffs it against the plan drawn
last time: with the same row keys in the same order only the changed cells are updated
(`DataTable.update_cell`), leaving cursor and scroll alone; any other shape clears and
re-adds the table.
