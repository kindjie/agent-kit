"""Replay safety when another machine, a signal or a crash intervenes."""

import json
import os
import signal

from tests.agent_records_support import HANG
from tests.test_agent_records_contention import ContentionFixture, NAME

# Hold a publisher in its first private checkout, after its fetch.
HOLD_PREPARATION = """
case "$*" in *" --template="*)
  if mkdir "$HELD" 2>/dev/null; then
    while [ ! -e "$RELEASE" ]; do sleep .02; done
  fi;;
esac
"""


class JointFixture(ContentionFixture):
  def setUp(self):
    super().setUp()
    self.change_remote, self.change_peer = self.pair(self.changes)
    self.policy()

  def lint(self):
    self.run_cmd("agent-task", "lint")
    self.run_cmd("agent-changelog", "lint")


class JointValidationTest(JointFixture):
  def race(self, command, *options):
    """Close a task locally while a sync prepares a peer's entry for it."""
    self.task("claim", self.example)
    entry = self.entry(self.example, root=self.change_peer)
    self.git(self.change_peer, "push", "-q")
    self.hold(HOLD_PREPARATION)
    syncing = self.start("--agent", "agent-b", "sync", *options,
                         command=command)
    self.until((self.base / "held").exists, "sync did not prepare")
    closing = self.start("--agent", "agent-a", "close", self.example,
                         "cancelled", "--reason", "obsolete")
    self.until(lambda: "T-0001" not in self.git(
      self.tasks, "ls-tree", "--name-only", "HEAD"), "task did not close")
    self.release()
    self.assertIn("open record names archived task", self.finish(syncing, 5))
    self.finish(closing)
    self.assertFalse((self.changes / entry).exists())
    self.lint()

  def test_joint_sync_checks_a_task_closed_during_preparation(self):
    self.race("agent-task", "--both")

  def test_changelog_sync_checks_a_task_closed_during_preparation(self):
    self.race("agent-changelog")


class JointInstallTest(JointFixture):
  def interrupt(self, body):
    """Kill a joint sync that brings an entry and its new task together."""
    self.task("claim", self.example)
    self.entry_path = self.entry(self.example)
    for root in (self.peer, self.change_peer):
      self.git(root, "pull", "-q")
    self.policy(False)
    env = dict(self.env, AGENT_TASKS_DIR=str(self.peer),
               AGENT_CHANGELOG_DIR=str(self.change_peer))
    self.run_cmd("agent-task", "--agent", "agent-a", "new", "--title",
                 "Target", env=env)
    self.run_cmd("agent-task", "--agent", "agent-a", "close", self.example,
                 "cancelled", "--reason", "moved", "--transfer", "T-0002",
                 env=env)
    for root in (self.peer, self.change_peer):
      self.git(root, "push", "-q")
    self.policy()
    self.old = [self.git(root, "rev-parse", "HEAD")
                for root in (self.tasks, self.changes)]
    path = self.env["PATH"]
    self.env.update(TASKS=str(self.tasks), CHANGES=str(self.changes))
    self.hold(body)
    child = self.start("--agent", "agent-b", "sync", "--both")
    child.communicate(timeout=HANG)
    self.assertEqual(child.returncode, -signal.SIGKILL)
    self.env["PATH"] = path

  def settled(self, moved):
    for command in ("agent-task", "agent-changelog"):
      self.run_cmd(command, "list", code=5)
    self.run_cmd("agent-changelog", "--agent", "agent-b", "recover")
    self.assertEqual([self.git(root, "rev-parse", "HEAD") for root in
                      (self.tasks, self.changes)] == self.old, not moved)
    for root in (self.tasks, self.changes):
      self.assertFalse((root / ".records-journal.json").exists())
      self.assertFalse(self.git(root, "status", "--porcelain"))
    self.assertEqual((self.tasks / "T-0002-target.md").exists(), moved)
    self.lint()
    self.task("sync", "--both")
    self.assertIn("tasks: T-0002",
                  (self.changes / self.entry_path).read_text())

  def test_killed_before_either_store_moves(self):
    self.interrupt("""
if [ "$7" = read-tree ]; then kill -9 "$PPID"; exit 1; fi
""")
    self.settled(moved=False)

  def test_killed_between_the_stores(self):
    self.interrupt("""
if [ "$7" = read-tree ] && [ "$2" = "$TASKS" ]; then
  kill -9 "$PPID"; exit 1
fi
""")
    # One store alone cannot decide, so it must not guess.
    env = {key: value for key, value in self.env.items()
           if key != "AGENT_TASKS_DIR"}
    self.run_cmd("agent-changelog", "--agent", "agent-b", "recover", env=env,
                 code=5)
    self.settled(moved=True)

  def test_killed_with_one_journal_left(self):
    self.interrupt("""
if [ "$7" = update-ref ] && [ "$2" = "$TASKS" ]; then
  "$REAL_GIT" "$@"
  rm "$CHANGES/.records-journal.json"
  kill -9 "$PPID"; exit 1
fi
""")
    self.settled(moved=True)


