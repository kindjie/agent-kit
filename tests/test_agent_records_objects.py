"""Publishing from Git objects: lost races, scoped checks, fidelity."""

import json
import os
import re
import subprocess
import sys
import threading
import time
from contextlib import closing
from unittest import mock

from tests.agent_records_support import BIN, HANG
from tests.test_agent_records_contention import ContentionFixture, NAME
from tests.test_agent_records_replay import JointFixture

sys.path.insert(0, str(BIN))
import agent_records_core as core
import agent_records_publish as publish
from agent_records_objects import Store


class RawFiles:
  """Files that Python cannot decode."""

  def raw_names(self, folder, *names):
    folder.mkdir(exist_ok=True)
    for name in names:
      try:
        with open(os.fsencode(folder) + b"/" + name, "wb") as stream:
          stream.write(b"Not a record: %r\n" % name)
      except OSError:  # As on macOS.
        self.skipTest("this file system accepts only UTF-8 names")

  def spoil(self, path):
    path.write_bytes(path.read_bytes().replace(b"\n\n", b" \xff\n\n", 1))


class ObjectsFixture(ContentionFixture):
  def count(self, note):
    return len(re.findall(f" -- {note}$", self.text(), re.MULTILINE))


class LostRaceTest(ObjectsFixture):
  def test_log_arrives_while_another_machine_keeps_pushing(self):
    stop = threading.Event()
    near, far = [], []

    def remote_writer():
      while not stop.is_set():
        self.git(self.peer, "pull", "-q", "--rebase")
        note = f"far-{len(far)}"
        with (self.peer / NAME).open("a") as stream:
          stream.write(time.strftime("- %Y-%m-%d %H:%M:%S +0000", time.gmtime())
                       + f" agent-b -- {note}\n")
        self.git(self.peer, "commit", "-qam", note)
        try:
          self.git(self.peer, "push", "-q")
          far.append(note)
        except Exception:  # This machine lost the race. Undo and go on.
          self.git(self.peer, "reset", "-q", "--hard", "HEAD^")
        stop.wait(2)

    thread = threading.Thread(target=remote_writer)
    thread.start()
    try:
      while len(far) < 3 or len(near) < 6:
        self.assertLess(len(near), HANG, "the other machine never pushed")
        near.append(f"near-{len(near)}")
        self.task("log", self.example, near[-1])
        self.assertEqual(self.count(near[-1]), 1)
    finally:
      stop.set()
      thread.join(HANG)
    notes = re.findall(r" -- ((?:near|far)-\d+)$", self.text(), re.MULTILINE)
    self.assertEqual([n for n in notes if n.startswith("near")], near)
    self.assertEqual([n for n in notes if n.startswith("far")], far)

  def lose(self, times):
    """Let a peer win the race for the first few pushes."""
    self.env.update(PEER=str(self.peer), NAME=NAME, TIMES=str(times))
    self.intercept("""
if [ "$7" = push ] && [ "$(grep -c '^push$' "$TRACE")" -le "$TIMES" ]; then
  echo "- 2099-01-01 00:00:00 +0000 agent-b -- far" >> "$PEER/$NAME"
  "$REAL_GIT" -C "$PEER" commit -qam race || exit 1
  "$REAL_GIT" -C "$PEER" push -q || exit 1
fi
""")

  def test_publisher_retries_until_it_wins(self):
    self.lose(4)
    self.task("log", self.example, "near")
    self.assertEqual(self.pushes(), 5)
    self.assertEqual(self.count("near"), 1)
    self.assertEqual(self.count("far"), 4)

  def test_retries_end_after_the_limit(self):
    self.lose(1000)
    self.env["AGENT_RECORDS_PUSH_RETRY"] = "0"
    self.assertIn("Another writer won the race",
                  self.failure("log", self.example, "near"))
    self.assertEqual(self.pushes(), 2)

  def test_a_branch_that_moves_during_the_push_is_a_lost_race(self):
    self.intercept("""
if [ "$7" = push ] && [ "$(grep -c '^push$' "$TRACE")" = 1 ]; then
  for spec; do :; done
  reason="cannot lock ref 'refs/heads/team': is at 12ab but expected 34cd"
  printf '!\\t%s\\t[remote rejected] (%s)\\n' "$spec" "$reason"
  exit 1
fi
""")
    self.task("log", self.example, "near")
    self.assertEqual(self.pushes(), 2)
    self.assertEqual(self.count("near"), 1)

  def test_other_remote_rejections_are_not_retried(self):
    self.intercept("""
if [ "$7" = push ]; then
  for spec; do :; done
  printf '!\\t%s\\t[remote rejected] (cannot lock ref: disk full)\\n' "$spec"
  exit 1
fi
""")
    self.failure("log", self.example, "near")
    self.assertEqual(self.pushes(), 1)


