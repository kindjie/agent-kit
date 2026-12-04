"""Unread addressed task messages: shown to their recipient once."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import unittest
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

  def send(self, task, to, text, sender="agent-a"):
    return self.as_agent(sender, "log", task, text, "--to", to)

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
  def test_log_shows_unread_addressed_lines_once(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, "agent-b")
    self.as_agent("agent-b", "log", task, "starting")
    self.send(task, "agent-b", "stop and merge main")
    self.send(task, "agent-c", "for c only")
    self.as_agent("agent-a", "log", task, "plain note")
    self.send(task, "all", "everyone pause")
    out = self.as_agent("agent-b", "log", task, "progress")
    self.assertIn(HEADER, out)
    self.assertIn("stop and merge main", out)
    self.assertIn("everyone pause", out)
    self.assertNotIn("for c only", out)
    self.assertNotIn("plain note", out)
    self.assertEqual(self.as_agent("agent-b", "log", task, "again"), "")
    # The sender's own broadcast is not unread mail for the sender.
    self.assertNotIn("everyone pause",
                     self.as_agent("agent-a", "log", task, "next"))

  def test_other_writes_deliver_and_others_messages_stay_hidden(self):
    task = self.task()
    self.send(task, "agent-b", "for b only")
    self.send(task, "agent-c", "for c")
    out = self.as_agent("agent-c", "log", task, "hello")
    self.assertIn("for c", out)
    self.assertNotIn("for b only", out)
    self.send(task, "agent-a", "owner note", sender="agent-c")
    out = self.as_agent("agent-a", "set", task, "--known", "fact")
    self.assertIn("owner note", out)
    self.assertNotIn("for b only", out)

  def test_quiet_without_messages(self):
    task = self.task()
    self.assertEqual(self.as_agent("agent-a", "log", task, "note"), "")
    self.assertEqual(self.as_agent("agent-b", "log", task, "note"), "")

  def test_first_read_starts_after_own_last_entry(self):
    task = self.task()
    self.send(task, "agent-b", "old message")
    self.as_agent("agent-b", "log", task, "read it")
    shutil.rmtree(self.base / "agent-kit" / "inbox")
    self.send(task, "agent-b", "new message")
    out = self.as_agent("agent-b", "log", task, "progress")
    self.assertIn("new message", out)
    self.assertNotIn("old message", out)

  def test_long_backlog_shows_the_newest_lines_and_a_pointer(self):
    task = self.task()
    for index in range(12):
      self.send(task, "agent-b", f"message {index:02d}")
    out = self.as_agent("agent-b", "log", task, "progress")
    self.assertIn("message 11", out)
    self.assertNotIn("message 00", out)
    self.assertIn("4 earlier", out)
    self.assertIn("agent-task show " + task, out)


class ReadCursorTest(InboxBase):
  def test_show_marks_read_only_when_it_printed_the_unread_lines(self):
    task = self.task()
    self.send(task, "agent-b", "first")
    self.run_cmd("agent-task", "--agent", "agent-b", "show", task, "--full")
    self.assertEqual(self.as_agent("agent-b", "log", task, "x"), "")
    self.send(task, "agent-b", "second")
    for index in range(6):
      self.as_agent("agent-a", "log", task, f"filler {index}")
    self.run_cmd("agent-task", "--agent", "agent-b", "show", task,
                 "--tail", "2")
    self.assertIn("second", self.as_agent("agent-b", "log", task, "y"))

  def test_show_marks_read_for_the_agent_id_variable(self):
    task = self.task()
    self.send(task, "agent-b", "first")
    self.run_cmd("agent-task", "show", task,
                 env=dict(self.env, AGENT_ID="agent-b"))
    self.assertEqual(self.as_agent("agent-b", "log", task, "x"), "")

  def test_show_without_identity_marks_nothing(self):
    task = self.task()
    self.send(task, "agent-b", "first")
    self.run_cmd("agent-task", "show", task, "--full")
    self.assertIn("first", self.as_agent("agent-b", "log", task, "x"))

  def test_watch_for_self_marks_read(self):
    task = self.task()
    show = self.run_cmd("agent-task", "show", task)
    after = show.rsplit("cursor: ", 1)[1].strip()
    self.send(task, "agent-b", "wake up")
    env = dict(self.env, AGENT_ID="agent-b")
    out = self.run_cmd("agent-task", "watch", task, "--for", "agent-b",
                       "--after", after, "--until", "message",
                       "--timeout", "5", env=env)
    self.assertIn("wake up", out)
    self.assertEqual(self.as_agent("agent-b", "log", task, "x"), "")

  def test_watch_for_someone_else_marks_nothing(self):
    task = self.task()
    show = self.run_cmd("agent-task", "show", task)
    after = show.rsplit("cursor: ", 1)[1].strip()
    self.send(task, "agent-b", "wake up")
    env = dict(self.env, AGENT_ID="agent-c")
    self.run_cmd("agent-task", "watch", task, "--for", "agent-b",
                 "--after", after, "--until", "message", "--timeout", "5",
                 env=env)
    self.assertIn("wake up", self.as_agent("agent-b", "log", task, "x"))

  def test_unread_covers_held_and_helped_tasks_and_advances(self):
    owned = self.task(owner="agent-b", title="Owned")
    helped = self.task(title="Helped")
    other = self.task(title="Other")
    self.as_agent("agent-a", "helper", "add", helped, "agent-b")
    self.send(owned, "agent-b", "on owned")
    self.send(helped, "agent-b", "on helped")
    self.send(other, "agent-b", "on other")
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
    self.assertEqual(self.as_agent("agent-b", "unread"), "")
    state = self.base / "agent-kit" / "inbox" / "agent-b.json"
    self.assertTrue(state.is_file())
    self.assertEqual(state.stat().st_mode & 0o777, 0o600)

  def test_unread_needs_an_identity(self):
    err = subprocess.run(
      ["python3", str(ROOT / "bin/agent-task"), "unread"], env=self.env,
      cwd=self.base, capture_output=True, text=True, timeout=8)
    self.assertEqual(err.returncode, 2, err)
    self.assertIn("--agent", err.stderr)

  def test_unread_refuses_mid_recovery(self):
    task = self.task(owner="agent-b")
    self.send(task, "agent-b", "hello")
    self.pending_journal(task)
    self.as_agent("agent-b", "unread", code=5)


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
