"""Publication against real, competing records clones and bare remotes."""

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta

from tests.agent_records_support import BIN, HANG, RecordsFixture


class PublishFixture(RecordsFixture):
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
    return remote, self.clone(remote, peer)

  def clone(self, remote, dest):
    self.git(self.base, "clone", "-q", remote, dest)
    (dest / ".records.lock").touch()
    return dest

  def append_peer(self, peer, *lines):
    with (peer / "T-0001-example.md").open("a") as stream:
      stream.writelines(lines)
    self.git(peer, "commit", "-qam", "Peer notes")
    self.git(peer, "push", "-q")

  def task(self, *args, root=None, actor="agent-a", code=0):
    return self.run_cmd("agent-task", "--agent", actor, *args, code=code,
                        env=dict(self.env, AGENT_TASKS_DIR=str(
                          root or self.tasks))).strip()

  def entry(self, task, slug="scratch", root=None):
    return self.run_cmd(
      "agent-changelog", "--agent", "agent-a", "new", "--scope", "demo",
      "--slug", slug, "--kind", "scratch", "--location", "scratch",
      "--why", "needed", "--cleanup-when", "later", "--cleanup-how",
      "remove", "--task", task, env=dict(
        self.env, AGENT_CHANGELOG_DIR=str(root or self.changes))).strip()

  def failure(self, *args, code=3, command="agent-task"):
    result = subprocess.run(
      [sys.executable, str(BIN / command), "--agent", "agent-a", *args],
      cwd=self.base, env=self.env, text=True, capture_output=True, timeout=HANG)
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



