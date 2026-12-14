"""Unread addressed task messages: shown to their recipient once."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from tests.agent_records_support import ROOT, RecordsFixture

SCRIPT = ROOT / "bin/agent-records-hook"
LOADER = importlib.machinery.SourceFileLoader("agent_records_hook_inbox",
                                             str(SCRIPT))
SPEC = importlib.util.spec_from_loader("agent_records_hook_inbox", LOADER)
HOOK = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(HOOK)

HEADER = "Unread messages addressed to you"


class InboxBase(RecordsFixture):
  def setUp(self):
    super().setUp()
    self.init()

  def task(self, owner="agent-a", title="Example"):
    task = self.run_cmd("agent-task", "--agent", owner, "new", "--title",
                        title, "--no-changes", "--claim").strip()
    return task

  def as_agent(self, agent, *args, code=0):
    return self.run_cmd("agent-task", "--agent", agent, *args, code=code)

  def write(self, agent, *args, code=0):
    """Run as agent and return the whole result: messages go to stderr."""
    result = subprocess.run(
      [sys.executable, str(ROOT / "bin/agent-task"), "--agent", agent,
       *args], cwd=self.base, env=self.env, text=True,
      capture_output=True, timeout=8)
    self.assertEqual(result.returncode, code, result)
    return result

  def send(self, task, to, text, sender="agent-a"):
    return self.as_agent(sender, "log", task, text, "--to", to)

  def run_with_closed_stdout(self, script, *args, input=None, unbuffered=False):
    env = self.env.copy()
    env.pop("PYTHONUNBUFFERED", None)
    command = [sys.executable, *(["-u"] if unbuffered else []),
               str(ROOT / "bin" / script), *args]
    reader, writer = os.pipe()
    # Close the only reader before launch so the first OS write must fail.
    os.close(reader)
    try:
      return subprocess.run(command, cwd=self.base, env=env, text=True,
                            input=input, stdout=writer, stderr=subprocess.PIPE,
                            timeout=8)
    finally:
      os.close(writer)

  def age(self, task, text, hours):
    """Back-date the log lines containing text, as an old log would be."""
    path = next(self.tasks.glob(task + "-*.md"))
    when = (datetime.now().astimezone() - timedelta(hours=hours)).strftime(
      "%Y-%m-%d %H:%M:%S %z")
    lines = path.read_text().split("\n")
    for index, line in enumerate(lines):
      if line.startswith("- ") and text in line:
        lines[index] = re.sub(r"^- \S+ \S+ \S+", "- " + when, line)
    path.write_text("\n".join(lines))
    subprocess.run(["git", "-C", str(self.tasks), "commit", "-qam", "age"],
                   env=self.env, check=True)

  def pending_journal(self, task):
    """Leave the journal and file a writer abandons mid-mutation."""
    head = subprocess.check_output(
      ["git", "-C", str(self.tasks), "rev-parse", "HEAD"],
      env=self.env).decode().strip()
    path = next(self.tasks.glob(task + "-*.md"))
    pre = path.read_bytes()
    post = pre.replace(b"title: Example", b"title: Pending")
    journal = {"id": "example", "operation": "Edit", "agent": "agent-a",
               "head": head, "status": "", "paths": {path.name: {
                 "pre": base64.b64encode(pre).decode(),
                 "post": base64.b64encode(post).decode()}}}
    (self.tasks / ".records-journal.json").write_text(json.dumps(journal))
    path.write_bytes(post)


class WriterInboxTest(InboxBase):
  def test_log_prints_unread_lines_on_stderr_until_acknowledged(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, "agent-b")
    self.as_agent("agent-b", "log", task, "starting")
    self.send(task, "agent-b", "stop and merge main")
    self.send(task, "agent-c", "for c only")
    self.as_agent("agent-a", "log", task, "plain note")
    self.send(task, "all", "everyone pause")
    result = self.write("agent-b", "log", task, "progress")
    self.assertEqual(result.stdout, "")
    self.assertIn(HEADER, result.stderr)
    self.assertIn("stop and merge main", result.stderr)
    self.assertIn("everyone pause", result.stderr)
    self.assertIn("agent-task unread", result.stderr.splitlines()[-1])
    self.assertNotIn("for c only", result.stderr)
    self.assertNotIn("plain note", result.stderr)
    # A successful write never acknowledges: its stderr may be discarded.
    self.assertIn("stop and merge main",
                  self.write("agent-b", "log", task, "x").stderr)
    self.assertIn("stop and merge main", self.as_agent("agent-b", "unread"))
    self.assertNotIn(HEADER, self.write("agent-b", "log", task, "y").stderr)
    # The sender's own broadcast is not unread mail for the sender.
    self.assertNotIn("everyone pause",
                     self.write("agent-a", "log", task, "next").stderr)

  def test_other_writes_deliver_and_others_messages_stay_hidden(self):
    task = self.task()
    self.send(task, "agent-b", "for b only")
    self.send(task, "agent-c", "for c")
    err = self.write("agent-c", "log", task, "hello").stderr
    self.assertIn("for c", err)
    self.assertNotIn("for b only", err)
    self.send(task, "agent-a", "owner note", sender="agent-c")
    err = self.write("agent-a", "set", task, "--known", "fact").stderr
    self.assertIn("owner note", err)
    self.assertNotIn("for b only", err)

  def test_quiet_until_a_message_arrives(self):
    task = self.task()
    self.assertNotIn(HEADER, self.write("agent-a", "log", task, "n").stderr)
    self.assertNotIn(HEADER, self.write("agent-b", "log", task, "n").stderr)
    self.send(task, "agent-b", "now there is one")
    self.assertIn("now there is one",
                  self.write("agent-b", "log", task, "n").stderr)

  def test_failed_write_prints_and_does_not_acknowledge(self):
    task = self.task()
    self.send(task, "agent-b", "stop, I took over")
    result = self.write("agent-b", "release", task, "--note", "done",
                        code=1)
    self.assertIn("stop, I took over", result.stderr)
    self.assertIn("stop, I took over",
                  self.write("agent-b", "log", task, "ok").stderr)

  def test_filtered_write_does_not_acknowledge(self):
    task = self.task(owner="agent-b")
    self.send(task, "agent-b", "stop now")
    subprocess.run([sys.executable, str(ROOT / "bin/agent-task"), "--agent",
                    "agent-b", "log", task, "progress"], cwd=self.base,
                   env=self.env, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=8)
    self.assertIn("stop now", self.as_agent("agent-b", "unread", "--peek"))

  def test_unwritable_state_still_prints_every_time(self):
    task = self.task(owner="agent-b")
    inbox = self.base / "agent-kit" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    inbox.chmod(0o500)
    self.addCleanup(inbox.chmod, 0o700)
    self.send(task, "agent-b", "stop")
    result = self.write("agent-b", "unread")
    self.assertIn("stop", result.stdout)
    self.assertIn("read cursor not saved", result.stderr)
    self.assertIn("stop", self.write("agent-b", "unread").stdout)

  def test_no_cursor_shows_recent_lines_and_summarises_older(self):
    task = self.task(owner="agent-b")
    self.send(task, "agent-b", "stale stop from last week")
    self.send(task, "agent-b", "current instruction")
    self.age(task, "stale stop", hours=48)
    err = self.write("agent-b", "log", task, "progress").stderr
    self.assertIn("current instruction", err)
    self.assertNotIn("stale stop", err)
    self.assertIn("1 older message", err)
    self.assertIn("agent-task show " + task + " --full", err)
    data = json.loads(self.as_agent("agent-b", "unread", "--json"))
    self.assertEqual(data["messages"][0]["older"], 1)
    self.assertNotIn("stale stop", json.dumps(data))
    wide = dict(self.env, AGENT_TASK_UNREAD_HOURS="72")
    self.assertIn("stale stop", self.run_cmd(
      "agent-task", "--agent", "agent-b", "unread", "--peek", env=wide))
    # Acknowledging moves past the summarised lines; they do not return.
    out = self.as_agent("agent-b", "unread")
    self.assertIn("1 older message", out)
    self.assertEqual(self.as_agent("agent-b", "unread"), "")

  def test_a_valid_cursor_never_drops_old_unread_lines(self):
    task = self.task(owner="agent-b")
    self.send(task, "agent-b", "first")
    self.as_agent("agent-b", "unread")
    self.send(task, "agent-b", "sent while away")
    self.age(task, "sent while away", hours=72)
    self.assertIn("sent while away",
                  self.write("agent-b", "log", task, "back").stderr)

  def test_long_backlog_prints_in_batches_acknowledged_by_unread(self):
    task = self.task(owner="agent-b")
    for index in range(12):
      self.send(task, "agent-b", f"message {index:02d}")
    err = self.write("agent-b", "log", task, "progress").stderr
    self.assertIn("message 00", err)
    self.assertIn("message 09", err)
    self.assertNotIn("message 10", err)
    self.assertIn(f"(2 more unread on {task}; run `agent-task unread "
                  f"{task}` to page through them)", err)
    out = self.as_agent("agent-b", "unread")
    self.assertIn("message 09", out)
    self.assertNotIn("message 10", out)
    out = self.as_agent("agent-b", "unread")
    self.assertNotIn("message 09", out)
    self.assertIn("message 11", out)
    self.assertEqual(self.as_agent("agent-b", "unread"), "")

  def test_a_fresh_line_prints_ahead_of_a_backlog(self):
    task = self.task(owner="agent-b")
    for index in range(12):
      self.send(task, "agent-b", f"backlog {index:02d}")
    self.age(task, "backlog", hours=2)
    self.send(task, "agent-b", "fresh stop")
    err = self.write("agent-b", "log", task, "progress").stderr
    self.assertIn("fresh stop", err)
    self.assertIn("backlog 00", err)
    out = self.as_agent("agent-b", "unread")
    self.assertIn("fresh stop", out)
    # Acknowledgement is a prefix; the fresh line repeats until reached.
    self.assertIn("fresh stop", self.as_agent("agent-b", "unread"))
    self.assertEqual(self.as_agent("agent-b", "unread"), "")


  def test_a_lead_who_does_not_hold_the_task_can_acknowledge(self):
    task = self.task(owner="worker")
    self.as_agent("worker", "log", task, "ready for review", "--to", "lead")
    err = self.write("lead", "log", task, "looking").stderr
    self.assertIn("ready for review", err)
    self.assertIn("Run `agent-task unread " + task + "`",
                  err.splitlines()[-1])
    self.assertIn("ready for review", self.as_agent("lead", "unread"))
    self.assertNotIn(HEADER, self.write("lead", "log", task, "ok").stderr)

  def test_unread_covers_tasks_written_on_and_named_tasks(self):
    wrote = self.task(title="Wrote")
    named = self.task(title="Named")
    self.as_agent("agent-b", "log", wrote, "starting")
    self.send(wrote, "all", "everyone pause")
    self.send(named, "all", "broadcast elsewhere")
    peek = self.as_agent("agent-b", "unread", "--peek")
    self.assertIn("everyone pause", peek)
    self.assertNotIn("broadcast elsewhere", peek)
    out = self.as_agent("agent-b", "unread", named)
    self.assertIn("broadcast elsewhere", out)
    self.assertNotIn("everyone pause", out)
    self.assertNotIn(HEADER,
                     self.write("agent-b", "log", named, "seen").stderr)
    self.assertIn("everyone pause",
                  self.write("agent-b", "log", wrote, "again").stderr)
    self.as_agent("agent-b", "unread", "T-9999", code=1)


class ReadCursorTest(InboxBase):
  def test_show_never_consumes_even_when_filtered(self):
    task = self.task()
    self.send(task, "agent-b", "stop now")
    for args in (("--full",), ("--json",), ()):
      out = self.run_cmd("agent-task", "--agent", "agent-b", "show", task,
                         *args, env=dict(self.env, AGENT_ID="agent-b"))
      self.assertIn("stop now", out)
    self.assertIn("stop now", self.write("agent-b", "log", task, "x").stderr)

  def test_watch_never_consumes(self):
    task = self.task()
    show = self.run_cmd("agent-task", "show", task)
    after = show.rsplit("cursor: ", 1)[1].strip()
    self.send(task, "agent-b", "wake up")
    env = dict(self.env, AGENT_ID="agent-b")
    out = self.run_cmd("agent-task", "watch", task, "--for", "agent-b",
                       "--after", after, "--until", "message",
                       "--timeout", "5", env=env)
    self.assertIn("wake up", out)
    self.run_cmd("agent-task", "watch", task, "--for", "agent-b",
                 "--until", "message", "--timeout", "1", code=4, env=env)
    self.assertIn("wake up", self.write("agent-b", "log", task, "x").stderr)

  def test_unread_covers_involved_tasks_and_advances(self):
    owned = self.task(owner="agent-b", title="Owned")
    helped = self.task(title="Helped")
    other = self.task(title="Other")
    self.as_agent("agent-a", "helper", "add", helped, "agent-b")
    self.send(owned, "agent-b", "on owned")
    self.send(helped, "agent-b", "on helped")
    # A broadcast alone does not bring an uninvolved task into scope.
    self.send(other, "all", "on other")
    self.send(helped, "agent-c", "for c")
    peek = self.as_agent("agent-b", "unread", "--peek")
    self.assertIn("on owned", peek)
    self.assertIn("on helped", peek)
    self.assertNotIn("on other", peek)
    self.assertNotIn("for c", peek)
    data = json.loads(self.as_agent("agent-b", "unread", "--json"))
    self.assertEqual(data["agent"], "agent-b")
    self.assertEqual(sorted(m["task"] for m in data["messages"]),
                     sorted([owned, helped]))
    # Neither --peek nor --json acknowledges anything.
    self.assertIn("on owned", self.as_agent("agent-b", "unread"))
    self.assertEqual(self.as_agent("agent-b", "unread"), "")
    state = self.base / "agent-kit" / "inbox" / "agent-b.json"
    self.assertEqual(state.stat().st_mode & 0o777, 0o600)

  def test_unread_closed_stdout_leaves_messages_unread(self):
    for unbuffered in (False, True):
      with self.subTest(unbuffered=unbuffered):
        first = self.task(owner="agent-b", title="First message")
        second = self.task(owner="agent-b", title="Second message")
        self.send(first, "agent-b", "first reply")
        self.send(second, "agent-b", "second reply")
        result = self.run_with_closed_stdout(
          "agent-task", "--agent", "agent-b", "unread", unbuffered=unbuffered)
        peek = self.as_agent("agent-b", "unread", "--peek")
        self.assertIn("first reply", peek)
        self.assertIn("second reply", peek)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("read cursor not saved", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("Exception ignored", result.stderr)
        self.assertEqual(self.as_agent("agent-b", "unread"), peek)
        self.assertEqual(self.as_agent("agent-b", "unread", "--peek"), "")

  def test_unread_skips_an_unrelated_task_without_a_log(self):
    broken = self.task(title="Broken")
    task = self.task(owner="agent-b")
    self.send(task, "agent-b", "still delivered")
    path = next(self.tasks.glob(broken + "-*.md"))
    path.write_text(path.read_text().split("## Log", 1)[0])
    subprocess.run(["git", "-C", str(self.tasks), "commit", "-qam", "cut"],
                   env=self.env, check=True)
    self.assertIn("still delivered", self.as_agent("agent-b", "unread"))
    self.as_agent("agent-b", "unread", broken, code=2)

  def test_unread_needs_an_identity(self):
    err = subprocess.run(
      ["python3", str(ROOT / "bin/agent-task"), "unread"], env=self.env,
      cwd=self.base, capture_output=True, text=True, timeout=8)
    self.assertEqual(err.returncode, 2, err)
    self.assertIn("--agent", err.stderr)

  def test_unread_refuses_mid_recovery(self):
    task = self.task(owner="agent-b")
    self.send(task, "agent-b", "hello")
    self.assertIn("hello", self.as_agent("agent-b", "unread", "--peek"))
    self.pending_journal(task)
    self.as_agent("agent-b", "unread", code=5)


class CursorStoreTest(InboxBase):
  def setUp(self):
    super().setUp()
    env = patch.dict(os.environ, {"XDG_STATE_HOME": str(self.base)})
    env.start()
    self.addCleanup(env.stop)
    sys.path.insert(0, str(ROOT / "bin"))
    self.addCleanup(sys.path.remove, str(ROOT / "bin"))
    import agent_records_inbox
    self.inbox = agent_records_inbox
    self.lines = [f"- 2026-01-01 00:00:0{i} +0000 agent-a -> agent-b -- m{i}"
                  for i in range(5)]

  def test_save_never_moves_backwards_on_the_same_log(self):
    self.inbox.save("agent-b", self.tasks, "T-0001", self.lines, 5)
    self.inbox.save("agent-b", self.tasks, "T-0001", self.lines, 3)
    saved = self.inbox.stored("agent-b", self.tasks, "T-0001")
    self.assertTrue(saved.startswith("5:"))

  def test_concurrent_saves_keep_the_furthest_cursor(self):
    code = ("import sys; sys.path.insert(0, sys.argv[1]); "
            "from pathlib import Path; import agent_records_inbox as i; "
            "lines = [f'- 2026-01-01 00:00:0{n} +0000 agent-a -> agent-b "
            "-- m{n}' for n in range(5)]; "
            "i.save('agent-b', Path(sys.argv[2]), 'T-0001', lines, "
            "int(sys.argv[3]))")
    env = dict(os.environ, XDG_STATE_HOME=str(self.base))
    for _ in range(3):
      procs = [subprocess.Popen(
        [sys.executable, "-c", code, str(ROOT / "bin"), str(self.tasks),
         str(upto)], env=env) for upto in (5, 1, 3, 2, 4, 1, 3, 2)]
      self.assertEqual([p.wait(timeout=30) for p in procs], [0] * 8)
      saved = self.inbox.stored("agent-b", self.tasks, "T-0001")
      self.assertTrue(saved.startswith("5:"), saved)

  def test_empty_xdg_state_home_means_the_default(self):
    import agent_records_core
    with patch.dict(os.environ, {"XDG_STATE_HOME": ""}):
      self.assertEqual(agent_records_core.state_path("inbox"),
                       agent_records_core.Path.home() /
                       ".local/state/agent-kit/inbox")

  def test_shrunken_log_replaces_the_cursor(self):
    self.inbox.save("agent-b", self.tasks, "T-0001", self.lines, 5)
    shorter = self.lines[:2] + ["- 2026-01-01 00:00:09 +0000 agent-a -> "
                                "agent-b -- replaced"]
    self.assertIsNone(self.inbox.start(
      shorter, self.inbox.stored("agent-b", self.tasks, "T-0001")))
    self.inbox.save("agent-b", self.tasks, "T-0001", shorter, 3)
    self.assertEqual(self.inbox.start(
      shorter, self.inbox.stored("agent-b", self.tasks, "T-0001")), 3)


class HookInboxTest(InboxBase):
  session = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000"

  def setUp(self):
    super().setUp()
    (self.base / "agent-kit").mkdir(exist_ok=True)
    (self.base / "agent-kit" / "records.json").write_text("{}")
    env = patch.dict(os.environ, self.env, clear=True)
    env.start()
    self.addCleanup(env.stop)
    self.me = HOOK.records_id("claude", self.session)

  def hook(self, command="ls", session=None):
    payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash",
               "tool_input": {"command": command}}
    if session is not False:
      payload["session_id"] = session or self.session
    out = io.StringIO()
    with patch.object(HOOK.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(HOOK.sys, "stdout", out):
      self.assertEqual(HOOK.main(["post-tool", "--provider", "claude"]), 0)
    text = out.getvalue()
    return (json.loads(text)["hookSpecificOutput"]["additionalContext"]
            if text else "")

  def expire_rate_limit(self, session=None):
    path = HOOK.session_state(self.session if session is None else session,
                              "claude")
    state = json.loads(path.read_text())
    state["checked"] = 0
    path.write_text(json.dumps(state))

  def test_hook_delivers_once_a_minute_and_never_others_lines(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    self.send(task, self.me, "stop resubmitting")
    self.send(task, "agent-c", "not for you")
    context = self.hook()
    self.assertIn(HEADER, context)
    self.assertIn("self-reported", context)
    self.assertIn("They stay unread until you run `agent-task", context)
    self.assertNotIn("write to the task", context)
    self.assertIn("stop resubmitting", context)
    self.assertNotIn("not for you", context)
    self.send(task, self.me, "second message")
    self.assertEqual(self.hook(), "")
    self.expire_rate_limit()
    context = self.hook()
    self.assertIn("second message", context)
    self.assertNotIn("stop resubmitting", context)
    self.expire_rate_limit()
    self.assertEqual(self.hook(), "")

  def test_hook_never_acknowledges(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, "lane-1")
    self.send(task, "lane-1", "stop now")
    context = self.hook("agent-task --agent lane-1 show " + task)
    self.assertIn("stop now", context)
    self.assertIn("stop now", self.as_agent("lane-1", "unread"))

  def test_hook_closed_stdout_leaves_messages_for_the_next_check(self):
    task = self.task()
    self.send(task, self.me, "deliver on retry")
    payload = {"session_id": self.session, "hook_event_name": "PostToolUse",
               "tool_name": "Bash", "tool_input": {"command": "ls"}}
    result = self.run_with_closed_stdout(
      "agent-records-hook", "post-tool", input=json.dumps(payload))
    self.expire_rate_limit()
    self.assertIn("deliver on retry", self.hook())
    self.expire_rate_limit()
    self.assertEqual(self.hook(), "")
    self.assertIn("deliver on retry",
                  self.as_agent(self.me, "unread", "--peek"))
    self.assertNotEqual(result.returncode, 0)
    self.assertEqual(result.stderr, "")

  def test_hook_learns_ids_the_session_writes_as(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, "lane-1")
    self.as_agent("agent-a", "helper", "add", task, "lane-2")
    self.send(task, "lane-1", "for lane one")
    self.send(task, "lane-2", "for lane two")
    context = self.hook(
      "export AGENT_ID=lane-1; agent-task log " + task + " progress")
    self.assertIn("for lane one", context)
    self.assertNotIn("for lane two", context)
    for command in ('echo "agent-task --agent lane-2 show"',
                    "echo agent-task --agent lane-2 show",
                    "ls # agent-task --agent lane-2",
                    "agent-task helper add " + task + " x && "
                    "AGENT_ID=lane-2 codex exec"):
      self.expire_rate_limit()
      self.assertEqual(self.hook(command), "", command)
    self.expire_rate_limit()
    context = self.hook("agent-task --agent lane-2 show " + task)
    self.assertIn("for lane two", context)

  def test_parallel_hook_preserves_ids_and_seen_state_learned_during_delivery(self):
    task = self.task()
    self.send(task, "lane-1", "first delivery")
    self.send(task, "lane-1", "concurrent delivery")
    self.age(task, "concurrent delivery", hours=1)
    messages, = json.loads(self.as_agent("lane-1", "unread", "--peek",
                                         "--json"))["messages"]
    concurrent = next(line for line in messages["lines"]
                      if "concurrent delivery" in line)
    key = f"lane-1\0{task}\0{concurrent}".encode()
    digest = hashlib.sha256(key).hexdigest()[:16]
    self.send(task, "lane-2", "second lane")
    state = HOOK.session_state(self.session, "claude")
    HOOK.write_state(state, {"seen": {"lane-1": ["no longer unread"]}})
    ready, release = self.base / "ready", self.base / "release"
    worker = """\
