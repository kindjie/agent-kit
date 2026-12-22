"""Batch acceptance through the real CLI, journal and Git publisher."""

import subprocess
import sys

from tests.agent_records_support import BIN
from tests.test_agent_records_publish import PublishFixture


class BatchTest(PublishFixture):
  def setUp(self):
    super().setUp()
    self.a = self.task("new", "--title", "First")
    self.b = self.task("new", "--title", "Second")

  def batch(self, text, *args, code=0):
    result = subprocess.run(
      [sys.executable, str(BIN / "agent-task"), "batch", "--agent",
       "agent-a", *args], input=text, text=True, env=self.env,
      cwd=self.base, capture_output=True, timeout=15)
    self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
    return result

  def test_ordered_operations_publish_once(self):
    remote, _ = self.pair(self.tasks)
    self.policy()
    self.intercept()
    script = [
      f"claim {self.a}",
      f"set {self.a} --priority P1",
      f"status {self.a} in-review",
      f"check {self.a} docs --evidence 'see guide'",
      f"uncheck {self.a} docs --reason stale",
      f"link {self.a} --related {self.b}",
      f"log {self.b} --to peer,other 'review #4 $HOME'",
      f"release {self.a} --note finished",
      f"claim {self.b}",
      f"close {self.b} cancelled --reason duplicate",
      f"link {self.a} --remove {self.b} --reason obsolete",
    ]
    out = self.batch("\n".join(script), "-").stdout
    self.assertEqual(out.splitlines(), [
      f"{n} {op} {task} ok" for n, (op, task, *_) in
      enumerate((line.split() for line in script), 1)])
    trace = self.trace.read_text().splitlines()
    # One layout check before commit and one clean guard. The check before the
    # push reads the commit's own file list.
    self.assertEqual(trace.count("ls-files"), 2)
    self.assertEqual(trace.count("commit"), 1)
    self.assertEqual(trace.count("push"), 1)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))
    first = self.git(remote, "show", f"HEAD:{self.a}-first.md")
    second = self.git(remote, "show", f"HEAD:archive/{self.b}-second.md")
    for part in ("priority: P1", "owner: none", "Unchecked docs",
                 "Released task: finished"):
      self.assertIn(part, first)
    self.assertIn("agent-a -> peer,other -- review #4 $HOME", second)
    self.assertIn("Removed relation", second)
    self.task("lint")

  def test_bad_input_never_starts_execution(self):
    before = self.git(self.tasks, "rev-parse", "HEAD")
    for bad in ("new --title no", "batch", "log T-0001 'unclosed",
                "set T-0001 --priority P9", "log T-0001 msg --ag=peer",
                "set T-0001 --plan -", "log --help", "log T-0001 -h"):
      with self.subTest(bad=bad):
        result = self.batch(f"check {self.a} docs --na none\n\n{bad}", code=2)
        self.assertIn("line 3", result.stderr)
        self.assertEqual(result.stdout, "")
    self.batch("  \n", code=2)
    self.batch("", "absent", code=2)
    self.assertEqual(before, self.git(self.tasks, "rev-parse", "HEAD"))

  def test_refusal_preserves_every_path_and_unread(self):
    self.task("claim", self.b, actor="peer")
    self.task("log", self.a, "--to", "agent-a", "pending", actor="peer")
    before = self.git(self.tasks, "rev-parse", "HEAD")
    for bad, code, reason in (
        (f"claim {self.b}", 1, "claimed by peer"),
        (f"close {self.a} done", 1, "checklist"),
        (f"log {self.b} msg --to 'bad id'", 2, "recipient"),
        (f"link {self.a} --related {self.b}", 1, "claimed by peer"),
        (f"link {self.a} --ref a,b", 2, "comma")):
      with self.subTest(bad=bad):
        text = f"claim {self.a}\nlog {self.a} hi\n{bad}"
        result = self.batch(text, code=code)
        self.assertEqual(result.stdout, "")
        self.assertIn("line 3", result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertEqual(result.stderr.count("peer -> agent-a -- pending"), 1)
        self.assertEqual(before, self.git(self.tasks, "rev-parse", "HEAD"))
        self.assertEqual(self.git(self.tasks, "status", "--porcelain"), "")

  def test_checks_can_complete_before_close_and_cannot_follow_release(self):
    self.task("claim", self.a)
    refused = self.batch(f"release {self.a} --note done\n"
                         f"check {self.a} docs --na none", code=1)
    self.assertIn("line 2", refused.stderr)
    self.assertIn("claim task before check", refused.stderr)
    self.batch("".join(f"check {self.a} {item} --evidence verified\n"
                       for item in ("merged", "cleanup", "docs",
                                    "work-reviewed")) +
               f"close {self.a} done")
    self.assertIn("status: done",
                  (self.tasks / f"archive/{self.a}-first.md").read_text())

  def test_dirty_second_path_identifies_line_and_keeps_local_edits(self):
    path = self.tasks / f"{self.b}-second.md"
    dirty = path.read_bytes() + b"\n"
    path.write_bytes(dirty)
    before = self.git(self.tasks, "rev-parse", "HEAD")
    result = self.batch(f"log {self.a} early\nlog {self.b} late", code=1)
    self.assertIn("line 2", result.stderr)
    self.assertIn("dirty", result.stderr)
    self.assertEqual(before, self.git(self.tasks, "rev-parse", "HEAD"))
    self.assertEqual(path.read_bytes(), dirty)

  def test_transfer_chain_and_late_refusal(self):
    third = self.task("new", "--title", "Third")
    entry = self.entry(self.a)
    script = (f"claim {self.a}\nclaim {self.b}\n"
              f"close {self.a} superseded --by {self.b} --reason moved\n"
              f"close {self.b} cancelled --transfer {third} --reason moved")
    file = self.base / "commands"
    file.write_text(script + f"\nlog {self.b} too-late")
    roots = (self.tasks, self.changes)
    before = [self.git(r, "rev-parse", "HEAD") for r in roots]
    self.assertIn("line 5", self.batch("", file, code=1).stderr)
    for root, head in zip(roots, before):
      self.assertEqual(self.git(root, "rev-parse", "HEAD"), head)
      self.assertEqual(self.git(root, "status", "--porcelain"), "")
    file.write_text(script)
    self.batch("", file)
    for root, head in zip(roots, before):
      self.assertEqual(self.git(root, "rev-parse", "HEAD^"), head)
    self.assertIn("tasks: " + third, (self.changes / entry).read_text())
    self.assertIn("Transferred from " + self.a,
                  (self.tasks / f"archive/{self.b}-second.md").read_text())

  def test_failed_delivery_keeps_one_local_commit(self):
    remote, _ = self.pair(self.tasks)
    hook = remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    self.policy()
    result = self.batch(f"log {self.a} one\nlog {self.b} two", code=3)
    self.assertNotIn(" ok", result.stdout)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD^"),
                     self.git(remote, "rev-parse", "HEAD"))