class AllocationTest(PublishFixture):
  def test_offline_and_push_disabled_keep_local_commit_and_warn(self):
    remote, _ = self.pair(self.tasks)
    before = self.git(remote, "rev-parse", "HEAD")
    notice = self.failure("new", "--title", "Local", code=0)
    self.assertIn("Push disabled", notice)
    self.assertIn("T-0001", notice)
    self.git(self.tasks, "remote", "set-url", "mirror", self.base / "absent")
    self.policy()
    error = self.failure("new", "--title", "Offline")
    self.assertIn("Allocating locally", error)
    self.assertIn("T-0002", error)
    self.assertIn("sync", error)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), before)
    self.git(self.tasks, "remote", "set-url", "mirror", remote)
    self.task("sync")
    self.assertEqual(self.git(remote, "show", "HEAD:.next-id"), "3")

  def test_batch_reports_replayed_targets(self):
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Local")
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    script = self.base / "operations"
    script.write_text("log T-0001 message\n")
    self.policy()
    self.assertIn("Batch delivered to T-0002",
                  self.failure("batch", script, code=0))

  def test_two_lost_races_keep_one_create_with_its_final_number(self):
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "First", root=peer)
    self.task("new", "--title", "Second", root=peer)
    self.policy()
    self.env.update(PEER=str(peer))
    self.intercept("""
if [ "$7" = push ]; then
  case "$(grep -c '^push$' "$TRACE")" in
    1)
      "$REAL_GIT" -C "$PEER" push -q origin HEAD^:refs/heads/team || exit 1
      for spec; do :; done
      reason="incorrect old value provided"
      printf '!\\t%s\\t[remote rejected] (%s)\\n' "$spec" "$reason"
      exit 1 ;;
    2) "$REAL_GIT" -C "$PEER" push -q || exit 1 ;;
  esac
fi
""")
    self.assertEqual(self.task("new", "--title", "Local"), "T-0003")
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 3)
    self.assertEqual(self.git(remote, "show", "HEAD:.next-id"), "4")
    self.assertEqual(self.git(remote, "log", "--format=%s").count("Create "), 3)

  def test_second_peer_collision_after_redundant_counter_edit(self):
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "First")
    self.task("new", "--title", "Second")
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    self.task("new", "--title", "Another", root=peer)
    self.env.update(PEER=str(peer))
    self.policy()
    self.intercept("""
if [ "$7" = push ] && mkdir "$TRACE.once" 2>/dev/null; then
  "$REAL_GIT" -C "$PEER" push -q || exit 1
fi
""")
    notice = self.failure("sync", code=0)
    self.assertIn("T-0001 -> T-0003", notice)
    self.assertIn("T-0002 -> T-0004", notice)
    self.assertEqual(self.git(remote, "show", "HEAD:.next-id"), "5")
    self.task("lint")

  def test_dirty_changelog_cannot_retarget_a_local_link(self):
    self.task("new", "--title", "Existing")
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Local")
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    path = self.changes / self.entry("T-0001")
    path.write_text(path.read_text().replace("tasks: T-0001", "tasks: T-0002"))
    self.policy({"tasks": True})
    self.assertIn("changelog", self.failure("sync", code=5))
    self.assertTrue((self.tasks / "T-0002-local.md").exists())

  def test_sync_keeps_batch_and_archive_and_skips_pending_numbers(self):
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Local")
    self.task("new", "--title", "Later")
    script = self.base / "operations"
    script.write_text("claim T-0001\nlog T-0002 other\n"
                      "close T-0001 cancelled --reason finished\n")
    self.task("batch", script)
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.assertIn("T-0001 -> T-0003", self.failure("sync", code=0))
    self.assertIn("id: T-0003", self.git(remote, "show",
                                         "HEAD:archive/T-0003-local.md"))
    self.assertIn("other", self.git(remote, "show", "HEAD:T-0002-later.md"))
    self.assertEqual(self.git(remote, "show", "HEAD:.next-id"), "4")
    self.task("lint")

  def test_sync_refuses_changelog_link_or_unrecognized_create(self):
    remote, peer = self.pair(self.tasks)
    old = self.task("new", "--title", "Local")
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    tip = self.git(remote, "rev-parse", "HEAD")
    self.entry(old)
    self.policy({"tasks": True})
    self.assertIn("in tasks", self.failure("sync", code=5))
    self.git(self.tasks, "commit", "--amend", "-qm", "Hand allocation")
    self.assertIn("unrecognized allocation", self.failure("sync", code=5))
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), tip)

  def test_peer_wins_after_fetch_and_new_returns_only_published_number(self):
    remote, peer = self.pair(self.tasks)
    self.task("new", "--title", "Example", root=peer, actor="agent-b")
    self.git(self.tasks, "config", "grep.patternType", "fixed")
    self.policy()
    self.env.update(PEER=str(peer))
    self.intercept("""
if [ "$7" = push ] && mkdir "$TRACE.once" 2>/dev/null; then
  "$REAL_GIT" -C "$PEER" push -q || exit 1
fi
""")
    self.assertEqual(self.task("new", "--title", "Example"), "T-0002")
    calls = self.trace.read_text().splitlines()
    self.assertLess(calls.index("ls-remote"), calls.index("commit"))
    self.assertEqual(calls.count("push"), 2)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))
    self.assertEqual(self.git(remote, "log", "-2", "--format=%s").splitlines(),
                     ["Create T-0002 by agent-a", "Create T-0001 by agent-b"])
    self.assertEqual(self.git(remote, "show", "HEAD:.next-id"), "3")
    self.task("lint")

  def test_fetch_accounts_for_archived_task_before_commit(self):
    remote, peer = self.pair(self.tasks)
    task = self.task("new", "--title", "Peer", root=peer)
    self.task("claim", task, root=peer)
    self.task("close", task, "cancelled", "--reason", "done", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.intercept()
    self.assertEqual(self.task("new", "--title", "Local"), "T-0002")
    calls = self.trace.read_text().splitlines()
    self.assertLess(calls.index("fetch"), calls.index("commit"))
    self.assertTrue((self.tasks / "archive/T-0001-peer.md").exists())
    self.assertIn("id: T-0002", self.git(remote, "show",
                                         "HEAD:T-0002-local.md"))

  def test_sync_replays_private_create_and_followups_once(self):
    existing = self.task("new", "--title", "Existing")
    remote, peer = self.pair(self.tasks)
    old = self.task("new", "--title", "Local")
    self.task("log", old, "working on T-0002 and T-00020. "
              "See files/T-0002/log and work/T-0002-fix")
    self.task("log", old, "quoted T-0002", actor="agent-c")
    self.task("log", existing, "see T-0002", actor="agent-c")
    before = self.git(self.tasks, "log", "-4", "--format=%b")
    self.task("new", "--title", "Peer", root=peer, actor="agent-b")
    self.git(peer, "push", "-q")
    self.policy()
    notice = self.failure("sync", code=0)
    self.assertIn("T-0002 -> T-0003", notice)
    self.assertEqual(self.git(remote, "log", "-4", "--format=%b"), before)
    local = self.git(remote, "show", "HEAD:T-0003-local.md")
    self.assertIn("id: T-0003", local)
    self.assertIn("working on T-0003 and T-00020", local)
    self.assertIn("files/T-0002/log and work/T-0002-fix", local)
    self.assertIn("agent-c -- quoted T-0002", local)
    self.assertIn("see T-0002", self.git(remote, "show",
                                        "HEAD:T-0001-existing.md"))
    self.assertEqual(self.git(remote, "show", "HEAD:T-0002-peer.md"),
                     (peer / "T-0002-peer.md").read_text().strip())
    self.assertIn("Log T-0003 by agent-c",
                  self.git(remote, "log", "-4", "--format=%s"))
    self.task("sync")
    self.task("lint")
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))

  def test_refuse_ambiguous_links_without_moving_either_tip(self):
    remote, peer = self.pair(self.tasks)
    old = self.task("new", "--title", "Local")
    self.task("new", "--title", "Dependent", "--depends-on", old)
    self.task("new", "--title", "Peer", root=peer)
    self.git(peer, "push", "-q")
    tips = [self.git(path, "rev-parse", "HEAD")
            for path in (remote, self.tasks)]
    self.policy()
    error = self.failure("sync", code=5)
    self.assertIn("depends-on", error)
    self.assertIn("Resolve conflicting allocations", error)
    self.assertEqual(tips, [self.git(path, "rev-parse", "HEAD")
                            for path in (remote, self.tasks)])