import importlib.machinery, importlib.util, sys, time
from pathlib import Path

script, ready, release = map(Path, sys.argv[1:])
loader = importlib.machinery.SourceFileLoader('hook', str(script))
spec = importlib.util.spec_from_loader('hook', loader)
hook = importlib.util.module_from_spec(spec)
loader.exec_module(hook)
emit = hook.emit
hook.INBOX_LINES = 1

def pause(event, context):
  ready.touch()
  deadline = time.monotonic() + 6
  while not release.exists() and time.monotonic() < deadline:
    time.sleep(.01)
  return emit(event, context)

hook.emit = pause
sys.exit(hook.main(['post-tool']))
"""
    payload = self.base / "hook.json"
    payload.write_text(json.dumps({"session_id": self.session, "tool_input": {
      "command": "agent-task --agent lane-1 show " + task}}))
    with payload.open() as stdin, subprocess.Popen(
        [sys.executable, "-c", worker, str(SCRIPT), str(ready), str(release)],
        cwd=self.base, env=self.env, stdin=stdin, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True) as first:
      try:
        deadline = time.monotonic() + 6
        while not ready.exists():
          self.assertIsNone(first.poll())
          self.assertLess(time.monotonic(), deadline)
          time.sleep(.01)
        # The first hook is still delivering. Only one check is due.
        self.assertEqual(self.hook("agent-task --agent lane-2 show " + task), "")
        current = json.loads(state.read_text())
        self.assertEqual(current["ids"], ["lane-1", "lane-2"])
        # Simulate newer seen state arriving before the paused delivery save.
        current["seen"]["lane-1"].append(digest)
        current["seen"]["lane-2"] = ["unqueried digest"]
        HOOK.write_state(state, current)
      finally:
        release.touch()
      output, stderr = first.communicate(timeout=8)
      self.assertEqual(first.returncode, 0, stderr)
    self.assertIn("first delivery", output)
    saved = json.loads(state.read_text())
    self.assertEqual(saved["ids"], ["lane-1", "lane-2"])
    self.assertEqual(saved["seen"]["lane-2"], ["unqueried digest"])
    self.assertIn(digest, saved["seen"]["lane-1"])
    self.assertNotIn("no longer unread", saved["seen"]["lane-1"])
    self.expire_rate_limit()
    self.assertIn("second lane", self.hook())

  def test_hook_lock_contention_keeps_reminders_and_bounds_wait(self):
    task = self.task()
    self.send(task, self.me, "for this session")
    state = HOOK.session_state(self.session, "claude")
    HOOK.write_state(state, {"checked": 0})
    with state.with_suffix(".lock").open("w") as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      start = time.monotonic()
      context = self.hook("git stash")
      self.assertLess(time.monotonic() - start, 2)
    self.assertIn("--kind stash", context)
    self.assertNotIn("for this session", context)
    self.assertEqual(json.loads(state.read_text()), {"checked": 0})
    self.assertIn("for this session", self.hook())

  def test_hook_check_stops_within_its_time_budget(self):
    clock = [1000.0]
    calls = []

    def run(args, **kwargs):
      calls.append(kwargs["timeout"])
      clock[0] += 4
      raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    state = HOOK.session_state(self.session, "claude")
    HOOK.write_state(state, {"checked": 0, "ids": ["lane-1", "lane-2"]})
    with patch.object(HOOK.time, "time", side_effect=lambda: clock[0]), \
         patch.object(HOOK.time, "monotonic", side_effect=lambda: clock[0]), \
         patch.object(HOOK.subprocess, "run", side_effect=run):
      self.assertEqual(self.hook(), "")
    self.assertEqual(calls, [4, 2])

  def test_hook_without_session_or_with_unknown_id_is_silent(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    self.send(task, self.me, "for this session", sender="agent-c")
    self.assertEqual(self.hook(session=False), "")
    self.assertEqual(
      list((self.base / "agent-kit").glob("inbox/session-*")), [])
    self.assertEqual(self.hook(session="unknown-session"), "")
    self.assertIn("for this session", self.hook())

  def test_hook_survives_records_mid_recovery(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    self.send(task, self.me, "stop")
    self.pending_journal(task)
    context = self.hook("git stash")
    self.assertIn("--kind stash", context)
    self.assertNotIn(HEADER, context)

  def test_hook_keeps_quiet_when_agent_task_is_missing(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    self.send(task, self.me, "stop")
    with patch.object(HOOK, "records_command", return_value=None):
      self.assertEqual(self.hook(), "")
    self.expire_rate_limit()
    self.assertIn("stop", self.hook())

  def test_fresh_stop_beats_a_long_backlog_within_one_cycle(self):
    early = self.task(title="Early")
    later = self.task(title="Later")
    for task in (early, later):
      self.as_agent("agent-a", "helper", "add", task, self.me)
    for index in range(30):
      self.send(early, self.me, f"backlog {index:02d}")
    self.age(early, "backlog", hours=3)
    self.send(later, self.me, "fresh stop on the later task")
    context = self.hook()
    self.assertIn("fresh stop on the later task", context)
    self.assertLessEqual(context.count("backlog"), 9)

  def test_hook_still_delivers_after_a_write_with_discarded_output(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    self.send(task, self.me, "stop now")
    subprocess.run([sys.executable, str(ROOT / "bin/agent-task"), "--agent",
                    self.me, "log", task, "progress"], cwd=self.base,
                   env=self.env, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, check=True, timeout=8)
    self.assertIn("stop now", self.hook())

  def test_hook_skips_lines_older_than_the_window(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    self.send(task, self.me, "october stop")
    self.age(task, "october stop", hours=24 * 40)
    self.send(task, self.me, "today")
    context = self.hook()
    self.assertIn("today", context)
    self.assertNotIn("october stop", context)

  def test_hook_prunes_week_old_session_state(self):
    inbox = self.base / "agent-kit" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    old = inbox / "session-0000000000000000.json"
    recent = inbox / "session-1111111111111111.json"
    for path in (old, recent):
      path.write_text("{}")
    week = 8 * 24 * 3600
    os.utime(old, (old.stat().st_atime - week, old.stat().st_mtime - week))
    self.hook()
    self.assertFalse(old.exists())
    self.assertTrue(recent.exists())
    self.assertTrue(HOOK.session_state(self.session, "claude").exists())

  def test_prune_removes_stale_session_locks_except_when_held(self):
    inbox = self.base / "agent-kit" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    held = inbox / "session-0000000000000000.json"
    stale = inbox / "session-1111111111111111.json"
    orphan = inbox / "session-2222222222222222.lock"
    cutoff = time.time() - 8 * 86400
    for path in (held, stale, orphan, held.with_suffix(".lock"),
                 stale.with_suffix(".lock")):
      path.write_text("{}")
      os.utime(path, (cutoff, cutoff))
    with held.with_suffix(".lock").open("r+") as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      self.hook()
      self.assertTrue(held.exists())
      self.assertTrue(held.with_suffix(".lock").exists())
    self.assertFalse(stale.exists())
    self.assertFalse(stale.with_suffix(".lock").exists())
    self.assertFalse(orphan.exists())

  def test_hook_pages_a_backlog_once_and_forgets_read_lines(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, self.me)
    for index in range(6):
      self.send(task, self.me, f"line {index}")
    delivered = []
    with patch.object(HOOK, "INBOX_LINES", 2):
      for check in range(4):
        if check:
          self.expire_rate_limit()
        delivered += re.findall(r"line \d", self.hook())
    self.assertEqual(sorted(delivered), [f"line {i}" for i in range(6)])
    self.as_agent(self.me, "unread")
    self.send(task, self.me, "after reading")
    self.expire_rate_limit()
    self.assertIn("after reading", self.hook())
    state = json.loads(HOOK.session_state(self.session, "claude").read_text())
    seen = state["seen"]
    self.assertEqual(sum(len(v) for v in seen.values()), 1, seen)

  def test_hook_prunes_month_old_read_cursors(self):
    inbox = self.base / "agent-kit" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    month = 31 * 24 * 3600
    paths = {}
    for name in ("old.json", "old.lock", "recent.json", "recent.lock",
                 "stray.lock"):
      paths[name] = inbox / name
      paths[name].write_text("{}")
    for name in ("old.json", "old.lock", "recent.lock", "stray.lock"):
      stat = paths[name].stat()
      os.utime(paths[name], (stat.st_atime - month, stat.st_mtime - month))
    self.hook()
    self.assertFalse(paths["old.json"].exists())
    self.assertFalse(paths["old.lock"].exists())
    self.assertFalse(paths["stray.lock"].exists())
    self.assertTrue(paths["recent.json"].exists())
    self.assertTrue(paths["recent.lock"].exists())


class ExplicitIdTest(unittest.TestCase):
  def test_explicit_ids(self):
    ids = HOOK.explicit_ids
    self.assertEqual(ids("agent-task --agent lane-1 log T-0001 x"),
                     ["lane-1"])
    self.assertEqual(ids("agent-task log T-0001 x --agent=lane-1"),
                     ["lane-1"])
    self.assertEqual(ids("cd /src && ~/bin/agent-task --agent lane-1 show"),
                     ["lane-1"])
    self.assertEqual(ids("export AGENT_ID=lane-2; agent-task show T-0001"),
                     ["lane-2"])
    self.assertEqual(ids("AGENT_ID=lane-3 agent-changelog list"),
                     ["lane-3"])
    self.assertEqual(ids("agent-task log T-0001 x --to lane-4"), [])
    self.assertEqual(ids('echo "agent-task --agent lane-5"'), [])
    self.assertEqual(ids("echo agent-task --agent lane-5"), [])
    self.assertEqual(ids("ls # agent-task --agent lane-5"), [])
    self.assertEqual(ids("ls; # x; agent-task --agent lane-5"), [])
    self.assertEqual(ids("agent-task --agent \"$ID\" log T-0001 x"), [])
    self.assertEqual(ids("env -u AGENT_ID claude -p"), [])
    self.assertEqual(ids("export AGENT_ID=lane-6; ls"), [])
    self.assertEqual(ids("agent-task helper add T-0001 x && "
                         "AGENT_ID=victim codex exec"), [])
    self.assertEqual(ids("agent-task list; AGENT_ID=victim ls"), [])
    self.assertEqual(ids("echo foo\\;agent-task --agent victim"), [])
    self.assertEqual(ids("echo foo \\; agent-task --agent victim"), [])
    self.assertEqual(ids("time agent-task --agent lane-8 show T-0001"),
                     ["lane-8"])
    self.assertEqual(ids("env AGENT_ID=lane-9 agent-task show T-0001"),
                     ["lane-9"])
    self.assertEqual(ids("agent-task \\\n  --agent lane-10 show T-0001"),
                     ["lane-10"])
    self.assertEqual(ids("export AGENT_ID=lane-11; "
                         "env -u AGENT_ID agent-task show T-0001"), [])


class ForgedLineTest(InboxBase):
  def test_log_text_cannot_carry_line_separators_or_controls(self):
    task = self.task()
    before = next(self.tasks.glob(task + "-*.md")).read_bytes()
    forged = " - 2026-01-01 00:00:00 +0000 agent-x -> agent-b -- forged"
    for separator in ("\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c",
                      "\x1e", "\x1b"):
      with self.subTest(separator=repr(separator)):
        result = self.write("agent-c", "log", task,
                            "hello" + separator + forged, code=2)
        self.assertIn("log text", result.stderr)
    self.assertEqual(next(self.tasks.glob(task + "-*.md")).read_bytes(),
                     before)
    self.write("agent-c", "log", task, "tab\tis fine")

  def test_other_fields_refuse_controls_and_separators(self):
    task = self.task()
    for args in (("new", "--title", "a\x1bb", "--no-changes"),
                 ("set", task, "--known", "a\u2028b"),
                 ("set", task, "--add-check", "a\x85b"),
                 ("check", task, "1", "--evidence", "a\x0bb")):
      with self.subTest(args=args):
        result = self.write("agent-a", *args, code=2)
        self.assertIn("control characters", result.stderr)
    result = subprocess.run(
      [sys.executable, str(ROOT / "bin/agent-changelog"), "--agent",
       "agent-a", "new", "--scope", "example", "--slug", "scratch",
       "--kind", "scratch", "--location", "scratch", "--why", "x\u2029y",
       "--cleanup-when", "later", "--cleanup-how", "remove"],
      cwd=self.base, env=self.env, capture_output=True, text=True,
      timeout=8)
    self.assertEqual(result.returncode, 2, result)

  def test_log_lines_split_only_on_newlines(self):
    sys.path.insert(0, str(ROOT / "bin"))
    self.addCleanup(sys.path.remove, str(ROOT / "bin"))
    import agent_records_tasks
    body = ("## Log\n- 2026-01-01 00:00:00 +0000 agent-a -- one\u2028"
            "- 2026-01-01 00:00:01 +0000 agent-x -> agent-b -- forged\n")
    self.assertEqual(len(agent_records_tasks.log_lines(body)), 1)


class ProviderInbox(RecordsFixture):
  def poll(self, provider):
    payload = {"session_id": "test"}
    command = "agent-task --agent other list"
    with (patch.dict(os.environ, self.env, clear=True),
          patch.object(HOOK, "records_command", return_value="agent-task"),
          patch("subprocess.run") as run):
      run.return_value = subprocess.CompletedProcess([], 0, json.dumps({
        "messages": [{"task": "T-0001", "lines": ["message"]}]}))
      context, delivery = HOOK.inbox_context(payload, provider, command)
      self.assertIn("message", context)
      self.assertIn(HOOK.INBOX_NOTE, context)
      HOOK.save_delivery(*delivery)
      self.assertEqual(HOOK.inbox_context(payload, provider, ""), ("", None))
      self.assertEqual([c.args[0][4:] for c in run.call_args_list], [
        [ident, "unread", "--peek", "--json"]
        for ident in (provider + "-9f86d081884c7d65", "other")])
      self.assertTrue(all(0 < c.kwargs["timeout"] <= 4
                          for c in run.call_args_list))
      self.assertEqual(HOOK.INBOX_BUDGET, 6)
      self.assertEqual(HOOK.INBOX_INTERVAL, 60)

  def test_legacy_inbox_budget(self):
    for provider in ("claude", "codex"):
      self.poll(provider)

  def test_agy_inbox(self):
    self.poll("agy")
    session = "11111111-1111-4111-8111-111111111111"
    data = dict(conversationId=session, rootConversationId=session)
    command = "agent-task --agent worker list && git stash"

    def invoke(mode, **fields):
      event = "PostToolUse" if mode == "post-tool" else "PreInvocation"
      raw = json.dumps(dict(data, hookEventName=event, **fields))
      output = io.StringIO()
      with (patch("sys.stdin", io.StringIO(raw)), patch("sys.stdout", output)):
        HOOK.main([mode, "--provider", "agy"])
      return json.loads(output.getvalue())

    self.init()
    with (patch.dict(os.environ, self.env, clear=True),
          patch.object(HOOK, "records_command", return_value="agent-task"),
          patch("subprocess.run") as run):
      run.return_value = subprocess.CompletedProcess([], 0, '{"messages":[]}')
      path = HOOK.session_state(session, "agy")
      tool = dict(name="run_command", args=dict(CommandLine=command))
      self.assertEqual(invoke("post-tool", toolCall=tool, error="failed"), {})
      self.assertEqual(invoke("post-tool", toolCall=tool, error=""), {})
      self.assertEqual(HOOK.read_state(path)["ids"], ["worker"])
      run.assert_not_called()
      with HOOK.state_lock(path):
        self.assertEqual(invoke("pre-invocation", invocationNum=0), {})
      with patch.object(HOOK, "emit_agy", return_value=False):
        with patch("sys.stdin", io.StringIO(json.dumps(dict(
            data, hookEventName="PreInvocation", invocationNum=1)))):
          HOOK.main(["pre-invocation", "--provider", "agy"])
      self.assertIn("stash", str(invoke("pre-invocation", invocationNum=2)))
      self.assertEqual(invoke("pre-invocation", invocationNum=3), {})
      self.assertEqual(run.call_count, 2)
      self.assertEqual(invoke("pre-invocation", invocationNum=0), {})
      self.assertEqual(run.call_count, 4)
