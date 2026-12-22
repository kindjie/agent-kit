"""Publishing from Git objects: lost races, scoped checks, fidelity."""

import json
import re
import sys
import threading
import time
from contextlib import closing

from tests.agent_records_support import BIN, HANG
from tests.test_agent_records_contention import ContentionFixture, NAME

sys.path.insert(0, str(BIN))
import agent_records_core as core
import agent_records_publish as publish
from agent_records_objects import Store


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


class CheckTest(ContentionFixture):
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

  def test_differences_find_every_new_fault(self):
    second = "T-0002-second.md"
    faults = {
      "closed under an open entry": lambda: (
        self.replace(second, "status: open", "status: cancelled"),
        self.replace(second, "closed: ", "closed: 2026-01-01 by x -- done"),
        self.move(second)),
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


class CheckedCacheTest(ContentionFixture):
  def cache(self):
    return self.tasks / ".git/records.checked"

  def stale_push(self, note, code=0):
    self.append_peer(self.peer,
                     f"- 2001-01-01 00:00:00 +0000 agent-b -- {note}\n")
    if code:
      return self.failure("log", self.example, "near", code=code)
    self.task("log", self.example, "near")
    self.git(self.peer, "pull", "-q", "--rebase")

  def test_cache_names_the_published_commits(self):
    self.stale_push("far")
    commits = json.loads(self.cache().read_text())["commits"]
    self.assertEqual(commits["tasks"],
                     self.git(self.remote, "rev-parse", "HEAD"))

  def test_unusable_cache_means_a_full_check(self):
    self.stale_push("first")
    good = json.loads(self.cache().read_text())
    # A fault that is in neither the local nor the fetched changes.
    path = self.tasks / "T-0002-hidden.md"
    self.policy(False)
    self.task("new", "--title", "Hidden")
    path.write_text(path.read_text().replace("priority: ", "priority: bad"))
    self.git(self.tasks, "commit", "-qam", "Fault")
    self.git(self.tasks, "push", "-q")
    self.git(self.peer, "pull", "-q", "--rebase")
    self.policy({"tasks": True})
    for data in ("{", json.dumps(dict(good, rules="old")), json.dumps(
        dict(good, commits=dict(good["commits"], tasks="0" * 40)))):
      with self.subTest(data[:20]):
        self.cache().write_text(data)
        self.assertIn("invalid priority", self.stale_push("again", 3))
        self.git(self.tasks, "reset", "-q", "--hard", "@{upstream}")
