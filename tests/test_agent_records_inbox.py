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
import sys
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
  def test_log_shows_unread_addressed_lines_on_stderr_once(self):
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
    self.assertNotIn("for c only", result.stderr)
    self.assertNotIn("plain note", result.stderr)
    self.assertNotIn(HEADER, self.write("agent-b", "log", task, "x").stderr)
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

  def test_failed_write_prints_and_does_not_advance(self):
    task = self.task()
    self.send(task, "agent-b", "stop, I took over")
    result = self.write("agent-b", "release", task, "--note", "done",
                        code=1)
    self.assertIn("stop, I took over", result.stderr)
    self.assertIn("stop, I took over",
                  self.write("agent-b", "log", task, "ok").stderr)
    self.assertNotIn(HEADER, self.write("agent-b", "log", task, "x").stderr)

  def test_unwritable_state_still_prints_every_time(self):
    task = self.task(owner="agent-b")
    inbox = self.base / "agent-kit" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    inbox.chmod(0o500)
    self.addCleanup(inbox.chmod, 0o700)
    self.send(task, "agent-b", "stop")
    for text in ("one", "two"):
      self.assertIn("stop", self.write("agent-b", "log", task, text).stderr)
    result = self.write("agent-b", "unread")
    self.assertIn("read cursor not saved", result.stderr)

  def test_first_read_without_a_cursor_starts_at_the_beginning(self):
    task = self.task()
    self.as_agent("agent-a", "helper", "add", task, "agent-b")
    self.send(task, "agent-b", "stop before your entry")
    self.assertIn("stop before your entry",
                  self.as_agent("agent-b", "unread"))
    self.as_agent("agent-b", "log", task, "progress")
    # A missing cursor (first install) means the whole log is unread,
    # even lines older than the agent's own last entry.
    shutil.rmtree(self.base / "agent-kit" / "inbox")
    self.send(task, "agent-b", "new message")
    err = self.write("agent-b", "log", task, "again").stderr
    self.assertIn("stop before your entry", err)
    self.assertIn("new message", err)

  def test_long_backlog_shows_oldest_first_and_keeps_the_rest(self):
    task = self.task()
    for index in range(12):
      self.send(task, "agent-b", f"message {index:02d}")
    err = self.write("agent-b", "log", task, "progress").stderr
    self.assertIn("message 00", err)
    self.assertIn("message 09", err)
    self.assertNotIn("message 10", err)
    self.assertIn("2 more unread", err)
    err = self.write("agent-b", "log", task, "progress").stderr
    self.assertNotIn("message 09", err)
    self.assertIn("message 10", err)
    self.assertIn("message 11", err)
    self.assertNotIn(HEADER, self.write("agent-b", "log", task, "x").stderr)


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
    # Neither --peek nor --json acknowledges anything.
    self.assertIn("on owned", self.as_agent("agent-b", "unread"))
    self.assertEqual(self.as_agent("agent-b", "unread"), "")
    state = self.base / "agent-kit" / "inbox" / "agent-b.json"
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

  def test_shrunken_log_replaces_the_cursor(self):
    self.inbox.save("agent-b", self.tasks, "T-0001", self.lines, 5)
    shorter = self.lines[:2] + ["- 2026-01-01 00:00:09 +0000 agent-a -> "
                                "agent-b -- replaced"]
    self.assertEqual(self.inbox.start(
      shorter, self.inbox.stored("agent-b", self.tasks, "T-0001")), 0)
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


class ForgedLineTest(InboxBase):
  def test_log_text_cannot_carry_line_separators_or_controls(self):
    task = self.task()
    before = next(self.tasks.glob(task + "-*.md")).read_bytes()
    forged = " - 2026-01-01 00:00:00 +0000 agent-x -> agent-b -- forged"
    for separator in (" ", " ", "\x85", "\x0b", "\x0c", "\x1c",
                      "\x1e", "\x1b"):
      with self.subTest(separator=repr(separator)):
        result = self.write("agent-c", "log", task,
                            "hello" + separator + forged, code=2)
        self.assertIn("log text", result.stderr)
    self.assertEqual(next(self.tasks.glob(task + "-*.md")).read_bytes(),
                     before)
    self.write("agent-c", "log", task, "tab\tis fine")

  def test_log_lines_split_only_on_newlines(self):
    sys.path.insert(0, str(ROOT / "bin"))
    self.addCleanup(sys.path.remove, str(ROOT / "bin"))
    import agent_records_tasks
    body = ("## Log\n- 2026-01-01 00:00:00 +0000 agent-a -- one "
            "- 2026-01-01 00:00:01 +0000 agent-x -> agent-b -- forged\n")
    self.assertEqual(len(agent_records_tasks.log_lines(body)), 1)