class CommitFidelityTest(ContentionFixture):
  def test_replay_keeps_author_message_and_signs(self):
    signer = self.base / "signer"
    signer.write_text("""#!/bin/sh
cat > /dev/null
echo "[GNUPG:] SIG_CREATED x" >&2
printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nx\\n-----END PGP SIGNATURE-----\\n'
""")
    signer.chmod(0o755)
    self.append_peer(self.peer, "- 2001-01-01 00:00:00 +0000 agent-b -- far\n")
    self.policy(False)
    self.git(self.tasks, "config", "user.name", "Zoë  Example")
    self.task("log", self.example, "near")
    form = "--format=%an|%ae|%ad|%B"
    local = self.git(self.tasks, "log", "-1", form)
    old = self.git(self.tasks, "rev-parse", "HEAD")
    self.git(self.tasks, "config", "user.name", "Committer")
    self.git(self.tasks, "config", "i18n.commitEncoding", "ISO-8859-1")
    self.git(self.tasks, "config", "gpg.program", str(signer))
    self.git(self.tasks, "config", "commit.gpgsign", "true")
    self.policy()
    self.task("sync")
    self.assertNotEqual(self.git(self.remote, "rev-parse", "HEAD"), old)
    self.assertEqual(self.git(self.remote, "log", "-1", form), local)
    self.assertIn("Zoë", local)
    self.assertEqual(self.git(self.remote, "log", "-1", "--format=%cn"),
                     "Committer")
    self.assertIn("\ngpgsig ", self.git(self.remote, "cat-file", "commit",
                                        "HEAD"))


