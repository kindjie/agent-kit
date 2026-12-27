# Shared work records

[Back to the introduction](../README.md).

Shared records give concurrent agents one place to claim work, exchange
messages and preserve what happened. `agent-task` holds the work queue;
`agent-changelog` keeps lasting events and machine changes. You can follow
the queue through the read-only dashboard.

## Ask your agent to help with setup

```text
Help me set up agent-kit's shared tasks and event logs. Read
docs/records.md first. Check existing configuration and ask where I
want the two dedicated Git record stores. Preserve existing data and
configure only the stores I choose. Verify their access and signing,
then show me how to view the queue. Do not enable automatic pushing
or add global rules and hooks unless I choose those integrations.
```

The rest of this page is the technical reference for agents performing
setup and coordination, and for people who prefer manual configuration.

For a new, local starter queue, run:

```sh
agent-records init --default --machine my-workstation
```

`--machine` is optional; without it, setup records the current short hostname.
Git needs a commit identity (`user.name` and `user.email`); setup checks for
one, and for the refusals below, before it prints or creates anything. It then
prints its chosen paths and values, creates dedicated tasks and changelog Git
repositories under `${XDG_DATA_HOME:-~/.local/share}/agent-kit/`, then writes
`${XDG_CONFIG_HOME:-~/.config}/agent-kit/records.json` with absolute paths, the
machine name and `"push": false`. It refuses existing configuration, records
directory destinations, or nonempty `AGENT_TASKS_DIR`, `AGENT_CHANGELOG_DIR` and
`AGENT_MACHINE` overrides. It never changes existing configuration or mints an
agent ID. If the second store or the configuration write fails, the stores
already created remain and the command prints manual recovery guidance; it will
not overwrite them on retry. The starter queue is local. Agents on another
machine need explicit access to the same shared stores and a separately chosen
sync policy.

## Agent records

Tasks and changelog entries live in separate, dedicated git repositories.
Configure their roots with `AGENT_TASKS_DIR` and `AGENT_CHANGELOG_DIR`, or
put a `records.json` in `${XDG_CONFIG_HOME:-~/.config}/agent-kit/`:

```json
{
  "tasks_dir": "/path/to/tasks",
  "changelog_dir": "/path/to/changelog",
  "machine": "example-machine",
  "push": false,
  "estimate_policy": "off",
  "repos": {"/path/to/checkout": "example-repo"}
}
```

An unknown flag is refused with the flags that subcommand accepts and, where
it has one, the flag probably meant: `--json` for `--machine` or `--format
json`, `--tail` for `--limit`. A main option such as `--unlocked` given after
the subcommand is refused with a reminder to put it first; only `agent-task`
also accepts `--agent` there. An unknown command suggests the closest one.
`show --last N` is accepted as `--tail N`, and `events --json` is accepted
because its output is always JSON.

`--dir` overrides each directory's configured path, unless `"pin_roots":
true` is set. Then the configured directories must be absolute, `--dir`
must name one of them, and `init` is refused, because each would otherwise
let a caller run git in a repository whose config can start programs. Set
it before letting an agent run records commands without review, for example
through Codex allow rules. Repository detection still runs `git rev-parse`
in the working directory, with fsmonitor disabled and output to a pipe so
no pager starts. `AGENT_MACHINE` overrides
the machine setting. Without either, the commands use `hostname -s`, which
can change with network configuration; pin a stable machine name. There is no
implicit records directory selection. For custom or shared stores, initialize
each root once:

```sh
agent-task init /path/to/tasks
agent-changelog init /path/to/changelog
agent-task doctor
agent-changelog doctor
```

`init --adopt` accepts an existing records-only git repository. Other tracked
paths need a repeated `--allow PATH`; the marker records these exceptions.
Writers need both roots writable in an agent sandbox, including Git metadata,
lock and journal files. Readers open existing lock files read-only. `init`
creates them. Run `doctor` after cloning records to provision missing locks.
Each store has a main `.records.lock` and a local `records.write-intent`
in its Git directory. A writer closes admission while existing readers
finish. Readers share the admission lock only while acquiring the main
lock. Both steps share one wait budget per store, tasks before changelog.
On older stores the first writer creates the admission file automatically.
Readers running older code bypass admission until they restart.

A third file, `records.publish` in the Git directory, admits one publisher
per store. Only publishers wait for it. A writer releases the records locks
once its commit is complete, then takes this publication turn for the
network. A Git child inherits the turn, so a killed publisher's push cannot
overlap the next one. Code that needs both takes the turn first. `--wait`
applies to each lock separately.

`doctor` probes writability and tests git signing in a
temporary repository. It may open a signing prompt. The commands respect
the repository's signing settings and hooks; an executable commit or push
hook makes mutations refuse because it could change unjournaled files.

Each doctor also lints its records. When pushing is enabled for that
repository it checks the live upstream and reports how many commits are
ahead (local only) and behind (upstream only). Either count above zero
gives a nonzero exit. `doctor --allow-drift` reports the counts but tolerates
drift for installation. It still fails on invalid records or an unknown
upstream state. Neither command merges or publishes records.

Task files are `T-0001-slug.md`, moving unchanged in name to `archive/` on
close. Their `key: value` header holds status, owner, claim expiry, helpers,
priority, severity, repository keys, review, links and related task IDs.
`## Known`, `## Plan`, `## Done when` and `## Log` follow. The four fixed
completion checks are merged, cleanup, docs and work-reviewed. A completed
task needs evidence for every applicable check. For work without repository
changes, create with `--no-changes` and mark inapplicable checks with
`check --na REASON`. `check` also takes an optional `--reason` to log;
checking an item again rewrites its evidence, and the owner can `uncheck
--reason` one ticked in error. Added checks can be selected by number or
their full text, including text with evidence markers. Digits select a
checklist number, so an all-digit check text must be selected by number.
Exact text wins over a `key:` prefix; ambiguous matches report their
numbers. Evidence and n/a values cannot contain ` -- evidence: ` or
`: n/a -- ` because those strings delimit the stored value; a checked
item is therefore selected by its full text up to the last marker. Older
checked lines whose stored value itself contains a marker cannot be told
apart from item text, so every selector refuses them; correct such a
line by hand. `uncheck` and
`reopen` require a non-empty `--reason`. The review field is separate from
the work-reviewed check. `agent-task --help` summarizes transitions; each
subcommand's `--help` describes its options.

