"""Post-merge delivery through the real provider adapters, with local data."""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from tests.agent_records_support import BIN, RecordsFixture
from tests.test_agent_records_hook import HOOK


SESSION = "11111111-1111-4111-8111-111111111111"
BRANCH = "change/one"
COMMAND = "gh pr merge 42 --squash --delete-branch"


class BranchTest(RecordsFixture):
  def test_installed_hook_reads_both_local_tools(self):
    self.init()
    self.env.update(HOME=str(self.base),
                    PATH=os.pathsep.join([str(self.base), str(BIN),
                                          self.env["PATH"]]))
    repo = self.base / "demo"
    subprocess.run(["git", "init", "-q", "-b", BRANCH, str(repo)],
                   env=self.env, check=True)
    subprocess.run(["git", "remote", "add", "origin",
                    "https://github.com/org/demo.git"],
                   env=self.env, cwd=repo, check=True)
    gh = self.base / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$RESULT"\n')
    gh.chmod(0o700)
    self.env["RESULT"] = json.dumps(dict(
      url="https://github.com/org/demo/pull/42", number=42, headRefName=BRANCH,
      mergedAt=datetime.now(timezone.utc).isoformat(), state="MERGED"))
    me = HOOK.records_id("codex", SESSION)
    task = self.run_cmd("agent-task", "--agent", me, "new", "--title", "Demo",
                        "--no-changes", "--claim", cwd=repo).strip()
    entry = self.run_cmd(
      "agent-changelog", "--agent", "creator", "new", "--scope", "demo",
      "--kind", "worktree", "--slug", "example", "--branch", BRANCH,
      "--location", str(repo), "--why", "review", "--cleanup-when", "merged",
      "--cleanup-how", "verify first", "--task", task, cwd=repo).strip()
    event = dict(session_id=SESSION, cwd=str(repo), tool_name="Bash",
                 hook_event_name="PostToolUse", tool_input={"command": COMMAND},
                 tool_response="")
    result = subprocess.run(
      [str(BIN / "agent-records-hook"), "post-tool", "--provider", "codex"],
      env=self.env, cwd=repo, capture_output=True, text=True,
      input=json.dumps(event), timeout=10, check=True)
    self.assertIn(task, result.stdout)
    self.assertIn(entry, result.stdout)
    # Same task and branch, a second PR invoked from outside the checkout.
    event.update(cwd=str(self.base), tool_input={
      "command": "gh pr merge 43 --repo org/demo -s"})
    second = dict(json.loads(self.env["RESULT"]), number=43,
                  url="https://github.com/org/demo/pull/43")
    self.env["RESULT"] = json.dumps(second)
    external = subprocess.run(
      [str(BIN / "agent-records-hook"), "post-tool", "--provider", "codex"],
      env=self.env, cwd=self.base, capture_output=True, text=True,
      input=json.dumps(event), timeout=10, check=True)
    self.assertIn("Merged #43", external.stdout)
    self.assertIn(entry, external.stdout)

  def test_optional_header_survives_update_and_lint(self):
    self.init()
    args = ("agent-changelog", "--agent", "worker")
    new = (*args, "new", "--scope", "demo", "--kind", "worktree",
           "--location", "./example", "--why", "test", "--cleanup-when",
           "merged", "--cleanup-how", "verify first", "--slug")
    old = self.run_cmd(*new, "old").strip()
    self.assertNotIn("branch:", (self.changes / old).read_text())
    entry = self.run_cmd(*new, "new", "--branch", BRANCH).strip()
    self.run_cmd(*args, "update", entry, "--why", "updated")
    self.assertIn(f"\nbranch: {BRANCH}\n", (self.changes / entry).read_text())
    self.run_cmd(*args, "lint")
    for bad in ("a..b", "a b", "x\ny", "", "@{-1}"):
      self.run_cmd(*new, "bad", "--branch", bad, code=2)


