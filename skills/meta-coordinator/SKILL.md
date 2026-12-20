---
name: meta-coordinator
description: >-
  Runs a long multi-lane effort from a main session that spends little
  itself and launches bounded coordinators with fresh contexts. Use when
  asked to act as meta-coordinator, when a phase ends (launch the next
  bounded coordinator), before launching or briefing a bounded
  coordinator, when answering its hand-ups, when writing a state note,
  and when the main session's own context has grown large enough to hand
  over to a fresh main session.
---

# Meta-coordinator

Token efficiency comes first. A long-running session can re-send its
context on every turn. Delegate everything you can, including investigation,
verification and device work. Do delegable work inline only when the
brief would cost more tokens than the work.

Use `delegation` for model, effort, quota and launch commands, and
`agent-records` for tasks and messages. This skill adds the roles, the
hand-up protocol and the handover.

## Who does what

**The main session** retains authority for the following actions within
the owner's grant. Have lanes gather evidence and prepare the steps.
Take the final action yourself. Tool permissions alone never transfer
that authority.

- merges, review-state changes and merge-order announcements;
- recovery of guards, locks and stuck leases unless the owner explicitly
  assigns it elsewhere;
- shared device assignments, owner-approved account assignments and spending;
- questions to the owner, one at a time, with context;
- agreements with other coordinators, such as merge order and shared
  worker budgets;
- the state note, and launching and stopping coordinators.

**A bounded coordinator** owns one outcome with a stated end, for
example "this pull request ready to merge". It writes lane briefs,
starts or resumes the lanes its brief names, waits on them, verifies
their results itself, runs the independent review, and hands up. It
decides what the limits in its brief leave to it and records each
choice on the task.

**A lane** investigates, implements, verifies, reviews or runs authorized
device work. It fixes failures caused by its own inputs and stops at the
first refusal.

## Before launching a coordinator

1. Give it one outcome, one end condition and one task. If two outcomes
   share files, required checks or a worker budget, run them in
   sequence.
2. Check what else will land first. If changes overlap, plan a quick
   round now and full checks after they land, unless you can test the
   predicted merge early as described in the brief.
3. Run `agent-task list --here` in the checkout before handing it over.
   This registers the repository key on first use. A delegate stops
   if the records tools refuse the checkout.
4. Use [the coordinator template](references/coordinator-brief.md)
   with the delegate brief in `delegation`. Name the sessions or runs it
   may resume, by ID, its budgets and what it must leave alone. Point it
   at the standing rules in your instructions without restating them;
   `standing-rules` covers writing them.
5. Pick the model for judgement, not volume, and leave implementation to
   lanes. Check quota first.
6. Start it as a background CLI delegate bound to its task. Where a
   background watch can wake you, run
   `agent-task watch T-NNNN --for <your id> --until message`. Resume
   with `--after <cursor>` from the last task read or watch. Otherwise
   follow the task reading guidance in `agent-records`.
7. Record its session or run ID and its records ID in the state note.

## Hand-ups

A coordinator addresses the main session only for a hand-up. Each
addressed message wakes the main session's watch. Log decisions and
status on the task without an addressee. Send each hand-up as one task
message.

    HAND-UP <KIND>: <ask> | why | what I verified | if the answer is no

Kinds: `MERGE-READY`, `DECISION`, `RECOVERY`, `BLOCKED`. Answer on the
same task, addressed to the coordinator. Answer promptly so the
coordinator can keep its lanes moving.

On `MERGE-READY`, have a lane verify the pushed head, required checks
on that head, hosted run, review comments and reviewer's verdict. Check
the evidence against the current head yourself before merging under
`pull-requests`.

## While coordinators run

Go quiet. Use watches and completion notifications where available.
Do not poll or narrate lane events. Batch what you tell the owner into
your next report unless something needs them. If you find
yourself reading a coordinator's lane logs, ask the coordinator instead.

## Failures and improvements

Keep a running list on the effort's task of failure modes and opportunities
to improve your own work, coordinators, lanes and tools. Give each a cost
and a proposed fix. Act safely within your authority. File a task, tighten
a brief or delegate a tooling fix. Ask the owner before changing rules or
others' tools. Carry the list into the state note and handover.

After each coordinator or lane run, record wall time, hand-ups and response
times, refusals, mistakes and gaps in the brief. Do the same for your own
work before handover. Use repeated findings to revise the template.

## At a phase boundary

A phase ends when a coordinator's outcome lands or the plan changes.
Rewrite the state note, then launch the next bounded coordinator for
the top item yourself, as in "Before launching a coordinator", and keep
going. A phase boundary is not a reason to hand over the main session
or to wait for the owner.

## The state note

One file, rewritten at each phase boundary, with a pointer on the task
that owns the effort. [The format](references/state-note.md) fits a
page or two. Write for a successor who has none of your context.

## Handing over to a fresh main session

Hand over only after about ten compactions of your own context, or when
the owner asks. Hand over while no coordinator is running if you can. A
coordinator you launched may stop when your session ends, and it
addresses its hand-ups to your records ID.

1. Every task you hold has its state and next step in its log.
2. The state note is current. It lists each running coordinator
   with its task and its session or run ID, and the session-only
   schedules the successor must recreate.
3. Permissions the owner gave you are recorded with their words and
   date where the successor will read them.
4. Ask the owner once to start the successor, say in one sentence
   where the note is, and keep coordinating until the successor starts.

If coordinators are still running, stay open until their launchers
finish. Have the successor read the note, start watching each task and
give you its records ID. As the outgoing session, post that ID on each
task, addressed to the coordinator, as the new address for hand-ups.
Keep answering hand-ups on each task until you post the change there.
If the outgoing session has already stopped, the successor posts its own
records ID on each task instead.
