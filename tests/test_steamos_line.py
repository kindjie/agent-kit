"""The device's waiting line, lease kinds and guarded commands."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

from tests import test_steamos

OLD_SCRIPT = (Path(__file__).parent / 'fixtures' /
              'steamos_lease_before_line.sh')
STALE = 4 * 60


class SteamosLineTest(unittest.TestCase):
  configure = test_steamos.SteamosTest.configure
  device_home = test_steamos.SteamosTest.device_home
  run_cli = test_steamos.SteamosTest.run_cli
  lease_json = test_steamos.SteamosTest.lease_json
  age_lease = test_steamos.SteamosTest.age_lease
  assert_no_leftovers = test_steamos.SteamosTest.assert_no_leftovers

  def setUp(self):
    test_steamos.SteamosTest.setUp(self)
    self.env['STEAMOS_TEST_POLL_SECONDS'] = '0.3'
    # No user manager: never touch the host's own inhibitor unit.
    systemctl = self.root / 'bin' / 'systemctl'
    systemctl.write_text('#!/bin/sh\nexit 1\n')
    systemctl.chmod(0o755)
    self.home = self.device_home()
    self.home.mkdir(parents=True)
    # The fallback name reaches the same device.
    self.device_home('unit.local').symlink_to(self.home)

  def spawn(self, *args, holder):
    out = open(self.root / f'{holder}.out', 'w+')
    self.addCleanup(out.close)
    proc = subprocess.Popen(
      [sys.executable, str(test_steamos.BIN), *args],
      env=dict(self.env, STEAMOS_LEASE_HOLDER=holder), stdout=out,
      stderr=subprocess.STDOUT, start_new_session=True,
      # A background job of a script inherits SIGINT ignored.
      preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
    proc.output = lambda: Path(out.name).read_text()

    def stop():
      if proc.poll() is None:
        proc.kill()
      proc.wait()
    self.addCleanup(stop)
    return proc

  def until(self, condition, what, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
      value = condition()
      if value:
        return value
      time.sleep(0.05)
    self.fail(f'timed out waiting for {what}')

  def records(self, kind):
    directory = self.home / f'.agent-kit-steamos-{kind}'
    return sorted(directory.glob('[0-9]*')) if directory.is_dir() else []

  def join(self, holder, *extra):
    proc = self.spawn('lease', 'take', f'work of {holder}', '--wait', '60',
                      *extra, holder=holder)
    # Its first poll has ended, and with it the poll's use of the mutex.
    self.until(lambda: 'Place ' in proc.output() or
               proc.poll() is not None, f'{holder} to join')
    self.assertIsNone(proc.poll(), proc.output())
    return proc

  def guard(self):
    """Start a guarded command that runs until the returned file exists."""
    stop = self.root / 'stop'
    body = ('import pathlib, sys, time\n'
            'print("command started", flush=True)\n'
            'while not pathlib.Path(sys.argv[1]).exists():\n'
            '  time.sleep(.05)\n'
            'sys.exit(7)')
    proc = self.spawn('lease', 'guard', '--', sys.executable, '-c', body,
                      str(stop), holder='builder')
    self.until(lambda: 'command started' in proc.output(), 'the command')
    self.assertEqual(len(self.records('guards')), 1)
    return proc, stop

  def old_client(self, action, holder, purpose='', reason=''):
    return subprocess.run(
      ['sh', '-s', '--', action, holder, purpose, '3600', '30', reason,
       'false'], input=OLD_SCRIPT.read_text(), text=True,
      capture_output=True, env=dict(self.env, HOME=str(self.home)),
      timeout=20)

  def ended(self, proc, code):
    proc.wait(timeout=30)
    self.assertEqual(proc.returncode, code, proc.output())

  # Kinds

  def test_default_take_is_shared_and_writes_nothing_new(self):
    self.run_cli('lease', 'take', 'pictures')
    lease = self.lease_json()
    self.assertEqual((lease['kind'], lease['line'], lease['guarded']),
                     ('shared', [], []))
    lock = self.home / '.agent-kit-steamos-lease'
    self.assertEqual([p.name for p in lock.iterdir()], ['info'])

  def test_timing_kind_is_shown_and_kept_until_changed(self):
    proc = self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.assertIn('kind=timing', proc.stdout)
    self.assertEqual(self.lease_json()['kind'], 'timing')
    status = json.loads(self.run_cli('status', '--json').stdout)
    self.assertEqual(status['lease']['kind'], 'timing')
    self.run_cli('lease', 'renew')
    self.run_cli('lease', 'take', 'bench again')
    self.assertEqual(self.lease_json()['kind'], 'timing')
    self.run_cli('lease', 'take', 'pictures', '--kind', 'shared')
    self.assertEqual(self.lease_json()['kind'], 'shared')
    self.run_cli('lease', 'release')
    self.assertNotIn('kind', self.lease_json())

  # The line

  def test_line_serves_oldest_first_and_prints_places(self):
    self.run_cli('lease', 'take', 'first')
    second = self.join('agent-b', '--kind', 'timing')
    third = self.join('agent-c')
    lease = self.lease_json()
    self.assertEqual(
      [(t['place'], t['holder'], t['kind'], t['purpose'])
       for t in lease['line']],
      [(1, 'agent-b', 'timing', 'work of agent-b'),
       (2, 'agent-c', 'shared', 'work of agent-c')])
    self.assertIn('agent-c', self.run_cli('lease', 'show').stdout)
    self.until(lambda: 'Place 2' in third.output(), 'the printed place')
    self.assertIn('Place 1', second.output())
    self.run_cli('lease', 'release')
    self.ended(second, 0)
    self.assertIsNone(third.poll())
    lease = self.lease_json()
    self.assertEqual((lease['holder'], lease['kind']), ('agent-b', 'timing'))
    self.run_cli('lease', 'release', holder='agent-b')
    self.ended(third, 0)
    self.assertEqual(self.lease_json()['holder'], 'agent-c')
    self.assertEqual(self.records('line'), [])
    self.assert_no_leftovers()

  def test_take_without_wait_does_not_jump_the_line(self):
    self.run_cli('lease', 'take', 'first')
    self.env['STEAMOS_TEST_POLL_SECONDS'] = '60'
    waiting = self.join('agent-b')
    self.run_cli('lease', 'renew')
    self.run_cli('lease', 'release')
    proc = self.run_cli('lease', 'take', 'jump', '--json', holder='agent-c',
                        code=1)
    self.assertEqual(json.loads(proc.stdout)['result'], 'line')
    self.assertIsNone(waiting.poll())
    self.assertEqual(self.lease_json()['state'], 'free')

  def test_wait_on_a_free_device_returns_at_once(self):
    self.run_cli('lease', 'take', 'work', '--wait', '30')
    self.assertEqual(self.lease_json()['holder'], 'agent-a')
    self.run_cli('lease', 'take', 'more', '--wait', '30')
    self.assertEqual(self.records('line'), [])

  def test_timeout_leaves_no_ticket(self):
    self.run_cli('lease', 'take', 'first')
    proc = self.run_cli('lease', 'take', 'late', '--wait', '1',
                        holder='agent-b', code=1)
    self.assertIn('agent-a', proc.stderr)
    self.assertEqual(self.records('line'), [])
    self.assertEqual(self.lease_json()['holder'], 'agent-a')

  def test_signals_leave_no_ticket(self):
    self.run_cli('lease', 'take', 'first')
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
      with self.subTest(signum=signum):
        proc = self.join('agent-b')
        os.killpg(proc.pid, signum)
        self.ended(proc, 128 + signum)
        self.assertEqual(self.records('line'), [])
    self.assertEqual(self.lease_json()['holder'], 'agent-a')

  def test_silent_ticket_is_skipped(self):
    self.run_cli('lease', 'take', 'first')
    self.env['STEAMOS_TEST_POLL_SECONDS'] = '60'
    self.join('agent-b')
    ticket, = self.records('line')
    self.run_cli('lease', 'release')
    self.run_cli('lease', 'take', 'next', holder='agent-c', code=1)
    old = time.time() - STALE
    os.utime(ticket, (old, old))
    self.assertEqual(self.lease_json()['line'], [])
    self.run_cli('lease', 'take', 'next', holder='agent-c')

  def test_returning_client_keeps_its_place(self):
    self.run_cli('lease', 'take', 'first')
    second = self.join('agent-b')
    self.until(lambda: 'Place 1' in second.output(), 'the first place')
    third = self.join('agent-c')
    self.records('line')[0].unlink()
    self.until(lambda: len(self.records('line')) == 2, 'the ticket again')
    self.assertEqual([t['holder'] for t in self.lease_json()['line']],
                     ['agent-b', 'agent-c'])
    for proc in (second, third):
      proc.terminate()
      self.ended(proc, 128 + signal.SIGTERM)

  def test_short_outage_keeps_waiting(self):
    self.run_cli('lease', 'take', 'first')
    waiting = self.join('agent-b')
    self.until(lambda: 'Place 1' in waiting.output(), 'the first place')
    ssh = self.root / 'bin' / 'ssh'
    down = ssh.with_name('ssh.down')
    down.write_text(f'#!/bin/sh\necho x >>{self.root}/refused\nexit 255\n')
    down.chmod(0o755)
    saved = ssh.with_name('ssh.saved')
    os.link(ssh, saved)
    os.replace(down, ssh)
    self.until(lambda: (self.root / 'refused').exists(), 'a refused poll')
    os.replace(saved, ssh)
    self.run_cli('lease', 'release')
    self.ended(waiting, 0)
    self.assertEqual(self.lease_json()['holder'], 'agent-b')

  def test_unreachable_device_is_not_waited_for(self):
    self.env['FAKE_SSH_DOWN'] = '10.0.0.5 unit.local'
    self.run_cli('lease', 'take', 'work', '--wait', '60', code=3)

  def test_lease_won_by_a_lost_reply_is_given_back(self):
    self.env['FAKE_SSH_DROP'] = '10.0.0.5'
    self.run_cli('lease', 'take', 'work', '--wait', '60', code=3)
    del self.env['FAKE_SSH_DROP']
    log = (self.home / '.agent-kit-steamos-lease.log').read_text()
    self.assertIn('released', log)
    self.assertEqual(self.lease_json()['state'], 'free')
    self.assertEqual(self.records('line'), [])

  # Guarded commands

  def test_guard_refuses_only_during_a_timing_lease(self):
    self.run_cli('lease', 'guard')
    self.run_cli('lease', 'take', 'pictures')
    self.run_cli('lease', 'guard', holder='builder')
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', '--hours', '1')
    proc = self.run_cli('lease', 'guard', holder='builder', code=1)
    self.assertIn('agent-a', proc.stderr)
    self.assertRegex(proc.stderr, r'until \d{4}-\d\d-\d\dT')
    # Expired but in its grace period, the lease is still its holder's.
    self.age_lease(3600 + 60)
    self.run_cli('lease', 'guard', holder='builder', code=1)
    self.age_lease(31 * 60)
    self.run_cli('lease', 'guard', holder='builder')

  def test_refused_command_does_not_run(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    marker = self.root / 'ran'
    self.run_cli('lease', 'guard', '--', 'touch', str(marker),
                 holder='builder', code=1)
    self.assertFalse(marker.exists())
    self.assertEqual(self.records('guards'), [])

  def test_guard_wait_runs_the_command_after_the_timing(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    marker = self.root / 'ran'
    proc = self.spawn('lease', 'guard', '--wait', '60', '--', 'touch',
                      str(marker), holder='builder')
    self.until(lambda: 'agent-a' in proc.output(), 'the wait notice')
    self.assertFalse(marker.exists())
    self.run_cli('lease', 'release')
    self.ended(proc, 0)
    self.assertTrue(marker.exists())
    self.assertEqual(self.records('guards'), [])

  def test_guard_wait_gives_up(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.run_cli('lease', 'guard', '--wait', '1', holder='builder', code=1)

  def test_timing_waits_for_running_guarded_command(self):
    build, stop = self.guard()
    guarded, = self.lease_json()['guarded']
    self.assertEqual(guarded['holder'], 'builder')
    proc = self.run_cli('lease', 'take', 'bench', '--kind', 'timing',
                        '--json', code=1)
    self.assertEqual(json.loads(proc.stdout)['result'], 'guarded')
    self.assertEqual(self.lease_json()['state'], 'free')
    self.run_cli('lease', 'take', 'pictures')
    self.run_cli('lease', 'release')
    timing = self.join('agent-b', '--kind', 'timing')
    self.until(lambda: 'builder' in timing.output(), 'the busy notice')
    # Its turn has come: new builds must not keep it waiting.
    proc = self.run_cli('lease', 'guard', holder='other-builder', code=1)
    self.assertIn('agent-b', proc.stderr)
    self.assertIsNone(timing.poll())
    stop.touch()
    self.ended(build, 7)
    self.ended(timing, 0)
    self.assertEqual(self.lease_json()['kind'], 'timing')
    self.assertEqual(self.records('guards'), [])

  def test_holder_changes_shared_to_timing_only_when_quiet(self):
    self.run_cli('lease', 'take', 'pictures')
    build, stop = self.guard()
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', code=1)
    self.assertEqual(self.lease_json()['kind'], 'shared')
    timing = self.join('agent-a', '--kind', 'timing')
    self.until(lambda: 'builder' in timing.output(), 'the busy notice')
    self.run_cli('lease', 'guard', holder='other-builder', code=1)
    stop.touch()
    self.ended(build, 7)
    self.ended(timing, 0)
    self.assertEqual(self.lease_json()['kind'], 'timing')

  def test_guard_record_is_renewed_while_the_command_runs(self):
    build, stop = self.guard()
    old = time.time() - STALE
    os.utime(self.records('guards')[0], (old, old))
    self.until(lambda: self.lease_json()['guarded'], 'the renewed record')
    stop.touch()
    self.ended(build, 7)
    self.assertEqual(self.records('guards'), [])

  def test_silent_guard_does_not_hold_up_timing(self):
    self.env['STEAMOS_TEST_POLL_SECONDS'] = '60'
    build, _ = self.guard()
    build.kill()
    build.wait()
    old = time.time() - STALE
    os.utime(self.records('guards')[0], (old, old))
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')

  def test_terminated_guard_stops_its_command_and_its_record(self):
    build, _ = self.guard()
    build.terminate()
    self.ended(build, 128 + signal.SIGTERM)
    self.assertEqual(self.records('guards'), [])

  def test_missing_command_leaves_no_record(self):
    self.run_cli('lease', 'guard', '--', str(self.root / 'absent'), code=127)
    self.assertEqual(self.records('guards'), [])

  def test_usage_errors_reach_no_device(self):
    for args in (('take', 'x', '--wait', '0'), ('take', 'x', '--wait', '-1'),
                 ('take', 'x', '--kind', 'other'), ('guard', '--'),
                 ('guard', '--wait', 'nan'),
                 ('guard', '--json', '--', 'true')):
      with self.subTest(args=args):
        self.run_cli('lease', *args, code=2)
    self.assertFalse((self.root / 'hosts.log').exists())

  # Clients of before the line

  def test_old_client_works_on_new_state(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    waiting = self.join('agent-c')
    self.assertIn('result=held',
                  self.old_client('take', 'agent-b', 'work').stdout)
    shown = self.old_client('show', '').stdout
    self.assertIn('lease_holder=agent-a', shown)
    self.assertEqual(self.old_client('check', 'agent-a').returncode, 0)
    # A renewal rewrites the record but not the kind.
    self.assertIn('result=refreshed',
                  self.old_client('renew', 'agent-a').stdout)
    self.assertEqual(self.lease_json()['kind'], 'timing')
    waiting.terminate()
    self.ended(waiting, 128 + signal.SIGTERM)
    self.assertIn('result=released',
                  self.old_client('release', 'agent-a').stdout)
    self.assertIn('result=took',
                  self.old_client('take', 'agent-b', 'work').stdout)
    self.assertEqual(self.lease_json()['kind'], 'shared')
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', code=1)
    self.old_client('release', 'agent-b')
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.assertIn('result=broke', self.old_client(
      'break', 'agent-b', reason='test').stdout)
    self.assertEqual(self.lease_json()['state'], 'free')
    self.assert_no_leftovers()

  def test_old_lease_is_shared_and_can_be_waited_for(self):
    self.old_client('take', 'agent-b', 'work')
    self.assertEqual(self.lease_json()['kind'], 'shared')
    self.run_cli('lease', 'guard')
    waiting = self.join('agent-c')
    self.old_client('release', 'agent-b')
    self.ended(waiting, 0)


if __name__ == '__main__':
  unittest.main()
