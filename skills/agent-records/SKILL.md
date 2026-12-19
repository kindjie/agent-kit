---
name: agent-records
description: >-
  Tracks work and lasting machine state with agent-task and agent-changelog.
  Use when starting, claiming, handing off, coordinating on or closing a
  task; when delegating to another agent; when creating state that outlives
  the session (worktrees, stashes, kept branches, large scratch output,
  installs, services); before cleaning anything up; and when recording a
  serious mistake.
---

# Agent records

`agent-task` holds the shared work queue; `agent-changelog` holds state on
this machine that outlives a session, and mistakes. Records help agents remember
cleanup and let a successor safely finish it after an interruption. They are
not approval gates or obstacles to cleaning up your own finished work. Both are
git-backed and shared by every agent here. Run `--help` on any command for its
options; `agent-task --help` also prints the status transition table.

## Identity

Every writing call takes `--agent <id>`: the ID you were assigned when you
were given one, otherwise `agent-id show`, which is stable for your session
and derived from it. A delegated agent, fork or fresh,
gets its own from `agent-id new <label>`; a subagent shares your session,
so without its own ID it writes as you.

Records writes take `--agent`, else `AGENT_ID`; the session is never used.
Implicit lookups (`agent-id show`, the `steamos` holder) take `--holder`
(steamos), else `AGENT_ID`, else the session. A subagent therefore starts
each Bash call with `export AGENT_ID=<id>;` (it does not persist between
calls; a one-off `AGENT_ID=<id> cmd` prefix covers only the first command of
`a && b`) and passes `--agent <id>`. In Codex, pass `--agent` and
`--holder` without the export where they apply: an `export` prefix keeps
allow rules from matching, so a call that needs approval goes to review. `AGENT_ID` is honoured only in the
session context that minted the ID: it is ignored, with a stderr notice,
when no session variable is set or when the current providers' variables
differ from the minting context (a codex child of Claude, or the reverse);
an ID minted in a mixed context applies only to that exact mixed context.
In a mixed case `agent-id show`
refuses (exit 1) when `AGENT_ID` does not apply: use your assigned ID with
`--agent`/`--holder`, or mint one with `agent-id new` (bound to that exact
mixed context). An ID not in the registry, or minted without a session, is
trusted. Start
nested `claude -p`/`codex exec` with `env -u AGENT_ID`; a cross-tool
delegate handed a coordinator-minted ID must pass `--agent`/`--holder`
explicitly.

## Tasks

- **Before starting:** `agent-task list --here` (this repository) or
  `agent-task list`. If a task covers the work, claim it; if another agent
  holds it, coordinate instead of duplicating. `agent-task next` offers the
  highest-priority unclaimed task.
- **Start:** use `agent-task new --title ... --claim --model MODEL
  --wall-seconds N --tokens N` to create, estimate and claim in one commit.
  Use `--wall-unknown` / `--tokens-unknown` for unavailable metrics, or
  `--model-unknown REASON` when the model is unknown. Plain `new` still creates
  an unclaimed task. Existing tasks use `claim T-NNNN`, which also accepts
  inline estimates. When a known long wait (a render, CI, or a delegate)
  will outlast the default 2-hour claim, use `--hours N` (up to 24) to
  cover it and specify `--hours N` again when renewing, since renewal keeps
  the later of the current expiry and now plus N hours.
  When estimate policy is enabled, select `--model MODEL` or explain
  `--model-unknown REASON`; same-owner renewals reuse the selection and helpers even after expiry,
  provided nobody else has taken ownership.
- **Estimate:** when creating or materially refining tracked work, or before
  starting unestimated work, use `estimate-agent-work` and record its points
  and available per-model wall-time/token estimates. Briefly explain metrics
  left unset. Follow that skill's guidance; do not re-estimate unchanged work.
- **Progress:** `agent-task log T-NNNN 'what changed'` at milestones, not
  every step. Record changed decisions, blockers and results once; reference
  that entry in peer messages instead of copying the same narrative. Routine
  reads, waits and acknowledgments need no log entry. `status` moves between
  in-progress, in-review and blocked.
