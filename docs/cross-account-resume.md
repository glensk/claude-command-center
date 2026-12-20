# Cross-account resume: the session-owner picker

What Claude Code does when a session started under one Claude account is resumed under
another, and why every ccc launch carries `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`. Recorded
from a live probe on Claude Code **2.1.352** with two seats (a `private` default seat and a
`work` seat with its own `CLAUDE_CONFIG_DIR`) that belong to two different organizations, so
every move between them is a cross-organization move. Back to the
[full reference](reference.md).

## The owner stamp

Where the transcript lives does not matter: both seats can read the same JSONL (ccc's
`switch-now` already refuses a move when the two seats would see different files). What
gates the resume is a **per-session owner stamp** inside the transcript:

```json
{"type": "session-owner", "accountUuid": "<account>", "organizationUuid": "<org>", "via": "login"}
```

Claude Code re-writes this record on every turn, plus a `bridge-session` record with an
`ownerAccountUuid`. On `claude --resume <id>`, if the newest owner differs from the account
the client is logged in as, the interactive client stops at a dialog titled
**"This session belongs to another account"** before the composer appears.

## The 2.1.352 picker

For a session owned by the `private` seat, resumed under `work`, the dialog offered only
three options:

1. **Exit Claude Code** (preselected, the default on Enter)
2. **Change login**
3. **Copy to `<target account>` and continue**

The source was labelled "Started as another account". The changelog's "Continue this session
as …" and "Continue, and don't ask again" options exist as strings in the binary but were
**not** offered for this cross-organization pair, so a one-time "don't ask again" approval per
direction is not available. Passing `--allow-account-switch` to an interactive
`claude --resume` is ignored (the flag only affects `claude -p`).

