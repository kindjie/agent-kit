"""Registered Antigravity CLI quota, entirely in disposable homes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tests.test_agent_quota import AGENT_QUOTA as quota
from tests.test_agent_status import AGENT_STATUS as status, strip_tmux_styles
import agent_agy_auth as auth

FAKE = r"""#!/usr/bin/env python3
import fcntl, json, os, sys, time
from pathlib import Path

root = Path(os.environ["FIXTURE"])
assert Path.home() == root
assert os.environ["AGENT_KIT_HOOKS"] == "off"
assert os.environ["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
args = sys.argv[1:]
lane = args[0].startswith("--gemini_dir=")
assert os.getenv("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") == ("1" if lane else None)
home = Path(args.pop(0).split("=", 1)[1]) if lane else root / ".gemini"
if args == ["usage"]:
  assert lane and not list(home.iterdir())
  with (root / "qualified").open("a") as f:
    print("probe", file=f)
  log = home / "antigravity-cli/log"
  log.mkdir(parents=True)
  text = ("Using file-based token storage because "
          "AGY_CLI_FORCE_FILE_TOKEN_STORAGE is set")
  (log / "cli").write_text(os.getenv("PROBE_LOG", text))
  sys.exit("Please sign in")

for name in (".agent-kit.lock", ".agent-kit.refresh.lock"):
  lock = (home / name).open()
  try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except BlockingIOError:
    continue
  raise AssertionError("missing lock")
fixture = json.loads((home / "fixture").read_text())
with (home / "calls").open("a") as f:
  print(args[0], file=f)
if args == ["login", "--status"]:
  if lane and fixture.get("signed_out"):
    sys.exit("Error: not signed in; run 'agy login' to sign in")
  email = fixture.get("email", "b@example.test" if lane else "a@example.test")
  if fixture.get("change") and (home / "used").exists():
    email = "changed@example.test"
  print(f"Signed in as {email} (Google OAuth).")
  sys.exit()
if args == ["usage", "--json"]:
  (home / "used").touch()
  assert list(home.glob("*deadlines*")) or list(home.glob(".*deadlines*"))
  guard = (home / "writing").open("a")
  fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
  time.sleep(fixture.get("delay", 0))
  name = "usage"
  def bucket(group, window, fraction):
    return dict(id=group+"-"+window, window=window,
                remaining_fraction=fraction, reset_time=int(time.time())+3600)
  data = dict(groups=[dict(buckets=[bucket("gemini","weekly",
    fixture.get("gemini", 0.61)),
    bucket("3p","weekly",1),bucket("gemini","5h",
    fixture.get("gemini5h", 0.03))])])
  if fixture.get("weekly_only"):
    data["groups"][0]["buckets"] = data["groups"][0]["buckets"][:1]
else:
  assert "/credits" in args
  if fixture.get("fail_credit"):
    sys.exit(1)
  name = "credits"
  data = dict(remaining_credits=15)
print(json.dumps(dict(status="SUCCESS",num_turns=fixture.get("turns",0),
  usage=dict(total_tokens=0),command=dict(name=name,data=data))))
"""


class RegisteredAgy(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name).resolve()
    self.main = self.root / ".gemini"
    self.lane = self.root / ".agy-accounts/second"
    self.lane.parent.mkdir(mode=0o700)
    self.exe = self.root / "agy"
    self.exe.write_text(FAKE)
    self.exe.chmod(0o700)
    for home in self.main, self.lane:
      home.mkdir(mode=0o700)
      for name in ".agent-kit.lock", ".agent-kit.refresh.lock":
        (home / name).touch(mode=0o600)
      (home / "fixture").write_text("{}")
    self.inventory = self.root / ".config/agent-kit/agy-accounts.json"
    self.inventory.parent.mkdir(parents=True)
    self.register()
    self.env = dict(HOME=str(self.root), FIXTURE=str(self.root),
                    PATH=os.environ["PATH"], AGY_BIN=str(self.exe),
                    CLAUDE_BIN="/missing", CODEX_BIN="/missing",
                    XDG_CACHE_HOME=str(self.root / "cache"))
    stack = ExitStack()
    self.addCleanup(stack.close)
    stack.enter_context(patch.dict(os.environ, self.env, clear=True))
    stack.enter_context(patch.object(auth, "real_home", return_value=self.root))
    stack.enter_context(patch.object(auth, "supported", return_value=True))
    self.cache = quota.default_cache_path()
    self.companion = Path(str(self.cache) + ".antigravity-homes-v1.json")

  def register(self, run=True, **extra):
    accounts = {"main": dict(role="default", run=True),
                "second": dict(role="lane", run=run,
                               email="ignored@example.test", **extra)}
    self.inventory.write_text(json.dumps(dict(version=1, accounts=accounts)))
    self.inventory.chmod(0o600)

  def command(self, *args, code=0):
    output = io.StringIO()
    with patch("sys.stdout", output):
      self.assertEqual(quota.main(["antigravity", *args]), code,
                       output.getvalue())
    return output.getvalue()

  def read(self, *args, code=0):
    return json.loads(self.command(*args, code=code))

  def test_verified_cache_and_views(self):
    report = self.read("--strict")
    lane = report["antigravity_homes"]["second"]
    self.assertEqual(lane["account"]["label"], "b@example.test")
    self.assertEqual(lane["identity_status"], "verified")
    self.assertFalse(lane.get("credits"))
    self.assertEqual(report["services"]["antigravity"]["credits"][0]
                     ["balance"], "15")
    self.assertNotIn("ignored@", self.companion.read_text())
    self.assertNotIn("second", json.loads(self.cache.read_text()))
    self.assertNotIn("antigravity_homes", json.loads(self.cache.read_text()))
    self.assertEqual(self.companion.stat().st_mode & 0o777, 0o600)
    self.exe.unlink()
    for view in "--brief", "--verbose":
      text = self.command("--cached", view)
      self.assertIn("b@example.test", text)
      self.assertIn("Antigravity b… Gemini weekly", text)
      self.assertIn("Antigravity a… C/G weekly", text)
    events = self.read("--cached", "--timeline", "--json")["events"]
    self.assertEqual({event["account"] for event in events},
                     {"a@example.test", "b@example.test"})
    self.assertNotIn("antigravity_homes", quota.select_services(report, "codex"))

  def test_probe_cache_and_replacement(self):
    self.read()
    self.read("--no-cache")
    calls = self.root / "qualified"
    self.assertEqual(calls.read_text(), "probe\n")
    replacement = self.root / "replacement"
    replacement.write_text(FAKE + "\n")
    replacement.chmod(0o700)
    replacement.replace(self.exe)
    os.environ["PROBE_LOG"] = "invalid"
    failed = self.read("--strict", code=1)
    self.assertTrue(failed["antigravity_homes"]["second"]["last_known"])
    self.assertEqual(calls.read_text(), "probe\nprobe\n")
    os.environ["PROBE_LOG"] = auth.FORCED_LOG + " " + str(self.main)
    self.assertFalse(self.read("--no-cache")["antigravity_homes"]
                     ["second"]["limits"])
    with patch.object(auth, "supported", return_value=False):
      self.read("--strict", code=1)
    self.assertEqual(calls.read_text().count("probe"), 3)

  def test_environment_settings_identity(self):
    for key in auth.OVERRIDES | {"AGY_CDE_NEW", "AGY_LLM_GATEWAY_URL"}:
      with self.subTest(key=key), self.assertRaises(auth.Refused):
        auth.check_env({key: ""})
    for key in "modelProvider", "ModelProvider", "gateway":
      with self.assertRaises(auth.Refused):
        auth.check_settings({key: ""})
    valid = b"Signed in as user@example.test (Google OAuth)."
    self.assertEqual(auth.identity(valid+b"\n"), "user@example.test")
    for raw in (valid+b"\n\n", valid+b"\x00", valid+b"\xff",
                valid.replace(b"user", b"bad\tuser"), valid+b"X"*4096,
                valid.replace(b"Google OAuth", b"ADC"),
                valid.replace(b"user@", b""), valid[:-1]):
      with self.assertRaises(auth.Refused):
        auth.identity(raw)

  def configure(self, **kwargs):
    (self.lane / "fixture").write_text(json.dumps(kwargs))

  def test_identity_change_stale_and_duplicate(self):
    lane = self.read()["antigravity_homes"]["second"]
    (self.lane / "used").unlink()
    self.configure(change=True)
    stale = self.read("--strict", code=1)["antigravity_homes"]["second"]
    self.assertTrue(stale["last_known"])
    self.assertEqual(stale["account"], lane["account"])
    self.assertTrue(stale["limits"][0]["last_observation"]["last_known"])
    self.assertFalse(quota.has_usable_current_value(stale))
    self.configure(email="a@example.test")
    dup = self.read("--strict", code=1)["antigravity_homes"]["second"]
    self.assertFalse(quota.has_usable_current_value(dup))
    self.assertIn("duplicate", str(dup["warnings"]))
    self.configure(email="new@example.test")
    fresh = self.read()["antigravity_homes"]["second"]
    self.assertEqual(len(fresh["limits"][0]["history"]), 1)

  def test_source_and_disabled(self):
    self.register(False)
    disabled = self.read("--strict", code=1)
    self.assertFalse((self.root / "qualified").exists())
    self.assertFalse((self.lane / "calls").exists())
    self.assertIn("off", strip_tmux_styles(status.render_tmux(disabled, 120)))
    self.register()
    os.environ["AGENT_QUOTA_ANTIGRAVITY_SOURCE"] = "statusline"
    self.assertTrue(self.read()["antigravity_homes"]["second"]["limits"])
    self.register(False)
    self.assertTrue(self.read("--cached", code=1)["antigravity_homes"]
                    ["second"]["last_known"])
    os.environ["AGENT_QUOTA_ANTIGRAVITY_SOURCE"] = "off"
    self.assertNotIn("antigravity_homes", self.read("--cached", code=1))
    self.assertNotIn("antigravity_homes", self.read(code=1))

  def test_credit_failure_and_separate_cooldowns(self):
    self.register(credits=True)
    self.configure(fail_credit=True)
    self.assertTrue(self.read()["antigravity_homes"]["second"]["limits"])
    self.read()
    self.assertEqual((self.lane / "calls").read_text().count("--log-file"), 1)
    self.configure(turns=1)
    self.read("--strict", code=1)
    self.configure()
    self.assertTrue(self.read()["antigravity_homes"]["second"]["last_known"])
    self.assertEqual((self.main / "calls").read_text().count("usage"), 4)

  def test_locks_across_caches(self):
    with (self.lane / ".agent-kit.lock").open() as lock:
      fcntl.flock(lock, fcntl.LOCK_EX)
      self.read("--strict", code=1)
      self.assertFalse((self.lane / "calls").exists())
    self.configure(delay=.18)
    with ThreadPoolExecutor(2) as pool:
      def collect(path):
        args = type("Args", (), {"provider": "antigravity"})
        return quota.collect_agy_homes(args, path, {})[1]["second"]
      for service in pool.map(collect, (self.cache, None)):
        self.assertEqual(service["data_status"], "complete")
    self.assertEqual((self.lane / "calls").read_text().splitlines(),
                     ["login", "usage", "login"] * 2)

  def record(self, path):
    payload = dict(product="antigravity", email="a@example.test",
                   transcript_path=str(path),
                   quota={"gemini-weekly": {"remaining_fraction": .5}})
    with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(
        json.dumps(payload).encode()))):
      self.assertEqual(quota.main(
        ["antigravity", "--record-antigravity-statusline"]), 0)

  def test_two_lanes_in_all_readers(self):
    other = self.lane.parent / "extra"
    other.mkdir(mode=0o700)
    for name in ".agent-kit.lock", ".agent-kit.refresh.lock":
      (other / name).touch(mode=0o600)
    (other / "fixture").write_text('{"email":"c@example.test"}')
    data = json.loads(self.inventory.read_text())
    data["accounts"]["extra"] = dict(role="lane", run=True)
    self.inventory.write_text(json.dumps(data))
    self.assertEqual([home.label for home in auth.agy_inventory()],
                     ["main", "extra", "second"])
    report = self.read("--strict")
    self.assertEqual(list(report["antigravity_homes"]), ["extra", "second"])
    self.assertTrue(all(s["identity_status"] == "verified"
                        for s in report["antigravity_homes"].values()))
    with patch("sys.stdout", io.StringIO()) as out, patch.object(
        status, "trigger_refresh"):
      self.assertEqual(status.main(["tmux", "1", "160"]), 0)
    for label in ("a…", "b…", "c…"):
      self.assertIn(label, out.getvalue())
    self.record(self.main / "file")
    self.assertTrue(quota.statusline_cache_path().exists())

  def test_resolved_default_transcript_root(self):
    actual = self.root / "state"
    self.main.rename(actual)
    self.main.symlink_to(actual)
    (actual / "escape").symlink_to(self.lane)
    self.record(self.main / "escape/file")
    self.assertFalse(self.cache.parent.exists())
    self.record(actual / "file")
    self.assertTrue(quota.statusline_cache_path().exists())

  def test_additional_billing_routing_and_version_overrides(self):
    for key in ("AGY_BUSINESS_PAYGO_TIER", "AGY_DEV_UI_URL",
                "AGY_CLI_VERSION_OVERRIDE", "AGY_CLI_MODEL_EXPERIMENT_PROFILES",
                "AGY_CLI_MODEL_EXPERIMENT_PROFILE", "AGY_ENABLE_HUB"):
      with self.subTest(key=key), self.assertRaisesRegex(
          auth.Refused, "agy_auth_override"):
        auth.check_env({key: "1"})

  def test_successful_probe_releases_inherited_locks(self):
    # This helper closes stdout but retains both lock descriptors. It
    # exits on its own if a failing implementation leaves it running.
    helper = """
import subprocess, sys
child = subprocess.Popen(
  [sys.executable, "-c", "import time; time.sleep(3)"],
  close_fds=False, stdout=subprocess.DEVNULL)
print(child.pid)
"""
    home = auth.agy_inventory()[1]
    with auth.home_locks(home, time.monotonic()+5) as fds:
      pid = int(auth.run([sys.executable, "-c", helper], os.environ,
                         fds, time.monotonic()+5))
    try:
      for refresh in (True, False):
        with auth.locked(home.lock(refresh), wait_until=time.monotonic()+1):
          pass
    except auth.Refused:
      try:
        os.kill(pid, 9)
      except ProcessLookupError:
        pass
      raise

  def test_wait_timeout_after_stdout_eof(self):
    code = "import os, time; os.close(1); time.sleep(10)"
    with self.assertRaisesRegex(auth.Refused, "^agy_timeout$"):
      auth.run([sys.executable, "-c", code], os.environ, (), time.monotonic()+1)

  def test_usage_reserves_time_for_identity(self):
    with patch.object(auth, "run", wraps=auth.run) as run:
      service = quota.agy_verified(auth.agy_inventory()[0])
    self.assertEqual(service["identity_status"], "verified")
    first, usage, credits, last = run.call_args_list
    self.assertEqual(usage.args[0][-2:], ["usage", "--json"])
    self.assertEqual(first.args[3], last.args[3])
    self.assertLessEqual(usage.args[3], last.args[3] - 5)
    self.assertLessEqual(credits.args[3], last.args[3] - 5)

  def test_hook_rejects_ambiguous_transcript_before_cache(self):
    for path in (self.lane / "file", self.main / "../outside", "relative"):
      self.record(path)
    with patch.dict(os.environ, {auth.FORCE: "1"}):
      self.record(self.main / "file")
    self.assertFalse(self.cache.parent.exists())
    self.record(self.main / "file")
    self.assertTrue(quota.statusline_cache_path().exists())

  def test_width_and_privacy(self):
    report = self.read()
    for sid in "claude_code", "codex":
      report["services"][sid] = dict(service_id=sid, limits=[])
    for width, budget in [(120, 40), (100, 30), (180, 100)]:
      text = strip_tmux_styles(status.render_tmux(
        report, width, max_width=budget, hide_cg_above_99=True))
      self.assertLessEqual(len(text), budget, text)
      self.assertNotIn("@", text)
      self.assertEqual(text.count("Agy"), 1)
      self.assertNotIn("C/G", text)
      self.assertIn("5h", text)
      if width >= 120:
        for label in "a…", "b…":
          self.assertIn(label, text)

  def test_background_and_stale_companion(self):
    self.assertEqual(quota.main(["--agents", "--agent-refresh"]), 0)
    self.assertTrue(self.companion.exists())
    os.utime(self.companion, (1, 1))
    with (patch("subprocess.Popen") as spawn,
          patch("sys.stdout", io.StringIO()) as out):
      status.main(["tmux", "1", "120", "--max-width", "40"])
    spawn.assert_called_once()
    self.assertIn("Agy", out.getvalue())
    self.assertNotIn("@example.test", out.getvalue())

  def test_default_source_does_not_filter_lanes(self):
    self.read()
    os.environ["AGENT_QUOTA_ANTIGRAVITY_SOURCE"] = "statusline"
    text = self.command("--cached", "--brief")
    self.assertIn("b@example.test", text)
    self.assertNotIn("a@example.test", text)
    lane = self.read("--cached")["antigravity_homes"]["second"]
    self.assertEqual(lane["source_mode"], "cli")

  def test_timeout_cleans_up_and_preserves_locks(self):
    self.configure(delay=10)
    home = auth.agy_inventory()[1]
    with auth.home_locks(home, time.monotonic()+5) as fds:
      env = auth.environment(home, os.environ)
      home.deadlines.touch(mode=0o600)
      with self.assertRaisesRegex(auth.Refused, "agy_timeout"):
        auth.run([self.exe, *home.prefix, "usage", "--json"], env,
                 fds, time.monotonic()+.5)
    with auth.home_locks(home, time.monotonic()+1, exclusive=True):
      self.assertTrue((home.path / "used").exists())

  def test_pin_and_state_redirects(self):
    home = auth.agy_inventory()[1]
    with auth.session(home, time.monotonic()+10) as (exe, env, fds, key):
      self.exe.unlink()
      self.exe.write_text("replacement")
      self.assertEqual(auth.fingerprint(exe), key)
      self.assertEqual(auth.signed_in(exe, home, env, fds, time.monotonic()+5),
                       "b@example.test")
    home.cli.symlink_to(self.main)
    with self.assertRaises(auth.Refused):
      auth.environment(home, os.environ)

  def test_synthetic_tmux_overflow_keeps_urgent_home(self):
    report = self.read()
    service = report["services"]["antigravity"]
    for sid in ("claude_code", "codex"):
      report["services"][sid] = dict(service_id=sid, limits=[])
    for index in range(8):
      name = f"demo-{index}"
      report["antigravity_homes"][name] = dict(
        service, registration=dict(label=name, role="lane", run=False))
    for budget in (20, 40):
      text = strip_tmux_styles(status.render_tmux(
        report, 80+budget, max_width=budget))
      self.assertIn("5h", text)
      self.assertIn("+", text)
      self.assertLessEqual(len(text), budget)
      self.assertNotIn("@", text)

  def test_single_unavailable_and_combined_providers(self):
    report = self.read()
    primary = report["services"]["antigravity"]
    lone = dict(report, antigravity_homes={},
                services={"antigravity": dict(primary, limits=[])})
    text = strip_tmux_styles(status.render_tmux(lone, 120))
    self.assertEqual(text.count("Agy"), 1)
    self.assertIn("?", text)
    for sid in "claude_code", "codex":
      provider = "claude" if sid == "claude_code" else sid
      limits = [dict(primary["limits"][0],
                     bucket=dict(id="main", scope_kind="account", name="demo"))]
      report["services"][sid] = dict(primary, service_id=sid, limits=limits)
      other = report["antigravity_homes"]["second"]
      report[provider+"_homes"] = {
        "second": dict(other, service_id=sid, limits=limits)}
    for width in (100, 120, 160, 220):
      text = strip_tmux_styles(status.render_tmux(
        report, width, max_width=width-80, hide_cg_above_99=True))
      self.assertLessEqual(len(text), width-80)
      self.assertIn("Agy", text)
      self.assertIn("5h", text)
      self.assertNotIn("@", text)
      self.assertNotIn("C/G", text)

  def test_hiding_cg_keeps_a_healthy_gemini_reading(self):
    for home in self.main, self.lane:
      (home / "fixture").write_text(json.dumps(
        dict(gemini=0.995, gemini5h=0.997)))
    report = self.read()
    text = strip_tmux_styles(status.render_tmux(
      report, 220, hide_cg_above_99=True))
    self.assertNotIn("C/G", text)
    for label in "a…", "b…":
      self.assertRegex(text, label + r"G\S*\d+%")

  def test_signed_out_lane_is_named(self):
    self.configure(signed_out=True)
    lane = self.read(code=0)["antigravity_homes"]["second"]
    self.assertIn("agy_signed_out", json.dumps(lane))

  def test_single_weekly_is_complete(self):
    self.configure(weekly_only=True)
    lane = self.read("--strict")["antigravity_homes"]["second"]
    self.assertEqual(lane["data_status"], "complete")
    self.assertEqual([item["limit_id"] for item in lane["limits"]],
                     ["antigravity:gemini:weekly"])

  def test_invalid_inventory_falls_back(self):
    self.inventory.write_text("{}")
    with patch("sys.stderr", io.StringIO()) as err:
      self.assertIsNone(auth.agy_inventory())
      self.assertIsNone(auth.agy_inventory())
      self.assertEqual(err.getvalue().count("Warning"), 1)
      self.assertIn("agent-kit/agy-accounts.json", err.getvalue())
