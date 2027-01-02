# Delegating implementation to OpenAI Codex

`ccc` can hand the **implementation** of a task to OpenAI Codex and have Claude only
*oversee* it — so the heavy generation runs on your Codex (ChatGPT) subscription rather
than on Anthropic tokens. This is entirely optional and requires the `codex` CLI on PATH.

## From a Claude Code session

```commands
/codex-implement-task-and-claude-review [--write] [--no-takeover] [model] <task>
```

It runs a bounded loop: an optional read-only **scout** round (plan) → Codex implements and
self-checks → Claude verifies by running the project's checks → on failure Claude gives
concrete feedback → Codex revises. If Codex still fails after round 3, Claude announces it
and takes over (unless `--no-takeover`). The **first output line is always the model**,
e.g. `model: gpt-6.2-sol (effort xhigh)`.

Two design points worth keeping:

- **Codex does the code discovery, not Claude.** Claude does not pre-read the repo to
  "build the task" — that would duplicate the reading Codex must do anyway and burn the
  very tokens this command saves. Claude supplies only intent + acceptance criteria; Codex
  (running `-C <repo>`) reads the code itself.
- **Event-driven hand-off.** Each Codex round runs in the background and the harness
  re-invokes Claude the instant it finishes — no fixed wait, no polling.

Modes:

- **Default (patch)** keeps Codex read-only: it returns a `git apply`-able diff that Claude
  applies and verifies — your global Codex read-only lockout is untouched.
- **`--write`** lets Codex edit files directly (`workspace-write`, that call only) and run
  the tests itself; Claude reviews the resulting git diff.

## The model / effort manager: `codex-in-claude.py`

One script governs the Codex **model + reasoning effort** for both the delegate command
and the adversarial `/codex-debate`. It is on PATH and called by bare name (so the repo can
move):

```commands
codex-in-claude.py models                                    # list models (* = configured)
codex-in-claude.py pick [--for debate]                       # interactive numbered picker
codex-in-claude.py set-model sol --for all                   # or --for debate / delegate-review
codex-in-claude.py set-model astra --for debate              # short names resolve to the slug
codex-in-claude.py get-model --for debate
codex-in-claude.py get-model astra                           # what a name means (exit 3 = unknown)
codex-in-claude.py alias [<name> <slug>] [-d <name>]         # list / define / delete short names
codex-in-claude.py set-effort high                           # low|medium|high|xhigh|default
codex-in-claude.py sync-skills [--check]                     # re-stamp the model into the help
codex-in-claude.py usage [--json]                            # Codex 5h + weekly quota
codex-in-claude.py headroom [--json]                         # learned optional-offload reserve
codex-in-claude.py debate-seat [-j] [-t strict|default] [-r category/repo]  # may a DEBATE start now, and on which seat
codex-in-claude.py debate-seat -s <seat> [-j] [-t strict|default] [-r category/repo]  # FORCED debate: may it start on exactly <seat> (tp#2689)
codex-in-claude.py debate-seat -c <seat> [-p tool|human] [-x <seat>]…      # may a RUNNING debate keep its seat (tp#620)
codex-in-claude.py debate-seat -c <seat> -p human -F [-s <seat>]          # a FORCED debate's continuation; not logged (tp#2689)
codex-in-claude.py debate-seat --last [-r category/repo] [-j]              # newest debate verdict log row; asks no seat
codex-in-claude.py debate-seat --record <state> [-r category/repo] [-R <reason>]  # append a kind=codex-review row; asks no seat
codex-in-claude.py unused [-w N] [-j]                        # per seat and closed week: weekly allowance that expired unused
codex-in-claude.py delegate [--write] [--scout] -C <repo> "<task>"  # one round; prints model first
codex-in-claude.py home                                      # which CODEX_HOME (account) Codex bills now
codex-in-claude.py home -j                                   # machine-readable: {home, source, label, email, until, order, candidates, pin_active}
codex-in-claude.py home ~/.codex-private -u 2026-09-07       # pin ALL Codex use to the 2nd login until that date (inclusive)
codex-in-claude.py home -c                                   # drop the pin
```

`home` is the **account pin**: `codex_home` + `codex_home_until` in the shared config. It
moves `delegate`, `usage`/`headroom` AND `codex-review.py` (the `/codex-debate` adversary)
to that login at once and lapses by itself after the date; an explicit `$CODEX_HOME` in the
environment still overrides it. Create the second login once with
`CODEX_HOME=~/.codex-private codex login` (same value as ccc's `codex_home_private`),
then link the shared config and global instructions into the new home —
`ln -s ../.codex/config.toml ~/.codex-private/config.toml` and
`ln -s <your dotfiles>/codex/.codex/AGENTS.md ~/.codex-private/AGENTS.md` —
and add that home's `[hooks.state."<home>/config.toml:<event>:<group>:<handler>"]` rows
(same hashes as `~/.codex`) to your dotfiles' `config.toml`: `codex exec` skips an
untrusted hook silently.
The pin must point at a home **ccc knows** — `~/.codex`, `codex_home_private`, or an entry
of `codex_homes_extra`. A path outside those maps to no seat label, so the selector treats
the pin as absent and ignores it; add the login to `codex_homes_extra` first
(`codex_homes_extra = ["de=~/.codex-de"]`) and it gains its own quota row — id
`codex:de`, shown as `codex-de`, which is also the shell alias that opens it.

Since 2026-09-04 the pin is the WEAKEST selector: it applies only while no explicit
**seat order** is configured (see the next section). With an order set, `home <path>`
still records the pin and says so — `(pin ignored: explicit order set)` — but nothing
reads it. `$CODEX_HOME` in the environment remains the one hard override: it pins ONE
seat with no fallback at all.

`--for all` is a real reset: it moves `default` **and** clears the per-command pins, which
would otherwise shadow it. A bare `set-model <slug>` (no `--for`) only moves `default`.

**Short names.** Every model argument — `set-model`, `get-model NAME`, `delegate -m`,
`run -m`, and through the last one `codex-review.py -m`, i.e. `/codex-debate <name>` —
accepts a short name as well as a slug. The catalog's own codenames are built in (`sol` →
`gpt-6.2-sol`, `astra` → `gpt-6.2-astra`, `terra`, `luna`: the trailing alphabetic segment
of a VISIBLE slug, resolved to the family's HIGHEST version not described as "Legacy" or
"Previous generation" — a tie on the top version names nobody; hidden models are
reachable by slug only). The resolution is cached in `model-families.json` beside the
config and answers when the catalog cannot be read; `sol` with neither falls back to the
last known slug (`DEFAULT_MODEL`). The config's `aliases` map — written by
`alias <name> <slug>` — wins over them and pins. The default model is the FAMILY `sol`
(`"default": "sol"`), so it follows every new Sol; `set-model sol|astra` stores the
family name (dynamic), `set-model <slug>` stores the slug (a pin). Every run prints the
resolved slug (`model: gpt-6.2-sol …`) and `debate-seat` adds `model` to its verdict. An
unknown name
exits `3` listing the slugs and short names, and `codex-in-claude.py models` prints the
current short-name table. `/codex-debate astra` runs ONE debate on GPT-6 Astra without
touching the standing `debate` default (`sol`); `/codex-model astra debate` changes the
default itself.

## Seat policy: fill (default) or order — next attempt and runtime fallback

Every direct Codex consumer — `delegate`, the machine `run` subcommand,
`codex-review.py`, sdsc-automations' checker — goes through one runner
(`codex_in_claude.run_with_fallback`), so "which login is billed, and what happens when
it says no" has one behaviour and one set of tests. It **falls through at run time** when
a seat is held, exhausted, unpaid or refusing. The trigger was concrete: on 2026-09-04
every `codex exec` inherited `~/.codex` (a team seat out of credits, on an administrative
hold), failed with `codex exited 1`, and the two healthy paid logins on the same machine
were never tried.

*Which* seat leads is `codex_seat_policy`:

| policy           | ranking                                                                 |
| :--------------- | :---------------------------------------------------------------------- |
| `fill` (default) | the seat whose **weekly allowance resets soonest**; `codex_seat_order` is only the tiebreak and the display order |
| `order`          | strictly `codex_seat_order` — the 2026-09-04 behaviour, kept as the escape hatch |

```commands
codex-in-claude policy                       # which policy is active, in one sentence
codex-in-claude policy order                 # switch to the strict order (fill = back)
codex-in-claude order                        # the ranked table + next attempt + reasons
codex-in-claude order private de default     # set the order/tiebreak (also CLEARS the pin)
codex-in-claude order -c                     # back to the canonical default → private → extras
codex-in-claude order -j                     # {configured, order, unknown, policy, next_attempt, candidates, pin, needs_login, blocked}
codex-in-claude order -n                     # judge on the cached readings (skip the live re-measure)
ai set codex-policy fill                     # the front door (delegates to `policy`)
ai set codex-order private de default        # the front door (delegates to `order`)
ai routing                                   # shows the policy, the order and the next attempt
```

