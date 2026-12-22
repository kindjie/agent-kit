"""Replay safety when another machine, a signal or a crash intervenes."""

import json
import os
import re
import signal
import subprocess
import sys

from tests.agent_records_support import BIN, HANG
from tests.test_agent_records_contention import ContentionFixture, NAME, core

# Hold a publisher at its first use of a commit's files, after its fetch.
HOLD_PREPARATION = """
if [ "$7" = ls-tree ] && grep -q '^fetch$' "$TRACE" &&
   mkdir "$HELD" 2>/dev/null; then
  while [ ! -e "$RELEASE" ]; do sleep .02; done
fi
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
    # The queued close passes every local check, but not the remote one.
    self.held(self.finish(closing, 3))
    self.assertFalse((self.changes / entry).exists())
    self.lint()
    env = dict(self.env, AGENT_CHANGELOG_DIR=str(self.change_peer))
    self.run_cmd("agent-changelog", "--agent", "agent-a", "close", entry,
                 "--what", "removed", env=env)
    self.git(self.change_peer, "push", "-q")
    self.task("sync", "--both")
    self.lint_remotes()

  def held(self, error):
    self.assertIn("the published stores would disagree", error)
    self.assertIn("open record names archived task", error)
    self.assertIn(": not delivered", error)
    self.lint_remotes()

  def lint_remotes(self):
    """A new machine must be able to clone both stores and pass lint."""
    self.clones = getattr(self, "clones", 0) + 1
    roots = [self.clone(remote, self.base / f"{remote.stem}-{self.clones}")
             for remote in (self.remote, self.change_remote)]
    env = dict(self.env, AGENT_TASKS_DIR=str(roots[0]),
               AGENT_CHANGELOG_DIR=str(roots[1]))
    for command in ("agent-task", "agent-changelog"):
      self.run_cmd(command, "lint", env=env)

  def test_joint_sync_checks_a_task_closed_during_preparation(self):
    self.race("agent-task", "--both")

  def test_changelog_sync_checks_a_task_closed_during_preparation(self):
    self.race("agent-changelog")

  def test_entry_for_a_task_closed_on_another_machine_is_held(self):
    self.task("claim", self.example, root=self.peer)
    self.task("close", self.example, "cancelled", "--reason", "obsolete",
              root=self.peer)
    self.git(self.peer, "push", "-q")
    self.held(self.failure(
      "new", "--scope", "demo", "--slug", "late", "--kind", "scratch",
      "--location", "scratch", "--why", "needed", "--cleanup-when", "later",
      "--cleanup-how", "remove", "--task", self.example,
      command="agent-changelog"))

  def test_plain_log_does_not_wait_for_the_other_store(self):
    self.git(self.changes, "remote", "set-url", "mirror", "/nonexistent")
    self.task("log", self.example, "quick")
    self.assertEqual(self.text().count(" -- quick"), 1)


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
    self.interrupt(self.BETWEEN)
    # One store alone cannot decide, so it must not guess.
    env = {key: value for key, value in self.env.items()
           if key != "AGENT_TASKS_DIR"}
    self.run_cmd("agent-changelog", "--agent", "agent-b", "recover", env=env,
                 code=5)
    self.settled(moved=True)

  BETWEEN = """
if [ "$7" = read-tree ] && [ "$2" = "$TASKS" ]; then
  kill -9 "$PPID"; exit 1
fi
"""

  def recover_refused(self, reason, **env):
    result = subprocess.run(
      [sys.executable, str(BIN / "agent-changelog"), "--agent", "agent-b",
       "recover"], env=dict(self.env, **env), cwd=self.base, text=True,
      capture_output=True, timeout=HANG)
    self.assertEqual(result.returncode, 5, result.stderr)
    self.assertIn(reason, result.stderr)
    self.assertTrue((self.changes / ".records-journal.json").exists())

  def test_recovery_refuses_another_clone_of_the_counterpart(self):
    self.interrupt(self.BETWEEN)
    other = self.clone(self.remote, self.base / "other")
    self.recover_refused("belongs with " + str(self.tasks.resolve()),
                         AGENT_TASKS_DIR=str(other))
    self.settled(moved=True)

  def test_recovery_refuses_a_journal_from_another_sync(self):
    self.interrupt(self.BETWEEN)
    path = self.tasks / ".records-journal.json"
    original = path.read_text()
    path.write_text(json.dumps(dict(json.loads(original), id="other")))
    self.recover_refused("different operations")
    path.write_text(original)
    self.settled(moved=True)

  def test_recovery_refuses_a_counterpart_that_never_moved(self):
    self.interrupt(self.BETWEEN)
    path = self.tasks / ".records-journal.json"
    original = path.read_text()
    path.unlink()
    self.recover_refused("does not hold its half")
    path.write_text(original)
    self.settled(moved=True)

  def test_recovery_keeps_work_staged_after_the_interruption(self):
    self.interrupt("""