class CheckTest(RawFiles, ContentionFixture):
  """A check of the differences must find what a check of everything finds."""

  def setUp(self):
    super().setUp()
    self.policy(False)
    for title in ("Second", "Third", "Fourth"):
      self.task("new", "--title", title)
    self.task("link", "T-0001", "--related", "T-0002")
    self.replace("T-0003-third.md", "depends-on: ", "depends-on: T-0002")
    self.git(self.tasks, "commit", "-qam", "Depend")
    self.entry_path = self.entry("T-0002")
    marker = self.changes / ".agent-records"
    marker.write_text(json.dumps(dict(
      json.loads(marker.read_text()),
      allow=["entries/legacy.md", "entries/notes.txt", "entries/é.md",
             "extra"])))
    for name in ("legacy.md", "é.md"):
      (self.changes / "entries" / name).write_text(
        (self.changes / self.entry_path).read_text().replace(
          "tasks: T-0002", "tasks: T-0004"))
    (self.changes / "entries/notes.txt").write_text("Not a record.\n")
    self.git(self.changes, "add", "-A")
    self.git(self.changes, "commit", "-qm", "Allow")
    self.old = self.commits()

  def commits(self):
    return {kind: self.git(root, "rev-parse", "HEAD") for kind, root in
            (("tasks", self.tasks), ("changelog", self.changes))}

  def errors(self, old=None):
    stores = {"tasks": Store(self.tasks), "changelog": Store(self.changes)}
    with closing(stores["tasks"]), closing(stores["changelog"]):
      try:
        publish.check(stores, self.commits(), old)
      except core.RecordsError as exc:
        return str(exc)
    return ""

  def replace(self, name, old, new, root=None):
    path = (root or self.tasks) / name
    text = path.read_text()
    self.assertIn(old, text)
    path.write_text(text.replace(old, new))

  def move(self, name):
    (self.tasks / "archive").mkdir(exist_ok=True)
    self.git(self.tasks, "mv", name, "archive/" + name)

  def shut(self, name):
    self.replace(name, "status: open", "status: cancelled")
    self.replace(name, "closed: ", "closed: 2026-01-01 by x -- done")
    self.move(name)

  def link(self, path, target):
    path.unlink(missing_ok=True)
    path.symlink_to(target)

  def test_allowed_names_pass_every_check(self):
    self.assertEqual(self.errors(), "")
    self.run_cmd("agent-changelog", "lint")
    path = self.changes / "entries/notes.txt"
    path.write_text("Still not a record.\n")
    self.git(self.changes, "commit", "-qam", "Notes")
    self.assertEqual(self.errors(self.old), "")

  def test_differences_find_every_new_fault(self):
    second = "T-0002-second.md"
    faults = {
      "closed under an open entry": lambda: self.shut(second),
      "closed under entries with unusual names": lambda: self.shut(
        "T-0004-fourth.md"),
      "fault in an entry with an unusual name": lambda: self.replace(
        "entries/legacy.md", "kind: scratch", "kind: bad", self.changes),
      "linked counter": lambda: self.link(self.tasks / ".next-id", "99"),
      "linked marker": lambda: self.link(
        self.tasks / ".agent-records", '{"kind": "tasks"}'),
      "linked task": lambda: self.link(
        self.tasks / "T-0004-fourth.md", second),
      "linked entry": lambda: self.link(
        self.changes / "entries/legacy.md", "é.md"),
      "names that are not UTF-8": lambda: self.raw_names(
        self.changes / "extra", b"\xfe", b"\xff"),
      "task that is not UTF-8": lambda: self.spoil(self.tasks / second),
      "entry that is not UTF-8": lambda: self.spoil(
        self.changes / self.entry_path),
      "deleted": lambda: self.git(self.tasks, "rm", "-q", second),
      "one-sided related": lambda: self.replace(
        second, "related: T-0001", "related: "),
      "dependency cycle": lambda: self.replace(
        second, "depends-on: ", "depends-on: T-0003"),
      "broken log": lambda: self.replace(
        "T-0004-fourth.md", " -- Created", " Created"),
      "duplicate ID": lambda: self.git(
        self.tasks, "mv", second, "T-0001-second.md"),
      "counter": lambda: (self.tasks / ".next-id").write_text("2\n"),
      "missing counter": lambda: self.git(self.tasks, "rm", "-q", ".next-id"),
      "entry without a task": lambda: self.replace(
        self.entry_path, "tasks: T-0002", "tasks: T-0099", self.changes),
      "stray file": lambda: (self.tasks / "stray.txt").write_text("x\n"),
    }
    for name, fault in faults.items():
      with self.subTest(name):
        fault()
        for root in (self.tasks, self.changes):
          self.git(root, "add", "-A")
          if self.git(root, "status", "--porcelain"):
            self.git(root, "commit", "-qm", "Fault")
        self.assertIn("records lint failed", self.errors())
        self.assertIn("records lint failed", self.errors(self.old))
        if "linked" in name:
          self.assertIn("not a regular file", self.errors(self.old))
        for root, kind in ((self.tasks, "tasks"),
                           (self.changes, "changelog")):
          self.git(root, "reset", "-q", "--hard", self.old[kind])
        self.assertEqual(self.errors(), "")

  def test_plain_log_reads_no_other_record(self):
    self.task("log", self.example, "near")
    self.replace("T-0004-fourth.md", "priority: ", "priority: bad")
    self.git(self.tasks, "commit", "-qam", "Fault")
    broken = self.commits()
    self.task("log", self.example, "next")
    self.assertIn("invalid priority", self.errors(self.old))
    self.assertEqual(self.errors(broken), "")


