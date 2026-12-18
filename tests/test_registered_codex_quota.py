"""Registered Codex homes through the CLI, cache, timeline and tmux."""

import fcntl
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
BASELINE = "ca18091d7d571677b69c8ad9999df9bd15ad3229"

# Run the real entry points with a reproducible clock in both revisions.
DRIVER = """
from datetime import datetime
import runpy
import sys

script, clock, *args = sys.argv[1:]
mod = runpy.run_path(script)
entry = mod['main']
entry.__globals__['utc_now'] = lambda: datetime.fromisoformat(clock)
if script.endswith('agent-status'):
  entry.__globals__['trigger_refresh'] = lambda *paths: None
sys.exit(entry(args))
"""

FAKE_CODEX = """#!/usr/bin/env python3
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

fixtures = Path(__file__).parent
assert sys.argv[1:] == ['app-server']
settings = json.loads((fixtures / 'fixture.json').read_text())
home = Path(os.environ['CODEX_HOME'])
desktop = fixtures / 'home' / '.codex'
lane = fixtures / 'home' / '.codex-accounts' / 'lane-one'
assert home in (desktop, lane)
key = 'desktop-demo' if home == desktop else 'lane-one'
with (fixtures / 'calls').open('a') as calls:
  calls.write(key + '\\n')
if home == lane and not settings.get('custom'):
  with (lane / '.agent-kit.lock').open('rb') as lock:
    try:
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      pass
    else:
      raise AssertionError('lane probe must hold the launcher lock')

if home == lane and settings.get('keep_pipe_open'):
  with (fixtures / 'pipe-child.lock').open('wb') as guard:
    fcntl.flock(guard, fcntl.LOCK_EX)
    subprocess.Popen(
      [sys.executable, '-c', 'import time; time.sleep(5)'],
      stdin=subprocess.DEVNULL, pass_fds=(guard.fileno(),))

address = settings.get(key + '-email', key + '@example.test')
for line in sys.stdin:
  request = json.loads(line)
  method = request['method']
  if method == 'initialized':
    continue
  if method == 'account/read':
    assert request['params'] == {'refreshToken': False}
  if home == lane and request['id'] > 1:
    time.sleep(settings.get('rpc_delay', 0))
  response = {'id': request['id'], 'result': {}}
  if method == 'account/read':
    response['result'] = {
      'account': {'type': 'chatgpt', 'email': address, 'planType': 'pro'},
    }
  if method == 'account/rateLimits/read':
    if settings.get('offline') == key:
      response = {'id': request['id'], 'error': {'message': address}}
    elif settings.get('empty') == key:
      response['result'] = {
        'accountId': settings.get(key + '-id', 'workspace-' + key),
      }
    else:
      response['result'] = {
        'accountId': settings.get(key + '-id', 'workspace-' + key),
        'rateLimits': {
          'limitId': 'codex',
          'primary': {'usedPercent': settings.get(key, 25 if home == desktop else 4),
                      'windowDurationMins': 10080, 'resetsAt': 1787434200},
          'credits': {'hasCredits': True, 'unlimited': False,
                      'balance': str(settings.get(key + '-credits', 90))},
        },
      }
  if method == 'account/usage/read':
    response = {'id': request['id'], 'error': {'message': address}}
  print(json.dumps(response), flush=True)
"""


