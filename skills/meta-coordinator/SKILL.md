---
name: meta-coordinator
description: >-
  Runs a long multi-lane effort from a main session that spends little
  itself and launches bounded coordinators with fresh contexts. Use when
  asked to act as meta-coordinator, when a coordinating session's context
  has grown large or a phase ends, before launching or briefing a bounded
  coordinator, when answering its hand-ups, and when writing a state note
  or handing over to a fresh main session.
---

# Meta-coordinator

A long-running session can re-send its context on every turn.
A meta-coordinator keeps that context small. It launches bounded
coordinators, answers their hand-ups, does the few things only the main
session may do, and keeps one state note current.

Use `delegation` for model, effort, quota and launch commands, and
`agent-records` for tasks and messages. This skill adds the roles, the
hand-up protocol and the handover.

## Who does what

**The main session** keeps the following work within the authority the
owner granted it:

- merges, review-state changes and merge-order announcements;
- recovery of guards, locks and stuck leases;
- shared devices, owner-approved account assignments and spending;
- questions to the owner, one at a time, with context;
- agreements with other coordinators, such as merge order and shared
  worker budgets;
- the state note, and launching and stopping coordinators.

Keep these responsibilities with the main session even if permission
checks allow a delegate to merge.

**A bounded coordinator** owns one outcome with a stated end, for
example "this pull request ready to merge". It writes lane briefs,
starts or resumes the lanes its brief names, waits on them, verifies
their results itself, runs the independent review, and hands up. It
decides what the limits in its brief leave to it and records each
choice on the task.

**A lane** implements or reviews. It fixes failures caused by its own
inputs and stops at the first refusal.

## Before launching a coordinator

1. Give it one outcome, one end condition and one task. If two outcomes
   share files, required checks or a worker budget, run them in
   sequence.
2. Check what else will land first. If another change touches the same
   files, a full qualification before it lands is wasted; plan a quick
   round now and the binding round after.
3. Confirm the records tools accept the checkout you hand over: run
   `agent-task list --here` there. A delegate stops at their refusal.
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
7. Record its run and its records ID in the state note.

## Hand-ups

A coordinator addresses the main session only for a hand-up. Each
addressed message wakes the main session's watch. Log decisions and
status on the task without an addressee. Send each hand-up as one task
message.

    HAND-UP <KIND>: <ask> | why | what I verified | if the answer is no

Kinds: `MERGE-READY`, `DECISION`, `RECOVERY`, `BLOCKED`. Answer on the
same task, addressed to the coordinator. Answer promptly so the
coordinator can keep its lanes moving.

On `MERGE-READY`, verify before merging. A coordinator's summary is a
claim. Check the pushed head, the required checks on that exact head,
the hosted run, review comments and the reviewer's verdict yourself,
then follow `pull-requests`.

## While coordinators run

Go quiet. Use watches and completion notifications where available.
Do not poll or narrate lane events. Batch what you tell the owner into
your next report unless something needs them. If you find
yourself reading a coordinator's lane logs, ask the coordinator instead.

## The state note

One file, rewritten at each phase boundary, with a pointer on the task
that owns the effort. [The format](references/state-note.md) fits a
page or two. Write for a successor who has none of your context.

## Handing over to a fresh main session

Hand over while no coordinator is running if you can. A coordinator
you launched may stop when your session ends, and it addresses its
hand-ups to your records ID.

1. Every task you hold has its state and next step in its log.
2. The state note is current. It lists each running coordinator
   with its task and its session or run ID, and the session-only
   schedules the successor must recreate.
3. Permissions the owner gave you are recorded with their words and
   date where the successor will read them.
4. Tell the owner in one sentence where the note is.

If coordinators are still running, stay open until their launchers
finish. The successor reads the state note, then logs its own
records ID on each running coordinator's task, addressed to that
coordinator, as the new address for hand-ups, and starts its own
watch there. You keep answering hand-ups until that message is on
the task.

## After each coordinator

Record its wall time, each hand-up with how long the answer took, what
it was refused, what it got wrong, and what it says the brief lacked.
Revise your brief template from a few such records, not from one.
