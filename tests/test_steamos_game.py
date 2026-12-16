"""Synthetic Steam library and session behind fake ssh."""
import hashlib
import json
from pathlib import Path
import sys
import unittest

from tests import test_steamos


class GameTest(unittest.TestCase):
  configure = test_steamos.SteamosTest.configure
  device_home = test_steamos.SteamosTest.device_home
  run_cli = test_steamos.SteamosTest.run_cli
  fixture_tool = test_steamos.SteamosTest.fixture_tool

  def setUp(self):
    test_steamos.SteamosTest.setUp(self)
    self.home = self.device_home()
    self.steam = self.home / '.local/share/Steam'
    self.apps = self.steam / 'steamapps'
    self.user = self.steam / 'userdata/123456'
    self.shared = self.user / '7/remote/sharedconfig.vdf'
    self.shared.parent.mkdir(parents=True)
    self.shared.write_text('''"UserRoamingConfigStore" {
      "Software" { "Valve" { "Steam" { "apps" {
        "901" { "CloudEnabled" "1" }
        "902" { "cloudenabled" "0" }
      } } } } }''')
    self.manifest = self.install('901', 'Moon Ferry')
    self.game = self.apps / 'common/Moon Ferry'
    self.save = self.apps / ('compatdata/901/pfx/drive_c/users/steamuser/'
                             'AppData/LocalLow/Ferry/slot one.sav')
    self.save.parent.mkdir(parents=True)
    self.save.write_bytes(b'moon')
    self.cache = self.user / '901/remotecache.vdf'
    self.cache.parent.mkdir()
    self.cache.write_text('''"901" {
      "ChangeNumber" "42" "OSType" "1"
      "Ferry/slot one.sav" { "root" "12" "syncstate" "1" "sha" "%s" }
    }''' % hashlib.sha1(b'moon').hexdigest())
    self.shutdown = self.home / 'shutdown'
    self.proc = self.home / 'proc/101'
    self.proc.mkdir(parents=True)
    (self.proc / 'environ').write_bytes(b'SteamAppId=0\0')
    (self.proc / 'cmdline').write_bytes(b'fixture\0')
    self.fixture_tool('steam', '''
      import sys, pathlib
      assert sys.argv[1:] == ['-shutdown']
      (pathlib.Path.home() / 'shutdown').touch()
    ''')
    self.fixture_tool('pgrep', '''
      import os, sys, pathlib
      home = pathlib.Path.home()
      assert sys.argv[1:4] == ['-u', str(os.getuid()), '-x']
      if 'gamescope' in sys.argv[4]:
        sys.exit(0)
      assert sys.argv[4] == 'steam'
      mode = os.getenv('FAKE_SESSION')
      if not (home / 'shutdown').exists() or mode == 'stuck':
        sys.exit(0)
      if mode == 'expire':
        (home / '.agent-kit-steamos-lease/info').write_text('expires=0')
      manifest = home / '.local/share/Steam/steamapps/appmanifest_901.acf'
      if mode == 'changed':
        manifest.write_text(manifest.read_text().replace('Moon', 'Lost'))
      if (home / 'restarted').exists():
        sys.exit(0)
      if manifest.exists() or mode == 'stopped':
        sys.exit(1)
      (home / 'restarted').touch()
      if mode == 'recreated':
        manifest.write_text('recreated')
      if mode == 'lost':
        (home / '.agent-kit-steamos-lease/info').write_text('expires=0')
      if mode == 'unexpected':
        holding = next(manifest.parent.glob('.uninstalled-*'))
        (holding / 'unrelated').touch()
      sys.exit(0)
    ''')
    # Redirect only the device interpreter's process table. Advance the
    # monotonic clock on sleep so a missed shutdown/restart is bounded in CI.
    wrapper = self.root / 'device.py'
    wrapper.write_text('''import pathlib, sys, time
original = pathlib.Path.iterdir
def iterdir(path):
  if str(path) == '/proc':
    path = pathlib.Path.home() / 'proc'
  return original(path)
pathlib.Path.iterdir = iterdir
clock = time.monotonic
real_sleep = time.sleep
offset = 0
def sleep(seconds):
  global offset
  if seconds < 0.1:
    return real_sleep(seconds)
  offset += 120
time.monotonic = lambda: clock() + offset
time.sleep = sleep
sys.argv.pop(0)
exec(compile(sys.stdin.read(), '<device>', 'exec'))
''')
    # Fake ssh and the fixture commands use env python3 too.
    python = self.root / 'bin/python3'
    python.write_text(f'''#!/bin/sh
if [ "$1" = - ]; then exec "{sys.executable}" "{wrapper}" "$@"; fi
exec "{sys.executable}" "$@"
''')
    python.chmod(0o755)

  def install(self, app, name):
    (self.apps / 'common' / name).mkdir(parents=True, exist_ok=True)
    path = self.apps / f'appmanifest_{app}.acf'
    path.write_text(f'''"AppState" {{
      "appid" "{app}" "name" "{name}" "installdir" "{name}"
      "SizeOnDisk" "654321" "LastPlayed" "1234567890"
      "InstalledDepots" {{ "999" {{ "size" "42" }} }}
    }}''')
    return path

  def take(self):
    self.run_cli('lease', 'take', 'fixture uninstall')

  def uninstall(self, *args, code=0):
    proc = self.run_cli('game', 'uninstall', '901', *args, code=code)
    return json.loads(proc.stdout)

  def test_list_without_lease_and_dry_run_with_lease(self):
    games = json.loads(self.run_cli('game', 'list').stdout)['games']
    self.assertEqual(games[0]['name'], 'Moon Ferry')
    self.assertEqual(games[0]['size_bytes'], 654321)
    self.assertEqual(games[0]['last_played'], 1234567890)
    self.run_cli('game', 'uninstall', '901', '--dry-run', code=1)
    self.take()
    self.run_cli('game', 'uninstall', '901', '--holder', 'other', code=1)
    result = self.uninstall('--dry-run')
    self.assertEqual(result['games'][0]['cloud']['verified'], 1)
    self.assertEqual(result['moved'], [])
    self.assertTrue(self.manifest.exists())
    self.assertFalse(self.shutdown.exists())

  def test_bad_ids_before_ssh(self):
    for ids in (('1', '1'), ('../901',), ('0',), ('4294967296',)):
      self.run_cli('game', 'uninstall', *ids, code=2)
    self.assertFalse((self.root / 'hosts.log').exists())

  def test_all_files_across_roots_must_match(self):
    self.take()
    remote = self.cache.parent / 'remote/extra.sav'
    remote.parent.mkdir()
    remote.write_bytes(b'sun')
    self.cache.write_text(self.cache.read_text()[:-1] + '''
      "extra.sav" { "root" "0" "syncstate" "1" "sha" "%s" }
    }''' % hashlib.sha1(b'sun').hexdigest())
    result = self.uninstall('--dry-run')
    self.assertEqual(result['games'][0]['cloud']['verified'], 2)
    remote.unlink()
    self.assertIn('extra.sav', str(self.uninstall(code=1)))
    self.assertFalse(self.shutdown.exists())

  def test_refuse_batch_before_shutdown_and_explicit_override(self):
    other = self.install('902', 'Day Ferry')
    result = self.uninstall_after_take('902', code=1)
    errors = result['games'][1]['cloud']['errors']
    self.assertIn('disabled', str(errors))
    self.assertIn('remotecache', str(errors))
    self.assertFalse(self.shutdown.exists())
    self.assertTrue(other.exists())
    result = self.uninstall('902', '--allow-unsynced')
    self.assertTrue(result['deleted'])
    self.assertEqual(len(result['moved']), 4)
    self.assertFalse(other.exists())

  def uninstall_after_take(self, *args, **kwargs):
    self.take()
    return self.uninstall(*args, **kwargs)

  def test_bad_cache_and_unlisted_saves(self):
    self.take()
    extra = self.save.with_name('forgotten.sav')
    extra.touch()
    self.assertIn('forgotten.sav', str(
      self.uninstall(code=1)['games'][0]['cloud']['unlisted']))
    extra.unlink()
    original = self.cache.read_text()
    for bad in (original.replace('syncstate" "1', 'syncstate" "2'),
                original.replace('12"', '3"'), original[:-1],
                original.replace('Ferry/', '../'), '"901" {}'):
      with self.subTest(cache=bad):
        self.cache.write_text(bad)
        self.assertTrue(self.uninstall(code=1)['games'][0]['cloud']['errors'])
    self.cache.write_text(original)
    self.save.write_bytes(b'changed')
    self.assertIn('SHA1', str(self.uninstall(code=1)))
    self.assertFalse(self.shutdown.exists())

  def test_running_game_blocks_even_with_override(self):
    self.take()
    for env, cmd in [(b'X=1\0SteamAppId=777\0', b'fixture\0'),
                     (b'', b'reaper\0SteamLaunch\0AppId=777\0')]:
      (self.proc / 'environ').write_bytes(env)
      (self.proc / 'cmdline').write_bytes(cmd)
      self.assertIn('running', self.uninstall(
        '--allow-unsynced', code=1)['refusal'])
    self.assertFalse(self.shutdown.exists())

  def test_unsafe_or_shared_install_never_moved(self):
    self.take()
    original = self.manifest.read_text()
    for bad in ('..', '../compatdata', '/outside', '.', ''):
      self.manifest.write_text(original.replace('Moon Ferry', bad))
      self.uninstall('--allow-unsynced', code=1)
    self.manifest.write_text(original)
    self.game.rmdir()
    self.game.symlink_to(self.save.parent)
    self.uninstall('--allow-unsynced', code=1)
    self.game.unlink()
    self.install('903', 'Moon Ferry')
    self.uninstall('--allow-unsynced', code=1)
    self.assertFalse(self.shutdown.exists())

  def test_timeout_or_lost_lease_moves_nothing(self):
    self.take()
    for mode in ('stuck', 'expire'):
      self.env['FAKE_SESSION'] = mode
      result = self.uninstall(code=1)
      self.assertEqual(result['moved'], [])
      self.assertTrue(self.shutdown.exists())
      self.assertTrue(self.game.exists())
      self.assertTrue(self.manifest.exists())
      self.assertFalse(list(self.apps.glob('.uninstalled-*')))
      self.shutdown.unlink()

  def test_restart_timeout_keeps_holding_folder(self):
    self.env['FAKE_SESSION'] = 'stopped'
    self.assert_held()

  def test_changed_manifest_during_shutdown_moves_nothing(self):
    self.env['FAKE_SESSION'] = 'changed'
    self.assertEqual(self.uninstall_after_take(code=1)['moved'], [])
    self.assertTrue(self.game.is_dir())

  def test_lease_lost_during_restart_keeps_holding_folder(self):
    self.env['FAKE_SESSION'] = 'lost'
    self.assert_held()

  def test_recreated_manifest_keeps_holding_folder(self):
    self.env['FAKE_SESSION'] = 'recreated'
    self.assert_held()
    self.assertEqual(self.manifest.read_text(), 'recreated')

  def test_unexpected_holding_contents_preserved(self):
    self.env['FAKE_SESSION'] = 'unexpected'
    self.assert_held()

  def assert_held(self):
    result = self.uninstall_after_take(code=1)
    self.assertFalse(result['deleted'])
    holding = Path(result['holding'])
    self.assertTrue((holding / self.manifest.name).is_file())
    self.assertTrue((holding / self.game.name).is_dir())

  def test_success_preserves_other_files(self):
    other = self.install('904', 'Night Ferry')
    shader = self.apps / 'shadercache/901'
    shader.mkdir(parents=True)
    result = self.uninstall_after_take()
    self.assertTrue(self.shutdown.exists())
    self.assertTrue(result['deleted'])
    self.assertFalse(Path(result['holding']).exists())
    self.assertFalse(self.manifest.exists())
    self.assertFalse(self.game.exists())
    self.assertTrue(other.exists())
    self.assertTrue(shader.exists())
    self.assertTrue(self.cache.exists())
    self.assertEqual(self.save.read_bytes(), b'moon')
