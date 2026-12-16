# State note: format

One file per effort, rewritten at each phase boundary. Take clock times
from the shell, not from memory.

1. **Goal.** The owner's words, unchanged, and what "done" means.
2. **Who is who.** Each coordinator's session or run ID, records ID and
   what it owns.
3. **In flight, owned here.** One entry per item: its state, the exact
   next step, the runs that may be resumed, and the cleanup that
   follows.
4. **Waiting on others.** Who, for what, and when it is expected.
5. **Temporary agreements.** Each with the condition that ends it.
6. **Open with the owner.** Questions asked and not yet answered;
   decisions already given, with their date.
7. **What dies with this session.** Background launchers, watchers and
   session-only schedules. List running coordinators with their tasks
   and session or run IDs.
8. **Recipes worth keeping.** The few command sequences a successor
   would otherwise rediscover.
9. **Failures and improvements.** Link to the running list on the effort's
   task and flag any fixes the successor should pursue.