class CompleteCheckTest(RawFiles, ContentionFixture):
  def test_only_a_check_in_this_run_vouches_for_a_commit(self):
    """A fault outside the local and the fetched changes is still found."""
    self.policy(False)
    self.task("new", "--title", "Hidden")
    path = self.tasks / "T-0002-hidden.md"
    path.write_text(path.read_text().replace("priority: ", "priority: bad"))
    self.git(self.tasks, "commit", "-qam", "Fault")
    self.git(self.tasks, "push", "-q")
    self.git(self.peer, "pull", "-q", "--rebase")
    self.policy({"tasks": True})
    # An earlier version kept its result in this file.
    commits = {kind: self.git(root, "rev-parse", "HEAD") for kind, root in
               (("tasks", self.tasks), ("changelog", self.changes))}
    rules = publish.Checked({}).rules if hasattr(publish, "Checked") else ""
    (self.tasks / ".git/records.checked").write_text(
      json.dumps({"rules": rules, "commits": commits}))
    self.append_peer(self.peer, "- 2001-01-01 00:00:00 +0000 agent-b -- far\n")
    self.assertIn("invalid priority",
                  self.failure("log", self.example, "near"))
    self.assertIn("invalid priority", self.failure("sync", code=5))
    self.assertNotIn("near", self.text())

  def test_a_remote_repair_of_an_unreadable_task_arrives(self):
    for command in (("sync",), ("log", self.example, "near")):
      with self.subTest(command[0]):
        self.policy(False)
        self.task("new", "--title", "Hidden")
        path = max(self.tasks.glob("T-*-hidden.md"))
        good = path.read_bytes()
        self.spoil(path)
        self.git(self.tasks, "commit", "-qam", "Fault")
        self.git(self.tasks, "push", "-q")
        self.git(self.peer, "pull", "-q", "--rebase")
        (self.peer / path.name).write_bytes(good)
        self.append_peer(
          self.peer, "- 2001-01-01 00:00:00 +0000 agent-b -- far\n")
        self.policy({"tasks": True})
        self.task(*command)
        self.assertEqual(path.read_bytes(), good)
        self.assertEqual(self.git(self.remote, "rev-parse", "HEAD"),
                         self.git(self.tasks, "rev-parse", "HEAD"))


class FileNameTest(RawFiles, JointFixture):
  """Names that are not UTF-8 are refused, never rewritten."""

  def setUp(self):
    super().setUp()
    self.raw_names(self.base / "probe", b"\xff")

  def add(self, root, folder, *names):
    marker = root / ".agent-records"
    marker.write_text(json.dumps(
      dict(json.loads(marker.read_text()), allow=[folder])))
    self.raw_names(root / folder, *names)
    self.git(root, "add", "-A")
    self.git(root, "commit", "-qm", "Names")
    self.git(root, "push", "-q")

  def names(self, root):
    return subprocess.check_output(
      ["git", "-C", str(root), "ls-tree", "-r", "-z", "HEAD"], env=self.env)

  def test_replay_keeps_both_names_upstream(self):
    self.add(self.peer, "extra", b"\xfe", b"\xff")
    old = self.names(self.remote)
    self.assertIn(b"extra/\xfe\0", old)
    self.assertIn("not UTF-8", self.failure("log", self.example, "near"))
    self.assertIn("not UTF-8", self.failure("sync", code=5))
    self.assertEqual(self.names(self.remote), old)
    self.assertEqual(self.count_near(self.tasks), 1)
    self.assertEqual(self.count_near(self.remote), 0)

  def count_near(self, root):
    return self.text(root).count(" -- near")

  def test_a_colliding_name_cannot_hide_a_malformed_entry(self):
    good = self.entry(self.example, root=self.change_peer)
    self.git(self.change_peer, "mv", good, os.fsdecode(b"entries/\xff.md"))
    self.add(self.change_peer, "entries", b"\xfe.md")
    old = self.git(self.changes, "rev-parse", "HEAD")
    self.assertIn("not UTF-8", self.failure("sync", "--both", code=5))
    self.assertEqual(self.git(self.changes, "rev-parse", "HEAD"), old)
    self.lint()

  def test_lint_writes_and_adoption_refuse_them(self):
    self.add(self.tasks, "extra", b"\xfe", b"\xff")
    self.assertIn("not UTF-8", self.run_cmd("agent-task", "lint", code=1))
    self.assertIn("not UTF-8", self.failure(
      "log", self.example, "near", code=1))
    self.assertIn("non-record tracked files", self.failure(
      "init", "--adopt", "--allow", "extra", str(self.tasks), code=1))