"Copy … and continue" is a **fork**: a new session id whose first record is a
`session-owner` stamp for the target account, every message carries
`forkedFrom: {sessionId: <source>, messageUuid: …}`, and the title gains " (Branch)". A tool
that tracks the session by id (ccc's row, AIM and ledger) keeps pointing at the source.

While the picker is on screen, no owner or bridge record is written; Claude Code's live
registry already lists the new pid, and ccc's row is already restamped to the target seat.
Neither is therefore proof that the move landed.

`tests/fixtures/session_owner_picker_2.1.352.json` is a masked screen capture of this picker
(letters folded to `a`/`x`, digits to `9`; layout, cursor row and attributes kept).

## `knownAccounts` and `approvedAccountMoves`

- Each seat's `.claude.json` holds a `knownAccounts` map shaped
  `{<account>: {emailAddress, organizations: {<org>: <name>}}}`. The target seat knew only its
  own account, which is why the source is shown as "another account".
- `approvedAccountMoves` was absent from both seats' `.claude.json`, before and after every
  probe, including the dialog-free resumes below. `knownAccounts` did not change either.
- No organization-policy text matches this picker. Claude Code's "organization whose policy
  disables using it outside that organization" refusal is a different path ("Nothing was
  sent"), not this dialog.

## `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`

The documented switch. Changelog 2.1.339 added the "don't ask again" choice and
"`CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1` to turn the dialog off"; 2.1.340 states that
`claude -p` stops before continuing another account's session unless
`--allow-account-switch` or this variable is set. The variable is in the 2.1.352 env-var
table. No `settings.json` key or CLI flag does the same for an interactive resume.

Proven live in **both directions** on throwaway sessions, each with one `claude -p` turn on its
home seat and then resumed interactively on the other seat with
`CLAUDE_CONFIG_DIR=<other seat> CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 claude --resume <id>`:

| Move | Result |
| :-- | :-- |
| private → work | no picker, header shows the work seat, same session id, composer usable, a turn answered, no fork transcript |
| work → private | no picker, header shows the private seat, same session id, a turn answered, no fork transcript |

The only other dialog was the first-time folder-trust prompt for the target seat, which ccc's
`ensure_trusted` pre-empts.

What the transcript records after such a move:

- the idle landing writes a `bridge-session` record for the **target** account at once;
- the next turn writes `session-owner` with the **original** account again (the stamp does not
  follow the seat), plus `bridge-session` for the target.

So the owner stays foreign to the target seat for good. Resuming the moved session on the
target seat again **without** the variable showed the picker again: the variable must be on
**every** launch of a moved session, not just the first one. ccc therefore sets it in the same
always-on launch-env set as `CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1`, so every ccc launch and
resume surface carries it. It is never written into a seat's `settings.json`.

## Outside ccc

Because the variable lives only in ccc's launch env, a manual `claude --resume <id>` typed
in a plain shell (outside ccc) on the other seat **still shows the picker**. To resume a
moved session by hand without the dialog, prefix the command yourself:

```commands
CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 claude --resume <id>
```

## The `--fork-session` alternative

A non-interactive copy is also possible:

```commands
claude -p --resume <id> --fork-session [--session-id <uuid>]
```

The `-p` refusal text points at it ("To continue in a copy on the current sign-in, add
--fork-session"), and recent releases accept a custom id when forking. It was not used: it
costs a turn, produces a new session id (ccc would have to rebind its row, AIM and ledger to
the fork) and is superseded by the in-place move above.

## Failure mode

If a future Claude Code ignores the variable, a moved session would park at the picker with
**Exit** preselected. A move must then not be reported as a success: the tab has to be
checked for a composer rather than inferred from the registry or the row's seat, and ccc never
forges owner records, never passes `--allow-account-switch` to an interactive launch and never
answers the picker by keystroke.

### The landing check

`switch-now` (after a delivered relaunch line, in the session's own tab) and
`resume-job -A` (after a cross-seat tab opened, reading only the terminal the launcher named)
run one read-only check (`command_center/landing.py`), polled for at most 30 s:

| Verdict | Needs | Result |
| :-- | :-- | :-- |
| `composer` | a fresh live-registry process on the target seat (not the killed pid, started after the dispatch, on the tab's tty) **and** a prompt-mode input box read after it settled | `events.log` `landed`; `resume-job -j` `result: "resumed"` |
| `picker` | "This session belongs to another account" **and** "Exit Claude Code" on screen | `resume-job`: error `account_picker`; `switch-now`: logged and notified |
| `landing_unconfirmed` | anything else (unreadable screen, iTerm or tmux without a reader, an uncertain open, no fresh process) | `resume-job`: error `landing_unconfirmed`; `switch-now`: logged and notified |

The `resume-job` errors carry `{sid, target_seat, source_seat, tab, terminal_id, recovery}`
(`tab` is `opened` only for a confirmed launch, else `possibly_opened`); the text path says
that a tab may already run the session. Recovery: pick **Exit Claude Code** in that tab, then
`ccc resume-job <sid> -A <source label>`. The screen is read through Ghostty's screen-file
capture, which borrows the clipboard: every capture (the bridge's draft read too) takes one
shared lock and runs save, dump and restore in one worker thread, so a caller that stops
waiting never leaves the clipboard replaced.

### The seat fence

While the picker shows, the parked process's registry entry and hooks name the target seat, so
without a fence the next reconcile pass or hook event would stamp the row there again
(`command_center/seat_fence.py`). Each move gets a fresh attempt id at its dispatch; a
`picker` verdict installs a per-session `picker_parked` marker (source and target seats, the
terminal, the failed process's pid and start) and puts the row back on the source seat, both in
one transaction and only while that attempt is still the session's move. Both seat writers
evaluate the fence inside their one conditional `UPDATE`, so a decision taken before the
marker committed writes nothing after it. With a marker, `resume-job -A` admits only the
source seat (any other is refused with `picker_parked`); that recovery turns the marker into
`fenced`, which keeps only the failed process's evidence (its dead registry entry) from
re-stamping the row. A confirmed landing of a later move, or any newer move, clears the fence;
a move with no picker leaves the writers as they were.

## Live end-to-end evidence

Recorded on 2026-12-20 (Europe/Zurich) with Claude Code **2.1.352** on both seats (`private`,
the default seat, and `work`), in Ghostty, on five throwaway canary sessions created with
`ccc new-job`, opened in the background (`ccc open-job -B`) in a cwd under `~/.local/…` and
each given a distinctive AIM with `ccc set-aim`. Every canary first answered one harmless turn
("reply with the single word pong") on its home seat, so its owner stamp named that seat.
Evidence came from the resumed session itself: its screen (read through Ghostty's screen-file
capture), the live registry of the target seat, and the transcript. The canaries were closed
with `ccc close` and removed with `ccc rm` afterwards.

| Scenario | Command | Result |
| :-- | :-- | :-- |
| switch, private → work | `ccc switch-account work -s <id> -N` (one canary bare, one with `-p <pong>`) | `events.log`: `relaunched under 'work' via ghostty`, then `landed under 'work' via ghostty` about 11-13 s later; no picker; the composer shows the work seat's badge and the unchanged AIM; the `-p` turn was answered after the relaunch; same id; the target seat's registry lists the id; no fork transcript |
| switch, work → private | `ccc switch-account private -s <id> -N -p <pong>` | `relaunched under 'private'`, `landed under 'private'` 11 s later; no picker; private badge, AIM kept; turn answered; same id; no fork |
| sticky stamp | after the private → work switch and one answered turn on work (owner still `private`): `ccc close`, then a plain `ccc resume-job <id> -P <pong> -j` (no `-A`) | `result: "resumed"`, `account: "work"`; no picker; same id on the work seat's registry; work badge, AIM kept; turn answered |
| parked, private → work | `ccc close`, then `ccc resume-job <id> -A work -P <pong> -j` | `result: "resumed"`, `account: "work"`; `events.log`: `resume-job landed under 'work' via ghostty`; the resumed session shows the work badge, the same id and its AIM, no picker; turn answered |
| parked, work → private | `ccc close`, then `ccc resume-job <id> -A private -P <pong> -j` | `result: "resumed"`, `account: "private"`; `landed under 'private' via ghostty`; private badge, same id, AIM kept, no picker; turn answered |

In every case the transcript directory held exactly one file per canary (no `forkedFrom`, one
`sessionId`), and `ccc ls` showed each canary's AIM on its original row with the target seat's
glyph. The transcript of a moved session gained a `bridge-session` record for the target
account at the landing and none of the post-move turns wrote a new `session-owner` record, so
the newest owner stayed the home seat's: the dialog stays off only because every ccc launch
carries `CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1`.

The first run found one bug: `switch-account` looked for the target seat's transcript under
`projects/<cwd with "/" → "-">`, while Claude Code turns every non-alphanumeric character into
`-` (a cwd under `~/.local/…` lives in `-Users-…--local-…`), so a session in such a directory
was refused with "cannot see this session's transcript". Both checks (the arm and the
relauncher's one-file check) now use Claude Code's own slug of the resolved cwd.