class InterruptTest(ContentionFixture):
  def test_git_ends_before_an_interrupted_parent_unlocks(self):
    self.append_peer(self.peer, "- 2099-01-01 00:00:00 +0000 agent-b -- far\n")
    self.hold("""
if [ "$7" = read-tree ] && mkdir "$HELD" 2>/dev/null; then
  echo $$ > "$HELD/pid"
  while [ ! -e "$RELEASE" ]; do sleep .02; done
fi
""")
    child = self.log("near")
    pid = self.base / "held/pid"
    self.until(lambda: pid.exists() and pid.read_text(), "no installation")
    child.send_signal(signal.SIGINT)
    child.communicate(timeout=HANG)
    self.assertNotEqual(child.returncode, 0)
    with self.assertRaises(ProcessLookupError):
      os.kill(int(pid.read_text()), 0)
    self.task("recover")
    self.release()
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))
    self.task("sync")
    for note in ("near", "far"):
      self.assertEqual(self.text().count(" -- " + note), 1)


class DeliveryEvidenceTest(ContentionFixture):
  def test_unusual_trailer_settings_never_fake_a_delivery(self):
    self.git(self.tasks, "config", "trailer.separators", "=")
    self.task("log", self.example, "sent")
    self.assertEqual(self.text().count(" -- sent"), 1)

  def test_expired_wait_reports_unknown_delivery_and_its_commit(self):
    # The first push has been accepted, but its writer does not know yet.
    self.hold("""
if [ "$7" = push ] && [ "$(grep -c '^push$' "$TRACE")" = 2 ]; then
  "$REAL_GIT" "$@"
  status=$?
  mkdir "$HELD"
  while [ ! -e "$RELEASE" ]; do sleep .02; done
  exit "$status"
fi
if [ "$7" = push ]; then
  mkdir "$RELEASE.stale"
  while [ ! -e "$RELEASE.second" ]; do sleep .02; done
fi
""")
    self.append_peer(self.peer, "- 2001-01-01 00:00:00 +0000 agent-b -- far\n")
    first = self.log("first")
    self.until((self.base / "release.stale").exists, "no first push")
    second = self.start("--wait", "3", "--agent", "agent-b", "log",
                        self.example, "second")
    self.until(lambda: "second" in self.text(self.tasks), "second commit")
    commit = self.git(self.tasks, "rev-parse", "HEAD")
    (self.base / "release.second").touch()
    self.until((self.base / "held").exists, "no accepted push")
    error = self.finish(second, 3)
    self.assertIn("tasks: delivery unknown, local commit " + commit, error)
    self.assertNotIn("not delivered", error)
    self.release()
    self.finish(first)
    self.assertEqual(self.text().count(" -- second"), 1)


class ArchivedTaskTest(ContentionFixture):
  ARCHIVED = "archive/" + NAME

  def close_on_peer(self):
    self.task("claim", self.example, root=self.peer)
    self.task("close", self.example, "cancelled", "--reason", "obsolete",
              root=self.peer)
    self.git(self.peer, "push", "-q")

  def refused(self, *args, reason="was moved"):
    before = self.git(self.remote, "rev-parse", "HEAD")
    error = self.failure(*args)
    self.assertIn(reason, error)
    self.assertNotIn("renumber", error)
    self.assertEqual(self.git(self.remote, "rev-parse", "HEAD"), before)

  def test_log_follows_a_task_closed_on_another_machine(self):
    self.policy(False)
    self.close_on_peer()
    self.task("log", self.example, "one", actor="agent-b")
    seen = json.loads(self.run_cmd("agent-task", "show", self.example,
                                   "--json"))["cursor"]
    self.policy()
    self.task("log", self.example, "two", actor="agent-b")
    journals = self.git(self.tasks, "log", "-2", "--format=%b")
    self.assertEqual(self.git(self.remote, "log", "-2", "--format=%b"),
                     journals)
    closed = self.git(self.peer, "show", "HEAD:" + self.ARCHIVED)
    text = self.git(self.remote, "show", "HEAD:" + self.ARCHIVED)
    # The closed document is kept whole. Only the new lines are added.
    self.assertTrue(text.startswith(closed))
    self.assertEqual([line.rpartition(" -- ")[2] for line in
                      text[len(closed):].split("\n") if line], ["one", "two"])
    names = self.git(self.remote, "ls-tree", "--name-only", "HEAD")
    self.assertNotIn(NAME, names)
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))
    after = json.loads(self.run_cmd("agent-task", "show", self.example,
                                    "--json", "--after", seen))["log"]
    self.assertEqual([line.rpartition(" -- ")[2] for line in after],
                     ["Claimed task", "Closed cancelled: obsolete", "two"])
    self.run_cmd("agent-task", "lint")
    self.task("new", "--title", "Unrelated")
    self.assertEqual(self.git(self.remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))

  def test_header_edit_does_not_follow_a_closed_task(self):
    self.close_on_peer()
    self.refused("set", self.example, "--priority", "P1")

  def test_edited_line_does_not_follow_a_closed_task(self):
    self.close_on_peer()
    path = self.tasks / NAME
    path.write_text(path.read_text().replace("Created task", "Made task"))
    self.git(self.tasks, "commit", "-qam", "Edit")
    self.refused("log", self.example, "late", reason="conflicting task edits")

  def test_log_does_not_follow_a_renamed_task(self):
    self.close_on_peer()
    self.git(self.peer, "mv", self.ARCHIVED, "archive/T-0001-other.md")
    self.git(self.peer, "commit", "-qm", "Rename")
    self.git(self.peer, "push", "-q")
    self.refused("log", self.example, "late")

  def test_local_closure_does_not_absorb_a_remote_line(self):
    self.task("claim", self.example)
    self.git(self.peer, "pull", "-q")
    self.append_peer(self.peer, "- 2099-01-01 00:00:00 +0000 agent-b -- far\n")
    self.refused("close", self.example, "cancelled", "--reason", "obsolete")
