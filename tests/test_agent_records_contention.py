"""Reads and writes stay independent of another writer's network push."""

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from unittest import mock

from tests.agent_records_support import BIN, HANG
from tests.test_agent_records_publish import PublishFixture

sys.path.insert(0, str(BIN))
import agent_records_core as core

NAME = "T-0001-example.md"
# Hold the first push open until the test releases it. Later ones pass.
HOLD_PUSH = """
if [ "$7" = push ] && mkdir "$HELD" 2>/dev/null; then
  while [ ! -e "$RELEASE" ]; do sleep .02; done
fi
"""


class ContentionFixture(PublishFixture):
  def setUp(self):
    super().setUp()
    self.example = self.task("new", "--title", "Example")
    self.remote, self.peer = self.pair(self.tasks)
    self.policy({"tasks": True})
    self.children = []
    self.addCleanup(self.reap)

  def reap(self):
    self.release()
    for child in self.children:
      if child.poll() is None:
        child.kill()
      child.communicate()

  def release(self):
    (self.base / "release").touch()

  def hold(self, body=HOLD_PUSH):
    self.env.update(HELD=str(self.base / "held"),
                    RELEASE=str(self.base / "release"), NAME=NAME)
    self.intercept(body)

  def until(self, condition, message):
    deadline = time.monotonic() + HANG
    while not condition():
      self.assertLess(time.monotonic(), deadline, message)
      time.sleep(.02)

  def start(self, *args, command="agent-task"):
    child = subprocess.Popen(
      [sys.executable, str(BIN / command), *args], cwd=self.base,
      env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    self.children.append(child)
    return child

  def log(self, text, actor="agent-a"):
    return self.start("--agent", actor, "log", self.example, text)

  def held_log(self, text="first"):
    """A writer whose commit is local and whose push is in flight."""
    child = self.log(text)
    self.until((self.base / "held").exists, "push did not start")
    return child

  def finish(self, child, code=0):
    out, err = child.communicate(timeout=HANG)
    self.assertEqual(child.returncode, code, (out, err))
    return err

  def text(self, root=None, rev="HEAD"):
    return self.git(root or self.remote, "show", rev + ":" + NAME)

  def pushes(self):
    return self.trace.read_text().splitlines().count("push")


class PushContentionTest(ContentionFixture):
  def test_reads_and_local_commits_proceed_during_a_push(self):
    self.hold()
    first = self.held_log()
    # No wait budget at all: the push may not hold a records lock.
    shown = json.loads(self.run_cmd("agent-task", "--wait", ".001", "show",
                                    self.example, "--json", "--full"))
    self.assertTrue(shown["authoritative"])
    self.assertTrue(shown["log"][-1].endswith(" -- first"))
    self.run_cmd("agent-task", "--wait", ".001", "list")
    second = self.log("second", "agent-b")
    self.until(lambda: "second" in self.text(self.tasks),
               "a second writer could not commit during the push")
    self.assertIsNone(first.poll())
    self.assertIsNone(second.poll())
    self.assertNotIn("first", self.text())
    self.release()
    self.finish(first)
    self.finish(second)
    self.assertEqual(self.git(self.remote, "rev-parse", "HEAD"),
                     self.git(self.tasks, "rev-parse", "HEAD"))

  def test_one_push_carries_queued_commits_in_order_exactly_once(self):
    self.hold()
    first = self.held_log("note-0")
    waiting = []
    for number in range(1, 5):
      note = "note-" + str(number)
      waiting.append(self.log(note, "agent-" + str(number)))
      self.until(lambda: note in self.text(self.tasks), "commit " + note)
    self.release()
    for child in (first, *waiting):
      self.finish(child)
    self.assertEqual(self.pushes(), 2)
    notes = re.findall(r" -- (note-\d)$", self.text(), re.MULTILINE)
    self.assertEqual(notes, ["note-" + str(n) for n in range(5)])
    journals = self.git(self.remote, "log", "--format=%(trailers:key="
                        "Records-Journal,valueonly)").split()
    self.assertEqual(len(journals), len(set(journals)))

  def test_exit_zero_means_delivered_and_failure_stays_exit_three(self):
    hook = self.remote / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    self.hold()
    first = self.held_log()
    second = self.log("second")
    self.until(lambda: "second" in self.text(self.tasks), "second commit")
    self.release()
    for child in (first, second):
      self.assertIn("Do not repeat the mutation", self.finish(child, 3))
    self.assertNotIn("first", self.text())
    hook.unlink()
    self.task("sync")
    for note in ("first", "second"):
      self.assertEqual(self.text().count(" -- " + note), 1)

  def test_publisher_wait_expiry_keeps_the_commit_and_exits_three(self):
    self.hold()
    first = self.held_log()
    error = self.failure("--wait", ".2", "log", self.example, "second")
    self.assertIn("records.publish", error)
    self.assertIn("Do not repeat the mutation", error)
    self.assertNotIn("; retry", error)
    self.release()
    self.finish(first)
    self.task("sync")
    self.assertEqual(self.text().count(" -- second"), 1)

  def test_pending_hand_edit_cannot_ride_a_queued_push(self):
    self.hold()
    first = self.held_log()
    path = self.tasks / NAME
    good = path.read_text()
    path.write_text(good.replace("priority: unset", "priority: broken"))
    self.git(self.tasks, "commit", "-qam", "Hand edit")
    other = self.start("--agent", "agent-b", "new", "--title", "Other")
    self.until(lambda: list(self.tasks.glob("T-0002-*")), "second commit")
    self.release()
    self.finish(first)
    self.assertIn("invalid priority", self.finish(other, 3))
    self.assertIn("priority: unset", self.text())

  def test_transfer_does_not_make_a_task_only_writer_fail(self):
    target = self.task("new", "--title", "Target")
    self.task("claim", self.example)
    self.entry(self.example)
    changes, _ = self.pair(self.changes)
    self.policy()
    self.hold()
    moving = self.start("--agent", "agent-a", "close", self.example,
                        "cancelled", "--transfer", target, "--reason", "moved")
    self.until((self.base / "held").exists, "push did not start")
    other = self.start("--agent", "agent-b", "log", target, "follow-up")
    self.until(lambda: "follow-up" in self.git(
      self.tasks, "show", "HEAD:T-0002-target.md"), "second commit")
    self.release()
    self.finish(moving)
    self.finish(other)
    self.assertEqual(self.git(self.remote, "show", "HEAD:T-0002-target.md")
                     .count("follow-up"), 1)

  def test_doctor_does_not_report_a_queued_commit_as_drift(self):
    self.hold()
    first = self.held_log()
    doctor = self.start("doctor")
    second = self.log("second")
    self.until(lambda: "second" in self.text(self.tasks), "second commit")
    self.release()
    self.finish(first)
    self.finish(second)
    self.finish(doctor)

  def test_doctor_looks_again_when_the_queued_push_just_finished(self):
    self.policy(False)
    self.task("log", self.example, "queued")
    # The queued writer delivers between the two looks at the store.
    with mock.patch.object(core.time, "sleep",
                           side_effect=lambda _: self.git(
                             self.tasks, "push", "-q")):
      report, error, code = core.upstream_drift(self.tasks, False, 5)
    self.assertEqual((error, code), (None, 0))
    self.assertIn("ahead 0, behind 0", report)


class CrashTest(ContentionFixture):
  def kill(self, child):
    child.send_signal(signal.SIGKILL)
    child.communicate()

  def test_killed_publisher_leaves_a_commit_the_next_write_delivers(self):
    # The push itself never reaches the remote.
    self.hold("""
if [ "$7" = push ] && mkdir "$HELD" 2>/dev/null; then exec sleep 3; fi
""")
    self.kill(self.held_log())
    # The orphan still holds the turn, so a second push cannot overlap it.
    with self.assertRaises(core.RecordsError):
      with core.publication_turn([self.tasks], wait=0):
        pass
    self.assertIn("first", self.run_cmd(
      "agent-task", "--wait", ".001", "show", self.example))
    self.task("log", self.example, "second")
    for note in ("first", "second"):
      self.assertEqual(self.text().count(" -- " + note), 1)

  def test_killed_after_delivery_is_not_sent_twice(self):
    self.hold("""
if [ "$7" = push ] && [ ! -e "$HELD" ]; then
  "$REAL_GIT" "$@"
  echo $$ > "$RELEASE.pid"
  mkdir "$HELD"
  exec sleep 30
fi
""")
    self.kill(self.held_log())
    # End the orphaned push this test started, which still holds the turn.
    os.kill(int((self.base / "release.pid").read_text()), signal.SIGKILL)
    self.task("log", self.example, "second")
    for note in ("first", "second"):
      self.assertEqual(self.text().count(" -- " + note), 1)

  def install_crash(self, body):
    """Kill the process while it installs a replay of both sides."""
    self.append_peer(self.peer, "- 2099-01-01 00:00:00 +0000 agent-b -- far\n")
    with (self.peer / "README.md").open("a") as stream:
      stream.write("peer\n")
    self.git(self.peer, "commit", "-qam", "Guide")
    self.git(self.peer, "push", "-q")
    path = self.env["PATH"]
    self.env.update(TASKS=str(self.tasks))
    self.hold(body)
    child = self.log("near")
    child.communicate(timeout=HANG)
    self.assertEqual(child.returncode, -signal.SIGKILL)
    self.env["PATH"] = path

  def recovered(self):
    self.assertTrue((self.tasks / ".records-journal.json").exists())
    self.run_cmd("agent-task", "show", self.example, code=5)
    self.task("log", self.example, "next")
    self.assertFalse((self.tasks / ".records-journal.json").exists())
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))
    text = self.text()
    self.assertEqual(text, self.text(self.tasks))
    for note in ("near", "far", "next"):
      self.assertEqual(text.count(" -- " + note), 1)
    self.assertIn("peer", (self.tasks / "README.md").read_text())

  def test_crash_before_installing_a_replay(self):
    self.install_crash(
      'if [ "$7" = read-tree ]; then kill -9 "$PPID"; exit 1; fi')
    self.recovered()

  def test_crash_with_a_partly_written_replay(self):
    self.install_crash("""
if [ "$7" = read-tree ]; then
  "$REAL_GIT" "$@"
  rm "$TASKS/README.md"
  head -c 40 "$TASKS/$NAME" > "$TASKS/part"
  mv "$TASKS/part" "$TASKS/$NAME"
  kill -9 "$PPID"; exit 1
fi
""")
    self.recovered()

  def test_crash_after_the_ref_moves(self):
    self.install_crash("""
if [ "$7" = update-ref ]; then
  "$REAL_GIT" "$@"
  kill -9 "$PPID"; exit 1
fi
""")
    self.recovered()


