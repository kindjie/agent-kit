"""Records doctor checks the local records and their live upstream."""

import json
import subprocess
import sys
from unittest.mock import patch

from tests.agent_records_support import BIN, RecordsFixture


class DoctorTest(RecordsFixture):
  def setUp(self):
    super().setUp()
    self.init()
    self.config = self.base / "agent-kit" / "records.json"
    self.config.parent.mkdir(exist_ok=True)

  def git(self, root, *args):
    return subprocess.check_output(
      ["git", "-C", root, *args], env=self.env, text=True).strip()

  def track(self, root):
    remote = self.base / "records.git"
    self.git(self.base, "init", "-q", "--bare", remote)
    self.git(root, "remote", "add", "mirror", remote)
    self.git(root, "push", "-qu", "mirror", "HEAD:refs/heads/team")
    return remote

  def refused(self, command="agent-task", *options, code=1):
    result = subprocess.run(
      [sys.executable, BIN / command, "doctor", *options], cwd=self.base,
      env=self.env, capture_output=True, text=True, timeout=8)
    self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
    self.assertNotIn("ok", result.stdout.splitlines())
    return result.stderr

  def test_live_upstream_without_moving_records(self):
    remote = self.track(self.tasks)
    peer = self.base / "peer"
    self.git(self.base, "clone", "-q", "-b", "team", remote, peer)
    self.config.write_text(json.dumps({"push": {"tasks": True}}))
    fetch_head = self.tasks / ".git" / "FETCH_HEAD"
    fetch_head.write_bytes(b"unrelated fetch\n")
    clean = self.run_cmd("agent-task", "doctor")
    self.assertIn("mirror/team", clean)
    self.assertIn("ahead 0, behind 0", clean)

    self.git(peer, "commit", "-qm", "Remote", "--allow-empty")
    self.git(peer, "push", "-q")
    self.assertIn("ahead 0, behind 1", self.refused())
    self.git(self.tasks, "commit", "-qm", "Local", "--allow-empty")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    readme = self.tasks / "README.md"
    readme.write_text("staged\n")
    self.git(self.tasks, "add", "README.md")
    readme.write_text("unstaged\n")
    self.assertIn("ahead 1, behind 1", self.refused())
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.assertEqual(self.git(self.tasks, "show", ":README.md"), "staged")
    self.assertEqual(readme.read_text(), "unstaged\n")
    self.assertEqual(fetch_head.read_bytes(), b"unrelated fetch\n")
    self.assertEqual(self.git(remote, "rev-parse", "team"),
                     self.git(peer, "rev-parse", "HEAD"))

  def test_per_directory_policy_and_changelog_ahead(self):
    self.config.write_text(json.dumps({"push": {"changelog": True}}))
    self.assertEqual(self.run_cmd("agent-task", "doctor"), "ok\n")
    remote = self.track(self.changes)
    before = self.git(remote, "rev-parse", "team")
    self.git(self.changes, "commit", "-qm", "Local", "--allow-empty")
    self.assertIn("ahead 1, behind 0", self.refused("agent-changelog"))
    report = self.run_cmd("agent-changelog", "doctor", "--allow-drift")
    self.assertIn("ahead 1, behind 0", report)
    self.assertEqual(self.git(remote, "rev-parse", "team"), before)

  def test_unknown_upstream_never_uses_stale_tracking_ref(self):
    self.config.write_text(json.dumps({"push": True}))
    self.assertIn("unknown", self.refused(code=2))
    remote = self.track(self.tasks)
    self.git(remote, "update-ref", "-d", "refs/heads/team")
    self.assertIn("unknown", self.refused())

  def test_allow_drift_still_requires_lint_and_known_upstream(self):
    self.config.write_text(json.dumps({"push": True}))
    remote = self.track(self.tasks)
    self.git(self.tasks, "commit", "-qm", "Local", "--allow-empty")
    report = self.run_cmd("agent-task", "doctor", "--allow-drift")
    self.assertIn("ahead 1, behind 0", report)
    counter = self.tasks / ".next-id"
    counter.write_text("invalid\n")
    self.assertIn("invalid .next-id",
                  self.refused("agent-task", "--allow-drift"))
    counter.write_text("1\n")
    self.git(remote, "update-ref", "-d", "refs/heads/team")
    self.assertIn("unknown", self.refused("agent-task", "--allow-drift"))

  def test_task_lint_includes_archive_even_without_push(self):
    self.run_cmd("agent-task", "--agent", "agent-a", "new",
                 "--title", "Example")
    path = next(self.tasks.glob("T-0001-*.md"))
    duplicate = self.tasks / "archive" / "T-0001-duplicate.md"
    duplicate.write_bytes(path.read_bytes())
    error = self.refused()
    self.assertIn("duplicate task ID", error)
    self.assertIn("docs/records.md", error)
    self.assertEqual(duplicate.read_bytes(), path.read_bytes())

  def test_changelog_lint_even_without_push(self):
    path = self.changes / "entries" / "2026-01-01-broken.md"
    path.write_text("status: open\n")
    self.assertIn(path.name, self.refused("agent-changelog"))

  def test_changelog_lint_scans_tasks_once_and_rejects_bad_links(self):
    sys.path.insert(0, str(BIN))
    self.addCleanup(sys.path.remove, str(BIN))
    import agent_records_tasks as tasks
    from agent_records_changelog import lint_records

    archive = self.tasks / "archive"
    (self.tasks / "T-0001-live.md").write_text("id: T-0001\nstatus: open\n")
    (archive / "T-0002-old.md").write_text("id: T-0002\nstatus: done\n")
    (self.tasks / "T-0003-wrong.md").write_text("id: T-0004\nstatus: open\n")
    header = ("date: 2026-01-01\nmachine: example\nagent: example\n"
              "kind: scratch\nstatus: open\nlocation: scratch\nwhy: test\n"
              "cleanup-when: later\ncleanup-how: remove\ntasks: ")
    first = self.changes / "entries" / "2026-01-01-first.md"
    second = self.changes / "entries" / "2026-01-01-second.md"
    first.write_text(header + "T-0001\n")
    second.write_text(header + "T-0001,T-0002,T-0003,T-9999,T-1\n")
    with patch.object(tasks, "task_files", wraps=tasks.task_files) as scan:
      errors = lint_records(self.changes, self.tasks)
    self.assertEqual(errors, [
      str(second) + ": open record names archived task",
      str(second) + ": missing task T-0003",
      str(second) + ": missing task T-9999",
      str(second) + ": missing task T-1",
    ])
    scan.assert_called_once_with(self.tasks, True)

    (archive / "T-0001-old.md").write_text("id: T-0001\nstatus: done\n")
    self.assertIn(str(first) + ": missing task T-0001",
                  lint_records(self.changes, self.tasks))