```
policy: fill — spend the seat whose weekly allowance resets soonest; codex_seat_order is the tiebreak
1  private   ✅ available  5h 0% · wk 60%, resets Mon 12:02 Europe/Zurich   you@example.org  ·  cohort 1: weekly resets in 1d 4h · 60% used  ← next attempt
2  de        ✅ available  5h 12% · wk 3%, resets Fri 20:15 Europe/Zurich   you.second@example.org  ·  cohort 2: weekly resets in 5d 12h · 3% used
3  default   ⛔ blocked    hold: team seat reserved · until Thu 01.10. 09:00
pin: de until 2026-09-30
picked: private — weekly resets soonest (Mon 12:02), 40 % left
```

`headroom`, `debate-seat` and `order` all show each seat's weekly reset in Swiss time
beside its percentages and end with one `picked: <seat> — <reason>` line: under `fill`
the winning seat's cohort and reset (`weekly resets soonest (Mon 12:02), 40 % left`, or
`weekly resets Fri 20:15 (cohort 2), …`), under `order` `configured order`; the pin, a
probe, an unmeasured seat and an inherited `$CODEX_HOME` say so. Seats ranked above the
pick that the command passed over follow as `; skipped: de (reserve)`. `-j` carries the
same as `picked` and `picked_reason` (empty when nothing is picked); every other JSON key
is unchanged, and the callers (`codex-review.py`, tp's debate gate) read only `-j`.

### Why "fill", and how a cohort works

The rule (2026-09-09): *"the closer a seat comes to its weekly reset, the more we must
make sure it is used up — never waste tokens."* Taken literally, "spend the seat
that resets soonest" survives the obvious counterexample. A seat at **92 % used with 2 h
to go** has 8 % about to evaporate; a seat at **0 % used with 20 h to go** loses nothing
by waiting — so the 92 % seat leads, even though it is the more-used one.

Seats whose weekly resets fall within **12 h** of each other are one **cohort**: they are
about equally urgent, so inside a cohort they are filled *equally* rather than ordered:

1. a **5-hour window renewing within the hour with ≥ 50 % unused** goes first (that
   allowance is about to be thrown away);
2. then the lowest **weekly usage, in 5 % buckets** — a 0.3 % difference must not pin
   every run onto one seat;
3. then the **oldest attempt** (`codex-seat-attempts.json`), which is what alternates two
   equal seats deterministically when two short runs leave no new measurement;
4. then the configured order.

Cohorts are ordered earliest-reset-first. Deliberately absent: any projection of a reset
that has already passed (it proves nothing about usage since), any `subscription_ends`
term (advisory only) and any `risky` demotion — the write floor below is the safety valve.

A seat with **no fresh weekly reading is UNMEASURED** and ranks last, with one exception:
one unmeasured seat per ranking is promoted to a single read-only **probe**, at most once
per 24 h per seat, claimed under a lock (`quota.claim_probe`) so two concurrent runners
never probe the same seat. That is how a brand-new login gets measured at all.

### The account pin, and enrolling a seat

Under `fill` an active pin leads — the order is only a tiebreak, so it cannot outrank an
explicit "use this seat". Under `order` an explicit `codex_seat_order` makes the pin inert
(two competing "use this seat" knobs is how a run ends up on a seat nobody chose).

Either way the pinned path **must be a registered seat**: one of `~/.codex`,
`codex_home_private`, or a `codex_homes_extra` login. `codex-in-claude home <path>`
refuses anything else and prints the key that enrolls it; a pre-existing unregistered pin
is reported and ignored. An unregistered home has no `codex:<label>` quota row, so its
refusals could be recorded nowhere and its usage ranked never — while the pin would
outrank three seats that ARE measurable.

The order is stored as `codex_seat_order` in ccc's `config.toml`, next to the seat
registry (`codex_home_private`, `codex_homes_extra`) that defines the labels. Empty (the
package default) means the canonical order `default → private → extras`. Unknown labels
are reported, never fatal; a configured login missing from the list is appended rather
than dropped. `order <labels>` and `policy <value>` refuse a label naming no login / an
unknown policy, and refuse to rewrite a `config.toml` that carries keys ccc does not know
(the writer re-emits only known keys and would delete them) — edit the key by hand then.

**Eligibility** is `ccc quota`'s verdict: a seat is skipped when it is BLOCKED (a 100 %
live window, a recorded refusal, an administrative hold) or DISABLED. UNKNOWN stays
runnable — failing to measure a seat must not delete it. Two advisory signals never
change the verdict: a `free` plan (`plan free — entitlement unproven`) and a
`subscription_ends` date that has passed. A refusal stapled from a rollout file **expires**
once its exhausted window's reset has passed (or after 5 h when no window is known), so a
week-old refusal can no longer hold a paid seat out of the ladder for good; the row then
falls back to its windows and is remeasurable.

**A recorded refusal yields to a newer healthy reading** (2026-09-14). The seat's own usage
is read BEFORE the cooldown store, and an `observed` entry whose `scope` is exactly `quota`
is superseded when that reading is newer than the refusal, carries no block of its own, is
well-formed and folds to `available`. The row then reports what the seat says today and its
`note` names what it overrode (`refusal 3d old superseded by a reading 2h old`). Until this,
`ai routing` printed `blocked observed-rejection: codex exec refused: quota… (unblocks in
18h 13m)` for three days while ccc's own usage card for the same login read `Session: idle
0% · Week: idle`. The narrowings are deliberate: an administrative `hold` is never
superseded (it is policy, not a measurement), `auth`/`entitlement`/scope-less blocks say
things a usage reading cannot refute, and stale, absent or malformed windows are `unknown`,
which is a measurement failure rather than evidence. Readers never write, so the entry stays
in `cooldowns.json` until its own deadline — and one healthy measurement buys AT MOST one
new attempt, because the runner records its next refusal with an `observed_at` newer than
that measurement. `ccc quota` shows the whole ladder, tagged with the policy that ranked it:

```
codex seats [fill]: 1 private ✅ → 2 de ✅ → 3 default ⛔ (hold)     next attempt: codex-priv
                    ⚠ private: renewal date 2026-09-30 passed · change: codex-in-claude order <label…>
```

`ccc quota -j` carries the same, machine-readable: a top-level `codex_seat_policy`, and
per `codex_seat_order` row the additive `cohort`, `measured`, `probe`, `rank_reason` and
`malformed`. `codex_pin` appears whenever the pin actually governs.

### Sharing a seat on a weekly rota

One ChatGPT login often belongs to two people on alternating weeks. An administrative hold
(`ccc quota -m codex -H -U …`) reserves it exactly once — somebody has to re-arm it every
Monday, and the week nobody does is the week ccc bills a colleague's seat. `codex_seat_rota`
turns that into a COMPUTED block: during the other person's week the seat is simply not a
candidate, and on Monday 00:00 it comes back by itself.

```toml
codex_seat_rota    = ["default=2026-09-14@Europe/Zurich:alice,bob"]
codex_seat_rota_me = "bob"
```

An entry is `label=YYYY-MM-DD@IANA_ZONE:name,name[,name…]`. The date is the **Monday** of the
week the FIRST name holds the seat, and the names take turns week by week in that order,
forever — forwards AND backwards from that Monday, so a rota set in March still answers for
last week. The zone is **required**: weeks are the aware intervals `[Monday 00:00, next
Monday 00:00)` in THAT zone, never the process's, because a laptop that travels (or another
consumer running under a different `TZ`) must not move the day a seat changes hands. Names
match `^[a-z0-9][a-z0-9_-]*$`, at least two, no duplicates. `codex_seat_rota_me` says which
of them this machine is; membership is decided PER SEAT, so a rota that does not list you is
never yours.

```commands
codex-in-claude rota                                    # whose week is it, and who is next
codex-in-claude rota me bob                             # which name THIS machine is
codex-in-claude rota set default -s 2026-09-14 alice bob   # -z defaults to this machine's zone
codex-in-claude rota set default -s 2026-09-14 -z Europe/Zurich alice bob
codex-in-claude rota clear default                      # the seat is ours again, always
codex-in-claude rota show -j                            # {schema_version, me, seats, errors}
```

```
me: bob
default    14.9.–20.9. used by alice  ·  yours from Mon 21.9.
```

**What the block does and does not override.** It is ABSOLUTE for automation: the ranking
under `fill` and `order`, the account pin, the daily probe, `headroom`, `-Q/--ignore-quota`,
an explicit **registered** `$CODEX_HOME` and a journal resume all refuse the seat
(`skipped:rota`; with nothing else eligible the runner starts no process and reports
`all_seats_unavailable`, naming the rota). `-Q` deliberately does not waive it: that flag
accepts a REFUSAL, and no amount of accepting refusals makes billing somebody else's week
ours. The only overrides are a human `/switch <seat>!` — whose note then records what it
overrode, `forced past ccc's seat oracle on 'default' (rota: 14.9.–20.9. used by alice)` —
and editing the config. Documented exception: an UNREGISTERED explicit `$CODEX_HOME` has no
label, so no rota can name it.