class ReplayCursorTest(ContentionFixture):
  """A local line is readable before a replay can put a peer's line first."""

  def setUp(self):
    super().setUp()
    self.append_peer(self.peer,
                     "- 2001-01-01 00:00:00 +0000 agent-b -> agent-c "
                     "-- earlier\n")
    self.hold()

  def show(self, *args):
    return json.loads(self.run_cmd("agent-task", "show", self.example,
                                   "--json", *args))

  def test_cursor_from_before_a_replay_gets_only_the_peer_line(self):
    writer = self.held_log("local")
    seen = self.show()
    self.assertTrue(seen["log"][-1].endswith(" -- local"))
    watch = self.start("watch", self.example, "--after", seen["cursor"],
                       "--until", "change", "--interval", "1")
    mark = json.dumps(json.loads(self.run_cmd(
      "agent-task", "events", self.example))["cursor"])
    self.release()
    self.finish(writer)
    logs = [line.rpartition(" -- ")[2] for line in self.show()["log"]]
    self.assertEqual(logs[-2:], ["earlier", "local"])
    after = self.show("--after", seen["cursor"])
    self.assertEqual([line.rpartition(" -- ")[2] for line in after["log"]],
                     ["earlier"])
    self.assertEqual(int(after["cursor"].split(":")[0]),
                     int(seen["cursor"].split(":")[0]) + 1)
    out, _ = watch.communicate(timeout=HANG)
    self.assertEqual(watch.returncode, 0, out)
    self.assertIn(" -- earlier", out)
    self.assertNotIn(" -- local", out)
    batch = json.loads(self.run_cmd("agent-task", "events", self.example,
                                    "--after", mark))
    self.assertEqual(batch["rewritten"], [])
    self.assertEqual([line.rpartition(" -- ")[2]
                      for line in batch["events"][0]["log"]], ["earlier"])

  def test_acknowledged_lines_stay_read_after_a_replay(self):
    writer = self.start("--agent", "agent-a", "log", self.example, "local",
                        "--to", "agent-c")
    self.until((self.base / "held").exists, "push did not start")
    unread = ("--agent", "agent-c", "unread", self.example)
    self.assertIn(" -- local", self.run_cmd("agent-task", *unread))
    self.release()
    self.finish(writer)
    env = dict(self.env, AGENT_TASK_UNREAD_HOURS="1000000")
    text = self.run_cmd("agent-task", *unread, env=env)
    self.assertIn(" -- earlier", text)
    self.assertNotIn(" -- local", text)
    self.assertNotIn("agent-c", self.run_cmd("agent-task", *unread, env=env))

  def test_acknowledged_lines_never_hide_an_unread_one(self):
    self.release()
    self.policy(False)
    for number in range(10):
      self.task("log", self.example, f"local-{number}", "--to", "agent-c")
    unread = ("--agent", "agent-c", "unread", self.example)
    self.assertIn("local-9", self.run_cmd("agent-task", *unread))
    # More than one page of fresh lines, all older than the ones just read.
    stamp = time.strftime("%Y-%m-%d %H:%M:%S +0000",
                          time.gmtime(time.time() - 100))
    self.append_peer(self.peer, *(
      f"- {stamp} agent-b -> agent-c -- peer-{number}\n"
      for number in range(11)))
    self.policy({"tasks": True})
    self.task("sync")
    self.task("log", self.example, "urgent", "--to", "agent-c")
    text = self.run_cmd("agent-task", *unread)
    for number in range(11):
      self.assertEqual(text.count(f" -- peer-{number}\n"), 1)
    self.assertIn("urgent", text)
    self.assertNotIn("local-", text)
    self.assertNotIn("agent-c", self.run_cmd("agent-task", *unread))

  def test_an_edited_line_is_still_a_rewritten_log(self):
    self.release()
    self.finish(self.log("local"))
    cursor = self.show()["cursor"]
    path = self.tasks / NAME
    path.write_text(path.read_text().replace(" -- local", " -- changed"))
    self.git(self.tasks, "commit", "-qam", "Correct")
    self.run_cmd("agent-task", "show", self.example, "--after", cursor, code=5)