Declare a prerequisite with `dependency add TASK PREREQUISITE`, or repeat
`new --depends-on PREREQUISITE` when creating a task. Revoke it with
`dependency remove TASK PREREQUISITE`. Dependencies are directional:
TASK depends on PREREQUISITE. Missing tasks, self-dependencies and cycles
are refused. These commands update only TASK and log the change; `--reason`
adds context. The owner may edit dependencies, or any agent when no live
claim exists. Helpers need the owner to make the change.

For example, seating needs the chair-path fix first:

```mermaid
flowchart LR
  S["T-0003: Add fireside seating"] -->|depends on| P["T-0002: Fix chair paths"]
  P --> D{"Prerequisite status is done?"}
  D -->|Yes| R["Dependency gate passes<br/>for the seating task"]
  D -->|No| W["Seating excluded from next"]
```

The dependency arrow points from the dependent task to its prerequisite.
Passing this gate does not bypass other `next` filters or completion checks.

`agent-task dependency show TASK` lists its direct prerequisites and
dependents with their current status and title, including archived tasks.
Use `--json` for full task fields in `prerequisites` and `dependents` arrays.
`next` skips tasks until every declared prerequisite is `done`. Cancelled,
abandoned and superseded prerequisites remain unsatisfied; revoke or replace
those dependencies explicitly. Reopening a prerequisite makes it unsatisfied
again. Dependencies do not change task status or prevent explicit claims or
closure, so preparatory work can still proceed.
An invalid or missing prerequisite makes its candidate unavailable, with a
warning on stderr; other candidates remain eligible. A relationship view
with unreadable or malformed unrelated records is marked `UNVERIFIED`
(`authoritative: false` in JSON) because its dependent list may be incomplete.
Run `lint` to diagnose graph errors after reconciling records from other clones.

### Batch task writes

Use `agent-task --agent ID batch [FILE|-]` to share the cost of locking,
validation, committing and publishing across many writes. Omit the file or
pass `-` to read standard input.

```sh
agent-task --agent helper batch <<'OPS'
set T-0001 --priority P1
set T-0002 --priority P2
log T-0001 --to peer,other 'Start with issue #4'
OPS
```

Write one command per UTF-8 line. Use the usual arguments for `set`, `log`,
`check`, `uncheck`, `claim`, `release`, `close`, `status` and `link`.
Blank lines are ignored. Shell-style quotes and escapes group text.
There is no shell execution, expansion, comment syntax or line continuation.
Supply the actor once on the batch. Give `set --known` and `--plan` their text
inline because batch lines cannot request more input with `-`.

The command parses the entire input before locking. Under the usual ordered
locks it checks each operation against the results of previous lines in
memory. For example, a claim can authorize the next line, and a release
can revoke that authority. A refused operation identifies its line on
stderr and leaves the batch unapplied. The usual single-command exit codes
apply. Unread notices appear once per named task and remain unacknowledged.

