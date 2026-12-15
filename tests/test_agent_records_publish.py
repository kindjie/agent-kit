"""Publication against real, competing records clones and bare remotes."""

import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager

from tests.agent_records_support import BIN, RecordsFixture


# Gate the real CLI at one boundary. The socket is private to the child
# and parent, so the race order never depends on scheduler timing.
GATED = """
import runpy, socket, sys
from pathlib import Path
fd, point, script = sys.argv[1:4]
sys.argv = sys.argv[3:]
sys.path.insert(0, str(Path(script).parent))
import agent_records_publish as publish
gate = socket.socket(fileno=int(fd))
gate.settimeout(20)
def pause():
  gate.sendall(b'R')
  assert gate.recv(1) == b'G'
if point == 'two-waits':
  # Real contention on two successive locks. Only elapsed time is
  # synthetic, so the result does not depend on the scheduler.
  import agent_records_core as core
  import time
  class Clock:
    elapsed = 0
    def monotonic(self):
      return self.elapsed
    def sleep(self, seconds):
      if not self.elapsed:
        pause()
        self.elapsed = 5.5
      else:
        time.sleep(seconds)
  clock = Clock()
  core.time = publish.time = clock
  original = core.fcntl.flock
  def flock(fd, mode):
    try:
      return original(fd, mode)
    except BlockingIOError:
      if clock.elapsed == 5.5 and mode & core.fcntl.LOCK_EX:
        # The second writer holds the changelog exclusively. Charge
        # four seconds before the failed acquisition checks its deadline.
        clock.elapsed += 4
        pause()
      raise
  core.fcntl.flock = flock
elif point == 'blocked':
  import time
  original = time.sleep
  def blocked(seconds):
    time.sleep = original
    pause()
    original(seconds)
  time.sleep = blocked
else:
  install = point == 'install'
  if install:
    point = 'locks'
  tasks_only = point == 'task-send'
  if tasks_only:
    point = 'send'
  owner = publish.Publication if point == 'send' else publish
  original = getattr(owner, point)
  def before(*args, **kwargs):
    if install and 'install' not in args:
      return original(*args, **kwargs)
    if tasks_only and args[0].kind != 'tasks':
      return original(*args, **kwargs)
    setattr(owner, point, original)
    pause()
    return original(*args, **kwargs)
  setattr(owner, point, before)
runpy.run_path(script, run_name='__main__')
"""