class CatchUpTest(ContentionFixture):
  def test_waiting_create_reports_number_delivered_by_another_writer(self):
    self.policy(False)
    self.task("new", "--title", "Peer", root=self.peer)
    self.policy({"tasks": True})
    self.hold()
    first = self.held_log()
    create = self.start("--agent", "agent-b", "new", "--title", "Waiting")
    path = self.tasks / "T-0002-waiting.md"
    self.until(path.exists, "waiting task never allocated")
    queued = self.start("--agent", "agent-c", "log", "T-0002", "queued")
    self.until(lambda: "queued" in path.read_text(), "log never queued")
    self.git(self.peer, "push", "-q")
    self.release()
    self.finish(first)
    out, err = create.communicate(timeout=HANG)
    self.assertEqual(create.returncode, 0, err)
    self.assertEqual(out.strip(), "T-0003")
    self.assertIn("Log T-0002 delivered to T-0003", self.finish(queued))
    self.assertEqual(self.pushes(), 2)
    self.assertIn("id: T-0003", self.git(self.remote, "show",
                                         "HEAD:T-0003-waiting.md"))

  def test_commits_made_while_preparing_a_replay_join_its_push(self):
    self.append_peer(self.peer, "- 2001-01-01 00:00:00 +0000 agent-b -- far\n")
    # Hold the publisher after its fetch, while it writes the replay.
    self.hold("""
if [ "$7" = write-tree ] && mkdir "$HELD" 2>/dev/null; then
  while [ ! -e "$RELEASE" ]; do sleep .02; done
fi
""")
    first = self.held_log()
    self.run_cmd("agent-task", "--wait", ".001", "show", self.example)
    second = self.log("second", "agent-b")
    created = self.start("--agent", "agent-c", "new", "--title", "Later")
    self.until(lambda: "second" in self.text(self.tasks) and
               list(self.tasks.glob("T-0002-*")), "commits while preparing")
    self.release()
    for child in (first, second, created):
      self.finish(child)
    # One stale push, then one that carries all three commits.
    self.assertEqual(self.pushes(), 2)
    text = self.text()
    self.assertEqual(re.findall(r" -- (far|first|second)$", text,
                                re.MULTILINE), ["far", "first", "second"])
    self.assertIn("title: Later", self.git(self.remote, "show",
                                          "HEAD:T-0002-later.md"))
    self.assertFalse(self.git(self.tasks, "status", "--porcelain"))
    self.task("lint")