class LinkTest(JointFixture):
  """Main refuses all of these, whatever the user's Git configuration."""

  def publish_entry(self, name=None):
    """Another machine publishes an open entry for the example task."""
    entry = self.entry(self.example, root=self.change_peer)
    if name:
      marker = self.change_peer / ".agent-records"
      marker.write_text(json.dumps(
        dict(json.loads(marker.read_text()), allow=[name])))
      self.git(self.change_peer, "mv", entry, name)
      self.git(self.change_peer, "commit", "-qam", "Rename")
    self.git(self.change_peer, "push", "-q")

  def refused(self):
    self.task("claim", self.example)
    error = self.failure("close", self.example, "cancelled", "--reason", "x")
    self.assertIn("open record names archived task", error)
    self.assertIn("open record names archived task",
                  self.failure("sync", "--both", code=5))
    self.assertIn("status: in-progress", self.text())

  def test_names_that_only_the_marker_allows(self):
    self.publish_entry("entries/legacy.md")
    self.refused()

  def test_git_settings_do_not_hide_a_link(self):
    for root in (self.tasks, self.changes):
      for key, value in (
          ("color.ui", "always"), ("color.grep", "always"),
          ("color.diff", "always"), ("log.showSignature", "true"),
          ("log.showRoot", "false"), ("diff.renames", "copies"),
          ("grep.fullName", "true"), ("core.quotePath", "true"),
          ("i18n.logOutputEncoding", "UTF-16")):
        self.git(root, "config", key, value)
    self.publish_entry()
    self.refused()


class DeadlineTest(ContentionFixture):
  def starts(self, limit, step):
    """Push start times when every push loses, on a fake clock."""
    now, starts = [0], []
    side = mock.Mock(delivery="")

    def send(timeout, retry):
      starts.append(now[0])
      if not retry:
        raise publish.LostRace("lost", 3)
      return False

    def reconcile(sides):
      now[0] += step

    side.send = send
    publisher = publish.Publisher(
      {"tasks": self.tasks}, False, "agent-a", "log", 30, 60, None)
    publisher.reconcile = reconcile
    with (closing(publisher),
          mock.patch.object(publish.time, "monotonic", lambda: now[0]),
          mock.patch.dict(os.environ, AGENT_RECORDS_PUSH_RETRY=str(limit)),
          self.assertRaises(publish.LostRace) as caught):
      publisher.deliver(side, True)
    self.assertEqual(caught.exception.code, 3)
    return starts

  def test_no_later_retry_starts_after_the_limit(self):
    self.assertEqual(self.starts(60, 22), [0, 22, 44])
    self.assertEqual(self.starts(60, 60), [0, 60])

  def test_first_retry_always_runs(self):
    self.assertEqual(self.starts(0, 22), [0, 22])
    self.assertEqual(self.starts(60, 70), [0, 70])


class StoreTest(ContentionFixture):
  def test_a_failed_read_does_not_shift_later_ones(self):
    with closing(Store(self.tasks)) as store:
      tree = store.tree(self.git(self.tasks, "rev-parse", "HEAD"))
      good = dict(tree.read(tree.entries))
      tree.entries = {"missing": ("100644", "0" * 40)} | tree.entries
      with self.assertRaises(core.RecordsError):
        tree.load(tree.entries)
      self.assertEqual({path: tree.get(path) for path in
                        reversed(good)}, good)

  def test_a_long_backlog_keeps_few_trees_in_memory(self):
    self.policy(False)
    for number in range(12):
      self.task("log", self.example, f"near-{number}")
    self.append_peer(self.peer, "- 2001-01-01 00:00:00 +0000 agent-b -- far\n")
    self.git(self.tasks, "fetch", "-q")
    head, tip = (self.git(self.tasks, "rev-parse", name)
                 for name in ("HEAD", "@{upstream}"))
    with (mock.patch.dict(os.environ, self.env),
          closing(Store(self.tasks)) as store):
      new = publish.candidate(store, "tasks", head, tip, 30)
      self.assertLessEqual(len(store.trees), 8)
      self.assertEqual(store.tree(tip).entries,
                       store.tree(tip).entries)
    text = self.text(self.tasks, new)
    self.assertEqual(re.findall(r"-- (far|near-\d+)$", text, re.MULTILINE),
                     ["far", *(f"near-{n}" for n in range(12))])