class PublishTest(RecordsFixture):
  def setUp(self):
    super().setUp()
    self.init()
    self.config = self.base / "agent-kit" / "records.json"
    self.config.parent.mkdir(exist_ok=True)
    self.trace = self.base / "calls"

  def policy(self, value=True):
    self.config.write_text(json.dumps({"push": value}))

  def git(self, root, *args):
    return subprocess.check_output(
      ["git", "-C", str(root), *args], env=self.env, text=True,
      stderr=subprocess.PIPE).strip()

  def pair(self, root):
    remote = self.base / (root.name + ".git")
    peer = self.base / (root.name + "-peer")
    self.git(self.base, "init", "-q", "--bare", remote)
    self.git(root, "branch", "-m", "team")
    self.git(root, "remote", "add", "mirror", remote)
    self.git(root, "push", "-qu", "mirror", "HEAD:refs/heads/team")
    self.git(remote, "symbolic-ref", "HEAD", "refs/heads/team")
    self.git(self.base, "clone", "-q", remote, peer)
    (peer / ".records.lock").touch()
    return remote, peer

  def task(self, *args, root=None, actor="agent-a", code=0):
    return self.run_cmd("agent-task", "--agent", actor, *args, code=code,
                        env=dict(self.env, AGENT_TASKS_DIR=str(
                          root or self.tasks))).strip()

  def new_args(self, task=None, slug="scratch"):
    return (
      "new", "--scope", "demo",
      "--slug", slug, "--kind", "scratch", "--location", "scratch",
      "--why", "needed", "--cleanup-when", "later", "--cleanup-how",
      "remove", *(("--task", task) if task else ()))

  def entry(self, task=None, slug="scratch", root=None):
    return self.run_cmd(
      "agent-changelog", "--agent", "agent-a", *self.new_args(task, slug),
      env=dict(
        self.env, AGENT_CHANGELOG_DIR=str(root or self.changes))).strip()

  def failure(self, *args, code=3, command="agent-task"):
    result = subprocess.run(
      [sys.executable, str(BIN / command), "--agent", "agent-a", *args],
      cwd=self.base, env=self.env, text=True, capture_output=True, timeout=15)
    self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
    return result.stderr

  def intercept(self, body=""):
    wrapper = self.base / "git"
    wrapper.write_text(
      '#!/bin/sh\n'
      'echo "$7" >> "$TRACE"\n' + body +
      '\nexec "$REAL_GIT" "$@"\n')
    wrapper.chmod(0o755)
    self.env.update(REAL_GIT=shutil.which("git"), TRACE=str(self.trace),
                    PATH=str(self.base) + os.pathsep + self.env["PATH"])

  def start(self, *args):
    return subprocess.Popen(
      [sys.executable, BIN / "agent-task", "--agent", "agent-a", *args],
      cwd=self.base, env=self.env, text=True, stdout=subprocess.PIPE,
      stderr=subprocess.PIPE)

  def finish(self, proc):
    output = proc.communicate(timeout=15)
    self.assertEqual(proc.returncode, 0, output)

  @contextmanager
  def gate(self, point, *args, command="agent-task", barriers=1):
    parent, child = socket.socketpair()
    with parent, child:
      parent.settimeout(15)
      fd = child.fileno()
      proc = subprocess.Popen(
        [sys.executable, "-c", GATED, str(fd), point, BIN / command,
         "--agent", "agent-a", *args], pass_fds=(fd,), cwd=self.base,
        env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
      child.close()
      self.addCleanup(proc.communicate, timeout=25)
      self.assertEqual(parent.recv(1), b"R")
      try:
        yield proc if barriers == 1 else (proc, parent)
      finally:
        parent.sendall(b"G")

  def assert_records_locked(self):
    for root in (self.tasks, self.changes):
      with (root / ".records.lock").open("rb") as lock:
        with self.assertRaises(BlockingIOError, msg=str(root)):
          fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

  def test_linked_entry_beside_queued_log(self):
    task = self.task("new", "--title", "Source")
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    with self.gate("send", "log", task, "waiting") as log:
      with self.gate("blocked", *self.new_args(task),
                     command="agent-changelog") as linked:
        self.assertIsNone(linked.poll())
    self.finish(log)
    output, error = linked.communicate(timeout=15)
    self.assertEqual(linked.returncode, 0, error)
    entry = output.strip()
    self.assertIn("waiting", self.git(tasks, "show", "HEAD:T-0001-source.md"))
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--notes", "following edit")
    self.lint_remote_pair(tasks, changes)

  def test_task_close_beside_queued_changelog_note(self):
    task = self.task("new", "--title", "Source", "--claim")
    other = self.task("new", "--title", "Target")
    entry = self.entry()
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    with self.gate("send", "update", entry, "--notes", "waiting",
                   command="agent-changelog") as note:
      with self.gate("blocked", "close", task, "cancelled", "--reason",
                     "finished") as close:
        self.assertIsNone(close.poll())
    self.finish(note)
    self.finish(close)
    self.assertIn("waiting", self.git(changes, "show", "HEAD:" + entry))
    self.task("log", other, "following log")
    self.lint_remote_pair(tasks, changes)

  def test_changelog_replay_finishes_while_task_writer_waits(self):
    task = self.task("new", "--title", "Source")
    entry = self.entry()
    tasks, _ = self.pair(self.tasks)
    changes, peer = self.pair(self.changes)
    self.policy()
    self.entry(slug="other", root=peer)
    with ExitStack() as waiting:
      with self.gate("send", "update", entry, "--notes", "stale note",
                     command="agent-changelog") as note:
        # The second writer already holds the task lock. Reacquiring it
        # to install the changelog replay would deadlock.
        log = waiting.enter_context(self.gate("blocked", "log", task, "next"))
      self.finish(note)
    self.finish(log)
    self.assertEqual(self.git(changes, "show", "HEAD:" + entry)
                     .count("stale note"), 1)
    self.assertEqual(self.git(tasks, "show", "HEAD:T-0001-source.md")
                     .count("next"), 1)
    self.lint_remote_pair(tasks, changes)

  def test_paired_commands_follow_locked_base_sequence(self):
    task = self.task("new", "--title", "Source")
    target = self.task("new", "--title", "Target")
    other = self.task("new", "--title", "Other", "--claim")
    self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    self.env["PYTHON"] = sys.executable
    self.intercept("""
case "$7" in
  commit|fetch|push|ls-remote)
    "$PYTHON" - "$2" "$7" <<'PY'
import fcntl, os, sys
from pathlib import Path
held = []
for key in ("AGENT_TASKS_DIR", "AGENT_CHANGELOG_DIR"):
  root = Path(os.environ[key])
  with (root / ".records.lock").open("rb") as lock:
    try:
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      held.append(root.name)
with open(os.environ["TRACE"], "a") as out:
  print("held", sys.argv[2], Path(sys.argv[1]).name, *held, file=out)
PY
    ;;
esac
""")
    def check(*sequence):
      calls = self.trace.read_text().splitlines()
      self.assertEqual([s for s in calls if s.startswith("held ")],
                       ["held " + s + " tasks changes" for s in sequence])
      for root in (self.tasks, self.changes):
        self.assertFalse((root / ".git/records-publish.lock").exists())
      self.trace.write_text("")
    entry = self.entry(task)
    check("commit changes", "push changes")
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--notes", "still linked")
    check("commit changes", "push changes")
    self.task("close", other, "cancelled", "--reason", "finished")
    check("commit tasks", "push tasks")
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--transfer", target, "--reason", "move")
    joint = ("fetch changes", "fetch tasks", "push changes", "push tasks")
    check("commit changes", "commit tasks", *joint)
    self.policy(False)
    self.task("log", task, "waiting")
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--notes", "waiting")
    self.policy()
    self.trace.write_text("")
    self.task("sync", "--both")
    check(*joint)
    self.run_cmd("agent-changelog", "--agent", "agent-a", "close", entry,
                 "--what", "removed")
    check("commit changes", "push changes")

  def test_peer_new_task_and_link_do_not_block_unrelated_close(self):
    task = self.task("new", "--title", "Source", "--claim")
    other = self.task("new", "--title", "Other")
    tasks, peer = self.pair(self.tasks)
    changes, peer_changes = self.pair(self.changes)
    self.policy()
    env = dict(self.env, AGENT_TASKS_DIR=str(peer),
               AGENT_CHANGELOG_DIR=str(peer_changes))
    later = self.run_cmd("agent-task", "--agent", "agent-b", "new",
                         "--title", "Later", env=env).strip()
    self.run_cmd("agent-changelog", "--agent", "agent-b",
                 *self.new_args(later), env=env)
    self.task("close", task, "cancelled", "--reason", "finished")
    self.task("log", other, "after close")
    self.assertIn("cancelled", self.git(
      tasks, "show", "HEAD:archive/T-0001-source.md"))
    self.assertEqual(self.git(tasks, "show", "HEAD:T-0002-other.md")
                     .count("after close"), 1)
    self.lint_remote_pair(tasks, changes)

  def test_task_allocation_excludes_link_until_collision_reported(self):
    tasks, peer = self.pair(self.tasks)
    changes, peer_changes = self.pair(self.changes)
    self.policy()
    before = self.git(changes, "rev-parse", "HEAD")
    with self.gate("send", "new", "--title", "Local alpha") as local:
      self.assert_records_locked()
      env = dict(self.env, AGENT_TASKS_DIR=str(peer),
                 AGENT_CHANGELOG_DIR=str(peer_changes))
      task = self.run_cmd("agent-task", "--agent", "agent-b", "new",
                          "--title", "Peer beta", env=env).strip()
      self.assertIn("lock held", self.failure(
        "--wait", "0.1", *self.new_args(task, "alpha"),
        command="agent-changelog", code=1))
    _, error = local.communicate(timeout=15)
    self.assertEqual(local.returncode, 3, error)
    self.assertIn("duplicate task ID", error)
    self.assertEqual(before, self.git(changes, "rev-parse", "HEAD"))
    self.assertIn("Peer beta", self.git(
      tasks, "show", "HEAD:T-0001-peer-beta.md"))

  def linked_edit_after_two_holders(self, first_args):
    task = self.task("new", "--title", "Source")
    entry = self.entry(task)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    with ExitStack() as edit_gate:
      with self.gate("send", *first_args) as first:
        edit, control = edit_gate.enter_context(self.gate(
          "two-waits", "--wait", "8", "update", entry, "--notes",
          "linked edit", command="agent-changelog", barriers=2))
      self.finish(first)
      with self.gate("send", *self.new_args(task, "other"),
                     command="agent-changelog") as second:
        control.sendall(b"G")
        self.assertEqual(control.recv(1), b"R")
      self.finish(second)
    self.finish(edit)
    self.assertEqual(self.git(changes, "show", "HEAD:" + entry)
                     .count("linked edit"), 1)
    self.lint_remote_pair(tasks, changes)

  def test_linked_edit_gets_each_root_wait_after_allocation(self):
    self.linked_edit_after_two_holders(("new", "--title", "Later"))

  def test_linked_edit_gets_each_root_wait_after_log(self):
    self.linked_edit_after_two_holders(("log", "T-0001", "earlier"))

  def test_stale_log_finishes_before_concurrent_claim(self):
    task = self.task("new", "--title", "Example")
    tasks, peer = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    self.task("log", task, "peer first", actor="agent-b", root=peer)
    with self.gate("send", "--wait", "45", "log", task, "local append") as log:
      with self.gate("blocked", "--wait", "45", "claim", task) as claim:
        self.assertIsNone(claim.poll())
    results = [p.communicate(timeout=20) for p in (log, claim)]
    body = self.git(tasks, "show", "HEAD:T-0001-example.md")
    counts = [body.count(s) for s in ("peer first", "local append",
                                      "Claimed task")]
    sync = self.start("sync", "--both")
    results.append(sync.communicate(timeout=20))
    self.assertEqual((log.returncode, claim.returncode, counts, sync.returncode),
                     (0, 0, [1, 1, 1], 0), results)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"),
                     self.git(tasks, "rev-parse", "HEAD"))
    self.lint_remote_pair(tasks, changes)

  def test_second_linked_writer_only_waits_for_records_locks(self):
    task = self.task("new", "--title", "Source")
    self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    with self.gate("send", *self.new_args(task),
                   command="agent-changelog") as first:
      # Start a bounded second writer while the first is sending. The
      # blocked gate signals its first actual lock contention.
      with self.gate("blocked", "--wait", "3.5", *self.new_args(task, "second"),
                     command="agent-changelog") as second:
        self.assert_records_locked()
        for root in (self.tasks, self.changes):
          self.assertFalse((root / ".git/records-publish.lock").exists())
    self.finish(first)
    self.finish(second)
    self.assertEqual(self.git(changes, "ls-tree", "-r", "--name-only",
                              "HEAD", "entries").count(".md"), 2)

  def test_queued_task_rebases_before_linked_entry(self):
    task = self.task("new", "--title", "Source")
    tasks, peer = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    with self.gate("send", "log", task, "queued line") as log:
      self.task("log", task, "peer line", root=peer)
      with self.gate("blocked", *self.new_args(task),
                     command="agent-changelog") as entry:
        self.assertIsNone(entry.poll())
    self.finish(log)
    self.finish(entry)
    body = self.git(tasks, "show", "HEAD:T-0001-source.md")
    for line in ("queued line", "peer line"):
      self.assertEqual(body.count(line), 1)
    self.lint_remote_pair(tasks, changes)

  def test_linked_entry_leaves_pending_task_for_sync(self):
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    task = self.task("new", "--title", "Source")
    self.policy()
    self.entry(task)
    self.lint_remote_pair(tasks, changes, issue="missing task")
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, "final-")

  def test_safe_pending_link_does_not_block_note_after_rejection(self):
    task = self.task("new", "--title", "Source")
    note = self.entry(task)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    hook = changes / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    self.failure("new", "--scope", "demo", "--slug", "reject", "--kind",
                 "scratch", "--location", "scratch", "--why", "test",
                 "--cleanup-when", "later", "--cleanup-how", "remove",
                 "--task", task, command="agent-changelog")
    hook.unlink()
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", note,
                 "--notes", "following edit")
    self.lint_remote_pair(tasks, changes)
    self.assertIn("following edit", self.git(changes, "show", "HEAD:" + note))

  def test_linked_entry_with_local_only_task_log(self):
    task = self.task("new", "--title", "Source")
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy({"changelog": True})
    self.task("log", task, "local only")
    entry = self.entry(task)
    self.task("sync", "--both")
    self.assertIn("tasks: " + task, self.git(changes, "show", "HEAD:" + entry))
    self.assertNotIn("local only", self.git(tasks, "show",
                                             "HEAD:T-0001-source.md"))
    self.lint_remote_pair(tasks, changes)

  def test_transfer_with_changelog_push_disabled_allows_more_logs(self):
    source = self.task("new", "--title", "Source")
    target = self.task("new", "--title", "Target")
    entry = self.entry(source)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy({"tasks": True})
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--transfer", target, "--reason", "move")
    self.task("log", source, "safe edit")
    self.task("sync", "--both")
    self.assertIn("tasks: " + source,
                  self.git(changes, "show", "HEAD:" + entry))
    self.assertIn("safe edit", self.git(tasks, "show", "HEAD:T-0001-source.md"))
    self.lint_remote_pair(tasks, changes)

  def test_peer_log_during_entry_creation_preserves_delivery(self):
    task = self.task("new", "--title", "Source")
    tasks, peer = self.pair(self.tasks)
    changes, peer_changes = self.pair(self.changes)
    self.policy()
    with self.gate("send", "new", "--scope", "demo", "--slug", "link",
                   "--kind", "scratch", "--location", "scratch", "--why",
                   "test", "--cleanup-when", "later", "--cleanup-how",
                   "remove", "--task", task, command="agent-changelog") as proc:
      self.run_cmd("agent-task", "--agent", "agent-b", "log", task,
                   "peer log", env=dict(self.env, AGENT_TASKS_DIR=str(peer),
                                        AGENT_CHANGELOG_DIR=str(peer_changes)))
    self.finish(proc)
    self.assertIn("peer log", self.git(tasks, "show", "HEAD:T-0001-source.md"))
    self.lint_remote_pair(tasks, changes)

  def test_joint_sync_still_sends_changelog_first(self):
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    task = self.task("new", "--title", "Source")
    self.entry(task)
    self.policy()
    with self.gate("task-send", "sync", "--both") as sync:
      self.lint_remote_pair(tasks, changes, issue="missing task")
    self.finish(sync)
    self.lint_remote_pair(tasks, changes, "final-")

  def test_task_close_leaves_pending_changelog_close_for_sync(self):
    task = self.task("new", "--title", "Source", "--claim")
    entry = self.entry(task)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.run_cmd("agent-changelog", "--agent", "agent-a", "close", entry,
                 "--what", "removed")
    self.policy()
    self.task("close", task, "cancelled", "--reason", "finished")
    self.lint_remote_pair(tasks, changes, issue="open record names archived")
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, "final-")

  def test_close_uses_local_changelog_view(self):
    task = self.task("new", "--title", "Source", "--claim")
    entry = self.entry(task)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    path = self.changes / entry
    path.write_text(path.read_text().replace("status: open", "status: closed")
                    .replace("closed: ", "closed: 2025-01-01 12:00 +0000 "
                             "by agent-a -- test"))
    self.policy()
    self.task("close", task, "cancelled", "--reason", "finished")
    self.lint_remote_pair(tasks, changes, issue="open record names archived")
    self.assertIn("status: closed", path.read_text())

  def test_local_writer_waits_between_validation_and_install(self):
    task = self.task("new", "--title", "Source")
    remote, peer = self.pair(self.tasks)
    self.policy()
    self.task("log", task, "peer line", root=peer)
    with ExitStack() as stack:
      with self.gate("install", "log", task, "first writer") as first:
        second = stack.enter_context(self.gate(
          "blocked", "log", task, "second writer"))
      self.finish(first)
    self.finish(second)
    body = self.git(remote, "show", "HEAD:T-0001-source.md")
    for line in ("peer line", "first writer", "second writer"):
      self.assertEqual(body.count(line), 1)

  def paired_race(self, sync=False, reject=None):
    entry, transfer = self.transfer()
    tasks, task_peer = self.pair(self.tasks)
    changes, change_peer = self.pair(self.changes)
    if sync:
      self.task(*transfer)
    self.policy()
    args = ("sync", "--both") if sync else transfer
    with self.gate("send", *args) as paired:
      self.assert_records_locked()
      self.assertIn("lock held", self.failure(
        "--wait", "0.1", "log", "T-0002", "later edit", code=1))
      if reject:
        peer = task_peer if reject == "tasks" else change_peer
        self.git(peer, "commit", "-qm", "advance", "--allow-empty")
        self.git(peer, "push", "-q")
    self.finish(paired)
    self.lint_remote_pair(tasks, changes)
    self.task("log", "T-0002", "later edit")
    self.assertIn("tasks: T-0002", self.git(changes, "show", "HEAD:" + entry))
    path = "HEAD:T-0002-target.md"
    self.assertEqual(self.git(tasks, "show", path).count("Transferred"), 1)
    self.assertEqual(self.git(tasks, "show", path).count("later edit"), 1)

  def test_transfer_holds_both_locks_through_delivery(self):
    self.paired_race()

  def test_joint_sync_holds_both_locks_through_delivery(self):
    self.paired_race(sync=True)

  def test_stale_paired_changelog_retries_under_lock(self):
    self.paired_race(reject="changelog")

  def test_stale_paired_task_retries_under_lock(self):
    self.paired_race(reject="tasks")

  def lint_remote_pair(self, tasks, changes, prefix="fresh-", issue=None):
    env = self.env.copy()
    for remote, key in ((tasks, "AGENT_TASKS_DIR"),
                        (changes, "AGENT_CHANGELOG_DIR")):
      fresh = self.base / (prefix + remote.stem)
      self.git(self.base, "clone", "-q", remote, fresh)
      (fresh / ".records.lock").touch()
      env[key] = str(fresh)
    self.run_cmd("agent-task", "lint", env=env)
    output = self.run_cmd("agent-changelog", "lint", env=env,
                          code=1 if issue else 0)
    if issue:
      self.assertIn(issue, output)

  def test_stale_changelog_cannot_pick_up_a_later_transfer(self):
    source = self.task("new", "--title", "Source")
    first = self.task("new", "--title", "First")
    entry = self.entry(source)
    note = self.entry(source, "unrelated")
    tasks, _ = self.pair(self.tasks)
    changes, peer = self.pair(self.changes)
    self.policy()
    with self.gate("send", "update", entry, "--transfer", first,
                   "--reason", "first", command="agent-changelog") as paired:
      self.assert_records_locked()
      self.failure("--wait", "0.1", "new", "--title", "Later", code=1)
      self.failure("--wait", "0.1", "update", entry, "--transfer", source,
                   "--reason", "second", command="agent-changelog", code=1)
      with (peer / note).open("a") as stream:
        stream.write("Peer note\n")
      self.git(peer, "commit", "-qam", "Advance changelog")
      self.git(peer, "push", "-q")
    self.finish(paired)
    self.lint_remote_pair(tasks, changes)
    self.assertIn("tasks: " + first,
                  self.git(changes, "show", "HEAD:" + entry))
    self.assertIn("Peer note", self.git(changes, "show", "HEAD:" + note))
    later = self.task("new", "--title", "Later")
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--transfer", later, "--reason", "second")
    self.lint_remote_pair(tasks, changes, "final-")
    self.assertIn("tasks: " + later, self.git(changes, "show", "HEAD:" + entry))
    journals = self.git(changes, "log", "-2",
                        "--format=%(trailers:key=Records-Journal,valueonly)")
    self.assertEqual(len(set(journals.split())), 2)
    for root, remote in ((self.tasks, tasks), (self.changes, changes)):
      history = self.git(remote, "log", "--format=%b")
      for journal in journals.split():
        self.assertEqual(history.count(journal), 1)
      self.assertEqual(self.git(root, "rev-parse", "HEAD"),
                       self.git(remote, "rev-parse", "HEAD"))
      self.assertFalse(self.git(root, "status", "--porcelain"))

  def test_peer_links_task_after_changelog_acceptance(self):
    entry, transfer = self.transfer()
    tasks, peer_tasks = self.pair(self.tasks)
    changes, peer_changes = self.pair(self.changes)
    self.policy()
    with self.gate("task-send", *transfer) as paired:
      self.assert_records_locked()
      self.failure("--wait", "0.1", "close", entry, "--what", "removed",
                   command="agent-changelog", code=1)
      self.git(peer_changes, "pull", "--ff-only", "-q")
      self.assertIn("tasks: T-0002", (peer_changes / entry).read_text())
      peer = dict(self.env, AGENT_TASKS_DIR=str(peer_tasks),
                  AGENT_CHANGELOG_DIR=str(peer_changes))
      self.run_cmd("agent-changelog", "--agent", "agent-b", "new",
                   "--scope", "demo", "--slug", "later", "--kind", "scratch",
                   "--location", "other", "--why", "needed", "--cleanup-when",
                   "later", "--cleanup-how", "remove", "--task", "T-0001",
                   env=peer)
      self.run_cmd("agent-task", "--agent", "agent-b", "log", "T-0002",
                   "peer after acceptance", env=peer)
    # As in the locked implementation, retry refreshes the rejected
    # side alone. A peer on another checkout can invalidate the pair.
    self.finish(paired)
    self.lint_remote_pair(tasks, changes, issue="open record names archived")
    self.assertIn("peer after acceptance",
                  self.git(tasks, "show", "HEAD:T-0002-target.md"))
    self.assertIn("open record names archived",
                  self.failure("sync", "--both", code=5))

  def test_paired_send_accepts_valid_remote_companion_movement(self):
    _, transfer = self.transfer()
    tasks, _ = self.pair(self.tasks)
    changes, peer = self.pair(self.changes)
    self.policy()
    with self.gate("task-send", *transfer) as paired:
      self.git(peer, "pull", "--ff-only", "-q")
      self.git(peer, "commit", "-qm", "advance", "--allow-empty")
      self.git(peer, "push", "-q")
    self.finish(paired)
    self.lint_remote_pair(tasks, changes)

  def test_local_closes_cannot_enter_between_paired_sends(self):
    _, transfer = self.transfer()
    other = self.task("new", "--title", "Other", "--claim")
    linked = self.entry(other, "linked")
    tasks, peer = self.pair(self.tasks)
    changes, peer_changes = self.pair(self.changes)
    self.policy()
    with self.gate("task-send", *transfer) as paired:
      self.failure("--wait", "0.1", "close", linked, "--what", "removed",
                   command="agent-changelog", code=1)
      self.failure("--wait", "0.1", "close", other, "cancelled", "--reason",
                   "finished", code=1)
      self.run_cmd("agent-task", "--agent", "agent-b", "log", "T-0002",
                   "peer", env=dict(self.env, AGENT_TASKS_DIR=str(peer),
                                    AGENT_CHANGELOG_DIR=str(peer_changes)))
    self.finish(paired)
    self.task("log", "T-0002", "later")
    self.assertIn("status: open", self.git(changes, "show", "HEAD:" + linked))
    self.lint_remote_pair(tasks, changes)

  def test_unrelated_log_with_pending_archive_uses_locked_path(self):
    source = self.task("new", "--title", "Source")
    other = self.task("new", "--title", "Other", "--claim")
    linked = self.entry(other, "linked")
    tasks, peer = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    # Recreate the two independent pending commits after a refusal.
    # Their journals differ, so matching transfer trailers cannot help.
    for remote in (changes, tasks):
      hook = remote / "hooks/pre-receive"
      hook.write_text("#!/bin/sh\nexit 1\n")
      hook.chmod(0o755)
    self.failure("close", linked, "--what", "removed",
                 command="agent-changelog")
    self.failure("close", other, "cancelled", "--reason", "finished")
    for remote in (changes, tasks):
      (remote / "hooks/pre-receive").unlink()
    self.assertTrue((self.tasks / "archive" / (other + "-other.md")).exists())
    self.task("log", source, "peer message", root=peer)
    self.lint_remote_pair(tasks, changes)
    # The original locked path protects shared journals only. Separate
    # rejected closes can still require repair with a joint sync.
    with self.gate("send", "log", source, "unrelated following log") as follow:
      self.assert_records_locked()
    self.finish(follow)
    self.lint_remote_pair(tasks, changes, "after-log-",
                          issue="open record names archived")
    self.assertIn("status: open", self.git(changes, "show", "HEAD:" + linked))
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, "final-")
    body = self.git(tasks, "show", "HEAD:" + source + "-source.md")
    for line in ("peer message", "unrelated following log"):
      self.assertEqual(body.count(line), 1)

  def test_pending_new_link_keeps_unlinked_note_on_locked_path(self):
    note = self.entry()
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    later = self.task("new", "--title", "Later")
    entry = self.entry(later, "pending")
    self.policy()
    with self.gate("send", "update", note, "--notes", "another note",
                   command="agent-changelog") as proc:
      self.assert_records_locked()
    self.finish(proc)
    self.lint_remote_pair(tasks, changes, issue="missing task")
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, "final-")
    self.assertIn("tasks: " + later, self.git(changes, "show", "HEAD:" + entry))

  def test_disabled_changelog_push_leaves_close_local(self):
    task = self.task("new", "--title", "Other", "--claim")
    entry = self.entry(task)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy({"tasks": True})
    self.run_cmd("agent-changelog", "--agent", "agent-a", "close", entry,
                 "--what", "removed")
    self.task("close", task, "cancelled", "--reason", "finished")
    self.task("sync")
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, issue="open record names archived")
    self.policy()
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, "final-")

  def test_joint_sync_can_receive_changes_with_push_disabled(self):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    changes, peer = self.pair(self.changes)
    entry = self.entry(task, root=peer)
    self.git(peer, "push", "-q")
    self.policy({"tasks": True})
    self.task("sync", "--both")
    self.assertTrue((self.changes / entry).exists())
    self.assertEqual(self.git(self.changes, "rev-parse", "HEAD"),
                     self.git(changes, "rev-parse", "HEAD"))

  def test_transfer_log_without_archive_still_needs_its_changelog(self):
    task = self.task("new", "--title", "Example")
    target = self.task("new", "--title", "Target")
    entry = self.entry(task)
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    before = self.git(tasks, "rev-parse", "HEAD")
    self.run_cmd("agent-changelog", "--agent", "agent-a", "update", entry,
                 "--transfer", target, "--reason", "move")
    self.policy()
    self.assertIn("pending changelog", self.failure("log", task, "later"))
    with self.gate("fetch_tip", "sync") as sync:
      self.assert_records_locked()
    _, error = sync.communicate(timeout=15)
    self.assertEqual(sync.returncode, 3, error)
    self.assertIn("pending changelog", error)
    self.assertEqual(self.git(tasks, "rev-parse", "HEAD"), before)
    self.lint_remote_pair(tasks, changes)
    self.task("sync", "--both")
    self.lint_remote_pair(tasks, changes, "final-")

  def test_transfer_cannot_overtake_waiting_log(self):
    _, args = self.transfer()
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    hook = changes / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with self.gate("send", "log", "T-0002", "queued") as queued:
      self.failure("--wait", "0.1", *args, code=1)
    self.finish(queued)
    self.failure(*args)
    self.assertIn("pending changelog", self.failure("log", "T-0002", "later"))
    self.lint_remote_pair(tasks, changes)
    hook.unlink()
    self.task("sync", "--both")
    self.assertEqual(self.git(tasks, "show", "HEAD:T-0002-target.md")
                     .count("queued"), 1)

  def test_unlinked_mistake_is_independent(self):
    self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.policy()
    entry = self.run_cmd(
      "agent-changelog", "--agent", "agent-a", "mistake", "new", "--slug",
      "example", "--severity", "low", "--scope", "demo", "--summary",
      "problem", "--impact", "none", "--cause", "unknown", "--detection",
      "review", "--cleanup-options", "inspect", "--prevention", "check",
      "--status", "mitigated").strip()
    self.assertIn("status: mitigated",
                  self.git(changes, "show", "HEAD:" + entry))

  def test_concurrent_logs_each_publish_once(self):
    task = self.task("new", "--title", "Example")
    remote, _ = self.pair(self.tasks)
    self.policy()
    self.intercept()
    with ExitStack() as stack:
      with self.gate("send", "log", task, "first") as queued:
        second = stack.enter_context(self.gate("blocked", "log", task, "second"))
      self.finish(queued)
    self.finish(second)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 2)
    body = self.git(remote, "show", "HEAD:T-0001-example.md")
    for line in ("first", "second"):
      self.assertEqual(body.count(line), 1)

  def test_external_delivery_does_not_admit_a_second_writer(self):
    task = self.task("new", "--title", "Example")
    remote, _ = self.pair(self.tasks)
    self.policy()
    with self.gate("send", "log", task, "earlier") as first:
      self.git(self.tasks, "push", "-q")
      self.failure("--wait", "0.1", "log", task, "later edit", code=1)
    self.finish(first)
    body = self.git(remote, "show", "HEAD:T-0001-example.md")
    self.assertEqual(body.count("earlier"), 1)
    self.assertNotIn("later edit", body)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))

  def test_transfer_waits_for_publisher_before_taking_records_locks(self):
    _, transfer = self.transfer()
    remote, _ = self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    with self.gate("send", "log", "T-0002", "once") as log:
      self.failure("--wait", "0.1", *transfer, code=1)
      self.assertIsNone(log.poll())
    self.finish(log)
    self.task(*transfer)
    self.assertEqual(self.git(remote, "show", "HEAD:T-0002-target.md")
                     .count("once"), 1)

  def test_disabled_writes_cannot_ride_an_earlier_push(self):
    task = self.task("new", "--title", "Example")
    entry = self.entry()
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    for command, root, remote, path, args in (
        ("agent-task", self.tasks, tasks, "T-0001-example.md", ("log", task)),
        ("agent-changelog", self.changes, changes, entry,
         ("update", entry, "--notes"))):
      with self.subTest(command=command):
        self.policy()
        with self.gate("send", *args, "public", command=command) as first:
          self.policy(False)
          with self.gate("blocked", *args, "local only",
                         command=command) as second:
            self.assertIsNone(second.poll())
        self.finish(first)
        self.finish(second)
        self.assertIn("local only", (root / path).read_text())
        text = self.git(remote, "show", "HEAD:" + path)
        self.assertIn("public", text)
        self.assertNotIn("local only", text)

  def test_doctor_waits_for_earlier_writer_without_blocking_reads(self):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    self.policy()
    with self.gate("send", "log", task, "first") as writer:
      with self.gate("blocked", "doctor") as doctor:
        self.assertIn("first", self.task("--wait", "0.1", "show", task))
    self.finish(writer)
    self.finish(doctor)

  def doctor_with_queued_writer(self, unpublished=False):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    if unpublished:
      self.task("log", task, "pending")
    self.policy()
    with ExitStack() as stack:
      with self.gate("fetch_tip", "doctor") as doctor:
        writer = stack.enter_context(self.gate(
          "blocked", "log", task, "queued"))
      output, error = doctor.communicate(timeout=15)
      if unpublished:
        self.assertEqual(doctor.returncode, 1, error)
        self.assertIn("ahead 1", error)
      else:
        self.assertEqual(doctor.returncode, 0, error)
        self.assertIn("ahead 0", output)
    self.finish(writer)

  def test_doctor_still_reports_unpublished_work_beside_queue(self):
    self.doctor_with_queued_writer(unpublished=True)

  def test_doctor_ignores_writer_arriving_during_fetch(self):
    self.doctor_with_queued_writer()

  def test_independent_writer_gets_each_root_wait(self):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    self.policy()
    # Both roots need three ticks. Each fits its own four-tick wait.
    script = """
import runpy, sys
from pathlib import Path
sys.argv = sys.argv[1:]
sys.path.insert(0, str(Path(sys.argv[0]).parent))
import agent_records_core as core
class Clock:
  now = 0
  def monotonic(self):
    return self.now
  def sleep(self, seconds):
    self.now += 1
core.time = Clock()
original = core.fcntl.flock
acquired = 0
def flock(fd, mode):
  global acquired
  if mode & core.fcntl.LOCK_NB:
    if core.time.now < (3 if acquired == 0 else 6):
      raise BlockingIOError()
    acquired += 1
  return original(fd, mode)
core.fcntl.flock = flock
runpy.run_path(sys.argv[0], run_name='__main__')
"""
    result = subprocess.run(
      [sys.executable, "-c", script, BIN / "agent-task", "--agent", "agent-a",
       "--wait", "4", "log", task, "queued"], env=self.env, cwd=self.base,
      text=True, capture_output=True, timeout=15)
    self.assertEqual(result.returncode, 0, result.stderr)
    self.assertIn("queued", self.git(self.tasks, "show",
                                     "@{upstream}:T-0001-example.md"))

  def until(self, condition, description):
    deadline = time.monotonic() + 8
    while not condition():
      if time.monotonic() >= deadline:
        self.fail(description)
      time.sleep(0.025)

  @contextmanager
  def pause(self, verb, *args, crash=False, paired=False):
    # Only the first call pauses. A second publisher entering early is
    # observable in the trace even if both pushes would otherwise succeed.
    self.env.update(PAUSE=verb)
    self.intercept("""
if [ "$7" = "$PAUSE" ] && mkdir "$TRACE.started" 2>/dev/null; then
  i=0
  while [ "$i" -lt 400 ]; do
    [ -e "$TRACE.release" ] && break
    sleep 0.05
    i=$((i+1))
  done
  [ ! -e "$TRACE.abort" ] || exit 1
fi
""")
    proc = self.start(*args)
    try:
      self.until((self.base / "calls.started").exists, "no " + verb)
      if paired:
        self.assert_records_locked()
      elif verb in ("fetch", "push"):
        for root in (self.tasks, self.changes):
          with (root / ".records.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
      yield proc
    finally:
      if crash:
        (self.base / "calls.abort").touch()
        proc.kill()
      (self.base / "calls.release").touch()
      if crash:
        proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, -9)
      else:
        self.finish(proc)

  def test_reads_proceed_and_writers_wait_during_slow_push(self):
    task = self.task("new", "--title", "Example")
    remote, _ = self.pair(self.tasks)
    self.policy()
    with self.pause("push", "log", task, "first line", "--to", "agent-b"):
      self.assertIn("first line", self.task("--wait", "0.1", "show", task))
      self.assertIn(task, self.task("--wait", "0.1", "list"))
      self.assertIn("first line", self.task("--wait", "0.1", "unread",
                                           "--peek", task, actor="agent-b"))
      with self.gate("blocked", "log", task, "second line") as second:
        self.assertNotIn("second line", self.git(
          self.tasks, "show", "HEAD:T-0001-example.md"))
      self.assertEqual(self.trace.read_text().splitlines().count("push"), 1)
    self.finish(second)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))
    for text in ("first line", "second line"):
      self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                       .count(text), 1)

  def test_rejection_replays_before_writer_arriving_during_fetch(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "peer line", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    with self.pause("fetch", "log", task, "first line"):
      self.assertIn("first line", self.task("--wait", "0.1", "show", task))
      with self.gate("blocked", "log", task, "second line") as second:
        self.assertNotIn("second line", self.git(
          self.tasks, "show", "HEAD:T-0001-example.md"))
    self.finish(second)
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))
    for text in ("peer line", "first line", "second line"):
      self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                       .count(text), 1)
    self.assertEqual(self.trace.read_text().splitlines().count("fetch"), 1)
    # Stale push, successful replay, then the second writer's push.
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 3)

  def test_paired_sync_fetch_keeps_both_records_locks(self):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    self.pair(self.changes)
    with self.pause("fetch", "sync", "--both", paired=True):
      self.failure("--wait", "0.1", "show", task, code=1)

  def test_doctor_keeps_the_base_locks_during_fetch(self):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    self.policy()
    with self.pause("fetch", "doctor", paired=True):
      self.failure("--wait", "0.1", "show", task, code=1)

  def test_doctor_lints_before_fetch(self):
    self.pair(self.tasks)
    self.policy()
    self.intercept("""
if [ "$7" = fetch ]; then
  echo invalid > "$2/.next-id"
fi
""")
    self.task("doctor")
    self.assertIn("invalid .next-id", self.failure("doctor", code=1))

  def test_crash_before_push_leaves_one_syncable_journal_commit(self):
    task = self.task("new", "--title", "Example")
    remote, _ = self.pair(self.tasks)
    self.policy()
    with self.pause("push", "log", task, "save once", crash=True):
      self.assertIn("save once", self.task("--wait", "0.1", "show", task))
    self.assertNotIn("save once", self.git(remote, "show",
                                           "HEAD:T-0001-example.md"))
    self.assertFalse((self.tasks / ".records-journal.json").exists())
    journal = self.git(self.tasks, "log", "-1", "--format=%b")
    self.assertIn("Records-Journal:", journal)
    self.assertIn("ahead 1", self.failure("doctor", code=1))
    self.task("recover")
    self.task("sync")
    self.task("sync")
    self.assertEqual(self.git(remote, "log", "--format=%b").count(journal), 1)
    self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                     .count("save once"), 1)

  def test_writer_timeout_precedes_commit(self):
    task = self.task("new", "--title", "Example")
    remote, _ = self.pair(self.tasks)
    self.policy()
    with self.pause("push", "log", task, "first line"):
      error = self.failure("--wait", "0.1", "log", task, "queued line", code=1)
      self.assertNotIn("Records-Journal:", error)
    self.task("sync")
    self.assertNotIn("queued line", self.git(remote, "show",
                                             "HEAD:T-0001-example.md"))
    self.task("log", task, "queued line")
    self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                     .count("queued line"), 1)

  def test_read_during_replay_sees_original_checkout(self):
    task = self.task("new", "--title", "Example")
    _, peer = self.pair(self.tasks)
    self.task("log", task, "peer line", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    with self.pause("checkout", "log", task, "local line"):
      shown = self.task("--wait", "0.1", "show", task)
      self.assertIn("local line", shown)
      self.assertNotIn("peer line", shown)
    self.assertIn("peer line", self.task("show", task))

  def test_paired_push_keeps_both_locks(self):
    entry, args = self.transfer()
    self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    with self.pause("push", *args, paired=True):
      self.failure("--wait", "0.1", "show", "T-0002", code=1)
      self.failure("--wait", "0.1", "show", entry, code=1,
                   command="agent-changelog")

  def test_archive_without_transfer_keeps_both_locks(self):
    task = self.task("new", "--title", "Example", "--claim")
    self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    with self.gate("send", "close", task, "cancelled",
                   "--reason", "finished") as close:
      self.assert_records_locked()
    self.finish(close)

  def test_archive_after_peer_log_checks_the_changelog(self):
    task = self.task("new", "--title", "Example", "--claim")
    other = self.task("new", "--title", "Other")
    tasks, peer = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    self.task("log", other, "peer message", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.task("close", task, "cancelled", "--reason", "finished")
    self.lint_remote_pair(tasks, changes)
    self.assertIn("peer message",
                  self.git(tasks, "show", "HEAD:T-0002-other.md"))
    self.assertIn("status: cancelled", self.git(
      tasks, "show", "HEAD:archive/T-0001-example.md"))

  def test_claim_and_estimate_release_both_locks(self):
    task = self.task("new", "--title", "Example")
    self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    for args in (("claim", task),
                 ("estimate", "set", task, "example", "--tokens", "100")):
      with self.gate("send", *args) as writer:
        self.assertIn(task, self.task("--wait", "0.1", "show", task))
        for root in (self.tasks, self.changes):
          with (root / ".records.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
      self.finish(writer)

  def test_changelog_note_releases_both_locks(self):
    task = self.task("new", "--title", "Example")
    entry = self.entry()
    self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    with self.gate("send", "update", entry, "--notes", "tasks: example",
                   command="agent-changelog") as note:
      self.assertIn(task, self.task("--wait", "0.1", "show", task))
      for root in (self.tasks, self.changes):
        with (root / ".records.lock").open("rb") as lock:
          fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    self.finish(note)

  def test_unrelated_lint_error_prevents_commit_and_push(self):
    task = self.task("new", "--title", "Example")
    self.task("new", "--title", "Other")
    remote, _ = self.pair(self.tasks)
    self.policy()
    path = self.tasks / "T-0002-other.md"
    path.write_text(path.read_text() + "- broken line\n")
    self.intercept()
    self.assertIn("lint", self.failure("log", task, "never", code=1))
    self.assertNotIn("push", self.trace.read_text().splitlines())
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))

  def test_stale_write_replays_mixed_writers_and_preserves_fetch_head(self):
    task = self.task("new", "--title", "Example")
    other = self.task("new", "--title", "Other")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "remote message", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.task("log", other, "waiting message", actor="agent-c")
    fetch_head = self.tasks / ".git" / "FETCH_HEAD"
    fetch_head.write_text("left by another client\n")
    self.policy()
    self.intercept()
    self.task("log", task, "new message", "--to", "agent-b")
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 2)
    self.assertEqual(fetch_head.read_text(), "left by another client\n")
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))
    for path, message in (("T-0001-example.md", "agent-b -- remote message"),
                          ("T-0002-other.md", "agent-c -- waiting message"),
                          ("T-0001-example.md", "agent-b -- new message")):
      self.assertEqual(self.git(remote, "show", "HEAD:" + path).count(
        message), 1)
    self.assertEqual(self.git(remote, "log", "-3", "--format=%s").splitlines(),
                     ["Log T-0001 by agent-a", "Log T-0002 by agent-c",
                      "Log T-0001 by agent-b"])
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))

  def test_same_id_with_same_counter_in_archive_is_not_published(self):
    remote, peer = self.pair(self.tasks)
    task = self.task("new", "--title", "Peer", root=peer)
    self.task("claim", task, root=peer)
    self.task("close", task, "cancelled", "--reason", "done", root=peer)
    self.git(peer, "push", "-q")
    tip = self.git(remote, "rev-parse", "HEAD")
    self.policy()
    failure = self.failure("new", "--title", "Local")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    for text in (task, head, "not delivered", "renumber", "docs/records.md"):
      self.assertIn(text, failure)
    self.assertIn("renumber", self.failure("sync", code=5))
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), tip)
    self.assertFalse((self.tasks / "archive/T-0001-peer.md").exists())
    self.assertTrue((self.tasks / "T-0001-local.md").exists())

  def test_dirty_tree_prevents_replay_and_keeps_local_commit(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Remote", root=peer)
    self.git(peer, "push", "-q")
    dirty = self.tasks / "README.md"
    dirty.write_text("work in progress\n")
    self.policy()
    error = self.failure("log", task, "save once")
    self.assertIn("clean tree", error)
    self.assertIn(task, error)
    self.assertEqual(dirty.read_text(), "work in progress\n")
    self.assertEqual(self.git(self.tasks, "show", "HEAD:T-0001-example.md")
                     .count("save once"), 1)
    self.assertNotIn("save once", self.git(remote, "show",
                                           "HEAD:T-0001-example.md"))

  def test_second_race_stops_then_sync_publishes_once(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.policy()
    self.env["PEER"] = str(peer)
    self.intercept("""
if [ "$7" = push ]; then
  "$REAL_GIT" -C "$PEER" commit -q --allow-empty -m race || exit 1
  "$REAL_GIT" -C "$PEER" push -q || exit 1
fi
""")
    error = self.failure("log", task, "send once")
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 2)
    self.assertIn("sync", error)
    self.assertIn("not delivered", error)
    self.assertNotIn("send once", self.git(remote, "show",
                                           "HEAD:T-0001-example.md"))
    self.env["PATH"] = os.environ["PATH"]
    self.task("sync")
    self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                     .count("send once"), 1)

  def test_timeout_after_delivery_is_unknown_and_not_retried(self):
    remote, _ = self.pair(self.tasks)
    self.policy()
    self.env["AGENT_RECORDS_PUSH_TIMEOUT"] = "1"
    self.intercept("""
if [ "$7" = push ]; then
  "$REAL_GIT" "$@" || exit 1
  sleep 10
fi
""")
    error = self.failure("new", "--title", "Timeout")
    self.assertIn("unknown", error)
    self.assertIn("T-0001", error)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 1)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))

  def test_changed_upstream_stops_retry(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.intercept("""
if [ "$7" = push ]; then
  "$REAL_GIT" "$@"
  status=$?
  "$REAL_GIT" -C "$2" remote set-url mirror elsewhere
  exit "$status"
fi
""")
    error = self.failure("log", task, "kept")
    self.assertIn("upstream", error)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 1)
    self.assertNotIn("fetch", self.trace.read_text().splitlines())
    self.assertNotIn("kept", self.git(remote, "show", "HEAD:T-0001-example.md"))

  def test_sync_rejects_duplicate_ids_already_on_remote(self):
    self.task("new", "--title", "Example")
    _, peer = self.pair(self.tasks)
    (peer / "T-0001-copy.md").write_bytes(
      (peer / "T-0001-example.md").read_bytes())
    self.git(peer, "add", "T-0001-copy.md")
    self.git(peer, "commit", "-qm", "Duplicate")
    self.git(peer, "push", "-q")
    old = self.git(self.tasks, "rev-parse", "HEAD")
    self.assertIn("duplicate task ID", self.failure("sync", code=5))
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), old)

  def test_diverged_changelog_rejects_same_path(self):
    task = self.task("new", "--title", "Example")
    entry = self.entry(task)
    remote, peer = self.pair(self.changes)
    self.run_cmd("agent-changelog", "--agent", "agent-b", "update",
                 entry, "--location", "elsewhere",
                 env=dict(self.env, AGENT_CHANGELOG_DIR=str(peer)))
    self.git(peer, "push", "-q")
    self.policy({"changelog": True})
    error = self.failure("update", entry, "--notes", "new note",
                         command="agent-changelog")
    self.assertIn(entry, error)
    self.assertIn("not delivered", error)
    self.assertNotIn("new note", self.git(remote, "show", "HEAD:" + entry))

  def transfer(self):
    source = self.task("new", "--title", "Source")
    target = self.task("new", "--title", "Target")
    self.task("claim", source)
    entry = self.entry(source)
    args = ("close", source, "cancelled", "--transfer", target,
            "--reason", "moved")
    return entry, args

  def test_pair_validated_before_first_push(self):
    _, args = self.transfer()
    tasks, _ = self.pair(self.tasks)
    changes, peer = self.pair(self.changes)
    # Each side lints alone. Together they leave an open record pointing
    # to the task that was archived in the unpublished local operation.
    self.entry("T-0001", slug="late", root=peer)
    self.git(peer, "push", "-q")
    before = [self.git(r, "rev-parse", "HEAD") for r in (tasks, changes)]
    self.policy()
    self.intercept()
    error = self.failure(*args)
    self.assertIn("open record names archived task", error)
    self.assertNotIn("push", self.trace.read_text().splitlines())
    self.assertEqual(before, [self.git(r, "rev-parse", "HEAD")
                              for r in (tasks, changes)])

  def test_second_hook_rejection_reports_partial_delivery_and_recovery(self):
    entry, args = self.transfer()
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    hook = tasks / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho 'fetch first' >&2\nexit 1\n")
    hook.chmod(0o755)
    self.policy()
    self.intercept()
    error = self.failure(*args)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 2)
    self.assertIn("changelog: delivered", error)
    self.assertIn("tasks: not delivered", error)
    for root in (self.tasks, self.changes):
      self.assertIn(self.git(root, "rev-parse", "HEAD"), error)
      self.assertIn(self.git(root, "log", "-1", "--format=%b")
                    .split(": ")[1], error)
    self.assertIn("tasks: T-0002", self.git(changes, "show", "HEAD:" + entry))
    self.assertIn("status: in-progress", self.git(tasks, "show",
                                                 "HEAD:T-0001-source.md"))
    hook.unlink()
    with self.gate("task-send", "sync") as recovery:
      self.assert_records_locked()
    self.finish(recovery)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 3)
    self.assertEqual(self.git(tasks, "show", "HEAD:T-0002-target.md")
                     .count("Transferred from T-0001"), 1)

  def test_push_disabled_side_needs_no_upstream_in_cross_operation(self):
    entry, args = self.transfer()
    changes, _ = self.pair(self.changes)
    self.policy({"changelog": True})
    self.task(*args)
    self.assertIn("tasks: T-0002", self.git(changes, "show", "HEAD:" + entry))

  def test_timeout_on_retry_then_sync_does_not_duplicate_a_log(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "remote line", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.env["AGENT_RECORDS_PUSH_TIMEOUT"] = "1"
    self.intercept("""
if [ "$7" = push ]; then
  "$REAL_GIT" "$@" || exit $?
  sleep 10
fi
""")
    error = self.failure("log", task, "deliver once")
    self.assertIn("unknown", error)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 2)
    self.env["PATH"] = os.environ["PATH"]
    self.task("sync")
    self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                     .count("deliver once"), 1)
    self.assertEqual(self.git(remote, "log", "--format=%s")
                     .count("Log T-0001 by agent-a"), 1)

  def test_non_linear_local_backlog_refused_before_push(self):
    task = self.task("new", "--title", "Example")
    remote, _ = self.pair(self.tasks)
    self.git(self.tasks, "switch", "-qc", "side")
    self.task("log", task, "message")
    self.git(self.tasks, "switch", "-q", "team")
    self.git(self.tasks, "merge", "--no-ff", "-qm", "Merged", "side")
    self.policy()
    self.assertIn("non-linear", self.failure("log", task, "another"))
    self.assertNotIn("message", self.git(remote, "show",
                                         "HEAD:T-0001-example.md"))

  def test_changed_second_upstream_aborts_after_first_push(self):
    _, args = self.transfer()
    tasks, _ = self.pair(self.tasks)
    self.pair(self.changes)
    self.policy()
    self.env["TASKS"] = str(self.tasks)
    self.intercept("""
if [ "$7" = push ] && [ "$2" != "$TASKS" ]; then
  "$REAL_GIT" "$@" || exit $?
  "$REAL_GIT" -C "$TASKS" remote set-url mirror elsewhere
  exit 0
fi
""")
    error = self.failure(*args)
    self.assertIn("changelog: delivered", error)
    self.assertIn("tasks: not delivered", error)
    self.assertIn("upstream", error)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 1)
    self.assertIn("status: in-progress", self.git(tasks, "show",
                                                 "HEAD:T-0001-source.md"))

  def test_sync_prevents_replay_of_existing_journal(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "same journal")
    self.git(peer, "commit", "-q", "--allow-empty", "-m", "Intervening")
    local = self.git(self.tasks, "rev-parse", "HEAD")
    self.git(peer, "fetch", "-q", self.tasks, local)
    self.git(peer, "cherry-pick", local)
    self.git(peer, "push", "-q")
    self.policy()
    self.assertIn("journal", self.failure("sync", code=5))
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), local)
    self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                     .count("same journal"), 1)

  def test_paired_sync_accepts_peer_transfer_to_a_new_task(self):
    source = self.task("new", "--title", "Source")
    self.task("claim", source)
    entry = self.entry(source)
    _, tasks = self.pair(self.tasks)
    _, changes = self.pair(self.changes)
    peer = dict(self.env, AGENT_TASKS_DIR=str(tasks),
                AGENT_CHANGELOG_DIR=str(changes))
    target = self.run_cmd("agent-task", "--agent", "agent-a", "new",
                          "--title", "Target", env=peer).strip()
    self.run_cmd("agent-task", "--agent", "agent-a", "close", source,
                 "cancelled", "--reason", "moved", "--transfer", target,
                 env=peer)
    self.git(changes, "push", "-q")
    self.git(tasks, "push", "-q")
    for name in ("agent-task", "agent-changelog"):
      self.assertIn("--both", self.failure("sync", command=name, code=5))
    self.intercept()
    self.task("sync", "--both")
    self.assertNotIn("push", self.trace.read_text().splitlines())
    self.assertIn("tasks: " + target, (self.changes / entry).read_text())
    self.assertTrue((self.tasks / "archive/T-0001-source.md").exists())
    self.run_cmd("agent-task", "lint")
    self.run_cmd("agent-changelog", "lint")

  def test_failed_first_push_blocks_later_task_only_publication(self):
    entry, args = self.transfer()
    tasks, _ = self.pair(self.tasks)
    changes, _ = self.pair(self.changes)
    old = self.git(tasks, "rev-parse", "HEAD")
    hook = changes / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    self.policy()
    self.assertIn("changelog: not delivered", self.failure(*args))
    for command in (("sync",), ("log", "T-0002", "follow-up")):
      error = self.failure(*command)
      self.assertIn("agent-changelog", error)
      self.assertIn("sync", error)
      self.assertEqual(self.git(tasks, "rev-parse", "HEAD"), old)
    hook.unlink()
    self.run_cmd("agent-changelog", "--agent", "agent-a", "sync", "--both")
    self.assertIn("tasks: T-0002", self.git(changes, "show", "HEAD:" + entry))
    self.assertEqual(self.git(tasks, "show", "HEAD:T-0002-target.md")
                     .count("follow-up"), 1)

  def test_install_failure_is_recovery_and_no_retry_push(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.intercept('if [ "$7" = read-tree ]; then exit 1; fi')
    error = self.failure("log", task, "queued", code=5)
    self.assertIn("Inspect", error)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 1)
    self.assertNotIn("queued", self.git(remote, "show",
                                         "HEAD:T-0001-example.md"))

  def test_invalid_peer_marker_preserves_local_delivery_diagnostics(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.policy()
    for number, marker in enumerate(([], {"kind": "tasks", "allow": [3]},
                                     {"kind": "tasks", "allow": "bad"})):
      with self.subTest(marker=marker):
        (peer / ".agent-records").write_text(json.dumps(marker))
        self.git(peer, "commit", "-qam", "Invalid marker")
        self.git(peer, "push", "-q")
        error = self.failure("log", task, "saved " + str(number))
        for text in (task, "Records-Journal:", "not delivered",
                     ".agent-records", self.git(self.tasks, "rev-parse",
                                               "HEAD")):
          self.assertIn(text, error)
        self.assertNotIn("saved", self.git(remote, "show",
                                            "HEAD:T-0001-example.md"))
        self.assertEqual(self.git(self.tasks, "show", "HEAD:T-0001-example.md")
                         .count("saved "), number + 1)