class MergeTest(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name).resolve()
    self.repo = self.root / "repo"
    self.repo.mkdir()
    stack = ExitStack()
    self.addCleanup(stack.close)
    stack.enter_context(patch.dict(os.environ, {
      "HOME": str(self.root), "XDG_STATE_HOME": str(self.root),
      "XDG_CONFIG_HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
      "PATH": str(self.root) + os.pathsep + os.environ["PATH"]}, clear=True))
    origin = "https://github.com/org/demo.git"
    for args in (["init", "-q", "-b", BRANCH],
                 ["remote", "add", "origin", origin]):
      subprocess.run(["git", *args], cwd=self.repo, check=True)
    (self.repo / "left.txt").write_text("scratch")
    self.config()
    self.calls = self.root / "calls"
    self.gh = self.root / "gh"
    self.gh.write_text("""#!/usr/bin/env python3
import json, os, sys
with open(os.environ["HOME"] + "/calls", "a") as log:
  print(json.dumps(sys.argv[1:]), file=log)
rows = json.loads(os.environ["PULLS"])
if "ORIGINS" in os.environ:
  origins = json.loads(os.environ["ORIGINS"])
  if sys.argv[1:3] == ["repo", "view"]:
    slug = origins[sys.argv[3].removeprefix("github.com/")]
    print(json.dumps({"nameWithOwner": slug}))
    sys.exit()
  if "--repo" in sys.argv:
    origin = sys.argv[sys.argv.index("--repo") + 1].removeprefix("github.com/")
  else:
    defaults = json.loads(os.environ.get("GH_DEFAULTS", "{}"))
    origin = os.environ.get("GH_REPO") or defaults.get(os.getcwd())
    if not origin:
      sys.exit(1)  # Cannot resolve the base repository non-interactively.
  for row in rows:
    row["url"] = f"https://github.com/{origins[origin]}/pull/{row['number']}"
print(json.dumps(rows if "list" in sys.argv else rows[0]))
""")
    self.gh.chmod(0o700)
    self.now = datetime.now(timezone.utc)
    self.pull = dict(number=42, url="https://github.com/org/demo/pull/42",
                     headRefName=BRANCH, state="MERGED",
                     mergedAt=self.now.isoformat())
    self.pulls(self.pull)
    self.task = dict(id="T-0001", title="One", status="in-progress",
                     owner="worker", helpers="", links="",
                     expires=(self.now + timedelta(hours=1)).strftime(
                       "%Y-%m-%d %H:%M:%S %z"))
    self.fields = dict(agent="worker", kind="worktree", branch=BRANCH,
                       location="./elsewhere", tasks="T-0001", status="open",
                       date=(self.now - timedelta(days=1)).strftime(
                         "%Y-%m-%d %H:%M:%S %z"))
    self.records = [{"path": "entries/one.md", "fields": self.fields}]
    self.tasks = [self.task]
    self.listing = stack.enter_context(patch.object(
      HOOK, "listing", side_effect=lambda tool, *args:
      self.tasks if tool == "agent-task" else self.records))
    stack.enter_context(patch.object(
      HOOK, "inbox_context", return_value=("", None)))

  def config(self, **options):
    path = self.root / "agent-kit/records.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"merge_reminder": options}))

  def pulls(self, *rows):
    os.environ["PULLS"] = json.dumps(rows)

  def invoke(self, provider="claude", cmd=COMMAND, mode="post-tool",
             code=0, raw=False, **changes):
    payload = dict(session_id=SESSION, cwd=str(self.repo), tool_name="Bash",
                   hook_event_name="PostToolUse", tool_input={"command": cmd},
                   tool_response=dict(stdout="", stderr="", interrupted=False))
    if provider == "codex":
      payload["tool_response"] = ""
    if provider == "agy":
      payload = dict(conversationId=SESSION, rootConversationId=SESSION,
                     hookEventName={"post-tool": "PostToolUse",
                                    "session-start": "SessionStart",
                                    "pre-invocation": "PreInvocation"}[mode],
                     cwd=str(self.repo), invocationNum=1, error="",
                     result="Command exited with code 0.\n\nNo output.",
                     toolCall={"name": "run_command",
                               "args": {"CommandLine": cmd}})
    payload.update(changes)
    out = io.StringIO()
    with (patch("sys.stdin", io.StringIO(json.dumps(payload))),
          patch("sys.stdout", out)):
      self.assertEqual(HOOK.main([mode, "--provider", provider]), code)
    if raw:
      return out.getvalue()
    data = json.loads(out.getvalue() or "{}")
    if not data:
      return ""
    if provider == "agy":
      return data["injectSteps"][0]["systemMessage"]["systemMessage"]
    return data["hookSpecificOutput"]["additionalContext"]

  def own(self, provider="claude"):
    self.task["owner"] = HOOK.records_id(provider, SESSION)

  def test_claude_once_with_guidance_and_files(self):
    self.own()
    self.config(extra_lines=["Retain reports offline."], sweep=True)
    text = self.invoke()
    for word in ("#42", "T-0001", "entries/one.md", "left.txt", "evidence",
                 "merged", "cleanup", "docs", "reviewed", "branches",
                 "scratch", "Retain reports offline."):
      self.assertIn(word, text)
    self.assertLessEqual(len(text.splitlines()), 6)
    view, = self.pr_views()
    self.assertNotIn("--repo", view)
    self.assertEqual(self.invoke(), "")
    self.assertNotIn("Merged #42", self.invoke(mode="session-start"))
    self.assertTrue((self.repo / "left.txt").is_file())

  def test_codex_raw_output_requires_merge_confirmation(self):
    self.own("codex")
    for state in ("OPEN", "CLOSED"):
      self.pulls(dict(self.pull, state=state, mergedAt=None))
      self.assertEqual(self.invoke("codex"), "")
    self.pulls(dict(self.pull, mergedAt=(
      self.now - timedelta(days=1)).isoformat()))
    self.assertEqual(self.invoke("codex"), "")
    self.pulls(self.pull)
    self.assertIn("#42", self.invoke("codex", "gh pr merge 42"))

  def test_codex_zsh_equals_expansion_leaves_sweep_available(self):
    self.own("codex")
    self.config(sweep=True)
    error = "zsh:1: missing_example_binary not found"
    for args in ("42 --subject =missing_example_binary",
                 "--body\t=missing_example_binary 42",
                 "=missing_example_binary",
                 "42 --subject 'a b' -F =missing_example_binary"):
      with self.subTest(args=args):
        text = self.invoke("codex", "gh pr merge " + args, tool_response=error)
        self.assertEqual(text, "")
    self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())
    self.assertIn("Merged #42", self.invoke("codex", mode="session-start"))

  def test_quoted_equals_and_attached_flag_values_are_literal(self):
    self.own("codex")
    cmd = "gh pr merge 42 --repo=org/demo --subject '=ok' --body \"a = b\""
    self.assertIn("Merged #42", self.invoke("codex", cmd))

  def test_agy_queues_distinct_merges_until_pre_invocation(self):
    self.own("agy")
    self.assertEqual(self.invoke("agy"), "")
    self.assertEqual(self.invoke("agy"), "")
    self.pulls(dict(self.pull, number=43, url=self.pull["url"][:-1] + "3"))
    self.assertEqual(self.invoke("agy", "gh pr merge 43"), "")
    text = self.invoke("agy", mode="pre-invocation")
    self.assertEqual(text.count("#42"), 1)
    self.assertEqual(text.count("#43"), 1)
    self.assertEqual(self.invoke("agy", mode="pre-invocation"), "")

  def test_ignore_failures_incomplete_commands_and_unrelated_tools(self):
    for provider, changes in [
        ("claude", dict(hook_event_name="PostToolUseFailure")),
        ("claude", dict(tool_response={"interrupted": True})),
        ("claude", dict(tool_response={"interrupted": False,
                                       "backgroundTaskId": "a"})),
        ("claude", dict(tool_response={"interrupted": False, "exitCode": 1})),
        ("codex", dict(tool_response="GraphQL: Pull request is not mergeable")),
        ("codex", dict(tool_response={"exit_code": 1})),
        ("codex", dict(tool_name="apply_patch")),
        ("agy", dict(error="denied")),
        ("agy", dict(result="Command exited with code 1.")),
        ("agy", dict(result="Still running"))]:
      self.own(provider)
      self.assertEqual(self.invoke(provider, **changes), "")
    self.own()
    for cmd in ("echo gh pr merge 42", "gh pr view", "gh pr merge --help",
                "cat <<EOF\ngh pr merge 42\nEOF", "gh pr merge 42 || true",
                "# gh pr merge 42", "gh pr merged",
                "gh pr merge --disable-auto",
                "gh pr merge -R org/elsewhere 42", "gh pr merge $PR",
                "GH_REPO=org/other gh pr merge 42"):
      self.assertEqual(self.invoke(cmd=cmd), "", cmd)
    self.assertFalse(self.calls.exists())

  def test_scope_and_fallback(self):
    self.assertEqual(self.invoke(), "")
    self.fields["agent"] = HOOK.records_id("claude", SESSION)
    self.fields.update(branch="another", why=BRANCH)
    self.assertEqual(self.invoke(), "")
    self.fields.pop("branch")
    self.fields.update(why=BRANCH + "-extra")
    self.assertEqual(self.invoke(), "")
    self.fields.update(why="kept " + BRANCH)
    self.assertIn("entries/one.md", self.invoke())

  def test_path_fallback_and_remembered_helper(self):
    self.task.update(helpers="worker2, delegate")
    self.fields.pop("branch")
    self.fields.update(location=str(self.repo) + " (topic checkout)")
    state = HOOK.session_state(SESSION, "claude")
    HOOK.write_state(state, {"ids": ["worker"]})
    self.task.update(owner="elsewhere")
    self.fields.update(agent="elsewhere")
    self.assertEqual(self.invoke(), "")
    HOOK.write_state(state, {"ids": ["delegate"]})
    self.assertIn("entries/one.md", self.invoke())

  def test_no_work_or_expired_claim_then_matching_task_only(self):
    self.records.clear()
    self.assertEqual(self.invoke(), "")
    self.own()
    expiry = self.task.pop("expires")
    self.task["expires"] = self.fields["date"]
    self.assertEqual(self.invoke(), "")
    self.task.update(expires=expiry, links=self.pull["url"])
    self.tasks.append(dict(self.task, id="T-0002", links=""))
    text = self.invoke()
    self.assertIn("T-0001", text)
    self.assertNotIn("T-0002", text)

  def test_only_gh_prefix_and_explicit_branch_target(self):
    self.own()
    self.config(commands=["review finish"])
    self.assertEqual(self.invoke(), "")
    self.assertEqual(self.invoke(cmd="review finish " + BRANCH), "")
    self.config(commands=[])
    self.assertEqual(self.invoke(), "")
    self.assertFalse(self.calls.exists())
    self.config(commands=["gh pr merge"])
    cmd = "gh pr merge --subject 'a b' " + BRANCH
    self.assertIn("#42", self.invoke(cmd=cmd))

  def test_sweep_opt_in_bounded_cached_and_once(self):
    self.own()
    self.invoke(mode="session-start")
    self.assertFalse(self.calls.exists())
    self.config(sweep=True)
    text = self.invoke(mode="session-start")
    self.assertIn("Merged #42", text)
    self.assertIn("entries/one.md", text.split("Merged #42")[1])
    self.assertNotIn("Merged #42", self.invoke(mode="session-start"))
    args, = map(json.loads, self.calls.read_text().splitlines())
    self.assertIn("list", args)
    self.assertEqual(args[args.index("--limit") + 1], "30")
    self.assertEqual(self.invoke(), "")

  def test_sweep_skip_missing_gh_and_cache_negative(self):
    self.own()
    self.config(sweep=True)
    with patch("shutil.which", return_value=None):
      self.assertNotIn("Merged #", self.invoke(mode="session-start"))
    self.assertFalse(self.calls.exists())
    self.pulls()
    for _ in range(2):
      self.assertNotIn("Merged #", self.invoke(mode="session-start"))
    self.assertEqual(len(self.calls.read_text().splitlines()), 1)

  def test_sweep_no_reused_branch(self):
    self.config(sweep=True)
    self.own()
    self.pulls(dict(self.pull, mergedAt=(
      self.now - timedelta(days=2)).isoformat()))
    self.assertNotIn("Merged #", self.invoke(mode="session-start"))

  def test_overlap_and_output_failure_allow_exactly_one_retry(self):
    self.own()
    original = HOOK.emit
    nested = []

    def broken(event, context):
      with patch.object(HOOK, "emit", original):
        nested.append(self.invoke())
      return False

    with patch.object(HOOK, "emit", broken):
      self.invoke(code=1)
    self.assertEqual(nested, [""])
    self.assertIn("Merged #42", self.invoke())
    self.assertEqual(self.invoke(), "")

  def test_overlapping_agy_flushes_do_not_repeat_a_merge(self):
    self.own("agy")
    self.invoke("agy")
    original = HOOK.emit_agy
    nested = []

    def overlap(context):
      with patch.object(HOOK, "emit_agy", original):
        nested.append(self.invoke("agy", mode="pre-invocation"))
      return original(context)

    with patch.object(HOOK, "emit_agy", overlap):
      self.assertIn("Merged #42", self.invoke("agy", mode="pre-invocation"))
    self.assertEqual(nested, [""])

  def test_timeout_bound_negative_cache_then_expiry(self):
    self.own()
    self.config(sweep=True)
    actual = subprocess.run
    timeouts = []

    def timeout(args, **kw):
      if args[0] == "gh":
        timeouts.append(kw["timeout"])
        raise subprocess.TimeoutExpired(args, kw["timeout"])
      return actual(args, **kw)

    with patch("subprocess.run", timeout):
      for _ in range(2):
        text = self.invoke(mode="session-start")
        self.assertIn("Your agent ID", text)
        self.assertNotIn("Merged #", text)
    self.assertEqual(len(timeouts), 1)
    self.assertLessEqual(timeouts[0], 2.9)  # reserve time for cleanup
    with patch("time.time", return_value=self.now.timestamp() + 35):
      self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_wrong_repo_or_selector_never_acknowledged(self):
    self.own()
    for command in ("gh pr merge https://github.com/other/demo/pull/42",
                    "gh pr merge 100", "gh pr merge wrong-branch"):
      self.assertEqual(self.invoke(cmd=command), "")
    self.assertIn("#42", self.invoke(
      cmd="gh pr merge https://github.com/org/demo/pull/42 --repo org/demo"))

  def test_matching_task_brings_its_scratch_but_not_another_branch(self):
    self.own()
    for name, branch in (("scratch", ""), ("different", "change/other")):
      self.records.append({"path": f"entries/{name}.md", "fields": dict(
        self.fields, kind="scratch", branch=branch)})
    text = self.invoke()
    self.assertIn("entries/scratch.md", text)
    self.assertNotIn("entries/different.md", text)

  def test_compound_commands_leave_sweep_available(self):
    self.own()
    self.config(sweep=True)
    for cmd in (
        "cd repo && gh pr merge 42 --squash",
        "cd repo; gh pr merge 42", "cd repo || gh pr merge 42",
        "gh pr merge 42 && true", "gh pr merge 42; true",
        "gh pr merge 42 | tail", "gh pr merge 42 2>&1",
        "gh pr merge 42 >log", "gh pr merge 42 &",
        "gh pr merge 42\ngh pr merge 43", "gh pr merge 42\ngit status",
        "echo ok\ngh pr merge 42", "set -e\ncd repo\ngh pr merge 42",
        "gh pr merge 42 --body-file - <<'EOF'\ntext\nEOF",
    ):
      with self.subTest(cmd=cmd):
        self.assertEqual(self.invoke(cmd=cmd, cwd=str(self.root)), "")
    self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())
    self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_hidden_commands_and_unresolved_selectors(self):
    self.own()
    for cmd in ("echo 'before; gh pr merge 42'", "echo ok # ; gh pr merge 42",
                "cat <<'END'\ngh pr merge 42\nEND", "gh pr merge $(echo 42)",
                'gh pr merge "$PR" 2>&1 | tail', "gh pr merge `echo 42`",
                "gh pr merge -R $OWNER/demo 42", "gh pr merge 42 &",
                "cd $VARIABLE && gh pr merge 42", "false || gh pr merge 42",
                "echo 'a' ';' gh pr merge 42", "gh pr merge 42 --disable-auto",
                "printf '%s' \\; gh pr merge 42"):
      self.assertEqual(self.invoke(cmd=cmd), "", cmd)
    self.assertFalse(self.calls.exists())

  def test_external_repo_flag_uses_verified_checkout(self):
    self.own()
    registry = self.root / "agent-kit/repo-keys.json"
    registry.write_text(json.dumps({
      "keys": {"demo": str(self.repo)}, "events": []}))
    for repo in ("other/demo", "org/elsewhere", "other.example/org/demo"):
      cmd = f"gh pr merge 42 -R {repo} --squash"
      self.assertEqual(self.invoke(cmd=cmd, cwd=str(self.root)), "")
    # Only the same-named candidate warrants a redirect check.
    args, = map(json.loads, self.calls.read_text().splitlines())
    self.assertIn("github.com/org/demo", args)
    cmd = "gh pr merge 42 -R org/demo --squash"
    text = self.invoke(cmd=cmd, cwd=str(self.root))
    self.assertIn("Merged #42", text)
    self.assertIn("left.txt", text)
    self.assertEqual(Path(self.listing.call_args.args[2]), self.repo)

  def test_auto_waits_for_sweep(self):
    self.own()
    self.config(sweep=True)
    self.pulls(dict(self.pull, state="OPEN", mergedAt=None))
    cmd = "gh pr merge 42 -R org/demo --squash --auto"
    self.assertEqual(self.invoke(cmd=cmd), "")
    args, = map(json.loads, self.calls.read_text().splitlines())
    self.assertIn("view", args)
    self.pulls(self.pull)
    self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_unrelated_sole_claim_cannot_silence_owner(self):
    self.config(sweep=True)
    self.task["owner"] = HOOK.records_id("claude", "owner")
    self.tasks.append(dict(self.task, id="T-0999",
                           owner=HOOK.records_id("claude", SESSION)))
    self.assertEqual(self.invoke(), "")
    text = self.invoke(mode="session-start", session_id="owner")
    self.assertIn("Merged #42", text)
    self.assertIn("T-0001", text)
    self.assertNotIn("T-0999", text)

  def test_two_recipients_have_independent_markers(self):
    self.own()
    self.task["helpers"] = HOOK.records_id("claude", "helper")
    for session in ("helper", SESSION):
      self.assertIn("Merged #42", self.invoke(session_id=session))
      self.assertEqual(self.invoke(session_id=session), "")

  def test_fresh_session_gets_neutral_notice_and_owner_keeps_reminder(self):
    self.config(sweep=True)
    self.own()
    text = self.invoke(mode="session-start", session_id="fresh")
    self.assertIn("Merged #42", text)
    self.assertIn("entries/one.md", text.split("Merged #42")[1])
    self.assertNotIn("Log merge", text)
    self.assertNotIn("Merged #42", self.invoke(mode="session-start",
                                              session_id="fresh"))
    self.assertIn("Log merge", self.invoke(mode="session-start"))

  def test_numeric_task_link_in_branch_and_word_boundaries(self):
    self.own()
    self.records.clear()
    self.task["id"] = "T-0123"
    self.tasks.append(dict(self.task, id="T-1234"))
    for branch in ("tool/xt123-fix", "tool/t12345", "tool/start123"):
      self.pulls(dict(self.pull, headRefName=branch))
      self.assertEqual(self.invoke(), "")
    self.pulls(dict(self.pull, headRefName="tool/t123-merge-reminder"))
    text = self.invoke()
    self.assertIn("T-0123", text)
    self.assertNotIn("T-1234", text)

  def test_sweep_requires_distinctive_links(self):
    self.config(sweep=True)
    self.own()
    self.fields.pop("branch")
    self.fields["why"] = "Sync docs with main before release"
    self.pulls(dict(self.pull, headRefName="main"))
    self.assertNotIn("Merged #42", self.invoke(mode="session-start"))
    self.fields["why"] += " (" + self.pull["url"].upper() + ")."
    self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_trailing_path_punctuation_and_short_date(self):
    self.own()
    self.config(sweep=True)
    self.fields.pop("branch")
    self.fields.update(location=str(self.repo) + "-other/", date="2020-01-01")
    self.assertNotIn("Merged #42", self.invoke(mode="session-start"))
    self.fields.update(location=str(self.repo) + "/.")
    self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_annotated_changelog_date(self):
    self.own()
    self.config(sweep=True)
    self.fields["date"] = "2020-01-01 09:00 -0800 (inferred)"
    self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_known_exit_beats_output_heuristics(self):
    self.own()
    self.assertIn("Merged #42", self.invoke(tool_response={
      "interrupted": False, "stderr": "fatal: local pull failed"}))
    self.own("codex")
    self.assertEqual(self.invoke("codex", tool_response="Exit code: 1"), "")
    self.assertIn("Merged #42", self.invoke("codex", tool_response={
      "exit_code": 0, "output": "error: local pull failed"}))

  def test_codex_uses_workdir(self):
    self.own("codex")
    text = self.invoke("codex", cwd=str(self.root),
                       tool_input={"command": COMMAND, "workdir": "repo"})
    self.assertIn("Merged #42", text)
    self.assertEqual(Path(self.listing.call_args.args[2]), self.repo)

  def test_legacy_bytes_without_merge_imports_or_git(self):
    for provider in ("claude", "codex"):
      me = HOOK.records_id(provider, SESSION)
      start = (f"Your agent ID is {me}; pass `--agent {me}` to every "
               "agent-task and agent-changelog call that writes.\n"
               "Open changelog entries here (read before cleaning up): "
               "entries/one.md: \nRecords rules and commands: "
               "the agent-records skill.")
      post = ("This command created a stash. Unless you remove it this "
              "session, record it now with `agent-changelog new --kind "
              "stash` (why, and when and how to clean it up).")
      with (patch("subprocess.run") as run,
            patch.object(HOOK.MergeDelivery, "collect") as collect):
        self.assertEqual(self.invoke(provider, "ls -la", raw=True), "")
        for mode, cmd, event, expected in (
            ("post-tool", "git stash", "PostToolUse", post),
            ("session-start", "", "SessionStart", start)):
          self.assertEqual(self.invoke(provider, cmd, mode, raw=True),
                           json.dumps({"hookSpecificOutput": {
                             "hookEventName": event,
                             "additionalContext": expected}}))
        run.assert_not_called()
        collect.assert_not_called()

  def test_extra_lines_are_short_and_single_line(self):
    self.own()
    self.config(extra_lines=["A\nB", "x" * 500, "omit"])
    text = self.invoke()
    self.assertIn("A B", text)
    self.assertNotIn("omit", text)
    self.assertLessEqual(len(text.splitlines()[-1]), 160)

  def test_agy_unflushed_queue_does_not_hide_sweep(self):
    self.own("agy")
    self.config(sweep=True)
    self.assertEqual(self.invoke("agy"), "")
    self.assertIn("Merged #42", self.invoke("agy", mode="session-start"))
    self.assertEqual(self.invoke("agy", mode="pre-invocation"), "")

  def test_agy_failed_flush_can_retry_and_releases_lock(self):
    self.own("agy")
    self.invoke("agy")
    with patch.object(HOOK, "emit_agy", return_value=False):
      self.invoke("agy", mode="pre-invocation", code=1)
    self.assertIn("Merged #42", self.invoke("agy", mode="pre-invocation"))
    self.assertEqual(self.invoke("agy", mode="pre-invocation"), "")
    folder = self.root / "agent-kit/merge-reminders"
    self.assertFalse(list(folder.glob("merge-*.lock")))

  def test_task_in_branch_matches_linked_entry_on_fresh_sweep(self):
    self.config(sweep=True)
    self.fields.pop("branch")
    self.pulls(dict(self.pull, headRefName="tool/t1-demo"))
    self.assertIn("Merged #42", self.invoke(mode="session-start"))

  def test_codex_raw_failure_headers(self):
    self.own("codex")
    for error in ("no pull requests found", "command not found: gh",
                  "Exit code: 1", "failed to run git"):
      self.assertEqual(self.invoke("codex", tool_response=error), "", error)

  def test_unregistered_repo_uses_qualified_records_only(self):
    self.own()
    self.fields["repos"] = "org/demo"
    self.task["repos"] = "org/demo"
    text = self.invoke(cmd="gh pr merge 42 --repo org/demo --squash",
                       cwd=str(self.root))
    self.assertIn("Merged #42", text)
    self.assertNotIn("left.txt", text)
    self.assertIn("org/demo", self.listing.call_args.args[1])

  def test_sweep_prioritizes_owned_entries_over_neutral_notices(self):
    self.own()
    self.config(sweep=True)
    others = []
    for i in (1, 2, 3):
      branch = f"another/topic-{i}"
      others.append(dict(self.pull, headRefName=branch, number=i,
                         url=f"https://github.com/org/demo/pull/{i}"))
      self.records.append({"path": f"entries/other-{i}.md", "fields": dict(
        self.fields, tasks="", branch=branch)})
    self.pulls(*others, self.pull)
    text = self.invoke(mode="session-start")
    self.assertIn("Merged #42", text)
    self.assertIn("Log merge", text)
    self.assertEqual(text.count("Merged #"), 3)

  def test_redirected_origin_canonical_url_and_receipt(self):
    self.own()
    canonical = "https://github.com/new/team/pull/42"
    os.environ["GH_DEFAULTS"] = json.dumps({str(self.repo): "org/demo"})
    os.environ["ORIGINS"] = json.dumps({"org/demo": "new/team"})
    self.fields.pop("branch")
    self.fields["why"] = "Retain until " + canonical
    self.assertIn("Merged #42", self.invoke())
    view, verify = map(json.loads, self.calls.read_text().splitlines())
    self.assertNotIn("--repo", view)
    self.assertEqual(verify[:3], ["repo", "view", "github.com/org/demo"])
    subprocess.run(["git", "remote", "set-url", "origin",
                    "https://github.com/new/team.git"],
                   cwd=self.repo, check=True)
    self.assertEqual(self.invoke(), "")

  def test_canonical_repo_flag_uses_old_origin_not_unrelated_fork(self):
    self.own()
    registry = self.root / "agent-kit/repo-keys.json"
    registry.write_text(json.dumps({
      "keys": {"demo": str(self.repo)}, "events": []}))
    cmd = "gh pr merge 42 -R new/demo --squash"
    for url in ("https://github.com/other/demo/pull/42",
                "https://github.com/new/demo/pull/43",
                "https://example.com/new/demo/pull/42",
                "https://github.com/new/demo/pull/42/files"):
      self.pulls(dict(self.pull, url=url))
      self.assertEqual(self.invoke(cmd=cmd, cwd=str(self.root)), "")
    self.pulls(dict(self.pull, url="https://github.com/new/demo/pull/42"))
    self.assertIn("Merged #42", self.invoke(cmd=cmd, cwd=str(self.root)))
    calls = list(map(json.loads, self.calls.read_text().splitlines()))
    self.assertEqual(len(calls), 5)
    self.assertTrue(all("github.com/org/demo" in call for call in calls))

  def test_canonical_url_selector_and_fork_mismatch(self):
    self.own()
    canonical = "https://github.com/new/demo/pull/42"
    self.pulls(dict(self.pull, url=canonical))
    fork = f"gh pr merge {canonical} -R fork/demo"
    self.assertEqual(self.invoke(cmd=fork), "")
    self.assertIn("Merged #42", self.invoke(cmd=f"gh pr merge {canonical}"))

  def test_redirected_sweep_verifies_pull_urls(self):
    self.own()
    self.config(sweep=True)
    self.pulls(dict(self.pull, url="https://github.com/new/demo/pull/42"),
               dict(self.pull, number=43,
                    url="https://github.com/new/demo/issues/43"))
    text = self.invoke(mode="session-start")
    self.assertIn("Merged #42", text)
    self.assertNotIn("Merged #43", text)

  def test_direct_gh_timeout_uses_remaining_hook_budget(self):
    self.own()
    actual = subprocess.run
    limits = []

    def timed(args, **kw):
      if args[0] == "gh":
        limits.append(kw["timeout"])
        raise subprocess.TimeoutExpired(args, kw["timeout"])
      return actual(args, **kw)

    with patch("subprocess.run", timed):
      self.assertEqual(self.invoke(), "")
      with patch.object(HOOK, "inbox_context", side_effect=self.slow_inbox):
        with patch("time.monotonic", return_value=100) as clock:
          self.clock = clock
          self.assertEqual(self.invoke(), "")
    self.assertEqual(len(limits), 2)
    self.assertTrue(7 < limits[0] <= 8, limits)
    self.assertTrue(0 < limits[1] <= 3, limits)

  def slow_inbox(self, *args):
    self.clock.return_value += 6
    return "", None

  def test_successful_empty_sweep_stays_cached(self):
    self.own()
    self.config(sweep=True)
    self.pulls()
    self.invoke(mode="session-start")
    self.pulls(self.pull)
    with patch("time.time", return_value=self.now.timestamp() + 60):
      self.assertNotIn("Merged #42", self.invoke(mode="session-start"))
    with patch("time.time", return_value=self.now.timestamp() + 310):
      self.assertIn("Merged #42", self.invoke(mode="session-start"))
    self.assertEqual(len(self.calls.read_text().splitlines()), 2)

  def test_auto_already_merged_reminds_immediately(self):
    self.own()
    self.config(sweep=True)
    text = self.invoke(cmd="gh pr merge 42 --auto --squash")
    self.assertIn("Merged #42", text)
    self.assertEqual(len(self.calls.read_text().splitlines()), 1)
    self.assertNotIn("Merged #42", self.invoke(mode="session-start"))

  def test_wrappers_and_indirect_targets_are_not_direct_merges(self):
    self.own()
    for cmd in (
        "time gh pr merge 42", "nohup gh pr merge 42", "! gh pr merge 42",
        "command gh pr merge 42", "env gh pr merge 42", "X=y gh pr merge 42",
        "bash -lc 'gh pr merge 42'", "timeout 5 gh pr merge 42",
        "{ gh pr merge 42; }", "(gh pr merge 42)",
        "(cd elsewhere && echo ok); gh pr merge 42",
        "pushd .\ngh pr merge 42", "cd .\ncd .\ngh pr merge 42",
        "gh pr merge", "gh pr merge --auto", "gh pr merge 42 43",
        "gh pr merge 42 --repo org/demo -R org/demo",
        "gh pr merge 42 --subject $(echo ok)", "gh pr merge 42 # note",
    ):
      with self.subTest(cmd=cmd):
        self.assertEqual(self.invoke(cmd=cmd), "")
    self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())

  def test_only_one_neutral_batch_per_session(self):
    self.config(sweep=True)
    self.pulls(*(dict(self.pull, number=i, url=self.pull["url"][:-2] + str(i))
                 for i in range(100, 105)))
    self.assertEqual(self.invoke(mode="session-start").count("Merged #"), 3)
    self.assertNotIn("Merged #", self.invoke(mode="session-start"))
    self.own()
    self.assertIn("Log merge", self.invoke(mode="session-start"))

  def test_codex_queued_auto_checks_authoritative_state(self):
    self.own("codex")
    self.pulls(dict(self.pull, state="OPEN", mergedAt=None))
    cmd = "gh pr merge --auto 42"
    output = "Added to the merge queue"
    self.assertEqual(self.invoke("codex", cmd=cmd, tool_response=output), "")
    self.assertEqual(len(self.calls.read_text().splitlines()), 1)

  def test_prune_only_stale_idle_receipts(self):
    self.config(sweep=True)
    self.assertIn("Merged #", self.invoke(mode="session-start"))
    folder = self.root / "agent-kit/merge-reminders"
    marker, = folder.glob("merge-*.json")
    batch, = folder.glob("neutral-*.json")
    cache, = folder.glob("recent-*.json")
    keep = HOOK.session_state(SESSION, "claude")
    HOOK.prune(keep)
    self.assertTrue(marker.exists())
    for path in (marker, batch, cache):
      os.utime(path, (1, 1))
    with HOOK.state_lock(marker) as locked:
      self.assertTrue(locked)
      HOOK.prune(keep)
      self.assertTrue(marker.exists())
      self.assertFalse(batch.exists())
    HOOK.prune(keep)
    self.assertFalse(marker.exists())
    self.assertTrue(cache.exists())

  def test_auto_codex_already_merged_still_confirms(self):
    self.own("codex")
    output = "Pull request has already been merged"
    self.assertEqual(self.invoke("codex", tool_response=output), "")
    cmd = "gh pr merge --auto 42"
    text = self.invoke("codex", cmd=cmd, tool_response=output)
    self.assertIn("Merged #42", text)
    self.assertEqual(len(self.calls.read_text().splitlines()), 1)

  def test_sweep_rejects_mixed_repositories(self):
    self.own()
    self.config(sweep=True)
    self.pulls(self.pull, dict(self.pull, number=43,
                               url="https://github.com/fork/demo/pull/43"))
    self.assertNotIn("Merged #", self.invoke(mode="session-start"))

  def test_sweep_stops_scanning_records_at_deadline(self):
    self.config(sweep=True)
    reads = []

    class SlowEntry(dict):
      def get(self, key, default=None):
        if key == "date":
          reads.append(key)
          clock.return_value += 3
        return super().get(key, default)

    self.records[:] = [dict(self.records[0], fields=SlowEntry(self.fields))] * 8
    with patch("time.monotonic", return_value=10) as clock:
      self.invoke(mode="session-start")
    self.assertEqual(reads, ["date"])

  def test_uncertain_merge_or_directory_never_consumes_receipt(self):
    self.own()
    other = self.root / "other"
    self.checkout_at(other, "other/demo")
    for cmd in (
        "if false; then cd ../other; fi; gh pr merge 42",
        "if false; then gh pr merge 42; fi; gh pr merge 43",
        "if ready; then gh pr merge 42; fi",
        "if true; then :; else gh pr merge 42; fi",
        "while ready; do gh pr merge 42; done",
        "case x in y) cd ../other ;; esac; gh pr merge 42",
        "false && cd ../other; gh pr merge 42",
        "false && gh pr merge 42; true",
        "true || echo skip && gh pr merge 42",
        "false && { cd ../other; gh pr merge 42; }",
        "bash -lc 'if ready; then gh pr merge 42; fi'",
        "(cd ../other && gh pr merge 42) &",
    ):
      with self.subTest(cmd=cmd):
        self.assertEqual(self.invoke(cmd=cmd), "")
        self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())
    self.assertIn("Merged #42", self.invoke())

  def checkout_at(self, path, slug):
    path.mkdir()
    for args in (["init", "-q", "-b", BRANCH],
                 ["remote", "add", "origin", f"https://github.com/{slug}.git"]):
      subprocess.run(["git", *args], cwd=path, check=True)

  def competing_repos(self, *, register=True):
    self.own()
    fork = self.root / "fork"
    self.checkout_at(fork, "fork/demo")
    (fork / "fork-only.txt").touch()
    os.environ["ORIGINS"] = json.dumps({
      "org/demo": "new/demo", "fork/demo": "fork/demo", "new/demo": "new/demo"})
    if register:
      registry = self.root / "agent-kit/repo-keys.json"
      registry.write_text(json.dumps({
        "keys": {"demo": str(self.repo)}, "events": []}))
    return fork

  def pr_views(self):
    calls = map(json.loads, self.calls.read_text().splitlines())
    return [args for args in calls if args[:2] == ["pr", "view"]]

  def test_bare_number_uses_gh_default_in_merge_directory(self):
    fork = self.competing_repos()
    os.environ["GH_DEFAULTS"] = json.dumps({str(fork): "new/demo"})
    text = self.invoke(cmd="cd fork\ngh pr merge 42", cwd=str(self.root))
    self.assertIn("left.txt", text)
    self.assertNotIn("fork-only.txt", text)
    view, = self.pr_views()
    self.assertNotIn("--repo", view)
    self.assertEqual(self.invoke(cmd="gh pr merge 42 -R new/demo"), "")

  def test_bare_branch_honors_gh_repo_over_default(self):
    fork = self.competing_repos(register=False)
    os.environ["GH_DEFAULTS"] = json.dumps({str(fork): "fork/demo"})
    os.environ["GH_REPO"] = "new/demo"
    self.fields["repos"] = self.task["repos"] = "new/demo"
    text = self.invoke(cmd="gh pr merge " + BRANCH, cwd=str(fork))
    self.assertIn("entries/one.md", text)
    self.assertNotIn("fork-only.txt", text)
    self.assertIn("new/demo", self.listing.call_args.args[1])
    view, = self.pr_views()
    self.assertNotIn("--repo", view)

  def test_unresolved_or_unlinked_default_leaves_fork_receipt_for_sweep(self):
    fork = self.competing_repos(register=False)
    self.config(sweep=True)
    self.assertEqual(self.invoke(cwd=str(fork)), "")
    os.environ["GH_DEFAULTS"] = json.dumps({str(fork): "new/demo"})
    self.assertEqual(self.invoke(cwd=str(fork)), "")
    self.assertEqual(len(self.pr_views()), 2)
    self.assertIn("fork-only.txt", self.invoke(mode="session-start",
                                               cwd=str(fork)))

  def test_fork_cannot_hide_registered_transfer(self):
    fork = self.competing_repos()
    text = self.invoke(cmd="gh pr merge 42 -R new/demo", cwd=str(fork))
    self.assertIn("Merged #42", text)
    self.assertIn("left.txt", text)
    self.assertNotIn("fork-only.txt", text)
    self.assertEqual(Path(self.listing.call_args.args[2]), self.repo)
    view, = self.pr_views()
    self.assertIn("github.com/org/demo", view)

  def test_fork_cannot_hide_qualified_records(self):
    fork = self.competing_repos(register=False)
    self.fields["repos"] = self.task["repos"] = "new/demo"
    self.records.append({"path": "fork.md", "fields": dict(
      self.fields, repos="demo")})
    text = self.invoke(cmd="gh pr merge 42 -R new/demo --auto", cwd=str(fork))
    self.assertIn("Merged #42", text)
    self.assertNotIn("fork.md", text)
    self.assertNotIn("fork-only.txt", text)
    view, = self.pr_views()
    self.assertIn("github.com/new/demo", view)

  def test_verified_current_origin_beats_registered_fork(self):
    fork = self.competing_repos(register=False)
    registry = self.root / "agent-kit/repo-keys.json"
    registry.write_text(json.dumps({"keys": {"demo": str(fork)}, "events": []}))
    text = self.invoke(cmd="gh pr merge 42 -R new/demo")
    self.assertIn("left.txt", text)
    self.assertNotIn("fork-only.txt", text)
    view, = self.pr_views()
    self.assertIn("github.com/org/demo", view)

  def test_no_fork_records_when_candidates_are_unrelated(self):
    fork = self.competing_repos()
    os.environ["ORIGINS"] = json.dumps({
      "org/demo": "org/demo", "fork/demo": "fork/demo", "new/demo": "new/demo"})
    self.assertEqual(self.invoke(cmd="gh pr merge 42 -R new/demo",
                                 cwd=str(fork)), "")
    self.assertLessEqual(len(self.pr_views()), 1)

  def sweep_messages(self):
    with HOOK.MergeDelivery("session-start") as delivery:
      return delivery.messages({"cwd": str(self.repo)}, "claude", SESSION,
                               local=(self.tasks, self.records))

  def test_sweep_charges_import_against_total_timeout(self):
    self.config(sweep=True)
    real_import = __import__
    actual = subprocess.run
    charges = []

    def cold(name, *args, **kwargs):
      if name == "agent_records_merge":
        clock.return_value += .14
        charges.append("import")
      return real_import(name, *args, **kwargs)

    def timeout(args, **kwargs):
      if args[0] == "gh":
        clock.return_value += kwargs["timeout"]
        charges.append("gh")
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
      return actual(args, **kwargs)

    with (patch("time.monotonic", return_value=0.) as clock,
          patch("builtins.__import__", cold), patch("subprocess.run", timeout)):
      self.assertEqual(self.sweep_messages(), {})
      self.assertEqual(charges, ["import", "gh"])
      self.assertLessEqual(clock.return_value, 3)

  def test_sweep_bounds_eligibility_and_open_entry_scan(self):
    self.config(sweep=True)
    cost = .032

    class Slow(dict):
      def get(self, key, default=None):
        if key == "status":
          clock.return_value += cost
        return super().get(key, default)

    for which in ("tasks", "entries"):
      with self.subTest(which=which), patch("time.monotonic",
                                             return_value=0.) as clock:
        self.tasks = [Slow(self.task)] * 100 if which == "tasks" else []
        self.records = [{"path": "example", "fields": Slow(self.fields)}] * 100
        self.assertEqual(self.sweep_messages(), {})
        self.assertLessEqual(clock.return_value, 3)
        self.assertFalse(self.calls.exists())

  def test_sweep_stops_blocking_setup_and_restores_alarm(self):
    self.config(sweep=True)
    before = signal.getsignal(signal.SIGALRM)

    def slow_config(path):
      time.sleep(4)
      return {}

    with patch.object(HOOK, "read_state", side_effect=slow_config):
      start = time.monotonic()
      self.assertEqual(self.sweep_messages(), {})
      self.assertLess(time.monotonic() - start, 3)
    self.assertIs(signal.getsignal(signal.SIGALRM), before)
    self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0, 0))

  def test_no_date_parsing_for_unrelated_rows(self):
    self.config(sweep=True)
    reads = []

    class Entry(dict):
      def get(self, key, default=None):
        if key == "date":
          reads.append(key)
        return super().get(key, default)

    unrelated = dict(self.records[0], fields=Entry(self.fields, branch="other"))
    self.records.insert(0, unrelated)
    self.assertIn("Merged #42", self.invoke(mode="session-start"))
    self.assertFalse(reads)

  def test_no_attribution_after_skipped_group_pipeline_or_exit(self):
    self.own()
    for cmd in ("(false) && gh pr merge 42; true",
                "cd . && (false) && gh pr merge 42; true",
                "echo skip | false && gh pr merge 42; true",
                "! cd . && gh pr merge 42; true", "exit 0; gh pr merge 42"):
      with self.subTest(cmd=cmd):
        self.assertEqual(self.invoke(cmd=cmd), "")
        self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())

  def test_unlinked_qualified_claim_does_not_hide_transferred_checkout(self):
    fork = self.competing_repos()
    self.task["repos"] = "new/demo"
    self.task["links"] = "unrelated"
    text = self.invoke(cmd="gh pr merge 42 -R new/demo", cwd=str(fork))
    self.assertIn("Merged #42", text)
    self.assertIn("left.txt", text)
    self.assertNotIn("fork-only.txt", text)
    self.assertEqual(len(self.pr_views()), 1)

  def test_sweep_receipt_flush_shares_original_budget(self):
    self.config(sweep=True)
    with HOOK.MergeDelivery("session-start") as delivery:
      with patch("time.monotonic", return_value=1.) as clock:
        self.assertTrue(delivery.messages(
          {"cwd": str(self.repo)}, "claude", SESSION,
          local=(self.tasks, self.records)))
        clock.return_value += 3
        with patch.object(HOOK, "write_state") as write:
          delivery.commit()
          write.assert_not_called()

  def test_explicit_pr_url_from_a_fork_uses_the_target_checkout(self):
    fork = self.competing_repos()
    cmd = "gh pr merge https://github.com/new/demo/pull/42"
    text = self.invoke(cmd=cmd, cwd=str(fork))
    self.assertIn("Merged #42", text)
    self.assertIn("left.txt", text)
    self.assertNotIn("fork-only.txt", text)
    self.assertEqual(len(self.pr_views()), 1)

  def test_exact_registered_origin_needs_no_alias_probe(self):
    fork = self.competing_repos()
    text = self.invoke(cmd="gh pr merge 42 -R org/demo", cwd=str(fork))
    self.assertIn("left.txt", text)
    self.assertEqual(len(self.calls.read_text().splitlines()), 1)
    self.assertEqual(len(self.pr_views()), 1)

  def test_skipped_cd_and_url_never_take_real_receipt(self):
    fork = self.competing_repos()
    url = self.pull["url"]
    for cmd in (f"cd ./missing && cd {self.repo}; gh pr merge 42",
                f"cd ./missing && gh pr merge {url}; true",
                f"cd ./missing\ngh pr merge {url}",
                f"cd {self.repo} && gh pr merge {url}",
                f"cd $DIR\ngh pr merge {url}"):
      with self.subTest(cmd=cmd):
        self.assertEqual(self.invoke(cmd=cmd, cwd=str(fork)), "")
    self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())
    self.assertIn("Merged #42", self.invoke(cmd=f"gh pr merge {url}"))
    self.assertEqual(self.invoke(), "")

  def test_plain_cd_then_single_merge(self):
    self.own()
    cmd = "cd repo\ngh pr merge 42 --squash"
    self.assertIn("left.txt", self.invoke(cmd=cmd, cwd=str(self.root)))
    self.assertEqual(Path(self.listing.call_args.args[2]), self.repo)

  def test_uncertain_cd_or_workdir_defers_even_with_registered_url(self):
    fork = self.competing_repos()
    merge = "gh pr merge " + self.pull["url"]
    cmd = f"cd {self.repo}\n{merge}"
    error = "cd: permission denied"
    for provider, response in (
        ("claude", dict(tool_response={"interrupted": False, "stderr": error})),
        ("codex", dict(tool_response=error)),
        ("agy", dict(result="Command exited with code 0.\n\n" + error)),
    ):
      self.own(provider)
      text = self.invoke(provider, cmd, cwd=str(fork), **response)
      self.assertEqual(text, "")
    self.own("codex")
    self.assertEqual(self.invoke("codex", cwd=str(fork), tool_input={
      "command": merge, "workdir": "missing"}), "")
    self.listing.assert_not_called()
    self.assertFalse(self.calls.exists())

  def test_canonical_url_after_owner_and_repo_rename(self):
    self.own()
    canonical = "https://github.com/new/team/pull/42"
    self.pulls(dict(self.pull, url="https://github.com/unrelated/team/pull/42"))
    self.assertEqual(self.invoke(cmd="gh pr merge " + canonical), "")
    self.pulls(dict(self.pull, url=canonical))
    text = self.invoke(cmd="gh pr merge " + canonical)
    self.assertIn("Merged #42", text)
    self.assertIn("left.txt", text)
    views = self.pr_views()
    self.assertEqual(len(views), 2)
    self.assertTrue(all("github.com/org/demo" in args for args in views))
    self.assertEqual(self.invoke(), "")

  def test_skipped_agy_merge_never_queues(self):
    self.own("agy")
    self.assertEqual(self.invoke("agy", "cd . && gh pr merge 42"), "")
    self.assertEqual(self.invoke("agy", mode="pre-invocation"), "")
    self.assertFalse(self.calls.exists())
    self.assertEqual(self.invoke("agy"), "")
    self.assertIn("Merged #42", self.invoke("agy", mode="pre-invocation"))

  def test_codex_script_fragment_cannot_prove_execution(self):
    self.own("codex")
    script = 'if (false) await tools.exec_command({cmd:"gh pr merge 42"})'
    self.assertEqual(self.invoke("codex", tool_input={"input": script}), "")
    self.listing.assert_not_called()
    text = self.invoke("codex", tool_input={"cmd": COMMAND})
    self.assertIn("Merged #42", text)

  def test_plain_cd_rejects_ambiguous_directory_resolution(self):
    self.own()
    self.checkout_at(self.root / "other", "other/demo")
    parent = self.root / "other/nested"
    parent.mkdir()
    (self.repo / "link").symlink_to(parent, target_is_directory=True)
    with patch.dict(os.environ, CDPATH=str(parent)):
      self.assertEqual(self.invoke(cmd="cd repo\ngh pr merge 42",
                                   cwd=str(self.root)), "")
    self.assertEqual(self.invoke(cmd="cd link/..\ngh pr merge 42"), "")
    self.listing.assert_not_called()
