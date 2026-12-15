# Bounded coordinator brief: template

Fill every section and keep the brief short: the coordinator carries it
on every turn.

```markdown
# Bounded coordinator: <outcome> (<task>)

You are a bounded coordinator. The main session (<records ID>) launched
you and stays the only session that merges, changes review state,
recovers guards and leases, uses shared devices and talks to the owner.

## Job and end
<One outcome. The exact condition at which you hand up and stop, and
when you stop earlier.>

## Read first (and little else)
<The standing rules it must follow, by path. The state note section.
The task tail. Two or three result files.>

## Steps
<Numbered. Name the sessions or runs it may resume, by ID. For each
lane round say what the round must contain, not how to do it. Include
what the coordinator verifies itself and the independent review.>

## Order of landings
<What else lands first and which files it shares. The default plan and
the alternatives, so the coordinator can change it with reasons.>

## Launching and waiting
Start each delegate with your tool's background execution. Tell each
lane to log one line on the task, addressed to you, when it is done,
stopped or stuck. Within your tool's blocking limit, wait with
`agent-task watch <task> --for <your id> --until message`. Use
`--after <cursor>` from the last task read or watch so you catch
messages between waits. Never end your turn while a run you started
is alive.

## Hand-ups
Address the main session only for hand-ups. Log decisions and status
without an addressee. Send one task message per hand-up.
`HAND-UP <KIND>: <ask> | why | what I verified | if the answer is no`.
Kinds: MERGE-READY, DECISION, RECOVERY, BLOCKED. After a hand-up that
blocks you, watch the task for the answer and go on with whatever does
not depend on it.

## Limits specific to you
<Budgets. Build trees. Which agents it may start. Which cleanup stays
with the main session.>

## Result
<The outcome with head, checks, run references and the verdict; what
is not covered; each hand-up with its wait; notes on what this brief
lacked.>
```
