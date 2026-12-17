"""agent-records-hook: reminders after state-creating commands, and a
session-start summary of the agent's records."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "bin/agent-records-hook"
LOADER = importlib.machinery.SourceFileLoader("agent_records_hook",
                                             str(SCRIPT))
SPEC = importlib.util.spec_from_loader("agent_records_hook", LOADER)
HOOK = importlib.util.module_from_spec(SPEC)
LOADER.exec_module(HOOK)


class ReminderTests(unittest.TestCase):
  def kinds(self, command):
    return [kind for kind, _ in HOOK.reminders(command)]

  def test_state_creating_commands(self):
    for command, kind in (
        ("git worktree add -b fix ../app-fix origin/main", "worktree"),
        ("cd ~/git/app && git -C x worktree add ../y", "worktree"),
        ("git stash", "stash"), ("git stash push -m wip", "stash"),
        ("git checkout -b topic", "branch"), ("git switch -c topic", "branch"),
        ("git branch keep-this origin/main", "branch"),
        ("brew install ripgrep", "tool"), ("pipx install black", "tool"),
        ("npm install -g typescript", "tool"),
        ("uv tool install ruff", "tool"),
        ("launchctl bootstrap gui/501 x.plist", "service"),
        ("systemctl --user enable --now foo", "service"),
        ("docker run -d --name db postgres", "service")):
      self.assertEqual(self.kinds(command), [kind], command)

  def test_reading_and_cleaning_up_is_quiet(self):
    for command in ("git worktree list", "git worktree remove ../y",
                    "git stash list", "git stash pop", "git stash drop",
                    "git branch -d topic", "git branch --show-current",
                    "git branch", "git checkout main", "brew list",
                    "pip install -r requirements.txt", "npm install",
                    "docker run --rm alpine true", "echo git worktree add"):
      self.assertEqual(self.kinds(command), [], command)

  def test_shell_wrappers_inspect_inner_command_only(self):
    self.assertEqual(self.kinds("bash -lc 'git stash'"), ["stash"])
    self.assertEqual(self.kinds('sh -c "git worktree add ../x"'),
                     ["worktree"])
    self.assertEqual(self.kinds('echo "git stash"'), [])
    self.assertEqual(self.kinds("printf '%s' 'git stash'"), [])

  def test_shell_wrapper_prefixes_and_options(self):
    for command in (
        "env X=1 bash -c 'git stash'",
        "env bash -c 'git stash'",
        "env -i X=1 bash -c 'git stash'",
        "sudo -u x bash -c 'git stash'",
        "sudo -g staff -E bash -c 'git stash'",
        "nohup sh -c 'git stash'",
        "time bash -c 'git stash'",
        "command bash -c 'git stash'",
        "nice -n 5 bash -c 'git stash'",
        "xargs sh -c 'git stash'",
        "bash --norc -c 'git stash'",
        "bash --rcfile x -c 'git stash'"):
      with self.subTest(command=command):
        self.assertEqual(self.kinds(command), ["stash"])
    self.assertEqual(self.kinds("bash --rcfile c git stash"), [])
    self.assertEqual(self.kinds("bash --norc 'git stash'"), [])

  def test_nested_shell_wrappers(self):
    self.assertEqual(self.kinds("bash -c 'bash -c \"git stash\"'"),
                     ["stash"])

  def test_heredoc_edge_forms(self):
    # Space after <<, data bodies stay quiet.
    self.assertEqual(self.kinds("cat << EOF\ngit stash\nEOF"), [])
    self.assertEqual(self.kinds("cat <<- 'EOF'\n\tgit stash\n\tEOF"), [])
    # A herestring is not a heredoc; the next line is a real command.
    self.assertEqual(self.kinds("cat <<<EOF\ngit stash"), ["stash"])
    # << inside quotes starts nothing.
    self.assertEqual(self.kinds("echo 'a <<EOF'\ngit stash"), ["stash"])
    # A heredoc fed to a shell is commands, not data.
    for shell in ("bash -s", "sh", "/bin/zsh", "dash -e", "sudo bash",
                  "env X=1 sh"):
      with self.subTest(shell=shell):
        self.assertEqual(
          self.kinds(shell + " <<EOF\ngit stash\nEOF"), ["stash"])

  def test_command_prefixes_before_direct_commands(self):
    for command in ("env FOO=1 git stash", "env -i git stash",
                    "nohup git stash", "sudo -u bob git stash",
                    "sudo -E git stash", "time git stash",
                    "command git stash", "nice -n 5 git stash"):
      with self.subTest(command=command):
        self.assertEqual(self.kinds(command), ["stash"])
    self.assertEqual(self.kinds("env echo git stash"), [])

  def test_prefix_matching_stays_fast(self):
    import time
    for command in ("sudo -a " * 40 + "x", "sudo -u sudo " * 40 + "x",
                    "env -u env " * 40 + "x", "nice -n nice " * 40 + "x"):
      start = time.monotonic()
      self.kinds(command)
      self.assertLess(time.monotonic() - start, 0.5, command[:30])

  def test_more_prefix_and_shell_heredoc_forms(self):
    for command in ("env -u X git stash", "nice -5 git stash",
                    "echo | xargs git stash", "sudo -u bob -E git stash",
                    "cat <<EOF | bash\ngit stash\nEOF",
                    "cat <<EOF | sudo sh -s\ngit stash\nEOF"):
      with self.subTest(command=command):
        self.assertEqual(self.kinds(command), ["stash"])
    self.assertEqual(self.kinds("cat <<EOF | grep x\ngit stash\nEOF"), [])

  def test_heredoc_bodies_are_data(self):
    for command in (
        "cat <<EOF\ngit stash\nEOF",
        "cat <<'EOF'\ngit stash\nEOF",
        "cat <<-EOF\n\tgit stash\n\tEOF"):
      with self.subTest(command=command):
        self.assertEqual(self.kinds(command), [])
    self.assertEqual(self.kinds("cat <<EOF\ngit stash\nEOF\ngit stash"),
                     ["stash"])
    self.assertEqual(self.kinds("cat <<EOF\ngit stash"), [])

  def test_command_is_found_in_either_tool_shape(self):
    self.assertEqual(HOOK.command_of({"command": "git stash"}), "git stash")
    self.assertEqual(HOOK.command_of({"command": ["bash", "-lc",
                                                   "git stash"]}),
                     "bash -lc 'git stash'")
    self.assertEqual(HOOK.command_of({"cmd": "git stash"}), "git stash")
    script = 'await tools.exec_command({cmd:"git worktree add ../x"})'
    self.assertIn("worktree add", HOOK.command_of({"input": script}))

  def test_codex_command_with_escaped_quote(self):
    script = 'await tools.exec_command({cmd:"git -C \\"repo\\" stash"})'
    self.assertEqual(HOOK.command_of({"input": script}),
                     'git -C "repo" stash')
    self.assertEqual(self.kinds(HOOK.command_of({"input": script})),
                     ["stash"])
    structured = json.dumps({"cmd": 'git -C "repo" stash'})
    self.assertEqual(HOOK.command_of({"input": structured}),
                     'git -C "repo" stash')


class HookTests(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.config = Path(self.tmp.name)
    (self.config / "agent-kit").mkdir()
    (self.config / "agent-kit/records.json").write_text("{}")
    self.env = patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name})
    self.env.start()
    for name in ("AGENT_TASKS_DIR", "AGENT_CHANGELOG_DIR"):
      os.environ.pop(name, None)

  def tearDown(self):
    self.env.stop()
    self.tmp.cleanup()

  def run_hook(self, mode, payload, provider="claude"):
    out = io.StringIO()
    with patch.object(HOOK.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(HOOK.sys, "stdout", out):
      code = HOOK.main([mode, "--provider", provider])
    return code, out.getvalue()

  def test_post_tool_adds_context_once_per_command(self):
    code, out = self.run_hook("post-tool", {
      "hook_event_name": "PostToolUse", "tool_name": "Bash",
      "tool_input": {"command": "git worktree add ../x && git stash"}})
    self.assertEqual(code, 0)
    context = json.loads(out)["hookSpecificOutput"]
    self.assertEqual(context["hookEventName"], "PostToolUse")
    self.assertIn("agent-changelog new --kind worktree",
                  context["additionalContext"])
    self.assertIn("--kind stash", context["additionalContext"])

  def test_silent_without_records_or_on_bad_input(self):
    (self.config / "agent-kit/records.json").unlink()
    self.assertEqual(self.run_hook("post-tool", {
      "tool_input": {"command": "git stash"}}), (0, ""))
    (self.config / "agent-kit/records.json").write_text("{}")
    out = io.StringIO()
    with patch.object(HOOK.sys, "stdin", io.StringIO("not json")), \
         patch.object(HOOK.sys, "stdout", out):
      self.assertEqual(HOOK.main(["post-tool"]), 0)
    self.assertEqual(out.getvalue(), "")

  def test_session_start_summarises_the_agents_records(self):
    session = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000"
    me = HOOK.records_id("claude", session)
    listing = {"tasks": [
      {"id": "T-0001", "title": "Mine", "status": "in-progress",
       "owner": me, "helpers": ""},
      {"id": "T-0002", "title": "Open here", "status": "open",
       "owner": "none", "helpers": ""}]}
    entries = {"records": [{"path": "entries/a.md", "fields": {
      "kind": "worktree", "why": "Kept for review"}}]}

    def fake(args, **kwargs):
      here = "--here" in args
      if args[1:2] == ["list"] or "list" in args:
        body = entries if "agent-changelog" in args[0] else (
          {"tasks": listing["tasks"][1:]} if here else listing)
        return subprocess.CompletedProcess(args, 0, json.dumps(body), "")
      return subprocess.CompletedProcess(args, 1, "", "")
    with patch.object(HOOK.shutil, "which", side_effect=lambda n: n), \
         patch.object(HOOK.subprocess, "run", side_effect=fake):
      code, out = self.run_hook("session-start", {
        "hook_event_name": "SessionStart", "session_id": session,
        "cwd": "/src/app", "source": "startup"})
    self.assertEqual(code, 0)
    text = json.loads(out)["hookSpecificOutput"]["additionalContext"]
    self.assertIn(f"Your agent ID is {me}", text)
    self.assertIn("T-0001 Mine (in-progress)", text)
    self.assertIn("T-0002 Open here", text)
    self.assertIn("entries/a.md: Kept for review", text)
    self.assertIn("agent-records skill", text)


class ReturnStatusTests(unittest.TestCase):
  SESSION = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0001"

  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    (root / "agent-kit").mkdir()
    self.records = root / "agent-kit/records.json"
    self.records.write_text(json.dumps(
      {"return_status": {"after_minutes": 60}}))
    self.transcript = root / "session.jsonl"
    self.env = patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name,
                                       "XDG_STATE_HOME": self.tmp.name})
    self.env.start()
    for name in ("AGENT_TASKS_DIR", "AGENT_CHANGELOG_DIR", "AGENT_KIT_HOOKS",
                 "ANTIGRAVITY_CONVERSATION_ID"):
      os.environ.pop(name, None)
    self.tasks = []
    self.calls = []

  def tearDown(self):
    self.env.stop()
    self.tmp.cleanup()

  def write(self, *entries, padding=0):
    with self.transcript.open("w") as stream:
      for entry in entries:
        stream.write(json.dumps(entry) + "\n")
      if padding:
        stream.write(json.dumps({"type": "assistant",
                                 "pad": "x" * padding}) + "\n")

  @staticmethod
  def user(minutes_ago, kind="human", **extra):
    stamp = datetime.fromtimestamp(time.time() - minutes_ago * 60,
                                   timezone.utc)
    return {"type": "user", "origin": {"kind": kind},
            "timestamp": stamp.isoformat().replace("+00:00", "Z"),
            "message": {"content": "hi"}} | extra

  def fake(self, args, **kwargs):
    self.calls.append(args)
    return subprocess.CompletedProcess(args, 0,
                                       json.dumps({"tasks": self.tasks}), "")

  def context(self, provider="claude", **payload):
    payload = {"session_id": self.SESSION, "prompt": "hello",
               "transcript_path": str(self.transcript)} | payload
    with patch.object(HOOK.shutil, "which", side_effect=lambda n: n), \
         patch.object(HOOK.subprocess, "run", side_effect=self.fake):
      return HOOK.return_context(payload, provider)

  @staticmethod
  def expires(hours):
    return datetime.fromtimestamp(time.time() + hours * 3600).astimezone(
      ).strftime("%Y-%m-%d %H:%M:%S %z")

  def own(self, provider="claude", status="in-progress", **task):
    self.tasks.append({"id": "T-0007", "title": "Port the parser",
                       "status": status,
                       "owner": HOOK.records_id(provider, self.SESSION),
                       "helpers": "", "expires": self.expires(24 * 30)}
                      | task)

  def test_last_typed_prompt_skips_automatic_and_sidechain_turns(self):
    self.write(self.user(150), self.user(90),
               self.user(5, kind="task-notification"),
               self.user(3, kind="peer"),
               self.user(2, isSidechain=True), padding=3 << 20)
    stamp = HOOK.last_human_prompt(str(self.transcript))
    self.assertAlmostEqual(time.time() - stamp, 90 * 60, delta=5)
    self.assertIsNone(HOOK.last_human_prompt("relative.jsonl"))
    self.assertIsNone(HOOK.last_human_prompt(str(self.transcript) + ".none"))

  def test_scan_stops_at_its_limit(self):
    self.write(self.user(120), padding=2 << 20)
    with patch.object(HOOK, "TRANSCRIPT_SCAN", 1 << 20):
      self.assertIsNone(HOOK.last_human_prompt(str(self.transcript)))

  def long_prompt(self, minutes_ago, size, **extra):
    """A typed prompt in Claude Code's key order: origin after the text."""
    entry = self.user(minutes_ago)
    return {"type": "user", "message": {"content": "h" * size},
            "timestamp": entry["timestamp"], "origin": entry["origin"]} | extra

  def test_overlong_lines_that_could_be_prompts_leave_the_gap_unknown(self):
    quoted = json.dumps(self.user(1))  # escaped inside a string: not a key
    with self.transcript.open("w") as stream:
      stream.write(json.dumps(self.user(200)) + "\n")
      stream.write(json.dumps({"type": "user", "message": {
        "content": "x" * (9 << 20) + quoted}}) + "\n")
      stream.write("not json \"origin\" \"human\"\n")
    with patch.object(HOOK, "TRANSCRIPT_LINE", 3 << 20):
      stamp = HOOK.last_human_prompt(str(self.transcript))
    self.assertAlmostEqual(time.time() - stamp, 200 * 60, delta=5)
    # A long typed prompt, a sidechain one, or a nested origin key cannot
    # be told apart without parsing the line, so none of them is measured.
    for entry in (self.long_prompt(150, 5 << 20),
                  self.long_prompt(150, 5 << 20, isSidechain=True),
                  {"type": "assistant", "message": {
                    "content": "x" * (5 << 20),
                    "input": {"timestamp": self.user(300)["timestamp"],
                              "origin": {"kind": "human"}}}}):
      self.write(self.user(200), entry)
      with patch.object(HOOK, "TRANSCRIPT_LINE", 3 << 20):
        self.assertIsNone(HOOK.last_human_prompt(str(self.transcript)))
    with self.transcript.open("a") as stream:
      stream.write(json.dumps(self.user(70)) + "\n")
    with patch.object(HOOK, "TRANSCRIPT_LINE", 3 << 20):
      stamp = HOOK.last_human_prompt(str(self.transcript))
    self.assertAlmostEqual(time.time() - stamp, 70 * 60, delta=5)

  def test_a_recent_long_prompt_is_not_an_absence(self):
    self.own()
    self.write(self.user(125))
    with self.transcript.open("a") as stream:
      stream.write(json.dumps(self.long_prompt(2, 5 << 20)) + "\n")
    self.assertEqual(self.context(), "")

  def test_expired_claims_and_lookalike_helpers_do_not_count(self):
    self.write(self.user(120))
    self.own(expires=self.expires(-1))
    self.own(expires="")
    self.tasks.append({"id": "T-0009", "title": "Other", "owner": "x",
                       "status": "in-progress", "helpers": "lane-10",
                       "expires": self.expires(5)})
    HOOK.write_state(HOOK.session_state(self.SESSION, "claude"),
                     {"ids": ["lane-1"]})
    self.assertEqual(self.context(), "")
    self.tasks[2]["helpers"] = "lane-10, lane-1"
    self.assertIn("T-0009 Other", self.context())

  def test_claude_owner_back_after_the_threshold(self):
    self.own()
    self.write(self.user(125), self.user(1, kind="task-notification"))
    text = self.context()
    self.assertIn("previous prompt here was 2h 05m ago", text)
    self.assertIn("T-0007 Port the parser (in-progress)", text)
    self.assertIn("greeting you or asking for an update", text)
    self.assertIn("Returning owner", text)
    self.assertEqual(self.calls, [
      ["agent-task", "--wait", "2", "list", "--json"]])

  def test_claude_stays_quiet(self):
    self.own()
    self.write(self.user(30))
    self.assertEqual(self.context(), "")  # not away long enough
    self.write(self.user(120))
    for prompt in ("<task-notification>\n<task-id>x</task-id>",
                   '  <cross-session-message from="uds:/tmp/x">'):
      self.assertEqual(self.context(prompt=prompt), "")
    self.assertEqual(self.context(agent_id="sub"), "")
    self.write(self.user(120, kind="task-notification"))
    self.assertEqual(self.context(), "")  # no typed prompt to measure from
    self.assertEqual(self.calls, [])
    self.write(self.user(120))
    self.tasks[0]["status"] = "done"
    self.assertEqual(self.context(), "")  # nothing held

  def test_off_unless_configured(self):
    self.own()
    self.write(self.user(600))
    for options in ({}, {"return_status": {}},
                    {"return_status": {"after_minutes": 0}},
                    {"return_status": {"after_minutes": "60"}},
                    {"return_status": {"after_minutes": True}}):
      self.records.write_text(json.dumps(options))
      self.assertEqual(self.context(), "", options)
    self.assertEqual(self.calls, [])

  def test_helpers_and_learned_ids_count(self):
    self.tasks.append({"id": "T-0008", "title": "Coordinate", "owner": "x",
                       "status": "blocked", "helpers": "lane-1",
                       "expires": self.expires(1)})
    self.write(self.user(61))
    self.assertEqual(self.context(), "")
    HOOK.write_state(HOOK.session_state(self.SESSION, "claude"),
                     {"ids": ["lane-1"]})
    self.assertIn("T-0008 Coordinate (blocked)", self.context())

  def test_codex_measures_from_its_own_previous_prompt(self):
    self.own("codex")
    start = time.time()
    with patch.object(HOOK.time, "time", return_value=start):
      self.assertEqual(self.context("codex"), "")  # first prompt
    with patch.object(HOOK.time, "time", return_value=start + 1800):
      self.assertEqual(self.context("codex"), "")
    with patch.object(HOOK.time, "time", return_value=start + 1800 + 3 * 86400):
      self.assertIn("was 3d 0h ago", self.context("codex"))
    with patch.object(HOOK.time, "time", return_value=start + 1801 + 3 * 86400):
      self.assertEqual(self.context("codex"), "")

  @staticmethod
  def unreadable(target):
    original = Path.read_text

    def read_text(self, *args, **kwargs):
      if self == target:
        raise OSError("busy")
      return original(self, *args, **kwargs)
    return patch.object(Path, "read_text", read_text)

  def test_unreadable_state_is_never_replaced(self):
    self.own("codex")
    path = HOOK.session_state(self.SESSION, "codex")
    HOOK.write_state(path, {"ids": ["a"], "seen": {"a": ["d"]},
                            "prompted": time.time() - 7200})
    before = path.read_text()
    with self.unreadable(path):
      self.assertEqual(self.context("codex"), "")
    self.assertEqual(path.read_text(), before)
    path.write_text("{broken")
    self.assertEqual(self.context("codex"), "")
    self.assertEqual(path.read_text(), "{broken")
    path.unlink()
    self.assertEqual(self.context("codex"), "")  # first prompt
    self.assertIn("prompted", json.loads(path.read_text()))

  def test_message_poll_never_replaces_unreadable_state(self):
    path = HOOK.session_state(self.SESSION, "claude")
    HOOK.write_state(path, {"ids": ["a"], "seen": {"a": ["d"]},
                            "prompted": 1.0})
    before = path.read_text()
    with self.unreadable(path), \
         patch.object(HOOK.subprocess, "run", side_effect=self.fake):
      self.assertEqual(HOOK.inbox_context({"session_id": self.SESSION},
                                          "claude", "", force=True),
                       ("", None))
      HOOK.save_delivery(path, ["b"], {"b": ["e"]}, {"b": {"e"}})
    self.assertEqual(path.read_text(), before)

  def test_prompt_mode_contract(self):
    self.own()
    self.write(self.user(70))
    payload = {"hook_event_name": "UserPromptSubmit",
               "session_id": self.SESSION, "prompt": "morning",
               "transcript_path": str(self.transcript)}
    out = io.StringIO()
    with patch.object(HOOK.sys, "stdin", io.StringIO(json.dumps(payload))), \
         patch.object(HOOK.sys, "stdout", out), \
         patch.object(HOOK.shutil, "which", side_effect=lambda n: n), \
         patch.object(HOOK.subprocess, "run", side_effect=self.fake):
      self.assertEqual(HOOK.main(["prompt"]), 0)
    output = json.loads(out.getvalue())["hookSpecificOutput"]
    self.assertEqual(output["hookEventName"], "UserPromptSubmit")
    self.assertIn("1h 10m", output["additionalContext"])
    with patch.object(HOOK.sys, "stderr", io.StringIO()), \
         self.assertRaises(SystemExit):
      HOOK.main(["prompt", "--provider", "agy"])

  def test_agy_reports_at_invocation_zero(self):
    session = "22222222-2222-4222-8222-222222222222"
    self.SESSION = session
    self.own("agy")
    data = dict(hookEventName="PreInvocation", conversationId=session,
                rootConversationId=session)
    start = time.time()

    def invoke(number, offset):
      out = io.StringIO()
      with patch.object(HOOK.sys, "stdin", io.StringIO(json.dumps(
               data | {"invocationNum": number}))), \
           patch.object(HOOK.sys, "stdout", out), \
           patch.object(HOOK.time, "time", return_value=start + offset), \
           patch.object(HOOK.shutil, "which", side_effect=lambda n: n), \
           patch.object(HOOK.subprocess, "run", side_effect=self.fake):
        self.assertEqual(HOOK.main(["pre-invocation", "--provider", "agy"]),
                         0)
      value = json.loads(out.getvalue())
      steps = value.get("injectSteps") or [{"systemMessage": {
        "systemMessage": ""}}]
      return steps[0]["systemMessage"]["systemMessage"]

    self.assertNotIn("previous prompt", invoke(0, 0))
    self.assertNotIn("previous prompt", invoke(1, 7200))  # same turn
    self.assertIn("previous prompt here was 2h 00m ago", invoke(0, 7200))

    path = HOOK.session_state(session, "agy")
    HOOK.write_state(path, {"ids": ["a"], "seen": {"a": ["d"]},
                            "pending": {"stash": [1, "record it"]},
                            "prompted": start, "checked": start})
    before = path.read_text()
    with self.unreadable(path):
      self.assertEqual(invoke(0, 9000), "")
    self.assertEqual(path.read_text(), before)