class SnapshotTest(ContentionFixture):
  def test_readers_never_see_a_partial_record_while_writers_run(self):
    self.append_peer(self.peer, "- 2099-01-01 00:00:00 +0000 agent-b -- far\n")
    stop = threading.Event()
    failures, reads = [], []

    def reader():
      while not stop.is_set():
        result = subprocess.run(
          [sys.executable, str(BIN / "agent-task"), "show", self.example,
           "--json", "--full"], env=self.env, text=True, capture_output=True)
        if result.returncode:
          failures.append(result.stderr)
          continue
        lines = json.loads(result.stdout)["log"]
        notes = [int(n) for line in lines
                 for n in re.findall(r" -- note-(\d+)$", line)]
        # Appends are visible in order and without gaps.
        if (notes != list(range(len(notes))) or
            any(not core.LOG_LINE_RE.fullmatch(line + "\n")
                for line in lines)):
          failures.append(lines)
        reads.append(len(notes))

    threads = [threading.Thread(target=reader) for _ in range(3)]
    for thread in threads:
      thread.start()
    try:
      for number in range(6):
        self.task("log", self.example, "note-" + str(number))
    finally:
      stop.set()
      for thread in threads:
        thread.join()
    self.assertEqual(failures, [])
    self.assertTrue(reads)
    self.assertEqual(len(re.findall(r" -- note-\d+$", self.text(),
                                    re.MULTILINE)), 6)