class RegisteredCodexQuotaTest(unittest.TestCase):
  clock = "2026-08-19T21:30:00+00:00"

  def setUp(self):
    temporary = tempfile.TemporaryDirectory()
    self.addCleanup(temporary.cleanup)
    self.root = Path(temporary.name).resolve()
    self.home = self.root / "home"
    self.desktop = self.home / ".codex"
    self.lane = self.home / ".codex-accounts" / "lane-one"
    self.desktop.mkdir(parents=True, mode=0o700)
    self.lane.parent.mkdir(mode=0o700)
    self.lane.mkdir(mode=0o700)
    self.lock = self.lane / ".agent-kit.lock"
    self.lock.touch(mode=0o600)
    self.fake = self.root / "fake-codex"
    self.fake.write_text(FAKE_CODEX)
    self.fake.chmod(0o700)
    self.config = self.root / "config" / "agent-kit" / "codex-accounts.json"
    self.config.parent.mkdir(parents=True)
    self.cache = self.root / "cache" / "agent-quota" / "report-v3.json"
    self.registered_cache = self.cache.with_name(
      self.cache.name + ".codex-homes-v1.json")
    self.env = {
      "PATH": os.environ["PATH"], "HOME": str(self.home),
      "TZ": "UTC", "LANG": "en_US.UTF-8", "PYTHONUTF8": "1",
      "TMPDIR": str(self.root), "XDG_CONFIG_HOME": str(self.config.parents[1]),
      "XDG_CACHE_HOME": str(self.cache.parents[1]),
      "XDG_DATA_HOME": str(self.root / "data"),
      "XDG_STATE_HOME": str(self.root / "state"),
      "CODEX_HOME": str(self.desktop), "CODEX_BIN": str(self.fake),
      "PYTHONDONTWRITEBYTECODE": "1",
    }
    self.settings()

  def inventory(self, run=False):
    data = {"version": 1, "accounts": {
      "desktop-demo": {"role": "legacy-desktop", "run": True,
                       "email": "private-desktop@example.test"},
      "lane-one": {"role": "lane", "run": run,
                   "email": "private-lane@example.test", "ignored": [1]},
    }}
    self.config.write_text(json.dumps(data))
    self.config.chmod(0o600)
    return data

  def settings(self, **data):
    (self.root / "fixture.json").write_text(json.dumps(data))

  def cli(self, *args, script="agent-quota", source=ROOT, clock=None):
    return subprocess.run(
      [sys.executable, "-c", DRIVER, str(source / "bin" / script),
       clock or self.clock, *args],
      env=self.env, cwd=self.root, capture_output=True, timeout=35,
    )

  def document(self, *args, clock=None, status=0):
    result = self.cli("codex", *args, clock=clock)
    self.assertEqual(result.returncode, status, result.stderr.decode())
    return json.loads(result.stdout)

  def calls(self):
    path = self.root / "calls"
    return path.read_text().splitlines() if path.exists() else []

  def called(self):
    """Homes are read concurrently, so only the set of calls is fixed."""
    return sorted(self.calls())

  def test_live_cached_brief_and_tmux_keep_the_disabled_unreachable_row(self):
    self.inventory()
    self.env.pop("CODEX_HOME")
    self.settings(offline="lane-one")
    doc = self.document("--json")
    lane = doc["codex_homes"]["lane-one"]
    self.assertEqual(lane["registration"], {
      "label": "lane-one", "role": "lane", "run": False,
    })
    self.assertEqual(lane["data_status"], "unavailable")
    self.assertEqual(self.document("--cached"), doc)
    strict = self.document("--cached", "--strict", status=1)
    self.assertEqual(strict, doc)
    brief = self.cli("codex", "--cached", "--brief").stdout.decode()
    # Homes are named by short account abbreviations; the account lines
    # give each one's full identity.
    self.assertIn("Codex account d… (last checked): "
                  "desktop-demo@example.test", brief)
    self.assertIn("Codex account l… [OFF] (last checked): "
                  "lane-one@example.test", brief)
    self.assertRegex(brief, r"Codex d… weekly +75% +3d 0h +Surplus")
    self.assertRegex(brief, r"Codex l… \[OFF\] +UNKNOWN +— +Unavailable")
    self.assertRegex(brief, r"Codex d… +90\.00")
    self.assertNotIn("desktop-demo ", brief)
    self.assertNotIn("lane-one ", brief)
    for width, rendered in (
        ("120", "Codex d…▲75% l… off? │ "),
        ("80", "Cx d…▲75% l… off? │ ")):
      output = self.cli("tmux", "fixture", width, script="agent-status")
      self.assertEqual(output.returncode, 0, output.stderr.decode())
      self.assertEqual(re.sub(r"#\[[^]]*\]", "", output.stdout.decode()),
                       rendered)
    for output in (json.dumps(doc), brief, self.cache.read_text()):
      self.assertNotIn("private-", output)
      self.assertNotIn("workspace-", output)
    self.assertNotIn("Token lookup failed: lane-one@example.test", brief)
    self.assertEqual(self.called(), ["desktop-demo", "lane-one"])

  def test_shared_lane_is_read_without_mutation_and_exclusive_is_skipped(self):
    self.inventory()
    doc = self.document()
    self.assertEqual(doc["codex_homes"]["lane-one"]["data_status"], "complete")
    with self.lock.open("rb") as lock:
      fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
      doc = self.document()
      self.assertEqual(doc["codex_homes"]["lane-one"]["data_status"], "complete")
      fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
      doc = self.document()
      lane = doc["codex_homes"]["lane-one"]
      self.assertEqual(lane["refresh"]["error"]["code"], "codex_home_busy")
      self.assertEqual(lane["limits"][0]["last_observation"]["freshness"], "stale")
      self.assertTrue(lane["last_known"])
      self.assertEqual(lane["data_status"], "unavailable")
    self.assertEqual(sorted(p.name for p in self.lane.iterdir()),
                     [".agent-kit.lock"])
    self.assertEqual(self.called(), ["desktop-demo"] * 3 + ["lane-one"] * 2)

  def test_per_home_history_recovers_after_failure_and_rejects_identity_change(self):
    self.inventory(run=True)
    same_account = {"lane-one-id": "workspace-desktop-demo",
                    "lane-one-email": "desktop-demo@example.test"}
    self.settings(**same_account)
    self.document()
    self.settings(offline="lane-one", **same_account)
    self.document()
    self.settings(**same_account, **{
      "desktop-demo": 27, "lane-one": 21,
      "desktop-demo-credits": 89, "lane-one-credits": 80,
    })
    doc = self.document(clock="2026-08-19T22:00:00+00:00")
    desktop, lane = doc["services"]["codex"], doc["codex_homes"]["lane-one"]
    for service, expected, rates in (
        (desktop, [25, 27], (4, 2)), (lane, [4, 21], (34, 20))):
      limit = service["limits"][0]
      self.assertEqual([point["used_percent"] for point in limit["history"]],
                       expected)
      self.assertEqual(limit["burn"]["rate_percent_per_hour"], rates[0])
      self.assertEqual(service["credits"][0]["pace"]["rate_credits_per_hour"],
                       rates[1])
    timeline = self.document("--cached", "--timeline", "--compact",
                             clock="2026-08-19T22:00:00+00:00")
    # One login in both homes: only the labels tell them apart.
    self.assertEqual({(e["account"], e["active"]) for e in timeline["events"]},
                     {("desktop-demo", True), ("lane-one", True)})
    self.settings(**{"lane-one-id": "new-workspace"})
    doc = self.document(clock="2026-08-19T22:20:00+00:00")
    lane = doc["codex_homes"]["lane-one"]
    self.assertEqual(len(lane["limits"][0]["history"]), 1)

  def test_repeated_id_less_reads_keep_identity_downgrade(self):
    self.inventory()
    self.document()
    for minute in ("22:00", "22:20", "22:40"):
      self.settings(**{"lane-one-id": None, "lane-one": 30})
      doc = self.document(clock="2026-08-19T%s:00+00:00" % minute)
      lane = doc["codex_homes"]["lane-one"]
      codes = [w["code"] for w in lane["warnings"]]
      self.assertIn("codex_identity_downgrade", codes, minute)
      self.assertIsNone(lane["account"]["key"], minute)
      self.assertEqual(len(lane["limits"][0]["history"]), 1, minute)

  def test_changed_login_with_same_quota_id_starts_new_history(self):
    self.inventory()
    self.document()
    self.settings(**{"lane-one-email": "replacement@example.test",
                     "lane-one": 93, "lane-one-credits": 4})
    doc = self.document(clock="2026-08-19T22:00:00+00:00")
    lane = doc["codex_homes"]["lane-one"]
    self.assertEqual(lane["account"]["label"], "replacement@example.test")
    self.assertEqual([point["used_percent"]
                      for point in lane["limits"][0]["history"]], [93])
    self.assertIsNone(lane["limits"][0]["burn"]["rate_percent_per_hour"])
    self.assertIsNone(lane["credits"][0]["pace"]["rate_credits_per_hour"])
    self.settings(**{"lane-one": 9})
    doc = self.document(clock="2026-08-19T22:20:00+00:00")
    self.assertEqual(len(doc["codex_homes"]["lane-one"]["limits"][0]["history"]),
                     1)

  def test_registered_desktop_does_not_inherit_legacy_history(self):
    self.settings(**{"desktop-demo": 4})
    self.document()
    replacement = {"desktop-demo-email": "replacement@example.test"}
    self.settings(**replacement, **{"desktop-demo": 93})
    self.document(clock="2026-08-19T21:50:00+00:00")
    self.inventory()
    self.settings(**replacement, **{"desktop-demo": 94})
    doc = self.document(clock="2026-08-19T22:00:00+00:00")
    desktop = doc["services"]["codex"]
    self.assertEqual(desktop["account"]["label"], "replacement@example.test")
    self.assertEqual([point["used_percent"]
                      for point in desktop["limits"][0]["history"]], [94])
    self.assertIsNone(desktop["limits"][0]["burn"]["rate_percent_per_hour"])
    legacy = json.loads(self.cache.read_bytes())["services"]["codex"]
    self.assertEqual([point["used_percent"]
                      for point in legacy["limits"][0]["history"]], [4, 93, 94])

  def test_empty_reading_with_same_quota_id_is_stale_and_has_no_pace(self):
    self.inventory()
    self.document()
    self.settings(empty="lane-one")
    clock = "2026-08-19T21:30:30+00:00"
    live = self.document(clock=clock)
    cached = self.document("--cached", clock=clock)
    for report in (live, cached):
      lane = report["codex_homes"]["lane-one"]
      self.assertEqual(lane["data_status"], "unavailable")
      self.assertEqual(lane["refresh"]["status"], "failed")
      limit = lane["limits"][0]
      self.assertEqual(limit["last_observation"]["freshness"], "stale")
      self.assertEqual(limit["pace"]["state"], "unknown")
      self.assertIsNone(limit["burn"]["rate_percent_per_hour"])
      self.assertIsNone(lane["credits"][0]["pace"]["rate_credits_per_hour"])

  def test_disabled_credit_row_names_the_off_account(self):
    self.inventory()
    result = self.cli("codex", "--brief")
    self.assertEqual(result.returncode, 0, result.stderr.decode())
    self.assertRegex(result.stdout.decode(), r"Codex l… \[OFF\] +90\.00")

  def test_tmux_hide_above_99_applies_to_each_registered_account(self):
    self.inventory()
    self.settings(**{"desktop-demo": 1, "lane-one": 0})
    self.document()
    sidecar = json.loads(self.registered_cache.read_bytes())
    lane = sidecar["homes"]["lane-one"]
    lane["limits"][0]["last_observation"]["remaining_percent"] = 99.0004
    self.registered_cache.write_text(json.dumps(sidecar))
    for width, prefix in (("120", "Codex"), ("80", "Cx")):
      output = self.cli("tmux", "fixture", width, "--hide-cg-above-99",
                        script="agent-status")
      self.assertEqual(output.returncode, 0, output.stderr.decode())
      self.assertEqual(re.sub(r"#\[[^]]*\]", "", output.stdout.decode()),
                       f"{prefix} d…▲99% │ ")

  def test_antigravity_hide_above_99_matches_legacy_raw_threshold(self):
    baseline = self.baseline()
    self.document()
    report = json.loads(self.cache.read_bytes())
    limit, = report["services"]["codex"]["limits"]
    limit["bucket"]["id"] = "3p"
    limit["last_observation"]["remaining_percent"] = 99.0004
    report["services"] = {"antigravity": {"source_mode": "cli", "limits": [limit]}}
    self.cache.write_text(json.dumps(report))
    args = ("tmux", "fixture", "120", "--hide-cg-above-99")
    previous = self.cli(*args, script="agent-status", source=baseline)
    current = self.cli(*args, script="agent-status")
    self.assertEqual(previous.stdout, b"")
    self.assertEqual((current.returncode, current.stdout),
                     (previous.returncode, previous.stdout))

  def test_mixed_version_reports_and_rewrites_preserve_lane_history(self):
    baseline = self.baseline()
    self.inventory()
    raw_before = self.cli("codex", "--compact", source=baseline)
    self.assertEqual(raw_before.returncode, 0, raw_before.stderr.decode())
    expected_legacy = self.cache.read_bytes()
    expected_cached = self.cli("codex", "--cached", "--compact", source=baseline)
    self.document()
    self.assertEqual(self.cache.read_bytes(), expected_legacy)
    registered_before = self.registered_cache.read_bytes()
    old_cached = self.cli("codex", "--cached", "--compact", source=baseline)
    self.assertEqual(old_cached.stdout, expected_cached.stdout)
    old_status = self.cli("tmux", "fixture", "120", script="agent-status",
                          source=baseline)
    self.assertEqual(re.sub(r"#\[[^]]*\]", "", old_status.stdout.decode()),
                     "Codex ▲75% │ ")

    clock = "2026-08-19T22:00:00+00:00"
    self.settings(**{"desktop-demo": 30, "lane-one": 9})
    old_refresh = self.cli("codex", "--compact", source=baseline, clock=clock)
    self.assertEqual(old_refresh.returncode, 0, old_refresh.stderr.decode())
    expected_legacy = self.cache.read_bytes()
    self.assertEqual(self.registered_cache.read_bytes(), registered_before)
    still_registered = self.document("--cached", clock=clock)
    lane = still_registered["codex_homes"]["lane-one"]
    self.assertEqual(lane["limits"][0]["last_observation"]["remaining_percent"],
                     96)
    doc = self.document(clock=clock)
    self.assertEqual(self.cache.read_bytes(), expected_legacy)
    lane = doc["codex_homes"]["lane-one"]
    self.assertEqual([point["used_percent"]
                      for point in lane["limits"][0]["history"]], [4, 9])
    self.settings(offline="desktop-demo")
    failed = self.document(clock=clock)
    self.assertTrue(failed["services"]["codex"]["last_known"])
    old_cached = self.cli("codex", "--cached", "--compact", source=baseline,
                          clock=clock)
    old_desktop = json.loads(old_cached.stdout)["services"]["codex"]
    self.assertEqual(old_desktop["limits"], [])
    self.assertNotIn("last_known", old_desktop)

  def test_legacy_cache_lists_unchecked_homes_and_applies_inventory_edits(self):
    self.document()
    old_cache = self.cache.read_bytes()
    self.inventory()
    doc = self.document("--cached", status=1)
    self.assertIsNone(doc["services"]["codex"]["account"])
    self.assertEqual(doc["codex_homes"]["lane-one"]["limits"], [])
    self.assertNotIn("@example.test", json.dumps(doc))
    self.assertEqual(self.cache.read_bytes(), old_cache)
    doc = self.document(clock="2026-08-19T21:50:00+00:00")
    self.assertEqual(len(doc["services"]["codex"]["limits"][0]["history"]), 1)
    self.assertEqual(len(doc["codex_homes"]["lane-one"]["limits"][0]["history"]), 1)
    changed = self.inventory(run=True)
    self.assertTrue(self.document("--cached")["codex_homes"]["lane-one"]
                    ["registration"]["run"])
    del changed["accounts"]["lane-one"]
    self.config.write_text(json.dumps(changed))
    self.assertEqual(self.document("--cached")["codex_homes"], {})

  def test_invalid_inventory_keeps_legacy_output_and_report_bytes(self):
    commands = [
      ("agent-quota", ("codex", "--compact")),
      ("agent-quota", ("codex", "--cached", "--brief")),
      ("agent-status", ("tmux", "fixture", "120")),
    ]
    expected = [self.cli(*args, script=script) for script, args in commands]
    cache = self.cache.read_bytes()

    def compare():
      for (script, args), before in zip(commands, expected):
        with self.subTest(script=script, args=args):
          after = self.cli(*args, script=script)
          self.assertEqual(after.returncode, before.returncode)
          self.assertEqual(after.stdout, before.stdout)
          self.assertEqual(len(after.stderr.splitlines()), 1)
          self.assertIn(b"codex-accounts.json", after.stderr)
          self.assertIn(b"Check that it is valid version 1 JSON", after.stderr)
          self.assertIn(b'ls -ld "${XDG_CONFIG_HOME:-$HOME/.config}',
                        after.stderr)
          self.assertNotIn(b"bad@example.test", after.stderr)
      self.assertEqual(self.cache.read_bytes(), cache)
      self.assertFalse(self.registered_cache.exists())

    self.config.write_text('{"version": 1, "accounts": {"bad@example.test": {}}}')
    with self.subTest(inventory="malformed"):
      compare()
    self.config.unlink()
    self.config.mkdir()
    with self.subTest(inventory="unreadable"):
      compare()

  def test_lane_deadline_includes_rpc_time_and_pipe_cleanup(self):
    self.inventory()
    self.document()
    for settings in ({"rpc_delay": 0.45}, {"keep_pipe_open": True}):
      with self.subTest(settings=settings):
        self.settings(**settings)
        started = time.monotonic()
        doc = self.document("--timeout", "1.5")
        self.assertLess(time.monotonic() - started, 4)
        lane = doc["codex_homes"]["lane-one"]
        self.assertEqual(lane["data_status"], "unavailable")
        self.assertTrue(lane["last_known"])
        self.assertEqual(lane["refresh"]["error"]["code"], "codex_home_timeout")
        with self.lock.open("rb") as lock:
          fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if "keep_pipe_open" in settings:
          with (self.root / "pipe-child.lock").open("rb") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)

  def test_tmux_names_homes_by_shortest_unique_account_abbreviation(self):
    self.inventory()

    def status():
      self.document()
      results = []
      for width in ("120", "80"):
        result = self.cli("tmux", "fixture", width, script="agent-status")
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        results.append(re.sub(r"#\[[^]]*\]", "", result.stdout.decode()))
      return results

    self.settings(**{"desktop-demo-email": "dev@example.test",
                     "lane-one-email": "dev@example.com"})
    self.assertEqual(status(), ["Codex d…t▲75% d…m off▲96% │ ",
                                "Cx d…t▲75% d…m off▲96% │ "])
    timeline = self.document("--cached", "--timeline", "--compact")
    self.assertEqual({(e["account"], e["quota"]) for e in timeline["events"]},
                     {("dev@example.test", "Codex d…t"),
                      ("dev@example.com", "Codex d…m")})
    text = self.cli("codex", "--cached", "--timeline").stdout.decode()
    self.assertIn("Codex d…t", text)
    self.assertNotIn("desktop-demo", text)
    # One login in two homes cannot tell them apart: use the home labels.
    self.settings(**{"desktop-demo-email": "same@example.test",
                     "lane-one-email": "same@example.test"})
    self.assertEqual(status()[0], "Codex d…▲75% l… off▲96% │ ")
    sidecar = json.loads(self.registered_cache.read_bytes())
    sidecar["homes"]["lane-one"]["account"].pop("label")
    self.registered_cache.write_text(json.dumps(sidecar))
    result = self.cli("tmux", "fixture", "120", script="agent-status")
    self.assertEqual(re.sub(r"#\[[^]]*\]", "", result.stdout.decode()),
                     "Codex s…▲75% l… off▲96% │ ")

  def test_probe_does_not_create_the_lane_lock(self):
    self.inventory()
    self.lock.unlink()
    doc = self.document()
    self.assertEqual(doc["codex_homes"]["lane-one"]["data_status"], "unavailable")
    self.assertFalse(self.lock.exists())
    self.assertEqual(self.calls(), ["desktop-demo"])

  def test_explicit_custom_home_matches_baseline_and_probes_that_home(self):
    baseline = self.baseline()
    self.inventory()
    self.settings(custom=True)
    self.env["CODEX_HOME"] = str(self.lane)
    args = ("codex", "--compact", "--no-cache")
    before = self.cli(*args, source=baseline)
    after = self.cli(*args)
    self.assertEqual((after.returncode, after.stdout, after.stderr),
                     (before.returncode, before.stdout, before.stderr))
    self.assertEqual(after.returncode, 0)
    self.assertNotIn(b"codex_homes", after.stdout)
    self.assertEqual(self.calls(), ["lane-one", "lane-one"])
    self.assertEqual(json.loads(after.stdout)["services"]["codex"]["account"]
                     ["label"], "lane-one@example.test")

  def baseline(self):
    try:
      archive = subprocess.run(
        ["git", "archive", BASELINE, "bin"], cwd=ROOT, env=self.env,
        capture_output=True, check=True, timeout=15,
      ).stdout
    except subprocess.CalledProcessError as exc:
      if b"not a valid object" in exc.stderr:
        self.skipTest("ca18091 comparison requires repository history")
      raise
    baseline = self.root / "baseline"
    baseline.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
      (baseline / "bin").mkdir()
      for item in tar:
        if item.isfile():
          with tar.extractfile(item) as stream:
            (baseline / "bin" / Path(item.name).name).write_bytes(stream.read())
    return baseline

  def test_no_inventory_bytes_match_baseline(self):
    baseline = self.baseline()

    def run_modes(source):
      results = []
      for script, args in (
          ("agent-quota", ("codex", "--compact")),
          ("agent-quota", ("codex", "--cached")),
          ("agent-quota", ("codex", "--cached", "--brief")),
          ("agent-quota", ("codex", "--cached", "--verbose")),
          ("agent-quota", ("codex", "--cached", "--timeline", "--compact")),
          ("agent-status", ("tmux", "fixture", "120")),
          ("agent-status", ("tmux", "fixture", "80")),
          ("agent-quota", ("--models", "--codex-models-file", "models.json"))):
        result = self.cli(*args, script=script, source=source)
        results.append((result.returncode, result.stdout, result.stderr))
      caches = {p.name: p.read_bytes() for p in self.cache.parent.iterdir()}
      return results, caches

    (self.root / "models.json").write_text(json.dumps({"models": [{
      "slug": "fixture", "supported_reasoning_levels": [{"effort": "high"}],
    }]}))
    self.env["CLAUDE_BIN"] = str(self.root / "missing-claude")
    expected, old_caches = run_modes(baseline)
    self.assertEqual([item[0] for item in expected], [0] * len(expected))
    for path in self.cache.parent.iterdir():
      path.unlink()
    self.assertEqual(run_modes(ROOT), (expected, old_caches))
