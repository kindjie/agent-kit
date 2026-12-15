from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.test_agent_quota import AGENT_QUOTA, NOW, RESET
from tests.test_agent_status import AGENT_STATUS, strip_tmux_styles


def bucket(native_id, window, fraction, reset=RESET):
  return {
    "id": native_id, "window": window, "remaining_fraction": fraction,
    "reset_time": reset,
  }


EPOCH = "1970-01-01T00:00:00Z"


def usage_data():
  return {"groups": [
    {"name": "Gemini Models", "buckets": [
      bucket("gemini-weekly", "weekly", 0.65),
      bucket("gemini-5h", "5h", 0.05, "2026-08-20T01:00:00Z"),
    ]},
    {"name": "Claude and GPT models", "buckets": [
      bucket("3p-weekly", "weekly", 1, EPOCH),
    ]},
  ]}


def command_result(command, data, *, turns=0, tokens=0):
  return json.dumps({
    "status": "SUCCESS", "num_turns": turns, "usage": {"total_tokens": tokens},
    "command": {"name": command, "data": data},
    "response": "excluded fixture diagnostic",
  })


class AntigravityQuotaTests(unittest.TestCase):
  def setUp(self):
    self.env = patch.dict(os.environ, {}, clear=True)
    self.env.start()
    self.addCleanup(self.env.stop)
    self.root = tempfile.TemporaryDirectory()
    self.addCleanup(self.root.cleanup)
    self.cache = Path(self.root.name) / "quota" / "report-v3.json"
    self.agy = Path(self.root.name) / "agy"
    self.agy.touch(mode=0o700)
    self.cache_root = patch.object(
      AGENT_QUOTA, "default_cache_path", return_value=self.cache,
    )
    self.cache_root.start()
    self.addCleanup(self.cache_root.stop)

  def record(self, at=NOW):
    payload = {
      "product": "antigravity", "email": "fixture@example.test",
      "quota": {"gemini-weekly": {
        "remaining_fraction": 0.42, "reset_time": RESET,
      }},
    }
    with patch.object(AGENT_QUOTA, "utc_now", return_value=at):
      AGENT_QUOTA.record_antigravity_statusline(io.BytesIO(
        json.dumps(payload).encode("utf-8"),
      ))

  @contextlib.contextmanager
  def cli(self, usage, credits=None, *, version="1.5.18"):
    def run(executable, arguments, timeout):
      if arguments == ["--version"]:
        return version
      return {
        "/help": command_result("help", {"commands": [
          {"name": "usage"}, {"name": "credits"},
        ]}),
        "/usage": usage,
        "/credits": credits or command_result("credits", {"remaining_credits": 0}),
      }[arguments[arguments.index("-p") + 1]]

    with patch.object(AGENT_QUOTA.shutil, "which", return_value=str(self.agy)), \
        patch.object(AGENT_QUOTA, "agy_run", side_effect=run) as probe:
      yield probe

  def assert_commands(self, run, *commands):
    arguments = [call.args[1] for call in run.call_args_list]
    self.assertEqual([args[args.index("-p") + 1] if "-p" in args else args[0]
                      for args in arguments], list(commands))

  def test_missing_cli_is_unavailable(self):
    with patch.object(AGENT_QUOTA.subprocess, "Popen") as run:
      service = AGENT_QUOTA.get_antigravity(now=NOW, executable="")
    run.assert_not_called()
    self.assertEqual(service["service_id"], "antigravity")
    self.assertEqual(service["data_status"], "unavailable")
    self.assertIsNone(service["account"])

  def test_headless_query_is_unbound_and_renders_separate_buckets(self):
    with self.cli(
      command_result("usage", usage_data()),
      command_result("credits", {"remaining_credits": 0, "upgrade_uri": "discard"}),
      version="1.5.25",
    ) as run:
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    self.assertEqual(service["data_status"], "complete")
    self.assert_commands(run, "/usage", "/credits")
    self.assertEqual(service["identity_status"], "unverified")
    self.assertIsNone(service["account"])
    self.assertEqual(service["credits"][0]["balance"], "0")
    self.assertEqual(service["limits"][2]["last_observation"]["reset_at"], None)
    weekly, short, third_party = service["limits"]
    self.assertEqual(weekly["bucket"], short["bucket"])
    self.assertNotEqual(weekly["bucket"], third_party["bucket"])
    self.assertTrue(all(item["non_additive"] for item in service["limits"]))
    document = {
      "schema_version": 3, "generated_at": AGENT_QUOTA.iso_utc(NOW),
      "services": {"antigravity": service},
    }
    rendered = AGENT_QUOTA.render_brief(document)
    self.assertIn("identity not verified", rendered)
    self.assertIn("Antigravity Gemini 5h", rendered)
    self.assertIn("0.00", rendered)
    self.assertNotIn("excluded fixture diagnostic", json.dumps(document))
    self.assertNotIn("upgrade_uri", json.dumps(document))
    events = AGENT_QUOTA.timeline_document(document)["events"]
    self.assertTrue(events)
    self.assertTrue(all(event["provider"] == "antigravity" for event in events))
    tmux = strip_tmux_styles(AGENT_STATUS.render_tmux(document, 160, now=NOW))
    self.assertIn("Agy G5h·5%", tmux)

  def test_invalid_usage_is_refused_and_skipped_on_next_refresh(self):
    malformed = usage_data()
    malformed["groups"][0]["buckets"][0]["reset_time"] = (
      "0001-01-01T00:00:00+01:00"
    )
    for label, response in {
      "non-json": "{",
      "missing groups": command_result("usage", {}),
      "empty buckets": command_result("usage", {"groups": [{"buckets": []}]}),
      "invalid bucket among valid ones": command_result("usage", malformed),
      "nonzero turns": command_result("usage", usage_data(), turns=1),
      "nonzero tokens": command_result("usage", usage_data(), tokens=1),
      "wrong command": command_result("other", usage_data()),
    }.items():
      with self.subTest(label=label):
        # Give each case a distinct executable to avoid an earlier refusal.
        self.agy.write_text(label)
        with self.cli(response) as run:
          first = AGENT_QUOTA.get_antigravity(now=NOW)
          second = AGENT_QUOTA.get_antigravity(now=NOW + timedelta(minutes=6))
        for service in (first, second):
          self.assertEqual(service["data_status"], "unavailable")
          self.assertEqual(service["limits"], [])
          self.assertEqual(service["refresh"]["error"]["code"],
                           "antigravity_usage_failed")
        self.assert_commands(run, "/usage")

  def test_cli_requires_window_but_statusline_can_omit_it(self):
    self.record()
    self.assertEqual(AGENT_QUOTA.get_antigravity(now=NOW)["source_mode"],
                     "statusline")
    data = usage_data()
    del data["groups"][0]["buckets"][0]["window"]
    with self.cli(command_result("usage", data)) as run, \
        patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "cli"}):
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    self.assertEqual(service["refresh"]["error"]["code"],
                     "antigravity_usage_failed")
    self.assert_commands(run, "/usage")

  def test_failed_probe_can_retry_when_cooldown_expires(self):
    with self.cli(command_result("usage", {})) as run:
      AGENT_QUOTA.get_antigravity(now=NOW)
      AGENT_QUOTA.get_antigravity(now=NOW + timedelta(hours=1))
    self.assert_commands(run, "/usage", "/usage")

  def test_credits_need_their_own_command_result_and_balance(self):
    for result in (
      command_result("other", {"remaining_credits": 2}),
      command_result("credits", {"remaining_credits": 2}, tokens=1),
      command_result("credits", {"remaining_credits": True}),
      command_result("credits", {}),
    ):
      with self.subTest(result=result), \
          self.cli(command_result("usage", usage_data()), result) as run:
        self.agy.write_text(result, encoding="utf-8")
        service = AGENT_QUOTA.get_antigravity(now=NOW)
        self.assertEqual(service["data_status"], "complete")
        self.assertEqual(service["credits"], [])
        self.assert_commands(run, "/usage", "/credits")

  def test_failed_credits_cool_down_independently_of_usage(self):
    credits = command_result("credits", {"remaining_credits": 2}, turns=1)
    with self.cli(command_result("usage", usage_data()), credits) as run:
      for elapsed in (0, 5, 60):
        service = AGENT_QUOTA.get_antigravity(
          now=NOW + timedelta(minutes=elapsed),
        )
        self.assertEqual(service["data_status"], "complete")
        self.assertEqual(service["credits"], [])
    self.assert_commands(run, "/usage", "/credits", "/usage", "/usage", "/credits")

  def test_probe_cache_write_failure_prevents_dispatch(self):
    with self.cli(command_result("usage", {})) as run, \
        patch.object(AGENT_QUOTA, "write_cache", side_effect=PermissionError):
      for elapsed in (0, 5):
        service = AGENT_QUOTA.get_antigravity(
          now=NOW + timedelta(minutes=elapsed),
        )
        self.assertEqual(service["refresh"]["error"]["code"],
                         "antigravity_usage_cache_failed")
    run.assert_not_called()

  def test_deadline_survives_failure_to_clear_after_success(self):
    write = AGENT_QUOTA.write_cache
    writes = 0

    def write_once(path, data):
      nonlocal writes
      writes += 1
      if writes > 1:
        raise PermissionError
      write(path, data)

    with self.cli(command_result("usage", usage_data())) as run, \
        patch.object(AGENT_QUOTA, "write_cache", side_effect=write_once):
      first = AGENT_QUOTA.get_antigravity(now=NOW)
      second = AGENT_QUOTA.get_antigravity(now=NOW + timedelta(minutes=5))
    self.assertEqual(first["data_status"], "complete")
    self.assertEqual(second["data_status"], "unavailable")
    self.assert_commands(run, "/usage")

  def test_concurrent_refresh_cannot_probe_during_credits(self):
    overlapping = []

    def respond(executable, arguments, timeout):
      if "/usage" in arguments:
        return command_result("usage", usage_data())
      if not overlapping:
        overlapping.append(None)
        overlapping[0] = AGENT_QUOTA.get_antigravity(
          now=NOW, executable=str(self.agy),
        )
      return command_result("credits", {}, tokens=1)

    with patch.object(AGENT_QUOTA, "agy_run", side_effect=respond) as run:
      service = AGENT_QUOTA.get_antigravity(now=NOW, executable=str(self.agy))
    self.assertEqual(service["data_status"], "complete")
    self.assertEqual(overlapping[0]["refresh"]["error"]["code"],
                     "antigravity_usage_busy")
    self.assert_commands(run, "/usage", "/credits")

  def test_probe_cache_evicts_oldest_of_seventeen_failures(self):
    def respond(executable, arguments, timeout):
      if "/usage" in arguments:
        return command_result("usage", usage_data())
      return command_result("credits", {})

    binaries = [self.agy.with_name(f"agy-{index}") for index in range(17)]
    with patch.object(AGENT_QUOTA, "agy_run", side_effect=respond) as run:
      for executable in binaries:
        executable.touch(mode=0o700)
        AGENT_QUOTA.get_antigravity(now=NOW, executable=str(executable))
      run.reset_mock()
      for executable in (binaries[1], binaries[0]):
        AGENT_QUOTA.get_antigravity(now=NOW, executable=str(executable))
    self.assert_commands(run, "/usage", "/usage", "/credits")

  def test_executable_replacement_retries_after_failed_probe(self):
    original = self.agy
    replacement = original.with_suffix(".next")
    replacement.write_text("new executable", encoding="utf-8")
    replacement.chmod(0o700)
    original.write_text("old executable", encoding="utf-8")

    def run(executable, arguments, timeout):
      if Path(executable).read_text() == "old executable":
        self.assertIn("/usage", arguments)
        replacement.replace(original)
        self.assertEqual(Path(executable).read_text(), "old executable")
        return command_result("usage", {})
      if "/usage" in arguments:
        return command_result("usage", usage_data())
      self.assertIn("/credits", arguments)
      return command_result("credits", {"remaining_credits": 0})

    with patch.object(AGENT_QUOTA, "agy_run", side_effect=run) as fake:
      first = AGENT_QUOTA.get_antigravity(now=NOW, executable=str(original))
      second = AGENT_QUOTA.get_antigravity(now=NOW, executable=str(original))
    self.assertEqual(first["data_status"], "unavailable")
    self.assertEqual(second["data_status"], "complete")
    self.assert_commands(fake, "/usage", "/usage", "/credits")

  def test_command_validates_zero_turns_and_ignores_diagnostics(self):
    with patch.object(AGENT_QUOTA, "agy_run",
                      return_value=command_result("usage", usage_data(), turns=1)):
      with self.assertRaisesRegex(ValueError, "Unexpected Antigravity"):
        AGENT_QUOTA.agy_command("agy", "usage")
    script = ("import sys; assert not sys.stdin.buffer.read(); "
              "print('ignored', file=sys.stderr); sys.stdout.write('ok')")
    with patch.object(AGENT_QUOTA.subprocess, "Popen",
                      wraps=subprocess.Popen) as run:
      self.assertEqual(AGENT_QUOTA.agy_run(sys.executable, ["-c", script], 5), "ok")
    self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
    self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
    self.assertEqual(run.call_args.kwargs["env"]["AGENT_KIT_HOOKS"], "off")
    self.assertEqual(run.call_args.kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"],
                     "true")

  def test_output_limit_counts_utf8_bytes(self):
    script = "import os; os.write(1, 'é'.encode() * 16)"
    with patch.object(AGENT_QUOTA, "AGY_MAX_INPUT", 32):
      self.assertEqual(
        AGENT_QUOTA.agy_run(sys.executable, ["-c", script], 5), "é" * 16,
      )
    with patch.object(AGENT_QUOTA, "AGY_MAX_INPUT", 31):
      with self.assertRaises(ValueError):
        AGENT_QUOTA.agy_run(sys.executable, ["-c", script], 5)

  def test_output_over_limit_is_rejected_before_subprocess_exits(self):
    script = "import os, time; os.write(1, b'x' * 4096); time.sleep(30)"
    with patch.object(AGENT_QUOTA, "AGY_MAX_INPUT", 128):
      with self.assertRaises(ValueError):
        AGENT_QUOTA.agy_run(sys.executable, ["-c", script], 2)

  def test_extreme_reset_can_be_rendered_in_positive_time_zone(self):
    data = usage_data()
    first = data["groups"][0]["buckets"][0]
    first.update(remaining_fraction=0.05, reset_time="9999-12-31T23:59:59Z")
    with self.cli(command_result("usage", data)):
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    document = {"schema_version": 3, "generated_at": AGENT_QUOTA.iso_utc(NOW),
                "services": {"antigravity": service}}
    zone = timezone(timedelta(hours=1))
    with self.subTest(view="timeline"):
      rendered = AGENT_QUOTA.render_timeline(document, tz=zone)
      self.assertIn("Fri 31 Dec UTC", rendered)
      self.assertIn("23:59", rendered)
    with self.subTest(view="status"):
      observation = service["limits"][0]["last_observation"]
      rendered = AGENT_STATUS.format_observation(
        observation, now=NOW, local_tz=zone, compact=True,
      )
      self.assertEqual(rendered, "5%↻Dec31 23:59 UTC")

  def test_untouched_epoch_windows_show_full_without_a_reset_or_pace(self):
    data = usage_data()
    data["groups"][1]["buckets"].append(bucket("3p-5h", "5h", 1, EPOCH))
    with self.cli(command_result("usage", data)):
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    document = AGENT_QUOTA.reevaluate_document(
      {"schema_version": 3, "services": {"antigravity": service}}, NOW,
    )
    brief = AGENT_QUOTA.render_brief(document)
    verbose = AGENT_QUOTA.render_verbose(document)
    limits = [limit for limit in document["services"]["antigravity"]["limits"]
              if limit["bucket"]["id"] == "3p"]
    self.assertCountEqual([limit["window"]["label"] for limit in limits],
                          ["weekly", "5h"])
    for limit in limits:
      label = limit["window"]["label"]
      with self.subTest(window=label):
        observation = limit["last_observation"]
        self.assertEqual(observation["remaining_percent"], 100)
        self.assertIs(observation["window_not_started"], True)
        self.assertIsNone(observation["reset_at"])
        self.assertIsNone(limit["pace"]["reset_in_seconds"])
        self.assertEqual(limit["pace"]["state"], "unknown")
        self.assertRegex(brief, rf"Claude/GPT {label} +100% +— +Not started")
        self.assertIn(f"Claude/GPT {label}: 100% remaining", verbose)
    self.assertFalse(any(
      "Claude/GPT" in event["quota"]
      for event in AGENT_QUOTA.timeline_document(document)["events"]
    ))
    tmux = strip_tmux_styles(AGENT_STATUS.render_tmux(document, 160, now=NOW))
    self.assertIn("C/G·100%", tmux)

  def test_untouched_windows_without_a_reset_show_full(self):
    # agy usage --json reports an unused allowance as a whole fraction with
    # no reset time instead of the epoch placeholder.
    data = usage_data()
    data["groups"][1]["buckets"] = [bucket("3p-weekly", "weekly", 1, None),
                                    bucket("3p-5h", "5h", 1, None)]
    with self.cli(command_result("usage", data)):
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    document = AGENT_QUOTA.reevaluate_document(
      {"schema_version": 3, "services": {"antigravity": service}}, NOW,
    )
    limits = [limit for limit in document["services"]["antigravity"]["limits"]
              if limit["bucket"]["id"] == "3p"]
    self.assertEqual(len(limits), 2)
    for limit in limits:
      self.assertIs(limit["last_observation"]["window_not_started"], True)
      self.assertEqual(limit["last_observation"]["remaining_percent"], 100)
    self.assertRegex(AGENT_QUOTA.render_brief(document),
                     r"Claude/GPT weekly +100% +— +Not started")

  def test_a_used_window_without_a_reset_is_not_untouched(self):
    data = usage_data()
    data["groups"][1]["buckets"] = [bucket("3p-weekly", "weekly", 0.5, None)]
    with self.cli(command_result("usage", data)):
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    limit = next(limit for limit in service["limits"]
                 if limit["bucket"]["id"] == "3p")
    self.assertFalse(limit["last_observation"].get("window_not_started"))

  def test_cli_rejects_epoch_values_that_only_match_after_rounding(self):
    for reset, fraction in (
        (json.dumps(EPOCH), "0.99999999999999999"),
        ('"1970-01-01T00:00:00.500Z"', "0.25"),
        ('"1970-01-01T00:00:00.000000001Z"', "1"),
        ("0.000000001", "1"),
        ("0.99999999999999999", "0.25"),
    ):
      with self.subTest(reset=reset, fraction=fraction):
        self.agy.write_text(reset + fraction, encoding="utf-8")
        data = usage_data()
        data["groups"][1]["buckets"][0].update(
          reset_time="fixture-reset", remaining_fraction="fixture-fraction",
        )
        response = command_result("usage", data).replace(
          '"fixture-reset"', reset,
        ).replace('"fixture-fraction"', fraction)
        with self.cli(response) as run:
          service = AGENT_QUOTA.get_antigravity(now=NOW)
        self.assertEqual(service["data_status"], "unavailable")
        self.assertEqual(service["limits"], [])
        self.assert_commands(run, "/usage")

  def test_statusline_checks_epoch_before_normalizing_the_capture(self):
    def record(reset, fraction):
      payload = {
        "product": "antigravity", "email": "fixture@example.test",
        "quota": {"3p-weekly": {
          "reset_time": reset, "remaining_fraction": "fixture-fraction",
        }},
      }
      raw = json.dumps(payload).replace('"fixture-fraction"', fraction)
      with patch.object(AGENT_QUOTA, "utc_now", return_value=NOW):
        AGENT_QUOTA.record_antigravity_statusline(io.BytesIO(raw.encode("utf-8")))

    path = AGENT_QUOTA.statusline_cache_path()
    for reset, fraction in ((EPOCH, "0.99999999999999999"),
                            ("1970-01-01T00:00:00.500Z", "0.25")):
      with self.subTest(reset=reset, fraction=fraction):
        record(reset, fraction)
        self.assertFalse(path.exists())

    record("1970-01-01T01:00:00.000+01:00", "1.0000000000000000000")
    reading = AGENT_QUOTA.get_antigravity(now=NOW)
    observation = reading["limits"][0]["last_observation"]
    self.assertEqual(reading["source_mode"], "statusline")
    self.assertIs(observation["window_not_started"], True)
    self.assertEqual(observation["remaining_percent"], 100)
    self.assertIsNone(observation["reset_at"])

  def test_untouched_only_cli_report_exits_successfully(self):
    data = {"groups": [{"buckets": [
      bucket("3p-weekly", "weekly", 1, EPOCH),
      bucket("3p-5h", "5h", 1, EPOCH),
    ]}]}
    with self.cli(command_result("usage", data)) as run, \
        patch.object(AGENT_QUOTA, "utc_now", return_value=NOW):
      for flags in ([], ["--cached"]):
        with self.subTest(flags=flags), \
            contextlib.redirect_stdout(io.StringIO()) as out:
          status = AGENT_QUOTA.main(["antigravity", "--compact", *flags])
          service = json.loads(out.getvalue())["services"]["antigravity"]
          self.assertEqual(len(service["limits"]), 2)
          self.assertEqual(status, 0)
    self.assert_commands(run, "/usage", "/credits")

  def test_used_epoch_window_is_refused_even_among_valid_buckets(self):
    data = usage_data()
    data["groups"][1]["buckets"][0]["remaining_fraction"] = 0.999
    with self.cli(command_result("usage", data)) as run:
      service = AGENT_QUOTA.get_antigravity(now=NOW)
    self.assertEqual(service["data_status"], "unavailable")
    self.assert_commands(run, "/usage")

  def test_invalid_disabled_and_duplicate_windows(self):
    rows = usage_data()
    rows["groups"][0]["buckets"] += [
      bucket("gemini-weekly", "weekly", 0.8),
      bucket("3p-5h", "5h", float("nan")),
    ]
    rows["groups"][1]["buckets"][0]["disabled"] = True
    buckets, partial = AGENT_QUOTA.agy_usage(rows)
    self.assertTrue(partial)
    self.assertEqual([(b["group"], b["window"]) for b in buckets],
                     [("gemini", "5h")])
    self.assertIsNone(AGENT_QUOTA.agy_credit({"remaining_credits": False}, NOW))
    self.assertIsNone(AGENT_QUOTA.agy_credit({"remaining_credits": -1}, NOW))

  def test_auto_prefers_fresh_statusline_then_cli_at_freshness_limit(self):
    self.record()
    stale_at = NOW + timedelta(seconds=AGENT_QUOTA.AGY_FRESH_SECONDS)
    with self.cli(command_result("usage", usage_data())) as run:
      fresh = AGENT_QUOTA.get_antigravity(now=stale_at - timedelta(seconds=1))
      self.assertEqual(fresh["source_mode"], "statusline")
      run.assert_not_called()
      with patch.object(AGENT_QUOTA, "utc_now", return_value=stale_at), \
          contextlib.redirect_stdout(io.StringIO()) as out:
        self.assertEqual(AGENT_QUOTA.main(["antigravity", "--compact"]), 0)
    self.assert_commands(run, "/usage", "/credits")
    document = json.loads(out.getvalue())
    current = document["services"]["antigravity"]
    self.assertEqual(current["source_mode"], "cli")
    self.assertIsNone(current["account"])
    observed = current["limits"][0]["last_observation"]
    self.assertEqual(observed["observed_at"], AGENT_QUOTA.iso_utc(stale_at))
    self.assertEqual(observed["freshness"], "fresh")
    self.assertEqual(observed["remaining_percent"], 65)
    for source, visible in ((None, True), ("cli", True),
                            ("statusline", False), ("off", False)):
      env = {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": source} if source else {}
      with self.subTest(source=source), patch.dict(os.environ, env), \
          patch.object(AGENT_STATUS, "default_cache_path", return_value=self.cache), \
          patch.object(AGENT_STATUS, "trigger_refresh"), \
          patch.object(AGENT_STATUS, "render_tmux", return_value="") as render:
        AGENT_STATUS.main(["tmux", "fixture"])
        self.assertEqual(
          "antigravity" in render.call_args.args[0]["services"], visible,
        )

  def test_auto_keeps_stale_statusline_when_cli_is_missing_or_refused(self):
    self.record()
    later = NOW + timedelta(minutes=6)
    missing = AGENT_QUOTA.get_antigravity(now=later, executable="")
    with self.cli(command_result("usage", {}, turns=1)) as run:
      refused = AGENT_QUOTA.get_antigravity(now=later)
      skipped = AGENT_QUOTA.get_antigravity(now=later + timedelta(minutes=1))
    self.assert_commands(run, "/usage")
    for service in (missing, refused, skipped):
      self.assertEqual(service["source_mode"], "statusline")
      observation = service["limits"][0]["last_observation"]
      self.assertEqual(observation["observed_at"], AGENT_QUOTA.iso_utc(NOW))
      self.assertEqual(observation["freshness"], "stale")
      self.assertEqual(observation["remaining_percent"], 42)
    self.assertEqual(skipped["warnings"][0]["code"], "antigravity_usage_failed")

  def test_explicit_source_selects_only_the_requested_collector(self):
    self.record()
    later = NOW + timedelta(minutes=6)
    with self.cli(command_result("usage", usage_data())) as run:
      with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "statusline"}):
        statusline = AGENT_QUOTA.get_antigravity(now=later)
      with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "off"}):
        disabled = AGENT_QUOTA.get_antigravity(now=later)
      run.assert_not_called()
      with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "cli"}):
        cli = AGENT_QUOTA.get_antigravity(now=NOW)
        with patch.object(AGENT_QUOTA.shutil, "which", return_value=None):
          missing_cli = AGENT_QUOTA.get_antigravity(now=NOW)
    self.assertEqual(statusline["source_mode"], "statusline")
    self.assertEqual(disabled["refresh"]["error"]["code"],
                     "antigravity_source_disabled")
    self.assertEqual(cli["source_mode"], "cli")
    self.assertEqual(missing_cli["refresh"]["error"]["code"],
                     "antigravity_cli_missing")
    self.assert_commands(run, "/usage", "/credits")

  def test_statusline_binds_only_same_observation_and_keeps_timestamp(self):
    payload = {
      "product": "antigravity", "email": "fixture@example.test",
      "version": "1.5.23",
      "quota": {"gemini-weekly": bucket("gemini-weekly", "weekly", 1)},
      "transcript_path": "/example/private/transcript.jsonl",
      "model": {"display_name": "fixture raw input"},
    }

    def capture(at):
      with patch.object(AGENT_QUOTA, "utc_now", return_value=at):
        AGENT_QUOTA.record_antigravity_statusline(io.BytesIO(
          json.dumps(payload).encode("utf-8"),
        ))

    capture(NOW)
    payload["quota"]["gemini-weekly"]["reset_in_seconds"] = 42
    later = NOW + timedelta(minutes=10)
    capture(later)
    path = AGENT_QUOTA.statusline_cache_path()
    self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
    self.assertNotIn("transcript.jsonl", path.read_text())
    self.assertNotIn("fixture raw input", path.read_text())
    self.assertTrue(AGENT_QUOTA.antigravity_enabled({}))
    with patch.object(AGENT_QUOTA.shutil, "which", return_value=None), \
        patch.object(AGENT_QUOTA.subprocess, "Popen") as run:
      service = AGENT_QUOTA.get_antigravity(now=later)
      self.assertEqual(service["account"]["observed_at"], AGENT_QUOTA.iso_utc(NOW))
      self.assertEqual(service["account"]["plan"], "unknown")
      self.assertEqual(service["identity_status"], "last_observed")
      self.assertNotIn("credits", service)
      self.assertEqual(service["limits"][0]["last_observation"]["freshness"], "stale")
      payload["email"] = "other@example.test"
      payload["quota"]["gemini-weekly"]["remaining_fraction"] = 0.72
      capture(later)
      alternate = AGENT_QUOTA.get_antigravity(now=later)
      self.assertNotEqual(service["account"]["key"], alternate["account"]["key"])
      self.assertEqual(alternate["limits"][0]["last_observation"]["remaining_percent"],
                       72)
      payload["email"] = "fixture@example.test"
      payload["quota"]["gemini-weekly"]["remaining_fraction"] = 1.0
      payload["plan_tier"] = "Current Plan"
      later += timedelta(minutes=1)
      capture(later)
      old = AGENT_QUOTA.get_antigravity(now=later)
      self.assertEqual(old["account"]["key"], service["account"]["key"])
      self.assertEqual(old["account"]["observed_at"], AGENT_QUOTA.iso_utc(NOW))
      self.assertEqual(old["limits"][0]["last_observation"]["freshness"], "stale")
      self.assertEqual(old["account"]["plan"], "Current Plan")
    run.assert_not_called()
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "cli"}):
      self.assertEqual(AGENT_QUOTA.antigravity_source(), "cli")
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "off"}):
      self.assertFalse(AGENT_QUOTA.antigravity_enabled({}))
    path.unlink()
    with patch.object(AGENT_QUOTA.shutil, "which", return_value="/fixture/agy"):
      self.assertFalse(AGENT_QUOTA.antigravity_enabled({"antigravity": old}))

  def test_unbound_timeline_rows_do_not_merge_across_providers(self):
    events = [AGENT_QUOTA.timeline_event(
      NOW, 0, "exhausted", provider, provider=provider,
      account="account unknown", remaining=0,
    ) for provider in ("codex", "antigravity")]
    self.assertEqual(len(AGENT_QUOTA.merge_events(events)), 2)

  def test_antigravity_notification_omits_captured_identity(self):
    event = AGENT_QUOTA.timeline_event(
      NOW, 0, "reset", "Gemini", provider="antigravity",
      account="fixture@example.test", remaining=0,
    )
    rows = {AGENT_QUOTA.timeline_row_key(event): event}
    self.assertEqual(AGENT_QUOTA.timeline_alerts(rows, [], NOW, set()),
                     ["Gemini reset for Antigravity"])

  def test_explicit_selection_is_cached_without_spawning_and_opt_in_is_optional(self):
    self.assertFalse(AGENT_QUOTA.antigravity_enabled({}))
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "cli"}):
      self.assertTrue(AGENT_QUOTA.antigravity_enabled({}))
    buckets, partial = AGENT_QUOTA.agy_usage(usage_data())
    service = AGENT_QUOTA.agy_service(buckets, partial, "agy.print.usage", NOW, NOW)
    AGENT_QUOTA.write_cache(self.cache, {
      "schema_version": 3, "services": {
        "codex": {"limits": []}, "antigravity": service,
      },
    })
    with patch.object(AGENT_QUOTA, "utc_now", return_value=NOW), \
        patch.object(AGENT_QUOTA.subprocess, "Popen") as run, \
        contextlib.redirect_stdout(io.StringIO()) as out:
      result = AGENT_QUOTA.main(["antigravity", "--cached", "--compact"])
    run.assert_not_called()
    self.assertEqual(result, 0)
    self.assertEqual(list(json.loads(out.getvalue())["services"]), ["antigravity"])
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "off"}), \
        patch.object(AGENT_QUOTA.subprocess, "Popen") as run, \
        contextlib.redirect_stdout(io.StringIO()) as out:
      result = AGENT_QUOTA.main(["antigravity", "--cached", "--compact"])
    run.assert_not_called()
    self.assertEqual(result, 1)
    self.assertNotIn("antigravity", json.loads(out.getvalue())["services"])
    self.assertIn("antigravity", AGENT_QUOTA.load_cache(self.cache)["services"])

  def test_cli_retains_all_windows_and_tmux_shows_compact_weekly_groups(self):
    data = usage_data()
    data["groups"][0]["buckets"][0]["remaining_fraction"] = 0.654
    data["groups"][0]["buckets"][1]["remaining_fraction"] = 0.404
    data["groups"][1]["buckets"] = [
      bucket("3p-weekly", "weekly", 0.726), bucket("3p-5h", "5h", 0.595),
    ]
    buckets, partial = AGENT_QUOTA.agy_usage(data)
    service = AGENT_QUOTA.agy_service(buckets, partial, "agy.statusLine", NOW, NOW)
    service["account"] = {"label": "fixture@example.test", "plan": "fixture",
                          "observed_at": AGENT_QUOTA.iso_utc(NOW)}
    document = {"schema_version": 3, "generated_at": AGENT_QUOTA.iso_utc(NOW),
                "services": {"antigravity": service}}
    self.assertEqual([(item["bucket"]["id"], item["window"]["label"])
                      for item in service["limits"]],
                     [("gemini", "weekly"), ("gemini", "5h"),
                      ("3p", "weekly"), ("3p", "5h")])
    brief = AGENT_QUOTA.render_brief(document)
    for label in ("Gemini weekly", "Gemini 5h", "Claude/GPT weekly", "Claude/GPT 5h"):
      self.assertIn(label, brief)
    for width in (160, 90):
      tmux = strip_tmux_styles(AGENT_STATUS.render_tmux(document, width, now=NOW))
      self.assertEqual(tmux, "Agy G·65% C/G·73% │ ")

  def test_tmux_replaces_only_the_weekly_group_that_needs_urgent_five_hour(self):
    data = {"groups": [{"buckets": [
      bucket("gemini-weekly", "weekly", 0.654),
      bucket("gemini-5h", "5h", 0.094, "2026-08-20T01:00:00Z"),
      bucket("3p-weekly", "weekly", 0.054),
      bucket("3p-5h", "5h", 0.094, "2026-08-20T01:00:00Z"),
    ]}]}
    buckets, partial = AGENT_QUOTA.agy_usage(data)
    service = AGENT_QUOTA.agy_service(buckets, partial, "agy.statusLine", NOW, NOW)
    document = {"schema_version": 3, "services": {"antigravity": service}}
    for width in (160, 90):
      styled = AGENT_STATUS.render_tmux(document, width, now=NOW)
      tmux = strip_tmux_styles(styled)
      self.assertIn("Agy G5h·9%", tmux)
      self.assertIn("C/G·5%", tmux)
      self.assertNotIn("C/G5h", tmux)
      self.assertNotIn("65%", tmux)
      self.assertIn("#[fg=red,nodim]9%", styled)

  def test_tmux_can_hide_only_cg_above_99_after_window_selection(self):
    for fraction, short, expected in [
      (1, 1, ""), (0.995, 1, ""), (0.99, 1, "C/G"),
      (0.98, 1, "C/G"), (1, 0.05, "C/G5h"),
    ]:
      data = {"groups": [{"buckets": [
        bucket("gemini-weekly", "weekly", 1),
        bucket("3p-weekly", "weekly", fraction, EPOCH if fraction == 1 else RESET),
        bucket("3p-5h", "5h", short),
      ]}]}
      buckets, partial = AGENT_QUOTA.agy_usage(data)
      service = AGENT_QUOTA.agy_service(buckets, partial, "agy.statusLine", NOW, NOW)
      report = {"schema_version": 3, "services": {"antigravity": service}}
      for width in (80, 160):
        with self.subTest(fraction=fraction, short=short, width=width):
          rendered = strip_tmux_styles(AGENT_STATUS.render_tmux(
            report, width, now=NOW, hide_cg_above_99=True,
          ))
          if expected:
            self.assertIn("Agy G", rendered)
            self.assertIn(expected, rendered)
          else:
            self.assertIn("Agy ·100%", rendered)
            self.assertNotIn("C/G", rendered)

  def test_tmux_lone_gemini_retains_five_hour_window_label(self):
    data = {"groups": [{"buckets": [bucket("gemini-5h", "5h", 0.5)]}]}
    buckets, partial = AGENT_QUOTA.agy_usage(data)
    service = AGENT_QUOTA.agy_service(buckets, partial, "agy.statusLine", NOW, NOW)
    report = {"schema_version": 3, "services": {"antigravity": service}}
    text = strip_tmux_styles(AGENT_STATUS.render_tmux(report, 80, now=NOW))
    self.assertIn("Agy 5h·50%", text)

  def test_tmux_partial_five_hour_only_preserves_stale_and_unknown(self):
    data = {"groups": [{"buckets": [
      bucket("gemini-5h", "5h", 0.654, "2026-08-20T01:00:00Z"),
      bucket("3p-5h", "5h", 0.064, None),
    ]}]}
    buckets, partial = AGENT_QUOTA.agy_usage(data)
    service = AGENT_QUOTA.agy_service(buckets, partial, "agy.statusLine", NOW, NOW)
    document = {"schema_version": 3, "services": {"antigravity": service}}
    for width in (160, 90):
      tmux = strip_tmux_styles(AGENT_STATUS.render_tmux(
        document, width, now=NOW + timedelta(minutes=6),
      ))
      self.assertIn("Agy G5h·~65%@6m", tmux)
      self.assertIn("C/G5h·?last6%", tmux)

  def test_live_cache_obeys_selected_source_and_no_cache_flag(self):
    buckets, partial = AGENT_QUOTA.agy_usage(usage_data())
    cli = AGENT_QUOTA.agy_service(buckets, partial, "agy.print.usage", NOW, NOW)
    observer = AGENT_QUOTA.agy_service(buckets, partial, "agy.statusLine", NOW, NOW)
    document = {"schema_version": 3, "services": {"antigravity": cli}}
    observed = {"schema_version": 3, "services": {"antigravity": observer}}
    AGENT_QUOTA.write_cache(self.cache, document)
    args = SimpleNamespace(cached=False, no_cache=False, provider="antigravity",
                           claude_file="/fixture/claude", claude_bin="claude",
                           claude_timeout=1, codex_bin="codex", timeout=1)
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "statusline"}), \
        patch.object(AGENT_QUOTA, "build_document", return_value=observed) as build:
      actual = AGENT_QUOTA.live_document(args, self.cache, NOW.timestamp())
      self.assertEqual(actual["services"]["antigravity"]["source_mode"], "statusline")
      build.assert_called_once()
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "off"}), \
        patch.object(AGENT_QUOTA, "load_cache") as load, \
        patch.object(AGENT_QUOTA, "write_cache") as write, \
        patch.object(AGENT_QUOTA, "build_document", return_value=observed) as build:
      args.no_cache = True
      actual = AGENT_QUOTA.live_document(args, self.cache, NOW.timestamp())
      self.assertNotIn("antigravity", actual["services"])
      load.assert_not_called()
      write.assert_not_called()
      self.assertIsNone(build.call_args.args[-1])

  def test_strict_requires_opted_in_provider_when_cached_source_is_hidden(self):
    buckets, partial = AGENT_QUOTA.agy_usage(usage_data())
    service = AGENT_QUOTA.agy_service(buckets, partial, "agy.print.usage", NOW, NOW)
    cached = {"services": {"codex": service, "claude_code": service,
                           "antigravity": service}}
    with patch.dict(os.environ, {"AGENT_QUOTA_ANTIGRAVITY_SOURCE": "statusline"}):
      selected = AGENT_QUOTA.visible_antigravity(cached, "all")
      self.assertNotIn("antigravity", selected["services"])
      self.assertEqual(AGENT_QUOTA.exit_status(selected, "all", False), 0)
      self.assertEqual(AGENT_QUOTA.exit_status(selected, "all", True), 1)

  def test_live_no_cache_frame_does_not_use_derived_cache_age(self):
    args = SimpleNamespace(timeline=True, agents=False, interval=30, notify=False,
                           color_on=False, no_cache=True)
    cache = Mock(spec=Path)
    cache.stat.return_value.st_mtime = NOW.timestamp() - 3600
    out = io.StringIO()
    with patch.object(AGENT_QUOTA, "live_document", return_value={"services": {}}), \
        patch.object(AGENT_QUOTA, "live_consumers", return_value=None):
      result = AGENT_QUOTA.run_live(args, cache, out=out, wait=lambda _: "q",
                                    clock=lambda: NOW.timestamp())
    self.assertEqual(result, 0)
    self.assertIn("quota report uncached", out.getvalue())
    cache.stat.assert_not_called()
