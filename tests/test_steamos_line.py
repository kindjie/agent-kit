"""The device's waiting line, lease kinds and guarded commands."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from tests import test_steamos

sys.path.insert(0, str(test_steamos.BIN.parent))
import steamos_lease  # noqa: E402
import steamos_line  # noqa: E402

OLD_SCRIPT = (Path(__file__).parent / 'fixtures' /
              'steamos_lease_before_line.sh')
# The first clients with a line. Their waiting guards had no ticket.
FIRST_LINE_SCRIPT = OLD_SCRIPT.with_name(
  'steamos_lease_without_guard_tickets.sh')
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
      # The whole group: a guarded command can outlive its wrapper.
      with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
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

  def script(self, action, holder='agent-a', *extra, source=None):
    """Run one device action directly, as a late or lost call would."""
    proc = subprocess.run(
      ['sh', '-s', '--', action, holder, 'work', '3600', '30', '', 'false',
       *extra], input=source or steamos_lease.LEASE_SCRIPT, text=True,
      capture_output=True, env=dict(self.env, HOME=str(self.home)),
      timeout=20)
    return proc.stdout.partition('\n')[0].partition('=')[2]

  def record(self, kind, name, text):
    directory = self.home / f'.agent-kit-steamos-{kind}'
    directory.mkdir(exist_ok=True)
    (directory / name).write_text(text)
    return directory / name

  def lease_record(self):
    """The lease without what only passing time changes."""
    lease = self.lease_json()
    lease.pop('overdue_minutes')
    for command in lease['guarded']:
      command.pop('minutes')
    return lease

  def wrap(self, name, body):
    """Put a tool first in PATH; body is sh, "$real" the true one."""
    tool = self.root / 'bin' / name
    tool.write_text(f'#!/bin/sh\nreal={shutil.which(name)}\n{body}\n')
    tool.chmod(0o755)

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
    ssh = self.root / 'bin' / 'ssh'
    ssh.rename(ssh.with_name('ssh.real'))
    # Either only the end of the reply is lost, or all of it, at both names.
    for lost, count in (('', 1), ('>/dev/null', 2)):
      with self.subTest(lost=lost):
        drops = ' || '.join(f'mkdir "{self.root}/drop{count}{n}" 2>/dev/null'
                            for n in range(count))
        ssh.write_text(f'#!/bin/sh\nif {drops}; then\n'
                       f'  FAKE_SSH_DROP="10.0.0.5 unit.local" "$0.real" "$@" '
                       f'{lost}\n  exit 255\nfi\nexec "$0.real" "$@"\n')
        ssh.chmod(0o755)
        proc = self.run_cli('lease', 'take', 'work', '--wait', '60', code=3)
        self.assertNotIn('could not clean up', proc.stderr)
        self.assertEqual(self.lease_json()['state'], 'free')
    log = (self.home / '.agent-kit-steamos-lease.log').read_text()
    self.assertIn('released', log)
    self.assertEqual(self.lease_json()['state'], 'free')
    self.assertEqual(self.records('line'), [])

  def test_no_poll_starts_after_the_time_limit(self):
    self.run_cli('lease', 'take', 'first')
    self.env['STEAMOS_TEST_POLL_SECONDS'] = '60'
    hosts = self.root / 'hosts.log'
    before = len(hosts.read_text().split())
    proc = self.run_cli('lease', 'take', 'late', '--wait', '1', '--json',
                        holder='agent-b', code=1)
    # One poll and the cleanup, whose answer is the one reported.
    self.assertEqual(len(hosts.read_text().split()) - before, 2)
    lease = json.loads(proc.stdout)
    self.assertEqual((lease['result'], lease['line']), ('held', []))

  def test_unreadable_first_ticket_does_not_open_the_line(self):
    self.record('line', '1-aa', '')
    self.record('line', '2-bb', 'shared\t2\tagent-b\twork\n')
    self.run_cli('lease', 'take', 'jump', holder='agent-c', code=1)

  def test_take_that_arrives_after_its_cleanup_wins_nothing(self):
    self.assertEqual(self.script('leave', 'agent-a', 'ticket=aa'), 'left')
    self.assertEqual(self.script('take', 'agent-a', 'ticket=aa'),
                     'cancelled')
    self.assertEqual(self.script('guard', 'agent-a', 'ticket=aa'),
                     'cancelled')
    self.assertEqual(self.lease_json()['state'], 'free')
    self.assertEqual(self.records('line') + self.records('guards'), [])

  def test_cleanup_waits_for_a_take_in_progress(self):
    mutex = self.home / '.agent-kit-steamos-lease.mutex'
    mutex.mkdir()
    (mutex / 'owner').write_text('other\n')
    self.assertEqual(self.script('leave', 'agent-a', 'ticket=aa'), 'busy')

  def test_cancelled_retake_restores_the_lease_as_it_was(self):
    self.run_cli('lease', 'take', 'pictures', '--hours', '9')
    before = self.lease_record()
    for _ in range(2):  # The second is a poll after a lost reply.
      self.assertEqual(self.script('take', 'agent-a', 'kind=timing',
                                   'ticket=aa'), 'refreshed')
    self.assertEqual(self.lease_json()['kind'], 'timing')
    self.assertEqual(self.script('leave', 'agent-a', 'ticket=aa'), 'left')
    self.assertEqual(self.lease_record(), before)

  def fail_rename_to(self, name):
    self.wrap('mv', 'for last; do :; done\n'
              f'case $last in */{name}) exit 1 ;; esac\nexec "$real" "$@"')

  def test_failed_write_leaves_the_lease_as_it_was(self):
    self.run_cli('lease', 'take', 'work', '--hours', '1')
    self.record('guards', '1-aa', 'shared\t1\tbuilder\tmake\n')
    for old, new, lapsed in (('shared', 'timing', False),
                             ('timing', 'shared', False),
                             ('timing', 'timing', False),
                             ('timing', 'shared', True)):
      with self.subTest(old=old, new=new, lapsed=lapsed):
        guard = self.records('guards')[0]
        guard.rename(self.root / 'aside')
        self.run_cli('lease', 'take', 'work', '--kind', old, '--hours', '1')
        if new == 'shared':
          (self.root / 'aside').rename(guard)
        if lapsed:
          self.age_lease(3600 + 31 * 60)
        before = self.lease_record()
        self.fail_rename_to('info')
        ticket = f'ticket=a{old[0]}{new[0]}{int(lapsed)}'
        for extra in ((), (ticket,)):
          self.assertEqual(self.script('take', 'agent-a', f'kind={new}',
                                       *extra), 'failed')
        (self.root / 'bin' / 'mv').unlink()
        self.assertEqual(self.script('leave', 'agent-a', ticket), 'left')
        self.assertEqual(self.lease_record(), before)
        if not guard.exists():
          (self.root / 'aside').rename(guard)

  def test_kind_does_not_depend_on_its_copy(self):
    self.fail_rename_to('kind')
    for kind in ('timing', 'shared', 'timing'):
      self.run_cli('lease', 'take', 'work', '--kind', kind)
      self.assertEqual(self.lease_json()['kind'], kind)
    self.run_cli('lease', 'renew')
    self.assertEqual(self.lease_json()['kind'], 'timing')

  def test_overlapping_cancelled_retakes_keep_a_whole_record(self):
    self.run_cli('lease', 'take', 'work')
    for ticket in ('aa', 'bb'):
      self.assertEqual(self.script('take', 'agent-a', 'kind=timing',
                                   f'ticket={ticket}'), 'refreshed')
    for ticket in ('bb', 'aa'):
      self.assertEqual(self.script('leave', 'agent-a', f'ticket={ticket}'),
                       'left')
      lease = self.lease_json()
      self.assertEqual((lease['holder'], lease['state']),
                       ('agent-a', 'active'))

  def test_missing_backup_never_replaces_the_record(self):
    self.run_cli('lease', 'take', 'work')
    self.assertEqual(self.script('take', 'agent-a', 'ticket=aa'),
                     'refreshed')
    before = self.lease_record()
    (self.home / '.agent-kit-steamos-lease' / 'before').unlink()
    self.assertEqual(self.script('leave', 'agent-a', 'ticket=aa'), 'failed')
    self.assertEqual(self.lease_record(), before)

  def test_failed_copy_keeps_a_matching_one_for_old_clients(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.fail_rename_to('kind')
    self.run_cli('lease', 'renew')
    (self.root / 'bin' / 'mv').unlink()
    self.old_client('renew', 'agent-a')
    self.assertEqual(self.lease_json()['kind'], 'timing')

  def test_ssh_warnings_do_not_hide_a_started_command(self):
    ssh = self.root / 'bin' / 'ssh'
    log = self.root / 'calls'
    for message, calls in (
        ('Load key "id": Permission denied\nConnection reset by peer', 'more'),
        ('Load key "id": bad\ndeck@unit: Permission denied (publickey).', 2)):
      with self.subTest(message=message):
        log.unlink(missing_ok=True)
        ssh.write_text(f"#!/bin/sh\necho call >>'{log}'\n"
                       f"echo '{message}' >&2\nexit 255\n")
        self.run_cli('lease', 'take', 'work', '--wait', '60', code=3)
        count = len(log.read_text().split())
        # One call for each of the two addresses, then the cleanup, if any.
        if calls == 'more':
          self.assertGreater(count, 2)
        else:
          self.assertEqual(count, calls)

  def test_late_cleanup_spares_what_a_later_take_confirmed(self):
    for first in ('took', 'refreshed'):
      with self.subTest(first=first):
        ticket = f'ticket=a{first[0]}'
        self.assertEqual(self.script('take', 'agent-a', ticket), first)
        self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
        self.assertEqual(self.script('leave', 'agent-a', ticket), 'left')
        lease = self.lease_json()
        self.assertEqual((lease['kind'], lease['purpose']),
                         ('timing', 'bench'))

  def test_late_cleanup_spares_an_old_clients_renewal(self):
    for first in ('took', 'refreshed'):
      with self.subTest(first=first):
        ticket = f'ticket=a{first[0]}'
        self.assertEqual(self.script('take', 'agent-a', ticket), first)
        self.old_client('renew', 'agent-a')
        before = self.lease_record()
        self.assertEqual(self.script('leave', 'agent-a', ticket), 'left')
        self.assertEqual(self.lease_record(), before)

  def test_cancelled_downgrade_spares_a_running_build(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.assertEqual(self.script('take', 'agent-a', 'kind=shared',
                                 'ticket=aa'), 'refreshed')
    self.assertEqual(self.script('guard', 'builder', 'ticket=bb'), 'clear')
    self.assertEqual(self.script('leave', 'agent-a', 'ticket=aa'), 'left')
    lease = self.lease_json()
    self.assertEqual((lease['kind'], lease['purpose']), ('shared', 'bench'))

  def test_malformed_expiry_is_still_shown(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    info = self.home / '.agent-kit-steamos-lease' / 'info'
    info.write_text('holder=agent-a\npurpose=bench\nexpires=soon\n')
    self.run_cli('lease', 'show')
    self.run_cli('lease', 'guard', holder='builder', code=1)

  def test_waiting_retake_of_a_timing_lease_is_a_timing_ticket(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', '--hours', '1')
    self.age_lease(3600 + 31 * 60)
    self.record('guards', '1-aa', 'shared\t1\tbuilder\tmake\n')
    self.assertEqual(self.script('take', 'agent-a', 'ticket=bb'), 'guarded')
    self.assertEqual(self.lease_json()['line'][0]['kind'], 'timing')

  def test_cleanup_survives_a_short_outage(self):
    calls = []
    failure = type('Failure', (Exception,), {})

    def call(action, **_options):
      calls.append(action)
      if len(calls) < 3:
        raise failure('down')
      return {'result': 'left'}
    error = io.StringIO()
    with mock.patch.dict(os.environ, STEAMOS_TEST_POLL_SECONDS='0.05'), \
        contextlib.redirect_stderr(error):
      steamos_line.leave(call, 'aa', mock.Mock(Failure=failure))
    self.assertEqual((calls, error.getvalue()), (['leave'] * 3, ''))

  def test_stale_mutex_recovery_spares_a_new_owner(self):
    mutex = self.home / '.agent-kit-steamos-lease.mutex'
    mutex.mkdir()
    (mutex / 'owner').write_text('dead\n')
    old = time.time() - STALE
    os.utime(mutex, (old, old))
    # Another client recovers it just after this one judged its age.
    self.wrap('find', '"$real" "$@"; code=$?\n'
              'case $1 in *.mutex) rm -rf "$1"; mkdir "$1"\n'
              'echo winner >"$1/owner" ;; esac\nexit $code')
    self.run_cli('lease', 'take', 'work', code=1)
    self.assertEqual((mutex / 'owner').read_text(), 'winner\n')

  # Guarded commands

  def test_lapsed_timing_is_not_revived_over_a_running_build(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.record('guards', '1-aa', 'shared\t1\tbuilder\tmake\n')
    # The holder of a current lease keeps every right to it.
    self.run_cli('lease', 'renew', '--hours', '1')
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', '--hours', '1')
    # In its grace period too: another client may count a shorter one.
    self.age_lease(3600 + 60)
    self.run_cli('lease', 'renew', code=1)
    self.age_lease(30 * 60)
    self.run_cli('lease', 'renew', code=1)
    proc = self.run_cli('lease', 'take', 'bench', code=1)
    self.assertIn('builder', proc.stderr)
    self.run_cli('lease', 'take', 'pictures', '--kind', 'shared')

  def test_repeated_registration_keeps_its_record(self):
    self.assertEqual(self.script('guard', 'builder', 'ticket=aa'), 'clear')
    self.record('line', '2-bb', 'timing\t2\tagent-b\tbench\n')
    self.assertEqual(self.script('guard', 'builder', 'ticket=aa'), 'clear')
    self.assertEqual(self.script('guard', 'builder', 'ticket=cc'), 'timing')
    self.assertEqual(len(self.records('guards')), 1)

  def test_unreadable_guards_refuse_a_timing_lease(self):
    self.record('guards', '1-aa', 'shared\t1\tbuilder\tmake\n')
    self.wrap('find', 'case $1 in *-guards) exit 1 ;; esac\n'
              'exec "$real" "$@"')
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', code=1)
    self.assertEqual(self.lease_json()['state'], 'free')

  def test_signal_during_startup_reaches_the_command(self):
    signals = steamos_line.Signals()
    signals.caught.append(signal.SIGTERM)
    code = steamos_line.run(None, [sys.executable, '-c',
                                   'import time; time.sleep(9)'],
                            'aa', signals)
    self.assertEqual(code, 128 + signal.SIGTERM)

  def test_guard_warns_once_when_its_record_is_not_renewed(self):
    held = {'state': 'active', 'kind': 'timing', 'holder': 'agent-b'}
    lapsed = dict(held, state='reclaimable')
    for results, lease, warnings in (
        (['busy', 'beating'], {}, 0), (['failed'], {}, 1),
        (['beating'], held, 1), (['beating'], lapsed, 0)):
      with self.subTest(results=results, lease=lease):
        replies = list(results)

        def call(*_args, **_options):
          reply = replies.pop(0) if len(replies) > 1 else replies[0]
          return dict(lease, result=reply)
        error = io.StringIO()
        with mock.patch.dict(os.environ, STEAMOS_TEST_POLL_SECONDS='0.05'), \
            contextlib.redirect_stderr(error):
          code = steamos_line.run(
            call, [sys.executable, '-c', 'import time; time.sleep(1)'],
            'aa', steamos_line.Signals())
        self.assertEqual(code, 0)
        self.assertEqual(error.getvalue().count('no longer protects'), warnings)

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
    # Its turn has come: new builds must not keep it waiting. Without a
    # command the guard only answers whether a timing lease is held.
    self.run_cli('lease', 'guard', holder='other-builder')
    proc = self.run_cli('lease', 'guard', '--', 'true',
                        holder='other-builder', code=1)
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
    self.run_cli('lease', 'guard', '--', 'true', holder='other-builder',
                 code=1)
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

  # A waiting guard's place in the line

  def wait_guard(self, ticket, **options):
    return self.script('guard', f'builder-{ticket}', 'kind=guard',
                       f'ticket={ticket}', **options)

  def wait_timing(self, ticket, **options):
    return self.script('take', f'timer-{ticket}', 'kind=timing',
                       f'ticket={ticket}', **options)

  def release_timing(self, ticket):
    self.assertEqual(self.script('release', f'timer-{ticket}'), 'released')

  def line_kinds(self):
    return [t['kind'] for t in self.lease_json()['line']]

  def test_waiting_guard_goes_before_a_later_timing(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.wait_guard('b1'), 'timing')
    self.assertEqual(self.wait_timing('a2'), 'held')
    self.assertEqual(self.line_kinds(), ['guard', 'timing'])
    self.release_timing('a0')
    self.assertEqual(self.wait_timing('a2'), 'line')
    self.assertEqual(self.wait_guard('b1'), 'clear')
    self.assertEqual(self.line_kinds(), ['timing'])
    self.assertEqual(self.wait_timing('a2'), 'guarded')
    self.script('leave', 'builder-b1', 'ticket=b1')
    self.assertEqual(self.wait_timing('a2'), 'took')

  def test_waiting_guard_lets_earlier_timings_go_first(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.wait_timing('a1'), 'held')
    self.assertEqual(self.wait_guard('b2'), 'timing')
    self.assertEqual(self.wait_timing('a3'), 'held')
    self.release_timing('a0')
    self.assertEqual(self.wait_guard('b2'), 'timing')
    self.assertEqual(self.wait_timing('a1'), 'took')
    self.release_timing('a1')
    self.assertEqual(self.wait_timing('a3'), 'line')
    self.assertEqual(self.wait_guard('b2'), 'clear')

  def test_guards_cannot_starve_a_waiting_timing(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.wait_guard('b1'), 'timing')
    self.assertEqual(self.wait_timing('a2'), 'held')
    self.release_timing('a0')
    # Neither before nor after the first one starts may another overtake.
    self.assertEqual(self.wait_guard('b3'), 'timing')
    self.assertEqual(self.script('guard', 'builder', 'ticket=b4'), 'timing')
    self.assertEqual(self.wait_guard('b1'), 'clear')
    self.assertEqual(self.wait_guard('b3'), 'timing')
    self.assertEqual(self.script('guard', 'builder', 'ticket=b4'), 'timing')
    self.script('leave', 'builder-b1', 'ticket=b1')
    self.assertEqual(self.wait_guard('b3'), 'timing')
    self.assertEqual(self.wait_timing('a2'), 'took')

  def test_neighbouring_guards_share_one_window(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    for ticket in ('b1', 'b2'):
      self.assertEqual(self.wait_guard(ticket), 'timing')
    self.assertEqual(self.wait_timing('a3'), 'held')
    self.release_timing('a0')
    for ticket in ('b2', 'b1'):
      self.assertEqual(self.wait_guard(ticket), 'clear')
    for ticket in ('b1', 'b2'):
      self.assertEqual(self.wait_timing('a3'), 'guarded')
      self.script('leave', f'builder-{ticket}', f'ticket={ticket}')
    self.assertEqual(self.wait_timing('a3'), 'took')

  def test_guard_keeps_its_place_but_reports_its_own_start(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    early = int(time.time()) - 600
    self.assertEqual(self.wait_guard('b1'), 'timing')
    self.records('line')[0].unlink()
    self.assertEqual(self.script('guard', 'builder-b1', 'kind=guard',
                                 'ticket=b1', f'order={early}'), 'timing')
    self.assertEqual(self.lease_json()['line'][0]['since'], early)
    self.release_timing('a0')
    self.assertEqual(self.script('guard', 'builder-b1', 'kind=guard',
                                 'ticket=b1', f'order={early}'), 'clear')
    self.assertGreater(self.lease_json()['guarded'][0]['since'], early + 500)

  def test_guard_that_does_not_wait_takes_no_place(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    self.run_cli('lease', 'guard', '--', 'true', holder='builder', code=1)
    self.run_cli('lease', 'guard', '--wait', '1', '--', 'true',
                 holder='builder', code=1)
    self.assertEqual(self.records('line'), [])

  def test_own_waiting_guard_is_not_a_place_for_a_take(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.script('guard', 'agent-a', 'kind=guard',
                                 'ticket=b1'), 'timing')
    self.assertEqual(self.wait_timing('a2'), 'held')
    self.release_timing('a0')
    self.assertEqual(self.script('take', 'agent-a', 'kind=timing'), 'line')

  def test_timing_cannot_use_a_shared_ticket_to_pass_a_guard(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.script('take', 'agent-b', 'ticket=b1'), 'held')
    self.assertEqual(self.wait_guard('c2'), 'timing')
    self.assertEqual(self.script('take', 'agent-b', 'kind=timing',
                                 'ticket=b3'), 'held')
    self.release_timing('a0')
    self.assertEqual(self.script('take', 'agent-b', 'kind=timing'), 'line')
    self.assertEqual(self.script('take', 'agent-b', 'kind=timing',
                                 'ticket=b3'), 'line')
    self.assertEqual(self.script('take', 'agent-b', 'ticket=b1'), 'took')
    self.assertEqual(self.wait_guard('c2'), 'clear')

  def test_waiting_guard_does_not_hold_up_a_shared_take(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.wait_guard('b1'), 'timing')
    self.release_timing('a0')
    self.run_cli('lease', 'take', 'pictures')
    self.assertEqual(self.wait_guard('b1'), 'clear')
    self.run_cli('lease', 'release')
    # Nor may it pass the takes that wait before it.
    self.assertEqual(self.wait_timing('a2'), 'guarded')
    self.run_cli('lease', 'take', 'pictures', code=1)

  def test_interrupted_waiting_guard_leaves_no_ticket(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    for signum in (signal.SIGINT, signal.SIGTERM):
      with self.subTest(signum=signum):
        marker = self.root / 'ran'
        proc = self.spawn('lease', 'guard', '--wait', '60', '--', 'touch',
                          str(marker), holder='builder')
        self.until(lambda: 'Place 1' in proc.output(), 'the place')
        self.assertEqual(len(self.records('line')), 1)
        os.killpg(proc.pid, signum)
        self.ended(proc, 128 + signum)
        self.assertEqual(self.records('line') + self.records('guards'), [])
        self.assertFalse(marker.exists())

  def test_repeated_start_removes_a_ticket_left_behind(self):
    self.assertEqual(self.wait_timing('a0'), 'took')
    self.assertEqual(self.wait_guard('b1'), 'timing')
    ticket, = self.records('line')
    text = ticket.read_text()
    self.release_timing('a0')
    self.assertEqual(self.wait_guard('b1'), 'clear')
    ticket.write_text(text)
    self.assertEqual(self.wait_guard('b1'), 'clear')
    self.assertEqual(self.records('line'), [])
    self.assertEqual(len(self.records('guards')), 1)

  def test_guards_started_together_report_their_own_start(self):
    for number in range(4):
      self.assertEqual(self.wait_guard(f'b{number}'), 'clear')
    now = json.loads(self.run_cli('lease', 'show', '--json').stdout)
    self.assertLessEqual(max(g['since'] for g in now['guarded']),
                         int(time.time()))
    ahead = int(time.time()) + 100
    self.record('guards', f'{ahead}-ff', f'shared\t{ahead}\tx\tmake\n')
    self.assertEqual(self.wait_guard('b9'), 'clear')
    since = [g['since'] for g in self.lease_json()['guarded']
             if g['holder'] == 'builder-b9']
    self.assertLess(since[0], ahead)

  def test_lost_start_reply_runs_the_command_once(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    ran = self.root / 'ran'
    proc = self.spawn('lease', 'guard', '--wait', '60', '--', 'sh', '-c',
                      'echo once >>"$0"', str(ran), holder='builder')
    self.until(lambda: 'Place 1' in proc.output(), 'the place')
    # Drop the connection of the call that records the start.
    ssh = self.root / 'bin' / 'ssh'
    os.link(ssh, ssh.with_name('ssh.real'))
    dropping = ssh.with_name('ssh.new')
    guards = self.home / '.agent-kit-steamos-guards'
    dropping.write_text(
      f'#!/bin/sh\n"{ssh}.real" "$@"; code=$?\n'
      'case "$*" in *kind=guard*)\n'
      f'  if ls "{guards}"/[0-9]* >/dev/null 2>&1 &&\n'
      f'    mkdir "{self.root}/dropped" 2>/dev/null; then exit 255; fi;;\n'
      'esac\nexit $code\n')
    dropping.chmod(0o755)
    os.replace(dropping, ssh)
    self.run_cli('lease', 'release')
    self.ended(proc, 0)
    self.assertTrue((self.root / 'dropped').exists())
    self.assertEqual(ran.read_text(), 'once\n')
    self.assertEqual(self.records('line') + self.records('guards'), [])

  def test_recreated_guard_record_keeps_its_start(self):
    build, stop = self.guard()
    record, = self.records('guards')
    since = self.lease_json()['guarded'][0]['since']
    time.sleep(1.1)
    record.unlink()
    self.until(lambda: self.records('guards'), 'the record again')
    self.assertEqual(self.lease_json()['guarded'][0]['since'], since)
    stop.touch()
    self.ended(build, 7)

  def test_upgrade_to_timing_lets_an_earlier_guard_start(self):
    self.run_cli('lease', 'take', 'pictures')
    self.record('line', '1-bb', 'guard\t1\tbuilder\tmake\n')
    self.run_cli('lease', 'renew')
    self.assertEqual(self.script('take', 'agent-a', 'kind=timing'), 'line')
    self.assertEqual(self.script('take', 'agent-a', 'kind=timing',
                                 'ticket=aa'), 'line')
    self.assertEqual(self.lease_json()['kind'], 'shared')
    self.assertEqual(self.script('guard', 'builder', 'kind=guard',
                                 'ticket=bb'), 'clear')
    self.assertEqual(self.script('take', 'agent-a', 'kind=timing',
                                 'ticket=aa'), 'guarded')

  def test_waiting_guard_does_not_stop_a_renewal(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', '--hours', '1')
    self.assertEqual(self.wait_guard('b1'), 'timing')
    self.age_lease(3600 + 60)
    self.run_cli('lease', 'renew')
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')

  def test_guard_prints_its_place_and_runs_before_a_later_timing(self):
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing')
    stop = self.root / 'stop'
    build = self.spawn(
      'lease', 'guard', '--wait', '60', '--', sys.executable, '-c',
      'import pathlib, sys, time\n'
      'print("command started", flush=True)\n'
      'while not pathlib.Path(sys.argv[1]).exists(): time.sleep(.05)',
      str(stop), holder='builder')
    self.until(lambda: 'Place 1' in build.output(), 'the place')
    timing = self.join('agent-b', '--kind', 'timing')
    shown = self.run_cli('lease', 'show').stdout
    self.assertRegex(shown, r'Place 1 in line: builder \(guard\)')
    self.assertRegex(shown, r'Place 2 in line: agent-b \(timing\)')
    self.run_cli('lease', 'release')
    self.until(lambda: 'command started' in build.output(), 'the command')
    self.assertIsNone(timing.poll())
    stop.touch()
    self.ended(build, 0)
    self.ended(timing, 0)
    self.assertEqual(self.records('line') + self.records('guards'), [])

  def test_first_line_clients_respect_a_waiting_guard(self):
    first = FIRST_LINE_SCRIPT.read_text()
    self.assertEqual(self.wait_timing('a0', source=first), 'took')
    self.assertEqual(self.wait_guard('b1'), 'timing')
    self.assertEqual(self.wait_timing('a2', source=first), 'held')
    self.assertEqual(self.script('show', '', source=first), 'shown')
    self.release_timing('a0')
    self.assertEqual(self.wait_timing('a2', source=first), 'line')
    # Their guards can join the window of the first in line, not extend it.
    self.assertEqual(self.script('guard', 'builder', 'ticket=b0',
                                 source=first), 'clear')
    self.script('leave', 'builder', 'ticket=b0', source=first)
    self.assertEqual(self.wait_guard('b1'), 'clear')
    self.assertEqual(self.wait_timing('a2', source=first), 'guarded')
    # Their waiting guard has no ticket and behaves as it always did.
    self.assertEqual(self.script('guard', 'builder', 'ticket=b3',
                                 source=first), 'timing')
    self.script('leave', 'builder-b1', 'ticket=b1', source=first)
    self.assertEqual(self.wait_timing('a2', source=first), 'took')
    # Known limit: they can still change a shared lease ahead of a guard.
    self.release_timing('a2')
    self.record('line', '1-c0', 'guard\t1\tbuilder\tmake\n')
    self.assertEqual(self.script('take', 'agent-a'), 'took')
    self.assertEqual(self.script('take', 'agent-a', 'kind=timing',
                                 source=first), 'refreshed')

  # Longer than was said

  def test_lease_past_its_hours_is_marked(self):
    self.run_cli('lease', 'take', 'bench', '--hours', '1')
    self.assertIs(self.lease_json()['overdue'], False)
    self.assertNotIn('OVERDUE', self.run_cli('lease', 'show').stdout)
    self.age_lease(3600 + 12 * 60)
    self.assertIs(self.lease_json()['overdue'], True)
    for command in (('lease', 'show'), ('status',)):
      self.assertRegex(self.run_cli(*command).stdout,
                       r'OVERDUE: agent-a .* 12 minutes ago')
    # Marked, not broken: the lease is still its holder's.
    self.run_cli('lease', 'take', 'other', holder='agent-b', code=1)
    self.run_cli('lease', 'renew')
    self.assertIs(self.lease_json()['overdue'], False)
    self.run_cli('lease', 'release')
    self.assertNotIn('overdue', self.lease_json())

  def test_guard_over_half_an_hour_is_marked(self):
    now = int(time.time())
    self.record('guards', '1-aa', f'shared\t{now - 45 * 60}\told\tmake\n')
    self.record('guards', '2-bb', f'shared\t{now - 60}\tnew\trsync\n')
    self.assertEqual(
      [(g['holder'], g['overdue']) for g in self.lease_json()['guarded']],
      [('old', True), ('new', False)])
    shown = self.run_cli('lease', 'show').stdout
    self.assertRegex(shown, r'make of old since \S+ OVERDUE: 45 minutes')
    self.assertEqual(shown.count('OVERDUE'), 1)
    self.run_cli('lease', 'take', 'bench', '--kind', 'timing', code=1)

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
