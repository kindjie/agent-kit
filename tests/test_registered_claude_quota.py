"""Exercise registered Claude homes with synthetic CLI and filesystem state."""
import fcntl
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
FAKE = r"""#!/usr/bin/env python3
from datetime import datetime, timezone, timedelta
import fcntl, json, os, sys, time
from pathlib import Path

root = Path.home()
home = Path(os.environ.get("CLAUDE_CONFIG_DIR", root / ".claude"))
state = (home if "CLAUDE_CONFIG_DIR" in os.environ else root) / ".claude.json"
setting = json.loads((home / "fixture").read_text())
email = setting.get("email", "first@example.test")
org = setting.get("org", "org")
with (home / "calls").open("a") as calls:
  print(sys.argv[1], file=calls)
if sys.argv[1] == "auth":
  assert sys.argv[2:] == ["status", "--json"]
  print(json.dumps(dict(loggedIn=setting.get("on", True),
    authMethod="claude.ai", apiProvider="firstParty", email=email,
    configDirectory=setting.get("dir", str(home)), orgId=org,
    subscriptionType=setting.get("plan", "max"))))
  sys.exit()
assert sys.argv[-1] == "/usage"
guard = (home / "writing").open("a")
fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
time.sleep(setting.get("delay", 0))
reset = (datetime.now(timezone.utc) + timedelta(days=3)).isoformat()
limits = [dict(kind="weekly_all", percent=20, resets_at=reset),
          dict(kind="weekly_scoped", percent=4, resets_at=reset,
               scope=dict(model=dict(display_name="Fable", id="fable")))]
state.write_text(json.dumps(dict(
  oauthAccount=dict(emailAddress=email, organizationUuid=org, accountUuid="a"),
  cachedUsageUtilization=dict(accountUuid="a", fetchedAtMs=int(time.time()*1000),
                              utilization=dict(limits=limits)))))
"""


