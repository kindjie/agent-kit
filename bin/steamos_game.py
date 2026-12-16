"""Device side of steamos game. Sent over ssh, using only the stdlib."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


def vdf(path):
  """Read Steam's quoted text KeyValues. Never accept a partial file."""
  items = re.findall(r'//[^\n]*|"(?:\\.|[^"\\])*"|[{}]|\S',
                     path.read_text(encoding='utf-8-sig'))
  tokens = (t for t in items if not t.startswith('//'))

  def string(token):
    if not token or len(token) < 2 or token[0] != '"':
      raise ValueError('Malformed ' + path.name)
    return re.sub(r'\\(["\\])', r'\1', token[1:-1])

  def block(end):
    result = {}
    while (token := next(tokens, None)) != end:
      key = string(token)
      if key in result:
        raise ValueError('Duplicate key in ' + path.name)
      value = next(tokens, None)
      result[key] = block('}') if value == '{' else string(value)
    return result

  return block(None)


def fields(data):
  if not isinstance(data, dict):
    raise ValueError('Expected VDF section')
  result = {key.lower(): value for key, value in data.items()}
  if len(result) != len(data):
    raise ValueError('Ambiguous VDF fields')
  return result


def inventory(apps):
  games = {}
  for path in sorted(apps.iterdir()):
    if not path.match('appmanifest_*.acf'):
      continue
    if path.is_symlink() or not path.is_file():
      raise ValueError('Unsafe manifest: ' + path.name)
    state = fields(fields(vdf(path))['appstate'])
    app = state['appid']
    if path.name != f'appmanifest_{app}.acf' or not app.isdecimal():
      raise ValueError('Mismatched app ID in ' + path.name)
    games[app] = dict(appid=app, name=state['name'],
                      installdir=state['installdir'],
                      size_bytes=int(state.get('sizeondisk', 0)),
                      last_played=int(state.get('lastplayed', 0)))
  return games


def cache_files(user, app, install, profile, report, listed):
  cache = user / app / 'remotecache.vdf'
  entries = vdf(cache)[app]
  roots = {'0': user / app / 'remote', '1': install,
           '2': profile / 'Documents', '3': profile / 'AppData/Local',
           '4': profile / 'AppData/Roaming', '9': profile / 'Saved Games',
           '12': profile / 'AppData/LocalLow'}
  found = False
  for filename, entry in entries.items():
    if isinstance(entry, str) and filename.lower() in (
        'changenumber', 'ostype'):
      continue
    found = True
    entry = fields(entry)
    name = filename.replace('\\', '/')
    root = roots.get(entry.get('root'))
    if not root or any(p in ('', '.', '..') for p in name.split('/')):
      report['errors'].append(f'Unknown root or unsafe path: {filename}')
      continue
    path = root / name
    listed.add(path)
    if entry.get('syncstate') != '1':
      report['errors'].append(f'Unsynced: {name}')
    if path.resolve() != path or not path.is_file():
      report['errors'].append(f'Missing or linked file: {name}')
      continue
    with path.open('rb') as stream:
      digest = hashlib.file_digest(stream, 'sha1').hexdigest()
    if digest != entry.get('sha', '').lower():
      report['errors'].append(f'SHA1 mismatch: {name}')
    else:
      report['verified'] += 1
  if not found:
    raise ValueError('No files in remotecache.vdf')


def cloud(steam, app, install):
  report = dict(verified=0, errors=[], unlisted=[])
  prefix = steam / 'steamapps/compatdata' / app / 'pfx'
  profile = prefix / 'drive_c/users/steamuser'
  scan = [prefix / 'drive_c', install]
  listed = set()
  users = sorted(p for p in steam.glob('userdata/*') if p.name.isdecimal())
  if not users:
    report['errors'].append('No Steam userdata')
  for user in users:
    scan.append(user / app / 'remote')
    try:
      config = vdf(user / '7/remote/sharedconfig.vdf')
      for key in ('userroamingconfigstore', 'software', 'valve', 'steam'):
        config = fields(config)[key]
      apps = fields(fields(config).get('apps', {}))
      if fields(apps.get(app, {})).get('cloudenabled', '1') != '1':
        report['errors'].append(f'{user.name}: Steam Cloud disabled')
    except (OSError, ValueError, KeyError) as error:
      report['errors'].append(f'{user.name}: sharedconfig.vdf: {error}')
    try:
      cache_files(user, app, install, profile, report, listed)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
      report['errors'].append(f'{user.name}: remotecache.vdf: {error}')
  for root in scan:
    if root.resolve() != root or not root.is_dir():
      continue
    for directory, _, files in os.walk(root):
      for file in files:
        path = Path(directory) / file
        if path not in listed and re.search(
            r'(^|/)(saves?|savegames?)/|(^|/)(auto)?save[^/]*$|'
            r'\.(sav|save|sgm|srm)$',
            str(path.relative_to(root)), re.I):
          report['unlisted'].append(str(path.relative_to(steam)))
  return report