class ProviderTest(unittest.TestCase):
  def invoke(self, provider, mode, payload):
    output = io.StringIO()
    with (patch("sys.stdin", io.StringIO(json.dumps(payload))),
          patch("sys.stdout", output)):
      self.assertEqual(HOOK.main([mode, "--provider", provider]), 0)
    return output.getvalue()

  def test_legacy_hook_contract(self):
    for provider in ("claude", "codex"):
      with (patch.object(HOOK, "configured", return_value=True),
            patch("shutil.which", return_value="tool"),
            patch("subprocess.run") as run):
        run.return_value = subprocess.CompletedProcess([], 0,
                                                      '{"tasks":[],"records":[]}')
        output = self.invoke(provider, "session-start",
                             {"session_id": "test", "cwd": "/"})
        me = provider + "-9f86d081884c7d65"
        expected = (f"Your agent ID is {me}; pass `--agent {me}` to every "
                    "agent-task and agent-changelog call that writes.\n"
                    "Records rules and commands: the agent-records skill.")
        self.assertEqual(output, json.dumps({"hookSpecificOutput": {
          "hookEventName": "SessionStart", "additionalContext": expected}}))
        self.assertEqual([c.args[0] for c in run.call_args_list], [
          ["agent-task", "--wait", "2", "list", "--json"],
          ["agent-task", "--wait", "2", "list", "--here", "--json"],
          ["agent-changelog", "--wait", "2", "list", "--open", "--machine",
           "--here", "--json"]])
        self.assertEqual([c.kwargs["timeout"] for c in run.call_args_list],
                         [8, 8, 8])
        self.assertEqual(self.invoke(provider, "post-tool", {}), "")
        self.assertEqual(run.call_count, 3)
      with patch.object(HOOK, "configured", return_value=False):
        self.assertEqual(self.invoke(provider, "session-start", {}), "")

  def test_agy_contract(self):
    session = "11111111-1111-4111-8111-111111111111"
    data = dict(hookEventName="SessionStart", conversationId=session,
                rootConversationId=session, cwd="relative", workspacePaths=["/"])
    with (patch.dict(os.environ, {"AGENT_TASKS_DIR": "/"}, clear=True),
          patch("shutil.which", return_value="tool"),
          patch("subprocess.run") as run):
      run.return_value = subprocess.CompletedProcess([], 0,
                                                   '{"tasks":[],"records":[]}')
      for mode in ("off", "unknown", "records-only", None):
        os.environ.pop("AGENT_KIT_HOOKS", None)
        if mode:
          os.environ["AGENT_KIT_HOOKS"] = mode
        value = json.loads(self.invoke("agy", "session-start", data))
        if mode in ("off", "unknown"):
          self.assertEqual(value, {})
          run.assert_not_called()
        else:
          self.assertEqual(set(value), {"injectSteps"})
          step, = value["injectSteps"]
          self.assertIn(HOOK.records_id("agy", session),
                        step["systemMessage"]["systemMessage"])
          self.assertEqual(run.call_count, 3)
          self.assertEqual(run.call_args.kwargs["cwd"], "/")
          run.reset_mock()
      for change in ({"rootConversationId": ""}, {"conversationId": "bad"},
                     {"rootConversationId": session.replace("1", "2")},
                     {"hookEventName": "Stop"}):
        self.assertEqual(json.loads(self.invoke("agy", "session-start",
                                               data | change)), {})
      os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "other"
      self.assertEqual(json.loads(self.invoke("agy", "session-start", data)), {})
      run.assert_not_called()
      os.environ.clear()
      os.environ["XDG_CONFIG_HOME"] = "/nonexistent"
      self.assertEqual(json.loads(self.invoke("agy", "session-start", data)), {})


if __name__ == "__main__":
  unittest.main()