class ClaudeHomes(unittest.TestCase):
  def setUp(self):
    temp = tempfile.TemporaryDirectory()
    self.addCleanup(temp.cleanup)
    self.root = Path(temp.name).resolve()
    self.main = self.root / ".claude"
    self.lane = self.root / ".claude-accounts/second"
    self.lane.parent.mkdir(mode=0o700)
    for home in (self.main, self.lane):
      home.mkdir(mode=0o700)
      for name in (".agent-kit.lock", ".agent-kit.refresh.lock"):
        (home / name).touch(mode=0o600)
      (home / "fixture").write_text("{}")
    (self.main / "projects").mkdir()
    (self.lane / "projects").symlink_to(self.main / "projects")
    self.configure(email="second@example.test")
    self.inventory = self.root / ".config/agent-kit/claude-accounts.json"
    self.inventory.parent.mkdir(parents=True)
    self.register()
    self.cache = self.root / "cache/agent-quota/report-v3.json"
    self.companion = Path(str(self.cache) + ".claude-homes-v1.json")
    binary = self.root / "claude"
    binary.write_text(FAKE)
    binary.chmod(0o700)
    self.env = dict(HOME=str(self.root), PATH=os.environ["PATH"],
                    CLAUDE_BIN=str(binary), CODEX_BIN="/missing",
                    XDG_CACHE_HOME=str(self.root / "cache"),
                    PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")

  def register(self, single=False):
    accounts = {"primary": dict(role="default", run=True)}
    if not single:
      accounts["second"] = dict(role="lane", run=False)
    self.inventory.write_text(json.dumps(dict(version=1, accounts=accounts)))

  def configure(self, **settings):
    (self.lane / "fixture").write_text(json.dumps(settings))

  def command(self, *args, code=0, binary="agent-quota", session=None):
    result = subprocess.run([sys.executable, BIN / binary, *args],
                            env=self.env, cwd=self.root, capture_output=True,
                            input=json.dumps(session), text=True, timeout=15)
    self.assertEqual(result.returncode, code, result.stderr or result.stdout)
    self.stderr = result.stderr
    return result.stdout

  def report(self, *args, **kwargs):
    return json.loads(self.command("claude", *args, **kwargs))

  def test_views_cache_and_identity(self):
    report = self.report("--strict")
    self.assertEqual(report["claude_accounts"], {})
    second = report["claude_homes"]["second"]
    self.assertEqual(second["account"]["label"], "second@example.test")
    self.assertEqual(second, json.loads(
      self.companion.read_text())["homes"]["second"])
    self.assertNotIn("claude_homes", json.loads(self.cache.read_text()))
    for flag in ("--brief", "--verbose"):
      view = self.command("claude", flag, "--cached")
      for word in ("first@example.test", "second@example.test", "[OFF]"):
        self.assertIn(word, view)
    self.assertIn("Claude s…", self.command("claude", "--brief", "--cached"))
    timeline = self.report("--timeline", "--json", "--cached")
    self.assertEqual({e["account"] for e in timeline["events"]},
                     {"first@example.test", "second@example.test"})
    tmux = self.command("tmux", "1", "200", binary="agent-status")
    for word in ("f…", "s… off", "Fable"):
      self.assertIn(word, tmux)
    compact = self.command("tmux", "1", "120", "--max-width", "40",
                           binary="agent-status")
    self.assertNotEqual(tmux, compact)
    self.assertNotIn("claude_homes", json.loads(
      self.command("codex", "--cached", code=1)))
    self.register(single=True)
    self.assertNotIn("f…", self.command("claude", "--brief", "--cached"))

  def test_lock_and_signed_out_preserve_only_history(self):
    old = self.report()["claude_homes"]["second"]
    with (self.lane / ".agent-kit.lock").open() as fd:
      fcntl.flock(fd, fcntl.LOCK_EX)
      busy = self.report("--strict", code=1)["claude_homes"]["second"]
    self.configure(on=False)
    for service in (busy, self.report()["claude_homes"]["second"],
                    self.report("--cached")["claude_homes"]["second"]):
      self.assertTrue(service["last_known"])
      self.assertEqual(service["account"], old["account"])
      self.assertTrue(service["limits"][0]["last_observation"]["last_known"])
      self.assertEqual(service["data_status"], "unavailable")

  def test_shared_email_plan_and_org(self):
    self.configure()
    self.report()
    view = self.command("claude", "--brief", "--cached")
    self.assertIn("p…", view)
    self.assertIn("s…", view)
    for settings in (dict(plan="pro"), dict(plan="pro", org="other")):
      self.configure(**settings)
      service = self.report()["claude_homes"]["second"]
      self.assertEqual(service["refresh"]["status"], "succeeded")
      self.assertEqual(len(service["limits"][0]["history"]), 1)

  def test_ambiguous_session_and_native_limits(self):
    self.report()
    self.env["CLAUDE_CONFIG_DIR"] = str(self.lane)
    session = dict(transcript_path=str(self.lane / "projects/repo/a.jsonl"),
                   rate_limits={"seven_day": {"used_percentage": 41}})
    def render():
      return self.command("claude", binary="agent-status", session=session)
    self.assertIn("59%", render())
    self.assertNotIn("80%", render())
    session["transcript_path"] = str(self.root / "unregistered/a.jsonl")
    self.assertIn("?", render())
    self.assertNotIn("80%", render())

  def test_serial_refresh(self):
    self.configure(delay=0.3)
    with subprocess.Popen([sys.executable, BIN / "agent-quota", "claude",
                           "--strict", "--no-cache"], env=self.env,
                          cwd=self.root, stdout=subprocess.DEVNULL) as first:
      self.report("--strict", "--no-cache")
      self.assertEqual(first.wait(timeout=10), 0)

  def test_auth_and_redirects(self):
    self.configure(dir=str(self.main))
    self.assertFalse(self.report()["claude_homes"]["second"]["limits"])
    self.assertFalse((self.lane / "writing").exists())
    self.configure()
    settings = self.lane / "settings.json"
    settings.write_text('{"apiKeyHelper":"untrusted"}')
    self.assertFalse(self.report()["claude_homes"]["second"]["limits"])
    settings.write_text('{"env":{"ANTHROPIC_PROFILE":"other"}}')
    self.assertFalse(self.report()["claude_homes"]["second"]["limits"])
    settings.write_text("{}")
    (self.lane / ".credentials.json").symlink_to(self.root / "other")
    self.assertFalse(self.report()["claude_homes"]["second"]["limits"])
    self.assertFalse((self.lane / "writing").exists())

  def test_policy_classes(self):
    runpy.run_path(str(BIN / "agent-quota"))
    import agent_claude_auth as auth
    with patch.dict(os.environ, self.env, clear=True):
      home = auth.claude_inventory()[0]
      for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
                  "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS",
                  "ANTHROPIC_CONFIG_DIR", "ANTHROPIC_PROFILE",
                  "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_SCOPES",
                  "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
                  "CLAUDE_SECURESTORAGE_CONFIG_DIR",
                  "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID",
                  "CLAUDE_CODE_USE_MANTLE", "CLAUDE_CODE_USE_FOUNDRY",
                  "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD"):
        with self.subTest(key=key), self.assertRaises(auth.Refused):
          auth.environment(home, {key: "x"}, self.root)
      profile = self.root / ".config/anthropic/configs/default.json"
      profile.parent.mkdir(parents=True)
      profile.touch()
      with self.assertRaises(auth.Refused):
        auth.environment(home, {}, self.root)

  def test_background_and_stale_companion(self):
    self.command("--agents", "--agent-refresh")
    self.assertTrue(self.companion.exists())
    os.utime(self.companion, (1, 1))
    main = runpy.run_path(str(BIN / "agent-status"))["main"]
    with patch.dict(os.environ, self.env, clear=True), patch(
        "subprocess.Popen") as spawn, patch("builtins.print"):
      main(["tmux", "1"])
      spawn.assert_called_once()

  def test_only_verified_enabled_default_can_summarize(self):
    self.env["CLAUDE_CONFIG_DIR"] = str(self.lane)
    report = self.report()
    account = report["services"]["claude_code"]["account"]
    runpy.run_path(str(BIN / "agent-quota"))
    import agent_quota_agents as agents
    binaries = {"claude": self.env["CLAUDE_BIN"], "registered_claude": account}
    with patch.dict(os.environ, self.env, clear=True):
      with agents.summary_options("claude", binaries, self.root) as options:
        self.assertNotIn("CLAUDE_CONFIG_DIR", options["env"])
        self.assertTrue(options["pass_fds"])
      (self.main / "fixture").write_text('{"org":"changed"}')
      with self.assertRaisesRegex(agents.claude_auth.Refused,
                                  "^claude_identity_changed$"):
        with agents.summary_options("claude", binaries, self.root):
          self.fail("changed default")
      data = json.loads(self.inventory.read_text())
      data["accounts"]["primary"]["run"] = False
      self.inventory.write_text(json.dumps(data))
      with self.assertRaisesRegex(agents.claude_auth.Refused,
                                  "^claude_default_unavailable$"):
        with agents.summary_options("claude", binaries, self.root):
          self.fail("disabled default")

  def test_single_home_fallback_and_deadline(self):
    report = self.report("--claude-file", str(self.root / ".claude.json"))
    self.assertNotIn("claude_homes", report)
    self.assertIn("--claude-file", self.stderr)
    self.configure(delay=2)
    result = self.report("--claude-timeout", "0.8", "--strict", code=1)
    self.assertFalse(result["claude_homes"]["second"]["limits"])
    self.inventory.write_text("{}")
    self.assertNotIn("claude_homes", self.report("--cached"))
    self.assertIn("agent-kit/claude-accounts.json", self.stderr)

  def test_worktree_common_policy(self):
    main = self.root / "repo"
    gitdir = main / ".git/worktrees/topic"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..")
    (self.root / ".git").write_text("gitdir: " + str(gitdir))
    (main / ".claude").mkdir()
    (main / ".claude/settings.local.json").write_text(
      '{"forceLoginGatewayUrl":"https://example.invalid"}')
    result = self.report(code=1)
    self.assertFalse(result["claude_homes"]["second"]["limits"])
    self.assertFalse((self.main / "calls").exists())

  def test_explicit_default_directory_never_borrows_default_quota(self):
    self.report()
    session = dict(transcript_path=str(self.main / "projects/repo/a.jsonl"))

    def render():
      return self.command("claude", binary="agent-status", session=session)

    self.assertIn("80%", render())
    self.env["CLAUDE_CONFIG_DIR"] = str(self.main)
    self.assertEqual(render().strip(), "Claude ?")
    session["rate_limits"] = {"five_hour": {"used_percentage": 37}}
    line = render()
    self.assertIn("5h 63%", line)
    self.assertNotIn("80%", line)
    self.assertNotIn("Fable", line)
    self.assertNotIn("f…", line)

  def test_worker_skips_unrefreshable_claude_only(self):
    main = runpy.run_path(str(BIN / "agent-quota"))["main"]
    args = ["--agents", "--agent-refresh"]
    report = self.report()
    # Keep Codex eligible and current so only Claude could force a refresh.
    service = report["services"]["claude_code"]
    report["services"]["codex"] = {"limits": service["limits"],
                                   "account": service["account"]}
    with (patch.dict(os.environ, self.env, clear=True),
          patch.dict(main.__globals__, cached_quota_report=lambda *a: report,
                     codex_rpc=lambda **kw: {},
                     codex_snapshot_account=lambda *a: service["account"]),
          patch.dict(main.__globals__, refresh_quota_report=lambda *a:
                     self.fail("unexpected refresh"))):
      def blocked():
        self.assertEqual(main(args), 0)

      with (self.main / ".agent-kit.lock").open() as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        blocked()
        # The quota reader can leave an unavailable or stale reading behind.
        service["refresh"]["status"] = "failed"
        blocked()
      data = json.loads(self.inventory.read_text())
      data["accounts"]["primary"]["run"] = False
      self.inventory.write_text(json.dumps(data))
      blocked()
      self.register()
      alias = self.root / "alias"
      alias.symlink_to(self.lane)
      with patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(alias)):
        blocked()
      self.inventory.write_text("{}")
      blocked()

      requested = []
      def refresh(options, *args):
        requested.append(options.provider)
        return report

      with patch.dict(main.__globals__, refresh_quota_report=refresh):
        report["services"]["codex"]["limits"] = []
        main(args)
        self.register()
        report["services"]["codex"]["limits"] = service["limits"]
        main(args)
        self.assertEqual(requested, ["codex", "all"])