def lease(request):
  home = Path.home()
  info = home / '.agent-kit-steamos-lease/info'
  values = dict(line.split('=', 1) for line in info.read_text().splitlines()
                if '=' in line)
  if (values.get('holder') != request['holder'] or
      int(values.get('expires', 0)) <= time.time() or
      any((home / name).exists() for name in request['legacy'])):
    raise ValueError('Need your active device lease')


def running(pattern):
  code = subprocess.run(['pgrep', '-u', str(os.getuid()), '-x', pattern],
                        stdout=subprocess.DEVNULL, timeout=5).returncode
  if code not in (0, 1):
    raise ValueError('Cannot determine session state')
  return code == 0


def check_idle():
  if not running('gamescope|gamescope-wl') or not running('steam'):
    raise ValueError('Need Steam running in Game Mode')
  for proc in Path('/proc').iterdir():
    try:
      if not proc.name.isdecimal() or proc.stat().st_uid != os.getuid():
        continue
      cmd = (proc / 'cmdline').read_bytes()
      if (re.search(rb'\0SteamLaunch\0AppId=[1-9]\d*\0', cmd) or
          re.search(rb'(^|\0)(SteamAppId|SteamGameId|STEAM_COMPAT_APP_ID)='
                    rb'[1-9]\d*\0', (proc / 'environ').read_bytes())):
        raise ValueError('A game is running')
    except (FileNotFoundError, ProcessLookupError):
      continue


def wait_for_steam(expected):
  deadline = time.monotonic() + 60
  while running('steam') != expected:
    if time.monotonic() >= deadline:
      raise ValueError('Timed out waiting for Steam to ' +
                       ('restart' if expected else 'stop'))
    time.sleep(0.1)


def install_paths(apps, games, ids):
  paths = {}
  for app in ids:
    if app not in games:
      raise ValueError('Missing manifest for ' + app)
    name = games[app]['installdir']
    install = apps / 'common' / name
    if (not name or name in ('.', '..') or '/' in name or '\\' in name or
        install.resolve() != install or not install.is_dir() or
        install.stat().st_dev != apps.stat().st_dev or
        sum(g['installdir'] == name for g in games.values()) != 1):
      raise ValueError('Unsafe, missing or shared install: ' + name)
    paths[apps / f'appmanifest_{app}.acf'] = app
    paths[install] = (app, install.stat().st_ino)
  if len({p.name for p in paths}) != len(paths):
    raise ValueError('Conflicting holding paths')
  return paths


def uninstall(request, apps, paths, result):
  lease(request)
  subprocess.run(['steam', '-shutdown'], check=True, timeout=30,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
  wait_for_steam(False)
  # Shutdown can rewrite manifests. Recheck ownership and directory identity
  # before the first rename, even when Cloud verification was overridden.
  if (install_paths(apps, inventory(apps), request['appids']) != paths or
      running('steam')):
    raise ValueError('Install changed or Steam restarted before uninstall')
  lease(request)
  holding = Path(tempfile.mkdtemp(prefix='.uninstalled-', dir=apps))
  result['holding'] = str(holding)
  moved = {}
  for path in paths:
    moved[path.name] = path.lstat().st_ino
    path.rename(holding / path.name)
    result['moved'].append(str(path))
  wait_for_steam(True)
  result['restarted'] = True
  # Give Steam time to read the library after the process first appears.
  time.sleep(3)
  if not running('steam'):
    raise ValueError('Steam did not stay up')
  for path in paths:
    try:
      path.lstat()
    except FileNotFoundError:
      continue
    raise ValueError('Steam recreated ' + path.name)
  if {p.name: p.lstat().st_ino for p in holding.iterdir()} != moved:
    raise ValueError('Holding folder changed')
  lease(request)
  shutil.rmtree(holding)
  result['deleted'] = True


def run(request, result):
  steam = Path.home().resolve() / '.local/share/Steam'
  apps = steam / 'steamapps'
  games = inventory(apps)
  if request['action'] == 'list':
    result['games'] = list(games.values())
    return
  result.update(dry_run=request['dry_run'],
                allow_unsynced=request['allow_unsynced'], moved=[],
                deleted=False, restarted=False, games=[])
  lease(request)
  check_idle()
  paths = install_paths(apps, games, request['appids'])
  for app in request['appids']:
    game = games[app]
    game['cloud'] = cloud(steam, app, apps / 'common' / game['installdir'])
    result['games'].append(game)
  if not request['allow_unsynced'] and any(
      g['cloud']['errors'] or g['cloud']['unlisted'] for g in result['games']):
    raise ValueError('Steam Cloud check failed')
  if not request['dry_run']:
    check_idle()
    uninstall(request, apps, paths, result)


if __name__ == '__main__':
  result = {}
  try:
    run(json.loads(sys.argv[1]), result)
  except (OSError, ValueError, KeyError, TypeError,
          subprocess.SubprocessError) as error:
    result['refusal'] = str(error)
  print(json.dumps(result))
