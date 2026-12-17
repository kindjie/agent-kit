"""Shared policy for registered Google OAuth homes. Never read token data."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from agent_quota_accounts import (
  cached_home, distinct_keys, inventory_hint, load_registered_cache,
  read_inventory,
)

FORCE = "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
FORCED_LOG = f"Using file-based token storage because {FORCE} is set"
PREFIXES = ("AGY_LLM_GATEWAY_", "AGY_CDE_", "GOOGLE_EXTERNAL_ACCOUNT_")
OVERRIDES = {
  # Credential sources and authentication modes.
  "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
  "GOOGLE_CREDENTIALS", "AGY_CLI_CDE_AUTH_ACTION", "AGY_ADC_AUTH",
  "AGY_CLI_TOKEN_SEEDED", "AGY_ACP_ENABLE_GATEWAY_AUTH", "AGY_UNIFIED_LOGINS",
  "CLOUDSDK_CORE_ACCOUNT", "CLOUDSDK_ACTIVE_CONFIG_NAME",
  "CLOUDSDK_AUTH_IMPERSONATE_SERVICE_ACCOUNT",
  # Billing and version selection. Do not let an override invalidate the
  # qualified executable's behavior.
  "AGY_BUSINESS_PAYGO_TIER", "AGY_CLI_VERSION_OVERRIDE",
  # UI/server routing and model selection. Adjacent binary strings leave
  # the spelling of the experiment profile selector ambiguous.
  "AGY_DEV_UI_URL", "AGY_ENABLE_HUB", "AGY_CLI_MODEL_EXPERIMENT_PROFILE",
  "AGY_CLI_MODEL_EXPERIMENT_PROFILES",
  # Routing, including conservative exclusions for endpoint and TLS options.
  "GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL", "AGY_CA_CERT",
  "AGY_PROXY_STRICT_SSL", "AGY_ENABLE_SHARED_SERVER", "AGY_REMOTE_AGENT_BACKEND",
  "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_PROJECT_ID", "GEMINI_DEFAULT_PROJECT",
  "CLOUDSDK_CORE_PROJECT", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_LOCATION",
  "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_API_CERTIFICATE_CONFIG",
  "GOOGLE_API_USE_CLIENT_CERTIFICATE", "GOOGLE_API_USE_MTLS_ENDPOINT",
  # State selectors, including undocumented candidates.
  "ANTIGRAVITY_GEMINI_DIR", "GEMINI_HOME", "ANTIGRAVITY_APP_DATA_DIR",
  "ANTIGRAVITY_CONFIG_REL_DIR", "CLOUDSDK_CONFIG",
}


class Refused(ValueError):
  """Safe diagnostic code only."""


def real_home():
  return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


@dataclass(frozen=True)
class AgyHome:
  label: str
  role: str
  run: bool
  path: Path
  credits: bool = False

  def registration(self):
    return {"label": self.label, "role": self.role, "run": self.run}

  @property
  def cli(self):
    return self.path / "antigravity-cli"

  @property
  def token(self):
    return self.cli / "antigravity-oauth-token"

  @property
  def tokens(self):
    return (self.token, self.token.with_name(self.token.name + "-unified"),
            self.token.with_name(self.token.name + "-unified-session"))

  @property
  def settings(self):
    return self.cli / "settings.json"

  @property
  def deadlines(self):
    return self.path / ".agent-kit.agy-deadlines-v1.json"

  @property
  def prefix(self):
    return [f"--gemini_dir={self.path}"] if self.role == "lane" else []

  def lock(self, refresh=False):
    return self.path / (".agent-kit.refresh.lock" if refresh
                        else ".agent-kit.lock")


@cache
def warn_invalid():
  print("Warning: invalid agy inventory. Using single-home Antigravity quota.",
        inventory_hint("agy"), file=sys.stderr)


def agy_inventory():
  # Discover registrations in the caller's config, but never infer a state
  # directory or a child's HOME from an inherited HOME.
  if not (os.environ.get("HOME") or os.environ.get("XDG_CONFIG_HOME")):
    return None
  homes = read_inventory("agy", "default", AgyHome, home=real_home())
  if homes == ():
    warn_invalid()
  return homes or None


def check_env(env):
  if any(k.upper() in OVERRIDES or k.upper().startswith(PREFIXES) for k in env):
    raise Refused("agy_auth_override")


def check_settings(data):
  if not isinstance(data, dict):
    raise Refused("agy_settings_invalid")
  if any(key.casefold() in {"modelprovider", "gateway", "llmgateway",
                             "baseurl", "apikey", "authmethod"}
         for key in data):
    raise Refused("agy_auth_override")


def regular(path, *, private=False):
  try:
    info = path.lstat()
  except FileNotFoundError:
    return False
  if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
      or info.st_nlink != 1 or info.st_mode & (0o077 if private else 0o022)):
    raise Refused("agy_state_unsafe")
  return True


def validate_home(home):
  lane = home.role == "lane"
  dirs = [home.path.parent, home.path] if lane else [home.path]
  for directory in (*dirs, home.cli, home.path / "config"):
    try:
      info = directory.lstat()
    except FileNotFoundError:
      if directory in dirs:
        raise Refused("agy_home_missing") from None
      continue
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
        or (stat.S_IMODE(info.st_mode) != 0o700 if lane else info.st_mode & 0o022)):
      raise Refused("agy_home_unsafe")
  for token in home.tokens:
    regular(token, private=lane)
  regular(home.settings)
  if lane and home.cli.exists():
    for entry in home.cli.iterdir():
      if entry.name.startswith("antigravity-oauth-") and entry not in home.tokens:
        raise Refused("agy_token_layout_unknown")


def read_settings(home):
  if not regular(home.settings):
    return {}
  try:
    data = json.loads(home.settings.read_text(encoding="utf-8"),
                      object_pairs_hook=distinct_keys)
  except (ValueError, RecursionError):
    raise Refused("agy_settings_invalid") from None
  check_settings(data)
  return data


def environment(home, env):
  check_env(env)
  validate_home(home)
  settings = read_settings(home)
  if home.role == "lane" and any(k.casefold() == "statusline" for k in settings):
    raise Refused("agy_lane_statusline")
  result = dict(env, HOME=str(real_home()), AGY_CLI_DISABLE_AUTO_UPDATE="true")
  result.pop(FORCE, None)
  if home.role == "lane":
    result[FORCE] = "1"
  return result


def identity(raw):
  if len(raw) <= 4096:
    try:
      line = raw.decode("utf-8").removesuffix("\n")
    except UnicodeError:
      line = ""
    match = re.fullmatch(
      r"Signed in as ([a-zA-Z0-9!%_+~-]+(?:\.[a-zA-Z0-9!%_+~-]+)*@"
      r"(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
      r"[a-zA-Z]{2,63}) \(Google OAuth\)\.", line)
    if match and len(match[1]) <= 254 and match[1].index("@") <= 64:
      return match[1]
  raise Refused("agy_identity_unverified")


def remaining(deadline):
  seconds = deadline - time.monotonic()
  if seconds <= 0:
    raise Refused("agy_timeout")
  return seconds


@contextmanager
def locked(path, *, exclusive=True, wait_until=None, create=False):
  flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
  fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
  try:
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
        or not os.path.samestat(info, path.lstat())):
      raise Refused("agy_lock_unsafe")
    while True:
      try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        break
      except BlockingIOError:
        if wait_until is None:
          raise Refused("agy_busy") from None
        time.sleep(min(.05, remaining(wait_until)))
    yield fd
  finally:
    # An inherited descriptor keeps the lock if the parent dies.
    os.close(fd)


@contextmanager
def home_locks(home, deadline, *, exclusive=False):
  validate_home(home)
  with (locked(home.lock(), exclusive=exclusive) as run,
        locked(home.lock(True), wait_until=deadline) as refresh):
    yield run, refresh


def run(argv, env, fds, deadline, *, limit=131072, probe=False,
        status=False):
  """Bound output and elapsed time even if a descendant holds stdout."""
  remaining(deadline)
  output = bytearray()
  with subprocess.Popen(
      argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
      stderr=subprocess.STDOUT if probe else subprocess.DEVNULL,
      cwd=tempfile.gettempdir(), pass_fds=fds,
      env=dict(env, AGENT_KIT_HOOKS="off"),
      start_new_session=True) as child:
    try:
      with selectors.DefaultSelector() as selector:
        selector.register(child.stdout, selectors.EVENT_READ)
        while selector.select(remaining(deadline)):
          chunk = os.read(child.stdout.fileno(), limit+1-len(output))
          if not chunk:
            break
          output.extend(chunk)
          if len(output) > limit:
            raise Refused("agy_output_limit")
        else:
          raise Refused("agy_timeout")
      try:
        code = child.wait(timeout=remaining(deadline))
      except subprocess.TimeoutExpired:
        raise Refused("agy_timeout") from None
      if code != (1 if probe else 0):
        # `login --status` documents exit 1 as signed out.
        raise Refused("agy_signed_out" if status and code == 1
                      else "agy_command_failed")
      return bytes(output)
    finally:
      # A helper can close stdout and outlive a successful probe while
      # holding both inherited locks. This group belongs to this probe.
      try:
        os.killpg(child.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass


def signed_in(exe, home, env, fds, deadline):
  return identity(run([exe, *home.prefix, "login", "--status"], env,
                      fds, deadline, limit=4096, status=True))


@contextmanager
def pinned_agy(executable, *, fallback=None):
  installed = Path(executable).resolve(strict=True)
  for parent in (tempfile.gettempdir(), fallback or Path.home()):
    try:
      directory = tempfile.TemporaryDirectory(prefix="agy-quota-", dir=parent)
    except OSError:
      continue
    with directory as scratch:
      pinned = Path(scratch) / "agy"
      try:
        os.link(installed, pinned)
      except OSError:
        continue
      yield str(pinned)
      return
  raise OSError("Unable to pin Antigravity CLI")


def supported():
  return sys.platform == "darwin"


def fingerprint(exe):
  with open(exe, "rb") as stream:
    info = os.fstat(stream.fileno())
    sha = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
      sha.update(chunk)
    digest = sha.hexdigest()
  return ":".join(map(str, (info.st_dev, info.st_ino, info.st_size,
                            info.st_mtime_ns, digest)))


def probe(exe, env, fds, deadline):
  with tempfile.TemporaryDirectory(prefix="agy-check-") as scratch:
    root = Path(scratch).resolve()
    output = run([exe, f"--gemini_dir={root}", "usage"], env, fds,
                 deadline, probe=True)
    default = os.fsencode(real_home() / ".gemini")
    log = root / "antigravity-cli/log"
    found = False
    for path in root.rglob("*"):
      remaining(deadline)
      if path.is_symlink():
        if not path.resolve().is_relative_to(root):
          raise Refused("agy_probe_redirected")
      elif log in path.parents and path.is_file():
        with path.open("rb") as stream:
          data = stream.read(4*1024*1024+1)
        if default in data or len(data) > 4*1024*1024:
          raise Refused("agy_probe_log_invalid")
        found |= FORCED_LOG.encode() in data
    if b"Please sign in" not in output or not found:
      raise Refused("agy_unqualified")


def qualify(exe, home, env, fds, deadline):
  if not supported() or env.get(FORCE) != "1":
    raise Refused("agy_platform_unqualified")
  identity_key = fingerprint(exe)
  root = home.path.parent
  marker = root / ".qualified-v1"
  with locked(root / ".qualification.lock", create=True,
              wait_until=deadline) as lock:
    if (regular(marker, private=True)
        and stat.S_IMODE(marker.stat().st_mode) == 0o600
        and marker.read_bytes() == identity_key.encode()):
      return identity_key
    probe(exe, env, (*fds, lock), deadline)
    if fingerprint(exe) != identity_key:
      raise Refused("agy_executable_changed")
    temp = tempfile.NamedTemporaryFile(dir=root, delete=False)
    try:
      with temp:
        temp.write(identity_key.encode())
      os.replace(temp.name, marker)
    finally:
      Path(temp.name).unlink(missing_ok=True)
  return identity_key


@contextmanager
def session(home, deadline, *, exclusive=False):
  """Pin one binary and keep both locks through every invocation."""
  with home_locks(home, deadline, exclusive=exclusive) as fds:
    env = environment(home, os.environ)
    located = shutil.which(env.get("AGY_BIN", "agy"))
    if not located:
      raise Refused("agy_missing")
    with pinned_agy(located, fallback=real_home()) as exe:
      key = (qualify(exe, home, env, fds, deadline) if home.role == "lane"
             else fingerprint(exe))
      remaining(deadline)
      yield exe, env, fds, key


def account_key(email):
  return hashlib.sha256(("antigravity:" + email.casefold()).encode()).hexdigest()


def cached_service(old, home):
  service = cached_home(old, home)
  if not service or service.get("service_id") != "antigravity":
    return None
  if not isinstance(service.get("limits"), list):
    return None
  if service["limits"] or service.get("account") is not None:
    account = service.get("account")
    if (not isinstance(account, dict) or not isinstance(account.get("label"), str)
        or not isinstance(account.get("plan"), str)
        or not isinstance(account.get("observed_at"), str)
        or account.get("key") != account_key(account["label"])
        or account.get("source") not in ("agy.login.status", "agy.statusLine")
        or (home.role == "lane" and account["source"] != "agy.login.status")):
      return None
    if account["source"] == "agy.login.status":
      try:
        identity(f"Signed in as {account['label']} (Google OAuth).".encode())
      except (Refused, UnicodeError):
        return None
  return service


def cached_homes(path, inventory):
  old = load_registered_cache(path, "antigravity")
  homes = {}
  for home in inventory:
    service = cached_service(old, home)
    if not service:
      continue
    if not home.run:
      service.update(last_known=True, data_status="unavailable")
      for item in service.get("limits", []):
        item["last_observation"]["last_known"] = True
      for credit in service.get("credits", []):
        credit["last_known"] = True
    homes[home.label] = service
  return homes