if [ "$7" = read-tree ]; then kill -9 "$PPID"; exit 1; fi
""")
    readme = self.changes / "README.md"
    original = readme.read_text()
    readme.write_text(original + "Staged\n")
    self.git(self.changes, "add", "README.md")
    readme.write_text(original)
    self.recover_refused("staged changes")
    self.assertIn("Staged", self.git(self.changes, "show", ":README.md"))
    self.git(self.changes, "restore", "--staged", "README.md")
    self.settled(moved=False)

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

  def test_owner_log_follows_without_renewing_the_claim(self):
    self.task("claim", self.example)
    # A log in the same second as the claim would have nothing to renew.
    path = self.tasks / NAME
    path.write_text(re.sub(
      r"(?m)^expires: .*$", "expires: " + core.stamp(
        core.now() + core.timedelta(hours=1)), path.read_text()))
    self.git(self.tasks, "commit", "-qam", "Shorten the claim")
    self.git(self.tasks, "push", "-q")
    self.git(self.peer, "pull", "-q")
    self.task("close", self.example, "cancelled", "--reason", "obsolete",
              root=self.peer)
    self.git(self.peer, "push", "-q")
    self.policy(False)
    self.task("log", self.example, "owner")
    old, new = (re.search(r"^expires: (.*)$", self.text(self.tasks, rev),
                          re.MULTILINE)[1] for rev in ("HEAD^", "HEAD"))
    self.assertLess(core.parse_time(old), core.parse_time(new),
                    self.git(self.tasks, "log", "-3", "-p"))
    self.task("log", self.example, "helper", actor="agent-b")
    self.policy()
    self.task("sync")
    closed = self.git(self.peer, "show", "HEAD:" + self.ARCHIVED)
    text = self.git(self.remote, "show", "HEAD:" + self.ARCHIVED)
    self.assertIn("\nexpires: \n", closed)
    self.assertTrue(text.startswith(closed))
    self.assertEqual([line.rpartition(" -- ")[2] for line in
                      text[len(closed):].split("\n") if line],
                     ["owner", "helper (not owner)"])
    self.run_cmd("agent-task", "lint")

  def test_claim_extension_does_not_follow_a_closed_task(self):
    self.task("claim", self.example, "--hours", "1")
    self.git(self.peer, "pull", "-q")
    self.task("close", self.example, "cancelled", "--reason", "obsolete",
              root=self.peer)
    self.git(self.peer, "push", "-q")
    self.refused("claim", self.example, "--hours", "5")

  def test_line_above_the_end_does_not_follow_a_closed_task(self):
    self.close_on_peer()
    path = self.tasks / NAME
    path.write_text(path.read_text().replace(
      "## Log\n", "## Log\n- 2001-01-01 00:00:00 +0000 agent-b -- above\n"))
    self.git(self.tasks, "commit", "-qam", "Insert")
    self.refused("log", self.example, "late")

  def test_log_does_not_follow_a_task_closed_twice(self):
    self.close_on_peer()
    self.task("reopen", self.example, "--reason", "again", root=self.peer)
    self.task("claim", self.example, root=self.peer)
    self.task("close", self.example, "cancelled", "--reason", "obsolete",
              root=self.peer)
    self.git(self.peer, "push", "-q")
    self.refused("log", self.example, "late")

  def test_documented_steps_clear_one_blocked_commit(self):
    self.close_on_peer()
    self.refused("set", self.example, "--priority", "P1")
    blocked = self.git(self.tasks, "rev-parse", "HEAD")
    self.failure("new", "--title", "Unrelated")
    self.git(self.tasks, "rebase", "-q", "--onto", blocked + "^", blocked)
    self.task("sync")
    names = self.git(self.remote, "ls-tree", "-r", "--name-only", "HEAD")
    self.assertIn("T-0002-unrelated.md", names)
    self.assertIn(self.ARCHIVED, names)
    self.run_cmd("agent-task", "lint")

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