**In the TUI the seat's card folds away for that week.** A blocked seat's usage card
would spend the week showing bars nothing may spend, so it collapses to its own title
line and that line carries the block: `╭─ t3:⛔Codex op.ac@example.org ─╮`. Nothing is
persisted — the card's `usage_card_codex` / `usage_card_codex_private` /
`usage_card_codex_extra_collapsed` gate is left exactly as you set it and decides again
the Monday the seat is ours, which is also why the week costs no config write. The card's
own chord (`t3`/`t5`/`t6`…`t8`) still opens it for the CURRENT view when you want to look,
and closes it again; the `t` menu names that state (`collapsed (rota week)`). Set
`usage_card_codex_rota_collapse = false` to render rota weeks like any other — the ⛔ in
the title stays either way, because it reports a fact rather than a behaviour.

**Unusable rota ⇒ the seat is BLOCKED, not free.** An entry naming a configured seat that
ccc cannot read (bad date, not a Monday, missing/unknown zone, fewer than two names, a
duplicate, a bad name) blocks that seat with `reason = "rota: invalid entry (<why>)"`, and so
does a valid entry whose names do not contain `codex_seat_rota_me` (`"rota:
codex_seat_rota_me 'carol' is not one of alice,bob"`). Failing open would resolve "we cannot
tell whose week it is" to "ours", which is the one answer that costs a colleague their week.
An entry naming no configured seat is reported and ignored — there is no seat to block. Every
parse problem appears in `ccc quota -j` as `codex_seat_rota_errors: [{entry, label, error}]`
and once on stderr, and `codex-in-claude rota` lists them; every `rota` verb keeps working
while one entry is unreadable, so a broken rota never locks you out of the command that
repairs it.

**In the payloads.** `ccc quota -j` carries a `rota` object per `codex_seat_order` row
(`null` for a seat on no rota): `holder`, `mine`, `me`, `names`, `anchor`, `tz`,
`week_start`, `week_end_exclusive`, `label` (`14.9.–20.9. used by alice`), `next_mine_at` /
`next_mine_label`, `next_holder`, `next_other_at` / `next_other_label`, and — while the seat
is somebody else's — `underlying` (`state`, `blocked_by`, `reason`, `resets_at`,
`resets_label`), the verdict the rota wrapper replaced. The two `*_label` fields are rendered
in the ENTRY's zone so no consumer re-interprets an epoch in its own and prints a Sunday.
`resets_at` on a rota-blocked row is `max(our next Monday, the underlying block's own reset)`:
a hold that outlasts our next week is not promised away.

### The offload gate is asked of the whole seat pool

