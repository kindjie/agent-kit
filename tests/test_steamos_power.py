"""Offline wake and command-scoped sleep inhibition."""
import json
import os
import runpy
import socket
import subprocess
import unittest
from unittest import mock

from tests import test_steamos


class PowerTest(unittest.TestCase):
  configure = test_steamos.SteamosTest.configure
  device_home = test_steamos.SteamosTest.device_home
  run_cli = test_steamos.SteamosTest.run_cli
  fixture_tool = test_steamos.SteamosTest.fixture_tool

  def setUp(self):
    test_steamos.SteamosTest.setUp(self)
    self.host = '192.0.2.17'
    self.configure({'devices': {'unit': {'address': self.host}}})

  def wake(self, addresses=(), failed=(), awake=True, code=0, host=None):
    module = runpy.run_path(str(test_steamos.BIN))
    entry = {'mac': '02:00:00:00:00:01', 'broadcast': '192.0.2.255'}
    if addresses or host:
      entry['address'] = host or 'unit.example.test'
    self.configure({'devices': {'unit': entry}})
    results = [(socket.AF_INET6 if ':' in ip else socket.AF_INET,
                socket.SOCK_DGRAM, 17, '',
                (ip, 9, 0, 0) if ':' in ip else (ip, 9)) for ip in addresses]
    dns = mock.Mock(return_value=results,
                    side_effect=None if results else socket.gaierror)
    sock = mock.MagicMock()
    sent = []

    def send(packet, destination):
      sent.append((packet, destination))
      if destination[0] in failed:
        raise OSError('no route')

    sock.__enter__.return_value.sendto.side_effect = send
    ssh = mock.Mock(return_value=subprocess.CompletedProcess(
      [], 0, 'connected=1\nawake=1\n', ''))
    if not awake:
      ssh.side_effect = module['Failure'](3, 'asleep')
    with mock.patch.dict(os.environ, self.env), \
        mock.patch.object(socket, 'socket', return_value=sock), \
        mock.patch.object(socket, 'getaddrinfo', dns), \
        mock.patch.dict(module['main'].__globals__, {'ssh': ssh}), \
        mock.patch.object(module['time'], 'sleep') as sleep, \
        mock.patch('sys.stdout'), mock.patch('sys.stderr'):
      self.assertEqual(module['main'](['wake', '--wait', '0', '--json']), code)
    packet = b'\xff' * 6 + bytes.fromhex('020000000001') * 16
    destinations = list(dict.fromkeys(['192.0.2.255', *addresses]))
    expected = [(packet, (ip, 9, 0, 0) if ':' in ip else (ip, 9))
                for ip in destinations]
    self.assertEqual(sent, expected * 3)
    self.assertEqual(sleep.call_args_list, [mock.call(0.1)] * 2)
    sock.__enter__.return_value.setsockopt.assert_any_call(
      socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    if 'address' in entry:
      self.assertEqual(dns.call_args.args[:2], (entry['address'], 9))
    else:
      dns.assert_not_called()
    if set(destinations) <= set(failed):
      ssh.assert_not_called()
    else:
      ssh.assert_called_once()

  def test_wake_broadcast_only_and_ssh_wait(self):
    self.wake()
    self.wake(awake=False, code=3)
    self.wake(host='offline.example.test')

  def test_wake_sends_each_round_to_broadcast_and_configured_addresses(self):
    self.wake([self.host], host=self.host)
    self.wake([self.host, '192.0.2.18', self.host, '2001:db8::1'])

  def test_wake_uses_either_route_and_reports_total_failure(self):
    self.wake([self.host], failed=['192.0.2.255'])
    self.wake([self.host], failed=[self.host])
    self.wake([self.host], failed=['192.0.2.255', self.host], code=3)

  def test_wake_config_validation_precedes_socket_or_ssh(self):
    module = runpy.run_path(str(test_steamos.BIN))
    with mock.patch.dict(os.environ, self.env), \
        mock.patch.object(socket, 'socket') as sock, \
        mock.patch.object(socket, 'getaddrinfo') as dns, \
        mock.patch('sys.stderr'):
      for entry in ({}, {'mac': 'garbage'}, {'mac': '00:00:00:00:00:GG'},
                    {'mac': '02:00:00:00:00:01', 'broadcast': 'not-an-ip'},
                    {'mac': '02:00:00:00:00:01', 'address': '-invalid'}):
        self.configure({'devices': {'unit': entry}})
        self.assertEqual(module['main'](['wake', '--wait', '0']), 2)
      sock.assert_not_called()
      dns.assert_not_called()
    self.assertFalse((self.root / 'hosts.log').exists())

  def command_fixture(self):
    self.fixture_tool('systemd-run', """
      import json, os, pathlib, sys
      args = sys.argv[1:]
      pathlib.Path('run.json').write_text(json.dumps(args))
      if os.environ.get('FAKE_NO_MANAGER'):
        sys.exit('no user manager')
      os.environ['IN_USER_UNIT'] = '1'
      command = args[args.index('systemd-inhibit'):]
      os.execvp(command[0], command)
    """)
    self.fixture_tool('systemd-inhibit', """
      import os, sys
      assert os.environ['IN_USER_UNIT'] == '1'
      if os.environ.get('FAKE_DENIED'):
        sys.exit('inhibition denied')
      command = sys.argv[sys.argv.index('--') + 1:]
      os.environ['INHIBITED'] = '1'
      os.execvp(command[0], command)
    """)
    self.fixture_tool('build-demo', """
      import json, os, sys
      assert os.environ['INHIBITED'] == '1'
      assert not sys.stdin.read()
      print(json.dumps(sys.argv[1:]))
      print('build log', file=sys.stderr)
      sys.exit(int(os.environ.get('FAKE_EXIT', '0')))
    """)

  def test_inhibit_runs_literal_command_inside_own_user_unit(self):
    self.command_fixture()
    args = ['a b', "a'b", '${HOME}', '$(false)', '--json', '']
    result = self.run_cli('inhibit', '--', 'build-demo', *args)
    self.assertEqual(json.loads(result.stdout), args)
    self.assertEqual(result.stderr, 'build log\n')
    home = self.device_home(self.host)
    self.assertEqual(json.loads((home / 'run.json').read_text()), [
      '--user', '--wait', '--pipe', '--expand-environment=no',
      '--collect', '--quiet', 'systemd-inhibit', '--what=sleep:idle',
      '--who=agent-kit-steamos-command', '--why=steamos inhibit',
      '--mode=block', '--', 'build-demo', *args])
    self.assertEqual(list(home.iterdir()), [home / 'run.json'])

  def test_inhibit_preserves_failure_and_does_not_retry(self):
    self.command_fixture()
    self.env['FAKE_EXIT'] = '37'
    result = self.run_cli('inhibit', '--', 'build-demo', code=37)
    self.assertEqual(result.stderr, 'build log\n')
    self.env['FAKE_EXIT'] = '255'
    self.run_cli('inhibit', '--', 'build-demo', code=3)
    self.assertFalse(self.device_home('unit.local').exists())

  def test_inhibit_can_fall_back_before_launch(self):
    self.command_fixture()
    self.env['FAKE_SSH_DOWN'] = self.host
    self.run_cli('inhibit', '--', 'build-demo')
    self.assertTrue((self.device_home('unit.local') / 'run.json').exists())
    self.assertFalse(self.device_home(self.host).exists())

  def test_inhibit_never_falls_back_to_an_unprotected_command(self):
    self.command_fixture()
    for key, message in [('FAKE_NO_MANAGER', 'no user manager'),
                         ('FAKE_DENIED', 'inhibition denied')]:
      self.env[key] = '1'
      result = self.run_cli('inhibit', '--', 'build-demo', code=1)
      self.assertIn(message, result.stderr)
      self.assertEqual(result.stdout, '')
      del self.env[key]

  def test_inhibit_streams_without_json_mode(self):
    self.assertNotIn('--json', self.run_cli('inhibit', '--help').stdout)
    self.run_cli('--json', 'inhibit', '--', 'build-demo', code=2)
    self.run_cli('inhibit', '--json', '--', 'build-demo', code=2)
    self.assertFalse((self.root / 'hosts.log').exists())

  def test_inhibit_requires_a_command_after_separator_before_ssh(self):
    for args in ([], ['--'], ['build-demo'], ['--', '']):
      self.run_cli('inhibit', *args, code=2)
    self.assertFalse((self.root / 'hosts.log').exists())