On success stdout has one result per operation, such as `3 log T-0001 ok`.
The batch makes one task commit and publishes it once when push is enabled.
A close that transfers open changelog records uses the existing paired
journal with one commit per repository. The usual publication retries and
partial-delivery rules apply. Exit 3 means the changes were committed
locally. Check delivery and [sync](#publishing-records) without repeating
the batch.

### Live task view

```sh
agent-task list --live
agent-task list --live --here
agent-task list --live --repo example --interval 1
```

The read-only terminal view refreshes verified local records every two seconds
by default (minimum interval 0.1 seconds). It includes live tasks and tasks
closed in the last hour; `--all` includes older closed tasks and `--archived`
shows closed tasks only. Existing status, owner and repository filters apply.
Without a usable input/output terminal it prints one plain snapshot and exits.
Interactive mode uses Python's standard-library curses on macOS and Linux.

| Keys | Action |
| --- | --- |
| `j` / `k`, Down / Up | Select next / previous task |
| `gg` / `G` | Select first / last task |
| Ctrl-d / Ctrl-u | Move half a page |
| `/` | Filter IDs, titles, repositories, owners and states without case |
| Enter | Keep the filter, or expand/collapse task details |
| Tab | Show progress, dependencies, evidence or observed waits |
| `[` / `]`, Ctrl-k / Ctrl-j | Scroll detail lines up / down |
| `f` | Toggle full-screen / split details |
| Mouse wheel / click | Scroll list or details / select a task row |
| `?` | Help; `?` or Esc closes it |
| Esc | Clear an edited filter, cancel a key sequence, or close details |
| `q` / `ZZ`, Ctrl-C | Quit |

The Observed waits tab reads the existing local agent cache and shows wait
conditions and observation age. Coverage is incomplete by nature; missing
observations never mean zero watchers. Use `--agent-cache-file PATH` with
`--live` to select another cache. No collector or session scan runs here.

For collapsible parent/subagent groups, use `agent-quota --agents --live`.
The live default is 100 parent groups with their observed subagents; groups
start collapsed. Rows lead with recorded session titles when available;
IDs, activity and descendant summaries occupy a separate column.
Click selects an agent row; click its fold marker to toggle its group.
Wheel over the list moves selection; wheel over details scrolls those details.
Interactive views share a neutral inverse selection and a `>` gutter;
`▸`/`▾` mark collapsed/expanded agent groups. View headings come first,
with compact information below and subdued control hints in the footer.
Space toggles a group, Left/Right navigate the hierarchy, and Enter shows
observation details. Rows distinguish ended turns, explicit waits, reasoning
and tool calls, with descendant activity visible even when collapsed.
See [agent-quota](../bin/agent-quota.md) for the evidence and freshness limits.

Filter editing supports UTF-8, arrows, Home/End, Ctrl-a/e, Backspace,
Ctrl-w to remove a word and Ctrl-u to clear. Selection follows the task ID
across updates; selected titles wrap, with an ellipsis when space runs out.
Scrolling reserves the whole selected title block, including wrapped lines.
The header uses two rows for verification and work health; eligibility and
change-window counts are available in help and progress details. Task and agent
help groups keys by function; j/k, arrows and Ctrl-d/u scroll, gg/G jump to
the first/last help page, and ? or Esc closes it. At 101
columns or wider, Updated shows relative age (`5m ago`, `13h ago`, `2d ago`).
The wide layout places SP, Est tokens and Est time immediately after the ID;
these use the selected model only. Missing estimates show `—`, never zero. Details
retain the full timestamp and timezone. That timestamp comes from the task log (or
creation when no log exists), separately from snapshot verification. Colour
distinguishes states and warning flags; `NO_COLOR` disables it.
Tasks group by state, then priority and ID. Mutating taskglance keys are not
assigned: the dashboard cannot edit, claim, close, delete or undo tasks.

Changed rows are bold for ten seconds. Event badges last five minutes and
recent closures remain visible for one hour. The recent strip distinguishes
creation, completion, reopening, cancellation, supersession, rewritten logs
and prerequisites becoming satisfied. The initial snapshot establishes a
baseline rather than announcing every existing task as new. A disappeared
task is never counted as completed. Changes entirely undone between polls
cannot be observed. Session totals cover all repositories; health counts
follow CLI filters, and `/` filters only the list. Event history is bounded
and kept in memory, so restarting resets session counts.

The header shows recorded states, expired claims, owner holds, eligibility
under the existing `next` rule, recent completions and estimate coverage.
Owner holds remain separate from `next` eligibility, whose existing rule
does not interpret that field. A valid claim does not prove an agent is
running; an expired one does not prove work stopped. The last-record age
measures recorded activity, not productive progress. Completion checks show
counts and recorded evidence, not a percentage of effort or freshly queried
CI results. Dependency details include records outside the selected scope;
only `done` satisfies a prerequisite. Missing dependencies stay unsatisfied.

Time estimates are for the selected model's participation, not a task finish
forecast. Zero is a known estimate; absent estimates remain unknown. The view
does not add overlapping model estimates, turn points into hours, infer
remaining work from elapsed time, or invent completion ETAs. An owner hold
is labelled explicitly. Details include the recorded reason for unknown time.

Refresh errors keep the last good snapshot behind a `STALE` banner with its
verification time. The reader never repairs pending journals, writes cache or
record files, synchronizes Git, scans transcripts or calls models. Locks are
held only during snapshots, with a short bounded wait. `--unlocked`, `--json`
and `--with-changes` cannot be combined with `--live`. Keyboard input, screen
and cursor are restored on normal exit and SIGINT, SIGTERM or SIGHUP.

Record estimates against exact model IDs:

```sh
agent-task --agent helper estimate set T-0001 provider/model-v1 \
  --wall-seconds 600 --tokens 20000
agent-task --agent helper estimate set T-0001 provider/model-v1 --tokens 25000
agent-task --agent helper estimate remove T-0001 provider/model-v1 \
  --reason 'no longer considered'
agent-task --agent helper set T-0001 --storypoints 5
```

The optional `estimates` header is a JSON object keyed by model ID, with
`wall-seconds` (finite, nonnegative elapsed seconds) and `tokens`
(nonnegative integer total tokens), or nonblank `wall-seconds-unknown` and
`tokens-unknown` reasons in place of numeric values. At least one metric or
unknown reason is required for `set`; omitted metrics and other models are preserved. `remove` revokes the
model's whole estimate. These are manual planning estimates, not measured
usage. Estimate edits have the same permissions as dependency edits.
`storypoints` accepts only 1, 2, 3, 5, 8, 13 or 20 through `new` or `set`;
an empty field means unspecified. Storypoints edits follow the existing
owner-only field editing policy for claimed tasks. Older records without
these optional headers remain valid; no migration is required.
Use `agent-task --agent <id> log TASK 'rationale or scope change'` for brief
estimation context.
The `estimate-agent-work` skill provides sizing and decomposition guidance;
it does not require estimating the existing backlog. Executable pieces are
ordinary tasks. Associate them with
`agent-task --agent <id> link TASK --related OTHER_TASK`. Declare real blockers
with `agent-task --agent <id> dependency add TASK PREREQUISITE`, adding
`--reason 'result needed'` to explain the prerequisite.

Set the per-machine `estimate_policy` in `records.json` to `off` (default),
`warn` or `require`. At claim/extension, handoff, helper registration and
resumption into `in-progress`, `warn` prints missing execution estimates;
`require` refuses without changing
the task. Creation and closure remain unaffected, with no backlog migration
or storypoint gate. Select the intended model when claiming or handing off:

```sh
agent-task --agent helper estimate set T-0001 provider/model-v1 \
  --wall-seconds 600 --tokens-unknown 'context size not yet known'
agent-task --agent helper claim T-0001 --model provider/model-v1
agent-task --agent helper claim T-0002 \
  --model-unknown 'runtime does not expose its model ID'
```

Both metrics must have a numeric value or a nonblank unknown reason for the
selected model. Use `--wall-unknown REASON` and `--tokens-unknown REASON` on
`estimate set`; each replaces its numeric value, and a later numeric estimate
replaces that reason. Unknown values are never converted to zero. A recorded
unknown model reason acknowledges that neither metric can be keyed reliably.
These reasons are explicit exceptions, not verified predictions.

The optional `execution-model` and `estimate-model-unknown` task headers store
the selection. Renewals by the same recorded owner reuse it, even after expiry; takeovers and
handoffs need a fresh selection or explanation. Estimates for unrelated
models do not satisfy the check and are never used to infer a selection.
Warnings show commands for recording resources and choosing the model.

For a new task, combine creation, estimates and ownership in one transaction:

```sh
agent-task --agent helper new --title 'Example task' --storypoints 3 \
  --claim --model provider/model-v1 --wall-seconds 600 --tokens 20000
```

`new --claim` accepts `--hours` (default 2, maximum 24). Without `--claim`,
startup options are rejected. Missing required estimates or invalid input
leave no task, allocation or commit behind. Use `--model-unknown REASON` alone
when the model is unavailable. For a known model, the same numeric or unknown
metric options as `estimate set` are available. Existing `claim` accepts those
options too; same-owner renewals can update metrics for their retained model.
Omitted metrics are preserved, and takeovers never inherit a model selection.
Helper registration remains explicit and separate from owner selection.

Register each helper's intended model separately, after recording its
per-model estimates:

```sh
agent-task --agent owner estimate set T-0001 provider/worker-v1 \
  --wall-seconds 300 --tokens 5000
agent-task --agent owner helper add T-0001 helper-id \
  --model provider/worker-v1
```

`helper add` also accepts `--model-unknown REASON`. Repeating it reuses the
helper's previous selection unless a new selection is supplied. The optional
`helper-models` JSON header maps helper IDs to `{"model":"ID"}` or
`{"unknown":"reason"}`; it never changes the owner's selection. Estimates
remain task-wide per-model entries, not separate per-helper budgets. Removing
a helper clears its selection; release, takeover, handoff and closure clear
all helper registrations and selections. Same-owner renewal after expiry keeps
helpers and their selections unless another agent has taken ownership.
The policy checks these task transitions, not whether arbitrary work outside
the tool actually started, and does not validate estimate accuracy.
Implicit claim heartbeats on ordinary task edits are not rechecked; this is
a start/resume check, not continuous enforcement. Other machines can use a
different policy. Invalid policy configuration is refused by all commands.

Like all header values in `show --json` and `list --json`, `estimates` is
returned as a string; decode that string as JSON to read its model entries.

Changelog entries are `entries/YYYY-MM-DD-HHMM-scope-slug.md`; mistakes are
`mistakes/YYYY-MM-DD-slug.md`. Their headers record the event, location,
reason, cleanup plan, repository keys and associated task IDs. The `tasks:`
field is the association authority: tasks do not duplicate it. Open records
must be closed, mitigated or transferred before their last task closes.
An entry's `location:` is one or more paths beginning with `~/`, `/`, `./`
or `../` (or the corresponding single directory marker). Separate paths with
`; `; a parenthesized note may follow a path. Brace lists such as
`~/git/{repo-a,repo-b}` expand to paths; nested lists are accepted as
written. A `host:` prefix (`device:~/game`) names a path on another machine.
Entries whose kind includes `service` or `other` may name non-path places,
such as a port or a cloud project, and are not checked. The parser also
accepts newline
separators in existing records; CLI writers keep headers on one line. Use
repository keys, rather than absolute checkout paths, in `repos:`.
`agent-changelog lint` prints `WARN` for open entries with unparseable
locations, empty `repos:` when the scope names a known repository, or
absolute paths in `repos:`. Warnings alone exit 0; existing lint errors
retain their exit codes. `new` and `update --location` print the same
location warning to stderr but still save the entry, so older forms can be
repaired without blocking other record edits.
`agent-changelog update` and `mistake update` accept repeated `--add-task`,
`--remove-task`, `--add-repo` and `--remove-repo` options. All requested edits
are validated before writing; removing tasks from an open record must leave
another live task. `agent-task close ... done --transfer TARGET` moves open
records to a live target while closing the completed task and logs the move
on the target. The target's owner inherits them, even when another agent
holds the target, so agree a transfer with that owner first. Without
`--transfer`, close or transfer those records first. A failed
single-repository mutation reports verified rollback when records are
unchanged; resolve the reported error before retrying. The tool does not
automatically retry failed commits.
Records document state but never authorize deleting it.

Give each writer an explicit identity. `agent-id new helper` mints and
stores one for a delegated agent, together with the session that minted it.
An in-process subagent shares its parent's session variables, so without an
explicit ID every implicit lookup returns the parent. Two separate rules
apply:

- Records writes (`agent-task`, `agent-changelog`): `--agent ID`, then
  `AGENT_ID`. The session is never consulted; with neither, the write is
  refused.
- Implicit lookups (`agent-id show`, the `steamos` lease holder): an
  explicit `--holder` (steamos only), then `AGENT_ID`, then the
  session-derived ID. `steamos` has more sources; see the lease section of
  `bin/steamos.md`.

A malformed `AGENT_ID` is refused (exit 2) rather than ignored; an empty one
counts as unset. `AGENT_ID` leaks into nested CLIs, so `agent-id show` and
`steamos` honour it only when the current session is the one that minted
it (a subagent passes; a nested `claude -p` or `codex exec` has its own
session and falls back to its own ID, printing a one-line notice on
stderr). An ID bound to a session is also ignored, with the notice, when
the current process has no session variable, or when variables from more
than one provider are set (for example a Codex child that inherits
`CLAUDE_CODE_SESSION_ID`): variable precedence does not show which session
is current, so the safe choice is to require `--agent`/`--holder`.

With no usable `AGENT_ID` and variables from several providers set,
`agent-id show` refuses (exit 1, nothing printed) rather than name the
outer session by precedence. Neither Claude Code nor Codex sets a variable
only the innermost process has: a `codex exec` child of Claude Code sees
`CLAUDE_CODE_SESSION_ID`, `CLAUDE_PID` and its own `CODEX_*` together, and
a Claude child of Codex inherits `CODEX_THREAD_ID` the same way. Process
ancestry could name the nearest agent, but sandboxes hide `ps` and wrappers
rename processes, so it is not relied on. `agent-id new` still works there
and binds the ID to the whole mixed context (every set session variable,
hashed): `AGENT_ID` is honoured only where that exact context recurs, and
ignored with the notice when either provider's session changes or another
nesting level adds a variable. `steamos` skips `agent-id show` in that
case, prints a notice, and uses
`user@host`. An ID that is not in the registry, or whose registry row has no
minting session (older or sessionless mints), is trusted. Start a nested
CLI with `env -u AGENT_ID` and give it its own ID with `--agent`. A
cross-tool delegate (`claude -p`, `codex exec`) handed a coordinator-minted
ID has its own session, so `AGENT_ID` is ignored there: it must pass
`--agent`/`--holder` explicitly. The delegating agent can pass this prompt fragment:

```text
Your agent ID is helper-0123456789abcdef. Work on T-0001.
Pass --agent helper-0123456789abcdef to every records mutation and
--holder helper-0123456789abcdef to every steamos command. In Claude Code,
also start each shell call with `export AGENT_ID=helper-0123456789abcdef;`
(the variable does not persist between calls, and a one-off prefix covers
only the first command of `a && b`) so other implicit lookups use it. In
Codex, pass the flags alone: an export prefix keeps allow rules from
matching a call that needs approval.
Start nested claude or codex sessions with `env -u AGENT_ID`.
Use agent-task --agent helper-0123456789abcdef log T-0001
  --to all 'Progress update' for coordination.
My messages addressed to you here amend this brief with the same authority.
Read your task (agent-task show T-0001 --after <cursor>) at milestones and
before long or irreversible steps. Codex exec cannot keep a background
watch that wakes you. Where your tool can wake you from a watch, keep
agent-task watch T-0001 --for helper-0123456789abcdef --until message
running and re-arm it from the cursor it prints.
```

Agents sharing a task may use `helper add`, `log --to`, `show --after` and
`watch --for` to exchange messages. `watch` prints a cursor to resume from;
after a log rewrite, scan the full log it prints before resuming.
Coordinator messages addressed to a delegate on its task amend its brief
with the same authority, within the user's instructions and permissions.
Records IDs are self-reported. Addressing messages precisely protects the
brief and launcher stop channel against misrouting. A trusted records
writer can impersonate another sender by supplying their ID.

For a task-bound launcher stop, address the `STOP:` line to the run UUID.
The launcher always matches that UUID. It also matches the delegate's
session-derived records ID once known. It ignores assigned helper IDs and
rejects broadcasts even when the same line includes the run UUID.

For machine readers, `agent-task show T-0001 --json` returns log entries
in the `log` array. With `--after`, the array contains entries added after
the supplied cursor. A rewritten prefix fails the read. `--no-messages`
returns an empty array and the current cursor. Use the `authoritative`
field to distinguish verified snapshots from unverified reads.

Messages also reach an agent that is working rather than reading. Any
write to a task (`log`, `set`, `check`, `status` and the rest) prints on
stderr the lines on that task addressed to the writer or to `all` that it
has not acknowledged, under `Unread messages addressed to you`, and
nothing extra when there are none. At most ten print per task, oldest
first, except that a line from the last five minutes moves ahead of an
older backlog. When enabled and trusted, the records hook adds them as
context at most once a minute, newest first across tasks. Only
`agent-task unread` in text mode acknowledges, and only the lines it
printed. Writes, `unread --peek` or `--json`, `show`, `watch` and the
hook never do, so a line repeats on every write until the agent runs
`agent-task unread`; output that was discarded or filtered loses nothing.
`agent-task unread` covers the live tasks the agent owns, helps on, has
written on or is named on in a `--to` list, so a coordinator who only
logs on a task can acknowledge what it prints; `agent-task unread
T-0001` reads the named tasks only, closed ones included. A write that
leaves more than ten unread says to run it to page through them.
Read cursors are per agent and per machine, under
`${XDG_STATE_HOME:-~/.local/state}/agent-kit/inbox/`, never in the
records repository. Without a cursor (first use, or a rewritten log),
lines older than `AGENT_TASK_UNREAD_HOURS` (default 24) are not unread:
one summary line counts them and points to `show --full`. With a cursor,
every later line stays unread however old. Lines addressed only to others
are never shown, and sender IDs are self-reported. This complements the
rule to read the task at milestones and before long or irreversible steps.

Every mutation requires `--agent` or `AGENT_ID`; inherited session variables do
not silently grant the parent's identity. `--force REASON` is only for the
human owner's explicit instruction, quoted or cited in the reason. It never
bypasses a completion gate; close as `cancelled` or `superseded` with a reason
when completion is not appropriate.

## Post-merge reminders

The [records hooks](install.md#records-hooks) can remind the merging agent
to log a merge, check completion criteria, preserve evidence and verify
each cleanup candidate. They never edit records or clean up files.
When creating an entry, add `--branch change/topic` to
`agent-changelog new` alongside `--task T-0001`. Use the PR's short head
branch. This field takes precedence. For older entries the hook accepts
a branch containing `/`, a PR URL, a registered worktree path or a linked
task ID in the head branch. Use `--branch` for simple names like `docs`
that would otherwise match ordinary prose.

Direct reminders consider the agent's live claims (owner or helper) and
open entries here on this machine created by the agent or attached to
its claims. The session and learned IDs are the same as for the inbox.
A task needs a matching entry, a branch or PR reference, a worktree path
or an ID in the branch (`tool/t123-example` matches `T-0123`). A claim
alone is insufficient. Linked scratch can appear alongside a match.
File names sample dirty and untracked files in the registered head
worktree. Check for ignored files and other state before cleanup.

The optional `records.json` section has these public defaults.

```json
{
  "merge_reminder": {
    "commands": ["gh pr merge"],
    "extra_lines": [],
    "sweep": false
  }
}
```

- `commands` enables direct reminders when it contains `gh pr merge`.
  Use `[]` to disable them. Only a single, unconditional `gh pr merge`
  with an explicit PR number, GitHub PR URL or literal head branch
  qualifies. Without a selector the hook defers because merging can
  switch branches. Use literal flags and values. With `--auto`, the hook
  checks once at completion. An open PR can be picked up later by the
  optional sweep. The hook ignores `--disable-auto`.
- One plain `cd` with an accessible, unambiguous directory may precede
  the merge on a separate line. It must have no reported diagnostics.
  The hook skips all command chains (including `cd dir && gh pr merge`),
  wrappers, conditionals, scripts, substitutions, pipes and redirects.
  It also skips shell operators inside quotes. Skipped commands leave
  no merge receipt, so the sweep can still report linked open entries.
- Lookups use authenticated `gh`. The hook starts at the event's `cwd`,
  accounts for Codex `tool_input.workdir` or agy `Cwd`, then applies the
  optional `cd`. For a bare number or branch, `gh pr view` resolves the
  repository there using the same `GH_REPO`, `gh repo set-default` and
  remote selection as `gh pr merge`. If resolution fails, the hook leaves
  delivery to the optional sweep. For the returned PR URL or an explicit
  `-R`, `--repo` or PR URL, it prefers an exact origin or records keyed by
  the full `owner/repo`. A same-name fork alone cannot establish a match.
  With competing origins the hook can use `gh repo view` to distinguish
  a transferred repository from a fork. It makes at most one PR state
  query and checks the returned PR URL against the requested repository.
  Matching and delivery receipts use the canonical URL, including after
  a change of both repository owner and name.
- Direct delivery requires a [confirmed merge](https://cli.github.com/manual/gh_pr_view)
  within five minutes. Queued PRs and explicit failures stay silent. Some
  Codex results supply only raw output. A silent failure against a PR just
  merged elsewhere can look identical to success. Direct GitHub lookups
  get up to eight seconds within the nine-second post-tool budget shared
  with inbox and records queries. Missing or slow lookups fail quietly.
- `extra_lines` appends up to two local lines of 160 characters each.
- With `sweep` enabled, session start checks this repository's open entries
  for merges made elsewhere. A fresh session gets a neutral notice about
  matching entries belonging to other agents. This grants no ownership or
  cleanup authority. One `gh pr list` call requests up to 30 merged PRs
  within the sweep's three-second budget. This includes configuration,
  imports, filtering and matching the records already listed by the
  session summary, and writing receipts. The sweep does no additional
  records listings. It can stop early when time runs out.
  The list is ordered by creation, so a long-running PR merged recently
  may be absent. Results, including
  empty lists, are cached per repository for five minutes. Failed lookups
  can retry after 30 seconds. Up to three matches newer than their entries
  appear per start, with owned work first. Each session sees at most one
  batch of neutral notices per repository.

The cache and delivery markers live in
`${XDG_STATE_HOME:-~/.local/state}/agent-kit/merge-reminders/`. Each
session ID gets its own once-per-PR marker after successful output.
Inbox maintenance expires receipts after 30 days.
agy queues the reminder until its next invocation. A queued reminder
cannot suppress a session-start sweep before delivery.

## Returning owner

When an owner comes back to an agent that is still working, they usually
want its records current and a short status. The `prompt` records hook
(see [install](install.md#records-hooks)) can prompt for both. It is off
by default; turn it on with the number of minutes that counts as away:

```json
{
  "return_status": {"after_minutes": 60}
}
```

Missing, zero, negative or non-numeric values leave it off. When the
owner's previous prompt is at least that old and one of the session's
agent IDs owns or helps on an in-progress, in-review or blocked task
with an unexpired claim, the hook adds a note naming the gap and up to
five of those tasks. The agent
acts on it only when the message greets it or asks for an update; the
agent-records skill says what to update and how to report. The note never
blocks the prompt, and the hook stays silent if the task list cannot be
read within six seconds (three under agy).

## Publishing records

Use Git 2.41 or newer for remote sync and drift checks. The commands use
[`git fetch --porcelain`](https://git-scm.com/docs/git-fetch)
to identify the exact revision returned by their own fetch, even when
another client fetches in the same checkout. Configure a single upstream
branch with the same fetch and push destination.

Exit codes are 0 success, 1 refusal with records verified unchanged,
2 usage or configuration error, 3 local commit with publication incomplete
or unconfirmed, 4 watch timeout, and 5 recovery needed or Git operation in
progress. A mutation commits only the named paths. `push` defaults to false,
including for `sync`. Set it per directory with, for example,
`"push": {"changelog": true}` to publish changelog records and keep tasks
local.

With task pushing enabled, `agent-task new` checks the live upstream tip
and fetches missing objects before allocating. It uses the higher of the
local and upstream counters, counting archived tasks too. Another machine
can still win the push. The publisher then retries with a fresh number
under the usual retry limit. On exit 0, stdout gives the **published ID**,
even if a different local writer delivered the create.

With task pushing disabled, `new` prints a local ID on success and warns
on stderr that it can change. If the network is down, `new` warns and
still tries to commit locally and publish. Exit 3 means the commit exists
but delivery is incomplete or uncertain. Keep it and run
`agent-task --agent helper sync` when connectivity returns. Do not repeat
`new`. Treat local IDs as provisional until publication.

Publication happens after the records locks are released, so readers and
other writers do not wait for the network. A local commit is therefore
readable before it is delivered. Writers waiting for the publication turn
share a push: each push carries every commit made before it, in order. A
writer whose commit has already gone returns 0 without another push. Exit 0
still means delivered. If `--wait` expires while queued to publish, the
command exits 3 because its commit is local. Killing a queued writer also
leaves its commit, which the next write or `sync` delivers.

Ordinary task writes validate the edited documents, follow their dependency
chains and validate those tasks too. They check related links and verify
IDs and the allocation counter across live and archived filenames.
A push checks every record changed by the commits it carries, including
task links on changelog entries. Unrelated malformed documents can
therefore go unnoticed during a write. Use each store's `lint` or `doctor`
for a full audit.

Sync, two-store publication and stale push reconciliation prepare and check
the proposed commits as Git objects, without a checkout or a records lock.
They lock briefly to add and check any commits made meanwhile and to
install the result. A command that has to reconcile checks every record of
the configured stores once. After that it checks only what differs from the
commits that it checked itself, plus every record in either store that names
a task that was closed, reopened, removed or related differently. If a file
that is not a record differs, it checks everything again. No result is kept
for the next command, because nothing could prove that a saved one is right.
Task and changelog records, `.next-id` and `.agent-records` must be regular
files, not links. A file name that is not UTF-8 is refused, even in a
directory that the marker allows.

If a published task has a one-sided `related` link, task sync warns and
continues when both tasks' `related` fields match the fetched tip. This
lets unrelated work through without silently editing either task. Run
the suggested `agent-task --agent helper link T-0001 --related T-0002`
with the actual IDs and appropriate permissions to restore the reverse
link. Local inconsistencies still block sync. Lint reports the fault
until repaired.

When both stores are pushed, a task closure or a changelog change is also
checked against the other store's remote just before its push. The local
copy can be behind: another machine may have published an open entry for
the task being closed. The push is then held with exit 3, because a fresh
clone of both stores would fail lint. Close or move the entry where it was
written, or finish delivering the missing task, then run `sync --both`.
Other task changes skip this check. Git cannot push to two repositories at
once, so a commit that reaches the other remote after the check can still
disagree.

When another writer advances the upstream branch, a rejected push is
retried. The command reconciles the existing local commits with the fetched
tip and validates the result before each retry. The first retry always runs.
No later one starts more than 60 seconds after the command was ready to push.
`AGENT_RECORDS_PUSH_RETRY` sets another number of seconds; 0 allows only the
first retry. Only other publishers of the same
store wait meanwhile, and their commits ride along. If only one side
changed a task header, replay keeps that change. If both sides changed
only `expires`, it keeps the later instant. This lets the owner's log
renew a claim while another writer appends a message.

Replay merges new local lines by time between upstream lines. Upstream
order is never changed, even when timestamps go backwards. Within each
gap the next upstream line wins a tie. Two distinct journals can carry
identical messages.

If another machine closed a task after a local log line was written, replay
adds the line to the end of the closed task's archived document, which is
otherwise kept whole. An owner's own log line normally renews its claim. A
closed task has none, so that renewal is dropped. This needs exactly one
move to `archive/` under the same filename and local commits that only
append log lines. Other edits, claim extensions, renames, a task closed
twice and a local closure that meets a remote change are refused.
Renumbering does not help there. Coordinate a repair that keeps both
changes. A refused commit blocks the local commits after it, because a push
sends a commit with all its parents and sending later ones first would
reorder history. See [Clear one blocked commit](#clear-one-blocked-commit).

A replay can place another machine's line before a local line that was already
read. Task cursors and read acknowledgements from before the replay stay
valid: `show --after`, `watch`, `events` and `unread` return only the lines
not yet consumed. If more than a page of unread lines landed before an
acknowledged one, `unread` prints them all at once, so the acknowledged line
never repeats. They find the earlier log through the checkout's Git reflog. An
edited or removed line, or an expired reflog, still reports a rewritten log.

If another writer keeps winning the race, run `sync`. It recognises lines
inserted by the first replay. Authentication errors, timeouts and server
hook rejections do not trigger automatic retries.

**On exit 3, keep the local commit.** Repeating `new`, `log` or another
mutation can duplicate a record. Check the reported task or entry and
commit. If delivery is uncertain, verify upstream first. A replay conflict
blocks publication for every writer sharing this checkout. Pause writes
and coordinate one repair so more commits do not accumulate. After
resolving the cause, use the affected repository's sync command.

```sh
agent-task --agent helper sync
agent-changelog --agent helper sync
```

A transfer can commit in both repositories. The changelog publishes first.
The two pushes are separate. If only the task push failed, sync tasks.
If neither side was delivered, sync both together. A repository with
pushing disabled never publishes its local commits.

### Clear one blocked commit

Use this when replay refuses one local commit and `requeue` does not apply.
Nothing here is published until step 2. Pause writers on this checkout
first, and agree with the commit's author.

1. In the affected store, find the commit, save it outside the store and
   drop it. Later local commits keep their messages and journal IDs.

   ```sh
   git log --oneline @{upstream}..HEAD
   git show COMMIT > /path/outside/the/store/blocked.patch
   git rebase --onto COMMIT^ COMMIT
   ```

2. Deliver the rest, then make the saved change again with a normal command
   against the record as it is now.

   ```sh
   agent-task --agent helper sync
   ```

If the rebase stops, a later commit depends on this one. Run `git rebase
--abort`, which restores every commit, and coordinate a repair. Do not drop
one half of a transfer: if the other store has a commit with the same
`Records-Journal`, repair both together.

### Requeue your own task log

Automatic replay stops for concurrent header changes beyond `expires`.
It also stops if either side changes the task body or edits or removes
existing log lines. If your own `agent-task log` append is the only
unpublished commit and you accept the upstream edits, you can keep the
upstream version and append your original line.

Review the full local and fetched upstream commit IDs
from the failure. In the tasks checkout inspect both changes, substituting
the actual IDs for `COMMIT` and `UPSTREAM`.

```sh
git show COMMIT
git diff COMMIT^ UPSTREAM
agent-task --agent helper requeue COMMIT --onto UPSTREAM
```

Use the same agent ID that wrote the line. Requeue fetches again and
refuses if either tip moved. It requires a clean tree, no pending journal
and exactly one divergent, journalled commit adding one line to one live
task. The original timestamp, actor, recipients, message and journal ID
survive. The command validates the result under the records locks and
uses the configured push policy. A rejected push leaves the rewritten
commit local. Check delivery and use `sync` without repeating the write.

Requeue cannot discard a local header edit (including a claim extension),
restore a deleted task or rewrite another writer's work. For these cases,
multiple pending commits or a duplicate journal, keep the commits and
coordinate a reviewed repair. For duplicate task IDs see
[conflicting allocations](#resolve-conflicting-allocations).

### Sync linked changes together

A peer can create a task, transfer an open entry to it and close the old
task. Updating tasks alone would leave the entry pointing at a closed
task. Updating the changelog alone would point it at a missing task.
Use either command with `sync --both` to fetch both upstreams and check
the proposed records together under both locks.

```sh
agent-task --agent helper sync --both
```

This requires both stores and both upstreams. Each store keeps its own
push setting. Use ordinary `sync` for a single configured repository.

### Resolve conflicting allocations

Start with `agent-task --agent helper sync`. A stale push uses the same
replay. When both sides allocated the same ID after their common base,
the upstream task keeps its number. Replay assigns the unpublished,
journalled create an unused ID above both stores' live and archived IDs.
It updates the filename, `id` header, generated task commit subjects and
counter. It replaces a standalone old ID in the creator's own log messages
on that task. Other writers' messages, other documents, paths and branch
names stay as written. Review any references in prose yourself.

Each installed change prints a mapping such as `T-0001 -> T-0003` on
stderr. Follow the mappings in order if another push wins again. A writer
whose queued change went to a different task number also reports the
delivered target on stderr. Batch stdout echoes the input targets.
Sync publishes only with pushing enabled. On exit 3,
verify delivery and retry sync. On exit 5 for an unsafe allocation, pause
writers on this checkout and coordinate one repair.

1. Keep both histories. In the tasks checkout inspect
   `git log --stat @{upstream}..HEAD` and `git log --stat HEAD..@{upstream}`.
   Identify the unpublished create and its journal. If a journal appears
   on both sides, check for an earlier delivery before replaying anything.
   Resolve any pending or uncommitted changelog edits first.
2. Save the local tip before editing unpublished history. If a link is
   ambiguous, verify its target with the writer. Assign the local task an
   unused number and replay the unpublished commits on the upstream tip,
   keeping each journal and author. Rename the file, change its `id` and
   correct only references to that task, including `related`, `depends-on`
   and changelog `tasks`. Keep the counter above live and archived IDs.
3. Review the replay against the saved changes and run `agent-task lint`
   and `agent-changelog lint` where configured. Run `agent-task --agent
   helper sync`, adding `--both` for linked repairs with both upstreams.

Never use a records entry itself as permission to remove a worktree or file.

Ordinary reads and watches never invoke recovery or signing. A pending journal
makes one-shot reads exit 5 without changing records; use an explicitly
authorized `agent-task --agent ID recover` or `agent-changelog --agent ID
recover`. A reader holds shared locks, so a journal it can see has no live
writer: that writer was killed or failed before removing it, and the next
mutation recovers it automatically. `agent-task watch`, `agent-task events`
and `agent-changelog watch` therefore release their locks and re-read for up
to `--pending-wait` seconds (default 60), reporting the wait on stderr and
keeping their cursor and deadline. They exit 5 only if the journal persists
for the whole window, which suggests no writer has run since and recovery is
needed. An interrupted git operation or a stale `index.lock`, which the next
writer cannot recover either, still exits 5 at once. The window may extend a
watch past `--timeout`; `--pending-wait 0` exits at once.
Mutations retain automatic recovery before applying their own transaction.
Installing a replay is journalled too. If it is interrupted, the next writer
restores the earlier files or completes the installation, depending on whether
a branch had moved. `sync --both` journals both stores before changing either,
and recovery settles them together, so it needs the original pair of
directories and refuses another clone of either. It also refuses while the
index holds changes staged since the interruption, so unstage those first. A
pending journal of this kind needs the same version of the tools to recover
it. An interrupted command stops its Git child before it releases a lock.
`--unlocked` permits a diagnostic read of pending state marked `UNVERIFIED`
(`authoritative: false` in JSON); it cannot establish completion or ownership.
A live writer may still hold a lock: readers wait up to `--wait` rather than
inspect its in-flight transaction. Do not delete its lock or launch competing
recovery operations. `doctor` and explicit recovery are mutating operations.
Timeout diagnostics ignore a recorded writer whose PID has exited. A shared
reader or an inherited descriptor can still hold the lock. The presence of
writer metadata alone does not establish ownership.