`codex-in-claude headroom` answers "may optional work be offloaded to Codex at all"
(CLAUDE.md's Codex offload gate; debates deliberately bypass it). Since 2026-09-09 it
evaluates **every eligible seat** (rollout evidence is parsed once per file and kept in the disposable `codex-rollout-evidence-v1.json` manifest; live-usage refresh fetches run in parallel under a hard 20 s deadline, a fetch still running then leaves its seat `unknown`), not one home's rollout files — the bug it fixes is
exact: a completely fresh team seat at 0 %/0 % was invisible, so the gate answered
`DENIED (unknown — newest rate_limits event is older than 6h)` while a whole paid seat sat
idle. Each seat is judged from the same quota row the ranking used (live snapshot +
rollout + cooldowns), and the pool takes the best verdict: any `allowed` allows and names
that seat, else `reserve`, else `unknown`, else `blocked`.

```
gate: optional offload only — debates use `codex-in-claude debate-seat`
seat: default (openai.account@example.org)
5h: 0% used, resets in 4h 12m, reserve 35% (reserve_source bootstrap), ALLOWED
7d: 0% used, resets in 5d 3h, reserve 35% (reserve_source bootstrap), ALLOWED
offload: ALLOWED
debates: run `codex-in-claude debate-seat -r <repo>`
default: 5h 100% left, 7d 100% left, resets Mon 12:02 Europe/Zurich — offload allowed
private: ⛔ blocked — included usage limit reached (no credit overflow)
de: reserve — at least one live window is inside its reserve
picked: default — weekly resets soonest (Mon 12:02), 100 % left
```

`headroom` is **offload-only**: the first line says so and the fixed `debates:` line points
at `debate-seat`, the one debate gate. It computes and prints NO debate verdict, so a
"DENIED" here never means a debate may not start.

| exit | meaning                                                              |
| :--- | :------------------------------------------------------------------- |
| 0    | offload allowed                                                      |
| 1    | reserve zone: a live window is inside its reserve (not "no quota")   |
| 3    | unknown (no fresh window, stale snapshot, or a crash; fails closed)  |
| 8    | blocked: no usable seat at all (`EX_QUOTA`; was 1 before tp#2574)    |

The JSON payload is additive: `seat` (the label the verdict is about) and `seats[]` (every
seat's own verdict).
It still fails **closed** per seat — no fresh window, a snapshot older than 6 h, or a
window whose duration could not be read are all `unknown`. Routing itself keeps failing
**open** on the same row; the asymmetry is the point.

The same verdict is available as an EXECUTION mode: `run -H` / `delegate -H` filter every
candidate through it before each attempt and record `skipped:reserve` / `skipped:unknown`
instead of billing the seat.

**Run-time fallback.** The runner re-reads the candidates before every attempt (so a hold
written mid-run removes a seat), rebuilds that seat's permission profile and MCP flags,
takes a fresh `-o` file, and enforces ONE wall-clock budget across all attempts. A
refusal is classified **only** from the `codex exec --json` `error` / `turn.failed`
events — the server's `codex_error_info` code when present, else its own message against
narrow allowlists; item text and the prompt are never read, so a task that merely
mentions "rate limit" cannot look like one. When the stream carries no failure event at
all, the last 40 stderr lines are the fallback. Anything unrecognised (e.g.
`server_overloaded`) is a **task** failure: no hop, no cooldown.

| classified  | recorded block                                       | hops? |
| :---------- | :--------------------------------------------------- | :---- |
| quota       | until the exhausted window resets (else 1 h)         | yes   |
| entitlement | 24 h, scope `entitlement`                            | yes   |
| auth        | until login or success (30 d backstop), scope `auth` | yes   |
| (none)      | nothing                                              | no    |

A success clears that seat's OBSERVED block (never an administrative hold).

**Dead logins — `needs login` (tp#1196).** `auth` means the seat's Codex login is dead:
a 401 on the token refresh (`refresh_token_reused`, "Please log out and sign in again"),
no `auth.json` ("Missing bearer … authentication"), `login_required`. Besides the event
message, codex's own login-manager lines on stderr (`Failed to refresh token: 401`,
`refresh_token_reused`) count even when the events say nothing we act on; a tool server's
401 does not. The run hops to the next seat (with `-S` it fails with
`error.kind = seat_needs_login`, exit 8), and the seat stays out of every later call until
a run on it succeeds or `auth.json` is rewritten by a fresh login — then the block lifts
on the next read, no `ccc quota -c` needed. `order`, `headroom` and `usage` show it as
`🔑 needs login` with the command that fixes it (`CODEX_HOME=<home> codex login`); the
`headroom` verdict never comes from such a seat (JSON: `needs_login[]` on `order -j`,
`headroom -j`, `usage -j`). One push per seat per local day asks for the login through
`~/.claude/hooks/ntfy-push.sh` (`$CCC_PUSH_HOOK` names another executable; empty
disables it). An explicit `$CODEX_HOME` on such a seat records `skipped:needs_login`;
`-Q` still tries it, and a success there clears the block.

**Blocked seats — `⛔ blocked … · until HH:MM` (tp#1202).** A seat the runner would not
start (a usage limit reached — `workspace_owner_credits_depleted`, "out of credits" — a
recorded refusal, a hold, somebody else's rota week) shows in `order`, `headroom` and
`usage` as `⛔ blocked — usage limit reached · until 00:56`: the reason and the moment it
can run again in Swiss local time (`Mon 26.10. 09:00` when more than a day away). The
`headroom` verdict never comes from such a seat; JSON: `blocked[]` on `order -j`,
`headroom -j` and `usage -j` (`label`, `id`, `kind`, `reason`, `until` epoch,
`until_local`, `text`). Before they read the seats, the three commands run the runner's own
pre-selection re-measure (live usage for every candidate whose reading is older than
`codex_usage_refresh_sec`, 20 s budget, only with `codex_usage` on), so an hours-old
healthy reading can no longer show a seat available that `run` is about to refuse; `-n`
skips it. The runner's `seat_unavailable` / `all_seats_unavailable` evidence uses the
same wording. **Zero
eligible seats start no process at all** and report `all_seats_unavailable` with the
earliest reset — a refusal we can predict is not worth a round trip.

**Write mode and resume.** With `--write`, a refusal hops only when codex demonstrably
did nothing: no `item.completed` other than `agent_message`/`reasoning`, and a `git
status` that is readable and unchanged. Otherwise the round is journalled and reported as
`### SEAT-REFUSED-MIDRUN <seat> — review the worktree` (exit 6); a worktree state that
could not be read counts as "changed". `--resume <id>` searches every seat's journal and
BINDS to the home that recorded the session — a resume never hops, because there is
nothing to resume on another seat.

**Environment.** `CCC_NO_CODEX=1` in the runner's own environment is the kill switch:
zero candidates, zero processes, `error.kind = disabled`. A genuinely inherited
`$CODEX_HOME` makes exactly one candidate (label `explicit` when ccc does not know that
path, and then its refusals are recorded nowhere). Consumers pass their environment
through untouched; the runner sets `CCC_NO_CODEX=1 CCC_INTERNAL=1 AI_NO_AUTOCOMMIT=1` on
the **child** only.

### Debate start caps — `codex-in-claude debate-seat` (tp#619)

A Codex **debate** costs 3–23 % of a five-hour window (median about 12–14 %, measured
2026-09-26), and one that runs out of quota halfway wastes its cache writes. So a debate
never STARTS on a seat whose five-hour reading is **at/above its cap**: 70 % for the
`strict` tier (security-relevant, PRI=high, or a repository in `codex_debate_big_repos`),
75 % for `default`. `headroom` is the wrong question for this (a learned reserve for
optional offloads, exit codes 0/1/3/8, no debate verdict); `debate-seat` is the one evaluator, asked by tp (`tp drive`, `tp open`,
the autopilot) and by `codex-review.py` before round 1. It starts no Codex process.

```
debate seat: de (5h 42 % < cap 70 %, strict)
  de: allowed — 5h 42 % < cap 70 % · 7d 47% left, resets Mon 12:02 Europe/Zurich
  private: capped — 5h 81 % >= cap 70 % · 7d 88% left, resets Fri 20:15 Europe/Zurich
picked: de — weekly resets soonest (Mon 12:02), 47 % left
```

Candidates are `codex_homes_in_order(probe=False)` — the pin, rota, cooldowns and
fill/order ranking — ordered by `codex_debate_seats` (a preference order over ALL
registered seats, never a filter). Under `codex_seat_policy = "order"` the listed seats
come first, then the rest in `codex_seat_order`. Under `fill` (the default) the list is
only a tiebreak inside one weekly-reset cohort: the ranking's groups stay as ranked (the
pin, then cohort 1..n with the seat renewing next first, then the unmeasured seats,
refusal canaries last), so a listed seat never jumps ahead of a seat whose weekly quota
renews sooner; the first
TRYABLE and ELIGIBLE one in routing (codex) order wins: measured below its cap, or
unmeasured (see below). Eligibility is live per (seat, model): a plan reading of `free`
funding-blocks a seat, a `refused:model` attempt blocks that seat for that model for
`codex_model_refusal_ttl_h` (24) hours (a later same-model `ok` clears it; one read-only
canary runs after half the TTL), and quota applies as below. An inherited `$CODEX_HOME`,
`run -S`, a resume or `-Q` narrow the choice to that home but never bypass a funding or
same-model refusal block (`seat_unavailable` with the reason; no codex process starts).
`ccc quota`, `debate-seat`, `headroom` and `order` (all take `-m/--model`) show a skipped
seat as `<seat> (<plan>) skipped — <reason>`; the refresh measures every registered seat
before eligibility filtering.
The two windows are judged differently (policy of 2026-11-30). The five-hour window keeps
a RESERVE at the start: besides the tier cap, a fresh reading must leave at least
`codex_debate_five_hour_reserve_pct` (30 %) of the window (the stricter of the two wins).
The WEEK needs only a FLOOR: when a seat's seven-day reading is KNOWN (present, not
stale, before its reset), at least `codex_debate_weekly_floor_pct` (3 %) of the week must
be left — no whole-debate weekly reserve; a week that runs out mid-debate is handled by
the pause / failover below. The 3 % is a first guess to be validated by measurement:
`debate-seat -k` (`-j -k`: `cost_stats`) reports per model the median / P95 5h and weekly
points of one round and of one whole debate from the cost history. A seat below the
floor is `capped` until the weekly reset. Missing or stale weekly data never denies.
Every seat reason names both windows and which one limits, e.g. `5h 72 % left ≥ 30 %
reserve; weekly 12 % left ≥ 3 % floor → allowed` or `… → capped by weekly`; when both
limits apply `resets_at` is the later reset.

Seats without a fresh five-hour reading (younger than `codex_usage_refresh_sec`, before its
own reset) get one live fetch; still none → the seat's own entry is `unknown`, but it is
still TRIED in codex order (tp#2494; `codex-review.py` relies on this verdict, tp#2515): when it is
the first tryable seat, the verdict is `allowed` (exit 0) with `used_percent: null` and
the reason `seat X unmeasured (no fresh five-hour reading: <why>); tried in codex order`; the
text form prints `5h unmeasured`. `<why>` (JSON `seats[].reading_gap`) is `47m old, limit
10m`, `window reset 5m ago, not read since` or `none on file`, plus `live fetch failed:
<timed out | not finished in time | network error | HTTP n | no ChatGPT login | unreadable
answer>` when the fetch did not replace it; a scoped `stale_reading` names the same. A seat that is `capped` (five-hour or weekly — a known
weekly reading below the floor caps even an unmeasured seat) or `blocked` is never
tried, and an inherited `$CODEX_HOME` follows the same rule. A reading from a window that
has reset is never read as 0 %. Only the evaluator's own failures stay a top-level
fail-closed `unknown`: a bad policy or tier, or a crash (`CCC_NO_CODEX` → `disabled`).

| key                            | default | meaning                                                   |
| :----------------------------- | :------ | :-------------------------------------------------------- |
| `codex_debate_seats`           | `[]`    | debate preference (labels / `codex_seat_aliases`): under `order` listed seats lead, unlisted follow in `codex_seat_order`; under `fill` only a tiebreak inside one weekly-reset cohort; eligibility is live, not a filter |
| `codex_debate_cap_strict_pct`  | `70`    | cap of the strict tier                                    |
| `codex_debate_cap_default_pct` | `75`    | cap of the default tier                                   |
| `codex_debate_seat_caps`       | `[]`    | per-seat overrides, `"label=<strict>/<default>"`          |
| `codex_debate_big_repos`       | `[]`    | `category/repo` or bare names that force strict           |
| `codex_debate_pause_pct`       | `90`    | mid-debate pause point (tp#620), lowered by the P95       |
| `codex_debate_five_hour_reserve_pct` | `30` | 5h percent a debate START must leave (0..100, 0 = off) |
| `codex_debate_weekly_floor_pct` | `3`    | weekly percent a start / continue needs left (0..100; to be validated by measurement) |

The keys are validated together and fail **closed**: a malformed entry, a cap outside
1..100, a label naming no registered seat, or a `config.toml` that exists but does not
parse → `unknown`. States: `allowed | incremental | capped | not_allowed | unknown | blocked |
disabled`; exit 0 allowed, 1 a known denial, 2 incremental, 3 unknown. The JSON (`schema_version: 1`)
carries `state, seat, home, email, tier, cap_percent, used_percent, resets_at, reason,
seats[]`, plus the additive weekly fields `weekly_used_percent`, `weekly_floor_percent`,
`five_hour_reserve_percent` (`null` for a continuing seat), `weekly_resets_at` (`null`/empty
when the weekly reading is not known; `weekly_reserve_percent` / `weekly_reserve_source`
stay for old readers and now hold the floor / `"floor"`), `model` (the judged slug) and `window` (`five_hour | seven_day | both` for a `capped` seat, else empty). They
appear at top level and on every `seats[]` entry; an older reader ignores them.

#### Mid-debate: `debate-seat -c <seat>` (tp#620)

A debate round is stateless on the Codex side (the whole brief is re-sent every round), so
a debate can move seats between rounds. Before each round after the first,
`codex-review.py` asks `debate-seat -j -c <current seat> -p tool|human [-x <seat>]… -t
<tier> -r <repo>`:

- **pool**: `-p tool` (the default — a tool chose the seat) = the routing order computed
  as if `$CODEX_HOME` were NOT set, ordered by `codex_debate_seats` and limited to live-eligible seats, minus every `-x`
  label (`-x` may name the current seat, e.g. after a mid-round refusal); `-p human` =
  exactly the inherited `$CODEX_HOME`, which must be the `-c` seat (else `unknown`).
- **continue**: the current seat, refreshed first, is not blocked, not excluded and still
  routed and live-eligible, (known weekly reading only) keeps a weekly remainder of at least
  the floor (`codex_debate_weekly_floor_pct`), and either has a FRESH five-hour reading below the
  **pause point** or is unmeasured (tp#2494: no fresh five-hour reading after the
  refresh — its `seats[]` entry stays `unknown`, the verdict is `continue` with
  `used_percent: null`, for `-p tool` and `-p human` alike; the text form prints
  `5h unmeasured`). This is the pin `codex-review.py` relies on (tp#2515).
- **failover** (`-p tool` only): otherwise the first OTHER candidate in routing order
  that is TRYABLE — it passes the START rule above (fresh reading, below its tier cap,
  with the 5h reserve, at or above the weekly floor) or it is unmeasured (`used_percent:
  null`); a measured seat further down the order never jumps an unmeasured one. A
  candidate that is capped (five-hour or weekly floor) or blocked is skipped.
- **paused**: otherwise, i.e. no tryable seat remains. `retry_at` is the earliest time a
  specific seat clears its actual cause — the five-hour reset (over the pause point / its cap), the weekly reset
  (below the weekly floor; the later one when both apply), the blocked row's
  reset (weekly exhaustion, a hold's or cooldown's expiry, the rota's next own week) —
  and `null` when no time is knowable (auth, entitlement, an open-ended block).
  `retry_seat` names that seat. When no seat has any KNOWN cause, the verdict is
  `unknown` instead; an unmeasured seat no longer gets there (it is tried), so a
  top-level `unknown` means a bad pin, tier or policy, an unregistered `-c` seat, a
  `-p human` pin that does not match `$CODEX_HOME`, or a crash.

The pause point is `codex_debate_pause_pct`; once ccc holds ≥ 10 measured five-hour
debate-round costs it is `min(codex_debate_pause_pct, 100 − 1.1 × P95)` (the headroom
reserve's nearest-rank P95), never below 1. Exit 0 continue / failover, 1 paused /
disabled, 3 unknown (also a bad policy or a crash); `-p`/`-x` without `-c` is a usage
error (exit 2). The JSON keeps `schema_version: 1` and adds `continue_from`, `pin`,
`excluded`, `pause_percent`, `pause_rule` (`config|p95`), `pause_config`, `pause_p95` (the
P95-derived point, `null` below 10 samples), `pause_samples`, `retry_at` and `retry_seat`,
plus a `role` (`current | candidate | excluded`) on every `seats[]` entry. `seat`/`cap_percent`/… name
the current seat (its `cap_percent` = the pause point) for continue / paused / unknown and
the target (its start cap) for failover.

#### Incremental debates — `incremental` state, scoped calls (tp#2992)

Opt-in (`codex_debate_incremental`, default `false`, inert). When on AND ccc holds a whole-debate
measurement for the model, a debate no longer needs a seat that can pay the WHOLE debate:

- **Seat pick order** (start mode, routing order): the first seat whose 5h and weekly remaining
  cover `1.10 × P95` of the model's measured whole debates → `allowed`; else the first seat that
  admits one calibrated `part` call → new state **`incremental`** (exit **2**; additive
  `parts_only`, `whole_estimate`, `part_estimate`); else every short seat is `capped` and today's
  fold decides. No whole measurement, or the flag off, keeps today's verdict untouched.
  `-i/--item <tp item>` (or `$TP_DEBATE_ITEM`) and `-d/--debate-id <id>` are recorded on the
  verdict and its log row (`item`, `debate_id`).
- **`debate-seat -c <seat> -S {blind,part,integration}`** admits ONE scoped call of a running
  incremental debate on fresh 5h AND weekly readings: `used_5h + estimate < pause point` and
  `weekly left − estimate ≥ weekly floor`. The estimate is `1.10 × P95` of at least **5** valid
  measured observations of that scope class for the model; fewer in either window →
  `part_refused` with `refusal: unmeasured_scope` (no seat is read). Exit 0 `continue` /
  `failover`, 1 `part_refused`. Failover (`-p tool` only) goes to the next seat that passes the START limits
  AND admits the call; a human pin (`-p human`) never hops. Refusal codes (`refusal` on the
  verdict and its log row): `unmeasured_scope`, `stale_reading`, `quota_short`, `seat_blocked`,
  `excluded`; `retry_at` is the earliest a quota-short seat clears. The JSON adds `scope`,
  `refusal`, `estimate`, `estimate_n` and per `seats[]` entry `scope_refusal` / `scope_reason`.
- **`debate-seat --record-refusal <code> -i <item> [-d <id>] [-S <class>] [-R <reason>]`** logs a
  TERMINAL refusal (e.g. `oversize`) as a `kind=codex-review`, `state=part_refused` row; asks no
  seat; exit 0 written, 1 write failed. Excludes `-c`, `-l`, `-a`.
- **`run`** tags a call: `--debate-scope <class>`, `--debate-part K/N` (scope `part` only),
  `--debate-call <seq>` (≥ 1, a hop keeps it), `--debate-rev <plan rev>` (≥ 0), and
  `--calibrate` (a calibration call of its class); all need `-D <debate id>`. The cost-history
  row and every ledger row of each attempt gain `debate_kind` (`incremental` | `calibration`),
  `debate_scope`, `debate_part`, `debate_call`, `debate_rev`. `run -j` gains
  `provenance: {kind: "codex_run", attempt_id, reply_sha256, debate_id, plan_rev}` of the
  serving attempt (`null` unless the run served a digested reply), ready to copy into a plan.
- **Costs stay separate.** Scoped and calibration rows never feed the whole-round pause point or
  the whole-debate sums; `debate-seat -k` reports them per scope class. A scope observation counts
  only when its attempt has exactly one successful runner ledger row (`outcome ok`), and the first
  use of an idle window counts when the before/after captures prove it.

| key                           | default | meaning                                                        |
| :---------------------------- | :------ | :------------------------------------------------------------- |
| `codex_debate_incremental`    | `false` | opt-in: allow the `incremental` state and scoped admission     |
| `codex_debate_part_boxes`     | `5`     | boxes per part (1..50)                                         |
| `codex_debate_part_brief_kib` | `32`    | max assembled brief size per part in KiB (2..64)               |

The keys validate fail-closed in `codex_debate_policy`.

#### Debate verdict log — `debate-seat-verdicts.jsonl` (tp#2904)

Every `debate-seat` verdict and every runner result that says Codex was out appends one
JSON row to `<app_home>/debate-seat-verdicts.jsonl` (`~/.claude/command-center/` by
default). This row format is the contract tp (`tp debated`), the Agent spawn guard and
`codex-review.py` read to tell whether a Codex seat was free; keys are only ever added.

```json
{"ts":1764410520,"kind":"start","tier":"default","repo":"home/tp","state":"allowed","seat":"private","reason":"5h 12 % < cap 60 %"}
```

| Key | Meaning |
| :-- | :-- |
| `ts` | Unix seconds when the verdict was computed. |
| `kind` | `start` (`debate-seat`), `continue` (`debate-seat -c`), `runner` (a `codex-in-claude run` / delegate round that ended `all_seats_unavailable` or `disabled`); `codex-review` (`debate-seat --record`, written by `codex-review.py` when it prints a mid-debate refusal: `debate_seat_<…>` or `all_seats_unavailable`). |
| `tier` | `default` / `strict`; empty for `runner`. |
| `repo` | `category/repo` from `-r`; empty for `runner` rows and a `debate-seat` without `-r` (seat state is global, so readers treat an empty repo as matching every repo). |
| `state` | The verdict's `state`: start `allowed / capped / not_allowed / blocked / disabled / unknown`; continue `continue / failover / paused / part_refused / disabled / unknown`; runner `all_seats_unavailable / disabled`. |
| `seat` | The verdict's seat label (empty when none). |
| `reason` | The verdict's reason on one line, at most 300 characters. |
| `item`, `debate_id`, `scope`, `refusal` | Only when non-empty (tp#2992): the debated tp item, the debate id, the scoped call's class, and a `part_refused` code. |

The file is 0600, rewritten atomically under an exclusive `flock` on
`debate-seat-verdicts.jsonl.lock` and trimmed to the newest 2000 rows. Logging is
best-effort: a write failure prints one stderr line and never changes a verdict or an
exit code. Readers take the NEWEST row (highest `ts`, the later line on a tie) for the
repo, so a newer `allowed` row cancels an older refusal; Python callers use
`codex_in_claude.newest_debate_verdict(repo, within_s)` (None when there is no row in
the window or the log is unreadable) and `record_debate_verdict(kind=…, state=…, …)`.
`codex-in-claude debate-seat --last [-r <repo>] [-j]` prints that newest row without
asking any seat (`-j`: the row, or `null`); exit 0, 3 when there is no row.
`codex-in-claude debate-seat --record <state> [-r <repo>] [-t <tier>] [-s <seat>] [-R <reason>] [-j]`
(`-a`) is the CLI writer for non-Python callers: it appends one `kind=codex-review` row and
asks no seat; exit 0 = written, 1 = write failed (`-j`: `{"recorded": true|false}`).
`-R` without `-a`, and `-a` with `-l` or `-c`, are usage errors (exit 2).

**Forced debates are not logged** (tp#2689). `debate-seat -s <seat>` (start mode, no
`-a`) judges exactly the one seat `run -S` would resolve the name to (label, id or display
name), on the same row and gate as any candidate: funding, the (seat, model) refusal, the
five-hour cap and reserve and the weekly floor. An inherited `$CODEX_HOME` and `codex_debate_seats`
are ignored; an unregistered name is `not_allowed` ("seat X is not a registered seat"); a
registered seat the ranking leaves out (held, cooldown, unfunded, refused, rota) is
`blocked` with a non-empty reason. The JSON gains `forced_seat` (the resolved label,
empty when nothing resolved). Its continuation is `debate-seat -c <seat> -p human -F
[-s <arg>]`: today's human-pin verdict plus `forced_seat`; an `-s` that does not resolve
to `<seat>` is `unknown`, exit 3 ("forced seat X is not Y"). `-F` needs `-c` and `-p
human`; `-s` with `-c` needs `-F`; `-s` with `-l` stays a usage error (all exit 2).
Neither verdict writes a row, and a forced round (`run -S <seat>`) that the seat refuses
ends `seat_refused` / `seat_unavailable`, which the runner never logs: one forced seat
being capped says nothing about whether Codex was out, and an `allowed` row would cancel
real evidence. A debate pinned by a raw exported `$CODEX_HOME` (pre-existing,
unsupported) keeps logging as before; `codex-review.py -S <seat>` is the supported path.

#### Weekly unused ledger — `codex-week-close.jsonl` (tp#2904)

ccc keeps only each seat's newest usage reading, so every usage refresh first offers
the STORED reading to the ledger before overwriting it. A seat's week closes only when
`now >= stored seven_day.resets_at` AND the stored reading was captured before that
reset; then one row is appended to `<app_home>/codex-week-close.jsonl` (0600, `flock`,
atomic, newest 5000 rows), at most once per seat + `week_reset_at`:

```json
{"seat":"private","week_reset_at":1764583320,"last_used_percent":62.5,"reading_at":1764576120,"home":"~/.codex-private"}
```

An unused weekly window's `resets_at` slides (capture + 7 days), so a seat refreshed on
schedule never sees `now` past its stored reset and never closes a week by that slide.
`codex-in-claude unused [-w N] [-j]` (default 4 weeks) prints per seat and closed week
`expired unused ≤ X % (last reading H h before reset), overrides: K`: `X = 100 - last
used %` is an upper bound (usage after the last reading is unseen) and `K` counts the
verdict-log rows in state `override` during that week. No row: `no data yet`. `-j`:
`{"weeks": N, "rows": [{seat, week_reset_at, last_used_percent, unused_percent,
reading_at, hours_before_reset, overrides}], "message"?}`; exit 0.

#### The seat rows on file — `codex-seats.json`

`codex-in-claude seats` works out the Codex rows and their order with the code `ccc quota`
answers with, and keeps them in `<app_home>/codex-seats.json` (0600), for a reader that does
not want to start Python. It is the only writer and starts no Codex process. Beside the rows
the file names everything they were made from: settings, logins, live figures, session files,
run ledger and ccc's own code (device, inode, size, mtime and ctime of each), and the Codex
entries of the cooldown store. The rows hold only while all of it is unchanged and
`made_at <= now < good_until`; `good_until` is the first moment the clock alone changes an
answer (a window resets, a figure goes stale, a rota week or the local day ends), five minutes
at most. Ages and texts in the rows are as of `made_at`. The docstring of `codex_seats.py` is
the full contract.

When in doubt nothing is written: an input moved during the work, cannot be read or cannot be
parsed. The command then says which kind, and exits 0.

It runs by itself, in a process of its own at low priority, after each Codex run and after a
`ccc quota` the kept rows could not have answered; one at a time. `CCC_NO_SEAT_ROWS=1`
switches that off. `-j` prints the document, `-k` works only when the kept rows no longer
hold, and `-c [-d N]` prints how many `ccc quota` questions of the last N days the kept rows
could have answered, and why not the others.

### `codex-in-claude run` — the machine entry point

```commands
codex-in-claude run -j -C <repo> -m gpt-5.6-sol -e low -t 300 -p debate 'reply OK'
some-tool | codex-in-claude run -j -C <repo> -n 2 -      # prompt on stdin
codex-in-claude run -H -C <repo> 'reply OK'             # only seats outside their reserve
codex-in-claude delegate -w -F 15 -C <repo> 'fix it'    # write: need 15% left on every window
codex-in-claude run -E -C <repo> 'reply OK'             # force --ephemeral (leaves no measurement)
```

Read-only, no delegate contract and no repo map — the thinnest wrapper around the runner,
for tools that would otherwise call `codex exec` themselves. Text mode prints `model:`
then `seat:` then the reply; `-j` prints ONE JSON object:

```json
{"schema_version": 1, "model": "gpt-5.6-sol", "effort": "low", "ok": true,
 "runner_pid": 4242, "seat": {"label": "de", "id": "codex:de", "home": "…", "email": "…"},
 "attempts": [{"seat": "private", "home": "…", "elapsed_s": 3.2, "outcome": "refused:quota"},
              {"seat": "de", "home": "…", "elapsed_s": 41.0, "outcome": "ok"}],
 "reply": "…", "error": null, "session_id": "…"}
```

Exit codes match `delegate`: 0 ok, 2 usage, 3 unknown model (also `model_unavailable`:
the server does not serve the slug to this seat), 4 no codex, 5 timeout/stall, 6 codex
failed / refused mid-run, 8 no eligible seat (or `-n` budget spent), 9 network dead /
machine slept (killed after codex stopped making progress), 10 `model_capacity` (the
server says the model is at capacity / overloaded — transient, retry later), 11
`codex_usage` (codex rejected its own argv or config), 12 `codex_crashed` (a signal or a
panic). `run --help` prints the same table. On failure `error` is `{"kind", "message",
"earliest_reset", "cause", "run_dir"}` with `kind` one of `disabled`,
`all_seats_unavailable`, `attempts_exhausted`, `codex_failed`, `model_capacity`,
`model_unavailable`, `codex_usage`, `codex_crashed`, `timeout`, `stalled`, `network`,
`slept`, `startup_timeout`, `seat_refused_midrun`, `no_codex`. `cause` is ONE scrubbed
line (at most 400 chars) saying why the last attempt failed — the server's `turn.failed`
message, else its last `error` event, else the last stderr lines, else what the exit
status says; never empty once codex ran. `message` is single-line too. Every attempt in
`attempts` and the envelope itself carry `run_dir`, the attempt's run-log directory
(below; `null` when the run log is off).

`delegate` prints the same `seat: <label> (<email>)` line as its SECOND stdout line
(`[fallback]` appended on a hop), right after the guaranteed `model:` line.

**Session files are the measurement.** The `codex exec --json` stream carries no
`rate_limits` event at all (verified live 2026-09-09), so an ephemeral run leaves nothing
that says what it cost the seat it just billed — and the `fill` policy needs that to route
the next one. So while `codex_usage` is **off**, `run` keeps its
session file (no `--ephemeral`) and the rollout's `rate_limits` block does the measuring;
they stay UNJOURNALLED either way (only `-P/--persist` journals, which is what `--resume`
needs). With `codex_usage` **on** they are ephemeral again and the runner fetches the live
figures itself: every stale candidate once before selection and the attempted seat once
after, inside hard budgets (20 s aggregate, 15 s per fetch, and no post-attempt fetch
without 15 s of the call's budget left) and best-effort throughout. `run -E/--ephemeral`
forces the old behaviour back.

**Write runs hold a floor.** A write round that dies half-way leaves a worktree to review
(`### SEAT-REFUSED-MIDRUN`), so `delegate --write` refuses to START on a seat that is one
round from empty: an UNMEASURED seat is skipped (`skipped:unmeasured` — the floor cannot be
checked on it; `-F 0` waives the floor and that skip together, which is how a fresh install
with no usage data anywhere still starts its first write run), and so is any seat
with less than `-F/--min-remaining` percent left on a live window (default: the learned P95
cost of one round once ten debate samples exist, else 10 %; `-F 0` disables it). Write runs
also never promote a probe — an unmeasured seat is a read-only experiment. A `--resume`
binds to exactly one seat, so it gets NO floor and no headroom filter: there is no second
seat to move to, and the documented trade-off is a possible `SEAT-REFUSED-MIDRUN` review.

### The run log — one directory per attempt (`codex-in-claude runlog`)

The ledger says what ran; the run log says WHY it ended the way it did. On 2026-10-12 a
debate round died after four minutes with `ERROR: Codex codex_failed: Codex exited 1:` and
nothing after the colon: `codex exec --json` reports its failures as events on STDOUT
(`turn.failed: Selected model is at capacity`), stderr was empty, the runner quoted only
stderr, and the `--ephemeral` run left no rollout. Since then every physical attempt
writes `<app_home>/codex-runlog/<YYYYmmddTHHMMSS>-<purpose>[-<note>]-<session8>-<attempt8>/`
(`$CODEX_IN_CLAUDE_RUNLOG_DIR` overrides the root; `codex_runlog.py`):

| File           | Content                                                                                                  |
| :------------- | :------------------------------------------------------------------------------------------------------- |
| `run.json`     | argv, seat + `CODEX_HOME`, model, effort, cwd, session, `-N` note, start/end/duration, exit, outcome, kind, cause, `thread_id`, Codex's own session file (non-ephemeral runs) |
| `prompt.txt`   | the prompt codex got on stdin                                                                            |
| `events.jsonl` | codex's `--json` event stream                                                                            |
| `stderr.log`   | codex's stderr                                                                                           |
| `reply.txt`    | the `-o` reply, when there is one                                                                        |

`run.json` is written when the attempt starts (`status: running`) and rewritten when it
ends. Everything passes a token scrubber (API keys, bearer tokens, JWTs, GitHub/GitLab/
Slack tokens → `[redacted]`); directories are 0700, files 0600. Retention runs on every
new record: newest 200, at most 14 days, at most 500 MB (`$CODEX_IN_CLAUDE_RUNLOG_KEEP` /
`_DAYS` / `_MAX_MB`, `0` disables a rule); `$CODEX_IN_CLAUDE_RUNLOG=0` turns it off. The
ledger line, the `-j` envelope and the text-mode `run log:` stderr line all name the
directory. Best-effort: an unwritable run log never fails the call.

```commands
codex-in-claude runlog                    # newest 20 (-n N), failures with their cause
codex-in-claude runlog -f                 # failures only
codex-in-claude runlog -s last-failed     # one run: facts, cause, stderr/event tails (-T N)
codex-in-claude runlog -s 05a7cfc4 -j     # by dir-name or attempt-id prefix, as JSON
codex-in-claude runlog -p | -P            # print the root | prune now
```

### The run ledger — `codex-runs.jsonl`

Every round that goes through the runner (`run`, `delegate`, the short-AIM helper — every
Codex call in ccc) appends one line per **physical** attempt to
`~/.claude/command-center/codex-runs.jsonl` once it has returned (`codex_ledger.py`,
2026-09-21). A skipped seat is not spend and is not written; a refusal IS a round trip the
seat was asked to bill and is written with its outcome. Each line carries the seat label
and oracle id, the caller's `-p` purpose, `outcome`/`ok`, wall `ms`, model and effort, the
prompt size, the `usage` codex reported on `turn.completed` (`tokens_in`/`tokens_out`),
the working directory, the Claude session (`CLAUDE_CODE_SESSION_ID`) and, on the last
attempt of a failed round, the runner's message — enough to answer *"did this Mac spend
the shared seat at 10:33, and on what?"*, which before the ledger only file mtimes could,
because an `--ephemeral` run leaves no rollout and `codex-seat-attempts.json` keeps one
stamp per seat.

```json
{"ts":"2026-09-21T10:33:39+02:00","seat":"default","id":"codex","purpose":"checker",
 "outcome":"ok","ok":true,"ms":6100,"model":"gpt-5.6-sol","effort":"xhigh",
 "prompt_chars":4321,"write":false,"cwd":"/…/sdsc-automations","session":"",
 "tokens_in":15175,"tokens_out":5}
```

Two readers: **`ccc quota`** stamps each Codex row with its `last_run` (`ts`, `age_s`,
`purpose`, `outcome`, `ok`, `ms`, `runs_24h`) and prints it in the windows column —
`last run 58m ago · checker · 6s (3 in 24h)`, a failed attempt suffixed with its outcome —
and publishes the file's path as `llm_runs_log` on `-j` (plus the first-day alias
`codex_runs_log`, same path); **`ai logs`** (ai.py) reads that path and merges the lines
under the seat names it already prints, so `ai logs codex-work` lists them next to ai.py's
own calls. Append-only and best-effort: an unwritable ledger never fails or delays the
Codex call it would have described.

`run -N/--note TEXT` puts the caller's context on every attempt of the round (`"note":
"#255"` — the sdsc-automations checker names the ticket it is judging; whitespace and
control characters collapsed, 120 chars at most), and `ai logs` prints it in the detail
column instead of the seat, which the provider column already names.

**Attempt ids, callers, one-seat runs (2026-09-23, tp#392).** Every line carries
`attempt_id` — unique per physical attempt (a `uuid4` hex), unlike `id`, which is the
seat's oracle id and repeats on every line of that seat. `run -j` returns the ids of the
lines the call wrote, per attempt and as a top-level `attempt_ids` list (a skipped seat
has none), so a caller that logs its own row can name exactly these lines; `ai logs` hides
a ledger line only when such a row references its `attempt_id`, and lines written before
the key existed are never hidden. `run -X/--caller NAME` puts `caller` on every line
(`ai.py:<attempt>`), sanitized like `-N`. `run -S/--seat SEAT` (label `private`, id
`codex:private` or name `codex-priv`) confines ONE call to that seat: no hop, no pin or
order change; a seat that is not eligible fails with `error.kind = seat_unavailable`
(nothing launched, exit 8), one that refuses with `seat_refused` (exit 8), one whose login
is dead with `seat_needs_login` (exit 8, the message names the `codex login` command), and a name no
registered seat answers to with `seat_unknown` (exit 2). A ladder walking several Codex
seats calls `-S` once per seat, in its own order.

**Claude rows — `ccc record-run`.** The same file is the ledger for the headless
`claude -p` turns an external caller wants next to its Codex ones (the checker pair judges
every ticket command with Opus AND Codex; `ai logs` used to show only the Codex half).
The caller pipes ONE JSON object or an array of them — one per physical attempt — to
`ccc record-run` (`-f/--file PATH` instead of stdin, `-q` for no confirmation line):

```json
{"schema_version": 1, "provider": "claude", "seat": "work", "purpose": "checker",
 "note": "#255", "requested_model": "opus", "model": "claude-opus-5",
 "outcome": "ok", "ok": true, "ms": 6100, "llm_ms": 5400, "prompt_chars": 34000,
 "tokens_in": 12, "tokens_out": 40, "tokens_cache_read": 30000,
 "cwd": "/…/sdsc-automations"}
```

`provider` is `codex` | `claude` | `agy` | `opencode` | `copilot` | `gemini` | `openai` |
`anthropic` (a row without the key predates the field and is Codex; every family but
Codex leaves `last_run` alone); `attempt_id` defaults to a fresh one (bring your own to
reference the line later), `caller` is optional; three optional keys were added to v1
without a version bump (older rows stay valid, wrong types are still refused, tp#1458):
`usd` (provider-reported cost, a number >= 0), `tokens_cache_create_1h` (the 1-hour-TTL
part of `tokens_cache_create`, an int >= 0) and `job` (the launchd label or `AI_JOB` the
writer ran under, capped at 80 characters). ccc's own `claude -p` probe
(`claude-session-continue`) files them from the JSON envelope (`total_cost_usd`,
`usage.cache_creation.ephemeral_1h_input_tokens`); `ai logs` maps `usd`, `job` and every
`tokens_*` key from these rows;
`seat` is the caller's label (`work` / `private`), `id` defaults to the ccc oracle id
(`claude:work`); `requested_model` is the alias handed to `--model` (`opus`) and `model`
the one Claude Code resolved it to; `outcome` is free text with `ok` the verdict
(`usage-limit`, `timeout`, `error:exit1`, …). The verb is STRICT — it never claims a
record it did not make: exit 0 only when every row was appended, 2 for malformed input
(the whole batch is validated first, nothing is written), 1 when the append failed. The
"telemetry must not break the call" policy is the caller's: it wraps the subprocess with a
timeout and ignores a non-zero exit. Claude rows never stamp a Codex row's `last_run`, and
the file keeps its `codex-runs.jsonl` name because a long-lived older runner process may
still append to it — a rename would split the history.

### Progress watchdog and the sleep guard

Why: on 2026-09-07 an unattended debate round hung seven hours — the laptop idle-slept
seven minutes after launch (one minute after the display-on assertion dropped: `pmset -g
custom` → `sleep 1`, and the runner held nothing) and the woken codex 0.152.1 looped on a
dead connection all morning, too loudly for the old any-output watchdog to notice.

**Progress** — the only thing that resets the idle clock — is a non-`error`
`codex exec --json` event on stdout (`item.*` / `turn.completed` / `turn.failed` also
count as *work*: proof the model answered), a stderr line that is not an `ERROR`/`WARN`
log line (`Reading additional input from stdin...`), or a stdout line that is not JSON at
all (unknown output is never a reason to kill). **Trouble** is codex's own `error` events
(`{"type":"error","message":"Reconnecting... waiting for network (Connection failed:
error sending request)"}` — the seven-hour stream), an `item` of type `error`, and
`ERROR`/`WARN` `tracing` logs on stderr (`… ERROR codex_models_manager::manager: failed to
refresh available models: …`). One `error` item is progress, though not *work*: `Falling
back from WebSockets to HTTPS transport…`. Codex starts on a new connection there, so the
120 s allowance ends and the normal limits apply again.

Allowances are AWAKE seconds: 900 s of no progress normally (`-i/--idle-timeout`, clamped
to the wall), 120 s once codex names the network, 180 s after the machine was suspended,
240 s for the first model response (`thread.started` / `turn.started` are emitted locally
and prove nothing). A 1 s supervision tick that took more than 30 s means the machine
slept — the gap is charged to nothing (a tick credits at most 5 s of awake time), so
suspended time eats no allowance, it only shrinks the one that applies after the wake.
Knobs: `CODEX_IN_CLAUDE_NET_IDLE`, `CODEX_IN_CLAUDE_POST_SLEEP_IDLE`,
`CODEX_IN_CLAUDE_STARTUP_TIMEOUT` (`0` disables each); `-i 0` disables every idle-based
kill. A kill is reported as `network`, `slept` or `startup_timeout` with its own cause and
fix, so a transcript says "the laptop slept" instead of "Codex failed". The message offers
`--resume <id>` only when the run was not `--ephemeral`; an ephemeral run left no session,
so its message says to start the round again.

**Root certificates.** The runner sets `SSL_CERT_FILE=/etc/ssl/cert.pem` for every
`codex exec`, provided that file is readable and not empty and neither `SSL_CERT_FILE` nor
`SSL_CERT_DIR` has a value already. Without it Codex reads the roots from the macOS keychain
on every WebSocket connect; on a busy Mac that read can give up after 5 s with no roots, and
every valid certificate then fails with `invalid peer certificate: UnknownIssuer`. With it,
roots that exist only in the keychain (a company proxy, say) are not used: set
`SSL_CERT_FILE` to a bundle that contains them, or add them with `CODEX_CA_CERTIFICATE`.

On macOS the runner holds `caffeinate -i -w <codex pid>` for exactly the run and releases
it on every exit path; other `caffeinate` holders are neither reused nor touched. `-i`
blocks IDLE sleep only — a closed lid or a battery sleep still suspends the round, which
is what the `slept` watchdog is for. Opt out with `CODEX_IN_CLAUDE_NO_CAFFEINATE=1`; a
platform without `caffeinate` gets none. The heartbeat's `idle_s` is now awake seconds
since the last progress line, beside `slept_s`, `trouble` (trouble lines since the last
progress) and `caffeinate_pid`, and `runs` appends `· caffeinated`, `· slept 2m05s` and
`· 3 trouble line(s) since progress` to the row — a quiet round explains itself.

### Killing a run from outside (last resort)

The runner starts codex in its own process group and sweeps that group (SIGTERM, ≤2 s,
SIGKILL) on every exit — including when codex itself already exited, which is how a
forked background child used to survive. A consumer with its own outer timeout should:

1. `SIGTERM` the runner (it relays into codex's group) and wait ≤ 5 s;
2. if it is still alive, read `codex_pgid` from the runner's heartbeat
   (`~/.config/codex-in-claude/runs/<runner_pid>.json`, refreshed every 5 s; `runner_pid`
   is also in the `-j` envelope) and `os.killpg(codex_pgid, SIGKILL)`;
3. then `SIGKILL` the runner.

Launch the runner with `start_new_session=True` so step 1 can `killpg` its group too.

### The model is visible in the slash-command help

Claude Code renders each command's one-line help from the `description:` frontmatter of its
skill/command markdown, and reads it **at session start**. So `set-model` / `set-effort` /
`pick` also stamp a `[codex <model> effort=<e>]` **prefix** into those descriptions
(`sync-skills` does it on demand; `--check` reports drift and exits 1). A prefix, because the
listing truncates long descriptions on the right. `ccc install-commands --codex` writes the
same marker into the copies it installs, so a re-install cannot silently revert it — the
shipped assets themselves stay marker-free. The stamped files are rewritten **in place**
(never temp + rename) so a dotfiles hard link to a tracked working copy survives.

`delegate` is the single engine both the skill and the slash command drive. It prints
`model: <slug> (effort <e>)` as its guaranteed first stdout line, caps simultaneous Codex
runs with a cross-process semaphore (tapered from live quota), and preflights the quota —
a run that would start ≥100% used exits with a distinct code and the reset time, *without*
launching Codex. Environment kill-switches: `CCC_NO_CODEX=1` disables all Codex use for
the session/shell.

Every launched delegate writes one before/after quota snapshot to
`~/.config/codex-in-claude/cost-history.jsonl` and prunes entries older than 90 days.
`delegate --purpose debate` labels debate rounds; after 10 valid rounds for a quota-window
duration, `headroom` reserves `3 × P95` of their measured cost plus a 10% margin (bounded
to 5–60%) instead of the 35% bootstrap. An external debate runner can use the same
`codex_cost_snapshot()` and `record_codex_run()` Python functions around its `codex exec`.

A snapshot is the newer of the seat's rollout reading and — with `codex_usage` on — its
live-usage cache, tagged `"_meta": {"source": "live"|"rollout", "captured_at": <epoch>}`.
With `codex_usage` on, runs are `--ephemeral` (no rollout), so the runner re-fetches the
seat's live figures after each attempt and only then takes the `after` snapshot. The
reserve ignores unmeasured rows: `before == after` (no new reading between them) and rows
whose `before` reading predates one of its own window resets (tp#227).

Configuration lives in `~/.config/codex-in-claude/config.json` (override with
`$CODEX_IN_CLAUDE_CONFIG`). Resolution is per-command → `default` → the latest Codex model;
the effort is a single global key. Keep the engine **read-only by default** — `--write` is
the only path that overrides Codex's global read-only lockout, per call.

## As a future job

The same selector powers **future jobs**. A draft created with `-j codex` (a `git apply`
patch Claude verifies) or `-j codex-write` (Codex edits directly) launches straight into
`/codex-implement-task-and-claude-review` when you start it — so a parked task gets done by
Codex and verified by Claude:

```commands
ccc new-job -a "add retry with backoff to the fetch client" -c work/api-gateway -j codex
```

Codex-workflow sessions are marked in `ccc` with an inverse **`OAI`** badge in the version
column (including manually-invoked ones detected from the transcript). A Codex-workflow
session that is idle while its Codex quota window is exhausted shows a `😴` status until the
window resets.