class PublishTest(PublishFixture):
  def test_published_asymmetry_survives_closure_and_linked_push_check(self):
    first = self.task("new", "--title", "First")
    second = self.task("new", "--title", "Second", "--claim")
    remote, peer = self.pair(self.tasks)
    self.pair(self.changes)
    path = peer / "T-0001-first.md"
    path.write_text(path.read_text().replace("related: ", "related: " + second))
    self.git(peer, "commit", "-qam", "One-sided link")
    self.git(peer, "push", "-q")
    self.task("log", first, "queued")
    self.task("close", second, "cancelled", "--reason", "finished")
    self.policy()
    self.assertIn("asymmetric related", self.failure("sync", code=0))
    self.assertIn("queued", self.git(remote, "show", "HEAD:T-0001-first.md"))
    self.task("link", first, "--related", second)
    self.task("lint")

  def test_sync_warns_only_for_already_published_asymmetric_link(self):
    first = self.task("new", "--title", "First")
    second = self.task("new", "--title", "Second")
    third = self.task("new", "--title", "Third")
    remote, peer = self.pair(self.tasks)
    path = peer / "T-0001-first.md"
    path.write_text(path.read_text().replace("related: ", "related: " + second))
    self.git(peer, "commit", "-qam", "One-sided link")
    self.git(peer, "push", "-q")
    self.task("log", third, "queued")
    self.policy()
    warning = self.failure("sync", code=0)
    self.assertIn("asymmetric related", warning)
    self.assertIn("link T-0001 --related T-0002", warning)
    self.assertIn("queued", self.git(remote, "show", "HEAD:T-0003-third.md"))
    self.assertEqual((self.tasks / path.name).read_bytes(), path.read_bytes())
    self.task("lint", code=1)
    self.task("link", first, "--related", second)
    self.task("lint")
    saved = self.git(remote, "rev-parse", "HEAD")
    local = self.tasks / "T-0002-second.md"
    local.write_text(local.read_text().replace("related: " + first, "related: "))
    self.git(self.tasks, "commit", "-qam", "Break reverse link locally")
    self.assertIn("asymmetric related", self.failure("sync", code=5))
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), saved)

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

  def test_local_appends_keep_remote_header_and_distinct_journals(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    name = "T-0001-example.md"
    self.task("link", task, "--ref", "guide", actor="agent-b", root=peer)
    self.task("log", task, "peer note", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.task("log", task, "first", "--to", "agent-c")
    journal = self.git(self.tasks, "log", "-1", "--format=%b")
    self.policy()
    self.task("log", task, "second")
    doc = (self.tasks / name).read_text()
    self.assertTrue(doc.startswith((peer / name).read_text()))
    self.assertIn("links: ref:guide", doc)
    self.assertIn("agent-a -> agent-c -- first\n", doc)
    self.assertTrue(doc.endswith("agent-a -- second\n"))
    self.assertEqual(self.git(remote, "log", "-1", "--format=%b", "HEAD^"),
                     journal)
    self.assertEqual(self.git(remote, "show", "HEAD:" + name), doc.strip())

  def test_equal_times_preserve_upstream_order_and_identical_messages(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    name = "T-0001-example.md"
    same = "- 2099-01-01 01:00:00 +0100 agent-a -- identical\n"
    peer_line = "- 2099-01-01 00:00:00 +0000 agent-b -- peer\n"
    original = (peer / name).read_text()
    for root in (peer, self.tasks):
      self.task("log", task, "identical", root=root)
      (root / name).write_text(original + same)
      self.git(root, "commit", "-qa", "--amend", "--no-edit")
    with (peer / name).open("a") as stream:
      stream.write(peer_line)
    self.git(peer, "commit", "-qam", "Peer note")
    self.git(peer, "push", "-q")
    self.policy()
    self.task("sync")
    self.assertEqual(self.git(remote, "show", "HEAD:" + name),
                     (original + same + peer_line + same).strip())

  def test_skewed_upstream_remains_replayable_from_third_clone(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    first = "- 2099-01-01 02:00:00 +0000 agent-b -- first\n"
    second = "- 2099-01-01 01:00:00 +0000 agent-b -- second\n"
    self.append_peer(peer, first, second)
    third = self.clone(remote, self.base / "third")
    self.task("log", task, "third", actor="agent-c", root=third)
    self.task("log", task, "local")
    self.policy()
    self.task("sync")
    self.task("sync", root=third)
    text = self.git(remote, "show", "HEAD:T-0001-example.md")
    self.assertIn(first + second, text)
    for note in ("local", "first", "second", "third"):
      self.assertEqual(text.count(" -- " + note), 1)

  def test_replay_preserves_old_line_requeued_after_newer_one(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    third = self.clone(remote, self.base / "third")
    self.task("log", task, "pending", actor="agent-c", root=third)
    self.task("log", task, "older")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    newer = "- 2099-01-01 01:00:00 +0000 agent-b -- newer\n"
    self.append_peer(peer, newer)
    tip = self.git(remote, "rev-parse", "HEAD")
    self.policy()
    self.task("requeue", head, "--onto", tip)
    self.task("sync", root=third)
    text = self.git(remote, "show", "HEAD:T-0001-example.md")
    self.assertLess(text.index(" -- pending"), text.index(" -- newer"))
    self.assertLess(text.index(" -- newer"), text.index(" -- older"))

  def claim_near_expiry(self, task):
    self.task("claim", task, "--hours", "2")
    # Age the claim so the owner's heartbeat must advance it without sleep.
    path = self.tasks / (task + "-example.md")
    text = path.read_text()
    old = next(line for line in text.splitlines()
               if line.startswith("expires: "))
    expiry = datetime.now().astimezone() + timedelta(hours=1)
    value = expiry.strftime("expires: %Y-%m-%d %H:%M:%S %z")
    path.write_text(text.replace(old, value))
    self.git(self.tasks, "commit", "-qam", "Age claim")
    return expiry.replace(microsecond=0)

  def test_owner_log_extends_claim_over_peer_log(self):
    task = self.task("new", "--title", "Example")
    expiry = self.claim_near_expiry(task)
    remote, peer = self.pair(self.tasks)
    name = "T-0001-example.md"
    self.task("log", task, "question", "--to", "agent-a",
              actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    self.task("log", task, "answer")
    text = self.git(remote, "show", "HEAD:" + name)
    renewed = next(line for line in text.splitlines()
                   if line.startswith("expires: "))
    actual = datetime.strptime(renewed, "expires: %Y-%m-%d %H:%M:%S %z")
    self.assertGreater(actual, expiry)
    self.assertIn("owner: agent-a", text)
    self.assertIn("agent-b -> agent-a -- question", text)
    self.assertIn("agent-a -- answer", text)

  def test_local_header_then_log_survive_peer_append(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "peer", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    path = self.tasks / "T-0001-example.md"
    path.write_text(path.read_text().replace("title: Example", "title: New"))
    self.git(self.tasks, "commit", "-qam", "Update title")
    self.policy()
    self.task("log", task, "follow-up")
    text = self.git(remote, "show", "HEAD:" + path.name)
    self.assertIn("title: New\n", text)
    self.assertIn(" -- peer\n", text)
    self.assertEqual(text.count(" -- follow-up"), 1)

  def test_peer_body_change_is_not_a_header_change(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    path = peer / "T-0001-example.md"
    text = path.read_text().replace("## Plan\n", "## Plan\nDetails\n")
    path.write_text(text)
    self.git(peer, "commit", "-qam", "Change plan")
    self.git(peer, "push", "-q")
    self.policy()
    error = self.failure("log", task, "pending")
    self.assertIn("conflicting task edits", error)
    self.assertIn("blocked", error)
    self.assertNotIn("pending", self.git(remote, "show", "HEAD:" + path.name))

  def test_concurrent_expiries_keep_later_instant_from_either_side(self):
    tasks = [self.task("new", "--title", "Example") for _ in range(2)]
    for task in tasks:
      self.task("claim", task)
    remote, peer = self.pair(self.tasks)
    earlier = "expires: 2099-01-01 04:00:00 +0300"
    later = "expires: 2099-01-01 02:00:00 +0000"
    for root, values in ((self.tasks, (later, earlier)),
                         (peer, (earlier, later))):
      for task, expiry in zip(tasks, values):
        self.task("log", task, "renew", root=root)
        path = root / (task + "-example.md")
        text = path.read_text()
        old = next(line for line in text.splitlines()
                   if line.startswith("expires: "))
        path.write_text(text.replace(old, expiry))
        self.git(root, "commit", "-qa", "--amend", "--no-edit")
    self.git(peer, "push", "-q")
    self.policy()
    self.task("sync")
    for task in tasks:
      name = task + "-example.md"
      self.assertIn(later, self.git(remote, "show", "HEAD:" + name))

  def test_owner_heartbeat_conflicts_with_other_header_edits(self):
    task = self.task("new", "--title", "Example")
    self.claim_near_expiry(task)
    remote, peer = self.pair(self.tasks)
    self.task("link", task, "--ref", "peer", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    error = self.failure("log", task, "owner note")
    self.assertIn("blocked", error)
    self.assertNotIn("requeue", error)
    self.assertNotIn("owner note", self.git(remote, "show",
                                             "HEAD:T-0001-example.md"))

  def test_removed_line_blocks_backlog_without_requeue_hint(self):
    task = self.task("new", "--title", "Example")
    self.task("log", task, "original")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "waiting", actor="agent-c")
    path = peer / "T-0001-example.md"
    path.write_text("".join(path.read_text().splitlines(True)[:-1]))
    self.git(peer, "commit", "-qam", "Remove earlier note")
    self.git(peer, "push", "-q")
    self.policy()
    error = self.failure("log", task, "latest")
    self.assertIn("blocked", error)
    self.assertNotIn("requeue", error)
    self.assertNotIn("latest", self.git(remote, "show", "HEAD:" + path.name))

  def test_header_conflict_blocks_delivery_and_refuses_requeue(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("link", task, "--ref", "peer", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.policy()
    error = self.failure("link", task, "--ref", "local")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    tip = self.git(remote, "rev-parse", "HEAD")
    for fragment in ("conflicting task edits", "other writers", "blocked",
                     "this checkout", "Pause writes", "sync", head, tip):
      self.assertIn(fragment, error)
    self.assertNotIn("requeue", error)
    self.assertIn("conflicting task edits", self.failure("sync", code=5))
    self.failure("requeue", head, "--onto", tip, code=5)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), tip)

  def test_requeue_only_own_log_onto_reviewed_correction(self):
    task = self.task("new", "--title", "Example")
    self.task("log", task, "old text")
    remote, peer = self.pair(self.tasks)
    name = "T-0001-example.md"
    path = peer / name
    path.write_text(path.read_text().replace("old text", "corrected"))
    self.git(peer, "commit", "-qam", "Correct earlier entry")
    self.git(peer, "push", "-q")
    self.policy()
    error = self.failure("log", task, "send once", "--to", "agent-b")
    self.assertIn("conflicting task edits", error)
    self.assertIn("Pause writes", error)
    self.assertIn("agent-task --agent ID requeue COMMIT --onto UPSTREAM", error)
    self.assertIn("conflicting task edits", self.failure("sync", code=5))
    head = self.git(self.tasks, "rev-parse", "HEAD")
    tip = self.git(remote, "rev-parse", "HEAD")
    line = (self.tasks / name).read_text().splitlines(True)[-1]
    message = self.git(self.tasks, "log", "-1", "--format=%B")
    args = ("requeue", head, "--onto", tip)
    self.task(*args, actor="agent-b", code=5)
    self.task("requeue", tip, "--onto", tip, code=5)
    self.task("requeue", head, "--onto", head, code=5)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), tip)
    self.task(*args)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD^"), tip)
    self.assertEqual(self.git(remote, "log", "-1", "--format=%B"), message)
    self.assertEqual((self.tasks / name).read_text(), path.read_text() + line)
    delivered = self.git(remote, "rev-parse", "HEAD")
    self.task("requeue", delivered, "--onto", delivered, code=5)
    self.task("sync")
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), delivered)

  def test_requeue_requires_locks_and_no_pending_journal(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "peer", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.task("log", task, "local")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    tip = self.git(remote, "rev-parse", "HEAD")
    args = ("requeue", head, "--onto", tip)
    self.policy()
    journal = self.changes / ".records-journal.json"
    journal.write_text('{"id": "pending"}')
    self.assertIn("pending journal", self.failure(*args, code=5))
    self.assertEqual(journal.read_text(), '{"id": "pending"}')
    journal.unlink()
    self.task("--unlocked", *args, code=2)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), tip)

  def test_requeue_does_not_retry_onto_unreviewed_tip(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "peer", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    self.task("log", task, "local")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    tip = self.git(remote, "rev-parse", "HEAD")
    self.policy()
    self.env["PEER"] = str(peer)
    self.intercept("""
if [ "$7" = push ]; then
  "$REAL_GIT" -C "$PEER" commit -q --allow-empty -m race || exit 1
  "$REAL_GIT" -C "$PEER" push -q || exit 1
fi
""")
    error = self.failure("requeue", head, "--onto", tip)
    self.assertIn("another writer won", error.lower())
    self.assertNotIn("blocked", error)
    self.assertNotIn("requeue", error)
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 1)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD^"), tip)
    self.env["PATH"] = os.environ["PATH"]
    self.task("sync")
    self.assertEqual(self.git(remote, "show", "HEAD:T-0001-example.md")
                     .count(" -- local"), 1)

  def test_requeue_refuses_backlog_and_local_edits(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    self.task("log", task, "peer", actor="agent-b", root=peer)
    self.git(peer, "push", "-q")
    tip = self.git(remote, "rev-parse", "HEAD")
    self.task("log", task, "added")
    path = self.tasks / "T-0001-example.md"
    path.write_text(path.read_text().replace("Created task", "edited"))
    self.git(self.tasks, "commit", "-qa", "--amend", "--no-edit")
    self.policy()
    head = self.git(self.tasks, "rev-parse", "HEAD")
    self.assertIn("conflicting task edits", self.failure("sync", code=5))
    self.task("requeue", head, "--onto", tip, code=5)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.policy(False)
    self.task("log", task, "later")
    head = self.git(self.tasks, "rev-parse", "HEAD")
    self.policy()
    self.task("requeue", head, "--onto", tip, code=5)
    self.assertEqual(self.git(self.tasks, "rev-parse", "HEAD"), head)
    self.assertEqual(self.git(remote, "rev-parse", "HEAD"), tip)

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
    self.assertNotIn("blocked", error)
    self.assertNotIn("requeue", error)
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
    self.env.update(PEER=str(peer), AGENT_RECORDS_PUSH_RETRY="0")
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

  def test_second_rejection_with_sorted_insert_syncs_once(self):
    task = self.task("new", "--title", "Example")
    remote, peer = self.pair(self.tasks)
    name = "T-0001-example.md"
    self.append_peer(peer, "- 2099-01-01 00:00:00 +0000 agent-b -- first\n")
    self.env.update(PEER=str(peer), TASK_FILE=str(peer / name),
                    AGENT_RECORDS_PUSH_RETRY="0")
    self.policy()
    self.intercept("""
if [ "$7" = push ] && [ "$(grep -c '^push$' "$TRACE")" = 2 ]; then
  echo '- 2099-01-02 00:00:00 +0000 agent-b -- second' >> "$TASK_FILE"
  "$REAL_GIT" -C "$PEER" commit -qam "Second race" || exit 1
  "$REAL_GIT" -C "$PEER" push -q || exit 1
fi
""")
    error = self.failure("log", task, "local")
    self.assertEqual(self.trace.read_text().splitlines().count("push"), 2)
    self.assertIn("another writer won", error.lower())
    self.assertIn("run sync", error.lower())
    for wrong in ("blocked", "Pause writes", "requeue"):
      self.assertNotIn(wrong, error)
    lines = (self.tasks / name).read_text().splitlines()
    self.assertTrue(lines[-2].endswith(" -- local"))
    self.assertTrue(lines[-1].endswith(" -- first"))
    journal = self.git(self.tasks, "log", "-1", "--format=%b")
    self.env["PATH"] = os.environ["PATH"]
    self.task("sync")
    self.assertEqual(self.git(remote, "log", "-1", "--format=%b"), journal)
    self.assertEqual(self.git(remote, "show", "HEAD:" + name).splitlines(),
                     lines + [(peer / name).read_text().splitlines()[-1]])
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))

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
    self.assertNotIn("blocked", error)
    self.assertNotIn("requeue", error)
    for root in (self.tasks, self.changes):
      self.assertIn(self.git(root, "rev-parse", "HEAD"), error)
      self.assertIn(self.git(root, "log", "-1", "--format=%b")
                    .split(": ")[1], error)
    self.assertIn("tasks: T-0002", self.git(changes, "show", "HEAD:" + entry))
    self.assertIn("status: in-progress", self.git(tasks, "show",
                                                 "HEAD:T-0001-source.md"))
    hook.unlink()
    self.task("sync")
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


class ScopedWriteTest(PublishFixture):
  def damage(self, root, name, old, new):
    path = root / name
    text = path.read_text()
    self.assertIn(old, text)
    path.write_text(text.replace(old, new, 1))
    self.git(root, "commit", "-qam", "Fixture damage")

  def test_log_skips_unrelated_task_but_sync_and_lint_check_all(self):
    task = self.task("new", "--title", "Example")
    self.task("new", "--title", "Other")
    self.damage(self.tasks, "T-0002-other.md", "priority: unset",
                "priority: broken")
    remote, _ = self.pair(self.tasks)
    self.policy()
    self.task("log", task, "small write")
    self.assertIn("small write", self.git(
      remote, "show", "HEAD:T-0001-example.md"))
    self.assertIn("invalid priority", self.task("lint", code=1))
    self.assertIn("invalid priority", self.failure("sync", code=5))

  def test_changelog_publish_checks_only_changed_records_and_links(self):
    task = self.task("new", "--title", "Example")
    old = self.entry(task)
    self.damage(self.changes, old, "kind: scratch", "kind: invalid")
    remote, _ = self.pair(self.changes)
    self.policy({"changelog": True})
    new = self.entry(task, "another")
    self.assertIn(task, self.git(remote, "show", "HEAD:" + new))
    self.assertIn("invalid kind", self.run_cmd("agent-changelog", "lint",
                                               code=1))

  def test_pending_invalid_commit_cannot_ride_next_push(self):
    task = self.task("new", "--title", "Example")
    self.task("new", "--title", "Other")
    remote, _ = self.pair(self.tasks)
    before = self.git(remote, "rev-parse", "HEAD")
    self.damage(self.tasks, "T-0002-other.md", "priority: unset",
                "priority: broken")
    self.policy()
    self.assertIn("invalid priority", self.failure("log", task, "pending"))
    self.assertEqual(before, self.git(remote, "rev-parse", "HEAD"))
    self.assertIn("pending", self.git(self.tasks, "show",
                                      "HEAD:T-0001-example.md"))

  def test_scoped_log_follows_transitive_dependencies_before_commit(self):
    first = self.task("new", "--title", "First")
    second = self.task("new", "--title", "Second", "--depends-on", first)
    third = self.task("new", "--title", "Third", "--depends-on", second)
    self.damage(self.tasks, "T-0001-first.md", "depends-on: ",
                "depends-on: " + third)
    before = self.git(self.tasks, "rev-parse", "HEAD")
    self.assertIn("dependency cycle",
                  self.failure("log", third, "bad", code=1))
    self.assertEqual(before, self.git(self.tasks, "rev-parse", "HEAD"))