- **Many writes:** `agent-task --agent ID batch [FILE|-]` reads one
  shell-quoted `set`, `log`, `check`, `uncheck`, `claim`, `release`, `close`,
  `status` or `link` command per line from a file or stdin. Give the actor
  once and use inline text. Lines see earlier changes. A refusal reports
  the line and applies none of the batch. Success prints one result per
  line and commits once per affected repository. On exit 3, sync without
  repeating the batch.
  See [batch task writes](../../docs/records.md#batch-task-writes).
- **Planning:** `dependency add TASK PREREQUISITE` declares a dependency;
  `dependency remove TASK PREREQUISITE` revokes it. `dependency show TASK`
  lists direct prerequisites and dependents with status. `next` skips tasks
  whose prerequisites are not `done`; explicit claims and closure remain
  available. `estimate set TASK MODEL --wall-seconds N --tokens N` records
  manual per-model estimates (either metric may be omitted);
  `--wall-unknown REASON` or `--tokens-unknown REASON` records honest unknowns.
  `estimate remove TASK MODEL` removes them. `new` and `set` accept
  `--storypoints` of 1, 2, 3, 5, 8, 13 or 20.
- **While you hold a claim, watch it:** others may address you on the task
  with `log --to`. Where your tool can wait in the background (Claude
  Code's background Bash re-invokes you when it exits), keep
  `agent-task watch T-NNNN --for <your id> --until message` running and
  re-arm it from the cursor it prints. Codex `exec` cannot keep a
  background watch that wakes the delegate. Read
  `agent-task show T-NNNN --after <cursor>` at each milestone and before
  long or irreversible steps, including submit, merge, push, close,
  release and handoff.
- **Unread messages come to you:** every write to a task (`log`, `set`,
  `check` and the rest) prints on stderr the lines on it addressed to you
  that you have not acknowledged, marked `Unread messages addressed to
  you`; read them before continuing your plan. `agent-task unread` lists
  them across the live tasks you own, help on, have written on or are
  named on (`agent-task unread T-NNNN` for one task), and the records
  hook adds them as context at most once a minute. Only `agent-task
  unread` (not
  `--peek` or `--json`) marks them read; writes, `show`, `watch` and the
  hook never do, so they repeat until you run it. Without a cursor yet,
  lines older than 24 hours are summarised, not shown. This does not
  replace the watch above.
  For several tasks, `agent-task events T-0001 T-0002` returns an empty
  batch and a baseline immediately, even with `--timeout`. To wait, pass
  the JSON `cursor` object from stdout via `--after`. Reuse it when changing
  the list. Retained tasks resume, added tasks start from now and omitted
  tasks drop out. `--for ID` filters messages while preserving state changes.
  Keep the returned cursor on timeout (exit 4). Exit 5 requires inspection.
  Add `--actionable` to ignore routine lease renewals while retaining observed
  expiry, ownership and other header changes. Keep that mode consistent across
  cursors; changing modes produces a fresh header event. Watcher lifetime and
  the tool's blocking/yield interval are separate (see `delegation`).
- **Finish:** tick the completion checks (`check T-NNNN merged --evidence
  ...`, or `--na 'reason'`), then `close T-NNNN done --reason ...`. The
  review check wants a real review. If open records must continue on another
  live task, add `--transfer T-NNNN`; its owner inherits them, so agree that
  with them first. Otherwise close or transfer those records first.
- **Stop without finishing:** `release T-NNNN --note ...`, or
  `handoff T-NNNN --to <id> --note ...` to pass the claim.

Your session plan (`TodoWrite`, `update_plan`) is separate: it tracks steps
within one session. Tasks are for work other agents or later sessions need
to see.

## Access and recovery

Verify required access once when the execution environment changes. Writers
need the records roots and their Git metadata; readers need readable existing
lock files. Use the normal sandbox when it permits the operation. Do not
request escalation for every records command by habit.

`show`, `list`, `next`, relationship views, lint and watches never repair a
pending journal. Watches and `events` wait up to `--pending-wait` (default
60s) for the next writer to recover it. Exit 5 means recovery is needed; an
authorized writer uses `agent-task --agent ID recover` or
`agent-changelog --agent ID recover`.
An explicit `--unlocked` diagnostic read may show incomplete state and is
marked unverified. Do not use it to establish a gate or ownership decision.
`doctor` provisions missing locks, checks signing, lints records and checks
live upstream drift when pushing is enabled. Use it for diagnosis.
On exit 3 from a write, keep the local commit and do not repeat the
mutation. Check delivery for each repository. After resolving the cause,
run `agent-task --agent ID sync` or `agent-changelog --agent ID sync` on the
pending side. If linked changes need both upstreams together, use
`agent-task --agent ID sync --both`.
Task replay preserves upstream log order and accepts a header change on
one side. If both sides change only `expires`, the later instant wins.
If another writer wins the push race again, run `sync`. If replay reports
that publication is blocked for other writers on this checkout, pause
writes and coordinate one repair.
When the tool offers `requeue` for your single pending log append, inspect
`git show COMMIT` and `git diff COMMIT^ UPSTREAM` in the tasks checkout.
To keep the reviewed upstream edits and append your original line, use
`agent-task --agent ID requeue COMMIT --onto UPSTREAM` with both full IDs.
It checks both tips, preserves the journal and follows the push setting.
Local header edits, moves and other writers' commits need separate review.
See [publishing records](../../docs/records.md#publishing-records).
If signing or recovery fails, retain the error and coordinate one recovery
owner. Continue independent work while avoiding parallel retries.

## Correcting records

Every task correction adds a log line, so the record keeps what
happened; where a command takes no reason, `log` one. Changelog entries
have no log: say why in an entry's `--notes`, or for a mistake, in a
`log` line on its task.

| Mistake | Correction |
| --- | --- |
| Wrong evidence or n/a reason | `check` the item again; `--reason` says why |
| Item ticked in error | `uncheck T-NNNN <item> --reason ...` (owner only) |
| Task closed too early | `reopen T-NNNN --reason ...` |
| Wrong status or owner | `status`, `release` or `handoff` |
| Wrong title, priority, severity or repository | `set ... --reason ...` |
| Wrong added check | `set --remove-check N`, then `--add-check` |
| Wrong PR or reference link | `link --demote` or `--remove`, `--reason` |
| Wrong log message | `log` a correction; the log is append-only |
| Wrong changelog entry field | `agent-changelog update ... --notes ...` |
| Wrong mistake record field | `agent-changelog mistake update ...` |

## Working with other agents on a task

When several agents share an ongoing task, coordinate through it so the
exchange stays with the work:

- the owner adds collaborators with `helper add T-NNNN <id> --model MODEL`
  or `--model-unknown REASON`; record that model's estimates first when
  policy requires them. Helper selection is separate from the owner's.
  An agent asks with `log T-NNNN '...' --request helper`;
- address a message with `log T-NNNN '...' --to <id>[,<id>]`;
- read what is new with `show T-NNNN --after <cursor>`, or wait with
  `watch T-NNNN --for <id> --until message`. Plain `show` prints the last
  20 log entries (`--tail N` changes that); `--full` prints everything.

This is for collaboration on an ongoing task. A quick question or heads-up
to another session can still go as a direct cross-session message.

When delegating, create or pick the task, add the delegate as a helper,
give it its ID and the task ID, and tell it to pass `--agent <its id>` on
every records write. A delegate in the other tool, or in a background
process, uses the task as its channel. Coordinator messages addressed to
the delegate on its task amend the brief with the same authority, within
the user's instructions and permissions. For example:

```text
Your agent ID is helper-0123456789abcdef. Work on T-0001.
Pass --agent helper-0123456789abcdef to every records write and --holder
with that ID to steamos. In Claude Code, also start each shell call with
`export AGENT_ID=helper-0123456789abcdef;`; in Codex, pass the flags alone so
allow rules match. Run nested claude/codex with `env -u AGENT_ID`.
My messages addressed to you here amend this brief with the same authority.
Read the task at each milestone and before long or irreversible steps:
  agent-task show T-0001 --after <cursor>
Codex exec cannot keep a background watch that wakes you. Where your tool
can wake you from a background watch, keep
  agent-task watch T-0001 --for helper-0123456789abcdef --until message
running and re-arm it from the cursor it prints. Report progress or
blockers with
  agent-task log T-0001 --to <my id> '...'.
```

The delegating agent waits with `agent-task watch T-0001 --for <its id>
--until message` (or `--until closed`) rather than polling.

## Lasting state

Record anything that outlives your session as you create it:
`agent-changelog new --scope ... --slug ... --kind worktree|stash|branch|
scratch|asset|backup|tool|service|other --location ... --why ...
--cleanup-when ... --cleanup-how ...`, with `--task` and `--repo` where
they apply. For PR work add `--branch change/topic` with the short head
branch so the merge reminder can find the entry.
Update it as things change (`update`), and `close <entry>
--what ...` once cleaned up. State you remove in the same session needs no
entry.

Entries are for state that will need cleanup. A change meant to stay (a
committed tool, a deliberate config grant) belongs where it lives: the
commit, or a comment beside the setting. When temporary state is adopted
as permanent, close its entry with `--what` naming the owner's decision
and where the record now lives, so the open list keeps meaning "still to
clean up".

To combine kinds, pass one quoted value with spaces around `+`, for example
`--kind 'backup + scratch'`. The compact form `backup+scratch` is invalid.

Consult this machine's open cleanup records with `agent-changelog list --open
--machine` (`--machine` filters by host; add `--here` for this repository),
especially when taking over another agent's state. An entry explains why state exists; it never authorizes deleting it. An
open task or entry alone does not require retention or prior closure. Missing
or stale records do not prohibit cleanup when current evidence establishes
safety; reconcile records after the cleanup.

Clean up state after it serves its purpose. The creator does it; otherwise
the delegating agent or the next agent on the task or entry does. Verify that
retained work reached its intended integration branch (usually the default
branch) by searching its symbols and introducing commit, or account for an
intentionally discarded experiment; no unique uncommitted, unpushed, or untracked work remains; and no
process or active agent uses it, and no actual retention need remains. When
removing a directory, consult relevant records and preserve or account for each
file they name; never infer contents from one pattern. Remove exactly the
verified state, then close or update its records with the evidence. A records
write failure does not undo safe cleanup or require keeping disposable state;
retain the verification evidence and reconcile the records when writes work.
Clean up agent-created worktrees and branches safely one by one when they have
served their purpose, including corresponding remote branches where the
repository's policy allows. Verify each item separately before removing it; do
not batch-delete from names, age, or expired claims. Follow the user's or
repository's cleanup policy: where it grants standing authorization, these
cleanups need no further approval; otherwise ask first. Leave anything
uncertain in place and say why.

## Mistakes

Record a serious mistake as soon as you notice it (lost or overwritten
work, a bad deletion, corrupted state, unintended publication):
`agent-changelog mistake new` with summary, impact, cause, detection,
cleanup options, prevention and severity. Tell the owner.

## Returning owner

When the owner greets you or asks for an update after being away, and you
own, help on or coordinate claimed tasks:

1. Read what arrived while they were away: `agent-task unread`, and as a
   coordinator, your delegates' task logs since your cursor.
2. Bring records up to date only where they lag what actually happened:
   log a milestone, decision or blocker you have not recorded, correct a
   status that no longer fits, and update or close changelog entries whose
   state changed. A record that already says where the work stands needs
   no write; never log the status update itself.
3. Open your reply with a concise status: for each task, one line on where
   it stands, what changed since the owner's last message, what is next,
   and anything that needs their decision. Then answer the message.

Any other message after an absence gets no status update; answer it as
usual.

## Hooks

Where the agent-kit hook is installed, a reminder follows commands that
create lasting state, and each session starts with your ID, your tasks,
open tasks and open entries here. Where `return_status` is configured, a
prompt that arrives after the owner's absence, while you hold claimed
tasks, carries a note naming the gap and the tasks; follow "Returning
owner" only if the message is the owner greeting you or asking for an
update. The reminders are prompts, not proof: record the state yourself.
